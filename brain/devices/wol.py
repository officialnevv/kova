from __future__ import annotations

import os
import re
import socket

DEFAULT_BROADCAST = "255.255.255.255"
DEFAULT_WOL_PORT = 9

_MAC_RE = re.compile(
    r"^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$|^(?:[0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2}$"
)


class WoLError(RuntimeError):
    """Raised when Wake-on-LAN configuration is invalid or sending fails."""


def pc_mac() -> str | None:
    return os.getenv("KOVA_PC_MAC", "").strip() or None


def pc_broadcast() -> str:
    return os.getenv("KOVA_PC_BROADCAST", "").strip() or DEFAULT_BROADCAST


def parse_mac(mac: str) -> bytes:
    cleaned = mac.strip()
    if not _MAC_RE.match(cleaned):
        raise WoLError(f"Invalid MAC address format: {mac!r}")
    return bytes.fromhex(cleaned.replace(":", "").replace("-", ""))


def build_magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + parse_mac(mac) * 16


def send_wake_on_lan(
    mac: str | None = None,
    *,
    broadcast: str | None = None,
    port: int = DEFAULT_WOL_PORT,
) -> bytes:
    target_mac = (mac if mac is not None else pc_mac()) or ""
    if not target_mac:
        raise WoLError("KOVA_PC_MAC is not configured.")
    target_broadcast = (broadcast if broadcast is not None else pc_broadcast()).strip() or DEFAULT_BROADCAST
    packet = build_magic_packet(target_mac)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(packet, (target_broadcast, port))
    except OSError as exc:
        raise WoLError(f"Failed to send Wake-on-LAN packet: {exc}") from exc

    return packet
