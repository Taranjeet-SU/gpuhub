# GPU Hub

Web portal for the shared GPU server. Four sections, each with its own link (`#/overview`, `#/models`, `#/processes`, `#/admin`):

- **Overview**: health alerts (disks, GPU temperature, RAM), a bar showing who holds GPU memory, history of memory by holder
  with event markers, plus a GPU usage chart (peak and average) at the top of History, and CPU and RAM charts (1 hour / 24 hours / 2 days). On the Macs, GPU busy comes from `ioreg` (no admin rights needed) and memory per process is the footprint Activity Monitor shows, not RSS, which leaves out much of a model's memory. The CPU chart zooms in when a server is quiet. Click a bar segment to see that holder's processes.
- **Notebooks**: start Jupyter sessions (JupyterLab with the GPU, 32 GB RAM cap, all CPU cores) for 1 minute to 1 week.
  Requests start straight away if the GPU memory asked for is free, otherwise they wait in a queue. Each session card shows
  time left, GPU memory and RAM use, and every notebook kernel with its GPU memory (interrupt / restart / shut down).
- **Models**: models on the shared Ollama server, grouped by whether they fit in free GPU memory. Load or book a model, see a
  countdown, add time, copy the endpoint or a curl example, unload. **Add a model** downloads from the Ollama library with progress.
- **LLM API**: an OpenAI-compatible endpoint for `qwen3.8:27b` (vLLM on GPU 2) with three pages: **Quickstart**
  (create a key, install, copy an example), **API keys** (create, shown once; revoke; each key expires 14 days after it is created and then gets a 401 `invalid_api_key` "This API key expired…" error. Admins can extend any key (**Extend** in LLM API › API keys: a day picker: click or drag to the new last day, 1 to 14 days per extension, counted from its current expiry, or from now if it has already expired, which turns it back on), up to 365 days from today, or choose **Never expires**; **Set expiry** on such a key puts an expiry back, 1 to 14 days from now. A key that never expires has `expires` = `KEY_NEVER` (year 9999) and gets no expiry cards. All of this is recorded in the Activity log and the expiry cards are sent again for the new date. Set `GPUHUB_KEY_TTL_SECS` to change the lifetime; keys from before this existed expire 14 days after their creation date. If a Google Chat webhook is set, GPU Hub posts a card 2 days before a key expires (`GPUHUB_KEY_WARN_SECS`) and another when it has expired, once per key; both quote the error message) and **Usage** (input, cached input and
  output tokens over time, per user and per key, and each request).
- **Processes**: who is on the GPU, what they run, GPU activity / idle time, and (admins) **Stop** or **Stop container**.
  Processes outside containers that are idle for over an hour are highlighted and listed first. Only admins see full command lines.
- **Admin**: setup checklist, sign-ups waiting for approval, users and roles, and a filterable activity log.

The header shows when data was last updated, and a red banner appears if data stops arriving.
The UI is in `static/` (`index.html`, `app.css`, `app.js`, self-hosted Atkinson Hyperlegible Next font). There is no build step.

## Run

```bash
cd ~/gpuhub
python3 app.py create-admin <your-username>          # once; prompts for a password
python3 app.py serve --host 0.0.0.0 --port 8095      # open http://<server-ip>:8095
```

New users click **Create account** and choose what they need: **GPU access** or **LLM API only**. An admin approves them in the Admin tab and picks their access there (the request is preselected):

| Access | Role | Can use |
|---|---|---|
| GPU user | `user` | Overview, Notebooks (GPU 2), Files, Models, LLM API, Processes |
| LLM API only | `llm_user` | Only the LLM API tab: their own API keys and token usage. The server refuses every other API with 403. |
| Admin | `admin` | Everything, including Admin |

Admins can change anyone's access later with **Edit permissions…** in Admin › Users: start from a preset (GPU user, LLM API only, Admin) and switch individual permissions on or off. Overview and Processes, Jupyter notebooks (and which servers), Files, Ollama models, LLM API. Each API route checks its permission on the server (403 otherwise); API keys of an account without the LLM API permission get OpenAI's 403 `permission_error`. Changes reach a signed-in person within 30 s.

