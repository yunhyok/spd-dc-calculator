"""Length of the way between two pins along the traces and vias of a NET, as they are drawn."""

import heapq
from collections import defaultdict
from math import inf
from typing import NamedTuple


def mm(metres):
    """Millimetres, to the tenth of a micrometre that a length is shown to."""
    return round(metres * 1000, 4)


class Length(NamedTuple):
    """Metres along traces, and along via barrels between the middles of their layers."""

    traces: float
    vias: float

    @property
    def total(self):
        return self.traces + self.vias


class Impedance(NamedTuple):
    """Characteristic impedance in ohms along the traces of a way that have one."""

    ohm: float  # their mean, by length
    low: float
    high: float
    metres: float  # how much of the traces has one


def shortest(links, start, end, check=lambda: None):
    """The shortest way from one vertex to another, or None where the links do not join the two.

    links holds (vertex, vertex, metres, whether it is a via barrel) rows, in any order. Where
    two ways are as short as each other, the one with less of it in vias is the answer.

    Ways are compared in whole picometres a link, the grain of a position in the model. Their
    sums are then exact, so the same pieces in another order, or on another layer, are as long
    as each other whatever the rounding of a sum of metres would make of them. A slanted line
    is rounded piece by piece, so drawn in other pieces it can come out a picometre apart.
    """
    way = lengths(links, [(start,)], [(end,)], check)[0][0]
    return way and way[0]


def lengths(links, sources, targets, check=lambda: None):
    """The shortest way from each group of vertices in sources to each group in targets.

    A way may start at any vertex of the one group and end at any of the other, so a row and a
    column of the result is what shortest() gives for the nearest two of theirs, and beside it
    the Impedance along that way. A link may end with the characteristic impedance of its trace
    in ohms: without one on any link of the way, there is None in place of the Impedance.
    """
    near = defaultdict(list)
    for k, (a, b, metres, via, *ohm) in enumerate(links):
        if k % 65536 == 0:
            check()
        step = round(metres * 1e12), metres, via, ohm[0] if ohm else 0.0
        near[a].append((b, *step))
        near[b].append((a, *step))
    # One search from each group of the side that has fewer of them.
    if len(targets) < len(sources):
        found = (_reach(near, group, sources, check) for group in targets)
        return [list(row) for row in zip(*found, strict=True)]
    return [_reach(near, group, targets, check) for group in sources]


def _reach(near, starts, targets, check):
    ends = defaultdict(list)
    for k, group in enumerate(targets):
        for vertex in group:
            ends[vertex].append(k)
    found = [None] * len(targets)
    left = len(targets)
    best = dict.fromkeys(starts, (0, 0))
    # Behind the vertex: metres of traces and of vias, then of traces that have an impedance,
    # the sum of their ohms by metre, and the least and the most of them.
    heap = [(0, 0, vertex, 0.0, 0.0, 0.0, 0.0, inf, 0.0) for vertex in sorted(best)]
    seen = 0
    while heap and left:
        total, climbed, vertex, traces, vias, matched, weighed, low, high = heapq.heappop(heap)
        if (total, climbed) > best[vertex]:
            continue  # a shorter way here was found after this one was put down
        for k in ends.pop(vertex, ()):
            if found[k] is None:  # a group is reached at the nearest of its vertices
                ohm = Impedance(weighed / matched, low, high, matched) if matched else None
                found[k] = Length(traces, vias), ohm
                left -= 1
        seen += 1
        if seen % 4096 == 0:
            check()
        for other, grains, metres, via, ohm in near[vertex]:
            reach = total + grains, climbed + grains * via
            if other not in best or reach < best[other]:
                best[other] = reach
                along, up = (traces, vias + metres) if via else (traces + metres, vias)
                rated = (matched, weighed, low, high)
                if ohm:
                    rated = matched + metres, weighed + metres * ohm, min(low, ohm), max(high, ohm)
                heapq.heappush(heap, (*reach, other, along, up, *rated))
    return found
