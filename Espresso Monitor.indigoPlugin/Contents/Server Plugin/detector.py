"""Espresso machine activity detector.

Pure Python, no Indigo import, so recorded power data can be replayed in tests.
Feed ``reading()`` whenever the power plug reports and call ``tick()`` about
every 10 s: the plug only reports when the value changes, so silence (eco mode,
an empty tank) is visible only to the clock.
"""
import datetime as dt
import statistics

# Timing constants (seconds), measured on a Lelit Bianca V3 in 2026-09.
PUMP_GAP_S = 10            # pump readings closer than this are one run
SAMPLE_S = 3               # the plug's reporting interval, added to run lengths
MIN_RUN_READINGS = 3       # a shot has at least this many pump readings...
MIN_RUN_S = 12             # ...and lasts at least this long...
MIN_PUMP_ONLY_READINGS = 6 # ...and includes a pump + heater reading, or this many pump readings
                           # (heater bursts sampled mid-switch give stray pump-band readings)
STARTUP_FILL_S = 90        # pump runs this soon after switch-on fill the steam boiler
STEAM_WINDOW_S = 180       # steaming counts if it happens within this after a shot
STEAM_MIN_S = 20
BACKFLUSH_END_S = 120      # a backflush session ends this long after its last pump run...
BACKFLUSH_CANCEL_S = 600   # ...or is dropped this long after "Start backflush" if nothing pumped
BURST_MAX_S = 15           # heater runs up to this long are keep-warm bursts
READY_SETTLE_S = 90        # this long with only keep-warm bursts => ready
HOLD_CAP_S = 5             # sample-and-hold cap per reading
OFF_SILENCE_S = 45 * 60    # without plug state: idle this long => off
ECO_MARGIN_S = 3 * 60      # eco silence may start this long before the timeout
ECO_SILENCE_S = 3 * 60
MIN_TANKFUL_S = 60         # a learned tankful must be at least this many pump-seconds...
MIN_TANKFUL_SHARE = 0.5    # ...and at least this share of the median so far (else: false empty)
WATER_COUNT_VERSION = 2    # bump when the water-counting rule changes; invalidates saved tankHistory

IDLE, PUMP, PUMPHEAT, STEAM, BREW, OTHER = "idle", "pump", "pumpHeat", "steam", "brew", "other"

STATUS_TEXT = {
    "off": "Off",
    "heating": "Heating",
    "ready": "Ready",
    "brewing": "Brewing",
    "steaming": "Steaming",
    "backflushing": "Backflushing",
    "eco": "Eco (asleep)",
    "tankEmpty": "Tank empty",
    "noDraw": "No draw - tank empty or machine switched off",
}

_TRANSIENT = ("brewing", "steaming", "backflushing")


