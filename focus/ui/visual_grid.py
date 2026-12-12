"""Display-only local VTE grid and accessible controls adapted from KidAgent."""
from queue import Full
from threading import Thread

from ..core import Adw, Gdk, GLib, Gtk, Pango, Vte
from ..visual_viewer import VisualJob

# Contrast-checked against the answer card in each appearance. The terminal
# receives only these app-owned SGR codes, never ANSI from the worker.
_LIGHT = ('#20242c', ('#2258a3', '#136640', '#835200', '#a82e36', '#75428a', '#00636e', '#643c98', '#794c19'), '#505861')
_DARK = ('#f2f4f8', ('#8fbaff', '#81d7ab', '#f2c16d', '#ff9faa', '#dfaff3', '#81d5de', '#c8b2ff', '#fac389'), '#b9c1cd')


def rgba(hex_color):
    value = Gdk.RGBA()
    value.parse(hex_color)
    return value


def sgr(style, colors, muted):
    options = ['0']
    for token in style:
        effect = {'B': '1', 'I': '3', 'U': '4', 'S': '9'}.get(token)
        if effect:
            options.append(effect)
        else:
            bg = token in 'JKLMNOPQ'
            color = (muted if token == 'm' else colors['agwr'.index(token)] if token in 'agwr'
                     else colors['JKLMNOPQ'.index(token)] if bg else colors[int(token)])
            options.extend(['48' if bg else '38', '2', *(str(int(color[i:i+2], 16)) for i in (1, 3, 5))])
    return '\x1b[' + ';'.join(options) + 'm'


def clear(parent):
    while child := parent.get_first_child():
        parent.remove(child)


