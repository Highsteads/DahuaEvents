#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    test_dh2_fixes.py
# Description: 1.26.2, then 1.26.3 (DH3 tests at the end) (deep review 07-12-2026, batch DH2). Held 1.26.1 for one
#              fault and carried its audit's items, plus the DH2 findings:
#                - a "could not tell" device is asked again once per camera
#                  worker, not at every five-minute "connected" (the hold)
#                - a stream is healthy only when it kept carrying data; a healthy
#                  stream says CONNECTED once more; one UTF-8 decoder per stream
#                  (carry 1, F147)
#                - a camera that keeps dropping is one outage (carry 2)
#                - no worker for a camera with no running device (carry 3)
#                - _settle_gen, _unsettled and _rechecked are changed under a lock
#                  (carry 4)
#                - Test All Cameras, Probe a Camera and Check This Camera refuse a
#                  blank login (carry 5)
#                - a replaced or stopped worker is not joined on the callback
#                  thread, and shutdown joins them together (F126, F137)
#                - Probe a Camera runs in the background, skips the firmware when
#                  the camera did not answer, and fetch() waits for its turn no
#                  longer than its timeout (F127, F131)
#                - Test All Cameras asks each device its own question (F130)
#                - the camera dialog shows a camera's detections and hold, and
#                  passes changes to its devices (F119)
#                - a start clears yesterday's count (F123)
#                - a bad hold override is refused in both dialogs (F139)
#                - unused log() and _lvl() are gone (F140)
#                - the sensor actions (F142)
#              No camera and no network.
# Author:      CliveS & Claude Opus 5.5
# Date:        07-12-2026
# Version:     1.0

import logging
import threading
import time
import types
from datetime import datetime, timedelta

import pytest

import dahua_probe
import dahua_stream
import dahua_worker
import plugin as plugin_module
from test_stuck_on import FakeDevice, FakeDevices, _register
from test_worker import FakeResponse, WorkerHarness
from test_worker_recovery import DeadWorker, RecordingWorker, _record_waits

ADDRESS = "192.0.2.60"
OTHER = "192.0.2.61"
EVENT = b"Code=SmartMotionHuman;action=Start;index=0\r\n"


class Device(FakeDevice):
    """FakeDevice that can also take new props, as Indigo devices can."""

    def __init__(self, *a, channel="", **k):
        super().__init__(*a, **k)
        self.pluginProps["channel"] = channel
        self.replaced = []

    def replacePluginPropsOnServer(self, props):
        self.replaced.append(dict(props))
        self.pluginProps = dict(props)


def _plugin(*devices, user="viewer", password="made-up"):
    p = plugin_module.Plugin(plugin_module.PLUGIN_ID, "DahuaEvents", "1.26.3",
                             {"holdSeconds": "20", "maxDetectionMinutes": "10",
                              "dahuaUser": user, "dahuaPass": password})
    _register(p, *devices)
    return p


def _errors(p):
    return p.event_log.at_least(logging.ERROR)


def _warnings(p):
    return [m for m in p.event_log.at_least(logging.WARNING)
            if m not in p.event_log.at_least(logging.ERROR)]


class SyncThread:
    """threading.Thread that runs its target at start(), so a background job
    can be checked without waiting for it."""

    started = []

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None):
        self.target, self.args, self.kwargs, self.name = target, args, kwargs or {}, name

    def start(self):
        SyncThread.started.append(self)
        self.target(*self.args, **self.kwargs)


class HeldThread(SyncThread):
    """threading.Thread that only records that it was started."""

    def start(self):
        SyncThread.started.append(self)


@pytest.fixture(autouse=True)
def _no_banner(monkeypatch):
    """The menu items print the plugin banner first, which reads the Indigo
    server's version; the stand-in has none and these tests are not about it."""
    monkeypatch.setattr(plugin_module, "log_startup_banner", None)


@pytest.fixture
def sync_threads(monkeypatch):
    SyncThread.started = []
    monkeypatch.setattr(plugin_module.threading, "Thread", SyncThread)
    return SyncThread.started


