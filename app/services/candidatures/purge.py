"""Remove every interview and Bootcamp trace of a deleted candidature.

Without this, a deleted candidate would keep an evaluation (which also holds the validator assignment),
a place in the pre-selection or a Bootcamp, and could still receive a queued e-mail.
"""

from app.models.bootcamp import BootcampParticipant
from app.models.email_job import EmailJob
from app.models.interview import InterviewCampaign, InterviewEvaluation


def purge_candidate_traces(candidate_id):
    candidate_id = str(candidate_id)
    removed = {"evaluations": InterviewEvaluation.objects(candidature_id=candidate_id).delete()}
    removed["bootcamps"] = BootcampParticipant.objects(candidate_id=candidate_id).delete()
    # Sent e-mails stay as history; anything not yet delivered is cancelled.
    removed["emails"] = EmailJob.objects(candidate_id=candidate_id, status__in=["pending", "sending", "failed"]).update(
        set__status="cancelled", unset__payload=1,
    )
    # Assignments live on the evaluations deleted above; only the pre-selection still lists candidates.
    for workspace in InterviewCampaign.objects(preselection__selected=candidate_id):
        selection = workspace.preselection or {}
        selection["selected"] = [value for value in selection.get("selected", []) if value != candidate_id]
        tie = selection.get("tie")
        if tie:
            tie["candidates"] = [value for value in tie["candidates"] if value != candidate_id]
            tie["selected"] = [value for value in tie["selected"] if value != candidate_id]
        selection.pop("fingerprint", None)
        selection["revision"] = selection.get("revision", 0) + 1
        InterviewCampaign.objects(id=workspace.id).update_one(set__preselection=selection)
    return removed


def release_excluded_candidate(candidate_id):
    """A candidate excluded from the process leaves interviews not yet started; started ones stay as history.

    Undelivered invitations are cancelled. Bootcamp places are handled by the caller (exclusion is refused).
    """
    candidate_id = str(candidate_id)
    released = InterviewEvaluation.objects(
        candidature_id=candidate_id, __raw__={"$or": [{"questionnaire.status": {"$exists": False}}, {"questionnaire.status": None}]},
    ).delete()
    cancelled = EmailJob.objects(
        candidate_id=candidate_id, kind="interview_invitation", status__in=["pending", "sending", "failed"],
    ).update(set__status="cancelled", unset__payload=1)
    return {"evaluations": released, "emails": cancelled}
