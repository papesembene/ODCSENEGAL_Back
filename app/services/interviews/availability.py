"""Confirmed interviewer availability, presence, and coverage of absences."""

from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import chain

from bson import BSON
from pymongo import UpdateOne

from app.models.email_job import EmailJob
from app.models.interview import InterviewCampaign, InterviewEvaluation
from app.models.user import User
from app.services.candidatures.current_edition import current_edition_campaign_ids
from app.services.email_outbox import EmailOutbox
from app.services.interviews import assignments
from app.services.interviews.appointments import PRESENCE_ALERT_MINUTES, PRESENCE_CONFIRM_MINUTES
from app.services.interviews.availability_periods import make_window, new_period_windows, normalize_period, period_intervals
from app.services.interviews.candidate_scope import workspace_candidate_ids
from app.services.interviews.exceptions import InterviewConflictError, InterviewForbiddenError, InterviewValidationError
from app.services.interviews.member_roles import has_role
from app.services.interviews.referential_service import INVITATION_KIND, InterviewInvitationOutbox
from app.services.interviews.scheduling import LEGACY_MINUTES, availability_bounds, covering_window, free_times


def _visible_appointments(workspace, now):
    return InterviewEvaluation.objects(
        campaign_id=str(workspace.id), validator_id__ne=None, scheduled_at__gte=now.replace(hour=0, minute=0, second=0, microsecond=0),
        questionnaire__status__exists=False, is_complete__ne=True,
    ).only("id", "validator_id", "candidature_id", "scheduled_at", "scheduled_minutes").order_by("scheduled_at", "candidature_id")


def _parse_window(data, now):
    try:
        start = datetime.strptime(data.get("start"), "%Y-%m-%dT%H:%M")
        end = datetime.strptime(data.get("end"), "%Y-%m-%dT%H:%M")
    except (TypeError, ValueError) as error:
        raise InterviewValidationError("Renseignez le jour et les heures de disponibilité.") from error
    if start.date() != end.date() or end <= max(start, now):
        raise InterviewValidationError("Choisissez une plage à venir, sur une même journée, avec une fin après le début.")
    return start, end


def window_status(window, times, now):
    start, end = availability_bounds(window)
    booked = [at for at in times if start <= at < end]
    first = min(booked, default=None)
    return {
        **window, "booked": len(booked), "first_interview": first.isoformat(timespec="minutes") if first else None,
        "can_confirm": bool(first and not window.get("unavailable") and first - timedelta(minutes=PRESENCE_CONFIRM_MINUTES) <= now < end),
        "overdue": bool(first and not window.get("ready_at") and not window.get("unavailable")
                        and first - timedelta(minutes=PRESENCE_ALERT_MINUTES) <= now < end),
    }


PRESENCE_ALERT_KIND = "interview_presence_alert"


def _replacement_plan(rows, windows, busy, now):
    placements = {}
    for row in rows:
        at = row.scheduled_at
        minutes = row.scheduled_minutes or LEGACY_MINUTES
        duration = timedelta(minutes=minutes)
        if at < now:
            continue
        for validator_id, available in windows.items():
            if covering_window(available, at, minutes) and not any(
                start < at + duration and at < end for start, end in busy[validator_id]
            ):
                placements[str(row.id)] = (validator_id, at)
                busy[validator_id].append((at, at + duration))
                break
    for row in rows:
        if str(row.id) in placements:
            continue
        duration = timedelta(minutes=row.scheduled_minutes or LEGACY_MINUTES)
        earliest = max(row.scheduled_at, now.replace(second=0, microsecond=0) + timedelta(minutes=1))
        options = []
        for validator_id, available in windows.items():
            for window in available:
                start, end = availability_bounds(window)
                at = next(free_times(max(start, earliest), end, duration, busy[validator_id], 1), None)
                if at is not None:
                    options.append((at, validator_id))
                    break
        if options:
            at, validator_id = min(options)
            placements[str(row.id)] = (validator_id, at)
            busy[validator_id].append((at, at + duration))
    return placements


