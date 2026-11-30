"""
Vertsnettverk-introspeksjon (Ethernet/WiFi) for gateway-maskinen (Raspberry Pi).

Kjører utelukkende via `ip`/`nmcli`-subprosesser mot vertens nettverksnavnerom -
api-gateway kjører med `network_mode: host` i docker-compose.yml, så disse kommandoene
ser vertens faktiske nettverksgrensesnitt, ikke containerens egne.

Alle kall er best-effort: mangler verktøyene (typisk lokal Mac-dev uten `ip`/`nmcli`,
eller en Pi der NetworkManager ikke er installert), returneres "unknown"/tomme resultater
i stedet for å kaste - samme defensive mønster som `ha_client.get_mode_state()` sin
fallback ved utilgjengelig HA. `nmcli` krever i tillegg at `/run/dbus` er mountet inn i
api-gateway-containeren og at `network-manager`-pakken er installert i imaget
(se api-gateway/Dockerfile) - uten det degraderer WiFi-delen stille til tomme resultater.
"""
import asyncio
import json
import logging
from typing import Any

logger = logging.getLogger("network")

# Vanlige grensesnittnavn på Raspberry Pi OS (Bookworm bruker `end0` for onboard-ethernet
# på Pi 4/5, eldre images/andre SBC-er bruker `eth0`).
_ETHERNET_IFACE_CANDIDATES = ("eth0", "end0")
_WIFI_IFACE_CANDIDATES = ("wlan0",)


