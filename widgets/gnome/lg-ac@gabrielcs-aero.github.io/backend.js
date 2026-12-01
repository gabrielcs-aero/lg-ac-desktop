// Talks to the air conditioner through this project's `lg-ac-cli` command.
//
// Changes are applied to `state` immediately and sent one at a time in the background;
// changes made in quick succession go out as one `lg-ac-cli set` command, so the unit beeps
// once. A few seconds after the last command the unit is read back to confirm; reads that
// started before a newer change are dropped so they can't undo it.
//
// Uses only GLib/Gio, so it also runs under plain `gjs` (see tests/test_gnome_backend.js).

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

Gio._promisify(Gio.Subprocess.prototype, 'communicate_utf8_async');

const SAFE_ARG = /^[A-Za-z0-9_.=-]+$/;
const SETTLE_MS = 4000;
const TEMP_DELAY_MS = 700;
const BATCH_MS = 400; // changes within this long of each other become one command

export class AcBackend {
    /**
     * @param {string} commandLine e.g. "/home/me/lg-ac-desktop/.venv/bin/lg-ac-cli"
     * @param {() => void} onChange called whenever state or message changes
     */
    constructor(commandLine, onChange) {
        this.argv = GLib.shell_parse_argv(commandLine)[1];
        this.onChange = onChange;
        this.state = null;
        this.message = 'Loading…';
        this.errorShown = false;
        this.pendingTarget = null;
        this._generation = 0;
        this._pending = 0;
        this._queue = [];
        this._batch = {}; // `lg-ac-cli set` fields waiting to go out together
        this._commandRunning = false;
        this._statusRunning = false;
        this._timers = new Map();
        this._cancellable = new Gio.Cancellable();
        this.live = false; // LG is pushing changes to us (via `lg-ac-cli watch`)
        this._watching = false;
        this._watchProc = null;
    }

    /** Start long-polling for changes pushed by LG; restarts itself after each one. */
    startWatching() {
        this._watching = true;
        this._watch();
    }

