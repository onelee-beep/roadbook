# -*- coding: utf-8 -*-
"""
gpx2roadbook.py -- GPX 轨迹转单文件路书 HTML（roadbook 产品线通用工具）

输入  : 一个 GPX 轨迹文件（trkpt 带 time；ele 可选）
输出  : 单文件 HTML 路书（Stripe 风版式，腾讯 GL 底图，轨迹为真线）
用法  : py -3.12 gpx2roadbook.py --gpx "轨迹.gpx" [--title 标题] [--mode ride|hike|drive]
         [--out 成品.html] [--dwell-min 20] [--dwell-radius 200] [--gap-hours 4] [--tz 8]

站点策略：
  1) 停留簇：轨迹在 dwell_radius 米内滞留 >= dwell_min 分钟 -> 站点（打卡/休息）
  2) 降级  ：停留簇不足 2 个（短途）-> 起点 + 显著拐点(转向>=45度且距上一站>=150m) + 终点
切天策略：相邻轨迹点间隔 > gap_hours 小时（过夜）即切新一天。
坐标系  : GPX 为 WGS-84，输出转 GCJ-02（与腾讯底图一致）。
里程/耗时: 由轨迹点现算（haversine + 时间戳），不依赖驾车 API；过路费字段在非 drive 模式下不显示。
"""
import argparse, json, math, os, sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

NS = "{http://www.topografix.com/GPX/1/1}"
DAY_COLORS = ["#1f7ae0", "#1c9d5b", "#d98a00", "#8b5cf6", "#d2453b",
              "#0ea5a5", "#c2410c", "#4f46e5", "#0a4d8c", "#7c3aed"]

# ---------------- 坐标 ----------------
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

# ---------------- GPX 解析 ----------------
def parse_gpx(path, tz):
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

# ---------------- 站点/切天 ----------------
def split_days(pts, gap_hours):
    days, cur = [], [pts[0]]
    for a, b in zip(pts, pts[1:]):
        if a["t"] and b["t"] and (b["t"] - a["t"]).total_seconds() > gap_hours*3600:
            days.append(cur); cur = [b]
        else:
            cur.append(b)
    days.append(cur)
    return days

def dwell_stations(pts, dwell_min, radius_m):
    """返回 [(idx_s, idx_e, center_idx)]，滞留簇检测。"""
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
    """显著拐点（距上一选中点 >= min_gap_m，转向 >= ang 度）。"""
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

def build_stations(pts, days, dwell_min, radius_m, gap_hours, mode_label):
    """返回 stations: [{idx, name, note}]，按轨迹顺序。"""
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
    # 站点过多时按里程均匀抽样到 max
    if len(stations) > 12:
        step = len(stations)/11.0
        stations = [stations[0]] + [stations[int(k*step)] for k in range(1, 10)] + [stations[-1]]
    return stations

def day_of_index(days, idx):
    for d, seg in enumerate(days, 1):
        if idx <= days[d-1][-1] and pts_index_in_day(days, d-1, idx):
            return d
    return len(days)

def pts_index_in_day(days, di, idx):
    # 天与天之间索引连续，用首尾索引判断
    start = day_start_index(days, di)
    end = start + len(days[di])
    return start <= idx < end

def day_start_index(days, di):
    return sum(len(days[k]) for k in range(di))

