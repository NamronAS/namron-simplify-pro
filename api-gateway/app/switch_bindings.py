"""Direkte binding bryter -> enheter/gruppe, og enhetsgrupper (Zigbee-grupper).

Mål: en bryterkanal styrer lys/relé direkte over Zigbee, også når gatewayen er nede.

Modell (én systemgenerert Zigbee-gruppe per bryterkanal):
- Hver kanal (endepunkt med utgående On/Off) bindes i bryteren til sin egen Zigbee-gruppe.
  Bindingen skrives av bindingskøen i quirken (zha_quirks/quirks/namron_binding.py), som venter
  på ZDO-svaret - ZHA sin egen `zha/groups/bind` svarer «success» selv om en sovende bryter
  aldri fikk den. Gatewayen skriver ønsket tilstand (`binding_request`) og leser bekreftet
  tilstand fra quirkens sensor `bindings` og feil fra `binding_error`.
- Hva kanalen styrer, er bare gruppens medlemmer. Medlemskap lagres i målenhetene (lys/relé),
  som er strømforsynte og alltid våkne. Etter første binding trenger bryteren derfor aldri
  vekkes igjen - å endre enheter er bare gruppemedlemskap.
- Velger brukeren en enhetsgruppe, speiler kanalgruppen den gruppens medlemmer
  (`follows_group_id`), og holdes i synk når enhetsgruppen endres via appen.
- Bryteren sender multicast til gruppen. Bindingen ligger i bryteren og medlemskapet i
  målenhetene, så det virker uten koordinator/gateway.
- Clustre som bindes per kanal styres av quirken: On/Off + Level, og Color på vribryteren.
  Releer ignorerer Level, lamper uten fargetemperatur ignorerer Color.
- Forhåndsbinding: rett etter paring (bryteren er våken) opprettes tomme kanalgrupper og
  bindingen sendes, så brukeren normalt slipper vekke-steget senere (`prebind`).

Enhetsgrupper = Zigbee-grupper i ZHA (arkitekturprinsipp: HA eier dataene, gatewayen lagrer
bare det HA mangler - visningsnavn, siden ZHA ikke kan gi en gruppe nytt navn).
Kanalgruppene vises som «system»-grupper (skrivebeskyttet - de styres fra bryteren).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import app.ha_client as ha
from app.state_store import GatewayStateStore

logger = logging.getLogger("switch_bindings")

ON_OFF = 0x0006
LEVEL = 0x0008
GROUPS = 0x0004
COLOR = 0x0300
REMOTE_CLUSTER = 0xE004
BINDING_REQUEST_ATTR = 0xFE20

# Reserverte translation_key-er fra quirkens diagnostikk-sensorer
BINDINGS_KEY = "bindings"
BINDING_ERROR_KEY = "binding_error"
BINDING_STATUS_KEYS = {BINDINGS_KEY, BINDING_ERROR_KEY}

# Enhetstyper som kan styres av en bryter (lys: av/på + dim, relé/plugg: av/på)
TARGET_DEVICE_TYPES = {"light", "switch"}

# Bryterutseende i appen, nøkkel = HA-modell (quirkens friendly_name). Standard: "switch".
_SWITCH_KINDS = {"Simplify vribryter": "rotary"}

_NO_VALUE = {"", "ingen", "unknown", "unavailable", None}
_MAX_GROUP_ID = 0xFFF7

_lock = asyncio.Lock()


class BindingError(Exception):
    """Feil som skal ut til appen - `status_code`/`detail` mappes rett til `HTTPException`."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------------------
# Rene hjelpere (testbare uten HA)
# ---------------------------------------------------------------------------

def parse_bindings(raw: Any) -> dict[int, int]:
    """«1=0x1001;2=4098» -> {1: 0x1001, 2: 0x1002}. Samme format som quirken."""
    result: dict[int, int] = {}
    for part in str(raw or "").split(";"):
        try:
            ep_text, group_text = part.split("=", 1)
            ep, group = int(ep_text.strip()), int(group_text.strip(), 0)
        except ValueError:
            continue
        if 1 <= ep <= 240 and 0 < group <= _MAX_GROUP_ID:
            result[ep] = group
    return result


