"""Composizione dei servizi e scheduler periodico."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Callable

from .archive import ArchiveService
from .banger_votes import BangerVoteService
from .config import Settings
from .db import Database
from .gateway import Gateway
from .manual_polls import ManualPollService
from .models import GatewayError
from .monthly import MonthlyService
from .preview_cache import PreviewCache
from .processor import UpdateProcessor
from .retention import RetentionService
from .tournament import TournamentService

logger = logging.getLogger(__name__)

RETENTION_INTERVAL = timedelta(hours=24)


def make_notify_admins(gateway: Gateway, settings: Settings):
    async def notify_admins(text: str) -> None:
        message = f"⚠️ {text}"
        sent = False
        for admin_id in settings.admin_user_ids:
            try:
                await gateway.send_message(admin_id, message)
                sent = True
            except GatewayError as exc:
                logger.warning(
                    "Notifica amministratore non inviata: codice=%s", exc.code
                )
        if not sent:
            try:
                await gateway.send_message(settings.private_channel_id, message)
            except GatewayError as exc:
                logger.warning("Notifica canale non inviata: codice=%s", exc.code)

    return notify_admins


class BotRuntime:
    """Contiene i servizi e il ciclo periodico (archivio, job, retention)."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        gateway: Gateway,
        clock: Callable[[], datetime],
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.clock = clock
        self.notify_admins = make_notify_admins(gateway, settings)
        self.preview_cache = PreviewCache()
        self.archive = ArchiveService(
            settings, db, gateway, clock, self.preview_cache
        )
        self.monthly = MonthlyService(
            settings, db, gateway, clock, self.notify_admins
        )
        self.tournament = TournamentService(
            settings, db, gateway, self.archive, clock, self.notify_admins
        )
        self.banger_votes = BangerVoteService(
            settings, db, gateway, clock, self.notify_admins
        )
        self.manual_polls = ManualPollService(
            settings, db, gateway, clock, self.notify_admins, self.preview_cache
        )
        self.retention = RetentionService(settings, db)
        self.processor = UpdateProcessor(
            settings,
            db,
            gateway,
            self.archive,
            clock,
            monthly=self.monthly,
            tournament=self.tournament,
            manual_polls=self.manual_polls,
            banger_votes=self.banger_votes,
        )
        self._tick_lock = asyncio.Lock()
        self._last_cleanup: datetime | None = None
        self._task: asyncio.Task | None = None

    async def tick(self, now: datetime | None = None) -> None:
        now = now or self.clock()
        async with self._tick_lock:
            steps = (
                ("archivio", self.archive.archive_pending(20)),
                ("voti_banger", self.banger_votes.tick(now)),
                ("sondaggi_manuali", self.manual_polls.tick(now)),
                ("mensile", self.monthly.tick(now)),
                ("torneo", self.tournament.tick(now)),
            )
            for name, coroutine in steps:
                try:
                    await coroutine
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "Errore scheduler (%s): %s", name, type(exc).__name__
                    )
            if (
                self._last_cleanup is None
                or now - self._last_cleanup >= RETENTION_INTERVAL
            ):
                try:
                    await asyncio.to_thread(self.retention.cleanup, now)
                    self._last_cleanup = now
                except Exception as exc:  # noqa: BLE001
                    logger.error("Errore retention: %s", type(exc).__name__)

    async def recover_startup(self) -> None:
        self.archive.recover_inflight()
        enqueued = self.archive.enqueue_reached_thresholds(
            self.settings.auto_forward_reactions
        )
        if enqueued:
            logger.info(
                "Messaggi già oltre soglia messi in coda all'avvio: %s", enqueued
            )
        await self.tick()

    async def _run_loop(self, stop_event: asyncio.Event) -> None:
        interval = self.settings.scheduler_interval_seconds
        while not stop_event.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001
                logger.error("Errore ciclo scheduler: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def start_background(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop(self._stop_event))

    async def shutdown(self) -> None:
        if self._task is not None:
            self._stop_event.set()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
