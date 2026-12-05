"""Exact integer-millimeter rectangle geometry for the garden backend.

All rectangles are half-open: ``(x1, y1, x2, y2)`` with ``x1 < x2`` and
``y1 < y2``, covering ``[x1, x2) x [y1, y2)``.  Two rectangles that only
share an edge have zero intersection area and therefore do not overlap.

Every operation here is driven by coordinate compression of rectangle edges.
Cost depends on the *number* of rectangles/edges, never on the millimeter
extent of the garden (a 1 km park and a 1 m park cost the same for the same
number of rectangles).  No rasterization / per-millimeter expansion.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from typing import Iterable, Sequence

Rect = tuple[int, int, int, int]  # x1, y1, x2, y2


class GeometryError(ValueError):
    """Raised when rectangles fail structural geometric validation."""


def is_int(value: object) -> bool:
    # bool is a subclass of int; reject it explicitly for coordinate data.
    return isinstance(value, int) and not isinstance(value, bool)


def check_rect(rect: object, *, name: str = "rect") -> Rect:
    """Validate and normalize a rectangle from JSON-ish data."""
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        raise GeometryError(f"{name} 必须是包含 4 个整数的数组 [x1,y1,x2,y2]")
    x1, y1, x2, y2 = rect
    if not all(is_int(v) for v in (x1, y1, x2, y2)):
        raise GeometryError(f"{name} 坐标必须全部是整数毫米")
    if x1 >= x2 or y1 >= y2:
        raise GeometryError(
            f"{name} 必须满足 x1<x2 且 y1<y2（半开矩形，边长为正），收到 {rect}"
        )
    return (int(x1), int(y1), int(x2), int(y2))


def coerce_rect(raw: object, *, name: str = "rect") -> Rect:
    """Accept either ``[x1,y1,x2,y2]`` or ``{"x1":..,"y1":..,"x2":..,"y2":..}``."""
    if isinstance(raw, dict):
        raw = [raw.get("x1"), raw.get("y1"), raw.get("x2"), raw.get("y2")]
    return check_rect(raw, name=name)


def area(rect: Rect) -> int:
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


def total_area(rects: Iterable[Rect]) -> int:
    return sum(area(r) for r in rects)


def within(rect: Rect, domain: Rect) -> bool:
    return (
        rect[0] >= domain[0]
        and rect[1] >= domain[1]
        and rect[2] <= domain[2]
        and rect[3] <= domain[3]
    )


def intersection(a: Rect, b: Rect) -> Rect | None:
    """Positive-area intersection, or None when disjoint / edge-touching."""
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    if x1 < x2 and y1 < y2:
        return (x1, y1, x2, y2)
    return None


def overlaps_area(a: Rect, b: Rect) -> bool:
    return intersection(a, b) is not None


def contains_cell(rect: Rect, cell: Rect) -> bool:
    """Whether an elementary compressed cell is fully inside ``rect``.

    For cells produced by :class:`Grid`, every edge of every relevant input
    rectangle is a grid coordinate, so a cell interior is either fully inside
    or fully outside each rectangle.  The half-open inequalities make shared
    boundaries harmless.
    """
    return (
        rect[0] <= cell[0]
        and rect[1] <= cell[1]
        and rect[2] >= cell[2]
        and rect[3] >= cell[3]
    )


def owner_of(items: Sequence[tuple[str, Rect]], cell: Rect) -> str | None:
    """Return the unique group owning an elementary cell in a valid partition."""
    owner: str | None = None
    for group_id, rect in items:
        if contains_cell(rect, cell):
            if owner is not None and owner != group_id:
                # Should be impossible for a validated partition, but keep the
                # invariant loud.
                raise GeometryError(f"cell {cell} 被 {owner} 与 {group_id} 同时覆盖")
            owner = group_id
    return owner


@dataclass(frozen=True)
class ChangeFragment:
    rect: Rect
    old_group: str | None
    new_group: str | None


class Grid:
    """Compressed integer coordinate grid over a collection of rectangles."""

    def __init__(self, rects: Iterable[Rect]):
        rects = list(rects)
        self.xs: list[int] = sorted({v for r in rects for v in (r[0], r[2])})
        self.ys: list[int] = sorted({v for r in rects for v in (r[1], r[3])})
        if len(self.xs) < 2 or len(self.ys) < 2:
            # Degenerate grid (no positive-width rectangles); callers guard.
            self.xs = self.xs or [0]
            self.ys = self.ys or [0]

    def cell(self, i: int, j: int) -> Rect:
        return (self.xs[i], self.ys[j], self.xs[i + 1], self.ys[j + 1])

    def index_span(self, rect: Rect) -> tuple[range, range]:
        i0 = bisect_left(self.xs, rect[0])
        i1 = bisect_left(self.xs, rect[2])
        j0 = bisect_left(self.ys, rect[1])
        j1 = bisect_left(self.ys, rect[3])
        return range(i0, i1), range(j0, j1)

    def mark(self, rects: Iterable[Rect]) -> set[tuple[int, int]]:
        """Set of grid-cell indices covered by the union of ``rects``."""
        occupied: set[tuple[int, int]] = set()
        for rect in rects:
            ix, jy = self.index_span(rect)
            for i in ix:
                for j in jy:
                    occupied.add((i, j))
        return occupied

    def extract_rects(self, cells: set[tuple[int, int]]) -> list[Rect]:
        """Decompose an occupied cell-index set into disjoint rectangles.

        Uses a greedy maximal-horizontal-span then maximal-vertical-span
        extraction.  Output rectangles tile exactly the input cell set; the
        count is not claimed minimal but the geometry is exact.
        """
        remaining = set(cells)
        out: list[Rect] = []
        while remaining:
            i, j = next(iter(remaining))
            width = 1
            while (i + width, j) in remaining:
                width += 1
            height = 1
            while all((ii, j + height) in remaining for ii in range(i, i + width)):
                height += 1
            for ii in range(i, i + width):
                for jj in range(j, j + height):
                    remaining.discard((ii, jj))
            out.append(
                (self.xs[i], self.ys[j], self.xs[i + width], self.ys[j + height])
            )
        out.sort()
        return out


def decompose_union(rects: Sequence[Rect]) -> list[Rect]:
    """Return disjoint rectangles exactly equal to the union of ``rects``."""
    rects = [r for r in rects if r is not None]
    if not rects:
        return []
    grid = Grid(rects)
    return grid.extract_rects(grid.mark(rects))


def intersect_sets(a: Sequence[Rect], b: Sequence[Rect]) -> list[Rect]:
    """Intersection of two rectangle unions, as disjoint rectangles."""
    a = list(a)
    b = list(b)
    if not a or not b:
        return []
    grid = Grid([*a, *b])
    cells_a = grid.mark(a)
    cells_b = grid.mark(b)
    return grid.extract_rects(cells_a & cells_b)


def subtract_sets(a: Sequence[Rect], b: Sequence[Rect]) -> list[Rect]:
    """``union(A) - union(B)`` as disjoint rectangles."""
    a = list(a)
    if not a:
        return []
    b = [r for r in b if r]
    if not b:
        return decompose_union(a)
    grid = Grid([*a, *b])
    cells_a = grid.mark(a)
    cells_b = grid.mark(b)
    return grid.extract_rects(cells_a - cells_b)


def union_area(rects: Sequence[Rect]) -> int:
    return total_area(decompose_union(rects))


def validate_exact_partition(
    garden: Rect, items: Sequence[tuple[str, Rect]]
) -> None:
    """Validate that ``items`` partition ``garden`` exactly once everywhere.

    Requirements enforced:
      * every rectangle is valid and lies inside the fixed garden;
      * every elementary compressed cell inside the garden is covered by
        exactly one partition rectangle (no gap, no positive-area overlap);
      * every partition rectangle belongs to a known group (checked by caller).

    Edge contact is allowed because overlap is counted on open cell interiors.
    Raises :class:`GeometryError` with a human-readable reason otherwise.
    """
    if not items:
        raise GeometryError("分区不能为空：整份更新必须覆盖整个园地")
    gx1, gy1, gx2, gy2 = garden
    for group_id, rect in items:
        check_rect(rect, name=f"分区[{group_id}]")
        if not within(rect, garden):
            raise GeometryError(
                f"小组 {group_id} 的矩形 {rect} 超出固定园地 {garden}"
            )

    xs = sorted({gx1, gx2, *(c for _, r in items for c in (r[0], r[2]))})
    ys = sorted({gy1, gy2, *(c for _, r in items for c in (r[1], r[3]))})
    i0 = bisect_left(xs, gx1)
    i1 = bisect_left(xs, gx2)
    j0 = bisect_left(ys, gy1)
    j1 = bisect_left(ys, gy2)

    for i in range(i0, i1):
        for j in range(j0, j1):
            cell = (xs[i], ys[j], xs[i + 1], ys[j + 1])
            owners: list[str] = []
            for group_id, rect in items:
                if contains_cell(rect, cell):
                    owners.append(group_id)
            if len(owners) == 0:
                raise GeometryError(
                    f"分区在单元格 {cell}（毫米）处存在覆盖缺口"
                )
            if len(owners) > 1:
                raise GeometryError(
                    f"分区在单元格 {cell}（毫米）处被多个管理人重叠覆盖：{owners}"
                )


def diff_partitions(
    old_items: Sequence[tuple[str, Rect]],
    new_items: Sequence[tuple[str, Rect]],
    garden: Rect,
) -> list[ChangeFragment]:
    """Compute every positive-area region whose manager changes.

    Returns merged rectangles tagged with the old and new group for each
    transition.  Both inputs must already be valid exact partitions.
    """
    grid = Grid([garden, *(r for _, r in old_items), *(r for _, r in new_items)])
    gx1, gy1, gx2, gy2 = garden
    i0 = bisect_left(grid.xs, gx1)
    i1 = bisect_left(grid.xs, gx2)
    j0 = bisect_left(grid.ys, gy1)
    j1 = bisect_left(grid.ys, gy2)

    buckets: dict[tuple[str | None, str | None], set[tuple[int, int]]] = {}
    for i in range(i0, i1):
        for j in range(j0, j1):
            cell = grid.cell(i, j)
            old_group = owner_of(old_items, cell)
            new_group = owner_of(new_items, cell)
            if old_group != new_group:
                buckets.setdefault((old_group, new_group), set()).add((i, j))

    fragments: list[ChangeFragment] = []
    for (old_group, new_group), cells in buckets.items():
        for rect in grid.extract_rects(cells):
            fragments.append(ChangeFragment(rect, old_group, new_group))
    fragments.sort(key=lambda f: (f.rect[1], f.rect[0]))
    return fragments
