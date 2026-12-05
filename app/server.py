from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request, send_from_directory

from .capture import CaptureTask

DATA_DIR = Path(os.environ.get("IPTV_DATA", "/data"))
PLAYLIST = DATA_DIR / "list.m3u"
BACKUP_DIR = DATA_DIR / "backup"
PROBE_JSON = DATA_DIR / "probe.json"
# 备份只留最近这么多份
BACKUP_KEEP = max(1, int(os.environ.get("IPTV_BACKUP_KEEP", "10")))

STATIC_DIR = Path(__file__).parent / "static"
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/s")

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')

# 当前抓取会话（同一时间只跑一个）
_capture: CaptureTask | None = None
_capture_lock = threading.Lock()
_capture_file: Path | None = None
_capture_saver: threading.Thread | None = None


# ---------------------------------------------------------------- M3U 解析/生成


def parse_m3u(text: str) -> list[dict]:
    channels: list[dict] = []
    pending: dict | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            continue
        if line.startswith("#EXTINF"):
            attrs = dict(ATTR_RE.findall(line))
            name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            pending = {
                "name": name or attrs.get("tvg-name", ""),
                "tvgName": attrs.get("tvg-name", ""),
                "chno": attrs.get("tvg-chno", ""),
                "logo": attrs.get("tvg-logo", ""),
                "group": attrs.get("group-title", "") or "未分组",
            }
        elif not line.startswith("#") and pending is not None:
            pending["url"] = line
            if pending.get("name"):
                channels.append(pending)
            pending = None
    return channels


def build_m3u(channels: list[dict]) -> str:
    out = ["#EXTM3U"]
    for c in channels:
        name = (c.get("name") or "").strip()
        if not name or not c.get("url"):
            continue
        tvg = (c.get("tvgName") or name).replace('"', "")
        attrs = [
            'tvg-name="%s"' % tvg,
            'tvg-chno="%s"' % (c.get("chno") or ""),
            'tvg-logo="%s"' % (c.get("logo") or ""),
            'group-title="%s"' % ((c.get("group") or "未分组").replace('"', "")),
        ]
        out.append("#EXTINF:-1 %s,%s" % (" ".join(attrs), name))
        out.append(c["url"].strip())
    return "\n".join(out) + "\n"


def _dedupe_key(c: dict) -> str:
    """合并导入时的去重键：播放地址（去空白、忽略大小写）。"""
    return (c.get("url") or "").strip().lower()


# ---------------------------------------------------------------- 存储


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)


def _atomic_write(path: Path, data: bytes) -> None:
    """临时文件 + fsync + rename，避免写一半断电把清单写坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_channels() -> list[dict]:
    ensure_dirs()
    if not PLAYLIST.exists():
        return []
    return parse_m3u(PLAYLIST.read_text(encoding="utf-8", errors="replace"))


def _prune_backups(keep: int | None = None) -> None:
    keep = BACKUP_KEEP if keep is None else keep
    files = sorted(BACKUP_DIR.glob("list-*.m3u"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def _backup_current() -> Path:
    """把当前清单复制成一份备份（原子写），返回备份路径。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = BACKUP_DIR / ("list-%s.m3u" % stamp)
    n = 1
    while dest.exists():
        dest = BACKUP_DIR / ("list-%s-%d.m3u" % (stamp, n))
        n += 1
    _atomic_write(dest, PLAYLIST.read_bytes())
    _prune_backups()
    return dest


def write_channels(channels: list[dict]) -> None:
    ensure_dirs()
    text = build_m3u(channels)
    if PLAYLIST.exists():
        _backup_current()
    _atomic_write(PLAYLIST, text.encode("utf-8"))


# ---------------------------------------------------------------- 网卡 / udpxy 健康


def _iface_list() -> list[str]:
    names: list[str] = []
    try:
        from scapy.all import get_if_list
        names = get_if_list()
    except Exception:
        try:
            names = [n for _i, n in socket.if_nameindex()]
        except Exception:
            names = []
    return [n for n in names if n and n != "lo"]


def _env_iface() -> str:
    return (os.environ.get("IPTV_IFACE") or "").strip()


def _effective_iface() -> str:
    """IPTV_IFACE 生效值：在网卡列表里（或拿不到列表）时优先用它。"""
    want = _env_iface()
    names = _iface_list()
    if want and (not names or want in names):
        return want
    return ""


