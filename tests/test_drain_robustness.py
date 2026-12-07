#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    test_drain_robustness.py
# Description: 1.26.1 (deep review 07-12-2026, batch DH1). The plugin side of the
#              drain loop and the per-device checks:
#                - the loop's failure isolation and StopThread re-raise (F135)
#                - one failed write costs one item, and a failed off-write is
#                  tried again (F121)
#                - a route added mid-loop does not end the batch (F120)
#                - statuses from a replaced worker are dropped (F136)
#                - a lost stream is one warning, an hourly reminder, one line
#                  when it is back (F138)
#                - an old check cannot overwrite a newer one or a stopped
#                  device (F122, F145)
#                - "could not tell" is checked again when the stream connects (F128)
#                - Send Status Request leaves a device that never started alone (F118)
#                - a device stopped mid-detection is switched off (F125)
#              No camera, no network, no threads beyond a settle the test joins.
# Author:      CliveS & Claude Opus 5.5
# Date:        07-12-2026
# Version:     1.0

import logging
import threading
import types
from unittest import mock

import pytest

import dahua_probe
import dahua_worker
import plugin as plugin_module
from dahua_stream import Event
from test_stuck_on import FakeDevice, FakeDevices, _register

ADDRESS = "192.0.2.50"


class BrokenDevice(FakeDevice):
    """A device whose state writes fail, as many times as asked."""

    def __init__(self, *a, fail_times=1, **k):
        super().__init__(*a, **k)
        self.fail_times = fail_times

    def updateStateOnServer(self, key, value, clearErrorState=True):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("write refused")
        super().updateStateOnServer(key, value, clearErrorState)


def _plugin(*devices):
    p = plugin_module.Plugin(plugin_module.PLUGIN_ID, "DahuaEvents", "1.26.1",
                             {"holdSeconds": "20", "maxDetectionMinutes": "10",
                              "dahuaUser": "viewer", "dahuaPass": "made-up"})
    for d in devices:
        d.pluginProps["address"] = ADDRESS
    _register(p, *devices)
    return p


def _warnings(p):
    return p.event_log.at_least(logging.WARNING)


# ------------------------------------------------------------ F135: the loop itself

def test_a_failing_stage_does_not_stop_the_next_tick_expiring_a_hold():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._write_on_off(dev, True)
    p._timers[1].start(100.0)
    p._timers[1].stop(101.0)
    calls = {"n": 0}
    real = p._drain_events

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("one bad tick")
        return None

    p._drain_events = flaky
    with mock.patch.object(plugin_module.time, "monotonic", return_value=200.0):
        p._drain_once()                       # the stage raises; logged, not fatal
        assert dev.states["onOffState"] is True
        p._drain_once()
    assert dev.states["onOffState"] is False, "the hold never expired after one bad tick"
    assert any("event drain failed" in m for m in p.event_log.messages)
    p._drain_events = real


def test_stop_thread_from_a_stage_is_re_raised():
    p = _plugin()

    def stopping():
        raise p.StopThread()

    p._drain_statuses = stopping
    with pytest.raises(p.StopThread):
        p._drain_once()


def test_run_concurrent_thread_returns_when_sleep_raises_stop_thread():
    p = _plugin()

    def sleep(_seconds):
        raise p.StopThread()

    p.sleep = sleep
    p._drain_once = lambda: pytest.fail("drained after the stop")
    p.runConcurrentThread()                   # must return, not raise or loop


# ------------------------------------------------------------ F121: one item, one failure

def test_one_failing_status_does_not_lose_the_next():
    bad = BrokenDevice(1, "Gate Person", fail_times=1)
    good = FakeDevice(2, "Yard Person", address="192.0.2.51")
    p = _plugin(bad)
    _register(p, bad, good)
    p._statuses.put((ADDRESS, "connected", ""))
    p._statuses.put(("192.0.2.51", "connected", ""))
    p._drain_statuses()
    assert good.states.get("streamState") == "connected"


def test_one_failing_event_does_not_lose_the_events_behind_it():
    bad = BrokenDevice(1, "Gate Person", fail_times=5)
    good = FakeDevice(2, "Gate Vehicle", klass="vehicle")
    p = _plugin(bad, good)
    p._events.put((ADDRESS, Event("SmartMotionHuman", "Start", 0)))
    p._events.put((ADDRESS, Event("SmartMotionVehicle", "Start", 0)))
    p._drain_events()
    assert good.states["onOffState"] is True, "an event behind a failing one was lost"