class InterviewAvailabilityService:
    def __init__(self, referentials, now=None):
        self.referentials = referentials
        self.now = now or datetime.utcnow

    def _workspace(self, formation, data):
        workspace, training, source = self.referentials._workspace(
            formation, campaign_id=data.get("campaign_id"), writable=True,
        )
        if not workspace or not source:
            raise InterviewValidationError("Configurez d’abord les validateurs de ce référentiel.")
        return workspace, training, source

    def _state(self, workspace, owner=None):
        now = self.now()
        config = workspace.distribution
        times = defaultdict(list)
        query = _visible_appointments(workspace, now)
        if owner:
            query = query.filter(validator_id=owner)
        for row in query:
            times[row.validator_id].append(row.scheduled_at)
        return {
            "revision": config["revision"],
            "period": config.get("availability_period"),
            "validators": {validator_id: [status for status in (
                window_status(window, times[validator_id], now) for window in item.get("availability", [])
            ) if availability_bounds(status)[1] > now or status.get("unavailable") and status["booked"]]
                for validator_id, item in config["validators"].items() if owner is None or owner == validator_id},
        }

    def get(self, formation, campaign_id=None):
        workspace, _, _ = self._workspace(formation, {"campaign_id": campaign_id})
        return self._state(workspace)

    def member_workspaces(self, user):
        if not has_role(user, "validator"):
            return []
        owner = str(user.id)
        workspaces = InterviewCampaign.objects(candidature_campaign_id__in=list(current_edition_campaign_ids()),
            __raw__={f"distribution.validators.{owner}": {"$exists": True}})
        return [{
            "id": str(workspace.id), "formation": workspace.formation, "name": workspace.name,
            "campaign_id": workspace.candidature_campaign_id, **self._state(workspace, owner),
        } for workspace in workspaces if not assignments.has_legacy_assignments(workspace)]

    def update(self, formation, data, user, *, self_service=False):
        workspace, training, _ = self._workspace(formation, data)
        config = workspace.distribution
        revision = data.get("revision")
        if type(revision) is not int or revision != config["revision"]:
            raise InterviewConflictError("Le planning a changé. Actualisez avant de recommencer.")
        if self_service and not has_role(user, "validator"):
            raise InterviewForbiddenError("Seul un validateur peut gérer ses disponibilités.")
        operation = data.get("operation")
        now = self.now()
        if operation == "set_period":
            if self_service:
                raise InterviewForbiddenError("La période commune est définie par l’équipe d’organisation.")
            config["availability_period"] = normalize_period(data.get("period"), now)
            self.referentials._save(workspace, revision, config)
            return self._state(workspace)

        validator_id = str(user.id) if self_service else data.get("validator_id")
        item = config["validators"].get(validator_id) if isinstance(validator_id, str) else None
        if item is None:
            raise InterviewValidationError("Sélectionnez un validateur de ce référentiel.")
        active = self.referentials._validators(training["code"])
        add_windows = operation in ("add", "use_period", "add_period", "replace_period")
        if (add_windows or operation == "ready") and validator_id not in active:
            raise InterviewValidationError("Le compte du validateur doit être actif.")
        windows = item.get("availability", [])
        window = next((window for window in windows if window["id"] == data.get("window_id")), None)
        changes = {}
        if add_windows:
            if operation == "add":
                start, end = _parse_window(data, now)
                if any(not window.get("unavailable") and start < past_end and past_start < end
                       for window in windows for past_start, past_end in [availability_bounds(window)]):
                    raise InterviewValidationError("Cette plage chevauche une disponibilité déjà enregistrée.")
                additions = [make_window(start, end)]
            else:
                period = config.get("availability_period") if operation == "use_period" else normalize_period(data.get("period"), now)
                if not period:
                    raise InterviewValidationError("Définissez d’abord la période commune des entretiens.")
                if operation == "replace_period":
                    period_start = datetime.fromisoformat(period["start_date"])
                    period_end = datetime.fromisoformat(period["end_date"]).replace(
                        hour=23, minute=59, second=59, microsecond=999999,
                    )
                    booked = InterviewEvaluation.objects(
                        campaign_id=str(workspace.id), validator_id=validator_id,
                        scheduled_at__gte=period_start, scheduled_at__lte=period_end,
                    ).scalar("scheduled_at")
                    booked_times = list(booked)
                    requested = set(period_intervals(period, now))
                    retained = []
                    for existing in windows:
                        start, end = availability_bounds(existing)
                        if (
                            not period_start <= start <= period_end or end <= now
                            or existing.get("unavailable") or existing.get("ready_at")
                            or (start, end) in requested
                            or any(start <= at < end for at in booked_times)
                        ):
                            retained.append(existing)
                    changes["removed"] = len(windows) - len(retained)
                    windows = retained
                intervals = period_intervals(period, now)
                first = next(intervals, None)
                if first is None:
                    raise InterviewValidationError("Cette période ne contient plus de plages à venir.")
                additions = list(new_period_windows(chain([first], intervals), windows, now))
            changes["added"] = len(additions)
            if not additions and not changes.get("removed"):
                return {**self._state(workspace, validator_id if self_service else None), **changes}
            item["availability"] = sorted([*windows, *additions], key=lambda window: window["start"])
            config["availability_enabled"] = True
            if not self_service:
                config["planning_admin_id"] = str(user.id)
            if operation != "add" and len(BSON.encode({**workspace.to_mongo(), "distribution": config})) > 16 * 1024 * 1024:
                raise InterviewValidationError("Cette période contient trop de plages pour ce référentiel.")
        elif operation in ("remove", "ready", "absence") and window:
            start, end = availability_bounds(window)
            rows = list(_visible_appointments(workspace, now).filter(
                validator_id=validator_id, scheduled_at__gte=start, scheduled_at__lt=end,
            ))
            if operation == "remove":
                if rows:
                    raise InterviewConflictError("Des entretiens utilisent cette plage. Faites traiter l’absence par l’équipe d’organisation.")
                item["availability"] = [value for value in windows if value["id"] != window["id"]]
            elif operation == "ready":
                if not self_service:
                    raise InterviewForbiddenError("Le validateur confirme lui-même sa présence.")
                status = window_status(window, [row.scheduled_at for row in rows], now)
                if not status["can_confirm"]:
                    raise InterviewValidationError("La présence peut être confirmée dès 30 minutes avant le premier entretien.")
                if window.get("ready_at"):
                    return self._state(workspace, validator_id)
                window["ready_at"] = now.isoformat(timespec="minutes")
            elif self_service:
                raise InterviewForbiddenError("Le remplacement est réservé aux administrateurs.")
            else:
                return self._cover_absence(workspace, training, data, validator_id, window, rows, active, now)
        else:
            raise InterviewValidationError("Choisissez une plage de disponibilité et une action valides.")

        self.referentials._save(workspace, revision, config)
        return {**self._state(workspace, validator_id if self_service else None), **changes}

    def _cover_absence(self, workspace, training, data, owner, window, rows, active, now):
        validators = workspace.distribution["validators"]
        eligible = workspace_candidate_ids(workspace, [row.candidature_id for row in rows])
        rows = [row for row in rows if row.candidature_id in eligible]
        windows = {validator_id: [window for window in item.get("availability", []) if not window.get("unavailable")]
                   for validator_id, item in validators.items()
                   if validator_id != owner and validator_id in active and item.get("teams_url")}
        windows = {validator_id: confirmed for validator_id, confirmed in windows.items() if confirmed}
        placements = _replacement_plan(rows, windows, {validator_id: assignments.busy(validator_id) for validator_id in windows}, now)
        same_time = sum(placements.get(str(row.id), (None, None))[1] == row.scheduled_at for row in rows)
        digest = sha256(repr([(str(row.id), row.scheduled_at, placements.get(str(row.id))) for row in rows]).encode()).hexdigest()
        summary = {"same_time": same_time, "moved": len(placements) - same_time,
                   "postponed": len(rows) - len(placements), "plan": digest}
        if data.get("preview") is True:
            return summary
        if data.get("plan") != digest:
            raise InterviewConflictError("Les créneaux ont changé. Prévisualisez de nouveau le remplacement.")
        window["unavailable"] = True
        self.referentials._save(workspace, data.get("revision"), workspace.distribution)

        invited = set(EmailJob.objects(
            kind=INVITATION_KIND, batch_key=str(workspace.id), candidate_id__in=[row.candidature_id for row in rows],
            status__ne="cancelled",
        ).distinct("candidate_id"))
        for row in rows:
            target, at = placements.get(str(row.id), (None, None))
            assignments.replace_appointment(workspace, row, target, at, invited=row.candidature_id in invited)
        InterviewInvitationOutbox().flush_changes(str(workspace.id))
        return summary


