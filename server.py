"""muse-mcp-bridge: a tiny MCP task inbox shared by agents (Claude, Gemini, Meta Muse, n8n, ...).

Streamable HTTP MCP, Python stdlib only, SQLite storage.
Identity comes from the bearer token, never from tool arguments:

    TOKENS="claude:<long-random>,muse:<long-random>" python server.py

Optional settings (same names in the Worker edition):
    ALLOWED_KINDS="muse:ping,muse:fb_post"  recipient:kind pairs; a listed recipient only accepts these kinds
    ONCE_KINDS="fb_post,threads_post"        kinds with side effects: an expired lease is never redelivered
    MAX_ATTEMPTS=3                           other kinds are redelivered at most this many times
    LEASE_SECONDS=600, RETENTION_DAYS=30

Delivery is at-least-once (Muse retries dropped calls), so:
  - post_task takes an optional `key`; reposting the same key (same sender) returns the existing task.
  - claim_task leases a task and returns a claim_id; an unfinished lease is handed out again,
    except ONCE_KINDS and tasks out of attempts, which turn 'expired' for a human to check.
  - complete_task on an already finished task is a no-op; a stale claim_id is refused.
"""
import hmac, json, os, sqlite3, sys, threading, time, uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

VERSION = "0.3"
HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8787))
DB_PATH = os.environ.get("DB", os.path.join(HERE, "inbox.db"))
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", 600))
MAX_ATTEMPTS = max(1, int(os.environ.get("MAX_ATTEMPTS", 3)))
RETENTION_DAYS = float(os.environ.get("RETENTION_DAYS", 30))
ONCE_KINDS = [k.strip() for k in os.environ.get("ONCE_KINDS", "fb_post,threads_post").split(",") if k.strip()]
MAX_BODY = 256 * 1024
FINISHED = ("done", "failed", "cancelled")

TOKENS = {}  # token -> agent name
for pair in filter(None, os.environ.get("TOKENS", "").split(",")):
    agent, _, tok = pair.partition(":")
    if len(tok.strip()) < 16 or "replace-with" in tok:
        sys.exit(f"token for {agent!r} must be at least 16 chars and not a sample value")
    TOKENS[tok.strip()] = agent.strip()

ALLOWED = {}  # recipient -> set of kinds; recipients not listed accept any kind
for pair in filter(None, os.environ.get("ALLOWED_KINDS", "").split(",")):
    agent, _, kind = pair.partition(":")
    if agent.strip() and kind.strip():
        ALLOWED.setdefault(agent.strip(), set()).add(kind.strip())

COLUMNS = "id,key,sender,recipient,kind,payload,status,result,attempts,lease_until,not_before,claim_id,created_at,updated_at"
TABLE = """CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  key TEXT,
  sender TEXT NOT NULL,
  recipient TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | claimed | expired | done | failed | cancelled
  result TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_until REAL,
  not_before REAL,                          -- not claimable before this time
  claim_id TEXT,                            -- changes on every claim; guards against stale completes
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(sender, key))"""

db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute(TABLE)
cols = [c[1] for c in db.execute("PRAGMA table_info(tasks)")]
for col in ("not_before REAL", "claim_id TEXT"):  # DBs created by v0.1 / v0.2
    if col.split()[0] not in cols:
        db.execute(f"ALTER TABLE tasks ADD COLUMN {col}")
if "key TEXT UNIQUE" in db.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]:
    # v0.2 and older made `key` unique across all senders; rebuild with UNIQUE(sender, key).
    db.executescript(f"""BEGIN;
        ALTER TABLE tasks RENAME TO tasks_old;
        {TABLE};
        INSERT INTO tasks({COLUMNS}) SELECT {COLUMNS} FROM tasks_old;
        DROP TABLE tasks_old;
        COMMIT;""")
db.execute("CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(recipient, status, created_at)")
lock = threading.Lock()  # one global lock, fine for a few agents polling once a minute
last_purge = 0.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z") if t else None


def row(r):
    if r is None:
        return None
    d = dict(r)
    d["payload"] = json.loads(d["payload"])
    d["result"] = json.loads(d["result"]) if d["result"] is not None else None
    for k in ("created_at", "updated_at", "lease_until", "not_before"):
        d[k] = iso(d[k])
    return d


def get(id):
    return db.execute("SELECT * FROM tasks WHERE id=?", (id,)).fetchone()


