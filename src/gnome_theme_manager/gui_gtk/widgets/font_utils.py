# SPDX-License-Identifier: GPL-3.0-or-later

"""Utilities for handling GTK font dialogs and buttons safely."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import GLib, Gtk, Pango


def _glib_gio_log_filter(
    domain: str,
    level: GLib.LogLevelFlags,
    message: str,
    user_data: Any = None,
) -> None:
    """Filter known upstream GTK 4.14 critical assertions on GtkFontDialogButton.

    Upstream GTK 4.14 has a bug in gtkfontdialogbutton.c where it invokes
    g_list_model_get_n_items() on a NULL PangoFontFamily when the configured
    font family is not installed in the system fontmap.
    """
    if domain == "GLib-GIO" and "g_list_model_get_n_items" in message:
        return
    GLib.log_default_handler(domain, level, message, user_data)


def install_glib_font_dialog_filter() -> None:
    """Install persistent GLib log handler to filter upstream GTK 4.14 critical assertions."""
    GLib.log_set_handler(
        "GLib-GIO",
        GLib.LogLevelFlags.LEVEL_CRITICAL,
        _glib_gio_log_filter,
        None,
    )


@contextmanager
def suppress_font_dialog_critical() -> Iterator[None]:
    """Context manager to temporarily suppress upstream GTK 4.14 critical assertions."""
    handler_id = None
    try:
        handler_id = GLib.log_set_handler(
            "GLib-GIO",
            GLib.LogLevelFlags.LEVEL_CRITICAL,
            _glib_gio_log_filter,
            None,
        )
        yield
    finally:
        if handler_id is not None:
            GLib.log_remove_handler("GLib-GIO", handler_id)


def _configure_font_button_label_ellipsize(btn: Gtk.FontDialogButton) -> None:
    """Ensure the internal font family label of a GtkFontDialogButton ellipsizes long names."""
    try:
        inner_btn = btn.get_first_child()
        box = inner_btn.get_first_child() if inner_btn is not None else None
        font_label = box.get_first_child() if box is not None else None
        if isinstance(font_label, Gtk.Label):
            font_label.set_ellipsize(Pango.EllipsizeMode.END)
            font_label.set_max_width_chars(24)
    except Exception:
        pass


def create_latin_font_filter() -> Gtk.CustomFilter | None:
    """Create a Gtk.CustomFilter excluding non-Latin script-only fonts that render tofu boxes."""
    try:
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import PangoCairo

        font_map = PangoCairo.font_map_get_default()
        if font_map is None:
            return None
        context = font_map.create_context()
        cache: dict[str, bool] = {}

        def _match_font(item: Any) -> bool:
            try:
                fam = item.get_family() if hasattr(item, "get_family") else item
                name = fam.get_name() if hasattr(fam, "get_name") else ""
                if not name:
                    return True
                if name in cache:
                    return cache[name]
                desc = Pango.FontDescription()
                desc.set_family(name)
                desc.set_size(11 * Pango.SCALE)
                font = font_map.load_font(context, desc)
                ok = bool(
                    font
                    and hasattr(font, "has_char")
                    and font.has_char("A")
                    and font.has_char("a")
                )
                cache[name] = ok
                return ok
            except Exception:
                return True

        return Gtk.CustomFilter.new(_match_font)
    except Exception:
        return None


def safe_set_font_desc(
    btn: Gtk.FontDialogButton,
    desc: Pango.FontDescription,
) -> None:
    """Safely set Pango.FontDescription on a Gtk.FontDialogButton."""
    _configure_font_button_label_ellipsize(btn)
    with suppress_font_dialog_critical():
        btn.set_font_desc(desc)
