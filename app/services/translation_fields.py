"""Validate optional editorial English copy without modifying canonical business fields."""


def english_editorial_copy(value, limits, *, list_fields=()):
    if value in (None, {}):
        return {}
    if not isinstance(value, dict) or set(value) != {"en"} or not isinstance(value["en"], dict):
        raise ValueError("La traduction doit contenir uniquement des textes anglais.")
    if set(value["en"]) - set(limits):
        raise ValueError("Champ de traduction non autorisé.")
    result = {}
    for field, content in value["en"].items():
        if field in list_fields:
            if not isinstance(content, list) or len(content) > 40 or any(
                not isinstance(item, str) or not item.strip() or len(item.strip()) > limits[field] for item in content
            ):
                raise ValueError("Les objectifs en anglais sont invalides.")
            result[field] = [item.strip() for item in content]
        elif not isinstance(content, str) or len(content.strip()) > limits[field]:
            raise ValueError("Le texte anglais est invalide ou trop long.")
        elif content.strip():
            result[field] = content.strip()
    return {"en": result} if result else {}
