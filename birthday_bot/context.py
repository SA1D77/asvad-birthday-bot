"""Composition root: wires repositories and services together."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .clock import Clock
from .config import Config
from .db import Database
from .models import Role
from .repositories import (
    AdminRepo,
    AuditRepo,
    DeliveryRepo,
    EmployeeRepo,
    ImageRepo,
    ImportBatchRepo,
    LinkRepo,
    PrefsRepo,
)
from .services.backup import BackupService
from .services.delivery import DeliveryService
from .services.gemini import GeminiClient
from .services.greetings import GreetingComposer
from .services.importer import ImportService
from .services.linking import LinkingService
from .services.notifier import Notifier
from .services.scheduler import Scheduler
from .services.settings import SettingsService
from .services.telegram_gateway import TelegramGateway


@dataclass
class AppContext:
    config: Config
    clock: Clock
    db: Database
    gateway: TelegramGateway
    settings: SettingsService
    employees: EmployeeRepo
    links: LinkRepo
    admins: AdminRepo
    prefs: PrefsRepo
    deliveries: DeliveryRepo
    batches: ImportBatchRepo
    audit: AuditRepo
    images: ImageRepo
    backups: BackupService
    importer: ImportService
    linking: LinkingService
    gemini: GeminiClient
    composer: GreetingComposer
    notifier: Notifier
    delivery: DeliveryService
    scheduler: Scheduler
    bot_username: str = ""
    started_monotonic: float = field(default_factory=time.monotonic)

    def role(self, user_id: int | None) -> Role:
        """Deny by default: unknown users get Role.NONE."""
        if user_id is None or user_id <= 0:
            return Role.NONE
        if user_id in self.config.owner_ids:
            return Role.OWNER
        if self.admins.is_admin(user_id):
            return Role.ADMIN
        if self.links.by_user(user_id) is not None:
            return Role.EMPLOYEE
        return Role.NONE

    def language(self, user_id: int | None) -> str:
        if user_id is None:
            return "ru"
        return self.prefs.language(user_id) or "ru"


def build_context(
    config: Config,
    db: Database,
    gateway: TelegramGateway,
    clock: Clock | None = None,
    gemini: GeminiClient | None = None,
) -> AppContext:
    clock = clock or Clock()
    tz = config.tz
    settings = SettingsService(db, clock, config)
    employees = EmployeeRepo(db, clock)
    links = LinkRepo(db, clock)
    admins = AdminRepo(db, clock)
    prefs = PrefsRepo(db)
    deliveries = DeliveryRepo(db, clock)
    batches = ImportBatchRepo(db, clock)
    audit = AuditRepo(db, clock)
    images = ImageRepo(db, clock)
    backups = BackupService(db, config.backup_dir, clock, config.timezone_name)
    importer = ImportService(db, clock, employees, batches, audit, backups, config.max_upload_bytes)
    linking = LinkingService(
        db,
        clock,
        employees,
        links,
        audit,
        settings,
        gateway,
        config.registration_code_ttl_hours,
        pepper=config.bot_token,
    )
    gemini = gemini or GeminiClient(
        config.gemini_api_key, config.gemini_model, config.gemini_timeout_seconds, config.gemini_max_retries
    )
    composer = GreetingComposer(gemini, settings, config.company_name)
    notifier = Notifier(gateway, config.owner_ids, admins, prefs)
    delivery = DeliveryService(
        db, clock, tz, settings, employees, links, deliveries, images, audit, composer, gateway, notifier
    )
    scheduler = Scheduler(clock, tz, delivery, backups, settings, employees, linking, notifier, config.heartbeat_path)
    return AppContext(
        config=config,
        clock=clock,
        db=db,
        gateway=gateway,
        settings=settings,
        employees=employees,
        links=links,
        admins=admins,
        prefs=prefs,
        deliveries=deliveries,
        batches=batches,
        audit=audit,
        images=images,
        backups=backups,
        importer=importer,
        linking=linking,
        gemini=gemini,
        composer=composer,
        notifier=notifier,
        delivery=delivery,
        scheduler=scheduler,
    )
