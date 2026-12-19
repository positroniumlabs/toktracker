"""
Regressionstests für die Security-Review-Fixes im Working Tree.

Abgedeckte Verträge (jeweils gegen den tatsächlichen Working Tree; Stand nach
Entfernung der Telegram-Web-Logins und der Mini-App):
1. Numerische ``get_telegram_user_by_identifier``/``upsert``-Auflösung nutzt nur
   ``telegram_id``: kein ``OR id``-Match auf DB-Record-IDs und kein Username-Fallback
   bei numerischer ID.
2. ``enrich_session_permissions`` lädt bei Sessions OHNE ``telegram_id`` keine
   Overrides über ``sub`` (delegierte Sessions erben keine fremden Rechte).
3. Permissions-PUT (`/api/telegram/users/{id}/permissions`) erzwingt die
   Rollenhierarchie über ``_assert_can_manage_target``.
4. Epoch-Speicher ist MariaDB-authoritativ (kein Redis-Cache mehr): ``get_*``
   liest immer die Settings-Tabelle, ``_bump_epoch`` erhöht atomar per
   ``INSERT ... ON DUPLICATE KEY UPDATE``. Parallele Bumps verlieren kein
   Update, sequenzielle Bumps sind strikt monoton, und gültige/ungültige
   Tokens folgen dem DB-Epoch-Stand.
5. ``BotClient`` wandelt RPC-Exceptions in ``ok=False`` um (nachgewiesen am
   verbleibenden Account-Setup-RPC); RPC-Payload enthält keine Secrets.

Entfernt mit den Telegram-Web-Logins/Mini-App (nicht mehr Teil dieses Vertrags):
Widget-/WebApp-initData-Replay-Tests, Poll-Endpunkt-Header-Tests und die
statischen Frontend-Regressionen für ``miniapp.js``/Challenge-Rendering.

Test-Hygiene: Epoch-Tests stellen ausschließlich die DB-Zeile in der
Settings-Tabelle wieder her – es gibt keinen Bus-Cache mehr, der invalidiert
werden müsste.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import itertools
import threading
import unittest
import uuid
from unittest.mock import patch

import httpx

from app import app
from shared.api_deps import enrich_session_permissions
from shared.auth_store import admin_auth_manager
from shared.bot_client import BotClient
from shared.config import config
from shared.database import (
    get_telegram_user_by_id,
    get_telegram_user_by_identifier,
    replace_telegram_user_permissions,
    upsert_telegram_user_permission,
)
from shared.db._base import get_db
from shared.permissions import (
    PERM_ANALYTICS_VIEW,
    PERM_USERS_MANAGE,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_USER,
    ROLE_VIEWER,
)
from shared.session_revocation import (
    SESSION_EPOCH_KEY,
    USER_SESSION_EPOCH_PREFIX,
    bump_session_epoch,
    bump_user_session_epoch,
    get_session_epoch,
    get_user_session_epoch,
)

_IP_COUNTER = itertools.count(1)


def _next_client_ip() -> str:
    """Eindeutige Test-IP pro HTTP-Test (TEST-NET-3, für Dokumentation reserviert).

    Verhindert, dass sich die Auth-Ratelimit-Bucket über Testdateien hinweg
    aufaddieren (gleicher Default-Client des ASGITransport).
    """
    return f"203.0.113.{next(_IP_COUNTER) % 250 + 1}"


def _unique_telegram_id() -> int:
    """10-stellige Telegram-ID, disjunkt zu den kleinen DB-Record-IDs."""
    return int(uuid.uuid4().int % 8_000_000_000 + 1_000_000_000)


def _unique_username(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _read_db_epoch(key: str) -> int:
    with get_db() as conn:
        row = conn.execute(
            "SELECT `value` FROM settings WHERE `key` = ?", (key,)
        ).fetchone()
    try:
        return max(0, int(str(row["value"]) if row else "0"))
    except (TypeError, ValueError):
        return 0


def _write_db_epoch(key: str, value: int) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (`key`, `value`) VALUES (?, ?) "
            "ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)",
            (key, str(int(value))),
        )


def _user_epoch_key(telegram_id: int) -> str:
    return f"{USER_SESSION_EPOCH_PREFIX}{int(telegram_id)}"


class TestNumericIdentifierResolution(unittest.TestCase):
    """Fix 3: Numerische Identifier lösen ausschließlich über telegram_id auf."""

    def test_get_by_identifier_ignores_record_id(self):
        telegram_id = _unique_telegram_id()
        row = upsert_telegram_user_permission(
            identifier=str(telegram_id),
            is_allowed=1,
            role=ROLE_USER,
            note="sr identifier test",
        )
        record_id = int(row["id"])
        self.assertNotEqual(record_id, telegram_id)

        # Positativkontrolle: Telegram-ID, Präfixe und @username funktionieren.
        self.assertEqual(int(get_telegram_user_by_identifier(str(telegram_id))["id"]), record_id)
        self.assertEqual(int(get_telegram_user_by_identifier(f"tg_{telegram_id}")["id"]), record_id)
        self.assertEqual(int(get_telegram_user_by_identifier(f"id:{telegram_id}")["id"]), record_id)

        # Regression: die DB-Record-ID darf nicht mehr als numerischer Identifier
        # matchen (früher: WHERE telegram_id = ? OR id = ?).
        found = get_telegram_user_by_identifier(str(record_id))
        if found is not None:
            # Ein Treffer ist nur über eine echte telegram_id == record_id legitim.
            self.assertEqual(
                int(found["telegram_id"]),
                record_id,
                "Numerische Identifier dürfen nur über telegram_id auflösen",
            )
            self.assertNotEqual(int(found["id"]), record_id)

    def test_upsert_numeric_ignores_record_id(self):
        telegram_id = _unique_telegram_id()
        victim = upsert_telegram_user_permission(
            identifier=str(telegram_id),
            is_allowed=1,
            role=ROLE_ADMIN,
            note="sr upsert record-id test",
        )
        record_id = int(victim["id"])

        # Numerischer Identifier == Record-ID des Opfers: darf das Opfer nicht treffen.
        result = upsert_telegram_user_permission(
            identifier=str(record_id),
            is_allowed=1,
            role=ROLE_VIEWER,
            note="sr upsert via record id",
        )
        self.assertEqual(int(result["telegram_id"]), record_id)
        self.assertNotEqual(int(result["id"]), record_id)

        unchanged = get_telegram_user_by_id(record_id)
        self.assertEqual(int(unchanged["telegram_id"]), telegram_id)
        self.assertEqual(unchanged["role"], ROLE_ADMIN)

    def test_upsert_numeric_ignores_username_fallback(self):
        # Opfer mit bekanntem Username; numerische ID existiert nicht.
        victim_tg_id = _unique_telegram_id()
        username = _unique_username("sr_fallback")
        victim = upsert_telegram_user_permission(
            identifier=f"@{username}",
            is_allowed=1,
            role=ROLE_ADMIN,
            telegram_id_override=victim_tg_id,
            note="sr username fallback test",
        )
        new_tg_id = _unique_telegram_id()

        # Früher: numerische ID nicht gefunden -> Fallback auf den Username und
        # UPDATE des Opfers (inkl. telegram_id-Übernahme). Muss jetzt ein NEUER
        # Datensatz sein, das Opfer bleibt unverändert.
        result = upsert_telegram_user_permission(
            identifier=str(new_tg_id),
            is_allowed=1,
            role=ROLE_VIEWER,
            username_override=username,
            note="sr numeric without fallback",
        )
        self.assertEqual(int(result["telegram_id"]), new_tg_id)
        self.assertNotEqual(int(result["id"]), int(victim["id"]))

        unchanged = get_telegram_user_by_id(int(victim["id"]))
        self.assertEqual(int(unchanged["telegram_id"]), victim_tg_id)
        self.assertEqual(unchanged["role"], ROLE_ADMIN)


class TestEnrichSessionPermissions(unittest.TestCase):
    """Fix 4: Sessions ohne telegram_id laden keine Overrides über sub."""

    def _register_target(self) -> tuple:
        telegram_id = _unique_telegram_id()
        username = _unique_username("sr_enrich")
        row = upsert_telegram_user_permission(
            identifier=f"@{username}",
            is_allowed=1,
            role=ROLE_VIEWER,
            telegram_id_override=telegram_id,
            note="sr enrich test",
        )
        replace_telegram_user_permissions(
            int(row["id"]), grants=[PERM_ANALYTICS_VIEW], created_by="sr-test"
        )
        return telegram_id, username, int(row["id"])

    def test_sub_label_does_not_load_overrides(self):
        _telegram_id, username, _record_id = self._register_target()

        # Delegierte Session (z.B. ENV-Fallback): sub ist ein freies Label.
        # Früher lud enrich über sub die Overrides des gleichnamigen DB-Nutzers.
        payload = {"sub": f"@{username}", "role": ROLE_ADMIN, "is_allowed": True}
        result = enrich_session_permissions(dict(payload))

        self.assertEqual(result["role"], ROLE_ADMIN)
        self.assertTrue(result["is_allowed"])
        self.assertEqual(result["permission_grants"], [])
        self.assertEqual(result["permission_denies"], [])

    def test_telegram_id_loads_overrides_and_role(self):
        telegram_id, _username, _record_id = self._register_target()

        payload = {
            "sub": "irgendEinLabel",
            "telegram_id": telegram_id,
            "role": ROLE_ADMIN,
            "is_allowed": True,
        }
        result = enrich_session_permissions(dict(payload))

        # Rolle/Status kommen aus der DB, Overrides werden geladen.
        self.assertEqual(result["role"], ROLE_VIEWER)
        self.assertEqual(int(result["is_allowed"]), 1)
        self.assertEqual(result["permission_grants"], [PERM_ANALYTICS_VIEW])

    def test_unknown_telegram_id_fails_closed(self):
        payload = {
            "sub": "label",
            "telegram_id": _unique_telegram_id(),
            "role": ROLE_ADMIN,
            "is_allowed": True,
        }
        result = enrich_session_permissions(dict(payload))
        self.assertEqual(result["role"], ROLE_VIEWER)
        self.assertEqual(int(result["is_allowed"]), 0)
        self.assertEqual(result["permission_grants"], [])


class TestPermissionsPutHierarchy(unittest.IsolatedAsyncioTestCase):
    """Fix 5: Permissions-PUT erzwingt die Rollenhierarchie (_assert_can_manage_target)."""

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=(_next_client_ip(), 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    def _create_user(self, role: str, grants=()) -> dict:
        telegram_id = _unique_telegram_id()
        user = upsert_telegram_user_permission(
            identifier=str(telegram_id),
            is_allowed=1,
            role=role,
            first_name="SR Hierarchy",
            username_override=_unique_username("sr_hier"),
            note="sr hierarchy test",
        )
        if grants:
            replace_telegram_user_permissions(
                int(user["id"]), grants=list(grants), created_by="sr-test"
            )
        return user

    def _headers(self, user: dict) -> dict:
        token = admin_auth_manager.create_session_token(
            admin_label=f"@{user['username']}",
            role=user.get("role") or ROLE_USER,
            is_allowed=True,
            telegram_id=int(user["telegram_id"]),
        )
        return {"X-Admin-Session": token}

    async def _put_permissions(self, actor: dict, target: dict, grants=()):
        return await self.client.put(
            f"/api/telegram/users/{int(target['id'])}/permissions",
            headers=self._headers(actor),
            json={"grants": list(grants), "denies": []},
        )

    async def test_moderator_cannot_edit_admin_target(self):
        target = self._create_user(ROLE_ADMIN)
        actor = self._create_user(ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])

        res = await self._put_permissions(actor, target, grants=[PERM_ANALYTICS_VIEW])
        self.assertEqual(res.status_code, 403, res.text)

        unchanged = get_telegram_user_by_id(int(target["id"]))
        self.assertEqual(unchanged["role"], ROLE_ADMIN)

    async def test_lower_role_cannot_edit_higher_role_target(self):
        target = self._create_user(ROLE_MODERATOR)
        actor = self._create_user(ROLE_USER, grants=[PERM_USERS_MANAGE])

        res = await self._put_permissions(actor, target, grants=[PERM_ANALYTICS_VIEW])
        self.assertEqual(res.status_code, 403, res.text)

    async def test_admin_can_edit_lower_role_target(self):
        target = self._create_user(ROLE_MODERATOR)
        actor = self._create_user(ROLE_ADMIN)

        res = await self._put_permissions(actor, target, grants=[PERM_ANALYTICS_VIEW])
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["ok"])
        self.assertIn(PERM_ANALYTICS_VIEW, res.json()["grants"])

    async def test_same_role_can_edit_same_role_target(self):
        target = self._create_user(ROLE_MODERATOR)
        actor = self._create_user(ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])

        res = await self._put_permissions(actor, target, grants=[PERM_ANALYTICS_VIEW])
        self.assertEqual(res.status_code, 200, res.text)


class TestEpochMariaDbAuthoritative(unittest.TestCase):
    """Fix 6: Epochs sind MariaDB-authoritativ – es gibt keinen Redis-Cache mehr.

    ``get_*`` liest immer die Settings-Tabelle, ``_bump_epoch`` erhöht atomar
    per ``INSERT ... ON DUPLICATE KEY UPDATE``. Bewiesen wird:
    - Reads spiegeln direkt den DB-Stand (kein Cache dazwischen),
    - sequenzielle Bumps sind strikt monoton (+1 pro Bump),
    - parallele Bumps verlieren kein Update (atomarer Inkrement in der DB),
    - gültige/ungültige Tokens folgen dem DB-Epoch-Stand.
    """

    def setUp(self):
        self._global_snapshot = _read_db_epoch(SESSION_EPOCH_KEY)
        self._user_snapshots: dict[int, int] = {}

    def tearDown(self):
        # Test-Hygiene: ausschließlich DB-Zeilen wiederherstellen.
        _write_db_epoch(SESSION_EPOCH_KEY, self._global_snapshot)
        for telegram_id, value in self._user_snapshots.items():
            _write_db_epoch(_user_epoch_key(telegram_id), value)

    def _snapshot_user_epoch(self, telegram_id: int) -> int:
        value = get_user_session_epoch(telegram_id)
        self._user_snapshots.setdefault(telegram_id, value)
        return value

    def test_get_reads_db_authoritatively(self):
        """Ein direkt in die DB geschriebener Stand ist sofort sichtbar (kein Cache)."""
        base = self._global_snapshot
        _write_db_epoch(SESSION_EPOCH_KEY, base + 50)
        try:
            self.assertEqual(get_session_epoch(), base + 50)
            self.assertEqual(_read_db_epoch(SESSION_EPOCH_KEY), base + 50)
        finally:
            _write_db_epoch(SESSION_EPOCH_KEY, base)

        tg_id = _unique_telegram_id()
        user_base = self._snapshot_user_epoch(tg_id)
        _write_db_epoch(_user_epoch_key(tg_id), user_base + 70)
        try:
            self.assertEqual(get_user_session_epoch(tg_id), user_base + 70)
        finally:
            _write_db_epoch(_user_epoch_key(tg_id), user_base)

    def test_sequential_bumps_are_strictly_monotonic(self):
        base = self._global_snapshot
        _write_db_epoch(SESSION_EPOCH_KEY, base)
        try:
            for step in range(1, 6):
                returned = bump_session_epoch()
                self.assertEqual(returned, base + step)
                self.assertEqual(_read_db_epoch(SESSION_EPOCH_KEY), base + step)
                self.assertEqual(get_session_epoch(), base + step)
        finally:
            _write_db_epoch(SESSION_EPOCH_KEY, base)

    def test_parallel_bumps_are_atomic(self):
        """8 parallele Bumps: kein verlorenes Update, jeder Zwischenstand genau einmal."""
        thread_count = 8
        base = self._global_snapshot
        # Zeile vorab anlegen, damit alle Bumps den UPDATE-Zweig nehmen.
        _write_db_epoch(SESSION_EPOCH_KEY, base)
        barrier = threading.Barrier(thread_count)
        returned: list[int] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=10)
                value = bump_session_epoch()
                with lock:
                    returned.append(value)
            except Exception as exc:  # pragma: no cover - Diagnostik
                with lock:
                    errors.append(exc)

        try:
            threads = [threading.Thread(target=worker) for _ in range(thread_count)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            self.assertEqual(errors, [])
            # Atomarer Inkrement in der DB: kein Update geht verloren …
            self.assertEqual(_read_db_epoch(SESSION_EPOCH_KEY), base + thread_count)
            self.assertEqual(get_session_epoch(), base + thread_count)
            # … und jeder Zwischenstand wird genau einmal zurückgegeben.
            self.assertEqual(sorted(returned), list(range(base + 1, base + thread_count + 1)))
        finally:
            _write_db_epoch(SESSION_EPOCH_KEY, base)

    def test_tokens_follow_db_epoch(self):
        """Gültige/ungültige Tokens folgen dem DB-Epoch-Stand (global + pro Nutzer)."""
        tg_a = _unique_telegram_id()
        tg_b = _unique_telegram_id()
        for tg_id in (tg_a, tg_b):
            upsert_telegram_user_permission(
                identifier=str(tg_id), is_allowed=1, role=ROLE_ADMIN, note="sr epoch token test"
            )
        global_before = get_session_epoch()
        user_a_before = self._snapshot_user_epoch(tg_a)
        user_b_before = self._snapshot_user_epoch(tg_b)
        try:
            delegated = admin_auth_manager.create_session_token(admin_label="sr-delegated")
            token_a = admin_auth_manager.create_session_token(telegram_id=tg_a, admin_label="sr-a")
            token_b = admin_auth_manager.create_session_token(telegram_id=tg_b, admin_label="sr-b")
            self.assertIsNotNone(admin_auth_manager.verify_session_token(delegated))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_a))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))

            # Globaler Bump: delegierte Sessions ungültig, Telegram-Sessions gültig.
            bump_session_epoch()
            self.assertIsNone(admin_auth_manager.verify_session_token(delegated))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_a))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))
            # Frisch ausgestellter delegierter Token trägt den neuen Stand und ist gültig.
            fresh = admin_auth_manager.create_session_token(admin_label="sr-delegated-fresh")
            self.assertIsNotNone(admin_auth_manager.verify_session_token(fresh))

            # Nutzer-Bump: nur die Sessions des Zielkontos werden ungültig.
            bump_user_session_epoch(tg_a)
            self.assertIsNone(admin_auth_manager.verify_session_token(token_a))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))
        finally:
            _write_db_epoch(SESSION_EPOCH_KEY, global_before)
            _write_db_epoch(_user_epoch_key(tg_a), user_a_before)
            _write_db_epoch(_user_epoch_key(tg_b), user_b_before)


class TestBotClientRpcHardening(unittest.IsolatedAsyncioTestCase):
    """Fix 7: BotClient wandelt RPC-Fehler in ok=False um; keine Secrets im Payload.

    Nachgewiesen am verbleibenden RPC-Pfad ``send_account_setup_message`` (die
    Login-Challenge-RPC ``send_login_challenge`` ist mit den Telegram-Web-Logins
    entfernt worden).
    """

    def setUp(self):
        self._redis_patch = patch.object(config, "redis_url", "redis://sr-botclient-test")
        self._redis_patch.start()
        self.addCleanup(self._redis_patch.stop)
        self._role_patch = patch.object(config, "service_role", "api")
        self._role_patch.start()
        self.addCleanup(self._role_patch.stop)
        self.client = BotClient()

    async def test_rpc_exception_returns_ok_false(self):
        with patch.object(
            self.client.bus, "rpc_call", side_effect=RuntimeError("rpc down")
        ):
            res = await self.client.send_account_setup_message(
                chat_id=123456,
                username="sr_user",
                setup_url="https://example.test/account/setup?token=abc",
            )

        self.assertFalse(res["ok"])
        self.assertIn("error", res)

    async def test_rpc_payload_contains_no_secrets(self):
        captured: dict = {}

        def fake_rpc(queue, payload, timeout=3.5):
            captured["queue"] = queue
            captured["payload"] = dict(payload)
            return {"ok": False, "error": "keine Zustellung"}

        with patch.object(self.client.bus, "rpc_call", side_effect=fake_rpc):
            res = await self.client.send_account_setup_message(
                chat_id=123456,
                username="sr_user",
                setup_url="https://example.test/account/setup?token=abc",
            )

        self.assertFalse(res["ok"])
        payload = captured["payload"]
        self.assertEqual(payload["action"], "send_account_setup")
        self.assertEqual(
            set(payload.keys()), {"action", "chat_id", "username", "setup_url"}
        )
        # Keine Login-Secrets (Code/Challenge/Tokens) im RPC-Payload.
        for forbidden in ("code", "otp", "challenge_id", "client_token", "password"):
            self.assertNotIn(forbidden, payload)

    async def test_non_dict_rpc_response_fails_closed(self):
        def fake_rpc(queue, payload, timeout=3.5):
            return ["keine", "dict", "antwort"]

        with patch.object(self.client.bus, "rpc_call", side_effect=fake_rpc):
            res = await self.client.send_account_setup_message(
                chat_id=123456,
                username="sr_user",
                setup_url="https://example.test/account/setup?token=abc",
            )

        self.assertFalse(res["ok"])
        self.assertIn("error", res)


if __name__ == "__main__":
    unittest.main()
