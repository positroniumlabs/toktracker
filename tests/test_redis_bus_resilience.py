"""
Regressionstests für F-11 (Redis-PubSub-Backoff & RPC-Fehlerpfade) in
shared/bus/redis_bus.py – komplett mit Fakes, ohne echten Redis-Server.

F-11 Teil 1: Der Reconnect-Backoff darf NICHT bei jeder Schleifeniteration
zurückgesetzt werden (alter Bug: Reconnect-Sturm im 1s-Takt). Er wächst
exponentiell bis zum Cap und wird erst nach stabilem Listen bzw. erfolgreicher
Nachrichtenverarbeitung zurückgesetzt.

F-11 Teil 2: RPC-Handler-Fehler müssen immer als ok:false/Error-Reply (mit
TTL) beantwortet werden, und die Verarbeitung läuft mit begrenzter
Parallelität, damit schwere Reports keine Login-RPCs blockieren.
"""
try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import asyncio
import json
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import shared.bus.redis_bus as redis_bus_module
from shared.bus.redis_bus import RedisBus

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakePubSub:
    """PubSub-Fake, dessen listen() einem Skript folgt.

    Skript-Aktionen pro listen()-Aufruf:
    - "raise":    listen wirft sofort einen Verbindungsfehler
    - "message":  liefertt eine Nachricht (Handler läuft), danach Fehler
    - "clean":    listen endet sauber ohne Fehler
    """

    def __init__(self, client: "FakeAsyncClient") -> None:
        self._client = client
        self.subscribed: List[str] = []

    async def subscribe(self, channel: str) -> None:
        self.subscribed.append(channel)

    async def unsubscribe(self, channel: str) -> None:
        pass

    async def aclose(self) -> None:
        pass

    def listen(self):
        return self._gen()

    async def _gen(self):
        action = self._client.next_action()
        if action == "raise":
            raise ConnectionError("simulated redis drop")
        if action == "message":
            yield {"type": "message", "data": json.dumps({"n": 1})}
            raise ConnectionError("drop after message")
        if action == "clean":
            return
        raise AssertionError(f"unbekannte Skript-Aktion: {action}")


class FakeAsyncClient:
    """Minimaler aioredis-Ersatz für PubSub- und RPC-Pfade."""

    def __init__(self, script: Optional[List[str]] = None) -> None:
        self._script = script or []
        self._script_calls = 0
        self.queues: Dict[str, asyncio.Queue] = {}
        self.rpush_calls: List[tuple] = []
        self.expire_calls: List[tuple] = []
        self.deleted: List[str] = []

    # -- PubSub ------------------------------------------------------------
    def next_action(self) -> str:
        if not self._script:
            return "raise"
        action = self._script[min(self._script_calls, len(self._script) - 1)]
        self._script_calls += 1
        return action

    def pubsub(self) -> FakePubSub:
        return FakePubSub(self)

    # -- RPC / KV ------------------------------------------------------------
    def _queue(self, key: str) -> asyncio.Queue:
        if key not in self.queues:
            self.queues[key] = asyncio.Queue()
        return self.queues[key]

    async def rpush(self, key: str, value: str) -> None:
        self.rpush_calls.append((key, value))
        self._queue(key).put_nowait(value)

    async def blpop(self, key: str, timeout: float = 0):
        try:
            item = await asyncio.wait_for(self._queue(key).get(), timeout=min(float(timeout or 0.05), 0.05))
            return (key, item)
        except asyncio.TimeoutError:
            return None

    async def expire(self, key: str, ttl: int) -> None:
        self.expire_calls.append((key, ttl))

    async def delete(self, key: str) -> None:
        self.deleted.append(key)

    async def aclose(self) -> None:
        pass


def make_bus(client: FakeAsyncClient) -> RedisBus:
    """RedisBus mit injiziertem Fake-Client (connect() wird zum No-op)."""
    bus = RedisBus("redis://unused:6379/0")
    bus._async_client = client  # type: ignore[assignment]
    bus._rpc_client = client  # type: ignore[assignment]
    bus._async_loop = asyncio.get_running_loop()
    bus._running = True
    return bus


async def drain_bus(bus: RedisBus) -> None:
    bus._running = False
    for t in list(getattr(bus, "_sub_tasks", [])):
        t.cancel()
    for t in list(getattr(bus, "_rpc_tasks", set())):
        t.cancel()
    tasks = list(getattr(bus, "_sub_tasks", [])) + list(getattr(bus, "_rpc_tasks", set()))
    await asyncio.gather(*tasks, return_exceptions=True)
    getattr(bus, "_sub_tasks", []).clear()
    if hasattr(bus, "_rpc_tasks"):
        bus._rpc_tasks.clear()


