import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

app = Flask(__name__)
APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

DEFAULT_LAT = 36.656386
DEFAULT_LON = 127.433115
DEFAULT_PLACE = "충청북도 청주시 흥덕구 외북동"
DEFAULT_STATION = "청주 / 오창 기준"
KST = timezone(timedelta(hours=9))
CACHE_TTL_SEC = 900  # 15 minutes
DB_PATH = "weather_cache.db"
KMA_OBS_MAX_AGE_MIN = 180  # 관측 시각이 이보다 오래되면 '실측'으로 쓰지 않는다

# 보정 상태 안내 문구 — 자동 보정은 12/16 11회차를 끝으로 중단됐고, 12/31 낮 표본으로 12회차를 수동 보정했다(재개는 사용자 결정).
CAL_AUTO_STATUS = "12/31 12회차 보정 완료 · 자동 보정 중단"
CAL_SAMPLE_NOTE = "보정 표본: 12/12~31 · 12회차 (00·08·20시 + 12/31 낮 표본 1회)"


class BadRequestError(Exception):
    """잘못된 입력(좌표 등) — 400 JSON으로 응답한다."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


class UpstreamDataError(Exception):
    """예보 원천(Open-Meteo 등) 조회 실패 — 캐시를 덮지 않고 502/503 JSON으로 응답한다."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.message = message
        self.status = status


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, updated_at REAL, payload TEXT)"
    )
    return conn


def _cache_get_entry(key, allow_stale=False):
    """(payload, updated_at) 또는 (None, None)."""
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT updated_at, payload FROM cache WHERE k = ?", (key,)
            ).fetchone()
        if not row:
            return None, None
        updated_at, payload = row
        if not allow_stale and (time.time() - updated_at > CACHE_TTL_SEC):
            return None, None
        return json.loads(payload), updated_at
    except Exception:
        return None, None


def _cache_get(key, allow_stale=False):
    payload, _ = _cache_get_entry(key, allow_stale=allow_stale)
    return payload


def _cache_put(key, payload):
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (k, updated_at, payload) VALUES (?, ?, ?)",
                (key, time.time(), json.dumps(payload, ensure_ascii=False)),
            )
            conn.commit()
    except Exception:
        pass


def _wmo_ko(code):
    if code is None:
        return ("정보 없음", "☁️")
    c = int(code)
    if c == 0:
        return ("맑음", "☀️")
    if c == 1:
        return ("대체로 맑음", "🌤️")
    if c == 2:
        return ("구름 조금", "⛅")
    if c == 3:
        return ("흐림", "☁️")
    if c in (45, 48):
        return ("안개", "🌫️")
    if c in (51, 53, 55, 56, 57):
        return ("이슬비", "🌦️")
    if c in (61, 63, 65, 80, 81, 82):
        return ("비", "🌧️")
    if c in (66, 67):
        return ("진눈깨비", "🌨️")
    if c in (71, 73, 75, 77, 85, 86):
        return ("눈", "❄️")
    if c in (95, 96, 99):
        return ("뇌우", "⛈️")
    return ("구름 많음", "⛅")


def _apple_cond_ko(cond):
    m = {
        "Clear": ("맑음", "☀️"),
        "Mostly Clear": ("대체로 맑음", "🌤️"),
        "Partly Cloudy": ("구름 조금", "⛅"),
        "Mostly Cloudy": ("구름 많음", "🌥️"),
        "Cloudy": ("흐림", "☁️"),
        "Fog": ("안개", "🌫️"),
        "Drizzle": ("이슬비", "🌦️"),
        "Rain": ("비", "🌧️"),
        "Heavy Rain": ("강한 비", "🌧️"),
        "Snow": ("눈", "❄️"),
        "Sleet": ("진눈깨비", "🌨️"),
        "Windy": ("강풍", "💨"),
    }
    return m.get(cond or "", (cond or "정보 없음", "⛅"))


def _deg_to_ko(deg):
    if deg is None:
        return "-"
    dirs = [
        "북", "북북동", "북동", "동북동", "동", "동남동", "남동", "남남동",
        "남", "남남서", "남서", "서남서", "서", "서북서", "북서", "북북서",
    ]
    idx = int((float(deg) + 11.25) // 22.5) % 16
    return dirs[idx] + "풍"


def _wind_dir_ko(d):
    m = {
        "N": "북풍", "NNE": "북북동풍", "NE": "북동풍", "ENE": "동북동풍",
        "E": "동풍", "ESE": "동남동풍", "SE": "남동풍", "SSE": "남남동풍",
        "S": "남풍", "SSW": "남남서풍", "SW": "남서풍", "WSW": "서남서풍",
        "W": "서풍", "WNW": "서북서풍", "NW": "북서풍", "NNW": "북북서풍",
    }
    return m.get(d or "", d or "-")


KMA_STATIONS = {
    "청주": (36.6392, 127.4407),
    "서청주": (36.6253, 127.3347),
    "충주": (36.9704, 127.9525),
    "추풍령": (36.2202, 127.9946),
    "보은": (36.4876, 127.7341),
    "대전": (36.3720, 127.3721),
    "세종": (36.4852, 127.2444),
    "천안": (36.7622, 127.2928),
    "서울": (37.5714, 126.9658),
    "인천": (37.4777, 126.6249),
    "수원": (37.2575, 126.9830),
    "춘천": (37.9026, 127.7357),
    "강릉": (37.7515, 128.8910),
    "원주": (37.3375, 127.9466),
    "전주": (35.8408, 127.1190),
    "광주": (35.1729, 126.8916),
    "대구": (35.8779, 128.6529),
    "부산": (35.1047, 129.0320),
    "울산": (35.5824, 129.3347),
    "포항": (36.0326, 129.3796),
    "창원": (35.1702, 128.5728),
    "제주": (33.5141, 126.5297),
}


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _parse_kma_obs_time(html):
    """기상실황표 머리글의 관측 시각(예: '[ 기상실황표 ] 2026년 12월 30일 16시')을 KST datetime으로 읽는다."""
    m = re.search(
        r"기상실황표[^0-9]*(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일\s*(\d{1,2})\s*시",
        html or "",
    )
    if not m:
        return None
    y, mo, d, hh = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, hh, 0, tzinfo=KST)
    except ValueError:
        return None


# 기상청 실황표 풍향 칸에 오는 한글 방위(정온 포함). 숫자가 섞인 값(예: 밀린 습도 '66')은 행 전체를 버린다.
KMA_WIND_DIRS = {
    "북", "북북동", "북동", "동북동", "동", "동남동", "남동", "남남동",
    "남", "남남서", "남서", "서남서", "서", "서북서", "북서", "북북서",
    "정온",
}


def _kma_num(s):
    """실황표 칸 값을 float로. 빈칸·비숫자·NaN/inf는 None."""
    try:
        s = str(s).strip() if s is not None else ""
        if s == "":
            return None
        v = float(s)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _parse_kma_obs_cells(cells):
    """기상청 실황표 한 행을 검증해 관측값 dict로 돌려준다. 형식이 어긋나면 None.

    정상 행은 13칸: [지점명, 날씨, 시정, 운량, 기온, 이슬점, 체감, 일강수, 적설, 습도, 풍향, 풍속, 해면기압].
    머리글에는 '중하 운량'이 있어 14칸으로 잠시 어긋날 수 있다(2026-12-31 11:49 사례: 기온 칸에 운량 8,
    체감 칸에 이슬점 -4.5, 풍향 칸에 습도 '66'이 들어와 '66풍'·8.0℃로 표시됨).
    14칸이면 5번째 칸(운량 다음·기온 앞)이 '중하 운량'인지 확인한 뒤 떼어 내고 13칸으로 검증한다.
    길이나 값 범위가 맞지 않으면 None을 돌려 화면이 오염되지 않고 Apple 실황으로 대체되게 한다.
    """
    if not cells:
        return None
    if len(cells) == 14:
        cloud_mid = (cells[4] or "").strip()
        if cloud_mid != "":
            cv = _kma_num(cloud_mid)
            if cv is None or not (0.0 <= cv <= 10.0):
                return None
        cells = cells[:4] + cells[5:]
    if len(cells) != 13:
        return None

    temp_c = _kma_num(cells[4])
    if temp_c is None or not (-40.0 <= temp_c <= 50.0):
        return None

    feels_c = _kma_num(cells[6])
    if feels_c is not None and not (-60.0 <= feels_c <= 60.0):
        return None

    hum_f = _kma_num(cells[9])
    if hum_f is None or not (0.0 <= hum_f <= 100.0) or abs(hum_f - round(hum_f)) > 1e-6:
        return None
    humidity = int(round(hum_f))

    wind_raw = (cells[10] or "").strip()
    if wind_raw in ("", "-"):
        wind_dir = "-"
    elif wind_raw in KMA_WIND_DIRS and not re.search(r"\d", wind_raw):
        wind_dir = wind_raw + "풍"
    else:
        # 풍향 칸에 숫자가 들어왔거나 알 수 없는 값 → 밀린 행으로 보고 버린다.
        return None

    wind_raw_ms = (cells[11] or "").strip()
    wind_ms = _kma_num(wind_raw_ms)
    if wind_raw_ms != "" and wind_ms is None:
        return None
    if wind_ms is not None and not (0.0 <= wind_ms <= 80.0):
        return None

    return {
        "temp_c": temp_c,
        "feels_c": feels_c,
        "humidity": humidity,
        "wind_dir": wind_dir,
        "wind_ms": wind_ms,
    }


