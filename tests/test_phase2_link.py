import subprocess
import time

from gcs.admin_server import BottomsideAdminServer
from gcs.events import Event, EventBus
from gcs.mavlink_link import MavlinkLink


class DummyMsg:
    def __init__(self, msg_type: str, **kwargs):
        self._type = msg_type
        for k, v in kwargs.items():
            setattr(self, k, v)

    def get_type(self) -> str:
        return self._type

    def get_srcSystem(self) -> int:
        return getattr(self, "src_system", 1)


class DummyMavStream:
    def __init__(self):
        self.sent_manual = []
        self.sent_commands = []
        self._queue = []

    def push(self, msg):
        self._queue.append(msg)

    def recv_match(self, blocking=False):
        if self._queue:
            return self._queue.pop(0)
        return None

    @property
    def mav(self):
        return self

    def manual_control_send(self, target_system, x, y, z, r, buttons):
        self.sent_manual.append((target_system, x, y, z, r, buttons))

    def command_long_send(self, *args):
        self.sent_commands.append(args)


def test_heartbeat_telemetry_and_failsafe():
    bus = EventBus()
    stream = DummyMavStream()
    received = []
    bus.subscribe("*", lambda ev: received.append((ev.name, ev.payload)))

    link = MavlinkLink(
        event_bus=bus,
        conn=stream,
        heartbeat_timeout_s=0.1,
        input_timeout_s=0.1,
    )

    # Simulate heartbeat (armed + ALT_HOLD=2) and VFR_HUD altitude -2.5m -> depth 2.5m
    stream.push(DummyMsg("HEARTBEAT", src_system=1, base_mode=128, custom_mode=2))
    stream.push(DummyMsg("VFR_HUD", alt=-2.5))

    link.handle_gcs_event(Event(name="input.axis", payload={"action": "surge", "value": 0.5}))
    link._read_incoming_messages()
    surge, sway, heave, yaw = link._check_failsafe_and_get_motion(time.monotonic())
    link.send_manual_control(surge, sway, heave, yaw)
    bus.dispatch_pending()

    assert link.connected is True
    assert link.armed is True
    assert link.flight_mode == "ALT_HOLD"
    assert stream.sent_manual[-1][1] == 500

    telemetry_events = [p for name, p in received if name == "mavlink.telemetry"]
    assert telemetry_events[-1]["depth_m"] == 2.5

    # Advance past timeouts -> failsafe must engage and send neutral surge=0
    future = time.monotonic() + 0.5
    s2, sw2, h2, y2 = link._check_failsafe_and_get_motion(future)
    link.send_manual_control(s2, sw2, h2, y2)
    bus.dispatch_pending()

    assert link.failsafe_active is True
    assert (s2, sw2, y2) == (0.0, 0.0, 0.0)
    assert stream.sent_manual[-1][1] == 0
    assert any(name == "mavlink.failsafe" and p["active"] is True for name, p in received)


def test_admin_server_whitelist_and_commands():
    calls = []

    def fake_runner(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")

    server = BottomsideAdminServer(allowed_services=["bridge"], runner=fake_runner)

    status_resp = server.handle_command({"command": "status"})
    assert status_resp["ok"] is True
    assert status_resp["services"]["bridge"] == "active"

    blocked = server.handle_command({"command": "restart_service", "service": "ssh"})
    assert blocked["ok"] is False
    assert blocked["error"] == "service_not_whitelisted:ssh"

    allowed = server.handle_command({"command": "restart_service", "service": "bridge"})
    assert allowed["ok"] is True
    assert ["systemctl", "restart", "bridge"] in calls