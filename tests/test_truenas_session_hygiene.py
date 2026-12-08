"""TrueNAS middleware session hygiene (t_3f32fe8e).

FakeMiddleware models the race in middlewared 25.10 that leaked 884 sessions:
every call runs as a detached task, and the session's logout-on-close callback
is registered only once auth.login_ex finishes. A socket closed while its login
is still running leaves a session nothing removes (a "ghost").
"""
import json

import pytest
import websocket

from truefan_control.truenas import SensorSourceError, TrueNasTemperatureClient


class FakeMiddleware:
    def __init__(self):
        self.stall = False
        self.connections = []
        self.logins = 0
        self.ghosts = 0

    def connect(self, url, **kwargs):
        conn = FakeConn(self)
        self.connections.append(conn)
        return conn

    @property
    def open_sessions(self):
        live = sum(1 for c in self.connections if c.authenticated and not c.closed)
        return live + self.ghosts


class FakeConn:
    def __init__(self, middleware):
        self.mw = middleware
        self.pending = []
        self.authenticated = False
        self.login_pending = False
        self.closed = False

    def send(self, raw):
        assert not self.closed
        msg = json.loads(raw)
        if msg["method"] == "auth.login_ex":
            self.login_pending = True
        self.pending.append(msg)

    def recv(self):
        assert not self.closed
        if self.mw.stall or not self.pending:
            raise websocket.WebSocketTimeoutException("timed out")
        msg = self.pending.pop(0)
        if msg["method"] == "auth.login_ex":
            self.login_pending = False
            self.authenticated = True
            self.mw.logins += 1
            return json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": True})
        return json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"sda": 40, "nvme0n1": 50}})

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.login_pending:
            # CLOSE callbacks already ran; the login finishes later and registers
            # a session whose close callback never fires.
            self.mw.ghosts += 1
        self.authenticated = False


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make(mw, clock=None):
    return TrueNasTemperatureClient(
        "nas.test",
        "reader",
        "pw",
        verify_tls=False,
        connector=mw.connect,
        clock=clock or Clock(),
    )


def test_polls_reuse_one_login():
    mw = FakeMiddleware()
    client = make(mw)
    for _ in range(10):
        assert client.fetch()["max_drive_c"] == 40.0
    assert len(mw.connections) == 1
    assert mw.logins == 1
    assert mw.open_sessions == 1
    client.close()
    assert mw.open_sessions == 0


def test_timed_out_login_leaves_no_session_open():
    mw = FakeMiddleware()
    client = make(mw)
    mw.stall = True
    codes = []
    for _ in range(3):  # middleware too slow to answer the login for several polls
        with pytest.raises(SensorSourceError) as raised:
            client.fetch()
        codes.append(str(raised.value))
    assert mw.ghosts == 0  # no socket was closed with its login in flight
    assert codes == ["truenas_login_pending"] * 3
    assert mw.connections[0].closed is False
    mw.stall = False
    assert client.fetch()["max_drive_c"] == 40.0
    assert len(mw.connections) == 1
    client.close()
    assert mw.ghosts == 0
    assert mw.open_sessions == 0


def test_timed_out_temperature_call_closes_after_login_and_leaves_no_session():
    mw = FakeMiddleware()
    client = make(mw)
    assert client.fetch()["max_drive_c"] == 40.0
    mw.stall = True
    with pytest.raises(SensorSourceError, match="truenas_read_failed"):
        client.fetch()
    assert mw.connections[0].closed is True
    assert mw.ghosts == 0
    assert mw.open_sessions == 0
    mw.stall = False
    assert client.fetch()["max_drive_c"] == 40.0  # reconnects
    assert len(mw.connections) == 2
    client.close()
    assert mw.open_sessions == 0


def test_login_pending_past_grace_is_abandoned_once():
    mw = FakeMiddleware()
    clock = Clock()
    client = make(mw, clock)
    mw.stall = True
    with pytest.raises(SensorSourceError, match="truenas_login_pending"):
        client.fetch()
    clock.now += 121
    with pytest.raises(SensorSourceError, match="truenas_connect_failed"):
        client.fetch()
    assert mw.connections[0].closed is True
    assert mw.ghosts == 1  # bounded: one per login_grace_seconds, not one per poll
    mw.stall = False
    assert client.fetch()["max_drive_c"] == 40.0


def test_stale_reply_to_an_earlier_request_is_skipped():
    mw = FakeMiddleware()
    client = make(mw)
    client.fetch()
    conn = mw.connections[0]
    conn.pending.append({"id": 999, "method": "disk.temperatures"})  # late reply
    assert client.fetch()["max_drive_c"] == 40.0
