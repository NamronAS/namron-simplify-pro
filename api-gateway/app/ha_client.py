"""
Klient mot Home Assistant sitt REST- og WebSocket-API.
API Gateway er eneste lag som bruker denne direkte –
Flutter-appen ser aldri HA-interne ID-er eller token.

- REST brukes for states og services (veldokumentert, stabilt).
- WebSocket brukes for enhets- og romregister (ikke tilgjengelig via REST).
"""
import json
import logging
import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import httpx
import websockets

from app.capabilities import build_capabilities, infer_device_class, primary_entities
from app.device_settings import build_settings, sync_error_for, wake_hint_for

logger = logging.getLogger("ha_client")

_HA_BASE_URL = os.environ.get("HA_BASE_URL", "http://homeassistant:8123")
_HA_TOKEN = os.environ.get("HA_TOKEN", "")
_WEATHER_ENTITY_ID = os.environ.get("WEATHER_ENTITY_ID", "")
_MODE_ENTITY_ID = os.environ.get("MODE_ENTITY_ID", "input_select.simplify_mode")
_HEADERS = {"Authorization": f"Bearer {_HA_TOKEN}", "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# Intern REST-hjelper
# ---------------------------------------------------------------------------

async def _rest_get(path: str) -> list | dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{_HA_BASE_URL}{path}", headers=_HEADERS)
        resp.raise_for_status()
        return resp.json()


async def _rest_post(path: str, body: dict) -> list | dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(f"{_HA_BASE_URL}{path}", headers=_HEADERS, json=body)
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------------------
# Intern WebSocket-hjelper (én spørring, lukk tilkobling)
# ---------------------------------------------------------------------------

class HACommandError(RuntimeError):
    """Reist når HA selv svarer `success: false` på en WebSocket-kommando (f.eks. et
    registry-kall mot en id som ikke lenger finnes). Kallere som allerede har verifisert at
    id-en finnes (via en fersk liste) bør normalt aldri se denne - den er et sikkerhetsnett,
    ikke den primære 404-kilden main.py baserer seg på.

    `code` er HA sin feilkode (`unknown_command`, `not_found`, `invalid_format`, ...) når HA
    oppga en - f.eks. `unknown_command` for `zha/...`-kommandoer når ZHA ikke er satt opp."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


async def _ws_command(message_type: str, **params: Any) -> Any:
    """
    Kobler til HA WebSocket-API, autentiserer, sender én kommando og returnerer det rå
    `result`-feltet (kan være en liste, dict, streng, eller None avhengig av kommandoen).
    Reiser `HACommandError` hvis HA svarer `success: false`.
    """
    ws_url = _HA_BASE_URL.replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_url}/api/websocket"
    try:
        async with websockets.connect(ws_url, open_timeout=5) as ws:
            await ws.recv()  # auth_required
            await ws.send(json.dumps({"type": "auth", "access_token": _HA_TOKEN}))
            auth_msg = json.loads(await ws.recv())
            if auth_msg.get("type") != "auth_ok":
                raise RuntimeError(f"HA WebSocket-autentisering feilet: {auth_msg}")
            await ws.send(json.dumps({"id": 1, "type": message_type, **params}))
            result_msg = json.loads(await ws.recv())
            if not result_msg.get("success", True):
                error = result_msg.get("error") or {}
                raise HACommandError(str(error), code=error.get("code") if isinstance(error, dict) else None)
            return result_msg.get("result")
    except HACommandError:
        raise
    except Exception as exc:
        logger.error("HA WebSocket-kommando feilet [%s]: %s", message_type, exc)
        raise


async def subscribe_events(event_type: str) -> AsyncIterator[dict[str, Any]]:
    """Abonnerer på én HA-hendelsestype (`subscribe_events`) og gir videre hver hendelse
    (`{"event_type", "data", "time_fired", "context"}`) så lenge kalleren itererer. Kaster når
    tilkoblingen faller - kalleren (f.eks. `notifications.NotificationListener`) kobler til på
    nytt. Å lukke generatoren lukker WebSocket-en, og HA fjerner da abonnementet selv."""
    ws_url = _HA_BASE_URL.replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_url}/api/websocket"
    async with websockets.connect(ws_url, open_timeout=5) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": _HA_TOKEN}))
        auth_msg = json.loads(await ws.recv())
        if auth_msg.get("type") != "auth_ok":
            raise RuntimeError(f"HA WebSocket-autentisering feilet: {auth_msg}")
        await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": event_type}))
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") == "result" and not msg.get("success", True):
                error = msg.get("error") or {}
                raise HACommandError(str(error), code=error.get("code") if isinstance(error, dict) else None)
            if msg.get("type") == "event":
                yield msg.get("event") or {}


async def zha_permit_events(duration: int) -> AsyncIterator[dict[str, Any]]:
    """
    Åpner Zigbee-nettverket for nye enheter via ZHA sin egen WebSocket-kommando
    `zha/devices/permit` (samme kall som HA-frontendens «Legg til enhet»), og gir videre
    ZHA sine paringshendelser så lenge kalleren itererer.

    `zha/devices/permit` er en subscription: HA svarer med `result` når koordinatoren har
    åpnet for join, og sender deretter `event`-meldinger med `{"type": "device_joined" |
    "raw_device_initialized" | "device_fully_initialized" | "log_output" | ..., "device_info":
    {...}}` til tilkoblingen lukkes. Generatoren gir først `{"type": "permit_started"}` når
    `result` kommer, deretter hver hendelse uendret. Å lukke generatoren (eller avbryte
    tasken) lukker WebSocket-en, som får HA til å fjerne lytteren og slå av ZHA sin
    debug-modus - men den lukker IKKE selve join-vinduet på radioen; se `close_zha_permit`.

    Reiser `HACommandError` (typisk `code == "unknown_command"` når ZHA ikke er satt opp).
    """
    ws_url = _HA_BASE_URL.replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_url}/api/websocket"
    async with websockets.connect(ws_url, open_timeout=5) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": _HA_TOKEN}))
        auth_msg = json.loads(await ws.recv())
        if auth_msg.get("type") != "auth_ok":
            raise RuntimeError(f"HA WebSocket-autentisering feilet: {auth_msg}")
        await ws.send(json.dumps({"id": 1, "type": "zha/devices/permit", "duration": duration}))
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") == "result":
                if not msg.get("success", True):
                    error = msg.get("error") or {}
                    raise HACommandError(str(error), code=error.get("code") if isinstance(error, dict) else None)
                yield {"type": "permit_started"}
            elif msg.get("type") == "event":
                yield msg.get("event") or {}


async def close_zha_permit() -> None:
    """Lukker Zigbee-nettverket for join umiddelbart (`zha.permit` med `duration: 0`)."""
    await call_service("zha", "permit", {"duration": 0})


async def _ws_query(message_type: str) -> list:
    """Spør en registerliste (ingen ekstra parametre) - se `_ws_command` for kommandoer som
    tar parametre og/eller kan feile med `success: false` (create/update/delete)."""
    return await _ws_command(message_type) or []


def _is_remote(entities: list[dict[str, Any]]) -> bool:
    """Batteridrevet bryter/fjernkontroll: knappene er hendelser (ZHA device triggers), ikke
    entiteter. Kjennetegn: ingen ukategoriserte entiteter (alt er config/diagnostic), og en
    batterisensor. En ekte sensor har alltid en ukategorisert måleentitet."""
    if any(not entity.get("entity_category") for entity in entities):
        return False
    return any(
        str(entity.get("entity_id") or "").startswith("sensor.")
        and (entity.get("attributes") or {}).get("device_class") == "battery"
        for entity in entities
    )


def _infer_device_type(device: dict[str, Any], entities: list[dict[str, Any]]) -> str:
    """Foreslår en enkel enhetstype basert på HA-metadata og entiteter.

    Rekkefølgen er bevisst: primære, styrbare domener (light/switch/climate/cover/lock/fan)
    prioriteres foran passive, ofte følge-entiteter (sensor/binary_sensor) - en termostat med
    en tilhørende effekt-sensor på samme HA-device skal fortsatt telle som `climate`, ikke
    `sensor`, ellers velger både denne funksjonen og `build_capabilities`/`infer_device_class`
    feil "hoved"-entitet for enheten (så `device.state` og `class` blir feil for enhver enhet
    som har en sensor-entitet ved siden av sin primære domene-entitet - se
    docs/api/capability-model-proposal.md i app-repoet).
    """
    # Før domene-sjekken: en bryter har bare config/diagnostic-entiteter, og fallbacken i
    # `primary_entities` ville ellers gjort den til `sensor` (batteriet).
    if _is_remote(entities):
        return "remote"
    entity_domains = sorted(
        {entity.get("entity_id", "").split(".", 1)[0] for entity in primary_entities(entities) if entity.get("entity_id")}
    )
    if "light" in entity_domains:
        return "light"
    if "switch" in entity_domains:
        return "switch"
    if "climate" in entity_domains:
        return "climate"
    if "cover" in entity_domains:
        return "cover"
    if "lock" in entity_domains:
        return "lock"
    if "fan" in entity_domains:
        return "fan"
    if "sensor" in entity_domains:
        return "sensor"
    if "binary_sensor" in entity_domains:
        return "binary_sensor"
    model = str(device.get("model") or "").lower()
    if "dimmer" in model:
        return "light"
    if "sensor" in model:
        return "sensor"
    if "switch" in model:
        return "switch"
    return "device"


def build_device_payloads(
    device_registry: list[dict[str, Any]],
    entity_registry: list[dict[str, Any]],
    states: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Grupperer HA-entiteter under hver enhet slik at appen får enhet + tilhørende entiteter."""
    state_by_entity: dict[str, dict[str, Any]] = {}
    for state in states or []:
        entity_id = state.get("entity_id")
        if entity_id:
            state_by_entity[entity_id] = state

    entities_by_device: dict[str, list[dict[str, Any]]] = {}
    for entity in entity_registry or []:
        device_id = entity.get("device_id")
        if not device_id:
            continue
        entities_by_device.setdefault(device_id, []).append(entity)

    payload: list[dict[str, Any]] = []
    for device in device_registry or []:
        device_id = device.get("id")
        entities: list[dict[str, Any]] = []
        for entity in sorted(entities_by_device.get(device_id, []), key=lambda item: str(item.get("entity_id", ""))):
            entity_id = entity.get("entity_id")
            if not entity_id:
                continue
            state = state_by_entity.get(entity_id, {})
            attrs = state.get("attributes") or {}
            # Kun felt appen faktisk leser (verifisert mot lib/ i app-repoet, 2026-08-20).
            # `unique_id`, entity-nivå `device_class`, `disabled_by`, `supported_features`,
            # `last_changed`/`last_updated` er rene HA-registerinternas ingen skjerm bruker -
            # den meningsfulle device_class-verdien ligger allerede i `attributes.device_class`.
            entities.append(
                {
                    "entity_id": entity_id,
                    "platform": entity.get("platform"),
                    "original_name": entity.get("original_name"),
                    "state": state.get("state"),
                    "attributes": attrs,
                    "friendly_name": attrs.get("friendly_name") or entity.get("original_name"),
                    # `config`/`diagnostic`/None - skiller innstillings-entiteter fra selve
                    # enheten, se `capabilities.primary_entities`.
                    "entity_category": entity.get("entity_category"),
                    # Til `device_settings.build_settings`: stabil innstillings-id (quirkens
                    # translation_key), brukerens eget navn, og om entiteten er slått av/skjult.
                    "translation_key": entity.get("translation_key"),
                    "name": entity.get("name"),
                    "disabled_by": entity.get("disabled_by"),
                    "hidden_by": entity.get("hidden_by"),
                }
            )

        # Kun HA DeviceRegistry-felt appen faktisk leser (verifisert mot lib/, 2026-08-20) -
        # ikke `dict(device)`, som ville lekket alt HA legger i registeret (config_entries,
        # identifiers, connections, ...) rett gjennom til appen og vokse hver gang HA legger til
        # nye interne felt (skjedde allerede med `config_entries_subentries` mellom HA-versjoner).
        device_payload: dict[str, Any] = {
            "id": device.get("id"),
            "name": device.get("name"),
            "name_by_user": device.get("name_by_user"),
            "manufacturer": device.get("manufacturer"),
            "model": device.get("model"),
            "area_id": device.get("area_id"),
            # The integration a device's entities belong to (`mqtt`/`zha`/`zwave_js`/...) -
            # shown on the app's device settings screen as the device's "protocol". Entities
            # on the same device always share one integration in practice, so the first
            # entity's platform is representative; `None` if there are no entities at all.
            "platform": entities[0]["platform"] if entities else None,
        }
        device_payload["entities"] = entities
        # Internal-only, same treatment as `entities` above (stripped by `_public_device`
        # before the response leaves main.py) - the config entries a device belongs to,
        # needed to attempt `DELETE /systems/{id}/devices/{id}` (see
        # `remove_device_config_entry`). Not otherwise meaningful to the app - HA-internal
        # integration bookkeeping, not something the UI should render.
        device_payload["_config_entries"] = list(device.get("config_entries") or [])
        # Internal-only (stripped by `_public_device`): the device's Zigbee IEEE address if it
        # belongs to ZHA. ZHA doesn't support HA's generic per-config-entry device removal, so
        # `DELETE .../devices/{id}` removes ZHA devices through `zha.remove` instead.
        device_payload["_zha_ieee"] = next(
            (
                identifier[1]
                for identifier in device.get("identifiers") or []
                if len(identifier) == 2 and identifier[0] == "zha"
            ),
            None,
        )
        device_payload["entity_count"] = len(entities)
        device_type = _infer_device_type(device_payload, entities)
        device_payload["device_type"] = device_type

        # App-friendly convenience fields: the frontend can read a single normalized state
        # without reverse-engineering the raw entity list during startup or refresh.
        # `primary_state` is picked from the entity whose domain matches `device_type`
        # (same domain-priority list as `_infer_device_type`) so e.g. a light+climate
        # combo device reports the light's on/off state, not whichever entity sorts
        # first alphabetically.
        primary_state = None
        for entity in primary_entities(entities):
            entity_id = str(entity.get("entity_id") or "")
            if entity_id.split(".", 1)[0] == device_type and entity.get("state") is not None:
                primary_state = entity.get("state")
                break
        if primary_state is None:
            for entity in entities:
                if entity.get("state") is not None:
                    primary_state = entity.get("state")
                    break

        brightness = None
        target_temperature = None
        current_temperature = None
        hvac_mode = None
        power_w = None

        for entity in entities:
            entity_id = str(entity.get("entity_id") or "")
            attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
            if brightness is None and "brightness" in attrs:
                brightness = attrs.get("brightness")
            if target_temperature is None and "temperature" in attrs:
                target_temperature = attrs.get("temperature")
            if current_temperature is None and "current_temperature" in attrs:
                current_temperature = attrs.get("current_temperature")
            if hvac_mode is None and "hvac_mode" in attrs:
                hvac_mode = attrs.get("hvac_mode")
            if power_w is None and entity_id.startswith("sensor.") and attrs.get("device_class") == "power":
                power_w = attrs.get("state") if "state" in attrs else None

        if primary_state is not None:
            device_payload["state"] = primary_state
        if brightness is not None:
            device_payload["brightness"] = brightness
        if target_temperature is not None:
            device_payload["target_temperature"] = target_temperature
        if current_temperature is not None:
            device_payload["current_temperature"] = current_temperature
        if hvac_mode is not None:
            device_payload["hvac_mode"] = hvac_mode
        if power_w is not None:
            device_payload["power_w"] = power_w

        # Capability-basert modell (additiv, se docs/api/capability-model-proposal.md i
        # app-repoet): `class` styrer design i appen, `capabilities`/`capabilities_obj`
        # styrer innhold. Bygges av samme grupperte `entities`-liste som feltene over -
        # ingen av de eldre ad hoc-feltene (`brightness`, `hvac_mode`, ...) fjernes ennå.
        device_payload["class"] = infer_device_class(device_type)
        capability_ids, capabilities_obj = build_capabilities(entities)
        device_payload["capabilities"] = capability_ids
        device_payload["capabilities_obj"] = capabilities_obj
        # Enhetsinnstillinger (config) og driftsinfo (diagnostic), se device_settings.py.
        device_payload["settings"] = build_settings(entities)
        device_payload["wake_hint"] = wake_hint_for(device.get("model"))
        device_payload["sync_error"] = sync_error_for(entities)
        # Bryter med bindingskø i quirken (diagnostikk-sensoren `bindings`): appen viser
        # bryterbildet med kanaler og direkte binding, se switch_bindings.py.
        device_payload["supports_binding"] = bool(device_payload["_zha_ieee"]) and any(
            entity.get("translation_key") == "bindings" for entity in entities
        )

        payload.append(device_payload)

    return payload


# ---------------------------------------------------------------------------
# Offentlige funksjoner (brukes fra main.py)
# ---------------------------------------------------------------------------

async def get_states() -> list:
    """
    Alle entity-tilstander fra HA.
    TODO (ticket 0.6): kartlegg/filtrer entity_id slik at HA-interne ID-er
    ikke eksponeres direkte i responsen til Flutter-appen.
    """
    return await _rest_get("/api/states")


async def get_areas() -> list:
    """Romregisteret fra HA (AreaRegistry via WebSocket-API, ticket 0.7)."""
    return await _ws_query("config/area_registry/list")


async def create_area(name: str, icon: str | None, floor_id: str | None) -> dict:
    """Oppretter et HA-rom (`config/area_registry/create`). HA genererer `area_id` selv
    (slug av `name`) og validerer ikke at `floor_id` faktisk finnes - kalleren (main.py) må
    selv sjekke det på forhånd hvis appens spec krever referanseintegritet HA ikke håndhever.

    NB: `icon`/`floor_id` må utelates helt når de ikke er satt - i motsetning til `update`
    (der `None` betyr "tøm feltet") svarer `create` med `invalid_format` hvis de sendes som
    eksplisitt `null` (verifisert direkte mot en kjørende HA-instans 2026-08-21)."""
    optional: dict[str, Any] = {}
    if icon is not None:
        optional["icon"] = icon
    if floor_id is not None:
        optional["floor_id"] = floor_id
    return await _ws_command("config/area_registry/create", name=name, **optional)


async def update_area(area_id: str, fields: dict[str, Any]) -> dict:
    """Oppdaterer et HA-rom. `fields` sendes rett gjennom som ekstra WS-parametre - kalleren
    avgjør hvilke som er med (kun de som faktisk skal endres)."""
    return await _ws_command("config/area_registry/update", area_id=area_id, **fields)


async def delete_area(area_id: str) -> None:
    """Sletter et HA-rom. Reiser `HACommandError` hvis `area_id` ikke finnes - kalleren
    forventes normalt å ha sjekket det selv på forhånd (se `create_area`)."""
    await _ws_command("config/area_registry/delete", area_id=area_id)


async def get_floors() -> list:
    """Etasjeregisteret fra HA (FloorRegistry via WebSocket-API)."""
    return await _ws_query("config/floor_registry/list")


async def create_floor(name: str, icon: str | None, level: int) -> dict:
    """Oppretter en HA-etasje (`config/floor_registry/create`). `level` gjenbrukes som
    appens visningsrekkefølge (se `_build_floors`/`reorder_system_floors` i main.py) - HA sin
    egen frontend bruker også `level` til å sortere etasjer, så dette er ikke en app-oppfunnet
    betydning av feltet, kun en bevisst gjenbruk av det for å unngå en egen rekkefølge-tabell.

    `icon` utelates helt (ikke sendes som `null`) når den ikke er satt - se `create_area`."""
    optional: dict[str, Any] = {}
    if icon is not None:
        optional["icon"] = icon
    return await _ws_command("config/floor_registry/create", name=name, level=level, **optional)


async def update_floor(floor_id: str, fields: dict[str, Any]) -> dict:
    return await _ws_command("config/floor_registry/update", floor_id=floor_id, **fields)


async def delete_floor(floor_id: str) -> None:
    """Sletter en HA-etasje. NB: HA blokkerer *ikke* sletting av en etasje som fortsatt har
    rom knyttet til seg - den nullstiller i stedet rommenes `floor_id` stille. Det er
    inkonsistent med appens spec (rom skal flyttes/slettes først), så main.py sjekker selv at
    etasjen er tom for rom før dette kalles - ikke stol på at HA håndhever det."""
    await _ws_command("config/floor_registry/delete", floor_id=floor_id)


async def get_devices() -> list:
    """Enhetsregisteret fra HA, grupperet med tilhørende entiteter for app-enkel bruk."""
    device_registry = await _ws_query("config/device_registry/list")
    entity_registry = await _ws_query("config/entity_registry/list")
    states = await get_states()
    return build_device_payloads(device_registry, entity_registry, states)


async def statistics_during_period(
    *,
    start_time: datetime,
    end_time: datetime,
    statistic_ids: list[str],
    period: str,
    types: list[str],
    units: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Recorder-statistikk (`recorder/statistics_during_period`) for Innsikt-fanen, se
    energy_history.py. `period` er `5minute`/`hour`/`day`/`week`/`month`."""
    params: dict[str, Any] = {
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "statistic_ids": statistic_ids,
        "period": period,
        "types": types,
    }
    if units:
        params["units"] = units
    result = await _ws_command("recorder/statistics_during_period", **params)
    return result if isinstance(result, dict) else {}


async def history_during_period(
    *, start_time: datetime, end_time: datetime, entity_ids: list[str]
) -> dict[str, list[dict[str, Any]]] | None:
    """Rå tilstandshistorikk (`history/history_during_period`, komprimert format) for
    Innsikt-loggene, se insights.py. Attributter er med (termostatens settpunkt og
    hvac_action ligger der). Returnerer None hvis `history`-integrasjonen ikke er lastet."""
    try:
        result = await _ws_command(
            "history/history_during_period",
            start_time=start_time.isoformat(),
            end_time=end_time.isoformat(),
            entity_ids=entity_ids,
            include_start_time_state=True,
            significant_changes_only=False,
            minimal_response=False,
            no_attributes=False,
        )
    except HACommandError as exc:
        if exc.code == "unknown_command":
            logger.warning("HA mangler history-integrasjonen - Innsikt får ikke av/på-historikk")
            return None
        raise
    return result if isinstance(result, dict) else {}


async def update_device(device_id: str, fields: dict[str, Any]) -> dict:
    """Oppdaterer en HA-enhet (`config/device_registry/update`) - kalleren avgjør hvilke felt
    som er med. De to appen faktisk skriver til er `name_by_user` (visningsnavn) og `area_id`
    (romtilknytning, `None` fjerner rom-tilknytningen) - samme mønster som `update_area`/
    `update_floor`. Reiser `HACommandError` hvis `device_id` ikke finnes."""
    return await _ws_command("config/device_registry/update", device_id=device_id, **fields)


async def get_entity_registry() -> list:
    """Hele entity-registeret (`config/entity_registry/list`), med `unique_id`. Internt for
    gatewayen (erstatt enhet) - går aldri ut til appen."""
    return await _ws_query("config/entity_registry/list")


async def update_entity(entity_id: str, **fields: Any) -> dict:
    """`config/entity_registry/update`. `new_entity_id` gir entiteten ny entity_id - recorderen
    flytter historikken med, eller (hvis målet allerede har historikk) fortsetter på den.
    Reiser `HACommandError` hvis entity_id-en er i bruk."""
    return await _ws_command("config/entity_registry/update", entity_id=entity_id, **fields) or {}


async def remove_device_config_entry(device_id: str, config_entry_id: str) -> Any:
    """Fjerner én config-entry-tilknytning fra en enhet (`config/device_registry/
    remove_config_entry`) - samme kommando HA sin egen frontend kaller, én gang per
    tilknyttet config-entry, når brukeren trykker "Delete device" der. Når en enhet mister
    sin siste config-entry sletter HA registeret automatisk; en enhet med flere
    config-entries (sjeldent, men mulig) krever ett kall per entry. Enkelte integrasjoner
    avviser fjerning (reiser `HACommandError`) - kalleren (main.py) tolker det som enheten
    ikke kan slettes fra appen, ikke som en uventet feil."""
    return await _ws_command(
        "config/device_registry/remove_config_entry",
        device_id=device_id,
        config_entry_id=config_entry_id,
    )


async def get_zha_device(ieee: str) -> dict:
    """ZHA sin egen info om én enhet (`zha/device`) - bl.a. `active_coordinator`."""
    return await _ws_command("zha/device", ieee=ieee) or {}


async def remove_zha_device(ieee: str) -> None:
    """
    Fjerner en enhet fra Zigbee-nettverket via ZHA (`zha.remove`, samme som «Fjern» i HA sin
    ZHA-enhetsside): zigpy sender ZDO Leave til enheten og sletter den fra nettverksdatabasen,
    og ZHA fjerner den deretter fra HA sitt DeviceRegistry (asynkront, rett etterpå).
    Sendes som `call_service` over WebSocket i stedet for REST, fordi kallet kan bruke
    lengre tid enn REST-klientens 10 s timeout.
    """
    await _ws_command("call_service", domain="zha", service="remove", service_data={"ieee": ieee})


# ---------------------------------------------------------------------------
# Zigbee-grupper og direkte binding (se switch_bindings.py). Bare ZHA sitt offentlige
# WebSocket-API og `zha.set_zigbee_cluster_attribute` - ingen HA-interne objekter.
# ---------------------------------------------------------------------------

async def get_zha_devices() -> list:
    """Alle ZHA-enheter med signatur (endepunkter og clustre) - `zha/devices`."""
    return await _ws_command("zha/devices") or []


async def get_zha_groups() -> list:
    """Alle Zigbee-grupper med medlemmer (`zha/groups`). Medlemmer: `{endpoint_id, device:
    {ieee, device_reg_id, ...}}`. zigpy registrerer et medlem først når enheten har svart
    SUCCESS på Add Group, så listen viser hva enhetene faktisk har lagret."""
    return await _ws_command("zha/groups") or []


async def get_zha_group(group_id: int) -> dict:
    return await _ws_command("zha/group", group_id=group_id) or {}


async def create_zha_group(name: str, members: list[dict[str, Any]] | None = None) -> dict:
    """Ny Zigbee-gruppe (`zha/group/add`). ZHA velger ledig gruppe-ID. `members`:
    `[{ieee, endpoint_id}]`. Navnet må være unikt i ZHA og kan ikke endres senere."""
    params: dict[str, Any] = {"group_name": name}
    if members:
        params["members"] = members
    return await _ws_command("zha/group/add", **params) or {}


async def remove_zha_groups(group_ids: list[int]) -> None:
    """Sletter grupper (`zha/group/remove`) - ZHA sender Remove Group til medlemmene."""
    await _ws_command("zha/group/remove", group_ids=group_ids)


async def add_zha_group_members(group_id: int, members: list[dict[str, Any]]) -> dict:
    return await _ws_command("zha/group/members/add", group_id=group_id, members=members) or {}


async def remove_zha_group_members(group_id: int, members: list[dict[str, Any]]) -> dict:
    return await _ws_command("zha/group/members/remove", group_id=group_id, members=members) or {}


async def set_zha_cluster_attribute(
    ieee: str, endpoint_id: int, cluster_id: int, attribute: int, value: Any
) -> None:
    """Skriver en clusterattributt via `zha.set_zigbee_cluster_attribute` (samme som HA sin
    «Administrer Zigbee-enhet»). Brukes for quirkenes lokale attributter, som aldri går på
    lufta - f.eks. bindingskøen i Namron-bryterne."""
    await _ws_command(
        "call_service",
        domain="zha",
        service="set_zigbee_cluster_attribute",
        service_data={
            "ieee": ieee,
            "endpoint_id": endpoint_id,
            "cluster_id": cluster_id,
            "cluster_type": "in",
            "attribute": attribute,
            "value": value,
        },
    )


async def call_service(domain: str, service: str, service_data: dict) -> list | dict:
    """
    Kall et HA-service, f.eks. `light` / `turn_on`.
    TODO (ticket 0.6): valider domain/service mot allowlist for å unngå uautoriserte kall.
    """
    return await _rest_post(f"/api/services/{domain}/{service}", service_data)


# ---------------------------------------------------------------------------
# Husmodus (Hjemme/Borte/Natt/...) - `input_select.simplify_mode`, se
# `config/packages/simplify_mode.yaml`. Entiteten lagrer stabile modus-id-er (ikke
# visningsnavn) som options - navn/ikon/rekkefølge/CRUD eies av gatewayens egen state
# store (`system_modes`-tabellen i state_store.py). Dette gir HA-automasjoner en ekte
# entitet å trigge på uten at appens redigering (rename, ikonbytte) noensinne kan
# knekke en eksisterende automasjon-trigger. Se docs/api/app_api.md#modes.
# ---------------------------------------------------------------------------

async def get_mode_state() -> dict | None:
    """Henter rå HA-state for husmodus-entiteten, eller None hvis HA/entiteten er utilgjengelig
    (f.eks. før `config/packages/simplify_mode.yaml` er lastet inn første gang)."""
    try:
        state = await _rest_get(f"/api/states/{_MODE_ENTITY_ID}")
        return state if isinstance(state, dict) else None
    except Exception as exc:
        logger.warning("Klarte ikke hente modus-state fra HA (%s): %s", _MODE_ENTITY_ID, exc)
        return None


async def set_mode_state(mode_id: str) -> None:
    """Setter aktiv modus i HA via `input_select.select_option`. Kaster videre ved feil -
    kallere (main.py) oversetter til 502 fremfor å late som skrivingen lyktes."""
    await call_service("input_select", "select_option", {"entity_id": _MODE_ENTITY_ID, "option": mode_id})


async def set_mode_options(mode_ids: list[str]) -> None:
    """Erstatter hele options-listen på husmodus-entiteten med gatewayens fulle id-sett -
    kalles etter enhver CRUD/reorder-endring i `system_modes` slik at HA sin dropdown og
    automasjon-triggere alltid matcher det appen faktisk tilbyr."""
    await call_service("input_select", "set_options", {"entity_id": _MODE_ENTITY_ID, "options": mode_ids})


def _to_mps(wind_speed: float | None, unit: str | None) -> float:
    if wind_speed is None:
        return 0.0
    normalized = (unit or "").lower().strip()
    if normalized in {"m/s", "mps"}:
        return float(wind_speed)
    if normalized in {"km/h", "kmh", "kph"}:
        return float(wind_speed) / 3.6
    if normalized in {"mph"}:
        return float(wind_speed) * 0.44704
    return float(wind_speed)


def _to_celsius(temp: float | None, unit: str | None) -> float:
    if temp is None:
        return 0.0
    normalized = (unit or "").upper().strip()
    if normalized == "F":
        return (float(temp) - 32.0) * 5.0 / 9.0
    return float(temp)


def _to_hpa(pressure: float | None, unit: str | None) -> float | None:
    if pressure is None:
        return None
    normalized = (unit or "").lower().strip()
    if normalized in {"hpa", "mbar"}:
        return float(pressure)
    if normalized in {"pa"}:
        return float(pressure) / 100.0
    if normalized in {"inhg"}:
        return float(pressure) * 33.8639
    if normalized in {"psi"}:
        return float(pressure) * 68.9476
    return float(pressure)


def _to_km(visibility: float | None, unit: str | None) -> float | None:
    if visibility is None:
        return None
    normalized = (unit or "").lower().strip()
    if normalized in {"km", "kilometer", "kilometers"}:
        return float(visibility)
    if normalized in {"m", "meter", "meters"}:
        return float(visibility) / 1000.0
    if normalized in {"mi", "mile", "miles"}:
        return float(visibility) * 1.60934
    return float(visibility)


def _pick_number(data: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = data.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _filter_extra(data: dict[str, Any], known_keys: set[str]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in known_keys}


def _parse_ha_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


async def _resolve_weather_entity_id() -> str | None:
    if _WEATHER_ENTITY_ID:
        return _WEATHER_ENTITY_ID
    try:
        states = await get_states()
    except Exception:
        return None
    for state in states:
        entity_id = state.get("entity_id", "")
        if entity_id.startswith("weather."):
            return entity_id
    return None


async def _get_weather_state() -> dict | None:
    entity_id = await _resolve_weather_entity_id()
    if not entity_id:
        return None
    try:
        state = await _rest_get(f"/api/states/{entity_id}")
        if isinstance(state, dict):
            return state
        return None
    except Exception as exc:
        logger.warning("Klarte ikke hente weather-state fra HA (%s): %s", entity_id, exc)
        return None


async def _get_forecast(forecast_type: str) -> list[dict[str, Any]]:
    """Henter forecast via `weather.get_forecasts`-servicen.

    HA fjernet `forecast` fra weather-entitetens state-attributter (deprecated i 2023.9,
    fjernet senere) til fordel for denne servicen - `attrs.get("forecast")` er alltid tom
    liste på moderne HA-versjoner. `forecast_type` er `"hourly"` eller `"daily"` (også
    `"twice_daily"` finnes i HA, men brukes ikke her). Returnerer tom liste stille hvis
    entiteten ikke støtter denne forecast-typen (vanlig - se `supported_features`-bitmasken
    på weather-entiteten) eller kallet feiler av andre grunner.
    """
    entity_id = await _resolve_weather_entity_id()
    if not entity_id:
        return []
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{_HA_BASE_URL}/api/services/weather/get_forecasts",
                headers=_HEADERS,
                params={"return_response": "true"},
                json={"entity_id": entity_id, "type": forecast_type},
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        logger.warning(
            "Klarte ikke hente %s-forecast fra HA (%s): %s", forecast_type, entity_id, exc
        )
        return []

    entity_response = (payload.get("service_response") or {}).get(entity_id) or {}
    forecast = entity_response.get("forecast")
    return forecast if isinstance(forecast, list) else []


async def _nearest_forecast_precipitation_probability() -> float | None:
    """Fall back for `precipitation_probability_percent` on the *current* weather snapshot.

    Many HA weather integrations (met.no included) never put `precipitation_probability`
    on the base entity's current state - it only exists per-item in the
    `weather.get_forecasts` data. Without this fallback the app would show "data missing"
    for the current chance-of-rain even though real data exists one layer down. Prefer
    whichever hourly forecast entry is closest to now, then fall back to today's daily entry.
    """
    now = datetime.now(UTC)
    hourly = await _get_forecast("hourly")
    if hourly:
        best_item: dict[str, Any] | None = None
        best_delta: float | None = None
        for item in hourly:
            at = _parse_ha_datetime(item.get("datetime") or item.get("time"))
            if not at:
                continue
            delta = abs((at - now).total_seconds())
            if best_delta is None or delta < best_delta:
                best_item, best_delta = item, delta
        if best_item is not None:
            value = _pick_number(best_item, "precipitation_probability")
            if value is not None:
                return value

    daily = await _get_forecast("daily")
    if daily:
        value = _pick_number(daily[0], "precipitation_probability")
        if value is not None:
            return value

    return None


async def _get_sun_state() -> dict | None:
    try:
        state = await _rest_get("/api/states/sun.sun")
        if isinstance(state, dict):
            return state
        return None
    except Exception as exc:
        logger.warning("Klarte ikke hente sun-state fra HA: %s", exc)
        return None


async def get_sun_times() -> dict[str, datetime | None]:
    state = await _get_sun_state()
    if not state:
        return {"next_rising": None, "next_setting": None}

    attrs = state.get("attributes", {})
    return {
        "next_rising": _parse_ha_datetime(attrs.get("next_rising")),
        "next_setting": _parse_ha_datetime(attrs.get("next_setting")),
    }


async def get_weather_raw() -> dict | None:
    state = await _get_weather_state()
    if not state:
        return None

    attrs = state.get("attributes", {})
    return {
        "entity_id": state.get("entity_id"),
        "state": state.get("state"),
        "last_updated": _parse_ha_datetime(state.get("last_updated")),
        "attributes": attrs,
        "forecast": await _get_forecast("daily"),
    }


async def get_weather_current() -> dict | None:
    state = await _get_weather_state()
    if not state:
        return None

    attrs = state.get("attributes", {})
    temp = _to_celsius(attrs.get("temperature"), attrs.get("temperature_unit"))
    wind_mps = _to_mps(attrs.get("wind_speed"), attrs.get("wind_speed_unit"))
    wind_deg = _pick_number(attrs, "wind_bearing")
    pressure_hpa = _to_hpa(_pick_number(attrs, "pressure"), attrs.get("pressure_unit"))
    visibility_km = _to_km(_pick_number(attrs, "visibility"), attrs.get("visibility_unit"))
    dew_point_c = _to_celsius(_pick_number(attrs, "dew_point"), attrs.get("temperature_unit"))
    apparent_temperature_c = _to_celsius(
        _pick_number(attrs, "apparent_temperature"),
        attrs.get("temperature_unit"),
    )
    wind_gust = _pick_number(attrs, "wind_gust_speed", "wind_gust")
    wind_gust_mps = _to_mps(wind_gust, attrs.get("wind_speed_unit")) if wind_gust is not None else None

    precipitation_probability_percent = _pick_number(attrs, "precipitation_probability")
    if precipitation_probability_percent is None:
        precipitation_probability_percent = await _nearest_forecast_precipitation_probability()

    updated_at = _parse_ha_datetime(state.get("last_updated")) or datetime.now(UTC)
    known = {
        "temperature",
        "temperature_unit",
        "humidity",
        "pressure",
        "pressure_unit",
        "wind_speed",
        "wind_speed_unit",
        "wind_bearing",
        "wind_gust",
        "wind_gust_speed",
        "visibility",
        "visibility_unit",
        "ozone",
        "precipitation",
        "precipitation_probability",
        "cloud_coverage",
        "dew_point",
        "apparent_temperature",
        "uv_index",
        "forecast",
        "friendly_name",
        "attribution",
    }
    return {
        "condition": state.get("state", "unknown"),
        "icon_code": state.get("state"),
        "temperature_c": temp,
        "wind_mps": wind_mps,
        "wind_deg": wind_deg,
        "wind_gust_mps": wind_gust_mps,
        "humidity_percent": attrs.get("humidity"),
        "pressure_hpa": pressure_hpa,
        "visibility_km": visibility_km,
        "ozone": _pick_number(attrs, "ozone"),
        "precipitation_mm": _pick_number(attrs, "precipitation"),
        "precipitation_probability_percent": precipitation_probability_percent,
        "cloud_coverage_percent": _pick_number(attrs, "cloud_coverage"),
        "dew_point_c": dew_point_c,
        "apparent_temperature_c": apparent_temperature_c,
        "uv_index": _pick_number(attrs, "uv_index"),
        "source_entity": state.get("entity_id"),
        "temperature_unit": attrs.get("temperature_unit"),
        "wind_speed_unit": attrs.get("wind_speed_unit"),
        "pressure_unit": attrs.get("pressure_unit"),
        "visibility_unit": attrs.get("visibility_unit"),
        "updated_at": updated_at,
        "extra_attributes": _filter_extra(attrs, known),
    }


async def get_weather_hourly() -> list[dict]:
    state = await _get_weather_state()
    if not state:
        return []

    attrs = state.get("attributes", {})
    temp_unit = attrs.get("temperature_unit")
    wind_unit = attrs.get("wind_speed_unit")
    forecast = await _get_forecast("hourly")

    hourly: list[dict[str, Any]] = []
    for item in forecast:
        at = _parse_ha_datetime(item.get("datetime") or item.get("time"))
        if not at:
            continue
        known = {
            "datetime",
            "time",
            "condition",
            "temperature",
            "templow",
            "apparent_temperature",
            "dew_point",
            "precipitation",
            "precipitation_probability",
            "wind_speed",
            "wind_bearing",
            "wind_gust_speed",
            "humidity",
            "pressure",
            "cloud_coverage",
            "uv_index",
        }
        hourly.append(
            {
                "at": at,
                "condition": item.get("condition", state.get("state", "unknown")),
                "icon_code": item.get("condition"),
                "temperature_c": _to_celsius(item.get("temperature"), temp_unit),
                "rainfall_mm": item.get("precipitation"),
                "wind_mps": _to_mps(item.get("wind_speed"), wind_unit),
                "wind_deg": item.get("wind_bearing"),
                "humidity_percent": _pick_number(item, "humidity"),
                "pressure_hpa": _to_hpa(_pick_number(item, "pressure"), attrs.get("pressure_unit")),
                "precipitation_probability_percent": _pick_number(item, "precipitation_probability"),
                "cloud_coverage_percent": _pick_number(item, "cloud_coverage"),
                "dew_point_c": _to_celsius(_pick_number(item, "dew_point"), temp_unit),
                "apparent_temperature_c": _to_celsius(_pick_number(item, "apparent_temperature"), temp_unit),
                "uv_index": _pick_number(item, "uv_index"),
                "wind_gust_mps": (
                    _to_mps(_pick_number(item, "wind_gust_speed"), wind_unit)
                    if _pick_number(item, "wind_gust_speed") is not None
                    else None
                ),
                "extra_attributes": _filter_extra(item, known),
            }
        )
    return hourly


async def get_weather_daily() -> list[dict]:
    state = await _get_weather_state()
    if not state:
        return []

    attrs = state.get("attributes", {})
    temp_unit = attrs.get("temperature_unit")
    wind_unit = attrs.get("wind_speed_unit")
    forecast = await _get_forecast("daily")
    sun_state = await _get_sun_state()
    sun_attrs = sun_state.get("attributes", {}) if sun_state else {}
    next_rising = _parse_ha_datetime(sun_attrs.get("next_rising"))
    next_setting = _parse_ha_datetime(sun_attrs.get("next_setting"))

    daily: list[dict[str, Any]] = []
    for item in forecast:
        day_dt = _parse_ha_datetime(item.get("datetime") or item.get("time"))
        if not day_dt:
            continue
        known = {
            "datetime",
            "time",
            "condition",
            "temperature",
            "templow",
            "apparent_temperature",
            "dew_point",
            "precipitation",
            "precipitation_probability",
            "wind_speed",
            "wind_bearing",
            "wind_gust_speed",
            "humidity",
            "pressure",
            "cloud_coverage",
            "uv_index",
            "sunrise",
            "sunset",
        }
        sunrise_at = _parse_ha_datetime(item.get("sunrise"))
        if sunrise_at is None and next_rising is not None and next_rising.date() == day_dt.date():
            sunrise_at = next_rising

        sunset_at = _parse_ha_datetime(item.get("sunset"))
        if sunset_at is None and next_setting is not None and next_setting.date() == day_dt.date():
            sunset_at = next_setting

        daily.append(
            {
                "date": day_dt.date(),
                "condition": item.get("condition", state.get("state", "unknown")),
                "icon_code": item.get("condition"),
                "min_temp_c": _to_celsius(item.get("templow", item.get("temperature")), temp_unit),
                "max_temp_c": _to_celsius(item.get("temperature", item.get("templow")), temp_unit),
                "rainfall_mm": item.get("precipitation"),
                "wind_mps": _to_mps(item.get("wind_speed"), wind_unit),
                "wind_deg": _pick_number(item, "wind_bearing"),
                "humidity_percent": _pick_number(item, "humidity"),
                "pressure_hpa": _to_hpa(_pick_number(item, "pressure"), attrs.get("pressure_unit")),
                "precipitation_probability_percent": _pick_number(item, "precipitation_probability"),
                "cloud_coverage_percent": _pick_number(item, "cloud_coverage"),
                "dew_point_c": _to_celsius(_pick_number(item, "dew_point"), temp_unit),
                "apparent_temperature_c": _to_celsius(_pick_number(item, "apparent_temperature"), temp_unit),
                "uv_index": _pick_number(item, "uv_index"),
                "wind_gust_mps": (
                    _to_mps(_pick_number(item, "wind_gust_speed"), wind_unit)
                    if _pick_number(item, "wind_gust_speed") is not None
                    else None
                ),
                "sunrise_at": sunrise_at,
                "sunset_at": sunset_at,
                "extra_attributes": _filter_extra(item, known),
            }
        )

    by_date: dict[date, dict] = {}
    for entry in daily:
        if entry["date"] not in by_date:
            by_date[entry["date"]] = entry
    return [by_date[d] for d in sorted(by_date.keys())]


def get_mode_entity_id() -> str:
    """Offentlig accessor for `_MODE_ENTITY_ID` - brukt av `automation_compiler.py` sin
    `CompileContext.mode_entity_id` (se automation-model.md, mode-trigger/action)."""
    return _MODE_ENTITY_ID


async def get_weather_entity_id() -> str | None:
    """Offentlig wrapper rundt `_resolve_weather_entity_id` - brukt av `automation_compiler.py`
    sin `CompileContext.weather_entity_id` (se automation-model.md, weather-trigger)."""
    return await _resolve_weather_entity_id()


# ---------------------------------------------------------------------------
# Automasjoner - skriving av kompilert HA-automasjonskonfig (se automation_compiler.py og
# docs/api/automation-model.md i app-repoet).
#
# `write_automation`/`delete_automation_config` bruker HA sin config-editor REST-API
# (`/api/config/automation/config/{config_key}`) - samme endepunkt HA sin egen
# Lovelace-automasjonseditor bruker for lagring/sletting. VERIFISERT live 2026-09-01 mot en
# kjørende HA 2026.8.1 (docker-compose.mac.yml): denne installasjonen kjører faktisk
# automation-YAML-modus (`automation: !include automations.yaml`, ikke `.storage/automation`),
# og config-API-et skriver riktig dit uansett modus. Bekreftet at `{config_key}` blir
# automasjonens `unique_id` i entity-registeret - IKKE dens `entity_id` (den slugifiseres i
# stedet fra `alias`, f.eks. alias "Test" -> `automation.test`, med `_2`/`_3` ved kollisjon).
# Servicekall (turn_on/turn_off/trigger) må derfor slå opp den faktiske entity_id-en via
# entity-registeret først - se `_resolve_automation_entity_id` - IKKE anta at den er
# `automation.<ha_automation_id>` (feilen `set_automation_enabled`/`trigger_automation` hadde
# helt til dette ble oppdaget: 400 Bad Request fra HA, siden `entity_id` da manglet
# domenet og ikke matchet noen reell entitet).
# ---------------------------------------------------------------------------

async def write_automation(ha_automation_id: str, config: dict[str, Any]) -> dict:
    """Oppretter/oppdaterer den kompilerte HA-automasjonen. `ha_automation_id` er
    Namron sin egen deterministiske id (`namron_<automation_id>`, se main.py) brukt direkte som
    HA sin config-nøkkel/`unique_id`, slik at HA sin egen automasjonsliste og Namron sin aldri
    kolliderer for en bruker som også redigerer automasjoner i HA sin egen UI. NB: dette er
    IKKE entity_id-en - se `_resolve_automation_entity_id` for servicekall."""
    try:
        return await _rest_post(f"/api/config/automation/config/{ha_automation_id}", config)
    except httpx.HTTPStatusError as exc:
        # HA forklarer valideringsfeil i responsen (`{"message": "Message malformed: ..."}`) -
        # uten den er en 400 umulig å feilsøke fra appen/loggen.
        try:
            detail = exc.response.json().get("message") or exc.response.text
        except ValueError:
            detail = exc.response.text
        raise RuntimeError(f"HA avviste automasjonen ({exc.response.status_code}): {detail}") from exc


async def _resolve_automation_entity_id(ha_automation_id: str) -> str | None:
    """Slår opp den faktiske `automation.<slug>`-entity_id-en for én automasjon vi har skrevet
    via `write_automation`, ved å matche `unique_id` i entity-registeret (se modul-kommentaren
    over for hvorfor dette trengs - `ha_automation_id` er IKKE entity_id). `None` hvis
    automasjonen (ennå) ikke er registrert som entitet i HA."""
    result = await resolve_automation_entity_ids([ha_automation_id])
    return result.get(ha_automation_id)


async def resolve_automation_entity_ids(ha_automation_ids: list[str]) -> dict[str, str]:
    """Batch-variant av `_resolve_automation_entity_id` - én oppslagsrunde i entity-registeret
    for flere automasjoner samtidig, brukt av `main.py` sin `_build_compile_context` for
    `action.type: automation` (start/enable/disable en ANNEN automasjon - se
    automation_compiler.py). Id-er som ikke (ennå) er registrert som entitet mangler ganske
    enkelt fra resultatet, i stedet for å feile."""
    wanted = set(ha_automation_ids)
    if not wanted:
        return {}
    entries = await _ws_query("config/entity_registry/list")
    return {
        entry["unique_id"]: entry["entity_id"]
        for entry in entries
        if entry.get("platform") == "automation" and entry.get("unique_id") in wanted
    }


async def delete_automation_config(ha_automation_id: str) -> None:
    """Sletter den kompilerte HA-automasjonen. Kalleren (main.py) tolker en feilende sletting
    (f.eks. automasjonen fantes ikke i HA fra før - `definition` som aldri kompilerte) som
    ufarlig, ikke som en uventet feil - se `delete_automation` i main.py."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.delete(
            f"{_HA_BASE_URL}/api/config/automation/config/{ha_automation_id}",
            headers=_HEADERS,
        )
        resp.raise_for_status()


async def set_automation_enabled(ha_automation_id: str, enabled: bool) -> list | dict:
    """Slår en kompilert HA-automasjon på/av (`automation.turn_on`/`turn_off`) - selve
    automasjon-*konfigen* endres ikke, bare om HA sin motor evaluerer triggerne dens."""
    entity_id = await _resolve_automation_entity_id(ha_automation_id)
    if not entity_id:
        raise HACommandError(f"Fant ingen HA-entitet for automasjon '{ha_automation_id}' ennå")
    return await call_service("automation", "turn_on" if enabled else "turn_off", {"entity_id": entity_id})


async def trigger_automation(ha_automation_id: str) -> list | dict:
    """Kjører en kompilert HA-automasjon manuelt (`automation.trigger`) - brukt for
    `action.type: automation, op: start` (se automation_compiler.py) og for en "Manual start"
    (`trigger.type: manual`) automasjon sin egen kjør-nå-knapp i appen."""
    entity_id = await _resolve_automation_entity_id(ha_automation_id)
    if not entity_id:
        raise HACommandError(f"Fant ingen HA-entitet for automasjon '{ha_automation_id}' ennå")
    return await call_service("automation", "trigger", {"entity_id": entity_id})
