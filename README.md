# agent-mobile-control

[![80-second intro video: agent-mobile-control](docs/promo-cover.jpg)](https://youtu.be/P8xIAvLL5dg)

▶ [Watch the 80-second intro on YouTube](https://youtu.be/P8xIAvLL5dg) (no narration; on-screen text in Traditional Chinese)

A self-hosted, mobile-friendly web UI for driving your local coding agents like a chat app. Each chat room is one agent session, and opening a room resumes that conversation. Typical setup: run it on your desktop/workstation, reach it from your phone over [Tailscale](https://tailscale.com/) or another private VPN.

Supported engines:

| Engine | Type | Status |
|---|---|---|
| [Claude Code](https://docs.anthropic.com/en/docs/claude-code) | local agent (reads/writes files, runs commands) | tested |
| [Codex](https://developers.openai.com/codex/cli) | local agent (reads/writes files, runs commands) | tested |
| Grok / Gemini / ChatGPT / DeepSeek / OpenRouter | chat only, via OpenAI-compatible API | **wired up but never exercised — see Limitations** |

Rooms for Claude Code and Codex read the transcripts those tools already write on disk, so your phone and your desktop see the same conversation.

## Security warning — read this before you run it

This tool can hand an AI agent full control of your computer. The defaults are deliberately locked down; **you** decide how far to open them.

**Defaults out of the box:** binds to `127.0.0.1` only (nothing else on your network can reach it), the agent runs in `plan` mode (read-only — it can look and talk, never change anything), and `GET /api/file` can only read the folder this app uploads into. In that state it is roughly as dangerous as a local text editor.

Everything below is about what happens when you loosen those.

1. **Private network only, never the public internet.** Setting `bind_tailscale` puts the server on your tailnet. That is fine for a VPN only you are on. Do not port-forward it, do not give it a public IP, do not run it on a cloud box with an open port, and do not put it behind Tailscale **Funnel** (Funnel publishes to the whole internet; plain `tailscale serve` stays inside your tailnet). Treat "someone can reach this port" as equivalent to "someone is sitting at your keyboard."
2. **Authentication is opt-in, and you should turn it on the moment you leave loopback.** Set `auth_token` in `config.json` (or the `CLAUDE_CHAT_TOKEN` environment variable). Requests from `127.0.0.1` skip the check. A browser opening the app from anywhere else is sent to a login page (any other request without the token gets a 401): paste the token once and an HttpOnly cookie remembers that browser for a year (scripts can send an `X-Auth-Token` header instead; the token is never accepted in a URL, where it would end up in history and logs). With no token set and `bind_tailscale` on, anyone who can reach the port has full access — they can read your history, send messages as you, and get the agent to run commands. Also note: behind a reverse proxy every request arrives from `127.0.0.1`. The server trusts the `X-Forwarded-For` header from loopback only, which is what `tailscale serve` sends, so Serve keeps the check working; a proxy that does not send that header makes every visitor look local and lets them all through. Don't put this behind one.
3. **`auto` mode lets the agent act without asking.** In that mode Claude Code runs with `--dangerously-skip-permissions` and Codex with `--dangerously-bypass-approvals-and-sandbox`, so the agent reads files, writes files, and executes shell commands with no prompt. That is what makes "control your computer from your phone" actually work, and it is also how a malicious or careless message does real damage. The alternatives, selectable per room in the in-app Settings sheet: **`edits`** maps to Claude Code's `acceptEdits`, which auto-approves file edits and — per Anthropic's documentation — some filesystem commands too, so it is *not* a guarantee that nothing executes; **`ask`** shows every command / edit / fetch on the phone as an allow-or-deny card before it runs (see "Permission cards"); **`plan`** is genuinely read-only, and is the default. Unknown mode values are rejected outright rather than falling back to something permissive.
4. **`/api/file` and `/api/upload` are only as safe as the folders you expose.** By default `/api/file` serves nothing but this app's own `uploads/` folder. Turning on `allow_home_reads` exposes your **entire home directory** to anyone who can reach the server — including `~/.claude/.credentials.json`, SSH keys, and every private document under it. That is a convenience trade-off, not a safe default; enable it only on a network where you are the only participant. HTML, SVG, XML and JavaScript are always sent as downloads rather than rendered, so a file the agent generated cannot execute as a page inside this app's origin.

If any of this is unacceptable for your situation, don't run this tool — it was built for a single trusted user on a single trusted private network.

## Screenshot

*(Add screenshots here, e.g. `docs/screenshot-list.png` for the chat list and `docs/screenshot-chat.png` for a conversation.)*

## Requirements

- **Windows.** The server currently relies on a few Windows-specific APIs (`ctypes.windll` for process-liveness checks, `taskkill` to stop a run, `CREATE_NO_WINDOW`, and an auto-detected Tailscale executable path). See [Limitations](#limitations) for what porting to macOS/Linux would involve.
- **Python 3.10+** (tested on 3.11).
- **Node.js + the Claude Code CLI**, installed and already logged in — i.e. running `claude` from a terminal works. That login expires roughly every four weeks; set up the 1-year token once so your phone doesn't break when it does — see [Login expiry and the 1-year token](#login-expiry-and-the-1-year-token).
- **Tailscale on both the computer and the phone**, signed in to the same account, if you want to use it from your phone (which is the point of the tool). It is free for personal use. Without it the server only binds to `127.0.0.1` and you can only try it in a browser on the same machine. Setup is in [Phone setup (Tailscale)](#phone-setup-tailscale).

## Installation

```bat
git clone <this-repo-url> agent-mobile-control
cd agent-mobile-control
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Regenerating the app icons is optional — the repo already ships with `static/icon-*.png` — but if you want to change the look (Pillow comes from `requirements-dev.txt`, together with the lint and test tools):

```bat
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python make_icon.py
```

## Phone setup (Tailscale)

Out of the box the server only listens on `127.0.0.1`, so a phone cannot reach it. These five steps open it to your phone and nothing else. Do them once.

1. **Install Tailscale on the computer** that runs the server ([tailscale.com/download](https://tailscale.com/download)) and sign in.
2. **Install the Tailscale app on your phone** (App Store or Google Play) and sign in with **the same account**. Both devices should now show up in the app's device list. Leave Tailscale connected on the phone whenever you want to use this tool.
3. **Create your config file.** In the repo folder:

   ```bat
   copy config.example.json config.json
   .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(18))"
   ```

   The second command prints a random 24-character passcode. Open `config.json` and set two keys:

   ```json
   "bind_tailscale": true,
   "auth_token": "<the passcode you just generated>",
   ```

   `bind_tailscale` is what lets the phone in; leave it `false` and only the computer itself can connect. `auth_token` is what keeps everyone else on your tailnet out; never turn on the first without the second. The server logs a warning at startup if the passcode is shorter than 16 characters.
4. **Start (or restart) the server**: double-click `start-server.cmd`, or `restart-server.cmd` if it was already running. `config.json` is only read at startup.
5. **Open it on the phone.** On the computer, run `tailscale ip -4` to get its address (it looks like `100.x.y.z`). On the phone, open `http://100.x.y.z:8899`. You get a login page: paste the passcode once and that phone is remembered for a year. Then, on iPhone Safari, Share → Add to Home Screen.

Things that trip people up:

- **`http://`, not `https://`.** That is expected: traffic between your devices is already encrypted by Tailscale.
- **Tailscale has to be running on the computer when the server starts.** The server waits up to two minutes for a Tailscale address, then gives up and listens on `127.0.0.1` only (the log says so). Start Tailscale, then run `restart-server.cmd`.
- **Using the machine name instead of the IP** (`http://my-pc:8899`, or a `*.ts.net` name through `tailscale serve`) needs that name listed in `extra_hosts` in `config.json`, e.g. `"extra_hosts": ["my-pc", "my-pc.tailnet-name.ts.net"]`. Otherwise the server answers 400: it only accepts requests addressed to names it knows, which is what stops a malicious web page from talking to it through your browser.
- **The agent can only read at first.** The default mode is `plan`. Pick another mode per room in the in-app Settings sheet once you have read security warning 3.
- **No logout button.** To sign every device out, change `auth_token` and restart the server.

## Usage

**Start the server:**

```bat
.venv\Scripts\pythonw.exe server.py
```

or just double-click `start-server.cmd` (starts it hidden, in the background).

**Open it:**

- Locally: `http://127.0.0.1:8899`
- From your phone, over Tailscale: `http://<your-tailscale-ip>:8899`. This only works after [Phone setup (Tailscale)](#phone-setup-tailscale); a fresh clone listens on `127.0.0.1` only.

On iPhone Safari: Share → Add to Home Screen, and it behaves like a standalone app (icon, no browser chrome), backed by the included `manifest.webmanifest`.

**Keep it running:**

- The included `start-server.cmd` is the simplest way to start it manually.
- For "always on," register it as a Windows scheduled task (or any process supervisor you prefer) that runs `pythonw.exe server.py` at logon.
- To restart: double-click `restart-server.cmd`. It kills only the `pythonw.exe` whose command line points at this folder (not "whatever is listening on 8899" — that once took out an unrelated service), starts it again, and prints the new process's start time. Look at that time: a health-check 200 alone proves nothing, because a stale process answers 200 too. It refuses to restart while a desktop permission or question card is still being polled by its hook (the restart would kill the hook: the desktop dialog keeps waiting while the phone card vanishes); answer the cards first, or run `restart-server.cmd force`. Double-clicked, it waits for a key so you can read the result; run from a script or a background shell, it exits on its own instead of hanging. If you registered a scheduled task, re-trigger that instead.
- Logs are written to `logs\server.log` (rotated at 5 MB, three old files kept); when the server runs hidden under `pythonw` (which is what `start-server.cmd` does), anything a library prints goes to `logs\stderr.log`.
- Starting it twice is harmless once the first copy is listening: the second one sees it and exits. The exception is the startup wait for Tailscale (up to two minutes, only when `bind_tailscale` is on and Tailscale is not connected yet): the server is not listening during that wait, so don't start another copy, and `restart-server.cmd` can report `health FAILED` even though the server comes up a moment later. `restart-server.cmd` exits with 0 when the health check passes, 1 when it fails, 2 when it refused to restart.

**Chat rooms:**

The chat list is simply every `~/.claude/projects/*/*.jsonl` file Claude Code has already written to disk, sorted by last activity. Opening a room resumes that session (`claude -p --resume <session-id>`); tapping "+" starts a brand-new session in a project folder you pick.

**Archive & delete:**

Swipe left on a room (or long-press / right-click) to reveal **Archive** and **Delete**.

- *Archive* just hides it from the list — the transcript file is untouched. The mark is stored in `web-archive.json` (created automatically, gitignored). "Show all" in Settings brings archived rooms back into view.
- *Delete* moves the transcript into a local `trash\` folder (created automatically) instead of destroying it. To restore, move the file back into `~\.claude\projects\<project-slug>\`. A room that's currently running a message can't be deleted.

**File preview:**

Files the agent hands over with the desktop app's SendUserFile tool are shown too (the tool call is turned into a text line with the caption and the full paths). Windows-style file paths that show up in a reply (e.g. `C:\Users\you\Desktop\screenshot.png`) are automatically turned into inline previews — images render inline, video and audio get a player. Anything that a browser could execute as a page (HTML, SVG, XML, JS) is always sent as a download instead, so a file the agent generated can't run as script inside this app's origin.

Tapping a file never navigates away from the app. That matters once you add it to the Home Screen: a standalone web app has no browser chrome, so a plain link to `/api/file` would replace the whole app with the file and leave you no way back. Instead:

- **Images** open in a full-screen viewer: close with ✕, by tapping the dark background, or by swiping down; tap the image to toggle actual size (the page disables pinch-zoom, so this is how you read a screenshot).
- **Other files** open in a viewer sheet with a title bar and ✕: `.md` is rendered with the chat's own Markdown renderer, `.txt`/`.csv`/`.json` as monospaced text (JSON pretty-printed, capped at the first million characters), `.pdf` in an iframe, video/audio in a player. `.html` is shown in an `<iframe sandbox>` with no `allow-scripts` and no `allow-same-origin`, so you see the layout but nothing in it runs and it cannot reach the app.
- Opening a viewer pushes a history entry, so any back action (the ‹ button, the system edge-swipe, Android's back button) closes the viewer first and only a second back leaves the conversation.

**Swipe back:** in a conversation, swipe right anywhere to return to the list. The screen follows your finger; past a third of the width or a quick flick it leaves, otherwise it springs back. It stays out of the way inside horizontally scrollable blocks (wide code, tables), text fields, media players, and while a viewer is open. The browser's own overscroll-to-go-back is disabled (`overscroll-behavior-x: none`) so it can't fire while you scroll a code block sideways.

This is served by `GET /api/file?path=...`, which only reads from an allow-list:

- **By default the allow-list contains exactly one folder: this app's own `uploads/`.** Nothing else on your disk is reachable through this endpoint.
- To allow more folders, add absolute paths to `extra_file_roots` in `config.json`.
- Setting `allow_home_reads: true` adds your entire home directory. That is convenient — the agent can show you anything it produced anywhere — but it also exposes `~/.claude/.credentials.json`, SSH keys, and every private document under your home folder to whoever can reach the server. Only do this on a network where you are the only participant.

**Background tasks:** commands the agent runs in the background (`run_in_background`, or a command that hit its time limit and was moved there), background subagents and workflows used to be invisible from the phone — the room just looked stuck. While a Claude room is open the phone now polls `GET /api/bg/{slug}/{sid}` every 5 seconds and, whenever there is something to show, puts a status bar under the context bar: "⏳ 2 background tasks running". If the quietest of them has produced no output for more than two minutes the bar turns orange and says for how long — usually the answer to "why is it stuck". Tap it for the list: kind (command / subagent / workflow), label, running time, time since it last showed signs of life, the last 8 lines of a command's output (a subagent shows its last 5 actions), and the completion notice for finished ones, which stay listed for 6 hours. Detection reads the transcript incrementally and is deliberately strict about two things that produced false positives: a start message only counts at the very beginning of a tool result (the same text merely quoted inside some other command's output does not), and a task is only reported as *running* if it was started after the process that is currently alive for that session — a background task dies with the process that started it and leaves no notice, so anything older is shown as *unknown*. Output files named in the transcript are read only from Claude Code's own temp task directory (workflow transcripts only from under `~/.claude/projects`), so a tampered tool result cannot make the server hand your phone an arbitrary file.

**Sending images and documents to Claude:**

Tap "+" next to the composer to attach a photo (camera or library) or a document, multiple at once. It uploads to a local `uploads\` folder (created automatically) and the message text gets a `[phone photo, please use Read to view: <path>]` (or `[phone file, please use Read to read: <path>]`) note appended so Claude knows to look at it. Accepts png/jpg/gif/webp and pdf/txt/md/csv/json (magic bytes are checked), 25 MB max per file.

**Rename & full-text search:**

- Long-press a room → **Rename**. Stored in `web-titles.json` (gitignored); clear the name to fall back to the original title.
- Type two or more characters in the search box and, besides matching titles, the server searches the *content* of every visible conversation (`GET /api/search?q=`, last 1.5 MB of each transcript). Matching rooms show the hit as their preview line, prefixed with 「找到：」 ("found:"). The workbench has the same search box: it looks across all three tabs at once, tags every hit with the tab it lives in, and clearing it puts you back on the tab you were on.

**Appearance & per-room settings:**

- Theme: Settings → Appearance (Auto / Light / Dark). All colors are CSS custom properties in `static/style.css` (`:root` for dark, `html[data-theme="light"]` for light).
- Each room has its own model/effort override (top-right pill button in a conversation), stored in `localStorage`; "Default" falls back to the global choice in Settings. For a room the desktop app has open, the same sheet switches the *desktop session's* model/effort instead — see "Switching the model or effort of a desktop-open session" below. While the session is open on the computer, the button and the sheet light up what the desktop is actually using (taken from the last reply in the transcript; right after a switch from the phone, before the desktop has replied again, they show what the phone switched to).
- Sending: the arrow button sends. Enter on the phone keyboard is a newline (the key is labelled as such, `enterkeyhint="enter"`); on a computer Ctrl/Cmd+Enter sends. Tapping the arrow never takes focus away from the text box, so the keyboard stays up and an unfinished IME composition (Zhuyin, Pinyin, kana) is sent in the same tap instead of being eaten by it.
- The model picker offers every model the current Claude Code CLI accepts as `--model` (Fable 5.2/5.1/5, Opus 5.5/5/4.8/4.7/4.6, Sonnet 5/4.6, Haiku 4.5). The list lives in exactly one place — `MODEL_LIST` at the top of `static/js/state.js` (labels plus the one-line plain-language description shown in Settings) — and the short key → full model ID map is `MODELS` in `claude_chat/config.py`; change both when a new model ships. The descriptions are in Traditional Chinese; edit them to taste.
- Voice input: the microphone button uses the Web Speech API; unsupported browsers get a hint to use the keyboard's built-in dictation key instead.
- Usage panel (Settings → "plan limits & usage", collapsed by default): the top half shows your Anthropic plan limits (5-hour / weekly, same source as the desktop app's OAuth usage API, using the local `~/.claude/.credentials.json` token, cached 60s); the bottom half is real token usage computed by scanning your local `.jsonl` transcripts (today / last 7 days, deduplicated by request ID, includes scheduled/subagent runs).
- Context bar at the top of a conversation shows current context usage for that session (turns orange above 70%, red above 85%), estimated from the model name and the last reported token usage.

**Notes:**

- Don't type into the same session from your desktop Claude Code and this phone UI at the same time — the list shows a "desktop open" tag as a reminder.
- Locking your phone doesn't interrupt anything — the run keeps going on the server; reopen the room later to see the result.
- One room can only run one message at a time; the whole server allows at most 4 concurrent runs (`MAX_CONCURRENT_RUNS` in `claude_chat/config.py`).
- For an `https://` URL instead of `http://`, enable Tailscale **Serve** on your tailnet, run `tailscale serve --bg 8899` and add the machine's `*.ts.net` name to `extra_hosts` — optional, and it does not change who can reach the server (Serve stays inside your tailnet). Do not use Tailscale **Funnel**, which would publish it to the open internet.

### Two-way sync with the Claude Code desktop app

If the Claude desktop app is installed on the server machine, the room list lines up with it in both directions. None of this is documented by Anthropic — it was worked out from the app bundle (version 1.40609.1) and verified by hand, so a future desktop release may break it; everything degrades to "no desktop app" behaviour when it does.

**Desktop → phone (automatic, live).** The desktop app keeps one JSON file per session under `%APPDATA%\Claude\claude-code-sessions\<account>\<org>\local_<id>.json`; its `cliSessionId` is the `.jsonl` file name in `~/.claude/projects`. The server reads those files (5-second cache) for titles, archive state and project paths, so archiving or renaming a session on the desktop shows up on the phone a few seconds later. The IndexedDB copy is never touched.

- **Names.** The `custom-title` at the top of a transcript is the name the session was *opened* with; a rename on the desktop is only appended further down, so the server follows the registry file instead whenever it says `titleSource: "user"` (you renamed it there). Renaming a room on the phone can't be written back to the desktop (a running app neither reads an externally edited registry file nor keeps the edit), so the phone name is stored in `web-titles.json` together with the desktop name at that moment, and the last rename wins: if the desktop name later changes, the room switches back to it.
- **Forks and side sessions.** Desktop sessions forked from another one (`forkedFromSessionId`, or `spawnedFrom` with `userFork`) or spawned as a side task (`spawnedFrom`) are listed directly under their parent on both the workbench and the Activity list, indented, with a first line that says where they came from (「↳ 分支自「…」」 for a branch, 「↳ 子任務自「…」」 for a sub-task). If the parent isn't in the list (archived, or on another tab) the child keeps its own place; when the parent is on another workbench tab the line says which one, and tapping it opens the parent. A parent carries a small tag with the number of sessions that came off it (branches and sub-tasks together). Branches and sub-tasks always show when they started; so do cards that share both project and name within one list (a scheduled job that runs daily, for example).
- **`/clear` in a desktop session** starts a new transcript, and the registry file then points only at the new one. The server remembers every transcript → desktop-session pair it has seen in `desktop-gens.json` (gitignored), so the segment before the `/clear` is folded into the same room under the same name instead of turning up as a separate room titled with its first message.

**Phone → desktop (`claude://` deep link).** Sessions started from the phone don't exist in the desktop app's list. The desktop app registers the `claude://` URL scheme, and `claude://resume?session=<cli-session-id>` imports an on-disk transcript into its list — same file, nothing copied, and both sides keep appending to it afterwards. (This is what the CLI's `/desktop` command uses too.)

- Settings → **Sync to desktop app**: `auto` (a new phone-started room is imported as soon as its first turn finishes; the desktop app switches to that session once), `manual`, or `off`. Stored as `desktop_sync` in `config.json`.
- Long-press a room or a workbench card → **Open in desktop app**, or tap the screen icon at the top right of a conversation (shown for Claude rooms when the desktop app is installed and sync is not `off`): imports it if needed, otherwise just switches the desktop app to it via `claude://code/continue?session=local_<id>`. Re-importing the same session does not create a duplicate.
- Rooms started from the phone that the desktop hasn't registered yet carry a "phone only" tag.
- Caveats seen in practice: the imported session has no title on the desktop side until you name it there; opening it on the desktop spawns a CLI process, so the phone shows the "desktop open" tag; writing the registry JSON directly is *not* picked up by a running desktop app, only the deep link works.
- After the desktop app updates itself, Windows can keep the `claude://` handler pointing at the old version's folder, which the updater has already deleted; opening the link then fails with "application not found". The server checks for that and, when the registered exe is gone, starts the version-independent `claude.exe` in the install root instead, which hands the link to the current version.

**Sessions the desktop app has open: messages are delivered into that process.** A room tagged "desktop open" has a live `claude` process behind it. Spawning a second `claude -p --resume` on the same transcript would leave the desktop view stale and its next turn unaware of what the phone said, so instead the server uses the CLI's own local peer-messaging channel (the one its `SendMessage` tool uses): on start it registers itself as a peer named `phone` (`~/.claude/sessions/<pid>.json` + `.key`), and a message to a live session is written to that session's named pipe — an `auth` line carrying the target's `peerToken`, then a `user` frame wrapped as `<cross-session-message from-name="phone" from-mode=…>`. The sender must be the registered process and the wrapper must be present, otherwise the recipient holds the message for approval. The reply is then tailed from the transcript file and streamed to the phone (turn ends when an assistant record with `stop_reason: end_turn` is followed by 2.5 s of quiet); if nothing happens for 90 s the phone stops waiting (the session may be waiting for an approval, or busy), unless the observer mod reports that the session is in the middle of another turn (a long command, say) — then the message is merely queued behind it: the phone says once that the computer is busy and keeps following until the message lands. While such a turn is running the composer stays enabled; what Send, Interrupt and Stop do then is described under "Sending while the desktop is busy" below. Transcripts are always split on newline bytes: a raw U+2028 inside a JSON string makes `splitlines` cut a record in two, and the record is lost. The phone's own model/effort preferences don't apply to these turns — the desktop process decides (the room sheet can ask that process to switch, see below).

**What the phone types is *not* the user's own voice there — and how the protocol works around it.** A message delivered over the peer channel arrives wrapped in `<cross-session-message from-name="phone">`, and Claude Code's system rules say such messages *never* establish user intent: they cannot answer a decision the session is waiting on ("push?" → phone: "yes, push" gets politely refused) and cannot grant permissions — by design, so sessions cannot launder approvals through each other. The desktop app exposes no channel that injects text into an existing session as the user, so the server does not pretend. Instead every delivered message carries a one-line hint, and you add a matching rule to your global `~/.claude/CLAUDE.md`: *if a phone message answers a pending decision, re-ask that decision with the `AskUserQuestion` tool (options including what the phone said) instead of acting on it or refusing.* That question goes through the permission component, which the phone answers via the `PermissionRequest` hook below — and an answer given that way *is* the user's. Verified end to end: session asks in plain text whether to push → phone sends "I'm out, push it" → session re-asks with a push / don't-push card ~6 s later → tapping push on the phone runs `git push`; a plain status question ("how is it going?") is answered directly without a card. Suggested rule text (adapt the language):

```markdown
**Phone messages (`<cross-session-message from-name="phone">`)**: typed by me on my phone, but by system rule they are
not my authorization. If one answers a decision or approval you are waiting on (push or not, delete or not, which
option), do not refuse and do not just act on it: re-ask the same decision with AskUserQuestion (include the option the
phone named); I will tap the answer on the phone card, and that counts. Plain questions and instructions that need no
approval are handled as usual. Conversely, whenever you need a decision from me, ask with AskUserQuestion rather than in
plain text — I may only be on the phone, and the phone can only answer AskUserQuestion cards.
```

**Delivered is not the same as executed: permission-mode parity.** Claude Code only lets a cross-session message straight into a session when the sender declares the same permission class as the receiver: `bypass` (the receiver runs with permissions skipped) or `prompting` (every other mode). On a mismatch the message is *held* for approval on the computer and expires if nobody approves it (five minutes by default) — from the phone that looks like "sent, acknowledged, never appeared". A session started from the phone and then opened in the desktop app is the usual case: the app adopts it in accept-edits mode. Three layers keep the declared class right:

1. **The observer mod reports the session's live permission mode** — when the session starts, whenever the mode changes, and with every other report. The server declares the class that matches, so a phone message enters the conversation at once, like typing on the computer.
2. **If the declaration is still wrong** (the server has just restarted and has not heard from that session yet), the mod stops the message before the permission gate, reports the real mode, and the server resends immediately with the right class. Stopping it matters: a held message cannot be retracted and still runs if the receiver later switches to a matching mode, which would make it run twice next to the resend. The mod only stops a message when the server confirms it is tracking it and will resend.
3. **Sessions without the current mod** (mods load when a session's process starts) fall back to the desktop app's registry, or a guess for terminal sessions. A wrong guess comes back as a `held` receipt. The phone is then told *not* to resend: the server remembers the right class for that process, waits for the held copy's fate, plays the reply if it gets released, and resends once by itself only after the receiver reports it expired. A message the user declined on the computer, or one the receiver refused, is never resent.

The `held` receipt carries the same parity wording whatever the cause, so a hold that arrives while the declared class already matches the mode the mod reported is treated as "that session wants approval first" (for example a setting that holds all inbound messages): the phone says so and nothing is resent. Interjections and Stop go through the same checks. As a last resort, a message that was acknowledged while the transcript did not grow at all and no receipt came back is reported as not executed instead of promising the result will show up later.

**Switching the model or effort of a desktop-open session.** A desktop session's model belongs to its own process: the peer channel has no control frame for it, and a `/model …` sent as a message is not treated as a command. With the observer mod installed (below), picking a model or effort in the room sheet of a "desktop open" room does it for real: the server creates a one-time ticket (in memory), sends the session a message whose whole body is `<cc-control id="…"/>`, and the mod inside that session swallows the message (the model never sees it, so it costs nothing and works even when the session is out of quota), claims the ticket from `POST /api/control/claim` (loopback only; right ticket, right session, once), runs `/model` or `/effort` on your behalf — nothing else is allowed — and reports what the command printed to `POST /api/control/result`. The phone records the choice only when the command actually reported `Set …`, or when the mod confirmed it took the command while the session is mid-turn: then the command is queued behind the current turn, the choice lights up right away and the note says it applies once that turn finishes. Anything else leaves the buttons as they were and shows why.

- It only works for desktop sessions started *after* the mod file was last changed (the server compares the process start time with the file's mtime): an older process has the old mod loaded, which would let the ticket message through to the model as if you had typed it. The sheet explains this instead of sending.
- The lit button shows what the desktop session is actually using, read from its transcript (see "What the desktop session is on right now" below); if that is a model the phone's picker does not offer, the pill shows its name and no button is lit.
- Seen in practice: the model name shown in the desktop app's own UI does not follow the change, and if the desktop app restarts that session's process it goes back to whatever the app has on record.
- Permission mode is deliberately not offered: raising it from another session is exactly what the desktop app requires a click on the computer for.

**What the desktop session is on right now (model, effort, mode, open or not, running or not).** The desktop decides the model and effort; the phone shows them. While the session is open on the computer the top-right pill shows the model it is actually using, and a small line under the room title shows the rest, e.g. 「● 多想·接受編輯」: the dot means "open on the computer", followed by the thinking effort and the permission mode. Sources: the model is `message.model` of the last assistant record in the transcript and the effort is that record's `effort` (left out when the record has none); the permission mode comes from, in order, what the observer mod last reported (same process only), the `permissionMode` of the latest user record in the transcript, then the desktop app's registry. Subagent records are ignored. Right after a switch from the phone, before the desktop has replied again, the phone's choice is shown; once the desktop has replied with a model the phone's picker does not list, the pill shows that model's real name and no button in the sheet is lit. A session that has been on the computer but is not open there now just says 「電腦上沒開著」 ("not open on the computer"); a room started from the phone that the desktop has never opened shows no such line. The permission mode is display only, and a mode the phone does not recognise is not shown.

**"Running" has exactly one definition: `peer.desk_activity`.** The dot in the list, the workbench, the room's "desktop working…" line, whether a send is shown as queued (`/api/send` returns `queued`), whether the Stop button appears while you are only watching (`/api/tail` returns `can_stop`) and the delivery tracker's "the computer is busy" all ask it. The rule: if this process's mod says a turn is running, believe it. "Not running" is believed only when both of these hold: this process has reported a turn starting or ending (a mode or arrival report alone does not count — the server may have been restarted in the middle of a turn), and it has the current mod loaded, the one that understands stop tickets (the older one reported a finished subagent as the whole session going idle). When the report cannot be trusted, the display (dot, status line) falls back to "the transcript was written to within the last 15 seconds" — compaction and background notices touch the file too, so this is only a fallback — while queueing and the Stop button treat the state as unknown (no "queued", no Stop button). A report from a process that has exited or been replaced does not count.

**Sending while the desktop is busy: queue, interrupt, stop.** The same three choices the desktop app gives you.

- **Send = queue** (a pipe user frame with `priority: "next"`): the computer handles the message when its current turn is done, or between two tool calls. The phone's run stays open until every queued message has a known fate; the server reports "landed" (a `queued` event on the stream) when the message's id shows up in the transcript. When two or more messages are queued into the same next turn the engine merges them into one user record that keeps only the first message's id (the others survive as `origin.members[].body`), so those are matched by their text; messages absorbed between two tool calls each get their own `queued_command` attachment record with their own id. Queueing does not touch the end-of-turn mark of the turn in progress (interrupting does). If you leave the room or reload while a message is queued, the history response lists the messages that have not landed yet (`run.waiting`) and the phone draws them as queued again; a landing notice also carries the message text, so a bubble that is missing from the screen is redrawn from it.
- The **first message sent while the computer is busy** (`/api/send` returns `queued: "main"`) waits the same way: until it lands, another turn's `end_turn` does not end the phone's run. After writing `end_turn` the desktop still runs its Stop hooks before it picks the message up; that wrap-up regularly takes several seconds, and the old 2.5 s rule gave up too early. The upper bound is unchanged: once the transcript has been quiet for 90 s the server asks the mod — still running means keep waiting; idle with the message nowhere to be found, or a mod that cannot be trusted, means say so on that bubble and finish. A first message that is held for approval is not "queued" and gets the explanation described under permission-mode parity.
- While messages are still waiting, every pass first checks whether the desktop process still exists. If it is gone they can no longer run: the bubble says 「電腦那邊的對話已經關了，這句沒有執行。重開對話後再送一次。」 ("the session on the computer was closed, so this did not run; reopen it and send again"), the event carries `unrun`, and the run ends — instead of the vaguer "it may still show up later, do not resend yet". Liveness (`procs._pid_alive`) looks at the exit code: on Windows a process that has exited can still be opened for as long as somebody holds a handle to it (its parent usually does), so "can I open it" kept reporting a closed session as alive.
- **「打斷，先處理這句」 ("interrupt, handle this first")** = `priority: "now"`: interrupts what the desktop is doing and puts this message first. The button only shows while the computer is busy and the input has text, in a row above the composer, to the right of Stop and far from Send. The Send button never moves: Stop appearing or disappearing and the interrupt button appearing do not shift it (Stop used to sit inside the composer, exactly where the thumb expects Send). Runs the phone started in a process of its own take no interjections: Send is disabled there but stays in place. A command whose child process ignores the kill (bash spawning python, say) runs to completion before the interrupt takes effect — a Claude Code Bash-tool limitation on Windows, not something the phone can fix. The server notes where the transcript ended when the interrupt went out and, more precisely, where the interrupting message itself landed: end-of-turn marks written before that point belong to the interrupted turn and are ignored, so a new turn that finishes within the same second still ends the run.
- **Stop = a stop ticket**, the same mechanism as the model switch (one-time, short-lived, only tickets this server issued). The observer mod in that session intercepts it in `session.receive`, first ends the command the main conversation is running in the foreground and then calls `$.turn.abort` — the same as pressing Stop on the computer. The ticket never enters the conversation and costs no turn. Messages that were already queued run next, and the phone waits for them to finish.
  - If the mod does not handle the ticket (the session was opened before the mod was updated), the server falls back to delivering one fixed sentence, "stop now and wait for instructions" (`peer.PEER_STOP`, sent with `priority: "now"` and without the "this is not the user's authorization" hint — stopping needs no authorization). In the history that sentence is drawn as a one-line note, 「手機按了停止」 ("Stop was pressed on the phone"), not as something you said.
  - If the mod claimed the ticket but never reported back, the phone says it does not know whether the turn stopped; it does not send the sentence on top (that would do both).
  - If the server has not heard from that process's mod at all since the server started, it treats the session as having no mod: no ticket is sent (a ticket tag nobody intercepts would reach the model as text) and it goes straight to the fallback sentence.
  - An abort leaves no end-of-turn mark in the transcript, so the server takes the mod's "aborted" report as the end of that turn. When the model was in the middle of writing, the engine still appends assistant records without a `stop_reason` (an empty thinking block plus the text produced so far); these are shown on the phone but do not count as "working again" until the mod reports another turn starting.
- **Stop while you are only watching.** When the phone is not following a message of its own, the Stop button still shows whenever `can_stop` is true and goes through `POST /api/peer-stop`. This path has no fallback: if the turn cannot be stopped the phone asks you to press Esc on the computer and does not pretend to know why (usually the session was opened before the mod was updated; it may also no longer be open on the computer). The button is disabled for the few seconds it waits, so it cannot be sent twice. The result belongs to the session: leave and come back to the same room and it is still shown; it is never written into a different room.
- **A command that is half-way through is stopped as well.** `$.turn.abort` alone does not end a foreground command: the engine moves it to the background, lets it finish, and then wakes the session so the model carries on, whereas the desktop app's own Stop ends the command. So the mod also registers a `tool.call` hook that holds every foreground Bash / PowerShell call of the main conversation. When a stop ticket arrives it makes that call return early with a deny — which makes the engine end the underlying command instead of backgrounding it — waits for it to go (normally under 0.1 s, at most 2 s) and only then aborts the turn. That tool result reads 「手機按了停止：這個指令跑到一半被中止了…」 ("stopped from the phone: this command was cut off half-way…"). Should the command end up in the background anyway (the result carries a background id), the mod stops it by that id with the built-in TaskStop. **Only what is running in the foreground at the moment you press Stop is ended**: commands started in the background, and work that had already been moved there, are left alone and notify the session when they finish, as on the desktop. A subagent's foreground command is ended by the engine together with the subagent. A foreground command that tries to start while the ticket is being processed is refused, otherwise it would be backgrounded by the abort and wake the session later. A stop ticket takes 1.4–4.7 s to reach the mod (the pace at which the engine picks up cross-session messages), so a command can run a few more seconds after you press Stop.
- **Identical messages sent close together are dropped by the engine** (as of CLI 2.1.335: same sender, same content, within 30 s of the previous one being accepted; the receipt is `dropped` with `drop_reason: duplicate`). It has nothing to do with Stop, but the usual way to run into it is pressing Stop and immediately resending the same sentence. The phone says so in plain words (`peer._drop_says`): the message was treated as a duplicate and did not run; wait a few seconds (after a stop) or half a minute, or change a few characters. Any other drop reason is reported as "the computer did not accept this message; it did not run".

**How a message sent from the phone looks on screen.** Until now such a message disappeared from the phone as soon as the turn ended and the screen reloaded from the transcript, because the CLI records it as an `isMeta` record (`origin.kind = peer`, `origin.name = phone`) rather than as ordinary user text. It now stays, in three steps.

*Read back from the transcript* (`jsonl.user_views`, shared by history, tailing, the list preview and title, and search): a phone-delivered message is drawn as your own bubble, with the hint the server appended cut off. It comes in three shapes:

| Case | Record |
|---|---|
| Delivered directly, or queued and then run as a turn of its own | a user record, text in `origin.body` |
| Two or more queued into the same next turn | one user record, `origin.members[].body` (one bubble each) |
| Queued and absorbed between two tool calls | an attachment record, `attachment.type = queued_command`, origin under `attachment` |

Ticket tags (model/effort switch, stop) are not shown. Recognition is by the sender's name only, so another local session that calls itself `phone` would be drawn as your bubble too (display only; it has no effect on authorization).

*What you type on the computer while the session is busy* has the third shape as well — no user record, only a `queued_command` attachment, with `origin.kind = human` and `commandMode = prompt` — and is drawn as your bubble. Command-type entries and notices the system inserts (`origin.kind` other than `human`, a background-task report for instance) are not. The desktop app also puts `<system-reminder>` blocks in front of what you type; when the engine marks the record as typed by a human, those leading blocks are cut off before deciding, where the whole message used to be hidden as system noise. Pasted images are not shown, as with ordinary user records.

*Drawn locally at the moment of sending*, before the transcript has it. Direct, queued and interrupting sends share one set of states (`setLocal` in `static/js/chat.js`):

| State | When | On screen | Afterwards |
|---|---|---|---|
| Waiting for the computer | just sent; or the phone stopped following but the message may still be handled (held, not its turn yet) | normal bubble, with a line of explanation once the phone stops following | replaced by the transcript's copy when it appears |
| Queued | sent while the computer is busy | dimmed, 「已排在電腦那邊，它忙完就會處理」 ("queued on the computer, handled when it is free") | landed → Landed; no trace → Not delivered |
| Landed | the server saw it in the transcript | normal bubble, moved below whatever the computer produced first, so questions and answers are in transcript order | replaced by the transcript's copy on the next reload |
| Not delivered 「沒送成」 | unknown whether it ran: held, the computer went idle without it, accepted but nothing happened | translucent, the label plus a line saying why | still claimed if it turns up in the transcript later; label and reason go away |
| Did not run 「電腦那邊沒有執行」 | certain: refused, expired, dropped as a duplicate, session closed before its turn (the event carries `unrun`) | translucent, the label plus the reason | never claimed, so sending the same text again is not swallowed by it |
| Not sent 「沒送出」 | never reached the server (offline, blocked) | translucent, text put back into the input box | gone on the next reload |

One rule decides what stays: except for "not sent", a message the transcript has not claimed stays, with its explanation, **where it was sent**, until it is claimed or you leave the room. It does not vanish on a reload and is not re-appended at the bottom after every turn (which looked like the newest message failing again). When other content has piled up below such a bubble, a line at the very bottom points back up to it; tap it to scroll there.

Claiming does not depend on clocks. On send the phone notes how many bytes of this room's transcript it has read (every history item carries `o`, its byte offset in the file), and only an identical user text written after that point may claim the bubble — an earlier identical "ok" cannot, whatever the difference between the phone's and the computer's clocks. When several bubbles carry the same text the transcript claims the one that already landed first, then the earliest one not marked "not delivered", and those last. Histories of Codex and the other engines have no `o` and fall back to comparing text.

**Watching what the desktop is doing.** A session that is running shows a dot and "desktop working…" in the list, and the same status line inside the room (what counts as running: `peer.desk_activity`, above). Open it and the phone tails the transcript file (`GET /api/tail?offset=`, every 2.5 s while the room is open): tool calls, background-task notifications and replies produced by the desktop session appear live, with a "desktop working…" status line, without the phone starting anything. When the desktop's turn can be stopped (`can_stop`) a Stop button appears. When a session spans several compaction generations and the desktop has one of them open, that generation is the one the room resumes and tails.

**When the conversation is cleared on the computer** (`/clear`, or a handoff that starts a new transcript), the desktop session continues in a new transcript file. `/api/history` and `/api/tail` notice that the phone is looking at an older segment of a desktop session and answer `moved_to` — only when the mapping is certain: `desktop-gens.json` recorded which desktop session the segment belongs to, and the new segment's transcript exists. The phone then switches to the new segment and reloads, takes the half-typed text along, and shows 「電腦那邊清過對話，已接到新的一段」 ("the conversation was cleared on the computer; now following the new segment").

- If the registry holds several entries for the same desktop session (after switching accounts, the old account's folder keeps a frozen copy), the most recently active one is the current segment; when two are equally recent the phone does not switch. The room list follows the same rule: the frozen segment is folded into the current room instead of being listed as a room that bounces you away the moment you open it.
- The phone does not switch while it is running a turn of its own or while a send is still waiting for the server's answer (if that send is refused, the text goes back into the input box and then moves along).
- A send aimed at the old segment during that gap is answered with 409 ("reconnect, then send") when the new segment is open on the computer, rather than spawning a second process on the old one; when the new segment is not open on the computer, nothing changes.
- Messages delivered to the desktop that have no fate yet (waiting for the computer, not delivered) move along with their explanations and are placed last: the same desktop process will handle them, and the record will be written to the new segment, where it claims them as usual. Messages that landed, messages that certainly did not run and turns the phone ran in a process of its own stay with the old segment. A message that was never sent, and whose text could not be put back because you had already typed something new, is put in front of what is in the input box rather than disappearing with the screen.

**Fallback: a static snapshot.** On machines without the desktop app, a `desktop-sessions.json` file next to `server.py` (optional, gitignored, never generated by this repo) is used the same way. The expected shape, if you want to populate it yourself:

```json
{
  "generated_at": 1700000000,
  "sessions": {
    "<session-id>": { "title": "...", "archived": false, "cwd": "C:\\path\\to\\project", "last": 1700000000 }
  }
}
```

## Configuration

Copy `config.example.json` to `config.json` (gitignored) and set what you need. Every key is optional; anything you leave out keeps the safe default.

| Key | Default | What it does |
|---|---|---|
| `bind_tailscale` | `false` | `true` also binds your Tailscale IP so your phone can reach it. Leave it off and only this machine can connect. |
| `auth_token` | `""` (off) | Passcode required from everything except `127.0.0.1`: browsers get a login page and a one-year cookie, scripts send an `X-Auth-Token` header. Use 16+ random characters. **Set this whenever `bind_tailscale` is on.** The `CLAUDE_CHAT_TOKEN` environment variable overrides it. |
| `extra_hosts` | `[]` | Extra host names the server answers to, e.g. your MagicDNS name or the `*.ts.net` name used by `tailscale serve`. `127.0.0.1`, `localhost` and the IP the server is bound to are always allowed; anything else gets a 400. |
| `default_mode` | `"plan"` | Permission mode used when the client doesn't specify one: `plan` (read-only), `ask` (every Bash/Edit/Write/WebFetch/MCP call is approved or denied from the phone — see "Permission cards" below), `edits`, or `auto` (no prompts — see security warning 3). |
| `allow_home_reads` | `false` | `true` lets `GET /api/file` read anything under your home directory, credentials included. See security warning 4. |
| `extra_file_roots` | `[]` | Additional folders `GET /api/file` may read from. |
| `desktop_sync` | `"manual"` | How phone-started sessions get into the Claude desktop app: `auto`, `manual` (only via the long-press action), or `off`. Changeable from the in-app Settings sheet. |

A few constants in `claude_chat/config.py` are also worth knowing: `PORT` (8899), `MAX_CONCURRENT_RUNS` (4 simultaneous agent runs server-wide), `MAX_ROOMS` (250 rooms in the normal list view), and `TAILSCALE_EXE` (where to look for Tailscale when auto-detecting its IP).

## How it works

- **Backend:** a FastAPI app. `server.py` is only the entry point (logging, socket binding); the code lives in the `claude_chat/` package, one module per concern: `config` (paths, `config.json`, constants, the engine table), `jsonl` (transcript parsing — pure functions), `rooms` (the room list and matching against the desktop app's registry), `history` (paging and tailing a transcript), `runs` and `runner` (spawning `claude -p`, Codex and the API engines), `peer` (the named-pipe channel into a live desktop session), `perm` (permission cards), `bgtasks` (background-task detection), `usage`, `search`, `desktop` (registry files and `claude://` links), `bridge` (writing the hook/MCP config files at startup), `procs` (Windows process queries), `store` (a small SQLite state file, see below), `home` (the workbench feed), `changes` (what a session edited, tested and committed) and `api` (the FastAPI routes, which only validate and delegate). The chat list is read straight off the `.jsonl` transcript files Claude Code already writes under `~/.claude/projects/`, with an in-memory cache keyed on file size/mtime so re-scanning is cheap. The only thing the server keeps of its own is `state.sqlite` (gitignored, next to `server.py`): runs and their event streams, pending question/permission cards, and the ids of messages already sent — so a server restart no longer loses the replay of a run in progress, a card that was waiting, or lets a double-tap send the same message twice. Delete the file and the server simply starts with an empty one. The desktop app's per-session registry files (a few hundred small JSON files) are cached the same way, so the room list doesn't re-read all of them on every 5-second poll.
- **Slow phone links:** responses over 1 KB are gzip-compressed (the room list and the JS bundle shrink 3–4×), the room list is warmed once at startup instead of on the first request, and every request from a non-loopback client is logged with its server-side time in `logs\server.log` (`req <ip> <method> <path> -> <status> <seconds>`). If the phone feels slow and those numbers are in the tens of milliseconds, the time is going into the network — typically a Tailscale DERP relay because neither side can punch through NAT; `tailscale ping <peer>` tells you whether you're direct or relayed, and a UDP 41641 port-forward on the server's router usually fixes it.
- **Flaky phone links:** the event stream reconnects from the next event it has not seen instead of replaying the turn, and keeps retrying while the phone is offline; polls never stack (each waits for the previous one and gives up after 15 seconds); a permission card only locks once the server confirms it got your answer; a message that failed to send goes back into the input box and is re-sent under the same id, so it cannot run twice.
- **Staying responsive:** transcript scans, permission-card reconciliation and `taskkill` run on worker threads, not on the event loop. A watchdog thread writes every thread's stack to the log when the event loop stalls for more than 3 seconds, so a freeze leaves evidence behind.
- **Frontend:** plain HTML/CSS/JS in `static/` — no framework, no bundler. The JavaScript is split into nine files under `static/js/`, but the browser still fetches one `/static/app.js`: the server concatenates the parts in the order listed in `JS_PARTS` (`claude_chat/api.py`) and serves the result with an ETag, so an unchanged bundle comes back as a 304 — one request instead of nine, which matters on a relayed phone link. After editing JS or CSS, bump the `?v=` query strings in `static/index.html`, otherwise a Home-Screen app keeps its cached copy.
- **Sending a message** shells out to `claude -p --resume <session-id> --output-format stream-json --verbose <permission-flags>` and streams the resulting JSON events back to the browser over Server-Sent Events (`GET /api/run/{run_id}/events`), so the UI updates live as Claude works.
- **Network exposure:** the server only binds to `127.0.0.1` plus, when `bind_tailscale` is `true`, your machine's Tailscale IPv4 address — nothing else. It is not reachable from your regular home Wi-Fi/LAN or the public internet unless you explicitly change `bind_hosts()`.

### Workbench (the home screen)

The app opens on a **Workbench** instead of the chat list, built around the question *what needs me right now?* (`GET /api/home`):

- **To-do / Running / Done** tabs, each with a count. The To-do count is highlighted only while a question or permission card is waiting for you, not merely because recent sessions are listed there. A card per session shows the project, how long ago it was updated, a badge, and either the last line or a one-line status.
- Badges only come from signals the server actually has, never from guesses: *waiting for you* (a question or permission card whose waiter is still alive), *running* (a phone-started run, the observer mod reporting an active turn, or the transcript written to within 15 s), *done* / *failed* / *unknown* (the last run recorded in `state.sqlite`). A session with no run record gets no badge — it is not invented.
- The header shows the phone↔server link honestly: `Connected · synced 16:42`, turning amber after a minute without fresh data and red when a fetch fails. That is the connection layer, not the desktop's state.
- The project dropdown (native `<select>`, so iOS shows its own picker) filters every tab and is remembered. **Done** always shows a single project: with *All projects* selected it shows one button per project (with counts) instead of dumping every finished session.
- Navigation: floating round buttons at the top — Workbench, Activity (the full chat list with search — demoted from the home screen on purpose), Settings; the button for the page you are on is hidden. Bottom sheets (settings, engine picker, …) close by pulling them down, tapping the dimmed area, or the button at the end.
- Cards for sessions that were waiting on you when you open the room still render the card (both the history path and the live-run path), so a spinner next to a question always has its options under it.
- **What lands in To-do:** sessions with a live question or permission card, sessions whose last run failed or went missing in the last 24 hours, and every session that was active in the last 24 hours and is not running right now (badge *last 24 h*, 「24 小時內」). Each of those recent cards has a *Dismiss* button (「沒事了」) that moves it to Done early (`POST /api/home/ack`, stored in `state.sqlite`); it comes back when the session is active again. After 24 hours without activity a session drops to Done by itself.
- **Your move** (the one heuristic on the workbench, and labelled as such): among those recent sessions, if the agent's last reply ends on a question or a hand-off phrase, the badge reads *your move* (「等你回話」) instead, the card quotes the exact sentence that triggered it, and a *Reply* button opens the room. The heuristic only picks the label; it does not decide which tab a session is in, so a wrong guess never hides a session or keeps a stale one around. The cue list in `claude_chat/home.py` is Chinese apart from the trailing `?`; add phrases in your own language there.
- **Answer everything at once:** when any session in To-do has a question or permission card waiting, a bar at the top of the tab says *N cards waiting for you · answer all*. It opens a sheet with every live card from `GET /api/pending` (filtered by the project dropdown), each labelled with the project and session it came from, and you answer them right there with the same card UI as inside a room. A card shown both in the sheet and in an open room locks in both places once answered. Tapping a card's label opens that room instead.

### Changes (what the session actually did)

A card's result line (files edited, plus the latest test run and whether anything changed after it) opens a drawer (`GET /api/changes/{slug}/{sid}`) that keeps four layers apart instead of collapsing them into "done":

1. **Edits made in this session** — read from the transcript's own `Edit` / `Write` / `MultiEdit` / `NotebookEdit` results.
2. **Current diff of those files** — `git diff HEAD` per file, each file resolved to its own repository (sessions are often started outside a repo and touch several).
3. **Other changes in the working tree** — files in `git status` the session did not touch, listed by name only.
4. **Commits** — `[branch sha] subject` lines from the session's shell output, verified with `git cat-file`, plus up to 8 other commits made in that repo during the session.

Test runs show the command's exit status, the parsed verdict and the transcript evidence separately, with a freshness mark: *stale* if files were edited after the test, *current* if the files still match the fingerprints taken when the test finished, otherwise *unverified*. Only commands that start with a known runner count (`pytest`, `npm test`, `go test`, `cargo test`, …), so a `grep pytest` is not mistaken for a test run. Tapping a file shows its full diff (`…/patch`), and that endpoint only serves files listed in the drawer. All git calls are read-only with a 5-second timeout; no repository simply means no git layers.

### Observer mod (optional, recommended)

`mods/observer/` is a tiny Claude Code *mod* (plugin with hooks, API 2.1.288) that reports three things to `POST /api/observe`: `turn.start` / `turn.complete` (so "running" on the workbench is a fact from inside the session rather than a guess from file activity) and the arrival of a phone-sent message in a desktop session (so the phone's "delivered" receipt is real — the named-pipe channel never confirms delivery by itself). If the server is down the mod fails silently and the session is unaffected. It does one more thing, only when the server asks with a valid one-time ticket: it runs `/model` or `/effort` in its own session, which is how the phone switches a desktop session's model and effort (see "Switching the model or effort of a desktop-open session" above). A message from the phone whose whole body is a ticket tag is always swallowed, claimed or not, so a stale ticket can never reach the model as text. The same ticket mechanism carries the phone's **Stop**: the mod ends the command the main conversation is running in the foreground and then aborts the turn (see "Sending while the desktop is busy" above). Turns of subagents are not reported, so a subagent finishing is never mistaken for the whole session going idle; the session's permission mode is reported at start, on every change and with every other report.

Install by adding the folder to `CLAUDE_CODE_PLUGIN_DIRS` in your `~/.claude/settings.json` `env` block (semicolon-separated on Windows), e.g. `"CLAUDE_CODE_PLUGIN_DIRS": "C:\\path\\to\\agent-mobile-control\\mods\\observer"`. Sessions started afterwards — desktop ones and the `claude -p` runs this server spawns — load it automatically; already-open sessions need a restart. **The same applies after every update of the mods** (pulling a new version of this repository included): close and reopen the desktop sessions that were already open, or start new ones. Mods are loaded when a session's process starts, and the server compares that process's start time with the modification time of `mods/observer/hooks/register.ts` (`peer.ctl_ready`), so from the moment that file changes every session open at the time counts as old: switching its model or effort answers 「這個對話是在小外掛更新前打開的，把它關掉重開就可以。」 ("this session was opened before the mod was updated; close and reopen it"), Stop falls back to the fixed sentence, and Stop while merely watching says it cannot stop the turn. Verify with `claude plugin validate mods\observer` and `claude plugin test mods\observer`. The port is hard-coded to 8899 in `hooks/register.ts`; change it there if you changed `PORT`.

### Question cards (AskUserQuestion on your phone)

`claude -p` — the mode this app drives sessions with — does **not** expose Claude Code's
built-in `AskUserQuestion` tool at all, so out of the box the model literally cannot ask
you a multiple-choice question and will just guess. This app fills the gap with a
question channel of its own:

1. Every Claude run is spawned with `--mcp-config ask-mcp-config.json`, which loads
   `askuser-mcp.js` — a tiny stdio MCP server exposing one tool, `mcp__chat__ask_user`
   (auto-allowed via `--allowedTools`, and a `--append-system-prompt` note tells the
   model to use it instead of `AskUserQuestion`).
2. When the model calls it, the MCP server POSTs the questions to `/api/ask` and the
   phone renders a tappable option card (single/multi select, free-text field, and a
   skip button) right in the chat.
3. Your tap is returned to the model as the tool result; if you skip or don't answer
   within ~9 minutes, the model is told that no answer is also no consent: it must not do
   anything that needs your consent and should say where it stopped; for everything else
   it uses its own judgment and states what it assumed.

Two things that bite in practice: since Claude Code 2.1.283 the built-in tool is not just absent in `-p` mode but actively refused ("nobody in this session can answer it"), so a hook on it never fires; and the model may see `mcp__chat__ask_user` only as a *deferred* tool (name without a schema), so the injected system prompt now tells it to load the schema with `ToolSearch` before calling. If your global `CLAUDE.md` tells the model to "always use AskUserQuestion", that instruction wins over the injected note — scope it to desktop sessions.

No setup needed — `ask-mcp-config.json` is regenerated on server start with your
machine's `node` path, and the channel only exists for runs this server spawns (the
desktop app and plain CLI are untouched).

Optional belt-and-suspenders: `hooks/askuser-bridge.js` is a `PreToolUse` hook that
bridges the *built-in* `AskUserQuestion` tool the same way, should a future Claude Code
version add it to `-p` mode. It refuses to run unless the `CLAUDE_CHAT_RUN_ID`
environment variable is set (only server-spawned runs have it), so registering it
globally is safe. To register, add to `hooks.PreToolUse` in `~/.claude/settings.json`:

```json
{
  "matcher": "AskUserQuestion",
  "hooks": [
    { "type": "command", "command": "node \"/path/to/hooks/askuser-bridge.js\"", "timeout": 600 }
  ]
}
```

### Permission cards (the `ask` mode)

Claude Code's default permission mode has no UI under `-p`, so every tool that needs approval is silently denied. The `ask` mode gives you the desktop app's "manual" experience on the phone instead:

1. In `ask` mode the run is spawned with the default permission mode plus `--settings perm-settings.json`, a file the server regenerates on start. It registers `perm-bridge.js` as a `PreToolUse` hook for `Bash|Edit|Write|MultiEdit|NotebookEdit|WebFetch|mcp__.*` — only for runs this server starts (the hook exits immediately without `CLAUDE_CHAT_RUN_ID`), so your global `~/.claude/settings.json`, the desktop app and the plain CLI are untouched.
2. Before Claude runs one of those tools, the hook POSTs it to `/api/perm` and the phone shows a card with the command / file / URL and three buttons: **Allow**, **Deny**, and **Allow everything for the rest of this run**.
3. Your tap is returned as the hook's `permissionDecision`.

**Approving the desktop app's own prompts from the phone.** For a session running inside the Claude desktop app, the CLI runs `PermissionRequest` hooks *concurrently* with the app's permission dialog and takes whichever answers first (the loser is cancelled: the dialog closes by itself, or the hook is discarded). Register `perm-bridge.js` as a `PermissionRequest` hook in `~/.claude/settings.json` and every such prompt also shows up on the phone — a red banner on the room list, a card inside the room — and stays there (up to an hour) until someone answers on either side:

```json
{
  "matcher": "Bash|AskUserQuestion",
  "hooks": [
    { "type": "command", "command": "node \"/path/to/perm-bridge.js\"", "timeout": 600 }
  ]
}
```

The same hook also answers the desktop app's **multiple-choice questions** (`AskUserQuestion`): the app itself answers those through the permission dialog by echoing the tool input back with an `answers` map (question text → chosen label), so the bridge does the same thing with what you tap on the phone (`allow` + `updatedInput.answers`; "skip" becomes a deny that tells Claude there was no answer and no consent: do not do what needs the user's consent, say where you stopped, use your own judgment for the rest and do not ask the same question again). The phone shows the familiar option card, the room list gets a "waiting for your answer" tag, and whichever side answers first wins.

**Better: the permission mod (`mods/perm/`).** The settings hook above has two weaknesses: a settings hook's 600-second timeout means the phone card disappears after about 9.5 minutes, and when you answer on the desktop first, the phone only finds out once the server spots the tool result in the transcript. `mods/perm/` is a Claude Code mod (API 2.1.288) that handles the same `PermissionRequest` for `Bash` and `AskUserQuestion` and fixes both: waiting on the server doesn't count against the hook budget, so the card stays on the phone for up to 24 hours (verified end to end: a real `claude -p` run approved after a 65-minute wait went through; the server keeps an unanswered card for 25 hours, a little longer than the mod waits, because a card the server has forgotten makes the mod give up), a server restart during the wait is survived (the mod retries for up to 7 seconds while the server comes back, and `restart-server.cmd` refuses to restart while a card is being polled anyway), and when the desktop answers first the CLI aborts the mod, which immediately tells the server `answered on the desktop` so the phone card closes on the spot. It talks to the same `/api/perm` endpoints, so the phone side is unchanged. Install it like the observer mod — add `...\mods\perm` to `CLAUDE_CODE_PLUGIN_DIRS` (semicolon-separated if you also load the observer) — and keep the `perm-bridge.js` entry in `settings.json`: mods run before settings hooks, so once the mod takes the request the bridge never opens a second card, and if the mod throws or the server is down the CLI falls through to the bridge. Runs started by this server (`CLAUDE_CHAT_RUN_ID` set) are left to the `PreToolUse` path above. The port defaults to 8899; set `CLAUDE_CHAT_PORT` in the session's environment if you changed it. Verify with `claude plugin validate mods\perm` and `claude plugin test mods\perm`.

**Every confirmation dialog on the computer reaches the phone, whatever the tool — for sessions somebody is operating.** In an attended session (the desktop app, an interactive terminal) the permission mod no longer stops at Bash and multiple-choice questions: Edit, Write, NotebookEdit, WebFetch, WebSearch, reading a file outside the working folder, PowerShell, MCP tools (`mcp__*`) and entering or approving a plan all open a card. An unattended `claude -p` (scheduled jobs, scripts) keeps the previous scope — Bash and questions only; every other tool goes on to the next layer as before, so nothing stalls half-way waiting for a phone nobody is looking at. The mod tells the two apart by `CLAUDE_CODE_ENTRYPOINT`: `claude-desktop` (without `CLAUDE_CODE_CHILD_SESSION`, which rules out a `-p` started from a desktop session's shell) or `cli` is attended; any other value (`-p` is `sdk-cli`) or no value is unattended. The card's line "the desktop is showing the same dialog; whoever answers first wins" is shown for attended sessions only. The list and the workbench tag the room as waiting for your authorization whatever the tool.

- **What the card shows** (`perm.perm_view`): a plain-language tool name, the full path / URL / search query, what changes (before → after), the content about to be written, the whole plan, and an MCP tool's input one field per line. Long parts scroll inside the card. A single part is cut only above 20,000 characters, and then both ends are kept — the first 15,000 and the last 5,000, with a line in between saying how many characters were left out and that the full content is on the computer. A card with a cut part also says so at the very top ("內容太長：手機只顯示開頭和結尾…", i.e. content too long, only the beginning and end are shown, N characters are not), because the in-between line sits 15,000 characters down; the buttons stay enabled. (Keeping only the beginning would let padding push the line that matters, typically the last one, off the card.) Everything is rendered as plain text. These cards offer **Allow / Deny** only (**Approve plan / Not yet** for a plan); there is no "always allow" for the desktop's dialogs.
- **Once a card is answered or dropped, its long content is erased.** `state.sqlite` keeps the title, the tool name, the one-line gist (160 characters at most — for MCP tools, web fetches and searches the "gist" would otherwise be the whole input or URL) and the answer. File contents, before/after text and full commands are removed, both from the card's own row and from the event stream of the phone run the card was pushed into (recorded in the card's `shown_in`). The database runs with `secure_delete`, and the WAL is merged back afterwards, so the raw bytes are gone from the file too. Cards that have not been answered keep everything and are still complete after a server restart; during the hour an answered card stays on the phone, the phone reads the complete in-memory copy.
- **Telling requests apart.** A tool without a command string always gets a card of its own, never a shared one. For those, "answered on the desktop first" comes from the mod reporting the abort signal; the server's own transcript reconciliation only recognises tools with a command string (Bash, PowerShell) and questions. When the same session has run the identical command before, the calls that already have a result are noted when the card opens (and again when a second request joins an existing card), so an old result is never taken for "this one was answered on the desktop" while the new call has not been written to the transcript yet.
- An unattended `claude -p` whose card nobody taps for the full 24 hours gets 「太久沒有人按，這題已經放掉了」 ("nobody answered for too long; this one was let go") — there is no desktop dialog to take over in that kind of session.
- Keep the `perm-bridge.js` matcher in `settings.json` at `Bash|AskUserQuestion`; it is only the backup for when the mod fails.
- Skipping a question in a phone-started session (`hooks/askuser-bridge.js`, `askuser-mcp.js`) uses the same wording as the cards: no answer, and no consent either.


Hooks are read when a session starts, so sessions already open keep the old behaviour until restarted. When the desk answers first the server notices the tool result in the transcript and locks the phone card as "answered on the desktop". Verified on Claude Code 2.1.258/2.1.260 with `--permission-prompt-tool stdio` (the desktop app's transport); the concurrency is undocumented, so a future CLI may change it.

`perm-bridge.js` also works as a library. If you already have a PreToolUse hook that answers `ask` for dangerous commands (a `rm -rf` / `git push --force` guard, say), that `ask` silently becomes a deny under `-p`, so the phone can never approve it. Have the hook `require("/path/to/perm-bridge.js").askPhone({ tool_name, tool_input, reason })` when `CLAUDE_CHAT_RUN_ID` is set: it resolves to `allow` / `deny` / `timeout` / `unavailable`, the phone shows the `reason` in a red warning block, and the hook can answer accordingly (fall back to `ask` on `unavailable`). Give that hook a generous `timeout` (600 s) in `settings.json` so it can wait for you. No answer within ~9.5 minutes counts as a deny, and Claude is told to explain where it stopped rather than retry. Read-only tools (Read, Grep, Glob…) never ask.

### Login expiry and the 1-year token

Every run you start from your phone is a `claude -p` process on your computer, and it uses the login that `claude auth login` saved (`~/.claude/.credentials.json`). **That login expires after roughly four weeks** (observed: a fresh login on Oct 26 had a refresh deadline of Nov 23; Anthropic doesn't publish the exact lifetime). Once it expires, every message from your phone fails with `OAuth session expired and could not be refreshed`. The Claude desktop app keeps its own login, so it looks as if *only the phone* is broken.

**Set this up once and it stays working for a year:**

```powershell
claude auth login                                    # restore the normal login first
claude setup-token                                   # prints a 1-year token (sk-ant-oat01-...); copy it
powershell -NoProfile -File .\save-claude-token.ps1  # paste it (input is hidden)
```

- The token is saved to `~/.claude/secrets/claude-oauth-token.dpapi`, encrypted with Windows DPAPI: only this Windows user on this machine can decrypt it. It never goes into git or a `.env` file.
- Before each run the server checks the normal login first. **While it is still valid, the server uses it** (so claude.ai connectors such as Gmail or Calendar keep working). **Only when it has expired does the server fall back to the token** (`CLAUDE_CODE_OAUTH_TOKEN`). Runs that use the token don't get claude.ai connectors or Remote Control; local MCP servers work as usual.
- Your own scheduled `claude -p` jobs can read the same file — the snippet is in the header comment of `save-claude-token.ps1`.

**The phone warns you before and when it breaks:**

- A red banner appears at the top of the home screen in three cases: the normal login has expired and no token is saved; the normal login expires within 3 days; the token expires within 30 days. The token's expiry is estimated as *save date + 365 days* (`setup-token` doesn't report one), so save the token right after you generate it.
- When a run fails because of authentication, the error message ends with the exact fix. An expired login and an expired token get different instructions.

**When the token expires a year later** (or you move to a new PC or Windows user), run `claude setup-token` and `save-claude-token.ps1` again; the new token overwrites the old file.

### One-tap handoff

Long sessions start forgetting things. The room's settings sheet (the model button at the right of the chat header) has a **Handoff** button that does a clean switch to a fresh session in two taps:

1. It sends the current session a fixed instruction (`RELAY_PROMPT` in `static/js/chat.js`, written in Chinese; translate it if you like): stop, write a handoff file following your usual handoff convention — goal, what is done and verified, open risks, decisions and failed approaches, file and git state, evidence, next steps — and end the reply with a line `HANDOFF_PATH: <absolute path>`. If the session can't hand off safely right now (say, a deployment is half done), it is told to explain why instead of writing that line.
2. Any reply with a `HANDOFF_PATH:` line gets a **Continue in a new session** button. It opens a new Claude Code session in the same project, named the same as the old one, and sends it an instruction to read the file, verify it against the disk, git and real test runs, report, and wait for your go-ahead.

The button is blocked while the session is running, so the handoff file is written from a stopped state. The new session gets its name through `claude --name`, which writes it into the transcript as the `custom-title`. Rooms with the same `custom-title` in the same project are merged like compaction generations, so if the old session already had one (desktop-app sessions do), the new session takes its place in the list; otherwise you get two rooms with the same name, the newer one on top.

### When Claude hits its usage limit

When a Claude Code run stops because the plan's limit is reached (`You've hit your … limit · … resets 12am`), the error gets a note saying when the limit resets and a **Continue with Codex** button. The original Claude conversation can't do anything until the reset — it can't even write a handoff — so the phone does it instead: it opens a new Codex conversation in the same project and sends it the last messages of the Claude conversation (up to 12,000 characters, the limit error itself left out) plus the path of the full transcript, asking it to check the current state on disk and in git and then finish what you last asked for. The button only appears in Claude Code conversations; the takeover needs the Codex CLI installed and logged in on this machine.

### Troubleshooting

- **Every message from the phone fails with "OAuth session expired and could not be refreshed":** your computer's Claude Code login has expired (about every four weeks). Run `claude auth login` on the computer, then set up the 1-year token so it doesn't happen again — see [Login expiry and the 1-year token](#login-expiry-and-the-1-year-token).

- **"claude" can't be found / server won't start a run:** the executable lookup logic lives in `resolve_claude_cmd()` in `claude_chat/config.py`. It tries, in order: the Claude Code CLI's own `claude.exe`, then `node` + `cli.js` directly, then falls back to `claude.cmd` via `cmd.exe`. If a Claude Code / npm update moves things, start here.
- **The phone shows a permission/question card for something you already answered on the desktop, sometimes several steps old:** the server decides "already answered" by finding the tool result in the session transcript. It now scans from 1 MB before the card was created to the end of the file; older builds looked only at the last 256 KB, which a busy desktop session outgrows within minutes, so the card lingered for the full hour TTL.
- **After an update, the phone can no longer switch a desktop session's model, or Stop only sends a sentence:** that session was opened before the mods were updated. Restart the server (`restart-server.cmd`), then close and reopen the session on the computer (or start a new one). See [Observer mod](#observer-mod-optional-recommended).
- **A message sent right after pressing Stop says the computer dropped it as a duplicate:** the engine drops a message identical to the previous one from the same sender within 30 seconds. Wait a moment or change a few characters.
- **A room says "the server restarted during the previous turn":** a run was in progress when the server process was replaced. Its events up to that point are still replayed from `state.sqlite`, but the run's outcome is recorded as *unknown* rather than guessed; the session itself is fine — just send the next message.
- **Nothing shows up from your phone:** work through [Phone setup (Tailscale)](#phone-setup-tailscale) again. The usual causes, in order: `config.json` does not exist or `bind_tailscale` is still `false` (the startup line in `logs\server.log` lists the addresses it is listening on; if it only says `127.0.0.1`, that is it); the server was started before Tailscale connected (restart it); Tailscale is off on the phone or signed in to a different account; you typed `127.0.0.1` instead of the computer's `100.x.y.z` address.
- **The phone reaches the server but gets an error page:** every request from the phone is logged in `logs\server.log` with its status. `400` means the address you typed is not a name the server answers to (use the `100.x.y.z` IP or add the name to `extra_hosts`); `401` means a wrong or missing passcode (open `/login`); `403` means the request came from a different site than the one it was sent to, which a normal phone browser never does.

## Development

- **Layout:** `server.py` is only the entry point; the code is in `claude_chat/` (module map under "How it works" — every file opens with a one-line docstring saying what it owns). `api.py` validates parameters and delegates; logic lives in the other modules. The front end is `static/js/` plus `static/style.css`; "How it works" explains how the parts are served as one file and why the `?v=` strings in `static/index.html` must be bumped after a change.
- **One-shot check:** `check.cmd` runs `ruff check` (lint, configured in `pyproject.toml`), `node --check` on every `.js` file, `pytest`, and `claude plugin validate` + `claude plugin test` for each mod under `mods\`, stopping at the first failure. Run it after any change, then restart the server. It expects the venv at `.venv\` with the dev tools installed (`.venv\Scripts\pip install -r requirements-dev.txt`).
- **Browser tests:** `check.cmd ui` additionally runs `tests/test_ui.py`: headless Chromium emulating an iPhone against a real server started on a random port inside the test process (never 8899). It covers swipe-back (including the "don't hijack a horizontally scrollable code block" rule), the image viewer's three ways to close, back navigation closing the viewer before the room, the file viewer, and question cards that were already waiting when a room opens (both the tail-polling path and the live-run path). Needs Playwright plus a browser once: `.venv\Scripts\python -m playwright install chromium`. Without them the group is skipped, not failed, so look for `s` in the output. The plain `check.cmd` deselects this group (`-m "not ui"`) to stay fast.
- **Runner and desktop-pipe tests:** `tests/test_runner.py` swaps the subprocess and the network for fakes and checks how `claude -p`, `codex exec` and the OpenAI-compatible engines build their command lines, turn stream events into phone events, report failures and clean up. `tests/test_peer.py` fakes the named pipe and the process queries and covers registration cleanup, "is the desktop process alive" (pid reuse is checked against process start time), message wrapping, the status-report protocol, tailing the transcript until `end_turn`, held/rejected/unanswered/stopped outcomes and the fallback to `claude -p` when the pipe is gone. `tests/test_peer_r2.py`, `tests/test_int_r2.py` and `tests/test_api_r2.py` cover queueing behind a busy desktop turn, interrupting, stop tickets and their fallbacks, the leftovers an abort writes and messages merged into one record; `tests/test_phone_bubbles.py` and `tests/test_desk_typed.py` cover how phone-sent and desktop-typed messages are read back from the transcript; `tests/test_room_follow.py` covers following a desktop session across `/clear` and reading its model, effort and mode; `tests/test_procs.py` covers the process-liveness check. The two mods have their own tests (`claude plugin test mods\observer`, `claude plugin test mods\perm`).
- **State-layer tests:** `tests/test_store.py` (the SQLite layer), `tests/test_runs.py` (runs and events surviving a restart, orphaned runs marked unknown), `tests/test_pending.py` (card persistence, waiter heartbeat, the unified `/api/pending`, idempotent `/api/send`) `tests/test_home.py` (how sessions are sorted into the three workbench tabs and which badge they get, including the 24-hour rule, *your move* and dismissing it) and `tests/test_changes.py` (edits, test runs and commits read from transcripts, freshness, and git against a throwaway repo). The browser group also covers the workbench tabs and cards, the project dropdown, the Done-tab project buttons and pulling a bottom sheet closed.
- **Tests** (`tests/`): transcript parsing, history paging, room visibility rules, permission-card reconciliation (including a transcript that grows past the scan window), background-task detection (including the two false positives described above), the `/api/file` allow-list, the auth token, the JS bundle order, and the cleanup of stale peer registrations left behind by a hard restart. Fabricated transcripts come from `tests/helpers.py` and must be compact JSON exactly as the CLI writes it — the byte-level prefilter skips pretty-printed lines. The tests only create files under their own temp folders.

## Limitations

- **The five API-key engines have never actually been exercised.** Grok, Gemini, ChatGPT, DeepSeek and OpenRouter are wired up — the engine picker, the "no key set" gate, and the key/model settings UI all work — but no real request has ever been sent through `run_api()`. The `/chat/completions` streaming parse, its error handling, and the `api-chats/` transcript writing are correct on paper and untested in practice. Claude Code and Codex are the two that have actually been used. Bug reports welcome.
- **Windows only, as written.** Porting to macOS/Linux means replacing the `ctypes.windll`-based process-liveness check, the `taskkill` call used to stop a run, `CREATE_NO_WINDOW`, and the Tailscale executable auto-detection (or dropping/reimplementing that last one for the target platform).
- **Authentication is a single shared token, and it is off by default.** There are no accounts, no roles, and no per-user anything: either you know the token or you don't (and requests from `127.0.0.1` skip the check entirely). There is no logout: changing the token and restarting signs everyone out. The login cookie is sent to every port on the same host name, because browsers do not separate plain-http cookies by port. That is enough for one person on a private network and nowhere near enough for multi-user or internet-facing use.
- **No built-in HTTPS.** Use `tailscale serve` if you want a TLS-terminated URL.
- **Desktop-app sync relies on undocumented behaviour** (the per-session registry files and the `claude://resume` deep link). It works on desktop app 1.40609.1; if a newer release changes either, the room list falls back to transcripts-only and the sync buttons stop doing anything useful.
- **Queue, Stop and the status line of a desktop session depend on the observer mod loaded in that session.** Sessions opened before the mod was last updated have to be reopened; without the current mod, Stop degrades to a sentence the model has to obey, "queued" is not shown and the Stop button does not appear while watching. A stop ticket needs 1.4–4.7 s to reach the mod, so a command may run a few more seconds; only the command in the foreground at that moment is ended — background work that was already running is left alone, and a command whose child process ignores the kill (bash spawning python) still runs to completion, a Claude Code limitation on Windows. The permission mode of a desktop session is shown but cannot be changed from the phone.
- **All-tool permission cards are for attended sessions only** (desktop app, interactive terminal). An unattended `claude -p` outside this server keeps the old scope (Bash and questions), and the phone has no "always allow".
- **A phone-sent message is recognised in the transcript by the sender's name alone** (`phone`); another local session registered under that name would be drawn the same way (display only).
- **Single machine, single user.** There's no concept of accounts; concurrency is capped globally (`MAX_CONCURRENT_RUNS`), not per-user.
- **Reads transcripts from disk on every poll.** Cached by file size/mtime, so it stays cheap up to a few hundred sessions, but it wasn't built to scale past that.
- **The UI follows iOS conventions** (iMessage-style bubbles, a segmented control for model/effort/appearance) in a "liquid glass" style: a full-bleed layout with floating translucent capsules for the header, composer and bottom bar over a soft aurora background; the workbench uses three status colours (orange = waiting for you, purple = running, green = done). It's all CSS custom properties in `static/style.css`, so retheming means editing the token blocks at the top, but there is no theme switcher beyond light/dark. Installed to the iPhone home screen, the page stretches itself to the full screen height (Settings shows the measured numbers and has a switch to turn that off).

## License

MIT — see [LICENSE](LICENSE).

The line icons in `static/js/util.js` are SVG paths from [Lucide](https://lucide.dev) (ISC; some icons derived from Feather, MIT). Their license is reproduced in [LICENSE-lucide.txt](LICENSE-lucide.txt).
