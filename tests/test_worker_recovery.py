#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    test_worker_recovery.py
# Description: 1.26.1 (deep review 07-12-2026, batch DH1). The camera worker:
#                - fetch() keeps its "never raises" promise for http.client's own
#                  errors, which are not OSErrors (F114)
#                - nothing ends the worker thread silently, and the plugin starts
#                  a new worker for one that died, but not for one that halted
#                  as unsupported, and not every tick (F114)
#                - the reconnect wait starts again after a healthy stream (F116,
#                  F117) and is spread so cameras do not retry in step (F146)
#                - a worker told to stop while opening records no good login and
#                  says nothing (F136)
#              No camera and no network: the worker's own seams are stubbed.
# Author:      CliveS & Claude Opus 5.5
# Date:        07-12-2026
# Version:     1.0

import http.client
import threading
import time
import urllib.error

import pytest

import dahua_probe
import dahua_worker
import plugin as plugin_module
from test_worker import FakeResponse, WorkerHarness

EVENT = b"Code=SmartMotionHuman;action=Start;index=0\r\n"


@pytest.fixture
def no_jitter(monkeypatch):
    monkeypatch.setattr(dahua_worker, "JITTER", (1.0, 1.0))


def _record_waits(h, stop_after):
    waits = []
    real_wait = h.stop.wait

    def recording_wait(timeout=None):
        waits.append(timeout)
        if len(waits) >= stop_after:
            h.stop.set()
        return real_wait(0)            # never actually sleep

    h.stop.wait = recording_wait
    return waits


# ------------------------------------------------------------ F114: fetch never raises

@pytest.mark.parametrize("exc", [
    http.client.IncompleteRead(b"partial"),
    http.client.BadStatusLine("garbage"),
    http.client.LineTooLong("header line"),
    http.client.InvalidURL("bad address"),
])
def test_fetch_returns_none_for_http_client_errors(monkeypatch, exc):
    class Opener:
        def open(self, *_a, **_k):
            raise exc

    monkeypatch.setattr(dahua_probe, "make_opener", lambda *a: Opener())
    assert dahua_probe.fetch("192.0.2.1", "/cgi-bin/x.cgi", "u", "p") is None


def test_an_error_in_the_first_check_does_not_end_the_worker():
    """The event-list fetch ran outside any try: one cut-short reply at worker
    start ended the thread, with the devices left on Connected."""
    with WorkerHarness(responses=[FakeResponse([EVENT], then="raise")]) as h:
        def boom(*_a, **_k):
            raise http.client.BadStatusLine("garbage")
        dahua_probe.fetch = boom            # the harness puts the real one back
        h.worker.start()
        address, event = h.events.get(timeout=5)
        assert event.code == "SmartMotionHuman"
        assert h.opens >= 1


def test_a_surprise_anywhere_is_reported_not_silent():
    with WorkerHarness() as h:
        def boom():
            raise RuntimeError("surprise")
        h.worker._login_wait = boom
        h.worker.start()
        h.worker.join(timeout=5)
        assert not h.worker.is_alive()
        assert h.statuses, "the worker ended without a word"
        status, detail = h.statuses[-1]
        assert status == dahua_worker.RECONNECTING
        assert "unexpectedly" in detail
        assert h.worker.last_status == dahua_worker.RECONNECTING


def test_last_status_follows_what_the_worker_said():
    with WorkerHarness(advertises=("VideoMotion",)) as h:
        h.worker.start()
        h.worker.join(timeout=5)
        assert h.worker.last_status == dahua_worker.UNSUPPORTED


# ------------------------------------------------------------ F114: the plugin replaces a dead worker

class DeadWorker:
    """A worker thread that has run and ended."""

    def __init__(self, last_status=dahua_worker.RECONNECTING):
        self.ident = 123
        self.last_status = last_status
        self.codes = set(dahua_probe.SMART_CODES)
        self.name = "dead"

    def is_alive(self):
        return False

    def stop(self):
        pass

    def join(self, timeout=None):
        pass


class RecordingWorker(DeadWorker):
    made = []

    def __init__(self, address, user, password, out_queue, stop_event,
                 status_cb=None, name=None, codes=None):
        super().__init__(None)
        self.address = address
        self.ident = None
        self.alive = False
        RecordingWorker.made.append(self)

    def start(self):
        self.ident = 456
        self.alive = True

    def is_alive(self):
        return self.alive


ADDRESS = "192.0.2.20"


@pytest.fixture
def revive_plugin(monkeypatch):
    RecordingWorker.made = []
    monkeypatch.setattr(plugin_module, "CameraWorker", RecordingWorker)
    p = plugin_module.Plugin(plugin_module.PLUGIN_ID, "DahuaEvents", "1.26.1",
                             {"dahuaUser": "viewer", "dahuaPass": "made-up"})
    p._by_camera[ADDRESS] = {"person": 1}
    p._stops[ADDRESS] = threading.Event()
    return p


def test_a_dead_worker_is_replaced(revive_plugin):
    p = revive_plugin
    p._workers[ADDRESS] = DeadWorker()
    p._revive_dead_workers()
    assert len(RecordingWorker.made) == 1
    assert p._workers[ADDRESS] is RecordingWorker.made[0]
    assert p.event_log.messages, "a replaced worker must be said in the Event Log"


def test_an_unsupported_camera_is_not_asked_again(revive_plugin):
    p = revive_plugin
    p._workers[ADDRESS] = DeadWorker(dahua_worker.UNSUPPORTED)
    p._revive_dead_workers()
    assert RecordingWorker.made == []


