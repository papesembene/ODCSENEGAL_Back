"""Document-type input checks; no persistence or inferred historical document types."""

import re


DOCUMENT_TYPES = ("cni", "passport", "gambia_national_id")
DOCUMENT_PATTERNS = {"cni": r"[A-Za-z0-9]{13,14}", "passport": r"[A-Za-z0-9]{8,9}",
                     "gambia_national_id": r"[A-Za-z0-9]{1,32}"}
DOCUMENT_ERRORS = {"cni": "La CNI doit contenir entre 13 et 14 caractères alphanumériques.",
                   "passport": "Le passeport doit contenir 8 ou 9 caractères alphanumériques.",
                   "gambia_national_id": "Recopiez le NIN ou numéro de la carte nationale gambienne (32 lettres ou chiffres maximum, sans espace)."}


def typed_identity_number(identity_type, number):
    if not isinstance(identity_type, str) or identity_type not in DOCUMENT_TYPES:
        raise ValueError("Choisissez un type de pièce d'identité valide.")
    number = number.strip() if isinstance(number, str) else ""
    if not re.fullmatch(DOCUMENT_PATTERNS[identity_type], number):
        raise ValueError(DOCUMENT_ERRORS[identity_type])
    # The MOCDE 2023 strategy records an 11-digit NIN and a separate 9-digit
    # department number: policies.gov.gm/d/9c7cefe5-80cf-11ef-b086-029254d29bb1
    # The new GAM ID's printed format is not assumed to have one exact length.
    # 32 is a technical input bound, not an asserted official card specification.
    return number.upper() if identity_type == "gambia_national_id" else number


def identity_values(data):
    number = data["cni_or_passport_number"]
    if "id_type" not in data:
        return None, number
    return data["id_type"], typed_identity_number(data["id_type"], number)
