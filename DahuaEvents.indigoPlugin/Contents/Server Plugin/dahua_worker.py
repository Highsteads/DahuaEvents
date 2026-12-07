#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    dahua_worker.py
# Description: One worker thread per camera, holding the long-poll open and pushing
#              decoded events onto a queue. The thread owns its socket and NOTHING
#              else — it never touches an Indigo device. All device writes happen on
#              the plugin's main thread, which is what makes the whole design
#              lock-free: the queue is the only shared object and it is already
#              thread-safe.
#
#              Reconnection backs off and CAPS, and every wait is on an Event so a
#              stop is immediate rather than up to a minute late. A camera that fails
#              the capability check halts rather than retrying for ever — quiet, back
#              off, then stop.
# Author:      CliveS & Claude Opus 5.5
# Date:        07-12-2026
# Version:     1.5
#
# v1.5 (07-12-2026, DahuaEvents 1.26.2):
# - A stream counts as healthy only when the camera kept sending data for
#   HEALTHY_RUN seconds after it connected. Time connected was enough before, so
#   a camera that took the connection and then sent nothing was dropped after
#   READ_TIMEOUT, judged healthy, and asked again about every 21 seconds.
# - Once a stream has been healthy, CONNECTED is said a second time, once. The
#   plugin closes an outage on that, so a camera that keeps connecting and
#   dropping is one outage, not a warning and an info line per drop.
# - The stream is decoded with one incremental UTF-8 decoder, so a character
#   split across two reads is no longer garbled.
#
# v1.4 (07-12-2026, DahuaEvents 1.26.1):
# - The reconnect wait starts again from one second after a stream that was
#   connected and healthy. It used to be reset only by a stop, so once a worker
#   had built the wait up to a minute, every later drop, however brief, waited a
#   minute before the first retry. Each wait also varies by a fifth either way,
#   so cameras that drop together do not all retry in step.
# - Nothing can end the thread without saying so. A surprise in the up-front
#   event-list check used to end it silently, leaving the devices on Connected
#   with no stream; now it is reported as RECONNECTING, last_status records it,
#   and the plugin starts a new worker.
# - A worker told to stop while its connection was opening goes quietly. It
#   used to record a good login and say CONNECTED, which could wipe the record
#   of a refusal of the new details saved in Configure.
# - A failed connection is described in plain words (describe_failure) rather
#   than as a Python exception.
#
# v1.3 (01-11-2026): an event already read off the socket is no longer left
# waiting for the next packet. select() watches the SOCKET, but Python's HTTP
# layer reads ahead into its own buffer: with chunked transfer encoding it takes
# in several chunks and returns one, and the response headers bring in whatever
# arrived with them. select() then saw an empty socket while events sat in that
# buffer, until the next heartbeat (5 s) or packet. Reproduced with a real
# socket server (tests/test_stream_buffering.py), where the events did not
# arrive at all. _buffered() now looks in that buffer before select() waits.
#
# v1.2 (01-11-2026): a refused login is no longer retried every minute. The
# stream used to treat a 401 like any dropped connection: "reconnecting", then
# again after at most 60 seconds, for ever, and each try sent the wrong password
# six times (see dahua_probe v1.3). With the camera locking an account after a
# few failures, a password changed on the camera but not in Indigo kept the
# account locked, for the NVR and the phone app too. Now one try per connect, a
# LOGIN_REFUSED status that says what happened, and the next try 30 minutes on.
# The refusal is shared with dahua_probe's capability checks (login_refused_for /
# record_login), so a refusal seen by EITHER stops both: a plugin start with a
# wrong password costs the camera one failed login, not one per device.
#
# v1.1 (03-09-2026): CONNECTED is now re-affirmed periodically while a stream
# stays open, healthy and silent — not just once, at open. status_cb used to
# fire CONNECTED a single time and never again until the status genuinely
# changed, so a camera with nothing to report (no detection, no reconnect) never
# triggered another device-state write — and plugin.py's _drain_statuses is the
# ONLY place a state gets written, so Indigo's lastSuccessfulComm froze at
# stream-open time. DeviceHealthMonitor's watchdog reads exactly that clock, and
# on a quiet night (nobody walking past four cameras for 70+ minutes) it
# restarted this plugin three times and paged CliveS at 04:39 for cameras that
# answered in under 100ms when checked by hand — see TRIAGE_QUEUE.md,
# 03-Sep-2026, Perceptive Automation project root. Fixed at the source rather
# than relying on the watchdog knowing to be lenient with this plugin.

