"""Custom repeats and end dates, through the editor's own widgets.

The rule is only half of it: the other half is that opening an event and
saving it without touching the repeat rows gives back the rule it had —
including the odd UNTIL a split leaves behind, which rewritten "tidily"
would bring back an occurrence the split had removed.
"""

import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

Adw.init()

from kairos import ical, recurrence  # noqa: E402
from kairos.accounts import AccountStore  # noqa: E402
from kairos.models import Calendar, Event, local_timezone  # noqa: E402
from kairos.storage import Storage  # noqa: E402
from kairos.sync import SyncManager  # noqa: E402
from kairos.ui.event_editor import EventEditor  # noqa: E402

CALENDARS = [Calendar(id="cal", account_id="a", name="Test")]


def at(year, month, day, hour=9):
    return datetime(year, month, day, hour, tzinfo=local_timezone())


def editor_for(rule="", start=None, all_day=False):
    start = start or at(2026, 9, 14)        # a Monday
    event = Event.new("cal", start, start + timedelta(hours=1), "Thing",
                      all_day=all_day)
    if all_day:
        event.end = start + timedelta(days=1)
    event.rrule = rule
    return EventEditor(CALENDARS, event=event)


def choose(editor, label_fragment):
    model = editor._repeat_row.get_model()
    for index in range(model.get_n_items()):
        if label_fragment in model.get_string(index):
            editor._repeat_row.set_selected(index)
            return
    raise AssertionError(f"no repeat option like {label_fragment!r}")


def custom(editor, frequency, interval, weekdays=()):
    choose(editor, "Custom")
    units = [unit for unit, _ in ical.REPEAT_UNITS]
    editor._unit_dropdown.set_selected(units.index(frequency))
    editor._interval_spin.set_value(interval)
    for code, button in editor._weekday_buttons.items():
        button.set_active(code in weekdays)


class CustomFrequency(unittest.TestCase):
    def test_every_three_days(self):
        editor = editor_for()
        custom(editor, "DAILY", 3)
        self.assertEqual(editor.build_event().rrule, "FREQ=DAILY;INTERVAL=3")

    def test_every_two_weeks_on_chosen_days(self):
        editor = editor_for()
        custom(editor, "WEEKLY", 2, ("FR", "MO"))
        self.assertEqual(editor.build_event().rrule,
                         "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,FR")

    def test_every_six_months(self):
        editor = editor_for()
        custom(editor, "MONTHLY", 6)
        self.assertEqual(editor.build_event().rrule, "FREQ=MONTHLY;INTERVAL=6")

    def test_weekdays_only_show_for_weeks(self):
        editor = editor_for()
        custom(editor, "WEEKLY", 1)
        self.assertTrue(editor._weekday_row.get_visible())
        editor._unit_dropdown.set_selected(0)
        self.assertFalse(editor._weekday_row.get_visible())

    def test_custom_rows_are_hidden_for_a_preset(self):
        editor = editor_for("FREQ=WEEKLY")
        self.assertFalse(editor._interval_row.get_visible())
        self.assertTrue(editor._ends_row.get_visible())

    def test_nothing_about_repeating_shows_for_a_one_off(self):
        editor = editor_for()
        for row in (editor._interval_row, editor._weekday_row, editor._ends_row,
                    editor._until_row, editor._count_row):
            self.assertFalse(row.get_visible())

    def test_a_custom_rule_opens_in_the_custom_rows(self):
        editor = editor_for("FREQ=WEEKLY;INTERVAL=3;BYDAY=TU,TH")
        self.assertIn("Custom", editor._repeat_row.get_selected_item().get_string())
        self.assertEqual(editor._interval_spin.get_value(), 3)
        chosen = {c for c, b in editor._weekday_buttons.items() if b.get_active()}
        self.assertEqual(chosen, {"TU", "TH"})
        self.assertEqual(editor.build_event().rrule,
                         "FREQ=WEEKLY;INTERVAL=3;BYDAY=TU,TH")

    def test_a_rule_custom_cannot_show_is_kept_as_it_came(self):
        editor = editor_for("FREQ=MONTHLY;BYDAY=2TU")
        self.assertIn("from the server",
                      editor._repeat_row.get_selected_item().get_string())
        self.assertEqual(editor.build_event().rrule, "FREQ=MONTHLY;BYDAY=2TU")

    def test_choosing_mon_to_fri_is_the_weekday_preset(self):
        editor = editor_for()
        custom(editor, "WEEKLY", 1, ("MO", "TU", "WE", "TH", "FR"))
        self.assertEqual(ical.describe_rrule(editor.build_event().rrule),
                         "Every weekday")


