"""Hermitage GTK 4 application (plain GTK; libadwaita was dropped in v0.17.0)."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.search import ParseException

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from hermitage import theme, widgets
from hermitage.codex import BLUR_CACHE_DIR, CodexView, shutdown_blur as shutdown_codex
from hermitage.colors import (
    CACHE_DIR as COLORS_CACHE_DIR,
    get_cached_colors,
    request_colors,
    shutdown as shutdown_colors,
    warm_color_cache,
)
from hermitage.config import config_exists, get as cfg_get, set_value as cfg_set
from hermitage.database import (
    Book,
    _resolve_library_path,
    get_cquarry_db,
    load_custom_columns,
    load_library,
    load_saved_searches,
    load_user_categories,
    load_virtual_libraries,
)
from hermitage.genres import GenreBrowser
from hermitage.series import SeriesBrowser
from hermitage.thumbnailer import (
    CACHE_BUDGET_BYTES as _THUMBS_BUDGET,
    CACHE_DIR as THUMBS_CACHE_DIR,
    enforce_cache_budget,
    get_cached_texture,
    request_texture,
    set_default_scale,
    shutdown as shutdown_thumbnails,
    warm_cache,
)

APP_ID = "io.github.virinvictus.hermitage"

# ---------------------------------------------------------------------------
# GObject wrapper — lets Book live inside Gio.ListStore
# ---------------------------------------------------------------------------


class BookObject(GObject.Object):
    """Thin GObject wrapper around a Book dataclass."""

    __gtype_name__ = "BookObject"

    def __init__(self, book: Book):
        super().__init__()
        self.book = book


# ---------------------------------------------------------------------------
# Cover factory for GridView
# ---------------------------------------------------------------------------

COVER_WIDTH = 180
COVER_HEIGHT = 270
COVER_RATIO = COVER_WIDTH / COVER_HEIGHT  # 0.667 (2:3)


def _apply_color_css(
    overlay: Gtk.Overlay, book_id: int, colors: list[tuple[int, int, int]]
):
    """Apply per-cell hover glow using the book's dominant color.

    The CSS class is namespaced per book (like the placeholder tint):
    display-wide providers all share one CSS cascade, so a shared class name
    meant the last-bound cell's glow color won for every visible cell.
    """
    # Remove previous provider + class if any (cells are recycled)
    old = getattr(overlay, "_color_provider", None)
    if old is not None:
        Gtk.StyleContext.remove_provider_for_display(overlay.get_display(), old)
        overlay._color_provider = None
    prior = getattr(overlay, "_glow_class", None)
    if prior:
        overlay.remove_css_class(prior)
        overlay._glow_class = None

    if not colors:
        return

    r, g, b = colors[0]
    cls = f"cover-glow-{book_id}"
    provider = Gtk.CssProvider()
    provider.load_from_string(
        f".{cls}:hover {{\n"
        f"    box-shadow: 0 6px 20px rgba({r},{g},{b}, 0.55);\n"
        f"}}\n"
        f".{cls}:focus-within {{\n"
        f"    box-shadow: 0 0 0 3px rgba({r},{g},{b}, 0.6);\n"
        f"}}\n"
    )
    Gtk.StyleContext.add_provider_for_display(
        overlay.get_display(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_USER + 2,
    )
    overlay._color_provider = provider
    overlay._glow_class = cls
    overlay.add_css_class(cls)


def _placeholder_rgb(book_id: int) -> tuple[int, int, int]:
    """Stable, mid-saturation tint for a book's placeholder cover."""
    import colorsys

    hue = ((book_id * 2654435761) & 0xFFFFFFFF) / 0xFFFFFFFF
    r, g, b = colorsys.hsv_to_rgb(hue, 0.55, 0.42)
    return (int(r * 255), int(g * 255), int(b * 255))


