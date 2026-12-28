"""The few Xlib calls the session host needs, through ctypes (no extra package)."""

from __future__ import annotations

import ctypes
import ctypes.util
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

_LOCK_MASK = 1 << 1
_XKB_USE_CORE_KBD = 0x0100
_REVERT_TO_POINTER_ROOT = 1
_REVERT_TO_PARENT = 2
_FOCUS_NONE = 0
_FOCUS_POINTER_ROOT = 1
_PROPERTY_NOTIFY = 28
_PROPERTY_CHANGE_MASK = 1 << 22
_PROPERTY_APPEND = 2
_STRING = 31  # the predefined atom XA_STRING
_CLIENT_MESSAGE = 33
_SUBSTRUCTURE_MASKS = (1 << 19) | (1 << 20)  # SubstructureNotify, SubstructureRedirect
_ANY_PROPERTY_TYPE = 0
_STICKY = 0xFFFFFFFF
_FROM_PAGER = 2  # EWMH source indication: the request is the user's, not an application's
FOCUS_WAIT_SECONDS = 0.4


@dataclass(frozen=True)
class WindowFacts:
    """What the window manager publishes about a managed window (EWMH)."""

    window: int
    types: tuple[str, ...] = ()
    states: tuple[str, ...] = ()
    desktop: int | None = None


def focus_target(windows: Sequence[WindowFacts], current_desktop: int | None) -> int | None:
    """The window that should get the focus when no window has it.

    ``windows`` are in stacking order, topmost last.  Panels and minimized
    windows are left alone, windows of other workspaces too.  The desktop
    itself is taken only if there is no other window.
    """
    desktop: int | None = None
    for facts in reversed(windows):
        if "_NET_WM_WINDOW_TYPE_DOCK" in facts.types or "_NET_WM_STATE_HIDDEN" in facts.states:
            continue
        if (
            current_desktop is not None
            and facts.desktop is not None
            and facts.desktop not in (current_desktop, _STICKY)
        ):
            continue
        if "_NET_WM_WINDOW_TYPE_DESKTOP" in facts.types:
            if desktop is None:
                desktop = facts.window
            continue
        return facts.window
    return desktop


class _ClientMessage(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
    ]


class _PropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("atom", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("state", ctypes.c_int),
    ]


class _Event(ctypes.Union):
    # XEvent is padded to 24 longs.
    _fields_ = [
        ("client", _ClientMessage),
        ("property", _PropertyEvent),
        ("pad", ctypes.c_long * 24),
    ]


class _XkbState(ctypes.Structure):
    _fields_ = [
        ("group", ctypes.c_ubyte),
        ("locked_group", ctypes.c_ubyte),
        ("base_group", ctypes.c_ushort),
        ("latched_group", ctypes.c_ushort),
        ("mods", ctypes.c_ubyte),
        ("base_mods", ctypes.c_ubyte),
        ("latched_mods", ctypes.c_ubyte),
        ("locked_mods", ctypes.c_ubyte),
        ("compat_state", ctypes.c_ubyte),
        ("grab_mods", ctypes.c_ubyte),
        ("compat_grab_mods", ctypes.c_ubyte),
        ("lookup_mods", ctypes.c_ubyte),
        ("compat_lookup_mods", ctypes.c_ubyte),
        ("ptr_buttons", ctypes.c_ushort),
    ]