The Admin activity log shows 10 entries per page, with filters for who, what (including LLM API) and free text.

Requires only Flask and psutil (both already in the anaconda Python on this server).

## Sign-in, sessions and passwords

- A sign-in lasts 7 days from the last visit (each visit starts the 7 days again). Disabling an account signs it out at once.
- **Change password**: the menu under your name in the top bar. Other browsers signed in to the account are signed out.
- **Security question**: chosen at sign-up (existing accounts set it from the menu under their name; they are reminded once per browser session). Only a salted hash of the answer is stored; answers are not case-sensitive and spaces are ignored.
- **Forgot your password?** asks for the username, shows the account's security question, and a correct answer sets a new password and signs out every session. 5 wrong answers lock that account's reset for 30 minutes; one network address gets 20 tries an hour. Unknown usernames get a stable made-up question, so the form doesn't reveal which accounts exist.
- **Can't remember the answer?** on that form asks the admins for a reset link (the reply is the same whether or not the
  account exists). Admins see the request under Administration › Users and access and click **Create reset link**, or use
  **Reset password…** on any account. The link works once, for 24 hours; only a SHA-256 fingerprint of it is stored. Using it
  sets the new password and signs out every session of that account. There is no email: admins send the link directly.
- Admin locked out: `python3 app.py create-admin <name>` on the server sets a new password (and signs out old sessions).

## Two GPU servers

`data/nodes.json` lists the servers. GPU 1 is this machine; GPU 2 is reached over SSH as
`utkarsh.sanwal` with this account's key - nothing listens on a new port there.

| | GPU 1 | GPU 2 |
|---|---|---|
| Who can start Jupyter sessions | admins only (`sessions_for: admins`) | everyone (`sessions_for: all`) |
| Workspaces (`/work` in JupyterLab) | `/home/gaganjot.singh/gpuhub/workspaces/<user>` | `/home/utkarsh.sanwal/gpuhub/workspaces/<user>` |
| JupyterLab runtime | `runtime/pytorch` | `~utkarsh.sanwal/gpuhub/runtime/pytorch` |
| Ollama | `127.0.0.1:11434` | `127.0.0.1:11434` on .93, via an SSH tunnel |
| Ollama address for code | `http://inference.grazitti.com/gpuhub/ollama/gpu1` | `http://inference.grazitti.com/gpuhub/ollama/gpu2` |

Files and models are kept separately on each server. Sessions on GPU 2 are reached through an SSH tunnel per session.

## Files tab

Users see their own workspace on each server; admins can pick any user. Browse, upload (up to 1 GB per file, the
nginx `client_max_body_size`; change `GPUHUB_UPLOAD_MAX_GB` together with it), download files or whole folders as zip,
new folder, rename, delete. Every path is checked to stay inside the workspace (`deploy/fs_helper.py`, copied to
GPU 2 automatically). Admin › Workspaces lists sizes per server and can delete a workspace (no automatic deletion).

## Jupyter sessions

- Each session is a Docker container `gpuhub-s<id>` with `--gpus device=0 --memory 32g`, a read-only root file system and
  no extra capabilities. The user's workspace (`workspaces/<user>/`, on `/home`) is mounted at `/work` and kept between sessions.
- JupyterLab is reached at `/s/<id>/lab` through the portal's built-in proxy; only the session's owner can open it and
  Jupyter tokens never reach the browser. The portal serves on the public port; Flask itself listens on `127.0.0.1:18095`.
- Packages installed with `pip` / `%pip` go into the user's own environment in the workspace (`/work/.venvs/<env>`)
  and are kept.
- Environments: **PyTorch** (torch 2.13, CUDA 13, Python 3.12) reuses the vLLM image already on the server, with JupyterLab
  kept in `runtime/pytorch/` on `/home`. Prepare an environment with `bash deploy/setup-env.sh <name> <image>`.
  TensorFlow and Base CUDA are listed as "not yet": their images need space on the root disk, which holds Docker's storage.
