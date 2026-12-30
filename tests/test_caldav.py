"""Talking to a real CalDAV server.

These tests start `Radicale <https://radicale.org>`_ on localhost and drive the
CalDAV backend against it, so they cover the parts that a mocked server would
not: what the wire format actually looks like, whether an update lands on the
same resource, whether ETags come back, and whether a conditional write really
does fail when someone else has edited the event.

Radicale is a test-only dependency.  If it is not installed the whole module
skips, so ``make test`` still works on a machine without it::

    pip install radicale
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

# Only ever run as `python -m radicale` in a subprocess below, so this asks
# whether it is installed rather than importing it for its own sake.
HAVE_RADICALE = importlib.util.find_spec("radicale") is not None

from kairos.models import CALDAV, Account, Alarm, Event, local_timezone, start_of_day

#: Chosen to stay clear of Radicale's default 5232 in case the user is
#: running their own.
PORT = 8973


def free_port_or_skip() -> None:
    import socket
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            raise unittest.SkipTest(f"port {PORT} is already in use")


@unittest.skipUnless(HAVE_RADICALE, "radicale is not installed (pip install radicale)")
class CalDAVServerTestCase(unittest.TestCase):
    """Base class that runs one Radicale for the whole class."""

    server: subprocess.Popen
    directory: str

    @classmethod
    def setUpClass(cls):
        free_port_or_skip()
        cls.directory = tempfile.mkdtemp(prefix="kairos-caldav-")
        users = os.path.join(cls.directory, "users")
        with open(users, "w", encoding="utf-8") as handle:
            handle.write("tester:secret123\n")

        config = os.path.join(cls.directory, "radicale.conf")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write(
                f"[server]\nhosts = 127.0.0.1:{PORT}\n"
                f"[auth]\ntype = htpasswd\nhtpasswd_filename = {users}\n"
                f"htpasswd_encryption = plain\n"
                f"[storage]\nfilesystem_folder = {os.path.join(cls.directory, 'collections')}\n"
                f"[logging]\nlevel = error\n"
            )

        cls.server = subprocess.Popen(
            [sys.executable, "-m", "radicale", "--config", config],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cls._wait_for_server()

        # Kairos refuses plain http unless told otherwise; localhost is the
        # exact case that preference exists for.
        from kairos.config import settings
        settings.set("allow_insecure_http", True)

        cls.base = f"http://127.0.0.1:{PORT}/tester/"
        cls.account = Account(id="test-account", name="Radicale", kind=CALDAV,
                              url=cls.base, username="tester")

        import caldav
        client = caldav.DAVClient(url=cls.base, username="tester", password="secret123")
        client.principal().make_calendar(name="Home")

    @classmethod
    def _wait_for_server(cls) -> None:
        for _ in range(80):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=1)
                return
            except urllib.error.HTTPError:
                return                      # 401 means it is up and asking for auth
            except Exception:
                time.sleep(0.25)
        raise unittest.SkipTest("radicale did not start")

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        try:
            cls.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.server.kill()
        shutil.rmtree(cls.directory, ignore_errors=True)

    def setUp(self):
        from kairos.backends.caldav_backend import CalDAVBackend
        self.backend = CalDAVBackend(self.account, password="secret123")
        self.calendar = self.backend.discover_calendars()[0]
        self.now = datetime.now(tz=local_timezone()).replace(
            minute=0, second=0, microsecond=0
        )

    def tearDown(self):
        for event in self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=400), self.now + timedelta(days=400)
        ):
            self.backend.delete_event(self.calendar, event)

    def make(self, summary="Event", hours_ahead=2, length=1, **kwargs):
        start = self.now + timedelta(hours=hours_ahead)
        event = Event.new(self.calendar.id, start, start + timedelta(hours=length), summary)
        for key, value in kwargs.items():
            setattr(event, key, value)
        return event

    def fetch(self):
        return self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=2), self.now + timedelta(days=30)
        )


class Discovery(CalDAVServerTestCase):
    def test_finds_the_calendar(self):
        self.assertEqual(self.calendar.name, "Home")
        self.assertTrue(self.calendar.url.startswith("http://127.0.0.1"))

    def test_gives_it_a_stable_id(self):
        again = self.backend.discover_calendars()[0]
        self.assertEqual(again.id, self.calendar.id)

    def test_reports_a_wrong_password_as_an_authentication_failure(self):
        from kairos.backends.base import AuthenticationError
        from kairos.backends.caldav_backend import CalDAVBackend
        wrong = CalDAVBackend(self.account, password="not-the-password")
        with self.assertRaises(AuthenticationError):
            wrong.discover_calendars()

    def test_the_password_never_appears_in_an_error_message(self):
        from kairos.backends.base import BackendError
        from kairos.backends.caldav_backend import CalDAVBackend
        wrong = CalDAVBackend(self.account, password="hunter2-secret")
        try:
            wrong.discover_calendars()
        except BackendError as exc:
            self.assertNotIn("hunter2-secret", str(exc))


class WritingAndReading(CalDAVServerTestCase):
    def test_create_then_read_back(self):
        original = self.make("Server event", location="Room 3",
                             description="Notes", alarms=[Alarm(15), Alarm(60)])
        saved = self.backend.save_event(self.calendar, original)
        self.assertTrue(saved.href)

        found = self.fetch()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].summary, "Server event")
        self.assertEqual(found[0].location, "Room 3")
        self.assertEqual(found[0].description, "Notes")
        self.assertEqual(found[0].start, original.start)
        self.assertEqual(sorted(a.minutes_before for a in found[0].alarms), [15, 60])

    def test_the_server_gives_us_an_etag(self):
        self.backend.save_event(self.calendar, self.make())
        self.assertTrue(self.fetch()[0].etag)

    def test_an_edit_updates_in_place_rather_than_duplicating(self):
        self.backend.save_event(self.calendar, self.make("Before"))
        existing = self.fetch()[0]
        self.backend.save_event(self.calendar, existing.copy(summary="After", raw_ics=""))

        found = self.fetch()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].summary, "After")

    def test_all_day_events_keep_their_span(self):
        start = start_of_day(date.today() + timedelta(days=3))
        event = Event.new(self.calendar.id, start, start + timedelta(days=2),
                          "Two day trip", all_day=True)
        self.backend.save_event(self.calendar, event)

        found = [e for e in self.fetch() if e.summary == "Two day trip"]
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].all_day)
        self.assertEqual(found[0].start, start)
        self.assertEqual(found[0].end, start + timedelta(days=2))

    def test_a_repeating_event_comes_back_as_one_master(self):
        from kairos import recurrence
        event = self.make("Weekly thing", hours_ahead=24, rrule="FREQ=WEEKLY;COUNT=4")
        self.backend.save_event(self.calendar, event)

        found = [e for e in self.fetch() if e.summary == "Weekly thing"]
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].rrule.upper().startswith("FREQ=WEEKLY"))

        occurrences = recurrence.expand(found, self.now, self.now + timedelta(days=60))
        self.assertEqual(len(occurrences), 4)

    def test_delete(self):
        self.backend.save_event(self.calendar, self.make("Doomed"))
        self.backend.delete_event(self.calendar, self.fetch()[0])
        self.assertEqual(self.fetch(), [])

    def test_deleting_twice_is_not_an_error(self):
        self.backend.save_event(self.calendar, self.make("Doomed"))
        event = self.fetch()[0]
        self.backend.delete_event(self.calendar, event)
        self.backend.delete_event(self.calendar, event)   # must not raise

    def test_a_read_only_calendar_refuses_writes(self):
        from kairos.backends.base import BackendError
        read_only = self.calendar
        read_only.read_only = True
        try:
            with self.assertRaises(BackendError):
                self.backend.save_event(read_only, self.make())
        finally:
            read_only.read_only = False


class ConcurrentEdits(CalDAVServerTestCase):
    def test_a_stale_etag_is_detected_and_the_users_edit_still_wins(self):
        """Kairos sends If-Match, notices the 412, and keeps the user's work.

        Overwriting the other change is a deliberate choice: Kairos has no
        merge UI, and silently discarding what the person just typed would be
        the worse outcome.  See README, "Conflicts".
        """
        mine = self.backend.save_event(self.calendar, self.make("Contested"))
        self.assertTrue(mine.etag)

        # Someone else edits the same resource, moving the ETag on.
        self.backend.save_event(
            self.calendar, mine.copy(summary="Their version", etag=None, raw_ics="")
        )

        with self.assertLogs("kairos.backends.caldav_backend", level="WARNING") as logs:
            result = self.backend.save_event(
                self.calendar, mine.copy(summary="My version", raw_ics="")
            )
        self.assertTrue(any("changed on the server" in line for line in logs.output))

        found = [e for e in self.fetch() if e.uid == mine.uid]
        self.assertEqual(len(found), 1, "the conflict created a duplicate")
        self.assertEqual(found[0].summary, "My version")
        self.assertTrue(result.etag)


class ChangeDetection(CalDAVServerTestCase):
    def test_the_sync_token_only_moves_when_something_changes(self):
        before = self.backend.current_sync_token(self.calendar)
        self.assertTrue(before, "server did not provide a ctag")
        self.assertEqual(self.backend.current_sync_token(self.calendar), before)

        self.backend.save_event(self.calendar, self.make("Moves the token"))
        self.assertNotEqual(self.backend.current_sync_token(self.calendar), before)


class SyncRoundTrip(CalDAVServerTestCase):
    """The SyncManager's offline queue, against a real server."""

    def setUp(self):
        super().setUp()
        import tempfile as tf
        from kairos.accounts import AccountStore
        from kairos.security import credentials
        from kairos.storage import Storage
        from kairos.sync import SyncManager

        credentials.set_password(self.account.id, "secret123")
        accounts = AccountStore(path=os.path.join(self.directory, "accounts.json"))
        accounts.add(self.account)
        storage = Storage(os.path.join(tf.mkdtemp(prefix="kairos-sync-"), "cache.db"))
        self.manager = SyncManager(store=storage, accounts=accounts)
        self.manager.storage.save_calendar(self.calendar)

    def tearDown(self):
        self.manager.storage.close()
        super().tearDown()

    def cached_calendar(self):
        return [c for c in self.manager.storage.list_calendars()
                if c.account_id == self.account.id][0]

    def test_a_full_sync_pulls_the_servers_events_into_the_cache(self):
        self.backend.save_event(self.calendar, self.make("From the server"))
        self.manager._full_sync()
        self.assertEqual(self.manager.storage.count_events(self.cached_calendar().id), 1)

    def test_an_event_written_offline_is_pushed_on_the_next_sync(self):
        from kairos.storage import PENDING_SAVE
        calendar = self.cached_calendar()
        event = Event.new(calendar.id, self.now + timedelta(hours=6),
                          self.now + timedelta(hours=7), "Made in Kairos")
        event.alarms = [Alarm(30)]
        self.manager.storage.save_event(event, pending=PENDING_SAVE)

        self.manager._push_pending()

        self.assertEqual(self.manager.storage.pending_changes(), [])
        found = [e for e in self.fetch() if e.summary == "Made in Kairos"]
        self.assertEqual(len(found), 1)
        self.assertEqual([a.minutes_before for a in found[0].alarms], [30])

    def test_a_deletion_made_offline_is_pushed(self):
        self.backend.save_event(self.calendar, self.make("To be removed"))
        self.manager._full_sync()

        calendar = self.cached_calendar()
        cached = self.manager.storage.events_in_range(
            [calendar.id], self.now, self.now + timedelta(days=1)
        )
        self.manager.storage.mark_event_deleted(calendar.id, cached[0].uid)
        self.manager._push_pending()

        self.assertEqual(self.fetch(), [])


