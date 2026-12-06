"""Water settlement math (pure, exact rational arithmetic).

Time is UTC whole seconds.  A billing month is the half-open interval
``[month_start, next_month_start)`` where ``month_start`` is the first second
of a UTC natural month.

Meter cumulative readings are non-negative integers of litres.  Between two
adjacent readings the cumulative value is interpolated *proportionally to
elapsed time*; nothing is extrapolated outside the reading range.  All usage
figures are kept as :class:`fractions.Fraction` so the fen rounding rules are
exact (no float drift).

Fee allocation for one month:

* every party's exact accrued fee is ``exact_usage_litres * unit_price_fen``;
* the master-meter exact fee equals the sum of all parties' exact fees because
  group usages are the sub-meter usages split by handovers and the garden bears
  the master-minus-subs residual;
* the master fee is floored to whole fen -> the total integer-cent pot;
* each party first takes the floor of its own exact fee; the remaining cents
  (``pot - sum(floors)``) are awarded one each to the parties with the largest
  fractional remainders.  Ties are broken by group id lexicographic order with
  the garden last.
"""

from __future__ import annotations

import calendar
import re
from bisect import bisect_right
from datetime import datetime, timezone
from fractions import Fraction
from typing import Any

from .service_core import ApiError

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
METER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# A sane envelope for client-supplied epoch seconds (2000-01-01 .. 2100-01-01).
MIN_EPOCH = calendar.timegm((2000, 1, 1, 0, 0, 0, 0, 0, 0))
MAX_EPOCH = calendar.timegm((2100, 1, 1, 0, 0, 0, 0, 0, 0))


# --------------------------------------------------------------------- time
def parse_month(raw: Any) -> str:
    if not isinstance(raw, str) or not MONTH_RE.match(raw):
        raise ApiError(
            400, "invalid_month",
            "month 必须是 'YYYY-MM' 形式的 UTC 自然月，例如 '2026-01'",
        )
    return raw


def month_bounds(month: str) -> tuple[int, int]:
    """Return ``(first_second_of_month, first_second_of_next_month)``."""
    match = MONTH_RE.match(month)
    assert match is not None
    year, month_no = int(match.group(1)), int(match.group(2))
    start = calendar.timegm((year, month_no, 1, 0, 0, 0, 0, 0, 0))
    if month_no == 12:
        end = calendar.timegm((year + 1, 1, 1, 0, 0, 0, 0, 0, 0))
    else:
        end = calendar.timegm((year, month_no + 1, 1, 0, 0, 0, 0, 0, 0))
    return start, end


def previous_month(month: str) -> str:
    match = MONTH_RE.match(month)
    assert match is not None
    year, month_no = int(match.group(1)), int(match.group(2))
    if month_no == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month_no - 1:02d}"


def month_label_at(epoch_sec: int) -> str:
    dt = datetime.fromtimestamp(epoch_sec, tz=timezone.utc)
    return f"{dt.year:04d}-{dt.month:02d}"


def is_month_boundary(raw: Any) -> bool:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return False
    if not (MIN_EPOCH <= raw < MAX_EPOCH):
        return False
    dt = datetime.fromtimestamp(raw, tz=timezone.utc)
    return (dt.day == 1 and dt.hour == 0 and dt.minute == 0
            and dt.second == 0)


