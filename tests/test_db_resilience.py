"""
D-07/D-08/S-10: Pool-Zähler, GET_LOCK fail-closed, Env-Admin-Provisionierung.

- D-07: Im blockierenden Stale-Replacement-Pfad müssen die Pool-Zähler paarig
  bleiben (close -1, open +1); der Pool darf die Verbindungszahl nicht
  unterschätzen und max_size nicht unterlaufen.
- D-08: init_db bricht ab, wenn GET_LOCK nicht acquiert werden kann, und setzt
  _db_initialized erst nach erfolgreicher Initialisierung.
- S-10: Env-Admins werden nur erstmalig provisioniert; ein Revoke überlebt
  init_db(). Der explizite Break-Glass-Schalter reaktiviert einmalig.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import threading
import unittest
from unittest import mock

import shared.db._base as db_base
import shared.db.schema as schema_module
from shared.config import config
from shared.db._base import MariaDBConnectionPool, get_db
from shared.db.schema import init_db
from shared.db.settings import update_settings
from shared.db.users import check_telegram_user_access, replace_telegram_user_permissions
from shared.permissions import PERM_ANALYTICS_VIEW, ROLE_MODERATOR, ROLE_USER


class _FakeConn:
    """Minimale Fake-Verbindung für Pool-Tests."""

    def __init__(self, name: str, stale: bool = False):
        self.name = name
        self.stale = stale
        self.closed = False

    def ping(self, reconnect: bool = True) -> None:
        if self.stale:
            raise RuntimeError(f"{self.name} ist stale")

    def close(self) -> None:
        self.closed = True

    def rollback(self) -> None:
        pass


class TestPoolStaleReplacementCounters(unittest.TestCase):
    """D-07: Zähler bleiben im blockierenden Stale-Pfad paarig."""

    def test_blocking_stale_replacement_keeps_created_paired(self):
        pool = MariaDBConnectionPool(max_size=1, timeout=5.0)
        opened = []

        def fake_open(include_db: bool = True):
            conn = _FakeConn(f"conn-{len(opened)}")
            opened.append(conn)
            return conn

        with mock.patch.object(db_base, "_open_connection", side_effect=fake_open):
            first = pool.get_connection()
            self.assertEqual(pool._created, 1)

            # Zweiter Aufruf blockiert (max_size=1, erste Verbindung ist draußen).
            result = {}

            def second_get():
                result["conn"] = pool.get_connection()

            thread = threading.Thread(target=second_get)
            thread.start()
            # Erste Verbindung als stale markieren und zurückgeben -> der
            # blockierende Aufruf erhält sie und muss sie ersetzen.
            first.stale = True
            pool.release_connection(first)
            thread.join(timeout=10.0)

            self.assertFalse(thread.is_alive(), "zweiter get_connection blockiert dauerhaft")
            replacement = result.get("conn")
            self.assertIsNotNone(replacement)
            self.assertIsNot(replacement, first)
            # D-07: eine geschlossene (stale) + eine geöffnete (Ersatz-)Verbindung
            # -> Zähler muss bei 1 bleiben, nicht auf 0 fallen.
            self.assertEqual(pool._created, 1)

    def test_failed_replacement_open_releases_slot(self):
        pool = MariaDBConnectionPool(max_size=1, timeout=5.0)

        def fake_open(include_db: bool = True):
            return _FakeConn("conn-0")

        with mock.patch.object(db_base, "_open_connection", side_effect=fake_open):
            first = pool.get_connection()
            self.assertEqual(pool._created, 1)
            result = {}

            def second_get():
                try:
                    result["conn"] = pool.get_connection()
                except Exception as exc:  # noqa: BLE001
                    result["error"] = exc

            thread = threading.Thread(target=second_get)
            thread.start()
            first.stale = True
            # Ersatz-Öffnen schlägt fehl -> Slot muss freigegeben werden.
            with mock.patch.object(
                db_base, "_open_connection", side_effect=RuntimeError("open failed")
            ):
                pool.release_connection(first)
                thread.join(timeout=10.0)
            self.assertFalse(thread.is_alive())
            self.assertIsInstance(result.get("error"), RuntimeError)
            self.assertEqual(pool._created, 0)


class _FakeLockCursor:
    def __init__(self, acquired: int):
        self._acquired = acquired

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        pass

    def fetchone(self):
        return {"acquired": self._acquired}


class _FakeLockConn:
    def __init__(self, acquired: int):
        self._acquired = acquired
        self.closed = False

    def cursor(self):
        return _FakeLockCursor(self._acquired)

    def close(self):
        self.closed = True


class TestInitDbLockFailClosed(unittest.TestCase):
    """D-08: GET_LOCK fail-closed; _db_initialized erst nach Erfolg."""

    def setUp(self):
        self._saved_initialized = schema_module._db_initialized
        schema_module._db_initialized = False

    def tearDown(self):
        schema_module._db_initialized = self._saved_initialized

    def test_init_db_aborts_when_lock_not_acquired(self):
        with (
            mock.patch.object(
                schema_module, "_open_connection", return_value=_FakeLockConn(acquired=0)
            ),
            mock.patch.object(schema_module, "_init_schema") as init_schema_mock,
        ):
            with self.assertRaises(RuntimeError):
                init_db(force=True)
            init_schema_mock.assert_not_called()
            self.assertFalse(schema_module._db_initialized)

    def test_db_initialized_only_after_success(self):
        with (
            mock.patch.object(
                schema_module, "_open_connection", return_value=_FakeLockConn(acquired=1)
            ),
            mock.patch.object(
                schema_module, "_init_schema", side_effect=RuntimeError("DDL fehlgeschlagen")
            ),
        ):
            with self.assertRaises(RuntimeError):
                init_db(force=True)
            self.assertFalse(schema_module._db_initialized)


class TestEnvAdminProvisioning(unittest.TestCase):
    """S-10: Env-Admins nur erstmalig provisionieren; Break-Glass explizit."""

    ENV_TG_ID = 999001

    def setUp(self):
        self._saved_raw = config.telegram_allowed_users_raw
        config.telegram_allowed_users_raw = str(self.ENV_TG_ID)
        update_settings({"env_admin_break_glass": "0", "env_admin_provisioned": "0"})
        self._remove_env_user()

    def tearDown(self):
        config.telegram_allowed_users_raw = self._saved_raw
        update_settings({"env_admin_break_glass": "0", "env_admin_provisioned": "0"})
        self._remove_env_user()

    def _remove_env_user(self):
        with get_db() as conn:
            conn.execute("DELETE FROM telegram_users WHERE telegram_id = ?", (self.ENV_TG_ID,))

    def _get_env_user(self):
        with get_db() as conn:
            row = conn.execute(
                "SELECT role, is_allowed FROM telegram_users WHERE telegram_id = ?",
                (self.ENV_TG_ID,),
            ).fetchone()
            return dict(row) if row else None

    def test_provision_once_revoke_survives_and_break_glass_is_one_shot(self):
        # 1) Erstmaliges Provisionieren legt den Env-Admin an.
        init_db(force=True)
        user = self._get_env_user()
        self.assertIsNotNone(user)
        self.assertEqual(str(user["role"]), "admin")
        self.assertEqual(int(user["is_allowed"]), 1)

        # 2) Revoke (z.B. via UI/Bot) muss init_db() überleben (S-10).
        with get_db() as conn:
            conn.execute(
                "UPDATE telegram_users SET role = 'user', is_allowed = 0 WHERE telegram_id = ?",
                (self.ENV_TG_ID,),
            )
        init_db(force=True)
        user = self._get_env_user()
        self.assertEqual(str(user["role"]), "user", "Env-Admin wurde still reaktiviert!")
        self.assertEqual(int(user["is_allowed"]), 0)

        # 3) Expliziter Break-Glass: einmalige Reaktivierung, Schalter resetet sich.
        update_settings({"env_admin_break_glass": "1"})
        init_db(force=True)
        user = self._get_env_user()
        self.assertEqual(str(user["role"]), "admin")
        self.assertEqual(int(user["is_allowed"]), 1)
        with get_db() as conn:
            flag = conn.execute(
                "SELECT value FROM settings WHERE `key` = 'env_admin_break_glass'"
            ).fetchone()
        self.assertEqual(str(flag["value"]), "0", "Break-Glass-Schalter muss one-shot sein")

        # 4) Nach dem Break-Glass gilt wieder: kein stilles Reaktivieren.
        with get_db() as conn:
            conn.execute(
                "UPDATE telegram_users SET role = 'user', is_allowed = 0 WHERE telegram_id = ?",
                (self.ENV_TG_ID,),
            )
        init_db(force=True)
        user = self._get_env_user()
        self.assertEqual(str(user["role"]), "user")
        self.assertEqual(int(user["is_allowed"]), 0)

    def test_access_check_preserves_revoke_and_applies_personal_denies(self):
        init_db(force=True)
        with get_db() as conn:
            conn.execute(
                "UPDATE telegram_users SET role = 'user', is_allowed = -1 WHERE telegram_id = ?",
                (self.ENV_TG_ID,),
            )

        access = check_telegram_user_access(self.ENV_TG_ID, "env-admin")

        self.assertFalse(access["allowed"])
        self.assertFalse(access["is_admin"])
        user = self._get_env_user()
        self.assertEqual(str(user["role"]), ROLE_USER)
        self.assertEqual(int(user["is_allowed"]), -1)

        with get_db() as conn:
            conn.execute(
                "UPDATE telegram_users SET role = ?, is_allowed = 1 WHERE telegram_id = ?",
                (ROLE_MODERATOR, self.ENV_TG_ID),
            )
            row_id = int(
                conn.execute(
                    "SELECT id FROM telegram_users WHERE telegram_id = ?",
                    (self.ENV_TG_ID,),
                ).fetchone()["id"]
            )
        replace_telegram_user_permissions(row_id, denies=[PERM_ANALYTICS_VIEW])

        access = check_telegram_user_access(self.ENV_TG_ID, "env-admin")

        self.assertTrue(access["allowed"])
        self.assertEqual(access["role"], ROLE_MODERATOR)
        self.assertEqual(access["permission_denies"], [PERM_ANALYTICS_VIEW])
        self.assertNotIn(PERM_ANALYTICS_VIEW, access["permissions"])
        user = self._get_env_user()
        self.assertEqual(str(user["role"]), ROLE_MODERATOR)
        self.assertEqual(int(user["is_allowed"]), 1)

    def test_deleted_env_admin_is_not_recreated(self):
        init_db(force=True)
        self._remove_env_user()

        init_db(force=True)
        self.assertIsNone(self._get_env_user())

        with mock.patch("shared.db.users.get_telegram_access_mode", return_value="whitelist"):
            access = check_telegram_user_access(self.ENV_TG_ID, "env-admin")
        self.assertFalse(access["allowed"])
        self.assertFalse(access["is_admin"])
        self.assertNotEqual(access["role"], "admin")

        init_db(force=True)
        user = self._get_env_user()
        self.assertEqual(str(user["role"]), ROLE_USER)
        self.assertEqual(int(user["is_allowed"]), 0)


if __name__ == "__main__":
    unittest.main()
