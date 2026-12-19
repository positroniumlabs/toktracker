"""
tiklive-Bridge-Client für den TikTok Ingest Worker.

Verbindet sich per WebSocket mit dem internen Node.js-22-Service (`services/tiklive`),
empfängt sign-server-freie TikTok-Webcast-Events und übersetzt sie in
duck-typed Event-Objekte, die direkt von `StreamerWorker` verarbeitet werden können.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import urlencode, urlparse, urlunparse

import websockets

try:
    from TikTokLive.client.errors import UserNotFoundError, UserOfflineError
except ImportError:
    UserOfflineError = Exception  # type: ignore[assignment,misc]
    UserNotFoundError = Exception  # type: ignore[assignment,misc]


class TikliveBridgeError(RuntimeError):
    """Fehler vom tiklive-Bridge-Service (z. B. Verbindung fehlgeschlagen)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}" if code else message)
        self.code = code
        self.message = message


# Prozess-weite Client-Kennung für die Per-Client-Connection-Limits der Bridge
# (F-12). Alle TikliveBridgeClient-Instanzen eines Ingest-Prozesses teilen sie.
TIKLIVE_CLIENT_ID = f"ingest-{os.getpid()}-{secrets.token_hex(4)}"

# Header-Namen der Bridge-Authentifizierung (F-12) – müssen zu services/tiklive
# (src/server.ts) passen.
HEADER_TIKLIVE_TIMESTAMP = "x-tiklive-timestamp"
HEADER_TIKLIVE_SIGNATURE = "x-tiklive-signature"
HEADER_TIKLIVE_CLIENT_ID = "x-tiklive-client-id"


_BATTLE_ACTION_MAP: Dict[str, int] = {
    "invite": 1,
    "reject": 2,
    "cancel": 3,
    "open": 4,
    "finish": 5,
    "cutshort": 6,
    "accept": 7,
}


def _make_user_ns(raw_user: Optional[Dict[str, Any]]) -> SimpleNamespace:
    user = raw_user or {}
    user_id = str(user.get("userId") or "")
    unique_id = str(user.get("uniqueId") or "")
    nickname = str(user.get("nickname") or unique_id or "")
    pic_url = str(user.get("profilePictureUrl") or "")
    avatar_thumb = SimpleNamespace(url_list=[pic_url] if pic_url else [])
    return SimpleNamespace(
        id=user_id,
        user_id=user_id,
        unique_id=unique_id,
        username=unique_id,
        nickname=nickname,
        avatar_thumb=avatar_thumb,
        avatar_medium=avatar_thumb,
    )


