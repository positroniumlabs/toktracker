#!/usr/bin/env python3
"""Verwaltet lokale Web-Konten ohne Klartext-Passwörter in der DB.

Beispiele:
    python3 bootstrap_web_user.py --username admin
    python3 bootstrap_web_user.py --username admin --migrate-admin-password
    python3 bootstrap_web_user.py --username moderator --role moderator --reset-password
    python3 bootstrap_web_user.py --list
    python3 bootstrap_web_user.py --username moderator --block
    python3 bootstrap_web_user.py --username moderator --unblock
    python3 bootstrap_web_user.py --username moderator --role viewer --update-role
    python3 bootstrap_web_user.py --username moderator --delete

Passwörter werden interaktiv abgefragt und nicht als Kommandozeilenargument
entgegengenommen. ``--migrate-admin-password`` liest einmalig das vorhandene
``ADMIN_PASSWORD`` aus der Konfiguration und speichert nur einen Argon2id-Hash.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from typing import Optional

from shared.config import config
from shared.db import (
    create_web_user,
    delete_web_user,
    get_web_user_by_username,
    init_db,
    list_web_users,
    update_web_user,
    validate_web_password,
)
from shared.permissions import ROLE_ADMIN, ROLES


def _prompt_password() -> Optional[str]:
    password = getpass.getpass("Neues Passwort (mindestens 12 Zeichen): ")
    confirmation = getpass.getpass("Passwort wiederholen: ")
    if password != confirmation:
        print("Passwörter stimmen nicht überein.", file=sys.stderr)
        return None
    return password


def _print_user(user: dict) -> None:
    print(
        f"ID {user['id']}\t{user['username']}\tRolle {user['role']}\t"
        f"is_allowed={user['is_allowed']}\tZuletzt {user.get('last_login_at') or '-'}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Lokale Web-Konten verwalten")
    parser.add_argument(
        "--username",
        default=os.getenv("WEB_ADMIN_USERNAME", "").strip(),
        help="Benutzername (alternativ WEB_ADMIN_USERNAME)",
    )
    parser.add_argument("--role", choices=ROLES, default=None)
    parser.add_argument("--display-name", default=None)
    parser.add_argument(
        "--migrate-admin-password",
        action="store_true",
        help="Vorhandenes ADMIN_PASSWORD einmalig als Passwort übernehmen",
    )
    parser.add_argument(
        "--reset-password",
        action="store_true",
        help="Passwort eines vorhandenen Kontos zurücksetzen",
    )
    parser.add_argument("--list", action="store_true", help="Alle lokalen Konten auflisten")
    parser.add_argument("--block", action="store_true", help="Konto sperren (is_allowed=-1)")
    parser.add_argument("--unblock", action="store_true", help="Konto freischalten (is_allowed=1)")
    parser.add_argument("--disable", action="store_true", help="Freigabe entziehen (is_allowed=0)")
    parser.add_argument("--update-role", action="store_true", help="Rolle eines vorhandenen Kontos ändern")
    parser.add_argument("--delete", action="store_true", help="Konto löschen")
    args = parser.parse_args()

    management_actions = (
        args.block,
        args.unblock,
        args.disable,
        args.update_role,
        args.delete,
    )
    if sum(bool(action) for action in management_actions) > 1:
        parser.error("Bitte höchstens eine Verwaltungsaktion auswählen.")
    if args.list and (any(management_actions) or args.reset_password or args.migrate_admin_password):
        parser.error("--list kann nicht mit anderen Aktionen kombiniert werden.")
    if args.update_role and not args.role:
        parser.error("--update-role benötigt --role.")

    try:
        init_db()
        if args.list:
            users = list_web_users()
            if not users:
                print("Keine lokalen Web-Konten vorhanden.")
            for user in users:
                _print_user(user)
            return 0

        username = args.username.strip()
        if not username:
            parser.error("--username oder WEB_ADMIN_USERNAME ist erforderlich.")
        existing = get_web_user_by_username(username)

        if args.delete:
            if not existing:
                print("Lokales Web-Konto nicht gefunden.", file=sys.stderr)
                return 1
            delete_web_user(int(existing["id"]))
            print(f"Web-Konto '{username}' gelöscht.")
            return 0

        if any((args.block, args.unblock, args.disable, args.update_role)):
            if not existing:
                print("Lokales Web-Konto nicht gefunden.", file=sys.stderr)
                return 1
            new_allowed = (
                -1 if args.block
                else 1 if args.unblock
                else 0 if args.disable
                else None
            )
            user = update_web_user(
                int(existing["id"]),
                role=args.role,
                is_allowed=new_allowed,
                display_name=args.display_name,
            )
            _print_user(user)
            return 0

        if existing and not args.reset_password:
            print(
                "Konto existiert bereits. Bitte --reset-password, --update-role, "
                "--block, --unblock oder --delete verwenden.",
                file=sys.stderr,
            )
            return 1

        if args.migrate_admin_password:
            if not config.admin_password:
                parser.error("ADMIN_PASSWORD ist nicht konfiguriert.")
            try:
                validate_web_password(config.admin_password)
                password = config.admin_password
            except ValueError:
                print(
                    "Das bisherige ADMIN_PASSWORD erfüllt nicht die neue "
                    "Passwortlänge. Bitte vergebe jetzt ein neues Passwort.",
                    file=sys.stderr,
                )
                password = _prompt_password()
        else:
            password = _prompt_password()

        if password is None:
            return 1

        if existing:
            user = update_web_user(
                int(existing["id"]),
                password=password,
                role=args.role,
                display_name=args.display_name,
            )
            action = "aktualisiert"
        else:
            user = create_web_user(
                username=username,
                password=password,
                role=args.role or ROLE_ADMIN,
                is_allowed=1,
                display_name=args.display_name or "",
            )
            action = "angelegt"
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"Web-Konto '{user['username']}' {action} (Rolle: {user['role']}, ID: {user['id']}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