class ToolError(Exception):
    pass


def sweep(now):
    """Expire leases that must not be redelivered, and purge old finished tasks. Caller holds lock."""
    global last_purge
    db.execute("""UPDATE tasks SET status='expired', lease_until=NULL, updated_at=?,
                  result=json_object('error', 'lease expired before complete_task; the task may have run, check before reposting')
                  WHERE status='claimed' AND lease_until<? AND
                  (attempts>=? OR kind IN (SELECT value FROM json_each(?)))""",
               (now, now, MAX_ATTEMPTS, json.dumps(ONCE_KINDS)))
    if now - last_purge > 3600:
        db.execute("DELETE FROM tasks WHERE status IN ('done','failed','cancelled') AND updated_at<?",
                   (now - RETENTION_DAYS * 86400,))
        last_purge = now


def post_task(me, to, kind, payload=None, key=None, not_before=None):
    if not_before is not None:
        dt = datetime.fromisoformat(str(not_before).replace("Z", "+00:00"))  # ValueError -> tool error
        if dt.tzinfo is None:
            raise ToolError("not_before needs a timezone offset, e.g. 2026-12-10T09:00:00+08:00")
        not_before = dt.timestamp()
    if to not in set(TOKENS.values()):
        raise ToolError(f"unknown recipient {to!r}; known: {sorted(set(TOKENS.values()))}")
    if to in ALLOWED and kind not in ALLOWED[to]:
        raise ToolError(f"{to!r} does not accept kind {kind!r}; allowed: {sorted(ALLOWED[to])}")
    now = time.time()
    with lock:
        if key:
            old = db.execute("SELECT * FROM tasks WHERE sender=? AND key=?", (me, key)).fetchone()
            if old:
                return {"duplicate": True, "task": row(old)}
        tid = uuid.uuid4().hex[:12]
        db.execute("INSERT INTO tasks(id,key,sender,recipient,kind,payload,not_before,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (tid, key, me, to, kind, json.dumps(payload or {}, ensure_ascii=False), not_before, now, now))
        return {"duplicate": False, "task": row(get(tid))}


def claim_task(me):
    now = time.time()
    with lock:
        sweep(now)
        r = db.execute("""SELECT * FROM tasks WHERE recipient=? AND
                          (not_before IS NULL OR not_before<=?) AND
                          (status='pending' OR (status='claimed' AND lease_until<?))
                          ORDER BY created_at LIMIT 1""", (me, now, now)).fetchone()
        if r is None:
            return {"task": None}
        db.execute("UPDATE tasks SET status='claimed', attempts=attempts+1, lease_until=?, claim_id=?, updated_at=? WHERE id=?",
                   (now + LEASE_SECONDS, uuid.uuid4().hex[:12], now, r["id"]))
        return {"task": row(get(r["id"]))}


def complete_task(me, id, result=None, status="done", claim_id=None):
    if status not in ("done", "failed"):
        raise ToolError("status must be 'done' or 'failed'")
    with lock:
        sweep(time.time())
        r = get(id)
        if r is None or r["recipient"] != me:
            raise ToolError(f"no task {id!r} addressed to {me}")
        if r["status"] in FINISHED:
            return {"already_finished": True, "task": row(r)}
        if r["status"] == "pending":
            raise ToolError(f"task {id!r} is not claimed; call claim_task first")
        if claim_id is not None and claim_id != r["claim_id"]:
            raise ToolError(f"stale claim_id for task {id!r}: it was claimed again since")
        # 'expired' still accepts a late report, so a real result is never lost.
        db.execute("UPDATE tasks SET status=?, result=?, lease_until=NULL, updated_at=? WHERE id=?",
                   (status, json.dumps(result, ensure_ascii=False), time.time(), id))
        return {"already_finished": False, "task": row(get(id))}


def cancel_task(me, id):
    with lock:
        r = get(id)
        if r is None or r["sender"] != me:
            raise ToolError(f"no task {id!r} sent by {me}")
        if r["status"] != "pending":
            raise ToolError(f"task {id!r} is {r['status']}; only pending tasks can be cancelled")
        db.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=? AND status='pending'", (time.time(), id))
        return {"task": row(get(id))}


def list_tasks(me, status=None, limit=20):
    q, args = "SELECT * FROM tasks WHERE (sender=? OR recipient=?)", [me, me]
    if status:
        q += " AND status=?"
        args.append(status)
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 100)))
    with lock:
        sweep(time.time())
        return {"tasks": [row(r) for r in db.execute(q, args)]}


