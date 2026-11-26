# TabAI

OpenAI-compatible Chrome CDP bridge with a Discord-styled web client, local browser history, and instant Cloudflare Quick Tunnel support.

## Features

- **Single-Command Launch (`python proxy.py`)**: Starts Google Chrome with remote debugging (`9222`), opens the active chat preset tab, starts the FastAPI bridge (`8008`), and launches Cloudflare Quick Tunnel (`trycloudflare.com`).
- **Discord-Styled Interface**: Channel-based local conversation sidebar, flat message stream, collapsible reasoning embeds, syntax-highlighted code blocks, Dark & Light Discord themes, and two-pane User Settings.
- **100% Local Browser History**: Conversations are stored in the client browser (`IndexedDB`) with search, channel rename, delete, Markdown export, and full JSON export.
- **OpenAI-Compatible API (`/v1/models`, `/v1/chat/completions`)**: Supports SSE streaming (`stream: true`), non-streaming JSON responses, request serialization, generation cancellation (`/api/chat/cancel`), and optional `tai_...` API keys.
- **Cloudflare Public Tunnels**:
  - **Quick Tunnel (default)**: Zero-account HTTPS `trycloudflare.com` URL started automatically on launch.
  - **Fixed Named Tunnel (optional)**: Persistent domain via a Cloudflare Zero Trust tunnel token.
- **Browser Presets**: ChatGPT, DeepSeek (`<think>` block parsing), Claude, Generic, and Auto-Detect.

---

## Requirements

- Python 3.10+
- Google Chrome installed locally
- Python dependencies:
  ```bash
  pip install -r requirements.txt
  ```

---

## Quick Start

```bash
git clone https://github.com/harik90/TabAI.git
cd TabAI
pip install -r requirements.txt
python proxy.py
```

On startup, TabAI automatically:
1. Checks Chrome CDP at `http://127.0.0.1:9222` and opens your active preset URL (`chatgpt.com`, `chat.deepseek.com`, or `claude.ai`) if not already open.
2. Starts the local web UI and `/v1` API at `http://127.0.0.1:8008`.
3. Starts Cloudflare Quick Tunnel (auto-downloads portable `cloudflared` on Windows if missing) and logs the live `https://*.trycloudflare.com` URL.

---

## API Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Serves the TabAI web UI |
| `GET` | `/health` | Returns proxy status, CDP connectivity, active tab info, and tunnel status |
| `POST` | `/api/chrome/launch` | Launches Chrome CDP or opens the active preset chat tab |
| `GET` / `POST` | `/api/presets`, `/api/presets/select` | Lists or switches the active browser preset |
| `GET` / `POST` / `DELETE` | `/api/keys`, `/api/keys/{id}`, `/api/keys/settings` | Manages optional `tai_...` API keys |
| `GET` / `POST` | `/api/tunnel/status`, `/start`, `/stop`, `/config` | Manages Cloudflare Quick or Named tunnels |
| `GET` | `/v1/models` | Lists available OpenAI-compatible model IDs |
| `POST` | `/v1/chat/completions` | Proxies chat completions to the active Chrome tab |
| `POST` | `/api/chat/cancel` | Cancels in-flight streaming and clicks Stop in the active tab |

---

## Security

- Public frontend access allows chatting openly while storing history locally in each visitor's browser.
- Host configuration endpoints (`/api/chrome/launch`, `/api/keys`, `/api/tunnel/*`, `/api/presets/select`) are restricted to localhost (`127.0.0.1`) unless authenticated with an API key.
- Local secrets (`api_keys.json`, `tunnel_config.json`) and runtime caches are ignored via [.gitignore](.gitignore).
