# C-MAGE local MCP

Phase 1: one local PDF, figure/table image, or single-molecule crop per asynchronous job. No HTTP listener, upload UI, Redis, ingress, or automatic result deletion.

## Install — all steps, in order

Requirements: Docker Desktop or local Linux Docker, uv, internet during preparation, Docker memory sized for the selected model mode, and sufficient disk for the approximately 2.3 GiB model download, approximately 18 GiB prepared image, build cache, and results. Apple Silicon uses Linux ARM64 natively in Docker Desktop's Linux VM; Intel/AMD Linux hosts use AMD64. This CPU profile does not expose macOS Metal/MPS. Runtime uses 2 CPUs and a mode-specific memory limit. A Windows 11 x64 launcher candidate is implemented; actual Windows and desktop-app acceptance is pending. See [Windows setup](#windows-11-x64-validation-candidate).

Run from the C-MAGE repository root:

```sh
# mcp/pyproject.toml requires Python 3.12.x. Under uv's default settings,
# uv automatically selects an available compatible interpreter or downloads one.
# Your system's default Python version stays unchanged.
# Set up project
uv sync --project mcp --frozen
# Download models from external resource
mcp/.venv/bin/python mcp/scripts/prepare_models.py --output mcp/models
# Verify a prepared snapshot without Git or network access.
mcp/.venv/bin/python mcp/scripts/prepare_models.py --output mcp/models --verify
```

Preparation downloads the pinned VisualHeist base model, processor/tokenizer/remote Python code, CXMolScribe checkpoint, and DECIMER checkpoint. Review `mcp/models/manifest.json`, compare its files/revisions with `mcp/locks/model-manifest.json`, and review the remote Python files before building. Downloads use a temporary sibling directory, verify against the reviewed lock, and publish the complete snapshot. A failed download removes its own temporary files, so the same command can be retried. An existing valid snapshot is verified and reused. A new download requires Git and a valid source HEAD; verification of a prepared snapshot works without Git. No scientific package or model download takes place at server startup.

```sh
# Run from the C-MAGE repository root:
# Build for the default Docker builder platform; select matching scientific locks automatically.
docker build --provenance=false -f mcp/Dockerfile -t cmage-local .

# Check the image offline in a temporary container that prints a message and exits.
docker run --rm --pull=never --network=none \
  --entrypoint /opt/control/bin/python cmage-local \
  -c 'print("C-MAGE runtime image ready")'

# Use the following three outputs to fill the "args" list in your
# Codex Desktop or Claude Desktop MCP configuration (see below).

# Copy the full sha256:... value into the "--image" argument.
docker image inspect cmage-local --format '{{.Id}}'

# Copy the context name into the "--context" argument.
docker context show

# copy the Docker executable path into the "--docker" argument.
# Linux/macOS:
command -v docker
# Windows 11 (PowerShell):
(Get-Command docker.exe).Source
```

The `docker run` command above starts a temporary container, prints `C-MAGE runtime image ready`, and exits. Its `--entrypoint` and `-c` arguments select this image check. Complete it successfully to materialize Docker image layers before using a desktop client. For everyday use, the desktop launcher (`mcp/scripts/launch_local.py`) starts a fresh container with the MCP server entrypoint and the configured input/results mounts.

The default local builder selects `linux/arm64` on Apple Silicon and `linux/amd64` on Intel/AMD EC2 instance. Ubuntu OS alone does not determine CPU architecture; AWS Graviton uses ARM64. `DOCKER_DEFAULT_PLATFORM`, a remote builder, or an explicit `--platform` can override the default. For cross-building, add `--platform linux/amd64` or `--platform linux/arm64` and use separate tags. Each invocation produces one architecture's image; this does not publish a multi-platform registry image.

Docker's `TARGETARCH` selects `mcp/locks/arm64/` or `mcp/locks/amd64/`. Both contain `.in` inputs and hashed `.txt` locks; generated headers retain the original generation paths. Update each architecture's locks separately with the matching uv `--python-platform` and verify real inference. Do not copy the ARM64 TensorFlow AWS dependency into the AMD64 lock. The launcher inspects the immutable image and passes its Linux platform to Docker, so an explicitly cross-built image can run under supported emulation. Unsupported image platforms are rejected.

Record the immutable `sha256:...` image ID, absolute Docker executable, and local context. After rebuilding, inspect the image again and update the image ID in your desktop client configuration. The launcher requires the full image ID and a local Docker endpoint. The image holds a read-only model snapshot; each science process verifies hashes before loading. NumPy remains 1.26.4 / 1.23.5 / 1.26.4. Python is 3.12.9 for control, 3.11.11 for science. Three hashed Linux CPU requirements locks per architecture accompany `uv.lock`; CPU PyTorch wheels exclude NVIDIA dependencies.

### Requirements and host setup

