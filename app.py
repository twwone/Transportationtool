from __future__ import annotations
import os
import time
import threading
import random
import hashlib
import hmac
import secrets
import math
import re  as _re
import json as _json
import urllib.parse as _urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime as _dt, timezone as _tz, timedelta as _td
import requests as _requests
from flask import Flask, render_template, request, jsonify, redirect
from dotenv import load_dotenv

load_dotenv()
load_dotenv(".env.local", override=True)  # 本機 vercel dev 注入的 KV 環境變數

app = Flask(__name__)


_asset_ver_cache: dict = {}


@app.context_processor
def _inject_asset_ver():
    """靜態檔網址帶內容雜湊（?v=），檔案一改網址就變，避開 sw.js 的 stale-while-revalidate 舊快取"""
    def asset_ver(filename: str) -> str:
        if app.debug or filename not in _asset_ver_cache:
            with open(os.path.join(app.static_folder, filename), "rb") as f:
                _asset_ver_cache[filename] = hashlib.md5(f.read()).hexdigest()[:8]
        return _asset_ver_cache[filename]
    return {"asset_ver": asset_ver}

# ──────────────────────────────────────────────
#  TDX API（桃園機場捷運即時資料）
# ──────────────────────────────────────────────
_tdx_cache: dict = {"token": None, "expires_at": 0.0}
_tdx_lock         = threading.Lock()
_tdx_refresh_lock = threading.Lock()  # 確保同時只有一個執行緒去刷新 token

_MRT_STATIONS = [
    {"id": "A1",   "name": "台北車站"},
    {"id": "A2",   "name": "三重站"},
    {"id": "A3",   "name": "新北產業園區站"},
    {"id": "A4",   "name": "新莊副都心站"},
    {"id": "A5",   "name": "泰山站"},
    {"id": "A6",   "name": "泰山貴和站"},
    {"id": "A7",   "name": "體育大學站"},
    {"id": "A8",   "name": "長庚醫院站"},
    {"id": "A9",   "name": "林口站"},
    {"id": "A10",  "name": "山鼻站"},
    {"id": "A11",  "name": "坑口站"},
    {"id": "A12",  "name": "機場第一航廈站"},
    {"id": "A13",  "name": "機場第二航廈站"},
    {"id": "A14a", "name": "機場旅館站"},
    {"id": "A15",  "name": "大園站"},
    {"id": "A16",  "name": "橫山站"},
    {"id": "A17",  "name": "領航站"},
    {"id": "A18",  "name": "高鐵桃園站"},
    {"id": "A19",  "name": "桃園體育園區站"},
    {"id": "A20",  "name": "興南站"},
    {"id": "A21",  "name": "環北站"},
]

def _redis_get(key: str) -> str | None:
    url   = os.environ.get("KV_REST_API_URL", "")
    token = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not token:
        return None
    try:
        r = _requests.post(url, headers={"Authorization": f"Bearer {token}"},
                           json=["GET", key], timeout=3)
        return r.json().get("result")
    except Exception:
        return None

def _redis_set(key: str, value: str, ex: int):
    url   = os.environ.get("KV_REST_API_URL", "")
    token = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not token:
        return
    try:
        _requests.post(url, headers={"Authorization": f"Bearer {token}"},
                       json=["SET", key, value, "EX", ex], timeout=3)
    except Exception:
        pass