class Display:
    """One private Xlib connection, used only from the GTK main thread."""

    def __init__(self) -> None:
        name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.CDLL(name)
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        lib.XSetInputFocus.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        lib.XResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_uint, ctypes.c_uint]
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XDefaultRootWindow.restype = ctypes.c_ulong
        lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XGetAtomName.restype = ctypes.c_void_p
        lib.XGetAtomName.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
        ]
        lib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.POINTER(_Event),
        ]
        lib.XGetInputFocus.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.XCreateSimpleWindow.restype = ctypes.c_ulong
        lib.XCreateSimpleWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        lib.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
        lib.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.XWindowEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.POINTER(_Event),
        ]
        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(_XkbState)]
        lib.XkbLockModifiers.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        self._lib = lib
        display = lib.XOpenDisplay(None)
        if not display:
            raise OSError("cannot open the X display")
        self._display = ctypes.c_void_p(display)
        self._clock = 0  # a window of this connection that is never shown, for server_time

    def children(self, window: int) -> list[int]:
        root, parent = ctypes.c_ulong(), ctypes.c_ulong()
        items = ctypes.POINTER(ctypes.c_ulong)()
        count = ctypes.c_uint()
        if not self._lib.XQueryTree(self._display, window, root, parent, items, count):
            return []
        result = [items[i] for i in range(count.value)]
        if items:
            self._lib.XFree(items)
        return result

    def focus(self, window: int) -> None:
        self._lib.XSetInputFocus(self._display, window, _REVERT_TO_PARENT, 0)
        self._lib.XFlush(self._display)

    def resize(self, window: int, width: int, height: int) -> None:
        self._lib.XResizeWindow(self._display, window, max(1, width), max(1, height))
        self._lib.XFlush(self._display)

    def caps_lock(self) -> bool:
        state = _XkbState()
        self._lib.XkbGetState(self._display, _XKB_USE_CORE_KBD, ctypes.byref(state))
        return bool(state.locked_mods & _LOCK_MASK)

    def set_caps_lock(self, on: bool) -> None:
        self._lib.XkbLockModifiers(
            self._display, _XKB_USE_CORE_KBD, _LOCK_MASK, _LOCK_MASK if on else 0
        )
        self._lib.XFlush(self._display)

    def _atom(self, name: str) -> int:
        return int(self._lib.XInternAtom(self._display, name.encode("ascii"), 0))

    def _numbers(self, window: int, name: str) -> list[int]:
        """The 32-bit items of a window property; empty if it is not set."""
        kind, form = ctypes.c_ulong(), ctypes.c_int()
        count, rest = ctypes.c_ulong(), ctypes.c_ulong()
        items = ctypes.POINTER(ctypes.c_ulong)()
        status = self._lib.XGetWindowProperty(
            self._display, window, self._atom(name), 0, 4096, 0, _ANY_PROPERTY_TYPE,
            kind, form, count, rest, items,
        )  # fmt: skip
        if status != 0 or not items:
            return []
        # Xlib hands out 32-bit items as C longs and extends their sign.
        result = [int(items[i]) & 0xFFFFFFFF for i in range(count.value)] if form.value == 32 else []
        self._lib.XFree(items)
        return result

    def _names(self, window: int, name: str) -> tuple[str, ...]:
        names = []
        for atom in self._numbers(window, name):
            text = self._lib.XGetAtomName(self._display, atom)
            if text:
                names.append(ctypes.string_at(text).decode("ascii", "replace"))
                self._lib.XFree(text)
        return tuple(names)

    def active_window(self) -> int:
        """The window the window manager names as active; 0 if none is."""
        root = self._lib.XDefaultRootWindow(self._display)
        return (self._numbers(root, "_NET_ACTIVE_WINDOW") or [0])[0]

    def managed_windows(self) -> list[WindowFacts]:
        """The window manager's windows in stacking order, topmost last."""
        root = self._lib.XDefaultRootWindow(self._display)
        result = []
        for window in self._numbers(root, "_NET_CLIENT_LIST_STACKING"):
            desktop = self._numbers(window, "_NET_WM_DESKTOP")
            result.append(
                WindowFacts(
                    window,
                    self._names(window, "_NET_WM_WINDOW_TYPE"),
                    self._names(window, "_NET_WM_STATE"),
                    desktop[0] if desktop else None,
                )
            )
        return result

    def input_focus(self) -> int:
        """The window with the keyboard focus; 0 if none has it, 1 if the pointer decides."""
        focus, revert = ctypes.c_ulong(), ctypes.c_int()
        self._lib.XGetInputFocus(self._display, ctypes.byref(focus), ctypes.byref(revert))
        return int(focus.value)

    def server_time(self) -> int:
        """The X server's current time, which requests about the focus have to carry.

        The server tells its time only in events, so this changes a property of
        a window of its own and reads the time of the event about that.
        """
        if not self._clock:
            root = self._lib.XDefaultRootWindow(self._display)
            self._clock = int(self._lib.XCreateSimpleWindow(self._display, root, -1, -1, 1, 1, 0, 0, 0))
            self._lib.XSelectInput(self._display, self._clock, _PROPERTY_CHANGE_MASK)
        self._lib.XChangeProperty(
            self._display, self._clock, self._atom("_ORCA_REMOTE_TIME"), _STRING, 8,
            _PROPERTY_APPEND, None, 0,
        )  # fmt: skip
        event = _Event()
        self._lib.XWindowEvent(self._display, self._clock, _PROPERTY_CHANGE_MASK, ctypes.byref(event))
        return int(event.property.time)

    def activate(self, window: int, timestamp: int) -> None:
        """Asks the window manager to make the window the active one.

        ``timestamp`` is the server's time of the request.  A window manager
        compares it with the time of the user's last action; without one it
        has to guess and may refuse.
        """
        root = self._lib.XDefaultRootWindow(self._display)
        event = _Event()
        event.client.type = _CLIENT_MESSAGE
        event.client.window = window
        event.client.message_type = self._atom("_NET_ACTIVE_WINDOW")
        event.client.format = 32
        event.client.data[0] = _FROM_PAGER
        event.client.data[1] = timestamp
        self._lib.XSendEvent(self._display, root, 0, _SUBSTRUCTURE_MASKS, ctypes.byref(event))
        self._lib.XSync(self._display, 0)

    def _wait(self, done: Callable[[], bool], seconds: float) -> bool:
        end = time.monotonic() + seconds
        while not done():
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)
        return True

    def hand_over_focus(self, gone: int, wait: float = FOCUS_WAIT_SECONDS) -> str:
        """After the window ``gone`` was closed: the keyboard focus is on the desktop again.

        Returns what it took, for the log of sessions.

        The focus of a session is on xfreerdp's window inside the session
        window, which the window manager does not manage.  When that goes, the
        X server leaves the focus on no window at all, and the window manager
        may not notice: marco then gives it to no other window.  With the focus
        on no window the server discards every key, so the keys of the window
        manager and of the panel do nothing, whatever windows are open.
        """
        self._lib.XSync(self._display, 0)
        root = self._lib.XDefaultRootWindow(self._display)
        # A window manager that still has the closed window would give the focus to it.
        self._wait(lambda: gone not in self._numbers(root, "_NET_CLIENT_LIST"), wait)
        if self.input_focus() != _FOCUS_NONE:
            return "kept"
        # The focus follows the pointer: keys arrive again, the key grabs of the window
        # manager on the root window included.  A window manager takes this change as
        # its cue to give the focus to the window that is next by its own rules, or,
        # when no window can take it, to its own window for that case.
        self._lib.XSetInputFocus(
            self._display, _FOCUS_POINTER_ROOT, _REVERT_TO_POINTER_ROOT, self.server_time()
        )
        self._lib.XSync(self._display, 0)
        if self._wait(lambda: self.input_focus() > _FOCUS_POINTER_ROOT, wait):
            return "window-manager"
        current = self._numbers(root, "_NET_CURRENT_DESKTOP")
        candidates = [facts for facts in self.managed_windows() if facts.window != gone]
        target = focus_target(candidates, current[0] if current else None)
        if target is None:
            return "pointer"
        self.activate(target, self.server_time())
        if self._wait(lambda: self.input_focus() > _FOCUS_POINTER_ROOT, wait):
            return "activated"
        return "pointer"

    def close(self) -> None:
        self._lib.XCloseDisplay(self._display)
