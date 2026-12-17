import json
import logging

from flask import Blueprint, Response, g, jsonify, request, stream_with_context

from app.repositories.candidature_read_repository import CandidatureReadRepository
from app.services.candidatures.export_service import export_candidates

from app.services.candidatures.service import (
    CandidatureService,
    CandidatureServiceError,
)
from app.services.candidatures.campaign_service import (
    CandidatureCampaignService,
    CandidatureCampaignServiceError,
)
from app.utils.auth_decorators import admin_required
from app.utils.request_guards import (
    is_request_rate_limited,
    normalize_email,
)


candidature_public_bp = Blueprint("candidature_public", __name__)
candidature_bp = Blueprint("candidature", __name__)
candidature_service = CandidatureService()
candidature_campaign_service = CandidatureCampaignService()
logger = logging.getLogger(__name__)


def candidature_error_response(error):
    return jsonify(error=str(error)), error.status_code


def admin_error_response(error):
    return jsonify({
        "success": False,
        "error": str(error),
    }), error.status_code


def campaign_error_response(error):
    return jsonify({
        "success": False,
        "error": str(error),
    }), error.status_code


def read_submission_payload():
    data = request.get_json(silent=True)
    if not data:
        data = request.form.to_dict()
    if not data:
        raw_body = request.get_data(as_text=True) or ""
        if raw_body.strip():
            try:
                data = json.loads(raw_body)
            except json.JSONDecodeError:
                data = None
    return data


@candidature_public_bp.route("/status", methods=["GET"])
def candidature_status():
    status = candidature_campaign_service.get_public_status(
        request.args.get("formation")
    )
    return jsonify({"success": True, "data": status}), 200


@candidature_public_bp.route("/apply", methods=["POST"])
def apply():
    data = read_submission_payload()
    if not isinstance(data, dict):
        return jsonify(error="Objet JSON requis"), 400
    client_identifier = (
        (normalize_email(data.get("email")) if isinstance(data.get("email"), str) else "")
        or request.remote_addr
    )
    if is_request_rate_limited(
        "candidature_apply",
        client_identifier,
        limit=5,
        window=300,
    ):
        return jsonify(
            error="Trop de tentatives, veuillez réessayer plus tard",
        ), 429

    try:
        candidature = candidature_service.submit(data)
    except CandidatureServiceError as error:
        return candidature_error_response(error)
    except Exception:
        logger.exception("Echec inattendu de l'enregistrement d'une candidature")
        return jsonify(error="Une erreur est survenue lors de l'enregistrement. Veuillez réessayer."), 500

    return jsonify(
        message="Candidature enregistrée avec succès",
        candidature_id=str(candidature.id),
        email_status=("queued" if getattr(candidature, "confirmation_email_queued", False) else "not_queued"),
    ), 201


@candidature_public_bp.route("/check-unique", methods=["GET"])
def check_unique():
    field = request.args.get("field")
    value = request.args.get("value")
    client_identifier = normalize_email(value) or request.remote_addr
    if is_request_rate_limited(
        "candidature_check_unique",
        client_identifier,
        limit=20,
        window=60,
    ):
        return jsonify(
            error="Trop de vérifications, veuillez réessayer plus tard",
        ), 429

    try:
        document_type = {"id_type": request.args["id_type"]} if "id_type" in request.args else {}
        exists = candidature_service.check_unique(field, value, **document_type)
    except CandidatureServiceError as error:
        return candidature_error_response(error)
    return jsonify(exists=exists)


@candidature_bp.route("/candidatures", methods=["GET"])
@admin_required({"competences", "super_admin"})
def get_all_candidatures():
    try:
        if "page" in request.args or "per_page" in request.args:
            result = CandidatureReadRepository().page(request.args)
            return jsonify({"success": True, **result}), 200
        # Preserve the older bulk reads used explicitly by group management.
        result = candidature_service.list_candidatures(
            desired_training=request.args.get("desired_training"),
            status=request.args.get("status"),
            search=request.args.get("search", ""),
            eligibility=request.args.get("eligibility"),
        )
        return jsonify({"success": True, **result}), 200
    except ValueError as error:
        return jsonify({"success": False, "error": str(error)}), 400
    except Exception as error:
        return jsonify({
            "success": False,
            "error": (
                "Erreur lors de la récupération des candidatures : "
                f"{error}"
            ),
        }), 500


@candidature_bp.route("/candidatures/dashboard", methods=["GET"])
@admin_required({"competences", "super_admin"})
def get_candidates_dashboard():
    try:
        data = CandidatureReadRepository().dashboard(request.args.get("days"), request.args.get("campaign"))
        return jsonify({"success": True, "data": data})
    except ValueError as error:
        return jsonify({"success": False, "error": str(error)}), 400


