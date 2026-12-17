"""Optional English display content; answer keys and their option indices stay canonical."""


def display_translations(value, *, fields, options=None):
    if value in (None, {}):
        return {}
    if not isinstance(value, dict) or set(value) - {"en"}:
        raise ValueError("Les traductions doivent contenir uniquement la version anglaise.")
    english = value.get("en")
    if not isinstance(english, dict) or set(english) - set(fields):
        raise ValueError("Les champs de la traduction anglaise sont invalides.")
    result = {}
    for key, text in english.items():
        if key == "options":
            if (not isinstance(text, list) or len(text) != len(options or [])
                    or any(not isinstance(item, str) or not item.strip() or len(item) > 10000 for item in text)):
                raise ValueError("La traduction doit conserver le nombre et l'ordre des options.")
            result[key] = [item.strip() for item in text]
            if len({item.casefold() for item in result[key]}) != len(result[key]):
                raise ValueError("Les options en anglais doivent être distinctes.")
        elif not isinstance(text, str) or not text.strip() or len(text) > 20000:
            raise ValueError("Le texte de la traduction anglaise est invalide.")
        else:
            result[key] = text.strip()
    if "question" in fields and "question" not in result:
        raise ValueError("La question en anglais est obligatoire pour ajouter une traduction.")
    if options and "options" not in result:
        raise ValueError("Traduisez aussi les options de la question en anglais.")
    return {"en": result} if result else {}


def public_display_translations(value, *, question=False):
    """Whitelist display fields even when reading an older manually populated record."""
    english = value.get("en") if isinstance(value, dict) else None
    if not isinstance(english, dict):
        return {}
    fields = ("question", "options") if question else ("title", "description")
    cleaned = {}
    for key in fields:
        item = english.get(key)
        if key == "options":
            if isinstance(item, list) and all(isinstance(option, str) for option in item):
                cleaned[key] = list(item)
        elif isinstance(item, str):
            cleaned[key] = item
    return {"en": cleaned} if cleaned else {}
