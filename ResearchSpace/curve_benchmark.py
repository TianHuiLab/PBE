#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build and evaluate PBE_Pro Curve Benchmark v1 for SCS-01-01.

The benchmark has three non-mixed evidence levels:

* ``core_nonoverlap``: one deterministic window per continuous holdout
  segment; intended for the primary effect judgement.
* ``sliding_stress``: every feasible one-minute sliding window for horizons
  3/5/8/10; overlapping and used only as stress coverage.
* ``legacy_reference``: the existing W01-W05 metrics, displayed separately and
  never included in core aggregates.

All windows are generated from the existing chronological test dates. Models
are frozen; no benchmark case is used for refitting or tuning.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import math
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from replay_advanced_forecast import (
    ACCEPTANCE_RULE,
    AGGREGATED_METRICS,
    CONVERGENCE_VECTOR,
    METRIC_REGISTRY,
    ReplayError,
    TASK_ORIGIN,
    _actual_solar_power,
    _aggregate_mode,
    _bj_naive,
    _bj_timestamp,
    _capacity_values,
    _combine_phase_segments,
    _load_case,
    _phase_kind,
    _profile_inputs,
    _relative_error_abs,
    _read_history,
    _run_case_prediction,
    _svg_chart,
    build_replay_series,
    calculate_replay_metrics,
    update_convergence_history,
    validate_holdout_boundary,
)
from stage2_cases import _extract_historical_tasks
from unit_power_model import (
    _atomic_write_frame,
    _atomic_write_text,
    _json_safe,
    _require,
    sha256_file,
)


BENCHMARK_NAME = "PBE_Pro Curve Benchmark"
BENCHMARK_VERSION = "1.0"
SCHEMA_VERSION = "1.0"
TIMEZONE_NAME = "Asia/Shanghai"
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
MODES = ("forcing_replay", "planning_replay")
SLIDING_HORIZONS = (3, 5, 8, 10)
CORE_WINDOW_CAP_MINUTES = 10
BOOTSTRAP_SEED = 20261118
BOOTSTRAP_SAMPLES = 5000

CORE_CASE_SET = "PBE_Pro-Curve-Benchmark-v1-core_nonoverlap"
SLIDING_CASE_SET = "PBE_Pro-Curve-Benchmark-v1-sliding_stress"
LEGACY_CASE_SET = "W01-W02-W03-W04-W05"
OPERATIONAL_METRICS = (
    "solar_array_available_power_predicted_mean_W",
    "solar_array_available_power_observed_mean_W",
    "solar_array_available_power_rmse_W",
    "solar_array_available_power_nrmse_pct",
    "solar_array_available_power_terminal_predicted_W",
    "solar_array_available_power_terminal_observed_W",
    "solar_array_available_power_terminal_abs_error_W",
    "solar_array_available_energy_predicted_kWh",
    "solar_array_available_energy_observed_kWh",
    "solar_array_available_energy_abs_relative_error_pct",
    "battery_available_energy_terminal_predicted_kWh",
    "battery_available_energy_terminal_observed_kWh",
    "battery_available_energy_terminal_abs_error_kWh",
    "battery_available_energy_min_predicted_kWh",
    "battery_available_energy_min_observed_kWh",
    "battery_available_energy_curve_rmse_kWh",
    "battery_available_energy_curve_nrmse_pct",
    "battery_available_Ah_terminal_predicted",
    "battery_available_Ah_terminal_observed",
    "battery_available_Ah_terminal_abs_error",
)
BENCHMARK_AGGREGATED_METRICS = AGGREGATED_METRICS + OPERATIONAL_METRICS
BENCHMARK_METRIC_REGISTRY = {
    **METRIC_REGISTRY,
    "solar_array_available_power_predicted_mean_W": {
        "direction": "↓",
        "unit": "W",
        "definition": "mean predicted bus-side solar-array available power",
    },
    "solar_array_available_power_observed_mean_W": {
        "direction": "↓",
        "unit": "W",
        "definition": "mean observed bus-side solar-array proxy power",
    },
    "solar_array_available_power_rmse_W": {
        "direction": "↓",
        "unit": "W",
        "definition":
            "solar-array bus power RMSE over all power steps; eclipse is 0 W",
    },
    "solar_array_available_power_nrmse_pct": {
        "direction": "↓",
        "unit": "% of observed mean",
        "definition":
            "solar-array bus power RMSE divided by observed mean including eclipse zero",
    },
    "solar_array_available_power_terminal_predicted_W": {
        "direction": "↓",
        "unit": "W",
        "definition": "predicted solar-array bus power in the final step",
    },
    "solar_array_available_power_terminal_observed_W": {
        "direction": "↓",
        "unit": "W",
        "definition": "observed solar-array bus proxy power in the final step",
    },
    "solar_array_available_power_terminal_abs_error_W": {
        "direction": "↓",
        "unit": "W",
        "definition": "absolute final-step solar-array power error",
    },
    "solar_array_available_energy_predicted_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition":
            "sum of predicted solar-array step energy over sun/eclipse steps "
            "(mixed penumbra steps excluded on both sides)",
    },
    "solar_array_available_energy_observed_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition":
            "sum of observed solar-array step-energy proxy over sun/eclipse "
            "steps (mixed penumbra steps excluded on both sides)",
    },
    "solar_array_available_energy_abs_relative_error_pct": {
        "direction": "↓",
        "unit": "%",
        "definition":
            "absolute relative error of solar step-energy total; mixed "
            "penumbra steps are masked out of both predicted and observed "
            "sums so forcing error is not spuriously non-zero",
    },
    "battery_available_energy_terminal_predicted_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition": "predicted terminal stored energy above policy SOC floor",
    },
    "battery_available_energy_terminal_observed_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition": "observed terminal stored energy above policy SOC floor",
    },
    "battery_available_energy_terminal_abs_error_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition": "absolute terminal battery available-energy error",
    },
    "battery_available_energy_min_predicted_kWh": {
        "direction": "↑",
        "unit": "kWh",
        "definition": "minimum predicted available energy above SOC floor",
    },
    "battery_available_energy_min_observed_kWh": {
        "direction": "↑",
        "unit": "kWh",
        "definition": "minimum observed available energy above SOC floor",
    },
    "battery_available_energy_curve_rmse_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition": "battery available-energy curve RMSE",
    },
    "battery_available_energy_curve_nrmse_pct": {
        "direction": "↓",
        "unit": "% of rated energy",
        "definition": "battery available-energy RMSE divided by rated energy",
    },
    "battery_available_Ah_terminal_predicted": {
        "direction": "↓",
        "unit": "Ah",
        "definition": "predicted terminal Ah above policy SOC floor",
    },
    "battery_available_Ah_terminal_observed": {
        "direction": "↓",
        "unit": "Ah",
        "definition": "observed terminal Ah above policy SOC floor",
    },
    "battery_available_Ah_terminal_abs_error": {
        "direction": "↓",
        "unit": "Ah",
        "definition": "absolute terminal battery available-Ah error",
    },
}
BENCHMARK_ACCEPTANCE_RULE = {
    **ACCEPTANCE_RULE,
    "missing_metric_policy": (
        "null solar metrics are not applicable and are excluded; load "
        "metrics are required for the declared benchmark case set; "
        "convergence-vector metrics (soc/terminal/min) are required: any "
        "null current value yields REJECT, never a silent PASS"),
}


class BenchmarkError(ReplayError):
    """Raised when benchmark generation or aggregation is invalid."""


def resolve_operating_policy(
    profile: dict,
    policy_config: str | Path | dict | None = None,
) -> dict:
    """Resolve and validate the benchmark SOC-floor policy."""
    design = profile["design"]
    if policy_config is None:
        policy = {
            "schema_version": SCHEMA_VERSION,
            "policy_id": "legacy-soc-floor-5pct",
            "benchmark_id": "PBE_Pro-Curve-Benchmark-v1",
            "benchmark_version": BENCHMARK_VERSION,
            "display_name": f"{BENCHMARK_NAME} v{BENCHMARK_VERSION}",
            "output_slug": "v1",
            "scope": "historical benchmark",
            "soc_floor": float(design["soc_floor"]),
            "rated_capacity_Ah": float(design["battery_capacity_Ah"]),
            "nominal_voltage_V": float(design["bus_nominal_V"]),
            "comparison_policy": "baseline",
        }
        source_path = None
        source_sha = None
    else:
        if isinstance(policy_config, (str, Path)):
            source_path = Path(policy_config).resolve()
            policy = json.loads(source_path.read_text(encoding="utf-8"))
            source_sha = sha256_file(source_path)
        else:
            _require(isinstance(policy_config, dict),
                     "policy_config 必须为路径或对象")
            policy = copy.deepcopy(policy_config)
            source_path = None
            source_sha = _sha_text(json.dumps(
                policy, ensure_ascii=False, sort_keys=True))
    required = {
        "policy_id", "benchmark_id", "benchmark_version",
        "display_name", "output_slug", "soc_floor",
    }
    missing = required - set(policy)
    _require(not missing, f"运营 policy 缺少字段: {sorted(missing)}")
    floor = float(policy["soc_floor"])
    _require(0.0 <= floor < 1.0, "policy.soc_floor 必须在 [0,1)")
    capacity = float(policy.get(
        "rated_capacity_Ah", design["battery_capacity_Ah"]))
    nominal_v = float(policy.get(
        "nominal_voltage_V", design["bus_nominal_V"]))
    _require(abs(capacity - float(design["battery_capacity_Ah"])) <= 1e-9,
             "policy 额定容量与 profile 不一致")
    _require(abs(nominal_v - float(design["bus_nominal_V"])) <= 1e-9,
             "policy 标称电压与 profile 不一致")
    floor_energy = floor * capacity * nominal_v / 1000.0
    if "floor_energy_kWh" in policy:
        _require(abs(float(policy["floor_energy_kWh"]) - floor_energy) <= 1e-9,
                 "policy.floor_energy_kWh 与容量×电压×floor 不一致")
    policy.update({
        "soc_floor": floor,
        "rated_capacity_Ah": capacity,
        "nominal_voltage_V": nominal_v,
        "floor_energy_kWh": floor_energy,
        "core_case_set": f"{policy['benchmark_id']}-core_nonoverlap",
        "sliding_case_set": f"{policy['benchmark_id']}-sliding_stress",
        "source_path": str(source_path) if source_path else None,
        "source_sha256": source_sha,
    })
    return _json_safe(policy)


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_json(path: Path, value: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(_json_safe(value), ensure_ascii=False, indent=2,
                   allow_nan=False),
    )


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    lines = [
        json.dumps(_json_safe(row), ensure_ascii=False, allow_nan=False)
        for row in rows
    ]
    _atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


def _copy_if_distinct(source: Path, destination: Path) -> dict:
    """Atomically copy a file unless source and destination are the same file."""
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    same = source == destination
    if not same and source.exists() and destination.exists():
        try:
            same = os.path.samefile(source, destination)
        except OSError:
            same = False
    if same:
        return {
            "source": str(source),
            "destination": str(destination),
            "same_file": True,
            "copied": False,
        }
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(destination.name + ".tmp")
    shutil.copyfile(source, temp)
    temp.replace(destination)
    return {
        "source": str(source),
        "destination": str(destination),
        "same_file": False,
        "copied": True,
    }


def _season(date: pd.Timestamp) -> str:
    month = int(date.month)
    if month in (12, 1, 2):
        return "DJF"
    if month in (3, 4, 5):
        return "MAM"
    if month in (6, 7, 8):
        return "JJA"
    return "SON"


def _phase_label(phases: list[str]) -> str:
    unique = set(phases)
    if unique == {"sun"}:
        return "sun"
    if unique == {"eclipse"}:
        return "eclipse"
    return "mixed"


def _task_stratum(count: int) -> str:
    if count <= 0:
        return "quiet"
    if count == 1:
        return "single_transition"
    return "multi_transition"


def _load_stratum(value: float, p33: float, p67: float) -> str:
    if value <= p33:
        return "low"
    if value <= p67:
        return "medium"
    return "high"


