# Kova — Project Rules

## How We Build
1. **Pyramid Priority:** Always build from the bottom of `ROADMAP.md` upward (Tier 1 → Tier 5). Do not skip ahead or scaffold future tiers prematurely.
2. **Slow, Piece-by-Piece Execution:** Tackle **one small step at a time**. Briefly explain *what* the piece does and *why* it's structured that way, build the smallest clean version, and **verify it works** with the user before moving to the next step.
3. **Zero Bloat / YAGNI:** Keep files, dependencies, and UI minimal. Never add dashboards, extra settings, or abstractions that weren't asked for.

## Product & Design Guardrails
- **Humane & Voice-First:** Never add device-status dashboards or manual "[Wake]" buttons—the user talks to Kova for those. Permissions are asked once on first install and never shown again.
- **No Chats:** One continuous cross-device memory (`brain.db`), never a list of chat threads.
- **Natural Speech:** Kova returns `speech: null | "short natural reply"`. Speak only when a human would; for simple silent actions (pause music, change volume), just do it with a subtle confirmation tick.
- **Visual Theme:** Solid neutral **dark charcoal** (`#141414` / `#1C1C1C`, crisp `1px` `#2C2C2C` borders, **no glass/blur**) + native OS system accent (**Windows Accent Color** on PC, **Material You** on Android).
- **Android Power-Button Popup:** Ultra-minimal, compact, **pure voice-only** (no Type button, no bulky activity boxes).
- **Windows Fullscreen Safety:** Never steal window focus in fullscreen games. In fullscreen-exclusive apps, run silently (audio cues + voice only) with no manual "Game Mode" toggle.
- **Networking:** Tailscale is managed by the user and assumed active across devices—keep networking code clean and free of unnecessary Tailscale boilerplate.
