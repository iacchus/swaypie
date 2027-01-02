#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import math
import shlex
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from typing import Any

import click

from .cli import (
    DEFAULT_CONFIG,
    _download_icon,
    _send_socket,
    compute_selected_slice,
    default_socket_path,
    draw_rounded_slice_path,
    resolve_icon_cache_dir,
)

DEFAULT_THEME: dict[str, Any] = {
    "bg": [0.06, 0.06, 0.08, 0.25],
    "slice": [0.11, 0.13, 0.18, 0.92],
    "hover": [0.24, 0.54, 0.95, 0.95],
    "border": [0.35, 0.65, 0.95, 0.55],
    "text": [0.90, 0.94, 0.98, 0.96],
    "inner_radius": 52,
    "outer_radius": 168,
    "deadzone": 26,
    "border_radius": 3,
    "icon_size": 24,
}

DEFAULT_PREFERENCES: dict[str, Any] = {
    "close_on_click_outside": False,
    "debounce_ms": 120,
    "release_button": 0,
}

_APP_CSS = b"""
.swaypie-card {
    background-color: alpha(@theme_fg_color, 0.03);
    border: 1px solid alpha(@theme_fg_color, 0.14);
    border-radius: 6px;
    padding: 12px;
}

.swaypie-section-title {
    font-weight: 700;
    font-size: 11px;
    letter-spacing: 0.5px;
    opacity: 0.78;
}

list.swaypie-sidebar-list {
    background-color: transparent;
    padding: 4px;
}

list.swaypie-sidebar-list > row {
    border-radius: 5px;
    margin: 1px 2px;
    padding: 2px 4px;
}

.swaypie-badge {
    background-color: alpha(@theme_fg_color, 0.12);
    border-radius: 10px;
    padding: 1px 7px;
    font-size: 11px;
    font-weight: 600;
}

.swaypie-status-ok {
    color: #16a34a;
    font-weight: 600;
    font-size: 12px;
}

.swaypie-status-off {
    color: #d97706;
    font-weight: 600;
    font-size: 12px;
}

.swaypie-status-bar {
    border-top: 1px solid alpha(@theme_fg_color, 0.12);
    padding-top: 6px;
}
"""


def _toml_str(val: str) -> str:
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val))
        return f"{val:.3f}".rstrip("0").rstrip(".")
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(x) for x in val) + "]"
    if isinstance(val, dict):
        pairs = [f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in val.items()]
        return "{ " + ", ".join(pairs) + " }"
    return _toml_str(str(val))


def _toml_key(key: str) -> str:
    if key and all(c.isalnum() or c in ("_", "-") for c in key):
        return key
    return _toml_str(key)


def parse_exec_input(raw: str) -> list[str]:
    """Parse an exec command string (either JSON array or shell-style args) into list[str]."""
    text = raw.strip()
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def format_exec_input(val: Any) -> str:
    if isinstance(val, list):
        return " ".join(shlex.quote(str(x)) for x in val)
    if val is None:
        return ""
    return str(val)


def dump_menu_toml(data: dict[str, Any]) -> str:
    """Serialize a swaypie menu.toml dict into clean, readable TOML."""
    lines: list[str] = []

    icon_cache = data.get("icon_cache")
    if isinstance(icon_cache, str) and icon_cache.strip():
        lines.append(f"icon_cache = {_toml_str(icon_cache.strip())}")
        lines.append("")

    # Preserve any extra top-level scalar/dict keys other than icon_cache, theme, preferences, profiles
    for k, v in data.items():
        if k in ("icon_cache", "theme", "preferences", "profiles"):
            continue
        if not isinstance(v, dict):
            lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
    if lines and lines[-1] != "":
        lines.append("")

    theme = data.get("theme")
    if isinstance(theme, dict) and theme:
        lines.append("[theme]")
        ordered_keys = [
            "bg",
            "slice",
            "hover",
            "border",
            "text",
            "inner_radius",
            "outer_radius",
            "deadzone",
            "border_radius",
            "icon_size",
        ]
        seen: set[str] = set()
        for k in ordered_keys:
            if k in theme:
                lines.append(f"{k} = {_toml_value(theme[k])}")
                seen.add(k)
        for k, v in theme.items():
            if k not in seen:
                lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
        lines.append("")

    prefs = data.get("preferences")
    if isinstance(prefs, dict) and prefs:
        lines.append("[preferences]")
        pref_order = ["close_on_click_outside", "debounce_ms"]
        seen_prefs: set[str] = set()
        for k in pref_order:
            if k in prefs:
                lines.append(f"{k} = {_toml_value(prefs[k])}")
                seen_prefs.add(k)
        for k, v in prefs.items():
            if k not in seen_prefs:
                lines.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
        lines.append("")

    for k, v in data.items():
        if k in ("icon_cache", "theme", "preferences", "profiles"):
            continue
        if isinstance(v, dict):
            lines.append(f"[{_toml_key(str(k))}]")
            for sk, sv in v.items():
                lines.append(f"{_toml_key(str(sk))} = {_toml_value(sv)}")
            lines.append("")

    profiles = data.get("profiles", {})
    if isinstance(profiles, dict):
        for prof_name, prof_data in profiles.items():
            if not isinstance(prof_data, dict):
                continue
            lines.append(f"[profiles.{_toml_key(str(prof_name))}]")
            for pk, pv in prof_data.items():
                if pk != "items":
                    lines.append(f"{_toml_key(str(pk))} = {_toml_value(pv)}")
            items = prof_data.get("items", [])
            if isinstance(items, list):
                lines.append("items = [")
                for item in items:
                    if isinstance(item, dict):
                        lines.append(f"  {_toml_value(item)},")
                lines.append("]")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _default_menu_data() -> dict[str, Any]:
    return {
        "icon_cache": "assets/icons",
        "theme": copy.deepcopy(DEFAULT_THEME),
        "preferences": copy.deepcopy(DEFAULT_PREFERENCES),
        "profiles": {
            "default": {
                "items": [
                    {"label": "Terminal", "exec": ["foot"], "icon_theme": "utilities-terminal", "glyph": ""},
                ]
            }
        },
    }


