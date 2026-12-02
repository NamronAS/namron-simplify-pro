"""
Zigbee-paring fra appen («Legg til enhet»).

Gatewayen bruker ZHA sin egen paringsmekanisme - WebSocket-kommandoen `zha/devices/permit`,
samme kall som HA-frontendens «Legg til enhet» - og oversetter ZHA sine hendelser til en enkel
paringsøkt appen kan polle. Ingen egen Zigbee-logikk og ingen HA-interne Python-objekter
(arkitekturprinsipp 3, «Vanilla HA»).

Flyt:
  1. `start()` åpner WebSocket-en mot HA (via `ha_client.zha_permit_events`) i en bakgrunnstask
     og venter til HA bekrefter at koordinatoren har åpnet for join. Feil her (ZHA ikke satt
     opp, HA nede) går rett tilbake til appen som HTTP-feil.
  2. Bakgrunnstasken samler ZHA-hendelser per enhet (IEEE) mens join-vinduet er åpent:
        device_joined            -> status "joined"      (enheten er med i nettverket)
        raw_device_initialized   -> status "identified"  (produsent/modell lest)
        device_fully_initialized -> status "ready"       (entiteter opprettet, `device_id` satt)
  3. Når join-vinduet går ut, lytter tasken videre i en kort «grace»-periode så lenge noen
     enheter fortsatt er under intervju (Zigbee-intervju kan ta 10-60 s, særlig for
     batteridrevne enheter), og lukker deretter.
  4. `stop()` avbryter økten og lukker join-vinduet på radioen umiddelbart (`zha.permit` med
     `duration: 0`) - å lukke WebSocket-en alene lukker IKKE vinduet.

Én økt om gangen per gateway: det finnes én koordinator, og join-vinduet er nettverksglobalt.
Økten lever kun i minnet - en gateway-restart avbryter den (join-vinduet lukker seg selv på
radioen når `duration` går ut).
"""
import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import app.ha_client as ha

logger = logging.getLogger("zigbee_pairing")

DEFAULT_DURATION_SECONDS = 120
MAX_DURATION_SECONDS = 254  # ZHA/zigpy sin øvre grense for `permit`
DEFAULT_GRACE_SECONDS = 90
DEFAULT_START_TIMEOUT_SECONDS = 10

_ACTIVE_STATES = {"opening", "open", "finishing"}
_STATUS_RANK = {"joined": 1, "identified": 2, "ready": 3}

EventSource = Callable[[float], AsyncIterator[dict[str, Any]]]
Closer = Callable[[], Awaitable[None]]