def get_task(me, id):
    with lock:
        sweep(time.time())
        r = db.execute("SELECT * FROM tasks WHERE id=? AND (sender=? OR recipient=?)", (id, me, me)).fetchone()
    if r is None:
        raise ToolError(f"no task {id!r} visible to {me}")
    return {"task": row(r)}


S, OBJ = {"type": "string"}, {"type": "object"}
STATUSES = ["pending", "claimed", "expired", "done", "failed", "cancelled"]
TOOLS = {
    "post_task": (post_task, "Send a task to another agent. Use `key` to make retries safe.",
                  {"to": S, "kind": {**S, "description": "short task type, e.g. fb_post, grab_vm"},
                   "payload": OBJ, "key": {**S, "description": "idempotency key; same sender + key = same task"},
                   "not_before": {**S, "description": "ISO time with offset; task is hidden from claim_task until then"}},
                  ["to", "kind"], False),
    "claim_task": (claim_task, "Take the oldest pending task addressed to you (leased for a while). "
                   "Returns task=null if none. Pass the task's claim_id back to complete_task.", {}, [], False),
    "complete_task": (complete_task, "Report the result of a task you claimed. Safe to call twice.",
                      {"id": S, "result": {"description": "any JSON"}, "status": {"enum": ["done", "failed"]},
                       "claim_id": {**S, "description": "claim_id from claim_task; refuses the report if the task was claimed again"}},
                      ["id"], False),
    "cancel_task": (cancel_task, "Cancel a task you sent that nobody has claimed yet.", {"id": S}, ["id"], False),
    "get_task": (get_task, "Read one task you sent or received, including its result.", {"id": S}, ["id"], True),
    "list_tasks": (list_tasks, "Recent tasks you sent or received, newest first.",
                   {"status": {"enum": STATUSES}, "limit": {"type": "integer"}}, [], True),
}
TOOL_LIST = [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r},
              "annotations": {"readOnlyHint": ro}} for n, (_, d, p, r, ro) in TOOLS.items()]


def handle_rpc(me, msg):
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                   "serverInfo": {"name": "muse-mcp-bridge", "version": VERSION},
                   "instructions": f"You are '{me}'. Poll claim_task, do the work, then complete_task with the claim_id."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOL_LIST})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOLS:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        try:
            out, is_err = TOOLS[name][0](me, **args), False
        except (ToolError, TypeError, ValueError) as e:
            out, is_err = {"error": str(e)}, True
        return ok({"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "isError": is_err})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def agent_for(auth):
    if not auth.startswith("Bearer "):
        return None
    given = auth[7:].encode()
    found = None
    for tok, agent in TOKENS.items():  # compare against every token, in constant time
        if hmac.compare_digest(given, tok.encode()):
            found = agent
    return found


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):  # keep tokens out of logs; path has no secrets
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % a))

    def _send(self, code, body=None, headers=None):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(405 if urlparse(self.path).path == "/mcp" else 404)

    def do_DELETE(self):
        self._send(204)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return self._send(413, {"error": "body too large"})
        # Read the body before any early reply: closing with unread data sends a TCP reset,
        # and the reverse proxy then hangs instead of passing the 401/404 on.
        data = self.rfile.read(n)
        if urlparse(self.path).path != "/mcp":
            return self._send(404)
        me = agent_for(self.headers.get("Authorization", ""))
        if me is None:
            return self._send(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
        try:
            body = json.loads(data or b"null")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad json"})
        if isinstance(body, list):
            out = [r for r in (handle_rpc(me, m) for m in body if isinstance(m, dict)) if r]
        elif isinstance(body, dict):
            out = handle_rpc(me, body)
        else:
            return self._send(400, {"error": "bad json"})
        self._send(200, out) if out else self._send(202)


if __name__ == "__main__":
    if not TOKENS:
        sys.exit('set TOKENS="claude:<token>,muse:<token>"')
    print(f"muse-mcp-bridge {VERSION} on 127.0.0.1:{PORT}/mcp agents={sorted(set(TOKENS.values()))} db={DB_PATH}", file=sys.stderr)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