def test_a_failed_off_write_is_tried_again_and_logged_once():
    dev = BrokenDevice(1, "Gate Person", fail_times=0)
    p = _plugin(dev)
    p._write_on_off(dev, True)
    p._timers[1].start(100.0)
    p._timers[1].stop(101.0)
    dev.fail_times = 2
    with mock.patch.object(plugin_module.time, "monotonic", return_value=200.0):
        p._expire_holds()                     # timer goes off, write fails
        p._expire_holds()                     # fails again, not logged again
        assert dev.states["onOffState"] is True
        p._expire_holds()                     # works
    assert dev.states["onOffState"] is False, "a device whose off-write failed stayed on"
    errors = [m for m in p.event_log.at_least(logging.ERROR) if "end of its hold" in m]
    assert len(errors) == 1, errors


def test_an_idle_device_is_not_rewritten_every_tick():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._write_on_off(dev, False)
    dev.calls.clear()
    for _ in range(5):
        p._expire_holds()
    assert dev.calls == []


# ------------------------------------------------------------ F120: routes change mid-loop

def test_a_route_added_during_the_loop_does_not_end_the_batch():
    p = None

    class Adding(FakeDevice):
        def updateStateOnServer(self, key, value, clearErrorState=True):
            p._by_camera[ADDRESS][("person", 9)] = 99      # deviceStartComm elsewhere
            super().updateStateOnServer(key, value, clearErrorState)

    dev = Adding(1, "Gate Person")
    p = _plugin(dev)
    p._statuses.put((ADDRESS, "connected", ""))
    p._drain_statuses()
    assert not p.event_log.at_least(logging.ERROR), p.event_log.messages
    assert dev.states["streamState"] == "connected"


# ------------------------------------------------------------ F136: a replaced worker is dropped

def test_a_replaced_workers_connected_cannot_clear_a_refusal():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._worker_gen[ADDRESS] = 2
    p._statuses.put((ADDRESS, dahua_worker.LOGIN_REFUSED, "refused", 2))
    p._statuses.put((ADDRESS, "connected", "", 1))          # the old worker, late
    p._drain_statuses()
    assert dev.states["streamState"] == "loginRefused"
    assert dev.errorState == "camera refused the login"


def test_a_replaced_workers_drop_still_arms_the_hold():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._worker_gen[ADDRESS] = 2
    p._timers[1].start(100.0)
    p._statuses.put((ADDRESS, dahua_worker.STOPPED, "", 1))
    with mock.patch.object(plugin_module.time, "monotonic", return_value=105.0):
        p._drain_statuses()
    assert p._timers[1].expires_at is not None


def test_the_worker_tags_its_statuses_with_its_generation(monkeypatch):
    made = []

    class Tagging:
        def __init__(self, address, user, password, q, stop, status_cb=None,
                     name=None, codes=None):
            self.status_cb, self.codes = status_cb, set(codes or ())
            made.append(self)

        def start(self):
            pass

    monkeypatch.setattr(plugin_module, "CameraWorker", Tagging)
    p = _plugin(FakeDevice(1, "Gate Person"))
    p._ensure_worker(ADDRESS)
    made[0].status_cb(ADDRESS, "connected", "")
    item = p._statuses.get_nowait()
    assert item == (ADDRESS, "connected", "", p._worker_gen[ADDRESS])


# ------------------------------------------------------------ F138: one warning per outage

def _down(p, n):
    for _ in range(n):
        p._statuses.put((ADDRESS, dahua_worker.RECONNECTING,
                         "the camera could not be reached (Host is down)"))
        p._drain_statuses()


def test_an_outage_is_one_warning_not_one_per_try():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    _down(p, 30)
    warnings = _warnings(p)
    assert len(warnings) == 1, warnings
    assert "lost the camera's event stream" in warnings[0]
    assert "Host is down" in warnings[0]
    assert dev.states["streamState"] == "reconnecting", "the state must still be written"


def test_a_long_outage_is_reminded_with_a_count(monkeypatch):
    p = _plugin(FakeDevice(1, "Gate Person"))
    _down(p, 1)
    monkeypatch.setattr(plugin_module, "DOWN_REMINDER", 0)
    _down(p, 2)
    reminders = [w for w in _warnings(p) if "still down" in w]
    assert reminders and "3 tries" in reminders[-1], reminders


def test_coming_back_is_one_info_line():
    p = _plugin(FakeDevice(1, "Gate Person"))
    _down(p, 5)
    p._statuses.put((ADDRESS, "connected", ""))
    p._drain_statuses()
    p._statuses.put((ADDRESS, "connected", ""))           # the five-minute re-affirm
    p._drain_statuses()
    back = [m for m in p.event_log.messages if "is back" in m]
    assert len(back) == 1, p.event_log.messages


@pytest.mark.parametrize("seconds, words", [
    (10, "under a minute"), (60, "1 minute"), (125, "2 minutes"),
    (3600, "1 hour"), (3900, "1 hour and 5 minutes"), (7260, "2 hours and 1 minute"),
])
def test_how_long(seconds, words):
    assert plugin_module.how_long(seconds) == words


