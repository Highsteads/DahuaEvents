#! /usr/bin/env python3
# -*- coding: utf-8 -*-
# Filename:    test_worker.py
# Description: Contract tests for the camera worker. It never imports indigo, so the
#              whole of its lifecycle — including the guarantees that matter most,
#              that it TERMINATES and that it does not retry the hopeless — can be
#              tested with no camera and no Indigo.
# Author:      CliveS & Claude Opus 5
# Date:        01-09-2026
# Version:     1.0

import os
import queue
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "DahuaEvents.indigoPlugin", "Contents", "Server Plugin"))

import dahua_probe
import dahua_worker
from dahua_worker import CameraWorker


class FakeResponse:
    """Stands in for the HTTP response.

    The worker now select()s on the response before reading, so the fake has to be
    selectable — hence a real pipe underneath. Faking `fileno()` with an arbitrary
    number would make select() lie, and the tests would be exercising a shape the
    production code never meets.
    """

    def __init__(self, chunks, then=None):
        self._chunks = list(chunks)
        self._then = then
        self.closed = False
        # A real pipe: readable exactly when there is something queued.
        self._r, self._w = os.pipe()
        if self._chunks or self._then == "raise":
            os.write(self._w, b"x")          # make select() report readable

    def fileno(self):
        return self._r

    def read1(self, _n):
        if self._chunks:
            if not self._chunks[1:] and self._then != "raise":
                pass
            return self._chunks.pop(0)
        if self._then == "raise":
            raise OSError("stream died")
        return b""                            # empty = camera closed the stream

    read = read1

    def close(self):
        self.closed = True
        for fd in (self._r, self._w):
            try:
                os.close(fd)
            except OSError:
                pass


class WorkerHarness:
    """Builds a worker with the network stubbed at the point the code really uses.

    Stubs dahua_probe.fetch rather than dahua_probe.probe, because the worker now
    asks the event-list question directly. Stubbing the wrong function let the
    worker reach for a fake address on the real network — which is how these tests
    started timing out rather than failing honestly.
    """

    def __init__(self, advertises=("SmartMotionHuman", "SmartMotionVehicle"),
                 responses=None, codes=None):
        self.events = queue.Queue()
        self.statuses = []
        self.stop = threading.Event()
        self.opens = 0
        self._responses = list(responses or [])
        self._orig_fetch = dahua_probe.fetch
        events_body = "\n".join(f"events[{i}]={c}" for i, c in enumerate(advertises))
        dahua_probe.fetch = lambda *a, **k: events_body
        self.worker = CameraWorker("10.0.0.1", "u", "p", self.events, self.stop,
                                   status_cb=lambda a, s, d: self.statuses.append((s, d)),
                                   codes=codes)
        self.worker._open = self._open

    def _open(self):
        self.opens += 1
        if self._responses:
            return self._responses.pop(0)
        return FakeResponse([], then="raise")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        dahua_probe.fetch = self._orig_fetch
        self.stop.set()
        self.worker.stop()
        self.worker.join(timeout=3)


class TestUnsupportedCameraHalts(unittest.TestCase):

    def test_it_does_not_retry_a_camera_that_never_can_work(self):
        """Termination, question 5. A camera whose firmware cannot emit these
        events will never start emitting them, so a retry loop is pure noise —
        and a loop with no exit is the specific failure the standing rules name."""
        with WorkerHarness(advertises=("VideoMotion", "CrossLineDetection")) as h:
            h.worker.start()
            h.worker.join(timeout=3)
            self.assertFalse(h.worker.is_alive(), "an unsupported camera must halt")
            self.assertEqual(h.opens, 0, "it must not even open a connection")
            self.assertEqual(h.statuses[0][0], dahua_worker.UNSUPPORTED)


class TestEventsReachTheQueue(unittest.TestCase):

    def test_a_detection_is_delivered(self):
        frame = b"Code=SmartMotionHuman;action=Start;index=0;data={\r\n"
        with WorkerHarness(responses=[FakeResponse([frame], then="raise")]) as h:
            h.worker.start()
            address, event = h.events.get(timeout=3)
            self.assertEqual(address, "10.0.0.1")
            self.assertEqual((event.code, event.action), ("SmartMotionHuman", "Start"))

    def test_it_reports_connected_before_any_event(self):
        with WorkerHarness(responses=[FakeResponse([b""], then=None)]) as h:
            h.worker.start()
            deadline = time.time() + 3
            while time.time() < deadline and not h.statuses:
                time.sleep(0.01)
            self.assertEqual(h.statuses[0][0], dahua_worker.CONNECTED)


