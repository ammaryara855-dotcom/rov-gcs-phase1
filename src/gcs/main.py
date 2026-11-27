import logging
import time
from pathlib import Path

from gcs.admin_client import AdminClient
from gcs.config_manager import ConfigManager
from gcs.events import Event, EventBus
from gcs.input_handler import InputPoller
from gcs.logging_setup import setup_logging
from gcs.mavlink_link import MavlinkLink


def main() -> None:
    logger = setup_logging(Path("logs"), level=logging.INFO)
    logger.info("Starting ROV GCS Phase 1 + Phase 2...")

    event_bus = EventBus()
    config = ConfigManager(Path("config"), event_bus)

    mav_cfg = config.settings.get("mavlink", {})
    admin_cfg = config.settings.get("admin", {})

    mavlink = MavlinkLink(
        event_bus=event_bus,
        connection_string=mav_cfg.get("connection_string", "udpin:0.0.0.0:14550"),
        source_system=int(mav_cfg.get("source_system", 255)),
        source_component=int(mav_cfg.get("source_component", 190)),
        target_system=int(mav_cfg.get("target_system", 1)),
        target_component=int(mav_cfg.get("target_component", 1)),
        motion_rate_hz=float(mav_cfg.get("motion_rate_hz", 25.0)),
        heartbeat_timeout_s=float(mav_cfg.get("heartbeat_timeout_s", 2.0)),
        input_timeout_s=float(mav_cfg.get("input_timeout_s", 0.5)),
    )

    admin_client = AdminClient(
        host=admin_cfg.get("host", "127.0.0.1"),
        port=int(admin_cfg.get("port", 14560)),
        timeout_s=float(admin_cfg.get("timeout_s", 2.0)),
        event_bus=event_bus,
    )

    def on_any_event(event: Event) -> None:
        if event.name == "input.axis" and event.payload.get("value") == 0.0:
            return
        if event.name == "mavlink.telemetry":
            logger.debug("TELEMETRY | %s", event.payload)
            return
        logger.info("EVENT %-28s | %s", event.name, event.payload)

    def on_key_event(event: Event) -> None:
        if not event.payload.get("pressed"):
            return
        action = event.payload.get("action")
        if action == "reload_config":
            config.reload()
        elif action == "admin_status":
            admin_client.status()
        else:
            mavlink.handle_gcs_event(event)

    event_bus.subscribe("*", on_any_event)
    event_bus.subscribe("input.key", on_key_event)
    event_bus.subscribe("input.axis", mavlink.handle_gcs_event)
    event_bus.subscribe("vehicle.command", mavlink.handle_gcs_event)
    event_bus.subscribe("admin.command", admin_client.handle_gcs_event)

    poller = InputPoller(config=config, event_bus=event_bus)
    poller.init_pygame_on_main_thread()

    mavlink.start()
    poller.start()

    try:
        while True:
            poller.poll_on_main_thread()
            event_bus.dispatch_pending()
            time.sleep(0.02)
    except KeyboardInterrupt:
        logger.info("Shutdown requested by operator (Ctrl+C)")
    finally:
        poller.stop()
        mavlink.stop()
        poller.join(timeout=2.0)
        mavlink.join(timeout=2.0)
        poller.shutdown_pygame_on_main_thread()
        event_bus.dispatch_pending()
        logger.info("GCS exited cleanly.")


if __name__ == "__main__":
    main()