"""
Regressionstests für Session-Revocation über persistente Epochen.

Vertrag (Working Tree):
- Sessions MIT telegram_id tragen einen pro-Nutzer ``user_epoch``; Sessions ohne
  telegram_id (delegierte OTP-/Poll-/Passwort-Sessions) tragen den globalen ``epoch``.
- Nutzer-Mutationen (upsert/replace/delete) bumpen den globalen Epoch UND den
  Epoch des Zielkontos: Die Sessions des Zielkontos sowie alle delegierten
  Sessions werden invalidiert, Sessions anderer Telegram-Nutzer bleiben gültig.
- Rollen-/Status-Änderungen greifen dadurch ohne Re-Login im Sinne von
  "alter Token wird abgelehnt, frisch ausgestellter Token trägt die neue Rolle".

Test-Hygiene: Bumps schreiben bei Redis-Läufen auch in den Bus-Cache. Das
Cleanup stellt deshalb IMMER die DB-Zeile wieder her und invalidiert zusätzlich
den passenden Cache-Key über den konfigurierten Test-Bus – aber nur, wenn der
Bus prozess-lokal (MemoryBus) ist oder explizit über TOKTRACKER_TEST_REDIS_URL
für Tests freigegeben wurde. Eine produktive Redis-DB wird nie angefasst.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import os
import unittest
import uuid
from unittest.mock import patch

from shared.api_deps import enrich_session_permissions, verify_session_token
from shared.auth_store import admin_auth_manager
from shared.bus import get_bus
from shared.bus.memory_bus import MemoryBus
from shared.config import config
from shared.database import upsert_telegram_user_permission
from shared.db._base import get_db
from shared.session_revocation import (
    SESSION_EPOCH_KEY,
    SESSION_EPOCH_REDIS_KEY,
    USER_SESSION_EPOCH_PREFIX,
    USER_SESSION_EPOCH_REDIS_PREFIX,
    bump_session_epoch,
    bump_user_session_epoch,
    get_session_epoch,
    get_user_session_epoch,
)


def _register_user(role: str, is_allowed: int) -> tuple:
    tg_id = int(uuid.uuid4().int % 9_000_000_000 + 1_000_000_000)
    row = upsert_telegram_user_permission(
        identifier=str(tg_id),
        is_allowed=is_allowed,
        role=role,
        note="session revocation test",
    )
    return tg_id, int(row["id"])


def _set_epoch_row(key: str, value: int) -> None:
    """Setzt einen Epoch direkt in der Settings-Tabelle (Test-Hygiene)."""
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (`key`, `value`) VALUES (?, ?) "
            "ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)",
            (key, str(int(value))),
        )


def _bus_is_test_local() -> bool:
    """Darf der Bus-Cache angefasst werden? Niemals eine produktive Redis-DB.

    Der Bootstrap erzwingt REDIS_URL=TOKTRACKER_TEST_REDIS_URL; der Bus-Singleton
    ist daher entweder prozess-lokal (MemoryBus) oder der explizit für Tests
    freigegebene Redis.
    """
    if isinstance(get_bus(), MemoryBus):
        return True
    return bool(os.environ.get("TOKTRACKER_TEST_REDIS_URL", "").strip())


def _restore_epoch(db_key: str, redis_key: str, value: int) -> None:
    """Stellt DB-Zeile wieder her und invalidiert den zugehörigen Bus-Cache.

    Nach dem Löschen des Cache-Keys liest ``_get_epoch`` wieder aus der DB
    (der CAS-Init mit erwartetem "" schlägt bei fehlendem Key auf beiden
    Bussen fehl), sodass Folge-Tests deterministisch den DB-Stand sehen.
    """
    _set_epoch_row(db_key, value)
    if not _bus_is_test_local():
        return
    try:
        get_bus().delete_kv_sync(redis_key)
    except Exception:
        pass


def _user_epoch_key(telegram_id: int) -> str:
    return f"{USER_SESSION_EPOCH_PREFIX}{int(telegram_id)}"


def _user_epoch_redis_key(telegram_id: int) -> str:
    return f"{USER_SESSION_EPOCH_REDIS_PREFIX}{int(telegram_id)}"


def _restore_global_epoch(value: int) -> None:
    _restore_epoch(SESSION_EPOCH_KEY, SESSION_EPOCH_REDIS_KEY, value)


def _restore_user_epoch(telegram_id: int, value: int) -> None:
    _restore_epoch(_user_epoch_key(telegram_id), _user_epoch_redis_key(telegram_id), value)


class TestSessionRevocation(unittest.TestCase):
    def test_role_change_revokes_old_session(self):
        tg_id, _uid = _register_user(role="admin", is_allowed=1)
        global_before = get_session_epoch()
        user_before = get_user_session_epoch(tg_id)
        try:
            token = admin_auth_manager.create_session_token(
                admin_label=f"tg_{tg_id}", role="admin", is_allowed=True, telegram_id=tg_id
            )
            payload = verify_session_token(token)
            self.assertIsNotNone(payload)
            self.assertEqual(payload["role"], "admin")

            # Herabstufung in der DB invalidiert den alten Token über den Epoch-Bump:
            upsert_telegram_user_permission(identifier=str(tg_id), is_allowed=1, role="viewer")
            self.assertIsNone(admin_auth_manager.verify_session_token(token))

            # Ein frisch ausgestellter Token trägt die neue Rolle (aus der DB).
            fresh = admin_auth_manager.create_session_token(
                admin_label=f"tg_{tg_id}", role="admin", is_allowed=True, telegram_id=tg_id
            )
            refreshed = verify_session_token(fresh)
            self.assertIsNotNone(refreshed)
            self.assertEqual(refreshed["role"], "viewer")
        finally:
            _restore_global_epoch(global_before)
            _restore_user_epoch(tg_id, user_before)

    def test_block_revokes_old_session(self):
        tg_id, _uid = _register_user(role="user", is_allowed=1)
        global_before = get_session_epoch()
        user_before = get_user_session_epoch(tg_id)
        try:
            token = admin_auth_manager.create_session_token(
                admin_label=f"tg_{tg_id}", role="user", is_allowed=True, telegram_id=tg_id
            )
            payload = verify_session_token(token)
            self.assertEqual(int(payload["is_allowed"]), 1)

            upsert_telegram_user_permission(identifier=str(tg_id), is_allowed=-1, role="user")
            # Alter Token ist durch den Epoch-Bump ungültig ...
            self.assertIsNone(admin_auth_manager.verify_session_token(token))

            # ... und ein neuer Token spiegelt die Sperre.
            fresh = admin_auth_manager.create_session_token(
                admin_label=f"tg_{tg_id}", role="user", is_allowed=True, telegram_id=tg_id
            )
            refreshed = verify_session_token(fresh)
            self.assertEqual(int(refreshed["is_allowed"]), -1)
        finally:
            _restore_global_epoch(global_before)
            _restore_user_epoch(tg_id, user_before)

    def test_user_mutation_keeps_other_telegram_sessions_valid(self):
        tg_a, _ua = _register_user(role="admin", is_allowed=1)
        tg_b, _ub = _register_user(role="admin", is_allowed=1)
        global_before = get_session_epoch()
        user_a_before = get_user_session_epoch(tg_a)
        try:
            token_a = admin_auth_manager.create_session_token(telegram_id=tg_a, admin_label="a")
            token_b = admin_auth_manager.create_session_token(telegram_id=tg_b, admin_label="b")
            delegated = admin_auth_manager.create_session_token(admin_label="delegated")
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_a))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(delegated))

            # Mutation an Konto A bumped globalen Epoch + Epoch von A.
            upsert_telegram_user_permission(identifier=str(tg_a), is_allowed=1, role="viewer")

            self.assertIsNone(admin_auth_manager.verify_session_token(token_a))
            # Konto B ist nicht betroffen ...
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))
            # ... delegierte Sessions (globaler Epoch) schon.
            self.assertIsNone(admin_auth_manager.verify_session_token(delegated))
        finally:
            _restore_global_epoch(global_before)
            _restore_user_epoch(tg_a, user_a_before)

    def test_global_epoch_bump_invalidates_delegated_sessions_only(self):
        tg_id, _uid = _register_user(role="admin", is_allowed=1)
        global_before = get_session_epoch()
        try:
            telegram_token = admin_auth_manager.create_session_token(telegram_id=tg_id, admin_label="tg")
            delegated = admin_auth_manager.create_session_token(admin_label="delegated")

            bump_session_epoch()

            self.assertIsNone(admin_auth_manager.verify_session_token(delegated))
            # Telegram-Sessions prüfen gegen user_epoch, nicht gegen den globalen Epoch.
            self.assertIsNotNone(admin_auth_manager.verify_session_token(telegram_token))
        finally:
            _restore_global_epoch(global_before)

    def test_user_epoch_bump_invalidates_only_that_user(self):
        tg_a, _ua = _register_user(role="admin", is_allowed=1)
        tg_b, _ub = _register_user(role="admin", is_allowed=1)
        user_a_before = get_user_session_epoch(tg_a)
        try:
            token_a = admin_auth_manager.create_session_token(telegram_id=tg_a, admin_label="a")
            token_b = admin_auth_manager.create_session_token(telegram_id=tg_b, admin_label="b")
            delegated = admin_auth_manager.create_session_token(admin_label="delegated")

            bump_user_session_epoch(tg_a)

            self.assertIsNone(admin_auth_manager.verify_session_token(token_a))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))
            self.assertIsNotNone(admin_auth_manager.verify_session_token(delegated))
        finally:
            _restore_user_epoch(tg_a, user_a_before)

    def test_otp_sessions_keep_token_role(self):
        # OTP-Sessions tragen KEINE telegram_id (sub = freigebender Admin).
        # Der Refresh darf hier nicht greifen, sonst erbte der Login-Nutzer
        # die Rechte des Approvers.
        tg_id, _uid = _register_user(role="viewer", is_allowed=1)
        token = admin_auth_manager.create_session_token(
            admin_label="@approving_admin", role="admin", is_allowed=True, telegram_id=None
        )
        payload = verify_session_token(token)
        self.assertEqual(payload["role"], "admin")
        self.assertNotIn("telegram_id", payload or {})

    def test_enrich_reloads_role_from_db(self):
        # Defense-in-Depth: die Anreicherung lädt Rolle/Status pro Request aus der DB.
        tg_id, _uid = _register_user(role="admin", is_allowed=1)
        global_before = get_session_epoch()
        user_before = get_user_session_epoch(tg_id)
        try:
            payload = {"sub": f"tg_{tg_id}", "telegram_id": tg_id, "role": "admin", "is_allowed": True}
            upsert_telegram_user_permission(identifier=str(tg_id), is_allowed=1, role="viewer")
            result = enrich_session_permissions(dict(payload))
            self.assertEqual(result["role"], "viewer")
        finally:
            _restore_global_epoch(global_before)
            _restore_user_epoch(tg_id, user_before)

    def test_enrich_without_telegram_id_is_unchanged(self):
        payload = {"sub": "api_key", "role": "admin", "is_allowed": True}
        result = enrich_session_permissions(dict(payload))
        self.assertEqual(result["role"], "admin")
        self.assertTrue(result["is_allowed"])


class TestEpochRedisModeDeterminism(unittest.TestCase):
    """Dieselben Epoch-Szenarien im Redis-Modus (has_redis=True).

    Ohne TOKTRACKER_TEST_REDIS_URL steht der prozess-lokale MemoryBus als
    Redis-Ersatz zur Verfügung; mit gesetzter Test-URL läuft derselbe Code
    gegen den konfigurierten Test-Redis (der Bus-Singleton wird vom Bootstrap
    festgelegt und durch das Patchen von config.redis_url nicht ersetzt).
    Jedes Szenario läuft zweimal hintereinander mit Cleanup dazwischen, um
    Determinismus und Wiederholbarkeit zu beweisen.
    """

    def setUp(self):
        # has_redis=True erzwingen; der Bus-Singleton bleibt der Test-Bus.
        self._redis_patch = patch.object(config, "redis_url", "redis://epoch-test-mode")
        self._redis_patch.start()

    def tearDown(self):
        self._redis_patch.stop()

    def _run_twice(self, scenario) -> None:
        for iteration in (1, 2):
            with self.subTest(iteration=iteration):
                scenario()

    def test_global_bump_invalidates_delegated_only(self):
        def scenario():
            tg_id, _uid = _register_user(role="admin", is_allowed=1)
            global_before = get_session_epoch()
            user_before = get_user_session_epoch(tg_id)
            try:
                telegram_token = admin_auth_manager.create_session_token(telegram_id=tg_id)
                delegated = admin_auth_manager.create_session_token(admin_label="delegated")
                self.assertIsNotNone(admin_auth_manager.verify_session_token(delegated))

                bump_session_epoch()

                self.assertIsNone(admin_auth_manager.verify_session_token(delegated))
                self.assertIsNotNone(admin_auth_manager.verify_session_token(telegram_token))
            finally:
                # Register + expliziter Bump haben global und user(tg_id) angefasst.
                _restore_global_epoch(global_before)
                _restore_user_epoch(tg_id, user_before)

        self._run_twice(scenario)

    def test_user_bump_invalidates_only_target(self):
        def scenario():
            tg_a, _ua = _register_user(role="admin", is_allowed=1)
            tg_b, _ub = _register_user(role="admin", is_allowed=1)
            global_before = get_session_epoch()
            user_a_before = get_user_session_epoch(tg_a)
            user_b_before = get_user_session_epoch(tg_b)
            try:
                token_a = admin_auth_manager.create_session_token(telegram_id=tg_a)
                token_b = admin_auth_manager.create_session_token(telegram_id=tg_b)
                delegated = admin_auth_manager.create_session_token(admin_label="delegated")

                bump_user_session_epoch(tg_a)

                self.assertIsNone(admin_auth_manager.verify_session_token(token_a))
                self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))
                self.assertIsNotNone(admin_auth_manager.verify_session_token(delegated))
            finally:
                _restore_global_epoch(global_before)
                _restore_user_epoch(tg_a, user_a_before)
                _restore_user_epoch(tg_b, user_b_before)

        self._run_twice(scenario)

    def test_mutation_bumps_global_and_target_epoch(self):
        def scenario():
            tg_id, _uid = _register_user(role="admin", is_allowed=1)
            global_before = get_session_epoch()
            user_before = get_user_session_epoch(tg_id)
            try:
                token = admin_auth_manager.create_session_token(telegram_id=tg_id)
                delegated = admin_auth_manager.create_session_token(admin_label="delegated")

                upsert_telegram_user_permission(identifier=str(tg_id), is_allowed=1, role="viewer")

                self.assertIsNone(admin_auth_manager.verify_session_token(token))
                self.assertIsNone(admin_auth_manager.verify_session_token(delegated))
                # Cache und DB müssen nach dem Bump übereinstimmen.
                self.assertEqual(get_session_epoch(), global_before + 1)
                self.assertEqual(get_user_session_epoch(tg_id), user_before + 1)
            finally:
                _restore_global_epoch(global_before)
                _restore_user_epoch(tg_id, user_before)
            # Nach dem Cleanup sieht der nächste Lesezugriff wieder den DB-Stand.
            self.assertEqual(get_session_epoch(), global_before)
            self.assertEqual(get_user_session_epoch(tg_id), user_before)

        self._run_twice(scenario)


if __name__ == "__main__":
    unittest.main()
