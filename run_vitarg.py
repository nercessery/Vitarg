"""PyInstaller entry point for Vitarg."""
import os
import sys
import tempfile
import traceback
from pathlib import Path

if __name__ == "__main__":
    # On Linux Wayland sessions where XWayland (DISPLAY) is available, prefer xcb (with
    # wayland fallback) so frameless floating overlays (Wheel/DropTarget) and X11 pointer
    # queries work reliably. Never override an explicit QT_QPA_PLATFORM or --selftest.
    if (
        sys.platform.startswith("linux")
        and "--selftest" not in sys.argv
        and "QT_QPA_PLATFORM" not in os.environ
        and os.environ.get("WAYLAND_DISPLAY")
        and os.environ.get("DISPLAY")
    ):
        os.environ["QT_QPA_PLATFORM"] = "xcb;wayland"

    try:
        from vitarg.app import main
        sys.exit(main())
    except Exception:
        if "--selftest" in sys.argv:
            rep = Path(tempfile.gettempdir()) / "vitarg-selftest.txt"
            rep.write_text(f"STARTUP CRASH:\n{traceback.format_exc()}", encoding="utf-8")
            sys.exit(5)
        raise
