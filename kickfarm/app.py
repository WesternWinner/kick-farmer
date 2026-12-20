"""Desktop app: a menu-bar (macOS) / tray (Windows) icon that runs the farmer, plus the
dashboard in its own window. Entry point of the packaged "Kick Farmer" app.

    Kick Farmer            -> tray icon + farmer (the normal launch)
    Kick Farmer window     -> just the dashboard window (spawned by the tray process)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "Kick Farmer"


def data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "kickfarm"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "kickfarm"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "kickfarm"


# must happen before kickfarm.store is imported anywhere
os.environ.setdefault("KICKFARM_DATA", str(data_dir()))

import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import urllib.request  # noqa: E402

log = logging.getLogger("kickfarm.app")
FROZEN = getattr(sys, "frozen", False)


def self_command(*args: str) -> list:
    """Command line that re-launches this program (packaged or from source)."""
    if FROZEN:
        return [sys.executable, *args]
    return [sys.executable, "-m", "kickfarm.app", *args]


def dashboard_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/"


def already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(dashboard_url(port) + "api/state", timeout=2) as r:
            return "status" in json.loads(r.read().decode())
    except Exception:
        return False


# ---------------------------------------------------------------- dashboard window
def _win_unblock() -> None:
    """Remove Windows' "downloaded from the internet" mark from the app's own DLLs.

    Files unzipped from a download carry a Zone.Identifier tag; .NET (used for the dashboard
    window) refuses to load tagged DLLs ("Failed to resolve Python.Runtime.Loader.Initialize").
    """
    if os.environ.get("KICKFARM_NO_UNBLOCK"):  # build check: reproduce the problem
        return
    root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    for f in root.rglob("*.dll"):
        try:
            os.remove(f"{f}:Zone.Identifier")
        except OSError:
            pass


def window_selftest() -> str:
    """Build check: load the window engine's .NET bridge without opening a window.

    This is the step that failed on downloaded copies; the result goes to smoke.txt
    because the packaged Windows app has no console.
    """
    try:
        if os.name == "nt" and FROZEN:
            _win_unblock()
        if os.name == "nt":
            import webview.platforms.winforms  # noqa: F401  (imports pythonnet / clr)
        else:
            import webview  # noqa: F401
        result = "window ok"
    except Exception as e:
        result = f"failed: {e.__class__.__name__}: {e}"
    data_dir().mkdir(parents=True, exist_ok=True)
    (data_dir() / "smoke.txt").write_text(result)
    return result


def run_window(port: int) -> None:
    from kickfarm import __version__
    # the version in the address means a copy of an older dashboard saved by the window is
    # never shown after an update
    mac, win32 = sys.platform == "darwin", os.name == "nt"
    url = dashboard_url(port) + "?v=" + __version__ + ("&chrome=mac" if mac else "&chrome=win" if win32 else "")
    try:
        if os.name == "nt" and FROZEN:
            _win_unblock()
        import webview
        api = _MacWindowApi() if mac else _WinWindowApi() if win32 else None
        win = webview.create_window(APP_NAME, url, width=1330, height=800, min_size=(420, 500), js_api=api)
        if mac:
            win.events.before_show += lambda: _mac_hide_titlebar(win)
            win.events.shown += lambda: (setattr(api, "_native", win.native), setattr(api, "_win", win))
        elif win32:
            win.events.shown += lambda: api._attach(win)
        webview.start(private_mode=False, storage_path=str(data_dir() / "webview"))
    except Exception:  # no usable window engine: show the dashboard in the browser instead
        log.exception("Dashboard window failed; opening it in the browser")
        import webbrowser
        webbrowser.open(url)


class _FitMixin:
    def grow(self, dh):
        """Called once by the page when it opens: make the window just tall enough that the
        left panel doesn't scroll (keeps the top edge where it is)."""
        w = getattr(self, "_win", None)
        dh = int(max(0, min(float(dh or 0), 400)))
        if w is not None and dh:
            w.resize(w.width, w.height + dh)

    def compact(self, on, width=0, height=0):
        """Widget mode: shrink the window to just the console panel (on), or back to the size
        it had before (off). Called again while on when the panel changes height."""
        w = getattr(self, "_win", None)
        if w is None:
            return
        if on:
            if getattr(self, "_full", None) is None:
                self._full = (w.width, w.height)
            self._limits(200, 200)
            self._chrome(False)
            w.resize(max(200, int(width)), max(200, int(height)))
        else:
            full, self._full = getattr(self, "_full", None), None
            self._chrome(True)
            w.resize(*(full or (1330, 800)))
            self._limits(420, 500)

    def _limits(self, mw, mh):  # smallest size the window may be dragged to
        pass

    def _chrome(self, show):  # the system's window buttons, if any
        pass


