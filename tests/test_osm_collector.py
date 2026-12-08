"""Overpass 수집기 단위 테스트.

검증 축은 네 가지다.

1. **태그 → 카테고리 매핑** — 대시보드 지표의 분모가 되는 규칙.
2. **응답 병합** — 인접 bbox가 같은 노드·way를 두 번 돌려줘도 값이 변하지 않는다.
3. **장애조치·재시도** — 2026-12-02 `Refresh OSM dashboard data` 실패
   (`curl: (7) Failed to connect to overpass-api.de port 443`)의 재발 방지.
   연결 실패 → 다음 미러, 429 → `Retry-After` 존중, 4xx → 즉시 중단.
4. **원자적 발행** — 어느 단계에서 실패해도 직전에 공개된 스냅샷은 그대로 남는다.
"""

import hashlib
import importlib.util
import io
import json
import math
import shutil
import subprocess
import sys
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

SPEC = importlib.util.spec_from_file_location(
    "collector", Path(__file__).resolve().parents[1] / "scripts/fetch_osm_data.py"
)
m = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = m  # dataclass가 문자열 타입 힌트를 해석하려면 모듈 등록이 필요하다
SPEC.loader.exec_module(m)


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def xml(body: str) -> ET.Element:
    """meta가 없는 최소 응답 (파싱 함수 전용)."""
    return ET.fromstring("<osm>" + body + "</osm>")


def valid_xml(body: str = "", osm_base: str = "2026-12-01T00:00:00Z") -> ET.Element:
    """request_map 검증을 통과하는 응답."""
    return ET.fromstring(f'<osm version="0.6"><meta osm_base="{osm_base}"/>{body}</osm>')


NODE_CAFE = '<node id="1" lon="127.04" lat="37.49"><tag k="amenity" v="cafe"/></node>'
NODE_CAFE_TWIN = '<node id="2" lon="127.04" lat="37.49"><tag k="amenity" v="cafe"/></node>'
NODE_OUTSIDE = '<node id="3" lon="128" lat="37.49"><tag k="amenity" v="cafe"/></node>'
WAY_FOOTWAY = (
    '<node id="11" lon="127.04" lat="37.49"/><node id="12" lon="127.041" lat="37.49"/>'
    '<way id="17"><nd ref="11"/><nd ref="12"/><tag k="highway" v="footway"/></way>'
)
RECEIPT = {"receivedAt": "2026-12-06T00:00:00Z", "endpoint": "https://example.test/1"}


def response(status: int, body: bytes = b"", **headers: str) -> m.HttpResponse:
    return m.HttpResponse(status=status, body=body, headers=headers)


def ok_xml() -> m.HttpResponse:
    return response(200, ET.tostring(valid_xml(NODE_CAFE + WAY_FOOTWAY)))


