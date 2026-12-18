"""The PDI recipe of a work order, assigned in Ops. No Qt, no network code: the caller passes a fetch function.

`fetch(work_order)` returns the Ops JSON (see `parse`) or raises `OpsRecipeError` with code
  "no_recipe"    Ops answered: no recipe is assigned to this work order;
  "unreachable"  Ops could not be reached (network, server error, station not set up);
  "failed"       Ops answered with a refusal or something unreadable.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from .recipe import FIELDS, Recipe, validate

SOURCE_OPS = "ops"
SOURCE_CACHED = "ops-cached"
CACHE_PREFIX = "wo_recipe:"          # meta key per work order: wo_recipe:<WORK ORDER IN CAPITALS>
SESSION_PREFIX = "wo_session_recipe:"  # meta key per session: the recipe that session's attempts run with

NO_RECIPE = "No recipe is assigned to this work order yet. Ask an admin to assign one in Ops."


class OpsRecipeError(Exception):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class RecipeUnavailable(Exception):
    """The run cannot use an Ops recipe. `message` is plain words for the operator; `code` is
    no_recipe | invalid | offline | failed."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WorkOrderRecipe:
    work_order: str
    version: int
    uploaded_at: str
    recipe: Recipe
    source: str            # "ops" (just downloaded) or "ops-cached" (saved copy, Ops not reachable)
    fetched_at: str        # ISO UTC time the copy was downloaded from Ops

    @property
    def cached(self) -> bool:
        return self.source == SOURCE_CACHED

    def label(self) -> str:
        if not self.cached:
            return "Recipe from Ops"
        return f"Saved copy from {_local_date(self.fetched_at)}, Ops not reachable"

    def snapshot_extras(self) -> dict:
        return {"recipe_source": self.source, "recipe_version": self.version, "recipe_uploaded_at": self.uploaded_at,
                "recipe_fetched_at": self.fetched_at, "recipe_work_order": self.work_order}

    def rows(self) -> list:
        """(label, value text) for the 13 parameters, in the order of pdi.recipe.FIELDS."""
        values = self.recipe.to_dict()
        return [(label, f"{values[key]:g}") for key, label, *_ in FIELDS]

    def to_meta(self) -> str:
        values = self.recipe.to_dict()
        return json.dumps({"work_order": self.work_order, "version": self.version, "uploaded_at": self.uploaded_at,
                           "fetched_at": self.fetched_at, "source": self.source,
                           "parameters": {key: values[key] for key, *_ in FIELDS}}, separators=(",", ":"))

    @classmethod
    def from_meta(cls, text, source=None) -> Optional["WorkOrderRecipe"]:
        try:
            data = json.loads(text)
            recipe = validate(_complete(data["parameters"]))
            return cls(str(data["work_order"]), _version(data["version"]), str(data.get("uploaded_at") or ""), recipe,
                       source or str(data.get("source") or SOURCE_OPS), str(data.get("fetched_at") or ""))
        except (ValueError, KeyError, TypeError):
            return None


def _local_date(stamp) -> str:
    try:
        moment = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return "an earlier day"
    from datetime import timezone
    return moment.replace(tzinfo=timezone.utc).astimezone().strftime("%d-%m-%Y")


def _version(value) -> int:
    if isinstance(value, bool):
        raise ValueError("The recipe version is not a number.")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise ValueError("The recipe version is not a number.")


def _complete(parameters) -> dict:
    """All 13 parameters must be present: a missing one is never filled from the station defaults."""
    if not isinstance(parameters, dict):
        raise ValueError("The recipe has no parameters.")
    missing = [label for key, label, *_ in FIELDS if key not in parameters]
    if missing:
        raise ValueError("The recipe is missing " + ", ".join(missing) + ".")
    return {key: parameters[key] for key, *_ in FIELDS}


def parse(payload, work_order, *, source=SOURCE_OPS, fetched_at="") -> WorkOrderRecipe:
    """Ops JSON -> WorkOrderRecipe. Raises ValueError (plain message) when the recipe is unusable."""
    if not isinstance(payload, dict):
        raise ValueError("Ops sent a recipe that cannot be read.")
    named = str(payload.get("work_order") or "").strip()
    if named and named.upper() != work_order.strip().upper():
        raise ValueError(f"Ops sent the recipe of {named}, not {work_order}.")
    recipe = validate(_complete(payload.get("parameters")))
    version = _version(payload.get("version"))
    return WorkOrderRecipe(work_order.strip().upper(), version, str(payload.get("uploaded_at") or ""), recipe, source, fetched_at)


def cache_key(work_order) -> str:
    return CACHE_PREFIX + work_order.strip().upper()


def resolve(store, work_order, fetch: Callable, now_iso: str) -> WorkOrderRecipe:
    """Download the recipe, remember it, or fall back to the saved copy when Ops cannot be reached."""
    wo = work_order.strip().upper()
    try:
        payload = fetch(wo)
    except OpsRecipeError as exc:
        if exc.code == "no_recipe":
            raise RecipeUnavailable("no_recipe", NO_RECIPE) from None
        if exc.code == "unreachable":
            saved = store.get_meta(cache_key(wo))
            copy = WorkOrderRecipe.from_meta(saved, SOURCE_CACHED) if saved else None
            if copy is not None:
                return copy
            raise RecipeUnavailable("offline", f"Ops cannot be reached, and this station has no saved recipe for {wo}. "
                                               "Check the network connection and try again.") from None
        raise RecipeUnavailable("failed", f"Ops would not give the recipe for {wo}: {exc.message}") from None
    try:
        found = parse(payload, wo, fetched_at=now_iso)
    except ValueError as exc:
        raise RecipeUnavailable("invalid", f"The recipe from Ops for {wo} cannot be used: {str(exc).rstrip('.')}. "
                                           "Ask an admin to correct it in Ops.") from None
    try:
        store.set_meta(cache_key(wo), found.to_meta())
    except Exception:
        pass  # the saved copy is a convenience; the run can still use what Ops just sent
    return found
