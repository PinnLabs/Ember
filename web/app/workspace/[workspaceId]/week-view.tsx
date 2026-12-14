"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";

import {
  DEFAULT_PREFERENCES,
  type Calendar,
  type Preferences,
  type RecurrenceRule,
  type TimeFormat,
} from "@/lib/types";
import { FINE_POINTER, useMediaQuery } from "@/lib/use-media-query";

const HOUR_PX = 56;
const DAY_MS = 24 * 60 * 60 * 1000;
const MINUTE_MS = 60 * 1000;
const DRAG_SNAP_MINUTES = 5;
/** Horizontal indent per level of an overlapping event stack. */
const STACK_OFFSET_PX = 14;
const DRAG_CLICK_THRESHOLD_PX = 4;
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
// `getDay()` returns 0 (Sun)..6 (Sat), matching WEEKDAYS index order.
const MONTHS = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

/** A single scheduled block. Events are not wired to the backend yet, so the
 * grid renders empty until an events source is passed in. */
export type WeekEvent = {
  id: string;
  calendarId: string;
  calendarName?: string;
  title: string;
  description?: string | null;
  location?: string | null;
  attendees?: string[];
  start: Date;
  end: Date;
  /** Resolved paint color: the event's own override, else its calendar's. */
  color: string;
  /** The event's own color, or null when it inherits the calendar's. */
  colorOverride?: string | null;
  allDay?: boolean;
  /** Set on every occurrence of a recurring series; identical across occurrences. */
  recurrence?: RecurrenceRule | null;
};

export type CalendarView = "week" | "day";

type WeekViewProps = {
  calendars: Calendar[];
  preferences?: Preferences;
  /** "week" shows the 7-day grid; "day" shows a single column for `date`. */
  view: CalendarView;
  /** The focused day — the week containing it, or that day itself. Controlled. */
  date: Date;
  onDateChange: (date: Date) => void;
  onViewChange: (view: CalendarView) => void;
  events?: WeekEvent[];
  hiddenCalendarIds?: Set<string>;
  /** Fires when the visible day span changes, so the parent can fetch events. */
  onVisibleRangeChange?: (start: Date, end: Date) => void;
  /** Fires when an empty slot is clicked, to open the create dialog prefilled. */
  onSlotClick?: (start: Date) => void;
  /** Fires when an event block is clicked, to open its detail popover. */
  onEventClick?: (event: WeekEvent, anchor: DOMRect) => void;
  /** Fires when a timed event is dropped into a new slot. */
  onEventMove?: (event: WeekEvent, start: Date, end: Date) => void | Promise<void>;
};

type DragState = {
  eventKey: string;
  event: WeekEvent;
  pointerId: number;
  initialClientX: number;
  initialClientY: number;
  startOffsetMinutes: number;
  durationMinutes: number;
  previewStart: Date;
  previewEnd: Date;
  dragged: boolean;
};

type ResizeState = {
  eventKey: string;
  event: WeekEvent;
  pointerId: number;
  edge: "start" | "end";
  initialClientY: number;
  columnTop: number;
  dayStart: Date;
  previewStart: Date;
  previewEnd: Date;
  resized: boolean;
};

