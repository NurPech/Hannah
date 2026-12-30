import time
from types import SimpleNamespace

from hannah.timer_display import TimerDisplay


def make_display(max_s=1800, rooms=None):
    sent = []
    rooms = rooms or {"kueche": ["sat1", "sat2"], "bad": ["sat3"]}
    display = TimerDisplay(
        publish_fn=lambda sat, remaining, window: sent.append((sat, remaining, window)),
        targets_fn=lambda room: rooms.get(room, []),
        max_seconds_fn=lambda: max_s,
    )
    return display, sent


def test_all_satellites_of_the_room_get_the_timer():
    display, sent = make_display()
    display.add("t1", int(time.time()) + 600, 600, "kueche")

    assert sorted(s for s, _, _ in sent) == ["sat1", "sat2"]
    assert all(599 <= remaining <= 600 and window == 600 for _, remaining, window in sent)


def test_window_of_a_long_timer_is_limited():
    display, sent = make_display(max_s=1800)
    display.add("t1", int(time.time()) + 7200, 7200, "bad")

    sat, remaining, window = sent[-1]
    assert sat == "sat3" and remaining > 7000 and window == 1800


def test_only_the_next_timer_is_shown():
    display, sent = make_display()
    display.add("t1", int(time.time()) + 600, 600, "bad")
    display.add("t2", int(time.time()) + 60, 60, "bad")

    assert sent[-1][2] == 60
    sent.clear()
    display.remove("t2")
    assert sent[-1][2] == 600


def test_removing_the_last_timer_clears_the_display_once():
    display, sent = make_display()
    display.add("t1", int(time.time()) + 600, 600, "bad")
    sent.clear()

    display.remove("t1")
    display.refresh()

    assert sent == [("sat3", 0, 0)]


def test_zero_maximum_shows_nothing():
    display, sent = make_display(max_s=0)
    display.add("t1", int(time.time()) + 600, 600, "bad")

    assert sent == []


def test_sync_takes_over_the_list_and_ignores_trigger_timers():
    display, sent = make_display()
    fire_at = int(time.time()) + 100
    display.sync([
        SimpleNamespace(timer_id="t1", fire_at=fire_at, metadata={"room": "bad", "total_s": "300"}),
        SimpleNamespace(timer_id="t2", fire_at=fire_at, metadata={"room": "kueche", "trigger_id": "x"}),
    ])

    assert [s for s, _, _ in sent] == ["sat3"]
    assert sent[0][2] == 300
