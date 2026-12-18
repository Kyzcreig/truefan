"""Blind floor (t_a20196d9, owner ruling Discord 1583619817850798135).

Before: a sensor failure held the last duty forever (often 22%). Now a failure that lasts
BLIND_GRACE_SECONDS drives at least BLIND_DUTY (50%) until a valid reading returns. A
one-tick failure, like the one a container recreate produces, never moves the fans.
"""
from truefan_control.ast2600 import percent_to_pwm
from truefan_control.backend import BackendStatus
from truefan_control.policy import BLIND_DUTY, BLIND_GRACE_SECONDS, ControlStateStore, SafetyPolicy
from truefan_control.service import ControlService


def _status(*, cpu=45, hdd=35, duty=22, sensor_ok=True):
    return BackendStatus(
        backend="fake",
        mode="manual" if duty is not None else "unknown",
        duty_percent=duty,
        pwm=percent_to_pwm(duty) if duty is not None else None,
        temperatures={"cpu_c": cpu, "drives_c": {"sda": hdd} if hdd is not None else {}, "max_drive_c": hdd},
        sensor_ok=sensor_ok,
    )


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _policy(tmp_path, clock):
    return SafetyPolicy(ControlStateStore(tmp_path / "s.json", clock=clock), clock=clock)


def test_constants_match_the_ruling():
    assert BLIND_DUTY == 50
    assert 30 <= BLIND_GRACE_SECONDS <= 90  # longer than a recreate (~6 s), about the drill's 55 s takeover


def test_blind_holds_within_grace_then_goes_to_50(tmp_path):
    clock = _Clock()
    policy = _policy(tmp_path, clock)
    first = policy.evaluate(_status(sensor_ok=False, hdd=None, duty=22))
    assert (first.state, first.effective_duty, first.reason) == ("sensor-failure", 22, "sensor_failure_fail_closed")
    clock.t += BLIND_GRACE_SECONDS - 1
    still = policy.evaluate(_status(sensor_ok=False, hdd=None, duty=22))
    assert still.effective_duty == 22
    clock.t += 1
    blind = policy.evaluate(_status(sensor_ok=False, hdd=None, duty=22))
    assert (blind.state, blind.effective_duty, blind.reason) == ("sensor-failure", 50, "sensor_failure_blind_floor")


def test_cpu_blind_too(tmp_path):
    clock = _Clock()
    policy = _policy(tmp_path, clock)
    policy.evaluate(_status(cpu=None, sensor_ok=False))
    clock.t += BLIND_GRACE_SECONDS
    assert policy.evaluate(_status(cpu=None, sensor_ok=False)).effective_duty == 50


def test_blind_never_lowers_a_higher_duty_and_unknown_duty_is_still_100(tmp_path):
    clock = _Clock()
    policy = _policy(tmp_path, clock)
    policy.evaluate(_status(sensor_ok=False, duty=100))
    clock.t += BLIND_GRACE_SECONDS * 3
    assert policy.evaluate(_status(sensor_ok=False, duty=100)).effective_duty == 100
    assert policy.evaluate(_status(sensor_ok=False, duty=None)).effective_duty == 100


def test_hot_reading_still_wins_while_blind(tmp_path):
    clock = _Clock()
    policy = _policy(tmp_path, clock)
    policy.evaluate(_status(sensor_ok=False, hdd=None))
    clock.t += BLIND_GRACE_SECONDS
    hot = policy.evaluate(_status(cpu=80, hdd=None, sensor_ok=False, duty=50))
    assert (hot.state, hot.effective_duty) == ("hot", 100)


def test_recovery_returns_to_normal_policy_and_resets_the_grace(tmp_path):
    clock = _Clock()
    policy = _policy(tmp_path, clock)
    policy.evaluate(_status(sensor_ok=False, hdd=None))
    clock.t += BLIND_GRACE_SECONDS
    assert policy.evaluate(_status(sensor_ok=False, hdd=None)).effective_duty == 50
    clock.t += 5
    back = policy.evaluate(_status(cpu=55, hdd=40, duty=50))
    assert (back.state, back.effective_duty, back.reason) == ("normal", 22, "normal_policy")
    # A new failure gets a full fresh grace.
    clock.t += 5
    assert policy.evaluate(_status(sensor_ok=False, hdd=None, duty=22)).effective_duty == 22
    clock.t += BLIND_GRACE_SECONDS - 1
    assert policy.evaluate(_status(sensor_ok=False, hdd=None, duty=22)).effective_duty == 22


def test_intermittent_failures_shorter_than_grace_never_trigger(tmp_path):
    clock = _Clock()
    policy = _policy(tmp_path, clock)
    for _ in range(40):  # 200 s of alternating blind / ok ticks at the 5 s interval
        assert policy.evaluate(_status(sensor_ok=False, hdd=None)).effective_duty == 22
        clock.t += 5
        assert policy.evaluate(_status()).effective_duty == 22
        clock.t += 5


class _Backend:
    """Scripted readings; records every duty write."""

    def __init__(self, script):
        self.script = list(script)
        self.duty = 22
        self.writes = []

    def status(self):
        kind = self.script.pop(0) if self.script else "ok"
        if kind == "blind":
            return _status(sensor_ok=False, hdd=None, duty=self.duty)
        return _status(duty=self.duty)

    def set_duty_percent(self, duty):
        self.writes.append(duty)
        self.duty = duty
        return _status(duty=duty)


def test_app_update_recreate_does_not_false_trigger(tmp_path):
    # app.update recreates truefan-control: a NEW process (fresh policy, same state file),
    # whose first tick was blind in the 2026-12-18 drill and normal 6 s later.
    clock = _Clock()
    old = ControlService(_Backend(["ok"] * 3), _policy(tmp_path, clock))
    for _ in range(3):
        old.tick()
        clock.t += 5
    clock.t += 6  # the gap while the container is recreated
    backend = _Backend(["blind", "ok", "ok"])
    new = ControlService(backend, _policy(tmp_path, clock))
    for _ in range(3):
        new.tick()
        clock.t += 5
    assert backend.writes == []  # duty stayed 22 throughout, nothing written


def test_service_sensors_blind_then_recover(tmp_path):
    clock = _Clock()
    ticks = int(BLIND_GRACE_SECONDS / 5) + 1  # blind for one grace at the 5 s interval
    backend = _Backend(["blind"] * (ticks + 2) + ["ok"])
    service = ControlService(backend, _policy(tmp_path, clock))
    for _ in range(ticks + 2):
        service.tick()
        clock.t += 5
    assert backend.writes == [50]
    assert service.status()["safety"]["reason"] == "sensor_failure_blind_floor"
    service.tick()  # sight returns
    assert backend.writes == [50, 22]
    assert service.status()["safety"]["reason"] == "normal_policy"


def test_blind_floor_with_a_30_idle_floor(tmp_path):
    clock = _Clock()
    policy = SafetyPolicy(ControlStateStore(tmp_path / "s.json", clock=clock), clock=clock, idle_duty=30)
    assert policy.evaluate(_status(sensor_ok=False, hdd=None, duty=30)).effective_duty == 30
    clock.t += BLIND_GRACE_SECONDS
    assert policy.evaluate(_status(sensor_ok=False, hdd=None, duty=30)).effective_duty == 50
    assert policy.evaluate(_status(duty=50)).effective_duty == 30