def encode_bindings(bindings: dict[int, int]) -> str:
    return ";".join(f"{ep}=0x{group:04X}" for ep, group in sorted(bindings.items()) if group)


def _status_entity_value(device: dict[str, Any], key: str) -> str | None:
    for entity in device.get("entities") or []:
        if entity.get("translation_key") == key:
            state = entity.get("state")
            return None if state in _NO_VALUE else str(state)
    return None


def supports_binding(device: dict[str, Any]) -> bool:
    """Bryteren har bindingskø i quirken (sensoren `bindings`) og er en ZHA-enhet."""
    return bool(device.get("_zha_ieee")) and any(
        entity.get("translation_key") == BINDINGS_KEY for entity in device.get("entities") or []
    )


def confirmed_bindings(device: dict[str, Any]) -> dict[int, int]:
    """Det bryteren har bekreftet: kanal -> gruppe-ID."""
    return parse_bindings(_status_entity_value(device, BINDINGS_KEY))


def binding_errors(device: dict[str, Any]) -> dict[int, str]:
    """Feil per kanal fra quirken («Kanal 2: bryteren avviste bindingen (TABLE_FULL)»)."""
    raw = _status_entity_value(device, BINDING_ERROR_KEY) or ""
    errors: dict[int, str] = {}
    for part in raw.split("; "):
        head, _, _rest = part.partition(":")
        words = head.split()
        if len(words) == 2 and words[0] == "Kanal" and words[1].isdigit():
            errors[int(words[1])] = part.strip()
    return errors


def _cluster_ids(values: Any) -> set[int]:
    ids: set[int] = set()
    for value in values or []:
        try:
            ids.add(int(value, 16) if isinstance(value, str) else int(value))
        except (TypeError, ValueError):
            continue
    return ids


def signature_endpoints(zha_info: dict[str, Any]) -> dict[int, tuple[set[int], set[int]]]:
    """ZHA-signatur -> {endepunkt: (inn-clustre, ut-clustre)}."""
    endpoints = ((zha_info or {}).get("signature") or {}).get("endpoints") or {}
    result: dict[int, tuple[set[int], set[int]]] = {}
    for ep, info in endpoints.items():
        try:
            ep_id = int(ep)
        except (TypeError, ValueError):
            continue
        result[ep_id] = (
            _cluster_ids((info or {}).get("input_clusters")),
            _cluster_ids((info or {}).get("output_clusters")),
        )
    return result


def switch_channels(zha_info: dict[str, Any]) -> list[int]:
    """Bryterkanaler = endepunkter med utgående On/Off. På 4512793 følger antallet
    kanalvelgeren bak (observert: 2 kanaler -> endepunkt 1 og 2)."""
    return sorted(ep for ep, (_in, out) in signature_endpoints(zha_info).items() if ON_OFF in out)


def target_endpoint(zha_info: dict[str, Any]) -> int | None:
    """Endepunktet som kan være med i en gruppe og styres av av/på (inn: Groups + On/Off)."""
    for ep, (inn, _out) in sorted(signature_endpoints(zha_info).items()):
        if GROUPS in inn and ON_OFF in inn:
            return ep
    return None


def target_features(device: dict[str, Any], zha_info: dict[str, Any]) -> list[str]:
    """Hva en bryter faktisk kan styre på enheten: on_off, level, color_temp."""
    ep = target_endpoint(zha_info)
    if ep is None:
        return []
    inn = signature_endpoints(zha_info)[ep][0]
    features = ["on_off"]
    if LEVEL in inn:
        features.append("level")
    if COLOR in inn:
        for entity in device.get("entities") or []:
            modes = (entity.get("attributes") or {}).get("supported_color_modes") or []
            if str(entity.get("entity_id", "")).startswith("light.") and "color_temp" in modes:
                features.append("color_temp")
                break
    return features


