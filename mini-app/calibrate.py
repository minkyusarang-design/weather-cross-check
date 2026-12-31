#!/usr/bin/env python3
"""Compare KMA live observation against weather models and update calibrated weights.

- weights.json / calibrated_weights.py 에는 MAE 기반 가중치(weights)와
  모델별 평균 기온 편향(bias_c = 실측 − 모델예측 평균)을 함께 저장한다.
- bias_eff_c 는 화면 계산에 실제로 더하는 값으로,
  감쇠 계수(BIAS_DAMP 0.75)와 상한(BIAS_CAP ±2.5℃)을 적용해 과보정을 막는다.
- JMA(일본 기상청)는 11회차 결과 오차가 가장 커서 제외했다. BASE_WEIGHTS에 다시 넣지 않고
  EXCLUDED_MODELS로만 보존하므로, 이 스크립트를 다시 돌려도 JMA가 가중치 계산에 되살아나지 않는다.
- 실측 대조 표본이 없는 모델(Apple 예측이 모두 null 등)은 학습 가중치에서 빼고
  사전 가중치(prior)를 그대로 유지한 채 weight_basis에 근거를 남긴다.
- 기상청 실측을 읽지 못한 때(파싱 실패·관측 지연)는 Apple 실황으로 대신하지 않고
  보정 표본을 추가하지 않는다(Apple 오차 0 왜곡 방지).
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

# 화면·가중 합산에 쓰는 활성 모델만 둔다. JMA는 EXCLUDED_MODELS에만 남는다(다시 넣지 말 것).
BASE_WEIGHTS = {
    "ecmwf": 0.35,
    "ukmo": 0.22,
    "apple": 0.12,
    "gfs": 0.10,
    "icon": 0.06,
}

# 제외 기관 보존 기록 — 재실행해도 weights.json의 excluded_models로 남는다.
# 오차(mae_c)와 편향(bias_c)은 로그에 해당 모델 예측이 있으면 그때그때 다시 계산한다.
EXCLUDED_MODELS = {
    "jma": {
        "name": "JMA (일본 기상청)",
        "note": "11회차 실황 보정 결과 오차(MAE 3.84℃)가 가장 커서 화면·가중 합산에서 제외(2026-12-16)",
    }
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
    # 관측 시각을 확인할 수 없거나 3시간 넘게 지난 값(지연/구관측)은 실측 대조에 쓰지 않는다.
    if kma_obs and kma_obs.get("stale"):
        kma_obs = None
    # 기상청 실측이 없을 때 Apple 실황으로 대신하면 Apple 오차가 0이 되어 성적이 왜곡된다.
    # (교차검수 PR #1 지적) 실측 대조 표본은 기상청 청주 실측이 정상일 때만 추가한다.
    if not kma_obs or kma_obs.get("temp_c") is None:
        raise RuntimeError(
            "기상청 청주 실측을 읽지 못했습니다(파싱 실패·관측 지연). Apple 실황으로 대체하지 않고 보정 표본을 추가하지 않습니다."
        )
    apple_raw = wapp._fetch_apple_weather(LAT, LON)
    om = wapp._fetch_open_meteo(LAT, LON)

    now_kst = datetime.now(KST)
    apple_now = apple_raw.get("now") or apple_raw.get("current") or {}
    obs_temp = kma_obs.get("temp_c")
    used_station = kma_obs.get("station")
    used_obs_time = kma_obs.get("obs_time")

    hourly = om.get("hourly", {})
    times = hourly.get("time", [])
    # 모델 예측은 기상청 관측 시각과 같은 정시 칸과 대조한다(관측 시각을 모르면 현재 시각 정시).
    # 실행 시각이 다음 정시로 넘어가도 관측과 1시간 어긋난 예측이 섞여 오차가 부풀지 않게 한다.
    target_prefix = None
    if used_obs_time:
        try:
            target_prefix = datetime.strptime(used_obs_time, "%Y-%m-%d %H:%M").strftime("%Y-%m-%dT%H:00")
        except Exception:
            target_prefix = None
    if not target_prefix:
        target_prefix = now_kst.strftime("%Y-%m-%dT%H:00")
    idx = None
    for i, t in enumerate(times):
        if t == target_prefix:
            idx = i
            break
    if idx is None:
        for i, t in enumerate(times):
            if t >= target_prefix:
                idx = i
                break
    if idx is None:
        idx = 0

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
        "obs_station": used_station,
        "obs_time": used_obs_time,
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


def _prior_weights():
    """활성 모델 기준 사전 가중치(합계 1.0)."""
    total = sum(BASE_WEIGHTS.values()) or 1.0
    return {k: BASE_WEIGHTS[k] / total for k in BASE_WEIGHTS}


def compute_calibrated_weights(entries):
    """활성 모델 가중치를 계산한다.

    - 실측 대조 표본이 있는 모델만 '학습 가중치'(MAE 역가중)에 참여한다.
    - 표본이 없는 모델(예: Apple 예측이 전부 None)은 학습 가중치에서 빼고 사전 가중치를 그대로 둔다
      (기본 가중치를 임의로 배정하지 않는다). 그 근거는 meta['weight_basis']에 남긴다.
    """
    active = list(BASE_WEIGHTS)
    stats = {k: [] for k in active}
    bias_stats = {k: [] for k in active}
    for e in entries:
        obs = e.get("obs_temp_c")
        if obs is None:
            continue
        for k, v in (e.get("preds") or {}).items():
            if k in stats and v is not None:
                try:
                    stats[k].append(abs(float(v) - float(obs)))
                    bias_stats[k].append(float(obs) - float(v))
                except (TypeError, ValueError):
                    continue

    prior = _prior_weights()
    mae = {}
    bias = {}
    measured = []
    unmeasured = []
    raw_scores = {}
    for k in active:
        errs = stats[k]
        if errs:
            m = sum(errs) / len(errs)
            mae[k] = round(m, 3)
            raw_scores[k] = 1.0 / ((m + 0.5) ** 1.6)
            measured.append(k)
        else:
            # 실측 대조 표본 없음 — MAE를 모르므로 학습 가중치를 만들지 않는다.
            mae[k] = None
            unmeasured.append(k)
        b = bias_stats[k]
        bias[k] = round(sum(b) / len(b), 2) if b else None

    n = len(entries)
    alpha = min(0.75, 0.25 + 0.05 * n)
    blended = {}
    if measured:
        # 측정된 모델들이 나눠 갖는 몫 = 1 − (측정 불가 모델의 사전 가중치 합)
        pool_total = 1.0 - sum(prior[k] for k in unmeasured)
        measured_prior_sum = sum(prior[k] for k in measured) or 1.0
        raw_total = sum(raw_scores[k] for k in measured) or 1.0
        for k in measured:
            prior_share = prior[k] / measured_prior_sum
            learned_share = raw_scores[k] / raw_total
            blended[k] = pool_total * ((1.0 - alpha) * prior_share + alpha * learned_share)
        for k in unmeasured:
            blended[k] = prior[k]  # 학습 불가 — 사전 가중치 고정
    else:
        for k in active:
            blended[k] = prior[k]

    clamped = {k: max(0.04, min(0.45, v)) for k, v in blended.items()}
    norm = sum(clamped.values())
    final_w = {k: round(v / norm, 4) for k, v in clamped.items()}
    # Fix rounding drift on top key
    diff = round(1.0 - sum(final_w.values()), 4)
    top_k = max(final_w, key=final_w.get)
    final_w[top_k] = round(final_w[top_k] + diff, 4)

    weight_basis = {
        "measured_models": measured,
        "unmeasured_models": {
            k: (
                "실측 대조 표본 없음(예측 null) — 학습 가중치에서 제외하고 사전 가중치 "
                f"{round(prior[k] * 100, 1)}%를 그대로 유지"
            )
            for k in unmeasured
        },
        "prior_weights": {k: round(v, 4) for k, v in prior.items()},
        "note": "표본이 있는 모델은 MAE 역가중 학습값과 사전 가중치를 alpha로 혼합, 표본이 없는 모델은 사전 가중치 고정.",
    }
    return final_w, mae, bias, effective_bias(bias), weight_basis


def compute_excluded_stats(entries):
    """제외 기관(JMA 등)의 참고 성적을 로그에서 다시 계산해 기록으로 남긴다."""
    out = {}
    for k, meta in EXCLUDED_MODELS.items():
        errs, biases = [], []
        for e in entries:
            obs = e.get("obs_temp_c")
            v = (e.get("preds") or {}).get(k)
            if obs is None or v is None:
                continue
            try:
                errs.append(abs(float(v) - float(obs)))
                biases.append(float(obs) - float(v))
            except (TypeError, ValueError):
                continue
        rec = dict(meta)
        rec["samples"] = len(errs)
        rec["mae_c"] = round(sum(errs) / len(errs), 3) if errs else meta.get("mae_c")
        rec["bias_c"] = round(sum(biases) / len(biases), 2) if biases else meta.get("bias_c")
        out[k] = rec
    return out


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
        try:
            snap = fetch_current_snapshot()
        except RuntimeError as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            raise SystemExit(1)
        log.append(snap)
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            json.dump(log, f, ensure_ascii=False, indent=2)
        updated_kst = snap["ts_kst"]

    weights, mae, bias, bias_eff, weight_basis = compute_calibrated_weights(log)
    excluded = compute_excluded_stats(log)
    w_payload = {
        "updated_kst": updated_kst,
        "samples": len(log),
        "weights": weights,
        "mae_c": mae,
        "bias_c": bias,
        "bias_eff_c": bias_eff,
        "bias_formula": f"bias_eff = clamp(bias × {BIAS_DAMP}, ±{BIAS_CAP})",
        "excluded_models": excluded,
        "weight_basis": weight_basis,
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
        f.write(f"CAL_EXCLUDED = {repr({k: {'mae_c': v.get('mae_c'), 'bias_c': v.get('bias_c')} for k, v in excluded.items()})}\n")
        f.write(f"CAL_UNMEASURED = {repr(weight_basis.get('unmeasured_models'))}\n")

    print(json.dumps({"snapshot": snap, "calibration": w_payload}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