- **Claude Code** is a tile in JupyterLab's launcher (or `claude` in a terminal). Users sign in with their own Claude account.
  Its login, settings and history are in `/claude`, a private folder per session (`claude-sessions/<instance>/s<id>` next to
  `workspaces/` on that server, mode 700, not visible in Files). It survives a pause and is deleted when the session ends or is
  deleted; a sweep every minute removes leftovers. Install or update on a server with `deploy/setup-claude.sh` (copies that
  account's own Claude Code into the read-only runtime; auto-update is off in sessions). Sessions paused before this existed get it on resume.
- Idle alerts: sessions with no activity, and Jupyter kernels outside GPU Hub with no GPU activity, for 24 h are reported
  to Google Chat (at most once a day each). The webhook lives in `data/notify.json` (mode 600) - never commit it.
  Admins can send a test message from **Admin › Idle alerts**.

## LLM API (OpenAI-compatible)

```python
from openai import OpenAI            # or: from langchain_openai import ChatOpenAI(base_url=..., api_key=..., model=...)
client = OpenAI(base_url="http://inference.grazitti.com/gpuhub/v1", api_key=os.environ["GPUHUB_API_KEY"])
client.chat.completions.create(model="qwen3.8:27b", messages=[{"role": "user", "content": "Hello"}])
```

- **Server**: container `gpuhub-vllm-qwen` on GPU 2, from `cyankiwi/Qwen3.8-27B-AWQ-INT4` (4-bit; the full model does not fit
  in 32 GB). Up to 64k tokens per request (input + output), 16 requests at once. The KV cache is FP8 (about 92k tokens in total); in BF16 a 64k request would not fit next to the weights. Prefix caching is on; for this hybrid model it works in blocks of 1,568 tokens, so only shared prefixes of at least that length (long system prompts, documents, chat history) show up as cached tokens. It listens only on
  127.0.0.1:8100 on GPU 2 and has `--restart unless-stopped`. Settings are in `data/llm.json` (mode 600; it also holds the
  internal key vLLM is started with). Weights are in `~utkarsh.sanwal/gpuhub/vllm/hf`.
- **Start / stop**: admins use the buttons in **LLM API**, or `python3 app.py llm start|stop`. It takes 80% of GPU 2's
  memory, so stopping it is how to make room for large Jupyter sessions there.
- **Keys**: `ghk_…`, shown once; only a SHA-256 fingerprint is stored. Revoked keys and disabled users get 401 at once.
- **Input limit per request**: each key may send at most 70,000 input tokens in one request (`KEY_INPUT_DEFAULT`). Admins
  raise or lower it per key (1,000 up to the longest context a model is served with, 131,072 for Qwen4) with **Change** in
  the Input limit column of LLM API > API keys (`api_keys.max_input`, NULL = default; audit action `llm_key_input`).
  The portal counts the input before forwarding, with the model's own tokenizer (`tokenizer.json` fetched once from
  the model folder into `data/tokenizers/`; if that fails it estimates 3 characters per token, which errs high),
  plus the chat template's tokens per message and around tool definitions (within a few tokens of what the model reports); each image counts as 1,000 tokens. A longer
  request gets 400 `input_tokens_limit_exceeded` and never reaches the model (it isn't counted in Usage).
- **Requests at once per key, with a queue**: each key runs at most 4 requests at the same time (`KEY_CONC_DEFAULT`).
  More are never refused for that: they wait in the key's own queue and start, oldest first, as soon as one of the
  key's requests finishes (`key_gate_acquire` in `app.py`; FIFO hand-off, so a raised limit or a freed slot goes to the
  oldest waiter). Admins change it per key from 1 up to every request slot of the largest model pool (16 for Qwen4 on
  two Macs) with the **At once** column of LLM API > API keys (`api_keys.max_concurrent`, NULL = default; audit action
  `llm_key_concurrency`); requests already waiting use a new limit within half a second. Safety nets: at most 200
  waiting per key (`KEY_QUEUE_MAX`), and after 29.5 minutes of waiting (`KEY_QUEUE_WAIT_MAX`, under nginx's 1800 s
  timeout for `/gpuhub/v1/`, raised from 600 s on 17 Dec 2026) a request gets 429 `rate_limit_exceeded`; both answers say what to do. A waiting request
  whose caller hangs up leaves the queue (aiohttp doesn't cancel handlers on disconnect, so the waiter checks its
  connection every 0.5 s). Each response has `x-gpuhub-queue-wait-ms`; the wait is stored in `llm_usage.queued_ms` and
  shown as "queued" next to Time in Usage > Requests (the wait itself is in the opened row). The queue holds requests before the load balancer, so a
  waiting request doesn't count as load on any Mac. The limit is per key, so one program sending many requests can't
  hold every Mac slot while others wait.
