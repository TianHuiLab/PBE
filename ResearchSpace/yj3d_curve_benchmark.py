#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build PBE_Pro curve-forecast benchmarks for YJ-3D.

The benchmark is deliberately separate from the SCS-01-01 implementation:

* actual SOC is the YJ-3D initial V-SOC anchor plus TMEA006 current integration;
* actual solar is the verified eight-channel BCR output sum;
* phase is TMZS003, preserved in Beijing time;
* planning uses the chronological-holdout solar model, never the later model
  whose training window overlaps the test dates;
* core windows cover all 19 holdout dates and are non-overlapping;
* the stress set is a deterministic, overlapping date-by-horizon sample and is
  excluded from confidence intervals;
* W01-W06 remain a separate legacy reference.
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
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from advanced_energy_forecast import _svg_chart
from curve_benchmark import (
    _bootstrap_date_mean,
    _date_metric_values,
    _fmt,
    _soc_floor_chart,
)
from replay_advanced_forecast import (
    ACCEPTANCE_RULE,
    CONVERGENCE_VECTOR,
    METRIC_REGISTRY as REPLAY_METRIC_REGISTRY,
    ReplayError,
    TASK_ORIGIN,
    _bj_naive,
    _bj_timestamp,
    _combine_phase_segments,
    _dedupe_exact,
    _phase_kind,
    update_convergence_history,
)
from solar_power_provider import PolynomialSolarPowerProvider
from stage2_cases import _extract_historical_tasks
from stage2_quality import analyze_intervals, integrate_checked_soc
from stage2_testset import _task_models_available
from unit_power_model import (
    _atomic_write_frame,
    _atomic_write_text,
    _json_safe,
    _require,
    forecast_from_plan,
    predict_battery_state,
    sha256_file,
)
from yj3d_power_forecast import YJ3DHistoricalSnapshotProvider


BENCHMARK_NAME = "PBE_Pro YJ-3D Curve Benchmark"
BENCHMARK_VERSION = "1.0-socfloor40"
SCHEMA_VERSION = "1.0"
TIMEZONE_NAME = "Asia/Shanghai"
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
MODES = ("forcing_replay", "planning_replay")
CORE_HORIZONS = (10, 30, 45)
STRESS_HORIZONS = (10, 30, 45)
CORE_GRID_MINUTES = 30
BOOTSTRAP_SEED = 20261119
BOOTSTRAP_SAMPLES = 5000
STRESS_SEED = 20261119

CORE_CASE_SET = (
    "PBE_Pro-YJ3D-Curve-Benchmark-v1-socfloor40-core_nonoverlap")
STRESS_CASE_SET = (
    "PBE_Pro-YJ3D-Curve-Benchmark-v1-socfloor40-sliding_stress")
LEGACY_CASE_SET = "YJ3D-W01-W02-W03-W04-W05-W06"

AGGREGATED_METRICS = (
    "soc_curve_mae_pp",
    "soc_curve_rmse_pp",
    "soc_curve_nrmse_pct",
    "soc_curve_p95_abs_error_pp",
    "soc_curve_max_abs_error_pp",
    "terminal_soc_abs_error_pp",
    "minimum_soc_abs_error_pp",
    "battery_available_energy_terminal_abs_error_kWh",
    "battery_available_energy_curve_rmse_kWh",
    "battery_available_energy_curve_nrmse_pct",
    "battery_available_Ah_terminal_abs_error",
    "solar_array_available_power_rmse_W",
    "solar_array_available_power_nrmse_pct",
    "solar_array_available_power_terminal_abs_error_W",
    "solar_array_available_energy_abs_relative_error_pct",
    "load_power_rmse_W",
    "load_power_nrmse_pct",
    "load_energy_abs_relative_error_pct",
    "battery_charge_power_rmse_W",
    "battery_discharge_power_rmse_W",
    "task_unit_power_nrmse_mean_pct",
)

METRIC_REGISTRY = {
    **REPLAY_METRIC_REGISTRY,
    "battery_available_energy_terminal_abs_error_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition": "终端可用电量误差，可用电量定义为高于 40% floor 的储量",
    },
    "battery_available_energy_curve_rmse_kWh": {
        "direction": "↓",
        "unit": "kWh",
        "definition": "40% floor 以上电池可用电量曲线 RMSE",
    },
    "battery_available_energy_curve_nrmse_pct": {
        "direction": "↓",
        "unit": "% of nominal energy",
        "definition": "电池可用电量 RMSE 除以 37.69 Ah × 25.27 V",
    },
    "battery_available_Ah_terminal_abs_error": {
        "direction": "↓",
        "unit": "Ah",
        "definition": "终端高于 40% floor 的可用 Ah 误差",
    },
    "solar_array_available_power_rmse_W": {
        "direction": "↓",
        "unit": "W",
        "definition": "YJ-3D BCR 母线输出侧功率 RMSE；地影强制为 0",
    },
    "solar_array_available_energy_abs_relative_error_pct": {
        "direction": "↓",
        "unit": "%",
        "definition": "BCR 逐步可用能量合计的绝对相对误差",
    },
}

BENCHMARK_ACCEPTANCE_RULE = {
    **ACCEPTANCE_RULE,
    "version": "pbe-yj3d-benchmark-acceptance-1.0",
    "first_run": (
        "首个 YJ-3D 40% policy run 建立基线；不声明相对历史 0% policy 的改善"),
    "solar_reference": "YJ-3D 八路 BCR 输出侧功率和",
    "soc_reference": (
        "窗口起点 V-SOC 锚点 + TMEA006 电流积分；仅条件标签"),
}


class YJ3DBenchmarkError(ReplayError):
    """Raised when YJ-3D benchmark inputs violate the evidence contract."""


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_json(path: Path, value: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(_json_safe(value), ensure_ascii=False, indent=2,
                   allow_nan=False),
    )


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    text = "\n".join(
        json.dumps(_json_safe(row), ensure_ascii=False, allow_nan=False)
        for row in rows
    )
    _atomic_write_text(path, text + ("\n" if text else ""))


def _copy_if_distinct(source: Path, destination: Path) -> dict:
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


def _read_json(path: str | Path) -> dict:
    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise YJ3DBenchmarkError(f"无法读取 JSON: {source}") from exc
    _require(isinstance(value, dict), f"JSON 根节点必须为对象: {source}")
    return value


