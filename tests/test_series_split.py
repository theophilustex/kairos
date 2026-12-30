"""Splitting a repeating series: "this and all following events".

The awkward part is COUNT. A rule may carry COUNT or UNTIL but never both,
so a series limited by count cannot simply be ended with a date — the count
has to be divided between the two halves, and getting that wrong silently
changes how many occurrences exist.
"""

import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from kairos import ical, recurrence
from kairos.accounts import AccountStore
from kairos.models import Event, local_timezone
from kairos.storage import Storage
from kairos.sync import SyncManager, _with_count


def at(year, month, day, hour=9):
    return datetime(year, month, day, hour, tzinfo=local_timezone())


class CountHelper(unittest.TestCase):
    def test_it_replaces_an_existing_count(self):
        self.assertEqual(_with_count("FREQ=WEEKLY;COUNT=10", 4),
                         "FREQ=WEEKLY;COUNT=4")

    def test_it_removes_until(self):
        """A rule may carry one or the other, never both."""
        rule = _with_count("FREQ=WEEKLY;UNTIL=20260901T000000Z", 4)
        self.assertNotIn("UNTIL", rule)
        self.assertIn("COUNT=4", rule)

    def test_it_keeps_the_rest_of_the_rule(self):
        rule = _with_count("FREQ=WEEKLY;BYDAY=MO,WE;COUNT=10", 3)
        self.assertIn("BYDAY=MO,WE", rule)
        self.assertIn("FREQ=WEEKLY", rule)


class WithASeries(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="kairos-split-"))
        self.sync = SyncManager(
            store=Storage(self.directory / "cache.db"),
            accounts=AccountStore(self.directory / "accounts.json"),
        )
        self.calendar = self.sync.calendars()[0]

    def tearDown(self):
        self.sync.storage.close()

    def series(self, rule="FREQ=WEEKLY", start=None, summary="Standup"):
        start = start or at(2026, 9, 7)
        event = Event.new(self.calendar.id, start, start + timedelta(minutes=30),
                          summary)
        event.rrule = rule
        self.sync.save_event(event)
        return self.sync.storage.get_event(self.calendar.id, event.uid)

    def occurrences(self, weeks=12):
        events = self.sync.all_events_between(at(2026, 9, 1), at(2026, 9, 1)
                                              + timedelta(weeks=weeks))
        return recurrence.expand(events, at(2026, 9, 1),
                                 at(2026, 9, 1) + timedelta(weeks=weeks))

    def occurrence_at(self, event, index):
        found = recurrence.expand([event], at(2026, 9, 1),
                                  at(2026, 9, 1) + timedelta(weeks=12))
        return found[index]


class DeletingTheRest(WithASeries):
    def test_earlier_occurrences_survive(self):
        event = self.series()
        before = self.occurrences()
        self.assertGreaterEqual(len(before), 6)

        self.sync.delete_occurrence(self.occurrence_at(event, 3),
                                    scope=self.sync.THIS_AND_FOLLOWING)
        after = self.occurrences()
        self.assertEqual(len(after), 3)

    def test_the_split_occurrence_itself_is_gone(self):
        event = self.series()
        target = self.occurrence_at(event, 3)
        self.sync.delete_occurrence(target, scope=self.sync.THIS_AND_FOLLOWING)
        self.assertNotIn(target.start, [o.start for o in self.occurrences()])

    def test_splitting_at_the_first_occurrence_removes_everything(self):
        event = self.series()
        self.sync.delete_occurrence(self.occurrence_at(event, 0),
                                    scope=self.sync.THIS_AND_FOLLOWING)
        self.assertEqual(self.occurrences(), [])

    def test_a_counted_series_keeps_the_right_number(self):
        event = self.series(rule="FREQ=WEEKLY;COUNT=8")
        self.sync.delete_occurrence(self.occurrence_at(event, 3),
                                    scope=self.sync.THIS_AND_FOLLOWING)
        self.assertEqual(len(self.occurrences()), 3)

    def test_a_counted_series_does_not_end_up_with_count_and_until(self):
        """Both in one rule is invalid, and servers reject it."""
        event = self.series(rule="FREQ=WEEKLY;COUNT=8")
        self.sync.delete_occurrence(self.occurrence_at(event, 3),
                                    scope=self.sync.THIS_AND_FOLLOWING)
        stored = self.sync.storage.get_event(self.calendar.id, event.uid)
        rule = [line for line in stored.raw_ics.splitlines()
                if line.startswith("RRULE")][0]
        self.assertFalse("COUNT" in rule and "UNTIL" in rule, rule)


