"""Current assignments and a read-only view of older embedded interview assignments.

Browsing an older workspace never converts it, recreates a slot, or rewrites its history.
New campaign workspaces store their assignments on the evaluations.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from bson import ObjectId
from pymongo import UpdateOne

from app.models.candidature import Candidature
from app.models.interview import InterviewCampaign, InterviewEvaluation, InterviewSlot
from app.services.interviews.query_service import InterviewQueryService
from app.services.interviews.scheduling import LEGACY_MINUTES
from app.services.interviews.exceptions import InterviewValidationError


BATCH = 500


def _assigned(workspace_id):
    return InterviewEvaluation.objects(campaign_id=workspace_id, validator_id__ne=None)


def has_legacy_assignments(workspace):
    validators = (workspace.distribution or {}).get("validators") or {}
    return isinstance(validators, dict) and any(
        isinstance(item, dict) and ("candidates" in item or "slots" in item)
        for item in validators.values()
    )


def assert_writable_workspace(workspace):
    key = getattr(workspace, "referential_key", None)
    campaign_id = getattr(workspace, "candidature_campaign_id", None)
    expected = f"{getattr(workspace, 'formation', '')}:{campaign_id}"
    if (not isinstance(key, str) or not campaign_id or key != expected or has_legacy_assignments(workspace)):
        raise InterviewValidationError("Les entretiens historiques sont conservés en lecture seule.")


def _legacy_start(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def legacy_entries(workspace):
    """Read legacy membership and schedules without requiring a candidate or slot document."""
    config = workspace.distribution or {}
    validators = config.get("validators") or {}
    if not isinstance(validators, dict):
        return {}
    default_start = _legacy_start(config.get("starts_at"))
    entries = {}
    for validator_id, item in validators.items():
        if not isinstance(item, dict):
            continue
        slots = item.get("slots") or {}
        slots = slots if isinstance(slots, dict) else {}
        candidates = item.get("candidates") or []
        if not isinstance(candidates, (list, tuple)):
            continue
        for candidate_id in candidates:
            if not isinstance(candidate_id, str) or not candidate_id:
                continue
            slot = slots.get(candidate_id)
            slot = slot if isinstance(slot, dict) else {}
            start = _legacy_start(slot.get("at")) or default_start
            minutes = slot.get("minutes")
            if type(minutes) is not int or minutes <= 0:
                minutes = LEGACY_MINUTES if start else None
            entries[candidate_id] = {"validator_id": validator_id, "scheduled_at": start,
                                     "scheduled_minutes": minutes}
    return entries


def _workspace_entries(workspace_id, workspace=None):
    if workspace is None:
        workspace = InterviewCampaign.objects(id=workspace_id).only("distribution").first()
    entries = legacy_entries(workspace) if workspace else {}
    for row in _assigned(workspace_id).only(
        "candidature_id", "validator_id", "scheduled_at", "scheduled_minutes",
    ).as_pymongo():
        previous = entries.get(row["candidature_id"], {})
        same_validator = previous.get("validator_id") == row["validator_id"]
        entries[row["candidature_id"]] = {
            "validator_id": row["validator_id"],
            "scheduled_at": row.get("scheduled_at") or (previous.get("scheduled_at") if same_validator else None),
            "scheduled_minutes": row.get("scheduled_minutes") or (previous.get("scheduled_minutes") if same_validator else None),
        }
    return entries


def assignment_map(workspace_id):
    """{candidate id: validator id} for every assigned candidate of a workspace."""
    if not workspace_id:
        return {}
    return {candidate_id: row["validator_id"] for candidate_id, row in _workspace_entries(workspace_id).items()}


def counts(workspace_id):
    """Number of candidates per validator, computed by the database."""
    if not workspace_id:
        return {}
    workspace = InterviewCampaign.objects(id=workspace_id).only("distribution").first()
    if workspace and has_legacy_assignments(workspace):
        result = {}
        for row in _workspace_entries(workspace_id, workspace).values():
            validator_id = row["validator_id"]
            result[validator_id] = result.get(validator_id, 0) + 1
        return result
    pipeline = [{"$group": {"_id": "$validator_id", "count": {"$sum": 1}}}]
    return {row["_id"]: row["count"] for row in _assigned(workspace_id).aggregate(pipeline)}


def validator_candidates(workspace_id, validator_id):
    return [candidate_id for candidate_id, assigned_validator in assignment_map(workspace_id).items()
            if assigned_validator == validator_id]


def validator_rows(workspace_id, validator_id):
    """(start, candidate id, minutes) of a validator's interviews in a workspace, earliest first."""
    rows = [(row["scheduled_at"], candidate_id, row["scheduled_minutes"])
            for candidate_id, row in _workspace_entries(workspace_id).items() if row["validator_id"] == validator_id]
    return sorted(rows, key=lambda row: (row[0] is None, row[0] or datetime.min, row[1]))


