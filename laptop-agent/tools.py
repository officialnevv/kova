from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_BRAIN_URL = "http://100.71.26.49:8000"
DEFAULT_SHELL_TIMEOUT = 30.0
MAX_SHELL_TIMEOUT = 300.0
MAX_OUTPUT_CHARS = 16_000
DEFAULT_READ_BYTES = 64 * 1024
MAX_READ_BYTES = 256 * 1024
MAX_WRITE_BYTES = 1024 * 1024
DEFAULT_LIST_ENTRIES = 200
MAX_LIST_ENTRIES = 1000
MAX_CLIPBOARD_CHARS = 65_536
HTTP_TIMEOUT_SECONDS = 5.0


class ToolError(RuntimeError):
    """Raised when a tool call fails due to invalid inputs or runtime failure."""


class UnknownToolError(KeyError):
    """Raised when an MCP client requests an unknown tool name."""


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "shell",
        "description": "Run a bash command on the Linux laptop with capped stdout/stderr output.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute via bash -lc."},
                "cwd": {"type": "string", "description": "Optional working directory."},
                "timeout": {
                    "type": "number",
                    "description": "Timeout in seconds (1-300, default 30).",
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "files",
        "description": "Read, write, or list files on the Linux laptop with safe UTF-8 handling and size caps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["read", "write", "list"]},
                "path": {"type": "string", "description": "File or directory path."},
                "content": {"type": "string", "description": "UTF-8 text to write (action='write')."},
                "append": {"type": "boolean", "description": "Append instead of overwrite (action='write')."},
                "max_bytes": {"type": "integer", "description": "Max bytes to read (default 65536, max 262144)."},
                "max_entries": {"type": "integer", "description": "Max directory entries to list (default 200)."},
            },
            "required": ["action", "path"],
        },
    },
    {
        "name": "git_status",
        "description": "Inspect git branch, short status, and recent commits in a repository directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository directory (default '.')."},
                "commits": {"type": "integer", "description": "Recent commits to include (1-20, default 5)."},
            },
        },
    },
    {
        "name": "clipboard",
        "description": "Read/write the Linux clipboard (Wayland or X11) and optionally sync with Kova Brain.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["read", "write", "push", "pull"],
                    "description": "read/write local clipboard, push local->Brain, or pull Brain->local.",
                },
                "text": {"type": "string", "description": "Text to write (required for write, optional for push)."},
                "sync": {
                    "type": "boolean",
                    "description": "For read/write: also push the clipboard text to Kova Brain.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "system_stats",
        "description": "Get laptop battery status, CPU load average, RAM usage, and disk free space.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "disk_path": {"type": "string", "description": "Path to inspect disk space for (default '/')."},
            },
        },
    },
]


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[truncated]", True


