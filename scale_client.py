import asyncio
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Optional
from enum import Enum
from datetime import datetime

import aiohttp
from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError, BleakDBusError
from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

from tv_notify import notify_weight_on_tv

# ────────────────────────────────────────────────
# Chipsea-BLE scale constants
# ────────────────────────────────────────────────

SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
SCALE_NAME = "Chipsea-BLE"
SCALE_ADDRESS = "DE:E7:54:8A:87:0A"

INIT_COMMAND = bytearray([
    0xCA, 0xA0, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
])

def _load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines from .env into os.environ (existing vars win)."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        env_path = Path(__file__).resolve().parent / ".env"
        raise SystemExit(
            f"{name} is not set. Add it to {env_path} (see .env.example) "
            "or export it before starting."
        )
    return value


# ────────────────────────────────────────────────
# Apple Health API configuration
# ────────────────────────────────────────────────
HEALTH_API_URL     = "https://ai-reply-bot.vercel.app/api/health-api"
ACTIVE_PROFILE_URL = "https://ai-reply-bot.vercel.app/api/active-profile"
_load_env_file(Path(__file__).resolve().parent / ".env")
HEALTH_API_KEY     = _require_env("HEALTH_API_KEY")
DEFAULT_PROFILE    = "default"

# ────────────────────────────────────────────────
# Connection constants
# ────────────────────────────────────────────────
SCAN_TIMEOUT = 60.0      # How long to wait for scale to appear
CONNECT_TIMEOUT = 10.0   # Connection timeout
RETRY_DELAY = 2.0        # Delay only on failure (like iOS)
MAX_RETRIES = 3
SCAN_RESTART_INTERVAL = 30 * 60.0  # Safety refresh of the long-lived scan
HEARTBEAT_INTERVAL = 30 * 60.0     # One "still scanning" log line per 30 min
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20.0)
PENDING_FILE = Path(__file__).resolve().parent / "pending_uploads.jsonl"
PENDING_RETRY_INTERVAL = 60.0
PENDING_MAX_AGE = 3 * 24 * 3600.0  # Drop queued uploads older than 3 days


class ConnectionState(Enum):
    IDLE = "idle"
    SCANNING = "scanning"
    CONNECTING = "connecting"
    CONNECTED = "connected"


