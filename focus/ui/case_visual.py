"""Case Overview controller. The only paid entry point is the generation button."""
from threading import Event, Thread

from ..core import Adw, AI_VIEW_CASE_OVERVIEW, Gdk, GLib, Gtk, Pango, Vte, load_ai_settings
from ..case_visual_inputs import snapshot
from ..case_visual_run import Status, generate, node_path, selection
from ..case_visual_store import Saved, load
from .visual_grid import Grid

NOTICE = 'Orientation only · Verify against the source pages.'
KINDS = {'hearing': 'Hearings', 'reports': 'Reports', 'motions': 'Motions', 'minutes': 'Minute orders'}
CSS = b'''
.visual-terminal { padding: 0; background: transparent; }
button.visual-hit { min-width: 0; min-height: 0; padding: 0; margin: 0; border: 0;
  background: transparent; box-shadow: none; }
button.visual-hit:hover { background: alpha(@accent_color, .10); }
button.visual-hit:focus-visible { outline: 2px solid @window_fg_color; outline-offset: -2px; }
'''


def caption(text=''):
    return Gtk.Label(label=text, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                     css_classes=['caption'], hexpand=True)


def coverage(values):
    return ', '.join(label if values[k] == 'available' else f'{label} ({values[k]})'
                     for k, label in KINDS.items())


