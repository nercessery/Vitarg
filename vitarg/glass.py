"""Real frosted-glass: asks Windows DWM to blur whatever is behind the window (clipped to a rounded/round shape)."""
import sys

_gdi = None
_dwm = None
_DWM_BLURBEHIND = None
_HWND = None

if sys.platform == "win32":
    try:
        import ctypes
        from ctypes import wintypes

        class DWM_BLURBEHIND(ctypes.Structure):
            _fields_ = [("dwFlags", wintypes.DWORD), ("fEnable", wintypes.BOOL),
                        ("hRgnBlur", wintypes.HRGN), ("fTransitionOnMaximized", wintypes.BOOL)]

        _gdi = ctypes.windll.gdi32
        _gdi.CreateEllipticRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        _gdi.CreateEllipticRgn.restype = wintypes.HRGN
        _gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        _gdi.CreateRoundRectRgn.restype = wintypes.HRGN
        _gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        _gdi.DeleteObject.restype = wintypes.BOOL

        _dwm = ctypes.windll.dwmapi
        _dwm.DwmEnableBlurBehindWindow.argtypes = [wintypes.HWND, ctypes.POINTER(DWM_BLURBEHIND)]
        _dwm.DwmEnableBlurBehindWindow.restype = ctypes.c_long
        _DWM_BLURBEHIND = DWM_BLURBEHIND
        _HWND = wintypes.HWND
    except Exception:
        _gdi = None
        _dwm = None


def apply(widget, shape: str = "round", radius: float = 26.0, inset: float = 0.0) -> None:
    if sys.platform != "win32" or _gdi is None or _dwm is None:
        return
    try:
        import ctypes
        dpr = widget.devicePixelRatioF()
        w, h = int(widget.width() * dpr), int(widget.height() * dpr)
        if w <= 0 or h <= 0:
            return
        i = int(inset * dpr)
        if shape == "ellipse":
            rgn = _gdi.CreateEllipticRgn(i, i, w - i, h - i)
        else:
            r = int(radius * dpr * 2)
            rgn = _gdi.CreateRoundRectRgn(0, 0, w + 1, h + 1, r, r)
        if not rgn:
            return
        try:
            bb = _DWM_BLURBEHIND(0x1 | 0x2, True, rgn, False)     # DWM_BB_ENABLE | DWM_BB_BLURREGION
            _dwm.DwmEnableBlurBehindWindow(_HWND(int(widget.winId())), ctypes.byref(bb))
        finally:
            _gdi.DeleteObject(rgn)
    except Exception:
        pass            # no blur available: the translucent painting still works