- **Quickstart playground** (LLM API › Quickstart, step 3, since 17 Dec 2026): pick a model and thinking level, write a
  system prompt and message, set max tokens and streaming, paste an API key (kept in the browser tab's sessionStorage
  only; a key created on the page fills it in) and send. The request goes from the browser to `/gpuhub/v1/chat/completions`
  like any client, so it counts as that key's usage. The answer streams in, with the thinking text in a collapsible
  section and stats: first token, total time, output and thinking tokens, speed, input and cached tokens, and the Mac
  that served it (`x-gpuhub-replica`). Beside it, the same request as code - Python or JavaScript, with the OpenAI SDK
  (`openai`) or LangChain (`langchain-openai` / `@langchain/openai`), or curl - updated as the form changes; step 2
  shows the matching install command. JavaScript examples are ES modules (save as `hello.mjs`, Node.js 18+). Thinking
  settings go in the request body: `reasoning_effort`, or `thinking_budget` / `chat_template_kwargs` (Python
  `extra_body=`, LangChain.js `modelKwargs`). All 30 combinations were run against the API on 17 Dec 2026.
- **API keys page for admins** (redesigned 17 Dec 2026; the earlier version and a rollback script are in
  `backups/api-keys-ui-before-redesign-2026-12-17/`): everyone's keys by default (Everyone / Mine), a search box
  (name, owner or key prefix), filter chips with counts (all, expiring within 3 days, expired, changed limits, never
  used, revoked), sortable Key / Owner / Expires / Last used, one **Limits** column that says "Default" unless the key's
  input limit, requests at once or server pin differ, and a **Manage** menu per key (extend or set expiry, input
  limit, requests at once, revoke - the same dialogs as before). Regular users keep the simple list. Page text now
  uses the full width of the page on every page (the 70-96 character caps were removed).
- **Usage page** (redesigned 17 Dec 2026; the earlier version and a rollback script are in
  `backups/usage-ui-before-redesign-2026-12-17/`):
  - **Right now** (moved to LLM API › Models on 17 Dec 2026; refreshed every 3 s, for everyone with LLM API access): one card per server copy of a model with its
    request slots as cells, how many are busy, how many wait on that server (oMLX `/api/status` `active_requests` /
    `waiting_requests`, read every 5 s, raised to the portal's own instant in-flight count when that is higher) and how
    many it answered in the last hour. A card turns amber while the load balancer skips that server. A **Key queues**
    card shows requests waiting in key queues; **Show keys** lists keys with requests in progress (admins see every key,
    others only their own). The list opens by itself while something waits.
  - A filter row (whose usage for admins; 24 hours / 7 days / 30 days / All time) above two tabs.
  - **Overview**: four numbers (requests and average time, failed share, input tokens and the cached share, output
    tokens and the thinking share), one chart switched between requests (answered / failed), input tokens (new /
    cached) and output tokens (answer / thinking), and **Top keys** (8 largest, "Show all"; sortable). Clicking a key
    opens its requests; "See them" under Failed opens the failed requests. On screens wide enough the chart and the
    table sit side by side.
  - **Requests**: the per-request log, 25 per page, filterable to failed requests and to one key (`/api/llm/usage`
    `key=<id>`, `failed=1`). Columns: when, user, key, **Served by** (`llm_usage.node`), tokens in → out, time, result;
    the ▸ button opens the call, model, cached and thinking tokens and the key-queue wait.
- **Hang-ups**: when the caller closes its connection while the answer is being sent, the request is recorded as 499
  ("Cancelled by the caller"), not 502, so it doesn't count against a Mac. (Before 17 Dec 2026 such hang-ups were stored
  as 502; the portal log has 162 of them from 7 to 17 Dec 2026, from six users' programs.)
- **Compatibility**: requests go through the portal, which checks the key, then forwards to vLLM. Responses are vLLM's
  OpenAI-format responses unchanged. Errors use OpenAI's status codes and body (`invalid_api_key`, `model_not_found`,
  `context_length_exceeded`, invalid JSON, invalid URL, 503 when the model is stopped), plus an `x-request-id` header.
  Tool calling (`qwen3_coder` parser), streaming, JSON output and images work. Qwen thinks before answering; the
  reasoning is in `message.reasoning`. Turn it off with `extra_body={"chat_template_kwargs": {"enable_thinking": False}}`.
