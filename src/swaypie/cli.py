from __future__ import annotations

import errno
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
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
    """Resolve o diretório persistente de ícones dentro do projeto.

    Ordem de precedência:
    1. --icon-cache (CLI)
    2. variável de ambiente SWAYPIE_ICON_CACHE
    3. chave `icon_cache` (ou `[icons].cache_dir`) no menu.toml
    4. `<pasta-do-menu.toml>/assets/icons` (dentro do projeto)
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

    req = Request(url, headers={"User-Agent": "swaypie/0.1"})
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
        """Resolve ícones sem bloquear o loop de desenho (usa cache persistente do projeto)."""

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
        def __init__(self, config: dict[str, Any], icons: IconResolver, exit_on_close: bool = False) -> None:
            super().__init__(type=Gtk.WindowType.TOPLEVEL)
            self.config = config
            self.icons = icons
            self.exit_on_close = exit_on_close

            self.active_profile = "default"
            self.release_button: int | None = None
            self.is_visible_menu = False
            self._last_open_monotonic_us = 0
            self.debounce_us = 120_000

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
                GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.ON_DEMAND)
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
                Gdk.EventMask.POINTER_MOTION_MASK
                | Gdk.EventMask.BUTTON_PRESS_MASK
                | Gdk.EventMask.BUTTON_RELEASE_MASK
                | Gdk.EventMask.KEY_PRESS_MASK
            )
            self.drawing_area.connect("draw", self.on_draw)
            self.drawing_area.connect("button-press-event", self.on_button_press)
            self.drawing_area.connect("button-release-event", self.on_button_release)
            self.add(self.drawing_area)

            self.connect("key-press-event", self.on_key_press)
            self.connect("delete-event", self.on_delete_event)

        def reload_config(self, config: dict[str, Any], cache_dir: Path) -> None:
            self.config = config
            self.icons.set_cache_dir(cache_dir)
            if self.is_visible_menu:
                self.drawing_area.queue_draw()

        def open_profile(self, prof: str, rel_btn: int | None = None) -> dict[str, Any]:
            now = GLib.get_monotonic_time()
            if self.is_visible_menu and (now - self._last_open_monotonic_us) < self.debounce_us:
                return {"ok": True, "debounced": True}

            profiles = self.config.get("profiles", {})
            if prof not in profiles:
                return {"ok": False, "error": f"Perfil '{prof}' não encontrado."}

            self._last_open_monotonic_us = now
            self.active_profile = prof
            self.release_button = rel_btn
            self.is_visible_menu = True

            self.show_all()
            self.present()
            self.drawing_area.queue_draw()
            return {"ok": True, "profile": prof}

        def close_menu(self) -> dict[str, Any]:
            self.is_visible_menu = False
            self.hide()
            if self.exit_on_close:
                Gtk.main_quit()
            return {"ok": True}

        def on_delete_event(self, *_args: Any) -> bool:
            self.close_menu()
            return True

        def on_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
            if event.keyval == Gdk.KEY_Escape:
                self.close_menu()
                return True
            return False

        def on_button_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
            if event.button == 3:
                self.close_menu()
                return True
            return False

        def on_button_release(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
            if self.release_button is not None and event.button == self.release_button:
                self.close_menu()
                return True
            return False

        def on_draw(self, widget: Gtk.DrawingArea, cr: cairo.Context) -> bool:
            if not self.is_visible_menu:
                return True

            alloc = widget.get_allocation()
            w, h = float(alloc.width), float(alloc.height)
            cx, cy = w / 2.0, h / 2.0

            cr.set_source_rgba(0.0, 0.0, 0.0, 0.25)
            cr.paint()

            profile_cfg = self.config.get("profiles", {}).get(self.active_profile, {})
            items: list[dict[str, Any]] = profile_cfg.get("items", [])
            if not items:
                return True

            inner_r, outer_r = 56.0, 175.0
            step = (2.0 * math.pi) / len(items)

            for idx, item in enumerate(items):
                a0 = idx * step - math.pi / 2.0
                a1 = a0 + step
                mid = (a0 + a1) / 2.0

                cr.new_path()
                cr.arc(cx, cy, outer_r, a0, a1)
                cr.arc_negative(cx, cy, inner_r, a1, a0)
                cr.close_path()
                cr.set_source_rgba(0.11, 0.13, 0.18, 0.92)
                cr.fill_preserve()
                cr.set_source_rgba(0.35, 0.65, 0.95, 0.55)
                cr.set_line_width(1.5)
                cr.stroke()

                mid_r = (inner_r + outer_r) / 2.0
                ix = cx + math.cos(mid) * mid_r
                iy = cy + math.sin(mid) * mid_r

                pixbuf = self.icons.load_pixbuf(item, size=34)
                if pixbuf is not None:
                    Gdk.cairo_set_source_pixbuf(cr, pixbuf, ix - 17.0, iy - 24.0)
                    cr.paint()
                    label_y = iy + 22.0
                else:
                    glyph = str(item.get("glyph") or "")
                    if glyph:
                        cr.set_source_rgba(0.95, 0.97, 1.0, 1.0)
                        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                        cr.set_font_size(22.0)
                        ext = cr.text_extents(glyph)
                        cr.move_to(ix - ext.width / 2.0, iy - 4.0)
                        cr.show_text(glyph)
                    label_y = iy + 20.0

                label = str(item.get("label") or "")
                if label:
                    cr.set_source_rgba(0.85, 0.90, 0.96, 0.95)
                    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                    cr.set_font_size(12.0)
                    ext = cr.text_extents(label)
                    cr.move_to(ix - ext.width / 2.0, label_y)
                    cr.show_text(label)

            return True

    class SocketOverlayServer:
        """Servidor AF_UNIX integrado ao main loop do GTK via GLib.io_add_watch."""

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
                            raise RuntimeError(f"Já existe um servidor ativo em {self.sock_path}")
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
                return {"ok": False, "error": "mensagem vazia"}
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"JSON inválido: {exc}"}

            cmd = str(msg.get("cmd", "")).lower()
            if cmd == "ping":
                return {"ok": True, "pong": True}
            if cmd == "open":
                return self.window.open_profile(
                    prof=str(msg.get("profile", "default")),
                    rel_btn=msg.get("release_button"),
                )
            if cmd == "close":
                return self.window.close_menu()
            if cmd == "reload":
                try:
                    cfg = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
                except OSError as exc:
                    return {"ok": False, "error": f"falha ao ler config: {exc}"}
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
            return {"ok": False, "error": f"comando desconhecido: {cmd}"}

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
    win = RadialOverlayWindow(cfg, icons=icons, exit_on_close=once)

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
@click.option("--socket", "socket_path", type=click.Path(path_type=Path), default=None, help="Caminho do UNIX socket.")
@click.option(
    "--icon-cache",
    "icon_cache",
    type=click.Path(path_type=Path),
    default=None,
    envvar="SWAYPIE_ICON_CACHE",
    help="Diretório persistente de ícones (padrão: icon_cache no menu.toml ou <projeto>/assets/icons).",
)
@click.pass_context
def cli(ctx: click.Context, config_path: Path, socket_path: Path | None, icon_cache: Path | None) -> None:
    """swaypie — Launcher radial em GtkLayerShell + Cairo com CLI click."""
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
    help="socket (padrão): usa instância residente; spawn: abre processo curto; auto: tenta socket com fallback.",
)
@click.pass_context
def open_cmd(ctx: click.Context, profile: str, release_button: int | None, transport: str) -> None:
    """Abre um perfil do menu radial."""
    cfg_path: Path = ctx.obj["config_path"]
    sock_path: Path = ctx.obj["socket_path"]
    icon_cache: Path | None = ctx.obj["icon_cache"]
    payload = {"cmd": "open", "profile": profile, "release_button": release_button}

    mode = transport.lower()
    if mode in ("socket", "auto"):
        resp = _send_socket(sock_path, payload)
        if resp and resp.get("ok"):
            return
        if mode == "socket":
            raise click.ClickException(
                f"Overlay residente indisponível em {sock_path} (use --transport auto ou spawn)."
            )

    _spawn_overlay(cfg_path, profile, release_button, icon_cache=icon_cache)


@cli.command("close")
@click.pass_context
def close_cmd(ctx: click.Context) -> None:
    """Fecha o menu radial aberto no servidor residente."""
    resp = _send_socket(ctx.obj["socket_path"], {"cmd": "close"})
    if not resp or not resp.get("ok"):
        raise click.ClickException(f"Falha ao fechar menu em {ctx.obj['socket_path']}")


@cli.command("reload")
@click.pass_context
def reload_cmd(ctx: click.Context) -> None:
    """Recarrega o menu.toml no servidor residente sem reiniciar."""
    resp = _send_socket(ctx.obj["socket_path"], {"cmd": "reload"})
    if not resp or not resp.get("ok"):
        raise click.ClickException(f"Falha ao recarregar config em {ctx.obj['socket_path']}")
    click.echo(f"Recarregado: {resp.get('reloaded')} (icon_cache={resp.get('icon_cache')})")


@cli.command("serve")
@click.option("--profile", default="default", show_default=True)
@click.option("--release-button", type=int, default=None)
@click.option("--once", is_flag=True, help="Abre uma vez e encerra (modo spawn).")
@click.pass_context
def serve_cmd(ctx: click.Context, profile: str, release_button: int | None, once: bool) -> None:
    """Inicia o servidor residente em UNIX socket (ou abre uma vez com --once)."""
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
    """Gerencia cache e sincronização de ícones remotos."""


@icons_group.command("sync")
@click.option("--force", is_flag=True, help="Rebaixa mesmo se já existir no cache.")
@click.pass_context
def icons_sync(ctx: click.Context, force: bool) -> None:
    """Baixa todas as URLs de ícone definidas no menu.toml para o cache persistente."""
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
        click.echo(f"Nenhuma icon_url encontrada. Diretório configurado: {cache_dir}")
        return

    ok = 0
    for url in urls:
        try:
            dest = _download_icon(url, cache_dir, force=force)
            click.echo(f"[ok] {url} -> {dest}")
            ok += 1
        except Exception as exc:
            click.echo(f"[erro] {url}: {exc}", err=True)
    click.echo(f"Concluído: {ok}/{len(urls)} ícones em {cache_dir}")


if __name__ == "__main__":
    cli()
