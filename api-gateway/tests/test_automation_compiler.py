"""
Tests for automation_compiler.py. The condition-tree tests actually *render* the generated
Jinja expressions (via a stub `states()`/`state_attr()`, no live HA) rather than just asserting
on string shape - this is the only way to have real confidence the Kleene AND/OR logic ('sann'/
'usann'/'ukjent') behaves correctly, since that's the entire point of compiling to a template
instead of HA's native `condition: and/or` (see automation_compiler.py's module docstring and
docs/api/automation-model.md "Referanser til slettede enheter").
"""
import unittest

import jinja2

from app.automation_compiler import CompileContext, CompileError, compile_automation, compile_condition_tree, compile_trigger


def _entity(entity_id: str, state: str, attributes: dict | None = None) -> dict:
    return {"entity_id": entity_id, "state": state, "attributes": attributes or {}}


class _StubStates:
    """Minimal stand-in for HA's Jinja `states()`/`state_attr()` globals, backed by a plain
    entity_id -> HA state dict (same shape as the `entities_by_device_id` fixtures below)."""

    def __init__(self, entities: dict[str, dict]) -> None:
        self._entities = entities

    def states(self, entity_id: str) -> str:
        entity = self._entities.get(entity_id)
        return entity["state"] if entity else "unknown"

    def state_attr(self, entity_id: str, attribute: str):
        entity = self._entities.get(entity_id)
        if not entity:
            return None
        return entity.get("attributes", {}).get(attribute)


def render(expr: str, entities: dict[str, dict]) -> str:
    stub = _StubStates(entities)
    env = jinja2.Environment()
    env.globals["states"] = stub.states
    env.globals["state_attr"] = stub.state_attr
    return env.from_string("{{ " + expr + " }}").render().strip()


# Shared fixtures -------------------------------------------------------------

LIGHT_ON = {"light.stue": _entity("light.stue", "on", {"brightness": 128})}
LIGHT_OFF = {"light.stue": _entity("light.stue", "off")}
LIGHT_UNAVAILABLE = {"light.stue": _entity("light.stue", "unavailable")}

TEMP_SENSOR_21 = {"sensor.temp": _entity("sensor.temp", "21.5", {"device_class": "temperature"})}

MODE_HOME = {"input_select.simplify_mode": _entity("input_select.simplify_mode", "mode_home")}
MODE_UNAVAILABLE = {"input_select.simplify_mode": _entity("input_select.simplify_mode", "unavailable")}


def _ctx(**overrides) -> CompileContext:
    defaults = dict(
        entities_by_device_id={
            "dev_light": [LIGHT_ON["light.stue"]],
            "dev_temp": [TEMP_SENSOR_21["sensor.temp"]],
        },
        mode_entity_id="input_select.simplify_mode",
        weather_entity_id="weather.home",
        all_entity_ids=["light.stue", "sensor.temp"],
        primary_entity_id_by_device_id={"dev_light": "light.stue", "dev_temp": "sensor.temp"},
    )
    defaults.update(overrides)
    return CompileContext(**defaults)


class ConditionLeafRenderingTests(unittest.TestCase):
    """Renders single device/mode leaves against different entity states."""

    def test_device_is_true_leaf_available_and_on(self):
        node = {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "is_true"}
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_ON), "true")

    def test_device_is_true_leaf_available_and_off(self):
        node = {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "is_true"}
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_OFF), "false")

    def test_device_leaf_unavailable_entity_is_unknown_regardless_of_comparator(self):
        node = {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "is_true"}
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_UNAVAILABLE), "unknown")

    def test_device_leaf_deleted_device_is_unknown(self):
        node = {"type": "device", "device_id": "dev_gone", "capability_id": "onoff", "comparator": "is_true"}
        expr = compile_condition_tree(node, _ctx())
        # No entity_id to even look up - render against an empty world.
        self.assertEqual(render(expr, {}), "unknown")

    def test_numeric_above_below_between(self):
        ctx = _ctx()
        above = compile_condition_tree(
            {"type": "device", "device_id": "dev_temp", "capability_id": "measure_temperature", "comparator": "above", "value": 20},
            ctx,
        )
        below = compile_condition_tree(
            {"type": "device", "device_id": "dev_temp", "capability_id": "measure_temperature", "comparator": "below", "value": 20},
            ctx,
        )
        between = compile_condition_tree(
            {
                "type": "device", "device_id": "dev_temp", "capability_id": "measure_temperature",
                "comparator": "between", "value_min": 18, "value_max": 22,
            },
            ctx,
        )
        self.assertEqual(render(above, TEMP_SENSOR_21), "true")
        self.assertEqual(render(below, TEMP_SENSOR_21), "false")
        self.assertEqual(render(between, TEMP_SENSOR_21), "true")

    def test_mode_leaf_matches_mismatches_and_unavailable(self):
        node = {"type": "mode", "mode_id": "mode_home", "comparator": "is_true"}
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, MODE_HOME), "true")
        self.assertEqual(render(expr, {"input_select.simplify_mode": _entity("input_select.simplify_mode", "mode_away")}), "false")
        self.assertEqual(render(expr, MODE_UNAVAILABLE), "unknown")

    def test_changed_comparator_rejected_in_condition(self):
        node = {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "changed"}
        with self.assertRaises(CompileError):
            compile_condition_tree(node, _ctx())


