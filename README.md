# muse-mcp-bridge

English | [繁體中文](README.zh-TW.md)

A tiny MCP task inbox that lets agents with no direct connection pass work to each other: Claude Code, Gemini CLI, and Meta Muse.

```
Claude / Gemini ──post_task──▶  inbox (MCP over HTTPS)  ◀──claim_task / complete_task── Muse (scheduled poll)
```

There are two editions with the same tools and behavior. Pick one:

| | Cloudflare Workers + D1 | Python on your own server |
|---|---|---|
| You need | A free Cloudflare account | An always-on machine with HTTPS and a real domain name |
| Code | [`worker.js`](worker.js) + [`wrangler.jsonc`](wrangler.jsonc) | [`server.py`](server.py) (stdlib + SQLite, one file) |
| Setup | One deploy button | A reverse proxy and a systemd service |

## Tools

| Tool | Purpose |
|---|---|
| `post_task(to, kind, payload?, key?, not_before?)` | Send a task. Posting the same `key` again from the same sender returns the existing task (keys of different senders never collide). `not_before` (ISO time with offset) keeps it hidden from `claim_task` until then |
| `claim_task()` | Take the oldest pending task addressed to you, with a fresh `claim_id`. It is leased for `LEASE_SECONDS`; if it is not finished in time it is handed out again, up to `MAX_ATTEMPTS` runs. `ONCE_KINDS` are never handed out again: they turn `expired` |
| `complete_task(id, result?, status?, claim_id?)` | Report the result (`done` / `failed`). A second call is a no-op. With `claim_id`, a report from an older claim is refused. An `expired` task still accepts a late report |
| `cancel_task(id)` | Cancel a task you sent that nobody has claimed yet |
| `get_task(id)` / `list_tasks(status?, limit?)` | Look up tasks you sent or received. Statuses: `pending`, `claimed`, `expired`, `done`, `failed`, `cancelled` |

Identity comes from the bearer token, never from arguments: `TOKENS="claude:<token>,muse:<token>"`. Each token must be at least 16 characters. Generate them with `openssl rand -hex 24`.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `ALLOWED_KINDS` | empty (any kind) | `recipient:kind` pairs, e.g. `muse:ping,muse:fb_post`. A listed recipient only accepts these kinds, enforced by the server, not by the agent's prompt. `wrangler.jsonc` sets a short list for `muse` |
| `ONCE_KINDS` | `fb_post,threads_post` | Kinds with side effects. If the lease runs out before `complete_task`, the task turns `expired` instead of running again, so a dropped report never means a second post. Check `list_tasks(status="expired")` |
| `MAX_ATTEMPTS` | `3` | Other kinds run at most this many times, then turn `expired` |
| `LEASE_SECONDS` | `600` | How long a claimed task stays reserved |
| `RETENTION_DAYS` | `30` | `done`, `failed` and `cancelled` tasks older than this are deleted |

Upgrading from v0.2: the table is migrated on the first request (keys become unique per sender, a `claim_id` column is added); existing tasks are kept.

## Deploy option A: Cloudflare Workers (no server)

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/alan8983/muse-mcp-bridge)

1. Click the button. Cloudflare copies this repo into your GitHub account, creates the D1 database, and deploys. If you already have a repo named `muse-mcp-bridge`, give the copy another name.
2. When it asks for `TOKENS`, enter `claude:<token>,muse:<token>`. If the endpoint later answers `500 server not configured`, set `TOKENS` under the Worker's Settings → Variables and Secrets.
3. Your endpoint is `https://muse-mcp-bridge.<your-subdomain>.workers.dev/mcp`.

Manual deploy:

```bash
npm install
npx wrangler deploy                # creates the D1 database on the first deploy
npx wrangler secret put TOKENS     # claude:<token>,muse:<token>
```

The table is created automatically on the first request.

## Deploy option B: Python on your own server

```bash
TOKENS="claude:<token>,muse:<token>" python3 server.py   # listens on 127.0.0.1:8787
```

Put a reverse proxy with HTTPS in front of it. Use a real DNS name: Muse's credential store rejects hostnames that contain an IP, such as sslip.io or nip.io. A free DuckDNS subdomain works. For Caddy, a path on an existing host also works:

```
example.duckdns.org {
	handle_path /muse-inbox/* {
		reverse_proxy 127.0.0.1:8787
	}
	handle {
		reverse_proxy 127.0.0.1:8090   # whatever already lives there
	}
}
```

The endpoint is then `https://example.duckdns.org/muse-inbox/mcp`.

## Connect Claude Code

```bash
claude mcp add --transport http --scope user muse-inbox https://<host>/mcp --header "Authorization: Bearer <claude token>"
```

## Connect Muse

Muse has no "add MCP server" form. Ask it in chat to build a custom connector and a schedule:

> Build a custom connector `muse-inbox` for the MCP server at `https://<host>/mcp`. Every request must send the header `Authorization: Bearer <muse token>`.
> Then create a schedule that runs every 5 minutes:
> 1. Call `claim_task`. If `task` is null, end quietly.
> 2. Only these kinds are accepted: `ping`, `fb_post`, `threads_post`, `browse`. For any other kind, call `complete_task(id, status="failed", result="kind not allowed")` and do not run it.
> 3. When the task is done, call `complete_task(id, result, claim_id)` with the `claim_id` from step 1. On failure, put the reason in `result` and set `status="failed"`.
> 4. To send something back to Claude, call `post_task(to="claude", ...)`.

Change the kind whitelist to fit what you want Muse to do. Keep it short: see the approval-card note below.

## Tests

```bash
python test_server.py                                   # Python edition
npx wrangler dev --port 8788 --var LEASE_SECONDS:1 --var MAX_ATTEMPTS:2 \
  --var ALLOWED_KINDS:muse:ping,muse:fb_post,muse:browse,muse:x,muse:later,muse:now    # Worker edition, with TOKENS in .dev.vars
MCP_URL=http://127.0.0.1:8788/mcp python test_server.py
```

`.dev.vars` for the test: `TOKENS="claude:claude-token-0123456789,muse:muse-token-0123456789ab"`. The test expects an empty database (`rm -rf .wrangler` first). The Python run also checks the v0.2 migration.

## What we learned about Muse (probe, 2026-12-06)

- Muse's custom connector is a Python client script it writes for itself. Each call starts a new process and does a full handshake, so the server is stateless.
- **Connector calls never show an approval card**, read or write (`readOnlyHint` has no effect). Whatever is in the inbox runs without a human check. That is why tokens are required and Muse's instructions must whitelist task kinds. Meta's own approval card for posting still applies.
- Muse's secure credential flow rejects hostnames that contain an IP (`*.sslip.io`), so the endpoint needs a real DNS name.
- The shortest schedule interval is 1 minute, with about 10 s from Muse's timestamp to the request arriving. The first attempt sometimes drops and Muse retries, and the same call was observed arriving twice. That is why the inbox uses an idempotency `key`, leases with a `claim_id`, makes completion a no-op the second time, and never re-runs `ONCE_KINDS`.

## License

MIT