/** Translucent fill from a hex color, for the frosted event blocks. */
function hexToRgba(hex: string, alpha: number): string {
  const value = hex.replace("#", "");
  const r = parseInt(value.slice(0, 2), 16);
  const g = parseInt(value.slice(2, 4), 16);
  const b = parseInt(value.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

type PositionedEvent = {
  event: WeekEvent;
  key: string;
  displayStart: Date;
  displayEnd: Date;
  /** Depth in an overlapping stack; 0 when nothing sits underneath. */
  stackIndex: number;
};

/** Order a day's blocks by start time and record how many earlier blocks each
 * one covers, so the ones on top can be offset and painted opaque instead of
 * blending into a washed-out pile. */
function layoutDayEvents(entries: Omit<PositionedEvent, "stackIndex">[]): PositionedEvent[] {
  const sorted = [...entries].sort(
    (a, b) =>
      a.displayStart.getTime() - b.displayStart.getTime() ||
      b.displayEnd.getTime() - a.displayEnd.getTime(),
  );
  const placed: PositionedEvent[] = [];
  for (const entry of sorted) {
    const covered = placed.filter(
      (other) =>
        other.displayStart.getTime() < entry.displayEnd.getTime() &&
        entry.displayStart.getTime() < other.displayEnd.getTime(),
    );
    const stackIndex = covered.length
      ? Math.max(...covered.map((other) => other.stackIndex)) + 1
      : 0;
    placed.push({ ...entry, stackIndex });
  }
  return placed;
}

const WEEKDAY_LONG = [
  "Sunday",
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
];

/** Midnight of the week containing `date`, respecting the user's chosen first
 * weekday (0 = Sunday .. 6 = Saturday). */
function startOfWeek(date: Date, weekStartsOn: number): Date {
  const result = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  const shift = (result.getDay() - weekStartsOn + 7) % 7;
  result.setDate(result.getDate() - shift);
  return result;
}

function isSameDay(a: Date, b: Date): boolean {
  return (
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate()
  );
}

function formatHour(hour: number, format: TimeFormat): string {
  if (format === "24h") return `${String(hour).padStart(2, "0")}:00`;
  if (hour === 0) return "12 AM";
  if (hour === 12) return "Noon";
  if (hour < 12) return `${hour} AM`;
  return `${hour - 12} PM`;
}

function formatClock(date: Date, format: TimeFormat): string {
  const h = date.getHours();
  const m = String(date.getMinutes()).padStart(2, "0");
  if (format === "24h") return `${String(h).padStart(2, "0")}:${m}`;
  const period = h < 12 ? "AM" : "PM";
  const hour12 = h % 12 === 0 ? 12 : h % 12;
  return date.getMinutes() === 0 ? `${hour12} ${period}` : `${hour12}:${m} ${period}`;
}

function eventKey(event: WeekEvent): string {
  return `${event.id}-${event.start.getTime()}`;
}

function startOfDay(date: Date): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate());
}