class KleeneLogicTests(unittest.TestCase):
    """The actual point of this whole module - see class/module docstrings."""

    def _leaf(self, entity_id: str, comparator: str = "is_true") -> dict:
        return {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": comparator}

    def test_and_true_true_is_true(self):
        node = {"op": "and", "conditions": [self._leaf("light.a"), self._leaf("light.a")]}
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_ON), "true")

    def test_and_short_circuits_to_false_even_with_unknown_sibling(self):
        # One leaf is unknown (device gone), the other is a definite 'false' - AND must still
        # resolve to 'false', not 'unknown' - this is exactly the behavior specified by the
        # user for "flere AND-grupper" in automation-model.md.
        node = {
            "op": "and",
            "conditions": [
                {"type": "device", "device_id": "dev_gone", "capability_id": "onoff", "comparator": "is_true"},
                self._leaf("light.a"),
            ],
        }
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_OFF), "false")

    def test_and_is_unknown_when_no_false_sibling_exists(self):
        node = {
            "op": "and",
            "conditions": [
                {"type": "device", "device_id": "dev_gone", "capability_id": "onoff", "comparator": "is_true"},
                self._leaf("light.a"),
            ],
        }
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_ON), "unknown")

    def test_or_short_circuits_to_true_even_with_unknown_sibling(self):
        node = {
            "op": "or",
            "conditions": [
                {"type": "device", "device_id": "dev_gone", "capability_id": "onoff", "comparator": "is_true"},
                self._leaf("light.a"),
            ],
        }
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_ON), "true")

    def test_or_is_unknown_when_no_true_sibling_exists(self):
        node = {
            "op": "or",
            "conditions": [
                {"type": "device", "device_id": "dev_gone", "capability_id": "onoff", "comparator": "is_true"},
                self._leaf("light.a"),
            ],
        }
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_OFF), "unknown")

    def test_nested_group_or_inside_and(self):
        # AND( OR(leaf_a, leaf_b), leaf_c ) - single-condition-in-a-group case from
        # automation-model.md: the OR-group alone determines the AND's outcome here.
        node = {
            "op": "and",
            "conditions": [
                {"op": "or", "conditions": [self._leaf("light.a"), self._leaf("light.a")]},
                self._leaf("light.a"),
            ],
        }
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, LIGHT_ON), "true")
        self.assertEqual(render(expr, LIGHT_OFF), "false")

    def test_or_of_and_groups_matches_app_semantics(self):
        # The app's "Og-grupper": OR( AND(light on, mode home), AND(light off, mode away) ).
        # One group true -> 'true' (Så), every group false -> 'false' (Ellers).
        def mode(mode_id):
            return {"type": "mode", "mode_id": mode_id, "comparator": "is_true"}

        node = {
            "op": "or",
            "conditions": [
                {"op": "and", "conditions": [self._leaf("light.a"), mode("mode_home")]},
                {"op": "and", "conditions": [self._leaf("light.a", "is_false"), mode("mode_away")]},
            ],
        }
        expr = compile_condition_tree(node, _ctx())
        self.assertEqual(render(expr, {**LIGHT_ON, **MODE_HOME}), "true")  # group 1
        self.assertEqual(render(expr, {**LIGHT_OFF, **MODE_HOME}), "false")  # none
        away = {"input_select.simplify_mode": _entity("input_select.simplify_mode", "mode_away")}
        self.assertEqual(render(expr, {**LIGHT_OFF, **away}), "true")  # group 2
        self.assertEqual(render(expr, {**LIGHT_ON, **away}), "false")  # none

    def test_empty_group_rejected(self):
        with self.assertRaises(CompileError):
            compile_condition_tree({"op": "and", "conditions": []}, _ctx())

    def test_unknown_group_op_rejected(self):
        with self.assertRaises(CompileError):
            compile_condition_tree({"op": "xor", "conditions": [self._leaf("light.a")]}, _ctx())

    def test_no_condition_returns_none(self):
        self.assertIsNone(compile_condition_tree(None, _ctx()))
        self.assertIsNone(compile_condition_tree({}, _ctx()))


