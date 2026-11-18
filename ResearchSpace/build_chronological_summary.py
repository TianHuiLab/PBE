#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a machine-readable summary for chronological power-model holdout."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd


TIMEZONE = "Asia/Shanghai"
SCHEMA_VERSION = "2.0"
METRIC_META = {
    "soc_abs_error_pp": ("条件目标 SOC 绝对误差", "pp"),
    "soc_signed_error_pp": ("条件目标 SOC 有符号误差", "pp"),
    "remaining_Ah_abs_error": ("剩余容量绝对误差", "Ah"),
    "solar_energy_abs_relative_error_pct": ("太阳能量绝对相对误差", "%"),
    "load_energy_abs_relative_error_pct": ("负载能量绝对相对误差", "%"),
}


def _read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def _model_training_summary(profile_root: Path, satellite_id: str) -> dict:
    model_dir = profile_root / "power_model"
    if satellite_id == "SCS-01-01":
        unit_path = model_dir / "unit_power_holdout_models.json"
        solar_path = model_dir / "batch_validation_holdout_solar_model.json"
    elif satellite_id == "YJ-3D":
        unit_path = model_dir / "physical_unit_holdout_models.json"
        solar_path = model_dir / "solar_power_model.json"
    else:
        raise ValueError(f"不支持的卫星: {satellite_id}")
    units = _read_json(unit_path)
    solar = _read_json(solar_path)
    split = units.get("training_split", {})
    solar_training = solar.get("training", {})
    solar_split = solar.get("training_split", {})
    return {
        "unit_model": {
            "path": str(unit_path.relative_to(profile_root)).replace("\\", "/"),
            "sha256": _sha256(unit_path),
            "model_counts": units.get("model_counts", {}),
            "source_rows": split.get("source_rows"),
            "retained_rows": split.get("retained_rows"),
            "excluded_rows": split.get("excluded_rows"),
            "time_start": units.get("created_from", {}).get("time_start"),
            "time_end": units.get("created_from", {}).get("time_end"),
            "excluded_date_count": len(split.get("excluded_dates", [])),
        },
        "solar_model": {
            "path": str(solar_path.relative_to(profile_root)).replace("\\", "/"),
            "sha256": _sha256(solar_path),
            "model_type": solar.get("model_type"),
            "selected_degree": solar.get("selected_degree"),
            "n_valid_training_samples": solar_training.get(
                "n_valid_sun_samples"
            ),
            "time_start": solar_training.get("time_start"),
            "time_end": solar_training.get("time_end"),
            "cv_rmse_W": solar.get("cross_validation", {}).get(
                "selected_rmse_W"
            ),
            "excluded_date_count": len(
                solar_split.get("excluded_dates", [])
            ),
        },
    }


