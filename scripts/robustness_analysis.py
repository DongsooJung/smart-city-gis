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
import pandas as pd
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


#: buffer_gain이 이 점수 이상이면 "경계 밖 자료에 의존하는 셀"로 본다(대시보드와 같은 기준).
EDGE_GAIN_THRESHOLD = 1.0


def _cluster_change(before: pd.Series, after: pd.Series) -> dict:
    """같은 셀의 군집 유형이 어떻게 바뀌었는지: 일치율과 바뀐 경우의 빈도."""
    common = before.index.intersection(after.index)
    a, b = before.loc[common], after.loc[common]
    changed = a != b
    transitions = (a[changed] + "→" + b[changed]).value_counts()
    return {
        "common_cells": len(common),
        "agreement": round(float((~changed).mean()), 3),
        "transitions": {k: int(v) for k, v in transitions.items()},
    }


def _why_lost(full: pd.DataFrame, subset: pd.DataFrame) -> dict:
    """유의 → 비유의로 바뀐 셀이 FDR 문턱 때문인지, 순열 p값 자체가 커졌기 때문인지.

    BH 보정 문턱은 전체 p값 분포에 따라 움직인다. 셀을 빼서 유의한 셀이 줄면 문턱이 낮아져,
    p값이 거의 그대로여도 q값이 0.05를 넘을 수 있다. 전체 분석의 실제 문턱(유의한 셀 중 가장 큰
    p값)과 비교해 둘을 가른다.
    """
    significant = full["cluster"].isin(["HH", "LL", "HL", "LH"])
    cutoff = float(full.loc[significant, "p_value"].max())
    common = full.index.intersection(subset.index)
    lost = common[significant.loc[common] & subset.loc[common, "cluster"].eq("ns")]
    still_below = subset.loc[lost, "p_value"] <= cutoff
    return {
        "cells": len(lost),
        "full_analysis_p_cutoff": round(cutoff, 4),
        "p_still_below_full_cutoff": int(still_below.sum()),
        "p_rose_above_full_cutoff": int((~still_below).sum()),
        "p_before": sorted(round(float(v), 4) for v in full.loc[lost, "p_value"]),
        "p_after": sorted(round(float(v), 4) for v in subset.loc[lost, "p_value"]),
    }


def _fixed_cutoff(lisa: pd.DataFrame, values: pd.Series, cutoff: float) -> pd.Series:
    """BH를 다시 계산하지 않고 고정 p 문턱으로 군집 유형을 다시 매긴다.

    사분면은 셀 값의 편차 부호(z)와 local I 부호로 정한다: local I = z·lag/m2이므로
    lag의 부호 = local I 부호 × z 부호. 이웃이 없는 섬('island')은 그대로 둔다.
    """
    z = values.loc[lisa.index] - values.loc[lisa.index].mean()
    lag_positive = (np.sign(lisa["local_i"]) * np.sign(z)) > 0
    quadrant = np.where(z > 0, np.where(lag_positive, "HH", "HL"),
                        np.where(lag_positive, "LH", "LL"))
    labels = np.where(lisa["p_value"] <= cutoff, quadrant, "ns")
    labels = np.where(lisa["cluster"] == "island", "island", labels)
    return pd.Series(labels, index=lisa.index)


def _fixed_cutoff_comparison(base, base_lisa, kept, lisa_kept, before, lisa_before) -> dict:
    """전체 분석의 실제 BH 문턱을 모든 분석에 똑같이 적용해 비교한다.

    셀 수가 바뀌면 BH 문턱도 바뀌어, 유의 셀 수의 차이가 군집 변화인지 문턱 변화인지
    섞인다. 문턱을 고정하면 남는 차이는 순열 p값과 사분면의 변화뿐이다.
    """
    significant = base_lisa["cluster"].isin(["HH", "LL", "HL", "LH"])
    cutoff = float(base_lisa.loc[significant, "p_value"].max())
    full = _fixed_cutoff(base_lisa, base["walkability_score"], cutoff)
    without_dependent = _fixed_cutoff(lisa_kept, kept["walkability_score"], cutoff)
    without_buffer = _fixed_cutoff(lisa_before, before["walkability_score"], cutoff)
    return {
        "p_cutoff": round(cutoff, 4),
        "all_cells": {k: int(v) for k, v in full.value_counts().items()},
        "without_dependent_cells": {
            "clusters": {k: int(v) for k, v in without_dependent.value_counts().items()},
            "vs_all_cells": _cluster_change(full, without_dependent),
        },
        "without_buffer": {
            "clusters": {k: int(v) for k, v in without_buffer.value_counts().items()},
            "vs_with_buffer": _cluster_change(without_buffer, full),
        },
    }


