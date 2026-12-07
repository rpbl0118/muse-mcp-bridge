// muse-mcp-bridge, Cloudflare Workers + D1 edition.
// Same tools and behavior as server.py; test_server.py runs against both.
// Secrets/vars: TOKENS="claude:<token>,muse:<token>", optional ALLOWED_KINDS, ONCE_KINDS,
// MAX_ATTEMPTS, LEASE_SECONDS, RETENTION_DAYS (see server.py for what each one does).

const VERSION = "0.3";
const MAX_BODY = 256 * 1024;
const FINISHED = ["done", "failed", "cancelled"];
const STATUSES = ["pending", "claimed", "expired", "done", "failed", "cancelled"];
const COLUMNS = "id,key,sender,recipient,kind,payload,status,result,attempts,lease_until,not_before,claim_id,created_at,updated_at";
const TABLE = `CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    key TEXT,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_until REAL,
    not_before REAL,
    claim_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(sender, key))`;
let schemaReady = false; // once per isolate
let lastPurge = 0;

async function ensureSchema(db) {
  await db.prepare(TABLE).run();
  const cols = (await db.prepare("PRAGMA table_info(tasks)").all()).results.map((c) => c.name);
  if (!cols.includes("claim_id")) await db.prepare("ALTER TABLE tasks ADD COLUMN claim_id TEXT").run(); // v0.2 DBs
  const { sql } = await db.prepare("SELECT sql FROM sqlite_master WHERE name='tasks'").first();
  if (sql.includes("key TEXT UNIQUE")) {
    // v0.2 made `key` unique across all senders; rebuild with UNIQUE(sender, key). batch() is one transaction.
    await db.batch([
      db.prepare("DROP INDEX IF EXISTS tasks_queue"),
      db.prepare("ALTER TABLE tasks RENAME TO tasks_old"),
      db.prepare(TABLE),
      db.prepare(`INSERT INTO tasks(${COLUMNS}) SELECT ${COLUMNS} FROM tasks_old`),
      db.prepare("DROP TABLE tasks_old"),
    ]);
  }
  await db.prepare("CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(recipient, status, created_at)").run();
}

class ToolError extends Error {}

const now = () => Date.now() / 1000;
const iso = (t) => (t ? new Date(t * 1000).toISOString() : null);
const newId = () => crypto.randomUUID().replace(/-/g, "").slice(0, 12);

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

function parseAllowed(s) {
  const map = new Map(); // recipient -> Set(kinds); recipients not listed accept any kind
  for (const pair of (s || "").split(",")) {
    const i = pair.indexOf(":");
    const agent = pair.slice(0, i).trim();
    const kind = pair.slice(i + 1).trim();
    if (i > 0 && agent && kind) {
      if (!map.has(agent)) map.set(agent, new Set());
      map.get(agent).add(kind);
    }
  }
  return map;
}

function config(env) {
  return {
    lease: parseInt(env.LEASE_SECONDS || "600", 10),
    maxAttempts: Math.max(1, parseInt(env.MAX_ATTEMPTS || "3", 10)),
    retentionDays: parseFloat(env.RETENTION_DAYS || "30"),
    onceKinds: (env.ONCE_KINDS ?? "fb_post,threads_post").split(",").map((k) => k.trim()).filter(Boolean),
    allowed: parseAllowed(env.ALLOWED_KINDS),
  };
}

function agentFor(auth, tokens) {
  if (!auth.startsWith("Bearer ")) return undefined;
  const enc = new TextEncoder();
  const given = enc.encode(auth.slice(7));
  let found;
  for (const [tok, agent] of tokens) {
    // Compare against every token in constant time (timingSafeEqual needs equal lengths).
    const want = enc.encode(tok);
    if (given.length === want.length && crypto.subtle.timingSafeEqual(given, want)) found = agent;
  }
  return found;
}

