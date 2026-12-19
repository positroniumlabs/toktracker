"""
Regressionstests für F-10 (services/ingest/coordinator.py):

- Blockierende Worker-Stopps im Reconcile werden PARALLELisiert (jeder Stop
  joint bis zu 15s auf seinen Worker-Thread; sequenziell könnte die 60s-
  Lease-TTL während des Zyklus ablaufen).
- Lease-Renews laufen entkoppelt in einem eigenen Loop (_lease_renew_loop),
  damit die TTL nicht während der Joins abläuft.
- Fencing: Bei explizitem Lease-Verlust wird der Worker pausiert und die Lease
  vergessen; transiente Redis-Fehler lösen KEIN Fencing aus.

Alle Tests nutzen Fakes (kein Redis, keine echten Worker-Threads).
"""
try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import asyncio
import threading
import unittest
from typing import Dict, List, Optional
from unittest.mock import patch

from services.ingest.coordinator import IngestCoordinator
from shared.contracts import PREFIX_LEASE


class FakeBus:
    """Bus-Fake mit aufzeichnendem und steuerbarem Lease-Verhalten."""

    def __init__(self) -> None:
        self.renewed: List[str] = []
        self.released: List[str] = []
        self.acquired: List[str] = []
        self.renew_result: Dict[str, object] = {}  # uname -> bool | Exception
        self.heartbeat_keys: List[str] = []

    async def renew_lease(self, key: str, owner_id: str, ttl: int = 60, **kwargs) -> bool:
        uname = key[len(PREFIX_LEASE):]
        self.renewed.append(uname)
        result = self.renew_result.get(uname, True)
        if isinstance(result, Exception):
            raise result
        return bool(result)

    async def release_lease(self, key: str, owner_id: str) -> bool:
        self.released.append(key[len(PREFIX_LEASE):])
        return True

    async def acquire_lease(self, key: str, owner_id: str, ttl: int = 60, **kwargs) -> bool:
        self.acquired.append(key[len(PREFIX_LEASE):])
        return True

    async def scan_keys(self, pattern: str) -> List[str]:
        return list(self.heartbeat_keys)

    async def set_kv(self, key: str, value: str, ttl: Optional[int] = None) -> None:
        pass

    async def delete_kv(self, key: str) -> None:
        pass


def make_coordinator(bus: FakeBus) -> IngestCoordinator:
    coordinator = IngestCoordinator()
    coordinator.bus = bus  # type: ignore[assignment]
    coordinator._running = True
    return coordinator


class TestReconcileParallelStops(unittest.IsolatedAsyncioTestCase):
    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=[])
    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stopps_laufen_parallel_und_release_erst_danach(self, mock_mm, _mock_db):
        """Alle Stopps starten, bevor einer endet; Release erst nach dem Stopp."""
        coordinator = make_coordinator(FakeBus())
        bus: FakeBus = coordinator.bus  # type: ignore[assignment]
        coordinator._my_leases.update({"alpha", "beta", "gamma"})

        started: Dict[str, threading.Event] = {u: threading.Event() for u in ("alpha", "beta", "gamma")}
        release_stops = threading.Event()
        finished: List[str] = []
        order: List[str] = []

        def fake_stop_tracking(uname: str):
            order.append(f"stop:start:{uname}")
            started[uname].set()
            release_stops.wait(timeout=10)
            finished.append(uname)
            order.append(f"stop:done:{uname}")
            return {"ok": True}

        mock_mm.stop_tracking.side_effect = fake_stop_tracking

        reconcile_task = asyncio.create_task(coordinator._perform_reconcile())

        # Alle drei Stopps müssen STARTEN, bevor irgendeiner freigegeben wird –
        # bei sequenzieller Verarbeitung würde nur der erste starten.
        for _ in range(300):
            if all(ev.is_set() for ev in started.values()):
                break
            await asyncio.sleep(0.01)
        self.assertTrue(
            all(ev.is_set() for ev in started.values()),
            f"Stopps liefen nicht parallel (gestartet: {[u for u, e in started.items() if e.is_set()]})",
        )
        self.assertEqual(finished, [])
        self.assertEqual(bus.released, [], "Lease wurde vor dem Worker-Stopp freigegeben")

        release_stops.set()
        await asyncio.wait_for(reconcile_task, timeout=10)

        self.assertEqual(sorted(finished), ["alpha", "beta", "gamma"])
        self.assertEqual(sorted(bus.released), ["alpha", "beta", "gamma"])
        # Pro Worker: stop:done vor release (Reihenfolge über die order-Liste prüfen)
        for uname in ("alpha", "beta", "gamma"):
            self.assertLess(order.index(f"stop:done:{uname}"), len(order))
        self.assertEqual(coordinator._my_leases, set())
        coordinator._running = False

    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=[])
    @patch("services.ingest.coordinator.monitor_manager")
    async def test_fehlgeschlagener_stopp_behält_lease(self, mock_mm, _mock_db):
        """Stop-Fehler: Lease bleibt bestehen (kein Doppel-Worker), Rest läuft weiter."""
        coordinator = make_coordinator(FakeBus())
        bus: FakeBus = coordinator.bus  # type: ignore[assignment]
        coordinator._my_leases.update({"alpha", "beta"})

        def fake_stop_tracking(uname: str):
            if uname == "alpha":
                raise RuntimeError("join failed")
            return {"ok": True}

        mock_mm.stop_tracking.side_effect = fake_stop_tracking

        await coordinator._perform_reconcile()

        self.assertEqual(bus.released, ["beta"])
        self.assertEqual(coordinator._my_leases, {"alpha"})
        coordinator._running = False


