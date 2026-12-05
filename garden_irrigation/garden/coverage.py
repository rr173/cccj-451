"""Consent coverage analysis.

Given an order's submitted scope, the current map and every signature with
its signed fragments and recorded invalidations, this module computes:

* the exact union scope area (overlapping submitted rectangles count once);
* for each signature, the region that remains valid today
  (signed region minus every fragment invalidated by a later manager change);
* the currently missing area, grouped by the group that manages it now
  (those are exactly the groups that still need to sign).

All classification uses the compressed :class:`~garden.geom.Grid`, so runtime
grows with rectangle/version count, not with millimetre coordinates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import geom
from .geom import Grid, Rect, owner_of


@dataclass
class ConsentView:
    id: int
    group_id: str
    sign_map_version: int
    request_no: str
    accept_seq: int
    created_at: str
    note: str | None
    signed_area: int
    fragments: list[Rect]
    invalidations: list[dict[str, Any]] = field(default_factory=list)
    valid_rects: list[Rect] = field(default_factory=list)
    valid_area: int = 0


@dataclass
class CoverageReport:
    scope_rects: list[Rect]
    scope_union_rects: list[Rect]
    scope_area: int
    consents: list[ConsentView]
    missing_by_group: dict[str, list[Rect]]
    missing_area: int
    covered_area: int
    complete: bool

    def missing_groups_payload(self) -> list[dict[str, Any]]:
        out = []
        for group_id in sorted(self.missing_by_group):
            rects = self.missing_by_group[group_id]
            out.append(
                {
                    "group_id": group_id,
                    "area_mm2": geom.total_area(rects),
                    "rects": [rect_payload(r) for r in rects],
                }
            )
        out.sort(key=lambda g: (-g["area_mm2"], g["group_id"]))
        return out


def rect_payload(r: Rect) -> dict[str, int]:
    return {"x1": r[0], "y1": r[1], "x2": r[2], "y2": r[3]}


def rect_from_row(row: Any) -> Rect:
    return (row["x1"], row["y1"], row["x2"], row["y2"])


def build_consent_views(consent_rows: list[Any], fragment_rows: list[Any],
                        invalidation_rows: list[Any]) -> list[ConsentView]:
    """Assemble :class:`ConsentView` objects from flat DB rows."""
    by_consent: dict[int, ConsentView] = {}
    for row in consent_rows:
        by_consent[row["id"]] = ConsentView(
            id=row["id"],
            group_id=row["group_id"],
            sign_map_version=row["sign_map_version"],
            request_no=row["request_no"],
            accept_seq=row["accept_seq"],
            created_at=row["created_at"],
            note=row["note"],
            signed_area=row["area_mm2"],
            fragments=[],
        )
    for row in fragment_rows:
        view = by_consent[row["consent_id"]]
        view.fragments.append(rect_from_row(row))
    for row in invalidation_rows:
        view = by_consent[row["consent_id"]]
        view.invalidations.append(
            {
                "id": row["id"],
                "change_fragment_id": row["change_fragment_id"],
                "map_change_id": row["map_change_id"],
                "rect": rect_from_row(row),
                "area_mm2": row["area_mm2"],
                "lost_to_group": row["lost_to_group"],
                "accept_seq": row["accept_seq"],
                "created_at": row["created_at"],
                # Joined audit fields are attached by the service when present.
                "map_version_seq": row["map_version_seq"] if "map_version_seq" in row.keys() else None,
                "old_group_id": row["old_group_id"] if "old_group_id" in row.keys() else None,
                "new_group_id": row["new_group_id"] if "new_group_id" in row.keys() else None,
            }
        )
    views = []
    for view in by_consent.values():
        dead = [inv["rect"] for inv in view.invalidations]
        view.valid_rects = geom.subtract_sets(view.fragments, dead)
        view.valid_area = geom.total_area(view.valid_rects)
        views.append(view)
    views.sort(key=lambda v: v.id)
    return views


def analyze(
    scope_rects: list[Rect],
    current_partition: list[tuple[str, Rect]],
    consents: list[ConsentView],
) -> CoverageReport:
    """Compute current coverage / missing groups for one work order."""
    scope_rects = list(scope_rects)
    scope_union = geom.decompose_union(scope_rects)
    scope_area = geom.total_area(scope_union)

    edge_rects: list[Rect] = list(scope_rects)
    for consent in consents:
        edge_rects.extend(consent.fragments)
        edge_rects.extend(inv["rect"] for inv in consent.invalidations)
    edge_rects.extend(r for _, r in current_partition)
    grid = Grid(edge_rects)

    scope_cells = grid.mark(scope_rects)
    consent_cell_sets = [
        (consent, grid.mark(consent.fragments), grid.mark([inv["rect"] for inv in consent.invalidations]))
        for consent in consents
    ]

    missing_cells_by_group: dict[str, set[tuple[int, int]]] = {}
    covered_cells: set[tuple[int, int]] = set()
    for cell_index in scope_cells:
        i, j = cell_index
        is_valid_covered = False
        for _consent, signed_cells, dead_cells in consent_cell_sets:
            if cell_index in signed_cells and cell_index not in dead_cells:
                is_valid_covered = True
                break
        if is_valid_covered:
            covered_cells.add(cell_index)
            continue
        cell_rect = grid.cell(i, j)
        group_id = owner_of(current_partition, cell_rect)
        if group_id is None:
            # Scope is guaranteed inside the garden and the current partition
            # covers the whole garden; this is a defensive invariant.
            group_id = "__unmanaged__"
        missing_cells_by_group.setdefault(group_id, set()).add(cell_index)

    missing_by_group: dict[str, list[Rect]] = {
        group_id: grid.extract_rects(set(cells))
        for group_id, cells in missing_cells_by_group.items()
    }
    missing_area = sum(geom.total_area(rects) for rects in missing_by_group.values())
    covered_area = scope_area - missing_area
    return CoverageReport(
        scope_rects=scope_rects,
        scope_union_rects=scope_union,
        scope_area=scope_area,
        consents=consents,
        missing_by_group=missing_by_group,
        missing_area=missing_area,
        covered_area=covered_area,
        complete=missing_area == 0,
    )


def consent_payload(view: ConsentView, *, include_audit: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": view.id,
        "group_id": view.group_id,
        "signed_map_version": view.sign_map_version,
        "request_no": view.request_no,
        "accept_seq": view.accept_seq,
        "created_at": view.created_at,
        "note": view.note,
        "signed_area_mm2": view.signed_area,
        "valid_area_mm2": view.valid_area,
        "fragments": [rect_payload(r) for r in view.fragments],
        "valid_rects": [rect_payload(r) for r in view.valid_rects],
    }
    if include_audit:
        data["invalidations"] = [
            {
                "id": inv["id"],
                "area_mm2": inv["area_mm2"],
                "rect": rect_payload(inv["rect"]),
                "change_fragment_id": inv["change_fragment_id"],
                "map_change_id": inv["map_change_id"],
                "map_version_seq": inv.get("map_version_seq"),
                "old_group_id": inv.get("old_group_id"),
                "lost_to_group": inv["lost_to_group"],
                "new_group_id": inv.get("new_group_id") or inv["lost_to_group"],
                "accept_seq": inv["accept_seq"],
                "created_at": inv["created_at"],
            }
            for inv in view.invalidations
        ]
    return data
