"""
Regressionstests für die Stop-Reihenfolge des IngestCoordinator
(services/ingest/coordinator.py).

stop() muss monitor_manager.stop_all() abwarten und das pro Worker gemeldete
Thread-Ende prüfen, BEVOR irgendein Lease freigegeben wird. Sonst kann eine
andere Ingest-Instanz denselben Stream starten, während der alte Worker noch
Gifts committed (Doppel-Events). Bei Exception oder `stopped=False` bleiben
DB-Owner und Lease erhalten.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import asyncio
import threading
import unittest
from typing import List, Optional
from unittest.mock import patch

from services.ingest.coordinator import IngestCoordinator
from shared.contracts import PREFIX_HEARTBEAT_INGEST, PREFIX_LEASE
from tiktok_service import StreamerMonitorManager


class FakeBus:
    """Minimaler Bus-Fake, der release_lease/delete_kv-Aufrufe aufzeichnet.

    Mit `order` kann eine geteilte Liste übergeben werden, in die auch der
    Worker-Stop-Fake seine Marker schreibt – so lässt sich die echte
    Aufrufreihenfolge über Thread-/Task-Grenzen hinweg prüfen.
    """

    def __init__(self, order: Optional[List[str]] = None) -> None:
        self.calls: List[str] = []
        self.released_leases: List[str] = []
        self.deleted_keys: List[str] = []
        self._order = order

    def _record(self, entry: str) -> None:
        self.calls.append(entry)
        if self._order is not None:
            self._order.append(entry)

    async def release_lease(self, key: str, instance_id: str) -> None:
        self._record(f"release_lease:{key}")
        self.released_leases.append(key)

    async def delete_kv(self, key: str) -> None:
        self._record(f"delete_kv:{key}")
        self.deleted_keys.append(key)


class TestIngestCoordinatorStopOrder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.coordinator = IngestCoordinator()
        self.bus = FakeBus()
        self.coordinator.bus = self.bus  # type: ignore[assignment]

    def _add_leases(self, *usernames: str) -> None:
        for uname in usernames:
            self.coordinator._my_leases.add(uname)

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_waits_for_worker_stop_before_releasing_leases(self, mock_mm):
        """stop() darf kein Lease freigeben, solange stop_all() noch läuft."""
        stop_started = threading.Event()
        allow_stop_return = threading.Event()
        order: List[str] = []
        self.bus = FakeBus(order=order)
        self.coordinator.bus = self.bus  # type: ignore[assignment]

        def fake_stop_all():
            order.append("stop_all:start")
            stop_started.set()
            # Blockiert, bis der Test den Worker-Stop explizit freigibt.
            allow_stop_return.wait(timeout=10)
            order.append("stop_all:done")
            return {}

        mock_mm.stop_all.side_effect = fake_stop_all

        self._add_leases("streamer_a", "streamer_b")

        stop_task = asyncio.create_task(self.coordinator.stop())

        # Warten, bis stop_all() im Worker-Thread tatsaechlich laeuft.
        for _ in range(100):
            if stop_started.is_set():
                break
            await asyncio.sleep(0.01)
        self.assertTrue(stop_started.is_set(), "stop_all() wurde nicht aufgerufen")

        # Kritische Assertion: während stop_all() blockiert, darf NOCH kein
        # Lease freigegeben worden sein (Regression: alter Code gab die Leases
        # sofort frei und wartete erst danach auf den Worker-Stop).
        await asyncio.sleep(0.05)
        self.assertEqual(
            self.bus.released_leases,
            [],
            "Lease wurde freigegeben, bevor stop_all() beendet war",
        )

        # Worker-Stop freigeben -> stop() darf jetzt fortfahren.
        allow_stop_return.set()
        await asyncio.wait_for(stop_task, timeout=10)

        # Reihenfolge: erst Worker-Stop komplett, dann Lease-Releases,
        # danach Heartbeat-Delete.
        self.assertEqual(order[:2], ["stop_all:start", "stop_all:done"])
        release_entries = [e for e in order if e.startswith("release_lease:")]
        self.assertEqual(
            sorted(release_entries),
            sorted(
                [
                    f"release_lease:{PREFIX_LEASE}streamer_a",
                    f"release_lease:{PREFIX_LEASE}streamer_b",
                ]
            ),
        )
        self.assertEqual(
            order[-1],
            f"delete_kv:{PREFIX_HEARTBEAT_INGEST}{self.coordinator.instance_id}",
        )
        self.assertEqual(
            order[2:-1],
            release_entries,
            "Unerwartete Aufrufe zwischen Worker-Stop und Heartbeat-Delete",
        )

        self.assertEqual(self.coordinator._my_leases, set())
        self.assertFalse(self.coordinator._running)

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_keeps_leases_when_worker_stop_fails(self, mock_mm):
        """Ein Stop-Fehler darf keine Lease vorzeitig freigeben."""
        mock_mm.stop_all.side_effect = RuntimeError("worker stop failed")

        self._add_leases("streamer_a", "streamer_b")

        await self.coordinator.stop()

        self.assertEqual(self.bus.released_leases, [])
        self.assertEqual(self.coordinator._my_leases, {"streamer_a", "streamer_b"})
        self.assertFalse(self.coordinator._running)
        self.assertEqual(
            self.bus.deleted_keys,
            [f"{PREFIX_HEARTBEAT_INGEST}{self.coordinator.instance_id}"],
        )

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_releases_only_confirmed_worker_threads(self, mock_mm):
        """Ein nach 15s noch laufender Thread hält seine Lease zurück."""
        mock_mm.stop_all.return_value = {"streamer_a": False, "streamer_b": True}
        self._add_leases("streamer_a", "streamer_b")

        await self.coordinator.stop()

        self.assertEqual(self.bus.released_leases, [f"{PREFIX_LEASE}streamer_b"])
        self.assertEqual(self.coordinator._my_leases, {"streamer_a"})

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_without_leases_only_stops_workers_and_deletes_heartbeat(
        self, mock_mm
    ):
        mock_mm.stop_all.return_value = {}

        await self.coordinator.stop()

        mock_mm.stop_all.assert_called_once_with()
        self.assertEqual(self.bus.released_leases, [])
        self.assertEqual(
            self.bus.deleted_keys,
            [f"{PREFIX_HEARTBEAT_INGEST}{self.coordinator.instance_id}"],
        )
        self.assertFalse(self.coordinator._running)

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_release_lease_error_does_not_abort_remaining_releases(
        self, mock_mm
    ):
        """Ein fehlschlagender release_lease darf die anderen nicht verhindern."""
        mock_mm.stop_all.return_value = {}

        original_release = self.bus.release_lease

        async def flaky_release(key: str, instance_id: str) -> None:
            if key.endswith("streamer_a"):
                raise RuntimeError("redis gone")
            await original_release(key, instance_id)

        self.bus.release_lease = flaky_release  # type: ignore[assignment]
        self._add_leases("streamer_a", "streamer_b")

        await self.coordinator.stop()

        self.assertEqual(self.bus.released_leases, [f"{PREFIX_LEASE}streamer_b"])
        self.assertEqual(self.coordinator._my_leases, set())
        self.assertEqual(
            self.bus.deleted_keys,
            [f"{PREFIX_HEARTBEAT_INGEST}{self.coordinator.instance_id}"],
        )

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_command_stop_all_keeps_unconfirmed_leases(self, mock_mm):
        """Das Broadcast-Kommando gibt nur bestätigt gestoppte Worker frei."""
        mock_mm.stop_all.return_value = {"streamer_a": False, "streamer_b": True}
        self._add_leases("streamer_a", "streamer_b")

        await self.coordinator._on_command_signal({"action": "stop_all"})

        self.assertEqual(self.bus.released_leases, [f"{PREFIX_LEASE}streamer_b"])
        self.assertEqual(self.coordinator._my_leases, {"streamer_a"})

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_command_stop_all_error_releases_nothing(self, mock_mm):
        """Auch der Kommando-Pfad darf bei einem Stop-Fehler nicht freigeben."""
        mock_mm.stop_all.side_effect = RuntimeError("worker stop failed")
        self._add_leases("streamer_a", "streamer_b")

        await self.coordinator._on_command_signal({"action": "stop_all"})

        self.assertEqual(self.bus.released_leases, [])
        self.assertEqual(self.coordinator._my_leases, {"streamer_a", "streamer_b"})


class TestMonitorManagerStopAllResult(unittest.TestCase):
    def test_stop_all_meldet_thread_ende_pro_username(self):
        class FakeWorker:
            def __init__(self, username: str, stopped: bool) -> None:
                self.username = username
                self.stopped = stopped
                self.preserve_db_state: Optional[bool] = None

            def stop(self, preserve_db_state: bool = False) -> bool:
                self.preserve_db_state = preserve_db_state
                return self.stopped

        manager = StreamerMonitorManager()
        alpha = FakeWorker("alpha", True)
        beta = FakeWorker("beta", False)
        manager._workers = {"alpha": alpha, "beta": beta}  # type: ignore[assignment]

        result = manager.stop_all()

        self.assertEqual(result, {"alpha": True, "beta": False})
        self.assertTrue(alpha.preserve_db_state)
        self.assertTrue(beta.preserve_db_state)


if __name__ == "__main__":
    unittest.main()
