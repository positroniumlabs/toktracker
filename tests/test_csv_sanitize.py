"""Tests für den zentralen CSV-Sanitizer gegen Formel-Injection (Audit F-07).

Deckt drei Ebenen ab:
1. Unit-Tests für ``shared/csv_sanitize.csv_safe`` (Formelpräfixe ``=``, ``+``,
   ``-``, ``@``, Tab/CR/LF, mehrzeilige Werte, None/Zahlen-Durchreichung).
2. End-to-End-Tests der Export-Endpunkte (Gifts/Battles) mit bösartigen
   Zellwerten aus der Datenbank.
3. Ein Struktur-Guard, dass ``routers/exports.py`` den Helper tatsächlich auf
   allen Datenzellen anwendet.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import csv
import io
import os
import unittest
import uuid
from datetime import datetime

import httpx

from app import app
from shared.auth_store import admin_auth_manager
from shared.csv_sanitize import FORMULA_PREFIXES, csv_safe
from shared.db import get_db, init_db, upsert_streamer
from shared.db.battles import record_battle_finish, record_battle_start

ROOT = os.environ.get("TOKTRACKER_PROJECT_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)


def _unique(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _assert_no_dangerous_cell(test: unittest.TestCase, row: list[str], columns: list[str], header: list[str]) -> None:
    """Keine Zelle in den Textspalten darf unentschärft mit einem Formelprefix starten."""
    for column in columns:
        cell = row[header.index(column)]
        if not cell or cell.startswith("'"):
            continue
        test.assertFalse(
            cell.lstrip().startswith(FORMULA_PREFIXES),
            f"Unentschärfte Formel-Zelle in Spalte {column}: {cell!r}",
        )


class TestCsvSafeUnit(unittest.TestCase):
    def test_formula_prefixes_are_prefixed(self):
        for prefix in ("=", "+", "-", "@"):
            with self.subTest(prefix=prefix):
                self.assertEqual(csv_safe(f"{prefix}1+2"), f"'{prefix}1+2")

    def test_tab_cr_and_lf_prefixes_are_prefixed(self):
        self.assertEqual(csv_safe("\t=1+2"), "'\t=1+2")
        self.assertEqual(csv_safe("\r=1+2"), "'\r=1+2")
        self.assertEqual(csv_safe("\n=1+2"), "'\n=1+2")

    def test_leading_whitespace_before_formula_is_prefixed(self):
        for value in ("  =1+2", " \t+cmd", "\n -2+3", "\u00a0@dde"):
            with self.subTest(value=value):
                self.assertEqual(csv_safe(value), "'" + value)
        self.assertEqual(csv_safe("  normale Zeile"), "  normale Zeile")
        self.assertEqual(csv_safe("  1+2"), "  1+2")

    def test_multiline_values_keep_their_content(self):
        value = "erste Zeile\nzweite Zeile"
        self.assertEqual(csv_safe(value), value)
        # Mehrzeilig mit Formel-Start: präfixiert, Inhalt bleibt erhalten.
        self.assertEqual(csv_safe("=1+2\nzeile2"), "'=1+2\nzeile2")

    def test_none_becomes_empty_and_numbers_pass_through(self):
        self.assertEqual(csv_safe(None), "")
        self.assertEqual(csv_safe(42), 42)
        self.assertEqual(csv_safe(-7), -7)
        self.assertEqual(csv_safe(3.5), 3.5)
        self.assertIs(csv_safe(True), True)

    def test_normal_strings_are_unchanged(self):
        self.assertEqual(csv_safe(""), "")
        self.assertEqual(csv_safe("normale Zeile"), "normale Zeile")
        self.assertEqual(csv_safe("1+2"), "1+2")  # Formelzeichen nicht am Anfang
        self.assertEqual(csv_safe("'schon text"), "'schon text")

    def test_roundtrip_through_csv_writer(self):
        output = io.StringIO()
        writer = csv.writer(output, delimiter=";")
        writer.writerow([csv_safe("=1+2"), csv_safe("mehr\nzeilig"), csv_safe(None), csv_safe(5)])
        output.seek(0)
        rows = list(csv.reader(output, delimiter=";"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "'=1+2")
        self.assertEqual(rows[0][1], "mehr\nzeilig")
        self.assertEqual(rows[0][2], "")
        self.assertEqual(rows[0][3], "5")


class TestExportCsvSanitizing(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.cookies = {admin_auth_manager.COOKIE_NAME: admin_auth_manager.create_session_token()}

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_gifts_export_sanitizes_formula_cells(self):
        streamer = upsert_streamer(username=_unique("csv"), display_name="CSV Streamer")
        # Direkter Insert statt record_gift_event: Der Test prüft den Export,
        # nicht den Gift-Schreibpfad, und bleibt so unabhängig von laufenden
        # Refactorings in shared/db/gifts.py.
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO gift_events (
                    streamer_id, sender_username, sender_nickname, gift_name,
                    diamond_count, repeat_count, total_coins,
                    usd_net, eur_net, usd_gross, eur_gross, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(streamer["id"]),
                    _unique("sender"),
                    "=1+2",
                    "+cmd",
                    5,
                    1,
                    5,
                    0.025,
                    0.023,
                    0.053,
                    0.049,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )

        res = await self.client.get("/api/export/gifts.csv", cookies=self.cookies)
        self.assertEqual(res.status_code, 200, res.text)
        rows = list(csv.reader(io.StringIO(res.text), delimiter=";"))
        header, data = rows[0], rows[1:]
        self.assertGreaterEqual(len(data), 1)

        nickname_idx = header.index("sender_nickname")
        gift_idx = header.index("gift_name")
        target = [row for row in data if row[nickname_idx] == "'=1+2"]
        self.assertEqual(len(target), 1, "sanitisierter Nickname nicht gefunden")
        self.assertEqual(target[0][gift_idx], "'+cmd")

        for row in data:
            _assert_no_dangerous_cell(
                self,
                row,
                ["streamer_username", "sender_username", "sender_nickname", "gift_name", "source"],
                header,
            )

    async def test_battles_export_sanitizes_formula_cells(self):
        streamer = upsert_streamer(username=_unique("csvbattle"), display_name="CSV Battle")
        battle_key = _unique("battle")
        battle_db_id = record_battle_start(
            streamer_id=streamer["id"],
            battle_id=battle_key,
            opponent_username="=1+2",
            opponent_display_name="@dde",
        )
        record_battle_finish(
            battle_db_id,
            streamer_score=10,
            opponent_score=5,
            result="WIN",
            streamer_mvp_name="-2+3",
            opponent_mvp_name="normaler Name",
        )

        res = await self.client.get("/api/export/battles.csv", cookies=self.cookies)
        self.assertEqual(res.status_code, 200, res.text)
        rows = list(csv.reader(io.StringIO(res.text), delimiter=";"))
        header, data = rows[0], rows[1:]

        battle_idx = header.index("battle_id")
        target = [row for row in data if row[battle_idx] == battle_key]
        self.assertEqual(len(target), 1, "Battle-Zeile nicht gefunden")
        row = target[0]
        self.assertEqual(row[header.index("opponent_username")], "'=1+2")
        self.assertEqual(row[header.index("opponent_display_name")], "'@dde")
        self.assertEqual(row[header.index("streamer_mvp_name")], "'-2+3")
        self.assertEqual(row[header.index("opponent_mvp_name")], "normaler Name")

        for row in data:
            _assert_no_dangerous_cell(
                self,
                row,
                [
                    "streamer_username",
                    "teammate_username",
                    "opponent_username",
                    "opponent_display_name",
                    "opponent2_username",
                    "opponent3_username",
                    "streamer_mvp_name",
                    "opponent_mvp_name",
                ],
                header,
            )


class TestExportSourceUsesSanitizer(unittest.TestCase):
    """Struktur-Guard: routers/exports.py wendet csv_safe auf allen Datenzellen an."""

    def test_exports_apply_csv_safe_to_every_data_row(self):
        with open(os.path.join(ROOT, "routers", "exports.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("from shared.csv_sanitize import csv_safe", source)
        # Genau die zwei Daten-Schleifen (Gifts/Battles) sanitizen; die beiden
        # Header-Zeilen sind statische Literale.
        self.assertEqual(source.count("writer.writerow([csv_safe(cell) for cell in row])"), 2)
        self.assertEqual(source.count("writer.writerow("), 4)


if __name__ == "__main__":
    unittest.main()