- **Usage tracking**: every call to `chat/completions`, `completions` and `responses` stores user, key, input tokens, cached
  input tokens (`prompt_tokens_details.cached_tokens`), output tokens, status and time in `llm_usage`. For streams the portal
  asks vLLM for the final usage chunk and removes it again if the client didn't request it, so clients see exactly
  what they asked for.

### Where the LLM API runs (Dec 2026)

All LLM API models are served from **Mac Studio 2**, and Qwen4 also from Mac Studio 1 (see Load balancing below) (Apple M5 Ultra, 96 GB) with **oMLX 0.8.5**, run headless
from `/Applications/oMLX.app/Contents/MacOS/omlx-cli` and started/stopped by GPU Hub over SSH.

**Models are listed automatically from one folder: `~/gpuhub/models/` on Mac Studio 2.** Each folder directly inside it is
one model; GPU Hub checks the folder every minute (or on **Check now** under Models > LLM API models).

To add a model:
1. Copy an MLX model folder (for example from `mlx-community` on Hugging Face: `config.json`, tokenizer files and all
   `*.safetensors`) to `~/gpuhub/models/<folder-name>/`. Folder names may use letters, digits, `.`, `_` and `-` only.
2. Within a minute it appears under Models > LLM API models, named after its folder. **Rename** sets a different API name
   (stored in `data/llm.json` under `library.names`; the folder itself isn't renamed).
3. Press **Start**. Users see it in the Quickstart once it's running.

Folders that can't be used (incomplete weights, still copying, no tokenizer, nested one level too deep, unsafe name) are
listed under "Folders that can't be used yet" with what to fix. Removing a folder removes the model from the list.

| API name (`model=`) | Folder in `~/gpuhub/models/` | Weights | Port on the Mac |
|---|---|---|---|
| `nemotron-3.5:30b-a3b` | `nemotron-3.5-30b-a3b` | `mlx-community/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-mxfp8` (8-bit, ~30 GB) | 8110 |
| `qwen4:35b-a3b` | `qwen4-35b-a3b` | `mlx-community/Qwen4-35B-A3B-8bit` (8-bit, ~56 GB) | 8111 |
| `gemma-4-26b-a4b-it-8bit` | `gemma-4-26b-a4b-it-8bit` | Gemma 4 26B-A4B instruct, MLX 8-bit (~26 GB); APFS clone of the copy in `~/su_mutliarm_tests/claude/qwen4-mlx/models/` | 8112 |

How it works: the scan result is cached in `data/llm-library.json`; each model gets a fixed port (`library.ports` in
`data/llm.json`, from 8110 up) and its own oMLX server, whose settings and SSD cache live in `~/gpuhub/omlx-lib/<folder>/`
with a link to the model folder. All library models share the Mac's memory (group `mac2-memory`), so one runs at a time:
starting one stops the other.

Thinking levels (Quickstart > Thinking) are detected from each model's chat template during the scan:
- **effort** models (Qwen4: template has `reasoning_effort`): the model's own levels, sent as `reasoning_effort` (off/low/high/xhigh, default high).
- **budget** models (Nemotron, Gemma 4: template has `enable_thinking`): Off = `chat_template_kwargs.enable_thinking=false`;
  Low/Medium/High = `thinking_budget` 256/1024/4096 tokens (a cap enforced by oMLX); Max = no cap (the default). The config before the library is in `data/llm.json.bak-before-library`;
earlier backends (Qwen3.8 on GPU 2, Qwen3.6 and Qwen4 on Mac Studio 1) are in `data/llm.json.bak-before-mac2`.

### Model folders on both Mac Studios

`"library"` in `data/llm.json` is a list with one entry per Mac (Mac Studio 2 first, then Mac Studio 1 since
17 Dec 2026). Every MLX model folder in `~/gpuhub/models` on either Mac is listed under LLM API › Models within a
minute (Check now scans at once). A folder copied to both Macs becomes two copies of one model, load balanced (see the
switch below). Mac Studio 2's folders keep their ids (`lib-<folder>`); Mac Studio 1's are `lib-mac1-<folder>`, with
ports from 8120 and the `mac1-memory` group, so starting one stops whatever else holds that Mac's memory. A folder
already served by a hand-made backend on that Mac (Qwen4 on Mac Studio 1, `qwen4-mac1`, with its 524k context) isn't
listed twice. Renaming a folder renames it on every Mac.

### Load balancing (several copies of one model)

Every backend with the same API name (`model` in `data/llm.json`, or listed in its `aliases`) is a copy (replica) of one
model, and callers keep using that one name: `qwen4:35b-a3b` is served by Mac Studio 1 (backend `qwen4-mac1`) and Mac
Studio 2 (library folder `qwen4-35b-a3b`). For each request the proxy (`lb_pick` in `app.py`) chooses a copy:

- **Context per copy**: a request only goes to copies whose `max_len` holds its input; if none does it gets 400
  `context_length_exceeded`. Since 17 Dec 2026 Mac Studio 1 (`qwen4-mac1`) has `max_len` 524,288 and Mac Studio 2 keeps
  131,072, so requests over 131,072 tokens go to Mac Studio 1. For oMLX, `max_len` is GPU Hub's own limit (it isn't
  passed to the server). A 512k-token prompt needs about 10.7 GB of KV cache (20 KB a token: 10 full-attention layers)
  and takes an estimated 6 to 20 minutes to read, during which that Mac is effectively busy.
