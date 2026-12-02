"""Reparer og erstatt Zigbee-enheter.

**Reparer** - samme fysiske enhet (samme IEEE) pares på nytt, typisk etter fabrikkreset eller
når den har falt ut av nettverket. ZHA kjenner igjen IEEE-en og beholder enheten, entitetene og
historikken, og rekonfigurerer rapportering selv ved rejoin. Det ZHA ikke vet, er at enheten har
glemt det som lå lagret i den: gruppemedlemskap (målenheter for brytere og enhetsgrupper) og
bryterens egne bindinger. Det legges inn på nytt her.

**Erstatt** - en ny enhet (ny IEEE) tar plassen til en gammel:
  1. Øyeblikksbilde av den gamle: navn, rom, entiteter, gruppemedlemskap, bryterkanaler.
  2. Den gamle fjernes fra Zigbee-nettverket og HA (`zha.remove`). Feiler det, er ingenting
     endret.
  3. Den nye legges inn i de samme Zigbee-gruppene (bryterkanaler og enhetsgrupper).
  4. Den nye enhetens entiteter får den gamles entity_id-er. HA sin recorder flytter da ikke
     historikk (målet finnes fra før i states_meta/statistics_meta), men skriver nye målinger
     videre på den gamle historikken - insights og energistatistikk fortsetter uten brudd.
  5. Navn og rom kopieres i HA. Gatewayens egne referanser (ikon, favoritter, bryterkanaler,
     automasjoner) flyttes til ny device_id, og automasjonene kompileres på nytt.
  6. Er enheten en bryter, får den nye bryteren de samme kanalgruppene og bindes til dem
     (tvunget - den er våken rett etter paring).

Arkitekturprinsipp 3: alt går via HA sitt offentlige WebSocket-API (entity/device-registeret og
ZHA-kommandoer), ingen HA-interne objekter.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import app.ha_client as ha
import app.switch_bindings as sb
from app.state_store import GatewayStateStore

logger = logging.getLogger("device_replacement")

# Fjerner en ZHA-enhet og venter til den er borte (main.py sin `_remove_zha_device`)
DeviceRemover = Callable[[str, str], Awaitable[None]]
# Kompilerer en lagret automasjon på nytt (main.py)
AutomationRecompiler = Callable[[str, str], Awaitable[None]]

RENAME_ATTEMPTS = 10
RENAME_RETRY_SECONDS = 0.5

_lock = asyncio.Lock()


class ReplacementError(Exception):
    """Feil som skal ut til appen - `status_code`/`detail` mappes rett til `HTTPException`."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------------------
# Rene hjelpere
# ---------------------------------------------------------------------------

def _entity_key(entry: dict[str, Any], ieee: str) -> tuple[str, str] | None:
    """(domene, unique_id uten IEEE). ZHA sine unique_id-er er `<ieee>-<endepunkt>-<cluster>...`,
    så resten er lik for samme modell uansett hvilken fysisk enhet det er."""
    entity_id = str(entry.get("entity_id") or "")
    unique_id = str(entry.get("unique_id") or "")
    if "." not in entity_id or not unique_id.lower().startswith(ieee.lower()):
        return None
    return entity_id.split(".", 1)[0], unique_id[len(ieee):]


def _fallback_key(entry: dict[str, Any]) -> tuple[str, str, str]:
    """For ulike modeller: (domene, translation_key, originalnavn)."""
    entity_id = str(entry.get("entity_id") or "")
    return (
        entity_id.split(".", 1)[0],
        str(entry.get("translation_key") or ""),
        str(entry.get("original_name") or ""),
    )


