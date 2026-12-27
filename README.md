# Garmin MCP Server

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io) server that gives Claude real-time access to your Garmin Connect data for training analysis.

Ask Claude questions like *"How was my recovery this week?"*, *"Am I ready for a hard session today?"*, or *"Show me my HRV trend over the last month"* — and it will pull live data from your Garmin account to answer.

## Available Tools

| Tool | Description |
|------|-------------|
| `get_recent_activities` | Recent activities with distance, duration, HR, and pace |
| `get_activity_detail` | Full detail for a single activity including lap splits and HR zone breakdown |
| `get_activities_in_range` | Activities between two dates, optionally filtered by type |
| `get_hrv_trend` | HRV over recent days with 7-day rolling average |
| `get_sleep_history` | Sleep scores, total duration, and time in each sleep stage |
| `get_body_battery` | Daily Body Battery highs, lows, charged, and drained values |
| `get_resting_hr_trend` | Resting heart rate trend |
| `get_training_status` | VO2 max, training load, readiness score, and recovery time |
| `get_race_predictions` | Predicted finish times for 5K, 10K, half marathon, marathon |
| `get_weekly_summary` | Composite weekly summary: activities, distance, avg sleep, avg RHR |
| `get_recovery_snapshot` | All key recovery metrics in one call — use this first for readiness questions |
| `get_weight_trend` | Daily weights with min/max/average/change summary |
| `get_body_composition` | Body fat %, muscle mass, bone mass, visceral fat, metabolic age (requires Garmin smart scale) |

---

## Data sources

The server can use two sources, and works best with both:

| Source | Configure with | Provides |
|--------|----------------|----------|
| [Garmin Connect Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api/) (official, read-only) | `GARMIN_PERSONAL_API_KEY` | Activities, daily health, sleep, HRV, Body Battery, stress, steps, VO2 max, fitness age, weight |
| [garminconnect](https://github.com/cyberjunky/python-garminconnect) (unofficial) | `GARMIN_EMAIL`, `GARMIN_PASSWORD` | Laps, GPS and HR traces, typed splits, weather, gear, intraday steps, readiness, training status, race predictions, endurance score, lactate threshold, personal records, training plans, workouts and workout uploads |

- **Both set:** the official API is used wherever it has the data, and garminconnect covers the rest. If an official request fails, the server falls back to garminconnect.
- **Only the key set:** no Garmin password is stored. Tools that need garminconnect return a `not_configured` message.
- **Only email and password set:** everything goes through garminconnect, as before.

Create a key on the Personal API Key page in Garmin Connect Web. Garmin shows it once, and it expires after at most one year. The Personal API is for personal, non-commercial use.

---

## Option A — Local (Claude Desktop, stdio)

Best for a single machine. Claude Desktop spawns the server as a local process.

### Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Garmin Connect account

### Setup

```bash
git clone https://github.com/paulmona/GarminConnectMCP.git
cd GarminConnectMCP
uv sync
```

### Claude Desktop config

**macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
**Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/absolute/path/to/uv",
      "args": [
        "run",
        "--directory",
        "/absolute/path/to/GarminConnectMCP",
        "garmin-mcp"
      ],
      "env": {
        "GARMIN_EMAIL": "your@email.com",
        "GARMIN_PASSWORD": "yourpassword"
      }
    }
  }
}
```

Use the full path to `uv` (find it with `which uv`). Quit and relaunch Claude Desktop — a hammer icon confirms the 13 tools are loaded.

---

## Option B — Docker (SSE, remote-friendly)

Best for running on a home server or NAS so Claude on any device (Desktop, mobile, web) can reach it.

> **Tip:** If you use Cloudflare Tunnel (`cloudflared`) to expose your container to the internet, make sure your Cloudflare zone's **Bot Fight Mode** / **AI Bot Prevention** is not blocking MCP requests. You can check this in **Cloudflare Dashboard → Security → Bots**. Use **Workers Observability** or **Cloudflare Logs** to verify requests are reaching your origin — Cloudflare may silently block requests it classifies as automated.

### Requirements

- Docker and Docker Compose
- Garmin Connect account

### Setup

```bash
git clone https://github.com/paulmona/GarminConnectMCP.git
cd GarminConnectMCP
cp .env.example .env
# Edit .env and fill in your Garmin credentials
docker compose up -d
```

Or pull directly from Docker Hub (no clone needed):

```bash
GARMIN_EMAIL=your@email.com GARMIN_PASSWORD=yourpassword \
  docker run -d -p 8000:8000 \
  -e GARMIN_EMAIL -e GARMIN_PASSWORD -e MCP_MODE=sse \
  -v garmin-session:/app/config/.session \
  paulmon/garmin-connect-mcp:latest
```

### Claude Desktop config

```json
{
  "mcpServers": {
    "garmin": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

Replace `localhost` with your server's IP or hostname if running remotely.

### Environment variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GARMIN_PERSONAL_API_KEY` | One of the two sources | — | Key for Garmin's official Personal API |
| `GARMIN_EMAIL` | One of the two sources | — | Garmin Connect email, for garminconnect |
| `GARMIN_PASSWORD` | With `GARMIN_EMAIL` | — | Garmin Connect password |
| `MCP_MODE` | No | `stdio` | Set to `sse` for Docker/remote |
| `MCP_API_KEY` | No | — | Bearer token; enables OAuth server. Strongly recommended when exposing over the internet |
| `MCP_TOTP_SECRET` | Yes (when `MCP_API_KEY` set) | — | Base32 TOTP secret for 2FA on OAuth `/authorize`. Required to prevent unauthorized token issuance. Generate with: `python3 -c "import pyotp; print(pyotp.random_base32())"` |
| `MCP_SERVER_URL` | No | `http://localhost:8000` | Public base URL for OAuth issuer/resource metadata |
| `MCP_DEBUG` | No | — | Set to `true` to log full OAuth token bodies and Bearer token prefixes. Off by default to prevent secret leakage in logs |
| `MCP_HOST` | No | `0.0.0.0` | SSE bind address |
| `MCP_PORT` | No | `8000` | SSE port |

---

## Project Structure

```
src/garmin_mcp/
├── server.py          # MCP server — 13 tool definitions
├── garmin_client.py   # Chooses the data source; garminconnect auth and session caching
├── personal_api.py    # HTTP client for Garmin's official Personal API
├── hybrid_api.py      # Maps garminconnect calls to the official API, with fallback
├── config.py          # Settings loader (reads env vars)
└── tools/
    ├── activities.py  # Activity tools
    ├── health.py      # HRV, sleep, body battery, resting HR tools
    ├── training.py    # Training status, race predictions, weekly summary, recovery snapshot
    └── body.py        # Weight trend and body composition tools

Dockerfile             # Production image (python3.13-bookworm-slim + uv)
docker-compose.yml     # Compose config with session volume
```

## Security

Credentials are passed via environment variables and never stored on disk or committed to git. OAuth session tokens are cached in `config/.session/` with owner-only permissions (or in a Docker volume). When `MCP_API_KEY` is set, the server enforces Bearer token authentication on all requests and exposes a full OAuth 2.0 PKCE server for claude.ai remote MCP. `MCP_TOTP_SECRET` is **required** in this mode — it gates the `/authorize` endpoint behind a 6-digit authenticator code, preventing unauthorized OAuth token issuance. See [SECURITY.md](SECURITY.md) for the full security model.

## Running Tests

```bash
uv sync --extra dev
uv run pytest
```

## License

MIT