def device_name(device: dict[str, Any]) -> str:
    return str(device.get("name_by_user") or device.get("name") or device.get("model") or "")


def switch_kind(device: dict[str, Any]) -> str:
    return _SWITCH_KINDS.get(str(device.get("model") or ""), "switch")


def channel_title(device: dict[str, Any], channel: int, channel_count: int) -> str:
    name = device_name(device)
    return name if channel_count <= 1 else f"{name} – kanal {channel}"


# ---------------------------------------------------------------------------
# Tilstand fra HA (én innlasting per kall)
# ---------------------------------------------------------------------------

@dataclass
class _Context:
    devices: list[dict[str, Any]]
    zha_devices: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    zha_by_ieee: dict[str, dict[str, Any]] = field(default_factory=dict)
    groups_by_id: dict[int, dict[str, Any]] = field(default_factory=dict)
    coordinator_ieees: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.by_id = {d["id"]: d for d in self.devices if d.get("id")}
        self.zha_by_ieee = {z["ieee"]: z for z in self.zha_devices if z.get("ieee")}
        self.groups_by_id = {int(g["group_id"]): g for g in self.groups if g.get("group_id") is not None}
        self.coordinator_ieees = {
            z["ieee"]
            for z in self.zha_devices
            if z.get("active_coordinator") or z.get("device_type") == "Coordinator" or z.get("nwk") == 0
        }

    def zha_info(self, device: dict[str, Any]) -> dict[str, Any]:
        return self.zha_by_ieee.get(device.get("_zha_ieee") or "", {})

    def members(self, group_id: int | None) -> set[tuple[str, int]]:
        """(ieee, endepunkt) for gruppens medlemmer, uten koordinatoren."""
        group = self.groups_by_id.get(group_id) if group_id is not None else None
        result: set[tuple[str, int]] = set()
        for member in (group or {}).get("members") or []:
            ieee = (member.get("device") or {}).get("ieee")
            if ieee and ieee not in self.coordinator_ieees:
                result.add((ieee, int(member.get("endpoint_id") or 0)))
        return result

    def member_device_ids(self, group_id: int | None) -> set[str]:
        group = self.groups_by_id.get(group_id) if group_id is not None else None
        result: set[str] = set()
        for member in (group or {}).get("members") or []:
            info = member.get("device") or {}
            if info.get("ieee") in self.coordinator_ieees:
                continue
            device_id = info.get("device_reg_id")
            if device_id:
                result.add(device_id)
        return result


async def _load() -> _Context:
    try:
        devices, zha_devices, groups = await asyncio.gather(
            ha.get_devices(), ha.get_zha_devices(), ha.get_zha_groups()
        )
    except ha.HACommandError as exc:
        if exc.code == "unknown_command":
            raise BindingError(503, "Zigbee (ZHA) is not set up")
        raise BindingError(502, f"HA error: {exc}")
    except Exception as exc:
        raise BindingError(502, f"HA utilgjengelig: {exc}")
    return _Context(devices=devices, zha_devices=zha_devices, groups=groups)


def _get_switch(ctx: _Context, device_id: str) -> dict[str, Any]:
    device = ctx.by_id.get(device_id)
    if device is None:
        raise BindingError(404, "Device not found")
    if not supports_binding(device):
        raise BindingError(400, "Device does not support direct binding")
    return device


# ---------------------------------------------------------------------------
# Visning
# ---------------------------------------------------------------------------