function parseNotBefore(s) {
  // Require an explicit offset (or Z) so "2026-12-10" never silently means UTC midnight.
  if (!/(Z|[+-]\d\d:?\d\d)$/.test(s)) throw new ToolError("not_before needs a timezone offset, e.g. 2026-12-10T09:00:00+08:00");
  const t = Date.parse(s);
  if (Number.isNaN(t)) throw new ToolError(`bad not_before: ${s}`);
  return t / 1000;
}

const get = (db, id) => db.prepare("SELECT * FROM tasks WHERE id=?").bind(id).first();

// Expire leases that must not be redelivered, and purge old finished tasks.
async function sweep(ctx) {
  const t = now();
  await ctx.db
    .prepare(`UPDATE tasks SET status='expired', lease_until=NULL, updated_at=?,
              result=json_object('error', 'lease expired before complete_task; the task may have run, check before reposting')
              WHERE status='claimed' AND lease_until<? AND
              (attempts>=? OR kind IN (SELECT value FROM json_each(?)))`)
    .bind(t, t, ctx.cfg.maxAttempts, JSON.stringify(ctx.cfg.onceKinds))
    .run();
  if (t - lastPurge > 3600) {
    await ctx.db
      .prepare("DELETE FROM tasks WHERE status IN ('done','failed','cancelled') AND updated_at<?")
      .bind(t - ctx.cfg.retentionDays * 86400)
      .run();
    lastPurge = t;
  }
}

