# Copyright 2022 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

"""Scheduled life events.

A :class:`LifeEvent` runs a callable in a given simulated month: ``year`` and ``month`` (default:
the first simulated month of that year, i.e. January, or the start month of a part-year first
year). :class:`LifeEvents` holds the schedule and fires each event during that month's ``events``
stage (see ``LifeModel.STAGES``): after the month's income has arrived and before its bills are
paid, so an event's one-time expense is paid that month, a home bought that month is paid for from
then on and its sale gains are taxed with the year's return, and a marriage, state move or salary
change applies from that month (and to the year's return).

An event can opt into a different stage with ``stage=``: ``"pre_step"`` fires before the month's
income arrives, ``"post_step"`` after the month's bills have been paid (so its effect starts next
month).

Events in the same schedule and stage fire by calendar day. An unspecified day sorts as day 1.
Events on the same day keep their scheduled order.
"""

import calendar
import warnings
from collections import OrderedDict
from collections.abc import Callable, MutableSequence
from datetime import date
from itertools import count
from typing import ClassVar

from .model import Event, EventKind, LifeModelAgent

#: Stages a life event may fire in.
LIFE_EVENT_STAGES = ("pre_step", "events", "post_step")


class LifeEventRecord(Event):
    """Event-log entry written when a scheduled life event fires.

    It carries the event's name, scheduled year and month, and firing stage. When a day was given,
    the exported event details include ``scheduled_day``.
    """

    def __init__(self, life_event: "LifeEvent", stage: str):
        super().__init__(EventKind.LIFE_EVENT_FIRED, message=f"Life event: {life_event.name}", stage=stage)
        self.name = life_event.name
        self.scheduled_year = life_event.year
        self.scheduled_month = life_event.month
        if life_event.day is not None:
            self.details["scheduled_day"] = life_event.day
        self.stage = stage


class _PendingEvents(MutableSequence["LifeEvent"]):
    """List-style access to the queued events in schedule order."""

    def __init__(self, schedule):
        self.schedule = schedule

    def __len__(self):
        return len(self.schedule._pending)

    def __iter__(self):
        return iter(self.schedule._pending.values())

    def __getitem__(self, index):
        return list(self)[index]

    def __setitem__(self, index, value):
        events = list(self)
        events[index] = value
        self.schedule._replace_queue(events)

    def __delitem__(self, index):
        events = list(self)
        del events[index]
        self.schedule._replace_queue(events)

    def __eq__(self, other):
        if isinstance(other, (list, _PendingEvents)):
            return list(self) == list(other)
        return NotImplemented

    def insert(self, index, event):
        events = list(self)
        events.insert(index, event)
        self.schedule._replace_queue(events)

    def append(self, event):
        self.schedule._enqueue(event)


class LifeEvents(LifeModelAgent):
    # Fire pre_step events before RMDs (-10) and income (0); post_step events after the rest of the
    # month's post_step.
    STEP_PRIORITY: ClassVar[dict[str, int]] = {"pre_step": -15, "post_step": 10}

    def __init__(self, model, life_events: list["LifeEvent"] | None = None, *, allow_past: bool = False):
        """List of life events

        Args:
            model (LifeModel): LifeModel in which the life events take place.
            life_events (List[LifeEvent], optional): List of life events. Defaults to None.
            allow_past (bool, optional): Events dated before the next simulated month (for a model
                that has not started, before its first month) can never fire on schedule. By default
                they raise ``ValueError``; with ``allow_past=True`` they are applied immediately, at
                construction (the right behaviour for "they got married in 2024"). Note that an
                applied past expense is charged to the first simulated month. Keyword-only.

        Raises:
            ValueError: If an event is dated in the past and ``allow_past`` is False.
        """
        super().__init__(model)
        self.allow_past = allow_past
        self._pending = OrderedDict()
        self._event_ids = count()
        self._month_buckets = {}
        self._month_views: dict[tuple[int, int], tuple[LifeEvent, ...]] = {}
        self._life_events = _PendingEvents(self)
        self.month_end_callbacks: list[Callable[[date], None]] = []
        for life_event in [] if life_events is None else life_events:
            self.add(life_event)

    @property
    def life_events(self) -> MutableSequence["LifeEvent"]:
        """Pending events in schedule order."""
        return self._life_events

    @life_events.setter
    def life_events(self, events) -> None:
        self._replace_queue(list(events))

    def due_month(self, life_event: "LifeEvent") -> int:
        """The month ``life_event`` fires in: its own ``month``, else the first simulated month of its
        year (January, or the start month of a part-year first year)."""
        if life_event.month is not None:
            return life_event.month
        return self.model.start_month if life_event.year == self.model.start_year else 1

    def events_in_month(self, year: int, month: int) -> tuple["LifeEvent", ...]:
        """Return an immutable view of this month's events in schedule order."""
        key = (year, month)
        bucket = self._month_buckets.get(key)
        if not bucket:
            return ()
        if key not in self._month_views:
            self._month_views[key] = tuple(bucket.values())
        return self._month_views[key]

    def _enqueue(self, event: "LifeEvent", *, before_same_day: bool = False) -> None:
        token = next(self._event_ids)
        self._pending[token] = event
        event._schedules.add(self)
        key = (event.year, self.due_month(event))
        bucket = self._month_buckets.get(key)
        if bucket is None:
            bucket = self._month_buckets[key] = OrderedDict()
        bucket[token] = event
        self._month_views.pop(key, None)
        if before_same_day:
            self._pending.move_to_end(token, last=False)
            bucket.move_to_end(token, last=False)

    def _replace_queue(self, events: list["LifeEvent"]) -> None:
        for event in self._pending.values():
            event._schedules.discard(self)
        self._pending.clear()
        self._month_buckets.clear()
        self._month_views.clear()
        for event in events:
            self._enqueue(event)

    def add(self, life_event: "LifeEvent", *, before_same_day: bool = False) -> None:
        """Schedule an event, optionally before events already queued for its day and stage."""
        if (life_event.year, self.due_month(life_event)) < (self.model.year, self.model.month):
            if not self.allow_past:
                when = life_event.year if life_event.month is None else f"{life_event.year}-{life_event.month:02d}"
                raise ValueError(
                    f"Life event {life_event.name!r} is dated {when}, before the simulation's next "
                    f"month {self.model.year}-{self.model.month:02d}, so it would never fire. Pass "
                    "allow_past=True to apply past events immediately."
                )
            self._fire_one(life_event, stage="construction")
            return
        if life_event.year > self.model.end_year:
            warnings.warn(
                f"Life event {life_event.name!r} is dated {life_event.year}, after the simulation's end year "
                f"{self.model.end_year}; it will not fire.",
                UserWarning,
                stacklevel=2,
            )
        self._enqueue(life_event, before_same_day=before_same_day)

    def _repr_html_(self):
        table = "<table>"
        table += "<tr><th>Year:</th><th>Event:</th></tr>\n"
        table += "".join(f"<tr><td>{x.year}</td><td>{x.name}</td></tr>\n" for x in self.life_events)
        table += "</table>"
        return table

    def _fire_one(self, life_event: "LifeEvent", stage: str) -> None:
        life_event.event(*life_event.event_args)
        self.model.event_log.add(LifeEventRecord(life_event, stage))

    def _fire_stage(self, stage: str) -> None:
        """Fire this month's events scheduled for ``stage`` and drop them from the schedule."""
        year, month = self.model.year, self.model.month
        key = (year, month)
        bucket = self._month_buckets.get(key)
        due = []
        if bucket:
            due = [(token, event) for token, event in bucket.items() if event.stage == stage]
            for token, event in due:
                del self._pending[token]
                del bucket[token]
                event._schedules.discard(self)
            if due:
                self._month_views.pop(key, None)
                if not bucket:
                    del self._month_buckets[key]
                due.sort(key=lambda entry: entry[1].day or 1)
        if stage == "post_step" and self.month_end_callbacks:
            last_day = calendar.monthrange(year, month)[1]
            for _, event in due:
                if event.day != last_day:
                    self._fire_one(event, stage)
            for callback in self.month_end_callbacks:
                callback(date(year, month, last_day))
            for _, event in due:
                if event.day == last_day:
                    self._fire_one(event, stage)
        else:
            for _, event in due:
                self._fire_one(event, stage)

    def pre_step(self):
        self._fire_stage("pre_step")

    def events(self):
        self._fire_stage("events")

    def post_step(self):
        self._fire_stage("post_step")


