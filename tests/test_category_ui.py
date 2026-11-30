from pathlib import Path
from types import SimpleNamespace

import pytest

from focus.app import Focus
from focus.core import RecordBoundary, FocusSidebarItem, TocCategory, TocBookmark, category_css
from focus.record_categories import Category as C, Classification


class Widget:
    def __init__(self):
        self.classes = set()
        self.text = ""

    def add_css_class(self, name):
        self.classes.add(name)

    def remove_css_class(self, name):
        self.classes.discard(name)

    def set_text(self, text):
        self.text = text


class AppearanceHarness:
    _refresh_category_appearance = Focus._refresh_category_appearance
    _set_category_class = staticmethod(Focus._set_category_class)
    _current_page_number = Focus._current_page_number
    _on_toc_text_loaded = Focus._on_toc_text_loaded
    _update_toc_from_text = Focus._update_toc_from_text

    def __init__(self, tmp_path):
        self.pages = [1, 2, 3, 4, 5]
        self.current_index = 0
        self.page_to_path = {}
        for page in self.pages:
            path = tmp_path / f"{page:04d}.txt"
            path.write_text("synthetic")
            self.page_to_path[page] = path
        self._category_index = {p: Classification(c, "transcript", "classified")
                                for p, c in zip(self.pages, C)}
        self._category_base_index = {5: Classification()}
        self.scroller = Widget()
        self._toc_load_generation = 3
        self.input_dir = tmp_path
        self.rebuilds = 0

    def _refresh_summary_availability(self):
        pass

    def _rebuild_toc_sidebar(self):
        self.rebuilds += 1

    def _transient_toast(self, message):
        raise AssertionError(message)


def test_class_transitions_empty_missing_and_rebind(tmp_path):
    app = AppearanceHarness(tmp_path)
    for index, category in enumerate(C):
        app.current_index = index
        app._refresh_category_appearance()
        assert app.scroller.classes == ({f"focus-doc-{category}"} if category != C.UNKNOWN else set())
    app.current_index = 0
    app._refresh_category_appearance()
    app.page_to_path[1].unlink()
    app._refresh_category_appearance()
    assert app.scroller.classes == set()
    app.pages.clear()
    app._refresh_category_appearance()
    assert app.scroller.classes == set()


def test_async_toc_guards_and_appearance_only(tmp_path):
    app = AppearanceHarness(tmp_path)
    app.current_index = 4
    text = "Forms\n    Synthetic form 5\n"
    original_index = app._category_index.copy()
    app._on_toc_text_loaded(2, text, None, tmp_path)
    app._on_toc_text_loaded(3, text, None, tmp_path / "other")
    assert app.rebuilds == 0
    assert app._category_index == original_index
    app._on_toc_text_loaded(3, text, None, tmp_path)
    assert app.rebuilds == 1
    assert app._category_index[5] == Classification(C.FORM, "toc", "classified")
    assert app.scroller.classes == {"focus-doc-form"}
    # The accepted callback has no text-loading or buffer method available.
    assert app.current_index == 4


@pytest.mark.parametrize('heading', ['Forms', 'FORMS', 'Procedural filings', ' PROCEDURAL FILINGS '])
def test_procedural_display_preserves_titles_keys_and_bookmarks(heading):
    section = TocCategory(heading, 7, [TocBookmark('Forms', 12)])
    item = FocusSidebarItem.from_category(section, {12: Classification(C.MOTION)})
    assert item.display_title == 'PROC. FILINGS'
    assert item.title == section.title == heading
    assert item.page == 7 and item.document_category == C.FORM
    assert Focus._sidebar_item_key(None, item) == f'{heading}::7'
    child = item.get_children_model().get_item(0)
    assert child.title == child.display_title == 'Forms'
    assert child.page == 12 and child.document_category == C.MOTION
    custom = FocusSidebarItem.from_category(TocCategory('Custom Forms', 8, []))
    assert custom.display_title == 'Custom Forms'


def test_sidebar_kind_independent_of_document_category():
    section = TocCategory(" REPORTS ", None, [TocBookmark("really a form", 12)])
    item = FocusSidebarItem.from_category(section, {12: Classification(C.FORM)})
    assert item.kind == "category" and item.document_category == C.REPORT
    child = item.get_children_model().get_item(0)
    assert child.kind == "bookmark" and child.document_category == C.FORM


class SidebarRebuildHarness:
    _rebuild_toc_sidebar = Focus._rebuild_toc_sidebar

    def __init__(self, categories):
        from focus.core import Gio

        self._toc_sidebar_root_store = Gio.ListStore(item_type=FocusSidebarItem)
        self._toc_categories = categories
        self._category_index = {}
        self._current_view_state = lambda: SimpleNamespace()
        self.placeholder_calls = []

    def _update_sidebar_placeholder(self, has_items):
        self.placeholder_calls.append(has_items)

    def _apply_sidebar_expansion_state(self, _state):
        pass

    def _sync_sidebar_active_page(self):
        pass

    def titles(self):
        store = self._toc_sidebar_root_store
        return [store.get_item(index).title for index in range(store.get_n_items())]


