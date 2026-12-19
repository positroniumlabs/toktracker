import asyncio
import json
import logging
import math
import os
import secrets
import time
from typing import Dict, List, Optional, Set

from shared.bus import get_bus
from shared.contracts import (
    CHANNEL_COMMANDS,
    CHANNEL_RECONCILE,
    PREFIX_DIAG_WORKER,
    PREFIX_HEARTBEAT_INGEST,
    PREFIX_LEASE,
)
from shared.database import (
    claim_streamer_lease,
    get_auto_monitor_streamers,
    release_streamer_lease,
)
from tiktok_service import monitor_manager

logger = logging.getLogger("toktracker.ingest_coordinator")

# Lease-TTL und Renew-Intervall (F-10): Die Renews laufen in einem eigenen
# Loop, entkoppelt von den blockierenden Worker-Stops im Reconcile-Zyklus.
# 20s Intervall bei 60s TTL lässt bis zu 3 verlorene Runden zu, bevor eine
# Lease ablaufen kann.
LEASE_TTL_SECONDS = 60
LEASE_RENEW_INTERVAL_SECONDS = 20


class IngestCoordinator:
    """
    Koordiniert die automatische Verteilung von TikTokLive-Workern über mehrere
    Ingest-Instanzen per Redis-Lease (Sharding & Failover).
    """

    def __init__(self):
        nodename = os.uname().nodename if hasattr(os, "uname") else "host"
        self.instance_id = f"ingest-{nodename}-{os.getpid()}-{secrets.token_hex(3)}"
        self.bus = get_bus()
        self._running = False
        self._my_leases: Set[str] = set()
        # F-10: uname -> streamer_id der eigenen DB-Lease-Claims. Wird beim
        # Claim nach dem Redis-Acquire befüllt und beim Release wieder
        # entfernt; darüber läuft das conditionale Freigeben der DB-Owner-ID.
        self._my_lease_streamer_ids: Dict[str, int] = {}
        self._reconcile_event = asyncio.Event()
        self._renew_task: Optional[asyncio.Task] = None

    @staticmethod
    def _stopped_from_result(result: object) -> bool:
        """Interpretiert die `stopped`-Info aus stop/pause_tracking (F-10).

        Aufrufer/Fakes ohne `stopped`-Schlüssel gelten als erfolgreich
        gestoppt (abwärtskompatibel zu den bisherigen Dict-Rückgaben).
        """
        if isinstance(result, dict):
            return bool(result.get("stopped", True))
        return True

    @staticmethod
    def _stop_all_confirmed(result: object, uname: str) -> bool:
        """Prüft das pro Worker gemeldete Thread-Ende aus `stop_all()` (F-10).

        Eine fehlende Username-Zeile bedeutet: kein lokaler Worker vorhanden.
        Fehlt die Ergebnis-Map vollständig (Exception/Alt-Fake), wird fail-closed
        nicht freigegeben – ein blosses Stop-Signal ist kein Thread-Nachweis.
        """
        if not isinstance(result, dict):
            return False
        return bool(result.get(uname, True))

    async def _release_db_owner(self, uname: str) -> None:
        """Gibt die DB-Owner-ID für @uname conditional frei (F-10).

        Es wird NUR der eigene Owner-Eintrag gelöscht (`WHERE lease_owner =
        eigene Instanz-ID`) – ein zwischenzeitlich Claim eines neuen Owners
        bleibt unangetastet. Ist keine streamer_id aus dem eigenen Claim
        bekannt, wird nichts gelöscht: Ein späterer Claim überschreibt den
        Eintrag ohnehin unter dem Row-Lock (SELECT ... FOR UPDATE).
        """
        streamer_id = self._my_lease_streamer_ids.get(uname)
        if not streamer_id:
            logger.debug("Kein DB-Owner-Eintrag für @%s bekannt – Release übersprungen.", uname)
            return
        try:
            released = await asyncio.to_thread(
                release_streamer_lease, streamer_id, self.instance_id
            )
            if not released:
                logger.debug(
                    "DB-Owner für @%s war bereits geleert/überschrieben (conditional Release).",
                    uname,
                )
        except Exception as exc:
            logger.warning("DB-Owner-Freigabe für @%s fehlgeschlagen: %s", uname, exc)

    async def start(self) -> None:
        self._running = True
        logger.info("IngestCoordinator gestartet (Instanz-ID: %s)", self.instance_id)

        # Reconcile-PubSub abonnieren
        await self.bus.subscribe(CHANNEL_RECONCILE, self._on_reconcile_signal)
        await self.bus.subscribe(CHANNEL_COMMANDS, self._on_command_signal)

        # Heartbeat & Reconcile Tasks
        asyncio.create_task(self._heartbeat_loop())
        asyncio.create_task(self._reconcile_loop())
        asyncio.create_task(self._telemetry_push_loop())
        # Lease-Renews laufen bewusst in einem eigenen Loop, entkoppelt von
        # den blockierenden Worker-Stops im Reconcile-Zyklus (F-10).
        self._renew_task = asyncio.create_task(self._lease_renew_loop())

        # Initialer Trigger
        self._reconcile_event.set()

    async def stop(self) -> None:
        logger.info("Stoppe IngestCoordinator (%s)...", self.instance_id)
        self._running = False

        # Renew-Loop zuerst stoppen, damit während des Shutdowns keine Leases
        # mehr verlängert oder Worker wegen vermeintlichen Lease-Verlusts
        # pausiert werden.
        if self._renew_task is not None:
            self._renew_task.cancel()
            try:
                await self._renew_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("Fehler beim Stoppen des Lease-Renew-Loops: %s", exc)
            self._renew_task = None

        # Alle lokalen Worker mit preserve_db_state=True stoppen. stop_all()
        # joint die Worker-Threads (bis zu 15s je Worker, parallelisiert) -
        # blockierender Aufruf, gehoert nicht auf den Coordinator-Loop.
        stop_task = asyncio.create_task(asyncio.to_thread(monitor_manager.stop_all))
        try:
            stop_results = await stop_task
        except Exception as exc:
            logger.warning(
                "Fehler beim parallelen Worker-Stopp – keine Lease-Freigabe: %s", exc
            )
            stop_results = None

        # F-10: Nur ein von stop_all() bestaetigtes Thread-Ende darf zur
        # Freigabe führen. Bei Exception oder weiterhin laufendem Thread bleiben
        # DB-Owner und Redis-Lease bestehen; beim Shutdown laeuft die Lease
        # kontrolliert via TTL aus, statt einen noch schreibenden Alt-Worker
        # vorzeitig für eine andere Instanz freizugeben.
        for uname in list(self._my_leases):
            if not self._stop_all_confirmed(stop_results, uname):
                logger.warning(
                    "Worker-Stopp für @%s nicht bestätigt – Lease und DB-Owner bleiben bestehen.",
                    uname,
                )
                continue
            await self._release_db_owner(uname)
            try:
                await self.bus.release_lease(f"{PREFIX_LEASE}{uname}", self.instance_id)
            except Exception as exc:
                logger.warning(
                    "Lease-Freigabe für @%s fehlgeschlagen (läuft via TTL aus): %s",
                    uname,
                    exc,
                )
            self._my_leases.discard(uname)
            self._my_lease_streamer_ids.pop(uname, None)

        # Heartbeat löschen
        try:
            await self.bus.delete_kv(f"{PREFIX_HEARTBEAT_INGEST}{self.instance_id}")
        except Exception:
            pass

    async def _on_reconcile_signal(self, msg: Dict) -> None:
        logger.debug("Reconcile-Signal empfangen: %s", msg)
        self._reconcile_event.set()

    async def _on_command_signal(self, msg: Dict) -> None:
        action = msg.get("action")
        if action == "stop_all":
            logger.info("stop_all Signal empfangen – stoppe alle Worker...")
            try:
                stop_results = await asyncio.to_thread(monitor_manager.stop_all)
            except Exception as exc:
                logger.error(
                    "stop_all fehlgeschlagen – keine Lease-Freigabe: %s", exc
                )
                return
            for uname in list(self._my_leases):
                if not self._stop_all_confirmed(stop_results, uname):
                    logger.warning(
                        "stop_all für @%s nicht bestätigt – Lease und DB-Owner bleiben bestehen.",
                        uname,
                    )
                    continue
                await self._release_db_owner(uname)
                try:
                    await self.bus.release_lease(
                        f"{PREFIX_LEASE}{uname}", self.instance_id
                    )
                except Exception as exc:
                    logger.warning(
                        "Lease-Freigabe für @%s fehlgeschlagen (läuft via TTL aus): %s",
                        uname,
                        exc,
                    )
                self._my_leases.discard(uname)
                self._my_lease_streamer_ids.pop(uname, None)

    async def _heartbeat_loop(self) -> None:
        while self._running:
            try:
                hb_key = f"{PREFIX_HEARTBEAT_INGEST}{self.instance_id}"
                await self.bus.set_kv(hb_key, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), ttl=30)
            except Exception as exc:
                logger.debug("Fehler beim Senden des Ingest-Heartbeats: %s", exc)
            await asyncio.sleep(10.0)

    async def _reconcile_loop(self) -> None:
        while self._running:
            try:
                await self._perform_reconcile()
            except Exception as exc:
                logger.error("Fehler im Reconcile-Zyklus: %s", exc)

            # Warte 15 Sekunden oder bis zum nächsten expliziten Event
            try:
                await asyncio.wait_for(self._reconcile_event.wait(), timeout=15.0)
                self._reconcile_event.clear()
            except asyncio.TimeoutError:
                pass

    async def _lease_renew_loop(self) -> None:
        """Verlängert alle eigenen Leases unabhängig vom Reconcile-Zyklus (F-10).

        Die Renews sind bewusst von den blockierenden Worker-Stops entkoppelt:
        Selbst wenn ein Reconcile-Zyklus in Thread-Joins (bis zu 15s je Worker)
        hängt, läuft die Lease-TTL nicht ab und eine andere Instanz kann die
        Lease nicht übernehmen, während der alte Worker noch aufräumt.

        Fencing-Begründung (F-10): Bei explizitem Lease-Verlust
        (Renew liefert False) wird der lokale Worker sofort pausiert.
        Transiente Redis-Fehler (Exception) führen bewusst NICHT zum Fencing:
        Der Renew-Request kann fehlschlagen, während die Lease serverseitig
        noch gültig ist – ein blinder Pause-Impuls würde gesunde Worker ohne
        Not stoppen (Verfügbarkeit). Die Korrektheit ist trotzdem atomar
        abgesichert: Die DB-Fencing-Guards (streamers.lease_owner +
        SELECT ... FOR UPDATE in DERSELBEN Transaktion, shared/db/leases.py)
        hindern einen alten Owner an Commits, sobald ein neuer Owner die
        Redis-Lease acquired und die DB-Owner-ID claimt – unabhängig davon,
        ob dieser Prozess den Lease-Verlust überhaupt bemerkt hat.
        """
        while self._running:
            snapshot = list(self._my_leases)
            if snapshot:
                results = await asyncio.gather(
                    *(
                        self.bus.renew_lease(f"{PREFIX_LEASE}{uname}", self.instance_id, ttl=LEASE_TTL_SECONDS)
                        for uname in snapshot
                    ),
                    return_exceptions=True,
                )
                lost: List[str] = []
                for uname, res in zip(snapshot, results, strict=True):
                    if isinstance(res, Exception):
                        logger.warning("Lease-Renew für @%s fehlgeschlagen (transient?): %s", uname, res)
                    elif not res:
                        lost.append(uname)
                if lost:
                    for uname in lost:
                        logger.warning(
                            "Lease für @%s verloren -> Fencing: pausiere Worker auf dieser Instanz",
                            uname,
                        )
                    await asyncio.gather(
                        *(self._fence_lost_lease(uname) for uname in lost),
                        return_exceptions=True,
                    )
            await asyncio.sleep(LEASE_RENEW_INTERVAL_SECONDS)

    async def _fence_lost_lease(self, uname: str) -> None:
        """Pausiert den Worker nach explizitem Lease-Verlust (Fencing, F-10).

        Nur ein BESTÄTIGTER Stopp (Worker-Thread beendet) führt zum Vergessen
        der Lease und zum conditionalen Freigeben der DB-Owner-ID. Schlägt die
        Pause fehl oder lebt der Thread nach dem Join (15s) noch, bleiben
        Lease und DB-Owner bestehen und der nächste Renew-Zyklus versucht es
        erneut: Ein noch laufender alter Worker wird spätestens durch den
        Claim des neuen Owners an der DB-Prüfung gehindert (Row-Lock
        serialisiert alten Commit und Owner-Wechsel).
        """
        try:
            # pause_tracking joint den Worker-Thread (bis 15s) -> vom Loop entkoppelt.
            result = await asyncio.to_thread(monitor_manager.pause_tracking, uname)
        except Exception as exc:
            logger.error(
                "Fencing-Pause für @%s fehlgeschlagen – Lease bleibt vorerst bestehen (Retry im nächsten Zyklus): %s",
                uname,
                exc,
            )
            return
        if not self._stopped_from_result(result):
            logger.warning(
                "Fencing-Pause für @%s: Worker-Thread lebt nach Timeout noch – "
                "Lease und DB-Owner bleiben bestehen (Retry im nächsten Zyklus).",
                uname,
            )
            return
        await self._release_db_owner(uname)
        self._my_leases.discard(uname)
        self._my_lease_streamer_ids.pop(uname, None)

    async def _stop_worker_and_release(self, uname: str) -> None:
        """Stoppt einen Worker und gibt danach DB-Owner + Redis-Lease frei (F-10).

        Läuft pro Worker als eigener Task – alle Stopps eines Reconcile-Zyklus
        werden so parallelisiert, statt sequenziell bis zu 15s je Worker zu
        joinen. Die Freigabe erfolgt erst NACH einem bestätigten Stopp: Zuerst
        die DB-Owner-ID (conditional, löscht nie den Eintrag eines neuen
        Owners), danach die Redis-Lease – so kann keine andere Instanz
        denselben Stream starten, während der alte Worker noch Events
        committed. Bei fehlgeschlagenem Stopp oder noch lebendem Thread
        bleiben Lease und DB-Owner bestehen (kein Doppel-Worker); der nächste
        Zyklus versucht es erneut.
        """
        try:
            result = await asyncio.to_thread(monitor_manager.stop_tracking, uname)
        except Exception as exc:
            logger.error("Worker-Stopp für @%s fehlgeschlagen – Lease bleibt bestehen: %s", uname, exc)
            return
        if not self._stopped_from_result(result):
            logger.warning(
                "Worker für @%s lebt nach dem Stopp-Timeout (15s) noch – "
                "Lease und DB-Owner bleiben bestehen (Retry im nächsten Zyklus).",
                uname,
            )
            return
        await self._release_db_owner(uname)
        try:
            await self.bus.release_lease(f"{PREFIX_LEASE}{uname}", self.instance_id)
        except Exception as exc:
            logger.warning("Lease-Freigabe für @%s fehlgeschlagen (läuft via TTL aus): %s", uname, exc)
        self._my_leases.discard(uname)
        self._my_lease_streamer_ids.pop(uname, None)

    async def _perform_reconcile(self) -> None:
        if not self._running:
            return

        # 1. Gewünschte Streamer aus DB abfragen
        desired_streamers = await asyncio.to_thread(get_auto_monitor_streamers)
        desired_map = {str(s["username"]).strip().lstrip("@").lower(): s for s in desired_streamers}

        # 2. Worker stoppen, die nicht mehr gewünscht sind. Die Stopps laufen
        #    PARALLEL (jeder joint bis zu 15s auf seinen Worker-Thread); die
        #    Lease-Renews laufen unabhängig davon im _lease_renew_loop – so
        #    kann die TTL nicht während sequenzieller Joins ablaufen (F-10).
        to_stop = [uname for uname in list(self._my_leases) if uname not in desired_map]
        if to_stop:
            for uname in to_stop:
                logger.info("Streamer @%s nicht mehr in DB aktiv -> stoppe Worker", uname)
            await asyncio.gather(
                *(self._stop_worker_and_release(uname) for uname in to_stop),
                return_exceptions=True,
            )

        # 3. Aktive Ingest-Instanzen ermitteln für Fair-Sharing
        hb_keys = await self.bus.scan_keys(f"{PREFIX_HEARTBEAT_INGEST}*")
        active_instances = max(1, len(hb_keys))
        fair_share = math.ceil(len(desired_map) / active_instances) if desired_map else 0

        # 4. Freie Streamer übernehmen (bis zum fairen Anteil)
        for uname, s_info in desired_map.items():
            if uname in self._my_leases:
                # Prüfen, ob lokaler Worker noch lebt
                if not monitor_manager.is_tracking(uname):
                    streamer_id = int(s_info["id"])
                    # F-10: DB-Owner vor dem (Neu-)Start verifizieren/erneuern
                    # (Claim unter SELECT ... FOR UPDATE). Bei Claim-Fehler
                    # wird NICHT gestartet; die Lease bleibt für den Retry im
                    # nächsten Zyklus bestehen.
                    try:
                        claimed = await asyncio.to_thread(
                            claim_streamer_lease, streamer_id, self.instance_id
                        )
                    except Exception as exc:
                        logger.error(
                            "DB-Lease-Claim (Restart) für @%s fehlgeschlagen – Start ausgelassen: %s",
                            uname,
                            exc,
                        )
                        claimed = False
                    if not claimed:
                        continue
                    self._my_lease_streamer_ids[uname] = streamer_id
                    await asyncio.to_thread(
                        monitor_manager.start_tracking,
                        streamer_id,
                        uname,
                        auto_reconnect=True,
                        lease_owner=self.instance_id,
                    )
                continue

            if len(self._my_leases) >= fair_share:
                # Kapazitätsgrenze für diesen Worker erreicht
                continue

            lease_key = f"{PREFIX_LEASE}{uname}"
            acquired = await self.bus.acquire_lease(lease_key, self.instance_id, ttl=LEASE_TTL_SECONDS)
            if not acquired:
                continue
            streamer_id = int(s_info["id"])
            # F-10: Nach dem Redis-Acquire ZUERST die DB-Owner-ID claimen
            # (SELECT ... FOR UPDATE, shared/db/leases.py). Erst nach
            # erfolgreichem Claim darf der Worker starten – sonst liefe er
            # ohne gültiges Fencing-Token. Bei Fehler/False wird die
            # Redis-Lease sofort wieder freigegeben und NICHT gestartet.
            try:
                claimed = await asyncio.to_thread(
                    claim_streamer_lease, streamer_id, self.instance_id
                )
            except Exception as exc:
                logger.error(
                    "DB-Lease-Claim für @%s fehlgeschlagen – gebe Redis-Lease frei, Start entfällt: %s",
                    uname,
                    exc,
                )
                claimed = False
            if not claimed:
                try:
                    await self.bus.release_lease(lease_key, self.instance_id)
                except Exception as exc:
                    logger.warning(
                        "Redis-Lease-Freigabe nach fehlgeschlagenem Claim für @%s fehlgeschlagen (läuft via TTL aus): %s",
                        uname,
                        exc,
                    )
                continue
            logger.info(
                "Lease für @%s erhalten + DB-Owner geclaimt -> starte Worker auf %s",
                uname,
                self.instance_id,
            )
            self._my_leases.add(uname)
            self._my_lease_streamer_ids[uname] = streamer_id
            await asyncio.to_thread(
                monitor_manager.start_tracking,
                streamer_id,
                uname,
                auto_reconnect=True,
                lease_owner=self.instance_id,
            )

    async def _telemetry_push_loop(self) -> None:
        """Pushed alle 5 Sekunden aktuelle Snapshots aller überwachten Streamer per Pipeline nach Redis."""
        while self._running:
            try:
                items: Dict[str, str] = {}
                for uname in list(self._my_leases):
                    snap = monitor_manager.get_worker_diagnostics(uname)
                    if snap:
                        items[f"{PREFIX_DIAG_WORKER}{uname}"] = json.dumps(snap, default=str)
                if items:
                    await self.bus.set_kv_many(items, ttl=20)
            except Exception as exc:
                logger.debug("Fehler beim Pushen der Worker-Telemetrie: %s", exc)
            await asyncio.sleep(5.0)
