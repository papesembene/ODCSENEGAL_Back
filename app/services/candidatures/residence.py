"""Residence choices follow a site's country; they never infer a training assignment."""

from app.services.trainings.schema import token

RESIDENCE_LOCATIONS = (
    "Dakar", "Diamniadio", "Diourbel", "Fatick", "Kaffrine", "Kaolack", "Kédougou",
    "Kolda", "Louga", "Matam", "Saint-Louis", "Sédhiou", "Tambacounda", "Thiès", "Ziguinchor",
)
# GBoS, 2024 Population and Housing Census: the eight Local Government Areas.
# https://www.gbosdata.org/downloads-file/544-2024-gphc-preliminary-report
GAMBIA_RESIDENCE_LOCATIONS = (
    "Banjul", "Kanifing", "Brikama", "Mansakonko", "Kerewan", "Kuntaur", "Janjanbureh", "Basse",
)
RESIDENCE_LOCATIONS_BY_COUNTRY = {"SN": RESIDENCE_LOCATIONS, "GM": GAMBIA_RESIDENCE_LOCATIONS}
_aliases = {
    country: {token(value): value for value in values}
    for country, values in RESIDENCE_LOCATIONS_BY_COUNTRY.items()
}
_aliases["SN"]["tamba"] = "Tambacounda"
_aliases["GM"].update({"mansa konko": "Mansakonko", "janjangbureh": "Janjanbureh"})


def site_country_code(site):
    """Read explicit metadata or recognise an existing Gambian site, without writing it."""
    explicit = site.get("countryCode")
    if isinstance(explicit, str) and explicit in RESIDENCE_LOCATIONS_BY_COUNTRY:
        return explicit
    names = [site.get("code", ""), site.get("name", ""), *(site.get("aliases") or [])]
    return "GM" if any({"gambie", "gambia"}.intersection(token(name).split()) for name in names) else "SN"


def canonical_residence(value, country_code="SN"):
    return _aliases.get(country_code, {}).get(token(value)) if isinstance(value, str) and isinstance(country_code, str) else None
