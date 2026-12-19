"""Warm step for drives (t_581e0a57).

Measured 2026-12-18 20:36-20:55 PT: twelve idle drives at 44-51 C for 15+ min while the
agent held its 30% idle floor and reported normal. From TRUEFAN_DRIVE_WARM_C (default 45)
the normal policy now holds at least TRUEFAN_WARM_DUTY_PERCENT (default 50) and returns
to idle at warm - 3. Hot, cooling and the blind floor are unchanged.
"""
import pytest

from truefan_control.ast2600 import percent_to_pwm
from truefan_control.backend import BackendStatus
from truefan_control.config import ConfigError, Settings
from truefan_control.policy import BLIND_GRACE_SECONDS, ControlStateStore, SafetyPolicy
from truefan_control.service import ControlService


def _status(*, cpu=45, hdd=35, duty=30, sensor_ok=True):
    return BackendStatus(
        backend="fake",
        mode="manual" if duty is not None else "unknown",
        duty_percent=duty,
        pwm=percent_to_pwm(duty) if duty is not None else None,
        temperatures={"cpu_c": cpu, "drives_c": {"sda": hdd}, "max_drive_c": hdd},
        sensor_ok=sensor_ok,
    )


def _policy(tmp_path, **kwargs):
    return SafetyPolicy(ControlStateStore(tmp_path / "s.json"), idle_duty=30, **kwargs)


def _env(tmp_path, **extra):
    secret = tmp_path / "agent"
    secret.write_text("tok")
    env = {"TRUEFAN_AGENT_SECRET_FILE": str(secret)}
    env.update(extra)
    return env


def _step(policy, hdd, **kw):
    d = policy.evaluate(_status(hdd=hdd, **kw))
    return d.state, d.effective_duty


def test_band_edges_rising_then_falling(tmp_path):
    policy = _policy(tmp_path)
    assert _step(policy, 44) == ("normal", 30)
    assert _step(policy, 45) == ("warm", 50)
    assert _step(policy, 49) == ("warm", 50)  # the 2026-12-18 case: no longer idle at 49 C
    assert _step(policy, 47) == ("warm", 50)  # falling
    assert _step(policy, 43) == ("warm", 50)  # falling, still above recover 42
    assert _step(policy, 42) == ("normal", 30)  # recover line
    assert _step(policy, 44) == ("normal", 30)  # rising again, under the warm line


def test_warm_reason_and_status_state(tmp_path):
    d = _policy(tmp_path).evaluate(_status(hdd=46))
    assert (d.state, d.reason, d.controls_locked) == ("warm", "warm_band", False)


def test_hot_still_wins_over_warm(tmp_path):
    policy = _policy(tmp_path)
    assert _step(policy, 46) == ("warm", 50)
    assert _step(policy, 51) == ("hot", 100)
    assert _step(policy, 47, duty=100) == ("cooling", 50)
    # CPU hot with drives in the warm band is still hot.
    assert _step(_policy(tmp_path / "b"), 46, cpu=71) == ("hot", 100)


def test_blind_still_holds_its_floor(tmp_path):
    now = [100.0]
    policy = SafetyPolicy(ControlStateStore(tmp_path / "s.json"), clock=lambda: now[0], idle_duty=30)
    assert _step(policy, 46) == ("warm", 50)
    held = policy.evaluate(_status(sensor_ok=False, duty=30))
    assert (held.state, held.effective_duty) == ("sensor-failure", 30)
    now[0] += BLIND_GRACE_SECONDS
    blind = policy.evaluate(_status(sensor_ok=False, duty=30))
    assert (blind.state, blind.effective_duty, blind.reason) == ("sensor-failure", 50, "sensor_failure_blind_floor")


def test_override_is_floored_at_warm_duty_and_can_go_higher(tmp_path):
    policy = _policy(tmp_path)
    assert policy.request_override(_status(hdd=46), 30, 60).effective_duty == 50
    assert policy.request_override(_status(hdd=46), 80, 60).effective_duty == 80


def test_custom_warm_line_and_duty(tmp_path):
    policy = _policy(tmp_path, warm_drive_c=40, warm_duty=60)
    assert _step(policy, 39) == ("normal", 30)
    assert _step(policy, 40) == ("warm", 60)
    assert _step(policy, 38) == ("warm", 60)
    assert _step(policy, 37) == ("normal", 30)


def test_env_defaults_and_values(tmp_path):
    s = Settings.from_env(environ=_env(tmp_path))
    assert (s.warm_drive_c, s.warm_duty_percent) == (45, 50)
    s = Settings.from_env(environ=_env(tmp_path, TRUEFAN_DRIVE_WARM_C="43", TRUEFAN_WARM_DUTY_PERCENT="60"))
    assert (s.warm_drive_c, s.warm_duty_percent) == (43, 60)


@pytest.mark.parametrize(
    "extra",
    [
        {"TRUEFAN_DRIVE_WARM_C": "29"},
        {"TRUEFAN_DRIVE_WARM_C": "51"},
        {"TRUEFAN_DRIVE_WARM_C": "45.5"},
        {"TRUEFAN_DRIVE_WARM_C": "warm"},
        {"TRUEFAN_WARM_DUTY_PERCENT": "101"},
        {"TRUEFAN_WARM_DUTY_PERCENT": "abc"},
        {"TRUEFAN_WARM_DUTY_PERCENT": "21"},
        {"TRUEFAN_IDLE_DUTY_PERCENT": "40", "TRUEFAN_WARM_DUTY_PERCENT": "35"},  # below idle
    ],
)
def test_invalid_setting_stops_the_agent_at_start(tmp_path, extra):
    with pytest.raises(ConfigError):
        Settings.from_env(environ=_env(tmp_path, **extra))


@pytest.mark.parametrize("kwargs", [{"warm_drive_c": 51}, {"warm_drive_c": True}, {"warm_duty": 29}, {"warm_duty": 101}])
def test_policy_rejects_bad_warm_values(tmp_path, kwargs):
    with pytest.raises(ValueError):
        _policy(tmp_path, **kwargs)


class _Backend:
    def __init__(self, hdd):
        self.writes = []
        self.duty = 30
        self.hdd = hdd

    def status(self):
        return _status(hdd=self.hdd, duty=self.duty)

    def set_duty_percent(self, duty):
        self.writes.append(duty)
        self.duty = duty
        return _status(hdd=self.hdd, duty=duty)


def test_service_writes_warm_duty_and_publishes_it(tmp_path):
    backend = _Backend(hdd=49)
    published = ControlService(backend, _policy(tmp_path)).tick()
    assert backend.writes == [50]
    assert published["safety"]["state"] == "warm"
    assert published["thresholds"]["warm_drive_c"] == 45
    assert published["thresholds"]["warm_duty_percent"] == 50


def test_warm_latch_survives_hot_and_cooling(tmp_path):
    # Prism 8d689d931e6f: idle straight to hot, cool to 44 C -> warm, not idle; 42 C -> idle.
    policy = _policy(tmp_path)
    assert _step(policy, 40) == ("normal", 30)
    assert _step(policy, 51) == ("hot", 100)
    assert _step(policy, 46) == ("cooling", 50)
    assert _step(policy, 44) == ("warm", 50)
    assert _step(policy, 43) == ("warm", 50)
    assert _step(policy, 42) == ("normal", 30)


def test_warm_latch_set_by_hot_cpu_with_warm_drives(tmp_path):
    # Latch follows the drive reading even when the CPU alone decides hot.
    policy = _policy(tmp_path)
    assert _step(policy, 46, cpu=75) == ("hot", 100)
    assert _step(policy, 44, cpu=50) == ("warm", 50)
