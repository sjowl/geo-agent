import os
import re
import json
import threading
import tempfile
import requests
import pandas as pd
from dotenv import load_dotenv
from pathlib import Path

# 根目录
BASE_DIR = Path(__file__).parent.parent
env_path = BASE_DIR / ".env"
load_dotenv(dotenv_path=env_path, override=True)

# 兼容：.env 中实际键名为 AMAP_KEY（core/agent.py 也使用它），保留旧名 GAODE_KEY 优先读取
AMAP_KEY = os.getenv("GAODE_KEY") or os.getenv("AMAP_KEY")
QWEATHER_KEY = os.getenv("QWEATHER_KEY")
QWEATHER_HOST = os.getenv("QWEATHER_HOST")

# 记忆文件路径，Path安全拼接
MEMORY_PATH = BASE_DIR / "memory.json"
DEFAULT_MEMORY = {
    "physical": {
        "can_climb": True,
        "walk_level": "normal",
        "motion_sickness": False
    },
    "preference": {
        "like_poi_type": ["美食","人文"],
        "dislike_poi_type": [],
        "dislike_food": [],
        "favor_style": []
    },
    "budget": {
        "daily_max": None
    },
    "companion": "alone",
    "history_note": ""
}

# memory.json 并发保护：进程内线程锁 + 临时文件原子替换（os.replace 同盘原子）。
# 解决验收遗留项「memory.json 并发写无锁」：并发请求下不再出现半份 JSON / 写坏文件。
# 说明：锁是进程内的，多进程部署（uvicorn --workers N）仍需外部机制；当前部署为单进程，够用。
_MEMORY_LOCK = threading.RLock()