if __name__ == "__main__":
    unittest.main()


class SingleOccurrences(CalDAVServerTestCase):
    """Changing one instance of a repeating series, against a real server.

    A series is one resource holding a master VEVENT plus an override per
    changed instance, so "just this one" means rewriting that resource — not
    writing a second one. These check the round trip through Radicale, since
    that is the only way to know the document we produce is one a server will
    accept and hand back unchanged.
    """

    def weekly(self, summary="Standup"):
        """A weekly series starting a week ago, saved to the server."""
        start = (self.now - timedelta(days=7)).replace(hour=9)
        event = Event.new(self.calendar.id, start, start + timedelta(minutes=30),
                          summary)
        event.rrule = "FREQ=WEEKLY"
        return self.backend.save_event(self.calendar, event)

    def occurrences(self, event, days=21):
        from kairos import recurrence
        return recurrence.expand([event],
                                 self.now - timedelta(days=8),
                                 self.now + timedelta(days=days))

    def stored(self):
        """The single event resource, freshly fetched."""
        events = self.fetch()
        self.assertEqual(len(events), 1, "expected exactly one resource")
        return events[0]

    def push(self, event, text):
        """Save a rewritten series document through the backend."""
        from dataclasses import replace as dataclass_replace
        return self.backend.save_event(self.calendar,
                                       dataclass_replace(event, raw_ics=text))

    # -- deleting one -------------------------------------------------

    def test_excluding_one_occurrence_leaves_the_rest(self):
        from kairos import ical
        saved = self.weekly()
        before = self.occurrences(saved)
        self.assertGreaterEqual(len(before), 3)

        target = before[1]
        self.push(saved, ical.exclude_occurrence(saved.raw_ics,
                                                 target.recurrence_id))

        after = self.occurrences(self.stored())
        self.assertEqual(len(after), len(before) - 1)
        self.assertNotIn(target.recurrence_id, [o.recurrence_id for o in after])

    def test_excluding_does_not_delete_the_resource(self):
        from kairos import ical
        saved = self.weekly()
        target = self.occurrences(saved)[1]
        self.push(saved, ical.exclude_occurrence(saved.raw_ics,
                                                 target.recurrence_id))
        self.assertEqual(len(self.fetch()), 1)

    # -- editing one --------------------------------------------------

    def test_overriding_one_occurrence_changes_only_that_one(self):
        from dataclasses import replace as dataclass_replace
        from kairos import ical
        saved = self.weekly()
        before = self.occurrences(saved)
        target = before[1]

        edited = dataclass_replace(
            saved, summary="Moved this week", rrule="", raw_ics="",
            start=target.start + timedelta(hours=5),
            end=target.end + timedelta(hours=5))
        self.push(saved, ical.override_occurrence(
            saved.raw_ics, target.recurrence_id, edited))

        after = self.occurrences(self.stored())
        self.assertEqual(len(after), len(before))
        moved = [o for o in after if o.summary == "Moved this week"]
        self.assertEqual(len(moved), 1, "the override did not come back")
        self.assertEqual(moved[0].start, target.start + timedelta(hours=5))

    def test_the_other_occurrences_keep_the_series_name(self):
        from dataclasses import replace as dataclass_replace
        from kairos import ical
        saved = self.weekly()
        target = self.occurrences(saved)[1]
        edited = dataclass_replace(saved, summary="Moved this week",
                                   rrule="", raw_ics="")
        self.push(saved, ical.override_occurrence(
            saved.raw_ics, target.recurrence_id, edited))

        after = self.occurrences(self.stored())
        others = [o for o in after if o.summary != "Moved this week"]
        self.assertEqual({o.summary for o in others}, {"Standup"})

    def test_an_override_can_be_replaced(self):
        """Editing the same occurrence twice must not stack up overrides."""
        from dataclasses import replace as dataclass_replace
        from kairos import ical
        saved = self.weekly()
        target = self.occurrences(saved)[1]

        for name in ("First change", "Second change"):
            current = self.stored()
            edited = dataclass_replace(current, summary=name, rrule="", raw_ics="")
            self.push(current, ical.override_occurrence(
                current.raw_ics, target.recurrence_id, edited))

        after = self.occurrences(self.stored())
        self.assertEqual([o.summary for o in after].count("Second change"), 1)
        self.assertEqual([o.summary for o in after].count("First change"), 0)

    def test_an_overridden_occurrence_can_then_be_excluded(self):
        from dataclasses import replace as dataclass_replace
        from kairos import ical
        saved = self.weekly()
        before = self.occurrences(saved)
        target = before[1]

        edited = dataclass_replace(saved, summary="Moved", rrule="", raw_ics="")
        self.push(saved, ical.override_occurrence(
            saved.raw_ics, target.recurrence_id, edited))

        current = self.stored()
        self.push(current, ical.exclude_occurrence(current.raw_ics,
                                                   target.recurrence_id))

        after = self.occurrences(self.stored())
        self.assertEqual(len(after), len(before) - 1)
        self.assertNotIn("Moved", [o.summary for o in after])