class LifeEvent:
    def __init__(
        self,
        year: int,
        name: str,
        event: Callable,
        *event_args,
        stage: str = "events",
        month: int | None = None,
        day: int | None = None,
    ):
        """Life Event.

        Args:
            year (int): Year in which the life event takes place.
            name (str): Name of the event.
            event (Callable): Callable performed at the specified year.
            *event_args: Arguments to pass to the event callable.
            stage (str, optional): Stage the event fires in: ``"events"`` (default; after the month's
                income, before its bills), ``"pre_step"`` (before the month's income arrives) or
                ``"post_step"`` (after the month's bills; takes effect next month). Keyword-only.
            month (int, optional): Month (1-12) the event fires in. Defaults to the first simulated
                month of ``year`` (January, or the start month of a part-year first year).
                Keyword-only.
            day (int, optional): Calendar day within an explicit month. Determines firing order
                within the same stage. Defaults to day 1 for ordering. Keyword-only.
        """
        if stage not in LIFE_EVENT_STAGES:
            raise ValueError(f"Unknown life event stage {stage!r}; expected one of {LIFE_EVENT_STAGES}")
        self.year = year
        self._schedules: set[LifeEvents] = set()
        self.set_date(month, day)
        self.name = name
        self.event = event
        self.event_args = event_args
        self.stage = stage

    def set_date(self, month: int | None, day: int | None) -> None:
        """Set the month and day the event fires in, within its ``year``.

        Args:
            month (int, optional): Month (1-12), or None for the first simulated month of the year.
            day (int, optional): Calendar day within ``month``; requires an explicit month.

        Raises:
            ValueError: The month is outside 1-12, a day is given without a month, or the day does
                not exist in that month.
        """
        month = None if month is None else int(month)
        if month is not None and not 1 <= month <= 12:
            raise ValueError(f"Life event month must be 1-12, got {month}")
        if day is not None:
            if month is None:
                raise ValueError("A life event day requires an explicit month")
            last_day = calendar.monthrange(self.year, month)[1]
            if not 1 <= int(day) <= last_day:
                raise ValueError(f"Life event day must be 1-{last_day} for {self.year}-{month:02d}, got {day}")
        self.month = month
        self.day = day
        for schedule in tuple(self._schedules):
            schedule._replace_queue(list(schedule.life_events))

    def eval_event(self, year, *, model=None) -> bool:
        """Run the event if it is scheduled for ``year`` (regardless of stage). Returns whether it ran.

        Kept for direct callers; the engine fires events through :class:`LifeEvents`, which also
        logs them. Pass ``model`` (keyword-only) to log the firing on its event log too.
        """
        if self.year == year:
            self.event(*self.event_args)
            if model is not None:
                model.event_log.add(LifeEventRecord(self, getattr(model, "current_stage", None) or "direct"))
            return True
        return False
