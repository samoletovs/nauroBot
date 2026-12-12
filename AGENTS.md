# nauroBot — Agent Instructions

> Project-specific instructions for AI coding agents (Copilot, Codex, Claude Code).

## Diagram maintenance

Update the [solution flow](README.md#how-it-works) in the same PR when a depicted
trigger, decision, handoff, store or outcome changes. Check its source links and
preview the diagram. An internal refactor that changes neither needs no redraw.

## Project

nauroBot is the **interactive backend for the NauroLabs ops bot** — an always-on Azure
Functions (Python v2) webhook that receives Telegram updates and acts on them. Its first job
is the **idea feedback loop**: autoRefine proposes a functional idea, files it as a GitHub
issue, and sends a Telegram card with `[👍 Build] [👎 Not now]`; nauroBot handles the tap.

## North star

Turn a phone tap into lab action, and turn a decline into learning.

- **👍 Build** → drop the `needs-approval` label, add `approved`, and **assign the Copilot
  coding agent** to the issue (via GraphQL `replaceActorsForAssignable`). The build starts.
- **👎 Not now** → drop `needs-approval`, add `declined`, close the issue, and invite a
  one-line reason.
- **Reply to a card** → logged as a feedback comment on the issue. autoRefine reads the
  reasons on declined ideas and feeds them into its generator so it proposes differently.
- **`/evaluate <idea or link>`** → open an `Evaluate:` issue in the kiosk queue
  (`KIOSK_REPO`, labels `kiosk:evaluate` + `kiosk:<depth>`) whose body is exactly what
  kiosk's `evaluate.yml` issue form produces. Text that holds a seller contact or an ID code
  is refused, never filed: the kiosk repo must not receive them.

## Architecture

- `functions/function_app.py` — the single `POST /api/telegram` webhook. Verifies the
  Telegram secret-token header, then routes to `handlers.handle_update`.
- `functions/handlers.py` — routing + business logic (approve / decline / reason / evaluate).
- `functions/kiosk_evaluate.py` — pure `/evaluate` logic: parsing, the contact check, and
  the kiosk issue title, labels and body.
- `functions/github_ops.py` — REST labelling/closing/commenting/issue creation + the GraphQL
  Copilot assign.
- `functions/telegram.py` — minimal async Telegram Bot API client.
- `functions/config.py` — env-driven config (all secrets are Function App settings).
- `functions/update_store.py` — Azure Table record of handled Telegram `update_id`s
  (Shared Key REST over httpx), so a redelivered update is applied once.

**The GitHub issue is the shared bus.** nauroBot and the CI-only autoRefine job both speak
GitHub issues, so neither needs access to the other's storage. There is no database; the
only app data is the `telegramupdates` table of handled update ids in the Function App's
own storage account.

## Conventions

- Python: type hints, `logging` (never `print`), imports ordered stdlib → third-party → local.
- The webhook always returns **200** for an authenticated update — a non-200 makes Telegram
  retry-storm on a handler bug. Only a missing or wrong secret header (403) and a body that
  is not JSON or has no integer `update_id` (400) get another status.
- Each `update_id` is handled **at most once**: it is claimed in the update store before
  `handle_update` runs, and a redelivery is answered `{"action": "duplicate"}`. If the store
  is unavailable the update is still handled (fail open, logged).
- Auth is the **secret-token header** (Telegram can't send a Function key), compared in
  constant time. Only the allow-listed `NAURO_CHAT_ID` is honoured. Both settings are
  required and the webhook **fails closed** without them: no secret → every request is
  refused; no chat id → no update is processed.
- Assigning the Copilot agent needs a **user PAT** (`GH_ASSIGN_PAT`), not the Actions
  installation token — the latter cannot add the Copilot bot as an actor.

## Adding a scenario

New capabilities (approve a deploy, status query, trigger a plan run) are new branches in
`handle_update` + new methods on the clients. Keep each handler small and covered by a test
in `tests/` (offline — mock the Telegram/GitHub clients or use `httpx.MockTransport`).

## Deploy

`pwsh ./deploy.ps1` provisions infra + publishes, then prints the two manual steps: set the
secret app settings, and register the Telegram webhook. See [README.md](README.md).