function addMinutes(date: Date, minutes: number): Date {
  return new Date(date.getTime() + minutes * MINUTE_MS);
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function snapMinutes(minutes: number): number {
  return Math.round(minutes / DRAG_SNAP_MINUTES) * DRAG_SNAP_MINUTES;
}

/** Google-Calendar-style calendar: sticky day header + all-day row over a
 * scrollable 24-hour time grid. Renders a 7-day week or a single day depending
 * on `view`. Follows the app's fixed dark theme. */
export function WeekView({
  calendars,
  preferences = DEFAULT_PREFERENCES,
  view,
  date,
  onDateChange,
  onViewChange,
  events = [],
  hiddenCalendarIds,
  onVisibleRangeChange,
  onSlotClick,
  onEventClick,
  onEventMove,
}: WeekViewProps) {
  const today = useMemo(() => new Date(), []);
  const scrollRef = useRef<HTMLDivElement>(null);
  const suppressClickRef = useRef<string | null>(null);
  const suppressSlotClickRef = useRef(false);
  const [now, setNow] = useState(() => new Date());
  const [dragging, setDragging] = useState<DragState | null>(null);
  const [resizing, setResizing] = useState<ResizeState | null>(null);

  const { week_starts_on, work_day_start, work_day_end, time_format } = preferences;
  const isDay = view === "day";

  const days = useMemo(() => {
    if (isDay) {
      return [new Date(date.getFullYear(), date.getMonth(), date.getDate())];
    }
    const weekStart = startOfWeek(date, week_starts_on);
    return Array.from({ length: 7 }, (_, i) => new Date(weekStart.getTime() + i * DAY_MS));
  }, [isDay, date, week_starts_on]);

  // Column count shared by every row so the header, all-day row, and body stay
  // aligned whether there are 7 columns or 1.
  const gridStyle = { "--week-columns": days.length } as CSSProperties;

  const visibleEvents = useMemo(
    () =>
      events.filter(
        (event) => !hiddenCalendarIds || !hiddenCalendarIds.has(event.calendarId),
      ),
    [events, hiddenCalendarIds],
  );

  const rangeStart = days[0];
  const rangeEnd = new Date(days[days.length - 1].getTime() + DAY_MS);

  // All-day events as continuous bars: clip each to the visible days, then
  // stack them into the first lane free over their whole span.
  const allDayBars = useMemo(() => {
    // round() absorbs the hour a DST change adds to or drops from a day.
    const dayIndex = (date: Date) => Math.round((date.getTime() - days[0].getTime()) / DAY_MS);
    const bars = visibleEvents
      .filter((event) => event.allDay)
      .map((event) => {
        const first = dayIndex(event.start);
        // end is exclusive (midnight after the last day); keep at least one day.
        const last = Math.max(dayIndex(event.end), first + 1);
        return {
          event,
          from: Math.max(first, 0),
          to: Math.min(last, days.length),
          clippedStart: first < 0,
          clippedEnd: last > days.length,
          lane: 0,
        };
      })
      .filter((bar) => bar.from < bar.to)
      .sort((a, b) => a.from - b.from || b.to - b.from - (a.to - a.from));
    const laneEnds: number[] = [];
    for (const bar of bars) {
      const lane = laneEnds.findIndex((end) => end <= bar.from);
      bar.lane = lane === -1 ? laneEnds.length : lane;
      laneEnds[bar.lane] = bar.to;
    }
    return { bars, lanes: Math.max(laneEnds.length, 1) };
  }, [visibleEvents, days]);

  // Tell the parent which span is on screen so it can load matching events.
  useEffect(() => {
    onVisibleRangeChange?.(rangeStart, rangeEnd);
    // Depend on the millisecond bounds, not the callback identity, to avoid a
    // refetch loop if the parent passes a fresh function each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rangeStart.getTime(), rangeEnd.getTime()]);

  // Scroll so the start of the working day sits near the top on mount.
  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = Math.max(work_day_start - 1, 0) * HOUR_PX;
    }
  }, [work_day_start]);

  // Advance the current-time indicator each minute.
  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 60_000);
    return () => clearInterval(id);
  }, []);

  const hasCalendars = calendars.length > 0;
  const canDragEvents = useMediaQuery(FINE_POINTER);
  const nowOffset = (now.getHours() * 60 + now.getMinutes()) / 60 * HOUR_PX;

  const step = isDay ? DAY_MS : 7 * DAY_MS;
  const shift = (delta: number) => onDateChange(new Date(date.getTime() + delta * step));

  const updateDragPreview = useCallback((state: DragState, clientX: number, clientY: number): DragState => {
    const target = document.elementFromPoint(clientX, clientY);
    const column = target?.closest<HTMLElement>("[data-week-day-index]");
    if (!column) return state;

    const dayIndex = Number(column.dataset.weekDayIndex);
    const day = days[dayIndex];
    if (!day) return state;

    const rect = column.getBoundingClientRect();
    const pointerMinutes = ((clientY - rect.top) / HOUR_PX) * 60;
    const maxStartMinutes = Math.max(0, 24 * 60 - Math.min(state.durationMinutes, 24 * 60));
    const startMinutes = clamp(
      snapMinutes(pointerMinutes - state.startOffsetMinutes),
      0,
      maxStartMinutes,
    );
    const previewStart = addMinutes(startOfDay(day), startMinutes);
    const previewEnd = addMinutes(previewStart, state.durationMinutes);
    const moved =
      state.dragged ||
      Math.abs(clientX - state.initialClientX) > DRAG_CLICK_THRESHOLD_PX ||
      Math.abs(clientY - state.initialClientY) > DRAG_CLICK_THRESHOLD_PX;
    return { ...state, previewStart, previewEnd, dragged: moved };
  }, [days]);

  useEffect(() => {
    if (!dragging) return;

    function handlePointerMove(event: PointerEvent) {
      event.preventDefault();
      setDragging((state) => {
        if (!state || state.pointerId !== event.pointerId) return state;
        return updateDragPreview(state, event.clientX, event.clientY);
      });
    }

    function finishDrag(event: PointerEvent) {
      setDragging((state) => {
        if (!state || state.pointerId !== event.pointerId) return state;
        if (state.dragged) {
          suppressClickRef.current = state.eventKey;
          suppressSlotClickRef.current = true;
          void onEventMove?.(state.event, state.previewStart, state.previewEnd);
        }
        return null;
      });
    }

    window.addEventListener("pointermove", handlePointerMove, { passive: false });
    window.addEventListener("pointerup", finishDrag);
    window.addEventListener("pointercancel", finishDrag);
    return () => {
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("pointerup", finishDrag);
      window.removeEventListener("pointercancel", finishDrag);
    };
  }, [dragging, onEventMove, updateDragPreview]);

  useEffect(() => {
    if (!resizing) return;

    function handlePointerMove(event: PointerEvent) {
      event.preventDefault();
      setResizing((state) => {
        if (!state || state.pointerId !== event.pointerId) return state;
        const pointerMinutes = snapMinutes(((event.clientY - state.columnTop) / HOUR_PX) * 60);
        const startMinutes = (state.event.start.getTime() - state.dayStart.getTime()) / MINUTE_MS;
        const endMinutes = (state.event.end.getTime() - state.dayStart.getTime()) / MINUTE_MS;
        const resized =
          state.resized ||
          Math.abs(event.clientY - state.initialClientY) > DRAG_CLICK_THRESHOLD_PX;

        if (state.edge === "start") {
          const nextStart = clamp(pointerMinutes, 0, endMinutes - DRAG_SNAP_MINUTES);
          return {
            ...state,
            previewStart: addMinutes(state.dayStart, nextStart),
            resized,
          };
        }

        const nextEnd = clamp(pointerMinutes, startMinutes + DRAG_SNAP_MINUTES, 24 * 60);
        return {
          ...state,
          previewEnd: addMinutes(state.dayStart, nextEnd),
          resized,
        };
      });
    }

    function finishResize(event: PointerEvent) {
      setResizing((state) => {
        if (!state || state.pointerId !== event.pointerId) return state;
        if (state.resized) {
          suppressClickRef.current = state.eventKey;
          suppressSlotClickRef.current = true;
          void onEventMove?.(state.event, state.previewStart, state.previewEnd);
        }
        return null;
      });
    }

    window.addEventListener("pointermove", handlePointerMove, { passive: false });
    window.addEventListener("pointerup", finishResize);
    window.addEventListener("pointercancel", finishResize);
    return () => {
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("pointerup", finishResize);
      window.removeEventListener("pointercancel", finishResize);
    };
  }, [resizing, onEventMove]);

  return (
    <div className="week-view">
      <header className="week-header">
        <h1 className="week-title">
          {isDay ? (
            <>
              {WEEKDAY_LONG[date.getDay()]}, {MONTHS[date.getMonth()]}{" "}
              <span>
                {date.getDate()}, {date.getFullYear()}
              </span>
            </>
          ) : (
            <>
              {MONTHS[days[3].getMonth()]} <span>{days[3].getFullYear()}</span>
            </>
          )}
        </h1>
        <div className="week-nav">
          <div className="week-view-toggle">
            <button
              type="button"
              className={`week-view-toggle-button${!isDay ? " week-view-toggle-button--active" : ""}`}
              onClick={() => onViewChange("week")}
            >
              Week
            </button>
            <button
              type="button"
              className={`week-view-toggle-button${isDay ? " week-view-toggle-button--active" : ""}`}
              onClick={() => onViewChange("day")}
            >
              Day
            </button>
          </div>
          <button
            type="button"
            className="week-nav-button"
            aria-label={isDay ? "Previous day" : "Previous week"}
            onClick={() => shift(-1)}
          >
            <ChevronLeft size={18} />
          </button>
          <button
            type="button"
            className="week-today-button"
            onClick={() => onDateChange(new Date())}
          >
            Today
          </button>
          <button
            type="button"
            className="week-nav-button"
            aria-label={isDay ? "Next day" : "Next week"}
            onClick={() => shift(1)}
          >
            <ChevronRight size={18} />
          </button>
        </div>
      </header>

      <div
        className="week-grid"
        ref={scrollRef}
        role="region"
        aria-label={isDay ? "Day schedule" : "Week schedule"}
        tabIndex={0}
      >
        <div className="week-grid-inner" style={gridStyle}>
          <div className="week-head">
            <div className="week-columns week-daybar">
              <div className="week-gutter-cell" />
              {days.map((day) => {
                const isToday = isSameDay(day, today);
                return (
                  <div className="week-dayhead" key={day.toISOString()}>
                    <span className="week-dayhead-name">{WEEKDAYS[day.getDay()]}</span>
                    <span
                      className={`week-dayhead-date${isToday ? " week-dayhead-date--today" : ""}`}
                    >
                      {day.getDate()}
                    </span>
                  </div>
                );
              })}
            </div>

            <div
              className="week-columns week-allday"
              style={{ gridTemplateRows: `repeat(${allDayBars.lanes}, auto)` }}
            >
              <div
                className="week-gutter-cell week-allday-label"
                style={{ gridColumn: 1, gridRow: `1 / span ${allDayBars.lanes}` }}
              >
                all-day
              </div>
              {days.map((day, i) => (
                <div
                  className="week-allday-cell"
                  key={day.toISOString()}
                  style={{ gridColumn: i + 2, gridRow: `1 / span ${allDayBars.lanes}` }}
                />
              ))}
              {allDayBars.bars.map(({ event, from, to, lane, clippedStart, clippedEnd }) => (
                <div
                  className={`week-event week-event--allday${clippedStart ? " week-event--cont-start" : ""}${clippedEnd ? " week-event--cont-end" : ""}`}
                  key={`${event.id}-${event.start.getTime()}`}
                  style={{
                    gridColumn: `${from + 2} / ${to + 2}`,
                    gridRow: lane + 1,
                    background: hexToRgba(event.color, 0.32),
                    borderLeft: clippedStart ? "none" : `3px solid ${event.color}`,
                  }}
                  onClick={(e) => {
                    e.stopPropagation();
                    onEventClick?.(event, e.currentTarget.getBoundingClientRect());
                  }}
                >
                  {event.title}
                </div>
              ))}
            </div>
          </div>

          <div className="week-columns week-body" style={{ height: 24 * HOUR_PX }}>
            <div className="week-gutter">
              {Array.from({ length: 24 }, (_, hour) => (
                <div className="week-gutter-hour" key={hour} style={{ height: HOUR_PX }}>
                  {hour > 0 && (
                    <span className="week-gutter-time">{formatHour(hour, time_format)}</span>
                  )}
                </div>
              ))}
            </div>

            {days.map((day, dayIndex) => {
              const isToday = isSameDay(day, today);
              const dayEvents = visibleEvents.filter(
                (event) =>
                  !event.allDay &&
                  isSameDay(
                    dragging?.eventKey === eventKey(event) ? dragging.previewStart : event.start,
                    day,
                  ),
              );
              return (
                <div
                  className="week-col"
                  key={day.toISOString()}
                  data-week-day-index={dayIndex}
                  onClick={(e) => {
                    if (suppressSlotClickRef.current) {
                      suppressSlotClickRef.current = false;
                      return;
                    }
                    if (!onSlotClick) return;
                    const rect = e.currentTarget.getBoundingClientRect();
                    const hour = Math.max(
                      0,
                      Math.min(23, Math.floor((e.clientY - rect.top) / HOUR_PX)),
                    );
                    onSlotClick(new Date(day.getFullYear(), day.getMonth(), day.getDate(), hour));
                  }}
                >
                  {work_day_start > 0 && (
                    <div
                      className="week-offhours"
                      style={{ top: 0, height: work_day_start * HOUR_PX }}
                    />
                  )}
                  {work_day_end < 24 && (
                    <div
                      className="week-offhours"
                      style={{ top: work_day_end * HOUR_PX, height: (24 - work_day_end) * HOUR_PX }}
                    />
                  )}

                  {Array.from({ length: 24 }, (_, hour) => (
                    <div className="week-hour" key={hour} style={{ height: HOUR_PX }} />
                  ))}

                  {isToday && (
                    <div className="week-now" style={{ top: nowOffset }}>
                      <span className="week-now-dot" />
                    </div>
                  )}

                  {layoutDayEvents(
                    dayEvents.map((event) => {
                      const key = eventKey(event);
                      const preview =
                        dragging?.eventKey === key
                          ? { start: dragging.previewStart, end: dragging.previewEnd }
                          : resizing?.eventKey === key
                            ? { start: resizing.previewStart, end: resizing.previewEnd }
                            : null;
                      return {
                        event,
                        key,
                        displayStart: preview?.start ?? event.start,
                        displayEnd: preview?.end ?? event.end,
                      };
                    }),
                  ).map(({ event, key, displayStart, displayEnd, stackIndex }) => {
                    const top =
                      (displayStart.getHours() * 60 + displayStart.getMinutes()) / 60 * HOUR_PX;
                    const height = Math.max(
                      (displayEnd.getTime() - displayStart.getTime()) / 3_600_000 * HOUR_PX,
                      18,
                    );
                    const draggable = canDragEvents && !event.allDay && Boolean(onEventMove);
                    const active =
                      dragging?.eventKey === key || resizing?.eventKey === key;
                    return (
                      <div
                        className={`week-event${dragging?.eventKey === key ? " week-event--dragging" : ""}${
                          resizing?.eventKey === key ? " week-event--resizing" : ""
                        }${
                          draggable ? " week-event--draggable" : ""
                        }${stackIndex > 0 ? " week-event--stacked" : ""}`}
                        key={key}
                        style={{
                          top,
                          height,
                          left: 2 + stackIndex * STACK_OFFSET_PX,
                          zIndex: active ? 20 : 1 + stackIndex,
                          background: hexToRgba(
                            event.color,
                            stackIndex > 0 ? Math.min(0.94, 0.78 + stackIndex * 0.06) : 0.24,
                          ),
                          borderLeftColor: event.color,
                        }}
                        onPointerDown={(e) => {
                          if (!draggable || e.button !== 0) return;
                          e.preventDefault();
                          e.stopPropagation();
                          const rect = e.currentTarget.getBoundingClientRect();
                          const resizeZone = Math.min(12, rect.height / 3);
                          const edge =
                            e.clientY - rect.top <= resizeZone
                              ? "start"
                              : rect.bottom - e.clientY <= resizeZone
                                ? "end"
                                : null;
                          if (edge) {
                            const column = e.currentTarget.closest<HTMLElement>("[data-week-day-index]");
                            if (!column) return;
                            setResizing({
                              eventKey: key,
                              event,
                              pointerId: e.pointerId,
                              edge,
                              initialClientY: e.clientY,
                              columnTop: column.getBoundingClientRect().top,
                              dayStart: startOfDay(event.start),
                              previewStart: event.start,
                              previewEnd: event.end,
                              resized: false,
                            });
                            return;
                          }
                          const durationMinutes = Math.max(
                            DRAG_SNAP_MINUTES,
                            Math.round((event.end.getTime() - event.start.getTime()) / MINUTE_MS),
                          );
                          setDragging({
                            eventKey: key,
                            event,
                            pointerId: e.pointerId,
                            initialClientX: e.clientX,
                            initialClientY: e.clientY,
                            startOffsetMinutes: ((e.clientY - rect.top) / HOUR_PX) * 60,
                            durationMinutes,
                            previewStart: event.start,
                            previewEnd: event.end,
                            dragged: false,
                          });
                        }}
                        onClick={(e) => {
                          e.stopPropagation();
                          if (suppressClickRef.current === key) {
                            suppressClickRef.current = null;
                            return;
                          }
                          onEventClick?.(event, e.currentTarget.getBoundingClientRect());
                        }}
                      >
                        <span className="week-event-title">{event.title}</span>
                        {height > 32 && (
                          <span className="week-event-time">
                            {formatClock(displayStart, time_format)} – {formatClock(displayEnd, time_format)}
                          </span>
                        )}
                        {height <= 32 && (
                          <span className="week-event-time-small">
                            {formatClock(displayStart, time_format)} – {formatClock(displayEnd, time_format)}
                          </span>
                        )}
                        {draggable && (
                          <>
                            <span
                              className="week-event-resize-handle week-event-resize-handle--start"
                            />
                            <span
                              className="week-event-resize-handle week-event-resize-handle--end"
                            />
                          </>
                        )}
                      </div>
                    );
                  })}
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {!hasCalendars && (
        <p className="week-empty-hint">No calendars yet — create one to start scheduling.</p>
      )}
    </div>
  );
}
