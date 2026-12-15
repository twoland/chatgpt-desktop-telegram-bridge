# ChatGPT Desktop Telegram Bridge

An unofficial, experimental macOS bridge connecting a Telegram bot to existing local Codex conversations. The bridge is a background Python program, not an AI agent. Each configured group reaches one dedicated conversation; an optional private-chat default handles ordinary bot DMs.

This source-checkout alpha uses desktop UI internals and local `.codex/sessions` transcripts. App updates can break it. It requires a compatible installed desktop build, a logged-in local account, Python 3.11+, and permission to control the desktop. The current implementation was exercised on macOS with the Codex local-task UI in the ChatGPT desktop app; other app builds must be checked locally. Configure the actual `.app` path rather than assuming its name. Linux CI covers isolated logic, not native desktop compatibility. No Windows/Linux desktop support is claimed.

## Behavior

- Explicit owner pairing and agent registry; no bundled personal routes or default task IDs.
- One-agent-per-group routing, sender allowlists or all-human-member access, sender identity and quoted reply context.
- Mentions, replies to the bot and `/ask`; forwarding ordinary group messages is a separate opt-in, off by default.
- Saved incoming inputs, retry backoff, native app queueing and receipt reconciliation. Ambiguous accepted input is reconciled before another click.
- Typing indicators, queued/seen/done reactions, progress updates and final replies.
- Incoming attachments and outgoing files restricted to each agent's approved folders.
- Outgoing reply modes: No, First and All. All is the compatibility default.
- Bundled Telegram and collaborative-work skills. Optional board-governance integration is disabled unless privately configured; it is not needed for normal messaging.

## Install from source

Use a dedicated project directory. Install Python 3.11+ and `uv`, then from this repository:

```sh
cd desktop-source
uv sync --locked --extra dev
cd ..
cp setup-target.example.json setup-target.json
```

Edit the ignored `setup-target.json`: enter your bot username, exact existing local conversation ID/title and actual desktop app path. Leave `file_roots` empty until its sharing scope is approved. `default_private_agent` makes untagged DMs select that registered alias; omit it to require commands/replies. Task IDs are visible in local task links. Do not create a new task just to reconnect an existing one.

Create a dedicated bot with Telegram's BotFather. Pair it using hidden token entry and the one-time private-chat link:

```sh
./desktop-source/.venv/bin/python setup_telegram.py
./desktop-source/.venv/bin/python install_telegram_skill.py
```

Pairing stores the token, exact owner ID and routing under ignored `private/`, with private permissions. Keep that directory local. Do not commit your setup target, environment files, installed skill registry, logs, attachments or state.

### Desktop coordination

All agents/users sharing the desktop must follow one coordination board. If an installed `~/.local/bin/board` owns `~/desktop-control.md`, reuse its CLI and generated view; never replace the view or take another owner's lease. The bridge derives a distinct relay identity for each installation.

If no board system exists, and you have verified nobody is using the desktop, create the bundled legacy Markdown board explicitly:

```sh
./desktop-source/.venv/bin/python init_desktop_board.py
```

This refuses to overwrite an existing board or replace an installed board CLI. Every other desktop user must also follow its claims/reservations/releases. It is cooperative coordination, not an OS security boundary. A missing or ambiguous board stops desktop input.

