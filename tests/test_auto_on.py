import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from lg_ac import auto_on, cli
from lg_ac.auto_on import AutoOn, Rule, step
from lg_ac.controller import AcController, DeviceInfo
from lg_ac.demo import DemoApi

DEVICE = DeviceInfo("test-device-id", "Air conditioner", "S3NQ09AM31A")


class FakeTime:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


class StepTest(unittest.TestCase):
    def setUp(self):
        async def load():
            return await AcController(DemoApi()).connect(DEVICE)

        self.state = replace(asyncio.run(load()), power=False)
        self.rule = Rule(True, 28)

    def at(self, room, power=False):
        return replace(self.state, current_temp=room, power=power)

    def test_fires_once_when_the_room_warms_up(self):
        armed, fire = step(self.rule, True, self.at(27.5))
        self.assertEqual((armed, fire), (True, False))
        armed, fire = step(self.rule, armed, self.at(28))
        self.assertEqual((armed, fire), (False, True))
        # Turned off by hand while still warm: stays off.
        self.assertEqual(step(self.rule, armed, self.at(29)), (False, False))

    def test_rearms_once_the_room_has_cooled_down(self):
        armed, _ = step(self.rule, False, self.at(27.5))  # within the hysteresis: still disarmed
        self.assertFalse(armed)
        armed, _ = step(self.rule, armed, self.at(26.5))
        self.assertTrue(armed)
        self.assertEqual(step(self.rule, armed, self.at(28.5)), (False, True))

    def test_fires_again_after_the_ac_cooled_the_room_and_was_switched_off(self):
        # Fired at 28°, cooled the room to 22° (re-arms), then switched off: the next warm-up
        # turns it on again. Only disabling the rule keeps it off.
        armed, fire = step(self.rule, True, self.at(28))
        self.assertTrue(fire)
        armed, _ = step(self.rule, armed, self.at(22, power=True))
        self.assertTrue(armed)
        armed, _ = step(self.rule, armed, self.at(25, power=False))
        self.assertEqual(step(self.rule, armed, self.at(28)), (False, True))

    def test_switched_on_by_hand_while_warm_counts_as_taken_care_of(self):
        armed, fire = step(self.rule, True, self.at(29, power=True))
        self.assertEqual((armed, fire), (False, False))
        self.assertEqual(step(self.rule, armed, self.at(29, power=False)), (False, False))

    def test_disabled_or_no_reading_does_nothing(self):
        self.assertEqual(step(Rule(False, 28), True, self.at(30)), (True, False))
        self.assertEqual(step(self.rule, True, self.at(None)), (True, False))


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.time = FakeTime()
        self.api = DemoApi(simulate_room=True, clock=self.time)
        self.controller = AcController(self.api)
        asyncio.run(self.controller.connect(DEVICE))
        self.spawned = []
        self.auto_on = AutoOn(Path(self.dir.name) / "rule.json", Path(self.dir.name) / "runtime.json",
                              spawn=lambda run_id: self.spawned.append(run_id) or 4242)

    def run_until(self, run_id, stop_when, max_ticks=200):
        """Run the background process until `stop_when()` is true."""
        ticks = 0

        async def sleep(seconds):
            nonlocal ticks
            await self.time.sleep(seconds)
            ticks += 1
            if stop_when() or ticks >= max_ticks:
                self.auto_on.disable()

        return asyncio.run(auto_on.run(self.controller, self.auto_on, run_id, sleep=sleep))

    def test_turns_the_unit_on_when_the_room_warms_up(self):
        async def turn_off():
            await self.controller.set_power(False)

        asyncio.run(turn_off())  # room 26°, warming toward 30°
        self.auto_on.enable(28)
        run_id = self.spawned[-1]
        self.run_until(run_id, lambda: self.api.status["operation"]["airConOperationMode"] == "POWER_ON")
        room = next(e for e in self.api.status["temperatureInUnits"] if e["unit"] == "C")["currentTemperature"]
        self.assertEqual(self.api.status["operation"]["airConOperationMode"], "POWER_ON")
        self.assertGreaterEqual(room, 28)
        self.assertEqual(self.api.commands[-1], {"operation": {"airConOperationMode": "POWER_ON"}})

    def test_a_replaced_process_steps_aside(self):
        self.auto_on.enable(28)
        first = self.spawned[-1]
        self.auto_on.enable(29)  # e.g. two status reads both restarting it
        self.assertEqual(asyncio.run(auto_on.run(self.controller, self.auto_on, first, sleep=self.time.sleep)), "replaced")

    def test_a_dead_process_is_restarted_and_stays_armed_as_it_was(self):
        self.auto_on.enable(28)
        self.auto_on.set_armed(self.spawned[-1], False)
        self.auto_on.ensure_running()  # PID 4242 isn't our process
        self.assertEqual(len(self.spawned), 2)
        self.assertEqual(self.auto_on.describe(), {"enabled": True, "threshold": 28, "armed": False})

    def test_disable_keeps_the_threshold(self):
        self.auto_on.enable(27.5)
        self.auto_on.disable()
        self.assertEqual(self.auto_on.describe(), {"enabled": False, "threshold": 27.5, "armed": False})
        self.assertIsNone(self.auto_on.runtime())


class CliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": f"{self.dir.name}/cache", "XDG_CONFIG_HOME": f"{self.dir.name}/config"})
        env.start()
        self.addCleanup(env.stop)
        spawn = mock.patch.object(auto_on, "spawn_runner", return_value=0)
        self.spawn = spawn.start()
        self.addCleanup(spawn.stop)

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--demo", *argv])
        return code, json.loads(out.getvalue())

    def test_enable_and_disable(self):
        self.assertEqual(self.cli("status")[1]["state"]["auto_on"], {"enabled": False, "threshold": 28, "armed": False})
        self.assertEqual(self.cli("auto-on", "27.5"), (0, {"ok": True}))
        self.assertEqual(self.cli("status")[1]["state"]["auto_on"], {"enabled": True, "threshold": 27.5, "armed": True})
        self.assertTrue(self.spawn.called)
        self.assertEqual(self.cli("auto-on", "off"), (0, {"ok": True}))
        self.assertFalse(self.cli("status")[1]["state"]["auto_on"]["enabled"])

    def test_bad_values(self):
        code, out = self.cli("auto-on", "hot")
        self.assertEqual(code, 1)
        self.assertIn("auto-on 28", out["error"])
        code, out = self.cli("auto-on", "90")
        self.assertIn("Pick a room temperature", out["error"])


if __name__ == "__main__":
    unittest.main()
