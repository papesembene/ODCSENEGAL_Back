"""Candidate assignments are stored on the interview evaluations, one indexed document per candidate.

The referential workspace (InterviewCampaign.distribution) keeps only settings: the selected validators
with their slot and Teams link, the remaining links and the dispatch schedule. Assignment lists used to
live inside that document; they grew with every candidate and were rewritten on each change, so
`migrate_workspace` moves them to the evaluations once, the first time an older workspace is opened.
"""

from datetime import datetime, timedelta

from bson import ObjectId
from pymongo import UpdateOne

from app.models.candidature import Candidature
from app.models.interview import InterviewCampaign, InterviewEvaluation, InterviewSlot
from app.services.interviews.query_service import InterviewQueryService
from app.services.interviews.scheduling import LEGACY_MINUTES


BATCH = 500


def _assigned(workspace_id):
    return InterviewEvaluation.objects(campaign_id=workspace_id, validator_id__ne=None)


def assignment_map(workspace_id):
    """{candidate id: validator id} for every assigned candidate of a workspace."""
    if not workspace_id:
        return {}
    return {row["candidature_id"]: row["validator_id"] for row in _assigned(workspace_id).only(
        "candidature_id", "validator_id",
    ).as_pymongo()}


def counts(workspace_id):
    """Number of candidates per validator, computed by the database."""
    if not workspace_id:
        return {}
    pipeline = [{"$group": {"_id": "$validator_id", "count": {"$sum": 1}}}]
    return {row["_id"]: row["count"] for row in _assigned(workspace_id).aggregate(pipeline)}


def validator_candidates(workspace_id, validator_id):
    return list(_assigned(workspace_id).filter(validator_id=validator_id).distinct("candidature_id"))


def validator_rows(workspace_id, validator_id):
    """(start, candidate id, minutes) of a validator's interviews in a workspace, earliest first."""
    rows = [(row.get("scheduled_at"), row["candidature_id"], row.get("scheduled_minutes"))
            for row in _assigned(workspace_id).filter(validator_id=validator_id).only(
                "candidature_id", "scheduled_at", "scheduled_minutes",
            ).as_pymongo()]
    return sorted(rows, key=lambda row: (row[0] is None, row[0] or datetime.min, row[1]))


def busy(validator_id, *, exclude=None):
    """Intervals already booked for a validator in every referential; `exclude` is a (workspace, candidate) pair."""
    for workspace in InterviewCampaign.objects(
        __raw__={f"distribution.validators.{validator_id}.candidates": {"$exists": True}},
    ):
        migrate_workspace(workspace)
    intervals = []
    for row in InterviewEvaluation.objects(validator_id=validator_id, scheduled_at__ne=None).only(
        "campaign_id", "candidature_id", "scheduled_at", "scheduled_minutes",
    ).as_pymongo():
        if exclude and (row["campaign_id"], row["candidature_id"]) == exclude:
            continue
        start = row["scheduled_at"]
        intervals.append((start, start + timedelta(minutes=row.get("scheduled_minutes") or LEGACY_MINUTES)))
    return intervals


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


def assign(workspace, validator_id, item, entries):
    """Assign (candidate id, start, minutes) entries to a validator; existing evaluations are moved, others created."""
    if not entries:
        return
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
            operations.append(UpdateOne({"campaign_id": workspace_id, "candidature_id": candidate_id}, {
                "$set": {"validator_id": validator_id, "slot_id": item["slot_id"], "scheduled_at": at,
                         "scheduled_minutes": minutes, "updated_at": now},
                "$setOnInsert": {
                    "candidate_snapshot": InterviewQueryService.build_candidate_snapshot(candidate),
                    "interview_progress_status": "planifie", "final_status": "en_attente", "is_complete": False,
                    "is_locked": False, "questionnaire": {}, "created_at": now,
                },
            }, upsert=True))
        if operations:
            InterviewEvaluation._get_collection().bulk_write(operations, ordered=False)


def migrate_workspace(workspace):
    """Move legacy assignment lists from the workspace document to the evaluations. Idempotent; returns True if done."""
    config = workspace.distribution or {}
    validators = config.get("validators") or {}
    if not any("candidates" in item or "slots" in item for item in validators.values()):
        return False
    legacy_start = datetime.fromisoformat(config["starts_at"]) if config.get("starts_at") else None
    for validator_id, item in validators.items():
        slots = item.get("slots") or {}
        entries = []
        for candidate_id in item.get("candidates") or []:
            slot = slots.get(candidate_id)
            if slot:
                entries.append((candidate_id, datetime.fromisoformat(slot["at"]), slot["minutes"]))
            else:
                entries.append((candidate_id, legacy_start, LEGACY_MINUTES if legacy_start else None))
        if entries and item.get("slot_id"):
            assign(workspace, validator_id, item, entries)
    cleaned = {**config, "validators": {
        validator_id: {key: value for key, value in item.items() if key not in {"candidates", "slots"}}
        for validator_id, item in validators.items()
    }}
    # Same revision on purpose: the meaning of the settings does not change, open pages stay valid.
    InterviewCampaign.objects(id=workspace.id, distribution__revision=config.get("revision")).update_one(
        set__distribution=cleaned,
    )
    workspace.distribution = cleaned
    return True
