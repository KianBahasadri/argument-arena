import json
import re
from importlib import resources

from argument_arena.curriculum import (
    CATALOG_COUNT,
    CATALOG_REVIEWED_AT,
    CATALOG_SOURCE,
    LIBRARY,
    VARIANTS,
    find_fallacy,
    search_fallacies,
)


def _normalize(value: str) -> str:
    text = value.casefold().replace("-", " ").replace("_", " ")
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())


def test_catalog_inventory_and_metadata():
    raw = json.loads(
        resources.files("argument_arena")
        .joinpath("data/fallacies.json")
        .read_text(encoding="utf-8")
    )
    assert CATALOG_SOURCE == "https://www.logicallyfallacious.com/fallacies"
    assert CATALOG_REVIEWED_AT == raw["catalog_reviewed_at"]
    assert CATALOG_COUNT == raw["catalog_count"] == len(LIBRARY) == 235
    assert sum(1 for entry in LIBRARY if entry.core) == 10


def test_catalog_entries_unique_and_valid():
    ids = [entry.id for entry in LIBRARY]
    slugs = [entry.slug for entry in LIBRARY]
    names = [entry.name for entry in LIBRARY]
    assert len(set(ids)) == len(LIBRARY)
    assert len(set(slugs)) == len(LIBRARY)
    assert len(set(names)) == len(LIBRARY)

    seen_keys = {}
    for entry in LIBRARY:
        assert 1 <= len(entry.id) <= 100
        assert entry.reference == (
            "https://www.logicallyfallacious.com/logicalfallacies/" + entry.slug
        )
        assert "{topic}" in entry.example and "{topic}" in VARIANTS[entry.name]
        assert entry.example != VARIANTS[entry.name]
        assert "urban gardens" in entry.example.format(topic="urban gardens")
        assert "urban gardens" in VARIANTS[entry.name].format(topic="urban gardens")
        for field in (entry.explanation, entry.repair, entry.hint):
            assert field.strip()
        for key in (entry.id, entry.name, *entry.aliases):
            normalized = _normalize(key)
            assert normalized not in seen_keys or seen_keys[normalized] == entry.id
            seen_keys[normalized] = entry.id


def test_find_fallacy_and_search_resolution():
    assert find_fallacy("Ad hominem").id == "Ad-Hominem-Abusive"
    assert find_fallacy("Straw man").id == "Strawman-Fallacy"
    assert find_fallacy("Shifting the burden of proof").id == "Shifting-of-the-Burden-of-Proof"
    assert find_fallacy("appeal to ignorance").id == "Argument-from-Ignorance"
    assert find_fallacy("circular reasoning").id == "Circular-Reasoning"
    assert find_fallacy("Texas-Sharpshooter-Fallacy").name == "Texas Sharpshooter Fallacy"
    assert find_fallacy("  false_dichotomy ") == find_fallacy("False Dilemma")
    assert find_fallacy("nonexistent-fallacy-xyz") is None

    all_sorted = search_fallacies("")
    assert len(all_sorted) == len(LIBRARY)
    assert [e.name for e in all_sorted] == sorted(
        (e.name for e in LIBRARY), key=lambda name: name.casefold()
    )
    assert any(e.id == "Texas-Sharpshooter-Fallacy" for e in search_fallacies("sharpshooter"))
    assert any(e.id == "Ad-Hominem-Abusive" for e in search_fallacies("personal attack"))
    assert any(
        e.id == "Argument-from-Ignorance" for e in search_fallacies("Argument-from-Ignorance")
    )
