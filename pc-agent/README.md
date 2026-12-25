# Kova PC Agent (`pc-agent/`)

Invisible, native Win32/WASAPI Windows companion for Kova (Tier 3).

## Build & Run

```powershell
cd pc-agent
cargo test
cargo build --release
.\start-kova.ps1
```

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `KOVA_BRAIN_URL` | `http://100.71.26.49:8000` | Termux Brain base URL over Tailscale |
| `KOVA_MODELS_DIR` | `%LOCALAPPDATA%\Kova\models` | Folder for optional ONNX voice models |
| `KOVA_PC_CONTROL_BIND` | `100.67.152.18:8766` (fallback `127.0.0.1:8766`) | Local HTTP control server bind address |
| `KOVA_PC_MCP_TOKEN` | Read from `%USERPROFILE%\.windows-mcp\config.toml` (`[server].auth_key`) | Bearer token for `/health`, `/volume`, `/clipboard` |

## Optional Local ONNX Voice Models

Drop these ONNX files into `%LOCALAPPDATA%\Kova\models\` for always-on `"Hey Kova"` + neural VAD:
- `silero_vad.onnx` (falls back cleanly to energy VAD if absent)
- `melspectrogram.onnx`, `embedding_model.onnx`, `hey_kova.onnx` (openWakeWord pipeline; `Alt+Space` & tray stay active if absent)

## Controls & Endpoints

- **System Tray:** Right-click the Kova mark icon → `Quick Ask (Alt+Space)`, `Test Pill`, `Quit`.
- **Global Hotkey:** `Alt+Space` opens the compact dark-charcoal bottom-center input bar (`Enter` submits, `Esc` or blur hides).
- **Fullscreen Safety:** Automatically suppresses pill & corner toasts during fullscreen-exclusive games (`SHQueryUserNotificationState`), running audio-only with zero focus stealing.
- **Local Control HTTP Server (`Authorization: Bearer <token>`):**
  - `GET /health`
  - `POST /volume` — `{"app": "RocketLeague", "delta": -0.3}` / `{"level": 0.5}` / `{"mute": true}`
  - `GET /clipboard` / `POST /clipboard` — `{"text": "..."}`