# ---------------------------------------------------------------------------
# F-11 Teil 1: PubSub-Backoff
# ---------------------------------------------------------------------------

class TestPubSubBackoff(unittest.IsolatedAsyncioTestCase):
    async def _run_listen_loop(
        self,
        script: List[str],
        max_sleeps: int,
        handler=None,
        stable_listen_seconds: Optional[float] = None,
    ) -> List[float]:
        """Lässt die Listen-Loop laufen und zeichnet die sleep()-Dauern auf."""
        client = FakeAsyncClient(script)
        bus = make_bus(client)
        sleeps: List[float] = []
        real_sleep = asyncio.sleep

        async def fake_sleep(duration: float) -> None:
            sleeps.append(duration)
            if len(sleeps) >= max_sleeps:
                bus._running = False
            await real_sleep(0)

        patches = [patch("asyncio.sleep", fake_sleep)]
        if stable_listen_seconds is not None:
            patches.append(
                patch.object(redis_bus_module, "PUBSUB_STABLE_LISTEN_SECONDS", stable_listen_seconds)
            )
        for p in patches:
            p.start()
        try:
            await bus.subscribe("test:channel", handler or (lambda msg: None))
            for t in list(bus._sub_tasks):
                await t
        finally:
            for p in patches:
                p.stop()
            await drain_bus(bus)
        return sleeps

    async def test_backoff_waechst_exponentiell_bis_cap(self):
        """Ohne stabile Phasen: 1, 2, 4, 8, 15, 15, ... (kein Reset pro Iteration)."""
        sleeps = await self._run_listen_loop(["raise"] * 20, max_sleeps=8)
        self.assertEqual(sleeps[:5], [1.0, 2.0, 4.0, 8.0, 15.0])
        self.assertTrue(all(s == 15.0 for s in sleeps[4:]), sleeps)

    async def test_backoff_reset_erst_nach_erfolgreicher_verarbeitung(self):
        """Erfolgreich verarbeitete Nachricht setzt den Backoff zurück."""
        # raise, raise, message (Handler ok), raise, raise
        sleeps = await self._run_listen_loop(
            ["raise", "raise", "message", "raise", "raise", "raise"], max_sleeps=5
        )
        # Iteration 1: sleep(1) -> 2 | Iteration 2: sleep(2) -> 4
        # Iteration 3: Nachricht verarbeitet -> Reset -> sleep(1) -> 2
        # Iteration 4: sleep(2) -> 4 | Iteration 5: sleep(4)
        self.assertEqual(sleeps, [1.0, 2.0, 1.0, 2.0, 4.0])

    async def test_backoff_kein_reset_bei_handler_fehler(self):
        """Ein fehlschlagender Handler zählt nicht als erfolgreiche Verarbeitung."""
        def failing_handler(msg: Dict[str, Any]) -> None:
            raise RuntimeError("handler boom")

        sleeps = await self._run_listen_loop(
            ["message", "raise", "raise"], max_sleeps=3, handler=failing_handler
        )
        # Nachricht kam an, aber Handler schlug fehl -> kein Reset:
        # sleep(1) -> 2, sleep(2) -> 4, sleep(4)
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])

    async def test_backoff_reset_nach_stabilem_listen(self):
        """Zeitbasierte Stability: sauber beendetes, langes Listen setzt zurück."""
        # Mit stable_listen_seconds=0 zählt jedes gestartete Listen als stabil.
        sleeps = await self._run_listen_loop(
            ["clean", "clean", "clean"], max_sleeps=3, stable_listen_seconds=0.0
        )
        self.assertEqual(sleeps, [1.0, 1.0, 1.0])

    async def test_backoff_ohne_stability_waechst_weiter(self):
        """Kurzes sauberes Listen (< Stability-Schwelle) setzt NICHT zurück."""
        sleeps = await self._run_listen_loop(
            ["clean", "clean", "clean"], max_sleeps=3, stable_listen_seconds=3600.0
        )
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])


# ---------------------------------------------------------------------------
# F-11 Teil 2: RPC
# ---------------------------------------------------------------------------

