#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审计修复回归测试（YJ-3D 链路 + energy_balancer + interval_energy）。

覆盖审计报告确认问题：
  3.8  core 窗口 horizon 与负载/任务分层解耦（不再 index%3 锁相）
  3.9  缺测回退表决：缺测不投票、平票判未判定、边缘最小有效样本数
  4.6  interval_energy 时区不一致显式告警并统一后再对齐
  4.7  评估器观测 SOC 不再被设计 floor 抬升（仅 [0,1] 物理饱和 + 旗标）
  4.13 基线 constant 回退时 selected_rmse_W=constant_rmse_W 的采纳口径
  4.14 active 阈值统一 >=；缺测分钟不 fillna(0) 制造虚假跳变
  4.15 legacy 案例注入 discovered 真实负载分位数
  4.17 V-SOC (1,1.5] 歧义报错，>1.5 才按百分数 /100

全部使用合成数据 / mock，不依赖外部遥测 CSV。
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import energy_balancer as eb
import interval_energy as ie
import yj3d_curve_benchmark as ycb
import yj3d_power_forecast as ypf
from energy_balancer import EnergyBalanceEvaluator


def make_wide(index, solar_I, load_I, bus_I, bat_V, bus_V=28.0):
    n = len(index)
    return pd.DataFrame({
        'TMD009': np.asarray(solar_I, dtype=float),
        'TMD018': np.asarray(load_I, dtype=float),
        'TMD017': np.asarray(bus_I, dtype=float),
        'TMD019': np.asarray(bat_V, dtype=float),
        'TMD016': np.full(n, float(bus_V)),
    }, index=pd.DatetimeIndex(index))


def minute_index(n, start='2026-01-01 00:00:00', freq='60s'):
    return pd.date_range(start, periods=n, freq=freq)


def classify(solar, bat_V=27.0):
    n = len(solar)
    wide = make_wide(minute_index(n), solar, [5] * n, [5] * n, [bat_V] * n)
    ev = EnergyBalanceEvaluator()
    ev.load(wide)
    return ev.classify_phase(ev.compute_power())


class CoreStratumDecouplingTests(unittest.TestCase):
    """3.8：horizon 仍按 index%3 覆盖 10/30/45，但负载/任务目标独立变化。"""

    LOAD_MEANS = {"low": 5.0, "medium": 15.0, "high": 25.0}
    TASK_COUNTS = {"quiet": 0, "single_transition": 1, "multi_transition": 3}
    P33, P67 = 10.0, 20.0

    def _fake_candidates(self, profile, date, horizon, **kwargs):
        candidates = []
        offset = 0
        for load_label, load_mean in self.LOAD_MEANS.items():
            for task_label, count in self.TASK_COUNTS.items():
                start = pd.Timestamp(date) + pd.Timedelta(minutes=offset)
                candidates.append({
                    "date": date,
                    "start": start,
                    "end": start + pd.Timedelta(minutes=horizon),
                    "horizon_minutes": horizon,
                    "load_mean_W": load_mean,
                    "transition_count": count,
                    "load_label": load_label,
                    "task_label": task_label,
                })
                offset += 1
        return candidates

    def test_horizon_groups_contain_multiple_load_and_task_strata(self):
        dates = [ts.strftime("%Y-%m-%d")
                 for ts in pd.date_range("2026-07-01", periods=19)]
        profile = {"allowed_dates": dates}
        discovered = {"load_p33_W": self.P33, "load_p67_W": self.P67}
        with mock.patch.object(ycb, "candidate_windows",
                               side_effect=self._fake_candidates):
            selected = ycb._select_core_windows(profile, discovered)
        self.assertEqual(len(selected), 19)
        # horizon 分配保持不变：index%3，且覆盖全部 10/30/45
        self.assertEqual(
            [item["horizon_minutes"] for item in selected],
            [ycb.CORE_HORIZONS[i % 3] for i in range(19)])
        self.assertEqual({item["horizon_minutes"] for item in selected},
                         set(ycb.CORE_HORIZONS))
        # 每个 horizon 组内负载/任务层不再一一锁相
        for horizon in ycb.CORE_HORIZONS:
            group = [item for item in selected
                     if item["horizon_minutes"] == horizon]
            load_labels = {
                ycb._load_stratum(item["load_mean_W"], self.P33, self.P67)
                for item in group}
            task_labels = {
                ycb._task_stratum(item["transition_count"])
                for item in group}
            self.assertGreater(len(load_labels), 1,
                               f"horizon={horizon} 负载层仍锁相: {load_labels}")
            self.assertGreater(len(task_labels), 1,
                               f"horizon={horizon} 任务层仍锁相: {task_labels}")
        # 旧锁相组合（10↔low↔quiet 等）不再处处成立
        locked = sum(
            1 for item in selected
            if (item["horizon_minutes"],
                ycb._load_stratum(item["load_mean_W"], self.P33, self.P67),
                ycb._task_stratum(item["transition_count"]))
            in {(10, "low", "quiet"), (30, "medium", "single_transition"),
                (45, "high", "multi_transition")})
        self.assertLess(locked, 19)


