"""공간 추론 모듈: 해석해·PySAL 대조·귀무가설 하 오류율 검증."""
import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import box

from smartcity_gis import (
    benjamini_hochberg,
    contiguity_weights,
    global_moran,
    local_moran,
)


def lattice(side: int, gap_cell: bool = False) -> gpd.GeoDataFrame:
    x0, y0 = 200_000, 540_000
    cells = [
        box(x0 + 100 * i, y0 + 100 * j, x0 + 100 * (i + 1), y0 + 100 * (j + 1))
        for i in range(side)
        for j in range(side)
    ]
    if gap_cell:
        cells.append(box(x0 + 9000, y0, x0 + 9100, y0 + 100))
    return gpd.GeoDataFrame(geometry=cells, crs=5186)


def test_queen_degrees_survive_crs_round_trip():
    w = contiguity_weights(lattice(4).to_crs(4326))
    degrees = np.sort(np.diff(w.indptr))
    assert degrees.tolist() == [3] * 4 + [5] * 8 + [8] * 4
    assert np.allclose(np.asarray(w.sum(axis=1)).ravel(), 1.0)


def test_global_moran_hand_computed():
    # 2x2 격자에서 모든 셀이 서로 이웃이면 I = -1/(n-1)
    result = global_moran([1.0, 2.0, 3.0, 7.0], contiguity_weights(lattice(2)), permutations=9)
    assert result.statistic == pytest.approx(-1 / 3)


def test_matches_pysal():
    esda = pytest.importorskip("esda")
    libpysal = pytest.importorskip("libpysal")
    grid = lattice(9)
    values = np.random.default_rng(4).normal(size=81) + np.repeat(np.arange(9), 9) * 0.3
    reference = libpysal.weights.Queen.from_dataframe(grid, use_index=False)
    reference.transform = "r"
    w = contiguity_weights(grid)
    assert np.allclose(w.toarray(), reference.full()[0])
    expected = esda.Moran(values, reference, permutations=0).I
    assert global_moran(values, w, 9).statistic == pytest.approx(expected)
    # esda는 m2의 분모로 n-1, 본 모듈은 n (Anselin 1995)을 쓴다.
    ours = local_moran(values, w, 99)["local_i"].to_numpy()
    theirs = esda.Moran_Local(values, reference, permutations=0).Is
    assert np.allclose(ours * 80 / 81, theirs)


def test_planted_hot_and_cold_spots_are_labelled():
    values = np.random.default_rng(1).normal(scale=0.1, size=(12, 12))
    values[:4, :4] += 5
    values[-4:, -4:] -= 5
    result = local_moran(values.ravel(), contiguity_weights(lattice(12)), 1999)
    labels = result["cluster"].to_numpy().reshape(12, 12)
    assert (labels[1:3, 1:3] == "HH").all()
    assert (labels[-3:-1, -3:-1] == "LL").all()


def test_error_rates_under_spatial_randomness():
    w = contiguity_weights(lattice(8))
    rng = np.random.default_rng(7)
    global_p, raw_hits, any_fdr = [], [], []
    for rep in range(200):
        values = rng.normal(size=64)
        global_p.append(global_moran(values, w, 99, seed=rep).p_value)
        local = local_moran(values, w, 999, seed=rep)
        raw_hits.append((local["p_value"] < 0.05).mean())
        any_fdr.append((local["q_value"] < 0.05).any())
    assert np.mean(np.array(global_p) <= 0.05) < 0.10
    assert 0.02 < np.mean(raw_hits) < 0.08
    assert np.mean(any_fdr) < 0.12


def test_benjamini_hochberg_known_values_and_nan():
    q = benjamini_hochberg([0.01, 0.04, np.nan, 0.03])
    assert np.allclose(q[[0, 1, 3]], [0.03, 0.04, 0.04])
    assert np.isnan(q[2])


def test_mean_valued_cell_is_never_significant():
    # 중심값이 평균과 같으면 모든 순열에서 local I = 0이므로 p = 1이어야 한다.
    values = np.full((5, 5), -0.5)
    values[1:4, 1:4] = 1.0
    values[2, 2] = 0.0
    for shift in (0.0, 0.1):  # 0.1: 평균을 뺄 때 반올림 오차가 남는 경우
        result = local_moran(values.ravel() + shift, contiguity_weights(lattice(5)), 9999)
        assert result["p_value"].iloc[12] == 1.0
        assert result["cluster"].iloc[12] == "ns"


def test_island_is_reported_not_tested():
    grid = lattice(4, gap_cell=True)
    result = local_moran(np.arange(17.0), contiguity_weights(grid), 99)
    assert result["cluster"].iloc[-1] == "island"
    assert np.isnan(result["p_value"].iloc[-1])


@pytest.mark.parametrize("values", [[1, 1, 1, 1], [1, np.nan, 2, 3], [1, 2, 3]])
def test_invalid_values_raise(values):
    with pytest.raises(ValueError):
        global_moran(values, contiguity_weights(lattice(2)))


def test_seed_makes_result_reproducible():
    w = contiguity_weights(lattice(5))
    values = np.random.default_rng(0).normal(size=25)
    assert global_moran(values, w, seed=3) == global_moran(values, w, seed=3)
