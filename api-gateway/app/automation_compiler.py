"""
Kompilerer Namron sitt capability-baserte automasjons-`definition`-skjema
(docs/api/automation-model.md i app-repoet) til en native HA-automasjonskonfig.

Ren, synkron og testbar uten HA: alt som krever et faktisk HA-oppslag (hvilke entiteter en
enhet har, hvilken entitet moduset ligger på, ...) hentes av kalleren (main.py) på forhånd og
gis inn som `CompileContext`. Denne modulen gjør ingen nettverkskall selv.

Kjerneinnsikt fra proposalet: nesten alt kompilerer til vanlige HA-primitiver (`trigger`,
service-kall). Det ene unntaket er AND/OR-treet, som krever ekte tre-verdi-logikk
(sann/usann/**ukjent** - se "Referanser til slettede enheter" i automation-model.md) for at en
slettet eller frakoblet enhet skal gi "gjør ingenting" i stedet for stille å telle som usann.
HA sin egen `condition: and/or` kjenner bare sann/usann, så AND/OR-treet kompileres i stedet til
to Jinja-uttrykk (én for "er treet sant", én for "er treet usant") brukt i en `choose:`-handling
uten `default:` - se `_compile_condition_tree`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.capabilities import CapabilityError, resolve_capability_watch


class CompileError(ValueError):
    """Kastes når en `definition` ikke lar seg kompilere - f.eks. en referanse til en enhet,
    mode eller automasjon som ikke finnes, eller et felt/verdi som ikke gir mening. Fanges av
    main.py og lagres som automasjonens `compile_error` i stedet for å kaste helt til klienten -
    en automasjon med en ugyldig referanse skal fortsatt kunne LAGRES (se
    "Referanser til slettede enheter" i automation-model.md), bare ikke kjøre i HA før den er
    rettet.
    """


@dataclass
class CompileContext:
    """Alt kompilatoren trenger av HA-oppslag, hentet av kalleren på forhånd (se modul-docstring)."""

    # device_id -> den enhetens grupperte HA-entiteter (samme format som
    # `ha_client.get_devices()` returnerer per enhet - `entity_id`/`state`/`attributes`).
    entities_by_device_id: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # HA-entiteten husmoduset ligger på (`_MODE_ENTITY_ID` i ha_client.py).
    mode_entity_id: str | None = None
    # Værentiteten (`weather.*`), resolvt av `ha_client.get_weather_entity_id()`.
    weather_entity_id: str | None = None
    # Alle entity_id-er i systemet - kun brukt av `system_device` sin "any"-variant.
    all_entity_ids: list[str] = field(default_factory=list)
    # Namron automation_id -> den MÅL-automasjonens faktiske HA entity_id (`automation.<slug>`,
    # IKKE dens `ha_automation_id`/unique_id - se ha_client.py sin
    # `resolve_automation_entity_ids` for hvorfor de er forskjellige), for
    # `action.type: automation` (start/enable/disable en ANNEN automasjon - se
    # `_compile_automation_action`).
    automation_entity_id_by_automation_id: dict[str, str] = field(default_factory=dict)
    # device_id -> den ene entiteten `system_device` skal overvåke online/offline-status på
    # (typisk enhetens første/primære entitet - "er enheten unavailable" er det samme for
    # alle entiteter på én enhet i praksis).
    primary_entity_id_by_device_id: dict[str, str] = field(default_factory=dict)
    # Automasjonen som kompileres og systemet den hører til - legges i `simplify_notification`-
    # hendelsen slik at gatewayen vet hvor et varsel kom fra (se `_compile_push_notification_action`).
    automation_id: str | None = None
    system_id: str | None = None


# ---------------------------------------------------------------------------
# Trigger
# ---------------------------------------------------------------------------

def compile_trigger(trigger: dict[str, Any], ctx: CompileContext) -> list[dict[str, Any]]:
    """Kompilerer `definition.trigger` til HA sin `triggers:`-liste (nesten alltid étt element -
    unntaket er `system_device` sin "any"-variant, som er én trigger med en `entity_id`-liste,
    fortsatt returnert som en liste med ett element for et enhetlig kall-mønster)."""
    trigger_type = trigger.get("type")

    if trigger_type == "time_at":
        return [{"platform": "time", "at": trigger["time"]}]

    if trigger_type == "time_every":
        unit = trigger["unit"]
        value = int(trigger["value"])
        field_name = {"seconds": "seconds", "minutes": "minutes", "hours": "hours"}.get(unit)
        if field_name is None:
            raise CompileError(f"time_every: ukjent enhet '{unit}' (kun seconds/minutes/hours)")
        return [{"platform": "time_pattern", field_name: f"/{value}"}]

    if trigger_type == "astro":
        event = trigger["event"]
        if event not in ("sunrise", "sunset"):
            raise CompileError(f"astro: ukjent event '{event}'")
        offset_minutes = int(trigger.get("offset_minutes", 0))
        direction = trigger.get("direction", "after")
        sign = "" if direction == "after" else "-"
        return [{"platform": "sun", "event": event, "offset": f"{sign}00:{offset_minutes:02d}:00"}]

    if trigger_type == "weather":
        if not ctx.weather_entity_id:
            raise CompileError("Ingen værentitet funnet i HA")
        return [
            {
                "platform": "state",
                "entity_id": ctx.weather_entity_id,
                "attribute": trigger["attribute"],
            }
        ]

    if trigger_type == "mode_changed":
        if not ctx.mode_entity_id:
            raise CompileError("Ingen mode-entitet konfigurert")
        return [{"platform": "state", "entity_id": ctx.mode_entity_id}]

    if trigger_type == "mode_changed_to":
        if not ctx.mode_entity_id:
            raise CompileError("Ingen mode-entitet konfigurert")
        return [{"platform": "state", "entity_id": ctx.mode_entity_id, "to": trigger["mode_id"]}]

    if trigger_type == "manual":
        return []

    if trigger_type == "system_device":
        state = trigger.get("state")
        if state not in ("online", "offline"):
            raise CompileError(f"system_device: ukjent state '{state}'")
        device_id = trigger.get("device_id")
        if device_id == "any":
            if not ctx.all_entity_ids:
                raise CompileError("Ingen enheter i systemet å overvåke for system_device: any")
            entity_id: str | list[str] = list(ctx.all_entity_ids)
        else:
            entity_id = ctx.primary_entity_id_by_device_id.get(device_id or "")
            if not entity_id:
                raise CompileError(f"Enhet '{device_id}' finnes ikke")
        cfg: dict[str, Any] = {"platform": "state", "entity_id": entity_id}
        if state == "offline":
            cfg["to"] = "unavailable"
        else:
            cfg["from"] = "unavailable"
        return [cfg]

    if trigger_type == "device":
        return [_compile_device_trigger(trigger, ctx)]

    raise CompileError(f"Ukjent trigger-type '{trigger_type}'")


def _compile_device_trigger(trigger: dict[str, Any], ctx: CompileContext) -> dict[str, Any]:
    device_id = trigger["device_id"]
    entities = ctx.entities_by_device_id.get(device_id)
    if not entities:
        raise CompileError(f"Enhet '{device_id}' finnes ikke")
    try:
        watch = resolve_capability_watch(entities, trigger["capability_id"])
    except CapabilityError as exc:
        raise CompileError(str(exc)) from exc

    comparator = trigger["comparator"]
    cfg: dict[str, Any]
    if comparator == "changed":
        cfg = {"platform": "state", "entity_id": watch.entity_id}
        if watch.attribute:
            # Bare når akkurat denne verdien endres (f.eks. lysstyrken), ikke ved hver
            # attributtendring på entiteten.
            cfg["attribute"] = watch.attribute
    elif comparator == "is_true":
        cfg = {"platform": "template", "value_template": _as_template(watch.value_template)}
    elif comparator == "is_false":
        cfg = {"platform": "template", "value_template": _as_template(f"not ({watch.value_template})")}
    elif comparator in ("above", "below", "between"):
        cfg = {"platform": "numeric_state", "entity_id": watch.entity_id}
        if watch.attribute:
            # Verdien ligger ikke i tilstanden (et lys er "on", en termostat "heat") -
            # numeric_state må lese den normaliserte verdien. Uten dette sammenlignet triggeren
            # f.eks. "heat" med et tall og slo aldri til.
            expr = watch.value_template
            if watch.unknown_template:
                # Ingen verdi (f.eks. slukket lys) -> ikke et tall -> numeric_state slår ikke til.
                expr = f"none if ({watch.unknown_template}) else ({expr})"
            cfg["value_template"] = _as_template(expr)
        if comparator == "above":
            cfg["above"] = trigger["value"]
        elif comparator == "below":
            cfg["below"] = trigger["value"]
        else:
            cfg["above"] = trigger["value_min"]
            cfg["below"] = trigger["value_max"]
    else:
        raise CompileError(f"Ukjent comparator '{comparator}'")

    if "for" in trigger:
        cfg["for"] = trigger["for"]
    return cfg


def _as_template(expr: str) -> str:
    return f"{{{{ {expr} }}}}"


# ---------------------------------------------------------------------------
# Condition-tre (AND/OR, Kleene-logikk - se modul-docstring)
# ---------------------------------------------------------------------------

def _leaf_value_expr(node: dict[str, Any], ctx: CompileContext) -> str:
    """Returnerer et Jinja-uttrykk (streng, uten `{{ }}`) som gir 'true'/'false'/'unknown' for
    én løvnode. Wrappes rundt en tilgjengelighets-sjekk av den underliggende entiteten, slik at
    en slettet/frakoblet enhet konsekvent gir 'unknown' uansett comparator."""
    node_type = node.get("type")

    if node_type == "device":
        device_id = node["device_id"]
        entities = ctx.entities_by_device_id.get(device_id)
        if not entities:
            # Enheten finnes ikke lenger - ingen entity_id å sjekke tilgjengelighet mot i det
            # hele tatt, så løvnoden er ukjent uten forbehold (se "Referanser til slettede
            # enheter" i automation-model.md - dette er selve poenget, ikke en feilhåndtering
            # som skal kastes videre).
            return "'unknown'"
        try:
            watch = resolve_capability_watch(entities, node["capability_id"])
        except CapabilityError:
            return "'unknown'"
        value_expr = _comparator_value_expr(watch.value_template, node)
        unknown_check = f"states('{watch.entity_id}') in ['unknown', 'unavailable']"
        if watch.unknown_template:
            unknown_check = f"{unknown_check} or ({watch.unknown_template})"
        return f"('unknown' if {unknown_check} else ({value_expr}))"

    if node_type == "mode":
        if not ctx.mode_entity_id:
            return "'unknown'"
        mode_entity_id = ctx.mode_entity_id
        comparator = node.get("comparator", "is_true")
        is_match = f"(states('{mode_entity_id}') == '{node['mode_id']}')"
        if comparator == "is_false":
            check = f"not {is_match}"
        elif comparator == "is_true":
            check = is_match
        else:
            raise CompileError(f"mode-condition: ukjent comparator '{comparator}'")
        return (
            f"('unknown' if states('{mode_entity_id}') in ['unknown', 'unavailable'] "
            f"else ('true' if {check} else 'false'))"
        )

    raise CompileError(f"Ukjent condition-nodetype '{node_type}' (kun 'device'/'mode' støttet i AND/OR ennå)")


def _comparator_value_expr(value_template: str, node: dict[str, Any]) -> str:
    comparator = node.get("comparator")
    if comparator == "changed":
        raise CompileError("'changed' er en trigger-comparator, ikke en condition-comparator")
    if comparator == "is_true":
        return f"('true' if ({value_template}) else 'false')"
    if comparator == "is_false":
        return f"('true' if not ({value_template}) else 'false')"
    if comparator == "above":
        return f"('true' if ({value_template}) > {node['value']} else 'false')"
    if comparator == "below":
        return f"('true' if ({value_template}) < {node['value']} else 'false')"
    if comparator == "between":
        return (
            f"('true' if ({node['value_min']} <= ({value_template})) "
            f"and (({value_template}) <= {node['value_max']}) else 'false')"
        )
    raise CompileError(f"Ukjent comparator '{comparator}'")


def _compile_condition_node(node: dict[str, Any], ctx: CompileContext) -> str:
    """Returnerer et Jinja-uttrykk (streng) som gir 'true'/'false'/'unknown' for en hel node -
    enten en gruppe (`op`) eller en løvnode (`type`)."""
    if "op" in node:
        op = node["op"]
        children = node.get("conditions") or []
        if not children:
            raise CompileError(f"Condition-gruppe ('{op}') uten noen conditions")
        child_exprs = [_compile_condition_node(child, ctx) for child in children]
        if op == "and":
            return _kleene_and(child_exprs)
        if op == "or":
            return _kleene_or(child_exprs)
        raise CompileError(f"Ukjent group-op '{op}' (kun 'and'/'or' støttet i v1)")

    return _leaf_value_expr(node, ctx)


def _kleene_and(child_exprs: list[str]) -> str:
    # Kleene AND: usann hvis minst én operand er usann (uansett de andre - kortslutning);
    # ellers ukjent hvis minst én er ukjent; ellers sann.
    false_check = " or ".join(f"(({expr}) == 'false')" for expr in child_exprs)
    unknown_check = " or ".join(f"(({expr}) == 'unknown')" for expr in child_exprs)
    return f"('false' if {false_check} else ('unknown' if {unknown_check} else 'true'))"


def _kleene_or(child_exprs: list[str]) -> str:
    # Kleene OR: sann hvis minst én operand er sann (kortslutning); ellers ukjent hvis minst én
    # er ukjent; ellers usann.
    true_check = " or ".join(f"(({expr}) == 'true')" for expr in child_exprs)
    unknown_check = " or ".join(f"(({expr}) == 'unknown')" for expr in child_exprs)
    return f"('true' if {true_check} else ('unknown' if {unknown_check} else 'false'))"


def compile_condition_tree(condition: dict[str, Any] | None, ctx: CompileContext) -> str | None:
    """Kompilerer `definition.condition` (rot-noden, se automation-model.md) til ett Jinja-uttrykk
    som gir 'true'/'false'/'unknown'. `None` hvis det ikke finnes noen AND/OR-betingelse i det
    hele tatt (automasjonen har bare Action True, ingen Action False - se `compile_actions`)."""
    if not condition:
        return None
    return _compile_condition_node(condition, ctx)


# ---------------------------------------------------------------------------
# Action
# ---------------------------------------------------------------------------

def _compile_delay(step: dict[str, Any]) -> dict[str, Any] | None:
    delay = step.get("delay")
    if not delay:
        return None
    return {"delay": delay}


def _compile_device_action(step: dict[str, Any], ctx: CompileContext) -> dict[str, Any]:
    from app.capabilities import resolve_capability_command  # local import, avoid cycle at module load

    device_id = step["device_id"]
    entities = ctx.entities_by_device_id.get(device_id)
    if not entities:
        raise CompileError(f"Enhet '{device_id}' finnes ikke")
    try:
        command = resolve_capability_command(entities, step["capability_id"], step["value"])
    except CapabilityError as exc:
        raise CompileError(str(exc)) from exc

    service_data = dict(command["service_data"])
    if step.get("transition") is not None and command["domain"] == "light":
        service_data["transition"] = step["transition"]
    return {"service": f"{command['domain']}.{command['service']}", "data": service_data}


def _compile_mode_action(step: dict[str, Any], ctx: CompileContext) -> dict[str, Any]:
    if not ctx.mode_entity_id:
        raise CompileError("Ingen mode-entitet konfigurert")
    return {
        "service": "input_select.select_option",
        "data": {"entity_id": ctx.mode_entity_id, "option": step["mode_id"]},
    }


def _compile_automation_action(step: dict[str, Any], ctx: CompileContext) -> dict[str, Any]:
    target_entity_id = ctx.automation_entity_id_by_automation_id.get(step["automation_id"])
    if not target_entity_id:
        raise CompileError(
            f"Automasjon '{step['automation_id']}' er ikke kompilert i HA ennå (lagre den først)"
        )
    op = step.get("op")
    service = {"start": "automation.trigger", "enable": "automation.turn_on", "disable": "automation.turn_off"}.get(op)
    if service is None:
        raise CompileError(f"automation-action: ukjent op '{op}'")
    return {"service": service, "data": {"entity_id": target_entity_id}}


# HA-hendelsen et push-varsel kompileres til. Gatewayen lytter på den (app/notifications.py),
# lagrer varselet lokalt og sender det videre via CloudConnector. Tidligere ble det kompilert til
# `notify.notify`, som ikke finnes i en standard HA-installasjon - varselet forsvant stille.
NOTIFICATION_EVENT_TYPE = "simplify_notification"


def _compile_push_notification_action(step: dict[str, Any], ctx: CompileContext) -> dict[str, Any]:
    """En `event`-handling er alltid gyldig i HA (krever ingen notify-integrasjon), og holder
    selve leveransen i gatewayen - lokal-first: varselet lagres lokalt selv uten internett."""
    return {
        "event": NOTIFICATION_EVENT_TYPE,
        "event_data": {
            "title": step.get("title", ""),
            "body": step.get("body", ""),
            "automation_id": ctx.automation_id,
            "system_id": ctx.system_id,
        },
    }


def _compile_action_step(step: dict[str, Any], ctx: CompileContext) -> list[dict[str, Any]]:
    step_type = step.get("type")
    if step_type == "device":
        compiled = _compile_device_action(step, ctx)
    elif step_type == "mode":
        compiled = _compile_mode_action(step, ctx)
    elif step_type == "automation":
        compiled = _compile_automation_action(step, ctx)
    elif step_type == "push_notification":
        compiled = _compile_push_notification_action(step, ctx)
    else:
        raise CompileError(f"Ukjent action-type '{step_type}'")

    # Se "Referanser til slettede enheter" i automation-model.md: ett steg som feiler (f.eks.
    # fordi enheten er slettet mellom lagring og kjøring) skal ikke stoppe resten av
    # sekvensen.
    compiled["continue_on_error"] = True

    delay = _compile_delay(step)
    return [delay, compiled] if delay else [compiled]


def compile_actions(steps: list[dict[str, Any]], ctx: CompileContext) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for step in steps or []:
        actions.extend(_compile_action_step(step, ctx))
    return actions


# ---------------------------------------------------------------------------
# Helautomasjon
# ---------------------------------------------------------------------------

def compile_automation(
    definition: dict[str, Any],
    ctx: CompileContext,
    *,
    alias: str,
) -> dict[str, Any]:
    """Kompilerer en Namron `definition` til en fullstendig HA-automasjonskonfig, klar til å
    skrives via `ha_client.write_automation`. Kaster `CompileError` hvis noe i `definition`
    ikke lar seg oversette (referanse til noe som ikke finnes, ukjent felt, ...) - kalleren
    (main.py) fanger dette og lagrer det som automasjonens `compile_error` i stedet for å la
    lagringen feile helt, se `CompileError`.
    """
    trigger = definition.get("trigger")
    triggers = compile_trigger(trigger, ctx) if trigger else []

    condition_expr = compile_condition_tree(definition.get("condition"), ctx)
    action_true = definition.get("action_true") or []
    action_false = definition.get("action_false") or []

    if condition_expr is None:
        actions = compile_actions(action_true, ctx)
    else:
        choose: dict[str, Any] = {"choose": []}
        if action_true:
            choose["choose"].append(
                {
                    "conditions": [
                        {"condition": "template", "value_template": _as_template(f"({condition_expr}) == 'true'")}
                    ],
                    "sequence": compile_actions(action_true, ctx),
                }
            )
        if action_false:
            choose["choose"].append(
                {
                    "conditions": [
                        {"condition": "template", "value_template": _as_template(f"({condition_expr}) == 'false'")}
                    ],
                    "sequence": compile_actions(action_false, ctx),
                }
            )
        # Bevisst ingen `default:` - se modul-docstring: hvis verken sann- eller
        # usann-grenen matcher (treet er 'unknown'), skal ingenting kjøre.
        actions = [choose]

    config: dict[str, Any] = {
        "alias": alias,
        "triggers": triggers,
        "conditions": [],
        "actions": actions,
        "mode": "single",
    }
    # NB: ingen `labels` her. HA sin automasjonskonfig avviser feltet ("Message malformed:
    # not a valid option at 'labels'" -> 400) - HA-labels ligger i entitetsregisteret, ikke i
    # selve konfigen. Namron-mapper forblir ren gateway-metadata.
    return config
