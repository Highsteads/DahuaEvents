#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    test_login_scope.py
# Description: 1.26.1 (deep review 07-12-2026, batch DH1). What counts as a
#              refused login, and what happens with no login at all.
#                - only a 401 on a request that CARRIED the username and
#                  password is a refusal; a 401 the plugin could not answer
#                  (it sent nothing) is its own failure and holds nothing off
#                  for 30 minutes (F132)
#                - with no username or password set, no worker starts and no
#                  login is sent; the devices say why (F124)
#              Against a local HTTP server on 127.0.0.1 only. No camera.
# Author:      CliveS & Claude Opus 5.5
# Date:        07-12-2026
# Version:     1.0

import http.server
import queue
import threading
import urllib.error

import pytest

import dahua_probe
import dahua_worker
import plugin as plugin_module
from dahua_worker import CameraWorker
from test_auth_and_privacy import PASSWORD, USER
from test_stuck_on import FakeDevice, FakeDevices


def _server_that_asks_for_nothing_it_can_be_given():
    """Answers every request 401 with no challenge urllib can answer, as a camera
    does after a redirect to HTTPS (the password is registered for the http
    address only). So no username or password is ever sent."""

    class Handler(http.server.BaseHTTPRequestHandler):
        hits = 0
        with_password = 0

        def do_GET(self):
            cls = type(self)
            cls.hits += 1
            if self.headers.get("Authorization"):
                cls.with_password += 1
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, Handler


@pytest.fixture
def unanswerable_camera():
    server, handler = _server_that_asks_for_nothing_it_can_be_given()
    yield f"127.0.0.1:{server.server_port}", handler
    server.shutdown()
    server.server_close()


# ------------------------------------------------------------ F132

def test_a_401_that_sent_no_password_is_not_a_refusal(unanswerable_camera):
    address, handler = unanswerable_camera
    assert dahua_probe.fetch(address, "/cgi-bin/x.cgi", USER, PASSWORD, timeout=5) is None
    assert handler.with_password == 0, "the test server must not have been sent a password"
    assert dahua_probe.login_refused_for(address, USER, PASSWORD) == 0, \
        "a login that was never tried was recorded as refused"
    assert dahua_probe.login_unanswered(address)


def test_the_probe_says_what_happened(unanswerable_camera):
    address, _ = unanswerable_camera
    verdict, reason = dahua_probe.probe(address, USER, PASSWORD, timeout=5)
    assert verdict == dahua_probe.UNREACHABLE
    assert reason == dahua_probe.UNANSWERED_REASON
    assert "HTTPS" in reason
    assert PASSWORD not in reason and USER not in reason


def test_the_stream_reconnects_rather_than_waiting_half_an_hour(unanswerable_camera):
    address, handler = unanswerable_camera
    statuses = []
    seen = threading.Event()
    stop = threading.Event()

    def cb(_a, status, detail):
        statuses.append((status, detail))
        if status == dahua_worker.RECONNECTING:
            seen.set()

    worker = CameraWorker(address, USER, PASSWORD, queue.Queue(), stop, status_cb=cb)
    worker.start()
    try:
        assert seen.wait(10), statuses
    finally:
        worker.stop()
        worker.join(5)
    assert dahua_worker.LOGIN_REFUSED not in [s for s, _ in statuses]
    detail = [d for s, d in statuses if s == dahua_worker.RECONNECTING][0]
    assert "HTTPS" in detail and PASSWORD not in detail and USER not in detail
    assert handler.with_password == 0


def test_a_refusal_raised_by_the_one_try_handler_still_counts():
    assert dahua_probe.is_login_refused(urllib.error.HTTPError(
        "http://x", 401, dahua_probe.LOGIN_REFUSED_TEXT, {}, None))
    plain = urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)
    assert not dahua_probe.is_login_refused(plain)
    assert dahua_probe.is_login_unanswered(plain)


def test_a_later_good_answer_clears_the_unanswered_mark(monkeypatch):
    dahua_probe._note_unanswered("192.0.2.30", True)

    class Opener:
        def open(self, *_a, **_k):
            class R:
                def read(self):
                    return b"ok"
            return R()

    monkeypatch.setattr(dahua_probe, "make_opener", lambda *a: Opener())
    assert dahua_probe.fetch("192.0.2.30", "/x", "u", "p") == "ok"
    assert not dahua_probe.login_unanswered("192.0.2.30")


# ------------------------------------------------------------ F124

ADDRESS = "192.0.2.40"


class RecordingWorker:
    """Never opens a socket. Just enough for _ensure_worker and _stop_all_workers."""
    made = []

    def __init__(self, *a, codes=None, **k):
        self.codes = set(codes or ())
        self.name = "recording"
        self._alive = False
        RecordingWorker.made.append(self)

    def start(self):
        self._alive = True

    def stop(self):
        self._alive = False

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return self._alive


def _device(dev_id=1, name="Gate Person"):
    dev = FakeDevice(dev_id, name, address=ADDRESS)
    dev.pluginProps["SupportsOnState"] = True
    return dev


def _blank_plugin(monkeypatch):
    RecordingWorker.made = []
    monkeypatch.setattr(plugin_module, "CameraWorker", RecordingWorker)
    p = plugin_module.Plugin(plugin_module.PLUGIN_ID, "DahuaEvents", "1.26.1", {})
    assert not p.cam_user and not p.cam_pass
    p.settles = []
    p._start_settle = lambda *a, **k: p.settles.append(a)
    return p


def test_no_worker_and_no_check_without_credentials(monkeypatch):
    p = _blank_plugin(monkeypatch)
    dev = _device()
    plugin_module.indigo.devices = FakeDevices({dev.id: dev})
    p.deviceStartComm(dev)
    assert RecordingWorker.made == [], "a worker would send the camera a blank login"
    assert p.settles == [], "a check would send the camera a blank login"
    assert dev.errorState == plugin_module.NO_CREDENTIALS
    assert "refused" not in dev.errorState
    assert p._by_camera[ADDRESS], "the route must stay so saving details connects it"


def test_saving_details_then_connects(monkeypatch):
    p = _blank_plugin(monkeypatch)
    dev = _device()
    plugin_module.indigo.devices = FakeDevices({dev.id: dev})
    p.deviceStartComm(dev)
    p.closedPrefsConfigUi({"dahuaUser": "viewer", "dahuaPass": "made-up",
                           "holdSeconds": "20", "maxDetectionMinutes": "10"}, False)
    assert len(RecordingWorker.made) == 1
    assert len(p.settles) == 1


def test_clearing_the_details_disconnects_and_says_so(monkeypatch):
    p = _blank_plugin(monkeypatch)
    p.cam_user, p.cam_pass = "viewer", "made-up"
    dev = _device()
    plugin_module.indigo.devices = FakeDevices({dev.id: dev})
    p.deviceStartComm(dev)
    assert len(RecordingWorker.made) == 1
    p.closedPrefsConfigUi({"dahuaUser": "", "dahuaPass": "",
                           "holdSeconds": "20", "maxDetectionMinutes": "10"}, False)
    assert len(RecordingWorker.made) == 1, "a new worker was started with blank details"
    assert dev.errorState == plugin_module.NO_CREDENTIALS
    assert p.event_log.at_least(30), "clearing the details must be said in the Event Log"


def test_ensure_worker_refuses_blank_details(monkeypatch):
    p = _blank_plugin(monkeypatch)
    p._by_camera[ADDRESS] = {"person": 1}
    p._ensure_worker(ADDRESS)
    assert RecordingWorker.made == []
