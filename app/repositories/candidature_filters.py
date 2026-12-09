"""Literal, accent-insensitive filters shared by candidate pages and exports."""

from app.services.tests.formation_catalog import formation_aliases
from app.utils.candidate_eligibility import age_eligibility_filter
from app.utils.search import literal_pattern, text_search_filter
import re


SEARCH_FIELDS = ("first_name", "last_name", "email", "phone", "nationality", "pays", "country")
GENDERS = {
    "female": ("female", "femme", "f", "feminin"),
    "male": ("male", "homme", "h", "m", "masculin"),
}


def candidate_filter(filters, *, edition_campaign_ids=None, edition_campaign_windows=None):
    clauses = []
    eligibility = age_eligibility_filter(filters.get("eligibility"))
    if eligibility:
        clauses.append(eligibility)
    site = filters.get("training_site")
    if site and site != "all":
        if not isinstance(site, str) or len(site) > 80 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", site):
            raise ValueError("Site de formation invalide")
        clauses.append({"training_site": site})
    formation = filters.get("desired_training")
    if formation and formation != "all":
        aliases = formation_aliases(formation)
        clauses.append({"desired_training": {"$in": list(dict.fromkeys(
            variant for alias in aliases for variant in (alias, alias.lower())
        ))}})
    status = filters.get("status")
    if status and status != "all":
        if status == "pending":
            clauses.append({"status": {"$in": ["pending", "", None]}})
        elif status in {"interview", "interviewed"}:
            clauses.append({"status": {"$in": ["interview", "interviewed"]}})
        elif status in {"accepted", "rejected"}:
            clauses.append({"status": status})
        else:
            raise ValueError("Statut de candidature invalide")
    campaign = filters.get("campaign")
    if campaign == "edition":
        campaign_ids = list(edition_campaign_ids or [])
        linked = {"candidature_campaign_id": {"$in": campaign_ids or ["__no_current_edition__"]}}
        windows = [
            {"created_at": {"$gte": item["start_at"], "$lte": item["end_at"]}}
            for item in (edition_campaign_windows or [])
            if item.get("start_at") and item.get("end_at")
        ]
        if windows:
            unlinked = {"$or": [
                {"candidature_campaign_id": {"$exists": False}},
                {"candidature_campaign_id": {"$in": [None, ""]}},
            ]}
            clauses.append({"$or": [linked, {"$and": [unlinked, {"$or": windows}]}]})
        else:
            clauses.append(linked)
    elif campaign and campaign != "all":
        if campaign == "none":
            # Applications received before campaigns were recorded on each candidature.
            clauses.append({"$or": [{"candidature_campaign_id": {"$exists": False}}, {"candidature_campaign_id": {"$in": [None, ""]}}]})
        elif isinstance(campaign, str) and re.fullmatch(r"[0-9a-f]{24}", campaign):
            clauses.append({"candidature_campaign_id": campaign})
        else:
            raise ValueError("Campagne invalide")
    gender = filters.get("gender")
    if gender and gender != "all":
        if gender not in GENDERS:
            raise ValueError("Genre invalide")
        pattern = "^\\s*(?:" + "|".join(literal_pattern(value) for value in GENDERS[gender]) + ")\\s*$"
        clauses.append({"gender": {"$regex": pattern, "$options": "i"}})

    search = text_search_filter(filters.get("search"), SEARCH_FIELDS, ("phone",))
    if search:
        clauses.append(search)
    return {"$and": clauses} if clauses else {}