const TOOLS = {
  async post_task(ctx, { to, kind, payload = null, key = null, not_before = null }) {
    const { db, me } = ctx;
    if (!to || !kind) throw new ToolError("to and kind are required");
    if (!ctx.agents.has(to)) throw new ToolError(`unknown recipient '${to}'; known: ${[...ctx.agents].sort().join(", ")}`);
    const allowed = ctx.cfg.allowed.get(to);
    if (allowed && !allowed.has(kind)) throw new ToolError(`'${to}' does not accept kind '${kind}'; allowed: ${[...allowed].sort().join(", ")}`);
    const nb = not_before == null ? null : parseNotBefore(not_before);
    const byKey = () => db.prepare("SELECT * FROM tasks WHERE sender=? AND key=?").bind(me, key).first();
    if (key) {
      const old = await byKey();
      if (old) return { duplicate: true, task: row(old) };
    }
    const t = now();
    const r = await db
      .prepare(`INSERT INTO tasks(id,key,sender,recipient,kind,payload,not_before,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(sender,key) DO NOTHING RETURNING *`)
      .bind(newId(), key, me, to, kind, JSON.stringify(payload ?? {}), nb, t, t)
      .first();
    if (!r) return { duplicate: true, task: row(await byKey()) };
    return { duplicate: false, task: row(r) };
  },

  async claim_task(ctx) {
    await sweep(ctx);
    const t = now();
    // Single statement, so two pollers can never claim the same task.
    const r = await ctx.db
      .prepare(`UPDATE tasks SET status='claimed', attempts=attempts+1, lease_until=?, claim_id=?, updated_at=?
                WHERE id=(SELECT id FROM tasks WHERE recipient=?
                          AND (not_before IS NULL OR not_before<=?)
                          AND (status='pending' OR (status='claimed' AND lease_until<?))
                          ORDER BY created_at LIMIT 1)
                RETURNING *`)
      .bind(t + ctx.cfg.lease, newId(), t, ctx.me, t, t)
      .first();
    return { task: row(r) };
  },

  async complete_task(ctx, { id, result = null, status = "done", claim_id = null }) {
    const { db, me } = ctx;
    if (status !== "done" && status !== "failed") throw new ToolError("status must be 'done' or 'failed'");
    await sweep(ctx);
    const r = await get(db, id);
    if (!r || r.recipient !== me) throw new ToolError(`no task '${id}' addressed to ${me}`);
    if (FINISHED.includes(r.status)) return { already_finished: true, task: row(r) };
    if (r.status === "pending") throw new ToolError(`task '${id}' is not claimed; call claim_task first`);
    if (claim_id != null && claim_id !== r.claim_id) throw new ToolError(`stale claim_id for task '${id}': it was claimed again since`);
    // 'expired' still accepts a late report, so a real result is never lost.
    const u = await db
      .prepare(`UPDATE tasks SET status=?, result=?, lease_until=NULL, updated_at=?
                WHERE id=? AND status IN ('claimed','expired') AND claim_id IS ? RETURNING *`)
      .bind(status, JSON.stringify(result), now(), id, r.claim_id)
      .first();
    return u ? { already_finished: false, task: row(u) } : { already_finished: true, task: row(await get(db, id)) };
  },

  async cancel_task(ctx, { id }) {
    const r = await get(ctx.db, id);
    if (!r || r.sender !== ctx.me) throw new ToolError(`no task '${id}' sent by ${ctx.me}`);
    const u = await ctx.db
      .prepare("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=? AND status='pending' RETURNING *")
      .bind(now(), id)
      .first();
    if (!u) throw new ToolError(`task '${id}' is ${(await get(ctx.db, id)).status}; only pending tasks can be cancelled`);
    return { task: row(u) };
  },

  async get_task(ctx, { id }) {
    await sweep(ctx);
    const r = await ctx.db.prepare("SELECT * FROM tasks WHERE id=? AND (sender=? OR recipient=?)").bind(id, ctx.me, ctx.me).first();
    if (!r) throw new ToolError(`no task '${id}' visible to ${ctx.me}`);
    return { task: row(r) };
  },

  async list_tasks(ctx, { status = null, limit = 20 }) {
    await sweep(ctx);
    const { db, me } = ctx;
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
      key: { ...S, description: "idempotency key; same sender + key = same task" },
      not_before: { ...S, description: "ISO time with offset; task is hidden from claim_task until then" } },
    ["to", "kind"], false],
  ["claim_task", "Take the oldest pending task addressed to you (leased for a while). Returns task=null if none. Pass the task's claim_id back to complete_task.", {}, [], false],
  ["complete_task", "Report the result of a task you claimed. Safe to call twice.",
    { id: S, result: { description: "any JSON" }, status: { enum: ["done", "failed"] },
      claim_id: { ...S, description: "claim_id from claim_task; refuses the report if the task was claimed again" } }, ["id"], false],
  ["cancel_task", "Cancel a task you sent that nobody has claimed yet.", { id: S }, ["id"], false],
  ["get_task", "Read one task you sent or received, including its result.", { id: S }, ["id"], true],
  ["list_tasks", "Recent tasks you sent or received, newest first.",
    { status: { enum: STATUSES }, limit: { type: "integer" } }, [], true],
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
      serverInfo: { name: "muse-mcp-bridge", version: VERSION },
      instructions: `You are '${ctx.me}'. Poll claim_task, do the work, then complete_task with the claim_id.`,
    });
  if (method === "ping") return ok({});
  if (method === "tools/list") return ok({ tools: TOOL_LIST });
  if (method === "tools/call") {
    const fn = Object.hasOwn(TOOLS, params.name) ? TOOLS[params.name] : null;
    if (!fn) return { jsonrpc: "2.0", id, error: { code: -32602, message: `unknown tool ${params.name}` } };
    let out, isError = false;
    try {
      out = await fn(ctx, params.arguments || {});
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
    const me = agentFor(request.headers.get("Authorization") || "", tokens);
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
      await ensureSchema(env.DB);
      schemaReady = true;
    }
    const ctx = { db: env.DB, me, agents: new Set(tokens.values()), cfg: config(env) };

    let out;
    // Batches run one message at a time, so a claim and a complete in one batch never race.
    if (Array.isArray(body)) {
      out = [];
      for (const m of body) if (m && typeof m === "object") { const r = await handleRpc(m, ctx); if (r) out.push(r); }
    } else if (body && typeof body === "object") out = await handleRpc(body, ctx);
    else return json({ error: "bad json" }, 400);
    return out && (!Array.isArray(out) || out.length) ? json(out) : new Response(null, { status: 202 });
  },
};