def _expand_path(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError("path must be a non-empty string.")
    return Path(os.path.expanduser(raw.strip()))


def _brain_base_url() -> str:
    raw = os.getenv("KOVA_BRAIN_URL")
    url = (DEFAULT_BRAIN_URL if raw is None else raw).strip().rstrip("/")
    if not url:
        raise ToolError("KOVA_BRAIN_URL is empty; Brain sync is disabled.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ToolError(f"Invalid KOVA_BRAIN_URL: {url!r}")
    return url


def _tool_shell(args: dict[str, Any]) -> dict[str, Any]:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string.")

    cwd_raw = args.get("cwd")
    cwd: str | None = None
    if cwd_raw is not None:
        cwd_path = _expand_path(cwd_raw)
        if not cwd_path.is_dir():
            raise ToolError(f"Working directory does not exist: {cwd_path}")
        cwd = str(cwd_path)

    timeout_raw = args.get("timeout", DEFAULT_SHELL_TIMEOUT)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
        raise ToolError("timeout must be a number.")
    timeout = float(timeout_raw)
    if timeout <= 0:
        raise ToolError("timeout must be greater than 0.")
    timeout = min(timeout, MAX_SHELL_TIMEOUT)

    try:
        proc = subprocess.run(
            ["bash", "-lc", command],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ToolError("bash executable not found.") from exc
    except subprocess.TimeoutExpired as exc:
        out_raw = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_raw = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        stdout, _ = _truncate(out_raw)
        stderr, _ = _truncate(err_raw)
        raise ToolError(
            json.dumps(
                {
                    "timed_out": True,
                    "timeout": timeout,
                    "stdout": stdout,
                    "stderr": stderr,
                }
            )
        ) from exc

    stdout, stdout_trunc = _truncate(proc.stdout)
    stderr, stderr_trunc = _truncate(proc.stderr)
    return {
        "exit_code": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": stdout_trunc or stderr_trunc,
    }


def _tool_files(args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    if action not in {"read", "write", "list"}:
        raise ToolError("action must be one of: read, write, list.")

    target = _expand_path(args.get("path", ""))

    if action == "read":
        if not target.is_file():
            raise ToolError(f"File not found: {target}")
        max_bytes_raw = args.get("max_bytes", DEFAULT_READ_BYTES)
        if isinstance(max_bytes_raw, bool) or not isinstance(max_bytes_raw, int) or max_bytes_raw <= 0:
            raise ToolError("max_bytes must be a positive integer.")
        max_bytes = min(max_bytes_raw, MAX_READ_BYTES)
        with target.open("rb") as fh:
            data = fh.read(max_bytes + 1)
        truncated = len(data) > max_bytes
        if truncated:
            data = data[:max_bytes]
        return {
            "path": str(target),
            "content": data.decode("utf-8", errors="replace"),
            "truncated": truncated,
            "size_bytes": target.stat().st_size,
        }

    if action == "write":
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolError("content must be a string for action='write'.")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_WRITE_BYTES:
            raise ToolError(f"content exceeds max write size ({MAX_WRITE_BYTES} bytes).")
        append = bool(args.get("append", False))
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = "ab" if append else "wb"
        with target.open(mode) as fh:
            fh.write(encoded)
        return {
            "path": str(target),
            "bytes_written": len(encoded),
            "mode": "append" if append else "write",
        }

    # action == "list"
    if not target.is_dir():
        raise ToolError(f"Directory not found: {target}")
    max_entries_raw = args.get("max_entries", DEFAULT_LIST_ENTRIES)
    if isinstance(max_entries_raw, bool) or not isinstance(max_entries_raw, int) or max_entries_raw <= 0:
        raise ToolError("max_entries must be a positive integer.")
    max_entries = min(max_entries_raw, MAX_LIST_ENTRIES)

    children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    entries: list[dict[str, Any]] = []
    for child in children[:max_entries]:
        entry: dict[str, Any] = {
            "name": child.name,
            "type": "dir" if child.is_dir() else "file",
        }
        if child.is_file():
            try:
                entry["size_bytes"] = child.stat().st_size
            except OSError:
                pass
        entries.append(entry)

    return {
        "path": str(target),
        "entries": entries,
        "total": len(children),
        "truncated": len(children) > max_entries,
    }


def _tool_git_status(args: dict[str, Any]) -> dict[str, Any]:
    repo_path = _expand_path(args.get("path", "."))
    if not repo_path.is_dir():
        raise ToolError(f"Directory not found: {repo_path}")

    commits_raw = args.get("commits", 5)
    if isinstance(commits_raw, bool) or not isinstance(commits_raw, int) or commits_raw <= 0:
        raise ToolError("commits must be a positive integer.")
    commits = min(commits_raw, 20)

    try:
        status_proc = subprocess.run(
            ["git", "-C", str(repo_path), "status", "-sb"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ToolError("git executable not found.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError("git status timed out.") from exc

    if status_proc.returncode != 0:
        msg = (status_proc.stderr or status_proc.stdout).strip() or "git status failed"
        raise ToolError(msg)

    status_lines = status_proc.stdout.splitlines()
    branch = status_lines[0][3:].strip() if status_lines and status_lines[0].startswith("## ") else ""

    log_proc = subprocess.run(
        ["git", "-C", str(repo_path), "log", "-n", str(commits), "--oneline"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15.0,
        check=False,
    )
    # Newly initialized repos have no commits yet (exit 128); treat as empty history.
    recent_commits = (
        [line for line in log_proc.stdout.splitlines() if line.strip()]
        if log_proc.returncode == 0
        else []
    )

    return {
        "path": str(repo_path),
        "branch": branch,
        "status": status_proc.stdout.rstrip("\n"),
        "recent_commits": recent_commits,
    }


def _detect_clipboard_backend() -> tuple[str, list[str], list[str]]:
    """Return (backend_name, read_cmd, write_cmd) for Wayland or X11."""
    wayland = ("wayland", ["wl-paste", "--no-newline"], ["wl-copy"])
    xclip = ("xclip", ["xclip", "-selection", "clipboard", "-o"], ["xclip", "-selection", "clipboard", "-i"])
    xsel = ("xsel", ["xsel", "--clipboard", "--output"], ["xsel", "--clipboard", "--input"])

    candidates = [wayland, xclip, xsel] if os.getenv("WAYLAND_DISPLAY") else [xclip, xsel, wayland]
    for name, read_cmd, write_cmd in candidates:
        if shutil.which(read_cmd[0]) and shutil.which(write_cmd[0]):
            return name, read_cmd, write_cmd
    raise ToolError("No Linux clipboard utility found (install wl-clipboard, xclip, or xsel).")


def _read_local_clipboard() -> tuple[str, str]:
    backend, read_cmd, _ = _detect_clipboard_backend()
    try:
        proc = subprocess.run(
            read_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"Clipboard read timed out ({backend}).") from exc

    if proc.returncode != 0:
        err = (proc.stderr or "").strip().lower()
        # wl-paste and xclip exit non-zero when the clipboard is empty.
        if "nothing is copied" in err or "target string not available" in err or not err:
            return "", backend
        raise ToolError(f"Clipboard read failed ({backend}): {proc.stderr.strip()}")

    text, _ = _truncate(proc.stdout, MAX_CLIPBOARD_CHARS)
    return text, backend


def _write_local_clipboard(text: str) -> str:
    if len(text) > MAX_CLIPBOARD_CHARS:
        raise ToolError(f"Clipboard text exceeds max size ({MAX_CLIPBOARD_CHARS} chars).")
    backend, _, write_cmd = _detect_clipboard_backend()
    try:
        proc = subprocess.run(
            write_cmd,
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"Clipboard write timed out ({backend}).") from exc

    if proc.returncode != 0:
        raise ToolError(f"Clipboard write failed ({backend}): {(proc.stderr or '').strip()}")
    return backend


def _push_brain_clipboard(text: str) -> dict[str, Any]:
    url = f"{_brain_base_url()}/clipboard"
    body = json.dumps({"text": text, "source": "laptop"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            status = resp.status
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ToolError(f"Failed to push clipboard to Brain ({url}): {exc}") from exc
    return {"synced": True, "url": url, "status": status}


def _pull_brain_clipboard() -> str:
    url = f"{_brain_base_url()}/clipboard"
    req = urllib.request.Request(url, headers={"Accept": "application/json, text/plain"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ToolError(f"Failed to pull clipboard from Brain ({url}): {exc}") from exc

    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            val = parsed.get("text") if "text" in parsed else parsed.get("content", "")
            text = val if isinstance(val, str) else json.dumps(val)
        elif isinstance(parsed, str):
            text = parsed
        else:
            text = raw
    except json.JSONDecodeError:
        text = raw

    text, _ = _truncate(text, MAX_CLIPBOARD_CHARS)
    return text


def _tool_clipboard(args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    if action not in {"read", "write", "push", "pull"}:
        raise ToolError("action must be one of: read, write, push, pull.")

    sync = bool(args.get("sync", False))

    if action == "read":
        text, backend = _read_local_clipboard()
        result: dict[str, Any] = {"action": "read", "backend": backend, "text": text}
        if sync:
            result["brain_sync"] = _push_brain_clipboard(text)
        return result

    if action == "write":
        text = args.get("text")
        if not isinstance(text, str):
            raise ToolError("text must be a string for action='write'.")
        backend = _write_local_clipboard(text)
        result = {"action": "write", "backend": backend, "chars": len(text)}
        if sync:
            result["brain_sync"] = _push_brain_clipboard(text)
        return result

    if action == "push":
        text = args.get("text")
        if text is None:
            text, backend = _read_local_clipboard()
        elif isinstance(text, str):
            backend = "provided"
        else:
            raise ToolError("text must be a string.")
        return {
            "action": "push",
            "backend": backend,
            "chars": len(text),
            "brain_sync": _push_brain_clipboard(text),
        }

    # action == "pull"
    text = _pull_brain_clipboard()
    backend = _write_local_clipboard(text)
    return {"action": "pull", "backend": backend, "text": text, "chars": len(text)}


def _read_battery_stats(power_supply_dir: Path = Path("/sys/class/power_supply")) -> dict[str, Any] | None:
    if power_supply_dir.is_dir():
        for bat in sorted(power_supply_dir.glob("BAT*")):
            cap_file = bat / "capacity"
            status_file = bat / "status"
            if not cap_file.is_file():
                continue
            try:
                percent = int(cap_file.read_text(encoding="utf-8").strip())
                status = status_file.read_text(encoding="utf-8").strip() if status_file.is_file() else "Unknown"
                return {
                    "device": bat.name,
                    "percent": percent,
                    "status": status,
                    "charging": status.lower() == "charging",
                }
            except (OSError, ValueError):
                continue

    if shutil.which("upower"):
        try:
            devs = subprocess.run(
                ["upower", "-e"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            bat_dev = next((line.strip() for line in devs.stdout.splitlines() if "BAT" in line), None)
            if bat_dev:
                info = subprocess.run(
                    ["upower", "-i", bat_dev],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                percent: int | None = None
                status = "Unknown"
                for line in info.stdout.splitlines():
                    low = line.strip().lower()
                    if low.startswith("percentage:"):
                        raw_pct = line.split(":", 1)[1].strip().rstrip("%")
                        percent = int(round(float(raw_pct)))
                    elif low.startswith("state:"):
                        status = line.split(":", 1)[1].strip()
                if percent is not None:
                    return {
                        "device": bat_dev,
                        "percent": percent,
                        "status": status,
                        "charging": status.lower() == "charging",
                    }
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    return None


def _read_memory_stats(meminfo_path: Path = Path("/proc/meminfo")) -> dict[str, Any] | None:
    if not meminfo_path.is_file():
        return None
    values_kb: dict[str, int] = {}
    try:
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                values_kb[key] = int(parts[0])
    except OSError:
        return None

    total_kb = values_kb.get("MemTotal")
    if not total_kb:
        return None
    avail_kb = values_kb.get("MemAvailable")
    if avail_kb is None:
        avail_kb = values_kb.get("MemFree", 0) + values_kb.get("Buffers", 0) + values_kb.get("Cached", 0)
    used_kb = max(total_kb - avail_kb, 0)
    return {
        "total_mb": round(total_kb / 1024, 1),
        "available_mb": round(avail_kb / 1024, 1),
        "used_mb": round(used_kb / 1024, 1),
        "used_percent": round((used_kb / total_kb) * 100, 1),
    }


def _tool_system_stats(args: dict[str, Any]) -> dict[str, Any]:
    disk_path_raw = args.get("disk_path", "/")
    if not isinstance(disk_path_raw, str) or not disk_path_raw.strip():
        raise ToolError("disk_path must be a non-empty string.")
    disk_target = Path(os.path.expanduser(disk_path_raw.strip()))
    try:
        usage = shutil.disk_usage(disk_target)
    except OSError as exc:
        raise ToolError(f"Could not read disk usage for {disk_target}: {exc}") from exc

    load_avg: list[float] | None
    try:
        load_avg = [round(v, 2) for v in os.getloadavg()]
    except (AttributeError, OSError):
        load_avg = None

    gb = 1024**3
    return {
        "battery": _read_battery_stats(),
        "cpu": {
            "cores": os.cpu_count(),
            "load_avg": load_avg,
        },
        "memory": _read_memory_stats(),
        "disk": {
            "path": str(disk_target),
            "total_gb": round(usage.total / gb, 2),
            "used_gb": round(usage.used / gb, 2),
            "free_gb": round(usage.free / gb, 2),
            "used_percent": round((usage.used / usage.total) * 100, 1) if usage.total else 0.0,
        },
    }


_TOOL_HANDLERS = {
    "shell": _tool_shell,
    "files": _tool_files,
    "git_status": _tool_git_status,
    "clipboard": _tool_clipboard,
    "system_stats": _tool_system_stats,
}


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> tuple[str, bool]:
    """Execute an MCP tool by name and return (text_payload, is_error)."""
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise UnknownToolError(f"Unknown tool: {name}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return json.dumps({"error": "Tool arguments must be a JSON object."}), True

    try:
        result = handler(arguments)
        return json.dumps(result, ensure_ascii=False), False
    except ToolError as exc:
        return str(exc), True
    except OSError as exc:
        return f"OS error: {exc}", True