class EndDate(unittest.TestCase):
    def test_until_a_date(self):
        editor = editor_for("FREQ=DAILY")
        editor._ends_row.set_selected(editor.ENDS_ON_DATE)
        self.assertTrue(editor._until_row.get_visible())
        editor._until_button.set_value(date(2026, 9, 20))
        event = editor.build_event()
        found = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))
        self.assertEqual(len(found), 7)
        self.assertEqual(found[-1].start.date(), date(2026, 9, 20))

    def test_after_a_number_of_times(self):
        editor = editor_for("FREQ=WEEKLY")
        editor._ends_row.set_selected(editor.ENDS_AFTER)
        self.assertTrue(editor._count_row.get_visible())
        editor._count_spin.set_value(4)
        self.assertEqual(editor.build_event().rrule, "FREQ=WEEKLY;COUNT=4")

    def test_switching_from_count_to_date_does_not_leave_both(self):
        editor = editor_for("FREQ=WEEKLY;COUNT=4")
        self.assertEqual(editor._ends_row.get_selected(), editor.ENDS_AFTER)
        editor._ends_row.set_selected(editor.ENDS_ON_DATE)
        editor._until_button.set_value(date(2026, 10, 1))
        rule = editor.build_event().rrule
        self.assertIn("UNTIL=", rule)
        self.assertNotIn("COUNT", rule)

    def test_never_takes_the_end_off(self):
        editor = editor_for("FREQ=WEEKLY;COUNT=4")
        editor._ends_row.set_selected(editor.ENDS_NEVER)
        self.assertEqual(editor.build_event().rrule, "FREQ=WEEKLY")

    def test_an_end_with_a_custom_frequency(self):
        editor = editor_for()
        custom(editor, "DAILY", 2)
        editor._ends_row.set_selected(editor.ENDS_AFTER)
        editor._count_spin.set_value(5)
        self.assertEqual(editor.build_event().rrule,
                         "FREQ=DAILY;INTERVAL=2;COUNT=5")

    def test_a_last_date_before_the_start_does_not_empty_the_series(self):
        editor = editor_for("FREQ=DAILY")
        editor._ends_row.set_selected(editor.ENDS_ON_DATE)
        editor._until_button.set_value(date(2026, 1, 1))
        event = editor.build_event()
        found = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))
        self.assertEqual(len(found), 1, "the event vanished")

    def test_an_all_day_series_ends_on_a_bare_date(self):
        """RFC 5545: UNTIL must match DTSTART's type."""
        editor = editor_for("FREQ=WEEKLY", start=at(2026, 9, 14, 0), all_day=True)
        editor._ends_row.set_selected(editor.ENDS_ON_DATE)
        editor._until_button.set_value(date(2026, 10, 5))
        event = editor.build_event()
        self.assertIn("UNTIL=20261005", event.rrule)
        self.assertNotIn("UNTIL=20261005T", event.rrule)
        text = ical.to_ical_text(event)
        event.raw_ics = text
        found = recurrence.expand([event], at(2026, 9, 1, 0), at(2026, 12, 1, 0))
        self.assertEqual(len(found), 4)

    def test_an_existing_end_date_opens_on_that_day(self):
        rule = ical.with_end("FREQ=WEEKLY", until=date(2026, 12, 31))
        editor = editor_for(rule)
        self.assertEqual(editor._ends_row.get_selected(), editor.ENDS_ON_DATE)
        self.assertEqual(editor._until_button.value, date(2026, 12, 31))

    def test_the_popover_describes_the_end(self):
        rule = ical.with_end("FREQ=WEEKLY", until=date(2026, 12, 31))
        self.assertEqual(ical.describe_rrule(rule), "Every week, until 31 Dec 2026")


