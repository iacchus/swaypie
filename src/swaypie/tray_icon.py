#!/usr/bin/env python3
"""System tray (StatusNotifierItem + DBusMenu) support for swaypie GUI.

Uses pure Gio.DBus StatusNotifierItem (ItemIsMenu = False) so left-click,
touch, and pen tap on the tray icon directly toggle the window via Activate(),
while right-click opens the com.canonical.dbusmenu context menu.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

import gi

gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

_SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""

_DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
  </interface>
</node>
"""

_MENU_OBJECT_PATH = "/MenuBar"


def _pixbuf_to_sni_argb(pixbuf: GdkPixbuf.Pixbuf) -> tuple[int, int, bytes]:
    w = pixbuf.get_width()
    h = pixbuf.get_height()
    stride = pixbuf.get_rowstride()
    ch = pixbuf.get_n_channels()
    pixels = pixbuf.get_pixels()
    out = bytearray(w * h * 4)
    dst = 0
    for y in range(h):
        row_off = y * stride
        for x in range(w):
            src = row_off + x * ch
            r = pixels[src]
            g = pixels[src + 1]
            b = pixels[src + 2]
            a = pixels[src + 3] if ch >= 4 else 255
            out[dst] = a
            out[dst + 1] = r
            out[dst + 2] = g
            out[dst + 3] = b
            dst += 4
    return (w, h, bytes(out))


def _load_tray_icon_pixmaps(svg_path: Path) -> list[tuple[int, int, bytes]]:
    if not svg_path.exists():
        return []
    pixmaps: list[tuple[int, int, bytes]] = []
    for sz in (24, 48):
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(svg_path), sz, sz, True)
            if pb is not None:
                pixmaps.append(_pixbuf_to_sni_argb(pb))
        except Exception:
            pass
    return pixmaps


