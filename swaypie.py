#!/usr/bin/env python

import argparse
import math
import os
import subprocess
import sys
import tomllib
import gi

import cairo

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")

from gi.repository import Gdk, Gtk, GtkLayerShell

DEFAULT_CONFIG = os.path.expanduser("~/git-stuff/swaypie/menu.toml")


class RadialLauncher(Gtk.Window):
    def __init__(self, cfg: dict, profile: str, release_button: int | None):
        super().__init__()
        self.cfg = cfg
        self.theme = cfg.get("theme", {})
        self.profiles = cfg.get("profiles", {})
        self.release_button = release_button

        if profile not in self.profiles:
            raise SystemExit(f"Perfil '{profile}' não encontrado em {DEFAULT_CONFIG}")

        self.stack: list[tuple[str, list[dict]]] = [(profile, self.profiles[profile].get("items", []))]
        self.cx: float | None = None
        self.cy: float | None = None
        self.selected: int = -1

        GtkLayerShell.init_for_window(self)
        GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.EXCLUSIVE)
        for edge in (
            GtkLayerShell.Edge.TOP,
            GtkLayerShell.Edge.BOTTOM,
            GtkLayerShell.Edge.LEFT,
            GtkLayerShell.Edge.RIGHT,
        ):
            GtkLayerShell.set_anchor(self, edge, True)

        self.set_app_paintable(True)
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual:
            self.set_visual(visual)

        self.add_events(
            Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
        )
        self.connect("draw", self.on_draw)
        self.connect("motion-notify-event", self.on_motion)
        self.connect("button-press-event", self.on_button_press)
        self.connect("button-release-event", self.on_button_release)
        self.connect("key-press-event", self.on_key_press)

    @property
    def current_items(self) -> list[dict]:
        return self.stack[-1][1]

    def on_motion(self, _widget, event):
        if self.cx is None:
            self.cx, self.cy = event.x, event.y
        dx, dy = event.x - self.cx, event.y - self.cy
        deadzone = float(self.theme.get("deadzone", 26))
        items = self.current_items
        if not items or math.hypot(dx, dy) < deadzone:
            self.selected = -1
        else:
            angle = (math.atan2(dy, dx) + 2 * math.pi) % (2 * math.pi)
            step = (2 * math.pi) / len(items)
            self.selected = int(angle // step) % len(items)
        self.queue_draw()

    def activate_selected(self):
        items = self.current_items
        if self.selected < 0 or self.selected >= len(items):
            Gtk.main_quit()
            return
        item = items[self.selected]
        submenu = item.get("submenu")
        if submenu and submenu in self.profiles:
            self.stack.append((submenu, self.profiles[submenu].get("items", [])))
            self.selected = -1
            self.queue_draw()
            return

        cmd = item.get("exec")
        if cmd:
            if isinstance(cmd, str):
                subprocess.Popen(cmd, shell=True, start_new_session=True)
            else:
                subprocess.Popen(cmd, start_new_session=True)
        Gtk.main_quit()

    def on_button_press(self, _widget, event):
        if self.cx is None:
            self.cx, self.cy = event.x, event.y
        if event.button == 3:  # Botão direito volta do submenu ou fecha
            if len(self.stack) > 1:
                self.stack.pop()
                self.selected = -1
                self.queue_draw()
            else:
                Gtk.main_quit()
            return True
        if event.button == 1 and self.release_button is None:
            self.activate_selected()
            return True
        return False

    def on_button_release(self, _widget, event):
        if self.release_button is not None and event.button == self.release_button:
            self.activate_selected()
            return True
        return False

    def on_key_press(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            Gtk.main_quit()
            return True
        if event.keyval in (Gdk.KEY_BackSpace, Gdk.KEY_Left):
            if len(self.stack) > 1:
                self.stack.pop()
                self.selected = -1
                self.queue_draw()
            else:
                Gtk.main_quit()
            return True
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.activate_selected()
            return True
        return False

    def on_draw(self, _widget, cr):
        bg = self.theme.get("bg", [0.06, 0.06, 0.08, 0.25])
        cr.set_source_rgba(*bg)
        cr.paint()

        if self.cx is None:
            return

        items = self.current_items
        if not items:
            return

        r_in = float(self.theme.get("inner_radius", 42))
        r_out = float(self.theme.get("outer_radius", 126))
        slice_rgba = self.theme.get("slice", [0.14, 0.15, 0.19, 0.90])
        hover_rgba = self.theme.get("hover", [0.24, 0.54, 0.95, 0.95])
        border_rgba = self.theme.get("border", [1.0, 1.0, 1.0, 0.35])
        text_rgba = self.theme.get("text", [0.95, 0.96, 0.98, 1.0])

        step = (2 * math.pi) / len(items)
        gap = 0.025

        for i, item in enumerate(items):
            a0 = i * step + gap
            a1 = (i + 1) * step - gap

            cr.new_path()
            cr.arc(self.cx, self.cy, r_out, a0, a1)
            cr.arc_negative(self.cx, self.cy, r_in, a1, a0)
            cr.close_path()

            cr.set_source_rgba(*(hover_rgba if i == self.selected else slice_rgba))
            cr.fill_preserve()
            cr.set_source_rgba(*border_rgba)
            cr.set_line_width(1.5)
            cr.stroke()

            label = item.get("label", "")
            if item.get("submenu"):
                label = f"{label} >"

            mid = (a0 + a1) / 2
            r_mid = (r_in + r_out) / 2
            tx = self.cx + math.cos(mid) * r_mid
            ty = self.cy + math.sin(mid) * r_mid

            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(13)
            ext = cr.text_extents(label)
            cr.set_source_rgba(*text_rgba)
            cr.move_to(tx - ext.width / 2 - ext.x_bearing, ty - ext.height / 2 - ext.y_bearing)
            cr.show_text(label)

        # Centro: nome do perfil ativo ou "voltar"
        title = self.stack[-1][0] if len(self.stack) == 1 else "← voltar"
        cr.set_font_size(11)
        ext = cr.text_extents(title)
        cr.set_source_rgba(*text_rgba)
        cr.move_to(self.cx - ext.width / 2 - ext.x_bearing, self.cy - ext.height / 2 - ext.y_bearing)
        cr.show_text(title)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--profile", default="default")
    parser.add_argument("--release-button", type=int, default=None)
    args = parser.parse_args()

    with open(args.config, "rb") as f:
        cfg = tomllib.load(f)

    win = RadialLauncher(cfg, args.profile, args.release_button)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    sys.exit(main())