def discover_holdout_segments(
    profile_root: Path,
    *,
    policy: dict | None = None,
) -> dict:
    """Rebuild the 82 continuous chronological-holdout segments."""
    profile_root = Path(profile_root).resolve()
    profile = _profile_inputs(profile_root)
    if policy is not None:
        profile["design"] = {
            **profile["design"],
            "soc_floor": float(policy["soc_floor"]),
        }
    split_path = profile_root / "power_model" / "validation_split.json"
    split = json.loads(split_path.read_text(encoding="utf-8"))
    cutoff = _bj_naive(split["cutoff"])
    test_end = _bj_naive(split["test_end_inclusive"])
    allowed_dates = set(split["dates"])
    result = profile["result"].copy()
    result = result.loc[
        result["t"].dt.strftime("%Y-%m-%d").isin(allowed_dates)
        & (result["t"] >= cutoff)
        & (result["t"] <= test_end)
    ].sort_values("t").reset_index(drop=True)
    expected_rows = int(split["test_rows"])
    if len(result) != expected_rows:
        raise BenchmarkError(
            f"留出分钟数不一致: {len(result)} != {expected_rows}")
    components = profile["components"].copy()
    components = components.loc[
        components["t"].isin(result["t"])].sort_values("t").reset_index(
            drop=True)
    if not result["t"].equals(components["t"]):
        raise BenchmarkError("留出结果与组件时间轴不一致")
    gap = result["t"].diff().dt.total_seconds().fillna(60.0) > 60.0
    raw_segment = gap.cumsum().astype(int)
    segments = []
    for number, (_, group) in enumerate(
            result.groupby(raw_segment, sort=True), start=1):
        group = group.sort_values("t")
        phases = [_phase_kind(value) for value in group["phase"].tolist()]
        segments.append({
            "segment_id": f"S{number:03d}",
            "start": group["t"].iloc[0],
            "end": group["t"].iloc[-1],
            "date": group["t"].iloc[0].date().isoformat(),
            "observed_samples": int(len(group)),
            "max_horizon_minutes": int(len(group) - 1),
            "phase": _phase_label(phases),
            "phase_flags": phases,
            "unknown_phase_minutes": int(sum(
                _phase_kind(value) == "mixed"
                and str(value).strip() not in {
                    "sun", "日照", "阳照", "阳照区",
                    "eclipse", "地影", "阴影", "阴影区",
                    "umbra", "本影", "penumbra", "半影"}
                for value in group["phase"].tolist())),
            "load_min_W": float(group["P_load"].min()),
            "load_mean_W": float(group["P_load"].mean()),
            "load_max_W": float(group["P_load"].max()),
        })
    if len(segments) != 82:
        raise BenchmarkError(f"连续段数量不一致: {len(segments)} != 82")
    lengths = [item["observed_samples"] for item in segments]
    if min(lengths) < 6 or max(lengths) > 12:
        raise BenchmarkError(
            f"连续段长度超出 6–12 分钟点: {min(lengths)}–{max(lengths)}")
    # 4.19: load-stratum thresholds are DESCRIPTIVE quantiles (1/3, 2/3) of
    # the frozen holdout TEST-set P_load. They stratify reporting only; they
    # are not tuned and feed no model training/selection (no model feedback).
    p33 = float(result["P_load"].quantile(1.0 / 3.0))
    p67 = float(result["P_load"].quantile(2.0 / 3.0))
    return {
        "profile": profile,
        "split": split,
        "test_result": result,
        "test_components": components,
        "segments": segments,
        "load_p33_W": p33,
        "load_p67_W": p67,
        "load_stratum_threshold_source": {
            "origin": "holdout_test_set_descriptive_quantiles",
            "column": "P_load",
            "quantiles": [1.0 / 3.0, 2.0 / 3.0],
            "p33_W": p33,
            "p67_W": p67,
            "used_for_model_tuning": False,
            "note": (
                "descriptive stratification of the frozen holdout test set; "
                "no model feedback or parameter tuning"),
        },
        "counts": {
            "valid_minutes": int(len(result)),
            "dates": int(result["t"].dt.date.nunique()),
            "segments": len(segments),
            "min_segment_samples": min(lengths),
            "max_segment_samples": max(lengths),
        },
        "policy": policy,
    }


def _available_models_at_start(
    unit_row: pd.Series,
    models: dict,
) -> tuple[dict, list[str]]:
    available = {}
    unavailable = []
    for unit_id, model in models.items():
        threshold = model.get("active_threshold_W")
        column = f"P_{unit_id}_W"
        if threshold is None:
            continue
        if column not in unit_row.index or pd.isna(unit_row[column]):
            unavailable.append(unit_id)
        else:
            available[unit_id] = model
    return available, unavailable


def _transition_count(plan: dict) -> int:
    return sum(
        max(0, len(runs) - 1)
        for runs in plan.values()
        if isinstance(runs, list)
    )


def _window_phase_segments(
    result_window: pd.DataFrame,
) -> tuple[list[dict], list[dict], list[str]]:
    interval_rows = result_window.loc[
        result_window["t"] < result_window["t"].max()].copy()
    actual = _combine_phase_segments(interval_rows)
    flags = [_phase_kind(value) for value in interval_rows["phase"].tolist()]
    model_segments = []
    for item in actual:
        phase = item["phase"]
        # The frozen empirical solar model has no uncertainty channel for
        # unknown phase. Unknown minutes are conservatively solar-zero.
        if phase == "mixed":
            phase = "eclipse"
        model_segments.append({
            "start": item["start"],
            "end": item["end"],
            "phase": phase,
        })
    return actual, model_segments, flags


def _case_documents(
    split_name: str,
    segment: dict,
    start: pd.Timestamp,
    end: pd.Timestamp,
    *,
    core_data: dict,
    window_index: int,
    window_count: int,
    legacy_case_id: str | None,
) -> dict:
    profile = core_data["profile"]
    result = core_data["test_result"].set_index("t", drop=False)
    components = core_data["test_components"].set_index("t", drop=False)
    result_window = result.loc[
        (result.index >= start) & (result.index <= end)].copy().reset_index(
            drop=True)
    components_window = components.loc[
        (components.index >= start) & (components.index <= end)].copy(
        ).reset_index(drop=True)
    expected = pd.date_range(start, end, freq="min")
    if not pd.DatetimeIndex(result_window["t"]).equals(expected):
        raise BenchmarkError(
            f"{segment['segment_id']} {start}–{end} 不是完整分钟窗口")
    start_components = components.loc[start]
    available, unavailable = _available_models_at_start(
        start_components, profile["unit_models"]["models"])
    # _extract_historical_tasks uses the interval frame; keep the inclusive
    # endpoint for the declared end timestamp.
    tasks, task_plan = _extract_historical_tasks(
        components_window.set_index("t", drop=False), available, end)
    transition_count = _transition_count(task_plan)
    actual_segments, model_segments, phase_flags = _window_phase_segments(
        result_window)
    phase = _phase_label(phase_flags)
    observed_load = result_window["P_load"].astype(float)
    load_mean = float(observed_load.mean())
    task_units = sorted(task_plan)
    current_unit_power = {}
    for unit_id in task_units:
        column = f"P_{unit_id}_W"
        value = start_components.get(column)
        if pd.isna(value):
            raise BenchmarkError(
                f"{segment['segment_id']} 起点任务单机缺测: {unit_id}")
        current_unit_power[unit_id] = float(value)
    background = float(result_window.iloc[0]["P_load"]) - sum(
        current_unit_power.values())
    if background < -1e-9:
        raise BenchmarkError(
            f"{segment['segment_id']} 起点总负载小于任务单机功率和")
    start_result = result_window.iloc[0]
    current_state = {
        "time": _bj_timestamp(start).isoformat(),
        "battery_soc": float(start_result["SOC"]) / 100.0,
        "battery_voltage_V": float(start_result["V_bat"]),
        "bus_voltage_V": float(start_result["V_bus"]),
        "total_load_W": float(start_result["P_load"]),
        "task_unit_power_W": current_unit_power,
        "background_load_W": max(0.0, background),
        "telemetry_phase": str(start_result["phase"]),
        "provenance": {
            "source": "energy_v2_result.csv exact start minute",
            "task_origin": TASK_ORIGIN,
        },
    }
    request = {
        "time": _bj_timestamp(start).isoformat(),
        "prediction": {
            "end": _bj_timestamp(end).isoformat(),
            "step_seconds": 60,
            "phase_segments": [{
                "start": _bj_timestamp(item["start"]).isoformat(),
                "end": _bj_timestamp(item["end"]).isoformat(),
                "phase": item["phase"],
            } for item in model_segments],
            "tasks": tasks,
        },
    }
    observed_soc = pd.DataFrame({
        "t": result_window["t"].map(
            lambda value: _bj_timestamp(value).isoformat()),
        "soc_pct": result_window["SOC"].astype(float),
        "solar_proxy_W": [
            _actual_solar_power(row) for row in result_window.itertuples()
        ],
        "load_W": result_window["P_load"].astype(float),
    })
    solar_energy_kWh = None
    if phase == "sun":
        values = observed_soc["solar_proxy_W"].to_numpy(dtype=float)
        solar_energy_kWh = float(
            ((values[:-1] + values[1:]) / 2).sum() / 60.0 / 1000.0)
    load_values = observed_soc["load_W"].to_numpy(dtype=float)
    load_energy_kWh = float(
        ((load_values[:-1] + load_values[1:]) / 2).sum()
        / 60.0 / 1000.0)
    end_soc = float(observed_soc["soc_pct"].iloc[-1]) / 100.0
    minimum_soc = float(observed_soc["soc_pct"].min()) / 100.0
    capacity_Ah = float(profile["design"]["battery_capacity_Ah"])
    nominal_V = float(profile["design"]["bus_nominal_V"])
    horizon = int((end - start).total_seconds() / 60)
    split_prefix = "CORE" if split_name == "core_nonoverlap" else "SLD"
    case_id = (
        f"{split_prefix}-{segment['segment_id']}"
        if split_name == "core_nonoverlap"
        else f"{split_prefix}-{segment['segment_id']}-H{horizon:02d}-"
             f"{window_index:03d}"
    )
    task_label = _task_stratum(transition_count)
    load_label = _load_stratum(
        load_mean, core_data["load_p33_W"], core_data["load_p67_W"])
    metadata = {
        "benchmark": f"{BENCHMARK_NAME} v{BENCHMARK_VERSION}",
        "split": split_name,
        "case_id": case_id,
        "satellite_id": "SCS-01-01",
        "date": segment["date"],
        "season": _season(start),
        "month": start.strftime("%Y-%m"),
        "segment_id": segment["segment_id"],
        "segment_start": _bj_timestamp(segment["start"]).isoformat(),
        "segment_end": _bj_timestamp(segment["end"]).isoformat(),
        "segment_observed_samples": segment["observed_samples"],
        "window_start": _bj_timestamp(start).isoformat(),
        "window_end": _bj_timestamp(end).isoformat(),
        "window_end_policy": "start_inclusive_end_inclusive_state",
        "horizon_minutes": horizon,
        "phase": phase,
        "phase_flags": phase_flags,
        "phase_segments_actual": [{
            "start": _bj_timestamp(item["start"]).isoformat(),
            "end": _bj_timestamp(item["end"]).isoformat(),
            "phase": item["phase"],
        } for item in actual_segments],
        "unknown_phase_policy_for_planning":
            "unknown phase minutes forced to solar-zero; sun/eclipse mixed "
            "windows remain in the mixed stratum",
        "load_mean_W": load_mean,
        "load_min_W": float(observed_load.min()),
        "load_max_W": float(observed_load.max()),
        "load_stratum": load_label,
        "task_transition_count": transition_count,
        "task_count": len(tasks),
        "task_stratum": task_label,
        "task_units": task_units,
        "task_units_unavailable_at_start": unavailable,
        "task_origin": TASK_ORIGIN,
        "overlapping": bool(
            split_name == "sliding_stress" and window_count > 1),
        "overlap_group": (
            f"{segment['segment_id']}:all_sliding"
            if split_name == "sliding_stress" else None),
        "window_index_in_segment": window_index,
        "window_count_in_segment": window_count,
        "is_independent_sample": split_name == "core_nonoverlap",
        "legacy_case_id": legacy_case_id,
        "label_quality": {
            "soc_reference": "TMD019_v_soc_minute_mapping",
            "solar_reference": "scheme_b_proxy",
            "battery_reference":
                "inferred_bus_surplus_deficit_not_independent_measurement",
            "usable_for_absolute_soc": False,
        },
    }
    label = {
        "case_id": case_id,
        "split": split_name,
        "window": {
            "start": _bj_timestamp(start).isoformat(),
            "end": _bj_timestamp(end).isoformat(),
        },
        "observed": {
            "terminal_soc_pct": end_soc * 100.0,
            "minimum_soc_pct": minimum_soc * 100.0,
            "solar_energy_kWh": solar_energy_kWh,
            "load_energy_kWh": load_energy_kWh,
            "remaining_Ah": end_soc * capacity_Ah,
            "remaining_energy_nominal_kWh":
                end_soc * capacity_Ah * nominal_V / 1000.0,
            "available_to_floor_Ah":
                max(0.0, end_soc - float(profile["design"]["soc_floor"]))
                * capacity_Ah,
        },
        "label_quality": metadata["label_quality"],
    }
    return {
        "split": split_name,
        "case_id": case_id,
        "segment_id": segment["segment_id"],
        "start": start,
        "end": end,
        "horizon_minutes": horizon,
        "request": request,
        "current_state": current_state,
        "task_plan": {
            "task_origin": TASK_ORIGIN,
            "unit_plan": task_plan,
            "tasks": tasks,
        },
        "label": label,
        "metadata": metadata,
        "observed_soc": observed_soc,
        "observed_audit": {
            "duplicate_rows_seen": 0,
            "exact_duplicate_rows_removed": 0,
            "conflicting_duplicate_rows": 0,
        },
        "unit_ids": task_units,
        "result_context": result_window.copy(),
        "components_context": components_window.copy(),
    }


