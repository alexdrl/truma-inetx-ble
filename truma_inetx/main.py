#!/usr/bin/env python3
"""Truma iNet X BLE service for any Linux box with BlueZ.

Connects to the Truma iNet X panel over BLE, publishes state to MQTT with
Home Assistant discovery, and serves a local REST API / setup UI.
"""
import asyncio
import signal
import logging
import time

from .const import TOPIC_BATCHES
from .protocol import (
    build_v3_frame, build_register_frame, build_subscribe_frame,
    build_identity_frames, build_write_frame, parse_v3_frame
)
from .ble_transport import BleTransport
from .truma_state import TrumaState
from .rest_api import TrumaRestApi
from .pairing import BlePairing
from . import config

try:
    from .mqtt_ha import TrumaMqtt
    HAS_MQTT = True
except Exception:
    HAS_MQTT = False

logger = logging.getLogger("truma")


class TrumaService:
    """Main service orchestrating BLE, state, MQTT and the REST API."""

    def __init__(self):
        self._config = config.load()
        self.transport = BleTransport(self._config["ble_adapter"])
        self.state = TrumaState()
        self.rest_api = None
        self.mqtt = None
        self._running = False
        self._reconnect_delay = 5  # seconds, increases on failure
        self._loop = None  # set in start()
        self._pairing = BlePairing(self._config["ble_adapter"])

    async def start(self):
        """Start the service."""
        self._running = True
        self._loop = asyncio.get_event_loop()

        # Setup logging
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s [%(name)s] %(levelname)s: %(message)s',
            datefmt='%H:%M:%S'
        )

        logger.info("Truma BLE service starting...")

        # Register data callback
        self.transport.on_data(self._on_ble_data)

        # Start REST API
        self.rest_api = TrumaRestApi(
            state_getter=self.state.get_status,
            command_sender=self._handle_command,
            health_getter=self._get_health,
            port=self._config["rest_port"],
            bind=self._config["rest_bind"],
            setup_handler=self._handle_setup,
        )
        self.rest_api.start()

        # Start MQTT with HA auto-discovery (if configured)
        if HAS_MQTT and self._config.get("mqtt_enabled") and self._config.get("mqtt_host"):
            self.mqtt = TrumaMqtt(
                state_getter=self.state.get_status,
                command_sender=self._handle_command,
                host=self._config["mqtt_host"],
                port=self._config.get("mqtt_port", 1883),
                sequence_sender=self._send_command_sequence,
                device_name=self._config["device_name"],
                device_model=self._config["device_model"],
                fuel=self._config["fuel"],
                electric=self._config["electric"],
                fan_mode_labels=self._config["fan_mode_labels"],
            )
            self.mqtt.start()
            logger.info("MQTT HA discovery started (%s:%d)",
                        self._config["mqtt_host"], self._config.get("mqtt_port", 1883))

        # Main loop: connect and maintain connection
        while self._running:
            try:
                await self._connect_and_run()
            except Exception as e:
                logger.error("Connection error: %s", e)
            self.state.connected = False
            if self._running:
                # Drop what is left of the link, so the next try starts clean
                await self.transport.disconnect()

            if self._running:
                logger.info("Reconnecting in %ds...", self._reconnect_delay)
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(self._reconnect_delay * 2, 60)

    async def _connect_and_run(self):
        """Connect to Truma and run the main data loop."""
        self.state.gas_level = None
        # A fault may have cleared while disconnected. Until a device reports
        # again, MQTT keeps the last published value.
        self.state.errors_by_device = {}

        # 1. Connect BLE
        logger.info("Connecting to Truma...")
        await self.transport.connect()

        # 2. Register — wait for assigned addr before proceeding
        logger.info("Registering (pv=[5,1])...")
        reg_frame = build_register_frame(self.transport.assigned_addr)
        await self.transport.send(reg_frame)
        # Wait for registration response (addr assignment)
        for _ in range(20):
            await asyncio.sleep(1)
            if self.transport.assigned_addr != 0x0500:
                break
        self.state.assigned_addr = self.transport.assigned_addr
        logger.info("Using addr: 0x%04X", self.transport.assigned_addr)

        # 3. Subscribe all topics in batches (using assigned addr)
        logger.info("Subscribing to %d topic batches...", len(TOPIC_BATCHES))
        for i, batch in enumerate(TOPIC_BATCHES):
            sub_frame = build_subscribe_frame(self.transport.assigned_addr, batch)
            await self.transport.send(sub_frame)
            await asyncio.sleep(0.5)
        await asyncio.sleep(3)

        # 4. Send identity sequence
        logger.info("Sending identity...")
        identity_frames = build_identity_frames(
            self.transport.assigned_addr,
            self.transport.identity
        )
        for frame in identity_frames:
            await self.transport.send(frame)
            await asyncio.sleep(0.5)

        # 5. Parameter discovery — request current values from heater + panel
        logger.info("Requesting parameter discovery...")
        for dev_addr in [0x0201, 0x0101]:  # heater, panel
            pd_frame = build_v3_frame(
                dev_addr, self.transport.assigned_addr,
                0x03, 0x04, 0, b''  # MBP PARAM_DISC, empty payload
            )
            await self.transport.send(pd_frame)
            await asyncio.sleep(3)  # wait for multi-response

        # 6. Mark connected, if the link survived and the panel is talking
        if not self.transport._connected:
            raise ConnectionError("BLE link dropped during setup")
        if not self.transport.last_frame:
            raise ConnectionError("no data from the panel")
        self.state.connected = True
        self._reconnect_delay = 5  # reset on successful connect
        logger.info("Connected and subscribed! Listening for data...")

        # 7. Main loop: until the link drops
        while self._running and self.transport._connected:
            await asyncio.sleep(1)

        logger.warning("BLE connection lost")
        self.state.connected = False

    def _on_ble_data(self, parsed: dict):
        """Handle decoded V3 frame from BLE."""
        if not parsed:
            return

        control_raw = parsed.get('control_raw')
        sub_type = parsed.get('sub_type')
        cbor = parsed.get('cbor')

        if not cbor or not isinstance(cbor, dict):
            return

        # Registration response: ctrl=0x01, sub=0x02
        if control_raw == 0x01 and sub_type == 0x02:
            addr = cbor.get('addr')
            if addr:
                self.transport.assigned_addr = addr
                self.state.assigned_addr = addr
                logger.info("Registered with addr: 0x%04X", addr)
            return

        # Subscribe response: ctrl=0x03, sub=0x82
        if control_raw == 0x03 and sub_type == 0x82:
            topics = cbor.get('tn', [])
            logger.info("Subscribe confirmed: %s", topics)
            return

        # INFO_MESSAGE — parameter update: ctrl=0x03, sub=0x00
        if control_raw == 0x03 and sub_type == 0x00:
            tn = cbor.get('tn', '')
            pn = cbor.get('pn', '')
            v = cbor.get('v')
            if tn and pn and v is not None:
                self.state.update(tn, pn, v, parsed.get('src', 0))
            return

        # Parameter Discovery Response: ctrl=0x03, sub=0x84
        # These contain current values — parse them into state
        if control_raw == 0x03 and sub_type == 0x84:
            topics = cbor.get('topics', [])
            if isinstance(topics, list):
                for topic in topics:
                    if not isinstance(topic, dict):
                        continue
                    tn = topic.get('tn', '')
                    params = topic.get('parameters', [])
                    if isinstance(params, list):
                        for p in params:
                            if not isinstance(p, dict):
                                continue
                            pn = p.get('pn', '')
                            v = p.get('v')
                            if tn and pn and v is not None:
                                self.state.update(tn, pn, v, parsed.get('src', 0))
            return

    def _handle_command(self, topic: str, param: str, value: int) -> tuple:
        """Handle command from REST API (sync, called from HTTP thread)."""
        # Validate
        ok, msg = self.state.validate_command(topic, param, value)
        if not ok:
            return False, msg

        if not self.state.connected:
            return False, "not connected"

        # Send via BLE — schedule on the asyncio event loop (thread-safe)
        dest = self.state.get_command_dest(topic)
        frame = build_write_frame(self.transport.assigned_addr, dest, topic, param, value)
        if self._loop:
            self._loop.call_soon_threadsafe(
                lambda f=frame: self._loop.create_task(self.transport.send(f))
            )
        return True, f"sent {topic}.{param}={value}"

    def _send_command_sequence(self, commands, delay=1.0):
        """Send multiple commands with delay between them (thread-safe).

        Args:
            commands: list of (topic, param, value) tuples
            delay: seconds between commands
        """
        async def _sequence():
            for topic, param, value in commands:
                dest = self.state.get_command_dest(topic)
                frame = build_write_frame(self.transport.assigned_addr, dest, topic, param, value)
                await self.transport.send(frame)
                await asyncio.sleep(delay)

        if self._loop:
            self._loop.call_soon_threadsafe(
                lambda: self._loop.create_task(_sequence())
            )

    def _get_health(self) -> dict:
        """Get health status for REST API."""
        return {
            "connected": self.state.connected,
            "uptime": time.time() - self._start_time if hasattr(self, '_start_time') else 0,
            "last_update": self.state.last_update,
            "assigned_addr": f"0x{self.state.assigned_addr:04X}",
            "raw_param_count": len(self.state.raw_params),
        }

    def _handle_setup(self, method: str, path: str, data: dict) -> dict:
        """Handle setup API requests (called from HTTP thread)."""
        action = path.replace("/api/setup/", "")

        if method == "GET":
            if action == "adapters":
                return self._run_async(self._pairing.get_adapters())
            elif action == "identity":
                return BlePairing.get_identity()
            elif action == "config":
                return self._config
            else:
                return {"error": "unknown endpoint"}

        elif method == "POST":
            if action == "scan":
                devices = self._run_async(self._pairing.scan())
                return {"devices": devices}
            elif action == "pair":
                address = data.get("address", "")
                passkey = data.get("passkey")
                passkey = int(passkey) if passkey not in (None, "") else None
                return self._run_async(self._pairing.pair(address, passkey), timeout=120)
            elif action == "passkey":
                return self._pairing.supply_passkey(int(data.get("passkey", -1)))
            elif action == "unpair":
                address = data.get("address", "")
                return self._run_async(self._pairing.unpair(address))
            elif action == "reset-identity":
                return BlePairing.reset_identity()
            elif action == "config":
                self._config = config.update(data)
                return self._config
            elif action == "restart":
                import os, signal as sig
                logger.info("Restart requested via setup UI")
                # SIGTERM ourselves; the supervisor (Docker restart policy,
                # systemd Restart=) brings us back
                os.kill(os.getpid(), sig.SIGTERM)
                return {"ok": True, "message": "Service restarting..."}
            else:
                return {"error": "unknown endpoint"}

        return {"error": "method not allowed"}

    def _run_async(self, coro, timeout=30):
        """Run an async coroutine from a sync context (HTTP thread)."""
        if self._loop and self._loop.is_running():
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return future.result(timeout=timeout)
        return {"error": "event loop not running"}

    async def stop(self):
        """Clean shutdown."""
        logger.info("Shutting down...")
        self._running = False
        if self.rest_api:
            self.rest_api.stop()
        if self.mqtt:
            self.mqtt.stop()
        await self.transport.disconnect()
        logger.info("Shutdown complete")


def main():
    """Entry point."""
    service = TrumaService()
    service._start_time = time.time()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    # Signal handlers
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: asyncio.ensure_future(service.stop()))

    try:
        loop.run_until_complete(service.start())
    except KeyboardInterrupt:
        loop.run_until_complete(service.stop())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
