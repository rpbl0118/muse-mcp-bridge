"""muse-mcp-bridge: a tiny MCP task inbox shared by agents (Claude, Gemini, Meta Muse, ...).

Streamable HTTP MCP, Python stdlib only, SQLite storage.
Identity comes from the bearer token, never from tool arguments:

    TOKENS="claude:<long-random>,muse:<long-random>" python server.py

Delivery is at-least-once (Muse retries dropped calls), so:
  - post_task takes an optional `key`; reposting the same key returns the existing task.
  - claim_task leases a task for LEASE_SECONDS; an unfinished lease is handed out again.
  - complete_task on an already finished task is a no-op.
"""
import json, os, sqlite3, sys, threading, time, uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8787))
DB_PATH = os.environ.get("DB", os.path.join(HERE, "inbox.db"))
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", 600))
MAX_BODY = 256 * 1024
TOKENS = {}  # token -> agent name
for pair in filter(None, os.environ.get("TOKENS", "").split(",")):
    agent, _, tok = pair.partition(":")
    if len(tok) < 16 or "replace-with" in tok:
        sys.exit(f"token for {agent!r} must be at least 16 chars and not a sample value")
    TOKENS[tok.strip()] = agent.strip()

db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row
db.executescript("""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  key TEXT UNIQUE,
  sender TEXT NOT NULL,
  recipient TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | claimed | done | failed
  result TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_until REAL,
  not_before REAL,                          -- not claimable before this time
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(recipient, status, created_at);
""")
if "not_before" not in [c[1] for c in db.execute("PRAGMA table_info(tasks)")]:
    db.execute("ALTER TABLE tasks ADD COLUMN not_before REAL")  # DBs created by v0.1
lock = threading.Lock()  # ponytail: one global lock, fine for a few agents polling once a minute


def row(r):
    if r is None:
        return None
    d = dict(r)
    d["payload"] = json.loads(d["payload"])
    d["result"] = json.loads(d["result"]) if d["result"] is not None else None
    for k in ("created_at", "updated_at", "lease_until", "not_before"):
        if d[k]:
            d[k] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(d[k]))
    return d


class ToolError(Exception):
    pass


def post_task(me, to, kind, payload=None, key=None, not_before=None):
    if not_before is not None:
        dt = datetime.fromisoformat(not_before)  # ValueError -> tool error
        if dt.tzinfo is None:
            raise ToolError("not_before needs a timezone offset, e.g. 2026-12-10T09:00:00+08:00")
        not_before = dt.timestamp()
    if to not in set(TOKENS.values()):
        raise ToolError(f"unknown recipient {to!r}; known: {sorted(set(TOKENS.values()))}")
    now = time.time()
    with lock:
        if key:
            old = db.execute("SELECT * FROM tasks WHERE key=?", (key,)).fetchone()
            if old:
                return {"duplicate": True, "task": row(old)}
        tid = uuid.uuid4().hex[:12]
        db.execute("INSERT INTO tasks(id,key,sender,recipient,kind,payload,not_before,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (tid, key, me, to, kind, json.dumps(payload or {}, ensure_ascii=False), not_before, now, now))
        return {"duplicate": False, "task": row(db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())}


def claim_task(me):
    now = time.time()
    with lock:
        r = db.execute("""SELECT * FROM tasks WHERE recipient=? AND
                          (not_before IS NULL OR not_before<=?) AND
                          (status='pending' OR (status='claimed' AND lease_until<?))
                          ORDER BY created_at LIMIT 1""", (me, now, now)).fetchone()
        if r is None:
            return {"task": None}
        db.execute("UPDATE tasks SET status='claimed', attempts=attempts+1, lease_until=?, updated_at=? WHERE id=?",
                   (now + LEASE_SECONDS, now, r["id"]))
        return {"task": row(db.execute("SELECT * FROM tasks WHERE id=?", (r["id"],)).fetchone())}


def complete_task(me, id, result=None, status="done"):
    if status not in ("done", "failed"):
        raise ToolError("status must be 'done' or 'failed'")
    with lock:
        r = db.execute("SELECT * FROM tasks WHERE id=?", (id,)).fetchone()
        if r is None or r["recipient"] != me:
            raise ToolError(f"no task {id!r} addressed to {me}")
        if r["status"] in ("done", "failed"):
            return {"already_finished": True, "task": row(r)}
        db.execute("UPDATE tasks SET status=?, result=?, lease_until=NULL, updated_at=? WHERE id=?",
                   (status, json.dumps(result, ensure_ascii=False), time.time(), id))
        return {"already_finished": False, "task": row(db.execute("SELECT * FROM tasks WHERE id=?", (id,)).fetchone())}


def list_tasks(me, status=None, limit=20):
    q, args = "SELECT * FROM tasks WHERE (sender=? OR recipient=?)", [me, me]
    if status:
        q += " AND status=?"
        args.append(status)
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 100)))
    with lock:
        return {"tasks": [row(r) for r in db.execute(q, args)]}


def get_task(me, id):
    with lock:
        r = db.execute("SELECT * FROM tasks WHERE id=? AND (sender=? OR recipient=?)", (id, me, me)).fetchone()
    if r is None:
        raise ToolError(f"no task {id!r} visible to {me}")
    return {"task": row(r)}


S, OBJ = {"type": "string"}, {"type": "object"}
TOOLS = {
    "post_task": (post_task, "Send a task to another agent. Use `key` to make retries safe.",
                  {"to": S, "kind": {**S, "description": "short task type, e.g. fb_post, grab_vm"},
                   "payload": OBJ, "key": {**S, "description": "idempotency key; same key = same task"},
                   "not_before": {**S, "description": "ISO time with offset; task is hidden from claim_task until then"}},
                  ["to", "kind"], False),
    "claim_task": (claim_task, "Take the oldest pending task addressed to you (leased for a while). Returns task=null if none.",
                   {}, [], False),
    "complete_task": (complete_task, "Report the result of a task you claimed. Safe to call twice.",
                      {"id": S, "result": {"description": "any JSON"}, "status": {"enum": ["done", "failed"]}},
                      ["id"], False),
    "get_task": (get_task, "Read one task you sent or received, including its result.", {"id": S}, ["id"], True),
    "list_tasks": (list_tasks, "Recent tasks you sent or received, newest first.",
                   {"status": {"enum": ["pending", "claimed", "done", "failed"]}, "limit": {"type": "integer"}}, [], True),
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
                   "serverInfo": {"name": "muse-mcp-bridge", "version": "0.1"},
                   "instructions": f"You are '{me}'. Poll claim_task, do the work, then complete_task."})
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
        auth = self.headers.get("Authorization", "")
        me = TOKENS.get(auth[7:]) if auth.startswith("Bearer ") else None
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
    print(f"muse-mcp-bridge on 127.0.0.1:{PORT}/mcp agents={sorted(set(TOKENS.values()))} db={DB_PATH}", file=sys.stderr)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