class TriggerCompilerTests(unittest.TestCase):
    def test_time_at(self):
        self.assertEqual(
            compile_trigger({"type": "time_at", "time": "07:30"}, _ctx()),
            [{"platform": "time", "at": "07:30"}],
        )

    def test_time_every_each_unit(self):
        ctx = _ctx()
        self.assertEqual(
            compile_trigger({"type": "time_every", "unit": "seconds", "value": 30}, ctx),
            [{"platform": "time_pattern", "seconds": "/30"}],
        )
        self.assertEqual(
            compile_trigger({"type": "time_every", "unit": "minutes", "value": 5}, ctx),
            [{"platform": "time_pattern", "minutes": "/5"}],
        )
        self.assertEqual(
            compile_trigger({"type": "time_every", "unit": "hours", "value": 1}, ctx),
            [{"platform": "time_pattern", "hours": "/1"}],
        )

    def test_time_every_rejects_unknown_unit(self):
        with self.assertRaises(CompileError):
            compile_trigger({"type": "time_every", "unit": "months", "value": 1}, _ctx())

    def test_astro_after_and_before(self):
        ctx = _ctx()
        after = compile_trigger(
            {"type": "astro", "event": "sunrise", "offset_minutes": 15, "direction": "after"}, ctx
        )
        before = compile_trigger(
            {"type": "astro", "event": "sunset", "offset_minutes": 15, "direction": "before"}, ctx
        )
        self.assertEqual(after, [{"platform": "sun", "event": "sunrise", "offset": "00:15:00"}])
        self.assertEqual(before, [{"platform": "sun", "event": "sunset", "offset": "-00:15:00"}])

    def test_weather_trigger_needs_weather_entity(self):
        ctx = _ctx(weather_entity_id=None)
        with self.assertRaises(CompileError):
            compile_trigger({"type": "weather", "attribute": "temperature"}, ctx)

        ctx_ok = _ctx()
        self.assertEqual(
            compile_trigger({"type": "weather", "attribute": "temperature"}, ctx_ok),
            [{"platform": "state", "entity_id": "weather.home", "attribute": "temperature"}],
        )

    def test_mode_changed_and_changed_to(self):
        ctx = _ctx()
        self.assertEqual(
            compile_trigger({"type": "mode_changed"}, ctx),
            [{"platform": "state", "entity_id": "input_select.simplify_mode"}],
        )
        self.assertEqual(
            compile_trigger({"type": "mode_changed_to", "mode_id": "mode_home"}, ctx),
            [{"platform": "state", "entity_id": "input_select.simplify_mode", "to": "mode_home"}],
        )

    def test_manual_has_no_trigger(self):
        self.assertEqual(compile_trigger({"type": "manual"}, _ctx()), [])

    def test_system_device_specific_online_offline(self):
        ctx = _ctx()
        offline = compile_trigger({"type": "system_device", "device_id": "dev_light", "state": "offline"}, ctx)
        online = compile_trigger({"type": "system_device", "device_id": "dev_light", "state": "online"}, ctx)
        self.assertEqual(offline, [{"platform": "state", "entity_id": "light.stue", "to": "unavailable"}])
        self.assertEqual(online, [{"platform": "state", "entity_id": "light.stue", "from": "unavailable"}])

    def test_system_device_any_uses_all_entities(self):
        ctx = _ctx()
        result = compile_trigger({"type": "system_device", "device_id": "any", "state": "offline"}, ctx)
        self.assertEqual(result, [{"platform": "state", "entity_id": ["light.stue", "sensor.temp"], "to": "unavailable"}])

    def test_system_device_missing_device_raises(self):
        with self.assertRaises(CompileError):
            compile_trigger({"type": "system_device", "device_id": "dev_gone", "state": "offline"}, _ctx())

    def test_device_trigger_comparators(self):
        ctx = _ctx()
        changed = compile_trigger(
            {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "changed"}, ctx
        )
        above = compile_trigger(
            {
                "type": "device", "device_id": "dev_temp", "capability_id": "measure_temperature",
                "comparator": "above", "value": 20, "for": {"minutes": 5},
            },
            ctx,
        )
        self.assertEqual(changed, [{"platform": "state", "entity_id": "light.stue"}])
        self.assertEqual(
            above,
            [{"platform": "numeric_state", "entity_id": "sensor.temp", "above": 20, "for": {"minutes": 5}}],
        )

    def test_device_trigger_is_true_uses_template_platform(self):
        result = compile_trigger(
            {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "is_true"}, _ctx()
        )
        self.assertEqual(result[0]["platform"], "template")
        rendered = jinja2.Environment().from_string(result[0]["value_template"]).render(
            states=_StubStates(LIGHT_ON).states
        )
        self.assertEqual(rendered.strip(), "True")

    def test_device_trigger_unknown_device_raises(self):
        with self.assertRaises(CompileError):
            compile_trigger(
                {"type": "device", "device_id": "dev_gone", "capability_id": "onoff", "comparator": "is_true"}, _ctx()
            )


