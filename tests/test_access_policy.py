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
TRUSTED_ONLY = AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24"})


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
def harness(tmp_path, monkeypatch):
    ui_file = tmp_path / "ui-token"
    ui_file.write_text("ui-only\n", encoding="utf-8")
    monkeypatch.setenv("TRUEFAN_UI_WRITE_TOKEN_FILE", str(ui_file))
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


def post(path, source, token=None, json=None, headers=None):
    all_headers = dict(headers or {})
    all_headers.setdefault("Host", "10.37.10.159:30082")  # the NAS's direct address, as the Studio watchdog uses
    if token:
        all_headers["Authorization"] = f"Bearer {token}"
    return server.app.test_client().post(path, json=json if json is not None else {"duty_percent": 50, "ttl_seconds": 60},
                                          headers=all_headers, environ_base={"REMOTE_ADDR": source})


def get(path, source, headers=None):
    return server.app.test_client().get(path, headers=headers or {}, environ_base={"REMOTE_ADDR": source})


# --- toggle ON (today's behaviour) -------------------------------------------------------------------------------

def test_default_policy_is_todays_behaviour_token_required_and_any_source(harness):
    use, calls = harness
    use(AccessPolicy.from_env({}))
    assert post("/api/control", TRUSTED).status_code == 401
    assert post("/api/control", IOT).status_code == 401
    assert post("/api/control", TRUSTED, token="wrong").status_code == 403
    assert post("/api/control", TRUSTED, token="ui-only").status_code == 200
    assert get("/status", IOT).status_code == 200
    assert get("/status", TRUSTED).get_json()["access"] == {"write_token_required": True, "source_allowlist": [],
                                                                     "host_allowlist": []}
    assert calls == [("control", 50, 60)]


def test_token_on_with_allowlist_still_401_without_token_from_trusted(harness):
    use, calls = harness
    use(TRUSTED_ONLY)
    response = post("/api/control", TRUSTED)
    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "missing_token"
    assert post("/api/profile/emergency", TRUSTED).status_code == 401
    assert post("/api/control", TRUSTED, token="ui-only").status_code == 200
    assert calls == [("control", 50, 60)]


@pytest.mark.parametrize("source", [IOT, GUEST, CAMERAS, LAB, DEFAULT_NET, DOCKER_BRIDGE])
def test_token_on_non_trusted_refused_even_with_the_right_token(harness, source):
    use, calls = harness
    use(TRUSTED_ONLY)
    response = post("/api/control", source, token="ui-only")
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "source_not_allowed"
    assert calls == []


# --- toggle OFF ---------------------------------------------------------------------------------------------------

LIVE_HOSTS = "fans.nas.ace, www.fans.nas.ace, 10.37.10.159:30082"


def token_off(hosts=LIVE_HOSTS):
    return AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24", "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false",
                                  "TRUEFAN_ALLOWED_HOSTS": hosts})


def test_token_off_trusted_control_accepted_without_token(harness):
    use, calls = harness
    use(token_off())
    response = post("/api/control", TRUSTED)
    assert response.status_code == 200
    assert response.get_json()["data"]["effective_duty"] == 50
    assert post("/api/profile/emergency", PROXY, json={"ttl_seconds": 120}).status_code == 200
    assert calls == [("control", 50, 60), ("profile", "emergency", 120)]
    assert get("/status", TRUSTED).get_json()["access"] == {
        "write_token_required": False, "source_allowlist": ["10.37.10.0/24"],
        "host_allowlist": ["fans.nas.ace", "www.fans.nas.ace", "10.37.10.159:30082"]}


@pytest.mark.parametrize("source", [IOT, GUEST, CAMERAS, LAB, DEFAULT_NET, DOCKER_BRIDGE, "::ffff:10.37.20.31", "fe80::1"])
def test_token_off_non_trusted_refused_for_writes_and_views(harness, source):
    use, calls = harness
    use(token_off())
    assert post("/api/control", source).status_code == 403
    assert post("/api/profile/emergency", source).status_code == 403
    assert post("/pwm/255", source).status_code == 403
    for path in ("/", "/status", "/api", "/sensors", "/static/style.css", "/no-such-page"):
        assert get(path, source).status_code == 403, path
    assert calls == []


def test_forwarded_headers_cannot_claim_a_trusted_address(harness):
    use, calls = harness
    use(token_off())
    spoof = {"X-Forwarded-For": TRUSTED, "X-Real-IP": TRUSTED, "Forwarded": f"for={TRUSTED}"}
    assert post("/api/control", IOT, headers=spoof).status_code == 403
    assert get("/status", LAB, headers=spoof).status_code == 403
    assert calls == []


