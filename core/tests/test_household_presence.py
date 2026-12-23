"""#574: the Hannah user's presence is the source of truth, Residents is optional."""
import os
from datetime import datetime
from unittest.mock import MagicMock

from werkzeug.security import generate_password_hash

import hannah.utils.db as db_module
from hannah.models.presence_source import PresenceSource
from hannah.user_manager import UserManager


def _make_user_manager(tmp_path):
    db_module.DB_PATH = os.path.join(str(tmp_path), "h.db")
    db_module.init_db()
    return UserManager(db_module.get_db)


def _user(um, name, user_type="roomie"):
    return um.create_user(name, generate_password_hash("x"), email=f"{name}@example.com", type=user_type)


def _link(user, resident_type="roomie"):
    user.link_account("residents", f"{user.username}_{resident_type}",
                      provider_payload={"roomie_id": user.username, "resident_type": resident_type})


def _listen(user):
    seen = []
    for event in ("came_home", "left_home", "presence_changed"):
        user.on(event, lambda _u, name=event: seen.append(name))
    return seen


class TestTransitions:
    def test_first_report_is_no_coming_home(self, tmp_path):
        user = _user(_make_user_manager(tmp_path), "leonie")
        seen = _listen(user)

        user.presence_state = "home"

        assert seen == ["presence_changed"]

    def test_first_report_away_makes_the_presence_known(self, tmp_path):
        user = _user(_make_user_manager(tmp_path), "leonie")
        seen = _listen(user)

        user.presence_state = "away"

        assert user.presence_known
        assert seen == ["presence_changed"]

    def test_later_changes_are_reported_once(self, tmp_path):
        user = _user(_make_user_manager(tmp_path), "leonie")
        user.presence_state = "away"
        seen = _listen(user)

        user.presence_state = "home"
        user.presence_state = "home"
        user.presence_state = "asleep"
        user.presence_state = "away"

        assert seen == ["came_home", "presence_changed", "presence_changed", "left_home", "presence_changed"]

    def test_listeners_reach_users_created_later(self, tmp_path):
        um = _make_user_manager(tmp_path)
        listener = MagicMock()
        um.on_presence("presence_changed", listener)
        user = _user(um, "leonie")

        user.presence_state = "home"

        listener.assert_called_once_with(user)


class TestAnyoneHome:
    def test_nobody_tracked_is_nobody_home(self, tmp_path):
        um = _make_user_manager(tmp_path)
        _user(um, "account-without-presence")

        assert um.anyone_home() is False

    def test_linked_user_with_unknown_presence_counts_as_home(self, tmp_path):
        um = _make_user_manager(tmp_path)
        _link(_user(um, "leonie"))

        assert um.anyone_home() is True

    def test_user_with_presence_source_and_no_report_counts_as_home(self, tmp_path):
        um = _make_user_manager(tmp_path)
        user = _user(um, "leonie")
        PresenceSource.create(db_module.get_db(), user_id=user.id, source_type="ble_tag", reference="aa",
                              home_confidence=1.0, away_confidence=0.5, enabled=1)

        assert um.anyone_home() is True

    def test_without_residents_the_users_own_presence_decides(self, tmp_path):
        um = _make_user_manager(tmp_path)
        user = _user(um, "leonie")

        user.presence_state = "home"
        assert um.anyone_home() is True
        user.presence_state = "asleep"
        assert um.anyone_home() is True
        user.presence_state = "away"
        assert um.anyone_home() is False

    def test_hannah_guests_and_pets_do_not_count(self, tmp_path):
        um = _make_user_manager(tmp_path)
        hannah = um.get_user_by_username("hannah")
        _link(hannah)
        guest = _user(um, "guest", user_type="guest")
        pet = _user(um, "cat")
        _link(pet, "pet")
        for user in (hannah, guest, pet):
            user.presence_state = "home"

        assert um.anyone_home() is False


class TestEndOfNight:
    """#575: "asleep" ends at the user's own time of day."""

    def _asleep(self, tmp_path, night_end, fell_asleep):
        user = _user(_make_user_manager(tmp_path), "leonie")
        user.night_end = night_end
        user.presence_state = "asleep"
        user._asleep_since = fell_asleep.timestamp()
        return user

    def test_ends_at_the_next_such_time(self, tmp_path):
        user = self._asleep(tmp_path, "10:00", datetime(2026, 1, 10, 23, 0))

        assert not user.night_is_over(datetime(2026, 1, 11, 9, 59))
        assert user.night_is_over(datetime(2026, 1, 11, 10, 0))

    def test_going_to_bed_after_the_time_waits_for_the_next_day(self, tmp_path):
        user = self._asleep(tmp_path, "10:00", datetime(2026, 1, 10, 10, 5))

        assert not user.night_is_over(datetime(2026, 1, 10, 10, 6))
        assert user.night_is_over(datetime(2026, 1, 11, 10, 0))

    def test_day_sleeper(self, tmp_path):
        user = self._asleep(tmp_path, "16:00", datetime(2026, 1, 10, 8, 0))

        assert user.night_is_over(datetime(2026, 1, 10, 16, 0))

    def test_off_by_default(self, tmp_path):
        user = self._asleep(tmp_path, None, datetime(2026, 1, 10, 23, 0))

        assert not user.night_is_over(datetime(2026, 1, 20, 12, 0))

    def test_is_stored(self, tmp_path):
        um = _make_user_manager(tmp_path)
        user = _user(um, "leonie")
        user.night_end = "07:30"
        user.save()

        assert UserManager(db_module.get_db).get_user_by_username("leonie").night_end == "07:30"