def _legacy_segment_map(
    profile_root: Path,
    segments: list[dict],
) -> dict[str, str]:
    mapping = {}
    for index in range(1, 6):
        case_id = f"W{index:02d}"
        case = _load_case(profile_root, case_id)
        for segment in segments:
            if (segment["start"] <= case["start"]
                    and segment["end"] >= case["end"]):
                mapping[segment["segment_id"]] = case_id
                break
    return mapping


def build_curve_cases(
    profile_root: Path,
    *,
    policy: dict | None = None,
    include_sliding: bool = True,
    limit_core: int | None = None,
    limit_sliding: int | None = None,
) -> tuple[list[dict], list[dict], dict]:
    core_data = discover_holdout_segments(profile_root, policy=policy)
    segments = core_data["segments"]
    legacy_map = _legacy_segment_map(profile_root, segments)
    core_cases = []
    for segment in segments:
        n = int(segment["observed_samples"])
        horizon = min(CORE_WINDOW_CAP_MINUTES, n - 1)
        end = segment["start"] + pd.Timedelta(minutes=horizon)
        core_cases.append(_case_documents(
            "core_nonoverlap",
            segment,
            segment["start"],
            end,
            core_data=core_data,
            window_index=0,
            window_count=1,
            legacy_case_id=legacy_map.get(segment["segment_id"]),
        ))
        if limit_core is not None and len(core_cases) >= int(limit_core):
            break
    sliding_cases = []
    if include_sliding:
        stop_sliding = False
        for segment in segments:
            n = int(segment["observed_samples"])
            feasible = []
            for horizon in SLIDING_HORIZONS:
                if n < horizon + 1:
                    continue
                starts = n - horizon
                for offset in range(starts):
                    start = segment["start"] + pd.Timedelta(minutes=offset)
                    feasible.append((start, start + pd.Timedelta(
                        minutes=horizon), horizon))
            feasible.sort(key=lambda item: (item[0], item[2]))
            for index, (start, end, horizon) in enumerate(feasible):
                case = _case_documents(
                    "sliding_stress",
                    segment,
                    start,
                    end,
                    core_data=core_data,
                    window_index=index,
                    window_count=len(feasible),
                    legacy_case_id=legacy_map.get(segment["segment_id"]),
                )
                case["metadata"]["overlapping"] = len(feasible) > 1
                case["metadata"]["window_count_in_segment"] = len(feasible)
                sliding_cases.append(case)
                if (limit_sliding is not None
                        and len(sliding_cases) >= int(limit_sliding)):
                    stop_sliding = True
                    break
            if stop_sliding:
                break
        sliding_cases.sort(key=lambda case: (
            case["segment_id"], case["start"], case["horizon_minutes"]))
    coverage = _coverage_from_cases(core_cases, sliding_cases, segments)
    return core_cases, sliding_cases, {
        "core_data": core_data,
        "coverage": coverage,
        "legacy_segment_map": legacy_map,
    }


def _coverage_from_cases(
    core_cases: list[dict],
    sliding_cases: list[dict],
    segments: list[dict],
) -> dict:
    def summarize(cases: list[dict]) -> dict:
        if not cases:
            return {
                "n_cases": 0,
                "dates": 0,
                "segments": 0,
                "phases": {},
                "horizons": {},
                "load": {},
                "task_change": {},
                "seasons": {},
            }
        return {
            "n_cases": len(cases),
            "dates": len({case["metadata"]["date"] for case in cases}),
            "segments": len({case["segment_id"] for case in cases}),
            "phases": dict(sorted(pd.Series([
                case["metadata"]["phase"] for case in cases
            ]).value_counts().to_dict().items())),
            "horizons": {
                str(key): int(value) for key, value in sorted(pd.Series([
                    case["horizon_minutes"] for case in cases
                ]).value_counts().to_dict().items())
            },
            "load": dict(sorted(pd.Series([
                case["metadata"]["load_stratum"] for case in cases
            ]).value_counts().to_dict().items())),
            "task_change": dict(sorted(pd.Series([
                case["metadata"]["task_stratum"] for case in cases
            ]).value_counts().to_dict().items())),
            "seasons": dict(sorted(pd.Series([
                case["metadata"]["season"] for case in cases
            ]).value_counts().to_dict().items())),
        }

    return {
        "source_segments": len(segments),
        "source_dates": len({segment["date"] for segment in segments}),
        "core_nonoverlap": summarize(core_cases),
        "sliding_stress": summarize(sliding_cases),
        "independence_contract": {
            "core_nonoverlap": "one window per continuous segment",
            "sliding_stress":
                "overlapping windows; not independent samples; no inference CI",
        },
    }


def write_case_artifacts(cases_dir: Path, cases: list[dict]) -> list[dict]:
    cases_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for case in cases:
        case_dir = cases_dir / case["case_id"]
        case_dir.mkdir(parents=True, exist_ok=True)
        files = {
            "input.json": case["request"],
            "current_state.json": case["current_state"],
            "task_plan.json": case["task_plan"],
            "label.json": case["label"],
            "metadata.json": case["metadata"],
        }
        for filename, value in files.items():
            _write_json(case_dir / filename, value)
        _atomic_write_frame(case["observed_soc"], case_dir / "observed_soc.csv")
        hashes = {
            filename: sha256_file(case_dir / filename)
            for filename in (
                "input.json", "current_state.json", "task_plan.json",
                "label.json", "metadata.json", "observed_soc.csv")
        }
        records.append({
            "case": case,
            "case_dir": case_dir,
            "files_sha256": hashes,
        })
    return records


def _local_case_profile(profile: dict, case: dict) -> dict:
    return {
        **profile,
        "result": case["result_context"],
        "components": case["components_context"],
        "result_audit": {
            "duplicate_rows_seen": 0,
            "exact_duplicate_rows_removed": 0,
            "conflicting_duplicate_rows": 0,
        },
        "components_audit": {
            "duplicate_rows_seen": 0,
            "exact_duplicate_rows_removed": 0,
            "conflicting_duplicate_rows": 0,
        },
    }


def augment_operational_curves(
    series: pd.DataFrame,
    *,
    soc_floor: float,
) -> pd.DataFrame:
    """Add separate solar power/step-energy and battery available-energy curves."""
    result = series.copy()
    starts = pd.to_datetime(result["t_start"], errors="coerce")
    ends = pd.to_datetime(result["t_end"], errors="coerce")
    result["duration_s"] = (
        (ends - starts).dt.total_seconds().fillna(0.0).clip(lower=0.0))
    predicted_solar = pd.to_numeric(
        result.get("predicted_solar_power_W"), errors="coerce")
    observed_solar = pd.to_numeric(
        result.get("observed_solar_power_W"), errors="coerce")
    observed_phase = result.get("phase_observed")
    if observed_phase is not None:
        shadow = observed_phase.eq("eclipse")
        observed_solar = observed_solar.where(~shadow, 0.0)
        # 3.6: penumbra (mixed) minutes have no applicable observed solar
        # proxy (replay sets observed_solar=None). Mask them out of BOTH
        # sides of the step-energy sum so the forcing solar-energy error is
        # not spuriously non-zero; sun/eclipse steps stay comparable.
        result["solar_energy_step_applicable"] = observed_phase.isin(
            ["sun", "eclipse"])
    else:
        result["solar_energy_step_applicable"] = True
    result["solar_array_available_power_W"] = predicted_solar
    result["predicted_solar_array_available_power_W"] = predicted_solar
    result["observed_solar_array_available_power_W"] = observed_solar
    result["solar_array_available_energy_step_Wh"] = (
        predicted_solar * result["duration_s"] / 3600.0)
    result["predicted_solar_array_available_energy_step_Wh"] = (
        result["solar_array_available_energy_step_Wh"])
    result["observed_solar_array_available_energy_step_Wh"] = (
        observed_solar * result["duration_s"] / 3600.0)
    result["soc_floor"] = float(soc_floor)
    for prefix in ("predicted", "observed"):
        energy_kwh = pd.to_numeric(
            result[f"{prefix}_available_to_floor_nominal_kWh"],
            errors="coerce")
        available_ah = pd.to_numeric(
            result[f"{prefix}_available_to_floor_Ah"],
            errors="coerce")
        result[f"{prefix}_battery_available_energy_kWh"] = energy_kwh
        result[f"{prefix}_battery_available_energy_Wh"] = energy_kwh * 1000.0
        result[f"{prefix}_battery_available_Ah"] = available_ah
    result["battery_available_energy_kWh"] = (
        result["predicted_battery_available_energy_kWh"])
    result["battery_available_energy_Wh"] = (
        result["predicted_battery_available_energy_Wh"])
    result["battery_available_Ah"] = result["predicted_battery_available_Ah"]
    return result


def _operational_metrics(
    series: pd.DataFrame,
    *,
    soc_floor: float,
    nominal_energy_kWh: float,
) -> dict:
    state = series.loc[
        series["sample_kind"].isin(["initial", "state_end"])]
    interval = series.loc[series["sample_kind"] == "interval"]
    predicted_solar = pd.to_numeric(
        interval["predicted_solar_array_available_power_W"], errors="coerce")
    observed_solar = pd.to_numeric(
        interval["observed_solar_array_available_power_W"], errors="coerce")
    solar_error = predicted_solar - observed_solar
    solar_rmse = (
        float(np.sqrt(np.nanmean(solar_error.to_numpy(dtype=float) ** 2)))
        if solar_error.notna().any() else None)
    observed_solar_mean = (
        float(observed_solar.mean()) if observed_solar.notna().any() else None)
    solar_nrmse = (
        solar_rmse / observed_solar_mean * 100.0
        if solar_rmse is not None and observed_solar_mean is not None
        and abs(observed_solar_mean) > 1e-12 else None)
    # 3.6: exclude mixed (penumbra) steps from BOTH energy sums using the
    # same mask, consistent with the power RMSE which skips NaN observed
    # solar. Pure sun/eclipse windows are unchanged.
    energy_mask = interval.get("solar_energy_step_applicable")
    if energy_mask is not None:
        energy_mask = energy_mask.fillna(False).astype(bool)
        energy_interval = interval.loc[energy_mask]
        excluded_energy_steps = int((~energy_mask).sum())
    else:
        energy_interval = interval
        excluded_energy_steps = 0
    predicted_solar_energy = float(
        pd.to_numeric(
            energy_interval["predicted_solar_array_available_energy_step_Wh"],
            errors="coerce").fillna(0.0).sum() / 1000.0)
    observed_solar_energy = float(
        pd.to_numeric(
            energy_interval["observed_solar_array_available_energy_step_Wh"],
            errors="coerce").fillna(0.0).sum() / 1000.0)
    solar_energy_error = _relative_error_abs(
        predicted_solar_energy, observed_solar_energy)
    terminal_solar_predicted = (
        float(predicted_solar.iloc[-1])
        if not predicted_solar.empty and pd.notna(predicted_solar.iloc[-1])
        else None)
    terminal_solar_observed = (
        float(observed_solar.iloc[-1])
        if not observed_solar.empty and pd.notna(observed_solar.iloc[-1])
        else None)
    terminal_solar_abs_error = (
        abs(terminal_solar_predicted - terminal_solar_observed)
        if terminal_solar_predicted is not None
        and terminal_solar_observed is not None else None)
    predicted_available = pd.to_numeric(
        state["predicted_battery_available_energy_kWh"], errors="coerce")
    observed_available = pd.to_numeric(
        state["observed_battery_available_energy_kWh"], errors="coerce")
    available_error = predicted_available - observed_available
    available_rmse = (
        float(np.sqrt(np.nanmean(available_error.to_numpy(dtype=float) ** 2)))
        if available_error.notna().any() else None)
    terminal = state.iloc[-1]
    predicted_terminal = float(terminal[
        "predicted_battery_available_energy_kWh"])
    observed_terminal = float(terminal[
        "observed_battery_available_energy_kWh"])
    predicted_terminal_ah = float(terminal["predicted_battery_available_Ah"])
    observed_terminal_ah = float(terminal["observed_battery_available_Ah"])
    return {
        "soc_floor": soc_floor,
        "floor_energy_kWh": soc_floor * nominal_energy_kWh,
        "solar_array_available_power_predicted_mean_W":
            float(predicted_solar.mean())
            if predicted_solar.notna().any() else None,
        "solar_array_available_power_observed_mean_W":
            observed_solar_mean,
        "solar_array_available_power_rmse_W": solar_rmse,
        "solar_array_available_power_nrmse_pct": solar_nrmse,
        "solar_array_available_power_terminal_predicted_W":
            terminal_solar_predicted,
        "solar_array_available_power_terminal_observed_W":
            terminal_solar_observed,
        "solar_array_available_power_terminal_abs_error_W":
            terminal_solar_abs_error,
        "solar_array_available_energy_predicted_kWh":
            predicted_solar_energy,
        "solar_array_available_energy_observed_kWh":
            observed_solar_energy,
        "solar_array_available_energy_abs_relative_error_pct":
            solar_energy_error,
        "solar_energy_mixed_excluded_steps": excluded_energy_steps,
        "battery_available_energy_terminal_predicted_kWh":
            predicted_terminal,
        "battery_available_energy_terminal_observed_kWh":
            observed_terminal,
        "battery_available_energy_terminal_abs_error_kWh":
            abs(predicted_terminal - observed_terminal),
        "battery_available_energy_min_predicted_kWh":
            float(predicted_available.min()),
        "battery_available_energy_min_observed_kWh":
            float(observed_available.min()),
        "battery_available_energy_curve_rmse_kWh": available_rmse,
        "battery_available_energy_curve_nrmse_pct": (
            available_rmse / nominal_energy_kWh * 100.0
            if available_rmse is not None else None),
        "battery_available_Ah_terminal_predicted":
            predicted_terminal_ah,
        "battery_available_Ah_terminal_observed":
            observed_terminal_ah,
        "battery_available_Ah_terminal_abs_error":
            abs(predicted_terminal_ah - observed_terminal_ah),
    }