def normalize_tiklive_event(event: Dict[str, Any]) -> tuple[str, SimpleNamespace]:
    """
    Übersetzt ein normalisiertes JSON-Event von `services/tiklive` in ein
    `(kind, SimpleNamespace)`-Tupel für `StreamerWorker`.
    """
    etype = str(event.get("type") or "")

    if etype == "gift":
        gift_id = int(event.get("giftId") or 0)
        gift_name = str(event.get("giftName") or "")
        diamond_count = int(event.get("diamondCount") or 0)
        gift_image_url = str(event.get("giftImageUrl") or "")
        icon_ns = SimpleNamespace(url_list=[gift_image_url] if gift_image_url else [])
        repeat_count = max(1, int(event.get("repeatCount") or 1))
        return "gift", SimpleNamespace(
            gift_id=gift_id,
            gift=SimpleNamespace(
                id=gift_id,
                name=gift_name,
                diamond_count=diamond_count,
                icon=icon_ns,
                image=icon_ns,
            ),
            repeat_count=repeat_count,
            combo_count=repeat_count,
            group_id=str(event.get("groupId") or ""),
            room_fan_ticket_count=0,
            user=_make_user_ns(event.get("user")),
            user_is_super_fan=False,
            common=SimpleNamespace(msg_id=str(event.get("msgId") or "")),
            streaking=bool(event.get("streaking", False)),
        )

    if etype == "chat":
        return "comment", SimpleNamespace(
            user=_make_user_ns(event.get("user")),
            comment=str(event.get("comment") or ""),
            common=SimpleNamespace(msg_id=str(event.get("msgId") or "")),
        )

    if etype == "viewers":
        return "viewers", SimpleNamespace(
            total=max(0, int(event.get("viewerCount") or 0)),
        )

    if etype == "battle":
        raw_action = str(event.get("action") or "unknown")
        action_int = _BATTLE_ACTION_MAP.get(raw_action.lower(), 0)
        battle_id = str(event.get("battleId") or "")
        duration = int(event.get("durationSeconds") or 300)
        hosts = event.get("hosts") or []
        anchors_info = [
            SimpleNamespace(user=_make_user_ns(host.get("user") if isinstance(host, dict) else None))
            for host in hosts
        ]
        return "battle", SimpleNamespace(
            action=action_int if action_int else raw_action,
            battle_id=battle_id,
            battle_settings=SimpleNamespace(battle_id=battle_id, duration=duration),
            anchors_info=anchors_info,
            armies=None,
            team_armies=None,
        )

    if etype == "battleScore":
        battle_id = str(event.get("battleId") or "")
        teams = event.get("teams") or []
        armies = []
        for team in teams:
            if not isinstance(team, dict):
                continue
            host_uid = str(team.get("hostUserId") or "")
            score = int(team.get("score") or 0)
            armies.append(
                SimpleNamespace(
                    host_user_id=host_uid,
                    host_id=host_uid,
                    score=score,
                    total_score=score,
                    user_id=host_uid,
                )
            )
        return "armies", SimpleNamespace(
            battle_id=battle_id,
            armies=armies,
            team_armies=armies,
            reason=str(event.get("reason") or ""),
        )

    if etype == "streamEnd":
        return "stream_end", SimpleNamespace()

    return etype or "unknown", SimpleNamespace(raw=event)


def build_bridge_ws_url(
    base_url: str,
    handle: str,
    room_id: Optional[str] = None,
    include_history: bool = False,
) -> str:
    parsed = urlparse(base_url)
    params: Dict[str, str] = {"handle": handle.lstrip("@")}
    if room_id:
        params["roomId"] = str(room_id)
    if include_history:
        params["includeHistory"] = "1"
    query = urlencode(params)
    return urlunparse(parsed._replace(query=query))


def build_tiklive_auth_headers(
    shared_secret: str,
    method: str,
    url: str,
    client_id: str = TIKLIVE_CLIENT_ID,
    now: Optional[float] = None,
) -> Dict[str, str]:
    """Erzeugt die HMAC-Auth-Header für einen /ws-Request an die Bridge (F-12).

    Signiert wird ``"<ts>\\n<METHOD>\\n<path>[?query]"`` exakt so, wie der
    Request auch auf der Leitung steht – die Bridge (services/tiklive)
    berechnet denselben String und vergleicht per timingSafeEqual. Der
    Zeitstempel begrenzt die Gültigkeit (Replay-Fenster der Bridge, Default
    30s). Cookies landen bewusst NIEMALS in der URL, sondern nur im
    ``x-tiktok-cookie``-Header.
    """
    secret = (shared_secret or "").strip()
    if not secret:
        raise TikliveBridgeError(
            "AuthNotConfigured",
            "TIKLIVE_SHARED_SECRET ist nicht gesetzt – die tiklive-Bridge "
            "verweigert /ws-Verbindungen ohne HMAC-Authentifizierung (F-12).",
        )
    timestamp = str(int(now if now is not None else time.time()))
    parsed = urlparse(url)
    path_with_query = parsed.path or "/"
    if parsed.query:
        path_with_query += "?" + parsed.query
    payload = f"{timestamp}\n{method.upper()}\n{path_with_query}"
    signature = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        HEADER_TIKLIVE_TIMESTAMP: timestamp,
        HEADER_TIKLIVE_SIGNATURE: signature,
        HEADER_TIKLIVE_CLIENT_ID: client_id,
    }


