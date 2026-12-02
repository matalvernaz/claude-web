# Agent / contributor notes

Project context for Claude Code (or any agent) working on this repo. Captures the non-obvious design decisions and gotchas that aren't visible from reading a single file in isolation.

## What this is

A Python FastAPI app that gives you a web UI for Claude Code, with the agent's own memory, `CLAUDE.md`, hooks, MCP servers, and skills all attached. Designed to be self-hostable behind an OIDC provider (Keycloak, Auth0, anything authlib can talk to).

Backend is `app.py` (routes, SSE, run lifecycle, permission plumbing, per-user-account API), with `auth.py` (OIDC code+PKCE via authlib) and `setup_flow.py` (in-browser sign-in flows for the bundled CLI, keyed per-credential).

## Architecture: the non-obvious choices

### Why `claude_agent_sdk` and not raw subprocess

We use the Python `claude_agent_sdk` because we need the `can_use_tool` callback to power in-browser permission prompts. The SDK still shells out to the bundled `@anthropic-ai/claude-code` Node CLI under the hood — **Node.js is a runtime requirement**. `setting_sources=["user","project","local"]` plus `system_prompt={"type":"preset","preset":"claude_code"}` are what make memory and `CLAUDE.md` auto-load.

### Permission UI

`can_use_tool` registers a `Future` per request, emits an SSE `permission_request`, the browser POSTs `/api/permission/{id}` to resolve it.

- `SAFE_TOOLS = {"TodoWrite"}` — auto-approved server-side.
- `NO_SESSION_ALLOWLIST_TOOLS = {"Bash"}` — UI hides the "Allow this session" button because `(tool, signature)` granularity is too coarse for Bash. **Server-side enforcement too**: even if a tampered client POSTs a session-allow for Bash, the callback refuses it.

### Task list

`task_list.py` rebuilds the chat's task list from the task tool traffic (`TaskCreate`, `TaskUpdate`, `TaskList`, `TaskGet`), one `TaskLedger` per run. It goes by **results, not calls**: a task exists once the CLI answers with its number, and an update counts once the CLI says it took (`tool_use_result` on the SDK message, `toolUseResult` in the jsonl; the result text is the fallback). A refused update changes nothing, "Task not found" drops the row, a `TaskList` answer replaces the whole list, and a created number that is not above every number held means the CLI is on a fresh list.

**The CLI names a chat's list after its session id, and a branch (`fork_session`) gets a new id and so a new, empty list.** `_prepare_run_task_list` tells the three cases apart:

- A plain resume (idle close, then the next message): same id, same list, nothing to do.
- A move to another account or personality mid-chat (`swap_respawn`): the same conversation, but a branch underneath. The CLI is started with `CLAUDE_CODE_TASK_LIST_ID` naming the list the chat had, and the new session id is recorded against that list in `session_task_list` so every later start names it again. Without this Claude loses its whole list at each move (`TaskList` answers "No tasks found") while the conversation still shows it.
- A branch the user asked for (`/fork`): both chats live on, so the branch keeps its own empty list. Its jsonl starts with a copy of the old chat's entries, original timestamps and all; `session_task_list.history_from` marks where the branch's own history starts, and entries before it are not counted.

An operator's own `CLAUDE_CODE_TASK_LIST_ID` in the service environment is left alone (one list for every chat; the panel is then only as good as what each chat happens to see). `_ensure_credential_home` creates `CLAUDE_HOME/tasks` up front so every credential home links to one store; a home that already has a private `tasks/` is not repaired, and a chat moved onto it will not find its list. All of this was checked against the real CLI (2.1.322) driven by a scripted model, through a scratch instance: move, close, resume, branch.

Known edges, left alone on purpose: after a move the old session id and the new one share one list directory, so going back and continuing the old session writes to the same list; a `claude` started by hand from inside a moved chat (through Bash) inherits the variable and shares the list too; and the list a moved chat starts with is read from the saved conversation, so a task result the old CLI had not written when it was cut off mid-turn is missed until the next `TaskList`.

- The same rebuild serves three places: live (`_sdk_message_to_events`), a run that resumes a saved chat (`_seed_run_task_list` replays the jsonl before the CLI starts), and page loads (`"tasks"` in `/api/sessions/{sid}` and `/api/chat/active`). A page attaches to a live run at the tail, so the list has to travel with the load; `run.todos_snapshot` is the last list sent by any provider.
- **Don't read the CLI's task files** (`$CLAUDE_HOME/tasks/<list id>/`). The list id is not always the session id (an env var or a team renames it) and the CLI has a second storage backend behind a flag. They are fine as a one-off check: on 2026-11-12 the rebuild matched all 79 lists on the homelab, every field.
- Helper agents' task calls stay out (they have `parent_tool_use_id` live and `isSidechain` in the jsonl).
- The page draws a loaded list with `drawTodosPanel`, which never touches the status line or the announcer; only a live `todos_update` goes through `updateTodosPanel`.

### Sessions read from disk

Session jsonl files at `$CLAUDE_HOME/projects/<sanitized-cwd>/*.jsonl` are the source of truth for transcripts. The web UI and any terminal `claude` CLI share state through these files. Sanitisation is the CLI's own rule — every character outside `[A-Za-z0-9]` of the resolved path becomes `-`, with a hash suffix past 200 characters — delegated to `claude_agent_sdk.project_key_for_directory` (`_sanitize_project_key`). Until 2026-10 the app replaced only `/`, `\` and `:`; that agreed with the CLI for `/workspace` but not for a Windows path with spaces, so `_startup_migrate_project_keys` rewrites `project_key` rows written under the old rule and folds any `projects/<old-key>` directory the app itself created into the CLI's directory.

Reopening a session keeps the full transcript in the DOM for screen-reader
heading navigation and browser find. `loadSession` replays it in short batches
via `scheduler.yield()` (a timer fallback on other browsers), suppressing scroll
geometry reads during each batch to avoid forced layout per message. Keep the
loading gate until replay finishes, then tail-attach to `live_run.next_idx`.
New chat cancels the fetch and invalidates the replay generation, so an older
batch cannot append to a fresh conversation. Browser regressions live in
`tests/test_local_ui.py`.

### Multi-project picker

Set `CLAUDE_WEB_PROJECT_DIRS=/a,/b,/c` to enable the project picker. Legacy single-CWD mode (via `CLAUDE_PROJECT_DIR`) is the fallback.

### Per-user Claude accounts

Each OIDC user can register, label, sign in to, switch between, and delete their own Claude credentials at `/account`. The header dropdown lists their slots (shared + each named cred).

