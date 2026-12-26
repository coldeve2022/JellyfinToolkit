"""Detached page and cache copies of a catalog, preserving graph identity."""
from __future__ import annotations

from copy import deepcopy

from utils.library import Item
from utils.scoring import Scored


def copy_catalog(data):
    """Copy wide objects without visiting immutable fields via deepcopy on every row.

    Keep one memo for page-local mutable lists, profile references, and Scored.item.
    Unknown row classes and dynamically added mutable fields use normal deepcopy.
    """
    memo = {}
    collections = (data.get("items"), data.get("results")) if isinstance(data, dict) else (data,)
    for rows in collections:
        for row in rows or ():
            if type(row) not in (Item, Scored) or id(row) in memo:
                continue
            clone = object.__new__(type(row))
            memo[id(row)] = clone
            attrs = vars(row).copy()
            for key, value in attrs.items():
                if value is not None and type(value) not in (str, int, bool, float, bytes):
                    attrs[key] = deepcopy(value, memo)
            clone.__dict__ = attrs
    return deepcopy(data, memo)


class PreparedCatalog:
    """Opaque transport prevents Qt from recursively converting a second catalog."""

    def __init__(self, result):
        selected = {k: v for k, v in result.items() if not k.startswith("_")}
        if "results" not in selected:
            selected = {"items": result["items"]}
        self.graph = copy_catalog(selected)


def deliver_catalog(worker, result):
    if getattr(worker, "_prepare_catalog", False) and not result.get("_reused_score"):
        result["_prepared_catalog"] = PreparedCatalog(result)
    if worker._stopped:
        worker.finished.emit({"cancelled": True, "status": "cancelled"})
    else:
        worker.finished.emit(result)