async def clear_bluez_cache(address: str):
    """Clear stale BlueZ device state to avoid 'InProgress' errors."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "bluetoothctl", "remove", address,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        await asyncio.sleep(0.3)
    except Exception:
        pass  # Non-fatal - device may not exist in cache


# ────────────────────────────────────────────────
# BlueZ stuck-discovery recovery
# ────────────────────────────────────────────────
# BlueZ race (https://github.com/hbldh/bleak/issues/2021): the kernel ends an LE
# scan on its own every ~10.24 s and bluetoothd restarts it. If StopDiscovery is
# forwarded in the gap, the kernel rejects it and bluetoothd replies
# org.bluez.Error.InProgress, but leaves its own "discovering" flag set. After
# that every StartDiscovery is answered "success" without asking the kernel, so
# scans silently find nothing and every StopDiscovery fails with InProgress,
# until bluetoothd is restarted. bleak 2.1.1 does not recover from this.
BLUEZ_ADAPTER_PATH = "/org/bluez/hci0"
_failed_recoveries = 0


def _is_in_progress(err: BaseException) -> bool:
    return "InProgress" in str(err) or "Operation already in progress" in str(err)


async def _adapter_call(bus: MessageBus, member: str) -> Optional[str]:
    """Call an Adapter1 method; return the D-Bus error name, or None on success."""
    reply = await asyncio.wait_for(bus.call(Message(
        destination="org.bluez",
        path=BLUEZ_ADAPTER_PATH,
        interface="org.bluez.Adapter1",
        member=member,
    )), timeout=15.0)
    if reply is None or reply.message_type == MessageType.ERROR:
        return (reply.error_name if reply is not None else "no reply") or "unknown error"
    return None


async def recover_bluez_discovery() -> bool:
    """Clear bluetoothd's stale discovery state. Returns True if recovered."""
    global _failed_recoveries
    print("BlueZ discovery looks stuck - attempting recovery...")
    recovered = False
    bus = None
    try:
        bus = await asyncio.wait_for(MessageBus(bus_type=BusType.SYSTEM).connect(), timeout=10.0)
        # Same probe as bleak >= 3.1: re-register a discovery session without
        # touching the filter (so no real unfiltered discovery starts), then
        # stop it; the stop takes bluetoothd's idle path and resets the flag.
        err = await _adapter_call(bus, "StartDiscovery")
        if err is None:
            err = await _adapter_call(bus, "StopDiscovery")
            recovered = err is None or err == "org.bluez.Error.NotReady"
            if not recovered:
                print(f"Recovery StopDiscovery failed: {err}")
        elif err == "org.bluez.Error.InProgress":
            # This fresh connection already counts as discovering: stale state.
            print("Recovery StartDiscovery returned InProgress")
        else:
            print(f"Recovery StartDiscovery failed: {err}")
    except Exception as e:
        print(f"Recovery probe error: {type(e).__name__}: {e}")
    finally:
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:
                pass

    if recovered:
        _failed_recoveries = 0
        print("BlueZ discovery recovered")
        return True

    _failed_recoveries += 1
    print("Restarting bluetooth service to reset the adapter...")
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", "systemctl", "restart", "bluetooth",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=30.0)
        await asyncio.sleep(3.0)
    except Exception as e:
        print(f"Bluetooth restart failed: {e}")

    # bluetoothd restarted, so this process's D-Bus connection to it is gone.
    # Exit and let systemd (Restart=always) start a fresh process.
    print("Exiting so systemd restarts the scale monitor with a fresh Bluetooth connection")
    sys.stdout.flush()
    sys.exit(1)


async def stop_scanner(scanner: BleakScanner) -> Optional[BaseException]:
    """Stop the scanner; never raises. Returns the error, if any."""
    try:
        await asyncio.wait_for(scanner.stop(), timeout=20.0)
        return None
    except Exception as e:
        return e


# ────────────────────────────────────────────────
# Offline upload queue
# ────────────────────────────────────────────────

def _queue_pending(entry: dict):
    """Persist an upload that failed so it can be retried later."""
    try:
        entry = dict(entry)
        entry.setdefault("queued_at", time.time())
        with PENDING_FILE.open("a") as f:
            f.write(json.dumps(entry) + "\n")
        print(f"Queued upload for retry ({PENDING_FILE.name})")
    except Exception as e:
        print(f"Could not queue upload: {e}")


async def _post_entry(session: aiohttp.ClientSession, entry: dict) -> bool:
    """POST a queued entry with the same payload format as a live upload."""
    headers = {"X-API-Key": HEALTH_API_KEY, "Content-Type": "application/json"}
    if entry.get("phantom"):
        payload = {"date": entry["date"], "phantom": True}
        url = f"{HEALTH_API_URL}?profileId=phantom"
    else:
        payload = {"date": entry["date"], "weight": entry["weight"]}
        url = f"{HEALTH_API_URL}?profileId={entry['profile_id']}"
    try:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status == 200:
                return True
            print(f"Retry upload failed ({resp.status}): {await resp.text()}")
            # 4xx (other than 408/429) won't succeed by retrying
            if 400 <= resp.status < 500 and resp.status not in (408, 429):
                return True
            return False
    except Exception as e:
        print(f"Retry upload error: {e}")
        return False


