"""Use cases for public and administrative candidatures."""

from datetime import date, datetime, timezone
import logging
import os

from mongoengine.errors import NotUniqueError, ValidationError

from app.repositories.candidature_repository import CandidatureRepository
from app.services.candidatures.campaign_service import (
    CandidatureCampaignService,
    CandidatureCampaignServiceError,
)
from app.utils.request_guards import (
    candidature_identity_fingerprint,
    normalize_candidate_name,
    normalize_email,
    normalize_phone,
)
from app.services.trainings.catalog import require_training
from app.services.trainings.age_rules import midnight, parse_age_rule, rule_bounds
from app.services.trainings.schema import TrainingCatalogError
from app.services.tests.formation_catalog import formation_values
from app.services.candidatures.residence import canonical_residence, site_country_code
from app.services.trainings.sites import require_site
from app.services.candidatures.identity import identity_values, typed_identity_number

logger = logging.getLogger(__name__)


class CandidatureServiceError(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


class CandidatureService:
    REQUIRED_FIELDS = (
        "first_name",
        "last_name",
        "email",
        "phone",
        "date_of_birth",
        "place_of_birth",
        "gender",
        "cni_or_passport_number",
        "nationality",
        "region_of_residence",
        "computer_skills",
        "available_for_10_months",
        "desired_training",
        "training_site",
        "accept_conditions",
    )
    BOOLEAN_FIELDS = {
        "computer_skills",
        "available_for_10_months",
        "accept_conditions",
    }
    UPDATE_FIELDS = (
        "status",
        "admin_notes",
        "interview_date",
        "score",
        "first_name",
        "last_name",
        "phone",
        "email",
        "desired_training",
        "region_of_residence",
    )


    def __init__(self, repository=None, now=None, campaign_service=None):
        self.repository = repository or CandidatureRepository()
        self.now = now or datetime.utcnow
        self.campaign_service = campaign_service or CandidatureCampaignService()

    def submit(self, data):
        now = self.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now = now.astimezone(timezone.utc)
        birth_date = self._validate_submission(data, today=now.date())
        try:
            identity_type, identity_number = identity_values(data)
        except ValueError as error:
            raise CandidatureServiceError(str(error)) from error
        training, campaign_id = self._assert_submission_open(data.get("desired_training"))
        self._assert_age_eligible(training, birth_date, now.date())
        try:
            now = self.now()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            now = now.astimezone(timezone.utc)
            site = require_site(data.get("training_site"), now=now)
        except TrainingCatalogError as error:
            raise CandidatureServiceError(str(error), error.status_code) from error
        residence = canonical_residence(data.get("region_of_residence"), site_country_code(site))
        if not residence:
            raise CandidatureServiceError("Choisissez une région / localité de résidence valide pour le pays du site sélectionné.")
        if site["code"] not in training["siteIds"]:
            raise CandidatureServiceError("Cette formation n'est pas proposée sur le site choisi. Choisissez une autre formation ou un autre site.")
        if training["femaleOnly"] and str(data.get("gender", "")).strip().casefold() not in {"female", "femme", "f", "feminin", "féminin"}:
            raise CandidatureServiceError("Cette formation est réservée aux femmes.")
        email = normalize_email(data["email"])
        phone = normalize_phone(data["phone"])
        first_name = data["first_name"].strip()
        last_name = data["last_name"].strip()

        if self.repository.find_by_email(email):
            raise CandidatureServiceError(
                "Un utilisateur avec cet email existe déjà",
            )
        if self.repository.find_by_identity_number(
            identity_number,
        ):
            raise CandidatureServiceError(
                "Un utilisateur avec ce numéro CNI/passeport existe déjà",
            )

        normalized_first_name = normalize_candidate_name(first_name)
        normalized_last_name = normalize_candidate_name(last_name)
        possible_duplicates = self.repository.find_by_phone_and_birth_date(
            phone,
            birth_date,
        )
        if any(
            normalize_candidate_name(candidate.first_name) == normalized_first_name
            and normalize_candidate_name(candidate.last_name) == normalized_last_name
            for candidate in possible_duplicates
        ):
            raise CandidatureServiceError(
                "Une candidature existe déjà pour cette personne. Une seule candidature est autorisée, quelle que soit la formation ou la pièce utilisée.",
                409,
            )

        candidature = self.repository.create(
            first_name=first_name,
            last_name=last_name,
            identity_fingerprint=candidature_identity_fingerprint(
                phone,
                birth_date,
                first_name,
                last_name,
            ),
            email=email,
            phone=phone,
            date_of_birth=birth_date,
            place_of_birth=data["place_of_birth"],
            gender=data["gender"],
            cni_or_passport_number=identity_number,
            **({"id_type": identity_type} if identity_type else {}),
            nationality=data["nationality"],
            region_of_residence=residence,
            current_structure=data.get("current_structure", ""),
            education_level=data.get("education_level", ""),
            computer_skills=data["computer_skills"],
            available_for_10_months=data["available_for_10_months"],
            desired_training=data["desired_training"],
            candidature_campaign_id=campaign_id,
            training_site=site["code"],
            training_site_name=site["name"],
            accept_conditions=data["accept_conditions"],
            speciality=data.get("speciality", ""),
            is_working=data.get("is_working", False),
            contract_type=data.get("contract_type", ""),
        )
        try:
            saved = self.repository.save(candidature)
            saved.confirmation_email_queued = False
            if os.getenv("EMAIL_DELIVERY_MODE", "sync").lower() == "queued":
                try:
                    from app.services.candidature_notification_service import CandidatureNotificationService
                    CandidatureNotificationService().enqueue_confirmation(saved)
                    saved.confirmation_email_queued = True
                except Exception:
                    logger.exception("Impossible de mettre la confirmation en file")
            return saved
        except NotUniqueError as error:
            raise CandidatureServiceError(
                "Une candidature existe déjà pour ces coordonnées ou cette identité.",
                409,
            ) from error

    @staticmethod
    def _assert_age_eligible(training, birth_date, today):
        rule = parse_age_rule(training.get("level"))
        if rule is None:
            return
        lower, upper = rule_bounds(rule, today)
        birth = midnight(birth_date)
        if (lower is None or birth >= lower) and birth < upper:
            return
        title = training.get("title")
        prefix = f"Pour la formation « {title.strip()} »" if isinstance(title, str) and title.strip() else "Pour cette formation"
        condition = (f"entre {rule.min_age} et {rule.max_age} ans inclus" if rule.kind == "range"
                     else f"plus de {rule.min_age} ans")
        raise CandidatureServiceError(f"{prefix}, vous devez avoir {condition} à la date d'inscription.", 400)

    def _assert_submission_open(self, desired_training):
        try:
            training = require_training(desired_training, public=True)
            campaign_id = self.campaign_service.assert_open(training["code"])
            return training, campaign_id
        except (CandidatureCampaignServiceError, TrainingCatalogError) as error:
            raise CandidatureServiceError(str(error), error.status_code) from error
        except ValidationError as error:
            raise CandidatureServiceError(
                f"Erreur de validation des données : {error}",
            ) from error

    def check_unique(self, field, value, id_type=None):
        if not field or not value:
            raise CandidatureServiceError(
                "Les paramètres field et value sont requis",
            )
        if field == "email":
            return bool(
                self.repository.find_by_email(normalize_email(value)),
            )
        if field == "cni_or_passport_number":
            if id_type is not None:
                try:
                    value = typed_identity_number(id_type, value)
                except ValueError as error:
                    raise CandidatureServiceError(str(error)) from error
            return bool(
                self.repository.find_by_identity_number(value),
            )
        raise CandidatureServiceError(
            "Champ non valide pour vérification",
        )

    def list_candidatures(
        self,
        desired_training=None,
        status=None,
        search="",
        page=None,
        per_page=None,
        eligibility=None,
    ):
        filters = {}
        if eligibility is not None:
            filters["eligibility"] = eligibility
        if desired_training and desired_training != "all":
            filters["desired_training"] = desired_training
        if status and status != "all":
            filters["status"] = status
        candidatures = self.repository.list_filtered(
            filters,
            search,
            page=page,
            per_page=per_page,
        )
        total = self.repository.count_filtered(filters, search)
        return {
            "data": [item.to_dict() for item in candidatures],
            "total": total,
            "page": page,
            "per_page": per_page,
        }

    def get_candidature(self, candidature_id):
        candidature = self.repository.get(candidature_id)
        if not candidature:
            raise CandidatureServiceError(
                "Candidature non trouvée",
                404,
            )
        return candidature

    def update_candidature(self, candidature_id, data):
        from app.models.bootcamp import BootcampParticipant
        from app.services.candidatures.purge import release_excluded_candidate

        candidature = self.get_candidature(candidature_id)
        excluding = data.get("status") == "rejected" and candidature.status != "rejected"
        if excluding and BootcampParticipant.objects(candidate_id=str(candidature.id)).first():
            raise CandidatureServiceError(
                "Ce candidat est inscrit dans un Bootcamp : retirez-le d’abord du Bootcamp pour l’exclure.", 409,
            )
        for field in self.UPDATE_FIELDS:
            if field in data:
                setattr(candidature, field, data[field])
        candidature.updated_at = self.now()
        try:
            saved = self.repository.save(candidature)
            if excluding:
                release_excluded_candidate(candidature.id)
            return saved
        except ValidationError as error:
            raise CandidatureServiceError(
                f"Erreur de validation : {error}",
            ) from error

    def delete_candidature(self, candidature_id):
        from app.services.candidatures.purge import purge_candidate_traces

        candidature = self.get_candidature(candidature_id)
        self.repository.delete(candidature)
        # Interviews, pre-selection, Bootcamps and queued e-mails must not keep a ghost candidate.
        purge_candidate_traces(candidature.id)

    def get_statistics(self, desired_training=None):
        candidatures = self.repository.list_for_training(desired_training)
        referential_stats = {}
        for referential in formation_values():
            referential_items = self.repository.list_for_training(
                referential,
            )
            referential_stats[referential] = self._status_counts(
                referential_items,
            )
        return {
            **self._status_counts(candidatures),
            "referentielStats": referential_stats,
        }

    def prepare_email_batch(self, data):
        try:
            from app.services.candidature_notification_service import CandidatureNotificationService
            return CandidatureNotificationService().enqueue_batch(data)
        except ValueError as error:
            raise CandidatureServiceError(str(error), 400) from error

    def _validate_submission(self, data, today=None):
        if not isinstance(data, dict) or not data:
            raise CandidatureServiceError("Données manquantes")
        for field in self.REQUIRED_FIELDS:
            if field not in data:
                raise CandidatureServiceError(
                    f"Le champ {field} est requis",
                )
            if field in self.BOOLEAN_FIELDS:
                if not isinstance(data[field], bool):
                    raise CandidatureServiceError(
                        f"Le champ {field} doit être un booléen",
                    )
            elif not data[field]:
                raise CandidatureServiceError(
                    f"Le champ {field} est requis",
                )
            elif not isinstance(data[field], str) or len(data[field]) > 4096:
                raise CandidatureServiceError(f"Le champ {field} doit être un texte valide")

        try:
            birth_date = date.fromisoformat(data["date_of_birth"])
        except (TypeError, ValueError) as error:
            raise CandidatureServiceError(
                "La date de naissance doit être une date valide au format AAAA-MM-JJ.",
            ) from error
        if data["date_of_birth"] != birth_date.isoformat():
            raise CandidatureServiceError(
                "La date de naissance doit être une date valide au format AAAA-MM-JJ.",
            )
        if birth_date > (today or datetime.now(timezone.utc).date()):
            raise CandidatureServiceError(
                "La date de naissance ne peut pas être dans le futur.",
            )
        return birth_date

    @staticmethod
    def _status_counts(query):
        return {
            "total": query.count(),
            "pending": query.filter(status="pending").count(),
            "accepted": query.filter(status="accepted").count(),
            "rejected": query.filter(status="rejected").count(),
            "interview": query.filter(status="interview").count(),
        }