def _udpxy_status(timeout: float = 1.5) -> dict:
    if os.environ.get("UDPXY_ENABLE", "1") == "0":
        return {"enabled": False, "ok": None, "error": ""}
    port = int(os.environ.get("UDPXY_PORT", "4022"))
    t0 = time.time()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/status")
        resp = conn.getresponse()
        resp.read(4096)
        conn.close()
        # 能拿到 200 就说明 udpxy 活着；不同版本 /status 正文格式不一样，不按内容判断
        ok = resp.status == 200
        return {
            "enabled": True,
            "ok": ok,
            "status": resp.status,
            "ms": int((time.time() - t0) * 1000),
            "error": "" if ok else "udpxy /status 返回 %d" % resp.status,
        }
    except Exception as exc:
        return {
            "enabled": True,
            "ok": False,
            "status": 0,
            "ms": int((time.time() - t0) * 1000),
            "error": str(exc),
        }


# ---------------------------------------------------------------- API


@app.get("/api/config")
def api_config():
    """给前端预填用的运行参数。"""
    host = request.host.split(":")[0] if request.host else ""
    port = os.environ.get("UDPXY_PORT", "4022")
    return jsonify(
        udpxyPort=int(port),
        udpxyBase="http://%s:%s" % (host, port) if host else "",
        udpxyEnabled=os.environ.get("UDPXY_ENABLE", "1") != "0",
        port=int(os.environ.get("PORT", "8080")),
        iface=_effective_iface(),
        backupKeep=BACKUP_KEEP,
    )


@app.get("/api/health")
def health():
    return jsonify(
        ok=True,
        playlist=str(PLAYLIST),
        exists=PLAYLIST.exists(),
        iface=_effective_iface(),
        udpxy=_udpxy_status(),
    )


@app.get("/api/channels")
def api_channels():
    chans = read_channels()
    groups: dict[str, int] = {}
    for c in chans:
        g = c.get("group") or "未分组"
        groups[g] = groups.get(g, 0) + 1
    mtime = PLAYLIST.stat().st_mtime if PLAYLIST.exists() else None
    return jsonify(
        channels=chans,
        count=len(chans),
        groups=[{"name": k, "count": v} for k, v in sorted(groups.items(), key=lambda x: -x[1])],
        updated=mtime,
    )


@app.put("/api/channels")
def api_save():
    body = request.get_json(silent=True) or {}
    chans = body.get("channels")
    if not isinstance(chans, list):
        return jsonify(error="channels 必须是数组"), 400
    write_channels(chans)
    return jsonify(ok=True, count=len(chans))


@app.post("/api/import")
def api_import():
    """导入 M3U：body 为原始文本；?mode=replace|merge（默认 replace）。

    合并时按播放地址去重（去空白、忽略大小写），重复的计入 skipped。
    """
    text = request.get_data(as_text=True) or ""
    if not text.strip():
        return jsonify(error="空的 M3U"), 400
    incoming = parse_m3u(text)
    if not incoming:
        return jsonify(error="没解析出任何频道，检查 #EXTINF 格式"), 400
    mode = (request.args.get("mode") or "replace").lower()
    if mode == "merge":
        existing = read_channels()
        seen = {_dedupe_key(c) for c in existing}
        added = skipped = 0
        for c in incoming:
            key = _dedupe_key(c)
            if key in seen:
                skipped += 1
                continue
            existing.append(c)
            seen.add(key)
            added += 1
        write_channels(existing)
        return jsonify(ok=True, mode="merge", count=len(existing), incoming=len(incoming),
                       added=added, skipped=skipped)
    write_channels(incoming)
    return jsonify(ok=True, mode="replace", count=len(incoming), incoming=len(incoming),
                   added=len(incoming), skipped=0)


# ---------------------------------------------------------------- 备份 / 恢复


@app.get("/api/backups")
def api_backups():
    ensure_dirs()
    files = sorted(BACKUP_DIR.glob("list-*.m3u"), key=lambda p: p.stat().st_mtime, reverse=True)
    return jsonify(
        keep=BACKUP_KEEP,
        backups=[{"name": p.name, "size": p.stat().st_size, "time": p.stat().st_mtime}
                 for p in files],
    )


@app.post("/api/restore")
def api_restore():
    """?name=备份文件名：把清单恢复到某个历史版本（当前版本会先备份）。"""
    body = request.get_json(silent=True) or {}
    name = (request.args.get("name") or body.get("name") or "").strip()
    if not name or "/" in name or "\\" in name or not name.startswith("list-"):
        return jsonify(error="备份文件名不合法"), 400
    src = BACKUP_DIR / name
    if not src.exists():
        return jsonify(error="备份不存在"), 404
    chans = parse_m3u(src.read_text(encoding="utf-8", errors="replace"))
    if not chans:
        return jsonify(error="备份文件里没有频道"), 400
    write_channels(chans)
    return jsonify(ok=True, restored=name, count=len(chans))


