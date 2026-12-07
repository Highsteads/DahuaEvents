#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    plugin.py
# Description: DahuaEvents — turns the Dahua cameras' own onboard smart-motion
#              detection into native Indigo devices, so person and vehicle
#              detections can drive triggers, notifications and dashboards without
#              Frigate, Scrypted NVR, a subscription, or any AI on the server.
#
#              STAGE 3 of 4 (see SPEC.md): live. A worker thread per camera holds
#              the long-poll and pushes events onto a queue; the plugin's main
#              thread drains it and is the ONLY thing that writes a device state.
#              That is what makes this lock-free — the queue is the sole shared
#              object and it is already thread-safe.
#
#              1.17 adds a Doorbell button class (CallNoAnswered) for Dahua and
#              Amcrest video doorbells.
#              1.18 fixes a camera's second device never switching on: a running
#              stream is replaced when it does not ask for every device's code.
#              1.19 applies a new hold, username or password from Configure, and a
#              device's own hold override, on Save, and ships
#              IndigoSecrets_example.py.
# Author:      CliveS & Claude Opus 5.5
# Date:        27-09-2026 BST
#              1.19.1 stops a replaced stream's 'stopped' status reaching
#              streamState, which is not one of its values.
#              1.20 keeps a device's error state through routine state writes
#              (clearErrorState=False), so the midnight counter reset or a
#              stream status no longer wipes "no rule drawn on the camera",
#              and a blocked device returns to its own verdict when the stream
#              comes back, rather than staying on "reconnecting".
#              1.21 (05-10-2026) stops a device staying on when its Stop is lost:
#              a dropped or replaced stream gives every device of that camera
#              that is on the normal hold, and a new "Longest detection" setting
#              (10 minutes, 0 = off) clears one that hears no Stop. A second
#              device for the same camera and detection is refused, and stopping
#              one no longer removes another device's route.
#              1.22 (01-11-2026) stops a wrong password locking the camera
#              account: each login sends the password once instead of six
#              times, a refused login shows "Camera refused the login" on the
#              camera's devices instead of "Reconnecting", and the stream waits
#              30 minutes before trying again instead of one minute. The
#              capability checks share that refusal, so a start with a wrong
#              password costs the camera one failed login, not one per device.
#              1.23 (01-11-2026) adds a Channel setting for an NVR, whose
#              channels all share one event stream. A device with a channel
#              hears only that channel, and its checks read that channel's
#              settings. A device with none hears every channel, as before, but
#              now stays on until every channel that started has stopped.
#              1.24 (01-11-2026) handles action=Pulse, an event reported as a
#              single moment: on, the usual hold, then off. Anything other
#              than Start, Stop or Pulse is ignored with one warning per kind,
#              instead of being treated as a Stop.
#              1.25 (01-11-2026) passes on events as soon as they arrive. Some
#              could wait in Python's own read-ahead buffer, unseen, until the
#              camera next sent anything (up to 5 seconds), see dahua_worker 1.3.
#              1.26 (01-12-2026) asks Indigo for each device's state list
#              again when the device starts, before any state write. Indigo
#              keeps a device's own copy and never re-reads Devices.xml, so
#              devices made before 1.22 refused "loginRefused" (and some
#              before 1.20 refused "noRule") as an invalid enumeration value.
#              1.26.1 (07-12-2026) fixes batch DH1 of the 07-Dec deep review:
#              a camera worker that dies is replaced; the reconnect wait starts
#              again after a healthy stream and is spread a little; a stopped
#              worker can no longer paint devices connected or undo a refusal;
#              a 401 that sent no password is not a refused login; no login is
#              sent while the username or password is blank; a doorbell whose
#              type could not be read is "could not tell"; a "could not tell"
#              verdict is checked again when the stream connects; a lost
#              stream is one warning, then an hourly reminder, then one line
#              when it is back; Send Status Request leaves a device that never
#              started alone; one failed write costs one item; an old check
#              cannot overwrite a newer one; and a device stopped mid-detection
#              is switched off.
#              1.26.2 (07-12-2026) fixes batch DH2 of the same review, and
#              carries 1.26.1, which was held back and never released: a
#              "could not tell" device is checked again once per camera
#              connection, not every five minutes; a camera that connects and
#              sends nothing, or keeps dropping, backs off and stays one outage;
#              a replaced stream is not waited for; Test Connection and Probe a
#              Camera ask each device's own question, in the background, and
#              refuse to run with no username or password; the camera dialog
#              ticks the detections a camera already has and passes a changed
#              address, channel or hold to its devices; a bad hold override is
#              refused; and yesterday's count is cleared at start.
#              1.26.3 (07-12-2026) fixes batch DH3: the camera dialog passes a
#              changed address or channel to the camera's devices only when it
#              was changed in the dialog, so saving it unchanged no longer
#              moves devices that had drifted apart; and a "could not tell"
#              device is asked again once per connection, truly: a drop lets the
#              next connect ask once more.
# Version:     1.26.3
try:
    import indigo
except ImportError:
    pass

import os as _os
import queue
import sys as _sys
import threading
import time
from datetime import datetime

_sys.path.insert(0, _os.getcwd())   # bundled alongside this file in Server Plugin/
try:
    from plugin_utils import as_bool, install_timestamp_filter, log_startup_banner
except ImportError:
    log_startup_banner = None
    install_timestamp_filter = None
    as_bool = None

import dahua_probe
from dahua_stream import HoldTimer, drain
from dahua_worker import CameraWorker
from dahua_worker import LOGIN_REFUSED as WORKER_LOGIN_REFUSED
from dahua_worker import RECONNECTING as WORKER_RECONNECTING
from dahua_worker import STOPPED as WORKER_STOPPED
from dahua_worker import UNSUPPORTED as WORKER_UNSUPPORTED

# Camera credentials: IndigoSecrets.py first, PluginConfig as the fallback.
# Per-key try/except so a missing single key does not blank the others.
_sys.path.insert(0, "/Library/Application Support/Perceptive Automation")
try:
    from IndigoSecrets import DAHUA_USER
except ImportError:
    DAHUA_USER = ""
try:
    from IndigoSecrets import DAHUA_PASS
except ImportError:
    DAHUA_PASS = ""


# ============================================================
# Constants
# ============================================================

PLUGIN_ID      = "com.clives.indigoplugin.dahuaevents"
PLUGIN_VERSION = "1.26.3"

DEFAULT_HOLD_SECONDS = 20

# The longest a detection may stay on with no Stop from the camera, in minutes.
# A Start whose Stop is lost (stream drop, camera reboot) would otherwise leave
# the device on until the next detection of that class, which on a quiet camera
# can be hours. 0 turns the limit off. Ten minutes is far longer than anything
# walking or driving through frame, and a doorbell call ends well inside it.
DEFAULT_MAX_DETECTION_MINUTES = 10
MAX_DETECTION_MINUTES_LIMIT   = 1440        # a day; anything longer is a typo

# Whether the per-detection narration ("Gate Person: DETECTED" / "clear") is
# echoed to Indigo's SHARED event log. Default OFF, and deliberately so.
#
# The event log is the whole estate's dashboard and every plugin writes to it. Two
# cameras on their own put 52-54 lines a day into it (measured 03-05 Sep 2026, and
# those were the ONLY DahuaEvents lines on each of those days): a pair per
# detection, saying exactly what the device's own onOffState already says, and
# growing with every camera added. The narration is not lost when this is off: it
# still goes to the plugin's own log at Logs/<bundle id>/plugin.log, because
# Indigo's event-log handler sits at INFO while the plugin's file handler sits at
# THREADDEBUG (plugin_base.py:274 and :300).
DEFAULT_LOG_ACTIVITY = False

# Detection classes, and the camera event code that drives each.
# Two families. SMD (2022-ish firmware onward) classifies on its own with nothing
# to configure. IVS is the older generation's answer and needs a tripwire or zone
# DRAWN on the camera before it emits anything at all — so its capability check is
# a different question, see _verdict_for().
CLASS_CODES = {
    "person":      "SmartMotionHuman",
    "vehicle":     "SmartMotionVehicle",
    "crossline":   "CrossLineDetection",
    "crossregion": "CrossRegionDetection",
    # A third family: a doorbell's button. Not a detection at all, but it arrives
    # on the same event stream with the same Start/Stop shape, so the hold logic
    # serves it unchanged. Capability is judged by device type, see
    # dahua_probe.assess_doorbell.
    "doorbell":    "CallNoAnswered",
}
CLASS_LABELS = {
    "person":      "Person",
    "vehicle":     "Vehicle",
    "crossline":   "Tripwire",
    "crossregion": "Intrusion",
    "doorbell":    "Pressed",          # so a camera named Doorbell gives "Doorbell Pressed"
}
IVS_CLASSES = ("crossline", "crossregion")

# A verdict that blocks a device -> the streamState and error it shows. Held per
# device in Plugin._blocked, so the stream coming back restores it.
BLOCKED_VERDICTS = {
    dahua_probe.NO_RULE:     ("noRule",      "no rule drawn on the camera"),
    dahua_probe.DISABLED:    ("disabled",    "switched off at the camera"),
    dahua_probe.UNSUPPORTED: ("unsupported", "camera cannot emit this detection"),
}
DEFAULT_CLASSES = ("person", "vehicle")

DEVICE_TYPE = "dahuaDetection"
MODEL_NAME  = "Dahua Camera"

# The drain tick. Short enough that a hold expires close to its moment, long
# enough that an idle plugin costs nothing measurable.
DRAIN_TICK = 0.5

# Total time shutdown will spend waiting for workers, however many cameras
# there are. Indigo force-kills a plugin that does not quit politely.
SHUTDOWN_BUDGET = 2.0

# A camera's worker that has died (not stopped, not halted as unsupported) is
# replaced, but no more often than this, so a fault that kills every new worker
# at once cannot turn into a request to the camera every half second.
REVIVE_INTERVAL = 60

# While a camera's stream stays down, the Event Log is reminded this often
# rather than warned at every failed try (about once a minute).
DOWN_REMINDER = 3600

# Shown on a device while the plugin has no camera username or password.
NO_CREDENTIALS = "no camera username or password set"

# Said by Test Connection, Probe a Camera and the camera dialog's check button
# when there is no username or password, instead of asking a camera with a
# blank login, which it refuses and which may count towards locking the account.
NO_CREDENTIALS_ADVICE = ("Fill in the camera username and password under Configure, "
                         "or set DAHUA_USER and DAHUA_PASS in IndigoSecrets.py")