def match_entities(
    old_entries: list[dict[str, Any]],
    old_ieee: str,
    new_entries: list[dict[str, Any]],
    new_ieee: str,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]]]:
    """Parer gamle og nye entiteter. Returnerer (par, gamle uten motpart)."""
    new_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in new_entries:
        key = _entity_key(entry, new_ieee)
        if key is not None:
            new_by_key.setdefault(key, entry)

    fallback: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for entry in new_entries:
        fallback.setdefault(_fallback_key(entry), []).append(entry)

    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    unmatched: list[dict[str, Any]] = []
    used: set[str] = set()
    for old in sorted(old_entries, key=lambda e: str(e.get("entity_id"))):
        key = _entity_key(old, old_ieee)
        candidate = new_by_key.get(key) if key else None
        if candidate is None or candidate["entity_id"] in used:
            options = [e for e in fallback.get(_fallback_key(old), []) if e["entity_id"] not in used]
            candidate = options[0] if len(options) == 1 else None
        if candidate is None:
            unmatched.append(old)
            continue
        used.add(candidate["entity_id"])
        pairs.append((old, candidate))
    return pairs, unmatched


def group_memberships(ctx: sb._Context, ieee: str) -> list[tuple[int, int]]:
    """(gruppe-ID, endepunkt) enheten er medlem av. Gruppe 0 (ZLL-standard) hoppes over."""
    result: list[tuple[int, int]] = []
    for group_id in sorted(ctx.groups_by_id):
        if group_id == 0:
            continue
        for member_ieee, ep in ctx.members(group_id):
            if member_ieee == ieee:
                result.append((group_id, ep))
    return result


def _group_endpoint(ctx: sb._Context, device: dict[str, Any], wanted: int) -> int | None:
    """Samme endepunkt hvis den nye enheten kan være gruppemedlem der, ellers dens første."""
    endpoints = sb.signature_endpoints(ctx.zha_info(device))
    if wanted in endpoints and sb.GROUPS in endpoints[wanted][0]:
        return wanted
    return sb.target_endpoint(ctx.zha_info(device))


# ---------------------------------------------------------------------------
# Felles
# ---------------------------------------------------------------------------

async def _load() -> sb._Context:
    try:
        return await sb._load()
    except sb.BindingError as exc:
        raise ReplacementError(exc.status_code, exc.detail)


def _get_zigbee_device(ctx: sb._Context, device_id: str, what: str) -> dict[str, Any]:
    device = ctx.by_id.get(device_id)
    if device is None:
        raise ReplacementError(404, f"{what} not found")
    if not device.get("_zha_ieee"):
        raise ReplacementError(400, f"{what} is not a Zigbee device")
    if device["_zha_ieee"] in ctx.coordinator_ieees:
        raise ReplacementError(400, "The Zigbee coordinator can't be repaired or replaced")
    return device


async def _restore_groups(
    ieee: str, memberships: list[tuple[int, int]], *, readd: bool
) -> tuple[int, list[int]]:
    """Legger enheten inn i gruppene. `readd`: fjern først (zigpy kan tro at enheten
    fortsatt er medlem selv om den har glemt det - fabrikkreset). Returnerer (ok, feilet)."""
    ok, failed = 0, []
    for group_id, ep in memberships:
        member = [{"ieee": ieee, "endpoint_id": ep}]
        try:
            if readd:
                await ha.remove_zha_group_members(group_id, member)
            await ha.add_zha_group_members(group_id, member)
            ok += 1
        except ha.HACommandError as exc:
            logger.warning("Gruppemedlemskap feilet [gruppe=0x%04X, ieee=%s]: %s", group_id, ieee, exc)
            failed.append(group_id)
    if memberships:
        # zigpy registrerer bare medlemmer som svarte SUCCESS - sjekk hva som faktisk ble lagret
        fresh = await sb._load()
        failed = sorted({g for g, ep in memberships if (ieee, ep) not in fresh.members(g)} | set(failed))
        ok = len(memberships) - len(failed)
    return ok, failed


# ---------------------------------------------------------------------------
# Reparer
# ---------------------------------------------------------------------------

