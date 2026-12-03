import os
import sys


def _set_runtime_directory() -> None:
    """Make packaged and desktop-launcher runs resolve bundled resources."""
    if getattr(sys, "frozen", False):
        runtime_dir = os.path.dirname(os.path.abspath(sys.executable))
        if sys.platform == "darwin" and os.path.basename(runtime_dir) == "MacOS":
            contents_dir = os.path.dirname(runtime_dir)
            if os.path.basename(contents_dir) == "Contents":
                runtime_dir = os.path.dirname(contents_dir)
    else:
        runtime_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(runtime_dir)


_set_runtime_directory()

from splash import AppSplashScreen as _SplashScreen  # noqa: E402

_splash = _SplashScreen()
_splash.update_status("init", 5)

if sys.platform == "linux":
    os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")

import webview  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import logging  # noqa: E402
import pystray  # noqa: E402
from PIL import Image  # noqa: E402

_splash.update_status("init", 20)

# Set Windows AppUserModelID so Taskbar displays custom icon instead of Python logo
if sys.platform == 'win32':
    import ctypes
    try:
        app_id = 'CorsiDanilo.WhisperUtility.App'
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass

from config import get_translation as _  # noqa: E402
_splash.update_status("init", 35)

from main import demo as main  # noqa: E402
_splash.update_status("server", 60)

from security_utils import get_gradio_launch_kwargs  # noqa: E402

def get_icon_path(filename: str = "logo.ico") -> str:
    candidates = []
    if hasattr(sys, '_MEIPASS'):
        candidates.append(os.path.join(sys._MEIPASS, filename))
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(script_dir, filename))
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidates.extend([
        os.path.join(exe_dir, filename),
        os.path.join(exe_dir, "_internal", filename),
        os.path.abspath(filename),
    ])
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return candidates[-1]

def apply_window_icon():
    if sys.platform != 'win32':
        return
    import ctypes
    from ctypes import wintypes
    icon_path = get_icon_path()
    if not os.path.exists(icon_path):
        return

    try:
        user32 = ctypes.windll.user32
        pid = os.getpid()
        
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        LR_LOADFROMFILE = 0x0010
        IMAGE_ICON = 1

        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
            ctypes.c_int, ctypes.c_int, wintypes.UINT
        ]
        user32.LoadImageW.restype = wintypes.HANDLE

        user32.SendMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        user32.SendMessageW.restype = wintypes.LPARAM

        h_icon = user32.LoadImageW(0, os.path.abspath(icon_path), IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
        if not h_icon:
            return

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def enum_windows_callback(hwnd, lParam):
            window_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
            if window_pid.value == pid and user32.IsWindowVisible(hwnd):
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, h_icon)
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, h_icon)
            return True

        cb = WNDENUMPROC(enum_windows_callback)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.EnumWindows(cb, 0)
    except Exception:
        pass

def delayed_icon_setter():
    # Retry applying icon as the webview window initializes
    for _attempt in range(8):
        time.sleep(0.5)
        apply_window_icon()

def on_show(icon, item):
    if webview.windows:
        window = webview.windows[0]
        window.show()
        window.restore()

def on_quit(icon, item):
    try:
        icon.stop()
    except Exception:
        pass
    for win in list(webview.windows):
        try:
            win.destroy()
        except Exception:
            pass
    os._exit(0)

def setup_tray():
    icon_name = 'logo.png' if sys.platform == 'linux' else 'logo.ico'
    icon_path = get_icon_path(icon_name)
    if not os.path.exists(icon_path) and icon_name != 'logo.ico':
        icon_path = get_icon_path('logo.ico')
    try:
        image = Image.open(icon_path)
    except Exception:
        image = Image.new('RGB', (64, 64), color='white')

    try:
        menu = pystray.Menu(
            pystray.MenuItem(_('tray_show_hide'), on_show),
            pystray.MenuItem(_('tray_exit'), on_quit)
        )

        icon = pystray.Icon("WhisperApp", image, "Whisper Audio/Video Utility", menu)
        if sys.platform == 'linux':
            try:
                # Share the main thread's GLib MainContext with pywebview's Gtk.Application
                icon.run_detached()
                return
            except NotImplementedError:
                threading.Thread(target=icon.run, daemon=True).start()
                return
        icon.run()
    except Exception as exc:
        logging.warning(f"System tray unavailable on this desktop session: {exc}")

def _ensure_linux_desktop_entry(
    executable: str | None = None,
    icon_path: str | None = None,
    apps_dir: str | None = None,
) -> None:
    """Register a user .desktop entry for frozen Linux runs so Wayland docks resolve the icon."""
    if sys.platform != "linux" or not getattr(sys, "frozen", False):
        return
    exe_path = os.path.abspath(executable or sys.executable)
    target_apps_dir = apps_dir or os.path.expanduser("~/.local/share/applications")
    entry_path = os.path.join(target_apps_dir, "whisper-utility.desktop")

    if os.path.isfile(entry_path):
        try:
            with open(entry_path, encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("Exec="):
                        existing_exec = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if existing_exec and os.path.exists(existing_exec):
                            return
                        break
        except OSError:
            pass

    resolved_icon = icon_path or get_icon_path("logo.png")
    if not os.path.exists(resolved_icon):
        return

    try:
        os.makedirs(target_apps_dir, exist_ok=True)
        install_dir = os.path.dirname(exe_path)
        desktop_entry = (
            "[Desktop Entry]\n"
            "Name=Whisper Utility\n"
            f'Exec="{exe_path}"\n'
            f"Icon={os.path.abspath(resolved_icon)}\n"
            f"Path={install_dir}\n"
            "Type=Application\n"
            "Terminal=false\n"
            "StartupWMClass=whisper-utility\n"
            "Categories=AudioVideo;Utility;\n"
        )
        with open(entry_path, "w", encoding="utf-8") as fh:
            fh.write(desktop_entry)
        os.chmod(entry_path, 0o755)
    except OSError:
        pass


from ui import custom_css  # noqa: E402

if sys.platform == 'linux':
    try:
        from gi.repository import GLib
        GLib.set_prgname("whisper-utility")
        GLib.set_application_name("Whisper Utility")
    except Exception:
        pass
    _ensure_linux_desktop_entry()

_splash.update_status("server", 75)
main.launch(css=custom_css, **get_gradio_launch_kwargs(prevent_thread_lock=True))

if sys.platform == 'linux':
    setup_tray()
else:
    tray_thread = threading.Thread(target=setup_tray, daemon=True)
    tray_thread.start()

if sys.platform == 'win32':
    icon_thread = threading.Thread(target=delayed_icon_setter, daemon=True)
    icon_thread.start()

_splash.update_status("ui", 92)
_splash.close()

window = webview.create_window("🎙️ Whisper Audio/Video Transcription App", main.local_url, width=1280, height=1280)
start_kwargs = {}
if sys.platform == 'linux':
    linux_icon = get_icon_path('logo.png')
    if os.path.exists(linux_icon):
        start_kwargs['icon'] = linux_icon
webview.start(**start_kwargs)