class SplittingASeries(CalDAVServerTestCase):
    """"This and all following" against a real server.

    The split writes a truncated rule to one resource and a whole new event
    to another, so this checks the server accepts both and hands them back
    describing the same set of occurrences.
    """

    def weekly(self, summary="Standup", rule="FREQ=WEEKLY"):
        start = (self.now - timedelta(days=7)).replace(hour=9)
        event = Event.new(self.calendar.id, start, start + timedelta(minutes=30),
                          summary)
        event.rrule = rule
        return self.backend.save_event(self.calendar, event)

    def occurrences(self, events=None, days=60):
        from kairos import recurrence
        return recurrence.expand(events if events is not None else self.fetch_all(),
                                 self.now - timedelta(days=8),
                                 self.now + timedelta(days=days))

    def fetch_all(self):
        return self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=30),
            self.now + timedelta(days=90))

    def push(self, event, text):
        from dataclasses import replace as dataclass_replace
        return self.backend.save_event(self.calendar,
                                       dataclass_replace(event, raw_ics=text))

    def test_a_truncated_series_is_accepted_and_read_back(self):
        from kairos import ical
        saved = self.weekly()
        before = self.occurrences([saved])
        self.assertGreaterEqual(len(before), 4)

        split = before[2].recurrence_id
        self.push(saved, ical.truncate_series(saved.raw_ics, split))

        after = self.occurrences()
        self.assertEqual(len(after), 2)
        self.assertTrue(all(o.recurrence_id < split for o in after))

    def test_a_counted_series_splits_without_count_and_until_together(self):
        """Radicale rejects a rule carrying both."""
        from kairos import ical
        saved = self.weekly(rule="FREQ=WEEKLY;COUNT=6")
        split = self.occurrences([saved])[2].recurrence_id
        self.push(saved, ical.truncate_series(saved.raw_ics, split, keep_count=2))
        self.assertEqual(len(self.occurrences()), 2)

    def test_the_two_halves_come_back_as_two_resources(self):
        from dataclasses import replace as dataclass_replace
        from kairos import ical
        from kairos.models import new_uid

        saved = self.weekly("Standup")
        before = self.occurrences([saved])
        split_at = before[2]

        self.push(saved, ical.truncate_series(saved.raw_ics,
                                              split_at.recurrence_id))
        self.backend.save_event(self.calendar, dataclass_replace(
            saved, uid=new_uid(), href=None, etag=None, raw_ics="",
            summary="Team sync", start=split_at.start,
            end=split_at.start + timedelta(minutes=30)))

        found = self.fetch_all()
        self.assertEqual(len(found), 2)
        after = self.occurrences(found)
        self.assertEqual(len(after), len(before))
        self.assertEqual({o.summary for o in after[:2]}, {"Standup"})
        self.assertEqual({o.summary for o in after[2:]}, {"Team sync"})