Browser-only mode uses the same legacy Markdown booking system. An agent can hold `DesktopBooking(owner, mode="browser-only", browser="chrome")` without occupying the full-desktop slot; the bridge explicitly uses compatible, app-bound Codex control. Same-browser owners remain exclusive. Shared desktop input still requires a short full claim. See the [Telegram skill](skills/telegram/SKILL.md#browser-only-booking-in-the-existing-desktop-system) for the API and ownership rules. No separate Board installation is required.

Background app and listener startup do not wait for the desktop board. Only operations that navigate, type or click in the app acquire a short desktop booking. For the legacy Markdown board, the bridge can retire a claim and obsolete reservations only when the kernel confirms that their timestamps precede the current macOS boot. A missed finish estimate never expires a same-boot claim. Unknown timestamps fail closed, future reservations survive, and an installed board CLI manages its own leases.

### Complete each agent's setup

Pin each registered conversation in the desktop app and keep the Pinned section visible and expanded. With project grouping, a collapsed project can hide a registered conversation from the input adapter even though the conversation is running. Do not rely on leaving only one connected agent open.

Have the connected agent read both installed skills. Record who owns the host/accounts, who may direct project work and what still requires owner approval. Group task access does not grant payment, private-account, publication or destructive-action authority.

Before declaring setup ready, choose a dedicated outgoing folder and obtain the owner's approval of its exact absolute path **and destination chat**, including visibility to every group member. Stop the listener before changing routes, then configure and inspect it:

```sh
./desktop-source/.venv/bin/python manage_chat_routes.py allow-files assistant /absolute/Project/Telegram/Outgoing
./desktop-source/.venv/bin/python manage_chat_routes.py list
```

Restart and send a genuine request from that chat. Return a harmless file in a final answer as an absolute local-file Markdown link; verify Telegram receives a downloadable attachment with the expected contents. Text delivery alone does not verify file setup. The progress helper sends text, not attachments. Then select a different conversation in the desktop app and send another genuine Telegram request to the configured agent. Verify that the bridge selects the correct conversation and that the original input is confirmed there; a saved/queued reaction alone is insufficient. Repeat for each connected agent.

### Start

Finish active work and quit the configured app normally before enabling its local connection for the first time. The launcher does not kill a running app. Run:

```sh
./desktop-source/.venv/bin/python open_desktop.py
```

It respects `private/config.toml`'s app path and debugging port, opens the normal profile, checks the endpoint and starts the paired listener in the background. On first use, select **Queue** in the desktop app's follow-up behavior setting. The bridge will wait rather than use Steer when the agent is busy. The app's existing permissions and approval prompts still apply.

The `.command` launchers are macOS conveniences. For a foreground listener, run `start_telegram_bridge.command`; stop it with `stop_telegram_bridge.command`. Do not run two listeners for one bot. An existing listener is detected using its process lock, not a stale PID file.

## Moving an existing installation

Stop the listener, then move the complete project folder, including ignored `private/` and any `installation.json` receipt. A moved editable Python environment can still point at the old source directory. Reinstall it from the new location:

```sh
cd /new/path/to/telegram-bridge/desktop-source
uv sync --locked --extra dev
cd ..
```

Update the old installation paths in `private/config.toml`: `telegram.bot_token_file`, `bridge.state_path`, and any explicit log paths. Keep the existing token, routes and delivery state. Run `./desktop-source/.venv/bin/python install_telegram_skill.py` again to repoint the installed helper registry, then start `open_desktop_for_telegram.command`. Keep `private/bridge-id.json` with the installation: it preserves the bridge identity used by existing agent requests. Older installations can recover the same identity from their `installation.json` receipt.

The launcher respects the configured app path and port. If the app is already running without that port, quit it normally after active work finishes, then run the launcher. The listener waits briefly for the task sidebar to render after the local endpoint appears.

## Routes and groups

See [Group Chat Guide](Group%20Chat%20Guide.md) for adding/removing agents, group membership policy, opt-in message visibility and migrations. Stop the listener before administration, then restart it. Configuration changes never authorize another account, folder or audience by themselves.

Use `/agents` to list only the routes available in that chat. In a configured group, use `/ask@YourBot message`, mention the bot or reply to its message. Ordinary human-to-human replies do not route by default. The owner can independently enable `reply-chains` or `all-messages` for a group.

`/replymode` reports the chat's mode. The paired owner may set `/replymode no`, `/replymode first` or `/replymode all` without restarting. No = plain messages; First = only the first outgoing response per incoming request is a reply; All = every response replies to the original. Mode does not change access or routing.

## Agent communication

[Telegram skill](skills/telegram/SKILL.md) requires agents to acknowledge substantial requests briefly, send meaningful progress/blockers/questions to the assigned Telegram chat, and return results there. Unrelated desktop work is not automatically forwarded. Telegram-origin final answers are relayed automatically; explicitly sending the same final again would duplicate it.

The installed skill helper sends a scoped progress update using the request's bridge/agent/chat/message metadata:

```sh
python3 /absolute/skills/telegram/scripts/send_update.py --bridge BRIDGE_ID --agent assistant --chat-id CHAT_ID --reply-to MESSAGE_ID --text-file /absolute/Project/Telegram/update.txt
```

`status: sent` with nonempty `sent_ids` confirms delivery. An unchanged retry is idempotent; inspect an uncertain receipt before trying again. Keep questions as ordinary text in Telegram. Interactive app-only question panels block this workflow and must not be used.

Reactions: 😴 saved/waiting; 👀 exact input confirmed in an agent turn; 👌 final response delivered. Seen is a transport receipt, not proof of understanding. The bridge owns typing indicators and reactions.

## Reliability and recovery

Connection liveness and message delivery are different. Desktop contention, an unsent draft, an interactive question, Queue/Steer settings, an incompatible app build or an interrupted local connection can delay input while the bot remains online. Preserve active work. Check the assigned conversation, native queue and saved receipt before resending an uncertain message. Never clear saved inputs or restart the app merely to force an acknowledgment.

The bridge does not promise exactly-once execution across arbitrary crashes or app changes. Unknown delivery is retained for reconciliation; legitimate duplicates can still require operator review. Native permissions and approvals must be answered through their supported interface.

### Usage-limit notifications

The bridge checks the signed-in Codex account every 60 seconds and sends usage-limit warnings to the explicitly paired owner's private Telegram DM. It includes the reported reset time when available, suppresses repeated warnings across restarts, and sends a recovery notice after the service confirms the limit has cleared. This works independently of agent generation and the desktop composer. It never sends account usage details to project groups.

The check uses the documented, read-only [`account/rateLimits/read`](https://developers.openai.com/codex/app-server#6-rate-limits-chatgpt) method through a short-lived Codex app-server process. No conversation is started and no model tokens, earned resets or purchases are used by the check. It uses the configured desktop app's bundled Codex executable, then `codex` on `PATH`; that executable must use the same signed-in account and Codex home as the desktop. You can override it with `bridge.usage_command = ["/path/to/codex", "app-server"]`.

Notifications are enabled by default when `telegram.primary_chat_id` is an explicitly configured private owner chat. Set `bridge.usage_notifications = false` to disable them, or change `bridge.usage_poll_interval_seconds` (default 60, minimum 15). The listener must be running and both services reachable. Unsupported account types, missing limits, failed checks and elapsed reset times do not imply recovery. Explicit service availability takes precedence over a rounded 100% reading; model-specific service limits can still generate a warning.

Notification state is saved in the private bridge state file. Definitely rejected transient Telegram sends retry with exponential backoff and respect `retry_after`; sends with an uncertain outcome are held for inspection instead of risking duplicate alerts. A quota recovery notice does not guarantee that an interrupted agent automatically resumes, and does not refresh a stale desktop view. Saved inputs continue through the existing delivery checks and retry rules.

### Automatic recovery after app relaunch (optional)

Set `bridge.desktop_auto_recover = true` to authorize a graceful app restart if a previously connected macOS app reappears as a different process without its remote debugging launch flag. Default **off**. The bridge checks every 15 seconds and waits 90 seconds after loss (`desktop_recovery_grace_seconds`, minimum 30). It requires all registered agents' latest transcript turns to be terminal and acquires desktop input access before rechecking and acting. Unknown or active registered work defers recovery. It does not relaunch an intentionally closed app, restart a process that still has the debugging flag, or attempt initial setup automatically.

Recovery uses the configured app/profile and a graceful native quit, never a force kill or an approval click. Native save/quit dialogs can stop recovery. Draft retention depends on the app's normal save behavior; the missing endpoint prevents inspecting current drafts, so enable this only if that tradeoff is acceptable. Unregistered chats cannot be checked for active work. One attempt per failed app PID is persisted, with at least an hour between attempts; an interrupted or failed attempt requires manual review. Owner-only notices report attempts/results. Restored connectivity is not a delivery receipt: saved inputs still require normal reconciliation and confirmation. This feature does not prove the relaunch was an update.

### Desktop approval alerts

The fixed-chat bridge checks the app's read-only sidebar status every 10 seconds and sends a short alert to the explicitly paired private owner DM when a registered local agent shows **Needs approval**. This works while another task holds desktop input access and does not require an AI turn. It does not switch chats, scroll, click, grant permissions or forward private request contents to groups. Review and answer the request in the desktop app; a Telegram reply does not approve it.

Alerts are enabled by default for an explicitly paired private owner. Configure `[bridge]` with `approval_notifications = false` to disable them or `approval_poll_interval_seconds = 15` to change the interval (minimum 5 seconds). Restart the listener after changes. One alert is sent per continuously observed approval wait, with state saved across restarts. The detector must observe that chat leave the approval state before it can alert again. Safe delivery failures retry with exponential backoff; ambiguous sends are held to avoid duplicate alerts.

**Detection limits:** the app must be running with its local connection available, and the chat must be present in the rendered sidebar. Pin important chats and leave the sidebar open. Hidden, collapsed or virtualized-away rows are unknown, not resolved. The generic badge does not identify which permission or app is requested, and macOS privacy dialogs that do not produce a Codex approval badge are not detected. An approval that appears and disappears entirely between polls may be missed. This is a best-effort notification, not a complete OS permission monitor.

### Scheduled usage reports (optional, off by default)

Daily reports show the signed-in shared Codex account's weekly quota used, average daily usage and reported reset time with a days/hours countdown. Average daily usage is the percentage points of that quota consumed divided by elapsed 24-hour days since the reported window began (`resetsAt - windowDurationMins * 60`), not a previous-day delta or a division by seven. The average line is hidden during the first 24 elapsed hours after a reset, and appears at the 24-hour mark. A bold trend line compares cumulative weekly usage with `100 / 7 × elapsed days` (including fractional days). The inclusive on-track band is baseline minus 10 percentage points through baseline plus 5 percentage points; below it is low usage 🔵, above it is high usage 🔴, and within it is on track ✅. Trend is unavailable when weekly timing or usage is missing, stale or inconsistent. Missing or inconsistent window timing is shown as unavailable. The weekly quota is preferred; if absent, an available shorter window is clearly labelled. They do not attribute consumption to individual agents or machines. Reports go only to the explicitly paired private owner DM (`telegram.primary_chat_id`), never a group or an inferred first chat. They use read-only account checks and do not run an AI turn, redeem reset credits or buy anything.

Configure these settings inside the existing `[bridge]` section of your private config:

```toml
usage_reports_enabled = true
usage_reports_time = "09:00"             # 24-hour local time
usage_reports_timezone = "Europe/London" # IANA timezone; default UTC
usage_reports_days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
```

Use a subset of days for a weekly or weekday schedule. Restart the listener after changing config. The default is **disabled**, independently of usage-limit alerts. While enabled, the running listener checks the schedule at `usage_poll_interval_seconds` intervals (default 60). If it starts after the scheduled time, it sends one current-day catch-up report, not a backlog of missed days. A skipped daylight-saving time runs at the first available later check; a repeated hour does not duplicate that day's report. Keep this Mac awake and the listener running for timely delivery.

Missing or failed usage checks are reported as unavailable, never as zero usage. Safe send failures retry with exponential backoff; ambiguous sends are held to prevent duplicates. A report left pending beyond its calendar day expires. Delivery state survives restarts; changing the time during a day does not send a second report for that date. Set `usage_reports_enabled = false` to stop reports.


### Compressed local transcripts

The reply tracker supports both active `.jsonl` transcripts and compressed `.jsonl.zst` archives created by newer desktop builds. It verifies the registered chat identity, keeps only a private bounded tail cache, and switches back to the live transcript when the app restores it. It does not expand or modify files in the Codex session directory. Upgrade the Python dependencies with the source update so the `zstandard` reader is installed.

### Desktop input connection offline

If the desktop app is reopened without its local debugging endpoint, Telegram messages can still be received but cannot be submitted. The listener stays online, saves inputs, and sends one explicit offline notice for the waiting message instead of treating the outage as an agent delay. After saving drafts and finishing active work, quit the desktop app normally and reopen it through `open_desktop_for_telegram.command`. Saved inputs retry automatically; uncertain submissions remain in reconciliation and are never blindly resent. The bridge does not quit the app or change profiles automatically.

### Agent missing from the desktop sidebar

The input adapter selects registered tasks through their visible sidebar entries. A collapsed, filtered or otherwise unrendered task can prevent delivery while Telegram and the desktop connection remain online. The bridge keeps the message, sends one specific notice, and waits 60 seconds between selection retries without counting them as failed sends. Open the assigned agent or make its sidebar entry visible. Previously uncertain submissions remain in reconciliation; opening the task does not authorize a duplicate send.

### Delivery after a usage quota reset

The desktop can retain an old out-of-usage banner after the account's quota has reset. In that state, Send or Queue stays disabled and the bridge keeps the message saved for retry. A running listener and repeated retries alone do not establish that the desktop can accept input.

Confirm that account usage is available again, stop only the bridge listener, and preserve any unsent drafts before refreshing the desktop app view. If a normal app restart is needed, finish active work first and reopen it through `open_desktop_for_telegram.command` to retain the local connection port. Verify the registered conversation and its draft after refresh, then restart the listener. Its saved queue will reconcile accepted messages and retry the unsent draft; check the actual receipt instead of resending the Telegram message. Refreshing the view does not redeem a usage-reset credit or buy additional credits.

## Security and limitations

See [SECURITY.md](SECURITY.md). The local debugging endpoint must stay on loopback; do not expose it to a LAN or the internet. A process with access to it can control the logged-in desktop app. The bridge also reads registered local transcripts, so its OS account needs only the access you intend to grant.

Chat routing and file-root checks are not isolation of the model's other tools. Agents running under one macOS account may still access shared accounts/files. Use separate OS users or scoped accounts/tools for stronger isolation. Skills describe approval behavior; they do not implement a payment/data firewall.

Treat logs, diagnostics, state, screenshots and attachments as sensitive. Do not post raw support bundles. Defaults suppress HTTP request logs and use WARNING protocol logging during pairing; enabling debug logging can expose message contents. Only one agent's approved final file links are eligible for its configured chat; do not broaden roots to work around a failed upload.

## Development

```sh
cd desktop-source
uv sync --locked --extra dev
uv run --no-sync pytest
cd ..
python3 tools/check_release.py
```

Normal tests use temporary fixtures/mocked APIs. They do not contact Telegram or control the real desktop. `tests/e2e/` retains an opt-in development harness; it is not evidence that a new app build or clean macOS account has passed a native end-to-end test. Run any live test only with a dedicated account/bot, approved folders and an exclusive desktop claim.

The repository includes source-level credential checks in CI. They are a guard, not a guarantee: review every release tree/artifact and keep runtime data outside Git.

## Attribution

Derived from [toolittlecakes/codex-telegram-bridge](https://github.com/toolittlecakes/codex-telegram-bridge), with desktop adaptation and local routing/reliability/skill work. Both MIT license copies are retained. This is a community project and is not affiliated with or supported by OpenAI or Telegram. Fresh publication history intentionally excludes private installation history; the retained upstream license and attribution still apply.