    async _watch() {
        if (!this._watching || this._watchProc)
            return;
        let result;
        try {
            this._watchProc = Gio.Subprocess.new([...this.argv, 'watch', '--timeout', '540'],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            const [stdout] = await this._watchProc.communicate_utf8_async(null, this._cancellable);
            result = JSON.parse(stdout);
        } catch {
            result = {ok: false};
        } finally {
            this._watchProc = null;
        }
        if (!this._watching)
            return;
        this.live = result.ok === true;
        if (!result.ok) {
            this._changed();
            this._setTimer('watch-retry', 5 * 60 * 1000, () => this._watch());
            return;
        }
        if (result.changed && this._pending === 0 && this.pendingTarget === null) {
            this.state = result.state;
            if (!this.errorShown)
                this.message = 'Up to date';
        }
        this._changed();
        this._watch();
    }

    destroy() {
        this._watching = false;
        this._watchProc?.force_exit();
        this._cancellable.cancel();
        for (const id of this._timers.values())
            GLib.source_remove(id);
        this._timers.clear();
        this.onChange = null;
    }

    get ready() { return this.state !== null; }
    get isOn() { return this.ready && this.state.power === true; }
    /** Quick cool: full power until the room reaches the target, then hold it (`lg-ac-cli boost`). */
    get quick() { return this.state?.boost ?? {active: false, available: false, target: null, label: 'Quick cool'}; }
    get boosting() { return this.quick.active === true; }
    get quickHeat() { return this.quick.label === 'Quick heat'; }
    // While boosting the unit is set to its coldest setting; show what we're aiming for instead.
    get shownTarget() {
        return this.pendingTarget ?? (this.boosting ? this.quick.target : this.state?.target_temp) ?? null;
    }
    /** The room is already at the target, so there's nothing to boost. */
    get quickAlreadyThere() {
        const current = this.state?.current_temp, target = this.shownTarget;
        if (this.boosting || current === null || current === undefined || target === null)
            return false;
        return this.quickHeat ? current >= target : current <= target;
    }
    get canSetTemp() { return this.isOn && this.state.can_set_temp && this.shownTarget !== null; }
    label(value) { return this.state?.labels?.[value] ?? value; }

    /** Timer kinds with a countdown running, most relevant first. */
    get activeTimers() {
        if (!this.ready)
            return [];
        return ['stop', 'sleep', 'start'].filter(k => this.state[`timer_${k}`] !== null && this.state[`timer_${k}`] !== undefined);
    }

    /** A preset counts as active when nothing but its timer would change. */
    presetActive(preset) {
        // While quick cooling, the unit's settings can match a preset without it being "on".
        return !this.boosting && Object.keys(preset.changes).every(k => k.startsWith('timer_') || k === 'can_set_temp');
    }

    // ---------- commands ----------

    refresh() {
        if (this._statusRunning)
            return;
        this._statusRunning = true;
        const generation = this._generation;
        this._run(['status']).then(result => {
            this._statusRunning = false;
            if (!result.ok) {
                this._showError(result.error);
            } else if (generation === this._generation && this._pending === 0) {
                this.state = result.state;
                if (!this.errorShown)
                    this.message = 'Up to date';
            }
            this._changed();
        });
    }

    setPower(on) {
        this._queueSet({power: on ? 'on' : 'off'}, {power: on});
    }

    setMode(mode) {
        if (!this.ready || mode === this.state.mode)
            return;
        this.pendingTarget = null;
        this._clearTimer('temp');
        this._queueSet({mode}, {mode, can_set_temp: this.state.temp_modes.includes(mode)});
    }

    setFan(speed) {
        if (this.ready && speed !== this.state.fan_speed)
            this._queueSet({fan: speed}, {fan_speed: speed});
    }

    /** command: "swing" | "power-save" | "display"; field: the matching state field. */
    setToggle(command, field, on) {
        if (this.ready && this.state[field] !== on)
            this._queueSet({[command]: on ? 'on' : 'off'}, {[field]: on});
    }

    /** kind: "start" | "stop" | "sleep"; 0 minutes cancels. */
    setTimer(kind, minutes) {
        this._queueSet({[`timer-${kind}`]: String(minutes)}, {[`timer_${kind}`]: minutes || null});
    }

    applyPreset(preset) {
        if (!this.ready || Object.keys(preset.changes).length === 0)
            return;
        this.pendingTarget = null;
        this._clearTimer('temp');
        this._send('preset', ['preset', preset.id], preset.changes);
    }

    /** Auto-on: turn the unit on when the room warms up to `threshold` (`lg-ac-cli auto-on`). */
    setAutoOn(threshold) {
        if (this.ready)
            this._send('auto-on', ['auto-on', String(threshold)], {auto_on: {enabled: true, threshold, armed: true}});
    }

    disableAutoOn() {
        if (this.ready)
            this._send('auto-on', ['auto-on', 'off'], {auto_on: {...this.state.auto_on, enabled: false, armed: false}});
    }

    startBoost() {
        const target = this.shownTarget;
        if (!this.ready || target === null)
            return;
        this.pendingTarget = null;
        this._clearTimer('temp');
        this._send('boost', ['boost', String(target)], {power: true, boost: {...this.quick, active: true, target}});
    }

    stopBoost() {
        if (!this.boosting)
            return;
        const target = this.quick.target;
        this.pendingTarget = null;
        this._clearTimer('temp');
        this._send('boost', ['boost', 'off'], {target_temp: target, boost: {...this.quick, active: false, target: null}});
    }

    nudge(direction) {
        if (!this.canSetTemp)
            return;
        const {temp_step: step, temp_min: min, temp_max: max} = this.state;
        let value = this.shownTarget + direction * step;
        if (min !== null)
            value = Math.max(value, min);
        if (max !== null)
            value = Math.min(value, max);
        this._generation++;
        this.pendingTarget = value;
        this._clearTimer('batch'); // other pending changes go out together with the temperature
        this._setTimer('temp', TEMP_DELAY_MS, () => this._sendTarget());
        this._changed();
    }

    // ---------- internals ----------

    _sendTarget() {
        const value = this.pendingTarget;
        this.pendingTarget = null;
        if (value === null || !this.ready || (!this.boosting && value === this.state.target_temp)) {
            this._flushBatch();
            this._changed();
            return;
        }
        if (this.boosting) { // aim the quick cool somewhere else
            if (value !== this.quick.target)
                this._send('boost', ['boost', String(value)], {boost: {...this.quick, target: value}});
            else
                this._flushBatch();
            this._changed();
            return;
        }
        this._queueSet({temp: String(value)}, {target_temp: value});
        this._flushBatch(); // the −/+ clicks have already settled
    }

    /** Simple changes wait briefly so ones made together become a single command (one beep). */
    _queueSet(fields, changes) {
        this._generation++;
        this.errorShown = false;
        this._clearTimer('settle');
        if (this.state)
            this.state = {...this.state, ...changes};
        if (Object.keys(this._batch).length === 0)
            this._pending++; // the batch counts as one command
        Object.assign(this._batch, fields);
        this.message = 'Sending…';
        this._setTimer('batch', BATCH_MS, () => this._flushBatch());
        this._changed();
    }

    _flushBatch() {
        this._clearTimer('batch');
        if (Object.keys(this._batch).length === 0)
            return;
        const fields = this._batch;
        this._batch = {};
        const waiting = this._queue.find(c => c.kind === 'set');
        if (waiting) { // join the one not yet sent
            Object.assign(waiting.fields, fields);
            this._pending--;
        } else {
            this._queue.push({kind: 'set', fields});
        }
        this._pump();
    }

    /** A command of its own (presets, quick cool). */
    _send(kind, args, changes) {
        this._flushBatch();
        this._generation++;
        this.errorShown = false;
        this._clearTimer('settle');
        if (this.state)
            this.state = {...this.state, ...changes};
        // A newer click of the same kind replaces one that hasn't been sent yet.
        const queued = this._queue.find(c => c.kind === kind);
        if (queued) {
            queued.args = args;
        } else {
            this._queue.push({kind, args});
            this._pending++;
        }
        this.message = 'Sending…';
        this._changed();
        this._pump();
    }

    _pump() {
        if (this._commandRunning || this._queue.length === 0)
            return;
        const next = this._queue.shift();
        const args = next.kind === 'set' ? ['set', ...Object.entries(next.fields).map(([k, v]) => `${k}=${v}`)] : next.args;
        this._commandRunning = true;
        this._run(args).then(result => {
            this._commandRunning = false;
            this._pending--;
            if (!result.ok) {
                this._showError(result.error);
                if (this._pending === 0) {
                    this._generation++;
                    this.refresh(); // restore what the unit really has
                }
            } else if (this._pending === 0) {
                if (!this.errorShown)
                    this.message = 'Sent';
                this._setTimer('settle', SETTLE_MS, () => this.refresh());
            }
            this._changed();
            this._pump();
        });
    }

    async _run(args) {
        if (!args.every(a => SAFE_ARG.test(a)))
            return {ok: false, error: 'Invalid value'};
        try {
            const proc = Gio.Subprocess.new([...this.argv, ...args],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            const [stdout, stderr] = await proc.communicate_utf8_async(null, this._cancellable);
            try {
                return JSON.parse(stdout);
            } catch {
                return {ok: false, error: stderr.trim() || 'lg-ac-cli gave no answer'};
            }
        } catch (e) {
            if (e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                return {ok: false, error: 'Cancelled'};
            return {ok: false, error: `Can't run lg-ac-cli: ${e.message}`};
        }
    }

    _showError(text) {
        this.errorShown = true;
        this.message = text;
    }

    _changed() {
        this.onChange?.();
    }

    _setTimer(name, ms, callback) {
        this._clearTimer(name);
        this._timers.set(name, GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._timers.delete(name);
            callback();
            return GLib.SOURCE_REMOVE;
        }));
    }

    _clearTimer(name) {
        const id = this._timers.get(name);
        if (id) {
            GLib.source_remove(id);
            this._timers.delete(name);
        }
    }
}