async def pending_upload_worker():
    """Retry queued uploads every minute. Does not reset the active profile
    or cast to the TV, since those belong to the moment of the weigh-in."""
    while True:
        await asyncio.sleep(PENDING_RETRY_INTERVAL)
        try:
            if not PENDING_FILE.exists():
                continue
            lines = [l for l in PENDING_FILE.read_text().splitlines() if l.strip()]
            if not lines:
                PENDING_FILE.unlink(missing_ok=True)
                continue
            remaining = []
            sent = 0
            async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
                for line in lines:
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    if time.time() - entry.get("queued_at", time.time()) > PENDING_MAX_AGE:
                        print(f"Dropping queued upload older than 3 days: {entry.get('date')}")
                        continue
                    if not remaining and await _post_entry(session, entry):
                        sent += 1
                    else:
                        remaining.append(entry)
            if sent:
                print(f"Retried {sent} queued upload(s) successfully")
            if remaining:
                tmp = PENDING_FILE.with_suffix(".tmp")
                tmp.write_text("".join(json.dumps(e) + "\n" for e in remaining))
                tmp.replace(PENDING_FILE)
            else:
                PENDING_FILE.unlink(missing_ok=True)
        except Exception as e:
            print(f"Pending upload worker error: {e}")


def sd_notify(message: str):
    """Send a systemd notification (no-op outside systemd)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(message.encode())
    except Exception:
        pass


async def watchdog_worker():
    """Ping systemd's watchdog; if the event loop hangs, systemd restarts us."""
    usec = os.environ.get("WATCHDOG_USEC")
    if not usec:
        return
    interval = max(1.0, int(usec) / 1_000_000 / 3)
    while True:
        sd_notify("WATCHDOG=1")
        await asyncio.sleep(interval)