class TestConnectedIsReaffirmedWhileIdle(unittest.TestCase):
    """The 03-Sep-2026 false-wedge bug, asserted so it cannot come back.

    A stream that stays open, healthy and has nothing new to report (no
    detection, no status change) used to call status_cb exactly ONCE — at
    stream-open — and never again. Downstream that is the only place a device
    state gets written, so Indigo's lastSuccessfulComm froze at that moment and
    DeviceHealthMonitor's watchdog read a perfectly healthy quiet camera as
    wedged, restarting this plugin three times overnight. CONNECTED must now be
    re-affirmed on a cadence even when nothing else happens.
    """

    def test_connected_is_re_affirmed_on_a_cadence_while_idle(self):
        original_tick = dahua_worker.SELECT_TICK
        original_reaffirm = dahua_worker.STATUS_REAFFIRM
        # Both patched as bare module globals, which is what _pump actually reads
        # at call time — see the backoff test above for the same trick.
        dahua_worker.SELECT_TICK = 0.02
        dahua_worker.STATUS_REAFFIRM = 0.05
        try:
            # No chunks and then=None: FakeResponse never becomes readable, so
            # every tick takes the "not readable" branch this fix lives in, for
            # as long as the test lets it run.
            with WorkerHarness(responses=[FakeResponse([], then=None)]) as h:
                h.worker.start()
                deadline = time.time() + 2
                connected_count = 0
                while time.time() < deadline:
                    connected_count = sum(1 for s, _ in h.statuses if s == dahua_worker.CONNECTED)
                    if connected_count >= 3:
                        break
                    time.sleep(0.01)
                self.assertGreaterEqual(
                    connected_count, 3,
                    f"expected repeated CONNECTED re-affirms while idle, got {h.statuses}")
        finally:
            dahua_worker.SELECT_TICK = original_tick
            dahua_worker.STATUS_REAFFIRM = original_reaffirm

    def test_a_genuine_reconnect_is_not_swallowed_by_the_reaffirm_timer(self):
        """The reaffirm must not paper over a real, dead connection — READ_TIMEOUT
        still fires and still wins even with a short reaffirm cadence."""
        original_tick = dahua_worker.SELECT_TICK
        original_reaffirm = dahua_worker.STATUS_REAFFIRM
        original_timeout = dahua_worker.READ_TIMEOUT
        dahua_worker.SELECT_TICK = 0.02
        dahua_worker.STATUS_REAFFIRM = 0.05
        dahua_worker.READ_TIMEOUT = 0.2
        try:
            with WorkerHarness(responses=[
                    FakeResponse([], then=None), FakeResponse([], then="raise")]) as h:
                h.worker.start()
                deadline = time.time() + 3
                while time.time() < deadline and h.opens < 2:
                    time.sleep(0.01)
                self.assertGreaterEqual(h.opens, 2,
                    "a genuinely dead stream must still reconnect, not sit re-affirmed forever")
        finally:
            dahua_worker.SELECT_TICK = original_tick
            dahua_worker.STATUS_REAFFIRM = original_reaffirm
            dahua_worker.READ_TIMEOUT = original_timeout