class UntouchedIsUnchanged(unittest.TestCase):
    """Saving without touching the repeat rows must not move the end."""

    def test_the_end_a_split_leaves_is_kept_verbatim(self):
        directory = Path(tempfile.mkdtemp(prefix="kairos-repeat-"))
        sync = SyncManager(store=Storage(directory / "cache.db"),
                           accounts=AccountStore(directory / "accounts.json"))
        self.addCleanup(sync.storage.close)
        calendar = sync.calendars()[0]
        event = Event.new(calendar.id, at(2026, 9, 7), at(2026, 9, 7, 10), "Standup")
        event.rrule = "FREQ=WEEKLY"
        sync.save_event(event)
        event = sync.storage.get_event(calendar.id, event.uid)

        window = (at(2026, 9, 1), at(2026, 12, 1))
        target = recurrence.expand([event], *window)[3]
        sync.save_occurrence(target, replace(target.event, start=target.start,
                                             end=target.end, summary="Later"),
                             scope=sync.THIS_AND_FOLLOWING)
        before = recurrence.expand(sync.all_events_between(*window), *window)

        first_half = sync.storage.get_event(calendar.id, event.uid)
        editor = EventEditor(sync.writable_calendars(), event=first_half)
        edited = editor.build_event()
        self.assertEqual(sorted(ical.rule_parts(edited.rrule)),
                         sorted(ical.rule_parts(first_half.rrule)))
        sync.save_event(edited)

        after = recurrence.expand(sync.all_events_between(*window), *window)
        self.assertEqual(len(after), len(before),
                         "saving the first half brought the split occurrence back")


class OpeningOnAnOccurrence(unittest.TestCase):
    """The window opens the editor on the occurrence that was clicked."""

    def test_the_editor_shows_the_clicked_occurrence_date(self):
        from kairos.ui import window as window_module

        directory = Path(tempfile.mkdtemp(prefix="kairos-open-"))
        sync = SyncManager(store=Storage(directory / "cache.db"),
                           accounts=AccountStore(directory / "accounts.json"))
        self.addCleanup(sync.storage.close)
        calendar = sync.calendars()[0]
        event = Event.new(calendar.id, at(2026, 6, 1), at(2026, 6, 1, 10), "Standup")
        event.rrule = "FREQ=WEEKLY"
        sync.save_event(event)
        event = sync.storage.get_event(calendar.id, event.uid)
        target = recurrence.expand([event], at(2026, 9, 14, 0), at(2026, 9, 21, 0))[0]

        class _NullTheme:
            def connect(self, *a, **k):
                pass

        application = Adw.Application(application_id="org.kairos.OpenTest")
        window = window_module.CalendarWindow(application, sync, _NullTheme())
        opened = []
        original_present = EventEditor.present
        original_ask = window_module.ask_edit_scope
        EventEditor.present = lambda editor, _parent: opened.append(editor)
        window_module.ask_edit_scope = (
            lambda _p, _o, on_choice, **_: on_choice(scope=sync.THIS_EVENT))
        try:
            window._on_edit_requested(None, target)
        finally:
            EventEditor.present = original_present
            window_module.ask_edit_scope = original_ask

        self.assertEqual(opened[0]._start_row.get_value(), at(2026, 9, 14))
        # and saving it untouched leaves the occurrence where it was
        opened[0]._title_row.set_text("Renamed")
        opened[0]._on_save(None)
        week = (at(2026, 9, 14, 0), at(2026, 9, 21, 0))
        found = recurrence.expand(sync.all_events_between(*week), *week)
        self.assertEqual([(o.start, o.summary) for o in found],
                         [(at(2026, 9, 14), "Renamed")])


if __name__ == "__main__":
    unittest.main()