class Recorder:
    """transport 대역. 호출 순서대로 응답하거나 예외를 던진다."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, endpoint: str, payload: bytes, timeout: float) -> m.HttpResponse:
        self.calls.append((endpoint, payload, timeout))
        result = self.results[len(self.calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result


class SleepRecorder:
    def __init__(self):
        self.delays = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


# ----------------------------------------------------------------------
# 1. 태그 → 카테고리
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ({"amenity": "cafe"}, "cafe"),
        ({"amenity": "fast_food"}, "restaurant"),
        ({"amenity": "restaurant"}, "restaurant"),
        ({"amenity": "kindergarten"}, "school"),
        ({"amenity": "university"}, "school"),
        ({"amenity": "pharmacy"}, "hospital"),
        ({"amenity": "clinic"}, "hospital"),
        ({"amenity": "library"}, "library"),
        ({"leisure": "playground"}, "park"),
        ({"railway": "subway_entrance"}, "subway"),
        ({"railway": "station"}, "subway"),
        ({"highway": "bus_stop"}, "bus_stop"),
        ({"public_transport": "platform"}, "bus_stop"),
        ({"shop": "supermarket"}, "grocery"),
        ({"shop": "convenience"}, "grocery"),
        ({"shop": "clothes"}, "shopping"),
        ({"amenity": "bank"}, None),
        ({"highway": "primary"}, None),
        ({}, None),
    ],
)
def test_category_mapping(tags, expected):
    assert m.category(tags) == expected


def test_amenity_wins_over_shop_when_both_present():
    """편의점 겸 카페처럼 태그가 겹치면 대분류(amenity)를 먼저 쓴다."""
    assert m.category({"amenity": "cafe", "shop": "convenience"}) == "cafe"


def test_tags_of_returns_key_value_pairs():
    element = xml(
        '<node id="9"><tag k="name" v="역삼역"/><tag k="railway" v="station"/></node>'
    ).find("node")
    assert element is not None
    assert m.tags_of(element) == {"name": "역삼역", "railway": "station"}


# ----------------------------------------------------------------------
# 2. 응답 병합
# ----------------------------------------------------------------------
def test_colocated_distinct_nodes_survive_but_duplicate_responses_and_outside_points_do_not():
    payload = xml(NODE_CAFE + NODE_CAFE_TWIN + NODE_OUTSIDE)
    result = m.pois([payload, payload])
    assert [f["properties"]["osm_id"] for f in result["features"]] == ["1", "2"]


def test_poi_keeps_name_and_category():
    payload = xml(
        '<node id="5" lon="127.05" lat="37.50"><tag k="amenity" v="cafe"/><tag k="name" v="스타벅스 강남"/></node>'
    )
    feature = m.pois([payload])["features"][0]
    assert feature["properties"] == {
        "osm_id": "5",
        "osm_type": "node",
        "category": "cafe",
        "name": "스타벅스 강남",
        "in_study_area": True,
    }
    assert feature["geometry"]["coordinates"] == [127.05, 37.50]


def test_conflicting_nodes_are_not_silently_reconciled():
    with pytest.raises(ValueError, match="Conflicting node"):
        m.pois([xml(NODE_CAFE), xml(NODE_CAFE.replace("127.04", "127.05"))])


def test_border_ways_and_reverse_edges_are_deduplicated_without_changing_lengths():
    result = m.graph([xml(WAY_FOOTWAY), xml(WAY_FOOTWAY)])
    assert len(result["nodes"]) == 2
    assert len(result["edges"]) == 1
    # 0.001° 경도 차 @ 위도 37.49 ≈ 88m
    assert 80 < result["edges"][0][2] < 100
    # 4번째 값은 OSM way ID: 버퍼 없는 수집을 재현할 때 쓴다
    assert result["edges"][0][3] == [17]


def test_segment_shared_by_two_ways_records_both():
    payload = xml(
        '<node id="1" lon="127.04" lat="37.49"/><node id="2" lon="127.041" lat="37.49"/>'
        '<node id="3" lon="127.042" lat="37.49"/>'
        '<way id="7"><nd ref="1"/><nd ref="2"/><tag k="highway" v="footway"/></way>'
        '<way id="8"><nd ref="3"/><nd ref="2"/><nd ref="1"/><tag k="highway" v="residential"/></way>'
    )
    edges = {tuple(sorted(e[:2])): e[3] for e in m.graph([payload])["edges"]}
    assert sorted(edges[(1, 2)]) == [7, 8]
    assert edges[(2, 3)] == [8]


def test_unknown_highway_types_are_not_walk_edges():
    payload = xml(
        '<node id="1" lon="127.04" lat="37.49"/><node id="2" lon="127.041" lat="37.49"/>'
        '<way id="7"><nd ref="1"/><nd ref="2"/><tag k="highway" v="motorway"/></way>'
    )
    assert m.graph([payload])["edges"] == []


def test_incomplete_way_names_the_offending_way():
    payload = xml(
        '<node id="1" lon="127.04" lat="37.49"/>'
        '<way id="7"><nd ref="1"/><nd ref="2"/><tag k="highway" v="footway"/></way>'
    )
    with pytest.raises(ValueError, match="way 7"):
        m.graph([payload])


def test_zero_length_edges_are_dropped():
    payload = xml(
        '<node id="1" lon="127.04" lat="37.49"/><node id="2" lon="127.04" lat="37.49"/>'
        '<way id="7"><nd ref="1"/><nd ref="2"/><tag k="highway" v="footway"/></way>'
    )
    assert m.graph([payload])["edges"] == []


def test_build_query_covers_every_selector_and_the_requested_box():
    query = m.build_query("37.5,127.0,37.6,127.1")
    for fragment in (
        "amenity~",
        "leisure~",
        "railway~",
        "highway=bus_stop",
        "public_transport=platform",
        "shop",
        "out meta",
    ):
        assert fragment in query
    assert "node(37.5,127.0,37.6,127.1)" in query
    assert "way(37.5,127.0,37.6,127.1)" in query


# ----------------------------------------------------------------------
# 3. 장애조치 · 재시도
# ----------------------------------------------------------------------
def test_first_endpoint_success_records_receipt_hash():
    transport = Recorder(ok_xml())
    outcome = m.fetch_overpass(
        "37.5,127.0,37.6,127.1", endpoints=("https://a",), transport=transport
    )

    assert outcome.body.startswith(b"<osm")
    assert outcome.receipt["endpoint"] == "https://a"
    assert outcome.receipt["attempt"] == 1
    assert len(outcome.receipt["sha256"]) == 64


def test_connection_refusal_fails_over_to_next_mirror():
    """2026-12-02 실패 형태: 첫 엔드포인트 연결 거부 → 두 번째 미러가 응답."""
    transport = Recorder(
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")), ok_xml()
    )
    sleep = SleepRecorder()

    outcome = m.fetch_overpass(
        "37.5,127.0,37.6,127.1",
        endpoints=("https://down.test", "https://up.test"),
        policy=m.RetryPolicy(max_attempts=4, base_delay=1.0, jitter=0.0),
        transport=transport,
        sleep=sleep,
    )

    assert outcome.receipt["endpoint"] == "https://up.test"
    assert [a["outcome"] for a in outcome.receipt["attempts"]] == ["connection-error", "ok"]
    assert sleep.delays == [1.0]


def test_curl_style_timeout_is_retryable():
    transport = Recorder(TimeoutError("timed out"), ok_xml())
    outcome = m.fetch_overpass(
        "37.5,127.0,37.6,127.1",
        endpoints=("https://a", "https://b"),
        policy=m.RetryPolicy(max_attempts=2, base_delay=0.0, jitter=0.0),
        transport=transport,
        sleep=lambda _: None,
    )
    assert outcome.receipt["attempt"] == 2


def test_html_error_page_with_200_fails_over_to_next_mirror():
    """미러가 200 + HTML 오류 페이지(예: OSM3S runtime error)를 돌려주는 경우.

    2026-12-06 로컬 검증에서 overpass.kumi.systems·overpass.private.coffee가
    `200`과 함께 `OSM3S Response ... runtime error: open64` HTML을 반환했다.
    본문 검증이 fetch 단계에 있어야 다음 미러로 넘어간다.
    """
    html_body = (
        b'<?xml version="1.0"?>\n<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml">'
        b"<body><p>Error: runtime error: open64: 2 No such file or directory</p></body></html>"
    )
    transport = Recorder(response(200, html_body), ok_xml())

    outcome = m.fetch_overpass(
        "37.5,127.0,37.6,127.1",
        endpoints=("https://broken.test", "https://good.test"),
        policy=m.RetryPolicy(max_attempts=3, base_delay=0.0, jitter=0.0),
        transport=transport,
        sleep=lambda _: None,
    )

    assert outcome.receipt["endpoint"] == "https://good.test"
    assert [a["outcome"] for a in outcome.receipt["attempts"]] == ["invalid-payload", "ok"]
    assert outcome.root.tag == "osm"


def test_rate_limit_honours_retry_after_header():
    transport = Recorder(response(429, b"slow down", **{"retry-after": "30"}), ok_xml())
    sleep = SleepRecorder()

    m.fetch_overpass(
        "37.5,127.0,37.6,127.1",
        endpoints=("https://a",),
        policy=m.RetryPolicy(max_attempts=2, base_delay=1.0, jitter=0.0),
        transport=transport,
        sleep=sleep,
    )

    assert sleep.delays == [30.0]


def test_retry_after_is_capped_by_max_delay():
    transport = Recorder(response(503, b"", **{"retry-after": "900"}), ok_xml())
    sleep = SleepRecorder()

    m.fetch_overpass(
        "37.5,127.0,37.6,127.1",
        endpoints=("https://a",),
        policy=m.RetryPolicy(max_attempts=2, base_delay=1.0, max_delay=60.0),
        transport=transport,
        sleep=sleep,
    )

    assert sleep.delays == [60.0]


def test_empty_200_body_is_retried_not_fatal():
    transport = Recorder(response(200, b""), ok_xml())
    outcome = m.fetch_overpass(
        "37.5,127.0,37.6,127.1",
        endpoints=("https://a",),
        policy=m.RetryPolicy(max_attempts=2, base_delay=0.0, jitter=0.0),
        transport=transport,
        sleep=lambda _: None,
    )
    assert outcome.receipt["attempts"][0]["outcome"] == "empty-body"


def test_bad_query_fails_fast_instead_of_retrying_every_mirror():
    transport = Recorder(response(400, b"parse error"))
    sleep = SleepRecorder()

    with pytest.raises(m.OverpassQueryRejected, match="HTTP 400"):
        m.fetch_overpass(
            "37.5,127.0,37.6,127.1",
            endpoints=("https://a", "https://b", "https://c"),
            policy=m.RetryPolicy(max_attempts=6),
            transport=transport,
            sleep=sleep,
        )

    assert len(transport.calls) == 1
    assert sleep.delays == []


def test_exhausted_attempts_raise_with_attempt_count():
    transport = Recorder(*[response(504, b"gateway timeout")] * 3)

    with pytest.raises(m.OverpassUnavailable, match="3 Overpass attempts"):
        m.fetch_overpass(
            "37.5,127.0,37.6,127.1",
            endpoints=("https://a", "https://b"),
            policy=m.RetryPolicy(max_attempts=3, base_delay=0.0, jitter=0.0),
            transport=transport,
            sleep=lambda _: None,
        )


def test_attempts_rotate_across_all_mirrors():
    transport = Recorder(*([response(502, b"")] * 4))
    with pytest.raises(m.OverpassUnavailable):
        m.fetch_overpass(
            "37.5,127.0,37.6,127.1",
            endpoints=("https://a", "https://b"),
            policy=m.RetryPolicy(max_attempts=4, base_delay=0.0, jitter=0.0),
            transport=transport,
            sleep=lambda _: None,
        )
    assert [call[0] for call in transport.calls] == [
        "https://a",
        "https://b",
        "https://a",
        "https://b",
    ]


def test_retry_policy_rejects_impossible_settings():
    with pytest.raises(ValueError):
        m.RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        m.RetryPolicy(jitter=1.0)
    assert m.RetryPolicy(base_delay=0, jitter=0).delay_for(5) == 0.0


# ----------------------------------------------------------------------
# 4. 응답 검증 · 원자적 발행
# ----------------------------------------------------------------------
def test_missing_osm_base_is_rejected():
    with pytest.raises(ValueError, match="timestamp"):
        m.validate_osm_payload(b"<osm><node id='1'/><way id='2'/></osm>")


def test_server_remark_is_rejected():
    body = b'<osm><meta osm_base="x"/><remark>runtime error: Query timed out</remark><node id="1"/><way id="2"/></osm>'
    with pytest.raises(ValueError, match="remark"):
        m.validate_osm_payload(body)


def test_non_osm_root_and_broken_xml_are_rejected():
    with pytest.raises(ValueError, match="root element"):
        m.validate_osm_payload(b"<html></html>")
    with pytest.raises(ValueError, match="unparseable"):
        m.validate_osm_payload(b"<osm><meta")


def test_snapshot_without_edges_is_not_published():
    with pytest.raises(ValueError, match="no road edges"):
        m._validate_snapshot(
            {"features": [{"geometry": {"coordinates": [1.0, 2.0]}}]}, {"nodes": {}, "edges": []}
        )


def test_request_map_writes_payload_and_receipt():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        root, receipt = m.request_map(
            "37.5,127.0,37.6,127.1",
            folder,
            endpoints=("https://a",),
            transport=Recorder(ok_xml()),
        )
        assert root.tag == "osm"
        assert receipt["osmBaseTimestamp"] == "2026-12-01T00:00:00Z"
        assert (folder / "37.5_127.0_37.6_127.1.osm.xml").exists()
        saved = json.loads((folder / "37.5_127.0_37.6_127.1.receipt.json").read_text())
        assert saved["endpoint"] == "https://a"


def test_request_map_failure_writes_failure_record_and_raises():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        with pytest.raises(m.OverpassUnavailable):
            m.request_map(
                "37.5,127.0,37.6,127.1",
                folder,
                endpoints=("https://a",),
                policy=m.RetryPolicy(max_attempts=1),
                transport=Recorder(urllib.error.URLError("refused")),
            )
        record = json.loads((folder / "37.5_127.0_37.6_127.1.failure.json").read_text())
        assert "refused" in record["error"]
        assert not (folder / "37.5_127.0_37.6_127.1.osm.xml").exists()


def test_failed_partial_collection_leaves_previous_published_inputs_untouched():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        old = folder / "metadata.json"
        old.write_text(json.dumps({"fetchedAt": "2026-08-27"}))
        before = old.read_bytes()

        with (
            patch.object(m, "OUT", folder),
            patch.object(
                m,
                "request_map",
                # 첫 타일만 성공하고, 둘째 타일은 분할한 조각까지 모두 실패한다
                side_effect=[(valid_xml(NODE_CAFE + WAY_FOOTWAY), RECEIPT)]
                + [m.OverpassUnavailable("source failed")] * 50,
            ),
            patch("sys.argv", ["fetch_osm_data.py", "--source", "overpass", "--raw-dir", str(folder / "raw")]),
        ):
            assert m.main() == 1

        assert old.read_bytes() == before
        assert not (folder / "gangnam_pois.geojson").exists()


def test_successful_run_publishes_three_files_and_metadata():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        payload = valid_xml(NODE_CAFE + WAY_FOOTWAY)
        with (
            patch.object(m, "OUT", folder),
            patch.object(m, "request_map", return_value=(payload, RECEIPT)),
            patch("sys.argv", ["fetch_osm_data.py", "--source", "overpass", "--raw-dir", str(folder / "raw")]),
        ):
            assert m.main() == 0

        meta = json.loads((folder / "metadata.json").read_text())
        assert meta["poiCount"] == 1
        assert meta["studyPoiCount"] == 1
        assert meta["contextBufferM"] == m.CONTEXT_BUFFER_M
        assert meta["collectionBbox"] == m.COLLECTION_BBOX
        assert meta["edgeCount"] == 1
        # 4개 bbox 각각의 영수증이 남는다 (여기서는 같은 대역 응답을 재사용)
        assert len(meta["sourceResponses"]) == len(m.ROAD_BBOXES)
        assert meta["sourceResponses"][0] == RECEIPT
        pois_doc = json.loads((folder / "gangnam_pois.geojson").read_text())
        assert pois_doc["type"] == "FeatureCollection"
        graph_doc = json.loads((folder / "gangnam_walk_graph.json").read_text())
        assert len(graph_doc["edges"]) == 1


def test_endpoint_list_can_be_overridden_from_cli():
    args = m.parse_args(["--endpoints", "https://x,https://y", "--attempts", "3"])
    assert m._split_endpoints(args.endpoints) == ("https://x", "https://y")
    assert m._split_endpoints(None) == m.DEFAULT_ENDPOINTS
    assert args.attempts == 3


# ----------------------------------------------------------------------
# 5. 가장자리 효과 보정: 연구 범위 밖 버퍼 수집
# ----------------------------------------------------------------------
def _box(bbox):
    return tuple(map(float, bbox.split(",")))


def test_collection_bbox_covers_study_area_plus_full_buffer_on_every_side():
    s, w, n, e = _box(m.BBOX)
    cs, cw, cn, ce = _box(m.COLLECTION_BBOX)
    buffer = m.CONTEXT_BUFFER_M
    assert (s - cs) * m._M_PER_DEG_LAT >= buffer
    assert (cn - n) * m._M_PER_DEG_LAT >= buffer
    # 경도 1°는 북쪽 끝에서 가장 짧다: 그곳에서도 버퍼가 유지되어야 한다
    m_per_lon = m._M_PER_DEG_LAT * math.cos(math.radians(cn))
    assert (w - cw) * m_per_lon >= buffer
    assert (ce - e) * m_per_lon >= buffer
    # 과도하게 넓히지 않는다 (반올림 0.001° ≈ 110m 이내 여유)
    assert (s - cs) * m._M_PER_DEG_LAT < buffer + 200


def test_buffer_matches_the_farthest_distance_the_score_uses():
    from smartcity_gis.walkability import DECAY_DISTANCES

    assert max(DECAY_DISTANCES.values()) <= m.CONTEXT_BUFFER_M


def test_tiles_partition_the_collection_bbox_without_gaps_or_oversize():
    tiles = [_box(t) for t in m.ROAD_BBOXES]
    cs, cw, cn, ce = _box(m.COLLECTION_BBOX)
    assert min(t[0] for t in tiles) == cs and max(t[2] for t in tiles) == cn
    assert min(t[1] for t in tiles) == cw and max(t[3] for t in tiles) == ce
    for t in tiles:
        assert t[2] - t[0] <= m.MAX_TILE_DEG[0] + 1e-9
        assert t[3] - t[1] <= m.MAX_TILE_DEG[1] + 1e-9
    # 인접 타일은 경계를 정확히 공유한다 (빈틈 없음)
    lats = sorted({t[0] for t in tiles} | {t[2] for t in tiles})
    lons = sorted({t[1] for t in tiles} | {t[3] for t in tiles})
    assert len(tiles) == (len(lats) - 1) * (len(lons) - 1)


def test_tile_bbox_keeps_an_already_small_box_whole():
    assert m.tile_bbox("37.500,127.000,37.510,127.010") == ["37.500,127.000,37.510,127.010"]


@pytest.mark.parametrize("bbox", ["37.5,127.0,37.5,127.1", "37.6,127.0,37.5,127.1"])
def test_degenerate_bbox_is_rejected(bbox):
    with pytest.raises(ValueError, match="Degenerate"):
        m.expand_bbox(bbox, 100)


def test_buffer_pois_are_kept_but_flagged_outside_the_study_area():
    s, w, n, e = _box(m.BBOX)
    cs, cw, cn, ce = _box(m.COLLECTION_BBOX)
    inside = f'<node id="1" lon="{(w + e) / 2}" lat="{(s + n) / 2}"><tag k="amenity" v="cafe"/></node>'
    buffer = f'<node id="2" lon="{(cw + w) / 2}" lat="{(s + n) / 2}"><tag k="shop" v="bakery"/></node>'
    beyond = f'<node id="3" lon="{cw - 0.01}" lat="{(s + n) / 2}"><tag k="amenity" v="cafe"/></node>'
    on_edge = f'<node id="4" lon="{e}" lat="{n}"><tag k="amenity" v="cafe"/></node>'
    result = m.pois([xml(inside + buffer + beyond + on_edge)])
    flags = {f["properties"]["osm_id"]: f["properties"]["in_study_area"] for f in result["features"]}
    assert flags == {"1": True, "2": False, "4": True}


# ----------------------------------------------------------------------
# 6. 무거운 타일 분할 재시도 (2026-12-07 504 Gateway Time-out 대응)
# ----------------------------------------------------------------------
def _fake_fetch(heavy: set[str]):
    calls: list[tuple[str, int]] = []

    def fetch(bbox, attempts):
        calls.append((bbox, attempts))
        if bbox in heavy:
            raise m.OverpassUnavailable("HTTPError: Gateway Time-out")
        return valid_xml(NODE_CAFE), {"bbox": bbox}

    return fetch, calls


def test_split_bbox_quarters_and_keeps_outer_edges():
    parent = "37.517,127.050,37.535,127.075"
    children = m.split_bbox(parent)
    assert len(children) == 4
    boxes = [_box(c) for c in children]
    assert min(b[0] for b in boxes) == 37.517 and max(b[2] for b in boxes) == 37.535
    assert min(b[1] for b in boxes) == 127.050 and max(b[3] for b in boxes) == 127.075


def test_heavy_tile_is_quartered_instead_of_aborting_the_whole_refresh():
    heavy = "37.517,127.050,37.535,127.075"
    fetch, calls = _fake_fetch({heavy})
    results = m.fetch_tiles(["37.465,127.001,37.483,127.026", heavy], fetch, max_attempts=8)
    fetched = [receipt["bbox"] for _, receipt in results]
    assert fetched[0] == "37.465,127.001,37.483,127.026"
    assert sorted(fetched[1:]) == sorted(m.split_bbox(heavy))
    # 분할 전에는 짧게(3회) 시도해 시간을 아낀다
    assert calls[1] == (heavy, m.ATTEMPTS_BEFORE_SPLIT)


def test_last_split_level_gets_full_attempts_and_then_aborts():
    root = "37.517,127.050,37.535,127.075"
    level1 = m.split_bbox(root)
    level2 = m.split_bbox(level1[0])
    fetch, calls = _fake_fetch({root, level1[0], *level2})
    with pytest.raises(m.OverpassUnavailable):
        m.fetch_tiles([root], fetch, max_attempts=8, max_depth=2)
    assert (level2[0], 8) in calls


def test_rejected_query_is_not_split():
    def fetch(bbox, attempts):
        raise m.OverpassQueryRejected("400 bad query")

    with pytest.raises(m.OverpassQueryRejected):
        m.fetch_tiles(["37.5,127.0,37.51,127.01"], fetch)


def test_client_timeout_outlasts_the_server_query_budget():
    assert f"[timeout:{m.QUERY_TIMEOUT_S}]" in m.build_query("37.5,127.0,37.6,127.1")
    assert m.parse_args([]).timeout > m.QUERY_TIMEOUT_S


# ----------------------------------------------------------------------
# 7. Geofabrik 추출본 경로 (osmium 필요)
# ----------------------------------------------------------------------
needs_osmium = pytest.mark.skipif(shutil.which("osmium") is None, reason="osmium-tool not installed")

SYNTHETIC_OSM = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.04"><tag k="amenity" v="cafe"/></node>
  <node id="2" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.010"><tag k="shop" v="bakery"/></node>
  <node id="3" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.30"><tag k="amenity" v="cafe"/></node>
  <node id="4" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.040"><tag k="building" v="yes"/></node>
  <node id="11" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.040"/>
  <node id="12" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.041"/>
  <node id="13" version="1" timestamp="2026-12-01T00:00:00Z" lat="37.49" lon="127.200"/>
  <way id="17" version="1" timestamp="2026-12-01T00:00:00Z"><nd ref="11"/><nd ref="12"/><nd ref="13"/><tag k="highway" v="footway"/></way>
</osm>
"""