class DeletionSwitchedOff(CalDAVServerTestCase):
    """A deletion already queued when the user turns deleting off.

    Needs a real server: a local calendar clears its pending flag without
    pushing anything, so the queue is only meaningful for a remote one.
    """

    def setUp(self):
        super().setUp()
        from kairos.config import settings
        settings.set("allow_deleting_events", True)

    def tearDown(self):
        from kairos.config import settings
        settings.set("allow_deleting_events", True)
        super().tearDown()

    def synced(self):
        """A SyncManager wired to this Radicale, with one event on it."""
        import tempfile
        from pathlib import Path
        from kairos.accounts import AccountStore
        from kairos.storage import Storage
        from kairos.sync import SyncManager

        directory = Path(tempfile.mkdtemp(prefix="kairos-nodelete-dav-"))
        accounts = AccountStore(directory / "accounts.json")
        accounts.add(self.account)
        from kairos.security import credentials
        credentials.set_password(self.account.id, "secret123")

        manager = SyncManager(store=Storage(directory / "cache.db"),
                              accounts=accounts)
        manager.storage.save_calendar(self.calendar)
        saved = self.backend.save_event(self.calendar, self.make("Doomed"))
        manager.storage.save_event(saved)
        return manager, saved

    def test_a_queued_deletion_is_not_pushed(self):
        from kairos.config import settings
        manager, saved = self.synced()
        try:
            manager.storage.mark_event_deleted(self.calendar.id, saved.uid)
            settings.set("allow_deleting_events", False)
            manager._push_pending()

            self.assertEqual(len(self.fetch()), 1,
                             "the event was deleted from the server anyway")
            self.assertIsNotNone(
                manager.storage.get_event(self.calendar.id, saved.uid))
        finally:
            manager.storage.close()

    def test_the_deletion_still_happens_once_it_is_allowed_again(self):
        from kairos.config import settings
        manager, saved = self.synced()
        try:
            manager.storage.mark_event_deleted(self.calendar.id, saved.uid)
            settings.set("allow_deleting_events", False)
            manager._push_pending()
            self.assertEqual(len(self.fetch()), 1)

            settings.set("allow_deleting_events", True)
            manager._push_pending()
            self.assertEqual(len(self.fetch()), 0,
                             "the queued deletion was lost rather than held")
        finally:
            manager.storage.close()


