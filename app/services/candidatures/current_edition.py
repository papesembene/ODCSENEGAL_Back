"""Resolve the active candidature edition without relying on the calendar year.

An edition is identified by the promotion label on its campaigns. Published campaigns
take precedence (open, then upcoming, then most recently closed); archived campaigns
with the same promotion remain part of that edition's workflow.
"""

from datetime import datetime

from app.models.candidature_campaign import CandidatureCampaign


def current_edition_campaigns(now=None):
    now = now or datetime.utcnow()
    campaigns = list(CandidatureCampaign.objects(
        status__in=["published", "archived"],
    ).order_by("start_at", "-id"))
    if not campaigns:
        return []

    published = [item for item in campaigns if item.status == "published"]
    open_now = [item for item in published if item.start_at <= now <= item.end_at]
    upcoming = [item for item in published if item.start_at > now]
    closed = [item for item in published if item.end_at < now]
    # A published next-edition campaign can be announced before the current
    # cohort's interviews and bootcamps finish. Keep the most recently closed
    # edition current until the next published campaign actually opens.
    anchor = (
        min(open_now, key=lambda item: (item.end_at, item.start_at)) if open_now else
        max(closed, key=lambda item: (item.end_at, item.start_at)) if closed else
        min(upcoming, key=lambda item: item.start_at) if upcoming else
        max(campaigns, key=lambda item: (item.start_at, item.created_at))
    )

    promotion = (anchor.promotion or "").strip()
    if not promotion:
        # Older campaign records without a promotion label cannot safely be grouped.
        return [anchor]
    return [item for item in campaigns if (item.promotion or "").strip() == promotion]


def current_edition_campaign_ids(now=None):
    return [str(item.id) for item in current_edition_campaigns(now)]


def current_edition_campaign_windows(now=None):
    return [{
        "campaign_id": str(item.id),
        "start_at": item.start_at,
        "end_at": item.end_at,
        "formation": item.formation or "all",
    } for item in current_edition_campaigns(now)]

