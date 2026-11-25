"""M3: Automation Engine. Acceptance: virtual motion turns on a virtual light, offline."""
from __future__ import annotations

import unittest

from hauspilot_controller.domain.automations.models import AutomationRule
from hauspilot_controller.domain.errors import RuleValidationError
from hauspilot_controller.domain.security.models import SecurityMode
from tests.support import OWNER, FullHarness

RULE = {
    "id": "motion-light",
    "name": "Hall light on motion",
    "trigger": {"device_id": "hall_motion", "capability": "motion", "value": "detected"},
    "actions": [{"device_id": "hall_light", "capability": "power", "action": "turn_on"}],
}


class AutomationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await FullHarness(outbox=True, confirm_timeout=0.1).start()  # cloud never answers
        self.addAsyncCleanup(self.h.stop)
        await self.h.sim.ensure_device("hall_motion", "motion_sensor", announce=True)
        await self.h.sim.ensure_device("hall_light", "light", announce=True)
        await self.h.sim.ensure_device("siren", "siren", announce=True)
        await self.h.settle()

    def light(self):
        return self.h.devices.get("hall_light").states["power"].value

    async def run_status(self, rule_id="motion-light"):
        return [r.status for r in reversed(await self.h.automations.runs(rule_id))]

    async def test_M3_motion_turns_on_light_with_the_cloud_disconnected(self):
        await self.h.automations.save_rule(AutomationRule.from_dict(RULE))
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.light(), "on")
        self.assertEqual(await self.run_status(), ["executed"])
        async with self.h.store.read() as tx:  # events are still queued for the cloud
            self.assertGreater((await tx.outbox.counts()).get("pending", 0), 0)

    async def test_trigger_value_none_matches_any_value(self):
        rule = {**RULE, "trigger": {"device_id": "hall_motion", "capability": "motion"}}
        await self.h.automations.save_rule(AutomationRule.from_dict(rule))
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.light(), "on")

    async def test_device_state_condition_blocks_and_is_recorded(self):
        rule = {**RULE, "conditions": [{"type": "device_state", "device_id": "hall_light",
                                        "capability": "power", "equals": "on"}]}
        await self.h.automations.save_rule(AutomationRule.from_dict(rule))
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.light(), "off")
        runs = await self.h.automations.runs("motion-light")
        self.assertEqual(runs[0].status, "skipped")
        self.assertIn("condition not met", runs[0].detail["reason"])

    async def test_security_mode_condition(self):
        rule = {**RULE, "conditions": [{"type": "security_mode", "in": ["disarmed", "home"]}]}
        await self.h.automations.save_rule(AutomationRule.from_dict(rule))
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.light(), "off")  # armed away: the rule stays quiet

    async def test_cooldown_skips_repeated_runs(self):
        await self.h.automations.save_rule(
            AutomationRule.from_dict({**RULE, "cooldown_seconds": 60}))
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(await self.run_status(), ["executed", "skipped"])
        self.h.clock.advance(61)
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(await self.run_status(), ["executed", "skipped", "executed"])

    async def test_failed_action_is_recorded(self):
        await self.h.automations.save_rule(AutomationRule.from_dict(RULE))
        await self.h.sim.act("hall_light", "disconnect")
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        runs = await self.h.automations.runs("motion-light")
        self.assertEqual(runs[0].status, "failed")
        self.assertEqual(runs[0].detail["commands"][0]["code"], "device_unavailable")

    async def test_actions_use_the_normal_command_path(self):
        await self.h.automations.save_rule(AutomationRule.from_dict(RULE))
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        async with self.h.store.read() as tx:
            mine = [c for c in await tx.commands.recent(50) if c.requested_by.startswith("automation:")]
        self.assertEqual([(c.requested_by, c.status.value) for c in mine],
                         [("automation:motion-light", "confirmed")])

    async def test_disabled_rule_does_nothing_and_delete_removes_it(self):
        await self.h.automations.save_rule(AutomationRule.from_dict({**RULE, "enabled": False}))
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.light(), "off")
        self.assertTrue(await self.h.automations.delete_rule("motion-light"))
        self.assertFalse(await self.h.automations.delete_rule("motion-light"))
        self.assertEqual(self.h.automations.rules(), [])

    async def test_rules_are_reloaded_after_a_restart(self):
        await self.h.automations.save_rule(AutomationRule.from_dict(RULE))
        await self.h.stop()
        h2 = await FullHarness(store=self.h.store, clock=self.h.clock).start()
        self.addAsyncCleanup(h2.stop)
        self.assertEqual([r.id for r in h2.automations.rules()], ["motion-light"])
        await h2.sim.act("hall_motion", "trigger")
        await h2.settle()
        self.assertEqual(h2.devices.get("hall_light").states["power"].value, "on")


class RuleValidationTests(unittest.TestCase):
    def test_round_trip(self):
        rule = AutomationRule.from_dict(RULE)
        self.assertEqual(AutomationRule.from_dict(rule.to_dict()), rule)

    def test_invalid_rules_are_rejected(self):
        bad = {
            "bad id": {**RULE, "id": "Not Valid"},
            "no actions": {**RULE, "actions": []},
            "no trigger": {k: v for k, v in RULE.items() if k != "trigger"},
            "unknown condition": {**RULE, "conditions": [{"type": "moon_phase"}]},
            "negative cooldown": {**RULE, "cooldown_seconds": -1},
            "commands its own trigger": {**RULE, "actions": [
                {"device_id": "hall_motion", "capability": "motion", "action": "set"}]},
        }
        for label, data in bad.items():
            with self.subTest(label), self.assertRaises(RuleValidationError):
                AutomationRule.from_dict(data)


if __name__ == "__main__":
    unittest.main()