class CompileAutomationTests(unittest.TestCase):
    def test_manual_trigger_with_only_action_true(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [{"type": "mode", "mode_id": "mode_home"}],
        }
        config = compile_automation(definition, _ctx(), alias="Test")
        self.assertEqual(config["triggers"], [])
        self.assertEqual(config["conditions"], [])
        self.assertEqual(
            config["actions"],
            [
                {
                    "service": "input_select.select_option",
                    "data": {"entity_id": "input_select.simplify_mode", "option": "mode_home"},
                    "continue_on_error": True,
                }
            ],
        )
        self.assertEqual(config["alias"], "Test")
        self.assertNotIn("labels", config)

    def test_condition_produces_choose_with_both_branches_and_no_default(self):
        definition = {
            "trigger": {"type": "manual"},
            "condition": {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "is_true"},
            "action_true": [{"type": "push_notification", "title": "Hei", "body": "På"}],
            "action_false": [{"type": "push_notification", "title": "Hei", "body": "Av"}],
        }
        config = compile_automation(definition, _ctx(), alias="Test")
        [choose_action] = config["actions"]
        self.assertIn("choose", choose_action)
        self.assertNotIn("default", choose_action)
        self.assertEqual(len(choose_action["choose"]), 2)
        self.assertNotIn("labels", config)

    def test_condition_with_only_action_true_yields_single_choose_branch(self):
        definition = {
            "trigger": {"type": "manual"},
            "condition": {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "comparator": "is_true"},
            "action_true": [{"type": "push_notification", "title": "Hei", "body": "På"}],
        }
        config = compile_automation(definition, _ctx(), alias="Test")
        [choose_action] = config["actions"]
        self.assertEqual(len(choose_action["choose"]), 1)

    def test_delay_step_produces_two_actions(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [
                {"type": "mode", "mode_id": "mode_home", "delay": {"seconds": 5}},
            ],
        }
        config = compile_automation(definition, _ctx(), alias="Test")
        self.assertEqual(config["actions"][0], {"delay": {"seconds": 5}})
        self.assertEqual(config["actions"][1]["service"], "input_select.select_option")

    def test_device_action_compiles_capability_write_with_transition(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [
                {"type": "device", "device_id": "dev_light", "capability_id": "dim", "value": 0.5, "transition": 3},
            ],
        }
        config = compile_automation(definition, _ctx(), alias="Test")
        action = config["actions"][0]
        self.assertEqual(action["service"], "light.turn_on")
        self.assertEqual(action["data"]["entity_id"], "light.stue")
        self.assertEqual(action["data"]["brightness"], 128)
        self.assertEqual(action["data"]["transition"], 3)
        self.assertTrue(action["continue_on_error"])

    def test_automation_action_requires_target_already_compiled(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [{"type": "automation", "automation_id": "aut_other", "op": "start"}],
        }
        with self.assertRaises(CompileError):
            compile_automation(definition, _ctx(), alias="Test")

        ctx_with_target = _ctx(automation_entity_id_by_automation_id={"aut_other": "automation.other"})
        config = compile_automation(definition, ctx_with_target, alias="Test")
        self.assertEqual(
            config["actions"][0],
            {
                "service": "automation.trigger",
                "data": {"entity_id": "automation.other"},
                "continue_on_error": True,
            },
        )

    def test_automation_action_enable_disable_map_to_correct_services(self):
        ctx = _ctx(automation_entity_id_by_automation_id={"aut_other": "automation.other"})
        enable = compile_automation(
            {"trigger": {"type": "manual"}, "action_true": [{"type": "automation", "automation_id": "aut_other", "op": "enable"}]},
            ctx, alias="Test",
        )
        disable = compile_automation(
            {"trigger": {"type": "manual"}, "action_true": [{"type": "automation", "automation_id": "aut_other", "op": "disable"}]},
            ctx, alias="Test",
        )
        self.assertEqual(enable["actions"][0]["service"], "automation.turn_on")
        self.assertEqual(disable["actions"][0]["service"], "automation.turn_off")


