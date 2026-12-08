"""README의 강건성 요약 수치가 robustness.json과 일치하는지 확인한다."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_readme_robustness_figures_match_the_published_analysis():
    readme = (ROOT / "README.md").read_text(encoding="utf8")
    result = json.loads((ROOT / "docs/research/robustness.json").read_text(encoding="utf8"))
    lisa, decay = result["lisa"], result["decay"]
    means = [d["mean"] for d in decay.values()]
    lowest_rank = min(d["spearman_vs_exponential"] for d in decay.values())
    edge = -result["edge_effect"]["by_distance"][0]["mean_bias"]

    for phrase in (
        f"보정 전 {lisa['significant_p05_uncorrected']}셀에서 "
        f"FDR 보정 후 {lisa['significant_fdr05']}셀로",
        f"Spearman {lowest_rank:.3f} 이상",
        f"최대 {max(means) - min(means):.1f}점",
        f"평균 {edge:.1f}점 과소평가",
    ):
        assert phrase in readme, phrase
