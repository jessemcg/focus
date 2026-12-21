import shlex
from pathlib import Path

from focus.core import (
    ACTION_OBJECT_PATH,
    APPLICATION_ID,
    _action_command,
    _normalize_speech_agent_question_text,
    focus_command_items,
)


def test_action_command_formats_gapplication_activate_call() -> None:
    command = _action_command("focus_grep")

    assert shlex.split(command) == [
        "gdbus",
        "call",
        "--session",
        "--dest",
        APPLICATION_ID,
        "--object-path",
        ACTION_OBJECT_PATH,
        "--method",
        "org.gtk.Actions.Activate",
        "focus_grep",
        "[]",
        "{}",
    ]


def test_focus_command_items_cover_shortcut_actions_once() -> None:
    action_names = [command.action_name for command in focus_command_items()]

    assert len(action_names) == len(set(action_names))
    assert action_names == [
        "prev",
        "next",
        "first",
        "last",
        "focus_page_number",
        "toggle_show_image",
        "focus_grep",
        "grep_next_hit",
        "grep_prev_hit",
        "insert_current_page_citation",
        "insert_page_citation_range",
        "focus_agent_question",
        "submit_speech_agent_question",
        "focus_agent_followup",
        "submit_speech_agent_followup",
        "show_shortcuts",
    ]


def test_find_record_text_uses_open_record_and_preserves_empty_search() -> None:
    from unittest.mock import Mock
    from focus.app import Focus, GLib

    app = Mock(pages=[])
    value = GLib.Variant("s", "  clerk's\n  copy  ")
    Focus._on_find_record_text(app, None, value)
    app.pages = [1, 2]
    Focus._on_find_record_text(app, None, GLib.Variant("s", " \n"))
    app._apply_grep.assert_not_called()
    app._set_grep_entry_text.assert_not_called()
    app.win.present.assert_not_called()
    Focus._on_find_record_text(app, None, value)
    app._set_grep_entry_text.assert_called_once_with("clerk's copy")
    app._apply_grep.assert_called_once_with("clerk's copy")
    app.win.present.assert_called_once_with()


def test_removed_vector_question_actions_and_loaders_are_absent() -> None:
    project = Path(__file__).resolve().parents[1]
    app_source = (project / "focus/app.py").read_text(encoding="utf-8")
    settings_source = (project / "focus/ui/settings.py").read_text(encoding="utf-8")

    for obsolete in (
        "focus_rag_question",
        "submit_speech_rag_question",
        "_start_rag_question",
        "_load_rag_resources",
        "RAG Audit",
    ):
        assert obsolete not in app_source
        assert obsolete not in settings_source


def test_normalize_speech_agent_question_text_trims_and_collapses_whitespace() -> None:
    assert (
        _normalize_speech_agent_question_text("  What happened\n\nat   the hearing?  ")
        == "What happened at the hearing?"
    )


def test_normalize_speech_agent_question_text_preserves_punctuation_and_case() -> None:
    assert (
        _normalize_speech_agent_question_text('Did Mother say, "I object"?')
        == 'Did Mother say, "I object"?'
    )


def test_normalize_speech_agent_question_text_empty_input() -> None:
    assert _normalize_speech_agent_question_text(" \n\t ") == ""
