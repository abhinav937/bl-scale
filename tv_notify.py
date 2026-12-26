"""
Cast a short weight notification to a Chromecast / Google TV.

Shows a minimal full-screen card, then best-effort restores whatever
was on the TV before (works well for Cast media; Android apps like
Peacock/Netflix often resume when the cast session ends, but that is
not guaranteed by the Cast API).
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

# ────────────────────────────────────────────────
# TV / cast configuration
# ────────────────────────────────────────────────
TV_HOST = "192.168.12.125"          # Living Room TV (TCL + Chromecast)
TV_FRIENDLY_NAME = "Living Room TV"
NOTIFY_PORT = 8765
DISPLAY_SECONDS = 12                # Keep short so resume feels seamless
ASSET_DIR = Path("/tmp/scale_notify")
IMAGE_NAME = "weight.png"

# Set False to skip casting when something else is already playing
INTERRUPT_IF_BUSY = True

# Toggle file — create/remove with the `scale-tv` CLI (no service restart needed)
#   scale-tv off  → creates this file → notifications skipped
#   scale-tv on   → removes this file → notifications resume
DISABLE_FLAG = Path(__file__).resolve().parent / ".tv_notify_off"

_server: Optional[ThreadingHTTPServer] = None
_server_lock = threading.Lock()
_lan_ip: Optional[str] = None


def is_tv_notify_enabled() -> bool:
    """True unless the disable flag file is present."""
    return not DISABLE_FLAG.exists()


def set_tv_notify_enabled(enabled: bool) -> None:
    """Enable or disable TV notifications via the flag file."""
    if enabled:
        if DISABLE_FLAG.exists():
            DISABLE_FLAG.unlink()
    else:
        DISABLE_FLAG.write_text(
            "TV weight notifications are OFF.\n"
            "Run: scale-tv on\n",
            encoding="utf-8",
        )


@dataclass
class TvSession:
    """Snapshot of what the TV was doing before we interrupted."""
    app_id: Optional[str] = None
    display_name: Optional[str] = None
    content_id: Optional[str] = None
    content_type: Optional[str] = None
    current_time: float = 0.0
    player_state: Optional[str] = None
    title: Optional[str] = None
    stream_type: str = "BUFFERED"

    @property
    def has_resumable_media(self) -> bool:
        """True if we can re-cast the same media URL and seek."""
        if not self.content_id:
            return False
        cid = self.content_id
        # Only resume URLs we can re-request (not opaque app-internal ids)
        return cid.startswith("http://") or cid.startswith("https://")

    @property
    def is_idle(self) -> bool:
        return not self.app_id


def _get_lan_ip() -> str:
    """Prefer the home-LAN address (not Tailscale) so the TV can reach us."""
    global _lan_ip
    if _lan_ip:
        return _lan_ip
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.12.1", 80))
        _lan_ip = s.getsockname()[0]
    except Exception:
        _lan_ip = "192.168.12.194"
    finally:
        s.close()
    return _lan_ip


def _ensure_http_server() -> None:
    """Start a tiny static file server once (thread-safe)."""
    global _server
    with _server_lock:
        if _server is not None:
            return
        ASSET_DIR.mkdir(parents=True, exist_ok=True)

        class _Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(ASSET_DIR), **kwargs)

            def log_message(self, format, *args):  # noqa: A003
                return

            def end_headers(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                super().end_headers()

        try:
            ThreadingHTTPServer.allow_reuse_address = True
            _server = ThreadingHTTPServer(("0.0.0.0", NOTIFY_PORT), _Handler)
            t = threading.Thread(
                target=_server.serve_forever, name="tv-notify-http", daemon=True
            )
            t.start()
        except OSError as e:
            if getattr(e, "errno", None) == 98:  # Address already in use
                _server = None
            else:
                raise


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = (
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        )
        if bold
        else (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        )
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _render_card(weight_kg: float, profile: str, subtitle: str = "Weight logged") -> Path:
    """
    Minimal 1080p card: black field, weight, unit, optional profile.

    No gradients, cards, pills, or chrome — just the number.
    """
    del subtitle  # unused — kept for call-site compatibility
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    path = ASSET_DIR / IMAGE_NAME

    W, H = 1920, 1080
    # Near-black (not pure #000 so TV black-level looks natural)
    bg = (12, 12, 12)
    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    f_weight = _load_font(200, bold=True)
    f_unit = _load_font(42, bold=False)
    f_profile = _load_font(28, bold=False)

    weight_str = f"{weight_kg:.2f}"
    cx, cy = W // 2, H // 2 - 20

    # Weight number — pure white, dead center
    draw.text((cx, cy), weight_str, fill=(255, 255, 255), font=f_weight, anchor="mm")

    # Unit directly under the number
    draw.text((cx, cy + 120), "kg", fill=(120, 120, 120), font=f_unit, anchor="mm")

    # Profile only if not the default noise
    if profile and profile.lower() not in ("default", ""):
        draw.text(
            (cx, cy + 200),
            profile.lower(),
            fill=(80, 80, 80),
            font=f_profile,
            anchor="mm",
        )

    img.save(path, "PNG", optimize=True)
    return path


def _snapshot_session(cast: Any) -> TvSession:
    """Capture enough state to attempt a restore after our notification."""
    session = TvSession()
    try:
        status = cast.status
        if status:
            session.app_id = status.app_id
            session.display_name = status.display_name
    except Exception:
        pass

    try:
        mc = cast.media_controller
        ms = mc.status
        if ms:
            session.content_id = ms.content_id or None
            session.content_type = ms.content_type or None
            session.current_time = float(ms.current_time or 0.0)
            session.player_state = ms.player_state or None
            session.title = ms.title or None
            if ms.stream_type:
                session.stream_type = ms.stream_type
    except Exception:
        pass

    return session


def _restore_session(cast: Any, pychromecast: Any, previous: TvSession) -> None:
    """
    Best-effort restore after the weight card.

    Reality check:
    - Cast media with an http(s) content URL → re-play + seek (good).
    - YouTube / DMR without a recoverable URL → relaunch app only.
    - Android apps (Peacock, Netflix, …) → ending the cast session often
      returns the TV to that app; we never force-quit them first. Full
      mid-stream resume is not exposed by the Cast API.
    """
    idle = {
        None,
        pychromecast.IDLE_APP_ID,
        getattr(pychromecast, "APP_BACKDROP", None),
    }

    # 1) Exact media resume when we have a real URL
    if previous.has_resumable_media:
        try:
            print(
                f"TV restore: replaying media "
                f"({previous.title or previous.content_id[:48]}…) @ {previous.current_time:.0f}s"
            )
            cast.start_app(pychromecast.APP_MEDIA_RECEIVER)
            for _ in range(15):
                time.sleep(0.3)
                if cast.app_id == pychromecast.APP_MEDIA_RECEIVER:
                    break
            mc = cast.media_controller
            mc.play_media(
                previous.content_id,
                content_type=previous.content_type or "video/mp4",
                title=previous.title or "",
                stream_type=previous.stream_type or "BUFFERED",
                current_time=previous.current_time,
                autoplay=True,
            )
            try:
                mc.block_until_active(timeout=10)
            except Exception:
                pass
            # Extra seek in case current_time on play_media was ignored
            if previous.current_time > 2:
                time.sleep(0.8)
                try:
                    mc.seek(previous.current_time)
                except Exception:
                    pass
            print("TV restore: media resume requested")
            return
        except Exception as e:
            print(f"TV restore media failed: {e}")

    # 2) End our cast session — Android TV often resumes the previous app
    try:
        cast.quit_app()
        time.sleep(1.2)
    except Exception as e:
        print(f"TV restore quit_app: {e}")

    # 3) If still idle and we knew a non-idle app, try relaunching it
    prev_app = previous.app_id
    if prev_app and prev_app not in idle and prev_app != pychromecast.APP_MEDIA_RECEIVER:
        try:
            # Give the OS a moment to restore on its own
            time.sleep(0.8)
            current = cast.app_id
            if current in idle or current is None:
                print(f"TV restore: relaunching app {previous.display_name or prev_app}")
                cast.start_app(prev_app)
                time.sleep(1.5)
                print(f"TV restore: app_id now {cast.app_id}")
            else:
                print(f"TV restore: OS resumed {cast.status.display_name if cast.status else current}")
        except Exception as e:
            print(f"TV restore start_app failed: {e}")
    else:
        print("TV restore: cast session ended (idle / no prior app)")


def notify_weight_on_tv(weight_kg: float, profile: str = "default") -> bool:
    """
    Show a weight card on the Living Room TV, then restore prior playback.

    Returns True on success. Failures are non-fatal (logged via print).
    Honors the scale-tv on/off flag (no service restart required).
    """
    if not is_tv_notify_enabled():
        print("TV notify skipped (disabled — run: scale-tv on)")
        return False

    try:
        import pychromecast
    except ImportError:
        print("TV notify skipped: pychromecast not installed")
        return False

    browser = None
    try:
        _ensure_http_server()
        _render_card(weight_kg, profile)
        ip = _get_lan_ip()
        url = f"http://{ip}:{NOTIFY_PORT}/{IMAGE_NAME}?t={int(time.time())}"

        chromecasts, browser = pychromecast.get_listed_chromecasts(
            friendly_names=[TV_FRIENDLY_NAME],
            known_hosts=[TV_HOST],
        )
        if not chromecasts:
            print(f"TV notify: device not found ({TV_FRIENDLY_NAME})")
            return False

        cast = chromecasts[0]
        cast.wait(timeout=10)

        # Snapshot BEFORE we take over (do not quit_app first — that kills resume)
        previous = _snapshot_session(cast)
        if previous.display_name or previous.app_id:
            print(
                f"TV notify: was playing "
                f"{previous.display_name or previous.app_id}"
                + (f" / {previous.title}" if previous.title else "")
            )
        else:
            print("TV notify: TV was idle")

        if not INTERRUPT_IF_BUSY and not previous.is_idle:
            idle_ids = {None, pychromecast.IDLE_APP_ID, pychromecast.APP_BACKDROP}
            if previous.app_id not in idle_ids:
                print(f"TV notify skipped: busy with {previous.display_name}")
                return False

        # Take over WITHOUT an upfront quit_app — better resume odds on Android TV
        cast.start_app(pychromecast.APP_MEDIA_RECEIVER)
        for _ in range(20):
            time.sleep(0.35)
            if cast.app_id == pychromecast.APP_MEDIA_RECEIVER:
                break

        mc = cast.media_controller
        mc.play_media(url, content_type="image/png", title=f"{weight_kg:.2f} kg")
        try:
            mc.block_until_active(timeout=12)
        except Exception:
            pass

        print(
            f"TV notify: showing {weight_kg:.2f} kg on {TV_FRIENDLY_NAME} "
            f"({DISPLAY_SECONDS}s)"
        )
        time.sleep(DISPLAY_SECONDS)

        # Restore previous content / app
        _restore_session(cast, pychromecast, previous)
        return True

    except Exception as e:
        print(f"TV notify error: {type(e).__name__}: {e}")
        return False
    finally:
        if browser is not None:
            try:
                pychromecast.discovery.stop_discovery(browser)
            except Exception:
                pass


def _cli(argv: Optional[list[str]] = None) -> int:
    """CLI: scale-tv on|off|status|test  (also: python tv_notify.py …)."""
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    cmd = (args[0] if args else "status").lower()

    if cmd in ("off", "disable", "stop"):
        set_tv_notify_enabled(False)
        print("TV notifications: OFF")
        print("(takes effect on next weigh-in — no restart needed)")
        return 0
    if cmd in ("on", "enable", "start"):
        set_tv_notify_enabled(True)
        print("TV notifications: ON")
        return 0
    if cmd in ("status", "st"):
        state = "ON" if is_tv_notify_enabled() else "OFF"
        print(f"TV notifications: {state}")
        print(f"flag file: {DISABLE_FLAG}")
        print(f"exists: {DISABLE_FLAG.exists()}")
        return 0
    if cmd in ("test", "demo"):
        if not is_tv_notify_enabled():
            print("TV notifications are OFF — run: scale-tv on")
            return 1
        weight = float(args[1]) if len(args) > 1 else 69.40
        profile = args[2] if len(args) > 2 else "default"
        ok = notify_weight_on_tv(weight, profile=profile)
        print("result:", ok)
        return 0 if ok else 1
    if cmd in ("-h", "--help", "help"):
        print(
            "Usage: scale-tv <command>\n"
            "\n"
            "  on       Enable TV weight notifications\n"
            "  off      Disable TV weight notifications\n"
            "  status   Show current state\n"
            "  test     Cast a sample card (optional: kg profile)\n"
            "\n"
            "Examples:\n"
            "  scale-tv off\n"
            "  scale-tv on\n"
            "  scale-tv status\n"
            "  scale-tv test 71.5 default\n"
        )
        return 0

    print(f"Unknown command: {cmd}  (try: scale-tv help)")
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
