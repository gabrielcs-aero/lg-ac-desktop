"""Auto-on: turn the unit on when the room warms up to a set temperature.

It fires on the way up only, every time the room warms up to the threshold while the unit is
off. After firing (or seeing the unit on while the room is warm) it waits until the room has
cooled below the threshold minus HYSTERESIS before it can fire again, so switching the unit off
while the room is still warm doesn't switch it straight back on. Once the room has cooled,
the next warm-up fires again; disabling the rule is the way to keep the unit off for good.
It turns the unit on with whatever settings it had.

The rule (on/off, threshold) is kept next to the config; a small background process
(`lg-ac-cli auto-on-run`) polls the room. Like quick cool's, that process is restarted by the
next status read if it died (e.g. after a reboot), so the rule only works while this PC is on
and the app or a panel widget is running.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from .config import cache_dir, config_dir
from .controller import AcController, AcState

_LOGGER = logging.getLogger(__name__)

POLL_S = 120  # how often the background process reads the room temperature
MAX_BACKOFF_S = 15 * 60  # longest wait between tries while LG can't be reached
HYSTERESIS = 1.0  # how far below the threshold the room must cool before it can fire again
DEFAULT_THRESHOLD = 28


@dataclass
class Rule:
    enabled: bool = False
    threshold: float = DEFAULT_THRESHOLD


@dataclass
class Runtime:
    run_id: str = ""
    pid: int = 0
    armed: bool = True  # may fire the next time the room reaches the threshold


def step(rule: Rule, armed: bool, state: AcState) -> tuple[bool, bool]:
    """(armed, fire) after seeing `state`. Pure, so the rules are easy to test."""
    room = state.current_temp
    if not rule.enabled or room is None or state.power is None:
        return armed, False
    if room < rule.threshold - HYSTERESIS:
        armed = True
    if room >= rule.threshold:
        if armed and not state.power:
            return False, True
        armed = False  # already on while warm: someone's in charge, don't undo their "off" later
    return armed, False


def check_threshold(state: AcState | None, threshold: float) -> None:
    lo = state.temp_min - 5 if state and state.temp_min is not None else 10
    hi = state.temp_max + 10 if state and state.temp_max is not None else 45
    if not lo <= threshold <= hi:
        raise ValueError(f"Pick a room temperature between {lo:g}° and {hi:g}°.")


class AutoOn:
    """The rule, its background process, and what the UI shows about them."""

    def __init__(self, rule_path: Path, runtime_path: Path, spawn: Callable[[str], int]):
        self.rule_path = rule_path
        self.runtime_path = runtime_path
        self.spawn = spawn

    # ---------- storage ----------

    def rule(self) -> Rule:
        data = _read(self.rule_path)
        try:
            return Rule(**data) if isinstance(data, dict) else Rule()
        except TypeError:
            return Rule()

    def runtime(self) -> Runtime | None:
        data = _read(self.runtime_path)
        try:
            return Runtime(**data) if isinstance(data, dict) else None
        except TypeError:
            return None

    def _write_runtime(self, runtime: Runtime) -> None:
        _write(self.runtime_path, asdict(runtime))

    def set_armed(self, run_id: str, armed: bool) -> bool:
        """Save `armed` for the process `run_id`; False if that process has been replaced."""
        runtime = self.runtime()
        if runtime is None or runtime.run_id != run_id:
            return False
        if runtime.armed != armed:
            runtime.armed = armed
            self._write_runtime(runtime)
        return True

    # ---------- control ----------

    def enable(self, threshold: float) -> None:
        _write(self.rule_path, asdict(Rule(True, threshold)))
        # A new or changed rule starts armed: if the room is already that warm, it turns on now.
        self._restart(armed=True)

    def disable(self) -> None:
        _write(self.rule_path, asdict(Rule(False, self.rule().threshold)))
        self._stop_runner()
        self.runtime_path.unlink(missing_ok=True)

    def ensure_running(self) -> None:
        """Start the background process if the rule is on and it isn't running."""
        runtime = self.runtime()
        if self.rule().enabled and not (runtime and _alive(runtime)):
            self._restart(armed=runtime.armed if runtime else True)

    def _restart(self, armed: bool) -> None:
        self._stop_runner()
        # Each process gets its own ID and exits once it isn't the one on file, so two status
        # reads racing to restart it can't leave two processes turning the unit on.
        runtime = Runtime(run_id=uuid.uuid4().hex, armed=armed)
        self._write_runtime(runtime)
        runtime.pid = self.spawn(runtime.run_id)
        current = self.runtime()
        if current is not None and current.run_id == runtime.run_id:
            current.pid = runtime.pid
            self._write_runtime(current)

    def _stop_runner(self) -> None:
        runtime = self.runtime()
        if runtime and _alive(runtime):
            os.kill(runtime.pid, signal.SIGTERM)

    def describe(self) -> dict:
        rule = self.rule()
        runtime = self.runtime()
        return {
            "enabled": rule.enabled,
            "threshold": rule.threshold,
            "armed": rule.enabled and (runtime.armed if runtime else True),
        }


async def run(
    controller: AcController,
    auto_on: AutoOn,
    run_id: str,
    poll: float = POLL_S,
    sleep=asyncio.sleep,
) -> str:
    """The background process. Returns why it stopped: "disabled" or "replaced"."""
    backoff = poll
    while True:
        rule = auto_on.rule()
        runtime = auto_on.runtime()
        if not rule.enabled:
            return "disabled"
        if runtime is None or runtime.run_id != run_id:
            return "replaced"
        try:
            state = await controller.refresh()
            armed, fire = step(rule, runtime.armed, state)
            if fire:
                _LOGGER.info("Room at %s°, turning the unit on", state.current_temp)
                await controller.set_power(True)
            if not auto_on.set_armed(run_id, armed):
                return "replaced"
            backoff = poll
        except Exception as error:  # LG unreachable or refused: try again later, still armed
            _LOGGER.warning("Auto-on couldn't reach the unit: %s", error)
            backoff = min(backoff * 2, MAX_BACKOFF_S)
            await sleep(backoff)
            continue
        await sleep(poll)


def open_rule(demo: bool) -> AutoOn:
    """The rule lives with the config, so clearing the cache doesn't drop it."""
    prefix = "demo-" if demo else ""
    return AutoOn(config_dir() / f"{prefix}auto-on.json", cache_dir() / f"{prefix}auto-on-runner.json",
                  spawn=lambda run_id: spawn_runner(run_id, demo=demo))


def spawn_runner(run_id: str, demo: bool = False) -> int:
    """Start `lg-ac-cli auto-on-run` in the background, detached from this process."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    process = subprocess.Popen(
        [sys.executable, "-m", "lg_ac.cli", *(["--demo"] if demo else []), "auto-on-run", run_id],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, env=env,
    )
    return process.pid


def _alive(runtime: Runtime) -> bool:
    # Match the run ID too: after a restart the PID may belong to something else.
    try:
        return runtime.run_id.encode() in Path(f"/proc/{runtime.pid}/cmdline").read_bytes()
    except OSError:
        return False


def _read(path: Path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)
