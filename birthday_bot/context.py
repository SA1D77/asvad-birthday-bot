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
    PrefsRepo,
)
from .services.backup import BackupService
from .services.delivery import DeliveryService
from .services.employee_reset import EmployeeResetService
from .services.gemini import GeminiClient
from .services.greetings import GreetingComposer
from .services.importer import ImportService
from .services.notifier import Notifier
from .services.scheduler import Scheduler
from .services.settings import SettingsService
from .services.telegram_gateway import TelegramGateway
from .services.telegram_retry import ApiHealth


@dataclass
class AppContext:
    config: Config
    clock: Clock
    db: Database
    gateway: TelegramGateway
    settings: SettingsService
    employees: EmployeeRepo
    admins: AdminRepo
    prefs: PrefsRepo
    deliveries: DeliveryRepo
    batches: ImportBatchRepo
    audit: AuditRepo
    images: ImageRepo
    backups: BackupService
    importer: ImportService
    reset: EmployeeResetService
    gemini: GeminiClient
    composer: GreetingComposer
    notifier: Notifier
    delivery: DeliveryService
    scheduler: Scheduler
    api_health: ApiHealth = field(default_factory=ApiHealth)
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
    api_health: ApiHealth | None = None,
) -> AppContext:
    clock = clock or Clock()
    tz = config.tz
    settings = SettingsService(db, clock, config)
    employees = EmployeeRepo(db, clock)
    admins = AdminRepo(db, clock)
    prefs = PrefsRepo(db)
    deliveries = DeliveryRepo(db, clock)
    batches = ImportBatchRepo(db, clock)
    audit = AuditRepo(db, clock)
    images = ImageRepo(db, clock)
    backups = BackupService(db, config.backup_dir, clock, config.timezone_name)
    importer = ImportService(db, clock, employees, batches, audit, backups, config.max_upload_bytes)
    gemini = gemini or GeminiClient(
        config.gemini_api_key, config.gemini_model, config.gemini_timeout_seconds, config.gemini_max_retries
    )
    composer = GreetingComposer(gemini, settings, config.company_name)
    notifier = Notifier(gateway, config.owner_ids, admins, prefs)
    delivery = DeliveryService(
        db, clock, tz, settings, employees, deliveries, images, audit, composer, gateway, notifier
    )
    reset = EmployeeResetService(db, clock, settings, employees, audit, backups, importer, delivery.lock)
    scheduler = Scheduler(clock, tz, delivery, backups, settings, employees, notifier, config.heartbeat_path)
    return AppContext(
        config=config,
        clock=clock,
        db=db,
        gateway=gateway,
        settings=settings,
        employees=employees,
        admins=admins,
        prefs=prefs,
        deliveries=deliveries,
        batches=batches,
        audit=audit,
        images=images,
        backups=backups,
        importer=importer,
        reset=reset,
        gemini=gemini,
        composer=composer,
        notifier=notifier,
        delivery=delivery,
        scheduler=scheduler,
        api_health=api_health or ApiHealth(),
    )
