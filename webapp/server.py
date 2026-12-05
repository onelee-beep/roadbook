# -*- coding: utf-8 -*-
"""
server.py -- 路书工坊（roadbook 工坊）Web 服务

Python 标准库实现（零第三方依赖），与万里路同款单容器形态：
  GET  /                    前端编辑器（static/index.html）
  POST /api/gpx             上传 GPX 生成路书（query: title, mode=ride|hike|drive, tz）
  POST /api/waypoints       打点生成路书（JSON: {title, mode, date, waypoints:[{name,lat,lng,note,day}]}）
  GET  /api/routes          路线列表（持久路线，v1.2 自万里路平移）
  GET  /api/routes/<id>     路线详情（站点/几何/里程）
  POST /api/routes          路线保存（JSON: {action:create|update|delete|path, ...}）
  POST /api/routes/<id>/book 由已存路线生成单文件路书（JSON: {date}）
  GET  /api/books           留存列表（新→旧）
  GET  /books/<id>.html     打开路书
  GET  /books/<id>.gpx      下载原始 GPX（仅 GPX 模式有）
  DELETE /api/books/<id>    删除留存

环境变量：ROADBOOK_PORT(默认8767) / ROADBOOK_BOOKS(默认 /storage/路书)
留存结构：<BOOKS_DIR>/books.json（索引）+ <id>.html（+ <id>.gpx）
路线结构：<BOOKS_DIR>/routes.db（sqlite：routes + route_stops，万里路同款两表；
          站间几何经腾讯路线规划 API 现算并缓存进 path_json，站点不变不重算）
v1.2 注：照片吸附/自动封面按万岁爷 2026-12-01 裁定永久不做（路书无照片库）。
"""
import json, os, re, sqlite3, threading, time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import generator

VERSION = "1.2"
PORT = int(os.environ.get("ROADBOOK_PORT", "8767"))
BOOKS_DIR = os.environ.get("ROADBOOK_BOOKS", "/storage/路书")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MANIFEST = os.path.join(BOOKS_DIR, "books.json")
MAX_BODY = 30 * 1024 * 1024          # 30MB：GPX 上限
SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,80}$")

_lock = threading.Lock()


