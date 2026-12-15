"""Add the recipes shipped with the application to a station's profiles.json.

Rules (each one is covered by tests/test_recipe_seed.py):
  * A bundled recipe is added only when no saved recipe has the same name (case-insensitive,
    the same rule the Variant Recipes save uses). A saved recipe is never changed or replaced.
  * A profiles.json that is empty, unreadable or fails the normal load checks is left exactly as
    it is, so the Variant Recipes page still reports it. Nothing is seeded into it.
  * A missing profiles.json is created; the file is written with the normal atomic writer.
  * Seeding never raises. On any problem it adds nothing and returns an empty list.
Nothing here touches an instrument.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from .core import Recipe

BUNDLED_DIR = Path(__file__).resolve().parent / "bundled_recipes"
log = logging.getLogger(__name__)


def _bundled_records(folder):
    """Yield ``(file name, recipe dict)`` for every usable bundled recipe file, in name order."""
    for path in sorted(Path(folder).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            for item in (data if isinstance(data, list) else [data]):
                recipe = item["recipe"] if "recipe" in item else item
                name = recipe.get("name")
                if isinstance(name, str) and name.strip():
                    yield path.name, Recipe.from_dict(recipe).to_dict()
        except Exception as exc:  # a broken bundled file must not stop start-up
            log.warning("Bundled recipe %s skipped: %s", path.name, exc)


def seed_bundled_recipes(data_dir, bundled_dir=BUNDLED_DIR):
    """Append missing bundled recipes to ``<data_dir>/profiles.json``; return the names added."""
    try:
        from .recipe_page import RecipePage, atomic_json, validate_profile_records
        path = Path(data_dir) / "profiles.json"
        records = []
        if path.exists():
            records = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                return []
            validate_profile_records(records)
        known = {record["recipe"]["name"].casefold() for record in records}
        added = []
        for _, recipe_dict in _bundled_records(bundled_dir):
            if recipe_dict["name"].casefold() in known:
                continue
            problem = RecipePage._readiness_problem(Recipe.from_dict(recipe_dict))
            record = dict(revision=1, recipe=recipe_dict, production_ready=not problem,
                          validation_error=problem)
            validate_profile_records([record])
            records.append(record)
            known.add(recipe_dict["name"].casefold())
            added.append(recipe_dict["name"])
        if added:
            atomic_json(path, records)
        return added
    except Exception as exc:
        log.warning("Bundled recipes not seeded: %s", exc)
        return []