class ChangingTheRest(WithASeries):
    def edited(self, event, **changes):
        """What the editor hands back: it is opened on the occurrence."""
        return replace(event, **changes)

    def test_earlier_occurrences_keep_the_old_details(self):
        event = self.series(summary="Standup")
        target = self.occurrence_at(event, 3)
        self.sync.save_occurrence(target,
                                  self.edited(target.event, start=target.start, end=target.end, summary="Team sync"),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        summaries = [o.summary for o in self.occurrences()]
        self.assertEqual(summaries[:3], ["Standup"] * 3)

    def test_the_rest_get_the_new_details(self):
        event = self.series(summary="Standup")
        target = self.occurrence_at(event, 3)
        self.sync.save_occurrence(target,
                                  self.edited(target.event, start=target.start, end=target.end, summary="Team sync"),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        summaries = [o.summary for o in self.occurrences()]
        self.assertEqual(set(summaries[3:]), {"Team sync"})

    def test_the_total_number_of_occurrences_is_unchanged(self):
        event = self.series()
        before = len(self.occurrences())
        target = self.occurrence_at(event, 3)
        self.sync.save_occurrence(target, self.edited(target.event, start=target.start, end=target.end, summary="Team sync"),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        self.assertEqual(len(self.occurrences()), before)

    def test_the_new_series_is_a_separate_event(self):
        event = self.series()
        target = self.occurrence_at(event, 3)
        self.sync.save_occurrence(target, self.edited(target.event, start=target.start, end=target.end, summary="Team sync"),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        uids = {o.uid for o in self.occurrences()}
        self.assertEqual(len(uids), 2, "the split did not create a second event")

    def test_a_counted_series_keeps_its_total(self):
        event = self.series(rule="FREQ=WEEKLY;COUNT=8")
        target = self.occurrence_at(event, 3)
        self.sync.save_occurrence(target, self.edited(target.event, start=target.start, end=target.end, summary="Team sync"),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        self.assertEqual(len(self.occurrences()), 8)

    def test_splitting_at_the_first_occurrence_changes_the_whole_series(self):
        event = self.series()
        before = len(self.occurrences())
        target = self.occurrence_at(event, 0)
        self.sync.save_occurrence(target, self.edited(target.event, start=target.start, end=target.end, summary="Team sync"),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        summaries = {o.summary for o in self.occurrences()}
        self.assertEqual(summaries, {"Team sync"})
        self.assertEqual(len(self.occurrences()), before)


class DraggingTheRest(WithASeries):
    """A drag hands over where the occurrence now is, not where the series began.

    The series in these tests starts months before the week being looked at,
    which is what a real calendar looks like and what the old tests missed:
    with a series starting the same week, the mix-up between the two readings
    was too small to notice. With one from June, "this and following" pushed
    the new half to the end of December and the series vanished.
    """

    def long_running(self, rule="FREQ=WEEKLY"):
        return self.series(rule=rule, start=at(2026, 6, 1))

    def week(self, day=at(2026, 9, 14, 0)):
        events = self.sync.all_events_between(day, day + timedelta(days=7))
        return recurrence.expand(events, day, day + timedelta(days=7))

    def target_in(self, event, day=at(2026, 9, 14, 0)):
        return recurrence.expand([event], day, day + timedelta(days=7))[0]

    def drag(self, occurrence, hours=1, scope=SyncManager.THIS_AND_FOLLOWING):
        shift = timedelta(hours=hours)
        self.sync.save_occurrence(
            occurrence,
            replace(occurrence.event, start=occurrence.start + shift,
                    end=occurrence.end + shift, raw_ics=""),
            scope=scope)

    def test_the_series_is_still_there_after_the_drag(self):
        for rule in ("FREQ=WEEKLY", "FREQ=WEEKLY;UNTIL=20261231T000000Z",
                     "FREQ=WEEKLY;COUNT=30"):
            with self.subTest(rule=rule):
                self.setUp()
                event = self.long_running(rule)
                self.drag(self.target_in(event))
                found = self.week()
                self.assertEqual(len(found), 1, "the series vanished")
                self.assertEqual(found[0].start, at(2026, 9, 14, 10))

    def test_later_weeks_move_too(self):
        event = self.long_running()
        self.drag(self.target_in(event))
        self.assertEqual([o.start.hour for o in self.week(at(2026, 10, 5, 0))],
                         [10])

    def test_earlier_weeks_stay_put(self):
        event = self.long_running()
        self.drag(self.target_in(event))
        self.assertEqual([o.start.hour for o in self.week(at(2026, 9, 7, 0))],
                         [9])

    def test_a_counted_series_keeps_its_total(self):
        event = self.long_running("FREQ=WEEKLY;COUNT=30")
        self.drag(self.target_in(event))
        events = self.sync.all_events_between(at(2026, 5, 1), at(2027, 6, 1))
        self.assertEqual(len(recurrence.expand(events, at(2026, 5, 1),
                                               at(2027, 6, 1))), 30)

    def test_all_events_shifts_the_series_without_dropping_the_past(self):
        event = self.long_running()
        self.drag(self.target_in(event), scope=self.sync.ALL_EVENTS)
        stored = self.sync.storage.get_event(self.calendar.id, event.uid)
        self.assertEqual(stored.start, at(2026, 6, 1, 10))
        self.assertEqual([o.start.hour for o in self.week()], [10])

    def test_this_event_moves_only_that_one(self):
        event = self.long_running()
        self.drag(self.target_in(event), scope=self.sync.THIS_EVENT)
        self.assertEqual([o.start for o in self.week()], [at(2026, 9, 14, 10)])
        self.assertEqual([o.start.hour for o in self.week(at(2026, 9, 21, 0))],
                         [9])


class DraggingThroughTheWindow(DraggingTheRest):
    """The same drag, taken through the window's own handler."""

    def drag(self, occurrence, hours=1, scope=SyncManager.THIS_AND_FOLLOWING):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw
        Adw.init()
        from kairos.ui import window as window_module
        from kairos.ui.week_view import dragged_times

        class _NullTheme:
            def connect(self, *a, **k):
                pass

        application = Adw.Application(application_id="org.kairos.DragTest")
        window = window_module.CalendarWindow(application, self.sync, _NullTheme())
        start, end = dragged_times(occurrence, minutes=hours * 60, days=0,
                                   resizing=False)
        chosen = window_module.ask_edit_scope
        window_module.ask_edit_scope = (
            lambda _parent, _occurrence, on_choice, **_: on_choice(scope=scope))
        try:
            window._on_event_moved(None, occurrence, start, end)
        finally:
            window_module.ask_edit_scope = chosen


class EditingOneOccurrence(WithASeries):
    """The editor, opened on one occurrence, must not move it to the series' start."""

    def test_renaming_this_event_leaves_it_on_its_own_day(self):
        event = self.series(start=at(2026, 6, 1))
        day = at(2026, 9, 14, 0)
        target = recurrence.expand([event], day, day + timedelta(days=7))[0]
        opened = replace(target.event, start=target.start, end=target.end)
        self.sync.save_occurrence(target, replace(opened, summary="Moved?"),
                                  scope=self.sync.THIS_EVENT)
        events = self.sync.all_events_between(at(2026, 5, 1), at(2026, 10, 1))
        renamed = [o for o in recurrence.expand(events, at(2026, 5, 1),
                                                at(2026, 10, 1))
                   if o.summary == "Moved?"]
        self.assertEqual([o.start for o in renamed], [at(2026, 9, 14)])


class TruncatingTheDocument(unittest.TestCase):
    """ical.truncate_series on its own."""

    def document(self, rule="FREQ=WEEKLY", extra=""):
        return f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:series-1
DTSTAMP:20260907T090000Z
DTSTART:20260907T090000Z
DTEND:20260907T093000Z
SUMMARY:Standup
RRULE:{rule}
{extra}END:VEVENT
END:VCALENDAR
"""

    def rule_of(self, text):
        return [line for line in text.splitlines() if line.startswith("RRULE")][0]

    def test_it_sets_an_until(self):
        out = ical.truncate_series(self.document(), at(2026, 9, 28))
        self.assertIn("UNTIL=", self.rule_of(out))

    def test_the_until_is_before_the_split(self):
        """UNTIL is inclusive, so the split occurrence must fall outside it."""
        split = at(2026, 9, 28)
        out = ical.truncate_series(self.document(), split)
        events = ical.parse_calendar_text(out, "cal")
        for event in events:
            event.raw_ics = out
        found = recurrence.expand(events, at(2026, 9, 1), at(2026, 11, 1))
        self.assertTrue(all(o.start < split for o in found))

    def test_count_is_replaced_rather_than_joined(self):
        out = ical.truncate_series(self.document("FREQ=WEEKLY;COUNT=8"),
                                   at(2026, 9, 28), keep_count=3)
        rule = self.rule_of(out)
        self.assertIn("COUNT=3", rule)
        self.assertNotIn("UNTIL", rule)

    def test_an_exdate_after_the_split_is_dropped(self):
        """It belongs to the new series now, not to this one."""
        out = ical.truncate_series(
            self.document(extra="EXDATE:20261005T090000Z\n"), at(2026, 9, 28))
        self.assertNotIn("20261005", out)

    def test_an_exdate_before_the_split_is_kept(self):
        out = ical.truncate_series(
            self.document(extra="EXDATE:20260914T090000Z\n"), at(2026, 9, 28))
        self.assertIn("20260914", out)

    def test_an_event_that_does_not_repeat_is_refused(self):
        text = self.document().replace("RRULE:FREQ=WEEKLY\n", "")
        with self.assertRaises(ical.ParseError):
            ical.truncate_series(text, at(2026, 9, 28))


if __name__ == "__main__":
    unittest.main()


SYNOLOGY_SHAPED = """BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Synology//Calendar//EN\r
BEGIN:VTIMEZONE\r
TZID:America/New_York\r
BEGIN:DAYLIGHT\r
TZOFFSETFROM:-0500\r
TZOFFSETTO:-0400\r
TZNAME:EDT\r
DTSTART:20070311T020000\r
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU\r
END:DAYLIGHT\r
BEGIN:STANDARD\r
TZOFFSETFROM:-0400\r
TZOFFSETTO:-0500\r
TZNAME:EST\r
DTSTART:20071104T020000\r
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU\r
END:STANDARD\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
UID:synology-shaped-1\r
DTSTAMP:20260209T170349Z\r
DTSTART;TZID=America/New_York:20260210T070000\r
DTEND;TZID=America/New_York:20260210T071000\r
SEQUENCE:2\r
SUMMARY:Morning thing\r
RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR\r
END:VEVENT\r
END:VCALENDAR\r
"""


def new_york(year, month, day, hour, minute=0):
    from zoneinfo import ZoneInfo
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/New_York"))


class ASeriesFromTheServer(WithASeries):
    """Shaped like the series that vanished: zoned, weekdays, begun in winter."""

    def setUp(self):
        super().setUp()
        event = ical.parse_calendar_text(SYNOLOGY_SHAPED, self.calendar.id)[0]
        event.raw_ics = SYNOLOGY_SHAPED
        self.sync.storage.save_event(event)
        self.event = self.sync.storage.get_event(self.calendar.id, event.uid)

    def starts(self, first, days=7):
        events = self.sync.all_events_between(first, first + timedelta(days=days))
        return sorted(o.start.astimezone(first.tzinfo).strftime("%a %H:%M")
                      for o in recurrence.expand(events, first,
                                                 first + timedelta(days=days)))

    def tuesday(self):
        week = new_york(2026, 9, 13, 0)
        return [o for o in recurrence.expand([self.event], week,
                                             week + timedelta(days=7))
                if o.start.weekday() == 1][0]

    def test_half_an_hour_later_through_the_real_gesture_and_dialog(self):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, GLib, Gtk
        Adw.init()
        from kairos.ui import window as window_module

        class _NullTheme:
            def connect(self, *a, **k):
                pass

        application = Adw.Application(application_id="org.kairos.ServerDrag")
        window = window_module.CalendarWindow(application, self.sync, _NullTheme())
        window.set_default_size(1200, 900)
        window.present()
        window.show_view("week")
        view = window._views["week"]
        view.set_date(date(2026, 9, 15))
        context = GLib.MainContext.default()
        for _ in range(200):          # let it lay out, as a real window has
            context.iteration(False)

        blocks = []
        for grid in view._day_grids:
            child = grid.get_first_child()
            while child is not None:
                if getattr(child, "kairos_occurrence", (None, None))[1] is not None \
                        and child.kairos_occurrence[1].weekday() == 1:
                    blocks.append(child)
                child = child.get_next_sibling()
        self.assertEqual(len(blocks), 1)
        gesture = [c for c in blocks[0].observe_controllers()
                   if isinstance(c, Gtk.GestureDrag)][0]

        shown = []
        present = Adw.AlertDialog.present
        Adw.AlertDialog.present = lambda dialog, _parent: shown.append(dialog)
        try:
            rows = view._row_height() * 2.0          # two rows: 30 minutes
            gesture.emit("drag-begin", 2.0, 2.0)
            gesture.emit("drag-update", 0.0, rows)
            gesture.emit("drag-end", 0.0, rows)
        finally:
            Adw.AlertDialog.present = present
        self.assertEqual(len(shown), 1, "the scope question was not asked")
        shown[0].emit("response", "following")

        self.assertEqual(self.starts(new_york(2026, 9, 13, 0)),
                         sorted(["Mon 07:00", "Tue 07:30", "Wed 07:30",
                                 "Thu 07:30", "Fri 07:30"]))
        self.assertEqual(self.starts(new_york(2026, 12, 6, 0)),
                         sorted(["Mon 07:30", "Tue 07:30", "Wed 07:30",
                                 "Thu 07:30", "Fri 07:30"]))
        self.assertEqual(self.starts(new_york(2026, 9, 6, 0)),
                         sorted(["Mon 07:00", "Tue 07:00", "Wed 07:00",
                                 "Thu 07:00", "Fri 07:00"]))

    def test_all_events_moves_every_week_including_winter_ones(self):
        target = self.tuesday()
        self.drag(target, minutes=30, scope=self.sync.ALL_EVENTS)
        self.assertIn("Tue 07:30", self.starts(new_york(2026, 2, 15, 0)))
        self.assertIn("Tue 07:30", self.starts(new_york(2026, 9, 13, 0)))

    def drag(self, occurrence, minutes, scope, days=0):
        from kairos.ui.week_view import dragged_times
        start, end = dragged_times(occurrence, minutes=minutes, days=days,
                                   resizing=False)
        self.sync.save_occurrence(
            occurrence, replace(occurrence.event, start=start, end=end, raw_ics=""),
            scope=scope)


class NeverWritesAnEmptySeries(WithASeries):
    """The safety net: a split that would hide the series is refused whole."""

    def test_a_result_with_nothing_where_it_was_dropped_changes_nothing(self):
        event = self.series(start=at(2026, 6, 1))
        before = self.sync.storage.get_event(self.calendar.id, event.uid).raw_ics
        target = recurrence.expand([event], at(2026, 9, 14, 0), at(2026, 9, 21, 0))[0]
        told = []
        self.sync.connect("sync-finished", lambda _s, ok, message: told.append((ok, message)))

        # Stand in for a wrong calculation: an end before the new start.
        broken = lambda *_args: "FREQ=WEEKLY;UNTIL=20260101T000000Z"
        original = SyncManager.__dict__["_with_moved_end"]
        SyncManager._with_moved_end = staticmethod(broken)
        try:
            self.sync.save_occurrence(
                target, replace(event, start=target.start + timedelta(minutes=30),
                                end=target.end + timedelta(minutes=30), raw_ics=""),
                scope=self.sync.THIS_AND_FOLLOWING)
        finally:
            SyncManager._with_moved_end = original

        after = self.sync.storage.get_event(self.calendar.id, event.uid)
        self.assertEqual(after.raw_ics, before, "the original was truncated anyway")
        self.assertEqual(len(self.sync.all_events_between(at(2026, 1, 1), at(2027, 12, 1))), 1)
        self.assertTrue(told and told[-1][0] is False)


class AnEndDateMovesWithTheSeries(WithASeries):
    def test_dragging_the_last_weeks_past_the_end_date(self):
        from kairos.ui.week_view import dragged_times
        rule = ical.with_end("FREQ=WEEKLY", until=date(2026, 10, 5))
        event = self.series(rule=rule, start=at(2026, 9, 7))
        found = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))
        self.assertEqual(len(found), 5)
        last = found[-1]                                   # Monday 5 October
        start, end = dragged_times(last, minutes=0, days=1, resizing=False)
        self.sync.save_occurrence(last, replace(event, start=start, end=end, raw_ics=""),
                                  scope=self.sync.THIS_AND_FOLLOWING)
        after = recurrence.expand(self.sync.all_events_between(at(2026, 9, 1), at(2026, 12, 1)),
                                  at(2026, 9, 1), at(2026, 12, 1))
        self.assertEqual([o.start for o in after][-1], at(2026, 10, 6))
        self.assertEqual(len(after), 5)

    def test_all_events_carries_the_end_date_too(self):
        from kairos.ui.week_view import dragged_times
        rule = ical.with_end("FREQ=WEEKLY", until=date(2026, 10, 5))
        event = self.series(rule=rule, start=at(2026, 9, 7))
        target = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))[2]
        start, end = dragged_times(target, minutes=0, days=1, resizing=False)
        self.sync.save_occurrence(target, replace(event, start=start, end=end, raw_ics=""),
                                  scope=self.sync.ALL_EVENTS)
        after = recurrence.expand(self.sync.all_events_between(at(2026, 9, 1), at(2026, 12, 1)),
                                  at(2026, 9, 1), at(2026, 12, 1))
        self.assertEqual(len(after), 5)
        self.assertTrue(all(o.start.weekday() == 1 for o in after))


class EveningOccurrences(WithASeries):
    """9 pm in New York is already tomorrow in UTC."""

    def test_moving_one_evening_occurrence_leaves_no_copy_behind(self):
        for start, day in ((at(2026, 6, 1, 21), at(2026, 9, 13, 0)),
                           (at(2026, 6, 1, 21), at(2026, 12, 6, 0))):
            with self.subTest(week=day.date()):
                self.setUp()
                event = self.series(start=start)
                target = recurrence.expand([event], day, day + timedelta(days=7))[0]
                self.sync.save_occurrence(
                    target, replace(target.event, start=target.start + timedelta(minutes=30),
                                    end=target.end + timedelta(minutes=30), raw_ics=""),
                    scope=self.sync.THIS_EVENT)
                found = recurrence.expand(
                    self.sync.all_events_between(day, day + timedelta(days=7)),
                    day, day + timedelta(days=7))
                self.assertEqual([o.start for o in found],
                                 [target.start + timedelta(minutes=30)])

    def test_a_utc_override_from_elsewhere_is_shown_once(self):
        text = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\n"
                "UID:u\r\nDTSTART;TZID=America/New_York:20260601T210000\r\n"
                "DTEND;TZID=America/New_York:20260601T220000\r\nRRULE:FREQ=WEEKLY\r\n"
                "END:VEVENT\r\nBEGIN:VEVENT\r\nUID:u\r\n"
                "DTSTART;TZID=America/New_York:20260914T213000\r\n"
                "DTEND;TZID=America/New_York:20260914T223000\r\n"
                "RECURRENCE-ID:20260915T010000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        event = ical.parse_calendar_text(text, "cal")[0]
        event.raw_ics = text
        day = new_york(2026, 9, 13, 0)
        found = recurrence.expand([event], day, day + timedelta(days=7))
        self.assertEqual([o.start for o in found], [new_york(2026, 9, 14, 21, 30)])


class TheSeriesHistoryIsKept(WithASeries):
    """Deleted and one-off-changed occurrences survive a move or a split."""

    def with_history(self, start=None):
        event = self.series(start=start or at(2026, 9, 7))
        found = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))
        self.sync.delete_occurrence(found[5], scope=self.sync.THIS_EVENT)   # 12 Oct
        event = self.sync.storage.get_event(self.calendar.id, event.uid)
        found = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))
        renamed = found[6]                                                   # 26 Oct
        self.sync.save_occurrence(renamed, replace(renamed.event, start=renamed.start,
                                                   end=renamed.end, summary="Special",
                                                   raw_ics=""),
                                  scope=self.sync.THIS_EVENT)
        return self.sync.storage.get_event(self.calendar.id, event.uid)

    def everything(self):
        window = (at(2026, 9, 1), at(2026, 12, 1))
        return recurrence.expand(self.sync.all_events_between(*window), *window)

    def drag(self, occurrence, scope, minutes=30):
        self.sync.save_occurrence(
            occurrence, replace(occurrence.event, start=occurrence.start + timedelta(minutes=minutes),
                                end=occurrence.end + timedelta(minutes=minutes), raw_ics=""),
            scope=scope)

    def check(self, before):
        after = self.everything()
        self.assertEqual(len(after), len(before), "a deleted occurrence came back")
        self.assertNotIn(date(2026, 10, 12), [o.start.date() for o in after])
        self.assertEqual([o.start.date() for o in after if o.summary == "Special"],
                         [date(2026, 10, 26)])

    def test_this_and_following(self):
        event = self.with_history()
        before = self.everything()
        target = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))[2]
        self.drag(target, self.sync.THIS_AND_FOLLOWING)
        self.check(before)
        self.assertTrue(all(o.start.minute == 30 for o in self.everything()
                            if o.start.date() >= date(2026, 9, 21)))

    def test_this_and_following_from_the_first(self):
        event = self.with_history()
        before = self.everything()
        self.drag(recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))[0],
                  self.sync.THIS_AND_FOLLOWING)
        self.check(before)

    def test_all_events(self):
        event = self.with_history()
        before = self.everything()
        self.drag(recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))[3],
                  self.sync.ALL_EVENTS)
        self.check(before)
        self.assertTrue(all(o.start.minute == 30 for o in self.everything()))

    def test_an_evening_series_across_daylight_saving(self):
        event = self.with_history(start=at(2026, 9, 7, 21))
        before = self.everything()
        target = recurrence.expand([event], at(2026, 9, 1), at(2026, 12, 1))[2]
        self.drag(target, self.sync.THIS_AND_FOLLOWING)
        self.check(before)
