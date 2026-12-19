import json
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from .backend import BackendStatus


DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 900

# Idle floor (normal policy, nothing hot or cooling). The quiet profile is 22%; a deploy
# can raise it with TRUEFAN_IDLE_DUTY_PERCENT (config.py, 22-49). Cooling and hot stay
# 50% / 100% whatever the floor is.
DEFAULT_IDLE_DUTY = 22
COOLING_DUTY = 50

# Blind floor (owner ruling t_a20196d9, Discord 1583619817850798135): when the agent cannot
# see a required temperature for BLIND_GRACE_SECONDS in a row, it stops holding the last
# duty and runs at least BLIND_DUTY until a valid reading returns. The grace keeps a
# one-tick failure quiet: a container recreate (app.update) showed one blind tick and was
# normal 6 s later (2026-12-18 drill); the Studio watchdog took over 55 s after an agent loss.
BLIND_GRACE_SECONDS = 60
BLIND_DUTY = 50

# Warm step for drives (t_581e0a57): idle pool drives sat at 44-51 C for 15+ min on the
# 30% idle floor (2026-12-18 20:36-20:55 PT) because nothing acted between idle and the
# 50 C hot line. From DEFAULT_WARM_DRIVE_C the normal policy holds at least the warm duty,
# and drops back to idle only when the hottest drive is at or below warm - WARM_HYSTERESIS_C.
# Configured with TRUEFAN_DRIVE_WARM_C / TRUEFAN_WARM_DUTY_PERCENT (config.py).
DEFAULT_WARM_DRIVE_C = 45
DEFAULT_WARM_DUTY = 50
WARM_HYSTERESIS_C = 3

# Single source of truth for every temperature threshold.
# SAFETY thresholds (drive/cpu hot + recovery) drive the fan policy in evaluate();
# the display-only warm/hot tiers let the dashboard colour every sensor from ONE
# authoritative place (previously duplicated as magic numbers in dashboard.js).
# Per-device ranges are intentionally distinct — a CPU tolerates far more than an HDD.
#
# Drive numbers are spec-derived (owner ruling 2026-09-30, t_e859c8a0). Every device
# that feeds max_drive_c is rated to at least 60 C operating (drive-reported):
#   Seagate Exos X16 ST16000NM001G  5-60 C  (X16 SATA Product Manual, Operating temperature)
#   Seagate Exos X18 ST16000NM000J  5-60 C  (Exos X18 data sheet DS2045)
#   Intel D3-S4510 SSDSC2KB019T8     0-70 C
# DRIVE_SPEC_MAX_C is the LOWEST of those and bounds the whole fleet.
# Old values (rollback): hot 44 / warm 41 / recover 40. Recover 40 was below the
# measured fans-100% steady state (46 C, 2026-09-29), so a hot incident never cleared.
DRIVE_SPEC_MAX_C = 60
HOT_DRIVE_C = 50        # max drive above this -> hot (fans forced 100%); 10 C under spec
HOT_CPU_C = 70          # cpu above this -> hot
RECOVER_DRIVE_C = 45    # both must fall to/below these to clear a hot incident
RECOVER_CPU_C = 60
# Measured fans-100% drive max plateau (2026-09-29 19:4x-20:04 PT). Recovery must sit at
# or above it, or 100% fans can never bring the drives back under RECOVER_DRIVE_C.
FULL_FAN_STEADY_DRIVE_C = 45

# {sensor_key: {"warm": x, "hot": y}} — consumed by /status and the dashboard.
# drive/cpu "hot" mirror the safety numbers above (kept in sync via the refs below).
THRESHOLDS = {
    "max_drive_c": {"warm": 46, "hot": HOT_DRIVE_C},
    "cpu_c": {"warm": 61, "hot": HOT_CPU_C},
    "board_c": {"warm": 55, "hot": 70},
    "nvme_c": {"warm": 60, "hot": 75},
    "recover": {"drive": RECOVER_DRIVE_C, "cpu": RECOVER_CPU_C},
}


