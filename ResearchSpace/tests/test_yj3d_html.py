"""Regression checks for the rendered YJ-3D chronological report section."""
import json
import unittest
from pathlib import Path

from gen_charts import phase2_yj_section

try:
    from ._data import require_local_data
except ImportError:
    from _data import require_local_data


BASE = Path(__file__).resolve().parents[1]
PROFILE = BASE / "satellites" / "YJ-3D"


class YJ3DHTMLTests(unittest.TestCase):
    @require_local_data(
        PROFILE / "power_model" / "physical_unit_power_minute.csv")
    def test_latest_physical_unit_results_are_rendered(self):
        html = phase2_yj_section(PROFILE)
        summary = json.loads(
            (PROFILE / "power_model" /
             "chronological_holdout_summary.json").read_text(
                encoding="utf-8"))
        topology = json.loads(
            (PROFILE / "power_model" / "ab_topology.json").read_text(
                encoding="utf-8"))
        physical = json.loads(
            (PROFILE / "power_model" / "physical_unit_models.json").read_text(
                encoding="utf-8"))

        self.assertIn("时序前推验证", html)
        self.assertIn("满电段限制", html)
        self.assertIn(str(len(physical["models"])), html)
        self.assertEqual(topology["status"], "approved")
        self.assertIn(
            f'{summary["evaluation"]["metrics"]["load_energy_abs_relative_error_pct"]["mean"]:.2f}',
            html,
        )
        self.assertNotIn("<tbody>['", html)


if __name__ == "__main__":
    unittest.main()
