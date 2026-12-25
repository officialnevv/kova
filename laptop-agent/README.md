# Kova Laptop Agent (`m1405naq` / `100.115.83.63`)

```bash
# Run on Linux (m1405naq)
cd laptop-agent && uv sync
KOVA_LAPTOP_MCP_TOKEN="<secret>" KOVA_LAPTOP_HOST=100.115.83.63 KOVA_LAPTOP_PORT=8001 \
  KOVA_ALLOWED_IPS="100.71.26.49,127.0.0.1" KOVA_BRAIN_URL="http://100.71.26.49:8000" \
  uv run python server.py

# Register on Phone Brain (Termux)
agy mcp add --type http --header "Authorization: Bearer <secret>" linux-laptop http://100.115.83.63:8001/mcp
```

Optional `~/.config/systemd/user/kova-laptop-agent.service`:
```ini
[Unit]
Description=Kova Laptop MCP Agent
[Service]
WorkingDirectory=%h/kova/laptop-agent
EnvironmentFile=%h/.config/kova-laptop-agent.env
ExecStart=%h/.local/bin/uv run python server.py
Restart=on-failure
[Install]
WantedBy=default.target
```
