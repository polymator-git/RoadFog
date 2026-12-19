"""Several roads driven in one step of a search.

Within one forecast cell and time slot neither fog nor speed changes, and
inside a chain (``chains``) a route has no choice. A search can then price the
rest of the chain at once. Whenever the slot ends on the way, the roads lie in
several cells or a junction offers a choice, it goes road by road as usual.

Clocks are rounded to a microsecond per road, a hop only once, so results are
priced again road by road before they are reported.
"""

import math

from ..schemas import EdgeId
from ..travel_time import EPOCH, VisibilityTravelTime
from .arrays import GraphArrays
from .chains import NONE, Chains


def chains_of(context, *more) -> Chains:
    """The context's chains: every snapped road is an end, and so are those in ``more``."""
    arrays = GraphArrays.of(context.graph)
    ends = frozenset(arrays.edge_index[s.edge_id] for tiers in (context.origin_tiers, context.destination_tiers, more)
                     for tier in tiers for s in tier)
    key = ("chains", ends)
    if key not in context.shared:
        context.shared[key] = Chains(arrays, arrays.open_edges(context.policy),
                                     arrays.cell_groups(context.exposure.cell_deg)[0], context.fastest_seconds(), ends)
    return context.shared[key]


class Hops(dict):
    """Road id -> ``(free-flow seconds, metres, conditions, roads after it, last
    road)``, or ``None`` where the search must go road by road.

    ``conditions[slot - first_slot]`` is ``(slowness, exposure per second)`` of
    the cell, the latter ``None`` if unknown. Filled in as a search gets there."""

    @staticmethod
    def of(context) -> "Hops | None":
        field, travel = context.exposure, context.travel_time
        if not (getattr(field, "loaded", False) and field.linear and field.touched_in is context.graph
                and not context.timed_closures):
            return None
        if not (context._speeds is not None or (type(travel) is VisibilityTravelTime and travel.field is field)):
            return None
        if "hops" not in context.shared:
            context.shared["hops"] = Hops(context)
        return context.shared["hops"]

    def __init__(self, context):
        super().__init__()
        field, travel = context.exposure, context.travel_time
        self.arrays, self.chains = GraphArrays.of(context.graph), chains_of(context)
        self.static, self.only_cell = context.view.static, field.only_cell
        self.slot_s = field.slot_s
        covered = field.coverage()
        begins, self.ends = ((c - EPOCH).total_seconds() for c in covered)
        self.first_slot = math.floor(begins / self.slot_s)
        self.slots = range(self.first_slot, math.floor(self.ends / self.slot_s) + 1)
        self.free = context.fastest_seconds()
        self.factor = None if context._speeds is not None else travel._factor
        self.rate_at = field.rate_at
        self.cells: dict = {}

    def conditions(self, cell) -> list:
        known = self.cells.get(cell)
        if known is None:
            known = self.cells[cell] = [
                (1.0 if self.factor is None else 1.0 / self.factor(cell, slot), self.rate_at(cell, slot))
                for slot in self.slots]
        return known

    def __missing__(self, eid: EdgeId):
        self[eid] = hop = self._make(eid)
        return hop

    def _make(self, eid: EdgeId):
        arrays, after = self.arrays, self.chains.after
        road = arrays.edge_index[eid]
        edge = arrays.edge_at(road)
        cell = self.only_cell(edge)
        if cell is None or self.chains.chain[road] == NONE:
            return None
        seconds, metres, roads = float(self.free[road]), edge.length_m, []
        while True:
            road = int(after[road])
            if road == NONE:
                break
            following = arrays.edge_at(road)
            exits = self.static.successors(edge)
            if len(exits) != 1 or exits[0].id != following.id:
                break
            edge = following
            seconds += float(self.free[road])
            metres += edge.length_m
            roads.append(edge.id)
        return seconds, metres, self.conditions(cell), tuple(roads), edge
