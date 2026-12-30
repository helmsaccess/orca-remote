"""GTK 3 window that lists, edits and starts remote connections."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable
from typing import Any

from .connections import (
    DEFAULT_PORT,
    Connection,
    InputError,
    Passwords,
    fetch_fingerprint,
    load,
    save,
    session_problem,
    start_session,
    validate,
    validate_all,
    with_resolvable_host,
)
from .session_errors import MESSAGES

Translate = Callable[[str], str]


def _identity(text: str) -> str:
    return text


class ConnectionList:
    def __init__(
        self, translate: Translate = _identity, started: Callable[[str], None] | None = None
    ) -> None:
        self._started = started
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, GLib, Gtk  # type: ignore[import-untyped]

        self._Gtk: Any = Gtk
        self._GLib: Any = GLib
        self._ = translate
        self._passwords = Passwords()
        self._items: list[Connection] = load()
        self._checking = False
        self.window = Gtk.Window(title=self._("Remote connections"))
        self.window.set_default_size(560, 360)
        self.window.connect("key-press-event", self._on_key)
        self._escape = Gdk.KEY_Escape
        self._delete_keys = (Gdk.KEY_Delete, Gdk.KEY_KP_Delete)

        self._store = Gtk.ListStore(str, str, str)
        self._view = Gtk.TreeView(model=self._store)
        self._view.get_accessible().set_name(self._("Connections"))
        for index, title in enumerate((self._("Name"), self._("Computer"), self._("User"))):
            column = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index)
            column.set_resizable(True)
            self._view.append_column(column)
        self._view.connect("row-activated", lambda *_args: self._connect())
        self._view.connect("key-press-event", self._on_table_key)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self._view)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        # Buttons that act on the selected connection are unavailable without one, so a
        # screen reader reports them as such instead of the press doing nothing.
        self._needs_selection: list[Any] = []
        for label, handler, needs_selection in (
            (self._("_Connect"), self._connect, True),
            (self._("_Add"), self._add, False),
            (self._("_Edit"), self._edit, True),
            (self._("_Delete"), self._delete, True),
            (self._("C_lose"), self.window.destroy, False),
        ):
            button = Gtk.Button.new_with_mnemonic(label)
            button.connect("clicked", lambda _b, h=handler: h())
            buttons.pack_start(button, False, False, 0)
            if needs_selection:
                self._needs_selection.append(button)
        self._view.get_selection().connect("changed", lambda _s: self._update_buttons())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(8)
        box.pack_start(scroll, True, True, 0)
        box.pack_start(buttons, False, False, 0)
        self.window.add(box)
        self._refill(select=0)

    def present(self) -> None:
        self.window.show_all()
        self._view.grab_focus()
        # Opened from an Orca command, not from an input event of this window: the
        # window manager gives it the focus only with a timestamp.  It has to be the X
        # server's time; a later one marks the window as used in the future, and the
        # window manager then keeps its own dialogs from becoming active.
        self.window.present_with_time(self._server_time())

    def _server_time(self) -> int:
        try:
            import gi

            gi.require_version("GdkX11", "3.0")
            from gi.repository import GdkX11
        except (ImportError, ValueError):
            return 0
        window = self.window.get_window()
        if not isinstance(window, GdkX11.X11Window):
            return 0
        return int(GdkX11.x11_get_server_time(window))

    def _on_key(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self._escape:
            self.window.destroy()
            return True
        return False

    def _on_table_key(self, _widget: Any, event: Any) -> bool:
        if event.keyval in self._delete_keys and self._selected() is not None:
            self._delete()
            return True
        return False

    def _refill(self, select: int | None = None) -> None:
        self._store.clear()
        for item in self._items:
            default = item.port == DEFAULT_PORT
            where = item.host if default else f"{item.host}:{item.port}"
            self._store.append([item.name, where, item.user])
        if self._items and select is not None:
            self._view.set_cursor(min(select, len(self._items) - 1))
        self._update_buttons()

    def _update_buttons(self) -> None:
        selected = self._selected() is not None
        for button in self._needs_selection:
            button.set_sensitive(selected)

    def _selected(self) -> int | None:
        model, rows = self._view.get_selection().get_selected_rows()
        del model
        return int(rows[0].get_indices()[0]) if rows else None

    def _message(
        self, parent: Any, kind: Any, text: str, buttons: Any | None = None, secondary: str = ""
    ) -> Any:
        Gtk = self._Gtk
        # The detail is part of the one message text: Orca reads only the primary text
        # of a message dialog when it appears, and a fingerprint must be heard to be compared.
        dialog = Gtk.MessageDialog(
            transient_for=parent,
            modal=True,
            message_type=kind,
            buttons=buttons if buttons is not None else Gtk.ButtonsType.CLOSE,
            text=f"{text}\n{secondary}" if secondary else text,
        )
        response = dialog.run()
        dialog.destroy()
        return response

    def _error(self, parent: Any, text: str) -> None:
        self._message(parent, self._Gtk.MessageType.ERROR, text)

    def _confirm(self, parent: Any, text: str, secondary: str = "") -> bool:
        Gtk = self._Gtk
        response = self._message(
            parent, Gtk.MessageType.QUESTION, text, Gtk.ButtonsType.YES_NO, secondary
        )
        return bool(response == Gtk.ResponseType.YES)

    def _add(self) -> None:
        self._edit_dialog(None, lambda result, parent: self._replace(None, result, parent))

    def _edit(self) -> None:
        index = self._selected()
        if index is None:
            return
        current = self._items[index]
        self._edit_dialog(current, lambda result, parent: self._replace(current, result, parent))

    def _delete(self) -> None:
        index = self._selected()
        if index is None:
            return
        item = self._items[index]
        if not self._confirm(self.window, self._("Delete the connection \"%s\"?") % item.name):
            return
        items = [other for other in self._items if other is not item]
        if self._persist(items, self.window, index):
            self._passwords.clear(item.name)

    def _replace(self, current: Connection | None, result: Connection, parent: Any) -> bool:
        """Store ``result`` in place of ``current`` (or as a new entry); False if that failed."""
        if current is None:
            return self._persist([*self._items, result], parent, len(self._items))
        items = [result if other is current else other for other in self._items]
        return self._persist(items, parent, self._items.index(current))

    def _persist(self, items: list[Connection], parent: Any, select: int) -> bool:
        """Save ``items``; the list shown changes only when they are stored."""
        try:
            save(items)
        except InputError as error:
            self._error(parent, error.message(self._))
            return False
        except OSError:
            self._error(parent, self._("The connections could not be saved."))
            return False
        self._items = items
        self._refill(select)
        return True

    def _connect(self) -> None:
        index = self._selected()
        if index is None:
            return
        item = self._items[index]
        if not item.fingerprint:
            self._error(
                self.window,
                self._("The certificate of this computer is not confirmed yet. "
                       "Choose Edit, then Check certificate."),
            )
            return
        problem = session_problem()
        if problem is not None:
            self._error(self.window, self._(MESSAGES[problem]))
            return
        password = self._passwords.lookup(item.name)
        if password is None:
            password = self._ask_password(item)
            if password is None:
                return
        if self._started is not None:
            self._started(item.name)
        try:
            start_session(item, password)
        except InputError as error:
            self._error(self.window, error.message(self._))
            return
        except OSError:
            self._error(self.window, self._("The remote session could not be started."))
            return
        self.window.destroy()

    def _ask_password(self, item: Connection) -> str | None:
        Gtk = self._Gtk
        dialog = Gtk.Dialog(title=self._("Password"), transient_for=self.window, modal=True)
        dialog.add_button(self._("_Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(self._("_OK"), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        label = Gtk.Label.new_with_mnemonic(self._("_Password for %s") % item.name)
        entry = Gtk.Entry(visibility=False, activates_default=True)
        label.set_mnemonic_widget(entry)
        area = dialog.get_content_area()
        area.set_border_width(8)
        area.set_spacing(6)
        area.pack_start(label, False, False, 0)
        area.pack_start(entry, False, False, 0)
        dialog.show_all()
        entry.grab_focus()
        response = dialog.run()
        text = str(entry.get_text())
        dialog.destroy()
        return text if response == Gtk.ResponseType.OK else None

    def _edit_dialog(
        self, current: Connection | None, apply: Callable[[Connection, Any], bool]
    ) -> None:
        """Run the dialog; ``apply`` gets the confirmed connection and the dialog while that is
        still open, so the list is up to date when the focus returns to it.  It returns False
        when the connection could not be stored; the dialog then stays open."""
        Gtk = self._Gtk
        _ = self._
        dialog = Gtk.Dialog(
            title=_("Edit connection") if current else _("Add connection"),
            transient_for=self.window,
            modal=True,
        )
        dialog.add_button(_("_Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("_OK"), Gtk.ResponseType.OK)
        grid = Gtk.Grid(column_spacing=8, row_spacing=6, border_width=8)
        dialog.get_content_area().pack_start(grid, True, True, 0)
        row = 0

        def field(label: str, widget: Any) -> Any:
            nonlocal row
            caption = Gtk.Label.new_with_mnemonic(label)
            caption.set_xalign(0.0)
            caption.set_mnemonic_widget(widget)
            widget.set_hexpand(True)
            if isinstance(widget, Gtk.Entry):
                # Enter in any field confirms the dialog, as in other GTK dialogs.
                widget.set_activates_default(True)
            grid.attach(caption, 0, row, 1, 1)
            grid.attach(widget, 1, row, 1, 1)
            row += 1
            return widget

        base = current or Connection(name="", host="")
        name = field(_("_Name"), Gtk.Entry(text=base.name))
        host = field(_("Co_mputer"), Gtk.Entry(text=base.host))
        port = field(_("_Port"), Gtk.SpinButton.new_with_range(1, 65535, 1))
        port.set_value(base.port)
        user = field(_("_User"), Gtk.Entry(text=base.user))
        domain = field(_("_Domain"), Gtk.Entry(text=base.domain))
        windowed = Gtk.CheckButton.new_with_mnemonic(_("_Start in a window"))
        windowed.set_active(base.windowed)
        grid.attach(windowed, 1, row, 1, 1)
        row += 1
        password = field(_("Pass_word"), Gtk.Entry(visibility=False))
        remember = Gtk.CheckButton.new_with_mnemonic(_("_Remember password"))
        remember.set_sensitive(self._passwords.available)
        if current is not None and self._passwords.lookup(current.name) is not None:
            remember.set_active(self._passwords.available)
        grid.attach(remember, 1, row, 1, 1)
        row += 1
        fingerprint = field(_("Certificate _fingerprint"), Gtk.Entry(text=base.fingerprint))
        fingerprint.set_editable(False)
        check = Gtk.Button.new_with_mnemonic(_("Check cer_tificate"))
        grid.attach(check, 1, row, 1, 1)

        def collect(print_: str) -> Connection:
            return Connection(
                name=name.get_text().strip(),
                host=host.get_text().strip(),
                port=int(port.get_value()),
                user=user.get_text().strip(),
                domain=domain.get_text().strip(),
                fingerprint=print_,
                windowed=windowed.get_active(),
            )

        fields = {
            "name": name,
            "host": host,
            "port": port,
            "user": user,
            "domain": domain,
            "fingerprint": check,
        }

        def show_input_error(error: InputError) -> None:
            self._error(dialog, error.message(_))
            fields.get(error.field, name).grab_focus()

        def on_check(_button: Any) -> None:
            if self._checking:
                return
            try:
                candidate = collect("")
                validate(candidate)
            except InputError as error:
                show_input_error(error)
                return
            self._checking = True
            check.set_sensitive(False)

            def work() -> None:
                try:
                    found: str | None = fetch_fingerprint(
                        with_resolvable_host(candidate).host, candidate.port
                    )
                    problem = ""
                except InputError as error:
                    found, problem = None, error.message(_)
                self._GLib.idle_add(done, found, problem)

            def done(found: str | None, problem: str) -> bool:
                self._checking = False
                check.set_sensitive(True)
                if found is None:
                    self._error(dialog, problem)
                    check.grab_focus()
                elif self._confirm(
                    dialog,
                    _("Accept this certificate fingerprint for %s?") % candidate.host,
                    found,
                ):
                    fingerprint.set_text(found)
                    # Focus the filled field so that the accepted value is presented.
                    fingerprint.grab_focus()
                else:
                    check.grab_focus()
                return False

            threading.Thread(target=work, daemon=True).start()

        check.connect("clicked", on_check)
        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.show_all()
        name.grab_focus()
        while True:
            response = dialog.run()
            if response != Gtk.ResponseType.OK:
                break
            candidate = collect(fingerprint.get_text())
            try:
                validate_all(
                    [candidate if other is current else other for other in self._items]
                    + ([candidate] if current is None else [])
                )
            except InputError as error:
                show_input_error(error)
                continue
            if current is not None and (current.host, current.port) != (
                candidate.host,
                candidate.port,
            ):
                candidate = dataclasses.replace(candidate, fingerprint="")
            if not apply(candidate, dialog):
                continue
            try:
                self._save_password(
                    current, candidate, password.get_text(), remember.get_active()
                )
            except InputError as error:
                self._error(dialog, error.message(_))
            break
        dialog.destroy()

    def _save_password(
        self, current: Connection | None, new: Connection, text: str, remember: bool
    ) -> None:
        if not self._passwords.available:
            return
        if current is not None and current.name != new.name:
            old = self._passwords.lookup(current.name)
            self._passwords.clear(current.name)
            if text == "" and remember and old is not None:
                text = old
        if not remember:
            self._passwords.clear(new.name)
        elif text:
            self._passwords.store(new.name, text)


_open: list[ConnectionList] = []


def show(translate: Translate = _identity, started: Callable[[str], None] | None = None) -> None:
    """Open the list of connections, or bring the open one to the front.

    The caller's GTK main loop runs it.  ``started`` is called with the connection's
    name just before its session host starts.
    """
    if not _open:
        connections = ConnectionList(translate, started)
        connections.window.connect("destroy", lambda *_args: _open.clear())
        _open.append(connections)
    _open[0].present()