def build_chronological_summary(profile_root: str | Path) -> dict:
    root = Path(profile_root).resolve()
    satellite_id = root.name
    model_dir = root / "power_model"
    testset_dir = root / "stage2_testset"
    split_path = model_dir / "chronological_split_summary.json"
    evaluation_path = testset_dir / "evaluation_summary.json"
    cases_path = testset_dir / "evaluation_cases.csv"
    for path in (split_path, evaluation_path, cases_path):
        if not path.is_file():
            raise FileNotFoundError(f"缺少时序验证输入: {path}")
    split = _read_json(split_path)
    evaluation = _read_json(evaluation_path)
    cases = pd.read_csv(cases_path)
    if satellite_id != split.get("satellite_id"):
        raise ValueError("卫星标识与切分摘要不一致")
    if split.get("split_protocol") != "chronological_holdout":
        raise ValueError("切分协议不是 chronological_holdout")

    metrics = {}
    for key, (label, unit) in METRIC_META.items():
        raw = evaluation.get("subsets", {}).get("all", {}).get(
            "metrics", {}
        ).get(key)
        if not raw:
            continue
        metrics[key] = {
            "label": label,
            "unit": unit,
            "n_cases": raw.get("n_cases"),
            "effective_dates": raw.get("effective_dates"),
            "mean": raw.get("window_equal_mean"),
            "median": raw.get("window_median"),
            "p95": raw.get("window_p95"),
            "bootstrap_95_ci": raw.get(
                "date_cluster_bootstrap", {}
            ) and [
                raw["date_cluster_bootstrap"].get("lower"),
                raw["date_cluster_bootstrap"].get("upper"),
            ],
        }

    case_rows = []
    for row in cases.to_dict(orient="records"):
        case_id = row.get("case_id")
        case_dir = testset_dir / "cases" / str(case_id)
        metadata_path = case_dir / "metadata.json"
        label_path = case_dir / "label.json"
        metadata = _read_json(metadata_path) if metadata_path.is_file() else {}
        label = _read_json(label_path) if label_path.is_file() else {}
        window = label.get("window") or {}
        solar_error = row.get("solar_energy_relative_error_pct")
        load_error = row.get("load_energy_relative_error_pct")
        case_rows.append({
            "case_id": case_id,
            "start": row.get("window_start") or window.get("start"),
            "end": row.get("window_end") or window.get("end"),
            "phase": row.get("phase"),
            "duration_minutes": (
                row.get("duration_minutes")
                or metadata.get("duration_minutes")
            ),
            "task_count": row.get("task_count"),
            "soc_signed_error_pp": row.get("soc_error_pp"),
            "solar_energy_abs_relative_error_pct": (
                abs(float(solar_error))
                if solar_error not in (None, "") else None
            ),
            "load_energy_abs_relative_error_pct": (
                abs(float(load_error))
                if load_error not in (None, "") else None
            ),
            "qc_status": row.get("qc_status"),
        })

    models = _model_training_summary(root, satellite_id)
    observed_soc = pd.to_numeric(
        cases.get("observed_target_soc_pct"), errors="coerce"
    ).dropna()
    quality_context = {
        "observed_target_soc_min_pct": (
            round(float(observed_soc.min()), 6)
            if not observed_soc.empty else None
        ),
        "observed_target_soc_max_pct": (
            round(float(observed_soc.max()), 6)
            if not observed_soc.empty else None
        ),
    }
    audit_path = model_dir / "stage2_audit.json"
    if audit_path.is_file():
        audit = _read_json(audit_path)
        non_saturated = audit.get("soc_saturation", {}).get(
            "observed_non_saturated", {}
        )
        quality_context["predicted_ceiling_count"] = (
            audit.get("soc_saturation", {}).get(
                "all", {}
            ).get("predicted_ceiling_count")
        )
        quality_context["observed_non_saturated_windows"] = (
            non_saturated.get("n_windows")
        )
    evidence_boundaries = [
        (
            "测试集为截止时间后的真实观测片段，缺失分钟不插值、不补零；"
            "指标只覆盖实际存在的观测"
        ),
        (
            "模型训练严格使用截止时间之前的数据；截止后日期全部从单机、"
            "太阳阵和任务模型拟合中排除"
        ),
        (
            (
                "SOC 是条件目标：三体01星来自 TMD019 与设计 V-SOC 曲线，"
                "不是独立硬件 SOC 真值"
                if satellite_id == "SCS-01-01" else
                "SOC 是条件目标：云尖3D星来自初始V-SOC锚点加 TMEA006 "
                "电池电流积分，不是独立硬件 SOC 真值"
            )
        ),
        (
            "测试窗口数量受截止后遥测时段、工况和连续片段约束，"
            "不能把当前误差外推为全季节或全寿命保证"
        ),
    ]
    observed_soc_max = quality_context["observed_target_soc_max_pct"]
    if observed_soc_max is not None and observed_soc_max >= 99.9:
        evidence_boundaries.append(
            "本次测试 SOC 接近满电端；低 SOC 误差主要反映满电饱和度，"
            "不能据此宣称正常剩余电量区间的预测精度已经验证"
        )
    summary = {
        "schema_version": SCHEMA_VERSION,
        "artifact": "chronological_power_model_holdout",
        "satellite_id": satellite_id,
        "generated_at": datetime.now(
            ZoneInfo(TIMEZONE)
        ).isoformat(timespec="seconds"),
        "protocol": {
            "name": "前面时间训练，后面时间测试",
            "split_protocol": split["split_protocol"],
            "cutoff": split["cutoff"],
            "train_rule": "train < cutoff",
            "test_rule": "test >= cutoff",
            "date_overlap_count": split["date_overlap_count"],
            "random_sampling": split["random_sampling"],
            "missing_policy": split["missing_policy"],
        },
        "periods": {
            "train_start": split["train_start"],
            "train_end_inclusive": split["train_end_inclusive"],
            "test_start": split["test_start"],
            "test_end_inclusive": split["test_end_inclusive"],
            "train_rows": split["train_rows"],
            "test_rows": split["test_rows"],
            "train_dates": split["train_dates"],
            "test_dates": split["test_dates"],
            "test_fraction_calendar": split["test_fraction_calendar"],
            "test_fraction_observed": split["test_fraction_observed"],
        },
        "models": models,
        "evaluation": {
            "n_cases": evaluation["subsets"]["all"]["n_cases"],
            "effective_dates": evaluation["subsets"]["all"][
                "effective_dates"
            ],
            "case_ids": evaluation["subsets"]["all"]["case_ids"],
            "phase_subsets": {
                key: {
                    "n_cases": evaluation["subsets"].get(key, {}).get(
                        "n_cases", 0
                    ),
                    "effective_dates": evaluation["subsets"].get(
                        key, {}
                    ).get("effective_dates", 0),
                }
                for key in ("sun", "eclipse")
            },
            "qc_clean_cases": evaluation["subsets"].get(
                "qc_clean", {}
            ).get("n_cases", 0),
            "metrics": metrics,
            "quality_context": quality_context,
        },
        "cases": case_rows,
        "artifacts": {
            "split": "power_model/validation_split.json",
            "split_summary": "power_model/chronological_split_summary.json",
            "evaluation_summary": "stage2_testset/evaluation_summary.json",
            "evaluation_cases": "stage2_testset/evaluation_cases.csv",
            "testset_manifest": "stage2_testset/manifest.json",
            "unit_training_manifest": "unit_training/manifest.json",
        },
        "evidence_boundaries": evidence_boundaries,
    }
    output = model_dir / "chronological_holdout_summary.json"
    _atomic_json(output, summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-dir", type=Path, required=True)
    args = parser.parse_args()
    summary = build_chronological_summary(args.profile_dir)
    print(json.dumps({
        "satellite_id": summary["satellite_id"],
        "cutoff": summary["protocol"]["cutoff"],
        "cases": summary["evaluation"]["n_cases"],
        "soc_mae_pp": summary["evaluation"]["metrics"].get(
            "soc_abs_error_pp", {}
        ).get("mean"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
