from __future__ import annotations

import errno
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tomllib
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import click

DEFAULT_CONFIG = Path("~/git-stuff/swaypie/menu.toml").expanduser()
DEFAULT_ICON_SUBDIR = Path("assets/icons")


def default_socket_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(runtime) / "swaypie.sock"


def resolve_icon_cache_dir(
    config_path: Path,
    cfg: dict[str, Any] | None = None,
    cli_override: Path | None = None,
) -> Path:
    """Resolve the persistent icon directory inside the project.

    Precedence order:
    1. --icon-cache (CLI flag)
    2. SWAYPIE_ICON_CACHE environment variable
    3. `icon_cache` key (or `[icons].cache_dir`) in menu.toml
    4. `<menu.toml-dir>/assets/icons` (inside the project)
    """
    if cli_override is not None:
        return cli_override.expanduser()

    env_val = os.environ.get("SWAYPIE_ICON_CACHE")
    if env_val:
        return Path(env_val).expanduser()

    if cfg is not None:
        raw = cfg.get("icon_cache") or (cfg.get("icons") or {}).get("cache_dir")
        if raw:
            p = Path(str(raw)).expanduser()
            return p if p.is_absolute() else (config_path.resolve().parent / p)

    return config_path.resolve().parent / DEFAULT_ICON_SUBDIR


def draw_rounded_slice_path(
    cr: Any,
    cx: float,
    cy: float,
    inner_r: float,
    outer_r: float,
    a0: float,
    a1: float,
    border_radius: float = 3.0,
) -> None:
    """Trace an annular sector path on `cr` with optional rounded corners."""
    da = a1 - a0
    r = float(border_radius)
    if r <= 0.0 or outer_r <= inner_r or da <= 0.0 or da >= 2.0 * math.pi - 1e-4:
        cr.new_path()
        cr.arc(cx, cy, outer_r, a0, a1)
        cr.arc_negative(cx, cy, inner_r, a1, a0)
        cr.close_path()
        return

    r = min(r, (outer_r - inner_r) * 0.49)
    half_da = da * 0.5
    if half_da < math.pi * 0.5:
        s = math.sin(half_da)
        r = min(r, inner_r * s / max(1e-6, 1.0 - s), outer_r * s / (1.0 + s))
    if r <= 0.2:
        cr.new_path()
        cr.arc(cx, cy, outer_r, a0, a1)
        cr.arc_negative(cx, cy, inner_r, a1, a0)
        cr.close_path()
        return

    r_in = inner_r + r
    r_out = outer_r - r
    d_in = math.asin(min(1.0, r / r_in))
    d_out = math.asin(min(1.0, r / r_out))

    c1x = cx + r_out * math.cos(a0 + d_out)
    c1y = cy + r_out * math.sin(a0 + d_out)
    c2x = cx + r_out * math.cos(a1 - d_out)
    c2y = cy + r_out * math.sin(a1 - d_out)
    c3x = cx + r_in * math.cos(a1 - d_in)
    c3y = cy + r_in * math.sin(a1 - d_in)
    c4x = cx + r_in * math.cos(a0 + d_in)
    c4y = cy + r_in * math.sin(a0 + d_in)

    cr.new_path()
    cr.arc(c1x, c1y, r, a0 - math.pi * 0.5, a0 + d_out)
    cr.arc(cx, cy, outer_r, a0 + d_out, a1 - d_out)
    cr.arc(c2x, c2y, r, a1 - d_out, a1 + math.pi * 0.5)
    cr.arc(c3x, c3y, r, a1 + math.pi * 0.5, a1 - d_in + math.pi)
    cr.arc_negative(cx, cy, inner_r, a1 - d_in, a0 + d_in)
    cr.arc(c4x, c4y, r, a0 + d_in - math.pi, a0 - math.pi * 0.5)
    cr.close_path()


def compute_selected_slice(
    dx: float,
    dy: float,
    item_count: int,
    deadzone: float = 26.0,
    angle_offset: float = -math.pi / 2.0,
) -> int:
    """Return the hovered slice index, or -1 if inside deadzone or empty."""
    if item_count <= 0 or math.hypot(dx, dy) < deadzone:
        return -1
    angle = (math.atan2(dy, dx) - angle_offset) % (2.0 * math.pi)
    step = (2.0 * math.pi) / item_count
    return int(angle // step) % item_count


def _send_socket(sock_path: Path, payload: dict[str, Any], timeout: float = 0.25) -> dict[str, Any] | None:
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(sock_path))
            client.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            data = client.recv(4096)
            return json.loads(data.decode("utf-8")) if data else {"ok": True}
    except OSError:
        return None


def _spawn_overlay(
    config_path: Path,
    profile: str,
    release_button: int | None,
    icon_cache: Path | None = None,
) -> None:
    cmd = [
        sys.executable,
        "-m",
        "swaypie",
        "--config",
        str(config_path),
    ]
    if icon_cache is not None:
        cmd += ["--icon-cache", str(icon_cache)]
    cmd += [
        "serve",
        "--once",
        "--profile",
        profile,
    ]
    if release_button is not None:
        cmd += ["--release-button", str(release_button)]
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _ext_from_url_or_content_type(url: str, content_type: str) -> str:
    ct = content_type.lower()
    if "svg" in ct:
        return ".svg"
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in (".svg", ".png", ".webp", ".jpg", ".jpeg"):
        return suffix
    return ".png"


def _download_icon(url: str, cache_dir: Path, force: bool = False, timeout: float = 10.0) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    for ext in (".svg", ".png", ".webp", ".jpg", ".jpeg"):
        existing = cache_dir / f"{digest}{ext}"
        if existing.exists() and not force:
            return existing

    req = Request(url, headers={"User-Agent": "swaypie/0.2"})
    with urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        content_type = resp.headers.get("Content-Type", "")
    ext = _ext_from_url_or_content_type(url, content_type)
    dest = cache_dir / f"{digest}{ext}"
    tmp = cache_dir / f".{digest}{ext}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return dest