if __name__ == "__main__":
    unittest.main()


class LightAndClimateWatchTests(unittest.TestCase):
    """Lysstyrke/fargetemperatur som NÅR/OG, og numeriske triggere på attributter (termostat)."""

    LIGHT = {"entity_id": "light.stue", "state": "on", "attributes": {"brightness": 26, "color_temp_kelvin": 2700, "supported_color_modes": ["color_temp"]}}
    LIGHT_OFF = {"entity_id": "light.stue", "state": "off", "attributes": {"supported_color_modes": ["color_temp"]}}
    CLIMATE = {"entity_id": "climate.bad", "state": "heat", "attributes": {"temperature": 22, "current_temperature": 20.5}}

    def _ctx(self):
        return _ctx(entities_by_device_id={"dev_light": [self.LIGHT], "dev_climate": [self.CLIMATE]})

    def _leaf(self, capability_id, comparator, **values):
        return {"type": "device", "device_id": "dev_light", "capability_id": capability_id, "comparator": comparator, **values}

    def test_dim_condition_uses_zero_to_one_scale(self):
        expr = compile_condition_tree(self._leaf("dim", "below", value=0.15), self._ctx())
        self.assertEqual(render(expr, {"light.stue": self.LIGHT}), "true")  # 26/255 = 0.10
        self.assertEqual(render(expr, {"light.stue": {**self.LIGHT, "attributes": {"brightness": 200}}}), "false")
        # Slukket lys = 0 % lysstyrke.
        self.assertEqual(render(expr, {"light.stue": self.LIGHT_OFF}), "true")

    def test_light_temperature_condition_is_unknown_when_light_is_off(self):
        expr = compile_condition_tree(self._leaf("light_temperature", "below", value=3000), self._ctx())
        self.assertEqual(render(expr, {"light.stue": self.LIGHT}), "true")
        self.assertEqual(render(expr, {"light.stue": self.LIGHT_OFF}), "unknown")

    def test_dim_triggers_read_brightness_attribute(self):
        [changed] = compile_trigger({"type": "device", "device_id": "dev_light", "capability_id": "dim", "comparator": "changed"}, self._ctx())
        self.assertEqual(changed, {"platform": "state", "entity_id": "light.stue", "attribute": "brightness"})
        [above] = compile_trigger(
            {"type": "device", "device_id": "dev_light", "capability_id": "dim", "comparator": "above", "value": 0.5}, self._ctx()
        )
        self.assertEqual(above["platform"], "numeric_state")
        self.assertEqual(above["above"], 0.5)
        self.assertEqual(render(above["value_template"][3:-3], {"light.stue": self.LIGHT}), "0.1")

    def test_light_temperature_trigger_yields_none_when_off(self):
        [below] = compile_trigger(
            {"type": "device", "device_id": "dev_light", "capability_id": "light_temperature", "comparator": "below", "value": 3000},
            self._ctx(),
        )
        self.assertEqual(render(below["value_template"][3:-3], {"light.stue": self.LIGHT_OFF}), "None")
        self.assertEqual(render(below["value_template"][3:-3], {"light.stue": self.LIGHT}), "2700.0")

    def test_thermostat_setpoint_trigger_reads_attribute_not_state(self):
        [above] = compile_trigger(
            {"type": "device", "device_id": "dev_climate", "capability_id": "target_temperature", "comparator": "above", "value": 21},
            self._ctx(),
        )
        self.assertIn("value_template", above)
        self.assertEqual(render(above["value_template"][3:-3], {"climate.bad": self.CLIMATE}), "22.0")

    def test_plain_sensor_trigger_still_uses_state(self):
        [above] = compile_trigger(
            {"type": "device", "device_id": "dev_temp", "capability_id": "measure_temperature", "comparator": "above", "value": 20},
            _ctx(),
        )
        self.assertNotIn("value_template", above)