class _MacWindowApi(_FitMixin):
    """Called by the page: drag the window by the top row while the mouse button is held."""

    def _limits(self, mw, mh):
        import AppKit
        from PyObjCTools import AppHelper
        w = getattr(self, "_native", None)
        if w is not None:
            AppHelper.callAfter(lambda: w.setMinSize_(AppKit.NSMakeSize(mw, mh)))

    def _chrome(self, show):  # the red / yellow / green buttons would sit on the widget
        import AppKit
        from PyObjCTools import AppHelper
        w = getattr(self, "_native", None)
        if w is None:
            return

        def go():
            for k in (AppKit.NSWindowCloseButton, AppKit.NSWindowMiniaturizeButton,
                      AppKit.NSWindowZoomButton):
                b = w.standardWindowButton_(k)
                if b is not None:
                    b.setHidden_(not show)
        AppHelper.callAfter(go)

    def drag_start(self):
        import AppKit
        from PyObjCTools import AppHelper

        def begin():
            w = getattr(self, "_native", None) or AppKit.NSApp().mainWindow()
            if w is None:
                return
            m0, o0 = AppKit.NSEvent.mouseLocation(), w.frame().origin
            start = (m0.x, m0.y, o0.x, o0.y)

            def tick(timer):
                if not AppKit.NSEvent.pressedMouseButtons() & 1:
                    timer.invalidate()
                    return
                m = AppKit.NSEvent.mouseLocation()
                w.setFrameOrigin_(AppKit.NSMakePoint(start[2] + m.x - start[0], start[3] + m.y - start[1]))
            AppKit.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(1 / 120, True, tick)
        AppHelper.callAfter(begin)


def _mac_hide_titlebar(win) -> None:
    """No title strip: the page runs to the top edge and the window buttons sit over it."""
    try:
        import AppKit
        from PyObjCTools import AppHelper

        def apply():
            w = win.native
            w.setStyleMask_(w.styleMask() | AppKit.NSWindowStyleMaskFullSizeContentView)
            w.setTitlebarAppearsTransparent_(True)
            w.setTitleVisibility_(AppKit.NSWindowTitleHidden)
            # pywebview paints the title strip with the window colour; make it see-through
            bar = w.contentView().superview().subviews().lastObject()
            if hasattr(bar, "setBackgroundColor_"):
                bar.setBackgroundColor_(AppKit.NSColor.clearColor())
        AppHelper.callAfter(apply)
    except Exception:
        log.exception("Couldn't hide the window's title bar")


