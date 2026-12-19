"""Configurable idle floor (t_a20196d9: owner approved a 30% trial over the 22% quiet floor).

The floor only moves the normal-policy duty. Hot (100%), cooling (50%), the sensor-failure
hold and the 22-100 override range are unchanged, whatever the floor is.
"""
import pytest

from truefan_control.ast2600 import percent_to_pwm
from truefan_control.backend import BackendStatus
from truefan_control.config import ConfigError, Settings
from truefan_control.policy import ControlStateStore, SafetyPolicy
from truefan_control.service import ControlService


def _status(*, cpu=45, hdd=35, duty=22, sensor_ok=True):
    return BackendStatus(
        backend="fake",
        mode="manual" if duty is not None else "unknown",
        duty_percent=duty,
        pwm=percent_to_pwm(duty) if duty is not None else None,
        temperatures={"cpu_c": cpu, "drives_c": {"sda": hdd}, "max_drive_c": hdd},
        sensor_ok=sensor_ok,
    )


def _policy(tmp_path, idle=30, now=100.0):
    return SafetyPolicy(ControlStateStore(tmp_path / "s.json", clock=lambda: now), clock=lambda: now, idle_duty=idle)


def _env(tmp_path, **extra):
    secret = tmp_path / "agent"
    secret.write_text("tok")
    env = {"TRUEFAN_AGENT_SECRET_FILE": str(secret)}
    env.update(extra)
    return env


def test_default_floor_is_still_22(tmp_path):
    policy = SafetyPolicy(ControlStateStore(tmp_path / "s.json"))
    assert policy.evaluate(_status()).effective_duty == 22
    assert Settings.from_env(environ=_env(tmp_path)).idle_duty_percent == 22


def test_env_sets_floor_30(tmp_path):
    settings = Settings.from_env(environ=_env(tmp_path, TRUEFAN_IDLE_DUTY_PERCENT="30"))
    assert settings.idle_duty_percent == 30


@pytest.mark.parametrize("raw", ["21", "50", "100", "0", "abc", "30.5"])
def test_env_floor_out_of_range_refuses_to_start(tmp_path, raw):
    with pytest.raises(ConfigError):
        Settings.from_env(environ=_env(tmp_path, TRUEFAN_IDLE_DUTY_PERCENT=raw))


def test_floor_30_normal_policy_and_steps_unchanged(tmp_path):
    policy = _policy(tmp_path, idle=30)
    normal = policy.evaluate(_status(cpu=55, hdd=40, duty=22))
    assert (normal.state, normal.effective_duty, normal.reason) == ("normal", 30, "normal_policy")
    hot = policy.evaluate(_status(cpu=71, hdd=40, duty=30))
    assert (hot.state, hot.effective_duty) == ("hot", 100)
    cooling = policy.evaluate(_status(cpu=65, hdd=40, duty=100))
    assert (cooling.state, cooling.effective_duty) == ("cooling", 50)
    recovered = policy.evaluate(_status(cpu=60, hdd=42, duty=50))  # 45 is the warm band (t_581e0a57)
    assert (recovered.state, recovered.effective_duty, recovered.reason) == ("normal", 30, "recovered")
    drive_hot = policy.evaluate(_status(cpu=40, hdd=51, duty=30))
    assert (drive_hot.state, drive_hot.effective_duty) == ("hot", 100)


def test_floor_does_not_change_sensor_failure_hold(tmp_path):
    policy = _policy(tmp_path, idle=30)
    held = policy.evaluate(_status(sensor_ok=False, duty=30))
    assert (held.state, held.effective_duty) == ("sensor-failure", 30)


def test_override_range_unchanged(tmp_path):
    policy = _policy(tmp_path, idle=30)
    decision = policy.request_override(_status(duty=30), 22, 60)
    assert decision.effective_duty == 22


@pytest.mark.parametrize("bad", [21, 50, True])
def test_policy_rejects_out_of_range_floor(tmp_path, bad):
    with pytest.raises(ValueError):
        _policy(tmp_path, idle=bad)


class _Backend:
    def __init__(self):
        self.writes = []
        self.duty = 22

    def status(self):
        return _status(duty=self.duty)

    def set_duty_percent(self, duty):
        self.writes.append(duty)
        self.duty = duty
        return _status(duty=duty)


def test_service_writes_floor_and_publishes_it(tmp_path):
    backend = _Backend()
    service = ControlService(backend, _policy(tmp_path, idle=30))
    published = service.tick()
    assert backend.writes == [30]
    assert published["thresholds"]["idle_duty_percent"] == 30
    assert published["safety"]["effective_duty"] == 30
    service.tick()
    assert backend.writes == [30]  # steady state: no rewrite