def _fetch_kma_obs(lat, lon):
    try:
        r = requests.get("https://www.kma.go.kr/cgi-bin/sfc/nph-sfc_tm_now", timeout=6)
        r.raise_for_status()
        r.encoding = "utf-8"
        html = r.text
        best_name, best_dist = None, 9999.0
        for st_name, (slat, slon) in KMA_STATIONS.items():
            d = _haversine_km(lat, lon, slat, slon)
            if d < best_dist:
                best_dist = d
                best_name = st_name
        if not best_name or best_dist > 45.0:
            return None
        obs_dt = _parse_kma_obs_time(html)
        obs_age_min = int((datetime.now(KST) - obs_dt).total_seconds() // 60) if obs_dt else None
        # 관측 시각을 확인할 수 없거나 3시간을 넘긴 값은 '실측'으로 쓰지 않는다(지연/구관측).
        stale = (obs_dt is None) or (obs_age_min is not None and obs_age_min > KMA_OBS_MAX_AGE_MIN)
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S):
            cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).replace("&nbsp;", "").replace("\xa0", "").strip()
                     for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
            if cells and cells[0] == best_name:
                parsed = _parse_kma_obs_cells(cells)
                if not parsed:
                    # 열이 밀렸거나 값이 이상한 행은 쓰지 않는다 → Apple 실황으로 대체.
                    continue
                return {
                    "station": best_name,
                    "distance_km": round(best_dist, 1),
                    "obs_time": obs_dt.strftime("%Y-%m-%d %H:%M") if obs_dt else None,
                    "obs_age_min": obs_age_min,
                    "stale": stale,
                    **parsed,
                }
    except Exception:
        pass
    return None


def _fetch_apple_weather(lat, lon):
    try:
        out = subprocess.check_output(
            ["weather", f"{lat:.6f}, {lon:.6f}"], text=True, timeout=8
        )
        return json.loads(out).get("data", {})
    except Exception:
        return {}


def _reverse_geocode(lat, lon):
    try:
        out = subprocess.check_output(
            ["maps", "geocode", f"{lat:.6f}, {lon:.6f}", "--country", "KR"],
            text=True,
            timeout=6,
        )
        d = json.loads(out)
        if d.get("ok") and d.get("data", {}).get("address"):
            return d["data"]["address"]
    except Exception:
        pass
    return f"위도 {lat:.4f}, 경도 {lon:.4f}"


def _geocode_place(query):
    out = subprocess.check_output(
        ["maps", "geocode", query, "--country", "KR"],
        text=True,
        timeout=6,
    )
    d = json.loads(out)
    if d.get("ok") and d.get("data", {}).get("latitude") is not None:
        return d["data"]
    return None


def _coord_float(value, name):
    if value is None or isinstance(value, bool):
        raise BadRequestError(f"{name} 값이 없습니다.")
    try:
        v = float(str(value).strip())
    except (TypeError, ValueError):
        raise BadRequestError(f"{name} 값이 올바른 숫자가 아닙니다.")
    if not math.isfinite(v):
        raise BadRequestError(f"{name} 값이 올바른 숫자가 아닙니다.")
    return v


def _parse_lat_lon(body, required=True):
    """요청 본문에서 좌표를 검증해 (lat, lon)으로 돌려준다. 잘못된 좌표는 BadRequestError(400)."""
    lat_raw = body.get("lat")
    lon_raw = body.get("lon")
    if lat_raw is None and lon_raw is None:
        if required:
            raise BadRequestError("위치 좌표(lat, lon)가 필요합니다. 브라우저 GPS 위치를 함께 보내 주세요.")
        return None, None
    if lat_raw is None or lon_raw is None:
        raise BadRequestError("위치 좌표는 lat과 lon을 함께 보내야 합니다.")
    lat = _coord_float(lat_raw, "위도(lat)")
    lon = _coord_float(lon_raw, "경도(lon)")
    if not (-90.0 <= lat <= 90.0):
        raise BadRequestError("위도(lat)는 -90~90 범위여야 합니다.")
    if not (-180.0 <= lon <= 180.0):
        raise BadRequestError("경도(lon)는 -180~180 범위여야 합니다.")
    return lat, lon


def _fetch_open_meteo(lat, lon):
    r = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "hourly": ",".join([
                "temperature_2m",
                "apparent_temperature",
                "precipitation_probability",
                "precipitation",
                "snowfall",
                "wind_speed_10m",
                "wind_direction_10m",
                "relative_humidity_2m",
                "uv_index",
                "weather_code",
            ]),
            "daily": ",".join([
                "temperature_2m_max",
                "temperature_2m_min",
                "precipitation_probability_max",
                "precipitation_sum",
                "snowfall_sum",
                "weather_code",
                "wind_speed_10m_max",
            ]),
            "models": "ecmwf_ifs025,ukmo_seamless,icon_seamless,gfs_seamless",
            "timezone": "Asia/Seoul",
            "forecast_days": 8,
            "wind_speed_unit": "ms",
        },
        timeout=8,
    )
    r.raise_for_status()
    return r.json()


def _pick_val(hourly, key, idx):
    arr = hourly.get(key)
    if not arr or idx >= len(arr):
        return None
    return arr[idx]


def _conservative_first(*vals):
    valid = [v for v in vals if v is not None]
    return valid[0] if valid else None


# 12회차 실황 보정(2026-12-31 12:01) 기준 JMA를 뺀 5개 기관 가중치(합계 1.000).
# JMA(일본 기상청)는 11회차 누적 MAE 3.84℃로 오차가 가장 커서 화면·가중 합산에서 제외했다.
DEFAULT_WEIGHTS = {"ecmwf": 0.2238, "ukmo": 0.2632, "apple": 0.1136, "gfs": 0.1846, "icon": 0.2148}

# 기관 비교 탭·하단 글박스에 그대로 노출하는 제외 안내 문구
JMA_EXCLUSION_NOTE = (
    "JMA(일본 기상청)는 11회차 실황 보정 결과 오차(MAE 3.84℃)가 가장 커서 제외했습니다."
)

# Open-Meteo 모델 접미사 → 보정 키
_BIAS_KEY = {
    "ecmwf_ifs025": "ecmwf",
    "ukmo_seamless": "ukmo",
    "gfs_seamless": "gfs",
    "icon_seamless": "icon",
}


def _norm_bias(raw):
    """weights.json / calibrated_weights.py의 기온 편향값을 모델 키별 float로 정리한다.
    값이 없는 모델(Apple 등)은 0.0 — 보정하지 않는다."""
    out = {k: 0.0 for k in DEFAULT_WEIGHTS}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out and v is not None:
                try:
                    out[k] = float(v)
                except (TypeError, ValueError):
                    out[k] = 0.0
    return out


def _active_only(w):
    """쓰는 모델(DEFAULT_WEIGHTS 키)만 남기고 합계 1.0으로 재정규화한다.
    제외한 JMA가 weights.json·calibrated_weights.py에 다시 들어와도 합산에 섞이지 않게 한다."""
    kept = {}
    for k in DEFAULT_WEIGHTS:
        try:
            if w.get(k) is not None:
                kept[k] = float(w[k])
        except (TypeError, ValueError):
            continue
    s = sum(kept.values())
    if not kept or s <= 0:
        return dict(DEFAULT_WEIGHTS)
    return {k: round(v / s, 6) for k, v in kept.items()}