def _beijing_minute_series(values: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(values, errors="coerce")
    if getattr(parsed.dt, "tz", None) is not None:
        parsed = parsed.dt.tz_convert(TIMEZONE).dt.tz_localize(None)
    return parsed


def _bcr_beijing_times(frame: pd.DataFrame) -> pd.Series:
    _require(
        {"minute_utc", "minute_beijing"} <= set(frame.columns),
        "BCR 文件必须同时含 minute_utc 与 minute_beijing",
    )
    utc = pd.to_datetime(frame["minute_utc"], errors="coerce", utc=True)
    from_utc = utc.dt.tz_convert(TIMEZONE).dt.tz_localize(None)
    provided = _beijing_minute_series(frame["minute_beijing"])
    if provided.isna().any():
        raise YJ3DBenchmarkError("BCR minute_beijing 含无法解析的时间")
    mismatch = (from_utc != provided) & from_utc.notna()
    if mismatch.any():
        sample = frame.loc[mismatch, ["minute_utc", "minute_beijing"]].head(3)
        raise YJ3DBenchmarkError(
            "BCR UTC→北京时间校验失败: "
            + sample.to_json(orient="records", force_ascii=False))
    if from_utc.isna().any():
        raise YJ3DBenchmarkError("BCR minute_utc 含无法解析的时间")
    return from_utc


def _git_commit(repo_root: Path) -> str | None:
    try:
        value = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return value or None


def _git_dirty(repo_root: Path) -> bool | None:
    try:
        value = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(value.strip())


def _profile_paths(profile_root: Path) -> dict:
    contract_path = profile_root / "config" / "stage2_profile.json"
    contract = _read_json(contract_path)
    primary = contract.get("primary", {})
    paths = {
        "stage2_profile": contract_path,
        "power": profile_root / "data_power_minute.csv",
        "bcr": profile_root / "bcr_output_minute.csv",
        "units": profile_root / primary.get(
            "unit_data_path",
            "power_model/physical_unit_power_minute.csv",
        ),
        "physical_models": profile_root / primary.get(
            "unit_model_path",
            "power_model/physical_unit_holdout_models.json",
        ),
        "branch_models": profile_root / primary.get(
            "branch_unit_model_path",
            "power_model/unit_task_holdout_models.json",
        ),
        "physical_components": profile_root / primary.get(
            "physical_config_path",
            "power_model/physical_unit_components.json",
        ),
        "v_soc_curve": profile_root / "power_model" / "v_soc_curve.json",
        "design": profile_root / "power_model" / "design_params.json",
        "solar_model": (
            profile_root / "power_model" / "solar_power_model.json"),
        "solar_model_late": (
            profile_root / "power_model"
            / "solar_power_model_load_aware_holdout.json"),
        "validation_split": (
            profile_root / "power_model" / "validation_split.json"),
        "telemetry_params": (
            profile_root / "config" / "telemetry_params.json"),
        "assessment_params": (
            profile_root / "config" / "assessment_params.json"),
    }
    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        raise YJ3DBenchmarkError(
            "YJ-3D benchmark 输入缺失: " + ", ".join(sorted(missing)))
    return {
        "contract": contract,
        "primary": primary,
        "paths": paths,
    }


def load_yj3d_profile(profile_dir: str | Path) -> dict:
    """Load and validate all YJ-3D benchmark inputs."""
    profile_root = Path(profile_dir).resolve()
    loaded = _profile_paths(profile_root)
    paths = loaded["paths"]
    contract = loaded["contract"]
    _require(
        contract.get("satellite_id") == "YJ-3D",
        "PBE_Pro YJ 入口只接受 satellite_id=YJ-3D",
    )

    power = pd.read_csv(paths["power"])
    power["t"] = _beijing_minute_series(power["t"])
    power = _dedupe_exact(power, "YJ data_power_minute")[0]

    units = pd.read_csv(paths["units"])
    units["t"] = _beijing_minute_series(units["t"])
    units = _dedupe_exact(units, "YJ physical_unit_power_minute")[0]

    bcr = pd.read_csv(paths["bcr"])
    bcr["t"] = _bcr_beijing_times(bcr)
    bcr = _dedupe_exact(bcr, "YJ bcr_output_minute")[0]

    split = _read_json(paths["validation_split"])
    _require(split.get("satellite_id") == "YJ-3D",
             "validation_split.satellite_id 必须为 YJ-3D")
    cutoff = _bj_naive(split["cutoff"])
    allowed_dates = set(split["dates"])
    test_end = pd.Timestamp(split["test_end_inclusive"])
    test_times = units.loc[
        units["t"].dt.strftime("%Y-%m-%d").isin(allowed_dates)
        & (units["t"] >= cutoff)
        & (units["t"] <= test_end),
        "t",
    ]
    _require(
        len(test_times) == int(split["test_rows"]),
        f"YJ 留出分钟数不一致: {len(test_times)} != {split['test_rows']}",
    )
    _require(
        test_times.dt.date.nunique() == int(split["test_dates"]),
        "YJ 留出日期数不一致",
    )

    physical_models = _read_json(paths["physical_models"])
    branch_models = _read_json(paths["branch_models"])
    physical_components = _read_json(paths["physical_components"])
    for document, name in (
        (physical_models, "physical_unit_holdout_models"),
        (branch_models, "unit_task_holdout_models"),
    ):
        _require(document.get("satellite_id") == "YJ-3D",
                 f"{name}.satellite_id 必须为 YJ-3D")

    solar_model = _read_json(paths["solar_model"])
    late_solar_model = _read_json(paths["solar_model_late"])
    design = _read_json(paths["design"])
    curve = _read_json(paths["v_soc_curve"])
    telemetry = _read_json(paths["telemetry_params"])
    assessment = _read_json(paths["assessment_params"])
    _require(curve.get("satellite_id") == "YJ-3D",
             "V-SOC curve.satellite_id 必须为 YJ-3D")
    _require(
        abs(float(design["battery_capacity_Ah"])
            - float(curve["design"]["rated_capacity_Ah"])) <= 1e-9,
        "YJ design 与 V-SOC rated capacity 不一致",
    )

    unit_training_end = _bj_naive(
        physical_models["created_from"]["time_end"])
    solar_training_end = _bj_naive(
        solar_model["training"]["time_end"])
    _require(unit_training_end < cutoff,
             "YJ 物理单机模型训练结束不早于留出 cutoff")
    _require(solar_training_end < cutoff,
             "YJ 时序留出太阳模型训练结束不早于留出 cutoff")
    unit_excluded = set(
        physical_models.get("training_split", {}).get("excluded_dates", []))
    solar_excluded = set(
        solar_model.get("training_split", {}).get("excluded_dates", []))
    _require(allowed_dates <= unit_excluded,
             "YJ 留出日期未全部从物理单机训练中排除")
    _require(allowed_dates <= solar_excluded,
             "YJ 留出日期未全部从时序太阳模型训练中排除")
    late_training_end = _bj_naive(
        late_solar_model["training"]["time_end"])
    late_solar_status = {
        "path": str(paths["solar_model_late"]),
        "sha256": sha256_file(paths["solar_model_late"]),
        "training_end": late_training_end.isoformat(),
        "used_for_primary_planning": False,
        "reason": (
            "训练窗口延伸到 2026-10-27，覆盖留出测试期；会造成时间泄漏，"
            "因此仅纳入 hash 追踪，不参与 planning_replay"),
    }

    test_power = power.loc[
        power["t"].isin(test_times),
        ["t", "phase", "battery_voltage_mean", "battery_current_mean",
         "bus_voltage_mean", "bus_current_mean", "bus_measure_W_mean",
         "battery_signed_trial_W_mean"],
    ].copy()
    _require(
        test_power["t"].isin(test_times).all(),
        "YJ 留出功率表含物理单机表之外的时间",
    )
    power_times = pd.DatetimeIndex(test_power["t"])
    missing_power_times = pd.DatetimeIndex(test_times).difference(power_times)
    bcr_test_coverage = int(bcr["t"].isin(power_times).sum())
    phase_counts = {
        label: int(count)
        for label, count in pd.Series(
            [_phase_kind(value) for value in test_power["phase"]]
        ).value_counts().to_dict().items()
    }
    quality = contract.get("quality", {})
    telemetry_measurements = telemetry["measurements"]
    return {
        "profile_root": profile_root,
        "contract": contract,
        "primary": loaded["primary"],
        "paths": paths,
        "power": power,
        "units": units,
        "bcr": bcr,
        "split": split,
        "physical_models": physical_models,
        "branch_models": branch_models,
        "physical_components": physical_components,
        "solar_model": solar_model,
        "late_solar_model": late_solar_model,
        "late_solar_status": late_solar_status,
        "design": design,
        "curve": curve,
        "telemetry": telemetry,
        "assessment": assessment,
        "max_gap_seconds": float(
            quality.get(
                "max_gap_seconds",
                assessment.get("maximum_integration_gap_seconds", 90),
            )
        ),
        "frozen_min_samples": int(
            quality.get("frozen_sensor_min_samples", 10)),
        "soc_ranges": {
            "battery_current_mean":
                telemetry_measurements["battery_current"]["range"],
            "battery_voltage_mean":
                telemetry_measurements["battery_voltage"]["range"],
        },
        "load_ranges": {
            "bus_voltage_mean":
                telemetry_measurements["bus_voltage"]["range"],
            "bus_current_mean":
                telemetry_measurements["bus_current"]["range"],
        },
        "bcr_cap_W": float(solar_model["training"]["winsor_cap_W"]),
        "cutoff": cutoff,
        "test_end": test_end,
        "allowed_dates": allowed_dates,
        "test_times": test_times,
        "test_power": test_power,
        "test_phase_counts": phase_counts,
        "test_power_coverage": {
            "model_support_minutes": int(len(test_times)),
            "power_rows_available": int(len(test_power)),
            "missing_power_rows": int(len(missing_power_times)),
            "missing_power_by_date": {
                str(key): int(value)
                for key, value in missing_power_times.to_series()
                .dt.strftime("%Y-%m-%d").value_counts().sort_index()
                .to_dict().items()
            },
            "missing_policy": (
                "模型支持边界保留 26,138 分钟；缺失功率分钟不插值、"
                "不评分、也不进入候选窗口"),
        },
        "test_bcr_coverage": {
            "rows": bcr_test_coverage,
            "expected_rows": int(len(test_power)),
            "missing_rows": int(len(test_power) - bcr_test_coverage),
            "comparison_basis": "minutes_with_available_data_power_minute",
        },
    }


def resolve_operating_policy(
    profile: dict,
    policy_config: str | Path | dict,
) -> dict:
    """Resolve and validate the independent YJ-3D 40% policy."""
    if isinstance(policy_config, (str, Path)):
        source_path = Path(policy_config).resolve()
        policy = _read_json(source_path)
        source_sha = sha256_file(source_path)
    else:
        _require(isinstance(policy_config, dict), "policy 必须为路径或对象")
        policy = copy.deepcopy(policy_config)
        source_path = None
        source_sha = _sha_text(json.dumps(
            policy, ensure_ascii=False, sort_keys=True))
    required = {
        "policy_id", "benchmark_id", "benchmark_version", "display_name",
        "output_slug", "satellite_id", "soc_floor",
    }
    missing = required - set(policy)
    _require(not missing, f"YJ policy 缺少字段: {sorted(missing)}")
    _require(policy["satellite_id"] == "YJ-3D",
             "YJ policy.satellite_id 必须为 YJ-3D")
    capacity = float(profile["design"]["battery_capacity_Ah"])
    nominal_v = float(profile["design"]["bus_nominal_V"])
    _require(
        abs(float(policy.get("rated_capacity_Ah", capacity)) - capacity)
        <= 1e-9,
        "policy 额定容量与 YJ profile 不一致",
    )
    _require(
        abs(float(policy.get("nominal_voltage_V", nominal_v)) - nominal_v)
        <= 1e-9,
        "policy 标称电压与 YJ profile 不一致",
    )
    floor = float(policy["soc_floor"])
    _require(0 <= floor < 1, "policy.soc_floor 必须在 [0,1)")
    floor_energy = floor * capacity * nominal_v / 1000.0
    if "floor_energy_kWh" in policy:
        _require(
            abs(float(policy["floor_energy_kWh"]) - floor_energy) <= 1e-9,
            "policy.floor_energy_kWh 与容量×电压×floor 不一致",
        )
    policy.update({
        "soc_floor": floor,
        "rated_capacity_Ah": capacity,
        "nominal_voltage_V": nominal_v,
        "rated_energy_kWh": capacity * nominal_v / 1000.0,
        "floor_energy_kWh": floor_energy,
        "core_case_set": f"{policy['benchmark_id']}-core_nonoverlap",
        "stress_case_set": f"{policy['benchmark_id']}-sliding_stress",
        "source_path": str(source_path) if source_path else None,
        "source_sha256": source_sha,
    })
    return _json_safe(policy)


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


def _season(date: pd.Timestamp) -> str:
    month = int(date.month)
    if month in (12, 1, 2):
        return "DJF"
    if month in (3, 4, 5):
        return "MAM"
    if month in (6, 7, 8):
        return "JJA"
    return "SON"


def discover_holdout_segments(profile: dict) -> dict:
    """Discover the three long YJ-3D holdout segments."""
    test_times = pd.DatetimeIndex(profile["test_times"])
    test_power = profile["test_power"].copy()
    gap = test_times.to_series().diff().dt.total_seconds().fillna(60) > 60
    raw_segment = gap.cumsum().astype(int).to_numpy()
    support = pd.DataFrame({"t": test_times, "_segment": raw_segment})
    merged = support.merge(
        test_power, on="t", how="left", validate="one_to_one")
    segments = []
    for number, (_, group) in enumerate(
            merged.groupby("_segment", sort=True), start=1):
        group = group.sort_values("t")
        available = group.loc[group["phase"].notna()].copy()
        flags = [
            _phase_kind(value) for value in available["phase"].tolist()]
        segments.append({
            "segment_id": f"YJS{number:03d}",
            "start": group["t"].iloc[0],
            "end": group["t"].iloc[-1],
            "dates": sorted(
                group["t"].dt.strftime("%Y-%m-%d").unique().tolist()),
            "date": group["t"].iloc[0].strftime("%Y-%m-%d"),
            "model_support_samples": int(len(group)),
            "observed_samples": int(len(available)),
            "missing_power_samples": int(len(group) - len(available)),
            "max_horizon_minutes": int(len(group) - 1),
            "phase": _phase_label(flags),
            "phase_flags": flags,
            "phase_counts": {
                str(key): int(value)
                for key, value in pd.Series(flags).value_counts().to_dict(
                ).items()
            },
            "load_mean_W": float(
                available["bus_measure_W_mean"].mean()),
            "load_min_W": float(
                available["bus_measure_W_mean"].min()),
            "load_max_W": float(
                available["bus_measure_W_mean"].max()),
        })
    _require(len(segments) == 3,
             f"YJ 测试连续段应为 3，实际 {len(segments)}")
    lengths = [item["model_support_samples"] for item in segments]
    _require(lengths == [1446, 2715, 21977],
             f"YJ 连续段长度异常: {lengths}")
    load = pd.to_numeric(profile["test_power"]["bus_measure_W_mean"],
                         errors="coerce")
    p33 = float(load.quantile(1 / 3))
    p67 = float(load.quantile(2 / 3))
    dates = sorted(profile["allowed_dates"])
    date_counts = (
        profile["test_power"]["t"].dt.strftime("%Y-%m-%d")
        .value_counts().sort_index().to_dict())
    return {
        "segments": segments,
        "load_p33_W": p33,
        "load_p67_W": p67,
        "counts": {
            "valid_model_support_minutes": int(len(profile["test_times"])),
            "valid_power_minutes": int(len(profile["test_times"]))
            - profile["test_power_coverage"]["missing_power_rows"],
            "missing_power_minutes":
                profile["test_power_coverage"]["missing_power_rows"],
            "dates": len(dates),
            "segments": len(segments),
            "min_segment_samples": min(lengths),
            "max_segment_samples": max(lengths),
            "date_counts": {
                str(key): int(value) for key, value in date_counts.items()
            },
        },
        "source_phase_counts": profile["test_phase_counts"],
        "power_coverage": profile["test_power_coverage"],
        "bcr_coverage": profile["test_bcr_coverage"],
    }


def _support_segments(profile: dict) -> list[dict]:
    cached = profile.get("_support_segments")
    if cached is None:
        cached = discover_holdout_segments(profile)["segments"]
        profile["_support_segments"] = cached
    return cached


def _segment_for_window(
    profile: dict,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> str:
    for item in _support_segments(profile):
        if item["start"] <= start and item["end"] >= end:
            return item["segment_id"]
    raise YJ3DBenchmarkError(
        f"窗口未落入单一支持段: {start}–{end}")


def _curve_arrays(profile: dict) -> tuple[np.ndarray, np.ndarray]:
    points = sorted(profile["curve"]["points"], key=lambda item: item[0])
    voltage = np.asarray([float(item[0]) for item in points], dtype=float)
    soc = np.asarray([float(item[1]) for item in points], dtype=float)
    _require(len(voltage) >= 2, "V-SOC 曲线至少需要两个点")
    return voltage, soc


def voltage_to_soc(profile: dict, voltage: float) -> dict:
    curve_v, curve_soc = _curve_arrays(profile)
    value = float(voltage)
    soc = float(np.interp(value, curve_v, curve_soc))
    return {
        "soc": min(1.0, max(0.0, soc)),
        "lower_boundary": bool(value < curve_v[0]),
        "upper_boundary": bool(value > curve_v[-1]),
        "curve_min_V": float(curve_v[0]),
        "curve_max_V": float(curve_v[-1]),
    }


def _available_values(
    soc: float | None,
    *,
    capacity_Ah: float,
    nominal_V: float,
    soc_floor: float,
) -> dict:
    if soc is None or not math.isfinite(float(soc)):
        return {
            "remaining_Ah": None,
            "remaining_energy_nominal_kWh": None,
            "available_energy_kWh": None,
            "available_energy_Wh": None,
            "available_Ah": None,
        }
    value = float(soc)
    available_fraction = max(0.0, value - float(soc_floor))
    remaining_energy = value * capacity_Ah * nominal_V / 1000.0
    return {
        "remaining_Ah": value * capacity_Ah,
        "remaining_energy_nominal_kWh": remaining_energy,
        "available_energy_kWh":
            available_fraction * capacity_Ah * nominal_V / 1000.0,
        "available_energy_Wh":
            available_fraction * capacity_Ah * nominal_V,
        "available_Ah": available_fraction * capacity_Ah,
    }


def _window_slice(
    frame: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    name: str,
) -> pd.DataFrame:
    expected = pd.date_range(start, end, freq="min")
    selected = frame.loc[
        (frame["t"] >= start) & (frame["t"] <= end)
    ].sort_values("t").reset_index(drop=True)
    if not pd.DatetimeIndex(selected["t"]).equals(expected):
        missing = expected.difference(pd.DatetimeIndex(selected["t"]))
        extra = pd.DatetimeIndex(selected["t"]).difference(expected)
        raise YJ3DBenchmarkError(
            f"{name} 窗口不是完整分钟序列; missing={len(missing)}, "
            f"extra={len(extra)}")
    return selected


def _phase_boundary_segments(profile: dict, start: pd.Timestamp,
                             end: pd.Timestamp) -> tuple[list[dict], list[dict]]:
    rows = _window_slice(profile["power"], start, end, "power")
    interval_rows = rows.loc[rows["t"] < end].copy()
    actual = _combine_phase_segments(interval_rows)
    planning = []
    for item in actual:
        phase = item["phase"]
        if phase not in {"sun", "eclipse"}:
            phase = "eclipse"
        planning.append({
            "start": item["start"],
            "end": item["end"],
            "phase": phase,
            "source_phase": item["phase"],
        })
    return actual, planning


def _task_transition_count(plan: dict) -> int:
    return sum(
        max(0, len(runs) - 1)
        for runs in plan.values()
        if isinstance(runs, list)
    )


def _transition_count_from_states(
    unit_window: pd.DataFrame,
    models: dict,
) -> int:
    count = 0
    for unit_id, model in models.items():
        threshold = model.get("active_threshold_W")
        column = f"P_{unit_id}_W"
        if threshold is None or column not in unit_window:
            continue
        values = pd.to_numeric(unit_window[column], errors="coerce")
        # 审计 4.14：与 yj3d_power_forecast.historical_task_state_features
        # 统一为 >=（阈值边界算 active）；缺测分钟按 unknown 排除，
        # 不再 fillna(0) 当 idle 制造虚假跳变。
        states = values.dropna() >= float(threshold)
        count += int(states.astype(int).diff().fillna(0).ne(0).sum())
    return count


def _candidate_quality(profile: dict, start: pd.Timestamp,
                       end: pd.Timestamp) -> dict | None:
    try:
        power = _window_slice(profile["power"], start, end, "power")
        units = _window_slice(profile["units"], start, end, "units")
        bcr = _window_slice(profile["bcr"], start, end, "bcr")
    except YJ3DBenchmarkError:
        return None
    if not (
        pd.DatetimeIndex(power["t"]).equals(pd.DatetimeIndex(units["t"]))
        and len(bcr) == len(power)
    ):
        return None
    for column, bounds in (
        ("battery_current_mean",
         profile["soc_ranges"]["battery_current_mean"]),
        ("battery_voltage_mean",
         profile["soc_ranges"]["battery_voltage_mean"]),
        ("bus_voltage_mean",
         profile["load_ranges"]["bus_voltage_mean"]),
        ("bus_current_mean",
         profile["load_ranges"]["bus_current_mean"]),
    ):
        values = pd.to_numeric(power[column], errors="coerce")
        if values.isna().any():
            return None
        if not values.between(float(bounds[0]), float(bounds[1]),
                              inclusive="both").all():
            return None
    if pd.to_numeric(
            power["bus_measure_W_mean"], errors="coerce").isna().any():
        return None
    initial = voltage_to_soc(
        profile, float(power.iloc[0]["battery_voltage_mean"]))
    phases = [
        _phase_kind(value)
        for value in power.loc[power["t"] < end, "phase"].tolist()
    ]
    return {
        "phase": _phase_label(phases),
        "phase_flags": phases,
        "load_mean_W": float(power["bus_measure_W_mean"].mean()),
        "transition_count": _transition_count_from_states(
            units, profile["physical_models"]["models"]),
        "initial_soc": float(initial["soc"]),
        "initial_v_soc_upper_boundary": bool(initial["upper_boundary"]),
        "initial_v_soc_lower_boundary": bool(initial["lower_boundary"]),
    }


def _date_runs(profile: dict, date: str) -> list[dict]:
    day_start = pd.Timestamp(date)
    day_end = day_start + pd.Timedelta(days=1) - pd.Timedelta(minutes=1)
    rows = profile["test_power"].loc[
        (profile["test_power"]["t"] >= day_start)
        & (profile["test_power"]["t"] <= day_end),
        ["t"],
    ].sort_values("t").reset_index(drop=True)
    if rows.empty:
        return []
    gap = rows["t"].diff().dt.total_seconds().fillna(60) > 60
    rows["_run"] = gap.cumsum().astype(int)
    return [
        {
            "start": group["t"].iloc[0],
            "end": group["t"].iloc[-1],
            "samples": int(len(group)),
        }
        for _, group in rows.groupby("_run", sort=True)
    ]


def candidate_windows(
    profile: dict,
    date: str,
    horizon: int,
    *,
    step_minutes: int = CORE_GRID_MINUTES,
) -> list[dict]:
    candidates = []
    for run in _date_runs(profile, date):
        max_start = run["end"] - pd.Timedelta(minutes=horizon)
        if max_start < run["start"]:
            continue
        starts = list(pd.date_range(
            run["start"], max_start, freq=f"{step_minutes}min"))
        if not starts or starts[-1] != max_start:
            starts.append(max_start)
        for start in sorted(set(starts)):
            end = start + pd.Timedelta(minutes=horizon)
            quality = _candidate_quality(profile, start, end)
            if quality is None:
                continue
            candidates.append({
                "date": date,
                "segment_id": _segment_for_window(profile, start, end),
                "start": start,
                "end": end,
                "horizon_minutes": horizon,
                **quality,
            })
    return candidates


def _score_core_candidate(
    candidate: dict,
    *,
    load_target: str,
    task_target: str,
    p33: float,
    p67: float,
) -> tuple:
    load_label = _load_stratum(
        candidate["load_mean_W"], p33, p67)
    task_label = _task_stratum(candidate["transition_count"])
    load_penalty = 0 if load_label == load_target else 1
    task_penalty = 0 if task_label == task_target else 1
    return (
        load_penalty,
        task_penalty,
        -candidate["transition_count"],
        candidate["start"],
    )


def _select_core_windows(profile: dict, discovered: dict) -> list[dict]:
    dates = sorted(profile["allowed_dates"])
    cache: dict[tuple[str, int], list[dict]] = {}
    selected = []
    load_targets = ("low", "medium", "high")
    task_targets = ("quiet", "single_transition", "multi_transition")
    for index, date in enumerate(dates):
        assigned = CORE_HORIZONS[index % len(CORE_HORIZONS)]
        choices = []
        for horizon in (assigned, *(
                value for value in CORE_HORIZONS if value != assigned)):
            key = (date, horizon)
            if key not in cache:
                cache[key] = candidate_windows(profile, date, horizon)
            choices.extend(cache[key])
            if cache[key]:
                break
        if not choices:
            raise YJ3DBenchmarkError(f"{date} 无可用的核心窗口")
        # 审计 3.8：负载/任务目标改用与 horizon 独立的周期，避免
        # horizon10↔low↔quiet、30↔medium↔single、45↔high↔multi 结构锁相；
        # horizon 仍按 index%3 分配以覆盖 10/30/45（见下方 _require）。
        # 注意：这会改变案例选择（基准修复，属预期），新 run 需新 run_id。
        chosen = min(
            choices,
            key=lambda item: _score_core_candidate(
                item,
                load_target=load_targets[
                    (index // 3 + index % 3) % len(load_targets)],
                task_target=task_targets[
                    (2 * (index // 3) + index % 3) % len(task_targets)],
                p33=discovered["load_p33_W"],
                p67=discovered["load_p67_W"],
            ),
        )
        selected.append(chosen)
    _require(
        len({item["date"] for item in selected}) == 19,
        "YJ core 未覆盖全部 19 个留出日期",
    )
    for left, right in zip(
            sorted(selected, key=lambda item: item["start"]),
            sorted(selected, key=lambda item: item["start"])[1:]):
        _require(left["end"] < right["start"],
                 f"YJ core 窗口重叠: {left['date']} / {right['date']}")
    counts = pd.Series(
        [item["horizon_minutes"] for item in selected]
    ).value_counts().to_dict()
    _require(set(counts) == set(CORE_HORIZONS),
             f"YJ core horizon 未覆盖 10/30/45: {counts}")
    return selected


def _stress_rank(date: str, horizon: int, start: pd.Timestamp) -> str:
    return hashlib.sha256(
        f"{STRESS_SEED}|{date}|{horizon}|{start.isoformat()}".encode("utf-8")
    ).hexdigest()


def _select_stress_windows(profile: dict) -> list[dict]:
    selected = []
    for date in sorted(profile["allowed_dates"]):
        for horizon in STRESS_HORIZONS:
            choices = candidate_windows(profile, date, horizon)
            if not choices:
                raise YJ3DBenchmarkError(
                    f"{date} H{horizon} 无可用 stress 窗口")
            chosen = min(
                choices,
                key=lambda item: _stress_rank(
                    date, horizon, item["start"]),
            )
            selected.append(chosen)
    return selected


def _case_id(split: str, candidate: dict) -> str:
    compact = candidate["start"].strftime("%Y%m%dT%H%M")
    if split == "core_nonoverlap":
        prefix = "CORE"
    elif split == "sliding_stress":
        prefix = "STRESS"
    else:
        prefix = "LEGACY"
    return (
        f"{prefix}-YJD{compact}-H{candidate['horizon_minutes']:02d}")


def _observed_solar_power(phase: Any, raw_W: float,
                          cap_W: float) -> tuple[float, float]:
    raw = float(raw_W)
    _require(math.isfinite(raw), "BCR 原始功率必须为有限数")
    bounded = min(max(raw, 0.0), float(cap_W))
    if _phase_kind(phase) == "eclipse":
        bounded = 0.0
    return bounded, raw


def _build_case(
    profile: dict,
    policy: dict,
    candidate: dict,
    *,
    split: str,
    case_id: str,
    legacy_case_id: str | None = None,
    provided_tasks: list[dict] | None = None,
    provided_plan: dict | None = None,
) -> dict:
    start = pd.Timestamp(candidate["start"])
    end = pd.Timestamp(candidate["end"])
    power_window = _window_slice(profile["power"], start, end, "power")
    unit_window = _window_slice(profile["units"], start, end, "units")
    bcr_window = _window_slice(profile["bcr"], start, end, "bcr")
    _require(
        pd.DatetimeIndex(power_window["t"]).equals(
            pd.DatetimeIndex(unit_window["t"])),
        f"{case_id} power/unit 时间轴不一致",
    )
    available, unavailable = _task_models_available(
        unit_window, profile["physical_models"]["models"])
    if provided_tasks is None or provided_plan is None:
        tasks, task_plan = _extract_historical_tasks(
            unit_window.set_index("t", drop=False),
            available,
            end,
        )
    else:
        tasks = copy.deepcopy(provided_tasks)
        task_plan = copy.deepcopy(provided_plan)
    actual_segments, planning_segments = _phase_boundary_segments(
        profile, start, end)
    phase_flags = [
        _phase_kind(value)
        for value in power_window.loc[power_window["t"] < end, "phase"]
    ]
    phase = _phase_label(phase_flags)
    transition_count = _task_transition_count(task_plan)
    load_mean = float(power_window["bus_measure_W_mean"].mean())
    task_units = sorted(task_plan)
    start_row = power_window.iloc[0]
    current_unit_power = {}
    for unit_id in task_units:
        column = f"P_{unit_id}_W"
        value = unit_window.iloc[0].get(column)
        if pd.isna(value):
            raise YJ3DBenchmarkError(
                f"{case_id} 起点任务单机功率缺失: {unit_id}")
        current_unit_power[unit_id] = float(value)
    background = float(start_row["bus_measure_W_mean"]) - sum(
        current_unit_power.values())
    if background < -1e-9:
        raise YJ3DBenchmarkError(
            f"{case_id} 起点总负载小于任务单机功率和")

    initial_vsoc = voltage_to_soc(
        profile, float(power_window.iloc[0]["battery_voltage_mean"]))
    soc_label = integrate_checked_soc(
        power_window.reset_index(drop=True),
        initial_soc=initial_vsoc["soc"],
        capacity_Ah=float(profile["design"]["battery_capacity_Ah"]),
        ranges=profile["soc_ranges"],
        max_gap_seconds=profile["max_gap_seconds"],
        frozen_min_samples=profile["frozen_min_samples"],
    )
    if soc_label["qc_status"] != "pass":
        raise YJ3DBenchmarkError(
            f"{case_id} SOC 标签 QC 未通过: "
            f"{soc_label['quality']['reason_counts']}")
    soc_series = soc_label["series"].copy()
    terminal_soc = float(soc_label["target_soc_pct_valid_intervals_only"])
    minimum_soc = float(soc_series["soc_valid_intervals_pct"].min())
    saturated_count = int(
        (soc_series["soc_valid_intervals_pct"] >= 99.9999).sum())
    charging = pd.to_numeric(
        power_window["battery_current_mean"], errors="coerce") < 0
    saturated_charge_count = int(
        (charging & (soc_series["soc_valid_intervals_pct"] >= 99.9999)).sum())
    endpoint_voltage = float(power_window.iloc[-1]["battery_voltage_mean"])
    endpoint_mapping = voltage_to_soc(profile, endpoint_voltage)
    endpoint_vsoc_pct = endpoint_mapping["soc"] * 100.0
    endpoint_delta_pp = terminal_soc - endpoint_vsoc_pct
    endpoint_boundary = bool(
        endpoint_mapping["lower_boundary"]
        or endpoint_mapping["upper_boundary"])

    observed_curves = pd.DataFrame({
        "t": power_window["t"],
        "phase_raw": power_window["phase"],
        "phase_kind": [_phase_kind(value) for value in power_window["phase"]],
        "soc_pct": soc_series["soc_valid_intervals_pct"],
        "soc_raw_pct": soc_series["soc_raw_pct"],
        "battery_voltage_V": power_window["battery_voltage_mean"],
        "battery_current_A": power_window["battery_current_mean"],
        "bcr_out_W_raw": bcr_window["bcr_out_W"],
        "bcr_out_W_capped": [
            _observed_solar_power(phase_value, value, profile["bcr_cap_W"])[0]
            for phase_value, value in zip(
                power_window["phase"], bcr_window["bcr_out_W"])
        ],
        "load_W": power_window["bus_measure_W_mean"],
        "battery_signed_terminal_W": power_window[
            "battery_signed_trial_W_mean"],
    })

    capacity = float(profile["design"]["battery_capacity_Ah"])
    nominal_v = float(profile["design"]["bus_nominal_V"])
    floor = float(policy["soc_floor"])
    terminal_values = _available_values(
        terminal_soc / 100.0,
        capacity_Ah=capacity,
        nominal_V=nominal_v,
        soc_floor=floor,
    )
    minimum_values = _available_values(
        minimum_soc / 100.0,
        capacity_Ah=capacity,
        nominal_V=nominal_v,
        soc_floor=floor,
    )
    request_actual = {
        "time": _bj_timestamp(start).isoformat(),
        "prediction": {
            "end": _bj_timestamp(end).isoformat(),
            "step_seconds": 60,
            "phase_segments": [{
                "start": _bj_timestamp(item["start"]).isoformat(),
                "end": _bj_timestamp(item["end"]).isoformat(),
                "phase": item["phase"],
            } for item in actual_segments],
            "tasks": tasks,
        },
    }
    current_state = {
        "time": _bj_timestamp(start).isoformat(),
        "battery_voltage_V": float(start_row["battery_voltage_mean"]),
        "battery_soc_initial_v_soc": initial_vsoc["soc"],
        "bus_voltage_V": float(start_row["bus_voltage_mean"]),
        "total_load_W": float(start_row["bus_measure_W_mean"]),
        "task_unit_power_W": current_unit_power,
        "background_load_W": max(0.0, background),
        "phase_raw": str(start_row["phase"]),
        "phase_kind": _phase_kind(start_row["phase"]),
        "v_soc_boundary": initial_vsoc,
        "provenance": {
            "source": "YJ data_power_minute + physical_unit_power_minute",
            "task_origin": TASK_ORIGIN,
        },
    }
    metadata = {
        "benchmark": f"{BENCHMARK_NAME} v{BENCHMARK_VERSION}",
        "split": split,
        "case_id": case_id,
        "satellite_id": "YJ-3D",
        "date": start.strftime("%Y-%m-%d"),
        "season": _season(start),
        "month": start.strftime("%Y-%m"),
        "segment_id": candidate["segment_id"],
        "window_start": _bj_timestamp(start).isoformat(),
        "window_end": _bj_timestamp(end).isoformat(),
        "horizon_minutes": int(candidate["horizon_minutes"]),
        "phase": phase,
        "phase_flags": phase_flags,
        "phase_segments_actual": [{
            "start": _bj_timestamp(item["start"]).isoformat(),
            "end": _bj_timestamp(item["end"]).isoformat(),
            "phase": item["phase"],
        } for item in actual_segments],
        "phase_segments_planning": [{
            "start": _bj_timestamp(item["start"]).isoformat(),
            "end": _bj_timestamp(item["end"]).isoformat(),
            "phase": item["phase"],
            "source_phase": item["source_phase"],
        } for item in planning_segments],
        "unknown_phase_policy": (
            "forcing 保留实际 BCR；planning 将 mixed/unknown 保守映射为"
            " eclipse/零太阳，仅用于模型支持"),
        "load_mean_W": load_mean,
        "load_min_W": float(power_window["bus_measure_W_mean"].min()),
        "load_max_W": float(power_window["bus_measure_W_mean"].max()),
        "load_stratum": _load_stratum(
            load_mean,
            candidate.get("load_p33_W", candidate.get("load_mean_W", 0.0)),
            candidate.get("load_p67_W", candidate.get("load_mean_W", 0.0)),
        ),
        "task_transition_count": transition_count,
        "task_count": len(tasks),
        "task_stratum": _task_stratum(transition_count),
        "task_units": task_units,
        "task_units_unavailable_at_start": unavailable,
        "task_origin": TASK_ORIGIN,
        "overlapping": split == "sliding_stress",
        "is_independent_sample": split == "core_nonoverlap",
        "window_index_in_segment": None,
        "window_count_in_segment": None,
        "legacy_case_id": legacy_case_id,
        "soc_reference": (
            "YJ-3D initial_V_SOC_anchor_plus_TMEA006_current_integration"),
        "solar_reference": (
            "YJ-3D eight-channel BCR output sum; training winsor cap"),
        "load_reference": "YJ bus_measure_W_mean",
        "label_qc_status": "pass",
        "observed_soc_saturated_state_count": saturated_count,
        "observed_soc_saturated_charging_count": saturated_charge_count,
        "initial_v_soc_boundary": {
            "lower_boundary": initial_vsoc["lower_boundary"],
            "upper_boundary": initial_vsoc["upper_boundary"],
        },
        "endpoint_v_soc_pct": endpoint_vsoc_pct,
        "endpoint_integrated_soc_pct": terminal_soc,
        "endpoint_delta_pp": endpoint_delta_pp,
        "endpoint_v_soc_boundary": endpoint_boundary,
        "charge_hysteresis_modelled": False,
        "temperature_effect_modelled": False,
        "rate_effect_modelled": False,
        "aging_effect_modelled": False,
    }
    if split == "sliding_stress":
        metadata["stress_selection"] = (
            "fixed seed SHA-256 rank, one window per date × horizon, "
            "30-minute candidate grid")
        metadata["stress_seed"] = STRESS_SEED
        metadata["overlap_group"] = (
            f"{start.strftime('%Y-%m-%d')}:stress_date_horizon")
    label = {
        "case_id": case_id,
        "split": split,
        "window": {
            "start": _bj_timestamp(start).isoformat(),
            "end": _bj_timestamp(end).isoformat(),
        },
        "observed": {
            "terminal_soc_pct": terminal_soc,
            "minimum_soc_pct": minimum_soc,
            "remaining_Ah": terminal_values["remaining_Ah"],
            "remaining_energy_nominal_kWh":
                terminal_values["remaining_energy_nominal_kWh"],
            "available_to_floor_Ah": terminal_values["available_Ah"],
            "available_to_floor_nominal_kWh":
                terminal_values["available_energy_kWh"],
            "minimum_available_to_floor_Ah":
                minimum_values["available_Ah"],
            "minimum_available_to_floor_nominal_kWh":
                minimum_values["available_energy_kWh"],
            "endpoint_v_soc_pct": endpoint_vsoc_pct,
            "soc_saturated_state_count": saturated_count,
            "soc_saturated_charging_count": saturated_charge_count,
        },
        "policy": {
            "policy_id": policy["policy_id"],
            "soc_floor": floor,
            "floor_energy_kWh": policy["floor_energy_kWh"],
        },
        "label_quality": {
            "status": "pass",
            "conditional": True,
            "warnings": [
                "V-SOC 表仅代表 7.84 A 放电曲线附近的条件映射",
                "充电滞回、温度、倍率与老化未建模",
                "SOC 是条件历史标签，不是独立飞行级绝对 SOC 真值",
            ],
        },
    }
    return {
        "split": split,
        "case_id": case_id,
        "segment_id": candidate["segment_id"],
        "start": start,
        "end": end,
        "horizon_minutes": int(candidate["horizon_minutes"]),
        "request": request_actual,
        "current_state": current_state,
        "actual_phase_segments": actual_segments,
        "planning_phase_segments": planning_segments,
        "task_plan": {
            "task_origin": TASK_ORIGIN,
            "unit_plan": task_plan,
            "tasks": tasks,
        },
        "label": label,
        "metadata": metadata,
        "observed_curves": observed_curves,
        "unit_ids": task_units,
        "power_context": power_window,
        "unit_context": unit_window,
        "bcr_context": bcr_window,
    }


def _load_legacy_cases(
    profile: dict,
    policy: dict,
    discovered: dict | None = None,
) -> list[dict]:
    if discovered is None:
        discovered = discover_holdout_segments(profile)
    cases = []
    for index in range(1, 7):
        case_id = f"W{index:02d}"
        case_dir = (
            profile["profile_root"] / "stage2_testset" / "cases" / case_id)
        if not case_dir.is_dir():
            raise YJ3DBenchmarkError(f"YJ legacy 案例不存在: {case_dir}")
        request = _read_json(case_dir / "input.json")
        plan_document = _read_json(case_dir / "task_plan.json")
        start = _bj_naive(request["time"])
        end = _bj_naive(request["prediction"]["end"])
        tasks = plan_document.get("tasks", [])
        plan = plan_document.get("unit_plan", {})
        candidate = {
            "date": start.strftime("%Y-%m-%d"),
            "segment_id": _segment_for_window(profile, start, end),
            "start": start,
            "end": end,
            "horizon_minutes": int(
                (end - start).total_seconds() / 60),
            # 审计 4.15：legacy 与 core/stress 一致注入 discovered 真实
            # 分位数；此前恒 0.0 使 _load_stratum 对任意正负载判 high。
            "load_p33_W": float(discovered["load_p33_W"]),
            "load_p67_W": float(discovered["load_p67_W"]),
        }
        cases.append(_build_case(
            profile,
            policy,
            candidate,
            split="legacy_reference",
            case_id=f"LEGACY-{case_id}",
            legacy_case_id=case_id,
            provided_tasks=tasks,
            provided_plan=plan,
        ))
    return cases


def build_benchmark_cases(
    profile: dict,
    policy: dict,
    *,
    include_stress: bool = True,
    limit_core: int | None = None,
    limit_stress: int | None = None,
) -> tuple[list[dict], list[dict], list[dict], dict]:
    discovered = discover_holdout_segments(profile)
    raw_core = _select_core_windows(profile, discovered)
    raw_stress = _select_stress_windows(profile) if include_stress else []
    if limit_core is not None:
        raw_core = raw_core[:int(limit_core)]
    if limit_stress is not None:
        raw_stress = raw_stress[:int(limit_stress)]

    def build(raw: dict, split: str) -> dict:
        candidate = dict(raw)
        candidate["load_p33_W"] = discovered["load_p33_W"]
        candidate["load_p67_W"] = discovered["load_p67_W"]
        case_id = _case_id(split, candidate)
        return _build_case(
            profile,
            policy,
            candidate,
            split=split,
            case_id=case_id,
        )

    core = [build(item, "core_nonoverlap") for item in raw_core]
    stress = [build(item, "sliding_stress") for item in raw_stress]
    legacy = _load_legacy_cases(profile, policy, discovered)
    coverage = _coverage_from_cases(core, stress, legacy, discovered)
    return core, stress, legacy, {
        "discovered": discovered,
        "coverage": coverage,
    }


def _coverage_from_cases(
    core: list[dict],
    stress: list[dict],
    legacy: list[dict],
    discovered: dict,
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
                "case_ids": [],
            }
        return {
            "n_cases": len(cases),
            "dates": len({case["metadata"]["date"] for case in cases}),
            "segments": len({case["segment_id"] for case in cases}),
            "phases": {
                str(key): int(value)
                for key, value in pd.Series([
                    case["metadata"]["phase"] for case in cases
                ]).value_counts().sort_index().to_dict().items()
            },
            "horizons": {
                str(key): int(value)
                for key, value in pd.Series([
                    case["horizon_minutes"] for case in cases
                ]).value_counts().sort_index().to_dict().items()
            },
            "load": {
                str(key): int(value)
                for key, value in pd.Series([
                    case["metadata"]["load_stratum"] for case in cases
                ]).value_counts().sort_index().to_dict().items()
            },
            "task_change": {
                str(key): int(value)
                for key, value in pd.Series([
                    case["metadata"]["task_stratum"] for case in cases
                ]).value_counts().sort_index().to_dict().items()
            },
            "case_ids": sorted(case["case_id"] for case in cases),
        }

    core_summary = summarize(core)
    source_phase_counts = discovered["source_phase_counts"]
    return {
        "source_segments": discovered["counts"]["segments"],
        "source_dates": discovered["counts"]["dates"],
        "source_model_support_minutes":
            discovered["counts"]["valid_model_support_minutes"],
        "source_power_minutes":
            discovered["counts"]["valid_power_minutes"],
        "source_missing_power_minutes":
            discovered["counts"]["missing_power_minutes"],
        "source_phase_counts": source_phase_counts,
        "source_power_coverage": discovered["power_coverage"],
        "source_bcr_coverage": discovered["bcr_coverage"],
        "core_nonoverlap": core_summary,
        "sliding_stress": summarize(stress),
        "legacy_reference": summarize(legacy),
        "phase_coverage": {
            "eclipse_minutes_in_holdout": int(
                source_phase_counts.get("eclipse", 0)),
            "mixed_or_unknown_minutes_in_holdout": int(
                source_phase_counts.get("mixed", 0)),
            "valid_core_phase_counts": core_summary["phases"],
            "eclipse_core_coverage_status": (
                "unavailable_no_TMZS003_eclipse_minutes_in_2026-10-09_to_"
                "2026-10-27_holdout"),
            "mixed_core_coverage_status": (
                "unavailable_unknown_minutes_coincide_with_battery_and_bus_"
                "range violations_and_do_not_support_valid_SOC_labels"),
        },
        "independence_contract": {
            "core_nonoverlap": "one non-overlapping window per holdout date",
            "sliding_stress": (
                "deterministic date×horizon sample; temporally non-independent; "
                "no confidence interval"),
            "legacy_reference": (
                "W01-W06 separated from core and stress aggregates"),
        },
    }


class _YJForcingSolarProvider:
    """Use the retrospective BCR output as a forcing future profile."""

    source = "yj3d_actual_bcr_output_forcing"
    auto_phase = False
    load_following_charge_margin_W = None
    bus_transfer_efficiency = 1.0
    warnings = [
        "forcing_replay 使用实际 TMZS003 相位与八路 BCR 输出作为未来强制输入",
        "该模式隔离开任务/负载和电池簿记误差，不代表事前太阳预报",
    ]

    def __init__(self, records: list[dict], source_path: Path):
        self.records = records
        self.path = source_path
        self.model_file_sha256 = sha256_file(source_path)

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
        _require(bool(selected), "YJ forcing BCR 记录为空")
        _require(
            selected[0]["start"] == start
            and selected[-1]["end"] == end,
            "YJ forcing BCR 未覆盖完整预测窗口",
        )
        return [dict(item) for item in selected]


def _forcing_records(case: dict, profile: dict) -> list[dict]:
    power = case["power_context"].sort_values("t")
    bcr = case["bcr_context"].sort_values("t")
    _require(
        pd.DatetimeIndex(power["t"]).equals(pd.DatetimeIndex(bcr["t"])),
        f"{case['case_id']} BCR 与实际功率时间轴不一致",
    )
    interval = power.loc[power["t"] < case["end"]].copy()
    bcr_interval = bcr.loc[bcr["t"] < case["end"]].copy()
    records = []
    for row, bcr_row in zip(interval.itertuples(), bcr_interval.itertuples()):
        bounded, _ = _observed_solar_power(
            row.phase, float(bcr_row.bcr_out_W), profile["bcr_cap_W"])
        records.append({
            "start": _bj_timestamp(row.t),
            "end": _bj_timestamp(row.t + pd.Timedelta(minutes=1)),
            "power_W": bounded,
            "phase": _phase_kind(row.phase),
        })
    return records


def _prediction_input(case: dict, mode: str) -> dict:
    request = copy.deepcopy(case["request"])
    request["prediction"]["tasks"] = copy.deepcopy(
        case["task_plan"].get("tasks", []))
    if mode == "forcing_replay":
        segments = case["actual_phase_segments"]
        request["prediction"]["phase_segments"] = [{
            "start": _bj_timestamp(item["start"]).isoformat(),
            "end": _bj_timestamp(item["end"]).isoformat(),
            "phase": item["phase"],
        } for item in segments]
        phase_source = "actual_TMZS003_phase"
    elif mode == "planning_replay":
        segments = case["planning_phase_segments"]
        request["prediction"]["phase_segments"] = [{
            "start": _bj_timestamp(item["start"]).isoformat(),
            "end": _bj_timestamp(item["end"]).isoformat(),
            "phase": item["phase"],
        } for item in segments]
        phase_source = (
            "retrospective_frozen_phase_for_empirical_solar_model")
    else:
        raise YJ3DBenchmarkError(f"不支持的 YJ 回放模式: {mode}")
    return {
        "request": request,
        "phase_source": phase_source,
        "phase_independently_predicted": False,
    }


def _snapshot_provider(profile: dict) -> YJ3DHistoricalSnapshotProvider:
    cached = profile.get("_snapshot_provider")
    if cached is not None:
        return cached
    provider = YJ3DHistoricalSnapshotProvider(
        profile["power"].reset_index(drop=True),
        profile["units"].reset_index(drop=True),
        unit_models=profile["physical_models"],
    )
    profile["_snapshot_provider"] = provider
    return provider


def _policy_design(profile: dict, policy: dict) -> dict:
    design = copy.deepcopy(profile["design"])
    design["soc_floor"] = float(policy["soc_floor"])
    if "eta_charge" in policy:
        design["eta_charge"] = float(policy["eta_charge"])
    if "eta_discharge" in policy:
        design["eta_discharge"] = float(policy["eta_discharge"])
    return design


def _run_case_prediction(
    profile: dict,
    policy: dict,
    case: dict,
    mode: str,
) -> dict:
    request_info = _prediction_input(case, mode)
    request = request_info["request"]
    if mode == "forcing_replay":
        provider = _YJForcingSolarProvider(
            _forcing_records(case, profile),
            profile["paths"]["bcr"],
        )
    else:
        provider = PolynomialSolarPowerProvider(
            profile["solar_model"],
            model_path=profile["paths"]["solar_model"],
        )
    timeline, summary = forecast_from_plan(
        request,
        profile["physical_models"],
        _snapshot_provider(profile),
        v_soc_curve=profile["curve"],
        design_params=_policy_design(profile, policy),
        solar_provider=provider,
    )
    timeline["t_start_naive"] = timeline["t_start"].map(_bj_naive)
    timeline["t_end_naive"] = timeline["t_end"].map(_bj_naive)
    return {
        **request_info,
        "request": request,
        "timeline": timeline,
        "summary": summary,
        "solar_provider": provider,
    }


def _state_map(
    times: list[pd.Timestamp],
    values: list[float],
    label: str,
) -> dict[pd.Timestamp, float]:
    _require(len(times) == len(values), f"{label} 时间/数值长度不一致")
    result = {}
    for stamp, value in zip(times, values):
        normalized = _bj_naive(stamp)
        if normalized in result:
            raise YJ3DBenchmarkError(f"{label} 存在重复时间: {normalized}")
        result[normalized] = float(value)
    return result


def _predicted_state_map(run: dict) -> dict[pd.Timestamp, float]:
    summary = run["summary"]
    times = [_bj_naive(summary["window"]["start"])]
    values = [float(summary["initial_state"]["soc"])]
    times.extend(run["timeline"]["t_end_naive"].tolist())
    values.extend(run["timeline"]["soc_end"].astype(float).tolist())
    return _state_map(times, values, "YJ predicted SOC")


def _observed_state_map(case: dict) -> dict[pd.Timestamp, float]:
    curves = case["observed_curves"]
    return _state_map(
        curves["t"].tolist(),
        (pd.to_numeric(curves["soc_pct"], errors="coerce") / 100.0)
        .tolist(),
        f"{case['case_id']} observed SOC",
    )


def _safe_diff(predicted: float | None,
               observed: float | None) -> float | None:
    if predicted is None or observed is None:
        return None
    if not math.isfinite(float(predicted)) or not math.isfinite(
            float(observed)):
        return None
    return float(predicted) - float(observed)


def _unit_value(row: pd.Series | None, unit_id: str) -> float | None:
    if row is None:
        return None
    column = f"P_{unit_id}_W"
    if column not in row.index:
        return None
    value = pd.to_numeric(
        pd.Series([row[column]]), errors="coerce").iloc[0]
    return float(value) if pd.notna(value) else None


def _build_yj_series(
    profile: dict,
    policy: dict,
    case: dict,
    mode: str,
    run: dict,
) -> tuple[pd.DataFrame, dict]:
    start = case["start"]
    end = case["end"]
    capacity = float(profile["design"]["battery_capacity_Ah"])
    nominal_v = float(profile["design"]["bus_nominal_V"])
    floor = float(policy["soc_floor"])
    predicted_states = _predicted_state_map(run)
    observed_states = _observed_state_map(case)
    power = case["power_context"].set_index("t")
    bcr = case["bcr_context"].set_index("t")
    units = case["unit_context"].set_index("t")
    timeline = run["timeline"].set_index("t_start_naive")
    expected_states = pd.date_range(start, end, freq="min")
    expected_power = pd.date_range(start, end, freq="min", inclusive="left")
    rows = []
    dropped_state = 0
    dropped_power = 0

    for stamp in expected_states:
        predicted_soc = predicted_states.get(stamp)
        observed_soc = observed_states.get(stamp)
        if observed_soc is None:
            dropped_state += 1
        predicted_values = _available_values(
            predicted_soc,
            capacity_Ah=capacity,
            nominal_V=nominal_v,
            soc_floor=floor,
        )
        observed_values = _available_values(
            observed_soc,
            capacity_Ah=capacity,
            nominal_V=nominal_v,
            soc_floor=floor,
        )
        phase_observed = (
            _phase_kind(power.loc[stamp, "phase"])
            if stamp in power.index else None)
        rows.append({
            "case_id": case["case_id"],
            "mode": mode,
            "sample_kind": "initial" if stamp == start else "state_end",
            "t_start": stamp,
            "t_end": stamp,
            "predicted_soc": predicted_soc,
            "observed_soc": observed_soc,
            "signed_error_soc": _safe_diff(predicted_soc, observed_soc),
            "predicted_remaining_Ah": predicted_values["remaining_Ah"],
            "observed_remaining_Ah": observed_values["remaining_Ah"],
            "predicted_remaining_nominal_kWh":
                predicted_values["remaining_energy_nominal_kWh"],
            "observed_remaining_nominal_kWh":
                observed_values["remaining_energy_nominal_kWh"],
            "predicted_available_to_floor_Ah":
                predicted_values["available_Ah"],
            "observed_available_to_floor_Ah":
                observed_values["available_Ah"],
            "predicted_available_to_floor_nominal_kWh":
                predicted_values["available_energy_kWh"],
            "observed_available_to_floor_nominal_kWh":
                observed_values["available_energy_kWh"],
            "phase_observed": phase_observed,
            "phase_predicted": None,
            "state_alignment_valid": observed_soc is not None,
            "power_alignment_valid": None,
        })

    for stamp in expected_power:
        end_stamp = stamp + pd.Timedelta(minutes=1)
        predicted_soc = predicted_states.get(end_stamp)
        observed_soc = observed_states.get(end_stamp)
        predicted_values = _available_values(
            predicted_soc,
            capacity_Ah=capacity,
            nominal_V=nominal_v,
            soc_floor=floor,
        )
        observed_values = _available_values(
            observed_soc,
            capacity_Ah=capacity,
            nominal_V=nominal_v,
            soc_floor=floor,
        )
        row_power = power.loc[stamp] if stamp in power.index else None
        row_bcr = bcr.loc[stamp] if stamp in bcr.index else None
        row_units = units.loc[stamp] if stamp in units.index else None
        row_timeline = timeline.loc[stamp] if stamp in timeline.index else None
        power_valid = (
            row_power is not None and row_bcr is not None
            and row_units is not None and row_timeline is not None)
        if not power_valid:
            dropped_power += 1
        observed_phase = (
            _phase_kind(row_power["phase"])
            if row_power is not None else None)
        predicted_phase = (
            _phase_kind(row_timeline["phase"])
            if row_timeline is not None and "phase" in row_timeline.index
            else None)
        if row_power is not None and row_bcr is not None:
            observed_solar, observed_solar_raw = _observed_solar_power(
                row_power["phase"],
                float(row_bcr["bcr_out_W"]),
                profile["bcr_cap_W"],
            )
            observed_load = float(row_power["bus_measure_W_mean"])
            signed_battery = float(
                row_power["battery_signed_trial_W_mean"])
            observed_charge = max(-signed_battery, 0.0)
            observed_discharge = max(signed_battery, 0.0)
        else:
            observed_solar = None
            observed_solar_raw = None
            observed_load = None
            observed_charge = None
            observed_discharge = None
        if row_timeline is not None:
            predicted_solar = float(row_timeline["solar_power_W"])
            predicted_load = float(row_timeline["total_load_W"])
            predicted_charge = float(row_timeline["battery_charge_bus_W"])
            predicted_discharge = (
                float(row_timeline["battery_discharge_stored_W"])
                * float(run["summary"]["assumptions"]["eta_discharge"]))
        else:
            predicted_solar = None
            predicted_load = None
            predicted_charge = None
            predicted_discharge = None
        duration_s = 60.0
        observed_step_Wh = (
            observed_solar * duration_s / 3600.0
            if observed_solar is not None else None)
        predicted_step_Wh = (
            predicted_solar * duration_s / 3600.0
            if predicted_solar is not None else None)
        row = {
            "case_id": case["case_id"],
            "mode": mode,
            "sample_kind": "interval",
            "t_start": stamp,
            "t_end": end_stamp,
            "predicted_soc": predicted_soc,
            "observed_soc": observed_soc,
            "signed_error_soc": _safe_diff(predicted_soc, observed_soc),
            "predicted_remaining_Ah": predicted_values["remaining_Ah"],
            "observed_remaining_Ah": observed_values["remaining_Ah"],
            "predicted_remaining_nominal_kWh":
                predicted_values["remaining_energy_nominal_kWh"],
            "observed_remaining_nominal_kWh":
                observed_values["remaining_energy_nominal_kWh"],
            "predicted_available_to_floor_Ah":
                predicted_values["available_Ah"],
            "observed_available_to_floor_Ah":
                observed_values["available_Ah"],
            "predicted_available_to_floor_nominal_kWh":
                predicted_values["available_energy_kWh"],
            "observed_available_to_floor_nominal_kWh":
                observed_values["available_energy_kWh"],
            "predicted_battery_available_energy_kWh":
                predicted_values["available_energy_kWh"],
            "observed_battery_available_energy_kWh":
                observed_values["available_energy_kWh"],
            "predicted_battery_available_Ah":
                predicted_values["available_Ah"],
            "observed_battery_available_Ah":
                observed_values["available_Ah"],
            "phase_observed": observed_phase,
            "phase_predicted": predicted_phase,
            "phase_match": (
                None if observed_phase is None or predicted_phase is None
                else observed_phase == predicted_phase),
            "predicted_solar_power_W": predicted_solar,
            "observed_solar_power_W": observed_solar,
            "observed_bcr_power_raw_W": observed_solar_raw,
            "signed_error_solar_power_W": _safe_diff(
                predicted_solar, observed_solar),
            "solar_array_available_power_W": predicted_solar,
            "predicted_solar_array_available_power_W": predicted_solar,
            "observed_solar_array_available_power_W": observed_solar,
            "solar_array_available_energy_step_Wh": predicted_step_Wh,
            "predicted_solar_array_available_energy_step_Wh":
                predicted_step_Wh,
            "observed_solar_array_available_energy_step_Wh":
                observed_step_Wh,
            "duration_s": duration_s,
            "soc_floor": floor,
            "predicted_total_load_W": predicted_load,
            "observed_total_load_W": observed_load,
            "signed_error_total_load_W": _safe_diff(
                predicted_load, observed_load),
            "predicted_battery_charge_bus_W": predicted_charge,
            "observed_battery_charge_bus_W": observed_charge,
            "signed_error_battery_charge_bus_W": _safe_diff(
                predicted_charge, observed_charge),
            "predicted_battery_discharge_to_bus_W": predicted_discharge,
            "observed_battery_discharge_to_bus_W": observed_discharge,
            "signed_error_battery_discharge_to_bus_W": _safe_diff(
                predicted_discharge, observed_discharge),
            "state_alignment_valid": observed_soc is not None,
            "power_alignment_valid": power_valid,
        }
        predicted_unit_total = 0.0
        observed_unit_total = 0.0
        for unit_id in case["unit_ids"]:
            predicted_unit = (
                _unit_value(row_timeline, unit_id)
                if row_timeline is not None else None)
            observed_unit = _unit_value(row_units, unit_id)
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
            observed_unit_total if row_units is not None else None)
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
    return frame, {
        "expected_state_samples": len(expected_states),
        "expected_power_samples": len(expected_power),
        "dropped_state_samples": dropped_state,
        "dropped_power_samples": dropped_power,
        "interpolation_used": False,
        "backfill_used": False,
        "actual_soc_label": case["metadata"]["soc_reference"],
        "solar_label": case["metadata"]["solar_reference"],
    }


def _numeric(series: pd.Series) -> pd.Series:
    values = pd.to_numeric(series, errors="coerce")
    return values[np.isfinite(values)]


def _rmse(series: pd.Series) -> float | None:
    values = _numeric(series)
    if values.empty:
        return None
    return float(np.sqrt(np.mean(values.to_numpy(dtype=float) ** 2)))


def _mae(series: pd.Series) -> float | None:
    values = _numeric(series.abs())
    return float(values.mean()) if not values.empty else None


def _p95(series: pd.Series) -> float | None:
    values = _numeric(series.abs())
    return float(values.quantile(0.95)) if not values.empty else None


def _max_abs(series: pd.Series) -> float | None:
    values = _numeric(series.abs())
    return float(values.max()) if not values.empty else None


def _relative_error_abs(predicted: float | None,
                        observed: float | None) -> float | None:
    if predicted is None or observed is None:
        return None
    if not math.isfinite(predicted) or not math.isfinite(observed):
        return None
    if abs(observed) <= 1e-12:
        return None
    return abs(predicted - observed) / abs(observed) * 100.0


def calculate_yj_metrics(
    series: pd.DataFrame,
    case: dict,
    mode: str,
    audit: dict,
    *,
    nominal_energy_kWh: float,
) -> dict:
    state = series.loc[
        series["sample_kind"].isin(["initial", "state_end"])
    ].copy()
    state = state.loc[state["state_alignment_valid"].fillna(False)]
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
    terminal = state.iloc[-1] if not state.empty else None
    predicted_min = (
        float(pd.to_numeric(state["predicted_soc"]).min())
        if not state.empty else None)
    observed_min = (
        float(pd.to_numeric(state["observed_soc"]).min())
        if not state.empty else None)
    intervals = series.loc[series["sample_kind"] == "interval"].copy()
    intervals = intervals.loc[
        intervals["power_alignment_valid"].fillna(False)].copy()
    intervals["solar_error_W"] = (
        pd.to_numeric(intervals["predicted_solar_power_W"], errors="coerce")
        - pd.to_numeric(intervals["observed_solar_power_W"], errors="coerce"))
    intervals["load_error_W"] = (
        pd.to_numeric(intervals["predicted_total_load_W"], errors="coerce")
        - pd.to_numeric(intervals["observed_total_load_W"], errors="coerce"))
    intervals["charge_error_W"] = (
        pd.to_numeric(
            intervals["predicted_battery_charge_bus_W"], errors="coerce")
        - pd.to_numeric(
            intervals["observed_battery_charge_bus_W"], errors="coerce"))
    intervals["discharge_error_W"] = (
        pd.to_numeric(
            intervals["predicted_battery_discharge_to_bus_W"],
            errors="coerce")
        - pd.to_numeric(
            intervals["observed_battery_discharge_to_bus_W"],
            errors="coerce"))

    solar_rmse = _rmse(intervals["solar_error_W"])
    solar_observed = _numeric(intervals["observed_solar_power_W"])
    solar_nrmse = (
        solar_rmse / float(solar_observed.mean()) * 100.0
        if solar_rmse is not None and not solar_observed.empty
        and abs(float(solar_observed.mean())) > 1e-12 else None)
    load_rmse = _rmse(intervals["load_error_W"])
    load_observed = _numeric(intervals["observed_total_load_W"])
    load_nrmse = (
        load_rmse / float(load_observed.mean()) * 100.0
        if load_rmse is not None and not load_observed.empty
        and abs(float(load_observed.mean())) > 1e-12 else None)

    predicted_solar_energy = float(
        pd.to_numeric(
            intervals["predicted_solar_array_available_energy_step_Wh"],
            errors="coerce").fillna(0.0).sum() / 1000.0)
    observed_solar_energy = float(
        pd.to_numeric(
            intervals["observed_solar_array_available_energy_step_Wh"],
            errors="coerce").fillna(0.0).sum() / 1000.0)
    observed_load_energy = float(
        pd.to_numeric(
            intervals["observed_total_load_W"], errors="coerce")
        .fillna(0.0).sum() * 60.0 / 3600.0 / 1000.0)
    predicted_load_energy = float(
        pd.to_numeric(
            intervals["predicted_total_load_W"], errors="coerce")
        .fillna(0.0).sum() * 60.0 / 3600.0 / 1000.0)
    solar_terminal_predicted = (
        float(intervals["predicted_solar_power_W"].iloc[-1])
        if not intervals.empty else None)
    solar_terminal_observed = (
        float(intervals["observed_solar_power_W"].iloc[-1])
        if not intervals.empty else None)

    predicted_unit_errors = []
    for unit_id in case["unit_ids"]:
        pred_column = f"predicted_unit_power_{unit_id}_W"
        obs_column = f"observed_unit_power_{unit_id}_W"
        errors = (
            pd.to_numeric(intervals[pred_column], errors="coerce")
            - pd.to_numeric(intervals[obs_column], errors="coerce"))
        rmse = _rmse(errors)
        observed = _numeric(intervals[obs_column])
        if (rmse is not None and not observed.empty
                and abs(float(observed.mean())) > 1e-12):
            predicted_unit_errors.append(
                rmse / float(observed.mean()) * 100.0)

    result = {
        "case_id": case["case_id"],
        "mode": mode,
        "date": case["metadata"]["date"],
        "split": case["split"],
        "segment_id": case["segment_id"],
        "horizon_minutes": case["horizon_minutes"],
        "phase_stratum": case["metadata"]["phase"],
        "phase_flags": "/".join(sorted(set(
            case["metadata"]["phase_flags"]))),
        "load_stratum": case["metadata"]["load_stratum"],
        "task_stratum": case["metadata"]["task_stratum"],
        "task_transition_count":
            case["metadata"]["task_transition_count"],
        "season": case["metadata"]["season"],
        "month": case["metadata"]["month"],
        "overlapping": case["metadata"]["overlapping"],
        "is_independent_sample":
            case["metadata"]["is_independent_sample"],
        "legacy_case_id": case["metadata"]["legacy_case_id"],
        "aligned_state_samples": int(len(state)),
        "aligned_power_samples": int(len(intervals)),
        "dropped_state_samples": int(audit["dropped_state_samples"]),
        "dropped_power_samples": int(audit["dropped_power_samples"]),
        "soc_curve_mae_pp": _mae(state["soc_abs_error_pp"]),
        "soc_curve_rmse_pp": _rmse(state["soc_abs_error_pp"]),
        "soc_curve_p95_abs_error_pp": _p95(state["soc_abs_error_pp"]),
        "soc_curve_max_abs_error_pp": _max_abs(state["soc_abs_error_pp"]),
        "soc_curve_nrmse_pct": _rmse(state["soc_abs_error_pp"]),
        "terminal_soc_abs_error_pp": (
            abs(float(terminal["soc_signed_error_pp"]))
            if terminal is not None else None),
        "terminal_soc_signed_error_pp": (
            float(terminal["soc_signed_error_pp"])
            if terminal is not None else None),
        "minimum_soc_abs_error_pp": (
            abs(predicted_min - observed_min) * 100.0
            if predicted_min is not None and observed_min is not None
            else None),
        "predicted_terminal_soc_pct": (
            float(terminal["predicted_soc"]) * 100.0
            if terminal is not None else None),
        "observed_terminal_soc_pct": (
            float(terminal["observed_soc"]) * 100.0
            if terminal is not None else None),
        "predicted_minimum_soc_pct": (
            predicted_min * 100.0 if predicted_min is not None else None),
        "observed_minimum_soc_pct": (
            observed_min * 100.0 if observed_min is not None else None),
        "battery_available_energy_terminal_predicted_kWh": (
            float(terminal["predicted_available_to_floor_nominal_kWh"])
            if terminal is not None else None),
        "battery_available_energy_terminal_observed_kWh": (
            float(terminal["observed_available_to_floor_nominal_kWh"])
            if terminal is not None else None),
        "battery_available_Ah_terminal_predicted": (
            float(terminal["predicted_available_to_floor_Ah"])
            if terminal is not None else None),
        "battery_available_Ah_terminal_observed": (
            float(terminal["observed_available_to_floor_Ah"])
            if terminal is not None else None),
        "battery_available_energy_curve_rmse_kWh": _rmse(
            state["available_abs_error_kWh"]),
        "solar_array_available_power_rmse_W": solar_rmse,
        "solar_array_available_power_nrmse_pct": solar_nrmse,
        "solar_array_available_power_terminal_predicted_W":
            solar_terminal_predicted,
        "solar_array_available_power_terminal_observed_W":
            solar_terminal_observed,
        "solar_array_available_energy_predicted_kWh":
            predicted_solar_energy,
        "solar_array_available_energy_observed_kWh":
            observed_solar_energy,
        "solar_array_available_energy_abs_relative_error_pct":
            _relative_error_abs(
                predicted_solar_energy, observed_solar_energy),
        "load_power_rmse_W": load_rmse,
        "load_power_nrmse_pct": load_nrmse,
        "load_energy_predicted_kWh": predicted_load_energy,
        "load_energy_observed_kWh": observed_load_energy,
        "load_energy_abs_relative_error_pct": _relative_error_abs(
            predicted_load_energy, observed_load_energy),
        "battery_charge_power_rmse_W": _rmse(
            intervals["charge_error_W"]),
        "battery_discharge_power_rmse_W": _rmse(
            intervals["discharge_error_W"]),
        "phase_mismatch_count": int(
            intervals["phase_match"].eq(False).sum()),
        "task_unit_power_nrmse_mean_pct": (
            float(np.mean(predicted_unit_errors))
            if predicted_unit_errors else None),
        "observed_soc_saturated_state_count": int(
            case["metadata"]["observed_soc_saturated_state_count"]),
        "observed_soc_saturated_charging_count": int(
            case["metadata"]["observed_soc_saturated_charging_count"]),
        "initial_v_soc_upper_boundary": bool(
            case["metadata"]["initial_v_soc_boundary"]["upper_boundary"]),
        "initial_v_soc_lower_boundary": bool(
            case["metadata"]["initial_v_soc_boundary"]["lower_boundary"]),
        "endpoint_v_soc_boundary": bool(
            case["metadata"]["endpoint_v_soc_boundary"]),
        "endpoint_v_soc_pct": float(
            case["metadata"]["endpoint_v_soc_pct"]),
        "endpoint_integrated_soc_pct": float(
            case["metadata"]["endpoint_integrated_soc_pct"]),
        "endpoint_delta_pp": float(
            case["metadata"]["endpoint_delta_pp"]),
        "phase_source": case["metadata"]["phase"],
        "soc_reference": case["metadata"]["soc_reference"],
        "solar_reference": case["metadata"]["solar_reference"],
        "battery_reference": (
            "TMEA005 battery voltage and TMEA006 signed current; "
            "positive current treated as discharge"),
        "error_attribution": (
            "forcing_replay 隔离任务/负载、电池簿记和 SOC 条件标签误差"
            if mode == "forcing_replay" else
            "planning_replay 额外包含时序留出太阳模型误差；相位仍来自冻结回看"),
    }
    predicted_terminal = result[
        "battery_available_energy_terminal_predicted_kWh"]
    observed_terminal = result[
        "battery_available_energy_terminal_observed_kWh"]
    result["battery_available_energy_terminal_abs_error_kWh"] = (
        abs(predicted_terminal - observed_terminal)
        if predicted_terminal is not None and observed_terminal is not None
        else None)
    predicted_terminal_ah = result[
        "battery_available_Ah_terminal_predicted"]
    observed_terminal_ah = result[
        "battery_available_Ah_terminal_observed"]
    result["battery_available_Ah_terminal_abs_error"] = (
        abs(predicted_terminal_ah - observed_terminal_ah)
        if predicted_terminal_ah is not None
        and observed_terminal_ah is not None else None)
    result["battery_available_energy_curve_nrmse_pct"] = (
        result["battery_available_energy_curve_rmse_kWh"]
        / nominal_energy_kWh * 100.0
        if result["battery_available_energy_curve_rmse_kWh"] is not None
        else None)
    result["solar_array_available_power_terminal_abs_error_W"] = (
        abs(solar_terminal_predicted - solar_terminal_observed)
        if solar_terminal_predicted is not None
        and solar_terminal_observed is not None else None)
    return _json_safe(result)


def evaluate_cases(
    profile: dict,
    policy: dict,
    cases: list[dict],
    modes: tuple[str, ...],
    *,
    keep_core_series: bool = True,
    progress: bool = True,
) -> tuple[pd.DataFrame, dict[tuple[str, str], pd.DataFrame], list[dict]]:
    rows = []
    failures = []
    series_cache = {}
    nominal_energy = float(
        profile["design"]["battery_capacity_Ah"]
        * profile["design"]["bus_nominal_V"] / 1000.0)
    for index, case in enumerate(cases, start=1):
        for mode in modes:
            try:
                run = _run_case_prediction(profile, policy, case, mode)
                series, audit = _build_yj_series(
                    profile, policy, case, mode, run)
                metrics = calculate_yj_metrics(
                    series,
                    case,
                    mode,
                    audit,
                    nominal_energy_kWh=nominal_energy,
                )
                rows.append(metrics)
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
        if progress and (index % 10 == 0 or index == len(cases)):
            print(
                f"YJ benchmark cases {index}/{len(cases)}; "
                f"metric rows={len(rows)}; failures={len(failures)}",
                flush=True,
            )
    return pd.DataFrame(rows), series_cache, failures


def _aggregate_mode(
    metrics: pd.DataFrame,
    mode: str,
    *,
    seed: int,
    samples: int,
) -> dict:
    subset = metrics.loc[
        (metrics["split"] == "core_nonoverlap")
        & (metrics["mode"] == mode)
    ].copy()
    if subset.empty:
        raise YJ3DBenchmarkError(f"YJ core 缺少 {mode} 指标")
    detail = {}
    for metric in AGGREGATED_METRICS:
        values = pd.to_numeric(
            subset.get(metric, pd.Series(dtype=float)), errors="coerce"
        ).dropna()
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
            "date_cluster_bootstrap": _bootstrap_date_mean(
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
        "phase_mismatch_count": int(
            subset["phase_mismatch_count"].fillna(0).sum()),
        "metrics": {
            metric: detail[metric]["date_equal_mean"]
            for metric in AGGREGATED_METRICS
        },
        "metric_detail": detail,
        "convergence_vector": vector,
        "saturation": {
            "windows_with_saturated_soc": int(
                (subset["observed_soc_saturated_state_count"] > 0).sum()),
            "saturated_state_samples": int(
                subset["observed_soc_saturated_state_count"].sum()),
            "saturated_charging_samples": int(
                subset["observed_soc_saturated_charging_count"].sum()),
            "windows_at_initial_v_soc_upper_boundary": int(
                subset["initial_v_soc_upper_boundary"].fillna(False).sum()),
            "windows_at_endpoint_v_soc_boundary": int(
                subset["endpoint_v_soc_boundary"].fillna(False).sum()),
        },
    }


def _distribution_summary(metrics: pd.DataFrame, mode: str) -> dict:
    subset = metrics.loc[
        (metrics["split"] == "sliding_stress")
        & (metrics["mode"] == mode)
    ].copy()
    values = {}
    for metric in AGGREGATED_METRICS:
        series = pd.to_numeric(
            subset.get(metric, pd.Series(dtype=float)), errors="coerce"
        ).dropna()
        values[metric] = {
            "mean": float(series.mean()) if not series.empty else None,
            "median": float(series.median()) if not series.empty else None,
            "p95": float(series.quantile(0.95)) if not series.empty else None,
            "min": float(series.min()) if not series.empty else None,
            "max": float(series.max()) if not series.empty else None,
            "n_windows": int(len(series)),
        }
    return {
        "mode": mode,
        "n_windows": int(len(subset)),
        "n_dates": int(subset["date"].nunique()) if not subset.empty else 0,
        "independent_samples": False,
        "confidence_interval_reported": False,
        "ci_reason": (
            "stress 为 date×horizon 的确定性抽样窗口，时间重叠且非独立"),
        "metrics": values,
    }


def _strata_rows(
    metrics: pd.DataFrame,
    *,
    split: str,
    seed: int,
) -> list[dict]:
    subset = metrics.loc[metrics["split"] == split].copy()
    if subset.empty:
        return []
    row_specs = (
        ("horizon", "horizon_minutes"),
        ("phase", "phase_stratum"),
        ("load", "load_stratum"),
        ("task_change", "task_stratum"),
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
                for metric in AGGREGATED_METRICS:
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


def _worst_rows(metrics: pd.DataFrame, per_mode: int = 10) -> list[dict]:
    core = metrics.loc[metrics["split"] == "core_nonoverlap"].copy()
    output = []
    columns = [
        "case_id", "mode", "date", "segment_id", "horizon_minutes",
        "phase_stratum", "load_stratum", "task_stratum",
        "soc_curve_mae_pp", "soc_curve_rmse_pp",
        "soc_curve_nrmse_pct",
        "soc_curve_p95_abs_error_pp", "soc_curve_max_abs_error_pp",
        "terminal_soc_abs_error_pp", "minimum_soc_abs_error_pp",
        "battery_available_energy_terminal_abs_error_kWh",
        "solar_array_available_power_nrmse_pct",
        "load_power_nrmse_pct",
        "observed_soc_saturated_state_count",
        "initial_v_soc_upper_boundary", "endpoint_v_soc_boundary",
    ]
    for mode in sorted(core["mode"].unique()):
        selected = core.loc[core["mode"] == mode].sort_values(
            ["soc_curve_nrmse_pct", "terminal_soc_abs_error_pp"],
            ascending=False,
        ).head(per_mode).copy()
        selected["worst_rank"] = range(1, len(selected) + 1)
        output.extend(
            selected[["worst_rank"] + columns].to_dict(orient="records"))
    return output


def write_case_artifacts(
    profile: dict,
    policy: dict,
    out_root: Path,
    cases: list[dict],
) -> list[dict]:
    records = []
    for case in cases:
        subdir = {
            "core_nonoverlap": "core",
            "sliding_stress": "stress",
            "legacy_reference": "legacy",
        }[case["split"]]
        case_dir = out_root / "cases" / subdir / case["case_id"]
        case_dir.mkdir(parents=True, exist_ok=True)
        documents = {
            "input.json": case["request"],
            "current_state.json": case["current_state"],
            "task_plan.json": case["task_plan"],
            "label.json": case["label"],
            "metadata.json": case["metadata"],
        }
        for filename, value in documents.items():
            _write_json(case_dir / filename, value)
        observed_path = case_dir / "observed_curves.csv"
        _atomic_write_frame(case["observed_curves"], observed_path)
        hashes = {
            filename: sha256_file(case_dir / filename)
            for filename in (
                "input.json", "current_state.json", "task_plan.json",
                "label.json", "metadata.json", "observed_curves.csv")
        }
        records.append({
            "case_id": case["case_id"],
            "split": case["split"],
            "date": case["metadata"]["date"],
            "segment_id": case["segment_id"],
            "horizon_minutes": case["horizon_minutes"],
            "phase": case["metadata"]["phase"],
            "load_stratum": case["metadata"]["load_stratum"],
            "task_stratum": case["metadata"]["task_stratum"],
            "overlapping": case["metadata"]["overlapping"],
            "case_dir": str(case_dir.resolve()),
            "sha256": hashes,
        })
    return records


def _case_dir(out_root: Path, split: str, case_id: str) -> Path:
    subdir = {
        "core_nonoverlap": "core",
        "sliding_stress": "stress",
        "legacy_reference": "legacy",
    }[split]
    return out_root / "cases" / subdir / case_id


def _combined_case_frames(
    case: dict,
    available: dict[str, pd.DataFrame],
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    state = case["observed_curves"][
        ["t", "soc_pct"]].rename(columns={
            "t": "t_start",
            "soc_pct": "observed_soc",
        }).copy()
    state["t_start"] = state["t_start"].map(_bj_timestamp)
    state["observed_soc"] = pd.to_numeric(
        state["observed_soc"], errors="coerce") / 100.0
    for mode, series in available.items():
        subset = series.loc[
            series["sample_kind"].isin(["initial", "state_end"]),
            ["t_start", "predicted_soc"],
        ].rename(columns={"predicted_soc": f"{mode}_soc"})
        subset["t_start"] = subset["t_start"].map(_bj_timestamp)
        state = state.merge(subset, on="t_start", how="left")

    base_mode = (
        "forcing_replay"
        if "forcing_replay" in available else next(iter(available)))
    interval = available[base_mode].loc[
        available[base_mode]["sample_kind"] == "interval"
    ].copy()
    interval["t_start"] = interval["t_start"].map(_bj_timestamp)
    keep_observed = [
        "t_start", "phase_observed",
        "observed_solar_array_available_power_W",
        "observed_solar_array_available_energy_step_Wh",
        "observed_battery_available_energy_kWh",
        "observed_battery_available_Ah",
        "observed_total_load_W",
        "observed_battery_charge_bus_W",
        "observed_battery_discharge_to_bus_W",
    ]
    interval = interval[keep_observed].copy()
    unit_frame = interval[["t_start"]].copy()
    for mode, series in available.items():
        mode_interval = series.loc[
            series["sample_kind"] == "interval"
        ].copy()
        mode_interval["t_start"] = mode_interval["t_start"].map(_bj_timestamp)
        selected = mode_interval[[
            "t_start",
            "predicted_solar_array_available_power_W",
            "predicted_solar_array_available_energy_step_Wh",
            "predicted_battery_available_energy_kWh",
            "predicted_battery_available_Ah",
            "predicted_total_load_W",
            "predicted_battery_charge_bus_W",
            "predicted_battery_discharge_to_bus_W",
        ]].rename(columns={
            "predicted_solar_array_available_power_W":
                f"{mode}_solar_power_W",
            "predicted_solar_array_available_energy_step_Wh":
                f"{mode}_solar_step_Wh",
            "predicted_battery_available_energy_kWh":
                f"{mode}_battery_available_kWh",
            "predicted_battery_available_Ah":
                f"{mode}_battery_available_Ah",
            "predicted_total_load_W": f"{mode}_load_W",
            "predicted_battery_charge_bus_W":
                f"{mode}_battery_charge_W",
            "predicted_battery_discharge_to_bus_W":
                f"{mode}_battery_discharge_W",
        })
        interval = interval.merge(selected, on="t_start", how="left")
        for unit_id in case["unit_ids"]:
            unit_selected = mode_interval[
                ["t_start", f"predicted_unit_power_{unit_id}_W"]
            ].rename(columns={
                f"predicted_unit_power_{unit_id}_W":
                    f"{mode}_unit_{unit_id}_W",
            })
            unit_frame = unit_frame.merge(
                unit_selected, on="t_start", how="left")
    for unit_id in case["unit_ids"]:
        observed = available[base_mode].loc[
            available[base_mode]["sample_kind"] == "interval",
            ["t_start", f"observed_unit_power_{unit_id}_W"],
        ].copy()
        observed["t_start"] = observed["t_start"].map(_bj_timestamp)
        unit_frame = unit_frame.merge(observed, on="t_start", how="left")
    return state, interval, unit_frame


def _case_metric_table(case_metrics: pd.DataFrame) -> str:
    headings = (
        "<tr><th>mode</th><th>SOC MAE pp ↓</th>"
        "<th>terminal SOC pp ↓</th><th>battery avail kWh error ↓</th>"
        "<th>BCR power NRMSE % ↓</th><th>load NRMSE % ↓</th>"
        "<th>BCR energy abs error % ↓</th>"
        "<th>saturated states</th></tr>"
    )
    rows = []
    for row in case_metrics.itertuples():
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(row.mode))}</td>"
            f"<td>{_fmt(row.soc_curve_mae_pp)}</td>"
            f"<td>{_fmt(row.terminal_soc_abs_error_pp)}</td>"
            f"<td>{_fmt(row.battery_available_energy_terminal_abs_error_kWh)}</td>"
            f"<td>{_fmt(row.solar_array_available_power_nrmse_pct)}</td>"
            f"<td>{_fmt(row.load_power_nrmse_pct)}</td>"
            f"<td>{_fmt(row.solar_array_available_energy_abs_relative_error_pct)}</td>"
            f"<td>{int(row.observed_soc_saturated_state_count)}</td>"
            "</tr>")
    return headings + "".join(rows)


def write_case_report(
    out_root: Path,
    case_id: str,
    case: dict,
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
        for mode in MODES:
            path = None
            candidate = metrics.loc[
                (metrics["case_id"] == case_id)
                & (metrics["mode"] == mode)]
            if candidate.empty:
                continue
            case_path = _case_dir(out_root, case["split"], case_id)
            if not case_path.exists():
                continue
            del path
        return None
    state, interval, units = _combined_case_frames(case, available)
    battery_power_series = [
        ("observed_battery_available_energy_kWh", "observed"),
        *[(f"{mode}_battery_available_kWh", mode) for mode in available],
    ]
    battery_ah_series = [
        ("observed_battery_available_Ah", "observed"),
        *[(f"{mode}_battery_available_Ah", mode) for mode in available],
    ]
    solar_power_series = [
        ("observed_solar_array_available_power_W", "observed BCR"),
        *[(f"{mode}_solar_power_W", mode) for mode in available],
    ]
    solar_step_series = [
        ("observed_solar_array_available_energy_step_Wh",
         "observed Wh/step"),
        *[(f"{mode}_solar_step_Wh", f"{mode} Wh/step")
          for mode in available],
    ]
    load_series = [
        ("observed_total_load_W", "observed"),
        *[(f"{mode}_load_W", mode) for mode in available],
    ]
    charge_series = [
        ("observed_battery_charge_bus_W", "observed"),
        *[(f"{mode}_battery_charge_W", mode) for mode in available],
    ]
    discharge_series = [
        ("observed_battery_discharge_to_bus_W", "observed"),
        *[(f"{mode}_battery_discharge_W", mode) for mode in available],
    ]
    soc_chart = _soc_floor_chart(
        state,
        f"{case_id}: YJ-3D SOC 与运营下限",
        soc_floor=float(policy["soc_floor"]),
    )
    battery_chart = _svg_chart(
        interval,
        f"{case_id}: 蓄电池可用电量",
        battery_power_series,
        y_unit="kWh",
    )
    battery_ah_chart = _svg_chart(
        interval,
        f"{case_id}: 蓄电池可用 Ah",
        battery_ah_series,
        y_unit="Ah",
    )
    solar_chart = _svg_chart(
        interval,
        f"{case_id}: 太阳阵母线可用功率",
        solar_power_series,
        y_unit="W",
    )
    solar_step_chart = _svg_chart(
        interval,
        f"{case_id}: 太阳阵逐步可用能量",
        solar_step_series,
        y_unit="Wh/step",
    )
    load_chart = _svg_chart(
        interval,
        f"{case_id}: 总负载功率",
        load_series,
        y_unit="W",
    )
    charge_chart = _svg_chart(
        interval,
        f"{case_id}: 蓄电池充电功率",
        charge_series,
        y_unit="W",
    )
    discharge_chart = _svg_chart(
        interval,
        f"{case_id}: 蓄电池放电功率",
        discharge_series,
        y_unit="W",
    )
    unit_sections = []
    for unit_id in case["unit_ids"]:
        chart = _svg_chart(
            units,
            f"{case_id}: 物理单机 {unit_id}",
            [
                (f"observed_unit_power_{unit_id}_W", "observed"),
                *[(f"{mode}_unit_{unit_id}_W", mode)
                  for mode in available],
            ],
            y_unit="W",
        )
        unit_sections.append(
            f"<section><h3>{html.escape(unit_id)}</h3>{chart}</section>")
    case_dir = _case_dir(out_root, case["split"], case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    curves_path = case_dir / "prediction_curves.csv"
    combined = []
    for mode, series in available.items():
        item = series.copy()
        item["mode"] = mode
        combined.append(item)
    _atomic_write_frame(pd.concat(combined, ignore_index=True), curves_path)
    case_metrics = metrics.loc[
        (metrics["case_id"] == case_id)].copy()
    metrics_path = case_dir / "case_metrics.csv"
    _atomic_write_frame(case_metrics, metrics_path)
    floor_pct = float(policy["soc_floor"]) * 100.0
    report = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(case_id)} · YJ-3D PBE_Pro</title>
<style>
body{{margin:0;font-family:"Segoe UI","Microsoft YaHei",sans-serif;
background:#f5f7f8;color:#263238}}main{{max-width:1200px;margin:auto;padding:28px}}
section{{background:white;border-radius:10px;padding:18px;margin:18px 0;
box-shadow:0 2px 12px rgba(38,50,56,.07)}}table{{border-collapse:collapse;width:100%}}
th,td{{padding:8px;border-bottom:1px solid #eceff1;text-align:left;font-size:13px}}
th{{background:#eceff1}}svg{{width:100%;height:auto}}.note{{background:#fff8e1;
padding:12px 14px;border-left:4px solid #f9a825}}.warn{{background:#ffebee;
padding:12px 14px;border-left:4px solid #c62828}}
</style></head><body><main>
<h1>{html.escape(case_id)} · YJ-3D PBE_Pro</h1>
<div class="note">
太阳阵可用能力是 BCR 母线输出侧功率 W 与逐步 Wh；蓄电池可用能力是
高于 {floor_pct:.0f}% 下限的存储 kWh/Ah。两类物理量不直接相加。
</div>
<div class="warn">
SOC 是窗口起点 V-SOC 条件锚点加 TMEA006 电流积分，不是独立飞行级绝对真值。
本窗口观测饱和状态样本 {int(case['metadata']['observed_soc_saturated_state_count'])}
个；端点 V-SOC={float(case['metadata']['endpoint_v_soc_pct']):.3f}%，
积分端点={float(case['metadata']['endpoint_integrated_soc_pct']):.3f}%，
差值={float(case['metadata']['endpoint_delta_pp']):.3f} pp。
</div>
<section><h2>窗口指标</h2>
<table>{_case_metric_table(case_metrics)}</table></section>
<section><h2>SOC</h2>{soc_chart}</section>
<section><h2>蓄电池可用电量</h2>{battery_chart}</section>
<section><h2>蓄电池可用 Ah</h2>{battery_ah_chart}</section>
<section><h2>太阳阵母线可用功率</h2>{solar_chart}</section>
<section><h2>太阳阵逐步可用能量</h2>{solar_step_chart}</section>
<section><h2>总负载</h2>{load_chart}</section>
<section><h2>充电功率</h2>{charge_chart}</section>
<section><h2>放电功率</h2>{discharge_chart}</section>
{''.join(unit_sections)}
</main></body></html>"""
    report_path = case_dir / "case_report.html"
    _atomic_write_text(report_path, report)
    return {
        "case_id": case_id,
        "split": case["split"],
        "report_html": str(report_path.resolve()),
        "prediction_curves_csv": str(curves_path.resolve()),
        "case_metrics_csv": str(metrics_path.resolve()),
        "files_sha256": {
            "case_report.html": sha256_file(report_path),
            "prediction_curves.csv": sha256_file(curves_path),
            "case_metrics.csv": sha256_file(metrics_path),
        },
    }


def _horizon_table(metrics: pd.DataFrame) -> str:
    core = metrics.loc[
        metrics["split"] == "core_nonoverlap"].copy()
    grouped = core.groupby(
        ["mode", "horizon_minutes"], dropna=False
    ).agg(
        n_windows=("case_id", "nunique"),
        soc_mae=("soc_curve_mae_pp", "mean"),
        soc_rmse=("soc_curve_rmse_pp", "mean"),
        soc_p95=("soc_curve_p95_abs_error_pp", "mean"),
        terminal=("terminal_soc_abs_error_pp", "mean"),
        battery_kWh=(
            "battery_available_energy_terminal_abs_error_kWh", "mean"),
        bcr_nrmse=("solar_array_available_power_nrmse_pct", "mean"),
        bcr_energy=(
            "solar_array_available_energy_abs_relative_error_pct", "mean"),
        load_nrmse=("load_power_nrmse_pct", "mean"),
        load_energy=("load_energy_abs_relative_error_pct", "mean"),
    ).reset_index().sort_values(["mode", "horizon_minutes"])
    rows = []
    for row in grouped.itertuples():
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(row.mode))}</td>"
            f"<td>{int(row.n_windows)}</td>"
            f"<td>{int(row.horizon_minutes)}</td>"
            f"<td>{_fmt(row.soc_mae)}</td>"
            f"<td>{_fmt(row.soc_rmse)}</td>"
            f"<td>{_fmt(row.soc_p95)}</td>"
            f"<td>{_fmt(row.terminal)}</td>"
            f"<td>{_fmt(row.battery_kWh)}</td>"
            f"<td>{_fmt(row.bcr_nrmse)}</td>"
            f"<td>{_fmt(row.bcr_energy)}</td>"
            f"<td>{_fmt(row.load_nrmse)}</td>"
            f"<td>{_fmt(row.load_energy)}</td>"
            "</tr>")
    return (
        "<tr><th>mode</th><th>n</th><th>horizon min</th>"
        "<th>SOC MAE pp ↓</th><th>SOC RMSE pp ↓</th>"
        "<th>SOC P95 pp ↓</th><th>terminal SOC pp ↓</th>"
        "<th>battery avail kWh ↓</th><th>BCR NRMSE % ↓</th>"
        "<th>BCR energy % ↓</th><th>load NRMSE % ↓</th>"
        "<th>load energy % ↓</th></tr>"
        + "".join(rows))


def _core_summary_table(aggregate: dict) -> str:
    rows = []
    for mode in aggregate["modes"]:
        value = aggregate["core_nonoverlap"][mode]
        metrics = value["metrics"]
        rows.append(
            "<tr>"
            f"<td>{html.escape(mode)}</td>"
            f"<td>{_fmt(metrics['soc_curve_mae_pp'])}</td>"
            f"<td>{_fmt(metrics['soc_curve_rmse_pp'])}</td>"
            f"<td>{_fmt(metrics['soc_curve_p95_abs_error_pp'])}</td>"
            f"<td>{_fmt(metrics['terminal_soc_abs_error_pp'])}</td>"
            f"<td>{_fmt(metrics['battery_available_energy_terminal_abs_error_kWh'])}</td>"
            f"<td>{_fmt(metrics['solar_array_available_power_nrmse_pct'])}</td>"
            f"<td>{_fmt(metrics['solar_array_available_energy_abs_relative_error_pct'])}</td>"
            f"<td>{_fmt(metrics['load_power_nrmse_pct'])}</td>"
            f"<td>{_fmt(metrics['load_energy_abs_relative_error_pct'])}</td>"
            "</tr>")
    return (
        "<tr><th>mode</th><th>SOC MAE pp ↓</th><th>SOC RMSE pp ↓</th>"
        "<th>SOC P95 pp ↓</th><th>terminal SOC pp ↓</th>"
        "<th>battery avail kWh ↓</th><th>BCR NRMSE % ↓</th>"
        "<th>BCR energy % ↓</th><th>load NRMSE % ↓</th>"
        "<th>load energy % ↓</th></tr>" + "".join(rows))


def _worst_table(rows: list[dict], limit: int = 10) -> str:
    headings = (
        "<tr><th>rank</th><th>mode</th><th>case</th><th>date</th>"
        "<th>H min</th><th>phase</th><th>SOC NRMSE pp ↓</th>"
        "<th>terminal pp ↓</th><th>battery kWh ↓</th>"
        "<th>saturated</th></tr>")
    cells = []
    for row in rows[:limit]:
        cells.append(
            "<tr>"
            f"<td>{int(row['worst_rank'])}</td>"
            f"<td>{html.escape(str(row['mode']))}</td>"
            f"<td>{html.escape(str(row['case_id']))}</td>"
            f"<td>{html.escape(str(row['date']))}</td>"
            f"<td>{int(row['horizon_minutes'])}</td>"
            f"<td>{html.escape(str(row['phase_stratum']))}</td>"
            f"<td>{_fmt(row['soc_curve_nrmse_pct'])}</td>"
            f"<td>{_fmt(row['terminal_soc_abs_error_pp'])}</td>"
            f"<td>{_fmt(row['battery_available_energy_terminal_abs_error_kWh'])}</td>"
            f"<td>{int(row['observed_soc_saturated_state_count'])}</td>"
            "</tr>")
    return headings + "".join(cells)


def render_benchmark_report(
    aggregate: dict,
    metrics: pd.DataFrame,
    strata: list[dict],
    worst: list[dict],
    *,
    run_id: str,
) -> str:
    policy = aggregate["policy"]
    coverage = aggregate["coverage"]
    core = coverage["core_nonoverlap"]
    stress = coverage["sliding_stress"]
    legacy = coverage["legacy_reference"]
    highlights = aggregate.get("highlight_cases", [])
    highlight_links = "".join(
        f"<li><a href=\"{html.escape(Path(item['report_html']).relative_to(Path(aggregate['output_dir'])).as_posix())}\">"
        f"{html.escape(item['case_id'])}</a></li>"
        for item in highlights
    )
    saturation_rows = []
    for mode in aggregate["modes"]:
        sat = aggregate["core_nonoverlap"][mode]["saturation"]
        saturation_rows.append(
            "<tr>"
            f"<td>{html.escape(mode)}</td>"
            f"<td>{sat['windows_with_saturated_soc']}</td>"
            f"<td>{sat['saturated_state_samples']}</td>"
            f"<td>{sat['saturated_charging_samples']}</td>"
            f"<td>{sat['windows_at_initial_v_soc_upper_boundary']}</td>"
            f"<td>{sat['windows_at_endpoint_v_soc_boundary']}</td>"
            "</tr>")
    saturation_table = (
        "<tr><th>mode</th><th>saturated windows</th>"
        "<th>saturated state samples</th><th>saturated charge samples</th>"
        "<th>initial V-SOC upper-boundary windows</th>"
        "<th>endpoint V-SOC boundary windows</th></tr>"
        + "".join(saturation_rows))
    floor_pct = float(policy["soc_floor"]) * 100.0
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(policy['display_name'])}</title>
<style>
body{{margin:0;font-family:"Segoe UI","Microsoft YaHei",sans-serif;
background:#f4f6f7;color:#263238}}main{{max-width:1320px;margin:auto;padding:28px}}
section{{background:white;border-radius:10px;padding:18px;margin:18px 0;
box-shadow:0 2px 12px rgba(38,50,56,.07)}}h1,h2{{margin-top:0}}
table{{border-collapse:collapse;width:100%;font-size:12px}}
th,td{{border-bottom:1px solid #eceff1;padding:7px;text-align:left}}
th{{background:#eceff1}}.cards{{display:grid;grid-template-columns:repeat(5,1fr);
gap:12px}}.card{{background:white;border-radius:9px;padding:14px;
box-shadow:0 2px 10px rgba(38,50,56,.06)}}.card b{{display:block;
font-size:12px;color:#607d8b}}.card span{{font-size:20px;font-weight:650}}
.note{{background:#fff8e1;border-left:4px solid #f9a825;padding:12px 14px}}
.warn{{background:#ffebee;border-left:4px solid #c62828;padding:12px 14px}}
code{{background:#eceff1;padding:2px 4px;border-radius:3px}}
</style></head><body><main>
<h1>{html.escape(policy['display_name'])}</h1>
<p>YJ-3D · run_id <code>{html.escape(run_id)}</code> ·
19 个时序留出日期 · 3 个长连续段 · 模型冻结，无测试期调参。</p>
<div class="note">
主集为每个留出日期一个非重叠窗口，覆盖 {core['dates']} 个日期；
horizon 覆盖 {html.escape(json.dumps(core['horizons'], ensure_ascii=False))}。
stress 集 {stress['n_cases']} 个窗口为固定 seed 的确定性
date×horizon 抽样，时间重叠、不独立，不报告置信区间。
W01–W06 共 {legacy['n_cases']} 个窗口仅作 legacy reference，不进入 core 聚合。
</div>
<div class="warn">
<b>相位边界：</b>TMZS003 在该留出期没有 eclipse 分钟；14 个“未判定”分钟
集中在 2026-10-22 电池/母线与电流异常段，不能生成有效 SOC 主标签。
因此 core 有效相位只有 sun，不把缺失的地影或坏混合标签伪造成覆盖。
</div>
<div class="cards">
<div class="card"><b>运行策略</b><span>SOC {floor_pct:.0f}%</span></div>
<div class="card"><b>core 窗口</b><span>{core['n_cases']}</span></div>
<div class="card"><b>日期</b><span>{core['dates']}</span></div>
<div class="card"><b>stress</b><span>{stress['n_cases']}</span></div>
<div class="card"><b>legacy</b><span>{legacy['n_cases']}</span></div>
</div>
<section><h2>核心日期等权指标</h2>
<table>{_core_summary_table(aggregate)}</table>
<p>日期等权均值；不确定性见 aggregate JSON 的 95% 日期聚类 Bootstrap。</p>
</section>
<section><h2>按 horizon 分层</h2>
<table>{_horizon_table(metrics)}</table></section>
<section><h2>SOC 饱和与 V-SOC 条件边界</h2>
<table>{saturation_table}</table>
<p>YJ-3D 大多数日期电池电压高于 V-SOC 表上端，窗口起点被映射为 100% SOC。
SOC 误差偏低不能等同于正常充放电区间的高精度；有效判别主要依赖少数
电压进入曲线范围的时段。充电滞回、温度、倍率和老化均未建模。</p>
</section>
<section><h2>代表性案例</h2>
<ul>{highlight_links}</ul>
<p>案例页分别展示 SOC 红色 40% 虚线、BCR 母线功率 W、逐步 Wh、
电池可用 kWh/Ah、负载、充/放电以及实际出现的物理任务单机曲线。</p>
</section>
<section><h2>最差 core 窗口</h2>
<table>{_worst_table(worst, limit=16)}</table></section>
<section><h2>与 SCS-01-01 的可比性</h2>
<p><b>不可直接横向比较。</b>SOC 标签分别为 YJ 的 V-SOC 锚点+TMEA006
积分与 SCS 的 TMD019 映射；太阳能分别为 YJ 八路 BCR 输出与 SCS
方案 B 代理；容量、电压、任务模型、留出日期、窗口长度与 floor 历史
均不同。本报告只建立 YJ 自己的 40% policy 基线。</p>
</section>
<section><h2>证据边界</h2>
<ul>
<li>forcing_replay 使用实际 TMZS003 相位和实际 BCR，回答“给定太阳输入与相位时的负载/电池/任务误差”。</li>
<li>planning_replay 使用 SCS 之外独立的 YJ 时序留出太阳模型；相位仍为冻结回看案例，不是物理轨道预测。</li>
<li><code>solar_power_model_load_aware_holdout.json</code> 的训练时间到 2026-10-27，覆盖测试期，已记录但禁止进入主 planning。</li>
<li>40% 是运营规划下限，不是电池设计最小 SOC、容量或 SOH 结论。</li>
<li>eta_charge=eta_discharge=1.0 是 YJ 未验证的暂定设计值。</li>
<li>core 只覆盖 2026-10-09 至 2026-10-27 的 19 个留出日期，不外推全季节或全寿命。</li>
</ul>
</section>
</main></body></html>"""


def _inputs_provenance(profile: dict) -> dict:
    hashes = {
        key: sha256_file(path)
        for key, path in profile["paths"].items()
    }
    return {
        "inputs": {
            key: {
                "path": str(path.resolve()),
                "sha256": hashes[key],
            }
            for key, path in profile["paths"].items()
        },
        "inputs_sha256": _sha_text(json.dumps(
            hashes, ensure_ascii=False, sort_keys=True)),
        "excluded_temporal_leakage_input": profile["late_solar_status"],
        "time_contract": {
            "raw_source_timestamp": "UTC for chdb_3D.yc_history",
            "data_power_minute_t": "Beijing minute",
            "bcr_minute_utc": "UTC",
            "bcr_minute_beijing": "checked equal to UTC+08:00",
            "report_and_case_time": TIMEZONE_NAME,
        },
        "model_contract": {
            "unit_training_end":
                profile["physical_models"]["created_from"]["time_end"],
            "solar_training_end":
                profile["solar_model"]["training"]["time_end"],
            "cutoff": profile["split"]["cutoff"],
            "no_test_refit": True,
        },
    }


def _record_history(
    *,
    history_dir: Path,
    benchmark_history_dir: Path,
    run_id: str,
    recorded_at: str,
    core_aggregate: dict,
    core_cases: list[dict],
    provenance: dict,
    policy: dict,
) -> dict:
    summary = {
        "run_id": run_id,
        "satellite_id": "YJ-3D",
        "modes": list(core_aggregate),
        "mode_summary": core_aggregate,
        "case_set": policy["core_case_set"],
        "case_ids": sorted(case["case_id"] for case in core_cases),
        "provenance": provenance,
        "task_origin": TASK_ORIGIN,
        "mode_contract": {
            "forcing_replay": {
                "phase_source": "actual_TMZS003_phase",
                "phase_independently_predicted": False,
            },
            "planning_replay": {
                "phase_source":
                    "retrospective_frozen_phase_for_empirical_solar_model",
                "phase_independently_predicted": False,
            },
        },
    }
    result = update_convergence_history(
        history_dir,
        summary,
        recorded_at=recorded_at,
    )
    global_json = history_dir / "convergence_history.json"
    history_document = _read_json(global_json)
    history_document["satellite_id"] = "YJ-3D"
    history_document["metric_registry"] = METRIC_REGISTRY
    history_document["acceptance_rule"] = BENCHMARK_ACCEPTANCE_RULE
    history_document["case_set"] = policy["core_case_set"]
    for entry in history_document["entries"]:
        if entry.get("run_id") != run_id:
            continue
        entry["acceptance_rule"] = BENCHMARK_ACCEPTANCE_RULE
        entry["solar_power_nrmse_pct"] = entry.get("metrics", {}).get(
            "solar_array_available_power_nrmse_pct")
        entry["solar_array_available_energy_abs_relative_error_pct"] = (
            entry.get("metrics", {}).get(
                "solar_array_available_energy_abs_relative_error_pct"))
        entry["battery_available_energy_terminal_abs_error_kWh"] = (
            entry.get("metrics", {}).get(
                "battery_available_energy_terminal_abs_error_kWh"))
    _write_json(global_json, history_document)
    history_rows = []
    for entry in history_document["entries"]:
        vector = entry.get("convergence_vector", {})
        relative = entry.get("relative_change_vs_previous_pct", {})
        history_rows.append({
            "run_id": entry["run_id"],
            "recorded_at": entry["recorded_at"],
            "mode": entry["mode"],
            "case_set": entry["case_set"],
            "case_ids": "|".join(entry.get("case_ids", [])),
            "status": entry["status"],
            "baseline_established": entry["baseline_established"],
            "soc_curve_nrmse_pct": vector.get("soc_curve_nrmse_pct"),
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
    _atomic_write_frame(
        pd.DataFrame(history_rows),
        history_dir / "convergence_history.csv",
    )
    benchmark_history_dir.mkdir(parents=True, exist_ok=True)
    copy_audit = {}
    for filename in ("convergence_history.json", "convergence_history.csv"):
        copy_audit[filename] = _copy_if_distinct(
            history_dir / filename,
            benchmark_history_dir / filename,
        )
    entries = [
        entry for entry in history_document["entries"]
        if entry.get("run_id") == run_id
    ]
    _write_json(
        benchmark_history_dir / "benchmark_convergence_entries.json",
        entries,
    )
    return {
        "global_json": str((history_dir / "convergence_history.json").resolve()),
        "global_csv": str((history_dir / "convergence_history.csv").resolve()),
        "benchmark_json": str(
            (benchmark_history_dir / "convergence_history.json").resolve()),
        "benchmark_csv": str(
            (benchmark_history_dir / "convergence_history.csv").resolve()),
        "benchmark_entries_json": str(
            (benchmark_history_dir
             / "benchmark_convergence_entries.json").resolve()),
        "copy_audit": copy_audit,
        "appended_entries": entries,
        "sliding_in_convergence_history": False,
    }


def _require_modes(modes: tuple[str, ...]) -> None:
    if not modes:
        raise YJ3DBenchmarkError("至少选择一个回放模式")
    invalid = set(modes) - set(MODES)
    if invalid:
        raise YJ3DBenchmarkError(f"不支持的 YJ 回放模式: {sorted(invalid)}")


def run_yj3d_benchmark(
    profile_dir: str | Path,
    *,
    out_dir: str | Path | None = None,
    history_dir: str | Path | None = None,
    policy_config: str | Path | dict | None = None,
    run_id: str | None = None,
    recorded_at: str | None = None,
    modes: tuple[str, ...] = MODES,
    include_stress: bool = True,
    limit_core: int | None = None,
    limit_stress: int | None = None,
    bootstrap_samples: int = BOOTSTRAP_SAMPLES,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    progress: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict], dict]:
    _require_modes(modes)
    profile = load_yj3d_profile(profile_dir)
    if policy_config is None:
        policy_config = (
            profile["profile_root"] / "replay_benchmark"
            / "policies" / "soc_floor_40.json")
    policy = resolve_operating_policy(profile, policy_config)
    out_root = (
        Path(out_dir).resolve() if out_dir is not None
        else profile["profile_root"] / "replay_benchmark"
        / policy["output_slug"]
    )
    out_root.mkdir(parents=True, exist_ok=True)
    history_root = (
        Path(history_dir).resolve() if history_dir is not None
        else profile["profile_root"] / "replay_evaluation" / "history"
    )
    now = datetime.now(TIMEZONE)
    run_id = run_id or now.strftime(
        f"yj3d-curve-{policy['output_slug']}-%Y%m%dT%H%M%S%z")
    recorded_at = recorded_at or now.isoformat(timespec="seconds")
    existing_history = history_root / "convergence_history.json"
    if existing_history.is_file():
        existing = _read_json(existing_history).get("entries", [])
        if any(entry.get("run_id") == run_id for entry in existing):
            raise YJ3DBenchmarkError(
                f"run_id 已存在，拒绝覆盖收敛台账: {run_id}")

    core, stress, legacy, built = build_benchmark_cases(
        profile,
        policy,
        include_stress=include_stress,
        limit_core=limit_core,
        limit_stress=limit_stress,
    )
    all_cases = core + stress + legacy
    case_records = write_case_artifacts(
        profile, policy, out_root, all_cases)
    if progress:
        print(
            f"YJ cases written: core={len(core)}, stress={len(stress)}, "
            f"legacy={len(legacy)}",
            flush=True,
        )
    metrics, series_cache, failures = evaluate_cases(
        profile,
        policy,
        all_cases,
        tuple(modes),
        keep_core_series=True,
        progress=progress,
    )
    failures_frame = pd.DataFrame(failures)
    _atomic_write_frame(
        failures_frame, out_root / "benchmark_failures.csv")
    if failures:
        raise YJ3DBenchmarkError(
            f"YJ benchmark 有 {len(failures)} 个失败回放；"
            f"详见 {out_root / 'benchmark_failures.csv'}")
    missing_modes = set(modes) - set(metrics["mode"].unique())
    _require(not missing_modes,
             f"YJ benchmark 缺少模式: {sorted(missing_modes)}")

    core_aggregate = {
        mode: _aggregate_mode(
            metrics,
            mode,
            seed=bootstrap_seed,
            samples=bootstrap_samples,
        )
        for mode in modes
    }
    stress_aggregate = {
        mode: _distribution_summary(metrics, mode)
        for mode in modes
    }
    strata = (
        _strata_rows(metrics, split="core_nonoverlap", seed=bootstrap_seed)
        + _strata_rows(metrics, split="sliding_stress", seed=bootstrap_seed)
    )
    worst = _worst_rows(metrics, per_mode=10)
    legacy_metrics = metrics.loc[
        metrics["split"] == "legacy_reference"
    ].copy().sort_values(["mode", "case_id"]).reset_index(drop=True)
    core_metrics = metrics.loc[
        metrics["split"] == "core_nonoverlap"
    ].copy().sort_values(["mode", "date", "case_id"]).reset_index(drop=True)
    stress_metrics = metrics.loc[
        metrics["split"] == "sliding_stress"
    ].copy().sort_values(["mode", "date", "case_id"]).reset_index(drop=True)
    metrics = metrics.sort_values(
        ["split", "mode", "date", "case_id"]).reset_index(drop=True)
    _atomic_write_frame(
        metrics, out_root / "benchmark_metrics_windows.csv")
    _atomic_write_frame(core_metrics, out_root / "core_metrics.csv")
    _atomic_write_frame(stress_metrics, out_root / "stress_metrics.csv")
    _atomic_write_frame(
        legacy_metrics, out_root / "legacy_reference_metrics.csv")
    strata_frame = pd.DataFrame(strata)
    _atomic_write_frame(
        strata_frame, out_root / "benchmark_metrics_strata.csv")
    worst_frame = pd.DataFrame(worst)
    _atomic_write_frame(
        worst_frame, out_root / "benchmark_worst_cases.csv")
    _write_jsonl(
        out_root / "inputs.jsonl",
        [{
            "case_id": case["case_id"],
            "split": case["split"],
            "input": case["request"],
            "current_state": case["current_state"],
            "task_plan": case["task_plan"],
        } for case in all_cases],
    )
    _write_jsonl(
        out_root / "labels.jsonl",
        [{
            "case_id": case["case_id"],
            "split": case["split"],
            "label": case["label"],
            "metadata": case["metadata"],
        } for case in all_cases],
    )
    index_rows = pd.DataFrame(case_records).sort_values(
        ["split", "case_id"]).reset_index(drop=True)
    _atomic_write_frame(index_rows, out_root / "index.csv")

    case_by_id = {case["case_id"]: case for case in all_cases}
    representative_ids = []
    for mode in modes:
        subset = core_metrics.loc[core_metrics["mode"] == mode]
        if not subset.empty:
            representative_ids.append(
                str(subset.sort_values(
                    ["soc_curve_nrmse_pct", "terminal_soc_abs_error_pp"],
                    ascending=False,
                ).iloc[0]["case_id"]))
    representative_ids = list(dict.fromkeys(representative_ids))
    if core_metrics.shape[0]:
        most_tasks = core_metrics.sort_values(
            ["task_transition_count", "horizon_minutes"],
            ascending=False,
        ).iloc[0]["case_id"]
        representative_ids.append(str(most_tasks))
    representative_ids = list(dict.fromkeys(representative_ids))[:3]
    highlight_cases = []
    for case_id in representative_ids:
        case = case_by_id[case_id]
        series_subset = {
            key: value for key, value in series_cache.items()
            if key[0] == case_id
        }
        if not series_subset:
            continue
        result = write_case_report(
            out_root,
            case_id,
            case,
            series_cache,
            metrics,
            policy=policy,
        )
        if result is not None:
            highlight_cases.append(result)

    provenance = {
        **_inputs_provenance(profile),
        "code_path": str(Path(__file__).resolve()),
        "code_sha256": sha256_file(Path(__file__)),
        "repo_commit": _git_commit(profile["profile_root"].parents[1]),
        "repo_dirty": _git_dirty(profile["profile_root"].parents[1]),
        "policy_source": policy["source_path"],
        "policy_sha256": policy["source_sha256"],
    }
    coverage = built["coverage"]
    coverage["core_nonoverlap"]["n_cases"] = len(core)
    coverage["sliding_stress"]["n_cases"] = len(stress)
    coverage["legacy_reference"]["n_cases"] = len(legacy)
    aggregate = {
        "benchmark": policy["display_name"],
        "version": policy["benchmark_version"],
        "schema_version": SCHEMA_VERSION,
        "satellite_id": "YJ-3D",
        "output_dir": str(out_root.resolve()),
        "run_id": run_id,
        "recorded_at": recorded_at,
        "modes": list(modes),
        "policy": policy,
        "core_case_set": policy["core_case_set"],
        "stress_case_set": policy["stress_case_set"],
        "coverage": coverage,
        "core_nonoverlap": core_aggregate,
        "sliding_stress": stress_aggregate,
        "legacy_reference": {
            "case_set": LEGACY_CASE_SET,
            "excluded_from_core_aggregate": True,
            "n_cases": int(legacy_metrics["case_id"].nunique()),
            "metrics": legacy_metrics.to_dict(orient="records"),
        },
        "metric_registry": METRIC_REGISTRY,
        "convergence_vector": list(CONVERGENCE_VECTOR),
        "acceptance_rule": BENCHMARK_ACCEPTANCE_RULE,
        "provenance": provenance,
        "highlight_cases": highlight_cases,
        "comparability": {
            "scs_01_01": "not_directly_comparable",
            "reasons": [
                "SOC label path differs: YJ V-SOC+TMEA006 vs SCS TMD019",
                "solar reference differs: YJ BCR output vs SCS scheme-B proxy",
                "rated capacity and nominal voltage differ",
                "task support and physical-unit models differ",
                "holdout dates and window horizons differ",
                "historical floor is YJ 0% vs SCS 5%",
            ],
            "allowed_interpretation": (
                "只比较各自 satellite policy 下的误差结构，不比较数值高低"),
        },
        "evidence_boundary": {
            "soc": (
                "conditional V-SOC anchor plus TMEA006 integration; "
                "not independent absolute SOC or SOH"),
            "battery": (
                "charge/discharge uses signed TMEA006 terminal power; "
                "temperature, rate, hysteresis and aging unmodelled"),
            "solar": (
                "BCR output-side power; not PV input power and not "
                "physical array-loss closure"),
            "phase": (
                "TMZS003 actual phases in holdout contain no eclipse; "
                "planning phase is frozen from retrospective case"),
            "tasks": (
                "task plan reconstructed retrospectively from physical "
                "unit power transitions"),
            "efficiency": "YJ eta_charge and eta_discharge remain provisional 1.0",
        },
    }
    history = _record_history(
        history_dir=history_root,
        benchmark_history_dir=out_root / "history",
        run_id=run_id,
        recorded_at=recorded_at,
        core_aggregate=core_aggregate,
        core_cases=core,
        provenance=provenance,
        policy=policy,
    )
    aggregate["history"] = history
    _write_json(
        out_root / "benchmark_metrics_aggregate.json",
        aggregate,
    )
    report = render_benchmark_report(
        aggregate,
        metrics,
        strata,
        worst,
        run_id=run_id,
    )
    _atomic_write_text(out_root / "benchmark_report.html", report)

    output_names = [
        "index.csv",
        "inputs.jsonl",
        "labels.jsonl",
        "benchmark_metrics_windows.csv",
        "core_metrics.csv",
        "stress_metrics.csv",
        "legacy_reference_metrics.csv",
        "benchmark_metrics_strata.csv",
        "benchmark_worst_cases.csv",
        "benchmark_failures.csv",
        "benchmark_metrics_aggregate.json",
        "benchmark_report.html",
    ]
    files = {}
    for filename in output_names:
        path = out_root / filename
        files[filename] = {
            "path": str(path.resolve()),
            "sha256": sha256_file(path),
            "bytes": path.stat().st_size,
        }
    manifest = {
        "benchmark": policy["display_name"],
        "version": policy["benchmark_version"],
        "schema_version": SCHEMA_VERSION,
        "satellite_id": "YJ-3D",
        "run_id": run_id,
        "generated_at": recorded_at,
        "policy": policy,
        "core_case_set": policy["core_case_set"],
        "stress_case_set": policy["stress_case_set"],
        "contract": {
            "train_end":
                profile["split"]["train_end_inclusive"],
            "test_start": profile["split"]["cutoff"],
            "test_end": profile["split"]["test_end_inclusive"],
            "no_test_refit": True,
            "core_horizons_minutes": list(CORE_HORIZONS),
            "stress_horizons_minutes": list(STRESS_HORIZONS),
            "stress_seed": STRESS_SEED,
            "stress_selection": (
                "one SHA-256-ranked candidate per date × horizon over a "
                "30-minute grid; overlapping and non-independent"),
            "legacy_case_set": LEGACY_CASE_SET,
            "legacy_excluded_from_core": True,
        },
        "coverage": coverage,
        "provenance": provenance,
        "history": history,
        "highlight_cases": highlight_cases,
        "cases": case_records,
        "files": files,
    }
    _write_json(out_root / "manifest.json", manifest)
    return metrics, strata_frame, worst, aggregate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=Path("satellites/YJ-3D"),
    )
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--history-dir", type=Path, default=None)
    parser.add_argument("--policy-config", type=Path, default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument(
        "--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--no-stress", action="store_true")
    parser.add_argument("--limit-core", type=int, default=None)
    parser.add_argument("--limit-stress", type=int, default=None)
    parser.add_argument(
        "--bootstrap-samples", type=int, default=BOOTSTRAP_SAMPLES)
    parser.add_argument(
        "--bootstrap-seed", type=int, default=BOOTSTRAP_SEED)
    args = parser.parse_args(argv)
    metrics, strata, worst, aggregate = run_yj3d_benchmark(
        args.profile_dir,
        out_dir=args.out_dir,
        history_dir=args.history_dir,
        policy_config=args.policy_config,
        run_id=args.run_id,
        modes=tuple(args.modes),
        include_stress=not args.no_stress,
        limit_core=args.limit_core,
        limit_stress=args.limit_stress,
        bootstrap_samples=args.bootstrap_samples,
        bootstrap_seed=args.bootstrap_seed,
    )
    del strata, worst
    print(
        f"完成 {aggregate['benchmark']} v{aggregate['version']}; "
        f"run_id={aggregate['run_id']}; "
        f"core={aggregate['coverage']['core_nonoverlap']['n_cases']}; "
        f"stress={aggregate['coverage']['sliding_stress']['n_cases']}; "
        f"legacy={aggregate['coverage']['legacy_reference']['n_cases']}",
        flush=True,
    )
    for mode in aggregate["modes"]:
        value = aggregate["core_nonoverlap"][mode]["metrics"]
        print(
            f"{mode}: SOC MAE={value['soc_curve_mae_pp']:.6f} pp, "
            f"SOC RMSE={value['soc_curve_rmse_pp']:.6f} pp, "
            f"terminal={value['terminal_soc_abs_error_pp']:.6f} pp, "
            f"battery avail kWh err="
            f"{value['battery_available_energy_terminal_abs_error_kWh']:.6f}, "
            f"BCR NRMSE={value['solar_array_available_power_nrmse_pct']:.6f}%, "
            f"load NRMSE={value['load_power_nrmse_pct']:.6f}%",
            flush=True,
        )
    output = Path(aggregate["output_dir"])
    print(f"metrics_csv: {output / 'benchmark_metrics_windows.csv'}")
    print(f"aggregate_json: {output / 'benchmark_metrics_aggregate.json'}")
    print(f"report_html: {output / 'benchmark_report.html'}")
    print(f"manifest_json: {output / 'manifest.json'}")
    print(f"history_json: {aggregate['history']['global_json']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
