"""
공간 추론 (Spatial inference)

지표 지도를 "보이는 패턴"이 아니라 검정 가능한 진술로 바꾸기 위한 도구:
    - contiguity_weights: 격자·폴리곤 인접 가중행렬 (행 표준화)
    - global_moran: 전역 Moran's I + 순열검정
    - local_moran: LISA 군집 (Anselin 1995) + 조건부 순열 + FDR 보정
    - benjamini_hochberg: 다중검정 보정

numpy/scipy만 사용하며, 통계량은 tests/에서 PySAL(esda)과 대조한다.

해석 주의: 보행성·접근성 점수는 이웃 셀이 같은 시설을 공유하도록 정의되므로
양의 공간자기상관이 정의상 생긴다. 유의한 Moran's I는 그 자체로 정책 효과나
인과의 증거가 아니다.
"""
from __future__ import annotations

from dataclasses import dataclass

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from scipy import sparse

from .geometry import METRIC_CRS


@dataclass(frozen=True)
class MoranResult:
    """전역 Moran's I 결과. p_value는 양측 순열 p값."""

    statistic: float
    expected: float
    z_score: float
    p_value: float
    permutations: int


def contiguity_weights(gdf: gpd.GeoDataFrame, tolerance_m: float = 1.0) -> sparse.csr_matrix:
    """
    Queen 인접(변 또는 꼭짓점 공유) 가중행렬을 행 표준화해 반환.

    좌표계 왕복 변환으로 생기는 미세한 틈을 흡수하도록 `tolerance_m` 이내를
    인접으로 본다. 이웃이 없는 셀의 행은 모두 0이다.
    """
    if gdf.crs is None:
        raise ValueError("gdf에 CRS가 필요합니다.")
    geoms = gdf.geometry.to_crs(METRIC_CRS).to_numpy()
    n = len(geoms)
    i, j = shapely.STRtree(geoms).query(geoms, predicate="dwithin", distance=tolerance_m)
    keep = i != j
    w = sparse.csr_matrix((np.ones(keep.sum()), (i[keep], j[keep])), shape=(n, n))
    degree = np.asarray(w.sum(axis=1)).ravel()
    inverse = np.divide(1.0, degree, out=np.zeros(n), where=degree > 0)
    return (sparse.diags(inverse) @ w).tocsr()


def _validate(
    values, w: sparse.spmatrix, permutations: int
) -> tuple[np.ndarray, sparse.csr_matrix]:
    x = np.asarray(values, dtype=float)
    if x.ndim != 1 or w.shape != (x.size, x.size):
        raise ValueError("values 길이와 가중행렬 크기가 일치해야 합니다.")
    if not np.isfinite(x).all():
        raise ValueError("결측·무한값은 가중행렬을 만들기 전에 제외해야 합니다.")
    if np.ptp(x) == 0:
        raise ValueError("값이 모두 같으면 Moran's I가 정의되지 않습니다.")
    if permutations < 1:
        raise ValueError("permutations는 1 이상이어야 합니다.")
    w = sparse.csr_matrix(w)
    if w.nnz == 0:
        raise ValueError("이웃 쌍이 하나도 없습니다.")
    return x - x.mean(), w


def global_moran(
    values, w: sparse.spmatrix, permutations: int = 999, seed: int = 0
) -> MoranResult:
    """전역 Moran's I와 양측 순열검정 (귀무가설: 값의 공간 배치가 무작위)."""
    z, w = _validate(values, w, permutations)
    scale = z.size / w.sum() / (z @ z)
    observed = float(scale * (z @ (w @ z)))
    rng = np.random.default_rng(seed)
    null = np.empty(permutations)
    for k in range(permutations):
        shuffled = rng.permutation(z)
        null[k] = scale * (shuffled @ (w @ shuffled))
    center, spread = null.mean(), null.std()
    extreme = np.count_nonzero(np.abs(null - center) >= abs(observed - center))
    return MoranResult(
        statistic=observed,
        expected=-1.0 / (z.size - 1),
        z_score=float((observed - center) / spread) if spread > 0 else float("nan"),
        p_value=(extreme + 1) / (permutations + 1),
        permutations=permutations,
    )


def benjamini_hochberg(p_values) -> np.ndarray:
    """Benjamini–Hochberg 보정 p값(q값). NaN은 검정 수에서 빼고 NaN으로 둔다."""
    p = np.asarray(p_values, dtype=float)
    q = np.full(p.shape, np.nan)
    valid = np.flatnonzero(np.isfinite(p))
    if valid.size == 0:
        return q
    order = valid[np.argsort(p[valid])]
    ranked = p[order] * valid.size / np.arange(1, valid.size + 1)
    q[order] = np.minimum(1.0, np.minimum.accumulate(ranked[::-1])[::-1])
    return q


def local_moran(
    values,
    w: sparse.spmatrix,
    permutations: int = 9999,
    alpha: float = 0.05,
    seed: int = 0,
    index: pd.Index | None = None,
) -> pd.DataFrame:
    """
    국지 Moran's I (LISA)와 군집 유형.

    셀 i의 값을 고정하고 나머지 값을 이웃 자리에 비복원 추출하는 조건부 순열로
    양측 p값을 구한 뒤, 셀 수만큼의 동시 검정을 FDR로 보정한다.

    Returns:
        ['local_i', 'p_value', 'q_value', 'cluster'].
        cluster: 'HH' | 'LL' | 'HL' | 'LH' (q < alpha), 'ns', 또는 이웃이 없으면 'island'.
    """
    z, w = _validate(values, w, permutations)
    n = z.size
    lag = w @ z
    m2 = (z @ z) / n
    local_i = z * lag / m2
    degree = np.diff(w.indptr)

    # 이웃 자리 표본은 셀 간에 공유하고 자기 자신만 건너뛴다.
    rng = np.random.default_rng(seed)
    k_max = int(degree.max())
    draws = np.array([rng.choice(n - 1, size=k_max, replace=False) for _ in range(permutations)])

    p = np.full(n, np.nan)
    # 값이 평균과 같은 셀은 어떤 순열에서도 local I = 0이라 검정할 것이 없다 (p = 1).
    at_mean = np.abs(z) <= 1e-12 * max(1.0, np.abs(np.asarray(values, dtype=float)).max())
    p[(degree > 0) & at_mean] = 1.0
    for i in np.flatnonzero((degree > 0) & ~at_mean):
        picks = draws[:, : degree[i]]
        picks = picks + (picks >= i)
        null_lag = z[picks] @ w.data[w.indptr[i] : w.indptr[i + 1]]
        # 부동소수점 오차로 동률이 갈리지 않도록 허용오차를 둔다.
        upper = np.count_nonzero(null_lag >= lag[i] - 1e-12)
        lower = np.count_nonzero(null_lag <= lag[i] + 1e-12)
        p[i] = min(1.0, 2.0 * (min(upper, lower) + 1) / (permutations + 1))

    q = benjamini_hochberg(p)
    quadrant = np.where(z > 0, np.where(lag > 0, "HH", "HL"), np.where(lag > 0, "LH", "LL"))
    cluster = np.where(degree == 0, "island", np.where(q < alpha, quadrant, "ns"))
    return pd.DataFrame(
        {"local_i": local_i, "p_value": p, "q_value": q, "cluster": cluster}, index=index
    )
