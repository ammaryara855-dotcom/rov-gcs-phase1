import logging
import threading
import time
from typing import Any, ClassVar

from gcs.events import Event, EventBus

logger = logging.getLogger("gcs.mavlink")

try:
    from pymavlink import mavutil  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    mavutil = None


def _to_manual_axis(value: float) -> int:
    """Convert normalized [-1.0, 1.0] axis to MAVLink MANUAL_CONTROL [-1000, 1000]."""
    clamped = max(-1.0, min(1.0, float(value)))
    scaled: int = round(clamped * 1000)
    return scaled


class MavlinkLink(threading.Thread):
    """Bridges Phase 1 EventBus actions to a MAVLink vehicle and publishes telemetry."""

    ARDU_SUB_MODES: ClassVar[dict[str, int]] = {
        "MANUAL": 0,
        "ACRO": 1,
        "ALT_HOLD": 2,
        "AUTO": 3,
        "GUIDED": 4,
        "CIRCLE": 7,
        "SURFACE": 9,
        "POSHOLD": 16,
    }

    def __init__(
        self,
        event_bus: EventBus,
        connection_string: str = "udpin:0.0.0.0:14550",
        source_system: int = 255,
        source_component: int = 190,
        target_system: int = 1,
        target_component: int = 1,
        motion_rate_hz: float = 25.0,
        heartbeat_timeout_s: float = 2.0,
        input_timeout_s: float = 0.5,
        conn: Any | None = None,
    ) -> None:
        super().__init__(name="MavlinkLinkThread", daemon=True)
        self.event_bus = event_bus
        self.connection_string = connection_string
        self.source_system = source_system
        self.source_component = source_component
        self.target_system = target_system
        self.target_component = target_component
        self.motion_rate_hz = max(1.0, float(motion_rate_hz))
        self.heartbeat_timeout_s = float(heartbeat_timeout_s)
        self.input_timeout_s = float(input_timeout_s)

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._conn = conn

        self.connected = False
        self.armed = False
        self.flight_mode = "UNKNOWN"
        self.last_heartbeat_at: float | None = None
        self.last_input_at: float | None = None
        self.failsafe_active = False

        # Normalized motion targets in [-1.0, 1.0]
        self._motion = {
            "surge": 0.0,  # x: forward/back
            "sway": 0.0,   # y: left/right
            "heave": 0.0,  # z: throttle/depth
            "yaw": 0.0,    # r: yaw rotation
        }

        self._telemetry: dict[str, Any] = {
            "depth_m": None,
            "altitude_m": None,
            "armed": False,
            "mode": "UNKNOWN",
            "heartbeat_ok": False,
        }

    def connect(self) -> None:
        if self._conn is not None:
            return
        if mavutil is None:
            raise RuntimeError("pymavlink is not installed. Run: pip install pymavlink")
        self._conn = mavutil.mavlink_connection(
            self.connection_string,
            source_system=self.source_system,
            source_component=self.source_component,
        )
        logger.info("MAVLink link opened on %s", self.connection_string)

    def stop(self) -> None:
        self._stop_event.set()

    def handle_gcs_event(self, event: Event) -> None:
        """Consume Phase 1 input/action events from the EventBus."""
        payload = event.payload or {}
        action = payload.get("action")

        if event.name == "input.axis":
            if action in self._motion:
                with self._lock:
                    self._motion[action] = float(payload.get("value", 0.0))
                    self.last_input_at = time.monotonic()

        elif event.name == "input.key" and payload.get("pressed"):
            if action == "arm":
                self.set_armed(True)
            elif action == "disarm":
                self.set_armed(False)
            elif isinstance(action, str) and action.startswith("mode_"):
                mode_name = action.removeprefix("mode_").upper()
                self.set_flight_mode(mode_name)

        elif event.name == "vehicle.command":
            cmd = payload.get("command")
            if cmd == "arm":
                self.set_armed(True)
            elif cmd == "disarm":
                self.set_armed(False)
            elif cmd == "set_mode" and payload.get("mode"):
                self.set_flight_mode(str(payload["mode"]).upper())

    def set_armed(self, arm: bool) -> None:
        """Send MAV_CMD_COMPONENT_ARM_DISARM (400)."""
        if self._conn is None:
            return
        param1 = 1 if arm else 0
        self._conn.mav.command_long_send(
            self.target_system,
            self.target_component,
            400,  # MAV_CMD_COMPONENT_ARM_DISARM
            0,
            param1,
            0,
            0,
            0,
            0,
            0,
            0,
        )
        logger.info("Sent arm/disarm command: armed=%s", arm)

    def set_flight_mode(self, mode_name: str) -> None:
        """Set ArduSub custom flight mode via MAV_CMD_DO_SET_MODE (176)."""
        mode_upper = mode_name.upper()
        if mode_upper not in self.ARDU_SUB_MODES:
            logger.warning("Unknown flight mode requested: %s", mode_name)
            return
        if self._conn is None:
            return
        custom_mode = self.ARDU_SUB_MODES[mode_upper]
        self._conn.mav.command_long_send(
            self.target_system,
            self.target_component,
            176,  # MAV_CMD_DO_SET_MODE
            0,
            1,  # MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
            custom_mode,
            0,
            0,
            0,
            0,
            0,
        )
        logger.info("Sent flight mode command: %s (%s)", mode_upper, custom_mode)

    def send_manual_control(self, surge: float, sway: float, heave: float, yaw: float) -> None:
        """Send MANUAL_CONTROL message (x=surge, y=sway, z=heave, r=yaw)."""
        if self._conn is None:
            return
        x = _to_manual_axis(surge)
        y = _to_manual_axis(sway)
        # In ArduSub MANUAL_CONTROL, z=500 is neutral heave; map [-1, 1] -> [0, 1000]
        heave_scaled: int = round((max(-1.0, min(1.0, heave)) + 1.0) * 500)
        z = max(0, min(1000, heave_scaled))
        r = _to_manual_axis(yaw)
        self._conn.mav.manual_control_send(
            self.target_system,
            x,
            y,
            z,
            r,
            0,  # buttons bitmask
        )

    def _read_incoming_messages(self) -> None:
        if self._conn is None:
            return
        while True:
            msg = self._conn.recv_match(blocking=False)
            if msg is None:
                break
            msg_type = msg.get_type()
            now = time.monotonic()

            if msg_type == "HEARTBEAT":
                # Ignore GCS heartbeats if sysid matches our own source_system
                if getattr(msg, "get_srcSystem", lambda: self.target_system)() == self.source_system:
                    continue
                self.last_heartbeat_at = now
                was_connected = self.connected
                self.connected = True
                base_mode = getattr(msg, "base_mode", 0)
                custom_mode = getattr(msg, "custom_mode", -1)
                self.armed = bool(base_mode & 128)  # MAV_MODE_FLAG_SAFETY_ARMED
                mode_name = next(
                    (k for k, v in self.ARDU_SUB_MODES.items() if v == custom_mode),
                    f"MODE_{custom_mode}",
                )
                mode_changed = mode_name != self.flight_mode
                self.flight_mode = mode_name

                if not was_connected:
                    self.event_bus.publish(
                        Event(
                            name="mavlink.heartbeat_acquired",
                            payload={"mode": self.flight_mode, "armed": self.armed},
                        )
                    )
                if mode_changed:
                    self.event_bus.publish(
                        Event(
                            name="mavlink.mode_changed",
                            payload={"mode": self.flight_mode, "armed": self.armed},
                        )
                    )
                self._publish_telemetry()

            elif msg_type == "COMMAND_ACK":
                cmd = getattr(msg, "command", None)
                result = getattr(msg, "result", None)
                self.event_bus.publish(
                    Event(
                        name="mavlink.command_ack",
                        payload={
                            "command": cmd,
                            "result": result,
                            "armed": self.armed,
                            "mode": self.flight_mode,
                        },
                    )
                )

            elif msg_type == "VFR_HUD":
                alt = float(getattr(msg, "alt", 0.0))
                self._telemetry["altitude_m"] = alt
                self._telemetry["depth_m"] = round(max(0.0, -alt), 3)
                self._publish_telemetry()

            elif msg_type == "GLOBAL_POSITION_INT":
                rel_alt_mm = getattr(msg, "relative_alt", 0)
                alt_m = float(rel_alt_mm) / 1000.0
                self._telemetry["altitude_m"] = alt_m
                self._telemetry["depth_m"] = round(max(0.0, -alt_m), 3)
                self._publish_telemetry()

            elif msg_type == "STATUSTEXT":
                text = getattr(msg, "text", "").strip("\x00").strip()
                if text:
                    self.event_bus.publish(Event(name="mavlink.status_text", payload={"text": text}))

    def _publish_telemetry(self) -> None:
        self._telemetry["armed"] = self.armed
        self._telemetry["mode"] = self.flight_mode
        self._telemetry["heartbeat_ok"] = self.connected
        self.event_bus.publish(Event(name="mavlink.telemetry", payload=dict(self._telemetry)))

    def _check_failsafe_and_get_motion(self, now: float) -> tuple[float, float, float, float]:
        heartbeat_stale = (
            self.last_heartbeat_at is None
            or (now - self.last_heartbeat_at) > self.heartbeat_timeout_s
        )
        if heartbeat_stale and self.connected:
            self.connected = False
            self.event_bus.publish(Event(name="mavlink.heartbeat_lost", payload={}))
            self._publish_telemetry()

        with self._lock:
            input_stale = (
                self.last_input_at is None
                or (now - self.last_input_at) > self.input_timeout_s
            )
            if input_stale:
                self._motion = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "yaw": 0.0}

            should_failsafe = heartbeat_stale or input_stale
            if should_failsafe and not self.failsafe_active:
                self.failsafe_active = True
                reason = "heartbeat_timeout" if heartbeat_stale else "input_timeout"
                logger.warning("MAVLink failsafe engaged: reason=%s", reason)
                self.event_bus.publish(
                    Event(name="mavlink.failsafe", payload={"active": True, "reason": reason})
                )
            elif not should_failsafe and self.failsafe_active:
                self.failsafe_active = False
                logger.info("MAVLink failsafe cleared")
                self.event_bus.publish(Event(name="mavlink.failsafe", payload={"active": False}))

            if should_failsafe:
                return 0.0, 0.0, 0.0, 0.0

            return (
                self._motion["surge"],
                self._motion["sway"],
                self._motion["heave"],
                self._motion["yaw"],
            )

    def run(self) -> None:
        try:
            self.connect()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Failed to start MAVLink link: %s", exc)
            self.event_bus.publish(Event(name="mavlink.error", payload={"error": str(exc)}))
            return

        period = 1.0 / self.motion_rate_hz
        while not self._stop_event.is_set():
            tick_start = time.monotonic()
            try:
                self._read_incoming_messages()
                surge, sway, heave, yaw = self._check_failsafe_and_get_motion(tick_start)
                self.send_manual_control(surge, sway, heave, yaw)
            except (OSError, RuntimeError, ValueError, AttributeError) as exc:
                logger.warning("MAVLink loop error: %s", exc)

            elapsed = time.monotonic() - tick_start
            if elapsed < period:
                time.sleep(period - elapsed)

        # Send neutral commands on clean shutdown
        try:
            self.send_manual_control(0.0, 0.0, 0.0, 0.0)
        except (OSError, RuntimeError, ValueError, AttributeError) as exc:
            logger.debug("Neutral send on shutdown skipped: %s", exc)
        logger.info("MAVLink link thread stopped cleanly")