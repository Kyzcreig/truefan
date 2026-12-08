import json
import ssl
import threading
import time
from typing import Callable, Dict, Optional


class SensorSourceError(RuntimeError):
    """A sanitized TrueNAS sensor failure."""


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    try:
        import websocket
    except ImportError:  # pragma: no cover - websocket-client is a runtime requirement
        return False
    return isinstance(exc, websocket.WebSocketTimeoutException)


class TrueNasTemperatureClient:
    """Reads drive temperatures over ONE authenticated TrueNAS websocket.

    The middleware runs every call as a detached task and registers a session's
    logout-on-close callback only when auth.login_ex FINISHES. A socket closed
    while the login is still running therefore leaves a session (and a utmp
    "user") that nothing ever removes. So: log in once and reuse the connection,
    and never close a socket whose login is still in flight; park it and collect
    the login reply on the next poll. After the login has answered, closing is
    safe (the middleware logs the session out on close).
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        verify_tls: bool = True,
        timeout_seconds: float = 4.0,
        login_grace_seconds: float = 120.0,
        connector: Optional[Callable] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = f"wss://{host}/api/current"
        self._username = username
        self._password = password
        self._verify_tls = verify_tls
        self._timeout_seconds = timeout_seconds
        self._login_grace_seconds = login_grace_seconds
        self._connector = connector
        self._clock = clock
        self._lock = threading.Lock()
        self._socket = None
        self._authenticated = False
        self._pending_login: Optional[tuple] = None  # (request_id, give_up_at)
        self._next_id = 0

    def _connect(self):
        connector = self._connector
        if connector is None:
            import websocket

            connector = websocket.create_connection
        return connector(
            self._url,
            timeout=self._timeout_seconds,
            sslopt={"cert_reqs": ssl.CERT_REQUIRED if self._verify_tls else ssl.CERT_NONE},
        )

    def _request_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _send(self, request_id: int, method: str, params) -> None:
        self._socket.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        )

    def _recv_result(self, request_id: int):
        # Skip notifications and late replies to earlier requests on this socket.
        for _ in range(64):
            raw = self._socket.recv()
            try:
                response = json.loads(raw)
            except Exception as exc:
                raise SensorSourceError("truenas_invalid_response") from exc
            if not isinstance(response, dict):
                raise SensorSourceError("truenas_invalid_response")
            if response.get("id") != request_id:
                continue
            if response.get("error") is not None:
                raise SensorSourceError("truenas_rpc_failed")
            if "result" not in response:
                raise SensorSourceError("truenas_invalid_response")
            return response["result"]
        raise SensorSourceError("truenas_invalid_response")

    def close(self) -> None:
        """Close the connection. Only call when no login is in flight."""
        socket = self._socket
        self._socket = None
        self._authenticated = False
        self._pending_login = None
        if socket is not None:
            try:
                socket.close()
            except Exception:
                pass

    def _finish_login(self) -> None:
        request_id, give_up_at = self._pending_login
        try:
            result = self._recv_result(request_id)
        except SensorSourceError:
            self.close()  # the login answered (with an error): no session to leak
            raise SensorSourceError("truenas_auth_failed")
        except Exception as exc:
            if _is_timeout(exc) and self._clock() < give_up_at:
                # Login still running in the middleware: keep the socket open.
                raise SensorSourceError("truenas_login_pending") from exc
            self.close()
            raise SensorSourceError("truenas_connect_failed") from exc
        self._pending_login = None
        succeeded = result is True or (
            isinstance(result, dict) and result.get("response_type") == "SUCCESS"
        )
        if not succeeded:
            self.close()
            raise SensorSourceError("truenas_auth_failed")
        self._authenticated = True

    def _ensure_authenticated(self) -> None:
        if self._authenticated:
            return
        if self._pending_login is None:
            try:
                self._socket = self._connect()
            except Exception as exc:
                self._socket = None
                raise SensorSourceError("truenas_connect_failed") from exc
            request_id = self._request_id()
            self._pending_login = (request_id, self._clock() + self._login_grace_seconds)
            try:
                self._send(
                    request_id,
                    "auth.login_ex",
                    [
                        {
                            "mechanism": "PASSWORD_PLAIN",
                            "username": self._username,
                            "password": self._password,
                        }
                    ],
                )
            except Exception as exc:
                self.close()
                raise SensorSourceError("truenas_connect_failed") from exc
        self._finish_login()

    def _read_temperatures(self):
        request_id = self._request_id()
        try:
            self._send(request_id, "disk.temperatures", [[]])
            return self._recv_result(request_id)
        except Exception as exc:
            # Logged in, so closing logs the session out on the middleware side.
            self.close()
            if isinstance(exc, SensorSourceError):
                raise
            raise SensorSourceError("truenas_read_failed") from exc

    def fetch(self) -> Dict[str, object]:
        with self._lock:
            self._ensure_authenticated()
            temperatures = self._read_temperatures()

        if not isinstance(temperatures, dict):
            raise SensorSourceError("truenas_invalid_temperatures")

        drives: Dict[str, float] = {}
        for name, raw_value in temperatures.items():
            if isinstance(raw_value, bool) or raw_value is None:
                continue
            try:
                drives[str(name)] = float(raw_value)
            except (TypeError, ValueError):
                continue

        hdd_values = [value for name, value in drives.items() if "nvme" not in name.lower()]
        nvme_values = [value for name, value in drives.items() if "nvme" in name.lower()]
        return {
            "drives_c": drives,
            "max_drive_c": max(hdd_values) if hdd_values else None,
            "nvme_c": max(nvme_values) if nvme_values else None,
        }