# ------------------------------------------------------------ F122 / F145: settle generations

def test_a_settle_that_is_no_longer_the_latest_writes_nothing():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._settle_gen[1] = 2
    p._verdict_for = lambda *a: (dahua_probe.NO_RULE, "no rule")
    p._settle_device(1, ADDRESS, "person", gen=1)
    assert "streamState" not in dev.states
    assert p._blocked.get(1) is None


def test_a_settle_finishing_after_the_device_stopped_writes_nothing():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    release = threading.Event()

    def slow_verdict(*_a):
        release.wait(5)
        return dahua_probe.UNSUPPORTED, "firmware does not advertise it"

    p._verdict_for = slow_verdict
    p._start_settle(1, ADDRESS, "person")
    p.deviceStopComm(dev)
    release.set()
    for t in threading.enumerate():
        if t.name == "DahuaVerdict-1":
            t.join(5)
    assert "streamState" not in dev.states
    assert dev.errorState == ""
    assert 1 not in p._blocked, "a stopped device's blocked entry came back"


def test_a_start_forgets_the_last_runs_blocked_verdict():
    dev = FakeDevice(1, "Gate Person", address=ADDRESS)
    dev.pluginProps["SupportsOnState"] = True
    p = _plugin()
    plugin_module.indigo.devices = FakeDevices({1: dev})
    p._start_settle = lambda *a, **k: None
    p._ensure_worker = lambda address: None
    p._blocked[1] = ("noRule", "no rule drawn on the camera")
    p.deviceStartComm(dev)
    assert p._blocked[1] is None


# ------------------------------------------------------------ F128: could not tell, then connected

def test_could_not_tell_is_asked_again_when_the_stream_connects():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._verdict_for = lambda *a: (dahua_probe.UNREACHABLE, "no answer on port 80")
    p._settle_device(1, ADDRESS, "person")
    asked = []
    p._start_settle = lambda *a, **k: asked.append(a)
    p._statuses.put((ADDRESS, "connected", ""))
    p._drain_statuses()
    p._statuses.put((ADDRESS, "connected", ""))           # the re-affirm: not again
    p._drain_statuses()
    assert asked == [(1, ADDRESS, "person", None)], asked


def test_a_device_that_could_tell_is_not_asked_again():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._verdict_for = lambda *a: (dahua_probe.CAPABLE, "fine")
    p._settle_device(1, ADDRESS, "person")
    asked = []
    p._start_settle = lambda *a, **k: asked.append(a)
    p._statuses.put((ADDRESS, "connected", ""))
    p._drain_statuses()
    assert asked == []


def test_a_refused_check_is_asked_again_when_the_stream_connects():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    dahua_probe.record_login(ADDRESS, p.cam_user, p.cam_pass, accepted=False)
    p._verdict_for = lambda *a: (dahua_probe.UNREACHABLE, dahua_probe.REFUSED_REASON)
    p._settle_device(1, ADDRESS, "person")
    asked = []
    p._start_settle = lambda *a, **k: asked.append(a)
    p._statuses.put((ADDRESS, "connected", ""))
    p._drain_statuses()
    assert len(asked) == 1


# ------------------------------------------------------------ F118: status request on a refused device

def _request_status(p, dev):
    p._settles = []
    p._start_settle = lambda *a, **k: p._settles.append(a)
    action = types.SimpleNamespace(sensorAction=plugin_module.indigo.kSensorAction.RequestStatus)
    p.actionControlSensor(action, dev)
    return p._settles


def test_a_device_that_never_started_is_not_re_checked():
    dev = FakeDevice(5, "Gate Person Copy")
    dev.errorState = "duplicate of Gate Person"
    p = _plugin()
    plugin_module.indigo.devices = FakeDevices({5: dev})
    assert _request_status(p, dev) == []
    warnings = _warnings(p)
    assert warnings and "duplicate of Gate Person" in warnings[-1]


def test_a_running_device_is_re_checked():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    assert _request_status(p, dev) == [(1, ADDRESS, "person", None)]


# ------------------------------------------------------------ F125: stopped mid-detection

def test_a_device_stopped_mid_detection_is_switched_off():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._ensure_worker = lambda address: None
    p._stop_worker = lambda address: None
    p._timers[1].start(100.0)
    dev.states["onOffState"] = True
    p.deviceStopComm(dev)
    assert dev.states["onOffState"] is False


def test_a_device_stopped_while_off_gets_no_write():
    dev = FakeDevice(1, "Gate Person")
    p = _plugin(dev)
    p._stop_worker = lambda address: None
    dev.calls.clear()
    p.deviceStopComm(dev)
    assert ("updateStateOnServer", "onOffState") not in dev.calls
