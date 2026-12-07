"""robustness_analysis._clip_inputs: 이전 수집기 재현(경계 횡단 간선 유지)."""

import importlib.util
import sys
from pathlib import Path

import geopandas as gpd
import networkx as nx
from shapely.geometry import Point, box

from smartcity_gis.geometry import METRIC_CRS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("robustness_analysis", ROOT / "scripts/robustness_analysis.py")
ra = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ra)


def _inputs():
    # 경도 127.040(안) - 127.041(안) - 127.050(밖) - 127.060(밖)
    graph = nx.Graph()
    for i, lon in enumerate([127.040, 127.041, 127.050, 127.060]):
        graph.add_node(i, x=lon, y=37.49)
    graph.add_edges_from([(0, 1), (1, 2), (2, 3)], length=1.0)
    pois = gpd.GeoDataFrame(
        {"category": ["cafe", "cafe"]},
        geometry=[Point(127.0405, 37.49), Point(127.055, 37.49)],
        crs=4326,
    )
    area = gpd.GeoSeries([box(127.03, 37.48, 127.045, 37.50)], crs=4326).to_crs(METRIC_CRS).iloc[0]
    return pois, graph, area


def test_previous_collector_keeps_the_edge_that_crosses_the_boundary():
    pois, graph, area = _inputs()
    kept_pois, clipped = ra._clip_inputs(pois, graph, area, keep_crossing_edges=True)
    assert len(kept_pois) == 1
    assert set(clipped.edges) == {(0, 1), (1, 2)}


def test_induced_clipping_drops_the_crossing_edge():
    pois, graph, area = _inputs()
    _, clipped = ra._clip_inputs(pois, graph, area)
    assert set(clipped.edges) == {(0, 1)}