class ScaleClient:
    """
    Manages BLE connection to a Chipsea-based bathroom scale.

    Uses iOS-style immediate connection: continuous scanning with
    instant connection when the scale is detected.
    """

    def __init__(self, device_address: str = SCALE_ADDRESS):
        self.device_address = device_address
        self.state = ConnectionState.IDLE
        self.client: Optional[BleakClient] = None

        # Weight tracking
        self.current_weight_kg: Optional[float] = None
        self._stable_weight_uploaded = False

        # Long-lived scanner: started once and kept running while idle, so we
        # don't hit the BlueZ StopDiscovery race every 60 s.
        self._scanner: Optional[BleakScanner] = None
        self._scanner_started_at = 0.0
        self._found_event = asyncio.Event()
        self._found_device: Optional[BLEDevice] = None
        self._last_heartbeat = time.monotonic()

    def _on_detected(self, device: BLEDevice, adv_data):
        # Match by address or name
        if device.address == self.device_address or \
           (device.name and "Chipsea" in device.name):
            if self._found_device is None:
                self._found_device = device
                self._found_event.set()

    async def _start_scanner(self) -> bool:
        """Start the long-lived scanner. Returns False on failure."""
        # DuplicateData=True: report every advertisement, so a scale that is
        # still cached in BlueZ from an earlier session is still detected
        # without running `bluetoothctl remove` before every scan.
        scanner = BleakScanner(
            detection_callback=self._on_detected,
            bluez={"filters": {"DuplicateData": True}},
        )
        try:
            await asyncio.wait_for(scanner.start(), timeout=20.0)
        except Exception as e:
            print(f"Scan error: {e}")
            await stop_scanner(scanner)
            if _is_in_progress(e) or isinstance(e, asyncio.TimeoutError):
                await recover_bluez_discovery()
            return False
        self._scanner = scanner
        self._scanner_started_at = time.monotonic()
        self.state = ConnectionState.SCANNING
        print("Scanning for scale... (step on scale now)")
        return True

    async def _stop_scanner(self):
        scanner, self._scanner = self._scanner, None
        if scanner is None:
            return
        err = await stop_scanner(scanner)
        if err is not None:
            print(f"Scan error: {err}")
            if _is_in_progress(err) or isinstance(err, asyncio.TimeoutError):
                await recover_bluez_discovery()

    async def scan_and_connect(self) -> Optional[BleakClient]:
        """
        Keep one scan running while idle and connect IMMEDIATELY when the
        scale is detected. The scanner is only stopped to connect (or on a
        periodic safety refresh / error).
        """
        if self._scanner is None:
            if not await self._start_scanner():
                self.state = ConnectionState.IDLE
                return None
        elif time.monotonic() - self._scanner_started_at > SCAN_RESTART_INTERVAL:
            # Periodic safety refresh in case BlueZ silently stopped delivering
            await self._stop_scanner()
            if not await self._start_scanner():
                self.state = ConnectionState.IDLE
                return None

        try:
            await asyncio.wait_for(self._found_event.wait(), timeout=SCAN_TIMEOUT)
        except asyncio.TimeoutError:
            now = time.monotonic()
            if now - self._last_heartbeat >= HEARTBEAT_INTERVAL:
                self._last_heartbeat = now
                print("Still scanning - scale not detected")
            return None

        device = self._found_device
        self._found_device = None
        self._found_event.clear()
        if device is None:
            return None

        # Stop scanning BEFORE connecting
        await self._stop_scanner()

        print(f"Found: {device.name or 'Unnamed'} ({device.address})")

        # Clear stale BlueZ device state before connecting
        await clear_bluez_cache(device.address)

        return await self._connect_to_device(device)

    async def _connect_to_device(self, device: BLEDevice) -> Optional[BleakClient]:
        """Connect to device with retry logic. Retry delay only on failure."""
        self.state = ConnectionState.CONNECTING

        for attempt in range(MAX_RETRIES):
            suffix = f" (attempt {attempt + 1})" if attempt > 0 else ""
            print(f"Connecting to {device.address}...{suffix}")

            client = None
            try:
                client = BleakClient(
                    device,
                    disconnected_callback=self._on_disconnect,
                    timeout=CONNECT_TIMEOUT
                )

                await client.connect()

                if client.is_connected:
                    self.client = client
                    self.state = ConnectionState.CONNECTED
                    print("Connected!")
                    return client

            except BleakDBusError as e:
                error_str = str(e)
                if "InProgress" in error_str:
                    print("BlueZ busy - clearing cache...")
                    await clear_bluez_cache(self.device_address)
                else:
                    print(f"DBus error: {e}")

            except (BleakError, TimeoutError, asyncio.TimeoutError) as e:
                print(f"Connection failed: {e}")

            except Exception as e:
                print(f"Error: {type(e).__name__}: {e}")

            # Cleanup failed client
            if client:
                try:
                    await client.disconnect()
                except Exception:
                    pass

            # Retry delay only on FAILURE (like iOS)
            if attempt < MAX_RETRIES - 1:
                print(f"Retrying in {RETRY_DELAY}s...")
                await asyncio.sleep(RETRY_DELAY)

        print("Failed to connect after retries")
        self.state = ConnectionState.IDLE
        return None

    def _on_disconnect(self, client: BleakClient):
        """Handle disconnection."""
        if self.state == ConnectionState.CONNECTED:
            print("Disconnected from scale")
        self.state = ConnectionState.IDLE
        self.client = None
        self._stable_weight_uploaded = False

    async def setup_and_monitor(self, client: BleakClient):
        """Setup notifications and monitor for weight data."""
        try:
            # Discover services
            services = client.services

            # Find FFF0 service
            target_service = None
            for service in services:
                if "fff0" in str(service.uuid).lower():
                    target_service = service
                    break

            if not target_service:
                print("FFF0 service not found")
                return

            # Find characteristics
            notify_char = None
            write_char = None

            for char in target_service.characteristics:
                uuid = str(char.uuid).lower()
                if "fff1" in uuid or "fff4" in uuid:
                    if "notify" in char.properties:
                        notify_char = char
                if "fff2" in uuid or "fff5" in uuid:
                    if "write" in char.properties or "write-without-response" in char.properties:
                        write_char = char

            if not notify_char or not write_char:
                print("Required characteristics not found")
                return

            # Enable notifications
            await client.start_notify(notify_char.uuid, self._on_notification)
            print("Notifications enabled")

            # Send init command
            await client.write_gatt_char(write_char.uuid, INIT_COMMAND, response=True)
            print("Ready - waiting for weight...")

            # Monitor until disconnected
            while client.is_connected:
                await asyncio.sleep(0.5)

        except Exception as e:
            print(f"Communication error: {e}")
        finally:
            # If setup failed while still connected, disconnect so the main
            # loop doesn't sit in CONNECTED forever.
            if client.is_connected:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            if self.state != ConnectionState.IDLE:
                self.state = ConnectionState.IDLE

    def _on_notification(self, sender, data: bytearray):
        """Handle weight data notifications."""
        weight, is_stable = self._parse_weight(data)

        if weight is not None:
            self.current_weight_kg = weight

            if is_stable:
                print(f"Stable weight: {weight:.2f} kg")

                # Upload once per measurement session
                if not self._stable_weight_uploaded:
                    self._stable_weight_uploaded = True
                    asyncio.create_task(self._upload_weight(weight))

    def _parse_weight(self, data: bytearray) -> tuple[Optional[float], bool]:
        """Parse weight from BLE packet. Returns (weight_kg, is_stable)."""
        if len(data) < 8:
            return None, False

        # Chipsea protocol: CA A0 [type] 02 [indicator] [high] [low] ...
        # type: F2=intermediate, F3=real-time, F4=stable
        # indicator: 04=measuring, 05=stable
        if (data[0] == 0xCA and data[1] == 0xA0 and
            data[2] in (0xF2, 0xF3, 0xF4) and
            data[3] == 0x02 and data[4] in (0x04, 0x05)):

            raw = (data[5] << 8) | data[6]
            kg = raw / 100.0

            is_stable = (data[2] == 0xF4 and data[4] == 0x05)

            if 0.0 < kg < 300.0:
                return kg, is_stable

        return None, False

    async def _get_active_profile(self, session: aiohttp.ClientSession) -> str:
        """Fetch who's next from the active-profile API. Falls back to default."""
        try:
            async with session.get(ACTIVE_PROFILE_URL) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    profile = data.get("profileId", DEFAULT_PROFILE)
                    print(f"Active profile: {profile}")
                    return profile
        except Exception as e:
            print(f"Could not fetch active profile (using default): {e}")
        return DEFAULT_PROFILE

    async def _reset_active_profile(self, session: aiohttp.ClientSession):
        """Reset active profile back to default after a successful upload."""
        try:
            headers = {
                "X-API-Key": HEALTH_API_KEY,
                "Content-Type": "application/json"
            }
            async with session.post(
                ACTIVE_PROFILE_URL,
                json={"profileId": DEFAULT_PROFILE},
                headers=headers
            ) as resp:
                if resp.status == 200:
                    print("Active profile reset to default")
        except Exception as e:
            print(f"Could not reset active profile: {e}")

    async def _upload_phantom(self, session: aiohttp.ClientSession):
        """Send a phantom-recorded payload — real weight is discarded."""
        payload = {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "phantom": True,
        }
        headers = {
            "X-API-Key": HEALTH_API_KEY,
            "Content-Type": "application/json",
        }
        url = f"{HEALTH_API_URL}?profileId=phantom"
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                if resp.status == 200:
                    print("Phantom weigh-in recorded (no real data stored)")
                else:
                    text = await resp.text()
                    print(f"Phantom upload failed ({resp.status}): {text}")
                    if resp.status >= 500 or resp.status in (408, 429):
                        _queue_pending({"date": payload["date"], "phantom": True})
        except Exception as e:
            print(f"Phantom upload error: {e}")
            _queue_pending({"date": payload["date"], "phantom": True})

    async def _upload_weight(self, weight_kg: float):
        """Upload weight to Apple Health API under the active profile.

        If the active profile is 'phantom', the real weight is discarded and
        a phantom payload is sent instead so the scale session is acknowledged
        without persisting any personal data.
        """
        headers = {
            "X-API-Key": HEALTH_API_KEY,
            "Content-Type": "application/json",
        }
        profile_id: Optional[str] = None
        date_str = datetime.now().strftime("%Y-%m-%d")

        try:
            async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
                # 1. Who's stepping on?
                profile_id = await self._get_active_profile(session)

                # 2. Phantom mode — discard real weight, send phantom ping
                if profile_id == "phantom":
                    print("Phantom mode active — real weight discarded")
                    await self._upload_phantom(session)
                    await self._reset_active_profile(session)
                    # Do not cast real weight to TV in phantom mode
                    return

                # 3. Normal upload to the real profile
                payload = {
                    "date": date_str,
                    "weight": round(weight_kg, 2),
                }
                url = f"{HEALTH_API_URL}?profileId={profile_id}"
                async with session.post(url, json=payload, headers=headers) as resp:
                    if resp.status == 200:
                        print(f"Uploaded: {weight_kg:.2f} kg → profile '{profile_id}'")
                        # 4. Reset so next person isn't misrouted
                        await self._reset_active_profile(session)
                        # 5. Show weight on Living Room TV
                        await self._notify_tv(weight_kg, profile_id)
                    else:
                        text = await resp.text()
                        print(f"Upload failed ({resp.status}): {text}")
                        if resp.status >= 500 or resp.status in (408, 429):
                            _queue_pending({"date": date_str, "weight": round(weight_kg, 2), "profile_id": profile_id})
        except Exception as e:
            print(f"Upload error: {e}")
            if profile_id is not None:
                if profile_id == "phantom":
                    _queue_pending({"date": date_str, "phantom": True})
                else:
                    _queue_pending({"date": date_str, "weight": round(weight_kg, 2), "profile_id": profile_id})
            else:
                # Couldn't even learn the profile; keep it for the default profile
                _queue_pending({"date": date_str, "weight": round(weight_kg, 2), "profile_id": DEFAULT_PROFILE})

    async def _notify_tv(self, weight_kg: Optional[float], profile_id: str):
        """Cast a short weight card to the TV (non-blocking for BLE loop)."""
        try:
            if weight_kg is None:
                # Phantom: skip TV so real numbers never flash
                print("TV notify skipped (phantom mode)")
                return
            # pychromecast is synchronous — run in a worker thread
            await asyncio.to_thread(notify_weight_on_tv, weight_kg, profile_id)
        except Exception as e:
            print(f"TV notify failed (non-fatal): {e}")


# ────────────────────────────────────────────────
# Main entry point
# ────────────────────────────────────────────────

async def main():
    scale = ScaleClient(device_address=SCALE_ADDRESS)

    print("="*50)
    print("BLE Scale Monitor")
    print("="*50)
    print(f"Target: {SCALE_ADDRESS}")
    print("Step on the scale to take a measurement")
    print()

    background = [
        asyncio.create_task(pending_upload_worker()),
        asyncio.create_task(watchdog_worker()),
    ]
    sd_notify("READY=1")

    try:
        while True:
            if scale.state in (ConnectionState.IDLE, ConnectionState.SCANNING):
                client = await scale.scan_and_connect()

                if client:
                    await scale.setup_and_monitor(client)
                elif scale._scanner is None:
                    # Scanner failed to start - back off before retrying
                    await asyncio.sleep(RETRY_DELAY)
                # else: still scanning; loop straight back to waiting
            else:
                await asyncio.sleep(0.5)

    except KeyboardInterrupt:
        print("\nStopped by user")
    finally:
        for task in background:
            task.cancel()
        await scale._stop_scanner()
        if scale.client and scale.client.is_connected:
            await scale.client.disconnect()
        print("Cleanup done.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Terminated.")