class _WinWindowApi(_FitMixin):
    """Windows: no title bar. The page draws its own minimise / maximise / close keys and its
    top row moves the window. The left, right and bottom edges stay Windows' own, so resizing,
    snapping, the shadow and Win+arrow keys work as in any other window."""

    def _attach(self, win) -> None:
        try:
            import ctypes
            from ctypes import wintypes
            from System import Action  # noqa  (pythonnet, loaded by the window engine)

            self._win, form = win, win.native
            self._form = form
            u32, cc = ctypes.WinDLL("user32"), ctypes.WinDLL("comctl32")
            self._u32 = u32
            LRESULT = ctypes.c_ssize_t
            PROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                      wintypes.LPARAM, ctypes.c_size_t, ctypes.c_size_t)
            cc.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            cc.DefSubclassProc.restype = LRESULT
            cc.SetWindowSubclass.argtypes = [wintypes.HWND, PROC, ctypes.c_size_t, ctypes.c_size_t]
            u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u32.IsZoomed.argtypes = [wintypes.HWND]
            u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int, wintypes.UINT]

            class CALC(ctypes.Structure):
                _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]

            def edge(hwnd) -> int:  # height of the frame Windows hides off-screen when maximised
                try:
                    dpi = u32.GetDpiForWindow(hwnd)
                    return u32.GetSystemMetricsForDpi(33, dpi) + u32.GetSystemMetricsForDpi(92, dpi)
                except Exception:
                    return u32.GetSystemMetrics(33) + u32.GetSystemMetrics(92)

            def proc(hwnd, msg, wp, lp, _id, _data):
                if msg == 0x0083 and wp:  # WM_NCCALCSIZE: keep the side/bottom frame, drop the top
                    r = ctypes.cast(lp, ctypes.POINTER(CALC)).contents.rgrc[0]
                    top = r.top
                    res = cc.DefSubclassProc(hwnd, msg, wp, lp)
                    r.top = top + (edge(hwnd) if u32.IsZoomed(hwnd) else 0)
                    return res
                return cc.DefSubclassProc(hwnd, msg, wp, lp)

            self._proc = PROC(proc)  # keep a reference so it isn't freed

            def apply():
                hwnd = int(form.Handle.ToInt64())
                self._hwnd = hwnd
                cc.SetWindowSubclass(hwnd, self._proc, 1, 0)
                # SWP_FRAMECHANGED | NOMOVE | NOSIZE | NOZORDER | NOACTIVATE
                u32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0020 | 0x2 | 0x1 | 0x4 | 0x10)
            form.Invoke(Action(apply))
        except Exception:
            log.exception("Couldn't hide the window's title bar")

    def _ui(self, fn) -> None:
        from System import Action
        self._form.BeginInvoke(Action(fn))

    def _limits(self, mw, mh):
        def go():
            from System.Drawing import Size
            self._form.MinimumSize = Size(mw, mh)
        self._ui(go)

    def drag_start(self):
        def go():  # hand the press to Windows as a title-bar drag (also gives drag-to-snap)
            self._u32.ReleaseCapture()
            self._u32.SendMessageW(self._hwnd, 0x00A1, 2, 0)  # WM_NCLBUTTONDOWN, HTCAPTION
        self._ui(go)

    def minimize(self):
        self._win.minimize()

    def toggle_maximize(self):
        if self._u32.IsZoomed(self._hwnd):
            self._win.restore()
        else:
            self._win.maximize()

    def maximized(self):
        return bool(self._u32.IsZoomed(self._hwnd))

    def close(self):
        self._win.destroy()


# ---------------------------------------------------------------- macOS window launching
# The packaged app is a normal Dock app; the tray process hides itself from the Dock at start
# (switching *to* accessory is safe, switching a window process to regular at runtime is what
# left windows ignoring clicks). The dashboard is launched through LaunchServices (`open -n`),
# like a double-clicked app, so macOS activates it and the first click works.
def _mac_bundled() -> bool:
    return sys.platform == "darwin" and FROZEN


def _mac_bundle_path() -> str:
    return str(Path(sys.executable).resolve().parents[2])


def _is_window_process(pid: int) -> bool:
    try:
        cmd = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return False
    return cmd.endswith(" window")


def _mac_window_apps() -> list:
    """Running dashboard windows of this app (never the farmer itself)."""
    from AppKit import NSRunningApplication
    apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(_MAC_LABEL) or []
    return [a for a in apps if a.processIdentifier() != os.getpid() and not a.isTerminated()
            and _is_window_process(a.processIdentifier())]


def _mac_close_windows(wait: float = 3.0) -> None:
    apps = _mac_window_apps()
    for a in apps:
        a.terminate()
    deadline = time.time() + wait
    while time.time() < deadline and any(not a.isTerminated() for a in apps):
        time.sleep(0.1)
    for a in apps:
        if not a.isTerminated():
            a.forceTerminate()


# ---------------------------------------------------------------- open at login
def login_item_enabled() -> bool:
    if sys.platform == "darwin":
        return _mac_agent().exists()
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN) as k:
                winreg.QueryValueEx(k, APP_NAME)
            return True
        except OSError:
            return False
    return False


def set_login_item(on: bool) -> None:
    if sys.platform == "darwin":
        p = _mac_agent()
        if not on:
            p.unlink(missing_ok=True)
            return
        if FROZEN:  # .../Kick Farmer.app/Contents/MacOS/Kick Farmer -> the .app
            args = ["/usr/bin/open", "-a", str(Path(sys.executable).resolve().parents[2])]
        else:
            args = self_command()
        items = "".join(f"<string>{_xml(a)}</string>" for a in args)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            f'<plist version="1.0"><dict><key>Label</key><string>{_MAC_LABEL}</string>'
            f'<key>ProgramArguments</key><array>{items}</array>'
            '<key>RunAtLoad</key><true/></dict></plist>\n')
    elif os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                cmd = " ".join(f'"{a}"' for a in self_command())
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except OSError:
                    pass


