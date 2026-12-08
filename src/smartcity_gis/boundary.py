"""Study-boundary helpers: reproduce a collection cut at the boundary.

The walkability score treats every facility it is given as reachable, so the
area the inputs were *collected* over decides how edge cells score. These
helpers rebuild the inputs of a narrower collection from a wider one, so the
effect of collecting beyond the study area can be measured cell by cell.

Three ways of cutting the road graph to an ``area``:

``"previous_collector"``
    What the unbuffered Overpass collector returned: every way that intersects
    the area (``way(bbox)``) with all of its nodes (``(._;>;)``). Needs the OSM
    way IDs on each edge (``ways`` edge attribute: every way containing the
    segment, since a shared segment comes back with either way); see
    :func:`clip_inputs`.
``"crossing_edges"``
    Every edge with at least one end inside the area. Used when way IDs are
    not available; it keeps the first segment past the boundary but not the
    rest of the way.
``"induced"``
    Only edges with both ends inside: the graph is cut exactly at the
    boundary. Stricter than any collector ever was.

In every mode facilities are kept only inside the area, as the unbuffered
collector did.
"""

from __future__ import annotations

from typing import Literal

import geopandas as gpd
import networkx as nx
import numpy as np
from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry

from smartcity_gis.geometry import METRIC_CRS

ClipMode = Literal["previous_collector", "crossing_edges", "induced"]

__all__ = ["ClipMode", "clip_inputs", "distance_to_boundary", "has_way_ids"]


def has_way_ids(graph: nx.Graph) -> bool:
    """True when every edge carries the OSM way it came from."""
    return graph.number_of_edges() > 0 and all(
        data.get("ways") for _, _, data in graph.edges(data=True)
    )


def _node_points(graph: nx.Graph) -> tuple[list, gpd.GeoSeries]:
    ids = list(graph.nodes)
    points = gpd.GeoSeries(
        gpd.points_from_xy(
            [graph.nodes[i]["x"] for i in ids], [graph.nodes[i]["y"] for i in ids]
        ),
        crs=4326,
    ).to_crs(METRIC_CRS)
    return ids, points


def clip_inputs(
    pois: gpd.GeoDataFrame,
    graph: nx.Graph,
    area: BaseGeometry,
    mode: ClipMode = "previous_collector",
) -> tuple[gpd.GeoDataFrame, nx.Graph]:
    """Facilities and road graph as a collection limited to ``area`` would have had them.

    Args:
        pois: facilities (any CRS).
        graph: walk graph with ``x``/``y`` (WGS84) on nodes; ``ways`` on edges
            for ``mode="previous_collector"``.
        area: polygon in ``METRIC_CRS``.
        mode: how roads are cut; see the module docstring.

    Raises:
        ValueError: ``previous_collector`` was asked for but edges lack way IDs.
    """
    inside_pois = pois.loc[pois.to_crs(METRIC_CRS).within(area).to_numpy()]
    ids, points = _node_points(graph)
    inside = {i for i, ok in zip(ids, points.within(area), strict=True) if ok}

    if mode == "induced":
        return inside_pois, nx.Graph(graph.subgraph(inside))
    if mode == "crossing_edges":
        edges = [(a, b) for a, b in graph.edges if a in inside or b in inside]
    elif mode == "previous_collector":
        if not has_way_ids(graph):
            raise ValueError("previous_collector needs an OSM way ID on every edge")
        xy = dict(zip(ids, points, strict=True))
        selected: set = set()
        for a, b, data in graph.edges(data=True):
            if selected.issuperset(data["ways"]):
                continue
            if a in inside or b in inside or LineString([xy[a], xy[b]]).intersects(area):
                selected.update(data["ways"])
        # 공유 구간은 그 구간을 가진 way 중 하나라도 선택되면 남는다.
        edges = [
            (a, b) for a, b, data in graph.edges(data=True)
            if not selected.isdisjoint(data["ways"])
        ]
    else:
        raise ValueError(f"Unknown clip mode: {mode}")

    clipped = nx.Graph(graph.edge_subgraph(edges))
    clipped.add_nodes_from((i, graph.nodes[i]) for i in inside)
    return inside_pois, clipped


def distance_to_boundary(cells: gpd.GeoDataFrame, area: BaseGeometry) -> np.ndarray:
    """Distance in metres from each cell centroid to the edge of ``area`` (METRIC_CRS)."""
    centroids = cells.to_crs(METRIC_CRS).geometry.centroid
    return centroids.distance(area.exterior).to_numpy(dtype=float)
