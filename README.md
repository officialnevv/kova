# Kova

Personal cross-device AI assistant running across **Android**, **Windows PC**, and **Linux Laptop**—designed to feel like one continuous, human assistant rather than chat threads.

## Core Structure

```text
kova/
├── ARCHITECTURE.md   # Full system design, UI spec, and core decisions
├── ROADMAP.md        # 5-Tier Pyramid Priority build plan (step-by-step)
├── GEMINI.md         # Rules for building Kova piece by piece
├── brain/            # Python FastAPI + SQLite memory + agy CLI (Helium Low) in Termux
├── pc-agent/         # Rust tray + bottom-center pill + wake-word + Windows audio + Windows MCP
├── android-overlay/  # Minimal Kotlin APK (Power-button voice overlay + Social listener/reply)
└── laptop-agent/     # Lightweight Linux MCP agent
```

## Starting Development on Windows PC

1. Clone this repo on your Windows PC.
2. Open it in Antigravity with **Gemini Neon (High)**.
3. Start with:
   > *"Read `ARCHITECTURE.md` and `ROADMAP.md`. Let's start Tier 1, Step 1.1 slowly and verify it before moving on."*
