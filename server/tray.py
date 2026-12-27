"""Reel Watcher tray app: runs the receiver with no console window and shows its status.

Start it without any window:
    venv\\Scripts\\pythonw.exe tray.py

Icon colours: grey = idle, blue = opening the reel, red = capturing, amber = processing, green = ready, dark red = error.
Right-click the icon for the menu (open status, captures folder, log, start with Windows, quit).
"""
import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from common import CURRENT, DATA, HOST, PORT, read_status

LOG_FILE = DATA / "receiver.log"

# pythonw.exe has no console, so stdout/stderr are None. Send them to the log instead.
if sys.stderr is None or sys.stdout is None:
    DATA.mkdir(parents=True, exist_ok=True)
    _log = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

import receiver  # noqa: E402  (imported after the stream redirect so its logging is captured)
import remote  # noqa: E402

try:
    import pystray
    from PIL import Image, ImageDraw
except Exception as e:  # noqa: BLE001  (no tray support: fall back to a plain hidden receiver)
    pystray = None
    print(f"Tray icon unavailable ({e}); running receiver without it", file=sys.stderr)

STATES = {
    "idle": ((128, 128, 128), "Idle: waiting for a capture"),
    "queued": ((40, 110, 210), "Waiting for Chrome to pick up the reel..."),
    "opening": ((40, 110, 210), "Opening the reel in Chrome..."),
    "capturing": ((220, 50, 50), "Capturing a reel..."),
    "processing": ((235, 160, 20), "Processing (frames + transcript)..."),
    "ready": ((40, 160, 70), "Ready: ask Claude to get_latest_reel"),
    "error": ((150, 20, 20), "Error: last capture failed"),
}

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "ReelWatcher"


def make_icon(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=color + (255,))
    d.polygon([(25, 18), (25, 46), (47, 32)], fill=(255, 255, 255, 255))
    return img


def launch_command() -> str:
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return f'"{pythonw if pythonw.exists() else exe}" "{Path(__file__).resolve()}"'


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_NAME)
            return True
    except OSError:
        return False


def set_autostart(enabled: bool):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass


def copy_to_clipboard(text: str) -> bool:
    if os.name != "nt":
        return False
    subprocess.run(["clip"], input=text.encode("ascii", "ignore"), creationflags=subprocess.CREATE_NO_WINDOW)
    return True


def open_path(path: Path):
    path.mkdir(parents=True, exist_ok=True) if path.suffix == "" else path.touch(exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", str(path)])


class TrayApp:
    def __init__(self, httpd, remote_server=None):
        self.httpd = httpd
        self.remote = remote_server
        self.running = True
        self.status = "idle"
        self.icon = pystray.Icon(
            "reel-watcher",
            make_icon(STATES["idle"][0]),
            "Reel Watcher",
            menu=self._menu(),
        )

    def _menu(self):
        Item = pystray.MenuItem
        items = [
            Item(lambda _: STATES.get(self.status, STATES["idle"])[1], None, enabled=False),
            pystray.Menu.SEPARATOR,
            Item("Open status page", lambda: webbrowser.open(f"http://{HOST}:{PORT}/status")),
            Item("Open captures folder", lambda: open_path(CURRENT)),
            Item("Open log", lambda: open_path(LOG_FILE)),
        ]
        if os.name == "nt":
            items.append(Item("Start with Windows", self._toggle_autostart,
                              checked=lambda _: autostart_enabled()))
        items += [
            pystray.Menu.SEPARATOR,
            Item("Remote access (phone / web)", self._toggle_remote, checked=lambda _: self.remote.running),
            Item("Copy connector URL", self._copy_connector_url),
            Item("Copy sign-in passcode", self._copy_passcode),
        ]
        items += [pystray.Menu.SEPARATOR, Item("Quit", self._quit)]
        return pystray.Menu(*items)

    def _toggle_autostart(self):
        set_autostart(not autostart_enabled())

    def _toggle_remote(self):
        if self.remote.running:
            self.remote.stop()
            remote.save_remote_settings(enabled=False)
        else:
            remote.save_remote_settings(enabled=True)
            self.remote.start()
        self.icon.update_menu()

    def _copy_connector_url(self):
        url = remote.connector_url()
        if not url:
            self._notify("No public address yet. Run 'remote.py setup' (see README).")
        elif copy_to_clipboard(url):
            self._notify("Connector URL copied.")

    def _copy_passcode(self):
        if copy_to_clipboard(remote.ensure_passcode()):
            self._notify("Sign-in passcode copied. Keep it private.")

    def _quit(self):
        self.running = False
        if self.remote.running:
            self.remote.stop()
        self.httpd.shutdown()
        self.icon.stop()

    def _notify(self, message):
        try:
            self.icon.notify(message, "Reel Watcher")
        except Exception:  # noqa: BLE001  (notifications are optional)
            pass

    def _watch(self):
        while self.running:
            try:
                self._refresh()
            except Exception as e:  # noqa: BLE001  (never let the watcher die silently)
                print(f"tray update failed: {e}", file=sys.stderr)
            time.sleep(1)

    def _refresh(self):
        st = read_status()
        status = st.get("status", "idle")
        if status == self.status:
            return
        previous, self.status = self.status, status
        color, text = STATES.get(status, STATES["idle"])
        self.icon.icon = make_icon(color)
        self.icon.title = f"Reel Watcher: {text}"
        try:
            self.icon.update_menu()
        except Exception:  # noqa: BLE001  (some backends can't refresh menus; harmless)
            pass
        if status == "ready" and previous in ("capturing", "processing"):
            self._notify("Reel is ready. Ask Claude to look at it.")
        elif status == "error":
            self._notify(st.get("error") or "Capture failed")

    def run(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()
        self.icon.run()


def main():
    httpd = receiver.create_server()
    if httpd is None:
        return  # another receiver (probably another tray icon) is already running
    remote_server = remote.RemoteServer()
    if remote.remote_settings()["enabled"]:
        try:
            remote_server.start()
        except Exception as e:  # noqa: BLE001  (remote access is optional; never block the receiver)
            print(f"Remote access failed to start: {e}", file=sys.stderr)
    if pystray is None:
        httpd.serve_forever()
    else:
        TrayApp(httpd, remote_server).run()


if __name__ == "__main__":
    main()