class Detector:
    def __init__(self, thresholds, saved=None, tz=None):
        self.th = {k: float(v) for k, v in thresholds.items()}
        self.tz = tz
        s = saved or {}
        status = s.get("status", "off")
        self.status = "ready" if status in _TRANSIENT else status
        self.plug_on = s.get("plugOn")
        self.heat_start = s.get("heatStart")
        self.last_user_activity = s.get("lastUserActivity")
        self.day = s.get("day")
        self.shots_today = int(s.get("shotsToday", 0))
        self.shots_total = int(s.get("shotsTotal", 0))
        self.steams_today = int(s.get("steamsToday", 0))
        self.last_shot_seconds = s.get("lastShotSeconds")
        self.last_shot_time = s.get("lastShotTime")
        self.last_heat_up_seconds = s.get("lastHeatUpSeconds")
        self.ready_since = s.get("readySince")
        self.last_backflush = s.get("lastBackflush")
        self.pump_seconds = float(s.get("pumpSeconds", 0.0))
        self.shots_since_refill = int(s.get("shotsSinceRefill", 0))
        self.tank_history = [float(x) for x in s.get("tankHistory", [])]
        self.tank_low_fired = bool(s.get("tankLowFired", False))
        self.skip_next_learn = bool(s.get("skipNextLearn", False))
        if saved is not None and int(s.get("waterCount", 0)) < WATER_COUNT_VERSION:
            # tankHistory was learned under the old per-episode water-counting rule
            # (counted isolated keep-warm blips as water); discard and relearn.
            self.tank_history = []
            self.tank_low_fired = False
            # pump_seconds was counted under the old (blip-inflated) rule too; if the
            # tank was already part-used, don't let the next run-dry learn that number.
            self.skip_next_learn = self.pump_seconds > 0
        # Transient state, rebuilt from readings.
        self.suspended = saved is not None      # no silence rules until the first reading
        self.last_t = None
        self.last_watts = 0.0
        self.last_active_t = None
        self.any_draw = False
        self.run_start = None                   # current heater run (>= heaterMinW)
        self.ready_candidate = self.heat_start if self.status == "heating" else None
        self.ep = None                          # current pump episode {start, last, n}
        self.water = None                       # current water segment {start, last, n} - not persisted;
                                                 # a restart mid-run drops that run's water, as the old episode did.
        # The backflush session and the steam window are saved too: a device restart
        # (saving its settings does one) must not lose a backflush or a steam.
        self.backflush = dict(s["backflush"]) if s.get("backflush") else None   # {start, lastRun, runs}
        self.steam_window_end = s.get("steamWindowEnd")
        self.steam_acc = float(s.get("steamAcc", 0.0))
        self.steam_confirmed = bool(s.get("steamConfirmed", False))
        self.steam_last = s.get("steamLast")
        self.fill_exempt_until = None           # pump runs before this are boiler fill, not shots

    # ---- public -----------------------------------------------------------
    def classify(self, watts):
        th = self.th
        if watts <= th["idleMaxW"]:
            return IDLE
        if th["pumpMinW"] <= watts <= th["pumpMaxW"]:
            return PUMP
        if watts >= th["pumpHeaterMinW"]:
            return PUMPHEAT
        if th["steamMinW"] <= watts < th["steamMaxW"]:
            return STEAM
        if th["brewMinW"] <= watts < th["brewMaxW"]:
            return BREW
        return OTHER

    def reading(self, t, watts, plug_on=None):
        events = self._advance(t)
        if plug_on is not None and plug_on != self.plug_on:
            events += self._plug_changed(t, plug_on)
        if self.last_t is not None:
            self._hold(self.last_watts, self.last_t, t)
        if self.suspended and self.status == "heating":
            # restored mid heat-up: restart the heat-up clock rather than trust the gap
            self.heat_start = self.ready_candidate = t
        self.suspended = False
        if self.last_watts > self.th["idleMaxW"] >= watts:
            self.last_active_t = t              # the draw lasted until this report
        if watts > self.th["idleMaxW"]:
            events += self._on_draw(t, watts)
        self._track_heater(t, watts)
        cls = self.classify(watts)
        if cls == IDLE and self.water is not None:
            events += self._close_water_segment()
        if cls in (PUMP, PUMPHEAT) and self.status != "off":
            if not (self.ep and t - self.ep["last"] <= PUMP_GAP_S):
                self.ep = {"start": t, "last": t, "n": 0, "heat": 0}
            self.ep["last"] = t
            self.ep["n"] += 1
            if cls == PUMPHEAT:
                self.ep["heat"] += 1
            if not (self.water and t - self.water["last"] <= PUMP_GAP_S):
                self.water = {"start": t, "last": t, "n": 0}
            self.water["last"] = t
            self.water["n"] += 1
        self.last_t, self.last_watts = t, watts
        return events

    def tick(self, t):
        return self._advance(t)

    def mark_refilled(self, t):
        self.pump_seconds = 0.0
        self.tank_low_fired = False
        self.shots_since_refill = 0
        self.skip_next_learn = False
        if self.status in ("tankEmpty", "noDraw"):
            self._start_heating(t, user=True)
        return [{"type": "tankRefilled", "t": t, "manual": True}]

    def mark_refilled_after_empty(self, t):
        """The user says the tank ran empty and they refilled it (the plugin never saw the
        run-dry, e.g. keep-warm power masked it): learn this tankful, then refill as usual."""
        shots, pump_seconds = self.shots_since_refill, round(self.pump_seconds)
        learned = self._learn_tankful()
        event = self.mark_refilled(t)[0]
        event.update(shots=shots, pumpSeconds=pump_seconds, learned=learned)
        return [event]

    def _learn_tankful(self):
        """Record pump_seconds as a tankful if trustworthy. Returns whether it was recorded."""
        floor = max(MIN_TANKFUL_S, MIN_TANKFUL_SHARE * statistics.median(self.tank_history)) \
            if self.tank_history else MIN_TANKFUL_S
        if self.skip_next_learn:
            # pump_seconds carries a count from before this run-dry that we can't
            # trust (e.g. blip-inflated at a migration); don't learn from it.
            self.skip_next_learn = False
            return False
        if self.pump_seconds >= floor:
            self.tank_history = (self.tank_history + [self.pump_seconds])[-3:]
            return True
        return False

    def start_backflush(self, t):
        """The user says they are about to backflush: every pump run until the session
        ends counts as backflush, not shots. Power alone can't tell the two apart."""
        self.backflush = {"start": t, "lastRun": None, "runs": 0}
        return []

    def reset_counters(self):
        self.shots_today = self.shots_total = self.steams_today = 0

    def tank_percent_used(self):
        if not self.tank_history:
            return None
        return round(100 * self.pump_seconds / statistics.median(self.tank_history))

    def tank_learned_seconds(self):
        return round(statistics.median(self.tank_history)) if self.tank_history else None

    def current_status(self, t):
        if self.status in ("ready", "heating", "eco"):
            if self.ep and self.ep["n"] >= 2 and t - self.ep["last"] <= PUMP_GAP_S:
                return "brewing"
            if self.backflush:
                return "backflushing"
            if self.steam_window_end and t <= self.steam_window_end and self.classify(self.last_watts) == STEAM:
                return "steaming"
        return self.status

    def snapshot(self):
        return {
            "status": self.status, "plugOn": self.plug_on, "heatStart": self.heat_start,
            "lastUserActivity": self.last_user_activity, "day": self.day,
            "shotsToday": self.shots_today, "shotsTotal": self.shots_total, "steamsToday": self.steams_today,
            "lastShotSeconds": self.last_shot_seconds, "lastShotTime": self.last_shot_time,
            "lastHeatUpSeconds": self.last_heat_up_seconds, "readySince": self.ready_since,
            "lastBackflush": self.last_backflush, "pumpSeconds": self.pump_seconds,
            "shotsSinceRefill": self.shots_since_refill, "waterCount": WATER_COUNT_VERSION,
            "tankHistory": self.tank_history, "tankLowFired": self.tank_low_fired,
            "skipNextLearn": self.skip_next_learn,
            "backflush": self.backflush, "steamWindowEnd": self.steam_window_end, "steamAcc": self.steam_acc,
            "steamConfirmed": self.steam_confirmed, "steamLast": self.steam_last,
        }

    # ---- internals --------------------------------------------------------
    def _local_date(self, t):
        return dt.datetime.fromtimestamp(t, self.tz).date().isoformat()

    def _start_heating(self, t, user):
        self.status = "heating"
        self.heat_start = t
        self.ready_candidate = t
        self.any_draw = False
        self.last_active_t = None
        if user:
            self.last_user_activity = t

    def _plug_changed(self, t, on):
        events = []
        self.plug_on = on
        if on:
            self._start_heating(t, user=True)
            self.fill_exempt_until = t + STARTUP_FILL_S
        else:
            events += self._finish_backflush()
            if self.water is not None:
                events += self._close_water_segment()
            self.status = "off"
            self.ep = None
            self.run_start = None
            self.steam_window_end = None
        return events

    def _hold(self, watts, t0, t1):
        if self.steam_window_end and t0 <= self.steam_window_end and self.classify(watts) == STEAM:
            self.steam_acc += min(t1 - t0, HOLD_CAP_S)
            self.steam_last = t1

    def _on_draw(self, t, watts):
        events = []
        self.last_active_t = t
        if self.status == "off" and self.plug_on is None:
            self._start_heating(t, user=True)
            self.fill_exempt_until = t + STARTUP_FILL_S
            self.last_active_t = t
        if self.status in ("tankEmpty", "noDraw") and watts >= self.th["pumpMinW"]:
            event = {"type": "tankRefilled", "t": t, "manual": False}
            if self.status == "noDraw":
                # power returning proves the tank was empty, not the machine switched off
                event.update(shots=self.shots_since_refill, pumpSeconds=round(self.pump_seconds),
                             learned=self._learn_tankful())
            events.append(event)
            self.pump_seconds = 0.0
            self.tank_low_fired = False
            self.shots_since_refill = 0
            self.skip_next_learn = False
            self._start_heating(t, user=True)
            self.last_active_t = t
        if self.status == "heating":
            self.any_draw = True
        return events

    def _track_heater(self, t, watts):
        if watts >= self.th["heaterMinW"]:
            if self.run_start is None:
                self.run_start = t
            if t - self.run_start > BURST_MAX_S:
                if self.status == "eco":
                    self._start_heating(self.run_start, user=True)
                    self.any_draw = True
                    self.last_active_t = t
                if self.status == "heating":
                    self.ready_candidate = None
        elif self.run_start is not None:
            if t - self.run_start > BURST_MAX_S and self.status == "heating":
                self.ready_candidate = t
            self.run_start = None

    def _advance(self, t):
        events = []
        day = self._local_date(t)
        if self.day != day:
            if self.day is not None:
                self.shots_today = 0
                self.steams_today = 0
            self.day = day
        if self.ep and t - self.ep["last"] > PUMP_GAP_S:
            events += self._close_episode()
        if self.water and t - self.water["last"] > PUMP_GAP_S:
            events += self._close_water_segment()
        events += self._advance_steam(t)
        bf = self.backflush
        if bf and self.ep is None:
            if bf["runs"] and t - bf["lastRun"] >= BACKFLUSH_END_S:
                events += self._finish_backflush()
            elif not bf["runs"] and t - bf["start"] >= BACKFLUSH_CANCEL_S:
                self.backflush = None
        events += self._advance_status(t)
        return events

    def _advance_steam(self, t):
        events = []
        if self.steam_window_end is None:
            return events
        if not self.steam_confirmed and self.steam_acc >= STEAM_MIN_S:
            self.steam_confirmed = True
        if t > self.steam_window_end:
            if self.steam_confirmed:
                self.steams_today += 1
                self.last_user_activity = self.steam_last
                events.append({"type": "steamFinished", "t": t})
            self.steam_window_end = None
            self.steam_acc = 0.0
            self.steam_confirmed = False
        return events

    def _close_episode(self):
        ep, self.ep = self.ep, None
        events = []
        seconds = ep["last"] - ep["start"] + SAMPLE_S
        if ep["n"] >= 2:
            if self.backflush:
                self.backflush["runs"] += 1
                self.backflush["lastRun"] = ep["last"] + SAMPLE_S
                return events
        if ep["n"] < MIN_RUN_READINGS or seconds < MIN_RUN_S:
            return events
        if ep["heat"] == 0 and ep["n"] < MIN_PUMP_ONLY_READINGS:
            return events
        if self.fill_exempt_until is not None and ep["start"] < self.fill_exempt_until:
            return events
        end = ep["last"] + SAMPLE_S
        events += self._record_shot(ep["start"], end, seconds)
        self.last_user_activity = end
        self.steam_window_end = end + STEAM_WINDOW_S
        self.steam_acc = 0.0
        self.steam_confirmed = False
        self.steam_last = None
        return events

    def _close_water_segment(self):
        """Close the contiguous pump-reading segment used for the water (tank) count.

        Unlike a pump episode, a segment is broken by any idle reading, so isolated
        pump-band blips between keep-warm heater bursts (n == 1) credit nothing."""
        seg, self.water = self.water, None
        if seg["n"] < 2:
            return []
        self.pump_seconds += seg["last"] - seg["start"] + SAMPLE_S
        return self._check_tank_low(seg["last"])

    def _record_shot(self, start, end, seconds):
        self.shots_today += 1
        self.shots_total += 1
        self.shots_since_refill += 1
        self.last_shot_seconds = round(seconds)
        self.last_shot_time = start
        return [{"type": "shotFinished", "t": end, "start": start, "seconds": round(seconds)}]

    def _finish_backflush(self):
        bf, self.backflush = self.backflush, None
        if not bf or not bf["runs"]:
            return []
        self.last_backflush = bf["lastRun"]
        self.last_user_activity = bf["lastRun"]
        return [{"type": "backflushFinished", "t": bf["lastRun"], "runs": bf["runs"]}]

    def _check_tank_low(self, t):
        if not self.tank_history or self.tank_low_fired:
            return []
        if self.pump_seconds >= self.th["tankLowPct"] / 100 * statistics.median(self.tank_history):
            self.tank_low_fired = True
            return [{"type": "tankLow", "t": t, "percent": self.tank_percent_used()}]
        return []

    def _tank_empty(self, t, reason):
        self.status = "noDraw" if reason == "noDraw" else "tankEmpty"
        if reason != "noDraw":
            self._learn_tankful()
            shots, pump_seconds = self.shots_since_refill, round(self.pump_seconds)
            self.pump_seconds = 0.0
            self.tank_low_fired = False
            self.shots_since_refill = 0
            return [{"type": "tankEmpty", "t": t, "reason": reason, "shots": shots, "pumpSeconds": pump_seconds}]
        return [{"type": "tankEmpty", "t": t, "reason": reason}]

    def _advance_status(self, t):
        if self.suspended or self.status == "off":
            return []
        events = []
        th = self.th
        heater_long = self.run_start is not None and t - self.run_start > BURST_MAX_S
        if self.status == "heating" and self.ready_candidate is not None and self.any_draw \
                and not heater_long and t - self.ready_candidate >= READY_SETTLE_S:
            self.status = "ready"
            self.ready_since = t
            self.last_heat_up_seconds = round(self.ready_candidate - self.heat_start)
            events.append({"type": "machineReady", "t": t, "heatUpSeconds": self.last_heat_up_seconds})
        silent = self.last_watts <= th["idleMaxW"]
        if self.status == "heating":
            if not self.any_draw and self.heat_start is not None and t - self.heat_start >= th["noDrawMin"] * 60:
                events += self._tank_empty(t, "noDraw")
            elif self.any_draw and silent and self.last_active_t is not None \
                    and t - self.last_active_t >= th["heatSilenceMin"] * 60:
                events += self._tank_empty(t, "silence")
        elif self.status == "ready" and silent and self.last_active_t is not None:
            silence = t - self.last_active_t
            since_user = self.last_active_t - (self.last_user_activity or self.last_active_t)
            if since_user >= th["ecoTimeoutMin"] * 60 - ECO_MARGIN_S and silence >= ECO_SILENCE_S:
                self.status = "eco"
                events.append({"type": "ecoEntered", "t": t})
            elif silence >= th["idleSilenceMin"] * 60:
                events += self._tank_empty(t, "silence")
        if self.plug_on is None and self.status in ("ready", "eco", "tankEmpty", "noDraw") \
                and self.last_active_t is not None and silent and t - self.last_active_t >= OFF_SILENCE_S:
            self.status = "off"
        return events
