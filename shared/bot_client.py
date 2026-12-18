import json
import logging
from typing import Any, Dict, Optional

from shared.auth_store import admin_auth_manager
from shared.bus import get_bus
from shared.config import config
from shared.contracts import KEY_DIAG_BOT, RPC_BOT_QUEUE

logger = logging.getLogger("toktracker.bot_client")


class BotClient:
    """
    Client für Telegram-Bot Interaktionen.
    - Im All-in-One-Modus (Monolith): Greift direkt auf telegram_bot_service zu.
    - Im Microservice-Modus: Nutzt Redis RPC für Aktionen und Redis KV für Telemetrie.
    """

    def __init__(self):
        self._local_bot: Optional[Any] = None
        self.bus = get_bus()

    def set_local_bot(self, bot_service: Any) -> None:
        self._local_bot = bot_service

    def get_diagnostics(self) -> Dict[str, Any]:
        if self._local_bot is not None and config.service_role in ("all", "bot"):
            try:
                return self._local_bot.get_diagnostics()
            except Exception as exc:
                logger.debug("Fehler bei lokalem get_diagnostics: %s", exc)

        if config.has_redis:
            raw = self.bus.get_kv_sync(KEY_DIAG_BOT)
            if raw:
                try:
                    return json.loads(raw)
                except Exception:
                    pass

        # Fallback Telemetrie
        return {
            "sdk_available": True,
            "state": "remote" if config.has_redis else "disabled",
            "bot_username": f"@{config.telegram_bot_username}" if config.telegram_bot_username else "",
            "has_token": bool(config.telegram_bot_token),
            "default_chat_id": config.telegram_chat_id,
            "access_mode": config.telegram_access_mode,
            "group_support": True,
            "allowed_users_count": 0,
            "pending_users_count": 0,
            "started_at": None,
            "last_report_sent_at": None,
            "last_error": "",
            "logs": [],
        }

    async def send_admin_login_challenge(
        self,
        identifier_hint: Optional[str] = None,
        client_info: str = "Web-Browser",
    ) -> Dict[str, Any]:
        if self._local_bot is not None and config.service_role in ("all", "bot"):
            return await self._local_bot.send_admin_login_challenge(identifier_hint, client_info)

        if not config.has_redis:
            return {
                "ok": False,
                "error": "Der Login-Code konnte nicht zugestellt werden, weil kein Bot-Bus konfiguriert ist.",
                "delivered_count": 0,
                "bot_running": False,
            }

        # Der Bot erzeugt die Challenge in seinem eigenen Prozess. So landet
        # das Klartext-OTP weder in der RPC-Queue noch in der API-Antwort.
        try:
            res = await self.bus.rpc_call(
                RPC_BOT_QUEUE,
                {
                    "action": "send_login_challenge",
                    "identifier_hint": identifier_hint,
                    "client_info": client_info,
                },
                timeout=3.5,
            )
        except Exception as exc:
            logger.warning("Admin-Login-RPC nicht verfügbar: %s", exc)
            res = {"ok": False, "error": "Bot-Bus nicht verfügbar"}
        if not isinstance(res, dict):
            res = {"ok": False, "error": "Ungültige Bot-Antwort"}

        cid = str(res.get("challenge_id") or "")
        client_token = str(res.get("client_token") or "")
        try:
            delivered = int(res.get("delivered_count") or 0)
        except (TypeError, ValueError):
            delivered = 0
        if res.get("ok") and delivered > 0 and cid and client_token:
            res.pop("code", None)
            res["challenge_id"] = cid
            res["client_token"] = client_token
            return res

        logger.warning("Admin-Login-Challenge nicht zustellbar: %s", res.get("error") or "keine Zustellung")
        if cid:
            admin_auth_manager.reject_challenge(cid, "system")
        return {
            "ok": False,
            "error": "Der Login-Code konnte nicht an einen Administrator zugestellt werden. Bitte später erneut versuchen.",
            "delivered_count": 0,
            "bot_running": False,
        }

    async def send_account_setup_message(
        self,
        chat_id: int,
        username: str,
        setup_url: str,
    ) -> Dict[str, Any]:
        """Sendet einen Passwort-Setup-Link ausschließlich an einen Privatchat."""
        if self._local_bot is not None and config.service_role in ("all", "bot"):
            return await self._local_bot.send_account_setup_message(
                chat_id=chat_id,
                username=username,
                setup_url=setup_url,
            )

        if not config.has_redis:
            return {"ok": False, "error": "Redis nicht konfiguriert und kein lokaler Bot aktiv."}
        try:
            result = await self.bus.rpc_call(
                RPC_BOT_QUEUE,
                {
                    "action": "send_account_setup",
                    "chat_id": int(chat_id),
                    "username": str(username),
                    "setup_url": str(setup_url),
                },
                timeout=15.0,
            )
        except Exception as exc:
            logger.warning("Account-Setup-RPC nicht verfügbar: %s", type(exc).__name__)
            return {"ok": False, "error": "Bot-Bus nicht verfügbar."}
        if not isinstance(result, dict):
            return {"ok": False, "error": "Ungültige Bot-Antwort."}
        return result

    async def send_report_now(
        self, chat_id: Optional[str] = None, hours: int = 24
    ) -> Dict[str, Any]:
        if self._local_bot is not None and config.service_role in ("all", "bot"):
            return await self._local_bot.send_report_now(chat_id=chat_id, hours=hours)

        if not config.has_redis:
            return {"ok": False, "error": "Redis nicht konfiguriert und kein lokaler Bot aktiv."}

        # Der Report wird im Bot-Prozess erzeugt (DB-Aggregation ueber alle
        # Streamer + Telegram-Versand). 8s sind dafuer zu knapp: Ein Timeout
        # wuerde dem Scheduler ein Scheitern melden, obwohl der Bot den Report
        # tatsaechlich zustellt -> Duplikat-Reports beim Retry.
        return await self.bus.rpc_call(
            RPC_BOT_QUEUE,
            {
                "action": "send_report_now",
                "chat_id": chat_id,
                "hours": hours,
            },
            timeout=90.0,
        )

    async def start(self) -> None:
        if self._local_bot is not None and config.service_role in ("all", "bot"):
            await self._local_bot.start()

    async def stop(self) -> None:
        if self._local_bot is not None and config.service_role in ("all", "bot"):
            await self._local_bot.stop()


bot_client = BotClient()