async def _run(*args: str, timeout: float = 5.0) -> str | None:
    """Kjører en subprosess og returnerer stdout, eller None ved feil/timeout/manglende verktøy."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode != 0:
            logger.debug("Kommando %s feilet (%s): %s", args, proc.returncode, stderr.decode(errors="ignore"))
            return None
        return stdout.decode(errors="ignore")
    except (FileNotFoundError, OSError, TimeoutError, asyncio.TimeoutError) as exc:
        logger.debug("Kommando %s utilgjengelig: %s", args, exc)
        return None


async def _find_iface(candidates: tuple[str, ...]) -> str | None:
    link_raw = await _run("ip", "-j", "link", "show")
    if not link_raw:
        return None
    try:
        links = json.loads(link_raw)
    except json.JSONDecodeError:
        return None
    names = {link.get("ifname") for link in links}
    for candidate in candidates:
        if candidate in names:
            return candidate
    return None


async def _iface_ipv4(iface: str) -> str | None:
    addr_raw = await _run("ip", "-j", "-4", "addr", "show", iface)
    if not addr_raw:
        return None
    try:
        addr_entries = json.loads(addr_raw)
    except json.JSONDecodeError:
        return None
    for entry in addr_entries:
        for info in entry.get("addr_info", []):
            if info.get("family") == "inet":
                return info.get("local")
    return None


async def _default_route_iface() -> str | None:
    routes_raw = await _run("ip", "-j", "route", "show", "default")
    if not routes_raw:
        return None
    try:
        routes = json.loads(routes_raw)
    except json.JSONDecodeError:
        return None
    return routes[0].get("dev") if routes else None


async def _get_ethernet_status() -> dict[str, Any]:
    iface = await _find_iface(_ETHERNET_IFACE_CANDIDATES)
    if not iface:
        return {"cable_connected": None, "ip_address": None, "interface": None}

    link_raw = await _run("ip", "-j", "link", "show", iface)
    cable_connected = None
    if link_raw:
        try:
            links = json.loads(link_raw)
            if links:
                cable_connected = links[0].get("operstate") == "UP"
        except json.JSONDecodeError:
            pass

    return {
        "cable_connected": cable_connected,
        "ip_address": await _iface_ipv4(iface),
        "interface": iface,
    }


async def _get_wifi_status() -> dict[str, Any]:
    iface = await _find_iface(_WIFI_IFACE_CANDIDATES)
    if not iface:
        return {"connected": False, "ssid": None, "ip_address": None, "signal_percent": None, "interface": None}

    active_raw = await _run("nmcli", "-t", "-f", "active,ssid,signal", "dev", "wifi")
    ssid = None
    signal_percent = None
    if active_raw:
        for line in active_raw.strip().splitlines():
            parts = line.split(":")
            if len(parts) >= 3 and parts[0] == "yes":
                ssid = parts[1] or None
                try:
                    signal_percent = int(parts[2])
                except ValueError:
                    signal_percent = None
                break

    return {
        "connected": ssid is not None,
        "ssid": ssid,
        "ip_address": await _iface_ipv4(iface),
        "signal_percent": signal_percent,
        "interface": iface,
    }


async def get_status() -> dict[str, Any]:
    """Samlet nettverksstatus for "Mitt system" > Nettverksinnstillinger.

    `gateway_status` er alltid "online" her - denne prosessen kunne bare svare fordi
    gatewayen kjører, det trengs ingen egen helsesjekk for det. `connection_type` avgjøres
    av hvilket grensesnitt som faktisk har default-ruten (den aktive internett-tilkoblingen),
    med fallback til "hvilken som helst er tilkoblet" hvis default-ruten ikke kunne leses.
    """
    default_iface = await _default_route_iface()
    ethernet = await _get_ethernet_status()
    wifi = await _get_wifi_status()

    if default_iface in _ETHERNET_IFACE_CANDIDATES:
        connection_type = "ethernet"
    elif default_iface in _WIFI_IFACE_CANDIDATES:
        connection_type = "wifi"
    elif ethernet["cable_connected"]:
        connection_type = "ethernet"
    elif wifi["connected"]:
        connection_type = "wifi"
    else:
        connection_type = "unknown"

    return {
        "gateway_status": "online",
        "connection_type": connection_type,
        "ethernet": ethernet,
        "wifi": wifi,
    }


async def scan_wifi_networks() -> list[dict[str, Any]]:
    """Skanner synlige WiFi-nett. Returnerer tom liste (ikke feil) hvis `nmcli` mangler eller
    skanningen feiler - se modulens toppkommentar for hva som kreves for at dette skal fungere."""
    raw = await _run("nmcli", "-t", "-f", "ssid,signal,security", "dev", "wifi", "list", "--rescan", "yes", timeout=15.0)
    if raw is None:
        return []

    networks: dict[str, dict[str, Any]] = {}
    for line in raw.strip().splitlines():
        parts = line.split(":")
        if len(parts) < 3 or not parts[0]:
            continue
        ssid, signal, security = parts[0], parts[1], parts[2]
        try:
            signal_percent = int(signal)
        except ValueError:
            signal_percent = 0
        existing = networks.get(ssid)
        if existing is None or signal_percent > existing["signal_percent"]:
            networks[ssid] = {
                "ssid": ssid,
                "signal_percent": signal_percent,
                "secured": bool(security) and security != "--",
            }

    return sorted(networks.values(), key=lambda entry: entry["signal_percent"], reverse=True)


class WifiConnectError(Exception):
    """Feil fra `nmcli` ved forsøk på å koble til et WiFi-nett. Meldingen kommer fra nmcli sin
    egen stderr og er trygg å vise brukeren direkte (f.eks. "feil passord")."""


async def connect_wifi(ssid: str, password: str | None) -> None:
    args = ["nmcli", "dev", "wifi", "connect", ssid]
    if password:
        args += ["password", password]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as exc:
        raise WifiConnectError("nmcli er ikke tilgjengelig på denne gatewayen.") from exc

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        proc.kill()
        raise WifiConnectError("Tidsavbrudd ved tilkobling til WiFi-nettet.") from exc

    if proc.returncode != 0:
        message = stderr.decode(errors="ignore").strip() or "Klarte ikke koble til WiFi-nettet."
        raise WifiConnectError(message)
