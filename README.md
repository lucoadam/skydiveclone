# Skydive Clone

Open-source macOS desktop agent for OpenAI, Anthropic-compatible endpoints and Gemini. Describe a task in text or voice. Choose the real desktop, a private background browser, or one inactive Mac app window.

Inspired by OpenAI's Skydive demo (live screen → AI operates the computer). This project rebuilds the same loop locally with your own OpenAI API key.

## Download macOS app (universal DMG)

Builds are published on the [GitHub Releases page](https://github.com/lucoadam/skydiveclone/releases/latest) as `Skydive-<version>-universal.dmg` — one universal2 app containing both **Apple Silicon (arm64)** and **Intel (x86_64)** slices. The build is ad-hoc signed (not notarized); on first launch right-click **Skydive.app → Open**, or run `xattr -dr com.apple.quarantine /Applications/Skydive.app`.

- Double-click **Skydive.app** to open the floating command bar in auto mode.
- Credentials are read from `~/.config/skydive/.env` (or environment variables). The bundled app does not include your `.env`.
- Terminal flags work through the app binary: `/Applications/Skydive.app/Contents/MacOS/Skydive --webrtc "URL" --capture-backend sck --fps 60 --bar --mode auto`.
- Use `--no-hud` / `SKYDIVE_HUD=false` or the bar controls as usual. The bundled app is self-contained (bundled Python, PyObjC, PyAV/FFmpeg, aiortc, ScreenCaptureKit bindings); no Homebrew Python is required.

## Desktop overlays and walkthroughs

Run `.venv/bin/python skydive.py --desktop --bar`, switch to the app you want to use, and enter a command in the floating bar. Desktop cues are on by default. A numbered note and orange ring show the proposed action before approval. When Skydive knows the control bounds, it outlines the button too. Drag actions show an arrow. The overlay lets clicks pass through to your app.

| Try this in the command bar | What happens |
| --- | --- |
| `circle Save` | Draws a circle around the visible Save label. |
| `highlight Save then note "Keep a copy here"` | Outlines the label and places the note beside it. |
| `draw an arrow from Name to Email` | Connects two visible labels. |
| `clear marks` | Removes the annotations. |
| `Walk me through click Search then press command+a` | Marks Search, waits for you, then shows the shortcut. |
| `Show me how to export this document as a PDF` | Uses the configured model to guide you through the task. |

**Walkthroughs** let you do each step yourself. Choose **Next** after doing it, or **Stop** to end the walkthrough. Mouse activity is allowed while you follow the instructions. Skydive posts no input during a walkthrough, even with `--yes`. Use `Guide me through`, `Walk me through`, `Show me how to`, or `guide:` for one task. Use `--mode guide` for an entire session. Walkthroughs require desktop mode with Live off.

**Cost and privacy.** Drawing the overlay reuses existing coordinates and control bounds. Explicit annotation commands run locally with direct commands enabled. Label lookup uses Accessibility first in hybrid mode and can fall back to local OCR. Choose `--observe ui` to require accessible labels. Automatic overlay notes omit typed text and URLs. Approval prompts, status messages and terminal logs can still contain the action details.

Explicit marks stay until the next task in an interactive session. A one-shot command keeps them up for four seconds. Use `--no-hud` or `SKYDIVE_HUD=false` to disable automatic cues. Explicit drawing commands and walkthroughs remain available. Background tasks keep their independent pointer and only show a thumbnail when you enable `--hud`.

## Command bar memory

The bar remembers recent requests and results by default. Try `Which document is open?` followed by `Summarize it in three bullets`. Voice and typed tasks share the same context. After `highlight Save`, a follow-up like `click it` can run locally. Skydive looks up the label again and requires a unique exact match.

| Type in the bar | Effect |
| --- | --- |
| `/memory` | Show recent and saved counts. |
| `/remember Use short headings` | Save a preference for future model requests on this target. |
| `/memory 1` | View the first saved note. Use 2–5 for other notes. |
| `/new` | Start fresh with your saved preferences. |
| `/forget` | Delete saved notes and keep recent context. |
| `/memory clear` | Clear both recent context and saved notes for this target. |
| `/memory off` or `/memory on` | Disable or enable memory for this session. Off clears recent context and leaves saved notes on disk. |
| `/instructions` | Show saved custom instructions. |
| `/instructions Save exports to ~/Desktop/Reports` | Save custom instructions (replaces the file; applies to every new prompt immediately). |
| `/instructions clear` | Delete saved custom instructions. |
| `/usage` | Show the shared weekly local meter (prompts, requests, images, mic seconds, tokens). |

**What gets shared.** The bar keeps up to six recent exchanges in RAM while open. Model requests can include a compact text history and saved notes. Memory adds no extra model calls or screenshots. It uses a short description for local commands and omits direct typing, note contents and URLs. Model responses and requests may contain private details. Sensitive-text filtering is best effort. Use `--no-memory` or `SKYDIVE_MEMORY=false` to disable memory at startup.

Only notes you explicitly save with `/remember` persist. The bar stores up to five notes of 160 characters each in owner-only plain text JSON files under `~/.config/skydive/memory/`. Desktop, private browser and each named background app use separate files. Desktop notes apply across desktop apps. Clearing memory affects the local bar, leaving terminal output, provider records and open apps unchanged.

## Prompt pipeline

Every submitted prompt (typed, voice or one-shot CLI) runs through the same client-side stages:

1. **Live media when enabled** — two transports are available. `--live` uses a multiplexed Gemini Live WebSocket (default 1 fps, optional PCM mic). `--webrtc URL` uses real aiortc WebRTC with native ScreenCaptureKit 60 fps frames: H.264-only video (PyAV/libx264), Opus-only audio, a negotiated channel 0, pre-reserved ticket/offer and frame telemetry. WebRTC pre-warms the offer/ICE in the background and reuses a cached ticket answer; request/response providers use bounded hybrid observations on demand.
2. **Usage metering** — before any work starts, the prompt count and speed preset are written to the shared weekly local meter (`~/.config/skydive/usage_meter.json`, mode 0600). Requests, images, mic seconds and provider-reported tokens are merged when the task finishes; `/usage` shows totals. Optionally set `SKYDIVE_WEEKLY_TOKEN_BUDGET` to see a percentage. This is local accounting, not a provider billing or hard quota feed. Disable with `SKYDIVE_USAGE_METER=false`.
3. **Context, memory and custom instructions** — each model request loads saved custom instructions (`~/.config/skydive/instructions.md` or `/instructions`), bar memory (`/remember`, recent turns), the 3-tier runtime working memory and the fresh visual/UI observation.
4. **Streaming intent** — with `--live --live-mic`, microphone PCM is streamed continuously and tool calls can arrive while speech continues. Bar push-to-talk records a clip, transcribes it, then plans; it does not run a separate continuous speech-intent model.
5. **Human input priority** — physical mouse/keyboard events mark the user active. Before every desktop input action the executor calls `AbortController.yield_to_user()`; if the user is still moving, clicking or typing, Skydive waits, then pauses/stops instead of racing the hardware. Synthetic events and the brief post-submit grace period are ignored.
6. **Safety guardrails** — before posting input, the local action guard checks app identity, focus, control targets and nearby pixels, then the safety mode runs. Routine actions fire immediately; restricted apps block with `SafetyBlockedError`; review/high-impact checkpoints display **Checking this action for safety**, pause and wait for explicit bar/terminal confirmation. Routine auto-mode actions skip the prompt.

## Auto-approve mode

Start a session with automatic input approval using either command.

```bash
.venv/bin/python skydive.py --bar --mode auto
.venv/bin/python skydive.py --background --bar --auto-approve
```

In the command bar or terminal prompt, type `/mode auto` to turn it on and `/mode review` to restore approval before every input action. These commands apply to the current session only. An **AUTO** indicator appears while automatic approval is active. To make it persistent, set `SKYDIVE_MODE=auto` in `.env`. The default is `review`.

**Routine input runs without prompts.** High-impact actions still stop for confirmation, including Send, Submit, Delete, Publish, Empty Trash, Cmd+Return and Cmd+Backspace. Skydive also asks before acting when on-screen text looks like an instruction override, typed text looks like a credential, or the control, focus, app/page or pixels at the target changed after the observation. Provider safety checks still require confirmation in auto mode. The separate `--yes` flag also accepts those checks, while high-impact checkpoints, restricted-app blocks and walkthrough-only behavior remain active. Switching modes with `/mode review` or `/mode auto` clears that override. Stop, Pause/Resume, desktop takeover, restricted-app checks and walkthroughs still work. Sessions started in guide mode stay walkthrough-only.

## Work while Skydive runs

After [installing the Python packages](#install), install the background browser once and launch the command bar.

```bash
.venv/bin/python -m playwright install chromium --only-shell
.venv/bin/python skydive.py --background --check
.venv/bin/python skydive.py --background --bar --hud
```

Click the bar to enter a task. Try `open https://example.com` followed by `click More information` if that label is visible. Direct commands use local OCR when needed. In the default review mode, approve each action in the bar. You can move your mouse, type, and switch apps while Skydive works. During a model task, **Pause** yields control and **Resume** starts from a fresh screen with an optional typed correction. **Stop** and **Ctrl+C** cancel a task. **Esc Esc** and the bar hotkey are available when macOS permits global keyboard monitoring.

- **Browser** (`--background`) runs a separate, muted Chromium session. Screenshots, pointer actions, scrolling, drags and keyboard input stay in that session. It starts blank and shares no logins with your normal browser. Open a URL directly or use Cmd+L, type a URL or query, then press Return. Use typing instead of clipboard shortcuts. The REPL and bar keep the session across tasks. Closing Skydive discards the session. Downloads are disabled.
- **Preview** (`--hud`) shows a click-through thumbnail with the agent's own orange pointer in the lower right. It updates on captures and direct steps. Omit the flag for a clear desktop. The pointer is drawn only on the preview. To keep the final view, add `--snapshot result.png`. Each successful task replaces that file.
- **Safety** stays active. Model tasks send observations of the selected target to the configured provider. Website actions can have real effects. Desktop launches and screen annotations are blocked in background mode. The agent stops on an unsupported background input. It never switches to desktop control as a fallback.
- **Default** is still the real desktop. Set `SKYDIVE_BACKGROUND=true` in `.env` to default to the private browser, or pass `--desktop` for a single desktop session. The older `--no-mouse-takeover` flag by itself still uses your real pointer and keyboard.

For a one-shot capture, run the following and approve the navigation in the terminal.

```bash
.venv/bin/python skydive.py --background --snapshot result.png "open https://example.com"
```

### One inactive Mac app window (experimental)

Leave **one** window of the target app open and unminimized on the current desktop, then switch to a different app. Use the exact application name. The terminal needs Accessibility and, for image capture, Screen Recording.

```bash
.venv/bin/python skydive.py --background-app TextEdit --check
.venv/bin/python skydive.py --background-app TextEdit --bar --hud
```

Skydive targets that window and uses macOS Accessibility controls. It can press accessible buttons, target an editable field with a single click, type at its existing insertion point or replace its selection, use Cmd+A in that field, and scroll accessible scrollbars in increments. A virtual move updates the preview only. Hover effects, precise caret placement, drags, other shortcuts and custom-drawn controls are unsupported. An app may respond to a button by opening a dialog or activating itself. Skydive checks for foreground takeover and changes to window identity or geometry before continuing. If you move, resize, minimize or close the window, restart the session with your intended target.

## Reduce API usage

For routine background work, try the following. The image limit applies separately to each task entered in the bar.

```bash
.venv/bin/python skydive.py --background --bar --economy --max-images 12
```

- **Hybrid with `--economy`** prefers control labels, positions and states. It requests pixels for visual tasks, sparse or stalled UI, explicit screenshot calls, after five consecutive text-only observations, and for an independent final check. For OpenAI it uses the function-calling path so the model can operate on text alone. This mode may miss visual details between checks. Use `--no-economy` for image-intensive work.
- **`--observe ui`** keeps pixels entirely local and skips image capture. Choose it when you need zero image uploads. Text, actions and model responses still consume tokens. Direct commands that run locally need no model tokens.
- **`--economy --live`** checks each captured image locally before encoding it. Identical frames are skipped for up to 15 seconds. Even a one-pixel change passes through, so an active animation may provide little saving. Explicit screenshot calls force a new frame. When you also select `--live-mic`, a local volume threshold filters silence with 200 ms of pre-roll and 500 ms of trailing audio. Very quiet speech can be missed and loud background noise can pass through. Leave `--live-mic` off when you do not need live speech.
- **`--max-images N`** stops the task before a request would exceed the image count, including repeated uploads, retries and verification. A task can stop after actions have run. Dollar and total token costs can still vary. Use `--steps` to limit action turns as well.

The terminal reports model request attempts, submitted image count and base64 size, and token totals when included by request/response providers. A Live connection counts as one request and reports media counts. Totals exclude separate voice transcription and locally saved images. The meter retains counts only. Compare the same tasks on the same provider to assess actual savings. [OpenAI image input pricing](https://platform.openai.com/docs/guides/images-vision) depends on the model, dimensions and image detail. Smaller JPEG files alone may only reduce network traffic.

Anthropic-compatible requests now remove previous image and UI blocks while preserving the task, plan and tool results. In a local Chromium test with ten clicks and scripted model responses, the original history contained 68 image submissions across 13 calls. Retaining only the current view reduced that to 13 images. Economy mode sent two. The test measured outgoing payloads without billing a provider. It does not predict cost or task accuracy on other sites.

## Choose what the model sees

The observation layer supplies the same target coordinates to local commands, planning, action and verification. Choose a mode for the session.

| Mode | What goes to the model | Best use |
|---|---|---|
| `--observe hybrid` (default) | Image plus a bounded list of visible controls when available | General tasks, including visual verification |
| `--observe ui` | Structured text only. No screenshots, video or OCR | Accessible forms, menus and text controls |
| `--observe screen` | Image only | Canvas apps, games and custom controls |

```bash
.venv/bin/python skydive.py --background --observe ui --bar
.venv/bin/python skydive.py --background-app TextEdit --observe ui --bar
.venv/bin/python skydive.py --desktop --observe hybrid --bar
```

The private browser reads visible DOM controls and uses a mutation observer to detect when a page settles. Native control reads the focused window or the selected inactive window through macOS Accessibility. Each entry includes a role, label, center coordinates and supported state such as focused, checked or disabled. Changes are prioritized on the next turn. Direct label commands look for a unique semantic match first. Hybrid mode can fall back to Apple Vision OCR. An explicit `--settle` overrides adaptive settling in request/response sessions.

UI-only mode requires Accessibility for Mac apps. It works without Screen Recording and uses function calling on OpenAI. It excludes Live, the legacy preview tool, image snapshots and the background thumbnail. A blank page or inaccessible controls can yield an empty list. The list is bounded, so long documents, embedded frames, obscured elements and custom controls can be incomplete. Use hybrid mode if you need visual evidence.

**Privacy.** UI-only mode can still send visible labels and page text to your provider. The collector skips password controls and omits editable field values. Task instructions, action history and visible text can contain sensitive information. In hybrid and screen modes, anything visible in the selected image may be sent, including content from other apps on selected displays.

### Multiple monitors

```bash
.venv/bin/python skydive.py --list-displays
.venv/bin/python skydive.py --display 2 --bar
.venv/bin/python skydive.py --display all --bar --hud
```

Desktop control defaults to the primary monitor. Choose a number to capture and target a single screen, or `all` to compose the whole desktop. Each monitor is normalized to logical points so left, upper, portrait and mixed-scale displays share one top-left coordinate system. Skydive rejects points in gaps and stops if the monitor layout changes. Restart it after rearranging monitors. Display selection governs pointer coordinates and captured images. Desktop keyboard input still goes to the focused app. Use a background target for independent input.

### Live WebRTC with H.264

Install the media dependencies (`requirements.txt` now includes `aiortc` and `av`) and verify the local real WebRTC loopback:

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/python skydive.py --webrtc-self-test --fps 30
.venv/bin/python skydive.py --webrtc-self-test --capture-backend sck --fps 60
```

The first self-test uses synthetic 320×240 frames. Adding `--capture-backend sck` captures the live desktop with ScreenCaptureKit at 60 fps instead. The self-test negotiates H.264 and Opus, exchanges H.264 frames, receives Opus audio frames, and sends a message over negotiated channel 0. For a remote peer, point Skydive at a signaling endpoint:

```bash
.venv/bin/python skydive.py --webrtc "https://signaling.example/session" --bar --mode auto --fps 30
# or: SKYDIVE_WEBRTC_URL=https://signaling.example/session .venv/bin/python skydive.py --bar --mode auto
```

**Signaling** is one JSON POST (`Authorization: Bearer` token optional via `--webrtc-token` / `SKYDIVE_WEBRTC_TOKEN`). The client sends `{"type":"ticket"|"session","protocol":1,"offer":{"type":"offer","sdp":"..."},"video":{"codec":"H264","fps":30,"bitrate":3000000},"audio":{"codec":"Opus","enabled":false},"channel":{"id":0,"label":"control","negotiated":true}}`. The server returns `{"session_id":"...","answer":{"type":"answer","sdp":"..."},"ticket_id":"...","expires_in":45}`. A `ticket` request may return 404/405; Skydive keeps the gathered offer and falls back to one live `session` POST. An expired ticket also falls back to a fresh single request.

**Media:** `ScreenVideoTrack` captures the selected desktop through native macOS **ScreenCaptureKit** by default (`--capture-backend auto`, or force `sck` / fallback `mss`). A dedicated NSRunLoop thread configures an `SCStream` with BGRA pixel format and `MinimumFrameInterval` set from `--fps` (default 60), keeping only the newest frame. The track composites a cursor arrow (pre-rendered BGRA stamp, unless `--no-composite-cursor`) and encodes every frame with H.264 (`setCodecPreferences` limits the video transceiver to H.264; libx264 is configured for low-latency baseline). `PCMAudioTrack` advertises Opus; it sends silence unless `--live-mic` is enabled. The control channel is created with `negotiated=true, id=0` on both peers, skipping DCEP. Frame telemetry is sent on that channel as `{"type":"frame_telemetry","frame":N,"wall_time":...,"monotonic":...,"rtt_ms":...,"modifiers":"none","confirmations":[...]}`. Measured end-to-end on the test Mac at 1512×982 and a 60 fps target: ~52.5 video frames/s received over WebRTC (ScreenCaptureKit captured ~45–57 fps while H.264 encoded). Multi-display `--display all` falls back to the mss capture path because the SCK fast path targets one selected display.

**Remote commands:** the runner sends `{"type":"user_task","id":"...","task":"...","context":"..."}` and executes messages shaped like `{"type":"action","id":"...","action":{"action":"click","x":10,"y":20}}` (or a normalized `action` object), replying with `{"type":"result","id":"...","ok":true,"result":"..."}`. Send `{"type":"final","text":"..."}` to finish, `{"type":"cancel"}` to stop, `{"type":"ping"}` / `{"type":"observe"}` for liveness and fresh UI context. This is a real WebRTC peer connection, but it is not LiveKit/OpenAI Skydive and requires your own signaling/media peer compatible with the protocol above.

### Stream a task to Gemini Live

Set `GEMINI_API_KEY` or `GOOGLE_API_KEY`. Live selects the Gemini provider and the `gemini-live-1` model. Override with `--model` if your account uses a different compatible Live model.

```bash
.venv/bin/python skydive.py --live --background --bar --hud
.venv/bin/python skydive.py --live --display all --bar
.venv/bin/python skydive.py --live --live-mic --display primary --bar
```

Live opens a multiplexed WebSocket per task (pre-warmed in the background for the first prompt) and sends the selected view at the configured frame rate — default one frame per second, `--fps N` / `SKYDIVE_FPS` for 0.2–60. Hybrid mode also sends UI context and lightweight frame telemetry at the start and after tool calls. This follows the [Gemini Live media protocol](https://ai.google.dev/gemini-api/docs/live-guide). The agent returns a transcript of the model's answer. Only `--live-mic` adds microphone audio. It requires Microphone permission, sends 16 kHz mono PCM, and does not capture system audio. Keep it off if you are talking to someone else. Higher frame rates increase upload and token use; `--economy` deduplicates frames.

The stream pauses during approvals and synchronous input operations. It stays active during explicit waits. Live uses the existing approval gate, Stop controls and action limit. It handles planning and verification in the same conversation and skips the local direct-command shortcut. It does not use the separate request/response verification pass. When the model cancels or interrupts a queued tool call, Skydive discards that call and checks the current screen again before continuing. If an input action was already executing, the run pauses so you can resume from a fresh observation. A disconnect ends the run. Check the result before retrying a partially completed task.

### Desktop typing

The default `--type-mode auto` inserts text at the focused selection through Accessibility. When the app does not expose writable selected text, Skydive backs up every readable item and format, pastes with Cmd+V, then restores the original clipboard. It stops before clearing the clipboard if it cannot copy an advertised format, and leaves a new clipboard alone if another app copied something during the paste. It never retries an ambiguous Accessibility write automatically.

Use `--type-mode accessibility` to require direct insertion with no clipboard fallback. Use `clipboard` to force protected paste or `unicode` to send one Unicode character per key event. App support varies. Paste briefly exposes text to clipboard history tools, and external clipboard changes cannot be made atomic. Background inputs use their own insertion methods.

## Features

- **Control discovery** combines macOS Accessibility, browser DOM data and optional images across selected monitors.
- **Native computer tool** — uses `tools: [{"type": "computer"}]` with current models (`gpt-6.2-sol` by default). Falls back to legacy `computer_use_preview` or a vision + function-calling loop for older models.
- **Anthropic-compatible provider** — optional `--provider anthropic` path speaks the Anthropic `/v1/messages` format (Claude, or gateways/proxies like opencode.ai). Uses a custom `computer` tool + screenshots, so any tool- and vision-capable model works.
- **Real mouse & keyboard control** — Quartz `CGEvent` backend: smooth cursor animation, left/right/middle clicks, double-clicks, drags, pixel scrolling, key combos, unicode typing.
- **Voice or text** — interactive REPL, one-shot tasks, or push-to-talk voice via OpenAI transcription.
- **Floating command bar** (`--bar`) — Skydive-style pill docked top-center. Click it or press `⌃⌥Space` to focus, type a command (Enter / Run) or use the 🎤 button; while the agent works it expands with live status (`Step 1: thinking…`, `click left at (400, 320)`, `type …`) and a Stop button, then shows Done / Stopped / Error before returning to idle. The bar uses `NSWindowSharingNone`, so it never appears in the screenshots sent to the model.
- **[Desktop overlays](#desktop-overlays-and-walkthroughs)** show proposed actions by default. Skydive hides the overlay before capturing the next observation.
- **Human override & safety**
  - During desktop automation, physical keyboard activity, moving the real mouse ≥30 px in one gesture, or clicking outside the command bar yields control. With the bar open during a model task, the run pauses so you can resume from a fresh screen with an optional correction. Otherwise it stops. Small jitter, bar clicks and mouse movement during the brief grace period after submitting a command are ignored. Disable mouse takeover with `--no-mouse-takeover`.
  - Press **Esc Esc** → agent stops.
  - **Ctrl+C** → stops.
  - Each input action is bound to the observation that produced it. Before posting, Skydive verifies the app/page identity, focused control, hit controls and nearby pixels. Changed targets are skipped so the next observation can refresh the plan. Only one input action runs per fresh observation.
  - High-impact activations and probable credentials, embedded instruction overrides or email-send tasks require confirmation even in auto mode or with `--yes`. Typed content is hidden from the approval summary when a credential is suspected.
  - Sensitive typed text (send, buy, sell, delete, pay, transfer, submit, confirm, trade, …) and CMD+Q require approval before executing: terminal prompt in CLI mode, or the bar switches to **Approve / Deny** buttons in `--bar` mode.
  - OpenAI `pending_safety_checks` are surfaced and require approval.
- **Action speed presets** — `deliberate`, `balanced`, `fast` and `fastest` (cursor animation + settle time), like Skydive's Action speed setting.
- **3-tier agent memory + task runtime** — rolling trajectory (last 8 steps + up to 3 frames, older frames pruned), JSON task scratchpad with model tools `write_note`/`read_notes`/`remember`, and persistent SQLite memory (`~/.config/skydive/agent_memory.sqlite3`) for preferences, app rules and past task summaries. Scratchpad, queue and long-term snippets are injected into prompts every step.
- **Priority task queue + mid-task interrupts** — planner milestones become queued tasks with `pending`/`in_progress`/`blocked`/`done` states. Typing a new request while a task runs (bar field stays editable while busy) preempts cleanly between atomic GUI actions; stop/cancel cancels, new requests run first and resume the interrupted queue afterward. Voice interrupts are transcribed asynchronously.
- **Reflection + screen diff** — after each GUI action, before/after pixel fingerprints and UI-control signatures are compared. Two unchanged attempts write a failure note to the scratchpad, mark the queue task blocked and inject reflection feedback so the model tries another path.
- **Extended system policy** — adapted from the Claude Desktop prompt collection (core behavior, agent operation, computer use, browser, memory, safety/permission rubric, visual/data design, code/project verification, skills/connectors/simulators, office documents, web research/runtime). Controlled by `--prompt-extensions full|compact|off` or `SKYDIVE_PROMPT_EXTENSIONS`; full is default.
- **Concurrency safety** — all OS mouse/keyboard actions serialize behind one `GUI_LOCK`; a perception worker periodically fingerprints the desktop target on its own thread; bar input/voice ingestion runs on a listener thread; long-term summaries/persistence use a worker pool.
- **Prompt pipeline features** — shared weekly `UsageMeter` with `/usage`, live-editable custom instructions via `/instructions` (`instructions.md`, mode 0600), human-input priority yielding before every input, "Checking this action for safety" status before approvals, and Live connection pre-warm, configurable FPS and frame telemetry.
- **Plan → act → verify loop for request/response providers** — OpenAI computer, OpenAI vision, Anthropic-compatible and Gemini requests are first classified (question vs action) and planned into milestones. Action jobs loop one observation at a time until every milestone is complete; a separate completion check rejects premature final replies and feeds missing items back. Vision/Anthropic/Gemini tool paths also support `open` app, `open_url`, `search_web` and `wait` with seconds. Default max steps: 100.
- **Local direct commands + Apple Vision OCR** (ported from OpenSkydive) — explicit commands like `Click Star`, `press command+f`, `type "hello"`, `scroll down`, `open Notes`, `draw an arrow from Title to Star` and `Clear marks` run locally without a model call. A single polite request (`Could you click the Star button?`) resolves a unique visible UI or OCR label. Direct commands also work without API credentials; OCR needs `pyobjc-framework-Vision` (in `requirements.txt`).
- **Safety modes** (ported from OpenSkydive) — `--mode review` (default; approve every input action), `--mode assist` (scroll, pointer moves, direct app launches and basic navigation keys auto-run; clicks, drags and typing need approval), `--mode auto` (routine input runs without prompts; high-impact and stale-target checkpoints still ask), `--mode guide` (never posts input; draws circles, boxes, arrows and notes instead), and `--mode legacy` (previous sensitive-keyword-only prompts). Desktop automation pauses while Terminal, System Settings, password managers or similar restricted apps are frontmost.

## Requirements

- macOS (tested on macOS 27, Python 3.14)
- OpenAI API key with access to a computer-use capable model (`gpt-6.2-sol` default), **or** an Anthropic-compatible endpoint credential (`ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`) whose model supports tools and image input
- Python 3.11+

## Install

```bash
cd ~/Developer/skydiveclone
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# edit .env and set OPENAI_API_KEY=sk-...
```

## Permissions (macOS)

The isolated browser needs neither Screen Recording nor Accessibility for page input or capture. For real desktop and native window control, grant these to the app that runs the script (Terminal, iTerm, VS Code, …):

1. **Screen Recording** for desktop or window images. Skip this for `--observe ui`.
2. **System Settings → Privacy & Security → Accessibility** → enable your terminal app (needed to move the mouse / press keys).
3. **Microphone** for voice input or `--live-mic`.

Quit and reopen the terminal app after granting permissions. Verify:

```bash
.venv/bin/python skydive.py --check
```

`--check` reports credential presence and checks the selected local target. It does not contact a hosted model.

## Providers

**OpenAI (default).** Set a real `OPENAI_API_KEY` in `.env`. Uses the Responses API `computer` tool (or `--preview` / `--vision`).

**Google Gemini.** Direct `generateContent` structured-action loop (no extra SDK). Plans the whole job into milestones, takes one desktop action per observation, and rejects premature `done` replies with a separate completion check until the task is actually finished. Supports `open`, `open_url`, `search_web`, `wait` with seconds, screenshots, clicks, typing and keys across apps. Set in `.env` or your shell:

```bash
GEMINI_API_KEY=...                        # or GOOGLE_API_KEY
SKYDIVE_GEMINI_MODEL=gemini-4-hydrogen         # optional; --model also works
.venv/bin/python skydive.py --provider gemini --model gemini-4-hydrogen "open Notes"
```

Requires a model that accepts image input and `responseJsonSchema` structured output.

**Anthropic-compatible.** For Claude or an Anthropic-format proxy/gateway. Set these in `.env` or your shell environment:

```bash
SKYDIVE_PROVIDER=anthropic
ANTHROPIC_AUTH_TOKEN=...                         # or ANTHROPIC_API_KEY
ANTHROPIC_BASE_URL=https://opencode.ai/inference/go/anthropic
SKYDIVE_ANTHROPIC_MODEL=deepseek-v4.1-flash
```

- Auth: `ANTHROPIC_AUTH_TOKEN` (sent as `Authorization: Bearer`) takes precedence over `ANTHROPIC_API_KEY` (sent as `x-api-key`). `ANTHROPIC_BASE_URL` defaults to `https://api.anthropic.com`.
- Provider auto-selection (`--provider auto`, default): uses OpenAI when a real `OPENAI_API_KEY` is set (the `.env.example` placeholder is ignored); otherwise falls back to Anthropic credentials if present. Override with `--provider openai|anthropic`.
- Model: `--model NAME` or `SKYDIVE_ANTHROPIC_MODEL` (also falls back to `ANTHROPIC_MODEL`, then `claude-sonnet-4-5`). A trailing Claude Code context suffix like `[1m]` is stripped automatically.
- Gateway headers: requests send a per-conversation `x-opencode-session` UUID (override with `SKYDIVE_SESSION_ID`) and `User-Agent: skydive-clone/1.0`, which opencode Go requires for routing. OpenAI keys must start with `sk-`; an `oc_...` token placed in `OPENAI_API_KEY` is ignored and should live in `ANTHROPIC_AUTH_TOKEN` instead.
- The Anthropic loop sends the screenshot as a base64 image block plus a custom `computer` function tool (`click`, `type`, `keypress`, `scroll`, …). The model must support **tools + image input**; text-only models will return a 400 with a hint.
- `--preview` / `--vision` are OpenAI-only. `--voice` still needs `OPENAI_API_KEY` for transcription.
- Keep tokens out of git: `.env` is ignored. Prefer exporting credentials in your shell over committing them.

## Usage

One-shot task:

```bash
.venv/bin/python skydive.py "Open Safari and search for OpenAI computer use docs"
```

Interactive REPL (type task, `/quit` to exit):

```bash
.venv/bin/python skydive.py
```

Voice push-to-talk:

```bash
.venv/bin/python skydive.py --voice
```

For a guided session with manual steps, run

```bash
.venv/bin/python skydive.py --bar --mode guide
```

Command bar mode (stays open and accepts commands repeatedly):

```bash
.venv/bin/python skydive.py --bar
```

- Pill appears top-center. Click the text field or press **⌃⌥Space**; type a command and press Enter (or Run).
- While running it expands: orange `● Step N: thinking…` / action lines, Stop button replaces Run; Stop cancels the task. Real mouse takeover is enabled by default on the desktop.
- After Done / Stopped / Error it reverts to idle after 6 seconds. Type `/quit` in the bar (or Ctrl+C in the terminal) to exit.
- 🎤 button records push-to-talk audio; transcription needs an OpenAI key (`OPENAI_API_KEY`), otherwise the bar reports that voice requires it.
- When an action needs approval, the bar shows **Approve** and **Deny**. Auto mode skips routine prompts while keeping high-impact, suspicious-content and stale-target checkpoints. During a model task, **Pause** yields control and **Resume** checks the current screen with an optional correction.
- The bar is excluded from screen captures by default. Set `SKYDIVE_BAR_CAPTURABLE=1` to make it visible in `screencapture` for visual debugging only.

### Speed

The request/response loop times model calls, settling and capture separately. Multiple displays can increase image size and encoding time.

Every step logs its breakdown, e.g.:

```
[step 02] api 3.4s · settle 0.45s · capture 0.04s
```

Ways to make it faster:

- `--speed fast` — shorter cursor animation, 0.25 s settle, no typing delay. `--settle 0.2` overrides settle directly.
- The prompt tells the model not to narrate before tool calls and to issue one input action per fresh observation. This adds verification steps but prevents stale clicks after a layout or focus change.
- Use `--observe ui` or `--economy` when supported targets allow text-only control observations. See [Reduce API usage](#reduce-api-usage) for the tradeoffs.
- Check the `api` number: if it is 3–5 s per step, the model/proxy is the cost — try a faster model with `--model NAME` (your provider may offer others). Settle/capture should be well under 1 s combined.
- Reduce steps: explicit commands ("open Notes and type …") take fewer round trips than vague ones.

### Flags

| Flag | Meaning |
|---|---|
| `--provider auto\|openai\|anthropic\|gemini` | API provider (default `auto`: OpenAI if keyed, else Anthropic-compatible, else Gemini) |
| `-m, --model NAME` | Model override (OpenAI default `gpt-6.2-sol`; Anthropic default `claude-sonnet-4-5`; Gemini default `gemini-4-hydrogen`) |
| `--speed deliberate\|balanced\|fast\|fastest` | Cursor animation + settle speed (default `balanced`) |
| `--steps N` | Max model steps per task (default 100) |
| `--settle SECONDS` | Override adaptive waiting after actions |
| `--economy` / `--no-economy` | Enable or disable adaptive media use. Set `SKYDIVE_ECONOMY=true` for a persistent default |
| `--max-images N` | Per-task image upload limit |
| `--observe hybrid\|ui\|screen` | Control context and images, UI data alone or images alone |
| `--list-displays` | Print display numbers and canvas coordinates |
| `--display primary\|all\|N` | Select the desktop canvas |
| `--live` | Stream task video to Gemini Live |
| `--live-mic` | Add microphone audio to a Live session |
| `--fps N` | Live video frame-rate target, 0.2–60 (default 1 Gemini, 60 WebRTC) |
| `--webrtc URL` | Use real WebRTC live mode (H.264 video, Opus audio, channel 0) with a signaling endpoint |
| `--webrtc-fps N` | WebRTC capture/encode frame rate, 1–60 (default 60) |
| `--webrtc-bitrate BPS` | H.264 target bitrate, 500000–12000000 |
| `--no-composite-cursor` | Do not draw the cursor arrow into WebRTC frames |
| `--capture-backend auto\|sck\|mss` | WebRTC frame source: ScreenCaptureKit auto-fallback, force SCK, or legacy mss |
| `--webrtc-self-test` | Local WebRTC H.264/Opus/channel-0 loopback check, then exit |
| `--background` | Run in a fresh headless Chromium browser with independent input |
| `--background-app NAME` | Target one open, inactive app window using Accessibility |
| `--desktop` | Use the real Mac desktop |
| `--snapshot PATH.png` | Save the background view after each successful task |
| `--hud`, `--no-hud` | Desktop action cues default to on. Background preview defaults to off. |
| `--memory`, `--no-memory` | Use recent context and saved preferences in the bar (default on) |
| `--bar` | Open the floating top-center command bar (hotkey `⌃⌥Space`, text/voice input, live run status, Stop) |
| `--voice` | Speak tasks with push-to-talk (records → transcribes) |
| `--vision` | Force vision + function-calling loop (for models without computer tool) |
| `--preview` | Force legacy `computer_use_preview` tool (use with `--model computer-use-preview`) |
| `--type-mode auto\|accessibility\|clipboard\|unicode` | Desktop text insertion strategy. Default is `auto` |
| `--image-format jpeg\|png` | Screenshot encoding (default `jpeg`, q85 4:4:4; `png` is lossless but much larger) |
| `--mode review\|assist\|auto\|guide\|legacy` | Safety mode (default `review`: approve every input action; `guide` only marks the screen) |
| `--no-exact-labels` | Disable the unique exact-label shortcut for polite requests |
| `--no-direct` | Send every request to the model planner instead of running direct commands locally |
| `--no-confirm` | Disable keyword-based approval prompts (modes other than `legacy` still apply mode rules) |
| `--auto-approve` | Alias for `--mode auto`. Runs routine input without prompts and keeps high-impact and provider safety prompts. |
| `--yes` | Auto-approve input actions and provider safety checks. High-impact checkpoints, restricted-app blocks and guide mode remain active (dangerous). |
| `--no-mouse-takeover` | Don't yield control on real mouse movement or clicks (keyboard takeover, Esc Esc, Stop and Ctrl+C still work) |
| `--instructions "..."` | Extra persistent instructions for the model |
| `--check` | Environment/permission diagnostics, then exit |

### Environment variables / `.env`

See [.env.example](.env.example): `OPENAI_API_KEY`, `SKYDIVE_MODEL`, `SKYDIVE_VISION_MODEL`, `SKYDIVE_TRANSCRIBE_MODEL`, `SKYDIVE_SPEED`, `SKYDIVE_STEPS`, `SKYDIVE_SETTLE`, `SKYDIVE_IMAGE_FORMAT`, `SKYDIVE_TYPE_MODE`, `SKYDIVE_INSTRUCTIONS`, plus Anthropic-compatible settings `SKYDIVE_PROVIDER`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL`, `SKYDIVE_ANTHROPIC_MODEL`, `SKYDIVE_MAX_TOKENS`.

Persistent custom instructions can also live in `~/.config/skydive/instructions.md` (e.g. "Save exports to ~/Desktop/Reports"), or be edited live from the bar with `/instructions`. Additional env vars: `SKYDIVE_FPS`, `SKYDIVE_USAGE_METER`, `SKYDIVE_WEEKLY_TOKEN_BUDGET`, `SKYDIVE_WEBRTC_URL`, `SKYDIVE_WEBRTC_TOKEN`, `SKYDIVE_WEBRTC_FPS`, `SKYDIVE_WEBRTC_BITRATE`, `SKYDIVE_WEBRTC_TICKET_TTL`, `SKYDIVE_COMPOSITE_CURSOR`, `SKYDIVE_WEBRTC_TELEMETRY`, `SKYDIVE_CAPTURE_BACKEND`.

## How it works

```
skydive.py        CLI, REPL, voice loop, task lifecycle
config.py         Settings, .env loading, speed presets, system prompt
background.py     Private Chromium session and shared background input interface
background_mac.py ScreenCaptureKit window capture + Accessibility controls
displays.py       Monitor layout, gap checks and global point conversion
screen.py         Per-display capture, composition and JPEG/PNG encoding
ui_state.py       Accessibility and DOM observations, change detection and settling
typing_mac.py     Direct Accessibility edits and multi-format pasteboard backup
live_agent.py     Gemini Live WebSocket, media streams and function responses
media_budget.py   Exact image comparisons and optional local microphone filtering
usage.py          Per-task transport counters and image budget
agent.py          OpenAI Responses API loops:
                    ComputerAgent  — {"type":"computer"} / computer_use_preview
                    VisionAgent    — chat vision + `computer` function tool
anthropic_agent.py  Anthropic Messages API loop (Claude / Anthropic-format proxies):
                    image block + custom `computer` tool_use / tool_result
gemini_agent.py     Google Gemini generateContent loop (stdlib HTTPS):
                    screenshot + structured JSON action schema (click/type/done/…)
commands.py       local parser for explicit English commands (and polite exact-label requests)
labels.py         screen-label model, loose lookup and exact-label matching
vision_ocr.py     Apple Vision OCR → point-coordinate labels (no permissions beyond capture)
mac_apps.py       foreground restricted-app guard + safe app launcher
direct.py         local direct-command/exact-label fast path (no API call, still safety-gated)
executor.py       action dict → selected input backend + HUD/guide marks + safety review
input_mac.py      Quartz CGEvent mouse/keyboard (private event source)
safety.py         AbortController (Esc Esc, mouse takeover) + SafetyGate approvals
overlay.py        Click-through AppKit HUD subprocess (pointer ring, notes, highlights)
bar_memory.py     Session history and explicitly saved preferences for each target
bar.py            Floating command-bar subprocess (pill window, hotkey, text field, mic,
                  live status) + CommandBar client used by skydive.py
voice.py          Push-to-talk recording + OpenAI transcription
tests/            Offline tests (no network, no real input, no API key)
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Offline tests cover Quartz event construction (clicks, double-clicks, drags, scrolling sign/chunking, key combos, plain-key flags, unicode typing), Retina coordinate scaling/clamping, sensitive-action detection and approver callbacks, OpenAI agent loops with a fake client (modern `computer` tool, legacy preview tool + safety checks, vision function calling), the Anthropic-compatible loop (message/tool_result shape, image blocks, session header, error mapping), provider auto-selection, status callbacks for the bar, mouse-takeover filtering, and abort handling.

Background tests also cover target isolation, approval, cancellation and simulated native controls. Browser tests run on local fixtures and skip if Chromium is missing.

OpenAI desktop step loop in hybrid mode

1. Collect controls and an image of the selected desktop canvas in logical points.
2. Send task + screenshot to `responses.create` with `tools=[{"type":"computer"}]`.
3. For each desktop action, check for cancellation, show the proposed action, then request any required approval. Execute the action or wait for **Next** in guide mode. Hide the HUD before the next observation.
4. Return `computer_call_output` with the screenshot (and any acknowledged safety checks) using `previous_response_id`.
5. Repeat until the model replies without tool calls, max steps reached, or the user aborts.


## Safety

Desktop mode controls your real mouse and keyboard. Both background modes keep the approval gates.

- Default `--mode review` pauses before **every** input action; `--mode assist` auto-runs scroll/move/navigation keys and still asks before clicks, drags and typing. `--mode legacy` restores sensitive-keyword-only approval. `--mode guide` never posts input and only draws marks.
- `--mode auto` and `--auto-approve` run routine input without prompts. High-impact clicks and shortcuts, probable credentials, suspicious instruction-override text and email-send tasks still trigger a checkpoint. Provider safety checks still require approval. `--yes` also accepts provider safety checks, while checkpoints remain active.
- Each input action is bound to the observation that produced it. Before posting, Skydive checks the active app or page, focused control, hit controls and nearby pixels. Only one input action runs per fresh observation. If the target moved, changed, lost focus or became disabled, the action is skipped and the next observation refreshes the plan.
- Desktop mouse movement or clicking and keyboard activity yield control to you. With the bar open during a model task, the run pauses and lets you resume from the current screen with an optional correction. Otherwise it stops. In background sessions, use the bar **Pause** and **Resume** controls.
- In Gemini Live, cancelled or interrupted tool calls are discarded. If an input action was already executing, the run pauses and resumes with a fresh observation.
- Desktop automation pauses in restricted foreground apps (Terminal, iTerm, System Settings, password managers, …) even with `--yes`.
- The system prompt forbids opening Terminal/System Settings or entering secrets unless you explicitly provided them in the task.
- Use Ctrl+C, Stop or Esc Esc to cancel. Physical mouse and keyboard takeover apply to desktop mode. Background targets keep independent input and stop on unsupported actions.
- `--yes` and `--no-confirm` remove some guardrails. Do not use them unattended on sensitive apps (trading, banking, email, messaging).

## Limitations vs OpenAI Skydive

- **Button outlines** depend on available label or control bounds. Coordinate-only clicks use a ring.
- **Costs** depend on the provider, observation size and session length. Live sends frames even while the model is thinking.
- **Safety checks** are local heuristics plus provider checks. They do not provide Skydive's full real-time two-tier model classifier, so review consequential tasks before choosing auto mode.
- **Streaming scope** includes both Gemini Live WebSocket and a real `--webrtc URL` transport with native ScreenCaptureKit 60 fps capture, H.264 video, Opus audio, pre-negotiated channel 0, pre-warmed ticket offers and frame telemetry. Handshake tuning is provided by aiortc rather than Chrome flags, LiveKit/OpenAI Skydive's hosted service is not reproduced, and a compatible signaling peer is required. ScreenCaptureKit fast path is single-display; `--display all` uses mss. A continuous speech-intent model is only active with `--live --live-mic`-style streaming; bar push-to-talk records and transcribes a clip. Use `--webrtc-self-test` to verify the local WebRTC media path and `--capture-backend sck` to force ScreenCaptureKit.
- **Model access**: `gpt-6.2-sol` requires access on your API key. If unavailable, try `--model computer-use-preview --preview`, or `--vision` with a vision model.
- **Anthropic-compatible models**: the proxy path uses ordinary tool use, not Anthropic's built-in computer-use tool, and only works with models that accept both images and tool calls. Reasoning/vision quality varies by model.

## Troubleshooting

- **Screen is all black in `--check`** → Screen Recording not granted for this terminal/process; enable and restart the app.
- **Nothing moves / no clicks** → Accessibility not granted; enable and restart the app.
- **`Error: Model or tool unavailable (404)`** → key lacks access; try another `--model`, `--preview --model computer-use-preview`, or `--vision --model gpt-6.2-sol`.
- **Anthropic 401/403** → check `ANTHROPIC_AUTH_TOKEN` (or `ANTHROPIC_API_KEY`) and `ANTHROPIC_BASE_URL`; run `--check` to see which provider/credential was picked.
- **Anthropic 404** → wrong base URL or model id; use `--model <raw-model-id>` (no `[1m]` suffix).
- **Anthropic 400 mentioning image/tool content** → the model behind the proxy does not accept images and tools; pick a vision-capable, tool-capable model on that endpoint.
- **Clicks land slightly off** → run `--check` to confirm scale; override settle with `--settle 1.0` if UI is slow.
- **Overlay never appears** → try `--desktop --bar --hud`, switch to an unrestricted app, and enter `note "Overlay test"`. Check that the app running Python can create windows.
- **Command bar not visible in screenshots** → expected: the pill uses `NSWindowSharingNone` so the agent never sees it. Use `SKYDIVE_BAR_CAPTURABLE=1` only for visual debugging.
- **Command bar mic says voice needs OPENAI_API_KEY** → transcription uses OpenAI audio models; add an OpenAI key or keep typed commands.
- **Command bar stops after submit** → desktop takeover may have fired. Choose a background target if you want to keep using your mouse.
- **Abort listener warning** → Accessibility missing; Ctrl+C still works.