def _channel_view(
    ctx: _Context,
    device: dict[str, Any],
    channel: int,
    row: dict[str, Any] | None,
) -> dict[str, Any]:
    group_id = row["group_id"] if row else None
    confirmed = confirmed_bindings(device)
    errors = binding_errors(device)
    bound_in_switch = group_id is not None and confirmed.get(channel) == group_id

    target: dict[str, Any] | None = None
    desired: set[str] = set()
    target_type = (row or {}).get("target_type")
    if target_type == "devices":
        desired = set(row.get("device_ids") or [])
        target = {"type": "devices", "device_ids": sorted(desired)}
    elif target_type == "group" and row.get("follows_group_id") is not None:
        desired = ctx.member_device_ids(row["follows_group_id"])
        target = {"type": "group", "group_id": str(row["follows_group_id"])}

    actual = ctx.member_device_ids(group_id)
    missing = sorted(desired - actual) if target else []
    error = errors.get(channel) if not bound_in_switch else None

    if error:
        status = "error"
    elif target is None:
        status = "unbound"
    elif not bound_in_switch:
        status = "pending"  # bryteren må vekkes
    elif missing:
        status = "error"
        error = "Some devices did not accept the group membership"
    else:
        status = "bound"

    return {
        "channel": channel,
        "target": target,
        "device_ids": sorted(actual),
        "status": status,
        "error": error,
        "failed_device_ids": missing,
    }


def _describe(ctx: _Context, store: GatewayStateStore, system_id: str, device: dict[str, Any]) -> dict[str, Any]:
    channels = switch_channels(ctx.zha_info(device))
    rows = {r["channel"]: r for r in store.list_switch_channels(system_id, device["id"])}
    views = [_channel_view(ctx, device, ch, rows.get(ch)) for ch in channels]
    confirmed = confirmed_bindings(device)
    return {
        "device_id": device["id"],
        "kind": switch_kind(device),
        "channels": views,
        # Alle kanaler er bundet til sin gruppe i bryteren - nye valg trenger ikke vekking
        "switch_ready": bool(channels)
        and all(rows.get(ch) and confirmed.get(ch) == rows[ch]["group_id"] for ch in channels),
        "awaiting_wake": any(v["status"] == "pending" for v in views),
    }


# ---------------------------------------------------------------------------
# Endringer
# ---------------------------------------------------------------------------

async def _create_group(name: str, members: list[dict[str, Any]] | None = None) -> int:
    try:
        group = await ha.create_zha_group(name, members)
    except ha.HACommandError as exc:
        raise BindingError(502, f"Could not create Zigbee group: {exc}")
    group_id = group.get("group_id")
    if group_id is None:
        raise BindingError(502, "Zigbee group was created without an id")
    return int(group_id)


async def _sync_members(ctx: _Context, group_id: int, desired: set[tuple[str, int]]) -> None:
    """Setter gruppens medlemmer. Feil logges - det som mangler etterpå, vises som
    `failed_device_ids` (zigpy registrerer bare medlemmer som har svart SUCCESS)."""
    current = ctx.members(group_id)
    add = sorted(desired - current)
    remove = sorted(current - desired)
    if remove:
        try:
            await ha.remove_zha_group_members(
                group_id, [{"ieee": ieee, "endpoint_id": ep} for ieee, ep in remove]
            )
        except ha.HACommandError as exc:
            logger.warning("Kunne ikke fjerne medlemmer fra gruppe 0x%04X: %s", group_id, exc)
    if add:
        try:
            await ha.add_zha_group_members(
                group_id, [{"ieee": ieee, "endpoint_id": ep} for ieee, ep in add]
            )
        except ha.HACommandError as exc:
            logger.warning("Kunne ikke legge til medlemmer i gruppe 0x%04X: %s", group_id, exc)