class Grid:
    def __init__(self, artifact, node, failed, font_size):
        self.failed = failed
        self.font_size = font_size
        self.frame = None
        self.mode = True
        self.waiting = False
        self.painted = None
        self.paint_source = self.paint_tries = 0
        self.controls = {}
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.view = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
                                       vscrollbar_policy=Gtk.PolicyType.NEVER, hexpand=True)
        self.widget.append(self.view)
        self.terminal = Vte.Terminal(input_enabled=False, allow_hyperlink=False, scrollback_lines=0,
                                     css_classes=['visual-terminal'], focusable=False, can_target=False,
                                     halign=Gtk.Align.START, valign=Gtk.Align.START)
        self.terminal.set_size(20, 1)
        self.terminal.set_cursor_blink_mode(Vte.CursorBlinkMode.OFF)
        self.terminal.set_scroll_on_output(False)
        self.terminal.update_property([Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                                      ['Case visual', 'Use the named controls to explore.'])
        # Fixed hit rects do not set the terminal measurement or intercept VTE input.
        self.canvas = Gtk.Overlay(child=self.terminal, halign=Gtk.Align.START)
        self.targets = Gtk.Fixed()
        self.canvas.add_overlay(self.targets)
        self.canvas.set_measure_overlay(self.targets, False)
        self.view.set_child(Gtk.Viewport(child=self.canvas, scroll_to_focus=True))
        self.view.get_hadjustment().connect('changed', lambda *_: self._queue_paint())
        self.terminal.connect('char-size-changed', lambda *_: self._queue_paint())
        self.widget.connect('map', lambda *_: self._queue_paint())
        settings = Gtk.Settings.get_default()
        self._font()
        manager = Adw.StyleManager.get_default()
        self.watchers = [(settings, settings.connect('notify::gtk-font-name', lambda *_: self._font())),
                         (manager, manager.connect('notify::dark', lambda *_: self._colors())),
                         (manager, manager.connect('notify::high-contrast', lambda *_: self._colors()))]
        self._colors()

        self.job = VisualJob(42, self._post, node)
        Thread(target=self.job.run, args=(artifact,), name='focus-viewer').start()

    def _post(self, job, frame):
        GLib.idle_add(self._result, job, frame)

    def _result(self, job, frame):
        if not self.mode or self.job is not job:
            return False
        self.waiting = False
        if frame is None:
            self.failed()
        else:
            self.frame = frame
            self._queue_paint()
        return False

    def close(self):
        self.mode = False
        self.job.cancel.set()
        self._stop_paint()
        clear(self.targets)
        self.controls.clear()
        for obj, handler in self.watchers:
            obj.disconnect(handler)
        self.watchers.clear()

    def set_font_size(self, size):
        self.font_size = size
        self._font()

    def _font(self):
        font = Pango.FontDescription.from_string(Gtk.Settings.get_default().get_property('gtk-font-name'))
        font.set_family('monospace')
        font.set_size(round(self.font_size * Pango.SCALE))
        self.terminal.set_font(font)
        self.painted = None
        self._queue_paint()

    def _colors(self):
        self.colors = _DARK if Adw.StyleManager.get_default().get_dark() else _LIGHT
        # Let GTK paint the card behind the visual instead of duplicating its
        # background color. Explicit chart cell styles still paint normally.
        self.terminal.set_colors(rgba(self.colors[0]), rgba('#0000'), [])
        self.painted = None
        self._queue_paint()

    def _width(self):
        return min(120, max(20, self.view.get_width() // max(1, self.terminal.get_char_width())))

    def _queue_paint(self):
        if self.mode and self.widget.get_mapped() and not self.paint_source:
            self.paint_tries = 0
            self.paint_source = GLib.timeout_add(16, self._draw)

    def _stop_paint(self):
        if self.paint_source:
            GLib.source_remove(self.paint_source)
            self.paint_source = 0

    def _draw(self):
        frame = self.frame
        if self.mode and frame is not None and self.widget.get_mapped():
            cw, ch = self.terminal.get_char_width(), self.terminal.get_char_height()
            key = (frame.serial, cw, ch, self.colors)
            if key != self.painted:
                if cw > 0 and ch > 0:
                    self._paint(frame, cw, ch, key)
                if key != self.painted:
                    self.paint_tries += 1
                    if self.paint_tries < 60:
                        return True  # give GTK time to allocate the resized grid
                    self.paint_source = 0
                    return self._result(self.job, None)
            if frame.width != (width := self._width()) and not self.waiting:
                self._command('resize', width=width)
        self.paint_source = 0
        return False

    def _command(self, command, **args):
        if self.mode and self.job and not self.waiting:
            self.waiting = True
            try:
                self.job.commands.put_nowait((command, args))
            except Full:
                self._result(self.job, None)

    def _activate(self, frame, target, key=None):
        if self.frame is frame and self.mode and self.widget.get_mapped():
            self._command('activate', **{'from': frame.serial, 'target': target.id, 'key': key})

    def _paint(self, frame, cw, ch, key):
        term = self.terminal
        if term.get_size_request() != (frame.width * cw, len(frame.rows) * ch):
            term.set_size(frame.width, len(frame.rows))
            term.set_size_request(frame.width * cw, len(frame.rows) * ch)
            return
        # Don't feed before GTK lays out the new terminal grid, or VTE can
        # truncate an entire first frame when a hidden column becomes visible.
        if term.get_column_count() < frame.width or term.get_row_count() < len(frame.rows):
            return
        self.painted = key
        colors, muted = self.colors[1:]
        term.reset(True, True)
        screen = ['\x1b[?25l\x1b[?7l']  # hide cursor; don't wrap at the rightmost cell
        styles = {}
        for i, row in enumerate(frame.rows, 1):
            screen.append(f'\x1b[{i};1H')
            for style, run in row:
                if style not in styles:
                    styles[style] = sgr(style, colors, muted)
                screen.extend((styles[style], run))
        term.feed(''.join(screen).encode())
        focus = self.widget.get_root().get_focus()
        keep = next((k for k, w in self.controls.items() if w is focus), None)
        clear(self.targets)
        self.controls.clear()
        for hit in frame.hits:
            role = Gtk.AccessibleRole.TAB if hit.kind == 'tab' else Gtk.AccessibleRole.BUTTON
            control = Gtk.Button(css_classes=['visual-hit'], cursor=Gdk.Cursor.new_from_name('pointer'),
                                 accessible_role=role, width_request=hit.w * cw, height_request=hit.h * ch)
            label = f'{hit.label} details' if hit.kind == 'tip' else hit.label
            control.update_property([Gtk.AccessibleProperty.LABEL], [label])
            if hit.kind == 'tab':
                control.update_state([Gtk.AccessibleState.SELECTED], [int(hit.active)])
            elif hit.kind in ('faq', 'tip'):
                control.update_state([Gtk.AccessibleState.EXPANDED], [int(hit.active)])
            control.connect('clicked', lambda _, t=hit: self._activate(frame, t))
            if hit.kind == 'pan':
                keys = Gtk.EventControllerKey()
                keys.connect('key-pressed', self._pan_key, frame, hit)
                control.add_controller(keys)
            self.targets.put(control, hit.x * cw, hit.y * ch)
            self.controls[hit.id] = control
        if keep in self.controls:
            self.controls[keep].grab_focus()
        elif keep is not None and self.controls:
            next(iter(self.controls.values())).grab_focus()

    def _pan_key(self, _controller, key, _code, _state, frame, hit):
        if key in (Gdk.KEY_Left, Gdk.KEY_Right):
            self._activate(frame, hit, 'left' if key == Gdk.KEY_Left else 'right')
            return True
        return False