def _chmod(path):
    """容器以 root 运行时写盘权限是 000，主动放开为 644（本地 Windows 忽略）。"""
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def load_manifest():
    if os.path.isfile(MANIFEST):
        try:
            with open(MANIFEST, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_manifest(items):
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    _chmod(tmp)
    os.replace(tmp, MANIFEST)


def new_id():
    base = time.strftime("%Y%m%d-%H%M%S")
    _lock.acquire()
    try:
        i = 1
        cand = base
        while os.path.exists(os.path.join(BOOKS_DIR, cand + ".html")):
            i += 1
            cand = f"{base}-{i}"
        return cand
    finally:
        _lock.release()


# ------------------------------------------------------------------ 持久路线层
# 万里路 routes/route_stops 两表平移（无照片字段消费方，buffer_m/radius_m 仅存不用）；
# 站点 nights=住几晚，成书时派生第几天（第 n 天 = 1 + 前面各站 nights 之和）。
ROUTES_DB = os.environ.get("ROADBOOK_DB") or os.path.join(BOOKS_DIR, "routes.db")
ROUTE_MODES = ("drive", "ride", "hike")


def _rconn():
    conn = sqlite3.connect(ROUTES_DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _rinit():
    with _rconn() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS routes(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL, city TEXT DEFAULT '', note TEXT DEFAULT '',
          color TEXT DEFAULT '#5B91FF', buffer_m REAL DEFAULT 250,
          status TEXT DEFAULT 'plan', closed INTEGER DEFAULT 0,
          mode TEXT DEFAULT 'drive',
          path_json TEXT, path_at TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS route_stops(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          route_id INTEGER NOT NULL, seq INTEGER DEFAULT 0,
          name TEXT DEFAULT '', lat REAL, lng REAL,
          radius_m REAL DEFAULT 300, nights INTEGER DEFAULT 0,
          note TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_route_stops ON route_stops(route_id, seq);
        """)


def _route_stops(con, rid):
    return [dict(r) for r in con.execute(
        "SELECT * FROM route_stops WHERE route_id=? ORDER BY seq, id", (rid,))]


def _legs_straight(stops, closed):
    """站间直线距离（米）；环线补末→首一段。"""
    legs = [generator.hav(a["lat"], a["lng"], b["lat"], b["lng"])
            for a, b in zip(stops, stops[1:])]
    if closed and len(stops) > 2:
        legs.append(generator.hav(stops[-1]["lat"], stops[-1]["lng"],
                                  stops[0]["lat"], stops[0]["lng"]))
    return legs


def _plan_path(stops, closed, mode):
    """站间真几何逐段抓取（腾讯 API），一段失败退化直线，永不抛错。
    返回缓存 payload：{line:[[lat,lng]...], legs_m, length_m, duration_min, src, legs}。"""
    pairs = list(zip(stops, stops[1:]))
    if closed and len(stops) > 2:
        pairs.append((stops[-1], stops[0]))
    if not pairs:
        return None
    line, legs_m, total_m, total_min, n_api = [], [], 0.0, 0.0, 0
    for a, b in pairs:
        seg = generator.fetch_route(a["lat"], a["lng"], b["lat"], b["lng"], mode)
        if seg is None:
            km = generator.hav(a["lat"], a["lng"], b["lat"], b["lng"]) / 1000.0
            mn = km / generator.STRIGHT_KMH.get(mode, 60.0) * 60.0
            pts = [[round(a["lat"], 6), round(a["lng"], 6)],
                   [round(b["lat"], 6), round(b["lng"], 6)]]
            src_seg = False
        else:
            km, mn, pts, src_seg = seg["km"], float(seg["min"]), seg["pts"], True
            n_api += 1
        if not line:
            line.extend(pts)
        else:
            line.extend(pts[1:])
        legs_m.append(round(km * 1000.0))
        total_m += km * 1000.0
        total_min += mn
    src = "tencent" if n_api == len(pairs) else ("mixed" if n_api else "straight")
    return {"line": line, "legs_m": legs_m, "length_m": round(total_m),
            "duration_min": int(round(total_min)), "src": src, "legs": len(pairs)}


def _refresh_route_path(con, rid):
    """重算并缓存路线几何（保存后调用；站点没变时不必调）。"""
    r = con.execute("SELECT * FROM routes WHERE id=?", (rid,)).fetchone()
    if not r:
        return None
    stops = _route_stops(con, rid)
    payload = _plan_path(stops, bool(r["closed"]), r["mode"]) if len(stops) >= 2 else None
    con.execute("UPDATE routes SET path_json=?, path_at=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False) if payload else None,
                 time.strftime("%Y-%m-%d %H:%M:%S") if payload else None, rid))
    return payload


def routes_list():
    out = []
    with _rconn() as con:
        rows = con.execute("SELECT * FROM routes ORDER BY (status='plan') DESC, id DESC").fetchall()
        for r in rows:
            stops = _route_stops(con, r["id"])
            total = sum(_legs_straight(stops, bool(r["closed"])))
            dur, src = None, "straight"
            if r["path_json"]:
                try:
                    c = json.loads(r["path_json"])
                    if c.get("length_m"):
                        total, dur = c["length_m"], c.get("duration_min")
                        src = c.get("src", "tencent")
                except Exception:
                    pass
            out.append({"id": r["id"], "name": r["name"], "city": r["city"],
                        "note": r["note"], "color": r["color"],
                        "status": r["status"], "closed": bool(r["closed"]),
                        "mode": r["mode"], "stop_count": len(stops),
                        "length_m": round(total), "duration_min": dur,
                        "geo_src": src, "created_at": r["created_at"]})
    return out


def route_detail(rid):
    with _rconn() as con:
        r = con.execute("SELECT * FROM routes WHERE id=?", (int(rid),)).fetchone()
        if not r:
            return None
        stops = _route_stops(con, rid)
        straight = _legs_straight(stops, bool(r["closed"]))
        cached = None
        if r["path_json"]:
            try:
                cached = json.loads(r["path_json"])
            except Exception:
                cached = None
        if cached and len(cached.get("line") or []) > 1:
            line, legs = cached["line"], cached.get("legs_m") or [round(x) for x in straight]
            total, dur, src = cached.get("length_m") or sum(legs), cached.get("duration_min"), cached.get("src", "tencent")
        else:
            line = [[round(s["lat"], 6), round(s["lng"], 6)] for s in stops]
            legs, total, dur, src = [round(x) for x in straight], sum(straight), None, "straight"
        for i, s in enumerate(stops):
            s["leg_m"] = legs[i] if i < len(legs) else 0
        return {"id": r["id"], "name": r["name"], "city": r["city"], "note": r["note"],
                "color": r["color"], "buffer_m": r["buffer_m"], "status": r["status"],
                "closed": bool(r["closed"]), "mode": r["mode"], "geo_src": src,
                "duration_min": dur, "path_at": r["path_at"], "created_at": r["created_at"],
                "stops": stops, "line": line, "legs_m": legs, "length_m": round(total)}


def route_save(b):
    """万里路 route_save 平移：action=create|update|delete|path。照片封面段不搬（永久不做）。"""
    act = str(b.get("action", "create"))
    try:
        rid = int(b.get("id") or 0)
    except (TypeError, ValueError):
        rid = 0
    with _rconn() as con:
        if act == "delete":
            if rid:
                con.execute("DELETE FROM route_stops WHERE route_id=?", (rid,))
                con.execute("DELETE FROM routes WHERE id=?", (rid,))
            return {"ok": True, "id": rid}
        if act == "path":
            if not con.execute("SELECT id FROM routes WHERE id=?", (rid,)).fetchone():
                return {"error": "路线不存在"}
            _refresh_route_path(con, rid)
            return {"ok": True, "id": rid}
        name = str(b.get("name", "")).strip()
        if not name:
            return {"error": "请输入路线名称"}
        stops = []
        for s in (b.get("stops") or []):
            try:
                lat, lng = float(s.get("lat")), float(s.get("lng"))
            except (TypeError, ValueError):
                continue
            if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                continue
            try:
                rad = float(s.get("radius_m") or 300)
            except (TypeError, ValueError):
                rad = 300.0
            try:
                nts = int(s.get("nights") or 0)
            except (TypeError, ValueError):
                nts = 0
            stops.append((str(s.get("name", "")).strip()[:40] or "站点", lat, lng,
                          max(20.0, min(20000.0, rad)), max(0, nts),
                          str(s.get("note", "")).strip()[:200]))
        if len(stops) < 2:
            return {"error": "至少需要 2 个站点"}
        try:
            buf = float(b.get("buffer_m") or 250)
        except (TypeError, ValueError):
            buf = 250.0
        status = "done" if str(b.get("status")) == "done" else "plan"
        closed = 1 if b.get("closed") else 0
        mode = str(b.get("mode") or "drive")
        if mode not in ROUTE_MODES:
            mode = "drive"
        color = str(b.get("color") or "#5B91FF")[:9]
        city = str(b.get("city") or "").strip()[:40]
        note = str(b.get("note") or "").strip()[:500]
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if act == "update" and rid and \
                con.execute("SELECT id FROM routes WHERE id=?", (rid,)).fetchone():
            con.execute("UPDATE routes SET name=?,city=?,note=?,color=?,buffer_m=?,"
                        "status=?,closed=?,mode=? WHERE id=?",
                        (name, city, note, color, buf, status, closed, mode, rid))
            con.execute("DELETE FROM route_stops WHERE route_id=?", (rid,))
        else:
            cur = con.execute("INSERT INTO routes(name,city,note,color,buffer_m,"
                              "status,closed,mode,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                              (name, city, note, color, buf, status, closed, mode, now))
            rid = cur.lastrowid
        for i, s in enumerate(stops):
            con.execute("INSERT INTO route_stops(route_id,seq,name,lat,lng,radius_m,"
                        "nights,note) VALUES(?,?,?,?,?,?,?,?)",
                        (rid, i, s[0], s[1], s[2], s[3], s[4], s[5]))
        # 保存即缓存真几何；个别段失败退化直线，保存不会因路线服务挂而失败。
        _refresh_route_path(con, rid)
    return {"ok": True, "id": rid}


def _days_from_nights(stops):
    """第 n 天 = 1 + 前面各站 nights 之和（线性行程语义：到站当天算一天）。"""
    days, d = [], 1
    for s in stops:
        days.append(d)
        d += max(0, int(s.get("nights") or 0))
    return days


def route_to_book(rid, date_txt="—"):
    """由已存路线生成单文件路书（成书 = 路线的导出动作）。"""
    d = route_detail(rid)
    if not d:
        return None, "路线不存在"
    stops = [{"name": s["name"], "lat": s["lat"], "lng": s["lng"],
              "note": s["note"], "nights": s["nights"]}
             for s in d["stops"]]
    for s, day in zip(stops, _days_from_nights(d["stops"])):
        s["day"] = day
    try:
        r = generator.build_route_book(d["name"], d["mode"], stops,
                                       date_txt=date_txt or "—",
                                       status=d["status"], closed=d["closed"])
    except Exception as e:
        return None, str(e)
    r["route_id"] = rid
    return r, None


class Handler(BaseHTTPRequestHandler):
    server_version = "RoadbookStudio/" + VERSION
    protocol_version = "HTTP/1.1"

    # ---------- 基础 ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n) if n > 0 else b""

    def log_message(self, fmt, *args):
        print("[%s] %s" % (time.strftime("%H:%M:%S"), fmt % args), flush=True)

    # ---------- 路由 ----------
    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            return self._static("index.html", "text/html; charset=utf-8")
        if p == "/favicon.ico":
            return self._send(204, b"", "text/plain")
        if p == "/api/books":
            items = sorted(load_manifest(), key=lambda x: x.get("created", ""), reverse=True)
            return self._json({"books": items, "version": VERSION})
        if p == "/api/routes":
            return self._json({"routes": routes_list(), "version": VERSION})
        m = re.match(r"^/api/routes/(\d+)$", p)
        if m:
            d = route_detail(int(m.group(1)))
            return self._json(d if d else {"error": "路线不存在"},
                              200 if d else 404)
        m = re.match(r"^/books/([A-Za-z0-9._-]+)$", p)
        if m:
            return self._book_file(m.group(1))
        return self._json({"error": "not found"}, 404)

    def _query(self):
        """浏览器会百分号编码 URL（全 ASCII，直接 parse_qs 即对）；
        curl 等工具可能塞原始 UTF-8 字节——先 latin-1→UTF-8 规范化再解析。"""
        raw = urllib.parse.urlsplit(self.path).query
        try:
            raw = raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        return urllib.parse.parse_qs(raw)

    def do_POST(self):
        p = urllib.parse.urlsplit(self.path)
        q = self._query()
        if p.path == "/api/gpx":
            return self._api_gpx(q)
        if p.path == "/api/waypoints":
            return self._api_waypoints()
        if p.path == "/api/routes":
            return self._api_routes_save()
        m = re.match(r"^/api/routes/(\d+)/book$", p.path)
        if m:
            return self._api_route_book(int(m.group(1)))
        return self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        p = urllib.parse.urlparse(self.path).path
        m = re.match(r"^/api/books/([A-Za-z0-9._-]+)$", p)
        if m:
            return self._api_delete(m.group(1))
        return self._json({"error": "not found"}, 404)

    # ---------- 处理 ----------
    def _static(self, name, ctype):
        path = os.path.join(STATIC_DIR, name)
        if not os.path.isfile(path):
            return self._json({"error": "missing static"}, 404)
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    def _book_file(self, name):
        path = os.path.join(BOOKS_DIR, name)
        if not os.path.isfile(path):
            return self._json({"error": "not found"}, 404)
        ctype = "text/html; charset=utf-8" if name.endswith(".html") else "application/gpx+xml"
        disp = "inline" if name.endswith(".html") else "attachment"
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype, {"Content-Disposition": f'{disp}; filename="{name}"'})

    def _api_gpx(self, q):
        try:
            body = self._read_body()
            if not body:
                return self._json({"error": "空请求体"}, 400)
            title = (q.get("title") or [None])[0]
            mode = (q.get("mode") or ["ride"])[0]
            tz = float((q.get("tz") or ["8"])[0])
            bid = new_id()
            gpx_path = os.path.join(BOOKS_DIR, bid + ".gpx")
            with open(gpx_path, "wb") as f:
                f.write(body)
            _chmod(gpx_path)
            r = generator.build_gpx_book(gpx_path, title=title, mode=mode, tz=tz)
            html_path = os.path.join(BOOKS_DIR, bid + ".html")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(r["html"])
            _chmod(html_path)
            item = {"id": bid, "title": r["title"], "mode": r["mode"], "src": "gpx",
                    "created": time.strftime("%Y-%m-%d %H:%M"),
                    "km": r["km"], "stations": r["stations"], "days": r["days"],
                    "dur_min": r["dur_min"], "segments": r["segments_n"],
                    "has_gpx": True}
            _lock.acquire()
            try:
                items = load_manifest(); items.append(item); save_manifest(items)
            finally:
                _lock.release()
            print(f"    GPX 生成: {bid} | {r['stations']}站 | {r['km']}km | {r['days']}天", flush=True)
            return self._json({"ok": True, "book": item,
                               "url": f"/books/{bid}.html", "download": f"/books/{bid}.html"})
        except Exception as e:
            return self._json({"error": str(e)}, 400)

    def _api_waypoints(self):
        try:
            payload = json.loads(self._read_body().decode("utf-8") or "{}")
            title = (payload.get("title") or "").strip() or "未命名路书"
            mode = payload.get("mode") or "drive"
            date_txt = (payload.get("date") or "").strip() or "—"
            wps = payload.get("waypoints") or []
            if len(wps) < 2:
                return self._json({"error": "至少需要 2 个途经点"}, 400)
            for w in wps:
                float(w["lat"]); float(w["lng"])
            r = generator.build_waypoint_book(title, mode, wps, date_txt=date_txt)
            bid = new_id()
            html_path = os.path.join(BOOKS_DIR, bid + ".html")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(r["html"])
            _chmod(html_path)
            item = {"id": bid, "title": title, "mode": mode, "src": "wp",
                    "created": time.strftime("%Y-%m-%d %H:%M"),
                    "km": r["km"], "stations": r["stations"], "days": r["days"],
                    "dur_min": r["dur_min"], "segments": r["segments_n"],
                    "has_gpx": False}
            _lock.acquire()
            try:
                items = load_manifest(); items.append(item); save_manifest(items)
            finally:
                _lock.release()
            print(f"    打点生成: {bid} | {r['stations']}站 | {r['km']}km | {r['days']}天", flush=True)
            return self._json({"ok": True, "book": item, "url": f"/books/{bid}.html"})
        except Exception as e:
            return self._json({"error": str(e)}, 400)

    def _api_routes_save(self):
        try:
            payload = json.loads(self._read_body().decode("utf-8") or "{}")
            r = route_save(payload)
            if r.get("error"):
                return self._json(r, 400)
            print(f"    路线保存: #{r['id']} | action={payload.get('action', 'create')}", flush=True)
            return self._json(r)
        except Exception as e:
            return self._json({"error": str(e)}, 400)

    def _api_route_book(self, rid):
        try:
            payload = json.loads(self._read_body().decode("utf-8") or "{}")
            r, err = route_to_book(rid, (payload.get("date") or "").strip())
            if err:
                return self._json({"error": err}, 400)
            bid = new_id()
            html_path = os.path.join(BOOKS_DIR, bid + ".html")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(r["html"])
            _chmod(html_path)
            item = {"id": bid, "title": r["title"], "mode": r["mode"], "src": "route",
                    "created": time.strftime("%Y-%m-%d %H:%M"),
                    "km": r["km"], "stations": r["stations"], "days": r["days"],
                    "dur_min": r["dur_min"], "segments": r["segments_n"],
                    "has_gpx": False, "status": r["status"], "closed": r["closed"],
                    "route_id": rid}
            _lock.acquire()
            try:
                items = load_manifest(); items.append(item); save_manifest(items)
            finally:
                _lock.release()
            print(f"    站点路书: {bid} | 路线#{rid} | {r['stations']}站 | {r['km']}km | "
                  f"{'环线' if r['closed'] else '开放'} | {r['status']}", flush=True)
            return self._json({"ok": True, "book": item, "url": f"/books/{bid}.html"})
        except Exception as e:
            return self._json({"error": str(e)}, 400)

    def _api_delete(self, bid):
        if not SAFE_ID.match(bid):
            return self._json({"error": "bad id"}, 400)
        _lock.acquire()
        try:
            items = load_manifest()
            items = [x for x in items if x.get("id") != bid]
            save_manifest(items)
        finally:
            _lock.release()
        for ext in (".html", ".gpx"):
            fp = os.path.join(BOOKS_DIR, bid + ext)
            if os.path.isfile(fp):
                os.remove(fp)
        return self._json({"ok": True})


def main():
    os.makedirs(BOOKS_DIR, exist_ok=True)
    try:
        os.chmod(BOOKS_DIR, 0o755)
    except OSError:
        pass
    _rinit()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"路书工坊 (RoadbookStudio) v{VERSION} on 0.0.0.0:{PORT}", flush=True)
    print(f"books dir : {BOOKS_DIR}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