import codecs
import random
import select
import socket
import threading
import time
import urllib.error

import dahua_probe
from dahua_stream import StreamParser

def attach_path(codes):
    """Subscribe to exactly the codes this camera's devices need.

    Built from the devices rather than hardcoded, because a camera may be doing
    SMD, IVS, or a mixture, and asking for codes the firmware does not know is a
    good way to get an unhelpful error from an old camera.
    """
    return ("/cgi-bin/eventManager.cgi?action=attach"
            f"&codes=[{','.join(sorted(codes))}]&heartbeat=5")

# Backoff: 1, 2, 4 ... capped. Uncapped doubling reaches an hour, which reads as
# "the camera never came back" when it simply was not asked.
BACKOFF_START = 1
BACKOFF_MAX   = 60

# Each wait is the backoff times a random factor in this range, never past
# BACKOFF_MAX, so cameras that drop at the same moment do not retry in step.
JITTER = (0.8, 1.2)

# After the camera turns the username or password down. Trying again sooner
# only adds failed logins, and Dahua locks an account after a few of them; a
# lock also refuses the RIGHT password until it times out, which is why this
# still retries rather than giving up. New credentials saved in Configure start
# a fresh worker at once, so fixing it in Indigo does not wait for this. The
# number lives in dahua_probe so the stream and the checks keep the same wait.
LOGIN_RETRY   = dahua_probe.LOGIN_RETRY

# A camera sends a heartbeat every 5s. Three missed beats means the connection is
# dead even though the socket is still nominally open — the classic half-open TCP
# case that a plain blocking read never notices.
READ_TIMEOUT  = 20

# How often CONNECTED is re-affirmed to status_cb while the stream is open,
# healthy and has nothing new to say. Without this, a quiet camera writes a
# device state exactly ONCE — at stream-open — and lastSuccessfulComm freezes
# from that moment, indistinguishable from a dead worker to anything watching
# comm age (DeviceHealthMonitor's plugin watchdog, in particular). Comfortably
# under any sane wedge threshold and cheap: one extra queued status per camera
# every five minutes, no HTTP traffic, no log line (status_cb's detail stays
# empty, and plugin.py only logs when detail is truthy).
STATUS_REAFFIRM = 300

# A stream that went on carrying data (heartbeats count) for at least this long
# after it connected counts as having been healthy, so its drop starts the
# reconnect wait again from BACKOFF_START. Long enough that a camera which
# accepts the connection and then drops it, or sends nothing at all, still backs
# off rather than being asked every few seconds. Measured from the connect to the
# LAST data, not to the drop (1.26.2): a silent stream lasts READ_TIMEOUT before
# it is dropped, so time connected alone made every silent stream look healthy.
HEALTHY_RUN   = READ_TIMEOUT

# How long we ever sit inside select() before looking at the stop flag again. This
# is the single number that decides how fast the plugin can quit, because a thread
# blocked in read() cannot be interrupted: closing the response from another thread
# WAITS for the pending read, so a 20s read timeout meant a 20s shutdown and Indigo
# force-killed the process. Measured 01-09-2026: 25.8s to stop five workers.
SELECT_TICK   = 1.0
CHUNK         = 512

CONNECTED    = "connected"
RECONNECTING = "reconnecting"
UNSUPPORTED  = "unsupported"
LOGIN_REFUSED = "loginRefused"
STOPPED      = "stopped"


