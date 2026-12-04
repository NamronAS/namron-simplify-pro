"""
Varsler fra automasjoner (`push_notification`-handlingen).

Flyt (lokal-first - sky er aldri nødvendig for at varselet registreres):

    HA-automasjon --(event: simplify_notification)--> NotificationListener
        -> state_store.add_notification   (lokal logg, grunnlaget for meldingssenteret)
        -> strukturert logg med correlation_id = varsel-id
        -> CloudConnector.publish_event("push_notification")   (stub nå; blir ekte push i skyfasen)

Kompilatoren (`automation_compiler._compile_push_notification_action`) legger `system_id` og
`automation_id` i hendelsen, så lytteren trenger ikke slå opp hvem som sendte den.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, AsyncIterator, Callable

from app import ha_client
from app.automation_compiler import NOTIFICATION_EVENT_TYPE
from app.cloud_connector import CloudConnector, cloud_connector
from app.state_store import GatewayStateStore

logger = logging.getLogger("notifications")

# Samme system som resten av gatewayen bruker når hendelsen mangler system_id (f.eks. en
# automasjon kompilert før system_id ble lagt i hendelsen).
_DEFAULT_SYSTEM_ID = "system-primary"


async def handle_notification_event(
    event: dict[str, Any],
    store: GatewayStateStore,
    connector: CloudConnector,
    installation_id: str,
) -> dict[str, Any] | None:
    """Behandler én `simplify_notification`-hendelse. Returnerer det lagrede varselet, eller
    `None` hvis hendelsen er tom (ingen tittel og ingen tekst). Kaster aldri videre for en
    feil i sky-leddet - varselet er allerede lagret lokalt."""
    data = event.get("data") or {}
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    if not title and not body:
        logger.warning("Ignorerer tomt varsel fra HA: %s", data)
        return None

    system_id = str(data.get("system_id") or _DEFAULT_SYSTEM_ID)
    automation_id = data.get("automation_id") or None
    automation_name = None
    if automation_id:
        automation = store.get_automation(system_id, automation_id)
        automation_name = automation["name"] if automation else None

    notification_id = f"ntf_{uuid.uuid4().hex[:12]}"
    notification = store.add_notification(
        notification_id,
        system_id,
        title=title,
        body=body,
        automation_id=automation_id,
        automation_name=automation_name,
    )
    logger.info(
        "Varsel fra automasjon %s: %s",
        automation_id,
        title,
        extra={"correlation_id": notification_id, "event_type": "push_notification"},
    )
    try:
        await connector.publish_event(
            installation_id,
            "push_notification",
            {"system_id": system_id, **notification},
        )
    except Exception:  # noqa: BLE001 - sky-feil skal aldri miste et lokalt lagret varsel
        logger.exception("Klarte ikke sende varsel %s videre til skyen", notification_id)
    return notification


class NotificationListener:
    """Holder et `subscribe_events`-abonnement mot HA åpent i bakgrunnen og kobler til på nytt
    (med økende ventetid, maks 60 s) når HA restartes eller forbindelsen faller."""

    def __init__(
        self,
        store: GatewayStateStore,
        installation_id: str,
        connector: CloudConnector = cloud_connector,
        subscribe: Callable[[str], AsyncIterator[dict[str, Any]]] = ha_client.subscribe_events,
    ) -> None:
        self._store = store
        self._installation_id = installation_id
        self._connector = connector
        self._subscribe = subscribe
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="notification-listener")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        backoff = 2.0
        while True:
            try:
                async for event in self._subscribe(NOTIFICATION_EVENT_TYPE):
                    backoff = 2.0
                    await handle_notification_event(event, self._store, self._connector, self._installation_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - lytteren skal overleve HA-restart
                logger.warning("Varsel-lytter mistet HA (%s) - prøver igjen om %.0f s", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
