#!/usr/bin/env python3
"""Compare KMA live observation against 6 weather models and update calibrated weights.

- weights.json / calibrated_weights.py 에는 MAE 기반 가중치(weights)와
  모델별 평균 기온 편향(bias_c = 실측 − 모델예측 평균)을 함께 저장한다.
- bias_eff_c 는 화면 계산에 실제로 더하는 값으로,
  감쇠 계수(BIAS_DAMP 0.75)와 상한(BIAS_CAP ±2.5℃)을 적용해 과보정을 막는다.
- `--recompute-only` 는 새 실황을 호출하지 않고, 쌓인 로그만으로 weights.json /
  calibrated_weights.py 를 다시 만든다(회차 수가 늘지 않는다).
"""
import json
import math
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta

APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(APP_DIR, "calibration_log.json")
WEIGHTS_PATH = os.path.join(APP_DIR, "weights.json")

KST = timezone(timedelta(hours=9))
LAT = 36.656386
LON = 127.433115

BIAS_DAMP = 0.75   # 편향 보정 감쇠 계수 (1회성 표본 4회차 과보정 방지)
BIAS_CAP = 2.5     # 모델별 보정 상한 ±℃

BASE_WEIGHTS = {
    "ecmwf": 0.35,
    "ukmo": 0.22,
    "jma": 0.15,
    "apple": 0.12,
    "gfs": 0.10,
    "icon": 0.06,
}

MODEL_NAMES = {
    "ecmwf": "ECMWF (유럽중기예보센터)",
    "ukmo": "UKMO (영국 기상청)",
    "jma": "JMA (일본 기상청)",
    "apple": "Apple Weather",
    "gfs": "NOAA GFS (미국 기상청)",
    "icon": "DWD ICON (독일 기상청)",
}


def fetch_current_snapshot():
    sys.path.insert(0, APP_DIR)
    import app as wapp

    kma_obs = wapp._fetch_kma_obs(LAT, LON)
    apple_raw = wapp._fetch_apple_weather(LAT, LON)
    om = wapp._fetch_open_meteo(LAT, LON)

    now_kst = datetime.now(KST)
    apple_now = apple_raw.get("now") or apple_raw.get("current") or {}
    obs_temp = kma_obs.get("temp_c") if kma_obs else None
    if obs_temp is None:
        obs_temp = apple_now.get("temperature_c")

    hourly = om.get("hourly", {})
    times = hourly.get("time", [])
    cur_prefix = now_kst.strftime("%Y-%m-%dT%H:00")
    idx = 0
    for i, t in enumerate(times):
        if t == cur_prefix:
            idx = i
            break

    preds = {
        "ecmwf": wapp._pick_val(hourly, "temperature_2m_ecmwf_ifs025", idx),
        "ukmo": wapp._pick_val(hourly, "temperature_2m_ukmo_seamless", idx),
        "jma": wapp._pick_val(hourly, "temperature_2m_jma_seamless", idx),
        "apple": apple_now.get("temperature_c"),
        "gfs": wapp._pick_val(hourly, "temperature_2m_gfs_seamless", idx),
        "icon": wapp._pick_val(hourly, "temperature_2m_icon_seamless", idx),
    }
    return {
        "ts_kst": now_kst.strftime("%Y-%m-%d %H:%M"),
        "obs_station": kma_obs.get("station_name") if kma_obs else "Apple",
        "obs_time": kma_obs.get("obs_time") if kma_obs else cur_prefix,
        "obs_temp_c": obs_temp,
        "preds": preds,
    }


def effective_bias(bias):
    """감쇠·상한을 적용한 실제 보정값. 표본이 없는 모델은 0(보정 없음)."""
    eff = {}
    for k, b in bias.items():
        if b is None:
            eff[k] = 0.0
            continue
        v = float(b) * BIAS_DAMP
        v = max(-BIAS_CAP, min(BIAS_CAP, v))
        eff[k] = round(v, 2)
    return eff