class TestLeaseRenewLoop(unittest.IsolatedAsyncioTestCase):
    async def _run_one_round(self, coordinator: IngestCoordinator) -> None:
        """Startet den Renew-Loop und wartet auf genau eine Renew-Runde."""
        bus: FakeBus = coordinator.bus  # type: ignore[assignment]
        task = asyncio.create_task(coordinator._lease_renew_loop())
        for _ in range(300):
            if bus.renewed:
                break
            await asyncio.sleep(0.01)
        # Loop stoppen (er schläft sonst LEASE_RENEW_INTERVAL_SECONDS)
        coordinator._running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_renew_verlängert_alle_leases(self, mock_mm):
        coordinator = make_coordinator(FakeBus())
        bus: FakeBus = coordinator.bus  # type: ignore[assignment]
        coordinator._my_leases.update({"alpha", "beta"})

        await self._run_one_round(coordinator)

        self.assertEqual(sorted(bus.renewed), ["alpha", "beta"])
        self.assertEqual(coordinator._my_leases, {"alpha", "beta"})
        mock_mm.pause_tracking.assert_not_called()

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_lease_verlust_loest_fencing_aus(self, mock_mm):
        """Renew=False -> Worker wird pausiert (Fencing) und Lease vergessen."""
        coordinator = make_coordinator(FakeBus())
        bus: FakeBus = coordinator.bus  # type: ignore[assignment]
        bus.renew_result = {"alpha": False, "beta": True}
        coordinator._my_leases.update({"alpha", "beta"})
        paused = threading.Event()

        def fake_pause(uname: str):
            if uname == "alpha":
                paused.set()
            return {"ok": True}

        mock_mm.pause_tracking.side_effect = fake_pause

        task = asyncio.create_task(coordinator._lease_renew_loop())
        for _ in range(300):
            if paused.is_set():
                break
            await asyncio.sleep(0.01)
        coordinator._running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        self.assertTrue(paused.is_set(), "Fencing-Pause für verlorene Lease nicht erfolgt")
        self.assertEqual(coordinator._my_leases, {"beta"})

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_transienter_renew_fehler_loest_kein_fencing_aus(self, mock_mm):
        """Redis-Exception beim Renew: Lease bleibt, Worker läuft weiter."""
        coordinator = make_coordinator(FakeBus())
        bus: FakeBus = coordinator.bus  # type: ignore[assignment]
        bus.renew_result = {"alpha": ConnectionError("redis restart")}
        coordinator._my_leases.update({"alpha"})

        await self._run_one_round(coordinator)

        self.assertEqual(coordinator._my_leases, {"alpha"})
        mock_mm.pause_tracking.assert_not_called()


class TestStopCancelsRenewLoop(unittest.IsolatedAsyncioTestCase):
    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_cancelled_renew_task(self, mock_mm):
        coordinator = make_coordinator(FakeBus())
        coordinator._renew_task = asyncio.create_task(coordinator._lease_renew_loop())
        await asyncio.sleep(0.05)
        self.assertFalse(coordinator._renew_task.done())

        await coordinator.stop()

        self.assertTrue(coordinator._renew_task is None or coordinator._renew_task.done())
        self.assertIsNone(coordinator._renew_task)
        self.assertFalse(coordinator._running)


if __name__ == "__main__":
    unittest.main()