class TestReconnection(unittest.TestCase):

    def test_a_dropped_stream_is_retried(self):
        good = FakeResponse([b"Code=SmartMotionVehicle;action=Start;index=0\r\n"], then="raise")
        with WorkerHarness(responses=[FakeResponse([], then="raise"), good]) as h:
            h.worker.start()
            address, event = h.events.get(timeout=5)
            self.assertEqual(event.code, "SmartMotionVehicle")
            self.assertGreaterEqual(h.opens, 2, "it must have reconnected")

    def test_backoff_is_capped_in_the_code_not_just_the_constant(self):
        """Asserts what the WORKER actually waits, by recording every value it
        passes to the stop Event.

        The first version of this test recomputed the doubling itself and asserted
        that — which passes just as happily when the module is uncapped, because it
        was testing its own arithmetic and never touched the code. Uncapped doubling
        reaches an hour, which reads as "the camera never came back" when it simply
        was not asked.

        The spread (JITTER, 1.26.1) is switched off here so the cap is reached
        exactly; test_worker_recovery checks the cap holds with it on.
        """
        original_jitter = dahua_worker.JITTER
        dahua_worker.JITTER = (1.0, 1.0)
        try:
            with WorkerHarness() as h:
                waits = []
                real_wait = h.stop.wait

                def recording_wait(timeout=None):
                    waits.append(timeout)
                    if len(waits) >= 12:          # enough for 2**12 to blow any cap
                        h.stop.set()
                    return real_wait(0)           # never actually sleep

                h.stop.wait = recording_wait
                h.worker.start()
                h.worker.join(timeout=5)
        finally:
            dahua_worker.JITTER = original_jitter

        self.assertGreaterEqual(len(waits), 8, "expected repeated reconnect attempts")
        self.assertTrue(all(w <= dahua_worker.BACKOFF_MAX for w in waits),
                        f"backoff exceeded the cap: {waits}")
        self.assertEqual(max(waits), dahua_worker.BACKOFF_MAX,
                         f"backoff should reach and hold the cap: {waits}")


class TestStopIsHonoured(unittest.TestCase):

    def test_it_waits_on_the_event_rather_than_sleeping(self):
        """Asserts the MECHANISM, not a stopwatch.

        A wall-clock threshold passes a sleeping implementation whenever the first
        backoff happens to be short, and is flaky on a loaded machine besides. If
        the worker sleeps instead of waiting on the Event, stop.wait is simply never
        called — which is exactly what this observes. Sleeping would make a plugin
        restart take up to a minute per camera.
        """
        with WorkerHarness(responses=[FakeResponse([], then="raise")]) as h:
            called = []
            real_wait = h.stop.wait

            def recording_wait(timeout=None):
                called.append(timeout)
                h.stop.set()
                return real_wait(0)

            h.stop.wait = recording_wait
            h.worker.start()
            h.worker.join(timeout=5)
            self.assertFalse(h.worker.is_alive(), "the worker must terminate")
            self.assertTrue(called, "the backoff must wait on the stop Event, not sleep")

    def test_a_broken_status_callback_cannot_kill_the_stream(self):
        with WorkerHarness(responses=[
                FakeResponse([b"Code=SmartMotionHuman;action=Start;index=0\r\n"], then="raise")]) as h:
            h.worker._status_cb = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
            h.worker.start()
            address, event = h.events.get(timeout=3)
            self.assertEqual(event.code, "SmartMotionHuman")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestShutdownIsPrompt(unittest.TestCase):
    """The bug that got the plugin force-killed twice, asserted so it cannot return.

    stop() must NOT close the response. close() blocks until any pending read
    finishes, so calling it from the plugin's thread made shutdown wait out the
    socket timeout — measured at 25.8s for five cameras, against Indigo's 20s
    patience. The worker notices the stop Event within SELECT_TICK and closes its
    own socket on the way out, which is the only thread that can do so without
    blocking.
    """

    def test_stop_does_not_close_the_response_from_the_calling_thread(self):
        response = FakeResponse([], then=None)
        with WorkerHarness(responses=[response]) as h:
            h.worker.start()
            deadline = time.time() + 3
            while time.time() < deadline and not h.statuses:
                time.sleep(0.01)
            h.worker.stop()
            self.assertFalse(response.closed,
                             "stop() must not close the response — close() blocks on a "
                             "pending read and that is what stalled shutdown")

    def test_the_worker_exits_within_about_one_select_tick(self):
        with WorkerHarness(responses=[FakeResponse([], then=None)]) as h:
            h.worker.start()
            deadline = time.time() + 3
            while time.time() < deadline and not h.statuses:
                time.sleep(0.01)
            began = time.time()
            h.worker.stop()
            h.worker.join(timeout=5)
            elapsed = time.time() - began
            self.assertFalse(h.worker.is_alive())
            self.assertLess(elapsed, dahua_worker.SELECT_TICK * 3,
                            f"took {elapsed:.2f}s; shutdown must be about one select tick")

    def test_the_select_tick_is_well_inside_indigos_patience(self):
        """Indigo force-kills a plugin that has not quit in about 20 seconds. The
        tick bounds how long ONE worker can ignore a stop, and they wind down in
        parallel, so this is the whole shutdown cost."""
        self.assertLessEqual(dahua_worker.SELECT_TICK, 2.0)