async def repair(store: GatewayStateStore, system_id: str, device_id: str) -> dict[str, Any]:
    """Kalles når enheten har kommet tilbake i nettverket (samme IEEE). Legger inn igjen
    gruppemedlemskap og bryterbindinger."""
    async with _lock:
        ctx = await _load()
        device = _get_zigbee_device(ctx, device_id, "Device")
        ieee = device["_zha_ieee"]
        memberships = group_memberships(ctx, ieee)
        ok, failed = await _restore_groups(ieee, memberships, readd=True)
        rebinding = sb.supports_binding(device)
        if rebinding:
            await sb.prebind(store, system_id, device_id)
        report = {
            "device_id": device_id,
            "groups_restored": ok,
            "groups_failed": failed,
            "bindings_requeued": rebinding,
        }
        logger.info("Enhet reparert [device=%s, ieee=%s, %s]", device_id, ieee, report)
        return report


# ---------------------------------------------------------------------------
# Erstatt
# ---------------------------------------------------------------------------

def _check_compatible(
    ctx: sb._Context,
    store: GatewayStateStore,
    system_id: str,
    old: dict[str, Any],
    new: dict[str, Any],
) -> list[str]:
    """Kaster `ReplacementError` hvis den nye enheten ikke kan ta plassen. Returnerer
    advarsler (f.eks. annen modell)."""
    warnings: list[str] = []
    if old["id"] == new["id"]:
        raise ReplacementError(400, "A device can't replace itself - use repair instead")
    old_type, new_type = old.get("device_type"), new.get("device_type")
    if old_type != new_type:
        raise ReplacementError(
            400, f"The new device is a different kind of device ({new_type}, expected {old_type})"
        )
    if (old.get("model") or "") != (new.get("model") or ""):
        warnings.append(f"Different model: {old.get('model')} -> {new.get('model')}")

    old_rows = store.list_switch_channels(system_id, old["id"])
    if old_rows:
        if not sb.supports_binding(new):
            raise ReplacementError(400, "The new device can't be bound directly like the old switch")
        new_channels = set(sb.switch_channels(ctx.zha_info(new)))
        missing = sorted(r["channel"] for r in old_rows if r["channel"] not in new_channels)
        if missing:
            raise ReplacementError(
                400,
                "The new switch has fewer channels - set the channel selector to match the old "
                f"one (missing: {', '.join(map(str, missing))})",
            )
    new_rows = store.list_switch_channels(system_id, new["id"])
    if any(r.get("target_type") for r in new_rows):
        raise ReplacementError(409, "The new switch already has bindings - remove them first")
    return warnings


async def _rename_entities(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]]
) -> tuple[int, list[str]]:
    """Gir nye entiteter de gamles entity_id (+ brukerens navn/ikon). Den gamle er nettopp
    fjernet, men HA kan bruke et øyeblikk på å frigjøre id-en - prøv igjen noen ganger."""
    moved, failed = 0, []
    for old, new in pairs:
        fields: dict[str, Any] = {}
        if old["entity_id"] != new["entity_id"]:
            fields["new_entity_id"] = old["entity_id"]
        for key in ("name", "icon"):
            if old.get(key):
                fields[key] = old[key]
        if old.get("disabled_by") == "user":
            fields["disabled_by"] = "user"
        if old.get("hidden_by") == "user":
            fields["hidden_by"] = "user"
        if not fields:
            moved += 1
            continue
        for attempt in range(RENAME_ATTEMPTS):
            try:
                await ha.update_entity(new["entity_id"], **fields)
                moved += 1
                break
            except ha.HACommandError as exc:
                if attempt == RENAME_ATTEMPTS - 1:
                    logger.warning("Kunne ikke flytte %s -> %s: %s", new["entity_id"], old["entity_id"], exc)
                    failed.append(old["entity_id"])
                else:
                    await asyncio.sleep(RENAME_RETRY_SECONDS)
    return moved, failed