- **Filesystem layout**: per-user `CLAUDE_CONFIG_DIR = $PERSONAL_HOMES_DIR/<safe_sub>/<id>/` — a symlink skeleton over the shared `CLAUDE_HOME` where **the credentials and the account's own CLI state are real per-home files** (`_is_account_state`: `.credentials.json`, `.claude_oauth_token`, `.anthropic_api_key`, `.anthropic_workspace_id`, `.claude.json`, the policy and remote-settings files, `backups/`). Projects, sessions, skills, settings stay shared, and the transcript jsonl is the same file regardless of slot. Mid-conversation slot toggles cancel + respawn the CLI with `--resume <session_id>` so the conversation picks up unbroken on the new credentials. `<safe_sub>` is `urlsafe_b64(sha256(sub))` — collision-free across distinct OIDC subjects. The previous "strip + truncate to 64 chars" naming could silently collide; a startup migration (`_startup_migrate_personal_homes`) renames legacy directories to the new hash names on first boot. The mirror copies whatever `CLAUDE_HOME` holds at creation time, and the CLI only creates `projects/` on its first transcript write — so `_ensure_credential_home` creates `CLAUDE_HOME/projects` itself first; otherwise an install whose first chat runs under a credential home (the portable Windows build) gets a private `projects/` per credential, the sidebar lists nothing, and a mid-chat account switch resumes into "No conversation found with session ID". `_startup_share_credential_projects` merges such private directories into the shared store and replaces them with links (junctions on Windows without Developer Mode; `_is_link` recognises both).
- **Account state is per home since 2026-10.** `.claude.json` holds the signed-in account's details (`oauthAccount`) and the feature flags the server last sent for it (`cachedGrowthBookFeatures`), and until then every home linked the shared one: each account ran on whatever the last account to start had left there. The visible symptom was the model picker flipping between Claude Code's full list and five bare aliases. A new home gets its own `.claude.json` seeded from the shared one minus the account keys (`_strip_account_config`) and minus `mcpServers`; `_startup_private_account_state` converts homes made before that, and on finding one scrubs the same keys and the policy files from the shared copy once.
- **MCP servers stay shared through a file.** User-scope and project-local servers live in `.claude.json`, so a chat on a credential home gets the shared file's servers as `--mcp-config <file>` (`_shared_mcp_config_file`, mode 600 under `$CLAUDE_WEB_STATE_DIR/shared-mcp/`). A file rather than inline JSON because their `env` blocks carry API keys and argv is public. The CLI merges it with the SDK's own `--mcp-config` and keeps this file's server on a name clash. A server added from inside a chat on a credential home lands in that home only.
- **A long-lived token doesn't know its account.** `claude setup-token` drops the account details its sign-in returns, and the token can't read the profile (`user:profile` scope), so the CLI only knows which account it is if that home's `.claude.json` says so (written by a regular `claude auth login`) or `CLAUDE_CODE_ACCOUNT_UUID` + `CLAUDE_CODE_ORGANIZATION_UUID` (+ `CLAUDE_CODE_USER_EMAIL`) are set; with all three and no `oauthAccount`, the CLI writes them in. An account it can't name gets the compiled model list and, on a host token, Sonnet as its default. `scripts/record_account.py <home> <account uuid> <org uuid> <email>` records them for a token-only account once (run it with the app's venv after the home has its own `.claude.json`, then `POST /api/admin/claude-models`); a token renewal keeps the record. Sign-out drops the details (`_forget_account_details`) so a re-sign-in as someone else starts clean. Rolling back to a build from before the split leaves every home with a private `.claude.json` holding no MCP servers, which the old code neither relinks nor makes up for: delete `$CLAUDE_WEB_PERSONAL_HOMES_DIR/*/*/.claude.json` after the rollback and the next spawn links the shared one again.
- **Schema**:
  - `user_credential(id, user_sub, label, created_at)` with `UNIQUE(user_sub, label)`
  - `user_account.active` is a free string `'shared'` or `'cred:<id>'` (legacy `'personal'` rows migrate on startup).
- **API**: `/api/account/credentials` (GET list / POST create / PATCH rename / DELETE) plus per-cred `/oauth/start`, `/oauth/code`, `/oauth/cancel`, `/apikey`, `/signout`, `/status`. All scoped to the caller's OIDC sub — rows owned by other users return **404, not 403**.
- **Env**: `CLAUDE_WEB_PERSONAL_HOMES_DIR` (default `~/.claude-homes`), `CLAUDE_WEB_SHARED_ACCOUNT_LABEL` (default `"Shared"`).

### Personalities

Each user picks a "personality" — a system-prompt voice the spawned CLI runs under. Built-in rows ship for "No persona" (default Claude voice — empty body, no append), Hagrid, Software Architect, Dobby, Kreacher, Hermione Granger, Luna Lovegood, Tonks, and Kevin (a maximum-intensity tech bro); users can create, edit, clone, and delete their own at `/personalities`. The picker dropdown in the chat header is the runtime control. Picking "No persona" makes `_resolve_personality_for_run` return `append=""`, which leaves the `system_prompt` option as a bare `{"type": "preset", "preset": "claude_code"}` (no `--append-system-prompt`).

Personality is bound **per session**, not per user. The original design keyed on `user_personality(user_sub PK, personality_id)` and used a single global mirror file under `CLAUDE_HOME`, which made "two chats with two voices simultaneously" structurally impossible — switching in tab B mutated the user-global row, rewrote the shared mirror, and cancelled tab A's CLI. The current design stores `session_personality(session_id PK, user_sub, personality_id, …)` rows on first send and on each picker change; `user_personality` is consulted **only as the default for fresh chats with no binding yet**.

- **Schema**:
  - `personality(id PK, owner_sub, name, description, system_prompt, is_builtin, created_at, updated_at)` with `UNIQUE(owner_sub, name)`. `owner_sub IS NULL` means a built-in row visible to every user; otherwise it's owned by that OIDC sub and only that user sees it.
  - `user_personality(user_sub PK, personality_id, updated_at)` is the per-user default for new chats.
  - `session_personality(session_id PK, user_sub, personality_id, created_at, updated_at)` holds the binding for an in-flight conversation. Written on SDK init (via `ActiveRun.emit`'s session_id assignment hook) and on every picker change that lands at `/api/chat`.
  - **SQLite UNIQUE gotcha**: NULL is distinct from every other NULL, so `ON CONFLICT(owner_sub, name)` doesn't detect existing built-in rows (they all have `owner_sub IS NULL`). The seeder uses an explicit `SELECT-then-UPDATE-or-INSERT` instead, keeping row ids stable across restarts so `user_personality.personality_id` and `session_personality.personality_id` pointers don't dangle when content is refreshed.

- **How persona reaches the model**:
  - **SDK `--append-system-prompt`** carries the persona body. This is the single authoritative signal. The earlier "mirror file" mechanism (an `active_personality.md` written into `$CLAUDE_HOME/projects/<cwd>/memory/` with a matching MEMORY.md index entry) was removed when the per-session binding landed — the mirror was a global shared file fighting the per-session design and was no longer needed once the original competing `feedback_persona.md` was gone from the index.
  - **History-reset directive** (`PERSONA_HISTORY_RESET_DIRECTIVE` in `app.py`) is prepended to the persona body in the append. It tells the model to disregard voice established by earlier turns of the resumed conversation and to skip Claude's default conversational fillers ("Great question", "I'd be happy to..."). Best-effort against a long resumed JSONL; the UI defaults to forking a fresh chat on personality switch to avoid relying on it entirely.

- **Built-in bodies are constants**: `_BUILTIN_HAGRID_PROMPT`, `_BUILTIN_ARCHITECT_PROMPT`, `_BUILTIN_DOBBY_PROMPT`, `_BUILTIN_KREACHER_PROMPT`, `_BUILTIN_HERMIONE_PROMPT`, `_BUILTIN_LUNA_PROMPT`, `_BUILTIN_TONKS_PROMPT`, and `_BUILTIN_KEVIN_PROMPT` in `app.py` are the source of truth. Every startup overwrites the matching `(owner_sub IS NULL, name)` row's body from the constant, so a repo edit to a built-in lands on next restart with no hand-migration. User-owned rows (`owner_sub IS NOT NULL`) are untouched — clone-then-edit if you want changes to survive. The "No persona" row's "body" is the empty string.
- **Kevin carries its own lint**: `tests/test_builtin_personalities.py` asserts the Kevin body is pure ASCII (no emoji, no em dashes, the register otherwise emits rocket emoji into a screen reader) and stays under `_PERSONALITY_PROMPT_MAX` so clone-then-edit keeps working. The prompt's quiet "real talk" register has a deliberately narrow trigger list (secrets, destructive ops, data loss, live outages); debugging and diffs are explicitly excluded so the voice doesn't collapse to neutral Claude the moment code appears.

- **API**: `/api/personalities` (GET list / POST create), `/api/personalities/{id}` (PATCH / DELETE), `/api/personalities/active` (POST with `personality_id` form field — sets the user-global default for *new chats only*, does not affect existing session bindings). All scoped to the caller's OIDC sub. Built-ins are read-only (clone-then-edit is the pattern).

### Personality switching and the input gate

The CLI subprocess bakes its `--append-system-prompt` in at spawn — a picker change after the spawn doesn't reach the live model unless the run is torn down. Two paths feed input into a long-lived conversation, and the picker change can arrive on either side of the next message:

| Endpoint | When | What happens on a personality mismatch |
| --- | --- | --- |
| `POST /api/chat` | Turn-start (new run, or sending a message when no run is live) | `_resolve_personality_for_run(user, session_id, override_personality_id)` reads the session's bound personality (or the client's explicit `personality_id` form field). If the existing run was spawned under a different pid, `_supersede_run(existing, "personality_changed")` flips the run's input gate off, cancels the driver, and falls through to the fresh-spawn path with `--resume <session_id>`. |
| `POST /api/chat/send/{run_id}` | Mid-turn input injection (UI sends a follow-up while a turn is generating, or just queues into the live run while the SSE is open) | Re-resolves the same way; on mismatch returns HTTP 409 with `{"error": "personality_changed"}`. The browser's `sendInExistingRun` catches the 409, aborts the SSE, clears `currentRunId`, and falls back to `/api/chat`. Same flow for `account_changed`. |

The reason both paths exist: `_supersede_run` is the synchronous half. `task.cancel()` is asynchronous — until the driver hits an await point and unwinds, `run.done` stays False and `ACTIVE_RUNS_BY_SESSION` still routes to the dying CLI. Flipping `run.accepting_input = False` and `run.superseded_reason = "personality_changed"` *before* calling `task.cancel()` gives `_inject_user_input` and the 409 path a deterministic signal to refuse new input the instant the supersede returns. Without this, a follow-up message pipelined into the still-open SSE between picker POST and cancel-task wakeup would land in the old persona's stdin.

**Browser side**, the chat-page picker drives session binding via the `personality_id` form field on every `/api/chat` and `/api/chat/send/{run_id}` POST. Switching the picker mid-conversation defaults to forking a fresh chat (the current transcript stays in the sidebar; the next message creates a new session in the new voice). The "Apply to current chat" checkbox next to the picker opts into the legacy best-effort behaviour — keeps the session_id and lets the server respawn the CLI under the new persona on the next message, accepting that earlier turns of the JSONL may leak the old voice through `--resume`. Checkbox state persists in `localStorage` under key `personality-apply-current`.

Logged as `personality-toggle respawn …` (on `/api/chat`) and `account-toggle respawn …` — note that the `claude-web` logger has no handler attached by default, so these lines don't show up in `journalctl` without explicit `logging.basicConfig`.

### Mid-turn steering and queued messages

While a turn is active, **Send now** (also Enter) posts immediately to
`/api/chat/send/{run_id}` with `steer=true`. **Queue for later** keeps the message
in the browser queue until a result arrives. Stop remains a separate interrupt.
Do not route Send now through the browser's turn-end queue.

Claude's driver consumes explicit steering from `steering_input_queue` while the
SDK message pump continues, using the same `client_write_lock` as ordinary
input. Ordinary `user_input_queue` messages still wait for `between_turns`.
The separate queue lets a correction bypass a previously queued next task.
Both queues count toward the input cap, drain/restart checks, and lost-input
reporting. Live steering was checked against SDK + CLI 2.1.311 during a tool
call without interrupting it; older comments about all mid-turn input being
silently dropped do not describe this path.

Codex uses its native `turn/steer` with `expectedTurnId`, or `turn/start` between
turns. The driver processes a simultaneously received completion before
choosing the input method, and preserves popped input for lost-input reporting
if the app-server exits at the same time. Tests exercise both providers' driver
paths and both composer buttons in a real browser.

### Advisor switch

The CLI takes its advisor from `--advisor`, or failing that from `advisorModel`
in its merged settings. Every account home links the one shared
`~/.claude/settings.json`, and the CLI's own `/advisor` command writes its pick
there, so a chat started without `--advisor` used whatever any terminal or chat
last chose (on 2026-12-02 that was `fable`, so the advisor ran with the
checkbox off on every account entitled to Fable). The rules now:

- An advisor-off Claude chat spawns with `--settings '{"advisorModel":""}'`
  (`ADVISOR_OFF_SETTINGS`). The flag-settings layer outranks the user file and
  `""` means no advisor; checked on CLI 2.1.334 at spawn and on resume after a
  mid-chat change. An advisor-on chat passes `--advisor fable`, which wins over
  that layer. Roundtable panellists spawn with the same off settings.
- `POST /api/chat/advisor` changes a live chat with the CLI's
  `apply_flag_settings` control request (`_apply_cli_flag_settings`, under
  `client_write_lock`; the SDK has no public verb for it, so it goes through
  `client._query._send_control_request`). It works on an idle CLI and touches
  no file. Never fall back to sending `/advisor`: it rewrites the shared
  default for every account and every user.
- Turning it on is refused with a 409 when the chat's account has a recorded
  Fable refusal (`_denied_families`). An account never seen refusing Fable
  accepts the switch, and the CLI then runs without the advisor and says
  nothing.
- When the CLI refuses the advisor at spawn (usage credits not set up),
  `_sdk_client` respawns without `--advisor` and with the off settings, so the
  retry can't pick up the shared default. The page unticks that chat's
  checkbox but leaves the saved preference alone, so the next new chat starts
  with the advisor on again. Loading a chat shows its state without saving it
  as the preference either.
- An account switch starts the box from the saved preference again, as a new
  chat does (the account picker's handler calls `syncAdvisorControl`). The
  user's own toggles write the preference, so the box only differs from it
  after a refusal or on a chat that came with its own state; an advisor a
  Fable-less account dropped comes back on an account with Fable. A change is
  spoken with the switch announcement ("Advisor on." / "Advisor off.").
- The box is what the next message gets. After a switch that message usually
  respawns the chat on the new account (`/api/chat/send` 409s
  `account_changed`) and the spawn reads the box. For the chat that stays on
  its CLI after all (switched back before sending, or the ranker kept it
  there), every Claude follow-up carries `advisor` and
  `_match_advisor_to_checkbox` gives the CLI that state before the message
  goes in; an account with a recorded Fable refusal turns the box off with a
  notice instead, and a send never fails over it.
- A toggle between a switch and the next message would reach the old
  account's CLI, which may refuse what the new account allows. The page sends
  the picker's `account_slot`; when the next message will respawn the chat
  (`_next_message_respawns`, the question `/api/chat/send` asks),
  `/api/chat/advisor` leaves the old CLI alone and answers `deferred`.

Tests: `tests/test_advisor.py`; the page side in `tests/test_local_ui.py`.

### Turns the CLI starts by itself

When a background job finishes, or a ScheduleWakeup fires, the CLI wakes the
model itself, the same as in a terminal. An idle CLI starts its own turn
(`system/init`, the model's output, `result`; its transcript row carries
`origin.kind: "task-notification"`). A busy one folds the notice into the
running turn as a `queued_command` attachment.

Until 2026-12-02 claude-web also sent its own copy of each notification as a
synthesized turn (`_compose_auto_fire_message`, capped by
`CLAUDE_WEB_MAX_AUTO_FIRES`). Checked against 609 cases in the session files:
the CLI had already delivered 590 of them, and the rest were tasks the model
stopped itself, a subagent's tasks, or ones delivered in an earlier session
file. So every copy was a duplicate, and the cap only ever stopped the
duplicates: "auto-followups paused" was shown while the CLI carried on. Both
are gone.

What's left is reporting. While `between_turns` is true, the driver treats a
message that opens a turn (`_opens_unprompted_turn`: an `init`, or the main
model's own stream or assistant output) as the CLI starting one by itself and
emits one `unprompted_turn` event per turn (`_announce_unprompted_turn`,
re-armed by the turn's `ResultMessage`), carrying the summaries of the
background jobs buffered in `pending_notifications`. The page shows a "Claude
carried on by itself" notice and the busy state until the `result`. On an idle
CLI, set_model, set_permission_mode, apply_flag_settings and interrupt produce
no `init`, so they can't set it off. A reopened chat shows the CLI's wake-up
rows as the same notice (`_cli_wake_notice`) instead of as a typed message.
`AUTO_FIRE_MARKER` stays only so old transcripts keep hiding the retired
synthesized turns.

There is no pause: short of interrupting, claude-web can't stop the CLI
carrying on. These turns don't pass the overage-consent gate that typed
messages go through.

Tests: `tests/test_turn_state.py`, `tests/test_wakeup_queue.py`.

### Identity passed to the spawned CLI

Every CLI subprocess started by claude-web receives three identity env vars from `_identity_env_for(user)` (called by `_resolve_account_for_run`), so `SessionStart` hooks and `CLAUDE.md` personalities can address the signed-in user by name without claude-web touching the model context itself:

| Variable | OIDC claim | `AUTH_MODE=none` value |
| --- | --- | --- |
| `CLAUDE_WEB_USER_SUB` | `sub` | `""` |
| `CLAUDE_WEB_USER_EMAIL` | `email` | `""` |
| `CLAUDE_WEB_USER_NAME` | `name` or `preferred_username` | `""` |

Schema is stable — keys are always set; only values go empty in the anonymous path. Hooks can rely on `os.environ["CLAUDE_WEB_USER_EMAIL"]` existing. The SDK's transport merges `ClaudeAgentOptions.env` over inherited process env (see `claude_agent_sdk/_internal/transport/subprocess_cli.py`), so adding these keys to the shared-slot env dict (which used to be empty) doesn't disturb `PATH`/`HOME`/etc.

Tests in `tests/test_app_helpers.py` (`test_identity_env_for_*`, `test_resolve_account_for_run_shared_carries_identity`) lock down the schema and the shared-slot guarantee that `CLAUDE_CONFIG_DIR` is **not** set (so the spawned CLI uses the shared `CLAUDE_HOME`, not a personal one).

### Setup gate

`CLAUDE_WEB_ENABLE_SETUP=true|false|auto` (default `auto`). The `/setup` page (subprocess-driven `claude auth login` flow, or pasted API key) auto-locks once shared credentials exist. To re-auth shared: flip the env var to `true` and restart, or shell in and run `claude auth login`. **Per-user creds bypass this gate** — every user can always manage their own credentials at `/account`.

### API keys made for every workspace

Anthropic's identity-linked keys (personal and service account keys, `sk-ant-usr-...` for a personal one) are made either for one workspace or for every workspace their owner can use. The second kind must send `anthropic-workspace-id` on every request, or the API answers 400 "This API key is not scoped to a workspace..." before doing anything. The CLI sends extra headers only through `ANTHROPIC_CUSTOM_HEADERS` (newline-separated `Name: Value`); its own `ANTHROPIC_WORKSPACE_ID` is read only for Workload Identity Federation.

`setup_flow.detect_workspace` runs before any key is written: `GET /v1/models?limit=1` without the header; only the 400 naming `anthropic-workspace-id` goes further, to `GET /v1/organizations/workspaces?include_default=true` (the Admin API answers such a key without the header). Exactly one active workspace on a complete page (`has_more` false) is confirmed with a second `/v1/models` call carrying the header, then kept as `<home>/.anthropic_workspace_id` (0600, a bare `wrkspc_` id; anything else is ignored on read). Several workspaces, a refused lookup, or Anthropic unreachable (connection error, timeout, 429, 5xx) refuse the save. `_credential_cli_env` rebuilds `ANTHROPIC_CUSTOM_HEADERS` for every personal slot from this process's value minus any workspace line, plus the slot's own when it holds an API key and a workspace, and leaves it out when there is nothing to set; so a workspace never reaches another account. The shared slot refuses such keys: its key lives in the process env, where every other slot's CLI would inherit the header. `CLAUDE_WEB_KEY_WORKSPACE_CHECK=false` skips the check (tests run with it off).

### `setup_flow.py` flows dict

`_flows: dict[str, OAuthFlowState]` is keyed by `'shared'` or `'cred:<sub>:<id>'`, so an admin re-authing the shared CLI and a user setting up their personal slot can't trample each other. The CLI subprocess is spawned with `CLAUDE_CONFIG_DIR=home` and **`ANTHROPIC_API_KEY` stripped from the child env** so a shared-slot API key doesn't short-circuit a per-credential OAuth login.

Variant `token` runs `claude setup-token` instead of `auth login`
(`setup_flow._drive_token`). That command draws a TUI and prints nothing on pipes, so
it gets a pty with a 220-column window; the token it prints is saved to
`<home>/.claude_oauth_token` (0600) and reaches the CLI as `CLAUDE_CODE_OAUTH_TOKEN`:
process-wide for the shared slot (`load_oauth_token_into_env`, like the API key),
per run for personal slots (`_resolve_account_for_run`, which blanks it for slots
without one so the shared token can't mask their `.credentials.json`). Login and
setup-token subprocesses strip it. `whoami` reports `oauth_token` with `minted_at`;
the token has no readable expiry and lacks `user:profile`, so usage reads still go
through `.credentials.json` where one exists. Runs on the token never refresh that
file's eight-hour bearer, so the usage endpoints do (`_usage_bearer` →
`_refresh_sign_in_bearer`): for a token slot with a lapsed bearer and a refresh
token not yet past `refreshTokenExpiresAt`, they run `claude_models.fetch_rows`
(the SDK initialize handshake, no prompt, `--no-session-persistence`) with
`CLAUDE_CONFIG_DIR` set to the slot and `CLAUDE_CODE_OAUTH_TOKEN` blanked; the CLI
refreshes and rotates the token itself during startup (verified 2026-10-06). One
attempt per home at a time (asyncio lock), and a failed attempt is not repeated
for ten minutes. Plain sign-in slots are still never refreshed by the app.

The server-browser sign-in (`auto_signin.run_signin`) stores its task on the same
state (`auto_task`): retry, cancel, sign-out and a pasted long code stop it along
with its mailbox subprocess. The browser asks claude.ai to send the email and parks
on the login page; the link lands in `OAuthFlowState.magic_link` for the owner's
page and is never opened server-side (the magic-link page served an Arkose puzzle
to the automated browser on 2026-10-05). Opened in another browser, the link shows
a short verification code; `/oauth/verification_code` hands it to the parked browser
(`awaiting_verification` + `verification_event`), which types it, presses Authorize
on the consent page, and reads `code#state` off the callback URL for
`submit_code`. A refused code re-arms the wait with `error` set, up to three tries.
Failures leave an `awaiting_code` CLI alive and expose the manual link/code form.
Email submission can lead to Cloudflare's `challenge_redirect` instead of sending
mail; confirm the email-sent page before polling. Do not log raw browser
exceptions, which can include OAuth secrets, and never log the link.
`CLAUDE_WEB_SIGNIN_DEBUG_DIR` keeps per-stage page text and screenshots for the
pages only reachable with a person present. `setup_flow.is_configured(home)`
checks for nonempty access/refresh tokens, including expired but refreshable
credentials; file existence alone also matches revoked, metadata-only credential files.

### Usage log split

`usage.jsonl` rows carry `account_slot` (`'shared'` or `'personal'`) and `owner_sub`. `/api/usage` reports shared spend aggregated across all users (one bill) and personal spend filtered to just the requesting user. Pre-tagging rows are treated as shared.

The Claude Usage dialog also reads live plan data from Anthropic's OAuth API. Team and Enterprise seats get a **Request more usage** action (also reachable through the client-side `/usage-credits` shortcut). `POST /api/usage/request` keeps the selected slot's OAuth token server-side, checks Anthropic's `limit_increase` eligibility plus existing `pending`/`dismissed` admin requests, then creates one organization admin request. Organization-wide credit exhaustion/caps and unlimited allocations are not requestable, matching Claude Code's own `/usage-credits` behavior.

### Multi-user / ownership filter

`CLAUDE_WEB_PER_USER_SESSIONS=true` scopes session listing/loading/deleting/exporting to whoever first chatted in them. **This is an ownership filter, not a security boundary** — that's called out explicitly in the README.

- `AUTH_MODE=none` + `PER_USER_SESSIONS=true` is refused at startup (footgun).
- `CLAUDE_WEB_ADMIN_EMAILS` gates shared-slot `/setup` mutations in this mode.

### Single-worker enforcement

Module-global state (`ACTIVE_RUNS`, `PENDING`, `_SESSION_LOCKS`) isn't shared across uvicorn workers. **Startup refuses to boot if `WEB_CONCURRENCY>1`** unless `CLAUDE_WEB_ALLOW_MULTI_WORKER=true`.

### State persistence

SQLite at `$CLAUDE_WEB_STATE_DIR/state.db` (WAL mode) holds run metadata + events + permission requests + `user_account` + `user_credential` tables. A service restart doesn't lose an in-flight conversation, only mid-tool-call state. Session jsonl files on disk remain the source of truth for transcripts.

### CSRF + security headers

- `CSRFMiddleware` rejects mutating requests without a matching `Origin`/`Referer` (computed from `OIDC_REDIRECT_URI`). `CLAUDE_WEB_CSRF_STRICT=false` only for CLI testing.
- `SecurityHeadersMiddleware` sends CSP `default-src 'self'; script-src 'self'; … ; frame-ancestors 'none'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`. Don't strip these at the proxy.
- When deployed behind a reverse proxy doing TLS termination, **uvicorn must be launched with `--proxy-headers --forwarded-allow-ips=*`** so `X-Forwarded-Proto: https` is honored. Without it, `request.base_url` resolves to `http://` and the CSRF middleware rejects every POST.

### GC / retention env vars

| var | default | purpose |
| --- | --- | --- |
| `CLAUDE_WEB_PERSIST_RETENTION` | 86400 | how long completed run state lives in `state.db` |
| `CLAUDE_WEB_UPLOAD_RETENTION` | 604800 | uploaded-file retention under `$STATE_DIR/uploads/<run_id>/` |
| `CLAUDE_WEB_PERMISSION_TIMEOUT` | 900 | seconds before an unanswered permission prompt auto-denies |
| `CLAUDE_WEB_MAX_SUBSCRIBER_QUEUE` | 1000 | SSE per-subscriber queue size before backpressure kicks in |
| `CLAUDE_WEB_MAX_MESSAGE_BYTES` | 1048576 | max bytes for a single `/api/chat` or `/api/chat/send` text body (HTTP 413 above this) |
| `CLAUDE_WEB_LOG_LEVEL` | `INFO` | log level for the `claude-web` application logger |
| `CLAUDE_WEB_ROUNDTABLE_RATE_CAPACITY` | 60 | per-user roundtable bucket capacity (1 token = 1 panellist or synth call) |
| `CLAUDE_WEB_ROUNDTABLE_RATE_REFILL_PER_SEC` | 1.0 | roundtable token refill rate per user |
| `CLAUDE_ROUNDTABLE_REVIEW_MAX_FINDINGS` | 8 | maximum severity-sorted findings sent through grounded review verification |
| `CLAUDE_ROUNDTABLE_MODEL_<KEY>` | (unset) | pin one participant to an exact model id, e.g. `CLAUDE_ROUNDTABLE_MODEL_GPT_5=gpt-6.1-sol`; otherwise each runs its provider's newest model |
| `CLAUDE_ROUNDTABLE_LATEST_TTL_SEC` | 21600 | how long the OpenAI / Anthropic model listings behind "newest model" are cached |
| `CLAUDE_ROUNDTABLE_CLAUDE_MAX_TURNS` | 40 | agent-loop turns a Claude panellist gets on a repo-bound thread (was 8, which cut most reviews off mid-read) |
| `CLAUDE_ROUNDTABLE_TOOLS_TIMEOUT_SEC` | wall cap − 30 | whole-turn timeout for a repo-bound Claude turn; on timeout or the turn cap the panellist's last message is kept, marked, and never retried |
| `CLAUDE_ROUNDTABLE_TOOL_BUDGET_HINT` | 15 | tool-call budget the coding brief asks panellists to keep to |
| `OIDC_ALLOWLIST_MODE` | `all` | `all` (default; user must be in every configured email/group list) or `any` (one match is enough) |

### State / cost files (under `$CLAUDE_WEB_STATE_DIR`, default `~/.claude-web/`)

- `usage.jsonl` — cost log with `account_slot` + `owner_sub` per row
- `state.db` (+ `-wal`, `-shm`) — SQLite, WAL mode
- `uploads/<run_id>/` — file uploads
- `rate_limit.json`
- `anthropic_api_key` (mode 0600 for shared-slot API-key sign-in)

Per-user creds: `$CLAUDE_WEB_PERSONAL_HOMES_DIR/<safe_sub>/<id>/`.

### Roundtable

Roundtable is a multi-AI coding panel where Gemini Pro + GPT-5 answer independently and Claude Opus synthesises a single consolidated reply. It has three surfaces over the same `roundtable/core.py` library and SQLite store:

- **MCP**: `roundtable/mcp_server.py` exposes 25 operations. `roundtable_coding_task` is the primary coding entry point for the chat AI; it composes create → repo bind → task-specific panel → optional review verification → synthesis in one call. The lower-level tools remain available for manually driven debates. MCP tool availability does not force model use — the user should explicitly say "use the roundtable" when consultation is mandatory.
- **Assistant view** (`mode-assistant`, default): task picker (`general`, `debug`, `review`, `plan`, `implement`, `test`, `explain`) + input + file picker. Every task assigns independent panel lenses and a task-specific synthesis contract. A selected project is persistently bound into roundtable core as read-only context in addition to claude-web's ownership mapping.
- **Review workflow**: auto-captures `git diff` against the selected base, asks the panel for schema-valid findings, severity-sorts/de-duplicates/caps them, runs `roundtable_converge` against real cited `file:line` source, posts the confirmed/refuted/unresolved ledger, then synthesises. A clean/non-git tree falls back to permission-gated repo inspection and labels findings unverified instead of using a stale diff artifact.
- **Advanced view** (`mode-advanced`): underlying thread browser + manual-driving panels (post / ask / ask_parallel / attach / close). Same body, different `mode-*` class.

The canonical roundtable package is vendored under `roundtable/` in this repository. The app still guards its import and renders a disabled panel if its provider dependencies are unavailable, but there is no second `roundtable-mcp` checkout to keep in sync.

- **Shared store**: `~/.claude-roundtable/state.db` (SQLite, WAL). Same store the standalone `roundtable-mcp` stdio server uses — threads created via Claude Code MCP tools are visible in the web UI and vice versa. No sync layer.

- **Project binding**: `roundtable_thread_project(thread_id PK, project_key, created_by, created_at)` maps each thread to a `project_key` from `CLAUDE_WEB_PROJECT_DIRS`. Threads created outside claude-web (MCP) have no row. The advanced view's thread browser has its own "Show threads" filter (all, not tied to a project, one project), separate from the assistant's project context, which only decides what the panel reads; `GET /api/roundtable/threads` filters before it applies `limit`. `/roundtable?thread=N` opens a thread directly. Panel review threads (below) are bound to the chat's project and owner.

- **Ownership / authorization**: `_require_roundtable_thread_access(thread_id, user, *, for_apply=False)` gates every per-thread route (read, post, ask, ask_parallel, attach, close, apply). Policy: a bound thread with a non-NULL `created_by` is private to that OIDC sub and any operator in `CLAUDE_WEB_ADMIN_EMAILS`; bound threads with NULL `created_by` (legacy rows) and unbound threads (MCP / CLI created) stay readable+postable by any authenticated user to preserve interop. **Apply is stricter**: it refuses unbound threads outright and demands a non-NULL `created_by` matching the caller — without that gate, any signed-in user could rewrite files in another user's bound project and ride the next build/test for RCE. Cross-user access returns 404 (not 403) so thread ids aren't enumerable.

- **Rate limiting**: per-OIDC-sub token bucket via `_roundtable_rate_limit_check(user, weight=…)`. `ask` consumes 1, `ask_parallel` consumes one per participant, the assistant route consumes `len(panel) + 1`, and review verification consumes one additional token per checked finding. Bucket sizing is `CLAUDE_WEB_ROUNDTABLE_RATE_CAPACITY` / `CLAUDE_WEB_ROUNDTABLE_RATE_REFILL_PER_SEC`. If the second-stage review charge is unavailable, synthesis continues with verification explicitly marked skipped.

- **Streaming SSE** on `POST /api/roundtable/assistant`. Event order per turn: `created` → `grounded` → `attached` (per file) → `prompt_posted` → `panel_start` → `panel_done` → optional `verify_start` / `verify_done` → `synth_start` → optional `synth_delta` → `done`. The detached producer survives tab close; reload rejoins by stream id and replays buffered events. Aria-live announcements track milestones without speaking token deltas.

- **Markdown rendering on synth turns**: `marked.min.js` + `purify.min.js` are loaded on the roundtable page. AI output goes through `marked.parse()` → `DOMPurify.sanitize()` before insertion. Falls back to plain `<pre>` if either lib is missing.

- **Click-to-apply diff**: synth system prompt asks for unified diffs in ` ```diff <filename>` fences when fixes are warranted (only when a code artifact is attached AND the panel reached agreement). Server-side regex `_DIFF_FENCE_RE` parses fences out; `_extract_patches()` returns `[{target, diff}]`. Each detected patch gets an "Apply" button in the UI; click POSTs to `/api/roundtable/assistant/apply` with `{thread_id, target, diff}`.
  - **Safety rails**: target must resolve inside the thread's bound project (unbound threads are refused outright by the ownership gate, see "Ownership / authorization" above). Path traversal returns HTTP 400. `patch --dry-run` validates the hunks before any write; failure returns 422 with stderr tail. Original is saved alongside as `<target>.rt-orig` before apply. Tries `-p0` first, falls back to `-p1` for `a/foo b/foo`-style headers. Requires GNU `patch` on `PATH`.

- **Routes**: `/roundtable` (HTML); `GET /api/roundtable/threads` (list, filterable by `open_only` / `limit` / `project`, including `project=__unbound__`); `GET /api/roundtable/threads/{id}` (structured detail with `project_key`); `POST /api/roundtable/threads` (create, optional `project_key`); `POST /api/roundtable/threads/{id}/{post,ask,ask_parallel,artifact,close}` (manual driving); `POST /api/roundtable/assistant` (streaming); `POST /api/roundtable/assistant/apply`; `GET /api/roundtable/participants`. All gated by `auth.require_user`.

- **Env config**: `GEMINI_API_KEY`, `OPENAI_API_KEY` for the paid panel; `CLAUDE_ROUNDTABLE_ANTHROPIC_TRANSPORT=cli` to bill Claude participants through the subscription CLI (no `ANTHROPIC_API_KEY` needed); optional `CLAUDE_WEB_ROUNDTABLE_ASSISTANT_MAX_BYTES` (default 2 MiB per upload).
- **Optional DeepSeek seats**: `deepseek-flash` and `deepseek-pro` use a separate Responses client, authenticated by `DEEPSEEK_API_KEY`, the app's shared `CLAUDE_WEB_DEEPSEEK_API_KEY`, or `DEEPSEEK_API_KEY_FILE` (in that order). Personal chat keys are never borrowed for shared reviews. Standalone MCP registrations should reference a mode-600 key file because chat children scrub the app's shared-key env variable. Tools use the same read-only gate as Gemini/OpenAI, `medium` effort maps to `high`, and only Pro supports web search. Model pins use the normal `CLAUDE_ROUNDTABLE_MODEL_DEEPSEEK_PRO` / `_FLASH` overrides. Default panels are unchanged. No `max_output_tokens` is sent unless `CLAUDE_ROUNDTABLE_DEEPSEEK_MAX_OUTPUT_TOKENS` is set: reasoning counts against it, and a 16384 cap left a high-effort review of a 76K-character transcript with no visible text (the seat then failed as "not valid JSON"). An incomplete Responses reply with no text now raises `stopped early (<reason>)` instead.
- **Review failures must stay visible**: refusing a repository rebind aborts the coding workflow, never reviews the previously bound repo. An all-error structured panel is failed, not a completed review with no findings. Convergence only accepts standalone verdict lines or a bare verdict; prose such as "not confirmed" is unresolved.
- **Which sign-in a Claude participant uses** (`roundtable.core._subscription_token`): a token in the environment, else the `.claude_oauth_token` in `$CLAUDE_CONFIG_DIR` (default `~/.claude`). Claude Code doesn't hand `CLAUDE_CODE_OAUTH_TOKEN` to the MCP servers a chat starts, but it does pass `CLAUDE_CONFIG_DIR`. That's the chat's account's home, where claude-web keeps the token. Before this, every Claude seat in an AI-started roundtable died with "OAuth session expired" on the home's stale saved sign-in. With a token, the CLI transport runs plain `claude` rather than `claude-ha`, whose failover only switches config dirs: it can't change accounts, and it runs a token against another home's settings. Chats on an API-key account have no token in their home, so their Claude seats still can't sign in.

- **Participants run each provider's newest model** (roundtable/core.py `PARTICIPANTS`): Claude via the CLI's `opus`/`sonnet`/`fable` aliases, GPT via the newest bare `gpt-<version>-<tier>` id the key lists (`_openai_latest`, tiers sol/luna/terra/astra), Gemini via Google's `-latest` aliases. Keys are stable handles (`gpt-5` now runs the newest Sol); labels name the role, never a version, and keep `former_labels` so threads still tag a renamed participant's old turns as its own.
- **Cost picture**: normal task = 1 GPT Sol call + 1 Gemini Pro call (paid) + a Claude Sonnet panellist and a Claude Opus synthesis (subscription in CLI transport mode). Verified review adds up to `CLAUDE_ROUNDTABLE_REVIEW_MAX_FINDINGS` verifier calls; the default verifier is the selected Claude synthesiser with `transport=auto`.

### Panel review (`panel.py`)

A per-chat switch that makes the chat's Claude get the roundtable's coding panel to approve its plan before it changes files in a git repository, and its actual changes before it commits. With it off, Claude can ask for the panel on its own judgment, and the user says yes or no on a card. The non-obvious parts, each verified against CLI 2.1.296:

- **Gates are SDK hooks, not `can_use_tool`.** PreToolUse hooks fire in every permission mode, bypassPermissions included; `can_use_tool` doesn't run there. `_panel_hooks_for_run` is registered on every Claude run so the switch works mid-chat with no respawn; each callback returns `{}` at once while the chat's panel is off and must never raise (it sits in front of every edit and shell command), so failures log and allow. The edit gate (Edit/Write/MultiEdit/NotebookEdit) denies inside a git work tree until a plan is approved; Claude's own files (`CLAUDE_HOME`, personal homes, the state dir) are exempt. The commit gate finds `git commit` in a Bash command (`panel.check_command`: heredocs stripped; `cd`, `git -C`, `--work-tree`, `--git-dir`, `GIT_DIR`/`GIT_WORK_TREE`, `if`/`for` bodies, `bash -c` in any flag cluster or by path, `eval` and wrappers followed; unparseable means refuse and ask for `git -C`) and allows it only when (a) the call does nothing else that could change files (only harmless git subcommands and read-only tools like `tail` may share it; output redirection to a file counts), since the check runs before the command does, (b) nothing staged differs from what's on disk (`panel.staged_differs`: the panel reviews files on disk, `git commit` commits the index), and (c) every changed path's digest (content, exec bit, a submodule's HEAD) matches what the panel approved (`panel.working_state`), so one approval covers a split commit and any later edit needs another round. A git error fails CLOSED here (the edit gate and the panel-off path fail open). Scripts, git aliases and `xargs git commit` aren't followed: the gate keeps a cooperating agent to the review, it isn't a sandbox. These rules came from putting the first version of this diff to the panel itself (thread 346). A PostToolUse hook ends the cycle (the next change needs a new plan) when HEAD actually moved; not "when the tree is clean", because test runs leave untracked noise that never gets committed.
- **Shell edits slip past the edit gate**, so every message the user sends in a panel chat carries `panel.user_prefix()` in front (`_panel_prefix`; the transcript shows the user's text without it, via `display_text` on `_inject_user_input` and `panel.strip_user_prefix` on reopen). The user's own message is the one channel Claude reliably follows.
- **Rounds end Claude's turn.** The in-process `review` tool (`mcp__panel__review`, per-run server like the advisor's) starts `_panel_round_task` and returns at once telling Claude to end its turn; the answer is delivered as the next message with `_inject_user_input(..., announce=False)`. Keeping the review asynchronous lets the user join in without tying up the review tool call. Panel results use ordinary between-turn delivery; explicit user steering uses the separate mid-turn path described above. The driver's idle close skips a session in `_PANEL_ROUNDS`, so a long round can't strand its answer; with no live run (or a full input queue) the answer is parked in the record and rides in front of the user's next message on any path, split back out on reopen by `panel.PARKED_SEPARATOR`. Slash commands skip the prefix (it has to come first).
- **Delivery and events go by session, not the closed-over run**, since an account or personality switch replaces the run mid-round.
- **Deadlock**: after `MAX_ROUNDS` on one stage, `_panel_ask_user` raises a `question_request` card (go ahead anyway / keep discussing / stop; `asker: "The review panel"` names it in the card and the popup) through the same PENDING-future path as AskUserQuestion. "Go ahead anyway" approves what the panel was last shown (`PanelState.last_reviewed`), never what's on disk by then. A panel nobody answers for, or a round that crashes, steps aside only when no earlier objection remains open (counts as approved, for the snapshot it was sent if any) and says so to both Claude and the user. An unavailable reviewer cannot withdraw an existing objection. A thread closed on the Roundtable page is replaced, not crashed into.
- **Switch off: Claude asks first.** With the chat's panel off, the `review` tool doesn't refuse: `_panel_ask_first` puts `panel.ask_card` up (Claude's own words: send it / send it and keep panel review on, plans only / skip it) and waits inside the tool call. That's safe on CLI 2.1.310: sdk-type MCP servers get no idle timeout and a 1e8 ms tool timeout. Stop resolves only cards already in PENDING, so a turn with `run.interrupting` set gets no card. `_PANEL_ASKS` holds one open card per session, so a parallel call is told to wait. State is re-read after the wait. A yes adds the stage to `PanelState.granted`, so later rounds of that stage run without asking. The grant ends when the stage's review ends (approved, stepped aside, "unresolved", or a decision card answered after the box went off), when the user sends a message of their own (`_panel_prefix`; panel answers never pass through it, slash commands don't count), or when the switch flips. Those rounds are advisory: the gates and the per-message instruction key on `enabled` and stay out, `submitted_text`/`result_message(advisory=True)` never say "until they approve", and objections after the last round end as outcome `unresolved` with no deadlock card, because nothing is held for it to release. A concluded advisory changes review calls `end_cycle()`. "Keep panel review on" isn't offered at the changes stage: turned on there, the edit gate (no plan approved) would block Claude fixing the panel's own points. Every Claude chat's system prompt gets `panel.SYSTEM_HINT` where the panel exists, since the deferred tool's description is unseen until ToolSearch loads it.
- **Saves never straddle an await**: every path that changes `session_panel` reads it, changes it and saves it with no await in between (git reads happen first), so the switch can't be undone by a slow round or hook. Drain restarts wait for rounds (`_busy_runs` lists `panel-review:<sid>`).
- **State**: `session_panel(session_id PK, user_sub, state_json, updated_at)` holds `panel.PanelState` as JSON. `POST /api/chat/panel` flips it; `/api/chat` takes `panel=1|0`. A new chat's checkbox rides `run.panel_requested` until the init event writes the row.
- **Roundtable side**: one thread per chat, bound to the chat's project and owner; repo bound read-only each round; the working diff attached for a changes round; the user's recent messages posted as their turns. `roundtable_ask_parallel(on_result=…)` streams each reply into the chat as it lands. Claude panellists' SDK turns run with `--no-session-persistence` so they don't leave sessions in the repo's project history (and the sidebar).
- **Evidence and independence**: `review_contract.py` defines the JSON report for panel reviews; the chat renders readable prose, not JSON. Approvals need an inspected scenario and a source quote. New-code plan checks may cite the user requirement and proposed step together; implementation checks require repository evidence. All repository Read responses include line numbers. Citations are checked against current accessible lines using the same read-only repository permission gate. If the cited line is wrong, an exact quotation of at least 12 characters found once within 40 lines in the same file corrects the citation; the rendered report records that correction. Short, ambiguous, missing, inaccessible, and out-of-range quotations cannot be relocated. Proposal and requirement line numbers stay exact. The reader caches one permission-gated window per search and never parses error messages as source. A matching quote validates a citation, not the model's reasoning. Invalid replies are labelled review not verified, retain the model's declared verdict in their explanation, and cannot approve. `roundtable_ask_parallel(independent=True)` hides peers' previous replies and bypasses compacted summaries that might contain those verdicts; normal roundtable discussion is unchanged. Per-call house rules refresh the contract even on existing threads.
- **Persistent objections**: `PanelState.review_ledger` is scoped by repository, stage, and reviewer. Stable finding ids stay open until that reviewer explicitly fixes or refutes them with evidence; omission, an approval label, a provider failure, or a confident author rebuttal cannot clear them. Plan fixes may cite revised steps; implementation fixes require repository evidence beyond the original cited code. Refutations require source or user requirements. `review_requirements` keeps the user's current-cycle requirements citable on later rounds with no new user message. State is saved before waiting on a decision card. Explicit user override marks findings overridden; `end_cycle()` clears findings and requirements after the task's changes are committed.
- **Report corrections**: `panel.run_round` gives a malformed or incomplete report one correction attempt in the same round, sent privately to that reviewer with the validation error, its rejected reply, the current proposal/requirements and its own outstanding findings. Valid peers stream immediately and are not called again. A correction uses the same independent, read-only context and must pass the full evidence contract; it is not an instruction to approve. Objections preserved from the rejected report must also be explicitly resolved. Provider failure or a second invalid report keeps the review unverified, never turns it into an unavailable-panel approval. Honest abstentions and valid objections are not retried. Both raw reports remain in the roundtable transcript.
- **Unreadable reports and validator faults**: `review_contract.unverified_report` preserves readable claims without treating their citations as checked evidence. When findings cannot be read completely, it also stores the raw report in a reviewer-owned `unreconciled_report` ledger item. A later approval must explicitly reconcile that item with evidence, even if the original unreadable report only approved; unresolved defects must be restated as findings. Repeated identical unreadable reports share an open item. Unexpected exceptions from the evidence reader or validator are caught inside `panel.run_round` and become unverified replies with the prior ledger and raw report retained. They are not provider outages and cannot make the panel step aside. Inputs to validation are copied and a callback is marked assessed only after storing its result. Local validator faults do not trigger a paid correction call; malformed provider reports still do.
- **Live evaluation**: `scripts/evaluate_panel.py --participant gemini-pro --effort medium --output /tmp/panel-eval.json` runs two seeded defects, two clean controls, and unsupported rebuttals in temporary repositories without writing production review threads. Run with the app's provider environment; calls incur normal usage. Pin `CLAUDE_ROUNDTABLE_MODEL_GEMINI_PRO` to compare models. This is a smoke benchmark, not an estimate of real-world accuracy or grounds for a criticism quota.
- **Events**: `panel_round`, `panel_reply`, `panel_verdict`, `panel_gate`, `panel_cycle_done`, `panel_changed`, `panel_parked`. A reopened chat renders the review tool's input as "Claude to the panel" and the delivered answer (it starts with `panel.MESSAGE_MARKER`) as a `panel_result`.

### Review comparisons

`mcp__panel__review` takes optional `base` for stage `changes`. It is one exact commit-ish, resolved once to an OID, not a range or implicit merge-base. `review_capture.py` prepares one validated snapshot; core publishes that same text. NUL-delimited old/new paths, literal pathspecs and both-end rename/copy exclusions keep historical secret files out. Dynamically excluded destinations also stay out of this round's repository tools. The current capture is passed as protected context through `roundtable_ask_parallel` and `_run_turn`, including correction attempts, rather than relying on a trim-eligible artifact announcement.

A comparison whose base equals captured HEAD retains normal commit approval. An older-base comparison is review-only: its receipt lives in `PanelState.comparisons`, separate from commit-eligible `last_reviewed`/`approvals`. Its go-ahead never overrides the shared ledger, grants commit permission or ends the cycle. Grounding failures are non-approving and preserve objections, requirements and advisory grants. Decision-only rounds explicitly name the earlier receipt and say a newly requested base was not reviewed. Tests: `test_review_base_capture.py`, `test_panel_bases.py`.

`review_records` pairs each capture id with its exact reviewed hashes in the same state write, before opening a decision card. `decision_reviews` pins that card's receipt independently of the latest informational comparison. An interrupted card resumes its own snapshot; a missing association reports failure and requires a fresh review, never a new disk hash or another receipt's hashes. Ordinary excluded paths retain the usual source-search policy. Extra read hooks and search restrictions apply only to otherwise readable destinations renamed/copied from excluded paths.

The decision card receives its selected repository and receipt directly from the round. Other repositories' pending decisions stay stored but never appear on that card or receive approval/override effects from its answer. A review-only card says that accepting the comparison still requires a HEAD review before commit.
Receipt cleanup is owned by that changes decision's capture id. A plan decision for the same repository cannot consume a pending changes pointer, including after an interrupted card and a newer informational comparison.

### Codex provider (OpenAI)

Codex panel review uses `codex_panel.py`: a private, mode-700 temporary
directory holds a Unix socket for each active run. A stdio MCP server exposes
the existing `mcp__panel__review` tool, including on resumed/forked threads;
command hooks adapt Bash and apply_patch into the shared panel gates. Do not
gate only through approval requests: bypass mode and cached approvals skip
them. Hook sources accumulate: add only our definitions in session flags,
never copy user/project definitions there or they run twice. Preserve the
effective hook trust state from `config/read` when adding trust for our hooks.
An ephemeral thread discovers the generated hook hashes with `hooks/list`;
trust only those exact session-flag hooks in the real thread's config overrides,
and check they are enabled and trusted before starting a turn. Never bypass
hook trust globally or rewrite an account's config. Close active socket
handlers before awaiting server shutdown (Python 3.13 waits for connections).
Panel rounds and off-mode question cards keep the Codex driver alive. Reopen
splits panel messages and user prefixes with the same parser as Claude.
Codex pending answers stay in the database until `turn/start` or `turn/steer`
accepts them. Attach them under the driver's write lock, never when an HTTP
request queues user input; recalls and full queues must leave them intact.
Clear only the accepted answer, so a newer round's pending answer survives.
`CLAUDE_WEB_TEST_CODEX_CLI=1` enables the installed-CLI contracts in
`tests/test_codex_panel.py`, including scripted loopback model responses with
no cloud calls. The normal suite exercises IPC/MCP and both providers' shared
round/gate behavior without requiring a CLI.

Codex model choices are paginated and normalized in `CodexAppServer.models`; speed tiers and effort descriptions are advertised data, not release-name allowlists. `ModelSelection` is immutable and travels on every accepted input. Standard sends `serviceTier="default"`; Default effort resolves the catalog default and sends it explicitly. Omitting effort retains the old thread override. The opt-in `test_installed_cli_resets_fast_and_effort_on_the_actual_wire` uses the real CLI and a loopback Responses server, never cloud inference.

`codex_chat_settings` stores pending versus applied requested selections as JSON. Finished chats restore the last applied settings, or a deliberate pending picker choice; live chats expose pending defaults. Legacy chats start at Default effort/Standard. A queued input cannot expire after RPC commitment, and a definitely expired input cannot later run. The held head item counts toward the backlog and cannot be overtaken. Explicit/bound slots resolve exactly with no fallback for admission or settings writes. Fork overrides bind only the returned distinct child ID. `POST /api/codex/models/refresh` uses a disposable `:read:models:` process under the credential lock, refuses a waiting sign-in and never recycles control/chat processes. Browser generations prevent stale refresh results from replacing another account/provider's catalog.

Live selection intent is ordered by submission/picker identity, including identical selections. Expiring or recalling an unsent message removes only that intent and restores the latest surviving choice (or the applied/initial selection). It cannot leave a lost Fast input as the inherited default or undo a newer explicit choice. Credential admission releases only locks it actually acquired; cancellation while waiting must leave another operation's lock held.
Steering with different Codex settings returns `codex_settings_require_queue` without admitting input or changing settings. The composer keeps the stream and the submitted tuple, queues the entry locally, and retries without steering after the result. If the result arrived while the rejected POST was pending, it drains immediately instead of leaving a stranded entry.

Codex reconnects restore the active run's exact slot and settings even when catalog lookup fails or is discarded. Such a slot stays blocked for new input until a successful exact-account catalog refresh; saved effort/speed values remain visible as unchecked choices in the meantime. Discovery failure never prevents attaching to the healthy response stream. A reconnect's `next_idx` is the exclusive boundary for its settings snapshot: earlier replayed `model_changed` events cannot overwrite it, while events at or after that index still update the pickers.
URL/sidebar opens use the same account-verification gate. `restoreCodexSelection` always retains the requested tuple for saved-session restoration and valid live picker events; catalog validation belongs to the send gate rather than normalizing saved choices. Callers do not supply a separate preservation flag.
An HTTP 200 response with an empty model list does not verify the account's choices. Keep the slot unchecked and its saved tuple intact until a nonempty exact-account catalog arrives; preserved effort options must not duplicate choices already present in the controls.
If a nonempty catalog omits the saved model, preserve its effort and speed alongside the unavailable model option. The existing missing-model send gate stays in place; a later refresh that restores the model can recover the original tuple without a picker change.
Saved effort/speed values absent from an otherwise valid model are also retained as unavailable options, with sending blocked until refresh or explicit replacement. Changing another field must not discard an unavailable choice. An explicit model change uses valid options for the newly selected model instead of carrying incompatible choices forward.
`/api/chat/send` returns `codex_selection_unavailable` for pre-admission model/effort/tier or image-modality validation failures. The browser keeps the original stream and queued tuple, displays the reason on its queue entry, and never substitutes defaults or starts a fresh run for that rejection. Provisional send UI restores the latest confirmed turn state, including overlapping accepted/rejected sends and intervening SSE activity; rejected input does not leave an idle run spinning or hide a newer active turn.

Rejected Codex queue entries use status `blocked`. Both drain paths stop at a blocked head, preserving FIFO and its error explanation across unrelated results. Cancelling that head resumes the idle queue immediately; during an active turn the next result resumes it. The native Retry button deliberately re-arms the original entry and captured settings without replacing them with the picker defaults. Refreshing the catalog alone does not resend rejected input.
If the retried turn finishes on SSE before the input POST acknowledges admission, its result cannot acquire the active drain guard. After a successful acknowledgement, the drainer checks that the original run is still selected and idle, then continues the queue. It must not depend on another submit or result to wake the next entry.

Queued native `/compact` goes through the same write lock, recall check, delivery claim and committed queue-id tracking as `turn/start`. A slow or failed compaction response after transmission is never reported as definite lost input.

Codex also emits nonblocking questions in `agentMessage.questions` (title + string
options), independently of `item/tool/requestUserInput`. Preserve these as
`async_question` events and transcript rows. Their answers use ordinary user input
through `turn/steer` or `turn/start`, never `/api/permission`/a pending RPC. The card
remains answerable after turn completion and on reopen; a later user message makes
older questions read-only history. Keep blocking question handling separate.

The header has an AI-provider picker next to the model picker. It stays hidden until `/api/providers` reports a second available provider; "Codex (OpenAI)" appears when the `codex` CLI is on PATH (or `CLAUDE_WEB_CODEX_BIN`) **and** either `~/.codex/auth.json` exists (`codex login`) or `OPENAI_API_KEY` is set in the service env. Without `CLAUDE_WEB_PROVIDER_SWITCH`, providers are fixed per conversation — switching the picker with a chat open starts a new chat; with it, the chat is carried over (see the mid-chat switch bullet below). Models switch mid-chat freely (Codex takes the model per turn).

- **Transport**: `codex app-server` over JSON-RPC 2.0 stdio (the same server the Codex VS Code extension drives). The keyed pool keeps one account-control process per OpenAI slot for login/models/usage and one process per active chat for execution. Run-specific processes are intentional: app-server keeps an unsubscribed thread loaded for 30 minutes, so a process boundary is the only safe way to force A→B→A to reload B's appended turns. If a process dies, the live run gets an error event and the next message starts a fresh process and `thread/resume`s. Spawn and teardown share one per-key `asyncio.Lock` via `CodexAppServer._key_lock`, refcounted so the entry outlives every caller holding or awaiting it — popping the lock on teardown let a concurrent spawn publish into a key the caller had been told was closed, and let two spawns run for one key with the loser referenced by nothing. `_on_exit` terminates the child whenever the reader stops while it is still alive: it drops the pool entry, so leaving the process running would make it unreachable for both `close_key` and `shutdown_all`, surviving a unit restart. Personal app-servers also strip this app's own secrets from the child environment (`SCRUB_ENV_NAMES`, set from `CHILD_ENV_SCRUB`).
- **Why app-server and not `codex exec` / the `openai-codex-sdk` pip package**: interactive approvals. The exec path bakes an approval policy in at spawn; the app-server sends `item/commandExecution/requestApproval` / `item/fileChange/requestApproval` as JSON-RPC server→client requests mid-turn. These bridge into the same permission-Future scaffolding the Claude gate uses — `_await_permission_decision` emits the `permission_request` card and returns the raw browser choice — but codex answers in **its own** vocabulary via `_codex_gate_decision`: allow→`accept`, allow-session→`acceptForSession`, deny/timeout→`decline`. Unlike the Claude path (where "Bash" is in `NO_SESSION_ALLOWLIST_TOOLS` and the session button is hidden because the first-word signature is too coarse), codex DOES offer "Allow this session": codex keeps its own per-command approval cache with finer matching, so `acceptForSession` safely suppresses future prompts for that command without claude-web tracking an allowlist. Command approvals still reuse the tool name "Bash" for the card's command rendering.
- **Driver**: `_codex_driver` in app.py mirrors the Claude driver's external contract (consumes `run.user_input_queue` with cancel/ack semantics, flips `between_turns`, publishes `run.client` so `/api/chat/stop` works — the shim's `interrupt()` issues `turn/interrupt`). Mid-turn user input goes through `turn/steer`, which **requires** `expectedTurnId` (`run.codex_turn_id`) as a precondition alongside `threadId` — omit it and the app-server rejects every mid-turn message with `-32600 missing field`, and the driver reports each as lost input. Its `input` array is built by the shared `_codex_input_items` so steer carries image attachments the same way `turn/start` does. Events translate in `codex_provider.item_events` to the exact v1 stream-json SSE shapes `_sdk_message_to_events` emits, so app.js renders both providers identically (`agentMessage` deltas → `partial_text`, `commandExecution` → Bash `tool_use`/`tool_result`, `turn/plan/updated` → `todos_update` (the `todoList` item branch is kept for older CLIs; no such item type exists as of 0.153), `plan`/`enteredReviewMode`/`exitedReviewMode`/`contextCompaction` items → text notes, `imageGeneration`/`imageView`/`subAgentActivity`/`collabAgentToolCall`/`dynamicToolCall` → generic tool chips (`dynamicToolCall` names itself `namespace__tool` and reads its output from `contentItems`; `functionCallOutput`, new in 0.153, is deliberately not rendered — it is an output with no matching call item, so a chip for it would dangle), `turn/completed` + `thread/tokenUsage/updated` → the `result` usage line and the context endpoint). Reasoning deltas are dropped on purpose — claude-web doesn't render thinking on either provider. `initialize` declares `capabilities.experimentalApi=true`, which unlocks `item/tool/requestUserInput`: bridged to the AskUserQuestion card via `_codex_question_decision` (answers map back by question id; skip/timeout/interrupt all send the empty answers mapping codex treats as "did not answer"; `isSecret` questions get a masked free-text field). A user message of exactly `/compact` maps to `thread/compact/start` instead of a turn; the `thread/compacted` notification and `contextCompaction` items dedupe via the driver's `compact_pending` flag. Sidebar search scans codex rollout files (`_scan_codex_sessions_for_query`, instruction/environment wrappers skipped) alongside Claude JSONLs.
- **Models**: fetched live from `model/list` per account and cached for an hour (`codex_provider.MODELS_CACHE_TTL_S`) — nothing hardcoded, so new GPT releases appear without a deploy and plan-specific model lists stay accurate. Reasoning efforts ride the same effort picker (per-model lists, including codex-only levels like `ultra`). OpenAI filters that list **by client version**: gpt-6.1-sol was invisible to codex 0.157.1 and appeared on 0.160.0. So the CLI updates itself (`CLAUDE_WEB_CODEX_AUTOUPDATE`, default on, every `CLAUDE_WEB_CLI_UPDATE_INTERVAL`): only an npm install under a user-writable `--prefix` (`codex_provider.npm_prefix`) is managed; after installing, `missing_protocol_methods` dumps the new CLI's app-server schema and checks every method in `REQUIRED_PROTOCOL`, and a release that drops one is rolled back to the previous version (Pushover either way). Idle account-control servers started before the update are recycled so the next model list comes from the new CLI; chat servers keep their binary until the chat ends. Add any new app-server method claude-web starts calling to `REQUIRED_PROTOCOL`.
- **Sessions and account handoff**: codex thread ids double as claude-web session ids. `codex_session` (state.db) is the registry the sidebar/list/reopen/delete paths use; ownership/visibility reuses `session_owners` via the shared `emit()` init hook. Personal `CODEX_HOME` directories keep `auth.json` and SQLite files private but link `sessions/` to the host Codex home. On a slot change the old turn is interrupted, its run-specific app-server is terminated, and the new account calls `thread/resume` with the same id in a fresh process. Never symlink Codex SQLite state across homes; separate paths can create separate WAL files for one database. Reopen history comes from `thread/read`. On codex 0.144 that view returned only message items, so reopened sessions replayed conversation text with no tool chips; **0.153 returns the full item set** (verified against live threads: command executions, file changes, web searches, compaction notes), so `thread_transcript` translates tool items into chips and text-bearing items into notes. `thread/items/list` exists in the 0.153 schema but the server answers "not supported yet", so it is not usable as a paginated alternative. `/api/chat` infers `provider=codex` from the registry when the field is missing, and 400s explicit cross-provider mismatches so the wrong backend can never resume a transcript.
- **Mid-chat provider switch** (`CLAUDE_WEB_PROVIDER_SWITCH`; design in `DESIGN-multiprovider-switch.md`): a provider change on an open chat joins the same canonical conversation and hands the new provider a bounded record of it. Codex gets history items (`conversation_replay.render_handoff_items`: a developer note, then the user's and the assistant's messages with their real roles, tool output only ever in assistant items, about the last 60,000 characters) put into the new thread with `thread/inject_items` before the user's first turn; the injected items fire no notifications and don't show in `thread/read`. If that call fails, the untrusted-framed text record (`render_handoff_text`, 12,000 characters) rides in front of the first message instead, and the failure is logged. `thread/inject_items` is deliberately not in `codex_provider.REQUIRED_PROTOCOL` for that reason. Claude gets a forged transcript to resume. The forged session id is claimed for the run before the CLI starts, so the CLI's init repeats it and the init hook never sees it as new: `_wire_provider_switch` calls `run.record_session_bindings` itself. Before that (fixed 2026-11-06), the Claude binding stayed provisional, the next resume wrapped the session in a fresh `legacy_partial` record, and switching that chat back to Codex was refused. A Claude chat whose canonical log is partial (older than the log, or split off like that) is carried from its own transcript on disk (`_switch_source_transcript`, gated like `GET /api/sessions/{sid}`). With no transcript to read (a Codex source), a `legacy_partial` log is carried when its captured part alone fills the target's handoff budget (`_partial_log_events`): only turns older than the wrap are missing, and the budget would cut those anyway. Otherwise it refuses. Every refusal is decided before `_stop_source_run_for_switch` stops the source run, and logged (`provider switch refused`).
- **Sandbox posture**: `approvalPolicy=untrusted` + `sandbox=danger-full-access` by default — the same trust model as the Claude path (no OS sandbox, per-command human gating). Env overrides: `CLAUDE_WEB_CODEX_APPROVAL`, `CLAUDE_WEB_CODEX_SANDBOX`, `CLAUDE_WEB_CODEX_BIN`.
- **OpenAI accounts**: `codex_credential` + `user_codex_account` are provider-specific parallels to the Claude tables. Homes live at `CLAUDE_WEB_CODEX_PERSONAL_HOMES_DIR/<safe_sub>/<id>/`; browser sign-in uses stable app-server v2 `account/login/start` with `type=chatgptDeviceCode`, polling `account/read` and the `account/login/completed` notification. Personal app-servers strip service-level OpenAI keys and force `cli_auth_credentials_store="file"`, `forced_login_method="chatgpt"`, and `model_provider="openai"`, so the slot cannot silently fall back to shared API billing or a custom provider from shared config. Cross-user ids return 404.
- **Not supported with Codex** (capability-gated in the UI, 400 with a clear message server-side): plan mode, file rewind/checkpoints (codex has no file-checkpoint analog; its `thread/fork`+`lastTurnId` rewinds *conversation*, a different feature; 0.153's `thread/revert` is likewise conversation-only — its own schema says it "does not revert local file changes"), MCP page (configure in `~/.codex/config.toml`), background tasks, advisor combos. Forking IS supported: the fork flag maps to codex's native `thread/fork`, which branches the source rollout into a brand-new thread id (verified live on 0.144.6 — history carries over, source untouched; forking a thread with no turns on disk fails with "no rollout found", unreachable from the UI since fork is only offered on existing conversations). Codex supports the permission-mode subset `default`, `acceptEdits`, and `bypassPermissions`. Personalities carry over via `developerInstructions` at thread start/resume.
- **Usage dialog**: the header Usage button stays visible for codex and opens a provider-aware view (`GET /api/codex/usage` → `codex_provider.CodexAppServer.account_usage`). `account/rateLimits/read` + `account/usage/read` are **ChatGPT-auth only** — on API-key auth the app-server rejects them ("chatgpt authentication required"), so the dialog degrades to the account-type line plus the live conversation's cumulative token totals (folded in via `?session_id=`) and a pointer to the OpenAI dashboard. On a ChatGPT-plan login it shows the real primary/secondary rate-limit windows and daily token buckets. The running header **cost** figure ($-spend) stays hidden for codex (the `usage` capability gates only that — codex reports no per-turn cost).

### Local provider (Ollama)

`local_provider.py` validates the configured server/model allowlist and discovers
tool, vision, context, and thinking capabilities from Ollama. Local runs use the
Claude SDK driver and the same approval callback, with local routing and model
defaults applied only to the child process. They bypass Claude account selection,
paid fallback, billing logs, and entitlement/overage handling.

`local_session` stores the native Claude JSONL session's model, effort and
`provider` (`local` or `deepseek`; the table name predates DeepSeek, and
`_migrate_local_session_provider` adds the column to older databases); the
canonical binding uses that provider. Reopen/search/list paths must retain
that provider. Switching between Local and a cloud provider requires a new chat.
Model/effort changes respawn on the next message, since subagent defaults and
thinking overrides are fixed in the child environment.

Local respawns must await the old SDK driver's teardown before opening the same
native JSONL again. `_supersede_run_for_switch` shields that teardown from request
cancellation and does not cancel an already-closing driver a second time.

CLI settings load after the inherited process environment and can override it.
Local runs also pass the final scrubbed env through the explicit SDK `settings`
overlay, after merging `child_env` and `sdk_options`. Preserve both layers so
user/project/local settings cannot redirect inference or replace thinking controls.
The browser likewise preserves the requested provider through discovery failures
and blocks both button and keyboard submission while routing is unresolved.

Ollama 0.16.1 ignores explicit disabled thinking through its Anthropic adapter;
0.33.3 handles it. Claude Code 2.1.266 also rewrites/omits thinking for custom
model names, so `sdk_options` preserves the request fields via
`CLAUDE_CODE_EXTRA_BODY`. Merge its `env` overlay after `child_env`, rather than
overwriting it. Never expose arbitrary token-budget levels: Ollama accepts but
does not enforce those budgets. Verified Qwen families expose off/on, GPT-OSS
low/medium/high. Unknown model families and server versions have no effort control.

CPU inference spends minutes in prompt processing before the first streamed byte
(measured ~22 tokens/s on the storage server; a fresh session prompt is ~17k
tokens). Claude Code's watchdogs for a custom base URL default to five minutes
between bytes and ten minutes per request, and Ollama logs the resulting client
disconnect as a 500. `child_env` raises `CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS`,
`CLAUDE_STREAM_IDLE_TIMEOUT_MS`, `CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS` (the CLI
clamps these at 30 minutes) and `API_TIMEOUT_MS`. Those alone were not enough:
the runtime's own fetch idle timeout stays on for non-Anthropic routes and cut
silent connections at six minutes (verified with a fake slow server), so
`API_FORCE_IDLE_TIMEOUT=false` is set too. Keep all of them when editing the env.

`tests/test_local_cli_contract.py` exercises the installed CLI and real SDK
handshake against loopback capture servers using options assembled by `/api/chat`.
Opt in with `CLAUDE_WEB_TEST_LOCAL_CLI=1`; the silent-response case additionally
requires `CLAUDE_WEB_TEST_LOCAL_SILENT_SECONDS=420` and takes at least seven minutes.
Use these after CLI/SDK upgrades. The normal suite remains independent of an
installed CLI. The Linux/Python 3.13 CI job installs Chromium and sets
`CLAUDE_WEB_REQUIRE_BROWSER=1`, making missing browser coverage a failure there.

### Routed providers and DeepSeek

Local and DeepSeek are both "routed providers": Claude Code itself, sent to
another company's Anthropic-compatible server. `ROUTED_PROVIDERS` in app.py maps
each key to its module, and every place that used to test `provider == "local"`
asks for membership instead (no failover, usage log, rate-limit events,
overage prompt, advisor or panel; respawn on a model or effort change; shielded
teardown; a provider change starts a new chat) or calls the module. Accounts are
a separate question: `ACCOUNT_PROVIDERS` (claude, codex, deepseek) decides who
binds a session to a slot and gets the header account picker. Local is routed
without accounts; DeepSeek is routed with them.
Each module offers `unavailable_reason`, `model_for_run`, `check_model`,
`sdk_options`, `child_env`, `LABEL` and `PERMISSION_MODES`. A third routed
provider is a module plus a registry entry, a `VALID_PROVIDERS` and
`_PROVIDER_LABELS` entry, an `/api/providers` entry, and the browser's
`ROUTED_PROVIDERS` list. `local_provider.routed_child_env` does the shared part
of the child environment: inherited cloud routing and credentials blanked
(`INHERITED_ROUTING_NAMES`; an empty string, because an unset name inherits),
every model slot pinned (`MODEL_SLOT_NAMES`), fallback and telemetry off.

DeepSeek is account-scoped like Codex and off unless the host sets
`CLAUDE_WEB_DEEPSEEK_ENABLED` (or a shared key). `deepseek_credential` and
`user_deepseek_account` mirror the OpenAI pair; each slot's key lives in
`DEEPSEEK_KEYS_DIR/<safe_sub>/<id>.key` (dir 0700, file 0600, written through a
staging file and `os.replace`), checked with DeepSeek (`validate_key`, i.e.
`/user/balance`) before it is saved. `_resolve_deepseek_account_for_run` tries
the picked slot, then the session's bound slot, then the user's default (shared
when the host set a key, else their first slot with a key) and returns slot,
label and key; an empty key becomes "link a key on the Accounts page". In
`api_chat` it runs before model selection, because the model list is fetched
with that key. The key only ever reaches the child env and the private settings
overlay: the account payloads, `/api/deepseek/usage` and logs carry labels and
`configured` flags, never a key. Linking a key makes it the user's default, as
finishing a Codex sign-in does; deleting it erases the file and refuses while a
chat runs on it. The Accounts page section is `templates/account.html` +
`static/deepseek-account.js`; the header picker, send path and default-account
POST are the generic ones.

`deepseek_provider.py` takes the account's key on every call. It reads models
live from DeepSeek's `GET /models` (context window, image input, effort levels,
Anthropic-endpoint support), cached for an hour per origin and key, so new
DeepSeek models need no release.
Requests go to `<base>/anthropic`. `child_env` adds Claude Code's `[1m]` suffix
for a model listed at a million tokens or more: the CLI strips it before
sending (CLI 2.1.319) and sizes compaction to match, and `sdk_options` sets
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` to three quarters of the window, as DeepSeek's
own Claude Code guide does. Effort reaches the wire as `output_config.effort`
(DeepSeek's levels are low, high and max); thinking is adaptive, which DeepSeek
treats as on. Local's half-hour watchdogs are deliberately not copied: they
exist for CPU inference, and on DeepSeek they would turn a hung request into a
dead chat. The CLI's cost figure is Claude-priced, so capability `usage` is false
(header cost hidden) and the Usage dialog shows `/api/deepseek/usage`, the
balance from `GET /user/balance` for the account in use. Plain http is accepted
only for a loopback stand-in, so a key never travels in the clear. The shared
`CLAUDE_WEB_DEEPSEEK_API_KEY` is in `_CHILD_ENV_SCRUB_DEFAULT`: standalone MCP servers
configure their own key or key-file reference, and a DeepSeek child gets its account's key as `ANTHROPIC_AUTH_TOKEN`. `tests/test_local_cli_contract.py` also proves
the DeepSeek wire contract through the installed CLI (`CLAUDE_WEB_TEST_LOCAL_CLI=1`).

### Self-update (portable Windows build)

`self_update.py` + `upgrade_manager.py` + `build_info.py`, with the drain-restart machinery as the trigger. Same design as the operator's other portable apps (ffn-dl, genericMud): a `ZipExtractor.exe` helper (ravibpatel/AutoUpdater.NET v1.9.2, MIT, built by `release.yml` on the Windows runner and dropped beside the exe) waits for every `claude-web` process to exit, overlays a flat zip onto the install dir, and relaunches the exe with `--args`.

- **Version**: `release.yml` rewrites `build_info.py` (`VERSION`, `BUILT_AT`, `COMMIT`, `TARGET`) before PyInstaller runs; a source checkout is `dev`. `check_for_update` compares `vX.Y.Z` tags by version and, for a build whose label is not a version (a `workflow_dispatch` run), by `published_at` vs `BUILT_AT`. Only published, non-draft, non-prerelease releases with a `*windows*.zip` asset count (`CLAUDE_WEB_SELF_UPDATE_PRERELEASE` opts prereleases in). Nothing is offered to a `dev` build.
- **Two phases** so the network work happens while chats run and the swap only when they don't. `stage_update` downloads (size checks against both `Content-Length` and the API's size, SHA-256 against the asset digest when GitHub supplies one), Zip-Slip-safe extracts, repacks the `claude-web/` folder flat, copies the helper to `%TEMP%`, and writes `.claude-web-upgrade/staged.json`. `apply_staged` re-hashes the helper copy against the bundled one, calls `upgrade_manager.prepare_for_upgrade` (backs up every file the zip changes + records expected hashes in `pending.json`), deletes the staged marker, and spawns the helper via `ShellExecuteW` (`runas` only when the install dir is not writable).
- **In app.py**: `_self_update_loop` (120 s boot delay, `CLAUDE_WEB_SELF_UPDATE_INTERVAL`) → `_run_self_update`; in `auto` mode a newer release is staged and `request_restart("self-update:<tag>")` is issued; `_restart_watcher_loop` calls `_launch_staged_update()` right before it kills the process, and cancels the restart if the helper could not start (no supervisor on Windows, so exiting would just stop the app). `notify` mode only reports; the banner's Install button hits `POST /api/admin/update-app/install`. `GET /api/admin/update-app` is the status the banner (`static/update-check.js`) polls; both are gated like the CLI updater (`_require_global_config_admin`). `SELF_UPDATE_ENABLED` is false unless `self_update.can_self_replace()` (frozen + win32 + helper present).
- **In launcher.py**: `_settle_pending_update` runs before `.env`/app import on frozen builds: `upgrade_manager.recover_pending_upgrade` verifies the hashes recorded in `pending.json` and restores the backup if any file was not replaced; `self_update.apply_pending_staged` launches a staged update the previous process never applied (console closed first) and exits. `--version` prints `build_info`.
- The helper's `--clear` flag must never be passed: `portable-data/` lives inside the install dir.

### Bundled tools (portable Windows build)

`portable_tools.py` owns `tools/` beside the exe: `tools/<name>/<version>/…` plus a `tools/<name>/current` marker, for `codex` (the official `codex-package-<target>.tar.gz` layout: `bin/codex.exe`, `bin/codex-code-mode-host.exe`, `codex-path/rg.exe`, …), `claude` (the native `claude.exe` from `downloads.claude.ai/claude-code-releases`, verified against that version's `manifest.json`) and `git` (`PortableGit-*.7z.exe`, extracted with `-y -o` and its `post-install.bat` run). The bare `codex.exe` release asset is not enough: since 0.160 every Codex tool call goes through the code-mode host beside the binary, and without it each call fails with "failed to spawn code-mode host" (2026-10-07).

- **Build**: `release.yml` runs `python portable_tools.py install --dest dist/claude-web/tools` after the lean zip is packaged and the smoke tests ran (they leave a `portable-data` behind that must not be archived), checks each tool runs and that a portable boot reports `cli_source: managed`, and packages a second `-full.zip` with 7-Zip. `self_update.select_asset` prefers the zip without `full` so app updates stay small; `tools/` is kept across them.
- **Run time**: `_tools_autoupdate_loop` in `app.py` (`CLAUDE_WEB_TOOLS_AUTOUPDATE`, 180 s boot delay, `CLAUDE_WEB_CLI_UPDATE_INTERVAL`) → `_run_tools_update` → `_update_one_tool`: `portable_tools.check` (installed vs the vendor's newest stable; a legacy `codex.exe` is always due, a legacy Git only when behind), `install` (download with size + SHA-256 checks, safe unpack into a staging sibling, `--version` must match, manifest written, rename into place), the codex `missing_protocol_methods` gate (a miss discards the directory and parks that version in `_TOOLS_REJECTED`), `activate` (atomic `current` write), `apply_env` (`CLAUDE_WEB_CODEX_BIN`; `CLAUDE_CODE_GIT_BASH_PATH` and the Git `PATH` entries, replacing older ones), `_recycle_stale_codex_servers` for codex, `retire_legacy`, `cleanup` (keeps the active version, the one before it, and any version a live `CodexAppServer.binary` points into; Git cleanup waits for `_busy_runs()` to be empty). Claude is only downloaded when newer than the copy `claude_cli.find()` would run otherwise (`fallback` status). `GET/POST /api/admin/update-tools`, gated like the other updaters.
- **Resolution**: `claude_cli.find()` order is managed → system → bundled → shim. `launcher._configure_portable_data` sets `CLAUDE_WEB_TOOLS_DIR` and calls `apply_env` for codex and git, which also understand the old flat layouts. `portable_tools.enabled()` is true only on Windows when frozen or `CLAUDE_WEB_TOOLS_DIR` is set, so nothing runs on the Linux service. Tests: `tests/test_portable_tools.py` (module), `tests/test_tools_update.py` (app pass + endpoints).

### Portability

All paths are env-driven: `CLAUDE_PROJECT_DIR`, `CLAUDE_WEB_PROJECT_DIRS`, `CLAUDE_HOME`, `CODEX_HOME`, `CLAUDE_WEB_STATE_DIR`, `CLAUDE_WEB_PERSONAL_HOMES_DIR`, `CLAUDE_WEB_CODEX_PERSONAL_HOMES_DIR`, `CLAUDE_WEB_SHARED_ACCOUNT_LABEL`, `CLAUDE_WEB_CODEX_SHARED_ACCOUNT_LABEL`, `CLAUDE_WEB_SITE_TITLE`, `AUTH_MODE=oidc|none`. **Don't hardcode an operator's home directory back into the source.**

## Known bugs (open)

### ScheduleWakeup pre-empts queued user message (2026-05-18) — closed 2026-11-08, cannot reproduce

The 2026-05-18 report said a fired wakeup's sentinel (`<<autonomous-loop-dynamic>>` or `<<autonomous-loop>>`) was dispatched into the next prompt slot instead of a queued user message, leaving a "1 QUEUED" chip that never drained.

That mechanism no longer exists. Raw `--input-format stream-json` against CLI 2.1.319 shows a fired wakeup is the CLI starting a turn itself, on the same `session_id`: `command_lifecycle`, `system/init`, `assistant`, `result`. No sentinel and no user echo ever reach the harness, and `app.py` contains no code that sends one (claude-web synthesizes no prompts of its own since 2026-12-02; see "Turns the CLI starts by itself"). The queued message is popped by the driver after the wakeup turn's `ResultMessage`, or delivered as steering if the user typed mid-turn.

Regression coverage: `tests/test_wakeup_queue.py` (message queued in the same wait round as the wakeup; message queued while the wakeup turn runs). Both pass. If the symptom ever returns, check whether a CLI upgrade changed the wire shape before looking in the run-loop.


## Local dev / CI

- Python deps in `requirements.txt`, dev-only in `requirements-dev.txt`.
- Lint/test locally (same checks CI runs across Python 3.11/3.12/3.13):
  - `.venv/bin/pytest -q`
  - `.venv/bin/ruff check . --select=F,E,W,B --ignore=E501,B008`
  - `node --check static/app.js`
- Tests live in `tests/` (pytest fixtures pre-set env vars at import time; smoke + CSRF + auth + setup_flow + helpers). CI workflow at `.github/workflows/ci.yml`.
- No `--reload` in production — restart the service after edits.
- **Restarting from inside a claude-web chat session**: do NOT run
  `systemctl restart claude-web` directly — it SIGTERMs the whole cgroup,
  including the CLI subprocess running your own conversation, killing the
  in-flight turn (the command dies with exit 144 before the restart lands).
  Instead request a drain-restart, which waits until every conversation is
  between turns and then exits for systemd to revive:
  `kill -USR1 $(systemctl show -p MainPID --value claude-web)`
  (same-user signal, no sudo needed). Your turn finishes normally; the
  restart fires after it ends. Cancel a pending drain with
  `DELETE /api/admin/restart`. Requires `Restart=always` on the unit
  (drop-in at `/etc/systemd/system/claude-web.service.d/self-restart.conf`)
  AND `--timeout-graceful-shutdown` on the uvicorn ExecStart — without it,
  open SSE streams block uvicorn's graceful exit indefinitely and the site
  502s until someone force-restarts (observed 2026-06-09: 9-minute hang).

## Source-file map

| file | what's in it |
| --- | --- |
| `app.py` | routes, SSE, permission Future plumbing, `state.db`, run lifecycle, per-user-account API, personality CRUD + mirror writer, roundtable assistant + apply, picker-driven run cancellation, MEMORY.md auto-edit at startup, `_codex_driver` |
| `review_contract.py` | evidence validation, readable review reports, and reviewer-owned finding resolutions |
| `panel.py` | panel review: repository state digests, `git commit` spotting, verdict parsing, per-chat state record, one review round against the roundtable library, and the text the panel and Claude see; stdlib-only, no app.py imports |
| `local_provider.py` | Local (Ollama) routed provider: server/model allowlist, capability discovery, effort mapping, and `routed_child_env`, the child environment every routed provider shares |
| `deepseek_provider.py` | DeepSeek routed provider: live model list from `/models`, effort and image capabilities, `[1m]` routing, balance |
| `codex_provider.py` | OpenAI Codex provider: `codex app-server` JSON-RPC client (singleton), availability probe, notification→SSE translation, thread/read transcript reader; stdlib-only, no app.py imports |
| `auth.py` | OIDC code+PKCE via authlib |
| `setup_flow.py` | in-browser sign-in flows for the bundled CLI, keyed per-credential |
| `roundtable/` | canonical vendored roundtable core + FastMCP server; high-level coding workflows, providers, repo tools, structured review, convergence, storage |
| `templates/{index,account,setup,personalities,roundtable}.html` | UI |
| `static/{app,account,setup,personalities,roundtable}.js` | client JS |
| `static/{style,setup,roundtable}.css` | styles |
| `static/{marked,purify}.min.js` | markdown rendering + sanitisation for roundtable synth output |
| `tests/` | pytest suite |
