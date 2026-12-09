"""Native settings with fabricated preferences and model adapters."""
import tempfile
import unittest
from pathlib import Path
from focus.research_skills import SkillPreferences, read_preferences, save_preferences
from unittest.mock import Mock, patch
from focus import core
from focus.ui import settings as ui
from focus.ui.settings_navigation import descendants


class UnifiedSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not ui.Gtk.init_check():
            raise unittest.SkipTest("GTK display unavailable")
        ui.Adw.init()
        cls.app = ui.Adw.Application(application_id="org.synthetic.Focus.SettingsTests")
        cls.app.register(None)

    def window(self):
        app = self.app
        app.get_font_preferences = lambda: (12, 12, 12)
        app.get_record_font_family_name = lambda: ui.RECORD_FONT_FAMILY_OPTIONS[0][0]
        app.update_font_sizes = Mock()
        app.on_ai_settings_saved = Mock()
        with patch.object(ui, "current_project_pi_model", return_value=("synthetic", "saved")), \
             patch.object(ui, "current_project_pi_thinking_level", return_value="medium"), \
             patch.object(ui, "load_ai_settings", return_value=ui.AiSettings(speech_agent_source_file="/synthetic/speech", grep_highlight_color=ui.DEFAULT_MATCH_COLOR, search_highlight_color=ui.DEFAULT_SEARCH_HIGHLIGHT_COLOR)), \
             patch.object(ui.AiSettingsWindow, "_load_pi_models"):
            w = ui.AiSettingsWindow(app)
        w.present()
        self.addCleanup(w.destroy)
        return w

    @staticmethod
    def highlights(w):
        return next(widget for widget in descendants(w._navigation.pages["home"])
                    if isinstance(widget, ui.Adw.ExpanderRow) and widget.get_title() == "Highlights")

    @staticmethod
    def set_grep_color(w, value):
        w._set_color_control_value(w._grep_highlight_color_control, value, ui.DEFAULT_MATCH_COLOR)
        return w._read_color_control_value(w._grep_highlight_color_control, ui.DEFAULT_MATCH_COLOR)

    def test_skills_folders_and_development_update_row(self):
        w = self.window()
        row = w._app_update.row
        self.assertEqual(row.get_title(), "App updates")
        bundled = row.get_prev_sibling()
        self.assertEqual(bundled.get_title(), "Bundled Agent Skills")
        self.assertEqual(bundled.get_prev_sibling().get_title(), "Agent")
        with patch.object(ui.Gio.AppInfo, 'launch_default_for_uri_async') as launch, tempfile.TemporaryDirectory() as folder:
            bundled.get_activatable_widget().emit('clicked')
            self.assertEqual(launch.call_args.args[0], (ui.FOCUS_PI_PROJECT_DIR / 'skills').as_uri())
            w._set_skill_draft(SkillPreferences(folder=folder))
            self.assertTrue(w.skill_open_button.get_visible())
            w.skill_open_button.emit('clicked')
            self.assertEqual(launch.call_args.args[0], Path(folder).as_uri())
            w._clear_skill_folder(None)
            self.assertFalse(w.skill_open_button.get_visible())
        self.assertFalse(w._app_update.button.get_sensitive())
        self.assertIn("GitHub installer", row.get_subtitle())

    def test_transcript_view_draft_failure_retry_and_discard(self):
        w = self.window()
        row = w._transcript_view_row
        self.assertEqual(row.get_title(), "Reporter’s transcript view")
        self.assertEqual([row.get_model().get_string(i) for i in range(2)], ["Readable", "Original"])
        self.assertEqual(row.get_selected(), 0)
        baseline = w._session.baseline
        row.set_selected(1)
        w._ai_font_size_row.set_value(19)
        self.app.on_ai_settings_saved.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.mkdir()
            with patch.object(core, "CONFIG_FILE", path), patch.object(w, "_show_status_toast") as status:
                w._navigation.save_buttons["home"].emit("clicked")
                self.assertIn("Save failed: Focus settings:", status.call_args.args[0])
                self.assertEqual(w._session.baseline, baseline)
                self.assertEqual(row.get_selected(), 1)
                self.app.update_font_sizes.assert_not_called()
                self.app.on_ai_settings_saved.assert_not_called()
                path.rmdir()
                w._navigation.save_buttons["home"].emit("clicked")
                self.assertEqual(core.load_ai_settings().transcript_view, "original")
                self.assertEqual(core.load_font_preferences()[1], 19)
                self.assertEqual(w._session.baseline, w._draft_snapshot())
                self.assertTrue(w.get_visible())
                row.set_selected(0)
                self.assertTrue(w._on_settings_close_request())
                w._session.dialog.response("discard")
                self.assertEqual(core.load_ai_settings().transcript_view, "original")
        self.app.on_ai_settings_saved.assert_called_once()
        self.assertEqual(self.app.on_ai_settings_saved.call_args.args[0].transcript_view, "original")
        self.assertFalse(self.app.update_font_sizes.call_args.kwargs["persist"])

    def test_refresh_error_and_unavailable_catalog_retain_unsaved_identity(self):
        w = self.window()
        models = [ui.PiModel("synthetic", "saved", "Saved"), ui.PiModel("synthetic", "other", "Other")]
        w._finish_pi_model_load(0, models, "", ("synthetic", "saved"), "medium")
        w.pi_model_row.set_selected(1)
        desired = w._selected_pi_model().settings_key
        w._finish_pi_model_load(0, [], "synthetic offline", desired, "medium")
        self.assertEqual(w._selected_pi_model().settings_key, desired)
        self.assertTrue(w._pi_model_selection_changed)
        w._finish_pi_model_load(0, [models[0]], "", desired, "medium")
        self.assertEqual(w._selected_pi_model().settings_key, desired)
        options = w._pi_model_options
        w._finish_pi_model_load(-1, [], "stale", None, "medium")
        self.assertIs(w._pi_model_options, options)
        w._pi_model_closed = True
        w._finish_pi_model_load(0, [], "late", None, "medium")
        self.assertIs(w._pi_model_options, options)

    def test_skill_only_save_retains_agent_file_and_catalog_failure_retains_draft(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FOCUS_CONFIG_DIR": directory}):
            config = Path(directory)
            pi_path = config / "pi/settings.json"
            pi_path.parent.mkdir()
            ordinary = b'{"defaultProvider":"synthetic", "defaultModel":"saved"}\n'
            pi_path.write_bytes(ordinary)
            w = self.window()
            model = ui.PiModel("synthetic", "standard", "Same display name")
            w._finish_pi_model_load(0, [model], "", ("synthetic", "saved"), "medium")
            self.assertFalse(w.skill_model_row.get_visible())
            w._set_skill_draft(SkillPreferences(str(config / "skills")))
            self.assertTrue(w.skill_model_row.get_visible())
            self.assertIn("synthetic / standard", w.skill_model_row.get_model().get_string(1))
            w.skill_model_row.set_selected(1)
            w.skill_effort_row.set_selected(w._skill_effort_options.index("low"))
            draft = w._skill_draft
            self.assertEqual(draft, SkillPreferences(str(config / "skills"), model.settings_key, "low"))
            w._finish_pi_model_load(0, [], "synthetic offline", ("synthetic", "saved"), "medium")
            self.assertIn("synthetic offline", w.skill_model_row.get_subtitle())
            self.assertEqual(w._skill_draft, draft)
            self.assertEqual(w._skill_model_options[w.skill_model_row.get_selected()], model.settings_key)
            self.assertEqual(read_preferences(), (SkillPreferences(), "missing"))
            with patch.object(ui, "save_ai_settings") as general, patch.object(ui, "save_project_pi_runtime") as save_model:
                w._on_save_clicked(None)
            general.assert_not_called()
            save_model.assert_not_called()
            self.assertEqual(pi_path.read_bytes(), ordinary)
            self.assertEqual(read_preferences()[0], draft)
            w._clear_skill_folder(w.skill_clear_button)
            self.assertFalse(w.skill_model_row.get_visible())
            self.assertTrue(w._on_settings_close_request())
            w._session.dialog.response("discard")
            self.assertEqual(read_preferences()[0], draft)

    def test_stale_skills_save_preserves_its_draft_but_general_save_advances(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"FOCUS_CONFIG_DIR": directory}):
            w = self.window()
            newer = SkillPreferences(str(Path(directory) / "another-writer"))
            save_preferences(newer, "missing")
            draft = SkillPreferences(str(Path(directory) / "retained-draft"))
            w._set_skill_draft(draft)
            w._ai_font_size_row.set_value(19)
            with patch.object(ui, "save_ai_settings"), patch.object(w, "_show_status_toast") as status:
                w._on_save_clicked(None)
            self.assertIn("Saved Focus settings", status.call_args.args[0])
            self.assertIn("stale_settings", status.call_args.args[0])
            self.assertEqual(w._draft_snapshot()[:2], w._session.baseline[:2])
            self.assertEqual(w._session.baseline[-1], SkillPreferences())
            self.assertEqual(w._skill_draft, draft)
            self.assertEqual(read_preferences()[0], newer)

    def test_highlights_has_only_retained_color_rows(self):
        w = self.window()
        self.assertEqual(set(w._navigation.pages), {"home"})
        self.assertEqual(set(w._navigation.save_buttons), {"home"})
        highlights = self.highlights(w)
        titles = [row.get_title() for row in descendants(highlights)
                  if isinstance(row, ui.Adw.PreferencesRow)]
        self.assertEqual(set(titles), {"Highlights", "Grep Highlight Color", "Search Highlight Color"})
        self.assertFalse(any(isinstance(widget, ui.Gtk.TextView)
                             for widget in descendants(highlights)))
        self.assertFalse(hasattr(w, "_highlight_phrases_buffer"))
        self.assertFalse(hasattr(w, "_phrase_highlight_color_control"))

    def test_highlights_save_fail_repeat_and_close(self):
        w = self.window()
        nav = w._navigation
        highlights = self.highlights(w)
        highlights.set_expanded(True)
        draft_color = self.set_grep_color(w, "#ff0000")
        highlights.set_expanded(False)
        w._ai_font_size_row.set_value(15)
        baseline = w._session.baseline
        with patch.object(ui, "save_ai_settings", side_effect=OSError("synthetic failure")), \
             patch.object(w, "_show_status_toast") as status:
            nav.save_buttons["home"].emit("clicked")
        self.assertIn("drafts are retained", status.call_args.args[0])
        self.assertEqual(w._session.baseline, baseline)
        self.assertEqual(
            w._read_color_control_value(w._grep_highlight_color_control, ui.DEFAULT_MATCH_COLOR),
            draft_color,
        )
        with patch.object(ui, "save_ai_settings") as save:
            nav.save_buttons["home"].emit("clicked")
            self.assertEqual(save.call_args.args[0].grep_highlight_color, draft_color)
            self.app.update_font_sizes.assert_called_once()
            self.assertEqual(self.app.update_font_sizes.call_args.kwargs["ai_font_size_pt"], 15)
            self.assertTrue(w.get_visible())
            self.assertEqual(nav.view.get_visible_page().get_tag(), "home")
            self.assertEqual(w._session.baseline, w._draft_snapshot())
            highlights.set_expanded(True)
            self.assertEqual(
                w._read_color_control_value(w._grep_highlight_color_control, ui.DEFAULT_MATCH_COLOR),
                draft_color,
            )
            nav.save_buttons["home"].emit("clicked")
            self.assertEqual(save.call_count, 2)
            second_color = self.set_grep_color(w, "#00ff00")
            nav.save_buttons["home"].emit("clicked")
            self.assertEqual(save.call_args.args[0].grep_highlight_color, second_color)
            self.assertEqual(w._session.baseline, w._draft_snapshot())
        unsaved_color = self.set_grep_color(w, "#0000ff")
        self.assertTrue(w._on_settings_close_request())
        self.assertFalse(w._pi_model_closed)
        w._session.dialog.response("keep")
        self.assertTrue(w.get_visible())
        self.assertEqual(
            w._read_color_control_value(w._grep_highlight_color_control, ui.DEFAULT_MATCH_COLOR),
            unsaved_color,
        )
        self.assertTrue(w._on_settings_close_request())
        w._session.dialog.response("discard")
        self.assertTrue(w._pi_model_closed)
        self.assertTrue(w._session.closed)
