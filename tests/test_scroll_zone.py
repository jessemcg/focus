"""Navigation callbacks: no case files, GUI activation or delivery."""
from types import SimpleNamespace
from unittest.mock import Mock

from focus.app import Focus


def test_wheel_directions_and_zero_are_unchanged():
    app = SimpleNamespace(_go_next=Mock(), _go_prev=Mock())
    assert Focus._on_right_scroll_zone_scroll(app, None, 0, 1)
    assert Focus._on_right_scroll_zone_scroll(app, None, 0, -1)
    assert not Focus._on_right_scroll_zone_scroll(app, None, 1, 0)
    app._go_next.assert_called_once_with()
    app._go_prev.assert_called_once_with()
