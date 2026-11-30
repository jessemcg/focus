"""Isolated synthetic GTK citation/reader acceptance (no real delivery).

Use project-env with paired disposable source/environment overrides and
G_DEBUG=fatal-criticals. Repeat with ADW_DEBUG_HIGH_CONTRAST=1 for high contrast.
FOCUS_READER_NATIVE=1 keeps the final synthetic window for native input checks.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import shutil
import sys
import tempfile
import traceback

root = Path(tempfile.mkdtemp(prefix="focus-reader-acceptance-"))
source = Path(__file__).resolve().parents[1]
sandbox = root / "source"
shutil.copytree(source / "focus", sandbox / "focus", ignore=shutil.ignore_patterns("__pycache__"))
for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
    path = root / name
    path.mkdir(mode=0o700)
    os.environ[name] = str(path)
os.environ["GSETTINGS_BACKEND"] = "memory"
sys.path.insert(0, str(sandbox))

from focus import app as module, core  # noqa: E402
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402
import cairo  # noqa: E402

core.CONFIG_FILE = sandbox / "config.json"
module.APPLICATION_ID = f"com.mcglaw.Focus.ReaderAcceptance.p{os.getpid()}"
bundle = root / "synthetic"
(bundle / "text_pages").mkdir(parents=True)
(bundle / "image_pages").mkdir()
for index in range(1, 5):
    (bundle / "text_pages" / f"{index:04d}.txt").write_text(
        f"SYNTHETIC RECORD — page {index}\n\n"
        + "\n".join(f"{line:02}  Sample testimony for reader-control acceptance." for line in range(1, 100))
    )
surface = cairo.ImageSurface(cairo.FORMAT_RGB24, 600, 800)
context = cairo.Context(surface)
context.set_source_rgb(1, 1, 1)
context.paint()
context.set_source_rgb(0, 0, 0)
context.set_font_size(25)
context.move_to(40, 80)
context.show_text("Synthetic image page")
for index in (1, 2, 3):
    surface.write_to_png(str(bundle / "image_pages" / f"{index:04d}.png"))
(bundle / "image_pages" / "0004.png").write_bytes(b"corrupt image")

application = module.Focus(input_override=bundle)
copied, dispatched = [], []
application._send_text_to_prose_record_citations_action = lambda text: dispatched.append(text) or True
application._copy_text_to_clipboard = lambda text: copied.append(text) or True
labels = {page: core.TranscriptPageLabel(
    file_page=page, transcript_page_number=page + 44, citation_prefix="RT",
    citation_label=f"RT {page + 44}", citation_key=f"rt {page + 44}",
    record_type="reporter_transcript", series_id="rt", series_description="RT", status="official",
) for page in range(1, 5)}


def install_labels(values=labels):
    application._transcript_page_index = core.TranscriptPageIndex(values.copy(), {}, {})
    application._sync_citation_buttons()


def populated():
    # Stress the complete header, not an empty record's lightweight controls.
    application._record_boundary_date_label.set_label("September 25, 2026")
    application._record_boundary_date_label.set_visible(True)
    application._page_total_label.set_label("/ 99999")


def capture(name):
    window = application.win
    paintable = Gtk.WidgetPaintable.new(window)
    snapshot = Gtk.Snapshot()
    paintable.snapshot(snapshot, window.get_width(), window.get_height())
    texture = window.get_renderer().render_texture(snapshot.to_node(), None)
    texture.save_to_png(str(root / f"{name}.png"))
    toolbar = application._citation_range_button.get_parent().get_parent().get_parent()
    print(name, "window", window.get_width(), window.get_height(),
          "toolbar", toolbar.get_width(), toolbar.get_height(),
          "minimum", toolbar.measure(Gtk.Orientation.HORIZONTAL, -1)[0], flush=True)


def bounds(widget):
    ok, result = widget.compute_bounds(application.win)
    assert ok
    return result


def check_allocations(height):
    app = application
    toolbar = app._citation_range_button.get_parent().get_parent().get_parent()
    assert toolbar.get_height() == height
    controls = [app._page_number_entry, app._page_total_label,
                app._record_boundary_date_label, app._minute_order_button,
                app._grep_entry, app._grep_hit_label, app._grep_prev_hit_button,
                app._grep_next_hit_button, app._current_page_citation_button,
                app._citation_range_button, app._citation_cancel_button, app._back_to_text_button]
    previous = None
    for widget in controls:
        if not widget.get_visible():
            continue
        rect = bounds(widget)
        assert rect.get_width() > 0, (type(widget).__name__, widget.get_text() if isinstance(widget, Gtk.Label) else None)
        assert rect.get_x() >= 0 and rect.get_x() + rect.get_width() <= app.win.get_width() + 1
        if previous:
            assert previous.get_x() + previous.get_width() <= rect.get_x() + 1, (previous, rect)
        previous = rect
    assert app._citation_range_label.get_width() >= 60  # Never just "C…".
    date = app._record_boundary_date_label
    if date.get_visible():
        assert not date.has_css_class("dim-label") and app._page_total_label.has_css_class("dim-label")
        layout = date.get_layout()
        assert layout.get_context().get_font_description().get_weight() == module.Pango.Weight.NORMAL
        assert not layout.is_ellipsized()
        full_width, _ = date.create_pango_layout(date.get_text()).get_pixel_size()
        assert date.get_width() >= full_width, (date.get_width(), full_width)
    opener = app._minute_order_button
    if opener.get_visible():
        content = opener.get_child()
        assert content.get_label() == "Minute order" and content.get_icon_name()
        assert opener.get_width() >= content.measure(Gtk.Orientation.HORIZONTAL, -1)[1]


def activate_toc(page):
    store = Gio.ListStore(item_type=core.FocusSidebarItem)
    store.append(core.FocusSidebarItem("Synthetic TOC", page, kind="bookmark"))
    tree = Gtk.TreeListModel.new(store, False, True, lambda _item: None)
    row = Gtk.ListBoxRow()
    row._focus_tree_row = tree.get_item(0)
    application._on_sidebar_row_activated(None, row)


date = "September 25, 2026"
minute_labels = {
    1: replace(labels[1], record_type="RT", citation_prefix="2RT", citation_label="2RT 42",
               transcript_page_number=42, series_id="rt2"),
    2: replace(labels[2], record_type="CT", citation_prefix="CT", citation_label="CT 46", series_id="ct"),
    3: replace(labels[3], record_type="CT", citation_prefix="CT", citation_label="CT 47", series_id="ct"),
    4: replace(labels[4], record_type="RT", citation_prefix="1RT", citation_label="1RT 42",
               transcript_page_number=42, series_id="rt1"),
}


def set_minute_boundaries():
    app = application
    install_labels(minute_labels)
    app._hearing_boundaries = (core.RecordBoundary(date, 1, 1),
                               core.RecordBoundary("September 26, 2026", 4, 4))
    app._minute_boundaries = (core.RecordBoundary(date, 2, 3),)
    app._reading_pages = frozenset({1, 4})


def minute_order_steps(height):
    app = application
    set_minute_boundaries()
    hearing_path = bundle / "text_pages/0001.txt"
    hearing_text = ("THE COURT: " + "\n".join(
        f"Synthetic wrapped testimony line {i}. The record is being read aloud." for i in range(140)))
    hearing_path.write_text(hearing_text)
    opener, banner = app._minute_order_button, app._minute_order_return_button
    toolbar = banner.get_prev_sibling()
    assert banner.get_next_sibling() is app._split_view
    shortcut = app.lookup_action("toggle_minute_order")
    assert app.get_accels_for_action("app.toggle_minute_order") == ["<Shift><Control>m"]
    style = Adw.StyleManager.get_default()
    if os.environ.get("ADW_DEBUG_HIGH_CONTRAST") == "1":
        assert style.get_high_contrast()
    activate_toc(2)
    assert app._current_page_number() == 2 and not banner.get_visible() and not opener.get_visible()
    app._show_page_from_link("4")  # Same printed page as the origin, but no matching date.
    shortcut.activate(None)
    assert app._current_page_number() == 4 and not opener.get_visible() and not banner.get_visible()
    app._show_page_from_link("1")
    app.win.set_default_size(900, 700)
    app._grep_entry.grab_focus()
    yield
    assert app._reading_presentation.diagnostic == "readable"
    adjustment = app.scroller.get_vadjustment()
    adjustment.set_value(248)
    yield
    assert adjustment.get_value() == 248
    split_y = bounds(app._split_view).get_y()
    check_allocations(height)
    opener.grab_focus()
    opener.emit("clicked")
    yield
    assert not opener.get_visible() and banner.get_visible() and banner.is_focus()
    assert banner.get_label() == "Back to hearing (2RT 42)"
    assert app._current_page_number() == 2 and app._current_page_citation_for_clipboard() == "(CT 46.)"
    banner_rect = bounds(banner)
    assert banner_rect.get_width() == bounds(toolbar).get_width()
    assert banner_rect.get_x() == bounds(toolbar).get_x()
    for x in (banner_rect.get_x() + 5, banner_rect.get_x() + banner_rect.get_width() - 5):
        assert app.win.pick(x, banner_rect.get_y() + 10, Gtk.PickFlags.DEFAULT) is banner
    assert bounds(app._split_view).get_y() == split_y + 8 + banner_rect.get_height()
    app._go_next()
    assert app._current_page_number() == 3 and app._current_page_citation_for_clipboard() == "(CT 47.)"
    app._go_next()
    assert app._current_page_number() == 4 and app._current_page_citation_for_clipboard() == "(1RT 42.)"
    assert banner.get_visible() and banner.is_focus()
    app._go_prev()
    assert app._current_page_number() == 3 and banner.get_visible()
    app._go_next()
    assert banner.activate()
    yield
    assert app._current_page_number() == 1 and app._current_page_citation_for_clipboard() == "(2RT 42.)"
    assert not banner.get_visible() and opener.is_focus()
    assert bounds(app._split_view).get_y() == split_y
    assert abs(adjustment.get_value() - 248) < 1, adjustment.get_value()

    app._grep_entry.grab_focus()
    focus = app.win.get_focus()
    assert app._set_show_image(True)
    shortcut.activate(None)
    assert not app._show_image and app.win.get_focus() is focus
    anchor = app._minute_order_return.viewport
    assert anchor is not None and anchor.source_offset > 0
    app._reading_view_action.change_state(GLib.Variant("s", "original"))
    app._go_next()
    assert app._set_show_image(True) and banner.get_visible()
    shortcut.activate(None)
    yield
    assert app._current_page_number() == 1 and not app._show_image and app.win.get_focus() is focus
    iterator = app.textview.get_buffer().get_iter_at_offset(anchor.source_offset)
    y = app.textview.get_iter_location(iterator).y - app.textview.get_visible_rect().y
    assert abs(y - anchor.viewport_y) <= 1, (y, anchor)

    # The same physical page is reopened after edits, without a stale scroll.
    shortcut.activate(None)
    assert app._minute_order_return.viewport.source_offset > 0
    hearing_path.write_text("Updated synthetic source.\n" + hearing_text)
    shortcut.activate(None)
    yield
    assert app._current_page_number() == 1 and not banner.get_visible()
    assert adjustment.get_value() == 0
    assert app.textview.get_buffer().get_start_iter().get_char() == "U"

    shortcut.activate(None)
    hearing_path.unlink()
    shortcut.activate(None)
    assert app._current_page_number() == 2 and not banner.get_visible()
    hearing_path.write_text(hearing_text)
    app._show_page_from_link("1")
    shortcut.activate(None)
    assert banner.get_visible()
    app._scan_pages()
    assert app._minute_order_return is None and not banner.get_visible()
    set_minute_boundaries()
    app._show_page_from_link("1")
    shortcut.activate(None)
    other_case = root / "empty-case"
    (other_case / "text_pages").mkdir(parents=True)
    app._apply_input_dir(other_case, persist=False)
    assert app._minute_order_return is None and not banner.get_visible()
    app._apply_input_dir(bundle, persist=False)
    install_labels()
    app._reading_view_action.change_state(GLib.Variant("s", "readable"))


def steps():
    app = application
    install_labels()
    app.win.set_title("Synthetic Focus Reader Acceptance")
    app.win.unmaximize()
    app.win.set_size_request(1100, 800)
    app.win.set_default_size(1100, 800)
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    populated()
    yield
    range_button = app._citation_range_button
    cancel = app._citation_cancel_button
    toolbar = range_button.get_parent().get_parent().get_parent()
    height = toolbar.get_height()
    assert height == 34
    assert app._current_page_citation_button.get_label() == "Cite page"
    assert app._current_page_citation_button.get_visible() and not cancel.get_visible()
    assert app._citation_range_label.get_label() == "Start range"
    check_allocations(height)
    capture("light-wide-idle")
    app.win.set_size_request(-1, -1)
    app._current_page_citation_button.emit("clicked")
    assert copied == dispatched == ["(RT 45.)"]
    range_button.grab_focus()
    range_button.emit("clicked")
    yield
    assert range_button.is_focus() and app._citation_range_button is range_button
    assert not app._current_page_citation_button.get_visible() and cancel.get_visible()
    assert app._citation_range_label.get_label() == "Cite RT 45"
    assert copied == dispatched == ["(RT 45.)"]
    assert range_button.has_css_class("focus-citation-range-active")
    assert bounds(range_button).get_height() == 26
    app._grep_entry.grab_focus()
    app._show_page_from_link("3")
    populated()
    yield
    assert app._citation_range_label.get_label() == "Cite RT 45–47"
    assert app._grep_entry.is_focus() or app._grep_entry.get_focus_child() is not None
    assert "3 pages" in range_button.get_tooltip_text()
    focus_before = app.win.get_focus()
    app.activate_action("insert_current_page_citation", None)
    yield
    assert app.win.get_focus() is focus_before
    assert copied[-1] == dispatched[-1] == "(RT 47.)"
    assert app._page_citation_range_start.file_page == 1
    range_button.emit("clicked")
    assert copied[-1] == dispatched[-1] == "(RT 45–47.)"
    assert app._page_citation_range_start is None
    app.activate_action("insert_page_citation_range", None)  # Anchor 3, backwards.
    app._show_page_from_link("1")
    app.activate_action("insert_page_citation_range", None)
    assert copied[-1] == dispatched[-1] == "(RT 45–47.)"
    range_button.emit("clicked")
    app._show_page_from_link("3")
    # Invalid interior, then recovery by navigation, without restarting.
    app._transcript_page_index.by_file_page[2] = replace(labels[2], series_id="other")
    app._sync_citation_buttons()
    assert not range_button.get_sensitive() and cancel.get_visible()
    assert app._citation_range_label.get_label() == "From RT 45…"
    assert "series" in range_button.get_tooltip_text()
    app._show_page_from_link("1")
    assert range_button.get_sensitive()
    before = len(copied)
    cancel.grab_focus()
    assert cancel.activate()  # GTK's normal button activation, not a custom key handler.
    yield
    assert range_button.is_focus() and not cancel.is_focus()
    assert len(copied) == len(dispatched) == before
    install_labels()
    assert range_button.activate()
    yield
    assert app._page_citation_range_start.file_page == 1
    assert range_button.activate()
    yield
    assert copied[-1] == dispatched[-1] == "(RT 45.)"
    range_button.emit("clicked")
    app._go_next()
    assert app._citation_range_label.get_label() == "Cite RT 45–46"
    app._page_number_entry.set_text("file 3")
    app._page_number_entry.emit("activate")
    assert app._citation_range_label.get_label() == "Cite RT 45–47"
    activate_toc(2)
    assert app._citation_range_label.get_label() == "Cite RT 45–46"
    app._go_prev()
    assert app._citation_range_label.get_label() == "Cite RT 45"
    # View changes preserve the anchor and underlying page.
    app._reading_view_action.change_state(GLib.Variant("s", "original"))
    app._reading_view_action.change_state(GLib.Variant("s", "readable"))
    assert app._page_citation_range_start.file_page == 1
    yield
    app.scroller.get_vadjustment().set_value(200)
    app._image_preview_button.emit("clicked")
    yield
    assert app._show_image and app._back_to_text_button.get_visible()
    assert app._page_citation_range_start.file_page == 1
    capture("image-selection")
    app._back_to_text_button.grab_focus()
    app._back_to_text_button.emit("clicked")
    yield
    assert app.textview.is_focus() and not app._show_image
    assert abs(app.scroller.get_vadjustment().get_value() - 200) < 1
    app._set_show_image(True)
    app._go_next()
    assert app._show_image and app._citation_range_label.get_label() == "Cite RT 45–46"
    app._go_prev()
    assert app._show_image and app._citation_range_label.get_label() == "Cite RT 45"
    app._set_show_image(False)
    # Grep hit navigation goes through the same load/preview synchronization.
    app._grep_entry.set_text("SYNTHETIC RECORD")
    app._on_grep_entry_activate(app._grep_entry)
    yield
    yield
    assert app._grep_active and app._grep_next_hit_button.get_visible()
    app._on_grep_next_hit_clicked(None)
    assert app.current_index == 1
    assert app._page_citation_range_start.file_page == 1
    assert app._citation_range_label.get_label().startswith("Cite RT")
    app._show_page_from_link("3")
    assert app._citation_range_label.get_label() == "Cite RT 45–47"
    # Long volume/page labels, populated metadata/search, image return control.
    long_labels = {page: replace(label, citation_prefix="12345 RT", series_id="long",
                                citation_label=f"12345 RT {98764 + page}",
                                transcript_page_number=98764 + page)
                   for page, label in labels.items()}
    app._clear_citation_extent()
    install_labels(long_labels)
    app._show_page_from_link("1")
    range_button.emit("clicked")
    app._show_page_from_link("3")
    app._apply_grep("SYNTHETIC RECORD")
    yield
    yield
    app._on_grep_next_hit_clicked(None)
    app._on_grep_next_hit_clicked(None)
    assert app.current_index == 2 and app._grep_active
    app._set_show_image(True)
    # Make the detour opener available alongside all other toolbar controls.
    app._transcript_page_index.by_file_page[3] = replace(long_labels[3], record_type="RT")
    app._hearing_boundaries = (core.RecordBoundary(date, 3, 3),)
    app._minute_boundaries = (core.RecordBoundary(date, 4, 4),)
    app._refresh_minute_order_controls()
    populated()
    yield
    previous_search_width = None
    for width, height_px in [(1100, 800), (900, 700), (780, 700), (665, 700)]:
        app.win.set_default_size(width, height_px)
        yield
        # A full date raises the minimum width of the fully populated row.
        # Below that floor GTK must preserve controls, not truncate the date.
        minimum_width = app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert app.win.get_width() == max(width, minimum_width)
        search_width = app._grep_entry.get_width()
        if previous_search_width is not None:
            assert search_width <= previous_search_width
        previous_search_width = search_width
        for scheme, name in [(Adw.ColorScheme.FORCE_LIGHT, "light"),
                             (Adw.ColorScheme.FORCE_DARK, "dark")]:
            Adw.StyleManager.get_default().set_color_scheme(scheme)
            yield
            check_allocations(height)
            assert "12345 RT 98765–98767" in range_button.get_tooltip_text()
            capture(f"{name}-{width}-long-image")
            # Open and render a real accent banner with the same theme and width.
            # Restoring synthetic state here keeps the complete toolbar fixture.
            app._minute_order_return = module._HearingReturnPoint(3, long_labels[3].citation_label, None)
            app._refresh_minute_order_controls()
            yield
            banner = app._minute_order_return_button
            assert bounds(banner).get_width() == bounds(toolbar).get_width()
            assert banner.get_color().equal(banner.get_style_context().lookup_color("accent_fg_color")[1])
            check_allocations(height)
            capture(f"{name}-{width}-banner-image")
            app._minute_order_return = None
            app._refresh_minute_order_controls()
            yield
    app._hearing_boundaries = app._minute_boundaries = ()
    app._set_show_image(False)
    app._clear_citation_extent()
    app._apply_grep("")
    install_labels()
    app._show_page_from_link("1")
    populated()
    for width, height_px in [(1100, 800), (900, 700)]:
        app.win.set_default_size(width, height_px)
        yield
        for scheme, name in [(Adw.ColorScheme.FORCE_LIGHT, "light"),
                             (Adw.ColorScheme.FORCE_DARK, "dark")]:
            Adw.StyleManager.get_default().set_color_scheme(scheme)
            yield
            assert app.win.get_width() == width and app.win.get_height() == height_px
            check_allocations(height)
            capture(f"{name}-{width}-idle")
    range_button.emit("clicked")
    # Inventory reload and case-reset paths explicitly discard selection.
    app._scan_pages()
    assert app._page_citation_range_start is None
    install_labels()
    range_button.emit("clicked")
    app._reset_view_states()
    assert app._page_citation_range_start is None
    install_labels()
    app.pages = []
    app._sync_citation_buttons()
    assert not range_button.get_sensitive() and not app._current_page_citation_button.get_sensitive()
    app.pages = [1, 2, 3, 4]
    app.current_index = 0
    install_labels()
    yield from minute_order_steps(height)
    # Leave a synthetic hearing with the two controls ready for native input.
    if os.environ.get("FOCUS_READER_NATIVE"):
        set_minute_boundaries()
        app._show_page_from_link("1")
        app.win.set_default_size(1000, 700)
        yield
        app.scroller.get_vadjustment().set_value(248)
        yield
    print("PASS; synthetic screenshots:", root, flush=True)


failed = False
sequence = steps()


def advance():
    global failed
    try:
        next(sequence)
        return True
    except StopIteration:
        if os.environ.get("FOCUS_READER_NATIVE"):
            print("READY for native input; synthetic window only", flush=True)
        else:
            application.quit()
    except Exception:
        failed = True
        traceback.print_exc()
        application.quit()
    return False


application.connect("activate", lambda *_: GLib.timeout_add(500, advance))
application.run([])
sys.exit(1 if failed else 0)
