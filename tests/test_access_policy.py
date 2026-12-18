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
    assert get("/status", TRUSTED).get_json()["access"] == {"write_token_required": True, "source_allowlist": []}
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

def token_off():
    return AccessPolicy.from_env({"TRUEFAN_ALLOWED_SOURCES": "10.37.10.0/24", "TRUEFAN_UI_WRITE_TOKEN_REQUIRED": "false"})


def test_token_off_trusted_control_accepted_without_token(harness):
    use, calls = harness
    use(token_off())
    response = post("/api/control", TRUSTED)
    assert response.status_code == 200
    assert response.get_json()["data"]["effective_duty"] == 50
    assert post("/api/profile/emergency", PROXY, json={"ttl_seconds": 120}).status_code == 200
    assert calls == [("control", 50, 60), ("profile", "emergency", 120)]
    assert get("/status", TRUSTED).get_json()["access"] == {
        "write_token_required": False, "source_allowlist": ["10.37.10.0/24"]}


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
