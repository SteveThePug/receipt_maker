"""Fires schedules: timed ones at their next_run_at, polled ones (calendar, watch) every tick.

tick(now) does one pass and is what the tests drive with a fake clock; the
thread just calls it, then sleeps until the next due time (at most a minute)
or until wake(). A fire renders the receipt here and hands the bytes to the
print queue, so a slow feed never holds the printer.

Rules for automatic prints (manual prints and test prints skip all of them):
paused -> skipped; quiet hours -> held to their end, skipped, or ignored per
schedule; over the daily cap -> skipped. A due time missed by more than the
catch-up window (server down) is logged as missed, never replayed. A job
that couldn't connect is retried; one that dropped mid-job is not.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from pydantic import ValidationError

import receipt
import receipt_models as models
from receipt_content import Built, ReceiptBuilder, event_vars, item_vars
from receipt_sources import (
    CALENDAR_MAX_AGE,
    FEED_MAX_AGE,
    Event,
    Item,
    SourceCache,
    SourceError,
    json_value,
    parse_events,
    parse_items,
)
from receipt_store import UTC, Store, iso, parse_iso, utcnow
from receipt_triggers import (
    CALENDAR_LOOKAHEAD,
    TriggerError,
    calendar_fires,
    next_fire,
    upcoming,
)

log = logging.getLogger("receipt_web.scheduler")

AUTO_SOURCES = ("schedule", "calendar", "watch", "webhook")
PRINTED_STATES = ("queued", "printing", "done")
RETRY_DELAY = dt.timedelta(minutes=5)
TICK_SLACK = dt.timedelta(minutes=2)  # a tick can run a little after a due time
MAX_SLEEP = 60.0
MAX_SEEN = 500
FIRED_MEMORY = dt.timedelta(days=3)  # how long fired calendar reminders are remembered


class QueueFull(Exception):
    """The print queue has no room; a scheduled job tries again next tick."""


class RateLimited(Exception):
    """A webhook was called more often than its schedule allows."""


class Jobs(Protocol):
    def submit(
        self, kind: str, payload: bytes, user: str | None, *, source: str = "manual",
        schedule_id: str | None = None, name: str | None = None,
    ) -> Any: ...


@dataclass
class Pending:
    """A queued scheduled job, remembered so a failed connect can be retried."""

    schedule_id: str
    name: str
    source: str
    payload: bytes
    attempt: int
    retries: int
    at: dt.datetime | None = None  # when to retry


@dataclass
class Gate:
    action: str  # "go", "hold" or "skip"
    reason: str = ""
    until: dt.datetime | None = None


def load_settings(store: Store) -> models.Settings:
    try:
        return models.Settings.model_validate(store.settings())
    except ValidationError:
        log.warning("stored settings are invalid; using defaults")
        return models.Settings()


class Scheduler:
    def __init__(
        self,
        store: Store,
        jobs: Jobs,
        clock: Callable[[], dt.datetime] = utcnow,
        cache: SourceCache | None = None,
    ):
        self.store = store
        self.jobs = jobs
        self.clock = clock
        self.cache = cache or SourceCache()
        self._lock = threading.RLock()  # one tick or fire at a time
        self._wake = threading.Event()
        self._pending: dict[str, Pending] = {}  # job id -> its schedule
        self._retries: list[Pending] = []

    # --- thread ---

    def start(self) -> None:
        threading.Thread(target=self._run, name="scheduler", daemon=True).start()

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            self._wake.wait(self.seconds_to_sleep())
            self._wake.clear()

    def seconds_to_sleep(self) -> float:
        now = self.clock()
        times = [r.at for r in self._retries if r.at]
        for row in self.store.schedules():
            due = parse_iso(row["next_run_at"])
            if row["enabled"] and due:
                times.append(due)
        if not times:
            return MAX_SLEEP
        return max(1.0, min(MAX_SLEEP, (min(times) - now).total_seconds() + 0.5))

    # --- helpers ---

    def settings(self) -> models.Settings:
        return load_settings(self.store)

    def _status(self, row: dict, status: str, message: str, ran: dt.datetime | None = None):
        fields = {"last_status": status, "last_message": message}
        if ran is not None:
            fields["last_run_at"] = iso(ran)
        self.store.update_schedule(row["id"], **fields)

    def _record(self, row: dict, source: str, state: str, message: str, now: dt.datetime):
        """History entry for something that didn't reach the printer."""
        self.store.add_run(
            "schedule", source, state, schedule_id=row["id"], name=row["name"], message=message,
            error=state if state == "failed" else None, created_at=now,
        )
        self._status(row, state, message, now)
        log.info("schedule %s (%s): %s - %s", row["id"], row["name"], state, message)

    def gate(self, spec: models.ScheduleSpec, now: dt.datetime, settings: models.Settings) -> Gate:
        tz = settings.tz
        local = now.astimezone(tz)
        resumed = settings.paused_until is not None and local.date() >= settings.paused_until
        if settings.paused and not resumed:
            until = f" until {settings.paused_until:%d %b}" if settings.paused_until else ""
            return Gate("skip", f"Automatic printing is paused{until}.")
        if settings.quiet_start is not None and spec.options.quiet != "ignore":
            end = quiet_end(local, settings.quiet_start, settings.quiet_end)
            if end is not None:
                if spec.options.quiet == "hold":
                    return Gate("hold", "Quiet hours", end)
                return Gate("skip", "Skipped during quiet hours.")
        if settings.daily_cap:
            midnight = dt.datetime.combine(local.date(), dt.time(), tz)
            printed = self.store.count_runs(midnight, AUTO_SOURCES, PRINTED_STATES)
            if printed >= settings.daily_cap:
                return Gate("skip", f"Today's limit of {settings.daily_cap} automatic prints "
                                    "was reached.")
        return Gate("go")

    def build(
        self,
        row: dict,
        spec: models.ScheduleSpec,
        now: dt.datetime,
        settings: models.Settings,
        value_sets: list[dict] | None = None,
        preview: bool = False,
    ) -> Built:
        """The receipt; with several value sets (new feed items) the blocks repeat per set."""
        builder = ReceiptBuilder(self.store, self.cache, settings, now, row.get("id"),
                                 row.get("name", ""), preview=preview)
        sets = value_sets or [{}]
        combined = Built()
        for i, values in enumerate(sets):
            built = builder.build(spec.blocks, values)
            if i:
                combined.blocks.append(receipt.divider_block())
            combined.blocks.extend(built.blocks)
            combined.warnings.extend(w for w in built.warnings if w not in combined.warnings)
            combined.state.update(built.state)
            combined.empty = built.empty if i == 0 else combined.empty and built.empty
        return combined

    def fire(
        self,
        row: dict,
        spec: models.ScheduleSpec,
        now: dt.datetime,
        settings: models.Settings,
        source: str = "schedule",
        value_sets: list[dict] | None = None,
        test: bool = False,
        extra: list[receipt.Block] | None = None,
    ):
        """Render and queue the receipt. Returns the job, or None if it was skipped as empty.

        Raises QueueFull, and InvalidJob when the receipt can't be printed.
        """
        built = self.build(row, spec, now, settings, value_sets)
        if built.empty and spec.options.skip_if_empty and not test:
            self._record(row, source, "skipped", "Nothing to print today.", now)
            return None
        try:
            payload = receipt.render_blocks(built.blocks + (extra or []))
        except receipt.InvalidJob as e:
            if not test:
                self._record(row, source, "failed", str(e), now)
            raise
        job = self.jobs.submit(
            "schedule", payload, f"schedule:{row['name']}", source="test" if test else source,
            schedule_id=row["id"], name=row["name"],
        )
        if not test:
            for key, value in built.state.items():
                self.store.set_state(row["id"], key, value)
        with self._lock:
            self._pending[job.id] = Pending(row["id"], row["name"], source, payload, 0,
                                            0 if test else spec.options.retries)
        self._status(row, "queued", "Queued.", now)
        return job

    def _fire_auto(self, *args, **kwargs) -> None:
        """fire() for automatic runs: an unprintable receipt is already in the history."""
        with contextlib.suppress(receipt.InvalidJob):
            self.fire(*args, **kwargs)

    def job_finished(self, job) -> None:
        """Called by the print queue when any job finishes; retries failed connects."""
        with self._lock:
            pending = self._pending.pop(job.id, None)
        if pending is None:
            return
        row = self.store.schedule(pending.schedule_id)
        if row is None:
            return
        if job.state == "done":
            self._status(row, "done", "Printed.")
        elif job.error == "unavailable" and pending.attempt < pending.retries:
            pending.attempt += 1
            pending.at = self.clock() + RETRY_DELAY
            with self._lock:
                self._retries.append(pending)
            self._status(row, "retrying", f"{job.message} Trying again in 5 min "
                                          f"(retry {pending.attempt} of {pending.retries}).")
            self.wake()
        else:
            self._status(row, "failed", job.message)

    # --- the tick ---

    def tick(self, now: dt.datetime | None = None) -> None:
        now = now or self.clock()
        settings = self.settings()
        with self._lock:
            self._run_retries(now)
            for row in self.store.schedules():
                if not row["enabled"]:
                    continue
                try:
                    spec = models.ScheduleSpec.model_validate(row["spec"])
                except ValidationError:
                    self._status(row, "error", "This schedule is invalid; edit and save it.")
                    continue
                kind = spec.trigger.type
                try:
                    if kind in models.TIMED:
                        self._tick_timed(row, spec, now, settings)
                    elif kind == "calendar":
                        self._tick_calendar(row, spec, now, settings)
                    elif kind == "watch":
                        self._tick_watch(row, spec, now, settings)
                except QueueFull:
                    log.info("schedule %s: print queue full; trying next tick", row["id"])
                except (SourceError, TriggerError) as e:
                    self._status(row, "error", str(e))
                except receipt.InvalidJob:
                    pass  # recorded by fire()
                except Exception as e:
                    log.exception("schedule %s failed", row["id"])
                    self._status(row, "error", f"Error: {e}")

    def _run_retries(self, now: dt.datetime) -> None:
        for retry in [r for r in self._retries if r.at and r.at <= now]:
            try:
                job = self.jobs.submit("schedule", retry.payload, f"schedule:{retry.name}",
                                       source=retry.source, schedule_id=retry.schedule_id,
                                       name=retry.name)
            except QueueFull:
                continue
            self._retries.remove(retry)
            retry.at = None
            self._pending[job.id] = retry

    def _advance(self, row: dict, spec: models.ScheduleSpec, now: dt.datetime,
                 settings: models.Settings) -> None:
        try:
            following = next_fire(spec.trigger, now, settings)
        except TriggerError:  # don't leave the time that just fired, or it fires every tick
            self.store.update_schedule(row["id"], next_run_at=None)
            raise
        fields: dict = {"next_run_at": iso(following)}
        if following is None and spec.trigger.type == "once":
            fields["enabled"] = False
        self.store.update_schedule(row["id"], **fields)

    def _tick_timed(self, row, spec, now, settings) -> None:
        due = parse_iso(row["next_run_at"])
        if due is None:
            if row["last_status"] is None:  # never scheduled (saved without a next run)
                self._advance(row, spec, now, settings)
            return
        if now < due:
            return
        catch_up = dt.timedelta(minutes=spec.options.catch_up_minutes) + TICK_SLACK
        if now - due > catch_up:
            due_local = due.astimezone(settings.tz)
            self._record(row, "schedule", "missed",
                         f"Missed {due_local:%a %d %b %H:%M}: the server wasn't running.", now)
            self._advance(row, spec, now, settings)
            return
        gate = self.gate(spec, now, settings)
        if gate.action == "hold":
            self.store.update_schedule(row["id"], next_run_at=iso(gate.until))
            self.store.set_state(row["id"], "held_until", iso(gate.until))
            until = gate.until.astimezone(settings.tz)
            self._status(row, "held", f"Held for quiet hours until {until:%H:%M}.")
            return
        if gate.action == "skip":
            self._record(row, "schedule", "skipped", gate.reason, now)
        else:
            self._fire_auto(row, spec, now, settings)
        self._advance(row, spec, now, settings)

    def calendar_events(self, trigger: models.CalendarTrigger, start: dt.datetime,
                        end: dt.datetime, settings: models.Settings) -> list[Event]:
        source = self.store.source(trigger.source_id)
        if source is None:
            raise SourceError("its calendar has been deleted")
        try:
            data = self.cache.get(source["url"], CALENDAR_MAX_AGE)
            return parse_events(data, start, end, settings.tz)
        except SourceError as e:
            raise SourceError(f"{source['name']}: {e}") from None

    def _tick_calendar(self, row, spec, now, settings) -> None:
        trigger: models.CalendarTrigger = spec.trigger
        catch_up = dt.timedelta(minutes=spec.options.catch_up_minutes) + TICK_SLACK
        lead = dt.timedelta(minutes=trigger.minutes_before)
        events = self.calendar_events(trigger, now - catch_up + lead - dt.timedelta(days=1),
                                      now + lead + CALENDAR_LOOKAHEAD, settings)
        fired: dict[str, str] = self.store.state(row["id"], "fired", {})
        following = None
        try:
            for at, event in calendar_fires(trigger, events):
                if at > now:
                    following = at
                    break
                if at < now - catch_up or event.key in fired:
                    continue
                gate = self.gate(spec, now, settings)
                if gate.action != "go":  # a reminder held past its event is no use
                    reason = gate.reason if gate.action == "skip" else "Skipped during quiet hours."
                    self._record(row, "calendar", "skipped", f"{event.title}: {reason}", now)
                else:
                    self._fire_auto(row, spec, now, settings, "calendar",
                                    [{"event": event_vars(event, now)}])
                fired[event.key] = iso(at)
        finally:
            forget = now - FIRED_MEMORY
            fired = {k: v for k, v in fired.items() if parse_iso(v) > forget}
            self.store.set_state(row["id"], "fired", fired)
            self.store.update_schedule(row["id"], next_run_at=iso(following))
        if row["last_status"] in (None, "error"):
            self._status(row, "watching", "Watching the calendar.")

    def _tick_watch(self, row, spec, now, settings) -> None:
        trigger: models.WatchTrigger = spec.trigger
        due = parse_iso(row["next_run_at"])
        if due is not None and now < due:
            return
        self.store.update_schedule(
            row["id"], next_run_at=iso(now + dt.timedelta(minutes=trigger.every_minutes))
        )
        try:
            data = self.cache.get(trigger.url, max(60, trigger.every_minutes * 60 - 60))
            found = parse_items(data) if trigger.kind == "rss" else json_value(data, trigger.path)
        except SourceError as e:
            raise SourceError(f"{urlparse(trigger.url).netloc}: {e}") from None
        if trigger.kind == "rss":
            self._watch_feed(row, spec, now, settings, found)
        else:
            self._watch_value(row, spec, now, settings, found)

    def _watch_feed(self, row, spec, now, settings, items: list[Item]) -> None:
        seen = self.store.state(row["id"], "seen")
        ids = [i.id for i in items]
        if seen is None:  # first look: remember what's there, print nothing
            self.store.set_state(row["id"], "seen", ids[:MAX_SEEN])
            self._status(row, "watching", f"Watching: {len(items)} items so far.")
            return
        fresh = [i for i in items if i.id not in set(seen)]
        if not fresh:
            if row["last_status"] in ("error", None):
                self._status(row, "watching", "Watching: nothing new.")
            return
        gate = self.gate(spec, now, settings)
        if gate.action == "hold":
            return  # left unseen, so the next poll after quiet hours prints them
        if gate.action == "skip":
            self._record(row, "watch", "skipped", f"{len(fresh)} new: {gate.reason}", now)
        else:
            shown = fresh[: spec.trigger.max_items]
            extra = []
            if len(fresh) > len(shown):
                extra = [receipt.text_block(f"...and {len(fresh) - len(shown)} more new items")]
            self._fire_auto(row, spec, now, settings, "watch",
                            [{"item": item_vars(i)} for i in reversed(shown)], extra=extra)
        self.store.set_state(row["id"], "seen", ([i.id for i in fresh] + seen)[:MAX_SEEN])

    def _watch_value(self, row, spec, now, settings, value) -> None:
        trigger: models.WatchTrigger = spec.trigger
        missing = object()
        previous = self.store.state(row["id"], "value", missing)
        if previous is missing:
            self.store.set_state(row["id"], "value", value)
            self._status(row, "watching", f"Watching: {trigger.path or 'value'} is {value}.")
            return
        if not crossed(trigger, previous, value):
            if value != previous:
                self.store.set_state(row["id"], "value", value)
            return
        gate = self.gate(spec, now, settings)
        if gate.action == "hold":
            return  # compared again after quiet hours
        if gate.action == "skip":
            self._record(row, "watch", "skipped", f"{previous} -> {value}: {gate.reason}", now)
        else:
            self._fire_auto(row, spec, now, settings, "watch",
                            [{"value": value, "old_value": previous}])
        self.store.set_state(row["id"], "value", value)

    # --- webhooks, tests, previews ---

    def fire_webhook(self, row: dict, payload: dict, now: dt.datetime | None = None):
        """Fire a webhook schedule. Returns (job or None, message)."""
        now = now or self.clock()
        spec = models.ScheduleSpec.model_validate(row["spec"])
        settings = self.settings()
        hour_ago = now - dt.timedelta(hours=1)
        calls = self.store.count_runs(hour_ago, ("webhook",), PRINTED_STATES, row["id"])
        if calls >= spec.trigger.per_hour:
            raise RateLimited(f"This webhook allows {spec.trigger.per_hour} prints an hour.")
        gate = self.gate(spec, now, settings)
        if gate.action != "go":
            reason = gate.reason if gate.action == "skip" else "Skipped during quiet hours."
            self._record(row, "webhook", "skipped", reason, now)
            return None, reason
        with self._lock:
            job = self.fire(row, spec, now, settings, "webhook", [{"payload": payload}])
        return job, "Queued." if job else "Nothing to print."

    def test_print(self, row: dict):
        now = self.clock()
        settings = self.settings()
        spec = models.ScheduleSpec.model_validate(row["spec"])
        values = self.sample_values(spec.trigger, now, settings)
        with self._lock:
            return self.fire(row, spec, now, settings, value_sets=[values], test=True)

    def sample_values(self, trigger, now: dt.datetime, settings: models.Settings) -> dict:
        """Values for previews and test prints: the next real event/item where possible."""
        if trigger.type == "calendar":
            try:
                events = self.calendar_events(trigger, now, now + dt.timedelta(days=14), settings)
                fires = calendar_fires(trigger, events)
                if fires:
                    return {"event": event_vars(fires[0][1], fires[0][1].start
                                                - dt.timedelta(minutes=trigger.minutes_before))}
            except SourceError:
                pass
            start = now.astimezone(settings.tz) + dt.timedelta(minutes=trigger.minutes_before)
            sample = Event("sample", "Example event", start, start + dt.timedelta(hours=1), False,
                           "Meeting room")
            return {"event": event_vars(sample, now)}
        if trigger.type == "watch":
            try:
                data = self.cache.get(trigger.url, FEED_MAX_AGE)
                if trigger.kind == "rss":
                    items = parse_items(data)
                    if items:
                        return {"item": item_vars(items[0])}
                else:
                    value = json_value(data, trigger.path)
                    return {"value": value, "old_value": value}
            except SourceError:
                pass
            if trigger.kind == "rss":
                return {"item": item_vars(Item("sample", "An example headline",
                                               "https://example.com/post", "", "Example feed"))}
            return {"value": 42, "old_value": 41}
        if trigger.type == "webhook":
            return {"payload": {"text": "Hello from a webhook", "title": "Webhook"}}
        return {}

    def next_runs(self, row: dict, count: int = 5) -> list[dt.datetime]:
        """Upcoming fire times, for the editor and the 'coming up' list."""
        now = self.clock()
        settings = self.settings()
        spec = models.ScheduleSpec.model_validate(row["spec"])
        return self.trigger_runs(spec.trigger, now, settings, count)

    def trigger_runs(self, trigger, now: dt.datetime, settings: models.Settings,
                     count: int = 5) -> list[dt.datetime]:
        if trigger.type in models.TIMED:
            return upcoming(trigger, now, settings, count)
        if trigger.type == "calendar":
            lead = dt.timedelta(minutes=trigger.minutes_before)
            events = self.calendar_events(trigger, now + lead,
                                          now + lead + dt.timedelta(days=7), settings)
            return [at for at, _ in calendar_fires(trigger, events) if at > now][:count]
        return []

    def reschedule(self, row: dict, now: dt.datetime | None = None) -> dict:
        """Recompute next_run_at after an edit (or a settings change)."""
        now = now or self.clock()
        settings = self.settings()
        spec = models.ScheduleSpec.model_validate(row["spec"])
        kind = spec.trigger.type
        held = self.store.state(row["id"], "held_until")
        if (kind in models.TIMED and held and held == row["next_run_at"]
                and parse_iso(held) > now):
            return row  # waiting for quiet hours to end; recomputing would lose that print
        following = None
        status = None
        if kind in models.TIMED:
            try:
                following = next_fire(spec.trigger, now, settings)
            except TriggerError as e:
                status = ("error", str(e))
            if following is None and status is None:
                status = ("finished", "No more runs.")
        elif kind == "watch":
            following = now  # poll straight away to take a first look
        row = self.store.update_schedule(row["id"], next_run_at=iso(following))
        if status:
            row = self.store.update_schedule(row["id"], last_status=status[0],
                                             last_message=status[1])
        self.wake()
        return row

    def reschedule_all(self) -> None:
        for row in self.store.schedules():
            try:
                spec = models.ScheduleSpec.model_validate(row["spec"])
            except ValidationError:
                continue
            if spec.trigger.type in models.TIMED:
                self.reschedule(row)


def quiet_end(local: dt.datetime, start: dt.time, end: dt.time) -> dt.datetime | None:
    """When quiet hours that contain `local` end; None when it's outside them."""
    tz = local.tzinfo
    now = local.time().replace(tzinfo=None)
    if start == end:
        return None
    if start < end:  # e.g. 13:00-14:00
        inside = start <= now < end
        end_day = local.date()
    else:  # over midnight, e.g. 22:00-07:00
        inside = now >= start or now < end
        end_day = local.date() + dt.timedelta(days=1) if now >= start else local.date()
    if not inside:
        return None
    return dt.datetime.combine(end_day, end, tz).astimezone(UTC)


def crossed(trigger: models.WatchTrigger, previous, value) -> bool:
    if trigger.condition == "changed":
        return value != previous
    try:
        new, old = float(value), float(previous)
    except (TypeError, ValueError):
        return False
    if trigger.condition == "above":
        return new > trigger.threshold >= old
    return new < trigger.threshold <= old