- **Load balancing switch** (LLM API › Models, admins): each model that runs on more than one server has a switch in
  its header. Off asks which server takes every request and stores it in `data/llm.json` as `"lb_off": {model: node}`;
  the other copy stays loaded (shown as **Standby**), so switching back on is instant. If the chosen copy isn't
  running, requests go to the other copies so the API keeps answering. Users pinned to a server (below) keep theirs.
  Changes are in the activity log (`llm_lb`). Route: `POST /api/llm/lb {model, enabled, node}`.
- **Users pinned to a server**: `"user_nodes": {"vishals": "mac1"}` in `data/llm.json` sends that user's requests only
  to the copy on that node (no failover to the other Mac); models that node doesn't serve are unaffected. vishals's
  key `vishal-key` allows 524,288 input tokens per request.

- **Load** of a copy = requests in progress / its `max_seqs` + prompt tokens still being read / 32,768
  (`LB_PREFILL_TOKENS`), plus requests a vLLM server's `/metrics` reports that didn't come through GPU Hub (oMLX's `/api/status` counts lag up
  to 5 s, so they are only displayed, not used for routing). The proxy sees every
  request, so its own counts are exact. A prompt stops counting once the first streamed bytes come back (it has been read).
  The least-loaded copy wins; on a tie, the one that has answered fewer requests.
- **Conversations stay put**: the API key plus the first ~6,000 characters of the prompt (tools, system prompt, opening
  messages: about one 1.5k-token cache block) identify a conversation, which goes back to the copy already holding that
  prompt in cache while that copy's load is within 0.25 of the least-loaded one (`LB_AFFINITY_SLACK`, about 2 requests
  on an 8-request copy). Short prompts aren't cached by oMLX anyway, so they are simply balanced.