async def _ensure_switch(
    ctx: _Context,
    store: GatewayStateStore,
    system_id: str,
    device: dict[str, Any],
    *,
    force: bool = False,
) -> dict[int, dict[str, Any]]:
    """Sørger for at hver kanal har sin gruppe, og at bryteren er bedt om å binde kanalene
    til dem. Idempotent. Skriver bindingsforespørselen bare når den avviker fra det bryteren
    har bekreftet (en ny forespørsel nullstiller også en tidligere avvisning i quirken).

    `force`: skriv uansett, med «!»-prefiks - quirken binder da alle kanaler på nytt selv om
    den tror de allerede er bundet. Brukes ved (re)paring: en fabrikkresatt bryter som pares
    på nytt med samme IEEE har mistet bindingene, men zigpy husker den gamle bekreftelsen."""
    ieee = device["_zha_ieee"]
    channels = switch_channels(ctx.zha_info(device))
    if not channels:
        raise BindingError(409, "The switch has no channels yet - wait until pairing is complete")
    rows = {r["channel"]: r for r in store.list_switch_channels(system_id, device["id"])}
    for channel in channels:
        row = rows.get(channel)
        if row is not None and row["group_id"] in ctx.groups_by_id:
            continue
        group_id = await _create_group(f"Simplify kanal {ieee} #{channel}-{uuid4().hex[:6]}")
        ctx.groups_by_id[group_id] = {"group_id": group_id, "members": []}
        store.upsert_switch_channel(system_id, device["id"], channel, group_id)
        logger.info("Kanalgruppe opprettet [device=%s, kanal=%s, gruppe=0x%04X]", device["id"], channel, group_id)
        rows[channel] = {
            "channel": channel, "group_id": group_id, "target_type": None,
            "device_ids": [], "follows_group_id": None,
        }

    desired = {ch: rows[ch]["group_id"] for ch in channels}
    if force or confirmed_bindings(device) != desired:
        request = ("!" if force else "") + encode_bindings(desired)
        try:
            await ha.set_zha_cluster_attribute(ieee, 1, REMOTE_CLUSTER, BINDING_REQUEST_ATTR, request)
        except ha.HACommandError as exc:
            raise BindingError(502, f"Could not queue the binding on the switch: {exc}")
        logger.info("Bindingsforespørsel sendt til bryter [device=%s, %s]", device["id"], request)
    return rows


def _validate_targets(ctx: _Context, switch: dict[str, Any], device_ids: list[str]) -> set[tuple[str, int]]:
    members: set[tuple[str, int]] = set()
    invalid: list[str] = []
    for device_id in dict.fromkeys(device_ids):
        target = ctx.by_id.get(device_id)
        if target is None:
            raise BindingError(404, f"Device not found: {device_id}")
        ep = target_endpoint(ctx.zha_info(target)) if target.get("_zha_ieee") else None
        if (
            device_id == switch.get("id")
            or target.get("device_type") not in TARGET_DEVICE_TYPES
            or ep is None
        ):
            invalid.append(device_name(target) or device_id)
            continue
        members.add((target["_zha_ieee"], ep))
    if invalid:
        raise BindingError(400, f"These devices can't be controlled by a switch: {', '.join(invalid)}")
    return members


def _user_group_ids(ctx: _Context, store: GatewayStateStore, system_id: str) -> set[int]:
    system = {r["group_id"] for r in store.list_switch_channels(system_id)}
    return {gid for gid in ctx.groups_by_id if gid != 0 and gid not in system}


# ---------------------------------------------------------------------------
# Offentlig API (brukt av main.py)
# ---------------------------------------------------------------------------

async def describe(store: GatewayStateStore, system_id: str, device_id: str) -> dict[str, Any]:
    ctx = await _load()
    return _describe(ctx, store, system_id, _get_switch(ctx, device_id))


async def candidates(store: GatewayStateStore, system_id: str, device_id: str) -> dict[str, Any]:
    """Enheter og enhetsgrupper en bryterkanal kan bindes mot."""
    ctx = await _load()
    switch = _get_switch(ctx, device_id)
    devices = []
    for device in ctx.devices:
        if device.get("id") == switch["id"] or device.get("device_type") not in TARGET_DEVICE_TYPES:
            continue
        zha_info = ctx.zha_info(device)
        if not device.get("_zha_ieee") or target_endpoint(zha_info) is None:
            continue
        devices.append(
            {
                "device_id": device["id"],
                "name": device_name(device),
                "area_id": device.get("area_id"),
                "device_type": device.get("device_type"),
                "features": target_features(device, zha_info),
            }
        )
    devices.sort(key=lambda d: d["name"].lower())
    groups = [g for g in _list_groups(ctx, store, system_id) if g["kind"] == "user"]
    return {"devices": devices, "groups": groups}