class TestRpcErrorReplies(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        bus = getattr(self, "bus", None)
        if bus is not None:
            await drain_bus(bus)

    async def _call(self, handler, payload: Optional[Dict[str, Any]] = None, max_parallel: Optional[int] = None):
        client = FakeAsyncClient()
        self.bus = make_bus(client)
        await self.bus.rpc_listen("test:rpc", handler, max_parallel=max_parallel)
        return await self.bus.rpc_call("test:rpc", payload or {"action": "x"}, timeout=2.0)

    async def test_handler_exception_wird_als_error_reply_beantwortet(self):
        async def boom(req):
            raise RuntimeError("report failed")

        res = await self._call(boom)
        self.assertFalse(res.get("ok"))
        self.assertIn("report failed", str(res.get("error")))

    async def test_none_antwort_wird_als_error_reply_beantwortet(self):
        async def schweigen(req):
            return None

        res = await self._call(schweigen)
        self.assertFalse(res.get("ok"))
        self.assertIn("keine Antwort", str(res.get("error")))

    async def test_error_reply_hat_ttl(self):
        client = FakeAsyncClient()
        self.bus = make_bus(client)

        async def boom(req):
            raise RuntimeError("x")

        await self.bus.rpc_listen("test:rpc", boom)
        await self.bus.rpc_call("test:rpc", {"action": "x"}, timeout=2.0)
        # Antwort-Queue muss eine TTL bekommen haben (Expiry gegen Leaks).
        self.assertTrue(client.expire_calls, "keine expire()-Aufrufe aufgezeichnet")
        for key, ttl in client.expire_calls:
            self.assertTrue(key.startswith("tt:rpc:reply:"))
            self.assertEqual(ttl, redis_bus_module.RPC_REPLY_TTL_SECONDS)

    async def test_erfolgsfall_unveraendert(self):
        async def echo(req):
            return {"ok": True, "echo": req.get("action")}

        res = await self._call(echo, {"action": "ping"})
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("echo"), "ping")


class TestRpcParallelism(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        bus = getattr(self, "bus", None)
        if bus is not None:
            await drain_bus(bus)

    async def test_parallelism_ist_begrenzt(self):
        """Maximal `max_parallel` Handler laufen gleichzeitig."""
        client = FakeAsyncClient()
        self.bus = make_bus(client)
        running = 0
        max_seen = 0
        release = asyncio.Event()

        async def blocking(req):
            nonlocal running, max_seen
            running += 1
            max_seen = max(max_seen, running)
            try:
                await release.wait()
                return {"ok": True}
            finally:
                running -= 1

        await self.bus.rpc_listen("test:rpc", blocking, max_parallel=2)
        callers = [
            asyncio.create_task(self.bus.rpc_call("test:rpc", {"n": i}, timeout=5.0))
            for i in range(4)
        ]
        # Warten, bis sich die Parallelität eingependelt hat.
        for _ in range(200):
            if max_seen >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(max_seen, 2, "mehr Handler liefen parallel als erlaubt")
        self.assertEqual(running, 2)
        release.set()
        results = await asyncio.gather(*callers)
        self.assertTrue(all(r.get("ok") for r in results))

    async def test_schwerer_report_blockiert_kurzen_rpc_nicht(self):
        """Ein langer Report hält nur einen Slot – kurze RPCs laufen weiter."""
        client = FakeAsyncClient()
        self.bus = make_bus(client)
        report_started = asyncio.Event()
        report_release = asyncio.Event()
        quick_done = asyncio.Event()

        async def handler(req):
            if req.get("action") == "send_report_now":
                report_started.set()
                await report_release.wait()
                return {"ok": True, "report": True}
            if req.get("action") == "send_account_setup_message":
                quick_done.set()
                return {"ok": True, "setup": True}
            return {"ok": False, "error": "unknown"}

        await self.bus.rpc_listen("test:rpc", handler, max_parallel=2)

        report_task = asyncio.create_task(
            self.bus.rpc_call("test:rpc", {"action": "send_report_now"}, timeout=10.0)
        )
        await asyncio.wait_for(report_started.wait(), timeout=2.0)

        # Account-Setup während des Reports: muss zeitnah antworten.
        quick_task = asyncio.create_task(
            self.bus.rpc_call("test:rpc", {"action": "send_account_setup_message"}, timeout=5.0)
        )
        await asyncio.wait_for(quick_done.wait(), timeout=2.0)
        quick_res = await quick_task
        self.assertTrue(quick_res.get("ok"))
        self.assertFalse(report_task.done(), "Report sollte noch blockieren")

        report_release.set()
        report_res = await report_task
        self.assertTrue(report_res.get("ok"))

    async def test_ungültige_nachricht_wird_verworfen(self):
        """Kaputtes JSON in der Queue darf den Worker nicht killen."""
        client = FakeAsyncClient()
        self.bus = make_bus(client)
        client._queue("test:rpc").put_nowait("{kaputt")
        handled: List[Dict[str, Any]] = []

        async def handler(req):
            handled.append(req)
            return {"ok": True}

        await self.bus.rpc_listen("test:rpc", handler)
        res = await self.bus.rpc_call("test:rpc", {"action": "danach"}, timeout=2.0)
        self.assertTrue(res.get("ok"))
        self.assertEqual(len(handled), 1)
        self.assertEqual(handled[0].get("action"), "danach")


if __name__ == "__main__":
    unittest.main()
