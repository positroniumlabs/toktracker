import base64
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

from shared.bus import get_bus
from shared.config import config
from shared.contracts import PREFIX_AUTH_CHALLENGE
from shared.database import list_telegram_users
from shared.permissions import ROLE_ADMIN, ROLE_VIEWER, is_valid_role, normalize_role
from shared.session_revocation import (
    get_session_epoch,
    get_user_session_epoch,
    get_web_user_session_epoch,
)

logger = logging.getLogger("toktracker.auth")

_ABORT = object()


class AdminAuthManager:
    """Verwaltet Telegram-Login-Challenges und signierte Session-Cookies."""

    COOKIE_NAME = "toktracker_admin_session"
    CHALLENGE_TTL_SECONDS = 600
    SESSION_TTL_SECONDS = 86400 * 7
    SESSION_TTL_GATED_SECONDS = 86400
    DELEGATED_SESSION_TTL_SECONDS = 3600
    TELEGRAM_AUTH_TTL_SECONDS = 600
    MAX_CODE_ATTEMPTS = 5

    def __init__(self) -> None:
        self._memory_challenges: Dict[str, str] = {}
        self._memory_lock = threading.RLock()
        self.bus = get_bus()

    @staticmethod
    def _serialize_challenge(challenge: Dict[str, Any]) -> str:
        return json.dumps(challenge, default=str, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _secret_digest(purpose: str, challenge_id: str, value: str) -> str:
        message = f"{purpose}:{challenge_id}:{value}".encode("utf-8")
        return hmac.new(config.session_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    @staticmethod
    def _decode_challenge(raw: str) -> Optional[Dict[str, Any]]:
        try:
            challenge = json.loads(raw)
            if not isinstance(challenge, dict):
                return None
            if float(challenge.get("expires_at", 0)) <= time.time():
                return None
            return challenge
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    @staticmethod
    def _challenge_ttl(challenge: Dict[str, Any]) -> int:
        return max(1, int(float(challenge.get("expires_at", 0)) - time.time()))

    def _cleanup_memory_expired(self) -> None:
        with self._memory_lock:
            for cid, raw in list(self._memory_challenges.items()):
                if self._decode_challenge(raw) is None:
                    self._memory_challenges.pop(cid, None)

    def _save_challenge(self, challenge: Dict[str, Any]) -> None:
        cid = str(challenge["challenge_id"])
        raw = self._serialize_challenge(challenge)
        if config.has_redis:
            self.bus.set_kv_sync(
                f"{PREFIX_AUTH_CHALLENGE}{cid}",
                raw,
                ttl=self._challenge_ttl(challenge),
            )
        else:
            with self._memory_lock:
                self._cleanup_memory_expired()
                self._memory_challenges[cid] = raw

    def _load_challenge_record(self, cid: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        if config.has_redis:
            raw = self.bus.get_kv_sync(f"{PREFIX_AUTH_CHALLENGE}{cid}")
        else:
            with self._memory_lock:
                self._cleanup_memory_expired()
                raw = self._memory_challenges.get(cid)
        if not raw:
            return None, None
        challenge = self._decode_challenge(raw)
        if challenge is None:
            return None, None
        return raw, challenge

    def _load_challenge(self, cid: str) -> Optional[Dict[str, Any]]:
        return self._load_challenge_record(cid)[1]

    def _list_active_challenges(self) -> List[Dict[str, Any]]:
        raw_items: List[str] = []
        if config.has_redis:
            for key in self.bus.scan_keys_sync(f"{PREFIX_AUTH_CHALLENGE}*"):
                raw = self.bus.get_kv_sync(key)
                if raw:
                    raw_items.append(raw)
        else:
            with self._memory_lock:
                self._cleanup_memory_expired()
                raw_items = list(self._memory_challenges.values())

        items = []
        for raw in raw_items:
            challenge = self._decode_challenge(raw)
            if challenge is not None:
                items.append(challenge)
        return items

    def _cas_challenge(self, cid: str, expected: str, challenge: Dict[str, Any]) -> bool:
        raw = self._serialize_challenge(challenge)
        if config.has_redis:
            return self.bus.cas_kv_sync(
                f"{PREFIX_AUTH_CHALLENGE}{cid}",
                expected,
                raw,
                ttl=self._challenge_ttl(challenge),
            )
        with self._memory_lock:
            if self._memory_challenges.get(cid) != expected:
                return False
            if self._decode_challenge(expected) is None:
                self._memory_challenges.pop(cid, None)
                return False
            self._memory_challenges[cid] = raw
            return True

    def _update_challenge(self, cid: str, updater: Callable[[Dict[str, Any]], Any]) -> Any:
        for _ in range(8):
            raw, challenge = self._load_challenge_record(cid)
            if raw is None or challenge is None:
                return None
            result = updater(challenge)
            if result is _ABORT:
                return None
            if self._cas_challenge(cid, raw, challenge):
                return result
        return None

    def create_challenge(
        self,
        client_info: str = "Web-Browser",
        admin_label: str = "telegram_admin",
    ) -> Dict[str, Any]:
        challenge_id = secrets.token_hex(16)
        code = f"{secrets.randbelow(900000) + 100000}"
        client_token = secrets.token_urlsafe(32)
        now = time.time()
        challenge = {
            "challenge_id": challenge_id,
            "code_hash": self._secret_digest("otp", challenge_id, code),
            "client_token_hash": self._secret_digest("client", challenge_id, client_token),
            "created_at": now,
            "expires_at": now + self.CHALLENGE_TTL_SECONDS,
            "status": "pending",
            "attempts": 0,
            "admin_label": admin_label,
            "client_info": client_info,
        }
        self._save_challenge(challenge)
        return {**challenge, "code": code, "client_token": client_token}

    def get_latest_pending_challenge(self) -> Optional[Dict[str, Any]]:
        pending = [ch for ch in self._list_active_challenges() if ch.get("status") == "pending"]
        if not pending:
            return None
        pending.sort(key=lambda c: c.get("created_at", 0), reverse=True)
        return pending[0]

    def approve_challenge(self, challenge_id: str, admin_label: str) -> Optional[Dict[str, Any]]:
        def _approve(challenge: Dict[str, Any]) -> Any:
            if challenge.get("status") not in ("pending", "approved"):
                return _ABORT
            challenge["status"] = "approved"
            challenge["admin_label"] = admin_label
            return dict(challenge)

        return self._update_challenge(challenge_id, _approve)

    def reject_challenge(self, challenge_id: str, admin_label: str) -> Optional[Dict[str, Any]]:
        def _reject(challenge: Dict[str, Any]) -> Any:
            status = challenge.get("status")
            if status == "rejected":
                return dict(challenge)
            if status not in ("pending", "approved"):
                return _ABORT
            challenge["status"] = "rejected"
            challenge["admin_label"] = admin_label
            return dict(challenge)

        return self._update_challenge(challenge_id, _reject)

    def get_recent_challenges(self, limit: int = 25) -> List[Dict[str, Any]]:
        """Liefert ausschließlich nicht-secretische Challenge-Metadaten für Diagnostics."""
        fields = ("status", "created_at", "expires_at", "attempts", "admin_label", "client_info")
        items = self._list_active_challenges()
        items.sort(key=lambda c: c.get("created_at", 0), reverse=True)
        return [{key: ch.get(key) for key in fields if key in ch} for ch in items[:limit]]

    def _client_token_valid(self, challenge: Dict[str, Any], client_token: Optional[str]) -> bool:
        expected = str(challenge.get("client_token_hash") or "")
        if not expected or not client_token:
            return False
        cid = str(challenge.get("challenge_id") or "")
        candidate = self._secret_digest("client", cid, client_token)
        return hmac.compare_digest(expected, candidate)

    def poll_challenge(self, challenge_id: str, client_token: Optional[str] = None) -> Dict[str, Any]:
        def _poll(challenge: Dict[str, Any]) -> Dict[str, Any]:
            if not self._client_token_valid(challenge, client_token):
                return {"status": "unauthorized"}
            status = str(challenge.get("status") or "pending")
            if status == "approved":
                challenge["status"] = "consumed"
                return {
                    "status": "approved",
                    "admin_label": challenge.get("admin_label") or "telegram_admin",
                    "attempts": int(challenge.get("attempts") or 0),
                }
            return {"status": status, "attempts": int(challenge.get("attempts") or 0)}

        result = self._update_challenge(challenge_id, _poll)
        return result if isinstance(result, dict) else {"status": "expired"}

    def _is_code_challenge_open(self, challenge: Dict[str, Any]) -> bool:
        return str(challenge.get("status")) in ("pending", "approved")

    def verify_code(
        self,
        code: str,
        challenge_id: Optional[str] = None,
        client_token: Optional[str] = None,
    ) -> Optional[str]:
        clean_code = (code or "").strip().replace(" ", "")
        if not clean_code or not challenge_id or not client_token:
            return None

        def _verify(challenge: Dict[str, Any]) -> Any:
            if not self._client_token_valid(challenge, client_token):
                return _ABORT
            if not self._is_code_challenge_open(challenge):
                return _ABORT

            cid = str(challenge.get("challenge_id") or challenge_id)
            expected = str(challenge.get("code_hash") or "")
            candidate = self._secret_digest("otp", cid, clean_code)
            if expected and hmac.compare_digest(expected, candidate):
                challenge["status"] = "consumed"
                return str(challenge.get("admin_label") or "telegram_admin")

            attempts = int(challenge.get("attempts") or 0) + 1
            challenge["attempts"] = attempts
            if attempts >= self.MAX_CODE_ATTEMPTS:
                challenge["status"] = "locked"
                logger.warning("Login-Challenge %s nach %s Fehlversuchen gesperrt.", cid, attempts)
            return None

        result = self._update_challenge(challenge_id, _verify)
        return str(result) if result else None

    def verify_admin_password(self, password: str) -> Optional[str]:
        clean_password = (password or "").strip()
        if config.admin_password and hmac.compare_digest(
            clean_password.encode("utf-8"), config.admin_password.encode("utf-8")
        ):
            return "env_admin"
        return None

    def _consume_auth_replay(
        self,
        purpose: str,
        value: str,
        auth_date: int,
        now: int,
        ttl_seconds: int = 86400,
    ) -> bool:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        ttl = max(1, ttl_seconds - max(0, now - auth_date))
        try:
            hits = self.bus.incr_kv_sync(f"tt:auth:{purpose}_replay:{digest}", ttl=ttl)
        except Exception as exc:
            logger.warning("Replay-Schutz für %s ist nicht verfügbar: %s", purpose, exc)
            return False
        return hits == 1

    def verify_telegram_auth(self, auth_data: Dict[str, Any]) -> Tuple[bool, Optional[str], Optional[str]]:
        received_hash = auth_data.get("hash")
        if not received_hash or not isinstance(received_hash, str):
            return False, "Fehlende Signatur (hash)", None

        try:
            auth_date = int(auth_data.get("auth_date", 0))
        except (ValueError, TypeError):
            return False, "Ungültiges auth_date Format", None

        now = int(time.time())
        if (now - auth_date) > self.TELEGRAM_AUTH_TTL_SECONDS or (auth_date - now) > 300:
            return False, "Login-Sitzung abgelaufen (älter als 10 Minuten)", None

        token = (config.telegram_bot_token or "").strip()
        if not token:
            return False, "Telegram Bot-Token nicht konfiguriert", None

        secret_key = hashlib.sha256(token.encode("utf-8")).digest()
        check_items = []
        for key in sorted(auth_data.keys()):
            if key == "hash":
                continue
            val = auth_data[key]
            if val is not None and val != "":
                check_items.append(f"{key}={val}")
        data_check_string = "\n".join(check_items)

        computed_hash = hmac.new(
            secret_key,
            data_check_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(
            computed_hash.encode("ascii"), received_hash.encode("utf-8")
        ):
            return False, "Ungültige kryptografische Signatur", None

        replay_value = f"{data_check_string}\n{received_hash}"
        if not self._consume_auth_replay(
            "telegram_widget",
            replay_value,
            auth_date,
            now,
            ttl_seconds=self.TELEGRAM_AUTH_TTL_SECONDS,
        ):
            return False, "Login-Sitzung wurde bereits verwendet oder ist nicht mehr prüfbar", None

        telegram_id = auth_data.get("id")
        username = (auth_data.get("username") or "").strip().lstrip("@")
        user_identifier = f"@{username}" if username else f"id:{telegram_id}"
        return True, None, user_identifier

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

    def validate_webapp_init_data(self, init_data: str) -> Optional[Dict[str, Any]]:
        if not init_data or not config.telegram_bot_token:
            return None
        try:
            parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
            received_hash = parsed.pop("hash", None)
            if not received_hash:
                return None

            data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
            secret_key = hmac.new(
                b"WebAppData",
                config.telegram_bot_token.encode("utf-8"),
                hashlib.sha256,
            ).digest()
            expected_hash = hmac.new(
                secret_key,
                data_check_string.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(received_hash, expected_hash):
                return None

            auth_date = int(parsed.get("auth_date", 0))
            now = int(time.time())
            if (now - auth_date) > 86400 or (auth_date - now) > 300:
                return None

            user_raw = parsed.get("user")
            user_data = json.loads(user_raw) if user_raw else {}
            if not isinstance(user_data, dict):
                return None
            if not self._consume_auth_replay("webapp", init_data, auth_date, now):
                return None

            return {
                "user": user_data,
                "auth_date": auth_date,
                "query_id": parsed.get("query_id"),
                "chat_type": parsed.get("chat_type"),
            }
        except Exception:
            return None

    def is_admin_user(self, telegram_id: Optional[int] = None, username: Optional[str] = None) -> bool:
        if telegram_id is None:
            return False
        try:
            tid = int(telegram_id)
        except (ValueError, TypeError):
            return False

        if tid in config.env_allowed_telegram_ids:
            return True

        try:
            for user in list_telegram_users():
                user_tid = user.get("telegram_id")
                if not user_tid:
                    continue
                if int(user_tid) != tid:
                    continue
                if int(user.get("is_allowed", 0)) == 1 and normalize_role(user.get("role")) == ROLE_ADMIN:
                    return True
        except Exception:
            pass
        return False


admin_auth_manager = AdminAuthManager()
