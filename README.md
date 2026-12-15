# Steve

**A cloud-based autonomous coding agent.** Point it at one of your GitHub repos, describe what you want, and it works in an isolated cloud sandbox — reading code, running commands, editing files, running tests — then pushes a branch and opens a real pull request.

You watch the whole thing happen live: every command it runs, every file it touches, every decision it makes.

> **Status:** running at [api.smudgee.xyz](https://api.smudgee.xyz), currently invite-only (new accounts need admin approval). This is a personal project, not a product — but it is a real deployment doing real work, not a demo.

---

## What makes it different

Most "AI writes code" demos run the model in a loop and hope. The interesting parts here are the ones that deal with what happens when things go wrong:

- **The agent loop runs *outside* the sandbox.** The sandbox is a dumb remote exec target. If it dies mid-task, that costs a filesystem — not the conversation, the plan, or the work. A crashed sandbox is one failed tool call against a replaceable executor.
- **Every session is crash-recoverable.** Conversation history lives in an append-only Postgres event log, code is checkpointed to git after every commit, and session ownership is a Postgres lease with a fencing check on every write. A worker that pauses too long and loses its lease is *refused* by the database rather than quietly interleaving with whoever took over.
- **The live stream survives disconnection.** Progress arrives over SSE, but the durable log is what's authoritative — reconnect and it replays from `Last-Event-ID` instead of leaving a silent hole in the transcript.
- **An independent verifier reviews the work before any PR opens.** It runs with a deliberately restricted, read-only toolset, so it structurally cannot alter the state it's judging.
- **It knows when it's stuck.** Circuit breakers catch both "five tool calls failed in a row" and the subtler "this same command has failed six times in twenty minutes, with unrelated successes in between."

---

## How it works

```
   Browser (React SPA)
        │  REST  +  SSE (live progress)
        ▼
   Backend (FastAPI)
        │  appends to the event log, marks the session `runnable`
        ▼
   ┌──────────────┐        claim         ┌──────────────────┐
   │  PostgreSQL  │ ◄──────────────────► │   Agent Loop     │
   │              │   FOR UPDATE         │   (FastAPI)      │
   │  events      │   SKIP LOCKED        └────────┬─────────┘
   │  sessions    │                               │
   │  workers     │                               ▼
   └──────────────┘                      ┌──────────────────┐
        ▲                                │   E2B Sandbox    │
        │        Redis (pub/sub)         │  one per session │
        └────────────◄───────────────────┴────────┬─────────┘
                                                  │
                                                  ▼
                                          GitHub: branch + PR
```

Nothing addresses anything. Backend never calls a worker; workers never call backend. Both read and write shared state, which is what lets either tier restart without orphaning a session.

**A session's life:** you send a message → backend appends it to the log and marks the session runnable → some worker claims it → that worker provisions a sandbox, clones your repo on a fresh branch, and starts the tool-calling loop → progress streams to your browser → the agent commits and pushes as it goes → when done, it opens a PR.

---

## Features

**Working with your code**
- One isolated E2B sandbox per session — no two sessions ever share one
- Repo cloned on a dedicated branch; commits pushed continuously as checkpoints
- Live workspace view: file tree, file contents, per-file diffs, and the cumulative diff against your base branch — all while the agent works
- Opens real pull requests, and can read PR status and CI checks back

**Watching it work**
- Token-by-token streaming of the agent's reasoning
- Every tool call shown with its arguments and result
- Live shell output as commands run
- Reconnect at any time without losing history

**Staying in control**
- The agent pauses and asks when it needs a decision — sessions resume the moment you reply
- An independent verifier checks the work before a PR is opened
- Idle sessions and their sandboxes are reaped automatically, so nothing bills forever

**Under the hood**
- Three LLM providers behind one interface: Anthropic Claude, Azure OpenAI, and any OpenAI-compatible endpoint (Llama etc.) — switchable by config, with conversations stored in a vendor-neutral format so swapping providers needs no data migration
- GitHub App authentication with short-lived, repo-scoped installation tokens — never persisted, never sent to the browser
- Automatic history compaction for long-running sessions
- Sandbox crash detection and rebuild, with the model explicitly told what was lost

### The agent's tools

| Group | Tools |
|---|---|
| **Shell** | `shell_exec`, `shell_view`, `shell_write`, `shell_kill` — including long-running background processes |
| **Editor** | `open_file`, `str_replace`, `multi_edit`, `create_file`, `insert_at_line`, `undo_edit` — against the sandbox filesystem API, never `sed`/`echo` |
| **Search** | `grep`, `glob_files` |
| **Testing** | `run_test_suite` |
| **Git / GitHub** | `git_create_pr`, `git_view_pr`, `git_update_pr_description`, `git_pr_checks`, `git_list_repos` |
| **Planning** | `update_plan` |
| **You** | `message_user`, `wait`, `list_secrets` |

---

## Tech stack

| | |
|---|---|
| **Backend / Agent Loop** | Python 3.13, FastAPI, SQLAlchemy 2.0 (async), asyncpg |
| **Frontend** | React 19, TypeScript, Vite, Tailwind, Monaco |
| **Data** | PostgreSQL 16 (partitioned event log), Redis 7 (pub/sub) |
| **Sandboxes** | E2B (Firecracker microVMs) |
| **LLM** | Anthropic Claude · Azure OpenAI · OpenAI-compatible |
| **Infra** | Docker Compose, Caddy (auto-TLS), Terraform, Azure |

---

## Running it locally

**You'll need:** Docker, [uv](https://docs.astral.sh/uv/), Node 20+, and a GitHub App (see below).

```bash
git clone https://github.com/<you>/CloudAgent.git
cd CloudAgent

cp .env.example .env          # then fill it in — see Configuration
./dev.sh                      # Postgres + Redis + migrations + all three services
```

`dev.sh` brings up the whole stack: frontend on `:5173`, backend on `:8000`, agent loop on `:8001`.

```bash
./test.sh                     # all three packages
./test.sh backend             # just one
```

### Creating the GitHub App

Steve authenticates as a GitHub App so it can act on your repos with short-lived, repo-scoped tokens rather than a long-lived PAT.

1. Go to **Settings → Developer settings → GitHub Apps → New GitHub App**
2. Permissions: **Contents** (read/write), **Pull requests** (read/write), **Metadata** (read)
3. **Setup URL:** `http://localhost:8000/api/github/setup-callback`
4. **Callback URL:** `http://localhost:8000/api/auth/github/callback`
5. Generate a private key, save it to `secrets/github-app-private-key.pem`
6. Note the App ID, slug, and OAuth client ID/secret for your `.env`

---

## Configuration

All configuration is environment variables — see `.env.example` for the annotated list.

**Required**

| | |
|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://…` |
| `REDIS_URL` | |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `GITHUB_APP_SLUG` | |
| `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `GITHUB_APP_WEBHOOK_SECRET` | |
| `SESSION_SECRET_KEY`, `INTERNAL_SHARED_SECRET` | |
| `E2B_API_KEY`, `E2B_SANDBOX_TEMPLATE` | |
| `LLM_PROVIDER` | `anthropic` \| `azure_openai` \| `llama` — plus that provider's keys |

**Worth knowing**

| | |
|---|---|
| `WORKER_ID` | Stable identity for the agent loop across restarts. Without it a restart can't recognise — or free — the sessions its own predecessor held. |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `(pool + overflow) × process count` must stay under Postgres's `max_connections`. Undersizing is *not* the safe direction — see `claude/NewArchitecture.md` §16. |
| `UVICORN_WORKERS` | Backend only. The agent loop must stay single-process. |

---

## Deploying

Single-VM Docker Compose behind Caddy, provisioned with Terraform.

```bash
cd infra/azure && terraform apply    # VM, network, DNS
# then, on the VM:
./deploy.sh                          # pull → build → migrate → restart
```

`deploy.sh` builds before migrating on purpose: the Dockerfile copies source into the image, so migrating first would run whatever revisions the *previous* image contained. It prints the schema revision on both sides of the upgrade so a migration that didn't run is visible rather than silent.

`backup.sh` dumps Postgres and prunes old dumps — install it as a daily cron job.

---

## Project layout

```
backend/          FastAPI: auth, sessions, SSE, GitHub App flow
agent_loop/       The tool-calling loop, tool implementations, sandbox control
cloudagent_core/  Shared: SQLAlchemy models, Alembic migrations, GitHub App auth
frontend/         React SPA
infra/azure/      Terraform
claude/           Design docs and build plans
```

`claude/NewArchitecture.md` is the deepest one — the coordination model, the event log, partitioning, and the request-path performance work, with the reasoning and the measurements behind each decision.

---

## Known limitations

- **Invite-only.** New accounts need admin approval.
- **Single deployment.** One VM, one Postgres. Backups exist; HA does not.
- **No spend visibility yet.** Token usage isn't recorded, so there are no per-user cost limits.
- **No MCP support** and no browser tool inside the sandbox — both planned.
- Crash recovery is implemented and unit-tested, but has not yet been exercised by a real production crash.