Use Windows 11 x64, Windows [uv](https://docs.astral.sh/uv/getting-started/installation/), Git for fresh model downloads, and Docker Desktop with the **WSL 2 backend and Linux containers**. Enable hardware virtualization and install/update WSL according to [Docker's Windows setup](https://docs.docker.com/desktop/setup/install/windows-install/). Run the commands below in **Windows PowerShell**, not a WSL shell. WSL provides Docker's Linux backend; the host launcher uses Windows Python and Windows filesystem paths. Scientific dependencies and CPU inference run inside the Linux container.

Use Codex Desktop or Claude Desktop as the MCP client; see [README requirements](README.md#0-requirements) for client access notes. uv automatically selects Python 3.12 for the host control environment without changing the system default Python. Exclude `mcp/.venv` when copying the project from macOS/Linux and recreate it on Windows with `uv sync`.

Allow internet access during installation and disk space for approximately 2.3 GiB of models, an 18 GiB image, build cache, and results. For one connected client, starting memory recommendations are 16 GiB host RAM / 12 GB Docker allocation for `per_request`, or 24 GiB / 14 GB for `resident`. Ensure the WSL VM memory limit accommodates the allocation. These are starting estimates, not guaranteed minimums; see [model loading mode](#model-loading-mode).

Keep the project and input/results folders on local NTFS outside cloud synchronization. The launcher rejects detected OneDrive result locations and junctions/reparse points in the input tree. Use ordinary local copies; check other backup/synchronization software yourself. Input and results folders must be separate and non-nested, with writable results. Both folders must already exist: the launcher does not create them. Use distinct results folders for concurrently connected clients. Original input snapshots remain in those stores.

### Install and prepare the runtime image

Start Docker Desktop and wait until its engine is running. Run each command below individually from the **C-MAGE repository root**, the folder containing `mcp/`. Stop and resolve any error before continuing. These are interactive instructions without automatic exit-code checks. PowerShell does not use the POSIX `\` line continuation; the Docker check is deliberately on one line.

```powershell
# Confirm the project path for the client configuration.
(Get-Location).Path
# Install the host launcher environment; uv selects Python 3.12 automatically.
uv sync --project mcp --frozen
# Download models, or verify and reuse an existing snapshot.
.\mcp\.venv\Scripts\python.exe mcp/scripts/prepare_models.py --output mcp/models
# Verify a prepared snapshot without Git or network access.
.\mcp\.venv\Scripts\python.exe mcp/scripts/prepare_models.py --output mcp/models --verify

# Inspect the local Docker context and confirm a local npipe endpoint.
$context = docker context show
docker context inspect $context
# Confirm the local default builder before building; the final dot is required.
docker --context $context build --provenance=false -f mcp/Dockerfile -t cmage-local .
# Record the immutable image ID.
$imageId = docker --context $context image inspect cmage-local --format '{{.Id}}'
# Materialize the image layers in a temporary offline container that exits.
docker --context $context run --rm --pull=never --network=none --entrypoint /opt/control/bin/python $imageId --version
```

A fresh model download requires Git and valid source history. If a reviewed `mcp/models` snapshot is already present, the preparation command verifies and reuses it; `--verify` only verifies and never downloads. The offline Docker check prints the control Python version and exits. It does not leave an MCP server running; the desktop client starts that container later.

For initial model-mode setup, copy the template. If `mcp/.env` already exists, edit it instead of overwriting it:

```powershell
Copy-Item mcp/.env.example mcp/.env
```

Keep exactly one active `CMAGE_MODEL_MODE` assignment in `mcp/.env`: `per_request` loads the required models for each job, while `resident` keeps all three loaded across jobs. The launcher reads this file relative to its own location. A mode change needs a new connection/container, using the same prepared image.

### Create folders and collect configuration values

The examples below create a shared input folder and separate results folders for Codex and Claude under your Windows user profile. Create the results folder for each client you intend to use:

```powershell
New-Item -ItemType Directory -Force -Path "$env:USERPROFILE/cmage-inputs", "$env:USERPROFILE/cmage-results-codex", "$env:USERPROFILE/cmage-results-claude" | Out-Null

# --image: copy the full sha256:... value.
$imageId
# --context: copy the inspected context name.
$context
# --docker: copy the absolute Windows executable path.
(Get-Command docker.exe).Source
# Print the actual user profile path for --inputs and --results.
$env:USERPROFILE
```

Use outputs from the same local Windows Docker engine. After rebuilding, inspect the image again and update `--image` in the client configuration. A custom `DOCKER_CONFIG` directory must be supplied explicitly in the client's host environment if the app does not inherit it.

### Windows paths in client configurations

Adapt the macOS configuration examples in the [Codex Desktop](#codex-desktop) and [Claude Desktop](#claude-desktop) sections below:

- `command`: the absolute Windows control Python path, such as `C:/projects/C-MAGE/mcp/.venv/Scripts/python.exe`. macOS/Linux instead uses `<project>/mcp/.venv/bin/python`.
- First argument: the absolute launcher path, such as `C:/projects/C-MAGE/mcp/scripts/launch_local.py`.
- `--docker`: the absolute `docker.exe` path printed above.
- `--context`: the inspected local context name; `--image`: the full prepared `sha256:...` ID.
- `--inputs`: an existing path such as `C:/Users/you/cmage-inputs`.
- `--results`: `C:/Users/you/cmage-results-codex` or `C:/Users/you/cmage-results-claude`, matching the folders you created.

Replace `you` and the example project location with your actual paths. Expand `%USERPROFILE%`, `%APPDATA%`, `$env:USERPROFILE`, and `~` to their real values before placing them inside configuration strings. Use Windows host paths rather than WSL paths such as `/mnt/c/...`.

**Forward slashes are simplest in both JSON and TOML double-quoted strings**, for example `"C:/projects/C-MAGE/mcp/scripts/launch_local.py"`. If using backslashes in double-quoted strings, escape them as `\\`. TOML also supports literal single-quoted strings such as `'C:\projects\C-MAGE\mcp\scripts\launch_local.py'`; **JSON does not support single-quoted strings**. Spaces are supported inside one string value; do not add extra quote characters inside that value. Folder names must not contain commas.

### Codex Desktop on Windows

Merge the `cmage` entry into `%USERPROFILE%\.codex\config.toml`, preserving other server entries. In PowerShell this is `$env:USERPROFILE/.codex/config.toml`; the macOS/Linux default is `~/.codex/config.toml`. If you use a custom `CODEX_HOME`, the user configuration is under that directory instead. See [Codex configuration locations](https://developers.openai.com/codex/config-advanced/#config-and-state-locations).

Use the [Codex configuration example](#codex-desktop) with the Windows Python/launcher/Docker/input/results paths above. Keep `enabled = true` to connect. To disable future startup, set it to `false` and fully quit/reopen Codex; restore `true` to enable it again.

### Claude Desktop on Windows

Open the desktop app's **Settings → Developer → Edit Config**. The Windows configuration file is `%APPDATA%\Claude\claude_desktop_config.json`; paste that path into File Explorer to locate it. In PowerShell the equivalent is `$env:APPDATA/Claude/claude_desktop_config.json`. For comparison, macOS uses `~/Library/Application Support/Claude/claude_desktop_config.json`, and Linux uses `~/.config/Claude/claude_desktop_config.json`.

If Developer settings are hidden in your Windows build, try the application menu **Help → Troubleshooting → Enable Developer Mode**, then reopen Settings. Menu visibility varies by app version. The [official MCP guide](https://modelcontextprotocol.io/docs/develop/connect-local-servers) documents **Settings → Developer → Edit Config** without stating that Developer Mode is always required. [Claude's Developer Mode documentation](https://claude.com/docs/third-party/claude-desktop/in-app-configuration#open-the-configuration-window) documents the app menu in the context of third-party inference configuration; that window is separate from this MCP JSON configuration.

Merge the [Claude configuration example](#claude-desktop) into the JSON file, preserving other servers and replacing all paths with Windows paths. Use the distinct Claude results folder. To disable future startup, save a copy of the `cmage` entry, remove it from `mcpServers`, and fully quit/reopen Claude. Restore the entry to enable it again.

### Start, submit, and reconnect

Keep Docker Desktop running. Fully quit and reopen the configured client; use its **Quit/Exit**, including the system tray if it is still running. The client starts the configured launcher, which automatically creates the C-MAGE MCP container. Closing only the window can leave the app running.

Ask the client:

```text
Use C-MAGE to check the local server status. Wait until it is ready and tell me
which model loading mode is active.
```

Place an actual PDF, PNG/JPEG figure, or single-molecule crop in your configured input folder. Use the [README example prompts](README.md#3-start-and-use-c-mage), matching `pdf`, `figure`, or `molecule` to the input. Request a new UUID for a fresh extraction; preserve that UUID when retrying an uncertain submission. Ask the client to monitor completion and show results, output paths, and the Job ID.

MCP tools accept slash-separated relative paths such as `papers/example.pdf`. Outputs are saved under `<results folder>/jobs/<job_id>/public/` and remain until you remove them. Confidence scores are not probabilities of correctness. Input limits are 25 MiB/file, 20 PDF pages, and 25 megapixels/image. Computation stays local; structures returned through MCP may reach the client's LLM provider.

Fully quitting the owning client stops its container. Stopping during extraction interrupts that job; completed outputs remain. After a manual Docker stop, a connection error, a mode change, or Windows suspend/resume, keep Docker running and fully quit/reopen the client. Wait for `ready` again, and check an interrupted job's existing Job ID before starting a new extraction.

### Runtime lifecycle and developer validation

The same image serves both model modes. Rebuild for the new `org.cmage.launcher-lease=1` label before Windows use. The Windows watchdog uses a process handle; the Linux container additionally requires changing heartbeat values from the host. Work cannot start from an abandoned late create request, and loss of the entire client process tree stops the server after 15 seconds without fresh heartbeats plus up to 15 seconds for shutdown. A Windows suspend/resume may therefore require reconnection. Host recovery records reside under `%LOCALAPPDATA%/cmage-mcp/sessions` (`~/.local/state/cmage-mcp/sessions` on POSIX). On reconnect, dead owners are checked using file locks and the current engine ID, then only their session-labeled containers are stopped. Preserve pending records during a Docker outage and reconnect after the engine returns. Existing POSIX images without the new label continue to use the earlier watchdog path.

Host tests collect independently from the Linux-only server suite:

```powershell
uv run --project mcp pytest -q mcp/host_tests
# Explicit opt-in requires a prepared image and a running local Linux Docker engine.
$env:RUN_CMAGE_DOCKER_TESTS = '1'
$env:CMAGE_TEST_DOCKER = (Get-Command docker.exe).Source
$env:CMAGE_TEST_CONTEXT = $context
$env:CMAGE_TEST_IMAGE = $imageId
uv run --project mcp pytest -q -m docker mcp/host_tests
```

The opt-in suite uses empty test stores to check mount durability, exclusive locking, actual SDK normal/forced exit, container removal, and reopening the store from Linux. Run it without concurrent new C-MAGE sessions. Use the existing PDF, figure, and molecule fixtures with the smoke script in each mode, using separate results stores:

```powershell
.\mcp\.venv\Scripts\python.exe mcp/scripts/smoke_local.py --docker $env:CMAGE_TEST_DOCKER --context $context --image $imageId --inputs C:/cmage-inputs --results C:/cmage-results-per-request --model-mode per_request --sample test_page.pdf pdf --sample example_figure_01.png figure --sample molecule.png molecule
.\mcp\.venv\Scripts\python.exe mcp/scripts/smoke_local.py --docker $env:CMAGE_TEST_DOCKER --context $context --image $imageId --inputs C:/cmage-inputs --results C:/cmage-results-resident --model-mode resident --sample test_page.pdf pdf --sample example_figure_01.png figure --sample molecule.png molecule
```

Create those folders and copy the three named fixtures into the input folder first. MCP tools take slash-separated relative paths such as `papers/example.pdf`. The smoke script confirms the requested mode, bounds each MCP call to 30 seconds or the remaining phase deadline, and prints the request UUID before submission so a lost response can be retried. Follow the plan's remaining Windows tests, including junctions, cancellation, admission-response loss, resident-worker recovery, OOM and GUI shutdown, before declaring support.

## Model loading mode

From the C-MAGE repository root, copy [`.env.example`](.env.example) to `mcp/.env` for the initial setup. If `mcp/.env` already exists, edit that file instead.

```sh
# Copy the model-mode settings template for the initial setup.
cp mcp/.env.example mcp/.env
```

Open `mcp/.env` and change the active `CMAGE_MODEL_MODE` value to `per_request` or `resident`. Keep exactly one assignment uncommented. For example, to select resident mode, edit the active line to the following value and keep the alternative line commented.

```dotenv
CMAGE_MODEL_MODE=resident
```

The desktop launcher (`mcp/scripts/launch_local.py`) resolves `mcp/.env` relative to its own location, including when a desktop client starts it from another directory. It reads only `CMAGE_MODEL_MODE` from this file. Set host input/results folders through `--inputs` and `--results` in the client configuration. The commented path variables in the template are advanced developer references. Reconnect the client after changing the mode.

- `per_request` is the default when the file or key is absent. Startup checks all three models sequentially and releases them. Each extraction loads its required stages again. The default container limit is 8 GiB.
- `resident` loads all three models at container startup in separate persistent processes and reuses them across jobs. MCP initializes while loading continues. Poll `get_server_status()` until `ready`; it also reports `model_mode`. The default container limit is 11 GiB. Startup constructs the model objects; framework inference caches can still initialize during the first job. Use an image rebuilt with this version of the adapter. The launcher checks its resident-support label.

The following memory recommendations are inherited from AMD64 emulation; ARM64 measurements are recorded separately in the ARM64 validation report.

For a single launch, `--model-mode resident` overrides the file. `--memory 11g` overrides the container limit, with the same limit applied to memory plus swap. These are launcher arguments and can also be appended to the desktop configuration's argument list. The selected container limit must fit within Docker's memory allocation. Mode switching uses the same image and requires a new container.

Resident workers are replaced after a crash or interrupted inference. The affected started extraction receives a terminal status and retains its request ID. Healthy workers keep their models loaded. Existing completed results remain queryable while recovery blocks new admission. Inspect `results/.workers/<stage>/worker.log` for bounded worker diagnostics. A failed replacement requires reconnecting the client.

For one container, start with these allocations. The resident configuration was tested on a MacBook Pro M5 laptop; the smaller host recommendation is an estimate based on the measured container workload.

- `per_request` — 16 GiB host RAM, 12 GB Docker Desktop allocation, 8 GiB container limit.
- `resident` — 24 GiB host RAM, 14 GB Docker Desktop allocation, 11 GiB container limit.

Host RAM, Docker Desktop allocation, and the container limit are separate budgets. Each concurrent desktop connection with a separate results store starts its own container and model set.

Create two existing, separate folders. Neither may contain the other. Choose a separate results folder for each concurrently connected client. The launcher resolves host paths, checks output writability, preflights Docker within bounded deadlines, disables pulls/network/TTY, mounts inputs read-only at `/inputs`, and results writable at `/results`. On POSIX it runs as the host UID/GID; the Windows candidate uses Linux UID/GID 1000:1000. On macOS, permit Docker Desktop file sharing for both folders. Folder names may contain spaces, but not commas.

## Codex Desktop

Before starting Codex's MCP connection, create the folders you will configure as `--inputs` and `--results`. **Both folders must already exist; the launcher does not create them.** They must be separate, neither may contain the other, and the results folder must be writable. For the example paths below, run this in a terminal (adjust paths if using a different location):

```sh
mkdir -p ~/cmage-inputs ~/cmage-results-codex
```

Use the local stdio configuration in `~/.codex/config.toml`. Replace **all** `/Users/you/...` paths and the image ID with your actual absolute paths. The Python executable belongs to the control venv created above; GUI PATH is not used.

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

On Linux, use your actual Docker path/context (often `/usr/bin/docker`, `default`). Restart/reconnect the client after configuration. See [official Codex MCP configuration](https://developers.openai.com/codex/mcp/). Configuration is documented here; the installer does not modify your client settings.

### Start, stop, and disable in Codex Desktop

- **Start or reconnect.** Keep `enabled = true`, start Docker Desktop, then fully quit and reopen Codex Desktop. On macOS, use **Cmd+Q**. When Codex establishes the MCP connection, it runs the configured launcher, which starts the C-MAGE container automatically.
- **Stop for now.** Fully quit Codex Desktop to close its connection and stop its container. You can also stop the relevant container through Docker Desktop or the [Docker commands below](#stop-the-connection-or-container). Closing a chat or window can leave the app running in the background.
- **Disable future startup.** Change `enabled` to `false` in the existing `[mcp_servers.cmage]` section, save the file, then fully quit and reopen Codex Desktop. The server configuration is retained. To enable it again, change the value back to `true` and restart the app. This setting is optional, so a configuration that omits it can still start C-MAGE.

## Claude Desktop

Before starting Claude's MCP connection, create the folders you will configure as `--inputs` and `--results`. **Both folders must already exist; the launcher does not create them.** They must be separate, neither may contain the other, and the results folder must be writable. The input folder can be shared with Codex, but concurrently connected clients need distinct results folders. For the example paths below, run this in a terminal (adjust paths if using a different location):

```sh
mkdir -p ~/cmage-inputs ~/cmage-results-claude
```

In Settings → Developer → Edit Config, merge this entry into `claude_desktop_config.json`; preserve existing entries. On macOS the file is `~/Library/Application Support/Claude/claude_desktop_config.json`. Replace paths/image ID and use a distinct results folder:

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

Fully quit and reopen Claude Desktop. See the [official local MCP connection guide](https://modelcontextprotocol.io/docs/develop/connect-local-servers). The server initializes before loading models; use `get_server_status` until `ready`. Startup preparation loads the selected mode sequentially, with a provisional 900-second total timeout. `failed` reports a safe error code; inspect local preparation diagnostics as described in the validation report. Desktop discovery, submission, result opening, and per-OS mount permissions require actual client verification.

### Start, stop, and disable in Claude Desktop

These instructions apply to the manual `claude_desktop_config.json` setup shown above.

- **Start or reconnect.** Keep the `cmage` entry under `mcpServers`, start Docker Desktop, then fully quit and reopen Claude Desktop. On macOS, use **Cmd+Q**. Claude Desktop starts the configured launcher, which starts the C-MAGE container automatically.
- **Stop for now.** Fully quit Claude Desktop to close its connection and stop its container. You can also stop the relevant container through Docker Desktop or the [Docker commands below](#stop-the-connection-or-container). With the configuration entry present, Claude Desktop can start a fresh container when reopened.
- **Disable future startup.** Save a copy of the `cmage` entry elsewhere, remove only that entry from `mcpServers`, save valid JSON, then fully quit and reopen Claude Desktop. Preserve any other server entries. Restore the saved entry and restart the app when you want to use C-MAGE again.

Standard JSON has no comment syntax. The official manual-configuration guide documents startup from `mcpServers`; a per-server `enabled = false` equivalent has not been verified for this Claude Desktop setup. The removal/restoration procedure above controls which server entries are available at startup.

## Everyday workflow with an MCP client (Codex Desktop / Claude Desktop)

### Start the connection

1. Complete installation and configure your client using the [Codex Desktop](#codex-desktop) or [Claude Desktop](#claude-desktop) section above, including its client-specific startup controls.
2. Start Docker Desktop and wait until its engine is running. On Linux, start the local Docker daemon. This makes Docker available to the launcher.
3. Fully quit and reopen your desktop client after configuring it. On macOS, use **Cmd+Q** to quit the app. When the client establishes the configured MCP connection, it runs `launch_local.py`, which executes `docker run` automatically to start the C-MAGE MCP container with the required folders and stdio connection.
4. Ask your client to check the server.

   > Use C-MAGE to check the local server status. Wait until it is ready and tell me which model loading mode is active.

The client starts the configured `mcp/scripts/launch_local.py` command when it establishes the stdio connection. This launcher starts the C-MAGE container and connects its stdin/stdout to the client. The installation commands prepare the image for these connections. In `resident` mode, all three models load during container startup while MCP status queries remain available.

### Submit a file through a prompt

Put your PDF, figure image, or molecule crop in the input folder configured with `--inputs`. For example, place `example.pdf` directly in that folder, then ask the following.

> Use C-MAGE to extract chemical structures from `example.pdf` in my configured input folder. Wait until the server is ready, submit it as a PDF with a new request UUID, monitor the job until completion, and show me the results and output file paths (Job ID).

Your client makes the MCP tool calls for you. Mentioning C-MAGE helps it select the intended tools. You can also ask it to process a figure or a single-molecule crop and specify the corresponding input kind. For a file in a subfolder, give its relative path, such as `papers/example.pdf`. Returned artifact paths are relative to your configured `--results` folder.

### Continue using the connection

You can send further C-MAGE prompts while the connection is open. Completing an extraction or finishing an assistant response does not trigger shutdown in the C-MAGE server. Resident workers keep their models loaded across these requests. The desktop client controls how long it retains or recycles the connection.

### Stop the connection or container

- **Quit the owning desktop client.** Fully quitting Codex Desktop or Claude Desktop closes that client's stdio connection. The launcher then stops its C-MAGE container. Closing a chat or a window can leave the app running in the background.
- **Stop the container manually.** In Docker Desktop, find the relevant `cmage-local-...` container and click **Stop**. From a terminal, list the C-MAGE containers with the command below, then replace `CONTAINER_NAME` with the name of the container you want to stop.

  ```sh
  docker ps --filter 'name=cmage-local-' --format '{{.ID}} {{.Names}} {{.Image}}'
  docker stop CONTAINER_NAME
  ```

The launcher uses `--rm`, so Docker removes the container after it stops. The prepared image and completed outputs in your host results folder remain available. Stopping during an extraction interrupts that work. Each concurrently connected desktop client has its own container and results store.

To control future startup, follow the disable/re-enable instructions in your client's configuration section above.

### Reconnect after a manual stop

1. Keep Docker Desktop running and keep C-MAGE configured for startup using your client's instructions above.
2. Fully quit the desktop client that owned the stopped container and reopen it.
3. Ask your client to check C-MAGE's status again and wait for `ready`.
4. Submit your next file using a prompt such as the example above. For an interrupted job, ask your client to check its existing job ID first. A fresh extraction uses a new request UUID.

A new connection starts a fresh container. Resident mode loads the models again. After a manual stop, a new prompt on the old connection may return `Transport closed`. Codex's issue tracker includes reports of this behavior. Exact reconnection behavior depends on the client version and remains subject to desktop verification. [Codex reconnect issue](https://github.com/openai/codex/issues/11489)

### Verification scope

The launcher, stdio transport, model execution, shutdown, and recovery have automated test coverage. The complete Codex Desktop and Claude Desktop UI workflows still require verification in those apps.

## Tool call reference

1. Put one PDF/PNG/JPEG into the selected input folder.
2. Call `get_server_status()`; wait for `ready`.
3. Call `submit_local_extraction(relative_path="example.png", input_kind="figure", request_id="a-new-UUID")`.
4. Poll `get_job_status(job_id)`. Call `get_job_result(job_id)` after completion.
5. Read `list_structures(job_id, confidence_class="all", offset=0, limit=20)`. Use `next_offset` while `has_more` is true.
6. Open returned paths relative to the chosen host results folder.

`input_kind`: `pdf` → VisualHeist → DECIMER → CXMolScribe; `figure` → DECIMER → CXMolScribe; `molecule` → CXMolScribe directly. No automatic mode inference or crop generation for `molecule`.

Preserve `request_id` across retries. A retained UUID resolves to the originally admitted snapshot even after the source changes/disappears or readiness fails. A different path or `input_kind` with the same UUID conflicts. Use a new UUID for new bytes. JSON-RPC IDs are separate. `cancel_job` distinguishes acceptance from confirmed termination. Errors return `ok=false`, a safe code, retryability, and MCP `isError=true`.

Raw CXSMILES and finite model confidence are preserved. `<invalid>` stays invalid; valid predictions use 0.8431 as the high/low boundary. Confidence is not probability of correctness. Missing page/bounding-box provenance stays null. Rendering failure preserves the string with a warning. Legitimate empty results complete with an empty-result warning and valid required artifacts.

## Artifacts and limits

Each `jobs/<job_id>/public/` contains JSON, CSV, high/low XLSX, crops, rendered predictions where available, provenance, a manifest, and ZIP. A preview exists for nonempty results. XLSX excludes invalid rows and embeds crop/prediction images. CSV/XLSX formula cells are escaped; JSON preserves original strings. Excel's cell limit requires long strings to be truncated there with a full-JSON reference. ZIP excludes source PDFs, private logs, and host paths.

Limits are fixed in `src/cmage_mcp/config.py`: 25 MiB input; 20 PDF pages; 25 megapixels/image or PDF page rendered at the original 200 DPI; validation concurrency 1 and deadline 60 seconds; 10 queued and 1 running job; 60 minutes queued and 60 minutes running; 10,000 retained job/retry records; 10 GiB store budget; 1 GiB/job; 2 GiB minimum free space; 1 MiB/stage log; 1 MiB query response including JSON escaping/envelope allowance; list limit 100. Store accounting conservatively reserves worst-case output space for queued and running work. Admission can close before queue capacity is reached.

The launcher enforces Docker CPU/memory/PID/tmpfs limits. Per-job/store disk sizes are checked during execution; individual files have an OS size limit. **Bind mounts do not provide a hard aggregate filesystem/inode quota.** Disk checks can overshoot between checks, and filesystem exhaustion can interrupt durable writes. Hard quota enforcement is unverified. Put results on a filesystem with a quota when strict host-disk isolation is required. Query/cancel tools remain available when admission is blocked.

PNG/JPEG accept RGB, grayscale and RGBA inputs, rejecting palette/CMYK and multiple frames. The adapter does not add orientation, alpha, or color conversions; original scientific APIs handle decoding. EXIF/alpha/grayscale scientific equivalence remains a model-validation gate. Encrypted/malformed PDFs, extension/content mismatches, oversized raster pages, symlinks, nonregular files and path escapes are rejected.

## Lifecycle and recovery

Lock order is request stripe → admission → job state. Request stripes are fixed in-memory objects, not unbounded per-ID files. The exclusive `.owner.lock` inode is never deleted. A second owner exits `STORE_IN_USE`. Science children inherit the lease until terminated. Clean EOF/SIGTERM cancels queued jobs, stops children, writes terminal states, then releases ownership. A detached launcher watchdog stops its uniquely named container after launcher death.

`job.json` is the durable queue reservation; `requests/<UUID>.json` indexes it. Writes use fsync, atomic replacement and directory fsync. Restart reconstructs missing indexes, recovers queued work using persisted deadlines, and never automatically reruns a started attempt. A validated publication commit wins over an interrupted state update and preserves completion time; public files without a commit are unavailable. Lost started work becomes `WORKER_LOST`.

Recovery removes unreserved job directories without `job.json` or an index, private `.prepare` scratch on the next startup (failed preparation logs stay until then), and abandoned retry-index `.tmp-*` files. It retains terminal inputs/intermediates/logs/results for user management. Corrupt/unsupported jobs are logically quarantined (left in place), block admission, and leave healthy committed queries available. Missing artifacts return `ARTIFACT_MISSING`; missing indexed jobs return `JOB_UNAVAILABLE`, without recomputation. Back up the entire results directory before manual repair. Deleting both a job and its retry index removes deduplication guarantees for that UUID.

Control reads/writes use directory descriptors and no-follow opens. Artifact queries require allowlisted hashes. Scientific libraries operate in private newly created job directories. Users with host write access to these folders or Docker are inside the trust boundary; this is not a sandbox against a malicious host administrator. Input stays local, but structures returned through MCP can reach the connected external LLM; agree on data scope before enterprise documents.

## Verification

```sh
uv run --project mcp pytest -q mcp/host_tests mcp/tests
```

Fast tests use fake science, real child processes, and a real MCP stdio subprocess. Model/Docker checks are opt-in and fail when opted into without required resources:

```sh
RUN_CMAGE_MODEL_TESTS=1 CMAGE_TEST_IMAGE=sha256:YOUR_IMAGE_ID uv run --project mcp pytest -q -m model mcp/tests
RUN_CMAGE_DOCKER_TESTS=1 CMAGE_TEST_IMAGE=sha256:YOUR_IMAGE_ID uv run --project mcp pytest -q -m docker mcp/tests
```

Manual automated-transport smoke test against the prepared image:

```sh
mcp/.venv/bin/python mcp/scripts/smoke_local.py \
  --image sha256:YOUR_IMAGE_ID \
  --inputs /absolute/path/to/input-files \
  --results /absolute/path/to/result-files \
  --sample example.png figure
```

Automated MCP transport checks are separate from Codex Desktop/Claude Desktop UI verification.

## Hosted HTTP server (Phase 2)

For C-CAS operators only; the local stdio server above is unchanged and needs none of this. Design: [implementation plan](docs/C-MAGE_MCP_IMPLEMENTATION_PLAN.md). Code: `src/cmage_mcp/hosted/` (FastMCP 2.13.0.2, Redis/Celery), installed only through the `hosted` extra.

Containers (`compose.hosted.yml`, project `cmage`): `cmage-mcp` (HTTP `/mcp`, upload PUT, result GET, `/healthz` liveness, `/readyz` readiness), `cmage-worker` (one job at a time, per-request models), `cmage-maintenance` (expiry, queue timeouts, redispatch), `cmage-redis`. All run read-only, non-root (UID/GID 10001 by default), without capabilities. Only `cmage-mcp` joins the ingress network `mcp-proxy`; the others sit on an internal network without egress. The Dockerfile `control` and `worker` stages build the hosted images; its last stage is still the local image.

```sh
cd mcp
cp .env.local.example .env.local          # edit CMAGE_PROJECT_ROOT and origins
mkdir -p "$CMAGE_PROJECT_ROOT/mcp-results/cmage" && sudo chown 10001:10001 "$CMAGE_PROJECT_ROOT/mcp-results/cmage"
docker compose -f compose.hosted.yml --env-file .env.local up -d --build
python3 scripts/hosted_deploy_check.py --results "$CMAGE_PROJECT_ROOT/mcp-results/cmage"
```

EC2 production deployment: [mcp-infra/docs/DEPLOY_EC2.md](../../mcp-infra/docs/DEPLOY_EC2.md) ("C-MAGE hosted service"). The ingress (`mcp-infra`, `services.json` entry `cmage`) must be configured separately. Keep `CMAGE_UPLOAD_ALLOWED_ORIGINS` equal to `upload_origins` there, and include the public host plus `cmage-mcp` in `CMAGE_MCP_ALLOWED_HOSTS`.

Operator commands (run inside `cmage-mcp`):

```sh
docker compose -f compose.hosted.yml exec cmage-mcp /opt/control/bin/python -m cmage_mcp.hosted.admin status
docker compose -f compose.hosted.yml exec cmage-mcp /opt/control/bin/python -m cmage_mcp.hosted.admin drain
docker compose -f compose.hosted.yml exec cmage-mcp /opt/control/bin/python -m cmage_mcp.hosted.admin undrain
```

Before a redeploy: `drain` (new uploads/submissions get a retryable `SERVICE_UNAVAILABLE`), wait until `status` shows `running_jobs: 0` or the deadline passes, replace the containers, then `undrain`. Jobs cut off by a replacement become `WORKER_LOST` and are not rerun.

Troubleshooting:

- `/readyz` 503: Redis unreachable, worker heartbeat stale (models still preparing, or worker down), free space below `MIN_FREE_BYTES`, or drain on. `/healthz` stays 200 so autoheal does not restart MCP for these.
- Jobs fail with `RESOURCE_LIMIT`: the worker cgroup recorded an OOM kill; raise `CMAGE_WORKER_MEMORY` (swap stays blocked: `memswap_limit` equals `mem_limit`).
- Jobs fail with `TIMEOUT` while CASCADE is busy: both workers share 2 vCPUs; re-measure the limit with both running.
- Upload fails in the panel without an HTTP status: usually CORS (origin missing from `CMAGE_UPLOAD_ALLOWED_ORIGINS`; `docker logs cmage-mcp` prints the rejected host as `upload origin not allowed`) or an Nginx 413/429. The defaults allow `https://*.claudemcpcontent.com` and `https://*.web-sandbox.oaiusercontent.com`: both hosts derive the sandbox origin from a hash of the exact registered MCP server URL ([Claude](https://claude.com/docs/connectors/building/mcp-apps/troubleshooting.md), [ChatGPT](https://developers.openai.com/plugins/guides/widget-origin-migration)). Any app on those hosts passes the origin check; the per-upload bearer token still decides access.

Residual risks (anonymous research prototype): anyone with a job_id can view or cancel that job. MCP, worker and maintenance share `/data/jobs` under one UID, so a decoder exploit in the worker could read or change other jobs; isolation is behavioral, not enforced. The queue is FIFO with per-IP Nginx limits only; per-user fairness is not guaranteed.

Tests (from the C-MAGE root; the `hosted` extra is required and its absence fails, not skips):

```sh
uv run --project mcp --extra hosted pytest -q mcp/hosted_tests
uv run --project mcp --extra hosted --group ui playwright install chromium   # once
RUN_CMAGE_UI_TESTS=1 uv run --project mcp --extra hosted --group ui pytest -q -m ui mcp/hosted_tests
uv sync --project mcp --frozen   # afterwards: restore the local-only environment
```

Hosted tests use fake science, a fake Celery sender, and a mock MCP Apps bridge in Chromium. They do not cover real Redis/Celery, real Docker deployment, EC2, or real ChatGPT/Claude clients.