HOLD_OVERRIDE_ERROR = ("Enter a whole number of seconds, 0 or more, or leave it blank "
                       "to use the plugin default.")


# ============================================================
# Helpers
# ============================================================

# Everything in this plugin logs through self.logger. The module-level log() and
# _lvl() helpers of the house template were removed in 1.26.2: nothing called them.

# An NVR numbers its channels from 1 in its own screens; the event stream and the
# camera's settings count from 0 (index=0 is the first channel). The device's
# Channel setting is the NVR's number, so an event's channel is index + 1.
# Blank means every channel, which for a single camera is its only one.
MAX_CHANNEL = 256


def parse_channel(raw):
    """(True, None) for blank, (True, n) for a whole number 1..MAX_CHANNEL,
    (False, None) for anything else."""
    text = str(raw if raw is not None else "").strip()
    if text == "":
        return True, None
    try:
        value = int(text)
    except ValueError:
        return False, None
    if 1 <= value <= MAX_CHANNEL:
        return True, value
    return False, None


def _canonical_channel(raw):
    """A stored channel in the form the camera dialog saves it: "" for blank,
    the plain number for a valid one ("01" -> "1"), the stripped text otherwise."""
    ok, value = parse_channel(raw)
    if not ok:
        return str(raw if raw is not None else "").strip()
    return "" if value is None else str(value)


def route_key(klass, channel):
    """How a device is filed under its camera in Plugin._by_camera. A device for
    every channel keeps the plain class name it has always had; one channel's
    device is (class, channel)."""
    return klass if channel is None else (klass, channel)


def route_class(key):
    return key[0] if isinstance(key, tuple) else key


def route_channel(key):
    return key[1] if isinstance(key, tuple) else None


def channels_overlap(a, b):
    """Two devices for the same camera and class clash when they would hear the
    same events: the same channel, or either one listening to every channel."""
    return a is None or b is None or a == b


def how_long(seconds):
    """A duration as a person says it: "under a minute", "3 minutes",
    "1 hour and 5 minutes"."""
    minutes = int(max(0, seconds) // 60)
    if minutes < 1:
        return "under a minute"
    hours, minutes = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'' if hours == 1 else 's'}")
    if minutes:
        parts.append(f"{minutes} minute{'' if minutes == 1 else 's'}")
    return " and ".join(parts)


def worker_is_current(worker, codes):
    """True when a camera's running worker already asks for exactly these codes.

    A worker that has died, or that opened its stream for a different set of
    codes, must be replaced — its codes are fixed once the stream is open.
    """
    return (worker is not None and worker.is_alive()
            and set(getattr(worker, "codes", ())) == set(codes))


# ============================================================
# Plugin class
# ============================================================

