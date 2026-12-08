"""Widget tests: FocusableRect, FocusGroup, and Button focus-ring coverage."""
from __future__ import annotations

import pygame

from chess_game.widgets import Button, FocusableRect, FocusGroup


def test_focusable_rect_activated_by_key():
    fr = FocusableRect(pygame.Rect(0, 0, 10, 10), key='back')
    ev = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_RETURN, mod=0)
    assert fr.activated_by_key(ev) is False  # not focused yet
    fr.focused = True
    assert fr.activated_by_key(ev) is True
    space_ev = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_SPACE, mod=0)
    assert fr.activated_by_key(space_ev) is True
    other_key = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_a, mod=0)
    assert fr.activated_by_key(other_key) is False


def test_focus_group_rebuild_preserves_index_in_range():
    a, b = FocusableRect(pygame.Rect(0, 0, 1, 1), 'a'), FocusableRect(pygame.Rect(0, 0, 1, 1), 'b')
    fg = FocusGroup([a, b])
    fg.index = 1
    new_a, new_b = FocusableRect(pygame.Rect(0, 0, 1, 1), 'a'), FocusableRect(pygame.Rect(0, 0, 1, 1), 'b')
    fg.rebuild([new_a, new_b])
    assert fg.index == 1
    assert new_b.focused is True
    assert new_a.focused is False


def test_focus_group_rebuild_resets_index_when_out_of_range():
    fg = FocusGroup([FocusableRect(pygame.Rect(0, 0, 1, 1), 'a')])
    fg.index = 5  # stale, out of range for the new list
    fg.rebuild([])
    assert fg.index == -1


def test_focus_group_handle_key_ignores_non_tab_events():
    a = FocusableRect(pygame.Rect(0, 0, 1, 1), 'a')
    fg = FocusGroup([a])
    ev = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_RETURN, mod=0)
    fg.handle_key(ev)
    assert fg.index == -1


def test_focus_group_handle_key_noop_on_empty_widgets():
    fg = FocusGroup([])
    ev = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_TAB, mod=0)
    fg.handle_key(ev)  # must not raise
    assert fg.index == -1


def test_focus_group_handle_key_tab_cycles_forward_and_wraps():
    a, b = FocusableRect(pygame.Rect(0, 0, 1, 1), 'a'), FocusableRect(pygame.Rect(0, 0, 1, 1), 'b')
    fg = FocusGroup([a, b])
    tab = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_TAB, mod=0)
    fg.handle_key(tab)
    assert fg.index == 0 and a.focused is True
    fg.handle_key(tab)
    assert fg.index == 1 and b.focused is True and a.focused is False
    fg.handle_key(tab)  # wraps back to 0
    assert fg.index == 0 and a.focused is True and b.focused is False


def test_focus_group_handle_key_shift_tab_cycles_backward():
    a, b = FocusableRect(pygame.Rect(0, 0, 1, 1), 'a'), FocusableRect(pygame.Rect(0, 0, 1, 1), 'b')
    fg = FocusGroup([a, b])
    shift_tab = pygame.event.Event(pygame.KEYDOWN, key=pygame.K_TAB, mod=pygame.KMOD_SHIFT)
    # From the unfocused state (index -1), stepping by -1 and wrapping via
    # Python's modulo lands on index 0, not the last widget - (-1 + -1) % 2 == 0.
    fg.handle_key(shift_tab)
    assert fg.index == 0 and a.focused is True
    # From here, a further shift-tab correctly wraps backward to the last widget.
    fg.handle_key(shift_tab)
    assert fg.index == 1 and b.focused is True and a.focused is False


def test_focus_group_clear():
    a, b = FocusableRect(pygame.Rect(0, 0, 1, 1), 'a'), FocusableRect(pygame.Rect(0, 0, 1, 1), 'b')
    fg = FocusGroup([a, b])
    a.focused = True
    fg.index = 0
    fg.clear()
    assert a.focused is False and b.focused is False
    assert fg.index == -1


def test_button_draw_focused_shows_focus_ring(monkeypatch):
    """Covers the focus-ring branch in Button.draw (only reachable when
    focused and not disabled)."""
    pygame.font.init()
    monkeypatch.setattr(pygame.mouse, 'get_pos', lambda: (-1, -1))
    btn = Button((0, 0, 100, 40), 'Test', sublabel='sub')
    btn.focused = True
    surf = pygame.Surface((100, 40))

    class _Fonts:
        btn = pygame.font.SysFont('Arial', 18)
        btn_sub = pygame.font.SysFont('Arial', 14)

    btn.draw(surf, _Fonts())  # must not raise; exercises the focus-ring branch



# ── MenuCard icon geometry (finding B8) ──────────────────────────────────────

def _icon_extent(icon):
    from chess_game.widgets import MenuCard

    surface = pygame.Surface((400, 120), pygame.SRCALPHA)
    card = MenuCard(pygame.Rect(0, 0, 300, 90), "x", "y", icon, (200, 200, 200))
    card._draw_icon(surface, (200, 60))
    rects = pygame.mask.from_surface(surface).get_bounding_rects()
    assert rects, f"icon {icon!r} drew nothing"
    return rects[0].unionall(rects[1:])


def test_match_icon_stays_inside_its_badge():
    # The badge is a 48px circle; the match icon is about 26px wide. A stray
    # x + 121 coordinate used to stretch it to the right by over 100px.
    extent = _icon_extent("match")
    assert extent.left >= 200 - 16
    assert extent.right <= 200 + 16
    assert extent.width <= 32


def test_every_home_icon_is_centred_and_compact():
    for icon in ("friend", "computer", "match", "preferences"):
        extent = _icon_extent(icon)
        assert extent.width <= 32, (icon, extent)
        assert extent.height <= 32, (icon, extent)
        assert abs(extent.centerx - 200) <= 6, (icon, extent)
