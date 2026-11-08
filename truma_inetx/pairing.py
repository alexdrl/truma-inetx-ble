"""BLE scanning and pairing for Truma iNetX via BlueZ D-Bus."""
import asyncio
import json
import logging
from pathlib import Path

from dbus_fast.aio import MessageBus
from dbus_fast import BusType, Variant
from dbus_fast.service import ServiceInterface, method

from .const import BLUEZ
from .config import IDENTITY_FILE

log = logging.getLogger("truma.pairing")

AGENT_PATH = "/truma/agent"


class PairingAgent(ServiceInterface):
    """BlueZ agent for pairing with the iNet X panel.

    Observed on a Combi 6 E panel (2026-11): the panel sits in "Connect a new
    device" until the *client* calls Device1.Pair(), and then bonds without
    asking for any code ("just works"). In case a panel or firmware does ask,
    RequestPasskey waits for the code shown on the panel, given either up
    front or afterwards through POST /api/setup/passkey (BLE pairing times
    out after ~30 s, so be quick).
    """

    def __init__(self, passkey=None, loop=None):
        super().__init__("org.bluez.Agent1")
        self._loop = loop or asyncio.get_event_loop()
        self._passkey = self._loop.create_future()
        if passkey is not None:
            self._passkey.set_result(int(passkey))
        self.passkey_requested = False

    def supply(self, passkey: int):
        """Thread-safe: hand over the passkey read on the panel."""
        def _set():
            if not self._passkey.done():
                self._passkey.set_result(int(passkey))
        self._loop.call_soon_threadsafe(_set)

    async def _wait_passkey(self) -> int:
        self.passkey_requested = True
        log.info("Panel asked for a passkey: POST /api/setup/passkey with the 6-digit code")
        return await asyncio.wait_for(asyncio.shield(self._passkey), timeout=60)

    @method()
    def Release(self):
        log.info("Agent released")

    @method()
    async def RequestPinCode(self, device: "o") -> "s":
        log.info("RequestPinCode for %s", device)
        return str(await self._wait_passkey())

    @method()
    def DisplayPinCode(self, device: "o", pincode: "s"):
        log.info("DisplayPinCode: %s -> %s", device, pincode)

    @method()
    async def RequestPasskey(self, device: "o") -> "u":
        log.info("RequestPasskey for %s", device)
        return await self._wait_passkey()

    @method()
    def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
        log.info("DisplayPasskey: %s -> %06d", device, passkey)

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u"):
        log.info("RequestConfirmation: %s passkey=%06d (accepted)", device, passkey)

    @method()
    def RequestAuthorization(self, device: "o"):
        log.info("RequestAuthorization: %s", device)

    @method()
    def AuthorizeService(self, device: "o", uuid: "s"):
        log.info("AuthorizeService: %s uuid=%s", device, uuid)

    @method()
    def Cancel(self):
        log.info("Pairing cancelled by remote")