_MAC_LABEL = "com.kickfarmer.app"
_WIN_RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _mac_agent() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{_MAC_LABEL}.plist"


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- keep awake
class KeepAwake:
    """Stops the computer idle-sleeping while farming (the screen may still sleep)."""

    def __init__(self) -> None:
        self.proc = None
        self.on = False

    def set(self, on: bool) -> None:
        if on == self.on:
            return
        self.on = on
        if sys.platform == "darwin":
            if on:
                self.proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            elif self.proc:
                self.proc.terminate()
                self.proc = None
        elif os.name == "nt":
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


# ---------------------------------------------------------------- icons
COLORS = {"green": (83, 252, 24), "grey": (140, 140, 150), "red": (240, 70, 70),
          "amber": (245, 180, 40)}


def make_icon(color: str, size: int = 64):
    from PIL import Image, ImageDraw
    k = size / 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pts = lambda *xy: [(x * k, y * k) for x, y in xy]  # noqa: E731
    d.rounded_rectangle((3 * k, 3 * k, size - 3 * k, size - 3 * k), radius=15 * k,
                        fill=(24, 26, 32, 255))
    c = COLORS[color] + (255,)  # a droplet
    d.ellipse((17 * k, 26 * k, 47 * k, 56 * k), fill=c)
    d.polygon(pts((32, 7), (18.5, 35), (45.5, 35)), fill=c)
    d.ellipse((24 * k, 38 * k, 30 * k, 47 * k), fill=(255, 255, 255, 110))
    return img


