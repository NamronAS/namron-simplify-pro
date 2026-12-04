"""
Namron Simplify - API Gateway (ticket 0.6)
Eneste inngang for Simplify-appen. Se arkitekturnotatets seksjon 2.

Endepunkter Flutter-appen bruker:
  POST /auth/token          – hent Bearer-token (OAuth2 password flow)
  GET  /areas               – romregister (HA AreaRegistry)
  GET  /devices             – enhetsregister (HA DeviceRegistry)
  GET  /states              – entity-tilstander (poll-basert, WebSocket kommer i Sprint 1)
  POST /services/call       – styr enheter (kall HA-service)
  PUT  /systems/{id}/devices/{id}/capabilities/{capabilityId}
                             – capability-basert styring (foretrukket app-flate, se capabilities.py)
  PUT  /systems/{id}/devices/{id}/settings/{settingId}
                             – endre én enhetsinnstilling (config-entitet, se device_settings.py)
  PATCH /systems/{id}/devices/{id}
                             – rename/flytt rom/ikon-override for en enhet (navn+rom skrives til
                               HA sitt DeviceRegistry, ikon er gatewayens eneste egne enhetsstate)
  DELETE /systems/{id}/devices/{id}
                             – slett en enhet (kun mulig når HA sin egen integrasjon tillater det)
  GET/POST/PATCH/DELETE /systems/{id}/modes[/{modeId}]
                             – husmodus-CRUD (gateway eier navn/ikon/rekkefølge, HA sin
                               input_select.simplify_mode eier aktiv tilstand for automasjoner)
  PUT  /systems/{id}/modes/order   – sorter modus-rekkefølge i appen
  PUT  /systems/{id}/mode          – sett AKTIV modus
  GET/POST/PATCH/DELETE /systems/{id}/floors[/{floorId}]
                             – etasje-CRUD for Settings > Rom (gateway eier navn/ikon/
                               rekkefølge, uavhengig av HA sitt AreaRegistry)
  PUT  /systems/{id}/floors/order  – sorter etasje-rekkefølge i appen
  GET/POST/PATCH/DELETE /systems/{id}/rooms[/{roomId}]
                             – rom-CRUD for Settings > Rom (gateway eier navn/ikon/floor_id/
                               rekkefølge, uavhengig av HA sitt AreaRegistry)
  PUT  /systems/{id}/rooms/order   – sorter rom-rekkefølge i appen
  PATCH /systems/{id}       – "Mitt system": endre navn/ikon/lokasjon (gateway eier navn/ikon,
                               lokasjon synkes i tillegg best-effort til HA via
                               homeassistant.set_location, se network.py/state_store.py)
  GET  /systems/{id}/network                – gateway-/ethernet-/wifi-status (best-effort, se network.py)
  GET  /systems/{id}/network/wifi/scan      – skann synlige WiFi-nett
  POST /systems/{id}/network/wifi/connect   – koble gatewayen til et WiFi-nett
  POST/GET/DELETE /systems/{id}/zigbee/pairing
                             – «Legg til enhet»: åpne Zigbee-nettverket for join, poll
                               paringsstatus, avbryt (se zigbee_pairing.py)
  GET  /health              – helsesjekk (uautentisert, brukes av Docker/load balancer)
  GET  /discovery           – lokal oppdaging: hvem er denne gatewayen, satt opp eller ny
                               (uautentisert, samme innhold som mDNS-annonsen _simplify._tcp,
                               se discovery.py)

Interaktiv API-dokumentasjon: http://localhost:8000/docs
OpenAPI-spec for Dart-klientgenerering: http://localhost:8000/openapi.json

Kjør lokalt: uvicorn app.main:app --reload
Kjør i Docker: se docker-compose.yml / docker-compose.mac.yml
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import app.automation_compiler as automation_compiler
import app.ha_client as ha
import app.network as network
from app import accounts
from app.auth import get_current_account, get_current_user, router as auth_router
from app.automation_compiler import CompileContext, CompileError
from app.capabilities import CapabilityError, resolve_capability_command
from app.device_settings import SettingError, resolve_setting_command
from app.cloud_connector import cloud_connector
from app.state_store import state_store
from app import device_replacement, discovery, energy_history, insights, local_tls, setup_claim, switch_bindings
from app.device_replacement import ReplacementError
from app.notifications import NotificationListener
from app.switch_bindings import BindingError
from app.zigbee_pairing import (
    DEFAULT_DURATION_SECONDS as ZIGBEE_DEFAULT_DURATION,
    MAX_DURATION_SECONDS as ZIGBEE_MAX_DURATION,
    ZigbeePairingError,
    pairing_manager,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("main")

GATEWAY_VERSION = "0.1.0"


def _discovery_info() -> discovery.DiscoveryInfo:
    default_system = _list_systems()[0]
    return discovery.build_info(
        installation_id=state_store.get_or_create_installation_id(),
        owner_exists=accounts.has_owner_account(default_system.id),
        sw_version=GATEWAY_VERSION,
        serial=_HARDWARE_SERIAL,
        port=int(os.environ.get("GATEWAY_PORT", discovery.DEFAULT_PORT)),
        tls_port=local_tls.tls_port() if _TLS else None,
        tls_spki_sha256=_TLS.spki_sha256 if _TLS else None,
    )


_HARDWARE_SERIAL = discovery.read_hardware_serial()
discovery_advertiser = discovery.DiscoveryAdvertiser(_discovery_info)
notification_listener = NotificationListener(state_store, state_store.get_or_create_installation_id())


def _notifications_enabled() -> bool:
    # Av i tester/utvikling uten HA, så lytteren ikke spammer reconnect-advarsler.
    return os.environ.get("NOTIFICATIONS_ENABLED", "true").lower() not in ("0", "false", "no")

# Lokal HTTPS - settes av `init_tls()` fra app/serve.py før serverne starter. `None` når
# gatewayen kjøres uten TLS (`uvicorn app.main:app --reload`, tester, TLS i reverse proxy).
_TLS: local_tls.TlsMaterial | None = None
claim_manager = setup_claim.ClaimManager()


def init_tls() -> local_tls.TlsMaterial:
    global _TLS
    code = discovery.short_code(_HARDWARE_SERIAL, state_store.get_or_create_installation_id()).lower()
    _TLS = local_tls.ensure_tls_material(common_name=f"simplify-pro-{code}.local")
    return _TLS


def _announce_claim_if_unclaimed() -> None:
    """Ingen eier ennå: lag claim-kode og vis den (konsoll / `docker logs`) - se setup_claim.py."""
    if not setup_claim.claim_required() or accounts.has_owner_account(_list_systems()[0].id):
        return
    code = claim_manager.ensure_code()
    addresses = discovery.local_ipv4_addresses() if discovery.discovery_enabled() else []
    host = f"{addresses[0]}:{local_tls.tls_port()}" if addresses and _TLS else None
    uri = setup_claim.claim_uri(
        installation_id=state_store.get_or_create_installation_id(),
        code=code,
        spki_sha256=_TLS.spki_sha256 if _TLS else None,
        host=host,
    )
    setup_claim.log_banner(code=code, uri=uri)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if discovery.discovery_enabled():
        await discovery_advertiser.start()
    else:
        logger.info("discovery disabled (DISCOVERY_ENABLED=false)")
    _announce_claim_if_unclaimed()
    if _notifications_enabled():
        notification_listener.start()
    try:
        yield
    finally:
        await notification_listener.stop()
        await discovery_advertiser.stop()


app = FastAPI(title="Namron Simplify API Gateway", version=GATEWAY_VERSION, lifespan=_lifespan)


class UserProfile(BaseModel):
    id: str
    display_name: str
    avatar_url: str | None = None
    preferred_language: str | None = None


class SystemSummary(BaseModel):
    id: str
    name: str
    icon: str | None = None
    location_label: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    is_default: bool = False
    permissions: list[str] = Field(default_factory=list)


class SelectSystemRequest(BaseModel):
    system_id: str


class SelectSystemResponse(BaseModel):
    active_system: SystemSummary


class UpdateSystemRequest(BaseModel):
    """Alle felt er valgfrie - kun de som er satt (`exclude_unset`) blir skrevet, slik at
    appen kan sende f.eks. bare `name` uten å måtte kjenne til/sende resten av systemet."""
    name: str | None = None
    icon: str | None = None
    location_label: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class NetworkInterfaceStatus(BaseModel):
    cable_connected: bool | None = None
    ip_address: str | None = None
    interface: str | None = None


class WifiStatus(BaseModel):
    connected: bool = False
    ssid: str | None = None
    ip_address: str | None = None
    signal_percent: int | None = None
    interface: str | None = None


class NetworkStatus(BaseModel):
    gateway_status: str
    connection_type: str
    ethernet: NetworkInterfaceStatus
    wifi: WifiStatus


class WifiNetwork(BaseModel):
    ssid: str
    signal_percent: int
    secured: bool


class WifiConnectRequest(BaseModel):
    ssid: str
    password: str | None = None


class SystemMode(BaseModel):
    id: str
    name: str
    icon: str | None = None
    is_active: bool
    is_user_defined: bool = False


class SetSystemModeRequest(BaseModel):
    mode_id: str


class CreateModeRequest(BaseModel):
    name: str
    icon: str | None = None


class PatchModeRequest(BaseModel):
    name: str | None = None
    icon: str | None = None


class ReorderModesRequest(BaseModel):
    mode_ids_ordered: list[str]


class SystemFloor(BaseModel):
    id: str
    name: str
    icon: str | None = None


class CreateFloorRequest(BaseModel):
    name: str
    icon: str | None = None


class PatchFloorRequest(BaseModel):
    name: str | None = None
    icon: str | None = None


class ReorderFloorsRequest(BaseModel):
    floor_ids_ordered: list[str]


class SystemRoom(BaseModel):
    id: str
    name: str
    icon: str | None = None
    # Nullable: HA allows an area with no floor assigned (e.g. never set, or orphaned by a
    # floor deletion - HA does not block that, see `ha_client.delete_floor`). The app groups
    # these under an "no floor" bucket rather than treating it as invalid data.
    floor_id: str | None = None


class CreateRoomRequest(BaseModel):
    name: str
    icon: str | None = None
    # Valgfri: et rom trenger ikke tilhøre en etasje (HA tillater det, og leiligheter/små hus
    # har ofte bare én). Hvis satt, må etasjen finnes.
    floor_id: str | None = None


class RoomSetupFloor(BaseModel):
    # Klientens referanse, brukt av `RoomSetupRoom.floor_ref`. For en eksisterende etasje
    # settes `id` til HA sin `floor_id` (og `ref` normalt lik den); for en ny er `id` null.
    ref: str
    id: str | None = None
    name: str
    icon: str | None = None


class RoomSetupRoom(BaseModel):
    id: str | None = None
    name: str
    icon: str | None = None
    floor_ref: str | None = None


class ApplyRoomSetupRequest(BaseModel):
    """Ønsket fullstendig tilstand for etasjer og rom etter oppsettsguiden. Rekkefølgen i
    listene blir visningsrekkefølgen. Eksisterende etasjer/rom som ikke er med, slettes."""
    floors: list[RoomSetupFloor]
    rooms: list[RoomSetupRoom]


class RoomSetupStatus(BaseModel):
    completed: bool
    completed_at: str | None = None


class RoomSetupResult(BaseModel):
    floors: list[SystemFloor]
    rooms: list[SystemRoom]
    completed_at: str


class PatchRoomRequest(BaseModel):
    name: str | None = None
    icon: str | None = None
    floor_id: str | None = None


class ReorderRoomsRequest(BaseModel):
    room_ids_ordered: list[str]


class WeatherCurrent(BaseModel):
    condition: str
    icon_code: str | None = None
    temperature_c: float
    wind_mps: float
    humidity_percent: float | None = None
    pressure_hpa: float | None = None
    visibility_km: float | None = None
    ozone: float | None = None
    precipitation_mm: float | None = None
    precipitation_probability_percent: float | None = None
    cloud_coverage_percent: float | None = None
    dew_point_c: float | None = None
    apparent_temperature_c: float | None = None
    uv_index: float | None = None
    wind_gust_mps: float | None = None
    wind_deg: float | None = None
    source_entity: str | None = None
    temperature_unit: str | None = None
    wind_speed_unit: str | None = None
    pressure_unit: str | None = None
    visibility_unit: str | None = None
    updated_at: datetime
    extra_attributes: dict[str, Any] = Field(default_factory=dict)


class WeatherHour(BaseModel):
    at: datetime
    condition: str
    icon_code: str | None = None
    temperature_c: float
    rainfall_mm: float | None = None
    wind_mps: float | None = None
    wind_deg: float | None = None
    humidity_percent: float | None = None
    pressure_hpa: float | None = None
    precipitation_probability_percent: float | None = None
    cloud_coverage_percent: float | None = None
    dew_point_c: float | None = None
    apparent_temperature_c: float | None = None
    uv_index: float | None = None
    wind_gust_mps: float | None = None
    extra_attributes: dict[str, Any] = Field(default_factory=dict)


class WeatherDay(BaseModel):
    date: date
    condition: str
    icon_code: str | None = None
    min_temp_c: float
    max_temp_c: float
    rainfall_mm: float | None = None
    wind_mps: float | None = None
    wind_deg: float | None = None
    humidity_percent: float | None = None
    pressure_hpa: float | None = None
    precipitation_probability_percent: float | None = None
    cloud_coverage_percent: float | None = None
    dew_point_c: float | None = None
    apparent_temperature_c: float | None = None
    uv_index: float | None = None
    wind_gust_mps: float | None = None
    sunrise_at: datetime | None = None
    sunset_at: datetime | None = None
    extra_attributes: dict[str, Any] = Field(default_factory=dict)


class WeatherOverview(BaseModel):
    current: WeatherCurrent
    hourly: list[WeatherHour]
    daily: list[WeatherDay]


class WeatherRaw(BaseModel):
    entity_id: str | None = None
    state: str | None = None
    last_updated: datetime | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    forecast: list[dict[str, Any]] = Field(default_factory=list)


class EnergySample(BaseModel):
    start: datetime
    minutes: int


class EnergyDeviceSeries(BaseModel):
    id: str
    name: str
    class_: str = Field(alias="class", serialization_alias="class")
    model: str | None = None
    room_id: str | None = None
    room_name: str | None = None
    kwh: list[float]

    model_config = {"populate_by_name": True}


class EnergyHistory(BaseModel):
    """Se energy_history.py: felles `samples`-tidslinje, kWh per enhet justert mot den."""

    samples: list[EnergySample]
    devices: list[EnergyDeviceSeries]


class HomeFavorites(BaseModel):
    room_ids_ordered: list[str]
    device_ids_ordered: list[str]


class Automation(BaseModel):
    id: str
    name: str
    folder_id: str | None = None
    enabled: bool
    definition: dict[str, Any] = Field(default_factory=dict)
    # Non-None once `definition` has been successfully compiled and pushed to HA - see
    # automation_compiler.py/ha_client.py. `compile_error` is set instead when that fails
    # (invalid/dangling reference, HA unreachable, ...) - the automation still saves either
    # way, it just doesn't run in HA until the error is fixed (see automation-model.md
    # "Referanser til slettede enheter").
    ha_automation_id: str | None = None
    compile_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AutomationCreateRequest(BaseModel):
    name: str
    folder_id: str | None = None
    definition: dict[str, Any] = Field(default_factory=dict)


class AutomationPatchRequest(BaseModel):
    name: str | None = None
    folder_id: str | None = None
    definition: dict[str, Any] | None = None
    enabled: bool | None = None


class AutomationFolder(BaseModel):
    id: str
    name: str
    parent_folder_id: str | None = None


class AutomationFolderCreateRequest(BaseModel):
    name: str
    parent_folder_id: str | None = None


class AutomationFolderPatchRequest(BaseModel):
    name: str | None = None
    parent_folder_id: str | None = None


class SystemDashboard(BaseModel):
    user: UserProfile
    active_system: SystemSummary
    systems: list[SystemSummary]
    modes: list[SystemMode]
    weather: WeatherCurrent
    favorites: HomeFavorites
    stats: dict[str, int] = Field(default_factory=dict)


# Startpunkt for `systems`-tabellen i state_store.py (seedes kun første gang tabellen er tom -
# se GatewayStateStore.seed_systems). Etter seeding eier gatewayens SQLite-lager navn/ikon/
# lokasjon uavhengig av denne listen, samme mønster som `_DEFAULT_MODE_PRESETS` under.
_DEFAULT_SYSTEMS: list[dict[str, Any]] = [
    {
        "id": "system-primary",
        "name": "Hjem",
        "icon": "home",
        "location_label": "Primærbolig",
        "latitude": None,
        "longitude": None,
        "is_default": True,
        "permissions": ["read", "control", "automation", "admin"],
    }
]

# Standard modussett, seedet inn i `system_modes`-tabellen (state_store.py) første gang et
# system sine moduser berøres. Id-ene her matcher initial-options i
# config/packages/simplify_mode.yaml. Etter seeding eier gatewayen (ikke denne listen) navn/
# ikon/rekkefølge - dette er kun startpunktet, brukeren kan redigere/fjerne/legge til fritt
# via modus-CRUD-rutene under.
_DEFAULT_MODE_PRESETS: list[dict[str, str]] = [
    {"id": "home", "name": "Hjemme", "icon": "home"},
    {"id": "away", "name": "Borte", "icon": "exit"},
    {"id": "night", "name": "Natt", "icon": "moon"},
]

# CORS – tillat Flutter-web under lokal utvikling på alle localhost-porter.
# Sett CORS_ORIGINS (kommaseparert) i .env for å overstyre i produksjon.
# TODO (ticket 0.6): stram inn til faktiske origins ved produksjonssetting.
_explicit_origins = os.environ.get("CORS_ORIGINS", "")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_explicit_origins.split(",") if _explicit_origins else [],
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?$" if not _explicit_origins else None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(auth_router)

CurrentUser = Annotated[str, Depends(get_current_user)]
CurrentAccount = Annotated[accounts.AccountSummary, Depends(get_current_account)]


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _user_profile_for(user_id: str) -> UserProfile:
    """`user_id` er JWT-subjectet (se `CurrentUser`) - enten en ekte konto-id fra
    accounts-tabellen, eller (drift-/recovery-sporet) selve GATEWAY_USERNAME. Slår opp
    visningsnavn der det finnes fremfor å vise rå konto-id-en i UI."""
    summary = accounts.get_account_summary(user_id)
    if summary:
        return UserProfile(
            id=summary.id,
            display_name=summary.display_name,
            avatar_url=summary.avatar_url,
            preferred_language=summary.preferred_language,
        )
    return UserProfile(id=user_id, display_name=user_id)


def _row_to_system_summary(row: dict[str, Any]) -> SystemSummary:
    return SystemSummary(
        id=row["id"],
        name=row["name"],
        icon=row.get("icon"),
        location_label=row.get("location_label"),
        latitude=row.get("latitude"),
        longitude=row.get("longitude"),
        is_default=row["is_default"],
        permissions=row.get("permissions") or [],
    )


def _list_systems() -> list[SystemSummary]:
    state_store.seed_systems(_DEFAULT_SYSTEMS)
    return [_row_to_system_summary(row) for row in state_store.list_systems()]


def _get_system_or_404(system_id: str) -> SystemSummary:
    state_store.seed_systems(_DEFAULT_SYSTEMS)
    row = state_store.get_system(system_id)
    if not row:
        raise HTTPException(status_code=404, detail="System not found")
    return _row_to_system_summary(row)


def _get_active_system_for_user(user: str) -> SystemSummary:
    selected_id = state_store.get_active_system(user)
    if selected_id:
        return _get_system_or_404(selected_id)
    systems = _list_systems()
    default_system = next((system for system in systems if system.is_default), systems[0])
    state_store.set_active_system(user, default_system.id)
    return default_system


def _ensure_modes_seeded(system_id: str) -> None:
    state_store.seed_default_modes(system_id, _DEFAULT_MODE_PRESETS)


def _to_system_mode(mode: dict[str, Any], active_id: str | None) -> SystemMode:
    return SystemMode(
        id=mode["id"],
        name=mode["name"],
        icon=mode.get("icon"),
        is_active=mode["id"] == active_id,
        is_user_defined=mode["is_user_defined"],
    )


async def _list_modes(system_id: str) -> tuple[list[dict[str, Any]], str | None]:
    """Henter modus-definisjoner (gateway er sannhetskilde for navn/ikon/rekkefølge/CRUD) og
    aktiv modus-id (HA sin `input_select.simplify_mode` er sannhetskilde for AKTIV tilstand,
    slik at HA-automasjoner kan trigge direkte på entiteten - se
    config/packages/simplify_mode.yaml og docs/api/app_api.md#modes).

    Faller tilbake til sist kjente aktive modus fra gatewayens egen cache hvis HA er
    utilgjengelig, slik at lesing (dashboard, modus-liste) fortsatt fungerer selv om HA er nede.
    """
    _ensure_modes_seeded(system_id)
    modes = state_store.list_modes(system_id)
    ha_state = await ha.get_mode_state()
    active_id = ha_state.get("state") if ha_state else state_store.get_active_mode(system_id)
    return modes, active_id


async def _build_modes(system_id: str) -> list[SystemMode]:
    modes, active_id = await _list_modes(system_id)
    if active_id is None and modes:
        active_id = modes[0]["id"]
    return [_to_system_mode(mode, active_id) for mode in modes]


async def _sync_modes_to_ha(system_id: str) -> None:
    """Pusher gatewayens fulle id-liste til HA sin `input_select.simplify_mode` etter enhver
    CRUD/reorder-endring, slik at HA sine options alltid matcher det appen faktisk tilbyr.
    Kallere fanger feil selv og logger - en HA som er nede skal ikke blokkere gateway-siden
    CRUD; neste vellykkede synk sender uansett den fullstendige, korrekte listen på nytt.
    """
    modes = state_store.list_modes(system_id)
    await ha.set_mode_options([mode["id"] for mode in modes])


def _build_current_weather() -> WeatherCurrent:
    return WeatherCurrent(
        condition="cloudy",
        icon_code="cloudy",
        temperature_c=17.2,
        wind_mps=3.6,
        humidity_percent=71.0,
        pressure_hpa=1012.0,
        visibility_km=10.0,
        wind_deg=180.0,
        source_entity="stub.weather",
        temperature_unit="C",
        wind_speed_unit="m/s",
        pressure_unit="hPa",
        visibility_unit="km",
        updated_at=_now_utc(),
    )


def _build_hourly_weather(from_at: datetime | None, to_at: datetime | None) -> list[WeatherHour]:
    start = from_at or _now_utc().replace(minute=0, second=0, microsecond=0)
    if to_at is None:
        to_at = start + timedelta(hours=12)
    if to_at < start:
        raise HTTPException(status_code=400, detail="Invalid time range: 'to' must be after 'from'")

    items: list[WeatherHour] = []
    current = start
    i = 0
    while current <= to_at:
        items.append(
            WeatherHour(
                at=current,
                condition="cloudy" if i % 3 else "partly_cloudy",
                icon_code="cloudy" if i % 3 else "partlycloudy",
                temperature_c=16.5 + (i % 6),
                rainfall_mm=0.4 if i % 4 == 0 else 0.0,
                wind_mps=3.0 + (i % 3),
                wind_deg=float((180 + i * 20) % 360),
                humidity_percent=70.0 - i,
                pressure_hpa=1011.0,
                precipitation_probability_percent=35.0,
                cloud_coverage_percent=62.0,
                uv_index=0.0,
            )
        )
        current += timedelta(hours=1)
        i += 1
    return items


def _build_daily_weather(days: int, sunrise_at: datetime | None = None, sunset_at: datetime | None = None) -> list[WeatherDay]:
    base = datetime.now(UTC).date()
    entries: list[WeatherDay] = []
    for i in range(days):
        day_date = base + timedelta(days=i)
        # `sun.sun`'s next_rising/next_setting are each just the single next occurrence,
        # not "today's" by definition - after today's sunrise has already passed,
        # next_rising is tomorrow's. Place each on whichever day its own date actually
        # falls on instead of assuming both belong to day 0, otherwise a same-day sunset
        # is fine but the (already-passed) sunrise for today reads as missing entirely
        # instead of showing up correctly on tomorrow's entry.
        entries.append(
            WeatherDay(
                date=day_date,
                condition="partly_cloudy" if i % 2 == 0 else "rain",
                icon_code="partlycloudy" if i % 2 == 0 else "rainy",
                min_temp_c=11.0 + i * 0.4,
                max_temp_c=18.0 + i * 0.5,
                rainfall_mm=0.0 if i % 2 == 0 else 2.5,
                wind_mps=3.5 + (i % 4),
                wind_deg=float((170 + i * 15) % 360),
                humidity_percent=64.0,
                pressure_hpa=1010.0,
                precipitation_probability_percent=40.0 if i % 2 else 20.0,
                cloud_coverage_percent=58.0,
                uv_index=1.0,
                sunrise_at=sunrise_at if sunrise_at is not None and sunrise_at.date() == day_date else None,
                sunset_at=sunset_at if sunset_at is not None and sunset_at.date() == day_date else None,
            )
        )
    return entries


async def _build_weather_overview(hours: int, days: int) -> WeatherOverview:
    current_live = await ha.get_weather_current()
    hourly_live = await ha.get_weather_hourly()
    daily_live = await ha.get_weather_daily()
    sun_times = await ha.get_sun_times()
    sunrise_at = sun_times.get("next_rising")
    sunset_at = sun_times.get("next_setting")

    current = WeatherCurrent(**current_live) if current_live else _build_current_weather()

    if hourly_live:
        hourly = [WeatherHour(**item) for item in hourly_live[:hours]]
    else:
        start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        hourly = _build_hourly_weather(start, start + timedelta(hours=hours - 1))

    if daily_live:
        daily = [WeatherDay(**item) for item in daily_live[:days]]
    else:
        daily = _build_daily_weather(days, sunrise_at=sunrise_at, sunset_at=sunset_at)

    return WeatherOverview(current=current, hourly=hourly, daily=daily)


def _get_favorites_for_user(user: str) -> HomeFavorites:
    favorites = state_store.get_home_favorites(user)
    if favorites:
        return HomeFavorites(**favorites)
    seeded = HomeFavorites(room_ids_ordered=[], device_ids_ordered=[])
    state_store.set_home_favorites(user, seeded.room_ids_ordered, seeded.device_ids_ordered)
    return seeded


# ---------------------------------------------------------------------------
# Uautentiserte ruter
# ---------------------------------------------------------------------------

@app.get("/health", tags=["meta"])
async def health() -> dict:
    return {"status": "ok"}


@app.get("/discovery", response_model=discovery.DiscoveryInfo, tags=["meta"], operation_id="getDiscoveryInfo")
async def get_discovery_info() -> discovery.DiscoveryInfo:
    """Uautentisert. Lar appen bekrefte et mDNS-treff eller en manuelt inntastet IP før noe
    vises for brukeren: hvilken installasjon dette er (`installation_id`), og om den er ny
    (`state="new"`, vis «Sett opp») eller satt opp (`"ready"`, vis «Logg inn»). Inneholder
    bevisst ingen persondata - se discovery.py."""
    return _discovery_info()


# ---------------------------------------------------------------------------
# HA-proxy ruter – krever JWT
# ---------------------------------------------------------------------------

@app.get("/areas", tags=["smarthjem"])
async def get_areas(user: CurrentUser) -> list:
    """Returnerer HA sitt romregister (AreaRegistry)."""
    try:
        return await ha.get_areas()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")


@app.get("/systems/{systemId}/areas", tags=["app"], operation_id="getSystemAreas")
async def get_system_areas(systemId: str, user: CurrentUser) -> list:
    """App-orientert alias for romregisteret innenfor et system."""
    _get_system_or_404(systemId)
    try:
        return await ha.get_areas()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")


def _public_device(device: dict, icon_overrides: dict[str, str] | None = None) -> dict:
    """Strips internal-only fields before a device goes out over the app-facing API, and
    merges in the gateway's own icon override (`system_device_icons` - the one thing HA's
    DeviceRegistry has no field for at all, see `state_store.list_device_icons`).

    `entities` (raw HA entity_id/platform/attributes) and `_config_entries` are still
    computed by `ha.get_devices()` and used internally - to build `capabilities_obj`/resolve
    capability writes, and to attempt `DELETE .../devices/{deviceId}` respectively - the app
    itself should never see either. See `docs/api/capability-model-proposal.md` in the app
    repo. The legacy `/devices` proxy (tag "smarthjem") is left untouched - it's documented
    as raw HA diagnostics, not an app-facing contract, so it gets no icon override either.
    """
    public = dict(device)
    public.pop("entities", None)
    public.pop("_config_entries", None)
    public.pop("_zha_ieee", None)
    public["icon"] = (icon_overrides or {}).get(device.get("id"))
    return public


@app.get("/devices", tags=["smarthjem"])
async def get_devices(user: CurrentUser) -> list:
    """
    Returnerer HA sitt enhetsregister (DeviceRegistry).
    TODO (ticket 0.7): filtrer interne felt og kartlegg ID-er.
    """
    try:
        return await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")


@app.get("/systems/{systemId}/devices", tags=["app"], operation_id="getSystemDevices")
async def get_system_devices(systemId: str, user: CurrentUser) -> list:
    """App-orientert device-listing for et system."""
    _get_system_or_404(systemId)
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
    icon_overrides = state_store.list_device_icons(systemId)
    return [_public_device(device, icon_overrides) for device in devices]


@app.get("/systems/{systemId}/devices/{deviceId}", tags=["app"], operation_id="getSystemDevice")
async def get_system_device(systemId: str, deviceId: str, user: CurrentUser) -> dict:
    """Returnerer én app-orientert enhet."""
    _get_system_or_404(systemId)
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    for device in devices:
        if device.get("id") == deviceId:
            return _public_device(device, state_store.list_device_icons(systemId))
    raise HTTPException(status_code=404, detail="Device not found")


class PatchDeviceRequest(BaseModel):
    """Send only the fields you want to change - all optional, same `model_fields_set`
    pattern as `PatchRoomRequest`. `name`/`area_id` are written straight through to HA's own
    DeviceRegistry (`ha.update_device`); `icon` is the one gateway-owned field (HA has no
    device-level icon), stored in `system_device_icons`. `area_id: null` clears the device's
    room assignment in HA."""

    name: str | None = None
    icon: str | None = None
    area_id: str | None = None


@app.patch(
    "/systems/{systemId}/devices/{deviceId}",
    tags=["app"],
    operation_id="patchSystemDevice",
)
async def patch_system_device(
    systemId: str, deviceId: str, body: PatchDeviceRequest, user: CurrentUser
) -> dict:
    """Renames a device, changes its room, and/or overrides its icon. See `PatchDeviceRequest`."""
    _get_system_or_404(systemId)
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    if not any(device.get("id") == deviceId for device in devices):
        raise HTTPException(status_code=404, detail="Device not found")

    ha_fields: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name must not be empty")
        ha_fields["name_by_user"] = name
    if "area_id" in body.model_fields_set:
        if body.area_id is not None:
            areas = await ha.get_areas()
            if not any(area["area_id"] == body.area_id for area in areas):
                raise HTTPException(status_code=404, detail="Room not found")
        ha_fields["area_id"] = body.area_id

    if ha_fields:
        try:
            await ha.update_device(deviceId, ha_fields)
        except ha.HACommandError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    if "icon" in body.model_fields_set:
        state_store.set_device_icon(systemId, deviceId, body.icon)

    try:
        refreshed_devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
    refreshed_device = next((d for d in refreshed_devices if d.get("id") == deviceId), None)
    if refreshed_device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return _public_device(refreshed_device, state_store.list_device_icons(systemId))


ZHA_REMOVE_TIMEOUT_SECONDS = 30
ZHA_REMOVE_POLL_INTERVAL_SECONDS = 0.5
ZHA_REMOVE_POLL_ATTEMPTS = 20


async def _remove_zha_device(device_id: str, ieee: str) -> None:
    """Fjerner en Zigbee-enhet fra ZHA (og dermed fra nettverket og HA sitt DeviceRegistry).

    ZHA implementerer ikke HA sin generelle `remove_config_entry`-sletting, så den vanlige
    veien i `delete_system_device` gir alltid 400 for Zigbee-enheter. `zha.remove` sender ZDO
    Leave til enheten; en batteridrevet enhet som sover får ikke med seg Leave, men slettes
    likevel fra koordinatoren og må tilbakestilles før den kan pares på nytt. ZHA fjerner
    registeroppføringen asynkront, så vi venter til den er borte før vi svarer."""
    try:
        zha_info = await ha.get_zha_device(ieee)
    except ha.HACommandError:
        zha_info = {}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
    if zha_info.get("active_coordinator"):
        raise HTTPException(status_code=400, detail="The Zigbee coordinator can't be deleted")

    try:
        await asyncio.wait_for(ha.remove_zha_device(ieee), timeout=ZHA_REMOVE_TIMEOUT_SECONDS)
    except ha.HACommandError as exc:
        raise HTTPException(status_code=400, detail=f"Device could not be deleted: {exc}")
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Zigbee removal timed out - try again")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    for _ in range(ZHA_REMOVE_POLL_ATTEMPTS):
        try:
            remaining = await ha.get_devices()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
        if not any(d.get("id") == device_id for d in remaining):
            logger.info("Zigbee-enhet fjernet fra ZHA [device=%s, ieee=%s]", device_id, ieee)
            return
        await asyncio.sleep(ZHA_REMOVE_POLL_INTERVAL_SECONDS)
    raise HTTPException(
        status_code=504,
        detail="Zigbee removal was sent, but the device is still registered - refresh in a moment",
    )


@app.delete(
    "/systems/{systemId}/devices/{deviceId}",
    tags=["app"],
    operation_id="deleteSystemDevice",
)
async def delete_system_device(systemId: str, deviceId: str, user: CurrentUser) -> dict:
    """Zigbee (ZHA) devices are removed through ZHA itself (`_remove_zha_device`: leaves the
    Zigbee network and disappears from HA's DeviceRegistry). All other devices are removed from
    HA one config-entry unlink at a time (see
    `ha.remove_device_config_entry`) - the same mechanism HA's own frontend uses for its
    "Delete device" button. `400` if the device has no config entries to unlink (nothing this
    endpoint can do - HA gave the gateway no removable ownership to release) or if HA's
    owning integration refuses every unlink attempt (some integrations don't support device
    removal at all); the device is left exactly as it was in either case, not partially
    modified."""
    _get_system_or_404(systemId)
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    device = next((d for d in devices if d.get("id") == deviceId), None)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    if device.get("_zha_ieee"):
        await _remove_zha_device(deviceId, device["_zha_ieee"])
        state_store.set_device_icon(systemId, deviceId, None)
        # En slettet bryter etterlater kanalgrupper - rydd dem bort (best-effort)
        await switch_bindings.remove_switch(state_store, systemId, deviceId)
        # ...og en slettet målenhet skal ikke stå igjen som mål i en bryterkanal
        state_store.remove_switch_target(systemId, deviceId)
        return {"deleted": True}

    config_entry_ids = list(device.get("_config_entries") or [])
    if not config_entry_ids:
        raise HTTPException(
            status_code=400,
            detail="Device has no removable integration entries - it can't be deleted from the app",
        )

    errors: list[str] = []
    for config_entry_id in config_entry_ids:
        try:
            await ha.remove_device_config_entry(deviceId, config_entry_id)
        except ha.HACommandError as exc:
            errors.append(str(exc))

    remaining_devices = await ha.get_devices()
    still_exists = any(d.get("id") == deviceId for d in remaining_devices)
    if still_exists:
        raise HTTPException(
            status_code=400,
            detail=f"Device could not be deleted: {'; '.join(errors) if errors else 'HA declined removal'}",
        )

    state_store.set_device_icon(systemId, deviceId, None)
    return {"deleted": True}


class StartZigbeePairingRequest(BaseModel):
    duration_seconds: int = Field(default=ZIGBEE_DEFAULT_DURATION, ge=1, le=ZIGBEE_MAX_DURATION)


async def _enrich_pairing_session(systemId: str, session: dict) -> dict:
    """Legger app-enheten (`_public_device`, samme form som `GET .../devices/{deviceId}`) på
    hver ferdig parede enhet, så appen kan gå rett videre til navn/rom/ikon uten et ekstra kall.
    Best-effort: hvis HA ikke svarer, får enheten `device: null` og appen kan hente den senere."""
    devices = session.get("devices") or []
    ready_ids = {d["device_id"] for d in devices if d.get("device_id")}
    by_id: dict[str, dict] = {}
    if ready_ids:
        try:
            icon_overrides = state_store.list_device_icons(systemId)
            for device in await ha.get_devices():
                if device.get("id") in ready_ids:
                    by_id[device["id"]] = _public_device(device, icon_overrides)
        except Exception as exc:
            logger.warning("Kunne ikke hente parede enheter fra HA: %s", exc)
    for paired in devices:
        paired["device"] = by_id.get(paired.get("device_id"))
    return session


@app.post(
    "/systems/{systemId}/zigbee/pairing",
    tags=["app"],
    operation_id="startZigbeePairing",
)
async def start_zigbee_pairing(
    systemId: str, account: CurrentAccount, body: StartZigbeePairingRequest | None = None
) -> dict:
    """Åpner Zigbee-nettverket for nye enheter i `duration_seconds` (standard 120, maks 254).
    Idempotent mens vinduet er åpent. Poll `GET` for fremdrift. Krever eier/admin eller
    `devices:manage`."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    duration = (body or StartZigbeePairingRequest()).duration_seconds
    return await _start_pairing(systemId, account, duration, purpose=None)


async def _recompile_automation(system_id: str, automation_id: str) -> None:
    automation = state_store.get_automation(system_id, automation_id)
    if automation is None:
        return
    fields = await _compile_and_sync_automation(system_id, automation)
    state_store.patch_automation(system_id, automation_id, fields)


async def _replace_device(system_id: str, old_id: str, new_id: str, replaced_by: str | None) -> dict:
    return await device_replacement.replace(
        state_store,
        system_id,
        old_id,
        new_id,
        remove_device=_remove_zha_device,
        recompile_automation=_recompile_automation,
        replaced_by=replaced_by,
    )


async def _on_paired_device_ready(system_id: str, device_id: str, already_known: bool) -> None:
    """Kjøres for hver enhet som blir ferdig intervjuet i en paringsøkt.

    - Reparer: enheten kom tilbake (samme IEEE) -> legg inn grupper/bindinger på nytt. En annen,
      ny enhet -> `different_device`, så appen kan tilby «Erstatt med denne?».
    - Erstatt: første nye enhet tar plassen til den gamle. Kommer den gamle tilbake i stedet,
      er det en reparasjon.
    - Ellers (og for enheter formålet ikke gjelder): forhåndsbinding av brytere, tvunget, så en
      bryter som pares på nytt etter fabrikkreset får bindingene sine tilbake.
    """
    purpose = pairing_manager.purpose
    if purpose is not None and purpose.get("status") == "waiting":
        target = purpose["device_id"]
        action: str | None = None
        if device_id == target:
            action = "repair"
        elif not already_known:
            action = "replace" if purpose["type"] == "replace" else "different_device"
        if action == "different_device":
            pairing_manager.update_purpose(status="different_device", new_device_id=device_id)
        elif action is not None:
            pairing_manager.update_purpose(status="working", new_device_id=device_id)
            try:
                if action == "repair":
                    report = await device_replacement.repair(state_store, system_id, device_id)
                else:
                    report = await _replace_device(system_id, target, device_id, purpose.get("started_by"))
                pairing_manager.update_purpose(status="done", result=action, report=report)
            except (ReplacementError, HTTPException) as exc:
                pairing_manager.update_purpose(status="failed", error=exc.detail)
            except Exception as exc:  # noqa: BLE001 - skal aldri ta ned paringen
                logger.exception("Reparer/erstatt feilet [device=%s]", device_id)
                pairing_manager.update_purpose(status="failed", error=str(exc))
            # Jobben er gjort - ikke la nettverket stå åpent for andre enheter
            await pairing_manager.stop()
            return
    await switch_bindings.prebind(state_store, system_id, device_id)


async def _start_pairing(
    systemId: str, account: Any, duration: int, purpose: dict[str, Any] | None
) -> dict:
    pairing_manager.on_device_ready = lambda device_id, already_known: _on_paired_device_ready(
        systemId, device_id, already_known
    )
    try:
        known_ids = {d.get("id") for d in await ha.get_devices() if d.get("id")}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
    try:
        session = await pairing_manager.start(
            duration, started_by=account.id, known_device_ids=known_ids, purpose=purpose
        )
    except ZigbeePairingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return await _enrich_pairing_session(systemId, session)


async def _get_zigbee_device_or_error(device_id: str) -> dict:
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
    device = next((d for d in devices if d.get("id") == device_id), None)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.get("_zha_ieee"):
        raise HTTPException(status_code=400, detail="Only Zigbee devices can be repaired or replaced")
    return device


class RepairDeviceRequest(BaseModel):
    duration_seconds: int = Field(default=ZIGBEE_DEFAULT_DURATION, ge=1, le=ZIGBEE_MAX_DURATION)


class ReplaceDeviceRequest(BaseModel):
    # Satt: erstatt med en enhet som allerede er paret (svaret er rapporten). Utelatt: åpne
    # for paring - første nye enhet tar plassen (følg med via `GET .../zigbee/pairing`).
    new_device_id: str | None = None
    duration_seconds: int = Field(default=ZIGBEE_DEFAULT_DURATION, ge=1, le=ZIGBEE_MAX_DURATION)


@app.post(
    "/systems/{systemId}/devices/{deviceId}/repair",
    tags=["app"],
    operation_id="repairDevice",
)
async def repair_device(
    systemId: str, deviceId: str, account: CurrentAccount, body: RepairDeviceRequest | None = None
) -> dict:
    """Reparer en Zigbee-enhet: åpner for paring, brukeren tilbakestiller enheten og parer den
    på nytt. Når den samme enheten er tilbake, legges gruppemedlemskap og bryterbindinger inn
    igjen. Fremdrift: `GET .../zigbee/pairing` -> `purpose`. Se docs/api/app_api.md."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    await _get_zigbee_device_or_error(deviceId)
    purpose = {"type": "repair", "device_id": deviceId, "status": "waiting", "started_by": account.id}
    return await _start_pairing(systemId, account, (body or RepairDeviceRequest()).duration_seconds, purpose)


@app.post(
    "/systems/{systemId}/devices/{deviceId}/replace",
    tags=["app"],
    operation_id="replaceDevice",
)
async def replace_device(
    systemId: str, deviceId: str, account: CurrentAccount, body: ReplaceDeviceRequest | None = None
) -> dict:
    """Erstatt en Zigbee-enhet med en ny: den nye tar over navn, rom, bindinger/grupper,
    historikk (insights) og plassen i automasjoner, og den gamle fjernes fra nettverket."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    body = body or ReplaceDeviceRequest()
    await _get_zigbee_device_or_error(deviceId)
    if body.new_device_id:
        try:
            return await _replace_device(systemId, deviceId, body.new_device_id, account.id)
        except ReplacementError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    purpose = {"type": "replace", "device_id": deviceId, "status": "waiting", "started_by": account.id}
    return await _start_pairing(systemId, account, body.duration_seconds, purpose)


@app.get(
    "/systems/{systemId}/zigbee/pairing",
    tags=["app"],
    operation_id="getZigbeePairing",
)
async def get_zigbee_pairing(systemId: str, account: CurrentAccount) -> dict:
    """Gjeldende (eller siste) paringsøkt. `404` hvis ingen økt er startet siden gateway-start."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    session = pairing_manager.snapshot()
    if session is None:
        raise HTTPException(status_code=404, detail="No pairing session")
    return await _enrich_pairing_session(systemId, session)


@app.delete(
    "/systems/{systemId}/zigbee/pairing",
    tags=["app"],
    operation_id="stopZigbeePairing",
)
async def stop_zigbee_pairing(systemId: str, account: CurrentAccount) -> dict:
    """Avbryter paring og lukker join-vinduet umiddelbart. Trygt å kalle uten aktiv økt."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    session = await pairing_manager.stop()
    if session is None:
        return {"state": "idle", "devices": []}
    return await _enrich_pairing_session(systemId, session)


# ---------------------------------------------------------------------------
# Direkte binding (bryter -> enheter/gruppe) og enhetsgrupper - se switch_bindings.py og
# docs/api/app_api.md#switch-bindings
# ---------------------------------------------------------------------------

def _binding_http_error(exc: BindingError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _parse_group_id(group_id: str) -> int:
    try:
        return int(group_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Device group not found")


@app.get(
    "/systems/{systemId}/devices/{deviceId}/bindings",
    tags=["app"],
    operation_id="getSwitchBindings",
)
async def get_switch_bindings(systemId: str, deviceId: str, user: CurrentUser) -> dict:
    """Kanalene på en bryter og hva hver kanal styrer direkte. Poll denne mens appen viser
    vekke-animasjonen: `status` går fra `pending` til `bound` når bryteren har bekreftet."""
    _get_system_or_404(systemId)
    try:
        return await switch_bindings.describe(state_store, systemId, deviceId)
    except BindingError as exc:
        raise _binding_http_error(exc)


@app.get(
    "/systems/{systemId}/devices/{deviceId}/bindings/candidates",
    tags=["app"],
    operation_id="getSwitchBindingCandidates",
)
async def get_switch_binding_candidates(systemId: str, deviceId: str, user: CurrentUser) -> dict:
    """Enheter (lys, relé, plugger) og enhetsgrupper bryteren kan bindes mot."""
    _get_system_or_404(systemId)
    try:
        return await switch_bindings.candidates(state_store, systemId, deviceId)
    except BindingError as exc:
        raise _binding_http_error(exc)


class SetSwitchBindingRequest(BaseModel):
    """Enten `device_ids` (én eller flere enheter) eller `group_id` (en enhetsgruppe)."""

    device_ids: list[str] | None = None
    group_id: str | None = None

    model_config = {"json_schema_extra": {"example": {"device_ids": ["a1b2c3"]}}}


@app.put(
    "/systems/{systemId}/devices/{deviceId}/bindings/{channel}",
    tags=["app"],
    operation_id="setSwitchBinding",
)
async def set_switch_binding(
    systemId: str, deviceId: str, channel: int, body: SetSwitchBindingRequest, account: CurrentAccount
) -> dict:
    """Binder en bryterkanal mot enheter eller en enhetsgruppe. Svarer med hele bryteren
    (samme form som `GET .../bindings`). Er kanalen `pending`, må bryteren vekkes."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    if (body.group_id is None) == (body.device_ids is None):
        raise HTTPException(status_code=400, detail="Send either device_ids or group_id")
    if body.device_ids is not None and not body.device_ids:
        raise HTTPException(status_code=400, detail="device_ids must not be empty - use DELETE to unbind")
    try:
        return await switch_bindings.set_channel(
            state_store,
            systemId,
            deviceId,
            channel,
            device_ids=body.device_ids,
            group_id=_parse_group_id(body.group_id) if body.group_id is not None else None,
        )
    except BindingError as exc:
        raise _binding_http_error(exc)


@app.delete(
    "/systems/{systemId}/devices/{deviceId}/bindings/{channel}",
    tags=["app"],
    operation_id="deleteSwitchBinding",
)
async def delete_switch_binding(systemId: str, deviceId: str, channel: int, account: CurrentAccount) -> dict:
    """Kanalen styrer ingenting lenger direkte. Bryteren trenger ikke vekkes."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    try:
        return await switch_bindings.set_channel(state_store, systemId, deviceId, channel, device_ids=[])
    except BindingError as exc:
        raise _binding_http_error(exc)


class CreateDeviceGroupRequest(BaseModel):
    name: str
    device_ids: list[str] = Field(default_factory=list)


class PatchDeviceGroupRequest(BaseModel):
    name: str | None = None
    device_ids: list[str] | None = None


@app.get("/systems/{systemId}/device-groups", tags=["app"], operation_id="getDeviceGroups")
async def get_device_groups(systemId: str, user: CurrentUser) -> list:
    """Enhetsgrupper (`kind: user`) og systemgenererte bryterkanalgrupper (`kind: system`)."""
    _get_system_or_404(systemId)
    try:
        return await switch_bindings.list_groups(state_store, systemId)
    except BindingError as exc:
        raise _binding_http_error(exc)


@app.post("/systems/{systemId}/device-groups", tags=["app"], operation_id="createDeviceGroup", status_code=201)
async def create_device_group(systemId: str, body: CreateDeviceGroupRequest, account: CurrentAccount) -> dict:
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    try:
        return await switch_bindings.create_group(state_store, systemId, body.name, body.device_ids)
    except BindingError as exc:
        raise _binding_http_error(exc)


@app.patch("/systems/{systemId}/device-groups/{groupId}", tags=["app"], operation_id="patchDeviceGroup")
async def patch_device_group(
    systemId: str, groupId: str, body: PatchDeviceGroupRequest, account: CurrentAccount
) -> dict:
    """Endrer navn og/eller medlemmer. Brytere som følger gruppen oppdateres automatisk."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    try:
        return await switch_bindings.update_group(
            state_store, systemId, _parse_group_id(groupId), name=body.name, device_ids=body.device_ids
        )
    except BindingError as exc:
        raise _binding_http_error(exc)


@app.delete("/systems/{systemId}/device-groups/{groupId}", tags=["app"], operation_id="deleteDeviceGroup")
async def delete_device_group(systemId: str, groupId: str, account: CurrentAccount) -> dict:
    """`409` hvis en bryterkanal følger gruppen."""
    _get_system_or_404(systemId)
    accounts.require_manage_devices(account)
    try:
        await switch_bindings.delete_group(state_store, systemId, _parse_group_id(groupId))
    except BindingError as exc:
        raise _binding_http_error(exc)
    return {"deleted": True}


class SetCapabilityValueRequest(BaseModel):
    value: bool | int | float | str

    model_config = {"json_schema_extra": {"example": {"value": 0.7}}}


@app.put(
    "/systems/{systemId}/devices/{deviceId}/capabilities/{capabilityId}",
    tags=["app"],
    operation_id="setDeviceCapabilityValue",
)
async def set_device_capability_value(
    systemId: str,
    deviceId: str,
    capabilityId: str,
    body: SetCapabilityValueRequest,
    user: CurrentUser,
) -> dict:
    """Skriver én capability-verdi til en enhet - erstatter `/services/call` som app-flate.

    Appen trenger ikke kjenne HA sitt domene/service-vokabular; `resolve_capability_command`
    i `capabilities.py` gjør oversettelsen internt. Se
    `docs/api/capability-model-proposal.md` i app-repoet for bakgrunn.
    """
    _get_system_or_404(systemId)
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    device = next((d for d in devices if d.get("id") == deviceId), None)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    capability = (device.get("capabilities_obj") or {}).get(capabilityId)
    if capability is None:
        raise HTTPException(status_code=404, detail="Capability not found on device")
    if not capability.get("setable"):
        raise HTTPException(status_code=400, detail="Capability is not setable")

    try:
        command = resolve_capability_command(device.get("entities") or [], capabilityId, body.value)
    except CapabilityError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        await ha.call_service(command["domain"], command["service"], command["service_data"])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA service-kall feilet: {exc}")

    # Hent ferske data slik at responsen reflekterer faktisk tilstand fremfor en optimistisk
    # gjetning - HA-servicekall er fire-and-forget, ikke request/response med ny state.
    try:
        refreshed_devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    refreshed_device = next((d for d in refreshed_devices if d.get("id") == deviceId), None)
    updated_capability = (refreshed_device or {}).get("capabilities_obj", {}).get(capabilityId)
    if updated_capability is None:
        raise HTTPException(status_code=502, detail="Capability missing from device after write")
    return updated_capability


class SetDeviceSettingRequest(BaseModel):
    # `None` for action-innstillinger (knapper) - verdien ignoreres da.
    value: bool | int | float | str | None = None

    model_config = {"json_schema_extra": {"example": {"value": 21.5}}}


@app.put(
    "/systems/{systemId}/devices/{deviceId}/settings/{settingId}",
    tags=["app"],
    operation_id="setDeviceSettingValue",
)
async def set_device_setting_value(
    systemId: str,
    deviceId: str,
    settingId: str,
    body: SetDeviceSettingRequest,
    user: CurrentUser,
) -> dict:
    """Endrer én enhetsinnstilling (`device.settings[]`) og returnerer den oppdaterte innstillingen.

    Innstillinger er HA sine config-entiteter (bryter/tall/valg/knapp) - se `device_settings.py`.
    Verdien valideres mot innstillingens type, min/maks og gyldige valg før den sendes til HA.
    """
    _get_system_or_404(systemId)
    try:
        devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    device = next((d for d in devices if d.get("id") == deviceId), None)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    try:
        command = resolve_setting_command(device.get("entities") or [], settingId, body.value)
    except KeyError:
        raise HTTPException(status_code=404, detail="Setting not found on device")
    except SettingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    logger.info(
        "Enhetsinnstilling endres",
        extra={"device_id": deviceId, "setting_id": settingId, "user": user},
    )
    try:
        await ha.call_service(command["domain"], command["service"], command["service_data"])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA service-kall feilet: {exc}")

    try:
        refreshed_devices = await ha.get_devices()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")
    refreshed_device = next((d for d in refreshed_devices if d.get("id") == deviceId), None)
    updated = next((s for s in (refreshed_device or {}).get("settings", []) if s.get("id") == settingId), None)
    if updated is None:
        raise HTTPException(status_code=502, detail="Setting missing from device after write")
    return updated


@app.get("/states", tags=["smarthjem"])
async def get_states(user: CurrentUser) -> list:
    """
    Returnerer alle entity-tilstander fra HA (poll-basert i Sprint 0).
    TODO (ticket 0.6): filtrer/mapper entity_id slik at HA-interne ID-er ikke eksponeres direkte.
    TODO (Sprint 1): erstattes/suppleres med WebSocket-push fra Gateway til appen.
    """
    try:
        return await ha.get_states()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")


class ServiceCallRequest(BaseModel):
    domain: str
    service: str
    service_data: dict = {}

    model_config = {"json_schema_extra": {"example": {
        "domain": "light",
        "service": "turn_on",
        "service_data": {"entity_id": "light.stue", "brightness_pct": 80},
    }}}


@app.post("/services/call", tags=["smarthjem"])
async def call_service(body: ServiceCallRequest, user: CurrentUser) -> dict:
    """Kall et HA-service for å styre en enhet (slå av/på, endre verdi osv.)."""
    try:
        result = await ha.call_service(body.domain, body.service, body.service_data)
        return {"ok": True, "result": result}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA service-kall feilet: {exc}")


# ---------------------------------------------------------------------------
# App-orienterte ruter (Sprint 0 draft)
# ---------------------------------------------------------------------------

@app.get("/me", response_model=UserProfile, tags=["app"], operation_id="getMe")
async def get_me(user: CurrentUser) -> UserProfile:
    return _user_profile_for(user)


# ---------------------------------------------------------------------------
# Kontoer (Sprint 1 - se app/accounts.py og
# docs/api/user-accounts-and-connectivity-proposal.md i app-repoet)
# ---------------------------------------------------------------------------


class AccountSetupStatus(BaseModel):
    owner_exists: bool
    # `true` = `POST /accounts/setup` krever `claim_token` (oppsettkoden fra konsollen /
    # `docker logs` / QR). Appen viser da kodefeltet i oppsettskjemaet.
    claim_required: bool = True


@app.get(
    "/accounts/setup-status",
    response_model=AccountSetupStatus,
    tags=["accounts"],
    operation_id="getAccountSetupStatus",
)
async def get_account_setup_status() -> AccountSetupStatus:
    """Uautentisert - appen bruker denne til å avgjøre om førstegangsoppsettet (eierkonto uten
    cloud) skal vises, eller om den vanlige innloggingen skal vises."""
    default_system = _list_systems()[0]
    return AccountSetupStatus(
        owner_exists=accounts.has_owner_account(default_system.id),
        claim_required=setup_claim.claim_required(),
    )


@app.get(
    "/accounts/profiles",
    response_model=list[accounts.AccountProfile],
    tags=["accounts"],
    operation_id="listAccountProfiles",
)
async def list_account_profiles() -> list[accounts.AccountProfile]:
    """Uautentisert, bevisst minimal profilvisning for appens profilvelger - se
    `accounts.AccountProfile`. En PIN-konto kan per definisjon ikke autentisere seg for å slå
    opp kontolisten først."""
    default_system = _list_systems()[0]
    return accounts.list_profiles(default_system.id)


@app.post(
    "/accounts/setup",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="setupOwnerAccount",
)
async def setup_owner_account(body: accounts.OwnerSetupRequest) -> accounts.AccountSummary:
    """Førstegangsoppsett - **ikke** bak `CurrentAccount`, siden det per definisjon ikke finnes
    noen konto å autentisere med ennå. Selvbegrensende: `accounts.create_owner_account` avviser
    med 409 hvis systemet allerede har en eierkonto. Dette er "fortsett uten konto"-flyten -
    appen kan settes opp fullt ut uten at noen cloud-konto noensinne er involvert."""
    default_system = _list_systems()[0]
    # Eier finnes allerede -> la create_owner_account gi 409 uten å bruke opp kodeforsøk.
    if not accounts.has_owner_account(default_system.id):
        try:
            claim_manager.verify(body.claim_token)
        except setup_claim.ClaimError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    created = await accounts.create_owner_account(
        system_id=default_system.id,
        username=body.username,
        password=body.password,
        display_name=body.display_name,
    )
    claim_manager.consume()
    # `st=new` -> `st=ready` i mDNS-annonsen med en gang, ikke først ved neste intervall -
    # ellers kan en annen telefon på nettet fortsatt få «Sett opp» i opptil ett minutt.
    await discovery_advertiser.refresh()
    return created


@app.get(
    "/accounts",
    response_model=list[accounts.AccountSummary],
    tags=["accounts"],
    operation_id="listAccounts",
)
async def list_accounts(account: CurrentAccount) -> list[accounts.AccountSummary]:
    accounts.require_manage_accounts(account)
    default_system = _list_systems()[0]
    return accounts.list_accounts(default_system.id)


@app.post(
    "/accounts",
    response_model=accounts.AccountSummary,
    status_code=201,
    tags=["accounts"],
    operation_id="createMemberAccount",
)
async def create_member_account(
    body: accounts.MemberCreateRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    """Oppretter en barn-/gjestekonto (PIN-basert). Krever eierkonto eller
    `accounts:manage`-permission - se `accounts.require_manage_accounts`."""
    accounts.require_manage_accounts(account)
    default_system = _list_systems()[0]
    return await accounts.create_member_account(
        system_id=default_system.id,
        display_name=body.display_name,
        pin=body.pin,
        role=body.role,
        permissions=body.permissions,
    )


# --- "Min konto" (selvbetjening på egen konto) ---
#
# Denne blokken MÅ stå før de parametriserte /accounts/{accountId}-rutene under - FastAPI/
# Starlette matcher ruter i registreringsrekkefølge, og "me" ville ellers blitt tolket som en
# bokstavelig accountId av f.eks. `DELETE /accounts/{accountId}` (samme metode, samme
# segmentantall som `DELETE /accounts/me`).


@app.get("/accounts/me", response_model=accounts.AccountSummary, tags=["accounts"], operation_id="getMyAccount")
async def get_my_account(account: CurrentAccount) -> accounts.AccountSummary:
    return account


@app.patch("/accounts/me", response_model=accounts.AccountSummary, tags=["accounts"], operation_id="updateMyAccount")
async def update_my_account(
    body: accounts.ProfileUpdateRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    return accounts.update_profile(account.id, body.model_dump(exclude_unset=True))


@app.post(
    "/accounts/me/password",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="changeMyPassword",
)
async def change_my_password(
    body: accounts.PasswordChangeRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    return accounts.change_password(account.id, body.current_password, body.new_password)


@app.post(
    "/accounts/me/pin",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="changeMyPin",
)
async def change_my_pin(body: accounts.PinChangeRequest, account: CurrentAccount) -> accounts.AccountSummary:
    return accounts.change_pin(account.id, body.current_pin, body.new_pin)


@app.delete("/accounts/me", status_code=204, tags=["accounts"], operation_id="deleteMyAccount")
async def delete_my_account(account: CurrentAccount) -> None:
    accounts.delete_own_account(account.id)


@app.put(
    "/accounts/me/avatar",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="setMyAvatar",
)
async def set_my_avatar(account: CurrentAccount, file: UploadFile = File(...)) -> accounts.AccountSummary:
    content = await file.read()
    return accounts.save_avatar(account.id, content, file.content_type or "")


@app.delete(
    "/accounts/me/avatar",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="deleteMyAvatar",
)
async def delete_my_avatar(account: CurrentAccount) -> accounts.AccountSummary:
    return accounts.delete_avatar(account.id)


# --- Kontoadministrasjon (andre kontoer enn egen - "Brukere"-siden) ---


@app.delete("/accounts/{accountId}", status_code=204, tags=["accounts"], operation_id="deleteAccount")
async def delete_account(accountId: str, account: CurrentAccount) -> None:
    accounts.require_manage_accounts(account)
    default_system = _list_systems()[0]
    if not accounts.delete_account(default_system.id, accountId):
        raise HTTPException(status_code=404, detail="Konto ikke funnet")


@app.patch(
    "/accounts/{accountId}/active",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="setAccountActive",
)
async def set_account_active(
    accountId: str, body: accounts.ActiveStateRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    """Deaktiver/reaktiver en konto (kan ikke logge inn mens deaktivert) - se
    `accounts.set_active`. Kan ikke brukes på eierkontoen eller egen konto."""
    return accounts.set_active(account, accountId, body.is_active)


@app.patch(
    "/accounts/{accountId}/role",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="setAccountRole",
)
async def set_account_role(
    accountId: str, body: accounts.RoleUpdateRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    """Endrer rolle-visningsnivået - se `accounts.update_role`. Selve eierskapet
    (`is_owner`) flyttes kun via `.../transfer-ownership`, ikke her."""
    return accounts.update_role(account, accountId, body.role)


@app.patch(
    "/accounts/{accountId}/permissions",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="setAccountPermissions",
)
async def set_account_permissions(
    accountId: str, body: accounts.PermissionsUpdateRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    """Setter kontoens fulle `permissions`-liste - backer appens "Rettigheter"-undermeny på
    Brukere-siden (i dag en enkel `room:<roomId>`-liste, se `accounts.update_permissions`)."""
    return accounts.update_permissions(account, accountId, body.permissions)


@app.post(
    "/accounts/{accountId}/transfer-ownership",
    response_model=accounts.AccountSummary,
    tags=["accounts"],
    operation_id="transferOwnership",
)
async def transfer_ownership_route(
    accountId: str, body: accounts.TransferOwnershipRequest, account: CurrentAccount
) -> accounts.AccountSummary:
    """Kun eier kan kalle denne - se `accounts.transfer_ownership`. "Lokalt" - cloud-varianten
    nevnt i proposal-docen er ikke bygget (ingen cloud-konto finnes ennå)."""
    return await accounts.transfer_ownership(account, accountId, body.new_username, body.new_password)


@app.get("/accounts/{accountId}/avatar", tags=["accounts"], operation_id="getAccountAvatar")
async def get_account_avatar(accountId: str):
    """Uautentisert, samme begrunnelse som `/accounts/profiles` - profilbilder er ikke sensitiv
    data på et lokalt system, og innloggingens profilvelger trenger dem synlige før innlogging."""
    file_path = accounts.get_avatar_file_path(accountId)
    if not file_path:
        raise HTTPException(status_code=404, detail="Fant ikke profilbilde")
    return FileResponse(file_path)


@app.get("/systems", response_model=list[SystemSummary], tags=["app"], operation_id="getSystems")
async def get_systems(user: CurrentUser) -> list[SystemSummary]:
    return _list_systems()


@app.post("/systems/select", response_model=SelectSystemResponse, tags=["app"], operation_id="selectSystem")
async def select_system(body: SelectSystemRequest, user: CurrentUser) -> SelectSystemResponse:
    selected = _get_system_or_404(body.system_id)
    state_store.set_active_system(user, selected.id)
    return SelectSystemResponse(active_system=selected)


@app.patch("/systems/{systemId}", response_model=SystemSummary, tags=["app"], operation_id="updateSystem")
async def update_system(systemId: str, body: UpdateSystemRequest, user: CurrentUser) -> SystemSummary:
    """"Mitt system"-redigering: navn, ikon og lokasjon eies av gatewayen (SQLite), men
    lokasjon (latitude/longitude) pushes i tillegg best-effort til HA via
    `homeassistant.set_location` slik at HA sine egne automasjoner/soner (f.eks. sol opp/ned,
    tilstedeværelse) fortsatt stemmer med det brukeren setter i appen. Feiler HA-synken (HA
    nede, service ikke tilgjengelig), lagres endringen fortsatt lokalt i gatewayen - appen skal
    ikke miste brukerens endring bare fordi HA er utilgjengelig akkurat da."""
    _get_system_or_404(systemId)
    fields = body.model_dump(exclude_unset=True)
    updated_row = state_store.update_system(systemId, fields)
    if updated_row is None:
        raise HTTPException(status_code=404, detail="System not found")

    if "latitude" in fields or "longitude" in fields:
        lat, lon = updated_row.get("latitude"), updated_row.get("longitude")
        if lat is not None and lon is not None:
            try:
                await ha.call_service("homeassistant", "set_location", {"latitude": lat, "longitude": lon})
            except Exception as exc:
                logger.warning("Klarte ikke synke lokasjon til HA for system %s: %s", systemId, exc)

    return _row_to_system_summary(updated_row)


@app.get("/systems/{systemId}/network", response_model=NetworkStatus, tags=["app"], operation_id="getSystemNetwork")
async def get_system_network(systemId: str, user: CurrentUser) -> NetworkStatus:
    _get_system_or_404(systemId)
    return NetworkStatus(**await network.get_status())


@app.get(
    "/systems/{systemId}/network/wifi/scan",
    response_model=list[WifiNetwork],
    tags=["app"],
    operation_id="scanWifiNetworks",
)
async def scan_wifi_networks(systemId: str, user: CurrentUser) -> list[WifiNetwork]:
    _get_system_or_404(systemId)
    return [WifiNetwork(**item) for item in await network.scan_wifi_networks()]


@app.post(
    "/systems/{systemId}/network/wifi/connect",
    response_model=NetworkStatus,
    tags=["app"],
    operation_id="connectWifiNetwork",
)
async def connect_wifi_network(systemId: str, body: WifiConnectRequest, user: CurrentUser) -> NetworkStatus:
    _get_system_or_404(systemId)
    try:
        await network.connect_wifi(body.ssid, body.password)
    except network.WifiConnectError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return NetworkStatus(**await network.get_status())


@app.get("/systems/{systemId}/modes", response_model=list[SystemMode], tags=["app"], operation_id="getSystemModes")
async def get_system_modes(systemId: str, user: CurrentUser) -> list[SystemMode]:
    _get_system_or_404(systemId)
    return await _build_modes(systemId)


@app.post(
    "/systems/{systemId}/modes",
    response_model=SystemMode,
    status_code=201,
    tags=["app"],
    operation_id="createSystemMode",
)
async def create_system_mode(systemId: str, body: CreateModeRequest, user: CurrentUser) -> SystemMode:
    """Oppretter en ny, brukerdefinert modus. Appens modus-meny lar brukeren legge til egne
    moduser (Jobb, Ferie, ...) utover Namrons standardsett - dette er den ruten."""
    _get_system_or_404(systemId)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name must not be empty")

    _ensure_modes_seeded(systemId)
    mode_id = f"mode_{uuid4().hex[:10]}"
    created = state_store.create_mode(systemId, mode_id, name, body.icon, is_user_defined=True)

    try:
        await _sync_modes_to_ha(systemId)
    except Exception as exc:
        logger.warning("Klarte ikke synke moduser til HA etter opprettelse (system=%s): %s", systemId, exc)

    _, active_id = await _list_modes(systemId)
    return _to_system_mode(created, active_id)


@app.patch(
    "/systems/{systemId}/modes/{modeId}",
    response_model=SystemMode,
    tags=["app"],
    operation_id="patchSystemMode",
)
async def patch_system_mode(systemId: str, modeId: str, body: PatchModeRequest, user: CurrentUser) -> SystemMode:
    """Endrer navn og/eller ikon på en eksisterende modus (Namron-levert eller brukerdefinert -
    begge er redigerbare). Trenger ikke synke mot HA: entiteten lagrer kun modus-id-en, aldri
    visningsnavnet, så en omdøping kan aldri knekke en eksisterende HA-automasjon-trigger."""
    _get_system_or_404(systemId)
    _ensure_modes_seeded(systemId)

    fields: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name must not be empty")
        fields["name"] = name
    if "icon" in body.model_fields_set:
        fields["icon"] = body.icon

    updated = state_store.patch_mode(systemId, modeId, fields)
    if updated is None:
        raise HTTPException(status_code=404, detail="Mode not found")

    _, active_id = await _list_modes(systemId)
    return _to_system_mode(updated, active_id)


@app.delete(
    "/systems/{systemId}/modes/{modeId}",
    response_model=list[SystemMode],
    tags=["app"],
    operation_id="deleteSystemMode",
)
async def delete_system_mode(systemId: str, modeId: str, user: CurrentUser) -> list[SystemMode]:
    """Sletter en modus. Et system må alltid ha minst én modus. Hvis den slettede modusen var
    aktiv, faller vi tilbake til den nye første (etter rekkefølge) og forsøker å sette den som
    aktiv i HA også, slik at ingen automasjon blir stående og vente på en id som ikke finnes."""
    _get_system_or_404(systemId)
    _ensure_modes_seeded(systemId)

    modes = state_store.list_modes(systemId)
    if len(modes) <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the last remaining mode")
    if not any(mode["id"] == modeId for mode in modes):
        raise HTTPException(status_code=404, detail="Mode not found")

    state_store.delete_mode(systemId, modeId)

    try:
        await _sync_modes_to_ha(systemId)
    except Exception as exc:
        logger.warning("Klarte ikke synke moduser til HA etter sletting (system=%s): %s", systemId, exc)

    remaining_modes, active_id = await _list_modes(systemId)
    if active_id == modeId:
        fallback = remaining_modes[0]
        try:
            await ha.set_mode_state(fallback["id"])
        except Exception as exc:
            logger.warning("Klarte ikke sette fallback-modus i HA etter sletting (system=%s): %s", systemId, exc)
        state_store.set_active_mode(systemId, fallback["id"])
        active_id = fallback["id"]

    return [_to_system_mode(mode, active_id) for mode in remaining_modes]


@app.put(
    "/systems/{systemId}/modes/order",
    response_model=list[SystemMode],
    tags=["app"],
    operation_id="reorderSystemModes",
)
async def reorder_system_modes(systemId: str, body: ReorderModesRequest, user: CurrentUser) -> list[SystemMode]:
    """Setter visningsrekkefølgen i appen. Må inneholde nøyaktig systemets gjeldende sett med
    modus-id-er - ingen delvis reorder, ingen implisitt fjerning/tillegg via denne ruten."""
    _get_system_or_404(systemId)
    _ensure_modes_seeded(systemId)

    existing_ids = {mode["id"] for mode in state_store.list_modes(systemId)}
    submitted_ids = body.mode_ids_ordered
    if len(submitted_ids) != len(existing_ids) or set(submitted_ids) != existing_ids:
        raise HTTPException(
            status_code=400,
            detail="mode_ids_ordered must contain exactly the system's current mode ids",
        )

    state_store.reorder_modes(systemId, submitted_ids)
    return await _build_modes(systemId)


@app.put("/systems/{systemId}/mode", response_model=SystemMode, tags=["app"], operation_id="setSystemMode")
async def set_system_mode(systemId: str, body: SetSystemModeRequest, user: CurrentUser) -> SystemMode:
    """Setter AKTIV modus (ikke å forveksle med CRUD-rutene over som endrer modus-definisjonen
    selv). Skriver til HA og leser tilbake - HA-servicekall er fire-and-forget, se samme
    begrunnelse ved capability-skriving lenger ned i denne filen."""
    _get_system_or_404(systemId)
    modes, _ = await _list_modes(systemId)
    target = next((mode for mode in modes if mode["id"] == body.mode_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Mode not found")

    try:
        await ha.set_mode_state(target["id"])
        refreshed_state = await ha.get_mode_state()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")

    active_id = (refreshed_state or {}).get("state") or target["id"]
    state_store.set_active_mode(systemId, active_id)
    return _to_system_mode(target, active_id)


# Etasjer og rom (Settings > Rooms): HA sitt eget FloorRegistry/AreaRegistry er sannhetskilde
# for navn/ikon/floor-tilhørighet (se ha_client.py sine create_floor/create_area/...) - IKKE en
# egen gateway-tabell, slik moduser er. Målet er å gjenbruke mest mulig av det HA allerede har,
# fremfor å vedlikeholde en parallell kopi appen selv eier - se docs/api/app_api.md#floors-and-
# rooms for den fulle begrunnelsen og hvor vi bevisst avviker (rekkefølge på rom, og
# referanseintegritet floor_id -> floor, som HA selv ikke håndhever).
#
# Etasje-rekkefølge gjenbruker HA sitt eget `level`-felt (samme felt HA sin egen frontend
# sorterer etasjer på) - ingen egen rekkefølge-tabell for etasjer. Rom har intet tilsvarende
# felt i HA, så `system_room_order` i state_store.py er det ENESTE gatewayen selv lagrer her.
def _to_system_floor(floor: dict[str, Any]) -> SystemFloor:
    return SystemFloor(id=floor["floor_id"], name=floor["name"], icon=floor.get("icon"))


async def _list_floors_sorted() -> list[dict[str, Any]]:
    floors = await ha.get_floors()
    return sorted(floors, key=lambda floor: (floor.get("level") or 0, floor.get("name") or ""))


def _to_system_room(area: dict[str, Any]) -> SystemRoom:
    return SystemRoom(
        id=area["area_id"], name=area["name"], icon=area.get("icon"), floor_id=area.get("floor_id")
    )


async def _list_rooms_sorted(system_id: str) -> list[dict[str, Any]]:
    """Rom sortert etter gatewayens lagrede rekkefølge-overlay hvis den finnes, ellers etter
    (etasjenivå, navn) - samme fallback-idé som "sortert på etasje og navn" i den opprinnelige
    spec-en, før brukeren noensinne har dratt noe manuelt. Rom uten `floor_id` (HA tillater det)
    havner sist i fallback-sorteringen."""
    areas = await ha.get_areas()
    order = state_store.get_room_order(system_id)
    if order:
        position = {area_id: index for index, area_id in enumerate(order)}
        end_of_list = len(order)
        return sorted(
            areas,
            key=lambda area: (position.get(area["area_id"], end_of_list), area.get("name") or ""),
        )

    floors = await ha.get_floors()
    level_by_floor_id = {floor["floor_id"]: (floor.get("level") or 0) for floor in floors}
    return sorted(
        areas,
        key=lambda area: (level_by_floor_id.get(area.get("floor_id"), 10**6), area.get("name") or ""),
    )


@app.get("/systems/{systemId}/floors", response_model=list[SystemFloor], tags=["app"], operation_id="getSystemFloors")
async def get_system_floors(systemId: str, user: CurrentUser) -> list[SystemFloor]:
    _get_system_or_404(systemId)
    return [_to_system_floor(floor) for floor in await _list_floors_sorted()]


@app.post(
    "/systems/{systemId}/floors",
    response_model=SystemFloor,
    status_code=201,
    tags=["app"],
    operation_id="createSystemFloor",
)
async def create_system_floor(systemId: str, body: CreateFloorRequest, user: CurrentUser) -> SystemFloor:
    _get_system_or_404(systemId)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name must not be empty")

    floors = await ha.get_floors()
    next_level = max((floor.get("level") or 0) for floor in floors) + 1 if floors else 1
    created = await ha.create_floor(name, body.icon, next_level)
    return _to_system_floor(created)


@app.patch(
    "/systems/{systemId}/floors/{floorId}",
    response_model=SystemFloor,
    tags=["app"],
    operation_id="patchSystemFloor",
)
async def patch_system_floor(systemId: str, floorId: str, body: PatchFloorRequest, user: CurrentUser) -> SystemFloor:
    _get_system_or_404(systemId)

    floors = await ha.get_floors()
    if not any(floor["floor_id"] == floorId for floor in floors):
        raise HTTPException(status_code=404, detail="Floor not found")

    fields: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name must not be empty")
        fields["name"] = name
    if "icon" in body.model_fields_set:
        fields["icon"] = body.icon

    updated = await ha.update_floor(floorId, fields)
    return _to_system_floor(updated)


@app.delete(
    "/systems/{systemId}/floors/{floorId}",
    response_model=list[SystemFloor],
    tags=["app"],
    operation_id="deleteSystemFloor",
)
async def delete_system_floor(systemId: str, floorId: str, user: CurrentUser) -> list[SystemFloor]:
    """Sletter en etasje. `400` hvis etasjen fortsatt har rom - appen forventes å flytte eller
    slette dem først. NB: HA sin egen `config/floor_registry/delete` håndhever *ikke* dette selv
    (den nullstiller rommenes `floor_id` stille i stedet) - se `ha_client.delete_floor` - så
    denne sjekken må gjøres her, ikke antas dekket av HA."""
    _get_system_or_404(systemId)

    floors = await ha.get_floors()
    if not any(floor["floor_id"] == floorId for floor in floors):
        raise HTTPException(status_code=404, detail="Floor not found")

    areas = await ha.get_areas()
    if any(area.get("floor_id") == floorId for area in areas):
        raise HTTPException(status_code=400, detail="Floor still has rooms assigned to it")

    await ha.delete_floor(floorId)
    return [_to_system_floor(floor) for floor in await _list_floors_sorted()]


@app.put(
    "/systems/{systemId}/floors/order",
    response_model=list[SystemFloor],
    tags=["app"],
    operation_id="reorderSystemFloors",
)
async def reorder_system_floors(systemId: str, body: ReorderFloorsRequest, user: CurrentUser) -> list[SystemFloor]:
    _get_system_or_404(systemId)

    floors = await ha.get_floors()
    existing_ids = {floor["floor_id"] for floor in floors}
    submitted_ids = body.floor_ids_ordered
    if len(submitted_ids) != len(existing_ids) or set(submitted_ids) != existing_ids:
        raise HTTPException(
            status_code=400,
            detail="floor_ids_ordered must contain exactly the system's current floor ids",
        )

    for index, floor_id in enumerate(submitted_ids):
        await ha.update_floor(floor_id, {"level": index})
    return [_to_system_floor(floor) for floor in await _list_floors_sorted()]


@app.get("/systems/{systemId}/rooms", response_model=list[SystemRoom], tags=["app"], operation_id="getSystemRooms")
async def get_system_rooms(systemId: str, user: CurrentUser) -> list[SystemRoom]:
    _get_system_or_404(systemId)
    return [_to_system_room(area) for area in await _list_rooms_sorted(systemId)]


@app.post(
    "/systems/{systemId}/rooms",
    response_model=SystemRoom,
    status_code=201,
    tags=["app"],
    operation_id="createSystemRoom",
)
async def create_system_room(systemId: str, body: CreateRoomRequest, user: CurrentUser) -> SystemRoom:
    _get_system_or_404(systemId)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name must not be empty")

    if body.floor_id is not None:
        floors = await ha.get_floors()
        if not any(floor["floor_id"] == body.floor_id for floor in floors):
            raise HTTPException(status_code=404, detail="Floor not found")

    created = await ha.create_area(name, body.icon, body.floor_id)

    # Appended at the end of the stored order, same as modes/floors - otherwise a freshly
    # created room would jump to wherever the (floor level, name) fallback sort happens to
    # place it the moment the user has manually reordered anything else.
    order = state_store.get_room_order(systemId) or [
        area["area_id"] for area in await ha.get_areas() if area["area_id"] != created["area_id"]
    ]
    order.append(created["area_id"])
    state_store.set_room_order(systemId, order)

    return _to_system_room(created)


@app.patch(
    "/systems/{systemId}/rooms/{roomId}",
    response_model=SystemRoom,
    tags=["app"],
    operation_id="patchSystemRoom",
)
async def patch_system_room(systemId: str, roomId: str, body: PatchRoomRequest, user: CurrentUser) -> SystemRoom:
    _get_system_or_404(systemId)

    areas = await ha.get_areas()
    if not any(area["area_id"] == roomId for area in areas):
        raise HTTPException(status_code=404, detail="Room not found")

    fields: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name must not be empty")
        fields["name"] = name
    if "icon" in body.model_fields_set:
        fields["icon"] = body.icon
    if "floor_id" in body.model_fields_set:
        if body.floor_id is not None:
            floors = await ha.get_floors()
            if not any(floor["floor_id"] == body.floor_id for floor in floors):
                raise HTTPException(status_code=404, detail="Floor not found")
        fields["floor_id"] = body.floor_id

    updated = await ha.update_area(roomId, fields)
    return _to_system_room(updated)


@app.delete(
    "/systems/{systemId}/rooms/{roomId}",
    response_model=list[SystemRoom],
    tags=["app"],
    operation_id="deleteSystemRoom",
)
async def delete_system_room(systemId: str, roomId: str, user: CurrentUser) -> list[SystemRoom]:
    _get_system_or_404(systemId)

    areas = await ha.get_areas()
    if not any(area["area_id"] == roomId for area in areas):
        raise HTTPException(status_code=404, detail="Room not found")

    await ha.delete_area(roomId)

    order = state_store.get_room_order(systemId)
    if order and roomId in order:
        state_store.set_room_order(systemId, [room_id for room_id in order if room_id != roomId])

    return [_to_system_room(area) for area in await _list_rooms_sorted(systemId)]


@app.put(
    "/systems/{systemId}/rooms/order",
    response_model=list[SystemRoom],
    tags=["app"],
    operation_id="reorderSystemRooms",
)
async def reorder_system_rooms(systemId: str, body: ReorderRoomsRequest, user: CurrentUser) -> list[SystemRoom]:
    _get_system_or_404(systemId)

    areas = await ha.get_areas()
    existing_ids = {area["area_id"] for area in areas}
    submitted_ids = body.room_ids_ordered
    if len(submitted_ids) != len(existing_ids) or set(submitted_ids) != existing_ids:
        raise HTTPException(
            status_code=400,
            detail="room_ids_ordered must contain exactly the system's current room ids",
        )

    state_store.set_room_order(systemId, submitted_ids)
    return [_to_system_room(area) for area in await _list_rooms_sorted(systemId)]


@app.get(
    "/systems/{systemId}/room-setup",
    response_model=RoomSetupStatus,
    tags=["app"],
    operation_id="getRoomSetupStatus",
)
async def get_room_setup_status(systemId: str, user: CurrentUser) -> RoomSetupStatus:
    """Om rom-oppsettsguiden (første oppstart) er fullført eller hoppet over. Appen viser
    guiden så lenge `completed` er false."""
    _get_system_or_404(systemId)
    completed_at = state_store.get_room_setup_completed_at(systemId)
    return RoomSetupStatus(completed=completed_at is not None, completed_at=completed_at)


@app.post(
    "/systems/{systemId}/room-setup/skip",
    response_model=RoomSetupStatus,
    tags=["app"],
    operation_id="skipRoomSetup",
)
async def skip_room_setup(systemId: str, user: CurrentUser) -> RoomSetupStatus:
    """Markerer guiden som ferdig uten å endre rom/etasjer (brukeren hoppet over)."""
    _get_system_or_404(systemId)
    completed_at = state_store.set_room_setup_completed(systemId)
    return RoomSetupStatus(completed=True, completed_at=completed_at)


def _validate_room_setup(body: ApplyRoomSetupRequest, floor_ids: set[str], area_ids: set[str]) -> None:
    def fail(detail: str) -> None:
        raise HTTPException(status_code=400, detail=detail)

    refs: set[str] = set()
    floor_names: set[str] = set()
    for floor in body.floors:
        name = floor.name.strip()
        if not name or not floor.ref:
            fail("floor name and ref must not be empty")
        if floor.ref in refs:
            fail(f"duplicate floor ref: {floor.ref}")
        if name.casefold() in floor_names:
            fail(f"duplicate floor name: {name}")
        if floor.id is not None and floor.id not in floor_ids:
            raise HTTPException(status_code=404, detail=f"Floor not found: {floor.id}")
        refs.add(floor.ref)
        floor_names.add(name.casefold())

    room_names: set[str] = set()
    room_ids: set[str] = set()
    for room in body.rooms:
        name = room.name.strip()
        if not name:
            fail("room name must not be empty")
        # HA krever unike romnavn - fang det her med en forståelig feil i stedet for midt i
        # utførelsen (der noe allerede kan være endret).
        if name.casefold() in room_names:
            fail(f"duplicate room name: {name}")
        if room.id is not None:
            if room.id not in area_ids:
                raise HTTPException(status_code=404, detail=f"Room not found: {room.id}")
            if room.id in room_ids:
                fail(f"duplicate room id: {room.id}")
            room_ids.add(room.id)
        if room.floor_ref is not None and room.floor_ref not in refs:
            fail(f"unknown floor_ref: {room.floor_ref}")
        room_names.add(name.casefold())


@app.put(
    "/systems/{systemId}/room-setup",
    response_model=RoomSetupResult,
    tags=["app"],
    operation_id="applyRoomSetup",
)
async def apply_room_setup(systemId: str, body: ApplyRoomSetupRequest, user: CurrentUser) -> RoomSetupResult:
    """Utfører oppsettsguiden: gjør HA sitt Floor-/AreaRegistry likt ønsket tilstand i `body`
    og markerer guiden som fullført. Validerer alt før noe endres. HA har ingen transaksjoner,
    så feiler et HA-kall underveis kan en del allerede være utført - kallet er da trygt å
    gjenta med samme body (eksisterende id-er oppdateres, ikke dupliseres).

    Rekkefølge: slett rom som ikke er med (frigjør navn), opprett/oppdater etasjer, opprett/
    oppdater rom, slett etasjer som ikke er med, lagre rekkefølge."""
    _get_system_or_404(systemId)

    existing_floors = await ha.get_floors()
    existing_areas = await ha.get_areas()
    existing_floor_ids = {floor["floor_id"] for floor in existing_floors}
    existing_area_ids = {area["area_id"] for area in existing_areas}
    _validate_room_setup(body, existing_floor_ids, existing_area_ids)

    kept_area_ids = {room.id for room in body.rooms if room.id is not None}
    kept_floor_ids = {floor.id for floor in body.floors if floor.id is not None}

    try:
        for area_id in existing_area_ids - kept_area_ids:
            await ha.delete_area(area_id)

        floor_id_by_ref: dict[str, str] = {}
        for level, floor in enumerate(body.floors):
            name = floor.name.strip()
            if floor.id is None:
                created = await ha.create_floor(name, floor.icon, level)
                floor_id_by_ref[floor.ref] = created["floor_id"]
            else:
                await ha.update_floor(floor.id, {"name": name, "icon": floor.icon, "level": level})
                floor_id_by_ref[floor.ref] = floor.id

        room_order: list[str] = []
        for room in body.rooms:
            name = room.name.strip()
            floor_id = floor_id_by_ref[room.floor_ref] if room.floor_ref is not None else None
            if room.id is None:
                created = await ha.create_area(name, room.icon, floor_id)
                room_order.append(created["area_id"])
            else:
                await ha.update_area(room.id, {"name": name, "icon": room.icon, "floor_id": floor_id})
                room_order.append(room.id)

        for floor_id in existing_floor_ids - kept_floor_ids:
            await ha.delete_floor(floor_id)
    except ha.HACommandError as exc:
        logger.error("room setup failed midway", extra={"system_id": systemId, "error": str(exc)})
        raise HTTPException(status_code=502, detail=f"Home Assistant rejected the change: {exc}") from exc

    state_store.set_room_order(systemId, room_order)
    completed_at = state_store.set_room_setup_completed(systemId)
    logger.info(
        "room setup applied",
        extra={"system_id": systemId, "floors": len(body.floors), "rooms": len(body.rooms)},
    )
    return RoomSetupResult(
        floors=[_to_system_floor(floor) for floor in await _list_floors_sorted()],
        rooms=[_to_system_room(area) for area in await _list_rooms_sorted(systemId)],
        completed_at=completed_at,
    )


@app.get(
    "/systems/{systemId}/weather/current",
    response_model=WeatherCurrent,
    tags=["app"],
    operation_id="getCurrentWeather",
)
async def get_current_weather(systemId: str, user: CurrentUser) -> WeatherCurrent:
    _get_system_or_404(systemId)
    live = await ha.get_weather_current()
    if live:
        return WeatherCurrent(**live)
    return _build_current_weather()


@app.get(
    "/systems/{systemId}/weather/hourly",
    response_model=list[WeatherHour],
    tags=["app"],
    operation_id="getHourlyWeather",
)
async def get_hourly_weather(
    systemId: str,
    user: CurrentUser,
    from_at: datetime | None = Query(default=None, alias="from"),
    to_at: datetime | None = None,
) -> list[WeatherHour]:
    _get_system_or_404(systemId)
    if to_at is not None and from_at is not None and to_at < from_at:
        raise HTTPException(status_code=400, detail="Invalid time range: 'to' must be after 'from'")

    live_items = await ha.get_weather_hourly()
    if live_items:
        filtered: list[WeatherHour] = []
        for item in live_items:
            at = item.get("at")
            if not at:
                continue
            if from_at is not None and at < from_at:
                continue
            if to_at is not None and at > to_at:
                continue
            filtered.append(WeatherHour(**item))
        if filtered:
            return filtered
    return _build_hourly_weather(from_at, to_at)


@app.get(
    "/systems/{systemId}/weather/daily",
    response_model=list[WeatherDay],
    tags=["app"],
    operation_id="getDailyWeather",
)
async def get_daily_weather(systemId: str, user: CurrentUser, days: int = 7) -> list[WeatherDay]:
    _get_system_or_404(systemId)
    if days < 1 or days > 14:
        raise HTTPException(status_code=400, detail="days must be between 1 and 14")
    live_items = await ha.get_weather_daily()
    if live_items:
        return [WeatherDay(**item) for item in live_items[:days]]
    sun_times = await ha.get_sun_times()
    sunrise_at = sun_times.get("next_rising")
    sunset_at = sun_times.get("next_setting")
    return _build_daily_weather(days, sunrise_at=sunrise_at, sunset_at=sunset_at)


@app.get(
    "/systems/{systemId}/weather/overview",
    response_model=WeatherOverview,
    tags=["app"],
    operation_id="getWeatherOverview",
)
async def get_weather_overview(
    systemId: str,
    user: CurrentUser,
    hours: int = 12,
    days: int = 7,
) -> WeatherOverview:
    _get_system_or_404(systemId)
    if hours < 1:
        raise HTTPException(status_code=400, detail="hours must be at least 1")
    if days < 1 or days > 14:
        raise HTTPException(status_code=400, detail="days must be between 1 and 14")
    return await _build_weather_overview(hours, days)


@app.get(
    "/systems/{systemId}/weather/raw",
    response_model=WeatherRaw,
    tags=["app"],
    operation_id="getWeatherRaw",
)
async def get_weather_raw(systemId: str, user: CurrentUser) -> WeatherRaw:
    _get_system_or_404(systemId)
    live = await ha.get_weather_raw()
    if not live:
        return WeatherRaw(
            entity_id="stub.weather",
            state="cloudy",
            last_updated=_now_utc(),
            attributes={"note": "No weather entity found in Home Assistant"},
            forecast=[],
        )
    return WeatherRaw(**live)


@app.get(
    "/systems/{systemId}/insights/energy",
    response_model=EnergyHistory,
    response_model_by_alias=True,
    tags=["app"],
    operation_id="getEnergyHistory",
)
async def get_energy_history(
    systemId: str,
    user: CurrentUser,
    from_at: datetime | None = Query(default=None, alias="from"),
    to_at: datetime | None = Query(default=None, alias="to"),
) -> dict:
    """kWh per målt enhet for [from, to) - Innsikt-fanen. Standard er siste 24 timer.

    Kilde er HA sin recorder-statistikk; enheter uten kWh-måler eller effektsensor er ikke
    med. Oppløsning: time (+ 5 min for timen som pågår), døgn for perioder over 40 dager.
    """
    _get_system_or_404(systemId)
    now = datetime.now(UTC)
    to_at = to_at or now
    from_at = from_at or (to_at - timedelta(hours=24))
    if to_at.tzinfo is None:
        to_at = to_at.replace(tzinfo=UTC)
    if from_at.tzinfo is None:
        from_at = from_at.replace(tzinfo=UTC)
    if to_at <= from_at:
        raise HTTPException(status_code=400, detail="Invalid time range: 'to' must be after 'from'")
    if to_at - from_at > energy_history.MAX_RANGE:
        raise HTTPException(status_code=400, detail="Time range too long")
    try:
        devices = await ha.get_devices()
        areas = await ha.get_areas()
        return await energy_history.get_energy_history(
            devices, areas, ha.statistics_during_period, from_at, to_at, now
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")


@app.get(
    "/systems/{systemId}/insights/logs",
    tags=["app"],
    operation_id="getInsightLogs",
)
async def get_insight_logs(
    systemId: str,
    user: CurrentUser,
    from_at: datetime | None = Query(default=None, alias="from"),
    to_at: datetime | None = Query(default=None, alias="to"),
) -> dict:
    """Alle Innsikt-logger utover strøm for [from, to): temperatur, luftfuktighet, batteri,
    bevegelse, dør/vindu, alarmer, av/på og termostatens settpunkt/«varmer nå». Se insights.py
    for kilder og format. Standard er siste 24 timer."""
    _get_system_or_404(systemId)
    now = datetime.now(UTC)
    to_at = to_at or now
    from_at = from_at or (to_at - timedelta(hours=24))
    if to_at.tzinfo is None:
        to_at = to_at.replace(tzinfo=UTC)
    if from_at.tzinfo is None:
        from_at = from_at.replace(tzinfo=UTC)
    if to_at <= from_at:
        raise HTTPException(status_code=400, detail="Invalid time range: 'to' must be after 'from'")
    if to_at - from_at > energy_history.MAX_RANGE:
        raise HTTPException(status_code=400, detail="Time range too long")
    try:
        devices = await ha.get_devices()
        areas = await ha.get_areas()
        return await insights.get_logs(
            devices, areas, ha.statistics_during_period, ha.history_during_period, from_at, to_at, now
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"HA utilgjengelig: {exc}")


@app.get("/users/me/favorites/home", response_model=HomeFavorites, tags=["app"], operation_id="getHomeFavorites")
async def get_home_favorites(user: CurrentUser) -> HomeFavorites:
    return _get_favorites_for_user(user)


@app.put("/users/me/favorites/home", response_model=HomeFavorites, tags=["app"], operation_id="setHomeFavorites")
async def set_home_favorites(body: HomeFavorites, user: CurrentUser) -> HomeFavorites:
    state_store.set_home_favorites(user, body.room_ids_ordered, body.device_ids_ordered)
    return body


async def _build_compile_context(system_id: str) -> CompileContext:
    """Samler alt `automation_compiler.py` trenger av HA-oppslag - se `CompileContext`."""
    devices = await ha.get_devices()
    entities_by_device_id = {device["id"]: device.get("entities", []) for device in devices}
    primary_entity_id_by_device_id = {
        device["id"]: device["entities"][0]["entity_id"]
        for device in devices
        if device.get("entities")
    }
    all_entity_ids = [
        entity["entity_id"] for device in devices for entity in device.get("entities", [])
    ]
    # `ha_automation_id` (our own config-key/unique_id) is NOT the HA entity_id services are
    # called with - HA derives that by slugifying `alias` instead (verified live 2026-09-01,
    # see ha_client.py's module comment above `write_automation`). Resolve the real entity_id
    # for every other automation that's already compiled, so `action.type: automation` targets
    # something that actually works.
    other_ha_ids = [
        automation["ha_automation_id"]
        for automation in state_store.list_automations(system_id)
        if automation.get("ha_automation_id")
    ]
    entity_id_by_ha_id = await ha.resolve_automation_entity_ids(other_ha_ids)
    automation_entity_id_by_automation_id = {
        automation["id"]: entity_id_by_ha_id[automation["ha_automation_id"]]
        for automation in state_store.list_automations(system_id)
        if automation.get("ha_automation_id") in entity_id_by_ha_id
    }
    return CompileContext(
        entities_by_device_id=entities_by_device_id,
        mode_entity_id=ha.get_mode_entity_id(),
        weather_entity_id=await ha.get_weather_entity_id(),
        all_entity_ids=all_entity_ids,
        automation_entity_id_by_automation_id=automation_entity_id_by_automation_id,
        primary_entity_id_by_device_id=primary_entity_id_by_device_id,
    )


async def _compile_and_sync_automation(system_id: str, automation: dict[str, Any]) -> dict[str, Any]:
    """Kompilerer `automation["definition"]` (hvis satt) og pusher til HA. Returnerer feltene
    som skal patches tilbake i state_store (`ha_automation_id`/`compile_error`) - kaster ALDRI
    videre til klienten, se `Automation.compile_error` (automasjonen skal fortsatt lagres selv
    om kompilering/HA-skriving feiler, se automation-model.md "Referanser til slettede
    enheter")."""
    definition = automation.get("definition") or {}
    existing_ha_id = automation.get("ha_automation_id")

    if not definition:
        # Ingen trigger/AND/action definert ennå (kun navn/mappe, som i dagens app-UI) -
        # ingenting å kompilere. Fjerner en tidligere kompilert HA-automasjon hvis
        # `definition` ble tømt igjen.
        if existing_ha_id:
            try:
                await ha.delete_automation_config(existing_ha_id)
            except Exception:
                logger.warning("Klarte ikke slette HA-automasjon %s", existing_ha_id)
        return {"ha_automation_id": None, "compile_error": None}

    ha_automation_id = existing_ha_id or f"namron_{automation['id']}"
    try:
        ctx = await _build_compile_context(system_id)
        ctx.automation_id = automation["id"]
        ctx.system_id = system_id
        config = automation_compiler.compile_automation(definition, ctx, alias=automation["name"])
        await ha.write_automation(ha_automation_id, config)
        await ha.set_automation_enabled(ha_automation_id, automation.get("enabled", True))
        return {"ha_automation_id": ha_automation_id, "compile_error": None}
    except CompileError as exc:
        return {"ha_automation_id": existing_ha_id, "compile_error": str(exc)}
    except Exception as exc:
        logger.warning("Klarte ikke skrive automasjon %s til HA: %s", automation["id"], exc)
        return {
            "ha_automation_id": existing_ha_id,
            "compile_error": f"Klarte ikke nå Home Assistant: {exc}",
        }


class AutomationNotification(BaseModel):
    id: str
    title: str
    body: str
    automation_id: str | None = None
    automation_name: str | None = None
    created_at: str


@app.get(
    "/systems/{systemId}/notifications",
    response_model=list[AutomationNotification],
    tags=["app"],
    operation_id="getNotifications",
)
async def get_notifications(systemId: str, user: CurrentUser, limit: int = 50) -> list[AutomationNotification]:
    """Varsler sendt av automasjoner (`push_notification`), nyeste først - lagret lokalt i
    gatewayen (se app/notifications.py). Grunnlaget for meldingssenteret i appen."""
    _get_system_or_404(systemId)
    rows = state_store.list_notifications(systemId, limit=max(1, min(limit, 200)))
    return [AutomationNotification(**row) for row in rows]


@app.get("/systems/{systemId}/automations", response_model=list[Automation], tags=["app"], operation_id="getAutomations")
async def get_automations(systemId: str, user: CurrentUser) -> list[Automation]:
    _get_system_or_404(systemId)
    rows = state_store.list_automations(systemId)
    return [Automation(**row) for row in rows]


@app.post(
    "/systems/{systemId}/automations",
    response_model=Automation,
    status_code=201,
    tags=["app"],
    operation_id="createAutomation",
)
async def create_automation(systemId: str, body: AutomationCreateRequest, user: CurrentUser) -> Automation:
    _get_system_or_404(systemId)
    created = state_store.create_automation(
        automation_id=f"aut_{uuid4().hex[:12]}",
        system_id=systemId,
        name=body.name,
        folder_id=body.folder_id,
        enabled=True,
        definition=body.definition,
    )
    sync_fields = await _compile_and_sync_automation(systemId, created)
    updated = state_store.patch_automation(systemId, created["id"], sync_fields)
    return Automation(**(updated or created))


@app.get(
    "/systems/{systemId}/automation-folders",
    response_model=list[AutomationFolder],
    tags=["app"],
    operation_id="getAutomationFolders",
)
async def get_automation_folders(systemId: str, user: CurrentUser) -> list[AutomationFolder]:
    _get_system_or_404(systemId)
    rows = state_store.list_automation_folders(systemId)
    return [AutomationFolder(**row) for row in rows]


@app.post(
    "/systems/{systemId}/automation-folders",
    response_model=AutomationFolder,
    status_code=201,
    tags=["app"],
    operation_id="createAutomationFolder",
)
async def create_automation_folder(
    systemId: str,
    body: AutomationFolderCreateRequest,
    user: CurrentUser,
) -> AutomationFolder:
    _get_system_or_404(systemId)
    created = state_store.create_automation_folder(
        folder_id=f"folder_{uuid4().hex[:12]}",
        system_id=systemId,
        name=body.name,
        parent_folder_id=body.parent_folder_id,
    )
    return AutomationFolder(**created)


@app.patch(
    "/systems/{systemId}/automations/{automationId}",
    response_model=Automation,
    tags=["app"],
    operation_id="patchAutomation",
)
async def patch_automation(
    systemId: str,
    automationId: str,
    body: AutomationPatchRequest,
    user: CurrentUser,
) -> Automation:
    _get_system_or_404(systemId)
    fields: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        fields["name"] = body.name
    if "folder_id" in body.model_fields_set:
        fields["folder_id"] = body.folder_id
    if "enabled" in body.model_fields_set:
        fields["enabled"] = body.enabled
    if "definition" in body.model_fields_set:
        fields["definition"] = body.definition

    updated = state_store.patch_automation(systemId, automationId, fields)
    if not updated:
        raise HTTPException(status_code=404, detail="Automation not found")

    sync_fields = await _compile_and_sync_automation(systemId, updated)
    updated = state_store.patch_automation(systemId, automationId, sync_fields) or updated
    return Automation(**updated)


@app.delete(
    "/systems/{systemId}/automations/{automationId}",
    response_model=list[Automation],
    tags=["app"],
    operation_id="deleteAutomation",
)
async def delete_automation(systemId: str, automationId: str, user: CurrentUser) -> list[Automation]:
    _get_system_or_404(systemId)
    existing = state_store.get_automation(systemId, automationId)
    if existing and existing.get("ha_automation_id"):
        try:
            await ha.delete_automation_config(existing["ha_automation_id"])
        except Exception:
            logger.warning("Klarte ikke slette HA-automasjon %s", existing["ha_automation_id"])

    deleted = state_store.delete_automation(systemId, automationId)
    if not deleted:
        raise HTTPException(status_code=404, detail="Automation not found")
    rows = state_store.list_automations(systemId)
    return [Automation(**row) for row in rows]


@app.patch(
    "/systems/{systemId}/automation-folders/{folderId}",
    response_model=AutomationFolder,
    tags=["app"],
    operation_id="patchAutomationFolder",
)
async def patch_automation_folder(
    systemId: str,
    folderId: str,
    body: AutomationFolderPatchRequest,
    user: CurrentUser,
) -> AutomationFolder:
    _get_system_or_404(systemId)
    fields: dict[str, Any] = {}
    if "name" in body.model_fields_set:
        fields["name"] = body.name
    if "parent_folder_id" in body.model_fields_set:
        fields["parent_folder_id"] = body.parent_folder_id

    updated = state_store.patch_automation_folder(systemId, folderId, fields)
    if not updated:
        raise HTTPException(status_code=404, detail="Automation folder not found")
    return AutomationFolder(**updated)


@app.delete(
    "/systems/{systemId}/automation-folders/{folderId}",
    response_model=list[AutomationFolder],
    tags=["app"],
    operation_id="deleteAutomationFolder",
)
async def delete_automation_folder(systemId: str, folderId: str, user: CurrentUser) -> list[AutomationFolder]:
    """Sletter en automasjonsmappe. `400` hvis mappen fortsatt har automasjoner i seg - appen
    forventes å flytte eller slette dem først (samme mønster som `delete_system_floor`)."""
    _get_system_or_404(systemId)

    folders = state_store.list_automation_folders(systemId)
    if not any(folder["id"] == folderId for folder in folders):
        raise HTTPException(status_code=404, detail="Automation folder not found")

    automations = state_store.list_automations(systemId)
    if any(automation["folder_id"] == folderId for automation in automations):
        raise HTTPException(status_code=400, detail="Folder still has automations assigned to it")

    state_store.delete_automation_folder(systemId, folderId)
    return [AutomationFolder(**folder) for folder in state_store.list_automation_folders(systemId)]


@app.get(
    "/systems/{systemId}/dashboard",
    response_model=SystemDashboard,
    tags=["app"],
    operation_id="getSystemDashboard",
)
async def get_system_dashboard(systemId: str, user: CurrentUser) -> SystemDashboard:
    active_system = _get_active_system_for_user(user)
    requested_system = _get_system_or_404(systemId)
    if active_system.id != requested_system.id:
        state_store.set_active_system(user, requested_system.id)
        active_system = requested_system

    modes = await _build_modes(systemId)
    weather = _build_current_weather()
    favorites = _get_favorites_for_user(user)
    automations = state_store.list_automations(systemId)
    folders = state_store.list_automation_folders(systemId)
    return SystemDashboard(
        user=_user_profile_for(user),
        active_system=active_system,
        systems=_list_systems(),
        modes=modes,
        weather=weather,
        favorites=favorites,
        stats={
            "automation_count": len(automations),
            "folder_count": len(folders),
        },
    )


# ---------------------------------------------------------------------------
# CloudConnector-diagnostikk
# ---------------------------------------------------------------------------

@app.get("/cloud-connector/ping", tags=["meta"])
async def cloud_connector_ping(user: CurrentUser) -> dict:
    """Verifiserer at CloudConnector-stubben svarer."""
    result = await cloud_connector.publish_event(
        installation_id="dev-installation",
        event_type="gateway_ping",
        payload={"note": "api gateway kjører"},
    )
    return {"cloud_connector_stub_response": result}
