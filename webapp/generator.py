# -*- coding: utf-8 -*-
"""
generator.py -- 路书 HTML 生成核心（路书工坊服务端复用）

两种模式：
  A. GPX 导入：parse_gpx + 停留簇/拐点识别 + 轨迹真线（自 gpx2roadbook.py 移植，逻辑一致）
  B. 地图打点：用户给定途经点（GCJ-02，来自腾讯地图点击），站间几何走腾讯路线规划 API，
     失败段落自动退化为直线（里程按模式均速估算）。

坐标系口径：GPX 输入为 WGS-84（内部转 GCJ-02 与底图对齐）；
打点输入已是 GCJ-02，不再转换——两个入口在 DATA 层汇合，模板共用。
"""
import json, math, os, re, sys
import urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

NS = "{http://www.topografix.com/GPX/1/1}"
DAY_COLORS = ["#1f7ae0", "#1c9d5b", "#d98a00", "#8b5cf6", "#d2453b",
              "#0ea5a5", "#c2410c", "#4f46e5", "#0a4d8c", "#7c3aed"]
TMAP_KEY = "KTZBZ-ZV566-66VSM-MQTT4-UOBJ3-KPFD4"
MODES = {"drive": "自驾", "ride": "骑行", "hike": "徒步"}
API_MODE = {"drive": "driving", "hike": "walking", "ride": "bicycling"}
STRIGHT_KMH = {"drive": 60.0, "ride": 15.0, "hike": 4.5}

# ---------------- 坐标（wgs2gcj 返回 (lng, lat)！调用处必须按此顺序接） ----------------
_A, _EE = 6378245.0, 0.00669342162296594323

def _tlat(x, y):
    r = -100.0 + 2.0*x + 3.0*y + 0.2*y*y + 0.1*x*y + 0.2*math.sqrt(abs(x))
    r += (20.0*math.sin(6.0*x*math.pi) + 20.0*math.sin(2.0*x*math.pi)) * 2.0/3.0
    r += (20.0*math.sin(y*math.pi) + 40.0*math.sin(y/3.0*math.pi)) * 2.0/3.0
    r += (160.0*math.sin(y/12.0*math.pi) + 320*math.sin(y*math.pi/30.0)) * 2.0/3.0
    return r

def _tlng(x, y):
    r = 300.0 + x + 2.0*y + 0.1*x*x + 0.1*x*y + 0.1*math.sqrt(abs(x))
    r += (20.0*math.sin(6.0*x*math.pi) + 20.0*math.sin(2.0*x*math.pi)) * 2.0/3.0
    r += (20.0*math.sin(x*math.pi) + 40.0*math.sin(x/3.0*math.pi)) * 2.0/3.0
    r += (150.0*math.sin(x/12.0*math.pi) + 300.0*math.sin(x/30.0*math.pi)) * 2.0/3.0
    return r

def wgs2gcj(lng, lat):
    if not (73.66 < lng < 135.05 and 3.86 < lat < 53.55):
        return lng, lat                      # 境外原样
    dlat, dlng = _tlat(lng-105.0, lat-35.0), _tlng(lng-105.0, lat-35.0)
    radlat = lat/180.0*math.pi
    magic = 1 - _EE*math.sin(radlat)**2
    sq = math.sqrt(magic)
    dlat = (dlat*180.0) / ((_A*(1-_EE))/(magic*sq)*math.pi)
    dlng = (dlng*180.0) / (_A/sq*math.cos(radlat)*math.pi)
    return lng+dlng, lat+dlat

def hav(lat1, lng1, lat2, lng2):
    r = math.pi/180.0
    dlat, dlng = (lat2-lat1)*r, (lng2-lng1)*r
    h = math.sin(dlat/2)**2 + math.cos(lat1*r)*math.cos(lat2*r)*math.sin(dlng/2)**2
    return 6371000.0 * 2 * math.asin(math.sqrt(h))

def bearing(lat1, lng1, lat2, lng2):
    r = math.pi/180.0
    y = math.sin((lng2-lng1)*r)*math.cos(lat2*r)
    x = math.cos(lat1*r)*math.sin(lat2*r) - math.sin(lat1*r)*math.cos(lat2*r)*math.cos((lng2-lng1)*r)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0

# ---------------- GPX 解析与站点识别（与 gpx2roadbook.py 一致） ----------------
def parse_gpx(path, tz=8.0):
    root = ET.parse(path).getroot()
    name_el = root.find(f".//{NS}name")
    tname = (name_el.text or "").strip() if name_el is not None else os.path.splitext(os.path.basename(path))[0]
    pts = []
    for p in root.iter(f"{NS}trkpt"):
        lat, lng = float(p.get("lat")), float(p.get("lon"))
        t_el, e_el = p.find(f"{NS}time"), p.find(f"{NS}ele")
        t = None
        if t_el is not None and (t_el.text or "").strip():
            s = t_el.text.strip().replace("Z", "+00:00")
            try:
                t = datetime.fromisoformat(s) + timedelta(hours=tz)
            except ValueError:
                t = None
        e = float(e_el.text) if e_el is not None and (e_el.text or "").strip() else None
        pts.append({"lat": lat, "lng": lng, "ele": e, "t": t})
    return tname, [p for p in pts if p["t"] is not None] or pts