class ServersThatMisbehave(CalDAVServerTestCase):
    """Calendars that come back empty when they are not.

    Reported: Kairos found the calendars on a real server but showed no
    events in any of them. Two causes look identical from the outside and
    both are silent — a server whose date filter matches nothing, and one
    that returns hrefs without the calendar data attached.
    """

    def test_a_date_filter_that_matches_nothing_falls_back(self):
        """Some servers ignore or mishandle time-range and return nothing."""
        self.backend.save_event(self.calendar, self.make("Invisible"))

        import caldav
        collection = caldav.Calendar(client=self.backend._connect(),
                                     url=self.calendar.url)
        real_search = collection.search
        self.backend._collection = lambda _c: collection

        def only_the_dated_query_fails(*args, **kwargs):
            # caldav's events() calls search() too, so stubbing search
            # outright would disable the fallback as well as the thing it
            # is meant to rescue. Only the ranged query goes blind.
            if kwargs.get("start") is not None or kwargs.get("end") is not None:
                return []
            return real_search(*args, **kwargs)

        collection.search = only_the_dated_query_fails
        try:
            found = self.backend.fetch_events(
                self.calendar, self.now - timedelta(days=2),
                self.now + timedelta(days=30))
        finally:
            collection.search = real_search
        self.assertEqual([e.summary for e in found], ["Invisible"],
                         "the fallback did not rescue the empty result")

    def test_objects_without_data_are_loaded_rather_than_skipped(self):
        """A calendar-query may return only hrefs; those used to be dropped."""
        self.backend.save_event(self.calendar, self.make("Lazy"))

        import caldav
        collection = caldav.Calendar(client=self.backend._connect(),
                                     url=self.calendar.url)
        results = collection.search(
            start=self.now - timedelta(days=2),
            end=self.now + timedelta(days=30), event=True, expand=False)
        self.assertTrue(results)

        item = results[0]
        item._data = None                      # as if the server sent no data
        recovered = self.backend._data_of(item)
        self.assertTrue(recovered, "the data was not fetched on demand")
        self.assertIn("Lazy", recovered)

    def test_an_ordinary_server_still_takes_one_request(self):
        """The fallback must not fire when the date filter works."""
        self.backend.save_event(self.calendar, self.make("Ordinary"))

        import caldav
        collection = caldav.Calendar(client=self.backend._connect(),
                                     url=self.calendar.url)
        calls = []
        real_events = collection.events
        collection.events = lambda *a, **k: (calls.append(1), real_events())[1]
        self.backend._collection = lambda _c: collection
        try:
            found = self.backend.fetch_events(
                self.calendar, self.now - timedelta(days=2),
                self.now + timedelta(days=30))
        finally:
            collection.events = real_events
        self.assertEqual([e.summary for e in found], ["Ordinary"])
        self.assertEqual(calls, [], "asked for everything when it need not")


class AServerWithNoWorkingReport(CalDAVServerTestCase):
    """Both calendar-query routes return nothing, as on some servers.

    Reported against a Synology NAS: calendars discovered, every one of them
    empty. A REPORT that answers with nothing rather than with an error is
    indistinguishable from an empty calendar, so Kairos falls back to a plain
    PROPFIND listing and a GET per resource.
    """

    def blinded(self):
        """A collection whose calendar-query always comes back empty."""
        import caldav
        collection = caldav.Calendar(client=self.backend._connect(),
                                     url=self.calendar.url)
        collection.search = lambda *a, **k: []
        self.backend._collection = lambda _c: collection
        return collection

    def test_the_events_are_still_found(self):
        self.backend.save_event(self.calendar, self.make("Hidden by REPORT"))
        self.blinded()
        found = self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=2),
            self.now + timedelta(days=30))
        self.assertEqual([e.summary for e in found], ["Hidden by REPORT"])

    def test_several_events_all_come_back(self):
        for index in range(4):
            self.backend.save_event(self.calendar, self.make(f"Event {index}",
                                                             hours_ahead=index + 1))
        self.blinded()
        found = self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=2),
            self.now + timedelta(days=30))
        self.assertEqual(len(found), 4)

    def test_they_are_parsed_not_just_counted(self):
        self.backend.save_event(self.calendar,
                                self.make("Dentist", location="High Street"))
        self.blinded()
        found = self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=2),
            self.now + timedelta(days=30))
        self.assertEqual(found[0].location, "High Street")
        self.assertTrue(found[0].href)

    def test_an_empty_calendar_is_still_empty(self):
        """The fallback must not invent anything."""
        self.blinded()
        self.assertEqual(self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=2),
            self.now + timedelta(days=30)), [])

    def test_the_fallback_is_not_used_when_a_report_works(self):
        self.backend.save_event(self.calendar, self.make("Ordinary"))
        import caldav
        collection = caldav.Calendar(client=self.backend._connect(),
                                     url=self.calendar.url)
        calls = []
        real_children = collection.children
        collection.children = lambda *a, **k: (calls.append(1),
                                               real_children(*a, **k))[1]
        self.backend._collection = lambda _c: collection
        try:
            found = self.backend.fetch_events(
                self.calendar, self.now - timedelta(days=2),
                self.now + timedelta(days=30))
        finally:
            collection.children = real_children
        self.assertEqual([e.summary for e in found], ["Ordinary"])
        self.assertEqual(calls, [], "listed the collection needlessly")