def busy(validator_id, *, exclude=None):
    """Intervals already booked for a validator in every referential; `exclude` is a (workspace, candidate) pair."""
    booked = {}
    for row in InterviewEvaluation.objects(validator_id=validator_id, scheduled_at__ne=None).only(
        "campaign_id", "candidature_id", "scheduled_at", "scheduled_minutes",
    ).as_pymongo():
        if exclude and (row["campaign_id"], row["candidature_id"]) == exclude:
            continue
        start = row["scheduled_at"]
        booked[(row["campaign_id"], row["candidature_id"])] = (
            start, start + timedelta(minutes=row.get("scheduled_minutes") or LEGACY_MINUTES),
        )
    for workspace in InterviewCampaign.objects(
        __raw__={f"distribution.validators.{validator_id}.candidates": {"$exists": True}},
    ).only("distribution"):
        workspace_id = str(workspace.id)
        for candidate_id, row in _workspace_entries(workspace_id, workspace).items():
            key = (workspace_id, candidate_id)
            start = row["scheduled_at"]
            if row["validator_id"] != validator_id or not start or (exclude and key == exclude):
                continue
            booked[key] = (start, start + timedelta(minutes=row["scheduled_minutes"] or LEGACY_MINUTES))
    return list(booked.values())


def _ensure_slot(workspace, validator_id, item, entries, now):
    """The validator's slot carries the Teams link and the access window used by the validator workspace."""
    times = [(at, at + timedelta(minutes=minutes or LEGACY_MINUTES)) for _, at, minutes in entries if at]
    update = {"$setOnInsert": {
        "campaign_id": str(workspace.id), "formation": workspace.formation, "label": "Entretiens Teams",
        "status": "scheduled", "teams_url": item.get("teams_url"), "assigned_validator_ids": [validator_id], "created_at": now,
    }}
    if times:
        update["$min"] = {"start_at": min(start for start, _ in times)}
        update["$max"] = {"end_at": max(stop for _, stop in times)}
    else:
        update["$setOnInsert"].update(start_at=now, end_at=now)
    InterviewSlot._get_collection().update_one({"_id": ObjectId(item["slot_id"])}, update, upsert=True)


def assign(workspace, validator_id, item, entries, *, reconvened=None):
    """Assign (candidate id, start, minutes) entries to a validator; existing evaluations are moved, others created."""
    if not entries:
        return
    assert_writable_workspace(workspace)
    now = datetime.utcnow()
    workspace_id = str(workspace.id)
    _ensure_slot(workspace, validator_id, item, entries, now)
    for offset in range(0, len(entries), BATCH):
        chunk = entries[offset:offset + BATCH]
        candidates = {str(candidate.id): candidate for candidate in Candidature.objects(id__in=[entry[0] for entry in chunk])}
        operations = []
        for candidate_id, at, minutes in chunk:
            candidate = candidates.get(candidate_id)
            if not candidate:
                continue
            changes = {"validator_id": validator_id, "slot_id": item["slot_id"], "scheduled_at": at,
                       "scheduled_minutes": minutes, "updated_at": now}
            if reconvened and candidate_id in reconvened:
                changes["appointment_update"] = {"id": uuid4().hex, "pending": True, "notify": True}
                changes["interview_progress_status"] = "planifie"
            initial = {
                "candidate_snapshot": InterviewQueryService.build_candidate_snapshot(candidate),
                "final_status": "en_attente", "is_complete": False, "is_locked": False,
                "questionnaire": {}, "created_at": now,
            }
            if "interview_progress_status" not in changes:
                initial["interview_progress_status"] = "planifie"
            operations.append(UpdateOne({"campaign_id": workspace_id, "candidature_id": candidate_id}, {
                "$set": changes,
                "$setOnInsert": initial,
            }, upsert=True))
        if operations:
            InterviewEvaluation._get_collection().bulk_write(operations, ordered=False)


def replace_appointment(workspace, evaluation, validator_id, at, *, invited):
    """Keep the evaluation and stage its new appointment or its postponement."""
    now = datetime.utcnow()
    changes = {"updated_at": now, "appointment_update": {"id": uuid4().hex, "pending": invited, "notify": invited}}
    if validator_id:
        item = workspace.distribution["validators"][validator_id]
        _ensure_slot(workspace, validator_id, item, [(evaluation.candidature_id, at, evaluation.scheduled_minutes)], now)
        changes.update(validator_id=validator_id, slot_id=item["slot_id"], scheduled_at=at,
                       interview_progress_status="planifie")
    else:
        changes.update(validator_id=None, slot_id=None, scheduled_at=None, interview_progress_status="a_planifier")
    InterviewEvaluation._get_collection().update_one(
        {"_id": evaluation.id, "campaign_id": str(workspace.id), "validator_id": evaluation.validator_id,
         "scheduled_at": evaluation.scheduled_at, "questionnaire.status": {"$exists": False}, "is_complete": {"$ne": True}},
        {"$set": changes},
    )

def migrate_workspace(workspace):
    """Legacy conversion is disabled: historic interview records must not change."""
    raise InterviewValidationError("La conversion des entretiens historiques est désactivée ; leur lecture ne modifie aucune donnée.")
