"""Expand weekly availability into dated windows without overwriting confirmations."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from uuid import uuid4

from app.services.interviews.exceptions import InterviewValidationError
from app.services.interviews.scheduling import MAX_DAYS, _clock, availability_bounds


def _normalize_ranges(ranges):
    if not isinstance(ranges, list) or not ranges or any(not isinstance(item, dict) for item in ranges):
        raise InterviewValidationError("Ajoutez au moins une plage horaire.")
    hours = sorted(
        (_clock(item.get("start"), "Début de plage"), _clock(item.get("end"), "Fin de plage"))
        for item in ranges
    )
    if any(end <= start for start, end in hours):
        raise InterviewValidationError("L'heure de fin doit être après l'heure de début.")
    if any(right[0] < left[1] for left, right in zip(hours, hours[1:])):
        raise InterviewValidationError("Les plages horaires de la période se chevauchent.")
    return [{"start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes")}
            for start, end in hours]


def normalize_period(data, now):
    if not isinstance(data, dict):
        raise InterviewValidationError("Renseignez la période de disponibilité.")
    try:
        first = date.fromisoformat(data.get("start_date"))
        last = date.fromisoformat(data.get("end_date"))
    except (TypeError, ValueError) as error:
        raise InterviewValidationError("Choisissez les dates de début et de fin de la période.") from error
    if last < max(first, now.date()):
        raise InterviewValidationError("Choisissez une date de fin à venir, à partir du premier jour.")
    if (last - first).days >= MAX_DAYS:
        raise InterviewValidationError("La période doit tenir dans la limite d’un an du planning.")

    weekday_ranges = data.get("weekday_ranges")
    period = {"start_date": first.isoformat(), "end_date": last.isoformat()}
    if weekday_ranges is None:
        weekdays = data.get("weekdays")
        if not isinstance(weekdays, list) or not weekdays or any(type(day) is not int or day not in range(7) for day in weekdays):
            raise InterviewValidationError("Sélectionnez au moins un jour de la semaine.")
        period.update(weekdays=sorted(set(weekdays)), ranges=_normalize_ranges(data.get("ranges")))
    else:
        if not isinstance(weekday_ranges, list) or not weekday_ranges:
            raise InterviewValidationError("Sélectionnez au moins un jour de la semaine.")
        schedules = {}
        for day in weekday_ranges:
            weekday = day.get("weekday") if isinstance(day, dict) else None
            if type(weekday) is not int or weekday not in range(7) or weekday in schedules:
                raise InterviewValidationError("Vérifiez les jours sélectionnés.")
            schedules[weekday] = _normalize_ranges(day.get("ranges"))
        period.update(
            weekdays=sorted(schedules), ranges=schedules[min(schedules)],
            weekday_ranges=[{"weekday": day, "ranges": schedules[day]} for day in sorted(schedules)],
        )
    if next(period_intervals(period, now), None) is None:
        raise InterviewValidationError("La période ne contient aucune plage à venir pour les jours sélectionnés.")
    return period


def period_intervals(period, now):
    first = max(date.fromisoformat(period["start_date"]), now.date())
    last = date.fromisoformat(period["end_date"])
    schedules = period.get("weekday_ranges") or [
        {"weekday": weekday, "ranges": period["ranges"]} for weekday in period["weekdays"]
    ]
    schedules = {schedule["weekday"]: schedule["ranges"] for schedule in schedules}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        ranges = schedules.get(day.weekday())
        if not ranges:
            continue
        for hours in ranges:
            start = datetime.fromisoformat(f"{day}T{hours['start']}")
            end = datetime.fromisoformat(f"{day}T{hours['end']}")
            if end > now:
                yield start, end


def make_window(start, end):
    return {"id": uuid4().hex, "start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes")}


def new_period_windows(intervals, existing, now):
    occupied_days = defaultdict(list)
    for window in existing:
        start, end = availability_bounds(window)
        occupied_days[start.date()].append((start, end))
    for intervals_on_day in occupied_days.values():
        intervals_on_day.sort()

    for start, end in intervals:
        # Keep existing confirmations, appointments and declared absences on that date.
        cursor = start
        for occupied_start, occupied_end in occupied_days[start.date()]:
            if occupied_start >= end:
                break
            if cursor < occupied_start and occupied_start > now:
                yield make_window(cursor, occupied_start)
            cursor = max(cursor, occupied_end)
        if cursor < end:
            yield make_window(cursor, end)