def launch_gui(
    config_path: Path | None = None,
    sock_path: Path | None = None,
    *,
    minimized: bool = False,
) -> None:
    import cairo
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    from .tray_icon import SwaypieTrayIcon

    cfg_path = (config_path or DEFAULT_CONFIG).expanduser()
    socket_path = sock_path or default_socket_path()

    def _apply_css() -> None:
        screen = Gdk.Screen.get_default()
        if screen is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_data(_APP_CSS)
        Gtk.StyleContext.add_provider_for_screen(
            screen,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _on_blocked_scroll(widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        parent = widget.get_parent()
        while parent is not None:
            if isinstance(parent, Gtk.ScrolledWindow):
                vadj = parent.get_vadjustment()
                if vadj is not None:
                    step = vadj.get_step_increment() or 30.0
                    upper = max(vadj.get_lower(), vadj.get_upper() - vadj.get_page_size())
                    if event.direction == Gdk.ScrollDirection.UP:
                        vadj.set_value(max(vadj.get_lower(), vadj.get_value() - step))
                    elif event.direction == Gdk.ScrollDirection.DOWN:
                        vadj.set_value(min(upper, vadj.get_value() + step))
                    elif event.direction == Gdk.ScrollDirection.SMOOTH:
                        ok, _dx, dy = event.get_scroll_deltas()
                        if ok and dy:
                            vadj.set_value(max(vadj.get_lower(), min(upper, vadj.get_value() + dy * step)))
                return True
            parent = parent.get_parent()
        return True

    def _disable_scroll(root: Gtk.Widget) -> None:
        if isinstance(root, (Gtk.SpinButton, Gtk.ComboBox, Gtk.Scale)):
            if not getattr(root, "_swaypie_scroll_blocked", False):
                root.connect("scroll-event", _on_blocked_scroll)
                root._swaypie_scroll_blocked = True  # type: ignore[attr-defined]
        if isinstance(root, Gtk.Container):
            for child in root.get_children():
                _disable_scroll(child)

    def _rgba_to_list(rgba: Gdk.RGBA) -> list[float]:
        return [round(rgba.red, 3), round(rgba.green, 3), round(rgba.blue, 3), round(rgba.alpha, 3)]

    def _list_to_rgba(vals: Any, fallback: list[float]) -> Gdk.RGBA:
        arr = vals if isinstance(vals, (list, tuple)) and len(vals) >= 3 else fallback
        rgba = Gdk.RGBA()
        rgba.red = float(arr[0])
        rgba.green = float(arr[1])
        rgba.blue = float(arr[2])
        rgba.alpha = float(arr[3]) if len(arr) >= 4 else 1.0
        return rgba

    class RadialPreviewWidget(Gtk.DrawingArea):
        """Interactive Cairo preview of the currently selected radial profile and theme."""

        ANGLE_OFFSET = -math.pi / 2.0

        def __init__(self) -> None:
            super().__init__()
            self.set_size_request(340, 340)
            self._items: list[dict[str, Any]] = []
            self._theme: dict[str, Any] = copy.deepcopy(DEFAULT_THEME)
            self._selected: int = -1
            self._close_outside: bool = False
            self._icon_theme = Gtk.IconTheme.get_default()
            self._cache_dir: Path | None = None

            self.add_events(
                Gdk.EventMask.POINTER_MOTION_MASK
                | Gdk.EventMask.LEAVE_NOTIFY_MASK
            )
            self.connect("draw", self._on_draw)
            self.connect("motion-notify-event", self._on_motion)
            self.connect("leave-notify-event", self._on_leave)

        def set_state(
            self,
            items: list[dict[str, Any]],
            theme: dict[str, Any],
            cache_dir: Path | None = None,
            close_on_click_outside: bool = False,
        ) -> None:
            self._items = items
            self._theme = theme
            self._cache_dir = cache_dir
            self._close_outside = close_on_click_outside
            self.queue_draw()

        def _on_motion(self, _widget: Gtk.Widget, event: Gdk.EventMotion) -> bool:
            alloc = self.get_allocation()
            cx = alloc.width / 2.0
            cy = alloc.height / 2.0
            outer_r = float(self._theme.get("outer_radius", 168.0))
            avail = max(80.0, min(alloc.width, alloc.height) / 2.0 - 16.0)
            scale = min(1.0, avail / max(outer_r, 1.0))
            deadzone = float(self._theme.get("deadzone", 26.0)) * scale
            inner_r = float(self._theme.get("inner_radius", 52.0)) * scale
            scaled_outer = outer_r * scale
            dx = event.x - cx
            dy = event.y - cy
            dist = math.hypot(dx, dy)
            if self._close_outside and not (inner_r <= dist <= scaled_outer):
                new_sel = -1
            else:
                new_sel = compute_selected_slice(
                    dx,
                    dy,
                    len(self._items),
                    deadzone=deadzone,
                    angle_offset=self.ANGLE_OFFSET,
                )
            if new_sel != self._selected:
                self._selected = new_sel
                self.queue_draw()
            return False

        def _on_leave(self, *_args: Any) -> bool:
            if self._selected != -1:
                self._selected = -1
                self.queue_draw()
            return False

        def _load_preview_pixbuf(self, item: dict[str, Any], size: int) -> GdkPixbuf.Pixbuf | None:
            icon_file = item.get("icon_file") or item.get("svg")
            if icon_file:
                p = Path(str(icon_file)).expanduser()
                if p.exists():
                    try:
                        return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(p), size, size, True)
                    except GLib.Error:
                        pass
            if item.get("icon_theme") and self._icon_theme is not None:
                try:
                    return self._icon_theme.load_icon(
                        str(item["icon_theme"]),
                        size,
                        Gtk.IconLookupFlags.FORCE_SIZE,
                    )
                except GLib.Error:
                    pass
            return None

        def _on_draw(self, _widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
            alloc = self.get_allocation()
            w, h = float(alloc.width), float(alloc.height)
            cx, cy = w / 2.0, h / 2.0

            bg = self._theme.get("bg", DEFAULT_THEME["bg"])
            cr.set_source_rgba(*bg)
            cr.paint()

            if not self._items:
                cr.set_source_rgba(0.7, 0.75, 0.82, 0.75)
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(13.0)
                msg = "No items in profile"
                ext = cr.text_extents(msg)
                cr.move_to(cx - ext.width / 2.0, cy + ext.height / 2.0)
                cr.show_text(msg)
                return True

            raw_inner = float(self._theme.get("inner_radius", 52.0))
            raw_outer = float(self._theme.get("outer_radius", 168.0))
            avail = max(80.0, min(w, h) / 2.0 - 16.0)
            scale = min(1.0, avail / max(raw_outer, 1.0))

            inner_r = raw_inner * scale
            outer_r = raw_outer * scale

            slice_rgba = self._theme.get("slice", DEFAULT_THEME["slice"])
            hover_rgba = self._theme.get("hover", DEFAULT_THEME["hover"])
            border_rgba = self._theme.get("border", DEFAULT_THEME["border"])
            text_rgba = self._theme.get("text", DEFAULT_THEME["text"])

            raw_br = float(self._theme.get("border_radius", DEFAULT_THEME["border_radius"]))
            border_radius = raw_br * scale
            step = (2.0 * math.pi) / len(self._items)
            gap = 0.025 if len(self._items) > 1 else 0.0

            for idx, item in enumerate(self._items):
                a0 = idx * step + self.ANGLE_OFFSET + gap
                a1 = (idx + 1) * step + self.ANGLE_OFFSET - gap
                mid = (a0 + a1) / 2.0

                draw_rounded_slice_path(cr, cx, cy, inner_r, outer_r, a0, a1, border_radius)

                cr.set_source_rgba(*(hover_rgba if idx == self._selected else slice_rgba))
                cr.fill_preserve()
                cr.set_source_rgba(*border_rgba)
                cr.set_line_width(1.5)
                cr.stroke()

                mid_r = (inner_r + outer_r) / 2.0
                ix = cx + math.cos(mid) * mid_r
                iy = cy + math.sin(mid) * mid_r

                raw_icon_size = float(self._theme.get("icon_size", DEFAULT_THEME["icon_size"]))
                icon_sz = max(8, int(round(raw_icon_size * scale)))
                pixbuf = self._load_preview_pixbuf(item, size=icon_sz)
                glyph = "" if pixbuf is not None else str(item.get("glyph") or "")

                raw_label = str(item.get("label") or "")
                lines = [ln for ln in raw_label.replace("\\n", "\n").split("\n") if ln.strip()] if raw_label else []

                icon_h = 0.0
                g_ext = None
                glyph_font_sz = max(12.0, 20.0 * scale)
                label_font_sz = max(9.0, 12.0 * scale)
                if pixbuf is not None:
                    pw = float(pixbuf.get_width())
                    ph = float(pixbuf.get_height())
                    icon_h = ph
                elif glyph:
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                    cr.set_font_size(glyph_font_sz)
                    g_ext = cr.text_extents(glyph)
                    icon_h = float(g_ext.height)

                text_h = 0.0
                line_exts: list[Any] = []
                line_step = 0.0
                first_top_to_base = 0.0
                if lines:
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                    cr.set_font_size(label_font_sz)
                    f_ascent, f_descent, _f_height, _mx, _my = cr.font_extents()
                    line_step = max(f_ascent + f_descent, label_font_sz * 1.25)
                    for ln in lines:
                        line_exts.append(cr.text_extents(ln))
                    first_top_to_base = -float(line_exts[0].y_bearing)
                    last_base_to_bot = float(line_exts[-1].y_bearing + line_exts[-1].height)
                    text_h = (len(lines) - 1) * line_step + first_top_to_base + last_base_to_bot

                has_icon = (pixbuf is not None) or bool(glyph)
                has_text = bool(lines)
                item_gap = ((6.0 if pixbuf is not None else 5.0) * scale) if (has_icon and has_text) else 0.0
                total_h = icon_h + item_gap + text_h
                block_top_y = iy - total_h / 2.0

                if pixbuf is not None:
                    Gdk.cairo_set_source_pixbuf(cr, pixbuf, ix - pw / 2.0, block_top_y)
                    cr.paint()
                elif glyph and g_ext is not None:
                    cr.set_source_rgba(*text_rgba)
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                    cr.set_font_size(glyph_font_sz)
                    gx = ix - (g_ext.x_bearing + g_ext.width / 2.0)
                    gy = block_top_y - g_ext.y_bearing
                    cr.move_to(gx, gy)
                    cr.show_text(glyph)

                if lines:
                    cr.set_source_rgba(*text_rgba)
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                    cr.set_font_size(label_font_sz)
                    text_top_y = block_top_y + (icon_h + item_gap if has_icon else 0.0)
                    base_y = text_top_y + first_top_to_base
                    for l_idx, (ln, l_ext) in enumerate(zip(lines, line_exts)):
                        lx = ix - (l_ext.x_bearing + l_ext.width / 2.0)
                        ly = base_y + l_idx * line_step
                        cr.move_to(lx, ly)
                        cr.show_text(ln)

            # Center deadzone circle
            cr.new_path()
            cr.arc(cx, cy, max(10.0, inner_r * 0.45), 0.0, 2.0 * math.pi)
            cr.set_source_rgba(*slice_rgba)
            cr.fill_preserve()
            cr.set_source_rgba(*border_rgba)
            cr.set_line_width(1.2)
            cr.stroke()
            return True

    class ItemEditorDialog(Gtk.Dialog):
        def __init__(
            self,
            parent: Gtk.Window,
            title: str,
            profile_names: list[str],
            item: dict[str, Any] | None = None,
        ) -> None:
            super().__init__(title=title, transient_for=parent, flags=0)
            self.set_default_size(560, 420)
            self.add_button("Cancel", Gtk.ResponseType.CANCEL)
            self.add_button("Save", Gtk.ResponseType.OK)

            data = item or {}
            box = self.get_content_area()
            box.set_spacing(10)
            box.set_margin_top(12)
            box.set_margin_bottom(12)
            box.set_margin_start(14)
            box.set_margin_end(14)

            grid = Gtk.Grid(column_spacing=10, row_spacing=8)
            box.pack_start(grid, True, True, 0)

            self.label_entry = Gtk.Entry(text=str(data.get("label", "")).replace("\n", "\\n"))
            self.label_entry.set_hexpand(True)
            self.label_entry.set_placeholder_text("e.g. Krita, Terminal, Line 1\\nLine 2")

            self.kind_combo = Gtk.ComboBoxText()
            self.kind_combo.append("exec", "Command (exec)")
            self.kind_combo.append("submenu", "Submenu (profile)")
            self.kind_combo.append("none", "None (label only)")

            self.exec_entry = Gtk.Entry(text=format_exec_input(data.get("exec")))
            self.exec_entry.set_hexpand(True)
            self.exec_entry.set_placeholder_text("e.g. krita  or  killall -SIGUSR1 waybar")

            self.exec_browse_btn = Gtk.Button(label="Browse...")
            self.exec_browse_btn.connect("clicked", self._on_browse_exec)
            self.exec_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.exec_box.pack_start(self.exec_entry, True, True, 0)
            self.exec_box.pack_start(self.exec_browse_btn, False, False, 0)

            self.submenu_combo = Gtk.ComboBoxText.new_with_entry()
            for pname in profile_names:
                self.submenu_combo.append_text(pname)
            sub_val = str(data.get("submenu", ""))
            self.submenu_combo.get_child().set_text(sub_val)

            if sub_val:
                self.kind_combo.set_active_id("submenu")
            elif data.get("exec"):
                self.kind_combo.set_active_id("exec")
            else:
                self.kind_combo.set_active_id("exec")

            self.kind_combo.connect("changed", self._on_kind_changed)

            self.glyph_entry = Gtk.Entry(text=str(data.get("glyph", "")))
            self.glyph_entry.set_placeholder_text("e.g. 󰏘  or  🎨")
            self.glyph_entry.set_tooltip_text(
                "Unicode, Emoji, or Nerd Font character shown when no image icon is loaded."
            )

            self.icon_theme_entry = Gtk.Entry(text=str(data.get("icon_theme", "")))
            self.icon_theme_entry.set_placeholder_text("e.g. krita, utilities-terminal, firefox")
            self.icon_theme_entry.set_tooltip_text(
                "Freedesktop / GTK icon theme name (resolved from your system icon theme)."
            )

            icon_file_val = str(data.get("icon_file") or data.get("svg") or "")
            self.icon_file_entry = Gtk.Entry(text=icon_file_val)
            self.icon_file_entry.set_placeholder_text("/path/to/icon.svg or .png")
            self.icon_file_entry.set_tooltip_text(
                "Path to a local .svg, .png, .jpg, or .webp icon file (highest priority)."
            )
            icon_file_btn = Gtk.Button(label="Browse...")
            icon_file_btn.connect("clicked", self._on_browse_icon_file)
            icon_file_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            icon_file_box.pack_start(self.icon_file_entry, True, True, 0)
            icon_file_box.pack_start(icon_file_btn, False, False, 0)

            self.icon_url_entry = Gtk.Entry(text=str(data.get("icon_url", "")))
            self.icon_url_entry.set_placeholder_text("https://... (sync via 'Sync Icons')")
            self.icon_url_entry.set_tooltip_text(
                "Remote image URL cached locally via Preferences -> Sync Remote Icons Now."
            )

            rows: list[tuple[str, Gtk.Widget]] = [
                ("Label:", self.label_entry),
                ("Action type:", self.kind_combo),
                ("Command (exec):", self.exec_box),
                ("Submenu profile:", self.submenu_combo),
                ("Glyph:", self.glyph_entry),
                ("Icon theme:", self.icon_theme_entry),
                ("Icon file / SVG:", icon_file_box),
                ("Icon URL:", self.icon_url_entry),
            ]
            for idx, (lbl, widget) in enumerate(rows):
                grid.attach(Gtk.Label(label=lbl, xalign=0.0), 0, idx, 1, 1)
                grid.attach(widget, 1, idx, 1, 1)

            hint_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            hint_box.get_style_context().add_class("swaypie-card")
            hint_lbl = Gtk.Label(xalign=0.0)
            hint_lbl.set_line_wrap(True)
            hint_lbl.set_markup(
                "<small><b>Icon &amp; Glyph priority:</b> "
                "<b>1)</b> <i>Icon file / SVG</i> (local .svg, .png, .jpg, .webp) → "
                "<b>2)</b> <i>Icon URL</i> (downloaded to local cache) → "
                "<b>3)</b> <i>Icon theme</i> (GTK theme name, e.g. <code>krita</code>, <code>firefox</code>) → "
                "<b>4)</b> <i>Glyph</i> (fallback Nerd Font / Emoji / Unicode text, e.g. <code>󰏘</code>, <code>🎨</code>).</small>"
            )
            hint_box.pack_start(hint_lbl, False, False, 0)
            box.pack_start(hint_box, False, False, 0)

            _disable_scroll(self)
            self.show_all()
            self._on_kind_changed()

        def _on_kind_changed(self, *_args: Any) -> None:
            kind = self.kind_combo.get_active_id() or "exec"
            self.exec_box.set_sensitive(kind == "exec")
            self.submenu_combo.set_sensitive(kind == "submenu")

        def _on_browse_exec(self, *_args: Any) -> None:
            dlg = Gtk.FileChooserDialog(
                title="Select Executable / Script",
                parent=self,
                action=Gtk.FileChooserAction.OPEN,
            )
            dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
            if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
                self.exec_entry.set_text(dlg.get_filename())
            dlg.destroy()

        def _on_browse_icon_file(self, *_args: Any) -> None:
            dlg = Gtk.FileChooserDialog(
                title="Select Icon File",
                parent=self,
                action=Gtk.FileChooserAction.OPEN,
            )
            dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
            filt = Gtk.FileFilter()
            filt.set_name("Images (SVG, PNG, JPG, WebP)")
            for pat in ("*.svg", "*.png", "*.jpg", "*.jpeg", "*.webp"):
                filt.add_pattern(pat)
            dlg.add_filter(filt)
            if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
                self.icon_file_entry.set_text(dlg.get_filename())
            dlg.destroy()

        def build_item(self) -> dict[str, Any]:
            out: dict[str, Any] = {}
            label = self.label_entry.get_text().replace("\\n", "\n").strip()
            if label:
                out["label"] = label

            kind = self.kind_combo.get_active_id() or "exec"
            if kind == "exec":
                parts = parse_exec_input(self.exec_entry.get_text())
                if parts:
                    out["exec"] = parts
            elif kind == "submenu":
                sub = self.submenu_combo.get_child().get_text().strip()
                if sub:
                    out["submenu"] = sub

            for key, entry in (
                ("icon_theme", self.icon_theme_entry),
                ("icon_file", self.icon_file_entry),
                ("icon_url", self.icon_url_entry),
                ("glyph", self.glyph_entry),
            ):
                val = entry.get_text().strip()
                if val:
                    out[key] = val
            return out

    class SwaypieConfigWindow(Gtk.ApplicationWindow):
        def __init__(self, app: Gtk.Application, initial_cfg_path: Path, sock_path: Path) -> None:
            super().__init__(application=app, title="Swaypie Config")
            self.config_path = initial_cfg_path
            self.sock_path = sock_path
            self.data: dict[str, Any] = {}
            self.current_profile: str | None = None
            self._populating_theme = False
            self._dirty = False

            self.set_default_size(1020, 650)
            self.set_wmclass("swaypie-gui", "swaypie-gui")
            icon_svg = Path(__file__).resolve().parent / "swaypie-gui.svg"
            if icon_svg.exists():
                try:
                    icon_pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(icon_svg), 64, 64, True)
                    if icon_pb is not None:
                        self.set_icon(icon_pb)
                        Gtk.Window.set_default_icon(icon_pb)
                except Exception:
                    pass
            _apply_css()
            self._build_ui()
            self.reload_config()

        def _build_ui(self) -> None:
            header = Gtk.HeaderBar()
            header.set_show_close_button(True)
            header.set_title("Swaypie Config")
            header.set_subtitle("Radial Menu Editor")
            self.set_titlebar(header)

            self.btn_save = Gtk.Button(label="Save & Reload")
            self.btn_save.get_style_context().add_class("suggested-action")
            self.btn_save.connect("clicked", self._on_save_clicked)
            header.pack_end(self.btn_save)

            btn_test = Gtk.Button(label="Test Open")
            btn_test.connect("clicked", self._on_test_open)
            header.pack_end(btn_test)

            btn_reload = Gtk.Button(label="Reload")
            btn_reload.connect("clicked", lambda *_: self.reload_config())
            header.pack_end(btn_reload)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            root.set_margin_top(10)
            root.set_margin_bottom(10)
            root.set_margin_start(12)
            root.set_margin_end(12)
            self.add(root)

            # Top config path & server status bar
            top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            top_bar.get_style_context().add_class("swaypie-card")
            self.path_label = Gtk.Label(xalign=0.0)
            self.path_label.set_ellipsize(3)
            top_bar.pack_start(self.path_label, True, True, 0)

            btn_choose_cfg = Gtk.Button(label="Open menu.toml...")
            btn_choose_cfg.connect("clicked", self._on_choose_config)
            top_bar.pack_end(btn_choose_cfg, False, False, 0)

            self.server_badge = Gtk.Label()
            top_bar.pack_end(self.server_badge, False, False, 8)
            root.pack_start(top_bar, False, False, 0)

            notebook = Gtk.Notebook()
            root.pack_start(notebook, True, True, 0)

            notebook.append_page(self._build_profiles_tab(), Gtk.Label(label="Profiles & Items"))
            notebook.append_page(self._build_theme_tab(), Gtk.Label(label="Theme"))
            notebook.append_page(self._build_preferences_tab(), Gtk.Label(label="Preferences"))

            # Bottom status bar
            status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            status_box.get_style_context().add_class("swaypie-status-bar")
            self.status_label = Gtk.Label(label="Ready.", xalign=0.0)
            status_box.pack_start(self.status_label, True, True, 0)
            root.pack_start(status_box, False, False, 0)

            _disable_scroll(self)
            header.show_all()
            root.show_all()

        def _build_profiles_tab(self) -> Gtk.Widget:
            paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
            paned.set_margin_top(10)
            paned.set_margin_bottom(6)
            paned.set_margin_start(6)
            paned.set_margin_end(6)
            paned.set_position(210)

            # Left: Profiles list
            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            left.set_margin_end(8)
            lbl = Gtk.Label(label="PROFILES", xalign=0.0)
            lbl.get_style_context().add_class("swaypie-section-title")
            left.pack_start(lbl, False, False, 0)

            self.prof_listbox = Gtk.ListBox()
            self.prof_listbox.get_style_context().add_class("swaypie-sidebar-list")
            self.prof_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
            self.prof_listbox.connect("row-selected", self._on_profile_selected)
            sc_left = Gtk.ScrolledWindow()
            sc_left.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc_left.add(self.prof_listbox)
            left.pack_start(sc_left, True, True, 0)

            p_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            for label, css, cb in (
                ("+ Profile", "suggested-action", self._on_add_profile),
                ("Rename", None, self._on_rename_profile),
                ("- Delete", "destructive-action", self._on_delete_profile),
            ):
                b = Gtk.Button(label=label)
                if css:
                    b.get_style_context().add_class(css)
                b.connect("clicked", cb)
                p_btns.pack_start(b, True, True, 0)
            left.pack_start(p_btns, False, False, 0)
            paned.pack1(left, False, False)

            # Right: Items table + Live Preview
            right_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
            right_paned.set_margin_start(8)
            right_paned.set_position(420)
            paned.pack2(right_paned, True, False)

            items_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            items_box.set_margin_end(8)
            i_lbl = Gtk.Label(label="RADIAL SLICES (ITEMS)", xalign=0.0)
            i_lbl.get_style_context().add_class("swaypie-section-title")
            items_box.pack_start(i_lbl, False, False, 0)

            self.items_store = Gtk.ListStore(int, str, str, str)
            self.items_tree = Gtk.TreeView(model=self.items_store)
            self.items_tree.connect("row-activated", lambda *_: self._on_edit_item())
            for col_idx, title, expand in (
                (0, "#", False),
                (1, "Label", False),
                (2, "Action", True),
                (3, "Icon / Glyph", False),
            ):
                col = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=col_idx)
                col.set_resizable(True)
                col.set_expand(expand)
                self.items_tree.append_column(col)

            sc_items = Gtk.ScrolledWindow()
            sc_items.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            sc_items.add(self.items_tree)
            items_box.pack_start(sc_items, True, True, 0)

            i_btns1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            for label, cb in (
                ("Add Item", self._on_add_item),
                ("Edit Item", self._on_edit_item),
                ("Duplicate", self._on_dup_item),
                ("Remove", self._on_del_item),
            ):
                b = Gtk.Button(label=label)
                b.connect("clicked", cb)
                i_btns1.pack_start(b, True, True, 0)
            items_box.pack_start(i_btns1, False, False, 0)

            i_btns2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            for label, delta in (("Move Up ↑", -1), ("Move Down ↓", 1)):
                b = Gtk.Button(label=label)
                b.connect("clicked", lambda _w, d=delta: self._on_move_item(d))
                i_btns2.pack_start(b, True, True, 0)
            items_box.pack_start(i_btns2, False, False, 0)

            right_paned.pack1(items_box, True, False)

            prev_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            prev_box.set_margin_start(8)
            p_lbl = Gtk.Label(label="LIVE PREVIEW (HOVER TO TEST)", xalign=0.0)
            p_lbl.get_style_context().add_class("swaypie-section-title")
            prev_box.pack_start(p_lbl, False, False, 0)

            prev_card = Gtk.Frame()
            self.preview_main = RadialPreviewWidget()
            prev_card.add(self.preview_main)
            prev_box.pack_start(prev_card, True, True, 0)
            right_paned.pack2(prev_box, True, False)

            return paned

        def _build_theme_tab(self) -> Gtk.Widget:
            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            hbox.set_margin_top(12)
            hbox.set_margin_bottom(10)
            hbox.set_margin_start(12)
            hbox.set_margin_end(12)

            left_scroll = Gtk.ScrolledWindow()
            left_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            left_scroll.set_size_request(440, -1)
            hbox.pack_start(left_scroll, False, False, 0)

            left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            left_scroll.add(left_col)

            # Colors card
            c_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            c_card.get_style_context().add_class("swaypie-card")
            c_hdr = Gtk.Label(label="THEME COLORS", xalign=0.0)
            c_hdr.get_style_context().add_class("swaypie-section-title")
            c_card.pack_start(c_hdr, False, False, 0)

            c_grid = Gtk.Grid(column_spacing=12, row_spacing=8)
            c_card.pack_start(c_grid, False, False, 0)

            self.color_buttons: dict[str, Gtk.ColorButton] = {}
            color_defs = [
                ("bg", "Overlay background (bg):"),
                ("slice", "Slice fill (slice):"),
                ("hover", "Hovered slice (hover):"),
                ("border", "Slice border (border):"),
                ("text", "Text & glyph (text):"),
            ]
            for idx, (key, title) in enumerate(color_defs):
                btn = Gtk.ColorButton()
                btn.set_use_alpha(True)
                btn.connect("color-set", self._on_theme_changed)
                self.color_buttons[key] = btn
                c_grid.attach(Gtk.Label(label=title, xalign=0.0), 0, idx, 1, 1)
                c_grid.attach(btn, 1, idx, 1, 1)

            left_col.pack_start(c_card, False, False, 0)

            # Geometry card
            g_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            g_card.get_style_context().add_class("swaypie-card")
            g_hdr = Gtk.Label(label="RADIAL GEOMETRY", xalign=0.0)
            g_hdr.get_style_context().add_class("swaypie-section-title")
            g_card.pack_start(g_hdr, False, False, 0)

            g_grid = Gtk.Grid(column_spacing=12, row_spacing=8)
            g_card.pack_start(g_grid, False, False, 0)

            self.spin_inner = Gtk.SpinButton.new_with_range(10, 300, 2)
            self.spin_outer = Gtk.SpinButton.new_with_range(40, 600, 4)
            self.spin_deadzone = Gtk.SpinButton.new_with_range(0, 200, 2)
            self.spin_border_radius = Gtk.SpinButton.new_with_range(0, 24, 1)
            self.spin_icon_size = Gtk.SpinButton.new_with_range(12, 96, 2)
            for spin in (
                self.spin_inner,
                self.spin_outer,
                self.spin_deadzone,
                self.spin_border_radius,
                self.spin_icon_size,
            ):
                spin.connect("value-changed", self._on_theme_changed)

            g_grid.attach(Gtk.Label(label="Inner radius (px):", xalign=0.0), 0, 0, 1, 1)
            g_grid.attach(self.spin_inner, 1, 0, 1, 1)
            g_grid.attach(Gtk.Label(label="Outer radius (px):", xalign=0.0), 0, 1, 1, 1)
            g_grid.attach(self.spin_outer, 1, 1, 1, 1)
            g_grid.attach(Gtk.Label(label="Center deadzone (px):", xalign=0.0), 0, 2, 1, 1)
            g_grid.attach(self.spin_deadzone, 1, 2, 1, 1)
            g_grid.attach(Gtk.Label(label="Border radius (px):", xalign=0.0), 0, 3, 1, 1)
            g_grid.attach(self.spin_border_radius, 1, 3, 1, 1)
            g_grid.attach(Gtk.Label(label="Icon size (px):", xalign=0.0), 0, 4, 1, 1)
            g_grid.attach(self.spin_icon_size, 1, 4, 1, 1)

            btn_reset_theme = Gtk.Button(label="Reset Theme Defaults")
            btn_reset_theme.connect("clicked", self._on_reset_theme)
            g_card.pack_start(btn_reset_theme, False, False, 4)

            left_col.pack_start(g_card, False, False, 0)



            # Right preview in Theme tab
            prev_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            p_lbl = Gtk.Label(label="THEME PREVIEW", xalign=0.0)
            p_lbl.get_style_context().add_class("swaypie-section-title")
            prev_box.pack_start(p_lbl, False, False, 0)

            prev_frame = Gtk.Frame()
            self.preview_theme = RadialPreviewWidget()
            prev_frame.add(self.preview_theme)
            prev_box.pack_start(prev_frame, True, True, 0)
            hbox.pack_start(prev_box, True, True, 0)

            return hbox

        def _build_preferences_tab(self) -> Gtk.Widget:
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            body.set_margin_top(12)
            body.set_margin_bottom(12)
            body.set_margin_start(12)
            body.set_margin_end(12)
            scroll.add(body)

            # Interaction & Click Behavior card
            int_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            int_card.get_style_context().add_class("swaypie-card")
            int_hdr = Gtk.Label(label="INTERACTION & CLICK BEHAVIOR", xalign=0.0)
            int_hdr.get_style_context().add_class("swaypie-section-title")
            int_card.pack_start(int_hdr, False, False, 0)

            self.chk_close_outside = Gtk.CheckButton(
                label="Close menu when clicking outside the slice button (even if a slice is highlighted)"
            )
            self.chk_close_outside.connect("toggled", self._on_preferences_changed)
            int_card.pack_start(self.chk_close_outside, False, False, 0)

            close_hint = Gtk.Label(xalign=0.0)
            close_hint.set_line_wrap(True)
            close_hint.set_markup(
                "<small>When enabled, clicking inside the center hole or beyond outer_radius closes the menu "
                "without launching the highlighted item.</small>"
            )
            int_card.pack_start(close_hint, False, False, 0)

            deb_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            deb_row.pack_start(Gtk.Label(label="Re-open debounce (ms):", xalign=0.0), False, False, 0)
            self.spin_debounce_ms = Gtk.SpinButton.new_with_range(0, 1000, 10)
            self.spin_debounce_ms.connect("value-changed", self._on_preferences_changed)
            deb_row.pack_start(self.spin_debounce_ms, False, False, 0)
            int_card.pack_start(deb_row, False, False, 0)

            rel_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            rel_row.pack_start(Gtk.Label(label="Hold-to-activate release button:", xalign=0.0), False, False, 0)
            self.combo_release_btn = Gtk.ComboBoxText()
            for btn_id, btn_lbl in (
                ("0", "Disabled (click slice to activate)"),
                ("1", "1 — Left mouse button"),
                ("2", "2 — Middle mouse button"),
                ("3", "3 — Right mouse button"),
                ("8", "8 — Side / Back mouse button"),
                ("9", "9 — Extra / Forward mouse button"),
            ):
                self.combo_release_btn.append(btn_id, btn_lbl)
            self.combo_release_btn.connect("changed", self._on_preferences_changed)
            rel_row.pack_start(self.combo_release_btn, False, False, 0)
            int_card.pack_start(rel_row, False, False, 0)

            rel_hint = Gtk.Label(xalign=0.0)
            rel_hint.set_line_wrap(True)
            rel_hint.set_markup(
                "<small>When set, holding that mouse button while opening the menu and releasing it over a slice "
                "executes that item. For pen buttons or ExpressKeys in KamvasDaemon, use "
                "<code>action:radial_menu_hold:default</code>.</small>"
            )
            int_card.pack_start(rel_hint, False, False, 0)

            body.pack_start(int_card, False, False, 0)

            # Icon cache card
            ic_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            ic_card.get_style_context().add_class("swaypie-card")
            ic_hdr = Gtk.Label(label="ICON CACHE & SYNC", xalign=0.0)
            ic_hdr.get_style_context().add_class("swaypie-section-title")
            ic_card.pack_start(ic_hdr, False, False, 0)

            ic_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            ic_row.pack_start(Gtk.Label(label="Icon cache directory:", xalign=0.0), False, False, 0)
            self.icon_cache_entry = Gtk.Entry()
            self.icon_cache_entry.set_placeholder_text("assets/icons")
            self.icon_cache_entry.connect("changed", self._on_icon_cache_changed)
            btn_ic_browse = Gtk.Button(label="Browse...")
            btn_ic_browse.connect("clicked", self._on_browse_icon_cache)
            ic_row.pack_start(self.icon_cache_entry, True, True, 0)
            ic_row.pack_start(btn_ic_browse, False, False, 0)
            ic_card.pack_start(ic_row, False, False, 0)

            self.btn_sync_icons = Gtk.Button(label="Sync Remote Icons Now (icon_url)")
            self.btn_sync_icons.connect("clicked", self._on_sync_icons)
            ic_card.pack_start(self.btn_sync_icons, False, False, 0)

            body.pack_start(ic_card, False, False, 0)
            return scroll

        def _set_status(self, msg: str) -> None:
            self.status_label.set_text(msg)

        def _refresh_server_badge(self) -> None:
            resp = _send_socket(self.sock_path, {"cmd": "ping"}, timeout=0.08)
            ctx = self.server_badge.get_style_context()
            ctx.remove_class("swaypie-status-ok")
            ctx.remove_class("swaypie-status-off")
            if resp and resp.get("ok"):
                self.server_badge.set_text("● Server: Running")
                ctx.add_class("swaypie-status-ok")
            else:
                self.server_badge.set_text("○ Server: Offline")
                ctx.add_class("swaypie-status-off")

        def reload_config(self) -> None:
            self.path_label.set_text(f"Config: {self.config_path}")
            if self.config_path.exists():
                try:
                    self.data = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    self._set_status(f"Failed to load TOML: {exc}")
                    self.data = _default_menu_data()
            else:
                self.data = _default_menu_data()
                self._set_status(f"New config (not saved yet): {self.config_path}")

            if not isinstance(self.data.get("theme"), dict):
                self.data["theme"] = copy.deepcopy(DEFAULT_THEME)
            if not isinstance(self.data.get("preferences"), dict):
                self.data["preferences"] = copy.deepcopy(DEFAULT_PREFERENCES)
            if not isinstance(self.data.get("profiles"), dict):
                self.data["profiles"] = {}

            self._dirty = False
            self._populate_theme_controls()
            self._populate_preferences_controls()
            self._refresh_profiles_list()
            self._refresh_server_badge()
            if self.config_path.exists():
                self._set_status(f"Loaded {self.config_path}")

        def _populate_theme_controls(self) -> None:
            self._populating_theme = True
            try:
                theme = self.data.get("theme", {})
                for key, btn in self.color_buttons.items():
                    btn.set_rgba(_list_to_rgba(theme.get(key), DEFAULT_THEME[key]))
                self.spin_inner.set_value(float(theme.get("inner_radius", DEFAULT_THEME["inner_radius"])))
                self.spin_outer.set_value(float(theme.get("outer_radius", DEFAULT_THEME["outer_radius"])))
                self.spin_deadzone.set_value(float(theme.get("deadzone", DEFAULT_THEME["deadzone"])))
                self.spin_border_radius.set_value(float(theme.get("border_radius", DEFAULT_THEME["border_radius"])))
                self.spin_icon_size.set_value(float(theme.get("icon_size", DEFAULT_THEME["icon_size"])))
                self.icon_cache_entry.set_text(str(self.data.get("icon_cache", "assets/icons")))
            finally:
                self._populating_theme = False

        def _populate_preferences_controls(self) -> None:
            self._populating_theme = True
            try:
                prefs = self.data.get("preferences", {})
                self.chk_close_outside.set_active(
                    bool(prefs.get("close_on_click_outside", DEFAULT_PREFERENCES["close_on_click_outside"]))
                )
                self.spin_debounce_ms.set_value(
                    float(prefs.get("debounce_ms", DEFAULT_PREFERENCES["debounce_ms"]))
                )
                rel_val = str(int(prefs.get("release_button", DEFAULT_PREFERENCES["release_button"]) or 0))
                if not self.combo_release_btn.set_active_id(rel_val):
                    self.combo_release_btn.set_active_id("0")
            finally:
                self._populating_theme = False

        def _on_preferences_changed(self, *_args: Any) -> None:
            if self._populating_theme:
                return
            prefs = self.data.setdefault("preferences", {})
            prefs["close_on_click_outside"] = bool(self.chk_close_outside.get_active())
            prefs["debounce_ms"] = int(round(self.spin_debounce_ms.get_value()))
            rel_id = self.combo_release_btn.get_active_id() or "0"
            prefs["release_button"] = int(rel_id)
            self._dirty = True

        def _on_theme_changed(self, *_args: Any) -> None:
            if self._populating_theme:
                return
            theme = self.data.setdefault("theme", {})
            for key, btn in self.color_buttons.items():
                theme[key] = _rgba_to_list(btn.get_rgba())
            theme["inner_radius"] = int(round(self.spin_inner.get_value()))
            theme["outer_radius"] = int(round(self.spin_outer.get_value()))
            theme["deadzone"] = int(round(self.spin_deadzone.get_value()))
            theme["border_radius"] = int(round(self.spin_border_radius.get_value()))
            theme["icon_size"] = int(round(self.spin_icon_size.get_value()))
            self._dirty = True
            self._refresh_previews()

        def _on_reset_theme(self, *_args: Any) -> None:
            self.data["theme"] = copy.deepcopy(DEFAULT_THEME)
            self._populate_theme_controls()
            self._dirty = True
            self._refresh_previews()
            self._set_status("Theme reset to defaults (remember to Save & Reload).")

        def _on_icon_cache_changed(self, *_args: Any) -> None:
            if self._populating_theme:
                return
            val = self.icon_cache_entry.get_text().strip()
            if val:
                self.data["icon_cache"] = val
            else:
                self.data.pop("icon_cache", None)
            self._dirty = True

        def _on_browse_icon_cache(self, *_args: Any) -> None:
            dlg = Gtk.FileChooserDialog(
                title="Select Icon Cache Folder",
                parent=self,
                action=Gtk.FileChooserAction.SELECT_FOLDER,
            )
            dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
            if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
                self.icon_cache_entry.set_text(dlg.get_filename())
            dlg.destroy()

        def _on_choose_config(self, *_args: Any) -> None:
            dlg = Gtk.FileChooserDialog(
                title="Open swaypie menu.toml",
                parent=self,
                action=Gtk.FileChooserAction.OPEN,
            )
            dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Open", Gtk.ResponseType.OK)
            if self.config_path.parent.exists():
                dlg.set_current_folder(str(self.config_path.parent))
            filt = Gtk.FileFilter()
            filt.set_name("TOML files (*.toml)")
            filt.add_pattern("*.toml")
            dlg.add_filter(filt)
            if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
                self.config_path = Path(dlg.get_filename())
                self.reload_config()
            dlg.destroy()

        def _refresh_profiles_list(self, select_name: str | None = None) -> None:
            for row in self.prof_listbox.get_children():
                self.prof_listbox.remove(row)

            profiles = self.data.get("profiles", {})
            target = select_name or self.current_profile
            row_to_select: Gtk.ListBoxRow | None = None

            for pname, pdata in profiles.items():
                row = Gtk.ListBoxRow()
                row._profile_name = pname  # type: ignore[attr-defined]
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                box.set_margin_top(4)
                box.set_margin_bottom(4)
                box.set_margin_start(6)
                box.set_margin_end(6)
                lbl = Gtk.Label(label=pname, xalign=0.0)
                box.pack_start(lbl, True, True, 0)

                count = len(pdata.get("items", [])) if isinstance(pdata, dict) else 0
                badge = Gtk.Label(label=str(count))
                badge.get_style_context().add_class("swaypie-badge")
                box.pack_end(badge, False, False, 0)

                row.add(box)
                self.prof_listbox.add(row)
                if pname == target or row_to_select is None:
                    row_to_select = row

            self.prof_listbox.show_all()
            if row_to_select is not None:
                self.prof_listbox.select_row(row_to_select)
            else:
                self.current_profile = None
                self._refresh_items_table()

        def _on_profile_selected(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
            if row is None:
                self.current_profile = None
            else:
                self.current_profile = getattr(row, "_profile_name", None)
            self._refresh_items_table()

        def _current_items(self) -> list[dict[str, Any]]:
            if not self.current_profile:
                return []
            prof = self.data.get("profiles", {}).get(self.current_profile)
            if not isinstance(prof, dict):
                return []
            items = prof.setdefault("items", [])
            return items if isinstance(items, list) else []

        def _refresh_items_table(self) -> None:
            self.items_store.clear()
            for idx, item in enumerate(self._current_items(), start=1):
                if not isinstance(item, dict):
                    continue
                label = str(item.get("label", ""))
                if item.get("submenu"):
                    action = f"submenu: {item['submenu']}"
                elif item.get("exec"):
                    action = format_exec_input(item["exec"])
                else:
                    action = "(none)"

                vis_parts: list[str] = []
                if item.get("glyph"):
                    vis_parts.append(str(item["glyph"]))
                if item.get("icon_theme"):
                    vis_parts.append(f"theme:{item['icon_theme']}")
                elif item.get("icon_file") or item.get("svg"):
                    vis_parts.append(Path(str(item.get("icon_file") or item.get("svg"))).name)
                elif item.get("icon_url"):
                    vis_parts.append("url")
                self.items_store.append([idx, label, action, "  ".join(vis_parts)])

            self._refresh_previews()

        def _refresh_previews(self) -> None:
            items = self._current_items()
            theme = self.data.get("theme", DEFAULT_THEME)
            cache_dir = resolve_icon_cache_dir(self.config_path, self.data)
            close_out = bool(self.config.get("preferences", {}).get("close_on_click_outside", False))
            self.preview_main.set_state(items, theme, cache_dir, close_on_click_outside=close_out)
            self.preview_theme.set_state(items, theme, cache_dir, close_on_click_outside=close_out)

        def _prompt_profile_name(self, title: str, initial: str = "") -> str | None:
            dlg = Gtk.Dialog(title=title, transient_for=self, flags=0)
            dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dlg.add_button("OK", Gtk.ResponseType.OK)
            box = dlg.get_content_area()
            box.set_margin_top(12)
            box.set_margin_bottom(12)
            box.set_margin_start(12)
            box.set_margin_end(12)
            entry = Gtk.Entry(text=initial)
            entry.set_placeholder_text("Profile name (e.g. default, krita, tools)")
            entry.set_activates_default(True)
            dlg.set_default_response(Gtk.ResponseType.OK)
            box.pack_start(entry, True, True, 0)
            dlg.show_all()
            resp = dlg.run()
            name = entry.get_text().strip()
            dlg.destroy()
            return name if resp == Gtk.ResponseType.OK and name else None

        def _on_add_profile(self, *_args: Any) -> None:
            name = self._prompt_profile_name("New Profile")
            if not name:
                return
            profiles = self.data.setdefault("profiles", {})
            if name in profiles:
                self._set_status(f"Profile '{name}' already exists.")
                return
            profiles[name] = {"items": []}
            self._dirty = True
            self._refresh_profiles_list(select_name=name)

        def _on_rename_profile(self, *_args: Any) -> None:
            if not self.current_profile:
                return
            new_name = self._prompt_profile_name("Rename Profile", initial=self.current_profile)
            if not new_name or new_name == self.current_profile:
                return
            profiles = self.data.get("profiles", {})
            if new_name in profiles:
                self._set_status(f"Profile '{new_name}' already exists.")
                return
            reordered: dict[str, Any] = {}
            for k, v in profiles.items():
                reordered[new_name if k == self.current_profile else k] = v
            self.data["profiles"] = reordered
            self._dirty = True
            self._refresh_profiles_list(select_name=new_name)

        def _on_delete_profile(self, *_args: Any) -> None:
            if not self.current_profile:
                return
            profiles = self.data.get("profiles", {})
            if len(profiles) <= 1:
                self._set_status("Cannot delete the last remaining profile.")
                return
            profiles.pop(self.current_profile, None)
            self.current_profile = None
            self._dirty = True
            self._refresh_profiles_list()

        def _selected_item_index(self) -> int | None:
            sel = self.items_tree.get_selection()
            model, tree_iter = sel.get_selected()
            if tree_iter is None:
                return None
            path = model.get_path(tree_iter)
            return path.get_indices()[0] if path else None

        def _on_add_item(self, *_args: Any) -> None:
            if not self.current_profile:
                return
            pnames = list(self.data.get("profiles", {}).keys())
            dlg = ItemEditorDialog(self, "Add Radial Item", pnames)
            if dlg.run() == Gtk.ResponseType.OK:
                item = dlg.build_item()
                if item:
                    self._current_items().append(item)
                    self._dirty = True
                    self._refresh_profiles_list(select_name=self.current_profile)
            dlg.destroy()

        def _on_edit_item(self, *_args: Any) -> None:
            idx = self._selected_item_index()
            if idx is None or not self.current_profile:
                return
            items = self._current_items()
            pnames = list(self.data.get("profiles", {}).keys())
            dlg = ItemEditorDialog(self, "Edit Radial Item", pnames, item=items[idx])
            if dlg.run() == Gtk.ResponseType.OK:
                updated = dlg.build_item()
                if updated:
                    items[idx] = updated
                    self._dirty = True
                    self._refresh_items_table()
            dlg.destroy()

        def _on_dup_item(self, *_args: Any) -> None:
            idx = self._selected_item_index()
            if idx is None or not self.current_profile:
                return
            items = self._current_items()
            clone = copy.deepcopy(items[idx])
            if "label" in clone:
                clone["label"] = f"{clone['label']} (copy)"
            items.insert(idx + 1, clone)
            self._dirty = True
            self._refresh_profiles_list(select_name=self.current_profile)

        def _on_del_item(self, *_args: Any) -> None:
            idx = self._selected_item_index()
            if idx is None or not self.current_profile:
                return
            self._current_items().pop(idx)
            self._dirty = True
            self._refresh_profiles_list(select_name=self.current_profile)

        def _on_move_item(self, delta: int) -> None:
            idx = self._selected_item_index()
            if idx is None or not self.current_profile:
                return
            items = self._current_items()
            nxt = idx + delta
            if nxt < 0 or nxt >= len(items):
                return
            items[idx], items[nxt] = items[nxt], items[idx]
            self._dirty = True
            self._refresh_items_table()
            self.items_tree.get_selection().select_path(Gtk.TreePath.new_from_indices([nxt]))

        def _save_to_disk(self) -> bool:
            try:
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                content = dump_menu_toml(self.data)
                tomllib.loads(content)
                self.config_path.write_text(content, encoding="utf-8")
                self._dirty = False
                return True
            except Exception as exc:
                self._set_status(f"Save error: {exc}")
                return False

        def _on_save_clicked(self, *_args: Any) -> None:
            if not self._save_to_disk():
                return
            resp = _send_socket(self.sock_path, {"cmd": "reload"})
            self._refresh_server_badge()
            if resp and resp.get("ok"):
                self._set_status(f"Saved {self.config_path} and reloaded live server.")
            else:
                self._set_status(f"Saved {self.config_path} (resident server offline).")

        def _on_test_open(self, *_args: Any) -> None:
            if self._dirty:
                if self._save_to_disk():
                    _send_socket(self.sock_path, {"cmd": "reload"})
            prof = self.current_profile or "default"
            cmd = [
                sys.executable,
                "-m",
                "swaypie",
                "--config",
                str(self.config_path),
                "open",
                "--profile",
                prof,
                "--transport",
                "auto",
            ]
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._set_status(f"Opened profile '{prof}' for testing.")

        def _on_sync_icons(self, *_args: Any) -> None:
            cache_dir = resolve_icon_cache_dir(self.config_path, self.data)
            urls = [
                str(item["icon_url"])
                for prof in self.data.get("profiles", {}).values()
                if isinstance(prof, dict)
                for item in prof.get("items", [])
                if isinstance(item, dict) and item.get("icon_url")
            ]
            if not urls:
                self._set_status(f"No icon_url entries to sync (cache dir: {cache_dir}).")
                return

            self.btn_sync_icons.set_sensitive(False)
            self._set_status(f"Syncing {len(urls)} icon(s) into {cache_dir}...")

            def _worker() -> None:
                ok = 0
                errs: list[str] = []
                for url in urls:
                    try:
                        _download_icon(url, cache_dir, force=False)
                        ok += 1
                    except Exception as exc:
                        errs.append(f"{url}: {exc}")

                def _done() -> bool:
                    self.btn_sync_icons.set_sensitive(True)
                    if errs:
                        self._set_status(f"Synced {ok}/{len(urls)} icons ({len(errs)} failed).")
                    else:
                        self._set_status(f"Synced {ok}/{len(urls)} icons into {cache_dir}.")
                    self._refresh_previews()
                    return False

                GLib.idle_add(_done)

            threading.Thread(target=_worker, daemon=True).start()

    class SwaypieGuiApp(Gtk.Application):
        def __init__(
            self,
            cfg: Path,
            sock: Path,
            *,
            start_minimized: bool = False,
        ) -> None:
            super().__init__(application_id="swaypie.gui")
            self.config_path = cfg
            self.sock_path = sock
            self._start_minimized = bool(start_minimized)
            self._win: SwaypieConfigWindow | None = None
            self._tray: SwaypieTrayIcon | None = None
            self._holding = False
            self._force_quit = False

        def do_startup(self) -> None:
            Gtk.Application.do_startup(self)
            self._tray = SwaypieTrayIcon(
                on_toggle=self._toggle_window,
                on_quit=self._quit_from_tray,
            )
            if self._tray.active and not self._holding:
                self.hold()
                self._holding = True

        def _on_window_delete_event(self, win: Gtk.Widget, _event: Any) -> bool:
            if not self._force_quit and self._tray is not None and self._tray.active:
                win.hide()
                return True
            return False

        def _toggle_window(self) -> None:
            if self._win is None:
                self._start_minimized = False
                self.activate()
                return
            if self._win.is_visible():
                self._win.hide()
            else:
                self._win.show()
                self._win.present()

        def _quit_from_tray(self) -> None:
            self._force_quit = True
            if self._tray is not None:
                self._tray.cleanup()
            if self._holding:
                self.release()
                self._holding = False
            self.quit()

        def do_activate(self) -> None:
            if self._win is None:
                self._win = SwaypieConfigWindow(self, self.config_path, self.sock_path)
                self._win.connect("delete-event", self._on_window_delete_event)
            if self._start_minimized:
                self._start_minimized = False
                self._win.hide()
                return
            self._win.show()
            self._win.present()

    GLib.set_prgname("swaypie-gui")
    GLib.set_application_name("Swaypie Config")
    app = SwaypieGuiApp(cfg_path, socket_path, start_minimized=minimized)
    app.run([sys.argv[0]])


@click.command()
@click.option("--config", "config_path", type=click.Path(path_type=Path), default=DEFAULT_CONFIG, show_default=True)
@click.option("--socket", "socket_path", type=click.Path(path_type=Path), default=None, help="Path to the UNIX socket.")
@click.option(
    "-m",
    "--minimized",
    is_flag=True,
    default=False,
    help="Start minimized in the system tray without showing the window.",
)
def main(config_path: Path, socket_path: Path | None, minimized: bool) -> None:
    """Launch the Swaypie GTK3 configuration GUI."""
    launch_gui(config_path=config_path, sock_path=socket_path, minimized=minimized)


if __name__ == "__main__":
    main()
