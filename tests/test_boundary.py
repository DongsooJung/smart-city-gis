"""smartcity_gis.boundary: 버퍼 없던 수집기 재현과 경계 거리."""

import geopandas as gpd
import networkx as nx
import numpy as np
import pytest
from shapely.geometry import Point, box

from smartcity_gis.boundary import clip_inputs, distance_to_boundary, has_way_ids
from smartcity_gis.geometry import METRIC_CRS

# 연구 범위: 경도 127.030–127.045. 노드 0,1은 안, 2,3은 밖.
LONS = [127.040, 127.041, 127.050, 127.060]


def _graph(ways=True):
    graph = nx.Graph()
    for i, lon in enumerate(LONS):
        graph.add_node(i, x=lon, y=37.49)
    graph.add_node(10, x=127.050, y=37.495)
    graph.add_node(11, x=127.060, y=37.495)
    # way 7: 0-1-2-3 (경계를 가로지름), way 8: 10-11 (완전히 밖)
    for a, b, way in [(0, 1, 7), (1, 2, 7), (2, 3, 7), (10, 11, 8)]:
        graph.add_edge(a, b, length=1.0, ways=(way,) if ways else ())
    return graph


def _area(west=127.03, east=127.045):
    return gpd.GeoSeries([box(west, 37.48, east, 37.50)], crs=4326).to_crs(METRIC_CRS).iloc[0]


POIS = gpd.GeoDataFrame(
    {"category": ["cafe", "cafe"]},
    geometry=[Point(127.0405, 37.49), Point(127.055, 37.49)],
    crs=4326,
)


def test_previous_collector_keeps_whole_ways_that_touch_the_area():
    pois, graph = clip_inputs(POIS, _graph(), _area(), "previous_collector")
    assert len(pois) == 1
    assert set(map(frozenset, graph.edges)) == {frozenset(e) for e in [(0, 1), (1, 2), (2, 3)]}


def test_crossing_edges_keeps_only_the_first_segment_past_the_edge():
    _, graph = clip_inputs(POIS, _graph(), _area(), "crossing_edges")
    assert set(map(frozenset, graph.edges)) == {frozenset(e) for e in [(0, 1), (1, 2)]}


def test_induced_cuts_exactly_at_the_boundary():
    _, graph = clip_inputs(POIS, _graph(), _area(), "induced")
    assert set(map(frozenset, graph.edges)) == {frozenset((0, 1))}


def test_way_crossing_the_area_without_a_node_inside_is_kept():
    # 노드 1(127.041)과 2(127.050) 사이에만 걸치는 좁은 범위: 노드는 없고 선분만 지난다
    _, graph = clip_inputs(POIS, _graph(), _area(127.043, 127.045), "previous_collector")
    assert graph.number_of_edges() == 3


def test_previous_collector_requires_way_ids():
    graph = _graph(ways=False)
    assert not has_way_ids(graph)
    with pytest.raises(ValueError, match="way ID"):
        clip_inputs(POIS, graph, _area(), "previous_collector")


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError, match="Unknown clip mode"):
        clip_inputs(POIS, _graph(), _area(), "sideways")


def test_distance_to_boundary_is_measured_from_the_centroid():
    area = box(0, 0, 1000, 1000)
    cells = gpd.GeoDataFrame(geometry=[box(0, 0, 100, 100), box(450, 450, 550, 550)], crs=METRIC_CRS)
    assert np.allclose(distance_to_boundary(cells, area), [50, 500])


def test_shared_segment_survives_when_any_of_its_ways_is_selected():
    # Codex 리뷰(PR #18) 사례: 경계 밖 구간 2-3을 밖에만 있는 way 9와 경계 횡단 way 7이 공유.
    # way 7을 받으면 2-3도 함께 오므로 남아야 하고, way 9만의 구간 3-20은 빠져야 한다.
    graph = _graph()
    graph.edges[2, 3]["ways"] = (9, 7)
    graph.add_node(20, x=127.070, y=37.49)
    graph.add_edge(3, 20, length=1.0, ways=(9,))
    _, clipped = clip_inputs(POIS, graph, _area(), "previous_collector")
    assert clipped.has_edge(2, 3)
    assert not clipped.has_edge(3, 20)