class FallbackVoteMissingDataTests(unittest.TestCase):
    """3.9：缺测不投票；平票判未判定；边缘有效样本不足用自身判据。"""

    def test_single_known_sun_sample_amid_missing_is_sun(self):
        d = classify([np.nan, np.nan, 20.0, np.nan, np.nan])
        self.assertEqual(d['phase'].tolist(),
                         ['未判定', '未判定', '日照', '未判定', '未判定'])

    def test_edge_two_samples_zero_is_eclipse_not_tie_sun(self):
        d = classify([20.0, 0.0])
        self.assertEqual(d['phase'].tolist(), ['日照', '地影'])

    def test_tie_among_enough_known_votes_is_unknown(self):
        # 4 个有效票 T,T,F,F：中心窗口均值恰 0.5 → 未判定（旧逻辑判日照）
        d = classify([20.0, 20.0, 0.0, 0.0])
        self.assertEqual(d['phase'].tolist(),
                         ['日照', '未判定', '未判定', '地影'])

    def test_missing_samples_do_not_vote_eclipse(self):
        d = classify([20.0, 20.0, np.nan, 20.0, 20.0])
        self.assertEqual(d['phase'].tolist(),
                         ['日照', '日照', '未判定', '日照', '日照'])
        d = classify([0.0, 0.0, np.nan, 0.0, 0.0])
        self.assertEqual(d['phase'].tolist(),
                         ['地影', '地影', '未判定', '地影', '地影'])

    def test_extrema_path_unchanged(self):
        # 现代含 __mn/__mx 极值列路径不受本次修复影响
        wide = make_wide(minute_index(3), [0, 10, 10], [5] * 3,
                         [0, 8, 8], [27] * 3)
        wide['TMD009__mn'] = [0, 0, 10]
        wide['TMD009__mx'] = [0, 20, 10]
        ev = EnergyBalanceEvaluator()
        ev.load(wide)
        d = ev.classify_phase(ev.compute_power())
        self.assertEqual(d['phase'].tolist(), ['地影', '未判定', '日照'])


