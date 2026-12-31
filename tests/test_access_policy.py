import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import access_policy  # noqa: E402
import server  # noqa: E402
from access_policy import AccessPolicy, AccessPolicyError  # noqa: E402


TRUSTED = "10.37.10.18"      # Studio watchdog host, Trusted VLAN
PROXY = "10.37.10.208"       # the .ace front door's source address on Trusted
IOT = "10.37.20.31"
GUEST = "10.37.40.12"
CAMERAS = "10.37.30.7"
LAB = "10.37.50.20"
DEFAULT_NET = "192.168.1.50"
DOCKER_BRIDGE = "172.16.6.1"


def _ok_control(calls):
    def fake(duty, ttl):
        calls.append(("control", duty, ttl))
        return {
            "ok": True,
            "status_code": 200,
            "data": {"ok": True, "error": None,
                     "data": {"requested_duty": duty, "effective_duty": duty, "readback": {"verified": True}}},
            "error": "",
        }
    return fake


def _ok_profile(calls):
    def fake(profile, ttl):
        calls.append(("profile", profile, ttl))
        return {"ok": True, "status_code": 200,
                "data": {"ok": True, "error": None, "data": {"requested_duty": 100, "effective_duty": 100}}, "error": ""}
    return fake


@pytest.fixture
def harness(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "agent_request_control", _ok_control(calls))
    monkeypatch.setattr(server, "agent_request_profile", _ok_profile(calls))
    monkeypatch.setattr(server, "get_agent_status",
                        lambda: {"ok": False, "status_code": 0, "data": {}, "error": "connection_failed"})
    monkeypatch.setattr(server, "get_sensors_data", lambda: [{"name": "cpu", "value": 40.0}])
    monkeypatch.setattr(server, "read_fan_rpms", lambda: {})
    monkeypatch.setattr(server, "get_smart_capabilities", lambda: {"smart_available": False})

    def use(policy):
        monkeypatch.setattr(server, "ACCESS_POLICY", policy)

    return use, calls


def post(path, source, json=None, headers=None):
    all_headers = dict(headers or {})
    all_headers.setdefault("Host", "10.37.10.159:30082")  # the NAS's direct address, as the Studio watchdog uses
    return server.app.test_client().post(path, json=json if json is not None else {"duty_percent": 50, "ttl_seconds": 60},
                                          headers=all_headers, environ_base={"REMOTE_ADDR": source})


def get(path, source, headers=None):
    return server.app.test_client().get(path, headers=headers or {}, environ_base={"REMOTE_ADDR": source})


WRITE_ROUTES = ["/api/control", "/api/profile/quiet", "/api/profile/cooling", "/api/profile/emergency", "/pwm/255",
                "/set/quiet", "/restart-container"]


# --- writes need no token, but are off until both lists are set -----------------------------------------------------

@pytest.mark.parametrize("env", [
    {},
    {"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24"},
    {"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24", "TRUEFAN_ALLOWED_HOSTS": "   "},
    {"TRUEFAN_ALLOWED_HOSTS": "fans.nas.ace, 10.37.10.159:30082"},
    # Leftover settings of the removed token change nothing.
    {"TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"},
])
@pytest.mark.parametrize("path", WRITE_ROUTES)
def test_writes_are_refused_until_both_lists_are_set(harness, env, path):
    use, calls = harness
    policy = AccessPolicy.from_env(env)
    assert policy.writes_enabled is False
    use(policy)
    response = post(path, TRUSTED, headers={"Authorization": "Bearer anything"})
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "writes_not_configured"
    assert get("/status", TRUSTED).get_json()["access"]["writes_enabled"] is False
    assert calls == []


def test_unconfigured_install_is_still_readable(harness):
    use, _calls = harness
    use(AccessPolicy.from_env({}))
    assert get("/", IOT).status_code == 200
    assert get("/status", IOT).get_json()["access"] == {"writes_enabled": False, "source_allowlist": [],
                                                        "host_allowlist": []}


LIVE_HOSTS = "fans.nas.ace, www.fans.nas.ace, 10.37.10.159:30082"


def configured():
    return AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24", "TRUEFAN_ALLOWED_HOSTS": LIVE_HOSTS})