class SwaypieTrayIcon:
    """Tray icon controller using Gio.DBus StatusNotifierItem + DBusMenu."""

    def __init__(
        self,
        *,
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
        icon_name: str = "swaypie-gui",
        title: str = "Swaypie Config",
    ) -> None:
        self._on_toggle = on_toggle
        self._on_quit = on_quit
        self._icon_dir = Path(__file__).resolve().parent
        self._icon_pixmaps = _load_tray_icon_pixmaps(self._icon_dir / "swaypie-gui.svg")
        self._icon_name = icon_name if self._icon_pixmaps else "open-menu-symbolic"
        self._title = title
        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._bus_id: int = 0
        self._sni_reg_id: int = 0
        self._menu_reg_id: int = 0
        self._dbus_conn: Gio.DBusConnection | None = None
        self.active = False

        self._init_dbus_sni()

    def _init_dbus_sni(self) -> None:
        try:
            sni_info = Gio.DBusNodeInfo.new_for_xml(_SNI_XML)
            sni_iface = sni_info.lookup_interface("org.kde.StatusNotifierItem")
            menu_info = Gio.DBusNodeInfo.new_for_xml(_DBUSMENU_XML)
            menu_iface = menu_info.lookup_interface("com.canonical.dbusmenu")

            self._bus_id = Gio.bus_own_name(
                Gio.BusType.SESSION,
                self._bus_name,
                Gio.BusNameOwnerFlags.NONE,
                lambda conn, _name: self._on_bus_acquired(conn, sni_iface, menu_iface),
                None,
                None,
            )
            self.active = self._bus_id != 0
        except Exception as exc:
            print(f"[WARN] Tray icon disabled: {exc}")
            self.active = False

    def _on_bus_acquired(
        self,
        conn: Gio.DBusConnection,
        sni_iface: Gio.DBusInterfaceInfo,
        menu_iface: Gio.DBusInterfaceInfo,
    ) -> None:
        self._dbus_conn = conn
        self._sni_reg_id = conn.register_object(
            "/StatusNotifierItem",
            sni_iface,
            self._handle_sni_method_call,
            self._handle_sni_get_property,
            None,
        )
        self._menu_reg_id = conn.register_object(
            _MENU_OBJECT_PATH,
            menu_iface,
            self._handle_menu_method_call,
            self._handle_menu_get_property,
            None,
        )
        try:
            conn.call(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
                None,
            )
        except Exception as exc:
            print(f"[WARN] StatusNotifierWatcher registration failed: {exc}")

    def _handle_sni_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        _parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method_name in ("Activate", "SecondaryActivate"):
            GLib.idle_add(self._on_toggle)
        invocation.return_value(None)

    def _handle_sni_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        property_name: str,
    ) -> GLib.Variant | None:
        props = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "swaypie-gui"),
            "Title": GLib.Variant("s", self._title),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", self._icon_name),
            "IconThemePath": GLib.Variant("s", str(self._icon_dir)),
            "IconPixmap": GLib.Variant("a(iiay)", self._icon_pixmaps),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", _MENU_OBJECT_PATH),
        }
        return props.get(property_name)

    def _menu_item_props(self, item_id: int) -> dict[str, GLib.Variant]:
        if item_id == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        if item_id == 1:
            return {
                "label": GLib.Variant("s", "Show / Hide"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            }
        if item_id == 2:
            return {
                "type": GLib.Variant("s", "separator"),
                "visible": GLib.Variant("b", True),
            }
        if item_id == 3:
            return {
                "label": GLib.Variant("s", "Quit"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            }
        return {}

    def _build_layout_node(
        self,
        item_id: int,
        recursion_depth: int,
    ) -> tuple[int, dict[str, GLib.Variant], list[GLib.Variant]]:
        props = self._menu_item_props(item_id)
        children: list[GLib.Variant] = []
        if item_id == 0 and recursion_depth != 0:
            next_depth = recursion_depth - 1 if recursion_depth > 0 else -1
            for cid in (1, 2, 3):
                children.append(GLib.Variant("(ia{sv}av)", self._build_layout_node(cid, next_depth)))
        return (item_id, props, children)

    def _handle_menu_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method_name == "GetLayout":
            parent_id, recursion_depth, _prop_names = parameters.unpack()
            layout = self._build_layout_node(int(parent_id), int(recursion_depth))
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (1, layout)))
            return
        if method_name == "GetGroupProperties":
            ids, _prop_names = parameters.unpack()
            items = [(int(i), self._menu_item_props(int(i))) for i in ids if int(i) in (0, 1, 2, 3)]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (items,)))
            return
        if method_name == "GetProperty":
            item_id, prop_name = parameters.unpack()
            val = self._menu_item_props(int(item_id)).get(prop_name, GLib.Variant("s", ""))
            invocation.return_value(GLib.Variant("(v)", (val,)))
            return
        if method_name == "Event":
            item_id, event_id, _data, _ts = parameters.unpack()
            if event_id == "clicked":
                if int(item_id) == 1:
                    GLib.idle_add(self._on_toggle)
                elif int(item_id) == 3:
                    GLib.idle_add(self._on_quit)
            invocation.return_value(None)
            return
        if method_name == "EventGroup":
            events = parameters.unpack()[0]
            for item_id, event_id, _data, _ts in events:
                if event_id == "clicked":
                    if int(item_id) == 1:
                        GLib.idle_add(self._on_toggle)
                    elif int(item_id) == 3:
                        GLib.idle_add(self._on_quit)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
            return
        if method_name == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return
        if method_name == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
            return
        invocation.return_value(None)

    def _handle_menu_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        property_name: str,
    ) -> GLib.Variant | None:
        props = {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }
        return props.get(property_name)

    def cleanup(self) -> None:
        if self._dbus_conn is not None:
            for reg_id in (self._sni_reg_id, self._menu_reg_id):
                if reg_id:
                    try:
                        self._dbus_conn.unregister_object(reg_id)
                    except Exception:
                        pass
            self._sni_reg_id = 0
            self._menu_reg_id = 0
        if self._bus_id:
            try:
                Gio.bus_unown_name(self._bus_id)
            except Exception:
                pass
            self._bus_id = 0
