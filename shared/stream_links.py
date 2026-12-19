"""Signierte, explizit ablaufende Links für Live-Alert-Streams."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Optional

from shared.config import config

_DEFAULT_TTL_SECONDS = 6 * 60 * 60


def _ttl_seconds() -> int:
    return max(60, int(getattr(config, "stream_link_ttl_seconds", _DEFAULT_TTL_SECONDS)))


def _signature(session_id: int, expires_at: int) -> str:
    secret = (config.session_secret or "").encode("utf-8")
    msg = f"stream:{int(session_id)}:{int(expires_at)}".encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:24]


def sign_stream_token(session_id: int, expires_at: Optional[int] = None) -> str:
    """Erzeugt ``ablauf.signatur``; ohne Angabe gilt die konfigurierte TTL."""
    exp = int(expires_at) if expires_at is not None else int(time.time()) + _ttl_seconds()
    return f"{exp}.{_signature(session_id, exp)}"


def verify_stream_token(
    session_id: int,
    token: Optional[str],
    now: Optional[int] = None,
) -> bool:
    """Prüft Signatur und unabhängigen Ablauf in konstanter Zeit."""
    clean = str(token or "").strip()
    try:
        exp_raw, supplied_sig = clean.split(".", 1)
        expires_at = int(exp_raw)
    except (ValueError, TypeError):
        return False
    current = int(time.time()) if now is None else int(now)
    if expires_at <= current or not supplied_sig:
        return False
    expected_sig = _signature(session_id, expires_at)
    return hmac.compare_digest(str(supplied_sig), expected_sig)


def build_m3u_playlist(
    username: str,
    display_name: str = "",
    flv_url: str = "",
    hls_url: str = "",
    fmt: str = "all",
) -> str:
    """Erstellt eine gültige #EXTM3U-Playlist für VLC und andere Mediaplayer."""
    label = (display_name or username or "TikTok Live").replace("\r", " ").replace("\n", " ").strip()
    lines = ["#EXTM3U"]
    fmt_norm = (fmt or "all").strip().lower()

    if fmt_norm in ("all", "hls") and hls_url:
        lines.append(f"#EXTINF:-1,{label} (HLS)")
        lines.append(hls_url)
    if fmt_norm in ("all", "flv") and flv_url:
        lines.append(f"#EXTINF:-1,{label} (FLV)")
        lines.append(flv_url)

    return "\n".join(lines) + "\n"