@pytest.mark.parametrize("path, expected", [
    ("/api/control", ("control", 50, 60)), ("/api/profile/quiet", ("profile", "quiet", 60)),
    ("/api/profile/cooling", ("profile", "cooling", 60)), ("/api/profile/emergency", ("profile", "emergency", 60)),
    ("/pwm/255", ("control", 100, 300)), ("/set/quiet", ("profile", "quiet", 60)),
])
def test_every_write_route_works_without_a_token(harness, path, expected):
    use, calls = harness
    use(configured())
    assert post(path, TRUSTED).status_code == 200
    assert calls == [expected]


def test_trusted_control_accepted_without_token(harness):
    use, calls = harness
    use(configured())
    response = post("/api/control", TRUSTED)
    assert response.status_code == 200
    assert response.get_json()["data"]["effective_duty"] == 50
    assert post("/api/profile/emergency", PROXY, json={"ttl_seconds": 120}).status_code == 200
    assert calls == [("control", 50, 60), ("profile", "emergency", 120)]
    assert get("/status", TRUSTED).get_json()["access"] == {
        "writes_enabled": True, "source_allowlist": ["10.37.10.0/24"],
        "host_allowlist": ["fans.nas.ace", "www.fans.nas.ace", "10.37.10.159:30082"]}


@pytest.mark.parametrize("source", [IOT, GUEST, CAMERAS, LAB, DEFAULT_NET, DOCKER_BRIDGE, "::ffff:10.37.20.31", "fe80::1"])
def test_non_trusted_refused_for_writes_and_views(harness, source):
    use, calls = harness
    use(configured())
    assert post("/api/control", source).status_code == 403
    assert post("/api/profile/emergency", source).status_code == 403
    assert post("/pwm/255", source).status_code == 403
    for path in ("/", "/status", "/api", "/sensors", "/static/style.css", "/no-such-page"):
        assert get(path, source).status_code == 403, path
    assert calls == []


def test_forwarded_headers_cannot_claim_a_trusted_address(harness):
    use, calls = harness
    use(configured())
    spoof = {"X-Forwarded-For": TRUSTED, "X-Real-IP": TRUSTED, "Forwarded": f"for={TRUSTED}"}
    assert post("/api/control", IOT, headers=spoof).status_code == 403
    assert get("/status", LAB, headers=spoof).status_code == 403
    assert calls == []


def test_keeps_bounds_and_ttl_limits(harness):
    use, calls = harness
    use(configured())
    assert post("/api/control", TRUSTED, json={"duty_percent": 21, "ttl_seconds": 60}).status_code == 400
    assert post("/api/control", TRUSTED, json={"duty_percent": 101, "ttl_seconds": 60}).status_code == 400
    assert post("/api/control", TRUSTED, json={"duty_percent": 50, "ttl_seconds": 901}).status_code == 400
    assert post("/api/profile/emergency", TRUSTED, json={"ttl_seconds": 0}).status_code == 400
    assert calls == []


def test_preserves_agent_safety_lock(harness, monkeypatch):
    use, _calls = harness
    use(configured())
    monkeypatch.setattr(server, "agent_request_control", lambda duty, ttl: {
        "ok": False, "status_code": 409, "error": "HTTP 409",
        "data": {"ok": False, "data": None, "error": {"code": "safety_locked", "message": "Hot threshold requires 100% duty"}}})
    response = post("/api/control", TRUSTED, json={"duty_percent": 22, "ttl_seconds": 60})
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "safety_locked"


def test_loopback_healthcheck_always_admitted(harness):
    use, _calls = harness
    use(configured())
    assert get("/status", "127.0.0.1").status_code == 200
    assert get("/status", "::1").status_code == 200
    assert get("/status", "::ffff:10.37.10.18").status_code == 200


# --- parsing -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("", ()),
    ("10.37.10.0/24", ("10.37.10.0/24",)),
    ("10.37.10.0/24, 10.37.10.18/32", ("10.37.10.0/24", "10.37.10.18/32")),
    ("10.37.10.0/24 fd00::/8", ("10.37.10.0/24", "fd00::/8")),
])
def test_allowed_sources_parse(raw, expected):
    assert tuple(str(n) for n in access_policy.parse_allowed_sources(raw)) == expected