- **Health**: only copies the 10-second check reports as Ready are used. Every 5 s each copy's `/health` is checked; a
  copy that fails it, refuses the connection, drops it, or answers 502/503/504 is skipped for 30 s, then 60 s, … up to
  5 min while it keeps failing. A request that failed that way **before anything reached the caller** is sent once more
  to another copy, so callers don't see the failure. Once a stream has started it is never retried.
- If every copy is skipped, the copies still Ready are tried anyway; if none is Ready, callers get the usual 503.
- `/v1/models` lists each name once. Each response has a header `x-gpuhub-replica` (the server id, e.g. `mac1`), and
  each request's server is recorded in `llm_usage.node`.
- Models > LLM API models shows the copies together, each one's requests in progress, and "Skipped for now" with the
  reason while a copy is out of rotation.

To add a copy: start the same model on another server as a backend with the same `model` name (and the same oMLX alias).

## How Ollama bookings work

1. **Load** checks that the model's estimated size (file size × 1.15) fits in the GPU's free memory right now.
2. The model is loaded with `keep_alive` set to the booking's length, so Ollama unloads it on time even if the portal is down.
3. Every 30 s a background check:
   - ends bookings whose time is up and unloads the model;
   - restores the timer if another client changed it;
   - reloads a booked model that Ollama dropped.
4. If several users book the same model, it is loaded once and stays loaded until the last booking ends.
5. Models loaded without a booking appear as **"Loaded – no booking"**. Admins can force-unload them.

## Stopping GPU processes (admins)

Each stop asks for a reason, which goes in the audit log. Before stopping, the portal re-checks that the process
ID still belongs to the same process.

| Process | How it is stopped | Setup |
|---|---|---|
| Inside a Docker container | `docker stop` (whole container; 15 s grace) | none (portal user is in the `docker` group) |
| Owned by the portal's Linux user | SIGTERM, then SIGKILL after 15 s | none |
| Owned by another Linux user | `sudo /usr/local/sbin/gpuhub-kill` (SIGTERM, then SIGKILL) | once: `sudo bash ~/gpuhub/deploy/install-kill-helper.sh` |
| Shared Ollama model runner | not killed - use **Force unload** in the Ollama tab | - |

The helper (`deploy/gpuhub-kill`) only stops processes that are on the GPU right now and still have the expected
start time. It refuses root processes, processes inside containers, and protected system processes. It logs to syslog.
To remove it: `sudo rm /usr/local/sbin/gpuhub-kill /etc/sudoers.d/gpuhub-kill`.

## Downloading Ollama models

Downloads come from `registry.ollama.ai`; `hf.co/...` names are also accepted. A download is refused if:
- the model is already downloaded;
- free space on the Ollama model disk would drop below `GPUHUB_PULL_RESERVE_GB`;
- 2 downloads are already running;
- a non-admin asks for a model larger than `GPUHUB_PULL_MAX_GB_USER`.

