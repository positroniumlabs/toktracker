"""
Hilfsfunktionen für öffentliche Live-Alert-Links (Signatur & .m3u-Playlist).
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Optional

from shared.config import config


def sign_stream_token(session_id: int) -> str:
    """Erzeugt ein kurzes HMAC-SHA256-Token für öffentliche .m3u-Stream-Links."""
    secret = (config.session_secret or "").encode("utf-8")
    msg = f"stream:{int(session_id)}".encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:24]


def verify_stream_token(session_id: int, token: Optional[str]) -> bool:
    """Prüft das HMAC-Token in konstanter Zeit."""
    if not token:
        return False
    expected = sign_stream_token(session_id)
    return hmac.compare_digest(str(token).strip(), expected)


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