async def set_channel(
    store: GatewayStateStore,
    system_id: str,
    device_id: str,
    channel: int,
    *,
    device_ids: list[str] | None = None,
    group_id: int | None = None,
) -> dict[str, Any]:
    """Binder en kanal mot enheter ELLER en enhetsgruppe. Tom `device_ids` = fjern binding."""
    async with _lock:
        ctx = await _load()
        switch = _get_switch(ctx, device_id)
        if channel not in switch_channels(ctx.zha_info(switch)):
            raise BindingError(404, "Channel not found on switch")

        follows: int | None = None
        if group_id is not None:
            if group_id not in _user_group_ids(ctx, store, system_id):
                raise BindingError(404, "Device group not found")
            follows = group_id
            desired = ctx.members(group_id)
        else:
            desired = _validate_targets(ctx, switch, device_ids or [])

        rows = await _ensure_switch(ctx, store, system_id, switch)
        row = rows[channel]
        await _sync_members(ctx, row["group_id"], desired)

        if follows is not None:
            store.upsert_switch_channel(system_id, device_id, channel, row["group_id"], "group", [], follows)
        elif device_ids:
            store.upsert_switch_channel(
                system_id, device_id, channel, row["group_id"], "devices", list(dict.fromkeys(device_ids))
            )
        else:
            store.upsert_switch_channel(system_id, device_id, channel, row["group_id"])
        logger.info(
            "Bryterkanal bundet [device=%s, kanal=%s, mål=%s]",
            device_id, channel, f"gruppe {follows}" if follows is not None else (device_ids or "ingen"),
        )

        ctx = await _load()
        return _describe(ctx, store, system_id, ctx.by_id[device_id])


async def prebind(store: GatewayStateStore, system_id: str, device_id: str) -> None:
    """Best-effort rett etter (re)paring: opprett tomme kanalgrupper og be bryteren binde dem
    mens den fortsatt er våken. Bryter den ikke rekker det, gjøres det ved første vekking.

    Alltid tvunget: en bryter som pares på nytt med samme IEEE (etter fabrikkreset) har mistet
    bindingene, men quirken husker dem som bekreftet. Bind_req for en binding som finnes fra
    før er ufarlig."""
    try:
        async with _lock:
            ctx = await _load()
            device = ctx.by_id.get(device_id)
            if device is None or not supports_binding(device):
                return
            await _ensure_switch(ctx, store, system_id, device, force=True)
    except BindingError as exc:
        logger.warning("Forhåndsbinding feilet [device=%s]: %s", device_id, exc.detail)


async def remove_switch(store: GatewayStateStore, system_id: str, device_id: str) -> None:
    """Bryteren er slettet: fjern kanalgruppene (best-effort) og radene."""
    rows = store.list_switch_channels(system_id, device_id)
    if not rows:
        return
    try:
        await ha.remove_zha_groups([r["group_id"] for r in rows])
    except Exception as exc:  # noqa: BLE001 - grupper uten bryter er ufarlige
        logger.warning("Kunne ikke slette kanalgrupper for %s: %s", device_id, exc)
    store.delete_switch_channels(system_id, device_id)


# -- Enhetsgrupper ------------------------------------------------------------

