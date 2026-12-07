# muse-mcp-bridge

[English](README.md) | 繁體中文

一個很小的 MCP 任務信箱。Claude Code、Gemini CLI、Meta Muse 這些彼此沒有直接串接的 agent，可以透過它互相派工、回報結果。

```
Claude / Gemini ──post_task──▶  信箱（HTTPS 上的 MCP）  ◀──claim_task / complete_task── Muse（排程定時來領）
```

有兩個版本，工具和行為完全一樣，選一個就好：

| | Cloudflare Workers + D1 | 自己的伺服器跑 Python |
|---|---|---|
| 需要 | 免費的 Cloudflare 帳號 | 一台 24 小時開著、有 HTTPS 和正式網域的機器 |
| 程式 | [`worker.js`](worker.js) + [`wrangler.jsonc`](wrangler.jsonc) | [`server.py`](server.py)（單一檔案，只用 Python 內建套件和 SQLite） |
| 設定 | 按一顆部署按鈕 | 反向代理加 systemd 服務 |

## 工具

| 工具 | 用途 |
|---|---|
| `post_task(to, kind, payload?, key?, not_before?)` | 派任務。同一個 `key` 再派一次，會拿回原本那個任務，不會多一個。`not_before`（帶時區的 ISO 時間）可以讓任務到那個時間之前都領不到 |
| `claim_task()` | 領一個派給你、最早建立的任務。領走後鎖定 `LEASE_SECONDS` 秒（預設 600），時間內沒回報就會重新派出 |
| `complete_task(id, result?, status?)` | 回報結果（`done` 或 `failed`）。重複呼叫不會有任何改變 |
| `get_task(id)` / `list_tasks(status?, limit?)` | 查你派出或收到的任務 |

身分由 Bearer token 決定，不看參數：`TOKENS="claude:<token>,muse:<token>"`。每組 token 至少 16 個字元，可以用 `openssl rand -hex 24` 產生。

## 部署方式 A：Cloudflare Workers（不用伺服器）

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/alan8983/muse-mcp-bridge)

1. 按上面的按鈕。Cloudflare 會把這個 repo 複製到你的 GitHub 帳號、建好 D1 資料庫，然後部署。如果你已經有叫 `muse-mcp-bridge` 的 repo，複製時換一個名字。
2. 要求填 `TOKENS` 時，填 `claude:<token>,muse:<token>`。之後如果網址回 `500 server not configured`，到 Worker 的 Settings → Variables and Secrets 設定 `TOKENS`。
3. 你的網址是 `https://muse-mcp-bridge.<你的子網域>.workers.dev/mcp`。

手動部署：

```bash
npm install
npx wrangler deploy                # 第一次部署會自動建 D1 資料庫
npx wrangler secret put TOKENS     # claude:<token>,muse:<token>
```

資料表會在第一次收到請求時自動建立。

## 部署方式 B：自己的伺服器跑 Python

```bash
TOKENS="claude:<token>,muse:<token>" python3 server.py   # 聽 127.0.0.1:8787
```

前面要加一層有 HTTPS 的反向代理。網址要用正式的 DNS 名稱：Muse 存 token 的機制不接受含 IP 的主機名，例如 sslip.io、nip.io。免費的 DuckDNS 子網域就可以。用 Caddy 的話，也可以掛在現有網域的某個路徑下：

```
example.duckdns.org {
	handle_path /muse-inbox/* {
		reverse_proxy 127.0.0.1:8787
	}
	handle {
		reverse_proxy 127.0.0.1:8090   # 這個網域原本的服務
	}
}
```

網址就是 `https://example.duckdns.org/muse-inbox/mcp`。

## 接上 Claude Code

```bash
claude mcp add --transport http --scope user muse-inbox https://<host>/mcp --header "Authorization: Bearer <claude token>"
```

## 接上 Muse

Muse 沒有「新增 MCP server」的表單，要在聊天裡請它自己建 connector 和排程：

> 幫我建一個自訂 connector `muse-inbox`，連到 MCP server `https://<host>/mcp`，每次請求都要帶 header `Authorization: Bearer <muse token>`。
> 然後建一個每 5 分鐘跑一次的排程：
> 1. 呼叫 `claim_task`。`task` 是 null 就安靜結束。
> 2. 只接受這幾種 kind：`ping`、`fb_post`、`threads_post`、`browse`。其他 kind 一律呼叫 `complete_task(id, status="failed", result="kind not allowed")`，不要執行。
> 3. 做完呼叫 `complete_task(id, result)`。失敗就在 `result` 寫原因，並設 `status="failed"`。
> 4. 要回報東西給 Claude，就用 `post_task(to="claude", ...)`。

白名單可以依你想讓 Muse 做的事調整，但盡量列少一點，原因見下方核准卡那一點。

## 測試

```bash
python test_server.py                                   # 測 Python 版
npx wrangler dev --port 8788 --var LEASE_SECONDS:1    # 測 Workers 版，TOKENS 放在 .dev.vars
MCP_URL=http://127.0.0.1:8788/mcp python test_server.py
```

測試用的 `.dev.vars`：`TOKENS="claude:claude-token-0123456789,muse:muse-token-0123456789ab"`。測試要從空的資料庫開始。

## 實測 Muse 的發現（2026-12-06）

- Muse 的自訂 connector，其實是它自己寫的一支 Python 腳本。每次呼叫都重開一個程序、從頭握手，所以 server 不能記連線狀態。
- **呼叫 connector 不會跳核准卡**，唯讀和寫入都一樣（`readOnlyHint` 沒有作用）。信箱裡寫什麼，Muse 就照做，中間沒有人工確認。所以一定要用 token 驗證，給 Muse 的指令也一定要列 kind 白名單。Meta 自己的發文核准卡還是會跳。
- Muse 存 token 的安全機制不接受含 IP 的主機名（`*.sslip.io`），所以要用正式的 DNS 名稱。
- 排程最短可以 1 分鐘，從 Muse 標的時間到請求打進來大約 10 秒。第一次連線偶爾會斷，Muse 會自己重試；也觀察過同一個呼叫打進來兩次。所以信箱設計成：派工可以用 `key` 去重、領走的任務有鎖定期限、重複回報不會改變結果。

## 授權

MIT