def validate_epoch_second(raw: Any, field: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ApiError(400, "invalid_time", f"{field} 必须是 UTC 整秒整数（epoch seconds）")
    if not (MIN_EPOCH <= raw < MAX_EPOCH):
        raise ApiError(400, "time_out_of_range",
                       f"{field} 必须落在 2000-01-01 至 2100-01-01 之间")
    return raw


# ------------------------------------------------------------------ rationals
def frac_dict(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def frac_from_dict(raw: Any) -> Fraction | None:
    if not isinstance(raw, dict):
        return None
    n, d = raw.get("numerator"), raw.get("denominator")
    if isinstance(n, int) and not isinstance(n, bool) and isinstance(d, int) and d > 0:
        return Fraction(n, d)
    return None


# ------------------------------------------------------------- interpolation
class ReadingCoverageError(Exception):
    """A meter's reading series does not bracket the requested interval."""


def interpolate_reading(points: list[tuple[int, Fraction]], at: int) -> Fraction:
    """Linear proportional interpolation of cumulative readings at ``at``.

    ``points`` is sorted by time and contains ``(epoch_second, cumulative)``.
    Raises :class:`ReadingCoverageError` outside the recorded range (no
    extrapolation).
    """
    if not points:
        raise ReadingCoverageError("该表没有任何读数")
    times = [p[0] for p in points]
    if at < times[0] or at > times[-1]:
        raise ReadingCoverageError(
            f"时刻 {at} 超出读数覆盖范围 [{times[0]}, {times[-1]}]，不作范围外推算"
        )
    idx = bisect_right(times, at) - 1
    if idx >= len(points) - 1:
        return points[-1][1]  # at == last reading time
    t0, r0 = points[idx]
    t1, r1 = points[idx + 1]
    if at == t0:
        return r0
    if t1 == t0:  # pragma: no cover - slots are unique per meter/time
        return r0
    return r0 + (r1 - r0) * Fraction(at - t0, t1 - t0)


def interval_usage(points: list[tuple[int, Fraction]], start: int, end: int) -> Fraction:
    """Exact litres used over ``[start, end)`` by one meter."""
    if end < start:
        raise ValueError("interval end before start")
    return interpolate_reading(points, end) - interpolate_reading(points, start)


# ------------------------------------------------------------ fee allocation
PartyKey = tuple[str, str | None]  # ("group", group_id) or ("garden", None)


def allocate_fees(
    usage_by_party: dict[PartyKey, Fraction],
    unit_price_fen: int,
) -> dict[str, Any]:
    """Floor each exact fee, then distribute leftover cents by largest
    fractional remainder (one extra cent per party max; ties: group id
    lexicographic first, garden last).

    Returns per-party results plus the floored master total.  The caller is
    responsible for ensuring ``sum(usage_by_party)`` equals master usage so
    that the exact fees partition the master fee.
    """
    parties: dict[PartyKey, dict[str, Any]] = {}
    for key, usage in usage_by_party.items():
        exact_fee = usage * unit_price_fen
        base = exact_fee.numerator // exact_fee.denominator
        remainder = exact_fee - base
        parties[key] = {
            "usage": usage,
            "exact_fee": exact_fee,
            "base_fen": base,
            "remainder": remainder,
            "bonus_fen": 0,
            "amount_fen": base,
        }

    total_exact = sum((p["exact_fee"] for p in parties.values()), Fraction(0))
    total_floor = total_exact.numerator // total_exact.denominator
    base_sum = sum(p["base_fen"] for p in parties.values())
    gap = total_floor - base_sum
    if gap < 0 or gap > len(parties):  # pragma: no cover - invariant
        raise RuntimeError(
            f"分配差额 {gap} 无法在 {len(parties)} 方之间分配"
        )

    def tie_key(key: PartyKey) -> tuple[int, str]:
        party_type, group_id = key
        if party_type == "group":
            return (0, group_id or "")
        return (1, "")  # 园方排在所有小组之后

    ranked = sorted(
        parties.keys(),
        key=lambda k: (-parties[k]["remainder"], tie_key(k)),
    )
    for key in ranked[:gap]:
        parties[key]["bonus_fen"] = 1
        parties[key]["amount_fen"] = parties[key]["base_fen"] + 1

    allocated_total = sum(p["amount_fen"] for p in parties.values())
    if allocated_total != total_floor:  # pragma: no cover - invariant
        raise RuntimeError("整数分分配总额与总表取整费用不一致")
    return {
        "parties": parties,
        "total_exact_fee": total_exact,
        "total_floor_fen": total_floor,
        "leftover_cents": gap,
        "allocated_total_fen": allocated_total,
    }


def party_order_key(key: PartyKey) -> tuple[int, str]:
    """Output ordering: groups lexicographic, garden last."""
    party_type, group_id = key
    if party_type == "group":
        return (0, group_id or "")
    return (1, "")
