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
    """
    if start == end:
        return Length(0.0, 0.0)
    near = defaultdict(list)
    for k, (a, b, metres, via) in enumerate(links):
        if k % 65536 == 0:
            check()
        near[a].append((b, metres, via))
        near[b].append((a, metres, via))
    best = {start: (0.0, 0.0)}
    heap = [(0.0, 0.0, start, 0.0)]
    seen = 0
    while heap:
        total, vias, vertex, traces = heapq.heappop(heap)
        if (total, vias) > best[vertex]:
            continue  # a shorter way here was found after this one was put down
        if vertex == end:
            return Length(traces, vias)
        seen += 1
        if seen % 4096 == 0:
            check()
        for other, metres, via in near[vertex]:
            along, up = (traces, vias + metres) if via else (traces + metres, vias)
            reach = along + up, up
            if other not in best or reach < best[other]:
                best[other] = reach
                heapq.heappush(heap, (*reach, other, along))
    return None
