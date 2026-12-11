"""Original exercise text; names and further reading credit Bo Bennett's library.

No reference-site examples or descriptive prose are reproduced.
"""

import json
import re
from dataclasses import dataclass
from importlib import resources


@dataclass(frozen=True)
class Fallacy:
    id: str
    name: str
    slug: str
    aliases: tuple[str, ...]
    example: str
    explanation: str
    repair: str
    hint: str
    core: bool = False
    variant: str = ""

    @property
    def reference(self):
        return "https://www.logicallyfallacious.com/logicalfallacies/" + self.slug


def _normalize(value: str) -> str:
    text = value.casefold().replace("-", " ").replace("_", " ")
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())


def _load_catalog():
    raw = json.loads(
        resources.files("argument_arena")
        .joinpath("data/fallacies.json")
        .read_text(encoding="utf-8")
    )
    library = tuple(
        Fallacy(
            id=item["id"],
            name=item["name"],
            slug=item["slug"],
            aliases=tuple(item.get("aliases", ())),
            example=item["example"],
            explanation=item["explanation"],
            repair=item["repair"],
            hint=item["hint"],
            core=bool(item.get("core", False)),
            variant=item.get("variant", item["example"]),
        )
        for item in raw["fallacies"]
    )
    variants = {entry.name: entry.variant for entry in library}
    return (
        raw["catalog_source"],
        raw["catalog_reviewed_at"],
        raw["catalog_count"],
        library,
        variants,
    )


CATALOG_SOURCE, CATALOG_REVIEWED_AT, CATALOG_COUNT, LIBRARY, VARIANTS = _load_catalog()

_EXACT_PRIMARY = {}
_NORMALIZED_PRIMARY = {}
_EXACT_ALIAS = {}
_NORMALIZED_ALIAS = {}

for _entry in LIBRARY:
    for _key in (_entry.id, _entry.slug, _entry.name):
        _EXACT_PRIMARY.setdefault(_key.casefold().strip(), _entry)
        _NORMALIZED_PRIMARY.setdefault(_normalize(_key), _entry)
    for _alias in _entry.aliases:
        _EXACT_ALIAS.setdefault(_alias.casefold().strip(), _entry)
        _NORMALIZED_ALIAS.setdefault(_normalize(_alias), _entry)


def find_fallacy(name):
    if not isinstance(name, str) or not name.strip():
        return None
    exact = name.casefold().strip()
    if exact in _EXACT_PRIMARY:
        return _EXACT_PRIMARY[exact]
    normalized = _normalize(name)
    if normalized in _NORMALIZED_PRIMARY:
        return _NORMALIZED_PRIMARY[normalized]
    if exact in _EXACT_ALIAS:
        return _EXACT_ALIAS[exact]
    return _NORMALIZED_ALIAS.get(normalized)


def search_fallacies(query=""):
    entries = sorted(LIBRARY, key=lambda entry: entry.name.casefold())
    if not isinstance(query, str) or not query.strip():
        return tuple(entries)
    exact = query.casefold().strip()
    normalized = _normalize(query)

    def matches(entry):
        haystacks = (entry.id, entry.slug, entry.name, *entry.aliases)
        return any(
            exact in value.casefold() or (normalized and normalized in _normalize(value))
            for value in haystacks
        )

    return tuple(entry for entry in entries if matches(entry))