def evaluate_cases(
    profile: dict,
    cases: list[dict],
    modes: tuple[str, ...],
    *,
    keep_core_series: bool = True,
    progress: bool = True,
) -> tuple[pd.DataFrame, dict[tuple[str, str], pd.DataFrame], list[dict]]:
    metric_rows = []
    failures = []
    series_cache = {}
    for index, case in enumerate(cases, start=1):
        local_profile = _local_case_profile(profile, case)
        for mode in modes:
            try:
                run = _run_case_prediction(local_profile, case, mode)
                series, audit = build_replay_series(
                    local_profile, case, mode, run)
                series = augment_operational_curves(
                    series,
                    soc_floor=float(local_profile["design"]["soc_floor"]),
                )
                phases = [
                    _phase_kind(value)
                    for value in run["result_window"]["phase"].tolist()
                ]
                metrics = calculate_replay_metrics(
                    series,
                    run,
                    audit,
                    _capacity_values(local_profile),
                    case_id=case["case_id"],
                    mode=mode,
                    date=case["metadata"]["date"],
                    phase_flags=phases,
                )
                metrics.update({
                    "split": case["split"],
                    "segment_id": case["segment_id"],
                    "horizon_minutes": case["horizon_minutes"],
                    "phase_stratum": case["metadata"]["phase"],
                    "load_stratum": case["metadata"]["load_stratum"],
                    "task_stratum": case["metadata"]["task_stratum"],
                    "task_transition_count":
                        case["metadata"]["task_transition_count"],
                    "season": case["metadata"]["season"],
                    "month": case["metadata"]["month"],
                    "overlapping": case["metadata"]["overlapping"],
                    "window_index_in_segment":
                        case["metadata"]["window_index_in_segment"],
                    "window_count_in_segment":
                        case["metadata"]["window_count_in_segment"],
                    "is_independent_sample":
                        case["metadata"]["is_independent_sample"],
                    "legacy_case_id": case["metadata"]["legacy_case_id"],
                })
                metrics.update(_operational_metrics(
                    series,
                    soc_floor=float(local_profile["design"]["soc_floor"]),
                    nominal_energy_kWh=float(
                        local_profile["design"]["battery_capacity_Ah"]
                        * local_profile["design"]["bus_nominal_V"] / 1000.0),
                ))
                metric_rows.append(metrics)
                if keep_core_series and case["split"] == "core_nonoverlap":
                    series_cache[(case["case_id"], mode)] = series
            except Exception as exc:
                failures.append({
                    "case_id": case["case_id"],
                    "split": case["split"],
                    "mode": mode,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                })
        if progress and (index % 50 == 0 or index == len(cases)):
            print(
                f"benchmark cases {index}/{len(cases)}; "
                f"metric rows={len(metric_rows)}; failures={len(failures)}",
                flush=True,
            )
    return pd.DataFrame(metric_rows), series_cache, failures


def load_legacy_reference(profile_root: Path) -> tuple[pd.DataFrame, dict]:
    path = (
        profile_root / "replay_evaluation" / "current" / "replay_metrics.csv")
    if not path.is_file():
        return pd.DataFrame(), {
            "status": "unavailable",
            "reason": "replay_evaluation/current/replay_metrics.csv missing",
        }
    frame = pd.read_csv(path)
    required = {"case_id", "mode"}
    if not required <= set(frame.columns):
        raise BenchmarkError("legacy replay metrics 缺少 case_id/mode")
    frame = frame.loc[frame["case_id"].isin(
        ["W01", "W02", "W03", "W04", "W05"])].copy()
    frame["split"] = "legacy_reference"
    frame["segment_id"] = None
    frame["horizon_minutes"] = [
        int((
            pd.Timestamp(case_end) - pd.Timestamp(case_start)
        ).total_seconds() / 60)
        for case_start, case_end in zip(
            frame.get("window_start", [pd.NaT] * len(frame)),
            frame.get("window_end", [pd.NaT] * len(frame)),
        )
    ] if {"window_start", "window_end"} <= set(frame.columns) else None
    frame["overlapping"] = False
    frame["is_independent_sample"] = True
    return frame.reset_index(drop=True), {
        "status": "available",
        "path": str(path.resolve()),
        "sha256": sha256_file(path),
        "case_ids": sorted(frame["case_id"].unique().tolist()),
        "separate_from_core_aggregate": True,
    }


def _date_metric_values(
    frame: pd.DataFrame,
    metric: str,
) -> pd.Series:
    values = pd.to_numeric(frame[metric], errors="coerce")
    valid = pd.DataFrame({
        "date": frame["date"],
        "value": values,
    }).dropna()
    return valid.groupby("date")["value"].mean().sort_index()


def _bootstrap_date_mean(
    date_values: pd.Series,
    *,
    seed: int,
    samples: int,
) -> dict | None:
    if date_values.empty:
        return None
    values = date_values.to_numpy(dtype=float)
    if len(values) == 1:
        mean = float(values[0])
        return {
            "mean": mean,
            "lower": mean,
            "upper": mean,
            "confidence": 0.95,
            "samples": samples,
            "seed": seed,
            "sampling_unit": "date",
            "n_dates": 1,
        }
    rng = np.random.default_rng(seed)
    indices = rng.integers(0, len(values), size=(samples, len(values)))
    boot = values[indices].mean(axis=1)
    return {
        "mean": float(values.mean()),
        "lower": float(np.quantile(boot, 0.025)),
        "upper": float(np.quantile(boot, 0.975)),
        "confidence": 0.95,
        "samples": samples,
        "seed": seed,
        "sampling_unit": "date",
        "n_dates": int(len(values)),
    }


def _core_mode_aggregate(
    metrics: pd.DataFrame,
    mode: str,
    *,
    seed: int,
    samples: int,
) -> dict:
    subset = metrics.loc[
        (metrics["split"] == "core_nonoverlap")
        & (metrics["mode"] == mode)].copy()
    if subset.empty:
        raise BenchmarkError(f"core 没有 {mode} 指标")
    detail = {}
    for metric in BENCHMARK_AGGREGATED_METRICS:
        values = pd.to_numeric(subset[metric], errors="coerce").dropna()
        date_values = _date_metric_values(subset, metric)
        detail[metric] = {
            "date_equal_mean": (
                float(date_values.mean()) if not date_values.empty else None),
            "window_mean": (
                float(values.mean()) if not values.empty else None),
            "window_median": (
                float(values.median()) if not values.empty else None),
            "window_p95": (
                float(values.quantile(0.95)) if not values.empty else None),
            "window_max": (
                float(values.max()) if not values.empty else None),
            "n_windows": int(len(values)),
            "n_dates": int(len(date_values)),
            "date_cluster_bootstrap":
                _bootstrap_date_mean(
                    date_values, seed=seed, samples=samples),
        }
    vector = {
        metric: detail[metric]["date_equal_mean"]
        for metric in CONVERGENCE_VECTOR
    }
    return {
        "mode": mode,
        "n_cases": int(subset["case_id"].nunique()),
        "effective_dates": int(subset["date"].nunique()),
        "case_ids": sorted(subset["case_id"].unique().tolist()),
        "aligned_state_samples": int(
            subset["aligned_state_samples"].sum()),
        "aligned_power_samples": int(
            subset["aligned_power_samples"].sum()),
        "dropped_state_samples": int(
            subset["dropped_state_samples"].sum()),
        "dropped_power_samples": int(
            subset["dropped_power_samples"].sum()),
        "metrics": {
            metric: detail[metric]["date_equal_mean"]
            for metric in BENCHMARK_AGGREGATED_METRICS
        },
        "metric_detail": detail,
        "convergence_vector": vector,
    }


def _distribution_summary(frame: pd.DataFrame, mode: str) -> dict:
    subset = frame.loc[
        (frame["split"] == "sliding_stress")
        & (frame["mode"] == mode)].copy()
    metrics = {}
    for metric in BENCHMARK_AGGREGATED_METRICS:
        values = pd.to_numeric(subset[metric], errors="coerce").dropna()
        metrics[metric] = {
            "mean": float(values.mean()) if not values.empty else None,
            "median": float(values.median()) if not values.empty else None,
            "p95": float(values.quantile(0.95)) if not values.empty else None,
            "min": float(values.min()) if not values.empty else None,
            "max": float(values.max()) if not values.empty else None,
            "n_windows": int(len(values)),
            "n_dates": int(
                subset.loc[
                    pd.to_numeric(subset[metric], errors="coerce").notna(),
                    "date"].nunique())
            if not subset.empty else 0,
        }
    return {
        "mode": mode,
        "n_windows": int(len(subset)),
        "n_dates": int(subset["date"].nunique()),
        "n_segments": int(subset["segment_id"].nunique()),
        "independent_samples": False,
        "confidence_interval_reported": False,
        "ci_reason":
            "sliding windows overlap; dates are covered multiple times",
        "coverage": {
            "horizons": {
                str(key): int(value)
                for key, value in sorted(
                    subset["horizon_minutes"].value_counts().to_dict().items())
            },
            "phase": {
                str(key): int(value)
                for key, value in sorted(
                    subset["phase_stratum"].value_counts().to_dict().items())
            },
            "load": {
                str(key): int(value)
                for key, value in sorted(
                    subset["load_stratum"].value_counts().to_dict().items())
            },
            "task_change": {
                str(key): int(value)
                for key, value in sorted(
                    subset["task_stratum"].value_counts().to_dict().items())
            },
            "seasons": {
                str(key): int(value)
                for key, value in sorted(
                    subset["season"].value_counts().to_dict().items())
            },
        },
        "metrics": metrics,
    }


def _strata_rows(
    metrics: pd.DataFrame,
    *,
    split: str,
    seed: int,
) -> list[dict]:
    subset = metrics.loc[metrics["split"] == split].copy()
    row_specs = (
        ("phase", "phase_stratum"),
        ("horizon", "horizon_minutes"),
        ("load", "load_stratum"),
        ("task_change", "task_stratum"),
        ("season", "season"),
        ("month", "month"),
    )
    rows = []
    for mode in sorted(subset["mode"].unique()):
        mode_rows = subset.loc[subset["mode"] == mode]
        for stratum_type, column in row_specs:
            for value in sorted(mode_rows[column].dropna().unique().tolist()):
                group = mode_rows.loc[mode_rows[column] == value]
                record = {
                    "split": split,
                    "mode": mode,
                    "stratum_type": stratum_type,
                    "stratum": str(value),
                    "n_windows": int(len(group)),
                    "n_dates": int(group["date"].nunique()),
                    "n_segments": int(group["segment_id"].nunique()),
                }
                for metric in BENCHMARK_AGGREGATED_METRICS:
                    date_values = _date_metric_values(group, metric)
                    values = pd.to_numeric(
                        group[metric], errors="coerce").dropna()
                    record[f"{metric}_date_equal_mean"] = (
                        float(date_values.mean())
                        if not date_values.empty else None)
                    record[f"{metric}_median"] = (
                        float(values.median())
                        if not values.empty else None)
                    record[f"{metric}_p95"] = (
                        float(values.quantile(0.95))
                        if not values.empty else None)
                rows.append(record)
    return rows