class CaseVisual:
    def __init__(self, app):
        self.app = app
        self.controls = app._build_wrapping_controls_box()
        self.scroller = Gtk.ScrolledWindow(hexpand=True, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        app._ai_output_scrollers.append(self.scroller)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.scroller.set_child(self.content)
        self.notice = caption(NOTICE)
        self.message = caption()
        self.message.set_accessible_role(Gtk.AccessibleRole.STATUS)
        self.status = caption()
        self.content.append(self.status)
        self.text = self._button('Text', lambda: self.choose(False))
        self.visual = self._button('Visual', lambda: self.choose(True))
        self.expand = self._button('Expand', self._expand)
        self.make = self._button('Make visual', self._confirm)
        self.cancel = self._button('Cancel', self._cancel)
        self.save = self._button('Retry save', lambda: self._start(retry=True))
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(self.controls.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.grid = self.window = self.job = self.dialog = None
        self.epoch = self.scan = self.running = 0
        self.reset()

    def _button(self, label, callback):
        button = Gtk.Button(label=label, css_classes=['flat'])
        self.controls.insert(button, -1)
        button.connect('clicked', lambda _: callback())
        return button

    @property
    def active(self):
        return self.app._ai_active_view == AI_VIEW_CASE_OVERVIEW

    @property
    def showing(self):
        return bool(self.prefer and self.viewable and not self.verifying)

    @property
    def viewable(self):
        return self.saved.artifact is not None and not self.broken and Vte is not None and self.node

    @property
    def available(self):
        return bool(self.app._overview_markdown or self.viewable or self.usable or self.job or self.retry)

    def reset(self):
        self.epoch += 1
        self.scan += 1
        if self.dialog:
            self.dialog.destroy()
            self.dialog = None
        if self.job:
            self.job.set()
            self.job = None
        self._dispose()
        self.saved = Saved()
        self.inputs = self.choice = self.retry = self.prefer = self.node = None
        self.current = self.broken = self.usable = self.blocked = self.verifying = False
        self.error = self.feedback = ''
        self.scroller.get_vadjustment().set_value(0)
        self.update()

    def _dispose(self):
        if self.window:
            self._collapse(restore=False)
        if self.grid:
            self.grid.close()
            self.content.remove(self.grid.widget)
            self.grid = None

    def refresh(self, root, *, full=True):
        self.scan += 1
        serial = self.scan
        cached = None if full else self.inputs
        # Never start an old, cached viewer on re-entry before the fresh hash arrives.
        if full and not self.active and self.current:
            self.verifying = True

        def inspect():
            inputs = choice = None
            saved = Saved()
            error = ''
            blocked = False
            try:
                inputs = snapshot(root, cached)
            except Exception:
                error = 'Cannot verify summaries. Check manifest paths, duplicate finals, links and permissions.'
            try:
                saved = load(root)
            except Exception:
                blocked = True
                error = 'Cannot verify saved visual. Check its version, permissions and sync conflicts.'
            try:
                choice = selection()
            except Exception:
                if not error:
                    error = Status.MODEL.value
            current = bool(inputs and inputs.usable and saved.artifact and
                           inputs.fingerprint == saved.artifact['fingerprint'])
            GLib.idle_add(self._inspected, serial, inputs, saved, choice, node_path(), current, blocked, error)

        Thread(target=inspect, daemon=True, name='focus-overview-check').start()

    def _inspected(self, serial, inputs, saved, choice, node, current, blocked, error):
        if serial != self.scan:
            return False
        self.verifying = False
        if saved.revision != self.saved.revision or self.node != node:
            self._dispose()
            self.broken = False
            self.prefer = None
        if self.current and not current:
            self.prefer = False
            self._dispose()
        self.inputs, self.saved, self.choice, self.node = inputs, saved, choice, node
        self.usable = bool(inputs and inputs.usable)
        self.current, self.blocked, self.error = current, blocked, error
        if current and (self.prefer is None or not self.app._overview_markdown):
            self.prefer = True
        if self.active and not self.available and error:
            self.app._ai_transient_toast(error)
        self.update()
        self.app._show_overview_button(self.available)
        return False

    def choose(self, visual):
        self.prefer = visual
        self.update()

    def _failed(self):
        self._dispose()
        self.broken = True
        self.feedback = Status.VIEWER.value
        self.update()
        if not self.available:
            self.app._ai_transient_toast(self.feedback)
            self.app._show_overview_button(False)

    def update(self):
        showing = self.showing
        if showing and self.active and not self.grid:
            try:
                self.grid = Grid(self.saved.artifact, self.node, self._failed, self.app._ai_font_size_pt)
                self.content.append(self.grid.widget)
            except Exception:
                self._failed()
                return
        if self.grid:
            self.grid.widget.set_visible(showing)
        self.notice.set_visible(showing)
        self.status.set_visible(not showing)
        self.status.set_label('Summary coverage: ' + coverage(self.inputs.coverage) if self.usable else
                              'Current summaries unavailable. The saved visual may be out of date.')
        if self.verifying:
            self.status.set_label('Checking saved visual…')
        if self.saved.artifact:
            self.notice.set_label(('' if self.current else 'Previous visual · ') + NOTICE)
            self.notice.set_tooltip_text(self.details())
            self.notice.update_property([Gtk.AccessibleProperty.DESCRIPTION], [self.details()])
        self.visual.set_label('Visual' if self.current else 'Previous visual')
        self.make.set_label('Regenerate' if self.saved.revision else 'Make visual')
        self.make.set_sensitive(bool(self.node and Vte and self.choice and not self.blocked and not self.running))
        self.text.set_sensitive(showing)
        self.visual.set_sensitive(not showing)
        for button, visible in [(self.text, self.app._overview_markdown and self.viewable),
                                (self.visual, self.viewable and (self.app._overview_markdown or not self.current)),
                                (self.expand, showing), (self.make, self.usable and not self.job),
                                (self.cancel, self.job), (self.save, self.retry and not self.job)]:
            button.set_visible(bool(visible))
            button.get_parent().set_visible(bool(visible))
        info = self.feedback or self.error
        if self.saved.damaged and not info:
            info = 'Saved visual damaged.'
        if not (self.node and Vte) and (self.usable or self.saved.artifact):
            info = Status.VIEWER.value
        self.message.set_label(info)
        self.message.set_visible(bool(info))
        if self.active:
            self.app._queue_embedded_ai_panel_height_update(after_render=True)

    def details(self):
        artifact = self.saved.artifact
        return f"Generated {artifact['generated'][:10]} · {coverage(artifact['coverage'])}"

    def _confirm(self):
        if self.job or self.running or not self.active or not self.usable or self.blocked or not self.choice or self.dialog:
            return
        label = self.make.get_label()
        dialog = self.dialog = Adw.MessageDialog(transient_for=self.app.win, heading=label + '?', body=(
            'Send full available summaries to the configured provider. Charges may apply.\n\n'
            + coverage(self.inputs.coverage) + '\n\nAgent: ' + self.choice.label))
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('make', label)
        dialog.set_close_response('cancel')
        dialog.set_default_response('cancel')
        dialog.set_response_appearance('make', Adw.ResponseAppearance.SUGGESTED)
        pin = (self.epoch, self.inputs.fingerprint, self.choice, self.saved.revision)

        def respond(_, response):
            if dialog is not self.dialog:
                return
            self.dialog = None
            dialog.destroy()
            if response == 'make':
                if self.inputs and pin == (self.epoch, self.inputs.fingerprint, self.choice, self.saved.revision):
                    self._start()
                else:
                    self.feedback = Status.STALE.value
                    self.update()

        dialog.connect('response', respond)
        dialog.present()

    def _cancel(self):
        if self.job:
            self.job.set()
            self.feedback = 'Cancelling…'
            self.update()

    def _start(self, retry=False):
        if self.job or not self.active:
            return
        if retry:
            if not self.retry:
                return
            inputs, revision, artifact = self.retry
            argv = None
        else:
            inputs, revision, artifact = self.inputs, self.saved.revision, None
            try:
                argv = self.app._resolve_agent_command(load_ai_settings().pi_agent_command)
            except (ValueError, OSError):
                self.feedback = Status.MODEL.value
                self.update()
                return
        choice = self.choice
        cancel = self.job = Event()
        self.running += 1
        self.feedback = Status.CHECK.value
        self.update()

        def progress(status):
            if self.job is cancel and not cancel.is_set():
                self.feedback = status.value
                self.update()
            return False

        def work():
            result = generate(inputs, revision, choice, argv, lambda: not cancel.is_set(),
                              lambda status: GLib.idle_add(progress, status), retry=artifact)
            GLib.idle_add(self._finished, cancel, inputs, revision, *result)

        Thread(target=work, name='focus-case-visual').start()

    def _finished(self, cancel, inputs, revision, status, saved, retry):
        self.running -= 1
        if self.job is not cancel:
            self.update()
            return False
        self.job = None
        self.feedback = status.value
        if status == Status.UNSAVED and not self.active:
            self.app._ai_transient_toast(status.value)
        if saved:
            self._dispose()
            self.scan += 1
            self.saved = saved
            self.inputs = inputs
            self.current = self.prefer = True
            self.verifying = self.broken = False
            self.retry = None
            self.feedback = ''
        elif retry:
            self.retry = (inputs, revision, retry)
        self.update()
        self.refresh(self.app._record_layout.root)
        return False

    def _expand(self):
        if not self.grid or self.window:
            return
        self.position = self.scroller.get_vadjustment().get_value()
        win = self.window = Adw.Window(transient_for=self.app.win, modal=True, resizable=True,
                                       default_width=1080, default_height=840, title='Case Overview')
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=self.app._case_name or 'Case Overview', subtitle=self.details()))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(header)
        box.append(caption(self.notice.get_label()))
        self.content.remove(self.grid.widget)
        self.expanded = Gtk.ScrolledWindow(vexpand=True, hexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.expanded.set_child(self.grid.widget)
        box.append(self.expanded)
        win.set_content(box)
        win.connect('close-request', lambda *_: self._collapse())
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', lambda _, key, *_args: key == Gdk.KEY_Escape and self._collapse())
        win.add_controller(keys)
        win.present()

    def _collapse(self, restore=True):
        win, self.window = self.window, None
        self.expanded.set_child(None)
        self.expanded = None
        self.content.append(self.grid.widget)
        win.destroy()
        if restore:
            self.expand.grab_focus()
            epoch, position = self.epoch, self.position

            def restore_scroll():
                if self.epoch == epoch and not self.window:
                    self.scroller.get_vadjustment().set_value(position)
                return False

            GLib.timeout_add(150, restore_scroll)
        return True