class AnAbridgedCalendarQuery(CalDAVServerTestCase):
    """A server whose calendar-query returns less than the resource holds.

    Reported against Synology: every event arrived without its reminders,
    while everything else about it was correct. A calendar-query is entitled
    to return an abridged copy of a resource, and there is no way to tell
    from the outside that it has — the events look fine, they simply have no
    VALARM in them. Bodies therefore come from a calendar-multiget, which
    means "give me these, entire".
    """

    def with_alarm(self, summary="Standup", minutes=10):
        from kairos.models import Alarm
        event = self.make(summary)
        event.alarms = [Alarm(minutes)]
        return self.backend.save_event(self.calendar, event)

    def blind_the_query(self):
        """Strip VALARMs from what the calendar-query returns, as Synology does."""
        import caldav
        collection = caldav.Calendar(client=self.backend._connect(),
                                     url=self.calendar.url)
        real_search = collection.search

        def abridged(*args, **kwargs):
            found = real_search(*args, **kwargs)
            for item in found:
                text = getattr(item, "data", None)
                if text and "BEGIN:VALARM" in text:
                    item.data = re.sub(r"BEGIN:VALARM.*?END:VALARM\r?\n", "",
                                       text, flags=re.S)
            return found

        collection.search = abridged
        self.backend._collection = lambda _c: collection
        return collection

    def fetched(self):
        return self.backend.fetch_events(
            self.calendar, self.now - timedelta(days=2),
            self.now + timedelta(days=30))

    def test_the_reminder_survives_an_abridged_query(self):
        self.with_alarm(minutes=10)
        self.blind_the_query()
        found = self.fetched()
        self.assertEqual(len(found), 1)
        self.assertEqual([a.minutes_before for a in found[0].alarms], [10],
                         "the reminder was lost with the abridged copy")

    def test_several_events_keep_theirs(self):
        for index, minutes in enumerate((5, 15, 30)):
            self.with_alarm(f"Event {index}", minutes)
        self.blind_the_query()
        found = self.fetched()
        self.assertEqual(len(found), 3)
        self.assertEqual(sorted(a.minutes_before for e in found for a in e.alarms),
                         [5, 15, 30])

    def test_the_rest_of_the_event_is_unharmed(self):
        self.with_alarm()
        self.blind_the_query()
        event = self.fetched()[0]
        self.assertEqual(event.summary, "Standup")
        self.assertTrue(event.href)
        self.assertTrue(event.raw_ics)

    def test_an_event_with_no_reminder_stays_that_way(self):
        self.backend.save_event(self.calendar, self.make("Plain"))
        self.blind_the_query()
        self.assertEqual(self.fetched()[0].alarms, [])

    def test_a_server_that_refuses_multiget_still_works(self):
        """It must degrade to the query's own copy, not to nothing."""
        self.backend.save_event(self.calendar, self.make("Plain"))
        collection = self.blind_the_query()
        collection.calendar_multiget = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("no multiget here"))
        found = self.fetched()
        self.assertEqual([e.summary for e in found], ["Plain"])

    def test_batching_covers_every_resource(self):
        """More resources than fit in one multiget request."""
        from kairos.backends import caldav_backend
        for index in range(7):
            self.with_alarm(f"Event {index}", 10)
        self.blind_the_query()
        original = caldav_backend.MULTIGET_BATCH
        caldav_backend.MULTIGET_BATCH = 2      # force several batches
        try:
            found = self.fetched()
        finally:
            caldav_backend.MULTIGET_BATCH = original
        self.assertEqual(len(found), 7)
        self.assertTrue(all(e.alarms for e in found),
                        "a batch boundary dropped some reminders")