def run_overlay(
    config_path: Path,
    sock_path: Path,
    profile: str = "default",
    release_button: int | None = None,
    once: bool = False,
    icon_cache_override: Path | None = None,
) -> None:
    import cairo
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    try:
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GtkLayerShell
    except (ValueError, ImportError):
        GtkLayerShell = None

    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    class IconResolver:
        """Resolve icons without blocking the draw loop (uses persistent project cache)."""

        def __init__(self, cache_dir: Path) -> None:
            self.cache_dir = cache_dir
            self.theme = Gtk.IconTheme.get_default()
            self._pixbuf_cache: dict[tuple[str, int], GdkPixbuf.Pixbuf | None] = {}

        def set_cache_dir(self, cache_dir: Path) -> None:
            self.cache_dir = cache_dir
            self._pixbuf_cache.clear()

        def _cached_remote_path(self, url: str) -> Path | None:
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
            for ext in (".svg", ".png", ".webp", ".jpg", ".jpeg"):
                candidate = self.cache_dir / f"{digest}{ext}"
                if candidate.exists():
                    return candidate
            return None

        def load_pixbuf(self, item: dict[str, Any], size: int = 34) -> GdkPixbuf.Pixbuf | None:
            key = (json.dumps(item, sort_keys=True), size)
            if key in self._pixbuf_cache:
                return self._pixbuf_cache[key]

            pixbuf: GdkPixbuf.Pixbuf | None = None

            icon_file = item.get("icon_file") or item.get("svg")
            if icon_file:
                p = Path(str(icon_file)).expanduser()
                if p.exists():
                    try:
                        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(p), size, size, True)
                    except GLib.Error:
                        pixbuf = None

            if pixbuf is None and item.get("icon_url"):
                cached = self._cached_remote_path(str(item["icon_url"]))
                if cached:
                    try:
                        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(cached), size, size, True)
                    except GLib.Error:
                        pixbuf = None

            if pixbuf is None and item.get("icon_theme") and self.theme is not None:
                try:
                    pixbuf = self.theme.load_icon(
                        str(item["icon_theme"]),
                        size,
                        Gtk.IconLookupFlags.FORCE_SIZE,
                    )
                except GLib.Error:
                    pixbuf = None

            self._pixbuf_cache[key] = pixbuf
            return pixbuf

        def clear(self) -> None:
            self._pixbuf_cache.clear()

    class RadialOverlayWindow(Gtk.Window):
        ANGLE_OFFSET = -math.pi / 2.0

        def __init__(self, config: dict[str, Any], icons: IconResolver, exit_on_close: bool = False, on_close_cb: Any = None) -> None:
            super().__init__(type=Gtk.WindowType.TOPLEVEL)
            self.config = config
            self.icons = icons
            self.exit_on_close = exit_on_close
            self._on_close_cb = on_close_cb

            self.active_profile = "default"
            self.release_button: int | None = None
            self.is_visible_menu = False
            self.stack: list[tuple[str, list[dict[str, Any]]]] = []
            self.cx: float | None = None
            self.cy: float | None = None
            self._last_pointer_x: float | None = None
            self._last_pointer_y: float | None = None
            self._has_fresh_pointer = False
            self._swaysock_hint: str | None = None
            self._rebase_sent = False
            self.selected: int = -1
            self._last_open_monotonic_us = 0
            self.debounce_us = 120_000
            self._open_seq = 0
            self._probe_windows: list[Gtk.Window] = []
            self._probe_timeout_id: int | None = None
            self._rebase_timer_id: int | None = None
            self._center_fallback_id: int | None = None

            self.set_app_paintable(True)
            self.set_decorated(False)
            self.set_skip_taskbar_hint(True)
            self.set_skip_pager_hint(True)

            screen = self.get_screen()
            visual = screen.get_rgba_visual() if screen else None
            if visual is not None:
                self.set_visual(visual)

            if GtkLayerShell is not None:
                GtkLayerShell.init_for_window(self)
                GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
                GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.EXCLUSIVE)
                GtkLayerShell.set_exclusive_zone(self, -1)
                for anchor in (
                    GtkLayerShell.Edge.TOP,
                    GtkLayerShell.Edge.BOTTOM,
                    GtkLayerShell.Edge.LEFT,
                    GtkLayerShell.Edge.RIGHT,
                ):
                    GtkLayerShell.set_anchor(self, anchor, True)

            self.drawing_area = Gtk.DrawingArea()
            self.drawing_area.add_events(
                Gdk.EventMask.ENTER_NOTIFY_MASK
                | Gdk.EventMask.POINTER_MOTION_MASK
                | Gdk.EventMask.BUTTON_PRESS_MASK
                | Gdk.EventMask.BUTTON_RELEASE_MASK
                | Gdk.EventMask.KEY_PRESS_MASK
            )
            self.drawing_area.connect("draw", self.on_draw)
            self.drawing_area.connect("enter-notify-event", self.on_enter)
            self.drawing_area.connect("motion-notify-event", self.on_motion)
            self.drawing_area.connect("button-press-event", self.on_button_press)
            self.drawing_area.connect("button-release-event", self.on_button_release)
            self.add(self.drawing_area)

            self.add_events(
                Gdk.EventMask.ENTER_NOTIFY_MASK
                | Gdk.EventMask.POINTER_MOTION_MASK
            )
            self.connect("enter-notify-event", self.on_enter)
            self.connect("motion-notify-event", self.on_motion)
            self.connect("configure-event", self.on_configure)
            self.connect("map-event", self.on_map)
            self.connect("key-press-event", self.on_key_press)
            self.connect("delete-event", self.on_delete_event)

        @property
        def theme(self) -> dict[str, Any]:
            t = self.config.get("theme", {})
            return t if isinstance(t, dict) else {}

        @property
        def preferences(self) -> dict[str, Any]:
            p = self.config.get("preferences", {})
            return p if isinstance(p, dict) else {}

        @property
        def current_items(self) -> list[dict[str, Any]]:
            if not self.stack:
                return []
            return self.stack[-1][1]

        def reload_config(self, config: dict[str, Any], cache_dir: Path) -> None:
            self.config = config
            self.icons.set_cache_dir(cache_dir)
            if self.is_visible_menu:
                profiles = self.config.get("profiles", {})
                if self.active_profile in profiles:
                    items = profiles[self.active_profile].get("items", [])
                    self.stack = [(self.active_profile, items)]
                    self.selected = -1
                self.drawing_area.queue_draw()

        @staticmethod
        def _dbg(msg: str) -> None:
            if os.environ.get("SWAYPIE_DEBUG"):
                print(f"[swaypie-dbg] {msg}", file=sys.stderr, flush=True)

        def _cancel_pending_timers(self) -> None:
            if self._probe_timeout_id is not None:
                GLib.source_remove(self._probe_timeout_id)
                self._probe_timeout_id = None
            if self._rebase_timer_id is not None:
                GLib.source_remove(self._rebase_timer_id)
                self._rebase_timer_id = None
            if self._center_fallback_id is not None:
                GLib.source_remove(self._center_fallback_id)
                self._center_fallback_id = None

        def _destroy_probes(self) -> None:
            for pwin in self._probe_windows:
                try:
                    pwin.destroy()
                except Exception:
                    pass
            self._probe_windows.clear()

        @staticmethod
        def _match_monitor_for_rect(display: Gdk.Display, rx: int, ry: int) -> Gdk.Monitor | None:
            for idx in range(display.get_n_monitors()):
                mon = display.get_monitor(idx)
                if mon is not None:
                    g = mon.get_geometry()
                    if int(g.x) == rx and int(g.y) == ry:
                        return mon
            return None

        @staticmethod
        def _match_monitor_for_point(display: Gdk.Display, gx: float, gy: float) -> Gdk.Monitor | None:
            for idx in range(display.get_n_monitors()):
                mon = display.get_monitor(idx)
                if mon is not None:
                    g = mon.get_geometry()
                    if g.x <= gx < (g.x + g.width) and g.y <= gy < (g.y + g.height):
                        return mon
            return None

        @staticmethod
        def _discover_swaysock(hint: str | None = None) -> str | None:
            for candidate in (hint, os.environ.get("SWAYSOCK")):
                if candidate and Path(candidate).exists():
                    return str(candidate)
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            try:
                socks = sorted(
                    Path(runtime_dir).glob("sway-ipc.*.sock"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                for sock in socks:
                    if sock.exists():
                        return str(sock)
            except OSError:
                pass
            return None

        _SWAY_IPC_TYPES: dict[str, int] = {
            "get_outputs": 3,
            "get_seats": 101,
        }

        def _swaymsg_json(self, msg_type: str, swaysock: str | None = None) -> Any:
            sock = self._discover_swaysock(swaysock)
            ipc_code = self._SWAY_IPC_TYPES.get(msg_type)
            if sock and ipc_code is not None:
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                        s.settimeout(0.35)
                        s.connect(sock)
                        s.sendall(b"i3-ipc" + struct.pack("<II", 0, ipc_code))
                        hdr = b""
                        while len(hdr) < 14:
                            chunk = s.recv(14 - len(hdr))
                            if not chunk:
                                break
                            hdr += chunk
                        if len(hdr) == 14 and hdr[:6] == b"i3-ipc":
                            length, _rtype = struct.unpack("<II", hdr[6:14])
                            body = bytearray()
                            while len(body) < length:
                                chunk = s.recv(min(65536, length - len(body)))
                                if not chunk:
                                    break
                                body.extend(chunk)
                            if len(body) == length:
                                if not os.environ.get("SWAYSOCK"):
                                    os.environ["SWAYSOCK"] = sock
                                return json.loads(body.decode("utf-8"))
                except Exception:
                    pass
            cmd = ["swaymsg"]
            if sock:
                cmd.extend(["--socket", sock])
                if not os.environ.get("SWAYSOCK"):
                    os.environ["SWAYSOCK"] = sock
            cmd.extend(["-t", msg_type, "-r"])
            raw = subprocess.check_output(cmd, timeout=0.5)
            return json.loads(raw)

        def _detect_pointer_via_sway(
            self, swaysock: str | None = None
        ) -> tuple[Gdk.Monitor | None, float | None, float | None]:
            display = Gdk.Display.get_default()
            if display is None or display.get_n_monitors() <= 0:
                return None, None, None
            try:
                seats = self._swaymsg_json("get_seats", swaysock=swaysock)
            except Exception:
                return None, None, None

            gx: float | None = None
            gy: float | None = None
            if isinstance(seats, list):
                for seat in seats:
                    if not isinstance(seat, dict):
                        continue
                    cursor = seat.get("cursor")
                    if isinstance(cursor, dict) and "x" in cursor and "y" in cursor:
                        try:
                            gx = float(cursor["x"])
                            gy = float(cursor["y"])
                            break
                        except (TypeError, ValueError):
                            continue
            if gx is None or gy is None:
                return None, None, None

            try:
                outputs = self._swaymsg_json("get_outputs", swaysock=swaysock)
                if isinstance(outputs, list):
                    for out in outputs:
                        if not isinstance(out, dict) or not out.get("active", True):
                            continue
                        rect = out.get("rect") or {}
                        rx = int(rect.get("x", 0))
                        ry = int(rect.get("y", 0))
                        rw = int(rect.get("width", 0))
                        rh = int(rect.get("height", 0))
                        if rw > 0 and rh > 0 and rx <= gx < (rx + rw) and ry <= gy < (ry + rh):
                            mon = self._match_monitor_for_rect(display, rx, ry) or self._match_monitor_for_point(display, gx, gy)
                            return mon, gx - rx, gy - ry
            except Exception:
                pass

            mon = self._match_monitor_for_point(display, gx, gy)
            if mon is not None:
                g = mon.get_geometry()
                return mon, gx - float(g.x), gy - float(g.y)
            return None, None, None

        def _detect_focused_monitor(self, swaysock: str | None = None) -> Gdk.Monitor | None:
            display = Gdk.Display.get_default()
            if display is None or display.get_n_monitors() <= 0:
                return None
            try:
                outputs = self._swaymsg_json("get_outputs", swaysock=swaysock)
                for out in outputs:
                    if out.get("focused"):
                        rect = out.get("rect") or {}
                        rx, ry = int(rect.get("x", 0)), int(rect.get("y", 0))
                        mon = self._match_monitor_for_rect(display, rx, ry)
                        if mon is not None:
                            return mon
            except Exception:
                pass
            return display.get_primary_monitor() or display.get_monitor(0)

        def _sway_run_command(self, command: str, swaysock: str | None = None) -> bool:
            sock = self._discover_swaysock(swaysock or self._swaysock_hint)
            if not sock:
                return False
            payload = command.encode("utf-8")
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    s.connect(sock)
                    s.sendall(b"i3-ipc" + struct.pack("<II", len(payload), 0) + payload)
                    hdr = b""
                    while len(hdr) < 14:
                        chunk = s.recv(14 - len(hdr))
                        if not chunk:
                            return False
                        hdr += chunk
                    if hdr[:6] != b"i3-ipc":
                        return False
                    length, _rtype = struct.unpack("<II", hdr[6:14])
                    body = bytearray()
                    while len(body) < length:
                        chunk = s.recv(min(65536, length - len(body)))
                        if not chunk:
                            break
                        body.extend(chunk)
                    if len(body) == length and not os.environ.get("SWAYSOCK"):
                        os.environ["SWAYSOCK"] = sock
                    return len(body) == length
            except Exception as exc:
                self._dbg(f"_sway_run_command({command!r}) failed: {exc}")
                return False

        def _rebase_cursor_via_sway(self, seq: int) -> bool:
            if seq != self._open_seq or not self.is_visible_menu:
                return False
            if self.cx is not None:
                return False
            ok = self._sway_run_command("seat - cursor move 0 0")
            self._dbg(f"_rebase_cursor_via_sway seq={seq} ok={ok}")
            return ok

        def _rebase_cursor_if_needed(self, seq: int) -> bool:
            self._rebase_timer_id = None
            if seq != self._open_seq or not self.is_visible_menu or self.cx is not None:
                return False
            self._rebase_cursor_via_sway(seq)
            return False

        def _show_on_monitor(self, mon: Gdk.Monitor | None, seq: int) -> None:
            if seq != self._open_seq or not self.is_visible_menu:
                return
            self._dbg(f"_show_on_monitor seq={seq} cx={self.cx} cy={self.cy} mon={mon.get_model() if mon else None}")
            if GtkLayerShell is not None and mon is not None:
                try:
                    GtkLayerShell.set_monitor(self, mon)
                except Exception:
                    pass
            self.show_all()
            self.present()
            if self.cx is None:
                # Never poll Gdk.Window.get_device_position() before a fresh wl_pointer event:
                # GTK3 Wayland retains the previous click coords in GdkWaylandDevice across windows.
                # Sway does not emit wl_pointer.enter on newly mapped EXCLUSIVE layer surfaces,
                # so request a zero-delta cursor rebase via Sway IPC (with a short retry).
                self._rebase_timer_id = GLib.timeout_add(45, self._rebase_cursor_if_needed, seq)
                self._center_fallback_id = GLib.timeout_add(800, self._fallback_center_if_needed, seq)
            self.drawing_area.queue_draw()

        def _fallback_center_if_needed(self, seq: int) -> bool:
            self._center_fallback_id = None
            if seq != self._open_seq or not self.is_visible_menu or self.cx is not None:
                return False
            alloc = self.drawing_area.get_allocation()
            if alloc.width > 1 and alloc.height > 1:
                self.cx = alloc.width / 2.0
                self.cy = alloc.height / 2.0
                self._dbg(f"_fallback_center_if_needed seq={seq} -> ({self.cx}, {self.cy})")
                self.drawing_area.queue_draw()
            return False

        def _on_probe_event(self, widget: Gtk.Widget, event: Any, mon: Gdk.Monitor, seq: int) -> bool:
            if seq != self._open_seq or not self.is_visible_menu:
                return False
            alloc = widget.get_allocation()
            if alloc.width <= 1 or alloc.height <= 1:
                return False
            ex, ey = float(event.x), float(event.y)
            if ex == 0.0 and ey == 0.0:
                return False
            self._dbg(f"_on_probe_event seq={seq} type={event.type.value_name if hasattr(event, 'type') else '?'} ex={ex} ey={ey} widget={type(widget).__name__}")
            self._cancel_pending_timers()
            self._destroy_probes()
            self._last_pointer_x = ex
            self._last_pointer_y = ey
            self._has_fresh_pointer = True
            self.cx = ex
            self.cy = ey
            self._show_on_monitor(mon, seq)
            return True

        def _on_probe_timeout(self, seq: int) -> bool:
            self._probe_timeout_id = None
            if seq != self._open_seq or not self.is_visible_menu:
                return False
            self._dbg(f"_on_probe_timeout seq={seq} (no probe event received)")
            self._destroy_probes()
            self._show_on_monitor(self._detect_focused_monitor(), seq)
            return False

        def _start_multimonitor_probe(self, display: Gdk.Display, seq: int) -> None:
            self._destroy_probes()
            for idx in range(display.get_n_monitors()):
                mon = display.get_monitor(idx)
                if mon is None:
                    continue
                pwin = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
                pwin.set_decorated(False)
                pwin.set_app_paintable(True)
                screen = pwin.get_screen()
                visual = screen.get_rgba_visual() if screen else None
                if visual is not None:
                    pwin.set_visual(visual)
                if GtkLayerShell is not None:
                    GtkLayerShell.init_for_window(pwin)
                    GtkLayerShell.set_layer(pwin, GtkLayerShell.Layer.OVERLAY)
                    GtkLayerShell.set_keyboard_mode(pwin, GtkLayerShell.KeyboardMode.NONE)
                    GtkLayerShell.set_exclusive_zone(pwin, -1)
                    for anchor in (
                        GtkLayerShell.Edge.TOP,
                        GtkLayerShell.Edge.BOTTOM,
                        GtkLayerShell.Edge.LEFT,
                        GtkLayerShell.Edge.RIGHT,
                    ):
                        GtkLayerShell.set_anchor(pwin, anchor, True)
                    GtkLayerShell.set_monitor(pwin, mon)
                def _draw_transparent(_w: Gtk.Widget, cr: cairo.Context) -> bool:
                    cr.set_operator(cairo.OPERATOR_SOURCE)
                    cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
                    cr.paint()
                    return False

                pwin.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.POINTER_MOTION_MASK)
                pwin.connect("enter-notify-event", self._on_probe_event, mon, seq)
                pwin.connect("motion-notify-event", self._on_probe_event, mon, seq)
                area = Gtk.DrawingArea()
                area.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.POINTER_MOTION_MASK)
                area.connect("draw", _draw_transparent)
                area.connect("enter-notify-event", self._on_probe_event, mon, seq)
                area.connect("motion-notify-event", self._on_probe_event, mon, seq)
                pwin.add(area)
                self._probe_windows.append(pwin)
                pwin.show_all()
            self._rebase_timer_id = GLib.timeout_add(25, self._rebase_cursor_if_needed, seq)
            self._probe_timeout_id = GLib.timeout_add(180, self._on_probe_timeout, seq)

        def open_profile(
            self,
            prof: str,
            rel_btn: int | None = None,
            swaysock: str | None = None,
        ) -> dict[str, Any]:
            now = GLib.get_monotonic_time()
            debounce_us = int(float(self.preferences.get("debounce_ms", 120)) * 1000)
            if self.is_visible_menu and (now - self._last_open_monotonic_us) < debounce_us:
                return {"ok": True, "debounced": True}

            profiles = self.config.get("profiles", {})
            if prof not in profiles:
                return {"ok": False, "error": f"Profile '{prof}' not found."}

            self._cancel_pending_timers()
            self._destroy_probes()
            self._open_seq += 1
            seq = self._open_seq
            self._last_open_monotonic_us = now
            if rel_btn is None:
                pref_btn = self.preferences.get("release_button", 0)
                if isinstance(pref_btn, int) and pref_btn > 0:
                    rel_btn = pref_btn
            was_visible = self.is_visible_menu
            visible_px, visible_py = self._current_pointer_pos() if was_visible else (None, None)

            self.active_profile = prof
            self.release_button = rel_btn
            self.stack = [(prof, list(profiles[prof].get("items", [])))]
            self.cx = None
            self.cy = None
            self._last_pointer_x = None
            self._last_pointer_y = None
            self._has_fresh_pointer = False
            self._swaysock_hint = swaysock
            self._rebase_sent = False
            self.selected = -1
            self.is_visible_menu = True

            if was_visible and visible_px is not None and visible_py is not None:
                self.cx = visible_px
                self.cy = visible_py
                self._last_pointer_x = visible_px
                self._last_pointer_y = visible_py
                self._has_fresh_pointer = True
                self._dbg(f"open_profile prof={prof} seq={seq} reused visible pointer=({visible_px}, {visible_py})")
                self._show_on_monitor(self._detect_focused_monitor(swaysock=swaysock), seq)
                return {"ok": True, "profile": prof, "pos_source": "visible_pointer", "cx": visible_px, "cy": visible_py}

            sway_mon, sway_cx, sway_cy = self._detect_pointer_via_sway(swaysock=swaysock)
            self._dbg(f"open_profile prof={prof} seq={seq} sway_seats=({sway_cx}, {sway_cy})")
            if sway_cx is not None and sway_cy is not None:
                self.cx = sway_cx
                self.cy = sway_cy
                self._show_on_monitor(sway_mon or self._detect_focused_monitor(swaysock=swaysock), seq)
                return {"ok": True, "profile": prof, "pos_source": "sway_seats", "cx": sway_cx, "cy": sway_cy}

            display = Gdk.Display.get_default()
            n_mon = display.get_n_monitors() if display is not None else 0
            self._dbg(f"open_profile starting probe n_mon={n_mon} GtkLayerShell={GtkLayerShell is not None}")
            if GtkLayerShell is not None and display is not None and n_mon > 1:
                self._start_multimonitor_probe(display, seq)
            else:
                self._show_on_monitor(self._detect_focused_monitor(swaysock=swaysock), seq)
            return {"ok": True, "profile": prof}

        def close_menu(self) -> dict[str, Any]:
            self._open_seq += 1
            self._cancel_pending_timers()
            self._destroy_probes()
            self.is_visible_menu = False
            self.cx = None
            self.cy = None
            self._last_pointer_x = None
            self._last_pointer_y = None
            self._has_fresh_pointer = False
            self.selected = -1
            self.stack.clear()
            if self._on_close_cb is not None:
                try:
                    self._on_close_cb(self)
                except Exception:
                    pass
                self._on_close_cb = None
            self.destroy()
            if self.exit_on_close:
                Gtk.main_quit()
            return {"ok": True}

        def _update_selection(self, x: float, y: float) -> None:
            self._last_pointer_x = x
            self._last_pointer_y = y
            self._has_fresh_pointer = True
            if self.cx is None or self.cy is None:
                self._cancel_pending_timers()
                self.cx, self.cy = x, y
                self._dbg(f"_update_selection set cx/cy=({self.cx}, {self.cy})")
            dx = x - self.cx
            dy = y - self.cy
            deadzone = float(self.theme.get("deadzone", 26.0))
            if self.preferences.get("close_on_click_outside", False) and not self._is_click_inside_slice(x, y):
                new_sel = -1
            else:
                new_sel = compute_selected_slice(
                    dx,
                    dy,
                    len(self.current_items),
                    deadzone=deadzone,
                    angle_offset=self.ANGLE_OFFSET,
                )
            if new_sel != self.selected:
                self.selected = new_sel
            self.drawing_area.queue_draw()

        def _current_pointer_pos(self) -> tuple[float | None, float | None]:
            if not self._has_fresh_pointer:
                return None, None
            gdk_win = self.drawing_area.get_window() or self.get_window()
            if gdk_win is not None:
                display = gdk_win.get_display()
                seat = display.get_default_seat() if display else None
                pointer = seat.get_pointer() if seat else None
                if pointer is not None:
                    try:
                        _win, px, py, _mask = gdk_win.get_device_position(pointer)
                        alloc = self.drawing_area.get_allocation()
                        if (px != 0 or py != 0) and 0 <= px <= alloc.width and 0 <= py <= alloc.height:
                            return float(px), float(py)
                    except Exception:
                        pass
            return self._last_pointer_x, self._last_pointer_y

        def activate_from_external(self) -> dict[str, Any]:
            if not self.is_visible_menu:
                return {"ok": True, "visible": False}
            px, py = self._current_pointer_pos()
            if px is not None and py is not None:
                if self.preferences.get("close_on_click_outside", False) and not self._is_click_inside_slice(px, py):
                    self.close_menu()
                    return {"ok": True, "closed_outside": True}
                self._update_selection(px, py)
            self.activate_selected()
            return {"ok": True, "activated": True}

        def activate_selected(self) -> None:
            items = self.current_items
            if self.selected < 0 or self.selected >= len(items):
                self.close_menu()
                return

            item = items[self.selected]
            submenu = item.get("submenu")
            profiles = self.config.get("profiles", {})
            if submenu and submenu in profiles:
                self.stack.append((submenu, list(profiles[submenu].get("items", []))))
                self.selected = -1
                self.drawing_area.queue_draw()
                return

            cmd = item.get("exec")
            if cmd:
                if isinstance(cmd, str):
                    subprocess.Popen(cmd, shell=True, start_new_session=True)
                else:
                    subprocess.Popen([str(part) for part in cmd], start_new_session=True)
            self.close_menu()

        def on_delete_event(self, *_args: Any) -> bool:
            self.close_menu()
            return True

        def on_configure(self, *_args: Any) -> bool:
            return False

        def on_map(self, *_args: Any) -> bool:
            if self.cx is None and not self._rebase_sent:
                self._rebase_sent = True
                seq = self._open_seq
                GLib.idle_add(lambda: (self._rebase_cursor_via_sway(seq), False)[1])
            return False

        def on_enter(self, widget: Gtk.Widget, event: Gdk.EventCrossing) -> bool:
            if not self.is_visible_menu:
                return False
            self._dbg(f"on_enter cx={self.cx} ex={event.x} ey={event.y} mode={event.mode}")
            alloc = widget.get_allocation()
            if alloc.width <= 1 or alloc.height <= 1:
                return False
            ex, ey = float(event.x), float(event.y)
            if ex == 0.0 and ey == 0.0:
                return False
            self._last_pointer_x = ex
            self._last_pointer_y = ey
            self._has_fresh_pointer = True
            if self.cx is None:
                self._cancel_pending_timers()
                self.cx, self.cy = ex, ey
                self._dbg(f"on_enter set cx/cy=({self.cx}, {self.cy})")
                self.drawing_area.queue_draw()
            return False

        def on_motion(self, _widget: Gtk.Widget, event: Gdk.EventMotion) -> bool:
            if not self.is_visible_menu:
                return False
            if self.cx is None:
                self._dbg(f"on_motion setting cx/cy=({event.x}, {event.y})")
            self._update_selection(float(event.x), float(event.y))
            return True

        def on_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
            if event.keyval == Gdk.KEY_Escape:
                self.close_menu()
                return True
            if event.keyval in (Gdk.KEY_BackSpace, Gdk.KEY_Left):
                if len(self.stack) > 1:
                    self.stack.pop()
                    self.selected = -1
                    self.drawing_area.queue_draw()
                else:
                    self.close_menu()
                return True
            if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                self.activate_selected()
                return True
            return False

        def _is_click_inside_slice(self, x: float, y: float) -> bool:
            if self.cx is None or self.cy is None:
                return False
            dist = math.hypot(x - self.cx, y - self.cy)
            inner_r = float(self.theme.get("inner_radius", 52.0))
            outer_r = float(self.theme.get("outer_radius", 168.0))
            return inner_r <= dist <= outer_r

        def on_button_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
            if self.cx is None:
                self._update_selection(float(event.x), float(event.y))

            if event.button == 3:
                if len(self.stack) > 1:
                    self.stack.pop()
                    self.selected = -1
                    self.drawing_area.queue_draw()
                else:
                    self.close_menu()
                return True

            if event.button == 1 and self.release_button is None:
                ex, ey = float(event.x), float(event.y)
                if self.preferences.get("close_on_click_outside", False) and not self._is_click_inside_slice(ex, ey):
                    self.close_menu()
                    return True
                self._update_selection(ex, ey)
                self.activate_selected()
                return True

            return False

        def on_button_release(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
            if self.release_button is not None and event.button == self.release_button:
                ex, ey = float(event.x), float(event.y)
                if self.preferences.get("close_on_click_outside", False) and not self._is_click_inside_slice(ex, ey):
                    self.close_menu()
                    return True
                self._update_selection(ex, ey)
                self.activate_selected()
                return True
            return False

        def on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
            if not self.is_visible_menu:
                return True

            bg = self.theme.get("bg", [0.06, 0.06, 0.08, 0.25])
            cr.set_source_rgba(*bg)
            cr.paint()

            if self.cx is None or self.cy is None:
                return True

            items = self.current_items
            if not items:
                return True

            cx, cy = self.cx, self.cy
            inner_r = float(self.theme.get("inner_radius", 52.0))
            outer_r = float(self.theme.get("outer_radius", 168.0))
            slice_rgba = self.theme.get("slice", [0.11, 0.13, 0.18, 0.92])
            hover_rgba = self.theme.get("hover", [0.24, 0.54, 0.95, 0.95])
            border_rgba = self.theme.get("border", [0.35, 0.65, 0.95, 0.55])
            text_rgba = self.theme.get("text", [0.90, 0.94, 0.98, 0.96])

            border_radius = float(self.theme.get("border_radius", 3.0))
            step = (2.0 * math.pi) / len(items)
            gap = 0.025 if len(items) > 1 else 0.0

            for idx, item in enumerate(items):
                a0 = idx * step + self.ANGLE_OFFSET + gap
                a1 = (idx + 1) * step + self.ANGLE_OFFSET - gap
                mid = (a0 + a1) / 2.0

                draw_rounded_slice_path(cr, cx, cy, inner_r, outer_r, a0, a1, border_radius)

                if idx == self.selected:
                    cr.set_source_rgba(*hover_rgba)
                else:
                    cr.set_source_rgba(*slice_rgba)
                cr.fill_preserve()
                cr.set_source_rgba(*border_rgba)
                cr.set_line_width(1.5)
                cr.stroke()

                mid_r = (inner_r + outer_r) / 2.0
                ix = cx + math.cos(mid) * mid_r
                iy = cy + math.sin(mid) * mid_r

                icon_size = max(8, min(128, int(round(float(self.theme.get("icon_size", 24))))))
                pixbuf = self.icons.load_pixbuf(item, size=icon_size)
                glyph = "" if pixbuf is not None else str(item.get("glyph") or "")

                raw_label = str(item.get("label") or "")
                lines = [ln for ln in raw_label.replace("\\n", "\n").split("\n") if ln.strip()] if raw_label else []

                icon_h = 0.0
                g_ext = None
                if pixbuf is not None:
                    pw = float(pixbuf.get_width())
                    ph = float(pixbuf.get_height())
                    icon_h = ph
                elif glyph:
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                    cr.set_font_size(22.0)
                    g_ext = cr.text_extents(glyph)
                    icon_h = float(g_ext.height)

                text_h = 0.0
                line_exts: list[Any] = []
                line_step = 0.0
                first_top_to_base = 0.0
                if lines:
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                    cr.set_font_size(12.0)
                    f_ascent, f_descent, _f_height, _mx, _my = cr.font_extents()
                    line_step = max(f_ascent + f_descent, 15.0)
                    for ln in lines:
                        line_exts.append(cr.text_extents(ln))
                    first_top_to_base = -float(line_exts[0].y_bearing)
                    last_base_to_bot = float(line_exts[-1].y_bearing + line_exts[-1].height)
                    text_h = (len(lines) - 1) * line_step + first_top_to_base + last_base_to_bot

                has_icon = (pixbuf is not None) or bool(glyph)
                has_text = bool(lines)
                item_gap = (6.0 if pixbuf is not None else 5.0) if (has_icon and has_text) else 0.0
                total_h = icon_h + item_gap + text_h
                block_top_y = iy - total_h / 2.0

                if pixbuf is not None:
                    Gdk.cairo_set_source_pixbuf(cr, pixbuf, ix - pw / 2.0, block_top_y)
                    cr.paint()
                elif glyph and g_ext is not None:
                    cr.set_source_rgba(*text_rgba)
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                    cr.set_font_size(22.0)
                    gx = ix - (g_ext.x_bearing + g_ext.width / 2.0)
                    gy = block_top_y - g_ext.y_bearing
                    cr.move_to(gx, gy)
                    cr.show_text(glyph)

                if lines:
                    cr.set_source_rgba(*text_rgba)
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                    cr.set_font_size(12.0)
                    text_top_y = block_top_y + (icon_h + item_gap if has_icon else 0.0)
                    base_y = text_top_y + first_top_to_base
                    for l_idx, (ln, l_ext) in enumerate(zip(lines, line_exts)):
                        lx = ix - (l_ext.x_bearing + l_ext.width / 2.0)
                        ly = base_y + l_idx * line_step
                        cr.move_to(lx, ly)
                        cr.show_text(ln)

            # Subtle center indicator (shows submenu back hint when nested)
            cr.new_path()
            cr.arc(cx, cy, max(12.0, inner_r * 0.45), 0.0, 2.0 * math.pi)
            cr.set_source_rgba(*slice_rgba)
            cr.fill_preserve()
            cr.set_source_rgba(*border_rgba)
            cr.set_line_width(1.2)
            cr.stroke()

            if len(self.stack) > 1:
                cr.set_source_rgba(*text_rgba)
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(14.0)
                back_txt = "↩"
                ext = cr.text_extents(back_txt)
                cr.move_to(cx - (ext.x_bearing + ext.width / 2.0), cy - (ext.y_bearing + ext.height / 2.0))
                cr.show_text(back_txt)

            return True

    class OverlayManager:
        """Creates a fresh RadialOverlayWindow per open so GTK3/Wayland never reuses stale pointer coords."""

        def __init__(self, config: dict[str, Any], icons: IconResolver, exit_on_close: bool = False) -> None:
            self.config = config
            self.icons = icons
            self.exit_on_close = exit_on_close
            self.active_win: RadialOverlayWindow | None = None
            self._last_open_monotonic_us = 0

        def _on_win_closed(self, win: RadialOverlayWindow) -> None:
            if self.active_win is win:
                self.active_win = None

        def reload_config(self, config: dict[str, Any], cache_dir: Path) -> None:
            self.config = config
            self.icons.set_cache_dir(cache_dir)
            if self.active_win is not None:
                self.active_win.reload_config(config, cache_dir)

        def open_profile(
            self,
            prof: str,
            rel_btn: int | None = None,
            swaysock: str | None = None,
        ) -> dict[str, Any]:
            now = GLib.get_monotonic_time()
            prefs = self.config.get("preferences", {})
            debounce_ms = prefs.get("debounce_ms", 120) if isinstance(prefs, dict) else 120
            debounce_us = int(float(debounce_ms) * 1000)
            if (
                self.active_win is not None
                and self.active_win.is_visible_menu
                and (now - self._last_open_monotonic_us) < debounce_us
            ):
                return {"ok": True, "debounced": True}

            profiles = self.config.get("profiles", {})
            if prof not in profiles:
                return {"ok": False, "error": f"Profile '{prof}' not found."}

            visible_px: float | None = None
            visible_py: float | None = None
            if self.active_win is not None:
                if self.active_win.is_visible_menu:
                    visible_px, visible_py = self.active_win._current_pointer_pos()
                old_win = self.active_win
                self.active_win = None
                old_win._on_close_cb = None
                old_win._cancel_pending_timers()
                old_win._destroy_probes()
                old_win.is_visible_menu = False
                old_win.destroy()

            self._last_open_monotonic_us = now
            win = RadialOverlayWindow(
                self.config,
                icons=self.icons,
                exit_on_close=self.exit_on_close,
                on_close_cb=self._on_win_closed,
            )
            self.active_win = win
            resp = win.open_profile(prof=prof, rel_btn=rel_btn, swaysock=swaysock)
            if visible_px is not None and visible_py is not None and win.cx is None:
                win._cancel_pending_timers()
                win.cx = visible_px
                win.cy = visible_py
                win._last_pointer_x = visible_px
                win._last_pointer_y = visible_py
                win._has_fresh_pointer = True
                win._dbg(f"OverlayManager reused visible pointer=({visible_px}, {visible_py})")
                win.drawing_area.queue_draw()
            return resp

        def close_menu(self) -> dict[str, Any]:
            if self.active_win is not None:
                return self.active_win.close_menu()
            return {"ok": True}

        def activate_from_external(self) -> dict[str, Any]:
            if self.active_win is not None:
                return self.active_win.activate_from_external()
            return {"ok": True, "visible": False}

    class SocketOverlayServer:
        """AF_UNIX server integrated into the GTK main loop via GLib.io_add_watch."""

        def __init__(self, s_path: Path, c_path: Path, window: RadialOverlayWindow) -> None:
            self.sock_path = s_path
            self.config_path = c_path
            self.window = window
            self.server_sock: socket.socket | None = None
            self.watch_id: int | None = None
            self._own_stat: tuple[int, int] | None = None

        def start(self) -> None:
            self.sock_path.parent.mkdir(parents=True, exist_ok=True)
            if self.sock_path.exists():
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.settimeout(0.05)
                        probe.connect(str(self.sock_path))
                        probe.sendall(b'{"cmd":"ping"}\n')
                        if probe.recv(128):
                            raise RuntimeError(f"Another server is already running at {self.sock_path}")
                except OSError:
                    self.sock_path.unlink(missing_ok=True)

            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self.sock_path))
            sock.listen(16)
            sock.setblocking(False)
            os.chmod(self.sock_path, 0o600)

            st = self.sock_path.stat()
            self._own_stat = (st.st_dev, st.st_ino)
            self.server_sock = sock

            condition = GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR
            self.watch_id = GLib.io_add_watch(sock.fileno(), condition, self._on_accept)

        def _on_accept(self, _fd: int, condition: GLib.IOCondition) -> bool:
            if condition & (GLib.IOCondition.HUP | GLib.IOCondition.ERR) or self.server_sock is None:
                return False

            while True:
                try:
                    conn, _ = self.server_sock.accept()
                except (BlockingIOError, OSError):
                    break

                with conn:
                    conn.settimeout(0.25)
                    chunks: list[bytes] = []
                    while True:
                        try:
                            data = conn.recv(4096)
                        except OSError:
                            break
                        if not data:
                            break
                        chunks.append(data)
                        if b"\n" in data:
                            break

                    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
                    response = self._handle_message(raw)
                    try:
                        conn.sendall((json.dumps(response) + "\n").encode("utf-8"))
                    except OSError:
                        pass

            return True

        def _handle_message(self, raw: str) -> dict[str, Any]:
            if not raw:
                return {"ok": False, "error": "empty message"}
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"invalid JSON: {exc}"}

            cmd = str(msg.get("cmd", "")).lower()
            if cmd == "ping":
                return {"ok": True, "pong": True}
            if cmd == "open":
                return self.window.open_profile(
                    prof=str(msg.get("profile", "default")),
                    rel_btn=msg.get("release_button"),
                    swaysock=msg.get("swaysock"),
                )
            if cmd == "close":
                return self.window.close_menu()
            if cmd == "activate":
                return self.window.activate_from_external()
            if cmd == "reload":
                try:
                    cfg = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
                except OSError as exc:
                    return {"ok": False, "error": f"failed to read config: {exc}"}
                new_cache = resolve_icon_cache_dir(self.config_path, cfg, icon_cache_override)
                self.window.reload_config(cfg, new_cache)
                return {
                    "ok": True,
                    "reloaded": str(self.config_path),
                    "icon_cache": str(new_cache),
                }
            if cmd == "quit":
                GLib.idle_add(Gtk.main_quit)
                return {"ok": True, "stopping": True}
            return {"ok": False, "error": f"unknown command: {cmd}"}

        def stop(self) -> None:
            if self.watch_id is not None:
                GLib.source_remove(self.watch_id)
                self.watch_id = None
            if self.server_sock is not None:
                try:
                    self.server_sock.close()
                except OSError:
                    pass
                self.server_sock = None
            if self._own_stat is not None:
                try:
                    st = self.sock_path.stat()
                    if (st.st_dev, st.st_ino) == self._own_stat:
                        self.sock_path.unlink(missing_ok=True)
                except OSError as exc:
                    if exc.errno != errno.ENOENT:
                        pass
                self._own_stat = None

    cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
    cache_dir = resolve_icon_cache_dir(config_path, cfg, icon_cache_override)
    icons = IconResolver(cache_dir=cache_dir)
    win = OverlayManager(cfg, icons=icons, exit_on_close=once)

    server: SocketOverlayServer | None = None
    if not once:
        server = SocketOverlayServer(s_path=sock_path, c_path=config_path, window=win)
        server.start()

    def _on_signal(_signum: int, _frame: Any) -> None:
        GLib.idle_add(Gtk.main_quit)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    if once:
        win.open_profile(prof=profile, rel_btn=release_button)

    try:
        Gtk.main()
    finally:
        if server is not None:
            server.stop()


