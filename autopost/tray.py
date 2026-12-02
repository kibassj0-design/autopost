"""The icon next to the clock on Windows (inside the "show hidden icons" arrow).

The tool runs in the background: clicking the icon opens its window, closing the window
leaves it running there, and "إغلاق autopost" in the icon's menu stops it.
"Start with Windows" puts a small launcher in the user's Startup folder, so the tool
starts hidden (icon only, no window) every time the computer is switched on.
"""
import logging
import os
import subprocess
from pathlib import Path

from . import config

log = logging.getLogger("autopost.tray")
STARTUP_NAME = "autopost.vbs"
_icon = None


def available():
    if os.name != "nt":
        return False
    try:
        import pystray  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except Exception as e:
        log.info("No icon next to the clock (%s); the tool runs in this window", e)
        return False


# ---- start with Windows

def _startup_dir():
    return Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"


def autostart_on():
    return (_startup_dir() / STARTUP_NAME).is_file()


def set_autostart(on):
    """Add or remove the launcher in the Startup folder. It starts autopost.vbs from the
    program folder, which runs start.bat with no window (updates keep working)."""
    path = _startup_dir() / STARTUP_NAME
    if not on:
        path.unlink(missing_ok=True)
        return False
    launcher = config.ROOT / "autopost.vbs"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = ("' autopost: start in the background when Windows starts (icon next to the clock).\r\n"
            "' Delete this file, or untick 'start with Windows' in the icon's menu, to stop it.\r\n"
            f'CreateObject("WScript.Shell").Run "wscript //nologo ""{launcher}"" /quiet", 0, False\r\n')
    # VBScript reads the file in the computer's own code page, so the path is kept as is
    # in UTF-16 (which wscript reads when the file starts with a BOM).
    path.write_text(text, encoding="utf-16")
    return True


def ensure_autostart(cfg):
    """On by default; the user's choice in the menu is kept in config.json."""
    want = cfg.get("tray", {}).get("autostart", True)
    try:
        if want or autostart_on():
            set_autostart(want)  # also refreshes the path if the folder moved
    except OSError as e:
        log.warning("Could not set 'start with Windows': %s", e)


# ---- the icon

def _image():
    from PIL import Image, ImageDraw
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=(124, 77, 255, 255))
    d.polygon([(24, 17), (24, 47), (48, 32)], fill=(255, 255, 255, 255))  # a play sign
    return img


def _ask(text, title="autopost"):
    """A Yes/No box (Windows). True for Yes."""
    import ctypes
    MB_YESNO, MB_ICONQUESTION, MB_TOPMOST, IDYES = 0x4, 0x20, 0x40000, 6
    return ctypes.windll.user32.MessageBoxW(None, text, title,
                                            MB_YESNO | MB_ICONQUESTION | MB_TOPMOST) == IDYES


def stop():
    """Remove the icon (before an update restarts the tool), so no dead icon is left."""
    if _icon is not None:
        try:
            _icon.stop()
        except Exception:
            pass


def run(cfg, open_window, is_busy, on_quit):
    """Show the icon and block until the user closes the tool from its menu."""
    global _icon
    import pystray
    ensure_autostart(cfg)

    def open_(icon, item=None):
        open_window()

    def toggle(icon, item):
        on = not autostart_on()
        try:
            set_autostart(on)
            config.save_config(cfg, {"tray": {"autostart": on}})
        except OSError as e:
            log.warning("Could not change 'start with Windows': %s", e)

    def quit_(icon, item):
        if is_busy() and not _ask("autopost يرفع منشورا أو يقطّع فيديو الآن.\n"
                                  "إذا أغلقته يتوقف هذا الشغل. تغلقه؟"):
            return
        icon.stop()
        on_quit()

    menu = pystray.Menu(
        pystray.MenuItem("فتح autopost", open_, default=True),
        pystray.MenuItem("تشغيل مع ويندوز", toggle, checked=lambda item: autostart_on()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("إغلاق autopost", quit_),
    )
    _icon = pystray.Icon("autopost", _image(), "autopost — يشتغل بالخلفية", menu)

    def ready(icon):
        icon.visible = True
        if not cfg.get("tray", {}).get("told"):
            try:
                icon.notify("صار هنا جنب الساعة. اضغطه حتى تفتحه، ولما تسكّر النافذة "
                            "يبقى يشتغل وينشر بالخلفية.", "autopost")
                config.save_config(cfg, {"tray": {"told": True}})
            except Exception:
                pass

    _icon.run(setup=ready)
