"""Direct interview setup and dispatch for a referential."""

from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from html import escape
from random import Random, SystemRandom
import re
import secrets
from urllib.parse import urlsplit, urlunsplit

from bson import ObjectId
from mongoengine import NotUniqueError, Q
from pymongo import UpdateOne

from app.models.candidature import Candidature
from app.models.candidature_campaign import CandidatureCampaign
from app.models.email_job import EmailJob
from app.models.interview import InterviewCampaign, InterviewEvaluation, InterviewSlot
from app.models.user import User
from app.repositories.candidature_filters import candidate_filter
from app.services.email_outbox import EmailOutbox
from app.services.interviews.appointments import appointment_url
from app.services.interviews.candidate_scope import eligible_candidates, workspace_candidate_ids
from app.services.interviews.exceptions import InterviewConflictError, InterviewValidationError
from app.services.interviews.member_roles import role_query
from app.services.interviews.query_service import InterviewQueryService
from app.services.interviews import assignments
from app.services.interviews.scheduling import LEGACY_MINUTES, covering_window, normalize_schedule, plan_times
from app.services.candidatures.current_edition import current_edition_campaign_ids, current_edition_campaigns
from app.services.trainings.catalog import find_training, get_catalog, require_training
from app.utils.admin_roles import FULL_ADMIN_TYPES


INVITATION_KIND = "interview_invitation"
VALIDATOR_SCHEDULE_KIND = "interview_validator_schedule"
LEGACY_CAMPAIGN = "historique"
TEAMS_HOSTS = {"teams.microsoft.com", "teams.live.com", "teams.cloud.microsoft"}
MEET_PATH = re.compile(r"/[a-z]{3}-[a-z]{4}-[a-z]{3}/?", re.IGNORECASE | re.ASCII)


def _meeting_url(value):
    if isinstance(value, str):
        value = value.strip()
    if not isinstance(value, str) or len(value) > 2048 or any(char.isspace() or ord(char) < 32 for char in value):
        raise InterviewValidationError("Lien de réunion invalide.")
    try:
        parts = urlsplit(value)
        host = parts.netloc.lower()
    except ValueError as error:
        raise InterviewValidationError("Lien de réunion invalide.") from error
    if parts.scheme == "https" and host == "meet.google.com" and MEET_PATH.fullmatch(parts.path):
        return urlunsplit(("https", host, parts.path.rstrip("/").lower(), "", ""))
    if parts.scheme != "https" or host not in TEAMS_HOSTS or parts.path in {"", "/"}:
        raise InterviewValidationError("Utilisez un lien de réunion Microsoft Teams ou Google Meet en HTTPS.")
    return urlunsplit(("https", host, parts.path.rstrip("/"), parts.query, ""))


