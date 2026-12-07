#!/usr/bin/env python3
"""
강남역 일대 보행성 결과의 강건성 분석 (실제 OSM 스냅샷, 네트워크 거리).

1. 공간군집: 전역 Moran's I, FDR 보정 LISA
2. MAUP: 격자 125 / 250 / 500m
3. 감쇠함수: exponential / gaussian / linear
4. 가장자리 효과: 연구 범위를 일부러 안쪽으로 잘라 다시 계산하고, 잘린 범위 밖
   1600m까지 자료가 있는 원래 점수와 비교해 편향의 크기를 직접 잰다.

Usage:
    python scripts/robustness_analysis.py   # → docs/research/robustness.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
from scipy.stats import spearmanr

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from build_dashboard import make_boundary, make_pois, make_street_graph  # noqa: E402

from smartcity_gis import (  # noqa: E402
    compute_walkability,
    contiguity_weights,
    create_fishnet,
    global_moran,
    local_moran,
)
from smartcity_gis.boundary import clip_inputs, has_way_ids  # noqa: E402
from smartcity_gis.geometry import METRIC_CRS  # noqa: E402
from smartcity_gis.walkability import DECAY_DISTANCES  # noqa: E402

BASE_CELL = 250
SEED = 20261207
REACH_M = max(DECAY_DISTANCES.values())


def score(grid, pois, graph, decay="exponential") -> gpd.GeoDataFrame:
    """점수를 산출할 수 있는 셀만 투영좌표계로 반환."""
    out = compute_walkability(grid, pois, network=graph, decay=decay)
    return out.loc[~out["_network_isolated"]].to_crs(METRIC_CRS)


def summarize(cells: gpd.GeoDataFrame) -> dict:
    values = cells["walkability_score"].to_numpy()
    moran = global_moran(values, contiguity_weights(cells), permutations=999, seed=SEED)
    return {
        "cells": len(cells),
        "mean": round(float(values.mean()), 2),
        "sd": round(float(values.std(ddof=1)), 2),
        "moran_i": round(moran.statistic, 3),
        "moran_p": moran.p_value,
    }


def aggregate_rank_agreement(fine: gpd.GeoDataFrame, coarse: gpd.GeoDataFrame) -> float:
    """세밀한 격자를 거친 격자로 평균한 값과 거친 격자 점수의 Spearman 순위상관."""
    points = fine[["walkability_score"]].set_geometry(fine.geometry.centroid)
    joined = gpd.sjoin(points, coarse[["geometry"]], predicate="within")
    mean = joined.groupby("index_right")["walkability_score"].mean()
    return round(float(spearmanr(mean, coarse.loc[mean.index, "walkability_score"])[0]), 3)


def _bias_by_depth(full, cut, edge) -> dict:
    """잘린 입력 점수 - 전체 입력 점수를, 경계(edge)까지 거리 구간별로 요약."""
    common = full.index.intersection(cut.index)
    reference = full.loc[common, "walkability_score"]
    bias = cut.loc[common, "walkability_score"] - reference
    depth = full.loc[common].geometry.centroid.distance(edge)
    bands = []
    for low, high in [(0, 200), (200, 400), (400, np.inf)]:
        mask = (depth >= low) & (depth < high)
        if mask.any():
            bands.append(
                {
                    "distance_to_edge_m": f"{low}+" if np.isinf(high) else f"{low}-{high}",
                    "cells": int(mask.sum()),
                    "mean_reference": round(float(reference[mask].mean()), 2),
                    "mean_bias": round(float(bias[mask].mean()), 2),
                    "worst_bias": round(float(bias[mask].min()), 2),
                }
            )
    return {
        "cells": len(common),
        "mean_bias": round(float(bias.mean()), 2),
        "by_distance": bands,
    }


def edge_experiment(boundary, pois, graph) -> dict:
    """범위를 REACH_M만큼 안쪽으로 자르면 점수가 얼마나 낮아지는가."""
    outer = boundary.to_crs(METRIC_CRS).geometry.iloc[0]
    inner = outer.buffer(-REACH_M, join_style="mitre")
    inner_gdf = gpd.GeoDataFrame(geometry=[inner], crs=METRIC_CRS)
    grid = create_fishnet(inner_gdf, cell_size=125)
    grid = grid.loc[grid.geometry.centroid.within(inner)].reset_index(drop=True)

    full = score(grid, pois, graph)
    cut = score(grid, *clip_inputs(pois, graph, inner, mode="induced"))
    result = _bias_by_depth(full, cut, inner.exterior)
    return {
        "truncation_m": REACH_M,
        **result,
        "cells_dropped_as_isolated": len(grid) - result["cells"],
    }


def context_buffer_effect(boundary, pois, graph, buffer_m: int) -> dict | None:
    """실제 연구 경계에서, 버퍼 수집이 점수를 얼마나 바로잡았는가.

    스냅샷이 연구 범위 밖 ``buffer_m``까지 수집된 경우에만 계산한다. 연구 범위
    격자를 (a) 버퍼 포함 입력과 (b) 연구 범위로 자른 입력으로 각각 점수화하고,
    (b) - (a)를 경계 거리별로 보고한다. 음수는 버퍼가 없던 이전 방식의 과소평가다.

    (b)는 이전 수집기를 재현한다: 시설은 연구 범위로 자르고, 연구 범위와 만나는
    도로(way)는 통째로 남긴다(``clip_inputs(mode="previous_collector")``). 도로망에
    way ID가 없는 이전 스냅샷에서는 경계를 넘는 첫 간선까지만 남기는 근사로
    대신한다. 참고로 두 근사(``crossing_edges``, ``induced``)도 함께 남긴다.
    """
    if not buffer_m or pois["in_study_area"].all():
        return None
    study = boundary.to_crs(METRIC_CRS).geometry.iloc[0]
    grid = create_fishnet(boundary, cell_size=125)
    full = score(grid, pois, graph)
    baseline = "previous_collector" if has_way_ids(graph) else "crossing_edges"
    result = {
        "context_buffer_m": buffer_m,
        "context_pois": int((~pois["in_study_area"]).sum()),
        "baseline": baseline,
        **_bias_by_depth(
            full, score(grid, *clip_inputs(pois, graph, study, baseline)), study.exterior
        ),
    }
    for mode in ("crossing_edges", "induced"):
        if mode != baseline:
            cut = score(grid, *clip_inputs(pois, graph, study, mode))
            result[mode] = _bias_by_depth(full, cut, study.exterior)
    return result


def main() -> dict:
    boundary, pois, graph = make_boundary(), make_pois(), make_street_graph()
    source = json.loads((ROOT / "data/actual/metadata.json").read_text(encoding="utf8"))
    buffer_m = int(source.get("contextBufferM", 0))

    by_cell = {
        size: score(create_fishnet(boundary, cell_size=size), pois, graph)
        for size in (125, 250, 500)
    }
    base = by_cell[BASE_CELL]
    by_decay = {
        kind: base if kind == "exponential"
        else score(create_fishnet(boundary, cell_size=BASE_CELL), pois, graph, kind)
        for kind in ("exponential", "gaussian", "linear")
    }
    lisa = local_moran(
        base["walkability_score"], contiguity_weights(base), permutations=9999, seed=SEED
    )
    result = {
        "source_fetched_at": source["fetchedAt"],
        "seed": SEED,
        "baseline": {"cell_m": BASE_CELL, "decay": "exponential", **summarize(base)},
        "lisa": {
            "permutations": 9999,
            "significant_p05_uncorrected": int((lisa["p_value"] < 0.05).sum()),
            "significant_fdr05": int((lisa["q_value"] < 0.05).sum()),
            "clusters": {k: int(v) for k, v in lisa["cluster"].value_counts().items()},
        },
        "cell_size": {str(k): summarize(v) for k, v in by_cell.items()},
        "cell_size_rank_agreement": {
            "125_to_250": aggregate_rank_agreement(by_cell[125], by_cell[250]),
            "250_to_500": aggregate_rank_agreement(by_cell[250], by_cell[500]),
        },
        "decay": {
            kind: {
                **summarize(cells),
                "spearman_vs_exponential": round(
                    float(spearmanr(cells["walkability_score"], base["walkability_score"])[0]), 3
                ),
            }
            for kind, cells in by_decay.items()
        },
        "edge_effect": edge_experiment(boundary, pois, graph),
        "context_buffer": context_buffer_effect(boundary, pois, graph, buffer_m),
    }
    out = ROOT / "docs" / "research"
    out.mkdir(parents=True, exist_ok=True)
    (out / "robustness.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


if __name__ == "__main__":
    main()
