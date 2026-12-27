"""Length of the way between two pins along the traces and vias of a NET, as they are drawn."""

import heapq
from collections import defaultdict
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


def shortest(links, start, end, check=lambda: None):
    """The shortest way from one vertex to another, or None where the links do not join the two.

    links holds (vertex, vertex, metres, whether it is a via barrel) rows, in any order. Where
    two ways are as short as each other, the one with less of it in vias is the answer.

    Ways are compared in whole picometres a link, the grain of a position in the model. Their
    sums are then exact, so the same pieces in another order, or on another layer, are as long
    as each other whatever the rounding of a sum of metres would make of them. A slanted line
    is rounded piece by piece, so drawn in other pieces it can come out a picometre apart.
    """
    if start == end:
        return Length(0.0, 0.0)
    near = defaultdict(list)
    for k, (a, b, metres, via) in enumerate(links):
        if k % 65536 == 0:
            check()
        grains = round(metres * 1e12)
        near[a].append((b, metres, grains, via))
        near[b].append((a, metres, grains, via))
    best = {start: (0, 0)}
    heap = [(0, 0, start, 0.0, 0.0)]
    seen = 0
    while heap:
        total, climbed, vertex, traces, vias = heapq.heappop(heap)
        if (total, climbed) > best[vertex]:
            continue  # a shorter way here was found after this one was put down
        if vertex == end:
            return Length(traces, vias)
        seen += 1
        if seen % 4096 == 0:
            check()
        for other, metres, grains, via in near[vertex]:
            reach = total + grains, climbed + grains * via
            if other not in best or reach < best[other]:
                best[other] = reach
                along, up = (traces, vias + metres) if via else (traces + metres, vias)
                heapq.heappush(heap, (*reach, other, along, up))
    return None
