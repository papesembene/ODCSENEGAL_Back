"""Candidate membership shared by interview planning, juries and invitations."""

from bson import ObjectId
from mongoengine import Q

from app.models.candidature import Candidature
from app.models.candidature_campaign import CandidatureCampaign
from app.models.interview import InterviewCampaign
from app.repositories.candidature_filters import candidate_filter
from app.services.candidatures.current_edition import current_edition_campaign_ids
from app.services.trainings.age_rules import midnight, parse_age_rule, rule_bounds
from app.services.trainings.catalog import find_training


def campaign_candidates(formation, source):
    unlinked = Q(candidature_campaign_id__in=[None, ""], created_at__gte=source.start_at, created_at__lte=source.end_at)
    overlaps = CandidatureCampaign.objects(
        id__ne=source.id, formation__in=["all", formation], status__in=["published", "archived"],
        start_at__lte=source.end_at, end_at__gte=source.start_at,
    ).only("start_at", "end_at")
    for overlap in overlaps:
        unlinked &= Q(created_at__lt=overlap.start_at) | Q(created_at__gt=overlap.end_at)
    return Candidature.objects(
        Q(candidature_campaign_id=str(source.id)) | unlinked,
        __raw__=candidate_filter({"desired_training": formation, "training_site": "dakar"}),
    )


def eligible_at_submission(candidate, rule):
    if candidate.status == "rejected" or not candidate.date_of_birth or not candidate.created_at:
        return False
    submission = candidate.created_at.date()
    if candidate.date_of_birth > submission:
        return False
    if rule is None:
        return True
    lower, upper = rule_bounds(rule, submission)
    birth = midnight(candidate.date_of_birth)
    return (lower is None or lower <= birth) and birth < upper


def eligible_candidates(training, campaign_id, candidate_ids=None, *, fields=()):
    if not training or not ObjectId.is_valid(campaign_id):
        return []
    if candidate_ids is not None:
        candidate_ids = [value for value in candidate_ids if ObjectId.is_valid(value)]
        if not candidate_ids:
            return []
    source = CandidatureCampaign.objects(id=campaign_id, status__in=["published", "archived"]).first()
    if not source:
        return []
    query = campaign_candidates(training["code"], source)
    if candidate_ids is not None:
        query = query.filter(id__in=candidate_ids)
    query = query.only("status", "created_at", "date_of_birth", *fields).order_by("created_at", "id")
    rule = parse_age_rule(training.get("level"))
    return [candidate for candidate in query if eligible_at_submission(candidate, rule)]


def workspace_candidate_ids(workspace, ids=None):
    if not workspace or not workspace.candidature_campaign_id:
        return set()
    training = find_training(workspace.formation)
    return {str(candidate.id) for candidate in eligible_candidates(training, workspace.candidature_campaign_id, ids)}


def scope_current_evaluations(query):
    """Scope stored evaluations from this edition before pagination, including existing assignments."""
    workspace_ids = [value for value in query.distinct("campaign_id") if ObjectId.is_valid(value)]
    if not workspace_ids:
        return query
    workspaces = list(InterviewCampaign.objects(
        id__in=workspace_ids, candidature_campaign_id__in=current_edition_campaign_ids(),
    ).only("formation", "candidature_campaign_id"))
    if not workspaces:
        return query
    visible = Q(campaign_id__nin=[str(item.id) for item in workspaces])
    for workspace in workspaces:
        workspace_id = str(workspace.id)
        assigned = query.filter(campaign_id=workspace_id).distinct("candidature_id")
        visible |= Q(campaign_id=workspace_id, candidature_id__in=list(workspace_candidate_ids(workspace, assigned)))
    return query.filter(visible)