class InterviewPresenceAlerts(EmailOutbox):
    """Notify the planning administrator when an upcoming host has not checked in."""

    def enqueue(self):
        now = self.now()
        workspaces = InterviewCampaign.objects(
            candidature_campaign_id__in=list(current_edition_campaign_ids()),
            distribution__availability_enabled=True, distribution__planning_admin_id__exists=True,
        ).only("id", "distribution")
        for workspace in workspaces:
            config = workspace.distribution
            admin_id = config["planning_admin_id"]
            rows = _visible_appointments(workspace, now).filter(
                scheduled_at__gte=now - timedelta(minutes=PRESENCE_ALERT_MINUTES),
                scheduled_at__lte=now + timedelta(minutes=PRESENCE_ALERT_MINUTES),
            )
            operations = {}
            for row in rows:
                item = config["validators"].get(row.validator_id, {})
                window = covering_window(item.get("availability", []), row.scheduled_at, row.scheduled_minutes)
                if not window or window.get("ready_at") or availability_bounds(window)[1] <= now:
                    continue
                key = sha256(f"presence:{workspace.id}:{window['id']}".encode()).hexdigest()
                operations.setdefault(key, UpdateOne({"dedup_key": key}, {"$setOnInsert": {
                    "dedup_key": key, "batch_key": str(workspace.id), "kind": PRESENCE_ALERT_KIND, "candidate_id": admin_id,
                    "status": "pending", "attempts": 0, "created_at": now, "next_attempt_at": now,
                    "payload": {"validator_id": row.validator_id, "window_id": window["id"]},
                }}, upsert=True))
            if operations:
                self._insert_jobs(EmailJob._get_collection(), list(operations.values()))

    @staticmethod
    def prepare(job, now):
        from html import escape
        from urllib.parse import quote

        from app.config import Config

        workspace = InterviewCampaign.objects(id=job.batch_key).first()
        admin = User.objects(id=job.candidate_id, is_admin=True, is_active=True).only("email", "profile_data").first()
        if (not admin or (admin.profile_data or {}).get("admin_scope") == "interview_member" or not workspace
                or workspace.candidature_campaign_id not in current_edition_campaign_ids()):
            return None
        validator_id = job.payload["validator_id"]
        item = workspace.distribution["validators"].get(validator_id, {})
        window = next((window for window in item.get("availability", []) if window["id"] == job.payload["window_id"]), None)
        if not window or window.get("ready_at") or window.get("unavailable"):
            return None
        start, end = availability_bounds(window)
        if end <= now or not _visible_appointments(workspace, now).filter(
            validator_id=validator_id, scheduled_at__gte=start, scheduled_at__lt=end,
        ).first():
            return None
        validator = User.objects(id=validator_id).only("first_name", "last_name", "email").first()
        name = (f"{validator.first_name or ''} {validator.last_name or ''}".strip() or validator.email) if validator else "Le validateur"
        url = escape(f"{Config.FRONTEND_URL.rstrip('/')}/astrodmin/entretiens/referentiels/{quote(workspace.formation, safe='')}", quote=True)
        return [admin.email], "Présence à confirmer pour les entretiens – Orange Digital Center", (
            f"<p>{escape(name)} n’a pas confirmé sa présence pour les entretiens de {escape(workspace.name)}.</p>"
            f'<p><a href="{url}">Ouvrir l’organisation des entretiens</a></p>'
        )

    @staticmethod
    def on_accepted(_job, _now):
        pass