class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super().__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)

        # Every CliveS plugin prefixes its log lines with [HH:MM:SS.mmm]. Without it
        # this plugin's lines are the only ones in the event log you cannot time,
        # which matters here more than most: the whole point of the hold is a
        # duration, and it cannot be read off an untimed line.
        if install_timestamp_filter:
            install_timestamp_filter(self)

        # Credentials resolve once here so every path uses the same answer.
        self.cam_user = DAHUA_USER or pluginPrefs.get("dahuaUser", "")
        self.cam_pass = DAHUA_PASS or pluginPrefs.get("dahuaPass", "")
        self.hold_seconds = self._hold_from_prefs(pluginPrefs)
        self.max_on_seconds = self._max_on_from_prefs(pluginPrefs)
        self.log_activity = self._log_activity_from_prefs(pluginPrefs)

        # Runtime state. OWNERSHIP (corrected 1.26.1, it used to claim one thread):
        # three kinds of thread touch it. Indigo's callback thread (deviceStartComm,
        # deviceStopComm, dialogs, actions) adds and removes routes, timers and
        # workers. The concurrent thread (runConcurrentThread -> _drain_once) reads
        # them, writes device states and may replace a dead worker. Settle threads
        # write _blocked, _unsettled and device states. So every loop over these
        # dicts takes a copy (list(...)) first, a settle drops its answer when the
        # device has moved on (_settle_gen), statuses from a replaced worker are
        # dropped (_worker_gen), and _worker_lock keeps two threads from starting
        # workers for one camera at once, and from starting one for a camera whose
        # last device has just stopped (1.26.2). _settle_lock guards _settle_gen,
        # _unsettled and _rechecked, which all three kinds of thread change
        # (1.26.2). _events and _statuses are the thread-safe hand-off from the
        # workers.
        self._events   = queue.Queue()       # (address, Event) from the workers
        self._statuses = queue.Queue()       # (address, status, detail, worker gen)
        self._workers  = {}                  # address -> CameraWorker
        self._stops    = {}                  # address -> threading.Event
        self._timers   = {}                  # device id -> HoldTimer
        self._by_camera = {}                 # address -> {class -> device id}
        self._blocked  = {}                  # device id -> (streamState, error) of the
                                              # settled verdict while camera-side config
                                              # (no rule / disabled / unsupported) blocks
                                              # it, None when it does not
        self._unknown_actions = set()        # (code, action) already warned about
        self._counter_day = datetime.now().strftime("%Y-%m-%d")
        self._worker_lock = threading.RLock()
        self._worker_serial = 0
        self._worker_gen = {}                # address -> generation of its current worker
        self._revived_at = {}                # address -> monotonic time of the last revive
        self._settle_lock = threading.RLock()
        self._settle_gen = {}                # device id -> generation of its latest settle
        self._unsettled  = {}                # address -> device ids last judged UNREACHABLE
        self._rechecked  = {}                # device id -> worker generation under which its
                                              # "could not tell" was last asked again
                                              # (cleared when that connection drops, 1.26.3)
        self._stopping   = []                # workers told to stop, joined at shutdown
        self._down       = {}                # address -> stream outage record (warnings)
        self._written    = {}                # device id -> onOffState last written
        self._write_failures = set()         # device ids whose hold write keeps failing

        # Boot logs nothing — Indigo's own start line is enough (25-05-2026 convention).

    # --------------------------------------------------------
    # Config coercion
    # --------------------------------------------------------

    def _hold_from_prefs(self, prefs):
        """Detection hold in seconds, coerced AND guarded.

        A saved dialog re-serialises even numeric fields as strings, and a cleared
        field arrives as "". Both must produce a working default rather than an
        exception in __init__, which would stop the plugin loading at all.
        """
        raw = prefs.get("holdSeconds", DEFAULT_HOLD_SECONDS)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            self.logger.warning(
                f"holdSeconds is not a number ({raw!r}) — using {DEFAULT_HOLD_SECONDS}s")
            return DEFAULT_HOLD_SECONDS
        if value < 0:
            self.logger.warning(f"holdSeconds cannot be negative ({value}) — using 0s")
            return 0
        return value

    @staticmethod
    def _parse_max_minutes(raw):
        """The maximum detection time as whole minutes, or None if it is not one.
        Shared by the validator and the reader so they cannot disagree."""
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return None
        if value < 0 or value > MAX_DETECTION_MINUTES_LIMIT:
            return None
        return value

    def _max_on_from_prefs(self, prefs):
        """Maximum detection time in SECONDS (0 = no limit), coerced AND guarded.

        A never-saved install has no value and gets the default. Junk that got
        past the dialog (a hand-edited .indiPref) also gets the default, with a
        warning, rather than stopping the plugin loading.
        """
        raw = prefs.get("maxDetectionMinutes", DEFAULT_MAX_DETECTION_MINUTES)
        minutes = self._parse_max_minutes(raw)
        if minutes is None:
            self.logger.warning(
                f"maxDetectionMinutes is not a whole number from 0 to "
                f"{MAX_DETECTION_MINUTES_LIMIT} ({raw!r}) — using "
                f"{DEFAULT_MAX_DETECTION_MINUTES} minutes")
            minutes = DEFAULT_MAX_DETECTION_MINUTES
        return minutes * 60

    def validatePrefsConfigUi(self, valuesDict):
        """Refuse values that would otherwise be quietly replaced by a default."""
        errors = indigo.Dict()
        try:
            hold_ok = int(str(valuesDict.get("holdSeconds", DEFAULT_HOLD_SECONDS)).strip()) >= 0
        except (TypeError, ValueError):
            hold_ok = False
        if not hold_ok:
            errors["holdSeconds"] = "Enter a whole number of seconds, 0 or more."
        if self._parse_max_minutes(valuesDict.get("maxDetectionMinutes", "")) is None:
            errors["maxDetectionMinutes"] = (
                f"Enter a whole number of minutes from 0 to {MAX_DETECTION_MINUTES_LIMIT}. "
                f"0 means no limit.")
        return (not bool(errors), valuesDict, errors)

    def _log_activity_from_prefs(self, prefs):
        """Whether detections are echoed to the shared event log. Quiet by default.

        A checkbox round-trips as a real bool, but a value that has never been saved
        arrives absent and a hand-edited .indiPref can hold text, and bool("false")
        is True, which is the wrong answer in the direction that fills the log.
        as_bool() returns the DEFAULT for anything it does not recognise, so junk in
        the pref leaves the plugin quiet rather than loud. Without plugin_utils only
        a literal True counts, which errs the same way.
        """
        raw = prefs.get("logActivityToEventLog", DEFAULT_LOG_ACTIVITY)
        if as_bool is None:
            return raw is True
        return as_bool(raw, DEFAULT_LOG_ACTIVITY)

    # --------------------------------------------------------
    # Lifecycle
    # --------------------------------------------------------

    def startup(self):
        if not (self.cam_user and self.cam_pass):
            # Awaiting configuration is INFO, not an error — nothing has gone wrong yet.
            self.logger.info(
                "No camera credentials yet. Set DAHUA_USER / DAHUA_PASS in IndigoSecrets.py, "
                "or fill them in via Plugins -> DahuaEvents -> Configure.")

    def shutdown(self):
        self._stop_all_workers()

    def _stop_all_workers(self):
        """Signal everything FIRST, then join against ONE shared budget.

        Stopping cameras one at a time meant up to 3s of join each, so five cameras
        could hold shutdown for 15 seconds — past Indigo's patience, which is why an
        upgrade force-killed the process. Signalling first lets every worker wind
        down in parallel; the joins are then a formality. They are daemon threads, so
        a straggler dies with the process and is not worth waiting for.
        """
        with self._worker_lock:
            workers = list(self._workers.values())
            for stop in list(self._stops.values()):
                stop.set()
            for worker in workers:
                worker.stop()             # closes the socket, unblocking a pending read
            # Anything a stopping worker still says is from a superseded worker
            # from here on, and is dropped by _drain_statuses (1.26.1).
            self._workers.clear()
            self._stops.clear()
            self._worker_gen.clear()
            # Workers already told to stop by _stop_worker, which no longer waits
            # for them one camera at a time (1.26.2): Indigo runs deviceStopComm
            # for every device before shutdown(), so most of them are here.
            workers += [w for w in self._stopping if w not in workers]
            self._stopping = []

        deadline = time.monotonic() + SHUTDOWN_BUDGET
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))

        still_running = [w.name for w in workers if w.is_alive()]
        if still_running:
            # Say it rather than leaving a silent delay for someone to wonder about.
            self.logger.debug(f"{len(still_running)} worker(s) still winding down; "
                              f"they are daemon threads and will not hold anything up")

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        """Mirror the startup guards, then put the new values to work at once.

        Until 1.19 this only updated the attributes. Every device's HoldTimer kept
        the hold it was built with, and every camera's worker kept the username and
        password it was started with, so a change made in Configure did nothing
        until the plugin restarted.
        """
        if userCancelled:
            return
        old_creds = (self.cam_user, self.cam_pass)
        old_hold  = self.hold_seconds
        old_max   = self.max_on_seconds
        self.cam_user = DAHUA_USER or valuesDict.get("dahuaUser", "")
        self.cam_pass = DAHUA_PASS or valuesDict.get("dahuaPass", "")
        self.hold_seconds = self._hold_from_prefs(valuesDict)
        self.max_on_seconds = self._max_on_from_prefs(valuesDict)
        self.log_activity = self._log_activity_from_prefs(valuesDict)

        if self.hold_seconds != old_hold:
            self._apply_hold_to_timers()
        if self.max_on_seconds != old_max:
            for timer in self._timers.values():
                timer.max_on_seconds = self.max_on_seconds
        if (self.cam_user, self.cam_pass) != old_creds:
            self._restart_workers_with_new_credentials()

    def _apply_hold_to_timers(self):
        """Give every running device the hold it should now have.

        _hold_for() is the same rule deviceStartComm uses, so a device with its own
        override keeps it and every other device takes the new plugin default. A
        hold already counting down finishes on the old value; the next one uses the
        new.
        """
        changed = 0
        for dev_id, timer in list(self._timers.items()):
            dev = indigo.devices.get(dev_id)
            if dev is None:
                continue
            hold = self._hold_for(dev)
            if timer.hold_seconds != hold:
                timer.hold_seconds = hold
                changed += 1
        if changed:
            self.logger.info(f"Detection hold is now {self.hold_seconds}s on "
                             f"{changed} device(s)")

    def _restart_workers_with_new_credentials(self):
        """Reconnect every camera with the new username and password.

        A worker is handed its credentials when it starts, so the only way to change
        them is a new worker. Stops go through _stop_all_workers, which signals all
        of them first and then waits on one shared budget, because this runs inside
        a dialog callback and Indigo gives those about 30 seconds.

        Each device is then settled again, since a verdict reached with the old
        credentials may have been "could not tell" when the camera simply refused
        the login.
        """
        addresses = list(self._by_camera)
        if not addresses:
            return
        self._stop_all_workers()
        if not self._have_credentials():
            # Blank details would only send an empty login to every camera, which
            # it refuses, and that may count towards locking the account (1.26.1).
            for address in addresses:
                for dev_id in list(self._by_camera.get(address, {}).values()):
                    self._bump_settle_gen(dev_id)       # drop any check in flight
                    dev = indigo.devices.get(dev_id)
                    if dev is not None:
                        self._mark_error(dev, NO_CREDENTIALS)
            self.logger.warning(
                f"The camera username or password is now blank, so "
                f"{len(addresses)} camera(s) have been disconnected. Fill both in "
                f"under Configure to connect again.")
            return
        for address in addresses:
            self._ensure_worker(address)
            for key, dev_id in list(self._by_camera.get(address, {}).items()):
                self._start_settle(dev_id, address, route_class(key), route_channel(key))
        self.logger.info(f"Camera username or password changed, reconnecting "
                         f"{len(addresses)} camera(s)")

    # --------------------------------------------------------
    # Device lifecycle — stage 3
    # --------------------------------------------------------

    def _have_credentials(self):
        return bool(self.cam_user and self.cam_pass)

    def _bump_settle_gen(self, dev_id):
        """Move this device's settle generation on, so any check still in flight
        for it drops its answer (1.26.1). Returns the new generation. Under
        _settle_lock (1.26.2): two threads bumping at once could both hand out
        the same generation, and then both their checks would count as current."""
        with self._settle_lock:
            gen = self._settle_gen.get(dev_id, 0) + 1
            self._settle_gen[dev_id] = gen
            return gen

    def deviceStartComm(self, dev):
        # Whatever an earlier run of this device settled belongs to that run: a
        # stale blocked pair could otherwise be put back by a "connected" status
        # before this start's own check answers (1.26.1).
        self._blocked[dev.id] = None
        self._bump_settle_gen(dev.id)
        with self._settle_lock:
            self._rechecked.pop(dev.id, None)   # a new run may be asked again once
        dev = self._refresh_state_list(dev)
        self._clear_an_old_days_count(dev)
        address = dev.pluginProps.get("address", "").strip()
        klass   = dev.pluginProps.get("detectionClass", "person")
        if not address:
            self._mark_error(dev, "no camera address configured")
            return
        channel_ok, channel = parse_channel(dev.pluginProps.get("channel", ""))
        if not channel_ok:
            self._mark_error(dev, f"channel must be blank or 1 to {MAX_CHANNEL}")
            return

        # A binary sensor needs SupportsOnState for the native onOffState to exist
        # at all. Setting it also makes Indigo re-derive displayStateId, which is
        # read-only afterwards — so it has to happen before anything is written.
        props = dict(dev.pluginProps)
        if not props.get("SupportsOnState"):
            props["SupportsOnState"]     = True
            props["SupportsSensorValue"] = False
            dev.replacePluginPropsOnServer(props)
            dev = indigo.devices[dev.id]        # re-fetch: the old object is stale

        # One device per camera and class. Validation refuses a second one now,
        # but one made before 1.21 (or by script) would silently take the route
        # from the first; it is put in error instead, naming the device it copies.
        owner_id = self._route_clash(address, klass, channel, dev.id)
        if owner_id is not None:
            owner = indigo.devices.get(owner_id)
            owner_name = owner.name if owner is not None else str(owner_id)
            self._mark_error(dev, f"duplicate of {owner_name}")
            self.logger.error(f"{dev.name} watches the same camera and detection as "
                              f"{owner_name}, so it has been left switched off. "
                              f"Delete one of them.")
            return

        self._timers[dev.id] = HoldTimer(self._hold_for(dev), self.max_on_seconds)
        self._by_camera.setdefault(address, {})[route_key(klass, channel)] = dev.id
        dev.updateStateOnServer("onOffState", False, clearErrorState=False)
        self._written[dev.id] = False

        if not self._have_credentials():
            # No worker and no check: either would send a blank login, which the
            # camera refuses, and the device would then blame the camera (1.26.1).
            # The route is kept, so saving details in Configure connects it.
            self._mark_error(dev, NO_CREDENTIALS)
            return
        # A (re)start begins from a clean slate: _settle_device below decides the
        # device's fault afresh. This is the one deliberate clear outside a
        # verdict — every state write in this file passes clearErrorState=False,
        # because Indigo's default wipes the error on ANY write (see _write_on_off).
        dev.setErrorStateOnServer("")

        # Per-device verdict, so one class failing does not condemn the others on
        # the same camera. Threaded: this is device startup, not a UI callback, but
        # it still makes HTTP calls and Indigo starts every device in turn.
        self._start_settle(dev.id, address, klass, channel)
        self._ensure_worker(address)
        self.logger.debug(f"deviceStartComm: {dev.name} ({address}, {klass}, "
                          f"channel {channel or 'any'})")

    def _clear_an_old_days_count(self, dev):
        """Zero Detections today when it belongs to an earlier day (1.26.2).

        The midnight roll (_roll_day_if_needed) only runs while the plugin does,
        so a plugin that was stopped over midnight started with yesterday's count
        on every device, and a quiet camera showed it all day."""
        try:
            today = datetime.now().strftime("%Y-%m-%d")
            if (dev.states.get("lastDetectionDay", "") != today
                    and (dev.states.get("detectionsToday", 0) or 0) != 0):
                dev.updateStateOnServer("detectionsToday", 0, clearErrorState=False)
        except Exception:
            self.logger.exception(f"could not clear yesterday's count on {dev.name}")

    def _start_settle(self, dev_id, address, klass, channel=None):
        """Run _settle_device in its own thread. The channel is passed only when
        there is one, so a device for every channel calls it exactly as before.

        Each settle takes a new generation for the device. Settles can overlap
        (a restart, an edit, a status request, new credentials) and finish in any
        order, so one whose generation is no longer the device's latest, or whose
        device has stopped, drops its answer instead of writing it (1.26.1)."""
        gen = self._bump_settle_gen(dev_id)
        args = (dev_id, address, klass) + (() if channel is None else (channel,))
        threading.Thread(target=self._settle_device, args=args, kwargs={"gen": gen},
                         daemon=True, name=f"DahuaVerdict-{dev_id}").start()

    def _settle_is_stale(self, dev_id, gen):
        """True when a settle of this generation must not write: a newer settle
        has started, or the device has stopped. gen None is a direct call, which
        is always current."""
        if gen is None:
            return False
        with self._settle_lock:
            return self._settle_gen.get(dev_id) != gen or dev_id not in self._timers

    def _route_clash(self, address, klass, channel, dev_id):
        """The id of another RUNNING device on this camera that would hear the same
        events as this one, or None. One event must reach one device (1.21), and
        with channels (1.23) "the same events" means the same class on an
        overlapping channel."""
        for key, owner_id in self._by_camera.get(address, {}).items():
            if (owner_id != dev_id and owner_id in self._timers
                    and route_class(key) == klass
                    and channels_overlap(route_channel(key), channel)):
                return owner_id
        return None

    def _settle_device(self, dev_id, address, klass, channel=None, gen=None):
        """Decide and show what this one device can actually do."""
        try:
            if channel is None:
                verdict, reason = self._verdict_for(address, klass)
            else:
                verdict, reason = self._verdict_for(address, klass, channel)
            if self._settle_is_stale(dev_id, gen):
                self.logger.debug(f"device {dev_id}: an older check finished after a "
                                  f"newer one or after the device stopped; ignored")
                return
            dev = indigo.devices.get(dev_id)
            if dev is None:
                return
            # "Could not tell" is checked again when this camera's stream
            # connects (1.26.1), once per camera connection (1.26.2), see
            # _resettle_unsettled. Without that, a camera that was away at start
            # showed connected and healthy once the stream came up, even with
            # SMD off or no rule drawn, and the question was never asked again.
            with self._settle_lock:
                if verdict == dahua_probe.UNREACHABLE:
                    self._unsettled.setdefault(address, set()).add(dev_id)
                else:
                    self._unsettled.get(address, set()).discard(dev_id)
            # BLOCKED means the CAMERA has told us this class cannot fire until
            # something changes there — no rule drawn, switched off, or the
            # firmware doesn't support it. That is a fact about configuration,
            # not about whether the event STREAM happens to be reachable right
            # now, so _drain_statuses must not let a worker-level "connected"
            # (the stream merely being open) paint a blocked device healthy —
            # see the comment there.
            # The pair is remembered so _drain_statuses can put it back when the
            # stream returns (1.20), rather than leave the device on "reconnecting".
            blocked = BLOCKED_VERDICTS.get(verdict)
            self._blocked[dev_id] = blocked
            if verdict == dahua_probe.CAPABLE:
                dev.updateStateOnServer("streamState", "connected", clearErrorState=False)
                dev.setErrorStateOnServer("")
            elif verdict == dahua_probe.NO_RULE:
                dev.updateStateOnServer("streamState", blocked[0], clearErrorState=False)
                dev.setErrorStateOnServer(blocked[1])
                self.logger.warning(f"{dev.name}: {reason}")
            elif verdict == dahua_probe.DISABLED:
                dev.updateStateOnServer("streamState", blocked[0], clearErrorState=False)
                dev.setErrorStateOnServer(blocked[1])
                self.logger.warning(f"{dev.name}: {reason}")
            elif verdict == dahua_probe.UNSUPPORTED:
                dev.updateStateOnServer("streamState", blocked[0], clearErrorState=False)
                dev.setErrorStateOnServer(blocked[1])
                self.logger.warning(f"{dev.name}: {reason}")
            elif dahua_probe.login_refused_for(address, self.cam_user, self.cam_pass):
                # The camera refused these details, heard by this check or by the
                # stream, and is being left alone for a while (1.22). Say that,
                # not "reconnecting", which reads as a network fault.
                dev.updateStateOnServer("streamState", WORKER_LOGIN_REFUSED,
                                        clearErrorState=False)
                dev.setErrorStateOnServer("camera refused the login")
                self.logger.error(f"{dev.name}: {reason}")
            else:
                dev.updateStateOnServer("streamState", "reconnecting", clearErrorState=False)
                self.logger.error(f"{dev.name}: {reason}")
        except Exception:
            self.logger.exception(f"could not settle device {dev_id}")

    def deviceStopComm(self, dev):
        address = dev.pluginProps.get("address", "").strip()
        klass   = dev.pluginProps.get("detectionClass", "person")
        self._bump_settle_gen(dev.id)            # a check still in flight writes nothing
        timer = self._timers.pop(dev.id, None)
        self._blocked.pop(dev.id, None)
        self._written.pop(dev.id, None)
        self._write_failures.discard(dev.id)
        with self._settle_lock:
            for pending in list(self._unsettled.values()):
                pending.discard(dev.id)
            self._rechecked.pop(dev.id, None)
        if timer is not None and timer.is_on:
            # Stopped mid-detection: nothing will ever switch it off once its timer
            # is gone, so anything reading onOffState would see a detection that is
            # not happening, until the device next started (1.26.1).
            try:
                dev.updateStateOnServer("onOffState", False, clearErrorState=False)
            except Exception:
                self.logger.exception(f"could not switch {dev.name} off as it stopped")
        last_device = False
        # Under _worker_lock (1.26.2), so the drain loop cannot start a new worker
        # for this camera between its last route going and its worker stopping:
        # _ensure_worker looks at the routes under the same lock.
        with self._worker_lock:
            if address in self._by_camera:
                # Only this device's own route. A duplicate that never took the
                # route must not remove the device that holds it (1.21). Matched on
                # the id rather than rebuilt from the props, which may have just
                # changed.
                for key in [k for k, owner in self._by_camera[address].items()
                            if owner == dev.id and route_class(k) == klass]:
                    del self._by_camera[address][key]
                # The stream is shared by the pair, so it only stops when the last
                # device using it goes. Stopping on the first would silently kill
                # the other half of the camera.
                if not self._by_camera[address]:
                    del self._by_camera[address]
                    last_device = True
                    self._stop_worker(address)
        if last_device:
            self._down.pop(address, None)
            with self._settle_lock:
                self._unsettled.pop(address, None)
        self.logger.debug(f"deviceStopComm: {dev.name}")

    @staticmethod
    def didDeviceCommPropertyChange(oldDevice, newDevice):
        """Restart comm only for changes that actually affect the connection.

        The default restarts on ANY prop change, including the hold, which would
        drop and rebuild a perfectly good stream every time the user nudges a
        number.
        """
        old, new = oldDevice.pluginProps, newDevice.pluginProps
        return (old.get("address") != new.get("address")
                or old.get("detectionClass") != new.get("detectionClass")
                or str(old.get("channel", "")).strip() != str(new.get("channel", "")).strip())

    def _hold_for(self, dev):
        """Per-device override, falling back to the plugin default. Guarded: a
        blank or non-numeric override must not stop the device starting."""
        return self._hold_from_override(dev.pluginProps.get("holdOverride", ""), dev.name)

    def _hold_from_override(self, raw, name):
        """The rule behind _hold_for(), on a raw override value. Shared with
        closedDeviceConfigUi, which has the dialog's values in hand."""
        if str(raw).strip() == "":
            return self.hold_seconds
        try:
            value = int(raw)
        except (TypeError, ValueError):
            self.logger.warning(
                f"{name}: hold override {raw!r} is not a number — "
                f"using the plugin default of {self.hold_seconds}s")
            return self.hold_seconds
        return max(0, value)

    def closedDeviceConfigUi(self, valuesDict, userCancelled, typeId, devId):
        """Apply a device's new Hold override on Save.

        didDeviceCommPropertyChange deliberately does not restart a device for a
        hold change, so until 1.19 nothing else picked the new value up and it only
        took effect at the next plugin restart. The value is read from the dialog
        rather than the device, so it does not matter whether Indigo has stored the
        new props yet. A device that is not running has no timer; it gets the right
        hold from deviceStartComm when it starts.
        """
        if userCancelled:
            return
        timer = self._timers.get(devId)
        if timer is None:
            return
        dev = indigo.devices.get(devId)
        name = dev.name if dev is not None else str(devId)
        hold = self._hold_from_override(valuesDict.get("holdOverride", ""), name)
        if timer.hold_seconds != hold:
            timer.hold_seconds = hold
            self.logger.info(f"{name}: detection hold is now {hold}s")

    @staticmethod
    def _hold_override_ok(raw):
        """True for a blank hold override or a whole number of seconds, 0 or more.
        Both dialogs refuse anything else (1.26.2); until then "30s" or "20.5"
        saved without a word and the device quietly used the plugin default."""
        text = str(raw if raw is not None else "").strip()
        if text == "":
            return True
        try:
            return int(text) >= 0
        except ValueError:
            return False

    @staticmethod
    def _norm_address(address):
        """An address as compared for duplicates: no spaces, any case."""
        return str(address or "").strip().lower()

    def _route_owner(self, address, klass, exclude_ids=(), channel=None):
        """The other device of this plugin already watching this camera and class
        on an overlapping channel, or None."""
        wanted = self._norm_address(address)
        for dev in indigo.devices.iter("self"):
            if dev.id in exclude_ids:
                continue
            props = dev.pluginProps
            ok, their_channel = parse_channel(props.get("channel", ""))
            if (self._norm_address(props.get("address", "")) == wanted
                    and props.get("detectionClass", "person") == klass
                    and (not ok or channels_overlap(their_channel, channel))):
                return dev
        return None

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        """One device per camera and class: two would share a single route, and
        whichever started last would take every detection from the other."""
        errors = indigo.Dict()
        address = str(valuesDict.get("address", "")).strip()
        klass = valuesDict.get("detectionClass", "person")
        channel_ok, channel = parse_channel(valuesDict.get("channel", ""))
        if not channel_ok:
            errors["channel"] = (f"Enter the NVR channel, 1 to {MAX_CHANNEL}, or leave it "
                                 f"blank for a camera.")
        if not self._hold_override_ok(valuesDict.get("holdOverride", "")):
            errors["holdOverride"] = HOLD_OVERRIDE_ERROR
        if not address:
            errors["address"] = "Enter the camera's IP address or hostname."
        elif channel_ok:
            owner = self._route_owner(address, klass, exclude_ids=(devId,), channel=channel)
            if owner is not None:
                where = "" if channel is None else f" channel {channel}"
                errors["detectionClass"] = (
                    f"{owner.name} already watches this camera{where} for "
                    f"{CLASS_LABELS.get(klass, klass)}. Use that device, or delete it first. "
                    f"A device with no channel hears every channel.")
        return (not bool(errors), valuesDict, errors)

    def _verdict_for(self, address, klass, channel=None):
        """Ask the right question for this class.

        SMD asks 'can the firmware do it and is it switched on'. IVS asks that AND
        'is a rule actually drawn', because an IVS camera with no rule advertises
        the event and never fires — healthy-looking and permanently silent, which
        is the exact failure this plugin was built to refuse.
        """
        index = None if channel is None else channel - 1     # the camera counts from 0
        if klass in IVS_CLASSES:
            return dahua_probe.probe_ivs(address, self.cam_user, self.cam_pass, klass,
                                         channel_index=index)
        if klass == "doorbell":
            return dahua_probe.probe_doorbell(address, self.cam_user, self.cam_pass)
        return dahua_probe.probe(address, self.cam_user, self.cam_pass, channel_index=index)

    def _codes_for_camera(self, address):
        """The union of event codes the devices on this camera actually need."""
        return {CLASS_CODES[route_class(k)] for k in list(self._by_camera.get(address, {}))
                if route_class(k) in CLASS_CODES} or set(dahua_probe.SMART_CODES)

    def _refresh_state_list(self, dev):
        """Ask Indigo to read this device's states from Devices.xml again, and
        return the re-fetched device.

        Indigo keeps each device's own copy of its state list and never re-reads
        Devices.xml for it, so a streamState option added in a later release
        (noRule in 1.20, loginRefused in 1.22) is refused with "invalid
        enumeration value" on every device made before it. Seen live on
        01-12-2026: all 13 devices lacked streamState.loginRefused and seven
        lacked noRule, and one camera's refused login could not be shown.
        It runs before the first state write (1.26). A failure here is logged and
        the device starts anyway: a stale list costs one status, not the device.
        """
        try:
            dev.stateListOrDisplayStateIdChanged()
            return indigo.devices[dev.id]        # re-fetch: the old object is stale
        except Exception:
            self.logger.exception(f"could not refresh the state list of {dev.name}")
            return dev

    def _mark_error(self, dev, reason):
        try:
            dev.updateStateOnServer("streamState", "unsupported", clearErrorState=False)
            dev.setErrorStateOnServer(reason)
        except Exception:
            self.logger.exception(f"could not mark {dev.name} in error")

    # --------------------------------------------------------
    # Workers
    # --------------------------------------------------------

    def _ensure_worker(self, address):
        """One worker per CAMERA, not per device — the pair share a stream.

        The stream asks the camera for a fixed list of event codes, chosen when it
        opens. Devices start one at a time, so the camera's first device opens the
        stream for its code alone, and until 1.18 a second device found it running
        and returned — Vehicle never got its code, and never once switched on in 26
        days while Person on the same camera switched 1,105 times. So a running
        worker is kept only when it already asks for every code needed now.

        Each worker carries a generation, put on every status it sends, so a
        status from a worker that has since been replaced or stopped cannot paint
        the camera's devices (1.26.1). No worker starts without a username and
        password: it would only send the camera a blank login.

        Nor for a camera with no running device (1.26.2). The routes are read
        under _worker_lock, which deviceStopComm also holds while it removes the
        camera's last route and stops its worker, so the drain loop replacing a
        dead worker cannot leave a stream open that nothing will ever stop.

        Returns True when it started a worker.
        """
        if not self._have_credentials():
            return False
        with self._worker_lock:
            if not self._by_camera.get(address):
                return False
            codes = self._codes_for_camera(address)
            if worker_is_current(self._workers.get(address), codes):
                return False
            if address in self._workers:
                self._stop_worker(address)
            self._worker_serial += 1
            gen = self._worker_serial
            stop = threading.Event()
            worker = CameraWorker(
                address, self.cam_user, self.cam_pass, self._events, stop,
                status_cb=lambda a, s, d, g=gen: self._statuses.put((a, s, d, g)),
                codes=codes)
            self._worker_gen[address] = gen
            self._stops[address]   = stop
            self._workers[address] = worker
            worker.start()
            return True

    def _stop_worker(self, address):
        """Signal one camera's worker to stop, and do not wait for it (1.26.2).

        Called from deviceStopComm, which Indigo also runs for every device while
        shutting the plugin down, and from _ensure_worker when a second device on
        a camera needs a new stream. Both run on Indigo's callback thread, and a
        join of up to two seconds per camera there added up: one at a time at
        shutdown, and once per extra detection at start-up. The worker is a daemon
        thread that sees its stop within a second, or as soon as a request in
        flight returns, and nothing it says after this reaches a device (its
        generation is gone). It is kept in _stopping, and shutdown() waits for all
        of them together against one deadline.
        """
        with self._worker_lock:
            stop = self._stops.pop(address, None)
            worker = self._workers.pop(address, None)
            self._worker_gen.pop(address, None)
            if worker:
                self._stopping = [w for w in self._stopping if w.is_alive()] + [worker]
        if stop:
            stop.set()
        if worker:
            worker.stop()

    # --------------------------------------------------------
    # Sensor actions
    # --------------------------------------------------------

    def actionControlSensor(self, action, dev):
        """Declaring type="sensor" obliges this method.

        Without it Indigo logs `plugin does not define method actionControlSensor`
        and silently drops the action — so a script calling indigo.device.turnOn()
        on one of these, or a user pressing the button in the UI, gets nothing and
        no explanation. These devices are read-only: what they report is what the
        camera saw, and pretending otherwise would put a state on screen that no
        camera ever produced.
        """
        if action.sensorAction == indigo.kSensorAction.RequestStatus:
            address = dev.pluginProps.get("address", "").strip()
            klass = dev.pluginProps.get("detectionClass", "person")
            channel_ok, channel = parse_channel(dev.pluginProps.get("channel", ""))
            if dev.id not in self._timers or not channel_ok:
                # deviceStartComm refused this device (no address, a bad channel,
                # or a duplicate) and gave it no route. A capable verdict would
                # clear its error and show it Connected while it can never switch
                # on (1.26.1), so it is left as it is and the reason given.
                why = getattr(dev, "errorState", "") or "it has not started"
                self.logger.warning(
                    f"{dev.name} is not running ({why}), so there is nothing to "
                    f"re-check. Correct its settings and it will start.")
                return
            if not self._have_credentials():
                self.logger.warning(
                    f"{dev.name}: there is no camera username or password yet, so the "
                    f"camera was not asked. Fill them in under Configure.")
                return
            self.logger.info(f"{dev.name}: re-checking the camera...")
            self._start_settle(dev.id, address, klass, channel)
        elif action.sensorAction in (indigo.kSensorAction.TurnOn,
                                     indigo.kSensorAction.TurnOff,
                                     indigo.kSensorAction.Toggle):
            self.logger.warning(
                f"{dev.name} is read-only — it reports what the camera sees and "
                f"cannot be switched by hand.")
        else:
            # An unhandled action that logs nothing is indistinguishable from one
            # that was never dispatched, and the two have very different causes.
            self.logger.warning(f"{dev.name}: unhandled sensor action "
                                f"{action.sensorAction!r} — ignored")

    # --------------------------------------------------------
    # The drain — the ONLY place a device state is written
    # --------------------------------------------------------

    def runConcurrentThread(self):
        try:
            while True:
                # self.StopThread is raised ONLY from inside self.sleep() — that is
                # the whole mechanism (plugin_base.py:491). This loop does its own
                # waiting on the queue, so without this call it would never learn to
                # stop, and Indigo would force-kill the process on every upgrade.
                # sleep(0) returns instantly when running and raises when stopping.
                self.sleep(0)
                self._drain_once()
        except self.StopThread:
            pass

    def _drain_once(self):
        """One tick. The WHOLE body is wrapped: a surprise in one event must cost
        that event, not the loop that drives every camera in the house. Each stage
        also guards its own items (1.26.1), so one bad item costs that item, not
        the rest of the batch or the stages after it."""
        try:
            self._drain_statuses()
            self._revive_dead_workers()
            self._drain_events()
            self._expire_holds()
            self._roll_day_if_needed()
        except self.StopThread:
            raise                      # never swallow the stop
        except Exception:
            self.logger.exception("event drain failed; continuing")
            self.sleep(DRAIN_TICK)     # do not spin on a repeating fault

    def _revive_dead_workers(self):
        """Replace a camera's worker that has died while the camera still has
        devices (1.26.1).

        A worker ends normally only when it is stopped (then it is no longer in
        self._workers) or when the camera cannot send anything its devices need
        (last_status UNSUPPORTED, which more asking will not change). Anything
        else is a surprise, and before 1.26.1 nothing noticed: the devices sat on
        Connected with no stream behind them. A new worker checks the shared login
        memory before it sends anything, so a refused login is never retried early,
        and REVIVE_INTERVAL stops a fault that kills every worker at once from
        asking the camera every tick.
        """
        now = time.monotonic()
        for address, worker in list(self._workers.items()):
            if getattr(worker, "ident", None) is None or worker.is_alive():
                continue                       # not started yet, or running
            if getattr(worker, "last_status", None) in (WORKER_UNSUPPORTED, WORKER_STOPPED):
                continue
            stop = self._stops.get(address)
            if (stop is not None and stop.is_set()) or address not in self._by_camera:
                continue
            if now - self._revived_at.get(address, now - REVIVE_INTERVAL) < REVIVE_INTERVAL:
                continue
            self._revived_at[address] = now
            if self._ensure_worker(address):
                self.logger.warning(f"{address}: the camera's connection worker had "
                                    f"stopped unexpectedly, so a new one has been started")

    def _drain_statuses(self):
        statuses, overflowed = drain(self._statuses)
        for item in statuses:
            # One status at a time: a failed write must cost that status, not the
            # rest of the batch, the events behind it, or the hold expiry (1.26.1).
            try:
                self._apply_status(item)
            except self.StopThread:
                raise
            except Exception:
                self.logger.exception(f"could not apply a camera status ({item[1]!r})")
        if overflowed:
            self.logger.warning("status queue is running behind — a camera is flapping")

    def _apply_status(self, item):
        address, status, detail = item[0], item[1], item[2]
        gen = item[3] if len(item) > 3 else None
        if gen is not None and gen != self._worker_gen.get(address):
            # From a worker that has been replaced or stopped (1.26.1). Its stream
            # is gone, so a Stop may have been lost with it and the hold still
            # applies, but nothing it says may reach the devices or the log: a
            # straggler's "connected" used to clear a refusal of the new details.
            if status != "connected":
                self._stream_lost(address)
            return
        if status != "connected":
            # The stream has dropped, failed or been replaced, so a Stop that
            # was on its way may never arrive. Every device of this camera that
            # is on gets the normal hold, as if it had (1.21). "connected" is
            # left out: the worker re-affirms it every few minutes while
            # healthy, and a fresh connection carries no news about old events.
            self._stream_lost(address)
            # A drop also ends the connection a re-check was made on, so the
            # next connect may ask each "could not tell" device once more
            # (1.26.3). The re-affirms of one connection never reach here.
            with self._settle_lock:
                for dev_id in list(self._by_camera.get(address, {}).values()):
                    self._rechecked.pop(dev_id, None)
        if status == WORKER_STOPPED:
            # A worker we stopped on purpose. Since 1.18 that happens while
            # the plugin runs (a camera's stream is replaced when a second
            # device needs another event code), and "stopped" is not one of
            # the streamState values, so writing it logged an error per
            # device. The replacement worker reports its own status.
            return
        # A copy: deviceStartComm and deviceStopComm change this camera's routes
        # on Indigo's callback thread while this runs on the concurrent one, and
        # a live loop over it would end the batch with "dictionary changed size
        # during iteration" (1.26.1).
        for dev_id in list(self._by_camera.get(address, {}).values()):
            dev = indigo.devices.get(dev_id)
            if dev is None:
                continue
            blocked = self._blocked.get(dev_id)
            if status == "connected" and blocked:
                # This device's own settled verdict — no rule drawn,
                # switched off, or unsupported — is a camera-CONFIG fact.
                # The shared per-camera worker reconnecting says only that
                # the event STREAM is reachable, which is a different axis
                # and has no bearing on it. Painting the device "connected"
                # here is exactly the failure this plugin exists to catch:
                # a camera that looks perfectly healthy and will never
                # fire. So the verdict itself goes back (1.20): until then
                # the connected status was skipped, and a device that had
                # heard "reconnecting" during a blip stayed on it after the
                # stream came back. A fresh Send Status Request (or a device
                # restart) is what re-settles the verdict, not the stream.
                dev.updateStateOnServer("streamState", blocked[0],
                                        clearErrorState=False)
                dev.setErrorStateOnServer(blocked[1])
                continue
            dev.updateStateOnServer("streamState", status, clearErrorState=False)
            if status == "unsupported":
                dev.setErrorStateOnServer(
                dahua_probe.ascii_only(detail) or "camera cannot emit smart detections")
            elif status == WORKER_LOGIN_REFUSED:
                # Shown in red until the stream connects again (1.22).
                dev.setErrorStateOnServer("camera refused the login")
            elif status == "connected":
                dev.setErrorStateOnServer("")
        if status == "connected":
            self._stream_is_back(address)
            self._resettle_unsettled(address, gen)
        if status == WORKER_RECONNECTING:
            # Every failed try used to be its own warning, about one a minute for
            # as long as a camera was away (1.26.1). Now one warning, an hourly
            # reminder, and one line when it is back.
            self._stream_is_down(address, detail)
        elif detail:
            # Written out as two direct calls rather than the one-line ternary
            # this used to be (level = self.logger.warning if ... else ...;
            # level(line)). The suite's structural guards match on a literal
            # self.logger.<level>(...) call, so a bound-method alias made this
            # WARNING invisible to them: it was not counted by the "no fault
            # line was lost" guard, and could have been demoted to info with the
            # whole suite still green. test_no_logger_method_is_reached_through
            # _an_alias now forbids the alias so it cannot come back.
            line = f"{address}: {status} — {detail}"
            if status == "connected":
                self.logger.info(line)
            else:
                self.logger.warning(line)

    def _stream_is_down(self, address, detail):
        """Warn once when a camera's stream is lost, then at most every
        DOWN_REMINDER while it stays down, with how many tries have failed."""
        now = time.monotonic()
        down = self._down.get(address)
        reason = detail or "the connection failed"
        if down is None:
            self._down[address] = {"since": now, "warned": now, "tries": 1, "up": False}
            self.logger.warning(
                f"{address}: lost the camera's event stream, because {reason}. Its "
                f"devices show Reconnecting while the plugin keeps trying.")
            return
        down["up"] = False               # it connected, then dropped again: same outage
        down["tries"] += 1
        if now - down["warned"] >= DOWN_REMINDER:
            down["warned"] = now
            self.logger.warning(
                f"{address}: the camera's event stream is still down after "
                f"{down['tries']} tries over {how_long(now - down['since'])}. The last "
                f"try failed because {reason}.")

    def _stream_is_back(self, address):
        """End an outage once the stream has stayed up, not at its first connect
        (1.26.2).

        The worker says "connected" when a stream opens, and once more when it has
        carried data for HEALTHY_RUN (and every few minutes after that). An outage
        ends on the second "connected" with no drop in between. Ending it on the
        first made a camera that keeps connecting and dropping write a warning and
        an info line for every drop."""
        down = self._down.get(address)
        if down is None:
            return
        if not down.get("up"):
            down["up"] = True             # connected: back once it stays up
            return
        self._down.pop(address, None)
        self.logger.info(f"{address}: the camera's event stream is back after "
                         f"{how_long(time.monotonic() - down['since'])}.")

    def _resettle_unsettled(self, address, gen=None):
        """Ask again about each device of this camera whose last check could not
        tell (1.26.1): the stream connecting shows the camera is there now.

        At most once per device per connection (1.26.2, 1.26.3), `gen` being the
        generation of the worker whose "connected" this is. A drop (any status
        but "connected") forgets the re-check, so a reconnect may ask once more. The worker says
        "connected" again every five minutes while its stream is up, and in 1.26.1
        each of those asked again: a device whose check kept failing while the
        stream was up was asked every five minutes, logged an error each time and
        flipped from Connected to Reconnecting. Now a "could not tell" that comes
        back from the re-check stands until the stream drops and connects again, the
        camera's worker is replaced (a restart, new details, a device needing
        another detection) or someone sends a status request. A device whose check is still running when the
        stream first connects is caught by the next "connected" instead."""
        due = []
        with self._settle_lock:
            pending = self._unsettled.get(address)
            if not pending:
                return
            routes = list(self._by_camera.get(address, {}).items())
            routed = {dev_id for _key, dev_id in routes}
            pending &= routed                   # devices that have gone are forgotten
            for key, dev_id in routes:
                if dev_id not in pending:
                    continue
                if dev_id not in self._timers:
                    pending.discard(dev_id)
                    continue
                if dev_id in self._rechecked and self._rechecked[dev_id] == gen:
                    continue                    # already asked again on this connection
                pending.discard(dev_id)
                self._rechecked[dev_id] = gen
                due.append((dev_id, key))
            if not pending:
                self._unsettled.pop(address, None)
        for dev_id, key in due:
            self._start_settle(dev_id, address, route_class(key), route_channel(key))

    def _drain_events(self):
        """Block briefly so an idle plugin costs nothing, then take what is waiting.

        BOUNDED. Draining until empty has no upper limit, and a camera producing
        events faster than they are consumed would mean _expire_holds() never runs
        — leaving every device stuck on, including the cameras behaving perfectly.
        Anything past the cap waits for the next tick half a second later.
        """
        try:
            first = self._events.get(timeout=DRAIN_TICK)
        except queue.Empty:
            return
        now = time.monotonic()
        items, overflowed = drain(self._events)
        for item in [first] + items:
            # One event at a time (1.26.1): a failed write used to lose every
            # event drained behind it, for good.
            try:
                self._apply(item, now)
            except self.StopThread:
                raise
            except Exception:
                self.logger.exception("could not apply a camera event")
        if overflowed:
            self.logger.warning(
                "event queue is running behind — a camera is producing detections "
                "faster than they can be applied")

    def _apply(self, item, now):
        address, event = item
        klass = next((k for k, code in CLASS_CODES.items() if code == event.code), None)
        if klass is None:
            return
        # The device for this event's own channel, else the one for every channel
        # (1.23). Both cannot exist: _route_clash refuses the second.
        routes = self._by_camera.get(address, {})
        dev_id = routes.get(route_key(klass, event.index + 1))
        if dev_id is None:
            dev_id = routes.get(klass)
        if dev_id is None:
            return
        timer = self._timers.get(dev_id)
        dev = indigo.devices.get(dev_id)
        if timer is None or dev is None:
            return

        # The channel goes to the timer too, so a device hearing every channel
        # stays on until all of them have stopped.
        #
        # Three actions, each handled by name (1.24). Everything that was not
        # "Start" used to count as a Stop, so an event the camera reports as a
        # single moment (action=Pulse) never switched its device on at all, and
        # any action this plugin has not met would have ended a real detection.
        if event.action == "Start":
            changed = timer.start(now, event.index)
        elif event.action == "Stop":
            changed = timer.stop(now, event.index)
        elif event.action == "Pulse":
            changed = timer.pulse(now, event.index)
        else:
            if (event.code, event.action) not in self._unknown_actions:
                self._unknown_actions.add((event.code, event.action))
                self.logger.warning(
                    f"{dev.name}: the camera sent {event.code} with action "
                    f"{event.action!r}, which this plugin does not know, so it was "
                    f"ignored. Please report it. This is said once per kind.")
            return
        if event.action in ("Start", "Pulse"):
            dev.updateStateOnServer("lastDetection",
                                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    clearErrorState=False)
            self._bump_count(dev)
        if changed:
            self._write_on_off(dev, timer.is_on)

    def _stream_lost(self, address):
        """Arm the trailing hold on every device of this camera that is on."""
        now = time.monotonic()
        for dev_id in list(self._by_camera.get(address, {}).values()):
            timer = self._timers.get(dev_id)
            if timer is not None and timer.stream_lost(now):
                dev = indigo.devices.get(dev_id)        # only with a hold of 0
                if dev is not None:
                    self._write_on_off(dev, timer.is_on)

    def _expire_holds(self):
        """Switch off what has run its hold, one device at a time.

        HoldTimer.tick() switches the timer off before the state is written, so
        a write that failed used to leave the device on with its timer off, and
        nothing tried again until the next detection of that class. Now any
        device whose last written state differs from its timer is written again
        on the next tick, and the fault is logged once, not every tick (1.26.1).
        """
        now = time.monotonic()
        for dev_id, timer in list(self._timers.items()):
            try:
                changed = timer.tick(now)
                if not changed and self._written.get(dev_id, timer.is_on) == timer.is_on:
                    continue
                dev = indigo.devices.get(dev_id)
                if dev is None:
                    continue
                self._write_on_off(dev, timer.is_on)
                self._write_failures.discard(dev_id)
                if changed and timer.cleared_by_cap:
                    minutes = timer.max_on_seconds // 60
                    self.logger.info(
                        f"{dev.name}: no stop arrived from the camera "
                        f"{minutes} minute{'' if minutes == 1 else 's'} after the "
                        f"last detection, so it has been cleared")
            except self.StopThread:
                raise
            except Exception:
                if dev_id not in self._write_failures:
                    self._write_failures.add(dev_id)
                    self.logger.exception(f"could not switch device {dev_id} off at the "
                                          f"end of its hold; trying again each tick")

    def _roll_day_if_needed(self):
        """Zero the daily counters when the date changes.

        Resetting only inside _bump_count meant the count reset on the next
        DETECTION rather than at midnight — so a device that saw twelve yesterday
        read twelve all morning until something walked past. A number that reports
        a different day from the one it claims is worse than no number.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if today == self._counter_day:
            return
        self._counter_day = today
        for dev_id in list(self._timers):
            dev = indigo.devices.get(dev_id)
            if dev is None:
                continue
            if dev.states.get("lastDetectionDay", "") != today:
                dev.updateStateOnServer("detectionsToday", 0, clearErrorState=False)

    def _write_on_off(self, dev, on):
        """Write the device state, and narrate it to the plugin's OWN log.

        This line used to go to Indigo's shared event log at INFO, and it was the
        only thing this plugin put there once a camera was running: 52, 54 and 52
        lines on 03, 04 and 05 Sep 2026, a DETECTED/clear pair per person walking
        past, and rising with every camera added. It said nothing the device's own
        onOffState did not already say, and the estate's event log was carrying
        about 2,031 lines a day between all the plugins.

        At DEBUG it still reaches Logs/<bundle id>/plugin.log in full, because
        Indigo's event-log handler is set to INFO while the plugin's own file
        handler is set to THREADDEBUG. Nothing is lost. It just stops filling a
        shared log by default, and anyone who wants the running commentary back
        ticks "Log detections to the Indigo event log" in Configure.

        Every state write in this plugin passes clearErrorState=False (1.20).
        Indigo's default CLEARS the device's error state on any write, so the
        midnight detectionsToday reset, a detection, or a stream status used to
        wipe "no rule drawn on the camera" and its like, and anything reading
        errorState (Device Health Monitor) saw a healthy device. An error now
        changes only where the plugin decides it: setErrorStateOnServer().

        The message is identical either way, so the plugin's own log reads the same
        whichever way the checkbox is set.
        """
        dev.updateStateOnServer("onOffState", on, clearErrorState=False)
        self._written[dev.id] = on       # what _expire_holds compares its timer with
        line = f"{dev.name}: {'DETECTED' if on else 'clear'}"
        if self.log_activity:
            self.logger.info(line)
        else:
            self.logger.debug(line)

    @staticmethod
    def _bump_count(dev):
        """Detections today, resetting at local midnight. Derived from lastDetection
        rather than a timer, so it is correct after a restart at any hour."""
        today = datetime.now().strftime("%Y-%m-%d")
        stamp = dev.states.get("lastDetectionDay", "")
        count = dev.states.get("detectionsToday", 0) or 0
        if stamp != today:
            count = 0
        dev.updateStateOnServer("detectionsToday", count + 1, clearErrorState=False)
        dev.updateStateOnServer("lastDetectionDay", today, clearErrorState=False)

    # --------------------------------------------------------
    # Device factory
    # --------------------------------------------------------

    def getDeviceFactoryUiValues(self, devIdList):
        """Fill the camera dialog from the devices it already holds.

        Since 1.26.2 the detection boxes show the detections the camera already
        has, and the hold shows the devices' own hold when they share one. Before,
        the boxes kept their defaults (People and Vehicles ticked), so reopening a
        doorbell's dialog and closing it again made Person and Vehicle devices
        nobody asked for, which then sat in error."""
        values, errors = indigo.Dict(), indigo.Dict()
        devices = [indigo.devices.get(d) for d in devIdList]
        devices = [d for d in devices if d is not None]
        if not devices:
            return (values, errors)             # a new camera: the dialog's defaults
        for dev in devices:
            if dev.pluginProps.get("address"):
                values["address"] = dev.pluginProps["address"]
                values["channel"] = dev.pluginProps.get("channel", "")
                values["cameraName"] = dev.name.rsplit(" ", 1)[0]
                break
        classes = {dev.pluginProps.get("detectionClass", "person") for dev in devices}
        for klass in CLASS_LABELS:
            values[f"want_{klass}"] = klass in classes
        values["holdOverride"] = self._shared_hold(devices)
        return (values, errors)

    @staticmethod
    def _shared_hold(devices):
        """The hold override every one of these devices has, or "" when they
        differ (or none is set). What the camera dialog shows, and what it
        compares the dialog's hold with to tell whether it was changed."""
        holds = {str(dev.pluginProps.get("holdOverride", "") or "").strip()
                 for dev in devices}
        return holds.pop() if len(holds) == 1 else ""

    def checkCamera(self, valuesDict, *args):
        """Ask the camera what it can do, and tick the boxes for you.

        Signature is deliberately tolerant: Indigo passes a device ConfigUI button
        (valuesDict, typeId, devId) and a device-factory one (valuesDict, devIdList),
        and a mismatch here is a TypeError inside a dialog the user cannot then use.

        Runs inline rather than threaded, unusually — a dialog cannot show a result
        it has not waited for. That is only safe because capabilities() fetches each
        document once and caps its timeouts: measured 0.24s on a live camera and
        4.0s on an address with nothing at it, against Indigo's ~30s limit.
        """
        address = (valuesDict.get("address") or "").strip()
        if not address:
            valuesDict["capabilitySummary"] = "Enter the camera's address first."
            return valuesDict
        if not self._have_credentials():
            # Never ask a camera with a blank login (1.26.2).
            valuesDict["capabilitySummary"] = ("No camera username or password yet. "
                                               "Fill them in under Configure first.")
            self.logger.warning(f"{address} was not checked, because there is no camera "
                                f"username or password. {NO_CREDENTIALS_ADVICE}.")
            return valuesDict

        channel_ok, channel = parse_channel(valuesDict.get("channel", ""))
        if not channel_ok:
            valuesDict["capabilitySummary"] = f"Channel must be blank or 1 to {MAX_CHANNEL}."
            return valuesDict
        caps = dahua_probe.capabilities(address, self.cam_user, self.cam_pass,
                                        channel_index=None if channel is None else channel - 1)
        valuesDict["capabilitySummary"] = dahua_probe.summarise(caps)

        # Tick what works, and leave what does not — but never silently UNTICK
        # something the user chose on purpose, because a camera can gain a
        # capability later and they may be setting it up ahead of time.
        for klass, (verdict, _) in caps.items():
            if verdict == dahua_probe.CAPABLE:
                valuesDict[f"want_{klass}"] = True

        for klass, (verdict, reason) in sorted(caps.items()):
            self.logger.info(f"{address} {CLASS_LABELS.get(klass, klass)}: {reason}")
        return valuesDict

    def validateDeviceFactoryUi(self, valuesDict, devIdList):
        errors = indigo.Dict()
        if not valuesDict.get("address", "").strip():
            errors["address"] = "Enter the camera's IP address or hostname."
        if not valuesDict.get("cameraName", "").strip():
            errors["cameraName"] = "Give the camera a name, e.g. Drive."
        channel_ok, channel = parse_channel(valuesDict.get("channel", ""))
        if not channel_ok:
            errors["channel"] = (f"Enter the NVR channel, 1 to {MAX_CHANNEL}, or leave it "
                                 f"blank for a camera.")
        if not self._hold_override_ok(valuesDict.get("holdOverride", "")):
            errors["holdOverride"] = HOLD_OVERRIDE_ERROR
        address = valuesDict.get("address", "").strip()
        if address and "address" not in errors and channel_ok:
            wanted = [k for k in CLASS_LABELS
                      if valuesDict.get(f"want_{k}", k in DEFAULT_CLASSES)]
            # The camera's existing devices take a changed address and channel too
            # (1.26.2), ticked or not, so their detections must be free as well.
            existing = {indigo.devices[d].pluginProps.get("detectionClass", "person")
                        for d in devIdList if d in indigo.devices}
            wanted += [k for k in sorted(existing) if k not in wanted]
            taken = [self._route_owner(address, k, exclude_ids=tuple(devIdList),
                                       channel=channel)
                     for k in wanted]
            taken = [d for d in taken if d is not None]
            if taken:
                names = ", ".join(d.name for d in taken)
                errors["address"] = (f"This camera is already set up as {names}. "
                                     f"Untick that detection, or delete the existing device.")
        return (not bool(errors), valuesDict, errors)

    def closedDeviceFactoryUi(self, valuesDict, userCancelled, devIdList):
        if userCancelled:
            return
        address = dahua_probe.ascii_only(valuesDict.get("address", "")).strip()
        name    = dahua_probe.ascii_only(valuesDict.get("cameraName", "")).strip()
        hold    = dahua_probe.ascii_only(valuesDict.get("holdOverride", "")).strip()
        _ok, channel = parse_channel(valuesDict.get("channel", ""))
        channel_prop = "" if channel is None else str(channel)

        # The capability summary is a DISPLAY field. It must not travel any further:
        # Indigo persists the factory's dialog values, and a runtime string reaching
        # its XML layer is how device creation failed with
        # "illegal character in XML tag name or value", naming neither field nor
        # character. Clearing it also means the next dialog starts blank rather than
        # showing a verdict for the previous camera.
        valuesDict["capabilitySummary"] = ""

        devices = [indigo.devices[d] for d in devIdList if d in indigo.devices]
        existing = {dev.pluginProps.get("detectionClass") for dev in devices}
        wanted = [k for k in CLASS_LABELS
                  if valuesDict.get(f"want_{k}", k in DEFAULT_CLASSES)]
        self._apply_group_settings(devices, address, channel_prop, hold)
        for dev in devices:
            klass = dev.pluginProps.get("detectionClass")
            if klass not in wanted:
                self.logger.info(f"{dev.name} has been kept. Unticking a detection in "
                                 f"the camera dialog does not delete its device; delete "
                                 f"it in Indigo if it is not wanted.")
        for klass in wanted:
            label = CLASS_LABELS[klass]
            if klass in existing:
                continue
            try:
                dev = indigo.device.create(
                    indigo.kProtocol.Plugin,
                    name=f"{name} {label}",
                    deviceTypeId=DEVICE_TYPE,
                    props={"address": address, "detectionClass": klass,
                           "holdOverride": hold, "channel": channel_prop,
                           "SupportsOnState": True, "SupportsSensorValue": False})
                dev.model   = MODEL_NAME
                dev.subType = label
                dev.replaceOnServer()
                self.logger.info(f"Created {dev.name} for {address}")
            except Exception:
                self.logger.exception(f"could not create the {label} device for {address}")

    def _apply_group_settings(self, devices, address, channel_prop, hold):
        """Pass the camera dialog's address, channel and hold to the camera's
        existing devices (1.26.2).

        The dialog shows these and accepted a change without a word, but only
        newly made devices ever took it. Now a device whose own value differs is
        updated, when the dialog's value was changed. A new address or channel
        restarts the device, as an edit in its own dialog does. Address, channel and hold are each passed on only when
        changed in the dialog (1.26.3), judged against what the dialog was
        filled with (the hold against _shared_hold), so a device given its own
        value in its own settings keeps it."""
        if not devices:
            return
        shared_hold = self._shared_hold(devices)
        # Judged like the hold (1.26.3): against what the dialog was filled with
        # (the first device with an address, as getDeviceFactoryUiValues does),
        # so saving it unchanged leaves devices that have drifted apart alone.
        shown_address, shown_channel = "", ""
        for dev in devices:
            if dev.pluginProps.get("address"):
                shown_address = dahua_probe.ascii_only(
                    str(dev.pluginProps.get("address") or "")).strip()
                shown_channel = _canonical_channel(dev.pluginProps.get("channel", ""))
                break
        address_changed = bool(address) and address != shown_address
        # Both sides in parse_channel's form, so a stored "01" or " 2" is not
        # read as a change on an unchanged save.
        channel_changed = channel_prop != shown_channel
        for dev in devices:
            try:
                props = dict(dev.pluginProps)
                changed = []
                if (address_changed
                        and str(props.get("address", "") or "").strip() != address):
                    props["address"] = address
                    changed.append("address")
                if (channel_changed
                        and _canonical_channel(props.get("channel", "")) != channel_prop):
                    props["channel"] = channel_prop
                    changed.append("channel")
                if (hold != shared_hold
                        and str(props.get("holdOverride", "") or "").strip() != hold):
                    props["holdOverride"] = hold
                    changed.append("hold")
                if not changed:
                    continue
                dev.replacePluginPropsOnServer(props)
                timer = self._timers.get(dev.id)
                if "hold" in changed and timer is not None:
                    timer.hold_seconds = self._hold_from_override(hold, dev.name)
                what = (changed[0] if len(changed) == 1
                        else ", ".join(changed[:-1]) + " and " + changed[-1])
                self.logger.info(f"{dev.name}: the {what} from the camera dialog "
                                 f"{'has' if len(changed) == 1 else 'have'} been applied.")
            except Exception:
                self.logger.exception(f"could not apply the camera dialog's settings "
                                      f"to {dev.name}")

    # --------------------------------------------------------
    # Probing
    # --------------------------------------------------------

    def _banner_extras(self):
        creds = "IndigoSecrets" if DAHUA_USER else ("PluginConfig" if self.cam_user else "NOT SET")
        return [
            ("Credentials:", creds),
            ("Hold:",        f"{self.hold_seconds}s"),
            ("Max on:",      f"{self.max_on_seconds // 60} min" if self.max_on_seconds
                             else "no limit"),
            ("Cameras:",     str(len(self._by_camera))),
        ]

    def _probe_address(self, address):
        """Probe a Camera's work, on its own thread (1.26.2). Asks every question
        the plugin knows (people, vehicles, tripwire, intrusion, doorbell) through
        capabilities(), since there is no device to say which one matters, and
        logs the answers. The firmware is asked for only when the camera answered.
        Returns the verdicts by class.

        Wraps the whole body: probe calls already swallow network errors, so
        anything reaching the except is a genuine surprise worth a stack trace."""
        try:
            caps = dahua_probe.capabilities(address, self.cam_user, self.cam_pass,
                                            timeout=dahua_probe.HTTP_TIMEOUT)
            if all(verdict == dahua_probe.UNREACHABLE for verdict, _ in caps.values()):
                reason = next(iter(caps.values()))[1]
                self.logger.error(dahua_probe.describe(dahua_probe.UNREACHABLE, reason,
                                                       address))
                return caps
            fw = dahua_probe.firmware(address, self.cam_user, self.cam_pass)
            where = f"{address} (firmware {fw})" if fw else address
            self.logger.info(f"{where} reports: {dahua_probe.summarise(caps)}")
            for klass in CLASS_LABELS:
                if klass in caps:
                    self.logger.info(f"{address} {CLASS_LABELS[klass]}: {caps[klass][1]}")
            return caps
        except Exception:
            self.logger.exception(f"probing {address} failed unexpectedly")
            return {}

    def _probe_device(self, address, name, klass, channel):
        """Ask one device's own question, as its start-up check does (1.26.2):
        an IVS rule for a tripwire, the device type for a doorbell, an NVR
        channel's own settings. Logs one line and returns the verdict. Before,
        Test Connection asked every address the Smart Motion question on the
        first channel, and warned "unsupported" about working doorbells."""
        try:
            verdict, reason = self._verdict_for(address, klass, channel)
            line = f"{name}: {dahua_probe.describe(verdict, reason, address)}"
            if verdict == dahua_probe.CAPABLE:
                self.logger.info(line)
            elif verdict == dahua_probe.UNREACHABLE:
                self.logger.error(line)
            else:
                self.logger.warning(line)
            return verdict
        except Exception:
            self.logger.exception(f"probing {name} failed unexpectedly")
            return dahua_probe.UNREACHABLE

    # --------------------------------------------------------
    # Menu handlers
    # --------------------------------------------------------

    def showPluginInfo(self, valuesDict=None, typeId=None):
        if log_startup_banner:
            log_startup_banner(self.pluginId, self.pluginDisplayName, self.pluginVersion,
                               extras=self._banner_extras())
        else:
            indigo.server.log(f"{self.pluginDisplayName} v{self.pluginVersion}")

    def probeCamera(self, valuesDict=None, typeId=None):
        """Probe a single camera by address, entered in the menu item's dialog.

        A permanent diagnostic: it answers 'what can this camera do' without
        needing a device, which is exactly the question asked when a camera is
        swapped or its firmware updated.

        THREADED since 1.26.2, like Test All Cameras: up to five requests at eight
        seconds each could pass Indigo's 30-second limit on a callback. Refuses to
        run with no username or password, rather than send a blank login.
        """
        if log_startup_banner:
            log_startup_banner(self.pluginId, self.pluginDisplayName, self.pluginVersion,
                               extras=self._banner_extras())
        try:
            address = (valuesDict or {}).get("address", "").strip()
        except Exception:
            self.logger.exception("could not read the address from the dialog")
            return False
        if not address:
            self.logger.error("No camera address given.")
            return False
        if not self._have_credentials():
            self.logger.warning(f"{address} was not probed, because there is no camera "
                                f"username or password. {NO_CREDENTIALS_ADVICE}.")
            return False
        threading.Thread(target=self._probe_address, args=(address,), daemon=True,
                         name=f"DahuaProbe-{int(time.time())}").start()
        self.logger.info(f"Probing {address} in the background...")
        return True

    def testConnection(self, valuesDict=None, typeId=None):
        """Check every device this plugin has, each with its own question.

        THREADED, and it has to be. Indigo's UI callbacks have a ~30 second hard
        timeout, after which the client shows "Communication with the plugin timed
        out" and the dialog is left broken. A dozen devices at two or three HTTP
        calls each with an 8s timeout is minutes when cameras are down. Return at
        once, report progress to the event log.

        Since 1.26.2 it asks each device the question its own start-up check asks
        (class and channel), asks each camera for its firmware once, and refuses to
        run with no username or password.
        """
        if log_startup_banner:
            log_startup_banner(self.pluginId, self.pluginDisplayName, self.pluginVersion,
                               extras=self._banner_extras())
        if not self._have_credentials():
            self.logger.warning(f"No camera was tested, because there is no camera "
                                f"username or password. {NO_CREDENTIALS_ADVICE}.")
            return False
        try:
            targets = self._probe_targets()
        except Exception:
            self.logger.exception("could not read the camera list from the devices")
            return False

        if not targets:
            # Say what was NOT checked. A sweep that covered nothing must never read
            # as a sweep that found nothing wrong.
            self.logger.warning(
                "No cameras configured yet, so nothing was tested. Add a camera, or use "
                "'Probe a Camera...' to check one by address.")
            return True

        threading.Thread(target=self._probe_sweep, args=(targets,), daemon=True,
                         name=f"DahuaProbeSweep-{int(time.time())}").start()
        devices = sum(len(v) for v in targets.values())
        self.logger.info(f"Testing {devices} device{'' if devices == 1 else 's'} on "
                         f"{len(targets)} camera{'' if len(targets) == 1 else 's'} in "
                         f"the background...")
        return True

    def _probe_targets(self):
        """{address: [(device name, class, channel)]} for every device of this
        plugin with an address. A device whose channel setting is not valid is
        left out and named, since its own check could not run either."""
        targets = {}
        for dev in indigo.devices.iter("self"):
            address = str(dev.pluginProps.get("address", "") or "").strip()
            if not address:
                continue
            channel_ok, channel = parse_channel(dev.pluginProps.get("channel", ""))
            if not channel_ok:
                self.logger.warning(f"{dev.name} was not tested, because its channel "
                                    f"setting is not valid.")
                continue
            targets.setdefault(address, []).append(
                (dev.name, dev.pluginProps.get("detectionClass", "person"), channel))
        return targets

    def _probe_sweep(self, targets):
        counts = {}
        for address in sorted(targets):
            answered = False
            for name, klass, channel in targets[address]:
                verdict = self._probe_device(address, name, klass, channel)
                counts[verdict] = counts.get(verdict, 0) + 1
                answered = answered or verdict != dahua_probe.UNREACHABLE
            if answered:
                # Once per camera, and only when it answered: asking a camera that
                # is down costs another full timeout for nothing (1.26.2).
                try:
                    fw = dahua_probe.firmware(address, self.cam_user, self.cam_pass)
                    if fw:
                        self.logger.info(f"{address}: firmware {fw}")
                except Exception:
                    self.logger.exception(f"reading the firmware of {address} failed")
        self.logger.info("Probe complete: " +
                         ", ".join(f"{n} {v}" for v, n in sorted(counts.items())))