# ============================================================ the hold: one re-check per connection

def _settling_plugin(verdict=dahua_probe.UNREACHABLE):
    """A plugin whose settles run the real _settle_device at once, on this
    thread, against a stubbed _verdict_for that always gives `verdict`."""
    dev = FakeDevice(1, "Gate Person", address=ADDRESS)
    p = _plugin(dev)
    calls = []

    def verdict_for(*args):
        calls.append(args)
        return verdict, "no answer on port 80"

    p._verdict_for = verdict_for

    def start_settle(dev_id, address, klass, channel=None):
        gen = p._bump_settle_gen(dev_id)
        p._settle_device(dev_id, address, klass, channel, gen=gen)

    p._start_settle = start_settle
    p._worker_gen[ADDRESS] = 2
    return p, dev, calls


def _connected(p, gen=2, times=1):
    for _ in range(times):
        p._statuses.put((ADDRESS, "connected", "", gen))
        p._drain_statuses()


def test_a_check_that_keeps_failing_is_asked_again_once_per_connection():
    """1.26.1 asked again at every five-minute re-affirm: an ERROR and a flip to
    Reconnecting every five minutes for as long as the stream stayed up."""
    p, dev, calls = _settling_plugin()
    p._start_settle(1, ADDRESS, "person")            # the start-up check
    assert len(calls) == 1
    _connected(p, times=6)                            # the open, then re-affirms
    assert len(calls) == 2, calls                     # one re-check, no more
    assert len(_errors(p)) == 2, _errors(p)
    assert dev.states["streamState"] == "connected"


def test_a_new_worker_asks_once_more():
    p, _dev, calls = _settling_plugin()
    p._start_settle(1, ADDRESS, "person")
    _connected(p, times=3)
    p._worker_gen[ADDRESS] = 3                        # replaced: a new connection
    _connected(p, gen=3, times=3)
    assert len(calls) == 3, calls


def test_a_check_still_running_at_the_first_connect_is_caught_next_time():
    p, _dev, calls = _settling_plugin()
    _connected(p)                                     # nothing pending yet
    p._start_settle(1, ADDRESS, "person")             # then the start-up check fails
    _connected(p, times=4)
    assert len(calls) == 2, calls


def test_a_device_restart_may_be_asked_again():
    p, dev, calls = _settling_plugin()
    p._start_settle(1, ADDRESS, "person")
    _connected(p, times=2)
    with p._settle_lock:
        p._rechecked.pop(1, None)                     # what deviceStartComm does
    p._start_settle(1, ADDRESS, "person")
    _connected(p, times=2)
    assert len(calls) == 4, calls


def test_device_start_forgets_the_recheck(monkeypatch):
    dev = FakeDevice(1, "Gate Person", address=ADDRESS)
    dev.pluginProps["SupportsOnState"] = True
    p = _plugin()
    plugin_module.indigo.devices = FakeDevices({1: dev})
    p._start_settle = lambda *a, **k: None
    p._ensure_worker = lambda address: None
    p._rechecked[1] = 2
    p.deviceStartComm(dev)
    assert 1 not in p._rechecked


# ============================================================ carry 1, F147: the worker

def test_a_stream_that_sent_nothing_is_never_healthy():
    w = dahua_worker.CameraWorker("192.0.2.1", "u", "p", None, threading.Event())
    now = time.monotonic()
    w._connected_at = now - 100
    w._last_data_at = None
    assert not w._was_healthy(), "connected for 100 s, but it never sent anything"
    w._last_data_at = w._connected_at + 5
    assert not w._was_healthy()
    w._last_data_at = w._connected_at + dahua_worker.HEALTHY_RUN
    assert w._was_healthy()