# ---------------- 主流程 ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gpx", required=True)
    ap.add_argument("--title", default=None)
    ap.add_argument("--mode", default="ride", choices=["ride", "hike", "drive"])
    ap.add_argument("--out", default=None)
    ap.add_argument("--dwell-min", type=float, default=20.0)
    ap.add_argument("--dwell-radius", type=float, default=200.0)
    ap.add_argument("--gap-hours", type=float, default=4.0)
    ap.add_argument("--tz", type=float, default=8.0)
    a = ap.parse_args()

    tname, pts = parse_gpx(a.gpx, a.tz)
    if len(pts) < 2:
        sys.exit("GPX 无有效带时间轨迹点")
    title = a.title or f"{tname} · 路书"
    days = split_days(pts, a.gap_hours)
    stations = build_stations(pts, days, a.dwell_min, a.dwell_radius, a.gap_hours, a.mode)

    # 全程里程
    total_m = sum(hav(pa["lat"], pa["lng"], pb["lat"], pb["lng"]) for pa, pb in zip(pts, pts[1:]))
    ele_vals = [p["ele"] for p in pts if p["ele"] is not None]
    dur_min = (pts[-1]["t"] - pts[0]["t"]).total_seconds()/60.0 if pts[0]["t"] and pts[-1]["t"] else 0

    # waypoints / segments / dayMarkers / daySegments
    waypoints, segments, dayMarkers, daySegments = [], [], {}, {}
    st_list = sorted(stations, key=lambda s: s["idx"])
    for i, st in enumerate(st_list):
        p = pts[st["idx"]]
        gcj_lng, gcj_lat = wgs2gcj(p["lng"], p["lat"])   # wgs2gcj 返回 (lng, lat)
        d = day_start_index(days, 0)
        did = next((di+1 for di in range(len(days))
                    if day_start_index(days, di) <= st["idx"] < day_start_index(days, di)+len(days[di])),
                   len(days))
        waypoints.append({"id": i, "name": st["name"], "lat": round(gcj_lat, 6), "lng": round(gcj_lng, 6),
                          "day": did, "note": st["note"]})
    for di in range(1, len(days)+1):
        dayMarkers[di] = [w["id"] for w in waypoints if w["day"] == di]
    for i in range(len(st_list)-1):
        ia, ib = st_list[i]["idx"], st_list[i+1]["idx"]
        km = sum(hav(pa["lat"], pa["lng"], pb["lat"], pb["lng"])
                 for pa, pb in zip(pts[ia:ib], pts[ia+1:ib+1])) / 1000.0
        mn = 0.0
        if pts[ia]["t"] and pts[ib]["t"]:
            mn = (pts[ib]["t"]-pts[ia]["t"]).total_seconds()/60.0
        did = waypoints[i]["day"]
        segments.append({"a": i, "b": i+1, "day": did, "km": round(km, 1), "min": int(mn),
                         "pts": []})   # 主画线由按天全轨迹承担，站间段只留统计（2026-12-01 修）
    for di in range(1, len(days)+1):
        daySegments[di] = [k for k, s in enumerate(segments) if s["day"] == di]

    # 主画线 = 完整轨迹按天分线（2026-12-01 修：站点稀疏时站间段只覆盖轨迹尾巴，68.9km 全程只画出 5.2km 尾巴的教训）
    ROUTE_LINES = []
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
        ROUTE_LINES.append({"i": len(ROUTE_LINES), "day": di+1, "km": round(dkm, 1),
                            "min": int(dmn), "pts": line_pts})
    seg_public = [{k: s[k] for k in ("a", "b", "day", "km", "min")} for s in segments]

    ele_txt = f"{min(ele_vals):.0f}–{max(ele_vals):.0f}m" if ele_vals else "—"
    date_txt = f"{pts[0]['t']:%Y-%m-%d}" if pts[0]["t"] else "—"
    mode_txt = {"ride": "骑行", "hike": "徒步", "drive": "自驾"}[a.mode]

    data = {"waypoints": waypoints, "segments": seg_public, "dayMarkers": dayMarkers,
            "daySegments": daySegments, "ROUTE_LINES": ROUTE_LINES}
    data_js = json.dumps(data, ensure_ascii=False)

    html = TEMPLATE
    html = html.replace("{{TITLE}}", title)
    html = html.replace("{{DATA_JSON}}", data_js)
    html = html.replace("{{STAT_KM}}", f"{total_m/1000.0:.2f} km")
    html = html.replace("{{STAT_DUR}}", f"{int(dur_min//60)}时{int(dur_min%60):02d}分")
    html = html.replace("{{STAT_DATE}}", date_txt)
    html = html.replace("{{STAT_MODE}}", mode_txt)
    html = html.replace("{{STAT_STATIONS}}", f"{len(waypoints)} 站")
    html = html.replace("{{STAT_ELE}}", ele_txt)
    html = html.replace("{{SUBTITLE}}",
                        f"{date_txt} · {mode_txt} · {len(days)} 天 · {len(waypoints)} 站 · 轨迹真线 · 单文件离线路书")

    out = a.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                f"{tname.replace(' ', '_')}_路书_v1.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"OK: {out}")
    print(f"    站点 {len(waypoints)} | 路段 {len(segments)} | 天数 {len(days)} | 里程 {total_m/1000.0:.2f} km | 时长 {dur_min:.0f} min")
    for w in waypoints:
        print("    ·", w["day"], w["name"], w["note"])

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
<header>
  <h1>{{TITLE}}</h1>
  <p>{{SUBTITLE}}</p>
