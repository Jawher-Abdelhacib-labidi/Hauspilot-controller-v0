"""Build the production Runtime from Settings (imports the framework-dependent pieces)."""
from __future__ import annotations

from datetime import timedelta

from .cloud.sync import SyncSettings
from .config import Settings
from .runtime import Runtime, RuntimeConfig


def build_runtime(settings: Settings) -> Runtime:
    from .persistence.sqlalchemy_store import SqlAlchemyStore

    store = SqlAlchemyStore(settings.database_url, wal=settings.sqlite_wal)
    adapters = []
    if settings.ha_base_url and settings.ha_token:
        from .integrations.home_assistant.adapter import HomeAssistantAdapter
        from .integrations.home_assistant.client import HomeAssistantClient

        client = HomeAssistantClient(settings.ha_base_url, settings.ha_token.get_secret_value())
        adapters.append(HomeAssistantAdapter(client))
    cloud = None
    if settings.cloud_base_url:
        from .cloud.httpx_transport import HttpxCloudTransport

        credential = settings.cloud_credential.get_secret_value() if settings.cloud_credential else None
        cloud = HttpxCloudTransport(
            settings.cloud_base_url, credential, controller_id=settings.controller_id,
            timeout=settings.cloud_http_timeout_seconds,
        )
    config = RuntimeConfig(
        controller_id=settings.controller_id,
        command_dispatch_timeout=settings.command_dispatch_timeout_seconds,
        command_confirm_timeout=settings.command_confirm_timeout_seconds,
        siren_max_attempts=settings.siren_max_attempts,
        enable_simulator=settings.simulator_enabled,
        sync=SyncSettings(
            batch_size=settings.cloud_batch_size,
            interval=settings.cloud_sync_interval_seconds,
            backoff_base=settings.cloud_backoff_base_seconds,
            backoff_max=settings.cloud_backoff_max_seconds,
            retention=timedelta(hours=settings.outbox_retention_hours),
            poll_commands=settings.cloud_command_poll,
        ),
    )
    return Runtime(store, config, adapters=adapters, cloud=cloud)
