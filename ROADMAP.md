# Kova — Pyramid Priority Roadmap

Build **bottom-up**, one small step at a time. Each tier must be understood, tested, and solid before stacking the next one.

```text
                      /\
                     /  \     Tier 5 · Full Magic & Cross-Device
                    /    \    (Wake-to-lobby chains, invite watcher, Linux laptop MCP)
                   /------\
                  /        \    Tier 4 · Social & Proactive
                 /          \   (NotificationListener, Direct Reply, Triage, Reminders)
                /------------\
               /              \   Tier 3 · Invisible PC Experience (Rust)
              /                \  (Bottom-center pill, openWakeWord, STT/TTS, Spotify/Audio)
             /------------------\
            /                    \  Tier 2 · Hands & Phone Voice Overlay
           /                      \ (Windows MCP + WoL + Minimal Kotlin Power-Button APK)
          /------------------------\
         /                          \  Tier 1 · Rock-Solid Base (START HERE)
        /____________________________\ (FastAPI Brain + agy/Helium Low + SQLite "No-Chats" Memory)
```

---

## Tier 1 · Rock-Solid Base (The Brain)
*Goal: A working, testable Brain that talks to Gemini Helium (`Low`) and remembers you across restarts—zero UI, zero voice yet.*

- [x] **1.1** Scaffold `brain/` (Python FastAPI) with a `/health` endpoint and `/ask` endpoint that calls `agy` CLI (Gemini Helium `Low`) and returns structured `{ speech, subtitle }`.
- [x] **1.2** Add SQLite (`brain/data/brain.db`) with the `events` rolling stream (last ~25 messages) so context persists across restarts with zero "chat threads".
- [x] **1.3** Add `facts` table + background extraction/update pass so Kova learns durable facts about you and updates them when things change.
- [x] **1.4** Add `memories` (SQLite FTS5 + Helium-generated tags/keywords) and `tasks` table so Kova can recall past topics and track open requests.
- [x] **1.5** Run `brain/` inside **Termux** on your phone (`termux-wake-lock`) and verify `/ask` works from both your phone (`localhost`) and your Windows PC over Tailscale.

---

## Tier 2 · Hands & Minimal Phone Overlay
*Goal: Kova can control your Windows PC "as if you're there" and you can summon Kova by holding your phone's power button.*

- [x] **2.1** Set up **Windows MCP** on your Windows PC and connect it to the Brain via `devices/mcp_bridge.py` (test: *"Check free space on D: drive"*, *"Open Notepad"*).
- [x] **2.2** Add **Wake-on-LAN** (`devices/wol.py`) + Windows Auto-Login test (verify booting PC from off and auto-connecting to Brain).
- [ ] **2.3** Build `android-overlay/` (Kotlin + Jetpack Compose, solid dark charcoal + Material You):
  - First-time 1-page permission onboarding (shown once).
  - Ultra-minimal, compact **Power-Button Voice Overlay** (`ACTION_ASSIST`, pure voice, no Type button) talking to `localhost` Termux Brain.

---

## Tier 3 · Invisible PC Experience (Rust)
*Goal: Shout "Hey Kova" at your PC anytime—including mid-game in Rocket League—with zero alt-tabbing.*

- [ ] **3.1** Build minimal **Rust** Windows tray app with the solid dark charcoal **bottom-center floating pill** (`WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_TOPMOST`) using Windows Accent Color.
- [ ] **3.2** Add local **openWakeWord** (*"Hey Kova"*) + **Silero VAD** + STT/TTS + audio ducking + 6s follow-up window + `"Stop"` barge-in.
- [ ] **3.3** Add automatic fullscreen-exclusive detection (`SHQueryUserNotificationState` → audio-only, no focus steal) + `Alt+Space` typed quick bar.
- [ ] **3.4** Wire **silent background controls**: Spotify Web API + per-app Windows volume (`pycaw`/Win32) + PC presence reporting to Brain.

---

## Tier 4 · Social & Proactive
*Goal: Kova quietly watches whitelisted social apps, filters noise, reminds you at the right device, and replies when you ask.*

- [ ] **4.1** Add `NotificationListenerService` + social app whitelist toggles in `android-overlay/`.
- [ ] **4.2** Add Helium (`Low`) triage in `brain/social/triage.py` (ignore memes/chatter, extract actionable friend requests into `tasks`).
- [ ] **4.3** Wire **Direct Reply** (`brain/social/reply.py` → Android notification reply handle) so *"tell him yes"* works from both phone and PC.
- [ ] **4.4** Add presence-aware notifications (PC corner toast when at desk, native Android notification when away) + timed reminders.

---

## Tier 5 · Full Magic & Cross-Device
*Goal: Chained unattended workflows and Linux laptop integration.*

- [ ] **5.1** Add `laptop-agent/` (lightweight Linux MCP server) for shell, files, git status, and cross-OS clipboard sync.
- [ ] **5.2** Build chained workflow engine (`services/scheduler.py`) for multi-step goals: `Direct Reply → Wake-on-LAN → Wait for PC online → Launch Epic/Steam game → Screen watch loop → Accept invite → Notify phone`.
- [ ] **5.3** Polish: dynamic Helium effort escalation (`Low` → `Medium`/`High` for tricky GUI tasks), confirmation prompts for destructive actions, and daily memory consolidation.
