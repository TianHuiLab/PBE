#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Replay PBE forecasts against SCS-01-01 chronological-holdout telemetry.

Two independent evaluation tracks are produced:

* ``forcing_replay`` uses the actual retrospective phase and scheme-B solar
  proxy as a forcing input, isolating load, task, battery bookkeeping and
  SOC-label effects.
* ``planning_replay`` uses the chronological-holdout empirical solar model.
  Phase is supplied by the frozen W01-W05 case because no validated
  operational TLE/attitude product is available; this is an empirical
  planning replay, not physical orbit-model validation.

Future actual SOC, load and component powers are used only for post-run
labels. No future label is interpolated, backfilled, or fed into the forecast.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import math
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from advanced_energy_forecast import _svg_chart
from solar_power_provider import PolynomialSolarPowerProvider
from stage2_cases import _SCSSnapshotProvider
from unit_power_model import (
    UnitPowerModelError,
    _atomic_write_frame,
    _atomic_write_text,
    _json_safe,
    _require,
    forecast_from_plan,
    sha256_file,
)


SCHEMA_VERSION = "1.0"
TIMEZONE_NAME = "Asia/Shanghai"
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
MODES = ("forcing_replay", "planning_replay")
TASK_ORIGIN = "retrospective_reconstructed_plan"

LOWER_IS_BETTER = "↓"
METRIC_REGISTRY = {
    "soc_curve_mae_pp": {
        "direction": LOWER_IS_BETTER,
        "unit": "percentage points",
        "definition": "mean absolute SOC curve error on aligned state samples",
    },
    "soc_curve_rmse_pp": {
        "direction": LOWER_IS_BETTER,
        "unit": "percentage points",
        "definition": "root-mean-square SOC curve error on aligned state samples",
    },
    "soc_curve_p95_abs_error_pp": {
        "direction": LOWER_IS_BETTER,
        "unit": "percentage points",
        "definition": "95th percentile absolute SOC curve error",
    },
    "soc_curve_max_abs_error_pp": {
        "direction": LOWER_IS_BETTER,
        "unit": "percentage points",
        "definition": "maximum absolute SOC curve error",
    },
    "soc_curve_nrmse_pct": {
        "direction": LOWER_IS_BETTER,
        "unit": "% of full SOC span",
        "definition": "SOC RMSE in fraction divided by 1.0 full SOC span",
    },
    "terminal_soc_abs_error_pp": {
        "direction": LOWER_IS_BETTER,
        "unit": "percentage points",
        "definition": "absolute terminal SOC error",
    },
    "minimum_soc_abs_error_pp": {
        "direction": LOWER_IS_BETTER,
        "unit": "percentage points",
        "definition": "absolute difference between observed and predicted minimum SOC",
    },
    "available_energy_curve_rmse_kWh": {
        "direction": LOWER_IS_BETTER,
        "unit": "kWh",
        "definition": "RMSE of available battery energy above SOC floor",
    },
    "available_energy_curve_nrmse_pct": {
        "direction": LOWER_IS_BETTER,
        "unit": "% of rated nominal energy",
        "definition": "available-energy RMSE divided by rated capacity x nominal voltage",
    },
    "solar_power_rmse_W": {
        "direction": LOWER_IS_BETTER,
        "unit": "W",
        "definition": "scheme-B solar proxy curve RMSE on applicable sun samples",
    },
    "solar_power_nrmse_pct": {
        "direction": LOWER_IS_BETTER,
        "unit": "% of observed solar mean",
        "definition": "solar curve RMSE divided by observed applicable solar mean",
    },
    "load_power_rmse_W": {
        "direction": LOWER_IS_BETTER,
        "unit": "W",
        "definition": "total-load curve RMSE",
    },
    "load_power_nrmse_pct": {
        "direction": LOWER_IS_BETTER,
        "unit": "% of observed load mean",
        "definition": "load curve RMSE divided by observed load mean",
    },
    "solar_energy_abs_relative_error_pct": {
        "direction": LOWER_IS_BETTER,
        "unit": "%",
        "definition": "absolute relative error of window solar-proxy energy",
    },
    "load_energy_abs_relative_error_pct": {
        "direction": LOWER_IS_BETTER,
        "unit": "%",
        "definition": "absolute relative error of window load energy",
    },
}

CONVERGENCE_VECTOR = (
    "soc_curve_nrmse_pct",
    "terminal_soc_abs_error_pp",
    "minimum_soc_abs_error_pp",
)

ACCEPTANCE_RULE = {
    "version": "pbe-replay-acceptance-1.0",
    "first_run": "PASS as baseline; no improvement claim is made",
    "subsequent_run": (
        "all three convergence-vector metrics must be non-worse than the "
        "most recent PASS run of the same mode and case set (REJECT runs "
        "never become the baseline); at least one must improve by >=5%; "
        "solar/load NRMSE must not be significantly worse"),
    "significant_solar_load_worsening": (
        "current > previous * 1.10 + 0.5 percentage points"),
    "missing_metric_policy": (
        "null solar metrics are not applicable and are excluded; load "
        "metrics are required on the current five-case set; convergence-"
        "vector metrics (soc/terminal/min) are required: any null current "
        "value yields REJECT, never a silent PASS"),
}


class ReplayError(UnitPowerModelError):
    """Raised when replay inputs or labels violate the replay contract."""


def _read_json(path: str | Path) -> dict:
    source = Path(path)
    try:
        result = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f"无法读取 JSON: {source}") from exc
    _require(isinstance(result, dict), f"JSON 根节点必须为对象: {source}")
    return result


def _bj_timestamp(value: Any) -> pd.Timestamp:
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise ReplayError(f"无法解析时间: {value!r}") from exc
    if stamp.tzinfo is None:
        return stamp.tz_localize(TIMEZONE)
    return stamp.tz_convert(TIMEZONE)


def _bj_naive(value: Any) -> pd.Timestamp:
    return _bj_timestamp(value).tz_localize(None)


def _normalize_time_column(frame: pd.DataFrame, column: str = "t") -> pd.DataFrame:
    _require(column in frame.columns, f"时间列缺失: {column}")
    result = frame.copy()
    result[column] = result[column].map(_bj_naive)
    return result


def _dedupe_exact(frame: pd.DataFrame, name: str) -> tuple[pd.DataFrame, dict]:
    """Remove exact duplicate timestamps; reject conflicting duplicates."""
    duplicated = frame["t"].duplicated(keep=False)
    duplicate_count = int(duplicated.sum())
    removed = 0
    if duplicate_count:
        for stamp, group in frame.loc[duplicated].groupby("t", sort=False):
            distinct = group.drop_duplicates()
            if len(distinct) != 1:
                raise ReplayError(
                    f"{name} 在 {stamp.isoformat()} 存在冲突重复行")
            removed += len(group) - 1
        frame = frame.drop_duplicates(keep="first")
    return frame.sort_values("t").reset_index(drop=True), {
        "duplicate_rows_seen": duplicate_count,
        "exact_duplicate_rows_removed": removed,
        "conflicting_duplicate_rows": 0,
    }


def _read_time_csv(path: str | Path, name: str) -> tuple[pd.DataFrame, dict]:
    source = Path(path)
    try:
        frame = pd.read_csv(source)
    except (OSError, pd.errors.ParserError) as exc:
        raise ReplayError(f"无法读取 {name}: {source}") from exc
    frame = _normalize_time_column(frame)
    return _dedupe_exact(frame, name)


def _relative_error_abs(predicted: float, observed: float) -> float | None:
    if not math.isfinite(predicted) or not math.isfinite(observed):
        return None
    if abs(observed) <= 1e-12:
        return None
    return abs(predicted - observed) / abs(observed) * 100.0


def _relative_error_signed(predicted: float, observed: float) -> float | None:
    if not math.isfinite(predicted) or not math.isfinite(observed):
        return None
    if abs(observed) <= 1e-12:
        return None
    return (predicted - observed) / abs(observed) * 100.0


def _phase_kind(value: Any) -> str:
    text = str(value).strip().lower()
    if text in {"sun", "日照", "阳照", "阳照区"}:
        return "sun"
    if text in {"eclipse", "地影", "阴影", "阴影区", "umbra", "本影"}:
        return "eclipse"
    if text in {"penumbra", "半影"}:
        return "mixed"
    return "mixed"


def _combine_phase_segments(rows: pd.DataFrame) -> list[dict]:
    _require(not rows.empty, "实际相位窗口为空")
    rows = rows.sort_values("t")
    result = []
    for row in rows.itertuples():
        start = row.t
        end = start + pd.Timedelta(minutes=1)
        phase = _phase_kind(row.phase)
        if result and result[-1]["end"] == start and result[-1]["phase"] == phase:
            result[-1]["end"] = end
        else:
            result.append({"start": start, "end": end, "phase": phase})
    return result


