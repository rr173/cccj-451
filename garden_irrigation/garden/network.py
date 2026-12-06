"""Fixed pipe-network graph engine: connectivity, water reachability and the
exhaustive "all possible valve positions" enumeration used by lockout tagging.

The network is an undirected graph of nodes joined by bidirectional pipes.
A pipe either carries exactly one valve (open/closed) or is valveless and
therefore always connected.  A node counts as *wet* when it is reachable from
any water source along pipes whose controlling valve (if any) is open.

The network holds at most 14 valves, so enumerating every 2**V valve-position
assignment (used to prove a repair pipe is cut under every possible position)
stays small: 2**14 = 16384 reachability runs over a tiny graph.
"""

from __future__ import annotations

from itertools import product
from typing import Iterable, Iterator


class NetworkError(ValueError):
    """Validation error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def build_adjacency(pipes: Iterable[dict]) -> dict[str, list[tuple[str, int, str | None]]]:
    """``adj[node] -> [(neighbor, pipe_id, valve_id_or_None), ...]``."""
    adj: dict[str, list[tuple[str, int, str | None]]] = {}
    for pipe in pipes:
        a, b = pipe["a"], pipe["b"]
        adj.setdefault(a, []).append((b, pipe["pipe_id"], pipe.get("valve_id")))
        adj.setdefault(b, []).append((a, pipe["pipe_id"], pipe.get("valve_id")))
    return adj


def wet_nodes(
    adj: dict[str, list[tuple[str, int, str | None]]],
    sources: Iterable[str],
    positions: dict[str, str],
) -> set[str]:
    """Return the set of nodes reachable from any source.

    ``positions[valve_id]`` is ``"open"`` or ``"closed"``.  Valveless pipes
    always pass; a valved pipe passes only when its valve is open.
    """
    wet: set[str] = set()
    stack: list[str] = []
    for source in sources:
        if source not in wet and source in adj:
            wet.add(source)
            stack.append(source)
    while stack:
        node = stack.pop()
        for neighbor, _pipe_id, valve_id in adj.get(node, ()):
            if neighbor in wet:
                continue
            if valve_id is not None and positions.get(valve_id) != "open":
                continue
            wet.add(neighbor)
            stack.append(neighbor)
    return wet


def all_position_assignments(valve_ids: list[str]) -> Iterator[dict[str, str]]:
    """Yield every open/closed assignment for the given valve ids."""
    for combo in product(("open", "closed"), repeat=len(valve_ids)):
        yield dict(zip(valve_ids, combo))


def possible_worlds(
    confirmed: dict[str, str],
    uncertain: list[tuple[str, str]],
) -> list[dict[str, str]]:
    """Enumerate every valve-position world still physically possible.

    ``confirmed`` maps valves whose position is settled (no pending command of
    their own) to the single position they hold in every world.  ``uncertain``
    lists ``(valve_id, target_position)`` for valves with a pending command:
    before the report arrives each may either stay at its current confirmed
    position or already be at the target position, and different valves resolve
    independently.
    """
    worlds: list[dict[str, str]] = []
    for combo in product(("target", "current"), repeat=len(uncertain)):
        world = dict(confirmed)
        for (valve_id, target), kind in zip(uncertain, combo):
            world[valve_id] = target if kind == "target" else confirmed[valve_id]
        worlds.append(world)
    return worlds


def first_failing_world(
    adj: dict[str, list[tuple[str, int, str | None]]],
    sources: list[str],
    worlds: list[dict[str, str]],
    guarded_endpoints: list[tuple[int, str]],
) -> tuple[dict[str, str], int, str] | None:
    """Find a still-possible world in which a guarded endpoint stays wet.

    A repair pipe is isolated only when BOTH its endpoints are disconnected
    from every source (the rule of the garden: the two ends of every repair
    pipe must be cut from the sources in every possible valve position).
    ``guarded_endpoints`` lists ``(pipe_id, endpoint_node)`` for both ends of
    every locked-out repair pipe.  Returns the first offending
    ``(world, pipe_id, endpoint)`` or ``None`` when every possible world keeps
    every guarded endpoint dry.
    """
    for world in worlds:
        wet = wet_nodes(adj, sources, world)
        for pipe_id, endpoint in guarded_endpoints:
            if endpoint in wet:
                return world, pipe_id, endpoint
    return None
