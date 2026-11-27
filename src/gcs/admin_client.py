import json
import logging
import socket
from typing import Any

from gcs.events import Event, EventBus

logger = logging.getLogger("gcs.admin.client")


class AdminClient:
    """Sends administrative commands over a dedicated TCP port and publishes responses."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 14560,
        timeout_s: float = 2.0,
        event_bus: EventBus | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self.event_bus = event_bus

    def send_command(self, command: str, service: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"command": command}
        if service is not None:
            payload["service"] = service

        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_s) as sock:
                sock.settimeout(self.timeout_s)
                sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))

                chunks = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break

            raw = b"".join(chunks).decode("utf-8").strip()
            response = json.loads(raw) if raw else {"ok": False, "error": "empty_response"}
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            response = {"ok": False, "error": str(exc)}
            logger.warning("Admin command '%s' failed: %s", command, exc)

        if self.event_bus is not None:
            self.event_bus.publish(Event(name="admin.response", payload=response))
        return response

    def status(self) -> dict[str, Any]:
        return self.send_command("status")

    def restart_service(self, service: str) -> dict[str, Any]:
        return self.send_command("restart_service", service=service)

    def reboot(self) -> dict[str, Any]:
        return self.send_command("reboot")

    def power_off(self) -> dict[str, Any]:
        return self.send_command("power_off")

    def handle_gcs_event(self, event: Event) -> None:
        """Allow triggering admin actions via EventBus events named 'admin.command'."""
        if event.name != "admin.command":
            return
        data = event.payload or {}
        cmd = data.get("command")
        if cmd:
            self.send_command(str(cmd), service=data.get("service"))