class ZigbeePairingError(Exception):
    """Feil som skal ut til appen - `status_code`/`detail` mappes rett til `HTTPException`."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _Session:
    def __init__(self, duration: float, started_by: str, known_device_ids: set[str]) -> None:
        self.id = uuid4().hex
        self.duration = duration
        self.started_by = started_by
        self.known_device_ids = known_device_ids
        self.state = "opening"
        self.error: str | None = None
        self.started_at = datetime.now(UTC)
        self.permit_expires_at: datetime | None = None
        self.permit_deadline: float | None = None  # monotonic
        self.last_progress: float = time.monotonic()
        self.devices: dict[str, dict[str, Any]] = {}  # ieee -> device
        # Reparer/erstatt (device_replacement.py): {type, device_id, status, ...} - se main.py
        self.purpose: dict[str, Any] | None = None
        self.changed = asyncio.Event()  # vekker kontrolløkka i `_run` når fristen kan ha endret seg


def _effective_state(session: _Session) -> str:
    """`open` etter at join-vinduet har gått ut betyr at økten venter på enheter som fortsatt
    intervjues - det rapporteres som `finishing`, uavhengig av når kontrolløkka sist våknet."""
    if (
        session.state == "open"
        and session.permit_deadline is not None
        and time.monotonic() >= session.permit_deadline
    ):
        return "finishing"
    return session.state


class ZigbeePairingManager:
    def __init__(
        self,
        event_source: EventSource | None = None,
        closer: Closer | None = None,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        start_timeout: float = DEFAULT_START_TIMEOUT_SECONDS,
    ) -> None:
        # Injiserbare for tester - standard er de ekte HA-kallene.
        self._event_source: EventSource = event_source or ha.zha_permit_events
        self._closer: Closer = closer or ha.close_zha_permit
        self._grace_seconds = grace_seconds
        self._start_timeout = start_timeout
        self._session: _Session | None = None
        self._task: asyncio.Task | None = None
        # Kalles (som bakgrunnstask) når en enhet er ferdig intervjuet, med HA device_id og om
        # enheten var kjent fra før (rejoin) - brukes til forhåndsbinding av brytere mens de
        # fortsatt er våkne (switch_bindings.py) og til reparer/erstatt (device_replacement.py).
        self.on_device_ready: Callable[[str, bool], Awaitable[None]] | None = None
        self._hook_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    # Offentlig API (brukt av main.py)
    # ------------------------------------------------------------------

    async def start(
        self,
        duration: float,
        started_by: str,
        known_device_ids: set[str] | None = None,
        purpose: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Åpner nettverket for join. Idempotent mens vinduet er åpent: et nytt kall returnerer
        den pågående økten (appen kan trygt kalle igjen etter f.eks. en reconnect). `purpose`
        (reparer/erstatt) settes også på en økt som allerede er åpen - siste kall vinner."""
        current = self._session
        if current is not None and _effective_state(current) in {"opening", "open"} and self._task and not self._task.done():
            if purpose is not None:
                current.purpose = dict(purpose)
            return self.snapshot() or {}

        # Avslutt en evt. «finishing»-økt - den nye økten fanger opp `device_fully_initialized`
        # for enheter som fortsatt intervjues, så de dukker opp i den nye økten i stedet.
        await self._cancel_task()

        session = _Session(duration, started_by, known_device_ids or set())
        session.purpose = dict(purpose) if purpose is not None else None
        self._session = session
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run(session, ready), name=f"zigbee-pairing-{session.id}")
        logger.info(
            "Zigbee-paring startet [session=%s, by=%s, duration=%ss]", session.id, started_by, duration
        )

        try:
            await asyncio.wait_for(asyncio.shield(ready), timeout=self._start_timeout)
        except TimeoutError:
            await self._cancel_task()
            session.state = "failed"
            session.error = "Timed out waiting for the Zigbee coordinator"
            raise ZigbeePairingError(504, "Zigbee-koordinatoren svarte ikke - prøv igjen")
        except ha.HACommandError as exc:
            session.state = "failed"
            session.error = str(exc)
            if exc.code == "unknown_command":
                raise ZigbeePairingError(503, "Zigbee (ZHA) er ikke satt opp på dette systemet")
            raise ZigbeePairingError(502, f"HA avviste paring: {exc}")
        except Exception as exc:
            session.state = "failed"
            session.error = str(exc)
            raise ZigbeePairingError(502, f"HA utilgjengelig: {exc}")
        return self.snapshot() or {}

    async def stop(self) -> dict[str, Any] | None:
        """Avbryter økten og lukker join-vinduet på radioen. Trygt å kalle uten aktiv økt."""
        session = self._session
        if session is None:
            return None
        permit_was_open = _effective_state(session) in {"opening", "open"}
        await self._cancel_task()
        if session.state in _ACTIVE_STATES:
            session.state = "closed"
        if permit_was_open:
            await self._close_permit(session)
        logger.info("Zigbee-paring stoppet av bruker [session=%s]", session.id)
        return self.snapshot()

    def snapshot(self) -> dict[str, Any] | None:
        """Appens visning av gjeldende (eller siste) økt, `None` hvis ingen økt er startet."""
        session = self._session
        if session is None:
            return None
        state = _effective_state(session)
        remaining = 0
        if state == "open" and session.permit_deadline is not None:
            remaining = max(0, round(session.permit_deadline - time.monotonic()))
        return {
            "id": session.id,
            "state": state,
            "started_at": session.started_at.isoformat(),
            "permit_expires_at": session.permit_expires_at.isoformat() if session.permit_expires_at else None,
            "remaining_seconds": remaining,
            "error": session.error,
            "devices": [dict(device) for device in session.devices.values()],
            "purpose": dict(session.purpose) if session.purpose is not None else None,
        }

    @property
    def purpose(self) -> dict[str, Any] | None:
        session = self._session
        return session.purpose if session is not None else None

    def update_purpose(self, **fields: Any) -> None:
        session = self._session
        if session is not None and session.purpose is not None:
            session.purpose.update(fields)

    # ------------------------------------------------------------------
    # Bakgrunnstask
    # ------------------------------------------------------------------

    async def _run(self, session: _Session, ready: asyncio.Future[None]) -> None:
        pump = asyncio.create_task(self._pump(session, ready))
        try:
            while not pump.done():
                remaining = self._listen_deadline(session) - time.monotonic()
                if remaining <= 0:
                    break
                session.changed.clear()
                waiter = asyncio.create_task(session.changed.wait())
                try:
                    await asyncio.wait({pump, waiter}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiter.cancel()
        finally:
            if not pump.done():
                pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # feil er allerede registrert i `_pump`
                logger.debug("Paringspumpe avsluttet med feil [session=%s]: %s", session.id, exc)

        if session.state == "open":
            if pump.done() and not pump.cancelled() and session.permit_deadline and time.monotonic() < session.permit_deadline:
                # WebSocket-en mot HA døde mens vinduet var åpent (f.eks. HA-restart).
                session.state = "failed"
                session.error = "Lost connection to Home Assistant during pairing"
                await self._close_permit(session)
                logger.warning("Zigbee-paring mistet forbindelsen til HA [session=%s]", session.id)
            else:
                session.state = "closed"
                logger.info(
                    "Zigbee-paring avsluttet [session=%s, devices=%s]",
                    session.id,
                    {ieee: d["status"] for ieee, d in session.devices.items()},
                )

    async def _pump(self, session: _Session, ready: asyncio.Future[None]) -> None:
        events = self._event_source(session.duration)
        try:
            async for event in events:
                if event.get("type") == "permit_started":
                    now = time.monotonic()
                    session.state = "open"
                    session.permit_deadline = now + session.duration
                    session.permit_expires_at = datetime.now(UTC) + timedelta(seconds=session.duration)
                    session.last_progress = now
                    if not ready.done():
                        ready.set_result(None)
                else:
                    self._handle_event(session, event)
                session.changed.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                logger.error("Zigbee-paring: feil fra HA [session=%s]: %s", session.id, exc)
            raise
        finally:
            if not ready.done():
                ready.set_exception(RuntimeError("HA closed the pairing connection before it started"))
            aclose = getattr(events, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    pass

    def _listen_deadline(self, session: _Session) -> float:
        if session.permit_deadline is None:
            # Før HA har bekreftet: `start()` sin timeout styrer, ikke denne.
            return time.monotonic() + self._start_timeout + 1
        pending = any(d["status"] != "ready" for d in session.devices.values())
        if not pending:
            return session.permit_deadline
        return max(session.permit_deadline, session.last_progress + self._grace_seconds)

    def _handle_event(self, session: _Session, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        info = event.get("device_info") or {}
        ieee = info.get("ieee")
        if not ieee:
            return

        if event_type == "device_removed":
            session.devices.pop(ieee, None)
            return

        status = {
            "device_joined": "joined",
            "raw_device_initialized": "identified",
            "device_fully_initialized": "ready",
        }.get(event_type)
        if status is None:
            return

        device = session.devices.setdefault(
            ieee,
            {
                "ieee": ieee,
                "manufacturer": None,
                "model": None,
                "status": status,
                "device_id": None,
                "already_known": False,
            },
        )
        # Hendelser kan komme ute av rekkefølge ved re-join - status går aldri bakover.
        if _STATUS_RANK[status] >= _STATUS_RANK[device["status"]]:
            device["status"] = status
        for key in ("manufacturer", "model"):
            value = info.get(key)
            if value and not str(value).startswith("unk_"):
                device[key] = value
        if event_type == "device_fully_initialized" and info.get("device_reg_id"):
            device["device_id"] = info["device_reg_id"]
            device["already_known"] = info["device_reg_id"] in session.known_device_ids
            self._run_ready_hook(info["device_reg_id"], device["already_known"])

        session.last_progress = time.monotonic()
        logger.info(
            "Zigbee-paring: %s [session=%s, ieee=%s, model=%s]",
            event_type,
            session.id,
            ieee,
            device["model"],
        )

    def _run_ready_hook(self, device_id: str, already_known: bool) -> None:
        hook = self.on_device_ready
        if hook is None:
            return

        async def _run() -> None:
            try:
                await hook(device_id, already_known)
            except Exception as exc:  # best-effort, skal aldri stoppe paringen
                logger.warning("on_device_ready feilet [device=%s]: %s", device_id, exc)

        task = asyncio.get_running_loop().create_task(_run())
        self._hook_tasks.add(task)
        task.add_done_callback(self._hook_tasks.discard)

    async def _cancel_task(self) -> None:
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def _close_permit(self, session: _Session) -> None:
        try:
            await self._closer()
        except Exception as exc:
            # Best-effort: vinduet lukker seg uansett på radioen når `duration` går ut.
            logger.warning("Klarte ikke å lukke Zigbee join-vindu [session=%s]: %s", session.id, exc)


pairing_manager = ZigbeePairingManager()