def _load_calibrated_weights():
    # weights.json은 calibrate.py가 매 회차 직접 쓰는 원본이므로 항상 이쪽을 먼저 읽는다.
    # (생성된 calibrated_weights.py가 오래됐거나 누락돼도 최신 회차가 화면에 반영되도록)
    w_path = os.path.join(APP_DIR, "weights.json")
    try:
        if os.path.exists(w_path):
            with open(w_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            w = data.get("weights") or {}
            if all(k in w for k in DEFAULT_WEIGHTS):
                return (
                    _active_only(w),
                    int(data.get("samples", 0)),
                    data.get("updated_kst"),
                    data.get("mae_c") or {},
                    _norm_bias(data.get("bias_eff_c") or {}),
                    _norm_bias(data.get("bias_c") or {}),
                )
    except Exception:
        pass
    try:
        import calibrated_weights as cw
        w = getattr(cw, "CALIBRATED_WEIGHTS", None) or {}
        if all(k in w for k in DEFAULT_WEIGHTS):
            return (
                _active_only(w),
                int(getattr(cw, "CAL_SAMPLES", 0)),
                getattr(cw, "CAL_UPDATED", None),
                getattr(cw, "CAL_MAE", None) or {},
                _norm_bias(getattr(cw, "CAL_BIAS_EFF", None) or {}),
                _norm_bias(getattr(cw, "CAL_BIAS", None) or {}),
            )
    except Exception:
        pass
    return dict(DEFAULT_WEIGHTS), 0, None, {}, _norm_bias({}), _norm_bias({})


_AQ_BAD_GRADES = ("나쁨", "매우나쁨", "매우 나쁨")


def _num(v):
    if v is None:
        return "-"
    r = round(float(v), 1)
    return str(int(r)) if abs(r - int(r)) < 1e-9 else str(r)


def _hour_int(entry):
    try:
        return int((entry.get("time") or "")[11:13])
    except Exception:
        return 0


def _period_ko(hour):
    if hour < 5:
        return "새벽"
    if hour < 9:
        return "이른 아침"
    if hour < 12:
        return "오전"
    if hour < 14:
        return "점심 무렵"
    if hour < 18:
        return "오후"
    if hour < 21:
        return "저녁"
    return "밤"


def _clothing_tip(feels):
    if feels is None:
        return None
    if feels <= -8:
        return "패딩에 장갑·목도리까지 챙기세요"
    if feels <= -2:
        return "두꺼운 코트에 핫팩 하나가 좋습니다"
    if feels <= 4:
        return "방풍 코트나 두꺼운 겉옷이 필요합니다"
    if feels <= 9:
        return "바람 막는 겉옷 한 겹이면 충분합니다"
    if feels <= 14:
        return "가벼운 재킷이면 충분합니다"
    if feels <= 20:
        return "긴팔 셔츠 한 장이면 됩니다"
    return "반팔 차림도 무난합니다"


def _compose_one_liner(now_kst, hourly_36h, weekly, air_quality, now):
    """그날·그 시각의 실제 데이터 조건에 따라 매번 달라지는 '오늘의 한 줄'."""
    now_temp = now.get("temp_c")
    now_feels = now.get("feels_c")
    now_hum = now.get("humidity")
    now_wind = now.get("wind_ms")
    hour_now = now_kst.hour
    today_str = now_kst.strftime("%Y-%m-%d")
    today_h = [h for h in hourly_36h if (h.get("time") or "")[:10] == today_str]
    today_w = weekly[0] if weekly else {}
    tom_w = weekly[1] if len(weekly) > 1 else {}
    rot = (now_kst.day * 11 + hour_now * 5 + len(today_h) + int(round(abs(now_temp or 0) * 10))) % 4

    sentences = []

    # 1) 지금 상태 (회차마다 문장 골격이 달라지도록 4가지 중 하나)
    if now_temp is not None:
        feel = ""
        if now_feels is not None and (now_temp - now_feels) >= 1.5:
            feel = f", 바람 탓에 체감은 {_num(now_feels)}℃"
        elif now_feels is not None and (now_feels - now_temp) >= 1.5:
            feel = f", 볕 덕에 체감은 {_num(now_feels)}℃"
        elif now_feels is not None:
            feel = f", 체감 {_num(now_feels)}℃"
        openers = [
            f"지금 {hour_now}시 {_num(now_temp)}℃{feel}",
            f"{hour_now}시 현재 {_num(now_temp)}℃{feel}",
            f"현재 {_num(now_temp)}℃{feel}",
            f"{hour_now}시 지금 {_num(now_temp)}℃{feel}",
        ]
        sentences.append(openers[rot] + ".")

    # 2) 오늘 남은 시간의 강수 타임라인 (첫 번째 덩어리)
    wet_idx = [
        i for i, h in enumerate(today_h)
        if (h.get("prob_pct") or 0) >= 50 or (h.get("rain_mm") or 0) >= 0.5 or (h.get("snow_cm") or 0) >= 0.2
    ]
    rain_txt = ""
    wet_hours = []
    start_h = None
    end_h = None
    if wet_idx:
        s = wet_idx[0]
        e = s
        for i in wet_idx[1:]:
            if i - e <= 2:
                e = i
            else:
                break
        wet_hours = today_h[s:e + 1]
        rain_sum = round(sum((h.get("rain_mm") or 0) for h in wet_hours), 1)
        snow_sum = round(sum((h.get("snow_cm") or 0) for h in wet_hours), 1)
        kind = "눈" if (snow_sum >= 0.3 and snow_sum * 5 >= rain_sum) else "비"
        wet_probs = [h.get("prob_pct") for h in wet_hours if h.get("prob_pct") is not None]
        ph = int(round(max(wet_probs))) if wet_probs else None
        start_h = _hour_int(wet_hours[0])
        end_h = min(24, _hour_int(wet_hours[-1]) + 1)
        amt = f"{snow_sum}cm" if kind == "눈" else f"{rain_sum}mm"
        when = "곧" if start_h <= hour_now + 1 else f"{start_h}시부터"
        end_txt = "자정 무렵까지" if end_h >= 24 else f"{end_h}시까지"
        kind_txt = "눈이 와" if kind == "눈" else "비가 와"
        if ph is not None:
            rain_txt = f"{when} {end_txt} {kind_txt} 최대 {ph}%({amt})"
        else:
            rain_txt = f"{when} {end_txt} {kind_txt} {amt}"

    # 오늘 남은 시간 기온 하강 폭
    drop_txt = ""
    later = [h for h in today_h if h.get("temp_c") is not None]
    if later and now_temp is not None:
        low_h = min(later, key=lambda h: h["temp_c"])
        drop = round(now_temp - low_h["temp_c"], 1)
        if drop >= 1.0:
            drop_txt = f"{_hour_int(low_h)}시 {_num(low_h['temp_c'])}℃까지 {_num(drop)}℃ 내려갑니다"

    winds = [h.get("wind_ms") for h in today_h if h.get("wind_ms") is not None]
    max_wind = round(max(winds), 1) if winds else now_wind

    core = []
    if rain_txt:
        core.append(rain_txt)
    if drop_txt:
        core.append(drop_txt)
    if not core:
        if max_wind is not None and max_wind >= 4.0:
            core.append(f"오늘 남은 시간 비 소식 없이 바람 {max_wind}m/s 수준")
        else:
            core.append(["오늘 남은 시간은 비 소식 없이 잠잠한 편", "오늘 남은 시간은 흐름이 얌전한 편", "오늘 남은 시간은 눈·비 없이 무난한 편", "오늘 남은 시간은 특이할 것 없는 하늘"][rot])
    sentences.append(", ".join(core) + ".")

    # 3) 실전 팁 — 야외 작업·환기 타임 윈도 + 가장 중요한 변수 하나
    dry_day = [
        h for h in today_h
        if 9 <= _hour_int(h) <= 18 and (h.get("prob_pct") or 0) < 40 and (h.get("rain_mm") or 0) < 0.2
        and (h.get("wind_ms") or 0) < 6.0
    ]
    action_txt = ""
    if len(dry_day) >= 1:
        block = [dry_day[0]]
        for h in dry_day[1:]:
            if _hour_int(h) - _hour_int(block[-1]) <= 1:
                block.append(h)
            else:
                break
        if len(block) >= 2:
            action_txt = f"야외 작업·환기는 {_hour_int(block[0])}~{_hour_int(block[-1]) + 1}시가 가장 무난합니다"
        else:
            action_txt = f"야외 작업·환기는 {_hour_int(block[0])}시 무렵이 가장 무난합니다"
    elif wet_hours:
        after = [h for h in today_h if _hour_int(h) > _hour_int(wet_hours[-1]) and (h.get("prob_pct") or 0) < 40]
        if after:
            action_txt = f"야외 작업은 비 그친 뒤인 {_hour_int(after[0])}시 이후로 잡으세요"
        else:
            action_txt = "야외 작업은 오늘은 실내 위주로 돌리세요"

    extras = []
    pm10 = air_quality.get("pm10")
    pm25 = air_quality.get("pm25")
    g10 = air_quality.get("pm10_grade") or ""
    g25 = air_quality.get("pm25_grade") or ""
    bad = [g for g in (g10, g25) if g in _AQ_BAD_GRADES]
    if bad:
        worst = "매우나쁨" if any("매우" in g for g in bad) else "나쁨"
        worst_name = "PM2.5" if g25 in _AQ_BAD_GRADES else "PM10"
        worst_val = pm25 if worst_name == "PM2.5" else pm10
        val_txt = f" {int(round(worst_val))}" if worst_val is not None else ""
        extras.append(f"미세먼지 {worst}({worst_name}{val_txt})라 외출 때 KF94 마스크를 챙기세요")

    tmin = tom_w.get("tmin")
    tprob_raw = tom_w.get("prob_pct")
    tprob = int(round(tprob_raw)) if tprob_raw is not None else None
    tramt = round(tom_w.get("rain_mm") or 0, 1)
    tmin_today = today_w.get("tmin")
    if tmin is not None and tmin <= 0:
        diff_txt = ""
        if tmin_today is not None and (tmin_today - tmin) >= 2:
            diff_txt = f"(오늘 아침보다 {_num(tmin_today - tmin)}℃ 낮음)"
        extras.append(f"내일 아침 {_num(tmin)}℃ 영하{diff_txt}로 출근길 한파 대비하세요")
    elif tmin is not None and tmin_today is not None and (tmin_today - tmin) >= 4:
        extras.append(f"내일 아침 {_num(tmin)}℃로 오늘보다 {_num(tmin_today - tmin)}℃ 낮아 겉옷을 한 겹 더")
    if (tprob is not None and tprob >= 60) or tramt >= 1.0:
        tkind = tom_w.get("precip_type") or "비"
        tkind = "비" if tkind not in ("비", "눈", "비/눈") else tkind
        tprob_txt = f" {tprob}%({tramt}mm)" if tprob is not None else f" {tramt}mm"
        extras.append(f"내일도 {tkind}{tprob_txt}라 세차·빨래는 다음 맑은 날로 미루세요")
    elif not rain_txt and not (today_w.get("rain_mm") or 0) >= 0.5:
        extras.append("세차와 빨래는 오늘 해 두면 좋습니다")
    if max_wind is not None and max_wind >= 7.0:
        extras.append(f"바람이 최대 {max_wind}m/s로 강하니 현장 자재·비닐류 고정을 확인하세요")
    elif max_wind is not None and max_wind >= 5.0:
        extras.append(f"바람 최대 {max_wind}m/s로 다소 강해 체감이 더 낮습니다")
    hi, lo = today_w.get("tmax"), today_w.get("tmin")
    if hi is not None and lo is not None and (hi - lo) >= 10:
        extras.append(f"일교차 {_num(hi - lo)}℃라 겹쳐 입는 게 좋습니다")

    tip_parts = []
    if action_txt:
        tip_parts.append(action_txt)
    if extras:
        take = extras[:2] if not action_txt else extras[:1]
        tip_parts.extend(take)
    if not tip_parts:
        cloth = _clothing_tip(now_feels)
        if cloth:
            tip_parts.append(cloth)
    if tip_parts:
        sentences.append(" ".join(p.rstrip(".") + "." for p in tip_parts))

    text = " ".join(s.strip() for s in sentences if s)
    return text or "오늘 날씨 데이터를 정리하고 있습니다."


def _build_payload(lat, lon, place_label, station_label, mode="default", gps_meta=None):
    cal_w, cal_samples, cal_updated, cal_mae, cal_bias, cal_bias_raw = _load_calibrated_weights()

    def _bt(key, v):
        """모델 기온에 실황 기반 편향 보정값(bias_eff_c)을 더한다.
        표본이 없는 모델(Apple 등)은 cal_bias 0.0 이므로 원래 값 그대로다."""
        if v is None:
            return None
        try:
            return float(v) + float(cal_bias.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            return v

    now_kst = datetime.now(KST)
    next_hour = now_kst.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

    # 세 소스(Apple 실황·기상청 지상관측·Open-Meteo 6모델)를 병렬로 받아 응답을 앞당긴다.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=3) as _pool:
        _f_apple = _pool.submit(_fetch_apple_weather, lat, lon)
        _f_kma = _pool.submit(_fetch_kma_obs, lat, lon)
        _f_om = _pool.submit(_fetch_open_meteo, lat, lon)
        apple = _f_apple.result() or {}
        kma_raw = _f_kma.result()
        try:
            om = _f_om.result()
        except Exception:
            raise UpstreamDataError("Open-Meteo 예보 조회에 실패했습니다. 잠시 후 다시 시도해 주세요.")

    if not isinstance(om, dict) or om.get("error"):
        raise UpstreamDataError("Open-Meteo 예보 응답에 오류가 있습니다. 잠시 후 다시 시도해 주세요.")
    hourly = om.get("hourly") or {}
    times = hourly.get("time") or []
    daily = om.get("daily") or {}
    daily_times = daily.get("time") or []
    if not isinstance(times, list) or not times or not isinstance(daily_times, list) or not daily_times:
        raise UpstreamDataError("Open-Meteo 예보 데이터가 비어 있습니다. 잠시 후 다시 시도해 주세요.")
    if not any(
        isinstance(hourly.get(k), list) and any(v is not None for v in hourly.get(k))
        for k in ("temperature_2m_ecmwf_ifs025", "temperature_2m_ukmo_seamless",
                  "temperature_2m_icon_seamless", "temperature_2m_gfs_seamless")
    ):
        raise UpstreamDataError("Open-Meteo 예보에 기온 값이 없습니다. 잠시 후 다시 시도해 주세요.")

    # 기상청 실측은 관측 시각이 확인되고 3시간 이내일 때만 '실측'으로 쓴다.
    # 관측 시각을 확인할 수 없거나 오래된 값(지연/구관측)은 실측으로 쓰지 않고 경고만 남긴다.
    kma_obs = kma_raw
    obs_warning = None
    if kma_raw and kma_raw.get("stale"):
        kma_obs = None
        if kma_raw.get("obs_time"):
            obs_warning = (
                f"기상청 {kma_raw['station']} 관측값은 {kma_raw['obs_time']} 기준({kma_raw.get('obs_age_min')}분 전)으로 "
                "3시간을 넘긴 지연/구관측이라 현재 실측으로 쓰지 않고 Apple 실황으로 대신했습니다."
            )
        else:
            obs_warning = (
                f"기상청 {kma_raw['station']} 관측값은 관측 시각을 확인할 수 없어 현재 실측으로 쓰지 않고 "
                "Apple 실황으로 대신했습니다."
            )

    apple_hours = {}
    for h in apple.get("hours", []):
        t = (h.get("time") or "")[:13]
        if t:
            apple_hours[t] = h

    apple_days = {}
    for d in apple.get("days", []):
        if d.get("date"):
            apple_days[d["date"]] = d

    a_now = apple.get("now", {})
    cur_hour_str = now_kst.strftime("%Y-%m-%dT%H:00")
    cur_idx = 0
    for i, t in enumerate(times):
        if t >= cur_hour_str:
            cur_idx = i
            break
    obs_temp = kma_obs["temp_c"] if (kma_obs and kma_obs.get("temp_c") is not None) else a_now.get("temperature_c")
    obs_label = f"기상청 {kma_obs['station']} 실측({obs_temp}℃)" if (kma_obs and kma_obs.get("temp_c") is not None) else "Apple 실황 기준"

    def _live_err(model_suffix):
        if obs_temp is None:
            return None
        pred = _pick_val(hourly, f"temperature_2m_{model_suffix}", cur_idx)
        return round(abs(pred - obs_temp), 1) if pred is not None else None

    err_map = {
        "ecmwf": _live_err("ecmwf_ifs025"),
        "ukmo": _live_err("ukmo_seamless"),
        "gfs": _live_err("gfs_seamless"),
        "icon": _live_err("icon_seamless"),
        "apple": round(abs(a_now["temperature_c"] - obs_temp), 1) if (a_now.get("temperature_c") is not None and obs_temp is not None) else None,
    }
    base_short = {"ecmwf": 0.30, "apple": 0.18, "ukmo": 0.18, "gfs": 0.10, "icon": 0.10}
    raw_dyn = {}
    for k, bw in base_short.items():
        e = err_map.get(k)
        acc_factor = 1.0 / (0.6 + e) if e is not None else 0.5
        raw_dyn[k] = bw * acc_factor
    dyn_sum = sum(raw_dyn.values()) or 1.0
    dyn_w = {k: v / dyn_sum for k, v in raw_dyn.items()}

    cur_model_pairs = [
        (_bt("ecmwf", _pick_val(hourly, "temperature_2m_ecmwf_ifs025", cur_idx)), dyn_w["ecmwf"]),
        (_bt("ukmo", _pick_val(hourly, "temperature_2m_ukmo_seamless", cur_idx)), dyn_w["ukmo"]),
        (_bt("gfs", _pick_val(hourly, "temperature_2m_gfs_seamless", cur_idx)), dyn_w["gfs"]),
        (_bt("icon", _pick_val(hourly, "temperature_2m_icon_seamless", cur_idx)), dyn_w["icon"]),
        (_bt("apple", a_now.get("temperature_c")), dyn_w["apple"]),
    ]
    cur_valid = [(v, w) for v, w in cur_model_pairs if v is not None]
    cur_model_temp = (sum(v * w for v, w in cur_valid) / sum(w for _, w in cur_valid)) if cur_valid else None
    nowcast_bias = (obs_temp - cur_model_temp) if (obs_temp is not None and cur_model_temp is not None) else 0.0

    hourly_36h = []
    start_str = next_hour.strftime("%Y-%m-%dT%H:%M")
    start_idx = 0
    for i, t in enumerate(times):
        if t >= start_str:
            start_idx = i
            break

    for offset in range(36):
        idx = start_idx + offset
        if idx >= len(times):
            break
        t_str = times[idx]
        t_key = t_str[:13]
        dt_obj = datetime.strptime(t_str, "%Y-%m-%dT%H:%M").replace(tzinfo=KST)
        ah = apple_hours.get(t_key, {})

        t_ec = _bt("ecmwf", _pick_val(hourly, "temperature_2m_ecmwf_ifs025", idx))
        t_ukmo = _bt("ukmo", _pick_val(hourly, "temperature_2m_ukmo_seamless", idx))
        t_icon = _bt("icon", _pick_val(hourly, "temperature_2m_icon_seamless", idx))
        t_gfs = _bt("gfs", _pick_val(hourly, "temperature_2m_gfs_seamless", idx))
        t_app = _bt("apple", ah.get("temperature_c"))
        temps = [v for v in (t_ec, t_ukmo, t_icon, t_gfs, t_app) if v is not None]

        med_w = cal_w
        blend = min(1.0, offset / 24.0)
        w_pairs = [
            (t_ec, dyn_w["ecmwf"] * (1 - blend) + med_w["ecmwf"] * blend),
            (t_ukmo, dyn_w["ukmo"] * (1 - blend) + med_w["ukmo"] * blend),
            (t_app, dyn_w["apple"] * (1 - blend) + med_w["apple"] * blend),
            (t_gfs, dyn_w["gfs"] * (1 - blend) + med_w["gfs"] * blend),
            (t_icon, dyn_w["icon"] * (1 - blend) + med_w["icon"] * blend),
        ]
        w_valid = [(v, w) for v, w in w_pairs if v is not None]
        raw_temp_c = (sum(v * w for v, w in w_valid) / sum(w for _, w in w_valid)) if w_valid else None
        decay = max(0.0, 1.0 - (offset / 5.0))
        temp_c = (raw_temp_c + nowcast_bias * decay) if raw_temp_c is not None else None

        # 시간별 체감온도: 기관 모델의 체감 원시값을 기온과 같은 시간 가중치(w_pairs)로 가중 평균한다.
        # ECMWF 단일값(_conservative_first)을 쓰면 기온과 다른 가중치가 돼 어긋났다.
        # 기온 편향(_bt)은 '기온' 보정값이므로 체감에는 더하지 않는다 — 웹 mFeels와 같은 방식(앱·웹 한몸).
        # 실황 nowcast 보정(nowcast_bias*decay)만 기온과 똑같이 더한다(앱 전용 실제 관측 보정).
        feels_pairs = [
            (_pick_val(hourly, "apparent_temperature_ecmwf_ifs025", idx), w_pairs[0][1]),
            (_pick_val(hourly, "apparent_temperature_ukmo_seamless", idx), w_pairs[1][1]),
            (ah.get("feels_like_c"), w_pairs[2][1]),
            (_pick_val(hourly, "apparent_temperature_gfs_seamless", idx), w_pairs[3][1]),
            (_pick_val(hourly, "apparent_temperature_icon_seamless", idx), w_pairs[4][1]),
        ]
        feels_valid = [(v, w) for v, w in feels_pairs if v is not None]
        feels_c = (sum(v * w for v, w in feels_valid) / sum(w for _, w in feels_valid)) if feels_valid else None
        if feels_c is not None and decay > 0:
            feels_c = feels_c + nowcast_bias * decay

        def _w_avg(pairs, rnd=1):
            valid = [(v, w) for v, w in pairs if v is not None]
            if not valid:
                return None
            return round(sum(v * w for v, w in valid) / sum(w for _, w in valid), rnd)

        p_kma = None
        p_ec = _pick_val(hourly, "precipitation_probability_ecmwf_ifs025", idx)
        p_ukmo = _pick_val(hourly, "precipitation_probability_ukmo_seamless", idx)
        p_icon = _pick_val(hourly, "precipitation_probability_icon_seamless", idx)
        p_gfs = _pick_val(hourly, "precipitation_probability_gfs_seamless", idx)
        p_app = ah.get("precipitation_chance")
        probs = [v for v in (p_ec, p_ukmo, p_icon, p_gfs, p_app) if v is not None]
        w_ec = dyn_w["ecmwf"] * (1 - blend) + med_w["ecmwf"] * blend
        w_uk = dyn_w["ukmo"] * (1 - blend) + med_w["ukmo"] * blend
        w_ap = dyn_w["apple"] * (1 - blend) + med_w["apple"] * blend
        w_gf = dyn_w["gfs"] * (1 - blend) + med_w["gfs"] * blend
        w_ic = dyn_w["icon"] * (1 - blend) + med_w["icon"] * blend

        prob_avg = _w_avg([(p_ec, w_ec), (p_ukmo, w_uk), (p_app, w_ap), (p_gfs, w_gf), (p_icon, w_ic)], 0)
        # 모든 모델이 결측이면 0%로 만들지 않고 None 유지 → 화면에서 '-'
        prob_pct = int(round(prob_avg)) if prob_avg is not None else None

        rain_mm = _w_avg([
            (_pick_val(hourly, "precipitation_ecmwf_ifs025", idx), w_ec),
            (_pick_val(hourly, "precipitation_ukmo_seamless", idx), w_uk),
            (_pick_val(hourly, "precipitation_gfs_seamless", idx), w_gf),
            (_pick_val(hourly, "precipitation_icon_seamless", idx), w_ic),
        ], 1) or 0.0

        snow_cm = _w_avg([
            (_pick_val(hourly, "snowfall_ecmwf_ifs025", idx), w_ec),
            (_pick_val(hourly, "snowfall_ukmo_seamless", idx), w_uk),
            (_pick_val(hourly, "snowfall_gfs_seamless", idx), w_gf),
            (_pick_val(hourly, "snowfall_icon_seamless", idx), w_ic),
        ], 1) or 0.0

        w_app = round(ah["wind_kmh"] / 3.6, 1) if ah.get("wind_kmh") is not None else None
        wind_ms = _w_avg([
            (_pick_val(hourly, "wind_speed_10m_ecmwf_ifs025", idx), w_ec),
            (_pick_val(hourly, "wind_speed_10m_ukmo_seamless", idx), w_uk),
            (w_app, w_ap),
            (_pick_val(hourly, "wind_speed_10m_gfs_seamless", idx), w_gf),
            (_pick_val(hourly, "wind_speed_10m_icon_seamless", idx), w_ic),
        ], 1)

        wd = _conservative_first(
            _pick_val(hourly, "wind_direction_10m_kma_seamless", idx),
            _pick_val(hourly, "wind_direction_10m_ecmwf_ifs025", idx),
            _pick_val(hourly, "wind_direction_10m_ukmo_seamless", idx),
            _pick_val(hourly, "wind_direction_10m_icon_seamless", idx),
            _pick_val(hourly, "wind_direction_10m_gfs_seamless", idx),
        )
        wind_dir = _deg_to_ko(wd)

        hum = _conservative_first(
            _pick_val(hourly, "relative_humidity_2m_kma_seamless", idx),
            _pick_val(hourly, "relative_humidity_2m_ecmwf_ifs025", idx),
            _pick_val(hourly, "relative_humidity_2m_ukmo_seamless", idx),
            _pick_val(hourly, "relative_humidity_2m_icon_seamless", idx),
            _pick_val(hourly, "relative_humidity_2m_gfs_seamless", idx),
        )
        uv = _conservative_first(
            _pick_val(hourly, "uv_index_kma_seamless", idx),
            _pick_val(hourly, "uv_index_ecmwf_ifs025", idx),
            _pick_val(hourly, "uv_index_ukmo_seamless", idx),
            _pick_val(hourly, "uv_index_icon_seamless", idx),
            _pick_val(hourly, "uv_index_gfs_seamless", idx),
        )
        wcode = _conservative_first(
            _pick_val(hourly, "weather_code_kma_seamless", idx),
            _pick_val(hourly, "weather_code_ecmwf_ifs025", idx),
            _pick_val(hourly, "weather_code_ukmo_seamless", idx),
            _pick_val(hourly, "weather_code_icon_seamless", idx),
            _pick_val(hourly, "weather_code_gfs_seamless", idx),
        )
        w_label, w_icon = _wmo_ko(wcode)

        temp_spread = (max(temps) - min(temps)) if len(temps) >= 2 else 0
        prob_spread = (max(probs) - min(probs)) if len(probs) >= 2 else 0
        if not temps:
            rel = {"emoji": "🔴", "level": "매우 낮음", "reason": "데이터 부족"}
        elif offset < 24 and temp_spread <= 2.5 and prob_spread <= 25:
            rel = {"emoji": "🟢", "level": "높음", "reason": "24h 이내·모델 일치"}
        elif offset < 24:
            rel = {"emoji": "🟡", "level": "보통", "reason": f"모델 편차(기온 {temp_spread:.1f}℃·강수 {prob_spread}%p)"}
        elif offset < 36 and temp_spread <= 3.5:
            rel = {"emoji": "🟡", "level": "보통", "reason": "24~36h 구간"}
        else:
            rel = {"emoji": "🟠", "level": "낮음", "reason": "기압계 변동성 확대"}

        if dt_obj.hour < 6 or dt_obj.hour >= 19:
            uv_disp = "0"
        elif uv is None:
            uv_disp = "데이터 없음"
        else:
            uv_disp = f"{round(uv, 1)}"

        hourly_36h.append({
            "time": t_str,
            "hour_label": dt_obj.strftime("%m/%d %H시"),
            "short_hour": dt_obj.strftime("%H시"),
            "is_midnight": dt_obj.hour == 0,
            "rel": rel,
            "weather": w_label,
            "icon": w_icon,
            "temp_c": round(temp_c, 1) if temp_c is not None else None,
            "feels_c": round(feels_c, 1) if feels_c is not None else None,
            "prob_pct": prob_pct,
            "rain_mm": round(rain_mm, 1),
            "snow_cm": round(snow_cm, 1),
            "wind_dir": wind_dir,
            "wind_ms": round(wind_ms, 1) if wind_ms is not None else None,
            "humidity": int(round(hum)) if hum is not None else None,
            "uv": uv_disp,
            "temp_range": f"{round(min(temps), 1)}~{round(max(temps), 1)}" if len(temps) >= 2 else "-",
            "models": {
                "ecmwf": round(t_ec, 1) if t_ec is not None else None,
                "ukmo": round(t_ukmo, 1) if t_ukmo is not None else None,
                "gfs": round(t_gfs, 1) if t_gfs is not None else None,
                "icon": round(t_icon, 1) if t_icon is not None else None,
                "apple": t_app,
            },
        })

    weekdays_ko = ["월", "화", "수", "목", "금", "토", "일"]
    if not hourly_36h:
        raise UpstreamDataError("Open-Meteo 예보에 시간별 데이터가 없습니다. 잠시 후 다시 시도해 주세요.")
    weekly = []
    for i, d_str in enumerate(daily_times[:8]):
        dt_d = datetime.strptime(d_str, "%Y-%m-%d").date()
        ad = apple_days.get(d_str, {})

        tmax_list = [v for v in (
            _pick_val(daily, "temperature_2m_max_kma_seamless", i),
            _bt("ecmwf", _pick_val(daily, "temperature_2m_max_ecmwf_ifs025", i)),
            _bt("ukmo", _pick_val(daily, "temperature_2m_max_ukmo_seamless", i)),
            _bt("icon", _pick_val(daily, "temperature_2m_max_icon_seamless", i)),
            _bt("gfs", _pick_val(daily, "temperature_2m_max_gfs_seamless", i)),
            _bt("apple", ad.get("high_c")),
        ) if v is not None]
        tmin_list = [v for v in (
            _pick_val(daily, "temperature_2m_min_kma_seamless", i),
            _bt("ecmwf", _pick_val(daily, "temperature_2m_min_ecmwf_ifs025", i)),
            _bt("ukmo", _pick_val(daily, "temperature_2m_min_ukmo_seamless", i)),
            _bt("icon", _pick_val(daily, "temperature_2m_min_icon_seamless", i)),
            _bt("gfs", _pick_val(daily, "temperature_2m_min_gfs_seamless", i)),
            _bt("apple", ad.get("low_c")),
        ) if v is not None]
        prob_list = [v for v in (
            _pick_val(daily, "precipitation_probability_max_kma_seamless", i),
            _pick_val(daily, "precipitation_probability_max_ecmwf_ifs025", i),
            _pick_val(daily, "precipitation_probability_max_ukmo_seamless", i),
            _pick_val(daily, "precipitation_probability_max_icon_seamless", i),
            _pick_val(daily, "precipitation_probability_max_gfs_seamless", i),
            ad.get("precipitation_chance"),
        ) if v is not None]
        rain_list = [v for v in (
            _pick_val(daily, "precipitation_sum_kma_seamless", i),
            _pick_val(daily, "precipitation_sum_ecmwf_ifs025", i),
            _pick_val(daily, "precipitation_sum_ukmo_seamless", i),
            _pick_val(daily, "precipitation_sum_icon_seamless", i),
            _pick_val(daily, "precipitation_sum_gfs_seamless", i),
        ) if v is not None]
        snow_list = [v for v in (
            _pick_val(daily, "snowfall_sum_kma_seamless", i),
            _pick_val(daily, "snowfall_sum_ecmwf_ifs025", i),
            _pick_val(daily, "snowfall_sum_ukmo_seamless", i),
            _pick_val(daily, "snowfall_sum_icon_seamless", i),
            _pick_val(daily, "snowfall_sum_gfs_seamless", i),
        ) if v is not None]
        wind_max_list = [v for v in (
            _pick_val(daily, "wind_speed_10m_max_kma_seamless", i),
            _pick_val(daily, "wind_speed_10m_max_ecmwf_ifs025", i),
            _pick_val(daily, "wind_speed_10m_max_ukmo_seamless", i),
            _pick_val(daily, "wind_speed_10m_max_icon_seamless", i),
            _pick_val(daily, "wind_speed_10m_max_gfs_seamless", i),
        ) if v is not None]

        med_tmax_pairs = [
            (_bt("ecmwf", _pick_val(daily, "temperature_2m_max_ecmwf_ifs025", i)), cal_w["ecmwf"]),
            (_bt("ukmo", _pick_val(daily, "temperature_2m_max_ukmo_seamless", i)), cal_w["ukmo"]),
            (_bt("apple", ad.get("high_c")), cal_w["apple"]),
            (_bt("gfs", _pick_val(daily, "temperature_2m_max_gfs_seamless", i)), cal_w["gfs"]),
            (_bt("icon", _pick_val(daily, "temperature_2m_max_icon_seamless", i)), cal_w["icon"]),
        ]
        med_tmin_pairs = [
            (_bt("ecmwf", _pick_val(daily, "temperature_2m_min_ecmwf_ifs025", i)), cal_w["ecmwf"]),
            (_bt("ukmo", _pick_val(daily, "temperature_2m_min_ukmo_seamless", i)), cal_w["ukmo"]),
            (_bt("apple", ad.get("low_c")), cal_w["apple"]),
            (_bt("gfs", _pick_val(daily, "temperature_2m_min_gfs_seamless", i)), cal_w["gfs"]),
            (_bt("icon", _pick_val(daily, "temperature_2m_min_icon_seamless", i)), cal_w["icon"]),
        ]
        vt_max = [(v, w) for v, w in med_tmax_pairs if v is not None]
        vt_min = [(v, w) for v, w in med_tmin_pairs if v is not None]
        tmin = round(sum(v * w for v, w in vt_min) / sum(w for _, w in vt_min), 1) if vt_min else None
        tmax = round(sum(v * w for v, w in vt_max) / sum(w for _, w in vt_max), 1) if vt_max else None
        tmin_spread_txt = f"{round(min(tmin_list), 1)}~{round(max(tmin_list), 1)}°" if len(tmin_list) >= 2 else "-"
        tmax_spread_txt = f"{round(min(tmax_list), 1)}~{round(max(tmax_list), 1)}°" if len(tmax_list) >= 2 else "-"
        med_prob_pairs = [
            (_pick_val(daily, "precipitation_probability_max_ecmwf_ifs025", i), cal_w["ecmwf"]),
            (_pick_val(daily, "precipitation_probability_max_ukmo_seamless", i), cal_w["ukmo"]),
            (ad.get("precipitation_chance"), cal_w["apple"]),
            (_pick_val(daily, "precipitation_probability_max_gfs_seamless", i), cal_w["gfs"]),
            (_pick_val(daily, "precipitation_probability_max_icon_seamless", i), cal_w["icon"]),
        ]
        med_rain_pairs = [
            (_pick_val(daily, "precipitation_sum_ecmwf_ifs025", i), cal_w["ecmwf"]),
            (_pick_val(daily, "precipitation_sum_ukmo_seamless", i), cal_w["ukmo"]),
            (_pick_val(daily, "precipitation_sum_gfs_seamless", i), cal_w["gfs"]),
            (_pick_val(daily, "precipitation_sum_icon_seamless", i), cal_w["icon"]),
        ]
        med_snow_pairs = [
            (_pick_val(daily, "snowfall_sum_ecmwf_ifs025", i), cal_w["ecmwf"]),
            (_pick_val(daily, "snowfall_sum_ukmo_seamless", i), cal_w["ukmo"]),
            (_pick_val(daily, "snowfall_sum_gfs_seamless", i), cal_w["gfs"]),
            (_pick_val(daily, "snowfall_sum_icon_seamless", i), cal_w["icon"]),
        ]
        med_wind_pairs = [
            (_pick_val(daily, "wind_speed_10m_max_ecmwf_ifs025", i), cal_w["ecmwf"]),
            (_pick_val(daily, "wind_speed_10m_max_ukmo_seamless", i), cal_w["ukmo"]),
            (_pick_val(daily, "wind_speed_10m_max_gfs_seamless", i), cal_w["gfs"]),
            (_pick_val(daily, "wind_speed_10m_max_icon_seamless", i), cal_w["icon"]),
        ]
        def _w_consensus(pairs, rnd=1):
            valid = [(v, w) for v, w in pairs if v is not None]
            return round(sum(v * w for v, w in valid) / sum(w for _, w in valid), rnd) if valid else None

        pmax_avg = _w_consensus(med_prob_pairs, 0)
        pmax = int(round(pmax_avg)) if pmax_avg is not None else None
        rmax = _w_consensus(med_rain_pairs, 1) or 0.0
        smax = _w_consensus(med_snow_pairs, 1) or 0.0
        wmax = _w_consensus(med_wind_pairs, 1)

        wcode = _conservative_first(
            _pick_val(daily, "weather_code_ecmwf_ifs025", i),
            _pick_val(daily, "weather_code_ukmo_seamless", i),
        )
        w_label, w_icon = _wmo_ko(wcode)
        precip_type = "강수 없음"  # 2시간 슬롯의 강수까지 보태서 아래에서 결정

        spread_t = round((max(tmin_list) - min(tmin_list)), 1) if len(tmin_list) >= 2 else 0
        spread_p = int(max(prob_list) - min(prob_list)) if len(prob_list) >= 2 else 0
        factors = []
        if i >= 3:
            factors.append("중기 구간 기압골 통과 시점 유동적")
        if spread_t >= 2.5:
            factors.append(f"최저기온 모델 편차 {spread_t}℃")
        if spread_p >= 30:
            factors.append(f"강수확률 모델 편차 {spread_p}%p")
        if wmax is not None and wmax >= 7.0:
            factors.append(f"돌풍 가능(최대 {wmax}m/s)")
        if not factors:
            factors.append("모델 간 일치도 양호")

        rel_day = "🟢 높음" if i <= 1 else ("🟡 보통" if i <= 3 else "🟠 낮음")

        # Build 2-hour slots (00, 02, 04, ..., 22) for this date from weighted consensus
        slots_3h = []
        for hr in (0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22):
            t_prefix = f"{d_str}T{hr:02d}:00"
            h_idx = None
            for hi, ts in enumerate(times):
                if ts == t_prefix:
                    h_idx = hi
                    break
            if h_idx is None:
                continue
            ah_s = apple_hours.get(t_prefix[:13], {})
            st_ec = _bt("ecmwf", _pick_val(hourly, "temperature_2m_ecmwf_ifs025", h_idx))
            st_uk = _bt("ukmo", _pick_val(hourly, "temperature_2m_ukmo_seamless", h_idx))
            st_ap = _bt("apple", ah_s.get("temperature_c"))
            st_gf = _bt("gfs", _pick_val(hourly, "temperature_2m_gfs_seamless", h_idx))
            st_ic = _bt("icon", _pick_val(hourly, "temperature_2m_icon_seamless", h_idx))
            s_temp = _w_consensus([(st_ec, cal_w["ecmwf"]), (st_uk, cal_w["ukmo"]), (st_ap, cal_w["apple"]), (st_gf, cal_w["gfs"]), (st_ic, cal_w["icon"])], 1)

            sp_prob_avg = _w_consensus([
                (_pick_val(hourly, "precipitation_probability_ecmwf_ifs025", h_idx), cal_w["ecmwf"]),
                (_pick_val(hourly, "precipitation_probability_ukmo_seamless", h_idx), cal_w["ukmo"]),
                (ah_s.get("precipitation_chance"), cal_w["apple"]),
                (_pick_val(hourly, "precipitation_probability_gfs_seamless", h_idx), cal_w["gfs"]),
                (_pick_val(hourly, "precipitation_probability_icon_seamless", h_idx), cal_w["icon"]),
            ], 0)
            sp_prob = int(round(sp_prob_avg)) if sp_prob_avg is not None else None
            sp_rain = _w_consensus([
                (_pick_val(hourly, "precipitation_ecmwf_ifs025", h_idx), cal_w["ecmwf"]),
                (_pick_val(hourly, "precipitation_ukmo_seamless", h_idx), cal_w["ukmo"]),
                (_pick_val(hourly, "precipitation_gfs_seamless", h_idx), cal_w["gfs"]),
                (_pick_val(hourly, "precipitation_icon_seamless", h_idx), cal_w["icon"]),
            ], 1) or 0.0
            sp_snow = _w_consensus([
                (_pick_val(hourly, "snowfall_ecmwf_ifs025", h_idx), cal_w["ecmwf"]),
                (_pick_val(hourly, "snowfall_ukmo_seamless", h_idx), cal_w["ukmo"]),
                (_pick_val(hourly, "snowfall_gfs_seamless", h_idx), cal_w["gfs"]),
                (_pick_val(hourly, "snowfall_icon_seamless", h_idx), cal_w["icon"]),
            ], 1) or 0.0
            sw_ms = _w_consensus([
                (_pick_val(hourly, "wind_speed_10m_ecmwf_ifs025", h_idx), cal_w["ecmwf"]),
                (_pick_val(hourly, "wind_speed_10m_ukmo_seamless", h_idx), cal_w["ukmo"]),
                (_pick_val(hourly, "wind_speed_10m_gfs_seamless", h_idx), cal_w["gfs"]),
                (_pick_val(hourly, "wind_speed_10m_icon_seamless", h_idx), cal_w["icon"]),
            ], 1)
            sw_code = _conservative_first(
                _pick_val(hourly, "weather_code_ecmwf_ifs025", h_idx),
                _pick_val(hourly, "weather_code_ukmo_seamless", h_idx),
            )
            sw_lbl, sw_ico = _wmo_ko(sw_code)
            if sp_prob is not None and sp_prob < 40 and sp_rain < 0.5 and sp_snow < 0.2 and sw_lbl in ("이슬비", "비", "눈"):
                sw_lbl, sw_ico = ("흐림", "☁️") if sp_prob >= 25 else ("구름 많음", "⛅")
            slots_3h.append({
                "hour": f"{hr:02d}시",
                "icon": sw_ico,
                "weather": sw_lbl,
                "temp_c": s_temp,
                "prob_pct": sp_prob,
                "rain_mm": sp_rain,
                "snow_cm": sp_snow,
                "wind_ms": sw_ms,
            })

        # 대표 날씨·아이콘은 2시간 슬롯의 실제 강수까지 반영해 정한다
        # (일 강수확률이 높은데도 흐림/구름 많음으로 뭉개지던 문제 수정)
        slot_max_prob = max([(s["prob_pct"] or 0) for s in slots_3h], default=0)
        slot_rain = round(sum((s["rain_mm"] or 0) for s in slots_3h), 1)
        slot_snow = round(sum((s["snow_cm"] or 0) for s in slots_3h), 1)
        slot_wet = any(
            (s["prob_pct"] or 0) >= 50 and ((s["rain_mm"] or 0) >= 0.2 or (s["snow_cm"] or 0) >= 0.1)
            for s in slots_3h
        )
        day_low = min([s["temp_c"] for s in slots_3h if s["temp_c"] is not None], default=tmin)
        day_prob = max(pmax or 0, slot_max_prob)
        day_rain = max(rmax, slot_rain)
        day_snow = max(smax, slot_snow)
        if day_snow >= 0.3 and ((day_low is not None and day_low <= 1.0) or day_snow * 5 >= day_rain):
            precip_type = "비/눈" if day_rain >= 0.5 else "눈"
        elif day_prob >= 50 and day_rain >= 0.5:
            precip_type = "비"
        elif day_prob >= 50 or day_rain >= 0.5 or slot_wet:
            precip_type = "한때 비"
        else:
            precip_type = "강수 없음"

        if precip_type != "강수 없음":
            w_label, w_icon = {
                "비": ("비", "🌧️"),
                "비/눈": ("비/눈", "🌨️"),
                "눈": ("눈", "❄️"),
                "한때 비": ("한때 비", "🌦️"),
            }[precip_type]
        elif w_label in ("이슬비", "비", "눈", "진눈깨비", "뇌우"):
            w_label, w_icon = ("흐림", "☁️") if day_prob >= 25 else ("구름 많음", "⛅")

        weekly.append({
            "day_idx": i,
            "date": d_str,
            "label": "오늘" if i == 0 else ("내일" if i == 1 else ("모레" if i == 2 else f"{i}일 뒤")),
            "date_ko": f"{dt_d.month}/{dt_d.day}({weekdays_ko[dt_d.weekday()]})",
            "weather": w_label,
            "icon": w_icon,
            "tmin": tmin,
            "tmax": tmax,
            "prob_pct": pmax,
            "rain_mm": rmax,
            "snow_cm": smax,
            "precip_type": precip_type,
            "wind_max": wmax,
            "rel": rel_day,
            "model_range": f"최저({tmin_spread_txt}) / 최고({tmax_spread_txt})",
            "variance": " · ".join(factors),
            "slots_3h": slots_3h,
        })

    now_cond_ko, now_icon = _apple_cond_ko(a_now.get("condition"))
    aq = apple.get("air_quality", {})
    today_d = weekly[0] if weekly else {}
    tomorrow_d = weekly[1] if len(weekly) > 1 else {}

    def _model_summary(base_rank, tier_hint, name, role, reason, suffix, weight_pct):
        bkey = _BIAS_KEY.get(suffix)
        t0_min = _bt(bkey, _pick_val(daily, f"temperature_2m_min_{suffix}", 0))
        t0_max = _bt(bkey, _pick_val(daily, f"temperature_2m_max_{suffix}", 0))
        t1_min = _bt(bkey, _pick_val(daily, f"temperature_2m_min_{suffix}", 1))
        t1_max = _bt(bkey, _pick_val(daily, f"temperature_2m_max_{suffix}", 1))
        p1 = _pick_val(daily, f"precipitation_probability_max_{suffix}", 1)
        r1 = _pick_val(daily, f"precipitation_sum_{suffix}", 1)
        err = _live_err(suffix)
        return {
            "sort_err": err if err is not None else 99.0,
            "base_rank": base_rank,
            "tier": tier_hint,
            "weight": f"{weight_pct}%",
            "source": name,
            "role": role,
            "reason": reason,
            "live_err": f"±{err}℃" if err is not None else "-",
            "today": f"{round(t0_min)}~{round(t0_max)}℃" if t0_min is not None and t0_max is not None else "확인 불가",
            "tomorrow": f"{round(t1_min)}~{round(t1_max)}℃" if t1_min is not None and t1_max is not None else "확인 불가",
            "tomorrow_rain": f"{int(round(p1))}% / {round(r1 or 0, 1)}mm" if p1 is not None else "확인 불가",
        }

    raw_models = [
        _model_summary(
            1, "최상", "ECMWF IFS (유럽중기센터)", "ecmwf_ifs025 (Windy 기본)",
            "세계 1위 중기·기압계 모델, 한반도 종관 기압계 강점",
            "ecmwf_ifs025", round(cal_w["ecmwf"] * 100, 1),
        ),
        {
            "sort_err": round(abs(a_now["temperature_c"] - obs_temp), 1) if (a_now.get("temperature_c") is not None and obs_temp is not None) else 1.5,
            "base_rank": 2,
            "tier": "상",
            "weight": f"{round(cal_w['apple'] * 100, 1)}%",
            "source": "Apple Weather (WeatherKit)",
            "role": "실황 · 기상청/글로벌 통합",
            "reason": "단기 24h 보정 우수 (격자 보정으로 시내 실측과 차이 날 수 있음)",
            "live_err": f"±{round(abs(a_now['temperature_c'] - obs_temp), 1)}℃" if (a_now.get("temperature_c") is not None and obs_temp is not None) else "-",
            "today": f"{apple_days.get(daily_times[0], {}).get('low_c', '-')}~{apple_days.get(daily_times[0], {}).get('high_c', '-')}℃" if daily_times else "-",
            "tomorrow": f"{apple_days.get(daily_times[1], {}).get('low_c', '-')}~{apple_days.get(daily_times[1], {}).get('high_c', '-')}℃" if len(daily_times) > 1 else "-",
            "tomorrow_rain": f"{apple_days.get(daily_times[1], {}).get('precipitation_chance', 0)}% / 세부량 미제공" if len(daily_times) > 1 else "-",
        },
        _model_summary(
            3, "상", "영국 기상청 (UKMO)", "ukmo_seamless (Unified Model)",
            "세계 3대 수치모델 · 한국 기상청 UM 모델 원형, 기압골·강수 강점",
            "ukmo_seamless", round(cal_w["ukmo"] * 100, 1),
        ),
        _model_summary(
            4, "보조", "미국 기상청 (NOAA GFS)", "gfs_seamless",
            "글로벌 장기 추세·대류 시그널 참고용 (내륙 기온 편차 큰 편)",
            "gfs_seamless", round(cal_w["gfs"] * 100, 1),
        ),
        _model_summary(
            5, "보조", "독일 기상청 (DWD ICON)", "icon_seamless",
            "기압골·바람장 교차검증 보조 모델",
            "icon_seamless", round(cal_w["icon"] * 100, 1),
        ),
    ]
    raw_models.sort(key=lambda m: (m["sort_err"], m["base_rank"]))
    medals = ["🥇 1순위", "🥈 2순위", "🥉 3순위", "4순위", "5순위", "6순위"]
    cross_check = []
    for idx_m, m in enumerate(raw_models):
        m["rank"] = idx_m + 1
        m["tier"] = medals[idx_m]
        cross_check.append(m)

    coldest_h = min(
        [h for h in hourly_36h if h["feels_c"] is not None],
        key=lambda x: x["feels_c"],
        default=None,
    )
    windiest_h = max(
        [h for h in hourly_36h if h["wind_ms"] is not None],
        key=lambda x: x["wind_ms"],
        default=None,
    )
    rain_hours = [h for h in hourly_36h if (h["prob_pct"] or 0) >= 40 or h["rain_mm"] >= 0.3 or h["snow_cm"] >= 0.2]

    risk_parts = []
    if coldest_h and coldest_h["feels_c"] <= 1.0:
        risk_parts.append(f"{coldest_h['hour_label']} 전후(체감 {coldest_h['feels_c']}℃·기온 {coldest_h['temp_c']}℃) — 영하권/살얼음·새벽 추위 주의")
    if rain_hours:
        risk_parts.append(f"{rain_hours[0]['hour_label']} 무렵 강수 가능성(최대 {max((h['prob_pct'] or 0) for h in rain_hours)}%)")
    if windiest_h and windiest_h["wind_ms"] >= 5.0:
        risk_parts.append(f"{windiest_h['hour_label']} 풍속 {windiest_h['wind_ms']}m/s({windiest_h['wind_dir']})")

    if not risk_parts:
        risk_window = "오늘~내일 중 특이 위험 기상 시간대는 크지 않으나, 일교차(새벽 저온) 체온 관리 유의"
    else:
        risk_window = " / ".join(risk_parts)

    mid_rain_days = [w for w in weekly[2:] if (w["prob_pct"] or 0) >= 50 or w["rain_mm"] >= 1.0 or w["snow_cm"] >= 0.3]
    if mid_rain_days:
        conv_eval = (
            f"단기 36시간 내 뚜렷한 대류 불안정·돌풍 징후는 낮으나, 중기({', '.join(d['date_ko'] for d in mid_rain_days)}) "
            f"기압골 통과 시 국지 강수 및 기온 하강(비→눈/진눈깨비 전환) 변동성에 유의하세요."
        )
    else:
        conv_eval = "단기 36시간 및 주간 전반에 걸쳐 강한 대류성 돌풍이나 집중호우 가능성은 낮습니다(최대 풍속 4~6m/s 수준)."

    aq_station = aq.get("station", {}).get("name")
    aq_dist = aq.get("station", {}).get("distance_km")
    now_temp = kma_obs["temp_c"] if (kma_obs and kma_obs.get("temp_c") is not None) else a_now.get("temperature_c")
    now_feels = kma_obs["feels_c"] if (kma_obs and kma_obs.get("feels_c") is not None) else a_now.get("feels_like_c")
    now_hum = kma_obs["humidity"] if (kma_obs and kma_obs.get("humidity") is not None) else a_now.get("humidity")
    now_wind_ms = kma_obs["wind_ms"] if (kma_obs and kma_obs.get("wind_ms") is not None) else (round(a_now["wind_kmh"] / 3.6, 1) if a_now.get("wind_kmh") is not None else None)
    now_wind_dir = kma_obs["wind_dir"] if (kma_obs and kma_obs.get("wind_dir") and kma_obs["wind_dir"] != "-") else _wind_dir_ko(a_now.get("wind_direction"))

    one_liner = _compose_one_liner(
        now_kst,
        hourly_36h,
        weekly,
        air_quality={
            "pm10": (aq.get("pm10") or {}).get("value"),
            "pm10_grade": (aq.get("pm10") or {}).get("grade_1h"),
            "pm25": (aq.get("pm25") or {}).get("value"),
            "pm25_grade": (aq.get("pm25") or {}).get("grade_1h"),
        },
        now={
            "temp_c": now_temp,
            "feels_c": now_feels,
            "humidity": now_hum,
            "wind_ms": now_wind_ms,
        },
    )

    if kma_obs and kma_obs.get("temp_c") is not None:
        station_disp = f"기상청 {kma_obs['station']} 관측소({kma_obs['distance_km']}km) · 에어코리아 {aq_station or '-'}"
    elif station_label == "자동" and aq_station:
        station_disp = f"에어코리아 {aq_station} 측정소 ({aq_dist}km)" if aq_dist is not None else f"에어코리아 {aq_station}"
    else:
        station_disp = station_label + (f" · 에어코리아 {aq_station}" if aq_station else "")

    return {
        "mode": mode,
        "gps_meta": gps_meta,
        "place": place_label,
        "station": station_disp,
        "obs_label": obs_label,
        "obs_warning": obs_warning,
        "coords": {"lat": round(lat, 5), "lon": round(lon, 5)},
        "updated_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "next_hour_kst": next_hour.strftime("%Y-%m-%d %H:%M KST"),
        "now": {
            "temp_c": now_temp,
            "feels_c": now_feels,
            "condition": now_cond_ko,
            "icon": now_icon,
            "humidity": now_hum,
            "wind_ms": now_wind_ms,
            "wind_dir": now_wind_dir,
            "uv": a_now.get("uv_index", 0),
            "today_low": today_d.get("tmin"),
            "today_high": today_d.get("tmax"),
            "sunrise": apple_days.get(daily_times[0], {}).get("sunrise", "07:32") if daily_times else "07:32",
            "sunset": apple_days.get(daily_times[0], {}).get("sunset", "17:14") if daily_times else "17:14",
            "alerts_available": apple.get("alerts_available", False),
        },
        "air_quality": {
            "station": aq_station or "-",
            "distance_km": aq_dist,
            "pm10": aq.get("pm10", {}).get("value"),
            "pm10_grade": aq.get("pm10", {}).get("grade_1h"),
            "pm25": aq.get("pm25", {}).get("value"),
            "pm25_grade": aq.get("pm25", {}).get("grade_1h"),
            "attribution": aq.get("attribution", "[AirKorea · 한국환경공단](https://www.airkorea.or.kr/)"),
        },
        "cross_check": cross_check,
        "calibration": {
            "round": cal_samples,
            "round_text": f"{cal_samples}회차" if cal_samples else "초기",
            "updated_kst": cal_updated,
            "weights": {k: round(v * 100, 1) for k, v in cal_w.items()},
            "final_due": "2026-12-31 12:01 (12회차 · 낮 표본 1회 추가)",
            "schedule": CAL_AUTO_STATUS,
            "auto_status": CAL_AUTO_STATUS,
            "sample_note": CAL_SAMPLE_NOTE,
        },
        "calibration_note": (
            f"{cal_updated or '초기'} KST 실황 보정({cal_samples}회차) 반영 · 기온 편향 보정 포함" if cal_samples
            else "실황 보정 데이터 수집 중(초기 기본 가중치 적용)"
        ),
        "calibration_bias_note": (
            f"기온 편향 보정(실측−모델예측 {cal_samples}회차 평균 → 적용값 · 감쇠 0.75·상한 ±2.5℃): "
            + " · ".join(
                f"{k.upper()} {cal_bias_raw[k]:+.2f}→{cal_bias[k]:+.2f}℃"
                for k in ("ecmwf", "ukmo", "gfs", "icon", "apple")
                if cal_bias_raw.get(k) is not None
            )
            if cal_samples and any(cal_bias_raw.get(k) is not None for k in cal_bias_raw)
            else "기온 편향 보정: 표본 수집 중(보정 없음)"
        ),
        "calibration_weights_note": (
            "반영 가중치 — ECMWF {0}% · UKMO {1}% · GFS {2}% · ICON {3}% · Apple {4}% (합계 100% · {5})".format(
                round(cal_w['ecmwf'] * 100, 1), round(cal_w['ukmo'] * 100, 1), round(cal_w['gfs'] * 100, 1),
                round(cal_w['icon'] * 100, 1), round(cal_w['apple'] * 100, 1),
                CAL_AUTO_STATUS,
            )
        ),
        "model_exclusion_note": JMA_EXCLUSION_NOTE,
        "calibration_plan": f"{CAL_AUTO_STATUS} · {CAL_SAMPLE_NOTE}",
        "calibration_sample_note": CAL_SAMPLE_NOTE,
        "conservative_note": (
            f"실황 비교 보정 {cal_samples}회차 반영 ({cal_updated or '초기'} 기준) · "
            f"가중치: ECMWF {round(cal_w['ecmwf']*100, 1)}% · UKMO {round(cal_w['ukmo']*100, 1)}% · "
            f"GFS {round(cal_w['gfs']*100, 1)}% · ICON {round(cal_w['icon']*100, 1)}% · "
            f"Apple {round(cal_w['apple']*100, 1)}% · {JMA_EXCLUSION_NOTE}"
        ),
        "calibration_scorecard": (
            f"누적 오차 성적표(MAE · {cal_samples}회차): " + " · ".join(
                f"{k.upper()} {v:.2f}℃"
                for k, v in sorted(
                    [(k, v) for k, v in (cal_mae or {}).items() if v is not None and k in DEFAULT_WEIGHTS],
                    key=lambda kv: kv[1],
                )
            )
            if any(v is not None for v in (cal_mae or {}).values())
            else "누적 오차 성적표(MAE): 보정 데이터 수집 중"
        ),
        "unavailable_items": [
            "기관 비교 표의 '실황 오차'는 기온 편향 보정 전 원시 모델 오차입니다(가중치 산출 근거).",
            "Open-Meteo KMA 수치모델 원시값: API 일시 미제공(null) — Apple Weather 내 기상청 통합 실황으로 대체 반영",
            "실시간 기상청 레이더 합성 영상 원시 프레임: 확인 불가",
            "수치모델 원시 GRIB2 등압선/상층 일기도: 확인 불가",
        ],
        "hourly_36h": hourly_36h,
        "weekly": weekly,
        "hazards": {
            "convection_gust": conv_eval,
            "risk_window": risk_window,
            "one_liner": one_liner,
        },
        "attributions": {
            "apple": apple.get("attribution", "[&#xF8FF; Weather](https://developer.apple.com/weatherkit/data-source-attribution/)"),
            "airkorea": aq.get("attribution", "[AirKorea · 한국환경공단](https://www.airkorea.or.kr/)"),
            "open_meteo": "Open-Meteo (ECMWF · UKMO · NOAA GFS · DWD ICON)",
        },
    }


@app.get("/api/load")
def load():
    # TTL 안의 최신 캐시는 그대로 돌려준다. 오래됐으면 새로 조회해 보고,
    # 실패하면 그릴 수 있는 마지막 정상 캐시를 기준 시각·경고와 함께 돌려준다(캐시는 보존).
    cached, cached_at = _cache_get_entry("weather_oebuk_v11", allow_stale=True)
    if cached is not None and cached_at is not None and (time.time() - cached_at <= CACHE_TTL_SEC):
        return jsonify(cached)
    try:
        payload = _build_payload(DEFAULT_LAT, DEFAULT_LON, DEFAULT_PLACE, DEFAULT_STATION, mode="default")
        _cache_put("weather_oebuk_v11", payload)
        return jsonify(payload)
    except UpstreamDataError:
        if cached is None:
            raise
        stale = dict(cached)
        stale["stale_notice"] = (
            "저장된 이전 조회값을 보여주고 있습니다 — 기준 시각 "
            f"{stale.get('updated_kst', '알 수 없음')} (최신 갱신 실패 또는 지연)"
        )
        return jsonify(stale)


@app.post("/api/refresh")
def refresh():
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise BadRequestError("요청 형식이 올바르지 않습니다.")
    lat, lon = _parse_lat_lon(body, required=False)
    if lat is not None and lon is not None:
        place = body.get("place") or _reverse_geocode(lat, lon)
        mode = body.get("mode", "gps")
        if mode not in ("default", "gps", "search"):
            mode = "gps"
        station = DEFAULT_STATION if mode == "default" else "자동"
        # 실패(UpstreamDataError)는 errorhandler가 502로 돌려주고, 캐시는 그대로 둔다(절대 덮지 않는다).
        payload = _build_payload(lat, lon, place, station, mode=mode, gps_meta=body.get("gps_meta"))
        return jsonify(payload)
    payload = _build_payload(DEFAULT_LAT, DEFAULT_LON, DEFAULT_PLACE, DEFAULT_STATION, mode="default")
    _cache_put("weather_oebuk_v11", payload)
    return jsonify(payload)


@app.post("/api/location-weather")
def location_weather():
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise BadRequestError("요청 형식이 올바르지 않습니다.")
    # 좌표(lat·lon)는 브라우저 GPS가 보낸 값만 쓴다. 없으면 400 — 서버에 연결된 기기 위치를 대신 쓰지 않는다
    # (미니앱을 공유했을 때 타인에게 호출자의 위치가 노출되지 않게).
    lat, lon = _parse_lat_lon(body, required=True)
    place = _reverse_geocode(lat, lon)
    gps_meta = {"source": "브라우저 GPS", "accuracy_m": body.get("accuracy")}
    payload = _build_payload(lat, lon, place, "자동", mode="gps", gps_meta=gps_meta)
    return jsonify(payload)


@app.post("/api/search-weather")
def search_weather():
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise BadRequestError("요청 형식이 올바르지 않습니다.")
    q = str(body.get("query") or "").strip()
    if not q:
        raise BadRequestError("검색할 지역명을 입력해 주세요.")
    try:
        geo = _geocode_place(q)
    except Exception:
        raise UpstreamDataError("지역 검색 서비스에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.", status=503)
    if not geo:
        return jsonify(ok=False, error=f"'{q}' 위치를 찾지 못했습니다."), 404
    lat = float(geo["latitude"])
    lon = float(geo["longitude"])
    place = geo.get("address") or q
    payload = _build_payload(lat, lon, place, "자동", mode="search", gps_meta={"source": f"지역 검색: {q}"})
    return jsonify(payload)


@app.errorhandler(BadRequestError)
def handle_bad_request(e):
    # 입력 오류는 400 JSON으로 돌려준다 (잘못된 좌표 "abc", 범위 초과, 좌표 누락 등).
    return jsonify(ok=False, error=e.message), e.status


@app.errorhandler(UpstreamDataError)
def handle_upstream_error(e):
    # 예보 원천 조회 실패 — 내부 예외 문자열 대신 사용자용 메시지만 내보낸다.
    return jsonify(ok=False, error=e.message), e.status


@app.errorhandler(HTTPException)
def handle_http_exception(e):
    # 404·405 등 HTTP 오류는 해당 상태 코드 그대로 JSON으로 돌려준다.
    code = e.code or 500
    if code == 404:
        msg = "요청한 경로를 찾을 수 없습니다."
    elif code == 405:
        msg = "지원하지 않는 요청 방식입니다."
    elif code == 400:
        msg = "요청이 올바르지 않습니다."
    elif code >= 500:
        msg = "일시적인 서버 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
    else:
        msg = "요청을 처리할 수 없습니다."
    return jsonify(ok=False, error=msg), code


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    # 내부 예외 문자열(str(e))을 외부에 노출하지 않는다.
    try:
        app.logger.exception("unhandled server error")
    except Exception:
        pass
    return jsonify(ok=False, error="일시적인 서버 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."), 500
