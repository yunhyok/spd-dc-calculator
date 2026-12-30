"""Connect the separate copper meshes through the populated SPD partial circuits."""

from collections import defaultdict
from dataclasses import dataclass

import numpy as np
from scipy.cluster.hierarchy import DisjointSet
from scipy.sparse import triu

from . import large, spice
from .model import Circuit, build


@dataclass(frozen=True, slots=True)
class Part:
    component: str
    ref: str
    contacts: tuple  # (NET, package Node, circuit pin) on one connected DC block
    edges: tuple
    error: str = ""
    empty: bool = False


@dataclass(frozen=True)
class Path:
    start: str
    end: str
    nets: tuple = ()
    parts: tuple = ()
    error: str = ""

    @property
    def label(self):
        return f"{self.start} → {self.end}"

    @property
    def device_rows(self):
        return sum(max(1, len(part.edges)) for part in self.parts)


def _blocks(model):
    """A coil and a contact on the same physical relay need not conduct to each other."""
    nodes = DisjointSet()
    for a, b, _, _ in model.edges:
        nodes.add(a)
        nodes.add(b)
        nodes.merge(a, b)
    groups = defaultdict(list)
    for edge in model.edges:
        groups[nodes[edge[0]]].append(edge)
    return nodes, {k: tuple(v) for k, v in groups.items()}


def _disabled(options):
    if any(options.get(key, "0") not in ("0", "1") for key in ("absent", "checked")):
        raise ValueError(".Connect Absent / Checked 값 확인 필요")
    if options.get("absent", "0") == "1":
        return True
    raw = options.get("usage", "0").lower()
    try:
        usage = int(raw, 8 if raw.startswith("0") and raw.isdecimal() else 0)
    except ValueError:
        raise ValueError(".Connect Usage 값 확인 필요") from None
    if usage < 0 or "_" in raw or (usage >> 3) & 7 not in (0, 1, 7):
        raise ValueError(".Connect Usage 활성 상태 확인 필요")
    # The activation triplet used by SPD Model Injector. Enabled is not a relay state.
    return usage & 0b111000 == 0b111000


class Topology:
    """NET-level reachability only. A NET is never shorted in the electrical solve."""

    def __init__(self, board):
        self.connected = DisjointSet(board.nets)
        self.parts = []
        self.models = spice.parse(board.spice_lines)
        for component, refs in board.components.items():
            model = self.models.get(
                component.casefold(), spice.Model(error="SPICE 모델 없음", empty=True)
            )
            nodes, groups = _blocks(model)
            external = set(model.pins) or model.nodes
            for ref, nets in refs.items():
                options = board.connect_options.get((component, ref), {})
                error = model.error
                try:
                    if _disabled(options):
                        continue
                except ValueError as exc:
                    error = str(exc)
                pins = tuple(
                    (net, p.node, p.name.casefold()) for net, pins in nets.items() for p in pins
                )
                if len(pins) < 2:
                    continue
                if not error and any(p not in external for _, _, p in pins):
                    error = "SPICE 모델과 .Connect 핀 불일치"
                if not error and options.keys() - {"usage", "checked", "absent"}:
                    error = "지원하지 않는 .Connect 속성"
                if error:
                    self.parts.append(Part(component, ref, pins, (), error, model.empty))
                    continue
                contacts = defaultdict(list)
                for contact in pins:
                    name = contact[2]
                    contacts[nodes[name] if name in nodes else name].append(contact)
                for key, block in contacts.items():
                    if len(block) < 2:
                        continue
                    self.parts.append(Part(component, ref, tuple(block), groups.get(key, ())))
                    for net, _, _ in block[1:]:
                        self.connected.merge(block[0][0], net)

    def adjacency(self, terminals):
        graph = defaultdict(list)
        for i, part in enumerate(self.parts):
            # Empty connector footprints are electrodes. Populated terminal models still conduct.
            if part.empty and (part.component, part.ref) in terminals:
                continue
            for net, _, _ in part.contacts:
                graph[net].append(i)
                graph[i].append(net)
        return graph

    def route(self, graph, pair):
        """Retain alternative returns to the same NET, even for a same-NET measurement."""
        relevant = _between(graph, pair.start, pair.end)
        if not relevant:
            return Path(pair.start, pair.end, (pair.start, pair.end))
        nets = tuple(sorted(n for n in relevant if isinstance(n, str)))
        parts = tuple(self.parts[i] for i in sorted(v for v in relevant if isinstance(v, int)))
        errors = [part for part in parts if part.error]
        if errors:
            # Show the devices on the actual electrodes before other possible missing branches.
            ends = {pair.start, pair.end}
            errors.sort(key=lambda p: -sum(n in ends for n in {c[0] for c in p.contacts}))
            reason = " · ".join(f"{p.ref} · {p.error}" for p in errors[:3])
            if len(errors) > 3:
                reason += f" 외 {len(errors) - 3:,}개"
            return Path(pair.start, pair.end, tuple(sorted(ends)), tuple(errors[:3]), reason)
        return Path(pair.start, pair.end, nets, parts)


