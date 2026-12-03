#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PBE advanced future-energy forecasting entry point.

The advanced request starts from an explicit current state and a future task
plan. Orbit/attitude/solar-array geometry supplies automatic sunlight/eclipse
phase and array power; the existing unit-power model and battery bookkeeping
provide task load and bounded SOC evolution.
"""

from __future__ import annotations

import argparse
import html
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from orbital_solar_power import OrbitalSolarPowerProvider
from unit_power_model import (
    CurrentPowerSnapshot,
    UnitPowerModelError,
    _atomic_write_frame,
    _atomic_write_text,
    _json_safe,
    _load_model_document,
    _load_soc_points,
    _normalize_soc,
    _parse_time,
    _read_json,
    _require,
    _soc_to_voltage,
    forecast_from_plan,
    sha256_file,
)


ADVANCED_SCHEMA_VERSION = "1.0"
OUTPUT_SCHEMA_VERSION = "2.0-advanced"
MODEL_VERSION = "PBE-advanced-energy-1.0"


@dataclass(frozen=True)
class StaticCurrentStateProvider:
    """Return the validated current snapshot embedded in the request."""

    snapshot_value: CurrentPowerSnapshot
    timezone_name: str = "Asia/Shanghai"

    def snapshot(self, timestamp: Any, unit_ids: Any) -> CurrentPowerSnapshot:
        requested = _parse_time(timestamp, self.timezone_name)
        _require(requested == self.snapshot_value.time,
                 "当前状态时间与预测起点不一致")
        requested_units = tuple(unit_ids)
        missing = [
            unit_id for unit_id in requested_units
            if unit_id not in self.snapshot_value.unit_power_W
        ]
        _require(
            not missing,
            "未来任务单机缺少当前功率快照: " + ", ".join(sorted(missing)),
        )
        return self.snapshot_value


def _current_snapshot(
    request: dict,
    model_document: dict,
    task_unit_ids: list[str],
    *,
    timezone_name: str,
    v_soc_curve: dict | None,
    design_params: dict | None,
) -> CurrentPowerSnapshot:
    current = request.get("current_state")
    _require(isinstance(current, dict), "current_state 必须为对象")
    start = _parse_time(request.get("time"), timezone_name)
    state_time = _parse_time(current.get("time", request.get("time")),
                             timezone_name)
    _require(state_time == start,
             "current_state.time 必须等于预测 time")
    _require(start.second == 0 and start.microsecond == 0,
             "time/current_state.time 必须为整分钟")
    total_load = current.get("total_load_W")
    _require(isinstance(total_load, (int, float))
             and not isinstance(total_load, bool)
             and math.isfinite(float(total_load))
             and float(total_load) >= 0,
             "current_state.total_load_W 必须为非负有限数")
    raw_unit_power = current.get("task_unit_power_W")
    _require(isinstance(raw_unit_power, dict),
             "current_state.task_unit_power_W 必须为对象")
    models = model_document["models"]
    unit_power = {}
    for unit_id, value in raw_unit_power.items():
        _require(unit_id in models,
                 f"current_state.task_unit_power_W 引用未知单机: {unit_id}")
        _require(isinstance(value, (int, float))
                 and not isinstance(value, bool)
                 and math.isfinite(float(value))
                 and float(value) >= 0,
                 f"current_state.task_unit_power_W[{unit_id}] 必须为非负有限数")
        unit_power[unit_id] = float(value)
    missing = [
        unit_id for unit_id in task_unit_ids if unit_id not in unit_power
    ]
    _require(
        not missing,
        "未来任务单机缺少当前实测功率，不能推导背景负载: "
        + ", ".join(sorted(missing)),
    )
    background = float(total_load) - sum(
        unit_power[unit_id] for unit_id in task_unit_ids)
    _require(background >= -1e-9,
             "当前总负载小于任务单机当前功率之和")

    battery_soc_value = current.get("battery_soc")
    battery_voltage_value = current.get("battery_voltage_V")
    soc_points = _load_soc_points(v_soc_curve)
    battery_soc = None
    if battery_soc_value is not None:
        battery_soc = _normalize_soc(battery_soc_value)
        if battery_voltage_value is not None:
            battery_voltage = float(battery_voltage_value)
        else:
            battery_voltage = _soc_to_voltage(battery_soc, soc_points)
            _require(battery_voltage is not None,
                     "仅提供 battery_soc 时，为输出电池电压必须提供 V-SOC 曲线")
    else:
        _require(
            isinstance(battery_voltage_value, (int, float))
            and not isinstance(battery_voltage_value, bool)
            and math.isfinite(float(battery_voltage_value))
            and float(battery_voltage_value) > 0,
            "current_state 必须提供 battery_soc 或正的 battery_voltage_V",
        )
        battery_voltage = float(battery_voltage_value)
    _require(math.isfinite(battery_voltage) and battery_voltage > 0,
             "电池电压必须为正有限数")

    bus_voltage = current.get("bus_voltage_V")
    if bus_voltage is None:
        bus_voltage = battery_voltage
        if design_params and design_params.get("bus_nominal_V") is not None:
            bus_voltage = float(design_params["bus_nominal_V"])
    _require(isinstance(bus_voltage, (int, float))
             and not isinstance(bus_voltage, bool)
             and math.isfinite(float(bus_voltage))
             and float(bus_voltage) > 0,
             "current_state.bus_voltage_V 必须为正有限数")
    telemetry_phase = current.get("telemetry_phase", "未用于未来相位判定")
    provenance = {
        "provider": "StaticCurrentStateProvider",
        "source": "advanced_request.current_state",
        "selected_time": start.isoformat(),
        "timezone": timezone_name,
        "telemetry_phase_used_for_future_geometry": False,
        "input_provenance": current.get("provenance", {}),
    }
    return CurrentPowerSnapshot(
        time=start,
        battery_voltage_V=battery_voltage,
        bus_voltage_V=float(bus_voltage),
        total_load_W=float(total_load),
        phase=str(telemetry_phase),
        unit_power_W=unit_power,
        missing_unit_power_W={},
        provenance=provenance,
        battery_soc=battery_soc,
    )


def _task_unit_ids(request: dict) -> list[str]:
    prediction = request.get("prediction")
    _require(isinstance(prediction, dict), "prediction 必须为对象")
    _require("phase_segments" not in prediction,
             "进阶入口不接收手填 prediction.phase_segments；"
             "未来光照由轨道/太阳配置自动计算")
    tasks = prediction.get("tasks", [])
    _require(isinstance(tasks, list), "prediction.tasks 必须为列表")
    result = set()
    for index, task in enumerate(tasks):
        _require(isinstance(task, dict), f"prediction.tasks[{index}] 必须为对象")
        unit = task.get("unit")
        units = task.get("units")
        _require((unit is None) != (units is None),
                 f"prediction.tasks[{index}] 必须且只能提供 unit 或 units")
        if unit is not None:
            _require(isinstance(unit, str) and unit,
                     f"prediction.tasks[{index}].unit 必须为非空字符串")
            result.add(unit)
        elif isinstance(units, str):
            result.add(units)
        else:
            _require(isinstance(units, list) and units,
                     f"prediction.tasks[{index}].units 必须为非空列表或字符串")
            _require(all(isinstance(value, str) and value for value in units),
                     f"prediction.tasks[{index}].units 含无效单机 ID")
            result.update(units)
    return sorted(result)


def _merge_solar_profile(
    timeline: pd.DataFrame,
    profile: pd.DataFrame,
) -> pd.DataFrame:
    _require(not timeline.empty, "预测时间线为空")
    _require(not profile.empty, "轨道/太阳 profile 为空")
    result = timeline.copy()
    profile = profile.copy()
    profile["start"] = pd.to_datetime(profile["start"], errors="coerce")
    profile["end"] = pd.to_datetime(profile["end"], errors="coerce")
    _require(not profile[["start", "end"]].isna().any().any(),
             "轨道/太阳 profile 含无效时间")
    profile_start_ns = np.asarray(
        [value.value for value in profile["start"]], dtype=np.int64)
    profile_starts = profile["start"].tolist()
    profile_ends = profile["end"].tolist()
    detail_columns = [
        "phase",
        "phase_start",
        "phase_end",
        "sun_illumination_fraction",
        "sun_illumination_fraction_start",
        "sun_illumination_fraction_end",
        "sun_illumination_fraction_min",
        "sun_illumination_fraction_max",
        "solar_array_dc_mpp_power_W",
        "solar_array_bus_available_power_W",
    ]
    for column in detail_columns:
        result[column] = None
    for index, row in result.iterrows():
        stamp = pd.Timestamp(row["t_start"])
        stamp_ns = pd.Timestamp(stamp).value
        profile_index = int(np.searchsorted(
            profile_start_ns, stamp_ns, side="right")) - 1
        if profile_index < 0 or stamp >= profile_ends[profile_index]:
            raise UnitPowerModelError(
                f"轨道/太阳 profile 未覆盖 {stamp.isoformat()}")
        for column in detail_columns:
            result.at[index, column] = profile.iloc[profile_index][column]
    return result


def _augment_timeline(
    timeline: pd.DataFrame,
    summary: dict,
    profile: pd.DataFrame,
    task_unit_ids: list[str],
) -> pd.DataFrame:
    frame = _merge_solar_profile(timeline, profile)
    assumptions = summary["assumptions"]
    capacity_Ah = float(assumptions["battery_capacity_Ah"])
    nominal_voltage = float(assumptions["nominal_voltage_V"])
    eta_charge = float(assumptions["eta_charge"])
    eta_discharge = float(assumptions["eta_discharge"])
    soc_floor = float(assumptions["soc_floor"])
    capacity_kWh = capacity_Ah * nominal_voltage / 1000.0
    duration_h = frame["duration_s"].astype(float) / 3600.0
    frame["phase"] = frame["phase"].fillna(frame["lighting_phase"]
                                            if "lighting_phase" in frame
                                            else "unknown")
    frame["lighting_phase"] = frame["phase"]
    for suffix in ("start", "end"):
        soc = frame[f"soc_{suffix}"].astype(float)
        frame[f"remaining_{suffix}_Ah"] = soc * capacity_Ah
        frame[f"remaining_{suffix}_nominal_kWh"] = soc * capacity_kWh
        frame[f"available_to_soc_floor_{suffix}_Ah"] = (
            (soc - soc_floor).clip(lower=0.0) * capacity_Ah)
        frame[f"available_to_soc_floor_{suffix}_nominal_kWh"] = (
            (soc - soc_floor).clip(lower=0.0) * capacity_kWh)
    frame["battery_charge_input_bus_W"] = (
        frame["battery_charge_bus_W"].astype(float))
    frame["battery_charge_to_storage_W"] = (
        frame["battery_charge_input_bus_W"] * eta_charge)
    frame["battery_discharge_from_storage_W"] = (
        frame["battery_discharge_stored_W"].astype(float))
    frame["battery_discharge_to_bus_W"] = (
        frame["battery_discharge_from_storage_W"] * eta_discharge)
    frame["battery_net_to_storage_W"] = (
        frame["battery_charge_to_storage_W"]
        - frame["battery_discharge_from_storage_W"]
    )
    frame["solar_bus_available_energy_step_kWh"] = (
        frame["solar_power_uncapped_W"].astype(float) * duration_h / 1000.0)
    frame["solar_to_load_energy_step_kWh"] = (
        np.minimum(
            frame["solar_power_W"].astype(float),
            frame["total_load_W"].astype(float),
        ) * duration_h / 1000.0
    )
    frame["battery_to_load_energy_step_kWh"] = np.minimum(
        np.maximum(
            frame["total_load_W"].astype(float)
            - frame["solar_power_W"].astype(float),
            0.0,
        ),
        frame["battery_discharge_to_bus_W"].astype(float),
    ) * duration_h / 1000.0
    frame["bus_supply_capability_step_kWh"] = (
        frame["solar_to_load_energy_step_kWh"]
        + frame["battery_to_load_energy_step_kWh"]
    )
    frame["solar_surplus_to_battery_input_energy_step_kWh"] = (
        np.maximum(
            frame["solar_power_W"].astype(float)
            - frame["total_load_W"].astype(float),
            0.0,
        ) * duration_h / 1000.0
    )
    for unit_id in task_unit_ids:
        source = f"P_{unit_id}_W"
        _require(source in frame.columns,
                 f"核心时间线缺少单机功率列 {source}")
        frame[f"unit_power_{unit_id}_W"] = frame[source].astype(float)
    drop_columns = [
        column for column in frame.columns
        if column.startswith("P_") and column.endswith("_W")
    ]
    frame = frame.drop(columns=drop_columns)
    first = [
        "t_start",
        "t_end",
        "duration_s",
        "lighting_phase",
        "phase_start",
        "phase_end",
        "sun_illumination_fraction",
        "sun_illumination_fraction_start",
        "sun_illumination_fraction_end",
        "solar_array_dc_mpp_power_W",
        "solar_array_bus_available_power_W",
        "solar_power_W",
        "battery_charge_input_bus_W",
        "battery_charge_to_storage_W",
        "battery_discharge_from_storage_W",
        "battery_discharge_to_bus_W",
        "battery_net_to_storage_W",
        "soc_start",
        "soc_end",
        "remaining_start_Ah",
        "remaining_end_Ah",
        "remaining_start_nominal_kWh",
        "remaining_end_nominal_kWh",
        "available_to_soc_floor_start_Ah",
        "available_to_soc_floor_end_Ah",
        "available_to_soc_floor_start_nominal_kWh",
        "available_to_soc_floor_end_nominal_kWh",
        "background_load_W",
        "unit_load_W",
        "total_load_W",
        "solar_to_load_energy_step_kWh",
        "battery_to_load_energy_step_kWh",
        "bus_supply_capability_step_kWh",
    ]
    first = list(dict.fromkeys(
        [column for column in first if column in frame.columns]
        + [column for column in frame.columns
           if column.startswith("unit_power_")]))
    remaining = [column for column in frame.columns if column not in first]
    return frame[first + remaining]


def _phase_duration_summary(phase_segments: list[dict]) -> dict:
    result = {}
    for segment in phase_segments:
        phase = str(segment["phase"])
        seconds = (
            pd.Timestamp(segment["end"]) - pd.Timestamp(segment["start"])
        ).total_seconds()
        result[phase] = result.get(phase, 0.0) + seconds
    return {
        phase: {
            "seconds": round(seconds, 6),
            "minutes": round(seconds / 60.0, 6),
        }
        for phase, seconds in sorted(result.items())
    }


def _advanced_summary(
    summary: dict,
    frame: pd.DataFrame,
    provider: OrbitalSolarPowerProvider,
    request: dict,
    *,
    task_unit_ids: list[str],
    orbit_config_reference: str | Path | None,
) -> dict:
    result = dict(summary)
    model = provider.model
    eps = float(model.shadow["phase_epsilon"])
    duration_h = frame["duration_s"].astype(float) / 3600.0
    shadow_fraction = (
        1.0 - frame["sun_illumination_fraction"].astype(float).clip(0.0, 1.0))
    shadow_load_kWh = float((
        frame["total_load_W"].astype(float) * shadow_fraction * duration_h
    ).sum() / 1000.0)
    solar_dc_kWh = float((
        frame["solar_array_dc_mpp_power_W"].astype(float)
        * duration_h
    ).sum() / 1000.0)
    solar_bus_available_kWh = float((
        frame["solar_array_bus_available_power_W"].astype(float)
        * duration_h
    ).sum() / 1000.0)
    charge_to_storage_kWh = float((
        frame["battery_charge_to_storage_W"].astype(float)
        * duration_h
    ).sum() / 1000.0)
    discharge_to_bus_kWh = float((
        frame["battery_discharge_to_bus_W"].astype(float)
        * duration_h
    ).sum() / 1000.0)
    result["schema_version"] = OUTPUT_SCHEMA_VERSION
    result["model_version"] = MODEL_VERSION
    result["input_contract"] = {
        "schema_version": ADVANCED_SCHEMA_VERSION,
        "user_inputs": [
            "current_state",
            "prediction.end",
            "prediction.step_seconds",
            "prediction.tasks",
            "orbit_solar_config",
            "unit_power_model",
            "battery_and_v_soc_config",
        ],
        "phase_source": "automatic conical umbra/penumbra geometry",
        "phase_segments_user_supplied": False,
        "task_semantics": (
            "run_mode applies on [start,end); after_mode applies from end "
            "until the next task for that unit or prediction end; omitted "
            "after_mode restores the current-state unit power"),
        "time_semantics": (
            "timezone-aware start-inclusive/end-exclusive window; minute-aligned "
            "inputs and 60-second-multiple output steps"),
    }
    result["initial_state"]["soc_source"] = (
        "current_state_battery_soc"
        if request["current_state"].get("battery_soc") is not None
        else "current_state_battery_voltage_mapped_by_v_soc_curve"
    )
    result["initial_state"]["battery_voltage_V"] = (
        request["current_state"].get("battery_voltage_V")
        if request["current_state"].get("battery_voltage_V") is not None
        else result["derived_state"].get("battery_voltage_V")
    )
    minimum_soc = float(result["minimum_state"]["soc"])
    minimum_time = pd.Timestamp(result["minimum_state"]["time"])
    min_capacity_Ah = float(result["assumptions"]["battery_capacity_Ah"])
    min_capacity_kWh = float(result["assumptions"]["nominal_energy_kWh"])
    min_soc_floor = float(result["assumptions"]["soc_floor"])
    min_available_soc = max(0.0, minimum_soc - min_soc_floor)
    first_start = pd.Timestamp(frame["t_start"].iloc[0])
    if minimum_time <= first_start:
        minimum_row = frame.iloc[0]
        min_illum = float(minimum_row.get(
            "sun_illumination_fraction_start",
            minimum_row["sun_illumination_fraction"]))
    else:
        matched = frame.loc[
            pd.to_datetime(frame["t_end"]) == minimum_time]
        minimum_row = (matched.iloc[0] if not matched.empty
                       else frame.iloc[-1])
        min_illum = float(minimum_row["sun_illumination_fraction"])
    result["minimum_state"].update({
        "available_to_soc_floor_Ah": min_available_soc * min_capacity_Ah,
        "available_to_soc_floor_nominal_kWh": (
            min_available_soc * min_capacity_kWh),
        "sun_illumination_fraction": min_illum,
        "lighting_phase": str(minimum_row["lighting_phase"]),
    })
    energy = result["energy"]
    energy.update({
        "solar_array_dc_mpp_kWh": round(solar_dc_kWh, 6),
        "solar_array_bus_available_kWh": round(
            solar_bus_available_kWh, 6),
        "solar_to_bus_accepted_kWh": energy.get(
            "solar_to_bus_accepted_kWh", energy["solar_to_bus_kWh"]),
        "solar_curtailed_kWh": energy.get("solar_curtailed_kWh", 0.0),
        "battery_charge_to_storage_kWh": round(
            charge_to_storage_kWh, 6),
        "battery_discharge_to_bus_kWh": round(
            discharge_to_bus_kWh, 6),
        "battery_net_storage_change_kWh": round(
            charge_to_storage_kWh - float(
                energy["battery_discharge_stored_kWh"]), 6),
        "shadow_load_kWh": round(shadow_load_kWh, 6),
        "sunlit_load_kWh": round(
            max(0.0, float(energy["load_kWh"]) - shadow_load_kWh), 6),
        "unserved_energy_at_floor_kWh":
            energy["unserved_energy_at_floor_kWh"],
    })
    result["phase_summary"] = {
        "duration": _phase_duration_summary(provider.last_phase_segments),
        "transition_count": len(provider.last_transitions),
        "shadow_model": model.shadow["model"],
        "shadow_model_limits": (
            "angular disc overlap with uniform whole-array penumbra scaling; "
            "no limb darkening, refraction or cell-level shadow map"),
    }
    result["derived_state"]["phase_segments"] = provider.last_phase_segments
    result["derived_state"]["future_phase_source"] = (
        "orbital_solar_power automatic geometry")
    result["derived_state"]["current_telemetry_phase_used"] = False
    result["orbit_summary"] = {
        "frame": model.frame,
        "orbit_type": model.orbit["type"],
        "orbit_period_s": round(model.orbit["period_s"], 6),
        "sun_model": model.sun_config["type"],
        "attitude_mode": model.attitude["mode"],
        "phase_transitions": provider.last_transitions,
        "array_count": len(model.arrays),
        "array_total_area_m2": round(sum(
            item["area_m2"] for item in model.arrays), 6),
        "solar_arrays": [{
            "id": item["id"],
            "area_m2": item["area_m2"],
            "cell_efficiency": item["cell_efficiency"],
            "packing_factor": item["packing_factor"],
            "optical_transmission": item["optical_transmission"],
            "mismatch_factor": item["mismatch_factor"],
            "temperature_factor": item["temperature_factor"],
            "degradation_factor": item["degradation_factor"],
            "mppt_efficiency": item["mppt_efficiency"],
            "wiring_efficiency": item["wiring_efficiency"],
            "bus_transfer_efficiency":
                item["bus_transfer_efficiency"],
        } for item in model.arrays],
        "calibration": model.calibration,
    }
    result["curves"] = {
        "battery_capacity": {
            "soc": ["soc_start", "soc_end"],
            "remaining_Ah": ["remaining_start_Ah", "remaining_end_Ah"],
            "remaining_nominal_kWh": [
                "remaining_start_nominal_kWh",
                "remaining_end_nominal_kWh",
            ],
        },
        "available_energy": {
            "battery_to_soc_floor_Ah": [
                "available_to_soc_floor_start_Ah",
                "available_to_soc_floor_end_Ah",
            ],
            "battery_to_soc_floor_nominal_kWh": [
                "available_to_soc_floor_start_nominal_kWh",
                "available_to_soc_floor_end_nominal_kWh",
            ],
            "per_step_supply": [
                "solar_to_load_energy_step_kWh",
                "battery_to_load_energy_step_kWh",
                "bus_supply_capability_step_kWh",
            ],
        },
        "unit_power": {
            unit_id: f"unit_power_{unit_id}_W"
            for unit_id in task_unit_ids
        },
    }
    result["power_path_contract"] = {
        "solar_array_dc_mpp_power_W":
            "array terminal ideal MPP before converter losses",
        "solar_array_bus_available_power_W":
            "ideal MPP after configured efficiency chain, before bus policy",
        "solar_power_W":
            "power accepted toward bus/load after load-following cap if configured",
        "battery_charge_input_bus_W":
            "bus-side charge input before charge efficiency",
        "battery_charge_to_storage_W":
            "storage-side accepted charge after charge efficiency",
        "battery_discharge_from_storage_W":
            "storage-side decrease before discharge efficiency",
        "battery_discharge_to_bus_W":
            "bus-side discharge contribution after discharge efficiency",
    }
    result["provenance"].update({
        "orbit_solar_config": (
            str(Path(orbit_config_reference).resolve())
            if isinstance(orbit_config_reference, (str, Path))
            else "inline"),
        "orbit_solar_config_sha256": provider.config_sha256,
        "advanced_forecast_code_sha256": sha256_file(Path(__file__).resolve()),
        "unit_power_model_runtime_code_sha256": sha256_file(
            Path(__file__).resolve().parent / "unit_power_model.py"),
        "orbital_solar_power_code_sha256": sha256_file(
            Path(__file__).resolve().parent / "orbital_solar_power.py"),
        "calibration_source_file": model.calibration["source_file"],
        "calibration_source_file_sha256":
            model.calibration["source_file_sha256"],
    })
    result["evidence"].update({
        "orbit_input_status": (
            "configuration-driven two-body Keplerian planning propagation; "
            "no operational ephemeris or manoeuvre model"),
        "solar_geometry_status": (
            "analytic low-precision Sun direction or configured fixed Sun "
            "vector; Earth conical umbra/penumbra approximated by angular "
            "disc overlap"),
        "solar_array_model_status": (
            "config-driven irradiance x incidence x area x efficiency and "
            "loss factors at an ideal MPP; not a flight-qualified array model"),
        "solar_array_calibration_status": (
            f"mode={model.calibration['mode']}, "
            f"factor={model.calibration['factor']}"),
        "battery_model_status": (
            "rated-capacity x nominal-voltage bookkeeping with configured "
            "charge/discharge efficiency, SOC floor and ceiling limits; "
            "not an independent in-orbit SOC validation"),
        "phase_source_status": (
            "automatic future sunlight/eclipse geometry; current telemetry "
            "phase is retained as context only"),
    })
    not_modeled = result["evidence"].get("not_modeled", [])
    not_modeled = [
        item for item in not_modeled
        if item not in {
            "solar-array incidence and MPPT/S3R operating point",
            "temperature-dependent battery capacity",
            "unlisted loads not included in background_load",
            "unlisted load changes: background load is held constant at snapshot",
        }
    ]
    not_modeled.extend([
        "Earth oblateness, drag, third-body perturbation and manoeuvre dynamics",
        "atmospheric refraction, limb darkening and finite solar-disc detail",
        "spatially resolved cell-level partial shadowing and bypass diodes",
        "dynamic MPPT I-V curve, converter transients and S3R operating point",
        "temperature-dependent battery capacity, hysteresis, rate effects and SOH",
        "unlisted background-load changes; background load is constant at snapshot",
    ])
    result["evidence"]["not_modeled"] = list(dict.fromkeys(not_modeled))
    new_warnings = [
        "未来光照由轨道/太阳几何自动计算，未使用当前遥测相位外推",
        "半影按整阵均匀光照分数缩放；未建模电池片级遮挡和旁路二极管",
        "太阳阵效率链为配置参数；定轨/光照/阵列参数仍需设计或在轨标定",
    ]
    new_warnings.extend(provider.warnings)
    result["warnings"] = list(dict.fromkeys(
        list(result.get("warnings", [])) + new_warnings))
    if result["status"] == "completed":
        result["status"] = "completed_with_warnings"
    result["outputs"] = {
        "timeline_csv": "advanced_forecast_timeline.csv",
        "summary_json": "advanced_forecast_summary.json",
        "curves_html": "advanced_forecast_curves.html",
    }
    return _json_safe(result)


def forecast_future_energy(
    request: str | Path | dict,
    model_document: str | Path | dict,
    orbit_solar_config: str | Path | dict,
    *,
    v_soc_curve: str | Path | dict,
    design_params: str | Path | dict,
    orbit_config_path: str | Path | None = None,
) -> tuple[pd.DataFrame, dict, OrbitalSolarPowerProvider]:
    """Run the advanced future-energy forecast and return curves/summary."""
    request_reference = request
    request = _read_json(request) if isinstance(request, (str, Path)) else request
    _require(isinstance(request, dict), "进阶预测请求必须为 JSON 对象")
    _require(request.get("schema_version") == ADVANCED_SCHEMA_VERSION,
             f"进阶预测请求 schema_version 必须为 {ADVANCED_SCHEMA_VERSION}")
    model_reference = model_document
    model_document = _load_model_document(model_document)
    satellite_id = request.get("satellite_id")
    _require(isinstance(satellite_id, str) and satellite_id,
             "进阶预测请求缺少 satellite_id")
    _require(model_document.get("satellite_id") == satellite_id,
             "模型 satellite_id 与请求不一致")
    timezone_name = request.get(
        "timezone", model_document.get("timezone", "Asia/Shanghai"))
    _require(isinstance(timezone_name, str) and timezone_name,
             "timezone 必须为非空字符串")
    start = _parse_time(request.get("time"), timezone_name)
    _require(start.second == 0 and start.microsecond == 0,
             "time 必须为整分钟")
    prediction = request.get("prediction")
    _require(isinstance(prediction, dict), "prediction 必须为对象")
    end = _parse_time(prediction.get("end"), timezone_name)
    _require(end.second == 0 and end.microsecond == 0,
             "prediction.end 必须为整分钟")
    _require(start < end, "time 必须早于 prediction.end")
    step_seconds = prediction.get("step_seconds", 60)
    _require(isinstance(step_seconds, int)
             and not isinstance(step_seconds, bool)
             and 60 <= step_seconds <= 3600
             and step_seconds % 60 == 0,
             "prediction.step_seconds 必须为 60 的整数倍且不超过 3600")
    task_unit_ids = _task_unit_ids(request)
    curve = (_read_json(v_soc_curve)
             if isinstance(v_soc_curve, (str, Path)) else v_soc_curve)
    design = (_read_json(design_params)
              if isinstance(design_params, (str, Path)) else design_params)
    snapshot = _current_snapshot(
        request, model_document, task_unit_ids,
        timezone_name=timezone_name,
        v_soc_curve=curve,
        design_params=design,
    )
    provider = OrbitalSolarPowerProvider(
        orbit_solar_config,
        timezone_name=timezone_name,
        config_path=orbit_config_path,
    )
    _require(provider.model.satellite_id == satellite_id,
             "轨道/太阳配置 satellite_id 与请求不一致")
    internal_request = {
        "time": request["time"],
        "timezone": timezone_name,
        "prediction": {
            "end": prediction["end"],
            "step_seconds": step_seconds,
            "tasks": prediction.get("tasks", []),
        },
        "assumptions": request.get("assumptions", {}),
    }
    timeline, summary = forecast_from_plan(
        internal_request,
        model_reference,
        StaticCurrentStateProvider(snapshot, timezone_name),
        v_soc_curve=curve,
        design_params=design,
        solar_provider=provider,
    )
    augmented = _augment_timeline(
        timeline, summary, provider.last_profile, task_unit_ids)
    result = _advanced_summary(
        summary, augmented, provider, request,
        task_unit_ids=task_unit_ids,
        orbit_config_reference=(orbit_config_path
                                if orbit_config_path is not None
                                else orbit_solar_config),
    )
    result["provenance"]["request_file"] = (
        str(Path(request_reference).resolve())
        if isinstance(request_reference, (str, Path)) else None)
    result["provenance"]["request_file_sha256"] = (
        sha256_file(request_reference)
        if isinstance(request_reference, (str, Path)) else None)
    if result["provenance"].get("model_file"):
        result["provenance"]["model_file"] = str(
            Path(result["provenance"]["model_file"]).resolve())
    return augmented, result, provider


def _downsample(frame: pd.DataFrame, maximum: int = 1200) -> pd.DataFrame:
    if len(frame) <= maximum:
        return frame
    indices = np.linspace(0, len(frame) - 1, maximum).round().astype(int)
    return frame.iloc[np.unique(indices)]


def _svg_chart(
    frame: pd.DataFrame,
    title: str,
    series: list[tuple[str, str]],
    *,
    y_unit: str,
    shade_illumination: bool = True,
) -> str:
    source = _downsample(frame)
    if source.empty:
        return "<p>无可绘制数据。</p>"
    times = pd.to_datetime(source["t_start"], errors="raise")
    x_seconds = (
        (times - times.iloc[0]).dt.total_seconds().to_numpy(dtype=float))
    width, height = 1040, 300
    left, right, top, bottom = 78, 22, 34, 54
    plot_width = width - left - right
    plot_height = height - top - bottom
    values = []
    for column, _ in series:
        values.extend(pd.to_numeric(
            source[column], errors="coerce").dropna().tolist())
    if not values:
        return "<p>无可绘制数据。</p>"
    minimum = min(0.0, min(values))
    maximum = max(values)
    if maximum <= minimum:
        maximum = minimum + 1.0
    padding = (maximum - minimum) * 0.08
    minimum -= padding
    maximum += padding

    def sx(values_array: np.ndarray) -> np.ndarray:
        denominator = max(float(x_seconds[-1]), 1.0)
        return left + values_array / denominator * plot_width

    def sy(values_array: np.ndarray) -> np.ndarray:
        return top + (maximum - values_array) / (
            maximum - minimum) * plot_height

    colors = ["#1976d2", "#d35400", "#00897b", "#8e24aa", "#c2185b",
              "#455a64", "#f9a825"]
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{html.escape(title)}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
    ]
    if shade_illumination and "sun_illumination_fraction" in source:
        fractions = pd.to_numeric(
            source["sun_illumination_fraction"], errors="coerce").fillna(0)
        starts = sx(x_seconds)
        ends = np.r_[starts[1:], left + plot_width]
        for x0, x1, fraction in zip(starts, ends, fractions):
            if fraction < 0.999:
                opacity = 0.10 if fraction > 0.001 else 0.16
                parts.append(
                    f'<rect x="{x0:.2f}" y="{top}" '
                    f'width="{max(0.0, x1 - x0):.2f}" '
                    f'height="{plot_height}" fill="#263238" '
                    f'opacity="{opacity}"/>')
    parts.extend([
        f'<line x1="{left}" y1="{top + plot_height}" '
        f'x2="{left + plot_width}" y2="{top + plot_height}" '
        'stroke="#455a64" stroke-width="1"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" '
        f'y2="{top + plot_height}" stroke="#455a64" stroke-width="1"/>',
        f'<text x="{left}" y="22" font-size="18" font-weight="600" '
        f'fill="#263238">{html.escape(title)}</text>',
        f'<text x="8" y="{top + plot_height / 2}" font-size="12" '
        f'fill="#455a64" transform="rotate(-90 8 '
        f'{top + plot_height / 2})">{html.escape(y_unit)}</text>',
    ])
    for tick in range(5):
        fraction = tick / 4
        value = maximum - fraction * (maximum - minimum)
        y = top + fraction * plot_height
        parts.append(
            f'<line x1="{left}" y1="{y:.2f}" '
            f'x2="{left + plot_width}" y2="{y:.2f}" '
            'stroke="#eceff1" stroke-width="1"/>')
        parts.append(
            f'<text x="{left - 8}" y="{y + 4:.2f}" '
            f'font-size="11" text-anchor="end" fill="#546e7a">'
            f'{value:.4g}</text>')
    for tick in range(5):
        fraction = tick / 4
        x = left + fraction * plot_width
        time_value = times.iloc[0] + (
            times.iloc[-1] - times.iloc[0]) * fraction
        parts.append(
            f'<text x="{x:.2f}" y="{height - 20}" font-size="11" '
            f'text-anchor="middle" fill="#546e7a">'
            f'{time_value.strftime("%m-%d %H:%M")}</text>')
    legend_y = top + 12
    for index, (column, label) in enumerate(series):
        y_values = pd.to_numeric(
            source[column], errors="coerce").to_numpy(dtype=float)
        valid = np.isfinite(y_values)
        if valid.sum() == 0:
            continue
        points = " ".join(
            f"{x:.2f},{y:.2f}"
            for x, y in zip(
                sx(x_seconds[valid]), sy(y_values[valid]))
        )
        color = colors[index % len(colors)]
        parts.append(
            f'<polyline points="{points}" fill="none" '
            f'stroke="{color}" stroke-width="2" '
            'vector-effect="non-scaling-stroke"/>')
        legend_x = left + 8 + index * 190
        parts.append(
            f'<line x1="{legend_x}" y1="{legend_y}" '
            f'x2="{legend_x + 28}" y2="{legend_y}" '
            f'stroke="{color}" stroke-width="3"/>')
        parts.append(
            f'<text x="{legend_x + 34}" y="{legend_y + 4}" '
            f'font-size="12" fill="#37474f">{html.escape(label)}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def render_advanced_html(
    timeline: pd.DataFrame,
    summary: dict,
    *,
    satellite_id: str,
    title: str = "PBE 进阶未来能源预测",
) -> str:
    """Render an offline HTML report with inline SVG curves."""
    unit_series = [
        (column, column.removeprefix("unit_power_").removesuffix("_W"))
        for column in timeline.columns
        if column.startswith("unit_power_")
    ][:6]
    charts = [
        _svg_chart(
            timeline,
            "电池 SOC 与剩余标称电量",
            [
                ("soc_end", "SOC end"),
                ("available_to_soc_floor_end_nominal_kWh",
                 "可用到 SOC floor (kWh)"),
            ],
            y_unit="SOC / kWh",
        ),
        _svg_chart(
            timeline,
            "太阳阵与电池母线功率",
            [
                ("solar_array_bus_available_power_W", "阵列母线可用 W"),
                ("battery_charge_input_bus_W", "电池充电输入 W"),
                ("battery_discharge_to_bus_W", "电池放电到母线 W"),
            ],
            y_unit="W",
        ),
        _svg_chart(
            timeline,
            "整星负载与任务单机功率",
            [
                ("total_load_W", "总负载"),
                ("background_load_W", "背景负载"),
                *unit_series,
            ],
            y_unit="W",
        ),
        _svg_chart(
            timeline,
            "单步可用供能分解",
            [
                ("solar_to_load_energy_step_kWh", "太阳直供负载"),
                ("battery_to_load_energy_step_kWh", "电池供负载"),
                ("bus_supply_capability_step_kWh", "合计可用"),
            ],
            y_unit="kWh/step",
        ),
    ]
    transitions = summary.get("orbit_summary", {}).get(
        "phase_transitions", [])
    transition_rows = "".join(
        "<tr>"
        f"<td>{html.escape(item['time'])}</td>"
        f"<td>{html.escape(item['from'])} → {html.escape(item['to'])}</td>"
        f"<td>{item['resolution_seconds']:.1f} s</td>"
        "</tr>"
        for item in transitions
    ) or '<tr><td colspan="3">窗口内无相位切换</td></tr>'
    unit_rows = "".join(
        f"<tr><td>{html.escape(unit_id)}</td>"
        f"<td>{energy:.6f}</td></tr>"
        for unit_id, energy in summary["energy"]["unit_energy_kWh"].items()
    ) or '<tr><td colspan="2">无任务单机</td></tr>'
    initial = summary["initial_state"]
    target = summary["target_end_state"]
    minimum = summary["minimum_state"]
    energy = summary["energy"]
    status = html.escape(summary["status"])
    warning_items = "".join(
        f"<li>{html.escape(item)}</li>" for item in summary["warnings"])
    description = (
        f"卫星 {satellite_id}；窗口 {summary['window']['start']} 至 "
        f"{summary['window']['end']}；模型 {summary['model_version']}"
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body {{ margin: 0; font-family: "Segoe UI", "Microsoft YaHei", sans-serif;
       color: #263238; background: #f5f7f8; }}
main {{ max-width: 1180px; margin: 0 auto; padding: 28px; }}
h1 {{ margin: 0 0 8px; font-size: 28px; }}
h2 {{ margin-top: 32px; font-size: 20px; }}
.meta {{ color: #546e7a; }}
.cards {{ display: grid; grid-template-columns: repeat(4, 1fr);
          gap: 14px; margin: 22px 0; }}
.card {{ background: white; padding: 16px; border-radius: 10px;
         box-shadow: 0 2px 12px rgba(38,50,56,.08); }}
.card b {{ display: block; font-size: 12px; color: #607d8b;
           font-weight: 500; margin-bottom: 8px; }}
.card span {{ font-size: 22px; font-weight: 650; }}
section {{ background: white; padding: 18px; border-radius: 10px;
           margin: 18px 0; box-shadow: 0 2px 12px rgba(38,50,56,.06); }}
svg {{ width: 100%; height: auto; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border-bottom: 1px solid #eceff1; padding: 9px; text-align: left; }}
th {{ background: #eceff1; }}
.note {{ background: #fff8e1; border-left: 4px solid #f9a825;
         padding: 12px 14px; }}
</style>
</head>
<body>
<main>
<h1>{html.escape(title)}</h1>
<p class="meta">{html.escape(description)}。状态：<b>{status}</b>。</p>
<div class="note">
这是任务规划级物理/功率簿记结果，不是飞行级电池 SOC、整星物理闭合或在轨阵列标定结论。
阴影按圆锥本影/半影的角圆盘重叠近似，输出曲线为分钟对齐。
</div>
<div class="cards">
  <div class="card"><b>初始 SOC</b><span>{initial['soc']:.4f}</span></div>
  <div class="card"><b>结束 SOC</b><span>{target['soc']:.4f}</span></div>
  <div class="card"><b>最低 SOC</b><span>{minimum['soc']:.4f}</span></div>
  <div class="card"><b>未供电能</b><span>{energy['unserved_energy_at_floor_kWh']:.6f} kWh</span></div>
</div>
<section>
  <h2>证据与口径</h2>
  <p>{html.escape(summary['evidence']['orbit_input_status'])}</p>
  <p>{html.escape(summary['evidence']['solar_array_model_status'])}</p>
  <p>{html.escape(summary['evidence']['battery_model_status'])}</p>
</section>
{''.join(f'<section>{chart}</section>' for chart in charts)}
<section>
  <h2>光照相位转换</h2>
  <table><thead><tr><th>估计时刻</th><th>转换</th><th>搜索分辨率</th></tr></thead>
  <tbody>{transition_rows}</tbody></table>
</section>
<section>
  <h2>单机耗能汇总</h2>
  <table><thead><tr><th>单机 ID</th><th>耗能 kWh</th></tr></thead>
  <tbody>{unit_rows}</tbody></table>
</section>
<section>
  <h2>警告与边界</h2>
  <ul>{warning_items}</ul>
</section>
</main>
</body>
</html>
"""


