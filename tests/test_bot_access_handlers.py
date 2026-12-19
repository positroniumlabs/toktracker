"""
Handler-Regressionen für die Bot-Zugriffsverwaltung (Audit F-01).

Die echten Handler ``_cmd_allow_user`` / ``_cmd_revoke_user`` laufen gegen die
isolierte Test-Datenbank inklusive echter Autorisierung über
``_authorize``/``check_telegram_user_access``. Geprüft werden:

- Selbst-Grant (``/allow <eigene_id> admin``) wird abgelehnt,
- Moderator mit delegiertem ``bot.users.manage`` kann weder ``admin`` vergeben
  noch höherprivilegierte Konten verwalten oder sperren,
- ``/revoke`` schützt vor Selbstsperrung und dem Sperren höherprivilegierter
  Konten,
- der erlaubte Admin-Fall (fördern, herabstufen, sperren fremder Konten)
  funktioniert weiter,
- delegierte Verwaltung niedrigerer Rollen bleibt möglich (keine Eskalation),
- Privat-/Gruppenautorisierung (Whitelist, Gruppen-Freigabe) funktioniert
  unverändert und ``/start account_<token>`` bleibt verdrahtet.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.constants import ChatType

from config import config
from shared.database import (
    get_telegram_user_by_identifier,
    replace_telegram_user_permissions,
    set_telegram_access_mode,
    upsert_telegram_user_permission,
)
from shared.permissions import (
    PERM_BOT_PUBLIC_VIEW,
    PERM_BOT_USERS_MANAGE,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_USER,
)
from telegram_service import TelegramBotService


def _make_update(
    *,
    user_id: int,
    username: str,
    chat_id: int | None = None,
    chat_type: str = ChatType.PRIVATE,
    chat_title: str | None = None,
    args=(),
    reply_to=None,
    text: str = "",
):
    """Baut ein Update-Fake, das die von den Handlern genutzten Felder abdeckt."""
    user = SimpleNamespace(
        id=user_id,
        username=username,
        first_name=f"User{user_id}",
        is_bot=False,
    )
    chat = SimpleNamespace(
        id=chat_id if chat_id is not None else user_id,
        title=chat_title,
        type=chat_type,
    )
    message = SimpleNamespace(
        reply_text=AsyncMock(),
        reply_to_message=reply_to,
        message_id=1,
        text=text,
    )
    update = SimpleNamespace(
        effective_user=user,
        effective_chat=chat,
        effective_message=message,
    )
    context = SimpleNamespace(args=list(args), bot=SimpleNamespace())
    return update, context, message


def _reply_text(message) -> str:
    message.reply_text.assert_awaited()
    return str(message.reply_text.call_args.args[0])


class BotAccessTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.service = TelegramBotService()
        set_telegram_access_mode("whitelist")

    def _create_user(self, telegram_id: int, role: str, is_allowed: int = 1, grants=()) -> dict:
        row = upsert_telegram_user_permission(
            str(telegram_id),
            is_allowed=is_allowed,
            role=role,
            first_name=f"BotAccess {telegram_id}",
            username_override=f"ba_{telegram_id}",
        )
        if grants:
            replace_telegram_user_permissions(
                int(row["id"]), grants=list(grants), created_by="test"
            )
        return row

    def _get(self, telegram_id: int):
        return get_telegram_user_by_identifier(str(telegram_id))


class TestBotAllowGuards(BotAccessTestCase):
    """F-01: /allow darf keine Selbst-Eskalation und keine Hierarchie-Verletzung erlauben."""

    async def test_self_grant_admin_is_denied(self):
        # Exakte F-01-Reproduktion: Moderator mit delegiertem bot.users.manage
        # ruft /allow <eigene_id> admin auf.
        actor = self._create_user(77100001, ROLE_MODERATOR, grants=[PERM_BOT_USERS_MANAGE])
        update, context, message = _make_update(
            user_id=77100001,
            username="ba_77100001",
            args=["77100001", "admin"],
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        row = self._get(77100001)
        self.assertEqual(row["role"], ROLE_MODERATOR)
        self.assertEqual(int(row["is_allowed"]), 1)
        self.assertEqual(int(row["id"]), int(actor["id"]))

    async def test_self_demote_is_denied(self):
        self._create_user(77100002, ROLE_ADMIN)
        update, context, message = _make_update(
            user_id=77100002,
            username="ba_77100002",
            args=["77100002", "user"],
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        self.assertEqual(self._get(77100002)["role"], ROLE_ADMIN)

    async def test_self_revoke_is_denied(self):
        self._create_user(77100003, ROLE_ADMIN)
        update, context, message = _make_update(
            user_id=77100003,
            username="ba_77100003",
            args=["77100003"],
        )

        await self.service._cmd_revoke_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        self.assertEqual(int(self._get(77100003)["is_allowed"]), 1)

    async def test_reply_to_own_message_cannot_change_own_role(self):
        self._create_user(77100004, ROLE_ADMIN)
        reply_to = SimpleNamespace(
            from_user=SimpleNamespace(
                id=77100004, username="ba_77100004", first_name="User77100004", is_bot=False
            )
        )
        update, context, message = _make_update(
            user_id=77100004,
            username="ba_77100004",
            args=["user"],
            reply_to=reply_to,
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        self.assertEqual(self._get(77100004)["role"], ROLE_ADMIN)

    async def test_moderator_cannot_grant_admin(self):
        self._create_user(77100005, ROLE_MODERATOR, grants=[PERM_BOT_USERS_MANAGE])
        update, context, message = _make_update(
            user_id=77100005,
            username="ba_77100005",
            args=["77100006", "admin"],
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        self.assertIsNone(self._get(77100006))

    async def test_moderator_cannot_manage_admin_target(self):
        self._create_user(77100007, ROLE_ADMIN)
        self._create_user(77100008, ROLE_MODERATOR, grants=[PERM_BOT_USERS_MANAGE])
        update, context, message = _make_update(
            user_id=77100008,
            username="ba_77100008",
            args=["77100007", "user"],
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        target = self._get(77100007)
        self.assertEqual(target["role"], ROLE_ADMIN)
        self.assertEqual(int(target["is_allowed"]), 1)

    async def test_moderator_cannot_revoke_admin(self):
        self._create_user(77100009, ROLE_ADMIN)
        self._create_user(77100010, ROLE_MODERATOR, grants=[PERM_BOT_USERS_MANAGE])
        update, context, message = _make_update(
            user_id=77100010,
            username="ba_77100010",
            args=["77100009"],
        )

        await self.service._cmd_revoke_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        target = self._get(77100009)
        self.assertEqual(target["role"], ROLE_ADMIN)
        self.assertEqual(int(target["is_allowed"]), 1)

    async def test_delegated_user_cannot_revoke_higher_privileged_account(self):
        self._create_user(77100011, ROLE_MODERATOR)
        self._create_user(77100012, ROLE_USER, grants=[PERM_BOT_USERS_MANAGE])
        update, context, message = _make_update(
            user_id=77100012,
            username="ba_77100012",
            args=["77100011"],
        )

        await self.service._cmd_revoke_user(update, context)

        self.assertIn("Aktion nicht erlaubt", _reply_text(message))
        target = self._get(77100011)
        self.assertEqual(target["role"], ROLE_MODERATOR)
        self.assertEqual(int(target["is_allowed"]), 1)

    async def test_delegated_moderator_can_manage_lower_roles(self):
        # Delegation bleibt für nicht-eskalierende Fälle funktionsfähig.
        self._create_user(77100013, ROLE_MODERATOR, grants=[PERM_BOT_USERS_MANAGE])
        update, context, message = _make_update(
            user_id=77100013,
            username="ba_77100013",
            args=["77100014", "user"],
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Nutzer freigeschaltet", _reply_text(message))
        target = self._get(77100014)
        self.assertIsNotNone(target)
        self.assertEqual(target["role"], ROLE_USER)
        self.assertEqual(int(target["is_allowed"]), 1)

    async def test_admin_can_grant_promote_and_revoke_other_accounts(self):
        # Erlaubter Admin-Fall: fremde Konten verwalten bleibt möglich.
        self._create_user(77100015, ROLE_ADMIN)
        update, context, message = _make_update(
            user_id=77100015,
            username="ba_77100015",
            args=["77100016", "moderator"],
        )
        await self.service._cmd_allow_user(update, context)
        self.assertIn("Nutzer freigeschaltet", _reply_text(message))
        self.assertEqual(self._get(77100016)["role"], ROLE_MODERATOR)

        update, context, message = _make_update(
            user_id=77100015,
            username="ba_77100015",
            args=["77100016", "admin"],
        )
        await self.service._cmd_allow_user(update, context)
        self.assertIn("Nutzer freigeschaltet", _reply_text(message))
        self.assertEqual(self._get(77100016)["role"], ROLE_ADMIN)

        update, context, message = _make_update(
            user_id=77100015,
            username="ba_77100015",
            args=["77100016"],
        )
        await self.service._cmd_revoke_user(update, context)
        self.assertIn("Zugriff entzogen", _reply_text(message))
        self.assertEqual(int(self._get(77100016)["is_allowed"]), -1)

    async def test_admin_can_manage_other_admin(self):
        self._create_user(77100017, ROLE_ADMIN)
        self._create_user(77100018, ROLE_ADMIN)
        update, context, message = _make_update(
            user_id=77100017,
            username="ba_77100017",
            args=["77100018", "moderator"],
        )

        await self.service._cmd_allow_user(update, context)

        self.assertIn("Nutzer freigeschaltet", _reply_text(message))
        self.assertEqual(self._get(77100018)["role"], ROLE_MODERATOR)

    async def test_without_users_manage_permission_everything_is_denied(self):
        self._create_user(77100019, ROLE_USER)
        update, context, message = _make_update(
            user_id=77100019,
            username="ba_77100019",
            args=["77100020", "admin"],
        )

        await self.service._cmd_allow_user(update, context)

        # Schon _authorize lehnt ab (Keine Berechtigung), kein DB-Eingriff.
        self.assertIn("Keine Berechtigung", _reply_text(message))
        self.assertIsNone(self._get(77100020))


class TestBotPrivateAndGroupAuthorization(BotAccessTestCase):
    """Privat-/Gruppenautorisierung muss nach den Entfernungen unverändert laufen."""

    async def test_private_chat_allowed_user_passes(self):
        self._create_user(77100021, ROLE_USER)
        update, context, _ = _make_update(user_id=77100021, username="ba_77100021")

        access = await self.service._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW)

        self.assertIsNotNone(access)
        self.assertTrue(access["allowed"])
        self.assertEqual(access["role"], ROLE_USER)

    async def test_private_chat_unknown_user_is_denied_with_hint(self):
        update, context, message = _make_update(user_id=77100022, username="ba_77100022")

        access = await self.service._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW)

        self.assertIsNone(access)
        self.assertIn("WHITELIST", _reply_text(message).upper())

    async def test_private_chat_blocked_user_is_denied(self):
        self._create_user(77100023, ROLE_USER, is_allowed=-1)
        update, context, message = _make_update(user_id=77100023, username="ba_77100023")

        access = await self.service._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW)

        self.assertIsNone(access)
        self.assertIn("WHITELIST", _reply_text(message).upper())

    async def test_whitelisted_group_grants_access_to_members(self):
        group_id = -77100030
        self._create_user(group_id, ROLE_USER)  # Gruppen-Chat selbst freigeschaltet
        update, context, _ = _make_update(
            user_id=77100024,
            username="ba_77100024",
            chat_id=group_id,
            chat_type=ChatType.GROUP,
            chat_title="Testgruppe",
        )

        access = await self.service._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW)

        self.assertIsNotNone(access)
        self.assertTrue(access["allowed"])
        self.assertEqual(access["role"], ROLE_USER)

    async def test_unknown_group_does_not_grant_access(self):
        update, context, message = _make_update(
            user_id=77100025,
            username="ba_77100025",
            chat_id=-77100031,
            chat_type=ChatType.SUPERGROUP,
            chat_title="Fremde Gruppe",
        )

        access = await self.service._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW)

        self.assertIsNone(access)
        self.assertIn("WHITELIST", _reply_text(message).upper())

    async def test_group_whitelist_does_not_leak_into_private_chat(self):
        group_id = -77100032
        self._create_user(group_id, ROLE_USER)
        # Derselbe Nutzer ist in der Gruppe erlaubt, im Privatchat nicht.
        group_update, _, _ = _make_update(
            user_id=77100026,
            username="ba_77100026",
            chat_id=group_id,
            chat_type=ChatType.GROUP,
            chat_title="Testgruppe",
        )
        access = await self.service._authorize(group_update, require_permission=PERM_BOT_PUBLIC_VIEW)
        self.assertIsNotNone(access)

        private_update, _, message = _make_update(user_id=77100026, username="ba_77100026")
        access = await self.service._authorize(private_update, require_permission=PERM_BOT_PUBLIC_VIEW)
        self.assertIsNone(access)
        self.assertIn("WHITELIST", _reply_text(message).upper())


class TestBotRemovedFeaturesStayRemoved(BotAccessTestCase):
    """Ersatzprüfungen für die entfernten Mini-App-/Web-Login-Funktionen."""

    async def test_start_account_token_still_dispatches_to_account_request(self):
        # Konto-Einladungen über /start account_<token> bleiben erhalten.
        self.service._cmd_account_request_start = AsyncMock()
        update, context, _ = _make_update(
            user_id=77100027,
            username="ba_77100027",
            args=["account_geheim123"],
            text="/start account_geheim123",
        )

        await self.service._cmd_help(update, context)

        self.service._cmd_account_request_start.assert_awaited_once()
        token = self.service._cmd_account_request_start.call_args.args[2]
        self.assertEqual(token, "geheim123")

    async def test_help_text_contains_no_miniapp_or_login_entries(self):
        self._create_user(77100028, ROLE_ADMIN)
        self.service._send_with_optional_banner = AsyncMock()
        update, context, _ = _make_update(user_id=77100028, username="ba_77100028")

        await self.service._cmd_help(update, context)

        self.service._send_with_optional_banner.assert_awaited_once()
        html_text = str(self.service._send_with_optional_banner.call_args.kwargs["html_text"])
        self.assertNotIn("/app", html_text)
        self.assertNotIn("/miniapp", html_text)
        self.assertNotIn("MINI-APP", html_text)
        self.assertNotIn("/login", html_text)
        # Normale Kommandos bleiben in der Hilfe.
        self.assertIn("/allow", html_text)
        self.assertIn("/revoke", html_text)
        self.assertIn("/overview", html_text)

    async def test_help_keyboard_uses_plain_url_button_without_web_app(self):
        self._create_user(77100029, ROLE_ADMIN)
        self.service._send_with_optional_banner = AsyncMock()
        update, context, _ = _make_update(user_id=77100029, username="ba_77100029")

        with patch.object(config, "telegram_webapp_url", "https://example.test/public"):
            await self.service._cmd_help(update, context)

        reply_markup = self.service._send_with_optional_banner.call_args.kwargs["reply_markup"]
        self.assertIsNotNone(reply_markup)
        buttons = [button for row in reply_markup.inline_keyboard for button in row]
        self.assertTrue(buttons)
        for button in buttons:
            self.assertIsNotNone(button.url)
            self.assertIsNone(getattr(button, "web_app", None))


class TestAdminChatRoleNormalization(unittest.TestCase):
    def test_administrator_alias_is_resolved_but_disallowed_is_not(self):
        service = TelegramBotService()
        users = [
            {
                "is_allowed": 1,
                "role": "administrator",
                "telegram_id": 77100030,
                "username": "legacy_admin",
            },
            {
                "is_allowed": 0,
                "role": "administrator",
                "telegram_id": 77100031,
                "username": "waiting_admin",
            },
        ]
        with (
            patch("telegram_service.list_telegram_users", return_value=users),
            patch.object(config, "telegram_allowed_users_raw", ""),
            patch.object(config, "telegram_chat_id", ""),
        ):
            self.assertEqual(service._resolve_admin_chat_ids(), [77100030])

    def test_env_id_does_not_bypass_revoke_for_operational_alerts(self):
        service = TelegramBotService()
        users = [
            {
                "is_allowed": 1,
                "role": "admin",
                "telegram_id": 77100030,
                "username": "active_admin",
            },
            {
                "is_allowed": -1,
                "role": "user",
                "telegram_id": 77100032,
                "username": "revoked_env_admin",
            },
        ]
        with (
            patch("telegram_service.list_telegram_users", return_value=users),
            patch.object(config, "telegram_allowed_users_raw", "77100032"),
        ):
            self.assertEqual(service._resolve_admin_chat_ids(), [77100030])


if __name__ == "__main__":
    unittest.main()
