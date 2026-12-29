"""#587: a chime precedes a proactive question."""

from hannah.ask_chime import AskChime


def _chime(calls, busy=(), dnd=()):
    return AskChime(
        play_asset_fn=lambda d, a: calls.append(("play", d, a)),
        reset_playback_done_fn=lambda d: calls.append(("reset", d)),
        wait_playback_done_fn=lambda d, t: calls.append(("wait", d)) or True,
        end_wait_fn=lambda d: calls.append(("end_wait", d)),
        is_busy_fn=lambda d: d in busy,
        mark_busy_fn=lambda d: calls.append(("busy", d)),
        clear_busy_fn=lambda d: calls.append(("free", d)),
        is_dnd_fn=lambda d: d in dnd,
    )


class TestAskChime:
    def test_plays_on_all_targets_before_waiting(self):
        calls = []
        _chime(calls).play(["a", "b"])

        assert [c for c in calls if c[0] in ("play", "wait")] == [
            ("play", "a", "ask"), ("play", "b", "ask"), ("wait", "a"), ("wait", "b"),
        ]

    def test_satellite_is_free_again_for_the_question(self):
        calls = []
        _chime(calls).play(["a"])

        assert calls[-1] == ("free", "a")

    def test_busy_and_dnd_satellites_stay_silent(self):
        calls = []
        _chime(calls, busy={"a"}, dnd={"b"}).play(["a", "b"])

        assert calls == []

    def test_missing_asset_ends_the_wait(self):
        calls = []
        _chime(calls).on_play_result("a", "ask", False)

        assert calls == [("end_wait", "a")]

    def test_other_results_are_ignored(self):
        calls = []
        chime = _chime(calls)
        chime.on_play_result("a", "ask", True)
        chime.on_play_result("a", "alarm_ring", False)

        assert calls == []