def _counts(lisa: pd.DataFrame) -> dict:
    return {k: int(v) for k, v in lisa["cluster"].value_counts().items()}


def lisa_edge_sensitivity(boundary, pois, graph, base, base_lisa) -> dict | None:
    """군집(LISA) 결과가 경계 밖 자료에 기대는 셀에 좌우되는가.

    (1) 경계 의존 셀(버퍼로 EDGE_GAIN_THRESHOLD점 이상 오르거나 버퍼 덕분에 처음 산출된 셀)을
        빼고 가중행렬부터 다시 만들어 LISA를 돌린다. 남은 셀의 군집이 그대로면 결과는 이 셀들에
        좌우되지 않는다.
    (2) 버퍼 없이 수집했다면 나왔을 점수(이전 수집기 재현)로 LISA를 돌린다. 버퍼 전 결과에
        있던 경계 쪽 LL 군집이 가장자리 편향의 산물이었는지 보여 준다.
    """
    if pois["in_study_area"].all():
        return None
    study = boundary.to_crs(METRIC_CRS).geometry.iloc[0]
    grid = create_fishnet(boundary, cell_size=BASE_CELL)
    mode = "previous_collector" if has_way_ids(graph) else "crossing_edges"
    before = score(grid, *clip_inputs(pois, graph, study, mode))

    # 대시보드와 같은 규칙: 표시 점수(소수 1자리) 기준 차이를 소수 1자리로 반올림.
    gain = (
        base["walkability_score"].round(1) - before["walkability_score"].reindex(base.index)
    ).round(1)
    dependent = gain.isna() | (gain >= EDGE_GAIN_THRESHOLD)   # NaN: 버퍼 전에는 산출 불가
    significant = base_lisa["cluster"].isin(["HH", "LL", "HL", "LH"])

    kept = base.loc[~dependent]
    lisa_kept = local_moran(
        kept["walkability_score"], contiguity_weights(kept), permutations=9999, seed=SEED,
        index=kept.index,
    )
    lisa_before = local_moran(
        before["walkability_score"], contiguity_weights(before), permutations=9999, seed=SEED,
        index=before.index,
    )
    before_sig = lisa_before["cluster"].isin(["HH", "LL", "HL", "LH"])
    before_dependent = dependent.reindex(before.index, fill_value=False)
    return {
        "baseline": mode,
        "threshold_points": EDGE_GAIN_THRESHOLD,
        "dependent_cells": int(dependent.sum()),
        "all_cells": {
            "cells": len(base),
            "clusters": _counts(base_lisa),
            "significant_on_dependent_cells": int((significant & dependent).sum()),
            "clusters_on_dependent_cells": _counts(base_lisa.loc[dependent & significant]),
        },
        "without_dependent_cells": {
            "cells": len(kept),
            "clusters": _counts(lisa_kept),
            "vs_all_cells": _cluster_change(base_lisa["cluster"], lisa_kept["cluster"]),
            "lost_significance": _why_lost(base_lisa, lisa_kept),
        },
        "fixed_cutoff": _fixed_cutoff_comparison(
            base, base_lisa, kept, lisa_kept, before, lisa_before
        ),
        "without_buffer": {
            "cells": len(before),
            "clusters": _counts(lisa_before),
            "significant_on_dependent_cells": int((before_sig & before_dependent).sum()),
            "clusters_on_dependent_cells": _counts(lisa_before.loc[before_dependent & before_sig]),
            "vs_with_buffer": _cluster_change(lisa_before["cluster"], base_lisa["cluster"]),
        },
    }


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
        base["walkability_score"], contiguity_weights(base), permutations=9999, seed=SEED,
        index=base.index,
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
        "lisa_edge_sensitivity": lisa_edge_sensitivity(boundary, pois, graph, base, lisa),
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
