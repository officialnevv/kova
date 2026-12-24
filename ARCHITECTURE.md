# Kova — Architecture & Design Blueprint

## 1. Vision
Kova is a personal, cross-device AI assistant across **Android Phone**, **Windows PC**, and **Linux Laptop**:
- **No "chats" paradigm:** One continuous, human-like memory that remembers what you tell it across time and devices.
- **Full PC agency ("as if I'm actually there"):** Fast background/API controls when possible, full visual GUI + PowerShell control (Windows MCP) when needed, without ever alt-tabbing out of fullscreen games.
- **Humane, invisible UX:** No bloated apps, no device dashboards, no permanent permission screens—just shout *"Hey Kova"* at your PC or hold the power button on your phone.

---

## 2. System Topology
Devices communicate over the user's existing **Tailscale** network (managed by the user, assumed on).

```text
                ┌──────────────────────────────────────────┐
                │            Android Phone                 │
                │  ┌────────────────────────────────────┐  │
                │  │ Termux: Brain (FastAPI + SQLite)   │  │
                │  │  • agy CLI / Gemini Helium (Low)   │  │
                │  │  • Continuous Memory & Tasks       │  │
                │  │  • Presence & Action Router        │  │
                │  │  • Wake-on-LAN (on home Wi-Fi)     │  │
                │  └─────────────────┬──────────────────┘  │
                │            localhost                     │
                │  ┌─────────────────┴──────────────────┐  │
                │  │ Kotlin APK: android-overlay/       │  │
                │  │  • Power-Button Voice Overlay      │  │
                │  │  • Social Notification Listener    │  │
                │  │  • Direct Reply & Notifications    │  │
                │  └────────────────────────────────────┘  │
                └──────────────┬───────────────┬───────────┘
                     Tailscale │               │ Tailscale
          ┌────────────────────▼──┐         ┌──▼────────────────────┐
          │      Windows PC       │         │     Linux Laptop      │
          │  • Rust Tray & Pill   │         │  • Lightweight Linux  │
          │  • openWakeWord       │         │    MCP Agent          │
          │  • STT / TTS / Audio  │         │  • Shell, Files, Git, │
          │  • Windows MCP        │         │    Clipboard, Stats   │
          └───────────────────────┘         └───────────────────────┘
```

---

## 3. Component Breakdown

### A. The Brain (`brain/` — Python + FastAPI + SQLite in Termux)
Runs inside **Termux** on Android (`termux-wake-lock` + Unrestricted battery).
- **Model:** **Gemini Helium** via `agy` CLI (`Low` effort by default for snappy, low-latency responses; escalates to `Medium`/`High` only for complex multi-step GUI control or troubleshooting).
- **Natural Speech Output:** Every turn produces structured output (`{ "speech": null | "...", "subtitle": "...", "actions": [...] }`). Kova speaks only when a human would; simple actions stay silent with a subtle tick.
- **"No-Chats" Continuous Memory (`brain/data/brain.db` — SQLite + FTS5):**
  1. `events` — Rolling stream of the last ~25 interactions across all devices (shared immediate context).
  2. `facts` — Durable knowledge about you, people, projects, and preferences. A lightweight background pass extracts new facts and **updates/replaces** outdated ones.
  3. `memories` — Daily/topic summaries with Helium-generated tags/keywords indexed via SQLite FTS5 for fast recall (*"What was that gift idea I mentioned last week?"*), upgradable to `sqlite-vec` later if needed.
  4. `tasks` — Structured requests from friends and reminders (`{person, source_app, description, due_at, status, reply_handle}`).
- **Presence & Smart Routing:** Tracks whether you're active at your Windows PC, Linux Laptop, or away on Phone—routes alerts to whichever device you're actually using.
- **Background Connectors:** Spotify Web API (silent playback), Wake-on-LAN sender (home Wi-Fi), scheduler/watchers for multi-step flows.