def test_token_off_keeps_bounds_and_ttl_limits(harness):
    use, calls = harness
    use(token_off())
    assert post("/api/control", TRUSTED, json={"duty_percent": 21, "ttl_seconds": 60}).status_code == 400
    assert post("/api/control", TRUSTED, json={"duty_percent": 101, "ttl_seconds": 60}).status_code == 400
    assert post("/api/control", TRUSTED, json={"duty_percent": 50, "ttl_seconds": 901}).status_code == 400
    assert post("/api/profile/emergency", TRUSTED, json={"ttl_seconds": 0}).status_code == 400
    assert calls == []


def test_token_off_preserves_agent_safety_lock(harness, monkeypatch):
    use, _calls = harness
    use(token_off())
    monkeypatch.setattr(server, "agent_request_control", lambda duty, ttl: {
        "ok": False, "status_code": 409, "error": "HTTP 409",
        "data": {"ok": False, "data": None, "error": {"code": "safety_locked", "message": "Hot threshold requires 100% duty"}}})
    response = post("/api/control", TRUSTED, json={"duty_percent": 22, "ttl_seconds": 60})
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "safety_locked"


def test_token_off_without_allowlist_fails_closed_to_token_required(harness):
    use, calls = harness
    policy = AccessPolicy.from_env({"TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"})
    assert policy.write_token_required is True
    use(policy)
    assert post("/api/control", TRUSTED).status_code == 401
    assert post("/api/control", IOT).status_code == 401
    assert calls == []


def test_loopback_healthcheck_always_admitted(harness):
    use, _calls = harness
    use(token_off())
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


@pytest.mark.parametrize("raw, expected", [(None, True), ("", True), ("true", True), ("TRUE", True), ("1", True),
                                           ("false", False), ("off", False), ("0", False)])
def test_token_required_parse(raw, expected):
    assert access_policy.parse_token_required(raw) is expected


def test_token_required_rejects_unknown_value():
    with pytest.raises(AccessPolicyError):
        access_policy.parse_token_required("nope")