def describe_failure(exc):
    """A failed or dropped connection in plain words, for the Event Log.

    Never includes a URL, username or password: the exceptions that reach here
    carry none (credentials go through the password manager, not the URL), and
    only the exception's own short text is used.
    """
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401:
            return ("the camera asked for a login on a different address, perhaps "
                    "HTTPS, so no username or password was sent")
        return f"the camera answered with an error (HTTP {exc.code})"
    reason = getattr(exc, "reason", None) if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "the camera did not answer in time"
    text = str(exc)
    if text == "no heartbeat from the camera":
        return "the camera stopped sending its five-second heartbeat"
    if text == "camera closed the stream":
        return "the camera closed the connection"
    if isinstance(reason, OSError) and getattr(reason, "strerror", None):
        return f"the camera could not be reached ({reason.strerror})"
    return f"the connection failed ({type(exc).__name__})"


class CameraWorker(threading.Thread):
    """Streams one camera's events onto `out_queue` as (address, Event) tuples.

    `status_cb(address, status, detail)` is called on every state change so the
    plugin can reflect it on the devices — from the MAIN thread, because the
    callback only enqueues.
    """

    def __init__(self, address, user, password, out_queue, stop_event,
                 status_cb=None, name=None, codes=None):
        super().__init__(daemon=True, name=name or f"DahuaWorker-{address}")
        self.address    = address
        self.codes      = set(codes) if codes else set(dahua_probe.SMART_CODES)
        self._user      = user
        self._password  = password
        self._queue     = out_queue
        self._stop      = stop_event
        self._status_cb = status_cb
        self._response  = None
        self._connected_at = None       # monotonic time the current stream opened
        self._last_data_at = None       # monotonic time it last carried data
        self.events_seen = 0
        # The last status this worker reported. Read by the plugin to decide
        # whether a dead worker should be replaced: one that halted as
        # UNSUPPORTED must not be, or the camera is asked again for nothing.
        self.last_status = None

    # ----------------------------------------------------------
    def _set_status(self, status, detail=""):
        self.last_status = status
        if self._status_cb:
            try:
                self._status_cb(self.address, status, detail)
            except Exception:
                pass        # a broken callback must never kill the stream

    def _open(self):
        url = f"http://{self.address}{attach_path(self.codes)}"
        # The shared opener: it sends the password once and stops if it is refused.
        opener = dahua_probe.make_opener(url, self._user, self._password)
        return opener.open(url, timeout=READ_TIMEOUT)

    def _pump(self):
        """Read until the stream dies or we are asked to stop.

        NEVER blocks in read(). select() waits for the socket to become readable,
        with a short tick, so the stop flag is looked at at least once a second and
        read() only ever runs when bytes are already there. A thread blocked in
        read() cannot be interrupted — and close() from another thread waits for it
        rather than cancelling it, which is what made shutdown take 20+ seconds and
        got the plugin force-killed.

        Silence is normal and is NOT an error: the camera sends a heartbeat every
        five seconds, so most ticks legitimately have nothing to read. Only a run of
        silence longer than several heartbeats means the connection is really dead.

        A healthy stream that never has an EVENT to report (no detection, no
        status change) would otherwise never call status_cb again after the
        opening CONNECTED — see STATUS_REAFFIRM. That re-affirm is checked here,
        not folded into the heartbeat check above, because they answer different
        questions: last_data is "is the socket still alive", last_reaffirm is
        "have we told the plugin lately" — collapsing them would mean a
        reconnect resets the very clock that is supposed to catch a stream that
        stays open but stops being useful.
        """
        parser = StreamParser()
        # One decoder for the whole stream, so a character split across two reads
        # is put back together rather than turned into two question marks (1.26.2).
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._connected_at = None
        self._last_data_at = None
        self._response = self._open()
        if self._stop.is_set():
            # Told to stop while the connection was opening, perhaps because new
            # details were saved in Configure. Recording a good login here would
            # replace the camera's record of a refusal of the NEW details (one
            # slot per camera), and CONNECTED would paint its devices healthy.
            return
        # The camera took these details, so the checks may run side by side again.
        dahua_probe.record_login(self.address, self._user, self._password, accepted=True)
        self._connected_at = time.monotonic()
        self._set_status(CONNECTED)
        last_data = time.monotonic()
        last_reaffirm = last_data
        said_healthy = False

        while not self._stop.is_set():
            if not said_healthy and self._was_healthy():
                # Said once per stream, as soon as it has carried data for
                # HEALTHY_RUN. The plugin ends an outage on this second CONNECTED,
                # not the first, so a camera that keeps connecting and dropping
                # stays one outage (1.26.2).
                said_healthy = True
                last_reaffirm = time.monotonic()
                self._set_status(CONNECTED)
            if self._buffered():
                readable = True        # already read off the socket: select() cannot see it
            else:
                try:
                    readable, _, _ = select.select([self._response], [], [], SELECT_TICK)
                except (OSError, ValueError):
                    # The response was closed under us — that is a stop, not a fault.
                    return
            if not readable:
                now = time.monotonic()
                if now - last_data > READ_TIMEOUT:
                    raise OSError("no heartbeat from the camera")
                if now - last_reaffirm >= STATUS_REAFFIRM:
                    self._set_status(CONNECTED)
                    last_reaffirm = now
                continue

            chunk = self._response.read1(CHUNK)
            if not chunk:
                raise OSError("camera closed the stream")
            last_data = time.monotonic()
            self._last_data_at = last_data
            for event in parser.feed(decoder.decode(chunk)):
                self.events_seen += 1
                self._queue.put((self.address, event))

    def run(self):
        """The whole thread, guarded. Whatever happens, the plugin hears about it:
        a thread that ends silently leaves its devices on Connected with no stream
        behind them, which is the failure this plugin exists to prevent. A surprise
        is reported as RECONNECTING (with last_status saying so), and the plugin's
        drain loop starts a new worker for a camera that still has devices."""
        try:
            self._run()
        except Exception as exc:             # noqa: BLE001 - last line of defence
            if not self._stop.is_set():
                self._set_status(RECONNECTING,
                                 f"the camera worker failed unexpectedly "
                                 f"({type(exc).__name__}) and will be restarted")

    def _run(self):
        # The capability check happens ONCE, up front, and asks only whether this
        # camera can emit ANY of the codes we want. Whether each individual class
        # will actually fire is a per-DEVICE question, decided in deviceStartComm
        # and shown on that device — a camera may do SMD perfectly while having no
        # IVS rule drawn, and halting the whole stream for that would take the
        # working half down with the broken one.
        try:
            advertised = dahua_probe.parse_event_list(
                dahua_probe.fetch(self.address,
                                  "/cgi-bin/eventManager.cgi?action=getExposureEvents",
                                  self._user, self._password) or "")
        except Exception:                    # noqa: BLE001 - "could not tell", not fatal
            advertised = set()               # empty never halts: the stream decides
        # A code the firmware sends WITHOUT listing it (a doorbell's button, see
        # dahua_probe.UNADVERTISED_CODES) counts as offered, or a doorbell-only
        # camera would be halted here for ever over an event it really does send.
        offered = advertised | dahua_probe.UNADVERTISED_CODES
        if advertised and not (self.codes & offered):
            self._set_status(UNSUPPORTED,
                             "firmware advertises none of " + ", ".join(sorted(self.codes)))
            return

        backoff = BACKOFF_START
        while not self._stop.is_set():
            # A refusal is remembered per camera, whether the stream or a
            # capability check heard it (the capability check just above, at a
            # plugin start). While it stands, connecting would only add another
            # failed login, so say so once and wait it out.
            remaining = self._login_wait()
            if remaining:
                minutes = max(1, int(-(-remaining // 60)))      # round up
                self._set_status(LOGIN_REFUSED,
                                 f"the camera refused the username or password; "
                                 f"trying again in {minutes} minute"
                                 f"{'' if minutes == 1 else 's'}")
                if self._stop.wait(remaining):
                    break
                continue
            refused = False
            try:
                self._pump()
                backoff = BACKOFF_START          # a clean run resets the penalty
            except Exception as exc:             # noqa: BLE001 - one camera, one failure
                if self._stop.is_set():
                    break
                if dahua_probe.is_login_refused(exc):
                    # Not a network fault, so not "reconnecting". Recorded, and the
                    # top of the loop reports it and waits.
                    dahua_probe.record_login(self.address, self._user, self._password,
                                             accepted=False)
                    refused = True
                else:
                    if self._was_healthy():
                        # A stream that ran properly has dropped: a fresh fault,
                        # not the next step of an old outage (1.26.1). Without
                        # this the wait only ever grew while the worker lived.
                        backoff = BACKOFF_START
                    self._set_status(RECONNECTING, describe_failure(exc))
            finally:
                self._close_response()
            wait = 0 if refused else self._jittered(backoff)
            if self._stop.wait(wait):
                break
            backoff = min(backoff * 2, BACKOFF_MAX)
        self._set_status(STOPPED)

    def _was_healthy(self):
        """True when the current or last stream connected and then went on
        carrying data for at least HEALTHY_RUN seconds. A stream that sent
        nothing after the connect is never healthy, however long it stayed open."""
        return (self._connected_at is not None
                and self._last_data_at is not None
                and self._last_data_at - self._connected_at >= HEALTHY_RUN)

    @staticmethod
    def _jittered(backoff):
        """The wait for this backoff, spread by JITTER and never past the cap."""
        return min(backoff * random.uniform(*JITTER), BACKOFF_MAX)

    def _buffered(self):
        """True when the response holds stream data that select() cannot see.

        Looks without waiting: the socket is made non-blocking for a peek() and
        put back as it was. Only waiting is avoided, never data lost: peek()
        moves bytes into the buffer and leaves them there for read1().

        A buffer holding only line ends is reported as empty. In a chunked stream
        that is the CRLF after a chunk, which Python only discards on the NEXT
        read, and that read would then sit waiting for the next chunk's size
        line, out of reach of the stop flag.

        Reaches the socket through the response's raw reader (`fp.raw._sock`),
        which Python does not document. If that is ever missing this returns
        False, which is exactly the behaviour before v1.3, and
        tests/test_stream_buffering.py fails so it is noticed.
        """
        fp = getattr(self._response, "fp", None)
        sock = getattr(getattr(fp, "raw", None), "_sock", None)
        if fp is None or not isinstance(sock, socket.socket):
            return False
        try:
            previous = sock.gettimeout()
        except OSError:
            return False
        try:
            sock.settimeout(0)
            waiting = fp.peek(1)
        except (OSError, ValueError):
            return False
        finally:
            try:
                sock.settimeout(previous)
            except OSError:
                pass
        return bool(waiting.strip(b"\r\n"))

    def _login_wait(self):
        """Seconds to wait before these details may be tried on this camera, or 0.
        Never longer than LOGIN_RETRY, whatever the shared record says."""
        remaining = dahua_probe.login_refused_for(self.address, self._user, self._password)
        return min(remaining, LOGIN_RETRY) if remaining else 0

    def _close_response(self):
        if self._response is not None:
            try:
                self._response.close()
            except Exception:
                pass
            self._response = None

    def stop(self):
        """Ask the thread to finish.

        Deliberately does NOT close the response. close() blocks until any pending
        read completes, so calling it from the plugin's thread made shutdown wait
        out the socket timeout — the very thing this is supposed to avoid. The
        worker notices the stop Event within SELECT_TICK and closes its own socket
        on the way out, which is the only thread that can do it without blocking.
        """
        self._stop.set()