</header>
<div class="wrap">
  <div class="cards">
    <div class="stat"><div class="k">总里程（轨迹实测）</div><div class="v">{{STAT_KM}}</div></div>
    <div class="stat"><div class="k">总时长</div><div class="v">{{STAT_DUR}}</div></div>
    <div class="stat"><div class="k">日期</div><div class="v">{{STAT_DATE}}</div></div>
    <div class="stat"><div class="k">方式</div><div class="v">{{STAT_MODE}}</div></div>
    <div class="stat"><div class="k">站点</div><div class="v">{{STAT_STATIONS}}</div></div>
    <div class="stat"><div class="k">海拔区间</div><div class="v">{{STAT_ELE}}</div></div>
  </div>

  <section>
    <h2>真地图 · 轨迹路线（按天切换）</h2>
    <div class="daybar" id="daybar"></div>
    <div class="mapwrap">
      <div id="map"></div>
      <svg id="compat"></svg>
    </div>
    <div class="diag" id="diag"></div>
    <div class="segbox" id="segbox"><h4>路段信息</h4><div id="seglines">点击上方「全程」或某一天查看分段里程/用时。</div></div>
    <div class="note">轨迹线来自 GPX 原始记录（WGS-84 已转 GCJ-02 与底图对齐）；站点由「停留簇检测」自动识别，短途自动降级为起点/拐点/终点。地名与备注可在下方时间轴处补记。</div>
  </section>

  <section id="daySections"><h2>行程时间轴</h2></section>

  <footer>gpx2roadbook 生成 · 单文件离线路书 · roadbook 产品线</footer>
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
if(!hasGL2) { /* WebGL2 缺失只是众多失效场景之一；兼容绘制默认开，按钮可切回原生 */ }

// 轨迹线（每段一条，按天配色）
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
  info.setContent('<b>'+(p.name||'')+'</b><br>D'+(p.day||'')+' · '+(p.note||''));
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
    box.innerHTML = '<h4>'+(d==='all'?'全程':'D'+d)+' 路段（轨迹实测）</h4>'+rows+
      '<div class="segrow" style="border-top:2px solid #cfe0f5;margin-top:4px"><span class="nm">合计</span>'+
      '<span class="mt">'+totalKm.toFixed(1)+'km · '+fmtMin(totalMin)+'</span></div>';
  }
  const pts = [];
  visibleLines.forEach(li=>ROUTE_LINES[li].pts.forEach(p=>pts.push(p)));   // 视野按可见轨迹算（全程线远大于站点范围）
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
    ' · 轨迹 '+ROUTE_LINES.length+' 段 / '+ROUTE_LINES.reduce((n,r)=>n+r.pts.length,0)+' 点'+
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
cbtn.title='若底图正常但轨迹不显示（内嵌内核常缺 WebGL2），点此切换 SVG 兼容绘制';
cbtn.onclick=()=>{ compatMode=!compatMode; cbtn.classList.toggle('on',compatMode); showDay(currentDay); };
if(compatMode) cbtn.classList.add('on');
bar.appendChild(cbtn);
document.querySelector('#daybar button').classList.add('on');

// 行程时间轴（按天分组表格）
const daySec=document.getElementById('daySections');
for(let d=1; d<=NDAYS; d++){
  const wps = waypoints.filter(w=>w.day===d);
  if(!wps.length) continue;
  const segs = daySegments[d]||[];
  const km = segs.reduce((n,i)=>n+segments[i].km,0);
  const mn = segs.reduce((n,i)=>n+segments[i].min,0);
  const box=document.createElement('div'); box.className='day';
  let rows = wps.map(w=>'<tr><td>D'+w.day+'</td><td>'+w.name+'</td><td>'+w.note+'</td></tr>').join('');
  box.innerHTML = '<div class="dh"><span>D'+d+'</span><span class="meta">'+wps.length+' 站 · '+
    km.toFixed(1)+'km · '+fmtMin(mn)+'</span></div>'+
    '<table><tr><th>日</th><th>站点</th><th>备注</th></tr>'+rows+'</table>'+
    '<div class="note">站点为 GPX 自动识别（停留簇/起点拐点终点降级），地名待补。</div>';
  daySec.appendChild(box);
}
showDay('all');
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