def _synthetic_pbf(folder: Path) -> Path:
    src = folder / "src.osm"
    src.write_text(SYNTHETIC_OSM, encoding="utf8")
    pbf = folder / "korea.osm.pbf"
    subprocess.run(
        ["osmium", "cat", str(src), "-o", str(pbf),
         "--output-header=osmosis_replication_timestamp=2026-12-06T21:21:44Z"],
        check=True,
    )
    return pbf


@needs_osmium
def test_pbf_extract_becomes_an_overpass_shaped_payload():
    with TemporaryDirectory() as tmp:
        pbf = _synthetic_pbf(Path(tmp))
        root, receipt = m.extract_from_pbf(pbf, m.COLLECTION_BBOX, Path(tmp) / "work")

    assert root.find("meta").get("osm_base") == "2026-12-06T21:21:44Z"
    assert receipt["osmBaseTimestamp"] == "2026-12-06T21:21:44Z"
    features = {f["properties"]["osm_id"]: f["properties"] for f in m.pois([root])["features"]}
    # 연구 범위 카페 + 버퍼 빵집, 범위 밖 카페·태그 없는 건물은 제외
    assert set(features) == {"1", "2"}
    assert features["1"]["in_study_area"] and not features["2"]["in_study_area"]
    # 경계를 넘는 도로는 노드를 모두 유지한다 (complete_ways)
    road = m.graph([root])
    assert len(road["edges"]) == 2


