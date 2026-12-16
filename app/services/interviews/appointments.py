"""Candidate appointment links and planning coordination."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from uuid import uuid4

from bson import ObjectId
from flask import current_app, has_app_context
from itsdangerous import BadData, URLSafeSerializer
from pymongo.errors import DuplicateKeyError

from app.config import Config
from app.models.interview import InterviewCampaign, InterviewEvaluation
from app.models.user import User
from app.services.candidatures.current_edition import current_edition_campaign_ids
from app.services.interviews.candidate_scope import eligible_candidates
from app.services.interviews.exceptions import InterviewConflictError, InterviewNotFoundError
from app.services.interviews.scheduling import availability_bounds, covering_window
from app.services.trainings.catalog import find_training


PRESENCE_ALERT_MINUTES = 10
PRESENCE_CONFIRM_MINUTES = 30


@contextmanager
def planning_lock():
    """Serialize confirmation of plans that may reserve the same validator across referentials."""
    collection = InterviewCampaign._get_db()["interview_planning_lock"]
    now = datetime.utcnow()
    owner = uuid4().hex
    try:
        collection.update_one(
            {"_id": "interviews", "expires": {"$lte": now}},
            {"$set": {"owner": owner, "expires": now + timedelta(minutes=5)}},
            upsert=True,
        )
    except DuplicateKeyError as error:
        raise InterviewConflictError("Une modification du planning est en cours. Réessayez dans un instant.") from error
    try:
        yield
    finally:
        collection.update_one({"_id": "interviews", "owner": owner}, {"$set": {"expires": datetime.utcnow()}})


def _setting(name):
    return current_app.config.get(name, getattr(Config, name)) if has_app_context() else getattr(Config, name)


def _signer():
    return URLSafeSerializer(_setting("SECRET_KEY"), salt="odc-interview-appointment", signer_kwargs={"digest_method": sha256})


def _email_fingerprint(email):
    return sha256(email.strip().casefold().encode()).hexdigest()


def appointment_url(evaluation_id, email):
    token = _signer().dumps([str(evaluation_id), _email_fingerprint(email)])
    return f"{_setting('FRONTEND_URL').rstrip('/')}/entretiens/rendez-vous#{token}"


def appointment_state(token, now, *, validate_url):
    invalid = InterviewNotFoundError("Ce rendez-vous est introuvable ou son lien a expiré.")
    if not isinstance(token, str) or len(token) > 512:
        raise invalid
    try:
        evaluation_id, recipient = _signer().loads(token)
        if not ObjectId.is_valid(evaluation_id) or not isinstance(recipient, str):
            raise ValueError
    except (BadData, TypeError, ValueError) as error:
        raise invalid from error
    evaluation = InterviewEvaluation.objects(id=evaluation_id).first()
    workspace = InterviewCampaign.objects(id=evaluation.campaign_id).first() if evaluation else None
    if not workspace or workspace.candidature_campaign_id not in current_edition_campaign_ids():
        raise invalid
    training = find_training(workspace.formation)
    candidates = eligible_candidates(training, workspace.candidature_campaign_id, [evaluation.candidature_id], fields=("email",)) if training else []
    if not candidates or not compare_digest(recipient, _email_fingerprint(candidates[0].email)):
        raise invalid

    context = {"training": training["title"]}
    if evaluation.questionnaire.get("status") in {"validated", "absent"} or evaluation.is_complete:
        return {**context, "status": "completed"}
    at = evaluation.scheduled_at
    validator_id = evaluation.validator_id
    item = workspace.distribution.get("validators", {}).get(validator_id, {})
    if not at or not item.get("teams_url") or not User.objects(id=validator_id, is_active=True).first():
        return {**context, "status": "postponed"}
    window = covering_window(item.get("availability", []), at, evaluation.scheduled_minutes)
    requires_presence = workspace.distribution.get("availability_enabled", False)
    if requires_presence and window is None:
        return {**context, "status": "postponed"}

    context["starts_at"] = at.isoformat(timespec="minutes") + "Z"
    if now < at - timedelta(minutes=PRESENCE_ALERT_MINUTES):
        return {**context, "status": "scheduled"}
    if requires_presence and now >= availability_bounds(window)[1]:
        return {**context, "status": "completed"}
    if requires_presence and not window.get("ready_at"):
        return {**context, "status": "waiting"}
    return {**context, "status": "ready", "meeting_url": validate_url(item["teams_url"])}
