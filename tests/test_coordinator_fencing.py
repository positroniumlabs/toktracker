"""
F-10 Fencing-Tests für den IngestCoordinator (services/ingest/coordinator.py):

- Nach Redis-Acquire wird ZUERST claim_streamer_lease aufgerufen; bei
  Fehler/False wird die Redis-Lease freigegeben und NICHT gestartet.
- Bei erfolgreicher Claim wird der Owner (self.instance_id) an
  start_tracking übergeben und die streamer_id für das spätere
  conditional Release vorgemerkt.
- Ein Stop mit `stopped=False` (Thread lebt nach 15s noch) oder einer
  Exception gilt NICHT als erfolgreicher Stopp: Lease und DB-Owner
  bleiben bestehen (Retry im nächsten Zyklus).
- Bei bestätigtem Stopp wird erst die DB-Owner-ID conditional freigegeben,
  DANACH die Redis-Lease.
- Gleiches gilt für den Fencing-Pfad bei explizitem Lease-Verlust
  (Renew=False -> pause_tracking).

Alle Tests nutzen Fakes (kein Redis, keine echten Worker-Threads); die
DB-Lease-Funktionen werden im Coordinator-Namensraum gepatcht.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from typing import List
from unittest.mock import patch

from services.ingest.coordinator import IngestCoordinator
from shared.contracts import PREFIX_LEASE


class FakeBus:
    """Bus-Fake mit aufzeichnender Reihenfolge (order) für Release-Tests."""

    def __init__(self) -> None:
        self.acquired: List[str] = []
        self.released: List[str] = []
        self.order: List[str] = []
        self.acquire_result: bool = True

    async def acquire_lease(self, key: str, owner_id: str, ttl: int = 60, **kwargs) -> bool:
        uname = key[len(PREFIX_LEASE):]
        self.acquired.append(uname)
        self.order.append(f"acquire:{uname}")
        return self.acquire_result

    async def release_lease(self, key: str, owner_id: str) -> bool:
        uname = key[len(PREFIX_LEASE):]
        self.released.append(uname)
        self.order.append(f"redis_release:{uname}")
        return True

    async def renew_lease(self, key: str, owner_id: str, ttl: int = 60, **kwargs) -> bool:
        return True

    async def scan_keys(self, pattern: str) -> List[str]:
        return []

    async def set_kv(self, key: str, value: str, ttl=None) -> None:
        pass

    async def delete_kv(self, key: str) -> None:
        pass


def make_coordinator(bus: FakeBus) -> IngestCoordinator:
    coordinator = IngestCoordinator()
    coordinator.bus = bus  # type: ignore[assignment]
    coordinator._running = True
    return coordinator


DESIRED = [{"id": 77, "username": "alpha", "display_name": "Alpha"}]


class TestClaimBeforeStart(unittest.IsolatedAsyncioTestCase):
    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=DESIRED)
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.claim_streamer_lease", return_value=False)
    async def test_claim_false_verhindert_start_und_gibt_redis_frei(
        self, mock_claim, mock_mm, _mock_db
    ):
        bus = FakeBus()
        coordinator = make_coordinator(bus)

        await coordinator._perform_reconcile()

        mock_claim.assert_called_once_with(77, coordinator.instance_id)
        mock_mm.start_tracking.assert_not_called()
        self.assertEqual(bus.acquired, ["alpha"])
        self.assertEqual(bus.released, ["alpha"], "Redis-Lease wurde nach Claim-Fehler nicht freigegeben")
        self.assertNotIn("alpha", coordinator._my_leases)
        self.assertNotIn("alpha", coordinator._my_lease_streamer_ids)
        coordinator._running = False

    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=DESIRED)
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.claim_streamer_lease", side_effect=RuntimeError("db down"))
    async def test_claim_exception_verhindert_start_und_gibt_redis_frei(
        self, mock_claim, mock_mm, _mock_db
    ):
        bus = FakeBus()
        coordinator = make_coordinator(bus)

        await coordinator._perform_reconcile()

        mock_mm.start_tracking.assert_not_called()
        self.assertEqual(bus.released, ["alpha"])
        self.assertNotIn("alpha", coordinator._my_leases)
        coordinator._running = False

    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=DESIRED)
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.claim_streamer_lease", return_value=True)
    async def test_claim_erfolg_startet_mit_owner_und_merkt_streamer_id(
        self, mock_claim, mock_mm, _mock_db
    ):
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        mock_mm.is_tracking.return_value = False

        await coordinator._perform_reconcile()

        mock_claim.assert_called_once_with(77, coordinator.instance_id)
        mock_mm.start_tracking.assert_called_once()
        args, kwargs = mock_mm.start_tracking.call_args
        self.assertEqual(args[0], 77)
        self.assertEqual(args[1], "alpha")
        self.assertEqual(
            kwargs.get("lease_owner"),
            coordinator.instance_id,
            "Owner wurde nicht an start_tracking übergeben",
        )
        self.assertIn("alpha", coordinator._my_leases)
        self.assertEqual(coordinator._my_lease_streamer_ids.get("alpha"), 77)
        self.assertEqual(bus.released, [])
        coordinator._running = False

    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=DESIRED)
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.claim_streamer_lease", return_value=True)
    async def test_restart_pfad_claimt_erneut_und_übergibt_owner(
        self, mock_claim, mock_mm, _mock_db
    ):
        """Lease vorhanden, Worker tot -> Re-Claim + Start mit Owner."""
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        mock_mm.is_tracking.return_value = False

        await coordinator._perform_reconcile()

        mock_claim.assert_called_once_with(77, coordinator.instance_id)
        mock_mm.start_tracking.assert_called_once()
        _args, kwargs = mock_mm.start_tracking.call_args
        self.assertEqual(kwargs.get("lease_owner"), coordinator.instance_id)
        self.assertEqual(coordinator._my_lease_streamer_ids.get("alpha"), 77)
        coordinator._running = False

    @patch("services.ingest.coordinator.get_auto_monitor_streamers", return_value=DESIRED)
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.claim_streamer_lease", return_value=False)
    async def test_restart_pfad_ohne_claim_startet_nicht(self, mock_claim, mock_mm, _mock_db):
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        mock_mm.is_tracking.return_value = False

        await coordinator._perform_reconcile()

        mock_mm.start_tracking.assert_not_called()
        # Lease bleibt für den Retry im nächsten Zyklus bestehen.
        self.assertIn("alpha", coordinator._my_leases)
        coordinator._running = False


class TestStopAndReleaseFencing(unittest.IsolatedAsyncioTestCase):
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.release_streamer_lease")
    async def test_stop_mit_stopped_false_hält_lease_und_db_owner(self, mock_release, mock_mm):
        """Thread lebt nach 15s noch -> kein Release, Retry im nächsten Zyklus."""
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        coordinator._my_lease_streamer_ids["alpha"] = 77
        mock_mm.stop_tracking.return_value = {"ok": True, "stopped": False}

        await coordinator._stop_worker_and_release("alpha")

        mock_release.assert_not_called()
        self.assertEqual(bus.released, [])
        self.assertIn("alpha", coordinator._my_leases)
        self.assertEqual(coordinator._my_lease_streamer_ids.get("alpha"), 77)
        coordinator._running = False

    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.release_streamer_lease")
    async def test_stop_exception_hält_lease_und_db_owner(self, mock_release, mock_mm):
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        coordinator._my_lease_streamer_ids["alpha"] = 77
        mock_mm.stop_tracking.side_effect = RuntimeError("join failed")

        await coordinator._stop_worker_and_release("alpha")

        mock_release.assert_not_called()
        self.assertEqual(bus.released, [])
        self.assertIn("alpha", coordinator._my_leases)
        coordinator._running = False

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_erfolg_gibt_erst_db_dann_redis_frei(self, mock_mm):
        """Reihenfolge: conditional DB-Release VOR Redis-Release."""
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        coordinator._my_lease_streamer_ids["alpha"] = 77
        mock_mm.stop_tracking.return_value = {"ok": True, "stopped": True}

        def fake_db_release(streamer_id: int, owner_id: str) -> bool:
            bus.order.append(f"db_release:{streamer_id}:{owner_id}")
            return True

        with patch(
            "services.ingest.coordinator.release_streamer_lease", side_effect=fake_db_release
        ):
            await coordinator._stop_worker_and_release("alpha")

        self.assertEqual(
            bus.order,
            [f"db_release:77:{coordinator.instance_id}", "redis_release:alpha"],
            "DB-Owner muss VOR der Redis-Lease freigegeben werden",
        )
        self.assertNotIn("alpha", coordinator._my_leases)
        self.assertNotIn("alpha", coordinator._my_lease_streamer_ids)
        coordinator._running = False

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_stop_ohne_bekannte_streamer_id_überspringt_db_release(self, mock_mm):
        """Ohne vorgemerkte streamer_id wird nichts gelöscht (Claim überschreibt später)."""
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        mock_mm.stop_tracking.return_value = {"ok": True, "stopped": True}

        with patch("services.ingest.coordinator.release_streamer_lease") as mock_release:
            await coordinator._stop_worker_and_release("alpha")

        mock_release.assert_not_called()
        self.assertEqual(bus.released, ["alpha"])
        self.assertNotIn("alpha", coordinator._my_leases)
        coordinator._running = False


class TestFenceLostLease(unittest.IsolatedAsyncioTestCase):
    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.release_streamer_lease")
    async def test_pause_mit_stopped_false_hält_lease(self, mock_release, mock_mm):
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        coordinator._my_lease_streamer_ids["alpha"] = 77
        mock_mm.pause_tracking.return_value = {"ok": True, "stopped": False}

        await coordinator._fence_lost_lease("alpha")

        mock_release.assert_not_called()
        self.assertIn("alpha", coordinator._my_leases, "Lease wurde trotz laufendem Thread verworfen")
        coordinator._running = False

    @patch("services.ingest.coordinator.monitor_manager")
    @patch("services.ingest.coordinator.release_streamer_lease")
    async def test_pause_exception_hält_lease(self, mock_release, mock_mm):
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        coordinator._my_lease_streamer_ids["alpha"] = 77
        mock_mm.pause_tracking.side_effect = RuntimeError("pause failed")

        await coordinator._fence_lost_lease("alpha")

        mock_release.assert_not_called()
        self.assertIn("alpha", coordinator._my_leases)
        coordinator._running = False

    @patch("services.ingest.coordinator.monitor_manager")
    async def test_pause_erfolg_gibt_db_owner_frei_und_vergesst_lease(self, mock_mm):
        bus = FakeBus()
        coordinator = make_coordinator(bus)
        coordinator._my_leases.add("alpha")
        coordinator._my_lease_streamer_ids["alpha"] = 77
        mock_mm.pause_tracking.return_value = {"ok": True, "stopped": True}

        def fake_db_release(streamer_id: int, owner_id: str) -> bool:
            bus.order.append(f"db_release:{streamer_id}:{owner_id}")
            return True

        with patch(
            "services.ingest.coordinator.release_streamer_lease", side_effect=fake_db_release
        ):
            await coordinator._fence_lost_lease("alpha")

        self.assertEqual(bus.order, [f"db_release:77:{coordinator.instance_id}"])
        self.assertNotIn("alpha", coordinator._my_leases)
        self.assertNotIn("alpha", coordinator._my_lease_streamer_ids)
        coordinator._running = False


if __name__ == "__main__":
    unittest.main()