class IntervalTimezoneAlignmentTests(unittest.TestCase):
    """4.6：tz-aware 原始 + naive 分钟工况不再静默全归未判定。"""

    def _write_raw(self, path, tz_suffix=''):
        import csv
        with path.open('w', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            writer.writerow(['t', 'param_code', 'value'])
            for instant, sun in [('2026-01-01 00:00:00', True),
                                 ('2026-01-01 00:00:03', True),
                                 ('2026-01-01 00:00:06', True),
                                 ('2026-01-01 00:01:00', False),
                                 ('2026-01-01 00:01:03', False)]:
                values = {'TMD009': 20 if sun else 0, 'TMD016': 28,
                          'TMD017': 15 if sun else 0, 'TMD018': 10,
                          'TMD019': 27}
                for code, value in values.items():
                    writer.writerow([instant + tz_suffix, code, value])

    def test_aware_raw_with_naive_minute_phase_warns_and_integrates_sun(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'raw.csv'
            self._write_raw(path, '+08:00')
            phase = pd.Series(
                ['日照', '地影'],
                index=pd.to_datetime(['2026-01-01 00:00:00',
                                      '2026-01-01 00:01:00']))
            with self.assertWarns(RuntimeWarning):
                result = ie.integrate_raw(path, 10, minute_phase=phase)
            self.assertEqual(result['phase']['e_sun']['observed_seconds'], 6)
            self.assertEqual(result['phase']['e_ecl']['observed_seconds'], 3)
            self.assertEqual(result['phase']['e_unknown']['observed_seconds'], 0)

    def test_naive_raw_with_aware_minute_phase_warns_and_integrates_sun(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'raw.csv'
            self._write_raw(path)
            phase = pd.Series(
                ['日照', '地影'],
                index=pd.to_datetime(['2026-01-01 00:00:00+08:00',
                                      '2026-01-01 00:01:00+08:00']))
            with self.assertWarns(RuntimeWarning):
                result = ie.integrate_raw(path, 10, minute_phase=phase)
            self.assertEqual(result['phase']['e_sun']['observed_seconds'], 6)
            self.assertEqual(result['phase']['e_unknown']['observed_seconds'], 0)

    def test_both_aware_different_zones_align_without_warning(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'raw.csv'
            self._write_raw(path, '+08:00')
            phase = pd.Series(
                ['日照', '地影'],
                index=pd.to_datetime(['2025-12-31 16:00:00+00:00',
                                      '2025-12-31 16:01:00+00:00']))
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter('error', RuntimeWarning)
                result = ie.integrate_raw(path, 10, minute_phase=phase)
            self.assertEqual(result['phase']['e_sun']['observed_seconds'], 6)
            self.assertEqual(result['phase']['e_unknown']['observed_seconds'], 0)


class ObservedSocNoDesignFloorTests(unittest.TestCase):
    """4.7：观测 SOC 保留原值，仅 [0,1] 物理饱和；低于 floor 用旗标。"""

    def test_observed_10pct_not_lifted_to_floor_15pct(self):
        idx = minute_index(3)
        wide = make_wide(idx, [0, 0, 0], [5] * 3, [5] * 3,
                         [22.82, 29.31, np.nan])
        ev = EnergyBalanceEvaluator(design={'soc_floor': 0.15})
        ev.load(wide)
        d = ev.estimate_battery(ev.classify_phase(ev.compute_power()))
        self.assertAlmostEqual(d['SOC'].iloc[0], 10.0, places=6)
        self.assertAlmostEqual(d['SOC'].iloc[1], 100.0, places=6)
        self.assertTrue(np.isnan(d['SOC'].iloc[2]))
        self.assertTrue(bool(d['SOC_below_design_floor'].iloc[0]))
        self.assertFalse(bool(d['SOC_below_design_floor'].iloc[1]))
        self.assertFalse(bool(d['SOC_below_design_floor'].iloc[2]))

    def test_physical_saturation_still_applies(self):
        idx = minute_index(2)
        wide = make_wide(idx, [0, 0], [5] * 2, [5] * 2, [20.0, 30.0])
        ev = EnergyBalanceEvaluator()
        ev.load(wide)
        d = ev.estimate_battery(ev.classify_phase(ev.compute_power()))
        soc = d['SOC'].to_numpy()
        self.assertTrue(np.all((soc >= 0) & (soc <= 100)))
        self.assertAlmostEqual(soc[0], 10.0, places=6)   # 表下限端点钳位
        self.assertAlmostEqual(soc[-1], 100.0, places=6)


class ActiveThresholdConsistencyTests(unittest.TestCase):
    """4.14：阈值边界 >= 统一；缺测分钟按 unknown 排除，不计虚假跳变。"""

    MODELS = {"a": {"active_threshold_W": 5.0}}

    def _count(self, values):
        window = pd.DataFrame({"P_a_W": values})
        return ycb._transition_count_from_states(window, self.MODELS)

    def test_boundary_value_counts_as_active(self):
        # 4→5W：边界 5W 算 active，应计 1 次跳变（旧严格 > 判 0）
        self.assertEqual(self._count([4.0, 5.0]), 1)
        self.assertEqual(self._count([5.0, 4.0]), 1)
        self.assertEqual(self._count([5.0, 5.0]), 0)

    def test_missing_minutes_do_not_create_fake_jumps(self):
        # 旧 fillna(0) 会把 [10,NaN,10] 判成 active→idle→active 共 2 次跳变
        self.assertEqual(self._count([10.0, np.nan, 10.0]), 0)
        self.assertEqual(self._count([10.0, np.nan, 0.0]), 1)
        self.assertEqual(self._count([np.nan, np.nan]), 0)

    def test_feature_side_boundary_is_active(self):
        unit_frame = pd.DataFrame({
            "t": pd.to_datetime(["2026-07-24 01:00", "2026-07-24 01:01"]),
            "P_a_W": [5.0, 4.9],
        })
        models = {"models": {"a": {
            "active_threshold_W": 5.0,
            "outlier_filter": {"upper_limit_W": 20.0},
        }}}
        result = ypf.historical_task_state_features(unit_frame, models)
        self.assertEqual(result["active_unit_count"].tolist(), [1.0, 0.0])


class LegacyLoadStratumTests(unittest.TestCase):
    """4.15：legacy 案例注入 discovered 真实分位数，不再恒判 high。"""

    DISCOVERED = {"load_p33_W": 12.5, "load_p67_W": 30.0}

    def _run_legacy(self, profile, discovered=None):
        captured = []

        def fake_read_json(path):
            if Path(path).name == 'input.json':
                return {"time": "2026-07-01 00:00:00",
                        "prediction": {"end": "2026-07-01 00:30:00"}}
            return {"tasks": [], "unit_plan": {}}

        def fake_build_case(profile_, policy_, candidate, **kwargs):
            captured.append(dict(candidate))
            return {"case_id": kwargs.get("case_id")}

        with mock.patch.object(ycb, "_read_json", side_effect=fake_read_json), \
                mock.patch.object(ycb, "_segment_for_window",
                                  return_value="seg-1"), \
                mock.patch.object(ycb, "_build_case",
                                  side_effect=fake_build_case), \
                mock.patch.object(ycb, "discover_holdout_segments",
                                  return_value=self.DISCOVERED):
            if discovered is None:
                ycb._load_legacy_cases(profile, {})
            else:
                ycb._load_legacy_cases(profile, {}, discovered)
        return captured

    def _profile(self, folder):
        root = Path(folder)
        for index in range(1, 7):
            (root / "stage2_testset" / "cases" / f"W{index:02d}").mkdir(
                parents=True, exist_ok=True)
        return {"profile_root": root}

    def test_legacy_candidates_carry_discovered_quantiles(self):
        with tempfile.TemporaryDirectory() as folder:
            captured = self._run_legacy(self._profile(folder),
                                        self.DISCOVERED)
        self.assertEqual(len(captured), 6)
        for candidate in captured:
            self.assertEqual(candidate["load_p33_W"], 12.5)
            self.assertEqual(candidate["load_p67_W"], 30.0)

    def test_legacy_default_discovers_quantiles_when_omitted(self):
        with tempfile.TemporaryDirectory() as folder:
            captured = self._run_legacy(self._profile(folder))
        self.assertEqual(len(captured), 6)
        for candidate in captured:
            self.assertEqual(candidate["load_p33_W"], 12.5)
            self.assertEqual(candidate["load_p67_W"], 30.0)

    def test_stratum_with_real_quantiles_is_not_always_high(self):
        self.assertEqual(ycb._load_stratum(5.0, 12.5, 30.0), "low")
        self.assertEqual(ycb._load_stratum(20.0, 12.5, 30.0), "medium")
        self.assertEqual(ycb._load_stratum(40.0, 12.5, 30.0), "high")
        # 旧口径（0,0）对任意正负载判 high——修复后不再出现
        self.assertEqual(ycb._load_stratum(20.0, 0.0, 0.0), "high")


class VSocNormalizationTests(unittest.TestCase):
    """4.17：(1,1.5] 歧义报错；>1.5 才按百分数 /100；1.02 不得变 0.0102。"""

    def _document(self, pairs):
        calibration = {
            "points": [{"voltage_V": v, "soc_pct": s} for v, s in pairs],
            "current_A": 7.84,
            "capacity_Ah": 37.69,
        }
        return ypf.voltage_soc_curve_document(calibration)

    def test_ambiguous_range_raises(self):
        for bad in (1.02, 1.2, 1.5):
            with self.assertRaisesRegex(ValueError, "歧义"):
                self._document([(21.0, 0.1), (28.0, bad)])

    def test_fraction_one_is_not_rescaled(self):
        document = self._document([(21.0, 0.1), (28.0, 1.0)])
        self.assertEqual(document["points"][-1], [28.0, 1.0])
        self.assertEqual(document["points"][0], [21.0, 0.1])

    def test_percent_above_one_point_five_converted(self):
        document = self._document([(21.0, 2.0), (28.0, 100.0)])
        self.assertEqual(document["points"][0], [21.0, 0.02])
        self.assertEqual(document["points"][-1], [28.0, 1.0])

    def test_out_of_range_points_rejected(self):
        with self.assertRaisesRegex(ValueError, "V-SOC点无效"):
            self._document([(21.0, -5.0), (28.0, 100.0)])
        with self.assertRaisesRegex(ValueError, "V-SOC点无效"):
            self._document([(21.0, 10.0), (28.0, 120.0)])


class BaselineConstantFallbackCaliberTests(unittest.TestCase):
    """4.13：constant 回退时 selected_rmse_W=constant_rmse_W，采纳口径正确。"""

    def test_constant_baseline_selected_rmse_equals_constant_rmse(self):
        rows = []
        minutes = list(range(15)) + list(range(30, 45))  # 两个阳照片段
        for minute in minutes:
            rows.append({
                "t": f"2026-07-01 00:{minute:02d}:00",
                "phase": "日照",
                "P_load": 50.0,
                "P_charge_est": 50.0,
                "P_solar_target": 100.0,
                "task_unit_power_W": 10.0,
                "active_unit_count": 1.0,
            })
        frame = pd.DataFrame(rows)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "result.csv"
            frame.to_csv(path, index=False)
            model = ypf.calibrate_load_aware_solar_model(
                path, target_definition={"kind": "synthetic_test"})
        cv = model["cross_validation"]
        self.assertEqual(model["model_type"], "constant")
        self.assertAlmostEqual(cv["selected_rmse_W"],
                               cv["constant_rmse_W"], places=9)
        self.assertAlmostEqual(cv["constant_rmse_W"], 0.0, places=9)


if __name__ == '__main__':
    unittest.main()
