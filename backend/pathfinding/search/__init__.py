"""Route search algorithms.

``static``: time-independent Dijkstra and A* (baseline routes).
``reference``: slow oracles (NetworkX, exhaustive route enumeration and
exact Pareto frontiers) used to verify them on small graphs.
``context``: state shared by searches over one journey (snaps, feasibility,
lower bounds, exposure cache).
``time_dependent``: labels with exact arrival times, for costs that depend on
when each road is entered (fog exposure, timed closures).
``multiobjective``: Pareto search over (drive time, distance, exposure).
Route candidates built on these live in ``pathfinding.alternatives``.
"""