async def replace(
    store: GatewayStateStore,
    system_id: str,
    old_device_id: str,
    new_device_id: str,
    *,
    remove_device: DeviceRemover,
    recompile_automation: AutomationRecompiler,
    replaced_by: str | None = None,
) -> dict[str, Any]:
    async with _lock:
        ctx = await _load()
        old = _get_zigbee_device(ctx, old_device_id, "Device")
        new = _get_zigbee_device(ctx, new_device_id, "New device")
        warnings = _check_compatible(ctx, store, system_id, old, new)
        old_ieee, new_ieee = old["_zha_ieee"], new["_zha_ieee"]

        try:
            registry = await ha.get_entity_registry()
        except Exception as exc:
            raise ReplacementError(502, f"HA utilgjengelig: {exc}")
        old_entries = [e for e in registry if e.get("device_id") == old_device_id]
        new_entries = [e for e in registry if e.get("device_id") == new_device_id]
        pairs, unmatched = match_entities(old_entries, old_ieee, new_entries, new_ieee)
        memberships = group_memberships(ctx, old_ieee)

        # Tomme kanalgrupper fra forhåndsbinding av den nye bryteren erstattes av den gamles
        stale_rows = store.list_switch_channels(system_id, new_device_id)
        if stale_rows:
            await sb.remove_switch(store, system_id, new_device_id)

        # 2. Fjern den gamle. Feiler dette, er ingenting endret.
        await remove_device(old_device_id, old_ieee)

        # 3. Gruppemedlemskap
        new_memberships: list[tuple[int, int]] = []
        for group_id, ep in memberships:
            target_ep = _group_endpoint(ctx, new, ep)
            if target_ep is not None:
                new_memberships.append((group_id, target_ep))
        groups_ok, groups_failed = await _restore_groups(new_ieee, new_memberships, readd=False)
        groups_failed += [g for g, ep in memberships if _group_endpoint(ctx, new, ep) is None]

        # 4. Entiteter (historikk/insights følger entity_id)
        moved, rename_failed = await _rename_entities(pairs)

        # 5. Navn/rom i HA og gatewayens egne referanser
        device_fields: dict[str, Any] = {}
        if old.get("name_by_user"):
            device_fields["name_by_user"] = old["name_by_user"]
        if old.get("area_id"):
            device_fields["area_id"] = old["area_id"]
        if device_fields:
            try:
                await ha.update_device(new_device_id, device_fields)
            except ha.HACommandError as exc:
                warnings.append(f"Name/room not copied: {exc}")

        changed = store.replace_device_references(system_id, old_device_id, new_device_id)
        recompile_failed: list[str] = []
        for automation_id in changed["automation_ids"]:
            try:
                await recompile_automation(system_id, automation_id)
            except Exception as exc:  # noqa: BLE001 - automasjonen er lagret, feilen vises der
                logger.warning("Rekompilering feilet [automation=%s]: %s", automation_id, exc)
                recompile_failed.append(automation_id)

        # 6. Bryter: samme kanalgrupper (eller nye, tomme), bind den nye bryteren mens den er
        # våken. Ingen effekt for enheter som ikke er brytere.
        await sb.prebind(store, system_id, new_device_id)

    report = {
        "old_device_id": old_device_id,
        "new_device_id": new_device_id,
        "entities_moved": moved,
        "entities_unmatched": sorted(e["entity_id"] for e in unmatched) + rename_failed,
        "groups_restored": groups_ok,
        "groups_failed": sorted(set(groups_failed)),
        "switch_channels_moved": changed["switch_channels"],
        "automations_updated": len(changed["automation_ids"]),
        "automations_failed": recompile_failed,
        "favorites_updated": changed["favorites"],
        "warnings": warnings,
    }
    store.record_device_replacement(system_id, old_device_id, new_device_id, replaced_by, report)
    logger.info(
        "Enhet erstattet [old=%s, new=%s, old_ieee=%s, new_ieee=%s, %s]",
        old_device_id, new_device_id, old_ieee, new_ieee, report,
    )
    return report