@click.group()
@click.option("--config", "config_path", type=click.Path(path_type=Path), default=DEFAULT_CONFIG, show_default=True)
@click.option("--socket", "socket_path", type=click.Path(path_type=Path), default=None, help="Path to the UNIX socket.")
@click.option(
    "--icon-cache",
    "icon_cache",
    type=click.Path(path_type=Path),
    default=None,
    envvar="SWAYPIE_ICON_CACHE",
    help="Persistent icon directory (default: icon_cache in menu.toml or <project>/assets/icons).",
)
@click.pass_context
def cli(ctx: click.Context, config_path: Path, socket_path: Path | None, icon_cache: Path | None) -> None:
    """swaypie — Radial launcher using GtkLayerShell + Cairo with Click CLI."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path
    ctx.obj["socket_path"] = socket_path or default_socket_path()
    ctx.obj["icon_cache"] = icon_cache


@cli.command("open")
@click.option("--profile", default="default", show_default=True)
@click.option("--release-button", type=int, default=None)
@click.option(
    "--transport",
    type=click.Choice(["socket", "spawn", "auto"], case_sensitive=False),
    default="socket",
    show_default=True,
    help="socket (default): use resident server; spawn: launch one-shot process; auto: try socket then spawn.",
)
@click.pass_context
def open_cmd(ctx: click.Context, profile: str, release_button: int | None, transport: str) -> None:
    """Open a radial menu profile."""
    cfg_path: Path = ctx.obj["config_path"]
    sock_path: Path = ctx.obj["socket_path"]
    icon_cache: Path | None = ctx.obj["icon_cache"]
    payload: dict[str, Any] = {"cmd": "open", "profile": profile, "release_button": release_button}
    if os.environ.get("SWAYSOCK"):
        payload["swaysock"] = os.environ["SWAYSOCK"]

    mode = transport.lower()
    if mode in ("socket", "auto"):
        resp = _send_socket(sock_path, payload)
        if resp and resp.get("ok"):
            return
        if mode == "socket":
            raise click.ClickException(
                f"Resident overlay unavailable at {sock_path} (use --transport auto or spawn)."
            )

    _spawn_overlay(cfg_path, profile, release_button, icon_cache=icon_cache)


@cli.command("close")
@click.pass_context
def close_cmd(ctx: click.Context) -> None:
    """Close the open radial menu on the resident server."""
    resp = _send_socket(ctx.obj["socket_path"], {"cmd": "close"})
    if not resp or not resp.get("ok"):
        raise click.ClickException(f"Failed to close menu at {ctx.obj['socket_path']}")


@cli.command("activate")
@click.pass_context
def activate_cmd(ctx: click.Context) -> None:
    """Activate the currently highlighted slice on the resident server (or close if none)."""
    resp = _send_socket(ctx.obj["socket_path"], {"cmd": "activate"})
    if not resp or not resp.get("ok"):
        raise click.ClickException(f"Failed to activate menu at {ctx.obj['socket_path']}")


@cli.command("reload")
@click.pass_context
def reload_cmd(ctx: click.Context) -> None:
    """Reload menu.toml on the resident server without restarting."""
    resp = _send_socket(ctx.obj["socket_path"], {"cmd": "reload"})
    if not resp or not resp.get("ok"):
        raise click.ClickException(f"Failed to reload config at {ctx.obj['socket_path']}")
    click.echo(f"Reloaded: {resp.get('reloaded')} (icon_cache={resp.get('icon_cache')})")


@cli.command("serve")
@click.option("--profile", default="default", show_default=True)
@click.option("--release-button", type=int, default=None)
@click.option("--once", is_flag=True, help="Open once and exit (spawn mode).")
@click.pass_context
def serve_cmd(ctx: click.Context, profile: str, release_button: int | None, once: bool) -> None:
    """Start the resident UNIX socket server (or open once with --once)."""
    run_overlay(
        config_path=ctx.obj["config_path"],
        sock_path=ctx.obj["socket_path"],
        profile=profile,
        release_button=release_button,
        once=once,
        icon_cache_override=ctx.obj["icon_cache"],
    )


@cli.group("icons")
def icons_group() -> None:
    """Manage persistent cache and remote icon syncing."""


@icons_group.command("sync")
@click.option("--force", is_flag=True, help="Re-download even if already present in the cache.")
@click.pass_context
def icons_sync(ctx: click.Context, force: bool) -> None:
    """Download all icon URLs defined in menu.toml into the persistent cache."""
    cfg_path: Path = ctx.obj["config_path"]
    cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    cache_dir = resolve_icon_cache_dir(cfg_path, cfg, ctx.obj["icon_cache"])

    urls = [
        str(item["icon_url"])
        for prof in cfg.get("profiles", {}).values()
        for item in prof.get("items", [])
        if item.get("icon_url")
    ]
    if not urls:
        click.echo(f"No icon_url entries found. Configured directory: {cache_dir}")
        return

    ok = 0
    for url in urls:
        try:
            dest = _download_icon(url, cache_dir, force=force)
            click.echo(f"[ok] {url} -> {dest}")
            ok += 1
        except Exception as exc:
            click.echo(f"[error] {url}: {exc}", err=True)
    click.echo(f"Done: {ok}/{len(urls)} icons in {cache_dir}")


@cli.command("gui")
@click.option(
    "-m",
    "--minimized",
    is_flag=True,
    default=False,
    help="Start minimized in the system tray without showing the window.",
)
@click.pass_context
def gui_cmd(ctx: click.Context, minimized: bool) -> None:
    """Open the GTK3 configuration GUI for menu.toml."""
    from .gui import launch_gui

    launch_gui(
        config_path=ctx.obj["config_path"],
        sock_path=ctx.obj["socket_path"],
        minimized=minimized,
    )


if __name__ == "__main__":
    cli()