@pytest.mark.parametrize("env", [{"TRUEFAN_ALLOWED_SOURCES": "10.37.10.5/24"}, {"TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "maybe"}])
def test_malformed_setting_stops_the_core_at_import(env):
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRUEFAN_")}
    run_env.update(env)
    result = subprocess.run([sys.executable, "-c", "import server"], cwd=APP_DIR, env=run_env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "AccessPolicyError" in result.stderr


def test_dashboard_drops_the_token_field_and_header_only_when_the_server_says_so():
    javascript = (ROOT / "app/static/js/dashboard.js").read_text(encoding="utf-8")
    assert "access.write_token_required !== false" in javascript  # unknown/missing = token required
    assert "if (writeTokenRequired) {" in javascript
    assert "authRow.hidden = !writeTokenRequired" in javascript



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


# --- Prism 3a236b919d68: token-off only behind networks no broader than /8 (IPv4) or /16 (IPv6) ------------------

@pytest.mark.parametrize("sources", ["0.0.0.0/0,::/0", "0.0.0.0/0", "::/0", "0.0.0.0/1,128.0.0.0/1", "10.0.0.0/7",
                                     "10.37.10.0/24,fd00::/15", "2000::/3"])
def test_token_off_refused_at_startup_when_an_entry_is_too_broad(sources):
    with pytest.raises(AccessPolicyError, match="too broad"):
        AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": sources, "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"})


@pytest.mark.parametrize("sources", ["10.0.0.0/8", "10.37.10.0/24", "10.37.10.18/32", "fd00::/16", "fd00:37::/64",
                                     "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"])
def test_token_off_accepted_behind_networks_of_slash8_or_narrower(sources):
    policy = AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": sources, "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false",
                                    "TRUEFAN_ALLOWED_HOSTS": "fans.nas.ace"})
    assert policy.write_token_required is False


@pytest.mark.parametrize("sources", ["0.0.0.0/0,::/0", "0.0.0.0/1"])
def test_broad_allowlist_with_token_on_is_still_allowed(sources):
    policy = AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": sources})
    assert policy.write_token_required is True


def test_token_off_too_broad_stops_the_core_at_import():
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRUEFAN_")}
    run_env.update({"TRUEFAN_ALLOWED_SOURCES": "0.0.0.0/0,::/0", "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"})
    result = subprocess.run([sys.executable, "-c", "import server"], cwd=APP_DIR, env=run_env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "too broad" in result.stderr


# --- Prism 5d34af72ef5f: no framing by another origin ---------------------------------------------------------

@pytest.mark.parametrize("policy_env", [{}, {"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24",
                                             "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"}])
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
    use(token_off())
    response = get("/", IOT)
    assert response.status_code == 403
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"


# --- Operator finding: cross-site writes refused while the token is off ----------------------------------------

DIRECT = "http://10.37.10.159:30082"
FRONT_DOOR = "https://fans.nas.ace"


def browser_post(path, source=TRUSTED, *, host="10.37.10.159:30082", base=DIRECT, origin=None, fetch_site=None,
                 content_type="application/json", body=b'{"duty_percent": 50, "ttl_seconds": 60}', extra=None,
                 token=None):
    headers = {"Host": host}
    if origin is not None:
        headers["Origin"] = origin
    if fetch_site is not None:
        headers["Sec-Fetch-Site"] = fetch_site
    if content_type is not None:
        headers["Content-Type"] = content_type
    if token:
        headers["Authorization"] = f"Bearer {token}"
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
def test_token_off_same_origin_and_script_writes_accepted(harness, case):
    use, calls = harness
    use(token_off())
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
def test_token_off_cross_site_and_non_json_writes_refused(harness, path, body, case, status, code):
    use, calls = harness
    use(token_off())
    response = browser_post(path, body=body, **case)
    assert response.status_code == status
    assert response.get_json()["error"]["code"] == code
    assert calls == []


def test_token_off_front_door_cross_origin_refused_even_with_forwarded_proto(harness):
    use, calls = harness
    use(token_off())
    response = browser_post("/api/profile/emergency", PROXY, host="fans.nas.ace", origin="https://evil.ace",
                            extra={"X-Forwarded-Proto": "https"}, body=b"{}")
    assert response.status_code == 403
    assert calls == []


@pytest.mark.parametrize("case", [
    dict(origin="https://evil.example", fetch_site="cross-site", content_type="text/plain"),
    dict(content_type=None),
    dict(),
])
def test_token_on_mode_unchanged_by_the_cross_site_rules(harness, case):
    use, calls = harness
    use(TRUSTED_ONLY)
    # No token -> 401 as today, whatever the browser headers say.
    response = browser_post("/api/control", **case)
    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "missing_token"
    # A token client is served as today: Origin / Sec-Fetch-Site / Content-Type are not consulted with the token on.
    response = browser_post("/api/profile/emergency", token="ui-only", body=b"", **case)
    assert response.status_code == 200
    assert calls == [("profile", "emergency", 300)]


def test_token_on_ignores_cross_site_rules_for_default_policy(harness):
    use, calls = harness
    use(AccessPolicy.from_env({}))
    response = browser_post("/api/profile/cooling", IOT, origin="https://evil.example", fetch_site="cross-site",
                            content_type="text/plain", token="ui-only", body=b"")
    assert response.status_code == 200
    assert calls == [("profile", "cooling", 300)]


def test_dashboard_posts_json_so_token_off_writes_pass_the_media_type_rule():
    javascript = (ROOT / "app/static/js/dashboard.js").read_text(encoding="utf-8")
    assert 'const headers = { "Content-Type": "application/json" };' in javascript



# --- t_b3512932: Host allowlist against DNS rebinding for token-free writes ---------------------------------------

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
def test_token_off_rebinding_host_refused_on_every_write_route(harness, host, origin, extra, path, body):
    use, calls = harness
    use(token_off())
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
def test_token_off_listed_host_accepted(harness, host, origin, extra):
    use, calls = harness
    use(token_off())
    response = browser_post("/api/control", PROXY, host=host, origin=origin, fetch_site="same-origin", extra=extra)
    assert response.status_code == 200, response.get_json()
    assert calls == [("control", 50, 60)]


def test_token_off_reads_not_host_checked(harness):
    use, _ = harness
    use(token_off())
    response = server.app.test_client().get("/status", headers={"Host": "evil.example"},
                                            environ_base={"REMOTE_ADDR": TRUSTED})
    assert response.status_code == 200
    assert response.get_json()["access"]["host_allowlist"] == ["fans.nas.ace", "www.fans.nas.ace", "10.37.10.159:30082"]


def test_token_on_ignores_the_host_allowlist(harness):
    use, calls = harness
    use(AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24", "TRUEFAN_ALLOWED_HOSTS": "fans.nas.ace"}))
    assert browser_post("/api/control", host="evil.example").status_code == 401
    assert browser_post("/api/control", host="evil.example", token="ui-only").status_code == 200
    assert calls == [("control", 50, 60)]


@pytest.mark.parametrize("hosts", [None, "", "   "])
def test_token_off_without_host_allowlist_fails_closed_to_token_required(harness, hosts):
    use, calls = harness
    env = {"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24", "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"}
    if hosts is not None:
        env["TRUEFAN_ALLOWED_HOSTS"] = hosts
    policy = AccessPolicy.from_env(env)
    assert policy.write_token_required is True
    use(policy)
    response = browser_post("/api/control", origin=DIRECT, fetch_site="same-origin")
    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "missing_token"
    assert calls == []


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