def test_a_silent_stream_still_backs_off(monkeypatch):
    """Accepts the connection, then sends nothing. Before 1.26.2 it was dropped
    after READ_TIMEOUT, counted as healthy, and asked again every 21 s."""
    monkeypatch.setattr(dahua_worker, "JITTER", (1.0, 1.0))
    monkeypatch.setattr(dahua_worker, "READ_TIMEOUT", 0.05)
    monkeypatch.setattr(dahua_worker, "SELECT_TICK", 0.01)
    monkeypatch.setattr(dahua_worker, "HEALTHY_RUN", 0)
    responses = [FakeResponse([], then=None) for _ in range(5)]
    with WorkerHarness(responses=responses) as h:
        waits = _record_waits(h, stop_after=5)
        h.worker.start()
        h.worker.join(timeout=5)
    assert waits == [1, 2, 4, 8, 16], waits


def test_a_healthy_stream_says_connected_once_more(monkeypatch):
    monkeypatch.setattr(dahua_worker, "HEALTHY_RUN", 0)
    with WorkerHarness(responses=[FakeResponse([EVENT, EVENT, EVENT], then="raise")]) as h:
        _record_waits(h, stop_after=1)
        h.worker.start()
        h.worker.join(timeout=5)
    said = [s for s, _ in h.statuses]
    first_drop = said.index(dahua_worker.RECONNECTING)
    assert said[:first_drop].count(dahua_worker.CONNECTED) == 2, said


def test_a_character_split_across_two_reads_is_kept(monkeypatch):
    fed = []

    class Recorder(dahua_stream.StreamParser):
        def feed(self, text):
            fed.append(text)
            return super().feed(text)

    monkeypatch.setattr(dahua_worker, "StreamParser", Recorder)
    line = "Code=SmartMotionHuman;action=Start;index=0;data={\"Name\":\"Café\"}\r\n"
    raw = line.encode("utf-8")
    cut = raw.index(b"\xc3") + 1                       # between the two bytes of e-acute
    with WorkerHarness(responses=[FakeResponse([raw[:cut], raw[cut:]], then="raise")]) as h:
        _record_waits(h, stop_after=1)
        h.worker.start()
        h.worker.join(timeout=5)
    assert "Café" in "".join(fed), fed
    assert "�" not in "".join(fed)


def test_the_healthy_clock_is_monotonic_and_needs_data():
    w = dahua_worker.CameraWorker("192.0.2.1", "u", "p", None, threading.Event())
    w._connected_at = time.monotonic() - dahua_worker.HEALTHY_RUN - 1
    w._last_data_at = time.monotonic()
    assert w._was_healthy()


# ============================================================ carry 2: a flapping camera is one outage

def _status(p, status, detail=""):
    p._statuses.put((ADDRESS, status, detail))
    p._drain_statuses()


def test_a_camera_that_keeps_dropping_is_one_outage():
    p = _plugin(FakeDevice(1, "Gate Person", address=ADDRESS))
    _status(p, dahua_worker.RECONNECTING, "the camera closed the connection")
    for _ in range(6):                                # connects, drops at once
        _status(p, "connected")
        _status(p, dahua_worker.RECONNECTING, "the camera closed the connection")
    warnings = [m for m in _warnings(p) if "event stream" in m]
    back = [m for m in p.event_log.messages if "is back" in m]
    assert len(warnings) == 1, warnings
    assert back == [], back
    _status(p, "connected")                           # the open
    _status(p, "connected")                           # the healthy run
    back = [m for m in p.event_log.messages if "is back" in m]
    assert len(back) == 1, p.event_log.messages


# ============================================================ carry 3: no orphan worker

def test_no_worker_starts_for_a_camera_with_no_device(monkeypatch):
    RecordingWorker.made = []
    monkeypatch.setattr(plugin_module, "CameraWorker", RecordingWorker)
    p = _plugin()
    assert p._ensure_worker(ADDRESS) is False
    assert RecordingWorker.made == []


def test_a_dead_worker_whose_camera_has_gone_is_not_replaced_or_announced(monkeypatch):
    """The drain loop saw the camera's route, then deviceStopComm removed it
    before the new worker started."""
    RecordingWorker.made = []
    monkeypatch.setattr(plugin_module, "CameraWorker", RecordingWorker)
    p = _plugin()
    p._workers[ADDRESS] = DeadWorker()
    p._stops[ADDRESS] = threading.Event()

    class Vanishing(dict):
        def __contains__(self, key):                  # passes the loop's own check
            return True

    p._by_camera = Vanishing()
    p._revive_dead_workers()
    assert RecordingWorker.made == []
    assert not [m for m in _warnings(p) if "new one has been started" in m]