def _get_tdx_token() -> str | None:
    client_id     = os.environ.get("TDX_CLIENT_ID", "")
    client_secret = os.environ.get("TDX_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        return None
    now = time.time()
    with _tdx_lock:
        if _tdx_cache["token"] and now < _tdx_cache["expires_at"] - 60:
            return _tdx_cache["token"]
    # 同時只允許一個執行緒去刷新；其他執行緒等待後直接讀快取
    with _tdx_refresh_lock:
        with _tdx_lock:
            if _tdx_cache["token"] and time.time() < _tdx_cache["expires_at"] - 60:
                return _tdx_cache["token"]
        # 冷啟動先嘗試從 Redis 讀取跨執行個體快取的 token
        cached = _redis_get("tdx:token")
        if cached:
            parts = cached.split("|", 1)
            if len(parts) == 2:
                try:
                    exp = float(parts[0])
                    if time.time() < exp - 60:
                        with _tdx_lock:
                            _tdx_cache["token"]      = parts[1]
                            _tdx_cache["expires_at"] = exp
                        return parts[1]
                except Exception:
                    pass
        try:
            resp = _requests.post(
                "https://tdx.transportdata.tw/auth/realms/TDXConnect"
                "/protocol/openid-connect/token",
                data={
                    "grant_type":    "client_credentials",
                    "client_id":     client_id,
                    "client_secret": client_secret,
                },
                timeout=10,
            )
            data  = resp.json()
            token = data.get("access_token")
            expires_in = data.get("expires_in", 86400)
            exp_ts = time.time() + expires_in
            with _tdx_lock:
                _tdx_cache["token"]      = token
                _tdx_cache["expires_at"] = exp_ts
            # 寫入 Redis，讓其他冷啟動的執行個體可以直接拿到 token
            _redis_set("tdx:token", f"{exp_ts}|{token}", int(expires_in) - 120)
            return token
        except Exception:
            with _tdx_lock:
                return _tdx_cache.get("token")

# ──────────────────────────────────────────────
#  首頁（交通工具選單）
# ──────────────────────────────────────────────
@app.route("/sw.js")
def sw():
    from flask import send_from_directory, make_response
    resp = make_response(send_from_directory("static", "sw.js"))
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    """iOS 找不到頁面指定的圖示時會來根目錄拿"""
    return app.send_static_file("icon-180.png")

@app.route("/")
def home():
    return render_template("home.html")

# ──────────────────────────────────────────────
#  機場捷運
# ──────────────────────────────────────────────
@app.route("/mrt")
def mrt():
    return render_template(
        "mrt.html",
        stations=_MRT_STATIONS,
        has_tdx=bool(os.environ.get("TDX_CLIENT_ID")),
    )

_mrt_cache: dict = {"data": None, "expires_at": 0.0}
_mrt_lock = threading.Lock()

# ─── Siri 通勤捷徑設定（依個人需求修改這四行）────────
_SIRI_STATION_ID   = "A18"        # 站點代碼，例如 A18 = 高鐵桃園站
_SIRI_STATION_NAME = "高鐵桃園站"  # 顯示用中文站名
_SIRI_DIRECTION    = 0             # 0 = 往台北/機場方向；1 = 往環北方向
_SIRI_DIR_LABEL    = "往機場"      # 訊息裡顯示的方向文字

def _get_mrt_data(token: str):
    """命中 30 秒快取就直接回傳，否則重打 TDX 並更新快取；失敗時回傳舊快取（可能為 None）。"""
    with _mrt_lock:
        if _mrt_cache["data"] and time.time() < _mrt_cache["expires_at"]:
            return _mrt_cache["data"]
    try:
        resp = _requests.get(
            "https://tdx.transportdata.tw/api/basic/v2/Rail/Metro/LiveBoard/TYMC",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params={"$format": "JSON"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        with _mrt_lock:
            _mrt_cache["data"] = data
            _mrt_cache["expires_at"] = time.time() + 30
        return data
    except Exception:
        with _mrt_lock:
            return _mrt_cache.get("data")

@app.route("/api/mrt/siri")
def mrt_siri():
    use_text = bool(request.args.get("text"))
    fallback_msg = "抱歉，目前無法取得機場捷運即時資料，請稍後再試。"

    # URL 參數優先，沒帶就用預設值
    station_id = request.args.get("station", _SIRI_STATION_ID)
    try:
        direction = int(request.args.get("dir", _SIRI_DIRECTION))
    except ValueError:
        direction = _SIRI_DIRECTION

    station_info = next((s for s in _MRT_STATIONS if s["id"] == station_id), None)
    station_name = station_info["name"] if station_info else station_id
    dir_label = "往台北" if direction == 0 else "往環北"

    def _resp(msg):
        if use_text:
            from flask import Response
            return Response(msg, mimetype="text/plain; charset=utf-8")
        return jsonify({"siri_message": msg})

    token = _get_tdx_token()
    if not token:
        return _resp(fallback_msg)

    data = _get_mrt_data(token)
    if not data:
        return _resp(fallback_msg)

    trains = [
        t for t in data
        if t.get("StationID") == station_id
        and t.get("Direction") == direction
    ]
    if not trains:
        return _resp(f"目前 {station_name} {dir_label} 無即時班次資料。")

    now_ts = time.time()
    best, best_mins = None, None
    for t in trains:
        raw = t.get("EstimatedArrivalTime", "")
        if not raw:
            continue
        try:
            arrival = _dt.fromisoformat(raw)
            if arrival.tzinfo is None:
                arrival = arrival.replace(tzinfo=_tz(_td(hours=8)))
            mins = (arrival.timestamp() - now_ts) / 60
            if mins < 0:
                continue
            if best_mins is None or mins < best_mins:
                best_mins, best = mins, t
        except Exception:
            continue

    if best is None:
        return _resp(f"目前 {station_name} {dir_label} 無即時班次資料。")

    type_raw = best.get("TrainTypeName", {})
    train_type = type_raw.get("Zh_tw", "列車") if isinstance(type_raw, dict) else str(type_raw or "列車")

    mins = round(best_mins)
    if mins <= 0:
        msg = f"下一班{dir_label}的{train_type}即將進站，請盡快前往月台。"
    else:
        msg = f"下一班{dir_label}的{train_type}還有 {mins} 分鐘進站，請把握時間。"

    return _resp(msg)

@app.route("/api/mrt/liveboard")
def mrt_liveboard():
    token = _get_tdx_token()
    if not token:
        return jsonify({"error": "TDX_CLIENT_ID / TDX_CLIENT_SECRET 未設定", "configured": False}), 503
    data = _get_mrt_data(token)
    if data is None:
        return jsonify({"error": "TDX API 暫時無法連線", "configured": True}), 500
    with _mrt_lock:
        is_stale = time.time() >= _mrt_cache["expires_at"]
    result = {"configured": True, "data": data}
    if is_stale:
        result["stale"] = True
    return jsonify(result)


_timetable_cache: dict = {"data": None, "expires_at": 0.0}
_timetable_lock = threading.Lock()

def _get_mrt_timetable(token: str):
    with _timetable_lock:
        if _timetable_cache["data"] is not None and time.time() < _timetable_cache["expires_at"]:
            return _timetable_cache["data"]
    try:
        resp = _requests.get(
            "https://tdx.transportdata.tw/api/basic/v2/Rail/Metro/StationTimeTable/TYMC",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params={"$format": "JSON"},
            timeout=15,
        )
        resp.raise_for_status()
        raw  = resp.json()
        data = raw if isinstance(raw, list) else raw.get("data", [])
        with _timetable_lock:
            _timetable_cache["data"] = data
            _timetable_cache["expires_at"] = time.time() + 3600
        return data
    except Exception:
        with _timetable_lock:
            return _timetable_cache.get("data") or []

@app.route("/api/mrt/timetable")
def mrt_timetable_api():
    token = _get_tdx_token()
    if not token:
        return jsonify({"configured": False, "data": []})
    data = _get_mrt_timetable(token)
    return jsonify({"configured": True, "data": data})


# ──────────────────────────────────────────────
#  TIAS（航空資訊看板）
#  資料來源：TDX 交通部 FIDS 即時到離站 API
# ──────────────────────────────────────────────

# 可擴充：新增 {"code": "XX", "name": "..."} 即可納入過濾
_TIAS_AIRLINES = [
    {"code": "AK", "name": "AirAsia"},
    {"code": "FD", "name": "Thai AirAsia"},
    {"code": "QZ", "name": "AirAsia Indonesia"},
    {"code": "Z2", "name": "AirAsia Philippines"},
    {"code": "XT", "name": "AirAsia X Indonesia"},
    {"code": "D7", "name": "AirAsia X"},
    {"code": "XJ", "name": "Thai AirAsia X"},
]
_TIAS_CODES = {a["code"] for a in _TIAS_AIRLINES}
_TIAS_TTL   = 30  # 秒，與 MRT 模組一致

_tias_cache = {"arr": None, "dep": None, "expires_at": 0.0}
_tias_lock  = threading.Lock()

_TDX_FIDS    = "https://tdx.transportdata.tw/api/basic/v2/Air/FIDS/Airport"
_TDX_AIRLINE = "https://tdx.transportdata.tw/api/basic/v2/Air/Airline"
_TDX_AIRPORT = "https://tdx.transportdata.tw/api/basic/v2/Air/Airport"

# 元資料快取（航空公司 / 機場）：靜態資料，24 小時刷一次
_META_TTL   = 86400
_meta_cache: dict = {"airlines": {}, "airports": {}, "expires_at": 0.0}
_meta_lock  = threading.Lock()


def _fetch_metadata() -> tuple[dict, dict]:
    """回傳 (airline_map, airport_map)；24 h 快取，失敗時保留舊資料。

    airline_map  = { "AK": {"zh": "亞洲航空", "en": "AirAsia"}, ... }
    airport_map  = { "TPE": {"zh": "桃園", "en": "Taoyuan", "ap_zh": "桃園國際機場"}, ... }
    """
    with _meta_lock:
        if _meta_cache["airlines"] and time.time() < _meta_cache["expires_at"]:
            return _meta_cache["airlines"], _meta_cache["airports"]

    token = _get_tdx_token()
    if not token:
        with _meta_lock:
            return _meta_cache["airlines"], _meta_cache["airports"]

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    # ── 航空公司 ──
    airline_map: dict[str, dict] = {}
    try:
        r = _requests.get(
            _TDX_AIRLINE, headers=headers,
            params={"$format": "JSON", "$top": 2000}, timeout=8,
        )
        r.raise_for_status()
        body = r.json()
        for a in (body if isinstance(body, list) else body.get("data", [])):
            code = a.get("AirlineID", "")
            if not code:
                continue
            name = a.get("AirlineName", {})
            airline_map[code] = {
                "zh": name.get("Zh_tw", "") if isinstance(name, dict) else "",
                "en": name.get("En",    "") if isinstance(name, dict) else str(name or ""),
            }
    except Exception:
        pass

    # ── 機場 ──
    airport_map: dict[str, dict] = {}
    try:
        r = _requests.get(
            _TDX_AIRPORT, headers=headers,
            params={"$format": "JSON", "$top": 2000}, timeout=8,
        )
        r.raise_for_status()
        body = r.json()
        for a in (body if isinstance(body, list) else body.get("data", [])):
            # TDX v2 AirportID 即 IATA 三碼，與 FIDS DepartureAirportID 對應
            iata = a.get("AirportID", "")
            if not iata:
                continue
            city = a.get("CityName", {})
            apn  = a.get("AirportName", {})
            airport_map[iata] = {
                "zh":    city.get("Zh_tw", "") if isinstance(city, dict) else "",
                "en":    city.get("En",    "") if isinstance(city, dict) else "",
                "ap_zh": apn.get("Zh_tw",  "") if isinstance(apn,  dict) else "",
            }
    except Exception:
        pass

    with _meta_lock:
        if airline_map:
            _meta_cache["airlines"] = airline_map
        if airport_map:
            _meta_cache["airports"] = airport_map
        # 兩者都成功才快取完整 24h；任一失敗 5 分鐘後重試
        both_ok = bool(airline_map) and bool(airport_map)
        _meta_cache["expires_at"] = time.time() + (_META_TTL if both_ok else 300)
        return _meta_cache["airlines"], _meta_cache["airports"]

_TIAS_REDIS_TTL = 120  # Vercel 冷啟動時從 Redis 撈快取，最多 2 分鐘舊

def _fetch_tias():
    """命中 30 秒 in-memory 快取就直接回傳，否則先試 Redis（跨 Vercel instance），
    再打 TDX FIDS。入港/出港平行請求，最差只等 1 次 timeout 而非 2 次。
    任一方向 API 失敗時保留舊快取，避免回傳空資料覆蓋正常資料。"""
    with _tias_lock:
        if _tias_cache["arr"] is not None and time.time() < _tias_cache["expires_at"]:
            return _tias_cache["arr"], _tias_cache["dep"], True
        stale = (_tias_cache.get("arr"), _tias_cache.get("dep"))

    # ── Vercel 冷啟動：先試 Redis 快取（其他 instance 2 分鐘內存進去的）──
    try:
        r_arr = _redis_get("tias:arr")
        r_dep = _redis_get("tias:dep")
        if r_arr and r_dep:
            arr = _json.loads(r_arr)
            dep = _json.loads(r_dep)
            with _tias_lock:
                _tias_cache["arr"] = arr
                _tias_cache["dep"] = dep
                _tias_cache["expires_at"] = time.time() + _TIAS_TTL
            return arr, dep, True
    except Exception:
        pass

    token = _get_tdx_token()
    if not token:
        if stale[0] is not None:
            return stale[0], stale[1], True
        return None, None, False

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    now_tw  = _dt.now(_tz(_td(hours=8)))
    today     = now_tw.strftime("%Y-%m-%d")
    yesterday = (now_tw - _td(days=1)).strftime("%Y-%m-%d")
    valid_dates = {today, yesterday}

    def _get(direction: str, time_field: str) -> tuple:
        try:
            r = _requests.get(
                f"{_TDX_FIDS}/{direction}/TPE",
                headers=headers,
                # $top=2000 確保取到今天+昨天的班機（凌晨班機 FlightDate 可能是前一天）
                params={"$format": "JSON", "$top": 2000, "$orderby": "FlightDate desc"},
                timeout=25,
            )
            r.raise_for_status()
            body = r.json()
            data = body if isinstance(body, list) else body.get("data", [])
            filtered = [f for f in data if f.get("FlightDate", "") in valid_dates]
            filtered.sort(key=lambda f: f.get(time_field, ""))
            return filtered, True
        except Exception:
            return [], False

    # ── 平行發送入港 / 出港兩支 API（最差等 1 個 timeout 而非 2 個）──
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_arr = pool.submit(_get, "Arrival",   "ScheduleArrivalTime")
        fut_dep = pool.submit(_get, "Departure", "ScheduleDepartureTime")
        arr, arr_ok = fut_arr.result()
        dep, dep_ok = fut_dep.result()

    # 任一方向失敗：優先用剛拿到的成功資料 + 舊快取補另一邊
    if not arr_ok or not dep_ok:
        if stale[0] is not None:
            final_arr = arr if arr_ok else stale[0]
            final_dep = dep if dep_ok else stale[1]
            with _tias_lock:
                _tias_cache["arr"] = final_arr
                _tias_cache["dep"] = final_dep
                _tias_cache["expires_at"] = time.time() + _TIAS_TTL
            return final_arr, final_dep, True
        if arr_ok or dep_ok:
            return arr, dep, True
        return None, None, False

    with _tias_lock:
        _tias_cache["arr"] = arr
        _tias_cache["dep"] = dep
        _tias_cache["expires_at"] = time.time() + _TIAS_TTL

    # ── 同步寫 Redis，讓冷啟動的 instance 2 分鐘內不需重打 TDX ──
    try:
        _redis_set("tias:arr", _json.dumps(arr, ensure_ascii=False), _TIAS_REDIS_TTL)
        _redis_set("tias:dep", _json.dumps(dep, ensure_ascii=False), _TIAS_REDIS_TTL)
    except Exception:
        pass

    return arr, dep, True


@app.route("/tias")
def tias():
    return render_template("tias.html")


@app.route("/api/tias/flights")
def tias_flights_api():
    has_creds = bool(os.environ.get("TDX_CLIENT_ID") and os.environ.get("TDX_CLIENT_SECRET"))
    arr_all, dep_all, ok = _fetch_tias()
    if not ok:
        if not has_creds:
            return jsonify({"error": "TDX_CLIENT_ID / TDX_CLIENT_SECRET 未設定", "configured": False}), 503
        return jsonify({"error": "TDX API 暫時無法連線，請稍後再試", "configured": True, "retry": True}), 503

    airline_map, airport_map = _fetch_metadata()

    # 只回傳本次航班裡實際出現的代碼，避免傳送全球 2000 筆進瀏覽器造成記憶體崩潰
    all_flights = arr_all + dep_all
    used_airlines = {f.get("AirlineID") for f in all_flights if f.get("AirlineID")}
    used_airports = {
        code for f in all_flights
        for code in (f.get("DepartureAirportID"), f.get("ArrivalAirportID"))
        if code
    }
    filtered_airline_map = {k: v for k, v in airline_map.items() if k in used_airlines}
    filtered_airport_map = {k: v for k, v in airport_map.items() if k in used_airports}

    return jsonify({
        "configured":     True,
        "arrivals":       [f for f in arr_all if f.get("AirlineID") in _TIAS_CODES],
        "departures":     [f for f in dep_all if f.get("AirlineID") in _TIAS_CODES],
        "all_arrivals":   arr_all,
        "all_departures": dep_all,
        "airlines":       _TIAS_AIRLINES,
        "airline_map":    filtered_airline_map,
        "airport_map":    filtered_airport_map,
        "updated_at":     _tw_hms(),
    })


@app.route("/api/tias/debug")
def tias_debug():
    auth = request.headers.get("Authorization", "")
    if not _admin_pin_ok(auth.replace("Bearer ", "").strip()):
        return jsonify({"error": "unauthorized"}), 401
    arr, dep, ok = _fetch_tias()
    return jsonify({
        "tdx_configured": ok,
        "tdx_client_id":  bool(os.environ.get("TDX_CLIENT_ID")),
        "cached_arr":     len(arr) if arr else 0,
        "cached_dep":     len(dep) if dep else 0,
        "airasia_arr":    len([f for f in (arr or []) if f.get("AirlineID") in _TIAS_CODES]),
        "airasia_dep":    len([f for f in (dep or []) if f.get("AirlineID") in _TIAS_CODES]),
        "sample_arr":     (arr or [])[:2],
        "sample_dep":     (dep or [])[:2],
    })


# ──────────────────────────────────────────────
#  週班表（定期航班班表）
#  資料來源：TDX 定期航班班表 API（每小時快取一次）
# ──────────────────────────────────────────────
_SCHEDULE_TTL     = 3600
_schedule_cache   = {"dep": None, "arr": None, "expires_at": 0.0}
_schedule_lock    = threading.Lock()
_TDX_SCHED_INTL   = "https://tdx.transportdata.tw/api/basic/v2/Air/GeneralSchedule/International"
_TDX_SCHED_DOM    = "https://tdx.transportdata.tw/api/basic/v2/Air/GeneralSchedule/Domestic"
_WEEKDAY_FIELDS   = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _fetch_schedule():
    with _schedule_lock:
        if _schedule_cache["dep"] is not None and time.time() < _schedule_cache["expires_at"]:
            return _schedule_cache["dep"], _schedule_cache["arr"], True

    token = _get_tdx_token()
    if not token:
        return None, None, False

    headers  = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    today    = _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%d")

    end_window = (_dt.now(_tz(_td(hours=8))) + _td(days=6)).strftime("%Y-%m-%d")

    def _get(ep: str, airport_field: str) -> list:
        try:
            r = _requests.get(
                ep,
                headers=headers,
                params={
                    "$format": "JSON",
                    "$top":    3000,
                    "$filter": f"{airport_field} eq 'TPE'",
                },
                timeout=20,
            )
            r.raise_for_status()
            body = r.json()
            data = body if isinstance(body, list) else body.get("data", [])
            # 保留與 7 天視窗有交集的所有週記錄
            # 條件：ScheduleStartDate ≤ 窗口結束 且 ScheduleEndDate ≥ 今天
            return [f for f in data
                    if f.get("ScheduleStartDate", "") <= end_window
                    and f.get("ScheduleEndDate", "9999-12-31") >= today]
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=4) as pool:
        fut_dep_intl = pool.submit(_get, _TDX_SCHED_INTL, "DepartureAirportID")
        fut_arr_intl = pool.submit(_get, _TDX_SCHED_INTL, "ArrivalAirportID")
        fut_dep_dom  = pool.submit(_get, _TDX_SCHED_DOM,  "DepartureAirportID")
        fut_arr_dom  = pool.submit(_get, _TDX_SCHED_DOM,  "ArrivalAirportID")
        dep_intl = fut_dep_intl.result()
        arr_intl = fut_arr_intl.result()
        dep_dom  = fut_dep_dom.result()
        arr_dom  = fut_arr_dom.result()

    dep = dep_intl + dep_dom
    arr = arr_intl + arr_dom

    with _schedule_lock:
        _schedule_cache["dep"] = dep
        _schedule_cache["arr"] = arr
        _schedule_cache["expires_at"] = time.time() + _SCHEDULE_TTL

    return dep, arr, True


def _flights_on_weekday(flights: list, weekday: int, for_date: str) -> list:
    """weekday: 0=Monday … 6=Sunday（Python convention）
    for_date: "YYYY-MM-DD"，確保該筆記錄在那天的班期範圍內。"""
    day_field = _WEEKDAY_FIELDS[weekday]
    return [f for f in flights
            if f.get(day_field)
            and f.get("ScheduleStartDate", "") <= for_date <= f.get("ScheduleEndDate", "9999-12-31")]


@app.route("/schedule")
def schedule():
    return render_template("schedule.html")


@app.route("/api/schedule/week")
def schedule_week_api():
    dep_all, arr_all, ok = _fetch_schedule()
    if not ok:
        return jsonify({"error": "TDX_CLIENT_ID / TDX_CLIENT_SECRET 未設定", "configured": False}), 503

    airasia_only = request.args.get("airasia", "1") == "1"
    deps = [f for f in dep_all if not airasia_only or f.get("AirlineID") in _TIAS_CODES]
    arrs = [f for f in arr_all if not airasia_only or f.get("AirlineID") in _TIAS_CODES]

    now_tw = _dt.now(_tz(_td(hours=8)))
    days   = []

    for i in range(7):
        d        = now_tw + _td(days=i)
        weekday  = d.weekday()
        date_str = d.strftime("%Y-%m-%d")

        d_flt = _flights_on_weekday(deps, weekday, date_str)
        a_flt = _flights_on_weekday(arrs, weekday, date_str)

        dep_hours = [0] * 24
        for f in d_flt:
            t = f.get("DepartureTime", "")
            if t and ":" in t:
                try:
                    dep_hours[int(t.split(":")[0])] += 1
                except Exception:
                    pass

        arr_hours = [0] * 24
        for f in a_flt:
            t = f.get("ArrivalTime", "")
            if t and ":" in t:
                try:
                    arr_hours[int(t.split(":")[0])] += 1
                except Exception:
                    pass

        days.append({
            "date":       d.strftime("%Y-%m-%d"),
            "weekday_zh": ["一", "二", "三", "四", "五", "六", "日"][weekday],
            "is_today":   i == 0,
            "dep_count":  len(d_flt),
            "arr_count":  len(a_flt),
            "total":      len(d_flt) + len(a_flt),
            "dep_hours":  dep_hours,
            "arr_hours":  arr_hours,
        })

    avg = sum(d["total"] for d in days) / 7
    for d in days:
        ratio = d["total"] / avg if avg > 0 else 0
        d["peak"] = "high" if ratio >= 1.5 else "mid" if ratio >= 1.2 else "normal"

    return jsonify({
        "configured":   True,
        "airasia_only": airasia_only,
        "days":         days,
        "total_dep":    len(deps),
        "total_arr":    len(arrs),
        "updated_at":   _tw_hms(),
    })


@app.route("/api/schedule/debug")
def schedule_debug():
    auth = request.headers.get("Authorization", "")
    if not _admin_pin_ok(auth.replace("Bearer ", "").strip()):
        return jsonify({"error": "unauthorized"}), 401
    dep, arr, ok = _fetch_schedule()
    return jsonify({
        "tdx_configured": ok,
        "cached_dep":     len(dep) if dep else 0,
        "cached_arr":     len(arr) if arr else 0,
        "airasia_dep":    len([f for f in (dep or []) if f.get("AirlineID") in _TIAS_CODES]),
        "airasia_arr":    len([f for f in (arr or []) if f.get("AirlineID") in _TIAS_CODES]),
        "sample_dep":     (dep or [])[:2],
        "sample_arr":     (arr or [])[:2],
    })


# ──────────────────────────────────────────────
#  機場設施指南（/amenities）
#  TDX basic 層無 AirportFacility API → 使用精選靜態資料備援
# ──────────────────────────────────────────────
_TDX_AMENITY   = "https://tdx.transportdata.tw/api/basic/v2/Air/AirportFacility"
_AMENITY_TTL   = 3600
_amenity_cache: dict = {"data": None, "expires_at": 0.0, "source": "static"}
_amenity_lock  = threading.Lock()

_AMENITY_CATEGORIES = {
    "nursery":    {"label": "育嬰室",   "label_en": "Nursery",    "icon": "baby2",             "color": "#f43f5e"},
    "water":      {"label": "飲水機",   "label_en": "Water",      "icon": "droplet-fill",      "color": "#0ea5e9"},
    "exchange":   {"label": "換匯",     "label_en": "Currency",   "icon": "currency-exchange", "color": "#f59e0b"},
    "taxrefund":  {"label": "退稅",     "label_en": "Tax Refund", "icon": "receipt",           "color": "#10b981"},
    "banking":    {"label": "銀行/ATM", "label_en": "Bank/ATM",   "icon": "bank",              "color": "#6366f1"},
    "luggage":    {"label": "行李",     "label_en": "Luggage",    "icon": "briefcase-fill",    "color": "#8b5cf6"},
    "medical":    {"label": "醫療",     "label_en": "Medical",    "icon": "hospital",          "color": "#ef4444"},
    "shower":     {"label": "淋浴",     "label_en": "Shower",     "icon": "shower",            "color": "#06b6d4"},
    "prayer":     {"label": "祈禱室",   "label_en": "Prayer",     "icon": "building",          "color": "#84cc16"},
    "shop":       {"label": "商店",     "label_en": "Shop",       "icon": "shop",              "color": "#f97316"},
    "restaurant": {"label": "餐廳",     "label_en": "Dining",     "icon": "egg-fried",         "color": "#c2410c"},
    "info":       {"label": "服務台",   "label_en": "Info",       "icon": "info-circle-fill",  "color": "#3b82f6"},
    "accessible": {"label": "無障礙",   "label_en": "Access",     "icon": "accessibility",     "color": "#64748b"},
}

# 桃園國際機場（TPE）精選設施靜態資料（中英雙語）
_TPE_AMENITIES = [
    # ── 育嬰室 ──────────────────────────────────
    {"id":1,  "name":"育嬰室",           "name_en":"Nursing Room",                  "category":"nursery",   "terminal":"T1","floor":"3F",  "zone":"出境安檢後","desc":"安全檢查後候機廊道 A 側，近 A4 登機門旁，提供哺乳、換尿布設備","desc_en":"Past security in Concourse A, near Gate A4. Breastfeeding & baby changing available.","tags":["育嬰","哺乳","換尿布","嬰兒","nursing","baby","breastfeed"]},
    {"id":2,  "name":"育嬰室",           "name_en":"Nursing Room",                  "category":"nursery",   "terminal":"T1","floor":"B1F", "zone":"入境大廳", "desc":"行李提領大廳 A 轉盤旁，入境通關後即可使用","desc_en":"Adjacent to Carousel A in the baggage claim hall, accessible immediately after customs.","tags":["育嬰","哺乳","嬰兒","nursing","baby"]},
    {"id":3,  "name":"育嬰室",           "name_en":"Nursing Room",                  "category":"nursery",   "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"安全檢查後 D 廊道入口，近免稅商店，24 小時開放","desc_en":"Concourse D entrance past security, near duty-free shops. Open 24 hours.","tags":["育嬰","哺乳","換尿布","嬰兒","nursing","baby","breastfeed"]},
    {"id":4,  "name":"育嬰室",           "name_en":"Nursing Room",                  "category":"nursery",   "terminal":"T2","floor":"1F",  "zone":"入境大廳", "desc":"入境出口右轉，計程車搭乘處前方走廊","desc_en":"Turn right past the arrival exit, in the corridor before the taxi stand.","tags":["育嬰","哺乳","嬰兒","nursing","baby"]},
    # ── 飲水機 ──────────────────────────────────
    {"id":5,  "name":"飲水機",           "name_en":"Water Fountain",                "category":"water",     "terminal":"T1","floor":"3F",  "zone":"出境安檢後","desc":"A/B 登機廊道各設兩台，溫熱冷三溫，免費使用","desc_en":"Two units in each of Concourses A & B. Hot, warm and cold water, free to use.","tags":["飲水","開水","熱水","冷水","water","fountain","drink"]},
    {"id":6,  "name":"飲水機",           "name_en":"Water Fountain",                "category":"water",     "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"D/E 廊道各廊道入口均有設置，建議進安檢後再補水","desc_en":"Located at each concourse entrance in D & E. Refill your bottle after clearing security.","tags":["飲水","開水","熱水","water","fountain","drink"]},
    {"id":7,  "name":"飲水機",           "name_en":"Water Fountain",                "category":"water",     "terminal":"T1","floor":"B1F", "zone":"入境大廳", "desc":"行李轉盤大廳出口走廊右側牆面","desc_en":"On the right side wall of the corridor exiting the baggage carousel hall.","tags":["飲水","開水","water","fountain"]},
    {"id":8,  "name":"飲水機",           "name_en":"Water Fountain",                "category":"water",     "terminal":"T2","floor":"1F",  "zone":"入境大廳", "desc":"入境出口通道兩側，靠近旅客服務中心","desc_en":"Both sides of the arrival exit passage, near the Passenger Service Center.","tags":["飲水","開水","water","fountain","drink"]},
    # ── 外幣兌換 ─────────────────────────────────
    {"id":9,  "name":"臺灣銀行 換匯",    "name_en":"Bank of Taiwan – Currency Exchange","category":"exchange",  "terminal":"T1","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"出境報到大廳左側，安全檢查前，鄰近旅平險服務台","desc_en":"Left side of departure hall, before security. Travel insurance desk nearby.","tags":["換匯","外幣","台銀","兌換","換錢","currency","exchange","money"]},
    {"id":10, "name":"臺灣銀行 換匯",    "name_en":"Bank of Taiwan – Currency Exchange","category":"exchange",  "terminal":"T1","floor":"3F",  "zone":"出境安檢後","desc":"安檢後 A 廊道入口右側，可兌換日圓、美金、歐元等主要幣別","desc_en":"Right of Concourse A entrance past security. JPY, USD, EUR and more available.","tags":["換匯","外幣","台銀","兌換","換錢","currency","exchange","money"]},
    {"id":11, "name":"臺灣銀行 換匯",    "name_en":"Bank of Taiwan – Currency Exchange","category":"exchange",  "terminal":"T1","floor":"B1F", "zone":"入境大廳", "desc":"行李轉盤出口後，入境通關前走廊","desc_en":"In the corridor between baggage carousels and customs.","tags":["換匯","外幣","台銀","兌換","currency","exchange","money"]},
    {"id":12, "name":"臺灣銀行 換匯",    "name_en":"Bank of Taiwan – Currency Exchange","category":"exchange",  "terminal":"T2","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"報到大廳 D 排報到區右側，人工服務 06:30–22:00","desc_en":"Right of Row D check-in counters in departure hall. Teller hours: 06:30–22:00.","tags":["換匯","外幣","台銀","兌換","換錢","currency","exchange","money"]},
    {"id":13, "name":"臺灣銀行 換匯",    "name_en":"Bank of Taiwan – Currency Exchange","category":"exchange",  "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"安檢後 E 廊道起點，免稅區入口旁","desc_en":"Start of Concourse E past security, beside the duty-free zone entrance.","tags":["換匯","外幣","台銀","兌換","currency","exchange"]},
    {"id":14, "name":"兆豐銀行 換匯",    "name_en":"Mega Bank – Currency Exchange",  "category":"exchange",  "terminal":"T1","floor":"1F",  "zone":"入境大廳", "desc":"入境出口右側大廳，提供 24 小時 ATM 及人工換匯","desc_en":"Right of the arrival exit. 24-hour ATM plus teller currency exchange available.","tags":["換匯","外幣","兆豐","兌換","換錢","currency","exchange","money"]},
    # ── 退稅 ───────────────────────────────────
    {"id":15, "name":"Global Blue 退稅", "name_en":"Global Blue – Tax Refund",       "category":"taxrefund", "terminal":"T1","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"出境安全檢查前，出發大廳左翼服務台，可退現金或刷回信用卡","desc_en":"Left-wing service desk in departure hall, before security. Cash or credit card refund.","tags":["退稅","Tax Refund","Global Blue","購物退稅","tax refund","vat","shopping"]},
    {"id":16, "name":"Global Blue 退稅", "name_en":"Global Blue – Tax Refund",       "category":"taxrefund", "terminal":"T2","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"報到大廳中央走道左側，D 排報到區斜前方","desc_en":"Left of the central walkway in departure hall, diagonally ahead of Row D check-in.","tags":["退稅","Tax Refund","Global Blue","購物退稅","tax refund","vat"]},
    {"id":17, "name":"Premier Tax Free", "name_en":"Premier Tax Free",               "category":"taxrefund", "terminal":"T2","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"緊鄰 Global Blue 服務台，同處可一次辦理兩家退稅","desc_en":"Right next to the Global Blue desk — process both refund providers in one stop.","tags":["退稅","Tax Refund","Premier","購物退稅","tax refund","vat","shopping"]},
    {"id":18, "name":"海關退稅蓋章",     "name_en":"Customs VAT Stamp Desk",         "category":"taxrefund", "terminal":"T1","floor":"3F",  "zone":"安檢前海關查驗","desc":"未開箱退稅商品需在此蓋章後才可至服務台領款，位於安檢排隊旁","desc_en":"Sealed goods must be stamped here before refund. Located beside the security queue.","tags":["退稅","海關","蓋章","驗貨","customs","stamp","vat"]},
    {"id":19, "name":"海關退稅蓋章",     "name_en":"Customs VAT Stamp Desk",         "category":"taxrefund", "terminal":"T2","floor":"3F",  "zone":"安檢前海關查驗","desc":"出境安檢入口旁海關查驗台，持退稅收據蓋章後再辦理退款","desc_en":"Customs inspection desk at the security entrance. Stamp your receipt before claiming refund.","tags":["退稅","海關","蓋章","驗貨","customs","stamp","vat"]},
    # ── 銀行/ATM ─────────────────────────────────
    {"id":20, "name":"ATM（臺灣銀行）",  "name_en":"ATM – Bank of Taiwan",           "category":"banking",   "terminal":"T1","floor":"1F",  "zone":"入境大廳", "desc":"入境出口大廳轉角，可提領台幣及外幣，24 小時服務","desc_en":"Corner of the arrival hall. TWD and foreign currency withdrawals, open 24 hours.","tags":["ATM","提款","台銀","現金","cash","withdraw"]},
    {"id":21, "name":"ATM（臺灣銀行）",  "name_en":"ATM – Bank of Taiwan",           "category":"banking",   "terminal":"T1","floor":"3F",  "zone":"出境大廳", "desc":"出境報到大廳，換匯服務台旁外側牆面","desc_en":"Outer wall beside the currency exchange desk in the departure hall.","tags":["ATM","提款","台銀","現金","cash","withdraw"]},
    {"id":22, "name":"ATM（兆豐銀行）",  "name_en":"ATM – Mega Bank",                "category":"banking",   "terminal":"T2","floor":"3F",  "zone":"出境大廳", "desc":"報到大廳 7-Eleven 便利商店旁，24 小時開放","desc_en":"Next to 7-Eleven in the departure hall, open 24 hours.","tags":["ATM","提款","兆豐","現金","cash","withdraw"]},
    {"id":23, "name":"ATM（中華郵政）",  "name_en":"ATM – Chunghwa Post",            "category":"banking",   "terminal":"T2","floor":"1F",  "zone":"入境大廳", "desc":"入境旅客服務中心旁，支援 VISA/Master 海外提款","desc_en":"Next to the arrival Passenger Service Center. Accepts VISA/Mastercard international cards.","tags":["ATM","提款","郵局","現金","cash","withdraw","visa","mastercard"]},
    {"id":24, "name":"旅行平安保險",     "name_en":"Travel Insurance",               "category":"banking",   "terminal":"T1","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"臺灣銀行換匯台旁保險服務台，可當場購買旅遊平安險","desc_en":"Insurance desk beside Bank of Taiwan's exchange counter. Purchase travel insurance on the spot.","tags":["保險","旅平險","投保","意外險","insurance","travel insurance"]},
    {"id":25, "name":"旅行平安保險",     "name_en":"Travel Insurance",               "category":"banking",   "terminal":"T2","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"兆豐銀行服務台可辦旅平險，亦有自動投保機","desc_en":"Available at Mega Bank service desk. Self-service insurance kiosks also available.","tags":["保險","旅平險","投保","意外險","insurance","travel insurance"]},
    # ── 行李服務 ─────────────────────────────────
    {"id":26, "name":"行李寄存",         "name_en":"Luggage Storage",                "category":"luggage",   "terminal":"T1","floor":"B1F", "zone":"行李提領大廳","desc":"行李轉盤大廳出口右側，24 小時服務，依件數/天數計費","desc_en":"Right of the baggage carousel hall exit. Open 24 hours. Charged per item per day.","tags":["寄存","行李","寄放","存放","luggage storage","locker","left luggage"]},
    {"id":27, "name":"行李寄存",         "name_en":"Luggage Storage",                "category":"luggage",   "terminal":"T2","floor":"1F",  "zone":"入境大廳", "desc":"入境通關後一樓，近巴士售票處，可短期或多日寄放","desc_en":"Ground floor after customs, near the bus ticket counter. Short or multi-day storage.","tags":["寄存","行李","寄放","存放","luggage storage","locker","left luggage"]},
    {"id":28, "name":"行李縮膜包裝",     "name_en":"Luggage Wrapping",               "category":"luggage",   "terminal":"T1","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"報到大廳中央服務台附近，依件計費，可防止行李箱損壞","desc_en":"Near the central service counter in the departure hall. Charged per item. Prevents damage.","tags":["包裝","纏膜","行李保護","縮膜","wrapping","wrap","suitcase"]},
    {"id":29, "name":"行李縮膜包裝",     "name_en":"Luggage Wrapping",               "category":"luggage",   "terminal":"T2","floor":"3F",  "zone":"出境大廳", "desc":"D 排報到區左側，服務時間 06:00–最後班機","desc_en":"Left of Row D check-in. Service hours: 06:00 – last departure.","tags":["包裝","纏膜","行李保護","縮膜","wrapping","wrap","suitcase"]},
    {"id":30, "name":"DHL 快遞服務",     "name_en":"DHL Express",                    "category":"luggage",   "terminal":"T2","floor":"3F",  "zone":"出境大廳", "desc":"報到大廳旁，可辦理國際快遞寄件及超重行李單獨托運","desc_en":"Next to the departure hall. International courier and overweight baggage shipping.","tags":["快遞","DHL","托運","寄件","寄包裹","courier","parcel","shipping"]},
    {"id":31, "name":"行李超重寄送",     "name_en":"Overweight Baggage",             "category":"luggage",   "terminal":"T1","floor":"3F",  "zone":"出境大廳", "desc":"各航空公司報到櫃台可詢問超重行李加購，或洽機場快遞服務","desc_en":"Enquire at airline check-in desks for add-on fees, or contact the airport courier service.","tags":["超重","行李","加購","托運","overweight","excess baggage"]},
    # ── 醫療/急救 ─────────────────────────────────
    {"id":32, "name":"醫療急救站",       "name_en":"Medical First Aid Station",      "category":"medical",   "terminal":"T1","floor":"3F",  "zone":"出境大廳", "desc":"出境大廳靠近 A 出口，設有 AED 及基本急救設備，24 小時有護理人員","desc_en":"Near Exit A in the departure hall. AED and first aid on-site. Nurse on duty 24 hours.","tags":["醫療","急救","AED","護士","救護","medical","first aid","emergency","nurse"]},
    {"id":33, "name":"醫療急救站",       "name_en":"Medical First Aid Station",      "category":"medical",   "terminal":"T2","floor":"3F",  "zone":"出境大廳", "desc":"出境大廳中央服務台旁，有 AED 掛壁，駐點護理人員","desc_en":"Next to the central service counter in the departure hall. AED on-site, nurse on duty.","tags":["醫療","急救","AED","護士","救護","medical","first aid","emergency","nurse"]},
    {"id":34, "name":"機場診所",         "name_en":"Airport Clinic",                 "category":"medical",   "terminal":"T2","floor":"1F",  "zone":"入境大廳", "desc":"入境出口右側，提供一般門診及藥品，服務時間 08:00–20:00","desc_en":"Right of the arrival exit. General consultation and medicine. Hours: 08:00–20:00.","tags":["診所","藥局","看診","藥品","醫療","clinic","pharmacy","doctor","medicine"]},
    {"id":35, "name":"AED 體外電擊器",   "name_en":"AED Defibrillator",              "category":"medical",   "terminal":"T1","floor":"3F",  "zone":"出境安檢後","desc":"A/B 各登機廊道均設有 AED，紅色標示清楚，同仁可協助使用","desc_en":"Red wall-mounted cabinets in Concourses A & B. Staff available to assist.","tags":["AED","急救","心臟","電擊器","defibrillator","heart","emergency"]},
    {"id":36, "name":"AED 體外電擊器",   "name_en":"AED Defibrillator",              "category":"medical",   "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"D/E 廊道入口及中段各設一台，位置有黃色地板標示","desc_en":"At the entrance and midpoint of Concourses D & E. Yellow floor markings indicate location.","tags":["AED","急救","心臟","電擊器","defibrillator","heart","emergency"]},
    # ── 淋浴/休憩 ─────────────────────────────────
    {"id":37, "name":"淋浴間",           "name_en":"Shower Room",                    "category":"shower",    "terminal":"T1","floor":"3F",  "zone":"出境安檢後","desc":"安檢後 A 廊道近 A10 登機門，需付費購票，提供毛巾備品","desc_en":"Near Gate A10 in Concourse A (airside). Ticketed entry. Towels and toiletries provided.","tags":["淋浴","沐浴","梳洗","盥洗","shower","wash","clean up"]},
    {"id":38, "name":"淋浴間",           "name_en":"Shower Room",                    "category":"shower",    "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"安檢後 D 廊道，近星宇貴賓室附近，付費對外開放","desc_en":"Concourse D (airside), near the Starlux lounge. Paid access open to all passengers.","tags":["淋浴","沐浴","梳洗","盥洗","shower","wash","clean up"]},
    # ── 祈禱室 ──────────────────────────────────
    {"id":39, "name":"祈禱室",           "name_en":"Prayer Room",                    "category":"prayer",    "terminal":"T1","floor":"3F",  "zone":"出境安檢後","desc":"安檢後 B 廊道，近 B5 登機門附近，設有洗淨設備，全日開放","desc_en":"Concourse B (airside), near Gate B5. Ablution facilities available. Open all day.","tags":["祈禱","禮拜","穆斯林","清真","伊斯蘭","prayer","mosque","muslim","islamic","worship"]},
    {"id":40, "name":"祈禱室",           "name_en":"Prayer Room",                    "category":"prayer",    "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"安檢後 E 廊道，近 E1 登機門，設有獨立洗淨區，指向麥加方向","desc_en":"Concourse E (airside), near Gate E1. Separate ablution area. Qibla direction marked.","tags":["祈禱","禮拜","穆斯林","清真","伊斯蘭","prayer","mosque","muslim","islamic","worship","qibla"]},
    # ── 商店/便利 ─────────────────────────────────
    {"id":41, "name":"7-Eleven",         "name_en":"7-Eleven Convenience Store",     "category":"shop",      "terminal":"T1","floor":"3F",  "zone":"出境大廳（安檢前）","desc":"出境報到大廳，可購買旅行用品、食品飲料，24 小時營業","desc_en":"Departure hall near check-in counters. Travel essentials, food & drinks. Open 24 hours.","tags":["超商","7-11","便利商店","購物","convenience store","snacks","drinks"]},
    {"id":42, "name":"7-Eleven",         "name_en":"7-Eleven Convenience Store",     "category":"shop",      "terminal":"T2","floor":"3F",  "zone":"出境大廳", "desc":"報到大廳近中央服務台，24 小時，備有雨衣、轉接頭等旅行小物","desc_en":"Near the central service counter in departure hall. Open 24 hours. Travel accessories available.","tags":["超商","7-11","便利商店","購物","convenience store","snacks","drinks"]},
    {"id":43, "name":"藥妝店（松本清）", "name_en":"Matsumoto Kiyoshi (Drugstore)",  "category":"shop",      "terminal":"T2","floor":"3F",  "zone":"出境安檢後","desc":"免稅區入口旁，可購買護膚品、藥妝，結合免稅折扣","desc_en":"Next to the duty-free zone entrance (airside). Skincare, cosmetics with duty-free discount.","tags":["藥妝","美妝","保養","松本清","drugstore","cosmetics","skincare","beauty"]},
    # ── 旅客服務台 ───────────────────────────────
    {"id":44, "name":"旅客服務中心",     "name_en":"Passenger Service Center",       "category":"info",      "terminal":"T1","floor":"1F",  "zone":"入境大廳", "desc":"入境出口正對面，提供旅遊諮詢、地圖索取、WiFi 分享器租借","desc_en":"Directly across from the arrival exit. Travel info, maps, and Wi-Fi router rentals.","tags":["服務台","諮詢","WiFi","SIM卡","問路","WiFi租借","information","service center","help desk"]},
    {"id":45, "name":"旅客服務中心",     "name_en":"Passenger Service Center",       "category":"info",      "terminal":"T2","floor":"1F",  "zone":"入境大廳", "desc":"入境通關後一樓，近巴士售票處，提供中英日語服務","desc_en":"Ground floor after customs, near the bus ticket counter. Staff speak Chinese, English, Japanese.","tags":["服務台","諮詢","WiFi","SIM卡","問路","巴士","information","service center","help","english"]},
    {"id":46, "name":"機場免費Wi-Fi",    "name_en":"Free Airport Wi-Fi",             "category":"info",      "terminal":"T1","floor":"全廳", "zone":"全航廈",   "desc":"全航廈免費 Wi-Fi：Airport-Free-WiFi_auto；登入後直接使用","desc_en":'Free Wi-Fi throughout the terminal. Network: "Airport-Free-WiFi_auto". Sign in to connect.',"tags":["WiFi","網路","免費","上網","wifi","internet","free wifi"]},
    {"id":47, "name":"機場免費Wi-Fi",    "name_en":"Free Airport Wi-Fi",             "category":"info",      "terminal":"T2","floor":"全廳", "zone":"全航廈",   "desc":"全航廈免費 Wi-Fi：Airport-Free-WiFi_auto；無需密碼直接連線","desc_en":'Free Wi-Fi throughout the terminal. Network: "Airport-Free-WiFi_auto". No password needed.',"tags":["WiFi","網路","免費","上網","wifi","internet","free wifi"]},
    {"id":48, "name":"SIM 卡販售",       "name_en":"SIM Card Sales",                 "category":"info",      "terminal":"T1","floor":"1F",  "zone":"入境大廳", "desc":"旅客服務中心及中華電信櫃台，可購買台灣數據 SIM，中英文服務","desc_en":"Passenger Service Center and Chunghwa Telecom counter. Taiwan data SIM, English service.","tags":["SIM卡","網路","電話卡","中華電信","遠傳","sim card","mobile data","prepaid","phone"]},
    # ── 無障礙設施 ───────────────────────────────
    {"id":49, "name":"無障礙洗手間",     "name_en":"Accessible Restroom",            "category":"accessible","terminal":"T1","floor":"各樓", "zone":"各樓層洗手間旁","desc":"各樓層一般廁所旁均設無障礙廁所，門口有輪椅標示，空間寬敞","desc_en":"Adjacent to regular restrooms on each floor. Wheelchair-accessible, clearly marked.","tags":["無障礙","殘障","輪椅","廁所","accessible","wheelchair","restroom","toilet","disabled"]},
    {"id":50, "name":"無障礙洗手間",     "name_en":"Accessible Restroom",            "category":"accessible","terminal":"T2","floor":"各樓", "zone":"各樓層洗手間旁","desc":"T2 各樓層廁所均附設無障礙廁所，部分含嬰兒換尿布台","desc_en":"Available on every floor. Some include baby changing tables.","tags":["無障礙","殘障","輪椅","廁所","accessible","wheelchair","restroom","toilet","disabled"]},
    {"id":51, "name":"輪椅借用服務",     "name_en":"Wheelchair Loan",                "category":"accessible","terminal":"T1","floor":"1F",  "zone":"旅客服務中心","desc":"入境大廳旅客服務中心可免費借用輪椅，行動不便旅客可事先通知航空公司安排","desc_en":"Free wheelchair loan at the Passenger Service Center. Notify your airline in advance for electric wheelchair assistance.","tags":["輪椅","借用","無障礙","行動不便","wheelchair","loan","mobility","disabled"]},
    {"id":52, "name":"輪椅借用服務",     "name_en":"Wheelchair Loan",                "category":"accessible","terminal":"T2","floor":"1F",  "zone":"旅客服務中心","desc":"提供輪椅免費借用，亦可至各航空公司報到台申請電動輪椅協助","desc_en":"Free wheelchair loan available. Electric wheelchair assistance can be arranged at airline check-in.","tags":["輪椅","借用","無障礙","行動不便","wheelchair","loan","mobility","disabled"]},
    # ── 餐廳 · T1 非管制區 B1F ───────────────────────────────────
    {"id":53,  "name":"漢堡王",               "name_en":"Burger King",                  "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"速食漢堡，05:45–21:00","desc_en":"Fast food burgers, 05:45–21:00","tags":["漢堡","速食","burger","非管制","午餐"]},
    {"id":54,  "name":"麥記燒臘",             "name_en":"Mai Ji BBQ",                   "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"港式燒臘飯，07:00–20:00","desc_en":"HK-style BBQ rice, 07:00–20:00","tags":["燒臘","港式","非管制","午餐","飯"]},
    {"id":55,  "name":"壱力麵屋本舖",         "name_en":"Ichiriki Ramen",               "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"日式拉麵，10:00–21:00","desc_en":"Japanese ramen, 10:00–21:00","tags":["拉麵","日式","非管制","午餐"]},
    {"id":56,  "name":"異饌小廚",             "name_en":"Yi Zhuan Xiao Chu",           "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"中式熱炒便當，10:00–21:30","desc_en":"Chinese stir-fry bento, 10:00–21:30","tags":["中式","熱炒","便當","非管制","午餐"]},
    {"id":57,  "name":"台北中東料理坊",       "name_en":"Taipei Middle East Kitchen",   "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"中東清真料理，10:30–16:00","desc_en":"Middle Eastern halal food, 10:30–16:00","tags":["中東","清真","halal","非管制"]},
    {"id":58,  "name":"韓讚閣",               "name_en":"Han Zan Ge Korean",            "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"韓式料理，10:30–20:30","desc_en":"Korean cuisine, 10:30–20:30","tags":["韓式","非管制","午餐"]},
    {"id":59,  "name":"三商巧福",             "name_en":"San Shang Qiao Fu",            "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"牛肉麵、中式麵食，11:00–21:00","desc_en":"Beef noodles & Chinese noodles, 11:00–21:00","tags":["牛肉麵","麵食","非管制","午餐"]},
    {"id":60,  "name":"熊厚呷",               "name_en":"Xiong Hou Jia",                "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"中式料理，11:00–21:00","desc_en":"Chinese cuisine, 11:00–21:00","tags":["中式","非管制","午餐"]},
    {"id":61,  "name":"一之軒時尚烘焙",       "name_en":"Yi Zhi Xuan Bakery",           "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"麵包、輕食，05:00–20:30","desc_en":"Bread & light meals, 05:00–20:30","tags":["麵包","烘焙","輕食","非管制"]},
    {"id":62,  "name":"西雅圖咖啡",           "name_en":"Seattle's Best Coffee",        "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"咖啡、輕食，07:00–20:00","desc_en":"Coffee & light meals, 07:00–20:00","tags":["咖啡","coffee","非管制"]},
    {"id":63,  "name":"Juice Bear 果汁熊",    "name_en":"Juice Bear",                   "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"鮮榨果汁、飲料，07:00–19:00","desc_en":"Fresh juice & drinks, 07:00–19:00","tags":["果汁","飲料","非管制"]},
    {"id":64,  "name":"7-Eleven",             "name_en":"7-Eleven",                     "category":"restaurant","terminal":"T1","floor":"B1F","zone":"美食街（非管制）","desc":"便利商店便當、微波食品，24H","desc_en":"Convenience store, bento & microwave meals, 24H","tags":["超商","便當","7-11","快速","24H","非管制"]},
    # ── 餐廳 · T1 非管制區 1F / 3F ──────────────────────────────
    {"id":65,  "name":"kafeD",                "name_en":"kafeD",                        "category":"restaurant","terminal":"T1","floor":"1F", "zone":"入境大廳",          "desc":"咖啡輕食，09:30–20:00","desc_en":"Coffee & light meals, 09:30–20:00","tags":["咖啡","輕食","非管制"]},
    {"id":66,  "name":"SUBWAY",               "name_en":"Subway",                       "category":"restaurant","terminal":"T1","floor":"1F", "zone":"入境大廳",          "desc":"潛艇堡、輕食，11:00–20:00","desc_en":"Submarine sandwiches, 11:00–20:00","tags":["潛艇堡","subway","輕食","非管制","午餐"]},
    {"id":67,  "name":"星巴克",               "name_en":"Starbucks",                    "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境大廳（安檢前）","desc":"咖啡、輕食（安檢前），05:30–20:00","desc_en":"Coffee & snacks, pre-security, 05:30–20:00","tags":["星巴克","咖啡","非管制"]},
    {"id":68,  "name":"摩斯漢堡",             "name_en":"MOS Burger",                   "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境大廳（安檢前）","desc":"日式漢堡（安檢前），06:00–22:00","desc_en":"Japanese burgers, pre-security, 06:00–22:00","tags":["漢堡","摩斯","非管制","午餐"]},
    {"id":69,  "name":"翰林茶館",             "name_en":"Hanlin Tea Room",              "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境大廳（安檢前）","desc":"台式茶飲（安檢前），10:00–20:00","desc_en":"Taiwanese tea, pre-security, 10:00–20:00","tags":["茶飲","手搖","非管制"]},
    {"id":70,  "name":"臻好食客棧",           "name_en":"Zhen Hao Shi Ke Zhan",        "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境大廳（安檢前）","desc":"中式料理（安檢前），10:00–20:00","desc_en":"Chinese cuisine, pre-security, 10:00–20:00","tags":["中式","非管制","午餐"]},
    # ── 餐廳 · T1 管制區（安檢後）3F ────────────────────────────
    {"id":71,  "name":"老董牛肉麵",           "name_en":"Lao Dong Beef Noodles",        "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"台式紅燒牛肉麵，06:00–23:00","desc_en":"Taiwanese braised beef noodles, 06:00–23:00","tags":["牛肉麵","台式","管制","午餐"]},
    {"id":72,  "name":"Bistro:D 畢卓樂地",   "name_en":"Bistro:D",                     "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"牛小排、伊比利豬西式排餐，06:00–23:00","desc_en":"Beef short rib & Iberian pork, 06:00–23:00","tags":["排餐","西式","牛排","管制"]},
    {"id":73,  "name":"Hómee RICE",           "name_en":"Hómee RICE",                   "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"台式家常料理、海南雞飯，05:00–23:00","desc_en":"Taiwanese home-style & Hainanese chicken rice, 05:00–23:00","tags":["台式","雞飯","管制","午餐"]},
    {"id":74,  "name":"頂呱呱 x 功夫茶",     "name_en":"Top Bite x Gongfu Tea",        "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"炸雞、波浪薯條、茶飲，06:00–23:00","desc_en":"Fried chicken, crinkle fries & tea, 06:00–23:00","tags":["炸雞","薯條","速食","管制"]},
    {"id":75,  "name":"漢堡王",               "name_en":"Burger King",                  "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"速食漢堡（安檢後），06:00–23:00","desc_en":"Fast food burgers, post-security, 06:00–23:00","tags":["漢堡","速食","burger","管制"]},
    {"id":76,  "name":"金色三麥",             "name_en":"Le Ble d Or (SUNMAI BAR)",     "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"台灣精釀啤酒吧、輕食，06:00–21:00","desc_en":"Taiwanese craft beer bar & light food, 06:00–21:00","tags":["啤酒","精釀","酒吧","管制"]},
    {"id":77,  "name":"L.E.A.F CAFE",         "name_en":"L.E.A.F CAFE",                 "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"咖啡、輕食，06:00–23:00","desc_en":"Coffee & light meals, 06:00–23:00","tags":["咖啡","輕食","管制"]},
    {"id":78,  "name":"Wing Cafe",            "name_en":"Wing Cafe",                    "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"咖啡、飲品，05:00–23:00","desc_en":"Coffee & drinks, 05:00–23:00","tags":["咖啡","管制"]},
    {"id":79,  "name":"Gontran Cherrier",     "name_en":"Gontran Cherrier",             "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"法式可頌、麵包，06:00–23:00","desc_en":"French croissants & pastries, 06:00–23:00","tags":["法式","可頌","麵包","管制"]},
    {"id":80,  "name":"龜記",                 "name_en":"Gui Ji Tea",                   "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"台灣茶飲，06:00–22:00","desc_en":"Taiwanese tea drinks, 06:00–22:00","tags":["茶飲","手搖","管制"]},
    {"id":81,  "name":"樂沐糕餅舖",           "name_en":"Le Mout Patisserie",           "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"甜點、糕餅，06:00–21:00","desc_en":"Pastries & cakes, 06:00–21:00","tags":["甜點","糕餅","管制"]},
    {"id":82,  "name":"Yo Kai Express 拉麵",  "name_en":"Yo Kai Express",               "category":"restaurant","terminal":"T1","floor":"3F", "zone":"出境安檢後","desc":"自動販賣機熱拉麵，24H","desc_en":"Automated hot ramen machine, 24H","tags":["拉麵","自動","24H","管制"]},
    # ── 餐廳 · T2 非管制區 B2F ───────────────────────────────────
    {"id":83,  "name":"麥當勞",               "name_en":"McDonald's",                   "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"速食漢堡，24H","desc_en":"Fast food burgers, 24H","tags":["麥當勞","漢堡","速食","24H","非管制","午餐"]},
    {"id":84,  "name":"義美見學餐廳",         "name_en":"I-Mei Dining",                 "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"台式家常料理，07:00–21:00","desc_en":"Taiwanese home-style cuisine, 07:00–21:00","tags":["台式","義美","非管制","午餐"]},
    {"id":85,  "name":"富山黑拉麵",           "name_en":"Toyama Black Ramen",           "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"日式富山黑拉麵，07:30–21:30","desc_en":"Toyama-style black soy ramen, 07:30–21:30","tags":["拉麵","日式","富山","非管制","午餐"]},
    {"id":86,  "name":"小南門",               "name_en":"Xiao Nan Men",                 "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"台式小吃、點心，07:30–22:00","desc_en":"Taiwanese snacks & dim sum, 07:30–22:00","tags":["台式","小吃","非管制","午餐"]},
    {"id":87,  "name":"蜀羊一碗小羊肉",      "name_en":"Shu Yang Lamb Soup",           "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"當歸藥膳羊肉湯，10:00–20:00","desc_en":"Medicinal lamb soup with angelica, 10:00–20:00","tags":["羊肉","藥膳","湯","非管制","午餐"]},
    {"id":88,  "name":"樂排隊 十全藥燉排骨", "name_en":"Le Pai Dui Pork Rib Soup",      "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"藥燉排骨，10:00–20:00","desc_en":"Herbal braised pork ribs, 10:00–20:00","tags":["排骨","藥燉","湯","非管制","午餐"]},
    {"id":89,  "name":"想想咖哩",             "name_en":"Xiang Xiang Curry",            "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"日式咖哩飯，11:00–19:00","desc_en":"Japanese curry rice, 11:00–19:00","tags":["咖哩","日式","非管制","午餐"]},
    {"id":90,  "name":"皇家傳承",             "name_en":"Royal Heritage",               "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"中式料理，11:00–19:00","desc_en":"Chinese cuisine, 11:00–19:00","tags":["中式","非管制","午餐"]},
    {"id":91,  "name":"Airport Corner",       "name_en":"Airport Corner",               "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"輕食套餐，11:00–20:00","desc_en":"Light meal sets, 11:00–20:00","tags":["輕食","非管制","午餐"]},
    {"id":92,  "name":"洪祖師擔仔麵",         "name_en":"Hong Zu Shi Danzai Noodles",  "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"台南擔仔麵，11:00–20:00","desc_en":"Tainan danzai noodles, 11:00–20:00","tags":["擔仔麵","台南","麵","非管制","午餐"]},
    {"id":93,  "name":"大師兄銷魂麵舖",       "name_en":"Da Shi Xiong Soul Noodles",    "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"乾麵系列，11:00–21:00","desc_en":"Dry noodle series, 11:00–21:00","tags":["乾麵","麵","非管制","午餐"]},
    {"id":94,  "name":"菘韓館",               "name_en":"Song Han Korean",              "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"韓式料理，11:00–21:00","desc_en":"Korean cuisine, 11:00–21:00","tags":["韓式","非管制","午餐"]},
    {"id":95,  "name":"福勝亭",               "name_en":"Fu Sheng Ting",                "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"日式豬排定食，11:00–21:30","desc_en":"Japanese pork cutlet set meals, 11:00–21:30","tags":["豬排","日式","定食","非管制","午餐"]},
    {"id":96,  "name":"繼光香香雞",           "name_en":"Ji Guang Crispy Chicken",      "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"台式炸雞，11:00–22:00","desc_en":"Taiwanese fried chicken, 11:00–22:00","tags":["炸雞","台式","非管制","午餐"]},
    {"id":97,  "name":"米 ALONE 個人燒肉",    "name_en":"Mi Alone BBQ",                 "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"個人燒肉，11:30–21:30","desc_en":"Solo BBQ dining, 11:30–21:30","tags":["燒肉","烤肉","非管制","午餐"]},
    {"id":98,  "name":"一之軒時尚烘焙",       "name_en":"Yi Zhi Xuan Bakery",           "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"麵包、輕食，06:00–21:00","desc_en":"Bread & light meals, 06:00–21:00","tags":["麵包","烘焙","非管制"]},
    {"id":99,  "name":"星巴克",               "name_en":"Starbucks",                    "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"咖啡、輕食，07:00–20:00","desc_en":"Coffee & light meals, 07:00–20:00","tags":["星巴克","咖啡","非管制"]},
    {"id":100, "name":"Juice Bear 果汁熊",    "name_en":"Juice Bear",                   "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"鮮榨果汁、飲料，10:00–20:00","desc_en":"Fresh juice & drinks, 10:00–20:00","tags":["果汁","飲料","非管制"]},
    {"id":101, "name":"COMEBUYTEA",           "name_en":"COMEBUYTEA",                   "category":"restaurant","terminal":"T2","floor":"B2F","zone":"美食街（非管制）","desc":"手搖茶飲，11:00–21:00","desc_en":"Bubble tea & drinks, 11:00–21:00","tags":["手搖","茶飲","非管制"]},
    # ── 餐廳 · T2 非管制區 1F ───────────────────────────────────
    {"id":102, "name":"夢咖啡",               "name_en":"Dream Cafe",                   "category":"restaurant","terminal":"T2","floor":"1F", "zone":"入境大廳",          "desc":"咖啡、輕食，06:00–23:00","desc_en":"Coffee & light meals, 06:00–23:00","tags":["咖啡","輕食","非管制"]},
    {"id":103, "name":"誠盟燒臘點心",         "name_en":"Cheng Meng BBQ",               "category":"restaurant","terminal":"T2","floor":"1F", "zone":"入境大廳",          "desc":"燒臘、點心，10:30–20:00","desc_en":"BBQ & dim sum, 10:30–20:00","tags":["燒臘","點心","非管制","午餐"]},
    # ── 餐廳 · T2 非管制區 4F ───────────────────────────────────
    {"id":104, "name":"摩斯漢堡",             "name_en":"MOS Burger",                   "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境大廳（安檢前）","desc":"日式漢堡（安檢前），05:00–22:00","desc_en":"Japanese burgers, pre-security, 05:00–22:00","tags":["漢堡","摩斯","burger","非管制","午餐"]},
    {"id":105, "name":"吳姳麵館",             "name_en":"Wu Gu Noodle House",           "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境大廳（安檢前）","desc":"台式麵食，06:00–22:00","desc_en":"Taiwanese noodles, 06:00–22:00","tags":["麵食","台式","非管制","午餐"]},
    {"id":106, "name":"山海豆花",             "name_en":"Shan Hai Tofu Pudding",        "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境大廳（安檢前）","desc":"豆花、甜品，06:30–22:00","desc_en":"Tofu pudding & desserts, 06:30–22:00","tags":["豆花","甜點","非管制"]},
    {"id":107, "name":"二師兄肉羹 & 洋洋肉骨茶","name_en":"Er Shi Xiong & Yang Yang BKT","category":"restaurant","terminal":"T2","floor":"4F","zone":"出境大廳（安檢前）","desc":"肉羹湯、肉骨茶，11:00–20:00","desc_en":"Meat thick soup & bak kut teh, 11:00–20:00","tags":["肉羹","肉骨茶","湯","非管制","午餐"]},
    {"id":108, "name":"皇家傳承",             "name_en":"Royal Heritage",               "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境大廳（安檢前）","desc":"中式料理，11:00–21:00","desc_en":"Chinese cuisine, 11:00–21:00","tags":["中式","非管制","午餐"]},
    {"id":109, "name":"星巴克",               "name_en":"Starbucks",                    "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境大廳（安檢前）","desc":"咖啡、輕食（安檢前），06:00–22:00","desc_en":"Coffee & snacks, pre-security, 06:00–22:00","tags":["星巴克","咖啡","非管制"]},
    {"id":110, "name":"KEBUKE CLUB 可不可",   "name_en":"KEBUKE CLUB",                  "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境大廳（安檢前）","desc":"手搖茶飲，06:00–22:00","desc_en":"Taiwanese bubble tea, 06:00–22:00","tags":["手搖","茶飲","非管制"]},
    # ── 餐廳 · T2 非管制區 5F ───────────────────────────────────
    {"id":111, "name":"富山黑拉麵",           "name_en":"Toyama Black Ramen",           "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"日式富山黑拉麵，10:30–19:30","desc_en":"Toyama-style black soy ramen, 10:30–19:30","tags":["拉麵","日式","非管制","午餐"]},
    {"id":112, "name":"金仙滷肉飯",           "name_en":"Jin Xian Braised Pork Rice",   "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"台式滷肉飯，11:00–19:00","desc_en":"Taiwanese braised pork rice, 11:00–19:00","tags":["滷肉飯","台式","非管制","午餐"]},
    {"id":113, "name":"客意比薩．烤雞",       "name_en":"Ke Yi Pizza & Roast Chicken",  "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"披薩、烤雞，11:00–21:00","desc_en":"Pizza & roast chicken, 11:00–21:00","tags":["披薩","烤雞","西式","非管制","午餐"]},
    {"id":114, "name":"溪仔邊烤肉飯",         "name_en":"Xi Zai Bian BBQ Rice",         "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"台式烤肉飯，11:00–19:00","desc_en":"Taiwanese BBQ pork rice, 11:00–19:00","tags":["烤肉飯","台式","非管制","午餐"]},
    {"id":115, "name":"誠屋拉麵",             "name_en":"Makotoya Ramen",               "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"日式拉麵，11:00–21:00（中休 15:00–17:00）","desc_en":"Japanese ramen, 11:00–21:00 (break 15:00–17:00)","tags":["拉麵","日式","非管制","午餐"]},
    {"id":116, "name":"森高砂 cafe",          "name_en":"Mori Takasago Cafe",           "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"台灣茶、咖啡，10:00–16:00","desc_en":"Taiwanese tea & coffee, 10:00–16:00","tags":["咖啡","茶","非管制"]},
    {"id":117, "name":"星巴克",               "name_en":"Starbucks",                    "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"咖啡、輕食，07:00–20:00","desc_en":"Coffee & light meals, 07:00–20:00","tags":["星巴克","咖啡","非管制"]},
    {"id":118, "name":"7-Eleven",             "name_en":"7-Eleven",                     "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"便利商店便當、微波食品，24H","desc_en":"Convenience store, bento & microwave meals, 24H","tags":["超商","便當","7-11","24H","非管制"]},
    {"id":119, "name":"全家便利商店",         "name_en":"FamilyMart",                   "category":"restaurant","terminal":"T2","floor":"5F", "zone":"SKY PLAZA（非管制）","desc":"便利商店便當、微波食品，24H","desc_en":"Convenience store, bento & microwave meals, 24H","tags":["超商","便當","全家","24H","非管制"]},
    # ── 餐廳 · T2 管制區（安檢後）3F ────────────────────────────
    {"id":120, "name":"小王煮瓜",             "name_en":"Xiao Wang Braised Pork",       "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"米其林必比登，招牌黑金滷肉飯，05:00–23:00","desc_en":"Michelin Bib Gourmand. Signature braised pork rice, 05:00–23:00","tags":["滷肉飯","米其林","台式","管制","午餐"]},
    {"id":121, "name":"好好吃大餛飩",         "name_en":"Hao Hao Chi Wonton",           "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"大餛飩湯麵，05:00–23:00","desc_en":"Large wonton soup & noodles, 05:00–23:00","tags":["餛飩","湯麵","管制","午餐"]},
    {"id":122, "name":"烙張清真牛肉麵",       "name_en":"Luo Zhang Halal Beef Noodles", "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"清真牛肉麵，05:00–23:00","desc_en":"Halal beef noodles, 05:00–23:00","tags":["牛肉麵","清真","halal","管制","午餐"]},
    {"id":123, "name":"金仙滷肉飯",           "name_en":"Jin Xian Braised Pork Rice",   "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"台式滷肉飯，06:00–22:00","desc_en":"Taiwanese braised pork rice, 06:00–22:00","tags":["滷肉飯","台式","管制","午餐"]},
    {"id":124, "name":"洪祖師擔仔麵",         "name_en":"Hong Zu Shi Danzai Noodles",  "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"台南擔仔麵，06:00–22:30","desc_en":"Tainan danzai noodles, 06:00–22:30","tags":["擔仔麵","台南","麵","管制","午餐"]},
    {"id":125, "name":"堡島 Burger Land",     "name_en":"Burger Land",                  "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"創意漢堡，06:00–22:00","desc_en":"Creative burgers, 06:00–22:00","tags":["漢堡","管制","午餐"]},
    {"id":126, "name":"雲象泰式餐廳",         "name_en":"Yun Xiang Thai Restaurant",    "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"泰式料理，06:00–22:00","desc_en":"Thai cuisine, 06:00–22:00","tags":["泰式","泰國","管制","午餐"]},
    {"id":127, "name":"繼光香香雞",           "name_en":"Ji Guang Crispy Chicken",      "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"台式炸雞，07:00–23:00","desc_en":"Taiwanese fried chicken, 07:00–23:00","tags":["炸雞","台式","管制"]},
    {"id":128, "name":"饗牛 台灣牛肉麵家",    "name_en":"Xiang Niu Beef Noodles",       "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"台灣特色牛肉麵，06:00–22:00","desc_en":"Taiwanese specialty beef noodles, 06:00–22:00","tags":["牛肉麵","台式","管制","午餐"]},
    {"id":129, "name":"D3 Bar",               "name_en":"D3 Bar",                       "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"餐廳酒吧，06:00–23:00","desc_en":"Restaurant & bar, 06:00–23:00","tags":["酒吧","餐廳","管制"]},
    {"id":130, "name":"VEGE CREEK 蔬河",      "name_en":"VEGE CREEK",                   "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"蔬食料理，06:00–23:00","desc_en":"Vegetarian cuisine, 06:00–23:00","tags":["蔬食","素食","vegetarian","管制","午餐"]},
    {"id":131, "name":"興波咖啡",             "name_en":"Simple Kaffa",                 "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"世界冠軍咖啡師，精品咖啡，05:00–22:00","desc_en":"World champion barista specialty coffee, 05:00–22:00","tags":["咖啡","精品","管制"]},
    {"id":132, "name":"馬祖新村",             "name_en":"Matsu Xin Cun",                "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"台式飲品，06:00–22:00","desc_en":"Taiwanese drinks, 06:00–22:00","tags":["飲料","台式","管制"]},
    {"id":133, "name":"VWI COFFEE BAR",       "name_en":"VWI COFFEE BAR",               "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"咖啡飲品，05:00–23:00","desc_en":"Coffee & drinks, 05:00–23:00","tags":["咖啡","管制"]},
    {"id":134, "name":"星巴克",               "name_en":"Starbucks",                    "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"咖啡、輕食，05:30–22:00","desc_en":"Coffee & light meals, 05:30–22:00","tags":["星巴克","咖啡","管制"]},
    {"id":135, "name":"樂沐糕餅舖",           "name_en":"Le Mout Patisserie",           "category":"restaurant","terminal":"T2","floor":"3F", "zone":"出境安檢後","desc":"甜點、糕餅，24H","desc_en":"Pastries & cakes, 24H","tags":["甜點","糕餅","24H","管制"]},
    # ── 餐廳 · T2 管制區（安檢後）4F ────────────────────────────
    {"id":136, "name":"林東芳牛肉麵",         "name_en":"Lin Dong Fang Beef Noodles",   "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"台北知名牛肉麵，05:00–23:00","desc_en":"Famous Taipei beef noodles, 05:00–23:00","tags":["牛肉麵","台式","管制","午餐"]},
    {"id":137, "name":"摩斯漢堡",             "name_en":"MOS Burger",                   "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"日式漢堡，05:00–22:00","desc_en":"Japanese burgers, 05:00–22:00","tags":["漢堡","摩斯","burger","管制","午餐"]},
    {"id":138, "name":"小南門",               "name_en":"Xiao Nan Men",                 "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"台式點心，05:00–22:30","desc_en":"Taiwanese dim sum & snacks, 05:00–22:30","tags":["台式","點心","管制","午餐"]},
    {"id":139, "name":"老董牛肉麵",           "name_en":"Lao Dong Beef Noodles",        "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"台式紅燒牛肉麵，06:00–22:30","desc_en":"Taiwanese braised beef noodles, 06:00–22:30","tags":["牛肉麵","台式","管制","午餐"]},
    {"id":140, "name":"漢堡王",               "name_en":"Burger King",                  "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"速食漢堡，06:00–21:00","desc_en":"Fast food burgers, 06:00–21:00","tags":["漢堡","速食","burger","管制"]},
    {"id":141, "name":"吉豚屋",               "name_en":"Katsugoya",                    "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"日式豬排，06:00–23:00","desc_en":"Japanese pork cutlet, 06:00–23:00","tags":["豬排","日式","管制","午餐"]},
    {"id":142, "name":"豆豆里 DODOLI",        "name_en":"DODOLI Korean",                "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"創意韓美式料理，06:00–23:00","desc_en":"Creative Korean-American cuisine, 06:00–23:00","tags":["韓式","美式","管制","午餐"]},
    {"id":143, "name":"麥當勞",               "name_en":"McDonald's",                   "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"速食漢堡，06:00–23:00","desc_en":"Fast food burgers, 06:00–23:00","tags":["麥當勞","漢堡","速食","管制","午餐"]},
    {"id":144, "name":"萬芳冰室",             "name_en":"Wan Fang Bing Shi",            "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"港式茶餐廳、冰品，06:00–22:30","desc_en":"HK-style tea restaurant & desserts, 06:00–22:30","tags":["港式","茶餐廳","冰品","管制","午餐"]},
    {"id":145, "name":"雙月",                 "name_en":"Shuang Yue",                   "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"米其林必比登，養生湯品、台菜，06:00–23:00","desc_en":"Michelin Bib Gourmand. Healthy soups & Taiwanese cuisine, 06:00–23:00","tags":["米其林","台菜","湯品","管制","午餐"]},
    {"id":146, "name":"春水堂",               "name_en":"Chun Shui Tang",               "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"珍珠奶茶發源店、台式料理，06:00–20:00","desc_en":"Birthplace of bubble tea. Taiwanese cuisine, 06:00–20:00","tags":["珍珠奶茶","台式","管制","午餐"]},
    {"id":147, "name":"東京淺草炸雞",         "name_en":"Tokyo Asakusa Fried Chicken",  "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"日式炸雞，11:00–21:00","desc_en":"Japanese fried chicken, 11:00–21:00","tags":["炸雞","日式","管制"]},
    {"id":148, "name":"Jamba Juice",          "name_en":"Jamba Juice",                  "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"美式果昔、輕食，06:00–23:00","desc_en":"American smoothies & light food, 06:00–23:00","tags":["果昔","飲料","管制"]},
    {"id":149, "name":"Wing Cafe",            "name_en":"Wing Cafe",                    "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"咖啡、飲品，24H","desc_en":"Coffee & drinks, 24H","tags":["咖啡","24H","管制"]},
    {"id":150, "name":"興波咖啡",             "name_en":"Simple Kaffa",                 "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"世界冠軍咖啡師，精品咖啡，05:00–21:00","desc_en":"World champion barista specialty coffee, 05:00–21:00","tags":["咖啡","精品","管制"]},
    {"id":151, "name":"星巴克",               "name_en":"Starbucks",                    "category":"restaurant","terminal":"T2","floor":"4F", "zone":"出境安檢後","desc":"咖啡、輕食，05:30–23:00","desc_en":"Coffee & light meals, 05:30–23:00","tags":["星巴克","咖啡","管制"]},
]


def _fetch_amenities() -> tuple[list, str]:
    """回傳 (amenity_list, source)；1h 快取，TDX 失敗則用靜態資料。"""
    with _amenity_lock:
        if _amenity_cache["data"] and time.time() < _amenity_cache["expires_at"]:
            return _amenity_cache["data"], _amenity_cache["source"]

    token = _get_tdx_token()
    if token:
        try:
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            r = _requests.get(
                _TDX_AMENITY, headers=headers,
                params={"$format": "JSON", "$top": 1000, "$filter": "AirportID eq 'TPE'"},
                timeout=12,
            )
            if r.status_code == 200:
                body = r.json()
                raw  = body if isinstance(body, list) else body.get("data", [])
                if raw:
                    cleaned = _clean_tdx_amenities(raw)
                    with _amenity_lock:
                        _amenity_cache.update({"data": cleaned, "expires_at": time.time() + _AMENITY_TTL, "source": "tdx"})
                    return cleaned, "tdx"
        except Exception:
            pass

    with _amenity_lock:
        _amenity_cache.update({"data": _TPE_AMENITIES, "expires_at": time.time() + _AMENITY_TTL, "source": "static"})
    return _TPE_AMENITIES, "static"


def _clean_tdx_amenities(raw: list) -> list:
    """TDX AirportFacility 欄位轉為統一格式（若 API 有朝一日開放）。"""
    result = []
    cat_map = {
        "nursery": "nursery", "baby": "nursery",
        "water":   "water",   "drink": "water",
        "exchange":"exchange","currency":"exchange","fx":"exchange",
        "tax":     "taxrefund","refund":"taxrefund",
        "atm":     "banking", "bank":"banking","insurance":"banking",
        "luggage": "luggage", "baggage":"luggage","storage":"luggage",
        "medical": "medical", "clinic":"medical","pharmacy":"medical",
        "shower":  "shower",
        "prayer":  "prayer",  "worship":"prayer",
        "shop":    "shop",    "store":"shop","convenience":"shop",
        "info":    "info",    "service":"info",
        "access":  "accessible","wheelchair":"accessible",
    }
    for i, a in enumerate(raw):
        name_obj = a.get("FacilityName", {})
        name = name_obj.get("Zh_tw", "") if isinstance(name_obj, dict) else str(name_obj or "")
        loc_obj = a.get("LocationDescription", {})
        desc = loc_obj.get("Zh_tw", "") if isinstance(loc_obj, dict) else str(loc_obj or "")
        raw_cat = str(a.get("FacilityType", "")).lower()
        cat = next((v for k, v in cat_map.items() if k in raw_cat), "info")
        result.append({
            "id":       i + 1,
            "name":     name or a.get("FacilityID", ""),
            "category": cat,
            "terminal": a.get("TerminalID", ""),
            "floor":    a.get("Floor", ""),
            "zone":     a.get("Area", ""),
            "desc":     desc,
            "tags":     [name],
        })
    return result


@app.route("/visa-guide")
def visa_guide():
    return render_template("visa-guide.html")




@app.route("/amenities")
def amenities():
    return render_template("amenities.html")


@app.route("/loadsheet")
def loadsheet():
    return render_template("loadsheet.html")


@app.route("/wb")
def loadsheet_app():
    """Weight & Balance 獨立 app 版（加到主畫面用）：同一頁、同一份資料，換成 W&B 的 manifest 與圖示、隱藏返回"""
    return render_template("loadsheet.html", standalone=True)


@app.route("/cg")
def cg_estimate():
    """A320 重心概估（測試版）：從 /loadsheet 的 RESULT 進入，計算都在前端，不經後端"""
    return render_template("cg.html", back="/wb" if request.args.get("from") == "wb" else "/loadsheet")


@app.route("/lt")
def loadsheet_app_legacy():
    """舊網址：已加到主畫面的舊圖示點開仍可用"""
    return redirect("/wb", code=301)


# ──────────────────────────────────────────────
#  貨艙裝載計算 - 智慧分配 API
# ──────────────────────────────────────────────

_LOADSHEET_CODES = ("FD", "AK", "Z2")  # 有 A320/A321 艙位設定的機隊；機型改由 LDM 判斷


@app.route("/api/loadsheet/flights")
def loadsheet_flights_api():
    today    = _asiaair_today()
    # 最多可以看到明天（預先準備隔天的航班），再往後一律回今天
    tomorrow = (_dt.now(_tz(_td(hours=8))) + _td(days=1)).strftime("%Y-%m-%d")
    date_str = request.args.get("date", "").strip() or today
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date_str) or date_str > tomorrow:
        date_str = today
    flights, ok = _asiaair_fetch(date_str)
    if not ok:
        return jsonify({"error": "Notion 資料暫時無法連線，請稍後再試", "retry": True}), 503
    result = []
    for f in flights:
        if not (f.get("flight") or "").upper().startswith(_LOADSHEET_CODES):
            continue
        if not f.get("has_detail"):
            continue
        result.append({
            "notion_id": f["notion_id"],
            "flight":    f.get("flight", ""),
            "sta":       f.get("sta", ""),
            "origin":    f.get("origin", ""),
            "destination": f.get("destination", ""),   # 機場航班資料比對出的下一站（LIR 目的地預設）
            "reg":       (f.get("acft_reg") or "").strip(),
            "cgo":       f.get("cgo", ""),
            "eta":       (f.get("eta") or "").strip(),   # Notion 手填的 ETA，FR24 抓不到時當備援
        })
    return jsonify({"flights": result, "date": date_str})


# ── 抵達倒數：FR24 單一班號的航段（非官方端點，失敗時前端改用 Notion ETA）──
_FR24_HDR = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json",
}
_ls_eta_cache: dict = {}   # 班號 -> {"legs": [...], "expires_at": float}
_ls_eta_lock  = threading.Lock()
_LS_ETA_TTL   = 60         # 秒；FR24 打太兇會被擋 IP


# FR24_SOURCE=live：主機 IP 查不了班號（list.json 回 403）時，改用即時飛行資料。
# 只有飛行中（與追蹤過、剛落地）的航班有時間；還沒起飛或查不到就留空，不拿別的來源代替。
_FR24_ICAO = {"AK": "AXM", "D7": "XAX", "FD": "AIQ", "Z2": "APG", "QZ": "AWQ", "XJ": "TAX"}
_fr24_live_cache: dict = {}   # {"flights": [...], "expires_at": float}；所有航空一次查完，分開查會被限流（429）
_fr24_live_lock = threading.Lock()
_fr24_live_pause = 0.0        # 查詢失敗（例如 429 太頻繁）後，到這個時間前都不再打 FR24
_FR24_LOST_SEC  = 6 * 3600    # 最後一次在天上看到之後，還願意追落地時間多久
_FR24_KEEP_SEC  = 36 * 3600   # 已落地的紀錄留多久（前一天深夜的班，隔天整天還會顯示）
# 追蹤紀錄：班號 -> {FR24 航班 id: {"seen": 最後在天上看到的時間, "leg": 落地後定案的航段或 None}}
# 有 STATE_DIRECTORY（systemd 給的）就存檔，重啟後 LANDED 時間還在
_fr24_track: dict = {}
_fr24_track_lock = threading.Lock()
_FR24_TRACK_FILE = os.path.join(os.environ["STATE_DIRECTORY"], "fr24.json") if os.environ.get("STATE_DIRECTORY") else ""
if _FR24_TRACK_FILE:
    try:
        with open(_FR24_TRACK_FILE, encoding="utf-8") as _f:
            _fr24_track = _json.load(_f)
    except (OSError, ValueError):
        pass


def _fr24_track_save() -> None:
    """清掉過期紀錄並存檔；呼叫前要先拿 _fr24_track_lock。"""
    now = time.time()
    for no in list(_fr24_track):
        _fr24_track[no] = {i: r for i, r in _fr24_track[no].items()
                           if now - r["seen"] < (_FR24_KEEP_SEC if r["leg"] else _FR24_LOST_SEC)}
        if not _fr24_track[no]:
            del _fr24_track[no]
    if not _FR24_TRACK_FILE:
        return
    try:
        with open(_FR24_TRACK_FILE + ".tmp", "w", encoding="utf-8") as f:
            _json.dump(_fr24_track, f)
        os.replace(_FR24_TRACK_FILE + ".tmp", _FR24_TRACK_FILE)
    except OSError as e:
        app.logger.warning(f"_fr24_track_save: {e}")


def _fr24_landed_legs(no: str) -> list:
    with _fr24_track_lock:
        return [r["leg"] for r in _fr24_track.get(no, {}).values() if r["leg"]]


def _fr24_live_legs(no: str) -> "list | None":
    """用即時飛行資料湊出跟 _fr24_tpe_legs 同格式的航段；查詢失敗丟例外，不支援的航空或暫停中回 None。"""
    global _fr24_live_pause
    if no[:2] not in _FR24_ICAO:
        return None
    from FlightRadarAPI import FlightRadar24API
    fr  = FlightRadar24API()
    now = time.time()
    with _fr24_live_lock:   # 同時只抓一次，其他執行緒等著用快取
        if time.time() < _fr24_live_pause:
            return None
        c = _fr24_live_cache
        if now >= c.get("expires_at", 0):
            try:
                c.update(flights=fr.get_flights(airline=",".join(_FR24_ICAO.values())), expires_at=now + _LS_ETA_TTL)
            except Exception:
                _fr24_live_pause = time.time() + 120   # 鎖還沒放開就先設，後面排隊的才不會接著打
                raise
        flights = c["flights"]
    with _fr24_track_lock:
        for f in flights:
            if (f.number or "").upper() == no and f.destination_airport_iata == "TPE":
                r = _fr24_track.setdefault(no, {}).setdefault(f.id, {"seen": now, "leg": None})
                r["seen"] = now
        _fr24_track_save()
        todo = [i for i, r in _fr24_track.get(no, {}).items() if not r["leg"]]

    class _Id:
        def __init__(self, fid): self.id = fid

    legs = []
    for fid in todo:
        d  = fr.get_flight_details(_Id(fid))
        ap = d.get("airport") or {}
        t  = d.get("time") or {}
        tg = lambda a, b: (t.get(a) or {}).get(b)
        if not tg("scheduled", "arrival"):
            continue
        leg = {
            "origin": (((ap.get("origin") or {}).get("code") or {}).get("iata")) or "",
            "sta": tg("scheduled", "arrival"), "eta": tg("estimated", "arrival"), "ata": tg("real", "arrival"),
            "std": tg("scheduled", "departure"), "etd": tg("estimated", "departure"), "atd": tg("real", "departure"),
            "live": bool((d.get("status") or {}).get("live")),
            "canceled": False,
        }
        if leg["ata"]:   # 落地時間確定了，存起來不再查
            with _fr24_track_lock:
                if fid in _fr24_track.get(no, {}):
                    _fr24_track[no][fid]["leg"] = leg
                    _fr24_track_save()
        else:
            legs.append(leg)
    return legs + _fr24_landed_legs(no)


def _fr24_tpe_legs(no: str, force: bool = False) -> "list | None":
    """FR24 查單一班號，只留目的地 TPE 的航段（時間都是 UNIX 秒）。失敗回 None。
    force：手動刷新略過快取，但 10 秒內抓過就沿用，避免連按被 FR24 擋 IP。"""
    now = time.time()
    with _ls_eta_lock:
        c = _ls_eta_cache.get(no)
        if c and now < (c["expires_at"] - _LS_ETA_TTL + 10 if force else c["expires_at"]):
            return c["legs"]
    if os.environ.get("FR24_SOURCE") == "live":
        global _fr24_live_pause
        legs = None
        if now >= _fr24_live_pause:
            try:
                legs = _fr24_live_legs(no)
            except Exception as e:
                _fr24_live_pause = time.time() + 120
                app.logger.warning(f"_fr24_live_legs {no}: {type(e).__name__} {str(e)[:80]}")
        if legs is None:   # 暫停中或查詢失敗：已落地的紀錄仍然有效
            return _fr24_landed_legs(no) or None
        if legs is not None:
            with _ls_eta_lock:
                _ls_eta_cache[no] = {"legs": legs, "expires_at": now + _LS_ETA_TTL}
        return legs
    try:
        r = _requests.get(
            "https://api.flightradar24.com/common/v1/flight/list.json",
            params={"query": no, "fetchBy": "flight", "page": 1, "limit": 25},
            headers=_FR24_HDR, timeout=8,
        )
        rows = ((r.json().get("result") or {}).get("response") or {}).get("data") or []
    except Exception:
        return None
    legs = []
    for x in rows:
        ap   = x.get("airport") or {}
        dest = ((ap.get("destination") or {}).get("code") or {}).get("iata")
        if dest != "TPE":
            continue
        t  = x.get("time") or {}
        tg = lambda a, b: (t.get(a) or {}).get(b)
        st = x.get("status") or {}
        legs.append({
            "origin": ((ap.get("origin") or {}).get("code") or {}).get("iata") or "",
            "sta": tg("scheduled", "arrival"), "eta": tg("estimated", "arrival"), "ata": tg("real", "arrival"),
            "std": tg("scheduled", "departure"), "etd": tg("estimated", "departure"), "atd": tg("real", "departure"),
            "live": bool(st.get("live")),
            # FR24 標記取消（generic.status.text = canceled／cancelled）
            "canceled": "cancel" in str(((st.get("generic") or {}).get("status") or {}).get("text") or "").lower(),
        })
    with _ls_eta_lock:
        _ls_eta_cache[no] = {"legs": legs, "expires_at": now + _LS_ETA_TTL}
    return legs


def _ls_sta_ts(date_str: str, sta: str) -> "float | None":
    """Notion 的 STA（'23:15（前一天）'、'00:30（隔天）'）→ 台灣時間的 UNIX 秒。"""
    m = _re.search(r"(\d{1,2}):(\d{2})", sta or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    try:
        base = _dt.strptime(date_str, "%Y-%m-%d").replace(tzinfo=_tz(_td(hours=8)))
    except ValueError:
        return None
    day = -1 if "前一天" in sta else 1 if ("隔天" in sta or "翌日" in sta) else 0
    return (base + _td(days=day, hours=int(m.group(1)), minutes=int(m.group(2)))).timestamp()


@app.route("/api/loadsheet/eta")
def loadsheet_eta_api():
    """?date=YYYY-MM-DD&fl=AK177/177|23:15（前一天）,Z2128/129|00:00 → 每班的起飛／抵達狀態"""
    date_str = request.args.get("date", "").strip()
    try:
        _dt.strptime(date_str, "%Y-%m-%d")   # 格式對但日期不存在（2026-02-30）也改用今天，不然後面比對會 500
    except ValueError:
        date_str = _asiaair_today()
    reqs = []
    for part in request.args.get("fl", "").split(",")[:30]:
        flight, _, sta = part.partition("|")
        no = flight.split("/")[0].strip().upper()
        if _re.match(r"^[A-Z0-9]{2}\d{1,4}[A-Z]?$", no):
            reqs.append((flight.strip(), no, _ls_sta_ts(date_str, sta)))

    nos = sorted({no for _, no, _ in reqs})
    with ThreadPoolExecutor(max_workers=6) as pool:
        force = request.args.get("force") == "1"
        legs_by_no = dict(zip(nos, pool.map(lambda n: _fr24_tpe_legs(n, force), nos)))

    out = {}
    for flight, no, target in reqs:
        legs = [l for l in (legs_by_no.get(no) or []) if l["sta"]]
        if target is None:   # STA 沒填：用當天中午找最近的那段
            target = _ls_sta_ts(date_str, "12:00")
            limit = 14 * 3600
        else:
            limit = 6 * 3600
        leg = min(legs, key=lambda l: abs(l["sta"] - target), default=None)
        if not leg or abs(leg["sta"] - target) > limit:
            out[flight] = None
            continue
        if leg.get("canceled") and not leg["atd"]:
            state = "canceled"
        elif leg["ata"]:
            state = "landed"
        elif leg["atd"] or leg["live"]:
            state = "airborne"
        else:
            state = "scheduled"
        out[flight] = {"state": state, **{k: leg[k] for k in ("origin", "sta", "eta", "ata", "std", "etd", "atd")}}
    return jsonify({"date": date_str, "flights": out, "fr24_ok": any(v is not None for v in legs_by_no.values()),
                    "now": int(time.time())})


_LOADSHEET_PARSE_PROMPT = (
    "你是機場地勤的裝載助理。以下是一班飛機落地台北（TPE）前，系統附加的圖片／檔案／文字，"
    "其中可能有 LDM 裝載電報，也可能只有維修通知、旅客交接、聊天截圖等無關內容。\n"
    "請只看 LDM（或同一封信裡的裝載說明），找出「飛機在 TPE 落地後仍留在機上、要繼續飛往下一站」的項目：\n"
    "- crew：組員行李（CREW BAG / CREW BGE），例如 'CREW BAG: 6/61 KGS @ HOLD.5'、'05 PCS CREW BGE LDD AT H3'\n"
    "- rush：Rush bag 急件行李（RUSH BAG / RUSH BGE / RUSH，前一班漏裝補運的行李），寫法跟組員行李類似，例如 'RUSH BAG: 3/45 KGS @ HOLD.5'、'02 PCS RUSH BGE LDD AT H4'；跟 crew 分開回報，不要合併\n"
    "- toolbox：工具箱（TOOL BOX / TOOLBOX），常常只寫重量，例如 'TOOL BOX 25 KGS'，也要回報\n"
    "- transit：往下一站的旅客轉機／過境行李（PASSENGER BAG TRANSIT、JOINING BGE、TRANSIT BAG、FLY THRU 的行李）\n"
    "- trash：垃圾（GRBS / GARBAGE）\n"
    "規則：\n"
    "1. 只回報留機往下一站的項目；在 TPE 卸下的行李、貨物不要算。如果 TPE 是終點站，五項都回 null。"
    "組員行李、Rush bag 和工具箱只要出現在 LDM 的貨艙分配（例如 'H.5 = BAG 63 KGS,CREW BAG 6 PCS,TOOL BOX 25 KGS'）或 SI，"
    "且沒寫在 TPE 卸下（OFFLOAD），就視為留機。\n"
    "2. 件數 pcs、重量 kg 要照原文數字；同一項在不同段落分別寫了件數和重量時要合併成一筆。"
    "例如下一站段落寫 '-BGE PW : 1PCS/13KGS'、最後寫 '01 PCS JOINING BGE LDD AT H3'，轉機行李就是 1 件 13 KG、HOLD3。"
    "原文完全沒寫的欄位才回 null，不要推算。\n"
    "3. 貨艙 hold 統一寫成 HOLD1～HOLD5（H.5、HOLD.5、H5、AT H3 都要轉換，例如 AT H3 → HOLD3）；沒寫艙位就回 null。\n"
    "4. quote 照抄你依據的原文（可以多行，用 \\n 分隔），讓人工核對。\n"
    "5. 寫成 NIL、0 的項目回 null。\n"
    "嚴格以 JSON 回傳，不得輸出其他內容，格式：\n"
    '{"ldm_found":true,"onward":"OKA",'
    '"crew":{"pcs":6,"kg":61,"hold":"HOLD5","quote":"CREW BAG: 6/61 KGS @ HOLD.5"},'
    '"rush":null,'
    '"toolbox":{"pcs":null,"kg":25,"hold":"HOLD5","quote":"TOOL BOX 25 KGS"},'
    '"transit":null,"trash":null}\n'
    "ldm_found：內容裡有沒有 LDM 或裝載說明；onward：下一站機場代碼，沒有就空字串。\n"
    "另外請回傳 aircraft：LDM 開頭的航班行（格式「航班/日期.機號.座位配置.組員」，例如 'FD230/24.HSBBX.Y180.2/4'）"
    "裡的機號 reg（去掉連字號）與座位總數 seats（Y180 → 180；C12Y168 → 180）；"
    "若原文直接寫了 A320 或 A321（含 A320N、A321N、A21N）就填 type，沒寫就回 null，不要推算；quote 照抄那一行。"
    "找不到就整個 aircraft 回 null。格式："
    '"aircraft":{"reg":"HSBBX","seats":180,"type":null,"quote":"FD230/24.HSBBX.Y180.2/4"}\n'
    "另外請找貨單（CARGO MANIFEST／AIRWAY BILL 清單），回傳 cargo：只算「在 TPE 裝上這班飛機、往下一站」的出口貨；"
    "裝卸站寫明在 TPE 卸下（POINT OF UNLOADING: TPE、目的地 TPE）的進口貨單不要算。"
    "每一筆提單（AWB）一行：awb 提單號碼、pcs 件數、kg 重量、desc 品名（簡短，原文沒有就空字串）、dest 目的地代碼；"
    "照原文數字，不要推算；同一張提單分成多行時合併。total 是貨單底部的總件數／總重量（沒寫就回 null）。"
    "quote 照抄貨單的航班行與總計行。找不到出口貨單就整個 cargo 回 null；貨單寫 NIL 就回 "
    '{"nil":true}。格式：'
    '"cargo":{"lines":[{"awb":"618-12345675","pcs":3,"kg":45.5,"desc":"GARMENTS","dest":"KUL"}],'
    '"total":{"pcs":3,"kg":45.5},"quote":"AK177/30NOV TPE-KUL\\nTOTAL 3 PCS 45.5 KG"}\n'
    "另外請回傳 arrival：飛機落地 TPE 時各貨艙的裝載重量（LIR 的 ARRIVAL LOAD）。"
    "LDM 每個目的地一行，例如 '-TPE.75/0/0.T1318.1/76.3/1235.5/7.PAX/0/0'，T 後面是該站總重，"
    "接著『艙位/重量』（1/76 是 1 艙 76 KG）。有多個目的地行時，同一艙的重量要加總；"
    "h1～h5 是各艙重量，LDM 沒列的艙回 0，total 是所有目的地 T 值加總；照原文數字，不要推算；quote 照抄那幾行。"
    "找不到就整個 arrival 回 null。格式："
    '"arrival":{"h1":76,"h2":0,"h3":1235,"h4":0,"h5":7,"total":1318,"quote":"-TPE.75/0/0.T1318.1/76.3/1235.5/7"}'
)


def _loadsheet_clean_aircraft(raw) -> "dict | None":
    """LDM 的機號與座位數 → 機型：原文寫明的優先，否則依座位數（A320 約 180～186 座，A321 230 座以上）。"""
    if not isinstance(raw, dict):
        return None
    quote = str(raw.get("quote") or "").strip()[:200]
    # 機號以航班行原文為準（Gemini 偶爾會把後面的字黏進 reg）
    m = _re.match(r"^[A-Z0-9]+/\d+\.([A-Z0-9-]+)\.", quote.upper())
    reg = _re.sub(r"[^A-Z0-9]", "", m.group(1) if m else str(raw.get("reg") or "").upper())[:8]
    try:
        seats = int(float(raw.get("seats")))
    except (TypeError, ValueError):
        seats = None
    t = str(raw.get("type") or "").upper()
    if "321" in t or t == "A21N":
        ac = "A321"
    elif "320" in t or t == "A20N":
        ac = "A320"
    elif seats and seats >= 200:
        ac = "A321"
    elif seats and 150 <= seats < 200:
        ac = "A320"
    else:
        ac = ""
    if not (reg or ac):
        return None
    return {"reg": reg, "seats": seats, "type": ac, "quote": quote}

_LOADSHEET_ITEMS = ("crew", "rush", "toolbox", "transit", "trash")


def _ls_num(x):
    try:
        n = float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return int(n) if n.is_integer() else round(n, 1)


def _loadsheet_clean_cargo(raw) -> "dict | None":
    """出口貨單：每張提單一行（件數／重量），貨單沒寫艙位，艙位留給人選。"""
    if not isinstance(raw, dict):
        return None
    if raw.get("nil"):
        return {"nil": True, "lines": [], "total": None, "quote": str(raw.get("quote") or "").strip()[:400]}
    lines = []
    for x in (raw.get("lines") or [])[:20]:
        if not isinstance(x, dict):
            continue
        pcs, kg = _ls_num(x.get("pcs")), _ls_num(x.get("kg"))
        if pcs is None and kg is None:
            continue
        lines.append({"awb": str(x.get("awb") or "").strip()[:20], "pcs": pcs, "kg": kg,
                      "desc": str(x.get("desc") or "").strip()[:40], "dest": str(x.get("dest") or "").strip().upper()[:3]})
    t = raw.get("total") if isinstance(raw.get("total"), dict) else {}
    total = {"pcs": _ls_num(t.get("pcs")), "kg": _ls_num(t.get("kg"))}
    if total["pcs"] is None and total["kg"] is None:
        total = None
    if not lines and not total:
        return None
    return {"nil": False, "lines": lines, "total": total, "quote": str(raw.get("quote") or "").strip()[:400]}


def _loadsheet_clean_arrival(raw) -> "dict | None":
    """LDM 落地時各艙重量（LIR ARRIVAL LOAD）：0 也是有效值，全部讀不到才回 None。"""
    if not isinstance(raw, dict):
        return None

    def _n(x):
        try:
            n = float(str(x).replace(",", ""))
        except (TypeError, ValueError):
            return None
        if n < 0:
            return None
        return int(n) if n.is_integer() else round(n, 1)

    out = {f"h{i}": _n(raw.get(f"h{i}")) for i in range(1, 6)}
    if all(v is None for v in out.values()):
        return None
    out["total"] = _n(raw.get("total"))
    out["quote"] = str(raw.get("quote") or "").strip()[:300]
    return out


def _loadsheet_clean_item(raw) -> "dict | None":
    """整理 Gemini 回傳的單一項目：數字轉型、艙位格式檢查，沒有任何數值就當作沒有。"""
    if not isinstance(raw, dict):
        return None

    def _num(x):
        try:
            n = float(x)
        except (TypeError, ValueError):
            return None
        if n <= 0:
            return None
        return int(n) if n.is_integer() else round(n, 1)

    pcs, kg = _num(raw.get("pcs")), _num(raw.get("kg"))
    # H3、H.3、HOLD.5、HOLD 5、5 都轉成 HOLD5
    m = _re.match(r"^(?:HOLD|H)?([1-5])$", str(raw.get("hold") or "").upper().replace(" ", "").replace(".", ""))
    hold = f"HOLD{m.group(1)}" if m else ""
    if pcs is None and kg is None:
        return None
    return {"pcs": pcs, "kg": kg, "hold": hold, "quote": str(raw.get("quote") or "").strip()[:400]}


def _loadsheet_parse(notion_id: str):
    import base64 as _base64

    items = _asiaair_fetch_detail(notion_id)
    if items is None:
        return None, "Notion is temporarily unavailable"
    if not items:
        return {"ldm_found": False}, None

    cache_key = f"loadsheet:parse:v13:{notion_id}:{_asiaair_content_sig(items)}"
    cached = _kv_get(cache_key)
    if isinstance(cached, dict) and "ldm_found" in cached:
        return cached, None

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return None, "Gemini API key is not configured on the server"

    parts = [{"text": _LOADSHEET_PARSE_PROMPT}]
    full_text = "\n".join(it["text"] for it in items if it["type"] == "text" and it.get("text"))
    if full_text.strip():
        parts.append({"text": "Notion 頁面文字：\n" + full_text[:6000]})
    for it in [x for x in items if x["type"] in ("image", "file")][-8:]:  # 上限 8 個；LDM 常在後面幾張，留最後的
        data, mime = _asiaair_download_bytes(it["url"])
        if not data or not mime:
            continue
        if it["type"] == "file" and "pdf" not in mime:
            continue
        parts.append({"inline_data": {"mime_type": mime, "data": _base64.b64encode(data).decode("utf-8")}})

    if len(parts) <= 1:
        return {"ldm_found": False}, None

    resp, _, err_msg = _asiaair_call_gemini(api_key, parts)
    if resp is None:
        return None, err_msg or "AI recognition failed"

    try:
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            lines = text.splitlines()
            text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        raw = _json.loads(text)
    except Exception as e:
        return None, f"Failed to parse AI response: {e}"

    result = {
        "ldm_found": bool(raw.get("ldm_found")),
        "onward":    str(raw.get("onward") or "").upper()[:3],
        "aircraft":  _loadsheet_clean_aircraft(raw.get("aircraft")),
        "cargo":     _loadsheet_clean_cargo(raw.get("cargo")),
        "arrival":   _loadsheet_clean_arrival(raw.get("arrival")),
    }
    for key in _LOADSHEET_ITEMS:
        result[key] = _loadsheet_clean_item(raw.get(key))

    # 還沒上傳 LDM 的航班不快取，之後補上就能重新辨識
    if result["ldm_found"]:
        _kv_set(cache_key, result)
    return result, None


@app.route("/api/loadsheet/parse/<notion_id>")
def loadsheet_parse_api(notion_id):
    if not _NOTION_ID_RE.match(notion_id):
        return jsonify({"error": "invalid id"}), 400
    result, err = _loadsheet_parse(notion_id)
    if result is None:
        return jsonify({"error": err or "Parse failed"}), 503
    return jsonify(result)


_LOADSHEET_PAX_PROMPT = (
    "這是航空公司報到系統 GoNow 的「Flight Summary」畫面照片（可能是斜拍螢幕、有摩爾紋）。請讀出：\n"
    "- flight：標題列的航班，例如 'FD 231' 回 'FD231'；date：標題列日期原文，例如 '1Dec'\n"
    "- Zone Counts 表：Total 列與每個分區列（1 (1-10)、2 (11-21)、3 (22-31) 或 3 (22-32)）的 Male、Female、Child、Total、Infant\n"
    "- Baggage Counts 表 Total 列的 Weight（kg）與 Checked（件數）\n"
    "照原文數字，看不清楚的欄位回 null，不要推算。嚴格以 JSON 回傳，不得輸出其他內容，格式：\n"
    '{"found":true,"flight":"FD231","date":"1Dec",'
    '"total":{"male":30,"female":78,"child":3,"infant":0,"total":111},'
    '"zones":[{"zone":1,"rows":"1-10","male":5,"female":21,"child":0,"infant":0,"total":26},'
    '{"zone":2,"rows":"11-21","male":17,"female":32,"child":3,"infant":0,"total":52},'
    '{"zone":3,"rows":"22-31","male":8,"female":25,"child":0,"infant":0,"total":33}],'
    '"bags":{"pcs":75,"kg":1108}}\n'
    "照片不是 GoNow Flight Summary 就回 {\"found\":false}。"
)


def _ls_int0(x):
    """人數：0 是有效值；讀不到回 None。"""
    try:
        n = float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return int(n) if n >= 0 and n.is_integer() else None


@app.route("/api/loadsheet/pax", methods=["POST"])
def loadsheet_pax_api():
    """GoNow Flight Summary 照片 → 各分區人數與行李總數（LIR 旅客欄位用）。照片只在這次請求用，不存。"""
    import base64 as _base64
    body = request.get_json(silent=True) or {}
    img = str(body.get("image") or "")
    mime = str(body.get("mime") or "image/jpeg")
    if mime not in ("image/jpeg", "image/png", "image/webp") or not img or len(img) > 4_000_000:
        return jsonify({"error": "Photo missing or too large"}), 400
    try:
        _base64.b64decode(img, validate=True)
    except Exception:
        return jsonify({"error": "Invalid photo data"}), 400
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return jsonify({"error": "Gemini API key is not configured on the server"}), 503
    resp, _, err_msg = _asiaair_call_gemini(api_key, [{"text": _LOADSHEET_PAX_PROMPT}, {"inline_data": {"mime_type": mime, "data": img}}])
    if resp is None:
        return jsonify({"error": err_msg or "AI recognition failed"}), 503
    try:
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            lines = text.splitlines()
            text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        raw = _json.loads(text)
    except Exception as e:
        return jsonify({"error": f"Failed to parse AI response: {_safe_err(e)}"}), 503
    if not isinstance(raw, dict) or not raw.get("found"):
        return jsonify({"found": False})

    def _row(r):
        r = r if isinstance(r, dict) else {}
        return {k: _ls_int0(r.get(k)) for k in ("male", "female", "child", "infant", "total")}

    zones = []
    for z in (raw.get("zones") or [])[:3]:
        if isinstance(z, dict):
            zones.append({"zone": _ls_int0(z.get("zone")), "rows": str(z.get("rows") or "")[:8], **_row(z)})
    b = raw.get("bags") if isinstance(raw.get("bags"), dict) else {}
    return jsonify({
        "found": True,
        "flight": _re.sub(r"[^A-Z0-9]", "", str(raw.get("flight") or "").upper())[:8],
        "date": str(raw.get("date") or "")[:12],
        "total": _row(raw.get("total")),
        "zones": zones,
        "bags": {"pcs": _ls_int0(b.get("pcs")), "kg": _ls_num(b.get("kg"))},
    })


@app.route("/api/loadsheet/state/<sync_id>")
def loadsheet_state_get(sync_id):
    if not _valid_sync_id(sync_id):
        return jsonify({"error": "invalid sync_id"}), 400
    data = _kv_get(f"loadsheet:state:{sync_id}") or {}
    return jsonify(data)


@app.route("/api/loadsheet/state/<sync_id>", methods=["POST"])
def loadsheet_state_set(sync_id):
    if not _valid_sync_id(sync_id):
        return jsonify({"error": "invalid sync_id"}), 400
    data = request.get_json(force=True) or {}
    _kv_set(f"loadsheet:state:{sync_id}", data)
    return jsonify({"ok": True})


@app.route("/api/amenities")
def amenities_api():
    data, source = _fetch_amenities()
    return jsonify({
        "data":       data,
        "categories": _AMENITY_CATEGORIES,
        "source":     source,
        "count":      len(data),
        "updated_at": _tw_hms(),
    })


# ──────────────────────────────────────────────
#  Share 剪貼簿後端（Upstash Redis 優先，本機 fallback in-memory）
# ──────────────────────────────────────────────
_SHARE_TTL  = 43200  # 12 小時

# ── in-memory fallback（本機開發用）────────────
_SHARE: dict       = {}
_SHARE_ROOMS: dict = {}  # code -> created_at，全域房間清單 fallback
_SHARE_LOCK        = threading.Lock()

def _share_cleanup():
    while True:
        time.sleep(3600)
        cutoff = time.time() - _SHARE_TTL
        with _SHARE_LOCK:
            expired = [k for k, v in _SHARE.items() if v.get("updated_at", 0) < cutoff]
            for k in expired:
                del _SHARE[k]
            old = [k for k, ts in _SHARE_ROOMS.items() if ts < cutoff]
            for k in old:
                del _SHARE_ROOMS[k]

threading.Thread(target=_share_cleanup, daemon=True).start()

# ── Upstash Redis REST helpers ──────────────────
def _redis(method: str, *args):
    """執行單一 Upstash Redis REST 命令；失敗回傳 None。"""
    url   = os.environ.get("KV_REST_API_URL", "")
    token = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not token:
        return None
    try:
        r = _requests.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=[method, *[str(a) for a in args]],
            timeout=5,
        )
        return r.json().get("result")
    except Exception:
        return None

def _share_get(code: str) -> dict | None:
    raw = _redis("GET", f"share:{code}")
    if raw is None:
        # fallback
        with _SHARE_LOCK:
            v = _SHARE.get(code)
            return dict(v) if v else None
    try:
        return _json.loads(raw)
    except Exception:
        return None

def _share_set(code: str, room: dict):
    serialized = _json.dumps(room)
    result = _redis("SET", f"share:{code}", serialized, "EX", _SHARE_TTL)
    if result is None:
        with _SHARE_LOCK:
            _SHARE[code] = room

def _share_list_add(code: str, ts: float):
    """將房間加入全域清單（Redis Sorted Set）。"""
    _redis("ZADD", "share:rooms", str(ts), code)
    _redis("ZREMRANGEBYSCORE", "share:rooms", "-inf", str(ts - _SHARE_TTL))
    with _SHARE_LOCK:
        _SHARE_ROOMS[code] = ts

def _share_list_get() -> list[str]:
    """回傳最近 12 小時建立的房間碼，最新在前，最多 20 筆。"""
    cutoff = str(time.time() - _SHARE_TTL)
    result = _redis("ZREVRANGEBYSCORE", "share:rooms", "+inf", cutoff, "LIMIT", "0", "20")
    if result is not None:
        return list(result) if isinstance(result, list) else []
    with _SHARE_LOCK:
        now = time.time()
        active = [(k, ts) for k, ts in _SHARE_ROOMS.items() if ts > now - _SHARE_TTL]
        active.sort(key=lambda x: x[1], reverse=True)
        return [k for k, _ in active[:20]]

def _share_del(code: str):
    result = _redis("DEL", f"share:{code}")
    _redis("ZREM", "share:rooms", code)
    if result is None:
        with _SHARE_LOCK:
            _SHARE.pop(code, None)
    with _SHARE_LOCK:
        _SHARE_ROOMS.pop(code, None)

def _share_exists(code: str) -> bool:
    result = _redis("EXISTS", f"share:{code}")
    if result is not None:
        return bool(int(result))
    with _SHARE_LOCK:
        return code in _SHARE

def _sc(resp):
    resp.headers["Access-Control-Allow-Origin"]  = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, PUT, POST, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Cache-Control"] = "no-store"
    return resp

@app.route("/share")
def share():
    return render_template("share.html")

@app.route("/api/share/imagekit-auth")
def imagekit_auth():
    private_key = os.environ.get("IMAGEKIT_PRIVATE_KEY", "")
    if not private_key:
        return _sc(jsonify({"error": "IMAGEKIT_PRIVATE_KEY not set"})), 503
    token  = secrets.token_hex(16)
    expire = int(time.time()) + 1800
    signature = hmac.new(
        private_key.encode(),
        (token + str(expire)).encode(),
        hashlib.sha1
    ).hexdigest()
    return _sc(jsonify({"token": token, "expire": expire, "signature": signature}))

_SHARE_RATE: dict = {}   # ip -> [timestamps]
_SHARE_RATE_LOCK = threading.Lock()
_SHARE_RATE_WINDOW = 3600   # 1 小時
_SHARE_RATE_LIMIT  = 20     # 每 IP 每小時最多建立 20 間

@app.route("/api/share/room", methods=["POST", "OPTIONS"])
def share_create():
    if request.method == "OPTIONS":
        return _sc(jsonify({}))
    ip  = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    now = time.time()
    with _SHARE_RATE_LOCK:
        ts_list = _SHARE_RATE.get(ip, [])
        ts_list = [t for t in ts_list if now - t < _SHARE_RATE_WINDOW]
        if len(ts_list) >= _SHARE_RATE_LIMIT:
            _SHARE_RATE[ip] = ts_list
            return _sc(jsonify({"error": "rate_limit"})), 429
        ts_list.append(now)
        _SHARE_RATE[ip] = ts_list
    code = None
    for _ in range(10):
        c = str(random.randint(1000, 9999))
        if not _share_exists(c):
            _share_set(c, {"type": "text", "content": "", "file_name": "", "images": [], "updated_at": now})
            code = c
            break
    if not code:
        return _sc(jsonify({"error": "retry later"})), 503
    _share_list_add(code, now)
    return _sc(jsonify({"code": code}))

@app.route("/api/share/room/<code>", methods=["GET", "PUT", "DELETE", "OPTIONS"])
def share_room(code):
    if request.method == "OPTIONS":
        return _sc(jsonify({}))
    if request.method == "GET":
        room = _share_get(code)
        if not room:
            return _sc(jsonify({"error": "not found"})), 404
        return _sc(jsonify({
            "type":       room.get("type", "text"),
            "content":    room.get("content", ""),
            "file_name":  room.get("file_name", ""),
            "images":     room.get("images", []),
            "updated_at": room.get("updated_at", 0),
        }))
    elif request.method == "PUT":
        room = _share_get(code)
        if not room:
            return _sc(jsonify({"error": "not found"})), 404
        body = request.get_json(silent=True) or {}
        if "type"      in body: room["type"]      = body["type"]
        if "content"   in body: room["content"]   = body["content"]
        if "file_name" in body: room["file_name"] = body["file_name"]
        if "images"    in body: room["images"]    = body["images"] if isinstance(body["images"], list) else []
        room["updated_at"] = time.time()
        _share_set(code, room)
        return _sc(jsonify({"ok": True}))
    elif request.method == "DELETE":
        _share_del(code)
        return _sc(jsonify({"ok": True}))

@app.route("/api/share/rooms", methods=["GET", "OPTIONS"])
def share_rooms_list():
    if request.method == "OPTIONS":
        return _sc(jsonify([]))
    codes = _share_list_get()
    rooms = []
    for code in codes:
        data = _share_get(code)
        if not data:
            continue
        t = data.get("type", "text")
        if t == "text" and data.get("content"):
            preview = data["content"][:60]
        elif t == "images" and data.get("images"):
            preview = f"🖼️ {len(data['images'])} 張圖片"
        elif t == "file" and data.get("file_name"):
            preview = f"📎 {data['file_name']}"
        else:
            preview = ""
        rooms.append({
            "code":       code,
            "preview":    preview,
            "updated_at": data.get("updated_at", 0),
        })
    return _sc(jsonify(rooms))


# ══════════════════════════════════════════════
#  Weather 飛安天氣防禦面板（CWA API）
# ══════════════════════════════════════════════
_CWA_BASE = "https://opendata.cwa.gov.tw/api/v1/rest/datastore"

# 30 分鐘快取
_WEATHER_CACHE: dict = {}
_WEATHER_CACHE_LOCK = threading.Lock()
_WEATHER_CACHE_TTL  = 1800

# 縣市 → CWA 鄉鎮預報端點 ID
_COUNTY_ENDPOINT = {
    # 偶數端點 = 12 小時預報，含最高/最低溫、最高體感溫、12h降雨機率
    "宜蘭縣": "F-D0047-003", "桃園市": "F-D0047-007", "新竹縣": "F-D0047-011",
    "苗栗縣": "F-D0047-015", "彰化縣": "F-D0047-019", "南投縣": "F-D0047-023",
    "雲林縣": "F-D0047-027", "嘉義縣": "F-D0047-031", "屏東縣": "F-D0047-035",
    "臺東縣": "F-D0047-039", "花蓮縣": "F-D0047-043", "澎湖縣": "F-D0047-047",
    "基隆市": "F-D0047-051", "新竹市": "F-D0047-055", "嘉義市": "F-D0047-059",
    "臺北市": "F-D0047-063", "高雄市": "F-D0047-067", "新北市": "F-D0047-071",
    "臺中市": "F-D0047-075", "臺南市": "F-D0047-079", "連江縣": "F-D0047-083",
    "金門縣": "F-D0047-087",
}

# Wx 代碼 → Bootstrap Icons class（CWA 1-42）
_WX_ICON = {
    1:"sun-fill",          2:"cloud-sun-fill",          3:"cloud-sun-fill",
    4:"cloud-sun-fill",    5:"clouds-fill",             6:"cloud-fill",
    7:"cloud-fill",        8:"cloud-drizzle-fill",      9:"cloud-rain-heavy-fill",
    10:"cloud-lightning-rain-fill", 11:"cloud-rain-heavy-fill", 12:"cloud-lightning-rain-fill",
    13:"cloud-drizzle-fill", 14:"cloud-lightning-rain-fill", 15:"cloud-drizzle-fill",
    16:"cloud-drizzle-fill", 17:"cloud-lightning-rain-fill", 18:"cloud-drizzle-fill",
    19:"cloud-lightning-rain-fill", 20:"cloud-drizzle-fill", 21:"cloud-lightning-rain-fill",
    22:"cloud-lightning-rain-fill", 23:"cloud-drizzle-fill", 24:"cloud-fog2-fill",
    25:"cloud-rain-heavy-fill", 26:"cloud-rain-heavy-fill", 27:"cloud-lightning-rain-fill",
    28:"cloud-lightning-rain-fill", 29:"cloud-rain-heavy-fill", 30:"cloud-fog2-fill",
    31:"cloud-fog2-fill",  32:"cloud-rain-heavy-fill",  33:"cloud-rain-heavy-fill",
    34:"cloud-lightning-rain-fill", 35:"cloud-fog2-fill", 36:"cloud-fog2-fill",
    37:"cloud-drizzle-fill", 38:"cloud-lightning-rain-fill", 39:"cloud-drizzle-fill",
    40:"cloud-lightning-rain-fill", 41:"cloud-drizzle-fill", 42:"cloud-lightning-rain-fill",
}
_ALERT_WX_CODES = {10,12,14,17,19,21,22,25,26,27,28,34,38,40,42}

# 完整台灣鄉鎮市區資料庫：(顯示名, CWA 地名, 縣市, 緯度, 經度)
_TOWNSHIPS = [
    # ── 臺北市 (12) ──
    ("台北市中正區","中正區","臺北市",25.0439,121.5198),
    ("台北市大同區","大同區","臺北市",25.0621,121.5132),
    ("台北市中山區","中山區","臺北市",25.0636,121.5244),
    ("台北市松山區","松山區","臺北市",25.0497,121.5653),
    ("台北市大安區","大安區","臺北市",25.0262,121.5433),
    ("台北市萬華區","萬華區","臺北市",25.0352,121.5003),
    ("台北市信義區","信義區","臺北市",25.0336,121.5644),
    ("台北市士林區","士林區","臺北市",25.0930,121.5252),
    ("台北市北投區","北投區","臺北市",25.1322,121.4990),
    ("台北市內湖區","內湖區","臺北市",25.0632,121.5878),
    ("台北市南港區","南港區","臺北市",25.0539,121.6068),
    ("台北市文山區","文山區","臺北市",24.9993,121.5697),
    # ── 新北市 (29) ──
    ("新北市板橋區","板橋區","新北市",25.0118,121.4648),
    ("新北市三重區","三重區","新北市",25.0627,121.4875),
    ("新北市中和區","中和區","新北市",24.9963,121.4999),
    ("新北市永和區","永和區","新北市",25.0143,121.5183),
    ("新北市新莊區","新莊區","新北市",25.0401,121.4429),
    ("新北市新店區","新店區","新北市",24.9628,121.5412),
    ("新北市樹林區","樹林區","新北市",24.9900,121.4176),
    ("新北市鶯歌區","鶯歌區","新北市",24.9583,121.3450),
    ("新北市三峽區","三峽區","新北市",24.9352,121.3720),
    ("新北市淡水區","淡水區","新北市",25.1679,121.4473),
    ("新北市汐止區","汐止區","新北市",25.0643,121.6558),
    ("新北市瑞芳區","瑞芳區","新北市",25.1090,121.8020),
    ("新北市土城區","土城區","新北市",24.9700,121.4392),
    ("新北市蘆洲區","蘆洲區","新北市",25.0835,121.4690),
    ("新北市五股區","五股區","新北市",25.0821,121.4346),
    ("新北市泰山區","泰山區","新北市",25.0589,121.4289),
    ("新北市林口區","林口區","新北市",25.0801,121.3821),
    ("新北市深坑區","深坑區","新北市",25.0007,121.6143),
    ("新北市石碇區","石碇區","新北市",24.9761,121.6579),
    ("新北市坪林區","坪林區","新北市",24.9307,121.7107),
    ("新北市三芝區","三芝區","新北市",25.2583,121.5018),
    ("新北市石門區","石門區","新北市",25.2920,121.5720),
    ("新北市八里區","八里區","新北市",25.1422,121.4066),
    ("新北市平溪區","平溪區","新北市",25.0171,121.7377),
    ("新北市雙溪區","雙溪區","新北市",25.0271,121.8692),
    ("新北市貢寮區","貢寮區","新北市",25.0162,121.9202),
    ("新北市金山區","金山區","新北市",25.2228,121.6368),
    ("新北市萬里區","萬里區","新北市",25.1830,121.6918),
    ("新北市烏來區","烏來區","新北市",24.8674,121.5503),
    # ── 基隆市 (7) ──
    ("基隆市仁愛區","仁愛區","基隆市",25.1288,121.7417),
    ("基隆市信義區","信義區","基隆市",25.1300,121.7266),
    ("基隆市中正區","中正區","基隆市",25.1143,121.7406),
    ("基隆市中山區","中山區","基隆市",25.1390,121.7365),
    ("基隆市安樂區","安樂區","基隆市",25.1495,121.7118),
    ("基隆市暖暖區","暖暖區","基隆市",25.1049,121.7694),
    ("基隆市七堵區","七堵區","基隆市",25.1060,121.7261),
    # ── 桃園市 (13) ──
    ("桃園市桃園區","桃園區","桃園市",24.9936,121.3010),
    ("桃園市中壢區","中壢區","桃園市",24.9700,121.3108),
    ("桃園市大溪區","大溪區","桃園市",24.8777,121.2882),
    ("桃園市楊梅區","楊梅區","桃園市",24.9143,121.1430),
    ("桃園市蘆竹區","蘆竹區","桃園市",25.0570,121.2960),
    ("桃園市大園區","大園區","桃園市",25.0780,121.2320),
    ("桃園市龜山區","龜山區","桃園市",25.0391,121.3486),
    ("桃園市八德區","八德區","桃園市",24.9537,121.3031),
    ("桃園市龍潭區","龍潭區","桃園市",24.8620,121.2150),
    ("桃園市平鎮區","平鎮區","桃園市",24.9471,121.2203),
    ("桃園市新屋區","新屋區","桃園市",24.9743,121.0848),
    ("桃園市觀音區","觀音區","桃園市",24.9981,121.1441),
    ("桃園市復興區","復興區","桃園市",24.7922,121.3598),
    # ── 新竹市 (3) ──
    ("新竹市東區","東區","新竹市",24.8020,120.9710),
    ("新竹市北區","北區","新竹市",24.8310,120.9642),
    ("新竹市香山區","香山區","新竹市",24.7683,120.9340),
    # ── 新竹縣 (13) ──
    ("新竹縣竹北市","竹北市","新竹縣",24.8232,121.0043),
    ("新竹縣湖口鄉","湖口鄉","新竹縣",24.8993,121.0390),
    ("新竹縣新豐鄉","新豐鄉","新竹縣",24.9341,121.0430),
    ("新竹縣新埔鎮","新埔鎮","新竹縣",24.8395,121.0752),
    ("新竹縣關西鎮","關西鎮","新竹縣",24.7946,121.1766),
    ("新竹縣芎林鄉","芎林鄉","新竹縣",24.7725,121.0607),
    ("新竹縣寶山鄉","寶山鄉","新竹縣",24.7540,120.9889),
    ("新竹縣竹東鎮","竹東鎮","新竹縣",24.7360,121.0888),
    ("新竹縣五峰鄉","五峰鄉","新竹縣",24.6393,121.0052),
    ("新竹縣橫山鄉","橫山鄉","新竹縣",24.7336,121.1093),
    ("新竹縣尖石鄉","尖石鄉","新竹縣",24.6660,121.1918),
    ("新竹縣北埔鄉","北埔鄉","新竹縣",24.6963,121.0546),
    ("新竹縣峨眉鄉","峨眉鄉","新竹縣",24.6726,121.0160),
    # ── 苗栗縣 (18) ──
    ("苗栗縣竹南鎮","竹南鎮","苗栗縣",24.6878,120.8838),
    ("苗栗縣頭份市","頭份市","苗栗縣",24.6833,120.9007),
    ("苗栗縣三灣鄉","三灣鄉","苗栗縣",24.6475,120.8752),
    ("苗栗縣南庄鄉","南庄鄉","苗栗縣",24.5940,121.0048),
    ("苗栗縣頭屋鄉","頭屋鄉","苗栗縣",24.5867,120.8935),
    ("苗栗縣公館鄉","公館鄉","苗栗縣",24.5136,120.8296),
    ("苗栗縣苗栗市","苗栗市","苗栗縣",24.5634,120.8195),
    ("苗栗縣苑裡鎮","苑裡鎮","苗栗縣",24.4289,120.6667),
    ("苗栗縣通霄鎮","通霄鎮","苗栗縣",24.4876,120.6916),
    ("苗栗縣造橋鄉","造橋鄉","苗栗縣",24.5474,120.8713),
    ("苗栗縣後龍鎮","後龍鎮","苗栗縣",24.5962,120.8014),
    ("苗栗縣西湖鄉","西湖鄉","苗栗縣",24.4822,120.7955),
    ("苗栗縣銅鑼鄉","銅鑼鄉","苗栗縣",24.4924,120.7453),
    ("苗栗縣三義鄉","三義鄉","苗栗縣",24.3983,120.7589),
    ("苗栗縣大湖鄉","大湖鄉","苗栗縣",24.4289,120.8566),
    ("苗栗縣獅潭鄉","獅潭鄉","苗栗縣",24.5000,120.9140),
    ("苗栗縣泰安鄉","泰安鄉","苗栗縣",24.3985,121.0151),
    ("苗栗縣卓蘭鎮","卓蘭鎮","苗栗縣",24.3148,120.8220),
    # ── 臺中市 (29) ──
    ("台中市中區","中區","臺中市",24.1458,120.6780),
    ("台中市東區","東區","臺中市",24.1407,120.7008),
    ("台中市南區","南區","臺中市",24.1228,120.6718),
    ("台中市西區","西區","臺中市",24.1485,120.6634),
    ("台中市北區","北區","臺中市",24.1627,120.6747),
    ("台中市北屯區","北屯區","臺中市",24.1743,120.7069),
    ("台中市西屯區","西屯區","臺中市",24.1643,120.6328),
    ("台中市南屯區","南屯區","臺中市",24.1350,120.6441),
    ("台中市太平區","太平區","臺中市",24.1268,120.7270),
    ("台中市大里區","大里區","臺中市",24.1022,120.6778),
    ("台中市霧峰區","霧峰區","臺中市",24.0540,120.6966),
    ("台中市烏日區","烏日區","臺中市",24.1272,120.6847),
    ("台中市豐原區","豐原區","臺中市",24.2376,120.7205),
    ("台中市后里區","后里區","臺中市",24.3097,120.6897),
    ("台中市石岡區","石岡區","臺中市",24.2611,120.7786),
    ("台中市東勢區","東勢區","臺中市",24.2557,120.8198),
    ("台中市和平區","和平區","臺中市",24.3614,121.1700),
    ("台中市新社區","新社區","臺中市",24.2199,120.8096),
    ("台中市潭子區","潭子區","臺中市",24.2090,120.7064),
    ("台中市大雅區","大雅區","臺中市",24.2182,120.6619),
    ("台中市神岡區","神岡區","臺中市",24.2547,120.6673),
    ("台中市大肚區","大肚區","臺中市",24.1508,120.5506),
    ("台中市沙鹿區","沙鹿區","臺中市",24.1959,120.5871),
    ("台中市龍井區","龍井區","臺中市",24.1648,120.5604),
    ("台中市梧棲區","梧棲區","臺中市",24.2488,120.5283),
    ("台中市清水區","清水區","臺中市",24.2710,120.5648),
    ("台中市大甲區","大甲區","臺中市",24.3422,120.6204),
    ("台中市外埔區","外埔區","臺中市",24.3099,120.6289),
    ("台中市大安區","大安區","臺中市",24.3791,120.6050),
    # ── 彰化縣 (26) ──
    ("彰化縣彰化市","彰化市","彰化縣",23.9922,120.5717),
    ("彰化縣芬園鄉","芬園鄉","彰化縣",24.0069,120.6310),
    ("彰化縣花壇鄉","花壇鄉","彰化縣",24.0374,120.5620),
    ("彰化縣秀水鄉","秀水鄉","彰化縣",23.9798,120.4849),
    ("彰化縣鹿港鎮","鹿港鎮","彰化縣",24.0479,120.4365),
    ("彰化縣福興鄉","福興鄉","彰化縣",23.9933,120.4397),
    ("彰化縣線西鄉","線西鄉","彰化縣",24.0725,120.4269),
    ("彰化縣和美鎮","和美鎮","彰化縣",24.0737,120.4895),
    ("彰化縣伸港鄉","伸港鄉","彰化縣",24.1091,120.4445),
    ("彰化縣員林市","員林市","彰化縣",23.9574,120.5703),
    ("彰化縣社頭鄉","社頭鄉","彰化縣",23.9186,120.5722),
    ("彰化縣永靖鄉","永靖鄉","彰化縣",23.9286,120.5312),
    ("彰化縣埔心鄉","埔心鄉","彰化縣",23.9516,120.5329),
    ("彰化縣溪湖鎮","溪湖鎮","彰化縣",23.9562,120.4850),
    ("彰化縣大村鄉","大村鄉","彰化縣",23.9709,120.5398),
    ("彰化縣埔鹽鄉","埔鹽鄉","彰化縣",23.9962,120.5056),
    ("彰化縣田中鎮","田中鎮","彰化縣",23.8670,120.5670),
    ("彰化縣北斗鎮","北斗鎮","彰化縣",23.8742,120.5323),
    ("彰化縣田尾鄉","田尾鄉","彰化縣",23.8946,120.5288),
    ("彰化縣埤頭鄉","埤頭鄉","彰化縣",23.8731,120.4948),
    ("彰化縣溪州鄉","溪州鄉","彰化縣",23.8488,120.5190),
    ("彰化縣竹塘鄉","竹塘鄉","彰化縣",23.8684,120.4592),
    ("彰化縣二林鎮","二林鎮","彰化縣",23.9139,120.3930),
    ("彰化縣大城鄉","大城鄉","彰化縣",23.8669,120.3469),
    ("彰化縣芳苑鄉","芳苑鄉","彰化縣",23.9551,120.3442),
    ("彰化縣二水鄉","二水鄉","彰化縣",23.8196,120.6097),
    # ── 南投縣 (13) ──
    ("南投縣南投市","南投市","南投縣",23.9139,120.6836),
    ("南投縣中寮鄉","中寮鄉","南投縣",23.8389,120.7263),
    ("南投縣草屯鎮","草屯鎮","南投縣",23.9736,120.6788),
    ("南投縣國姓鄉","國姓鄉","南投縣",24.0564,120.8556),
    ("南投縣埔里鎮","埔里鎮","南投縣",23.9637,120.9766),
    ("南投縣仁愛鄉","仁愛鄉","南投縣",24.0475,121.1457),
    ("南投縣名間鄉","名間鄉","南投縣",23.8657,120.6919),
    ("南投縣集集鎮","集集鎮","南投縣",23.8315,120.7970),
    ("南投縣水里鄉","水里鄉","南投縣",23.8135,120.8579),
    ("南投縣魚池鄉","魚池鄉","南投縣",23.9157,120.9274),
    ("南投縣信義鄉","信義鄉","南投縣",23.6946,120.8693),
    ("南投縣竹山鎮","竹山鎮","南投縣",23.7568,120.6660),
    ("南投縣鹿谷鄉","鹿谷鄉","南投縣",23.8166,120.7601),
    # ── 雲林縣 (20) ──
    ("雲林縣斗南鎮","斗南鎮","雲林縣",23.6797,120.4794),
    ("雲林縣大埤鄉","大埤鄉","雲林縣",23.6550,120.4312),
    ("雲林縣虎尾鎮","虎尾鎮","雲林縣",23.7085,120.4408),
    ("雲林縣土庫鎮","土庫鎮","雲林縣",23.6652,120.3933),
    ("雲林縣褒忠鄉","褒忠鄉","雲林縣",23.6941,120.3435),
    ("雲林縣東勢鄉","東勢鄉","雲林縣",23.6879,120.3132),
    ("雲林縣台西鄉","台西鄉","雲林縣",23.7019,120.2092),
    ("雲林縣崙背鄉","崙背鄉","雲林縣",23.7495,120.3316),
    ("雲林縣麥寮鄉","麥寮鄉","雲林縣",23.7697,120.2387),
    ("雲林縣斗六市","斗六市","雲林縣",23.7074,120.5427),
    ("雲林縣林內鄉","林內鄉","雲林縣",23.7584,120.6111),
    ("雲林縣古坑鄉","古坑鄉","雲林縣",23.6380,120.5656),
    ("雲林縣莿桐鄉","莿桐鄉","雲林縣",23.7556,120.5163),
    ("雲林縣西螺鎮","西螺鎮","雲林縣",23.8003,120.4688),
    ("雲林縣二崙鄉","二崙鄉","雲林縣",23.7813,120.4260),
    ("雲林縣北港鎮","北港鎮","雲林縣",23.5686,120.3022),
    ("雲林縣水林鄉","水林鄉","雲林縣",23.5670,120.2560),
    ("雲林縣口湖鄉","口湖鄉","雲林縣",23.6054,120.1906),
    ("雲林縣四湖鄉","四湖鄉","雲林縣",23.6431,120.2377),
    ("雲林縣元長鄉","元長鄉","雲林縣",23.6291,120.3213),
    # ── 嘉義市 (2) ──
    ("嘉義市東區","東區","嘉義市",23.4798,120.4491),
    ("嘉義市西區","西區","嘉義市",23.4844,120.4288),
    # ── 嘉義縣 (18) ──
    ("嘉義縣番路鄉","番路鄉","嘉義縣",23.4956,120.5311),
    ("嘉義縣梅山鄉","梅山鄉","嘉義縣",23.5758,120.5598),
    ("嘉義縣竹崎鄉","竹崎鄉","嘉義縣",23.5189,120.5475),
    ("嘉義縣阿里山鄉","阿里山鄉","嘉義縣",23.5167,120.7200),
    ("嘉義縣中埔鄉","中埔鄉","嘉義縣",23.4133,120.4970),
    ("嘉義縣大埔鄉","大埔鄉","嘉義縣",23.2975,120.5781),
    ("嘉義縣水上鄉","水上鄉","嘉義縣",23.4278,120.4086),
    ("嘉義縣鹿草鄉","鹿草鄉","嘉義縣",23.3884,120.3530),
    ("嘉義縣太保市","太保市","嘉義縣",23.4922,120.3236),
    ("嘉義縣朴子市","朴子市","嘉義縣",23.4650,120.2490),
    ("嘉義縣東石鄉","東石鄉","嘉義縣",23.4552,120.1679),
    ("嘉義縣六腳鄉","六腳鄉","嘉義縣",23.4547,120.2260),
    ("嘉義縣新港鄉","新港鄉","嘉義縣",23.5520,120.3430),
    ("嘉義縣民雄鄉","民雄鄉","嘉義縣",23.5561,120.4281),
    ("嘉義縣大林鎮","大林鎮","嘉義縣",23.5969,120.4706),
    ("嘉義縣溪口鄉","溪口鄉","嘉義縣",23.5826,120.3863),
    ("嘉義縣義竹鄉","義竹鄉","嘉義縣",23.3682,120.2814),
    ("嘉義縣布袋鎮","布袋鎮","嘉義縣",23.3755,120.1689),
    # ── 臺南市 (37) ──
    ("台南市中西區","中西區","臺南市",22.9947,120.1997),
    ("台南市東區","東區","臺南市",23.0046,120.2225),
    ("台南市南區","南區","臺南市",22.9762,120.1978),
    ("台南市北區","北區","臺南市",23.0154,120.2067),
    ("台南市安平區","安平區","臺南市",22.9973,120.1692),
    ("台南市安南區","安南區","臺南市",23.0472,120.1688),
    ("台南市永康區","永康區","臺南市",23.0346,120.2558),
    ("台南市歸仁區","歸仁區","臺南市",22.9524,120.2456),
    ("台南市新化區","新化區","臺南市",23.0381,120.3104),
    ("台南市左鎮區","左鎮區","臺南市",23.0151,120.3706),
    ("台南市玉井區","玉井區","臺南市",23.1212,120.4539),
    ("台南市楠西區","楠西區","臺南市",23.1695,120.5003),
    ("台南市南化區","南化區","臺南市",23.1413,120.4787),
    ("台南市仁德區","仁德區","臺南市",22.9368,120.2418),
    ("台南市關廟區","關廟區","臺南市",22.9073,120.3014),
    ("台南市龍崎區","龍崎區","臺南市",22.9283,120.3679),
    ("台南市官田區","官田區","臺南市",23.0760,120.3145),
    ("台南市麻豆區","麻豆區","臺南市",23.1800,120.2519),
    ("台南市佳里區","佳里區","臺南市",23.1770,120.1795),
    ("台南市西港區","西港區","臺南市",23.1422,120.2219),
    ("台南市七股區","七股區","臺南市",23.1474,120.1048),
    ("台南市將軍區","將軍區","臺南市",23.1986,120.1345),
    ("台南市學甲區","學甲區","臺南市",23.2280,120.1885),
    ("台南市北門區","北門區","臺南市",23.2657,120.1201),
    ("台南市新營區","新營區","臺南市",23.3116,120.3152),
    ("台南市後壁區","後壁區","臺南市",23.3720,120.3454),
    ("台南市白河區","白河區","臺南市",23.3533,120.4189),
    ("台南市東山區","東山區","臺南市",23.2575,120.4487),
    ("台南市六甲區","六甲區","臺南市",23.2184,120.3568),
    ("台南市下營區","下營區","臺南市",23.2367,120.2620),
    ("台南市柳營區","柳營區","臺南市",23.2878,120.3009),
    ("台南市鹽水區","鹽水區","臺南市",23.3093,120.2596),
    ("台南市善化區","善化區","臺南市",23.1368,120.2882),
    ("台南市大內區","大內區","臺南市",23.0951,120.3678),
    ("台南市山上區","山上區","臺南市",23.0669,120.3249),
    ("台南市新市區","新市區","臺南市",23.0696,120.2740),
    ("台南市安定區","安定區","臺南市",23.0896,120.2327),
    # ── 高雄市 (38) ──
    ("高雄市楠梓區","楠梓區","高雄市",22.7372,120.3203),
    ("高雄市左營區","左營區","高雄市",22.6848,120.2956),
    ("高雄市鼓山區","鼓山區","高雄市",22.6620,120.2789),
    ("高雄市三民區","三民區","高雄市",22.6430,120.3100),
    ("高雄市新興區","新興區","高雄市",22.6312,120.3037),
    ("高雄市前金區","前金區","高雄市",22.6322,120.2997),
    ("高雄市鹽埕區","鹽埕區","高雄市",22.6273,120.2849),
    ("高雄市苓雅區","苓雅區","高雄市",22.6208,120.3178),
    ("高雄市前鎮區","前鎮區","高雄市",22.5996,120.3275),
    ("高雄市旗津區","旗津區","高雄市",22.5785,120.2838),
    ("高雄市小港區","小港區","高雄市",22.5701,120.3497),
    ("高雄市鳳山區","鳳山區","高雄市",22.6263,120.3577),
    ("高雄市林園區","林園區","高雄市",22.4990,120.3974),
    ("高雄市大寮區","大寮區","高雄市",22.5893,120.4026),
    ("高雄市大樹區","大樹區","高雄市",22.7109,120.4370),
    ("高雄市大社區","大社區","高雄市",22.7339,120.3502),
    ("高雄市仁武區","仁武區","高雄市",22.6984,120.3474),
    ("高雄市鳥松區","鳥松區","高雄市",22.6431,120.3802),
    ("高雄市岡山區","岡山區","高雄市",22.7965,120.3002),
    ("高雄市橋頭區","橋頭區","高雄市",22.7503,120.3069),
    ("高雄市燕巢區","燕巢區","高雄市",22.7874,120.3754),
    ("高雄市田寮區","田寮區","高雄市",22.8715,120.3813),
    ("高雄市阿蓮區","阿蓮區","高雄市",22.8815,120.3280),
    ("高雄市路竹區","路竹區","高雄市",22.8576,120.2605),
    ("高雄市湖內區","湖內區","高雄市",22.8986,120.2235),
    ("高雄市茄萣區","茄萣區","高雄市",22.8997,120.1911),
    ("高雄市永安區","永安區","高雄市",22.8340,120.2310),
    ("高雄市彌陀區","彌陀區","高雄市",22.7882,120.2475),
    ("高雄市梓官區","梓官區","高雄市",22.7555,120.2616),
    ("高雄市旗山區","旗山區","高雄市",22.8882,120.4818),
    ("高雄市美濃區","美濃區","高雄市",22.8961,120.5434),
    ("高雄市六龜區","六龜區","高雄市",23.0007,120.6261),
    ("高雄市甲仙區","甲仙區","高雄市",23.0845,120.5887),
    ("高雄市杉林區","杉林區","高雄市",23.0521,120.5404),
    ("高雄市內門區","內門區","高雄市",22.9650,120.4716),
    ("高雄市茂林區","茂林區","高雄市",22.9076,120.6617),
    ("高雄市桃源區","桃源區","高雄市",23.1666,120.7369),
    ("高雄市那瑪夏區","那瑪夏區","高雄市",23.2358,120.6700),
    # ── 屏東縣 (33) ──
    ("屏東縣屏東市","屏東市","屏東縣",22.6669,120.4905),
    ("屏東縣三地門鄉","三地門鄉","屏東縣",22.7490,120.6357),
    ("屏東縣霧台鄉","霧台鄉","屏東縣",22.7064,120.6975),
    ("屏東縣瑪家鄉","瑪家鄉","屏東縣",22.7117,120.6097),
    ("屏東縣九如鄉","九如鄉","屏東縣",22.7329,120.5127),
    ("屏東縣里港鄉","里港鄉","屏東縣",22.7808,120.5039),
    ("屏東縣高樹鄉","高樹鄉","屏東縣",22.8275,120.5780),
    ("屏東縣鹽埔鄉","鹽埔鄉","屏東縣",22.7599,120.5428),
    ("屏東縣長治鄉","長治鄉","屏東縣",22.6892,120.5248),
    ("屏東縣麟洛鄉","麟洛鄉","屏東縣",22.6707,120.5420),
    ("屏東縣竹田鄉","竹田鄉","屏東縣",22.5984,120.5380),
    ("屏東縣內埔鄉","內埔鄉","屏東縣",22.6124,120.5701),
    ("屏東縣萬丹鄉","萬丹鄉","屏東縣",22.5843,120.4800),
    ("屏東縣潮州鎮","潮州鎮","屏東縣",22.5485,120.5462),
    ("屏東縣泰武鄉","泰武鄉","屏東縣",22.5947,120.6448),
    ("屏東縣來義鄉","來義鄉","屏東縣",22.5125,120.6340),
    ("屏東縣萬巒鄉","萬巒鄉","屏東縣",22.6004,120.5998),
    ("屏東縣崁頂鄉","崁頂鄉","屏東縣",22.5421,120.4909),
    ("屏東縣新埤鄉","新埤鄉","屏東縣",22.5368,120.5756),
    ("屏東縣南州鄉","南州鄉","屏東縣",22.4858,120.5128),
    ("屏東縣林邊鄉","林邊鄉","屏東縣",22.4390,120.5152),
    ("屏東縣東港鎮","東港鎮","屏東縣",22.4678,120.4610),
    ("屏東縣琉球鄉","琉球鄉","屏東縣",22.3434,120.3777),
    ("屏東縣佳冬鄉","佳冬鄉","屏東縣",22.4178,120.5463),
    ("屏東縣新園鄉","新園鄉","屏東縣",22.5350,120.4317),
    ("屏東縣枋寮鄉","枋寮鄉","屏東縣",22.3739,120.5878),
    ("屏東縣枋山鄉","枋山鄉","屏東縣",22.2699,120.6360),
    ("屏東縣春日鄉","春日鄉","屏東縣",22.4071,120.6576),
    ("屏東縣獅子鄉","獅子鄉","屏東縣",22.3430,120.6817),
    ("屏東縣車城鄉","車城鄉","屏東縣",22.0824,120.7158),
    ("屏東縣牡丹鄉","牡丹鄉","屏東縣",22.1559,120.7556),
    ("屏東縣恆春鎮","恆春鎮","屏東縣",22.0025,120.7430),
    ("屏東縣滿州鄉","滿州鄉","屏東縣",22.0565,120.8382),
    # ── 宜蘭縣 (12) ──
    ("宜蘭縣宜蘭市","宜蘭市","宜蘭縣",24.7567,121.7544),
    ("宜蘭縣頭城鎮","頭城鎮","宜蘭縣",24.8656,121.8214),
    ("宜蘭縣礁溪鄉","礁溪鄉","宜蘭縣",24.8226,121.7712),
    ("宜蘭縣壯圍鄉","壯圍鄉","宜蘭縣",24.7690,121.8248),
    ("宜蘭縣員山鄉","員山鄉","宜蘭縣",24.7436,121.6779),
    ("宜蘭縣羅東鎮","羅東鎮","宜蘭縣",24.6775,121.7676),
    ("宜蘭縣三星鄉","三星鄉","宜蘭縣",24.6587,121.6559),
    ("宜蘭縣大同鄉","大同鄉","宜蘭縣",24.5872,121.5645),
    ("宜蘭縣五結鄉","五結鄉","宜蘭縣",24.6658,121.7955),
    ("宜蘭縣冬山鄉","冬山鄉","宜蘭縣",24.6531,121.8004),
    ("宜蘭縣蘇澳鎮","蘇澳鎮","宜蘭縣",24.5989,121.8478),
    ("宜蘭縣南澳鄉","南澳鄉","宜蘭縣",24.4551,121.8010),
    # ── 花蓮縣 (13) ──
    ("花蓮縣花蓮市","花蓮市","花蓮縣",23.9919,121.6013),
    ("花蓮縣新城鄉","新城鄉","花蓮縣",24.1268,121.6395),
    ("花蓮縣秀林鄉","秀林鄉","花蓮縣",24.1541,121.5694),
    ("花蓮縣吉安鄉","吉安鄉","花蓮縣",23.9700,121.5726),
    ("花蓮縣壽豐鄉","壽豐鄉","花蓮縣",23.8562,121.5234),
    ("花蓮縣鳳林鎮","鳳林鎮","花蓮縣",23.7460,121.4752),
    ("花蓮縣光復鄉","光復鄉","花蓮縣",23.6594,121.4370),
    ("花蓮縣豐濱鄉","豐濱鄉","花蓮縣",23.6060,121.5267),
    ("花蓮縣瑞穗鄉","瑞穗鄉","花蓮縣",23.4977,121.4149),
    ("花蓮縣萬榮鄉","萬榮鄉","花蓮縣",23.6481,121.3805),
    ("花蓮縣玉里鎮","玉里鎮","花蓮縣",23.3362,121.3023),
    ("花蓮縣卓溪鄉","卓溪鄉","花蓮縣",23.3831,121.2494),
    ("花蓮縣富里鄉","富里鄉","花蓮縣",23.1955,121.2563),
    # ── 臺東縣 (16) ──
    ("台東縣台東市","臺東市","臺東縣",22.7583,121.1444),
    ("台東縣綠島鄉","綠島鄉","臺東縣",22.6707,121.4974),
    ("台東縣蘭嶼鄉","蘭嶼鄉","臺東縣",22.0416,121.5500),
    ("台東縣延平鄉","延平鄉","臺東縣",22.9173,121.0710),
    ("台東縣卑南鄉","卑南鄉","臺東縣",22.7195,121.0572),
    ("台東縣鹿野鄉","鹿野鄉","臺東縣",22.9134,121.1634),
    ("台東縣關山鎮","關山鎮","臺東縣",23.0530,121.1669),
    ("台東縣海端鄉","海端鄉","臺東縣",23.1310,121.0413),
    ("台東縣池上鄉","池上鄉","臺東縣",23.1133,121.2247),
    ("台東縣東河鄉","東河鄉","臺東縣",22.9175,121.3047),
    ("台東縣成功鎮","成功鎮","臺東縣",23.0993,121.3702),
    ("台東縣長濱鄉","長濱鄉","臺東縣",23.3305,121.4437),
    ("台東縣太麻里鄉","太麻里鄉","臺東縣",22.6155,121.0360),
    ("台東縣金峰鄉","金峰鄉","臺東縣",22.5694,120.9615),
    ("台東縣大武鄉","大武鄉","臺東縣",22.3470,120.9029),
    ("台東縣達仁鄉","達仁鄉","臺東縣",22.4225,120.8822),
    # ── 澎湖縣 (6) ──
    ("澎湖縣馬公市","馬公市","澎湖縣",23.5708,119.5691),
    ("澎湖縣西嶼鄉","西嶼鄉","澎湖縣",23.6022,119.4940),
    ("澎湖縣望安鄉","望安鄉","澎湖縣",23.3706,119.5023),
    ("澎湖縣七美鄉","七美鄉","澎湖縣",23.2083,119.4347),
    ("澎湖縣白沙鄉","白沙鄉","澎湖縣",23.6715,119.6115),
    ("澎湖縣湖西鄉","湖西鄉","澎湖縣",23.5744,119.6464),
    # ── 金門縣 (6) ──
    ("金門縣金城鎮","金城鎮","金門縣",24.4361,118.3169),
    ("金門縣金湖鎮","金湖鎮","金門縣",24.4534,118.3986),
    ("金門縣金沙鎮","金沙鎮","金門縣",24.4955,118.4393),
    ("金門縣金寧鄉","金寧鄉","金門縣",24.4695,118.3049),
    ("金門縣烈嶼鄉","烈嶼鄉","金門縣",24.4258,118.2343),
    ("金門縣烏坵鄉","烏坵鄉","金門縣",25.0059,119.4649),
    # ── 連江縣 (4) ──
    ("連江縣南竿鄉","南竿鄉","連江縣",26.1583,119.9383),
    ("連江縣北竿鄉","北竿鄉","連江縣",26.2267,120.0033),
    ("連江縣莒光鄉","莒光鄉","連江縣",25.9831,119.9258),
    ("連江縣東引鄉","東引鄉","連江縣",26.3714,120.4949),
]

# 前端可選的預設站點
_PRESET_LOCATIONS = [
    {"label":"桃園國際機場",  "name":"大園區",  "county":"桃園市","lat":25.0780,"lon":121.2320},
    {"label":"台北松山機場",  "name":"松山區",  "county":"臺北市","lat":25.0632,"lon":121.5504},
    {"label":"高雄國際機場",  "name":"小港區",  "county":"高雄市","lat":22.5701,"lon":120.3497},
    {"label":"高鐵南港站",    "name":"南港區",  "county":"臺北市","lat":25.0539,"lon":121.6068},
    {"label":"高鐵台北站",    "name":"中正區",  "county":"臺北市","lat":25.0478,"lon":121.5171},
    {"label":"高鐵板橋站",    "name":"板橋區",  "county":"新北市","lat":25.0118,"lon":121.4648},
    {"label":"高鐵桃園站",    "name":"中壢區",  "county":"桃園市","lat":24.9700,"lon":121.3108},
    {"label":"高鐵新竹站",    "name":"竹北市",  "county":"新竹縣","lat":24.8232,"lon":121.0043},
    {"label":"高鐵苗栗站",    "name":"後龍鎮",  "county":"苗栗縣","lat":24.5962,"lon":120.8014},
    {"label":"高鐵台中站",    "name":"烏日區",  "county":"臺中市","lat":24.1272,"lon":120.6847},
    {"label":"高鐵彰化站",    "name":"彰化市",  "county":"彰化縣","lat":23.9922,"lon":120.5717},
    {"label":"高鐵雲林站",    "name":"虎尾鎮",  "county":"雲林縣","lat":23.7085,"lon":120.4408},
    {"label":"高鐵嘉義站",    "name":"太保市",  "county":"嘉義縣","lat":23.4922,"lon":120.3236},
    {"label":"高鐵台南站",    "name":"歸仁區",  "county":"臺南市","lat":22.9524,"lon":120.2456},
    {"label":"高鐵左營站",    "name":"左營區",  "county":"高雄市","lat":22.6848,"lon":120.2956},
]

def _haversine(la1, lo1, la2, lo2):
    R = 6371.0
    d = lambda a, b: math.radians(b - a)
    dlat, dlon = d(la1, la2), d(lo1, lo2)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(la1))*math.cos(math.radians(la2))*math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))

def _nearest_township(lat, lon):
    return min(_TOWNSHIPS, key=lambda t: _haversine(lat, lon, t[3], t[4]))

def _wx_icon(code):
    try:
        return _WX_ICON.get(int(code), "thermometer-half")
    except Exception:
        return "thermometer-half"

def _get_el(elements, name):
    """從 WeatherElement 列表取出指定名稱的 Time slots。"""
    for el in elements:
        if (el.get("ElementName") or el.get("elementName") or "") == name:
            return el.get("Time") or el.get("time") or []
    return []

def _ev_get(slot, *keys):
    """從 ElementValue[0] 取出第一個有值的 key。"""
    ev = slot.get("ElementValue") or slot.get("elementValue") or []
    if ev:
        for k in keys:
            v = ev[0].get(k)
            if v is not None:
                return str(v).strip()
    return ""

def _slot_start(slot):
    return slot.get("StartTime") or slot.get("startTime") or slot.get("DataTime") or slot.get("dataTime") or ""

def _fetch_cwa(township_info):
    """回傳解析好的天氣 dict；任何錯誤都不拋出。"""
    display, api_name, county, lat, lon = township_info
    key = api_name
    with _WEATHER_CACHE_LOCK:
        entry = _WEATHER_CACHE.get(key)
        if entry and time.time() - entry[0] < _WEATHER_CACHE_TTL:
            return entry[1]

    api_key  = os.environ.get("CWA_API_KEY", "")
    endpoint = _COUNTY_ENDPOINT.get(county, "F-D0047-089")
    result   = {
        "location": api_name, "display": display, "county": county,
        "lat": lat, "lon": lon,
        "current": {}, "forecast": [], "hourly": [], "alerts": [], "has_alert": False,
        "error": None,
    }

    if not api_key:
        result["error"] = "尚未設定 CWA_API_KEY，請至 CWA 開放資料平臺申請後填入環境變數"
        with _WEATHER_CACHE_LOCK:
            _WEATHER_CACHE[key] = (time.time(), result)
        return result

    # ── 取得鄉鎮預報 ──
    try:
        r = _requests.get(
            f"{_CWA_BASE}/{endpoint}",
            params={"Authorization": api_key},
            timeout=12,
        )
        if not r.ok:
            raise ValueError(f"CWA 回傳 HTTP {r.status_code}：{r.text[:80]}")
        raw = r.json()
        records = raw.get("records", {})
        # 找出 location 列表（兩種可能的 key）
        locs_list = (
            records.get("locations") or records.get("Locations") or
            records.get("Location")  or []
        )
        if isinstance(locs_list, dict):
            locs_list = [locs_list]
        location_item = None
        for locs in locs_list:
            inner = locs.get("location") or locs.get("Location") or []
            for loc in inner:
                if (loc.get("locationName") or loc.get("LocationName") or "") == api_name:
                    location_item = loc
                    break
            if location_item:
                break

        if location_item:
            els = location_item.get("WeatherElement") or location_item.get("weatherElement") or []

            wx_slots   = _get_el(els, "天氣現象")
            t_hi_slots = _get_el(els, "最高溫度")
            t_lo_slots = _get_el(els, "最低溫度")
            t_av_slots = _get_el(els, "平均溫度")
            at_slots   = _get_el(els, "最高體感溫度")
            pop_slots  = _get_el(els, "12小時降雨機率")
            ws_slots   = _get_el(els, "風速")
            rh_slots   = _get_el(els, "平均相對濕度")
            desc_slots = _get_el(els, "天氣預報綜合描述")

            wx_code_s = _ev_get(wx_slots[0],  "WeatherCode")    if wx_slots   else ""
            wx_text   = _ev_get(wx_slots[0],  "Weather")        if wx_slots   else "—"
            wx_code   = int(wx_code_s) if wx_code_s else 0
            temp      = (_ev_get(t_av_slots[0], "Temperature")  if t_av_slots else "") or \
                        (_ev_get(t_hi_slots[0], "MaxTemperature") if t_hi_slots else "") or "—"
            feels     = _ev_get(at_slots[0],  "MaxApparentTemperature") if at_slots  else "—"
            pop       = _ev_get(pop_slots[0], "ProbabilityOfPrecipitation") if pop_slots else "—"
            wind      = _ev_get(ws_slots[0],  "WindSpeed")                         if ws_slots   else "—"
            rh        = _ev_get(rh_slots[0],  "RelativeHumidity", "RH", "Value") if rh_slots   else "—"
            desc      = _ev_get(desc_slots[0],"WeatherDescription")               if desc_slots else ""
            updated   = _slot_start(wx_slots[0]) if wx_slots else ""

            result["current"] = {
                "wx":       wx_text,
                "wx_code":  wx_code,
                "icon":    _wx_icon(wx_code),
                "temp":     temp,
                "feels":    feels,
                "pop12h":   pop,
                "wind":     wind,
                "humidity": rh,
                "desc":     desc[:130] if desc else "",
                "updated":  updated[:19].replace("T", " ") if updated else "",
                "alert":    wx_code in _ALERT_WX_CODES,
            }

            # ── 7 天預報（只取今天起往後） ──
            today_str = _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%d")
            days_seen: list[str] = []
            forecast_map: dict   = {}
            for sl in wx_slots:
                day = _slot_start(sl)[:10]
                if not day or day in forecast_map or day < today_str:
                    continue
                wc = _ev_get(sl, "WeatherCode")
                forecast_map[day] = {
                    "date":    day,
                    "wx":      _ev_get(sl, "Weather"),
                    "wx_code": int(wc) if wc else 0,
                    "icon":   _wx_icon(wc),
                    "pop": "", "hi": "—", "lo": "—",
                }
                days_seen.append(day)
                if len(days_seen) >= 7:
                    break

            for sl in pop_slots:
                day = _slot_start(sl)[:10]
                if day in forecast_map and not forecast_map[day]["pop"]:
                    forecast_map[day]["pop"] = _ev_get(sl, "ProbabilityOfPrecipitation")

            for sl in t_hi_slots:
                day = _slot_start(sl)[:10]
                if day not in forecast_map:
                    continue
                v = _ev_get(sl, "MaxTemperature")
                if not v:
                    continue
                cur = forecast_map[day]["hi"]
                try:
                    if cur == "—" or float(v) > float(cur):
                        forecast_map[day]["hi"] = v
                except Exception:
                    forecast_map[day]["hi"] = v

            for sl in t_lo_slots:
                day = _slot_start(sl)[:10]
                if day not in forecast_map:
                    continue
                v = _ev_get(sl, "MinTemperature")
                if not v:
                    continue
                cur = forecast_map[day]["lo"]
                try:
                    if cur == "—" or float(v) < float(cur):
                        forecast_map[day]["lo"] = v
                except Exception:
                    forecast_map[day]["lo"] = v

            result["forecast"] = [forecast_map[d] for d in days_seen]

    except Exception as e:
        result["error"] = f"預報取得失敗：{str(e)[:120]}"

    # ── 逐時預報（odd endpoint，每 1 小時溫度 + 最近 3h 天氣狀況）──
    try:
        ep_num = int(endpoint[-3:]) - 2
        odd_ep = f"F-D0047-{ep_num:03d}"
        ro = _requests.get(
            f"{_CWA_BASE}/{odd_ep}",
            params={"Authorization": api_key},
            timeout=12,
        )
        if ro.ok:
            raw_o = ro.json()
            rec_o = raw_o.get("records", {})
            ll_o  = (rec_o.get("locations") or rec_o.get("Locations") or
                     rec_o.get("Location") or [])
            if isinstance(ll_o, dict):
                ll_o = [ll_o]
            loc_o = None
            for lc in ll_o:
                inner = lc.get("location") or lc.get("Location") or []
                for lci in inner:
                    if (lci.get("locationName") or lci.get("LocationName") or "") == api_name:
                        loc_o = lci
                        break
                if loc_o:
                    break
            if loc_o:
                els_o   = loc_o.get("WeatherElement") or loc_o.get("weatherElement") or []
                h_wx    = _get_el(els_o, "天氣現象")
                h_t     = _get_el(els_o, "溫度")
                h_pop   = _get_el(els_o, "3小時降雨機率")
                # 3h 間距的天氣狀況 / 降雨機率：用排序後向前找最近鍵
                wx_map  = {_slot_start(s): _ev_get(s, "WeatherCode") for s in h_wx}
                pop_map = {_slot_start(s): _ev_get(s, "ProbabilityOfPrecipitation") for s in h_pop}
                sorted_wx  = sorted(wx_map.keys())
                sorted_pop = sorted(pop_map.keys())

                def _best_le(keys, ts16):
                    res = None
                    for k in keys:
                        if k[:16] <= ts16:
                            res = k
                        else:
                            break
                    return res

                now_ts = _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%dT%H")
                hourly = []
                # 以 1 小時解析度的溫度 slots 為基準迭代
                for sl in h_t:
                    ts = _slot_start(sl)
                    if not ts or ts[:13] < now_ts:
                        continue
                    temp = _ev_get(sl, "Temperature")
                    if not temp:
                        continue
                    ts16 = ts[:16]
                    wc_key  = _best_le(sorted_wx,  ts16)
                    pop_key = _best_le(sorted_pop, ts16)
                    wc  = wx_map.get(wc_key,  "") if wc_key  else ""
                    pop = pop_map.get(pop_key, "") if pop_key else ""
                    hourly.append({
                        "time":    ts16,
                        "icon":    _wx_icon(wc),
                        "wx_code": int(wc) if wc else 0,
                        "temp":    temp,
                        "pop":     pop,
                    })
                    if len(hourly) >= 24:
                        break
                result["hourly"] = hourly
    except Exception:
        pass

    # ── 取得特報 ──
    try:
        r2 = _requests.get(
            f"{_CWA_BASE}/W-C0033-001",
            params={"Authorization": api_key, "locationName": county},
            timeout=10,
        )
        if not r2.ok:
            raise ValueError(f"HTTP {r2.status_code}")
        raw2  = r2.json()
        locs2 = raw2.get("records", {}).get("location") or []
        alerts = []
        for loc2 in locs2:
            hazards = loc2.get("hazardConditions", {}).get("hazards") or []
            if isinstance(hazards, dict):
                hazards = [hazards]
            for h in hazards:
                info = h.get("info", {})
                phen = info.get("phenomena", "")
                sig  = info.get("significance", "")
                if phen:
                    alerts.append(f"{phen}{sig}".strip())
        result["alerts"]    = alerts
        result["has_alert"] = len(alerts) > 0
    except Exception:
        pass  # 特報取得失敗不影響主要資料

    with _WEATHER_CACHE_LOCK:
        _WEATHER_CACHE[key] = (time.time(), result)
    return result


@app.route("/weather")
def weather_page():
    districts = [
        {"l": t[0], "n": t[1], "c": t[2], "lat": t[3], "lon": t[4]}
        for t in _TOWNSHIPS
    ]
    return render_template("weather.html", districts=districts)

# ──────────────────────────────────────────────
#  METAR（RCTP 桃園機場）
# ──────────────────────────────────────────────
_METAR_CACHE: dict = {"data": None, "expires_at": 0.0}
_METAR_LOCK  = threading.Lock()

def _parse_metar(raw: str) -> dict:
    out: dict = {}
    try:
        m = _re.search(r'\b\d{2}(\d{2})(\d{2})Z\b', raw)
        if m: out["time_utc"] = f"{m.group(1)}:{m.group(2)}Z"

        m = _re.search(r'\b(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)\b', raw)
        if m:
            spd_raw = int(m.group(2)); unit = m.group(4)
            spd_ms = round(spd_raw * 0.51444) if unit == "KT" else spd_raw
            gust_ms = None
            if m.group(3):
                gust_ms = round(int(m.group(3)) * 0.51444) if unit == "KT" else int(m.group(3))
            out["wind_dir"] = m.group(1) if m.group(1) == "VRB" else int(m.group(1))
            out["wind_kt"]  = spd_raw
            out["wind_ms"]  = spd_ms
            if gust_ms: out["gust_ms"] = gust_ms

        m = _re.search(r'\b(\d{4})\b', raw)
        if m:
            v = int(m.group(1))
            out["vis_m"]   = v
            out["vis_str"] = ">10km" if v >= 9999 else f"{v}m"

        m = _re.search(r'\b(M?)(\d{2})/(M?)(\d{2})\b', raw)
        if m:
            out["temp"] = int(m.group(2)) * (-1 if m.group(1) else 1)
            out["dew"]  = int(m.group(4)) * (-1 if m.group(3) else 1)

        m = _re.search(r'\bQ(\d{4})\b', raw)
        if m: out["qnh"] = int(m.group(1))

        sky = _re.findall(r'\b(FEW|SCT|BKN|OVC|SKC|CLR|CAVOK)(\d{3})?\b', raw)
        if sky: out["sky"] = " ".join(s[0] + s[1] for s in sky)

        wx = _re.findall(r'(?<!\w)([+-]|VC)?'
                         r'(DZ|RA|SN|SG|GR|GS|PL|UP|BR|FG|FU|VA|DU|SA|HZ|TS|SH|FZ)'
                         r'[A-Z]*', raw)
        if wx: out["wx"] = " ".join("".join(w) for w in wx)

        if "NOSIG" in raw: out["trend"] = "NOSIG"
    except Exception:
        pass
    return out

@app.route("/api/metar")
def api_metar():
    with _METAR_LOCK:
        if _METAR_CACHE["data"] and time.time() < _METAR_CACHE["expires_at"]:
            return jsonify(_METAR_CACHE["data"])
    try:
        r = _requests.get(
            "https://aviationweather.gov/api/data/metar",
            params={"ids": "RCTP", "format": "raw", "taf": "false"},
            timeout=8,
        )
        r.raise_for_status()
        raw    = r.text.strip().splitlines()[-1].strip()
        result = {"raw": raw, "ok": True, **_parse_metar(raw)}
        with _METAR_LOCK:
            _METAR_CACHE["data"]       = result
            _METAR_CACHE["expires_at"] = time.time() + 1800
        return jsonify(result)
    except Exception:
        with _METAR_LOCK:
            if _METAR_CACHE["data"]:
                return jsonify({**_METAR_CACHE["data"], "stale": True})
        return jsonify({"ok": False, "error": "METAR 取得失敗"})

@app.route("/api/weather")
def api_weather():
    try:
        lat = float(request.args.get("lat", ""))
        lon = float(request.args.get("lon", ""))
    except (TypeError, ValueError):
        return jsonify({"error": "需要 lat 與 lon 參數"}), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify({"error": "座標超出範圍"}), 400

    # 允許直接以 name+county 精確查詢（前端手動選站點時使用）
    name   = request.args.get("name", "").strip()
    county = request.args.get("county", "").strip()
    if name and county:
        township = next(
            (t for t in _TOWNSHIPS if t[1] == name and t[2] == county),
            None
        )
        if not township:
            township = (name, name, county, lat, lon)
    else:
        township = _nearest_township(lat, lon)

    data = _fetch_cwa(township)
    return jsonify(data)


# ══════════════════════════════════════════════
#  KV 儲存（各功能共用）
# ══════════════════════════════════════════════

# ── KV storage layer (Upstash Redis REST API) ──
# 支援 Vercel KV (KV_REST_API_*) 與 Upstash 直連 (UPSTASH_REDIS_REST_*) 兩種格式
# 若未設定則使用 in-memory fallback（重啟後資料消失，但不會 crash）
_KV_URL   = (
    os.environ.get("KV_REST_API_URL") or
    os.environ.get("UPSTASH_REDIS_REST_URL") or ""
).rstrip("/")
_KV_TOKEN = (
    os.environ.get("KV_REST_API_TOKEN") or
    os.environ.get("UPSTASH_REDIS_REST_TOKEN") or ""
)
_kv_mem: dict = {}  # in-memory fallback


def _kv_get(key: str):
    if not (_KV_URL and _KV_TOKEN):
        return _kv_mem.get(key)
    try:
        r = _requests.get(
            f"{_KV_URL}/get/{key}",
            headers={"Authorization": f"Bearer {_KV_TOKEN}"},
            timeout=5,
        )
        val = r.json().get("result")
        return _json.loads(val) if val else None
    except Exception:
        return _kv_mem.get(key)


def _kv_set(key: str, value) -> None:
    serialized = _json.dumps(value, ensure_ascii=False)
    if not (_KV_URL and _KV_TOKEN):
        _kv_mem[key] = value
        return
    try:
        _requests.post(
            _KV_URL,
            headers={"Authorization": f"Bearer {_KV_TOKEN}", "Content-Type": "application/json"},
            json=["SET", key, serialized],
            timeout=5,
        )
    except Exception:
        _kv_mem[key] = value  # fallback on network error


def _safe_err(e) -> str:
    """例外訊息會帶完整請求網址（Gemini 金鑰在 query string），回給前端前先遮掉。"""
    return _re.sub(r"key=[^&\s'\")]+", "key=***", str(e))


def _tw_hms() -> str:
    """畫面顯示的更新時間一律用台灣時間（Vercel 主機是 UTC）。"""
    return _dt.now(_tz(_td(hours=8))).strftime("%H:%M:%S")


def _valid_sync_id(sid: str) -> bool:
    return bool(sid) and len(sid) <= 64 and bool(_re.match(r'^[a-zA-Z0-9_\-]+$', sid))


# ──────────────────────────────────────────────
#  主頁卡片排序
# ──────────────────────────────────────────────
_DEFAULT_CARD_ORDER = ["asiaairlines", "tias", "thsr", "mrt", "schedule", "amenities", "visa", "codes", "share", "weather", "memo", "sop"]
_VALID_CARD_IDS     = set(_DEFAULT_CARD_ORDER)


@app.route("/api/card-order", methods=["GET"])
def card_order_get():
    saved = _kv_get("home:card_order")
    if isinstance(saved, list):
        order = [x for x in saved if x in _VALID_CARD_IDS]
        missing = [x for x in _DEFAULT_CARD_ORDER if x not in order]
        return jsonify({"order": order + missing})
    return jsonify({"order": _DEFAULT_CARD_ORDER})


@app.route("/api/card-order", methods=["POST"])
def card_order_set():
    data  = request.get_json(silent=True) or {}
    order = data.get("order", [])
    if not isinstance(order, list):
        return jsonify({"error": "invalid"}), 400
    order = [x for x in order if x in _VALID_CARD_IDS]
    _kv_set("home:card_order", order)
    return jsonify({"ok": True})


# ──────────────────────────────────────────────
#  備忘錄
# ──────────────────────────────────────────────
_MEMO_KEY = "memo:main"

@app.route("/sop")
def sop_page():
    return render_template("sop.html")

@app.route("/memo")
def memo_page():
    return render_template("memo.html")

@app.route("/api/memo", methods=["GET"])
def memo_get():
    data = _kv_get(_MEMO_KEY)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("todos", [])
    data.setdefault("likes", [])
    data.setdefault("dates", [])
    data.setdefault("money", [])
    return jsonify(data)

@app.route("/api/memo", methods=["POST"])
def memo_save():
    body = request.get_json(silent=True) or {}
    data = {
        "todos": body.get("todos", []) if isinstance(body.get("todos"), list) else [],
        "likes": body.get("likes", []) if isinstance(body.get("likes"), list) else [],
        "dates": body.get("dates", []) if isinstance(body.get("dates"), list) else [],
    }
    # 金錢紀錄：舊版頁面（快取）存檔時不帶 money，沿用雲端既有資料，避免被清空
    if isinstance(body.get("money"), list):
        data["money"] = body["money"]
    else:
        old = _kv_get(_MEMO_KEY)
        data["money"] = old.get("money", []) if isinstance(old, dict) and isinstance(old.get("money"), list) else []
    _kv_set(_MEMO_KEY, data)
    return jsonify({"ok": True})


# ══════════════════════════════════════════════
#  高鐵優惠監控（早鳥 / 大學生）
#  cron-job.org 每分鐘打 /api/thsr/tick?key=... 查一輪，
#  某班次優惠「沒有 → 有」時推 Telegram
# ══════════════════════════════════════════════
_THSR_BASE      = "https://www.thsrc.com.tw"
_THSR_TIMETABLE = f"{_THSR_BASE}/ArticleContent/a3b630bb-1066-4352-a1ef-58c7b4e8ef7c"
_THSR_HEADERS   = {
    "User-Agent":       "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128 Safari/537.36",
    "Referer":          _THSR_TIMETABLE,
    "Origin":           _THSR_BASE,
    "X-Requested-With": "XMLHttpRequest",
}
_THSR_STATIONS = {
    "南港": "NanGang", "台北": "TaiPei",   "板橋": "BanQiao", "桃園": "TaoYuan",
    "新竹": "XinZhu",  "苗栗": "MiaoLi",   "台中": "TaiZhong", "彰化": "ZhangHua",
    "雲林": "YunLin",  "嘉義": "JiaYi",    "台南": "TaiNan",  "左營": "ZuoYing",
}
_THSR_DISCOUNTS = {
    "early":   {"name": "早鳥",   "id": "e1b4c4d9-98d7-4c8c-9834-e1d2528750f1"},
    "student": {"name": "大學生", "id": "68d9fc7b-7330-44c2-962a-74bc47d2ee8a"},
}
_THSR_MAX_TASKS   = 5
_THSR_FAIL_ALERT  = 10     # 連續失敗幾輪才推故障通知
_THSR_TASKS_KEY   = "thsr:tasks"
_THSR_SEEN_KEY    = "thsr:seen"
_THSR_HEALTH_KEY  = "thsr:health"
_THSR_AVAIL_KEY   = "thsr:avail"    # 最近一輪實際查到的班次（顯示用）
_TW = _tz(_td(hours=8))


def _thsr_task_end(task: dict) -> _dt:
    """時段內最後一班的發車時間（台灣時間），過了就算任務結束。"""
    y, m, d = (int(x) for x in task["date"].split("-"))
    hh, mm = (int(x) for x in task["time_to"].split(":"))
    return _dt(y, m, d, hh, mm, tzinfo=_TW)


class _ThsrMaintenance(RuntimeError):
    """高鐵官網維護中：查詢 API 會回 HTTP 200 的維護網頁，而不是 JSON。"""


def _thsr_search(origin: str, dest: str, date: str, time_from: str, disc_id: str) -> list:
    """呼叫高鐵時刻表查詢，回傳原始 TrainItem 清單；失敗直接 raise。"""
    r = _requests.post(
        f"{_THSR_BASE}/TimeTable/Search",
        headers=_THSR_HEADERS,
        data={
            "SearchType":        "S",
            "Lang":              "TW",
            "StartStation":      _THSR_STATIONS[origin],
            "EndStation":        _THSR_STATIONS[dest],
            "OutWardSearchDate": date.replace("-", "/"),
            "OutWardSearchTime": time_from,
            "ReturnSearchDate":  "",
            "ReturnSearchTime":  "",
            "DiscountType":      disc_id,
        },
        timeout=12,
    )
    try:
        body = r.json()
    except ValueError:
        # 直接比對位元組：維護頁約 2MB 且沒標編碼，用 r.text 會花時間猜編碼
        if "維護作業".encode() in r.content:
            raise _ThsrMaintenance("高鐵官網維護中，恢復後自動繼續") from None
        raise RuntimeError(f"高鐵回傳的不是班次資料（HTTP {r.status_code}）") from None
    if not body.get("success"):
        raise RuntimeError(f"THSR success=false HTTP {r.status_code}")
    return body["data"]["DepartureTable"]["TrainItem"] or []


def _thsr_query(task: dict, disc_key: str) -> list:
    """查某筆任務某種優惠目前有哪些班次；失敗直接 raise。"""
    picked = task.get("trains") or []
    items = _thsr_search(task["origin"], task["dest"], task["date"],
                         "00:00" if picked else task["time_from"],
                         _THSR_DISCOUNTS[disc_key]["id"])
    trains = []
    for t in items:
        dep, arr = t.get("DepartureTime", ""), t.get("DestinationTime", "")
        # 有指定車次時只看車次，發車時段不適用
        if not picked and not (task["time_from"] <= dep <= task["time_to"]):
            continue
        if task.get("arrive_by") and arr > task["arrive_by"]:
            continue
        if task.get("trains") and t.get("TrainNumber") not in task["trains"]:
            continue
        value = next((x.get("Value", "") for x in t.get("Discount") or []
                      if x.get("Id") == _THSR_DISCOUNTS[disc_key]["id"]), "")
        trains.append({"no": t.get("TrainNumber", "?"), "dep": dep, "arr": arr,
                       "value": value, "free": t.get("NonReservedCar", "")})
    return trains


def _thsr_booking_url(task: dict, disc_key: str) -> str:
    """官網時刻表查詢頁，已帶入站點 / 日期 / 時間 / 優惠；加密失敗就回未帶條件的時刻表。"""
    plain = (
        f"?startStation={_THSR_STATIONS[task['origin']]}"
        f"&endStation={_THSR_STATIONS[task['dest']]}"
        f"&typesofticket=tot-1"
        f"&outWardDate={task['date'].replace('-', '/')}"
        f"&outWardTime={task['time_from']}"
        f"&returnDate=&returnTime="
        f"&offer={_THSR_DISCOUNTS[disc_key]['id']}"
    )
    try:
        r = _requests.post(f"{_THSR_BASE}/TimeTable/Encrypt", headers=_THSR_HEADERS,
                           data={"plainText": plain}, timeout=8)
        cipher = r.json().get("cipherText", "")
        if cipher:
            return f"{_THSR_TIMETABLE}?search={_urlparse.quote(cipher, safe='+/=')}"
    except Exception as e:
        app.logger.warning(f"thsr encrypt: {e}")
    return _THSR_TIMETABLE


_thsr_tg_error = ""   # 最近一次 Telegram 送出失敗的原因，tick 會寫進 health 給頁面看


def _thsr_tg(text: str, html: bool = False, buttons: list | None = None) -> int | bool:
    """buttons：按鈕列的清單，每列是 [(文字, 網址或 "cb:動作:任務id"), ...]
    成功回傳 Telegram 的 message_id（之後同步按鈕用），失敗回傳 False。"""
    global _thsr_tg_error
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat  = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat):
        _thsr_tg_error = "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 未設定"
    else:
        try:
            r = _requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                               json={"chat_id": chat, "text": text[:4000],
                                     "disable_web_page_preview": True,
                                     **({"parse_mode": "HTML"} if html else {}),
                                     **({"reply_markup": _thsr_keyboard(buttons)}
                                        if buttons else {})},
                               timeout=8)
            if r.ok:
                _thsr_tg_error = ""
                try:
                    return r.json()["result"]["message_id"]
                except Exception:
                    return True
            _thsr_tg_error = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:
            _thsr_tg_error = f"{type(e).__name__}: {str(e).replace(token, '***')[:200]}"
    app.logger.warning(f"thsr tg: {_thsr_tg_error}")
    return False


def _thsr_tasks() -> list:
    tasks = _kv_get(_THSR_TASKS_KEY)
    return tasks if isinstance(tasks, list) else []


def _thsr_pct(value: str) -> int:
    """折數字串轉成百分比好比大小："9折"→90、"65折起"→65、"88折"→88；看不懂就當 100。"""
    m = _re.match(r"(\d+)", value or "")
    if not m:
        return 100
    n = int(m.group(1))
    return n * 10 if n < 10 else n


def _thsr_notice(task: dict, disc_key: str, fresh: list) -> str:
    """Telegram 通知（HTML）：第一行就是優惠種類、班數、最低折數，鎖定畫面一眼看懂。"""
    esc = lambda x: str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    name  = _THSR_DISCOUNTS[disc_key]["name"]
    best  = min(fresh, key=lambda tr: _thsr_pct(tr["value"]))
    y, m, dd = (int(x) for x in task["date"].split("-"))
    week  = "一二三四五六日"[_dt(y, m, dd).weekday()]

    head  = f"<b>高鐵{name}｜{len(fresh)} 班，最低 {esc(best['value'])}</b>"
    route = (f"{task['leg']}｜" if task.get("leg") else "") + \
        f"{esc(task['origin'])} → {esc(task['dest'])}｜{m}/{dd}（{week}）"
    cond  = []
    if task.get("trains"):
        cond.append(f"指定車次 {'、'.join(task['trains'])}")
    else:
        cond.append(f"{task['time_from']}–{task['time_to']} 發車")
    if task.get("arrive_by"):
        cond.append(f"{task['arrive_by']} 前抵達")

    rows = [f"<b>{esc(tr['no'])}</b>　{tr['dep']} → {tr['arr']}　<b>{esc(tr['value'])}</b>"
            for tr in sorted(fresh, key=lambda tr: tr["dep"])[:10]]
    if len(fresh) > 10:
        rows.append(f"…另有 {len(fresh) - 10} 班")

    return f"{head}\n{route}\n{'｜'.join(cond)}\n\n" + "\n".join(rows)


@app.route("/thsr")
def thsr_page():
    return render_template("thsr.html", stations=list(_THSR_STATIONS.keys()))


@app.route("/api/thsr/trains")
def thsr_trains():
    """某天某區間的全部班次，並標出目前有早鳥 / 大學生優惠的班次（給表單選車次用）。"""
    origin, dest = request.args.get("origin"), request.args.get("dest")
    date = request.args.get("date", "")
    if origin not in _THSR_STATIONS or dest not in _THSR_STATIONS or origin == dest:
        return jsonify({"error": "請選擇不同的起訖站"}), 400
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return jsonify({"error": "日期格式錯誤"}), 400
    ids = {"all": ""} | {k: v["id"] for k, v in _THSR_DISCOUNTS.items()}
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            got = dict(zip(ids, pool.map(lambda i: _thsr_search(origin, dest, date, "00:00", i),
                                         ids.values())))
    except Exception as e:
        app.logger.warning(f"thsr trains: {e}")
        return jsonify({"error": "高鐵時刻表暫時查不到，請稍後再試"}), 502
    # 每種優惠：車次 → 折數（例如 "88折"、"65折起"）
    value = {
        k: {t.get("TrainNumber"): next((x.get("Value", "") for x in t.get("Discount") or []
                                        if x.get("Id") == v["id"]), "")
            for t in got[k]}
        for k, v in _THSR_DISCOUNTS.items()
    }
    trains = [{"no": t.get("TrainNumber", ""), "dep": t.get("DepartureTime", ""),
               "arr": t.get("DestinationTime", ""),
               "discounts": {k: value[k][t.get("TrainNumber")]
                             for k in _THSR_DISCOUNTS if t.get("TrainNumber") in value[k]}}
              for t in got["all"]]
    trains.sort(key=lambda t: t["dep"])
    return jsonify({"trains": trains})


@app.route("/api/thsr/tasks", methods=["GET"])
def thsr_list():
    now  = _dt.now(_TW)
    avail = _kv_get(_THSR_AVAIL_KEY) or {}
    out   = []
    for t in _thsr_tasks():
        t = dict(t)
        t["ended"] = now > _thsr_task_end(t)
        t["current"] = avail.get(t["id"], {})
        out.append(t)
    return jsonify({"tasks": out, "health": _kv_get(_THSR_HEALTH_KEY) or {},
                    "max": _THSR_MAX_TASKS})


def _thsr_make_task(b: dict, discounts: list, leg: str = "") -> tuple[dict | None, str]:
    """驗證一段行程的欄位並組成任務；回傳 (任務, "") 或 (None, 錯誤訊息)。"""
    origin, dest = b.get("origin"), b.get("dest")
    date = str(b.get("date", ""))
    time_from, time_to = str(b.get("time_from", "")), str(b.get("time_to", ""))
    arrive_by = str(b.get("arrive_by") or "")
    # 指定車次：可用空白、逗號、頓號分隔；補零成 4 碼（高鐵 API 的車次都是 4 碼）
    raw_trains = _re.split(r"[\s,，、]+", str(b.get("trains") or "").strip())
    trains = sorted({x.zfill(4) for x in raw_trains if x})
    who = f"{leg}：" if leg else ""

    if origin not in _THSR_STATIONS or dest not in _THSR_STATIONS:
        return None, f"{who}請選擇起訖站"
    if origin == dest:
        return None, f"{who}出發站與到達站不能相同"
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return None, f"{who}日期格式錯誤"
    hhmm = r"([01]\d|2[0-3]):[0-5]\d"
    if not (_re.fullmatch(hhmm, time_from) and _re.fullmatch(hhmm, time_to)):
        return None, f"{who}時間格式錯誤"
    if time_from > time_to:
        return None, f"{who}開始時間不能晚於結束時間"
    if trains:
        time_from, time_to = "00:00", "23:59"
    if any(not _re.fullmatch(r"\d{4}", x) for x in trains):
        return None, f"{who}車次只能填數字，例如 0809"
    if arrive_by and not _re.fullmatch(hhmm, arrive_by):
        return None, f"{who}最晚抵達時間格式錯誤"

    task = {"id": secrets.token_hex(4), "origin": origin, "dest": dest, "date": date,
            "time_from": time_from, "time_to": time_to, "arrive_by": arrive_by,
            "trains": trains, "leg": leg,
            "discounts": discounts, "paused": False,
            "created": _dt.now(_TW).isoformat(timespec="seconds")}
    if _dt.now(_TW) > _thsr_task_end(task):
        return None, f"{who}這個時段已經過了"
    return task, ""


@app.route("/api/thsr/tasks", methods=["POST"])
def thsr_add():
    """新增一筆任務；body 帶 "return": {...} 時一次建立去程＋回程兩筆（回程起訖站自動對調）。"""
    b = request.get_json(silent=True) or {}
    discounts = [d for d in (b.get("discounts") or []) if d in _THSR_DISCOUNTS]
    if not discounts:
        return jsonify({"error": "至少勾選一種優惠"}), 400

    back = b.get("return")
    task, err = _thsr_make_task(b, discounts, "去程" if back else "")
    if err:
        return jsonify({"error": err}), 400
    new = [task]
    if back:
        back = {**back, "origin": b.get("dest"), "dest": b.get("origin")}
        if str(back.get("date", "")) < task["date"]:
            return jsonify({"error": "回程日期不能早於去程"}), 400
        ret, err = _thsr_make_task(back, discounts, "回程")
        if err:
            return jsonify({"error": err}), 400
        new.append(ret)

    tasks = _thsr_tasks()
    if len(tasks) + len(new) > _THSR_MAX_TASKS:
        left = _THSR_MAX_TASKS - len(tasks)
        return jsonify({"error": f"最多 {_THSR_MAX_TASKS} 筆任務，目前只剩 {left} 筆額度"
                                 + ("，去回程需要 2 筆" if back else "") + "，請先刪除舊的"}), 400
    tasks += new
    _kv_set(_THSR_TASKS_KEY, tasks)
    return jsonify({"ok": True, "task": task, "tasks": new})


def _thsr_change(task_id: str, action: str) -> bool:
    """action = pause / resume / delete；找不到任務回 False。網頁和 Telegram 按鈕共用。"""
    tasks = _thsr_tasks()
    if not any(t["id"] == task_id for t in tasks):
        return False
    if action == "delete":
        tasks = [t for t in tasks if t["id"] != task_id]
    else:
        for t in tasks:
            if t["id"] == task_id:
                t["paused"] = action == "pause"
    # 刪除或暫停都清掉通知紀錄：恢復時會重新推一次目前有的班次
    for key in (_THSR_SEEN_KEY, _THSR_AVAIL_KEY):
        data = _kv_get(key) or {}
        if data.pop(task_id, None) is not None:
            _kv_set(key, data)
    _kv_set(_THSR_TASKS_KEY, tasks)
    _thsr_sync_buttons(task_id, action)
    return True


_THSR_MSGS_KEY = "thsr:msgs"   # 任務 id → 最近的通知 [{"id": message_id, "links": [[文字, 網址], ...]}]


def _thsr_remember_msg(task_id: str, message_id: int, links: list) -> None:
    msgs = _kv_get(_THSR_MSGS_KEY) or {}
    lst = msgs.get(task_id, []) + [{"id": message_id, "links": [list(x) for x in links]}]
    msgs[task_id] = lst[-10:]   # 每個任務只同步最近 10 則
    _kv_set(_THSR_MSGS_KEY, msgs)


def _thsr_sync_buttons(task_id: str, action: str, skip_id: int | None = None) -> None:
    """把這個任務所有通知的操作按鈕改成目前狀態（網頁或 Telegram 改都會呼叫）。"""
    msgs = _kv_get(_THSR_MSGS_KEY) or {}
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    for m in msgs.get(task_id, []):
        if m["id"] == skip_id or not chat:
            continue
        links = [tuple(x) for x in m["links"]]
        tail = [("已刪除", "cb:noop:")] if action == "delete" else \
            _thsr_task_buttons(task_id, paused=action == "pause")
        _thsr_tg_api("editMessageReplyMarkup", {"chat_id": chat, "message_id": m["id"],
                                                "reply_markup": _thsr_keyboard([links, tail])})
    if action == "delete" and msgs.pop(task_id, None) is not None:
        _kv_set(_THSR_MSGS_KEY, msgs)


@app.route("/api/thsr/tasks/<task_id>", methods=["PUT"])
def thsr_update(task_id):
    """編輯任務條件：保留 id、去程/回程標記、暫停狀態；通知紀錄清空，照新條件重新判斷。"""
    b = request.get_json(silent=True) or {}
    discounts = [d for d in (b.get("discounts") or []) if d in _THSR_DISCOUNTS]
    if not discounts:
        return jsonify({"error": "至少勾選一種優惠"}), 400
    tasks = _thsr_tasks()
    old = next((t for t in tasks if t["id"] == task_id), None)
    if not old:
        return jsonify({"error": "找不到任務，可能已經被刪除"}), 404
    task, err = _thsr_make_task(b, discounts, old.get("leg", ""))
    if err:
        return jsonify({"error": err}), 400
    task.update({"id": task_id, "paused": old.get("paused", False),
                 "created": old.get("created", task["created"])})
    tasks = [task if t["id"] == task_id else t for t in tasks]
    for key in (_THSR_SEEN_KEY, _THSR_AVAIL_KEY):
        data = _kv_get(key) or {}
        if data.pop(task_id, None) is not None:
            _kv_set(key, data)
    _kv_set(_THSR_TASKS_KEY, tasks)
    return jsonify({"ok": True, "task": task})


@app.route("/api/thsr/tasks/<task_id>", methods=["PATCH", "DELETE"])
def thsr_edit(task_id):
    if request.method == "DELETE":
        action = "delete"
    else:
        action = "pause" if (request.get_json(silent=True) or {}).get("paused") else "resume"
    if not _thsr_change(task_id, action):
        return jsonify({"error": "找不到任務"}), 404
    return jsonify({"ok": True})


# ── Telegram 按鈕 ──
# 連結按鈕：(文字, 網址)；操作按鈕：(文字, "cb:動作:任務id")，按下後 Telegram 打 /api/thsr/tg-webhook
def _thsr_keyboard(rows: list) -> dict:
    return {"inline_keyboard": [
        [{"text": t, "callback_data": v[3:]} if v.startswith("cb:") else {"text": t, "url": v}
         for t, v in row]
        for row in rows]}


def _thsr_task_buttons(task_id: str, paused: bool = False) -> list:
    return [("繼續這個任務" if paused else "暫停這個任務",
             f"cb:{'resume' if paused else 'pause'}:{task_id}"),
            ("刪除這個任務", f"cb:delete:{task_id}")]


def _thsr_webhook_secret() -> str:
    """給 Telegram 的 secret_token，由 THSR_TICK_KEY 推出來，不用另外設環境變數。"""
    key = os.environ.get("THSR_TICK_KEY", "")
    return hmac.new(key.encode(), b"thsr-tg-webhook", hashlib.sha256).hexdigest() if key else ""


def _thsr_tg_api(method: str, payload: dict) -> dict:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    try:
        return _requests.post(f"https://api.telegram.org/bot{token}/{method}",
                              json=payload, timeout=8).json()
    except Exception as e:
        return {"ok": False, "description": f"{type(e).__name__}: {str(e).replace(token, '***')[:150]}"}


# ── tglc 開關：在 Telegram 開關 tglc 的網頁入口 ──
# 網站帳號沒有主機權限，只能把 on/off/status 交給主機的 tglc.socket（見 deploy/oracle/tglc-gate.sh）
_TGLC_SOCK = "/run/tglc.sock"


def _tglc(act: str) -> "bool | None":
    """執行 on/off/status，回傳目前是否開啟；連不上或失敗回 None。"""
    import socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(8)
            c.connect(_TGLC_SOCK)
            c.sendall(act.encode() + b"\n")
            out = c.makefile(encoding="utf-8").readline().strip()
        return {"on": True, "off": False}.get(out)
    except OSError as e:
        app.logger.error(f"_tglc {act}: {type(e).__name__}")
        return None


def _tglc_message(state: "bool | None") -> dict:
    if state is None:
        return {"text": "tglc 開關\n讀不到目前狀態，請再試一次",
                "reply_markup": _thsr_keyboard([[("重新讀取", "cb:tglc:status")]])}
    return {"text": f"tglc 開關\n目前：{'已開啟' if state else '已關閉'}",
            "reply_markup": _thsr_keyboard([[("關閉", "cb:tglc:off") if state else ("開啟", "cb:tglc:on")]])}


@app.route("/api/thsr/tg-webhook", methods=["POST"])
def thsr_tg_webhook():
    secret = _thsr_webhook_secret()
    got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(got, secret):
        return jsonify({"error": "unauthorized"}), 401
    update = request.get_json(silent=True) or {}
    text_msg = update.get("message") or {}
    if text_msg:
        chat_id = str((text_msg.get("chat") or {}).get("id", ""))
        words = (text_msg.get("text") or "").strip().lower().replace(" ", "")
        if chat_id == os.environ.get("TELEGRAM_CHAT_ID", "").strip() and words in ("/tglc", "tglc", "tglc開關"):
            _thsr_tg_api("sendMessage", {"chat_id": chat_id, **_tglc_message(_tglc("status"))})
        return jsonify({"ok": True})
    cq = update.get("callback_query") or {}
    msg = cq.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    # 只接受自己聊天室按的按鈕
    if not cq or chat_id != os.environ.get("TELEGRAM_CHAT_ID", "").strip():
        return jsonify({"ok": True})

    action, _, task_id = (cq.get("data") or "").partition(":")
    if action == "tglc":
        state = _tglc(task_id) if task_id in ("on", "off", "status") else None
        note = "操作失敗，請再試一次" if state is None else "tglc 已開啟" if state else "tglc 已關閉"
        _thsr_tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": note})
        _thsr_tg_api("editMessageText", {"chat_id": chat_id, "message_id": msg.get("message_id"), **_tglc_message(state)})
        return jsonify({"ok": True})
    if action == "noop":
        _thsr_tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "這個任務已刪除"})
        return jsonify({"ok": True})
    link_row = ((msg.get("reply_markup") or {}).get("inline_keyboard") or [[]])[0]
    links = [(b["text"], b["url"]) for b in link_row if b.get("url")]

    if action not in ("pause", "resume", "delete") or not _thsr_change(task_id, action):
        note, rows = "這個任務已經不存在了", [links] if links else []
    elif action == "delete":
        note, rows = "已刪除任務", [links, [("已刪除", "cb:noop:")]]
    else:
        note = "已暫停，不會再通知" if action == "pause" else "已繼續監控"
        rows = [links, _thsr_task_buttons(task_id, paused=action == "pause")]
    rows = [r for r in rows if r]

    _thsr_tg_api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": note})
    _thsr_tg_api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg.get("message_id"),
                                            "reply_markup": _thsr_keyboard(rows)})
    return jsonify({"ok": True})


@app.route("/api/thsr/tg-setup")
def thsr_tg_setup():
    """把 Telegram 的按鈕回呼指到本站。若 bot 已經指到別的網址，不覆蓋（加 force=1 才覆蓋）。"""
    secret = os.environ.get("THSR_TICK_KEY", "")
    if not secret or not hmac.compare_digest(request.args.get("key", ""), secret):
        return jsonify({"error": "unauthorized"}), 401
    url = request.host_url.rstrip("/").replace("http://", "https://") + "/api/thsr/tg-webhook"
    before = (_thsr_tg_api("getWebhookInfo", {}).get("result") or {}).get("url", "")
    if before and before != url and request.args.get("force") != "1":
        return jsonify({"ok": False, "reason": "bot 已經設定了別的 webhook，未覆蓋", "current": before})
    r = _thsr_tg_api("setWebhook", {"url": url, "secret_token": _thsr_webhook_secret(),
                                    "allowed_updates": ["callback_query", "message"]})
    # 只在自己的聊天室顯示指令選單
    _thsr_tg_api("setMyCommands", {"commands": [{"command": "tglc", "description": "tglc 開關"}],
                                   "scope": {"type": "chat", "chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip()}})
    return jsonify({"ok": r.get("ok", False), "before": before, "now": url,
                    "detail": r.get("description")})


@app.route("/api/thsr/tg-test")
def thsr_tg_test():
    """送一則測試訊息，回報實際用的是哪個 bot、送到哪個聊天室（排查收不到通知用）。"""
    secret = os.environ.get("THSR_TICK_KEY", "")
    if not secret or not hmac.compare_digest(request.args.get("key", ""), secret):
        return jsonify({"error": "unauthorized"}), 401
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat  = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    out = {"chat_id_set": bool(chat), "token_set": bool(token)}
    try:
        me = _requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=8).json()
        out["bot"] = (me.get("result") or {}).get("username") or me.get("description")
        r = _requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                           json={"chat_id": chat, "text": "高鐵優惠監控：測試訊息"},
                           timeout=8).json()
        out["sent"] = r.get("ok", False)
        c = (r.get("result") or {}).get("chat") or {}
        out["chat"] = {k: c.get(k) for k in ("type", "title", "username", "first_name")} if c else r.get("description")
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e).replace(token, '***')[:200]}"
    return jsonify(out)


@app.route("/api/thsr/tick")
def thsr_tick():
    secret = os.environ.get("THSR_TICK_KEY", "")
    if not secret or not hmac.compare_digest(request.args.get("key", ""), secret):
        return jsonify({"error": "unauthorized"}), 401

    global _thsr_tg_error
    _thsr_tg_error = ""
    now    = _dt.now(_TW)
    tasks  = [t for t in _thsr_tasks() if not t.get("paused") and now <= _thsr_task_end(t)]
    seen   = _kv_get(_THSR_SEEN_KEY) or {}
    health = _kv_get(_THSR_HEALTH_KEY) or {}
    jobs   = [(t, d) for t in tasks for d in t["discounts"]]

    results, errors, maint = {}, [], False
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = {pool.submit(_thsr_query, t, d): (t, d) for t, d in jobs}
        for f in as_completed(futs):
            t, d = futs[f]
            try:
                results[(t["id"], d)] = f.result()
            except _ThsrMaintenance as e:
                maint = True
                errors.append(str(e))
            except Exception as e:
                errors.append(f"{t['origin']}→{t['dest']} {_THSR_DISCOUNTS[d]['name']}: {str(e)[:120]}")

    avail = _kv_get(_THSR_AVAIL_KEY) or {}
    sent = 0
    for (tid, d), trains in results.items():
        avail.setdefault(tid, {})[d] = [tr["no"] for tr in trains]
        t = next(x for x in tasks if x["id"] == tid)
        prev = set(seen.get(tid, {}).get(d, []))
        fresh = [tr for tr in trains if tr["no"] not in prev]
        seen.setdefault(tid, {})[d] = [tr["no"] for tr in trains]
        if not fresh:
            continue
        msg = _thsr_notice(t, d, fresh)
        buttons = [[("打開高鐵時刻表", _thsr_booking_url(t, d)),
                    ("打開任務頁", request.host_url.rstrip("/").replace("http://", "https://") + "/thsr")],
                   _thsr_task_buttons(t["id"])]
        mid = _thsr_tg(msg, html=True, buttons=buttons)
        if mid:
            sent += 1
            if mid is not True:
                _thsr_remember_msg(tid, mid, buttons[0])
        else:
            # 沒送出去就不要記成已通知，下一輪再試
            seen[tid][d] = [n for n in seen[tid][d] if n in prev]

    # 清掉已刪除任務的殘留紀錄
    live_ids = {t["id"] for t in _thsr_tasks()}
    seen  = {k: v for k, v in seen.items()  if k in live_ids}
    avail = {k: v for k, v in avail.items() if k in live_ids}
    _kv_set(_THSR_SEEN_KEY, seen)
    _kv_set(_THSR_AVAIL_KEY, avail)

    stamp = now.isoformat(timespec="seconds")
    health["last_tick"] = stamp
    if _thsr_tg_error:
        health["tg_error"] = _thsr_tg_error
    elif sent:
        health.pop("tg_error", None)
    if jobs and len(errors) == len(jobs):
        kind = "maintenance" if maint else "error"
        # 維護與故障分開計數，維護結束後若變成真的故障，仍會另外通知
        same = health.get("fail_kind", kind) == kind
        health["fail_kind"]  = kind
        health["fail_count"] = health.get("fail_count", 0) + 1 if same else 1
        health["last_error"] = errors[0]
        alerted = health.get("alerted") and health.get("alert_kind", kind) == kind
        if health["fail_count"] >= _THSR_FAIL_ALERT and not alerted:
            text = ("高鐵官網維護中，暫時查不到優惠\n恢復後會自動繼續監控，並再通知你" if maint else
                    f"高鐵刷票故障：已連續 {health['fail_count']} 輪查詢失敗\n{errors[0]}")
            if _thsr_tg(text):
                health.update({"alerted": True, "alert_kind": kind})
    else:
        if jobs:
            health["last_ok"] = stamp
        if health.get("alerted"):
            _thsr_tg("高鐵刷票已恢復正常")
        health.update({"fail_count": 0, "alerted": False})
        health.pop("fail_kind", None)
        health.pop("alert_kind", None)
        if errors:
            health["last_error"] = errors[0]
    _kv_set(_THSR_HEALTH_KEY, health)

    return jsonify({"ok": True, "tasks": len(tasks), "queries": len(jobs),
                    "errors": errors, "sent": sent, "tg_error": _thsr_tg_error})


# ──────────────────────────────────────────────
#  亞洲航空航班資訊（讀取共用 Notion OIC 看板，僅檢視權限）
# ──────────────────────────────────────────────
_ASIAAIR_NOTION_DOMAIN = "ripe-echidna-ddd.notion.site"
_ASIAAIR_PAGE_ID       = "bf93e323-3397-4fef-979e-0db8c214088e"
_ASIAAIR_COLLECTION_ID = "0c9a2cfd-a0aa-4072-b34d-c434df70ecc3"
_ASIAAIR_VIEW_ID       = "e70f3f14-5af7-450e-ae79-803dd4f63b14"
_ASIAAIR_CODES         = {"FD", "AK", "Z2", "D7"}  # 亞洲航空集團機隊代碼
_ASIAAIR_TTL           = 60  # 秒，避免太頻繁打 Notion 非官方 API
_ASIAAIR_QUERY_LIMIT   = 50000  # 只影響回傳的 ID 數量；內容另外補抓
_ASIAAIR_FILL_CHUNK    = 250
_ASIAAIR_FILL_SECONDS  = 20     # 補抓時間上限，留給 Vercel 60 秒內的其他步驟
_ASIAAIR_QUERY_TIMEOUT = 30     # Notion 查詢偶爾要 12 秒以上，10 秒會直接失敗

_ASIAAIR_FIELD_MAP = {
    "flight": "flight", "ACFT REG": "acft_reg", "GATE": "gate", "DATE": "date",
    "STA": "sta", "STD": "std", "ETA": "eta", "CGO": "cgo", "SPCL": "spcl",
    "GSE": "gse", "ALS": "als", "RMK": "rmk", "Status": "status",
}

_asiaair_cache    = {}  # date_str -> {"data": [...], "expires_at": float}
_asiaair_lock     = threading.Lock()
_asiaair_space_id = {"value": None, "expires_at": 0.0}


def _asiaair_today() -> str:
    return _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%d")


def _asiaair_get_space_id() -> "str | None":
    now = time.time()
    if _asiaair_space_id["value"] and now < _asiaair_space_id["expires_at"]:
        return _asiaair_space_id["value"]
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/getPublicPageData",
            json={
                "type": "block-space", "name": "page", "blockId": _ASIAAIR_PAGE_ID,
                "spaceDomain": _ASIAAIR_NOTION_DOMAIN.split(".")[0],
            },
            timeout=8,
        )
        r.raise_for_status()
        space_id = r.json().get("spaceId")
        if space_id:
            _asiaair_space_id["value"] = space_id
            _asiaair_space_id["expires_at"] = now + 3600
        return space_id
    except Exception as e:
        app.logger.error(f"_asiaair_get_space_id: {e}")
        return _asiaair_space_id["value"]


def _asiaair_plain_text(prop_value) -> str:
    """把 Notion 屬性值（spans 陣列）轉成純文字；日期屬性另外拆出 start_date。"""
    if not prop_value:
        return ""
    parts = []
    for span in prop_value:
        if not span:
            continue
        text = span[0]
        if text == "‣" and len(span) > 1:
            for ann in span[1]:
                if isinstance(ann, list) and ann and ann[0] == "d" and len(ann) > 1:
                    parts.append(ann[1].get("start_date", ""))
        else:
            parts.append(str(text))
    return "".join(parts)


_asiaair_schema_cache = {"value": None, "expires_at": 0.0}


def _asiaair_get_schema() -> dict:
    """欄位 ID → 名稱的對照表（如 e_ay -> DATE）。獨立用小請求拿，
    不能跟抓大量資料的請求共用——Notion 在 limit 拉很大時常常不會把
    schema 一起回傳，混在一起拿會導致欄位名稱全部對不到、資料整批消失。"""
    now = time.time()
    if _asiaair_schema_cache["value"] and now < _asiaair_schema_cache["expires_at"]:
        return _asiaair_schema_cache["value"]

    space_id = _asiaair_get_space_id()
    if not space_id:
        return _asiaair_schema_cache["value"] or {}
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/queryCollection",
            headers={"x-notion-space-id": space_id},
            json={
                "collectionId":     _ASIAAIR_COLLECTION_ID,
                "collectionViewId": _ASIAAIR_VIEW_ID,
                "query":  {"filter": {"operator": "and", "filters": []}, "sort": []},
                "loader": {
                    "type":         "reducer",
                    "reducers":     {"collection_group_results": {"type": "results", "limit": 1}},
                    "userTimeZone": "Asia/Taipei",
                    "searchQuery":  "",
                },
            },
            timeout=_ASIAAIR_QUERY_TIMEOUT,
        )
        r.raise_for_status()
        collections = r.json().get("recordMap", {}).get("collection", {})
    except Exception as e:
        app.logger.error(f"_asiaair_get_schema: {e}")
        return _asiaair_schema_cache["value"] or {}

    schema = {}
    for c in collections.values():
        schema = c.get("value", {}).get("value", {}).get("schema", {})
        if schema:
            break
    if not schema:
        return _asiaair_schema_cache["value"] or {}

    id_to_name = {pid: pdef.get("name", pid) for pid, pdef in schema.items()}
    _asiaair_schema_cache["value"]       = id_to_name
    _asiaair_schema_cache["expires_at"]  = now + 3600
    return id_to_name


def _asiaair_block_value(block: dict) -> dict:
    value = block.get("value", {})
    return value.get("value") or value


def _asiaair_fetch_blocks(space_id: str, block_ids: list) -> dict:
    r = _requests.post(
        f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/syncRecordValuesMain",
        headers={"x-notion-space-id": space_id},
        json={"requests": [{"pointer": {"table": "block", "id": bid, "spaceId": space_id}, "version": -1} for bid in block_ids]},
        timeout=20,
    )
    r.raise_for_status()
    return r.json().get("recordMap", {}).get("block", {})


def _asiaair_schema_from_payload(payload: dict) -> dict:
    for c in (payload.get("recordMap", {}).get("collection") or {}).values():
        schema = _asiaair_block_value(c).get("schema") or {}
        if schema:
            return {pid: pdef.get("name", pid) for pid, pdef in schema.items()}
    return {}


def _asiaair_fetch_raw(date_str: str):
    space_id = _asiaair_get_space_id()
    if not space_id:
        return None
    # Notion 公開 API 有時一個請求要 12 秒以上，schema 跟主查詢同時發，不要排隊等
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=1)
    schema_future = pool.submit(_asiaair_get_schema)
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/queryCollection",
            headers={"x-notion-space-id": space_id},
            json={
                "collectionId":     _ASIAAIR_COLLECTION_ID,
                "collectionViewId": _ASIAAIR_VIEW_ID,
                "query":  {"filter": {"operator": "and", "filters": []}, "sort": []},
                "loader": {
                    "type":         "reducer",
                    # 公開唯讀存取下，Notion 會忽略自訂 sort/filter，一律回傳固定順序的資料，
                    # 所以這裡直接拉到伺服器允許的上限，篩選與排序都改在 Python 這邊做。
                    "reducers":     {"collection_group_results": {"type": "results", "limit": _ASIAAIR_QUERY_LIMIT}},
                    "userTimeZone": "Asia/Taipei",
                    "searchQuery":  "",
                },
            },
            timeout=_ASIAAIR_QUERY_TIMEOUT,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as e:
        app.logger.error(f"_asiaair_fetch_raw: {e}")
        pool.shutdown(wait=False)
        return None

    # 主查詢有附 schema 就直接用；limit 很大時 Notion 常常不附，才等另外那個小請求
    id_to_name = _asiaair_schema_from_payload(payload)
    if id_to_name:
        _asiaair_schema_cache["value"]      = id_to_name
        _asiaair_schema_cache["expires_at"] = time.time() + 3600
    else:
        try:
            id_to_name = schema_future.result(timeout=_ASIAAIR_QUERY_TIMEOUT)
        except Exception as e:
            app.logger.error(f"_asiaair_fetch_raw schema: {e}")
            id_to_name = {}
    pool.shutdown(wait=False)
    # 拿不到欄位對照時所有列都對不到 DATE，會變成「今天沒有航班」，要當成失敗回報
    if not id_to_name:
        return None

    record_map = payload.get("recordMap", {})
    blocks      = record_map.get("block", {})

    block_ids = (
        payload.get("result", {})
        .get("reducerResults", {})
        .get("collection_group_results", {})
        .get("blockIds", [])
    )

    def to_row(bid, entry):
        if not entry or entry.get("type") != "page":
            return None
        row = {"notion_id": bid, "has_detail": bool(entry.get("content")),
               "edited": entry.get("last_edited_time") or 0}
        for pid, val in entry.get("properties", {}).items():
            name = "flight" if pid == "title" else id_to_name.get(pid, pid)
            row[name] = _asiaair_plain_text(val)
        # 少數列的日期寫成 2026/07/12
        if row.get("DATE"):
            row["DATE"] = row["DATE"].replace("/", "-")
        return row

    rows = []
    for bid in block_ids:
        if bid in blocks:
            row = to_row(bid, _asiaair_block_value(blocks[bid]))
            if row:
                rows.append(row)

    # queryCollection 給得出全部 ID，內容卻只附前 1000 筆，今天的航班常常排在後面，要另外補抓。
    # 這段順序大致由新到舊，整批都比查詢日舊就不用再往後抓
    missing = [bid for bid in block_ids if bid not in blocks]
    deadline = time.time() + _ASIAAIR_FILL_SECONDS
    for i in range(0, len(missing), _ASIAAIR_FILL_CHUNK):
        chunk = missing[i:i + _ASIAAIR_FILL_CHUNK]
        try:
            fetched = _asiaair_fetch_blocks(space_id, chunk)
        except Exception as e:
            app.logger.error(f"_asiaair_fetch_blocks: {e}")
            return None
        chunk_rows = [r for r in (to_row(bid, _asiaair_block_value(fetched.get(bid, {}))) for bid in chunk) if r]
        rows.extend(chunk_rows)
        if not any(not r.get("DATE") or r["DATE"] >= date_str for r in chunk_rows):
            break
        if time.time() > deadline:
            app.logger.warning(f"_asiaair_fetch_raw: 補抓 {date_str} 超過時間上限，停在第 {i} 筆")
            break
    return rows


_ASIAAIR_FLIGHT_RE = _re.compile(r"^([A-Z0-9]{2})(\d+)/(\d+)$")


def _asiaair_enrich_routes(flights: list, date_str: str) -> None:
    """用機場即時航班資料（TDX FIDS）比對出每班的起訖點，寫進 origin/destination。
    Notion 那份 OIC 資料本身沒有航點欄位，這裡借用 TIAS 已經在用的同一份資料源，
    比自己亂編可靠；TDX 只保留今天/昨天的資料，查更久以前的日期就沒有航點可補。"""
    arr_all, dep_all, ok = _fetch_tias()
    if not ok or not arr_all:
        return

    arr_by_key = {(f.get("AirlineID"), f.get("FlightNumber"), f.get("FlightDate")): f.get("DepartureAirportID") for f in arr_all}
    dep_by_key = {(f.get("AirlineID"), f.get("FlightNumber"), f.get("FlightDate")): f.get("ArrivalAirportID") for f in dep_all}

    for f in flights:
        m = _ASIAAIR_FLIGHT_RE.match(f.get("flight", ""))
        if not m:
            continue
        code, arr_num, dep_num = m.groups()
        origin = arr_by_key.get((code, arr_num, date_str))
        dest   = dep_by_key.get((code, dep_num, date_str))
        if origin:
            f["origin"] = origin
        if dest:
            f["destination"] = dest


def _asiaair_fetch(date_str: str):
    with _asiaair_lock:
        cached = _asiaair_cache.get(date_str)
        if cached and time.time() < cached["expires_at"]:
            return cached["data"], True
        stale = cached["data"] if cached else None

    raw = _asiaair_fetch_raw(date_str)
    if raw is None:
        if stale is not None:
            return stale, True
        return None, False

    flights = []
    for row in raw:
        flight_no = row.get("flight", "")
        m = _re.match(r"^[A-Z0-9]{2}", flight_no)
        if not m or m.group(0) not in _ASIAAIR_CODES:
            continue
        # 資料庫累積了兩年多的歷史列，只保留查詢當天的航班，避免把舊資料也撈出來
        if row.get("DATE") != date_str:
            continue
        # 資料庫裡混雜著從沒被地勤實際處理過的空殼列（沒有機號、沒有登機門、
        # Notion 頁面也沒有內容），這些不是真正的 OIC 資料，排除掉
        if not row.get("ACFT REG"):
            continue
        clean = {_ASIAAIR_FIELD_MAP[k]: v for k, v in row.items() if k in _ASIAAIR_FIELD_MAP}
        clean.setdefault("status", "Not started")  # Notion 未設定狀態時不會存屬性，預設等同「未開始」
        clean["notion_id"]  = row["notion_id"]
        clean["has_detail"] = row["has_detail"]
        clean["edited"]     = row.get("edited") or 0
        flights.append(clean)

    flights.sort(key=lambda f: (f.get("date", ""), f.get("std", "")))
    _asiaair_enrich_routes(flights, date_str)

    with _asiaair_lock:
        _asiaair_cache[date_str] = {"data": flights, "expires_at": time.time() + _ASIAAIR_TTL}
    return flights, True


@app.route("/airasia-app")
def airasia_app_home():
    """亞航作業 iOS App 的首頁（App 只是殼，整個 UI 都在網頁，改了線上即時生效）"""
    return render_template("airasia-app.html")


@app.route("/flight-schedule")
def airasia_flight_schedule():
    """AA STAFF App：亞航各航班報到時間表（資料寫在模板的 FLIGHTS）"""
    return render_template("airasia-flight-schedule.html")


@app.route("/asia-airlines")
def asia_airlines_page():
    return render_template("asia-airlines.html")


@app.route("/api/asia-airlines/flights")
def asia_airlines_flights_api():
    today    = _asiaair_today()
    # 最多看到明天（OIC 前一天就會陸續建隔天的航班），再往後一律回今天
    tomorrow = (_dt.strptime(today, "%Y-%m-%d") + _td(days=1)).strftime("%Y-%m-%d")
    date_str = request.args.get("date", "").strip() or today
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date_str) or date_str > tomorrow:
        date_str = today
    flights, ok = _asiaair_fetch(date_str)
    if not ok:
        return jsonify({"error": "Notion 資料暫時無法連線，請稍後再試", "retry": True}), 503
    return jsonify({
        "flights":     flights,
        "date":        date_str,
        "is_today":    date_str == today,
        "is_tomorrow": date_str == tomorrow,
        "updated_at":  _tw_hms(),
    })


_NOTION_ID_RE = _re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _asiaair_image_url(source: str, block_id: str, space_id: str) -> str:
    encoded = _urlparse.quote(source, safe="")
    return (
        f"https://{_ASIAAIR_NOTION_DOMAIN}/image/{encoded}"
        f"?table=block&id={block_id}&spaceId={space_id}&cache=v2"
    )


def _asiaair_signed_file_url(source: str, block_id: str, space_id: str) -> "str | None":
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/getSignedFileUrls",
            headers={"x-notion-space-id": space_id},
            json={"urls": [{"url": source, "permissionRecord": {"table": "block", "id": block_id}}]},
            timeout=8,
        )
        r.raise_for_status()
        urls = r.json().get("signedUrls", [])
        return urls[0] if urls else None
    except Exception as e:
        app.logger.error(f"_asiaair_signed_file_url: {e}")
        return None


def _asiaair_content_sig(items: list) -> str:
    """附件或文字一改就換快取 key，LDM 重傳後才會重新辨識（檔案的 signed URL 每次不同，不能當簽章）。"""
    joined = "\n".join(it.get("sig") or it.get("text", "") for it in items)
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]


def _asiaair_fetch_detail(notion_id: str):
    space_id = _asiaair_get_space_id()
    if not space_id:
        return None
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/loadPageChunk",
            headers={"x-notion-space-id": space_id},
            json={
                "pageId": notion_id, "limit": 100,
                "cursor": {"stack": []}, "chunkNumber": 0, "verticalColumns": False,
            },
            timeout=10,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as e:
        app.logger.error(f"_asiaair_fetch_detail: {e}")
        return None

    blocks = payload.get("recordMap", {}).get("block", {})
    root   = blocks.get(notion_id, {}).get("value", {}).get("value", {})
    if not root:
        return None

    items = []
    for bid in root.get("content", []):
        b = blocks.get(bid, {}).get("value", {}).get("value", {})
        btype = b.get("type")
        props = b.get("properties", {})
        source = _asiaair_plain_text(props.get("source", []))
        title  = _asiaair_plain_text(props.get("title", []))

        if btype == "image" and source:
            items.append({"type": "image", "url": _asiaair_image_url(source, bid, space_id), "title": title, "sig": f"{bid}:{source}"})
        elif btype in ("file", "pdf") and source:
            url = _asiaair_signed_file_url(source, bid, space_id)
            if url:
                is_pdf = btype == "pdf" or source.split("?")[0].lower().endswith(".pdf") or title.lower().endswith(".pdf")
                items.append({"type": "file", "url": url, "title": title or ("PDF" if is_pdf else "檔案"),
                              "pdf": is_pdf, "sig": f"{bid}:{source}"})
        elif btype in ("text", "bulleted_list", "numbered_list", "to_do", "callout"):
            text = _asiaair_plain_text(props.get("title", []))
            if text.strip():
                items.append({"type": "text", "text": text})
    return items


@app.route("/api/asia-airlines/detail/<notion_id>")
def asia_airlines_detail_api(notion_id):
    if not _NOTION_ID_RE.match(notion_id):
        return jsonify({"error": "invalid id"}), 400
    items = _asiaair_fetch_detail(notion_id)
    if items is None:
        return jsonify({"error": "Notion 資料暫時無法連線，請稍後再試", "retry": True}), 503
    return jsonify({"items": items})


# ──────────────────────────────────────────────
#  亞洲航空廣播詞（Notion 上的錄音檔，依機隊代碼 / 目的地 / 情境分類）
# ──────────────────────────────────────────────
_ASIAAIR_BC_ROOT   = "1a939b74-cba7-80a4-bca5-d6cee7d7ccd3"
_ASIAAIR_BC_TTL    = 3600  # 秒：錄音檔幾乎不變動，快取久一點省得一直打 Notion
_asiaair_bc_cache  = {}    # page_id -> {"data": {...}, "expires_at": float}
_asiaair_bc_lock   = threading.Lock()


def _asiaair_bc_fetch_node(page_id: str):
    """抓某個廣播詞 Notion 頁面底下的內容：
    - 底下是子頁面（機隊代碼 → 目的地資料夾）就回傳 {"type":"folder","items":[...]}
    - 底下是「情境標題 + 錄音檔」交錯排列（實際廣播詞清單）就回傳 {"type":"tracks","items":[...]}，
      每筆已經換好可直接播放的 signed URL。"""
    space_id = _asiaair_get_space_id()
    if not space_id:
        return None
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/loadPageChunk",
            headers={"x-notion-space-id": space_id},
            json={
                "pageId": page_id, "limit": 100,
                "cursor": {"stack": []}, "chunkNumber": 0, "verticalColumns": False,
            },
            timeout=10,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception as e:
        app.logger.error(f"_asiaair_bc_fetch_node: {e}")
        return None

    blocks = payload.get("recordMap", {}).get("block", {})
    root   = blocks.get(page_id, {}).get("value", {}).get("value", {})
    if not root:
        return None

    pages, tracks = [], []
    pending_label = None
    for cid in root.get("content", []):
        b     = blocks.get(cid, {}).get("value", {}).get("value", {})
        btype = b.get("type")
        props = b.get("properties", {})

        if btype == "page":
            title = _asiaair_plain_text(props.get("title", []))
            icon  = (b.get("format", {}) or {}).get("page_icon", "")
            pages.append({"id": cid, "title": title, "icon": icon})
        elif btype in ("header", "sub_header", "sub_sub_header"):
            pending_label = _asiaair_plain_text(props.get("title", []))
        elif btype == "audio":
            source = _asiaair_plain_text(props.get("source", []))
            title  = _asiaair_plain_text(props.get("title", []))
            if source:
                tracks.append({"label": pending_label or title, "title": title, "block_id": cid, "source": source})
            pending_label = None

    if pages:
        return {"type": "folder", "items": pages}

    if not tracks:
        return {"type": "tracks", "items": []}

    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/getSignedFileUrls",
            headers={"x-notion-space-id": space_id},
            json={"urls": [{"url": t["source"], "permissionRecord": {"table": "block", "id": t["block_id"]}} for t in tracks]},
            timeout=10,
        )
        r.raise_for_status()
        signed_urls = r.json().get("signedUrls", [])
    except Exception as e:
        app.logger.error(f"_asiaair_bc_fetch_node signed urls: {e}")
        signed_urls = []

    # 簽名失敗要回報錯誤，回空清單會被快取一小時
    if len(signed_urls) < len(tracks) or not all(signed_urls):
        return None

    items = []
    for t, url in zip(tracks, signed_urls):
        items.append({"label": t["label"], "title": t["title"], "url": url})
    return {"type": "tracks", "items": items}


@app.route("/api/asia-airlines/announcements")
@app.route("/api/asia-airlines/announcements/<page_id>")
def asia_airlines_announcements_api(page_id=None):
    pid = page_id or _ASIAAIR_BC_ROOT
    if not _NOTION_ID_RE.match(pid):
        return jsonify({"error": "invalid id"}), 400

    with _asiaair_bc_lock:
        cached = _asiaair_bc_cache.get(pid)
        if cached and time.time() < cached["expires_at"]:
            return jsonify(cached["data"])

    node = _asiaair_bc_fetch_node(pid)
    if node is None:
        return jsonify({"error": "Notion 資料暫時無法連線，請稍後再試", "retry": True}), 503

    with _asiaair_bc_lock:
        _asiaair_bc_cache[pid] = {"data": node, "expires_at": time.time() + _ASIAAIR_BC_TTL}
    return jsonify(node)


# ──────────────────────────────────────────────
#  亞洲航空航班資訊：AI 摘要附件（圖片/檔案讀給你看）
# ──────────────────────────────────────────────
_ASIAAIR_SUMMARY_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
)

_ASIAAIR_GEMINI_SECONDS = 45  # 所有模型輪流重試的總時間，超過 Vercel 60 秒會直接被砍

_ASIAAIR_SUMMARY_PROMPT = (
    "你是機場地勤主管的助理。以下是某一班航班在系統裡附加的圖片／檔案，"
    "內容可能包含維修/機況限制通知、LDM 裝載電報、CPM 貨艙位置電報（Container/Pallet Message，"
    "記錄每個貨櫃/貨盤/散貨艙位的裝載位置代號，如 11P、32L/32R、41L、BULK POS 52/53 等）、"
    "特殊旅客交接訊息、APIS/PNRGOV 資料、同事間的即時交接對話等。"
    "請幫忙整理成地勤人員能快速掌握的工作提要，用繁體中文。\n"
    "地勤人員最在意「行李/貨物實際裝在飛機哪個貨艙位置」，這樣才知道要去哪個艙門卸貨。"
    "如果內容中出現 CPM 或任何貨艙/貨櫃/貨盤位置代號，請務必逐項列出："
    "「什麼東西（行李／貨物／散客貨／組員行李／轉機行李，含目的地）裝在哪個位置代號」，"
    "位置代號請照電報原文寫出（例如 Bulk Position 52、32L/32R、41L 等），不要自己翻譯或簡化掉代號。\n"
    "嚴格以 JSON 格式回傳，不得輸出其他內容，範例：\n"
    '{"alert":"最需要注意的交接事項（例如需要特別協助的旅客、禁止觸碰的規定、班機時刻異動、機況限制），沒有的話留空字串",'
    '"positions":["旅客行李（TPE）裝在 Bulk Position 52","轉機行李與組員行李（往 KUL）裝在 Bulk Position 53"],'
    '"points":["其餘重點，每項一句話，例如裝載總重、貨物件數、一般提醒（不要重複 positions 已經講過的位置細節）"]}\n'
    "內容中完全沒有貨艙位置資訊時，positions 回傳空陣列。"
)


def _asiaair_download_bytes(url: str, max_bytes: int = 15 * 1024 * 1024):
    try:
        r = _requests.get(url, timeout=15)
        r.raise_for_status()
        if len(r.content) > max_bytes:
            return None, None
        mime = r.headers.get("Content-Type", "").split(";")[0].strip()
        return r.content, mime or None
    except Exception as e:
        app.logger.error(f"_asiaair_download_bytes: {e}")
        return None, None


def _asiaair_call_gemini(api_key: str, parts: list):
    last_status, last_err_msg = None, ""
    deadline = time.time() + _ASIAAIR_GEMINI_SECONDS
    for model in _ASIAAIR_SUMMARY_MODELS:
        remaining = deadline - time.time()
        if remaining < 5:
            last_status, last_err_msg = 504, last_err_msg or "AI request timed out"
            break
        try:
            resp = _requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"response_mime_type": "application/json"},
                },
                timeout=remaining,
            )
            if resp.status_code == 200:
                return resp, None, None
            last_status  = resp.status_code
            last_err_msg = (resp.json().get("error") or {}).get("message", resp.text[:300])
        except Exception as e:
            last_status  = 503
            last_err_msg = _safe_err(e)
    return None, last_status, last_err_msg


def _asiaair_build_summary(notion_id: str):
    import base64 as _base64

    items = _asiaair_fetch_detail(notion_id)
    if items is None:
        return None, "Notion 資料暫時無法連線，請稍後再試"
    attachments = [it for it in items if it["type"] in ("image", "file")]
    if not attachments:
        return {"alert": "", "positions": [], "points": []}, None

    cache_key = f"asiaair:summary:v3:{notion_id}:{_asiaair_content_sig(attachments)}"
    cached = _kv_get(cache_key)
    if isinstance(cached, dict) and ("alert" in cached or "points" in cached):
        return cached, None

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return None, "伺服器未設定 Gemini API 金鑰"

    parts = [{"text": _ASIAAIR_SUMMARY_PROMPT}]
    for it in attachments[:8]:  # 上限 8 個附件，避免單次請求過大
        data, mime = _asiaair_download_bytes(it["url"])
        if not data or not mime:
            continue
        if it["type"] == "file" and "pdf" not in mime:
            continue
        parts.append({"inline_data": {"mime_type": mime, "data": _base64.b64encode(data).decode("utf-8")}})

    if len(parts) <= 1:
        return {"alert": "", "positions": [], "points": []}, None

    resp, status, err_msg = _asiaair_call_gemini(api_key, parts)
    if resp is None:
        return None, err_msg or "AI 摘要失敗"

    try:
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            lines = text.splitlines()
            text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        result = _json.loads(text)
        summary = {
            "alert":     str(result.get("alert", "") or ""),
            "positions": [str(p) for p in (result.get("positions") or []) if str(p).strip()][:12],
            "points":    [str(p) for p in (result.get("points") or []) if str(p).strip()][:12],
        }
    except Exception as e:
        return None, f"AI 回應解析失敗：{e}"

    _kv_set(cache_key, summary)
    return summary, None


# ── 登機門更改語音廣播：跟 Notion 廣播錄音同一套微軟 AI 聲音（edge-tts，免費、非官方管道）──
# 英文經聲紋比對確定是 en-GB-SoniaNeural；中文 zh-TW-HsiaoChenNeural 是使用者試聽原錄音後選定（2026-12-07）
# lang=both（預設）回傳中文接英文的單一 mp3；只接受「目的地代碼＋門號」在伺服器組廣播詞，不開放任意文字，避免被拿去當免費 TTS
GC_VOICES = {"zh": "zh-TW-HsiaoChenNeural", "en": "en-GB-SoniaNeural"}
GC_CITY = {
    "BKI": ("亞庇", "Kota Kinabalu"), "FUK": ("福岡", "Fukuoka"), "KUL": ("吉隆坡", "Kuala Lumpur"),
    "KIX": ("大阪", "Osaka"), "DMK": ("曼谷", "Bangkok"), "OKA": ("沖繩", "Okinawa"),
    "CNX": ("清邁", "Chiang Mai"), "CTS": ("札幌", "Sapporo"), "MNL": ("馬尼拉", "Manila"),
}
_GC_ZH_DIGIT = "零一二三四五六七八九"


def _gc_text(lang: str, dest: str, gate: str) -> str:
    zh_city, en_city = GC_CITY[dest]
    if lang == "zh":
        g = "".join(_GC_ZH_DIGIT[int(c)] if c.isdigit() else c for c in gate)  # 610 念「六一零」
        return (f"各位旅客請注意，這是登機門更改通知。如果您是搭乘亞洲航空飛往{zh_city}，"
                f"登機門臨時更改為{g}。請您前往{g}號登機門候機。感謝您的配合。")
    g = " ".join(gate)  # B12 念 "B 1 2"
    return (f"Dear Passengers, this is the gate change announcement. If you are traveling on AirAsia flight to "
            f"{en_city}, your gate number has been changed to {g}. Please proceed to Gate {g} for your flight. "
            f"Thank you for your cooperation.")


@app.route("/api/asia-airlines/gate-change-audio")
def asia_airlines_gate_change_audio():
    lang = request.args.get("lang", "both")
    dest = (request.args.get("dest") or "").upper()
    gate = (request.args.get("gate") or "").upper().strip()
    if lang not in ("zh", "en", "both") or dest not in GC_CITY or not _re.fullmatch(r"[A-Z]?\d{1,3}[A-Z]?", gate):
        return jsonify({"error": "參數錯誤"}), 400
    try:
        import asyncio
        import edge_tts

        async def _one(l: str) -> bytes:
            buf = bytearray()
            async for chunk in edge_tts.Communicate(_gc_text(l, dest, gate), GC_VOICES[l]).stream():
                if chunk["type"] == "audio":
                    buf += chunk["data"]
            if not buf:
                raise RuntimeError("沒有收到語音")
            return bytes(buf)

        async def _gen() -> bytes:
            if lang != "both":
                return await _one(lang)
            zh, en = await asyncio.gather(_one("zh"), _one("en"))
            # 中英文接成一個檔，中間不用換檔載入；中文結尾固定約 0.78 秒靜音，切掉 22 個影格（0.53 秒）
            # 讓中英文之間只停約 0.45 秒。edge-tts 輸出是 24kHz 48kbps 單聲道，每個影格固定 144 bytes、24 毫秒
            if len(zh) % 144 == 0 and len(zh) > 144 * 60:
                zh = zh[:-144 * 22]
            return zh + en

        audio = asyncio.run(_gen())
    except Exception as e:
        return jsonify({"error": f"語音產生失敗：{e}"}), 502
    # 同樣的目的地＋門號產生的聲音都一樣，讓 Vercel CDN 快取一天
    return app.response_class(audio, mimetype="audio/mpeg",
                              headers={"Cache-Control": "public, max-age=86400, s-maxage=86400"})


@app.route("/api/asia-airlines/summary/<notion_id>")
def asia_airlines_summary_api(notion_id):
    if not _NOTION_ID_RE.match(notion_id):
        return jsonify({"error": "invalid id"}), 400
    summary, err = _asiaair_build_summary(notion_id)
    if summary is None:
        return jsonify({"error": err or "AI 摘要暫時無法使用"}), 503
    return jsonify(summary)


@app.route("/api/asia-airlines/pins/<sync_id>")
def asia_airlines_pins_get(sync_id):
    if not _valid_sync_id(sync_id):
        return jsonify({"error": "invalid sync_id"}), 400
    today = _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%d")
    data  = _kv_get(f"asiaair:pins:{sync_id}")
    if isinstance(data, dict) and data.get("date") == today:
        return jsonify({"date": today, "flights": data.get("flights", [])})
    return jsonify({"date": today, "flights": []})


@app.route("/api/asia-airlines/pins", methods=["POST"])
def asia_airlines_pins_set():
    data    = request.get_json(force=True) or {}
    sync_id = str(data.get("sync_id", "")).strip()
    if not _valid_sync_id(sync_id):
        return jsonify({"error": "invalid sync_id"}), 400
    flights = data.get("flights", [])
    if not isinstance(flights, list):
        return jsonify({"error": "invalid flights"}), 400
    today = _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%d")
    _kv_set(f"asiaair:pins:{sync_id}", {"date": today, "flights": [str(f)[:32] for f in flights[:10]]})
    return jsonify({"ok": True})


# ──────────────────────────────────────────────
#  旅客即時翻譯
# ──────────────────────────────────────────────
_TRANSLATE_LANGS = {
    "en":    "英文",
    "ja":    "日文",
    "ko":    "韓文",
    "vi":    "越南文",
    "th":    "泰文",
    "id":    "印尼文",
    "tl":    "菲律賓文（Tagalog）",
    "zh-CN": "簡體中文",
    "fr":    "法文",
    "de":    "德文",
    "es":    "西班牙文",
    "ru":    "俄文",
    "hi":    "印度文（Hindi）",
    "ar":    "阿拉伯文",
    "it":    "義大利文",
    "nl":    "荷蘭文",
    "pt":    "葡萄牙文",
    "my":    "緬甸文",
    "km":    "高棉文（柬埔寨）",
}
_TRANSLATE_ZH_NAME = "繁體中文"

_TRANSLATE_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
)

_TRANSLATE_SYSTEM_CONTEXT = (
    "你正在協助一位台灣機場地勤人員，與外籍旅客進行面對面的即時溝通翻譯。"
    "內容通常涉及登機、行李、轉機、證件、班機資訊等機場實務情境。"
    "翻譯時請優先採用機場/航空業界慣用說法，語氣保持禮貌、直接、口語化，"
    "避免過度文謅謅或字面直譯，務求旅客能立刻聽懂。"
)


def _translate_lang_name(code: str) -> str:
    if code == "zh":
        return _TRANSLATE_ZH_NAME
    return _TRANSLATE_LANGS.get(code, code)


def _call_gemini_translate(api_key: str, parts: list):
    last_status  = None
    last_err_msg = ""
    for model in _TRANSLATE_MODELS:
        try:
            resp = _requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"response_mime_type": "application/json"},
                },
                timeout=30,
            )
            if resp.status_code == 200:
                return resp, None, None
            last_status  = resp.status_code
            last_err_msg = (resp.json().get("error") or {}).get("message", resp.text[:300])
        except Exception as e:
            last_status  = 503
            last_err_msg = _safe_err(e)
    return None, last_status, last_err_msg


@app.route("/api/translate", methods=["POST"])
def translate():
    import base64 as _b64

    user_key   = request.form.get("ai_key", "").strip()
    server_key = os.environ.get("GEMINI_API_KEY", "")
    api_key    = user_key or server_key
    key_source = "user" if user_key else "server"

    if not api_key:
        return jsonify({"error": "請在 ⚙ 設定中輸入 Gemini API 金鑰"}), 503

    source_lang = request.form.get("source_lang", "").strip()
    target_lang = request.form.get("target_lang", "").strip()
    if not source_lang or not target_lang:
        return jsonify({"error": "缺少 source_lang / target_lang"}), 400

    source_name = _translate_lang_name(source_lang)
    target_name = _translate_lang_name(target_lang)

    text  = request.form.get("text", "").strip()
    audio = request.files.get("audio")

    if audio:
        audio_bytes = audio.read()
        if not audio_bytes:
            return jsonify({"error": "音訊內容為空"}), 400
        mime_type = audio.mimetype or "audio/webm"
        b64_str   = _b64.b64encode(audio_bytes).decode("utf-8")
        prompt = (
            f"{_TRANSLATE_SYSTEM_CONTEXT}\n"
            f"以下音訊內容是{source_name}，請先聽寫出原文，再翻譯成{target_name}。"
            "嚴格以 JSON 格式回傳，不得輸出任何其他內容。\n"
            '回傳格式：{"transcript":"聽寫出的原文","translation":"翻譯後的文字"}'
        )
        parts = [
            {"text": prompt},
            {"inline_data": {"mime_type": mime_type, "data": b64_str}},
        ]
    elif text:
        prompt = (
            f"{_TRANSLATE_SYSTEM_CONTEXT}\n"
            f"請將以下{source_name}文字翻譯成{target_name}：「{text}」\n"
            "嚴格以 JSON 格式回傳，不得輸出任何其他內容。\n"
            '回傳格式：{"transcript":"原文（原樣照抄）","translation":"翻譯後的文字"}'
        )
        parts = [{"text": prompt}]
    else:
        return jsonify({"error": "缺少 text 或 audio"}), 400

    r, last_status, last_err_msg = _call_gemini_translate(api_key, parts)

    if r is None:
        if last_status == 429:
            err_code = "user_quota_exceeded" if key_source == "user" else "quota_exceeded"
            return jsonify({"error": err_code, "detail": last_err_msg}), 429
        return jsonify({"error": f"翻譯失敗：{last_err_msg}"}), 500

    try:
        raw_text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if raw_text.startswith("```"):
            lines = raw_text.splitlines()
            raw_text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        result = _json.loads(raw_text)
        return jsonify({
            "transcript":  str(result.get("transcript", text)),
            "translation": str(result.get("translation", "")),
        })
    except _json.JSONDecodeError:
        return jsonify({"error": "AI 回傳格式異常，請再試一次"}), 500
    except Exception as e:
        return jsonify({"error": f"翻譯失敗：{_safe_err(e)}"}), 500


# ──────────────────────────────────────────────
#  設定頁
# ──────────────────────────────────────────────
@app.route("/settings")
def settings_page():
    return render_template("settings.html")


# ──────────────────────────────────────────────
#  管理員：全量查詢 Supabase user_configs
# ──────────────────────────────────────────────
_SUPA_BASE = "https://bqapzqdfgnoghtgdakdw.supabase.co"
_SUPA_ANON = os.environ.get("SUPABASE_ANON_KEY", "")

def _admin_pin_ok(pin: str) -> bool:
    correct = os.environ.get("ADMIN_PIN", "")
    return bool(correct) and pin == correct


@app.route("/api/admin/users")
def admin_users():
    auth = request.headers.get("Authorization", "")
    pin  = auth.replace("Bearer ", "").strip()
    if not _admin_pin_ok(pin):
        return jsonify({"error": "unauthorized"}), 401

    supa_url = os.environ.get("SUPABASE_URL", _SUPA_BASE)
    key      = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_ANON_KEY") or _SUPA_ANON
    try:
        r = _requests.get(
            f"{supa_url}/rest/v1/user_configs"
            "?select=sync_key,config,updated_at&order=updated_at.desc&limit=200",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=8,
        )
        if r.status_code == 200:
            return jsonify({"ok": True, "rows": r.json()})
        return jsonify({"ok": False, "status": r.status_code, "detail": r.text[:300]}), 502
    except Exception as e:
        app.logger.error(f"admin_users: {e}")
        return jsonify({"ok": False, "error": "連線資料庫失敗，請稍後再試"}), 503


# ──────────────────────────────────────────────
#  使用者帳號：註冊 / 登入（4 位數字號碼）
# ──────────────────────────────────────────────
@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    data = request.get_json(force=True) or {}
    code = str(data.get("code", "")).strip()
    name = str(data.get("name", "")).strip()[:32]
    if not _re.match(r'^\d{4}$', code):
        return jsonify({"error": "invalid_code", "message": "號碼必須是 4 位數字"}), 400
    if not name:
        return jsonify({"error": "no_name", "message": "請輸入名稱"}), 400
    supa_url = os.environ.get("SUPABASE_URL", _SUPA_BASE)
    key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_ANON_KEY") or _SUPA_ANON
    try:
        chk = _requests.get(
            f"{supa_url}/rest/v1/user_configs?sync_key=eq.{code}&select=sync_key",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=8,
        )
        if chk.status_code == 200 and chk.json():
            return jsonify({"error": "code_taken", "message": "此號碼已被使用，請換一個"}), 409
    except Exception as e:
        app.logger.error(f"auth_register (check): {e}")
        return jsonify({"error": "network_error", "message": "連線資料庫失敗，請稍後再試"}), 503
    cfg = {
        "name": name,
        "code": code,
        "createdAt": _dt.now(_tz.utc).isoformat(),
    }
    try:
        r = _requests.post(
            f"{supa_url}/rest/v1/user_configs",
            headers={
                "apikey": key, "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
            json={"sync_key": code, "config": cfg, "updated_at": _dt.now(_tz.utc).isoformat()},
            timeout=8,
        )
        if r.ok:
            return jsonify({"ok": True, "code": code, "name": name})
        return jsonify({"error": "create_failed", "message": f"建立失敗 ({r.status_code})"}), 500
    except Exception as e:
        app.logger.error(f"auth_register (create): {e}")
        return jsonify({"error": "network_error", "message": "連線資料庫失敗，請稍後再試"}), 503


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(force=True) or {}
    code = str(data.get("code", "")).strip()
    if not _re.match(r'^\d{4}$', code):
        return jsonify({"error": "invalid_code", "message": "號碼必須是 4 位數字"}), 400
    supa_url = os.environ.get("SUPABASE_URL", _SUPA_BASE)
    key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_ANON_KEY") or _SUPA_ANON
    try:
        r = _requests.get(
            f"{supa_url}/rest/v1/user_configs?sync_key=eq.{code}&select=sync_key,config,updated_at",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=8,
        )
        if r.status_code != 200 or not r.json():
            return jsonify({"error": "not_found", "message": "找不到此號碼，請先註冊"}), 404
        row = r.json()[0]
        cfg = row.get("config") or {}
        return jsonify({
            "ok": True,
            "code": code,
            "name": cfg.get("name", ""),
        })
    except Exception as e:
        app.logger.error(f"auth_login: {e}")
        return jsonify({"error": "network_error", "message": "連線資料庫失敗，請稍後再試"}), 503


# ──────────────────────────────────────────────
#  私人收藏庫 /v
# ──────────────────────────────────────────────
_V_KEY = "vfav:list"

def _redis_set_perm(key: str, value: str):
    url   = os.environ.get("KV_REST_API_URL", "")
    token = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not token:
        return
    try:
        _requests.post(url, headers={"Authorization": f"Bearer {token}"},
                       json=["SET", key, value], timeout=3)
    except Exception:
        pass

def _redis_del(key: str):
    url   = os.environ.get("KV_REST_API_URL", "")
    token = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not token:
        return
    try:
        _requests.post(url, headers={"Authorization": f"Bearer {token}"},
                       json=["DEL", key], timeout=3)
    except Exception:
        pass

def _v_check_pin(pin: str) -> bool:
    correct = os.environ.get("V_PIN", "")
    return bool(correct) and hmac.compare_digest(pin, correct)

_V_FAIL_MAX = 8      # 同一 IP 連續輸錯幾次就鎖
_V_FAIL_TTL = 900    # 鎖 15 分鐘

def _v_auth(data: dict):
    """驗證收藏庫 PIN（含錯誤次數鎖定）。通過回 None，否則回 (json, status)。"""
    if not os.environ.get("V_PIN"):   # 沒設密碼時講清楚，不要當成輸錯、也不累計鎖定
        return jsonify({"error": "not_configured", "message": "主機還沒設定收藏庫密碼"}), 503
    ip  = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
           or request.remote_addr or "?")
    key = f"vfav:fail:{ip}"
    try:
        fails = int(_redis_get(key) or 0)
    except ValueError:
        fails = 0
    if fails >= _V_FAIL_MAX:
        return jsonify({"error": "locked", "message": "輸錯太多次，15 分鐘後再試"}), 429
    if _v_check_pin(str(data.get("pin", ""))):
        if fails:
            _redis_del(key)
        return None
    _redis_set(key, str(fails + 1), _V_FAIL_TTL)
    return jsonify({"error": "wrong_pin"}), 403

# ── 網址解析：missav 從網址直接推出番號／封面；其他站抓 og 標籤 ──
_V_DOMAIN_KEY     = "vfav:missav_domain"
_V_DOMAIN_DEFAULT = "missav.ws"
_V_SLUG_SUFFIX    = ("-uncensored-leak", "-chinese-subtitle", "-english-subtitle")
_V_TITLE_TAIL     = _re.compile(r"\s*[-|｜]\s*MissAV\b.*$", _re.I)

def _v_domain() -> str:
    return _redis_get(_V_DOMAIN_KEY) or _V_DOMAIN_DEFAULT

def _v_parse_missav(url: str) -> dict | None:
    p = _urlparse.urlparse(url)
    if "missav" not in p.netloc.lower():
        return None
    segs = [x for x in p.path.split("/") if x]
    if not segs:
        return None
    slug = segs[-1].lower()
    if not _re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", slug):
        return None
    code = slug
    for suf in _V_SLUG_SUFFIX:
        if code.endswith(suf):
            code = code[: -len(suf)]
    return {
        "slug":       slug,
        "code":       code.upper(),
        "mpath":      "/".join(segs),
        "uncensored": "uncensored" in slug,
        "img":        f"https://fourhoi.com/{slug}/cover-n.jpg",
    }

def _v_fetch_meta(url: str) -> dict:
    """抓網頁的 og:title / og:image（抓不到就回空）。"""
    import html as _html
    try:
        r = _requests.get(url, timeout=5, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "zh-TW,zh;q=0.9",
        })
        if not r.ok:
            return {}
        doc = r.text[:400_000]
    except Exception:
        return {}
    def og(prop):
        for pat in (rf'<meta[^>]+property=["\']og:{prop}["\'][^>]+content=["\']([^"\']+)',
                    rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:{prop}["\']'):
            m = _re.search(pat, doc, _re.I)
            if m:
                return _html.unescape(m.group(1)).strip()
        return ""
    title = og("title")
    if not title:
        m = _re.search(r"<title[^>]*>(.*?)</title>", doc, _re.I | _re.S)
        title = _html.unescape(m.group(1)).strip() if m else ""
    img = og("image")
    if img:
        img = _urlparse.urljoin(url, img)
    return {"title": title, "img": img}

_V_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_V_TITLE_RETRY = 3 * 86400   # 查不到標題的番號，3 天後才再試

def _v_code_norm(code: str) -> str:
    """番號比對用：只留英數、去掉 PPV（javdb 把 FC2-PPV-123 寫成 FC2-123）。"""
    return _re.sub(r"[^a-z0-9]", "", (code or "").lower()).replace("ppv", "")

def _v_lookup_title(code: str) -> dict:
    """用番號查標題（missav 有 Cloudflare 擋伺服器，改查其他來源）。
    先查 r18.dev（一般有碼番號，回日文原標題＋英文），查不到再查 javdb 搜尋頁（FC2 等）。"""
    key = _re.sub(r"[^a-z0-9]", "", (code or "").lower())
    if not key:
        return {}
    try:
        r = _requests.get(f"https://r18.dev/videos/vod/movies/detail/-/dvd_id={key}/json",
                          timeout=6, headers=_V_UA)
        if r.ok:
            d  = r.json()
            en = (d.get("title") or "").strip()
            ja = ""
            cid = d.get("content_id")
            if cid:
                r2 = _requests.get(f"https://r18.dev/videos/vod/movies/detail/-/combined={cid}/json",
                                   timeout=6, headers=_V_UA)
                if r2.ok:
                    d2 = r2.json()
                    ja = (d2.get("title_ja") or "").strip()
                    en = (d2.get("title_en") or en).strip()
            if ja or en:
                return {"title": ja or en, "title_en": en if ja else ""}
    except Exception:
        pass
    try:
        import html as _html
        r = _requests.get("https://javdb.com/search", params={"q": code, "f": "all"},
                          timeout=6, headers=_V_UA)
        if r.ok:
            want = _v_code_norm(code)
            for m in _re.finditer(r'<div class="video-title"><strong>(.*?)</strong>\s*(.*?)</div>',
                                  r.text, _re.S):
                if _v_code_norm(m.group(1)) == want:
                    t = _html.unescape(_re.sub(r"<[^>]+>", "", m.group(2))).strip()
                    if t:
                        return {"title": t, "title_en": ""}
    except Exception:
        pass
    return {}

def _v_needs_title(item: dict) -> bool:
    return bool(item.get("code")) and not (item.get("title") or "").strip() \
        and time.time() - item.get("tl", 0) > _V_TITLE_RETRY

def _v_apply_title(item: dict, found: dict):
    """把查到的標題寫進收藏；查不到就記下時間，避免每次都重查。"""
    if found.get("title"):
        item["title"] = _v_clean_title(found["title"], item.get("code", ""))
        if found.get("title_en"):
            item["title_en"] = _v_clean_title(found["title_en"], item.get("code", ""))
        item.pop("tl", None)
    else:
        item["tl"] = int(time.time())

def _v_clean_title(title: str, code: str) -> str:
    t = _V_TITLE_TAIL.sub("", title or "").strip()
    if code and t.upper().startswith(code):
        t = t[len(code):].lstrip(" -–—:：")
    return t

def _v_enrich(item: dict, fetch: bool = True) -> dict:
    """補齊番號、封面、乾淨標題。已處理過（v=2）的直接略過。"""
    if item.get("v") == 2:
        return item
    url   = item.get("url", "")
    title = (item.get("title") or "").strip()
    if title == url:
        title = ""
    m = _v_parse_missav(url)
    if m:
        item.update(site="missav", code=m["code"], mpath=m["mpath"],
                    uncensored=m["uncensored"])
        if not item.get("img"):
            item["img"] = m["img"]
    elif fetch and (not title or not item.get("img")):
        meta = _v_fetch_meta(url)
        title = title or meta.get("title", "")
        if not item.get("img"):
            item["img"] = meta.get("img", "")
    item["title"] = _v_clean_title(title, item.get("code", ""))
    # missav 網址沒帶標題（手動貼網址）時，用番號去別的來源查
    if fetch and m and not item["title"]:
        _v_apply_title(item, _v_lookup_title(item["code"]))
    item["v"] = 2
    return item

def _v_key(item: dict) -> str:
    m = _v_parse_missav(item.get("url", ""))
    return f"missav:{m['slug']}" if m else item.get("url", "")

class _VStoreError(Exception):
    """收藏資料庫讀寫失敗。一定要中斷，不能當成空清單，否則下一次存檔會蓋掉全部收藏。"""

@app.errorhandler(_VStoreError)
def _v_store_error(e):
    app.logger.warning(f"vfav store: {e}")
    return jsonify({"error": "store_unavailable", "message": "資料庫暫時連不上，請稍後再試"}), 503

_v_lock = threading.RLock()   # 讀出→修改→寫回要一次做完，多人同時加才不會互相蓋掉

def _v_redis(*cmd):
    url   = os.environ.get("KV_REST_API_URL", "")
    token = os.environ.get("KV_REST_API_TOKEN", "")
    if not url or not token:
        raise _VStoreError("未設定 KV")
    try:
        r = _requests.post(url, headers={"Authorization": f"Bearer {token}"}, json=list(cmd), timeout=5)
        d = r.json()
    except Exception as e:
        raise _VStoreError(type(e).__name__) from e
    if not r.ok or "result" not in d:
        raise _VStoreError(f"HTTP {r.status_code}")
    return d["result"]

def _v_load() -> list:
    """讀清單；舊資料第一次讀到時順手補齊並寫回。"""
    raw   = _v_redis("GET", _V_KEY)
    items = _json.loads(raw) if raw else []
    if any(i.get("v") != 2 for i in items):
        items = [_v_enrich(i) for i in items]
        _v_save(items)
    return items

def _v_save(items: list):
    _v_redis("SET", _V_KEY, _json.dumps(items, ensure_ascii=False))

def _v_add_item(url: str, title: str = "", img: str = "", by: str = "") -> tuple[list, bool]:
    """加入一筆收藏，回 (清單, 是否早就有了)。"""
    new = {"id": secrets.token_hex(6), "url": url, "title": title.strip(), "img": img.strip(),
           "by": by.strip()[:20], "ts": int(time.time())}
    key   = _v_key(new)
    items = _v_load()
    if any(_v_key(i) == key for i in items):
        return items, True
    new = _v_enrich(new)          # 可能要連外查標題，放在鎖外面
    with _v_lock:
        items = _v_load()
        if any(_v_key(i) == key for i in items):
            return items, True
        items.insert(0, new)
        _v_save(items)
    return items, False

def _v_has(url: str) -> bool:
    key = _v_key({"url": url})
    try:
        return any(_v_key(i) == key for i in _v_load())
    except _VStoreError:
        return False

def _v_resp(items: list, **extra):
    return jsonify({"ok": True, "items": items, "domain": _v_domain(), **extra})

@app.route("/v")
def v_page():
    return render_template("v.html")

@app.route("/api/v/list", methods=["POST"])
def v_list():
    data = request.get_json(force=True) or {}
    if (err := _v_auth(data)):
        return err
    return _v_resp(_v_load())

@app.route("/api/v/add", methods=["POST"])
def v_add():
    data = request.get_json(force=True) or {}
    if (err := _v_auth(data)):
        return err
    url   = str(data.get("url", "")).strip()
    if not url:
        return jsonify({"error": "missing_url"}), 400
    if not _re.match(r"^https?://", url, _re.I):
        url = "https://" + url
    items, dup = _v_add_item(url, str(data.get("title", "")), str(data.get("img", "")), str(data.get("by", "")))
    return _v_resp(items, **({"dup": True} if dup else {}))

@app.route("/api/v/backfill", methods=["POST"])
def v_backfill():
    """幫沒有標題的舊收藏補標題，一次最多 8 筆（避免超過 Vercel 執行時間），前端會接著再叫。"""
    data = request.get_json(force=True) or {}
    if (err := _v_auth(data)):
        return err
    todo = [i for i in _v_load() if _v_needs_title(i)][:8]
    if not todo:
        return _v_resp(_v_load(), remaining=0, filled=0)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: _v_lookup_title(i["code"]), todo))
    found = {i["id"]: res for i, res in zip(todo, results)}
    filled = 0
    with _v_lock:
        items = _v_load()   # 查詢期間可能有人新增或刪除，重讀最新清單再合併
        for it in items:
            if it["id"] in found and not (it.get("title") or "").strip():
                _v_apply_title(it, found[it["id"]])
                filled += bool(it.get("title"))
        _v_save(items)
    return _v_resp(items, remaining=sum(_v_needs_title(i) for i in items), filled=filled)

@app.route("/api/v/domain", methods=["POST"])
def v_set_domain():
    data = request.get_json(force=True) or {}
    if (err := _v_auth(data)):
        return err
    dom = str(data.get("domain", "")).strip().lower()
    dom = _re.sub(r"^https?://", "", dom).strip("/")
    if not _re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", dom):
        return jsonify({"error": "bad_domain", "message": "網域格式不對，例：missav.ws"}), 400
    _redis_set_perm(_V_DOMAIN_KEY, dom)
    return jsonify({"ok": True, "domain": dom})

@app.route("/api/v/del", methods=["POST"])
def v_del():
    data = request.get_json(force=True) or {}
    if (err := _v_auth(data)):
        return err
    vid   = str(data.get("id", ""))
    with _v_lock:
        items = [i for i in _v_load() if i["id"] != vid]
        _v_save(items)
    return _v_resp(items)


import vwatch   # 清單（測試版），獨立模組
vwatch.register(app, _v_auth, _v_parse_missav, _v_clean_title, _v_domain, _v_add_item, _v_has)


# IATA airline code → ICAO operator code（for ADS-B callsign lookup）
_IATA_TO_ICAO: dict[str, str] = {
    'AK':'AXM','FD':'AIQ','QZ':'AWQ','D7':'XAX','XT':'AWC','Z2':'APG',
    'XJ':'TAX','CI':'CAL','BR':'EVA','CX':'CPA','KA':'HDA','MH':'MAS',
    'SQ':'SIA','MI':'SLK','JL':'JAL','NH':'ANA','OZ':'AAR','KE':'KAL',
    'TG':'THA','PG':'BKP','GA':'GIA','PR':'PAL','VN':'HVN','VJ':'VJC',
    'TR':'TGW','IT':'TTW','B7':'UIA','JX':'SJX','5J':'CEB','2P':'GAP',
    'EK':'UAE','QR':'QTR','EY':'ETD','TK':'THY','LH':'DLH','AF':'AFR',
    'CA':'CCA','MU':'CES','CZ':'CSN','HU':'CHH','FM':'CSH','SC':'CDG',
    'JD':'CBJ','9C':'CQH','ZH':'CSZ','KN':'CUA','GS':'GTI',
    'OD':'MXD','LJ':'JNA','BX':'ABL','7C':'JJA','RS':'ASV','TW':'TWB',
    'HX':'HDA','RH':'DAE','GE':'TNA',
}

_fl_cache: dict = {}
_fl_lock  = threading.Lock()
_FL_TTL   = 30  # seconds

def _to_icao_callsign(iata_cs: str) -> str:
    """Convert IATA callsign (e.g. AK1510→AXM1510, CI113→CAL113)."""
    m = _re.match(r'^([A-Z][A-Z0-9]|[A-Z0-9][A-Z])(\d+[A-Z]?)$', iata_cs)
    if not m:
        return iata_cs
    iata, num = m.group(1), m.group(2)
    return _IATA_TO_ICAO.get(iata, iata) + num

@app.route("/api/flight/live")
def flight_live_api():
    callsign = request.args.get("cs", "").strip().upper().replace(" ", "")
    debug    = request.args.get("debug") == "1"
    force    = request.args.get("force") == "1"   # bypass cache for manual refresh
    if not callsign or len(callsign) > 12:
        return jsonify({"found": False, "error": "invalid"}), 400

    if not force:
        with _fl_lock:
            cached = _fl_cache.get(callsign)
            if cached and time.time() < cached.get("expires_at", 0):
                return jsonify(cached["data"])

    _dbg: list[str] = []  # debug log

    icao_cs  = _to_icao_callsign(callsign)
    data: dict | None = None
    _HDR = {"User-Agent": "TransportationTool/1.0"}

    # ── 1. adsb.lol — real ADS-B, ICAO callsign, free, fast ──
    try:
        r = _requests.get(
            f"https://api.adsb.lol/v2/callsign/{icao_cs}",
            timeout=5, headers=_HDR,
        )
        _dbg.append(f"adsb_lol:{r.status_code}")
        if r.ok:
            ac_list = (r.json() or {}).get("ac") or []
            _dbg.append(f"adsb_lol_ac:{len(ac_list)}")
            if ac_list:
                ac       = ac_list[0]
                alt_baro = ac.get("alt_baro")
                on_gnd   = alt_baro == "ground"
                alt_ft   = None if on_gnd else (
                    int(alt_baro) if isinstance(alt_baro, (int, float)) else None
                )
                vs = ac.get("baro_rate")
                data = {
                    "found":         True,
                    "source":        "adsb_lol",
                    "callsign":      (ac.get("flight") or "").strip(),
                    "lat":           ac.get("lat"),
                    "lon":           ac.get("lon"),
                    "altitude_ft":   alt_ft,
                    "heading":       ac.get("track"),
                    "ground_speed":  ac.get("gs"),
                    "vertical_speed":int(vs) if vs is not None else None,
                    "on_ground":     on_gnd,
                    "registration":  ac.get("r", ""),
                    "aircraft_code": ac.get("t", ""),
                }
    except Exception as e:
        _dbg.append(f"adsb_lol_err:{type(e).__name__}")

    # ── 2. OpenSky Network — ICAO callsign padded to 8 chars ──
    if not data:
        try:
            cs_padded = icao_cs.ljust(8)
            r = _requests.get(
                "https://opensky-network.org/api/states/all",
                params={"callsign": cs_padded}, timeout=8, headers=_HDR,
            )
            _dbg.append(f"opensky:{r.status_code}")
            if r.ok:
                states = (r.json() or {}).get("states") or []
                _dbg.append(f"opensky_states:{len(states)}")
                if states:
                    s = states[0]
                    data = {
                        "found":         True,
                        "source":        "opensky",
                        "icao24":        s[0] or "",
                        "callsign":      (s[1] or "").strip(),
                        "lat":           s[6], "lon": s[5],
                        "altitude_ft":   round(s[7] * 3.28084) if s[7] else None,
                        "on_ground":     bool(s[8]),
                        "ground_speed":  round(s[9] * 1.944) if s[9] else None,
                        "heading":       s[10],
                        "vertical_speed":s[11],
                    }
        except Exception as e:
            _dbg.append(f"opensky_err:{type(e).__name__}")

    # ── 3. FlightRadarAPI — unofficial ──
    if not data:
        try:
            from FlightRadarAPI import FlightRadar24API
            fr = FlightRadar24API()

            def _fl_to_data(fl, src):
                _is_d = isinstance(fl, dict)
                _g    = lambda k, d=None: (fl.get(k, d) if _is_d else getattr(fl, k, d))
                lat   = _g("latitude")
                lon   = _g("longitude")
                return {
                    "found": True, "source": src,
                    "lat": lat, "lon": lon,
                    "callsign":      _g("callsign",      callsign),
                    "altitude_ft":   _g("altitude"),
                    "heading":       _g("heading"),
                    "ground_speed":  _g("ground_speed"),
                    "vertical_speed":_g("vertical_speed"),
                    "on_ground":     bool(_g("on_ground", False)),
                    "registration":  _g("registration",  ""),
                    "aircraft_code": _g("aircraft_code", ""),
                } if (lat is not None and lon is not None) else None

            # Primary: get_flights by ICAO airline prefix → real-time positions
            prefix_m = _re.match(r'^([A-Z]{2,3})\d', icao_cs)
            if prefix_m:
                icao_pfx = prefix_m.group(1)
                try:
                    flights = fr.get_flights(airline=icao_pfx)
                    _dbg.append(f"fr24_total:{len(flights)}")
                    target = icao_cs.upper()
                    fl = next(
                        (f for f in flights
                         if (getattr(f, "callsign", "") or "").strip().upper() == target),
                        None
                    )
                    if fl:
                        d = _fl_to_data(fl, "fr24_gf")
                        _dbg.append(f"fr24_pos:{d['lat'] if d else 'null'},{d['lon'] if d else 'null'}")
                        data = d
                    else:
                        _dbg.append("fr24_no_match")
                except Exception as ge:
                    _dbg.append(f"fr24_gf_err:{type(ge).__name__}")

            # Fallback: search() — result is a dict with "detail" sub-dict containing lat/lon
            if not data:
                results = fr.search(callsign)
                live    = (results.get("live") if isinstance(results, dict) else results) or []
                _dbg.append(f"fr24_search:{len(live)}")
                if live:
                    fl     = live[0]
                    _is_d  = isinstance(fl, dict)
                    detail = fl.get("detail", {}) if _is_d else {}

                    # Path A: position is inside detail dict (most common for search results)
                    lat = detail.get("lat") or detail.get("latitude")
                    lon = detail.get("lon") or detail.get("lng") or detail.get("longitude")
                    _dbg.append(f"fr24_det:{lat},{lon}")

                    # Always try get_flight_details() via mock id to get trail + richer data
                    fl_id   = fl.get("id") if _is_d else getattr(fl, "id", None)
                    fdet    = None
                    trail_pts = []
                    if fl_id:
                        try:
                            class _FId:
                                def __init__(self, fid): self.id = fid
                            fdet = fr.get_flight_details(_FId(fl_id))
                            raw_trail = fdet.get("trail") or []
                            _dbg.append(f"fr24_trail:{len(raw_trail)}")
                            # trail is newest-first; reverse for chronological order
                            for pt in reversed(raw_trail[:120]):
                                p_lat = pt.get("lat")
                                p_lon = pt.get("lng") or pt.get("lon")
                                if p_lat is not None and p_lon is not None:
                                    trail_pts.append({"lat": p_lat, "lon": p_lon,
                                                      "alt": pt.get("alt"), "spd": pt.get("spd"),
                                                      "hd": pt.get("hd"), "ts": pt.get("ts")})
                            # Use most-recent trail point as current position if detail had none
                            if trail_pts and lat is None:
                                latest = trail_pts[-1]
                                lat, lon = latest["lat"], latest["lon"]
                        except Exception as de:
                            _dbg.append(f"fr24_det_err:{type(de).__name__}")

                    if lat is not None and lon is not None:
                        ac = (fdet.get("aircraft") or {}) if fdet else {}
                        data = {
                            "found":         True,
                            "source":        "fr24_det" if not trail_pts else "fr24_trail",
                            "lat":           lat, "lon": lon,
                            "altitude_ft":   detail.get("alt") or detail.get("altitude") or (trail_pts[-1].get("alt") if trail_pts else None),
                            "heading":       detail.get("course") or detail.get("heading") or (trail_pts[-1].get("hd") if trail_pts else None),
                            "ground_speed":  detail.get("speed") or detail.get("ground_speed") or (trail_pts[-1].get("spd") if trail_pts else None),
                            "vertical_speed":None,
                            "on_ground":     bool(detail.get("on_ground", False)),
                            "registration":  ac.get("registration", "") or detail.get("reg", ""),
                            "aircraft_code": (ac.get("model") or {}).get("code", "") or detail.get("type", ""),
                            "callsign":      detail.get("callsign", callsign),
                            "trail":         trail_pts,
                        }

        except Exception as e:
            _dbg.append(f"fr24_err:{type(e).__name__}")

    if not data:
        data = {"found": False}

    if debug:
        data = {**data, "_debug": {"callsign": callsign, "icao_cs": icao_cs, "log": _dbg}}

    with _fl_lock:
        _fl_cache[callsign] = {"data": data, "expires_at": time.time() + _FL_TTL}

    return jsonify(data)



# ──────────────────────────────────────────────
#  AA STAFF 推播：定時比對 Notion OIC 看板，有變動就用 Bark 推到手機
#  公司 Notion 只能讀公開頁面（沒有整合權限 → 不能用 Webhook），所以由外部排程每分鐘打
#  /api/push/check?token=...；狀態（上次看到的內容）存 Supabase user_configs。
#  環境變數：BARK_KEY（Bark 推播 key）、PUSH_CRON_TOKEN（排程呼叫用的密碼）
# ──────────────────────────────────────────────
_PUSH_STATE_KEY = "aa_push_state_v1"
_PUSH_FIELDS = [  # (欄位, 顯示名稱)：這些欄位變了才通知
    ("acft_reg", "REG"), ("gate", "GATE"), ("sta", "STA"), ("std", "STD"), ("eta", "ETA"),
    ("cgo", "CGO"), ("spcl", "SPCL"), ("gse", "GSE"), ("als", "ALS"), ("rmk", "RMK"), ("status", "Status"),
]
_PUSH_SUPA_KEY = "sb_publishable_5Gw7rYaKnI3_fzcNpLbmwA_h0CgB7Fv"  # 跟班表同步同一把公開 key


def _push_supa():
    url = os.environ.get("SUPABASE_URL", _SUPA_BASE)
    key = os.environ.get("SUPABASE_SERVICE_KEY") or _PUSH_SUPA_KEY
    return url, {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _push_state_load() -> "dict | None":
    url, hdr = _push_supa()
    try:
        r = _requests.get(f"{url}/rest/v1/user_configs?sync_key=eq.{_PUSH_STATE_KEY}&select=config",
                          headers=hdr, timeout=8)
        r.raise_for_status()
        rows = r.json()
        return (rows[0].get("config") or {}) if rows else {}
    except Exception as e:
        app.logger.error(f"_push_state_load: {e}")
        return None


def _push_state_save(state: dict) -> bool:
    url, hdr = _push_supa()
    try:
        r = _requests.post(f"{url}/rest/v1/user_configs",
                           headers={**hdr, "Prefer": "resolution=merge-duplicates,return=minimal"},
                           json={"sync_key": _PUSH_STATE_KEY, "config": state,
                                 "updated_at": _dt.now(_tz.utc).isoformat()},
                           timeout=8)
        return r.status_code < 300
    except Exception as e:
        app.logger.error(f"_push_state_save: {e}")
        return False


def _push_digest(notion_id: str) -> "dict | None":
    """OIC 頁面內容摘要：附件檔名＋文字簽章（只讀一次 loadPageChunk，不換簽名網址）"""
    space_id = _asiaair_get_space_id()
    if not space_id:
        return None
    try:
        r = _requests.post(
            f"https://{_ASIAAIR_NOTION_DOMAIN}/api/v3/loadPageChunk",
            headers={"x-notion-space-id": space_id},
            json={"pageId": notion_id, "limit": 100, "cursor": {"stack": []},
                  "chunkNumber": 0, "verticalColumns": False},
            timeout=10,
        )
        r.raise_for_status()
        blocks = r.json().get("recordMap", {}).get("block", {})
    except Exception as e:
        app.logger.error(f"_push_digest: {e}")
        return None
    root = blocks.get(notion_id, {}).get("value", {}).get("value", {})
    files, texts = {}, []
    for bid in root.get("content", []) or []:
        b = blocks.get(bid, {}).get("value", {}).get("value", {})
        t, props = b.get("type"), b.get("properties", {})
        if t in ("image", "file", "pdf"):
            source = _asiaair_plain_text(props.get("source", []))
            name = _asiaair_plain_text(props.get("title", [])) or source.split("?")[0].rsplit("/", 1)[-1] or t
            files[f"{bid}:{source}"] = _urlparse.unquote(name)
        elif t in ("text", "bulleted_list", "numbered_list", "to_do", "callout"):
            txt = _asiaair_plain_text(props.get("title", []))
            if txt.strip():
                texts.append(txt)
    return {"files": files, "text": hashlib.sha1("\n".join(texts).encode("utf-8")).hexdigest()[:12]}


def _push_bark(title: str, body: str, flight: str = "", sound: str = "bell", call: bool = False) -> bool:
    """所有推播統一用 bell；sound／call 只給 /api/push/test 試聽其他鈴聲用"""
    key = os.environ.get("BARK_KEY", "").strip()
    if not key:
        return False
    try:
        r = _requests.post(f"https://api.day.app/{key}",
                           json={"title": title, "body": body, "group": "AA STAFF",
                                 "level": "timeSensitive", "sound": sound, **({"call": "1"} if call else {}),
                                 # 通知左邊的大圖換成 AA STAFF 圖示（iOS 15 以上；右下角仍有小 Bark 標誌）
                                 "icon": os.environ.get("PUBLIC_BASE_URL", "https://transportationtool.vercel.app") + "/static/img/aa-staff-icon.png",
                                 # 點通知直接開 AA STAFF 的航班資訊頁（App 登記了 aastaff:// 網址）
                                 # 有航班就直接開到那班的需求與詳情（?open=班號）
                                 "url": "aastaff://open?path=" + _urlparse.quote(
                                     "/asia-airlines" + ("?open=" + _urlparse.quote(flight, safe="") if flight else ""),
                                     safe="")},
                           timeout=8)
        return r.status_code == 200
    except Exception as e:
        app.logger.error(f"_push_bark: {e}")
        return False


def _push_diff(flights: list, prev: dict, digests: dict) -> list:
    """比對這次和上次，回傳要推的 [(標題, 內容)]"""
    msgs = []
    for f in flights:
        nid, fl = f["notion_id"], f.get("flight", "")
        old = prev.get(nid)
        if old is None:
            parts = [x for x in (f.get("acft_reg"), f.get("gate") and f"GATE {f['gate']}",
                                 f.get("std") and f"STD {f['std']}") if x]
            msgs.append((f"新航班 {fl}", "・".join(parts) or "OIC 看板新增", fl))
            continue
        changes = []
        for k, label in _PUSH_FIELDS:
            a, b = (old.get(k) or "").strip(), (f.get(k) or "").strip()
            if a != b:
                changes.append(f"{label} {a or '—'} → {b or '—'}")
        d_new, d_old = digests.get(nid), old.get("digest")
        if d_new and d_old:
            added = [n for s, n in d_new["files"].items() if s not in d_old.get("files", {})]
            if added:
                changes.append("新附件：" + "、".join(added))
            elif d_new["text"] != d_old.get("text") or len(d_new["files"]) != len(d_old.get("files", {})):
                changes.append("頁面內容更新")
        if changes:
            msgs.append((f"{fl} 更新", "\n".join(changes), fl))
    return msgs


def _push_hm(ts) -> str:
    return _dt.fromtimestamp(ts, _tz(_td(hours=8))).strftime("%H:%M") if ts else "—"


def _push_departures(flights: list, prev: dict, today: str, late_skip_all: bool = False) -> tuple:
    """進港航班有沒有從出發地起飛、是不是剩 30 分鐘落地（FR24）。
    回傳 ({notion_id: (標題, 內容) 或 None}, {notion_id: ((標題, 內容) 或 None, 已推過的門檻)})；None = 只記錄不推。
    只查起飛和落地門檻都還沒記錄完、且 STA 在前 10 小時到後 2 小時之間的航班，省 FR24 請求。"""
    now, todo = time.time(), []
    for f in flights:
        nid = f["notion_id"]
        if prev.get(nid, {}).get("departed") and set(_near_done(prev.get(nid, {}))) >= set(_PUSH_NEAR):
            continue
        target = _ls_sta_ts(today, f.get("sta", ""))
        if target is None or not (target - 10 * 3600 <= now <= target + 2 * 3600):
            continue
        no = (f.get("flight") or "").split("/")[0].strip().upper()
        if _re.match(r"^[A-Z0-9]{2}\d{1,4}[A-Z]?$", no):
            todo.append((nid, no, target))
    if not todo:
        return {}, {}
    gate_of = {f["notion_id"]: f.get("gate", "") for f in flights}
    with ThreadPoolExecutor(max_workers=6) as pool:
        legs_by_no = dict(zip([t[1] for t in todo], pool.map(_fr24_tpe_legs, [t[1] for t in todo])))
    out, near = {}, {}
    for nid, no, target in todo:
        legs = [l for l in (legs_by_no.get(no) or []) if l.get("sta")]
        leg = min(legs, key=lambda l: abs(l["sta"] - target), default=None)
        if not leg or abs(leg["sta"] - target) > 6 * 3600 or not leg.get("atd"):
            continue
        old = prev.get(nid, {})
        if not old.get("departed"):
            # 起飛很久之後才釘選（或閒置後剛恢復檢查）的，不補推
            if now - leg["atd"] > 30 * 60 and (nid in prev or late_skip_all):
                out[nid] = None
            else:
                eta = leg.get("eta") or leg.get("sta")
                out[nid] = (f"{no} 已起飛",
                            f"{leg.get('origin') or '?'} → TPE・ATD {_push_hm(leg['atd'])}・ETA {_push_hm(eta)}")
        # 剩 30／20／10 分鐘落地各推一次：只用 FR24 真的有的 ETA（不拿表定代替）
        # 一次跨過好幾個門檻（例如晚釘選、ETA 突然提早）只推最近的那個；已落地或過了 ETA 就只記錄不推
        done = _near_done(old)
        if set(done) < set(_PUSH_NEAR):
            eta = leg.get("eta")
            if leg.get("ata") or (eta and eta <= now):
                near[nid] = (None, list(_PUSH_NEAR))
            elif eta:
                left = (eta - now) / 60
                hit = [t for t in _PUSH_NEAR if left <= t and t not in done]
                if hit:
                    gate = gate_of.get(nid)
                    near[nid] = ((f"{no} {max(1, round(left))} 分鐘後落地",
                                  "・".join(x for x in (f"ETA {_push_hm(eta)}", gate and f"GATE {gate}",
                                                        f"{leg.get('origin') or '?'} → TPE") if x)),
                                 sorted(set(done) | {t for t in _PUSH_NEAR if left <= t}, reverse=True))
    return out, near


_PUSH_NEAR = (30, 20, 10)   # 剩幾分鐘落地要推


def _near_done(rec: dict) -> list:
    """已推過的落地門檻；舊版存的 near=True 代表 30 分鐘推過了"""
    v = rec.get("near")
    return [30] if v is True else list(v or [])


def _push_unpin_done(flights: list, pins: set, today: str) -> list:
    """Status 變 Done 的航班自動取消釘選，回傳被取消的班號（同班號有多筆時，全部 Done 才取消）"""
    active = {f.get("flight") for f in flights if f.get("status") != "Done"}
    done = {f.get("flight") for f in flights if f.get("status") == "Done"} & pins - active
    if not done:
        return []
    # 寫入前重讀，免得蓋掉這段期間頁面上剛按的釘選
    data = _kv_get("asiaair:pins:asiaair_default_v1")
    if isinstance(data, dict) and data.get("date") == today:
        _kv_set("asiaair:pins:asiaair_default_v1",
                {"date": today, "flights": [x for x in data.get("flights", []) if x not in done]})
    return sorted(done)


@app.route("/api/push/check")
def push_check():
    token = os.environ.get("PUSH_CRON_TOKEN", "")
    if not token or not hmac.compare_digest(request.args.get("token", ""), token):
        return jsonify({"error": "unauthorized"}), 401
    dry = request.args.get("dry") == "1"
    today = _asiaair_today()

    # 只推「亞洲航空航班資訊」頁釘選的航班（釘選每天一份，存 KV asiaair:pins:asiaair_default_v1）。
    # 沒釘選就不抓 Notion、不動狀態，省 Vercel CPU（頁面打開時自己會刷新）
    pin_data = _kv_get("asiaair:pins:asiaair_default_v1")
    pins = set(pin_data.get("flights", [])) if isinstance(pin_data, dict) and pin_data.get("date") == today else set()
    if not pins:
        return jsonify({"ok": True, "date": today, "idle": True, "pinned": []})

    flights, ok = _asiaair_fetch(today)
    if not ok or flights is None:
        return jsonify({"ok": False, "error": "notion"}), 503
    state = _push_state_load()
    if state is None:
        return jsonify({"ok": False, "error": "state"}), 503

    first_run = state.get("date") != today
    prev = {} if first_run else state.get("flights", {})
    # 閒置（沒釘選而跳過）超過 5 分鐘後再開始：這輪只重建欄位比對基準、不推欄位變動，
    # 避免跳過期間的變動一次全推；起飛／落地倒數看 FR24 即時狀態，照常推
    baseline = first_run or time.time() - state.get("at", 0) > 5 * 60

    # 只有頁面被編輯過（或第一次看到且有內容）才讀內容摘要，省 Notion 請求
    need = [f["notion_id"] for f in flights if f.get("has_detail") and (
        f["notion_id"] not in prev or prev[f["notion_id"]].get("edited") != f.get("edited")
        or "digest" not in prev[f["notion_id"]])]
    digests = {}
    if need:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for nid, d in zip(need, pool.map(_push_digest, need)):
                if d is not None:
                    digests[nid] = d

    # 狀態仍記錄全部航班，之後才釘選的航班不會把之前的變動一次補推
    pinned = [f for f in flights if f.get("flight") in pins]
    departed, near = _push_departures(pinned, prev, today, late_skip_all=baseline)
    fl_of = {f["notion_id"]: f.get("flight", "") for f in pinned}
    msgs = ([] if baseline else _push_diff(pinned, prev, digests)) + \
        [(m[0], m[1], fl_of.get(nid, "")) for nid, m in departed.items() if m] + \
        [(m[0][0], m[0][1], fl_of.get(nid, "")) for nid, m in near.items() if m[0]]
    sent = 0
    if not dry:
        for title, body, fl in msgs:
            sent += _push_bark(title, body, fl)

    new_flights = {}
    for f in flights:
        nid = f["notion_id"]
        rec = {k: f.get(k, "") for k, _ in _PUSH_FIELDS}
        rec["edited"] = f.get("edited")
        digest = digests.get(nid) or prev.get(nid, {}).get("digest")
        if digest:
            rec["digest"] = digest
        if nid in departed or prev.get(nid, {}).get("departed"):
            rec["departed"] = True
        done = near[nid][1] if nid in near else _near_done(prev.get(nid, {}))
        if done:
            rec["near"] = done
        new_flights[nid] = rec
    if not dry:
        _push_state_save({"date": today, "at": time.time(), "flights": new_flights})
    # 放在推播之後：最後一則「Status → Done」要先推出去才取消釘選
    unpinned = [] if dry else _push_unpin_done(flights, pins, today)
    return jsonify({"ok": True, "date": today, "first_run": first_run, "baseline": baseline, "flights": len(flights),
                    "pinned": sorted(pins), "unpinned": unpinned,
                    "digests": len(digests), "messages": [{"title": t, "body": b, "flight": fl} for t, b, fl in msgs],
                    "sent": sent, "dry": dry})


@app.route("/api/fr24/track")
def fr24_track():
    """主機每 2 分鐘呼叫：該到的亞航班機沒人開頁面也追著，落地後才有 LANDED 時間。沒班機的時段不打 FR24。"""
    token = os.environ.get("PUSH_CRON_TOKEN", "")
    if not token or not hmac.compare_digest(request.args.get("token", ""), token):
        return jsonify({"error": "unauthorized"}), 401
    if os.environ.get("FR24_SOURCE") != "live":
        return jsonify({"ok": True, "idle": True})
    now = time.time()
    if now >= _fr24_due_cache.get("expires_at", 0):   # 航班清單 20 分鐘讀一次 Notion 就夠
        due, today = [], _dt.now(_tz(_td(hours=8)))
        for day in (0, 1):   # 隔天凌晨到的班，今晚就起飛了
            date_str = (today + _td(days=day)).strftime("%Y-%m-%d")
            for f in (_asiaair_fetch(date_str)[0] or []):
                no, ts = (f.get("flight") or "").split("/")[0].strip().upper(), _ls_sta_ts(date_str, f.get("sta", ""))
                if ts and no[:2] in _FR24_ICAO:
                    due.append((no, ts))
        _fr24_due_cache.update(due=due, expires_at=now + (1200 if due else 120))
    todo = sorted({no for no, ts in _fr24_due_cache["due"] if abs(ts - now) < 6 * 3600
                   and not any(abs(l["sta"] - ts) < 6 * 3600 for l in _fr24_landed_legs(no))})
    legs = {no: _fr24_tpe_legs(no) for no in todo}
    return jsonify({"ok": all(v is not None for v in legs.values()), "tracking": todo,
                    "airborne": [no for no, v in legs.items() if any(not l["ata"] for l in v or [])]})


_fr24_due_cache: dict = {}


@app.route("/api/push/test")
def push_test():
    token = os.environ.get("PUSH_CRON_TOKEN", "")
    if not token or not hmac.compare_digest(request.args.get("token", ""), token):
        return jsonify({"error": "unauthorized"}), 401
    fl = request.args.get("flight", "").strip()[:32]   # &flight=AK177/177：測試點通知開到該班詳情
    snd = request.args.get("sound", "bell").strip()[:40] or "bell"   # &sound=alarm&call=1：試聽鈴聲
    ok = _push_bark(f"AA STAFF 推播測試 {fl}".strip(), "點這則會開到該班的需求與詳情" if fl else "收到這則就代表推播設定成功",
                    fl, snd, request.args.get("call") == "1")
    return jsonify({"ok": ok, "bark_key_set": bool(os.environ.get("BARK_KEY"))})

# ── 簽證查詢（資料來自 TravelDoc 公開網站，自己的頁面 /visa 顯示）──────────────────
# TravelDoc 沒有公開 API：先 GET 首頁拿表單驗證碼，再 POST 表單，結果是 HTML，解析手機版區塊。
# 使用者個人低頻查詢（一天不到 10 次）；每次都即時查，伺服器只轉送、不存結果。
from html.parser import HTMLParser

_TD_BASE = "https://www.traveldoc.aero"
_TD_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1")
# 我們在 TPE 有飛的航點（依 Flight Schedule 的航線），簽證頁的快選；其他地方用搜尋
_VISA_DESTS = {"KUL": "Kuala Lumpur", "BKI": "Kota Kinabalu", "DMK": "Bangkok", "CNX": "Chiang Mai",
               "MNL": "Manila", "KIX": "Osaka", "FUK": "Fukuoka", "OKA": "Okinawa", "CTS": "Sapporo"}


class _TDParser(HTMLParser):
    """TravelDoc 結果頁（手機版區塊）→ 依序的片段：heading／pill／sub／info"""
    SKIP = ("IVisa", "Breeze", "Affiliate")
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.out, self.cur, self.skip = [], [], None, 0
    NOPUSH = ("br", "img", "svg", "path", "input", "meta", "link", "hr", "g", "circle", "rect", "polygon", "use")
    def handle_starttag(self, tag, attrs):
        if tag in self.NOPUSH:
            if tag == "br" and self.cur: self.cur["text"] += "\n"
            return
        cls = dict(attrs).get("class", "") or ""
        role = None
        if any(k in cls for k in self.SKIP) or tag in ("script", "style"):
            self.skip += 1; role = "skip"
        elif not self.skip and self.cur is None:
            if "DetailHeading" in cls: role = "heading"
            elif tag == "button" and "button-Solid-" in cls:
                role = "pill"; color = _re.search(r"button-Solid-(\w+?)-", cls)
            elif tag == "button" and "button-pill-border" in cls and "active" not in cls: role = "value"
            elif "SearchResultsDetailSubHeading" in cls: role = "sub"
            elif "SearchResultsDetailInfo" in cls: role = "info"
            if role:
                self.cur = {"type": role, "text": "", "depth": len(self.stack) + 1}
                if role == "pill": self.cur["color"] = (color.group(1).lower() if color else "")
        if self.cur and tag in ("p", "li", "div", "ol", "ul") and self.cur["text"] and not self.cur["text"].endswith("\n"):
            self.cur["text"] += "\n"
        if self.cur and tag == "li": self.cur["text"] += "• "
        self.stack.append((tag, role))
    def handle_endtag(self, tag):
        if tag in self.NOPUSH or not any(t == tag for t, _ in self.stack):
            return
        while self.stack:
            t, role = self.stack.pop()
            if role == "skip": self.skip -= 1
            if self.cur and len(self.stack) < self.cur["depth"]:
                txt = _re.sub(r"[ \t\r\f\v]+", " ", self.cur["text"])
                txt = "\n".join(l.strip() for l in txt.split("\n") if l.strip())
                if txt: self.out.append({**self.cur, "text": txt})
                self.cur = None
            if t == tag: break
    def handle_data(self, data):
        if self.cur is not None and not self.skip:
            self.cur["text"] += data

def _td_parse(html: str):
    """TravelDoc 結果頁 → [{title, pills:[{text,color}], items:[{title,text}], passport:[{label,value}]}]"""
    i = html.find('id="MobiledestinationMessage"'); j = html.find('id="MobiletranstMessage"')
    if i < 0: return None
    p = _TDParser(); p.feed(html[html.rfind("<", 0, i): j if j > 0 else None])
    sections, sec, pending = [], None, None
    for b in p.out:
        if b["type"] == "heading":
            sec = {"title": b["text"], "pills": [], "items": []}; sections.append(sec); pending = None
        elif sec is None: continue
        elif b["type"] == "pill": sec["pills"].append({"text": b["text"], "color": b.get("color", "")})
        elif b["type"] == "sub" and _re.search(r"Passport Requirements|文件類型|護照要求", b["text"]):   # 中文版標題是「{文件類型｝需求」
            pp = []; sec["passport"] = pp; pending = None
        elif b["type"] == "sub" and sec.get("passport") is not None and pending is None:
            pp = sec["passport"]
            if pp and "value" not in pp[-1]: pp[-1]["value"] = b["text"]
            else: pp.append({"label": b["text"]})
        elif b["type"] == "sub":
            pending = {"title": b["text"], "text": ""}; sec["items"].append(pending)
        elif b["type"] in ("info", "value") and pending is not None:
            pending["text"] = (pending["text"] + "\n" + b["text"]).strip()
    ad = _re.compile(r"breezesim|e-SIM from Breeze|iVisa", _re.I)
    for s in sections:   # 沒內容的小標、廣告（eSIM、代辦簽證）拿掉
        s["items"] = [it for it in s["items"] if it["text"] and not ad.search(it["text"])]
        s["passport"] = [x for x in s.get("passport") or [] if x.get("value")]
    return sections



_ZH_COUNTRY = {"MYS": "馬來西亞", "THA": "泰國", "PHL": "菲律賓", "JPN": "日本", "KOR": "韓國", "TWN": "台灣",
               "CHN": "中國", "HKG": "香港", "MAC": "澳門", "SGP": "新加坡", "IDN": "印尼", "VNM": "越南",
               "KHM": "柬埔寨", "MMR": "緬甸", "LAO": "寮國", "BRN": "汶萊", "IND": "印度", "AUS": "澳洲",
               "NZL": "紐西蘭", "USA": "美國", "CAN": "加拿大", "GBR": "英國", "MDV": "馬爾地夫", "NPL": "尼泊爾",
               "LKA": "斯里蘭卡", "BGD": "孟加拉", "PAK": "巴基斯坦", "ARE": "阿聯", "SAU": "沙烏地阿拉伯", "TUR": "土耳其"}


def _td_country_name(dest: str, lang: str) -> str:
    """目的地所屬國家的名稱（英文或繁中）。TravelDoc 結果裡的國家名會沿用別人上一次查詢的語言
    （英文版也可能出現「馬來西亞」），拿這個名字蓋回去"""
    def find(q, culture):
        try:
            rows = _requests.get(_TD_BASE + "/api/ExploreAPI/GetLocationsAsync",
                                 params={"searchText": q, "culture": culture},
                                 headers={"User-Agent": _TD_UA}, timeout=8).json()
        except Exception:
            return None
        return next((x for x in rows if x.get("locationCode") == q), None)
    code = dest.split(",")[-1]
    row = find(code, "en-GB")
    if not row:
        return ""
    if lang != "zh":
        return row.get("countryDescription") or ""
    icao = row.get("countryIcao") or code
    if icao in _ZH_COUNTRY:   # TravelDoc 的繁中國名有時是簡體，常見的自己對照
        return _ZH_COUNTRY[icao]
    zh = find(icao, "zh-Hant")   # 機場查中文還是英文國名，要用國家碼再查一次
    return (zh or {}).get("countryDescription") or row.get("countryDescription") or ""


def _td_fix_country(data: dict, name: str) -> None:
    if not name:
        return
    for sec in data["sections"]:
        sec["title"] = _re.sub(r"^(Can you travel to ).+?\?$", lambda m: f"{m.group(1)}{name}?", sec["title"])
    for pp in data["passport"]:
        pp["value"] = _re.sub(r"((?:arrival|stay|departure) (?:in|from) ).+$", lambda m: m.group(1) + name, pp["value"],
                              flags=_re.I)


def _td_check(nat: str, dest: str, lang: str = "en"):
    """國籍（ICAO 三碼）從 TPE 飛 dest 的入境規定；dest 是 TravelDoc 的地點值
    （機場「4,KIX」、國家「JPN」）；失敗回 None"""
    s = _requests.Session()
    s.headers["User-Agent"] = _TD_UA
    path = "/zh/" if lang == "zh" else "/"   # 中文版（繁體）：首頁和送出都走 /zh/，結果就是中文
    home = s.get(_TD_BASE + path, timeout=20).text
    tok = _re.findall(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', home)
    uf = _re.findall(r'name="ufprt"[^>]*value="([^"]+)"', home)
    if not tok or not uf:
        return None
    form = {"DocumentType": "Passport", "Nationality": nat, "TravelingFrom": "TWN",   # 出發地要用國家碼（填機場 4,TPE 會被導到錯誤頁）
            "TravelingTo": dest, "__RequestVerificationToken": tok[0], "ufprt": uf[-1]}
    r = s.post(_TD_BASE + path, files={k: (None, v) for k, v in form.items()}, timeout=30)
    if r.status_code != 200:
        return None
    sections = _td_parse(r.text)
    if not sections:
        return None
    first = sections[0]
    verdict = first["pills"][0] if first["pills"] else {"text": "", "color": ""}
    visa_txt = next((i["text"] for i in first["items"] if i["title"].lower().startswith(("visa", "簽證"))), "")
    stay = _re.search(r"Maximum stay of ([^.]+)", visa_txt) or _re.search(r"最長停留\s*([^。]+)", visa_txt)
    return {"verdict": verdict["text"], "color": verdict["color"], "stay": stay.group(1) if stay else "",
            "passport": first.get("passport", []), "sections": sections}


@app.route("/visa")
def visa_page():
    """AA STAFF：簽證查詢（自己的頁面，資料來自 TravelDoc）"""
    return render_template("visa.html", dests=_VISA_DESTS)


@app.route("/api/visa/nationalities")
def visa_nationalities_api():
    q = request.args.get("q", "").strip()[:40]
    if len(q) < 2:
        return jsonify([])
    try:
        rows = []
        for culture in (("zh-Hant", "en-GB") if request.args.get("lang") == "zh" else ("en-GB",)):
            r = _requests.get(_TD_BASE + "/api/ExploreAPI/GetNationalitiesAsync",
                              params={"searchText": q, "culture": culture},
                              headers={"User-Agent": _TD_UA}, timeout=10)
            rows = r.json() if r.status_code == 200 else []
            if rows:
                break
    except Exception:
        rows = []
    return jsonify([{"code": x.get("countryIcao"), "name": x.get("countryDescription")}
                    for x in rows if x.get("countryIcao")][:12])


@app.route("/api/visa/locations")
def visa_locations_api():
    """目的地搜尋：轉 TravelDoc 的 GetLocationsAsync，只留國家（type 3）和機場（type 4）"""
    q = request.args.get("q", "").strip()[:40]
    if len(q) < 2:
        return jsonify([])
    try:
        rows = []
        for culture in (("zh-Hant", "en-GB") if request.args.get("lang") == "zh" else ("en-GB",)):
            r = _requests.get(_TD_BASE + "/api/ExploreAPI/GetLocationsAsync",
                              params={"searchText": q, "culture": culture},
                              headers={"User-Agent": _TD_UA}, timeout=10)
            rows = r.json() if r.status_code == 200 else []
            if rows:
                break
    except Exception:
        rows = []
    out = []
    for x in rows:
        code, t = x.get("locationCode"), x.get("type")
        if not code or t not in (3, 4):
            continue
        out.append({"value": code if t == 3 else f"4,{code}", "code": code,
                    "name": x.get("locationDescription") or code,
                    "country": x.get("countryDescription") if t == 4 else ""})
    return jsonify(out[:12])


@app.route("/api/visa/check")
def visa_check_api():
    """每次查詢都即時轉給 TravelDoc（瀏覽器不能直接查：對方沒開 CORS，還要先拿表單驗證碼），
    伺服器只當中繼、不存任何結果"""
    nat = request.args.get("nat", "").strip().upper()
    dest = request.args.get("to", "").strip().upper()
    if dest in _VISA_DESTS:
        dest = f"4,{dest}"
    if not _re.fullmatch(r"[A-Z]{1,3}", nat) or not _re.fullmatch(r"(\d,)?[A-Z0-9]{3}", dest):
        return jsonify({"error": "國籍或目的地不正確"}), 400
    try:
        lang = "zh" if request.args.get("lang") == "zh" else "en"
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_name = pool.submit(_td_country_name, dest, lang)
            data = _td_check(nat, dest, lang)
            if data:
                _td_fix_country(data, fut_name.result())
    except Exception as e:
        app.logger.error(f"visa_check: {e}")
        data = None
    if not data:
        return jsonify({"error": "TravelDoc 暫時查不到，請稍後再試"}), 502
    return jsonify({**data, "checked_at": time.time()})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5566))
    print(f"啟動中，請開啟 http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