# ---------------------------------------------------------------- tray app
class TrayApp:
    def __init__(self) -> None:
        from . import store
        self.store = store
        self.loop = None
        self.accounts = None  # accounts.Farm: one farmer per Kick account
        self.port = store.load_settings().get("port", 8787)
        self.ready = threading.Event()
        self.window = None
        self.awake = KeepAwake()
        self.icon = None
        self.color = None
        self.closing = False

    @property
    def engine(self):
        """The first account: the menu's sign-in, switch-account and sign-out act on it."""
        return self.accounts.primary if self.accounts else None

    # -- farmer thread
    def _farm_thread(self) -> None:
        from aiohttp import web
        from .accounts import Farm
        from .login import browser_login
        from .web import make_app
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

        async def main():
            self.accounts = Farm()
            runner = web.AppRunner(make_app(self.accounts), access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", self.port).start()
            log.info("Dashboard: %s", dashboard_url(self.port))
            if not self.engine.api.token:
                asyncio.ensure_future(browser_login(self.engine))
            self.ready.set()
            try:
                await self.accounts.run()
            finally:
                await runner.cleanup()

        self.task = self.loop.create_task(main())
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Farmer stopped")
        finally:
            self.ready.set()

    def call(self, fn) -> None:
        """Run fn() on the farmer's event loop."""
        if self.loop:
            self.loop.call_soon_threadsafe(fn)

    # -- menu actions
    def open_dashboard(self, *_a) -> None:
        if _mac_bundled():
            # reopen it fresh: macOS (14+) won't let us pull an already-open window to the
            # front from here, but always activates a newly launched app
            _mac_close_windows()
            subprocess.Popen(["/usr/bin/open", "-n", "-a", _mac_bundle_path(), "--args", "window"])
            return
        if self.window and self.window.poll() is None:
            return
        self.window = subprocess.Popen(self_command("window"))

    def toggle_pause(self, *_a) -> None:
        def go():  # pauses or resumes every account together
            paused = not self.engine.paused
            for e in self.accounts.all():
                if e.paused != paused:
                    e.paused = paused
                    e.event("Paused" if paused else "Resumed", kind="app")
                    e.poke()
        self.call(go)

    def switch(self, *_a) -> None:
        self.call(lambda: asyncio.ensure_future(self.engine.force_switch()))

    def sign_in(self, *_a) -> None:
        from .login import browser_login

        def go():
            if self.engine.login_state.get("state") != "waiting":  # one sign-in window at a time
                asyncio.ensure_future(browser_login(self.engine))
        self.call(go)
        self.open_dashboard()

    def sign_out(self, *_a) -> None:
        self.call(lambda: asyncio.ensure_future(self.engine.logout()))

    def switch_account(self, *_a) -> None:
        from .login import browser_login

        async def go():
            await self.engine.logout()
            await browser_login(self.engine)
        self.call(lambda: asyncio.ensure_future(go()))
        self.open_dashboard()

    def _check_updates(self) -> None:
        from . import updates
        while not self.closing:
            updates.check()  # asks GitHub at most every 12 hours
            time.sleep(3600)

    def update_info(self) -> dict:
        from . import updates
        skip = self.engine.settings.get("skip_version", "") if self.engine else ""
        return updates.info(skip)

    def update_offered(self, _item=None) -> bool:
        u = self.update_info()
        return u["available"] and not u["skipped"]

    def open_update(self, *_a) -> None:
        import webbrowser
        u = self.update_info()
        if u["url"]:
            webbrowser.open(u["url"])

    def skip_update(self, *_a) -> None:
        latest = self.update_info()["latest"]
        if latest:
            self.call(lambda: self.engine.update_settings({"skip_version": latest}))

    def account_text(self, _item=None) -> str:
        u = self.engine.user if self.engine else None
        return f"Signed in as {u.get('username')}" if u else "Not signed in"

    def toggle_login_item(self, *_a) -> None:
        set_login_item(not login_item_enabled())
        self.on_ui(self.icon.update_menu)

    def quit(self, *_a) -> None:
        self.closing = True
        if _mac_bundled():
            _mac_close_windows(wait=1.0)
        if self.window and self.window.poll() is None:
            self.window.terminate()
        self.awake.set(False)
        if self.loop and not self.task.done():
            self.loop.call_soon_threadsafe(self.task.cancel)
        self.farm.join(timeout=8)
        self.icon.stop()

    # -- status
    def summary(self) -> tuple:
        color, text = self._summary_one()
        more = len([e for e in self.accounts.all()[1:] if e.api.token]) if self.accounts else 0
        if more:
            text += f" (+{more} more account{'s' if more > 1 else ''})"
        return color, text

    def _summary_one(self) -> tuple:
        e = self.engine
        if e is None:
            return "grey", "Starting…"
        if not e.api.token or not e.user:
            if e.login_state.get("state") == "waiting":
                return "amber", "Waiting for you to sign in…"
            return "red", "Signed out — click Sign in"
        if e.paused:
            return "grey", "Paused"
        t = e.target or {}
        if e.status == "farming" and t:
            c = next((c for c in e.campaigns if c["id"] == t.get("campaign_id")), None)
            pct = ""
            if c and c.get("rewards"):
                nxt = next((r for r in c["rewards"] if not r.get("claimed")), c["rewards"][-1])
                pct = f" · {int(min(1, nxt.get('progress') or 0) * 100)}%"
            return "green", f"Farming {t.get('campaign') or 'a drop'} on {t.get('slug')}{pct}"
        if t:
            return "green", f"Watching {t.get('slug')} for XP"
        return "grey", "Looking for a stream…"

    def status_text(self, _item=None) -> str:
        return self.summary()[1]

    def pause_text(self, _item=None) -> str:
        return "Resume farming" if self.engine and self.engine.paused else "Pause farming"

    def on_ui(self, fn) -> None:
        """macOS only allows menu-bar changes from the main thread."""
        if sys.platform == "darwin":
            from PyObjCTools import AppHelper
            AppHelper.callAfter(fn)
        else:
            fn()

    def _current(self) -> tuple:
        color, text = self.summary()
        if self.engine is not None and self.task.done() and not self.closing:
            color, text = "red", "Stopped unexpectedly - quit and reopen"
        return color, text

    def _refresh_ui(self) -> None:
        color, text = self._current()
        if color != self.color:
            self.color = color
            self.icon.icon = make_icon(color)
        self.icon.title = f"{APP_NAME}: {text}"
        self.icon.update_menu()

    def _menu_signature(self) -> tuple:
        """Everything the icon and menu show; they're only rebuilt when this changes."""
        u = self.update_info()
        return (self._current(), self.pause_text(), self.account_text(),
                bool(self.engine and self.engine.api.token), login_item_enabled(),
                u["available"] and not u["skipped"], u["latest"])

    def _watch_status(self) -> None:
        last = None
        while not self.closing:
            try:
                sig = self._menu_signature()
                if sig != last:
                    last = sig
                    self.on_ui(self._refresh_ui)
                es = self.accounts.all() if self.accounts else []
                self.awake.set(any(not e.paused and e.api.token for e in es))
            except Exception:
                log.exception("status update failed")
            time.sleep(5)

    def run(self) -> None:
        if sys.platform == "darwin":  # the tray part lives in the menu bar, not the Dock
            _mac_accessory()
        import pystray
        from pystray import Menu, MenuItem as Item
        self.farm = threading.Thread(target=self._farm_thread, name="farmer", daemon=True)
        self.farm.start()
        self.ready.wait(30)
        signed_in = lambda _i: bool(self.engine and self.engine.api.token)  # noqa: E731
        from . import __version__
        menu = Menu(
            Item(lambda _i: f"Update available: v{self.update_info()['latest']} - download",
                 self.open_update, visible=self.update_offered),
            Item("Skip this version", self.skip_update, visible=self.update_offered),
            Item(self.status_text, None, enabled=False),
            Menu.SEPARATOR,
            Item("Open Dashboard", self.open_dashboard, default=True),
            Item("Sign in to Kick…", self.sign_in, visible=lambda i: not signed_in(i)),
            Item(self.pause_text, self.toggle_pause, visible=signed_in),
            Item("Switch stream", self.switch, visible=signed_in),
            Menu.SEPARATOR,
            Item(self.account_text, None, enabled=False, visible=signed_in),
            Item("Switch account…", self.switch_account, visible=signed_in),
            Item("Sign out", self.sign_out, visible=signed_in),
            Menu.SEPARATOR,
            Item("Open at login", self.toggle_login_item, checked=lambda _i: login_item_enabled()),
            Item(f"{APP_NAME} {__version__}", None, enabled=False),
            Item(f"Quit {APP_NAME}", self.quit),
        )
        self.icon = pystray.Icon("kickfarmer", make_icon("grey"), APP_NAME, menu)

        def setup(icon):
            self.on_ui(lambda: setattr(icon, "visible", True))
            if sys.platform == "darwin":  # opening the app again shows the dashboard
                self.on_ui(_mac_accessory)  # again, once the app has finished launching
                self.on_ui(lambda: _mac_on_reopen(self.open_dashboard))
            threading.Thread(target=self._watch_status, name="status", daemon=True).start()
            threading.Thread(target=self._check_updates, name="updates", daemon=True).start()
            if self.engine is not None and not self.engine.api.token:
                self.open_dashboard()  # first run: show the sign-in screen

        self.icon.run(setup=setup)


def _mac_accessory() -> None:
    from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)


