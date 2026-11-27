#!/usr/bin/env python3
"""Minimal Windows tray icon built on ctypes (no third-party packages).

Tkinter has no tray support, so this talks to the shell directly:

* a hidden, message-only window receives the icon's mouse messages;
* a popup menu is built with ``CreatePopupMenu`` and shown on right click;
* the icon is removed when the program exits.

The hidden window is created on the Tk thread, and Tk's main loop dispatches the
thread's window messages, so callbacks arrive without a second message pump.

Everything degrades quietly: ``available()`` returns False on a platform or
shell where the icon cannot be added, and callers fall back to a plain window.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading

IS_WINDOWS = os.name == "nt"

WM_APP = 0x8000
WM_TRAY = WM_APP + 1

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_DESTROY = 0x0002

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

IDI_APPLICATION = 32512
HWND_MESSAGE = -3


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256),
        ("uVersion", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wt.HICON),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM
)


class TrayIcon:
    """A tray icon with a small menu.

    ``on_show``        left click or the first menu item
    ``on_start_all``   menu item, optional
    ``on_stop_all``    menu item, optional
    ``on_exit``        menu item, always the last entry
    """

    _class_registered = False
    _class_atom: int | None = None
    _lock = threading.Lock()

    def __init__(
        self,
        tooltip: str,
        on_show,
        on_exit,
        on_start_all=None,
        on_stop_all=None,
    ):
        self.tooltip = tooltip[:127]
        self.on_show = on_show
        self.on_exit = on_exit
        self.on_start_all = on_start_all
        self.on_stop_all = on_stop_all

        self._hwnd = None
        self._icon = None
        self._added = False
        self._wndproc = None  # keep a reference so ctypes never collects it
        self.user32 = ctypes.windll.user32
        self.shell32 = ctypes.windll.shell32
        self.kernel32 = ctypes.windll.kernel32
        self._setup_prototypes()

    def _setup_prototypes(self) -> None:
        """Declare the prototypes that matter.

        Without them ctypes assumes 32-bit ``int`` arguments, and the 64-bit
        LPARAM of every window message overflows.
        """
        u, s, k = self.user32, self.shell32, self.kernel32
        u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.DefWindowProcW.restype = ctypes.c_ssize_t

        u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        u.RegisterClassExW.restype = wt.ATOM

        u.CreateWindowExW.argtypes = [
            wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
        ]
        u.CreateWindowExW.restype = wt.HWND

        u.DestroyWindow.argtypes = [wt.HWND]
        u.LoadIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
        u.LoadIconW.restype = wt.HICON

        u.CreatePopupMenu.restype = wt.HMENU
        u.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
        u.AppendMenuW.restype = wt.BOOL
        u.TrackPopupMenu.argtypes = [
            wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wt.HWND, wt.LPVOID,
        ]
        u.TrackPopupMenu.restype = ctypes.c_int
        u.DestroyMenu.argtypes = [wt.HMENU]
        u.SetForegroundWindow.argtypes = [wt.HWND]
        u.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]

        s.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        s.Shell_NotifyIconW.restype = wt.BOOL

        k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        k.GetModuleHandleW.restype = wt.HINSTANCE

    # -- public API ----------------------------------------------------
    @staticmethod
    def available() -> bool:
        return IS_WINDOWS

    def add(self) -> bool:
        if not IS_WINDOWS:
            return False
        try:
            if not self._create_window():
                return False
            self._icon = self.user32.LoadIconW(None, ctypes.c_wchar_p(IDI_APPLICATION))
            data = NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            data.hWnd = self._hwnd
            data.uID = 1
            data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            data.uCallbackMessage = WM_TRAY
            data.hIcon = self._icon
            data.szTip = self.tooltip
            if not self.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)):
                return False
            self._added = True
            return True
        except Exception:  # noqa: BLE001 - a missing tray must not kill the app
            return False

    def remove(self) -> None:
        if not self._added:
            return
        try:
            data = NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            data.hWnd = self._hwnd
            data.uID = 1
            self.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))
        except Exception:  # noqa: BLE001
            pass
        self._added = False
        try:
            if self._hwnd:
                self.user32.DestroyWindow(self._hwnd)
                self._hwnd = None
        except Exception:  # noqa: BLE001
            pass

    def notify(self, title: str, message: str) -> None:
        """Show a balloon tip (silently ignored when unsupported)."""
        if not self._added:
            return
        try:
            NIF_INFO = 0x00000010
            data = NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            data.hWnd = self._hwnd
            data.uID = 1
            data.uFlags = NIF_INFO
            data.szInfoTitle = title[:63]
            data.szInfo = message[:255]
            data.dwInfoFlags = 0x00000001  # NIIF_INFO
            self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))
        except Exception:  # noqa: BLE001
            pass

    # -- internals -----------------------------------------------------
    def _create_window(self) -> bool:
        with TrayIcon._lock:
            if not TrayIcon._class_registered:
                self._wndproc = WNDPROC(self._handle_message)
                wc = WNDCLASSEXW()
                wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
                wc.lpfnWndProc = ctypes.cast(self._wndproc, ctypes.c_void_p)
                wc.hInstance = self.kernel32.GetModuleHandleW(None)
                wc.lpszClassName = "McpRelayTrayWindow"
                atom = self.user32.RegisterClassExW(ctypes.byref(wc))
                if not atom:
                    return False
                TrayIcon._class_atom = atom
                TrayIcon._class_registered = True
            self._hwnd = self.user32.CreateWindowExW(
                0,
                "McpRelayTrayWindow",
                "McpRelayTrayWindow",
                0,
                0,
                0,
                0,
                0,
                wt.HWND(HWND_MESSAGE),
                None,
                self.kernel32.GetModuleHandleW(None),
                None,
            )
            return bool(self._hwnd)

    def _handle_message(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            event = lparam & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._invoke(self.on_show)
                return 0
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_menu()
                return 0
        elif msg == WM_DESTROY:
            return 0
        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _invoke(self, callback) -> None:
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001
            pass

    def _show_menu(self) -> None:
        try:
            menu = self.user32.CreatePopupMenu()
            items = [("显示主窗口", self.on_show)]
            if self.on_start_all:
                items.append(("启动全部中继", self.on_start_all))
            if self.on_stop_all:
                items.append(("停止全部中继", self.on_stop_all))
            items.append(("-", None))
            items.append(("退出", self.on_exit))

            index = 0
            mapping = {}
            for label, callback in items:
                if label == "-":
                    self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                    continue
                index += 1
                mapping[index] = callback
                self.user32.AppendMenuW(menu, MF_STRING, index, label)

            point = wt.POINT()
            self.user32.GetCursorPos(ctypes.byref(point))
            # Without the foreground call the menu refuses to close on click-away.
            self.user32.SetForegroundWindow(self._hwnd)
            choice = self.user32.TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                point.x,
                point.y,
                0,
                self._hwnd,
                None,
            )
            self.user32.DestroyMenu(menu)
            callback = mapping.get(choice)
            if callback:
                self._invoke(callback)
        except Exception:  # noqa: BLE001
            pass
