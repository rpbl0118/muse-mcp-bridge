// muse-mcp-bridge, Cloudflare Workers + D1 edition.
// Same tools and behavior as server.py; test_server.py runs against both.
// Secrets/vars: TOKENS="claude:<token>,muse:<token>", optional LEASE_SECONDS (default 600).

const MAX_BODY = 256 * 1024;

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    key TEXT UNIQUE,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_until REAL,
    not_before REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL)`,
  `CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(recipient, status, created_at)`,
];
let schemaReady = false; // once per isolate; CREATE ... IF NOT EXISTS is idempotent anyway

class ToolError extends Error {}

const now = () => Date.now() / 1000;
const iso = (t) => (t ? new Date(t * 1000).toISOString() : null);

function row(r) {
  if (!r) return null;
  return {
    ...r,
    payload: JSON.parse(r.payload),
    result: r.result == null ? null : JSON.parse(r.result),
    created_at: iso(r.created_at),
    updated_at: iso(r.updated_at),
    lease_until: iso(r.lease_until),
    not_before: iso(r.not_before),
  };
}

function parseTokens(s) {
  const map = new Map();
  for (const pair of (s || "").split(",").filter(Boolean)) {
    const i = pair.indexOf(":");
    const agent = pair.slice(0, i).trim();
    const tok = pair.slice(i + 1).trim();
    // Skip too-short tokens and the README's sample values, so a copy-pasted example never goes live.
    if (i > 0 && tok.length >= 16 && !tok.includes("replace-with")) map.set(tok, agent);
  }
  return map;
}

function parseNotBefore(s) {
  // Require an explicit offset (or Z) so "2026-12-10" never silently means UTC midnight.
  if (!/(Z|[+-]\d\d:?\d\d)$/.test(s)) throw new ToolError("not_before needs a timezone offset, e.g. 2026-12-10T09:00:00+08:00");
  const t = Date.parse(s);
  if (Number.isNaN(t)) throw new ToolError(`bad not_before: ${s}`);
  return t / 1000;
}

const get = (db, id) => db.prepare("SELECT * FROM tasks WHERE id=?").bind(id).first();

const TOOLS = {
  async post_task(db, me, agents, { to, kind, payload = null, key = null, not_before = null }) {
    if (!to || !kind) throw new ToolError("to and kind are required");
    if (!agents.has(to)) throw new ToolError(`unknown recipient '${to}'; known: ${[...agents].sort().join(", ")}`);
    const nb = not_before == null ? null : parseNotBefore(not_before);
    if (key) {
      const old = await db.prepare("SELECT * FROM tasks WHERE key=?").bind(key).first();
      if (old) return { duplicate: true, task: row(old) };
    }
    const id = crypto.randomUUID().replace(/-/g, "").slice(0, 12);
    const t = now();
    const r = await db
      .prepare(`INSERT INTO tasks(id,key,sender,recipient,kind,payload,not_before,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO NOTHING RETURNING *`)
      .bind(id, key, me, to, kind, JSON.stringify(payload ?? {}), nb, t, t)
      .first();
    if (!r) return { duplicate: true, task: row(await db.prepare("SELECT * FROM tasks WHERE key=?").bind(key).first()) };
    return { duplicate: false, task: row(r) };
  },

  async claim_task(db, me, agents, _args, lease) {
    const t = now();
    // Single statement, so two pollers can never claim the same task.
    const r = await db
      .prepare(`UPDATE tasks SET status='claimed', attempts=attempts+1, lease_until=?, updated_at=?
                WHERE id=(SELECT id FROM tasks WHERE recipient=?
                          AND (not_before IS NULL OR not_before<=?)
                          AND (status='pending' OR (status='claimed' AND lease_until<?))
                          ORDER BY created_at LIMIT 1)
                RETURNING *`)
      .bind(t + lease, t, me, t, t)
      .first();
    return { task: row(r) };
  },

  async complete_task(db, me, agents, { id, result = null, status = "done" }) {
    if (status !== "done" && status !== "failed") throw new ToolError("status must be 'done' or 'failed'");
    const r = await get(db, id);
    if (!r || r.recipient !== me) throw new ToolError(`no task '${id}' addressed to ${me}`);
    if (r.status === "done" || r.status === "failed") return { already_finished: true, task: row(r) };
    const u = await db
      .prepare(`UPDATE tasks SET status=?, result=?, lease_until=NULL, updated_at=?
                WHERE id=? AND status NOT IN ('done','failed') RETURNING *`)
      .bind(status, JSON.stringify(result), now(), id)
      .first();
    return u ? { already_finished: false, task: row(u) } : { already_finished: true, task: row(await get(db, id)) };
  },

  async get_task(db, me, agents, { id }) {
    const r = await db.prepare("SELECT * FROM tasks WHERE id=? AND (sender=? OR recipient=?)").bind(id, me, me).first();
    if (!r) throw new ToolError(`no task '${id}' visible to ${me}`);
    return { task: row(r) };
  },

  async list_tasks(db, me, agents, { status = null, limit = 20 }) {
    const n = Math.max(1, Math.min(parseInt(limit, 10) || 20, 100));
    const q = status
      ? db.prepare("SELECT * FROM tasks WHERE (sender=? OR recipient=?) AND status=? ORDER BY created_at DESC LIMIT ?").bind(me, me, status, n)
      : db.prepare("SELECT * FROM tasks WHERE (sender=? OR recipient=?) ORDER BY created_at DESC LIMIT ?").bind(me, me, n);
    return { tasks: (await q.all()).results.map(row) };
  },
};

const S = { type: "string" };
const TOOL_LIST = [
  ["post_task", "Send a task to another agent. Use `key` to make retries safe.",
    { to: S, kind: { ...S, description: "short task type, e.g. fb_post, grab_vm" }, payload: { type: "object" },
      key: { ...S, description: "idempotency key; same key = same task" },
      not_before: { ...S, description: "ISO time with offset; task is hidden from claim_task until then" } },
    ["to", "kind"], false],
  ["claim_task", "Take the oldest pending task addressed to you (leased for a while). Returns task=null if none.", {}, [], false],
  ["complete_task", "Report the result of a task you claimed. Safe to call twice.",
    { id: S, result: { description: "any JSON" }, status: { enum: ["done", "failed"] } }, ["id"], false],
  ["get_task", "Read one task you sent or received, including its result.", { id: S }, ["id"], true],
  ["list_tasks", "Recent tasks you sent or received, newest first.",
    { status: { enum: ["pending", "claimed", "done", "failed"] }, limit: { type: "integer" } }, [], true],
].map(([name, description, properties, required, ro]) => ({
  name, description, inputSchema: { type: "object", properties, required }, annotations: { readOnlyHint: ro },
}));

async function handleRpc(msg, ctx) {
  const { method, id, params = {} } = msg;
  if (id === undefined || id === null) return null; // notification
  const ok = (result) => ({ jsonrpc: "2.0", id, result });
  if (method === "initialize")
    return ok({
      protocolVersion: params.protocolVersion || "2025-06-18",
      capabilities: { tools: {} },
      serverInfo: { name: "muse-mcp-bridge", version: "0.2" },
      instructions: `You are '${ctx.me}'. Poll claim_task, do the work, then complete_task.`,
    });
  if (method === "ping") return ok({});
  if (method === "tools/list") return ok({ tools: TOOL_LIST });
  if (method === "tools/call") {
    const fn = TOOLS[params.name];
    if (!fn) return { jsonrpc: "2.0", id, error: { code: -32602, message: `unknown tool ${params.name}` } };
    let out, isError = false;
    try {
      out = await fn(ctx.db, ctx.me, ctx.agents, params.arguments || {}, ctx.lease);
    } catch (e) {
      if (!(e instanceof ToolError)) console.error(e);
      out = { error: e.message };
      isError = true;
    }
    return ok({ content: [{ type: "text", text: JSON.stringify(out) }], isError });
  }
  return { jsonrpc: "2.0", id, error: { code: -32601, message: `method not found: ${method}` } };
}

const json = (body, status = 200, headers = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    if (path !== "/mcp") return new Response(null, { status: 404 });
    if (request.method === "GET") return new Response(null, { status: 405 });
    if (request.method === "DELETE") return new Response(null, { status: 204 });
    if (request.method !== "POST") return new Response(null, { status: 405 });

    const tokens = parseTokens(env.TOKENS);
    if (tokens.size === 0) return json({ error: 'server not configured: set the TOKENS secret to "claude:<token>,muse:<token>"' }, 500);
    const auth = request.headers.get("Authorization") || "";
    const me = auth.startsWith("Bearer ") ? tokens.get(auth.slice(7)) : undefined;
    if (!me) return json({ error: "unauthorized" }, 401, { "WWW-Authenticate": "Bearer" });

    const text = await request.text();
    if (text.length > MAX_BODY) return json({ error: "body too large" }, 413);
    let body;
    try {
      body = JSON.parse(text || "null");
    } catch {
      return json({ error: "bad json" }, 400);
    }

    if (!schemaReady) {
      await env.DB.batch(SCHEMA.map((s) => env.DB.prepare(s)));
      schemaReady = true;
    }
    const ctx = { db: env.DB, me, agents: new Set(tokens.values()), lease: parseInt(env.LEASE_SECONDS || "600", 10) };

    let out;
    if (Array.isArray(body)) out = (await Promise.all(body.filter((m) => m && typeof m === "object").map((m) => handleRpc(m, ctx)))).filter(Boolean);
    else if (body && typeof body === "object") out = await handleRpc(body, ctx);
    else return json({ error: "bad json" }, 400);
    return out && (!Array.isArray(out) || out.length) ? json(out) : new Response(null, { status: 202 });
  },
};
