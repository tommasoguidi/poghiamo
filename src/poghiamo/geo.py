"""Italian geography reference: regions, provinces, comuni.

Data: src/poghiamo/data/comuni.json, derived from ISTAT open data via
https://github.com/matteocontrini/comuni-json (current provinces, incl.
Sud Sardegna): "province" as [sigla, name, region], "comuni" as [name, sigla],
and "cap" mapping each postcode to the sigla of its province (from each comune's
`cap` list; the two postcodes shared by two provinces, 12071 and 18025, are
left out). Regenerate by re-deriving from that repo when ISTAT reshuffles
municipalities.

Area-preference semantics used across the app: a user selects whole regions
and/or single provinces; an event matches if its region is selected OR its
province is selected; no selection at all means "all of Italy".
"""

import json
from functools import lru_cache
from pathlib import Path

_DATA_FILE = Path(__file__).parent / "data" / "comuni.json"


@lru_cache(maxsize=1)
def _data() -> dict:
    with open(_DATA_FILE, encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def provinces() -> list[tuple[str, str, str]]:
    """All provinces as (sigla, name, region), sorted by sigla."""
    return [tuple(p) for p in _data()["province"]]


@lru_cache(maxsize=1)
def regions() -> list[str]:
    """The 20 region names, alphabetical."""
    return sorted({region for _, _, region in provinces()})


@lru_cache(maxsize=1)
def provinces_by_region() -> dict[str, list[tuple[str, str]]]:
    """region -> [(sigla, province name), ...] sorted by province name."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for sigla, name, region in provinces():
        grouped.setdefault(region, []).append((sigla, name))
    for entries in grouped.values():
        entries.sort(key=lambda e: e[1])
    return grouped


@lru_cache(maxsize=1)
def region_of_province() -> dict[str, str]:
    """sigla -> region name."""
    return {sigla: region for sigla, _, region in provinces()}


@lru_cache(maxsize=1)
def sigla_by_province_name() -> dict[str, str]:
    """normalized province name -> sigla (e.g. 'sassari' -> 'SU'? no, 'SS').
    Used to resolve a province spelled out in scraped text."""
    return {name.casefold(): sigla for sigla, name, _ in provinces()}


# Common spellings that differ from the ISTAT province names (scraped sources
# use the colloquial form). Extend as new singularities show up in real data.
_PROVINCE_ALIASES = {
    "reggio emilia": "RE",          # ISTAT: Reggio nell'Emilia
    "reggio calabria": "RC",        # ISTAT: Reggio di Calabria
    "sulcis iglesiente": "SU",      # historical area -> Sud Sardegna
    "aosta": "AO",                  # ISTAT: Valle d'Aosta/Vallée d'Aoste
    "monza e brianza": "MB",        # ISTAT: Monza e della Brianza
    "massa carrara": "MS",          # ISTAT: Massa-Carrara
    "pesaro urbino": "PU",          # ISTAT: Pesaro e Urbino
    "forli cesena": "FC",
    "forlì cesena": "FC",
    "bolzano": "BZ",
    "bozen": "BZ",
    "barletta andria trani": "BT",
}


def province_name_to_sigla(name: str | None) -> str | None:
    if not name:
        return None
    key = name.strip().casefold()
    return sigla_by_province_name().get(key) or _PROVINCE_ALIASES.get(key)


@lru_cache(maxsize=1)
def _comune_index() -> dict[str, list[str]]:
    """normalized comune name -> [sigla, ...] (names can repeat across provinces)."""
    index: dict[str, list[str]] = {}
    for name, sigla in _data()["comuni"]:
        index.setdefault(name.casefold(), []).append(sigla)
    return index


def province_of_postcode(cap: str | None) -> str | None:
    """Province sigla for an Italian postcode (CAP), or None if unknown or shared
    by two provinces. Places that are not comuni (frazioni like Grassina) and
    colloquial names (Reggio Emilia) still carry their comune's CAP."""
    if not cap:
        return None
    return _data()["cap"].get(cap)


def provinces_of_comune(name: str) -> list[str]:
    """Province sigle for a comune name (usually one; ambiguous names give more).
    Used by phase 3 to map scraped city names to province/region."""
    return _comune_index().get(name.strip().casefold(), [])


@lru_cache(maxsize=1)
def _comuni_sorted() -> list[tuple[str, str]]:
    """[(name, sigla), ...] sorted by name, for the città autocomplete."""
    return sorted((name, sigla) for name, sigla in _data()["comuni"])


def search_comuni(query: str, limit: int = 10) -> list[dict]:
    """Autocomplete comuni by name (prefix matches first, then substring)."""
    q = query.strip().casefold()
    if len(q) < 2:
        return []
    prefix, other = [], []
    for name, sigla in _comuni_sorted():
        low = name.casefold()
        if low.startswith(q):
            prefix.append((name, sigla))
        elif q in low:
            other.append((name, sigla))
        if len(prefix) >= limit:
            break
    picked = (prefix + other)[:limit]
    reg = region_of_province()
    return [
        {"name": n, "sigla": s, "region": reg.get(s), "label": f"{n} ({s})"} for n, s in picked
    ]


def area_matches(user_regions: list[str], user_provinces: list[str], region: str | None, province: str | None) -> bool:
    """True if an event located in (region, province) falls inside the user's
    selected areas. Empty preferences mean all of Italy."""
    if not user_regions and not user_provinces:
        return True
    if region and region in user_regions:
        return True
    if province and province in user_provinces:
        return True
    return False
