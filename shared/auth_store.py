import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any, Dict, Optional

# Bewusste Import-Reihenfolge: ``shared.db`` muss vor ``shared.session_revocation``
# geladen werden. Sonst entsteht ein Zirkelimport, weil ``shared.db.web_users``
# seinerseits Konstanten aus ``shared.session_revocation`` importiert und
# ``session_revocation`` über ``shared.db._base`` auf das Paket zugreift.
import shared.db  # noqa: F401  (lädt das Paket gezielt vor session_revocation)
from shared.config import config
from shared.permissions import ROLE_ADMIN, ROLE_VIEWER, is_valid_role, normalize_role
from shared.session_revocation import (
    get_session_epoch,
    get_user_session_epoch,
    get_web_user_session_epoch,
)

logger = logging.getLogger("toktracker.auth")


class AdminAuthManager:
    """Verwaltet signierte Session-Cookies und die lokale Passwort-Prüfung.

    Die früheren Telegram-Login-Challenges (OTP/1-Click), das Telegram
    Login-Widget und die WebApp-initData-Prüfung sind vollständig entfernt;
    übrig bleiben lokale Passwort-Anmeldung, Session-Ausstellung/-Prüfung
    sowie die Epoch-/Revocation-Logik.
    """

    COOKIE_NAME = "toktracker_admin_session"
    SESSION_TTL_SECONDS = 86400 * 7
    SESSION_TTL_GATED_SECONDS = 86400
    DELEGATED_SESSION_TTL_SECONDS = 3600

    def verify_admin_password(self, password: str) -> Optional[str]:
        clean_password = (password or "").strip()
        if config.admin_password and hmac.compare_digest(
            clean_password.encode("utf-8"), config.admin_password.encode("utf-8")
        ):
            return "env_admin"
        return None

    def session_ttl_seconds(self) -> int:
        return self.SESSION_TTL_GATED_SECONDS if config.has_access_gate else self.SESSION_TTL_SECONDS

    def create_session_token(
        self,
        admin_label: str = "telegram_admin",
        role: str = ROLE_ADMIN,
        is_allowed: bool = True,
        telegram_id: Optional[int] = None,
        web_user_id: Optional[int] = None,
    ) -> str:
        clean_role = normalize_role(role) if is_valid_role(role) else ROLE_VIEWER
        if telegram_id is not None and web_user_id is not None:
            raise ValueError("Eine Session kann nicht gleichzeitig Telegram- und Web-Identität tragen.")
        clean_telegram_id: Optional[int] = None
        if telegram_id is not None:
            try:
                clean_telegram_id = int(telegram_id)
            except (TypeError, ValueError):
                pass

        clean_web_user_id: Optional[int] = None
        if web_user_id is not None:
            try:
                clean_web_user_id = int(web_user_id)
            except (TypeError, ValueError) as exc:
                raise ValueError("web_user_id muss numerisch sein.") from exc
        if clean_web_user_id is not None and clean_web_user_id <= 0:
            raise ValueError("web_user_id muss positiv sein.")
        now = int(time.time())
        has_user_identity = clean_telegram_id is not None or clean_web_user_id is not None
        ttl = self.session_ttl_seconds() if has_user_identity else self.DELEGATED_SESSION_TTL_SECONDS
        payload = {
            "sub": admin_label,
            "role": clean_role,
            "is_allowed": is_allowed,
            "iat": now,
            "exp": now + ttl,
            "nonce": secrets.token_hex(8),
            "auth_provider": (
                "local" if clean_web_user_id is not None
                else "telegram" if clean_telegram_id is not None
                else "delegated"
            ),
        }
        if clean_web_user_id is not None:
            payload["web_user_id"] = clean_web_user_id
            payload["web_user_epoch"] = get_web_user_session_epoch(clean_web_user_id)
        elif clean_telegram_id is not None:
            payload["telegram_id"] = clean_telegram_id
            payload["user_epoch"] = get_user_session_epoch(clean_telegram_id)
        else:
            payload["epoch"] = get_session_epoch()
        raw_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64_payload = base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("=")
        sig = hmac.new(
            config.session_secret.encode("utf-8"),
            b64_payload.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return f"{b64_payload}.{sig}"

    def verify_session_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or "." not in token:
            return None
        try:
            b64_payload, sig = token.rsplit(".", 1)
            expected_sig = hmac.new(
                config.session_secret.encode("utf-8"),
                b64_payload.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(sig, expected_sig):
                return None
            padding = "=" * (-len(b64_payload) % 4)
            raw_bytes = base64.urlsafe_b64decode(b64_payload + padding)
            payload = json.loads(raw_bytes.decode("utf-8"))
            if int(payload.get("exp", 0)) <= int(time.time()):
                return None
            if payload.get("web_user_id") is not None:
                if payload.get("telegram_id") is not None:
                    return None
                web_user_id = int(payload["web_user_id"])
                if web_user_id <= 0:
                    return None
                if int(payload.get("web_user_epoch", -1)) != get_web_user_session_epoch(web_user_id):
                    return None
            elif payload.get("telegram_id") is not None:
                telegram_id = int(payload["telegram_id"])
                if int(payload.get("user_epoch", -1)) != get_user_session_epoch(telegram_id):
                    return None
            elif int(payload.get("epoch", -1)) != get_session_epoch():
                return None
            payload.setdefault("role", ROLE_VIEWER)
            payload.setdefault("is_allowed", True)
            return payload
        except Exception:
            return None


admin_auth_manager = AdminAuthManager()