class TikliveBridgeClient:
    """Async WebSocket client against `services/tiklive` for one streamer."""

    def __init__(
        self,
        bridge_url: str,
        username: str,
        room_id: Optional[str] = None,
        cookie_header: Optional[str] = None,
        ping_interval: float = 20.0,
        ping_timeout: float = 20.0,
        open_timeout: float = 15.0,
        shared_secret: Optional[str] = None,
    ) -> None:
        self.bridge_url = bridge_url
        self.username = username.lstrip("@")
        self.room_id = room_id
        self.cookie_header = (cookie_header or "").strip()
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.open_timeout = open_timeout
        # Shared Secret für die HMAC-Auth der Bridge (F-12). Explizit per
        # Parameter oder aus der Umgebung – so bleibt der Bestandaufruf in
        # tiktok_service.py unverändert funktionsfähig.
        self.shared_secret = (
            shared_secret if shared_secret is not None else os.getenv("TIKLIVE_SHARED_SECRET", "")
        ).strip()
        self._ws: Any = None
        self._closed = False
        self.connected = False

    async def disconnect(self) -> None:
        self._closed = True
        self.connected = False
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def run(
        self,
        on_frame: Callable[[], None],
        on_connected: Callable[[str, str], Awaitable[None]],
        on_event: Callable[[str, SimpleNamespace], Awaitable[None]],
        on_stream_end: Callable[[], Awaitable[None]],
        on_disconnected: Callable[[str, Optional[str]], Awaitable[None]],
    ) -> None:
        ws_url = build_bridge_ws_url(self.bridge_url, self.username, room_id=self.room_id)
        headers: Dict[str, str] = {}
        if self.cookie_header:
            # Cookie ausschließlich als Header – niemals als Query-Parameter
            # (F-12: Cookies dürfen nicht in URLs/Logs landen).
            headers["x-tiktok-cookie"] = self.cookie_header
        # HMAC-Auth für /ws erzwingen (F-12): ohne Secret fail-fast mit
        # klarer Meldung, statt in einen 401 der Bridge zu laufen.
        headers.update(build_tiklive_auth_headers(self.shared_secret, "GET", ws_url))

        connect_kwargs: Dict[str, Any] = {
            "open_timeout": self.open_timeout,
            "ping_interval": self.ping_interval if self.ping_interval > 0 else None,
            "ping_timeout": self.ping_timeout if self.ping_timeout > 0 else None,
            "close_timeout": 5,
        }
        if headers:
            connect_kwargs["additional_headers"] = headers

        try:
            async with websockets.connect(ws_url, **connect_kwargs) as ws:
                self._ws = ws
                async for raw_msg in ws:
                    if self._closed:
                        break
                    on_frame()
                    try:
                        msg = json.loads(raw_msg)
                    except Exception:
                        continue
                    mtype = msg.get("type")
                    if mtype == "connected":
                        self.connected = True
                        rid = str(msg.get("roomId") or self.room_id or "")
                        self.room_id = rid or self.room_id
                        await on_connected(rid, str(msg.get("wsHost") or ""))
                    elif mtype == "event":
                        ev_dict = msg.get("event")
                        if isinstance(ev_dict, dict):
                            kind, ns = normalize_tiklive_event(ev_dict)
                            if kind == "stream_end":
                                await on_stream_end()
                            else:
                                await on_event(kind, ns)
                    elif mtype == "disconnected":
                        reason = str(msg.get("reason") or "network")
                        detail = msg.get("detail")
                        if reason == "streamEnd":
                            await on_stream_end()
                        else:
                            await on_disconnected(reason, str(detail) if detail else None)
                    elif mtype == "error":
                        code = str(msg.get("code") or "ConnectError")
                        message = str(msg.get("message") or "tiklive connection error")
                        if code == "UserOffline":
                            raise UserOfflineError(message)
                        if code == "UserNotFound":
                            raise UserNotFoundError(message)
                        raise TikliveBridgeError(code, message)
        except asyncio.CancelledError:
            raise
        finally:
            self.connected = False
            self._ws = None
