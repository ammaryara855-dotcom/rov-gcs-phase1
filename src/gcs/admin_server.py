import json
import logging
import socket
import subprocess
import threading
from collections.abc import Callable
from typing import ClassVar

logger = logging.getLogger("gcs.admin.server")


class BottomsideAdminServer:
    """TCP admin server running on a dedicated port with a strict service whitelist."""

    SUPPORTED_COMMANDS: ClassVar[set[str]] = {
        "power_off",
        "reboot",
        "status",
        "restart_service",
    }

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 14560,
        allowed_services: list[str] | None = None,
        runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.allowed_services = set(allowed_services or ["bridge", "camera_streamer"])
        self._runner = runner or (
            lambda cmd: subprocess.run(cmd, capture_output=True, text=True, check=False)
        )
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.host, self.port))
        self._sock.listen(5)
        self._sock.settimeout(0.25)
        self._thread = threading.Thread(target=self._serve_loop, name="AdminServerThread", daemon=True)
        self._thread.start()
        logger.info("Bottomside AdminServer listening on %s:%s", self.host, self.port)

    def stop(self) -> None:
        self._stop_event.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)

    def handle_command(self, request: dict) -> dict:
        cmd = request.get("command")
        service = request.get("service")

        if cmd not in self.SUPPORTED_COMMANDS:
            return {"ok": False, "error": f"unsupported_command:{cmd}"}

        if cmd == "status":
            service_states = {
                svc: self._check_service_status(svc) for svc in sorted(self.allowed_services)
            }
            return {"ok": True, "command": "status", "services": service_states}

        if cmd == "restart_service":
            if not service or service not in self.allowed_services:
                return {"ok": False, "error": f"service_not_whitelisted:{service}"}
            res = self._runner(["systemctl", "restart", service])
            return {
                "ok": res.returncode == 0,
                "command": "restart_service",
                "service": service,
                "returncode": res.returncode,
            }

        if cmd == "reboot":
            res = self._runner(["sudo", "reboot"])
            return {"ok": res.returncode == 0, "command": "reboot", "returncode": res.returncode}

        if cmd == "power_off":
            res = self._runner(["sudo", "poweroff"])
            return {"ok": res.returncode == 0, "command": "power_off", "returncode": res.returncode}

        return {"ok": False, "error": "unhandled"}

    def _check_service_status(self, service: str) -> str:
        res = self._runner(["systemctl", "is-active", service])
        out = (res.stdout or "").strip()
        return out if out else ("active" if res.returncode == 0 else "inactive")

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                try:
                    req = json.loads(data.decode("utf-8").strip())
                    resp = self.handle_command(req)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    resp = {"ok": False, "error": f"bad_request:{exc}"}
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                logger.debug("Admin request from %s -> %s", addr, resp)