def write_advanced_outputs(
    timeline: pd.DataFrame,
    summary: dict,
    output_dir: str | Path,
    *,
    title: str = "PBE 进阶未来能源预测",
) -> dict[str, Path]:
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    timeline_path = directory / "advanced_forecast_timeline.csv"
    summary_path = directory / "advanced_forecast_summary.json"
    html_path = directory / "advanced_forecast_curves.html"
    result = _json_safe(summary)
    result["outputs"] = {
        "timeline_csv": str(timeline_path),
        "summary_json": str(summary_path),
        "curves_html": str(html_path),
    }
    _atomic_write_frame(timeline, timeline_path)
    _atomic_write_text(
        summary_path,
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False),
    )
    _atomic_write_text(
        html_path,
        render_advanced_html(
            timeline, result,
            satellite_id=str(result["satellite_id"]),
            title=title,
        ),
    )
    return {
        "timeline_csv": timeline_path,
        "summary_json": summary_path,
        "curves_html": html_path,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True,
                        help="进阶预测输入 JSON")
    parser.add_argument("--models", type=Path, required=True,
                        help="单机功率模型 JSON")
    parser.add_argument("--orbit-config", type=Path, required=True,
                        help="轨道/姿态/太阳阵配置 JSON")
    parser.add_argument("--profile-dir", type=Path, required=True,
                        help="卫星配置目录（v_soc_curve/design_params）")
    parser.add_argument("--v-soc-curve", type=Path)
    parser.add_argument("--design-params", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--title", default="PBE 进阶未来能源预测")
    args = parser.parse_args(argv)
    v_soc_curve = args.v_soc_curve or args.profile_dir / "v_soc_curve.json"
    design_params = args.design_params or args.profile_dir / "design_params.json"
    timeline, summary, _ = forecast_future_energy(
        args.request,
        args.models,
        args.orbit_config,
        v_soc_curve=v_soc_curve,
        design_params=design_params,
        orbit_config_path=args.orbit_config,
    )
    outputs = write_advanced_outputs(
        timeline, summary, args.out_dir, title=args.title)
    print(
        f"完成 {summary['satellite_id']} {summary['window']['start']} -> "
        f"{summary['window']['end']}；最低 SOC={summary['minimum_state']['soc']:.6f}；"
        f"未供电={summary['energy']['unserved_energy_at_floor_kWh']:.6f} kWh"
    )
    for name, path in outputs.items():
        print(f"{name}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