def _mac_on_reopen(callback) -> None:
    from Foundation import NSAppleEventManager, NSObject

    class ReopenHandler(NSObject):
        def handleReopen_withReply_(self, _event, _reply):
            callback()
            # reopening makes macOS treat us as a Dock app again; go back to menu-bar only
            from PyObjCTools import AppHelper
            _mac_accessory()
            AppHelper.callLater(1.0, _mac_accessory)

    four = lambda c: int.from_bytes(c, "big")  # noqa: E731
    handler = ReopenHandler.alloc().init()
    _mac_on_reopen.keep = handler  # keep it alive
    NSAppleEventManager.sharedAppleEventManager().setEventHandler_andSelector_forEventClass_andEventID_(
        handler, b"handleReopen:withReply:", four(b"aevt"), four(b"rapp"))


# ---------------------------------------------------------------- entry
def main() -> None:
    from . import store
    from .__main__ import setup_logging
    args = sys.argv[1:]
    port = store.load_settings().get("port", 8787)
    if args[:1] == ["selftest"]:
        window_selftest()
        return
    if args[:1] == ["window"]:
        store.DATA.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=str(store.DATA / "window.log"), level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        run_window(port)
        return
    setup_logging(verbose="-v" in args)
    if already_running(port):  # second launch: just show the dashboard
        if _mac_bundled():
            run_window(port)  # this process was started by macOS, so it may come to the front
        else:
            subprocess.Popen(self_command("window"))
        return
    first_run = not (store.DATA / "app_installed").exists()
    if first_run:
        (store.DATA / "app_installed").write_text(str(time.time()))
        try:
            set_login_item(True)
        except Exception:
            log.exception("Couldn't enable open at login")
    TrayApp().run()


if __name__ == "__main__":
    main()