@pytest.mark.parametrize("raw", ["10.37.10.18", "10.37.10.5/24", "10.37.10.0/33", "trusted", "10.37.10.0/24,10.37.10.0/24",
                                 "10.37.10.0/24/1"])
def test_allowed_sources_reject_malformed(raw):
    with pytest.raises(AccessPolicyError):
        access_policy.parse_allowed_sources(raw)


@pytest.mark.parametrize("env", [{"TRUEFAN_ALLOWED_SOURCES": "10.37.10.5/24"}, {"TRUEFAN_ALLOWED_SOURCES": "0.0.0.0/0,::/0"}])
def test_malformed_setting_stops_the_core_at_import(env):
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRUEFAN_")}
    run_env.update(env)
    result = subprocess.run([sys.executable, "-c", "import server"], cwd=APP_DIR, env=run_env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "AccessPolicyError" in result.stderr


# --- Prism 27f3c9e30f1a: a separator-only allowlist is a start-up error, not "unset" ----------------------------

@pytest.mark.parametrize("raw", [",", ", ,", " , ", ",,,", "\t,\n"])
def test_separator_only_allowlist_is_a_startup_error(raw):
    with pytest.raises(AccessPolicyError, match="lists no network"):
        AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": raw})


@pytest.mark.parametrize("raw", [None, "", "   ", "\n"])
def test_blank_allowlist_still_means_no_source_restriction(raw):
    env = {} if raw is None else {"TRUEFAN_ALLOWED_SOURCES": raw}
    assert AccessPolicy.from_env(env).restricts_sources is False


def test_separator_only_allowlist_stops_the_core_at_import():
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRUEFAN_")}
    run_env["TRUEFAN_ALLOWED_SOURCES"] = ","
    result = subprocess.run([sys.executable, "-c", "import server"], cwd=APP_DIR, env=run_env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "lists no network" in result.stderr


# --- Prism 3a236b919d68: only networks no broader than /8 (IPv4) or /16 (IPv6) ------------------

@pytest.mark.parametrize("sources", ["0.0.0.0/0,::/0", "0.0.0.0/0", "::/0", "0.0.0.0/1,128.0.0.0/1", "10.0.0.0/7",
                                     "10.37.10.0/24,fd00::/15", "2000::/3"])
def test_refused_at_startup_when_an_entry_is_too_broad(sources):
    with pytest.raises(AccessPolicyError, match="too broad"):
        AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": sources, "TRUEFAN_ALLOWED_HOSTS": "fans.nas.ace"})


@pytest.mark.parametrize("sources", ["10.0.0.0/8", "10.37.10.0/24", "10.37.10.18/32", "fd00::/16", "fd00:37::/64",
                                     "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"])
def test_accepted_behind_networks_of_slash8_or_narrower(sources):
    policy = AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": sources, "TRUEFAN_ALLOWED_HOSTS": "fans.nas.ace"})
    assert policy.writes_enabled is True


# --- Prism 5d34af72ef5f: no framing by another origin ---------------------------------------------------------

@pytest.mark.parametrize("policy_env", [{}, {"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24",
                                             "TRUEFAN_ALLOWED_HOSTS": "10.37.10.159:30082"}])
@pytest.mark.parametrize("method, path", [("get", "/"), ("get", "/status"), ("get", "/static/style.css"),
                                          ("get", "/no-such-page"), ("post", "/api/control")])
def test_every_response_forbids_framing_by_another_origin(harness, policy_env, method, path):
    use, _calls = harness
    use(AccessPolicy.from_env(policy_env))
    response = get(path, TRUSTED) if method == "get" else post(path, TRUSTED)
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'self'"
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"


def test_refused_source_response_also_forbids_framing(harness):
    use, _calls = harness
    use(configured())
    response = get("/", IOT)
    assert response.status_code == 403
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"


# --- Operator finding: cross-site writes refused ----------------------------------------

DIRECT = "http://10.37.10.159:30082"
FRONT_DOOR = "https://fans.nas.ace"


def browser_post(path, source=TRUSTED, *, host="10.37.10.159:30082", base=DIRECT, origin=None, fetch_site=None,
                 content_type="application/json", body=b'{"duty_percent": 50, "ttl_seconds": 60}', extra=None):
    headers = {"Host": host}
    if origin is not None:
        headers["Origin"] = origin
    if fetch_site is not None:
        headers["Sec-Fetch-Site"] = fetch_site
    if content_type is not None:
        headers["Content-Type"] = content_type
    headers.update(extra or {})
    return server.app.test_client().post(path, data=body, headers=headers, base_url=base,
                                         environ_base={"REMOTE_ADDR": source})


@pytest.mark.parametrize("case", [
    # same-origin browser POST, direct port
    dict(origin=DIRECT, fetch_site="same-origin"),
    # same-origin browser POST through the TLS-terminating .ace front door (Caddy sets X-Forwarded-Proto)
    dict(host="fans.nas.ace", origin=FRONT_DOOR, fetch_site="same-origin", source=PROXY,
         extra={"X-Forwarded-Proto": "https"}),
    # explicit default port in Host
    dict(host="fans.nas.ace:443", origin=FRONT_DOOR, fetch_site="same-origin", source=PROXY,
         extra={"X-Forwarded-Proto": "https"}),
    # same-site and none are allowed by rule; script with no Origin / Sec-Fetch-Site
    dict(origin=DIRECT, fetch_site="same-site"),
    dict(fetch_site="none"),
    dict(),
    dict(content_type="application/json; charset=utf-8"),
])
def test_same_origin_and_script_writes_accepted(harness, case):
    use, calls = harness
    use(configured())
    response = browser_post("/api/control", **case)
    assert response.status_code == 200, response.get_json()
    assert calls == [("control", 50, 60)]


@pytest.mark.parametrize("path, body", [("/api/control", b'{"duty_percent": 50, "ttl_seconds": 60}'),
                                        ("/api/profile/emergency", b""), ("/set/emergency", b""), ("/pwm/255", b"")])
@pytest.mark.parametrize("case, status, code", [
    # Operator repro: a cross-site text/plain form POST (no preflight) from a page open in a Trusted browser
    (dict(origin="https://evil.example", fetch_site="cross-site", content_type="text/plain"), 403, "cross_site_request"),
    (dict(origin="https://evil.example", content_type="text/plain"), 403, "cross_origin_request"),
    (dict(origin="null", content_type="application/x-www-form-urlencoded"), 403, "cross_origin_request"),
    (dict(fetch_site="cross-site"), 403, "cross_site_request"),
    (dict(origin="https://evil.example"), 403, "cross_origin_request"),
    (dict(origin="http://fans.nas.ace"), 403, "cross_origin_request"),           # wrong host for a direct request
    (dict(origin="https://10.37.10.159:30082"), 403, "cross_origin_request"),    # scheme mismatch, no XFP
    (dict(origin="http://10.37.10.159:30083"), 403, "cross_origin_request"),     # port mismatch
    (dict(origin=DIRECT, fetch_site="same-origin", content_type="text/plain"), 415, "unsupported_media_type"),
    (dict(content_type="text/plain"), 415, "unsupported_media_type"),
    (dict(content_type=None), 415, "unsupported_media_type"),
    (dict(content_type="multipart/form-data; boundary=x"), 415, "unsupported_media_type"),
])
def test_cross_site_and_non_json_writes_refused(harness, path, body, case, status, code):
    use, calls = harness
    use(configured())
    response = browser_post(path, body=body, **case)
    assert response.status_code == status
    assert response.get_json()["error"]["code"] == code
    assert calls == []


def test_front_door_cross_origin_refused_even_with_forwarded_proto(harness):
    use, calls = harness
    use(configured())
    response = browser_post("/api/profile/emergency", PROXY, host="fans.nas.ace", origin="https://evil.ace",
                            extra={"X-Forwarded-Proto": "https"}, body=b"{}")
    assert response.status_code == 403
    assert calls == []


def test_dashboard_posts_json_so_writes_pass_the_media_type_rule():
    javascript = (ROOT / "app/static/js/dashboard.js").read_text(encoding="utf-8")
    assert 'headers: { "Content-Type": "application/json" },' in javascript



# --- t_b3512932: Host allowlist against DNS rebinding ---------------------------------------

def test_house_resolvers_rebind_note_is_in_the_docstring():
    # The reason the check exists is recorded next to the setting.
    assert "10.37.10.159.nip.io" in access_policy.__doc__


@pytest.mark.parametrize("host, origin, extra", [
    # Rebinding: attacker page's name now resolves to the NAS; Origin == its own scheme://Host, Sec-Fetch-Site same-origin
    ("evil.example:30082", "http://evil.example:30082", None),
    ("10.37.10.159.nip.io:30082", "http://10.37.10.159.nip.io:30082", None),
    ("evil.example", "https://evil.example", {"X-Forwarded-Proto": "https"}),
    ("fans.nas.ace.evil.example", "http://fans.nas.ace.evil.example", None),
    ("10.37.10.159:30083", "http://10.37.10.159:30083", None),      # listed IP, other port
    ("10.37.10.159", "http://10.37.10.159", None),                  # listed IP entry carries a port
    ("www.fans.nas.ace:8443", "http://www.fans.nas.ace:8443", None),  # name entry w/o port: default ports only
    ("", None, None),
])
@pytest.mark.parametrize("path, body", [("/api/control", b'{"duty_percent": 50, "ttl_seconds": 60}'),
                                        ("/api/profile/emergency", b"{}"), ("/set/emergency", b"{}"),
                                        ("/pwm/255", b"{}"), ("/restart-container", b"{}")])
def test_rebinding_host_refused_on_every_write_route(harness, host, origin, extra, path, body):
    use, calls = harness
    use(configured())
    response = browser_post(path, host=host, origin=origin, fetch_site="same-origin" if origin else None,
                            extra=extra, body=body)
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "host_not_allowed"
    assert calls == []


@pytest.mark.parametrize("host, origin, extra", [
    ("10.37.10.159:30082", DIRECT, None),
    ("fans.nas.ace", FRONT_DOOR, {"X-Forwarded-Proto": "https"}),
    ("fans.nas.ace:443", FRONT_DOOR, {"X-Forwarded-Proto": "https"}),
    ("FANS.NAS.ACE.", "https://fans.nas.ace.", {"X-Forwarded-Proto": "https"}),
    ("www.fans.nas.ace", "https://www.fans.nas.ace", {"X-Forwarded-Proto": "https"}),
])
def test_listed_host_accepted(harness, host, origin, extra):
    use, calls = harness
    use(configured())
    response = browser_post("/api/control", PROXY, host=host, origin=origin, fetch_site="same-origin", extra=extra)
    assert response.status_code == 200, response.get_json()
    assert calls == [("control", 50, 60)]


def test_reads_not_host_checked(harness):
    use, _ = harness
    use(configured())
    response = server.app.test_client().get("/status", headers={"Host": "evil.example"},
                                            environ_base={"REMOTE_ADDR": TRUSTED})
    assert response.status_code == 200
    assert response.get_json()["access"]["host_allowlist"] == ["fans.nas.ace", "www.fans.nas.ace", "10.37.10.159:30082"]


@pytest.mark.parametrize("raw, expected", [
    ("fans.nas.ace", ("fans.nas.ace",)),
    ("fans.nas.ace,www.fans.nas.ace 10.37.10.159:30082", ("fans.nas.ace", "www.fans.nas.ace", "10.37.10.159:30082")),
    ("localhost:5002", ("localhost:5002",)),
])
def test_allowed_hosts_parse(raw, expected):
    assert access_policy.parse_allowed_hosts(raw) == expected


@pytest.mark.parametrize("raw", [",", "*.nas.ace", "Fans.nas.ace", "http://fans.nas.ace", "fans.nas.ace/",
                                 "fans.nas.ace:0", "fans.nas.ace:65536", "fans.nas.ace:", "[::1]:5002",
                                 "fans..nas.ace", "-fans.nas.ace", "fans.nas.ace,fans.nas.ace", "a_b.ace"])
def test_allowed_hosts_reject_malformed(raw):
    with pytest.raises(AccessPolicyError):
        access_policy.parse_allowed_hosts(raw)


def test_malformed_host_allowlist_stops_the_core_at_import():
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRUEFAN_")}
    run_env["TRUEFAN_ALLOWED_HOSTS"] = "*.nas.ace"
    result = subprocess.run([sys.executable, "-c", "import server"], cwd=APP_DIR, env=run_env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "TRUEFAN_ALLOWED_HOSTS" in result.stderr