def _finite(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        reading = float(value)
    except (TypeError, ValueError):
        return None
    return reading if math.isfinite(reading) else None


def _is_hot(value, threshold) -> bool:
    reading = _finite(value)
    return reading is not None and reading > threshold


class SafetyLocked(RuntimeError):
    code = "safety_locked"

    def __init__(self, message: str) -> None:
        super().__init__(message)


@dataclass
class SafetyDecision:
    state: str
    effective_duty: int
    reason: str
    controls_locked: bool = False
    override_expires_at: Optional[float] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "state": self.state,
            "effective_duty": self.effective_duty,
            "reason": self.reason,
            "controls_locked": self.controls_locked,
            "override_expires_at": self.override_expires_at,
        }


class ControlStateStore:
    def __init__(self, path, *, clock=time.time) -> None:
        self.path = Path(path)
        self._clock = clock

    @staticmethod
    def default_state() -> Dict[str, object]:
        return {"version": 1, "previous_hot": False, "override": None}

    def load(self) -> Dict[str, object]:
        if not self.path.exists():
            return self.default_state()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {"version": 1, "previous_hot": True, "override": None}
        if not isinstance(data, dict):
            return {"version": 1, "previous_hot": True, "override": None}
        override = data.get("override")
        if not isinstance(override, dict):
            override = None
        else:
            duty = override.get("duty_percent")
            expires_at = override.get("expires_at")
            if (
                isinstance(duty, bool)
                or not isinstance(duty, int)
                or not 22 <= duty <= 100
                or isinstance(expires_at, bool)
                or not isinstance(expires_at, (int, float))
                or not math.isfinite(expires_at)
            ):
                override = None
        return {
            "version": 1,
            "previous_hot": bool(data.get("previous_hot", False)),
            "override": override,
        }

    def save(self, state: Dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.path.parent,
            prefix=".control-state.",
            delete=False,
        )
        temp_path = Path(handle.name)
        try:
            with handle:
                json.dump(state, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.path)
        finally:
            if temp_path.exists():
                temp_path.unlink()


