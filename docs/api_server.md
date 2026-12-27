# FastAPI API Server Overview

**Last Updated:** June 19, 2026  
**Latest Commit:** `24f74c0fa88230d741f8b0397cb4056776c4614d`

---

## 1. Introduction
The **API Server** ([api_server](../market-watch-bot/api_server)) is the FastAPI control and data access layer. It exposes route groups for querying system states (news, events, alert decisions, watchlists, maintenance stats) and mutating configurations.

---

## 2. API Security & Write Authentication
The API server includes a middleware configuration in [main.py](../market-watch-bot/api_server/app/main.py) to secure state-modifying endpoints:

- **Read Operations (`GET`)**: Open and fast, allowing dashboard UI components to pull data without credentials.
- **Mutating Operations (`POST`, `PATCH`, `PUT`, `DELETE`)**: Guarded by an HTTP middleware requiring a Bearer Authentication token matching the backend `API_AUTH_TOKEN` (configured in `.env`). A missing token yields `401 Unauthorized`, an invalid token `403 Forbidden`, and an unconfigured server-side `API_AUTH_TOKEN` `503 Service Unavailable`.
- **MCP (`/mcp`)**: Exempt from the write check above. It checks `MCP_AUTH_TOKEN` instead, or accepts only local network requests when that is unset; see [section 5](#5-mcp-server-for-other-agents).
- **CORS**: Configured from `api_cors_origins` plus a regex allowing `localhost`/LAN origins on port `5173` (the Vite dev/dashboard port), with credentials enabled.

---

## 3. Decoupled Processing Pipeline
A strict architectural rule is that HTTP handlers **must not block on worker pipelines** during HTTP cycles. Doing so would lead to HTTP timeouts due to the latency of third-party LLM and Web Search calls.

Instead, when an action is requested (e.g. testing an alert channel, reclustering news, running an investigation), the route handler inserts a `BotCommand` record into the database:

```mermaid
sequenceDiagram
    participant UI as React Dashboard
    participant API as FastAPI Server
    participant DB as PostgreSQL
    participant Worker as Bot Worker

    UI->>API: POST /bot/commands { type: "source.fetch" }
    API->>DB: INSERT INTO bot_commands (status='pending')
    API-->>UI: 201 Created (Command ID & pending status)
    
    loop Background Polling
        Worker->>DB: SELECT FOR UPDATE SKIP LOCKED
        DB-->>Worker: Claim pending command (status='running')
        Worker->>Worker: Execute command handler
        Worker->>DB: UPDATE bot_commands (status='succeeded', result=...)
    end

    loop UI Progress Check
        UI->>API: GET /bot/commands/{id}
        API->>DB: Query command status
        DB-->>API: Command status (running -> succeeded)
        API-->>UI: 200 OK (Command results)
    end
```

---

## 4. API Route Groups
API routes are split under the [routers](../market-watch-bot/api_server/app/api/routers) directory:

All routers are mounted at the root (there is **no** global `/api` prefix); each route declares its own path, e.g. `/bot/commands`.

| Route Group | Path Prefix | Description |
| :--- | :--- | :--- |
| **Health Router** | `/health`, `/ready` | Liveness and readiness probes used by Docker healthchecks ([health.py](../market-watch-bot/api_server/app/api/routers/health.py)). |
| **Bot Router** | `/bot` | Queue, list, and inspect commands, and read worker run status including heartbeat liveness/staleness ([bot.py](../market-watch-bot/api_server/app/api/routers/bot.py)). Manual `event.recluster` / `event.split` / `event.merge` / `event.rescore` actions are queued here as bot commands. |
| **Jobs Router** | `/jobs` | Inspect background `JobRun` history and execution outcomes ([jobs.py](../market-watch-bot/api_server/app/api/routers/jobs.py)). |
| **News Router** | `/news` | Browse normalized news items, query domains, and view entity tags ([news.py](../market-watch-bot/api_server/app/api/routers/news.py)). |
| **Discussion Router** | `/discussion/chat`, `/discussion/settings` | Authenticated, synchronous, ephemeral article-grounded chat. It semantically ranks ingested articles, groups them by event (`discussion.event_limit` events with up to `discussion.articles_per_event` articles each; not-yet-clustered articles stand alone), from a fixed rolling timeframe, the configured maximum (`max`), or a window an LLM infers from the question (`auto`, calendar days in `bot.timezone`), and uses the configured LLM without persisting prompts or answers. Responses include the `context_window` searched; `/discussion/settings` returns the `discussion` limits from `settings.yml`. |
| **Events Router** | `/events` | Read-only timelines, event detail, score history (`/score-history/{id}`), and an SSE live stream (`/events/stream`). Mutations (recluster/split/merge/rescore) are issued via the Bot Router as queued commands ([events.py](../market-watch-bot/api_server/app/api/routers/events.py)). |
| **Alerts Router** | `/alerts` | Alert decisions, acknowledge/dismiss, plus alert channels and suppression rules ([alerts.py](../market-watch-bot/api_server/app/api/routers/alerts.py)). |
| **Digests Router** | `/digests` | Preview and inspect aggregated daily/weekly digest records ([digests.py](../market-watch-bot/api_server/app/api/routers/digests.py)). |
| **Market Router** | `/market` | Query recorded market moves and price-action windows ([market.py](../market-watch-bot/api_server/app/api/routers/market.py)). |
| **Investigations Router** | `/investigations` | List agentic investigation runs and their synthesized findings ([investigations.py](../market-watch-bot/api_server/app/api/routers/investigations.py)). |
| **Watchlist Router** | `/watchlist` | Create, update, and delete watch entries and symbols ([watchlist.py](../market-watch-bot/api_server/app/api/routers/watchlist.py)). |
| **Settings Router** | `/settings` | Read/update the alert policy (`/settings/alert-policy`) read configuration/scoring presets (`/settings/presets`), and GET/PUT shared watched topics (`/settings/watched-topics`, `{topics: string[]}`; up to 30 unique trimmed phrases of 1–300 characters) ([settings.py](../market-watch-bot/api_server/app/api/routers/settings.py)). |
| **Sources Router** | `/sources` | Manage news sources, trigger fetches, and preview article text extraction ([sources.py](../market-watch-bot/api_server/app/api/routers/sources.py)). |
| **Maintenance Router** | `/maintenance` | Pull metrics, view LLM tokens and costs, audit embeddings coverage, and review logs ([maintenance.py](../market-watch-bot/api_server/app/api/routers/maintenance.py)). |

---

## 5. MCP Server for Other Agents
[mcp_server.py](../market-watch-bot/api_server/app/mcp_server.py) serves read-only tools over Streamable HTTP at `/mcp`, with queries in [intelligence.py](../market-watch-bot/api_server/app/services/intelligence.py).

| Tool | Returns |
| :--- | :--- |
| `search_market_news` | Articles matching a topic by meaning, grouped by event (last 7 days by default). |
| `list_events` | Events by score or recency, filtered by period, market segment, ticker, or minimum score (last 24 hours by default). |
| `get_event` | One event with its articles, price moves, and investigation findings. |
| `get_article` | Stored article text, in pages. |
| `get_market_moves` | Recorded price moves, 1-day by default; the latest snapshot per asset, or the full history. |
| `get_watchlist` | Enabled watchlist entries, optionally with recent matching events. |

**Local network**: this machine and devices on private addresses (such as `192.168.x.x`) need no token when `MCP_AUTH_TOKEN` is unset. With Claude Code:

```bash
claude mcp add --transport http market-watch http://localhost:8000/mcp
```

From another device, use the server's address or local hostname instead of `localhost`.

**From the internet or behind a proxy**: set `MCP_AUTH_TOKEN` in the API server's environment and restart. Every request then needs it, including local ones. Use a different value from `API_AUTH_TOKEN`, which allows writes; `openssl rand -hex 32` generates one. Give the client the URL and an `Authorization: Bearer <MCP_AUTH_TOKEN>` header:

```bash
claude mcp add --transport http market-watch http://localhost:8030/mcp --header "Authorization: Bearer $MCP_AUTH_TOKEN"
```

Clients that only support OAuth sign-in cannot connect.

**Cost**: each `search_market_news` call makes one paid embedding request. `mcp.search_requests_per_minute` in `settings.yml` caps them per API server process. The other tools only read the database.

**Public access**: always set `MCP_AUTH_TOKEN` first. A proxy, or Docker port forwarding on some setups, can make internet requests look local; the server refuses those with forwarding headers, but not every proxy adds them, and Docker does not. REST `GET` routes need no token, so a reverse proxy should expose only `/mcp`, over HTTPS.