class BlePairing:
    """BLE scanning and pairing operations."""

    def __init__(self, adapter_path="/org/bluez/hci0"):
        self.adapter_path = adapter_path
        self._bus = None
        self._om = None
        self._agent = None

    def supply_passkey(self, passkey: int) -> dict:
        """Pass the code shown on the panel to a pairing in progress."""
        if not 0 <= passkey <= 999999:
            return {"ok": False, "message": "passkey must be 6 digits"}
        if not self._agent:
            return {"ok": False, "message": "no pairing in progress"}
        self._agent.supply(passkey)
        return {"ok": True, "message": "passkey handed to the pairing agent"}

    async def _get_bus(self):
        if self._bus is None or not self._bus.connected:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            om_intr = await self._bus.introspect(BLUEZ, "/")
            om_obj = self._bus.get_proxy_object(BLUEZ, "/", om_intr)
            self._om = om_obj.get_interface("org.freedesktop.DBus.ObjectManager")
        return self._bus

    async def get_adapters(self) -> list:
        """List available BLE adapters."""
        bus = await self._get_bus()
        objects = await self._om.call_get_managed_objects()
        adapters = []
        for path, ifaces in objects.items():
            if "org.bluez.Adapter1" not in ifaces:
                continue
            props = ifaces["org.bluez.Adapter1"]
            adapters.append({
                "path": path,
                "name": props.get("Name", Variant("s", "")).value,
                "address": props.get("Address", Variant("s", "")).value,
                "powered": props.get("Powered", Variant("b", False)).value,
                "discovering": props.get("Discovering", Variant("b", False)).value,
            })
        return adapters

    async def scan(self, duration=10) -> list:
        """Scan for Truma devices. Returns list of found devices."""
        bus = await self._get_bus()

        # Get adapter
        intr = await bus.introspect(BLUEZ, self.adapter_path)
        obj = bus.get_proxy_object(BLUEZ, self.adapter_path, intr)
        adapter = obj.get_interface("org.bluez.Adapter1")

        # Stop any existing scan
        try:
            await adapter.call_stop_discovery()
        except Exception:
            pass
        await asyncio.sleep(0.5)

        # Start LE scan
        await adapter.call_set_discovery_filter({"Transport": Variant("s", "le")})
        await adapter.call_start_discovery()
        await asyncio.sleep(duration)
        await adapter.call_stop_discovery()
        await asyncio.sleep(0.5)

        # Find Truma devices
        objects = await self._om.call_get_managed_objects()
        devices = []
        for path, ifaces in objects.items():
            if "org.bluez.Device1" not in ifaces:
                continue
            dev = ifaces["org.bluez.Device1"]
            name = dev.get("Name")
            name = name.value if name else ""
            if not name:
                continue
            addr = dev.get("Address", Variant("s", "")).value
            paired = dev.get("Paired", Variant("b", False)).value
            connected = dev.get("Connected", Variant("b", False)).value
            rssi = dev.get("RSSI", Variant("n", 0)).value
            is_truma = "iNet" in name or "ruma" in name
            if is_truma:
                devices.append({
                    "path": path,
                    "name": name,
                    "address": addr,
                    "paired": paired,
                    "connected": connected,
                    "rssi": rssi,
                })
        return devices

    async def _bonded_truma(self):
        """Address of a bonded Truma on our adapter, or None."""
        for path, ifaces in (await self._om.call_get_managed_objects()).items():
            dev = ifaces.get("org.bluez.Device1")
            if not dev or not path.startswith(self.adapter_path + "/"):
                continue
            name = dev.get("Name", Variant("s", "")).value
            bonded = dev.get("Bonded", dev.get("Paired", Variant("b", False))).value
            if bonded and ("iNet" in name or "ruma" in name):
                return dev.get("Address", Variant("s", "?")).value
        return None

    async def pair(self, address: str, passkey=None) -> dict:
        """Pair with the panel at `address` (take it from a fresh scan).

        Put the panel in Settings > Bluetooth > "Connect a new device" first.
        The panel advertises with rotating private addresses; once bonded,
        BlueZ resolves them to the panel's identity address, so the device
        object Pair() was called on can vanish and the call never returns.
        Success is therefore judged by "a bonded Truma exists", not by Pair().

        Returns {"ok": bool, "message": str}
        """
        bus = await self._get_bus()

        dev_path = None
        for path, ifaces in (await self._om.call_get_managed_objects()).items():
            dev = ifaces.get("org.bluez.Device1")
            if dev and dev.get("Address", Variant("s", "")).value.upper() == address.upper():
                dev_path = path
                break
        if not dev_path:
            return {"ok": False, "message": f"Device {address} not found. Run a scan first (the address rotates)."}

        agent = PairingAgent(passkey, asyncio.get_running_loop())
        self._agent = agent
        bus.export(AGENT_PATH, agent)
        am_intr = await bus.introspect(BLUEZ, "/org/bluez")
        agent_mgr = bus.get_proxy_object(BLUEZ, "/org/bluez", am_intr).get_interface("org.bluez.AgentManager1")
        try:
            await agent_mgr.call_register_agent(AGENT_PATH, "KeyboardDisplay")
            await agent_mgr.call_request_default_agent(AGENT_PATH)
        except Exception as e:
            if "Already Exists" not in str(e):
                self._agent = None
                bus.unexport(AGENT_PATH)
                return {"ok": False, "message": f"Agent registration failed: {e}"}

        try:
            intr = await bus.introspect(BLUEZ, dev_path)
            dev_obj = bus.get_proxy_object(BLUEZ, dev_path, intr)
            device = dev_obj.get_interface("org.bluez.Device1")
            props = dev_obj.get_interface("org.freedesktop.DBus.Properties")
            try:
                await props.call_set("org.bluez.Device1", "Trusted", Variant("b", True))
            except Exception:
                pass

            log.info("Calling Pair() on %s", address)
            pair_task = asyncio.ensure_future(device.call_pair())
            error = None
            for _ in range(90):
                await asyncio.sleep(1)
                if await self._bonded_truma():
                    break
                if pair_task.done():
                    error = pair_task.exception()
                    if error is not None:
                        break
            if not pair_task.done():
                pair_task.cancel()

            bonded = await self._bonded_truma()
            if bonded:
                await self._trust(bus, bonded)
                how = "with passkey" if agent.passkey_requested else "no passkey asked"
                return {"ok": True, "message": f"Paired ({how}); identity address {bonded}. Restart the service."}
            return {"ok": False, "message": f"Pairing failed: {error or 'timed out'}"}
        finally:
            self._agent = None
            try:
                await agent_mgr.call_unregister_agent(AGENT_PATH)
            except Exception:
                pass
            try:
                bus.unexport(AGENT_PATH)
            except Exception:
                pass

    async def _trust(self, bus, address: str):
        path = f"{self.adapter_path}/dev_{address.replace(':', '_').upper()}"
        try:
            intr = await bus.introspect(BLUEZ, path)
            props = bus.get_proxy_object(BLUEZ, path, intr).get_interface("org.freedesktop.DBus.Properties")
            await props.call_set("org.bluez.Device1", "Trusted", Variant("b", True))
        except Exception as e:
            log.warning("Could not mark %s trusted: %s", address, e)

    async def unpair(self, address: str) -> dict:
        """Remove pairing for a device."""
        bus = await self._get_bus()

        objects = await self._om.call_get_managed_objects()
        dev_path = None
        for path, ifaces in objects.items():
            if "org.bluez.Device1" not in ifaces:
                continue
            dev = ifaces["org.bluez.Device1"]
            addr = dev.get("Address")
            addr = addr.value if addr else ""
            if addr.upper() == address.upper():
                dev_path = path
                break

        if not dev_path:
            return {"ok": False, "message": "Device not found"}

        try:
            intr = await bus.introspect(BLUEZ, self.adapter_path)
            obj = bus.get_proxy_object(BLUEZ, self.adapter_path, intr)
            adapter = obj.get_interface("org.bluez.Adapter1")
            await adapter.call_remove_device(dev_path)
            return {"ok": True, "message": "Device removed"}
        except Exception as e:
            return {"ok": False, "message": f"Remove failed: {e}"}

    @staticmethod
    def get_identity() -> dict:
        """Get current identity info."""
        path = Path(IDENTITY_FILE)
        if path.exists():
            try:
                with open(path) as f:
                    identity = json.load(f)
                return {
                    "exists": True,
                    "muid": identity.get("muid", "")[:8] + "...",
                    "username": identity.get("username", ""),
                    "file": str(path),
                }
            except Exception:
                pass
        return {"exists": False, "file": str(path)}

    @staticmethod
    def reset_identity() -> dict:
        """Delete identity file. New one will be created on next connect."""
        path = Path(IDENTITY_FILE)
        if path.exists():
            path.unlink()
            return {"ok": True, "message": "Identity reset. Re-pair required."}
        return {"ok": True, "message": "No identity file found"}