class SafetyPolicy:
    def __init__(
        self,
        store: ControlStateStore,
        *,
        clock=time.time,
        idle_duty: int = DEFAULT_IDLE_DUTY,
        warm_drive_c: int = DEFAULT_WARM_DRIVE_C,
        warm_duty: int = DEFAULT_WARM_DUTY,
    ) -> None:
        if isinstance(idle_duty, bool) or not isinstance(idle_duty, int) or not 22 <= idle_duty < COOLING_DUTY:
            raise ValueError("idle_duty_out_of_range")
        if isinstance(warm_drive_c, bool) or not isinstance(warm_drive_c, int) or not 30 <= warm_drive_c <= HOT_DRIVE_C:
            raise ValueError("warm_drive_c_out_of_range")
        if isinstance(warm_duty, bool) or not isinstance(warm_duty, int) or not idle_duty <= warm_duty <= 100:
            raise ValueError("warm_duty_out_of_range")
        self.idle_duty = idle_duty
        self.warm_drive_c = warm_drive_c
        self.warm_recover_c = warm_drive_c - WARM_HYSTERESIS_C
        self.warm_duty = warm_duty
        # In memory: a restarted agent re-enters warm on its first reading at or above the line.
        self._warm = False
        self._store = store
        self._clock = clock
        self._state = store.load()
        self._lock = threading.RLock()
        # In memory on purpose: a restarted agent starts a fresh grace.
        self._blind_since: Optional[float] = None

    def _save(self) -> None:
        self._store.save(self._state)

    def _active_override(self, now: float) -> Optional[Dict[str, object]]:
        override = self._state.get("override")
        if not isinstance(override, dict):
            return None
        if float(override["expires_at"]) <= now:
            self._state["override"] = None
            self._save()
            return None
        return override

    @staticmethod
    def _required_temperatures(status: BackendStatus):
        temperatures = status.temperatures or {}
        return temperatures.get("cpu_c"), temperatures.get("max_drive_c")

    def evaluate(
        self,
        status: BackendStatus,
        *,
        requested_duty: Optional[int] = None,
        now: Optional[float] = None,
    ) -> SafetyDecision:
        with self._lock:
            current_time = self._clock() if now is None else now
            override = self._active_override(current_time)
            override_duty = int(override["duty_percent"]) if override else None
            override_expiry = float(override["expires_at"]) if override else None
            cpu_c, drive_c = self._required_temperatures(status)
            # The warm latch follows every drive reading, also while hot or cooling decide the
            # duty: a pool that goes idle -> 51 C -> 44 C has crossed the warm line and must
            # not drop to idle before it reads the recover line (Prism 8d689d931e6f).
            warm_reading = _finite(drive_c)
            if warm_reading is not None:
                if warm_reading >= self.warm_drive_c:
                    self._warm = True
                elif warm_reading <= self.warm_recover_c:
                    self._warm = False

            # A hot reading forces 100% even when another source failed. The sensor-failure
            # branch below only holds the current duty, so a failed drive read (TrueNAS WS
            # timeout under load) with a valid 90 C CPU reading used to leave the fans at 22%
            # (t_59d5e3a8; same class as nas-fan-watch t_dc2d8acf).
            if _is_hot(cpu_c, HOT_CPU_C) or _is_hot(drive_c, HOT_DRIVE_C):
                if not self._state.get("previous_hot"):
                    self._state["previous_hot"] = True
                    self._save()
                return SafetyDecision(
                    "hot",
                    100,
                    "hot_threshold",
                    controls_locked=requested_duty is None or requested_duty < 100,
                    override_expires_at=override_expiry,
                )

            if not status.sensor_ok or cpu_c is None or drive_c is None:
                if self._blind_since is None:
                    self._blind_since = current_time
                reason = "sensor_failure_fail_closed"
                if status.duty_percent is None:
                    effective = 100
                    locked = False
                else:
                    candidate = requested_duty if requested_duty is not None else override_duty
                    effective = status.duty_percent if candidate is None else max(status.duty_percent, candidate)
                    locked = requested_duty is not None and requested_duty < status.duty_percent
                    if current_time - self._blind_since >= BLIND_GRACE_SECONDS:
                        # Blind past the grace: do not hold a quiet duty we can no longer justify.
                        effective = max(effective, BLIND_DUTY)
                        reason = "sensor_failure_blind_floor"
                return SafetyDecision(
                    "sensor-failure",
                    effective,
                    reason,
                    controls_locked=locked or requested_duty is None,
                    override_expires_at=override_expiry,
                )

            self._blind_since = None  # sight is back: normal policy decides from here
            cpu_c = float(cpu_c)
            drive_c = float(drive_c)
            recovered = drive_c <= RECOVER_DRIVE_C and cpu_c <= RECOVER_CPU_C
            if self._state.get("previous_hot") and not recovered:
                candidate = requested_duty if requested_duty is not None else override_duty
                return SafetyDecision(
                    "cooling",
                    max(50, candidate or 50),
                    "cooling_band",
                    override_expires_at=override_expiry,
                )

            just_recovered = bool(self._state.get("previous_hot")) and recovered
            if just_recovered:
                self._state["previous_hot"] = False
                self._save()

            candidate = requested_duty if requested_duty is not None else override_duty
            if self._warm:
                return SafetyDecision(
                    "warm",
                    max(self.warm_duty, candidate if candidate is not None else self.warm_duty),
                    "warm_band",
                    override_expires_at=override_expiry,
                )
            return SafetyDecision(
                "normal",
                candidate if candidate is not None else self.idle_duty,
                "manual_override" if candidate is not None else ("recovered" if just_recovered else "normal_policy"),
                override_expires_at=override_expiry,
            )

    def request_override(
        self,
        status: BackendStatus,
        duty_percent: int,
        ttl_seconds: Optional[int] = None,
    ) -> SafetyDecision:
        if isinstance(duty_percent, bool) or not isinstance(duty_percent, int) or not 22 <= duty_percent <= 100:
            raise ValueError("duty_out_of_range")
        ttl = DEFAULT_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        if isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= MAX_TTL_SECONDS:
            raise ValueError("ttl_out_of_range")
        with self._lock:
            now = self._clock()
            decision = self.evaluate(status, requested_duty=duty_percent, now=now)
            if decision.state == "hot" and duty_percent < 100:
                raise SafetyLocked("Hot threshold requires 100% duty")
            if (
                decision.state == "sensor-failure"
                and status.duty_percent is not None
                and duty_percent < status.duty_percent
            ):
                raise SafetyLocked("Sensor failure forbids lowering known fan duty")
            expires_at = now + ttl
            self._state["override"] = {
                "duty_percent": duty_percent,
                "expires_at": expires_at,
            }
            self._save()
            decision.override_expires_at = expires_at
            return decision
