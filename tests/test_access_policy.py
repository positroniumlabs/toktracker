"""
Unit-Tests für die frameworkunabhängige Access-Policy (Audit F-01).

Die Guards in ``shared/access_policy.py`` werden von Web
(``routers/access.py``) und Bot (``telegram_service.py``) gemeinsam genutzt:
kein Selbst-Rollen-/Statuswechsel, keine Verwaltung höherprivilegierter
Ziele, admin nur durch admin, keine Rolle über der eigenen und kritische
Rechte (inkl. ``bot.users.manage`` / ``bot.settings.manage``) nur durch
Administratoren delegierbar. Delegierte Rechte dürfen keine Eskalation
ermöglichen.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

from shared import permissions as permissions_module
from shared.access_policy import (
    CRITICAL_PERMISSIONS,
    AccessPolicyError,
    assert_can_change_account,
    assert_can_delegate_permissions,
    assert_can_grant_role,
    assert_can_manage_target,
    assert_no_self_role_or_status_change,
    assert_not_self,
    is_same_account,
)
from shared.permissions import (
    ALL_PERMISSIONS,
    PERM_API_KEYS_MANAGE,
    PERM_BOT_SETTINGS_MANAGE,
    PERM_BOT_USERS_MANAGE,
    PERM_PUBLIC_VIEW,
    PERM_SETTINGS_MANAGE,
    PERM_SYSTEM_MANAGE,
    PERM_USERS_MANAGE,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_USER,
    ROLE_VIEWER,
)


def _row(record_id: int, role: str, is_allowed: int = 1, telegram_id: int | None = None) -> dict:
    return {
        "id": record_id,
        "role": role,
        "is_allowed": is_allowed,
        "telegram_id": telegram_id,
    }


class TestCriticalPermissions(unittest.TestCase):
    def test_critical_permissions_cover_web_and_bot_manage_rights(self):
        for permission in (
            PERM_USERS_MANAGE,
            PERM_SETTINGS_MANAGE,
            PERM_SYSTEM_MANAGE,
            PERM_API_KEYS_MANAGE,
            PERM_BOT_USERS_MANAGE,
            PERM_BOT_SETTINGS_MANAGE,
        ):
            with self.subTest(permission=permission):
                self.assertIn(permission, CRITICAL_PERMISSIONS)

    def test_removed_admin_login_permission_is_gone(self):
        # Ersatzprüfung für die entfernte Web-Login-Capability: Der Konstante,
        # der Capability-String und alle Matrix-Einträge müssen verschwunden sein.
        self.assertFalse(hasattr(permissions_module, "PERM_BOT_ADMIN_LOGIN"))
        self.assertNotIn("bot.admin.login", ALL_PERMISSIONS)
        self.assertNotIn("bot.admin.login", CRITICAL_PERMISSIONS)
        self.assertNotIn("bot.admin.login", permissions_module.PERMISSION_LABELS)

    def test_removed_miniapp_and_login_commands_are_gone(self):
        for command in ("miniapp", "login"):
            with self.subTest(command=command):
                self.assertNotIn(command, permissions_module.BOT_COMMAND_PERMISSIONS)
                self.assertNotIn(command, permissions_module.BOT_COMMAND_LABELS)
        for alias in ("app", "miniapp", "login"):
            with self.subTest(alias=alias):
                self.assertNotIn(alias, permissions_module.BOT_COMMAND_ALIASES)


class TestIsSameAccount(unittest.TestCase):
    def test_same_record_id_matches(self):
        self.assertTrue(is_same_account(5, None, 5, None))

    def test_same_telegram_id_matches(self):
        self.assertTrue(is_same_account(None, 42, None, 42))
        self.assertTrue(is_same_account(5, 42, 6, 42))

    def test_none_never_matches(self):
        self.assertFalse(is_same_account(None, None, None, None))
        self.assertFalse(is_same_account(None, None, 5, 42))
        self.assertFalse(is_same_account(5, 42, None, None))

    def test_different_accounts_do_not_match(self):
        self.assertFalse(is_same_account(5, 42, 6, 43))


class TestSelfGuards(unittest.TestCase):
    def test_assert_not_self_raises_for_own_account(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_not_self(5, 42, 5, 42, "Eigenes Konto")
        self.assertEqual(ctx.exception.code, "self_change")
        self.assertEqual(str(ctx.exception), "Eigenes Konto")

    def test_assert_not_self_passes_for_other_account(self):
        assert_not_self(5, 42, 6, 43, "Eigenes Konto")

    def test_self_role_change_is_denied(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_no_self_role_or_status_change(
                5, 42, _row(5, ROLE_MODERATOR, telegram_id=42), ROLE_ADMIN, 1, "Self"
            )
        self.assertEqual(ctx.exception.code, "self_role_status_change")

    def test_self_status_change_is_denied(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_no_self_role_or_status_change(
                5, 42, _row(5, ROLE_USER, telegram_id=42), ROLE_USER, -1, "Self"
            )
        self.assertEqual(ctx.exception.code, "self_role_status_change")

    def test_self_noop_without_change_is_allowed(self):
        assert_no_self_role_or_status_change(
            5, 42, _row(5, ROLE_USER, telegram_id=42), ROLE_USER, 1, "Self"
        )

    def test_other_account_may_be_changed(self):
        assert_no_self_role_or_status_change(
            5, 42, _row(6, ROLE_USER, telegram_id=43), ROLE_ADMIN, -1, "Self"
        )


class TestRoleHierarchyGuards(unittest.TestCase):
    def test_admin_target_requires_admin_actor(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_manage_target(ROLE_MODERATOR, ROLE_ADMIN)
        self.assertEqual(ctx.exception.code, "admin_target_requires_admin")

    def test_higher_privileged_target_is_protected(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_manage_target(ROLE_USER, ROLE_MODERATOR)
        self.assertEqual(ctx.exception.code, "higher_role_target")

    def test_equal_and_lower_targets_are_manageable(self):
        assert_can_manage_target(ROLE_MODERATOR, ROLE_MODERATOR)
        assert_can_manage_target(ROLE_MODERATOR, ROLE_USER)
        assert_can_manage_target(ROLE_ADMIN, ROLE_ADMIN)
        assert_can_manage_target(ROLE_ADMIN, ROLE_MODERATOR)

    def test_admin_role_only_granted_by_admin(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_grant_role(ROLE_MODERATOR, ROLE_ADMIN)
        self.assertEqual(ctx.exception.code, "admin_role_requires_admin")

    def test_no_role_above_own_role(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_grant_role(ROLE_USER, ROLE_MODERATOR)
        self.assertEqual(ctx.exception.code, "higher_role_grant")
        with self.assertRaises(AccessPolicyError):
            assert_can_grant_role(ROLE_VIEWER, ROLE_USER)

    def test_equal_and_lower_roles_may_be_granted(self):
        assert_can_grant_role(ROLE_ADMIN, ROLE_ADMIN)
        assert_can_grant_role(ROLE_MODERATOR, ROLE_MODERATOR)
        assert_can_grant_role(ROLE_MODERATOR, ROLE_USER)


class TestDelegationGuards(unittest.TestCase):
    def test_only_own_permissions_may_be_delegated(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_delegate_permissions(ROLE_MODERATOR, {PERM_PUBLIC_VIEW}, {PERM_USERS_MANAGE})
        self.assertEqual(ctx.exception.code, "permission_not_owned")

    def test_critical_permissions_require_admin_even_when_owned(self):
        # Delegierter Moderator besitzt bot.users.manage persönlich, darf es
        # aber nicht weiterreichen (Eskalationsschutz).
        for permission in (PERM_USERS_MANAGE, PERM_BOT_USERS_MANAGE, PERM_BOT_SETTINGS_MANAGE):
            with self.subTest(permission=permission):
                with self.assertRaises(AccessPolicyError) as ctx:
                    assert_can_delegate_permissions(ROLE_MODERATOR, {permission}, {permission})
                self.assertEqual(ctx.exception.code, "critical_permission_requires_admin")

    def test_admin_may_delegate_critical_permissions(self):
        assert_can_delegate_permissions(
            ROLE_ADMIN,
            {PERM_BOT_USERS_MANAGE, PERM_PUBLIC_VIEW},
            {PERM_BOT_USERS_MANAGE},
        )

    def test_non_critical_owned_permission_may_be_delegated(self):
        assert_can_delegate_permissions(ROLE_MODERATOR, {PERM_PUBLIC_VIEW}, {PERM_PUBLIC_VIEW})

    def test_empty_request_is_noop(self):
        assert_can_delegate_permissions(ROLE_VIEWER, set(), set())


class TestAssertCanChangeAccount(unittest.TestCase):
    def test_self_grant_admin_is_denied(self):
        # F-01-Reproduktion: /allow <eigene_id> admin darf nie durchgehen.
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_change_account(
                actor_role=ROLE_MODERATOR,
                actor_record_id=5,
                actor_telegram_id=42,
                target_row=_row(5, ROLE_MODERATOR, telegram_id=42),
                target_telegram_id=42,
                requested_role=ROLE_ADMIN,
                requested_is_allowed=1,
            )
        self.assertEqual(ctx.exception.code, "self_role_status_change")

    def test_self_revoke_is_denied(self):
        with self.assertRaises(AccessPolicyError):
            assert_can_change_account(
                actor_role=ROLE_ADMIN,
                actor_record_id=5,
                actor_telegram_id=42,
                target_row=_row(5, ROLE_ADMIN, telegram_id=42),
                target_telegram_id=42,
                requested_role=ROLE_USER,
                requested_is_allowed=-1,
            )

    def test_self_noop_is_allowed(self):
        assert_can_change_account(
            actor_role=ROLE_ADMIN,
            actor_record_id=5,
            actor_telegram_id=42,
            target_row=_row(5, ROLE_ADMIN, telegram_id=42),
            target_telegram_id=42,
            requested_role=ROLE_ADMIN,
            requested_is_allowed=1,
        )

    def test_new_target_with_own_telegram_id_is_denied(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_change_account(
                actor_role=ROLE_ADMIN,
                actor_record_id=5,
                actor_telegram_id=42,
                target_row=None,
                target_telegram_id=42,
                requested_role=ROLE_USER,
                requested_is_allowed=1,
            )
        self.assertEqual(ctx.exception.code, "self_change")

    def test_new_other_target_is_allowed(self):
        assert_can_change_account(
            actor_role=ROLE_ADMIN,
            actor_record_id=5,
            actor_telegram_id=42,
            target_row=None,
            target_telegram_id=43,
            requested_role=ROLE_MODERATOR,
            requested_is_allowed=1,
        )

    def test_moderator_cannot_change_admin_account(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_change_account(
                actor_role=ROLE_MODERATOR,
                actor_record_id=5,
                actor_telegram_id=42,
                target_row=_row(6, ROLE_ADMIN, telegram_id=43),
                target_telegram_id=43,
                requested_role=ROLE_USER,
                requested_is_allowed=-1,
            )
        self.assertEqual(ctx.exception.code, "admin_target_requires_admin")

    def test_moderator_cannot_grant_admin_to_other_account(self):
        with self.assertRaises(AccessPolicyError) as ctx:
            assert_can_change_account(
                actor_role=ROLE_MODERATOR,
                actor_record_id=5,
                actor_telegram_id=42,
                target_row=None,
                target_telegram_id=43,
                requested_role=ROLE_ADMIN,
                requested_is_allowed=1,
            )
        self.assertEqual(ctx.exception.code, "admin_role_requires_admin")

    def test_admin_may_change_lower_privileged_account(self):
        assert_can_change_account(
            actor_role=ROLE_ADMIN,
            actor_record_id=5,
            actor_telegram_id=42,
            target_row=_row(6, ROLE_USER, telegram_id=43),
            target_telegram_id=43,
            requested_role=ROLE_MODERATOR,
            requested_is_allowed=1,
        )

    def test_admin_may_revoke_lower_privileged_account(self):
        assert_can_change_account(
            actor_role=ROLE_ADMIN,
            actor_record_id=5,
            actor_telegram_id=42,
            target_row=_row(6, ROLE_MODERATOR, telegram_id=43),
            target_telegram_id=43,
            requested_role=ROLE_USER,
            requested_is_allowed=-1,
        )


if __name__ == "__main__":
    unittest.main()