def _apply_placeholder_css(placeholder: Gtk.Box, book_id: int):
    """Tint the placeholder background from a stable per-book hue."""
    old = getattr(placeholder, "_ph_provider", None)
    if old is not None:
        Gtk.StyleContext.remove_provider_for_display(
            placeholder.get_display(),
            old,
        )
        placeholder._ph_provider = None

    r, g, b = _placeholder_rgb(book_id)
    provider = Gtk.CssProvider()
    provider.load_from_string(
        f".cover-placeholder-tinted-{book_id} {{\n"
        f"    background: linear-gradient(160deg,\n"
        f"        rgba({r},{g},{b}, 0.92),\n"
        f"        rgba({max(r - 40, 0)},{max(g - 40, 0)},{max(b - 40, 0)}, 0.95));\n"
        f"}}\n"
    )
    Gtk.StyleContext.add_provider_for_display(
        placeholder.get_display(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_USER + 2,
    )
    placeholder._ph_provider = provider

    # Drop any prior per-book class, add the new one.
    prior = getattr(placeholder, "_ph_class", None)
    if prior:
        placeholder.remove_css_class(prior)
    cls = f"cover-placeholder-tinted-{book_id}"
    placeholder.add_css_class(cls)
    placeholder._ph_class = cls


def _setup_cover(factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem):
    """Create the widget tree for a single grid cell."""
    # Fixed-ratio frame prevents ragged rows
    frame = Gtk.AspectFrame(ratio=COVER_RATIO, obey_child=False)
    frame.set_halign(Gtk.Align.FILL)
    frame.set_valign(Gtk.Align.START)
    frame.add_css_class("cover-frame")

    overlay = Gtk.Overlay()
    overlay.set_overflow(Gtk.Overflow.HIDDEN)
    overlay.add_css_class("cover-cell")

    # Stack swaps between the cover image and a styled placeholder card.
    stack = Gtk.Stack()
    stack.set_transition_type(Gtk.StackTransitionType.NONE)
    stack.set_size_request(COVER_WIDTH, COVER_HEIGHT)

    picture = Gtk.Picture()
    picture.set_content_fit(Gtk.ContentFit.COVER)
    picture.add_css_class("cover-art")
    stack.add_named(picture, "cover")

    placeholder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    placeholder.add_css_class("cover-placeholder")
    placeholder.set_valign(Gtk.Align.CENTER)
    placeholder.set_halign(Gtk.Align.FILL)
    placeholder.set_hexpand(True)
    placeholder.set_vexpand(True)

    ph_title = Gtk.Label(
        xalign=0.5,
        wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR,
        lines=4,
    )
    ph_title.set_ellipsize(Pango.EllipsizeMode.END)
    ph_title.add_css_class("cover-placeholder-title")
    placeholder.append(ph_title)

    ph_author = Gtk.Label(
        xalign=0.5,
        wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR,
        lines=2,
    )
    ph_author.set_ellipsize(Pango.EllipsizeMode.END)
    ph_author.add_css_class("cover-placeholder-author")
    placeholder.append(ph_author)

    stack.add_named(placeholder, "placeholder")
    overlay.set_child(stack)

    # Title label — shown on hover via CSS
    label = Gtk.Label(
        xalign=0.5,
        wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR,
        lines=2,
    )
    label.set_ellipsize(Pango.EllipsizeMode.END)
    label.add_css_class("cover-title")
    label.set_valign(Gtk.Align.END)
    label.set_halign(Gtk.Align.FILL)
    overlay.add_overlay(label)

    # "Read" indicator badge — top-right corner, shown only for opened books.
    read_badge = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
    read_badge.add_css_class("cover-read-badge")
    read_badge.set_valign(Gtk.Align.START)
    read_badge.set_halign(Gtk.Align.END)
    read_badge.set_margin_top(6)
    read_badge.set_margin_end(6)
    read_badge.set_visible(False)
    overlay.add_overlay(read_badge)

    frame.set_child(overlay)

    # Store refs so bind doesn't depend on child ordering
    frame._overlay = overlay
    frame._stack = stack
    frame._picture = picture
    frame._placeholder = placeholder
    frame._ph_title = ph_title
    frame._ph_author = ph_author
    frame._label = label
    frame._read_badge = read_badge

    list_item.set_child(frame)


def _bind_cover(factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem):
    """Populate a grid cell with data from a BookObject."""
    obj: BookObject = list_item.get_item()
    book = obj.book
    frame: Gtk.AspectFrame = list_item.get_child()
    overlay = frame._overlay
    stack = frame._stack
    picture = frame._picture
    label = frame._label

    label.set_text(book.title)

    # Hover tooltip — title + authors + formats. Useful when the hover-label
    # ellipsises and for users on touchpads who can't trigger :hover easily.
    tip_lines = [book.title]
    if book.authors:
        tip_lines.append("by " + ", ".join(book.authors))
    if book.series:
        idx = book.series_index
        idx_s = str(int(idx)) if idx == int(idx) else f"{idx:g}"
        tip_lines.append(f"{book.series} #{idx_s}")
    if book.formats:
        tip_lines.append("Formats: " + ", ".join(book.formats))
    frame.set_tooltip_text("\n".join(tip_lines))

    # Read indicator — set per-bind (cells are recycled)
    from hermitage.history import is_opened

    frame._read_badge.set_visible(is_opened(book.id))

    def _show_placeholder():
        frame._ph_title.set_text(book.title)
        frame._ph_author.set_text(
            ", ".join(book.authors) if book.authors else "",
        )
        _apply_placeholder_css(frame._placeholder, book.id)
        stack.set_visible_child_name("placeholder")
        picture.set_paintable(None)

    cover = book.cover_path
    if not cover or not cover.is_file():
        _show_placeholder()
        _apply_color_css(overlay, book.id, [])
        return

    # --- Texture ---
    # Cache per the cell's actual display scale so HiDPI / fractional-scale
    # tiles get a denser thumbnail rather than an upscaled 1x one.
    scale = picture.get_scale_factor()
    texture = get_cached_texture(cover, scale)
    if texture is not None:
        picture.set_paintable(texture)
        stack.set_visible_child_name("cover")
    else:
        # Show the placeholder while the thumbnail decodes; swap on arrival.
        _show_placeholder()
        book_id = book.id

        def _on_texture_ready(source_cover, tex):
            current = list_item.get_item()
            if current is None or current.book.id != book_id:
                return
            if tex:
                picture.set_paintable(tex)
                stack.set_visible_child_name("cover")
            # If tex is None the placeholder we already swapped to stays put.

        request_texture(cover, _on_texture_ready, scale)

    # --- Dynamic color ---
    colors = get_cached_colors(book.id)
    if colors is not None:
        _apply_color_css(overlay, book.id, colors)
    else:
        _apply_color_css(overlay, book.id, [])

        def _on_colors_ready(bid, cols):
            current = list_item.get_item()
            if current is None or current.book.id != bid:
                return
            _apply_color_css(overlay, bid, cols)

        request_colors(book.id, cover, _on_colors_ready)


def _unbind_cover(factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem):
    """Release resources when a cell scrolls off-screen."""
    frame: Gtk.AspectFrame = list_item.get_child()
    frame._picture.set_paintable(None)
    # Clean up per-cell CSS provider
    overlay = frame._overlay
    old = getattr(overlay, "_color_provider", None)
    if old is not None:
        Gtk.StyleContext.remove_provider_for_display(overlay.get_display(), old)
        overlay._color_provider = None
    glow = getattr(overlay, "_glow_class", None)
    if glow:
        overlay.remove_css_class(glow)
        overlay._glow_class = None

    # Drop placeholder per-book CSS provider too.
    placeholder = frame._placeholder
    ph_old = getattr(placeholder, "_ph_provider", None)
    if ph_old is not None:
        Gtk.StyleContext.remove_provider_for_display(
            placeholder.get_display(),
            ph_old,
        )
        placeholder._ph_provider = None
    prior = getattr(placeholder, "_ph_class", None)
    if prior:
        placeholder.remove_css_class(prior)
        placeholder._ph_class = None


def _create_cover_factory() -> Gtk.SignalListItemFactory:
    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", _setup_cover)
    factory.connect("bind", _bind_cover)
    factory.connect("unbind", _unbind_cover)
    return factory


# ---------------------------------------------------------------------------
# Application CSS
# ---------------------------------------------------------------------------

_CSS_PATH = Path(__file__).parent / "style.css"


# ---------------------------------------------------------------------------
# Sorting
# ---------------------------------------------------------------------------


def _sort_key(book: Book, field: str):
    """Return a comparable sort key for the given field."""
    if field == "title":
        return book.sort.lower()
    elif field == "author":
        return book.authors[0].lower() if book.authors else ""
    elif field == "date_added":
        return book.timestamp or ""
    elif field == "pubdate":
        return book.pubdate or ""
    elif field == "rating":
        return book.rating or 0
    elif field == "series":
        return (book.series or "", book.series_index)
    return book.sort.lower()


def _sort_books(books: list[BookObject], field: str, ascending: bool):
    """Sort a list of BookObjects in place."""
    books.sort(
        key=lambda obj: _sort_key(obj.book, field),
        reverse=not ascending,
    )


def first_index_with_prefix(sort_titles: list[str], prefix: str) -> int | None:
    """Index of the first title whose casefolded sort key starts with *prefix*.

    Pure helper for the grid type-ahead find — kept free of any GTK state so it
    can be unit-tested headlessly. Returns None when the prefix is empty or no
    title matches.
    """
    if not prefix:
        return None
    needle = prefix.casefold()
    for i, title in enumerate(sort_titles):
        if title.casefold().startswith(needle):
            return i
    return None


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


# Disk-cache budgets: the mtime-keyed caches orphan entries whenever a
# cover changes, so they only ever grow. Swept on the load worker, oldest
# files first; everything deleted regenerates on demand.
_COLORS_BUDGET = 32 * 1024 * 1024
_BLUR_BUDGET = 128 * 1024 * 1024


def _sweep_caches() -> None:
    """Bound the disk caches (no-op while each dir is under budget)."""
    for root, budget in (
        (THUMBS_CACHE_DIR, _THUMBS_BUDGET),
        (COLORS_CACHE_DIR, _COLORS_BUDGET),
        (BLUR_CACHE_DIR, _BLUR_BUDGET),
    ):
        enforce_cache_budget(root, budget)


class HermitageApp(Gtk.Application):
    """Main application object."""

    def __init__(self):
        super().__init__(
            application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS
        )

        quit_action = Gio.SimpleAction(name="quit")
        quit_action.connect("activate", lambda *_a: self.quit())
        self.add_action(quit_action)

        prefs_action = Gio.SimpleAction(name="preferences")
        prefs_action.connect("activate", self._on_preferences)
        self.add_action(prefs_action)

        about_action = Gio.SimpleAction(name="about")
        about_action.connect("activate", self._on_about)
        self.add_action(about_action)

        insights_action = Gio.SimpleAction(name="insights")
        insights_action.connect("activate", self._on_insights)
        self.add_action(insights_action)

        shortcuts_action = Gio.SimpleAction(name="shortcuts")
        shortcuts_action.connect("activate", self._on_shortcuts)
        self.add_action(shortcuts_action)

        toggle_genres_action = Gio.SimpleAction(name="toggle-genres")
        toggle_genres_action.connect("activate", self._on_toggle_genres)
        self.add_action(toggle_genres_action)

        toggle_series_action = Gio.SimpleAction(name="toggle-series")
        toggle_series_action.connect("activate", self._on_toggle_series)
        self.add_action(toggle_series_action)

        export_action = Gio.SimpleAction(name="export-library")
        export_action.connect("activate", self._on_export)
        self.add_action(export_action)

        # Sort field action (stateful string)
        sort_field_action = Gio.SimpleAction.new_stateful(
            "sort-field",
            GLib.VariantType.new("s"),
            GLib.Variant("s", cfg_get("sort_field", "title")),
        )
        sort_field_action.connect("activate", self._on_sort_field_action)
        self.add_action(sort_field_action)

        # Sort ascending action (stateful toggle)
        sort_asc_action = Gio.SimpleAction.new_stateful(
            "sort-ascending",
            None,
            GLib.Variant("b", cfg_get("sort_ascending", True)),
        )
        sort_asc_action.connect("activate", self._on_sort_ascending_action)
        self.add_action(sort_asc_action)

        # Keyboard accelerators for app actions (window-level shortcuts like
        # Ctrl+F / Ctrl+L live in _setup_shortcuts).
        self.set_accels_for_action("app.preferences", ["<Control>comma"])
        self.set_accels_for_action("app.insights", ["<Control>i"])
        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.set_accels_for_action("app.shortcuts", ["<Control>question"])
        self.set_accels_for_action("app.toggle-genres", ["<Control>g"])
        self.set_accels_for_action("app.toggle-series", ["<Control>r"])

    def _on_sort_field_action(self, action, param):
        field = param.get_string()
        action.set_state(param)
        cfg_set("sort_field", field)
        win = self.props.active_window
        if win and hasattr(win, "_store"):
            self._resort_grid(win)

    def _on_sort_ascending_action(self, action, param):
        current = action.get_state().get_boolean()
        new_val = not current
        action.set_state(GLib.Variant("b", new_val))
        cfg_set("sort_ascending", new_val)
        win = self.props.active_window
        if win and hasattr(win, "_store"):
            self._resort_grid(win)
            # Update sort icon direction
            icon = (
                "view-sort-ascending-symbolic"
                if new_val
                else "view-sort-descending-symbolic"
            )
            win._sort_btn.set_icon_name(icon)

    def _on_preferences(self, action, param):
        win = self.props.active_window
        if not win:
            return

        from hermitage.preferences import PreferencesWindow

        def _on_settings_changed():
            if hasattr(win, "_books"):
                self._resort_grid(win)
            # Keep the header sort menu (stateful actions + direction icon)
            # in sync — Preferences writes straight to config, so without
            # this the menu shows stale radio/checkbox state.
            field = cfg_get("sort_field", "title")
            asc = cfg_get("sort_ascending", True)
            self.lookup_action("sort-field").set_state(GLib.Variant("s", field))
            self.lookup_action("sort-ascending").set_state(GLib.Variant("b", asc))
            icon = (
                "view-sort-ascending-symbolic"
                if asc
                else "view-sort-descending-symbolic"
            )
            win._sort_btn.set_icon_name(icon)

        prefs = PreferencesWindow(win, on_settings_changed=_on_settings_changed)
        prefs.present()

    def _on_insights(self, action, param):
        win = self.props.active_window
        if not win or not hasattr(win, "_books"):
            return
        from hermitage.insights import InsightsWindow

        InsightsWindow(win, win._books).present()

    def _on_toggle_genres(self, action, param):
        win = self.props.active_window
        if win and hasattr(win, "_genre_btn"):
            win._genre_btn.set_active(not win._genre_btn.get_active())

    def _on_toggle_series(self, action, param):
        win = self.props.active_window
        if win and hasattr(win, "_series_btn"):
            win._series_btn.set_active(not win._series_btn.get_active())

    def _on_shortcuts(self, action, param):
        """Owned keyboard-shortcuts dialog (plain GTK, matching our look)."""
        win = self.props.active_window

        dlg = Gtk.Window(
            application=self,
            transient_for=win,
            modal=True,
            title="Keyboard Shortcuts",
            default_width=440,
            default_height=520,
        )
        dlg.set_titlebar(Gtk.HeaderBar())

        key = Gtk.EventControllerKey()
        key.connect(
            "key-pressed",
            lambda c, kv, kc, s: (
                (dlg.close() or True) if kv == Gdk.KEY_Escape else False
            ),
        )
        dlg.add_controller(key)

        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = widgets.Clamp(maximum_size=560)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_start(24)
        box.set_margin_end(24)
        box.set_margin_top(24)
        box.set_margin_bottom(24)

        shortcut_list = widgets.boxed_list()
        for label, accel in [
            ("Search", "Ctrl+F"),
            ("Virtual libraries", "Ctrl+L"),
            ("Browse genres", "Ctrl+G"),
            ("Browse series", "Ctrl+R"),
            ("Library insights", "Ctrl+I"),
            ("Preferences", "Ctrl+,"),
            ("Keyboard shortcuts", "Ctrl+?"),
            ("Quit", "Ctrl+Q"),
            ("Dismiss codex, then search, then sidebar", "Esc"),
        ]:
            kbd = Gtk.Label(label=accel, valign=Gtk.Align.CENTER)
            kbd.add_css_class("shortcut-accel")
            shortcut_list.append(widgets.value_row(label, suffix=kbd))
        box.append(shortcut_list)

        clamp.set_child(box)
        scrolled.set_child(clamp)
        dlg.set_child(scrolled)
        dlg.present()

    def _on_export(self, action, param):
        win = self.props.active_window
        if not win or not hasattr(win, "_books"):
            return

        # Default name + filter set
        json_filter = Gtk.FileFilter()
        json_filter.set_name("JSON (*.json)")
        json_filter.add_pattern("*.json")

        csv_filter = Gtk.FileFilter()
        csv_filter.set_name("CSV (*.csv)")
        csv_filter.add_pattern("*.csv")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(json_filter)
        filters.append(csv_filter)

        dialog = Gtk.FileDialog(
            title="Export Library",
            initial_name="hermitage-library.json",
        )
        dialog.set_filters(filters)
        dialog.set_default_filter(json_filter)

        def _on_save_done(dlg, result):
            try:
                f = dlg.save_finish(result)
            except GLib.Error:
                return  # user cancelled or io error
            from pathlib import Path
            from hermitage.export import export_books, detect_format
            from hermitage.database import get_all_comments

            path = Path(f.get_path())
            try:
                count = export_books(win._books, path, comments=get_all_comments())
            except Exception as exc:
                win._toast_overlay.add_toast(
                    f"Export failed: {type(exc).__name__}: {exc}",
                )
                return
            win._toast_overlay.add_toast(
                f"Exported {count:,} books → {path.name} ({detect_format(path).upper()})",
            )

        dialog.save(win, None, _on_save_done)

    def _on_about(self, action, param):
        win = self.props.active_window
        if not win:
            return

        from importlib.metadata import PackageNotFoundError, version

        try:
            ver = version("hermitage")
        except PackageNotFoundError:
            # Running from a source checkout without an installed dist.
            from hermitage import __version__ as ver

        about = Gtk.AboutDialog(
            application=self,
            transient_for=win,
            modal=True,
            program_name="Hermitage",
            logo_icon_name=APP_ID,
            version=ver,
            comments=(
                "A visually immersive, local-first media sanctuary "
                "for Calibre libraries."
            ),
            website="https://github.com/VirInvictus/Hermitage",
            website_label="Source & issues",
            license_type=Gtk.License.GPL_3_0,
            copyright="© 2026 Brandon LaRocque",
            authors=["Brandon LaRocque"],
        )
        about.present()

    def do_shutdown(self):
        """Cancel the pipeline pools on quit.

        concurrent.futures joins its workers at interpreter exit, so
        without this a quit drains the whole multi-thousand-job warm
        queue (thumbnails, colors, hero blur) before the process dies.
        """
        shutdown_thumbnails()
        shutdown_colors()
        shutdown_codex()
        Gtk.Application.do_shutdown(self)

    def do_activate(self):
        theme.init()

        win = self.props.active_window
        if win:
            win.present()
            return

        if not config_exists() and not os.environ.get("HERMITAGE_DB"):
            from hermitage.wizard import SetupWizard

            wizard = SetupWizard(self)
            wizard.present()
            return

        win = self._build_window()
        win.present()

    # -- window construction ------------------------------------------------

    def _build_window(self) -> Gtk.ApplicationWindow:
        win = Gtk.ApplicationWindow(application=self)
        win.set_title("Hermitage")
        win.set_default_size(1200, 800)

        self._load_css()
        # Builds the titlebar + search bar and installs the ToastOverlay as the
        # window child (win._toast_overlay).
        self._build_chrome(win)
        self._setup_shortcuts(win)

        # Codex detail view (created before library loads)
        win._codex = CodexView()

        # Loading state — spinner inside the StatusPage. The SQL read runs
        # on a worker thread (see _load_library), so the spinner keeps
        # spinning while the query runs instead of freezing with it.
        status = widgets.StatusPage(
            title="Loading library",
            description="Reading metadata.db…",
            icon_name="library-symbolic",
        )
        spinner = Gtk.Spinner(spinning=True)
        spinner.set_size_request(36, 36)
        spinner.set_halign(Gtk.Align.CENTER)
        status.set_child(spinner)
        win._toast_overlay.set_child(status)

        GLib.idle_add(self._load_library, win)
        return win

    @staticmethod
    def _load_css():
        """Load the application stylesheet.

        Registered above PRIORITY_USER (800) for the same reason theme.py's
        palette provider is: a user ~/.config/gtk-4.0/gtk.css loads at USER and
        would otherwise outrank an APPLICATION-priority sheet.
        """
        css_provider = Gtk.CssProvider()
        css_provider.load_from_file(Gio.File.new_for_path(str(_CSS_PATH)))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_USER + 1,
        )

    @staticmethod
    def _build_chrome(win: Gtk.ApplicationWindow):
        """Build the header bar (as the window titlebar), search bar, and the
        ToastOverlay that hosts the main content.

        Window buttons are hidden — the compositor draws no titlebar of its own
        (Hyprland-native); Ctrl+Q quits.
        """
        # Header bar, installed as the real titlebar.
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(False)
        win._title_widget = widgets.WindowTitle(title="Hermitage", subtitle="")
        header.set_title_widget(win._title_widget)

        win._vl_btn = Gtk.ToggleButton(icon_name="view-list-symbolic")
        win._vl_btn.set_tooltip_text("Virtual libraries (Ctrl+L)")
        header.pack_start(win._vl_btn)

        win._search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic")
        win._search_btn.set_tooltip_text("Search library (Ctrl+F)")
        header.pack_start(win._search_btn)

        win._genre_btn = Gtk.ToggleButton(icon_name="user-bookmarks-symbolic")
        win._genre_btn.set_tooltip_text("Browse genres")
        header.pack_start(win._genre_btn)

        win._series_btn = Gtk.ToggleButton(icon_name="view-paged-symbolic")
        win._series_btn.set_tooltip_text("Browse series")
        header.pack_start(win._series_btn)

        # Search bar — kept in a field; placed into the content column below the
        # titlebar in _build_layout (it slides open on its own).
        search_bar = Gtk.SearchBar()
        search_bar.set_show_close_button(True)

        win._search_entry = Gtk.SearchEntry()
        win._search_entry.set_placeholder_text(
            "Search\u2026  title: authors: tags: series: formats: rating:",
        )
        win._search_entry.set_hexpand(True)
        win._search_entry.set_size_request(300, -1)

        entry_clamp = widgets.Clamp(maximum_size=600, child=win._search_entry)
        search_bar.set_child(entry_clamp)
        search_bar.connect_entry(win._search_entry)

        win._search_btn.bind_property(
            "active",
            search_bar,
            "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        win._search_bar = search_bar

        # Sort menu button (right side)
        sort_menu = Gio.Menu()
        sort_section = Gio.Menu()
        for key, label in [
            ("title", "Title"),
            ("author", "Author"),
            ("date_added", "Date Added"),
            ("pubdate", "Publication Date"),
            ("rating", "Rating"),
            ("series", "Series"),
        ]:
            sort_section.append(label, f"app.sort-field::{key}")
        sort_menu.append_section("Sort By", sort_section)

        dir_section = Gio.Menu()
        dir_section.append("Ascending", "app.sort-ascending")
        sort_menu.append_section(None, dir_section)

        sort_icon = (
            "view-sort-ascending-symbolic"
            if cfg_get("sort_ascending", True)
            else "view-sort-descending-symbolic"
        )
        sort_btn = Gtk.MenuButton(icon_name=sort_icon)
        sort_btn.set_tooltip_text("Sort order")
        sort_btn.set_menu_model(sort_menu)
        header.pack_end(sort_btn)
        win._sort_btn = sort_btn

        # Menu button (right side)
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu_btn.set_tooltip_text("Main menu")
        menu = Gio.Menu()
        menu.append("Library Insights", "app.insights")
        menu.append("Export Library…", "app.export-library")
        menu.append("Preferences", "app.preferences")
        menu.append("Keyboard Shortcuts", "app.shortcuts")
        menu.append("About Hermitage", "app.about")
        menu_btn.set_menu_model(menu)
        header.pack_end(menu_btn)

        win.set_titlebar(header)

        # ToastOverlay wraps the main content so any module can pop a transient
        # notification without plumbing it through every widget.
        win._toast_overlay = widgets.ToastOverlay()
        win.set_child(win._toast_overlay)

    def _setup_shortcuts(self, win: Gtk.ApplicationWindow):
        """Register keyboard shortcuts."""
        ctrl = Gtk.ShortcutController()
        ctrl.set_scope(Gtk.ShortcutScope.MANAGED)

        # Ctrl+F — toggle search
        ctrl.add_shortcut(
            Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string("<Control>f"),
                action=Gtk.CallbackAction.new(
                    lambda *_: (
                        win._search_btn.set_active(
                            not win._search_btn.get_active(),
                        )
                        or True
                    ),
                ),
            )
        )

        # Ctrl+L — toggle virtual library sidebar
        ctrl.add_shortcut(
            Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string("<Control>l"),
                action=Gtk.CallbackAction.new(
                    lambda *_: (
                        win._vl_btn.set_active(
                            not win._vl_btn.get_active(),
                        )
                        or True
                    ),
                ),
            )
        )

        # Escape — close codex, then search, then VL sidebar
        def _on_escape(*_args):
            if (
                hasattr(win, "_codex_revealer")
                and win._codex_revealer.get_reveal_child()
            ):
                win._codex_revealer.set_reveal_child(False)
                return True
            if win._search_btn.get_active():
                win._search_btn.set_active(False)
                return True
            if win._vl_btn.get_active():
                win._vl_btn.set_active(False)
                return True
            # Nothing to close — let Escape propagate to other handlers.
            return False

        ctrl.add_shortcut(
            Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string("Escape"),
                action=Gtk.CallbackAction.new(_on_escape),
            )
        )

        win.add_controller(ctrl)

    # -- library loading ----------------------------------------------------

    def _load_library(self, win: Gtk.ApplicationWindow) -> bool:
        """Read the Calibre database on a worker thread; land the UI via
        GLib.idle_add.

        The SQL (load_library, virtual-library defs, custom columns, cover
        resolution) runs off the UI thread on its own short-lived CalibreDB
        — the same discipline as the Insights worker, because cquarry
        connections are single-threaded and the worker must never touch the
        shared singleton. Only widget construction happens on the main
        thread. A corrupt, locked, or missing database lands as the error
        StatusPage instead of a spinner that spins forever.
        """
        win._load_cancelled = False
        win.connect("destroy", self._cancel_load)

        def _work():
            try:
                db = CalibreDB(str(_resolve_library_path()))
            except (FileNotFoundError, sqlite3.DatabaseError, OSError) as exc:
                GLib.idle_add(self._show_load_error, win, exc)
                return
            try:
                books = load_library(db)
                vl_defs = load_virtual_libraries(db)
                custom_cols = load_custom_columns(db)
                # The library's own tags hierarchy separator (cquarry
                # >= 2.12.0, #12): the genre browser splits, joins, and
                # queries with it; search picks it up automatically.
                tag_sep = db.get_hierarchy_separators().get("tags", ".")
                covers = []
                for b in books:
                    # Pre-resolved by load_library; the stat stays off the
                    # UI thread too.
                    cover = b.cover_path
                    if cover and cover.is_file():
                        covers.append(cover)
                _sweep_caches()
            except Exception as exc:
                # Anything a corrupt/locked/vanishing database can raise
                # (sqlite3.DatabaseError and friends); render it rather
                # than stranding the spinner on a dead daemon thread.
                print(
                    f"hermitage: library load failed: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                GLib.idle_add(self._show_load_error, win, exc)
                return
            finally:
                db.close()
            GLib.idle_add(
                self._finish_library_load,
                win,
                books,
                vl_defs,
                custom_cols,
                covers,
                tag_sep,
            )

        threading.Thread(target=_work, daemon=True).start()
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _cancel_load(win: Gtk.ApplicationWindow, *_args):
        """Destroy guard: a load landing after its window died is dropped."""
        win._load_cancelled = True

    @staticmethod
    def _show_load_error(win: Gtk.ApplicationWindow, exc: Exception) -> bool:
        if getattr(win, "_load_cancelled", True):
            return GLib.SOURCE_REMOVE
        title = (
            "Library Not Found"
            if isinstance(exc, FileNotFoundError)
            else "Library Unreadable"
        )
        win._toast_overlay.set_child(
            widgets.StatusPage(
                title=title,
                description=str(exc),
                icon_name="dialog-error-symbolic",
            )
        )
        return GLib.SOURCE_REMOVE

    def _finish_library_load(
        self,
        win: Gtk.ApplicationWindow,
        books: list[Book],
        vl_defs: dict[str, str],
        custom_cols,
        covers: list[Path],
        tag_sep: str = ".",
    ) -> bool:
        """Main-thread continuation: build the UI from the worker's results."""
        if getattr(win, "_load_cancelled", True):
            return GLib.SOURCE_REMOVE

        win._books = books
        # Virtual-library definitions + Calibre's own sidebar layout state
        # (order/hidden), consumed by _build_vl_sidebar.
        win._vl_defs = vl_defs
        win._codex.set_custom_columns(custom_cols)

        grid = self._build_grid(win, books)
        self._build_layout(win, grid, tag_sep=tag_sep)
        self._wire_search(win)

        win._title_widget.set_subtitle(f"{len(books)} books")

        # Pre-generate thumbnails and extract colors in background threads.
        # Show warming progress in the title subtitle until it hits 100%.
        # Warm the cache at the window's current scale tier.
        set_default_scale(win.get_scale_factor())

        def _on_warm_progress(done: int, total: int):
            if not win._search_entry.get_text().strip():
                if total == 0 or done >= total:
                    win._title_widget.set_subtitle(f"{len(books)} books")
                else:
                    pct = int(done * 100 / total)
                    win._title_widget.set_subtitle(
                        f"{len(books)} books · indexing covers ({pct}%)",
                    )
            return False  # one-shot dispatch

        warm_cache(covers, progress=_on_warm_progress)
        warm_color_cache(books)

        return GLib.SOURCE_REMOVE

    def _build_grid(
        self,
        win: Gtk.ApplicationWindow,
        books: list[Book],
    ) -> Gtk.GridView:
        """Create the grid view with a filtered list model."""
        # Build sorted list of BookObjects
        book_objects = [BookObject(b) for b in books]
        sort_field = cfg_get("sort_field", "title")
        sort_asc = cfg_get("sort_ascending", True)
        _sort_books(book_objects, sort_field, sort_asc)

        store = Gio.ListStore.new(BookObject)
        for obj in book_objects:
            store.append(obj)
        win._store = store

        win._filter = Gtk.CustomFilter()
        win._filtered_model = Gtk.FilterListModel(model=store, filter=win._filter)
        selection = Gtk.SingleSelection(model=win._filtered_model)

        grid = Gtk.GridView(model=selection, factory=_create_cover_factory())
        # A true one-column floor: a quarter-tile renders one clean strip of
        # covers rather than two crushed ones. GridView fits as many columns
        # as the width allows between these bounds, so no Adw.Breakpoint is
        # needed to scale density (Phase 13/14).
        grid.set_min_columns(1)
        grid.set_max_columns(12)
        grid.add_css_class("sanctuary-grid")
        grid.connect("activate", self._on_book_activated, win)

        return grid

    @staticmethod
    def _wire_typeahead(win: Gtk.ApplicationWindow, grid: Gtk.GridView):
        """Type-ahead find: typing letters over the grid jumps to the first
        book whose sort title starts with what you typed. The buffer resets
        ~1s after the last keystroke, mirroring the search-entry debounce.
        """
        win._typeahead = ""
        win._typeahead_id = 0
        # Sort-title cache: building it walked the whole filtered model on
        # every keystroke; invalidate on any model change instead.
        win._typeahead_titles = None

        def _invalidate_titles(*_args):
            win._typeahead_titles = None
            return GLib.SOURCE_REMOVE

        win._filtered_model.connect("items-changed", _invalidate_titles)

        def _sort_titles():
            if win._typeahead_titles is None:
                model = win._filtered_model
                win._typeahead_titles = [
                    model.get_item(i).book.sort for i in range(model.get_n_items())
                ]
            return win._typeahead_titles

        def _reset():
            win._typeahead = ""
            win._typeahead_id = 0
            return GLib.SOURCE_REMOVE

        def _on_key(controller, keyval, keycode, state):
            # Leave input to the search bar when it's open, and ignore chords.
            if win._search_btn.get_active():
                return False
            if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
                return False
            unicode_point = Gdk.keyval_to_unicode(keyval)
            if unicode_point == 0:
                return False
            char = chr(unicode_point)
            if not char.isprintable() or (char.isspace() and not win._typeahead):
                return False

            win._typeahead += char
            if win._typeahead_id:
                GLib.source_remove(win._typeahead_id)
            win._typeahead_id = GLib.timeout_add(1000, _reset)

            idx = first_index_with_prefix(_sort_titles(), win._typeahead)
            if idx is not None:
                grid.scroll_to(
                    idx,
                    Gtk.ListScrollFlags.SELECT | Gtk.ListScrollFlags.FOCUS,
                    None,
                )
            return True

        ctrl = Gtk.EventControllerKey()
        ctrl.connect("key-pressed", _on_key)
        grid.add_controller(ctrl)

    def _build_layout(
        self, win: Gtk.ApplicationWindow, grid: Gtk.GridView, tag_sep: str = "."
    ):
        """Assemble the nested split-view layout."""
        self._wire_typeahead(win, grid)

        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scrolled.set_child(grid)
        win._scrolled = scrolled
        win._saved_scroll = None  # vadjustment value to restore on filter clear

        # Genre + Series browsers (stacked behind the grid)
        win._genre_browser = GenreBrowser()
        win._genre_browser.populate(win._books, separator=tag_sep)

        win._series_browser = SeriesBrowser()
        win._series_browser.populate(win._books)

        # Empty-search-result state
        win._no_results = widgets.StatusPage(
            title="No matches",
            description="Try a broader search or clear the query.",
            icon_name="system-search-symbolic",
        )

        stack = Gtk.Stack()
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        stack.set_transition_duration(240)
        stack.add_named(scrolled, "grid")
        stack.add_named(win._genre_browser, "genres")
        stack.add_named(win._series_browser, "series")
        stack.add_named(win._no_results, "no-results")
        win._view_stack = stack

        def _show_default_view():
            """Pick grid vs no-results based on current filter state."""
            if (
                win._filtered_model.get_n_items() == 0
                and win._search_entry.get_text().strip()
            ):
                stack.set_visible_child_name("no-results")
            else:
                stack.set_visible_child_name("grid")

        # Genre / Series toggles are mutually exclusive — only one browser
        # page is visible at a time. Re-entering either sets the stack;
        # untoggling drops back to grid (or no-results).
        def _on_genre_toggled(btn):
            if btn.get_active():
                if win._series_btn.get_active():
                    win._series_btn.set_active(False)
                stack.set_visible_child_name("genres")
            else:
                _show_default_view()

        def _on_series_toggled(btn):
            if btn.get_active():
                if win._genre_btn.get_active():
                    win._genre_btn.set_active(False)
                stack.set_visible_child_name("series")
            else:
                _show_default_view()

        win._genre_btn.connect("toggled", _on_genre_toggled)
        win._series_btn.connect("toggled", _on_series_toggled)

        # Main content overlay — the grid/browser stack at the base, with the
        # Codex and virtual-library panels floated over it (they slide in over
        # the grid rather than squeezing it, so a narrow Hyprland tile never
        # crushes the covers).
        main_overlay = Gtk.Overlay()
        main_overlay.set_child(stack)

        # Right panel: Codex detail view
        win._codex.add_css_class("codex-panel")
        win._codex.set_size_request(400, -1)
        codex_revealer = Gtk.Revealer()
        codex_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
        codex_revealer.set_transition_duration(250)
        codex_revealer.set_halign(Gtk.Align.END)
        codex_revealer.set_valign(Gtk.Align.FILL)
        codex_revealer.set_child(win._codex)
        codex_revealer.set_reveal_child(False)
        main_overlay.add_overlay(codex_revealer)
        main_overlay.set_measure_overlay(codex_revealer, False)
        win._codex_revealer = codex_revealer
        win._codex.on_dismiss = lambda: codex_revealer.set_reveal_child(False)

        def _codex_search(query: str):
            win._search_entry.set_text(query)
            win._search_btn.set_active(True)

        win._codex.on_search = _codex_search

        def _on_book_opened(book_id: int):
            # Rebind just this book's cell so the read badge appears without
            # waiting for a scroll. Signalling remove+add at its position is
            # the only reliable trigger — a Gtk.FilterChange nudge doesn't
            # rebind items whose match status didn't change.
            store = win._store
            for i in range(store.get_n_items()):
                if store.get_item(i).book.id == book_id:
                    store.items_changed(i, 1, 1)
                    break

        win._codex.on_book_opened = _on_book_opened

        def _genre_search(query: str):
            win._search_entry.set_text(query)
            win._search_btn.set_active(True)
            win._genre_btn.set_active(False)  # switch back to grid

        win._genre_browser.on_search = _genre_search

        def _series_search(query: str):
            win._search_entry.set_text(query)
            win._search_btn.set_active(True)
            win._series_btn.set_active(False)  # switch back to grid

        win._series_browser.on_search = _series_search

        # Left sidebar: virtual library list

        vl_sidebar = self._build_vl_sidebar(win)
        vl_sidebar.add_css_class("sidebar-panel")
        vl_sidebar.set_size_request(220, -1)
        vl_revealer = Gtk.Revealer()
        vl_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_RIGHT)
        vl_revealer.set_transition_duration(250)
        vl_revealer.set_halign(Gtk.Align.START)
        vl_revealer.set_valign(Gtk.Align.FILL)
        vl_revealer.set_child(vl_sidebar)
        vl_revealer.set_reveal_child(False)
        main_overlay.add_overlay(vl_revealer)
        main_overlay.set_measure_overlay(vl_revealer, False)

        win._vl_btn.bind_property(
            "active",
            vl_revealer,
            "reveal-child",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )

        # Content column: search bar above the main overlay, all under the
        # toast overlay that _build_chrome installed as the window child.
        content_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content_col.append(win._search_bar)
        content_col.append(main_overlay)
        win._toast_overlay.set_child(content_col)

    def _wire_search(self, win: Gtk.ApplicationWindow):
        """Connect the search entry to the filter pipeline with debounce."""
        win._search_debounce_id = 0
        # Set when a view (Recently Read, All Books) clears the entry itself:
        # GtkSearchEntry emits search-changed ~150ms after set_text(""), and
        # that late clear used to clobber the state the view just applied.
        win._suppress_clear = False
        win._search_entry.connect("search-changed", self._on_search_changed, win)

    # -- event handlers -----------------------------------------------------

    @staticmethod
    def _on_book_activated(
        grid: Gtk.GridView,
        position: int,
        win: Gtk.ApplicationWindow,
    ):
        """Handle grid item activation — populate and show the Codex."""
        obj: BookObject = grid.get_model().get_item(position)
        if obj is None:
            return
        win._codex.show_book(obj.book)
        win._codex_revealer.set_reveal_child(True)

    @staticmethod
    def _on_vl_activated(
        listbox: Gtk.ListBox,
        row: Gtk.ListBoxRow,
        win: Gtk.ApplicationWindow,
    ):
        """Apply a virtual library filter when a sidebar row is clicked."""
        vl_name = row._vl_name
        if vl_name == "__recent__":
            HermitageApp._apply_recently_read(win)
            return
        if isinstance(vl_name, str) and vl_name.startswith("__saved__:"):
            # Saved-search rows interpolate through cquarry's search grammar.
            saved_name = vl_name.removeprefix("__saved__:")
            win._search_entry.set_text(f'search:"{saved_name}"')
            win._search_btn.set_active(True)
            return
        if isinstance(vl_name, str) and vl_name.startswith("__usercat__:"):
            # User-category rows resolve through cquarry >=1.6's native
            # '@Name' search location — upstream's get_user_category_matches
            # semantics (exact matching on each member's own location, so
            # "Tor" no longer substring-matches "Tor.com" books; a leading
            # '.' would include subcategories; 'false' inverts). Works with
            # spaces in the category name: cquarry's lexer carries upstream's
            # '@...:' word rule.
            cat_name = vl_name.removeprefix("__usercat__:")
            win._search_entry.set_text(f"@{cat_name}:true")
            win._search_btn.set_active(True)
            return
        if vl_name is None:
            # Reset directly instead of relying on the search-changed signal:
            # set_text("") emits nothing when the entry is already empty
            # (e.g. leaving Recently Read), which used to strand the filter.
            HermitageApp._clear_search_entry_silently(win)
            HermitageApp._clear_search_view(win)
        else:
            win._search_entry.set_text(f'vl:"{vl_name}"')
            win._search_btn.set_active(True)

    @staticmethod
    def _clear_search_entry_silently(win: Gtk.ApplicationWindow):
        """Empty the search entry without its delayed clear side-effects."""
        if win._search_entry.get_text():
            win._suppress_clear = True
            win._search_entry.set_text("")

    @staticmethod
    def _reset_no_results(win: Gtk.ApplicationWindow):
        """Restore the no-results page's default copy."""
        win._no_results.set_title("No matches")
        win._no_results.set_description(
            "Try a broader search or clear the query.",
        )

    @staticmethod
    def _clear_search_view(win: Gtk.ApplicationWindow):
        """Return to the unfiltered 'All Books' view."""
        win._filter.set_filter_func(None)
        win._title_widget.set_subtitle(f"{len(win._books)} books")
        # Restore configured sort — Recently Read or series: filters can
        # have rewritten the store order.
        HermitageApp._resort_grid(win)
        HermitageApp._reset_no_results(win)
        if not (win._genre_btn.get_active() or win._series_btn.get_active()):
            win._view_stack.set_visible_child_name("grid")
        HermitageApp._restore_scroll(win)

    @staticmethod
    def _apply_recently_read(win: Gtk.ApplicationWindow):
        """Filter the grid to opened books, ordered by most recent open."""
        from hermitage import history

        HermitageApp._clear_search_entry_silently(win)
        win._search_btn.set_active(False)
        HermitageApp._save_scroll_if_unfiltered(win)

        recent_ids = history.recently_read(50)
        if not recent_ids:
            win._filter.set_filter_func(lambda item: False)
            win._title_widget.set_subtitle("Recently Read · 0 books")
            win._no_results.set_title("Nothing here yet")
            win._no_results.set_description(
                "Open a book and it'll appear in Recently Read.",
            )
            win._view_stack.set_visible_child_name("no-results")
            return

        # Reset the no-results page to its default copy in case it was tweaked.
        HermitageApp._reset_no_results(win)

        # Re-order the store so the grid renders in recency order.
        order_index = {bid: i for i, bid in enumerate(recent_ids)}
        items = [win._store.get_item(i) for i in range(win._store.get_n_items())]
        items.sort(key=lambda obj: order_index.get(obj.book.id, 1 << 30))
        win._store.remove_all()
        for obj in items:
            win._store.append(obj)

        recent_set = set(recent_ids)
        win._filter.set_filter_func(lambda item: item.book.id in recent_set)
        win._title_widget.set_subtitle(
            f"Recently Read · {len(recent_ids)} of {len(win._books)} books",
        )
        win._view_stack.set_visible_child_name("grid")

    @staticmethod
    def _on_search_changed(
        entry: Gtk.SearchEntry,
        win: Gtk.ApplicationWindow,
    ):
        """Debounce search — wait 400ms after last keystroke before filtering."""
        if win._search_debounce_id:
            GLib.source_remove(win._search_debounce_id)
            win._search_debounce_id = 0

        query = entry.get_text().strip()

        # Clear filter immediately when the search bar is emptied
        if not query:
            if win._suppress_clear:
                # A view (Recently Read, All Books) emptied the entry itself
                # and already applied its own state — don't clobber it.
                win._suppress_clear = False
                return
            HermitageApp._clear_search_view(win)
            return

        def _apply_filter():
            win._search_debounce_id = 0
            text = entry.get_text().strip()
            if not text:
                HermitageApp._clear_search_view(win)
                return GLib.SOURCE_REMOVE

            HermitageApp._save_scroll_if_unfiltered(win)
            try:
                matching_ids = get_cquarry_db().search(text)
            except ParseException:
                # A malformed query matches nothing. The old bare except fell
                # back to the whole library, so a failing search silently
                # un-filtered the view instead of showing no results.
                matching_ids = set()
            win._filter.set_filter_func(
                lambda item: item.book.id in matching_ids,
            )

            # Auto-sort by series_index when filtering by series
            if text.lower().startswith("series:"):
                items = [
                    win._store.get_item(i) for i in range(win._store.get_n_items())
                ]
                _sort_books(items, "series", True)
                win._store.remove_all()
                for obj in items:
                    win._store.append(obj)

            count = win._filtered_model.get_n_items()
            win._title_widget.set_subtitle(
                f"{count} of {len(win._books)} books",
            )

            # Empty-result state — only swap when no browser page is active.
            if not (win._genre_btn.get_active() or win._series_btn.get_active()):
                if count == 0:
                    win._no_results.set_description(
                        f"No books match “{text}”. "
                        "Try a broader search or clear the query.",
                    )
                    win._view_stack.set_visible_child_name("no-results")
                else:
                    win._view_stack.set_visible_child_name("grid")
            return GLib.SOURCE_REMOVE

        win._search_debounce_id = GLib.timeout_add(400, _apply_filter)

    @staticmethod
    def _save_scroll_if_unfiltered(win: Gtk.ApplicationWindow):
        """Capture the grid's scroll position on the first filter application."""
        if win._saved_scroll is not None:
            return
        scrolled = getattr(win, "_scrolled", None)
        if scrolled is None:
            return
        win._saved_scroll = scrolled.get_vadjustment().get_value()

    @staticmethod
    def _restore_scroll(win: Gtk.ApplicationWindow):
        """Restore the grid's scroll position after a filter clear."""
        scrolled = getattr(win, "_scrolled", None)
        if scrolled is None or win._saved_scroll is None:
            return
        target = win._saved_scroll
        win._saved_scroll = None

        # The GridView needs a layout pass before the vadjustment knows its
        # new upper bound — schedule the set on the next idle tick.
        def _do():
            scrolled.get_vadjustment().set_value(target)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_do)

    @staticmethod
    def _resort_grid(win: Gtk.ApplicationWindow):
        """Re-sort the grid store based on current config values."""
        store = win._store
        field = cfg_get("sort_field", "title")
        ascending = cfg_get("sort_ascending", True)

        # Extract, sort, and repopulate
        items = [store.get_item(i) for i in range(store.get_n_items())]
        _sort_books(items, field, ascending)
        store.remove_all()
        for obj in items:
            store.append(obj)

    # -- builders -----------------------------------------------------------

    def _build_vl_sidebar(self, win: Gtk.ApplicationWindow) -> Gtk.Widget:
        """Build the virtual library sidebar list.

        Mirrors the user's Calibre GUI: libraries hidden via Calibre's
        ``virt_libs_hidden`` are skipped, and tabs follow the stored
        ``virt_libs_order`` before falling back to alphabetical. A second
        section lists saved searches (``search:"Name"``).
        """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        vl_header = Gtk.Label(label="Libraries", xalign=0)
        vl_header.add_css_class("codex-section-title")
        vl_header.set_margin_start(16)
        vl_header.set_margin_top(12)
        vl_header.set_margin_bottom(8)
        box.append(vl_header)

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        listbox.add_css_class("navigation-sidebar")

        # "All Books" row
        all_row = self._make_vl_row("All Books", None)
        listbox.append(all_row)

        # Synthetic "Recently Read" row — sentinel handled in _on_vl_activated
        listbox.append(self._make_vl_row("Recently Read", "__recent__"))

        # Calibre's own sidebar order via the promoted helper (1.9.0;
        # this closure was its private copy): stored tab position first,
        # hidden dropped, unknowns alphabetical. The name SET stays the
        # worker snapshot's (win._vl_defs) because _on_vl_activated
        # expands through those expressions; the pre-existing mixed read
        # (ui state live, members from the snapshot) is unchanged.
        visible = set(win._vl_defs)
        ordered = get_cquarry_db().ordered_virtual_library_names()
        for name in (n for n in ordered if n in visible):
            listbox.append(self._make_vl_row(name, name))

        listbox.select_row(all_row)
        listbox.connect("row-activated", self._on_vl_activated, win)

        scrolled = Gtk.ScrolledWindow(vexpand=True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(listbox)
        box.append(scrolled)

        # Saved searches section — same activation path, `search:"Name"`.
        saved = load_saved_searches()
        if saved:
            ss_header = Gtk.Label(label="Saved Searches", xalign=0)
            ss_header.add_css_class("codex-section-title")
            ss_header.set_margin_start(16)
            ss_header.set_margin_top(16)
            ss_header.set_margin_bottom(8)
            box.append(ss_header)

            ss_listbox = Gtk.ListBox()
            ss_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
            ss_listbox.add_css_class("navigation-sidebar")
            for name in sorted(saved.keys()):
                ss_listbox.append(self._make_vl_row(name, f"__saved__:{name}"))
            ss_listbox.connect("row-activated", self._on_vl_activated, win)

            ss_scrolled = Gtk.ScrolledWindow(
                max_content_height=220,
                propagate_natural_height=False,
            )
            ss_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            ss_scrolled.set_child(ss_listbox)
            box.append(ss_scrolled)

        # User categories section (cquarry >=1.4) — Calibre's hand-built
        # tag-browser groupings. Activation expands the members into an OR
        # expression over their locations.
        user_cats = load_user_categories()
        if user_cats:
            uc_header = Gtk.Label(label="User Categories", xalign=0)
            uc_header.add_css_class("codex-section-title")
            uc_header.set_margin_start(16)
            uc_header.set_margin_top(16)
            uc_header.set_margin_bottom(8)
            box.append(uc_header)

            uc_listbox = Gtk.ListBox()
            uc_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
            uc_listbox.add_css_class("navigation-sidebar")
            for name in sorted(user_cats.keys()):
                uc_listbox.append(self._make_vl_row(name, f"__usercat__:{name}"))
            uc_listbox.connect("row-activated", self._on_vl_activated, win)

            uc_scrolled = Gtk.ScrolledWindow(
                max_content_height=220,
                propagate_natural_height=False,
            )
            uc_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            uc_scrolled.set_child(uc_listbox)
            box.append(uc_scrolled)

        return box

    @staticmethod
    def _make_vl_row(label_text: str, vl_name: str | None) -> Gtk.ListBoxRow:
        """Create a single virtual library sidebar row."""
        row = Gtk.ListBoxRow()
        label = Gtk.Label(label=label_text, xalign=0)
        label.set_margin_start(12)
        label.set_margin_end(12)
        label.set_margin_top(6)
        label.set_margin_bottom(6)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        row.set_child(label)
        row._vl_name = vl_name
        return row


def run():
    app = HermitageApp()
    app.run()
