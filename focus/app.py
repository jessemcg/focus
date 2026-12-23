from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from pathlib import Path
import queue
import sys
import threading

from .core import *  # noqa: F401,F403
from .case_overview import overview_display_markdown, overview_payload
from .citation_extent import resolve_citation_range
from .summary_availability import FAMILIES, discover_summary, filename_source, inspect_summary
from .ui.case_visual import CaseVisual
from . import margin_patterns, record_margins
from .transcript_reading import Presentation, render_readable, search_layout, search_projection
from .record_categories import (
    Classification,
    Category,
    load_category_index,
    sidebar_category_rank,
    with_toc_fallback,
)
from .summary_editions import (
    SummaryEdition,
    SummaryEditionError,
    SummaryPageDisplay,
    emphasis_match_text,
    find_page_for_source_line,
    load_summary_edition,
    render_page_display,
    render_page_text,
    search_pages,
    with_paragraph_spacing,
)
from .agent_answer import (
    create_focus_run_id,
    focus_answer_artifact_path,
    focus_answer_runtime_dir,
    focus_answer_status_message,
    read_focus_answer_artifact,
    remove_focus_answer_artifact,
)
from .agent_followup import (
    FollowUpBusy,
    FollowUpClient,
    FollowUpEndpoint,
    FollowUpError,
    FollowUpProtocolError,
    FollowUpUnavailable,
    FollowUpUncertain,
    create_followup_runtime,
    normalize_submit_text,
    remove_followup_runtime,
    text_transport_error,
)
from .answer_metadata import parse_answer_metadata
from .answer_table_view import install_tables, text_iter_at_point
from .answer_badges import AnswerBadges, display_offset, logical_offset
from .answer_sources import (Inventory, Guarded, pair_view, _read_page, _snapshot,
                             _unchanged, _stamp, split_guards, stale_split)
from .phrase_search import Page as SearchPage, Query, View as SearchView, compile_query
from .answer_pdf_preview import StagedAnswerPDF, stage_answer_pdf
from .pi_runtime import PROJECT_PI_SETTINGS_PATH, PiRuntimeError, available_pi_models
from .research_runtime import ResearchPin, stage_research_resources
from .research_skills import (
    ResearchSkill,
    SkillChanged,
    SkillPreferences,
    read_preferences,
    read_selected_skill,
)
from .reading_position import AnswerPositionCache
from .saved_answers import (
    AgentAnswerSnapshot,
    SavedAnswer,
    SavedAnswerListing,
    SavedAnswerResult,
    delete_saved_answer,
    list_saved_answers,
    load_saved_answer,
    new_answer_id,
    save_saved_answer,
)
from .ui.commands import FocusCommandsWindow
from .ui.research_skills import ResearchSkillsPicker
from .ui.saved_answers import SavedAnswersPopover
from .ui.settings import AiSettingsWindow
from .ui.settings_navigation import close_settings_before_parent


CASE_TOOL_DESCRIPTIONS = {
    AI_VIEW_AGENT_QA: "Ask record-grounded questions across the original record.",
    AI_VIEW_CASE_OVERVIEW: "Read the case overview alongside the record.",
}
SUMMARY_SOURCE_DESCRIPTIONS = {
    SUMMARY_SOURCE_HEARING: "Browse prepared hearing summaries; verify material points in the record.",
    SUMMARY_SOURCE_REPORTS: "Browse prepared report summaries; verify material points in the record.",
    SUMMARY_SOURCE_MOTIONS: "Browse prepared motion summaries; verify material points in the record.",
    SUMMARY_SOURCE_MINUTES: "Browse prepared minute-order summaries; verify material points in the record.",
}


@dataclass
class _AnswerPDFRequest:
    snapshot: AgentAnswerSnapshot
    case_generation: int
    case_root: Path
    navigation: int
    cancelled: bool = False


@dataclass(frozen=True)
class _RecordViewportAnchor:
    source_digest: bytes
    source_offset: int
    viewport_y: int


@dataclass(frozen=True)
class _HearingReturnPoint:
    file_page: int
    citation_label: str
    viewport: _RecordViewportAnchor | None


class Focus(Adw.Application):
    def __init__(self, *, input_override: Path | None = None) -> None:
        super().__init__(
            application_id=APPLICATION_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        try:
            style_manager = Adw.StyleManager.get_default()
            style_manager.set_color_scheme(Adw.ColorScheme.DEFAULT)
            style_manager.connect("notify::color-scheme", self._on_color_scheme_changed)
            style_manager.connect("notify::dark", self._on_color_scheme_changed)
            style_manager.connect("notify::high-contrast", self._on_color_scheme_changed)
        except Exception:
            pass
        self.connect("activate", self.on_activate)
        self.connect('shutdown', lambda *_: self._case_visual and self._case_visual.reset())

        if input_override is not None:
            self.input_dir = input_override
        else:
            self.input_dir = load_input_dir_from_config()
        self._record_layout = _resolve_record_layout(self.input_dir)
        self._case_name = _read_case_name(self._record_layout.root)
        self._font_size_pt, self._ai_font_size_pt, self._table_font_size_pt = load_font_preferences()
        self._record_font_family_name = load_record_font_family_name()
        self._record_font_family_css = _record_font_css_for_name(self._record_font_family_name)

        self._category_base_index: dict[int, Classification] = {}
        self._category_index: dict[int, Classification] = {}
        self._category_provider: Gtk.CssProvider | None = None
        self.pages: list[int] = []
        self.page_to_path: dict[int, Path] = {}
        self._transcript_page_index = TranscriptPageIndex({}, {}, {})
        self._hearing_boundaries: tuple[RecordBoundary, ...] = ()
        self._minute_boundaries: tuple[RecordBoundary, ...] = ()
        self._minute_order_return: _HearingReturnPoint | None = None
        self.current_index: int = 0

        self.win: Adw.ApplicationWindow | None = None
        self._transcript_breakdown_window: Adw.ApplicationWindow | None = None
        self._transcript_breakdown_buffer: Gtk.TextBuffer | None = None
        self._shortcuts_window: Gtk.ShortcutsWindow | None = None
        self._commands_window: FocusCommandsWindow | None = None
        self._input_dir_dialog: Gtk.FileDialog | None = None
        self.textview: Gtk.TextView | None = None
        self.scroller: Gtk.ScrolledWindow | None = None
        self._text_mode_box: Gtk.Box | None = None
        self._text_scroll_overlay: Gtk.Overlay | None = None
        self._image_preview_rail: Gtk.Box | None = None
        self._image_preview_button: Gtk.Button | None = None
        self._image_preview_picture: Gtk.Picture | None = None
        self._grep_entry: Gtk.SearchEntry | None = None
        self._grep_entry_sync_guard = False
        self._title_widget: Adw.WindowTitle | None = None
        self._split_view: Adw.NavigationSplitView | None = None
        self._toc_sidebar_revealer: Gtk.Revealer | None = None
        self._toc_sidebar_overlay: Gtk.Overlay | None = None
        self._toc_sidebar_scroller: Gtk.ScrolledWindow | None = None
        self._toc_list_view: Gtk.ListBox | None = None
        self._toc_sidebar_root_store: Gio.ListStore | None = None
        self._toc_sidebar_tree_model: Gtk.TreeListModel | None = None
        self._split_content_page: Adw.NavigationPage | None = None
        self._split_sidebar_page: Adw.NavigationPage | None = None
        self._toc_placeholder: Gtk.Widget | None = None
        self._toc_sidebar_has_items = False
        self._current_text_color = DEFAULT_TEXT_COLOR

        self._color_provider = Gtk.CssProvider()
        self._css_provider_registered = False

        self._page_back_one_button: Gtk.Button | None = None
        self._page_forward_one_button: Gtk.Button | None = None
        self._record_boundary_date_label: Gtk.Label | None = None
        self._page_number_entry: Gtk.Entry | None = None
        self._page_jump_popover: Gtk.Popover | None = None
        self._page_total_label: Gtk.Label | None = None
        self._show_transcript_breakdown_action: Gio.SimpleAction | None = None
        self._minute_order_button: Gtk.Button | None = None
        self._minute_order_return_button: Gtk.Button | None = None
        self._current_page_citation_button: Gtk.Button | None = None
        self._citation_range_button: Gtk.Button | None = None
        self._citation_range_label: Gtk.Label | None = None
        self._citation_cancel_button: Gtk.Button | None = None
        self._page_citation_range_start: TranscriptPageLabel | None = None
        self._grep_prev_hit_button: Gtk.Button | None = None
        self._grep_next_hit_button: Gtk.Button | None = None
        self._grep_hit_label: Gtk.Label | None = None
        self._grep_highlighted_button: Gtk.Button | None = None

        self._grep_phrase_raw: str | None = None
        self._grep_regex: re.Pattern[str] | None = None
        self._grep_active = False
        # Only occurrence starts belong to Find navigation. Display ranges also
        # include continuations and individually activated source passages.
        self._grep_hits: dict[int, list[tuple[int, int]]] = {}
        self._record_highlights: dict[int, list[tuple[int, int]]] = {}
        self._highlight_digests: dict[int, bytes] = {}
        self._matching_pages: list[int] = []
        self._matching_lookup: dict[int, int] = {}
        self._grep_match_order: list[tuple[int, int]] = []
        self._grep_current_match_index = -1
        self._grep_search_thread: threading.Thread | None = None
        self._grep_search_cancel_event: threading.Event | None = None
        self._grep_search_generation = 0

        self._ai_settings = load_ai_settings()
        self._reading_pages: frozenset[int] = frozenset()
        self._margin_peers: dict[Category, list[int]] = {}
        self._margin_reserved: dict[int, set[int]] = {}
        self._peer_cancel: threading.Event | None = None
        self._margin_cancel: threading.Event | None = None
        self._reviewed_margins: dict[int, record_margins.ReviewedMargins] = {}
        self._pending_margin_view = None
        self._reading_mode = self._ai_settings.transcript_view == "readable"
        self._reading_presentation: Presentation | None = None
        self._reading_page: int | None = None
        self._reading_snapshot = None
        self._record_viewport_tick: int | None = None
        self._reading_view_action: Gio.SimpleAction | None = None
        self._reading_status: Gtk.Label | None = None
        self._page_cache: dict[int, str] = {}
        self._page_search_cache: dict[int, str] = {}
        self._page_search_map_cache: dict[int, list[int]] = {}
        self._link_tags: list[Gtk.TextTag] = []
        self._link_tag_lookup: dict[Gtk.TextTag, tuple[str, str]] = {}
        self._ai_outputs: dict[str, AiOutputView] = {
            AI_VIEW_AGENT_QA: AiOutputView(),
        }
        self._ai_active_view = AI_VIEW_AGENT_QA
        self._textview_click_gesture: Gtk.GestureClick | None = None
        self._textview_focus_controller: Gtk.EventControllerFocus | None = None
        self._textview_motion_controller: Gtk.EventControllerMotion | None = None
        self._summary_link_tags: list[Gtk.TextTag] = []
        self._summary_link_tag_lookup: dict[Gtk.TextTag, tuple[str, str]] = {}
        self._summary_click_gesture: Gtk.GestureClick | None = None
        self._summary_focus_controller: Gtk.EventControllerFocus | None = None
        self._summary_motion_controller: Gtk.EventControllerMotion | None = None
        self._summary_search_entry: Gtk.SearchEntry | None = None
        self._summary_search_query = ""
        self._summary_search_matches: list[tuple[int, ...]] = []
        self._summary_search_index = -1
        self._summary_search_tag: Gtk.TextTag | None = None
        self._summary_search_current_tag: Gtk.TextTag | None = None
        self._summary_view: Gtk.TextView | None = None
        self._summary_buffer: Gtk.TextBuffer | None = None
        self._summary_scroller: Gtk.ScrolledWindow | None = None
        self._summary_loaded_path: Path | None = None
        self._summary_raw = ""
        self._auto_loading_summary = False
        self._summary_scroll_handler_id: int | None = None
        self._summary_scroll_restore_guard = False
        self._summary_pending_restore_fraction: float | None = None
        self._summary_scroll_restore_source_id: int | None = None
        self._summary_scroll_restore_geometry: tuple[float, float, float] | None = None
        self._summary_scroll_restore_stable_passes = 0
        self._summary_scroll_restore_attempts = 0
        self._summary_active_source: str | None = None
        self._summary_progress_label: Gtk.Label | None = None
        self._summary_edition: SummaryEdition | None = None
        self._summary_edition_page = 1
        self._summary_page_entry: Gtk.Entry | None = None
        self._summary_page_total_label: Gtk.Label | None = None
        self._summary_prev_page_button: Gtk.Button | None = None
        self._summary_next_page_button: Gtk.Button | None = None
        self._summary_open_pdf_button: Gtk.Button | None = None
        self._summary_source_buttons: dict[str, Gtk.ToggleButton] = {}
        self._summary_bookmark_action_button: Gtk.Button | None = None
        self._summary_return_bookmark_action_button: Gtk.Button | None = None
        self._edge_flash_source_id: int | None = None
        self._content_overlay: Gtk.Overlay | None = None
        self._content_stack: Gtk.Stack | None = None
        self._main_root: Gtk.Box | None = None
        self._image_scroller: Gtk.ScrolledWindow | None = None
        self._image_picture: Gtk.Picture | None = None
        self._image_fixed: Gtk.Fixed | None = None
        self._image_pixbuf: GdkPixbuf.Pixbuf | None = None
        self._image_scaled_size: tuple[int, int] | None = None
        self._image_tick_id: int | None = None
        self._image_viewport_size: tuple[int, int] | None = None
        self._show_image = False
        self._image_print_window: Adw.ApplicationWindow | None = None
        self._image_print_entry: Gtk.Entry | None = None
        self._image_print_pages: list[int] = []
        self._show_image_action: Gio.SimpleAction | None = None
        self._back_to_text_button: Gtk.Button | None = None
        self._toc_categories: list[TocCategory] = []
        self._toc_load_generation = 0
        self._ai_panel_revealer: Gtk.Revealer | None = None
        self._ai_panel_root: Gtk.Widget | None = None
        self._ai_panel_header: Gtk.Widget | None = None
        self._ai_view_stack: Adw.ViewStack | None = None
        self._ai_view_buttons: dict[str, Gtk.ToggleButton] = {}
        self._ai_view_toggle_guard = False
        self._ai_controls_stack: Gtk.Stack | None = None
        self._overview_scroller: Gtk.ScrolledWindow | None = None
        self._overview_buffer: Gtk.TextBuffer | None = None
        self._overview_markdown = ""
        self._case_visual: CaseVisual | None = None
        self._ai_output_scrollers: list[Gtk.ScrolledWindow] = []
        self._ai_panel_resize_tick_id: int | None = None
        self._ai_panel_layout_idle_id: int | None = None
        self._ai_panel_post_render_tick_id: int | None = None
        self._ai_panel_post_render_frames = 0
        self._last_ai_panel_host_height = -1
        self._ai_status_label: Gtk.Label | None = None
        self._ai_spinner: Gtk.Spinner | None = None
        self._ai_settings_window: AiSettingsWindow | None = None
        self._research_skills_picker: ResearchSkillsPicker | None = None
        self._skill_launch_token: object | None = None
        self._skill_replacement_dialog: Adw.MessageDialog | None = None
        self._agent_question_entry: Gtk.Entry | None = None
        self._agent_followup_entry: Gtk.Entry | None = None
        self._agent_ask_row: Gtk.Box | None = None
        self._agent_submit_button: Gtk.Button | None = None
        self._agent_followup_endpoint: FollowUpEndpoint | None = None
        self._agent_followup_runtime_dir: Path | None = None
        self._agent_followup_generation = 0
        self._agent_followup_pending = False
        self._agent_followup_draft = ""
        self._agent_followup_status = ""
        self._agent_question_queue: list[str] = []
        self._agent_output_header: Gtk.Widget | None = None
        self._agent_subview_host: Gtk.Box | None = None
        self._agent_subview_name = AGENT_SUBVIEW_SESSION
        self._agent_answer_scroller: Gtk.ScrolledWindow | None = None
        self._agent_session_widget: Gtk.Widget | None = None
        self._agent_answer_button: Gtk.ToggleButton | None = None
        self._agent_session_button: Gtk.ToggleButton | None = None
        self._agent_subview_toggle_guard = False
        self._agent_answer_poll_id: int | None = None
        self._agent_workspace_path: Path | None = None
        self._agent_research_pin = None
        self._agent_run_id = ""
        self._agent_answer_artifact_path: Path | None = None
        self._agent_answer_revision = 0
        self._agent_answer_diagnostics: dict[str, Any] = {}
        self._agent_answer_status = ""
        self._agent_last_answer_text = ""
        self._agent_terminal: Any | None = None
        self._agent_terminal_pid: int | None = None
        self._agent_spawn_cancel: Gio.Cancellable | None = None
        self._agent_terminal_active = False
        self._agent_initial_question = ""
        self._agent_live_snapshot: AgentAnswerSnapshot | None = None
        self._agent_displayed_snapshot: AgentAnswerSnapshot | None = None
        self._agent_displayed_is_saved = False
        self._agent_saved_ids: set[str] = set()
        self._saved_answers_popover: SavedAnswersPopover | None = None
        self._saved_answers_button: Adw.SplitButton | None = None
        self._save_answer_button: Gtk.Button | None = None
        self._print_answer_button: Gtk.Button | None = None
        self._answer_pdf_request: _AnswerPDFRequest | None = None
        self._answer_pdf_deletions: set[str] = set()
        self._latest_answer_button: Gtk.Button | None = None
        self._latest_answer_pending = False
        self._last_saved_answer_id = ""
        self._saved_answers_listing: SavedAnswerListing = SavedAnswerListing()
        self._save_answer_in_flight = False
        self._saved_answers_generation = 0
        self._saved_answers_queue: "queue.Queue[Any]" = queue.Queue()
        self._saved_answers_worker: threading.Thread | None = None
        self._answer_positions = AnswerPositionCache(ANSWER_POSITION_MAX_CAPACITY)
        self._case_generation = 0
        self._answer_badges = AnswerBadges(self)
        self.connect('shutdown', lambda *_: self._answer_badges.close())
        self._answer_position_generation = 0
        self._answer_navigation_generation = 0
        self._answer_position_restore_source_id: int | None = None
        self._answer_position_pending: tuple[int, str, int, float, int] | None = None
        self._answer_position_restore_attempts = 0
        self._answer_position_restore_geometry: tuple[float, float, float] | None = None
        self._answer_position_restore_stable_passes = 0
        self._scroller_height_bounds: dict[int, tuple[int, int]] = {}
        self._view_state = FocusViewState()

    @property
    def text_dir(self) -> Path:
        return self._record_layout.text_dir

    @property
    def images_dir(self) -> Path:
        return self._record_layout.images_dir

    @property
    def toc_path(self) -> Path:
        return self._record_layout.toc_path

    @property
    def transcript_page_number_series_path(self) -> Path:
        return self._record_layout.transcript_page_number_series_path

    def _choose_icon(self, *names: str) -> str:
        if not names:
            return ""
        display = self.win.get_display() if self.win else Gdk.Display.get_default()
        theme = Gtk.IconTheme.get_for_display(display) if display else None
        if theme:
            for name in names:
                try:
                    if theme.has_icon(name):
                        return name
                except TypeError:
                    continue
        return names[0]

    def _build_header_icon(self, *icon_names: str) -> Gtk.Image:
        icon = Gtk.Image.new_from_icon_name(self._choose_icon(*icon_names))
        icon.add_css_class("focus-toggle-icon")
        icon.set_valign(Gtk.Align.CENTER)
        return icon

    def _build_pdf_button(self, label: str) -> Gtk.Button:
        asset = Path(__file__).parent / "ui" / "icons" / "focus-pdf-symbolic.svg"
        icon = Gio.FileIcon.new(Gio.File.new_for_path(str(asset)))
        button = Gtk.Button(child=Gtk.Image.new_from_gicon(icon), valign=Gtk.Align.CENTER)
        button.add_css_class("image-button")
        button.add_css_class("flat")
        button.set_tooltip_text(label)
        self._set_accessible_label(button, label)
        return button

    def _build_labeled_icon(self, label: str, *icon_names: str) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        content.set_valign(Gtk.Align.CENTER)
        if icon_names:
            icon = self._build_header_icon(*icon_names)
            icon.set_pixel_size(16)
            content.append(icon)
        content.append(Gtk.Label(label=label))
        return content

    @staticmethod
    def _set_accessible_label(widget: Gtk.Widget, label: str) -> None:
        try:
            widget.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [label],
            )
        except (AttributeError, TypeError):
            pass

    def _scan_pages(self) -> None:
        # A reload may replace the mapping without changing physical page numbers.
        self._reset_record_margins()
        self._answer_badges.reset()
        self._refresh_case_overview()
        self._clear_citation_extent()
        self._clear_grep_state()
        self._minute_order_return = None
        if self._minute_order_return_button:
            self._minute_order_return_button.set_visible(False)
        self._cancel_record_viewport_restore()
        self._reading_presentation = None
        self._reading_page = None
        self._reading_snapshot = None
        self._reading_pages = frozenset()
        if self._reading_status:
            self._reading_status.set_visible(False)
        self._category_base_index = {}
        self._category_index = {}
        self._toc_categories = []
        self._toc_load_generation += 1
        self.page_to_path.clear()
        self.pages.clear()
        self._sync_citation_buttons()
        self._refresh_category_appearance()
        self._rebuild_toc_sidebar()
        self._page_cache.clear()
        self._page_search_cache.clear()
        self._page_search_map_cache.clear()
        self._transcript_page_index = load_transcript_page_index(
            self._record_layout.transcript_page_numbers_path
        )
        self._hearing_boundaries = load_record_boundaries(
            self._record_layout.hearing_boundaries_path
        )
        self._minute_boundaries = load_record_boundaries(
            self._record_layout.minutes_boundaries_path
        )
        text_dir = self.text_dir
        if not text_dir.exists():
            self._sync_agent_answer_buffer()
            return
        for p in text_dir.iterdir():
            if not p.is_file():
                continue
            m = PAGE_RE.match(p.name)
            if m:
                num = int(m.group("num"))
                self.page_to_path[num] = p
        self.pages = sorted(self.page_to_path.keys())
        self._sync_citation_buttons()
        self._category_base_index = load_category_index(self._record_layout, self.pages)
        self._category_index = dict(self._category_base_index)
        strict_index = load_category_index(
            self._record_layout, self.pages, require_nonconflicting_body=True,
            generic_identity_only=True
        )
        self._reading_pages = frozenset(
            page for page, item in strict_index.items()
            if item.category == Category.HEARING and item.status == "classified"
            and item.provenance in {"transcript", "source_map", "boundary"}
        )
        self._sync_agent_answer_buffer()
        self._start_record_margins()

    def _current_toc_path(self) -> Path:
        return self.toc_path

    def _load_toc_from_disk_async(self) -> None:
        toc_path = self._current_toc_path()
        self._toc_load_generation += 1
        generation = self._toc_load_generation
        target_dir = self.input_dir

        def worker() -> None:
            text, error = read_toc_text(toc_path)
            GLib.idle_add(self._on_toc_text_loaded, generation, text, error, target_dir)

        threading.Thread(target=worker, daemon=True).start()

    def _on_toc_text_loaded(
        self,
        generation: int,
        text: str,
        error: str | None,
        target_dir: Path,
    ) -> bool:
        if generation != self._toc_load_generation:
            return False
        if target_dir != self.input_dir:
            return False
        if error:
            self._transient_toast(error)
        self._update_toc_from_text(text)
        return False

    def _update_toc_from_text(self, text: str) -> None:
        self._toc_categories = parse_toc_text(text)
        self._category_index = with_toc_fallback(self._category_base_index, self._toc_categories)
        self._refresh_category_appearance()
        self._rebuild_toc_sidebar()
        self._refresh_summary_availability()

    def on_toc_text_updated(self, text: str) -> None:
        self._toc_load_generation += 1
        self._update_toc_from_text(text)

    def _nearest_index_for(self, page_num: int) -> int:
        if not self.pages:
            return 0
        pos = bisect.bisect_left(self.pages, page_num)
        if pos == 0:
            return 0
        if pos == len(self.pages):
            return len(self.pages) - 1
        before = self.pages[pos - 1]
        after = self.pages[pos]
        if page_num - before <= after - page_num:
            return pos - 1
        return pos

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        # GTK forwards this to the already-running instance, unlike arguments
        # parsed only in the second process before app.run().
        args = command_line.get_arguments()[1:]
        if len(args) > 1:
            command_line.printerr("Only one directory argument is supported.\n")
            return 2
        if args:
            try:
                target = _prepare_cli_input_dir(args[0])
            except SystemExit as exc:
                return int(exc.code)
            if target != self.input_dir:
                if self.win is None:
                    self.input_dir = target
                    self._record_layout = _resolve_record_layout(target)
                    self._case_name = _read_case_name(self._record_layout.root)
                else:
                    # CLI overrides are one-time; only the picker saves a case.
                    self._apply_input_dir(target, persist=False)
                    self.win.present()
                    return 0
        self.activate()
        return 0

    def on_activate(self, app: Gio.Application) -> None:  # noqa: ARG002
        self._scan_pages()
        self._ensure_window()
        self._reload_saved_answers()
        self._load_toc_from_disk_async()
        if self.pages:
            self.current_index = 0
            self._load_current()
            self._persist_active_view_state()
        else:
            self._set_window_title("No pages found")
            self._set_text(self._empty_record_message())
        if self.win:
            self.win.present()

    def _empty_record_message(self) -> str:
        return (
            f"No .txt pages found in:\n{self.text_dir}\n\n"
            "Choose Open Case… to select an existing record folder containing "
            "text_pages/ or legacy text_record/."
        )

    @staticmethod
    def _build_open_case_button() -> Gtk.Button:
        button = Gtk.Button()
        icon = Gtk.Image.new_from_icon_name("folder-open-symbolic")
        icon.add_css_class("dim-label")
        button.set_child(icon)
        button.update_property([Gtk.AccessibleProperty.LABEL], ["Open Case…"])
        button.add_css_class("flat")
        button.set_valign(Gtk.Align.CENTER)
        button.set_action_name("app.choose_input")
        button.set_tooltip_text(
            "Open a case bundle to replace the currently displayed case"
        )
        return button

    @staticmethod
    def _build_document_menu() -> Gio.Menu:
        menu = Gio.Menu()
        menu.append("Transcript Page Breakdown", "app.show_transcript_breakdown")
        menu.append("Print Images", "app.print_images")
        return menu

    def _ensure_window(self) -> None:
        if self.win:
            return

        self.win = Adw.ApplicationWindow(application=self)
        self.win.connect("notify::is-active", self._on_window_active_changed)
        self.win.add_css_class("focus-window")
        self.win.set_default_size(900, 700)
        self.win.connect("close-request", self._on_main_window_close_request)
        win_display = self.win.get_display()
        if win_display:
            Gtk.StyleContext.add_provider_for_display(
                win_display,
                _chrome_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        toolbar = Adw.ToolbarView()
        self.win.set_content(toolbar)

        header = Adw.HeaderBar()
        header.add_css_class("flat")
        header.add_css_class("focus-header")

        self._title_widget = Adw.WindowTitle(title="Focus")
        header.set_title_widget(self._title_widget)

        header.pack_start(self._build_open_case_button())

        # Hamburger menu on the right
        menu_model = Gio.Menu()
        settings_menu = Gio.Menu()
        settings_menu.append("Settings", "app.open_ai_settings")
        menu_model.append_section(None, settings_menu)

        menu_model.append_section(None, self._build_document_menu())

        reference_menu = Gio.Menu()
        reference_menu.append("Keyboard Shortcuts", "app.show_shortcuts")
        reference_menu.append("D-Bus Commands", "app.show_dbus_commands")
        menu_model.append_section(None, reference_menu)

        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu_button.set_menu_model(menu_model)
        menu_button.add_css_class("flat")
        menu_button.set_valign(Gtk.Align.CENTER)

        trailing_header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        trailing_header_box.set_valign(Gtk.Align.CENTER)
        trailing_header_box.append(menu_button)
        header.pack_end(trailing_header_box)

        # Place headerbar in main window
        toolbar.add_top_bar(header)

        self.textview = Gtk.TextView(editable=False, monospace=False, wrap_mode=Gtk.WrapMode.WORD)
        self.textview.set_hexpand(True)
        self.textview.set_vexpand(True)
        self.textview.set_name("page-text")
        self.textview.set_top_margin(12)
        self.textview.set_bottom_margin(12)
        self.textview.set_left_margin(16)
        self.textview.set_right_margin(16)
        self.textview.set_cursor_visible(False)
        self.textview.get_buffer().connect(
            "notify::has-selection",
            self._on_search_selection_changed,
        )
        self._apply_text_color(DEFAULT_TEXT_COLOR)
        self._install_textview_link_controllers()

        self.scroller = Gtk.ScrolledWindow()
        self.scroller.add_css_class("focus-scroller")
        self.scroller.add_css_class("focus-page-rounded")
        self.scroller.set_hexpand(True)
        self.scroller.set_vexpand(True)
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_placement(Gtk.CornerType.TOP_LEFT)
        self.scroller.set_propagate_natural_height(False)
        self.scroller.set_min_content_height(0)
        self.scroller.set_size_request(-1, 0)
        self.scroller.set_child(self.textview)
        self._text_scroll_overlay = Gtk.Overlay()
        self._text_scroll_overlay.set_hexpand(True)
        self._text_scroll_overlay.set_vexpand(True)
        self._text_scroll_overlay.set_child(self.scroller)

        self._image_preview_picture = Gtk.Picture()
        self._image_preview_picture.add_css_class("focus-image-preview")
        self._image_preview_picture.set_hexpand(False)
        self._image_preview_picture.set_vexpand(False)
        self._image_preview_picture.set_halign(Gtk.Align.CENTER)
        self._image_preview_picture.set_valign(Gtk.Align.CENTER)
        self._image_preview_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self._image_preview_picture.set_can_shrink(True)
        self._image_preview_picture.set_overflow(Gtk.Overflow.HIDDEN)

        self._image_preview_button = Gtk.Button()
        self._image_preview_button.add_css_class("flat")
        self._image_preview_button.add_css_class("focus-image-preview-button")
        self._image_preview_button.set_halign(Gtk.Align.CENTER)
        self._image_preview_button.set_valign(Gtk.Align.START)
        self._image_preview_button.set_focus_on_click(False)
        self._image_preview_button.set_size_request(IMAGE_PREVIEW_RAIL_WIDTH, -1)
        self._image_preview_button.set_child(self._image_preview_picture)
        self._image_preview_button.set_visible(False)
        self._image_preview_button.connect("clicked", self._on_image_preview_clicked)

        self._image_preview_rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._image_preview_rail.add_css_class("focus-image-preview-rail")
        self._image_preview_rail.set_hexpand(False)
        self._image_preview_rail.set_vexpand(True)
        self._image_preview_rail.set_halign(Gtk.Align.END)
        self._image_preview_rail.set_valign(Gtk.Align.FILL)
        self._image_preview_rail.set_size_request(IMAGE_PREVIEW_RAIL_WIDTH, -1)
        self._image_preview_rail.append(self._build_right_scroll_zone())
        self._image_preview_rail.append(self._image_preview_button)

        self._text_mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._text_mode_box.add_css_class("focus-text-mode")
        self._text_mode_box.set_hexpand(True)
        self._text_mode_box.set_vexpand(True)
        self._text_mode_box.append(self._text_scroll_overlay)
        self._text_mode_box.append(self._image_preview_rail)

        self._image_picture = Gtk.Picture()
        self._image_picture.set_hexpand(False)
        self._image_picture.set_vexpand(False)
        self._image_picture.set_halign(Gtk.Align.START)
        self._image_picture.set_valign(Gtk.Align.START)
        self._image_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self._image_picture.set_can_shrink(True)
        for button in (Gdk.BUTTON_PRIMARY, Gdk.BUTTON_SECONDARY):
            image_click = Gtk.GestureClick.new()
            image_click.set_button(button)
            image_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            image_click.connect("pressed", self._on_image_pressed)
            self._image_picture.add_controller(image_click)

        self._image_fixed = Gtk.Fixed()
        self._image_fixed.set_hexpand(False)
        self._image_fixed.set_vexpand(False)
        self._image_fixed.set_halign(Gtk.Align.START)
        self._image_fixed.set_valign(Gtk.Align.START)
        self._image_fixed.put(self._image_picture, 0, 0)

        self._image_scroller = Gtk.ScrolledWindow()
        self._image_scroller.add_css_class("focus-scroller")
        self._image_scroller.add_css_class("focus-image-scroller")
        self._image_scroller.add_css_class("focus-page-rounded")
        self._image_scroller.set_hexpand(True)
        self._image_scroller.set_vexpand(True)
        self._image_scroller.set_halign(Gtk.Align.FILL)
        self._image_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._image_scroller.set_propagate_natural_height(False)
        self._image_scroller.set_propagate_natural_width(False)
        self._image_scroller.set_min_content_height(0)
        self._image_scroller.set_size_request(-1, 0)
        self._image_scroller.set_child(self._image_fixed)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content_box.set_hexpand(True)
        content_box.set_vexpand(True)

        self._content_stack = Gtk.Stack()
        self._content_stack.set_hexpand(True)
        self._content_stack.set_vexpand(True)
        self._content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._content_stack.set_transition_duration(120)
        self._content_stack.set_hhomogeneous(False)
        self._content_stack.set_vhomogeneous(False)
        self._content_stack.add_named(self._text_mode_box, "text")
        self._content_stack.add_named(self._image_scroller, "image")
        self._content_stack.set_visible_child_name("text")

        self._content_overlay = Gtk.Overlay()
        self._content_overlay.set_hexpand(True)
        self._content_overlay.set_vexpand(True)
        self._content_overlay.set_child(self._content_stack)

        self._ai_panel_revealer = Gtk.Revealer()
        self._ai_panel_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._ai_panel_revealer.set_reveal_child(False)

        ai_panel_root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        ai_panel_root.set_hexpand(True)
        ai_panel_root.set_vexpand(False)
        ai_panel_root.set_margin_top(12)
        ai_panel_root.set_margin_bottom(8)
        ai_panel_root.set_margin_start(12)
        ai_panel_root.set_margin_end(12)
        ai_panel_root.add_css_class("ai-output-frame")
        self._ai_panel_root = ai_panel_root

        ai_header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        ai_header.set_hexpand(True)
        self._ai_panel_header = ai_header

        self._ai_view_stack = Adw.ViewStack()
        try:
            self._ai_view_stack.set_transition_type(Adw.ViewStackTransitionType.CROSSFADE)
        except AttributeError:
            # Older libadwaita versions may not expose transition helpers; fall back to defaults.
            try:
                self._ai_view_stack.set_property("transition-type", Adw.ViewStackTransitionType.CROSSFADE)
            except Exception:
                pass
        self._ai_view_stack.set_hhomogeneous(False)
        self._ai_view_stack.set_vhomogeneous(False)
        self._ai_view_stack.set_vexpand(True)
        self._ai_view_stack.connect("notify::visible-child-name", self._on_ai_view_changed)

        # Keep both groups on one row when they fit; wrap Saved Answers rather
        # than forcing tiled/resized windows below the Case Tools minimum width.
        ai_nav_row = self._build_wrapping_controls_box()
        ai_nav_row.set_max_children_per_line(2)
        ai_nav_row.add_css_class("focus-case-tools-nav")
        ai_nav_row.set_hexpand(True)
        ai_nav_row.set_valign(Gtk.Align.CENTER)

        ai_mode_strip = self._build_wrapping_controls_box()
        ai_mode_strip.set_column_spacing(2)
        ai_mode_strip.set_max_children_per_line(6)
        ai_mode_strip.add_css_class("focus-pill-group")
        ai_mode_strip.set_halign(Gtk.Align.START)
        ai_mode_strip.set_valign(Gtk.Align.CENTER)

        agent_mode_button = self._build_ai_mode_button(
            "Agent Q&A",
            AI_VIEW_AGENT_QA,
            "Ask citation-grounded questions with the embedded PI Agent",
            ("dialog-question-symbolic", "system-search-symbolic"),
        )
        ai_mode_strip.insert(agent_mode_button, -1)

        overview_button = self._build_ai_mode_button(
            "Case Overview",
            AI_VIEW_CASE_OVERVIEW,
            "Read the prepared overview",
            ("view-list-symbolic", "text-x-generic-symbolic"),
        )
        ai_mode_strip.insert(overview_button, -1)

        hearings_button = self._build_summary_mode_button(
            "Hearings",
            SUMMARY_SOURCE_HEARING,
            "Open hearing summaries",
            ("x-office-calendar-symbolic", "document-open-symbolic"),
        )
        ai_mode_strip.insert(hearings_button, -1)

        reports_button = self._build_summary_mode_button(
            "Reports",
            SUMMARY_SOURCE_REPORTS,
            "Open report summaries",
            ("text-x-generic-symbolic", "document-open-symbolic"),
        )
        ai_mode_strip.insert(reports_button, -1)

        motions_button = self._build_summary_mode_button(
            "Motions", SUMMARY_SOURCE_MOTIONS, "Open motion summaries",
            ("text-x-generic-symbolic", "document-open-symbolic"),
        )
        ai_mode_strip.insert(motions_button, -1)

        minutes_button = self._build_summary_mode_button(
            "Minute Orders",
            SUMMARY_SOURCE_MINUTES,
            "Open minute-order summaries",
            ("text-x-generic-symbolic", "document-open-symbolic"),
        )
        ai_mode_strip.insert(minutes_button, -1)
        ai_nav_row.insert(ai_mode_strip, -1)
        self._refresh_summary_availability()

        # Saved Answers is a labeled split button kept at the right end of the
        # case-tools bar, away from the view toggles. The main part resumes the
        # most recently viewed saved answer; the arrow opens the full library.
        self._saved_answers_popover = SavedAnswersPopover(
            on_select=self._on_saved_answer_selected,
            on_delete=self._on_saved_answer_delete_requested,
            on_opened=self._on_saved_answers_opened,
            on_primary=self._on_saved_answer_primary,
        )
        self._saved_answers_button = self._saved_answers_popover.button
        self._saved_answers_button.set_halign(Gtk.Align.END)
        ai_nav_row.insert(self._saved_answers_button, -1)
        ai_header.append(ai_nav_row)

        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        status_row.add_css_class("focus-case-tools-status-row")
        status_row.set_hexpand(True)
        self._ai_spinner = Gtk.Spinner(spinning=False)
        self._ai_spinner.set_size_request(16, 16)
        self._ai_spinner.set_valign(Gtk.Align.CENTER)
        self._ai_spinner.set_visible(False)
        status_row.append(self._ai_spinner)
        self._ai_status_label = Gtk.Label(label="", xalign=0)
        self._ai_status_label.add_css_class("focus-case-tools-status")
        self._ai_status_label.set_hexpand(True)
        self._ai_status_label.set_single_line_mode(True)
        self._ai_status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._ai_status_label.set_accessible_role(Gtk.AccessibleRole.STATUS)
        status_row.append(self._ai_status_label)
        ai_header.append(status_row)

        self._ai_controls_stack = Gtk.Stack()
        self._ai_controls_stack.set_hexpand(True)
        self._ai_controls_stack.set_hhomogeneous(False)
        self._ai_controls_stack.set_vhomogeneous(False)
        self._ai_controls_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        ai_header.append(self._ai_controls_stack)

        ai_panel_root.append(ai_header)

        agent_view = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        agent_view.set_hexpand(True)
        agent_view.set_vexpand(True)
        agent_header_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        agent_header_controls.add_css_class("focus-agent-composer")
        agent_header_controls.set_hexpand(True)
        agent_header_controls.set_valign(Gtk.Align.CENTER)

        agent_ask_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        agent_ask_row.add_css_class("focus-agent-composer-row")
        agent_ask_row.set_hexpand(True)
        agent_ask_row.set_homogeneous(True)
        agent_ask_row.set_valign(Gtk.Align.CENTER)

        self._agent_question_entry = Gtk.Entry()
        self._agent_question_entry.set_hexpand(True)
        self._agent_question_entry.set_width_chars(12)
        self._agent_question_entry.set_placeholder_text("New question…")
        self._agent_question_entry.update_property(
            [Gtk.AccessibleProperty.LABEL], ["New Agent question"]
        )
        self._agent_question_entry.set_tooltip_text(
            "Enter starts a new Agent query and replaces the current conversation"
        )
        self._agent_question_entry.connect("activate", self._on_agent_question_activate)
        agent_ask_row.append(self._agent_question_entry)

        self._agent_followup_entry = Gtk.Entry()
        self._agent_followup_entry.set_hexpand(True)
        self._agent_followup_entry.set_width_chars(12)
        self._agent_followup_entry.set_placeholder_text("Follow up…")
        self._agent_followup_entry.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Agent follow-up question"]
        )
        self._agent_followup_entry.set_tooltip_text(
            "Enter continues the live Pi conversation. Available after a question starts a session."
        )
        self._agent_followup_entry.connect("activate", self._on_agent_followup_activate)
        self._agent_followup_entry.connect("changed", self._on_agent_followup_changed)
        agent_ask_row.append(self._agent_followup_entry)
        self._agent_ask_row = agent_ask_row
        self._research_skills_picker = ResearchSkillsPicker(self._start_research_skill)
        agent_header_controls.append(self._research_skills_picker)
        agent_header_controls.append(agent_ask_row)
        self.on_research_settings_changed()

        self._agent_submit_button = None
        self._refresh_agent_followup_state()

        agent_output_header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        agent_output_header.add_css_class("focus-agent-output-header")
        agent_output_header.set_hexpand(True)
        agent_output_header.set_visible(False)

        agent_subview_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        agent_subview_strip.add_css_class("focus-pill-group")
        agent_subview_strip.set_hexpand(True)
        agent_subview_strip.set_valign(Gtk.Align.CENTER)

        self._agent_answer_button = self._build_agent_subview_button(
            "Answer",
            AGENT_SUBVIEW_ANSWER,
            "Show the latest linked Agent final answer",
        )
        agent_subview_strip.append(self._agent_answer_button)

        self._agent_session_button = self._build_agent_subview_button(
            "Session",
            AGENT_SUBVIEW_SESSION,
            "Show the embedded Agent terminal session",
        )
        agent_subview_strip.append(self._agent_session_button)

        self._save_answer_button = Gtk.Button(label="Save Answer")
        self._save_answer_button.add_css_class("flat")
        self._save_answer_button.add_css_class("no-bold")
        self._save_answer_button.add_css_class("focus-pill-segment")
        self._save_answer_button.set_valign(Gtk.Align.CENTER)
        self._save_answer_button.set_sensitive(False)
        self._save_answer_button.set_tooltip_text("Save the displayed Agent answer for this case")
        self._save_answer_button.connect("clicked", self._on_save_answer_clicked)
        agent_subview_strip.append(self._save_answer_button)

        self._print_answer_button = self._build_pdf_button("Open printable PDF")
        self._print_answer_button.add_css_class("focus-pill-segment")
        self._print_answer_button.set_visible(False)
        self._print_answer_button.connect("clicked", self._on_print_answer_clicked)
        agent_subview_strip.append(self._print_answer_button)

        self._latest_answer_button = Gtk.Button(label="Latest Answer")
        self._latest_answer_button.add_css_class("flat")
        self._latest_answer_button.add_css_class("no-bold")
        self._latest_answer_button.add_css_class("focus-pill-segment")
        self._latest_answer_button.set_valign(Gtk.Align.CENTER)
        self._latest_answer_button.set_visible(False)
        self._latest_answer_button.set_tooltip_text("Return to the latest live Agent answer")
        self._latest_answer_button.connect("clicked", self._on_latest_answer_clicked)
        agent_subview_strip.append(self._latest_answer_button)
        agent_output_header.append(agent_subview_strip)

        self._agent_output_header = agent_output_header
        agent_view.append(agent_output_header)

        self._agent_subview_host = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._agent_subview_host.set_hexpand(True)
        self._agent_subview_host.set_vexpand(True)

        agent_answer_scroller = self._build_ai_output_view(AI_VIEW_AGENT_QA)
        self._agent_answer_scroller = agent_answer_scroller
        self._agent_subview_host.append(agent_answer_scroller)

        if Vte is not None:
            agent_terminal_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            agent_terminal_frame.set_hexpand(True)
            agent_terminal_frame.set_vexpand(True)
            agent_terminal_frame.add_css_class("focus-agent-terminal-frame")
            agent_terminal_frame.set_overflow(Gtk.Overflow.HIDDEN)

            agent_terminal = self._build_agent_terminal()
            agent_terminal_frame.append(agent_terminal)
            self._agent_session_widget = agent_terminal_frame
            self._agent_subview_host.append(agent_terminal_frame)
            self._agent_terminal = agent_terminal
        else:
            agent_missing = Gtk.Label(
                label=(
                    "Embedded terminal support requires GTK4 VTE "
                    "(gir1.2-vte-3.91 and libvte-2.91-gtk4-0)."
                ),
                xalign=0,
            )
            agent_missing.set_wrap(True)
            agent_missing.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            agent_missing.add_css_class("dim-label")
            self._agent_session_widget = agent_missing
            self._agent_subview_host.append(agent_missing)

        agent_view.append(self._agent_subview_host)
        self._set_agent_subview(AGENT_SUBVIEW_SESSION)

        file_view = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        file_view.set_hexpand(True)
        file_view.set_vexpand(True)
        summary_row = self._build_wrapping_controls_box()

        self._summary_search_entry = Gtk.SearchEntry()
        self._summary_search_entry.set_placeholder_text("Search this summary")
        self._summary_search_entry.set_width_chars(18)
        self._summary_search_entry.set_max_width_chars(32)
        self._summary_search_entry.set_hexpand(True)
        self._summary_search_entry.set_valign(Gtk.Align.CENTER)
        self._summary_search_entry.connect("search-changed", self._on_summary_search_changed)
        self._summary_search_entry.connect("activate", self._on_summary_search_activate)
        summary_row.insert(self._summary_search_entry, -1)

        self._summary_progress_label = Gtk.Label(label="0%")
        self._summary_progress_label.add_css_class("dim-label")
        self._summary_progress_label.set_valign(Gtk.Align.CENTER)
        self._summary_progress_label.set_xalign(1.0)
        self._summary_progress_label.set_width_chars(6)
        self._summary_progress_label.set_single_line_mode(True)
        self._summary_progress_label.set_ellipsize(Pango.EllipsizeMode.END)
        summary_row.insert(self._summary_progress_label, -1)

        self._summary_prev_page_button = Gtk.Button(icon_name="go-previous-symbolic")
        self._summary_prev_page_button.add_css_class("flat")
        self._summary_prev_page_button.add_css_class("no-bold")
        self._summary_prev_page_button.set_valign(Gtk.Align.CENTER)
        self._summary_prev_page_button.set_tooltip_text("Previous summary page")
        self._summary_prev_page_button.connect(
            "clicked", self._on_summary_prev_page_clicked
        )
        self._summary_prev_page_button.set_visible(False)
        summary_row.insert(self._summary_prev_page_button, -1)

        self._summary_page_entry = Gtk.Entry()
        self._summary_page_entry.set_width_chars(3)
        self._summary_page_entry.set_max_width_chars(4)
        self._summary_page_entry.set_alignment(1.0)
        self._summary_page_entry.set_valign(Gtk.Align.CENTER)
        self._summary_page_entry.set_tooltip_text("Jump to a summary page number")
        self._summary_page_entry.connect(
            "activate", self._on_summary_page_entry_activate
        )
        self._summary_page_entry.set_visible(False)
        summary_row.insert(self._summary_page_entry, -1)

        self._summary_page_total_label = Gtk.Label(label="of 1")
        self._summary_page_total_label.add_css_class("dim-label")
        self._summary_page_total_label.set_valign(Gtk.Align.CENTER)
        self._summary_page_total_label.set_visible(False)
        summary_row.insert(self._summary_page_total_label, -1)

        self._summary_next_page_button = Gtk.Button(icon_name="go-next-symbolic")
        self._summary_next_page_button.add_css_class("flat")
        self._summary_next_page_button.add_css_class("no-bold")
        self._summary_next_page_button.set_valign(Gtk.Align.CENTER)
        self._summary_next_page_button.set_tooltip_text("Next summary page")
        self._summary_next_page_button.connect(
            "clicked", self._on_summary_next_page_clicked
        )
        self._summary_next_page_button.set_visible(False)
        summary_row.insert(self._summary_next_page_button, -1)

        self._summary_open_pdf_button = self._build_pdf_button("Open summary PDF")
        self._summary_open_pdf_button.connect(
            "clicked", self._on_summary_open_pdf_clicked
        )
        self._summary_open_pdf_button.set_visible(False)
        summary_row.insert(self._summary_open_pdf_button, -1)

        self._summary_bookmark_action_button = Gtk.Button(label="Set Bookmark")
        self._summary_bookmark_action_button.add_css_class("flat")
        self._summary_bookmark_action_button.add_css_class("no-bold")
        self._summary_bookmark_action_button.set_valign(Gtk.Align.CENTER)
        self._summary_bookmark_action_button.set_tooltip_text("Bookmark the top visible summary line")
        self._summary_bookmark_action_button.connect("clicked", self._on_summary_bookmark_clicked)
        summary_row.insert(self._summary_bookmark_action_button, -1)

        self._summary_return_bookmark_action_button = Gtk.Button(label="Return")
        self._summary_return_bookmark_action_button.add_css_class("flat")
        self._summary_return_bookmark_action_button.add_css_class("no-bold")
        self._summary_return_bookmark_action_button.set_valign(Gtk.Align.CENTER)
        self._summary_return_bookmark_action_button.set_tooltip_text("Jump to the saved summary bookmark")
        self._summary_return_bookmark_action_button.connect(
            "clicked",
            self._on_summary_return_bookmark_clicked,
        )
        summary_row.insert(self._summary_return_bookmark_action_button, -1)

        self._refresh_summary_actions_state()

        if self._ai_controls_stack:
            self._ai_controls_stack.add_named(agent_header_controls, AI_VIEW_AGENT_QA)
            self._case_visual = CaseVisual(self)
            self._ai_controls_stack.add_named(self._case_visual.controls, AI_VIEW_CASE_OVERVIEW)
            self._ai_controls_stack.add_named(summary_row, AI_VIEW_FILE)
            self._ai_controls_stack.set_visible_child_name(AI_VIEW_AGENT_QA)

        self._summary_view = Gtk.TextView(editable=False, monospace=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._summary_view.add_css_class("ai-output-view")
        self._summary_view.set_hexpand(True)
        self._summary_view.set_vexpand(True)
        self._summary_view.set_top_margin(6)
        self._summary_view.set_bottom_margin(6)
        self._summary_view.set_left_margin(6)
        self._summary_view.set_right_margin(6)
        self._summary_view.set_cursor_visible(False)
        self._summary_view.connect("map", self._on_summary_view_mapped)
        self._summary_buffer = self._summary_view.get_buffer()
        self._summary_buffer.connect(
            "notify::has-selection",
            self._on_search_selection_changed,
        )
        self._install_summary_link_controllers()

        self._summary_scroller = Gtk.ScrolledWindow()
        self._summary_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._summary_scroller.set_hexpand(True)
        self._summary_scroller.set_vexpand(True)
        self._summary_scroller.set_propagate_natural_height(True)
        self._summary_scroller.set_min_content_height(EMBEDDED_AI_OUTPUT_MIN_HEIGHT)
        self._summary_scroller.set_max_content_height(AI_OUTPUT_MAX_HEIGHT)
        self._summary_scroller.set_child(self._summary_view)
        self._connect_summary_scroll_watch()
        self._ai_output_scrollers.append(self._summary_scroller)

        self._summary_navigation_warning = Gtk.Label(xalign=0, wrap=True, visible=False)
        self._summary_navigation_warning.add_css_class('warning')
        self._summary_navigation_warning.set_selectable(True)
        file_view.append(self._summary_navigation_warning)
        file_view.append(self._summary_scroller)

        self._ai_view_stack.add_titled(agent_view, AI_VIEW_AGENT_QA, "Agent Q&A")
        self._ai_view_stack.add_titled(self._build_case_overview_view(), AI_VIEW_CASE_OVERVIEW, "Case Overview")
        self._ai_view_stack.add_titled(file_view, AI_VIEW_FILE, "Show File")
        self._refresh_case_overview()
        self._ai_view_stack.set_visible_child_name(AI_VIEW_AGENT_QA)
        self._sync_ai_view_toggles(AI_VIEW_AGENT_QA)
        self._update_ai_status("", spinning=False)

        self._auto_load_summary_file()

        ai_panel_root.append(self._ai_view_stack)
        self._attach_ai_panel_to_embedded_host()
        main_root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        main_root.set_hexpand(True)
        main_root.set_vexpand(True)
        self._main_root = main_root
        main_root.append(self._ai_panel_revealer)

        self._document_shell = document_shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        document_shell.set_hexpand(True)
        document_shell.set_vexpand(True)
        document_shell.set_margin_start(12)
        document_shell.set_margin_end(12)
        document_shell.set_margin_top(0)

        # Search yields space before the citation controls. CenterBox instead
        # reserves symmetric side widths, clipping the end at small allocations.
        text_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        text_controls.set_hexpand(True)
        text_controls.set_valign(Gtk.Align.CENTER)
        text_controls.set_halign(Gtk.Align.FILL)

        page_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        page_controls.set_halign(Gtk.Align.START)
        page_controls.set_valign(Gtk.Align.CENTER)

        self._page_number_entry = Gtk.Entry()
        self._page_number_entry.add_css_class("focus-page-number-entry")
        self._page_number_entry.set_width_chars(5)
        self._page_number_entry.set_max_width_chars(8)
        self._page_number_entry.set_input_purpose(Gtk.InputPurpose.FREE_FORM)
        self._page_number_entry.set_alignment(1.0)
        self._page_number_entry.set_valign(Gtk.Align.CENTER)
        self._page_number_entry.set_tooltip_text(
            "Type a record page, citation page, or file page and press Enter (Ctrl+E)"
        )
        self._page_number_entry.connect("activate", self._on_page_number_activate)
        page_controls.append(self._page_number_entry)

        self._page_total_label = Gtk.Label(label="/ --")
        self._page_total_label.add_css_class("dim-label")
        self._page_total_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._page_total_label.set_max_width_chars(8)
        self._page_total_label.set_xalign(0.0)
        self._page_total_label.set_valign(Gtk.Align.CENTER)
        page_controls.append(self._page_total_label)

        self._record_boundary_date_label = Gtk.Label(label="")
        # Keep the complete date at its natural width; the expanding search
        # entry yields space instead of truncating record metadata.
        self._record_boundary_date_label.set_ellipsize(Pango.EllipsizeMode.NONE)
        self._record_boundary_date_label.set_xalign(0.0)
        self._record_boundary_date_label.set_valign(Gtk.Align.CENTER)
        self._record_boundary_date_label.set_margin_start(4)
        self._record_boundary_date_label.set_tooltip_text("Boundary date")
        self._record_boundary_date_label.set_visible(False)
        page_controls.append(self._record_boundary_date_label)

        self._minute_order_button = Gtk.Button()
        self._minute_order_button.add_css_class("flat")
        self._minute_order_button.add_css_class("focus-minute-order-open")
        self._minute_order_button.set_valign(Gtk.Align.CENTER)
        self._minute_order_button.set_child(Adw.ButtonContent(
            icon_name="text-x-generic-symbolic", label="Minute order",
        ))
        self._set_accessible_label(self._minute_order_button, "Minute order")
        self._minute_order_button.set_tooltip_text("Open the matching minute order (Ctrl+Shift+M)")
        self._minute_order_button.set_visible(False)
        self._minute_order_button.connect("clicked", self._on_minute_order_clicked)
        page_controls.append(self._minute_order_button)
        self._reading_status = Gtk.Label(label="Original fallback")
        self._reading_status.add_css_class("dim-label")
        self._reading_status.set_visible(False)
        page_controls.append(self._reading_status)
        text_controls.append(page_controls)

        grep_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        grep_controls.set_halign(Gtk.Align.FILL)
        grep_controls.set_hexpand(True)
        grep_controls.set_valign(Gtk.Align.CENTER)

        self._grep_entry = Gtk.SearchEntry()
        self._grep_entry.set_width_chars(1)
        self._grep_entry.set_max_width_chars(20)
        self._grep_entry.set_hexpand(True)
        self._grep_entry.set_placeholder_text("Search record")
        self._grep_entry.connect("activate", self._on_grep_entry_activate)
        self._grep_entry.connect("search-changed", self._on_grep_search_changed)
        self._grep_entry.connect("stop-search", self._on_grep_stop_search)
        grep_controls.append(self._grep_entry)

        self._grep_highlighted_button = Gtk.Button()
        self._grep_highlighted_button.add_css_class("flat")
        self._grep_highlighted_button.add_css_class("focus-subdued")
        self._grep_highlighted_button.set_valign(Gtk.Align.CENTER)
        self._grep_highlighted_button.set_tooltip_text("Search highlighted text")
        self._grep_highlighted_button.set_child(
            Gtk.Image.new_from_icon_name(
                self._choose_icon("edit-find-symbolic", "system-search-symbolic", "edit-find")
            )
        )
        self._grep_highlighted_button.set_visible(False)
        self._grep_highlighted_button.connect(
            "clicked",
            self._on_grep_search_highlighted_clicked,
        )
        grep_controls.append(self._grep_highlighted_button)

        self._grep_hit_label = Gtk.Label(label="")
        self._grep_hit_label.add_css_class("focus-search-chip")
        self._grep_hit_label.set_valign(Gtk.Align.CENTER)
        self._grep_hit_label.set_xalign(0.0)
        self._grep_hit_label.set_visible(False)
        grep_controls.append(self._grep_hit_label)

        self._grep_prev_hit_button = Gtk.Button()
        self._grep_prev_hit_button.add_css_class("flat")
        self._grep_prev_hit_button.add_css_class("focus-reader-compact")
        self._grep_prev_hit_button.set_valign(Gtk.Align.CENTER)
        self._grep_prev_hit_button.set_tooltip_text("Previous grep hit (Ctrl+Shift+G)")
        self._grep_prev_hit_button.set_child(
            Gtk.Image.new_from_icon_name(self._choose_icon("go-up-symbolic", "go-up"))
        )
        self._grep_prev_hit_button.set_visible(False)
        self._grep_prev_hit_button.connect("clicked", self._on_grep_prev_hit_clicked)
        grep_controls.append(self._grep_prev_hit_button)

        self._grep_next_hit_button = Gtk.Button()
        self._grep_next_hit_button.add_css_class("flat")
        self._grep_next_hit_button.add_css_class("focus-reader-compact")
        self._grep_next_hit_button.set_valign(Gtk.Align.CENTER)
        self._grep_next_hit_button.set_tooltip_text("Next grep hit (Ctrl+G)")
        self._grep_next_hit_button.set_child(
            Gtk.Image.new_from_icon_name(self._choose_icon("go-down-symbolic", "go-down"))
        )
        self._grep_next_hit_button.set_visible(False)
        self._grep_next_hit_button.connect("clicked", self._on_grep_next_hit_clicked)
        grep_controls.append(self._grep_next_hit_button)
        text_controls.append(grep_controls)

        end_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        end_controls.set_halign(Gtk.Align.END)
        end_controls.set_valign(Gtk.Align.CENTER)
        end_controls.set_margin_start(6)

        citation_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        citation_controls.set_size_request(-1, 34)
        self._current_page_citation_button = Gtk.Button(label="Cite page")
        self._current_page_citation_button.add_css_class("flat")
        self._current_page_citation_button.add_css_class("no-bold")
        self._current_page_citation_button.add_css_class("focus-citation-control")
        self._current_page_citation_button.add_css_class("focus-subdued")
        self._current_page_citation_button.set_valign(Gtk.Align.CENTER)
        self._current_page_citation_button.connect("clicked", self._on_current_page_citation_clicked)
        citation_controls.append(self._current_page_citation_button)

        # Keep the button alive while label/style change, preserving focus.
        self._citation_range_button = Gtk.Button()
        self._citation_range_label = Gtk.Label(label="Start range")
        self._citation_range_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self._citation_range_label.set_width_chars(12)
        self._citation_range_label.set_max_width_chars(26)
        self._citation_range_button.set_child(self._citation_range_label)
        for css_class in ("flat", "no-bold", "focus-citation-control"):
            self._citation_range_button.add_css_class(css_class)
        self._citation_range_button.set_valign(Gtk.Align.CENTER)
        self._citation_range_button.connect("clicked", self._on_citation_range_clicked)
        citation_controls.append(self._citation_range_button)
        self._citation_cancel_button = Gtk.Button(icon_name="window-close-symbolic")
        self._citation_cancel_button.add_css_class("flat")
        self._citation_cancel_button.add_css_class("focus-citation-cancel")
        self._citation_cancel_button.set_valign(Gtk.Align.CENTER)
        self._citation_cancel_button.set_tooltip_text("Cancel citation range")
        self._citation_cancel_button.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Cancel citation range"]
        )
        self._citation_cancel_button.connect("clicked", self._on_citation_cancel_clicked)
        citation_controls.append(self._citation_cancel_button)
        end_controls.append(citation_controls)
        self._sync_citation_buttons()

        self._back_to_text_button = Gtk.Button(label="Back to text")
        self._back_to_text_button.add_css_class("flat")
        self._back_to_text_button.add_css_class("focus-reader-compact")
        self._back_to_text_button.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Back to text"]
        )
        self._back_to_text_button.set_valign(Gtk.Align.CENTER)
        self._back_to_text_button.set_tooltip_text("Return to text (Ctrl+I toggles image view)")
        self._back_to_text_button.connect("clicked", self._on_back_to_text_clicked)
        end_controls.append(self._back_to_text_button)
        text_controls.append(end_controls)
        self._refresh_search_highlighted_button()

        document_shell.append(text_controls)

        self._minute_order_return_button = Gtk.Button(hexpand=True, visible=False)
        self._minute_order_return_button.add_css_class("flat")
        self._minute_order_return_button.add_css_class("focus-minute-order-return")
        self._minute_order_return_button.set_tooltip_text("Back to the hearing text (Ctrl+Shift+M)")
        self._minute_order_return_button.connect("clicked", self._on_minute_order_clicked)
        document_shell.append(self._minute_order_return_button)
        self._sync_image_return_button()
        self._update_page_nav_buttons()

        self.scroller.add_css_class("focus-category-surface")
        self._refresh_category_theme()
        content_box.append(self._content_overlay)

        self._split_view = Adw.NavigationSplitView()
        self._split_view.set_collapsed(False)
        self._split_view.add_css_class("focus-split")
        self._split_view.set_hexpand(True)
        self._split_view.set_vexpand(True)
        self._split_view.set_sidebar_width_fraction(0.05)
        self._split_view.set_min_sidebar_width(180)
        self._split_view.set_max_sidebar_width(320)
        self._split_content_page = Adw.NavigationPage.new(content_box, "Document")
        self._split_view.set_content(self._split_content_page)
        self._split_view.set_collapsed(True)
        sidebar_root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        sidebar_root.set_hexpand(True)
        sidebar_root.set_vexpand(True)
        sidebar_root.add_css_class("focus-sidebar")

        sidebar_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        sidebar_container.set_margin_top(0)
        sidebar_container.set_margin_bottom(8)
        sidebar_container.set_margin_start(0)
        sidebar_container.set_margin_end(0)
        sidebar_container.set_valign(Gtk.Align.FILL)
        sidebar_container.set_vexpand(True)

        self._toc_sidebar_root_store = Gio.ListStore(item_type=FocusSidebarItem)
        self._toc_sidebar_tree_model = Gtk.TreeListModel.new(
            self._toc_sidebar_root_store,
            False,
            False,
            self._create_sidebar_children_model,
        )

        self._toc_list_view = Gtk.ListBox()
        self._toc_list_view.set_selection_mode(Gtk.SelectionMode.NONE)
        self._toc_list_view.add_css_class("focus-sidebar-listview")
        self._toc_list_view.set_activate_on_single_click(True)
        self._toc_list_view.connect("row-activated", self._on_sidebar_row_activated)
        if self._toc_sidebar_tree_model is not None:
            self._toc_list_view.bind_model(self._toc_sidebar_tree_model, self._create_sidebar_row_for_item)

        self._toc_placeholder = Gtk.Label(label="No TOC loaded", xalign=0)
        self._toc_placeholder.add_css_class("dim-label")
        self._toc_placeholder.set_hexpand(True)
        self._toc_placeholder.set_vexpand(True)
        self._toc_placeholder.set_margin_top(24)
        self._toc_placeholder.set_margin_start(4)
        self._toc_placeholder.set_margin_end(4)
        self._toc_placeholder.set_halign(Gtk.Align.START)
        self._toc_placeholder.set_valign(Gtk.Align.START)

        self._toc_sidebar_overlay = Gtk.Overlay()
        self._toc_sidebar_overlay.set_child(self._toc_list_view)
        self._toc_sidebar_overlay.add_overlay(self._toc_placeholder)
        self._toc_sidebar_overlay.set_hexpand(True)
        self._toc_sidebar_overlay.set_vexpand(True)
        self._toc_sidebar_overlay.set_valign(Gtk.Align.START)

        self._toc_sidebar_scroller = Gtk.ScrolledWindow()
        self._toc_sidebar_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._toc_sidebar_scroller.set_hexpand(True)
        self._toc_sidebar_scroller.set_vexpand(True)
        self._toc_sidebar_scroller.set_propagate_natural_height(False)
        self._toc_sidebar_scroller.set_child(self._toc_sidebar_overlay)

        sidebar_container.append(self._toc_sidebar_scroller)

        self._toc_sidebar_revealer = Gtk.Revealer()
        self._toc_sidebar_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_RIGHT)
        self._toc_sidebar_revealer.set_reveal_child(True)
        sidebar_root.append(sidebar_container)
        self._toc_sidebar_revealer.set_child(sidebar_root)
        self._split_sidebar_page = Adw.NavigationPage.new(self._toc_sidebar_revealer, "Contents")
        if self._split_view:
            self._split_view.set_sidebar(self._split_sidebar_page)

        document_shell.append(self._split_view)
        main_root.append(document_shell)
        toolbar.set_content(main_root)
        # Construct before interaction: lazily reparenting the reader for the
        # first citation toast would discard search/reader keyboard focus.
        self._ensure_toast_overlay(self.win)
        self._ensure_ai_panel_resize_tracking()
        self._reset_embedded_ai_panel_sizing()
        self._rebuild_toc_sidebar()

        self._install_navigation_controllers()
        self._install_actions()

    def _get_ai_host_window(self) -> Adw.ApplicationWindow | None:
        return self.win

    def _detach_widget_from_parent(self, widget: Gtk.Widget | None) -> None:
        if widget is None:
            return
        parent = widget.get_parent()
        if parent is None:
            return
        if isinstance(parent, Gtk.Box):
            parent.remove(widget)
            return
        if isinstance(parent, Gtk.Revealer):
            parent.set_child(None)
            return
        if isinstance(parent, Gtk.ScrolledWindow):
            parent.set_child(None)
            return
        if isinstance(parent, Adw.ToolbarView):
            parent.set_content(None)
            return

    def _attach_ai_panel_to_embedded_host(self) -> None:
        if not self._ai_panel_revealer or not self._ai_panel_root:
            return
        self._detach_widget_from_parent(self._ai_panel_root)
        self._ai_panel_revealer.set_child(self._ai_panel_root)
        self._ai_panel_revealer.set_reveal_child(True)
        self._update_embedded_ai_panel_height(force=True)

    def _reset_ai_output_scroller_sizing(self) -> None:
        for scroller in self._ai_output_scrollers:
            scroller.set_visible(True)
            scroller.set_size_request(-1, -1)
            scroller.set_propagate_natural_height(True)
            self._apply_scroller_bounds(
                scroller,
                EMBEDDED_AI_OUTPUT_MIN_HEIGHT,
                AI_OUTPUT_MAX_HEIGHT,
            )
        if self._summary_scroller:
            self._summary_scroller.set_visible(True)
            self._summary_scroller.set_size_request(-1, -1)
            self._summary_scroller.set_propagate_natural_height(True)
            self._apply_scroller_bounds(
                self._summary_scroller,
                EMBEDDED_AI_OUTPUT_MIN_HEIGHT,
                AI_OUTPUT_MAX_HEIGHT,
            )

    def _reset_embedded_ai_panel_sizing(self) -> None:
        if self._ai_panel_revealer:
            self._ai_panel_revealer.set_size_request(-1, -1)
        if self._ai_panel_root:
            self._ai_panel_root.set_size_request(-1, -1)
        if self._ai_view_stack:
            self._ai_view_stack.set_size_request(-1, -1)
        self._reset_ai_output_scroller_sizing()
        self._last_ai_panel_host_height = -1

    @staticmethod
    def _widget_natural_height(widget: Gtk.Widget | None) -> int:
        if widget is None:
            return 0
        try:
            # get_width() is the CSS content width, not the width accepted by
            # measure(). Passing it subtracted padding/margins twice and caused
            # allocation warnings at narrow widths. Bounds include the border
            # area; explicit widget margins belong in the measurement too.
            has_bounds, bounds = widget.compute_bounds(widget)
            border_width = int(round(bounds.get_width())) if has_bounds else 0
            for_size = (border_width + widget.get_margin_start() + widget.get_margin_end()
                        if border_width > 0 else -1)
            _minimum, natural, _min_baseline, _nat_baseline = widget.measure(
                Gtk.Orientation.VERTICAL,
                for_size,
            )
            return max(0, int(natural))
        except Exception:
            return max(0, int(widget.get_height()))

    def _active_ai_output_scroller(self) -> tuple[Gtk.ScrolledWindow | None, bool]:
        active_view = (
            self._ai_view_stack.get_visible_child_name()
            if self._ai_view_stack
            else self._ai_active_view
        )
        if active_view == AI_VIEW_FILE:
            return self._summary_scroller, bool(self._summary_raw.strip())
        if active_view == AI_VIEW_CASE_OVERVIEW:
            visual = self._case_visual
            if visual and (visual.showing or not self._overview_markdown):
                return visual.scroller, visual.available
            return self._overview_scroller, bool(self._overview_markdown)
        if active_view == AI_VIEW_AGENT_QA:
            if self._agent_subview_name != AGENT_SUBVIEW_ANSWER:
                return None, False
        output_state = self._ai_outputs.get(active_view or "")
        if output_state is None:
            return None, False
        if active_view == AI_VIEW_AGENT_QA:
            return output_state.scroller, bool(output_state.raw.strip())
        return output_state.scroller, bool(output_state.raw.strip())

    def _active_ai_body_has_content(self) -> bool:
        active_view = (
            self._ai_view_stack.get_visible_child_name()
            if self._ai_view_stack
            else self._ai_active_view
        )
        if active_view == AI_VIEW_AGENT_QA and self._agent_subview_name == AGENT_SUBVIEW_SESSION:
            return self._agent_session_has_content()
        _active_scroller, has_output = self._active_ai_output_scroller()
        return has_output

    def _embedded_ai_output_min_height(self, max_height: int) -> int:
        if max_height <= 0:
            return 0
        return min(AI_OUTPUT_MIN_HEIGHT, max_height)

    @staticmethod
    def _embedded_ai_panel_max_height(host_height: int) -> int:
        if host_height <= 0:
            return 0
        preferred_height = max(
            EMBEDDED_AI_PANEL_MIN_HEIGHT,
            host_height // EMBEDDED_AI_PANEL_HEIGHT_DIVISOR,
        )
        return min(host_height, preferred_height)

    @staticmethod
    def _set_scroller_content_height_bounds(
        scroller: Gtk.ScrolledWindow,
        min_height: int,
        max_height: int,
    ) -> None:
        # Clear the minimum before raising the maximum: an inactive scroller
        # can have a maximum of zero, so setting the minimum first would
        # violate GTK's min <= max invariant and emit a critical.
        scroller.set_min_content_height(-1)
        scroller.set_max_content_height(max_height)
        scroller.set_min_content_height(min_height)

    def _apply_scroller_bounds(
        self,
        scroller: Gtk.ScrolledWindow | None,
        min_height: int,
        max_height: int,
    ) -> None:
        """Apply bounds through the invariant-safe helper, skipping no-ops."""
        if scroller is None:
            return
        min_height = max(0, int(min_height))
        max_height = max(min_height, int(max_height))
        bounds = (min_height, max_height)
        if self._scroller_height_bounds.get(id(scroller)) == bounds:
            return
        self._scroller_height_bounds[id(scroller)] = bounds
        self._set_scroller_content_height_bounds(scroller, min_height, max_height)

    def _sync_embedded_ai_output_scrollers(self, max_height: int) -> None:
        active_scroller, has_output = self._active_ai_output_scroller()
        for scroller in self._ai_output_scrollers:
            is_active = scroller is active_scroller
            show_output = bool(is_active and has_output)
            scroller.set_visible(show_output)
            scroller.set_propagate_natural_height(True)
            scroller.set_size_request(-1, -1)
            if show_output:
                min_height = self._embedded_ai_output_min_height(max_height)
                self._apply_scroller_bounds(scroller, min_height, max_height)
            else:
                self._apply_scroller_bounds(
                    scroller,
                    AI_OUTPUT_COLLAPSED_HEIGHT,
                    AI_OUTPUT_COLLAPSED_HEIGHT,
                )
        if self._summary_scroller:
            is_active = self._summary_scroller is active_scroller
            show_output = bool(is_active and has_output)
            self._summary_scroller.set_visible(show_output)
            self._summary_scroller.set_propagate_natural_height(True)
            self._summary_scroller.set_size_request(-1, -1)
            if show_output:
                min_height = self._embedded_ai_output_min_height(max_height)
                self._apply_scroller_bounds(
                    self._summary_scroller,
                    min_height,
                    max_height,
                )
            else:
                self._apply_scroller_bounds(
                    self._summary_scroller,
                    AI_OUTPUT_COLLAPSED_HEIGHT,
                    AI_OUTPUT_COLLAPSED_HEIGHT,
                )

    def _queue_embedded_ai_panel_height_update(
        self,
        *,
        after_render: bool = False,
    ) -> None:
        if not self._ai_panel_revealer or not self._ai_panel_revealer.get_reveal_child():
            return
        if after_render:
            self._ensure_ai_panel_post_render_resize()
        if self._ai_panel_layout_idle_id is not None:
            return
        self._ai_panel_layout_idle_id = GLib.idle_add(self._update_embedded_ai_panel_height_idle)

    def _ensure_ai_panel_post_render_resize(self) -> None:
        if not self.win:
            return
        self._ai_panel_post_render_frames = max(
            self._ai_panel_post_render_frames,
            2,
        )
        if self._ai_panel_post_render_tick_id is None:
            self._ai_panel_post_render_tick_id = self.win.add_tick_callback(
                self._on_ai_panel_post_render_tick
            )

    def _on_ai_panel_post_render_tick(
        self,
        widget: Gtk.Widget,
        _frame_clock: Gdk.FrameClock,
    ) -> bool:
        if self.win is None or widget is not self.win:
            self._ai_panel_post_render_tick_id = None
            self._ai_panel_post_render_frames = 0
            return False
        if self._ai_panel_post_render_frames > 1:
            active_scroller, _has_output = self._active_ai_output_scroller()
            if active_scroller:
                child = active_scroller.get_child()
                if child:
                    child.queue_resize()
                active_scroller.queue_resize()
        else:
            self._update_embedded_ai_panel_height(force=True)
        self._ai_panel_post_render_frames -= 1
        if self._ai_panel_post_render_frames <= 0:
            self._ai_panel_post_render_tick_id = None
            self._ai_panel_post_render_frames = 0
            return False
        return True

    def _update_embedded_ai_panel_height_idle(self) -> bool:
        self._ai_panel_layout_idle_id = None
        self._update_embedded_ai_panel_height(force=True)
        return False

    def _embedded_ai_panel_chrome_height(self) -> int:
        if not self._ai_panel_root or not self._ai_view_stack:
            return 0
        # Measure the chrome without hiding the body: the body height is
        # simply the remainder of the panel's natural height. Toggling the
        # view stack's visibility would unmap and remap every child and
        # trigger spurious text renders.
        total = self._widget_natural_height(self._ai_panel_root)
        body = self._widget_natural_height(self._ai_view_stack)
        return max(0, total - body)

    def _active_ai_body_fixed_height(self, active_scroller: Gtk.ScrolledWindow) -> int:
        if not self._ai_view_stack:
            return 0
        active_child = self._ai_view_stack.get_visible_child()
        if not active_child or not active_scroller.get_visible():
            return 0
        # The fixed body height is the active view's natural height minus the
        # scrolling output; measuring both while visible avoids unmapping the
        # scroller and rebuilding its buffer.
        total = self._widget_natural_height(active_child)
        body = self._widget_natural_height(active_scroller)
        return max(0, total - body)

    def _update_embedded_ai_panel_height(self, *, force: bool = False) -> None:
        if not self.win or not self._ai_panel_root or not self._ai_view_stack:
            return
        if not self._ai_panel_revealer or not self._ai_panel_revealer.get_reveal_child():
            self._reset_embedded_ai_panel_sizing()
            return
        host_height = max(0, self.win.get_height())
        if host_height <= 0:
            return
        if not force and host_height == self._last_ai_panel_host_height:
            return
        self._last_ai_panel_host_height = host_height
        if self._ai_panel_revealer:
            self._ai_panel_revealer.set_size_request(-1, -1)
        self._ai_panel_root.set_size_request(-1, -1)
        self._ai_view_stack.set_size_request(-1, -1)
        body_visible = self._active_ai_body_has_content()
        if not body_visible:
            self._sync_embedded_ai_output_scrollers(0)
            self._ai_view_stack.set_visible(False)
            self._ai_panel_root.queue_resize()
            self._ai_view_stack.queue_resize()
            return

        self._ai_view_stack.set_visible(True)
        max_panel_height = self._embedded_ai_panel_max_height(host_height)
        visual = self._case_visual
        if visual and visual.active and visual.showing and visual.expanded:
            # The document shell's GTK minimum includes its toolbar, navigation
            # zone and actual thumbnail. Only raise the natural-height ceiling;
            # short visuals leave the rest of the space to the record.
            minimum = self._document_shell.measure(Gtk.Orientation.VERTICAL, self._main_root.get_width())[0]
            max_panel_height = max(0, self._main_root.get_height() - minimum)
        chrome_height = self._embedded_ai_panel_chrome_height()
        body_spacing = (
            self._ai_panel_root.get_spacing()
            if isinstance(self._ai_panel_root, Gtk.Box)
            else 0
        )
        max_body_height = max(0, max_panel_height - chrome_height - body_spacing)
        self._sync_embedded_ai_output_scrollers(max_body_height)
        active_scroller, has_output = self._active_ai_output_scroller()
        if active_scroller and has_output:
            fixed_body_height = self._active_ai_body_fixed_height(active_scroller)
            max_output_height = max(0, max_body_height - fixed_body_height)
            self._sync_embedded_ai_output_scrollers(max_output_height)
        self._ai_panel_root.queue_resize()
        self._ai_view_stack.queue_resize()

    def _on_ai_panel_resize_tick(
        self,
        widget: Gtk.Widget,
        _frame_clock: Gdk.FrameClock,
    ) -> bool:
        if self.win is None or widget is not self.win:
            self._ai_panel_resize_tick_id = None
            return False
        current_height = max(0, self.win.get_height())
        if current_height > 0 and current_height != self._last_ai_panel_host_height:
            self._update_embedded_ai_panel_height(force=True)
        return True

    def _ensure_ai_panel_resize_tracking(self) -> None:
        if not self.win or self._ai_panel_resize_tick_id is not None:
            return
        self._ai_panel_resize_tick_id = self.win.add_tick_callback(self._on_ai_panel_resize_tick)

    def _stop_ai_panel_resize_tracking(self) -> None:
        if self.win and self._ai_panel_resize_tick_id is not None:
            self.win.remove_tick_callback(self._ai_panel_resize_tick_id)
        self._ai_panel_resize_tick_id = None
        if self.win and self._ai_panel_post_render_tick_id is not None:
            self.win.remove_tick_callback(self._ai_panel_post_render_tick_id)
        self._ai_panel_post_render_tick_id = None
        self._ai_panel_post_render_frames = 0
        if self._ai_panel_layout_idle_id is not None:
            GLib.source_remove(self._ai_panel_layout_idle_id)
            self._ai_panel_layout_idle_id = None

    def _current_view_state(self) -> FocusViewState:
        return self._view_state

    def _reset_view_states(self) -> None:
        if self._case_visual:
            self._case_visual.reset()
        self._set_case_overview_markdown("")
        if self._ai_active_view == AI_VIEW_CASE_OVERVIEW:
            self._set_ai_view(AI_VIEW_AGENT_QA)
        if self._research_skills_picker is not None:
            self._research_skills_picker.reset()
        self._stop_grep_search_if_running()
        self._stop_agent_terminal()
        self._stop_agent_answer_polling()
        self._cleanup_agent_answer_artifact()
        self._reset_saved_answers_state()
        self._clear_answer_reading_positions()
        self._cancel_pending_summary_scroll_restore()
        self._clear_citation_extent()
        self._set_grep_entry_text("")
        self._view_state = FocusViewState()
        self._ai_active_view = AI_VIEW_AGENT_QA
        for ai_state in self._ai_outputs.values():
            ai_state.raw = ""
            self._apply_ai_output_links("", ai_state)
        self._agent_workspace_path = None
        self._agent_research_pin = None
        self._agent_answer_status = ""
        self._agent_last_answer_text = ""
        self._agent_live_snapshot = None
        self._agent_displayed_snapshot = None
        self._agent_displayed_is_saved = False
        self._latest_answer_pending = False
        self._save_answer_in_flight = False
        self._refresh_answer_action_state()
        self._sync_show_image_action()

    def _persist_active_view_state(self) -> None:
        state = self._current_view_state()
        if (
            self._ai_active_view == AI_VIEW_AGENT_QA
            and self._agent_subview_name == AGENT_SUBVIEW_ANSWER
        ):
            self._capture_agent_answer_position()
        if (
            self._ai_active_view == AI_VIEW_FILE
            and self._summary_scroller
            and self._summary_loaded_path
        ):
            self._capture_summary_scroll_position()
        state.current_index = self.current_index
        state.show_image = self._show_image
        state.grep_phrase_raw = self._grep_phrase_raw
        state.grep_regex = self._grep_regex
        state.grep_active = self._grep_active
        state.grep_hits = {k: list(v) for k, v in self._grep_hits.items()}
        state.matching_pages = list(self._matching_pages)
        state.matching_lookup = dict(self._matching_lookup)
        state.grep_match_order = list(self._grep_match_order)
        state.grep_current_match_index = self._grep_current_match_index
        state.ai_active_view = self._ai_active_view
        state.sidebar_expanded = self._get_sidebar_expanded_keys()
        state.summary_loaded_path = self._summary_loaded_path
        state.summary_active_source = self._summary_active_source
        state.summary_current_page = (
            self._summary_edition_page if self._summary_is_paged() else None
        )

    def _set_window_title(self, window_suffix: str | None = None) -> None:
        case_name = self._case_name
        title_text = "Focus"
        if case_name:
            title_text = f"{title_text} - {case_name}"
        if self.win:
            win_title = title_text
            if window_suffix:
                win_title = f"{win_title} - {window_suffix}"
            self.win.set_title(win_title)
        if self._title_widget:
            self._title_widget.set_title(title_text)

    def _cancel_margin_view(self) -> None:
        if self._peer_cancel:
            self._peer_cancel.set()
            self._peer_cancel = None
        self._pending_margin_view = None

    def _reset_record_margins(self) -> None:
        self._cancel_margin_view()
        self._margin_peers = {}
        self._margin_reserved = {}
        if self._margin_cancel:
            self._margin_cancel.set()
        self._margin_cancel = None
        self._reviewed_margins = {}

    def _start_record_margins(self) -> None:
        # Classification includes document boundaries. Index only page numbers,
        # not text, and don't exclude pages with incomplete classification.
        for page in self.pages:
            item = self._category_base_index.get(page)
            if item:
                self._margin_peers.setdefault(item.category, []).append(page)
        root = self._record_layout.root
        if self.text_dir != root / 'text_pages':
            return
        try:
            self._margin_stamp = _stamp(self._record_layout.page_furniture_path)
        except OSError:
            return
        if self._margin_stamp is None:
            return
        pages = tuple(self.pages)
        cancel = self._margin_cancel = threading.Event()
        reserved: dict[int, set[int]] = {}

        def ready(result: dict[int, record_margins.ReviewedMargins]) -> bool:
            if cancel.is_set():
                return False
            self._margin_cancel = None
            self._reviewed_margins = result
            pending, self._pending_margin_view = self._pending_margin_view, None
            self._margin_reserved = reserved
            if pending:
                self._apply_record_margins(*pending)
            return False

        def worker() -> None:
            try:
                result = record_margins.load_reviewed(root, pages, cancel, reserved=reserved)
            except record_margins.contract.ERRORS:
                result = {}
            if not cancel.is_set():
                GLib.idle_add(ready, result)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_record_margins(self, page: int, source: str, mapping: list[int],
                              highlights: list[tuple[int, int]] | None) -> None:
        lines = margin_patterns.rows(source)
        root = self._record_layout.root
        label = self._transcript_page_index.by_file_page.get(page)
        reserved = self._margin_reserved.get(page, ())
        protected = [lines[i] for i in reserved if i < len(lines)]

        def allowed(a: int, b: int) -> bool:
            return not any(a < row.end and b > row.start for row in protected)

        local = record_margins.simple_margins(source, root, page, label,
                                              page in self._reading_pages, lines=lines)
        spans = [(a, b) for a, b in local if allowed(a, b)]
        blocks = [block for block in margin_patterns.candidates(lines) if allowed(block.start, block.end)]
        reviewed = self._reviewed_margins.get(page)
        if reviewed:
            try:
                if self._margin_stamp == _stamp(self._record_layout.page_furniture_path):
                    spans.extend(reviewed.spans(page, source))
            except OSError:
                pass
        self._tag_record_margins(spans, mapping, highlights)
        if not blocks:
            return
        item = self._category_base_index.get(page)
        group = self._margin_peers.get(item.category, []) if item else []
        paths = margin_patterns.peer_paths(page, group, self.pages, self.page_to_path)
        if len(paths) < 2:
            return
        cancel = self._peer_cancel = threading.Event()

        def ready(matches: list[tuple[int, int]]) -> bool:
            if not cancel.is_set():
                self._peer_cancel = None
                self._tag_record_margins(matches, mapping, highlights)
            return False

        def worker() -> None:
            matches = margin_patterns.repeated(blocks, root, paths, cancel)
            if not cancel.is_set():
                GLib.idle_add(ready, matches)

        def begin() -> bool:
            if not cancel.is_set():
                threading.Thread(target=worker, daemon=True).start()
            return False

        GLib.timeout_add(80, begin)  # Skip intermediate pages while paging quickly.

    def _tag_record_margins(self, spans: list[tuple[int, int]], mapping: list[int],
                            highlights: list[tuple[int, int]] | None) -> None:
        if not spans:
            return
        presentation = self._reading_presentation
        if presentation and presentation.diagnostic == 'readable':
            spans = [presentation.mapping.display_span(a, b) for a, b in spans]
        elif mapping:
            spans = self._map_markdown_spans(spans, mapping)
        buf = self.textview.get_buffer()
        table = buf.get_tag_table()
        tag = table.lookup('record-margin') or buf.create_tag(
            'record-margin', foreground='#62676e', scale=0.92)
        # Page links are recreated on every load. Keep them clickable without
        # letting their newly assigned foreground override the margin color.
        tag.set_priority(table.get_size() - 1)
        for a, b in spans:
            if a < b:
                buf.apply_tag(tag, buf.get_iter_at_offset(a), buf.get_iter_at_offset(b))
        for a, b in highlights or ():
            if any(a < end and b > start for start, end in spans):
                buf.remove_tag(tag, buf.get_iter_at_offset(a), buf.get_iter_at_offset(b))

    def _set_text(self, text: str, highlights: list[tuple[int, int]] | None = None,
                  *, literal: bool = False, record: tuple[int, str] | None = None) -> None:
        self._cancel_margin_view()
        if not self.textview:
            return
        self._cancel_record_viewport_restore()
        buf = self.textview.get_buffer()
        if literal:
            rendered_text, markdown_spans, orig_to_clean = text, [], []
        else:
            rendered_text, markdown_spans, orig_to_clean = _render_markdown_text(text)
        buf.set_text(rendered_text)
        self._apply_markdown_spans(buf, markdown_spans)
        presentation = getattr(self, "_reading_presentation", None) if literal else None
        if presentation and presentation.diagnostic == "readable":
            table = buf.get_tag_table()
            spacing = table.lookup("transcript-spacing") or buf.create_tag(
                "transcript-spacing", line_height=1.17)
            speaker = table.lookup("transcript-speaker") or buf.create_tag(
                "transcript-speaker", weight=Pango.Weight.BOLD)
            buf.apply_tag(spacing, buf.get_start_iter(), buf.get_end_iter())
            for start, end in presentation.styles:
                buf.apply_tag(speaker, buf.get_iter_at_offset(start), buf.get_iter_at_offset(end))
            treatments = {
                "heading": {"weight": Pango.Weight.BOLD},
                "direction": {"style": Pango.Style.ITALIC},
                "continuation": {"pixels_above_lines": round(self._font_size_pt * 0.85)},
            }
            for kind, start, end in presentation.blocks:
                name = f"transcript-{kind}"
                tag = table.lookup(name) or buf.create_tag(name, **treatments[kind])
                buf.apply_tag(tag, buf.get_iter_at_offset(start), buf.get_iter_at_offset(end))
        if record is None:
            self._apply_page_marker_style(buf, rendered_text)
        self._apply_page_links(buf, rendered_text)
        if highlights:
            if not literal:
                highlights = self._map_markdown_spans(highlights, orig_to_clean)
            tag = self._ensure_highlight_tag()
            if tag is not None:
                char_count = buf.get_char_count()
                for start, end in highlights:
                    if end <= start:
                        continue
                    start = max(0, min(start, char_count))
                    end = max(0, min(end, char_count))
                    if end <= start:
                        continue
                    for line_start, line_end in split_span_at_line_breaks(rendered_text, start, end):
                        start_iter = buf.get_iter_at_offset(line_start)
                        end_iter = buf.get_iter_at_offset(line_end)
                        buf.apply_tag(tag, start_iter, end_iter)
        if record is not None:
            view = (*record, orig_to_clean, highlights)
            if self._margin_cancel:
                self._pending_margin_view = view
            else:
                self._apply_record_margins(*view)
        if not literal:
            self._apply_rounded_grid_table_no_wrap(buf, rendered_text)
        if self.scroller:
            vadj = self.scroller.get_vadjustment()
            if vadj:
                GLib.idle_add(vadj.set_value, vadj.get_lower())
            hadj = self.scroller.get_hadjustment()
            if hadj:
                GLib.idle_add(hadj.set_value, hadj.get_lower())

    def _scroll_textview_to_offset(self, offset: int) -> None:
        if not self.textview:
            return
        buffer = self.textview.get_buffer()
        char_count = buffer.get_char_count()
        if char_count <= 0:
            return
        clamped = max(0, min(int(offset), char_count - 1))
        iter_ = buffer.get_iter_at_offset(clamped)
        self.textview.scroll_to_iter(iter_, 0.0, True, 0.0, 0.5)
        if self.scroller:
            hadj = self.scroller.get_hadjustment()
            if hadj:
                hadj.set_value(hadj.get_lower())

    def _current_grep_highlights(self) -> list[tuple[int, int]]:
        if not self.pages or not self._grep_hits:
            return []
        if self.current_index < 0 or self.current_index >= len(self.pages):
            return []
        page = self.pages[self.current_index]
        hits = self._grep_hits.get(page, [])
        if not hits:
            return []
        return [(start, end) for start, end in hits if end > start]

    def _scroll_to_current_grep_match(self) -> None:
        highlights = self._current_grep_highlights()
        if not highlights:
            return
        local_index = 0
        if self._grep_active and 0 <= self._grep_current_match_index < len(self._grep_match_order):
            page, hit_index = self._grep_match_order[self._grep_current_match_index]
            current_page = self._current_page_number()
            if page == current_page:
                local_index = hit_index
        elif 0 <= self._grep_current_match_index < len(highlights):
            local_index = self._grep_current_match_index
        local_index = max(0, min(local_index, len(highlights) - 1))
        start, end = highlights[local_index]
        presentation = getattr(self, "_reading_presentation", None)
        if presentation and presentation.diagnostic == "readable":
            start, _end = presentation.mapping.display_span(start, end)
        self._cancel_record_viewport_restore()
        GLib.idle_add(self._scroll_current_record_offset, self._current_page_number(),
                      self._reading_snapshot, start)

    def _scroll_current_record_offset(self, page, snapshot, offset: int) -> bool:
        if page == self._current_page_number() and snapshot == self._reading_snapshot:
            self._scroll_textview_to_offset(offset)
        return False

    def _capture_record_viewport(self, page: int, source: str) -> _RecordViewportAnchor | None:
        view = self.textview
        if not view or not source:
            return None
        rect = view.get_visible_rect()
        if rect.width <= 0 or rect.height <= 0:
            return None
        # Unlike get_line_at_y, this finds the visual line inside a wrapped paragraph.
        _, iterator = view.get_iter_at_location(rect.x, rect.y)
        if iterator is None:
            return None
        offset = iterator.get_offset()
        presentation = self._reading_presentation
        if presentation and presentation.diagnostic == "readable":
            offset = presentation.mapping.source_span(offset, offset)[0]
        elif page not in self._reading_pages:
            _, _, mapping = _render_markdown_text(source)
            offset = max(0, bisect.bisect_right(mapping, offset) - 1)
        return _RecordViewportAnchor(
            sha256(source.encode("utf-8")).digest(), offset,
            view.get_iter_location(iterator).y - rect.y,
        )

    def _cancel_record_viewport_restore(self) -> None:
        if self._record_viewport_tick is not None:
            self.textview.remove_tick_callback(self._record_viewport_tick)
            self._record_viewport_tick = None

    def _restore_record_viewport(self, page: int, anchor: _RecordViewportAnchor | None) -> None:
        view, scroller = self.textview, self.scroller
        if anchor is None or view is None or scroller is None:
            return
        source = self._page_cache.get(page)
        if source is None or sha256(source.encode("utf-8")).digest() != anchor.source_digest:
            return
        self._cancel_record_viewport_restore()
        offset = anchor.source_offset
        presentation = self._reading_presentation
        if presentation and presentation.diagnostic == "readable":
            offset = presentation.mapping.display_span(offset, offset)[0]
        elif page not in self._reading_pages:
            _, _, mapping = _render_markdown_text(source)
            offset = self._map_markdown_offset(offset, mapping)
        adjustment = scroller.get_vadjustment()
        previous_geometry = None
        positioned = False
        settled_frames = 0
        frames = 0
        max_frames = 12

        def restore(_widget: Gtk.Widget, _clock: Gdk.FrameClock) -> bool:
            nonlocal previous_geometry, positioned, settled_frames, frames
            rect = view.get_visible_rect()
            lower, upper = adjustment.get_lower(), adjustment.get_upper() - adjustment.get_page_size()
            geometry = (rect.width, rect.height, lower, upper)
            stable_geometry = geometry == previous_geometry
            previous_geometry = geometry
            frames += 1
            iterator = view.get_buffer().get_iter_at_offset(offset)
            if not positioned and frames < max_frames:
                if stable_geometry:
                    # Validate the target line even if it is initially offscreen.
                    view.scroll_to_iter(iterator, 0.0, True, 0.0, 0.0)
                    positioned = True
                return GLib.SOURCE_CONTINUE
            value = adjustment.get_value()
            target = value + view.get_iter_location(iterator).y - rect.y - anchor.viewport_y
            target = max(lower, min(upper, target))
            if abs(value - target) > 0.5:
                adjustment.set_value(target)
                settled_frames = 0
            else:
                settled_frames = settled_frames + 1 if stable_geometry else 0
            if settled_frames < 2 and frames < max_frames:
                return GLib.SOURCE_CONTINUE
            self._record_viewport_tick = None
            return GLib.SOURCE_REMOVE

        # Box allocation and text wrapping may settle on different frames.
        self._record_viewport_tick = view.add_tick_callback(restore)

    def _apply_page_marker_style(self, buf: Gtk.TextBuffer, text: str) -> None:
        self._append_page_marker_style(buf, text, 0)

    def _apply_rounded_grid_table_no_wrap(self, buf: Gtk.TextBuffer, text: str) -> None:
        self._append_rounded_grid_table_style(buf, text, 0)

    def _apply_table_font_size_to_current_buffer(self) -> None:
        buffers: list[Gtk.TextBuffer] = []
        if self.textview:
            buffers.append(self.textview.get_buffer())
        if self._transcript_breakdown_buffer:
            buffers.append(self._transcript_breakdown_buffer)
        for buf in buffers:
            table = buf.get_tag_table()
            if table is None:
                continue
            tag = table.lookup("rounded-grid-nowrap")
            if tag is None:
                continue
            tag.set_property("size-points", float(self._table_font_size_pt))

    def _append_rounded_grid_table_style(
        self,
        buf: Gtk.TextBuffer,
        text: str,
        start_offset: int,
    ) -> None:
        table = buf.get_tag_table()
        if table is None:
            return
        tag = table.lookup("rounded-grid-nowrap")
        if tag is None:
            tag = buf.create_tag(
                "rounded-grid-nowrap",
                wrap_mode=Gtk.WrapMode.NONE,
                family="monospace",
            )
        tag.set_property("size-points", float(self._table_font_size_pt))
        for start, end in _iter_rounded_grid_table_blocks(text):
            if end <= start:
                continue
            start_iter = buf.get_iter_at_offset(start_offset + start)
            end_iter = buf.get_iter_at_offset(start_offset + end)
            buf.apply_tag(tag, start_iter, end_iter)

    def _append_page_marker_style(
        self,
        buf: Gtk.TextBuffer,
        text: str,
        start_offset: int,
    ) -> None:
        if not text:
            return
        table = buf.get_tag_table()
        if table is None:
            return
        tag = table.lookup("multi-page-marker")
        if tag is None:
            tag = buf.create_tag("multi-page-marker")
        tag.set_property("foreground", PAGE_MARKER_FG_COLOR)
        tag.set_property("paragraph-background", PAGE_MARKER_BG_COLOR)
        tag.set_property("justification", Gtk.Justification.LEFT)
        tag.set_property("left-margin", 14)
        tag.set_property("pixels-above-lines", 6)
        tag.set_property("pixels-below-lines", 5)
        tag.set_property("weight", Pango.Weight.NORMAL)
        tag.set_property("scale", 0.92)
        for match in PAGE_MARKER_LINE_RE.finditer(text):
            start_iter = buf.get_iter_at_offset(start_offset + match.start())
            end_iter = buf.get_iter_at_offset(start_offset + match.end("label"))
            buf.apply_tag(tag, start_iter, end_iter)

    def _apply_markdown_spans(
        self,
        buf: Gtk.TextBuffer,
        spans: list[tuple[int, int, str]],
        base_offset: int = 0,
    ) -> None:
        if not spans:
            return
        table = buf.get_tag_table()
        if table is None:
            return

        def ensure_tag(name: str, **props: object) -> Gtk.TextTag:
            tag = table.lookup(name)
            if tag is None:
                tag = buf.create_tag(name, **props)
            return tag

        bold_tag = ensure_tag("md-bold", weight=Pango.Weight.BOLD)
        italic_tag = ensure_tag("md-italic", style=Pango.Style.ITALIC)
        inline_code_tag = ensure_tag(
            "md-inline-code",
            family="monospace",
            scale=0.95,
        )
        code_block_tag = ensure_tag(
            "md-code-block",
            family="monospace",
            left_margin=AI_BLOCKQUOTE_LEFT_MARGIN,
            right_margin=AI_BLOCKQUOTE_RIGHT_MARGIN,
            pixels_above_lines=AI_BLOCKQUOTE_SPACING_PX,
            pixels_below_lines=AI_BLOCKQUOTE_SPACING_PX,
        )
        strikethrough_tag = ensure_tag("md-strikethrough", strikethrough=True)
        blockquote_tag = ensure_tag(
            "md-blockquote",
            style=Pango.Style.ITALIC,
            left_margin=AI_BLOCKQUOTE_LEFT_MARGIN,
            right_margin=AI_BLOCKQUOTE_RIGHT_MARGIN,
            indent=AI_BLOCKQUOTE_INDENT,
            pixels_above_lines=AI_BLOCKQUOTE_SPACING_PX,
            pixels_below_lines=AI_BLOCKQUOTE_SPACING_PX,
        )
        heading_tags: dict[str, Gtk.TextTag] = {}
        for level, scale in MARKDOWN_HEADING_SCALES.items():
            heading_tags[f"heading{level}"] = ensure_tag(
                f"md-h{level}",
                weight=Pango.Weight.BOLD,
                scale=scale,
            )

        for start, end, kind in spans:
            if end <= start:
                continue
            start_iter = buf.get_iter_at_offset(start + base_offset)
            end_iter = buf.get_iter_at_offset(end + base_offset)
            if kind == "bold":
                buf.apply_tag(bold_tag, start_iter, end_iter)
            elif kind == "italic":
                buf.apply_tag(italic_tag, start_iter, end_iter)
            elif kind == "inline_code":
                buf.apply_tag(inline_code_tag, start_iter, end_iter)
            elif kind == "code_block":
                buf.apply_tag(code_block_tag, start_iter, end_iter)
            elif kind == "strikethrough":
                buf.apply_tag(strikethrough_tag, start_iter, end_iter)
            elif kind == "blockquote":
                buf.apply_tag(blockquote_tag, start_iter, end_iter)
            elif kind.startswith("heading"):
                tag = heading_tags.get(kind)
                if tag is not None:
                    buf.apply_tag(tag, start_iter, end_iter)

    def _map_markdown_offset(self, offset: int, mapping: list[int]) -> int:
        if offset <= 0:
            return 0
        if offset >= len(mapping):
            return mapping[-1] if mapping else 0
        return mapping[offset]

    def _map_markdown_spans(
        self,
        spans: list[tuple[int, int]],
        mapping: list[int],
    ) -> list[tuple[int, int]]:
        mapped: list[tuple[int, int]] = []
        for start, end in spans:
            if end <= start:
                continue
            mapped_start = self._map_markdown_offset(start, mapping)
            mapped_end = self._map_markdown_offset(end, mapping)
            if mapped_end <= mapped_start:
                continue
            mapped.append((mapped_start, mapped_end))
        return mapped

    def _rebuild_toc_sidebar(self) -> None:
        if self._toc_sidebar_root_store is None:
            return
        self._sidebar_rebuilding = True
        self._toc_sidebar_root_store.remove_all()
        ordered_categories = sorted(
            (category for category in self._toc_categories
             if category.bookmarks or category.page is not None),
            key=lambda category: sidebar_category_rank(category.title),
        )
        for category in ordered_categories:
            item = FocusSidebarItem.from_category(category, self._category_index)
            self._toc_sidebar_root_store.append(item)
        self._update_sidebar_placeholder(bool(ordered_categories))
        self._apply_sidebar_expansion_state(self._current_view_state())
        self._sidebar_rebuilding = False
        self._sync_sidebar_active_page()

    def _create_sidebar_children_model(self, item: GObject.Object) -> Gio.ListModel | None:
        if isinstance(item, FocusSidebarItem):
            return item.get_children_model()
        return None

    def _create_sidebar_row_for_item(self, obj: GObject.Object, _user_data: object | None = None) -> Gtk.Widget:
        row_widget = Gtk.ListBoxRow()
        row_widget.set_activatable(True)
        row_widget.add_css_class("focus-sidebar-listbox-row")
        row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        row_box.add_css_class("focus-sidebar-row")
        row_box.set_hexpand(True)
        row_box.set_valign(Gtk.Align.CENTER)

        active_marker = Gtk.Box()
        active_marker.add_css_class("focus-sidebar-active-marker")
        active_marker.set_size_request(2, -1)
        active_marker.set_valign(Gtk.Align.FILL)
        row_box.append(active_marker)

        arrow_icon = Gtk.Image.new_from_icon_name("pan-end-symbolic")
        arrow_button = Gtk.ToggleButton()
        arrow_button.add_css_class("focus-sidebar-expand-button")
        arrow_button.set_child(arrow_icon)
        arrow_button.set_focus_on_click(False)
        arrow_button.set_valign(Gtk.Align.CENTER)
        arrow_button._focus_list_item = row_widget  # type: ignore[attr-defined]
        arrow_button.connect("toggled", self._on_sidebar_expand_button_toggled)
        row_box.append(arrow_button)

        title_label = Gtk.Label()
        title_label.add_css_class("focus-sidebar-title")
        title_label.set_xalign(0.0)
        title_label.set_hexpand(True)
        title_label.set_single_line_mode(False)
        title_label.set_wrap(True)
        title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title_label.set_lines(2)
        title_label.set_ellipsize(Pango.EllipsizeMode.END)
        title_label.set_valign(Gtk.Align.CENTER)
        row_box.append(title_label)

        row_widget.set_child(row_box)
        row_widget._focus_row = row_box  # type: ignore[attr-defined]
        row_widget._focus_title_label = title_label  # type: ignore[attr-defined]
        row_widget._focus_active_marker = active_marker  # type: ignore[attr-defined]
        row_widget._focus_arrow_button = arrow_button  # type: ignore[attr-defined]
        row_widget._focus_arrow_icon = arrow_icon  # type: ignore[attr-defined]
        row_widget._focus_arrow_guard = False  # type: ignore[attr-defined]
        row_widget._focus_tree_row = None  # type: ignore[attr-defined]
        row_widget._focus_tree_handler = None  # type: ignore[attr-defined]
        row_widget.connect("destroy", self._on_sidebar_row_destroy)
        if isinstance(obj, Gtk.TreeListRow):
            self._bind_sidebar_row(row_widget, obj)
        return row_widget

    def _bind_sidebar_row(self, list_row: Gtk.ListBoxRow, tree_row: Gtk.TreeListRow) -> None:
        row_box = getattr(list_row, "_focus_row", None)
        title_label = getattr(list_row, "_focus_title_label", None)
        arrow_button = getattr(list_row, "_focus_arrow_button", None)
        arrow_icon = getattr(list_row, "_focus_arrow_icon", None)
        if (
            not isinstance(row_box, Gtk.Widget)
            or not isinstance(title_label, Gtk.Label)
            or arrow_button is None
            or arrow_icon is None
        ):
            return
        previous_row = getattr(list_row, "_focus_tree_row", None)
        previous_handler = getattr(list_row, "_focus_tree_handler", None)
        if isinstance(previous_row, Gtk.TreeListRow) and isinstance(previous_handler, int):
            try:
                previous_row.disconnect(previous_handler)
            except (TypeError, RuntimeError):
                pass
        list_row._focus_tree_row = tree_row  # type: ignore[attr-defined]
        handler_id = tree_row.connect("notify::expanded", self._on_sidebar_tree_row_expanded, list_row)
        list_row._focus_tree_handler = handler_id  # type: ignore[attr-defined]
        depth = max(tree_row.get_depth(), 0)
        row_box.set_margin_start(depth * SIDEBAR_TREE_INDENT)
        item = tree_row.get_item()
        self._set_category_class(row_box, Classification())
        if not isinstance(item, FocusSidebarItem):
            title_label.set_text("")
            arrow_button.set_visible(False)
            return
        row_box.remove_css_class("focus-sidebar-category")
        row_box.remove_css_class("focus-sidebar-bookmark")
        row_box.remove_css_class("focus-sidebar-category-expanded")
        row_box.remove_css_class("focus-sidebar-category-active")
        row_box.remove_css_class("focus-sidebar-bookmark-active")
        row_box.remove_css_class("focus-sidebar-top-level")
        if item.kind == "category":
            row_box.add_css_class("focus-sidebar-category")
        else:
            row_box.add_css_class("focus-sidebar-bookmark")
        if depth == 0:
            row_box.add_css_class("focus-sidebar-top-level")
        self._set_category_class(row_box, Classification(item.document_category))
        title_label.set_text(item.display_title)
        self._update_sidebar_row_expand_widgets(list_row, tree_row)
        self._update_sidebar_row_active_state(list_row)

    def _on_sidebar_row_destroy(self, list_row: Gtk.ListBoxRow) -> None:
        tree_row = getattr(list_row, "_focus_tree_row", None)
        handler_id = getattr(list_row, "_focus_tree_handler", None)
        if isinstance(tree_row, Gtk.TreeListRow) and isinstance(handler_id, int):
            try:
                tree_row.disconnect(handler_id)
            except (TypeError, RuntimeError):
                pass
        list_row._focus_tree_row = None  # type: ignore[attr-defined]
        list_row._focus_tree_handler = None  # type: ignore[attr-defined]

    def _on_sidebar_row_activated(self, _list_box: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        tree_row = getattr(row, "_focus_tree_row", None)
        if not isinstance(tree_row, Gtk.TreeListRow):
            return
        item = tree_row.get_item()
        if not isinstance(item, FocusSidebarItem):
            return
        if item.kind == "category":
            tree_row.set_expanded(not tree_row.get_expanded())
            return
        if item.page is None:
            return
        self._show_page_from_link(f"{item.page:04d}")

    def _sidebar_item_contains_page(self, item: FocusSidebarItem, page: int) -> bool:
        if item.page == page:
            return True
        children = item.get_children_model()
        if children is None:
            return False
        for index in range(children.get_n_items()):
            child = children.get_item(index)
            if isinstance(child, FocusSidebarItem) and child.page == page:
                return True
        return False

    def _update_sidebar_row_active_state(self, list_row: Gtk.ListBoxRow) -> bool:
        row_box = getattr(list_row, "_focus_row", None)
        tree_row = getattr(list_row, "_focus_tree_row", None)
        if not isinstance(row_box, Gtk.Widget) or not isinstance(tree_row, Gtk.TreeListRow):
            return False
        row_box.remove_css_class("focus-sidebar-bookmark-active")
        row_box.remove_css_class("focus-sidebar-category-active")
        if not self.pages or not (0 <= self.current_index < len(self.pages)):
            return False
        current_page = self.pages[self.current_index]
        item = tree_row.get_item()
        if (
            isinstance(item, FocusSidebarItem)
            and item.kind == "bookmark"
            and item.page == current_page
        ):
            row_box.add_css_class("focus-sidebar-bookmark-active")
            return True
        if (
            isinstance(item, FocusSidebarItem)
            and item.kind == "category"
            and self._sidebar_item_contains_page(item, current_page)
        ):
            row_box.add_css_class("focus-sidebar-category-active")
        return False

    def _sync_sidebar_active_page(self, *, scroll: bool = False) -> None:
        if not self._toc_list_view:
            return
        active_bookmark_row: Gtk.ListBoxRow | None = None
        child = self._toc_list_view.get_first_child()
        while child:
            if isinstance(child, Gtk.ListBoxRow):
                if self._update_sidebar_row_active_state(child):
                    active_bookmark_row = child
            child = child.get_next_sibling()
        if scroll and active_bookmark_row is not None:
            GLib.idle_add(self._scroll_sidebar_row_into_view, active_bookmark_row)

    def _scroll_sidebar_row_into_view(self, row: Gtk.ListBoxRow) -> bool:
        if not self._toc_sidebar_scroller or row.get_parent() is None:
            return False
        vadj = self._toc_sidebar_scroller.get_vadjustment()
        allocation = row.get_allocation()
        row_top = float(allocation.y)
        row_bottom = row_top + float(allocation.height)
        visible_top = vadj.get_value()
        visible_bottom = visible_top + vadj.get_page_size()
        margin = float(SIDEBAR_ACTIVE_SCROLL_MARGIN)

        if row_top < visible_top + margin:
            target = row_top - margin
        elif row_bottom > visible_bottom - margin:
            target = row_bottom + margin - vadj.get_page_size()
        else:
            return False

        lower = vadj.get_lower()
        upper = max(lower, vadj.get_upper() - vadj.get_page_size())
        vadj.set_value(max(lower, min(target, upper)))
        return False

    def _update_sidebar_placeholder(self, has_items: bool) -> None:
        self._toc_sidebar_has_items = has_items
        if self._toc_list_view is not None:
            self._toc_list_view.set_sensitive(has_items)
        if self._toc_placeholder is not None:
            self._toc_placeholder.set_visible(not has_items)

    def _update_sidebar_row_expand_widgets(self, list_row: Gtk.ListBoxRow, tree_row: Gtk.TreeListRow) -> None:
        arrow_button = getattr(list_row, "_focus_arrow_button", None)
        arrow_icon = getattr(list_row, "_focus_arrow_icon", None)
        row = getattr(list_row, "_focus_row", None)
        if arrow_button is None or arrow_icon is None:
            return
        if tree_row.is_expandable():
            arrow_button.set_visible(True)
            arrow_button.set_can_target(True)
            arrow_button.set_opacity(1.0)
            list_row._focus_arrow_guard = True  # type: ignore[attr-defined]
            try:
                arrow_button.set_active(tree_row.get_expanded())
            finally:
                list_row._focus_arrow_guard = False  # type: ignore[attr-defined]
            expanded = tree_row.get_expanded()
            icon_name = "pan-down-symbolic" if expanded else "pan-end-symbolic"
            arrow_icon.set_from_icon_name(icon_name)
            if isinstance(row, Gtk.Widget):
                if expanded:
                    row.add_css_class("focus-sidebar-category-expanded")
                else:
                    row.remove_css_class("focus-sidebar-category-expanded")
        else:
            arrow_button.set_visible(False)
            arrow_button.set_can_target(False)
            if isinstance(row, Gtk.Widget):
                row.remove_css_class("focus-sidebar-category-expanded")

    def _on_sidebar_expand_button_toggled(self, button: Gtk.ToggleButton) -> None:
        list_row = getattr(button, "_focus_list_item", None)
        if list_row is None or getattr(list_row, "_focus_arrow_guard", False):
            return
        tree_row = getattr(list_row, "_focus_tree_row", None)
        arrow_icon = getattr(list_row, "_focus_arrow_icon", None)
        if not isinstance(tree_row, Gtk.TreeListRow):
            return
        tree_row.set_expanded(button.get_active())
        if arrow_icon:
            icon_name = "pan-down-symbolic" if button.get_active() else "pan-end-symbolic"
            arrow_icon.set_from_icon_name(icon_name)

    def _on_sidebar_tree_row_expanded(
        self,
        tree_row: Gtk.TreeListRow,
        _pspec: GObject.ParamSpec,
        list_row: Gtk.ListBoxRow,
    ) -> None:
        self._update_sidebar_row_expand_widgets(list_row, tree_row)
        if not getattr(self, "_sidebar_rebuilding", False):
            item = tree_row.get_item()
            if isinstance(item, FocusSidebarItem):
                state = self._current_view_state()
                retained = set(state.sidebar_expanded)
                key = self._sidebar_item_key(item)
                if tree_row.get_expanded():
                    retained.add(key)
                else:
                    retained.discard(key)
                state.sidebar_expanded = sorted(retained)

    def _sidebar_item_key(self, item: FocusSidebarItem) -> str:
        page = "" if item.page is None else str(item.page)
        return f"{item.title}::{page}"

    def _get_sidebar_expanded_keys(self) -> list[str]:
        if not self._toc_list_view:
            return []
        keys: list[str] = []
        seen: set[str] = set()
        child = self._toc_list_view.get_first_child()
        while child:
            if isinstance(child, Gtk.ListBoxRow):
                tree_row = getattr(child, "_focus_tree_row", None)
                if isinstance(tree_row, Gtk.TreeListRow):
                    item = tree_row.get_item()
                    if (
                        isinstance(item, FocusSidebarItem)
                        and item.kind == "category"
                        and tree_row.get_expanded()
                    ):
                        key = self._sidebar_item_key(item)
                        if key not in seen:
                            seen.add(key)
                            keys.append(key)
            child = child.get_next_sibling()
        return keys

    def _apply_sidebar_expansion_state(self, state: FocusViewState) -> None:
        if not self._toc_list_view:
            return
        desired = set(state.sidebar_expanded)
        rows: list[tuple[Gtk.TreeListRow, FocusSidebarItem]] = []
        child = self._toc_list_view.get_first_child()
        while child:
            if isinstance(child, Gtk.ListBoxRow):
                tree_row = getattr(child, "_focus_tree_row", None)
                if isinstance(tree_row, Gtk.TreeListRow):
                    item = tree_row.get_item()
                    if isinstance(item, FocusSidebarItem) and item.kind == "category":
                        rows.append((tree_row, item))
            child = child.get_next_sibling()
        for tree_row, item in rows:
            should_expand = self._sidebar_item_key(item) in desired
            if tree_row.get_expanded() != should_expand:
                tree_row.set_expanded(should_expand)

    def _ensure_sidebar_visible(self) -> None:
        """Keep the TOC sidebar permanently visible."""
        if self._split_view:
            self._split_view.set_collapsed(False)
            current_sidebar = (
                self._split_view.get_sidebar() if hasattr(self._split_view, "get_sidebar") else None
            )
            if self._split_sidebar_page and current_sidebar is None:
                self._split_view.set_sidebar(self._split_sidebar_page)
        if self._toc_sidebar_revealer:
            self._toc_sidebar_revealer.set_reveal_child(True)

    def _on_stateful_toggle_activate(
        self,
        action: Gio.SimpleAction,
        _param: GLib.Variant | None,
    ) -> None:
        state = action.get_state()
        if state is None or not state.is_of_type(GLib.VariantType.new("b")):
            return
        action.change_state(GLib.Variant.new_boolean(not state.get_boolean()))

    def _on_toggle_show_image(
        self,
        action: Gio.SimpleAction,
        value: GLib.Variant,
    ) -> None:
        desired = value.get_boolean()
        self._set_show_image(desired)
        action.set_state(GLib.Variant.new_boolean(self._show_image))

    def _on_back_to_text_clicked(self, _button: Gtk.Button) -> None:
        self._set_show_image(False)

    def _apply_text_color(self, color_value: str) -> None:
        self._current_text_color = color_value
        css = (
            "#page-text { "
            f"color: {PAGE_TEXT_FG_COLOR}; font-size: {self._font_size_pt}pt; "
            f"font-family: {self._record_font_family_css}; "
            "}"
            "textview.ai-output-view { "
            f"color: {color_value}; font-size: {self._ai_font_size_pt}pt; line-height: {AI_OUTPUT_LINE_HEIGHT}; "
            "}"
            ".answer-table { border-top: 1px solid alpha(currentColor, 0.35); "
            "border-left: 1px solid alpha(currentColor, 0.35); }"
            ".answer-table > frame { border: none; border-radius: 0; "
            "border-right: 1px solid alpha(currentColor, 0.35); "
            "border-bottom: 1px solid alpha(currentColor, 0.35); }"
            # FlowBox children are layout wrappers, not additional controls.
            # Keep their padding/focus outlines, but let only the inner widgets
            # paint hover/active backgrounds (shared by all summary kinds).
            "flowbox.focus-summary-controls > flowboxchild { "
            "background: none; box-shadow: none; "
            "}"
            "button.focus-reader-compact { "
            "min-width: 16px; padding-left: 3px; padding-right: 3px; }"
            "button.focus-citation-control { min-width: 0; padding-left: 6px; padding-right: 6px; }"
            "button.focus-citation-cancel { min-width: 16px; padding-left: 3px; padding-right: 3px; }"
        ).encode()
        try:
            self._color_provider.load_from_data(css)
        except GLib.Error:
            return
        self._ensure_color_provider()

    def _ensure_color_provider(self) -> None:
        if self._css_provider_registered:
            return
        display = Gdk.Display.get_default()
        if not display:
            return
        Gtk.StyleContext.add_provider_for_display(
            display,
            self._color_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        self._css_provider_registered = True

    def _clear_page_links(self, table: Gtk.TextTagTable | None) -> None:
        if table is None:
            return
        for existing_tag in self._link_tags:
            try:
                table.remove(existing_tag)
            except TypeError:
                pass
        self._link_tags.clear()
        self._link_tag_lookup.clear()

    def _ensure_highlight_tag(self) -> Gtk.TextTag | None:
        if not self.textview:
            return None
        buf = self.textview.get_buffer()
        table = buf.get_tag_table()
        color = (
            self._ai_settings.grep_highlight_color
            if self._ai_settings
            else DEFAULT_MATCH_COLOR
        )
        tag = table.lookup("match-highlight") if table is not None else None
        if tag is None:
            tag = buf.create_tag("match-highlight", background=color)
        else:
            tag.set_property("background", color)
        return tag

    def _append_page_links(self, buf: Gtk.TextBuffer, text: str, start_offset: int) -> None:
        table = buf.get_tag_table()
        if table is None:
            return
        link_spans: list[tuple[int, int, str]] = []
        for match in PAGE_HEADER_LINE_RE.finditer(text):
            page_str = match.group("num")
            if not page_str:
                continue
            link_spans.append((match.start("num"), match.end("num"), page_str))
        for match in PAGE_MARKER_LINE_RE.finditer(text):
            page_str = match.group("num")
            if not page_str:
                continue
            link_spans.append((match.start("label"), match.end("label"), page_str))
        for start, end, page_str in sorted(link_spans):
            start_iter = buf.get_iter_at_offset(start_offset + start)
            end_iter = buf.get_iter_at_offset(start_offset + end)
            page_tag = buf.create_tag(
                None,
                foreground=PAGE_LINK_COLOR,
                underline=Pango.Underline.SINGLE,
            )
            self._link_tag_lookup[page_tag] = ("page", page_str)
            buf.apply_tag(page_tag, start_iter, end_iter)
            self._link_tags.append(page_tag)

    def _apply_page_links(self, buf: Gtk.TextBuffer, text: str) -> None:
        table = buf.get_tag_table()
        if table is None:
            return
        self._clear_page_links(table)
        self._append_page_links(buf, text, 0)

    def _get_ai_output_state(self, view_name: str) -> AiOutputView:
        state = self._ai_outputs.get(view_name)
        if state is None:
            state = AiOutputView()
            self._ai_outputs[view_name] = state
        return state

    def _build_ai_mode_button(
        self,
        label: str,
        view_name: str,
        tooltip: str,
        icon_names: tuple[str, ...] = (),
    ) -> Gtk.ToggleButton:
        button = Gtk.ToggleButton()
        button.set_child(self._build_labeled_icon(label, *icon_names))
        button.add_css_class("flat")
        button.add_css_class("no-bold")
        button.add_css_class("focus-pill-segment")
        button.set_valign(Gtk.Align.CENTER)
        button.set_tooltip_text(tooltip)
        self._set_accessible_label(button, label)
        button.connect("toggled", self._on_ai_mode_button_toggled, view_name)
        self._ai_view_buttons[view_name] = button
        return button

    def _build_summary_mode_button(
        self,
        label: str,
        source: str,
        tooltip: str,
        icon_names: tuple[str, ...] = (),
    ) -> Gtk.ToggleButton:
        button = Gtk.ToggleButton()
        button.set_child(self._build_labeled_icon(label, *icon_names))
        button.add_css_class("flat")
        button.add_css_class("no-bold")
        button.add_css_class("focus-pill-segment")
        button.set_valign(Gtk.Align.CENTER)
        button.set_tooltip_text(tooltip)
        self._set_accessible_label(button, label)
        button.connect("toggled", self._on_summary_mode_button_toggled, source)
        self._summary_source_buttons[source] = button
        return button

    def _build_agent_subview_button(
        self,
        label: str,
        subview_name: str,
        tooltip: str,
    ) -> Gtk.ToggleButton:
        button = Gtk.ToggleButton(label=label)
        button.add_css_class("flat")
        button.add_css_class("no-bold")
        button.add_css_class("focus-pill-segment")
        button.set_valign(Gtk.Align.CENTER)
        button.set_tooltip_text(tooltip)
        button.connect("toggled", self._on_agent_subview_button_toggled, subview_name)
        return button

    def _agent_session_has_content(self) -> bool:
        return bool(self._agent_terminal_active or Vte is None)

    def _agent_answer_has_content(self) -> bool:
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        return bool(
            self._agent_last_answer_text.strip()
            or (state is not None and state.raw.strip())
        )

    def _sync_agent_output_header_state(self) -> None:
        has_answer = self._agent_answer_has_content()
        has_session = self._agent_session_has_content()
        if self._agent_output_header:
            self._agent_output_header.set_visible(has_answer or has_session)
        if self._agent_answer_button:
            self._agent_answer_button.set_sensitive(has_answer)
        if self._agent_session_button:
            self._agent_session_button.set_sensitive(has_session)
        self._refresh_agent_followup_state()

    def _sync_agent_session_widget_visibility(self) -> None:
        if self._agent_session_widget:
            show_session = (
                self._agent_subview_name == AGENT_SUBVIEW_SESSION
                and self._agent_session_has_content()
            )
            self._agent_session_widget.set_visible(show_session)
            if show_session and self._agent_terminal_active:
                self._agent_session_widget.set_size_request(-1, 260)
            else:
                self._agent_session_widget.set_size_request(-1, -1)
        self._sync_agent_output_header_state()

    def _set_agent_subview(self, subview_name: str) -> None:
        target = (
            subview_name
            if subview_name in {AGENT_SUBVIEW_ANSWER, AGENT_SUBVIEW_SESSION}
            else AGENT_SUBVIEW_SESSION
        )
        if target != AGENT_SUBVIEW_ANSWER and self._agent_subview_name == AGENT_SUBVIEW_ANSWER:
            if hasattr(self, '_answer_badges'):
                self._answer_badges.navigation += 1
            self._cancel_answer_pdf_request()
            self._capture_agent_answer_position()
        self._agent_subview_name = target
        if target == AGENT_SUBVIEW_ANSWER:
            self._sync_agent_answer_buffer()
        if self._agent_answer_scroller:
            self._agent_answer_scroller.set_visible(target == AGENT_SUBVIEW_ANSWER)
            if target == AGENT_SUBVIEW_ANSWER:
                self._apply_scroller_bounds(
                    self._agent_answer_scroller,
                    EMBEDDED_AI_OUTPUT_MIN_HEIGHT,
                    AI_OUTPUT_MAX_HEIGHT,
                )
        self._sync_agent_session_widget_visibility()
        self._agent_subview_toggle_guard = True
        try:
            for name, button in (
                (AGENT_SUBVIEW_ANSWER, self._agent_answer_button),
                (AGENT_SUBVIEW_SESSION, self._agent_session_button),
            ):
                if not button:
                    continue
                active = name == target
                button.set_active(active)
                if active:
                    button.add_css_class("focus-ai-view-active")
                else:
                    button.remove_css_class("focus-ai-view-active")
        finally:
            self._agent_subview_toggle_guard = False
        if target == AGENT_SUBVIEW_ANSWER:
            self._restore_agent_answer_position_if_current()
        if self._ai_panel_revealer and self._ai_panel_revealer.get_reveal_child():
            self._update_embedded_ai_panel_height(force=True)
        self._refresh_answer_action_state()
        self._refresh_search_highlighted_button()

    def _on_agent_subview_button_toggled(
        self,
        button: Gtk.ToggleButton,
        subview_name: str,
    ) -> None:
        if self._agent_subview_toggle_guard:
            return
        if not button.get_active():
            if self._agent_subview_name == subview_name:
                self._set_agent_subview(subview_name)
            return
        if subview_name == AGENT_SUBVIEW_SESSION:
            # Explicitly choosing Session returns to the current live workflow;
            # the saved answer stays displayed until a newer live revision.
            self._leave_saved_answer_view()
        self._set_agent_subview(subview_name)

    def _build_wrapping_controls_box(self) -> Gtk.FlowBox:
        box = Gtk.FlowBox()
        box.add_css_class("focus-summary-controls")
        box.set_selection_mode(Gtk.SelectionMode.NONE)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.FILL)
        box.set_hexpand(True)
        box.set_min_children_per_line(1)
        box.set_max_children_per_line(32)
        box.set_row_spacing(6)
        box.set_column_spacing(6)
        return box

    def _current_page_number(self) -> int | None:
        if not self.pages or self.current_index < 0 or self.current_index >= len(self.pages):
            return None
        return self.pages[self.current_index]

    def _current_transcript_page_label(self) -> TranscriptPageLabel | None:
        current_page = self._current_page_number()
        if current_page is None:
            return None
        return self._transcript_page_index.by_file_page.get(current_page)

    def _current_minute_order_boundary(self) -> RecordBoundary | None:
        current_page = self._current_page_number()
        if current_page is None:
            return None
        boundary = find_minute_order_boundary_for_transcript_page(
            current_page,
            self._transcript_page_index,
            self._hearing_boundaries,
            self._minute_boundaries,
        )
        return boundary

    def _refresh_minute_order_controls(self) -> None:
        opener, banner = self._minute_order_button, self._minute_order_return_button
        if opener is None or banner is None:
            return
        point = self._minute_order_return
        if point is not None:
            banner.set_label(f"Back to hearing ({point.citation_label})")
            banner.set_visible(True)
            if opener.is_focus():
                banner.grab_focus()
            opener.set_visible(False)
        else:
            opener.set_visible(self._current_minute_order_boundary() is not None)
            if banner.is_focus() and opener.get_visible():
                opener.grab_focus()
            banner.set_visible(False)

    def _refresh_record_boundary_date_label(self) -> None:
        if not self._record_boundary_date_label:
            return
        date_text = record_boundary_date_for_page(
            self._current_page_number(),
            self._hearing_boundaries,
            self._minute_boundaries,
        )
        self._record_boundary_date_label.set_text(date_text)
        self._record_boundary_date_label.set_visible(bool(date_text))
        self._record_boundary_date_label.set_tooltip_text(
            f"Boundary date: {date_text}" if date_text else "Boundary date"
        )

    def _current_page_entry_text(self) -> str:
        current_page = self._current_page_number()
        entry_text, _detail_text = format_page_nav_labels(
            current_page,
            len(self.pages),
            self._transcript_page_index,
        )
        return entry_text

    def _build_ai_output_view(self, view_name: str) -> Gtk.ScrolledWindow:
        state = self._get_ai_output_state(view_name)
        text_view = Gtk.TextView(
            editable=False,
            monospace=False,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
        )
        text_view.add_css_class("ai-output-view")
        text_view.set_hexpand(True)
        text_view.set_vexpand(True)
        text_view.set_top_margin(6)
        text_view.set_bottom_margin(6)
        text_view.set_left_margin(6)
        text_view.set_right_margin(6)
        text_view.set_cursor_visible(False)
        text_view.connect("map", self._on_ai_output_view_mapped, view_name)
        state.view = text_view
        state.buffer = text_view.get_buffer()
        state.buffer.connect(
            "notify::has-selection",
            self._on_search_selection_changed,
        )
        self._install_ai_output_link_controllers(state)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_hexpand(True)
        scroller.set_vexpand(True)
        scroller.set_propagate_natural_height(True)
        scroller.set_min_content_height(EMBEDDED_AI_OUTPUT_MIN_HEIGHT)
        scroller.set_max_content_height(AI_OUTPUT_MAX_HEIGHT)
        scroller.set_child(text_view)
        state.scroller = scroller
        self._ai_output_scrollers.append(scroller)
        return scroller

    @staticmethod
    def _json_safe_value(value: Any) -> Any:
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, dict):
            safe: dict[str, Any] = {}
            for key, item in value.items():
                safe[str(key)] = Focus._json_safe_value(item)
            return safe
        if isinstance(value, (list, tuple, set)):
            return [Focus._json_safe_value(item) for item in value]
        return str(value)

    @staticmethod
    def _rgba_luminance(color: Gdk.RGBA) -> float:
        return (
            (0.2126 * color.red)
            + (0.7152 * color.green)
            + (0.0722 * color.blue)
        )

    def _resolve_ai_quote_color(self, view: Gtk.TextView | None) -> Gdk.RGBA:
        dark = Adw.StyleManager.get_default().get_dark()
        fallback = Gdk.RGBA()
        fallback.parse("#f2f4f8" if dark else "#30343b")
        base = fallback
        if view:
            if hasattr(view, "get_color"):
                candidate = view.get_color()
            else:
                context = view.get_style_context()
                try:
                    candidate = context.get_color()
                except TypeError:
                    candidate = context.get_color(Gtk.StateFlags.NORMAL)
            luminance = self._rgba_luminance(candidate)
            if (dark and luminance >= 0.5) or (not dark and luminance < 0.5):
                base = candidate
        quote = Gdk.RGBA()
        quote.red = base.red
        quote.green = base.green
        quote.blue = base.blue
        quote.alpha = DEFAULT_QUOTED_PHRASE_ALPHA
        return quote

    def _ensure_summary_emphasis_tag(self, buffer: Gtk.TextBuffer) -> Gtk.TextTag | None:
        table = buffer.get_tag_table()
        if table is None:
            return None
        tag = table.lookup("summary-entry-emphasis")
        # Same theme-aware color and heavier weight as direct quotations,
        # but no phrase-search target. Reset old accent/size styling in place.
        quote_color = self._resolve_ai_quote_color(self._summary_view)
        if tag is None:
            tag = buffer.create_tag(
                "summary-entry-emphasis",
                foreground_rgba=quote_color,
                weight=Pango.Weight.MEDIUM,
                scale=1.0,
            )
        else:
            tag.set_property("foreground-rgba", quote_color)
            tag.set_property("weight", Pango.Weight.MEDIUM)
            tag.set_property("scale", 1.0)
        return tag

    def _apply_summary_emphasis(
        self,
        text: str,
        source: str | None,
        buffer: Gtk.TextBuffer | None,
        page_offset_map: list[int],
        markdown_offset_map: list[int],
    ) -> None:
        if not buffer:
            return
        spans = _extract_summary_emphasis_spans(text, source)
        if not spans:
            return
        tag = self._ensure_summary_emphasis_tag(buffer)
        if tag is None:
            return

        for start, end in spans:
            if end <= start:
                continue
            start = self._map_markdown_offset(start, page_offset_map)
            end = self._map_markdown_offset(end, page_offset_map)
            if end <= start:
                continue
            start = self._map_markdown_offset(start, markdown_offset_map)
            end = self._map_markdown_offset(end, markdown_offset_map)
            if end <= start:
                continue
            start_iter = buffer.get_iter_at_offset(start)
            end_iter = buffer.get_iter_at_offset(end)
            buffer.apply_tag(tag, start_iter, end_iter)

    def _apply_link_spans(
        self,
        text: str,
        buffer: Gtk.TextBuffer | None,
        link_tags: list[Gtk.TextTag],
        link_lookup: dict[Gtk.TextTag, tuple[str, str]],
        scroller: Gtk.ScrolledWindow | None,
        protected_prefix: int = 0,
        *, answer_view: Gtk.TextView | None = None,
    ) -> None:
        if not buffer:
            return
        table = buffer.get_tag_table()
        if table is None:
            return
        for tag in link_tags:
            try:
                table.remove(tag)
            except TypeError:
                pass
        link_tags.clear()
        link_lookup.clear()

        origins = set() if answer_view is not None else None
        rendered_text, phrase_spans = self._extract_ai_link_spans(
            text, protected_prefix, quote_starts=origins
        )
        summary_match_text = rendered_text
        rendered_text, page_spans, phrase_to_page_map = self._extract_markdown_page_link_spans(
            rendered_text, protected_prefix
        )
        mapped_phrase_spans = []
        quotes = []
        for start, end, phrase in phrase_spans:
            mapped_start = self._map_markdown_offset(start, phrase_to_page_map)
            mapped_end = self._map_markdown_offset(end, phrase_to_page_map)
            if mapped_end <= mapped_start:
                continue
            mapped_phrase_spans.append((mapped_start, mapped_end, phrase, bool(origins and start in origins)))

        rendered_text, markdown_spans, orig_to_clean = _render_markdown_text(
            rendered_text, answer_tables=answer_view is not None
        )
        buffer.set_text(rendered_text)
        self._apply_markdown_spans(buffer, markdown_spans)
        if buffer is self._summary_buffer:
            summary_source = self._summary_active_source
            if summary_source is None and self._summary_loaded_path is not None:
                summary_source = self._infer_summary_source(self._summary_loaded_path)
            self._apply_summary_emphasis(
                summary_match_text,
                summary_source,
                buffer,
                phrase_to_page_map,
                orig_to_clean,
            )

        quote_color = self._resolve_ai_quote_color(
            self._summary_view if buffer is self._summary_buffer else None
        )
        if buffer is not self._summary_buffer:
            for state in self._ai_outputs.values():
                if state.buffer is buffer:
                    quote_color = self._resolve_ai_quote_color(state.view)
                    break
        for start, end, phrase, quoted in mapped_phrase_spans:
            if end <= start:
                continue
            start = self._map_markdown_offset(start, orig_to_clean)
            end = self._map_markdown_offset(end, orig_to_clean)
            if end <= start:
                continue
            start_iter = buffer.get_iter_at_offset(start)
            end_iter = buffer.get_iter_at_offset(end)
            tag = buffer.create_tag(
                None,
                foreground_rgba=quote_color,
                underline=Pango.Underline.NONE,
                weight=Pango.Weight.MEDIUM,
            )
            if quoted:
                quotes.append((end, phrase))
            link_lookup[tag] = ("phrase", phrase)
            buffer.apply_tag(tag, start_iter, end_iter)
            link_tags.append(tag)

        for start, end, page_str in page_spans:
            if end <= start:
                continue
            start = self._map_markdown_offset(start, orig_to_clean)
            end = self._map_markdown_offset(end, orig_to_clean)
            if end <= start:
                continue
            start_iter = buffer.get_iter_at_offset(start)
            end_iter = buffer.get_iter_at_offset(end)
            page_link_color = Gdk.RGBA()
            brighten = 0.18
            page_link_color.red = min(1.0, quote_color.red + brighten)
            page_link_color.green = min(1.0, quote_color.green + brighten)
            page_link_color.blue = min(1.0, quote_color.blue + brighten)
            page_link_color.alpha = 1.0
            tag = buffer.create_tag(
                None,
                foreground_rgba=page_link_color,
                underline=Pango.Underline.NONE,
            )
            link_lookup[tag] = ("page", page_str)
            buffer.apply_tag(tag, start_iter, end_iter)
            link_tags.append(tag)
        if answer_view is not None:
            fragments = install_tables(answer_view, markdown_spans, self._on_search_selection_changed)
            self._answer_badges.render(answer_view, quotes, fragments, rendered_text)
        if scroller:
            scroller.queue_resize()

    def _apply_ai_output_links(self, text: str, state: AiOutputView) -> None:
        protected_prefix = 0
        if state is self._ai_outputs.get(AI_VIEW_AGENT_QA) and text:
            protected_prefix = parse_answer_metadata(text).prefix_end
        self._apply_link_spans(
            text,
            state.buffer,
            state.link_tags,
            state.link_lookup,
            state.scroller,
            protected_prefix,
            answer_view=state.view if state is self._ai_outputs.get(AI_VIEW_AGENT_QA) else None,
        )

    def _load_quotation_navigation(self, path):
        from .quote_navigation import load_summary_navigation
        expected_paths = getattr(self, '_anchored_summary_paths', set())
        expected = path in expected_paths
        try:
            edition_map = path.parent / 'editions' / (path.stem + '.pages.json')
            expected = expected or json.loads(edition_map.read_bytes()).get('schema_version') == 3
        except (OSError, ValueError, AttributeError):
            pass
        navigation = load_summary_navigation(summary_path=path, bundle_root=self.input_dir,
                                               permitted_pages=self.pages, new_contract_expected=expected)
        if navigation.mode != 'legacy':
            expected_paths.add(path)
        self._anchored_summary_paths = expected_paths
        self._summary_navigation = navigation
        self._summary_navigation_path = path
        warning = getattr(self, '_summary_navigation_warning', None)
        if warning is not None:
            message = ('Quotation navigation is unavailable or stale; no guessed source links.' if navigation.mode == 'disabled'
                       else f'{navigation.unresolved_count} quotation(s) unverified or stale; their source links are disabled.' if navigation.warnings else '')
            warning.set_text(message)
            warning.set_visible(bool(message))

    def _quotation_navigation_for_current(self):
        if getattr(self, '_summary_navigation_path', None) == getattr(self, '_summary_loaded_path', None):
            return getattr(self, '_summary_navigation', None)
        return None

    def _apply_anchored_summary(self, text, navigation):
        from .quote_navigation import navigation_display
        buffer = self._summary_buffer
        if buffer is None:
            return
        table = buffer.get_tag_table()
        for tag in self._summary_link_tags:
            table.remove(tag)
        self._summary_link_tags.clear()
        self._summary_link_tag_lookup.clear()
        try:
            display, spans = navigation_display(text, navigation)
        except ValueError:
            display, spans = text, ()
            self._ai_transient_toast('Summary changed; quotation links disabled. Reload the summary.')
        buffer.set_text(display)
        color = self._resolve_ai_quote_color(self._summary_view)
        for start,end,identity in spans:
            occurrence = navigation.occurrence(identity)
            tag = buffer.create_tag(None, foreground_rgba=color, weight=Pango.Weight.MEDIUM)
            buffer.apply_tag(tag, buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))
            self._summary_link_tags.append(tag)
            if occurrence is not None and occurrence.destination is not None:
                self._summary_link_tag_lookup[tag] = ('quotation', identity)

    def _activate_quotation(self, identity):
        from .quote_navigation import revalidate_destination, normalize_source_display, _read_inside
        navigation = self._quotation_navigation_for_current()
        if navigation is None or navigation.mode != 'anchored' or self._summary_loaded_path is None:
            return
        destination = revalidate_destination(summary_path=self._summary_loaded_path, bundle_root=self.input_dir,
            permitted_pages=self.pages, navigation_sha256=navigation.navigation_sha256, occurrence_id=identity)
        if destination is None:
            self._load_quotation_navigation(self._summary_loaded_path)
            self._ai_transient_toast('Quotation destination is stale or unverified; no guessed navigation.')
            return
        try:
            data = _read_inside(self.input_dir, destination.path, 16 * 1024 * 1024)
            import hashlib
            if hashlib.sha256(data).hexdigest() != destination.source_sha256:
                raise ValueError('Source changed.')
            content = normalize_source_display(data.decode('utf-8'))[0]
            self._show_page_from_link(str(destination.file_page))
            loaded, _, _ = self._read_page_text(destination.file_page)
            if loaded != content:
                raise ValueError('Displayed source changed.')
            a,b = destination.display_start,destination.display_end
            self._clear_grep_state()
            self._grep_phrase_raw = None
            self._set_grep_entry_text('')
            self._record_highlights[destination.file_page] = [(a, b)]
            self._highlight_digests[destination.file_page] = sha256(content.encode()).digest()
            self._update_grep_hit_navigation()
            display, highlights = self._render_page_display(destination.file_page, content, [(a,b)])
            literal = destination.file_page in self._reading_pages
            self._set_text(display, highlights, literal=literal, record=(destination.file_page, content))
            if highlights:
                a,b = highlights[0]
                if not literal:
                    _text,_styles,mapping = _render_markdown_text(display)
                    a,b = self._map_markdown_offset(a,mapping), self._map_markdown_offset(b,mapping)
            GLib.idle_add(self._scroll_current_record_offset, destination.file_page, self._reading_snapshot, a)
        except (OSError, ValueError, UnicodeError):
            self._ai_transient_toast('Quotation source changed; exact highlighting disabled. Reload the record.')

    def _apply_summary_links(self, text: str) -> None:
        navigation = self._quotation_navigation_for_current()
        if navigation is not None and not navigation.legacy_phrase_links:
            self._apply_anchored_summary(text, navigation)
            return
        self._apply_link_spans(
            text,
            self._summary_buffer,
            self._summary_link_tags,
            self._summary_link_tag_lookup,
            self._summary_scroller,
        )

    def _apply_structured_summary_page(self, display: SummaryPageDisplay) -> None:
        """Display one schema v2 edition page from its validated spans.

        Sets the buffer to the exact structured display text and applies the
        existing phrase and page-link tags directly from the validated quote
        and link spans — the display text is never reparsed for quotation
        marks and never has Markdown delimiters injected. Legacy editions
        keep the established ``_apply_summary_links`` pipeline.
        """
        buffer = self._summary_buffer
        if buffer is None:
            return
        table = buffer.get_tag_table()
        if table is None:
            return
        for tag in self._summary_link_tags:
            try:
                table.remove(tag)
            except TypeError:
                pass
        self._summary_link_tags.clear()
        self._summary_link_tag_lookup.clear()

        buffer.set_text(display.text)
        self._apply_structured_summary_emphasis(display)

        quote_color = self._resolve_ai_quote_color(self._summary_view)
        navigation = self._quotation_navigation_for_current()
        exact_ids = {(a,b):identity for a,b,identity in display.quote_occurrences}
        for start, end, phrase in display.phrase_spans:
            if end <= start:
                continue
            tag = buffer.create_tag(
                None,
                foreground_rgba=quote_color,
                underline=Pango.Underline.NONE,
                weight=Pango.Weight.MEDIUM,
            )
            if navigation is None or navigation.legacy_phrase_links:
                self._summary_link_tag_lookup[tag] = ('phrase', phrase)
            else:
                identity = exact_ids.get((start,end))
                occurrence = navigation.occurrence(identity) if identity is not None else None
                if occurrence is not None and occurrence.destination is not None:
                    self._summary_link_tag_lookup[tag] = ('quotation', identity)
            buffer.apply_tag(tag, buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))
            self._summary_link_tags.append(tag)

        for start, end, page_str in display.page_link_spans:
            if end <= start:
                continue
            page_link_color = Gdk.RGBA()
            brighten = 0.18
            page_link_color.red = min(1.0, quote_color.red + brighten)
            page_link_color.green = min(1.0, quote_color.green + brighten)
            page_link_color.blue = min(1.0, quote_color.blue + brighten)
            page_link_color.alpha = 1.0
            tag = buffer.create_tag(
                None,
                foreground_rgba=page_link_color,
                underline=Pango.Underline.NONE,
            )
            self._summary_link_tag_lookup[tag] = ("page", page_str)
            buffer.apply_tag(tag, buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))
            self._summary_link_tags.append(tag)
        if self._summary_scroller:
            self._summary_scroller.queue_resize()

    def _apply_structured_summary_emphasis(self, display: SummaryPageDisplay) -> None:
        """Apply the legacy entry-emphasis tag for a structured page.

        Entry patterns run against the match text with trusted page-link
        syntax reinserted from the validated spans, and matched offsets map
        back onto the structured display text.
        """
        buffer = self._summary_buffer
        if buffer is None:
            return
        summary_source = self._summary_active_source
        if summary_source is None and self._summary_loaded_path is not None:
            summary_source = self._infer_summary_source(self._summary_loaded_path)
        match_text, offset_map = emphasis_match_text(display)
        spans = _extract_summary_emphasis_spans(match_text, summary_source)
        if not spans:
            return
        tag = self._ensure_summary_emphasis_tag(buffer)
        if tag is None:
            return
        for start, end in spans:
            if end <= start:
                continue
            start = offset_map[min(start, len(offset_map) - 1)]
            end = offset_map[min(end, len(offset_map) - 1)]
            if end <= start:
                continue
            buffer.apply_tag(tag, buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))

    def _refresh_ai_quote_colors(self) -> None:
        # Theme changes update the existing span tag colors in place. Rebuilding
        # the buffers here would discard selection, search highlights, and the
        # validated structured spans of a schema-v2 summary.
        if self._summary_view and self._summary_buffer:
            self._recolor_link_tags(
                self._summary_link_tags,
                self._summary_link_tag_lookup,
                self._resolve_ai_quote_color(self._summary_view),
            )
            self._ensure_summary_emphasis_tag(self._summary_buffer)
        for state in self._ai_outputs.values():
            if state.buffer:
                self._recolor_link_tags(
                    state.link_tags,
                    state.link_lookup,
                    self._resolve_ai_quote_color(state.view),
                )

    @staticmethod
    def _recolor_link_tags(
        link_tags: list[Gtk.TextTag],
        link_lookup: dict[Gtk.TextTag, tuple[str, str]],
        quote_color: Gdk.RGBA,
    ) -> None:
        if not link_tags:
            return
        page_link_color = Gdk.RGBA()
        brighten = 0.18
        page_link_color.red = min(1.0, quote_color.red + brighten)
        page_link_color.green = min(1.0, quote_color.green + brighten)
        page_link_color.blue = min(1.0, quote_color.blue + brighten)
        page_link_color.alpha = 1.0
        for tag in link_tags:
            kind = link_lookup.get(tag, ("", ""))[0]
            tag.set_property(
                "foreground-rgba",
                page_link_color if kind == "page" else quote_color,
            )

    @staticmethod
    def _set_category_class(widget: Gtk.Widget, result: Classification) -> None:
        for category in PALETTE:
            widget.remove_css_class(f"focus-doc-{category.value}")
        if result.category in PALETTE:
            widget.add_css_class(f"focus-doc-{result.category.value}")

    def _refresh_category_appearance(self) -> None:
        page = self._current_page_number()
        path = self.page_to_path.get(page)
        result = self._category_index.get(page, Classification()) if path and path.is_file() else Classification()
        if self.scroller is not None:
            self._set_category_class(self.scroller, result)

    def _refresh_category_theme(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        if self._category_provider is None:
            self._category_provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(
                display, self._category_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        manager = Adw.StyleManager.get_default()
        self._category_provider.load_from_data(category_css(
            dark=manager.get_dark(), high_contrast=manager.get_high_contrast()).encode())
        self._refresh_category_appearance()

    def _on_color_scheme_changed(self, *_args: object) -> None:
        GLib.idle_add(self._refresh_ai_quote_colors_idle)

    def _refresh_ai_quote_colors_idle(self) -> bool:
        self._refresh_category_theme()
        self._refresh_ai_quote_colors()
        return False

    def _on_ai_output_view_mapped(self, _view: Gtk.TextView, view_name: str) -> None:
        # Mapping must not rebuild content. The buffer was rendered when the
        # output changed; only restore any reading position and cursor state.
        state = self._ai_outputs.get(view_name)
        if not state:
            return
        if view_name == AI_VIEW_AGENT_QA:
            self._restore_agent_answer_position_if_current()

    def _on_summary_view_mapped(self, _view: Gtk.TextView) -> None:
        # Mapping must not rebuild the summary buffer. Schema-v2 spans were
        # rendered with the page; only the reading position is restored here.
        if self._summary_loaded_path:
            self._restore_summary_position(self._summary_loaded_path)

    def _extract_ai_link_spans(
        self,
        text: str,
        protected_prefix: int = 0,
        *, quote_starts: set[int] | None = None,
    ) -> tuple[str, list[tuple[int, int, str]]]:
        spans: list[tuple[int, int, str]] = []
        parts: list[str] = []
        cursor = 0
        offset = 0
        for match in AI_LINK_SPAN_RE.finditer(text):
            start, end = match.span()
            before = text[cursor:start]
            parts.append(before)
            offset += len(before)
            if start < protected_prefix:
                # Recognized title/subtitle metadata stays styled but must not
                # become a transcript-search link target.  Keep it verbatim so
                # the displayed heading is never mangled.
                original = match.group(0)
                parts.append(original)
                offset += len(original)
                cursor = end
                continue
            phrase = (
                match.group(1)
                or match.group(2)
                or match.group(3)
                or ""
            ).strip()
            if phrase:
                link_phrase, trailing = split_link_phrase(phrase)
                if link_phrase:
                    if quote_starts is not None and (match.group(3) is None or
                            phrase.startswith('“') and phrase.endswith('”') or
                            phrase.startswith('"') and phrase.endswith('"')):
                        quote_starts.add(offset)
                    parts.append(link_phrase)
                    spans.append((offset, offset + len(link_phrase), link_phrase))
                    offset += len(link_phrase)
                if trailing:
                    parts.append(trailing)
                    offset += len(trailing)
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts), spans

    def _extract_markdown_page_link_spans(
        self,
        text: str,
        protected_prefix: int = 0,
    ) -> tuple[str, list[tuple[int, int, str]], list[int]]:
        spans: list[tuple[int, int, str]] = []
        parts: list[str] = []
        orig_to_clean = [0] * (len(text) + 1)
        cursor = 0
        clean_offset = 0

        for match in MARKDOWN_PAGE_LINK_RE.finditer(text):
            start, end = match.span()
            if start > cursor:
                before = text[cursor:start]
                parts.append(before)
                for idx in range(cursor, start):
                    orig_to_clean[idx] = clean_offset + (idx - cursor)
                clean_offset += len(before)

            label = (match.group("label") or "").strip()
            page_str = (match.group("page") or "").strip()
            page_value = page_str.zfill(4) if page_str else ""
            link_label = label or f"page {page_value}" if page_value else label

            span_start = clean_offset
            if link_label:
                parts.append(link_label)
                clean_offset += len(link_label)
                if start >= protected_prefix:
                    spans.append((span_start, clean_offset, page_value))

            for idx in range(start, end):
                orig_to_clean[idx] = span_start
            orig_to_clean[end] = clean_offset
            cursor = end

        if cursor < len(text):
            tail = text[cursor:]
            parts.append(tail)
            for idx in range(cursor, len(text)):
                orig_to_clean[idx] = clean_offset + (idx - cursor)
            clean_offset += len(tail)

        orig_to_clean[len(text)] = clean_offset
        return "".join(parts), spans, orig_to_clean

    def _install_textview_link_controllers(self) -> None:
        if not self.textview:
            return
        if not self._textview_motion_controller:
            motion = Gtk.EventControllerMotion()
            motion.connect("motion", self._on_textview_motion)
            motion.connect("enter", self._on_textview_motion)
            motion.connect("leave", self._on_textview_leave)
            self.textview.add_controller(motion)
            self._textview_motion_controller = motion
        if not self._textview_click_gesture:
            click = Gtk.GestureClick.new()
            click.set_button(Gdk.BUTTON_PRIMARY)
            click.connect("released", self._on_textview_click)
            self.textview.add_controller(click)
            self._textview_click_gesture = click
        if not self._textview_focus_controller:
            focus_controller = Gtk.EventControllerFocus()
            focus_controller.connect("enter", self._on_textview_focus_enter)
            focus_controller.connect("leave", self._on_textview_focus_leave)
            self.textview.add_controller(focus_controller)
            self._textview_focus_controller = focus_controller

    def _on_textview_focus_enter(self, _controller: Gtk.EventControllerFocus) -> None:
        if self.textview:
            self.textview.set_cursor_visible(False)

    def _on_textview_focus_leave(self, _controller: Gtk.EventControllerFocus) -> None:
        if self.textview:
            self.textview.set_cursor_visible(False)

    def _on_textview_motion(
        self,
        _controller: Gtk.EventControllerMotion,
        x: float,
        y: float,
    ) -> None:
        if not self.textview:
            return
        link = self._link_at_coords(self.textview, x, y)
        if link:
            self.textview.set_cursor_from_name("pointer")
        else:
            self.textview.set_cursor_from_name(None)

    def _build_right_scroll_zone(self) -> Gtk.Button:
        zone = Gtk.Button(hexpand=True, vexpand=True, focus_on_click=False)
        zone.add_css_class("flat")
        zone.add_css_class("focus-right-scroll-zone")

        hint = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, valign=Gtk.Align.END, margin_bottom=12)
        hint.add_css_class("focus-right-scroll-hint")
        icon = Gtk.Image.new_from_icon_name(self._choose_icon(
            "input-mouse-symbolic", "input-touchpad-symbolic", "view-more-symbolic"
        ))
        icon.add_css_class("focus-right-scroll-icon")
        hint.append(icon)
        label = Gtk.Label(label="Scroll · Left-click next · Right-click back", wrap=True,
                          max_width_chars=24, justify=Gtk.Justification.CENTER)
        label.add_css_class("focus-right-scroll-label")
        hint.append(label)
        zone.set_child(hint)
        zone.connect("clicked", self._on_right_scroll_zone_clicked)

        right_click = Gtk.GestureClick.new()
        right_click.set_button(Gdk.BUTTON_SECONDARY)
        right_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        right_click.connect("pressed", self._on_right_scroll_zone_right_pressed)
        zone.add_controller(right_click)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        scroll.connect("scroll", self._on_right_scroll_zone_scroll)
        zone.add_controller(scroll)
        return zone

    def _on_textview_leave(self, _controller: Gtk.EventControllerMotion) -> None:
        if self.textview:
            self.textview.set_cursor_from_name(None)

    def _on_textview_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
    ) -> None:
        button = gesture.get_current_button()
        if button and button != Gdk.BUTTON_PRIMARY:
            return
        if not self.textview:
            return
        self.textview.grab_focus()
        self.textview.set_cursor_visible(False)
        link = self._link_at_coords(self.textview, x, y)
        if link is None:
            return
        kind, value = link
        if kind == "page":
            self._show_page_from_link(value)

    def _install_ai_output_link_controllers(self, state: AiOutputView) -> None:
        view = state.view
        if not view:
            return
        if not state.motion_controller:
            motion = Gtk.EventControllerMotion()
            motion.connect("motion", self._on_ai_output_motion, view, state.link_lookup)
            motion.connect("enter", self._on_ai_output_motion, view, state.link_lookup)
            motion.connect("leave", self._on_ai_output_leave, view)
            view.add_controller(motion)
            state.motion_controller = motion
        if not state.click_gesture:
            click = Gtk.GestureClick.new()
            click.set_button(Gdk.BUTTON_PRIMARY)
            click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            click.connect("released", self._on_ai_output_click, view, state.link_lookup)
            view.add_controller(click)
            state.click_gesture = click
        if not state.focus_controller:
            focus_controller = Gtk.EventControllerFocus()
            focus_controller.connect("enter", self._ai_output_focus_enter, view)
            focus_controller.connect("leave", self._ai_output_focus_leave, view)
            view.add_controller(focus_controller)
            state.focus_controller = focus_controller

    def _ai_output_focus_enter(self, _controller: Gtk.EventControllerFocus, view: Gtk.TextView) -> None:
        view.set_cursor_visible(False)

    def _ai_output_focus_leave(self, _controller: Gtk.EventControllerFocus, view: Gtk.TextView) -> None:
        view.set_cursor_visible(False)

    def _ai_link_at_coords(
        self,
        textview: Gtk.TextView,
        x: float,
        y: float,
        lookup: dict[Gtk.TextTag, tuple[str, str]],
    ) -> tuple[str, str] | None:
        iter_ = text_iter_at_point(textview, x, y)
        if iter_ is None:
            return None
        for tag in iter_.get_tags():
            link = lookup.get(tag)
            if link is not None:
                return link
        return None

    def _on_ai_output_motion(
        self,
        _controller: Gtk.EventControllerMotion,
        x: float,
        y: float,
        view: Gtk.TextView,
        lookup: dict[Gtk.TextTag, tuple[str, str]],
    ) -> None:
        link = self._ai_link_at_coords(view, x, y, lookup)
        if link:
            view.set_cursor_from_name("pointer")
        else:
            view.set_cursor_from_name(None)

    def _on_ai_output_leave(self, _controller: Gtk.EventControllerMotion, view: Gtk.TextView) -> None:
        view.set_cursor_from_name(None)

    def _on_ai_output_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
        view: Gtk.TextView,
        lookup: dict[Gtk.TextTag, tuple[str, str]],
    ) -> None:
        button = gesture.get_current_button()
        if button and button != Gdk.BUTTON_PRIMARY:
            return
        link = self._ai_link_at_coords(view, x, y, lookup)
        if link:
            view.grab_focus()
            view.set_cursor_visible(False)
            self._activate_link(link)

    def _install_summary_link_controllers(self) -> None:
        if not self._summary_view:
            return
        if not self._summary_motion_controller:
            motion = Gtk.EventControllerMotion()
            motion.connect("motion", self._on_summary_motion)
            motion.connect("enter", self._on_summary_motion)
            motion.connect("leave", self._on_summary_leave)
            self._summary_view.add_controller(motion)
            self._summary_motion_controller = motion
        if not self._summary_click_gesture:
            click = Gtk.GestureClick.new()
            click.set_button(Gdk.BUTTON_PRIMARY)
            click.connect("released", self._on_summary_click)
            self._summary_view.add_controller(click)
            self._summary_click_gesture = click
        if not self._summary_focus_controller:
            focus_controller = Gtk.EventControllerFocus()
            focus_controller.connect("enter", self._summary_focus_enter)
            focus_controller.connect("leave", self._summary_focus_leave)
            self._summary_view.add_controller(focus_controller)
            self._summary_focus_controller = focus_controller

    def _summary_focus_enter(self, _controller: Gtk.EventControllerFocus) -> None:
        if self._summary_view:
            self._summary_view.set_cursor_visible(False)

    def _summary_focus_leave(self, _controller: Gtk.EventControllerFocus) -> None:
        if self._summary_view:
            self._summary_view.set_cursor_visible(False)

    def _on_summary_search_changed(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().strip()
        if query == self._summary_search_query:
            return
        self._summary_search_query = query
        self._refresh_summary_search(reset_active=True)

    def _on_summary_search_activate(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().strip()
        if query != self._summary_search_query:
            self._summary_search_query = query
            self._refresh_summary_search(reset_active=True)
        if not self._summary_search_matches:
            if query:
                self._transient_toast("No matches found in the file.")
            return
        if self._summary_search_index < 0:
            self._summary_search_index = 0
        else:
            self._summary_search_index = (self._summary_search_index + 1) % len(self._summary_search_matches)
        self._apply_summary_search_highlights()
        self._scroll_to_summary_match(self._summary_search_index)

    def _refresh_summary_search(self, *, reset_active: bool = False) -> None:
        if reset_active:
            self._summary_search_index = -1
        self._update_summary_search_matches()

    def _ensure_summary_search_tags(self) -> None:
        if not self._summary_buffer:
            return
        table = self._summary_buffer.get_tag_table()
        if table is None:
            return
        color = (self._ai_settings.search_highlight_color
                 if self._ai_settings else DEFAULT_SEARCH_HIGHLIGHT_COLOR)
        if self._summary_search_tag is None:
            tag = table.lookup("summary-search-match")
            if tag is None:
                tag = self._summary_buffer.create_tag(
                    "summary-search-match",
                    background=color,
                    foreground="#2b1600",
                )
            self._summary_search_tag = tag
        if self._summary_search_current_tag is None:
            tag = table.lookup("summary-search-current")
            if tag is None:
                tag = self._summary_buffer.create_tag(
                    "summary-search-current",
                    background=color,
                    foreground="#2b1600",
                    underline=Pango.Underline.SINGLE,
                )
            self._summary_search_current_tag = tag
        for tag in (self._summary_search_tag, self._summary_search_current_tag):
            tag.set_property("background", color)
        self._summary_search_current_tag.set_property("underline", Pango.Underline.SINGLE)

    def _clear_summary_search_tags(self) -> None:
        if not self._summary_buffer:
            return
        start = self._summary_buffer.get_start_iter()
        end = self._summary_buffer.get_end_iter()
        if self._summary_search_tag:
            self._summary_buffer.remove_tag(self._summary_search_tag, start, end)
        if self._summary_search_current_tag:
            self._summary_buffer.remove_tag(self._summary_search_current_tag, start, end)

    def _summary_page_search_text(self, text: str) -> str:
        """Render summary text exactly as the summary buffer displays it."""
        rendered, _phrase_spans = self._extract_ai_link_spans(text)
        rendered, _page_spans, _phrase_map = self._extract_markdown_page_link_spans(
            rendered
        )
        rendered, _markdown_spans, _orig_to_clean = _render_markdown_text(rendered)
        return rendered

    def _update_summary_search_matches(self) -> None:
        if not self._summary_buffer:
            return
        self._summary_search_matches = []
        self._clear_summary_search_tags()
        query = self._summary_search_query
        if not query:
            return
        if self._summary_is_paged():
            # Search every paper page in document order; paper page boundaries
            # are search boundaries. Match against exactly the text the
            # buffer displays so offsets align with rendered highlights.
            assert self._summary_edition is not None
            if self._summary_edition.has_quote_spans:
                # Schema v2 display text is already quote-free and link-free;
                # use it exactly as the buffer shows it.
                render = lambda _edition, page_number: render_page_display(
                    self._summary_edition, page_number
                ).text
            else:
                render = lambda _edition, page_number: (
                    self._summary_page_search_text(
                        with_paragraph_spacing(
                            render_page_text(self._summary_edition, page_number),
                            minute_entries=self._summary_edition.kind == "minutes",
                        )
                    )
                )
            self._summary_search_matches = search_pages(
                self._summary_edition,
                query,
                render=render,
            )
        else:
            start = self._summary_buffer.get_start_iter()
            end = self._summary_buffer.get_end_iter()
            flags = Gtk.TextSearchFlags.CASE_INSENSITIVE
            while True:
                result = start.forward_search(query, flags, end)
                if result is None:
                    break
                match_start, match_end = result
                self._summary_search_matches.append(
                    (match_start.get_offset(), match_end.get_offset())
                )
                start = match_end
        self._apply_summary_search_highlights()

    def _apply_summary_search_highlights(self) -> None:
        if not self._summary_buffer:
            return
        self._ensure_summary_search_tags()
        if not self._summary_search_tag or not self._summary_search_current_tag:
            return
        start = self._summary_buffer.get_start_iter()
        end = self._summary_buffer.get_end_iter()
        self._summary_buffer.remove_tag(self._summary_search_tag, start, end)
        self._summary_buffer.remove_tag(self._summary_search_current_tag, start, end)
        active_match = None
        if 0 <= self._summary_search_index < len(self._summary_search_matches):
            active_match = self._summary_search_matches[self._summary_search_index]
        paged = self._summary_is_paged()
        current_page = self._summary_edition_page
        for match in self._summary_search_matches:
            if paged:
                match_page, start_offset, end_offset = match
                if match_page != current_page:
                    continue
            else:
                start_offset, end_offset = match
            start_iter = self._summary_buffer.get_iter_at_offset(start_offset)
            end_iter = self._summary_buffer.get_iter_at_offset(end_offset)
            self._summary_buffer.apply_tag(self._summary_search_tag, start_iter, end_iter)
            if active_match == match:
                self._summary_buffer.apply_tag(
                    self._summary_search_current_tag, start_iter, end_iter
                )

    def _scroll_to_summary_match(self, index: int) -> None:
        if not self._summary_view or not self._summary_buffer:
            return
        if index < 0 or index >= len(self._summary_search_matches):
            return
        match = self._summary_search_matches[index]
        if self._summary_is_paged():
            match_page, start_offset, _end_offset = match
            if match_page != self._summary_edition_page:
                self._display_summary_page(match_page, scroll_top=False)
        else:
            start_offset = match[0]
        start_iter = self._summary_buffer.get_iter_at_offset(start_offset)
        self._summary_view.scroll_to_iter(start_iter, 0.15, True, 0.1, 0.1)

    def _connect_summary_scroll_watch(self) -> None:
        if not self._summary_scroller:
            return
        vadj = self._summary_scroller.get_vadjustment()
        if not vadj:
            return
        if self._summary_scroll_handler_id is not None:
            try:
                vadj.disconnect(self._summary_scroll_handler_id)
            except (TypeError, RuntimeError):
                pass
        self._summary_scroll_handler_id = vadj.connect("value-changed", self._on_summary_scroll)
        self._update_summary_progress_label(vadj)

    def _summary_scroll_fraction(self, adjustment: Gtk.Adjustment) -> float:
        lower = adjustment.get_lower()
        upper = adjustment.get_upper()
        page_size = adjustment.get_page_size()
        total = upper - lower - page_size
        if total <= 0:
            return 0.0
        value = adjustment.get_value()
        return (value - lower) / total

    def _update_summary_progress_label(self, adjustment: Gtk.Adjustment | None = None) -> None:
        if not self._summary_progress_label:
            return
        if self._summary_is_paged():
            # Paged mode shows flat page controls instead of a percentage.
            self._summary_progress_label.set_visible(False)
            return
        if not self._summary_buffer or self._summary_buffer.get_char_count() <= 0:
            self._summary_progress_label.set_text("0%")
            return
        if adjustment is None and self._summary_scroller:
            adjustment = self._summary_scroller.get_vadjustment()
        fraction = 0.0
        if adjustment:
            fraction = self._summary_scroll_fraction(adjustment)
            fraction = min(1.0, max(0.0, fraction))
        percent = int(round(fraction * 100))
        self._summary_progress_label.set_text(f"{percent}%")

    def _on_summary_scroll(self, adjustment: Gtk.Adjustment) -> None:
        fraction = self._summary_scroll_fraction(adjustment)
        fraction = min(1.0, max(0.0, fraction))
        if (
            self._ai_active_view == AI_VIEW_FILE
            and not self._summary_scroll_restore_guard
            and self._summary_pending_restore_fraction is None
            and not self._summary_is_paged()
        ):
            self._current_view_state().summary_scroll_fraction = fraction
        self._update_summary_progress_label(adjustment)

    def _capture_summary_scroll_position(self) -> None:
        if not self._summary_scroller or not self._summary_loaded_path:
            return
        state = self._current_view_state()
        if self._summary_is_paged():
            state.summary_current_page = self._summary_edition_page
            return
        if self._summary_pending_restore_fraction is not None:
            state.summary_scroll_fraction = self._summary_pending_restore_fraction
            return
        vadj = self._summary_scroller.get_vadjustment()
        if not vadj:
            return
        fraction = self._summary_scroll_fraction(vadj)
        state.summary_scroll_fraction = min(1.0, max(0.0, fraction))

    def _cancel_pending_summary_scroll_restore(self) -> None:
        if self._summary_scroll_restore_source_id is not None:
            GLib.source_remove(self._summary_scroll_restore_source_id)
        self._summary_scroll_restore_source_id = None
        self._summary_pending_restore_fraction = None
        self._summary_scroll_restore_geometry = None
        self._summary_scroll_restore_stable_passes = 0
        self._summary_scroll_restore_attempts = 0

    def _prepare_summary_scroll_restore(self, fraction: float) -> None:
        self._cancel_pending_summary_scroll_restore()
        self._summary_pending_restore_fraction = min(1.0, max(0.0, fraction))

    def _schedule_pending_summary_scroll_restore(self, fraction: float) -> None:
        self._prepare_summary_scroll_restore(fraction)
        self._summary_scroll_restore_source_id = GLib.timeout_add(
            SUMMARY_SCROLL_RESTORE_INTERVAL_MS,
            self._apply_pending_summary_scroll_restore,
        )

    def _apply_pending_summary_scroll_restore(self) -> bool:
        fraction = self._summary_pending_restore_fraction
        if fraction is None or not self._summary_scroller:
            self._cancel_pending_summary_scroll_restore()
            return False
        vadj = self._summary_scroller.get_vadjustment()
        if not vadj:
            self._cancel_pending_summary_scroll_restore()
            return False

        lower = vadj.get_lower()
        upper = vadj.get_upper()
        page_size = vadj.get_page_size()
        geometry = (lower, upper, page_size)
        # ViewStack mapping and panel sizing can update the adjustment over
        # several frames. Keep restoring until its geometry settles.
        if geometry == self._summary_scroll_restore_geometry:
            self._summary_scroll_restore_stable_passes += 1
        else:
            self._summary_scroll_restore_geometry = geometry
            self._summary_scroll_restore_stable_passes = 1
        self._summary_scroll_restore_attempts += 1

        total = upper - lower - page_size
        if total > 0:
            target = lower + fraction * total
            self._summary_scroll_restore_guard = True
            try:
                vadj.set_value(target)
            finally:
                self._summary_scroll_restore_guard = False
            self._update_summary_progress_label(vadj)

        restore_complete = (
            total > 0
            and self._summary_scroll_restore_stable_passes
            >= SUMMARY_SCROLL_RESTORE_STABLE_PASSES
        )
        attempts_exhausted = (
            self._summary_scroll_restore_attempts
            >= SUMMARY_SCROLL_RESTORE_MAX_ATTEMPTS
        )
        if not restore_complete and not attempts_exhausted:
            return True

        self._current_view_state().summary_scroll_fraction = fraction
        self._summary_scroll_restore_source_id = None
        self._summary_pending_restore_fraction = None
        self._summary_scroll_restore_geometry = None
        self._summary_scroll_restore_stable_passes = 0
        self._summary_scroll_restore_attempts = 0
        return False

    def _restore_summary_scroll_position(self, path: Path | None) -> None:
        if not path or not self._summary_scroller:
            return
        state = self._current_view_state()
        if not state.summary_loaded_path or state.summary_loaded_path != path:
            return
        fraction = state.summary_scroll_fraction
        if fraction is None:
            return
        self._restore_summary_scroll_fraction(fraction)

    def _restore_summary_position(self, path: Path | None) -> None:
        if not path:
            return
        state = self._current_view_state()
        if self._summary_is_paged():
            if (
                state.summary_loaded_path == path
                and state.summary_current_page
                and (
                    state.summary_current_page != self._summary_edition_page
                    or not self._summary_has_text()
                )
            ):
                # Only render when the current page differs; re-showing the
                # view must not rebuild an unchanged structured page.
                self._display_summary_page(state.summary_current_page)
            return
        if state.summary_loaded_path == path and state.summary_scroll_fraction is not None:
            self._restore_summary_scroll_fraction(state.summary_scroll_fraction)
            return
        self._restore_summary_bookmark_or_top(path)

    def _summary_bookmarks_path_for(self, summary_path: Path) -> Path:
        return summary_path.parent / SUMMARY_BOOKMARKS_FILENAME

    def _read_summary_bookmarks(self, bookmarks_path: Path) -> dict[str, Any]:
        try:
            raw = bookmarks_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(data, dict):
            return data
        return {}

    def _extract_summary_bookmark_entry(self, summary_path: Path) -> dict[str, Any] | None:
        bookmarks_path = self._summary_bookmarks_path_for(summary_path)
        data = self._read_summary_bookmarks(bookmarks_path)
        bookmarks = data.get("bookmarks")
        if not isinstance(bookmarks, dict):
            return None
        entry = bookmarks.get(summary_path.name)
        if not isinstance(entry, dict):
            return None
        return entry

    def _extract_summary_bookmark_line(self, summary_path: Path) -> int | None:
        entry = self._extract_summary_bookmark_entry(summary_path)
        if entry is None:
            return None
        try:
            line_num = int(entry.get("line"))
        except (TypeError, ValueError):
            return None
        if line_num < 1:
            return None
        return line_num

    def _summary_bookmark_page(self, summary_path: Path) -> int | None:
        """Resolve the saved bookmark to a paper page for paged summaries.

        Version-3 bookmarks name their paper page, the summary source hash,
        and the edition PDF hash. The exact page is honored only when both
        hashes still match; a matching source with a different PDF hash means
        the edition was repaginated, so the saved source line maps through
        the current sidecar instead and the user is notified. Legacy
        version-2 page bookmarks validate the source hash and then use their
        stored line fallback rather than trusting an obsolete page number.
        Version-1 line bookmarks map to the first sidecar page whose
        source-line range contains the line; they are not rewritten until the
        user next sets a bookmark. Any source mismatch or unusable line/page
        falls back safely to page 1.
        """
        if not self._summary_is_paged() or self._summary_edition is None:
            return None
        entry = self._extract_summary_bookmark_entry(summary_path)
        if entry is None:
            return None
        version = entry.get("version")
        if version in (2, 3):
            source_sha = entry.get("source_sha256")
            if source_sha != self._summary_edition.source_sha256:
                self._ai_transient_toast(
                    "The summary changed since this bookmark was saved; starting at page 1."
                )
                return 1
            if version == 3:
                pdf_sha = entry.get("pdf_sha256")
                if not isinstance(pdf_sha, str) or not pdf_sha:
                    return 1
                if pdf_sha != self._summary_edition.pdf_sha256:
                    return self._repaginated_bookmark_page(entry)
                try:
                    page = int(entry.get("page"))
                except (TypeError, ValueError):
                    return 1
                if page < 1 or page > self._summary_edition.page_count:
                    return 1
                return page
            # Legacy version-2: the named page may be obsolete after the v2
            # repagination, so map the stored line fallback instead.
            line_num = self._extract_summary_bookmark_line(summary_path)
            if line_num is None:
                return 1
            return find_page_for_source_line(self._summary_edition, line_num)
        line_num = self._extract_summary_bookmark_line(summary_path)
        if line_num is None:
            return None
        return find_page_for_source_line(self._summary_edition, line_num)

    def _repaginated_bookmark_page(self, entry: dict[str, Any]) -> int:
        """Map a repaginated bookmark's saved source line to the new layout."""
        self._ai_transient_toast(
            "Summary pagination changed since this bookmark was saved; "
            "returning to the saved line in the new layout."
        )
        try:
            line_num = int(entry.get("line"))
        except (TypeError, ValueError):
            return 1
        if line_num < 1:
            return 1
        assert self._summary_edition is not None
        return find_page_for_source_line(self._summary_edition, line_num)

    def _scroll_summary_to_line(self, line_num: int) -> None:
        if not self._summary_view or not self._summary_buffer:
            return
        clamped = max(1, line_num)

        def _apply(remaining: int) -> bool:
            if not self._summary_view or not self._summary_buffer:
                return False
            line_count = self._summary_buffer.get_line_count()
            if line_count <= 0:
                if remaining <= 0:
                    return False
                GLib.timeout_add(50, _apply, remaining - 1)
                return False
            target_line = min(clamped, line_count) - 1
            iter_result = self._summary_buffer.get_iter_at_line(target_line)
            if isinstance(iter_result, tuple):
                if len(iter_result) == 2:
                    success, iter_ = iter_result
                    if not success:
                        iter_ = self._summary_buffer.get_start_iter()
                else:
                    iter_ = iter_result[-1]
            else:
                iter_ = iter_result
            self._summary_view.scroll_to_iter(iter_, 0.08, True, 0.0, 0.0)
            self._update_summary_progress_label()
            return False

        GLib.idle_add(_apply, 8)

    def _restore_summary_bookmark_or_top(self, summary_path: Path) -> None:
        line_num = self._extract_summary_bookmark_line(summary_path)
        if line_num is None:
            self._scroll_summary_to_line(1)
            return
        self._scroll_summary_to_line(line_num)

    def _top_visible_summary_line_number(self) -> int | None:
        if not self._summary_view or not self._summary_buffer:
            return None
        if self._summary_buffer.get_char_count() <= 0:
            return None
        try:
            visible_rect = self._summary_view.get_visible_rect()
            line_result = self._summary_view.get_line_at_y(visible_rect.y)
        except (AttributeError, TypeError, ValueError):
            return 1
        if isinstance(line_result, tuple):
            if not line_result:
                return 1
            iter_ = line_result[0]
        else:
            iter_ = line_result
        if iter_ is None:
            return 1
        return iter_.get_line() + 1

    def _summary_has_saved_bookmark(self) -> bool:
        if not self._summary_loaded_path:
            return False
        return self._extract_summary_bookmark_line(self._summary_loaded_path) is not None

    def _refresh_summary_actions_state(self) -> None:
        has_summary = bool(self._summary_loaded_path)
        has_bookmark = self._summary_has_saved_bookmark()
        has_printable_text = bool(self._summary_raw.strip())
        if self._summary_bookmark_action_button:
            self._summary_bookmark_action_button.set_sensitive(has_summary and has_printable_text)
        if self._summary_return_bookmark_action_button:
            self._summary_return_bookmark_action_button.set_sensitive(has_summary and has_bookmark)
        self._update_summary_page_controls()

    def _on_summary_bookmark_clicked(self, _button: Gtk.Button) -> None:
        if not self._summary_loaded_path:
            self._ai_transient_toast("No summary file is loaded.")
            return
        bookmarks_path = self._summary_bookmarks_path_for(self._summary_loaded_path)
        data = self._read_summary_bookmarks(bookmarks_path)
        bookmarks = data.get("bookmarks")
        if not isinstance(bookmarks, dict):
            bookmarks = {}
        if self._summary_is_paged():
            assert self._summary_edition is not None
            page = self._summary_edition_page
            entry: dict[str, Any] = {
                "page": page,
                "line": self._summary_edition.pages[page - 1].source_first_line,
                "source_sha256": self._summary_edition.source_sha256,
                "pdf_sha256": self._summary_edition.pdf_sha256,
                "layout_id": self._summary_edition.layout_id,
                "version": 3,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            label = f"page {page}"
        else:
            line_num = self._top_visible_summary_line_number()
            if line_num is None:
                self._ai_transient_toast("No summary text is available to bookmark.")
                return
            entry = {
                "line": line_num,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            label = f"line {line_num}"
        bookmarks[self._summary_loaded_path.name] = entry
        data["version"] = 3 if self._summary_is_paged() else 1
        data["bookmarks"] = bookmarks
        try:
            bookmarks_path.parent.mkdir(parents=True, exist_ok=True)
            bookmarks_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        except OSError as exc:  # noqa: BLE001
            self._ai_transient_toast(f"Could not save summary bookmark: {exc}")
            return
        self._refresh_summary_actions_state()
        self._ai_transient_toast(
            f"Bookmarked {self._summary_loaded_path.name} at {label}."
        )

    def _on_summary_return_bookmark_clicked(self, _button: Gtk.Button) -> None:
        if not self._summary_loaded_path:
            self._ai_transient_toast("No summary file is loaded.")
            return
        if self._summary_is_paged():
            page = self._summary_bookmark_page(self._summary_loaded_path)
            if page is None:
                self._ai_transient_toast("No saved bookmark for this summary.")
                return
            self._display_summary_page(page)
            self._ai_transient_toast(
                f"Returned to bookmark in {self._summary_loaded_path.name} at page {page}."
            )
            return
        line_num = self._extract_summary_bookmark_line(self._summary_loaded_path)
        if line_num is None:
            self._ai_transient_toast("No saved bookmark for this summary.")
            return
        self._scroll_summary_to_line(line_num)
        self._ai_transient_toast(
            f"Returned to bookmark in {self._summary_loaded_path.name} at line {line_num}."
        )

    def _restore_summary_scroll_fraction(self, fraction: float) -> None:
        if not self._summary_scroller:
            return
        self._schedule_pending_summary_scroll_restore(fraction)

    def _summary_link_at_coords(
        self,
        textview: Gtk.TextView,
        x: float,
        y: float,
    ) -> tuple[str, str] | None:
        bx, by = textview.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        iter_result = textview.get_iter_at_location(int(bx), int(by))
        if isinstance(iter_result, tuple):
            success, iter_ = iter_result
            if not success:
                return None
        else:
            iter_ = iter_result
        if iter_ is None:
            return None
        for tag in iter_.get_tags():
            link = self._summary_link_tag_lookup.get(tag)
            if link is not None:
                return link
        return None

    def _on_summary_motion(
        self,
        _controller: Gtk.EventControllerMotion,
        x: float,
        y: float,
    ) -> None:
        if not self._summary_view:
            return
        link = self._summary_link_at_coords(self._summary_view, x, y)
        if link:
            self._summary_view.set_cursor_from_name("pointer")
        else:
            self._summary_view.set_cursor_from_name(None)

    def _on_summary_leave(self, _controller: Gtk.EventControllerMotion) -> None:
        if self._summary_view:
            self._summary_view.set_cursor_from_name(None)

    def _on_summary_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
    ) -> None:
        button = gesture.get_current_button()
        if button and button != Gdk.BUTTON_PRIMARY:
            return
        if not self._summary_view:
            return
        self._summary_view.grab_focus()
        self._summary_view.set_cursor_visible(False)
        link = self._summary_link_at_coords(self._summary_view, x, y)
        if not link:
            return
        self._activate_link(link)

    def _activate_link(self, link: tuple[str, str]) -> None:
        kind, value = link
        if kind == 'quotation':
            self._activate_quotation(value)
            return
        if kind == "page":
            self._show_page_from_link(value)
            return
        cleaned, _trailing = split_link_phrase(value)
        if not cleaned:
            return
        self._set_grep_entry_text(cleaned)
        self._apply_grep(cleaned)

    def _show_page_from_link(self, page_str: str) -> None:
        try:
            page_num = int(page_str)
        except ValueError:
            return
        if not self.pages:
            return
        idx = bisect.bisect_left(self.pages, page_num)
        if idx >= len(self.pages) or self.pages[idx] != page_num:
            self._transient_toast(f"Page {page_num:04d} not available")
            return
        self.current_index = idx
        self._load_current()

    def _image_path_for_page(self, page: int) -> Path:
        return self.images_dir / f"{page:04d}.png"

    def _load_image_for_page(self, page: int, *, silent: bool = False) -> bool:
        if not (self._image_picture and self._image_scroller):
            return False
        text_path = self.page_to_path.get(page)
        if not text_path:
            if not silent:
                self._transient_toast(f"Text for page {page:04d} not available")
            return False
        image_path = self._image_path_for_page(page)
        if not image_path.exists():
            if not silent:
                self._transient_toast(f"Image {image_path.name} not found")
            return False

        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(image_path))
        except GLib.Error:
            if not silent:
                self._transient_toast(f"Image {image_path.name} could not be loaded")
            return False

        self._image_pixbuf = pixbuf
        self._image_scaled_size = None
        self._image_viewport_size = None
        self._start_image_scale_tick()
        self._update_image_scaled()
        self._image_picture.set_alternative_text(f"Page {page:04d} image")

        vadj = self._image_scroller.get_vadjustment()
        if vadj:
            GLib.idle_add(vadj.set_value, vadj.get_lower())
        hadj = self._image_scroller.get_hadjustment()
        if hadj:
            GLib.idle_add(hadj.set_value, hadj.get_lower())
        return True

    def _load_image_preview_for_page(self, page: int) -> None:
        if not (self._image_preview_picture and self._image_preview_button):
            return
        image_path = self._image_path_for_page(page)
        if not image_path.exists():
            self._clear_image_preview()
            return
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(image_path))
        except GLib.Error:
            self._clear_image_preview()
            return

        width = max(1, pixbuf.get_width())
        height = max(1, pixbuf.get_height())
        scale = IMAGE_PREVIEW_THUMB_WIDTH / width
        target_width = IMAGE_PREVIEW_THUMB_WIDTH
        target_height = max(1, int(height * scale))
        scaled = pixbuf.scale_simple(
            target_width,
            target_height,
            GdkPixbuf.InterpType.BILINEAR,
        )
        if not scaled:
            self._clear_image_preview()
            return

        texture = Gdk.Texture.new_for_pixbuf(scaled)
        self._image_preview_picture.set_paintable(texture)
        self._image_preview_picture.set_size_request(target_width, target_height)
        self._image_preview_picture.set_alternative_text(f"Page {page:04d} image preview")
        self._image_preview_button.set_tooltip_text(f"Open page {page:04d} image")
        self._image_preview_button.set_sensitive(True)
        self._image_preview_button.set_visible(True)
        if self._case_visual and self._case_visual.expanded:
            self._queue_embedded_ai_panel_height_update(after_render=True)

    def _clear_image_preview(self) -> None:
        if self._image_preview_picture:
            self._image_preview_picture.set_paintable(None)
            self._image_preview_picture.set_alternative_text("")
            self._image_preview_picture.set_size_request(-1, -1)
        if self._image_preview_button:
            self._image_preview_button.set_sensitive(False)
            self._image_preview_button.set_visible(False)
            if self._case_visual and self._case_visual.expanded:
                self._queue_embedded_ai_panel_height_update(after_render=True)

    def _on_image_preview_clicked(self, _button: Gtk.Button) -> None:
        self._set_show_image(True)

    def _on_image_pressed(
        self, gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        if gesture.get_button() == Gdk.BUTTON_PRIMARY:
            self._go_next()
        else:
            self._go_prev()

    def _clear_image_view(self) -> None:
        if self._image_picture:
            self._image_picture.set_paintable(None)
            self._image_picture.set_alternative_text("")
            self._image_picture.set_size_request(-1, -1)
        if self._image_fixed:
            self._image_fixed.set_size_request(-1, -1)
        self._image_pixbuf = None
        self._image_scaled_size = None
        self._stop_image_scale_tick()
        self._image_viewport_size = None

    def _start_image_scale_tick(self) -> None:
        if not self._image_scroller or self._image_tick_id is not None:
            return
        self._image_tick_id = self._image_scroller.add_tick_callback(self._on_image_tick)

    def _stop_image_scale_tick(self) -> None:
        if not self._image_scroller or self._image_tick_id is None:
            return
        self._image_scroller.remove_tick_callback(self._image_tick_id)
        self._image_tick_id = None

    def _on_image_tick(
        self,
        _widget: Gtk.Widget,
        _frame_clock: Gdk.FrameClock,
    ) -> bool:
        if not self._image_pixbuf or not self._image_scroller:
            return False
        width = self._image_scroller.get_width()
        height = self._image_scroller.get_height()
        if width > 0 and height > 0 and (width, height) != self._image_viewport_size:
            self._image_viewport_size = (width, height)
            self._update_image_scaled()
        return True

    def _update_image_scaled(self) -> None:
        if not (self._image_picture and self._image_scroller and self._image_pixbuf):
            return
        viewport_width = self._image_scroller.get_width()
        viewport_height = self._image_scroller.get_height()
        if viewport_width <= 0 or viewport_height <= 0:
            return
        width = self._image_pixbuf.get_width()
        height = self._image_pixbuf.get_height()
        scale = min(1.0, viewport_width / width, viewport_height / height)
        target_width = max(1, int(width * scale))
        target_height = max(1, int(height * scale))
        if self._image_scaled_size == (target_width, target_height):
            return
        scaled = self._image_pixbuf.scale_simple(
            target_width,
            target_height,
            GdkPixbuf.InterpType.BILINEAR,
        )
        if not scaled:
            return
        texture = Gdk.Texture.new_for_pixbuf(scaled)
        self._image_picture.set_paintable(texture)
        self._image_picture.set_size_request(target_width, target_height)
        if self._image_fixed:
            self._image_fixed.set_size_request(target_width, target_height)
        self._image_scaled_size = (target_width, target_height)

    def _show_image_update_visible(self) -> None:
        if not self._content_stack:
            return
        target = "image" if self._show_image else "text"
        current = self._content_stack.get_visible_child_name()
        if current != target:
            self._content_stack.set_visible_child_name(target)

    def _sync_show_image_action(self) -> None:
        if not self._show_image_action:
            self._sync_image_return_button()
            return
        state = self._show_image_action.get_state()
        current = state.get_boolean() if state is not None else None
        if current != self._show_image:
            self._show_image_action.set_state(GLib.Variant.new_boolean(self._show_image))
        self._sync_image_return_button()

    def _sync_image_return_button(self) -> None:
        button = self._back_to_text_button
        if button is None:
            return
        if not self._show_image and button.is_focus():
            # Focusing the reader must not move its viewport to the cursor.
            adjustment = self.scroller.get_vadjustment()
            position = adjustment.get_value()
            self.textview.grab_focus()
            adjustment.set_value(position)
        button.set_visible(self._show_image)

    def _set_summary_active_source(self, source: str | None) -> None:
        self._summary_active_source = source
        self._sync_ai_view_toggles(self._ai_active_view)
        self._sync_sidebar_active_page()
        if self._ai_active_view == AI_VIEW_FILE:
            self._refresh_case_tools_status()

    def _infer_summary_source(self, path: Path) -> str:
        inferred = filename_source(path)
        if inferred:
            return inferred
        name = path.name.casefold()
        if name in HEARING_SUMMARY_CANDIDATES or "hearing" in name:
            return SUMMARY_SOURCE_HEARING
        if name in REPORTS_SUMMARY_CANDIDATES or "report" in name:
            return SUMMARY_SOURCE_REPORTS
        if name in MOTIONS_SUMMARY_CANDIDATES or "motion" in name:
            return SUMMARY_SOURCE_MOTIONS
        manifest_path = _find_manifest_near_path(self.input_dir)
        if manifest_path:
            manifest = _read_manifest_file(manifest_path)
            files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
            summary_path = _path_from_manifest(
                files.get(MINUTES_SUMMARY_MANIFEST_KEY),
                manifest_path.parent,
            )
            if summary_path and summary_path.resolve() == path.resolve():
                return SUMMARY_SOURCE_MINUTES
        return SUMMARY_SOURCE_HEARING

    def _set_font_preferences(
        self,
        *,
        font_size_pt: int | None = None,
        ai_font_size_pt: int | None = None,
        table_font_size_pt: int | None = None,
        record_font_family_name: str | None = None,
        persist: bool = True,
    ) -> None:
        base = self._font_size_pt
        ai = self._ai_font_size_pt
        table = self._table_font_size_pt
        record_font_family = self._record_font_family_name
        if font_size_pt is not None:
            base = _coerce_font_size(font_size_pt, DEFAULT_FONT_SIZE_PT)
        if ai_font_size_pt is not None:
            ai = _coerce_font_size(ai_font_size_pt, max(base, DEFAULT_AI_FONT_SIZE_PT))
        if table_font_size_pt is not None:
            table = _coerce_font_size(table_font_size_pt, base)
        if record_font_family_name is not None:
            record_font_family = _normalize_record_font_family_name(record_font_family_name)
        self._font_size_pt = base
        self._ai_font_size_pt = ai
        self._table_font_size_pt = table
        self._record_font_family_name = record_font_family
        self._record_font_family_css = _record_font_css_for_name(record_font_family)
        if persist:
            save_font_preferences(base, ai, table, record_font_family_name=record_font_family)
        self._apply_text_color(self._current_text_color)
        self._apply_table_font_size_to_current_buffer()
        if self.textview:
            continuation = self.textview.get_buffer().get_tag_table().lookup("transcript-continuation")
            if continuation:
                continuation.set_property("pixels-above-lines", round(base * 0.85))

    def get_font_preferences(self) -> tuple[int, int, int]:
        return self._font_size_pt, self._ai_font_size_pt, self._table_font_size_pt

    def get_record_font_family_name(self) -> str:
        return self._record_font_family_name

    def update_font_sizes(
        self,
        *,
        font_size_pt: int | None = None,
        ai_font_size_pt: int | None = None,
        table_font_size_pt: int | None = None,
        record_font_family_name: str | None = None,
        persist: bool = True,
    ) -> None:
        self._set_font_preferences(
            font_size_pt=font_size_pt,
            ai_font_size_pt=ai_font_size_pt,
            table_font_size_pt=table_font_size_pt,
            record_font_family_name=record_font_family_name,
            persist=persist,
        )

    def update_ai_font_size(self, ai_font_size_pt: int) -> None:
        self.update_font_sizes(ai_font_size_pt=ai_font_size_pt)

    def _summary_has_text(self) -> bool:
        return bool(self._summary_buffer and self._summary_buffer.get_char_count() > 0)

    def _show_summary_view(self, *, switch_view: bool = True) -> None:
        if switch_view:
            self._set_ai_view(AI_VIEW_FILE)
        if self._summary_scroller:
            self._summary_scroller.queue_resize()
        if self._summary_view:
            self._summary_view.set_cursor_visible(False)
        if self._summary_loaded_path:
            self._restore_summary_position(self._summary_loaded_path)
        self._update_summary_progress_label()

    def _set_show_image(self, enabled: bool, *, silent: bool = False) -> bool:
        if enabled:
            if not self.pages:
                if not silent:
                    self._transient_toast("No page available to display an image.")
                self._sync_show_image_action()
                self._refresh_search_highlighted_button()
                return False
            page = self.pages[self.current_index]
            if not self._load_image_for_page(page, silent=silent):
                self._clear_image_view()
                self._show_image = False
                self._show_image_update_visible()
                self._sync_show_image_action()
                self._refresh_search_highlighted_button()
                return False
            self._show_image = True
            self._show_image_update_visible()
            self._sync_show_image_action()
            self._refresh_search_highlighted_button()
            return True

        # Always force the stack back to the text view when disabling image mode,
        # even if the flag was already false (e.g., after returning from a different view).
        self._show_image = False
        self._show_image_update_visible()
        self._clear_image_view()
        self._sync_show_image_action()
        self._refresh_search_highlighted_button()
        return True

    def _link_at_coords(self, textview: Gtk.TextView, x: float, y: float) -> tuple[str, str] | None:
        bx, by = textview.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        iter_result = textview.get_iter_at_location(int(bx), int(by))
        if isinstance(iter_result, tuple):
            success, iter_ = iter_result
            if not success:
                return None
        else:
            iter_ = iter_result
        if iter_ is None:
            return None
        for tag in iter_.get_tags():
            link = self._link_tag_lookup.get(tag)
            if link is not None:
                return link
        return None

    def _update_page_nav_buttons(self) -> None:
        enabled = bool(self.pages)
        if self._page_back_one_button:
            self._page_back_one_button.set_sensitive(enabled)
        if self._page_forward_one_button:
            self._page_forward_one_button.set_sensitive(enabled)
        if self._page_number_entry:
            self._page_number_entry.set_sensitive(bool(self.pages))
        self._refresh_minute_order_controls()
        self._refresh_record_boundary_date_label()
        if self._page_total_label and self._page_number_entry:
            if self.pages and 0 <= self.current_index < len(self.pages):
                current_page = self.pages[self.current_index]
                entry_text, detail_text = format_page_nav_labels(
                    current_page,
                    len(self.pages),
                    self._transcript_page_index,
                )
                if not self._page_number_entry.has_focus():
                    self._page_number_entry.set_text(entry_text)
                self._page_total_label.set_text(detail_text)
            else:
                if not self._page_number_entry.has_focus():
                    self._page_number_entry.set_text("")
                self._page_total_label.set_text("--/--")

    def _update_grep_hit_navigation(self) -> None:
        total_hits = len(self._grep_match_order) if self._grep_active else 0
        current_index = min(max(self._grep_current_match_index, 0), total_hits - 1)
        if self._grep_hit_label:
            status_text = format_grep_status_text(
                self._grep_match_order,
                self._grep_current_match_index,
            )
            self._grep_hit_label.set_text(status_text)
            self._grep_hit_label.set_visible(bool(status_text))
        show_hit_navigation = total_hits > 0
        prev_enabled = total_hits > 0 and current_index > 0
        next_enabled = total_hits > 0 and current_index < total_hits - 1
        if self._grep_prev_hit_button:
            self._grep_prev_hit_button.set_visible(show_hit_navigation)
            self._grep_prev_hit_button.set_sensitive(prev_enabled)
        if self._grep_next_hit_button:
            self._grep_next_hit_button.set_visible(show_hit_navigation)
            self._grep_next_hit_button.set_sensitive(next_enabled)
        self._sync_citation_buttons()

    def _update_header(self) -> None:
        self._update_page_nav_buttons()
        self._update_grep_hit_navigation()
        if not self.pages:
            self._set_window_title("No pages found")
            return
        page = self.pages[self.current_index]
        self._set_window_title(f"Page {page:04d}")

    def _read_page_text(self, page: int) -> tuple[str, str, list[int]]:
        if (
            page in self._page_cache
            and page in self._page_search_cache
            and page in self._page_search_map_cache
        ):
            return (
                self._page_cache[page],
                self._page_search_cache[page],
                self._page_search_map_cache[page],
            )
        path = self.page_to_path.get(page)
        if not path:
            return "", "", []
        return self._cache_page_text(page, self._read_text_file(path))

    def _cache_page_text(self, page: int, content: str) -> tuple[str, str, list[int]]:
        normalized, norm_to_orig = normalize_text_for_search_with_map(content)

        self._page_cache[page] = content
        self._page_search_cache[page] = normalized
        self._page_search_map_cache[page] = norm_to_orig
        return content, normalized, norm_to_orig

    def _read_text_file(self, path: Path) -> str:
        try:
            with io.open(path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except Exception as exc:  # noqa: BLE001
            content = f"Error reading {path.name}: {exc}"
        return content.replace("\r\n", "\n").replace("\r", "\n")

    def _transcript_breakdown_available(self) -> bool:
        return self.transcript_page_number_series_path.is_file()

    def _refresh_transcript_breakdown_action(self) -> None:
        if not self._show_transcript_breakdown_action:
            return
        self._show_transcript_breakdown_action.set_enabled(
            self._transcript_breakdown_available()
        )

    def _ensure_transcript_breakdown_window(self) -> Adw.ApplicationWindow:
        if self._transcript_breakdown_window:
            return self._transcript_breakdown_window

        window = Adw.ApplicationWindow(application=self, title="Transcript Page Breakdown")
        window.set_default_size(760, 560)
        window.set_resizable(True)
        if self.win:
            window.set_transient_for(self.win)

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.add_css_class("flat")
        header.set_title_widget(Adw.WindowTitle(title="Transcript Page Breakdown"))
        view.add_top_bar(header)

        text_view = Gtk.TextView()
        text_view.set_editable(False)
        text_view.set_cursor_visible(False)
        text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        text_view.set_top_margin(16)
        text_view.set_bottom_margin(16)
        text_view.set_left_margin(18)
        text_view.set_right_margin(18)
        self._transcript_breakdown_buffer = text_view.get_buffer()

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_hexpand(True)
        scroller.set_vexpand(True)
        scroller.set_child(text_view)
        view.set_content(scroller)

        window.set_content(view)
        window.connect("close-request", self._on_transcript_breakdown_closed)
        self._transcript_breakdown_window = window
        return window

    def _on_transcript_breakdown_closed(self, _window: Gtk.Window) -> bool:
        self._transcript_breakdown_window = None
        self._transcript_breakdown_buffer = None
        return False

    def _close_transcript_breakdown_window(self) -> None:
        window = self._transcript_breakdown_window
        self._transcript_breakdown_window = None
        self._transcript_breakdown_buffer = None
        if window:
            window.close()

    def _show_transcript_breakdown(self) -> None:
        path = self.transcript_page_number_series_path
        if not path.is_file():
            self._refresh_transcript_breakdown_action()
            self._transient_toast("Transcript page breakdown not available.")
            return
        content = self._read_text_file(path)
        rendered_text, markdown_spans = render_transcript_breakdown_markdown(content)
        window = self._ensure_transcript_breakdown_window()
        if self._transcript_breakdown_buffer:
            self._transcript_breakdown_buffer.set_text(rendered_text)
            self._apply_markdown_spans(self._transcript_breakdown_buffer, markdown_spans)
            self._append_rounded_grid_table_style(
                self._transcript_breakdown_buffer,
                rendered_text,
                0,
            )
        window.present()

    def _on_show_transcript_breakdown_action(
        self,
        _action: Gio.SimpleAction,
        _param: GLib.Variant | None,
    ) -> None:
        self._show_transcript_breakdown()

    def _render_page_display(
        self,
        _page: int,
        content: str,
        highlights: list[tuple[int, int]] | None,
    ) -> tuple[str, list[tuple[int, int]] | None]:
        self._reading_presentation = None
        self._reading_page = None
        eligible = _page in getattr(self, "_reading_pages", ())
        adjusted = [(start, end) for start, end in highlights or [] if end > start]
        if eligible and self._reading_mode:
            presentation = render_readable(content)
            self._reading_presentation = presentation
            self._reading_page = _page
            if presentation.diagnostic == "readable":
                adjusted = [presentation.mapping.display_span(start, end) for start, end in adjusted]
                content = presentation.text
        status = getattr(self, "_reading_status", None)
        if status:
            presentation = self._reading_presentation
            status.set_visible(bool(presentation and presentation.diagnostic != "readable"))
            status.set_tooltip_text(presentation.diagnostic if presentation else "")
        return content, adjusted if adjusted else None

    def _on_reading_mode_changed(self, _action: Gio.SimpleAction, value: GLib.Variant) -> None:
        self._set_transcript_view(value.get_string())

    def _set_transcript_view(self, view: str) -> None:
        mode = view == "readable"
        if view not in TRANSCRIPT_VIEWS or mode == self._reading_mode:
            return
        self._reading_mode = mode
        if self._reading_view_action:
            self._reading_view_action.set_state(GLib.Variant("s", view))
        page = self._current_page_number()
        if page not in self._reading_pages or self.textview is None:
            return

        source = self._page_cache.get(page)
        anchor = self._capture_record_viewport(page, source) if source is not None else None
        buffer = self.textview.get_buffer()
        selection = buffer.get_selection_bounds()
        old = self._reading_presentation
        source_selection = None
        if selection:
            a, b = (it.get_offset() for it in selection)
            source_selection = old.mapping.source_span(a, b) if old and old.diagnostic == "readable" else (a, b)
        self._load_current()
        if self._reading_snapshot is None or source != self._page_cache.get(page):
            return
        if source_selection is not None:
            new = self._reading_presentation
            a, b = (new.mapping.display_span(*source_selection)
                    if new and new.diagnostic == "readable" else source_selection)
            buffer.select_range(buffer.get_iter_at_offset(a), buffer.get_iter_at_offset(b))
        self._restore_record_viewport(page, anchor)

    def _open_answer_passage(self, page: int, verified: dict[int, tuple[str, tuple[int, int]]]) -> None:
        self._clear_grep_state()
        self._split_guards = getattr(verified, 'guards', None)
        if stale_split(self._split_guards, page):
            self._transient_toast('Record changed. Check the quotation again.')
            return
        self._grep_phrase_raw = None
        self._set_grep_entry_text('')
        self._set_show_image(False, silent=True)
        self.current_index = self.pages.index(page)
        for number, (text, span) in verified.items():
            self._record_highlights[number] = [span]
            self._highlight_digests[number] = sha256(text.encode()).digest()
        self._load_current(verified_text=verified[page][0], reveal_passage=True)

    def _load_current(self, *, verified_text: str | None = None, scroll_to_hit: bool = False,
                      reveal_passage: bool = False) -> None:
        if hasattr(self, '_answer_badges'):
            self._answer_badges.navigation += 1
        self._refresh_category_appearance()
        if not self.pages:
            self._reading_presentation = None
            self._reading_page = None
            self._reading_snapshot = None
            if self._reading_status:
                self._reading_status.set_visible(False)
            self._set_text("")
            self._clear_image_preview()
            self._set_show_image(False, silent=True)
            return
        page = self.pages[self.current_index]
        path = self.page_to_path.get(page)
        if path is None or (verified_text is None and not path.exists()):
            self._reading_presentation = None
            self._reading_page = None
            self._reading_snapshot = None
            if self._reading_status:
                self._reading_status.set_visible(False)
            if page in self._record_highlights:
                self._clear_grep_state()
            display_text, highlight_spans = f"Missing file for page {page:04d}", None
            self._set_text(display_text, highlight_spans)
            self._clear_image_preview()
            self._set_show_image(False, silent=True)
            self._update_header()
            self._sync_sidebar_active_page(scroll=True)
            return
        try:
            stat = path.stat()
            snapshot = (page, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except OSError:
            snapshot = (page, None)
        if snapshot != self._reading_snapshot:
            self._page_cache.pop(page, None)
            self._page_search_cache.pop(page, None)
            self._page_search_map_cache.pop(page, None)
        self._reading_snapshot = snapshot
        if verified_text is None:
            content, _, _ = self._read_page_text(page)
        else:
            content, _, _ = self._cache_page_text(page, verified_text)
        expected = self._highlight_digests.get(page)
        if (stale_split(getattr(self, '_split_guards', None), page)
                or expected is not None and sha256(content.encode()).digest() != expected):
            self._clear_grep_state()
            self._transient_toast('Record changed. Run Find again.')
        highlights = self._record_highlights.get(page)
        display_text, highlight_spans = self._render_page_display(page, content, highlights)
        self._set_text(display_text, highlight_spans, literal=page in self._reading_pages,
                       record=(page, content))
        self._load_image_preview_for_page(page)
        if self._show_image:
            if not self._load_image_for_page(page):
                self._set_show_image(False, silent=True)
            else:
                self._show_image_update_visible()
        else:
            self._show_image_update_visible()
        self._update_header()
        self._sync_sidebar_active_page(scroll=True)
        if reveal_passage and highlight_spans:
            offset = highlight_spans[0][0]
            if page not in self._reading_pages:
                offset = self._map_markdown_offset(offset, _render_markdown_text(display_text)[2])
            generation = self._answer_badges.navigation

            def reveal() -> bool:
                if generation == self._answer_badges.navigation:
                    self._scroll_current_record_offset(page, snapshot, offset)
                return False
            GLib.idle_add(reveal)
        elif scroll_to_hit and self._grep_hits.get(page):
            self._scroll_to_current_grep_match()

    def _clear_grep_state(self) -> None:
        self._grep_search_generation += 1
        self._stop_grep_search_if_running()
        self._record_highlights.clear()
        self._highlight_digests.clear()
        self._split_guards = None
        self._grep_regex = None
        self._grep_active = False
        self._grep_hits.clear()
        self._matching_pages.clear()
        self._matching_lookup.clear()
        self._grep_match_order = []
        self._grep_current_match_index = -1

    def _stop_grep_search_if_running(self) -> None:
        if self._grep_search_cancel_event:
            self._grep_search_cancel_event.set()
        if self._grep_search_thread and self._grep_search_thread.is_alive():
            try:
                self._grep_search_thread.join(timeout=0.1)
            except Exception:
                pass
        self._grep_search_thread = None
        self._grep_search_cancel_event = None

    def _apply_grep(self, phrase: str) -> None:
        self._clear_grep_state()
        phrase = phrase.strip()
        if phrase:
            self._set_show_image(False, silent=True)
        if not phrase:
            self._grep_phrase_raw = None
            self._load_current()
            return

        self._grep_phrase_raw = phrase
        self._update_header()
        try:
            query = compile_query(phrase)
            if query is None:
                self._grep_phrase_raw = None
                self._load_current()
                return
            self._grep_regex = query.regex
        except re.error as exc:
            self._transient_toast(f"Invalid grep pattern: {exc}")
            return
        generation = self._grep_search_generation
        cancel_event = threading.Event()
        pages = list(self.pages)
        page_to_path = dict(self.page_to_path)
        assert self._grep_regex is not None
        worker = threading.Thread(
            target=self._grep_search_worker,
            args=(self._grep_regex, generation, cancel_event, pages, page_to_path,
                  self._reading_pages, self._record_layout, query),
            daemon=True,
        )
        self._grep_search_cancel_event = cancel_event
        self._grep_search_thread = worker
        worker.start()

    def _grep_search_worker(
        self,
        regex: re.Pattern[str],
        generation: int,
        cancel_event: threading.Event,
        pages: list[int],
        page_to_path: dict[int, Path],
        reading_pages: frozenset[int] = frozenset(),
        record_layout: RecordLayout | None = None,
        query: Query | None = None,
    ) -> None:
        local_hits: dict[int, list[tuple[int, int]]] = {}
        tails: dict[int, list[tuple[int, int]]] = {}
        digests = Guarded()
        query = query or Query(regex, record_layout is not None)
        inventory = Inventory(record_layout, tuple(page_to_path.items())) if record_layout else None
        fingerprint, sources = None, {}
        if inventory and query.multiple:
            try:
                fingerprint, sources = _snapshot(inventory, cancel_event)
            except InterruptedError:
                return
            except (OSError, ValueError):
                pass  # No pair authority; still search individual pages.
        previous = None
        for page in pages:
            if cancel_event.is_set():
                return
            path = page_to_path.get(page)
            if not path:
                continue
            try:
                raw, digest = (_read_page(inventory, page, path) if inventory
                               else (self._read_text_file(path), None))
            except (OSError, ValueError):
                continue
            current = SearchPage(page, raw, page in reading_pages, digest)
            pair = pair_view(previous, current, sources) if sources else None
            if pair is not None:
                for span, tail in pair.occurrences(query):
                    local_hits.setdefault(page - 1, []).append(previous.display(span))
                    tails[page] = [current.display(tail)]
                    digests[page - 1] = sha256(previous.text.encode()).digest()
                    digests[page] = sha256(current.text.encode()).digest()
            previous = current
            spans = [current.display(span) for span, _ in SearchView(current).occurrences(query)]
            if spans:
                local_hits[page] = spans
                digests[page] = sha256(current.text.encode()).digest()

        if fingerprint is not None:
            try:
                if tails:
                    digests.guards = split_guards(inventory, fingerprint, sources, tails)
                if not _unchanged(inventory, fingerprint, cancel_event):
                    raise ValueError
            except (OSError, ValueError, KeyError):
                if not cancel_event.is_set():
                    GLib.idle_add(self._search_changed, generation)
                return
        matching_pages = sorted(local_hits.keys())

        GLib.idle_add(
            partial(self._on_grep_search_finished, tails=tails, digests=digests),
            generation,
            local_hits,
            matching_pages,
        )

    def _map_normalized_span_to_original(
        self,
        norm_to_orig: list[int],
        start: int,
        end: int,
        original_len: int,
    ) -> tuple[int, int] | None:
        if not norm_to_orig or end <= start or end <= 0:
            return None
        max_index = len(norm_to_orig) - 1
        if max_index < 0:
            return None
        if start < 0:
            start = 0
        if start > max_index:
            return None
        if end > len(norm_to_orig):
            end = len(norm_to_orig)
        if end <= start:
            return None
        start_orig = norm_to_orig[start]
        end_orig = norm_to_orig[end - 1] + 1
        if end_orig <= start_orig or start_orig >= original_len:
            return None
        if end_orig > original_len:
            end_orig = original_len
        return start_orig, end_orig

    def _search_changed(self, generation):
        if generation == self._grep_search_generation:
            self._clear_grep_state()
            self._transient_toast('Record changed. Run Find again.')
        return False

    def _on_grep_search_finished(
        self,
        generation: int,
        grep_hits: dict[int, list[tuple[int, int]]],
        matching_pages: list[int],
        *, tails: dict[int, list[tuple[int, int]]], digests: dict[int, bytes],
    ) -> bool:
        if generation != self._grep_search_generation:
            return False

        self._grep_search_thread = None
        self._grep_search_cancel_event = None
        self._grep_hits = grep_hits
        self._record_highlights = {page: list(hits) for page, hits in grep_hits.items()}
        for page, spans in tails.items():
            self._record_highlights.setdefault(page, [])[:0] = spans
        self._highlight_digests = digests
        self._split_guards = getattr(digests, 'guards', None)
        self._matching_pages = list(matching_pages)
        self._matching_lookup = {page: idx for idx, page in enumerate(self._matching_pages)}
        self._grep_match_order = build_grep_match_order(self._grep_hits, self._matching_pages)

        if not self._grep_match_order:
            self._grep_active = False
            self._grep_current_match_index = -1
            self._transient_toast("No pages matched the grep phrase")
            self._load_current()
            return False

        self._grep_active = True
        first_page, _first_hit = self._grep_match_order[0]
        if stale_split(self._split_guards, first_page):
            return self._search_changed(generation)
        if first_page in self.pages:
            self.current_index = self.pages.index(first_page)
        self._grep_current_match_index = 0
        self._load_current(scroll_to_hit=True)
        return False

    def _on_grep_prev_hit_clicked(self, _button: Gtk.Button) -> None:
        self._navigate_grep_match(-1)

    def _on_grep_next_hit_clicked(self, _button: Gtk.Button) -> None:
        self._navigate_grep_match(1)

    def _clear_citation_extent(self) -> None:
        self._page_citation_range_start = None
        self._sync_citation_buttons()

    def _resolve_current_citation_range(self) -> tuple[TranscriptPageLabel, TranscriptPageLabel]:
        endpoint = self._current_transcript_page_label()
        anchor = self._page_citation_range_start or endpoint
        if anchor is None or endpoint is None:
            raise ValueError("No transcript citation available for the displayed page.")
        return resolve_citation_range(anchor, endpoint, self.pages, self._transcript_page_index)

    def _on_current_page_citation_clicked(self, _button: Gtk.Button) -> None:
        # Independent even while a range is pending (also used by the shortcut).
        self._insert_current_page_citation_in_prose_or_clipboard()

    def _on_citation_range_clicked(self, _button: Gtk.Button) -> None:
        self._insert_page_citation_range_in_prose_or_clipboard()

    def _on_citation_cancel_clicked(self, _button: Gtk.Button) -> None:
        self._clear_citation_extent()

    def _current_page_citation_for_clipboard(self) -> str:
        current_page = self._current_page_number()
        if current_page is None:
            return ""
        return format_current_page_citation_for_clipboard(
            current_page,
            self._transcript_page_index,
        )

    def _copy_text_to_clipboard(self, text: str) -> bool:
        display = Gdk.Display.get_default()
        if not display:
            return False
        try:
            display.get_clipboard().set(text)
        except Exception:
            return False
        return True

    def _sync_citation_buttons(self) -> None:
        anchor = self._page_citation_range_start
        button = self._current_page_citation_button
        if button is not None:
            button.set_visible(anchor is None)
            button.set_sensitive(bool(self._current_page_citation_for_clipboard()))
            button.set_tooltip_text("Copy the displayed page citation and send it to Prose if available.")
        label = "Start range"
        description = (
            "Start a citation range here. Browse to the other end, then click the highlighted citation."
        )
        valid = False
        try:
            lower, upper = self._resolve_current_citation_range()
            result = format_page_citation_range_for_clipboard(lower, upper)
            if not result.valid:
                raise ValueError(result.message)
            valid = True
            if anchor is not None:
                label = f"Cite {result.citation[1:-2]}"
                count = upper.file_page - lower.file_page + 1
                description = (
                    f"{result.citation} · {count} {'page' if count == 1 else 'pages'}, inclusive. "
                    f"Anchored at {anchor.citation_label}. Click to cite."
                )
        except ValueError as exc:
            if anchor is not None:
                label = f"From {anchor.citation_label}…"
                description = f"{label} {exc} Browse to a valid endpoint or cancel the citation range."
            else:
                description = str(exc)
        button = self._citation_range_button
        if button is not None:
            visible_label = label
            if valid and anchor is not None and len(label) > 22:
                # Qualifiers can be arbitrarily long. Preserve both printed page
                # endpoints visibly instead of ellipsizing them out of the chip.
                # The full canonical citation remains in the accessible name and tooltip.
                family = lower.citation_prefix.rsplit(" ", 1)[-1]
                numbers = str(lower.transcript_page_number)
                if lower.file_page != upper.file_page:
                    numbers += f"–{upper.transcript_page_number}"
                visible_label = f"Cite {family} {numbers}"
            self._citation_range_label.set_label(visible_label)
            self._citation_range_label.set_width_chars(0)
            self._citation_range_label.set_ellipsize(
                Pango.EllipsizeMode.NONE if len(visible_label) <= 22 else Pango.EllipsizeMode.MIDDLE
            )
            button.set_sensitive(valid)
            button.set_tooltip_text(description)
            button.update_property(
                [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                [label, description],
            )
            if anchor is not None:
                button.remove_css_class("focus-subdued")
                button.add_css_class("focus-citation-range-active")
            else:
                button.remove_css_class("focus-citation-range-active")
                button.add_css_class("focus-subdued")
        button = self._citation_cancel_button
        if button is not None:
            # Only move focus when the focused control is about to disappear.
            if anchor is None and button.is_focus() and self._citation_range_button is not None:
                self._citation_range_button.grab_focus()
            button.set_visible(anchor is not None)

    def _prose_record_citations_action_available(self) -> bool:
        try:
            connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception:
            return False
        for object_path in PROSE_ACTION_OBJECT_PATHS:
            try:
                connection.call_sync(
                    PROSE_APPLICATION_ID,
                    object_path,
                    "org.gtk.Actions",
                    "Describe",
                    GLib.Variant("(s)", (PROSE_INSERT_RECORD_CITATIONS_ACTION,)),
                    GLib.VariantType.new("((bgav))"),
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                return True
            except Exception:
                continue
        return False

    def _send_text_to_prose_record_citations_action(self, text: str) -> bool:
        if not self._prose_record_citations_action_available():
            return False
        try:
            connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception:
            return False
        for object_path in PROSE_ACTION_OBJECT_PATHS:
            try:
                connection.call_sync(
                    PROSE_APPLICATION_ID,
                    object_path,
                    "org.gtk.Actions",
                    "Activate",
                    GLib.Variant(
                        "(sava{sv})",
                        (
                            PROSE_INSERT_RECORD_CITATIONS_ACTION,
                            [GLib.Variant("s", text)],
                            {},
                        ),
                    ),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                return True
            except Exception:
                continue
        return False

    def _insert_current_page_citation_in_prose_or_clipboard(self) -> bool:
        if self._current_page_number() is None:
            self._transient_toast("No current page citation to send.")
            return False
        citation = self._current_page_citation_for_clipboard()
        if not citation:
            self._transient_toast("No transcript citation available for current page.")
            return False
        return self._deliver_citation(citation)

    def _deliver_citation(self, citation: str) -> bool:
        # Independent routes, in this order. Dispatch is NOT a Writer insertion
        # acknowledgement; Prose owns its busy/no-document handling.
        try:
            copied = self._copy_text_to_clipboard(citation)
        except Exception:
            copied = False
        try:
            dispatched = self._send_text_to_prose_record_citations_action(citation)
        except Exception:
            dispatched = False
        if copied and dispatched:
            message = "Citation copied and sent to Prose."
        elif copied:
            message = "Citation copied."
        elif dispatched:
            message = "Sent to Prose; clipboard unavailable."
        else:
            message = "Citation not delivered: clipboard and Prose are unavailable."
        self._transient_toast(message)
        return bool(copied or dispatched)

    def _insert_page_citation_range_in_prose_or_clipboard(self) -> bool:
        # Revalidate at activation, never trust a previously rendered preview.
        try:
            lower, upper = self._resolve_current_citation_range()
            result = format_page_citation_range_for_clipboard(lower, upper)
            if not result.valid:
                raise ValueError(result.message)
        except ValueError as exc:
            self._transient_toast(str(exc))
            self._sync_citation_buttons()
            return False
        if self._page_citation_range_start is None:
            self._page_citation_range_start = lower
            self._sync_citation_buttons()
            return True
        if not self._deliver_citation(result.citation):
            return False
        self._clear_citation_extent()
        return True

    def _on_append_selection_citation_to_file_action(
        self,
        _action: Gio.SimpleAction,
        param: GLib.Variant | None,
    ) -> None:
        if param is None:
            return
        file_path = param.get_string()
        if not file_path:
            return
        selection = self._get_main_text_selection()
        if not selection:
            return
        if (
            not self.pages
            or self.current_index < 0
            or self.current_index >= len(self.pages)
        ):
            return

        path = Path(file_path)
        try:
            captured_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return

        updated_text = append_page_citation_to_selected_text(
            captured_text,
            selection,
            self.pages[self.current_index],
            self._transcript_page_index,
        )
        if updated_text == captured_text:
            return
        try:
            path.write_text(updated_text, encoding="utf-8")
        except OSError:
            return

    def _navigate_grep_match(self, direction: int, *, wrap: bool = False) -> bool:
        if direction == 0 or not self._grep_active or not self._grep_match_order:
            return False
        count = len(self._grep_match_order)
        current = next_grep_match_index(
            self._grep_current_match_index,
            count,
            direction,
            wrap=wrap,
        )
        if current is None:
            self._edge_flash()
            return True
        self._grep_current_match_index = current
        target_page, _hit_index = self._grep_match_order[current]
        if stale_split(getattr(self, '_split_guards', None), target_page):
            self._search_changed(self._grep_search_generation)
            self._load_current()
            return True
        if target_page in self.pages and (
            not self.pages
            or self.current_index < 0
            or self.current_index >= len(self.pages)
            or self.pages[self.current_index] != target_page
        ):
            self.current_index = self.pages.index(target_page)
            self._load_current(scroll_to_hit=True)
            return True
        self._update_grep_hit_navigation()
        self._scroll_to_current_grep_match()
        return True

    def _install_navigation_controllers(self) -> None:
        if not self.win:
            return
        def attach_scroll_controller(widget: Gtk.Widget | None) -> bool:
            if widget is None:
                return False
            controller = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
            controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            controller.connect("scroll", self._on_scroll)
            widget.add_controller(controller)
            return True

        attached = attach_scroll_controller(self.scroller)
        if not attached:
            attach_scroll_controller(self.win)

        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key)
        self.win.add_controller(key_ctrl)

    def _install_actions(self) -> None:
        choose_input = Gio.SimpleAction.new("choose_input", None)
        choose_input.connect("activate", self._on_choose_input_dir)
        self.add_action(choose_input)

        open_ai_settings = Gio.SimpleAction.new("open_ai_settings", None)
        open_ai_settings.connect("activate", self._on_open_ai_settings)
        self.add_action(open_ai_settings)

        view = "readable" if self._reading_mode else "original"
        self._reading_view_action = Gio.SimpleAction.new_stateful(
            "transcript-view", GLib.VariantType.new("s"), GLib.Variant("s", view))
        self._reading_view_action.connect("change-state", self._on_reading_mode_changed)
        self.add_action(self._reading_view_action)

        for action_name, source in {
            "show_minutes_summary": SUMMARY_SOURCE_MINUTES,
            "show_hearings_summary": SUMMARY_SOURCE_HEARING,
            "show_reports_summary": SUMMARY_SOURCE_REPORTS,
            "show_motions_summary": SUMMARY_SOURCE_MOTIONS,
        }.items():
            action = Gio.SimpleAction.new(action_name, None)
            action.connect(
                "activate",
                lambda _a, _p, source=source: self._open_case_tool_summary(source),
            )
            self.add_action(action)

        self._refresh_summary_actions_state()

        show_shortcuts = Gio.SimpleAction.new("show_shortcuts", None)
        show_shortcuts.connect("activate", self._on_show_shortcuts)
        self.add_action(show_shortcuts)

        show_dbus_commands = Gio.SimpleAction.new("show_dbus_commands", None)
        show_dbus_commands.connect("activate", self._on_show_dbus_commands)
        self.add_action(show_dbus_commands)

        show_transcript_breakdown = Gio.SimpleAction.new(
            "show_transcript_breakdown",
            None,
        )
        show_transcript_breakdown.connect(
            "activate",
            self._on_show_transcript_breakdown_action,
        )
        self.add_action(show_transcript_breakdown)
        self._show_transcript_breakdown_action = show_transcript_breakdown
        self._refresh_transcript_breakdown_action()

        print_images = Gio.SimpleAction.new("print_images", None)
        print_images.connect("activate", self._on_print_images_action)
        self.add_action(print_images)

        print_current_image = Gio.SimpleAction.new("print_current_image", None)
        print_current_image.connect("activate", self._on_print_current_image_action)
        self.add_action(print_current_image)

        show_image_action = Gio.SimpleAction.new_stateful(
            "toggle_show_image",
            None,
            GLib.Variant.new_boolean(self._show_image),
        )
        show_image_action.connect("activate", self._on_stateful_toggle_activate)
        show_image_action.connect("change-state", self._on_toggle_show_image)
        self.add_action(show_image_action)
        self._show_image_action = show_image_action

        focus_agent_question = Gio.SimpleAction.new("focus_agent_question", None)
        focus_agent_question.connect(
            "activate",
            lambda _a, _p: self._focus_agent_question_entry(),
        )
        self.add_action(focus_agent_question)

        submit_speech_agent_question = Gio.SimpleAction.new("submit_speech_agent_question", None)
        submit_speech_agent_question.connect(
            "activate",
            lambda _a, _p: self._submit_speech_agent_question(),
        )
        self.add_action(submit_speech_agent_question)

        focus_agent_followup = Gio.SimpleAction.new("focus_agent_followup", None)
        focus_agent_followup.connect(
            "activate",
            lambda _a, _p: self._focus_agent_followup_entry(),
        )
        self.add_action(focus_agent_followup)

        submit_speech_agent_followup = Gio.SimpleAction.new(
            "submit_speech_agent_followup", None
        )
        submit_speech_agent_followup.connect(
            "activate",
            lambda _a, _p: self._submit_speech_agent_followup(),
        )
        self.add_action(submit_speech_agent_followup)

        focus_page_number = Gio.SimpleAction.new("focus_page_number", None)
        focus_page_number.connect("activate", lambda _a, _p: self._focus_page_number_entry())
        self.add_action(focus_page_number)

        toggle_minute_order = Gio.SimpleAction.new("toggle_minute_order", None)
        toggle_minute_order.connect(
            "activate",
            lambda _a, _p: self._toggle_minute_order_view(),
        )
        self.add_action(toggle_minute_order)

        focus_grep = Gio.SimpleAction.new("focus_grep", None)
        focus_grep.connect("activate", lambda _a, _p: self._focus_grep_entry())
        self.add_action(focus_grep)

        find_text = Gio.SimpleAction.new("find_record_text", GLib.VariantType.new("s"))
        find_text.connect("activate", self._on_find_record_text)
        self.add_action(find_text)

        grep_next_hit = Gio.SimpleAction.new("grep_next_hit", None)
        grep_next_hit.connect("activate", lambda _a, _p: self._navigate_grep_match(1, wrap=True))
        self.add_action(grep_next_hit)

        grep_prev_hit = Gio.SimpleAction.new("grep_prev_hit", None)
        grep_prev_hit.connect("activate", lambda _a, _p: self._navigate_grep_match(-1, wrap=True))
        self.add_action(grep_prev_hit)

        insert_current_page_citation = Gio.SimpleAction.new(
            "insert_current_page_citation",
            None,
        )
        insert_current_page_citation.connect(
            "activate",
            lambda _a, _p: self._insert_current_page_citation_in_prose_or_clipboard(),
        )
        self.add_action(insert_current_page_citation)

        insert_page_citation_range = Gio.SimpleAction.new(
            "insert_page_citation_range",
            None,
        )
        insert_page_citation_range.connect(
            "activate",
            lambda _a, _p: self._insert_page_citation_range_in_prose_or_clipboard(),
        )
        self.add_action(insert_page_citation_range)

        append_selection_citation = Gio.SimpleAction.new(
            "append_selection_citation_to_file",
            GLib.VariantType.new("s"),
        )
        append_selection_citation.connect(
            "activate",
            self._on_append_selection_citation_to_file_action,
        )
        self.add_action(append_selection_citation)

        for name, cb in {
            "next": self._go_next,
            "prev": self._go_prev,
            "first": self._go_first,
            "last": self._go_last,
        }.items():
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", lambda a, p, cb=cb: cb())  # noqa: ARG005
            self.add_action(act)

        self.set_accels_for_action("app.prev", ["Up"])
        self.set_accels_for_action("app.next", ["Down"])
        self.set_accels_for_action("app.first", ["Home"])
        self.set_accels_for_action("app.last", ["End"])
        self.set_accels_for_action("app.toggle_show_image", ["<Primary>i"])
        self.set_accels_for_action("app.focus_grep", ["<Primary>f"])
        self.set_accels_for_action("app.grep_next_hit", ["<Primary>g"])
        self.set_accels_for_action("app.grep_prev_hit", ["<Primary><Shift>g"])
        self.set_accels_for_action(
            "app.insert_current_page_citation",
            ["<Primary><Alt><Shift>c"],
        )
        self.set_accels_for_action(
            "app.insert_page_citation_range",
            ["<Primary><Alt>c"],
        )
        self.set_accels_for_action("app.focus_agent_question", ["<Primary>q"])
        self.set_accels_for_action("app.focus_page_number", ["<Primary>e"])
        self.set_accels_for_action("app.print_current_image", ["<Primary>p"])
        self.set_accels_for_action("app.toggle_minute_order", ["<Primary><Shift>m"])
        self.set_accels_for_action("app.show_shortcuts", ["F1"])
        self._ensure_sidebar_visible()

    def _build_shortcuts_window(self) -> Gtk.ShortcutsWindow:
        if self._shortcuts_window:
            return self._shortcuts_window

        window = Gtk.ShortcutsWindow(
            transient_for=self.win,
            modal=False,
            hide_on_close=True,
            title=f"{APPLICATION_NAME} Keyboard Shortcuts",
        )
        window.set_default_size(760, 540)

        navigation_section = Gtk.ShortcutsSection(title="Keyboard Shortcuts")
        navigation_group = Gtk.ShortcutsGroup(title="Transcript")
        navigation_group.append(Gtk.ShortcutsShortcut(title="Previous page", accelerator="Up"))
        navigation_group.append(Gtk.ShortcutsShortcut(title="Next page", accelerator="Down"))
        navigation_group.append(Gtk.ShortcutsShortcut(title="First page", accelerator="Home"))
        navigation_group.append(Gtk.ShortcutsShortcut(title="Last page", accelerator="End"))
        navigation_group.append(
            Gtk.ShortcutsShortcut(title="Focus page number field", accelerator="<Primary>E")
        )
        navigation_group.append(
            Gtk.ShortcutsShortcut(title="Toggle image view", accelerator="<Primary>I")
        )
        navigation_group.append(
            Gtk.ShortcutsShortcut(
                title="Open or return from minute order",
                accelerator="<Primary><Shift>M",
            )
        )
        navigation_group.append(
            Gtk.ShortcutsShortcut(title="Print current page image", accelerator="<Primary>P")
        )
        navigation_section.append(navigation_group)

        search_group = Gtk.ShortcutsGroup(title="Grep")
        search_group.append(
            Gtk.ShortcutsShortcut(title="Focus grep search field", accelerator="<Primary>F")
        )
        search_group.append(
            Gtk.ShortcutsShortcut(title="Next grep result", accelerator="<Primary>G")
        )
        search_group.append(
            Gtk.ShortcutsShortcut(title="Previous grep result", accelerator="<Primary><Shift>G")
        )
        search_group.append(
            Gtk.ShortcutsShortcut(
                title="Insert current page citation",
                accelerator="<Primary><Alt><Shift>C",
            )
        )
        search_group.append(
            Gtk.ShortcutsShortcut(
                title="Set or insert citation range",
                accelerator="<Primary><Alt>C",
            )
        )
        navigation_section.append(search_group)

        tools_group = Gtk.ShortcutsGroup(title="AI Panel")
        tools_group.append(
            Gtk.ShortcutsShortcut(title="Focus Agent question box", accelerator="<Primary>Q")
        )
        navigation_section.append(tools_group)

        help_group = Gtk.ShortcutsGroup(title="Reference")
        help_group.append(Gtk.ShortcutsShortcut(title="Show keyboard shortcuts", accelerator="F1"))
        navigation_section.append(help_group)
        window.add_section(navigation_section)

        self._shortcuts_window = window
        return window

    def _on_show_shortcuts(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        window = self._build_shortcuts_window()
        if self.win:
            window.set_transient_for(self.win)
        window.present()

    def _on_show_dbus_commands(
        self,
        _action: Gio.SimpleAction,
        _param: GLib.Variant | None,
    ) -> None:
        if not self._commands_window:
            self._commands_window = FocusCommandsWindow(self)
            self._commands_window.connect("close-request", self._on_dbus_commands_closed)
        self._commands_window.present()

    def _on_dbus_commands_closed(self, _window: Gtk.Window) -> bool:
        self._commands_window = None
        return False

    def _on_print_images_action(
        self, _action: Gio.SimpleAction, _param: GLib.Variant | None
    ) -> None:
        if not self.pages:
            self._transient_toast("No pages available to print.")
            return
        window = self._ensure_image_print_window()
        if self._image_print_entry:
            if 0 <= self.current_index < len(self.pages):
                self._image_print_entry.set_text(f"{self.pages[self.current_index]:04d}")
            self._image_print_entry.grab_focus()
            self._image_print_entry.select_region(0, -1)
        window.present()

    def _on_print_current_image_action(
        self, _action: Gio.SimpleAction, _param: GLib.Variant | None
    ) -> None:
        self._print_current_image_page()

    def _ensure_image_print_window(self) -> Adw.ApplicationWindow:
        if self._image_print_window:
            return self._image_print_window

        window = Adw.ApplicationWindow(application=self, transient_for=self.win)
        window.set_title("Print Images")
        window.set_default_size(380, 170)
        window.set_resizable(False)
        window.connect("close-request", self._on_image_print_window_close_request)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.add_css_class("flat")
        toolbar.add_top_bar(header)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(18)
        root.set_margin_bottom(18)
        root.set_margin_start(18)
        root.set_margin_end(18)

        label = Gtk.Label(label="Pages to print")
        label.set_halign(Gtk.Align.START)
        root.append(label)

        entry = Gtk.Entry()
        entry.set_placeholder_text("12, 18-22, 30")
        entry.set_activates_default(True)
        entry.connect("activate", self._on_image_print_entry_activate)
        root.append(entry)

        button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        button_box.set_halign(Gtk.Align.END)

        cancel_button = Gtk.Button(label="Cancel")
        cancel_button.add_css_class("flat")
        cancel_button.connect("clicked", self._on_image_print_cancel_clicked)
        button_box.append(cancel_button)

        print_button = Gtk.Button(label="Print")
        print_button.add_css_class("flat")
        print_button.add_css_class("suggested-action")
        print_button.connect("clicked", self._on_image_print_clicked)
        button_box.append(print_button)
        root.append(button_box)

        toolbar.set_content(root)
        window.set_content(toolbar)
        window.set_default_widget(print_button)

        self._image_print_window = window
        self._image_print_entry = entry
        return window

    def _on_image_print_window_close_request(self, window: Adw.ApplicationWindow) -> bool:
        window.set_visible(False)
        return True

    def _on_image_print_cancel_clicked(self, _button: Gtk.Button) -> None:
        if self._image_print_window:
            self._image_print_window.set_visible(False)

    def _on_image_print_entry_activate(self, _entry: Gtk.Entry) -> None:
        self._start_image_print()

    def _on_image_print_clicked(self, _button: Gtk.Button) -> None:
        self._start_image_print()

    def _parse_image_page_selection(self, raw: str) -> list[int] | None:
        return parse_image_page_selection(raw)

    def _collect_printable_image_pages(
        self, requested_pages: list[int]
    ) -> tuple[list[int], int, int]:
        available_pages = set(self.pages)
        printable_pages: list[int] = []
        missing_pages = 0
        missing_images = 0
        for page in requested_pages:
            if page not in available_pages:
                missing_pages += 1
                continue
            image_path = self._image_path_for_page(page)
            if not image_path.exists():
                missing_images += 1
                continue
            printable_pages.append(page)
        return printable_pages, missing_pages, missing_images

    def _start_image_print(self) -> None:
        if not self._image_print_entry:
            return
        requested_pages = self._parse_image_page_selection(self._image_print_entry.get_text())
        if requested_pages is None:
            self._transient_toast(
                "Enter pages like 12, 18-22, 30.",
                window=self._image_print_window,
            )
            return

        printable_pages, missing_pages, missing_images = self._collect_printable_image_pages(
            requested_pages
        )
        if not printable_pages:
            self._transient_toast(
                "No printable images found for that selection.",
                window=self._image_print_window,
            )
            return
        skipped_parts: list[str] = []
        if missing_pages:
            skipped_parts.append(f"{missing_pages} unavailable page(s)")
        if missing_images:
            skipped_parts.append(f"{missing_images} missing image(s)")
        skipped_message = "Skipped " + " and ".join(skipped_parts) + "." if skipped_parts else ""
        self._run_image_print_operation(
            printable_pages,
            Gtk.PrintOperationAction.PRINT_DIALOG,
            skipped_message=skipped_message,
        )

    def _print_current_image_page(self) -> None:
        if not self.pages:
            self._transient_toast("No pages available to print.")
            return
        if self.current_index < 0 or self.current_index >= len(self.pages):
            self._transient_toast("No current page available to print.")
            return
        page = self.pages[self.current_index]
        printable_pages, _missing_pages, missing_images = self._collect_printable_image_pages([page])
        if not printable_pages:
            if missing_images:
                self._transient_toast(f"No image found for page {page:04d}.")
            else:
                self._transient_toast("No printable image found for the current page.")
            return
        self._run_image_print_operation(printable_pages, Gtk.PrintOperationAction.PRINT)

    def _run_image_print_operation(
        self,
        printable_pages: list[int],
        action: Gtk.PrintOperationAction,
        *,
        skipped_message: str = "",
    ) -> None:
        self._image_print_pages = printable_pages
        operation = Gtk.PrintOperation()
        operation.set_use_full_page(True)
        operation.set_job_name(self._build_image_print_job_name(printable_pages))
        operation.connect("begin-print", self._on_image_print_begin_print)
        operation.connect("draw-page", self._on_image_print_draw_page)
        if self._image_print_window:
            self._image_print_window.set_visible(False)
        if skipped_message:
            self._transient_toast(skipped_message)
        try:
            operation.run(action, self.win)
        except GLib.Error as exc:
            self._transient_toast(f"Print failed: {exc.message}")

    def _build_image_print_job_name(self, pages: list[int]) -> str:
        if not pages:
            return "Focus image pages"
        if len(pages) == 1:
            return f"Focus image page {pages[0]:04d}"
        contiguous = pages == list(range(min(pages), max(pages) + 1))
        if contiguous:
            return f"Focus image pages {pages[0]:04d}-{pages[-1]:04d}"
        if len(pages) <= 4:
            page_label = ", ".join(f"{page:04d}" for page in pages)
        else:
            page_label = f"{pages[0]:04d}-{pages[-1]:04d}"
        return f"Focus image pages {page_label}"

    def _on_image_print_begin_print(
        self, operation: Gtk.PrintOperation, _context: Gtk.PrintContext
    ) -> None:
        operation.set_n_pages(len(self._image_print_pages))

    def _on_image_print_draw_page(
        self, _operation: Gtk.PrintOperation, context: Gtk.PrintContext, page_num: int
    ) -> None:
        if page_num < 0 or page_num >= len(self._image_print_pages):
            return
        page = self._image_print_pages[page_num]
        image_path = self._image_path_for_page(page)
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(image_path))
        except GLib.Error:
            return

        dpi_x = context.get_dpi_x()
        dpi_y = context.get_dpi_y()
        margin_left = DEFAULT_PRINT_MARGIN_IN * dpi_x
        margin_right = DEFAULT_PRINT_MARGIN_IN * dpi_x
        margin_top = DEFAULT_PRINT_MARGIN_IN * dpi_y
        margin_bottom = DEFAULT_PRINT_MARGIN_IN * dpi_y
        content_width = max(1.0, context.get_width() - margin_left - margin_right)
        content_height = max(1.0, context.get_height() - margin_top - margin_bottom)

        image_width = max(1, pixbuf.get_width())
        image_height = max(1, pixbuf.get_height())
        scale = min(content_width / image_width, content_height / image_height)
        scaled_width = image_width * scale
        scaled_height = image_height * scale
        x = margin_left + (content_width - scaled_width) / 2
        y = margin_top + (content_height - scaled_height) / 2

        cr = context.get_cairo_context()
        cr.save()
        cr.translate(x, y)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0, 0)
        cr.paint()
        cr.restore()

    def _on_choose_input_dir(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if not self.win or self._input_dir_dialog is not None:
            return
        dialog = Gtk.FileDialog()
        self._input_dir_dialog = dialog
        dialog.set_title("Open Case Folder")
        dialog.set_modal(True)
        if self.input_dir.exists():
            try:
                dialog.set_initial_folder(Gio.File.new_for_path(str(self.input_dir)))
            except (TypeError, AttributeError):
                pass
        try:
            dialog.select_folder(self.win, None, self._on_input_dir_dialog_response)
        except GLib.Error as exc:
            self._input_dir_dialog = None
            self._transient_toast(f"Directory selection failed: {exc.message}")

    def _on_input_dir_dialog_response(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        if self._input_dir_dialog is not dialog:
            return
        self._input_dir_dialog = None
        try:
            file = dialog.select_folder_finish(result)
        except GLib.Error as exc:
            if not exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                self._transient_toast(f"Directory selection failed: {exc.message}")
            return
        if file is None or file.get_path() is None:
            self._transient_toast("Choose a local record folder; nonlocal locations are unsupported.")
            return
        self._apply_input_dir(Path(file.get_path()))

    def _on_open_ai_settings(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        try:
            window = self._ensure_ai_settings_window()
        except Exception as exc:  # noqa: BLE001
            self._transient_toast(f"Settings unavailable: {exc}")
            return
        if window:
            window.present()

    def _ensure_ai_settings_window(self) -> "AiSettingsWindow" | None:
        if self._ai_settings_window:
            return self._ai_settings_window
        window = AiSettingsWindow(self)
        window.connect_after("close-request", self._on_ai_settings_window_close_request)
        self._ai_settings_window = window
        return window

    def _on_ai_settings_window_close_request(self, window: "AiSettingsWindow") -> bool:
        if self._ai_settings_window is window:
            self._ai_settings_window = None
        return False

    def app_update_blocked(self) -> str | None:
        if getattr(self, '_case_visual', None) and self._case_visual.running:
            return 'Finish making the visual before restarting.'
        if self._agent_terminal_active or self._agent_terminal_pid is not None or self._skill_launch_token is not None:
            return "Finish the Agent session before restarting."
        if self._skill_would_discard_answer() or self._agent_followup_draft or any(
            entry is not None and entry.get_text() for entry in (self._agent_question_entry, self._agent_followup_entry)
        ):
            return "Save your answer and finish any question or follow-up draft before restarting."
        if (self._answer_pdf_request or self._answer_pdf_deletions or self._save_answer_in_flight
                or self._grep_search_thread):
            return "Finish the current search, export, or saved-answer work before restarting."
        if any(window not in (self.win, self._ai_settings_window) and window.get_visible() for window in self.get_windows()):
            return "Close other Focus windows before restarting."
        return None

    def _on_main_window_close_request(self, _window: Adw.ApplicationWindow) -> bool:
        if close_settings_before_parent(self):
            return True
        self._reset_record_margins()
        if hasattr(self, '_answer_badges'):
            self._answer_badges.reset()
        if getattr(self, '_case_visual', None):
            self._case_visual.reset()
        self._cancel_answer_pdf_request()
        self._clear_citation_extent()
        self._minute_order_return = None
        self._cancel_record_viewport_restore()
        self._stop_grep_search_if_running()
        self._stop_agent_terminal()
        self._stop_agent_answer_polling()
        self._cleanup_agent_answer_artifact()
        self._stop_ai_panel_resize_tracking()
        self._cancel_pending_summary_scroll_restore()
        self._cancel_agent_answer_position_restore()
        if self._image_print_window:
            self._image_print_window.destroy()
            self._image_print_window = None
        if self._transcript_breakdown_window:
            self._transcript_breakdown_window.destroy()
            self._transcript_breakdown_window = None
            self._transcript_breakdown_buffer = None
        return False

    def on_research_settings_changed(self) -> None:
        if getattr(self, '_case_visual', None):
            self._case_visual.refresh(self._record_layout.root, full=False)
        self._cancel_skill_launch()
        if self._research_skills_picker is not None:
            try:
                preferences, _ = read_preferences()
            except (OSError, ValueError):
                # The Settings row reports the read error without overwriting it.
                preferences = SkillPreferences()
            self._research_skills_picker.reset()
            self._research_skills_picker.set_folder(preferences.folder)

    def on_ai_settings_saved(self, settings: AiSettings) -> None:
        self._ai_settings = settings
        self._ensure_summary_search_tags()
        self._refresh_ai_quote_colors()
        self._ensure_highlight_tag()
        self._set_transcript_view(settings.transcript_view)

    def _apply_input_dir(self, path: Path, *, persist: bool = True) -> None:
        target = path.expanduser()
        resolved = target.resolve(strict=False)
        if not resolved.exists() or not resolved.is_dir():
            self._transient_toast(f"Directory not found: {resolved}")
            return
        normalized = _normalize_input_dir(resolved)
        if not normalized.exists() or not normalized.is_dir():
            self._transient_toast(f"Directory not found: {normalized}")
            return
        self._stop_grep_search_if_running()
        self._set_show_image(False, silent=True)
        self._close_transcript_breakdown_window()
        self._reset_view_states()
        self.input_dir = normalized
        self._record_layout = _resolve_record_layout(self.input_dir)
        self._case_name = _read_case_name(self._record_layout.root)
        if self._saved_answers_popover is not None:
            self._saved_answers_popover.set_case_label(self._case_name or "This case")
            self._saved_answers_popover.show_listing(SavedAnswerListing())
        # Warm the listing so the Saved Answers split button's primary action
        # can resume an answer before the popover is ever opened.
        self._reload_saved_answers()
        if persist:
            save_input_dir_to_config(normalized)
        if not self.text_dir.exists():
            self._transient_toast(f"Text pages directory not found: {self.text_dir}")
        self._grep_phrase_raw = None
        self._scan_pages()
        self._refresh_transcript_breakdown_action()
        self._load_toc_from_disk_async()
        if self.pages:
            self.current_index = 0
            self._load_current()
            self._persist_active_view_state()
        else:
            self._update_header()
            self._set_window_title("No pages found")
            self._set_text(self._empty_record_message())

    def _on_scroll(self, ctrl: Gtk.EventControllerScroll, dx: float, dy: float) -> bool:
        state = ctrl.get_current_event_state()
        if state & Gdk.ModifierType.CONTROL_MASK:
            if dy > 0:
                self._go_next()
            elif dy < 0:
                self._go_prev()
            return True
        return False

    def _on_key(self, _ctrl: Gtk.EventControllerKey, keyval: int, keycode: int, state: int) -> bool:  # noqa: ARG002
        key = Gdk.keyval_name(keyval)
        if key in ("g", "G") and (state & Gdk.ModifierType.CONTROL_MASK):
            direction = -1 if (state & Gdk.ModifierType.SHIFT_MASK) else 1
            if self._navigate_grep_match(direction, wrap=True):
                return True
        if key == "Up":
            self._go_prev(); return True
        if key == "Down":
            self._go_next(); return True
        if key == "Home":
            self._go_first(); return True
        if key == "End":
            self._go_last(); return True
        if key in ("e", "E") and (state & Gdk.ModifierType.CONTROL_MASK):
            self._focus_page_number_entry(); return True
        if key == "f" and (state & Gdk.ModifierType.CONTROL_MASK):
            self._focus_grep_entry(); return True
        if key in ("p", "P") and (state & Gdk.ModifierType.CONTROL_MASK):
            self._print_current_image_page(); return True
        return False

    def _on_page_back_one_clicked(self, _button: Gtk.Button) -> None:
        self._go_prev()

    def _on_page_forward_one_clicked(self, _button: Gtk.Button) -> None:
        self._go_next()

    def _on_minute_order_clicked(self, _button: Gtk.Button) -> None:
        self._toggle_minute_order_view()

    def _read_exact_record_page(self, page: int) -> tuple[int, str] | None:
        index = bisect.bisect_left(self.pages, page)
        path = self.page_to_path.get(page)
        if index >= len(self.pages) or self.pages[index] != page or path is None:
            return None
        try:
            if path.is_file():
                return index, path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        return None

    def _toggle_minute_order_view(self) -> None:
        point = self._minute_order_return
        if point is not None:
            self._minute_order_return = None
            destination = self._read_exact_record_page(point.file_page)
            if destination is None:
                self._refresh_minute_order_controls()
                self._transient_toast("Cannot return: the hearing page is no longer available.")
                return
        else:
            if not self.pages:
                return
            label = self._current_transcript_page_label()
            target = self._current_minute_order_boundary()
            if label is None or target is None:
                self._transient_toast("No matching minute order for this page.")
                return
            destination = self._read_exact_record_page(target.start_page)
            if destination is None:
                self._transient_toast("Minute-order text is unavailable.")
                return
            source = self._page_cache.get(label.file_page)
            anchor = (self._capture_record_viewport(label.file_page, source)
                      if self._reading_snapshot is not None and source is not None else None)
            self._minute_order_return = _HearingReturnPoint(label.file_page, label.citation_label, anchor)

        index, content = destination
        self._set_show_image(False, silent=True)
        self.current_index = index
        self._load_current(verified_text=content)
        if point is not None:
            self._restore_record_viewport(point.file_page, point.viewport)

    def _on_page_number_activate(self, entry: Gtk.Entry) -> None:
        if not self.pages:
            return
        target = entry.get_text().strip()
        if not target:
            self._update_page_nav_buttons()
            return
        query = parse_transcript_page_jump_query(target)
        if query is None:
            self._transient_toast("Enter a page, citation page, or file page.")
            self._update_page_nav_buttons()
            return
        self._show_page_from_query(query)
        self._update_page_nav_buttons()

    def _show_page_from_query(self, query: TranscriptPageJumpQuery) -> None:
        if query.kind == "file":
            self._show_page_from_link(str(query.page_number))
            return
        if query.kind == "citation":
            matches = self._transcript_page_index.by_citation_key.get(
                _citation_key(query.citation_prefix, query.page_number),
                (),
            )
            if not matches:
                self._transient_toast(
                    f"{query.citation_prefix} {query.page_number} not available"
                )
                return
            self._show_or_choose_transcript_page(matches)
            return

        matches = self._transcript_page_index.by_transcript_number.get(query.page_number, ())
        if matches:
            self._show_or_choose_transcript_page(matches)
            return
        self._show_page_from_link(str(query.page_number))

    def _show_or_choose_transcript_page(
        self,
        matches: Sequence[TranscriptPageLabel],
    ) -> None:
        if not matches:
            return
        if len(matches) == 1:
            self._show_transcript_page_label(matches[0])
            return
        self._show_transcript_page_chooser(matches)

    def _show_transcript_page_label(self, label: TranscriptPageLabel) -> None:
        self._show_page_from_link(str(label.file_page))

    def _show_transcript_page_chooser(
        self,
        matches: Sequence[TranscriptPageLabel],
    ) -> None:
        if not self._page_number_entry:
            return
        if self._page_jump_popover:
            self._page_jump_popover.popdown()
            self._page_jump_popover = None

        popover = Gtk.Popover()
        popover.set_parent(self._page_number_entry)
        popover.set_autohide(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        heading = Gtk.Label(label="Choose citation page")
        heading.add_css_class("dim-label")
        heading.set_xalign(0.0)
        heading.set_margin_bottom(2)
        box.append(heading)

        for label in matches:
            button_label = format_transcript_page_choice_label(label)
            button = Gtk.Button(label=button_label)
            button.add_css_class("flat")
            button.add_css_class("no-bold")
            button.set_halign(Gtk.Align.FILL)
            if label.series_description:
                button.set_tooltip_text(label.series_description)
            button.connect("clicked", self._on_transcript_page_choice_clicked, label, popover)
            box.append(button)

        popover.set_child(box)
        self._page_jump_popover = popover
        popover.popup()

    def _on_transcript_page_choice_clicked(
        self,
        _button: Gtk.Button,
        label: TranscriptPageLabel,
        popover: Gtk.Popover,
    ) -> None:
        popover.popdown()
        if self._page_jump_popover is popover:
            self._page_jump_popover = None
        self._show_transcript_page_label(label)
        self._update_page_nav_buttons()

    def _on_right_scroll_zone_clicked(self, _button: Gtk.Button) -> None:
        self._go_next()

    def _on_right_scroll_zone_right_pressed(
        self, gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self._go_prev()

    def _on_right_scroll_zone_scroll(
        self, _ctrl: Gtk.EventControllerScroll, _dx: float, dy: float
    ) -> bool:
        if dy > 0:
            self._go_next()
            return True
        if dy < 0:
            self._go_prev()
            return True
        return False

    def _focus_grep_entry(self) -> None:
        if self._grep_entry:
            self._grep_entry.grab_focus()
            self._grep_entry.select_region(0, -1)

    def _focus_page_number_entry(self) -> None:
        if not self._page_number_entry or not self.pages:
            return
        if 0 <= self.current_index < len(self.pages):
            self._page_number_entry.set_text(self._current_page_entry_text())
        self._page_number_entry.grab_focus()
        self._page_number_entry.select_region(0, -1)

    def _set_grep_entry_text(self, text: str) -> None:
        if not self._grep_entry:
            return
        self._grep_entry_sync_guard = True
        try:
            self._grep_entry.set_text(text)
        finally:
            self._grep_entry_sync_guard = False

    def _clear_grep_for_search_entry(self) -> None:
        self._grep_phrase_raw = None
        self._clear_grep_state()
        self._load_current()

    def _on_grep_entry_activate(self, entry: Gtk.SearchEntry) -> None:
        phrase = entry.get_text()
        self._apply_grep(phrase)

    def _on_grep_search_changed(self, entry: Gtk.SearchEntry) -> None:
        if self._grep_entry_sync_guard:
            return
        # Editing a draft is not a new search. Only an explicit clear or
        # submitting the replacement should retire the previous results.
        if entry.get_text().strip():
            return
        if not self._grep_phrase_raw and not self._grep_active and not self._grep_search_thread:
            return
        self._clear_grep_for_search_entry()

    def _on_grep_stop_search(self, _entry: Gtk.SearchEntry) -> None:
        self._set_grep_entry_text("")
        self._clear_grep_for_search_entry()
        if self.textview:
            self.textview.grab_focus()

    def _on_search_selection_changed(self, *_args: object) -> None:
        self._refresh_search_highlighted_button()

    def _visible_search_selection(self) -> str:
        if not self._show_image:
            selection = self._get_main_text_selection()
            if selection:
                return selection
        if (
            self._ai_panel_revealer
            and self._ai_panel_revealer.get_reveal_child()
        ):
            return self._get_ai_panel_selection()
        return ""

    def _refresh_search_highlighted_button(self) -> None:
        if not self._grep_highlighted_button:
            return
        self._grep_highlighted_button.set_visible(
            bool(self._visible_search_selection())
        )

    def _on_find_record_text(self, _action: Gio.SimpleAction, value: GLib.Variant) -> None:
        phrase = " ".join(value.get_string().split())
        if not phrase or not self.win or not self.pages:
            return
        self._set_grep_entry_text(phrase)
        self._apply_grep(phrase)
        self.win.present()

    def _on_grep_search_highlighted_clicked(self, _button: Gtk.Button) -> None:
        phrase = self._visible_search_selection()
        if not phrase:
            self._transient_toast("Highlight text in the transcript or case tools to search.")
            return
        self._set_grep_entry_text(phrase)
        self._apply_grep(phrase)

    def _get_main_text_selection(self) -> str:
        if not self.textview:
            return ""
        return self._get_buffer_selection(self.textview.get_buffer())

    def _get_ai_panel_selection(self) -> str:
        if self._ai_active_view == AI_VIEW_AGENT_QA:
            return self._get_agent_panel_selection()
        buffer = None
        if self._ai_active_view == AI_VIEW_FILE:
            buffer = self._summary_buffer
        else:
            state = self._ai_outputs.get(self._ai_active_view)
            if state:
                buffer = state.buffer
        return self._get_buffer_selection(buffer)

    def _get_agent_panel_selection(self) -> str:
        if (
            self._agent_subview_name == AGENT_SUBVIEW_SESSION
            and Vte is not None
            and self._agent_terminal is not None
        ):
            try:
                selected = self._agent_terminal.get_text_selected(Vte.Format.TEXT)
            except Exception:
                selected = None
            return (selected or "").strip()
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        if state:
            cell = getattr(state.view, '_selected_table_cell', None)
            if cell is not None:
                return self._get_buffer_selection(cell)
        return self._get_buffer_selection(state.buffer if state else None)

    def _get_buffer_selection(self, buffer: Gtk.TextBuffer | None) -> str:
        if not buffer:
            return ""
        selection = buffer.get_selection_bounds()
        if not selection:
            return ""
        if len(selection) == 3:
            has_selection, start_iter, end_iter = selection
            if not has_selection:
                return ""
        else:
            start_iter, end_iter = selection
        text = buffer.get_text(start_iter, end_iter, True)
        return text.strip()

    def _go_by(self, delta: int) -> None:
        if not self.pages:
            return
        new_index = self.current_index + delta
        new_index = max(0, min(len(self.pages) - 1, new_index))
        if new_index != self.current_index:
            self.current_index = new_index
            self._load_current()
        else:
            self._edge_flash()

    def _go_prev(self) -> None:
        self._go_by(-1)

    def _go_next(self) -> None:
        self._go_by(1)

    def _go_prev_ten(self) -> None:
        self._go_by(-10)

    def _go_next_ten(self) -> None:
        self._go_by(10)

    def _go_first(self) -> None:
        if not self.pages:
            return
        self.current_index = 0
        self._load_current()

    def _go_last(self) -> None:
        if not self.pages:
            return
        self.current_index = len(self.pages) - 1
        self._load_current()

    def _ensure_ai_panel_visible(self) -> None:
        """Keep the always-on case-tools panel revealed and correctly sized."""
        if self._ai_panel_revealer:
            self._ai_panel_revealer.set_reveal_child(True)
            self._update_embedded_ai_panel_height(force=True)
        self._refresh_search_highlighted_button()

    def _summary_availability(self, source: str):
        if not hasattr(self, "_summary_availability_cache"):
            self._summary_availability_cache = {}
        return discover_summary(self.input_dir, source, _find_manifest_near_path(self.input_dir),
                                *FAMILIES[source], cache=self._summary_availability_cache)

    def _refresh_summary_availability(self) -> None:
        for source, button in self._summary_source_buttons.items():
            result = self._summary_availability(source)
            button.set_visible(result.available)
            parent = button.get_parent()
            if isinstance(parent, Gtk.FlowBoxChild):
                parent.set_visible(result.available)
        if (self._ai_active_view == AI_VIEW_FILE and self._summary_loaded_path is not None
                and self._summary_active_source in self._summary_source_buttons):
            result = self._summary_availability(self._summary_active_source)
            if not result.available:
                self._set_ai_view(AI_VIEW_AGENT_QA)
            elif result.path and result.path.resolve() != self._summary_loaded_path:
                self._load_summary_from_path(result.path, source=self._summary_active_source, show_toast=False)

    def _build_case_overview_view(self) -> Gtk.Box:
        text_view = Gtk.TextView(editable=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        text_view.add_css_class("ai-output-view")
        text_view.set_cursor_visible(False)
        text_view.set_top_margin(6)
        text_view.set_bottom_margin(6)
        text_view.set_left_margin(6)
        text_view.set_right_margin(6)
        self._set_accessible_label(text_view, "Case Overview text")
        self._overview_buffer = text_view.get_buffer()

        scroller = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(text_view)
        self._overview_scroller = scroller
        self._ai_output_scrollers.append(scroller)
        # Size the scroller, not the stack page: the page stays visible even
        # when the shared panel sizing code collapses the inactive scroller.
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        page.append(self._case_visual.notice)
        page.append(self._case_visual.scroller)
        page.append(scroller)
        return page

    def _set_case_overview_markdown(self, markdown: str) -> None:
        if markdown == self._overview_markdown:
            return
        self._overview_markdown = markdown
        if self._overview_buffer is not None:
            # Hide only RecordPrep's standard notice in the reader, not in Q&A inputs.
            notice = ("> Orientation aid only. Verify every factual claim against mapped source "
                      "pages before relying on or citing it.")
            display = re.sub(rf"(?m)^{re.escape(notice)}[ \t]*(?:\n\n?|$)", "", markdown, count=1)
            text, spans, _mapping = _render_markdown_text(display)
            self._overview_buffer.set_text(text)
            self._apply_markdown_spans(self._overview_buffer, spans)
        if self._overview_scroller is not None:
            adjustment = self._overview_scroller.get_vadjustment()
            adjustment.set_value(adjustment.get_lower())
        if self._ai_active_view == AI_VIEW_CASE_OVERVIEW:
            self._queue_embedded_ai_panel_height_update(after_render=True)

    def _refresh_case_overview(self, *, full=True) -> bool:
        button = self._ai_view_buttons.get(AI_VIEW_CASE_OVERVIEW)
        if button is None:
            return False
        payload = overview_payload(self._record_layout.root)
        available = payload["available"]
        markdown = overview_display_markdown(payload["content"]) if available else ""
        self._set_case_overview_markdown(markdown)
        if self._case_visual:
            self._case_visual.refresh(self._record_layout.root, full=full)
            available = self._case_visual.available
        self._show_overview_button(available)
        return available

    def _show_overview_button(self, available: bool) -> None:
        button = self._ai_view_buttons[AI_VIEW_CASE_OVERVIEW]
        button.set_visible(available)
        parent = button.get_parent()
        if isinstance(parent, Gtk.FlowBoxChild):
            parent.set_visible(available)
        if not available and self._ai_active_view == AI_VIEW_CASE_OVERVIEW:
            self._set_ai_view(AI_VIEW_AGENT_QA)

    def _on_window_active_changed(self, window, _param) -> None:
        if window.is_active():
            self._refresh_case_overview(full=self._ai_active_view == AI_VIEW_CASE_OVERVIEW)
            self._refresh_summary_availability()

    def _open_case_tool_summary(self, source: str) -> None:
        result = self._summary_availability(source)
        self._refresh_summary_availability()
        if not result.available:
            label = {SUMMARY_SOURCE_HEARING: "Hearing", SUMMARY_SOURCE_REPORTS: "Report",
                     SUMMARY_SOURCE_MOTIONS: "Motion", SUMMARY_SOURCE_MINUTES: "Minute-order"}.get(source, source)
            self._ai_transient_toast(f"{label} summary unavailable ({result.status}).")
            return
        self._ensure_ai_panel_visible()
        self._load_summary_from_path(result.path, source=source)

    def _case_tool_description(self, view_name: str | None = None) -> str:
        target = view_name or self._ai_active_view
        if target == AI_VIEW_FILE:
            return SUMMARY_SOURCE_DESCRIPTIONS.get(
                self._summary_active_source,
                "Browse prepared case summaries; verify material points in the record.",
            )
        return CASE_TOOL_DESCRIPTIONS.get(
            target,
            "Choose a record tool.",
        )

    def _refresh_case_tools_status(self, *, preserve_busy: bool = True) -> None:
        if (
            preserve_busy
            and self._ai_spinner is not None
            and self._ai_spinner.get_spinning()
        ):
            return
        self._update_ai_status("", spinning=False)

    def _set_ai_view(self, view_name: str) -> None:
        target = view_name
        if target not in self._ai_outputs and target not in (AI_VIEW_FILE, AI_VIEW_CASE_OVERVIEW):
            target = AI_VIEW_AGENT_QA
        previous = self._ai_active_view
        if previous == AI_VIEW_AGENT_QA and target != AI_VIEW_AGENT_QA:
            if hasattr(self, '_answer_badges'):
                self._answer_badges.navigation += 1
            # Capture before the answer scroller is collapsed.
            self._cancel_answer_pdf_request()
            self._capture_agent_answer_position()
        if previous == AI_VIEW_FILE and target != AI_VIEW_FILE:
            # Capture before the outgoing summary scroller is collapsed.
            self._capture_summary_scroll_position()
            self._cancel_pending_summary_scroll_restore()
        elif previous != AI_VIEW_FILE and target == AI_VIEW_FILE:
            state = self._current_view_state()
            if (
                state.summary_loaded_path == self._summary_loaded_path
                and state.summary_scroll_fraction is not None
            ):
                self._prepare_summary_scroll_restore(state.summary_scroll_fraction)
        self._ai_active_view = target
        self._current_view_state().ai_active_view = target
        if target == AI_VIEW_FILE and not self._auto_loading_summary:
            self._ensure_summary_for_active_view()
        if self._ai_view_stack and self._ai_view_stack.get_visible_child_name() != target:
            self._ai_view_stack.set_visible_child_name(target)
        if (
            self._ai_controls_stack
            and self._ai_controls_stack.get_child_by_name(target) is not None
            and self._ai_controls_stack.get_visible_child_name() != target
        ):
            self._ai_controls_stack.set_visible_child_name(target)
        if target == AI_VIEW_CASE_OVERVIEW and self._case_visual:
            self._case_visual.update()
        self._sync_ai_view_toggles(target)
        self._refresh_case_tools_status()
        if self._ai_panel_revealer and self._ai_panel_revealer.get_reveal_child():
            self._update_embedded_ai_panel_height(force=True)
        if target == AI_VIEW_FILE:
            self._restore_summary_scroll_position(self._summary_loaded_path)
            self._update_summary_progress_label()
        elif target == AI_VIEW_AGENT_QA:
            self._restore_agent_answer_position_if_current()
        self._refresh_answer_pdf_button()
        self._sync_sidebar_active_page()
        self._refresh_search_highlighted_button()

    def _cached_summary_is_ineligible(self) -> bool:
        """Whether the currently cached summary is a digest, not a final."""
        path = self._summary_loaded_path
        if path is not None and not _is_eligible_summary_file(path):
            return True
        if path is not None and not inspect_summary(
                path, getattr(self, "_summary_active_source", None) or Focus._infer_summary_source(self, path),
                case_name=_read_case_name(self.input_dir) or "").available:
            return True
        return bool(self._summary_raw) and (
            RECORDPREP_DIGEST_MARKER in self._summary_raw
        )

    def _discard_ineligible_cached_summary(self) -> bool:
        """Drop a cached digest selection so the intended kind resolves again.

        Returns True when a cached digest selection was discarded, including
        when its text was already loaded. Never loads anything itself, so it
        cannot recurse or restore the rejected path a second time.
        """
        if not self._cached_summary_is_ineligible():
            return False
        state = self._current_view_state()
        self._summary_loaded_path = None
        state.summary_loaded_path = None
        state.summary_scroll_fraction = None
        state.summary_current_page = None
        state.summary_edition_sha256 = None
        self._summary_edition = None
        self._set_summary_text("", switch_view=False)
        return True

    def _ensure_summary_for_active_view(self) -> None:
        state = self._current_view_state()
        if (
            state.summary_loaded_path
            and self._summary_loaded_path
            and state.summary_loaded_path == self._summary_loaded_path
            and self._summary_has_text()
        ):
            if self._cached_summary_is_ineligible():
                # Discard the cached digest selection and resolve the
                # intended summary kind again, even though text is loaded.
                self._discard_ineligible_cached_summary()
                self._auto_load_summary_file(
                    preferred_source=state.summary_active_source
                )
                return
            else:
                self._set_summary_active_source(state.summary_active_source)
                return
        elif (
            state.summary_loaded_path
            and state.summary_loaded_path.exists()
            and not _is_eligible_summary_file(state.summary_loaded_path)
        ):
            # A restored view-state path pointing at a digest is discarded
            # rather than repeatedly restored.
            state.summary_loaded_path = None
        elif state.summary_loaded_path and state.summary_loaded_path.exists():
            self._load_summary_from_path(
                state.summary_loaded_path,
                allow_auto=True,
                source=state.summary_active_source,
                show_toast=False,
            )
            return
        self._auto_load_summary_file()

    def _sync_ai_view_toggles(self, target: str) -> None:
        if not self._ai_view_buttons and not self._summary_source_buttons:
            return
        self._ai_view_toggle_guard = True
        try:
            for view_name, button in self._ai_view_buttons.items():
                active = view_name == target
                button.set_active(active)
                if active:
                    button.add_css_class("focus-ai-view-active")
                else:
                    button.remove_css_class("focus-ai-view-active")
            for source, button in self._summary_source_buttons.items():
                active = target == AI_VIEW_FILE and source == self._summary_active_source
                button.set_active(active)
                if active:
                    button.add_css_class("focus-ai-view-active")
                else:
                    button.remove_css_class("focus-ai-view-active")
        finally:
            self._ai_view_toggle_guard = False

    def _on_ai_view_changed(self, stack: Adw.ViewStack, _pspec: GObject.ParamSpec) -> None:
        name = stack.get_visible_child_name() or AI_VIEW_AGENT_QA
        self._set_ai_view(name)

    def _on_ai_mode_button_toggled(
        self,
        button: Gtk.ToggleButton,
        view_name: str,
    ) -> None:
        if self._ai_view_toggle_guard:
            return
        if view_name == AI_VIEW_CASE_OVERVIEW and not self._refresh_case_overview():
            self._sync_ai_view_toggles(self._ai_active_view)
            self._ai_transient_toast("Case Overview unavailable.")
            return
        if not button.get_active():
            if self._ai_active_view == view_name:
                self._sync_ai_view_toggles(view_name)
            return
        self._set_ai_view(view_name)

    def _on_summary_mode_button_toggled(
        self,
        button: Gtk.ToggleButton,
        source: str,
    ) -> None:
        if self._ai_view_toggle_guard:
            return
        if not button.get_active():
            if (
                self._ai_active_view == AI_VIEW_FILE
                and self._summary_active_source == source
            ):
                self._sync_ai_view_toggles(AI_VIEW_FILE)
            return
        self._open_case_tool_summary(source)
        self._sync_ai_view_toggles(self._ai_active_view)

    def _on_agent_question_activate(self, _entry: Gtk.Entry) -> None:
        self._launch_agent_question()

    def _focus_agent_question_entry(self) -> None:
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_AGENT_QA)
        if self._agent_question_entry:
            self._agent_question_entry.grab_focus()
            self._agent_question_entry.select_region(0, -1)

    # -- live follow-up channel -----------------------------------------

    def _agent_followup_session_active(self) -> bool:
        return bool(
            self._agent_terminal_active and self._agent_followup_endpoint is not None
        )

    def _refresh_agent_followup_state(self) -> None:
        entry = self._agent_followup_entry
        if entry is None:
            return
        active = self._agent_followup_session_active()
        saved_view = bool(self._agent_displayed_is_saved)
        if not active:
            entry.set_sensitive(False)
            entry.set_tooltip_text(
                "Follow-ups are available after a question starts a live Agent session."
            )
            return
        entry.set_sensitive(not saved_view)
        if saved_view:
            entry.set_tooltip_text(
                "Return to Latest Answer before submitting a follow-up."
            )
        else:
            entry.set_tooltip_text(
                "Enter continues the live Pi conversation. "
                "Available after the current question finishes."
            )

    def _on_agent_followup_changed(self, entry: Gtk.Entry) -> None:
        self._agent_followup_draft = entry.get_text()

    def _set_agent_followup_message(self, text: str) -> None:
        self._agent_followup_status = text
        self._update_ai_status(text, spinning=False)

    def _on_agent_followup_activate(self, _entry: Gtk.Entry) -> None:
        if not self._agent_followup_session_active():
            self._set_agent_followup_message(
                "Follow-ups are unavailable until a live Agent session starts."
            )
            return
        if self._agent_displayed_is_saved:
            self._set_agent_followup_message(
                "Return to Latest Answer before submitting a follow-up."
            )
            return
        if self._agent_followup_pending:
            self._set_agent_followup_message(
                "Agent is still working; press Enter when it finishes."
            )
            return
        entry = self._agent_followup_entry
        if entry is None:
            return
        text = normalize_submit_text(entry.get_text())
        if not text:
            self._set_agent_followup_message("Enter a follow-up question.")
            return
        transport_error = text_transport_error(text)
        if transport_error:
            self._set_agent_followup_message(
                "That follow-up question is too long to send."
            )
            return
        self._submit_agent_followup(text)

    def _submit_agent_followup(self, text: str) -> None:
        endpoint = self._agent_followup_endpoint
        if endpoint is None:
            self._set_agent_followup_message(
                "Follow-ups are unavailable for this session."
            )
            return
        if getattr(self, "_skill_launch_token", None) is not None:
            self._cancel_skill_launch()  # A newer turn supersedes the replacement check.
        generation = self._agent_followup_generation
        self._agent_followup_pending = True
        entry = self._agent_followup_entry
        if entry is not None:
            entry.set_sensitive(False)
        self._update_ai_status("Submitting follow-up…", spinning=True)
        threading.Thread(
            target=self._agent_followup_worker,
            args=((endpoint, generation, text, self._agent_research_pin, self._record_layout.root)
                  if getattr(self, "_agent_research_pin", None) is not None else (endpoint, generation, text)),
            daemon=True,
            name="focus-agent-followup",
        ).start()

    def _agent_followup_worker(
        self,
        endpoint: FollowUpEndpoint,
        generation: int,
        text: str,
        research_pin=None,
        case_root=None,
    ) -> None:
        state = ""
        error = ""
        try:
            if research_pin is not None:
                research_pin.assert_current(case_root)
            state = FollowUpClient(endpoint).submit(text)
        except (ValueError, OSError):
            error = "research_changed"
        except FollowUpBusy:
            error = "busy"
        except FollowUpUncertain:
            error = "uncertain"
        except FollowUpUnavailable:
            error = "unavailable"
        except FollowUpProtocolError:
            error = "protocol"
        except FollowUpError:
            error = "error"
        GLib.idle_add(
            self._on_agent_followup_result,
            generation,
            text,
            state,
            error,
        )

    def _on_agent_followup_result(
        self,
        generation: int,
        text: str,
        state: str,
        error: str,
    ) -> bool:
        if generation != self._agent_followup_generation:
            return False
        self._agent_followup_pending = False
        if not error:
            self._agent_question_queue.append(text)
            # Keep the submitted question visible in the input field, matching the
            # initial-question field. It stays until a new question replaces it.
            if self._agent_followup_entry is not None:
                self._agent_followup_draft = self._agent_followup_entry.get_text()
            self._agent_followup_status = "live Agent session"
            # Reveal the live Session immediately so the user can watch the
            # follow-up run for obvious problems; the answer artifact switches
            # back to the formatted Answer view when the run finishes.
            self._set_agent_subview(AGENT_SUBVIEW_SESSION)
            if self._agent_terminal is not None:
                self._agent_terminal.grab_focus()
            self._update_ai_status(
                "Follow-up submitted—Agent is working…", spinning=True
            )
        elif error == "research_changed":
            self._set_agent_followup_message(
                "Research resources or preparation inputs changed or became unavailable. Start a new session; restart Focus after application updates."
            )
        elif error == "busy":
            self._set_agent_followup_message(
                "Agent is still working; press Enter when it finishes."
            )
        elif error == "uncertain":
            self._set_agent_followup_message(
                "Could not confirm the follow-up. Check Session before retrying."
            )
        elif error == "unavailable":
            self._invalidate_agent_followup()
            self._set_agent_followup_message(
                "The follow-up channel for this session is no longer available."
            )
        else:
            self._set_agent_followup_message(
                "The follow-up could not be delivered. Check Session before retrying."
            )
        self._refresh_agent_followup_state()
        return False

    def _invalidate_agent_followup(self) -> None:
        self._agent_followup_generation += 1
        self._agent_followup_endpoint = None
        self._agent_followup_pending = False
        self._refresh_agent_followup_state()

    def _focus_agent_followup_entry(self) -> None:
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_AGENT_QA)
        self._set_agent_subview(AGENT_SUBVIEW_ANSWER)
        if self._agent_followup_entry:
            self._agent_followup_entry.grab_focus()
            self._agent_followup_entry.select_region(0, -1)

    def _agent_terminal_unavailable(self) -> None:
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_AGENT_QA)
        self._ai_transient_toast(
            "Install gir1.2-vte-3.91 and libvte-2.91-gtk4-0 to use the embedded Agent terminal."
        )

    def _build_agent_terminal(self) -> Any:
        terminal = Vte.Terminal(hexpand=True, vexpand=True)
        terminal.add_css_class("focus-agent-terminal")
        terminal.set_scrollback_lines(10_000)
        _apply_focus_terminal_theme(terminal)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_agent_terminal_key_pressed)
        terminal.add_controller(keys)
        terminal.connect("selection-changed", self._on_search_selection_changed)
        return terminal

    def _agent_python_path(self) -> str:
        # Same-project helpers retain the verified interpreter used to launch Focus.
        return sys.executable

    def _create_agent_workspace(self) -> Path:
        cache_root = Path(
            os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")
        ).expanduser()
        parent = cache_root / "focus-agent-workspaces"
        parent.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="workspace.", dir=parent))

    def _clear_agent_answer(self) -> None:
        self._capture_agent_answer_position()
        self._agent_last_answer_text = ""
        self._agent_answer_status = ""
        self._agent_live_snapshot = None
        self._agent_displayed_snapshot = None
        self._agent_displayed_is_saved = False
        self._latest_answer_pending = False
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        if state:
            state.raw = ""
            self._apply_ai_output_links("", state)
        self._sync_agent_output_header_state()
        self._refresh_answer_action_state()
        self._queue_embedded_ai_panel_height_update()

    def _pop_agent_question_for_revision(self, revision: int) -> str | None:
        """Return the accepted question frozen to one answer revision.

        Questions are recorded in submission order and consumed only when a
        new artifact revision arrives, so a pending follow-up cannot relabel
        the answer that was already displayed.
        """
        if self._agent_question_queue:
            return self._agent_question_queue.pop(0)
        if revision == 1:
            return self._agent_initial_question or None
        return None

    def _build_live_snapshot(
        self,
        artifact: Any,
        *,
        revision: int,
        question: str | None = None,
    ) -> AgentAnswerSnapshot:
        stop_reason = str(artifact.diagnostics.get("stop_reason") or "")
        partial = artifact.status == "partial" or stop_reason in {"length", "error", "aborted"}
        metadata = parse_answer_metadata(
            artifact.markdown,
            question=question,
            partial=partial,
        )
        pin = getattr(self, "_agent_research_pin", None)
        context = None
        if pin is not None:
            pin.assert_current(self._record_layout.root)
            from .research_context import research_context_bytes
            context = research_context_bytes(pin.metadata())
        return AgentAnswerSnapshot(
            answer_id=new_answer_id(),
            markdown=artifact.markdown,
            title=metadata.title,
            subtitle=metadata.subtitle,
            status=artifact.status,
            capture=artifact.capture,
            answer_kind=artifact.answer_kind,
            stop_reason=stop_reason,
            question=question,
            origin="live",
            research_context=context,
        )

    def _display_agent_snapshot(
        self,
        snapshot: AgentAnswerSnapshot,
        *,
        is_saved: bool,
    ) -> None:
        # Capture the outgoing snapshot's reading position before its content
        # is replaced, then invalidate any pending delayed navigation.
        self._capture_agent_answer_position()
        self._answer_navigation_generation += 1
        self._agent_displayed_snapshot = snapshot
        self._agent_displayed_is_saved = is_saved
        state = self._get_ai_output_state(AI_VIEW_AGENT_QA)
        state.raw = snapshot.markdown
        self._apply_ai_output_links(snapshot.markdown, state)
        self._set_agent_subview(AGENT_SUBVIEW_ANSWER)
        position = self._answer_positions.get(snapshot.answer_id)
        if position is not None:
            self._restore_agent_answer_position(snapshot.answer_id, position=position)
        else:
            self._scroll_agent_answer_to_top()
        self._sync_agent_output_header_state()
        self._refresh_answer_action_state()
        self._queue_embedded_ai_panel_height_update(after_render=True)

    def _scroll_agent_answer_to_top(self) -> None:
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        if state is None or state.scroller is None:
            return
        adjustment = state.scroller.get_vadjustment()
        if adjustment is not None:
            GLib.idle_add(adjustment.set_value, adjustment.get_lower())

    # -- answer reading positions ---------------------------------------

    def _capture_text_position(
        self,
        view: Gtk.TextView | None,
        scroller: Gtk.ScrolledWindow | None,
    ) -> tuple[int, float]:
        anchor = 0
        fraction = 0.0
        if view is not None:
            buffer = view.get_buffer()
            if buffer is not None:
                rect = view.get_visible_rect() if hasattr(view, 'get_visible_rect') else None
                x, y = (max(rect.x, view.get_left_margin()), rect.y) if rect else (0, 0)
                result = view.get_iter_at_location(x, y)
                if isinstance(result, tuple):
                    success, iter_ = result
                else:
                    success, iter_ = True, result
                if success and iter_ is not None:
                    anchor = logical_offset(buffer, max(0, int(iter_.get_offset())))
        if scroller is not None:
            vadj = scroller.get_vadjustment()
            if vadj is not None:
                total = vadj.get_upper() - vadj.get_lower() - vadj.get_page_size()
                if total > 0:
                    fraction = (vadj.get_value() - vadj.get_lower()) / total
        return anchor, fraction

    def _agent_answer_position_value(self) -> tuple[int, float] | None:
        if self._agent_subview_name != AGENT_SUBVIEW_ANSWER:
            return None
        snapshot = self._agent_displayed_snapshot
        if snapshot is None:
            return None
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        if state is None:
            return None
        return self._capture_text_position(state.view, state.scroller)

    def _sync_agent_answer_buffer(self) -> None:
        """Synchronize content and source links, even across identical saved/live text."""
        snapshot = self._agent_displayed_snapshot
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        badges = getattr(self, '_answer_badges', None)
        if snapshot is None or state is None or (state.raw == snapshot.markdown and
                (badges is None or badges.current())):
            return
        state.raw = snapshot.markdown
        self._apply_ai_output_links(snapshot.markdown, state)

    def _capture_agent_answer_position(self) -> None:
        snapshot = self._agent_displayed_snapshot
        if snapshot is None:
            return
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        if state is None or state.raw != snapshot.markdown:
            # The buffer still shows a different snapshot (for example after a
            # Session choice adopted the live identity); do not record its
            # scroll position under the wrong answer ID.
            return
        captured = self._agent_answer_position_value()
        if captured is None:
            return
        anchor, fraction = captured
        self._answer_positions.capture(
            snapshot.answer_id,
            anchor_offset=anchor,
            scroll_fraction=fraction,
        )

    def _cancel_agent_answer_position_restore(self) -> None:
        if self._answer_position_restore_source_id is not None:
            GLib.source_remove(self._answer_position_restore_source_id)
        self._answer_position_restore_source_id = None
        self._answer_position_pending = None
        self._answer_position_restore_attempts = 0
        self._answer_position_restore_geometry = None
        self._answer_position_restore_stable_passes = 0

    def _restore_agent_answer_position(self, answer_id: str, *, position: Any = None) -> None:
        if position is None:
            position = self._answer_positions.get(answer_id)
        if position is None:
            return
        pending = self._answer_position_pending
        if (
            pending is not None
            and pending[0] == self._case_generation
            and pending[1] == answer_id
        ):
            return
        self._cancel_agent_answer_position_restore()
        self._answer_position_generation += 1
        self._answer_position_pending = (
            self._case_generation,
            answer_id,
            position.anchor_offset,
            position.scroll_fraction,
            self._answer_position_generation,
        )
        self._answer_position_restore_source_id = GLib.timeout_add(
            ANSWER_POSITION_RESTORE_INTERVAL_MS,
            self._apply_pending_agent_answer_position_restore,
        )

    def _restore_agent_answer_position_if_current(self) -> None:
        snapshot = self._agent_displayed_snapshot
        if snapshot is None or self._agent_subview_name != AGENT_SUBVIEW_ANSWER:
            return
        self._restore_agent_answer_position(snapshot.answer_id)

    def _apply_pending_agent_answer_position_restore(self) -> bool:
        pending = self._answer_position_pending
        if pending is None:
            self._answer_position_restore_source_id = None
            return False
        case_generation, answer_id, anchor, fraction, nav_generation = pending
        snapshot = self._agent_displayed_snapshot
        if (
            case_generation != self._case_generation
            or nav_generation != self._answer_position_generation
            or snapshot is None
            or snapshot.answer_id != answer_id
            or self._agent_subview_name != AGENT_SUBVIEW_ANSWER
        ):
            self._cancel_agent_answer_position_restore()
            return False
        state = self._ai_outputs.get(AI_VIEW_AGENT_QA)
        scroller = state.scroller if state else None
        view = state.view if state else None
        if (
            scroller is None
            or view is None
            or not scroller.get_visible()
            or not view.get_mapped()
        ):
            self._answer_position_restore_attempts += 1
            if (
                self._answer_position_restore_attempts
                >= ANSWER_POSITION_RESTORE_MAX_ATTEMPTS
            ):
                self._cancel_agent_answer_position_restore()
                return False
            return True

        vadj = scroller.get_vadjustment()
        lower = upper = page_size = 0.0
        if vadj is not None:
            lower = vadj.get_lower()
            upper = vadj.get_upper()
            page_size = vadj.get_page_size()
        geometry = (lower, upper, page_size)
        if geometry == self._answer_position_restore_geometry:
            self._answer_position_restore_stable_passes += 1
        else:
            self._answer_position_restore_geometry = geometry
            self._answer_position_restore_stable_passes = 1
        self._answer_position_restore_attempts += 1

        applied_anchor = False
        buffer = view.get_buffer()
        if buffer is not None and anchor > 1:
            char_count = buffer.get_char_count()
            if char_count > 0:
                target = min(display_offset(buffer, anchor), char_count - 1)
                iter_ = buffer.get_iter_at_offset(target)
                view.scroll_to_iter(iter_, 0.0, True, 0.0, 0.0)
                applied_anchor = True
        if not applied_anchor and vadj is not None:
            total = upper - lower - page_size
            if total > 0:
                vadj.set_value(lower + fraction * total)

        complete = (
            self._answer_position_restore_stable_passes
            >= ANSWER_POSITION_RESTORE_STABLE_PASSES
        )
        exhausted = (
            self._answer_position_restore_attempts
            >= ANSWER_POSITION_RESTORE_MAX_ATTEMPTS
        )
        if not complete and not exhausted:
            return True
        self._answer_position_restore_source_id = None
        self._answer_position_pending = None
        self._answer_position_restore_geometry = None
        self._answer_position_restore_stable_passes = 0
        self._answer_position_restore_attempts = 0
        return False

    def _clear_answer_reading_positions(self) -> None:
        self._cancel_agent_answer_position_restore()
        self._answer_positions.clear()
        self._case_generation += 1

    def _refresh_answer_action_state(self) -> None:
        snapshot = self._agent_displayed_snapshot
        has_answer = bool(snapshot is not None and snapshot.markdown.strip())
        saved_ids = getattr(self, "_agent_saved_ids", set())
        in_flight = bool(getattr(self, "_save_answer_in_flight", False))
        is_saved = bool(
            snapshot is not None
            and (snapshot.origin == "saved" or snapshot.answer_id in saved_ids)
        )
        button = getattr(self, "_save_answer_button", None)
        if button is not None:
            if in_flight:
                button.set_label("Saving…")
                button.set_sensitive(False)
            else:
                button.set_label("Saved" if is_saved else "Save Answer")
                button.set_sensitive(has_answer and not is_saved)
        if getattr(self, "_print_answer_button", None) is not None:
            self._refresh_answer_pdf_button()
        answer_button = getattr(self, "_agent_answer_button", None)
        if answer_button is not None:
            if self._agent_displayed_is_saved:
                tooltip = "Show the saved Agent answer currently being read"
            else:
                tooltip = "Show the latest linked Agent final answer"
            answer_button.set_tooltip_text(tooltip)
            self._set_accessible_label(answer_button, tooltip)
        latest = getattr(self, "_latest_answer_button", None)
        if latest is not None:
            live = self._agent_live_snapshot
            latest.set_visible(bool(self._agent_displayed_is_saved and live is not None))
            label = "Latest Answer"
            if self._latest_answer_pending:
                label = "Latest Answer •"
                latest.set_tooltip_text("A newer live Agent answer is ready")
            else:
                latest.set_tooltip_text("Return to the latest live Agent answer")
            latest.set_label(label)

    def _leave_saved_answer_view(self) -> None:
        if not self._agent_displayed_is_saved:
            return
        self._latest_answer_pending = False
        live = self._agent_live_snapshot
        if live is None:
            # Nothing live to synchronize to; keep the historical identity
            # intact so Answer cannot mislabel it as the latest answer.
            self._refresh_answer_action_state()
            return
        # Explicitly returning to the live workflow synchronizes the displayed
        # snapshot and its action state together.
        self._capture_agent_answer_position()
        self._answer_navigation_generation += 1
        self._agent_displayed_is_saved = False
        self._agent_displayed_snapshot = live
        if hasattr(self, '_answer_badges'):
            self._answer_badges.reset()
        # The buffer is synchronized lazily when Answer is shown again.
        self._refresh_answer_action_state()

    def _on_latest_answer_clicked(self, _button: Gtk.Button) -> None:
        live = self._agent_live_snapshot
        if live is None:
            return
        self._latest_answer_pending = False
        self._reveal_agent_answer_view()
        self._display_agent_snapshot(live, is_saved=False)
        self._update_ai_status(self._agent_answer_status, spinning=False)

    # -- printable saved answers ----------------------------------------

    def _printable_answer_snapshot(self) -> AgentAnswerSnapshot | None:
        snapshot = self._agent_displayed_snapshot
        if (self._ai_active_view == AI_VIEW_AGENT_QA
                and self._agent_subview_name == AGENT_SUBVIEW_ANSWER
                and snapshot is not None and snapshot.markdown.strip()
                and (snapshot.origin == "saved" or snapshot.answer_id in self._agent_saved_ids)):
            return snapshot
        return None

    def _refresh_answer_pdf_button(self) -> None:
        button = self._print_answer_button
        if button is not None:
            snapshot = self._printable_answer_snapshot()
            button.set_visible(snapshot is not None)
            button.set_sensitive(snapshot is not None and self._answer_pdf_request is None
                                 and snapshot.answer_id not in self._answer_pdf_deletions)

    def _cancel_answer_pdf_request(self, *, answer_id: str | None = None) -> None:
        request = self._answer_pdf_request
        if request is not None and (answer_id is None or request.snapshot.answer_id == answer_id):
            request.cancelled = True

    def _on_print_answer_clicked(self, _button: Gtk.Button) -> None:
        snapshot = self._printable_answer_snapshot()
        if (snapshot is None or self._answer_pdf_request is not None
                or snapshot.answer_id in self._answer_pdf_deletions):
            return
        request = _AnswerPDFRequest(snapshot, self._case_generation, self._record_layout.root,
                                    self._answer_navigation_generation)
        self._answer_pdf_request = request
        self._refresh_answer_pdf_button()
        # Keep the main loop alive to dispose of staged output even if the
        # window is closed while Cairo is still writing it.
        self.hold()

        def prepare() -> None:
            try:
                staged = stage_answer_pdf(snapshot.answer_id, snapshot.markdown)
            except Exception:
                staged = None
            GLib.idle_add(self._finish_answer_pdf_request, request, staged)

        try:
            threading.Thread(target=prepare, name="focus-answer-pdf", daemon=True).start()
        except RuntimeError:
            self._finish_answer_pdf_request(request, None)

    def _finish_answer_pdf_request(
        self, request: _AnswerPDFRequest, staged: StagedAnswerPDF | None,
    ) -> bool:
        try:
            if self._answer_pdf_request is not request:
                return GLib.SOURCE_REMOVE
            self._answer_pdf_request = None
            if (request.cancelled or request.case_generation != self._case_generation
                    or request.case_root != self._record_layout.root
                    or request.navigation != self._answer_navigation_generation
                    or request.snapshot is not self._printable_answer_snapshot()):
                return GLib.SOURCE_REMOVE
            try:
                if staged is None:
                    raise OSError("No staged preview")
                path = staged.publish()
            except OSError:
                self._ai_transient_toast("Could not create the printable PDF. Try again.")
                return GLib.SOURCE_REMOVE
            try:
                if Gio.AppInfo.launch_default_for_uri(path.as_uri(), None):
                    return GLib.SOURCE_REMOVE
            except Exception:  # no default viewer, or the default viewer failed
                pass
            self._show_answer_pdf_viewer_error(path)
        finally:
            if staged is not None:
                with suppress(OSError):
                    staged.close()
            # After close the button may already have been destroyed. Nothing
            # needs refreshing when there is no longer an active window.
            if not request.cancelled or self.get_active_window() is not None:
                self._refresh_answer_pdf_button()
            self.release()
        return GLib.SOURCE_REMOVE

    def _show_answer_pdf_viewer_error(self, path: Path) -> None:
        dialog = Adw.MessageDialog(
            transient_for=self.win,
            modal=True,
            heading="Could not open the PDF viewer",
            body="The printable PDF was created at this temporary path:",
        )
        location = Gtk.Label(label=str(path), selectable=True, wrap=True, xalign=0)
        location.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        location.set_max_width_chars(48)
        dialog.set_extra_child(location)
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.present()

    # -- saved-answer library -------------------------------------------

    def _ensure_saved_answers_worker(self) -> None:
        worker = self._saved_answers_worker
        if worker is not None and worker.is_alive():
            return
        worker = threading.Thread(target=self._saved_answers_worker_loop, daemon=True)
        self._saved_answers_worker = worker
        worker.start()

    def _saved_answers_worker_loop(self) -> None:
        while True:
            job = self._saved_answers_queue.get()
            if job is None:
                return
            kind, root, generation, operation, callback = job
            try:
                result: Any = operation()
                error: BaseException | None = None
            except BaseException as exc:  # noqa: BLE001 - reported, never fatal
                result = None
                error = exc
            GLib.idle_add(
                self._on_saved_answers_task_done,
                kind,
                generation,
                root,
                callback,
                result,
                error,
            )

    def _submit_saved_answers_task(
        self,
        kind: str,
        operation: Any,
        callback: Any,
    ) -> None:
        root = self._record_layout.root
        generation = self._saved_answers_generation
        self._ensure_saved_answers_worker()
        self._saved_answers_queue.put((kind, root, generation, operation, callback))

    def _on_saved_answers_task_done(
        self,
        kind: str,
        generation: int,
        root: Path,
        callback: Any,
        result: Any,
        error: BaseException | None,
    ) -> bool:
        current_root = self._record_layout.root
        if generation != self._saved_answers_generation or root != current_root:
            if kind == "save":
                self._save_answer_in_flight = False
                self._refresh_answer_action_state()
            return False
        callback(result, error)
        return False

    def _on_saved_answers_opened(self) -> None:
        self._reload_saved_answers()

    def _reload_saved_answers(self) -> None:
        root = self._record_layout.root
        self._submit_saved_answers_task(
            "list",
            lambda: list_saved_answers(root),
            self._apply_saved_answers_listing,
        )

    def _apply_saved_answers_listing(
        self,
        listing: Any,
        error: BaseException | None,
    ) -> None:
        popover = self._saved_answers_popover
        if error is not None or not isinstance(listing, SavedAnswerListing):
            if popover is not None:
                popover.set_case_label(self._case_name or "This case")
                popover.show_load_error()
            return
        self._saved_answers_listing = listing
        self._agent_saved_ids = {answer.answer_id for answer in listing.answers}
        if popover is not None:
            popover.set_case_label(self._case_name or "This case")
            popover.show_listing(listing)
        self._refresh_answer_action_state()

    def _reveal_agent_answer_view(self) -> None:
        # Selecting a saved answer must surface Agent Q&A even when a summary
        # (Hearings/Reports/Minute Orders) view is currently active.
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_AGENT_QA)

    def _on_saved_answer_primary(self) -> None:
        """Open the most recently viewed saved answer, else the newest."""
        listing = self._saved_answers_listing
        last = self._last_saved_answer_id
        if last and any(answer.answer_id == last for answer in listing.answers):
            target = last
        elif listing.answers:
            target = listing.answers[0].answer_id
        else:
            self._ai_transient_toast("No saved answers for this case yet.")
            self._reload_saved_answers()
            return
        self._on_saved_answer_selected(target)

    def _on_saved_answer_selected(self, answer_id: str) -> None:
        if self._saved_answers_popover is not None:
            self._saved_answers_popover.close()
        # Any later user choice invalidates this selection's delayed load.
        self._answer_navigation_generation += 1
        navigation = self._answer_navigation_generation
        for answer in self._saved_answers_listing.answers:
            if answer.answer_id == answer_id:
                self._last_saved_answer_id = answer_id
                self._reveal_agent_answer_view()
                self._display_agent_snapshot(
                    AgentAnswerSnapshot.from_saved(answer),
                    is_saved=True,
                )
                return
        root = self._record_layout.root

        def _apply(result: SavedAnswerResult, error: BaseException | None) -> None:
            if navigation != self._answer_navigation_generation:
                # A later navigation choice already superseded this load.
                return
            if error is not None or result is None or result.answer is None:
                self._ai_transient_toast("That saved answer could not be opened.")
                return
            self._last_saved_answer_id = result.answer.answer_id
            self._reveal_agent_answer_view()
            self._display_agent_snapshot(
                AgentAnswerSnapshot.from_saved(result.answer),
                is_saved=True,
            )

        self._submit_saved_answers_task(
            "load", lambda: load_saved_answer(root, answer_id), _apply
        )

    def _on_save_answer_clicked(self, _button: Gtk.Button) -> None:
        snapshot = self._agent_displayed_snapshot
        if snapshot is None or not snapshot.markdown.strip():
            return
        if snapshot.origin == "saved" or snapshot.answer_id in self._agent_saved_ids:
            return
        self._save_answer_in_flight = True
        self._refresh_answer_action_state()
        saved = snapshot.to_saved()
        root = self._record_layout.root

        def _apply(result: SavedAnswerResult, error: BaseException | None) -> None:
            self._save_answer_in_flight = False
            if error is not None or result is None or result.answer is None:
                self._refresh_answer_action_state()
                self._ai_transient_toast("The answer could not be saved.")
                return
            self._agent_saved_ids.add(saved.answer_id)
            self._refresh_answer_action_state()
            self._reload_saved_answers()
            self._ai_transient_toast("Answer saved for this case.")

        self._submit_saved_answers_task(
            "save", lambda: save_saved_answer(root, saved), _apply
        )

    def _on_saved_answer_delete_requested(self, answer_id: str) -> None:
        # Deletion is immediate: one click on the row's trash control removes
        # only that saved-answer file, with no confirmation dialog.
        root = self._record_layout.root
        self._cancel_answer_pdf_request(answer_id=answer_id)
        self._answer_pdf_deletions.add(answer_id)
        self._refresh_answer_pdf_button()

        def _apply(result: SavedAnswerResult, error: BaseException | None) -> None:
            self._answer_pdf_deletions.discard(answer_id)
            if error is not None or result is None or result.error:
                self._refresh_answer_pdf_button()
                self._ai_transient_toast("The saved answer could not be deleted.")
                return
            self._agent_saved_ids.discard(answer_id)
            self._answer_positions.discard(answer_id)
            self._reload_saved_answers()
            displayed = self._agent_displayed_snapshot
            if displayed is not None and displayed.origin == "saved" and displayed.answer_id == answer_id:
                live = self._agent_live_snapshot
                if live is not None:
                    self._latest_answer_pending = False
                    self._display_agent_snapshot(live, is_saved=False)
                else:
                    self._clear_agent_answer()
                    self._update_ai_status("Saved answer deleted.", spinning=False)
            self._refresh_answer_pdf_button()

        self._submit_saved_answers_task(
            "delete", lambda: delete_saved_answer(root, answer_id), _apply
        )

    def _reset_saved_answers_state(self) -> None:
        self._answer_pdf_deletions.clear()
        self._saved_answers_generation += 1
        self._saved_answers_listing = SavedAnswerListing()
        self._agent_saved_ids = set()
        self._save_answer_in_flight = False
        self._agent_initial_question = ""
        self._last_saved_answer_id = ""
        popover = self._saved_answers_popover
        if popover is not None:
            popover.set_case_label(self._case_name or "This case")
            popover.show_listing(SavedAnswerListing())

    def _stop_agent_answer_polling(self) -> None:
        if self._agent_answer_poll_id is not None:
            GLib.source_remove(self._agent_answer_poll_id)
            self._agent_answer_poll_id = None

    def _cleanup_agent_answer_artifact(self) -> None:
        remove_focus_answer_artifact(self._agent_answer_artifact_path)
        self._agent_answer_artifact_path = None
        self._agent_run_id = ""
        self._agent_answer_revision = 0

    def _start_agent_answer_polling(self) -> None:
        self._stop_agent_answer_polling()
        if self._agent_answer_artifact_path is None or not self._agent_run_id:
            return
        self._agent_answer_poll_id = GLib.timeout_add(250, self._poll_agent_answer)
        self._poll_agent_answer()

    def _poll_agent_answer(self) -> bool:
        workspace = self._agent_workspace_path
        if workspace is not None and (workspace / "skill-model-rejected").is_file():
            self._stop_agent_terminal()
            self._agent_answer_status = (
                "Research not sent: Pi selected a different skill model. Refresh models in Settings → Agent, "
                "check Pi /login, then start the skill again."
            )
            self._update_ai_status(self._agent_answer_status, spinning=False)
            self._ai_transient_toast(self._agent_answer_status)
            return GLib.SOURCE_REMOVE
        artifact_path = self._agent_answer_artifact_path
        run_id = self._agent_run_id
        if artifact_path is None or not run_id:
            self._agent_answer_poll_id = None
            return False
        result = read_focus_answer_artifact(
            artifact_path,
            run_id=run_id,
            last_revision=self._agent_answer_revision,
        )
        artifact = result.artifact
        if artifact is not None:
            self._agent_answer_revision = artifact.revision
            self._agent_answer_diagnostics = dict(artifact.diagnostics)
            answer = artifact.markdown
            if answer:
                try:
                    snapshot = self._build_live_snapshot(
                        artifact,
                        revision=artifact.revision,
                        question=self._pop_agent_question_for_revision(artifact.revision),
                    )
                except (ValueError, OSError):
                    self._update_ai_status(
                        "Research inputs or method changed. Start a new session; the previous answer is preserved.",
                        spinning=False,
                    )
                    if not self._agent_terminal_active:
                        self._agent_answer_poll_id = None
                    return self._agent_terminal_active
                self._agent_last_answer_text = answer
                self._agent_live_snapshot = snapshot
                if self._agent_displayed_is_saved:
                    # A saved answer is being read; keep it displayed and offer
                    # the contextual Latest Answer control instead.
                    self._latest_answer_pending = True
                    self._refresh_answer_action_state()
                else:
                    self._latest_answer_pending = False
                    self._display_agent_snapshot(snapshot, is_saved=False)
                self._agent_answer_status = focus_answer_status_message(artifact)
                self._update_ai_status(
                    self._agent_answer_status,
                    spinning=False,
                )
            else:
                self._agent_answer_status = (
                    "Provider/session failure: no usable answer text."
                )
                self._update_ai_status(self._agent_answer_status, spinning=False)
        elif result.error not in {"", "missing", "stale_revision"}:
            self._update_ai_status(
                f"Agent answer protocol failure ({result.error}).",
                spinning=False,
            )
        keep_polling = self._agent_terminal_active
        if not keep_polling:
            self._agent_answer_poll_id = None
        return keep_polling

    @staticmethod
    def _compose_agent_prompt(question: str) -> str:
        return (
            f"/skill:{FOCUS_PI_SKILL_NAME} <question>\n"
            f"{question}\n"
            "</question>"
        )

    def _cancel_skill_launch(self) -> None:
        self._skill_launch_token = None
        if dialog := self._skill_replacement_dialog:
            self._skill_replacement_dialog = None
            dialog.close()
        if self._research_skills_picker is not None:
            self._research_skills_picker.set_sensitive(True)

    def _start_research_skill(self, folder: str, skill: ResearchSkill, *, confirmed: bool = False) -> None:
        if self._skill_launch_token is not None:
            return  # A second activation must not start another turn.
        if Vte is None or self._agent_terminal is None:
            self._agent_terminal_unavailable()
            return
        try:
            preferences, revision = read_preferences()
            command = load_ai_settings().pi_agent_command
        except (OSError, ValueError) as exc:
            self._ai_transient_toast(f"Cannot load Research Skills settings: {exc}")
            return
        if preferences.folder != folder:
            self.on_research_settings_changed()
            self._ai_transient_toast("The Research skills folder changed. Open Skills again.")
            return
        token = self._skill_launch_token = object()
        root = self._record_layout.root
        generations = (self._case_generation, self._agent_followup_generation)
        active = self._agent_terminal_active
        endpoint = self._agent_followup_endpoint
        self._research_skills_picker.set_sensitive(False)

        def is_current() -> bool:
            if token is not self._skill_launch_token:
                return False
            if (generations != (self._case_generation, self._agent_followup_generation)
                    or root != self._record_layout.root):
                self._cancel_skill_launch()
                return False
            try:
                if read_preferences() == (preferences, revision) and load_ai_settings().pi_agent_command == command:
                    return True
            except (OSError, ValueError):
                pass
            self.on_research_settings_changed()
            self._ai_transient_toast("Research settings changed. Open Skills again.")
            return False

        def finish(
            pin: ResearchPin | None, argv: list[str] | None, body: str | None,
            working: bool, error: Exception | None,
        ) -> bool:
            if not is_current():
                return GLib.SOURCE_REMOVE
            if error is not None:
                self._cancel_skill_launch()
                self._ai_transient_toast(str(error))
                if isinstance(error, SkillChanged):
                    self._research_skills_picker.refresh()
                return GLib.SOURCE_REMOVE
            if not confirmed and (working or self._skill_would_discard_answer()):
                dialog = Adw.MessageDialog(
                    transient_for=self.win, heading="Start new research?",
                    body="Starting this skill will replace the current Agent session and any unsaved live answer.",
                )
                dialog.add_response("cancel", "Cancel")
                dialog.add_response("start", "Start New Research")
                dialog.set_response_appearance("start", Adw.ResponseAppearance.DESTRUCTIVE)
                dialog.set_default_response("cancel")
                dialog.set_close_response("cancel")
                self._skill_replacement_dialog = dialog

                def respond(_dialog, response: str) -> None:
                    if is_current():
                        self._skill_replacement_dialog = None
                        self._cancel_skill_launch()
                        if response == "start":
                            # Confirming can take time. Recheck files, case and model
                            # against the same selection, never a fresh body/title.
                            self._start_research_skill(folder, skill, confirmed=True)

                dialog.connect("response", respond)
                dialog.present()
                return GLib.SOURCE_REMOVE
            self._cancel_skill_launch()
            if body is not None and pin is not None and argv is not None:
                self._start_agent_terminal(body, f"Research skill: {skill.title}", root, pin, argv, preferences)
            return GLib.SOURCE_REMOVE

        def preflight() -> None:
            try:
                read_selected_skill(folder, skill)
                argv = self._resolve_agent_command(command)
                if preferences.model_key is not None:
                    provider, model_id = preferences.model_key
                    try:
                        catalog = available_pi_models(argv)
                    except PiRuntimeError as exc:
                        raise ValueError(f"Cannot verify the skill model. Refresh models in Settings → Agent: {exc}") from exc
                    model = next((model for model in catalog if model.settings_key == preferences.model_key), None)
                    if model is None:
                        raise ValueError(f"Skill model {provider} / {model_id} is unavailable. Check Pi /login or change Skill model in Settings → Agent.")
                    if preferences.effort and preferences.effort not in model.supported_thinking_levels:
                        raise ValueError("Skill reasoning effort is unavailable for this model. Change it in Settings → Agent.")
                pin = self._capture_question_pin(root)
                working = active and not confirmed
                if working and endpoint is not None:
                    try:
                        working = FollowUpClient(endpoint, timeout=0.5).status() != "ready"
                    except FollowUpError:
                        pass  # An unverified active session may still be working.
                body = read_selected_skill(folder, skill)
            except (OSError, ValueError) as exc:
                GLib.idle_add(finish, None, None, None, False, exc)
            else:
                GLib.idle_add(finish, pin, argv, body, working, None)

        threading.Thread(target=preflight, name="focus-skill-preflight", daemon=True).start()

    def _skill_would_discard_answer(self) -> bool:
        # Always inspect the live answer, not the older Saved Answer on screen.
        live = self._agent_live_snapshot
        if self._agent_followup_pending or (live is not None and live.answer_id not in self._agent_saved_ids):
            return True
        if self._agent_answer_artifact_path is not None:
            # The bridge can be ready before the GTK answer poll sees that revision.
            result = read_focus_answer_artifact(self._agent_answer_artifact_path,
                run_id=self._agent_run_id, last_revision=self._agent_answer_revision)
            return bool(result.artifact and result.artifact.markdown)
        return False

    @staticmethod
    def _capture_question_pin(root: Path) -> ResearchPin:
        try:
            return ResearchPin.capture(root)
        except (ValueError, OSError) as exc:
            raise ValueError("Research inputs unavailable. Check artifacts/source_map.json and original text_pages; "
                             "restart Focus after application updates. Existing answers remain readable.") from exc

    @staticmethod
    def _resolve_agent_command(command: str) -> list[str]:
        try:
            argv = resolve_pi_agent_argv(command.strip() or DEFAULT_PI_AGENT_COMMAND, path_env=os.environ.get("PATH"))
        except ValueError as exc:
            raise ValueError(f"Invalid PI command: {exc}") from exc
        if not argv:
            raise ValueError("PI command is empty.")
        if incompatible := incompatible_pi_agent_flag(argv):
            raise ValueError(f"PI option {incompatible} is incompatible with the embedded session.")
        argv[0] = os.path.expanduser(argv[0])
        if shutil.which(argv[0]) is None:
            raise ValueError("PI executable not found. Install PI or set the PI command in Settings.")
        return argv

    def _launch_agent_question(self) -> None:
        if Vte is None or self._agent_terminal is None:
            self._agent_terminal_unavailable()
            return
        if not self._agent_question_entry:
            return
        question = self._agent_question_entry.get_text().strip()
        if not question:
            self._ai_transient_toast("Enter a question to launch the Agent.")
            return
        root = self._record_layout.root
        try:
            argv = self._resolve_agent_command(load_ai_settings().pi_agent_command)
            pin = self._capture_question_pin(root)
        except (ValueError, OSError) as exc:
            self._ai_transient_toast(str(exc))
            return
        self._start_agent_terminal(question, question, root, pin, argv)

    def _start_agent_terminal(
        self, question: str, label: str, root: Path, pin: ResearchPin, command_argv: list[str],
        skill_preferences: SkillPreferences | None = None,
    ) -> None:
        terminal = self._agent_terminal
        if Vte is None or terminal is None:
            self._agent_terminal_unavailable()
            return
        wrapper = PROJECT_DIR / "scripts" / "focus-agent-vte.sh"
        if not wrapper.is_file():
            self._ai_transient_toast(f"Agent wrapper not found: {wrapper}")
            return
        helper = FOCUS_RECORD_AGENT_HELPER
        if not helper.is_file():
            self._ai_transient_toast(f"Record Agent helper not found: {helper}")
            return
        pi_settings = PROJECT_PI_SETTINGS_PATH
        if (
            not (PROJECT_DIR / "scripts" / "stage-pi-settings.py").is_file()
            or not FOCUS_PI_SYSTEM_PROMPT_FILE.is_file()
            or not FOCUS_PI_SKILL_FILE.is_file()
            or not FOCUS_PI_EXTENSION_FILE.is_file()
            or not FOCUS_AGENT_ANSWER_PROTOCOL_FILE.is_file()
        ):
            self._ai_transient_toast(
                "Focus PI staging helper, prompt, skill, extension, or answer protocol is missing."
            )
            return
        followup_extension = FOCUS_PI_FOLLOWUP_EXTENSION_FILE
        if not followup_extension.is_file():
            self._ai_transient_toast(
                "Follow-up bridge is missing; initial questions and Session remain available."
            )

        workspace = None
        try:
            pin.assert_current(root)
            workspace = self._create_agent_workspace()
            research_resources = stage_research_resources(pin, workspace)
            # The wrapper removes this copy; it must never receive a source SKILL.md.
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=workspace, delete=False) as prompt:
                prompt.write(self._compose_agent_prompt(question))
                prompt_path = Path(prompt.name)
            runtime_dir = focus_answer_runtime_dir()
            run_id = create_focus_run_id()
            answer_artifact = focus_answer_artifact_path(run_id, runtime_dir)
        except (OSError, ValueError) as exc:
            if workspace is not None:
                shutil.rmtree(workspace, ignore_errors=True)
            self._ai_transient_toast(f"Unable to prepare Agent session: {exc}")
            return

        # All preflight and private staging succeeded. Use a fresh VTE instance
        # so a deferred exit from the replaced child cannot touch this session.
        self._stop_agent_terminal()
        replacement = self._build_agent_terminal()
        self._agent_terminal = replacement
        self._agent_session_widget.remove(terminal)
        self._agent_session_widget.append(replacement)
        terminal = replacement
        terminal.connect("child-exited", self._on_agent_terminal_child_exited, workspace)
        self._agent_workspace_path = workspace
        self._agent_research_pin = pin
        self._agent_initial_question = label
        self._agent_question_queue = [label]
        self._agent_followup_draft = ""
        self._agent_followup_status = ""
        if self._agent_followup_entry is not None:
            self._agent_followup_entry.set_text("")
        self._agent_run_id = run_id
        self._agent_answer_artifact_path = answer_artifact
        self._agent_answer_diagnostics = {}
        if followup_extension.is_file():
            try:
                followup = create_followup_runtime(generation=self._agent_followup_generation)
                self._agent_followup_endpoint = followup.endpoint
                self._agent_followup_runtime_dir = followup.directory
            except OSError:
                pass  # The initial question and Session still work.
        env = os.environ.copy()
        for key in ("FOCUS_SKILL_PROVIDER", "FOCUS_SKILL_MODEL", "FOCUS_SKILL_EFFORT",
                    "FOCUS_AGENT_FOLLOWUP_SOCKET", "FOCUS_AGENT_FOLLOWUP_TOKEN", "FOCUS_AGENT_FOLLOWUP_RUNTIME_DIR"):
            env.pop(key, None)
        if skill_preferences is not None and skill_preferences.model_key is not None:
            env["FOCUS_SKILL_PROVIDER"], env["FOCUS_SKILL_MODEL"] = skill_preferences.model_key
            if skill_preferences.effort is not None:
                env["FOCUS_SKILL_EFFORT"] = skill_preferences.effort
        env.update(
            {
                "FOCUS_AGENT_PROMPT_FILE": str(prompt_path),
                "FOCUS_AGENT_CASE_ROOT": str(root),
                "FOCUS_AGENT_WORKSPACE": str(workspace),
                "FOCUS_AGENT_RUN_ID": run_id,
                "FOCUS_AGENT_ANSWER_ARTIFACT": str(answer_artifact),
                "FOCUS_AGENT_RUNTIME_DIR": str(runtime_dir),
                "FOCUS_AGENT_ANSWER_PROTOCOL": str(research_resources / "agent_answer.py"),
                "FOCUS_RECORD_AGENT_HELPER": str(helper),
                "FOCUS_RECORD_AGENT_PYTHON": self._agent_python_path(),
                "FOCUS_PI_PROJECT_DIR": str(research_resources),
                "FOCUS_PI_SETTINGS_FILE": str(pi_settings),
                "FOCUS_AGENT_COMMAND_ARGC": str(len(command_argv)),
            }
        )
        env = pin.environment(env)
        if self._agent_followup_endpoint is not None:
            env.update(
                {
                    "FOCUS_AGENT_FOLLOWUP_SOCKET": str(
                        self._agent_followup_endpoint.socket_path
                    ),
                    "FOCUS_AGENT_FOLLOWUP_TOKEN": self._agent_followup_endpoint.token,
                    "FOCUS_AGENT_FOLLOWUP_RUNTIME_DIR": str(
                        self._agent_followup_runtime_dir
                    ),
                }
            )
        for index, arg in enumerate(command_argv):
            env[f"FOCUS_AGENT_COMMAND_ARG_{index}"] = arg
        if os.path.sep in command_argv[0]:
            executable_dir = str(Path(command_argv[0]).parent)
            env["PATH"] = executable_dir + os.pathsep + env.get("PATH", "")
        argv = ["bash", str(wrapper)]
        cwd = str(root)
        self._agent_spawn_cancel = Gio.Cancellable()
        try:
            env.update(TERM="xterm-256color", COLORTERM="truecolor",
                       COLORFGBG="15;0" if Adw.StyleManager.get_default().get_dark() else "0;15")
            terminal.spawn_async(
                Vte.PtyFlags.DEFAULT,
                cwd,
                argv,
                [f"{key}={value}" for key, value in env.items()],
                GLib.SpawnFlags.DEFAULT,
                None,
                None,
                -1,
                self._agent_spawn_cancel,
                self._on_agent_terminal_spawned,
                (workspace, run_id),
            )
        except Exception as exc:  # noqa: BLE001
            self._stop_agent_terminal()
            shutil.rmtree(workspace, ignore_errors=True)
            self._ai_transient_toast(f"Unable to start embedded Agent: {exc}")
            return

        self._agent_terminal_active = True
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_AGENT_QA)
        self._set_agent_subview(AGENT_SUBVIEW_SESSION)
        self._update_ai_status(
            "Agent is researching the record…",
            spinning=True,
        )
        terminal.grab_focus()

    def _on_agent_terminal_spawned(
        self,
        terminal: Any,
        pid: int,
        error: GLib.Error | None,
        launch: tuple[Path, str],
    ) -> None:
        workspace, run_id = launch
        if terminal is not self._agent_terminal or run_id != self._agent_run_id:
            if error is None and pid > 0:
                self._terminate_agent_child(pid)
            shutil.rmtree(workspace, ignore_errors=True)
            return
        self._agent_spawn_cancel = None
        if error is not None:
            self._stop_agent_terminal()
            shutil.rmtree(workspace, ignore_errors=True)
            self._update_ai_status("Unable to start the Agent.", spinning=False)
            self._ai_transient_toast(f"Unable to start embedded Agent: {error.message}")
            return
        self._agent_terminal_pid = int(pid)
        self._clear_agent_answer()
        self._start_agent_answer_polling()

    def _on_agent_terminal_child_exited(self, terminal: Any, _status: int, workspace: Path) -> None:
        # Also clean up if the wrapper could not run its own EXIT trap.
        shutil.rmtree(workspace, ignore_errors=True)
        if terminal is not self._agent_terminal or not self._agent_terminal_active:
            return
        self._cancel_skill_launch()
        self._agent_terminal_active = False
        self._agent_terminal_pid = None
        self._agent_workspace_path = None
        self._agent_question_queue = []
        self._agent_followup_pending = False
        self._invalidate_agent_followup()
        remove_followup_runtime(self._agent_followup_runtime_dir)
        self._agent_followup_runtime_dir = None
        if self._agent_answer_poll_id is not None:
            GLib.source_remove(self._agent_answer_poll_id)
            self._agent_answer_poll_id = None
        self._poll_agent_answer()
        self._sync_agent_session_widget_visibility()
        self._queue_embedded_ai_panel_height_update()
        if self._agent_answer_has_content():
            message = self._agent_answer_status or "Final answer ready."
        else:
            message = "Agent session ended without a final answer."
        self._update_ai_status(message, spinning=False)

    def _on_agent_terminal_style_changed(self, *_args: object) -> None:
        if self._agent_terminal is not None:
            _apply_focus_terminal_theme(self._agent_terminal)

    def _on_agent_terminal_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        terminal = self._agent_terminal
        if Vte is None or terminal is None:
            return False
        required_modifiers = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        if state & required_modifiers != required_modifiers:
            return False
        if keyval in (Gdk.KEY_C, Gdk.KEY_c):
            terminal.copy_clipboard_format(Vte.Format.TEXT)
            return True
        if keyval in (Gdk.KEY_V, Gdk.KEY_v):
            terminal.paste_clipboard()
            return True
        return False

    @staticmethod
    def _terminate_agent_child(pid: int) -> None:
        try:
            # VTE starts a new session for the wrapper. Stop Pi as well as Bash,
            # so an in-flight provider turn cannot outlive a replaced session.
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    def _stop_agent_terminal(self) -> None:
        self._cancel_skill_launch()
        if self._agent_spawn_cancel is not None:
            self._agent_spawn_cancel.cancel()
            self._agent_spawn_cancel = None
            if self._agent_workspace_path is not None:
                shutil.rmtree(self._agent_workspace_path, ignore_errors=True)
        self._agent_workspace_path = None
        pid = self._agent_terminal_pid if self._agent_terminal_active else None
        self._agent_terminal_active = False
        self._agent_terminal_pid = None
        if pid is not None:
            self._terminate_agent_child(pid)
        self._agent_research_pin = None
        self._agent_question_queue = []
        self._agent_followup_pending = False
        self._invalidate_agent_followup()
        remove_followup_runtime(self._agent_followup_runtime_dir)
        self._agent_followup_runtime_dir = None
        self._stop_agent_answer_polling()
        self._cleanup_agent_answer_artifact()
        self._sync_agent_session_widget_visibility()
        self._update_ai_status("", spinning=False)
        self._queue_embedded_ai_panel_height_update()

    def _submit_speech_agent_question(self) -> None:
        settings = load_ai_settings()
        raw_path = settings.speech_agent_source_file.strip()
        if not raw_path:
            self._ai_transient_toast("Set the speech-to-text question file in Settings.")
            self._ensure_ai_panel_visible()
            return
        source_path = Path(raw_path).expanduser().resolve(strict=False)
        if not source_path.exists() or not source_path.is_file():
            self._ai_transient_toast(f"Speech question file not found: {source_path}")
            self._ensure_ai_panel_visible()
            return
        try:
            raw_question = source_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            self._ai_transient_toast(f"Could not read speech question file: {exc}")
            self._ensure_ai_panel_visible()
            return
        question = _normalize_speech_agent_question_text(raw_question)
        if not question:
            self._ai_transient_toast("Speech question file is empty.")
            self._ensure_ai_panel_visible()
            return
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_AGENT_QA)
        if self._agent_question_entry:
            self._agent_question_entry.set_text(question)
        self._launch_agent_question()

    def _submit_speech_agent_followup(self) -> None:
        settings = load_ai_settings()
        raw_path = settings.speech_agent_source_file.strip()
        if not raw_path:
            self._ai_transient_toast(
                "Set the speech-to-text question file in Settings."
            )
            self._focus_agent_followup_entry()
            return
        source_path = Path(raw_path).expanduser().resolve(strict=False)
        if not source_path.exists() or not source_path.is_file():
            self._ai_transient_toast(f"Speech question file not found: {source_path}")
            self._focus_agent_followup_entry()
            return
        try:
            raw_question = source_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            self._ai_transient_toast(f"Could not read speech question file: {exc}")
            self._focus_agent_followup_entry()
            return
        question = _normalize_speech_agent_question_text(raw_question)
        if not question:
            self._ai_transient_toast("Speech question file is empty.")
            self._focus_agent_followup_entry()
            return
        self._focus_agent_followup_entry()
        if not self._agent_followup_session_active():
            self._set_agent_followup_message(
                "Follow-ups are unavailable until a live Agent session starts."
            )
            return
        if self._agent_displayed_is_saved:
            self._set_agent_followup_message(
                "Return to Latest Answer before submitting a follow-up."
            )
            return
        if self._agent_followup_pending:
            self._set_agent_followup_message(
                "Agent is still working; press Enter when it finishes."
            )
            return
        if text_transport_error(question):
            self._set_agent_followup_message(
                "That follow-up question is too long to send."
            )
            return
        # A new spoken question replaces whatever the field currently holds,
        # matching how the initial-question field behaves.
        entry = self._agent_followup_entry
        if entry is not None:
            entry.set_text(question)
        self._submit_agent_followup(question)

    def _find_summary_in_dir(
        self,
        label: str,
        candidates: tuple[str, ...],
        keywords: tuple[str, ...],
        *,
        show_toast: bool = True,
    ) -> Path | None:
        summaries_dir = self.input_dir / SUMMARY_DIR_NAME
        if not summaries_dir.exists():
            if show_toast:
                self._ai_transient_toast(f"Summaries folder not found: {summaries_dir}")
            return None
        matches: list[Path] = []
        try:
            for name in candidates:
                path = summaries_dir / name
                if _is_eligible_summary_file(path):
                    matches.append(path)
            for item in summaries_dir.iterdir():
                if not item.is_file():
                    continue
                if item.suffix.lower() not in SUMMARY_TEXT_EXTENSIONS:
                    continue
                lowered = item.name.casefold()
                if any(keyword in lowered for keyword in keywords):
                    if _is_eligible_summary_file(item):
                        matches.append(item)
        except OSError as exc:  # noqa: BLE001
            if show_toast:
                self._ai_transient_toast(f"Could not read summaries folder: {exc}")
            return None
        if matches:
            return sorted(set(matches), key=_summary_file_priority)[0]
        if show_toast:
            self._ai_transient_toast(f"{label} summary not found in {summaries_dir}")
        return None

    def _load_summary_from_manifest(
        self,
        label: str,
        manifest_path: Path,
        file_keys: str | tuple[str, ...],
        source: str,
    ) -> None:
        self._ensure_ai_panel_visible()
        self._set_ai_view(AI_VIEW_FILE)
        manifest = _read_manifest_file(manifest_path)
        if not manifest:
            self._ai_transient_toast(f"{label} summary manifest not found: {manifest_path}")
            return
        files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
        keys = (file_keys,) if isinstance(file_keys, str) else file_keys
        summary_path: Path | None = None
        for file_key in keys:
            summary_path = _path_from_manifest(files.get(file_key), manifest_path.parent)
            if summary_path and summary_path.exists():
                break
        if not summary_path:
            self._ai_transient_toast(f"{label} summary not listed in manifest: {manifest_path}")
            return
        if not summary_path.exists():
            self._ai_transient_toast(f"{label} summary file not found: {summary_path}")
            return
        self._load_summary_from_path(summary_path, source=source)

    def _find_summary_in_manifest(
        self,
        manifest_path: Path | None,
        file_keys: tuple[str, ...],
    ) -> Path | None:
        if not manifest_path:
            return None
        manifest = _read_manifest_file(manifest_path)
        files = (
            manifest.get("files")
            if isinstance(manifest, dict) and isinstance(manifest.get("files"), dict)
            else {}
        )
        for file_key in file_keys:
            summary_path = _path_from_manifest(files.get(file_key), manifest_path.parent)
            if summary_path and _is_eligible_summary_file(summary_path):
                return summary_path
        return None

    def _find_preferred_summary_path(
        self,
        label: str,
        manifest_path: Path | None,
        file_keys: tuple[str, ...],
        candidates: tuple[str, ...],
        keywords: tuple[str, ...],
        *,
        show_toast: bool = True,
    ) -> Path | None:
        # An eligible current per-kind final summary (the ``summarized_*``
        # manifest reference) wins immediately; directory sorting cannot
        # displace it. Otherwise legacy manifest references and directory
        # candidates are ranked organized < ordinary < consolidated.
        current_keys = tuple(
            key for key in file_keys if _summary_manifest_key_tier(key) == 0
        )
        current_summary = self._find_summary_in_manifest(manifest_path, current_keys)
        if current_summary:
            return current_summary
        ranked: list[tuple[int, str, Path]] = []
        for key in file_keys:
            tier = _summary_manifest_key_tier(key)
            if tier == 0:
                continue
            legacy_summary = self._find_summary_in_manifest(manifest_path, (key,))
            if legacy_summary:
                ranked.append((tier, legacy_summary.name.casefold(), legacy_summary))
                break
        directory_summary = self._find_summary_in_dir(
            label,
            candidates,
            keywords,
            show_toast=show_toast and not ranked,
        )
        if directory_summary:
            priority = _summary_file_priority(directory_summary)
            ranked.append((priority[0], priority[1], directory_summary))
        if not ranked:
            return None
        ranked.sort(key=lambda entry: (entry[0], entry[1]))
        return ranked[0][2]

    def _on_minutes_summary_clicked(self, _button: Gtk.Button) -> None:
        self._open_case_tool_summary(SUMMARY_SOURCE_MINUTES)

    def _on_hearing_summary_clicked(self, _button: Gtk.Button) -> None:
        self._open_case_tool_summary(SUMMARY_SOURCE_HEARING)

    def _on_reports_summary_clicked(self, _button: Gtk.Button) -> None:
        self._open_case_tool_summary(SUMMARY_SOURCE_REPORTS)

    def _on_motions_summary_clicked(self, _button: Gtk.Button) -> None:
        self._open_case_tool_summary(SUMMARY_SOURCE_MOTIONS)

    def _auto_load_summary_file(self, *, preferred_source: str | None = None) -> None:
        if self._auto_loading_summary:
            return
        self._auto_loading_summary = True
        try:
            if self._summary_has_text() and not self._cached_summary_is_ineligible():
                return
            sources = [SUMMARY_SOURCE_HEARING, SUMMARY_SOURCE_REPORTS,
                       SUMMARY_SOURCE_MOTIONS, SUMMARY_SOURCE_MINUTES]
            if preferred_source in sources:
                sources.remove(preferred_source)
                sources.insert(0, preferred_source)
            for source in sources:
                result = self._summary_availability(source)
                if result.available:
                    self._load_summary_from_path(result.path, allow_auto=True, source=source, show_toast=False)
                    return
        finally:
            self._auto_loading_summary = False

    def _set_summary_text(self, text: str, *, switch_view: bool = True) -> None:
        self._summary_raw = text or ""
        if self._summary_buffer:
            self._apply_summary_links(text or "")
        self._refresh_summary_search(reset_active=True)
        self._refresh_summary_actions_state()
        self._show_summary_view(switch_view=switch_view)
        self._queue_embedded_ai_panel_height_update()

    def _load_summary_edition_for(
        self, path: Path, source: str | None
    ) -> SummaryEdition | None:
        """Load a validated page-matched edition, or None for legacy mode."""
        if source is None:
            source = self._infer_summary_source(path)
        manifest_path = _find_manifest_near_path(self.input_dir)
        manifest_files: dict[str, Any] | None = None
        manifest_dir = self.input_dir
        if manifest_path:
            manifest_dir = manifest_path.parent
            manifest = _read_manifest_file(manifest_path)
            files = manifest.get("files")
            if isinstance(files, dict):
                manifest_files = files
        try:
            return load_summary_edition(
                focus_source=source,
                summary_path=path,
                bundle_root=self.input_dir,
                manifest_files=manifest_files,
                manifest_dir=manifest_dir,
            )
        except SummaryEditionError:
            return None
        except OSError:
            return None

    def _summary_is_paged(self) -> bool:
        return self._summary_edition is not None

    def _display_summary_page(
        self,
        page_number: int,
        *,
        switch_view: bool = False,
        scroll_top: bool = True,
    ) -> None:
        edition = self._summary_edition
        if edition is None or not edition.page_count:
            return
        page = min(max(1, page_number), edition.page_count)
        self._summary_edition_page = page
        state = self._current_view_state()
        state.summary_current_page = page
        state.summary_edition_sha256 = edition.pdf_sha256
        if edition.has_quote_spans:
            # Schema v2 editions: apply the validated bold quote and
            # page-link spans directly to the exact display text.
            display = render_page_display(edition, page)
            self._summary_raw = display.text
            if self._summary_buffer:
                self._apply_structured_summary_page(display)
        else:
            page_text = with_paragraph_spacing(render_page_text(edition, page), minute_entries=edition.kind == "minutes")
            self._summary_raw = page_text
            if self._summary_buffer:
                self._apply_summary_links(page_text)
        self._refresh_summary_actions_state()
        self._update_summary_page_controls()
        self._apply_summary_search_highlights()
        if scroll_top and self._summary_view and self._summary_buffer:
            start_iter = self._summary_buffer.get_start_iter()
            self._summary_view.scroll_to_iter(start_iter, 0.0, True, 0.0, 0.0)
        if switch_view:
            self._show_summary_view(switch_view=True)

    def _update_summary_page_controls(self) -> None:
        paged = self._summary_is_paged()
        if self._summary_progress_label:
            self._summary_progress_label.set_visible(not paged)
        for widget in (
            self._summary_prev_page_button,
            self._summary_page_entry,
            self._summary_page_total_label,
            self._summary_next_page_button,
            self._summary_open_pdf_button,
        ):
            if widget:
                widget.set_visible(paged)
        if not paged or self._summary_edition is None:
            return
        total = self._summary_edition.page_count
        if self._summary_page_entry:
            self._summary_page_entry.set_text(str(self._summary_edition_page))
        if self._summary_page_total_label:
            self._summary_page_total_label.set_text(f"of {total}")
        if self._summary_prev_page_button:
            self._summary_prev_page_button.set_sensitive(self._summary_edition_page > 1)
        if self._summary_next_page_button:
            self._summary_next_page_button.set_sensitive(
                self._summary_edition_page < total
            )

    def _on_summary_prev_page_clicked(self, _button: Gtk.Button | None) -> None:
        if not self._summary_is_paged():
            return
        self._display_summary_page(self._summary_edition_page - 1)

    def _on_summary_next_page_clicked(self, _button: Gtk.Button | None) -> None:
        if not self._summary_is_paged():
            return
        self._display_summary_page(self._summary_edition_page + 1)

    def _on_summary_page_entry_activate(self, entry: Gtk.Entry) -> None:
        if not self._summary_is_paged():
            return
        raw = entry.get_text().strip()
        try:
            requested = int(raw)
        except ValueError:
            self._ai_transient_toast("Enter a summary page number.")
            self._update_summary_page_controls()
            return
        assert self._summary_edition is not None
        if requested < 1 or requested > self._summary_edition.page_count:
            self._ai_transient_toast(
                f"Page {requested} is outside this summary (1–{self._summary_edition.page_count})."
            )
            self._update_summary_page_controls()
            return
        self._display_summary_page(requested)

    def _on_summary_open_pdf_clicked(self, _button: Gtk.Button | None) -> None:
        self._open_page_matched_pdf()

    def _open_page_matched_pdf(self) -> bool:
        """Revalidate and open the canonical summary PDF; True when opened."""
        if not self._summary_loaded_path:
            self._ai_transient_toast("No summary file is loaded.")
            return False
        edition = self._load_summary_edition_for(
            self._summary_loaded_path, self._summary_active_source
        )
        if edition is None:
            self._ai_transient_toast(
                "The page-matched PDF is unavailable; the summary changed or the edition is missing."
            )
            return False
        pdf_path = edition.pdf_path
        try:
            launched = Gio.AppInfo.launch_default_for_uri(
                pdf_path.resolve().as_uri(), None
            )
        except Exception as exc:  # noqa: BLE001
            self._ai_transient_toast(
                f"No PDF viewer is available. Open the summary PDF at: {pdf_path.resolve()} ({exc})"
            )
            return False
        if not launched:
            self._ai_transient_toast(
                f"No PDF viewer is available. Open the summary PDF at: {pdf_path.resolve()}"
            )
            return False
        self._ai_transient_toast(f"Opened page-matched PDF: {pdf_path.name}")
        return True

    def _load_summary_from_path(
        self,
        path: Path,
        *,
        allow_auto: bool = False,
        source: str | None = None,
        show_toast: bool = True,
    ) -> None:
        if self._auto_loading_summary and not allow_auto:
            # Prevent re-entry if an auto load is already in progress.
            return
        target = path.expanduser()
        resolved = target.resolve(strict=False)
        source = source or self._infer_summary_source(resolved)
        result = inspect_summary(resolved, source, case_name=_read_case_name(self.input_dir) or "")
        if not result.available:
            if show_toast:
                self._ai_transient_toast(f"Summary unavailable ({result.status}): {resolved.name}")
            return
        if not resolved.exists() or not resolved.is_file():
            self._ai_transient_toast(f"File not found: {resolved}")
            return
        try:
            text = resolved.read_bytes().decode('utf-8')
        except (OSError, UnicodeError) as exc:  # noqa: BLE001
            self._ai_transient_toast(f"Could not read {resolved.name}: {exc}")
            return
        state = self._current_view_state()
        same_summary = state.summary_loaded_path == resolved
        if same_summary:
            if self._ai_active_view == AI_VIEW_FILE:
                self._capture_summary_scroll_position()
            if (
                state.summary_scroll_fraction is not None
                and not self._summary_is_paged()
            ):
                self._prepare_summary_scroll_restore(state.summary_scroll_fraction)
        else:
            self._cancel_pending_summary_scroll_restore()
            state.summary_scroll_fraction = None
        self._summary_loaded_path = resolved
        if source is None:
            source = self._infer_summary_source(resolved)
        self._set_summary_active_source(source)
        state.summary_loaded_path = resolved
        state.summary_active_source = source
        self._load_quotation_navigation(resolved)
        self._summary_edition = self._load_summary_edition_for(resolved, source)
        if self._summary_is_paged():
            assert self._summary_edition is not None
            if (
                same_summary
                and state.summary_current_page
                and state.summary_edition_sha256 == self._summary_edition.pdf_sha256
            ):
                initial_page = state.summary_current_page
            else:
                initial_page = self._summary_bookmark_page(resolved) or 1
            self._display_summary_page(initial_page, switch_view=not allow_auto)
            # Recompute page-aware matches for the newly loaded edition;
            # the search entry text persists across summaries.
            self._refresh_summary_search(reset_active=True)
        else:
            state.summary_current_page = None
            state.summary_edition_sha256 = None
            self._set_summary_text(text, switch_view=not allow_auto)
        self._restore_summary_position(resolved)
        self._update_ai_status("", spinning=False)
        if show_toast:
            self._ai_transient_toast(f"Loaded {resolved.name}")
        if not allow_auto:
            self._ensure_ai_panel_visible()

    def _update_ai_status(self, text: str, spinning: bool) -> None:
        display_text = text.strip() or self._case_tool_description()
        if self._ai_status_label:
            self._ai_status_label.set_text(display_text)
            self._ai_status_label.set_tooltip_text(display_text)
        if self._ai_spinner:
            self._ai_spinner.set_spinning(spinning)
            self._ai_spinner.set_visible(spinning)

    def _edge_flash(self) -> None:
        if not self.win:
            return
        win = self.win
        if self._edge_flash_source_id is not None:
            GLib.source_remove(self._edge_flash_source_id)
            self._edge_flash_source_id = None
        win.remove_css_class("accent")
        win.add_css_class("accent")
        self._edge_flash_source_id = GLib.timeout_add(120, self._edge_flash_reset)

    def _edge_flash_reset(self) -> bool:
        self._edge_flash_source_id = None
        if self.win:
            self.win.remove_css_class("accent")
        return False

    def _transient_toast(
        self,
        text: str,
        *,
        window: Adw.ApplicationWindow | None = None,
    ) -> None:
        target_window = window or self.win
        if target_window is None:
            return
        toast = Adw.Toast.new(text)
        overlay = self._ensure_toast_overlay(target_window)
        overlay.add_toast(toast)

    def _ai_transient_toast(self, text: str) -> None:
        self._transient_toast(text, window=self._get_ai_host_window())

    def _ensure_toast_overlay(self, window: Adw.ApplicationWindow) -> Adw.ToastOverlay:
        content = window.get_content()
        if isinstance(content, Adw.ToastOverlay):
            return content
        overlay = Adw.ToastOverlay()
        if content is not None:
            window.set_content(None)
            overlay.set_child(content)
        window.set_content(overlay)
        return overlay



def _prepare_cli_input_dir(raw_path: str) -> Path:
    target = Path(raw_path).expanduser().resolve(strict=False)
    if not target.exists() or not target.is_dir():
        _cli_error(f"Input directory not found: {target}")
    normalized = _normalize_input_dir(target)
    if not normalized.exists() or not normalized.is_dir():
        _cli_error(f"Input directory not found: {normalized}")
    layout = _resolve_record_layout(normalized)
    text_dir = layout.text_dir
    if not text_dir.exists() or not text_dir.is_dir():
        _cli_error(f"Text pages directory not found: {text_dir}")
    return normalized


def _cli_error(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)



def run(input_dir: Path | None = None) -> int:
    input_override: Path | None = None
    if input_dir is not None:
        input_override = _prepare_cli_input_dir(str(input_dir))
    app = Focus(input_override=input_override)
    args = [sys.argv[0]]
    if input_override is not None:
        args.append(str(input_override))
    return int(app.run(args))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    input_dir: Path | None = None
    if args:
        first = args[0]
        if first in {"-h", "--help"}:
            print("Usage: focus [DIRECTORY]")
            print("Provide DIRECTORY to override the configured record root.")
            return 0
        if len(args) > 1:
            print("Only one directory argument is supported.", file=sys.stderr)
            return 2
        input_dir = Path(first)
    return run(input_dir=input_dir)


if __name__ == "__main__":
    raise SystemExit(main())
