# nauroBot

nauroBot is the interactive backend for the nauroLabs operations bot. It is an
Azure Functions webhook that turns an authorized Telegram action into a GitHub
issue update.

## Research question

nauroBot tests the nauroLabs question **"Can a company run itself?"** It explores
whether a phone-sized human approval surface is enough to supervise an automated
idea and build loop without giving the automation authority to approve its own
work.

## What it does

Its first job is the **idea feedback loop**.
[autoRefine](https://github.com/samoletovs/autoRefine) scans a project
against its north-star fitness, proposes a functional idea, files it as a GitHub issue, and
sends a Telegram card:

```
💡 [P1] era — inline posting-rule explanations
Proposed by autoRefine for samoletovs/era
[👍 Build]   [👎 Not now]
```

- **👍 Build** → the idea issue loses `needs-approval`, gains `approved`, and the **Copilot
  coding agent is assigned** — the build starts, hands-free.
- **👎 Not now** → the issue is closed `declined`; reply with a reason and it's logged on the
  issue, where autoRefine reads it and proposes differently next time.

No database — the **GitHub issue is the shared state**. nauroBot (always-on) and autoRefine
(CI batch) both speak GitHub issues, so the loop needs no shared storage. The bot keeps
one small record of its own: the ids of the Telegram updates it has handled (see
[Redelivered updates](#redelivered-updates)).

Its second job is **kiosk intake**. kiosk evaluates business ideas and businesses for sale,
and its queue is GitHub issues. `/evaluate` adds a free-text idea to that queue from a phone:

```
/evaluate <idea, may contain one https link> [screen|deep|plan] [build|acquire]
```

- **link** is the first `https://` URL, and **idea** is the rest of the text.
- **depth** is `screen` (the default), `deep` or `plan`. **kind** is `build` or `acquire`.
  Both are words anywhere in the text. The first of each wins, and all of them are taken out
  of the idea. Without a kind word, an ss.lv or ss.com `/business` link or a sale word
  (`pārdod`, `pārdošana`, `продам`, `продаётся`, `продается`, `for sale`, `selling`) makes it
  `acquire`. Anything else is `build`.
- The bot opens an `Evaluate: <idea or link>` issue in `KIOSK_REPO` with the labels
  `kiosk:evaluate` and `kiosk:<depth>`. The body is the markdown that kiosk's `evaluate.yml`
  issue form produces, so the `kiosk-evaluate` skill reads it like a form submission. The
  reply gives the issue link, the kind and depth, and the next step: `/kiosk-evaluate queue`
  in the Copilot app.
- **Contacts are refused, not filed.** If the text holds an e-mail address, a phone number
  (Latvian formats, or a `+` and at least 8 digits), a company registration code or a
  personal code, no issue is opened and the reply asks for the text again without them.
  Seller contacts belong in the private vault. Dates, year ranges and amounts with comma
  separators do not trigger it.
- `/evaluate` with no idea or link replies with the usage line. It works only from
  `NAURO_CHAT_ID`, like every other action.

## How it works

An idea card is a decision about starting work, not permission to merge a PR.
When a chat restriction is configured it checks the responding chat, not the
individual who tapped the button.

```mermaid
flowchart TD
    Issue["Idea filed and approval card sent"] --> Chat["Receive a Telegram card action"]
    Chat --> Gate{"Accepted idea-card action"}
    Gate -->|Build| Accept["Approve the issue and request Copilot assignment"]
    Gate -->|Park| Park["Keep the issue open without starting a build"]
    Gate -->|Decline| Close["Close the idea; a reply can record why"]
```

Follow the [webhook](functions/function_app.py) and [decision handlers](functions/handlers.py).

## Stack

Python 3.11 · Azure Functions (v2, Flex Consumption) · httpx · Telegram Bot API · GitHub
REST + GraphQL. Managed by Bicep on the nauroLabs golden path (shared monitoring module).

## Run locally

```pwsh
cd nauroBot
python -m pip install -r functions/requirements.txt
python -m unittest discover tests
```

All tests are offline and mock Telegram, GitHub and the update table.

Failed Telegram message sends and button updates trigger one plain-text failure notice
to the same chat, without exposing API details. This is best-effort: if Telegram also
rejects the notice (for example during an outage), it is logged without further retries.
The webhook still returns normally; a failure notice does not mean a GitHub action failed.

PR approval and merge receipts are tracked separately. If both operations fail, the bot
does not claim approval. A confirmed merge can still be reported when the approval-review
request failed, but its audit comment names that distinction. HTTP 200 alone is not a
merge receipt: GitHub must return `merged: true`.

GitHub request failures are logged without request bodies or credentials. The update
handler returns `ok: false`, `error: github_api`, and a safe error detail instead of
letting API exceptions escape. Failed callbacks keep their controls and tell the user
to check GitHub before retrying: earlier steps may already have succeeded. CI lookup
failures still refuse merging, and merge rejections return an unsuccessful receipt.
Merge transport failures use the error result instead: a timeout cannot prove whether
GitHub completed the merge, so the bot does not claim it remained unmerged.

## Configure

All config is Function App settings (see [.env.example](.env.example)):

| Setting | Purpose |
|---|---|
| `NAURO_BOT_TOKEN` | Ops bot token (shared with autoRefine) |
| `TELEGRAM_WEBHOOK_SECRET` | **Required.** The `secret_token` registered with `setWebhook`, verified on every request |
| `GH_ASSIGN_PAT` | User PAT (`repo` scope) — labels/closes issues + assigns Copilot, and opens `/evaluate` issues (needs Issues: write on `KIOSK_REPO`) |
| `NAURO_CHAT_ID` | **Required.** The only chat allowed to drive the bot |
| `NAURO_GITHUB_OWNER` | `samoletovs` |
| `KIOSK_REPO` | Optional. `owner/name` that receives `/evaluate` issues. Default `samoletovs/kiosk` |
| `UPDATE_STORE_CONNECTION` | Optional. Storage connection string for the table of handled update ids. Default `AzureWebJobsStorage` |

The webhook is anonymous, because Telegram cannot send a Function key, so it **fails
closed**:

- Every request must carry the `X-Telegram-Bot-Api-Secret-Token` header with exactly the
  value of `TELEGRAM_WEBHOOK_SECRET` (compared in constant time). Otherwise it gets
  **403**. While `TELEGRAM_WEBHOOK_SECRET` is empty, every request gets 403.
- While `NAURO_CHAT_ID`, `NAURO_BOT_TOKEN` or `GH_ASSIGN_PAT` is empty, an authenticated
  update is answered `200 {"ok": false, "error": "config"}` and nothing is done. An update
  from any chat other than `NAURO_CHAT_ID` changes nothing.

### Redelivered updates

Telegram sends an update again when the webhook answers late or not at all, for example
after a cold start or a slow GitHub call. Each update is therefore handled **at most once**:

- An authenticated update without an integer `update_id` gets **400**.
- Before handling, the bot inserts the `update_id` into the `telegramupdates` table in the
  Function App's storage account. Azure rejects a second insert of the same row, so the
  first delivery wins even across instances. A redelivery is answered
  `200 {"ok": true, "action": "duplicate", "update_id": N}` and changes nothing.
- The table is created on first use. Rows are about 100 bytes each and are never pruned.
- If the store has no usable account key or does not answer, the error is logged and the
  update is handled anyway: a repeat is a smaller harm than losing the owner's tap.

## Deploy

```pwsh
pwsh ./deploy.ps1
```

Provisions infra + publishes the code, then prints the two manual steps: set the secret app
settings, and register the Telegram webhook (`setWebhook` with `secret_token`). Once the
webhook is live, tapping a card drives the loop end-to-end.

---

## Status

**Scaffold.** The Telegram webhook, approval/decline handlers, GitHub operations,
and offline tests are implemented. Deployment still requires repository and
Function App secrets plus Telegram webhook registration.

## License

MIT
