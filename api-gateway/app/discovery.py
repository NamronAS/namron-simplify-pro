"""
Lokal oppdaging av gatewayen (mDNS/DNS-SD).

Gatewayen annonserer seg som `_simplify._tcp` på lokalnettet, slik at appen kan finne den uten
sky-konto og uten at brukeren må taste inn IP:

  Simplify Pro A1B2._simplify._tcp.local.  ->  <gateway-IP>:8000
  TXT: v=1  id=inst_…  st=new|ready  api=1  md=simplify-pro-gw

Det er API Gatewayen som annonseres, ikke HA (port 8123) - appen skal aldri snakke direkte med
HA. Appen bruker `id` til å kjenne igjen en gateway den har koblet til før (stille
autotilkobling), og `st` til å velge mellom «Sett opp» (`new`, ingen eierkonto ennå) og
«Logg inn» (`ready`).

Personvern: TXT og tjenestenavn kan leses av alle på LAN-et. Derfor er systemnavnet satt av
brukeren, eierens navn og lokasjon holdt utenfor. Navnet bruker bare en kort kode fra
serienummeret (samme kode som på etiketten/QR-en).

Discovery er ikke autentisering: alle på nettet kan annonsere `_simplify._tcp`. Tillit
etableres separat - ved førstegangsoppsett via QR/setup-token (fysisk tilgang), deretter ved
innlogging. Se docs/api/app_api.md#local-discovery.

Kjøres kun der containeren har vertens nettverk (`network_mode: host`, Pi). På Mac-compose
(docker-bridge) ville annonsen pekt på en intern container-IP, så der settes
`DISCOVERY_ENABLED=false`.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

logger = logging.getLogger("discovery")

SERVICE_TYPE = "_simplify._tcp.local."
DISCOVERY_PROTOCOL_VERSION = 1
# Hovedversjon av app-API-et. Økes kun ved brudd, slik at appen kan avvise en gateway den ikke
# kan snakke med før den prøver å logge inn.
APP_API_VERSION = "1"
MODEL = "simplify-pro-gw"
DEFAULT_PORT = 8000
# Hvor ofte annonsen sjekkes mot gjeldende IP-adresser og oppsettstatus. DHCP-fornyelse,
# bytte mellom Ethernet/WiFi og `st`-endring fanges da opp innen dette intervallet (eierkonto-
# oppsett oppdaterer i tillegg umiddelbart via `refresh()`).
REFRESH_INTERVAL_SECONDS = 60

# Grensesnitt som aldri skal annonseres: loopback og Docker/HA sine interne nett. Med
# `network_mode: host` ser containeren alle vertens grensesnitt, inkludert disse.
_EXCLUDED_IFACE_PREFIXES = ("lo", "docker", "veth", "br-", "hassio", "virbr", "tun", "wg")


class DiscoveryInfo(BaseModel):
    """Det samme som annonseres i mDNS-TXT, pluss litt mer. Returneres uautentisert av
    `GET /discovery`, så appen kan bekrefte et mDNS-treff (eller en manuelt inntastet IP) før
    den viser noe for brukeren. Skal holdes fri for persondata."""
    v: int = DISCOVERY_PROTOCOL_VERSION
    installation_id: str
    name: str
    model: str = MODEL
    sw_version: str
    api_version: str = APP_API_VERSION
    state: Literal["new", "ready"]
    port: int
    # Lokal HTTPS (local_tls.py). `tls_spki_sha256` er bekvemmelighet, ikke tillit: alt på nettet
    # kan svare her. Appen skal pinne fingeravtrykket fra claim-QR/-koden, ikke herfra.
    tls_port: int | None = None
    tls_spki_sha256: str | None = None


def read_hardware_serial() -> str | None:
    """Serienummer for maskinvaren. `GATEWAY_SERIAL` overstyrer (produksjon/test), ellers
    Raspberry Pi sitt CPU-serienummer (synlig også inne i containeren)."""
    explicit = os.environ.get("GATEWAY_SERIAL", "").strip()
    if explicit:
        return explicit
    try:
        serial = Path("/sys/firmware/devicetree/base/serial-number").read_text().strip("\x00\n ")
        if serial:
            return serial
    except OSError:
        pass
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("serial"):
                value = line.split(":", 1)[1].strip()
                if value and set(value) != {"0"}:
                    return value
    except OSError:
        pass
    return None


def short_code(serial: str | None, installation_id: str) -> str:
    """Fire tegn som skiller gatewayer i samme hjem («Simplify Pro A1B2»). Siste fire
    alfanumeriske tegn i serienummeret, ellers avledet av installation_id."""
    if serial:
        alnum = "".join(ch for ch in serial if ch.isalnum()).upper()
        if len(alnum) >= 4:
            return alnum[-4:]
    return hashlib.sha256(installation_id.encode()).hexdigest()[-4:].upper()


def build_info(
    *,
    installation_id: str,
    owner_exists: bool,
    sw_version: str,
    serial: str | None,
    port: int = DEFAULT_PORT,
    tls_port: int | None = None,
    tls_spki_sha256: str | None = None,
) -> DiscoveryInfo:
    return DiscoveryInfo(
        installation_id=installation_id,
        name=f"Simplify Pro {short_code(serial, installation_id)}",
        sw_version=sw_version,
        state="ready" if owner_exists else "new",
        port=port,
        tls_port=tls_port,
        tls_spki_sha256=tls_spki_sha256,
    )


def txt_properties(info: DiscoveryInfo) -> dict[str, str]:
    """Korte nøkler: TXT-records bør holdes godt under 400 byte totalt (RFC 6763 §6.2)."""
    txt = {
        "v": str(info.v),
        "id": info.installation_id,
        "st": info.state,
        "api": info.api_version,
        "md": info.model,
    }
    if info.tls_port:
        txt["tls"] = str(info.tls_port)
    return txt


def local_ipv4_addresses() -> list[str]:
    """IPv4-adresser på grensesnitt appen faktisk kan nå (LAN), sortert for stabil
    sammenligning. Tom liste = ingen nettverk ennå (annonsen registreres når det kommer)."""
    import ifaddr  # avhengighet av zeroconf

    found: set[str] = set()
    for adapter in ifaddr.get_adapters():
        if adapter.nice_name.startswith(_EXCLUDED_IFACE_PREFIXES):
            continue
        for ip in adapter.ips:
            if not ip.is_IPv4:
                continue
            addr = ipaddress.IPv4Address(ip.ip)
            if addr.is_loopback or addr.is_link_local:
                continue
            found.add(str(addr))
    return sorted(found)


def discovery_enabled() -> bool:
    return os.environ.get("DISCOVERY_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


class DiscoveryAdvertiser:
    """Eier mDNS-annonsen. Feil her skal aldri ta ned gatewayen: alt logges og prøves på nytt
    ved neste intervall (prosessisolasjon - discovery er en bekvemmelighet, ikke kritisk)."""

    def __init__(
        self,
        info_provider: Callable[[], DiscoveryInfo],
        *,
        address_provider: Callable[[], list[str]] = local_ipv4_addresses,
        zeroconf_factory: Callable[[], Any] | None = None,
        refresh_interval: float = REFRESH_INTERVAL_SECONDS,
    ) -> None:
        self._info_provider = info_provider
        self._address_provider = address_provider
        self._zeroconf_factory = zeroconf_factory or _default_zeroconf_factory
        self._refresh_interval = refresh_interval
        self._zc: Any = None
        self._service: Any = None
        self._published: tuple[dict[str, str], list[str], int] | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._started = False

    @property
    def published_name(self) -> str | None:
        """Fullt tjenestenavn slik det faktisk ble registrert (kan ha fått suffiks ved
        navnekollisjon, f.eks. «Simplify Pro A1B2 (2)»)."""
        return self._service.name if self._service else None

    async def start(self) -> None:
        self._started = True
        await self.refresh()
        self._task = asyncio.create_task(self._refresh_loop(), name="discovery-refresh")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._started = False
        async with self._lock:
            if self._zc is not None:
                try:
                    if self._service is not None:
                        await self._zc.async_unregister_service(self._service)
                    await self._zc.async_close()
                except Exception:
                    logger.warning("discovery shutdown failed", exc_info=True)
            self._zc = None
            self._service = None
            self._published = None

    async def refresh(self) -> None:
        """Registrer annonsen, eller oppdater den hvis TXT, adresser eller port er endret.
        No-op hvis ingenting er endret, eller hvis annonsering ikke er startet
        (`DISCOVERY_ENABLED=false`, tester)."""
        if not self._started:
            return
        async with self._lock:
            try:
                await self._refresh_locked()
            except Exception:
                logger.warning("discovery refresh failed", exc_info=True)

    async def _refresh_locked(self) -> None:
        info = self._info_provider()
        addresses = self._address_provider()
        properties = txt_properties(info)
        snapshot = (properties, addresses, info.port)
        if snapshot == self._published:
            return

        if not addresses:
            if self._service is not None:
                await self._zc.async_unregister_service(self._service)
                self._service = None
                logger.info("discovery withdrawn: no LAN address")
            self._published = snapshot
            return

        if self._zc is None:
            self._zc = self._zeroconf_factory()

        if self._service is None:
            service = _build_service_info(info, properties, addresses, name=f"{info.name}.{SERVICE_TYPE}")
            await self._zc.async_register_service(service, allow_name_change=True)
            self._service = service
            action = "registered"
        else:
            # Behold navnet som faktisk ble registrert (ev. med kollisjonssuffiks).
            service = _build_service_info(info, properties, addresses, name=self._service.name)
            await self._zc.async_update_service(service)
            self._service = service
            action = "updated"

        self._published = snapshot
        logger.info(
            "discovery %s",
            action,
            extra={
                "service_name": service.name,
                "addresses": addresses,
                "port": info.port,
                "state": info.state,
                "installation_id": info.installation_id,
            },
        )

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self._refresh_interval)
            await self.refresh()


def _build_service_info(info: DiscoveryInfo, properties: dict[str, str], addresses: list[str], *, name: str):
    from zeroconf.asyncio import AsyncServiceInfo

    code = info.name.rsplit(" ", 1)[-1].lower()
    return AsyncServiceInfo(
        SERVICE_TYPE,
        name,
        addresses=[socket.inet_aton(addr) for addr in addresses],
        port=info.port,
        properties=properties,
        server=f"simplify-pro-{code}.local.",
    )


def _default_zeroconf_factory():
    from zeroconf import IPVersion
    from zeroconf.asyncio import AsyncZeroconf

    return AsyncZeroconf(ip_version=IPVersion.V4Only)
