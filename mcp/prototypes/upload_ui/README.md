# MCP Apps upload prototype (throwaway)

Answers one question before hosted implementation (implementation plan §10 A-3): can one shared
MCP Apps UI pick a file, PUT its bytes to the server, and call tools afterwards in chatgpt.com,
ChatGPT Desktop, claude.ai and Claude Desktop? No models, queue, expiry or Nginx. Not part of the
local stdio server; delete this folder after the decision.

- `server.py`: `mcp` low-level server (the repo pin, now `mcp==1.29.1`) over Streamable HTTP at `/mcp`, plus `PUT /uploads/<id>`
  and `GET /downloads/<id>`. Tools: `open_upload_ui` (UI), `create_upload` (`_meta.ui.visibility=["app"]`),
  `submit_test_upload` (mock submit; reports stored size/SHA-256).
- `ui.html`: plain HTML/JS. The official `@modelcontextprotocol/ext-apps` 2.0.4 `App` bridge (MIT) is
  inlined at serve time from `vendor/`. All values are shown with `textContent`.
- `vendor/` and `data/` are ignored by Git. Uploaded files stay in `data/` until you delete it.

## Run

From `C-MAGE/mcp/prototypes/upload_ui`. Needs the host env from `uv sync --project mcp --frozen`, npm and ngrok.

```sh
# Once: fetch the official bridge bundle (already present if vendor/package exists).
npm pack @modelcontextprotocol/ext-apps@2.0.4 && mkdir -p vendor && tar xzf modelcontextprotocol-ext-apps-2.0.4.tgz -C vendor && rm modelcontextprotocol-ext-apps-2.0.4.tgz
```

```sh
# Terminal 1: public HTTPS tunnel. Copy the https://... forwarding URL.
ngrok http 8765
```

```sh
# Terminal 2: start the server with that URL (no path, no trailing slash).
../../.venv/bin/python server.py --public-base-url https://YOUR_NGROK_DOMAIN
```

If the CASCADE tunnel (`ngrok http 8080`) is running and your ngrok plan allows only one tunnel,
stop it first. Register `https://YOUR_NGROK_DOMAIN/mcp` as a custom MCP server/connector with
**no authentication** in each client. Restarting ngrok changes the URL: restart the server and
re-register.

## Test in each client

1. Prompt: `Use the C-MAGE upload prototype to open the upload panel.`
2. In the panel: pick a PDF/PNG/JPEG, choose the image type, click **Upload and submit**.
3. Click **Send result to chat**, then **Open download link**.
4. Copy the whole log text from the panel and note the client, app version, OS and date.

| Check | Log line to look for |
|---|---|
| Panel renders | the panel appears at all |
| Bridge works | `bridge connected` (not `FAILED`) |
| File picker opens | `picked: <name>` |
| Upload reaches server | `PUT 200` |
| Bytes intact | `server sha256 matches local: true` |
| Tool call after upload | `RESULT: upload + submit OK` |
| Host message (optional) | `sendMessage OK` |
| Link/download (optional) | `openLink OK` and the file downloads |
| Upload origin | `origin_seen` value inside the `submit:` line (needed for the CORS policy) |

A client that fails a required row (first six) cannot use the planned upload UI as is.