def test_sidebar_categories_follow_case_tools_order():
    categories = [
        TocCategory("FORMS", 1, []),
        TocCategory("REPORTS", 2, []),
        TocCategory("MINUTE ORDERS", 3, []),
        TocCategory("MOTIONS", 4, []),
        TocCategory("HEARINGS", 5, []),
    ]
    harness = SidebarRebuildHarness(categories)

    harness._rebuild_toc_sidebar()

    assert harness.titles() == [
        "FORMS",
        "HEARINGS",
        "REPORTS",
        "MOTIONS",
        "MINUTE ORDERS",
    ]
    assert harness.placeholder_calls == [True]


def test_sidebar_unknown_categories_follow_known_ones():
    categories = [
        TocCategory("REPORTS", 1, []),
        TocCategory("MISCELLANY", 2, []),
        TocCategory("HEARINGS", 3, []),
        TocCategory("EMPTY CUSTOM", None, []),
    ]
    harness = SidebarRebuildHarness(categories)

    harness._rebuild_toc_sidebar()

    assert harness.titles() == ["HEARINGS", "REPORTS", "MISCELLANY"]


class MinuteHarness:
    _toggle_minute_order_view = Focus._toggle_minute_order_view
    _read_exact_record_page = Focus._read_exact_record_page

    def __init__(self, tmp_path, image):
        self.pages = [1, 3, 4, 5]
        self.page_to_path = {page: tmp_path / f"{page:04d}.txt" for page in self.pages}
        for page, path in self.page_to_path.items():
            path.write_text(f"Text for file {page}")
        self.current_index = 0
        self._show_image = image
        self._minute_order_return = None
        self._page_cache = {1: "Text as displayed"}
        self._reading_snapshot = object()
        self._grep_active = False
        self._grep_search_thread = None
        self.events = []
        self.target = RecordBoundary("2026-01-01", 3, 4)
        self.anchor = object()

    @property
    def page(self):
        return self.pages[self.current_index]

    def _current_transcript_page_label(self):
        # Deliberately distinct from the printed page and from the other volume.
        return SimpleNamespace(file_page=self.page, citation_label="2RT 42")

    def _current_minute_order_boundary(self):
        return self.target

    def _set_show_image(self, enabled, **kwargs):
        self._show_image = enabled
        self.events.append(("image", enabled))

    def _load_current(self, *, verified_text):
        assert not self._show_image
        self.events.append((self.page, verified_text))

    def _capture_record_viewport(self, page, source):
        assert (page, source) == (1, "Text as displayed")
        return self.anchor

    def _restore_record_viewport(self, page, anchor):
        self.events.append(("restore", page, anchor))

    def _refresh_minute_order_controls(self):
        assert self._minute_order_return is None
        self.events.append(("refresh",))

    def _transient_toast(self, text):
        self.events.append(("toast", text))


@pytest.mark.parametrize("image", [False, True])
def test_minute_text_and_return_after_browsing(tmp_path, image):
    app = MinuteHarness(tmp_path, image)
    app._toggle_minute_order_view()
    assert app.events == [("image", False), (3, "Text for file 3")]
    point = app._minute_order_return
    assert (point.file_page, point.citation_label, point.viewport) == (1, "2RT 42", app.anchor)
    app.current_index = 3  # Beyond both pages of the order.
    app._show_image = True
    app.page_to_path[1].write_text("Current source")
    app._toggle_minute_order_view()
    assert app.events[-3:] == [("image", False), (1, "Current source"), ("restore", 1, app.anchor)]
    assert app._minute_order_return is None


@pytest.mark.parametrize("missing", ["map", "disk", "pages", "not a file"])
def test_missing_minute_does_not_change_state(tmp_path, missing):
    app = MinuteHarness(tmp_path, True)
    if missing == "map":
        app.page_to_path.pop(3)
    elif missing == "disk":
        app.page_to_path[3].unlink()
    elif missing == "not a file":
        app.page_to_path[3].unlink()
        app.page_to_path[3].mkdir()
    else:
        app.pages.remove(3)
    app._toggle_minute_order_view()
    assert app.page == 1 and app._show_image
    assert app._minute_order_return is None
    assert app.events == [("toast", "Minute-order text is unavailable.")]


def test_missing_hearing_clears_return_without_guessing(tmp_path):
    app = MinuteHarness(tmp_path, False)
    app._toggle_minute_order_view()
    app.page_to_path[1].unlink()
    app._show_image = True
    app.events.clear()
    app._toggle_minute_order_view()
    assert app.page == 3 and app._show_image
    assert app.events == [("refresh",), ("toast", "Cannot return: the hearing page is no longer available.")]


@pytest.mark.parametrize("dark", [False, True])
def test_category_tint_leaves_text_nodes_transparent(dark):
    # Opaque inner text nodes paint square corners over the rounded scroller.
    css = category_css(dark=dark, high_contrast=False)
    assert "#page-text" not in css
    assert "background-color: mix(white," in css


@pytest.mark.parametrize("dark", [False, True])
def test_high_contrast_suppresses_palette_but_preserves_indicators(dark):
    css = category_css(dark=dark, high_contrast=True)
    assert "mix(" not in css
    assert "alpha(" not in css
    assert "outline: 2px" in css and "font-weight: 700" in css
    assert "outline: 1px" not in css
    assert "border-left-color: @window_fg_color" in css