@app.get("/list.m3u")
def serve_playlist():
    """给播放器/TV 订阅用的原始地址。"""
    if not PLAYLIST.exists():
        return Response("#EXTM3U\n", mimetype="audio/x-mpegurl")
    return Response(PLAYLIST.read_text(encoding="utf-8"), mimetype="audio/x-mpegurl")


@app.get("/api/export.m3u")
def export_m3u():
    text = PLAYLIST.read_text(encoding="utf-8") if PLAYLIST.exists() else "#EXTM3U\n"
    return Response(
        text,
        mimetype="audio/x-mpegurl",
        headers={"Content-Disposition": "attachment; filename=list.m3u"},
    )


# ---------------------------------------------------------------- 同源取流（绕过 CORS）


@app.get("/rtp/<path:target>")
@app.get("/udp/<path:target>")
def proxy_stream(target: str):
    """把 /rtp/<ip>:<port> 转发到本机 udpxy。

    页面在 8080、udpxy 在 4022，跨端口属于跨源，而 udpxy 不发 CORS 头，
    浏览器会直接拦掉取流请求（mpegts.js 报 NetworkError、播放器一直转圈）。
    走同源代理后页面只需要请求自己，播放就能正常出画面。
    """
    port = int(os.environ.get("UDPXY_PORT", "4022"))
    mode = "udp" if request.path.startswith("/udp/") else "rtp"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/%s/%s" % (mode, target))
        resp = conn.getresponse()
    except Exception as exc:
        conn.close()
        return Response("udpxy 连接失败：%s\n" % exc, status=502, mimetype="text/plain")
    if resp.status != 200:
        code = resp.status
        conn.close()
        return Response("udpxy 返回 %d（检查 UDPXY_IFACE 和 /status）\n" % code,
                        status=502, mimetype="text/plain")

    def relay():
        try:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            conn.close()

    return Response(relay(), mimetype="video/mp2t",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- 频道有效性检测


_probe_lock = threading.Lock()
_probe_thread: threading.Thread | None = None
_probe: dict = {
    "running": False,
    "total": 0,
    "done": 0,
    "started": 0.0,
    "current": "",
    "results": {},
}


def _probe_target(url: str) -> tuple[str, int, str] | None:
    try:
        sp = urlsplit(url)
    except ValueError:
        return None
    if sp.scheme not in ("http", "") or not sp.hostname:
        return None
    path = sp.path or "/"
    if sp.query:
        path += "?" + sp.query
    return sp.hostname, sp.port or 80, path


def _probe_one(url: str, seconds: float = 3.0) -> dict:
    """拉一段流，能收到 TS 包就算可用。"""
    t0 = time.time()
    target = _probe_target(url)
    if target is None:
        return {"ok": False, "ms": 0, "bytes": 0, "ts": time.time(),
                "error": "不支持的地址（只能检测 http:// 或相对地址）"}
    host, port, path = target
    conn = http.client.HTTPConnection(host, port, timeout=seconds)
    got = b""
    err = ""
    status = 0
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        status = resp.status
        if status != 200:
            err = "HTTP %d" % status
        else:
            deadline = time.time() + seconds
            while len(got) < 65536 and time.time() < deadline:
                try:
                    chunk = resp.read(4096)
                except Exception:
                    break
                if not chunk:
                    break
                got += chunk
    except Exception as exc:
        err = str(exc)
    finally:
        conn.close()
    ms = int((time.time() - t0) * 1000)
    ok = len(got) >= 188 and b"\x47" in got[:1880]
    if not ok and not err:
        err = "没有收到 TS 数据"
    return {"ok": ok, "ms": ms, "bytes": len(got), "status": status,
            "ts": time.time(), "error": err}


def _load_probe_cache() -> dict:
    if not PROBE_JSON.exists():
        return {}
    try:
        data = json.loads(PROBE_JSON.read_text(encoding="utf-8"))
        return data.get("results") or {}
    except Exception:
        return {}


def _probe_worker(urls: list[str], seconds: float) -> None:
    results = dict(_probe.get("results") or {})
    for i, url in enumerate(urls):
        with _probe_lock:
            if not _probe.get("running"):
                break
            _probe["current"] = url
        results[url] = _probe_one(url, seconds)
        with _probe_lock:
            _probe["results"] = dict(results)
            _probe["done"] = i + 1
    with _probe_lock:
        _probe["running"] = False
        _probe["current"] = ""
        _probe["results"] = dict(results)
    try:
        _atomic_write(PROBE_JSON, json.dumps(
            {"updated": time.time(), "results": results}, ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass


@app.get("/api/probe")
def api_probe():
    with _probe_lock:
        data = {
            "running": _probe["running"],
            "total": _probe["total"],
            "done": _probe["done"],
            "current": _probe["current"],
            "results": dict(_probe["results"]),
        }
    if not data["results"]:
        data["results"] = _load_probe_cache()
    return jsonify(data)


@app.post("/api/probe/start")
def api_probe_start():
    global _probe_thread
    body = request.get_json(silent=True) or {}
    urls = [u for u in (body.get("urls") or []) if isinstance(u, str) and u.strip()]
    if not urls:
        return jsonify(error="没有要检测的地址"), 400
    try:
        seconds = float(body.get("seconds") or 3.0)
    except (TypeError, ValueError):
        seconds = 3.0
    seconds = max(1.0, min(seconds, 10.0))
    with _probe_lock:
        if _probe["running"]:
            return jsonify(error="已经在检测了，等这一轮跑完"), 409
        _probe.update({"running": True, "total": len(urls), "done": 0,
                       "started": time.time(), "current": ""})
        _probe["results"] = _load_probe_cache()
    _probe_thread = threading.Thread(target=_probe_worker, args=(urls, seconds),
                                     name="iptv-probe", daemon=True)
    _probe_thread.start()
    return jsonify(ok=True, total=len(urls), seconds=seconds)


# ---------------------------------------------------------------- 抓取（交换机镜像）


def _capture_path() -> Path:
    """当前会话的落盘文件（每次新抓取换一个，便于回看/恢复）。"""
    global _capture_file
    if _capture_file is None:
        _capture_file = DATA_DIR / ("capture-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    return _capture_file


def _persist_capture() -> None:
    with _capture_lock:
        if _capture is None:
            return
        data = _capture.dump()
    data["file"] = _capture_path().name
    data["saved"] = time.time()
    _atomic_write(_capture_path(), json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))


def _persist_loop() -> None:
    while True:
        time.sleep(5)
        with _capture_lock:
            alive = _capture is not None and _capture.running
        if not alive:
            break
        try:
            _persist_capture()
        except Exception:
            pass


def _ensure_capture_loaded() -> None:
    """服务重启后，自动把最近一次抓取会话读回来（只读，可继续「加入清单」）。"""
    global _capture, _capture_file
    if _capture is not None:
        return
    files = sorted(DATA_DIR.glob("capture-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return
    try:
        data = json.loads(files[0].read_text(encoding="utf-8"))
        _capture = CaptureTask.from_dump(data)
        _capture_file = files[0]
    except Exception:
        return


@app.get("/api/capture/ifaces")
def api_ifaces():
    names = sorted(set(_iface_list()))
    want = _env_iface()
    default = want if want in names else (names[0] if names else want)
    return jsonify(ifaces=names, default=default, envIface=want, effective=_effective_iface())


@app.post("/api/capture/start")
def api_capture_start():
    global _capture, _capture_file, _capture_saver
    body = request.get_json(silent=True) or {}
    iface = (body.get("iface") or "").strip() or _effective_iface()
    udpxy = (body.get("udpxy") or "").strip()
    bpf = (body.get("bpf") or "").strip()
    _ensure_capture_loaded()
    with _capture_lock:
        if _capture is not None and _capture.running:
            return jsonify(error="已经在抓了，先停止"), 409
        _capture = CaptureTask(iface=iface, udpxy=udpxy, bpf=bpf)
        _capture_file = None          # 新会话，新文件
        _capture.start()
        status = _capture.status()
    try:
        _persist_capture()
    except Exception:
        pass
    if _capture_saver is None or not _capture_saver.is_alive():
        _capture_saver = threading.Thread(target=_persist_loop, name="iptv-capture-save",
                                          daemon=True)
        _capture_saver.start()
    return jsonify(ok=True, status=status)


@app.post("/api/capture/stop")
def api_capture_stop():
    _ensure_capture_loaded()
    with _capture_lock:
        if _capture is None:
            return jsonify(ok=True, status=None)
        _capture.stop()
        st = _capture.status()
    try:
        _persist_capture()
    except Exception:
        pass
    return jsonify(ok=True, status=st)


@app.get("/api/capture/status")
def api_capture_status():
    _ensure_capture_loaded()
    with _capture_lock:
        if _capture is None:
            return jsonify(running=False, channels=0, named=0, withEs=0, igmpGroups=0,
                           packets=0, error="")
        return jsonify(_capture.status())


@app.get("/api/capture/channels")
def api_capture_channels():
    _ensure_capture_loaded()
    with _capture_lock:
        if _capture is None:
            return jsonify(channels=[], status={"running": False})
        return jsonify(channels=_capture.channels(), status=_capture.status())


@app.post("/api/capture/apply")
def api_capture_apply():
    """把抓到的频道并入现有清单（?mode=merge|replace）。"""
    _ensure_capture_loaded()
    body = request.get_json(silent=True) or {}
    mode = (body.get("mode") or "merge").lower()
    udpxy = (body.get("udpxy") or "").strip()
    require_es = bool(body.get("requireEs"))
    include_unnamed = bool(body.get("includeUnnamed"))
    with _capture_lock:
        if _capture is None:
            return jsonify(error="还没有抓取记录"), 400
        if udpxy:
            _capture.udpxy = udpxy.rstrip("/")
        total = len(_capture.channels())
        found = _capture.as_m3u_channels(include_unnamed=include_unnamed, require_es=require_es)
    filtered = max(total - len(found), 0)
    if not found:
        return jsonify(error="没有可导入的频道：先确认镜像口上有流量；"
                             "如果流里不带 SDT 频道名，勾选「包含未识别频道名」用组播地址占位导入"), 400
    if mode == "replace":
        # 覆盖时只要地址对得上，就沿用原条目的台名/分组/logo，
        # 避免「换个来源重新抓一遍」把人工整理的名字和分类冲掉。
        prev = {_dedupe_key(c): c for c in read_channels()}
        kept = []
        kept_meta = 0
        for c in found:
            old = prev.get(_dedupe_key(c))
            if old:
                c = dict(c)
                for k in ("name", "tvgName", "chno", "logo", "group"):
                    if old.get(k):
                        c[k] = old[k]
                kept_meta += 1
            kept.append(c)
        write_channels(kept)
        return jsonify(ok=True, mode="replace", count=len(kept), added=len(kept), skipped=0,
                       filtered=filtered, keptMeta=kept_meta)
    existing = read_channels()
    seen_url = {_dedupe_key(c) for c in existing}
    added = skipped = 0
    for c in found:
        key = _dedupe_key(c)
        if key in seen_url:
            skipped += 1
            continue
        existing.append(c)
        seen_url.add(key)
        added += 1
    write_channels(existing)
    return jsonify(ok=True, mode="merge", added=added, skipped=skipped, count=len(existing),
                   filtered=filtered)


# ---------------------------------------------------------------- desk.json 生成器（TVDesk 用）

DESK_FIELDS = ["jfBase", "jfToken", "jfUser", "mpBase", "mpKey",
               "libBase", "libKey", "liveM3u", "epgUrl"]


@app.get("/desk")
def desk_page():
    return send_from_directory(str(STATIC_DIR), "desk.html")


@app.get("/api/desk.json")
def api_desk_json():
    """按查询参数生成 desk.json，直接下载。参数为空的不输出。"""
    data = {}
    for k in DESK_FIELDS:
        v = (request.args.get(k) or "").strip()
        if v:
            data[k] = v
    body = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return Response(
        body,
        mimetype="application/json",
        headers={"Content-Disposition": 'attachment; filename="desk.json"'},
    )


@app.get("/")
def index():
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.get("/mpegts.js")
def mpegts():
    return send_from_directory(str(STATIC_DIR), "mpegts.js")


if __name__ == "__main__":
    ensure_dirs()
    port = int(os.environ.get("PORT", "8080"))
    # 默认 waitress；万一某个环境的流式播放有问题，可用 IPTV_SERVER=flask 退回 Werkzeug
    backend = (os.environ.get("IPTV_SERVER") or "waitress").lower()
    if backend == "waitress":
        try:
            from waitress import serve
        except ImportError:
            serve = None
        if serve is not None:
            # 多线程 + 流式响应不攒包（/rtp 长连接要靠它）
            serve(
                app,
                host="0.0.0.0",
                port=port,
                threads=int(os.environ.get("THREADS", "16")),
                channel_timeout=600,
                ident="iptv-manager",
            )
            raise SystemExit(0)
    app.run(host="0.0.0.0", port=port, threaded=True)
