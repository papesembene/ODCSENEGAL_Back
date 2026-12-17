"""Administrator profiles with full platform permissions."""

FULL_ADMIN_TYPES = frozenset({"admin", "super_admin"})
PLATFORM_ADMIN_TYPES = FULL_ADMIN_TYPES | {"competences"}


def is_full_platform_admin(user):
    """Treat platform Competences accounts as full admins, but keep jury accounts scoped."""
    admin_type = getattr(user, "admin_type", None)
    if admin_type in FULL_ADMIN_TYPES:
        return True
    profile_data = getattr(user, "profile_data", None) or {}
    return admin_type == "competences" and profile_data.get("admin_scope") != "interview_member"