@candidature_bp.route("/candidatures/export", methods=["GET"])
@admin_required({"competences", "super_admin"})
def export_all_candidates():
    try:
        stream = export_candidates(request.args.to_dict())
        return Response(stream_with_context(stream), content_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": "attachment; filename=candidats-competences.csv",
            "Cache-Control": "no-store",
        })
    except ValueError as error:
        return jsonify({"success": False, "error": str(error)}), 400


@candidature_bp.route("/candidature-campaigns", methods=["GET"])
@admin_required({"competences", "super_admin"})
def list_candidature_campaigns():
    campaigns = candidature_campaign_service.list_admin(
        request.args.get("formation")
    )
    return jsonify({"success": True, "data": campaigns}), 200


@candidature_bp.route("/candidature-campaigns", methods=["POST"])
@admin_required({"competences", "super_admin"})
def create_candidature_campaign():
    try:
        campaign = candidature_campaign_service.create(
            request.get_json(silent=True) or {},
            admin_email=getattr(g.current_admin, "email", ""),
        )
        return jsonify({"success": True, "data": campaign}), 201
    except CandidatureCampaignServiceError as error:
        return campaign_error_response(error)


@candidature_bp.route("/candidature-campaigns/<campaign_id>", methods=["PATCH"])
@admin_required({"competences", "super_admin"})
def update_candidature_campaign(campaign_id):
    try:
        campaign = candidature_campaign_service.update(
            campaign_id,
            request.get_json(silent=True) or {},
            admin_email=getattr(g.current_admin, "email", ""),
        )
        return jsonify({"success": True, "data": campaign}), 200
    except CandidatureCampaignServiceError as error:
        return campaign_error_response(error)


@candidature_bp.route("/candidature-campaigns/<campaign_id>/registrations", methods=["PATCH"])
@admin_required({"competences", "super_admin"})
def change_campaign_registrations(campaign_id):
    try:
        campaign = candidature_campaign_service.change_registrations(
            campaign_id, request.get_json(silent=True), admin_email=getattr(g.current_admin, "email", ""),
        )
        return jsonify({"success": True, "data": campaign}), 200
    except CandidatureCampaignServiceError as error:
        return campaign_error_response(error)


@candidature_bp.route(
    "/candidatures/<candidature_id>",
    methods=["GET"],
)
@admin_required({"competences", "super_admin"})
def get_candidature(candidature_id):
    try:
        candidature = candidature_service.get_candidature(candidature_id)
        return jsonify({
            "success": True,
            "data": candidature.to_dict(),
        }), 200
    except CandidatureServiceError as error:
        return admin_error_response(error)
    except Exception as error:
        return jsonify({
            "success": False,
            "error": (
                "Erreur lors de la récupération de la candidature : "
                f"{error}"
            ),
        }), 500


@candidature_bp.route(
    "/candidatures/<candidature_id>",
    methods=["PATCH", "PUT"],
)
@admin_required({"competences", "super_admin"})
def update_candidature(candidature_id):
    try:
        candidature = candidature_service.update_candidature(
            candidature_id,
            request.get_json() or {},
        )
        return jsonify({
            "success": True,
            "message": "Candidature mise à jour avec succès",
            "data": candidature.to_dict(),
        }), 200
    except CandidatureServiceError as error:
        return admin_error_response(error)
    except Exception as error:
        return jsonify({
            "success": False,
            "error": f"Erreur lors de la mise à jour : {error}",
        }), 500


@candidature_bp.route(
    "/candidatures/<candidature_id>",
    methods=["DELETE"],
)
@admin_required({"competences", "super_admin"})
def delete_candidature(candidature_id):
    try:
        candidature_service.delete_candidature(candidature_id)
        return jsonify({
            "success": True,
            "message": "Candidature supprimée avec succès",
        }), 200
    except CandidatureServiceError as error:
        return admin_error_response(error)
    except Exception as error:
        return jsonify({
            "success": False,
            "error": f"Erreur lors de la suppression : {error}",
        }), 500


@candidature_bp.route("/candidatures/statistics", methods=["GET"])
@admin_required({"competences", "super_admin"})
def get_statistics():
    try:
        statistics = candidature_service.get_statistics(
            request.args.get("desired_training"),
        )
        return jsonify({
            "success": True,
            "data": statistics,
        }), 200
    except Exception as error:
        return jsonify({
            "success": False,
            "error": (
                "Erreur lors de la récupération des statistiques : "
                f"{error}"
            ),
        }), 500


@candidature_bp.route("/candidatures/send-emails", methods=["POST"])
@admin_required({"competences", "super_admin"})
def send_emails_to_candidates():
    try:
        batch = candidature_service.prepare_email_batch(request.get_json() or {})
        return jsonify({
            "success": True,
            "message": "Emails pris en charge par la file d'envoi",
            "data": batch,
        }), 202
    except CandidatureServiceError as error:
        return admin_error_response(error)
    except Exception:
        logger.exception("Erreur lors de la mise en file des emails candidature")
        return jsonify({
            "success": False,
            "error": "Impossible de mettre les emails en file d'envoi",
        }), 500