def _worst_rows(
    metrics: pd.DataFrame,
    *,
    per_mode: int = 20,
) -> list[dict]:
    core = metrics.loc[metrics["split"] == "core_nonoverlap"].copy()
    output = []
    columns = [
        "case_id", "mode", "date", "segment_id", "horizon_minutes",
        "phase_stratum", "load_stratum", "task_stratum",
        "task_transition_count", "soc_curve_mae_pp", "soc_curve_rmse_pp",
        "soc_curve_p95_abs_error_pp", "soc_curve_max_abs_error_pp",
        "soc_curve_nrmse_pct", "terminal_soc_abs_error_pp",
        "minimum_soc_abs_error_pp", "available_energy_curve_nrmse_pct",
        "solar_power_nrmse_pct", "load_power_nrmse_pct",
        "solar_energy_abs_relative_error_pct",
        "load_energy_abs_relative_error_pct",
        "error_attribution", "legacy_case_id",
    ]
    for mode in sorted(core["mode"].unique()):
        mode_rows = core.loc[core["mode"] == mode].sort_values(
            ["soc_curve_nrmse_pct", "terminal_soc_abs_error_pp"],
            ascending=False,
        ).head(per_mode).copy()
        mode_rows["worst_rank"] = range(1, len(mode_rows) + 1)
        output.extend(mode_rows[["worst_rank"] + columns].to_dict(
            orient="records"))
    return output


def _legacy_comparison(
    core_aggregate: dict,
    legacy_metrics: pd.DataFrame,
) -> dict:
    result = {"status": "available"}
    for mode in sorted(core_aggregate):
        legacy = legacy_metrics.loc[legacy_metrics["mode"] == mode]
        if legacy.empty:
            result[mode] = {"status": "unavailable"}
            continue
        comparison = {}
        core_metrics = core_aggregate[mode]["metrics"]
        for metric in BENCHMARK_AGGREGATED_METRICS:
            values = (
                pd.to_numeric(legacy[metric], errors="coerce").dropna()
                if metric in legacy.columns
                else pd.Series(dtype=float))
            legacy_mean = float(values.mean()) if not values.empty else None
            core_value = core_metrics.get(metric)
            comparison[metric] = {
                "core_date_equal_mean": core_value,
                "legacy_window_mean": legacy_mean,
                "difference":
                    core_value - legacy_mean
                    if core_value is not None and legacy_mean is not None
                    else None,
            }
        result[mode] = comparison
    return result


def _case_index_rows(records: list[dict]) -> list[dict]:
    rows = []
    for record in records:
        case = record["case"]
        metadata = case["metadata"]
        rows.append({
            "split": case["split"],
            "case_id": case["case_id"],
            "case_path": (
                f"cases/{'core' if case['split'] == 'core_nonoverlap' else 'sliding'}"
                f"/{case['case_id']}"),
            "date": metadata["date"],
            "season": metadata["season"],
            "month": metadata["month"],
            "segment_id": case["segment_id"],
            "window_start": metadata["window_start"],
            "window_end": metadata["window_end"],
            "horizon_minutes": case["horizon_minutes"],
            "phase": metadata["phase"],
            "load_stratum": metadata["load_stratum"],
            "load_mean_W": metadata["load_mean_W"],
            "task_stratum": metadata["task_stratum"],
            "task_transition_count": metadata["task_transition_count"],
            "task_count": metadata["task_count"],
            "overlapping": metadata["overlapping"],
            "overlap_group": metadata["overlap_group"],
            "window_index_in_segment":
                metadata["window_index_in_segment"],
            "window_count_in_segment":
                metadata["window_count_in_segment"],
            "is_independent_sample": metadata["is_independent_sample"],
            "legacy_case_id": metadata["legacy_case_id"],
            **record["files_sha256"],
        })
    return rows


def _manifest_case(record: dict) -> dict:
    case = record["case"]
    return {
        "case_id": case["case_id"],
        "split": case["split"],
        "path": (
            f"cases/{'core' if case['split'] == 'core_nonoverlap' else 'sliding'}"
            f"/{case['case_id']}"),
        "window_start": case["metadata"]["window_start"],
        "window_end": case["metadata"]["window_end"],
        "horizon_minutes": case["horizon_minutes"],
        "segment_id": case["segment_id"],
        "date": case["metadata"]["date"],
        "season": case["metadata"]["season"],
        "phase": case["metadata"]["phase"],
        "load_stratum": case["metadata"]["load_stratum"],
        "task_stratum": case["metadata"]["task_stratum"],
        "task_transition_count":
            case["metadata"]["task_transition_count"],
        "overlapping": case["metadata"]["overlapping"],
        "is_independent_sample":
            case["metadata"]["is_independent_sample"],
        "legacy_case_id": case["metadata"]["legacy_case_id"],
        "files_sha256": record["files_sha256"],
    }


def _benchmark_provenance(
    profile_root: Path,
    profile: dict,
    *,
    command: str,
) -> dict:
    code_paths = {
        "curve_benchmark.py": Path(__file__).resolve(),
        "replay_advanced_forecast.py":
            Path(__file__).resolve().parent / "replay_advanced_forecast.py",
        "unit_power_model.py":
            Path(__file__).resolve().parent / "unit_power_model.py",
        "solar_power_provider.py":
            Path(__file__).resolve().parent / "solar_power_provider.py",
        "stage2_cases.py":
            Path(__file__).resolve().parent / "stage2_cases.py",
        "stage2_testset.py":
            Path(__file__).resolve().parent / "stage2_testset.py",
    }
    try:
        import subprocess
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=profile_root.parents[2],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except Exception:
        commit = None
    return {
        "command": command,
        "repo_commit": commit or None,
        "code_sha256": {
            name: sha256_file(path) for name, path in code_paths.items()
        },
        "inputs_sha256": {
            "energy_v2_result.csv": sha256_file(profile["result_path"]),
            "energy_v2_components.csv":
                sha256_file(profile["components_path"]),
            "validation_split.json": sha256_file(
                profile_root / "power_model" / "validation_split.json"),
            "unit_power_holdout_models.json":
                sha256_file(profile["unit_path"]),
            "batch_validation_holdout_solar_model.json":
                sha256_file(profile["solar_path"]),
            "v_soc_curve.json": sha256_file(profile["curve_path"]),
            "design_params.json": sha256_file(profile["design_path"]),
        },
    }


def _history_compatible_summary(
    *,
    run_id: str,
    core_aggregate: dict,
    core_cases: list[dict],
    modes: tuple[str, ...],
    provenance: dict,
    core_case_set: str,
) -> dict:
    mode_contract = {
        mode: {
            "phase_source": (
                "actual_telemetry_phase"
                if mode == "forcing_replay" else
                "retrospective_case_phase_for_empirical_solar_model"),
            "phase_independently_predicted": False,
        }
        for mode in modes
    }
    return {
        "run_id": run_id,
        "satellite_id": "SCS-01-01",
        "case_set": core_case_set,
        "case_ids": [case["case_id"] for case in core_cases],
        "modes": list(modes),
        "mode_summary": core_aggregate,
        "mode_contract": mode_contract,
        "provenance": provenance,
        "task_origin": TASK_ORIGIN,
    }


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None or not isinstance(value, (int, float, np.number)):
        return "N/A"
    number = float(value)
    return f"{number:.{digits}f}" if math.isfinite(number) else "N/A"


def _metric_core_table(core_aggregate: dict) -> str:
    rows = []
    for metric in BENCHMARK_AGGREGATED_METRICS:
        mode_cells = []
        for mode in ("forcing_replay", "planning_replay"):
            detail = core_aggregate.get(mode, {}).get(
                "metric_detail", {}).get(metric)
            if detail is None:
                mode_cells.extend(["N/A", "N/A", "N/A", "N/A"])
                continue
            ci = detail.get("date_cluster_bootstrap")
            mean = detail.get("date_equal_mean")
            ci_text = (
                f"{_fmt(mean)} [{_fmt(ci['lower'])}, {_fmt(ci['upper'])}]"
                if ci else _fmt(mean))
            mode_cells.extend([
                ci_text,
                _fmt(detail.get("window_median")),
                _fmt(detail.get("window_p95")),
            ])
            mode_cells.append(_fmt(detail.get("n_windows"), 0))
        rows.append(
            "<tr>"
            f"<td>{html.escape(metric)} ↓</td>"
            + "".join(f"<td>{cell}</td>" for cell in mode_cells)
            + "</tr>")
    header = (
        "<tr><th>metric ↓</th>"
        "<th>forcing date mean [95% CI]</th>"
        "<th>forcing median</th><th>forcing P95</th><th>n</th>"
        "<th>planning date mean [95% CI]</th>"
        "<th>planning median</th><th>planning P95</th><th>n</th></tr>")
    return header + "".join(rows)


def _strata_table(rows: list[dict]) -> str:
    header = (
        "<tr><th>split</th><th>mode</th><th>stratum type</th>"
        "<th>stratum</th><th>n windows</th><th>n dates</th>"
        "<th>SOC NRMSE ↓</th><th>terminal SOC ↓</th>"
        "<th>min SOC ↓</th><th>solar NRMSE ↓</th>"
        "<th>load NRMSE ↓</th></tr>")

    def metric(row, name):
        return row.get(f"{name}_date_equal_mean")

    body = []
    for row in rows:
        body.append(
            "<tr>"
            f"<td>{html.escape(row['split'])}</td>"
            f"<td>{html.escape(row['mode'])}</td>"
            f"<td>{html.escape(row['stratum_type'])}</td>"
            f"<td>{html.escape(row['stratum'])}</td>"
            f"<td>{row['n_windows']}</td><td>{row['n_dates']}</td>"
            f"<td>{_fmt(metric(row, 'soc_curve_nrmse_pct'))}</td>"
            f"<td>{_fmt(metric(row, 'terminal_soc_abs_error_pp'))}</td>"
            f"<td>{_fmt(metric(row, 'minimum_soc_abs_error_pp'))}</td>"
            f"<td>{_fmt(metric(row, 'solar_power_nrmse_pct'))}</td>"
            f"<td>{_fmt(metric(row, 'load_power_nrmse_pct'))}</td>"
            "</tr>")
    return header + "".join(body)


def _worst_table(rows: list[dict], limit: int = 20) -> str:
    header = (
        "<tr><th>rank</th><th>case</th><th>mode</th><th>date</th>"
        "<th>phase</th><th>horizon</th><th>load</th><th>task</th>"
        "<th>SOC NRMSE ↓</th><th>terminal ↓</th><th>min ↓</th>"
        "<th>solar NRMSE ↓</th><th>load NRMSE ↓</th></tr>")
    body = []
    selected = []
    for mode in sorted({row["mode"] for row in rows}):
        selected.extend([
            row for row in rows if row["mode"] == mode
        ][:limit])
    for row in selected:
        body.append(
            "<tr>"
            f"<td>{row['worst_rank']}</td>"
            f"<td>{html.escape(row['case_id'])}</td>"
            f"<td>{html.escape(row['mode'])}</td>"
            f"<td>{html.escape(str(row['date']))}</td>"
            f"<td>{html.escape(row['phase_stratum'])}</td>"
            f"<td>{row['horizon_minutes']}</td>"
            f"<td>{html.escape(row['load_stratum'])}</td>"
            f"<td>{html.escape(row['task_stratum'])}</td>"
            f"<td>{_fmt(row['soc_curve_nrmse_pct'])}</td>"
            f"<td>{_fmt(row['terminal_soc_abs_error_pp'])}</td>"
            f"<td>{_fmt(row['minimum_soc_abs_error_pp'])}</td>"
            f"<td>{_fmt(row['solar_power_nrmse_pct'])}</td>"
            f"<td>{_fmt(row['load_power_nrmse_pct'])}</td>"
            "</tr>")
    return header + "".join(body)


def _legacy_compare_table(comparison: dict) -> str:
    metrics = (
        "soc_curve_mae_pp",
        "soc_curve_nrmse_pct",
        "terminal_soc_abs_error_pp",
        "minimum_soc_abs_error_pp",
        "available_energy_curve_nrmse_pct",
        "solar_power_nrmse_pct",
        "load_power_nrmse_pct",
        "solar_energy_abs_relative_error_pct",
        "load_energy_abs_relative_error_pct",
    )
    rows = []
    for mode in ("forcing_replay", "planning_replay"):
        mode_data = comparison.get(mode, {})
        if mode_data.get("status") == "unavailable":
            continue
        for metric in metrics:
            item = mode_data.get(metric, {})
            rows.append(
                "<tr>"
                f"<td>{html.escape(mode)}</td>"
                f"<td>{html.escape(metric)} ↓</td>"
                f"<td>{_fmt(item.get('core_date_equal_mean'))}</td>"
                f"<td>{_fmt(item.get('legacy_window_mean'))}</td>"
                f"<td>{_fmt(item.get('difference'))}</td>"
                "</tr>")
    return (
        "<tr><th>mode</th><th>metric ↓</th>"
        "<th>core</th><th>legacy W01–W05</th><th>core - legacy</th></tr>"
        + "".join(rows))


