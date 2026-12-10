from functools import wraps

from flask import g, jsonify, request
from werkzeug.exceptions import Unauthorized

from app.services.auth_service import AuthService
from app.utils.admin_roles import FULL_ADMIN_TYPES, PLATFORM_ADMIN_TYPES, is_full_platform_admin


def _extract_bearer_token():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise Unauthorized("Token d'authentification manquant")

    token = auth_header.split(" ", 1)[1].strip()
    if not token:
        raise Unauthorized("Token d'authentification invalide")

    return token


def admin_required(admin_types=None, *, allow_interview_members=False):
    allowed_types = set(admin_types or [])
    if allowed_types & FULL_ADMIN_TYPES:
        allowed_types.update(PLATFORM_ADMIN_TYPES)

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if request.method == "OPTIONS":
                return "", 200

            try:
                token = _extract_bearer_token()
                user = AuthService.verify_token(token)

                if not getattr(user, "is_admin", False):
                    raise Unauthorized("Accès administrateur requis")

                if allowed_types and getattr(user, "admin_type", None) not in allowed_types:
                    raise Unauthorized("Type d'administrateur non autorisé")

                if (
                    not allow_interview_members
                    and not is_full_platform_admin(user)
                    and (getattr(user, "profile_data", None) or {}).get("admin_scope") == "interview_member"
                ):
                    return jsonify({"success": False, "error": "Acces reserve aux administrateurs de la plateforme"}), 403

                g.current_admin = user
                return view_func(*args, **kwargs)
            except Unauthorized as error:
                return jsonify({
                    "success": False,
                    "error": str(error),
                }), 401

        return wrapped

    return decorator
