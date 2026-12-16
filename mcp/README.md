# C-MAGE MCP

Extract chemical structures from one PDF, PNG/JPEG figure, or single-molecule
crop through an MCP client. Results include CXSMILES, confidence scores, structure
images, Excel, CSV, JSON, and ZIP files.

- [C-MAGE Local MCP](#c-mage-local-mcp): the local stdio server for Codex Desktop or
  Claude Desktop. Most users need only this.
- [Local test for C-MAGE Hosted HTTP MCP](#local-test-for-c-mage-hosted-http-mcp): for C-CAS
  developers, the hosted HTTP server run locally behind mcp-infra and ngrok.

For runtime internals, troubleshooting, tests, and platform validation, see
[README_details.md](README_details.md).

## C-MAGE Local MCP

### 0. Requirements

- **macOS/Linux:** [uv](https://docs.astral.sh/uv/getting-started/installation/),
  Git, Docker Desktop on macOS or a local Docker engine on Linux.
  Use a terminal with a POSIX shell for the `sh` commands below.
- **Windows 11 x64:** Windows uv and Git, Docker Desktop with **WSL 2 backend and
  Linux containers**. Enable hardware
  virtualization and install/update WSL following
  [Docker's Windows setup](https://docs.docker.com/desktop/setup/install/windows-install/).
  Run the `powershell` commands in **Windows PowerShell**, with the project and
  input/results folders on local NTFS outside OneDrive. WSL runs Docker's Linux
  backend; this guide uses Windows Python and Windows paths for the host launcher.
- **MCP client**: Tested in both ChatGPT Codex Desktop and Claude Desktop. Note that for the MCP
  connection, Codex Desktop requires a plan subscription, but Claude Desktop allows a free-tier to use.

**Computation runs on CPU**. Internet is needed during installation. Allow disk space for about 2.3 GiB of models, an 18 GiB image, build cache, and results. Apple Silicon uses ARM64;
Intel/AMD uses AMD64. uv automatically selects Python 3.12 for the host launcher;
scientific dependencies are installed inside Docker.

Starting memory recommendations for one connected client: `per_request` → 16 GiB
host RAM / 12 GB Docker allocation; `resident` → 24 GiB / 14 GB. These are starting
estimates; see [model-mode details](README_details.md#model-loading-mode).
On Windows with WSL 2, ensure the WSL VM memory limit also allows this allocation.

### 1. Install — all steps, in order

Start Docker first. Run the following from the **C-MAGE repository root**, the folder
containing `mcp/`. Use the block for your operating system; stop if a command fails.

```sh
# Install the host launcher environment; uv selects Python 3.12 automatically.
uv sync --project mcp --frozen

# Download models or reuse an existing snapshot.
# macOS/Linux
mcp/.venv/bin/python mcp/scripts/prepare_models.py --output mcp/models
# Windows 11 (powershell)
.\mcp\.venv\Scripts\python.exe mcp/scripts/prepare_models.py --output mcp/models

# Verify downloaded models
# macOS/Linux
mcp/.venv/bin/python mcp/scripts/prepare_models.py --output mcp/models --verify
# Windows 11 (powershell)
.\mcp\.venv\Scripts\python.exe mcp/scripts/prepare_models.py --output mcp/models --verify

# Build the runtime image; the final dot is required.
docker build --provenance=false -f mcp/Dockerfile -t cmage-local .

# Check the image offline in a temporary container that exits automatically.
docker run --rm --pull=never --network=none \
  --entrypoint /opt/control/bin/python cmage-local \
  -c 'print("C-MAGE runtime image ready")'
```

For initial setup, copy the model-mode template. If `mcp/.env` already exists,
edit it instead:

```sh
cp mcp/.env.example mcp/.env
```

Keep one active `CMAGE_MODEL_MODE` assignment in `mcp/.env`:

- `per_request` (default): loads required models for each job; lower memory use.
- `resident`: keeps models loaded for repeated jobs; faster, with higher memory use.

### 2. Configure your desktop client

These Docker commands work in both POSIX shells and PowerShell. Copy their outputs
into the configuration:

```sh
# --image: copy the full sha256:... value.
docker image inspect cmage-local --format '{{.Id}}'

# --context: copy the local context name.
docker context show

# --docker: copy the Docker executable path
# macOS / Linux
command -v docker
# Windows 11 (powershell)
(Get-Command docker.exe).Source
```

Choose your MCP client below. Replace **all** example paths with your actual absolute
paths, including the project path printed during installation, and replace the image ID.
On Linux, use your actual Docker executable/context, often `/usr/bin/docker` and
`default`. After rebuilding the image, update `--image` in your client settings.

#### Windows paths in both client configurations

Use Windows absolute paths with **forward slashes (/)** inside JSON/TOML double-quoted strings, for example, `"C:/projects/C-MAGE/mcp/scripts/launch_local.py"`. If using backslashes in JSON or
TOML double-quoted strings, write `\\`. Althernativelly, use backslashes with single-quoted strings (e.g., `'C:\projects\C-MAGE\mcp\scripts\launch_local.py'`). Spaces are supported inside one string value; do not add extra quote characters inside its value. Folder names must not contain commas.

The host Python executable is `C:/projects/C-MAGE/mcp/.venv/Scripts/python.exe`; macOS/Linux uses
`<project>/mcp/.venv/bin/python`. Set `--docker` to the `docker.exe` path printed
above and use the context/image ID from the same Windows Docker engine.

Replace `you` with your actual username. Expand `%USERPROFILE%`, `%APPDATA%`,
`$env:USERPROFILE`, and `~` to their actual paths before placing them in config
values.

#### Codex Desktop

Create the folders before connecting. The launcher does not create them:

```sh
# e.g., macOS / Linux
mkdir -p ~/cmage-inputs ~/cmage-results-codex
```

Add this entry to the user configuration, preserving other server entries:

- macOS/Linux: `~/.codex/config.toml`
- Windows 11: `%USERPROFILE%\.codex\config.toml`

A custom `CODEX_HOME` changes this location; see
[Codex configuration locations](https://developers.openai.com/codex/config-advanced/#config-and-state-locations).
The example below uses macOS paths. On Windows, replace `command` with the
`.venv/Scripts/python.exe` absolute path and adjust all paths as described above:

```toml
[mcp_servers.cmage]
enabled = true
command = "/Users/you/github/C-MAGE/mcp/.venv/bin/python"
args = [
  "/Users/you/github/C-MAGE/mcp/scripts/launch_local.py",
  "--docker", "/usr/local/bin/docker",
  "--context", "desktop-linux",
  "--image", "sha256:REPLACE_WITH_PREPARED_IMAGE_ID",
  "--inputs", "/Users/you/cmage-inputs",
  "--results", "/Users/you/cmage-results-codex"
]
startup_timeout_sec = 90
tool_timeout_sec = 90
```

To disable future startup, set `enabled = false`, then fully quit and reopen Codex.
Restore `true` to enable it again.

#### Claude Desktop

Create the folders before connecting. The launcher does not create them:

```sh
# macOS / Linux
mkdir -p ~/cmage-inputs ~/cmage-results-claude
```

Open **Settings → Developer → Edit Config** in the desktop app. Configuration paths:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows 11: `%APPDATA%\Claude\claude_desktop_config.json` (paste into File Explorer)
- Linux: `~/.config/Claude/claude_desktop_config.json`

If Developer settings are hidden in your Windows build, try the application menu
**Help → Troubleshooting → Enable Developer Mode**, then reopen Settings.
Menu visibility varies by app version; this is Claude's app setting. The
[official MCP guide](https://modelcontextprotocol.io/docs/develop/connect-local-servers)
documents **Settings → Developer → Edit Config**; it does not state that enabling
Developer Mode is always required. See also
[Claude's Developer Mode menu](https://claude.com/docs/third-party/claude-desktop/in-app-configuration#open-the-configuration-window).

Merge the entry below, preserving other servers. It uses macOS paths; on Windows,
use `.venv/Scripts/python.exe` for `command` and Windows absolute paths throughout:

```json
{
  "mcpServers": {
    "cmage": {
      "command": "/Users/you/github/C-MAGE/mcp/.venv/bin/python",
      "args": [
        "/Users/you/github/C-MAGE/mcp/scripts/launch_local.py",
        "--docker", "/usr/local/bin/docker",
        "--context", "desktop-linux",
        "--image", "sha256:REPLACE_WITH_PREPARED_IMAGE_ID",
        "--inputs", "/Users/you/cmage-inputs",
        "--results", "/Users/you/cmage-results-claude"
      ]
    }
  }
}
```

To disable future startup, save a copy of the `cmage` entry, remove it from
`mcpServers`, then fully quit and reopen Claude. Restore the entry to enable it again.

For both clients, input/results folders must exist, be separate and non-nested,
and results must be writable. Concurrent clients need distinct results folders.
On macOS, allow Docker Desktop file sharing for both folders.

### 3. Start and use C-MAGE

1. Keep Docker Desktop running and wait for its engine to be ready.
2. Fully quit and reopen your configured client (**Cmd+Q** on macOS; on Windows,
   use the app's **Quit/Exit**, including the system tray if still running). The client
   starts the C-MAGE docker container automatically when it connects.
3. Send this prompt:

```text
Use C-MAGE to check the local server status. Wait until it is ready and tell me
which model loading mode is active.
```

Put your file in the configured input folder (e.g., `/Users/you/cmage-inputs`) defined in `--inputs` at the above Codex/Claude Desktop config file. Replace the example filename with
an existing file; for subfolders, use a relative path such as `papers/example.pdf`.

For a PDF:

```text
Use C-MAGE to extract chemical structures from example.pdf in my configured input
folder. Wait until the server is ready, submit it as a PDF with a new request UUID,
monitor the job until completion, and show the results, output file paths, and Job ID.
```

For a PNG/JPEG figure:

```text
Use C-MAGE to extract chemical structures from example.png in my configured input
folder. Wait until the server is ready, submit it as a figure with a new request UUID,
monitor the job until completion, and show the results, output file paths, and Job ID.
```

For an already cropped single molecule, request `molecule` instead of `figure`.
Use a new request UUID for a fresh extraction; reuse the same UUID when retrying
an uncertain submission.

Outputs are saved under `<results folder>/jobs/<job_id>/public/`. Files remain
until you remove them. Confidence scores are model scores, not correctness
probabilities. Input limits: 25 MiB/file, 20 PDF pages, 25 megapixels/image.
Computation stays local; structures returned to your AI client may reach its LLM provider.

### 4. Stop or reconnect

Fully quit the owning client to stop its container. Closing only a window can
leave the app running. Stopping during extraction interrupts that job; completed
outputs remain.

After a manual Docker stop, a connection error, or a model-mode change, keep Docker
running, fully quit and reopen the client, then ask for server status again.
Check an interrupted job's existing Job ID before starting a new extraction.

For troubleshooting and developer checks, see [README_details.md](README_details.md).

## Local test for C-MAGE Hosted HTTP MCP

For C-CAS developers. It runs the hosted server (upload panel, Redis/Celery worker) behind
[mcp-infra](../../mcp-infra/README.md) and exposes it through ngrok. It needs the models from
[§1](#1-install--all-steps-in-order) and a large worker image build. The local MCP above does not change.

### Steps

1. Start the tunnel and set up mcp-infra with the ngrok hostname
   ([mcp-infra README §1–2, §4](../../mcp-infra/README.md)):

   ```sh
   ngrok http 8080
   ```

2. From `C-MAGE/mcp`, copy the env template and create the results folder:

   ```sh
   cp .env.local.example .env.local
   mkdir -p /absolute/path/to/c-cas-mcp/mcp-results/cmage
   chmod 777 /absolute/path/to/c-cas-mcp/mcp-results/cmage   # see Caveats
   ```

   In `.env.local`, set `CMAGE_PROJECT_ROOT` to the same `PROJECT_ROOT` as in mcp-infra, and set:

   ```sh
   CMAGE_PUBLIC_BASE_URL=https://YOUR_NGROK_DOMAIN/cmage
   CMAGE_MCP_ALLOWED_HOSTS=localhost,127.0.0.1,cmage-mcp,YOUR_NGROK_DOMAIN
   CMAGE_MCP_ALLOWED_ORIGINS=https://YOUR_NGROK_DOMAIN
   ```

   Keep `CMAGE_UPLOAD_ALLOWED_ORIGINS` from the template; see [Caveats](#caveats).

3. Build, start and check:

   ```sh
   docker compose -f compose.hosted.yml --env-file .env.local up -d --build
   docker compose -f compose.hosted.yml --env-file .env.local ps   # cmage-mcp healthy
   ```

4. In the client, add a custom MCP server/connector with **no authentication**:
   `https://YOUR_NGROK_DOMAIN/cmage/mcp`.

### Use

Files are picked in the upload panel, not by path. Open it (PDF or image):

```text
Use C-MAGE to open the upload panel. I will pick the file there.
```

In the panel, pick the file. For a PNG/JPEG, choose **Figure or table** or **Single molecule**.
Then click **Start analysis**. The panel uploads, submits and tracks the job, then shows a preview
and download buttons. Click **Send job to chat**, or paste the job ID:

```text
My C-MAGE job_id is <JOB_ID>. Monitor the job until completion, then show the result
summary, the structures with CXSMILES and confidence, and the download links.
```

More: `Use C-MAGE to list all high-confidence structures for job <JOB_ID>.`,
`Use C-MAGE to reopen job <JOB_ID> in the upload panel.` (no resubmission),
`Use C-MAGE to cancel job <JOB_ID>.` No request UUID is needed. Results expire after 24 hours.

### Caveats

- **Upload origins.** ChatGPT and Claude run the upload panel in a sandbox, so the upload `PUT`
  comes from the sandbox's origin, and the server accepts only listed origins (CORS). Both hosts
  derive that origin from a hash of the registered MCP server URL, not from the user
  ([Claude](https://claude.com/docs/connectors/building/mcp-apps/troubleshooting.md):
  `{hash}.claudemcpcontent.com`;
  [ChatGPT](https://developers.openai.com/plugins/guides/widget-origin-migration):
  `mcp-endpoint-{hash}.web-sandbox.oaiusercontent.com`). The templates therefore allow
  `https://*.claudemcpcontent.com` and `https://*.web-sandbox.oaiusercontent.com`, which also
  cover ChatGPT's older origins and a changing ngrok URL. `upload_origins` for `cmage` in
  `mcp-infra/services.json` must hold the same values. If an upload still fails with a network
  error, `docker logs cmage-mcp 2>&1 | grep "upload origin not allowed"` shows the rejected host.
- **`chmod 777` on the results folder is for a local test only.** The containers run as UID
  10001, and only this setting was tested with Docker Desktop on macOS. On Linux or EC2, use
  `sudo chown 10001:10001` on the folder instead.
- **The ngrok URL changes on restart.** Update mcp-infra and `.env.local`, rerun `up -d`, and
  register the server again.

Stop with `docker compose -f compose.hosted.yml --env-file .env.local down`.
Details and troubleshooting: [README_details.md](README_details.md#hosted-http-server-phase-2).