def _violin_like_summary(sliding: dict) -> str:
    rows = []
    for mode, summary in sliding.items():
        metrics = summary["metrics"]
        rows.append(
            "<tr>"
            f"<td>{html.escape(mode)}</td>"
            f"<td>{summary['n_windows']}</td>"
            f"<td>{summary['n_dates']}</td>"
            f"<td>{_fmt(metrics['soc_curve_nrmse_pct']['median'])}</td>"
            f"<td>{_fmt(metrics['soc_curve_nrmse_pct']['p95'])}</td>"
            f"<td>{_fmt(metrics['soc_curve_nrmse_pct']['max'])}</td>"
            f"<td>{_fmt(metrics['terminal_soc_abs_error_pp']['p95'])}</td>"
            f"<td>{_fmt(metrics['solar_power_nrmse_pct']['p95'])}</td>"
            f"<td>{_fmt(metrics['load_power_nrmse_pct']['p95'])}</td>"
            "</tr>")
    return (
        "<tr><th>mode</th><th>n windows</th><th>n dates</th>"
        "<th>SOC NRMSE median ↓</th><th>SOC NRMSE P95 ↓</th>"
        "<th>SOC NRMSE max ↓</th><th>terminal P95 ↓</th>"
        "<th>solar NRMSE P95 ↓</th><th>load NRMSE P95 ↓</th></tr>"
        + "".join(rows))


def _soc_floor_chart(
    frame: pd.DataFrame,
    title: str,
    *,
    soc_floor: float,
) -> str:
    source = frame.copy()
    source["t_start"] = pd.to_datetime(source["t_start"], errors="coerce")
    source = source.loc[source["t_start"].notna()].sort_values("t_start")
    if source.empty:
        return "<p>No aligned SOC data.</p>"
    width, height = 1040, 300
    left, right, top, bottom = 78, 22, 38, 54
    plot_width = width - left - right
    plot_height = height - top - bottom
    start = source["t_start"].iloc[0]
    end = source["t_start"].iloc[-1]
    seconds = (
        (source["t_start"] - start).dt.total_seconds().to_numpy(dtype=float))
    denominator = max(float(seconds[-1]), 1.0)

    def x_values(values):
        return left + values / denominator * plot_width

    def y_values(values):
        return top + (1.0 - values) * plot_height

    colors = ["#1976d2", "#d35400", "#00897b"]
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{html.escape(title)}" data-soc-floor="{soc_floor:.2f}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<line x1="{left}" y1="{top + plot_height}" '
        f'x2="{left + plot_width}" y2="{top + plot_height}" '
        'stroke="#455a64"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" '
        f'y2="{top + plot_height}" stroke="#455a64"/>',
        f'<text x="{left}" y="24" font-size="18" font-weight="600" '
        f'fill="#263238">{html.escape(title)}</text>',
        f'<text x="8" y="{top + plot_height / 2}" font-size="12" '
        f'fill="#455a64" transform="rotate(-90 8 '
        f'{top + plot_height / 2})">SOC</text>',
    ]
    for value in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
        y = float(y_values(value))
        parts.append(
            f'<line x1="{left}" y1="{y:.2f}" '
            f'x2="{left + plot_width}" y2="{y:.2f}" '
            'stroke="#eceff1"/>')
        parts.append(
            f'<text x="{left - 8}" y="{y + 4:.2f}" font-size="11" '
            f'text-anchor="end" fill="#546e7a">{value * 100:.0f}%</text>')
    floor_y = float(y_values(soc_floor))
    parts.append(
        f'<line x1="{left}" y1="{floor_y:.2f}" '
        f'x2="{left + plot_width}" y2="{floor_y:.2f}" '
        'stroke="#d32f2f" stroke-width="2" stroke-dasharray="8 6"/>')
    parts.append(
        f'<text x="{left + 8}" y="{floor_y - 7:.2f}" font-size="12" '
        f'fill="#c62828">SOC = {soc_floor * 100:.0f}% · 运营下限</text>')
    plotted = 0
    for column, label in (
        ("observed_soc", "observed"),
        ("predicted_soc", "predicted"),
        ("forcing_soc", "forcing predicted"),
        ("planning_soc", "planning predicted"),
    ):
        if column not in source:
            continue
        values = pd.to_numeric(source[column], errors="coerce").to_numpy(
            dtype=float)
        valid = np.isfinite(values)
        if not valid.any():
            continue
        points = " ".join(
            f"{x:.2f},{y:.2f}"
            for x, y in zip(x_values(seconds[valid]), y_values(values[valid])))
        color = colors[plotted % len(colors)]
        parts.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" '
            'stroke-width="2"/>')
        legend_x = left + 12 + plotted * 180
        parts.append(
            f'<line x1="{legend_x}" y1="{top + 10}" '
            f'x2="{legend_x + 28}" y2="{top + 10}" stroke="{color}" '
            'stroke-width="3"/>')
        parts.append(
            f'<text x="{legend_x + 34}" y="{top + 14}" font-size="12" '
            f'fill="#37474f">{html.escape(label)}</text>')
        plotted += 1
    parts.append(
        f'<text x="{left + plot_width}" y="{height - 18}" '
        f'font-size="11" text-anchor="end" fill="#546e7a">'
        f'{start.strftime("%Y-%m-%d %H:%M")} → '
        f'{end.strftime("%Y-%m-%d %H:%M")}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _worst_curve_charts(
    worst_rows: list[dict],
    series_cache: dict[tuple[str, str], pd.DataFrame],
    *,
    soc_floor: float,
    limit_per_mode: int = 5,
) -> str:
    sections = []
    for mode in sorted({row["mode"] for row in worst_rows}):
        selected = [
            row for row in worst_rows
            if row["mode"] == mode
        ][:limit_per_mode]
        for row in selected:
            series = series_cache.get((row["case_id"], mode))
            if series is None:
                continue
            state = series.loc[
                series["sample_kind"].isin(["initial", "state_end"])].copy()
            state["t_start"] = pd.to_datetime(state["t_start"])
            soc_chart = _soc_floor_chart(
                state,
                f"{row['case_id']} {mode}: actual vs predicted SOC",
                soc_floor=soc_floor,
            )
            interval = series.loc[
                series["sample_kind"] == "interval"].copy()
            interval["t_start"] = pd.to_datetime(
                interval["t_start"], errors="coerce")
            battery_chart = _svg_chart(
                interval,
                f"{row['case_id']} {mode}: battery available energy",
                [
                    ("observed_battery_available_energy_kWh", "observed"),
                    ("predicted_battery_available_energy_kWh", "predicted"),
                ],
                y_unit="kWh",
            )
            solar_chart = _svg_chart(
                interval,
                f"{row['case_id']} {mode}: solar-array bus power",
                [
                    ("observed_solar_array_available_power_W", "observed"),
                    ("predicted_solar_array_available_power_W", "predicted"),
                ],
                y_unit="W",
            )
            solar_energy_chart = _svg_chart(
                interval,
                f"{row['case_id']} {mode}: solar step energy",
                [
                    ("observed_solar_array_available_energy_step_Wh",
                     "observed Wh/step"),
                    ("predicted_solar_array_available_energy_step_Wh",
                     "predicted Wh/step"),
                ],
                y_unit="Wh/step",
            )
            sections.append(
                "<div class='curve'>"
                f"<h3>{html.escape(row['case_id'])} · {html.escape(mode)}"
                f" · rank {row['worst_rank']}</h3>{soc_chart}"
                f"{battery_chart}{solar_chart}{solar_energy_chart}</div>")
    return "".join(sections)