def _list_groups(ctx: _Context, store: GatewayStateStore, system_id: str) -> list[dict[str, Any]]:
    names = store.list_device_group_names(system_id)
    channel_rows = store.list_switch_channels(system_id)
    by_group = {r["group_id"]: r for r in channel_rows}
    result: list[dict[str, Any]] = []
    for group_id, group in sorted(ctx.groups_by_id.items()):
        if group_id == 0:  # zigpy/ZLL sin standardgruppe med koordinatoren
            continue
        row = by_group.get(group_id)
        item: dict[str, Any] = {
            "id": str(group_id),
            "device_ids": sorted(ctx.member_device_ids(group_id)),
        }
        if row is not None:
            switch = ctx.by_id.get(row["device_id"]) or {}
            count = len(switch_channels(ctx.zha_info(switch))) if switch else 1
            item.update(
                kind="system",
                name=channel_title(switch, row["channel"], count) if switch else str(group.get("name")),
                source={"device_id": row["device_id"], "channel": row["channel"]},
                used_by=[],
            )
        else:
            item.update(
                kind="user",
                name=names.get(group_id) or str(group.get("name") or f"Gruppe {group_id}"),
                source=None,
                used_by=[
                    {"device_id": r["device_id"], "channel": r["channel"]}
                    for r in channel_rows
                    if r.get("follows_group_id") == group_id
                ],
            )
        result.append(item)
    result.sort(key=lambda g: (g["kind"] != "user", g["name"].lower()))
    return result


async def list_groups(store: GatewayStateStore, system_id: str) -> list[dict[str, Any]]:
    ctx = await _load()
    return _list_groups(ctx, store, system_id)


def _find_group(groups: list[dict[str, Any]], group_id: int) -> dict[str, Any]:
    group = next((g for g in groups if g["id"] == str(group_id)), None)
    if group is None:
        raise BindingError(404, "Device group not found")
    return group


async def _sync_followers(ctx: _Context, store: GatewayStateStore, system_id: str, group_id: int) -> None:
    members = ctx.members(group_id)
    for row in store.list_switch_channels(system_id):
        if row.get("follows_group_id") == group_id:
            await _sync_members(ctx, row["group_id"], members)


async def create_group(
    store: GatewayStateStore, system_id: str, name: str, device_ids: list[str]
) -> dict[str, Any]:
    name = name.strip()
    if not name:
        raise BindingError(400, "name must not be empty")
    async with _lock:
        ctx = await _load()
        members = _validate_targets(ctx, {}, device_ids)
        # ZHA-navnet må være unikt og kan ikke endres - visningsnavnet ligger hos gatewayen
        group_id = await _create_group(f"Simplify gruppe {uuid4().hex[:8]}")
        store.set_device_group_name(system_id, group_id, name)
        ctx.groups_by_id[group_id] = {"group_id": group_id, "members": []}
        await _sync_members(ctx, group_id, members)
        ctx = await _load()
        return _find_group(_list_groups(ctx, store, system_id), group_id)


async def update_group(
    store: GatewayStateStore,
    system_id: str,
    group_id: int,
    *,
    name: str | None = None,
    device_ids: list[str] | None = None,
) -> dict[str, Any]:
    async with _lock:
        ctx = await _load()
        group = _find_group(_list_groups(ctx, store, system_id), group_id)
        if group["kind"] == "system":
            raise BindingError(400, "System groups are managed from the switch")
        if name is not None:
            if not name.strip():
                raise BindingError(400, "name must not be empty")
            store.set_device_group_name(system_id, group_id, name.strip())
        if device_ids is not None:
            await _sync_members(ctx, group_id, _validate_targets(ctx, {}, device_ids))
            ctx = await _load()
            await _sync_followers(ctx, store, system_id, group_id)
        ctx = await _load()
        return _find_group(_list_groups(ctx, store, system_id), group_id)


async def delete_group(store: GatewayStateStore, system_id: str, group_id: int) -> None:
    async with _lock:
        ctx = await _load()
        group = _find_group(_list_groups(ctx, store, system_id), group_id)
        if group["kind"] == "system":
            raise BindingError(400, "System groups are managed from the switch")
        if group["used_by"]:
            raise BindingError(409, "The group is used by a switch - change the switch binding first")
        try:
            await ha.remove_zha_groups([group_id])
        except ha.HACommandError as exc:
            raise BindingError(502, f"Could not delete Zigbee group: {exc}")
        store.set_device_group_name(system_id, group_id, None)