def test_a_worker_being_stopped_is_not_replaced(revive_plugin):
    p = revive_plugin
    p._workers[ADDRESS] = DeadWorker()
    p._stops[ADDRESS].set()
    p._revive_dead_workers()
    assert RecordingWorker.made == []


def test_a_worker_not_yet_started_is_left_alone(revive_plugin):
    p = revive_plugin
    worker = DeadWorker()
    worker.ident = None
    p._workers[ADDRESS] = worker
    p._revive_dead_workers()
    assert RecordingWorker.made == []


def test_a_worker_that_keeps_dying_is_replaced_once_a_minute_at_most(revive_plugin):
    p = revive_plugin
    p._workers[ADDRESS] = DeadWorker()
    p._revive_dead_workers()
    RecordingWorker.made[0].alive = False       # the new one dies at once too
    p._revive_dead_workers()
    assert len(RecordingWorker.made) == 1


def test_the_drain_tick_looks_for_dead_workers(revive_plugin, monkeypatch):
    p = revive_plugin
    p._workers[ADDRESS] = DeadWorker()
    monkeypatch.setattr(plugin_module, "DRAIN_TICK", 0.01)
    p._drain_once()
    assert len(RecordingWorker.made) == 1


# ------------------------------------------------------------ F116 / F117: the wait resets

def test_a_healthy_stream_that_drops_retries_after_one_second(monkeypatch, no_jitter):
    """Several streams, each connected and delivering an event before it drops.
    Before 1.26.1 the waits were 1, 2, 4, 8, 16 for the life of the worker."""
    monkeypatch.setattr(dahua_worker, "HEALTHY_RUN", 0)
    responses = [FakeResponse([EVENT], then="raise") for _ in range(5)]
    with WorkerHarness(responses=responses) as h:
        waits = _record_waits(h, stop_after=5)
        h.worker.start()
        h.worker.join(timeout=5)
    assert waits == [dahua_worker.BACKOFF_START] * 5, waits


def test_a_stream_that_drops_at_once_still_backs_off(no_jitter):
    """HEALTHY_RUN keeps the old doubling for a camera that accepts the
    connection and drops it straight away, so it is not asked every second."""
    with WorkerHarness() as h:
        waits = _record_waits(h, stop_after=5)
        h.worker.start()
        h.worker.join(timeout=5)
    assert waits == [1, 2, 4, 8, 16], waits


def test_backoff_is_capped_with_jitter_on():
    with WorkerHarness() as h:
        waits = _record_waits(h, stop_after=12)
        h.worker.start()
        h.worker.join(timeout=5)
    assert len(waits) >= 8
    assert all(0 < w <= dahua_worker.BACKOFF_MAX for w in waits), waits


# ------------------------------------------------------------ F146: jitter

def test_waits_are_spread_and_capped():
    first = [dahua_worker.CameraWorker._jittered(1) for _ in range(200)]
    assert all(0.8 <= w <= 1.2 for w in first)
    assert len(set(first)) > 1, "every camera would still retry in step"
    assert all(dahua_worker.CameraWorker._jittered(60) <= dahua_worker.BACKOFF_MAX
               for _ in range(200))


# ------------------------------------------------------------ F136: a stopped worker goes quietly

def test_a_worker_stopped_while_opening_records_no_good_login():
    """New details were saved and refused; the old worker's slow open then
    finishes. It must not replace the refusal of the NEW details with a good
    login of the old ones, nor say CONNECTED."""
    with WorkerHarness() as h:
        dahua_probe.record_login(h.worker.address, "u", "new-made-up", accepted=False)

        def open_then_stop():
            h.opens += 1
            h.stop.set()
            return FakeResponse([], then=None)

        h.worker._open = open_then_stop
        h.worker.start()
        h.worker.join(timeout=5)
        assert not h.worker.is_alive()
        assert dahua_worker.CONNECTED not in [s for s, _ in h.statuses]
        assert dahua_probe.login_refused_for(h.worker.address, "u", "new-made-up") > 0


# ------------------------------------------------------------ plain words

@pytest.mark.parametrize("exc, words", [
    (OSError("no heartbeat from the camera"), "heartbeat"),
    (OSError("camera closed the stream"), "closed the connection"),
    (urllib.error.URLError(TimeoutError("timed out")), "did not answer in time"),
    (urllib.error.URLError(OSError(64, "Host is down")), "Host is down"),
    (ValueError("odd"), "ValueError"),
])
def test_failures_are_described_in_plain_words(exc, words):
    text = dahua_worker.describe_failure(exc)
    assert words in text
    assert "<urlopen" not in text


def test_the_stream_detail_is_plain_words():
    with WorkerHarness() as h:
        _record_waits(h, stop_after=1)
        h.worker.start()
        h.worker.join(timeout=5)
    details = [d for s, d in h.statuses if s == dahua_worker.RECONNECTING]
    assert details and all(d.startswith("the ") for d in details), details


def test_monotonic_is_what_healthy_run_reads(monkeypatch):
    """HEALTHY_RUN is measured on the monotonic clock, so a wall-clock change
    cannot make a dead stream look healthy."""
    w = dahua_worker.CameraWorker("192.0.2.1", "u", "p", None, threading.Event())
    w._connected_at = time.monotonic() - dahua_worker.HEALTHY_RUN - 1
    w._last_data_at = time.monotonic()        # 1.26.2: healthy needs data after the connect
    assert w._was_healthy()
    w._connected_at = None
    assert not w._was_healthy()