def _expected_minute_grid(start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    _require(start < end, "预测起点必须早于终点")
    expected = pd.date_range(start, end, freq="min", inclusive="left")
    _require(len(expected) > 0, "预测窗口不足一分钟")
    return expected


def _validate_complete_minute_rows(
    frame: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    name: str,
) -> pd.DataFrame:
    expected = _expected_minute_grid(start, end)
    selected = frame.loc[
        (frame["t"] >= start) & (frame["t"] < end)].copy()
    actual = pd.DatetimeIndex(selected["t"])
    missing = expected.difference(actual)
    extra = actual.difference(expected)
    _require(len(missing) == 0,
             f"{name} 缺少分钟: {', '.join(str(value) for value in missing[:5])}")
    _require(len(extra) == 0, f"{name} 含窗口外分钟行")
    _require(not actual.duplicated().any(), f"{name} 时间重复")
    return selected.sort_values("t")


class _ForcingSolarProvider:
    """Return retrospective phase and scheme-B solar proxy as forcing."""

    source = "forcing_replay_actual_phase_scheme_b"
    auto_phase = False
    warnings = [
        "forcing_replay 将实际回看相位与方案B太阳代理作为未来强制输入；"
        "该口径用于隔离负载和电池簿记误差，不是事前任务规划结果"
    ]
    load_following_charge_margin_W = None
    bus_transfer_efficiency = None

    def __init__(self, records: list[dict], result_path: Path):
        self.records = records
        self.path = result_path

    def profile(
        self,
        *,
        start: pd.Timestamp,
        end: pd.Timestamp,
        step_seconds: int,
        snapshot: Any,
        phase_segments: list[dict] | None = None,
    ) -> list[dict]:
        selected = [
            item for item in self.records
            if item["start"] >= start and item["end"] <= end
        ]
        _require(bool(selected), "forcing_replay 实际太阳记录为空")
        _require(selected[0]["start"] == start
                 and selected[-1]["end"] == end,
                 "forcing_replay 实际太阳记录未覆盖完整窗口")
        return [dict(item) for item in selected]


def _actual_power_proxy(value: float, phase: str) -> float:
    _require(isinstance(value, (int, float))
             and math.isfinite(float(value))
             and float(value) >= 0,
             "方案B太阳代理必须为非负有限数")
    return float(value) if phase != "eclipse" else 0.0


def _actual_solar_power(row: Any) -> float:
    phase = _phase_kind(row.phase)
    load = float(row.P_load)
    charge = float(row.P_charge_est)
    _require(math.isfinite(load) and load >= 0,
             "实际 P_load 必须为非负有限数")
    _require(math.isfinite(charge) and charge >= 0,
             "实际 P_charge_est 必须为非负有限数")
    scheme_b = load + charge
    return _actual_power_proxy(scheme_b, phase)


def _forcing_records(result_window: pd.DataFrame) -> list[dict]:
    records = []
    for row in result_window.itertuples():
        start = _bj_timestamp(row.t)
        records.append({
            "start": start,
            "end": start + pd.Timedelta(minutes=1),
            "power_W": _actual_solar_power(row),
            "phase": _phase_kind(row.phase),
        })
    return records


def _case_unit_ids(task_plan: dict) -> list[str]:
    units = task_plan.get("unit_plan", {})
    _require(isinstance(units, dict), "task_plan.unit_plan 必须为对象")
    return sorted(str(unit_id) for unit_id in units)


def _load_case(profile_root: Path, case_id: str) -> dict:
    case_dir = profile_root / "stage2_testset" / "cases" / case_id
    _require(case_dir.is_dir(), f"案例目录不存在: {case_dir}")
    request = _read_json(case_dir / "input.json")
    task_plan = _read_json(case_dir / "task_plan.json")
    metadata = _read_json(case_dir / "metadata.json")
    label = _read_json(case_dir / "label.json")
    observed, observed_audit = _read_time_csv(
        case_dir / "observed_soc.csv", f"{case_id} observed_soc")
    predicted_legacy, predicted_audit = _read_time_csv(
        case_dir / "predicted_soc.csv", f"{case_id} predicted_soc")
    start = _bj_naive(request.get("time"))
    end = _bj_naive(request.get("prediction", {}).get("end"))
    _require(start < end, f"{case_id} 预测窗口无效")
    _require(metadata.get("case_id", case_id) == case_id,
             f"{case_id} metadata.case_id 不一致")
    _require(label.get("case_id", case_id) == case_id,
             f"{case_id} label.case_id 不一致")
    return {
        "case_id": case_id,
        "case_dir": case_dir,
        "request": request,
        "task_plan": task_plan,
        "metadata": metadata,
        "label": label,
        "observed_soc": observed,
        "legacy_predicted_soc": predicted_legacy,
        "observed_audit": observed_audit,
        "legacy_predicted_audit": predicted_audit,
        "start": start,
        "end": end,
        "unit_ids": _case_unit_ids(task_plan),
    }


def _validate_case_hashes(
    profile_root: Path,
    cases: list[dict],
) -> dict:
    manifest_path = profile_root / "stage2_testset" / "manifest.json"
    manifest = _read_json(manifest_path)
    case_entries = {
        item["case_id"]: item for item in manifest.get("cases", [])
    }
    for case in cases:
        entry = case_entries.get(case["case_id"])
        _require(entry is not None,
                 f"stage2 manifest 缺少案例 {case['case_id']}")
        for filename, expected in entry.get("sha256", {}).items():
            path = case["case_dir"] / filename
            _require(path.is_file(), f"案例文件不存在: {path}")
            actual = sha256_file(path)
            _require(actual == expected,
                     f"{case['case_id']}/{filename} SHA-256 不一致")
    return {
        "manifest_path": str(manifest_path.resolve()),
        "manifest_sha256": sha256_file(manifest_path),
    }


def validate_holdout_boundary(
    profile_root: Path,
    cases: list[dict],
    *,
    unit_model: dict,
    solar_model: dict,
) -> dict:
    split_path = profile_root / "power_model" / "validation_split.json"
    split = _read_json(split_path)
    cutoff = _bj_naive(split["cutoff"])
    allowed_dates = set(split["dates"])
    window_dates_all: set[str] = set()
    for case in cases:
        _require(case["start"] >= cutoff,
                 f"{case['case_id']} 起点早于留出截止")
        # 4.4: validate the WHOLE window [start, end] (inclusive) so a
        # cross-midnight window also requires its next-day minutes to be
        # holdout dates; same-day windows reduce to the old start-date check.
        start = case["start"]
        end = case.get("end", start)
        _require(end >= start, f"{case['case_id']} 预测窗口无效")
        day = start.normalize()
        last_day = end.normalize()
        window_dates = set()
        while day <= last_day:
            window_dates.add(day.date().isoformat())
            day += pd.Timedelta(days=1)
        _require(window_dates <= allowed_dates,
                 f"{case['case_id']} 窗口日期不在留出日期中")
        window_dates_all |= window_dates
    unit_train_end = _bj_naive(
        unit_model["created_from"]["time_end"])
    solar_train_end = _bj_naive(
        solar_model["training"]["time_end"])
    _require(unit_train_end < cutoff, "单机模型训练未在截止日前结束")
    _require(solar_train_end < cutoff, "太阳模型训练未在截止日前结束")
    case_dates = sorted(window_dates_all)
    unit_excluded = set(
        unit_model.get("training_split", {}).get("excluded_dates", []))
    solar_excluded = set(
        solar_model.get("training_split", {}).get("excluded_dates", []))
    _require(set(case_dates) <= unit_excluded,
             "案例日期未列入单机模型排除日期")
    _require(set(case_dates) <= solar_excluded,
             "案例日期未列入太阳模型排除日期")
    return {
        "status": "pass",
        "cutoff": cutoff.isoformat(),
        "case_dates": case_dates,
        "validation_scope": "full_window_inclusive",
        "unit_model_training_end": unit_train_end.isoformat(),
        "solar_model_training_end": solar_train_end.isoformat(),
        "validation_split_path": str(split_path.resolve()),
        "validation_split_sha256": sha256_file(split_path),
        "random_sampling": False,
        "future_soc_load_labels_used_as_prediction_input": False,
        "future_solar_or_phase_forcing_allowed_only_in_declared_mode": True,
    }


def _profile_inputs(profile_root: Path) -> dict:
    contract = _read_json(profile_root / "config" / "stage2_profile.json")
    primary = contract.get("primary", {})
    unit_path = profile_root / primary.get(
        "unit_model_path", "power_model/unit_power_holdout_models.json")
    solar_path = profile_root / primary.get(
        "solar_model_path",
        "power_model/batch_validation_holdout_solar_model.json")
    _require(unit_path.is_file(), f"单机模型不存在: {unit_path}")
    _require(solar_path.is_file(), f"太阳模型不存在: {solar_path}")
    result_path = profile_root / "out" / "energy_v2_result.csv"
    components_path = profile_root / "out" / "energy_v2_components.csv"
    _require(result_path.is_file(), f"实际结果不存在: {result_path}")
    _require(components_path.is_file(), f"组件结果不存在: {components_path}")
    result, result_audit = _read_time_csv(
        result_path, "energy_v2_result")
    components, components_audit = _read_time_csv(
        components_path, "energy_v2_components")
    unit_models = _read_json(unit_path)
    solar_model = _read_json(solar_path)
    curve_path = profile_root / "config" / "v_soc_curve.json"
    design_path = profile_root / "config" / "design_params.json"
    return {
        "contract": contract,
        "primary": primary,
        "unit_path": unit_path,
        "solar_path": solar_path,
        "result_path": result_path,
        "components_path": components_path,
        "unit_models": unit_models,
        "solar_model": solar_model,
        "curve_path": curve_path,
        "design_path": design_path,
        "curve": _read_json(curve_path),
        "design": _read_json(design_path),
        "result": result,
        "components": components,
        "result_audit": result_audit,
        "components_audit": components_audit,
    }


def _default_case_ids(profile_root: Path) -> list[str]:
    manifest = _read_json(profile_root / "stage2_testset" / "manifest.json")
    case_ids = manifest.get("case_ids", [])
    _require(isinstance(case_ids, list) and case_ids,
             "stage2 manifest 没有案例")
    return [str(value) for value in case_ids]


def _prediction_input_document(
    case: dict,
    actual_result_window: pd.DataFrame,
    mode: str,
) -> tuple[dict, list[dict], str]:
    request = copy.deepcopy(case["request"])
    if mode == "forcing_replay":
        phase_segments = _combine_phase_segments(actual_result_window)
        request["prediction"]["phase_segments"] = [
            {
                "start": item["start"].isoformat(),
                "end": item["end"].isoformat(),
                "phase": item["phase"],
            }
            for item in phase_segments
        ]
        phase_source = "actual_telemetry_phase"
    elif mode == "planning_replay":
        raw = request["prediction"].get("phase_segments")
        _require(isinstance(raw, list) and raw,
                 "planning_replay 案例缺少冻结相位分段")
        phase_segments = raw
        phase_source = "retrospective_case_phase_for_empirical_solar_model"
    else:
        raise ReplayError(f"未支持回放模式: {mode}")
    request["prediction"]["tasks"] = copy.deepcopy(
        case["task_plan"].get("tasks", []))
    return request, phase_segments, phase_source


def _run_case_prediction(
    profile: dict,
    case: dict,
    mode: str,
) -> dict:
    start = case["start"]
    end = case["end"]
    result_window = _validate_complete_minute_rows(
        profile["result"], start, end, f"{case['case_id']} result")
    label_result_window = profile["result"].loc[
        (profile["result"]["t"] >= start)
        & (profile["result"]["t"] <= end)
    ].copy().sort_values("t")
    expected_label_times = pd.date_range(start, end, freq="min")
    _require(
        pd.DatetimeIndex(label_result_window["t"]).equals(
            expected_label_times),
        f"{case['case_id']} 实际终点标签分钟不完整")
    components_window = _validate_complete_minute_rows(
        profile["components"], start, end,
        f"{case['case_id']} components")
    request, phase_segments, phase_source = _prediction_input_document(
        case, result_window, mode)
    if mode == "forcing_replay":
        provider = _ForcingSolarProvider(
            _forcing_records(result_window), profile["result_path"])
    else:
        provider = PolynomialSolarPowerProvider(
            profile["solar_model"],
            model_path=profile["solar_path"],
        )
    timeline, summary = forecast_from_plan(
        request,
        profile["unit_path"],
        _SCSSnapshotProvider(
            profile["result"],
            profile["components"],
            profile["unit_models"]["models"],
        ),
        v_soc_curve=profile["curve"],
        design_params=profile["design"],
        solar_provider=provider,
    )
    timeline["t_start_naive"] = timeline["t_start"].map(_bj_naive)
    timeline["t_end_naive"] = timeline["t_end"].map(_bj_naive)
    return {
        "request": request,
        "phase_segments": phase_segments,
        "phase_source": phase_source,
        "phase_independently_predicted": False,
        "timeline": timeline,
        "summary": summary,
        "result_window": result_window,
        "label_result_window": label_result_window,
        "components_window": components_window,
        "solar_provider": provider,
    }


def _state_value_map(
    times: list[pd.Timestamp],
    values: list[float],
    label: str,
) -> dict[pd.Timestamp, float]:
    _require(len(times) == len(values), f"{label} 时间/数值长度不一致")
    result = {}
    for stamp, value in zip(times, values):
        normalized = _bj_naive(stamp)
        if normalized in result:
            raise ReplayError(f"{label} 存在重复时间: {normalized}")
        result[normalized] = float(value)
    return result


def _predicted_state_map(run: dict) -> dict[pd.Timestamp, float]:
    summary = run["summary"]
    times = [_bj_naive(summary["window"]["start"])]
    values = [float(summary["initial_state"]["soc"])]
    times.extend(run["timeline"]["t_end_naive"].tolist())
    values.extend(run["timeline"]["soc_end"].astype(float).tolist())
    return _state_value_map(times, values, "predicted SOC")


def _observed_state_map(case: dict) -> dict[pd.Timestamp, float]:
    frame = case["observed_soc"]
    return _state_value_map(
        frame["t"].tolist(),
        (frame["soc_pct"].astype(float) / 100.0).tolist(),
        f"{case['case_id']} observed SOC",
    )


def _capacity_values(profile: dict) -> dict:
    design = profile["design"]
    capacity_Ah = float(design["battery_capacity_Ah"])
    nominal_V = float(design["bus_nominal_V"])
    soc_floor = float(design["soc_floor"])
    return {
        "capacity_Ah": capacity_Ah,
        "nominal_voltage_V": nominal_V,
        "nominal_energy_kWh": capacity_Ah * nominal_V / 1000.0,
        "soc_floor": soc_floor,
    }


def _state_columns(soc: float | None, capacity: dict) -> dict:
    if soc is None or not math.isfinite(float(soc)):
        return {
            "soc": None,
            "remaining_Ah": None,
            "remaining_nominal_kWh": None,
            "available_to_floor_Ah": None,
            "available_to_floor_nominal_kWh": None,
        }
    value = float(soc)
    available = max(0.0, value - capacity["soc_floor"])
    return {
        "soc": value,
        "remaining_Ah": value * capacity["capacity_Ah"],
        "remaining_nominal_kWh":
            value * capacity["nominal_energy_kWh"],
        "available_to_floor_Ah":
            available * capacity["capacity_Ah"],
        "available_to_floor_nominal_kWh":
            available * capacity["nominal_energy_kWh"],
    }


def _unit_actual_value(components_row: pd.Series, unit_id: str) -> float | None:
    column = f"P_{unit_id}_W"
    if column not in components_row.index:
        return None
    value = pd.to_numeric(
        pd.Series([components_row[column]]), errors="coerce").iloc[0]
    return float(value) if pd.notna(value) else None


def _unit_predicted_value(timeline_row: pd.Series, unit_id: str) -> float | None:
    column = f"P_{unit_id}_W"
    if column not in timeline_row.index:
        return None
    value = pd.to_numeric(
        pd.Series([timeline_row[column]]), errors="coerce").iloc[0]
    return float(value) if pd.notna(value) else None


def _safe_diff(predicted: float | None, observed: float | None) -> float | None:
    if predicted is None or observed is None:
        return None
    if not math.isfinite(predicted) or not math.isfinite(observed):
        return None
    return predicted - observed


def build_replay_series(
    profile: dict,
    case: dict,
    mode: str,
    run: dict,
) -> tuple[pd.DataFrame, dict]:
    start, end = case["start"], case["end"]
    capacity = _capacity_values(profile)
    predicted_states = _predicted_state_map(run)
    observed_states = _observed_state_map(case)
    result = run["result_window"].set_index("t")
    components = run["components_window"].set_index("t")
    timeline = run["timeline"].set_index("t_start_naive")
    expected_state_times = pd.date_range(start, end, freq="min")
    expected_power_times = _expected_minute_grid(start, end)
    rows = []
    dropped_state = 0
    dropped_power = 0

    for stamp in expected_state_times:
        predicted_soc = predicted_states.get(stamp)
        observed_soc = observed_states.get(stamp)
        predicted_state = _state_columns(predicted_soc, capacity)
        observed_state = _state_columns(observed_soc, capacity)
        if observed_soc is None:
            dropped_state += 1
        rows.append({
            "case_id": case["case_id"],
            "mode": mode,
            "sample_kind": "initial" if stamp == start else "state_end",
            "t_start": stamp,
            "t_end": stamp,
            "predicted_soc": predicted_state["soc"],
            "observed_soc": observed_state["soc"],
            "signed_error_soc": _safe_diff(
                predicted_state["soc"], observed_state["soc"]),
            "predicted_remaining_Ah": predicted_state["remaining_Ah"],
            "observed_remaining_Ah": observed_state["remaining_Ah"],
            "predicted_remaining_nominal_kWh":
                predicted_state["remaining_nominal_kWh"],
            "observed_remaining_nominal_kWh":
                observed_state["remaining_nominal_kWh"],
            "predicted_available_to_floor_Ah":
                predicted_state["available_to_floor_Ah"],
            "observed_available_to_floor_Ah":
                observed_state["available_to_floor_Ah"],
            "predicted_available_to_floor_nominal_kWh":
                predicted_state["available_to_floor_nominal_kWh"],
            "observed_available_to_floor_nominal_kWh":
                observed_state["available_to_floor_nominal_kWh"],
            "phase_observed": (
                _phase_kind(result.loc[stamp, "phase"])
                if stamp in result.index else None),
            "phase_predicted": None,
            "state_alignment_valid": observed_soc is not None,
            "power_alignment_valid": None,
        })

    for stamp in expected_power_times:
        end_stamp = stamp + pd.Timedelta(minutes=1)
        predicted_soc = predicted_states.get(end_stamp)
        observed_soc = observed_states.get(end_stamp)
        predicted_state = _state_columns(predicted_soc, capacity)
        observed_state = _state_columns(observed_soc, capacity)
        row_result = result.loc[stamp] if stamp in result.index else None
        row_components = components.loc[stamp] if stamp in components.index else None
        row_timeline = timeline.loc[stamp] if stamp in timeline.index else None
        power_valid = (
            row_result is not None and row_components is not None
            and row_timeline is not None)
        if not power_valid:
            dropped_power += 1
        observed_phase = (
            _phase_kind(row_result["phase"])
            if row_result is not None else None)
        predicted_phase = (
            _phase_kind(row_timeline["phase"])
            if row_timeline is not None and "phase" in row_timeline.index
            else None)
        solar_applicable = observed_phase == "sun"
        if row_result is not None:
            observed_load = float(row_result["P_load"])
            observed_scheme_b = _actual_solar_power(row_result)
            effective_solar = observed_scheme_b if observed_phase != "eclipse" else 0.0
            observed_solar = observed_scheme_b if solar_applicable else None
            observed_charge = max(observed_scheme_b - observed_load, 0.0)
            observed_discharge = max(observed_load - effective_solar, 0.0)
        else:
            observed_load = None
            observed_solar = None
            observed_charge = None
            observed_discharge = None
        if row_timeline is not None:
            predicted_solar = float(row_timeline["solar_power_W"])
            predicted_load = float(row_timeline["total_load_W"])
            predicted_charge = float(row_timeline["battery_charge_bus_W"])
            predicted_discharge_stored = float(
                row_timeline["battery_discharge_stored_W"])
            predicted_discharge_bus = (
                predicted_discharge_stored
                * float(run["summary"]["assumptions"]["eta_discharge"]))
        else:
            predicted_solar = None
            predicted_load = None
            predicted_charge = None
            predicted_discharge_bus = None
        row = {
            "case_id": case["case_id"],
            "mode": mode,
            "sample_kind": "interval",
            "t_start": stamp,
            "t_end": end_stamp,
            "predicted_soc": predicted_state["soc"],
            "observed_soc": observed_state["soc"],
            "signed_error_soc": _safe_diff(
                predicted_state["soc"], observed_state["soc"]),
            "predicted_remaining_Ah": predicted_state["remaining_Ah"],
            "observed_remaining_Ah": observed_state["remaining_Ah"],
            "predicted_remaining_nominal_kWh":
                predicted_state["remaining_nominal_kWh"],
            "observed_remaining_nominal_kWh":
                observed_state["remaining_nominal_kWh"],
            "predicted_available_to_floor_Ah":
                predicted_state["available_to_floor_Ah"],
            "observed_available_to_floor_Ah":
                observed_state["available_to_floor_Ah"],
            "predicted_available_to_floor_nominal_kWh":
                predicted_state["available_to_floor_nominal_kWh"],
            "observed_available_to_floor_nominal_kWh":
                observed_state["available_to_floor_nominal_kWh"],
            "phase_observed": observed_phase,
            "phase_predicted": predicted_phase,
            "phase_match": (
                None if observed_phase is None or predicted_phase is None
                else observed_phase == predicted_phase),
            "solar_comparison_applicable": solar_applicable,
            "predicted_solar_power_W": predicted_solar,
            "observed_solar_power_W": observed_solar,
            "signed_error_solar_power_W": _safe_diff(
                predicted_solar, observed_solar),
            "predicted_total_load_W": predicted_load,
            "observed_total_load_W": observed_load,
            "signed_error_total_load_W": _safe_diff(
                predicted_load, observed_load),
            "predicted_battery_charge_bus_W": predicted_charge,
            "observed_battery_charge_bus_W": observed_charge,
            "signed_error_battery_charge_bus_W": _safe_diff(
                predicted_charge, observed_charge),
            "predicted_battery_discharge_to_bus_W":
                predicted_discharge_bus,
            "observed_battery_discharge_to_bus_W":
                observed_discharge,
            "signed_error_battery_discharge_to_bus_W":
                _safe_diff(predicted_discharge_bus, observed_discharge),
            "state_alignment_valid": observed_soc is not None,
            "power_alignment_valid": power_valid,
        }
        predicted_unit_total = 0.0
        observed_unit_total = 0.0
        for unit_id in case["unit_ids"]:
            predicted_unit = (
                _unit_predicted_value(row_timeline, unit_id)
                if row_timeline is not None else None)
            observed_unit = (
                _unit_actual_value(row_components, unit_id)
                if row_components is not None else None)
            row[f"predicted_unit_power_{unit_id}_W"] = predicted_unit
            row[f"observed_unit_power_{unit_id}_W"] = observed_unit
            row[f"signed_error_unit_power_{unit_id}_W"] = _safe_diff(
                predicted_unit, observed_unit)
            if predicted_unit is not None:
                predicted_unit_total += predicted_unit
            if observed_unit is not None:
                observed_unit_total += observed_unit
        row["predicted_task_unit_power_sum_W"] = (
            predicted_unit_total if row_timeline is not None else None)
        row["observed_task_unit_power_sum_W"] = (
            observed_unit_total if row_components is not None else None)
        row["signed_error_task_unit_power_sum_W"] = _safe_diff(
            row["predicted_task_unit_power_sum_W"],
            row["observed_task_unit_power_sum_W"])
        rows.append(row)
    frame = pd.DataFrame(rows)
    frame["t_start"] = frame["t_start"].map(
        lambda value: _bj_timestamp(value).isoformat()
        if pd.notna(value) else None)
    frame["t_end"] = frame["t_end"].map(
        lambda value: _bj_timestamp(value).isoformat()
        if pd.notna(value) else None)
    audit = {
        "expected_state_samples": len(expected_state_times),
        "expected_power_samples": len(expected_power_times),
        "dropped_state_samples": dropped_state,
        "dropped_power_samples": dropped_power,
        "state_duplicate_rows_removed":
            case["observed_audit"]["exact_duplicate_rows_removed"],
        "result_duplicate_rows_removed":
            profile["result_audit"]["exact_duplicate_rows_removed"],
        "components_duplicate_rows_removed":
            profile["components_audit"]["exact_duplicate_rows_removed"],
        "interpolation_used": False,
        "backfill_used": False,
    }
    return frame, audit


def _numeric_valid(series: pd.Series) -> pd.Series:
    values = pd.to_numeric(series, errors="coerce")
    return values[np.isfinite(values)]


def _rmse(errors: pd.Series) -> float | None:
    values = _numeric_valid(errors)
    if values.empty:
        return None
    return float(math.sqrt(float(np.mean(values.to_numpy() ** 2))))


def _mae(errors: pd.Series) -> float | None:
    values = _numeric_valid(errors.abs())
    return float(values.mean()) if not values.empty else None


def _p95(errors: pd.Series) -> float | None:
    values = _numeric_valid(errors.abs())
    return float(values.quantile(0.95)) if not values.empty else None


def _max_abs(errors: pd.Series) -> float | None:
    values = _numeric_valid(errors.abs())
    return float(values.max()) if not values.empty else None


def _trapezoid_energy(
    frame: pd.DataFrame,
    value_column: str,
) -> tuple[float | None, int]:
    ordered = frame.sort_values("t")
    total_wh = 0.0
    intervals = 0
    for left, right in zip(ordered.iloc[:-1].itertuples(),
                           ordered.iloc[1:].itertuples()):
        duration_s = (right.t - left.t).total_seconds()
        left_value = float(getattr(left, value_column))
        right_value = float(getattr(right, value_column))
        if duration_s <= 0 or duration_s != 60:
            continue
        if not (math.isfinite(left_value) and math.isfinite(right_value)):
            continue
        total_wh += (
            (left_value + right_value) / 2.0
        ) * duration_s / 3600.0
        intervals += 1
    return (total_wh / 1000.0 if intervals else None), intervals


def calculate_replay_metrics(
    series: pd.DataFrame,
    run: dict,
    audit: dict,
    capacity: dict,
    *,
    case_id: str,
    mode: str,
    date: str,
    phase_flags: list[str],
) -> dict:
    state_all = series.loc[series["sample_kind"].isin(
        ["initial", "state_end"])].copy()
    intervals = series.loc[series["sample_kind"] == "interval"].copy()
    # 4.3: detect a dropped window-end state on the UNFILTERED frame so the
    # terminal metric is not silently taken from an earlier aligned minute.
    terminal_row = state_all.iloc[-1] if not state_all.empty else None
    terminal_aligned = bool(
        terminal_row is not None
        and pd.notna(terminal_row["state_alignment_valid"])
        and terminal_row["state_alignment_valid"])
    state = state_all.loc[state_all["state_alignment_valid"].fillna(False)]
    state["soc_signed_error_pp"] = (
        pd.to_numeric(state["signed_error_soc"], errors="coerce") * 100.0)
    state["soc_abs_error_pp"] = state["soc_signed_error_pp"].abs()
    state["available_abs_error_kWh"] = (
        pd.to_numeric(
            state["predicted_available_to_floor_nominal_kWh"],
            errors="coerce")
        - pd.to_numeric(
            state["observed_available_to_floor_nominal_kWh"],
            errors="coerce")
    ).abs()
    terminal = (
        state.iloc[-1]
        if not state.empty and terminal_aligned else None)
    predicted_min = (
        float(pd.to_numeric(state["predicted_soc"]).min())
        if not state.empty else None)
    observed_min = (
        float(pd.to_numeric(state["observed_soc"]).min())
        if not state.empty else None)
    # 4.3: record when the predicted minimum SOC falls on a dropped minute
    # (defensive; with dropped=0 these flags stay inert).
    predicted_all = pd.to_numeric(state_all["predicted_soc"], errors="coerce")
    predicted_min_all = (
        float(predicted_all.min())
        if predicted_all.notna().any() else None)
    audit["terminal_aligned"] = terminal_aligned
    audit["predicted_min_soc_alignment"] = {
        "aligned_subset_min": predicted_min,
        "all_samples_min": predicted_min_all,
        "min_on_dropped_minute": bool(
            predicted_min_all is not None
            and predicted_min is not None
            and predicted_min_all < predicted_min - 1e-12),
    }
    soc_rmse_pp = _rmse(state["soc_abs_error_pp"])
    available_rmse = _rmse(state["available_abs_error_kWh"])
    intervals = intervals.loc[
        intervals["power_alignment_valid"].fillna(False)].copy()
    if "solar_comparison_applicable" in intervals:
        solar_rows = intervals.loc[
            intervals["solar_comparison_applicable"].fillna(False)].copy()
    else:
        solar_rows = intervals.iloc[0:0].copy()
    for name, predicted, observed in (
        ("solar", "predicted_solar_power_W", "observed_solar_power_W"),
        ("load", "predicted_total_load_W", "observed_total_load_W"),
        ("charge", "predicted_battery_charge_bus_W",
         "observed_battery_charge_bus_W"),
        ("discharge", "predicted_battery_discharge_to_bus_W",
         "observed_battery_discharge_to_bus_W"),
    ):
        intervals[f"{name}_error_W"] = (
            pd.to_numeric(intervals[predicted], errors="coerce")
            - pd.to_numeric(intervals[observed], errors="coerce"))
    solar_rows["solar_error_W"] = (
        pd.to_numeric(solar_rows["predicted_solar_power_W"], errors="coerce")
        - pd.to_numeric(solar_rows["observed_solar_power_W"], errors="coerce"))
    solar_rmse = _rmse(solar_rows["solar_error_W"])
    solar_observed = _numeric_valid(solar_rows["observed_solar_power_W"])
    solar_nrmse = (
        solar_rmse / float(solar_observed.mean()) * 100.0
        if solar_rmse is not None and not solar_observed.empty
        and abs(float(solar_observed.mean())) > 1e-12
        else None)
    load_rmse = _rmse(intervals["load_error_W"])
    load_observed = _numeric_valid(intervals["observed_total_load_W"])
    load_nrmse = (
        load_rmse / float(load_observed.mean()) * 100.0
        if load_rmse is not None and not load_observed.empty
        and abs(float(load_observed.mean())) > 1e-12
        else None)

    actual_energy_frame = run["label_result_window"].copy()
    actual_energy_frame["solar_proxy_W"] = [
        _actual_solar_power(row) for row in actual_energy_frame.itertuples()
    ]
    observed_load_energy, load_energy_intervals = _trapezoid_energy(
        actual_energy_frame, "P_load")
    all_sun = bool(phase_flags) and all(
        value == "sun" for value in phase_flags)
    observed_solar_energy = (
        _trapezoid_energy(actual_energy_frame, "solar_proxy_W")[0]
        if all_sun else None)
    predicted_solar_energy = float(
        run["summary"]["energy"]["solar_to_bus_kWh"])
    predicted_load_energy = float(run["summary"]["energy"]["load_kWh"])
    observed_solar_energy = (
        observed_solar_energy if all_sun else None)
    solar_energy_abs = (
        _relative_error_abs(predicted_solar_energy, observed_solar_energy)
        if observed_solar_energy is not None else None)
    solar_energy_signed = (
        _relative_error_signed(predicted_solar_energy, observed_solar_energy)
        if observed_solar_energy is not None else None)
    load_energy_abs = (
        _relative_error_abs(predicted_load_energy, observed_load_energy)
        if observed_load_energy is not None else None)
    load_energy_signed = (
        _relative_error_signed(predicted_load_energy, observed_load_energy)
        if observed_load_energy is not None else None)
    predicted_net = predicted_solar_energy - predicted_load_energy
    observed_net = (
        observed_solar_energy - observed_load_energy
        if observed_solar_energy is not None
        and observed_load_energy is not None else None)
    terminal_error_kWh = (
        (float(terminal["predicted_soc"]) - float(terminal["observed_soc"]))
        * capacity["nominal_energy_kWh"]
        if terminal is not None else None)
    net_energy_error_kWh = (
        predicted_net - observed_net
        if observed_net is not None else None)
    phase_mismatches = int(
        intervals["phase_match"].eq(False).sum())
    soc_values = _numeric_valid(state["observed_soc"])
    unique_soc = sorted(set(round(float(value), 12) for value in soc_values))
    positive_steps = [
        (right - left) * 100.0
        for left, right in zip(unique_soc, unique_soc[1:])
        if right > left
    ]
    predicted_unit_nrmse = []
    for unit_id in sorted({
        column.removeprefix("predicted_unit_power_").removesuffix("_W")
        for column in intervals.columns
        if column.startswith("predicted_unit_power_")
    }):
        predicted_column = f"predicted_unit_power_{unit_id}_W"
        observed_column = f"observed_unit_power_{unit_id}_W"
        errors = (
            pd.to_numeric(intervals[predicted_column], errors="coerce")
            - pd.to_numeric(intervals[observed_column], errors="coerce"))
        rmse = _rmse(errors)
        observed_values = _numeric_valid(intervals[observed_column])
        if (rmse is not None and not observed_values.empty
                and abs(float(observed_values.mean())) > 1e-12):
            predicted_unit_nrmse.append(
                rmse / float(observed_values.mean()) * 100.0)
    result = {
        "case_id": case_id,
        "mode": mode,
        "date": date,
        "phase_flags": "/".join(sorted(set(phase_flags))),
        "aligned_state_samples": int(len(state)),
        "aligned_power_samples": int(len(intervals)),
        "solar_valid_samples": int(len(solar_rows)),
        "dropped_state_samples": int(audit["dropped_state_samples"]),
        "dropped_power_samples": int(audit["dropped_power_samples"]),
        "soc_curve_mae_pp": _mae(state["soc_abs_error_pp"]),
        "soc_curve_rmse_pp": soc_rmse_pp,
        "soc_curve_p95_abs_error_pp": _p95(state["soc_abs_error_pp"]),
        "soc_curve_max_abs_error_pp": _max_abs(state["soc_abs_error_pp"]),
        "soc_curve_nrmse_pct": soc_rmse_pp,
        "terminal_soc_signed_error_pp": (
            float(terminal["soc_signed_error_pp"])
            if terminal is not None else None),
        "terminal_soc_abs_error_pp": (
            abs(float(terminal["soc_signed_error_pp"]))
            if terminal is not None else None),
        "minimum_soc_abs_error_pp": (
            abs(predicted_min - observed_min)
            * 100.0
            if predicted_min is not None and observed_min is not None else None),
        "available_energy_curve_rmse_kWh": available_rmse,
        "available_energy_curve_nrmse_pct": (
            available_rmse / capacity["nominal_energy_kWh"] * 100.0
            if available_rmse is not None else None),
        "solar_power_rmse_W": solar_rmse,
        "solar_power_nrmse_pct": solar_nrmse,
        "load_power_rmse_W": load_rmse,
        "load_power_nrmse_pct": load_nrmse,
        "battery_charge_power_rmse_W": _rmse(intervals["charge_error_W"]),
        "battery_discharge_power_rmse_W": _rmse(
            intervals["discharge_error_W"]),
        "solar_energy_predicted_kWh": predicted_solar_energy,
        "solar_energy_observed_kWh": observed_solar_energy,
        "solar_energy_signed_relative_error_pct": solar_energy_signed,
        "solar_energy_abs_relative_error_pct": solar_energy_abs,
        "load_energy_predicted_kWh": predicted_load_energy,
        "load_energy_observed_kWh": observed_load_energy,
        "load_energy_signed_relative_error_pct": load_energy_signed,
        "load_energy_abs_relative_error_pct": load_energy_abs,
        "predicted_net_energy_kWh": predicted_net,
        "observed_net_energy_kWh": observed_net,
        "net_energy_error_kWh": net_energy_error_kWh,
        "terminal_soc_energy_error_kWh": terminal_error_kWh,
        "bookkeeping_residual_kWh": (
            terminal_error_kWh - net_energy_error_kWh
            if terminal_error_kWh is not None
            and net_energy_error_kWh is not None else None),
        "phase_mismatch_count": phase_mismatches,
        "phase_independently_predicted":
            bool(run["phase_independently_predicted"]),
        "phase_source": run["phase_source"],
        "observed_soc_unique_count": len(unique_soc),
        "observed_soc_span_pp": (
            (unique_soc[-1] - unique_soc[0]) * 100.0
            if unique_soc else None),
        "observed_soc_min_step_pp": (
            min(positive_steps) if positive_steps else None),
        "task_unit_power_nrmse_mean_pct": (
            float(np.mean(predicted_unit_nrmse))
            if predicted_unit_nrmse else None),
        "load_energy_integration_intervals": load_energy_intervals,
        "solar_energy_integration_applicable": all_sun,
        "task_origin": TASK_ORIGIN,
        "solar_reference": "scheme_b_proxy",
        "battery_reference": (
            "inferred bus surplus/deficit; not independent battery measurement"),
        "soc_reference": "TMD019_v_soc_minute_mapping",
        "error_attribution": (
            "forcing_replay isolates task/background-load, battery "
            "bookkeeping and V-SOC quantization because solar and phase are "
            "forced from retrospective telemetry"
            if mode == "forcing_replay" else
            "planning_replay additionally includes empirical solar-proxy "
            "error; phase is supplied from the frozen case and is not "
            "independently predicted"),
    }
    return _json_safe(result)


AGGREGATED_METRICS = (
    "soc_curve_mae_pp",
    "soc_curve_rmse_pp",
    "soc_curve_p95_abs_error_pp",
    "soc_curve_max_abs_error_pp",
    "soc_curve_nrmse_pct",
    "terminal_soc_abs_error_pp",
    "minimum_soc_abs_error_pp",
    "available_energy_curve_rmse_kWh",
    "available_energy_curve_nrmse_pct",
    "solar_power_rmse_W",
    "solar_power_nrmse_pct",
    "load_power_rmse_W",
    "load_power_nrmse_pct",
    "battery_charge_power_rmse_W",
    "battery_discharge_power_rmse_W",
    "solar_energy_abs_relative_error_pct",
    "load_energy_abs_relative_error_pct",
    "task_unit_power_nrmse_mean_pct",
)


def _aggregate_mode(metrics_frame: pd.DataFrame, mode: str) -> dict:
    subset = metrics_frame.loc[metrics_frame["mode"] == mode].copy()
    _require(not subset.empty, f"{mode} 没有案例指标")
    metric_summary = {}
    # 4.19: equal weight per DATE. Cases sharing a date are averaged within
    # the date first, then dates are averaged. With one case per date (the
    # current five-case set) this is bit-identical to the old case mean.
    date_groups = subset.groupby("date", sort=False)
    for metric in AGGREGATED_METRICS:
        date_means = []
        for _, group in date_groups:
            values = _numeric_valid(group[metric])
            if not values.empty:
                date_means.append(float(values.mean()))
        metric_summary[metric] = (
            float(pd.Series(date_means, dtype=float).mean())
            if date_means else None)
    vector = {
        metric: metric_summary.get(metric)
        for metric in CONVERGENCE_VECTOR
    }
    return {
        "mode": mode,
        "n_cases": int(len(subset)),
        "effective_dates": int(subset["date"].nunique()),
        "metric_weighting": "date_equal_weight",
        "case_ids": subset["case_id"].tolist(),
        "aligned_state_samples": int(
            subset["aligned_state_samples"].sum()),
        "aligned_power_samples": int(
            subset["aligned_power_samples"].sum()),
        "dropped_state_samples": int(
            subset["dropped_state_samples"].sum()),
        "dropped_power_samples": int(
            subset["dropped_power_samples"].sum()),
        "metrics": metric_summary,
        "convergence_vector": vector,
    }


def _by_phase_summary(metrics_frame: pd.DataFrame, mode: str) -> dict:
    subset = metrics_frame.loc[metrics_frame["mode"] == mode].copy()
    result = {}
    for phase in ("sun", "eclipse"):
        phase_rows = subset.loc[subset["phase_flags"] == phase]
        if phase_rows.empty:
            result[phase] = {"n_cases": 0, "metrics": {}}
            continue
        result[phase] = {
            "n_cases": int(len(phase_rows)),
            "case_ids": phase_rows["case_id"].tolist(),
            "metrics": {
                metric: (
                    float(_numeric_valid(phase_rows[metric]).mean())
                    if not _numeric_valid(phase_rows[metric]).empty else None)
                for metric in AGGREGATED_METRICS
            },
        }
    return result


def _git_commit(repo_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def _provenance(profile_root: Path, profile: dict) -> dict:
    repo_root = profile_root.parents[2]
    code_paths = {
        "replay_advanced_forecast.py": Path(__file__),
        "unit_power_model.py": Path(__file__).parent / "unit_power_model.py",
        "solar_power_provider.py":
            Path(__file__).parent / "solar_power_provider.py",
        "stage2_cases.py": Path(__file__).parent / "stage2_cases.py",
    }
    return {
        "repo_commit": _git_commit(repo_root),
        "code_sha256": {
            name: sha256_file(path) for name, path in code_paths.items()
        },
        "inputs_sha256": {
            "energy_v2_result.csv": sha256_file(profile["result_path"]),
            "energy_v2_components.csv":
                sha256_file(profile["components_path"]),
            "unit_power_model": sha256_file(profile["unit_path"]),
            "solar_power_model": sha256_file(profile["solar_path"]),
            "v_soc_curve": sha256_file(profile["curve_path"]),
            "design_params": sha256_file(profile["design_path"]),
        },
        "paths": {
            "profile_root": str(profile_root.resolve()),
            "result": str(profile["result_path"].resolve()),
            "components": str(profile["components_path"].resolve()),
            "unit_model": str(profile["unit_path"].resolve()),
            "solar_model": str(profile["solar_path"].resolve()),
        },
    }


def _read_history(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    document = _read_json(path)
    entries = document.get("entries", [])
    _require(isinstance(entries, list), "历史台账 entries 必须为列表")
    return entries


def _relative_improvement_pct(previous: float | None,
                              current: float | None) -> float | None:
    if previous is None or current is None:
        return None
    if abs(previous) <= 1e-12:
        return 100.0 if current < previous else 0.0
    return (previous - current) / abs(previous) * 100.0


def _convergence_decision(
    previous: dict | None,
    current: dict,
    mode: str,
    case_set: str,
) -> dict:
    current_metrics = current["metrics"]
    missing_current = [
        metric for metric in CONVERGENCE_VECTOR
        if current_metrics.get(metric) is None
    ]
    if previous is None:
        if missing_current:
            return {
                "status": "REJECT",
                "baseline": False,
                "reason": (
                    "convergence vector incomplete: "
                    + ", ".join(missing_current)
                    + " missing; baseline not established"),
                "relative_change_pct": {},
                "rule": ACCEPTANCE_RULE,
            }
        return {
            "status": "PASS",
            "baseline": True,
            "reason": "baseline established; no previous same-mode PASS run",
            "relative_change_pct": {},
            "rule": ACCEPTANCE_RULE,
        }
    previous_metrics = previous["metrics"]
    relative = {
        metric: _relative_improvement_pct(
            previous_metrics.get(metric), current_metrics.get(metric))
        for metric in (
            *CONVERGENCE_VECTOR,
            "solar_power_nrmse_pct",
            "load_power_nrmse_pct",
        )
    }
    non_worse = not missing_current and all(
        previous_metrics.get(metric) is None
        or current_metrics[metric] <= previous_metrics[metric] + 1e-12
        for metric in CONVERGENCE_VECTOR
    )
    improvements = [
        value for metric, value in relative.items()
        if metric in CONVERGENCE_VECTOR and value is not None
    ]
    improvement_met = bool(improvements and max(improvements) >= 5.0)
    solar_load_ok = True
    for metric in ("solar_power_nrmse_pct", "load_power_nrmse_pct"):
        before = previous_metrics.get(metric)
        after = current_metrics.get(metric)
        if before is None or after is None:
            continue
        if after > before * 1.10 + 0.5:
            solar_load_ok = False
    status = "PASS" if (
        non_worse and improvement_met and solar_load_ok) else "REJECT"
    reason_parts = [
        "convergence vector non-worse" if non_worse
        else "convergence vector worsened",
        ">=5% improvement met" if improvement_met
        else "no convergence metric improved by >=5%",
        "solar/load not significantly worse" if solar_load_ok
        else "solar/load significantly worsened",
    ]
    if missing_current:
        reason_parts.insert(0, (
            "convergence vector incomplete: "
            + ", ".join(missing_current) + " missing"))
    return {
        "status": status,
        "baseline": False,
        "reason": "; ".join(reason_parts),
        "relative_change_pct": relative,
        "previous_run_id": previous.get("run_id"),
        "mode": mode,
        "case_set": case_set,
        "rule": ACCEPTANCE_RULE,
    }


def update_convergence_history(
    history_dir: Path,
    summary: dict,
    *,
    recorded_at: str,
    allow_existing_run: bool = False,
) -> dict:
    history_dir.mkdir(parents=True, exist_ok=True)
    json_path = history_dir / "convergence_history.json"
    csv_path = history_dir / "convergence_history.csv"
    entries = _read_history(json_path)
    if not allow_existing_run and any(
            entry.get("run_id") == summary["run_id"] for entry in entries):
        raise ReplayError(
            f"run_id 已存在，拒绝覆盖历史台账: {summary['run_id']}")
    new_entries = []
    for mode in summary["modes"]:
        aggregate = summary["mode_summary"][mode]
        # 4.2: only PASS runs anchor the ratchet; a REJECT run must never
        # become the next baseline. With no PASS history previous is None and
        # the first_run baseline logic applies (see ACCEPTANCE_RULE).
        previous = next((
            entry for entry in reversed(entries)
            if entry.get("mode") == mode
            and entry.get("case_set") == summary["case_set"]
            and entry.get("status") == "PASS"
        ), None)
        decision = _convergence_decision(
            previous, aggregate, mode, summary["case_set"])
        vector = aggregate["convergence_vector"]
        metrics = aggregate["metrics"]
        entry = {
            "run_id": summary["run_id"],
            "recorded_at": recorded_at,
            "mode": mode,
            "case_set": summary["case_set"],
            "case_ids": summary["case_ids"],
            "status": decision["status"],
            "baseline_established": decision["baseline"],
            "decision_reason": decision["reason"],
            "acceptance_rule": ACCEPTANCE_RULE,
            "convergence_vector": vector,
            "metrics": metrics,
            "relative_change_vs_previous_pct":
                decision["relative_change_pct"],
            "solar_power_nrmse_pct":
                metrics.get("solar_power_nrmse_pct"),
            "load_power_nrmse_pct":
                metrics.get("load_power_nrmse_pct"),
            "aligned_state_samples":
                aggregate["aligned_state_samples"],
            "aligned_power_samples":
                aggregate["aligned_power_samples"],
            "dropped_state_samples":
                aggregate["dropped_state_samples"],
            "dropped_power_samples":
                aggregate["dropped_power_samples"],
            "effective_dates": aggregate["effective_dates"],
            "code_sha256": summary["provenance"]["code_sha256"],
            "model_sha256": summary["provenance"]["inputs_sha256"],
            "repo_commit": summary["provenance"]["repo_commit"],
            "task_origin": summary["task_origin"],
            "phase_source": summary["mode_contract"][mode]["phase_source"],
            "phase_independently_predicted":
                summary["mode_contract"][mode][
                    "phase_independently_predicted"],
        }
        new_entries.append(_json_safe(entry))
    entries.extend(new_entries)
    history_doc = {
        "schema_version": SCHEMA_VERSION,
        "satellite_id": summary["satellite_id"],
        "metric_registry": METRIC_REGISTRY,
        "convergence_vector": list(CONVERGENCE_VECTOR),
        "acceptance_rule": ACCEPTANCE_RULE,
        "entries": entries,
    }
    _atomic_write_text(
        json_path,
        json.dumps(history_doc, ensure_ascii=False, indent=2,
                   allow_nan=False),
    )
    flat_rows = []
    for entry in entries:
        vector = entry.get("convergence_vector", {})
        relative = entry.get("relative_change_vs_previous_pct", {})
        flat_rows.append({
            "run_id": entry["run_id"],
            "recorded_at": entry["recorded_at"],
            "mode": entry["mode"],
            "case_set": entry["case_set"],
            "case_ids": "|".join(entry.get("case_ids", [])),
            "status": entry["status"],
            "baseline_established": entry["baseline_established"],
            "soc_curve_nrmse_pct":
                vector.get("soc_curve_nrmse_pct"),
            "soc_curve_nrmse_rel_improvement_pct":
                relative.get("soc_curve_nrmse_pct"),
            "terminal_soc_abs_error_pp":
                vector.get("terminal_soc_abs_error_pp"),
            "terminal_soc_rel_improvement_pct":
                relative.get("terminal_soc_abs_error_pp"),
            "minimum_soc_abs_error_pp":
                vector.get("minimum_soc_abs_error_pp"),
            "minimum_soc_rel_improvement_pct":
                relative.get("minimum_soc_abs_error_pp"),
            "solar_power_nrmse_pct":
                entry.get("solar_power_nrmse_pct"),
            "load_power_nrmse_pct":
                entry.get("load_power_nrmse_pct"),
            "aligned_state_samples":
                entry.get("aligned_state_samples"),
            "aligned_power_samples":
                entry.get("aligned_power_samples"),
            "dropped_state_samples":
                entry.get("dropped_state_samples"),
            "dropped_power_samples":
                entry.get("dropped_power_samples"),
            "effective_dates": entry.get("effective_dates"),
            "repo_commit": entry.get("repo_commit"),
            "task_origin": entry.get("task_origin"),
            "phase_source": entry.get("phase_source"),
            "phase_independently_predicted":
                entry.get("phase_independently_predicted"),
            "decision_reason": entry.get("decision_reason"),
        })
    _atomic_write_frame(pd.DataFrame(flat_rows), csv_path)
    return {
        "json_path": json_path.resolve(),
        "csv_path": csv_path.resolve(),
        "appended_entries": new_entries,
        "total_entries": len(entries),
    }


def _case_chart_frame(series: pd.DataFrame, case_id: str) -> pd.DataFrame:
    subset = series.loc[series["case_id"] == case_id].copy()
    observed = subset.loc[
        subset["mode"] == "forcing_replay",
        ["t_start", "sample_kind", "observed_soc",
         "observed_available_to_floor_nominal_kWh",
         "observed_solar_power_W", "observed_total_load_W",
         "observed_battery_charge_bus_W",
         "observed_battery_discharge_to_bus_W",
         "observed_task_unit_power_sum_W"]]
    observed = observed.drop_duplicates(["t_start", "sample_kind"])
    forcing = subset.loc[subset["mode"] == "forcing_replay", [
        "t_start", "sample_kind", "predicted_soc",
        "predicted_available_to_floor_nominal_kWh",
        "predicted_solar_power_W", "predicted_total_load_W",
        "predicted_battery_charge_bus_W",
        "predicted_battery_discharge_to_bus_W",
        "predicted_task_unit_power_sum_W",
        "signed_error_soc"]].copy()
    forcing = forcing.rename(columns={
        "predicted_soc": "forcing_soc",
        "predicted_available_to_floor_nominal_kWh":
            "forcing_available_kWh",
        "predicted_solar_power_W": "forcing_solar_W",
        "predicted_total_load_W": "forcing_load_W",
        "predicted_battery_charge_bus_W": "forcing_charge_W",
        "predicted_battery_discharge_to_bus_W": "forcing_discharge_W",
        "predicted_task_unit_power_sum_W": "forcing_task_unit_W",
        "signed_error_soc": "forcing_soc_error",
    })
    planning = subset.loc[subset["mode"] == "planning_replay", [
        "t_start", "sample_kind", "predicted_soc",
        "predicted_available_to_floor_nominal_kWh",
        "predicted_solar_power_W", "predicted_total_load_W",
        "predicted_battery_charge_bus_W",
        "predicted_battery_discharge_to_bus_W",
        "predicted_task_unit_power_sum_W",
        "signed_error_soc"]].copy()
    planning = planning.rename(columns={
        "predicted_soc": "planning_soc",
        "predicted_available_to_floor_nominal_kWh":
            "planning_available_kWh",
        "predicted_solar_power_W": "planning_solar_W",
        "predicted_total_load_W": "planning_load_W",
        "predicted_battery_charge_bus_W": "planning_charge_W",
        "predicted_battery_discharge_to_bus_W": "planning_discharge_W",
        "predicted_task_unit_power_sum_W": "planning_task_unit_W",
        "signed_error_soc": "planning_soc_error",
    })
    result = observed.merge(
        forcing, on=["t_start", "sample_kind"], how="outer").merge(
        planning, on=["t_start", "sample_kind"], how="outer")
    result["t_start"] = pd.to_datetime(result["t_start"])
    return result.sort_values("t_start")


def _fmt_metric(value: Any, digits: int = 4) -> str:
    if value is None or not isinstance(value, (int, float, np.number)):
        return "N/A"
    number = float(value)
    return f"{number:.{digits}f}" if math.isfinite(number) else "N/A"


def render_replay_html(summary: dict, series: pd.DataFrame) -> str:
    metric_rows = []
    for mode in summary["modes"]:
        aggregate = summary["mode_summary"][mode]
        metrics = aggregate["metrics"]
        metric_rows.append(
            "<tr>"
            f"<td>{html.escape(mode)}</td>"
            f"<td>{_fmt_metric(metrics.get('soc_curve_mae_pp'))} ↓</td>"
            f"<td>{_fmt_metric(metrics.get('soc_curve_rmse_pp'))} ↓</td>"
            f"<td>{_fmt_metric(metrics.get('terminal_soc_abs_error_pp'))} ↓</td>"
            f"<td>{_fmt_metric(metrics.get('minimum_soc_abs_error_pp'))} ↓</td>"
            f"<td>{_fmt_metric(metrics.get('available_energy_curve_nrmse_pct'))} ↓</td>"
            f"<td>{_fmt_metric(metrics.get('solar_power_nrmse_pct'))} ↓</td>"
            f"<td>{_fmt_metric(metrics.get('load_power_nrmse_pct'))} ↓</td>"
            "</tr>")
    case_sections = []
    for case_id in summary["case_ids"]:
        frame = _case_chart_frame(series, case_id)
        state = frame.loc[
            frame["sample_kind"].isin(["initial", "state_end"])
            & frame["observed_soc"].notna()].copy()
        interval = frame.loc[
            (frame["sample_kind"] == "interval")
            & frame["observed_total_load_W"].notna()].copy()
        charts = [
            _svg_chart(
                state,
                f"{case_id} 实际与预测 SOC",
                [
                    ("observed_soc", "实际 SOC"),
                    ("forcing_soc", "forcing 预测 SOC"),
                    ("planning_soc", "planning 预测 SOC"),
                ],
                y_unit="SOC",
            ),
            _svg_chart(
                state,
                f"{case_id} 到 SOC floor 的可用能量",
                [
                    ("observed_available_to_floor_nominal_kWh", "实际"),
                    ("forcing_available_kWh", "forcing"),
                    ("planning_available_kWh", "planning"),
                ],
                y_unit="kWh",
            ),
            _svg_chart(
                interval,
                f"{case_id} 太阳阵与负载",
                [
                    ("observed_solar_power_W", "实际太阳代理"),
                    ("planning_solar_W", "planning 太阳"),
                    ("observed_total_load_W", "实际总负载"),
                    ("planning_load_W", "planning 总负载"),
                ],
                y_unit="W",
            ),
            _svg_chart(
                interval,
                f"{case_id} 电池母线充放电",
                [
                    ("observed_battery_charge_bus_W", "实际充电"),
                    ("planning_charge_W", "planning 充电"),
                    ("observed_battery_discharge_to_bus_W", "实际放电"),
                    ("planning_discharge_W", "planning 放电"),
                ],
                y_unit="W",
            ),
            _svg_chart(
                interval,
                f"{case_id} 任务单机合计功率",
                [
                    ("observed_task_unit_power_sum_W", "实际任务单机合计"),
                    ("forcing_task_unit_W", "forcing 预测"),
                    ("planning_task_unit_W", "planning 预测"),
                ],
                y_unit="W",
            ),
            _svg_chart(
                state,
                f"{case_id} SOC 误差",
                [
                    ("forcing_soc_error", "forcing SOC error"),
                    ("planning_soc_error", "planning SOC error"),
                ],
                y_unit="SOC fraction",
            ),
        ]
        unit_columns = sorted({
            column.removeprefix("predicted_unit_power_").removesuffix("_W")
            for column in series.columns
            if column.startswith("predicted_unit_power_")
            and series.loc[series["case_id"] == case_id, column].notna().any()
        })
        unit_charts = []
        for unit_id in unit_columns:
            unit_frame = interval.copy()
            unit_frame[f"forced_unit_{unit_id}"] = pd.to_numeric(
                series.loc[
                    (series["case_id"] == case_id)
                    & (series["mode"] == "forcing_replay")
                    & (series["sample_kind"] == "interval"),
                    f"predicted_unit_power_{unit_id}_W",
                ], errors="coerce").to_numpy()
            unit_frame[f"planning_unit_{unit_id}"] = pd.to_numeric(
                series.loc[
                    (series["case_id"] == case_id)
                    & (series["mode"] == "planning_replay")
                    & (series["sample_kind"] == "interval"),
                    f"predicted_unit_power_{unit_id}_W",
                ], errors="coerce").to_numpy()
            unit_frame[f"observed_unit_{unit_id}"] = pd.to_numeric(
                series.loc[
                    (series["case_id"] == case_id)
                    & (series["mode"] == "forcing_replay")
                    & (series["sample_kind"] == "interval"),
                    f"observed_unit_power_{unit_id}_W",
                ], errors="coerce").to_numpy()
            unit_charts.append(_svg_chart(
                unit_frame,
                f"{case_id} {unit_id} 功率",
                [
                    (f"observed_unit_{unit_id}", "实际"),
                    (f"forced_unit_{unit_id}", "forcing"),
                    (f"planning_unit_{unit_id}", "planning"),
                ],
                y_unit="W",
            ))
        case_sections.append(
            f"<section><h2>{html.escape(case_id)}</h2>"
            + "".join(f"<div class='chart'>{chart}</div>" for chart in charts)
            + ("<details><summary>逐单机曲线</summary>"
               + "".join(
                   f"<div class='chart'>{chart}</div>"
                   for chart in unit_charts)
               + "</details>" if unit_charts else "")
            + "</section>")
    case_metrics_rows = []
    for item in summary["case_metrics"]:
        case_metrics_rows.append(
            "<tr>"
            f"<td>{item['case_id']}</td>"
            f"<td>{item['mode']}</td>"
            f"<td>{item['phase_flags']}</td>"
            f"<td>{_fmt_metric(item['soc_curve_mae_pp'])} ↓</td>"
            f"<td>{_fmt_metric(item['terminal_soc_abs_error_pp'])} ↓</td>"
            f"<td>{_fmt_metric(item['minimum_soc_abs_error_pp'])} ↓</td>"
            f"<td>{_fmt_metric(item['available_energy_curve_nrmse_pct'])} ↓</td>"
            f"<td>{_fmt_metric(item['solar_power_nrmse_pct'])} ↓</td>"
            f"<td>{_fmt_metric(item['load_power_nrmse_pct'])} ↓</td>"
            "</tr>")
    history_note = "".join(
        f"<li>{html.escape(entry['mode'])}: "
        f"{html.escape(entry['status'])} — "
        f"{html.escape(entry['decision_reason'])}</li>"
        for entry in summary["history"]["appended_entries"])
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PBE 真实在轨回放与收敛评估</title>
<style>
body {{ margin:0; font-family:"Segoe UI","Microsoft YaHei",sans-serif;
       background:#f5f7f8; color:#263238; }}
main {{ max-width:1220px; margin:0 auto; padding:28px; }}
h1 {{ margin-bottom:6px; }}
h2 {{ font-size:20px; margin-top:0; }}
section {{ background:#fff; border-radius:10px; padding:18px;
           margin:18px 0; box-shadow:0 2px 12px rgba(38,50,56,.07); }}
.chart {{ margin:16px 0; border-top:1px solid #eceff1; padding-top:12px; }}
table {{ border-collapse:collapse; width:100%; font-size:13px; }}
th,td {{ border-bottom:1px solid #eceff1; padding:8px; text-align:left; }}
th {{ background:#eceff1; }}
.note {{ background:#fff8e1; border-left:4px solid #f9a825;
         padding:12px 14px; }}
.cards {{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px; }}
.card {{ background:#fff; border-radius:9px; padding:14px;
         box-shadow:0 2px 10px rgba(38,50,56,.06); }}
.card b {{ display:block; color:#607d8b; font-size:12px; }}
.card span {{ font-size:20px; font-weight:650; }}
details {{ margin-top:12px; }}
summary {{ cursor:pointer; font-weight:600; }}
</style>
</head>
<body><main>
<h1>PBE 真实在轨回放与收敛评估</h1>
<p>SCS-01-01，留出案例 {html.escape(", ".join(summary["case_ids"]))}；
run_id <code>{html.escape(summary["run_id"])}</code>。</p>
<div class="note">
两档评分独立展示。forcing_replay 使用实际回看相位与方案B太阳代理；
planning_replay 使用冻结相位和时序留出经验太阳模型。没有真实可用
TLE/姿态产品，因此本页不证明物理轨道模型已在轨验证。
</div>
<div class="cards">
  <div class="card"><b>任务来源</b><span>{html.escape(summary["task_origin"])}</span></div>
  <div class="card"><b>SOC 标签</b><span>TMD019 → V-SOC</span></div>
  <div class="card"><b>未来标签</b><span>仅用于回放对照</span></div>
</div>
<section><h2>总体指标</h2>
<table><thead><tr><th>模式</th><th>SOC MAE pp ↓</th>
<th>SOC RMSE pp ↓</th><th>终端 SOC pp ↓</th>
<th>最低 SOC pp ↓</th><th>可用能量 NRMSE % ↓</th>
<th>太阳 NRMSE % ↓</th><th>负载 NRMSE % ↓</th></tr></thead>
<tbody>{''.join(metric_rows)}</tbody></table></section>
<section><h2>收敛台账</h2><ul>{history_note}</ul></section>
<section><h2>逐窗口指标</h2>
<table><thead><tr><th>案例</th><th>模式</th><th>相位</th>
<th>SOC MAE pp ↓</th><th>终端 SOC pp ↓</th>
<th>最低 SOC pp ↓</th><th>可用能量 NRMSE % ↓</th>
<th>太阳 NRMSE % ↓</th><th>负载 NRMSE % ↓</th></tr></thead>
<tbody>{''.join(case_metrics_rows)}</tbody></table></section>
{''.join(case_sections)}
</main></body></html>"""


def run_replay(
    profile_dir: str | Path,
    *,
    cases: list[str] | None = None,
    modes: list[str] | tuple[str, ...] = MODES,
    run_id: str | None = None,
    recorded_at: str | None = None,
    out_dir: str | Path | None = None,
    history_dir: str | Path | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    profile_root = Path(profile_dir).resolve()
    profile = _profile_inputs(profile_root)
    selected_modes = tuple(modes)
    _require(selected_modes, "至少选择一个回放模式")
    _require(all(mode in MODES for mode in selected_modes),
             f"回放模式必须属于 {MODES}")
    case_ids = cases or _default_case_ids(profile_root)
    case_records = [
        _load_case(profile_root, case_id) for case_id in case_ids
    ]
    hash_audit = _validate_case_hashes(profile_root, case_records)
    holdout = validate_holdout_boundary(
        profile_root,
        case_records,
        unit_model=profile["unit_models"],
        solar_model=profile["solar_model"],
    )
    context = datetime.now(TIMEZONE)
    run_id = run_id or context.strftime("real-replay-%Y%m%dT%H%M%S%z")
    recorded_at = recorded_at or context.isoformat(timespec="seconds")
    all_series = []
    metric_rows = []
    mode_contract = {}
    for mode in selected_modes:
        mode_series = []
        mode_metric_rows = []
        for case in case_records:
            run = _run_case_prediction(profile, case, mode)
            series, audit = build_replay_series(profile, case, mode, run)
            phases = [
                _phase_kind(value)
                for value in run["result_window"]["phase"].tolist()
            ]
            metrics = calculate_replay_metrics(
                series, run, audit, _capacity_values(profile),
                case_id=case["case_id"],
                mode=mode,
                date=case["start"].date().isoformat(),
                phase_flags=phases,
            )
            series["task_origin"] = TASK_ORIGIN
            series["soc_reference"] = "TMD019_v_soc_minute_mapping"
            series["solar_reference"] = "scheme_b_proxy"
            series["battery_reference"] = (
                "inferred_bus_surplus_deficit_not_independent_measurement")
            series["phase_source"] = run["phase_source"]
            mode_series.append(series)
            mode_metric_rows.append(metrics)
        mode_frame = pd.concat(mode_series, ignore_index=True)
        all_series.append(mode_frame)
        metric_rows.extend(mode_metric_rows)
        mode_contract[mode] = {
            "description": (
                "actual retrospective phase and scheme-B solar proxy forcing"
                if mode == "forcing_replay" else
                "empirical holdout solar model with frozen case phase"),
            "phase_source": (
                "actual_telemetry_phase"
                if mode == "forcing_replay" else
                "retrospective_case_phase_for_empirical_solar_model"),
            "phase_independently_predicted": False,
            "solar_model": (
                "scheme_b_proxy_forced"
                if mode == "forcing_replay" else
                "batch_validation_holdout_solar_model"),
        }
    series_frame = pd.concat(all_series, ignore_index=True)
    metrics_frame = pd.DataFrame(metric_rows).sort_values(
        ["mode", "case_id"]).reset_index(drop=True)
    aggregate = {
        mode: _aggregate_mode(metrics_frame, mode)
        for mode in selected_modes
    }
    case_set = "-".join(case_ids)
    summary = {
        "schema_version": SCHEMA_VERSION,
        "satellite_id": "SCS-01-01",
        "run_id": run_id,
        "recorded_at": recorded_at,
        "task_origin": TASK_ORIGIN,
        "case_set": case_set,
        "case_ids": case_ids,
        "modes": list(selected_modes),
        "mode_contract": mode_contract,
        "metric_registry": METRIC_REGISTRY,
        "convergence_vector": list(CONVERGENCE_VECTOR),
        "acceptance_rule": ACCEPTANCE_RULE,
        "holdout": holdout,
        "hash_audit": hash_audit,
        "input_audit": {
            "result": profile["result_audit"],
            "components": profile["components_audit"],
            "case_files": {
                case["case_id"]: {
                    "observed_soc": case["observed_audit"],
                    "legacy_predicted_soc":
                        case["legacy_predicted_audit"],
                }
                for case in case_records
            },
        },
        "provenance": _provenance(profile_root, profile),
        "mode_summary": aggregate,
        "by_phase": {
            mode: _by_phase_summary(metrics_frame, mode)
            for mode in selected_modes
        },
        "case_metrics": _json_safe(metrics_frame.to_dict(orient="records")),
        "evidence_boundaries": {
            "real_telemetry_replay": True,
            "future_values_used_for_prediction": [
                "forcing_replay: retrospective actual phase and scheme-B "
                "solar proxy",
                "planning_replay: frozen retrospective case phase only",
            ],
            "future_soc_used_as_label_only": True,
            "task_origin": TASK_ORIGIN,
            "soc_label": (
                "TMD019 minute voltage mapped by project V-SOC; "
                "conditional reference with voltage quantization"),
            "solar_label": (
                "scheme-B proxy = P_load + inferred P_charge_est; "
                "not independent solar-array measurement"),
            "battery_label": (
                "bus surplus/deficit inferred from scheme-B solar and load; "
                "not independent battery current or closure"),
            "phase_label": (
                "forcing mode uses retrospective actual phase; planning "
                "mode uses frozen case phase because no validated "
                "operational TLE/attitude product is available"),
            "physical_orbit_model_validated": False,
            "planning_replay_status": (
                "empirical planning replay, not physical orbital validation"),
        },
    }
    out_path = (
        Path(out_dir).resolve() if out_dir is not None
        else profile_root / "replay_evaluation" / "current"
    )
    history_path = (
        Path(history_dir).resolve() if history_dir is not None
        else profile_root / "replay_evaluation" / "history"
    )
    history = update_convergence_history(
        history_path, summary, recorded_at=recorded_at)
    summary["history"] = {
        "json_path": str(Path(history["json_path"])),
        "csv_path": str(Path(history["csv_path"])),
        "appended_entries": history["appended_entries"],
        "total_entries": history["total_entries"],
    }
    outputs = {
        "series_csv": out_path / "replay_series.csv",
        "metrics_csv": out_path / "replay_metrics.csv",
        "summary_json": out_path / "replay_summary.json",
        "report_html": out_path / "replay_report.html",
        "manifest_json": out_path / "replay_manifest.json",
    }
    summary["outputs"] = {
        name: str(path) for name, path in outputs.items()
    }
    _atomic_write_frame(series_frame, outputs["series_csv"])
    _atomic_write_frame(metrics_frame, outputs["metrics_csv"])
    _atomic_write_text(
        outputs["summary_json"],
        json.dumps(_json_safe(summary), ensure_ascii=False, indent=2,
                   allow_nan=False),
    )
    _atomic_write_text(
        outputs["report_html"],
        render_replay_html(summary, series_frame),
    )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "files": {
            name: {
                "path": str(path),
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
            }
            for name, path in outputs.items()
            if name != "manifest_json"
        },
        "provenance": summary["provenance"],
    }
    _atomic_write_text(
        outputs["manifest_json"],
        json.dumps(_json_safe(manifest), ensure_ascii=False, indent=2,
                   allow_nan=False),
    )
    return series_frame, metrics_frame, _json_safe(summary)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile-dir", type=Path,
        default=Path("satellites/SCS-01-01"),
        help="SCS-01-01 卫星 profile 目录")
    parser.add_argument(
        "--cases", nargs="+", default=None,
        help="默认 W01 W02 W03 W04 W05")
    parser.add_argument(
        "--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--history-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    series, metrics, summary = run_replay(
        args.profile_dir,
        cases=args.cases,
        modes=args.modes,
        run_id=args.run_id,
        out_dir=args.out_dir,
        history_dir=args.history_dir,
    )
    print(
        f"完成 {summary['satellite_id']} {summary['case_set']}；"
        f"run_id={summary['run_id']}；series={len(series)} rows")
    for mode in summary["modes"]:
        aggregate = summary["mode_summary"][mode]["metrics"]
        print(
            f"{mode}: SOC MAE={aggregate['soc_curve_mae_pp']:.6f} pp, "
            f"SOC NRMSE={aggregate['soc_curve_nrmse_pct']:.6f}%, "
            f"terminal={aggregate['terminal_soc_abs_error_pp']:.6f} pp, "
            f"min={aggregate['minimum_soc_abs_error_pp']:.6f} pp")
    for name, path in summary["outputs"].items():
        print(f"{name}: {path}")
    print(f"history_json: {summary['history']['json_path']}")
    print(f"history_csv: {summary['history']['csv_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