def split_days(pts, gap_hours=4.0):
    days, cur = [], [pts[0]]
    for a, b in zip(pts, pts[1:]):
        if a["t"] and b["t"] and (b["t"] - a["t"]).total_seconds() > gap_hours*3600:
            days.append(cur); cur = [b]
        else:
            cur.append(b)
    days.append(cur)
    return days

def dwell_stations(pts, dwell_min, radius_m):
    out, i, n = [], 0, len(pts)
    while i < n:
        j = i
        while j+1 < n and hav(pts[i]["lat"], pts[i]["lng"], pts[j+1]["lat"], pts[j+1]["lng"]) <= radius_m:
            j += 1
        dur = 0.0
        if pts[i]["t"] and pts[j]["t"]:
            dur = (pts[j]["t"] - pts[i]["t"]).total_seconds()/60.0
        if dur >= dwell_min:
            out.append((i, j, (i+j)//2)); i = j+1
        else:
            i += 1
    return out

def turn_points(pts, min_gap_m, ang=45.0, cap=10):
    out, last = [], 0
    for k in range(1, len(pts)-1):
        if hav(pts[last]["lat"], pts[last]["lng"], pts[k]["lat"], pts[k]["lng"]) < min_gap_m:
            continue
        b1 = bearing(pts[k-1]["lat"], pts[k-1]["lng"], pts[k]["lat"], pts[k]["lng"])
        b2 = bearing(pts[k]["lat"], pts[k]["lng"], pts[k+1]["lat"], pts[k+1]["lng"])
        d = abs(b1-b2); d = 360.0-d if d > 180 else d
        if d >= ang:
            out.append(k); last = k
            if len(out) >= cap:
                break
    return out

def build_stations(pts, dwell_min=20.0, radius_m=200.0):
    stations = []
    for i0, i1, ic in dwell_stations(pts, dwell_min, radius_m):
        dur = int((pts[i1]["t"]-pts[i0]["t"]).total_seconds()/60.0)
        stations.append({"idx": ic, "name": f"停留 {dur} 分钟",
                         "note": f"{pts[i0]['t']:%H:%M}–{pts[i1]['t']:%H:%M} 原地滞留"})
    if len(stations) < 2:                        # 短途降级：起点/拐点/终点
        stations = []
        turns = turn_points(pts, min_gap_m=150.0, cap=8)
        picks = sorted(set([0] + turns + [len(pts)-1]))
        for k, idx in enumerate(picks):
            if k == 0:
                nm, note = "起点", f"{pts[idx]['t']:%H:%M} 出发"
            elif k == len(picks)-1:
                nm, note = "终点", f"{pts[idx]['t']:%H:%M} 到达"
            else:
                nm = f"途经点{k}"
                note = f"{pts[idx]['t']:%H:%M} 经过 · 转向明显"
            stations.append({"idx": idx, "name": nm, "note": note})
    if len(stations) > 12:
        step = len(stations)/11.0
        stations = [stations[0]] + [stations[int(k*step)] for k in range(1, 10)] + [stations[-1]]
    return stations

def day_start_index(days, di):
    return sum(len(days[k]) for k in range(di))

# ---------------- 腾讯路线规划 API（打点模式） ----------------
def _decode_tencent_polyline(coors):
    """腾讯 polyline 压缩格式：[lat0,lng0,dLat1,dLng1,...]，增量 1e-6 度。"""
    c = [float(v) for v in coors]
    for i in range(2, len(c)):
        c[i] = c[i-2] + c[i] / 1e6
    return [[round(c[i], 6), round(c[i+1], 6)] for i in range(0, len(c)-1, 2)]

def fetch_route(a_lat, a_lng, b_lat, b_lng, mode, timeout=6.0):
    """站间真实路线。成功返回 {km,min,pts:[[lat,lng]...]}；失败返回 None（调用方退化直线）。"""
    api_mode = API_MODE.get(mode, "driving")
    qs = urllib.parse.urlencode({"from": f"{a_lat:.6f},{a_lng:.6f}",
                                 "to": f"{b_lat:.6f},{b_lng:.6f}", "key": TMAP_KEY})
    url = f"https://apis.map.qq.com/ws/direction/v1/{api_mode}/?{qs}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "RoadbookStudio/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("status") != 0:
            return None
        routes = (d.get("result") or {}).get("routes") or []   # 注意：挂在 result 下，不是 data
        if not routes:
            return None
        r0 = routes[0]
        pts = _decode_tencent_polyline(r0.get("polyline") or [])
        if len(pts) < 2:
            return None
        return {"km": round(r0.get("distance", 0)/1000.0, 1),
                "min": int(round(r0.get("duration", 0))),        # duration 单位就是分钟，勿除 60
                "pts": pts, "src": "api"}
    except Exception:
        return None

def _straight(a, b, mode):
    km = hav(a["lat"], a["lng"], b["lat"], b["lng"]) / 1000.0
    mn = km / STRIGHT_KMH.get(mode, 60.0) * 60.0
    return {"km": round(km, 1), "min": int(round(mn)),
            "pts": [[a["lat"], a["lng"]], [b["lat"], b["lng"]]], "src": "straight"}

# ---------------- 组装 DATA（两模式共用收口） ----------------
def assemble(title, subtitle, waypoints, segments, meta, footer, extra=None, route_lines=None):
    """waypoints/segments 已是成品结构（GCJ 坐标）；派生 dayMarkers/daySegments/ROUTE_LINES。
    route_lines: 可选主画线覆盖（GPX 模式传按天完整轨迹，因站点稀疏时站间段不覆盖全程）。
    extra: 可选占位符覆盖（HEADER_ATTR / STATUS_BADGE 等万里路式路书用）。"""
    ndays = max([w["day"] for w in waypoints] + [1])
    dayMarkers = {d: [w["id"] for w in waypoints if w["day"] == d] for d in range(1, ndays+1)}
    daySegments = {d: [k for k, s in enumerate(segments) if s["day"] == d] for d in range(1, ndays+1)}
    if route_lines is None:
        route_lines = [{"i": k, "day": s["day"], "km": s["km"], "min": s["min"], "pts": s["pts"]}
                       for k, s in enumerate(segments)]
    seg_public = [{k: s[k] for k in ("a", "b", "day", "km", "min")} for s in segments]
    data = {"waypoints": waypoints, "segments": seg_public, "dayMarkers": dayMarkers,
            "daySegments": daySegments, "ROUTE_LINES": route_lines}
    html = TEMPLATE
    repl = {"TITLE": title, "SUBTITLE": subtitle, "DATA_JSON": json.dumps(data, ensure_ascii=False),
            "KM_LABEL": meta["km_label"], "KM": meta["km_txt"], "DUR_LABEL": meta["dur_label"],
            "DUR": meta["dur_txt"], "DATE": meta["date_txt"], "MODE": meta["mode_txt"],
            "STATIONS": meta["stations_txt"], "ELE": meta["ele_txt"],
            "SRC_NOTE": meta["src_note"], "TIMELINE_NOTE": meta["timeline_note"],
            "FOOTER": footer, "HEADER_ATTR": "", "STATUS_BADGE": ""}
    if extra:
        repl.update(extra)
    for k, v in repl.items():
        html = html.replace("{{%s}}" % k, str(v))
    return html, data

# ---------------- 模式 A：GPX 导入 ----------------
def build_gpx_book(gpx_path, title=None, mode="ride", tz=8.0,
                   dwell_min=20.0, radius_m=200.0, gap_hours=4.0):
    tname, pts = parse_gpx(gpx_path, tz)
    if len(pts) < 2:
        raise ValueError("GPX 无有效轨迹点")
    title = title or f"{tname} · 路书"
    days = split_days(pts, gap_hours)
    stations = build_stations(pts, dwell_min, radius_m)

    total_m = sum(hav(pa["lat"], pa["lng"], pb["lat"], pb["lng"]) for pa, pb in zip(pts, pts[1:]))
    ele_vals = [p["ele"] for p in pts if p["ele"] is not None]
    dur_min = (pts[-1]["t"] - pts[0]["t"]).total_seconds()/60.0 if pts[0]["t"] and pts[-1]["t"] else 0

    waypoints, segments = [], []
    st_list = sorted(stations, key=lambda s: s["idx"])
    for i, st in enumerate(st_list):
        p = pts[st["idx"]]
        gcj_lng, gcj_lat = wgs2gcj(p["lng"], p["lat"])   # 返回 (lng, lat)，先 lng 后 lat
        did = next((di+1 for di in range(len(days))
                    if day_start_index(days, di) <= st["idx"] < day_start_index(days, di)+len(days[di])),
                   len(days))
        waypoints.append({"id": i, "name": st["name"], "lat": round(gcj_lat, 6), "lng": round(gcj_lng, 6),
                          "day": did, "note": st["note"]})
    for i in range(len(st_list)-1):
        ia, ib = st_list[i]["idx"], st_list[i+1]["idx"]
        km = sum(hav(pa["lat"], pa["lng"], pb["lat"], pb["lng"])
                 for pa, pb in zip(pts[ia:ib], pts[ia+1:ib+1])) / 1000.0
        mn = (pts[ib]["t"]-pts[ia]["t"]).total_seconds()/60.0 if pts[ia]["t"] and pts[ib]["t"] else 0.0
        segments.append({"a": i, "b": i+1, "day": waypoints[i]["day"], "km": round(km, 1),
                         "min": int(mn), "pts": []})   # 主画线已由 route_lines 按天全轨迹承担，站间段只留统计

    # 主画线 = 完整轨迹按天分线（2026-12-01 修：站点稀疏时站间段只覆盖轨迹尾巴，68.9km 全程只画出 5.2km 尾巴的教训）
    route_lines = []
    for di, dpts in enumerate(days):
        if len(dpts) < 2:
            continue
        dkm = sum(hav(pa["lat"], pa["lng"], pb["lat"], pb["lng"])
                  for pa, pb in zip(dpts, dpts[1:])) / 1000.0
        dmn = (dpts[-1]["t"]-dpts[0]["t"]).total_seconds()/60.0 if dpts[0]["t"] and dpts[-1]["t"] else 0.0
        line_pts = []
        for p in dpts:
            g_lng, g_lat = wgs2gcj(p["lng"], p["lat"])   # 返回 (lng, lat)，先 lng 后 lat
            line_pts.append([round(g_lat, 6), round(g_lng, 6)])
        route_lines.append({"i": len(route_lines), "day": di+1, "km": round(dkm, 1),
                            "min": int(dmn), "pts": line_pts})

    ele_txt = f"{min(ele_vals):.0f}–{max(ele_vals):.0f}m" if ele_vals else "—"
    date_txt = f"{pts[0]['t']:%Y-%m-%d}" if pts[0]["t"] else "—"
    mode_txt = MODES.get(mode, mode)
    meta = {"km_label": "总里程（轨迹实测）", "km_txt": f"{total_m/1000.0:.2f} km",
            "dur_label": "总时长", "dur_txt": f"{int(dur_min//60)}时{int(dur_min%60):02d}分",
            "date_txt": date_txt, "mode_txt": mode_txt, "stations_txt": f"{len(waypoints)} 站",
            "ele_txt": ele_txt,
            "src_note": "轨迹线来自 GPX 原始记录（WGS-84 已转 GCJ-02 与底图对齐）；站点由「停留簇检测」自动识别，短途自动降级为起点/拐点/终点。点击地图标记查看站点信息。",
            "timeline_note": "站点为 GPX 自动识别（停留簇/起点拐点终点降级），地名与备注待补记。"}
    subtitle = (f"{date_txt} · {mode_txt} · {len(days)} 天 · {len(waypoints)} 站 · "
                f"轨迹真线 · 单文件离线路书")
    html, data = assemble(title, subtitle, waypoints, segments, meta,
                          "路书工坊生成 · GPX 导入模式 · 单文件离线路书", route_lines=route_lines)
    return {"html": html, "title": title, "mode": mode, "src": "gpx",
            "km": round(total_m/1000.0, 2), "stations": len(waypoints),
            "days": len(days), "dur_min": int(dur_min), "waypoints": waypoints,
            "segments_n": len(segments)}

# ---------------- 模式 B：地图打点 ----------------
def build_waypoint_book(title, mode, wps, date_txt="—", use_api=True):
    """wps: [{name,lat,lng,note,day}]（GCJ-02，腾讯地图点击所得，不再转换）。"""
    if len(wps) < 2:
        raise ValueError("至少需要 2 个途经点")
    wps = sorted(wps, key=lambda w: w.get("day", 1))  # day 稳定排序（Python sort 稳定，同日内保持输入顺序）
    waypoints, segments = [], []
    for i, w in enumerate(wps):
        waypoints.append({"id": i, "name": (w.get("name") or f"途经点{i}").strip() or f"途经点{i}",
                          "lat": round(float(w["lat"]), 6), "lng": round(float(w["lng"]), 6),
                          "day": int(w.get("day", 1)),
                          "note": (w.get("note") or "").strip()})
    api_ok = 0
    for i in range(len(waypoints)-1):
        a, b = waypoints[i], waypoints[i+1]
        seg = None
        if use_api:
            seg = fetch_route(a["lat"], a["lng"], b["lat"], b["lng"], mode)
        if seg is None:
            seg = _straight(a, b, mode)
        if seg["src"] == "api":
            api_ok += 1
        segments.append({"a": i, "b": i+1, "day": a["day"], "km": seg["km"], "min": seg["min"],
                         "pts": seg["pts"]})
    total_km = sum(s["km"] for s in segments)
    total_min = sum(s["min"] for s in segments)
    ndays = max(w["day"] for w in waypoints)
    mode_txt = MODES.get(mode, mode)
    geo_txt = "路线规划真线" if api_ok == len(segments) else (
        f"路线规划 {api_ok}/{len(segments)} 段，其余直线")
    meta = {"km_label": "总里程（路线规划）", "km_txt": f"{total_km:.2f} km",
            "dur_label": "预计总时长",
            "dur_txt": f"{int(total_min//60)}时{int(total_min%60):02d}分",
            "date_txt": date_txt or "—", "mode_txt": mode_txt,
            "stations_txt": f"{len(waypoints)} 站", "ele_txt": "—",
            "src_note": "路线几何来自腾讯路线规划 API（GCJ-02 直出，失败段落自动退化为直线）；点击地图标记查看站点信息。",
            "timeline_note": "站点与备注由地图打点生成，可在此核对。"}
    subtitle = (f"{meta['date_txt']} · {mode_txt} · {ndays} 天 · {len(waypoints)} 站 · "
                f"{geo_txt} · 单文件离线路书")
    html, data = assemble(title, subtitle, waypoints, segments, meta,
                          "路书工坊生成 · 地图打点模式 · 单文件离线路书")
    return {"html": html, "title": title, "mode": mode, "src": "wp",
            "km": round(total_km, 2), "stations": len(waypoints), "days": ndays,
            "dur_min": int(total_min), "waypoints": waypoints, "segments_n": len(segments)}

# ---------------- 模式 C：万里路式站点路书 ----------------
def build_route_book(title, mode, stops, date_txt="—", status="plan", closed=False,
                     cover=None, use_api=True):
    """站点串线路书（万里路同款能力，无照片库故不做照片吸附）。

    stops: [{name,lat,lng,note,day[,nights]}]，GCJ-02（腾讯地图点选直传）。
    status: plan=规划中 / done=已走过；closed: 环线闭合（末站→首站追加一段）。
    nights: 站点住几晚（持久路线带出），进时间轴与气泡显示；day 缺省 1。
    cover: 可选图片 URL（http/https），写入 header 背景；非 http(s) 一律忽略。
    """
    if len(stops) < 2:
        raise ValueError("至少需要 2 个站点")
    if closed and len(stops) < 3:
        raise ValueError("环线至少需要 3 个站点（两站闭合等于原路返回）")
    waypoints = []
    for i, w in enumerate(stops):
        try:
            nts = int(w.get("nights") or 0)
        except (TypeError, ValueError):
            nts = 0
        waypoints.append({"id": i,
                          "name": (w.get("name") or f"站点{i+1}").strip() or f"站点{i+1}",
                          "lat": round(float(w["lat"]), 6), "lng": round(float(w["lng"]), 6),
                          "day": max(1, int(w.get("day", 1) or 1)),
                          "nights": max(0, nts),
                          "note": (w.get("note") or "").strip()})
    pairs = [(i, i + 1) for i in range(len(waypoints) - 1)]
    if closed:
        pairs.append((len(waypoints) - 1, 0))       # 环线闭合段
    api_ok, segments = 0, []
    for a_i, b_i in pairs:
        a, b = waypoints[a_i], waypoints[b_i]
        seg = fetch_route(a["lat"], a["lng"], b["lat"], b["lng"], mode) if use_api else None
        if seg is None:
            seg = _straight(a, b, mode)
        if seg["src"] == "api":
            api_ok += 1
        segments.append({"a": a_i, "b": b_i, "day": a["day"], "km": seg["km"],
                         "min": seg["min"], "pts": seg["pts"]})
    total_km = round(sum(s["km"] for s in segments), 2)
    total_min = sum(s["min"] for s in segments)
    ndays = max(w["day"] for w in waypoints)
    mode_txt = MODES.get(mode, mode)
    geo_txt = ("路线规划真线" if api_ok == len(segments)
               else f"路线规划 {api_ok}/{len(segments)} 段，其余直线")
    loop_txt = " · 环线闭合" if closed else ""
    status_txt = "已走过" if status == "done" else "规划中"
    badge_cls = "done" if status == "done" else "plan"
    meta = {"km_label": "总里程（路线规划）", "km_txt": f"{total_km:.2f} km",
            "dur_label": "预计总时长",
            "dur_txt": f"{int(total_min//60)}时{int(total_min%60):02d}分",
            "date_txt": date_txt or "—", "mode_txt": mode_txt,
            "stations_txt": f"{len(waypoints)} 站", "ele_txt": "—",
            "src_note": ("站点按输入顺序串成一条线" + ("并闭合成环（末站连回首站）" if closed else "") +
                         "；站间几何来自腾讯路线规划 API（GCJ-02 直出，失败段自动退化为直线）。"
                         "点击地图标记查看站点信息。"),
            "timeline_note": f"站点与备注由站点路书模式生成（{status_txt}）" + loop_txt + "，可在此核对。"}
    subtitle = (f"{meta['date_txt']} · {mode_txt} · {ndays} 天 · {len(waypoints)} 站 · "
                f"{geo_txt}{loop_txt} · 单文件离线路书")

    # 封面：只收 http(s) 外链（内嵌 base64 会让请求体膨胀，暂不支持）；URL 里的引号转义后再进 style。
    cover_url = (cover or "").strip()
    if cover_url and not re.match(r"^https?://", cover_url, re.I):
        cover_url = ""
    extra = {"STATUS_BADGE": f'<span class="rbadge {badge_cls}">{status_txt}</span>'}
    if cover_url:
        safe_url = cover_url.replace("'", "%27").replace('"', "%22").replace("<", "%3C")
        extra["HEADER_ATTR"] = (
            ' style="background-image:linear-gradient(120deg,rgba(10,77,140,.86),'
            'rgba(31,122,224,.74)),url(\'' + safe_url + '\');'
            'background-size:cover;background-position:center"')

    html, data = assemble(title, subtitle, waypoints, segments, meta,
                          "路书工坊生成 · 站点路书模式 · 单文件离线路书", extra=extra)
    return {"html": html, "title": title, "mode": mode, "src": "route",
            "km": total_km, "stations": len(waypoints), "days": ndays,
            "dur_min": int(total_min), "waypoints": waypoints,
            "segments_n": len(segments), "status": status, "closed": bool(closed),
            "cover": bool(cover_url)}

# ---------------- 模板（与 gpx2roadbook.py 同源，占位符扩展） ----------------
TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{{TITLE}}</title>
<script src="https://map.qq.com/api/gljs?v=1.exp&key=KTZBZ-ZV566-66VSM-MQTT4-UOBJ3-KPFD4"></script>
<style>
  :root{
    --bg:#f6f7f9; --card:#ffffff; --ink:#1f2733; --sub:#5b6675; --line:#e6e9ef;
    --brand:#1f7ae0; --brand2:#0a4d8c; --ok:#1c9d5b; --est:#d98a00; --soft:#eef4fc;
  }
  *{box-sizing:border-box}
  body{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",Segoe UI,Roboto,sans-serif;
    background:var(--bg);color:var(--ink);line-height:1.65;font-size:15px}
  header{background:linear-gradient(120deg,var(--brand2),var(--brand));color:#fff;padding:26px 20px}
  header h1{margin:0 0 6px;font-size:24px;letter-spacing:.5px}
  header p{margin:0;opacity:.92;font-size:13.5px}
  .rbadge{display:inline-block;padding:2px 12px;border-radius:14px;font-size:12.5px;font-weight:700;
    margin-left:10px;vertical-align:middle;border:1px solid rgba(255,255,255,.7)}
  .rbadge.plan{background:rgba(255,255,255,.18)}
  .rbadge.done{background:#1c9d5b;border-color:#1c9d5b}
  .wrap{max-width:1080px;margin:0 auto;padding:18px 16px 60px}
  .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:18px 0}
  .stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
  .stat .k{font-size:12px;color:var(--sub)}
  .stat .v{font-size:20px;font-weight:700;color:var(--brand2);margin-top:3px}
  section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 18px;margin:16px 0}
  section>h2{margin:0 0 12px;font-size:18px;color:var(--brand2);border-left:4px solid var(--brand);padding-left:10px}
  .daybar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}
  .daybar button{border:1px solid var(--line);background:#fff;color:var(--sub);padding:7px 13px;
    border-radius:20px;cursor:pointer;font-size:13.5px;font-weight:600;transition:.15s}
  .daybar button:hover{border-color:var(--brand)}
  .daybar button.on{background:var(--brand);color:#fff;border-color:var(--brand)}
  #map{height:460px;width:100%;border-radius:12px;border:1px solid var(--line)}
  .mapwrap{position:relative;border-radius:12px}
  #compat{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:900;display:none}
  .diag{font-size:12px;color:var(--sub);margin-top:6px}
  .segbox{margin-top:12px;background:var(--soft);border-radius:10px;padding:12px 14px;font-size:13.5px}
  .segbox h4{margin:0 0 8px;font-size:14px;color:var(--brand2)}
  .segrow{display:flex;flex-wrap:wrap;gap:6px 18px;padding:5px 0;border-bottom:1px dashed #d7e3f3}
  .segrow:last-child{border-bottom:0}
  .segrow .nm{font-weight:600;min-width:160px}
  .segrow .mt{color:var(--sub)}
  .day{border:1px solid var(--line);border-radius:12px;margin:14px 0;overflow:hidden}
  .day .dh{background:var(--soft);padding:11px 16px;font-weight:700;color:var(--brand2);display:flex;
    justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px}
  .day .dh .meta{font-weight:500;font-size:12.5px;color:var(--sub)}
  table{border-collapse:collapse;width:100%;font-size:13.5px}
  th,td{border:1px solid var(--line);padding:8px 10px;vertical-align:top;text-align:left}
  th{background:#f2f6fc;color:var(--brand2);font-weight:600;white-space:nowrap}
  .note{font-size:13px;color:var(--sub);padding:8px 16px 14px}
  footer{text-align:center;color:var(--sub);font-size:12px;margin-top:24px}
  ul.tight{margin:6px 0;padding-left:22px}
  ul.tight li{margin:4px 0}
</style>
</head>
<body>
<header{{HEADER_ATTR}}>
  <h1>{{TITLE}}{{STATUS_BADGE}}</h1>
  <p>{{SUBTITLE}}</p>
</header>
<div class="wrap">
  <div class="cards">
    <div class="stat"><div class="k">{{KM_LABEL}}</div><div class="v">{{KM}}</div></div>
    <div class="stat"><div class="k">{{DUR_LABEL}}</div><div class="v">{{DUR}}</div></div>
    <div class="stat"><div class="k">日期</div><div class="v">{{DATE}}</div></div>
    <div class="stat"><div class="k">方式</div><div class="v">{{MODE}}</div></div>
    <div class="stat"><div class="k">站点</div><div class="v">{{STATIONS}}</div></div>
    <div class="stat"><div class="k">海拔区间</div><div class="v">{{ELE}}</div></div>
  </div>

  <section>
    <h2>真地图 · 路线（按天切换）</h2>
    <div class="daybar" id="daybar"></div>
    <div class="mapwrap">
      <div id="map"></div>
      <svg id="compat"></svg>
    </div>
    <div class="diag" id="diag"></div>
    <div class="segbox" id="segbox"><h4>路段信息</h4><div id="seglines">点击上方「全程」或某一天查看分段里程/用时。</div></div>
    <div class="note">{{SRC_NOTE}}</div>
  </section>

  <section id="daySections"><h2>行程时间轴</h2></section>

  <footer>{{FOOTER}}</footer>
</div>

<script>
const DATA = {{DATA_JSON}};
const waypoints = DATA.waypoints, segments = DATA.segments,
      dayMarkers = DATA.dayMarkers, daySegments = DATA.daySegments, ROUTE_LINES = DATA.ROUTE_LINES;
const NDAYS = Object.keys(dayMarkers).length;
const colors = {all:'#1f7ae0'}; for(let i=1;i<=NDAYS;i++) colors[i]=['#1f7ae0','#1c9d5b','#d98a00','#8b5cf6','#d2453b','#0ea5a5','#c2410c','#4f46e5','#0a4d8c','#7c3aed'][(i-1)%10];
function fmtMin(m){ m=Math.round(m); return m>=60 ? Math.floor(m/60)+'时'+String(m%60).padStart(2,'0')+'分' : m+'分钟'; }

let currentDay='all', compatMode=true, visibleLines=[], polylines=[], markers=[];
const map = new TMap.Map(document.getElementById('map'), { center: new TMap.LatLng(waypoints[0].lat, waypoints[0].lng), zoom: 13, showControl:false });
const compatSvg = document.getElementById('compat');
const hasGL2 = (()=>{ try{ const c=document.createElement('canvas'); return !!(c.getContext('webgl2')); }catch(e){ return false; } })();
// 兼容绘制默认开启（2026-12-01 修）：WebGL2 支持仍可能矢量层不渲染（file:// 内核、效率模式等），开局即画，按钮可切回原生

// 路线（每段一条，按天配色）
ROUTE_LINES.forEach(rec => {
  const path = rec.pts.map(p => new TMap.LatLng(p[0], p[1]));
  const pl = new TMap.MultiPolyline({ map, styles: {
    'line': new TMap.PolylineStyle({ color: colors[rec.day] || '#1f7ae0', width: 5, lineCap:'round' })
  }, style:'line', path });
  polylines.push(pl);
});
// 站点标记
markers = waypoints.map(wp => new TMap.MultiMarker({ map, styles: {
  'mk': new TMap.MarkerStyle({ width: 26, height: 36, color: colors[wp.day] || '#1f7ae0', label: { content: String(wp.id+1), color:'#fff', size: 13, offset:{x:0,y:2} } })
}, style:'mk', position: new TMap.LatLng(wp.lat, wp.lng), properties: wp }));

const info = new TMap.InfoWindow({ map, position: new TMap.LatLng(waypoints[0].lat, waypoints[0].lng), content:'', offset:{x:0,y:-24} });
info.close();
markers.forEach(mk => mk.on('click', e => {
  const p = (e.geometry && e.geometry.properties) || {};
  info.setPosition(e.geometry ? e.geometry.position : null);
  info.setContent('<b>'+(p.name||'')+'</b>'+(p.nights?'（住'+p.nights+'晚）':'')+
    '<br>D'+(p.day||'')+' · '+(p.note||''));
  info.open();
}));

function showDay(d){
  currentDay = d;
  let segs = d==='all' ? segments.map((_,i)=>i) : daySegments[d];
  let mks  = d==='all' ? waypoints.map(wp=>wp.id) : dayMarkers[d];
  visibleLines = ROUTE_LINES.map((r,i)=>i).filter(i=> d==='all' || ROUTE_LINES[i].day===+d);
  polylines.forEach((pl,i)=>pl.setMap(!compatMode && visibleLines.includes(i) ? map : null));
  markers.forEach((mk,i)=>mk.setMap(mks.includes(i) ? map : null));

  const box = document.getElementById('seglines');
  if(segs.length===0){
    box.innerHTML = '当日无跨站移动。';
  } else {
    let totalKm=0,totalMin=0,rows='';
    segs.forEach(i=>{ const s=segments[i]; totalKm+=s.km; totalMin+=s.min;
      rows += '<div class="segrow"><span class="nm">'+waypoints[s.a].name+' → '+waypoints[s.b].name+
        '</span><span class="mt">'+s.km+'km · '+fmtMin(s.min)+'</span></div>'; });
    box.innerHTML = '<h4>'+(d==='all'?'全程':'D'+d)+' 路段</h4>'+rows+
      '<div class="segrow" style="border-top:2px solid #cfe0f5;margin-top:4px"><span class="nm">合计</span>'+
      '<span class="mt">'+totalKm.toFixed(1)+'km · '+fmtMin(totalMin)+'</span></div>';
  }
  const pts = [];
  visibleLines.forEach(li=>ROUTE_LINES[li].pts.forEach(p=>pts.push(p)));   // 视野按可见轨迹算（GPX 全程线远大于站点范围）
  if(pts.length===1){ map.setCenter(new TMap.LatLng(pts[0][0],pts[0][1])); map.setZoom(14); }
  else if(pts.length){
    let minLat=90,maxLat=-90,minLng=180,maxLng=-180;
    pts.forEach(q=>{ minLat=Math.min(minLat,q[0]); maxLat=Math.max(maxLat,q[0]);
      minLng=Math.min(minLng,q[1]); maxLng=Math.max(maxLng,q[1]); });
    const bounds = new TMap.LatLngBounds(new TMap.LatLng(minLat,minLng), new TMap.LatLng(maxLat,maxLng));
    try{ map.fitBounds(bounds,{padding:60}); }catch(err){ const m=pts[Math.floor(pts.length/2)]; map.setCenter(new TMap.LatLng(m[0],m[1])); map.setZoom(13); }
  }
  updateCompat(); updateDiag();
}

function updateCompat(){
  if(!compatMode){ compatSvg.style.display='none'; return; }
  try{
    compatSvg.style.display='block';
    const w=compatSvg.clientWidth||1000, h=compatSvg.clientHeight||460;
    compatSvg.setAttribute('viewBox','0 0 '+w+' '+h);
    if(typeof map.projectToContainer !== 'function') return;
    let html='';
    visibleLines.forEach(i=>{
      const rec = ROUTE_LINES[i];
      let dPath='';
      rec.pts.forEach((p,k)=>{ const pt=map.projectToContainer(new TMap.LatLng(p[0],p[1]));
        dPath += (k?'L':'M')+pt.x.toFixed(1)+','+pt.y.toFixed(1); });
      html += '<path d="'+dPath+'" fill="none" stroke="'+(colors[rec.day]||'#1f7ae0')+
        '" stroke-width="4" stroke-linejoin="round" stroke-linecap="round"/>';
    });
    compatSvg.innerHTML = html;
  }catch(e){}
}
function updateDiag(){
  const el=document.getElementById('diag'); if(!el) return;
  el.textContent = '地图自检：TMap '+(typeof TMap==='object'?'已加载':'未加载')+
    ' · WebGL2 '+(hasGL2?'支持':'不支持（已自动启用兼容模式）')+
    ' · 路线 '+ROUTE_LINES.length+' 段 / '+ROUTE_LINES.reduce((n,r)=>n+r.pts.length,0)+' 点'+
    ' · 绘制模式：'+(compatMode?'兼容（SVG 覆盖层）':'原生渲染');
}
setInterval(function(){ if(compatMode) updateCompat(); },150);

// day buttons
const bar=document.getElementById('daybar');
const labels=[['all','全程']]; for(let i=1;i<=NDAYS;i++) labels.push([i,'D'+i]);
labels.forEach(([d,t])=>{
  const b=document.createElement('button'); b.textContent=t; b.dataset.d=d;
  b.onclick=()=>{ document.querySelectorAll('#daybar button').forEach(x=>x.classList.remove('on')); b.classList.add('on'); showDay(d); };
  bar.appendChild(b);
});
const cbtn=document.createElement('button');
cbtn.textContent='兼容模式';
cbtn.title='若底图正常但路线不显示（内嵌内核常缺 WebGL2），点此切换 SVG 兼容绘制';
cbtn.onclick=()=>{ compatMode=!compatMode; cbtn.classList.toggle('on',compatMode); showDay(currentDay); };
if(compatMode) cbtn.classList.add('on');
bar.appendChild(cbtn);
document.querySelector('#daybar button').classList.add('on');
showDay('all');   // 开局自动出图（2026-12-01 修：此前从不调 showDay，路线和视野都要手动点一下才出来）

// 行程时间轴（按天分组表格）
const daySec=document.getElementById('daySections');
for(let d=1; d<=NDAYS; d++){
  const wps = waypoints.filter(w=>w.day===d);
  if(!wps.length) continue;
  const segs = daySegments[d]||[];
  const km = segs.reduce((n,i)=>n+segments[i].km,0);
  const mn = segs.reduce((n,i)=>n+segments[i].min,0);
  const box=document.createElement('div'); box.className='day';
  let rows = wps.map(w=>'<tr><td>D'+w.day+'</td><td>'+w.name+(w.nights?'（住'+w.nights+'晚）':'')+'</td><td>'+w.note+'</td></tr>').join('');
  box.innerHTML = '<div class="dh"><span>D'+d+'</span><span class="meta">'+wps.length+' 站 · '+
    km.toFixed(1)+'km · '+fmtMin(mn)+'</span></div>'+
    '<table><tr><th>日</th><th>站点</th><th>备注</th></tr>'+rows+'</table>'+
    '<div class="note">{{TIMELINE_NOTE}}</div>';
  daySec.appendChild(box);
}
showDay('all');
</script>
</body>
</html>
"""

if __name__ == "__main__":
    # 自检：两种模式各产一份到临时目录
    import tempfile
    tmp = tempfile.mkdtemp(prefix="rb_gen_")
    gpx = sys.argv[1] if len(sys.argv) > 1 else None
    if gpx and os.path.isfile(gpx):
        r = build_gpx_book(gpx, mode="ride")
        p = os.path.join(tmp, "gpx_mode.html")
        open(p, "w", encoding="utf-8").write(r["html"])
        print("GPX 模式:", p, "| 站", r["stations"], "| km", r["km"])
    wp = [{"name": "武汉站", "lat": 30.5728, "lng": 114.2440, "note": "", "day": 1},
          {"name": "汉口江滩", "lat": 30.5853, "lng": 114.3072, "note": "", "day": 1},
          {"name": "东湖", "lat": 30.5510, "lng": 114.3900, "note": "", "day": 2}]
    r = build_waypoint_book("自检 · 武汉两日", "drive", wp)
    p = os.path.join(tmp, "wp_mode.html")
    open(p, "w", encoding="utf-8").write(r["html"])
    print("打点模式:", p, "| 站", r["stations"], "| km", r["km"], "| 段", r["segments_n"])
