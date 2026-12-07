"""Self-check, end to end against a fresh inbox.

    python test_server.py                       # starts server.py on a temp DB (also tests the v0.2 migration)
    MCP_URL=http://127.0.0.1:8788/mcp python test_server.py
        # tests an already running server (e.g. the Worker under `wrangler dev`) that has an empty DB,
        # the two tokens below in TOKENS, and the settings in SETTINGS
"""
import json, os, sqlite3, subprocess, sys, tempfile, time, urllib.request, urllib.error

C, M = "claude-token-0123456789", "muse-token-0123456789ab"
SETTINGS = {"LEASE_SECONDS": "1", "MAX_ATTEMPTS": "2", "ONCE_KINDS": "fb_post,threads_post",
            "ALLOWED_KINDS": "muse:ping,muse:fb_post,muse:browse,muse:x,muse:later,muse:now"}
URL = os.environ.get("MCP_URL")
proc = None
if not URL:
    PORT = "8799"
    db_path = os.path.join(tempfile.mkdtemp(), "t.db")
    # A v0.2 database with one task, to check the migration to UNIQUE(sender, key) keeps it.
    old = sqlite3.connect(db_path)
    old.executescript("""CREATE TABLE tasks (id TEXT PRIMARY KEY, key TEXT UNIQUE, sender TEXT NOT NULL,
        recipient TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        result TEXT, attempts INTEGER NOT NULL DEFAULT 0, lease_until REAL, not_before REAL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE INDEX tasks_queue ON tasks(recipient, status, created_at);
        INSERT INTO tasks(id,key,sender,recipient,kind,payload,status,result,created_at,updated_at)
        VALUES('old000000001','old1','claude','muse','ping','{}','done','"pong"',1,1);""")
    old.close()
    env = dict(os.environ, TOKENS=f"claude:{C},muse:{M}", PORT=PORT, DB=db_path, **SETTINGS)
    here = os.path.dirname(os.path.abspath(__file__))
    proc = subprocess.Popen([sys.executable, os.path.join(here, "server.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    URL = f"http://127.0.0.1:{PORT}/mcp"


def raw(body, token):
    req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as r:
            data = r.read()
            return r.status, json.loads(data) if data else None
    except urllib.error.HTTPError as e:
        return e.code, None


def call(token, name, **args):
    s, r = raw({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, token)
    res = r["result"]
    return json.loads(res["content"][0]["text"]), res["isError"]


def claim(token):
    return call(token, "claim_task")[0]["task"]


passed = []
def check(name, cond):
    assert cond, name
    passed.append(name)


try:
    time.sleep(1)
    if proc and proc.poll() is not None:
        sys.exit(proc.stderr.read().decode())
    check("no token -> 401", raw({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)[0] == 401)
    check("wrong token -> 401", raw({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "wrong")[0] == 401)
    check("token prefix -> 401", raw({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, C[:-1])[0] == 401)
    s, r = raw({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, M)
    check("initialize names the caller", "'muse'" in r["result"]["instructions"] and r["result"]["serverInfo"]["version"] == "0.3")
    check("notification -> 202", raw({"jsonrpc": "2.0", "method": "notifications/initialized"}, M)[0] == 202)
    names = {t["name"] for t in raw({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, M)[1]["result"]["tools"]}
    check("tools/list has cancel_task", "cancel_task" in names)

    if proc:  # migration from v0.2: old row kept, key now scoped per sender
        o, _ = call(C, "post_task", to="muse", kind="ping", key="old1")
        check("migrated row kept", o["duplicate"] and o["task"]["id"] == "old000000001" and o["task"]["result"] == "pong")
        n, _ = call(M, "post_task", to="claude", kind="ping", key="old1")
        check("migrated key scoped per sender", not n["duplicate"] and n["task"]["id"] != "old000000001")
        call(M, "cancel_task", id=n["task"]["id"])

    # --- 1. ALLOWED_KINDS is enforced by the server
    e, err = call(C, "post_task", to="muse", kind="rm_rf", payload={})
    check("kind outside ALLOWED_KINDS refused", err and "does not accept" in e["error"])
    check("unknown recipient refused", call(C, "post_task", to="nobody", kind="x")[1] is True)
    check("unlisted recipient takes any kind", not call(M, "post_task", to="claude", kind="anything", key="m-any")[1])
    call(M, "cancel_task", id=call(M, "post_task", to="claude", kind="anything", key="m-any")[0]["task"]["id"])

    # --- 2. key is scoped per sender: no duplicate across senders, no leak of another sender's task
    a, _ = call(C, "post_task", to="muse", kind="fb_post", payload={"text": "秘密物件"}, key="k1")
    b, _ = call(C, "post_task", to="muse", kind="fb_post", payload={"text": "秘密物件"}, key="k1")
    fb = a["task"]["id"]
    check("same sender + key -> same task", not a["duplicate"] and b["duplicate"] and b["task"]["id"] == fb)
    m, _ = call(M, "post_task", to="claude", kind="ping", key="k1")
    check("other sender, same key -> own task, no leak", not m["duplicate"] and m["task"]["id"] != fb and m["task"]["payload"] == {})
    call(M, "cancel_task", id=m["task"]["id"])

    # --- 3. ONCE_KINDS: an expired lease is never redelivered, a late report still counts
    check("claude can't claim muse's task", claim(C) is None)
    t = claim(M)
    check("muse claims fb_post with claim_id", t["id"] == fb and t["payload"] == {"text": "秘密物件"} and t["claim_id"])
    check("timestamps are UTC ISO", t["created_at"].endswith("Z") and "T" in t["created_at"])
    check("leased task not handed out twice", claim(M) is None)
    time.sleep(1.3)
    check("expired fb_post not redelivered", claim(M) is None)
    g, _ = call(C, "get_task", id=fb)
    check("fb_post marked expired for a human", g["task"]["status"] == "expired" and "may have run" in g["task"]["result"]["error"])
    check("expired shows in list_tasks", [x["id"] for x in call(C, "list_tasks", status="expired")[0]["tasks"]] == [fb])
    d, _ = call(M, "complete_task", id=fb, claim_id=t["claim_id"], result={"url": "https://fb/1"})
    check("late complete on expired task accepted", not d["already_finished"] and d["task"]["status"] == "done")
    d2, _ = call(M, "complete_task", id=fb, result={"url": "other"})
    check("complete is idempotent", d2["already_finished"] and d2["task"]["result"] == {"url": "https://fb/1"})
    check("only recipient can complete", call(C, "complete_task", id=fb, result="x")[1] is True)

    # --- 4. MAX_ATTEMPTS for ordinary kinds, and stale claim_id
    br = call(C, "post_task", to="muse", kind="browse", payload={"url": "https://example.com"})[0]["task"]["id"]
    t1 = claim(M)
    time.sleep(1.3)
    t2 = claim(M)
    check("browse redelivered after lease", t2["id"] == br and t2["attempts"] == 2 and t2["claim_id"] != t1["claim_id"])
    e, err = call(M, "complete_task", id=br, claim_id=t1["claim_id"], result="late")
    check("stale claim_id refused", err and "stale" in e["error"])
    time.sleep(1.3)
    check("out of attempts -> not redelivered", claim(M) is None)
    check("out of attempts -> expired", call(C, "get_task", id=br)[0]["task"]["status"] == "expired")
    call(M, "complete_task", id=br, claim_id=t2["claim_id"], status="failed", result="timeout")

    # --- 5. cancel_task
    p = call(C, "post_task", to="muse", kind="ping")[0]["task"]["id"]
    check("recipient can't cancel", call(M, "cancel_task", id=p)[1] is True)
    e, err = call(M, "complete_task", id=p, result="x")
    check("pending task can't be completed unclaimed", err and "not claimed" in e["error"])
    c, err = call(C, "cancel_task", id=p)
    check("sender cancels pending", not err and c["task"]["status"] == "cancelled")
    check("cancelled task never claimed", claim(M) is None)
    q = call(C, "post_task", to="muse", kind="ping")[0]["task"]["id"]
    claim(M)
    check("claimed task can't be cancelled", call(C, "cancel_task", id=q)[1] is True)
    call(M, "complete_task", id=q, result="pong")

    # --- not_before
    check("naive not_before refused", call(C, "post_task", to="muse", kind="x", not_before="2026-12-10")[1] is True)
    f, _ = call(C, "post_task", to="muse", kind="later", not_before="2099-01-01T00:00:00+08:00")
    check("not_before stored as UTC", f["task"]["not_before"] == "2098-12-31T16:00:00.000Z")
    check("future task hidden", claim(M) is None)
    call(C, "post_task", to="muse", kind="now", not_before="2000-01-01T00:00:00Z")
    nw = claim(M)
    check("past not_before claimable", nw["kind"] == "now")
    call(M, "complete_task", id=nw["id"], claim_id=nw["claim_id"], result="ok")

    check("list_tasks pending = only 'later'", [x["kind"] for x in call(C, "list_tasks", status="pending")[0]["tasks"]] == ["later"])
    check("bad status refused", call(M, "complete_task", id=fb, status="bogus")[1] is True)
    inj, err = call(C, "post_task", me="muse", sender="muse", to="muse", kind="x")
    check("identity args can't spoof the sender", err or inj["task"]["sender"] == "claude")
    print(f"ok ({len(passed)} checks)")
finally:
    if proc:
        proc.terminate()