def _between(graph, start, end):
    """Cut off subtrees with only one contact and no terminal, including loops behind a bridge.

    The bipartite multigraph has one edge per physical pin. A second contact to the parent
    is a return path, so skip only the first. Iterative DFS also handles long resistor chains.
    """
    order = {start: 0}
    low = order.copy()
    stack = [(start, iter(graph[start]))]
    skipped = set()
    cuts = {}
    while stack:
        node, neighbors = stack[-1]
        other = next(neighbors, None)
        if other is None:
            stack.pop()
            if stack:
                parent = stack[-1][0]
                low[parent] = min(low[parent], low[node])
                if low[node] > order[parent] and order.get(end, -1) < order[node]:
                    cuts[order[node]] = len(order)
        elif other not in order:
            order[other] = low[other] = len(order)
            stack.append((other, iter(graph[other])))
        elif len(stack) > 1 and other == stack[-2][0] and node not in skipped:
            skipped.add(node)
        else:
            low[node] = min(low[node], order[other])
    if end not in order:
        return set()
    result = set()
    resume = 0
    for node, i in order.items():
        if i >= resume:
            if i in cuts:
                resume = cuts[i]
            else:
                result.add(node)
    return result


def assemble(board, data, path, settings, check, team, limit, progress, log, lumped):
    """Keep all package points distinct until pad, zero-ohm and electrode merges are known."""
    combined = Circuit()
    blocks = []
    stacked = False
    for i, net in enumerate(path.nets):
        check()
        if log:
            log(f"전체 경로 · {net} 도체 구성 {i + 1}/{len(path.nets)}")
        c = build(
            board,
            data,
            net,
            settings,
            check,
            team,
            limit,
            lambda part, i=i: progress((i + part) / len(path.nets)),
            log=log,
            lumped=lumped,
        )
        offset = combined.size
        for name in board.terminals.get(net, ()):
            if name in c.nodes:
                combined.nodes[net, name] = c.nodes[name] + offset
        if len(path.nets) == 1 and not path.parts:
            # A copper-only pair can reuse even a large compressed sheet without restacking it.
            c.nodes = combined.nodes
            c.counts.update(nets=1, parts=0)
            return c
        combined.size += c.size
        combined.notes.update(c.notes)
        combined.counts.update(c.counts)
        if c.graph is not None:
            stacked = True
            upper = triu(c.graph, k=1, format="coo")
            blocks.append((upper.row + offset, upper.col + offset, upper.data))
        else:
            c.edges[:, :2] += offset
            blocks.append(c.edges)
        del c
    shorts = DisjointSet()
    edges = []
    members = set(path.nets)
    for i, part in enumerate(path.parts):
        if i % 1024 == 0:
            check()
        pins = {}
        for net, node, pin in part.contacts:
            if net not in members:
                continue
            point = combined.nodes[net, node]
            first = pins.setdefault(pin, point)
            if first != point:
                shorts.add(first)
                shorts.add(point)
                shorts.merge(first, point)
        for a, b, ohm, _ in part.edges:
            for name in (a, b):
                if name not in pins:
                    pins[name] = combined.size
                    combined.size += 1
            u, v = pins[a], pins[b]
            if ohm == 0:
                shorts.add(u)
                shorts.add(v)
                shorts.merge(u, v)
            elif u != v:
                edges.append((u, v, 1.0 / ohm))
    combined.counts.update(parts=len({(p.component, p.ref) for p in path.parts}), nets=len(path.nets))
    blocks.append(np.asarray(edges, dtype=float).reshape(-1, 3))
    mapping = np.arange(combined.size, dtype=np.int32) if shorts else np.empty(0, dtype=np.int32)
    for node in shorts:
        mapping[node] = shorts[node]
    if shorts:
        combined.nodes = {k: int(mapping[v]) for k, v in combined.nodes.items()}
    if stacked or (lumped and combined.size > large.DIRECT_LIMIT):
        blocks = [b if isinstance(b, tuple) else large.compress(b, combined.size) for b in blocks]
        combined.graph = large.assemble(blocks, combined.size, mapping, check)
    else:
        if combined.size > limit.vertices:
            raise ValueError("전체 경로의 정점 수 한도 초과 · 메시 간격 또는 측정 모드를 확인하세요.")
        combined.edges = np.vstack(blocks)
        if shorts:
            ends = combined.edges[:, :2]
            ends[:] = mapping[ends.astype(np.intp)]
    return combined