def load_memory():
    with _MEMORY_LOCK:
        if os.path.exists(MEMORY_PATH):
            with open(MEMORY_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    return DEFAULT_MEMORY

def save_memory(mem):
    # 原子写：先写同目录临时文件，再 os.replace 覆盖目标文件。
    # 任一时刻读到的都是完整 JSON；写入中途崩溃也不会留下半份文件。
    with _MEMORY_LOCK:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(MEMORY_PATH.parent), prefix=".memory_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(mem, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, str(MEMORY_PATH))
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

#高德工具函数
def get_route(origin: str, destination: str, mode: str = "driving") -> dict:
    """
    高德路径规划
    Args:
        origin: 起点地名，例如延吉西站
        destination: 终点地名
        mode: 出行方式：driving驾车，walking步行，transit公交
    Return:
        dict: 路线结构化结果，包含text、duration_hour
    """
    url = "https://restapi.amap.com/v3/direction/" + mode
    params = {
        "key": AMAP_KEY,
        "origin": origin,
        "destination": destination,
        "city": "延吉",
        "output": "json"
    }
    try:
        resp = requests.get(url, params=params, timeout=8).json()
    except Exception as e:
        return {"error": f"请求异常：{str(e)}"}
    if resp["status"] != "1":
        return {"error": "路线查询失败"}
    path = resp["route"]["paths"][0]
    duration = int(path["duration"]) / 3600
    distance = float(path["distance"]) / 1000
    res_text = f"距离：{distance:.2f}km，预计耗时：{duration:.2f}小时。路线详情：{path['steps']}"
    return {
        "text": res_text,
        "duration_hour": duration,
        "origin_city": "延吉",
        "dest_city": "延吉"
    }

def search_nearby(location: str, keyword: str, radius: int = 3000) -> str:
    """
    周边搜索
    Args:
        location: 【重点！这里是经纬度字符串 lon,lat，不是地名】
        keyword: 搜索词：美食/酒店/景点
        radius: 搜索半径，单位米
    """
    url = "https://restapi.amap.com/v3/place/around"
    params = {
        "key": AMAP_KEY,
        "location": location,
        "keywords": keyword,
        "radius": radius,
        "output": "json"
    }
    try:
        resp = requests.get(url, params=params, timeout=8).json()
    except Exception as e:
        return f"周边请求异常：{str(e)}"
    if resp["status"] != "1":
        return "周边查询失败"
    pois = resp["pois"]
    out = ""
    for p in pois[:5]:
        out += f"{p['name']} | 地址：{p['address']} | 评分：{p.get('biz_ext',{}).get('rating','无')}\n"
    return out

def search_realtime_amap(keyword: str, city: str = "延吉") -> str:
    """当本地知识库查不到某地点，或者需要查具体分店、准确距离时，调用高德地图实时搜索。"""
    url = f"https://restapi.amap.com/v3/place/text?key={AMAP_KEY}&keywords={keyword}&city={city}&extensions=all"
    try:
        res = requests.get(url, timeout=8).json()
    except Exception as e:
        return f"高德搜索异常：{str(e)}"
    if res.get("status") == "1" and res.get("pois"):
        pois = res["pois"][:3]
        results = []
        for poi in pois:
            results.append(f"店名:{poi['name']}, 地址:{poi['address']}, 距离市中心:{poi['distance']}米")
        return "\n".join(results)
    return "高德地图也没有查到该地点。"


def _amap_map_url(location: str, name: str = "") -> str:
    """根据经纬度生成高德网页地图链接；location 格式为 lon,lat。"""
    if not location:
        return ""
    # 高德嵌入地图：lng,lat 中心点，z=16 适合市级景区/院校尺度
    url = f"https://uri.amap.com/marker?position={location}&name={requests.utils.quote(name)}"
    return url


def locate_poi(keyword: str, city: str = "延吉") -> dict:
    """
    单点地点定位：处理“XX在哪、XX位置、XX地址”这类问题。

    返回结构化结果：
    {"found": bool, "name": str, "address": str, "location": "lon,lat",
     "map_url": str, "text": str, "error": str}
    失败时 found=False，并在 error / text 中说明原因。
    """
    if not keyword or not str(keyword).strip():
        return {"found": False, "name": "", "address": "", "location": "",
                "map_url": "", "text": "未识别到要查询的地点。", "error": "empty_keyword"}

    if not AMAP_KEY:
        return {"found": False, "name": keyword, "address": "", "location": "",
                "map_url": "", "text": "缺少高德地图 Key，无法定位地点。", "error": "missing_key"}

    url = "https://restapi.amap.com/v3/place/text"
    params = {
        "key": AMAP_KEY,
        "keywords": keyword,
        "city": city,
        "citylimit": "true",
        "extensions": "all",
        "offset": 5,
        "page": 1,
    }
    try:
        resp = requests.get(url, params=params, timeout=8)
        res = resp.json()
    except Exception as e:
        return {"found": False, "name": keyword, "address": "", "location": "",
                "map_url": "", "text": f"高德定位请求异常：{str(e)}", "error": str(e)}

    if res.get("status") != "1" or not res.get("pois"):
        return {"found": False, "name": keyword, "address": "", "location": "",
                "map_url": "", "text": f"高德地图未查到「{keyword}」的具体位置。", "error": res.get("info", "poi_not_found")}

    poi = res["pois"][0]
    location = poi.get("location", "")
    name = poi.get("name", keyword)
    address = poi.get("address", "")
    map_url = _amap_map_url(location, name)

    # 新增：extensions=all 时高德会在 biz_ext 里返回评分(rating)与人均(cost)，
    # 之前只取了名称/地址，导致“人均多少钱/评分”这类追问即使定位成功也答不出来。
    biz_ext = poi.get("biz_ext", {}) or {}
    rating = biz_ext.get("rating") or ""
    cost = biz_ext.get("cost") or ""
    # 人均字段高德可能返回 "60.00" / "¥60" / "60元" 等，统一做轻量清洗，保留原始可读值
    cost_text = ""
    if cost not in ("", None):
        cost_text = str(cost).strip()
        if not any(ch in cost_text for ch in ("元", "¥", "￥")):
            cost_text = f"约{cost_text}元/人"
    rating_text = f"评分 {rating}" if rating not in ("", None) else ""

    text = f"「{name}」位于 {city}，地址：{address}。" if address else f"「{name}」位于 {city}。"
    # 把评分/人均拼进回答文本，answer_node 在定位成功时会直接使用该文本回复
    extra = []
    if rating_text:
        extra.append(rating_text)
    if cost_text:
        extra.append(f"人均：{cost_text}")
    if extra:
        text += "（" + "，".join(extra) + "）"

    return {
        "found": True,
        "name": name,
        "address": address,
        "location": location,
        "map_url": map_url,
        # 新增结构化字段，供后续扩展（前端/评测可直接读取）
        "rating": rating,
        "cost": cost,
        "text": text,
        "error": "",
    }

#天气工具
def get_weather(date: str | None):
    """查询延吉天气 date格式：2026-11-15
    如果date为None，自动返回失败
    """
    if not date:
        return {"status":"fail", "msg":"未识别到查询日期"}
    if not QWEATHER_KEY or not QWEATHER_HOST:
        return {"status":"fail", "msg":"缺少和风天气配置，请检查.env"}
    url = f"https://{QWEATHER_HOST}/v7/weather/3d?location=101080801&key={QWEATHER_KEY}"
    try:
        resp = requests.get(url, timeout=10)
        data = resp.json()
        if data["code"] != "200":
            return {"status":"fail", "msg":f"天气查询失败，code:{data['code']}"}
        for day in data["daily"]:
            if day["fxDate"] == date:
                return {
                    "date": day["fxDate"],
                    "text_day": day["textDay"],
                    "temp_max": day["tempMax"],
                    "temp_min": day["tempMin"],
                    "is_rain": "雨" in day["textDay"]
                }
        return {"status":"fail", "msg":"没有找到该日期天气"}
    except Exception as e:
        return {"status":"fail", "msg":f"网络异常：{str(e)}"}

#高德距离工具,给预算、时序规划复用
def get_gao_distance(lon1,lat1,lon2,lat2):
    if not AMAP_KEY:
        return 999
    url = f"https://restapi.amap.com/v3/distance?origins={lon1},{lat1}&destination={lon2},{lat2}&key={AMAP_KEY}&type=0"
    try:
        res = requests.get(url,timeout=10).json()
    except:
        return 999
    if res["status"] == "1":
        return float(res["results"][0]["distance"]) / 1000
    return 999

#预算计算工具
def calc_total_cost(poi_name_list:list, start_lon:float, start_lat:float, person_num:int=1):
    taxi_per_km = 2.8
    total_taxi = 0.0
    total_food = 0.0
    csv_path = BASE_DIR / "data" / "data" / "poi_with_geo.csv"
    if not csv_path.exists():
        return 0
    df = pd.read_csv(csv_path)
    for name in poi_name_list:
        row = df[df["name"] == name]
        if len(row) == 0:
            continue
        row = row.iloc[0]
        if not pd.isna(row["cost"]):
            total_food += float(row["cost"]) * person_num
        dist = get_gao_distance(start_lon, start_lat, float(row["lon"]), float(row["lat"]))
        total_taxi += dist * taxi_per_km
    return round(total_food + total_taxi, 2)

#时序规划工具
def get_poi_stay_info(poi_name_list):
    csv_path = BASE_DIR / "data" / "data" / "poi_with_geo.csv"
    if not csv_path.exists():
        return []
    df = pd.read_csv(csv_path)
    out = []
    for name in poi_name_list:
        row = df[df["name"] == name]
        if len(row) ==0:continue
        row = row.iloc[0]
        # 容错：当前 poi_with_geo.csv 可能没有 stay_time 列；缺列 / 空值 / 非数字一律回退 60 分钟
        stay_raw = row.get("stay_time")
        try:
            stay_min = int(stay_raw) if pd.notna(stay_raw) else 60
        except (TypeError, ValueError):
            stay_min = 60
        out.append({
            "name": name,
            "stay_min": stay_min,
            "lon": row["lon"],
            "lat": row["lat"]
        })
    return out


# ======================================================================
# 模块 5：JSON 安全解析（正则清洗 Markdown + try-except 兜底）
# ======================================================================
def safe_parse_json(text, default=None):
    """
    安全解析 LLM 输出的 JSON。

    解决问题：大模型经常在 JSON 外面包一层 ```json ... ``` 代码块，
    或前后带多余说明文字，直接 json.loads 会抛异常导致流程中断。

    处理顺序：
      1) 去掉 ```json / ``` 标记；
      2) 直接 json.loads；
      3) 失败则截取第一个 { 到最后一个 }（或 [ 到 ]）再解析；
      4) 仍失败返回 default（多级异常捕获，触发兜底）。

    参数：
      text: LLM 原始输出字符串
      default: 解析失败时返回的默认值（建议传 {} 或 []）
    """
    if text is None:
        return default
    s = str(text).strip()
    # 1) 去除 markdown 代码块标记（```json 与 ```）
    s = re.sub(r"```json\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"```", "", s)
    s = s.strip()
    # 2) 直接解析
    try:
        return json.loads(s)
    except Exception:
        pass
    # 3) 截取最外层括号再解析（兼容前后多余文字）
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i, j = s.find(open_c), s.rfind(close_c)
        if i != -1 and j != -1 and j > i:
            try:
                return json.loads(s[i:j + 1])
            except Exception:
                continue
    # 4) 兜底
    return default


# ======================================================================
# 模块 4：Runtime Validation 物理校验（预算 / 通勤 / 时间窗 / 点位数量）
# ======================================================================
# 单日建议最多游玩点位数（超过给错误，提示拆分多天）
MAX_STOPS_PER_DAY = 6
# 单次通勤距离超过 50km 视为异常（延吉市内/近郊尺度）
MAX_SINGLE_LEG_KM = 50.0
# get_gao_distance 失败时返回的哨兵值（见本文件 get_gao_distance）
DISTANCE_FAIL_SENTINEL = 999.0


def _to_float_list(v):
    """把 amap_data 里的 distances / durations 容错转成 float 列表。"""
    if not v:
        return []
    if isinstance(v, (int, float)):
        return [float(v)]
    out = []
    for x in v:
        try:
            out.append(float(x))
        except Exception:
            continue
    return out


def validate_plan(plan=None, budget=None, amap_data=None, time_window=None,
                  person_num=1, strict=False):
    """
    对行程方案做代码层物理可行性校验（不调用大模型）。

    参数：
      plan: dict / list / str。支持：
            - dict 含 stops / pois / schedule / total_cost / cost
            - list 直接当作景点 stops
            - str 当作纯文本方案（仅做非空校验）
      budget: float，总预算上限（元），None 表示不校验预算
      amap_data: dict，高德 API 返回，可含：
            taxi_fee、total_cost、distances(km 列表)、
            durations_min(分钟列表)、distance(单段km)、duration_hour(单段小时)
      time_window: dict，{"start": "09:00", "end": "18:00"} 单日可游玩时间窗
      person_num: 人数（预留，预算口径由调用方决定）
      strict: True 时遇到 error 直接 raise ValueError（对应截图 raise Exception 打回重写）

    返回：
      {"ok": bool, "errors": list[str], "warnings": list[str],
       "total_cost": float|None, "total_minutes": float|None,
       "stop_count": int, "summary": str}
    """
    errors, warnings = [], []
    amap_data = amap_data or {}
    plan = plan or {}

    # ---- 1) 解析结构化点位列表 ----
    stops = []
    if isinstance(plan, dict):
        stops = plan.get("stops") or plan.get("pois") or []
        if not stops and isinstance(plan.get("schedule"), list):
            stops = plan.get("schedule")
    elif isinstance(plan, list):
        stops = plan
    elif isinstance(plan, str):
        if not plan.strip():
            errors.append("行程方案为空，无法校验")

    stop_count = len(stops) if isinstance(stops, list) else 0
    if stop_count == 0 and not isinstance(plan, str):
        warnings.append("未解析到结构化景点列表，仅做预算/通勤校验")

    # ---- 2) 预算校验（高德打车费 / 方案总成本）----
    taxi_fee = amap_data.get("taxi_fee")
    total_cost = amap_data.get("total_cost")
    if total_cost is None and isinstance(plan, dict):
        total_cost = plan.get("total_cost") or plan.get("cost")
    if total_cost is None and taxi_fee is not None:
        total_cost = float(taxi_fee)
    if total_cost is not None:
        total_cost = round(float(total_cost), 2)
        if budget is not None and total_cost > float(budget):
            errors.append(
                f"总花费约 {total_cost} 元，超出预算 {float(budget):.2f} 元，"
                f"需打回重写（减少打车/景点或降低人均）"
            )
    elif budget is not None:
        warnings.append("缺少可核算的费用数据，未做预算硬校验")

    # ---- 3) 通勤距离 / 时长校验（高德真实数据）----
    distances = _to_float_list(amap_data.get("distances"))
    durations = _to_float_list(amap_data.get("durations_min") or amap_data.get("durations"))
    # 兼容 get_route 的单段 duration_hour / distance
    if not distances and amap_data.get("distance") is not None:
        distances = _to_float_list(amap_data.get("distance"))
    if not durations and amap_data.get("duration_hour") is not None:
        durations = [float(amap_data["duration_hour"]) * 60.0]

    if any(d == DISTANCE_FAIL_SENTINEL for d in distances):
        warnings.append("存在高德距离获取失败的路段（哨兵值 999km），该段通勤未纳入校验")
    valid_dist = [d for d in distances if d != DISTANCE_FAIL_SENTINEL and d >= 0]
    for d in valid_dist:
        if d > MAX_SINGLE_LEG_KM:
            warnings.append(f"单段通勤约 {d:.1f}km，超过 {MAX_SINGLE_LEG_KM}km，可能不适合当日往返")

    total_minutes = None
    if durations:
        total_minutes = round(sum(durations), 1)
    elif valid_dist:
        # 无时长时按市区均速 30km/h 粗估（仅提示，不硬判）
        total_minutes = round(sum(valid_dist) / 30.0 * 60.0, 1)

    # ---- 4) 单日点位数量校验 ----
    if stop_count > MAX_STOPS_PER_DAY:
        errors.append(
            f"单日安排 {stop_count} 个点位，超过建议上限 {MAX_STOPS_PER_DAY} 个，"
            f"行程过满，建议拆分到多天"
        )

    # ---- 5) 时间窗校验（停留时长 + 通勤时长）----
    if time_window and total_minutes is not None:
        try:
            start_s = str(time_window.get("start", "09:00"))
            end_s = str(time_window.get("end", "18:00"))
            sh, sm = int(start_s.split(":")[0]), int(start_s.split(":")[1])
            eh, em = int(end_s.split(":")[0]), int(end_s.split(":")[1])
            window_min = (eh * 60 + em) - (sh * 60 + sm)
            # 停留时长：优先每点 stay_min/stay_time，缺失按 60 分钟估
            stay_min = 0
            if isinstance(stops, list):
                for s in stops:
                    if isinstance(s, dict):
                        stay_min += float(s.get("stay_min") or s.get("stay_time") or 60)
                    else:
                        stay_min += 60
            need = stay_min + total_minutes
            if window_min > 0 and need > window_min:
                errors.append(
                    f"行程约需 {need:.0f} 分钟（停留 {stay_min:.0f} + 通勤 {total_minutes:.0f}），"
                    f"超出时间窗 {window_min} 分钟，需删减点位或提前出发"
                )
        except Exception as e:
            warnings.append(f"时间窗解析失败，跳过时间校验：{e}")

    ok = len(errors) == 0
    summary = ("校验通过" if ok else "校验未通过") + f"：{len(errors)} 个错误，{len(warnings)} 个警告"
    result = {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "total_cost": total_cost,
        "total_minutes": total_minutes,
        "stop_count": stop_count,
        "summary": summary,
    }
    # strict 模式：违规直接抛异常（对应截图 raise Exception("打车费超预算，打回重写")）
    if strict and not ok:
        raise ValueError("行程物理校验未通过：" + "；".join(errors))
    return result


# ======================================================================
# 模块 4 补充：从用户原话解析行程约束（预算 / 时间窗）
# 纯正则实现，不调用大模型、不联网；解析不到的字段不写入，避免覆盖下游默认值。
# 供 agent.py 的 constraint_parse_node 使用，接通 budget_check / timeline_plan / plan_validate。
# ======================================================================
# 预算（前缀关键词）：预算 / 总花费 / 总费用 / 总共花 / 花销 / 花费 / 费用控制在 / 控制在 / 不超过
# 数字后若紧跟“小时/分钟/天/个/点/位/人/公里/km”等时间或数量单位，则不是预算（负向先行排除）。
_BUDGET_KEYWORD_RE = re.compile(
    r"(?:预算|总花费|总费用|总共花|花销|花费|费用控制在|控制在|不超过)"
    r"[^0-9]{0,6}([0-9]+(?:\.[0-9]+)?)\s*"
    r"(?!小时|分钟|天|个|点|位|人|公里|km|KM)"
)
# 预算（兜底金额）：数字 + 元 / 块 / rmb / 人民币，必须带货币单位，避免把“3天/9点”误当预算
_BUDGET_AMOUNT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:元|块|rmb|人民币)")

# 时间窗（冒号格式）：可选时段词 + HH:MM - HH:MM，例如 9:00-18:00、上午10:30-下午2:00
_TIME_WINDOW_CLOCK_RE = re.compile(
    r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间)?\s*"
    r"([01]?\d|2[0-3])\s*[:：]\s*([0-5]\d)\s*[-~～到至—–]\s*"
    r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间)?\s*"
    r"([01]?\d|2[0-3])\s*[:：]\s*([0-5]\d)"
)
# 时间窗（点/时格式）：可选时段词 + X点(分) 到 Y点(分)，例如 早上9点到下午6点、10点到18点
_TIME_WINDOW_OCLOCK_RE = re.compile(
    r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间)?\s*"
    r"([0-2]?\d)\s*[点时](?:\s*([0-5]\d)\s*分)?\s*[-~～到至—–]\s*"
    r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间)?\s*"
    r"([0-2]?\d)\s*[点时](?:\s*([0-5]\d)\s*分)?"
)


def _to_24h(period, hour, minute):
    """把“时段词 + 12 小时制”换算成 HH:MM 24 小时制字符串。"""
    h = int(hour)
    m = int(minute) if minute else 0
    # 下午 / 傍晚 / 晚上 / 晚间：1~11 点 +12；中午 1 点也 +12（中午 12 点保持）
    if period in ("下午", "傍晚", "晚上", "晚间") and h < 12:
        h += 12
    elif period == "中午" and h < 12:
        h += 12
    return f"{h:02d}:{m:02d}"


def extract_constraints(query: str) -> dict:
    """
    从用户自然语言里抽取行程硬约束（预算 / 时间窗）。

    返回示例：
        {"budget_limit": 2000.0, "time_window": {"start": "09:00", "end": "18:00"}}
    解析不到的字段不会出现在返回 dict 中；任何异常都降级返回已解析部分，不阻断主流程。
    """
    result = {}
    if not query or not isinstance(query, str):
        return result
    try:
        # ---- 1) 预算：优先关键词，其次“数字+货币单位”兜底 ----
        budget = None
        m = _BUDGET_KEYWORD_RE.search(query)
        if m:
            budget = float(m.group(1))
        else:
            m2 = _BUDGET_AMOUNT_RE.search(query)
            if m2:
                budget = float(m2.group(1))
        if budget is not None and budget > 0:
            result["budget_limit"] = budget

        # ---- 2) 时间窗：优先 HH:MM，其次 X 点到 Y 点；结束必须晚于开始 ----
        tw = None
        mc = _TIME_WINDOW_CLOCK_RE.search(query)
        if mc:
            start = _to_24h(mc.group(1), mc.group(2), mc.group(3))
            end = _to_24h(mc.group(4), mc.group(5), mc.group(6))
            if end > start:
                tw = {"start": start, "end": end}
        else:
            mo = _TIME_WINDOW_OCLOCK_RE.search(query)
            if mo:
                start = _to_24h(mo.group(1), mo.group(2), mo.group(3))
                end = _to_24h(mo.group(4), mo.group(5), mo.group(6))
                if end > start:
                    tw = {"start": start, "end": end}
        if tw:
            result["time_window"] = tw
    except Exception as e:
        # 约束解析失败不应阻断主流程，返回已解析部分
        print(f"⚠️ [约束解析] 异常已跳过：{e}")
    return result