@needs_osmium
def test_geofabrik_run_publishes_with_checksum_verified_receipt():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        pbf = _synthetic_pbf(folder)
        payload = pbf.read_bytes()
        md5 = hashlib.md5(payload).hexdigest()

        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            md5_line = f"{md5}  korea.osm.pbf".encode()
            return FakeResponse(md5_line if url.endswith(".md5") else payload)

        with (
            patch.object(m, "OUT", folder / "out"),
            patch.object(m.urllib.request, "urlopen", fake_urlopen),
        ):
            assert m.main(["--raw-dir", str(folder / "raw")]) == 0

        meta = json.loads((folder / "out" / "metadata.json").read_text())
        assert meta["sourceMode"] == "geofabrik-osm"
        assert meta["poiCount"] == 2 and meta["studyPoiCount"] == 1
        receipt = meta["sourceResponses"][0]
        assert receipt["md5Verified"] and receipt["sha256"] == hashlib.sha256(payload).hexdigest()
        assert receipt["osmBaseTimestamp"] == "2026-12-06T21:21:44Z"


@needs_osmium
def test_geofabrik_checksum_mismatch_keeps_previous_snapshot():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        payload = _synthetic_pbf(folder).read_bytes()

        class Ctx(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with (
            patch.object(m, "OUT", folder / "out"),
            patch.object(
                m.urllib.request,
                "urlopen",
                lambda req, timeout=None: Ctx(
                    b"0" * 32 if req.full_url.endswith(".md5") else payload
                ),
            ),
        ):
            assert m.main(["--raw-dir", str(folder / "raw")]) == 1
        assert not (folder / "out").exists()
        assert list((folder / "raw").glob("*.failure.json"))


def test_geofabrik_download_retries_network_errors_then_succeeds():
    calls = []

    def flaky(url, dest):
        calls.append(url)
        if len(calls) < 3:
            raise urllib.error.URLError(OSError(101, "Network is unreachable"))
        return {"endpoint": url}

    delays = []
    with patch.object(m, "download_extract", flaky):
        receipt = m.download_with_retry("https://x/k.pbf", Path("k.pbf"), sleep=delays.append)
    assert receipt == {"endpoint": "https://x/k.pbf", "attempt": 3, "ipv4Only": True}
    assert delays == [15.0, 30.0]


def test_geofabrik_checksum_mismatch_is_not_retried():
    calls = []

    def corrupt(url, dest):
        calls.append(url)
        raise ValueError("Extract checksum mismatch")

    with patch.object(m, "download_extract", corrupt), pytest.raises(ValueError):
        m.download_with_retry("https://x/k.pbf", Path("k.pbf"), sleep=lambda _: None)
    assert len(calls) == 1


def test_retries_resolve_ipv4_only_and_restore_the_resolver():
    import socket

    families = []

    def record(url, dest):
        families.append({info[0] for info in socket.getaddrinfo("localhost", 80)})
        if len(families) == 1:
            raise urllib.error.URLError(OSError(101, "Network is unreachable"))
        return {"endpoint": url}

    original = socket.getaddrinfo
    with patch.object(m, "download_extract", record):
        m.download_with_retry("https://x/k.pbf", Path("k.pbf"), sleep=lambda _: None)
    assert families[1] == {socket.AF_INET}
    assert socket.getaddrinfo is original