def render_benchmark_report(
    aggregate: dict,
    metrics: pd.DataFrame,
    strata: list[dict],
    worst: list[dict],
    series_cache: dict[tuple[str, str], pd.DataFrame],
    *,
    run_id: str,
) -> str:
    coverage = aggregate["coverage"]
    policy = aggregate.get("policy", {})
    benchmark_title = policy.get(
        "display_name",
        f"{BENCHMARK_NAME} v{BENCHMARK_VERSION}")
    soc_floor = float(policy.get("soc_floor", 0.05))
    floor_pct = soc_floor * 100.0
    core_cov = coverage["core_nonoverlap"]
    sliding_cov = coverage["sliding_stress"]
    legacy = aggregate.get("legacy_reference", {})
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(benchmark_title)}</title>
<style>
body {{ margin:0; font-family:"Segoe UI","Microsoft YaHei",sans-serif;
       background:#f4f6f7; color:#263238; }}
main {{ max-width:1280px; margin:0 auto; padding:28px; }}
section {{ background:white; border-radius:10px; padding:18px;
           margin:18px 0; box-shadow:0 2px 12px rgba(38,50,56,.07); }}
h1,h2,h3 {{ margin-top:0; }}
table {{ border-collapse:collapse; width:100%; font-size:12px; }}
th,td {{ border-bottom:1px solid #eceff1; padding:7px; text-align:left; }}
th {{ background:#eceff1; }}
.cards {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }}
.card {{ background:white; border-radius:9px; padding:14px;
         box-shadow:0 2px 10px rgba(38,50,56,.06); }}
.card b {{ display:block; font-size:12px; color:#607d8b; }}
.card span {{ font-size:20px; font-weight:650; }}
.note {{ background:#fff8e1; border-left:4px solid #f9a825;
         padding:12px 14px; }}
.curve {{ margin:18px 0; border-top:1px solid #eceff1; padding-top:14px; }}
svg {{ width:100%; height:auto; }}
</style>
</head><body><main>
<h1>{html.escape(benchmark_title)}</h1>
<p>SCS-01-01 · run_id <code>{html.escape(run_id)}</code> · 冻结模型，无测试集调参。</p>
<div class="note">
<b>主集可做主要效果判断。</b> `core_nonoverlap` 每个连续段只取一个窗口，
82 段互不重叠。`sliding_stress` 共 {sliding_cov['n_cases']} 个窗口，
互相重叠，只用于覆盖与稳定性压力检查，不报告独立样本置信区间。
`legacy_reference` 的 W01–W05 单独展示，不重复计入主汇总。
<br><b>当前运营 SOC 下限：{floor_pct:.0f}%</b>。太阳阵可用能力是母线侧 W/逐步 Wh；
蓄电池可用能力是高于 floor 的存储 kWh/Ah，两者不相加。
</div>
<div class="cards">
  <div class="card"><b>核心窗口</b><span>{core_cov['n_cases']}</span></div>
  <div class="card"><b>日期覆盖</b><span>{core_cov['dates']}</span></div>
  <div class="card"><b>滑动窗口</b><span>{sliding_cov['n_cases']}</span></div>
  <div class="card"><b>运营下限</b><span>{floor_pct:.0f}%</span></div>
</div>
{(
    '<section><h2>CORE-S020 专题页</h2>'
    '<p><a href="cases/core/CORE-S020/case_report.html">'
    '打开 CORE-S020 的 SOC、蓄电池可用电量和太阳阵曲线</a></p></section>'
    if any(item.get("case_id") == "CORE-S020"
           for item in aggregate.get("highlight_cases", []))
    else ""
)}
<section><h2>覆盖范围</h2>
<p>Core phase: {html.escape(json.dumps(core_cov['phases'], ensure_ascii=False))};
horizons: {html.escape(json.dumps(core_cov['horizons'], ensure_ascii=False))};
load: {html.escape(json.dumps(core_cov['load'], ensure_ascii=False))};
task change: {html.escape(json.dumps(core_cov['task_change'], ensure_ascii=False))}.</p>
<p>Sliding phase: {html.escape(json.dumps(sliding_cov['phases'], ensure_ascii=False))};
horizons: {html.escape(json.dumps(sliding_cov['horizons'], ensure_ascii=False))};
load: {html.escape(json.dumps(sliding_cov['load'], ensure_ascii=False))};
task change: {html.escape(json.dumps(sliding_cov['task_change'], ensure_ascii=False))}.</p>
</section>
<section><h2>主集指标：日期等权均值、95% 日期聚类 Bootstrap、窗口分布</h2>
<table><thead>{_metric_core_table(aggregate['core_nonoverlap'])}</thead></table>
</section>
<section><h2>滑动压力集</h2>
<p>只做压力覆盖；窗口重叠，不能据此声称独立泛化置信区间。</p>
<table>{_violin_like_summary(aggregate['sliding_stress'])}</table>
</section>
<section><h2>分层结果（Core 为主）</h2>
<table><thead>{_strata_table(strata)}</thead></table>
</section>
<section><h2>最差 Core 窗口（按 SOC 曲线 NRMSE 排序）</h2>
<table><thead>{_worst_table(worst, limit=10)}</thead></table>
</section>
<section><h2>Worst-case 曲线</h2>
{_worst_curve_charts(worst, series_cache, soc_floor=soc_floor)}
</section>
<section><h2>与 W01–W05 Legacy Reference 对照</h2>
<p>状态：{html.escape(str(legacy.get('status')))}。Legacy 只作参照，
不计入主集。若运营 policy 不同，误差差异主要是口径变化，不能解释为改善或恶化。</p>
{(
    "<table>" + _legacy_compare_table(legacy.get('comparison', {})) + "</table>"
    if policy.get("comparison_policy") == "baseline" else
    "<p>Policy 已变化，不提供改善/恶化比较。</p>"
)}
</section>
<section><h2>能力边界</h2>
<ul>
<li>真实留出日期 63 个、813 个有效分钟、82 个短段；每段仅 6–12 个分钟点。</li>
<li>SOC 是 TMD019/V-SOC 条件标签，存在电压量化台阶，不是飞行级绝对 SOC。</li>
<li>太阳是方案 B 代理；电池充放电由母线差额推断，不是独立测量。</li>
<li>任务计划为历史功率变化反推，不是事前上注计划。</li>
<li>planning 相位来自回看案例；没有可信 TLE/姿态时不能称物理轨道模型验证。</li>
<li>coverage 只代表当前 63 个留出日期和短窗口，不外推到全季节、全寿命。</li>
</ul>
</section>
</main></body></html>"""


def write_highlight_case_report(
    out_root: Path,
    case_id: str,
    series_cache: dict[tuple[str, str], pd.DataFrame],
    metrics: pd.DataFrame,
    *,
    policy: dict,
) -> dict | None:
    available = {
        mode: series_cache[(case_id, mode)]
        for mode in MODES if (case_id, mode) in series_cache
    }
    if not available:
        return None
    case_dir = out_root / "cases" / "core" / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    combined_series = []
    for mode, series in available.items():
        item = series.copy()
        item["mode"] = mode
        combined_series.append(item)
    combined = pd.concat(combined_series, ignore_index=True)
    curves_path = case_dir / "prediction_curves.csv"
    _atomic_write_frame(combined, curves_path)
    case_metrics = metrics.loc[
        (metrics["split"] == "core_nonoverlap")
        & (metrics["case_id"] == case_id)].copy()
    metrics_path = case_dir / "case_metrics.csv"
    _atomic_write_frame(case_metrics, metrics_path)
    forcing = available.get("forcing_replay")
    planning = available.get("planning_replay")
    base = forcing if forcing is not None else planning
    observed_state = base.loc[
        base["sample_kind"].isin(["initial", "state_end"]),
        ["t_start", "observed_soc"]].drop_duplicates("t_start")
    soc_frame = observed_state.copy()
    if forcing is not None:
        forcing_state = forcing.loc[
            forcing["sample_kind"].isin(["initial", "state_end"]),
            ["t_start", "predicted_soc"]].rename(
                columns={"predicted_soc": "forcing_soc"})
        soc_frame = soc_frame.merge(
            forcing_state, on="t_start", how="left")
    if planning is not None:
        planning_state = planning.loc[
            planning["sample_kind"].isin(["initial", "state_end"]),
            ["t_start", "predicted_soc"]].rename(
                columns={"predicted_soc": "planning_soc"})
        soc_frame = soc_frame.merge(
            planning_state, on="t_start", how="left")
    soc_chart = _soc_floor_chart(
        soc_frame,
        f"{case_id}: SOC and operating floor",
        soc_floor=float(policy["soc_floor"]),
    )
    interval = base.loc[base["sample_kind"] == "interval"].copy()
    interval["t_start"] = pd.to_datetime(interval["t_start"])
    for mode, series in available.items():
        subset = series.loc[
            series["sample_kind"] == "interval",
            [
                "t_start",
                "predicted_battery_available_energy_kWh",
                "predicted_solar_array_available_power_W",
                "predicted_solar_array_available_energy_step_Wh",
            ]].copy()
        subset["t_start"] = pd.to_datetime(
            subset["t_start"], errors="coerce")
        subset = subset.rename(columns={
            "predicted_battery_available_energy_kWh":
                f"{mode}_battery_available_kWh",
            "predicted_solar_array_available_power_W":
                f"{mode}_solar_power_W",
            "predicted_solar_array_available_energy_step_Wh":
                f"{mode}_solar_step_Wh",
        })
        interval = interval.merge(subset, on="t_start", how="left")
    battery_chart = _svg_chart(
        interval,
        f"{case_id}: battery available energy",
        [
            ("observed_battery_available_energy_kWh", "observed"),
            ("forcing_replay_battery_available_kWh", "forcing"),
            ("planning_replay_battery_available_kWh", "planning"),
        ],
        y_unit="kWh",
    )
    solar_chart = _svg_chart(
        interval,
        f"{case_id}: solar-array bus power",
        [
            ("observed_solar_array_available_power_W", "observed"),
            ("forcing_replay_solar_power_W", "forcing"),
            ("planning_replay_solar_power_W", "planning"),
        ],
        y_unit="W",
    )
    solar_energy_chart = _svg_chart(
        interval,
        f"{case_id}: solar-array available energy per step",
        [
            ("observed_solar_array_available_energy_step_Wh", "observed"),
            ("forcing_replay_solar_step_Wh", "forcing"),
            ("planning_replay_solar_step_Wh", "planning"),
        ],
        y_unit="Wh/step",
    )
    rows = []
    for row in case_metrics.itertuples():
        rows.append(
            "<tr>"
            f"<td>{html.escape(row.mode)}</td>"
            f"<td>{_fmt(row.terminal_soc_abs_error_pp)} ↓</td>"
            f"<td>{_fmt(row.battery_available_energy_terminal_predicted_kWh)}</td>"
            f"<td>{_fmt(row.battery_available_energy_terminal_observed_kWh)}</td>"
            f"<td>{_fmt(row.battery_available_energy_terminal_abs_error_kWh)} ↓</td>"
            f"<td>{_fmt(row.solar_array_available_power_terminal_predicted_W)}</td>"
            f"<td>{_fmt(row.solar_array_available_power_terminal_observed_W)}</td>"
            f"<td>{_fmt(row.solar_array_available_power_terminal_abs_error_W)} ↓</td>"
            "</tr>")
    floor_pct = float(policy["soc_floor"]) * 100.0
    report = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(case_id)} · PBE_Pro SOC floor {floor_pct:.0f}%</title>
<style>
body{{margin:0;font-family:"Segoe UI","Microsoft YaHei",sans-serif;
background:#f5f7f8;color:#263238}}main{{max-width:1180px;margin:auto;padding:28px}}
section{{background:white;border-radius:10px;padding:18px;margin:18px 0;
box-shadow:0 2px 12px rgba(38,50,56,.07)}}table{{border-collapse:collapse;width:100%}}
th,td{{padding:8px;border-bottom:1px solid #eceff1;text-align:left;font-size:13px}}
th{{background:#eceff1}}svg{{width:100%;height:auto}}.note{{background:#fff8e1;
padding:12px 14px;border-left:4px solid #f9a825}}
</style></head><body><main>
<h1>{html.escape(case_id)} · SOC floor {floor_pct:.0f}%</h1>
<div class="note">太阳阵可用能力为母线侧功率 W 与逐步 Wh；蓄电池可用能力为
高于 floor 的存储 kWh/Ah。两类单位不同，不相加。</div>
<section><h2>SOC</h2>{soc_chart}</section>
<section><h2>蓄电池可用电量</h2>{battery_chart}</section>
<section><h2>太阳阵母线可用功率</h2>{solar_chart}</section>
<section><h2>太阳阵逐步可用能量</h2>{solar_energy_chart}</section>
<section><h2>终点结果</h2>
<table><tr><th>mode</th><th>终端 SOC error pp ↓</th>
<th>电池可用 kWh 预测</th><th>电池可用 kWh 实际</th><th>电池可用误差 kWh ↓</th>
<th>太阳功率 预测 W</th><th>太阳功率 实际 W</th><th>太阳功率误差 W ↓</th></tr>
{''.join(rows)}</table></section>
</main></body></html>"""
    report_path = case_dir / "case_report.html"
    _atomic_write_text(report_path, report)
    return {
        "case_id": case_id,
        "report_html": str(report_path.resolve()),
        "prediction_curves_csv": str(curves_path.resolve()),
        "case_metrics_csv": str(metrics_path.resolve()),
        "files_sha256": {
            "case_report.html": sha256_file(report_path),
            "prediction_curves.csv": sha256_file(curves_path),
            "case_metrics.csv": sha256_file(metrics_path),
        },
    }


def record_benchmark_history(
    *,
    global_history_dir: Path,
    benchmark_history_dir: Path,
    run_id: str,
    recorded_at: str,
    history_summary: dict,
    policy: dict,
) -> dict:
    """Append convergence history only after all pre-history artifacts succeed."""
    history_result = update_convergence_history(
        global_history_dir,
        history_summary,
        recorded_at=recorded_at,
    )
    global_history_json = global_history_dir / "convergence_history.json"
    history_document = json.loads(
        global_history_json.read_text(encoding="utf-8"))
    for entry in history_document["entries"]:
        if entry.get("run_id") == run_id:
            entry["acceptance_rule"] = BENCHMARK_ACCEPTANCE_RULE
    history_document.setdefault("acceptance_rule_by_case_set", {})
    history_document["acceptance_rule_by_case_set"][LEGACY_CASE_SET] = (
        ACCEPTANCE_RULE)
    history_document["acceptance_rule_by_case_set"][
        policy["core_case_set"]] = BENCHMARK_ACCEPTANCE_RULE
    _write_json(global_history_json, history_document)
    history_result["appended_entries"] = [
        entry for entry in history_document["entries"]
        if entry.get("run_id") == run_id
    ]
    benchmark_history_dir.mkdir(parents=True, exist_ok=True)
    history_copy_audit = {}
    for filename in ("convergence_history.json", "convergence_history.csv"):
        history_copy_audit[filename] = _copy_if_distinct(
            global_history_dir / filename,
            benchmark_history_dir / filename,
        )
    _write_json(
        benchmark_history_dir / "benchmark_convergence_entries.json",
        history_result["appended_entries"],
    )
    return {
        "global_json": str(
            (global_history_dir / "convergence_history.json").resolve()),
        "global_csv": str(
            (global_history_dir / "convergence_history.csv").resolve()),
        "benchmark_json": str(
            (benchmark_history_dir / "convergence_history.json").resolve()),
        "benchmark_csv": str(
            (benchmark_history_dir / "convergence_history.csv").resolve()),
        "benchmark_entries_json": str(
            (benchmark_history_dir /
             "benchmark_convergence_entries.json").resolve()),
        "copy_audit": history_copy_audit,
        "appended_entries": history_result["appended_entries"],
        "case_set": policy["core_case_set"],
        "sliding_in_convergence_history": False,
    }


def run_curve_benchmark(
    profile_dir: str | Path,
    *,
    out_dir: str | Path | None = None,
    history_dir: str | Path | None = None,
    policy_config: str | Path | dict | None = None,
    run_id: str | None = None,
    recorded_at: str | None = None,
    modes: tuple[str, ...] = MODES,
    include_sliding: bool = True,
    limit_core: int | None = None,
    limit_sliding: int | None = None,
    bootstrap_samples: int = BOOTSTRAP_SAMPLES,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    progress: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict], dict]:
    profile_root = Path(profile_dir).resolve()
    profile_preview = _profile_inputs(profile_root)
    policy = resolve_operating_policy(profile_preview, policy_config)
    out_root = (
        Path(out_dir).resolve() if out_dir is not None
        else profile_root / "replay_benchmark" / policy["output_slug"]
    )
    out_root.mkdir(parents=True, exist_ok=True)
    global_history_dir = (
        Path(history_dir).resolve() if history_dir is not None
        else profile_root / "replay_evaluation" / "history"
    )
    now = datetime.now(TIMEZONE)
    run_id = run_id or now.strftime(
        f"curve-benchmark-{policy['output_slug']}-%Y%m%dT%H%M%S%z")
    recorded_at = recorded_at or now.isoformat(timespec="seconds")
    history_json = global_history_dir / "convergence_history.json"
    existing_history = _read_history(history_json)
    if any(entry.get("run_id") == run_id for entry in existing_history):
        raise BenchmarkError(
            f"run_id 已存在，拒绝覆盖收敛台账: {run_id}")
    _require_modes(modes)
    core_cases, sliding_cases, built = build_curve_cases(
        profile_root,
        policy=policy,
        include_sliding=include_sliding,
        limit_core=limit_core,
        limit_sliding=limit_sliding,
    )
    core_records = write_case_artifacts(
        out_root / "cases" / "core", core_cases)
    sliding_records = write_case_artifacts(
        out_root / "cases" / "sliding", sliding_cases)
    if progress:
        print(
            f"wrote cases: core={len(core_cases)}, "
            f"sliding={len(sliding_cases)}",
            flush=True,
        )
    all_cases = core_cases + sliding_cases
    # 4.4: enforce the holdout boundary against the frozen models for EVERY
    # case window (start..end), not only the legacy replay start dates.
    holdout_boundary = validate_holdout_boundary(
        profile_root,
        all_cases,
        unit_model=built["core_data"]["profile"]["unit_models"],
        solar_model=built["core_data"]["profile"]["solar_model"],
    )
    metrics, series_cache, failures = evaluate_cases(
        built["core_data"]["profile"],
        all_cases,
        tuple(modes),
        keep_core_series=True,
        progress=progress,
    )
    legacy_metrics, legacy_contract = load_legacy_reference(profile_root)
    core_aggregate = {
        mode: _core_mode_aggregate(
            metrics,
            mode,
            seed=bootstrap_seed,
            samples=bootstrap_samples,
        )
        for mode in modes
    }
    sliding_aggregate = {
        mode: _distribution_summary(metrics, mode)
        for mode in modes
    }
    strata = (
        _strata_rows(
            metrics, split="core_nonoverlap", seed=bootstrap_seed)
        + _strata_rows(
            metrics, split="sliding_stress", seed=bootstrap_seed)
    )
    worst = _worst_rows(metrics, per_mode=20)
    legacy_comparison = _legacy_comparison(
        core_aggregate, legacy_metrics)
    legacy_status = (
        "not_comparable_policy_change"
        if policy.get("comparison_policy") != "baseline"
        else legacy_contract.get("status", "unknown"))
    command = "python " + " ".join([Path(sys.argv[0]).name, *sys.argv[1:]])
    provenance = _benchmark_provenance(
        profile_root,
        built["core_data"]["profile"],
        command=command,
    )
    coverage = built["coverage"]
    coverage["expected_contract"] = {
        "valid_minutes": 813,
        "dates": 63,
        "segments": 82,
        "segment_sample_range": [6, 12],
    }
    coverage["actual_contract"] = built["core_data"]["counts"]
    coverage["core_nonoverlap"]["n_cases"] = len(core_cases)
    coverage["sliding_stress"]["n_cases"] = len(sliding_cases)
    aggregate = {
        "benchmark": policy["display_name"],
        "version": policy["benchmark_version"],
        "schema_version": SCHEMA_VERSION,
        "satellite_id": "SCS-01-01",
        "output_dir": str(out_root.resolve()),
        "run_id": run_id,
        "recorded_at": recorded_at,
        "modes": list(modes),
        "policy": policy,
        "core_case_set": policy["core_case_set"],
        "sliding_case_set": policy["sliding_case_set"],
        "coverage": coverage,
        "holdout_boundary": holdout_boundary,
        "load_stratum_threshold_source":
            built["core_data"]["load_stratum_threshold_source"],
        "core_nonoverlap": core_aggregate,
        "sliding_stress": sliding_aggregate,
        "legacy_reference": {
            "status": legacy_status,
            "policy_comparison": policy.get(
                "comparison_policy", "not_defined"),
            "contract": legacy_contract,
            "metrics": (
                legacy_metrics.to_dict(orient="records")
                if not legacy_metrics.empty else []),
            "comparison": legacy_comparison,
        },
        "metric_registry": BENCHMARK_METRIC_REGISTRY,
        "convergence_vector": list(CONVERGENCE_VECTOR),
        "acceptance_rule": BENCHMARK_ACCEPTANCE_RULE,
        "failures": failures,
        "provenance": provenance,
        "evidence_boundary": {
            "core_nonoverlap": (
                "primary effect judgement within the current 63 holdout dates"),
            "sliding_stress": (
                "coverage/stability stress only; overlapping and not "
                "independent samples"),
            "legacy_reference": (
                "W01-W05 display comparison only; excluded from core"),
            "task_origin": TASK_ORIGIN,
            "soc_reference": "TMD019_v_soc_minute_mapping",
            "solar_reference": "scheme_b_proxy",
            "phase_independence": (
                "planning phase is supplied from retrospective case; "
                "not a physical orbit-model validation"),
            "generalisation": (
                "does not extend beyond 63 holdout dates and 6-12 minute "
                "continuous segments"),
        },
    }
    history_summary = _history_compatible_summary(
        run_id=run_id,
        core_aggregate=core_aggregate,
        core_cases=core_cases,
        modes=tuple(modes),
        provenance=provenance,
        core_case_set=policy["core_case_set"],
    )
    benchmark_metrics = metrics.copy().sort_values(
        ["split", "mode", "date", "case_id"]).reset_index(drop=True)
    index_rows = _case_index_rows(core_records + sliding_records)
    index_frame = pd.DataFrame(index_rows).sort_values(
        ["split", "case_id"]).reset_index(drop=True)
    _atomic_write_frame(index_frame, out_root / "index.csv")
    _write_jsonl(
        out_root / "inputs.jsonl",
        [{
            "case_id": record["case"]["case_id"],
            "split": record["case"]["split"],
            "input": record["case"]["request"],
            "current_state": record["case"]["current_state"],
            "task_plan": record["case"]["task_plan"],
        } for record in core_records + sliding_records],
    )
    _write_jsonl(
        out_root / "labels.jsonl",
        [{
            "case_id": record["case"]["case_id"],
            "split": record["case"]["split"],
            "label": record["case"]["label"],
            "metadata": record["case"]["metadata"],
        } for record in core_records + sliding_records],
    )
    _atomic_write_frame(
        benchmark_metrics,
        out_root / "benchmark_metrics_windows.csv",
    )
    legacy_metrics_path = out_root / "legacy_reference_metrics.csv"
    if not legacy_metrics.empty:
        _atomic_write_frame(
            legacy_metrics.sort_values(
                ["mode", "case_id"]).reset_index(drop=True),
            legacy_metrics_path,
        )
    strata_frame = pd.DataFrame(strata)
    _atomic_write_frame(
        strata_frame,
        out_root / "benchmark_metrics_strata.csv",
    )
    worst_frame = pd.DataFrame(worst)
    _atomic_write_frame(
        worst_frame,
        out_root / "benchmark_worst_cases.csv",
    )
    failures_frame = pd.DataFrame(failures)
    _atomic_write_frame(
        failures_frame,
        out_root / "benchmark_failures.csv",
    )
    highlight_cases = []
    core020 = write_highlight_case_report(
        out_root,
        "CORE-S020",
        series_cache,
        benchmark_metrics,
        policy=policy,
    )
    if core020 is not None:
        highlight_cases.append(core020)
    aggregate["highlight_cases"] = highlight_cases
    aggregate["history"] = record_benchmark_history(
        global_history_dir=global_history_dir,
        benchmark_history_dir=out_root / "history",
        run_id=run_id,
        recorded_at=recorded_at,
        history_summary=history_summary,
        policy=policy,
    )
    _write_json(
        out_root / "benchmark_metrics_aggregate.json",
        aggregate,
    )
    report_text = render_benchmark_report(
        aggregate,
        benchmark_metrics,
        strata,
        worst,
        series_cache,
        run_id=run_id,
    )
    _atomic_write_text(out_root / "benchmark_report.html", report_text)
    manifest_cases = [
        _manifest_case(record)
        for record in core_records + sliding_records
    ]
    manifest = {
        "benchmark": policy["display_name"],
        "version": policy["benchmark_version"],
        "schema_version": SCHEMA_VERSION,
        "satellite_id": "SCS-01-01",
        "run_id": run_id,
        "generated_at": recorded_at,
        "command": command,
        "policy": policy,
        "core_case_set": policy["core_case_set"],
        "sliding_case_set": policy["sliding_case_set"],
        "contract": {
            "train_end":
                built["core_data"]["split"]["train_end_inclusive"],
            "test_start": built["core_data"]["split"]["cutoff"],
            "test_end":
                built["core_data"]["split"]["test_end_inclusive"],
            "no_test_refit": True,
            "core_nonoverlap": "one deterministic window per continuous segment",
            "sliding_step_minutes": 1,
            "sliding_horizons_minutes": list(SLIDING_HORIZONS),
            "task_origin": TASK_ORIGIN,
        },
        "coverage": coverage,
        "provenance": provenance,
        "highlight_cases": highlight_cases,
        "splits": {
            "core_nonoverlap": {
                "case_count": len(core_cases),
                "cases": [
                    item for item in manifest_cases
                    if item["split"] == "core_nonoverlap"
                ],
            },
            "sliding_stress": {
                "case_count": len(sliding_cases),
                "independent_samples": False,
                "cases": [
                    item for item in manifest_cases
                    if item["split"] == "sliding_stress"
                ],
            },
            "legacy_reference": {
                "case_ids": ["W01", "W02", "W03", "W04", "W05"],
                "excluded_from_core_aggregate": True,
                "metrics_file": (
                    str(legacy_metrics_path.resolve())
                    if legacy_metrics_path.is_file() else None),
                **legacy_contract,
            },
        },
        "files": {},
        "history": aggregate["history"],
    }
    output_filenames = [
        "index.csv", "inputs.jsonl", "labels.jsonl",
        "benchmark_metrics_windows.csv",
        "benchmark_metrics_aggregate.json",
        "benchmark_metrics_strata.csv",
        "benchmark_worst_cases.csv",
        "benchmark_report.html",
        "benchmark_failures.csv",
    ]
    if legacy_metrics_path.is_file():
        output_filenames.append("legacy_reference_metrics.csv")
    for filename in output_filenames:
        path = out_root / filename
        manifest["files"][filename] = {
            "path": str(path.resolve()),
            "sha256": sha256_file(path),
            "bytes": path.stat().st_size,
        }
    _write_json(out_root / "manifest.json", manifest)
    return benchmark_metrics, strata_frame, worst, aggregate


def _require_modes(modes: tuple[str, ...]) -> None:
    if not modes:
        raise BenchmarkError("至少选择一个模式")
    invalid = set(modes) - set(MODES)
    if invalid:
        raise BenchmarkError(f"未支持模式: {sorted(invalid)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile-dir", type=Path,
        default=Path("satellites/SCS-01-01"))
    parser.add_argument(
        "--out-dir", type=Path, default=None)
    parser.add_argument("--history-dir", type=Path, default=None)
    parser.add_argument(
        "--policy-config", type=Path, default=None,
        help="PBE_Pro operating policy JSON; omitted keeps historical profile floor")
    parser.add_argument("--run-id", default=None)
    parser.add_argument(
        "--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--no-sliding", action="store_true")
    parser.add_argument("--limit-core", type=int, default=None)
    parser.add_argument("--limit-sliding", type=int, default=None)
    parser.add_argument("--bootstrap-samples", type=int,
                        default=BOOTSTRAP_SAMPLES)
    parser.add_argument("--bootstrap-seed", type=int,
                        default=BOOTSTRAP_SEED)
    args = parser.parse_args(argv)
    metrics, strata, worst, aggregate = run_curve_benchmark(
        args.profile_dir,
        out_dir=args.out_dir,
        history_dir=args.history_dir,
        policy_config=args.policy_config,
        run_id=args.run_id,
        modes=tuple(args.modes),
        include_sliding=not args.no_sliding,
        limit_core=args.limit_core,
        limit_sliding=args.limit_sliding,
        bootstrap_samples=args.bootstrap_samples,
        bootstrap_seed=args.bootstrap_seed,
    )
    print(
        f"完成 {aggregate['benchmark']} v{aggregate['version']}; "
        f"run_id={aggregate['run_id']}; "
        f"core={aggregate['coverage']['core_nonoverlap']['n_cases']}; "
        f"sliding={aggregate['coverage']['sliding_stress']['n_cases']}",
        flush=True,
    )
    for mode in aggregate["modes"]:
        metrics_value = aggregate["core_nonoverlap"][mode]["metrics"]
        print(
            f"{mode}: SOC MAE={metrics_value['soc_curve_mae_pp']:.6f} pp, "
            f"SOC NRMSE={metrics_value['soc_curve_nrmse_pct']:.6f}%, "
            f"terminal={metrics_value['terminal_soc_abs_error_pp']:.6f} pp",
            flush=True,
        )
    output_dir = Path(aggregate["output_dir"])
    print(f"metrics_csv: {output_dir / 'benchmark_metrics_windows.csv'}")
    print(f"aggregate_json: {output_dir / 'benchmark_metrics_aggregate.json'}")
    print(f"report_html: {output_dir / 'benchmark_report.html'}")
    print(f"history_json: {aggregate['history']['global_json']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
