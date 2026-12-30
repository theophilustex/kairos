"""Keeping the local cache and the remote servers in step.

Everything here exists to protect one invariant: **the UI thread never blocks
on the network**.  Views read from :mod:`kairos.storage`, which is local and
fast.  This module runs the slow parts on a worker thread and reports back
through GObject signals, which GTK delivers on the main thread.

The flow for a sync is:

1. push anything the user changed while offline (``pending`` rows);
2. for each account, ask which calendars exist;
3. for each calendar whose change-token moved, download the window of events
   we care about and replace the cached copy.

A write the user makes goes to the cache *immediately* and to the server in
the background, so the calendar redraws instantly and still works on a train.
If the push fails the row stays marked pending and the next sync retries it.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import datetime, timedelta

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, GObject  # noqa: E402

from kairos.accounts import AccountStore
from kairos.backends import AuthenticationError, BackendError, SyncTokenRejected, backend_for
from kairos.backends.local import LOCAL_ACCOUNT_ID, default_calendar
from kairos.config import settings
from kairos.models import Calendar, Event, Occurrence, local_timezone
from kairos.storage import PENDING_DELETE, PENDING_SAVE, Storage

log = logging.getLogger(__name__)


def ical_rules_match(first: str, second: str) -> bool:
    """Whether two RRULEs say how often in the same way, ignoring how long.

    A split divides a COUNT or keeps an UNTIL, so the end may differ while
    the rule is, for the purpose of "is this still the same pattern", equal.
    """
    from kairos import ical
    return (sorted(ical.rule_parts(ical.without_end(first)))
            == sorted(ical.rule_parts(ical.without_end(second))))


def _with_count(rule: str, count: int) -> str:
    """An RRULE limited to ``count`` occurrences.

    UNTIL is dropped along with any existing COUNT: a rule may carry one or
    the other, never both.
    """
    parts = [part for part in rule.split(";")
             if part and part.split("=")[0].strip().upper() not in ("COUNT", "UNTIL")]
    parts.append(f"COUNT={count}")
    return ";".join(parts)


class SyncManager(GObject.Object):
    """Owns the cache, the accounts and the background worker.

    Signals (all delivered on the GTK main thread):

    ``sync-started()``
        A sync run has begun; show the spinner.
    ``sync-finished(bool ok, str message)``
        It ended.  ``message`` is empty on success, otherwise a sentence for
        the user.
    ``calendars-changed()``
        A calendar was added, removed, renamed or recoloured.
    ``events-changed()``
        Cached events changed and any visible view should redraw.
    ``auth-failed(str account_id, str message)``
        A server rejected our credentials; the UI re-prompts.
    """

    __gsignals__ = {
        "sync-started": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "sync-finished": (GObject.SignalFlags.RUN_FIRST, None, (bool, str)),
        "calendars-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "events-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "auth-failed": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
    }

    def __init__(self, store: Storage | None = None, accounts: AccountStore | None = None) -> None:
        super().__init__()
        self.storage = store or Storage()
        self.accounts = accounts or AccountStore()
        self._worker: threading.Thread | None = None
        self._timer_id: int = 0
        self._ensure_default_calendar()

    # ------------------------------------------------------------------
    # Start-up and shutdown
    # ------------------------------------------------------------------

    def _ensure_default_calendar(self) -> None:
        """Guarantee there is somewhere to create an event on first run."""
        if not self.storage.list_calendars():
            self.storage.save_calendar(default_calendar())

    def start(self) -> None:
        """Begin periodic syncing, and sync once now if configured to."""
        self._schedule_next_sync()
        if settings.get_bool("sync_on_startup"):
            # Let the window finish drawing before we hit the network.
            GLib.timeout_add_seconds(2, lambda: (self.sync_now(), False)[1])

    def stop(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0

    def _schedule_next_sync(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        minutes = settings.get_int("sync_interval_minutes")
        if minutes <= 0:
            return  # Automatic syncing is switched off.
        self._timer_id = GLib.timeout_add_seconds(minutes * 60, self._on_timer)

    def _on_timer(self) -> bool:
        self.sync_now()
        return GLib.SOURCE_CONTINUE

    def reschedule(self) -> None:
        """Called when the sync interval preference changes."""
        self._schedule_next_sync()

    # ------------------------------------------------------------------
    # Reading (main thread, from the cache)
    # ------------------------------------------------------------------

    def visible_calendars(self) -> list[Calendar]:
        return [c for c in self.storage.list_calendars() if c.visible]

    def calendars(self) -> list[Calendar]:
        return self.storage.list_calendars()

    def writable_calendars(self) -> list[Calendar]:
        return [c for c in self.storage.list_calendars() if c.writable]

    def events_between(self, start: datetime, end: datetime) -> list[Event]:
        ids = [c.id for c in self.visible_calendars()]
        return self.storage.events_in_range(ids, start, end)

    def all_events_between(self, start: datetime, end: datetime) -> list[Event]:
        """Ignores visibility — used by the notification scheduler."""
        ids = [c.id for c in self.storage.list_calendars()]
        return self.storage.events_in_range(ids, start, end)

    def search(self, text: str) -> list[Event]:
        ids = [c.id for c in self.visible_calendars()]
        return self.storage.search_events(text, ids)

    # ------------------------------------------------------------------
    # Writing (cache first, server second)
    # ------------------------------------------------------------------

    def save_event(self, event: Event, *, moved_from: str | None = None) -> None:
        """Store an event locally and push it in the background.

        ``moved_from`` is the calendar it used to be in, when the user has
        changed that. See :meth:`_move_event` — it is not an ordinary edit.
        """
        if moved_from and moved_from != event.calendar_id:
            self._move_event(event, moved_from)
            return

        calendar = self.storage.get_calendar(event.calendar_id)
        if calendar is None:
            log.error("refusing to save event into unknown calendar %s", event.calendar_id)
            return

        # Regenerate the iCalendar text so the cache matches the edit.
        from kairos import ical
        event.raw_ics = ical.to_ical_text(event)

        needs_push = not calendar.is_local
        self.storage.save_event(event, pending=PENDING_SAVE if needs_push else 0)
        self.emit("events-changed")
        if needs_push:
            self._run_in_background(self._push_pending, "saving your change")

    @staticmethod
    def deleting_allowed() -> bool:
        """Whether Kairos may remove anything at all.

        Checked here rather than only in the interface: hiding a button stops
        the obvious route, and this stops every other one — a queued deletion
        from before the setting changed, a drag, a keyboard shortcut, a
        future caller that has not thought about it.
        """
        return settings.get_bool("allow_deleting_events")

    def delete_event(self, event: Event) -> None:
        """Remove an event locally and push the deletion in the background."""
        if not self.deleting_allowed():
            log.info("refusing to delete %s: deletion is switched off",
                     event.uid)
            self.emit("sync-finished", False,
                      "Deleting events is switched off in Preferences → "
                      "Sync & security.")
            return

        calendar = self.storage.get_calendar(event.calendar_id)
        if calendar is None:
            return

        if calendar.is_local or not event.href:
            self.storage.forget_event(event.calendar_id, event.uid)
            self.emit("events-changed")
            return

        self.storage.mark_event_deleted(event.calendar_id, event.uid)
        self.emit("events-changed")
        self._run_in_background(self._push_pending, "deleting the event")

    def _move_event(self, event: Event, moved_from: str) -> None:
        """Put an event into a different calendar.

        In CalDAV an event *is* a resource inside a collection, so changing
        its calendar is not an edit — it is a create in the new collection
        and a delete from the old. Saving it to the new one while leaving the
        old resource where it was is what used to leave a second copy behind:
        the PUT went to the stale href, in the old calendar, and the cache
        gained a row under the new one.

        Created first, deleted second. That way a failure leaves a duplicate,
        which the next sync tidies up, rather than a hole where the event was.
        """
        original = self.storage.get_event(moved_from, event.uid)

        if original is not None and not self.deleting_allowed():
            # Half a move is worse than none: the old copy would stay for
            # ever and there would be two of everything moved.
            log.info("refusing to move %s: deletion is switched off", event.uid)
            self.emit("sync-finished", False,
                      "Moving an event to another calendar has to remove it "
                      "from the old one, and deleting is switched off in "
                      "Preferences → Sync & security.")
            return

        # A fresh resource in the new collection: the old href and etag
        # describe somewhere this event no longer lives.
        self.save_event(replace(event, href=None, etag=None, sequence=0,
                                raw_ics=""))
        if original is not None:
            self.delete_event(original)

    # ------------------------------------------------------------------
    # One occurrence of a repeating series
    # ------------------------------------------------------------------
    #
    # A repeating event lives in one resource on the server: a master VEVENT
    # plus an override per changed instance.  Changing a single occurrence
    # therefore rewrites that resource rather than writing a new one, and it
    # must not go through :meth:`save_event`, which regenerates the whole
    # document from the master and would throw every override away.

    #: What an edit or a delete applies to.
    THIS_EVENT = "this"
    THIS_AND_FOLLOWING = "following"
    ALL_EVENTS = "all"

    def save_occurrence(self, occurrence: Occurrence, edited: Event, *,
                        scope: str) -> None:
        """Apply an edit to one occurrence, the rest of the series, or all.

        ``edited`` carries the times the user gave *that occurrence* — where
        it was dragged to, or what the editor, opened on it, now says. That is
        the one reading every caller can supply. It used to be ambiguous: a
        drag passed the occurrence's times while the split treated them as
        the master's, so dragging a series that began months ago with "this
        and following" started the new half months in the future, past its
        own UNTIL, and the series vanished.
        """
        original = occurrence.event
        moved_from = original.calendar_id if edited.calendar_id != original.calendar_id else None

        if not self._is_one_of_a_series(occurrence):
            self.save_event(edited, moved_from=moved_from)
            return
        if scope == self.ALL_EVENTS:
            series = self._as_series_edit(occurrence, edited)
            if moved_from:
                if self._lands_where_asked(series, occurrence, edited):
                    self.save_event(series, moved_from=moved_from)
                return
            series = self._with_history(series, occurrence, edited)
            if self._lands_where_asked(series, occurrence, edited):
                self._save_series_text(series, series.raw_ics)
            return

        if moved_from and scope == self.THIS_EVENT:
            # An override lives inside the old series' own document, which is
            # in the old calendar — there is nowhere in it to say "and this
            # one is somewhere else". Taking the occurrence out of the series
            # and writing it as its own event in the new calendar is what the
            # user asked for, expressed in what iCalendar can actually say.
            self._move_one_occurrence(occurrence, edited)
            return

        from kairos import ical
        if scope == self.THIS_AND_FOLLOWING:
            self._split_series(occurrence, edited)
            return

        try:
            text = ical.override_occurrence(
                original.raw_ics or ical.to_ical_text(original),
                occurrence.recurrence_id, edited)
        except ical.ParseError as exc:
            # Better to change the series than to lose the user's edit.
            log.warning("cannot write an override for %s (%s); "
                        "saving the whole series instead", original.uid, exc)
            self.save_event(self._as_series_edit(occurrence, edited))
            return
        self._save_series_text(original, text)

    @staticmethod
    def _as_series_edit(occurrence: Occurrence, edited: Event) -> Event:
        """An edit made to one occurrence, restated for the whole series.

        Moving Thursday's instance an hour later moves every instance an
        hour later; it does not make the series *start* on that Thursday,
        which would silently drop every occurrence before it.

        The shift is taken in local wall-clock terms — both sides are in the
        user's zone, so moving a 9:00 meeting to 10:00 stays 10:00 on either
        side of a daylight-saving change.
        """
        from kairos.models import to_local
        shift = to_local(edited.start) - to_local(occurrence.start)
        start = to_local(occurrence.event.start) + shift
        return replace(edited, start=start,
                       end=start + (edited.end - edited.start),
                       rrule=SyncManager._with_moved_end(occurrence, edited, shift))

    @staticmethod
    def _with_moved_end(occurrence: Occurrence, edited: Event, shift) -> str:
        """The edit's rule, its end date carried along by ``shift``.

        Only when the user left the end alone; one they set in the editor
        means that date.
        """
        from kairos import ical
        if (edited.rrule and ical.rule_end(edited.rrule)
                == ical.rule_end(occurrence.event.rrule)):
            return ical.shift_until(edited.rrule, shift)
        return edited.rrule

    def delete_occurrence(self, occurrence: Occurrence, *, scope: str) -> None:
        """Remove one occurrence, the rest of the series, or all of it."""
        if not self.deleting_allowed():
            log.info("refusing to delete an occurrence of %s: deletion is "
                     "switched off", occurrence.uid)
            self.emit("sync-finished", False,
                      "Deleting events is switched off in Preferences → "
                      "Sync & security.")
            return

        original = occurrence.event
        if scope == self.ALL_EVENTS or not self._is_one_of_a_series(occurrence):
            self.delete_event(original)
            return

        from kairos import ical
        if scope == self.THIS_AND_FOLLOWING:
            # Deleting the rest is the same as ending the series here, with
            # no new event to carry the far side.
            succeeded, _ = self._truncate(occurrence)
            if not succeeded:
                self.delete_event(original)
            return

        try:
            text = ical.exclude_occurrence(
                original.raw_ics or ical.to_ical_text(original),
                occurrence.recurrence_id)
        except ical.ParseError as exc:
            log.warning("cannot exclude an occurrence of %s (%s); "
                        "deleting the series instead", original.uid, exc)
            self.delete_event(original)
            return
        self._save_series_text(original, text)

    def _move_one_occurrence(self, occurrence: Occurrence, edited: Event) -> None:
        """Take one occurrence out of its series and into another calendar."""
        from kairos import ical
        from kairos.models import new_uid

        original = occurrence.event
        if not self.deleting_allowed():
            log.info("refusing to move an occurrence of %s: deletion is "
                     "switched off", original.uid)
            self.emit("sync-finished", False,
                      "Moving one occurrence has to remove it from the old "
                      "calendar's series, and deleting is switched off in "
                      "Preferences → Sync & security.")
            return

        try:
            text = ical.exclude_occurrence(
                original.raw_ics or ical.to_ical_text(original),
                occurrence.recurrence_id)
        except ical.ParseError as exc:
            log.warning("cannot take %s out of its series (%s); moving the "
                        "whole thing instead", original.uid, exc)
            self.save_event(edited, moved_from=original.calendar_id)
            return

        self.save_event(replace(edited, uid=new_uid(), href=None, etag=None,
                                sequence=0, raw_ics="", rrule=""))
        self._save_series_text(original, text)

    def _truncate(self, occurrence: Occurrence) -> tuple[bool, int | None]:
        """End the series just before ``occurrence``.

        Returns ``(succeeded, kept)``. ``kept`` is how many occurrences the
        truncated series holds when the rule is limited by COUNT, and
        ``None`` when it is not — the two are different answers, and running
        them together once meant an ordinary weekly series was truncated and
        then deleted outright.
        """
        from kairos import ical, recurrence
        original = occurrence.event
        text = original.raw_ics or ical.to_ical_text(original)

        keep = None
        total = recurrence.counted_occurrences(original)
        if total is not None:
            # COUNT and UNTIL may not both appear, so a counted series is
            # divided by count rather than ended by date.
            keep = recurrence.occurrences_before(original,
                                                 occurrence.recurrence_id)
        try:
            truncated = ical.truncate_series(text, occurrence.recurrence_id,
                                             keep_count=keep)
        except ical.ParseError as exc:
            log.warning("cannot split %s (%s)", original.uid, exc)
            return False, None

        if keep == 0 or occurrence.recurrence_id <= original.start:
            # Nothing is left on this side: the split is at the very first
            # occurrence, so "this and following" means the whole series.
            self.delete_event(original)
            return True, 0

        self._save_series_text(original, truncated)
        return True, keep

    def _split_series(self, occurrence: Occurrence, edited: Event) -> None:
        """End the series before this occurrence and start a new one here.

        The far side is a separate event with its own UID, which is what
        every other client does and what makes it a resource the server can
        hold independently.
        """
        from kairos import recurrence
        from kairos.models import new_uid

        original = occurrence.event
        total = recurrence.counted_occurrences(original)

        # Everything is worked out and checked *before* the old series is
        # touched: truncating it is the destructive half, and a split that
        # truncates and then writes the far side somewhere nobody can see it
        # is exactly how a whole series once vanished.
        from kairos import ical
        from kairos.models import to_local
        rule = self._with_moved_end(
            occurrence, replace(edited, rrule=edited.rrule or original.rrule),
            to_local(edited.start) - to_local(occurrence.start))
        if total is not None and ical.rule_end(rule) == ical.rule_end(original.rrule):
            # Only when the end was left alone: someone who set "after 5
            # times" in the editor meant five from here, not what was left.
            before = recurrence.occurrences_before(original, occurrence.recurrence_id)
            rule = _with_count(rule, max(1, total - before))

        # The new series begins where the user put the occurrence that was
        # split at — which is exactly what ``edited`` says.
        far_side = self._with_history(
            replace(edited, uid=new_uid(), href=None, etag=None, sequence=0,
                    raw_ics="", rrule=rule),
            occurrence, edited, since=occurrence.recurrence_id)
        whole = self._with_history(self._as_series_edit(occurrence, edited),
                                   occurrence, edited)
        if occurrence.recurrence_id <= original.start:
            # Split at the very first occurrence: "this and following" is
            # the whole series, and there is nothing to truncate.
            if self._lands_where_asked(whole, occurrence, edited):
                self._save_series_text(whole, whole.raw_ics)
            return
        if not self._lands_where_asked(far_side, occurrence, edited):
            return

        succeeded, kept = self._truncate(occurrence)
        if not succeeded:
            log.warning("could not split %s; changing the whole series",
                        original.uid)
            self._save_series_text(whole, whole.raw_ics)
            return
        if kept == 0:
            # The whole series moved; save the edit as the series itself.
            self._save_series_text(whole, whole.raw_ics)
            return
        self._save_series_text(far_side, far_side.raw_ics)

    @staticmethod
    def _with_history(series: Event, occurrence: Occurrence, edited: Event,
                      since=None) -> Event:
        """``series`` with its document built, carrying deleted and changed
        occurrences across from the original — see
        :func:`kairos.ical.rebase_series`.

        Only while the repeat pattern is the same: after "weekly" becomes
        "daily", the old slots no longer name anything, and carrying them
        would invent occurrences rather than keep them.
        """
        from kairos import ical
        from kairos.models import to_local
        original = occurrence.event
        text = original.raw_ics or ical.to_ical_text(original)
        if ical_rules_match(series.rrule, original.rrule):
            shift = to_local(edited.start) - to_local(occurrence.start)
            try:
                return replace(series, raw_ics=ical.rebase_series(
                    text, series, since=since, shift=shift))
            except ical.ParseError as exc:
                log.warning("could not carry the history of %s (%s)",
                            original.uid, exc)
        return replace(series, raw_ics=ical.to_ical_text(series))

    def _lands_where_asked(self, series: Event, occurrence: Occurrence,
                           edited: Event) -> bool:
        """Whether writing ``series`` puts the occurrence where the user asked.

        The last line of defence for a repeating event, where a wrong
        calculation does not look wrong — it writes a perfectly valid series
        that happens to start next year, or end before it begins, and the
        user's meeting silently disappears from every week they look at.

        When the rule itself is unchanged (a drag, or an editor that only
        moved the time) the series must have an occurrence exactly at the new
        time. When the user changed the rule, that time may legitimately no
        longer be an occurrence, so it has only to have occurrences at all.
        Refuses, tells the user, and redraws when the check fails.
        """
        from kairos import recurrence
        from kairos.models import to_local

        moment = to_local(edited.start)
        if ical_rules_match(series.rrule, occurrence.event.rrule):
            found = recurrence.expand([series], moment - timedelta(days=1),
                                      moment + timedelta(days=1))
            ok = any(o.start == moment for o in found)
        else:
            ok = bool(recurrence.expand([series], moment - timedelta(days=1),
                                        moment + timedelta(days=800)))
        if ok:
            return True

        log.error("refusing to rewrite %s: the result would have no "
                  "occurrence at %s (rule %r, start %s)", occurrence.uid,
                  moment.isoformat(), series.rrule, series.start.isoformat())
        self.emit("sync-finished", False,
                  "Kairos could not work out that change to a repeating "
                  "event safely, so nothing was changed.")
        self.emit("events-changed")
        return False

    def restore_event(self, event: Event) -> None:
        """Put back an event, or a series, exactly as it was before a delete.

        Deleting is the one thing here that loses work, so it is undoable.
        The event carries the iCalendar it had beforehand, which is what makes
        one undo cover both cases: a whole event comes back, and a series
        comes back without the EXDATE that removed one occurrence from it.

        If the deletion already reached the server the resource is gone, and
        this writes it again — the conditional PUT fails, and the backend
        falls back to an unconditional one, which is the behaviour that
        exists so a user's change is never the thing that gets dropped.
        """
        from kairos import ical
        self._save_series_text(event, event.raw_ics or ical.to_ical_text(event))

    @staticmethod
    def _is_one_of_a_series(occurrence: Occurrence) -> bool:
        """Whether "just this one" is even a meaningful choice here."""
        return (occurrence.recurrence_id is not None
                and occurrence.event.is_recurring)

    def _save_series_text(self, event: Event, text: str) -> None:
        """Store a series' iCalendar exactly as given.

        Unlike :meth:`save_event` this does not rebuild the document from the
        event, because the document is the point: it carries the EXDATEs and
        overrides that the :class:`Event` itself has no room for.
        """
        calendar = self.storage.get_calendar(event.calendar_id)
        if calendar is None:
            log.error("refusing to save into unknown calendar %s", event.calendar_id)
            return

        needs_push = not calendar.is_local
        self.storage.save_event(replace(event, raw_ics=text),
                                pending=PENDING_SAVE if needs_push else 0)
        self.emit("events-changed")
        if needs_push:
            self._run_in_background(self._push_pending, "saving your change")

    # ------------------------------------------------------------------
    # Calendars
    # ------------------------------------------------------------------

    def set_calendar_visible(self, calendar: Calendar, visible: bool) -> None:
        calendar.visible = visible
        self.storage.save_calendar(calendar)
        self.emit("events-changed")

    def update_calendar(self, calendar: Calendar) -> None:
        self.storage.save_calendar(calendar)
        self.emit("calendars-changed")
        self.emit("events-changed")

    def add_local_calendar(self, name: str, colour: str) -> Calendar:
        import uuid
        calendar = Calendar(
            id="local-" + uuid.uuid4().hex[:12],
            account_id=LOCAL_ACCOUNT_ID,
            name=name or "New calendar",
            colour=colour,
        )
        self.storage.save_calendar(calendar)
        self.emit("calendars-changed")
        return calendar

    def remove_calendar(self, calendar: Calendar) -> None:
        self.storage.delete_calendar(calendar.id)
        self.emit("calendars-changed")
        self.emit("events-changed")

    def remove_account(self, account_id: str) -> None:
        self.storage.delete_calendars_for_account(account_id)
        self.accounts.remove(account_id)
        self.emit("calendars-changed")
        self.emit("events-changed")

    # ------------------------------------------------------------------
    # The worker thread
    # ------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def sync_now(self) -> None:
        """Kick off a full sync, unless one is already running."""
        self._run_in_background(self._full_sync, "syncing")

    def _run_in_background(self, work, description: str) -> None:
        if self.busy:
            return  # One sync at a time is plenty; the next timer tick retries.
        self.emit("sync-started")

        def runner() -> None:
            ok, message = True, ""
            try:
                work()
            except AuthenticationError as exc:
                ok, message = False, str(exc)
            except BackendError as exc:
                ok, message = False, str(exc)
            except Exception:  # never let the worker die silently
                log.exception("unexpected failure while %s", description)
                ok, message = False, f"Something went wrong while {description}."
            GLib.idle_add(self._finish, ok, message)

        self._worker = threading.Thread(target=runner, name="kairos-sync", daemon=True)
        self._worker.start()

    def _finish(self, ok: bool, message: str) -> bool:
        self.emit("events-changed")
        self.emit("calendars-changed")
        self.emit("sync-finished", ok, message)
        return GLib.SOURCE_REMOVE

    # -- the actual work --------------------------------------------------

    def _sync_window(self) -> tuple[datetime, datetime]:
        """How much of the calendar we keep cached."""
        now = datetime.now(tz=local_timezone())
        return (
            now - timedelta(days=settings.get_int("sync_window_past_days")),
            now + timedelta(days=settings.get_int("sync_window_future_days")),
        )

    def _backend_for_account(self, account):
        return backend_for(account)

    def _push_pending(self) -> None:
        """Send every locally-changed event to its server.

        Runs on the worker thread.  Failures for one account do not stop the
        others; the first error is re-raised at the end so the user sees it.
        """
        first_error: Exception | None = None
        backends: dict[str, object] = {}

        for event, pending in self.storage.pending_changes():
            calendar = self.storage.get_calendar(event.calendar_id)
            if calendar is None or calendar.is_local:
                self.storage.clear_pending(event.calendar_id, event.uid)
                continue

            account = self.accounts.get(calendar.account_id)
            if account is None or not account.enabled:
                continue

            try:
                if account.id not in backends:
                    backends[account.id] = self._backend_for_account(account)
                backend = backends[account.id]

                if pending == PENDING_DELETE:
                    if not self.deleting_allowed():
                        # Queued before the setting was turned off. Leave the
                        # row alone rather than pushing a deletion the user
                        # has since said they do not want.
                        log.info("not pushing the queued deletion of %s: "
                                 "deletion is switched off", event.uid)
                        continue
                    backend.delete_event(calendar, event)
                    self.storage.forget_event(event.calendar_id, event.uid)
                else:
                    saved = backend.save_event(calendar, event)
                    self.storage.save_event(saved, pending=0)
            except AuthenticationError as exc:
                GLib.idle_add(self.emit, "auth-failed", account.id, str(exc))
                first_error = first_error or exc
            except BackendError as exc:
                log.warning("could not push %s: %s", event.uid, exc)
                first_error = first_error or exc

        if first_error is not None:
            raise first_error

    def _full_sync(self) -> None:
        """Push local changes, then refresh every calendar we know about."""
        self._push_pending()

        first_error: Exception | None = None
        window_start, window_end = self._sync_window()

        for account in self.accounts.remote():
            if not account.enabled:
                continue
            try:
                backend = self._backend_for_account(account)
                self._sync_account(backend, account, window_start, window_end)
            except AuthenticationError as exc:
                GLib.idle_add(self.emit, "auth-failed", account.id, str(exc))
                first_error = first_error or exc
            except BackendError as exc:
                log.warning("sync failed for %s: %s", account.name, exc)
                first_error = first_error or exc

        if first_error is not None:
            raise first_error

    def _sync_changes_only(self, backend, calendar: Calendar) -> bool:
        """Fetch just what changed in a calendar, when that is possible.

        Returns whether it was done. False sends the caller on to a full
        download — always correct, only slower — so anything short of
        certainty ends up there: no token yet, a server that cannot do this,
        a token it has forgotten, a reply that did not make sense. A wrong
        password is the exception, and is raised as usual.
        """
        if not calendar.dav_sync_token or not getattr(backend, "supports_incremental_sync", False):
            return False
        try:
            changes = backend.fetch_changes(calendar, calendar.dav_sync_token)
        except AuthenticationError:
            raise
        except SyncTokenRejected:
            log.info("“%s”: the server no longer knows our sync-token; "
                     "downloading it in full", calendar.name)
            return False
        except BackendError as exc:
            log.info("“%s”: could not fetch only the changes (%s); "
                     "downloading it in full", calendar.name, exc)
            return False
        if not changes.token:
            return False            # nothing to carry forward, so do it properly

        updated, removed = self.storage.apply_remote_changes(
            calendar.id, changes.changed, changes.removed)
        # After the changes are stored, never before: the same rule as the
        # ctag, for the same reason.
        calendar.dav_sync_token = changes.token
        log.info("synced “%s”: %d changed, %d removed", calendar.name, updated, removed)
        return True

    def _sync_account(self, backend, account, window_start, window_end) -> None:
        """Refresh one account's calendars.  Worker thread."""
        discovered = backend.discover_calendars()
        known = {c.id: c for c in self.storage.list_calendars() if c.account_id == account.id}

        for calendar in discovered:
            existing = known.pop(calendar.id, None)
            if existing is not None:
                # Keep the user's own choices; take everything else from the
                # server.  Renaming a calendar in Kairos is deliberate, so we
                # do not let the server overwrite it back.
                calendar.visible = existing.visible
                calendar.default_alarm_minutes = existing.default_alarm_minutes
                calendar.colour = existing.colour if existing.colour else calendar.colour
                if existing.name:
                    calendar.name = existing.name
                unchanged = bool(calendar.sync_token) and calendar.sync_token == existing.sync_token
            else:
                unchanged = False

            # The server's change-token is only true once the events behind
            # it are actually in the cache. Saving it first means a fetch
            # that fails — a dropped connection, a certificate the machine
            # did not trust yet — leaves the token claiming we are up to
            # date, and every later sync skips the download. The calendar
            # then sits there for ever with no events in it.
            fresh_token = calendar.sync_token
            calendar.sync_token = existing.sync_token if existing else ""
            calendar.dav_sync_token = existing.dav_sync_token if existing else ""
            self.storage.save_calendar(calendar)

            if unchanged:
                log.debug("“%s” is unchanged; skipping download", calendar.name)
                continue

            if self._sync_changes_only(backend, calendar):
                calendar.sync_token = fresh_token
                self.storage.save_calendar(calendar)
                continue

            # A full download. The sync-token is read *before* it starts, so
            # anything changed while it is under way still counts as new next
            # time instead of falling into the gap between the two.
            dav_token = (backend.dav_sync_token(calendar)
                         if getattr(backend, "supports_incremental_sync", False) else "")
            events = backend.fetch_events(calendar, window_start, window_end)
            self.storage.replace_calendar_events(calendar.id, events)

            calendar.sync_token = fresh_token
            calendar.dav_sync_token = dav_token
            self.storage.save_calendar(calendar)
            log.info("synced “%s”: %d events", calendar.name, len(events))

        # Calendars that vanished from the server are dropped locally too.
        for stale in known.values():
            log.info("calendar “%s” is gone from the server; removing it", stale.name)
            self.storage.delete_calendar(stale.id)