def test_device_stop_removes_the_route_under_the_worker_lock():
    dev = FakeDevice(1, "Gate Person", address=ADDRESS)
    p = _plugin(dev)
    held = []
    p._stop_worker = lambda address: held.append(p._worker_lock._is_owned())
    p.deviceStopComm(dev)
    assert held == [True]


# ============================================================ carry 4: the settle lock

class RecordingLock:
    def __init__(self):
        self._lock = threading.RLock()
        self.entered = 0

    def __enter__(self):
        self._lock.acquire()
        self.entered += 1
        return self

    def __exit__(self, *exc):
        self._lock.release()


def test_settle_bookkeeping_is_changed_under_the_lock():
    p, _dev, _calls = _settling_plugin()
    lock = RecordingLock()
    p._settle_lock = lock
    p._bump_settle_gen(1)
    assert lock.entered == 1
    p._start_settle(1, ADDRESS, "person")            # bump + the verdict's _unsettled
    assert lock.entered >= 3
    before = lock.entered
    _connected(p)
    assert lock.entered > before


def test_settle_generations_are_unique_across_threads():
    p = _plugin()
    seen, seen_lock = [], threading.Lock()

    def bump():
        mine = [p._bump_settle_gen(1) for _ in range(500)]
        with seen_lock:
            seen.extend(mine)

    threads = [threading.Thread(target=bump) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(seen) == len(set(seen)) == 4000


# ============================================================ carry 5: no blank login

@pytest.fixture
def no_fetch(monkeypatch):
    sent = []
    monkeypatch.setattr(dahua_probe, "fetch", lambda *a, **k: sent.append(a))
    return sent


def test_test_all_cameras_refuses_a_blank_login(no_fetch, sync_threads):
    p = _plugin(FakeDevice(1, "Gate Person", address=ADDRESS), user="", password="")
    assert p.testConnection() is False
    assert no_fetch == []
    assert any("no camera username or password" in m for m in _warnings(p))


def test_probe_a_camera_refuses_a_blank_login(no_fetch, sync_threads):
    p = _plugin(user="viewer", password="")
    assert p.probeCamera({"address": ADDRESS}) is False
    assert no_fetch == []
    assert any("no camera username or password" in m for m in _warnings(p))


def test_check_this_camera_refuses_a_blank_login(no_fetch):
    p = _plugin(user="", password="secret-made-up")
    values = p.checkCamera({"address": ADDRESS, "channel": ""}, [])
    assert no_fetch == []
    assert "username or password" in values["capabilitySummary"]
    assert "secret-made-up" not in " ".join(p.event_log.messages)


# ============================================================ F126 / F137: no join on the callback thread

class JoinWatcher:
    def __init__(self, codes=()):
        self.codes = set(codes)
        self.name = "watcher"
        self.joined = []
        self.stopped = False

    def is_alive(self):
        return True

    def stop(self):
        self.stopped = True

    def join(self, timeout=None):
        self.joined.append(timeout)


def test_stopping_a_camera_signals_its_worker_and_does_not_wait():
    p = _plugin()
    worker = JoinWatcher()
    p._workers[ADDRESS] = worker
    p._stops[ADDRESS] = stop = threading.Event()
    p._stop_worker(ADDRESS)
    assert worker.stopped and stop.is_set()
    assert worker.joined == []
    assert worker in p._stopping


def test_replacing_a_worker_does_not_wait_for_the_old_one(monkeypatch):
    RecordingWorker.made = []
    monkeypatch.setattr(plugin_module, "CameraWorker", RecordingWorker)
    p = _plugin(FakeDevice(1, "Gate Person", address=ADDRESS))
    old = JoinWatcher(codes={"SomethingElse"})
    p._workers[ADDRESS] = old
    p._stops[ADDRESS] = threading.Event()
    assert p._ensure_worker(ADDRESS) is True
    assert old.stopped and old.joined == []
    assert len(RecordingWorker.made) == 1


def test_shutdown_waits_for_every_stopped_worker_against_one_deadline():
    p = _plugin()
    stopped = [JoinWatcher() for _ in range(3)]
    for i, w in enumerate(stopped):
        p._workers[f"192.0.2.{70 + i}"] = w
        p._stop_worker(f"192.0.2.{70 + i}")
    running = JoinWatcher()
    p._workers[ADDRESS] = running
    p._stops[ADDRESS] = threading.Event()
    p.shutdown()
    for w in stopped + [running]:
        assert len(w.joined) == 1
        assert w.joined[0] <= plugin_module.SHUTDOWN_BUDGET
    assert p._stopping == []


# ============================================================ F127 / F131: Probe a Camera

def test_probe_a_camera_runs_in_the_background(monkeypatch):
    SyncThread.started = []
    monkeypatch.setattr(plugin_module.threading, "Thread", HeldThread)
    asked = []
    monkeypatch.setattr(dahua_probe, "capabilities", lambda *a, **k: asked.append(a))
    p = _plugin()
    assert p.probeCamera({"address": ADDRESS}) is True
    assert asked == [], "the camera was asked on the callback thread"
    assert len(SyncThread.started) == 1
    assert SyncThread.started[0].target == p._probe_address


def test_probe_a_camera_skips_the_firmware_when_the_camera_did_not_answer(monkeypatch):
    classes = ("person", "vehicle", "crossline", "crossregion", "doorbell")
    monkeypatch.setattr(dahua_probe, "capabilities", lambda *a, **k: {
        k: (dahua_probe.UNREACHABLE, "no answer from the camera") for k in classes})
    monkeypatch.setattr(dahua_probe, "firmware",
                        lambda *a, **k: pytest.fail("asked a camera that is down for its firmware"))
    p = _plugin()
    p._probe_address(ADDRESS)
    errors = _errors(p)
    assert len(errors) == 1 and "UNREACHABLE" in errors[0], errors


def test_probe_a_camera_reports_every_detection(monkeypatch):
    caps = {"person": (dahua_probe.CAPABLE, "people fine"),
            "vehicle": (dahua_probe.CAPABLE, "vehicles fine"),
            "crossline": (dahua_probe.NO_RULE, "no tripwire drawn"),
            "crossregion": (dahua_probe.NO_RULE, "no zone drawn"),
            "doorbell": (dahua_probe.UNSUPPORTED, "not a doorbell")}
    monkeypatch.setattr(dahua_probe, "capabilities", lambda *a, **k: caps)
    monkeypatch.setattr(dahua_probe, "firmware", lambda *a, **k: "2.800.0000000.1.R")
    p = _plugin()
    p._probe_address(ADDRESS)
    text = "\n".join(p.event_log.messages)
    for reason in ("people fine", "no tripwire drawn", "not a doorbell"):
        assert reason in text
    assert "firmware 2.800.0000000.1.R" in text


def test_fetch_waits_for_its_turn_no_longer_than_its_timeout(monkeypatch):
    monkeypatch.setattr(dahua_probe, "make_opener",
                        lambda *a: pytest.fail("sent a request without its turn"))
    turn = dahua_probe._one_at_a_time(ADDRESS, "u", "p")
    turn.acquire()                                    # another request holds the turn
    result = []
    try:
        t = threading.Thread(target=lambda: result.append(
            dahua_probe.fetch(ADDRESS, "/cgi-bin/x.cgi", "u", "p", timeout=0.2)))
        t.start()
        t.join(3)
        assert not t.is_alive(), "fetch waited for its turn without limit"
    finally:
        turn.release()
        t.join(3)
    assert result == [None]


def test_fetch_gives_the_turn_back(monkeypatch):
    class Reply:
        def read(self):
            return b"ok"

    class Opener:
        def open(self, *_a, **_k):
            return Reply()

    monkeypatch.setattr(dahua_probe, "make_opener", lambda *a: Opener())
    turn = dahua_probe._one_at_a_time(ADDRESS, "u", "p")
    assert dahua_probe.fetch(ADDRESS, "/x", "u", "p") == "ok"
    assert turn.acquire(timeout=0.1), "fetch kept the camera's turn"
    turn.release()


# ============================================================ F130: Test All Cameras, per device

def test_test_all_cameras_asks_each_device_its_own_question(monkeypatch, sync_threads):
    bell = Device(1, "Porch Pressed", address=ADDRESS, klass="doorbell")
    nvr = Device(2, "Yard Person", address=OTHER, channel="2")
    p = _plugin(bell, nvr)
    asked, firmware = [], []

    def verdict_for(address, klass, channel=None):
        asked.append((address, klass, channel))
        return dahua_probe.CAPABLE, "fine"

    p._verdict_for = verdict_for
    monkeypatch.setattr(dahua_probe, "firmware",
                        lambda address, *a, **k: firmware.append(address) or "")
    assert p.testConnection() is True
    assert sorted(asked) == [(ADDRESS, "doorbell", None), (OTHER, "person", 2)]
    assert sorted(firmware) == [ADDRESS, OTHER]
    assert not _warnings(p), "a working doorbell was warned about"


def test_test_all_cameras_asks_a_camera_for_its_firmware_once_and_not_when_down(
        monkeypatch, sync_threads):
    a = Device(1, "Gate Person", address=ADDRESS)
    b = Device(2, "Gate Vehicle", address=ADDRESS, klass="vehicle")
    c = Device(3, "Yard Person", address=OTHER)
    p = _plugin(a, b, c)
    p._verdict_for = lambda address, *r: (
        (dahua_probe.UNREACHABLE, "no answer") if address == OTHER
        else (dahua_probe.CAPABLE, "fine"))
    firmware = []
    monkeypatch.setattr(dahua_probe, "firmware",
                        lambda address, *a, **k: firmware.append(address) or "")
    p.testConnection()
    assert firmware == [ADDRESS]


# ============================================================ F119: the camera dialog

@pytest.fixture
def created(monkeypatch):
    made = []
    monkeypatch.setattr(plugin_module.indigo, "device", types.SimpleNamespace(
        create=lambda *a, **k: made.append(k) or pytest.fail("made a device")),
        raising=False)
    return made


def test_the_dialog_shows_the_camera_s_own_detections_and_hold():
    bell = Device(1, "Porch Pressed", address=ADDRESS, klass="doorbell", override="5")
    p = _plugin(bell)
    values, _errors = p.getDeviceFactoryUiValues([1])
    assert values["want_doorbell"] is True
    assert values["want_person"] is False and values["want_vehicle"] is False
    assert values["holdOverride"] == "5"
    assert values["address"] == ADDRESS and values["cameraName"] == "Porch"


def test_closing_a_doorbell_s_dialog_unchanged_makes_and_changes_nothing(created):
    bell = Device(1, "Porch Pressed", address=ADDRESS, klass="doorbell", override="5")
    p = _plugin(bell)
    values, _e = p.getDeviceFactoryUiValues([1])
    p.closedDeviceFactoryUi(dict(values), False, [1])
    assert created == []
    assert bell.replaced == []


def test_a_new_address_reaches_the_camera_s_devices(created):
    a = Device(1, "Gate Person", address=ADDRESS)
    b = Device(2, "Gate Vehicle", address=ADDRESS, klass="vehicle")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    values = dict(values, address=OTHER)
    ok, _v, errors = p.validateDeviceFactoryUi(values, [1, 2])
    assert ok, errors
    p.closedDeviceFactoryUi(values, False, [1, 2])
    assert a.pluginProps["address"] == OTHER and b.pluginProps["address"] == OTHER
    assert created == []


def test_a_new_hold_reaches_the_devices_and_their_timers(created):
    a = Device(1, "Gate Person", address=ADDRESS, override="5")
    b = Device(2, "Gate Vehicle", address=ADDRESS, klass="vehicle", override="5")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    p.closedDeviceFactoryUi(dict(values, holdOverride="9"), False, [1, 2])
    assert a.pluginProps["holdOverride"] == "9" and b.pluginProps["holdOverride"] == "9"
    assert p._timers[1].hold_seconds == 9 and p._timers[2].hold_seconds == 9


def test_a_device_s_own_hold_is_kept_when_the_dialog_hold_is_not_changed(created):
    a = Device(1, "Gate Person", address=ADDRESS, override="")
    b = Device(2, "Gate Vehicle", address=ADDRESS, klass="vehicle", override="7")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    assert values["holdOverride"] == ""                   # they differ
    p.closedDeviceFactoryUi(dict(values), False, [1, 2])
    assert b.pluginProps["holdOverride"] == "7"
    assert a.replaced == [] and b.replaced == []


def test_a_new_address_already_taken_for_an_unticked_detection_is_refused():
    a = Device(1, "Gate Person", address=ADDRESS)
    b = Device(2, "Gate Vehicle", address=ADDRESS, klass="vehicle")
    yard = Device(3, "Yard Vehicle", address=OTHER, klass="vehicle")
    p = _plugin(a, b, yard)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    values = dict(values, address=OTHER, want_vehicle=False)
    ok, _v, errors = p.validateDeviceFactoryUi(values, [1, 2])
    assert not ok and "Yard Vehicle" in errors["address"]


# ============================================================ F139: the hold override is checked

@pytest.mark.parametrize("raw, ok", [
    ("", True), ("0", True), ("15", True), (" 20 ", True),
    ("30s", False), ("20.5", False), ("-1", False), ("abc", False),
])
def test_both_dialogs_check_the_hold_override(raw, ok):
    p = _plugin()
    plugin_module.indigo.devices = FakeDevices({})
    good, _v, errors = p.validateDeviceConfigUi(
        {"address": ADDRESS, "detectionClass": "person", "channel": "", "holdOverride": raw},
        "dahuaDetection", 99)
    assert ("holdOverride" not in errors) is ok, errors
    good, _v, errors = p.validateDeviceFactoryUi(
        {"address": ADDRESS, "cameraName": "Gate", "channel": "", "holdOverride": raw}, [])
    assert ("holdOverride" not in errors) is ok, errors


# ============================================================ F123: yesterday's count

@pytest.mark.parametrize("day, count, expected", [
    ((datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"), 4, 0),
    (datetime.now().strftime("%Y-%m-%d"), 4, 4),
    ("", 0, 0),
])
def test_a_start_clears_an_earlier_day_s_count(day, count, expected):
    dev = FakeDevice(1, "Gate Person", address=ADDRESS)
    dev.pluginProps["SupportsOnState"] = True
    dev.states.update({"lastDetectionDay": day, "detectionsToday": count})
    p = _plugin()
    plugin_module.indigo.devices = FakeDevices({1: dev})
    p._start_settle = lambda *a, **k: None
    p._ensure_worker = lambda address: None
    dev.calls.clear()
    p.deviceStartComm(dev)
    assert dev.states["detectionsToday"] == expected
    wrote = ("updateStateOnServer", "detectionsToday") in dev.calls
    assert wrote is (count != expected)


# ============================================================ F140: dead code

def test_the_unused_log_helpers_are_gone():
    assert not hasattr(plugin_module, "log")
    assert not hasattr(plugin_module, "_lvl")


# ============================================================ F142: the sensor actions

def _action(name):
    return types.SimpleNamespace(sensorAction=getattr(plugin_module.indigo.kSensorAction, name))


def test_a_status_request_starts_one_check_on_the_device_s_channel():
    dev = Device(1, "Yard Person", address=ADDRESS, channel="3")
    p = _plugin(dev)
    settles = []
    p._start_settle = lambda *a, **k: settles.append(a)
    p.actionControlSensor(_action("RequestStatus"), dev)
    assert settles == [(1, ADDRESS, "person", 3)]


@pytest.mark.parametrize("name", ["TurnOn", "TurnOff", "Toggle"])
def test_switching_by_hand_writes_nothing_and_warns_once(name):
    dev = FakeDevice(1, "Gate Person", address=ADDRESS)
    p = _plugin(dev)
    p._start_settle = lambda *a, **k: pytest.fail("a switch started a check")
    dev.calls.clear()
    p.actionControlSensor(_action(name), dev)
    assert dev.calls == []
    warnings = _warnings(p)
    assert len(warnings) == 1 and "read-only" in warnings[0], warnings


# ============================================================ 1.26.3 (DH3)

def test_saving_the_camera_dialog_unchanged_leaves_a_drifted_group_alone(created):
    a = Device(1, "Gate Person", address=ADDRESS, channel="1")
    b = Device(2, "Gate Vehicle", address=OTHER, klass="vehicle", channel="3")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    p.closedDeviceFactoryUi(dict(values), False, [1, 2])
    assert a.replaced == [] and b.replaced == []
    assert b.pluginProps["address"] == OTHER and b.pluginProps["channel"] == "3"


@pytest.mark.parametrize("stored", ["01", " 1", "1 "])
def test_an_unchanged_save_reads_a_stored_channel_in_any_form(created, stored):
    # 1.26.3 audit: a first device storing "01" made an unchanged save look like
    # a channel change and moved the drifted device onto channel 1.
    a = Device(1, "Gate Person", address=ADDRESS, channel=stored)
    b = Device(2, "Gate Vehicle", address=OTHER, klass="vehicle", channel="3")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    p.closedDeviceFactoryUi(dict(values), False, [1, 2])
    assert b.replaced == []
    assert b.pluginProps["channel"] == "3"


def test_a_real_address_change_still_reaches_a_drifted_group(created):
    a = Device(1, "Gate Person", address=ADDRESS, channel="1")
    b = Device(2, "Gate Vehicle", address=OTHER, klass="vehicle", channel="3")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    p.closedDeviceFactoryUi(dict(values, address="192.0.2.99"), False, [1, 2])
    assert a.pluginProps["address"] == "192.0.2.99"
    assert b.pluginProps["address"] == "192.0.2.99"
    assert a.pluginProps["channel"] == "1" and b.pluginProps["channel"] == "3"


def test_a_real_channel_change_still_reaches_a_drifted_group(created):
    a = Device(1, "Gate Person", address=ADDRESS, channel="1")
    b = Device(2, "Gate Vehicle", address=OTHER, klass="vehicle", channel="3")
    p = _plugin(a, b)
    values, _e = p.getDeviceFactoryUiValues([1, 2])
    p.closedDeviceFactoryUi(dict(values, channel="5"), False, [1, 2])
    assert a.pluginProps["channel"] == "5" and b.pluginProps["channel"] == "5"
    assert a.pluginProps["address"] == ADDRESS and b.pluginProps["address"] == OTHER


def test_300_reaffirms_in_one_connection_give_one_recheck_per_device():
    p, _dev, calls = _settling_plugin()
    p._start_settle(1, ADDRESS, "person")
    _connected(p, times=300)
    assert len(calls) == 2, calls                     # the start-up check, one re-check


def test_a_drop_and_reconnect_allows_exactly_one_more_recheck():
    p, _dev, calls = _settling_plugin()
    p._start_settle(1, ADDRESS, "person")
    _connected(p, times=50)
    assert len(calls) == 2
    p._statuses.put((ADDRESS, "reconnecting", "the connection failed", 2))
    p._drain_statuses()
    _connected(p, times=300)                          # the same worker, a new connection
    assert len(calls) == 3, calls
    _connected(p, times=50)
    assert len(calls) == 3, calls


def test_a_drop_of_another_camera_does_not_reopen_this_cameras_recheck():
    p, _dev, calls = _settling_plugin()
    p._start_settle(1, ADDRESS, "person")
    _connected(p, times=5)
    p._worker_gen[OTHER] = 7
    p._statuses.put((OTHER, "reconnecting", "x", 7))
    p._drain_statuses()
    _connected(p, times=5)
    assert len(calls) == 2, calls
