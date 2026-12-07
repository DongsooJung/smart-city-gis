"""robustness_analysis: 군집 변화 요약과 유의성 상실 원인 분리."""

import importlib.util
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("robustness_analysis", ROOT / "scripts/robustness_analysis.py")
ra = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ra)


def test_cluster_change_counts_only_common_cells():
    before = pd.Series(["HH", "LL", "ns", "HH"], index=[1, 2, 3, 4])
    after = pd.Series(["HH", "ns", "ns"], index=[1, 2, 3])
    change = ra._cluster_change(before, after)
    assert change["common_cells"] == 3
    assert change["agreement"] == round(2 / 3, 3)
    assert change["transitions"] == {"LL→ns": 1}


def test_why_lost_separates_fdr_cutoff_shift_from_higher_p():
    full = pd.DataFrame(
        {"cluster": ["HH", "HH", "LL", "ns"], "p_value": [0.002, 0.004, 0.005, 0.3]},
        index=[1, 2, 3, 4],
    )
    subset = pd.DataFrame(
        {"cluster": ["ns", "ns", "LL", "ns"], "p_value": [0.003, 0.09, 0.005, 0.3]},
        index=[1, 2, 3, 4],
    )
    why = ra._why_lost(full, subset)
    assert why["cells"] == 2
    assert why["full_analysis_p_cutoff"] == 0.005
    assert why["p_still_below_full_cutoff"] == 1   # 셀 1: p 0.003, 문턱만 이동
    assert why["p_rose_above_full_cutoff"] == 1    # 셀 2: p 0.09로 상승