def compute_calibrated_weights(entries):
    stats = {k: [] for k in BASE_WEIGHTS}
    bias_stats = {k: [] for k in BASE_WEIGHTS}
    for e in entries:
        obs = e.get("obs_temp_c")
        if obs is None:
            continue
        for k, v in (e.get("preds") or {}).items():
            if k in stats and v is not None:
                stats[k].append(abs(float(v) - float(obs)))
                bias_stats[k].append(float(obs) - float(v))

    mae = {}
    bias = {}
    raw_scores = {}
    for k in BASE_WEIGHTS:
        errs = stats[k]
        if errs:
            m = sum(errs) / len(errs)
            mae[k] = round(m, 3)
            raw_scores[k] = 1.0 / ((m + 0.5) ** 1.6)
        else:
            mae[k] = None
            raw_scores[k] = BASE_WEIGHTS[k]
        b = bias_stats[k]
        bias[k] = round(sum(b) / len(b), 2) if b else None

    total = sum(raw_scores.values()) or 1.0
    learned = {k: raw_scores[k] / total for k in BASE_WEIGHTS}

    # Blend smoothly with prior baseline based on sample count (up to 75% learned weight)
    n = len(entries)
    alpha = min(0.75, 0.25 + 0.05 * n)
    blended = {}
    for k in BASE_WEIGHTS:
        w = (1.0 - alpha) * BASE_WEIGHTS[k] + alpha * learned[k]
        blended[k] = max(0.04, min(0.45, w))

    norm = sum(blended.values())
    final_w = {k: round(v / norm, 4) for k, v in blended.items()}
    # Fix rounding drift on top key
    diff = round(1.0 - sum(final_w.values()), 4)
    top_k = max(final_w, key=final_w.get)
    final_w[top_k] = round(final_w[top_k] + diff, 4)

    return final_w, mae, bias, effective_bias(bias)


def main():
    recompute_only = "--recompute-only" in sys.argv
    if not os.path.exists(LOG_PATH):
        raise SystemExit("calibration_log.json 이 없습니다. --recompute-only 로는 실행할 수 없습니다.")
    with open(LOG_PATH, "r", encoding="utf-8") as f:
        log = json.load(f)

    snap = None
    if recompute_only:
        snap = log[-1] if log else {}
        updated_kst = snap.get("ts_kst") or datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    else:
        snap = fetch_current_snapshot()
        log.append(snap)
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            json.dump(log, f, ensure_ascii=False, indent=2)
        updated_kst = snap["ts_kst"]

    weights, mae, bias, bias_eff = compute_calibrated_weights(log)
    w_payload = {
        "updated_kst": updated_kst,
        "samples": len(log),
        "weights": weights,
        "mae_c": mae,
        "bias_c": bias,
        "bias_eff_c": bias_eff,
        "bias_formula": f"bias_eff = clamp(bias × {BIAS_DAMP}, ±{BIAS_CAP})",
    }
    with open(WEIGHTS_PATH, "w", encoding="utf-8") as f:
        json.dump(w_payload, f, ensure_ascii=False, indent=2)

    py_path = os.path.join(APP_DIR, "calibrated_weights.py")
    with open(py_path, "w", encoding="utf-8") as f:
        f.write("# Auto-generated by calibrate.py\n")
        f.write(f"CALIBRATED_WEIGHTS = {repr(weights)}\n")
        f.write(f"CAL_SAMPLES = {len(log)}\n")
        f.write(f"CAL_UPDATED = {repr(updated_kst)}\n")
        f.write(f"CAL_MAE = {repr(mae)}\n")
        f.write(f"CAL_BIAS = {repr(bias)}\n")
        f.write(f"CAL_BIAS_EFF = {repr(bias_eff)}\n")
        f.write(f"CAL_BIAS_DAMP = {BIAS_DAMP}\n")
        f.write(f"CAL_BIAS_CAP = {BIAS_CAP}\n")

    print(json.dumps({"snapshot": snap, "calibration": w_payload}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