class MovingBetweenCollections(CalDAVServerTestCase):
    """A calendar change against a real server.

    Reported as "it creates a copy of that event rather than just updating
    it". The PUT went to the href the event already had — in the *old*
    collection — so the old resource was updated in place and a second row
    appeared in the cache under the new calendar.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import caldav
        client = caldav.DAVClient(url=cls.base, username="tester",
                                  password="secret123")
        try:
            client.principal().make_calendar(name="Other")
        except Exception:
            pass

    def setUp(self):
        super().setUp()
        found = {c.name: c for c in self.backend.discover_calendars()}
        self.home = found["Home"]
        self.other = found["Other"]

    def tearDown(self):
        for calendar in (self.home, self.other):
            for event in self.backend.fetch_events(
                    calendar, self.now - timedelta(days=400),
                    self.now + timedelta(days=400)):
                self.backend.delete_event(calendar, event)

    def contents(self, calendar):
        return [e.summary for e in self.backend.fetch_events(
            calendar, self.now - timedelta(days=2), self.now + timedelta(days=30))]

    def test_a_move_leaves_one_copy_on_the_server(self):
        saved = self.backend.save_event(self.home, self.make("Dentist"))
        self.assertEqual(self.contents(self.home), ["Dentist"])

        # What a move does: create in the new collection, delete from the old.
        from dataclasses import replace
        moved = replace(saved, calendar_id=self.other.id, href=None,
                        etag=None, sequence=0, raw_ics="")
        self.backend.save_event(self.other, moved)
        self.backend.delete_event(self.home, saved)

        self.assertEqual(self.contents(self.home), [])
        self.assertEqual(self.contents(self.other), ["Dentist"])

    def test_writing_with_the_old_href_is_what_caused_the_copy(self):
        """Kept as the record of the bug: the stale href wins over the collection."""
        saved = self.backend.save_event(self.home, self.make("Dentist"))
        from dataclasses import replace
        # The old behaviour: change the calendar but keep href and etag.
        naive = replace(saved, calendar_id=self.other.id, raw_ics="")
        self.backend.save_event(self.other, naive)

        self.assertEqual(self.contents(self.home), ["Dentist"],
                         "the PUT should have landed back in the old collection")
        self.assertEqual(self.contents(self.other), [],
                         "and nothing should have reached the new one")

    def test_the_moved_event_keeps_its_uid(self):
        saved = self.backend.save_event(self.home, self.make("Dentist"))
        from dataclasses import replace
        moved = replace(saved, calendar_id=self.other.id, href=None,
                        etag=None, sequence=0, raw_ics="")
        written = self.backend.save_event(self.other, moved)
        self.backend.delete_event(self.home, saved)

        found = self.backend.fetch_events(
            self.other, self.now - timedelta(days=2), self.now + timedelta(days=30))
        self.assertEqual(found[0].uid, saved.uid)
        self.assertTrue(written.href.rstrip("/").rsplit("/", 2)[-2] !=
                        saved.href.rstrip("/").rsplit("/", 2)[-2],
                        "the new resource should be in a different collection")


class OnlyWhatChanged(CalDAVServerTestCase):
    """RFC 6578 sync-collection against a real server.

    Radicale supports it, as does the Synology NAS this was written for;
    the NAS was checked by hand, counts only.
    """

    def changes_since(self, token):
        return self.backend.fetch_changes(self.calendar, token)

    def test_the_server_hands_out_a_token(self):
        self.assertTrue(self.backend.dav_sync_token(self.calendar))

    def test_nothing_changed_means_nothing_reported(self):
        self.backend.save_event(self.calendar, self.make("Standup"))
        token = self.backend.dav_sync_token(self.calendar)
        changes = self.changes_since(token)
        self.assertEqual((changes.changed, changes.removed), ([], []))
        self.assertTrue(changes.token)

    def test_a_new_event_is_reported_with_its_reminder(self):
        token = self.backend.dav_sync_token(self.calendar)
        event = self.make("Dentist")
        event.alarms = [Alarm(30)]
        self.backend.save_event(self.calendar, event)
        changes = self.changes_since(token)
        self.assertEqual([e.summary for e in changes.changed], ["Dentist"])
        self.assertEqual([a.minutes_before for a in changes.changed[0].alarms], [30])
        self.assertTrue(changes.changed[0].href)

    def test_an_edit_is_reported(self):
        saved = self.backend.save_event(self.calendar, self.make("Before"))
        token = self.backend.dav_sync_token(self.calendar)
        self.backend.save_event(self.calendar, self.fetch()[0].copy(summary="After", raw_ics=""))
        changes = self.changes_since(token)
        self.assertEqual([e.summary for e in changes.changed], ["After"])
        self.assertEqual(changes.changed[0].uid, saved.uid)

    def test_a_deletion_is_reported_as_a_removal(self):
        saved = self.backend.save_event(self.calendar, self.make("Doomed"))
        token = self.backend.dav_sync_token(self.calendar)
        self.backend.delete_event(self.calendar, self.fetch()[0])
        changes = self.changes_since(token)
        self.assertEqual(changes.changed, [])
        from kairos.backends.caldav_backend import _path_of
        self.assertEqual([_path_of(h) for h in changes.removed], [_path_of(saved.href)])

    def test_the_new_token_moves_on(self):
        token = self.backend.dav_sync_token(self.calendar)
        self.backend.save_event(self.calendar, self.make("Standup"))
        first = self.changes_since(token)
        self.assertNotEqual(first.token, token)
        self.assertEqual(self.changes_since(first.token).changed, [])

    def test_a_bogus_token_is_refused_not_misread(self):
        from kairos.backends import SyncTokenRejected
        with self.assertRaises(SyncTokenRejected):
            self.changes_since("http://radicale.org/ns/sync/not-a-real-token")

    def test_a_second_sync_through_kairos_fetches_only_the_change(self):
        import tempfile
        from pathlib import Path
        from kairos.accounts import AccountStore
        from kairos.security import credentials
        from kairos.storage import Storage
        from kairos.sync import SyncManager

        directory = Path(tempfile.mkdtemp(prefix="kairos-incremental-dav-"))
        accounts = AccountStore(directory / "accounts.json")
        accounts.add(self.account)
        credentials.set_password(self.account.id, "secret123")
        manager = SyncManager(store=Storage(directory / "cache.db"), accounts=accounts)
        try:
            self.backend.save_event(self.calendar, self.make("Standup"))
            manager._full_sync()
            self.assertTrue([c for c in manager.storage.list_calendars()
                             if c.id == self.calendar.id][0].dav_sync_token)

            self.backend.save_event(self.calendar, self.make("Dentist", hours_ahead=4))
            from kairos.backends.caldav_backend import CalDAVBackend
            full_downloads = []
            original = CalDAVBackend.fetch_events
            CalDAVBackend.fetch_events = lambda *a, **k: (full_downloads.append(1),
                                                          original(*a, **k))[1]
            try:
                manager._full_sync()
            finally:
                CalDAVBackend.fetch_events = original

            self.assertEqual(full_downloads, [], "downloaded everything again")
            summaries = sorted(e.summary for e in manager.storage.events_in_range(
                [self.calendar.id], self.now - timedelta(days=2), self.now + timedelta(days=30)))
            self.assertEqual(summaries, ["Dentist", "Standup"])
        finally:
            manager.storage.close()


class _WithAManager:
    def manager(self):
        import tempfile as tf
        from kairos.accounts import AccountStore
        from kairos.security import credentials
        from kairos.storage import Storage
        from kairos.sync import SyncManager

        credentials.set_password(self.account.id, "secret123")
        accounts = AccountStore(path=os.path.join(tf.mkdtemp(), "accounts.json"))
        accounts.add(self.account)
        manager = SyncManager(store=Storage(os.path.join(tf.mkdtemp(), "cache.db")),
                              accounts=accounts)
        manager.storage.save_calendar(self.calendar)
        self.addCleanup(manager.storage.close)
        return manager

    def on_server(self, first, last):
        from kairos import recurrence
        events = self.backend.fetch_events(self.calendar, first, last)
        return recurrence.expand(events, first, last)


class RepeatingOnTheServer(_WithAManager, CalDAVServerTestCase):
    """Custom repeats, end dates, and dragging a long-running series."""

    def test_an_end_date_is_accepted_and_honoured(self):
        from kairos import ical
        start = (self.now + timedelta(days=1)).replace(hour=9)
        last_day = (start + timedelta(days=13)).date()
        event = Event.new(self.calendar.id, start, start + timedelta(minutes=30), "Daily")
        event.rrule = ical.with_end("FREQ=DAILY", until=last_day)
        self.backend.save_event(self.calendar, event)

        found = self.on_server(self.now, self.now + timedelta(days=60))
        self.assertEqual(len(found), 14)
        self.assertEqual(found[-1].start.date(), last_day)

    def test_an_all_day_end_date_is_accepted_and_honoured(self):
        from kairos import ical
        start = start_of_day(date.today() + timedelta(days=1))
        last_day = start.date() + timedelta(days=21)
        event = Event.new(self.calendar.id, start, start + timedelta(days=1),
                          "Bins", all_day=True)
        event.rrule = ical.with_end("FREQ=WEEKLY", until=last_day, all_day=True)
        self.backend.save_event(self.calendar, event)

        found = self.on_server(self.now - timedelta(days=1), self.now + timedelta(days=60))
        self.assertEqual(len(found), 4)

    def test_a_custom_weekly_rule_round_trips(self):
        from kairos import ical
        start = start_of_day(date.today() + timedelta(days=1)).replace(hour=9)
        rule = ical.with_end(ical.custom_rule("WEEKLY", 2, ["MO", "WE", "FR"]),
                             count=9)
        event = Event.new(self.calendar.id, start, start + timedelta(hours=1), "Gym")
        event.rrule = rule
        self.backend.save_event(self.calendar, event)

        stored = self.backend.fetch_events(self.calendar, self.now,
                                           self.now + timedelta(days=90))
        self.assertEqual(ical.read_custom_rule(stored[0].rrule),
                         ("WEEKLY", 2, ("MO", "WE", "FR")))
        self.assertEqual(len(self.on_server(self.now, self.now + timedelta(days=90))), 9)

    def test_dragging_a_long_running_series_with_this_and_following(self):
        """The reported bug, pushed to a real server and read back from it."""
        from kairos import recurrence
        from kairos.ui.week_view import dragged_times
        from dataclasses import replace as dataclass_replace

        manager = self.manager()
        start = (self.now - timedelta(days=120)).replace(hour=9)
        event = Event.new(self.calendar.id, start, start + timedelta(minutes=30), "Standup")
        event.rrule = "FREQ=WEEKLY"
        self.backend.save_event(self.calendar, event)
        manager._full_sync()

        window = (self.now, self.now + timedelta(days=7))
        cached = manager.all_events_between(*window)
        occurrence = recurrence.expand(cached, *window)[0]
        new_start, new_end = dragged_times(occurrence, minutes=60, days=0,
                                           resizing=False)
        manager.save_occurrence(
            occurrence,
            dataclass_replace(occurrence.event, start=new_start, end=new_end, raw_ics=""),
            scope=manager.THIS_AND_FOLLOWING)
        manager._push_pending()
        self.assertEqual(manager.storage.pending_changes(), [])

        this_week = self.on_server(*window)
        self.assertEqual([o.start for o in this_week], [new_start],
                         "the series is not on the server where it was dragged")
        later = self.on_server(self.now + timedelta(days=28), self.now + timedelta(days=35))
        self.assertEqual([o.start.hour for o in later], [10])
        earlier = self.on_server(self.now - timedelta(days=35), self.now - timedelta(days=28))
        self.assertEqual([o.start.hour for o in earlier], [9])


class SplitsKeepHistoryOnTheServer(_WithAManager, CalDAVServerTestCase):
    def test_a_split_with_deleted_and_changed_occurrences_round_trips(self):
        from dataclasses import replace as dataclass_replace
        from kairos import recurrence

        manager = self.manager()
        start = (self.now - timedelta(days=21)).replace(hour=21)       # an evening
        event = Event.new(self.calendar.id, start, start + timedelta(hours=1), "Evening")
        event.rrule = "FREQ=WEEKLY"
        self.backend.save_event(self.calendar, event)
        manager._full_sync()

        window = (self.now - timedelta(days=28), self.now + timedelta(days=70))

        def expanded():
            return recurrence.expand(manager.all_events_between(*window), *window)

        found = expanded()
        manager.delete_occurrence(found[5], scope=manager.THIS_EVENT)
        found = expanded()
        manager.save_occurrence(found[6], dataclass_replace(
            found[6].event, start=found[6].start + timedelta(minutes=45),
            end=found[6].end + timedelta(minutes=45), raw_ics=""),
            scope=manager.THIS_EVENT)
        manager._push_pending()
        manager._full_sync()
        before = [(o.start, o.summary) for o in expanded()]

        target = expanded()[3]
        manager.save_occurrence(target, dataclass_replace(
            target.event, start=target.start + timedelta(minutes=30),
            end=target.end + timedelta(minutes=30), raw_ics=""),
            scope=manager.THIS_AND_FOLLOWING)
        manager._push_pending()
        self.assertEqual(manager.storage.pending_changes(), [])

        on_server = self.on_server(*window)
        self.assertEqual(len(on_server), len(before))
        shifted = [start + (timedelta(minutes=30) if index >= 3 and index != 6 else timedelta(0))
                   for index, (start, _summary) in enumerate(before)]
        self.assertEqual(sorted(o.start for o in on_server), sorted(shifted))