### B. Windows PC Agent (`pc-agent/` — Rust + Windows MCP)
Runs in the logged-in Windows user session (startup tray app, **not** a Session 0 Windows Service, so it can access audio/screen/desktop).
- **Always-On Voice:** Local `openWakeWord` (*"Hey Kova"*, always on) + `Silero VAD` (via ONNX `ort` + `cpal`), fast STT/TTS, and smooth **audio ducking** (~40–50% dip while listening/speaking).
- **Follow-up Window:** Stays quietly open ~6 seconds after replying so you can follow up without repeating the wake word. Saying **"Stop"** immediately cuts off speech/action.
- **Three Control Layers:**
  1. *Silent / API:* Spotify Web API, per-app Windows volume (`pycaw`/Win32), media controls, clipboard sync.
  2. *Headless OS:* PowerShell, filesystem, app/game URI launchers (e.g., Epic Games Rocket League URI).
  3. *Full Visual GUI:* **Windows MCP** (screenshots + mouse/keyboard) for any app without a CLI/API.
- **Fullscreen Handling:** Automatically detects fullscreen-exclusive apps (`SHQueryUserNotificationState`). No manual "Game Mode" toggle—in fullscreen-exclusive games, Kova simply runs **audio-only** and never steals window focus.
- **UI (Bottom-Center Pill & Toasts):**
  - Solid neutral dark charcoal (`#141414` / `#1C1C1C`, `1px` `#2C2C2C` border, **no glass/blur**) + native **Windows Accent Color**.
  - Idle: 0 pixels. Active: compact click-through pill (`WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_TOPMOST`) slightly above the taskbar.
  - Typed quick bar via global hotkey (`Alt+Space`) for quiet late-night use.
  - Subtle corner toast for incoming friend requests/reminders when you're at the desk.
- **Remote Boot Flow:** Supports Wake-on-LAN + Windows Auto-Login so Kova can boot the PC from off, auto-start `pc-agent` + Windows MCP, and execute workflows unattended.

### C. Minimal Android Overlay (`android-overlay/` — Kotlin + Jetpack Compose)
Visual reference on Figma (`kova` page): `https://www.figma.com/design/yWkNJSbc8ucEzOBV1BD5b0/Untitled?node-id=99-109`
- **Theme:** Solid neutral dark charcoal (`#141414` / `#1C1C1C`, no glass/blur) + native **Material You (`dynamicDarkColorScheme`)** + Kova vector logo mark.
- **3 Minimal Surfaces:**
  1. **Power-Button Overlay (`ACTION_ASSIST`):** Ultra-minimal, compact bottom sheet over any app—**pure voice-only** (no Type button, no bulky boxes). Shows Kova mark + compact inline waveform + brief natural reply, then vanishes.
  2. **First-Time Setup (Shown Once):** Clean `Meet Kova` screen asking for the 3 permissions (`Default Assistant`, `Message Access`, `Microphone`) once on install—never shown again.
  3. **App Icon Screen (Minimal Settings):** Whitelisted social app toggles (WhatsApp, Discord, Instagram, Telegram), Voice & Behavior (`Natural`, 6s follow-up), and a quiet Memory & Open Requests view. **No device dashboards, no `[Wake]` buttons, no permission checklists.**
- **Background Social Engine:** `NotificationListenerService` watches only whitelisted apps, forwards to `localhost` Termux Brain for Helium (Low) triage (ignores chatter/memes, extracts real requests), holds native **Direct Reply** handles so you can reply from phone *or* PC, and posts native Android notifications.

### D. Linux Laptop Agent (`laptop-agent/`)
Lightweight MCP server exposing shell, filesystem, git/dev status, clipboard, and battery/system stats to the Brain.

---

## 4. Target Reference Scenarios (End-to-End Acceptance Tests)
1. **Mid-Game (Rocket League):** Shout *"Hey Kova, play Starboy on Spotify and turn Rocket League down"* → silent Spotify API + per-app volume drop, confirmation tick, zero alt-tab.
2. **In Bed → Lobby:** Friend texts *"yo hop on rocket league"* → hold phone power button: *"Tell him I'm getting on, boot my PC, open Rocket League, and accept his invite"* → Direct Reply sent → WoL wakes PC → Auto-Login → Epic URI launches game → watch loop accepts invite → phone notification.
3. **Social Triage:** Group chat memes ignored; *"Send PDF notes before 9pm"* extracted as a task and shown as a subtle PC toast (if at desk) or phone notification (if away).
4. **No-Chats Recall:** Tell Kova on your phone Monday about Sami's birthday gift → ask on your PC 9 days later → instant recall.
5. **Cross-Device Laptop:** From PC or phone, *"Pull latest on my laptop and check if tests pass"* or *"Copy my PC clipboard to my laptop."*