class ReferentialInterviews:
    @staticmethod
    def _sources(code, now, *, include_upcoming_published=False):
        started = Q(start_at__lte=now)
        if include_upcoming_published:
            started |= Q(status="published")
        edition_ids = [item.id for item in current_edition_campaigns(now)]
        if not edition_ids:
            return []
        return list(CandidatureCampaign.objects(
            started, id__in=edition_ids, formation__in=[code, "all"],
            status__in=["published", "archived"],
        ).order_by("-start_at", "-id"))

    @staticmethod
    def _published_source(sources, now):
        published = [source for source in sources if source.status == "published"]
        opened = next((source for source in published if source.start_at <= now <= source.end_at), None)
        started = next((source for source in published if source.start_at <= now), None)
        return opened or started or min(published, key=lambda source: source.start_at, default=None)

    @classmethod
    def _global_source(cls, sources, now):
        global_sources = [source for source in sources if getattr(source, "formation", None) == "all"]
        return cls._published_source(global_sources, now) or next(
            (source for source in global_sources if source.status == "archived"), None,
        )

    def _workspace(self, formation, *, create=False, campaign_id=None, published_default=False, writable=False):
        # An empty identifier (page opened without ?campaign_id=) means the referential's default campaign.
        campaign_id = campaign_id or None
        writable = writable or create
        training = require_training(formation) if writable else find_training(formation)
        if not training:
            raise InterviewValidationError("Référentiel introuvable.")
        code = training["code"]
        now = datetime.utcnow()
        sources = self._sources(code, now, include_upcoming_published=published_default)
        current = self._published_source(sources, now)
        source = None
        if campaign_id == LEGACY_CAMPAIGN:
            workspace = InterviewCampaign.objects(referential_key=code).first()
            if not workspace:
                raise InterviewValidationError("Historique introuvable pour ce référentiel.")
        elif campaign_id is not None:
            source = next((item for item in sources if str(item.id) == campaign_id), None)
            if not source:
                raise InterviewValidationError("Campagne de candidature indisponible pour ce référentiel.")
        else:
            source = self._global_source(sources, now) or current
            current = source

        if campaign_id != LEGACY_CAMPAIGN:
            workspace = self._find_workspace(code, source) if source else None
        if writable:
            if create and not source and campaign_id is None:
                raise InterviewValidationError("Ouvrez d’abord une campagne de candidature pour ce référentiel.")
            if self._read_only(workspace, source, now=now, current=current):
                raise InterviewValidationError("Les entretiens historiques sont conservés en lecture seule.")
        if workspace or not create:
            return workspace, training, source
        key = f"{code}:{source.id}"
        try:
            return InterviewCampaign(
                referential_key=key, candidature_campaign_id=str(source.id),
                formation=code, name=f"{training['title']} · {source.title}", status="active",
                distribution={"revision": 0, "validators": {}},
            ).save(force_insert=True), training, source
        except NotUniqueError:
            workspace = InterviewCampaign.objects(referential_key=key).get()
            if self._read_only(workspace, source, now=now, current=current):
                raise InterviewValidationError("Les entretiens historiques sont conservés en lecture seule.")
            return workspace, training, source

    @staticmethod
    def _find_workspace(code, source):
        key = f"{code}:{source.id}" if source else code
        return InterviewCampaign.objects(referential_key=key).first()

    @staticmethod
    def _read_only(workspace, source, *, now=None, current=None):
        if not source or source.status != "published":
            return True
        now = now or datetime.utcnow()
        if source.start_at > now:
            return True
        if current and current.start_at <= now and source.end_at < current.start_at:
            return True
        if workspace:
            try:
                assignments.assert_writable_workspace(workspace)
            except InterviewValidationError:
                return True
            return workspace.candidature_campaign_id != str(source.id)
        return False

    @staticmethod
    def _campaign_label(source, now):
        lifecycle_status = source.lifecycle_status(now)
        return {"id": str(source.id), "title": source.title, "promotion": source.promotion or "",
                "lifecycle_status": lifecycle_status, "is_open": lifecycle_status == "open"}

    @staticmethod
    def _validators(formation=None, *, include_inactive=False):
        users = User.objects(
            is_admin=True, admin_type__in=["competences", *FULL_ADMIN_TYPES],
            profile_data__admin_scope="interview_member", __raw__=role_query("validator"),
        )
        if not include_inactive:
            users = users.filter(is_active=True)
        if formation:
            users = users.filter(profile_data__interview_formations=formation)
        users = users.only("id", "first_name", "last_name", "email").order_by("first_name", "last_name")
        return {str(user.id): {"id": str(user.id), "name": f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email, "email": user.email} for user in users}

    @staticmethod
    def _eligible(training, campaign_id=None, *, historical_ids=None):
        fields = ("first_name", "last_name", "email", "phone", "gender", "desired_training")
        if campaign_id:
            return eligible_candidates(training, campaign_id, fields=fields)
        if historical_ids is None:
            return []
        query = Candidature.objects(__raw__=candidate_filter({"desired_training": training["code"]}))
        return list(query.filter(id__in=historical_ids).only(
            "status", "date_of_birth", "created_at", *fields,
        ).order_by("created_at", "id"))

    def overview_campaigns(self):
        """Only current-edition candidature campaigns that can drive active interviews."""
        now = datetime.utcnow()
        titles = {training["code"]: training["title"] for training in get_catalog()}
        edition_ids = [item.id for item in current_edition_campaigns(now)]
        return [{
            **self._campaign_label(source, now),
            "formation": source.formation,
            "scope": "Tous les référentiels" if source.formation == "all" else titles.get(source.formation, source.formation),
        } for source in CandidatureCampaign.objects(
            id__in=edition_ids, status__in=["published", "archived"], start_at__lte=now,
        ).order_by("-start_at", "-id")]

    def overview(self, campaign_id=None, *, published_default=False):
        """One row per referential; use the current global campaign by default when available."""
        workspaces = {item.referential_key: item for item in InterviewCampaign.objects(referential_key__ne=None)}
        candidates = []
        now = datetime.utcnow()
        chosen = None
        if campaign_id:
            edition_ids = {str(item.id) for item in current_edition_campaigns(now)}
            chosen = CandidatureCampaign.objects(
                id=campaign_id, status__in=["published", "archived"], start_at__lte=now,
            ).first() if ObjectId.is_valid(campaign_id) and campaign_id in edition_ids else None
            if not chosen:
                raise InterviewValidationError("Campagne de candidature introuvable.")
        for training in get_catalog():
            code = training["code"]
            if chosen and chosen.formation not in (code, "all"):
                continue
            sources = self._sources(code, now, include_upcoming_published=published_default)
            current = self._published_source(sources, now)
            global_source = self._global_source(sources, now) if not chosen else None
            source = chosen or global_source or current
            if chosen:
                effective_current = source if source.formation == "all" else current
            else:
                effective_current = global_source or current
            if not source and published_default:
                continue
            if not source and not published_default:
                source = next(iter(sources), None)
            legacy = workspaces.get(code)
            workspace = workspaces.get(f"{code}:{source.id}") if source else legacy
            if training["status"] == "archived" or (training["status"] != "published" and not workspace):
                continue
            validators = workspace.distribution.get("validators", {}) if workspace else {}
            historical_ids = list(assignments.assignment_map(str(workspace.id))) if workspace else []
            read_only = self._read_only(workspace, source, now=now, current=effective_current)
            candidate_campaign = str(source.id) if source else None
            eligible_ids = {str(item.id) for item in self._eligible(training, candidate_campaign, historical_ids=historical_ids)}
            eligible = len(eligible_ids)
            evaluations = InterviewEvaluation.objects(campaign_id=str(workspace.id)) if workspace else None
            if source and workspace:
                historical_ids = eligible_ids.intersection(historical_ids)
                evaluations = evaluations.filter(candidature_id__in=list(eligible_ids))
            completed = evaluations.filter(interview_progress_status="passe").count() if workspace else 0
            absent = evaluations.filter(interview_progress_status="absent").count() if workspace else 0
            candidates.append({
                "formation": code, "title": training["title"], "eligible": eligible,
                "candidature_campaign": self._campaign_label(source, now) if source else None,
                "validators": len(validators), "assigned": len(historical_ids),
                "completed": completed, "remaining": max(0, eligible - completed - absent),
                "read_only": read_only,
            })
        return candidates

    @staticmethod
    def _save(workspace, revision, config):
        assignments.assert_writable_workspace(workspace)
        if type(revision) is not int or revision != workspace.distribution.get("revision"):
            raise InterviewConflictError("Le référentiel a changé. Actualisez avant de recommencer.")
        config["revision"] = revision + 1
        if not InterviewCampaign.objects(id=workspace.id, distribution__revision=revision).update_one(
            set__distribution=config, set__updated_at=datetime.utcnow(),
        ):
            raise InterviewConflictError("Le référentiel a changé. Actualisez avant de recommencer.")

    def prepare_questions(self, formation, data):
        self._workspace(formation, create=True, campaign_id=data.get("campaign_id"))
        return {"prepared": True}

    def settings(self, formation, data):
        if not isinstance(data, dict):
            raise InterviewValidationError("Paramètres invalides.")
        selected = data.get("validators")
        workspace, training, _ = self._workspace(formation, create=True, campaign_id=data.get("campaign_id"))
        available = self._validators(training["code"])
        if not isinstance(selected, list) or len(selected) > 200 or any(not isinstance(value, str) or value not in available for value in selected):
            raise InterviewValidationError("Sélectionnez des validateurs actifs rattachés à ce référentiel.")
        config = workspace.distribution
        previous = config["validators"]
        assigned = assignments.assignment_map(str(workspace.id))
        assigned_counts = Counter(assigned[cid] for cid in workspace_candidate_ids(workspace, assigned))
        if any(assigned_counts.get(user_id) and user_id not in selected for user_id in previous):
            raise InterviewConflictError("Un validateur qui a déjà des candidats ne peut pas être retiré.")
        released = [
            item["teams_url"] for user_id, item in previous.items()
            if user_id not in selected and item.get("teams_url") and not item.get("personal_link")
        ]
        config = {**config, "links": [*config.get("links", []), *released],
                  "validators": {user_id: previous.get(user_id, {"slot_id": str(ObjectId())}) for user_id in dict.fromkeys(selected)}}
        self._save(workspace, data.get("revision"), config)

    def import_links(self, formation, data):
        links = data.get("links") if isinstance(data, dict) else None
        if not isinstance(links, list) or not 1 <= len(links) <= 200:
            raise InterviewValidationError("Importez entre 1 et 200 liens de réunion.")
        if all(isinstance(link, dict) for link in links):
            return self._import_personal_links(formation, data, links)
        urls = [_meeting_url(link) for link in links]
        if len(set(urls)) != len(urls):
            raise InterviewValidationError("Le fichier contient des liens de réunion en double.")
        workspace, _, _ = self._workspace(formation, create=True, campaign_id=data.get("campaign_id"))
        config = workspace.distribution
        known_links = set(config.get("links", [])) | {item.get("teams_url") for item in config["validators"].values()}
        additional_links = [url for url in urls if url not in known_links]
        self._save(workspace, data.get("revision"), {**config, "links": [*config.get("links", []), *additional_links]})
        return {"imported": len(additional_links)}

    def _import_personal_links(self, formation, data, links):
        training = require_training(formation)
        by_email = {user["email"].casefold(): user_id for user_id, user in self._validators(training["code"]).items()}
        replacements = {}
        for position, link in enumerate(links, start=1):
            email = link.get("email")
            user_id = by_email.get(email.strip().casefold()) if isinstance(email, str) else None
            if user_id is None:
                raise InterviewValidationError(f"Le lien {position} doit correspondre à l’adresse d’un validateur actif du référentiel.")
            if user_id in replacements:
                raise InterviewValidationError("Le fichier contient plusieurs liens pour le même validateur.")
            replacements[user_id] = _meeting_url(link.get("url"))
        if len(set(replacements.values())) != len(replacements):
            raise InterviewValidationError("Le fichier contient des liens de réunion en double.")
        workspace, _, _ = self._workspace(formation, create=True, campaign_id=data.get("campaign_id"))
        self._save_personal_links(workspace, data.get("revision"), replacements)
        return {"assigned": len(replacements)}

    def _save_personal_links(self, workspace, revision, replacements):
        config = workspace.distribution
        if revision != config.get("revision"):
            raise InterviewConflictError("Le référentiel a changé. Actualisez avant de recommencer.")
        validators = config["validators"]
        urls = set(replacements.values())
        if any(user_id not in replacements and item.get("teams_url") in urls for user_id, item in validators.items()):
            raise InterviewValidationError("Ce lien est déjà attribué à un autre validateur.")
        if len(validators.keys() | replacements.keys()) > 200:
            raise InterviewValidationError("Sélectionnez au maximum 200 validateurs par référentiel.")

        updated_validators = dict(validators)
        slot_updates = []
        for user_id, url in replacements.items():
            previous = validators.get(user_id)
            if previous and previous.get("teams_url") != url:
                assigned_ids = assignments.validator_candidates(str(workspace.id), user_id)
                invitations = list(EmailJob.objects(
                    kind=INVITATION_KIND, batch_key=str(workspace.id), candidate_id__in=assigned_ids,
                    status__ne="cancelled",
                ).only("payload").as_pymongo()) if assigned_ids else []
                # In the availability flow, candidate invitations point to their appointment page,
                # which reads the current validator link. A link-only change can therefore take
                # effect without changing appointments or sending candidates another invitation.
                # Keep the guard for legacy invitations that contain the meeting URL directly.
                appointment_pages = bool(config.get("availability_enabled")) and all(
                    (job.get("payload") or {}).get("appointment_link") is True for job in invitations
                )
                if invitations and not appointment_pages:
                    raise InterviewConflictError("Des convocations utilisent déjà l’ancien lien de ce validateur.")
            item = {**(previous or {"slot_id": str(ObjectId())}), "teams_url": url, "personal_link": True}
            updated_validators[user_id] = item
            if previous:
                slot_updates.append(UpdateOne(
                    {"_id": ObjectId(item["slot_id"]), "campaign_id": str(workspace.id)},
                    {"$set": {"teams_url": url}},
                ))

        self._save(workspace, revision, {
            **config, "validators": updated_validators, "links": [link for link in config.get("links", []) if link not in urls],
        })
        if slot_updates:
            InterviewSlot._get_collection().bulk_write(slot_updates, ordered=False)

    def assign_links(self, formation, data):
        workspace, training, _ = self._workspace(formation, campaign_id=data.get("campaign_id"), writable=True)
        if not workspace:
            raise InterviewValidationError("Importez d’abord les liens de réunion.")
        config = workspace.distribution
        urls = list(config.get("links", []))
        available = self._validators(training["code"])
        pending = [item for user_id, item in config["validators"].items() if user_id in available and not item.get("teams_url")]
        if not urls or not pending:
            raise InterviewValidationError("Ajoutez des liens de réunion et sélectionnez les validateurs sans lien.")
        random = SystemRandom()
        random.shuffle(urls)
        random.shuffle(pending)
        for item, url in zip(pending, urls):
            item["teams_url"] = url
        assigned = min(len(pending), len(urls))
        config["links"] = urls[assigned:]
        self._save(workspace, data.get("revision"), config)
        return {"assigned": assigned}

    @staticmethod
    def _busy(user_id, *, exclude=None):
        """Intervals already booked for this validator, across every referential."""
        return assignments.busy(user_id, exclude=exclude)

    def dispatch(self, formation, data):
        """Preview or confirm the distribution of unassigned candidates with individual times."""
        if not isinstance(data, dict):
            raise InterviewValidationError("Répartition invalide.")
        workspace, training, source = self._workspace(formation, campaign_id=data.get("campaign_id"), writable=True)
        if not workspace or not source:
            raise InterviewValidationError("Configurez les validateurs et les liens Teams.")
        config = workspace.distribution
        if data.get("revision") != config.get("revision"):
            raise InterviewConflictError("Le référentiel a changé. Actualisez avant de recommencer.")
        validators = config["validators"]
        flexible = config.get("availability_enabled", False)
        if data.get("require_availability") is True and not flexible:
            raise InterviewValidationError("Enregistrez les disponibilités des validateurs avant la répartition.")
        validator_id = data.get("validator_id")
        if validator_id is not None:
            if not isinstance(validator_id, str) or validator_id not in validators:
                raise InterviewValidationError("Choisissez un validateur sélectionné pour ce référentiel.")
            validators = {validator_id: validators[validator_id]}
        active = self._validators(training["code"])
        if flexible and validator_id is None:
            validators = {user_id: item for user_id, item in validators.items() if user_id in active and item.get("teams_url")}
        if not validators or any(user_id not in active or not item.get("teams_url") for user_id, item in validators.items()):
            raise InterviewValidationError("Chaque validateur doit être actif et disposer d’un lien de réunion.")
        capacity = data.get("per_validator")
        if type(capacity) is not int or not 1 <= capacity <= 5000:
            raise InterviewValidationError("Indiquez entre 1 et 5 000 candidats par validateur.")
        candidates = self._eligible(training, str(source.id))
        already = assignments.assignment_map(str(workspace.id))
        assigned_counts = Counter(already[str(candidate.id)] for candidate in candidates if str(candidate.id) in already)
        if not flexible and any(assigned_counts.get(user_id, 0) > capacity for user_id in validators):
            raise InterviewValidationError("La limite est inférieure à un effectif déjà affecté.")
        now = datetime.utcnow()
        schedule = normalize_schedule(
            data.get("schedule"), default_start_date=now.date().isoformat() if flexible else None,
        )
        preview = data.get("preview") is True
        seed = data.get("seed")
        if seed is None and not preview:
            raise InterviewValidationError("Prévisualisez la répartition avant de la confirmer.")
        if seed is None:
            seed = secrets.token_hex(8)
        elif not isinstance(seed, str) or not re.fullmatch(r"[0-9a-f]{16}", seed):
            raise InterviewValidationError("Aperçu de répartition invalide. Relancez la prévisualisation.")

        pending = [str(candidate.id) for candidate in candidates if str(candidate.id) not in already]
        Random(seed).shuffle(pending)
        existing = {user_id: assigned_counts.get(user_id, 0) for user_id in validators}
        counts = dict(existing)
        free = {user_id: plan_times(
            schedule, self._busy(user_id), min(len(pending), capacity - counts[user_id]), now,
            windows=item.get("availability", []),
        ) for user_id, item in validators.items()} if flexible else {}
        limits = {user_id: existing[user_id] + len(free[user_id]) if flexible else capacity for user_id in validators}
        plan = {user_id: [] for user_id in validators}
        for candidate_id in pending:
            user_id = min((key for key in counts if counts[key] < limits[key]), key=counts.get, default=None)
            if user_id is None:
                break
            plan[user_id].append(candidate_id)
            counts[user_id] += 1
        times = {user_id: free[user_id][:len(ids)] if flexible else plan_times(schedule, self._busy(user_id), len(ids), now)
                 for user_id, ids in plan.items()}
        planned = sum(len(ids) for ids in plan.values())
        signature = sha256(repr((plan, times)).encode()).hexdigest() if flexible else None

        names = {}
        if preview and planned:
            ids = [candidate_id for values in plan.values() for candidate_id in values]
            names = {str(candidate.id): f"{candidate.first_name or ''} {candidate.last_name or ''}".strip() or candidate.email
                     for candidate in Candidature.objects(id__in=ids).only("first_name", "last_name", "email")}
        known = self._validators(include_inactive=True)
        result = {
            "seed": seed, "plan": signature, "schedule": schedule, "new_assignments": planned, "unassigned": len(pending) - planned,
            "validators": [{
                "id": user_id, "name": known.get(user_id, {}).get("name", "Compte indisponible"),
                "existing": existing[user_id], "new": len(ids),
                "first": times[user_id][0].isoformat(timespec="minutes") if ids else None,
                "last": times[user_id][-1].isoformat(timespec="minutes") if ids else None,
                **({"candidates": [{"name": names.get(candidate_id, ""), "at": at.isoformat(timespec="minutes")}
                                   for candidate_id, at in zip(ids, times[user_id])]} if preview else {}),
            } for user_id, ids in plan.items()],
        }
        if preview:
            return {**result, "preview": True}
        if flexible and signature != data.get("plan"):
            raise InterviewConflictError("Les créneaux ont changé. Prévisualisez de nouveau la répartition.")

        first_times = [values[0] for values in times.values() if values]
        if first_times and not config.get("starts_at"):
            config["starts_at"] = min(first_times).isoformat(timespec="minutes")
        config["schedule"] = schedule
        if validator_id is None:
            config["per_validator"] = capacity
        if flexible and data.get("_planning_admin_id"):
            config["planning_admin_id"] = data["_planning_admin_id"]
        # The revision check serializes concurrent dispatches before any candidate is written.
        self._save(workspace, data.get("revision"), config)
        for user_id, ids in plan.items():
            entries = [(candidate_id, at, schedule["duration"]) for candidate_id, at in zip(ids, times[user_id])]
            if flexible and ids:
                reconvened = InterviewEvaluation.objects(
                    campaign_id=str(workspace.id), validator_id=None, candidature_id__in=ids, appointment_update__notify=True,
                ).distinct("candidature_id")
                assignments.assign(workspace, user_id, validators[user_id], entries, reconvened=set(reconvened))
            elif ids or not flexible:
                assignments.assign(workspace, user_id, validators[user_id], entries)
        if flexible:
            InterviewInvitationOutbox().flush_changes(str(workspace.id))
        return {**result, "preview": False}

    def set_link(self, formation, data):
        """Associate a meeting link with a selected validator."""
        if not isinstance(data, dict):
            raise InterviewValidationError("Lien de réunion invalide.")
        workspace, _, _ = self._workspace(formation, campaign_id=data.get("campaign_id"), writable=True)
        if not workspace:
            raise InterviewValidationError("Configurez d’abord les validateurs du référentiel.")
        user_id = data.get("validator_id")
        if not isinstance(user_id, str) or user_id not in workspace.distribution["validators"]:
            raise InterviewValidationError("Ce validateur ne fait pas partie de la campagne.")
        url = _meeting_url(data.get("teams_url"))
        self._save_personal_links(workspace, data.get("revision"), {user_id: url})
        return {"validator_id": user_id, "teams_url": url}

    def notify_validators(self, formation, data):
        """Queue one planning e-mail per validator; an unchanged planning is not sent twice."""
        if not isinstance(data, dict) or data.get("confirmed") is not True:
            raise InterviewValidationError("Confirmez l’envoi des plannings.")
        workspace, training, _ = self._workspace(formation, campaign_id=data.get("campaign_id"), writable=True)
        if not workspace:
            raise InterviewValidationError("Aucune répartition pour ce référentiel.")
        outbox = ValidatorScheduleOutbox()
        if not outbox.transport.is_configured:
            raise InterviewValidationError("Le service d’envoi des e-mails n’est pas configuré.")
        return outbox.enqueue(workspace, training["title"])

    def reassign(self, formation, data):
        """Manually move one candidate to a validator (or back to unassigned).

        A candidate already invited can still be moved while the interview has not started, if the admin
        confirms it (reconvene=true): the previous invitation is cancelled if not delivered yet and a new one,
        flagged as an update, is queued with the new time and the new validator's Teams link.
        """
        if not isinstance(data, dict):
            raise InterviewValidationError("Affectation invalide.")
        workspace, training, source = self._workspace(formation, campaign_id=data.get("campaign_id"), writable=True)
        if not workspace or not source:
            raise InterviewValidationError("Configurez d’abord les validateurs du référentiel.")
        config = workspace.distribution
        if data.get("revision") != config.get("revision"):
            raise InterviewConflictError("Le référentiel a changé. Actualisez avant de recommencer.")
        candidate_id = data.get("candidate_id")
        if not isinstance(candidate_id, str) or not eligible_candidates(training, str(source.id), [candidate_id]):
            raise InterviewValidationError("Ce candidat n’est pas éligible dans cette campagne.")
        workspace_id = str(workspace.id)
        invited = EmailJob.objects(kind=INVITATION_KIND, batch_key=workspace_id, candidate_id=candidate_id,
                                   status__ne="cancelled").first() is not None
        if invited and data.get("validator_id") is None:
            raise InterviewConflictError("Ce candidat est déjà convoqué : déplacez-le vers un autre horaire ou excluez-le du processus.")
        if invited and data.get("reconvene") is not True:
            raise InterviewConflictError("Ce candidat est déjà convoqué : confirmez l’envoi d’une nouvelle convocation pour le déplacer.")
        evaluation = InterviewEvaluation.objects(campaign_id=workspace_id, candidature_id=candidate_id).first()
        if evaluation and evaluation.questionnaire.get("status"):
            raise InterviewConflictError("L’entretien de ce candidat a déjà commencé.")

        validators = config["validators"]
        target_id = data.get("validator_id")
        if target_id is not None:
            active = self._validators(training["code"])
            target = validators.get(target_id) if isinstance(target_id, str) else None
            if not target or target_id not in active or not target.get("teams_url"):
                raise InterviewValidationError("Choisissez un validateur actif de la campagne, avec un lien de réunion.")
            schedule = config.get("schedule")
            duration = schedule["duration"] if schedule else data.get("duration")
            if type(duration) is not int or not 5 <= duration <= 180:
                raise InterviewValidationError("Indiquez une durée d’entretien entre 5 et 180 minutes.")
            busy = self._busy(target_id, exclude=(workspace_id, candidate_id))
            now = datetime.utcnow()
            windows = target.get("availability", []) if config.get("availability_enabled") else None
            requested = data.get("at")
            if requested:
                try:
                    at = datetime.strptime(requested, "%Y-%m-%dT%H:%M")
                except (TypeError, ValueError) as error:
                    raise InterviewValidationError("Horaire invalide.") from error
                if at < now:
                    raise InterviewValidationError("Choisissez un horaire à venir.")
                stop = at + timedelta(minutes=duration)
                if windows is not None and not covering_window(windows, at, duration):
                    raise InterviewValidationError("Choisissez un horaire dans une disponibilité confirmée du validateur.")
                if any(start < stop and at < end for start, end in busy):
                    raise InterviewConflictError("Ce validateur a déjà un entretien sur ce créneau.")
            elif schedule:
                times = plan_times(schedule, busy, 1, now, windows=windows)
                if not times:
                    raise InterviewValidationError("Ce validateur n’a plus de créneau libre dans ses disponibilités.")
                at = times[0]
            else:
                raise InterviewValidationError("Indiquez l’horaire de l’entretien.")

        if target_id is not None and not config.get("starts_at"):
            config["starts_at"] = at.isoformat(timespec="minutes")
        if target_id is not None and config.get("availability_enabled") and data.get("_planning_admin_id"):
            config["planning_admin_id"] = data["_planning_admin_id"]
        self._save(workspace, data.get("revision"), config)

        if target_id is None:
            if evaluation:
                evaluation.delete()
        else:
            if invited and config.get("availability_enabled"):
                assignments.assign(workspace, target_id, target, [(candidate_id, at, duration)], reconvened={candidate_id})
                InterviewInvitationOutbox().flush_changes(workspace_id)
            else:
                assignments.assign(workspace, target_id, target, [(candidate_id, at, duration)])
            if invited and not config.get("availability_enabled"):
                InterviewInvitationOutbox().reconvene(workspace, training["title"], candidate_id, target, at, duration)
        return {
            "candidate_id": candidate_id, "validator_id": target_id, "reconvened": invited,
            "at": at.isoformat(timespec="minutes") if target_id is not None else None,
        }

    def get(self, formation, search="", page=1, *, group=None, groups_only=False, campaign_id=None):
        workspace, training, source = self._workspace(formation, campaign_id=campaign_id, published_default=True)
        now = datetime.utcnow()
        sources = self._sources(training["code"], now, include_upcoming_published=True)
        read_only = self._read_only(workspace, source, now=now, current=self._published_source(sources, now))
        config = workspace.distribution if workspace else {"revision": 0, "validators": {}}
        available = self._validators(training["code"])
        validators = config["validators"]
        known_validators = self._validators(include_inactive=True) if validators.keys() - available.keys() else available
        workspace_key = str(workspace.id) if workspace else ""
        assigned_to = assignments.assignment_map(workspace_key)
        candidate_campaign = str(source.id) if source else None
        candidates = self._eligible(training, candidate_campaign, historical_ids=list(assigned_to))
        eligible_count = len(candidates)
        eligible_ids = {str(candidate.id) for candidate in candidates}
        if source:
            assigned_to = {cid: user for cid, user in assigned_to.items() if cid in eligible_ids}
        assigned_counts = Counter(assigned_to.values())
        search_term = search.casefold()
        if search_term:
            candidates = [candidate for candidate in candidates if search_term in
                          f"{candidate.first_name} {candidate.last_name} {candidate.email} {candidate.phone}".casefold()]

        unassigned = "unassigned"
        candidate_groups = []
        if group is None:
            group_counts = dict.fromkeys(validators, 0)
            for candidate in candidates:
                key = assigned_to.get(str(candidate.id), unassigned)
                group_counts[key] = group_counts.get(key, 0) + 1
            for key, count in group_counts.items():
                if search_term and not count:
                    continue
                name = "Sans validateur" if key == unassigned else known_validators.get(key, {}).get("name", "Compte indisponible")
                candidate_groups.append({"id": key, "name": name, "count": count})
        else:
            candidates = [candidate for candidate in candidates if assigned_to.get(str(candidate.id), unassigned) == group]

        page_size = 25
        total = len(candidates)
        if group is not None:
            page = min(page, max(1, (total + page_size - 1) // page_size))
        candidates = [] if groups_only else candidates[(page - 1) * page_size:page * page_size]
        ids = [str(candidate.id) for candidate in candidates]
        details = {str(candidate.id): InterviewQueryService.candidate_details(candidate)
                   for candidate in Candidature.objects(id__in=ids).only(
                       "education_level", "speciality", "current_structure", "region_of_residence",
                       "training_site_name", "computer_skills", "available_for_10_months",
                   )} if ids else {}
        workspace_id = str(workspace.id) if workspace else ""
        evaluations = {item.candidature_id: item for item in InterviewEvaluation.objects(campaign_id=workspace_id, candidature_id__in=ids).only(
            "id", "candidature_id", "questionnaire", "interview_progress_status", "final_status", "scheduled_at", "appointment_update",
        )} if workspace and ids else {}
        legacy = assignments.legacy_entries(workspace) if workspace else {}
        jobs = EmailJob.objects(kind=INVITATION_KIND, batch_key=workspace_id) if workspace else None
        if workspace and source:
            jobs = jobs.filter(candidate_id__in=list(eligible_ids))
        # A moved candidate has several invitations: the most recent one gives the current status.
        emails = {job.candidate_id: job.status for job in jobs.filter(candidate_id__in=ids, status__ne="cancelled").order_by("created_at").only(
            "candidate_id", "status",
        )} if workspace and ids else {}
        records = []
        for candidate in candidates:
            candidate_id = str(candidate.id)
            validator_id = assigned_to.get(candidate_id)
            item = evaluations.get(candidate_id)
            scheduled_at = item.scheduled_at if item and item.scheduled_at else legacy.get(candidate_id, {}).get("scheduled_at")
            records.append({
                "id": candidate_id, "candidate_snapshot": {
                    **InterviewQueryService.build_candidate_snapshot(candidate), **details.get(candidate_id, {}),
                },
                "evaluation_id": str(item.id) if item else None, "final_status": item.final_status if item else None,
                "score": (item.questionnaire.get("scores") or {}).get("global") if item else None,
                "status": self._record_status(item, validator_id, emails.get(candidate_id)),
                "scheduled_at": scheduled_at.isoformat(timespec="minutes") if validator_id and scheduled_at else None,
                "validator": known_validators.get(validator_id, {}).get("name", "Compte indisponible") if validator_id else None,
                "email_status": emails.get(candidate_id),
            })
        candidate_page = {"candidates": records, "total": total, "page": page}
        if group is not None:
            return {**candidate_page, "page_size": page_size, "read_only": read_only}

        campaign_options = [self._campaign_label(item, now) for item in sources]
        selected_campaign = self._campaign_label(source, now) if source else None
        legacy = workspace if workspace and not source else InterviewCampaign.objects(referential_key=training["code"]).first()
        if legacy:
            historical = {"id": LEGACY_CAMPAIGN, "title": "Historique des entretiens", "promotion": "", "is_open": False}
            campaign_options.append(historical)
            if not source and workspace:
                selected_campaign = historical
        unsent = (eligible_ids & assigned_to.keys()) - set(jobs.distinct("candidate_id")) if workspace else set()
        awaiting_availability = 0
        if config.get("availability_enabled") and unsent:
            confirmed = InterviewEvaluation.objects(campaign_id=workspace_id, candidature_id__in=list(unsent)).only(
                "validator_id", "scheduled_at", "scheduled_minutes",
            )
            awaiting_availability = len(unsent) - sum(
                row.validator_id in available and bool(validators[row.validator_id].get("teams_url"))
                and covering_window(validators[row.validator_id].get("availability", []), row.scheduled_at, row.scheduled_minutes) is not None
                for row in confirmed if row.validator_id in validators
            )
        return {
            "workspace_id": workspace_id, "revision": config["revision"], "eligible": eligible_count,
            "available_links": len(config.get("links", [])),
            "assigned": len(assigned_to), "eligible_assigned": len(eligible_ids & assigned_to.keys()),
            "remaining_to_notify": len(unsent) - awaiting_availability,
            "awaiting_availability": awaiting_availability,
            "starts_at": config.get("starts_at"), "per_validator": config.get("per_validator"),
            "schedule": config.get("schedule"),
            "availability_enabled": config.get("availability_enabled", False),
            "available_validators": list(available.values()),
            "notifications": InterviewInvitationOutbox.summarize(jobs) if workspace else {},
            "validator_notifications": ValidatorScheduleOutbox.summarize(
                EmailJob.objects(kind=VALIDATOR_SCHEDULE_KIND, batch_key=workspace_id),
            ) if workspace else {},
            "validators": [{**known_validators.get(user_id, {"id": user_id, "name": "Compte indisponible"}),
                            "active": user_id in available, "teams_url": item.get("teams_url"), "assigned": assigned_counts.get(user_id, 0)}
                           for user_id, item in validators.items()],
            "candidate_groups": candidate_groups, "candidature_campaign": selected_campaign,
            "candidature_campaigns": campaign_options, **candidate_page,
            "read_only": read_only,
        }

    @staticmethod
    def _record_status(evaluation, validator_id, email_status):
        questionnaire = evaluation.questionnaire or {} if evaluation else {}
        status = questionnaire.get("status")
        if (
            status == "draft"
            and not questionnaire.get("last_saved_at")
            and not questionnaire.get("answers")
            and not questionnaire.get("scores")
            and not questionnaire.get("comment")
        ):
            return "convened" if email_status == "sent" else "planned"
        if status:
            return status
        if not validator_id:
            return "postponed" if evaluation and evaluation.appointment_update.get("id") else "unassigned"
        return "convened" if email_status == "sent" else "assigned"

    def notify(self, formation, data):
        if not isinstance(data, dict):
            raise InterviewValidationError("Confirmez l’envoi des convocations.")
        workspace, training, _ = self._workspace(formation, campaign_id=data.get("campaign_id"), writable=True)
        if not workspace or data.get("confirmed") is not True:
            raise InterviewValidationError("Confirmez l’envoi des convocations.")
        if data.get("revision") != workspace.distribution["revision"]:
            raise InterviewConflictError("Les affectations ont changé. Actualisez avant d’envoyer.")
        if data.get("require_availability") is True and not workspace.distribution.get("availability_enabled"):
            raise InterviewValidationError("Confirmez les disponibilités avant d’envoyer les convocations.")
        outbox = InterviewInvitationOutbox()
        if not outbox.transport.is_configured:
            raise InterviewValidationError("Le service d’envoi des e-mails n’est pas configuré.")
        return outbox.enqueue(workspace, training["title"], retry=data.get("retry") is True)


class InterviewInvitationOutbox(EmailOutbox):
    def enqueue(self, workspace, title, *, retry=False):
        config = workspace.distribution
        workspace_id = str(workspace.id)
        jobs = EmailJob.objects(kind=INVITATION_KIND, batch_key=workspace_id)
        if retry:
            failed_ids = jobs.filter(status="failed").distinct("candidate_id")
            eligible = workspace_candidate_ids(workspace, failed_ids)
            self.requeue(jobs.filter(candidate_id__in=list(eligible)))
            return self.summarize(jobs)
        evaluations = InterviewEvaluation.objects(campaign_id=workspace_id, validator_id__ne=None)
        eligible = workspace_candidate_ids(workspace, evaluations.distinct("candidature_id"))
        jobs = jobs.filter(candidate_id__in=list(eligible))
        now = self.now()
        active = {str(user_id) for user_id in User.objects(is_active=True, id__in=list(config["validators"])).distinct("id")} if config.get("availability_enabled") else None
        existing = set(jobs.distinct("candidate_id"))
        pending = [row for row in evaluations.filter(candidature_id__in=list(eligible)).only(
            "candidature_id", "validator_id", "scheduled_at", "scheduled_minutes",
        ).as_pymongo() if row["candidature_id"] not in existing and row.get("scheduled_at")]
        for offset in range(0, len(pending), 500):
            chunk = {row["candidature_id"]: row for row in pending[offset:offset + 500]}
            operations = []
            for candidate in Candidature.objects(id__in=list(chunk), status__ne="rejected").only("id", "email"):
                row = chunk[str(candidate.id)]
                item = config["validators"].get(row["validator_id"]) or {}
                if not item.get("teams_url") or (active is not None and (
                    row["validator_id"] not in active or not covering_window(
                        item.get("availability", []), row["scheduled_at"], row.get("scheduled_minutes"),
                    )
                )):
                    continue
                key = sha256(f"interview:{workspace_id}:{candidate.id}".encode()).hexdigest()
                operations.append(UpdateOne({"dedup_key": key}, {"$setOnInsert": {
                    "dedup_key": key, "batch_key": workspace_id, "kind": INVITATION_KIND,
                    "candidate_id": str(candidate.id), "status": "pending", "attempts": 0,
                    "created_at": now, "next_attempt_at": now,
                    "payload": {"email": candidate.email, "teams_url": item["teams_url"],
                                "appointment_link": bool(config.get("availability_enabled")),
                                "validator_id": row["validator_id"],
                                "starts_at": row["scheduled_at"].isoformat(timespec="minutes"),
                                "minutes": row.get("scheduled_minutes") or LEGACY_MINUTES, "formation": title},
                }}, upsert=True))
            if operations:
                self._insert_jobs(EmailJob._get_collection(), operations)
        return self.summarize(jobs)

    def reconvene(self, workspace, title, candidate_id, item, at, minutes):
        """Cancel undelivered invitations of a moved candidate and queue a new one marked as an update."""
        workspace_id = str(workspace.id)
        EmailJob.objects(kind=INVITATION_KIND, batch_key=workspace_id, candidate_id=candidate_id,
                         status__in=["pending", "failed"]).update(set__status="cancelled", unset__payload=1)
        candidate = Candidature.objects(id=candidate_id).only("email").first()
        if not candidate:
            return
        starts_at = at.isoformat(timespec="minutes")
        key = sha256(f"interview:{workspace_id}:{candidate_id}:{starts_at}:{item['teams_url']}".encode()).hexdigest()
        now = self.now()
        EmailJob._get_collection().update_one({"dedup_key": key}, {"$setOnInsert": {
            "dedup_key": key, "batch_key": workspace_id, "kind": INVITATION_KIND, "candidate_id": candidate_id,
            "status": "pending", "attempts": 0, "created_at": now, "next_attempt_at": now,
            "payload": {"email": candidate.email, "teams_url": item["teams_url"], "starts_at": starts_at,
                        "minutes": minutes, "formation": title, "updated": True},
        }}, upsert=True)

    def flush_changes(self, workspace_id=None):
        """Stage notices from committed appointments, including recovery after an interrupted request."""
        query = InterviewEvaluation.objects(appointment_update__pending=True)
        if workspace_id:
            query = query.filter(campaign_id=workspace_id)
        rows = list(query.only("id", "campaign_id", "candidature_id", "appointment_update").limit(500))
        if not rows:
            return
        candidates = {str(candidate.id): candidate.email for candidate in Candidature.objects(
            id__in=[row.candidature_id for row in rows],
        ).only("id", "email")}
        workspaces = {str(workspace.id): workspace.name for workspace in InterviewCampaign.objects(
            id__in=list({row.campaign_id for row in rows}),
        ).only("id", "name")}
        now = self.now()
        operations = []
        for row in rows:
            version = row.appointment_update["id"]
            if row.candidature_id not in candidates or row.campaign_id not in workspaces:
                continue
            key = sha256(f"interview-change:{row.id}:{version}".encode()).hexdigest()
            operations.append(UpdateOne({"dedup_key": key}, {"$setOnInsert": {
                "dedup_key": key, "batch_key": row.campaign_id, "kind": INVITATION_KIND,
                "candidate_id": row.candidature_id, "status": "pending", "attempts": 0,
                "created_at": now, "next_attempt_at": now,
                "payload": {"email": candidates[row.candidature_id], "change_id": version,
                            "formation": workspaces[row.campaign_id], "appointment_link": True, "updated": True},
            }}, upsert=True))
        if operations:
            self._insert_jobs(EmailJob._get_collection(), operations)
        InterviewEvaluation._get_collection().bulk_write([
            UpdateOne({"_id": row.id, "appointment_update.id": row.appointment_update["id"]},
                      {"$set": {"appointment_update.pending": False}}) for row in rows
        ], ordered=False)

    @staticmethod
    def prepare(job, _now):
        workspace = InterviewCampaign.objects(id=job.batch_key).only("formation", "candidature_campaign_id", "distribution").first()
        if not workspace or workspace.candidature_campaign_id not in current_edition_campaign_ids():
            return None
        candidates = eligible_candidates(find_training(workspace.formation), workspace.candidature_campaign_id,
                                         [job.candidate_id], fields=("first_name", "last_name", "email"))
        if not candidates or candidates[0].email != job.payload.get("email"):
            return None
        candidate = candidates[0]
        evaluation = InterviewEvaluation.objects(campaign_id=job.batch_key, candidature_id=job.candidate_id).only(
            "scheduled_at", "scheduled_minutes", "validator_id", "appointment_update",
        ).first()
        if not evaluation:
            return None
        name = escape(f"{candidate.first_name} {candidate.last_name}")
        change_id = job.payload.get("change_id")
        config = getattr(workspace, "distribution", None) or {}
        validator_id = getattr(evaluation, "validator_id", None)
        item = config.get("validators", {}).get(validator_id, {})
        at = evaluation.scheduled_at
        if change_id:
            if evaluation.appointment_update.get("id") != change_id:
                return None
            if not at or not validator_id:
                url = escape(appointment_url(evaluation.id, candidate.email), quote=True)
                return [candidate.email], "Report de votre entretien – Orange Digital Center", (
                    f"<p>Bonjour {name},</p><p>Votre entretien doit être reprogrammé. L’ancien rendez-vous est annulé.</p>"
                    f'<p><a href="{url}">Consulter votre rendez-vous</a></p><p>Orange Digital Center Sénégal</p>'
                )
        elif (not at or at.isoformat(timespec="minutes") != job.payload.get("starts_at")
              or (job.payload.get("validator_id") and validator_id != job.payload["validator_id"])
              or (item and item.get("teams_url") != job.payload.get("teams_url"))):
            return None
        minutes = int(getattr(evaluation, "scheduled_minutes", None) or job.payload.get("minutes") or LEGACY_MINUTES)
        if config.get("availability_enabled") and not covering_window(item.get("availability", []), at, minutes):
            return None

        if job.payload.get("appointment_link"):
            meeting_url = escape(appointment_url(evaluation.id, candidate.email), quote=True)
            link_label = "Consulter votre rendez-vous"
        else:
            meeting_url = escape(_meeting_url(job.payload["teams_url"]), quote=True)
            link_label = "Rejoindre l’entretien"
        date = at.strftime("%d/%m/%Y à %Hh%M")
        formation = escape(job.payload["formation"])
        updated = bool(job.payload.get("updated"))
        intro = (f"<p>Votre convocation a été modifiée : votre entretien pour le référentiel {formation} est désormais prévu le {date}, "
                 "heure de Dakar. Merci de ne plus tenir compte de la convocation précédente.</p>") if updated else \
            f"<p>Votre entretien pour le référentiel {formation} est prévu le {date}, heure de Dakar.</p>"
        html = (f"<p>Bonjour {name},</p>{intro}"
                f"<p>Durée prévue : {minutes} minutes.</p>"
                f'<p><a href="{meeting_url}">{link_label}</a></p>'
                "<p>Connectez-vous quelques minutes avant l’heure indiquée et patientez dans la salle d’attente : votre validateur vous admettra à votre tour. "
                "Prévoyez une connexion stable, un micro et une pièce calme.</p>"
                "<p>Orange Digital Center Sénégal</p>")
        subject = "Modification de votre convocation à un entretien – Orange Digital Center" if updated else \
            "Convocation à un entretien – Orange Digital Center"
        return [candidate.email], subject, html

    @staticmethod
    def on_accepted(_job, _now):
        pass


class ValidatorScheduleOutbox(EmailOutbox):
    """Send the meeting link and candidate schedule to each validator."""

    @staticmethod
    def _planning(workspace, user_id, eligible=None):
        rows = assignments.validator_rows(str(workspace.id), user_id)
        if eligible is None:
            eligible = workspace_candidate_ids(workspace, [candidate_id for _, candidate_id, _ in rows])
        return [(at.isoformat(timespec="minutes") if at else "", candidate_id, minutes)
                for at, candidate_id, minutes in rows if candidate_id in eligible]

    def enqueue(self, workspace, title):
        config = workspace.distribution
        workspace_id = str(workspace.id)
        users = {str(user.id): user for user in User.objects(id__in=list(config["validators"]), is_active=True).only("email")}
        now = self.now()
        operations, unchanged = [], 0
        eligible = workspace_candidate_ids(workspace, assignments.assignment_map(workspace_id))
        for user_id, item in config["validators"].items():
            user = users.get(user_id)
            planning = self._planning(workspace, user_id, eligible)
            if not user or not planning or not item.get("teams_url"):
                continue
            signature = sha256(repr((item["teams_url"], [row[:2] for row in planning])).encode()).hexdigest()
            key = sha256(f"validator-schedule:{workspace_id}:{user_id}:{signature}".encode()).hexdigest()
            if EmailJob.objects(dedup_key=key).first():
                unchanged += 1
                continue
            operations.append(UpdateOne({"dedup_key": key}, {"$setOnInsert": {
                "dedup_key": key, "batch_key": workspace_id, "kind": VALIDATOR_SCHEDULE_KIND,
                "candidate_id": user_id, "status": "pending", "attempts": 0, "created_at": now, "next_attempt_at": now,
                "payload": {"email": user.email, "formation": title},
            }}, upsert=True))
        if operations:
            self._insert_jobs(EmailJob._get_collection(), operations)
        return {**self.summarize(EmailJob.objects(kind=VALIDATOR_SCHEDULE_KIND, batch_key=workspace_id)),
                "queued_now": len(operations), "unchanged": unchanged}

    @staticmethod
    def prepare(job, _now):
        user = User.objects(id=job.candidate_id, is_active=True).only("first_name", "last_name", "email").first()
        workspace = InterviewCampaign.objects(id=job.batch_key).only("distribution", "formation", "candidature_campaign_id").first()
        if not workspace or workspace.candidature_campaign_id not in current_edition_campaign_ids():
            return None
        item = workspace.distribution["validators"].get(job.candidate_id)
        planning = ValidatorScheduleOutbox._planning(workspace, job.candidate_id) if item else []
        if not user or not item or user.email != job.payload.get("email") or not planning:
            return None
        names = {str(candidate.id): f"{candidate.first_name} {candidate.last_name}"
                 for candidate in Candidature.objects(id__in=[row[1] for row in planning]).only("first_name", "last_name")}
        rows = []
        for at, candidate_id, minutes in planning:
            when = datetime.fromisoformat(at).strftime("%d/%m/%Y %Hh%M") if at else "À planifier"
            rows.append(f"<tr><td style=\"padding:4px 12px 4px 0\">{escape(when)}</td>"
                        f"<td style=\"padding:4px 12px 4px 0\">{escape(names.get(candidate_id, 'Candidat'))}</td>"
                        f"<td style=\"padding:4px 0\">{minutes or ''} min</td></tr>")
        name = escape(f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email)
        meeting_url = escape(_meeting_url(item["teams_url"]), quote=True)
        formation = escape(job.payload["formation"])
        html = (f"<p>Bonjour {name},</p>"
                f"<p>Voici votre planning d’entretiens pour le référentiel {formation} ({len(rows)} candidat(s)), heure de Dakar.</p>"
                f'<p><a href="{meeting_url}">Rejoindre votre réunion</a> : le même lien sert pour tous vos candidats, '
                "admettez-les depuis la salle d’attente à leur tour.</p>"
                "<table style=\"border-collapse:collapse\"><thead><tr><th align=\"left\">Horaire</th><th align=\"left\">Candidat</th>"
                f"<th align=\"left\">Durée</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
                "<p>Les fiches d’évaluation sont disponibles dans l’espace « Mes entretiens » de la plateforme ODC Admin.</p>"
                "<p>Orange Digital Center Sénégal</p>")
        return [user.email], f"Votre planning d’entretiens – {job.payload['formation']}", html

    @staticmethod
    def on_accepted(_job, _now):
        pass