A running download is stopped automatically if the disk gets close to full. Cancelled downloads leave partial files
that Ollama reuses if the same model is downloaded again.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `GPUHUB_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama server to manage |
| `GPUHUB_OLLAMA_PUBLIC` | derived from the browser host | Endpoint URL shown to users |
| `GPUHUB_OLLAMA_MAX_HOURS` | `8` | Longest allowed booking |
| `GPUHUB_VRAM_OVERHEAD` | `1.15` | Model size × this = estimated GPU memory |
| `GPUHUB_OLLAMA_MODELS_PATH` | `/usr/share/ollama` | Path on the disk where Ollama stores models (used for the free-space check) |
| `GPUHUB_PULL_RESERVE_GB` | `10` | Disk space that must stay free after a download |
| `GPUHUB_PULL_MAX_GB_USER` | `50` | Largest download a non-admin can start |
| `GPUHUB_PULL_MAX_CONCURRENT` | `2` | Downloads allowed at the same time |
| `GPUHUB_DATA` | `./data` | Data directory |

Data (SQLite database, session key) lives in `data/`. GPU usage chart samples are kept for 2 days (`RETENTION_DAYS`) and process history for 30 days. LLM API: each request
(Usage > Requests) is kept for 2 hours (`LLM_DETAIL_SECS`, pruned every 5 minutes; 1 day before 17 Dec 2026); hourly totals of requests, input, cached and output
tokens per user, key and model (`llm_usage_hourly`) are kept forever, so Usage > 30 days and All time stay complete.
Thinking tokens (`usage.completion_tokens_details.reasoning_tokens`, part of the output) are recorded per request
(`llm_usage.reasoning_tokens`, shown in Usage > Requests) and in the hourly totals, from 8 Dec 2026; older requests show “–”.

### Daily and weekly cost saved reports (Google Chat)

At 18:30 IST (end of day; `GPUHUB_TZ`, default Asia/Kolkata) GPU Hub posts to the Google Chat space in `data/notify.json`:

- **Monday to Thursday**: "Daily LLM API cost saved" - requests, input and generated tokens and the cost saved since
  the previous weekday's 18:30 (Monday's card covers Friday 18:30 to Monday 18:30, the weekend included), plus this
  week so far and the overall saving.
- **Friday**: "Weekly LLM API report" instead - the 7 days to Friday 18:30: totals, the cost saved each day, the top
  three users by saving, and the overall saving.

18:30 rather than 18:00 because the totals are kept per UTC hour, which starts at :30 in IST, so the day lines up
exactly. Each report is posted once (audit `daily_report_sent` / `weekly_report_sent`); one missed while GPU Hub was
down is sent late, up to 12 hours after; a failed post is retried every 30 minutes. Change the time with
`"weekly_report": {"hour": 18, "minute": 30}` in `data/notify.json`; turn either off with
`"daily_report": {"enabled": false}` / `"weekly_report": {"enabled": false}`. Administration > Alerts shows the schedule
and the last report sent. (Code: `report_due`, `reports_tick`, `daily_report`, `weekly_report` in `app.py`.)

**Cost saved** is what the calls would have cost on a comparable paid API: Claude Haiku 5.5, which has the same prices as OpenAI gpt-6-luna ($0.10 per 1M input tokens, $0.01 cached, $0.50 output; prompts over 100K tokens $0.50 / $0.05 / $2.50). Thinking counts as output. Each request is priced when it is recorded (`llm_usage.ref_cost`, totals in `llm_usage_hourly.ref_cost`), so totals are kept forever. Requests from before this existed were priced from the stored history. The card also shows the figure for a mid-size model (Claude Sonnet 5.5 / gpt-6.2-sol, $2 / $0.10 / $10) for scale. Prices are in `COST_REF` / `COST_MID` in `app.py`. Hardware and electricity are not subtracted.

### Mac Studio health alerts (Google Chat)

Every 30 s GPU Hub checks each Mac Studio (nodes with `"kind": "mac"`) and each LLM API model running on one. A Mac counts as down when the sampler hasn't reached it over SSH for 90 s. A model counts as down when its server process has stopped, it doesn't answer `/health`, or a real test request (5 output tokens with the internal key, 90 s timeout) fails. The test request runs every 150 s and again right after any failure, so it adds almost no load.

After 2 failed checks in a row (about a minute) one card goes to the same Google Chat space as the other alerts. It says what is down, since when, why, and what that means for callers: either another Mac now takes the model's requests, or the API can't serve that model. Nothing more is posted while it stays down, and a "back up" card with the downtime follows when it recovers. Models on a Mac that is down are listed in that Mac's card rather than getting cards of their own.

Only models that are supposed to run are checked: a model is added when an admin (or `app.py llm start`) starts it, or the first time it's seen running, and removed when it's stopped from GPU Hub. Planned stops, starts (up to 15 min of loading) and portal restarts don't trigger alerts. The state is kept in `data/health.json`, so a restart doesn't repeat a card or forget an outage. Administration > Alerts shows the current state, and every card sent is in the activity log. The timings are `HEALTH_*` in `app.py`.

### Restarting GPU Hub

Run `bash ~/gpuhub/deploy/restart.sh`. It stops every running copy of the live portal (port 8095) started from this folder, waits until ports 8095 and 18095 are free, starts one copy and checks that it owns the internal port. Don't restart with `kill $(cat data/server.pid)`: if an older copy is still running, it keeps the internal port 18095 and the site keeps serving old code.
