"""Individual interview times: daily windows, breaks and no overlap for one validator.

Times are naive datetimes in Dakar time, which is UTC all year round.
"""

from datetime import date, datetime, time, timedelta
import re

from app.services.interviews.exceptions import InterviewValidationError


MAX_DAYS = 366
MAX_BREAKS = 5
LEGACY_MINUTES = 10
_CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _clock(value, label):
    if not isinstance(value, str) or not _CLOCK.match(value):
        raise InterviewValidationError(f"{label} : utilisez le format HH:MM.")
    hours, minutes = map(int, value.split(":"))
    return time(hours, minutes)


def _minutes(value):
    return value.hour * 60 + value.minute


def normalize_schedule(data, *, default_start_date=None):
    if not isinstance(data, dict):
        raise InterviewValidationError("Renseignez les horaires des entretiens.")
    start_date_text = data.get("start_date")
    if start_date_text in (None, ""):
        start_date_text = default_start_date
    try:
        start_date = date.fromisoformat(start_date_text)
    except (TypeError, ValueError) as error:
        raise InterviewValidationError("Indiquez la date de début des entretiens.") from error
    day_start = _clock(data.get("day_start"), "Heure de début")
    day_end = _clock(data.get("day_end"), "Heure de fin")
    if day_end <= day_start:
        raise InterviewValidationError("L’heure de fin doit être après l’heure de début.")
    duration = data.get("duration")
    if type(duration) is not int or not 5 <= duration <= 180:
        raise InterviewValidationError("La durée d’un entretien doit être comprise entre 5 et 180 minutes.")
    if _minutes(day_end) - _minutes(day_start) < duration:
        raise InterviewValidationError("La plage horaire est plus courte qu’un entretien.")
    raw_breaks = data.get("breaks", [])
    if not isinstance(raw_breaks, list) or len(raw_breaks) > MAX_BREAKS:
        raise InterviewValidationError(f"Indiquez au plus {MAX_BREAKS} pauses.")
    breaks = []
    for item in raw_breaks:
        if not isinstance(item, dict):
            raise InterviewValidationError("Pause invalide.")
        start = _clock(item.get("start"), "Début de pause")
        end = _clock(item.get("end"), "Fin de pause")
        if end <= start or start < day_start or end > day_end:
            raise InterviewValidationError("Chaque pause doit se situer dans la plage horaire, avec une fin après son début.")
        breaks.append({"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M")})
    breaks.sort(key=lambda item: item["start"])
    day_option = "skip_sunday" if "skip_sunday" in data else "skip_weekends"
    skip_days = data.get(day_option, True)
    if type(skip_days) is not bool:
        raise InterviewValidationError("Option week-end invalide.")
    return {
        "start_date": start_date.isoformat(), "day_start": day_start.strftime("%H:%M"), "day_end": day_end.strftime("%H:%M"),
        "duration": duration, "breaks": breaks, day_option: skip_days,
    }


def _round_up(value, step=5):
    extra_minute = bool(value.second or value.microsecond)
    value = value.replace(second=0, microsecond=0)
    if extra_minute:
        value += timedelta(minutes=1)
    remainder = value.minute % step
    return value + timedelta(minutes=step - remainder) if remainder else value


def availability_bounds(window):
    return datetime.fromisoformat(window["start"]), datetime.fromisoformat(window["end"])


def covering_window(windows, at, minutes):
    if not at:
        return None
    stop = at + timedelta(minutes=minutes or LEGACY_MINUTES)
    for window in windows:
        if not window.get("unavailable"):
            start, end = availability_bounds(window)
            if start <= at and stop <= end:
                return window
    return None


def free_times(start, end, duration, blocked, count):
    cursor = start
    while count > 0 and cursor + duration <= end:
        clash = next((stop for start, stop in blocked if start < cursor + duration and cursor < stop), None)
        if clash:
            cursor = clash
            continue
        yield cursor
        cursor += duration
        count -= 1


def plan_times(schedule, busy, count, now, *, windows=None):
    """Return `count` start times that avoid breaks, the past and the validator's busy intervals."""
    if count <= 0:
        return []
    duration = timedelta(minutes=schedule["duration"])
    day = max(date.fromisoformat(schedule["start_date"]), now.date())
    day_start = time.fromisoformat(schedule["day_start"])
    day_end = time.fromisoformat(schedule["day_end"])
    breaks = [(time.fromisoformat(item["start"]), time.fromisoformat(item["end"])) for item in schedule["breaks"]]
    skip_saturday = schedule.get("skip_weekends", False)
    skip_sunday = schedule.get("skip_sunday", skip_saturday)
    excluded_days = {weekday for weekday, skip in ((5, skip_saturday), (6, skip_sunday)) if skip}
    earliest = _round_up(now)
    confirmed = None
    if windows is not None:
        confirmed = {}
        for window in windows:
            if not window.get("unavailable"):
                start, end = availability_bounds(window)
                confirmed.setdefault(start.date(), []).append((start, end))
        if not confirmed:
            return []
    times = []
    for _ in range(MAX_DAYS):
        if len(times) >= count:
            break
        if day.weekday() not in excluded_days and (confirmed is None or day in confirmed):
            cursor = max(datetime.combine(day, day_start), earliest)
            end = datetime.combine(day, day_end)
            blocked = [(datetime.combine(day, start), datetime.combine(day, stop)) for start, stop in breaks]
            blocked += [(start, stop) for start, stop in busy if start < end and stop > cursor]
            windows_for_day = [(cursor, end)] if confirmed is None else sorted(confirmed[day])
            for start, stop in windows_for_day:
                times.extend(free_times(max(cursor, start), min(end, stop), duration, blocked, count - len(times)))
        day += timedelta(days=1)
    if len(times) < count and confirmed is None:
        raise InterviewValidationError(
            "Les horaires ne permettent pas de planifier tous les candidats sur une année. "
            "Élargissez la plage horaire ou réduisez la durée des entretiens."
        )
    return times
