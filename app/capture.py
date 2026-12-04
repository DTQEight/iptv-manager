"""交换机镜像口被动抓取：从镜像流量里找出 IPTV 组播频道，并从 TS 的 SDT 表里读出频道名。

原理
----
机顶盒换台时会发 IGMP 加入某组播组，随后该组播流就出现在交换机镜像口上：

    IGMP join  →  组播地址（239.x.x.x）
    UDP 流     →  端口（通常是 1025/…），负载是 MPEG-TS

MPEG-TS 里 PID 0x11 的 SDT 表带 service_name / service_provider，
解出来就是「翡翠台」「CCTV-1」这类频道名，于是可以自动拼出

    http://<udpxy>:4022/rtp/239.x.x.x:1025

不需要机顶盒配合，也不需要它的频道表。
"""

from __future__ import annotations

import ctypes.util
import glob
import ipaddress
import os
import threading
import time

TS_PACKET = 188
PID_PAT = 0x0000
PID_SDT = 0x0011


def _libpcap_path() -> str:
    """在常见的库目录里找 libpcap，找不到返回空串。"""
    for cand in (sorted(glob.glob("/usr/lib/libpcap.so*"))
                 + sorted(glob.glob("/lib/libpcap.so*"))):
        if os.path.isfile(cand):
            return cand
    return ""


def _patch_find_library() -> None:
    """Alpine 没有 ldconfig/gcc，ctypes.util.find_library("pcap") 会返回 None，
    scapy 于是认为 libpcap 不可用，sniff(filter=...) 编译 BPF 时直接报
    「libpcap is not available. Cannot compile filter !」。这里按路径兜底，
    必须在 scapy 首次 import 之前执行。
    """
    orig = ctypes.util.find_library
    if getattr(orig, "_iptv_patched", False):
        return

    def find_library(name, *args, **kwargs):
        found = orig(name, *args, **kwargs)
        if found or name != "pcap":
            return found
        return _libpcap_path() or None

    find_library._iptv_patched = True      # type: ignore[attr-defined]
    ctypes.util.find_library = find_library


_patch_find_library()


def _is_mcast(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_multicast
    except Exception:
        return False


def _decode(raw: bytes) -> str:
    """DVB 里的中文多半是 GBK；依次尝试。"""
    for enc in ("utf-8", "gbk", "big5", "latin-1"):
        try:
            s = raw.decode(enc)
            if s and not s.isspace():
                return s.strip("\x00 \t\r\n")
        except Exception:
            continue
    return ""


# PMT 里的 stream_type：判断这个台到底有没有画面 / 声音
VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0xEA}
AUDIO_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x1C, 0x81, 0x83, 0x84, 0x87}


_SCAPY_LAYERS = None


def _scapy_classes():
    """scapy 2.6 把 IGMP 放在 contrib 里，scapy.all 并不导出（老代码因此一直抓不到包）。"""
    global _SCAPY_LAYERS
    if _SCAPY_LAYERS is None:
        from scapy.layers.inet import IP, UDP
        IGMP = None
        for mod in ("scapy.contrib.igmp", "scapy.layers.igmp"):
            try:
                IGMP = __import__(mod, fromlist=["IGMP"]).IGMP
                break
            except Exception:
                continue
        _SCAPY_LAYERS = (IP, UDP, IGMP)
    return _SCAPY_LAYERS


class TsProbe:
    """按 188 字节对齐解析 TS：PAT 找 PMT，PMT 看音视频流，SDT 读频道名。"""

    def __init__(self, max_bytes: int = 1_500_000) -> None:
        self.buf = bytearray()
        self.bytes_seen = 0
        # 镜像口上同一个组的包会一直来，解析够了就停，避免无限吃内存。
        # SDT 有的运营商 2~5 秒才发一次，1.5MB（约 5 秒）够覆盖；没有 SDT 的流也到此为止。
        self.max_bytes = max_bytes
        self.sdt_done = False
        self.pat_done = False
        self.es_done = False
        self.service_id = None
        self.name = ""
        self.provider = ""
        self.pmt_pids: set[int] = set()
        self.es_types: set[int] = set()

    @property
    def done(self) -> bool:
        if self.bytes_seen >= self.max_bytes:
            return True
        return self.sdt_done and self.es_done

    @property
    def has_video(self) -> bool:
        return bool(self.es_types & VIDEO_TYPES)

    @property
    def has_audio(self) -> bool:
        return bool(self.es_types & AUDIO_TYPES)

    @property
    def has_es(self) -> bool:
        return bool(self.es_types)

    def feed(self, payload: bytes) -> None:
        if self.done:
            return
        self.bytes_seen += len(payload)
        self.buf.extend(payload)
        while len(self.buf) >= TS_PACKET:
            if self.buf[0] != 0x47:
                idx = self.buf.find(0x47)
                if idx < 0:
                    self.buf.clear()
                    return
                del self.buf[:idx]
                if len(self.buf) < TS_PACKET:
                    return
            pkt = bytes(self.buf[:TS_PACKET])
            del self.buf[:TS_PACKET]
            self._packet(pkt)
            if self.done:
                self.buf = bytearray()      # 直接释放，几百个台也不占内存
                return

    def _packet(self, pkt: bytes) -> None:
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        pusi = bool(pkt[1] & 0x40)
        if not pusi:
            return
        afc = (pkt[3] >> 4) & 0x03
        off = 4
        if afc & 0x02:
            off = 5 + pkt[4]
        if off >= TS_PACKET:
            return
        ptr = pkt[off]
        start = off + 1 + ptr
        if start >= TS_PACKET:
            return
        section = pkt[start:]
        if pid == PID_PAT:
            self._pat(section)
        elif pid == PID_SDT:
            self._sdt(section)
        elif pid in self.pmt_pids:
            self._pmt(section)

    def _pat(self, sec: bytes) -> None:
        """PAT：program_number(2) + PMT PID(2) 的循环，记下 PMT PID。"""
        if self.pat_done or len(sec) < 12 or sec[0] != 0x00:
            return
        sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
        end = min(len(sec), 3 + sec_len - 4)
        p = 8
        while p + 4 <= end:
            prog = (sec[p] << 8) | sec[p + 1]
            pid = ((sec[p + 2] & 0x1F) << 8) | sec[p + 3]
            if prog != 0:
                self.pmt_pids.add(pid)
            p += 4
        self.pat_done = bool(self.pmt_pids)

    def _pmt(self, sec: bytes) -> None:
        """PMT：每个 ES 的 stream_type，用来判断有没有画面/声音。"""
        if self.es_done or len(sec) < 16 or sec[0] != 0x02:
            return
        sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
        end = min(len(sec), 3 + sec_len - 4)
        info_len = ((sec[10] & 0x0F) << 8) | sec[11]
        p = 12 + info_len
        while p + 5 <= end:
            stype = sec[p]
            es_len = ((sec[p + 3] & 0x0F) << 8) | sec[p + 4]
            self.es_types.add(stype)
            p += 5 + es_len
        if self.es_types:
            self.es_done = True

    def _sdt(self, sec: bytes) -> None:
        if len(sec) < 12:
            return
        if sec[0] not in (0x42, 0x46):      # 0x42 当前 TS / 0x46 其他 TS
            return
        sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
        end = min(len(sec), 3 + sec_len - 4)  # 去掉 CRC32
        p = 11                                 # 跳过表头到 original_network_id
        while p + 6 <= end:
            # service_id(2) + flags(1) + running/free(1) + descriptors_loop_length(2)
            sid = (sec[p] << 8) | sec[p + 1]
            loop_len = ((sec[p + 4] & 0x0F) << 8) | sec[p + 5]
            d = p + 6
            d_end = min(d + loop_len, end)
            while d + 2 <= d_end:
                tag = sec[d]
                ln = sec[d + 1]
                body = sec[d + 2:d + 2 + ln]
                if tag == 0x48 and len(body) >= 3:      # service_descriptor
                    q = 1
                    plen = body[q]
                    q += 1
                    provider = body[q:q + plen]
                    q += plen
                    if q < len(body):
                        slen = body[q]
                        q += 1
                        sname = body[q:q + slen]
                        name = _decode(sname)
                        if name:
                            self.service_id = sid
                            self.name = name
                            self.provider = _decode(provider)
                            self.sdt_done = True
                            return
                d += 2 + ln
            p = d_end


class _Chan:
    __slots__ = ("group", "port", "packets", "bytes", "first_seen", "last_seen", "probe")

    def __init__(self, group: str, port: int) -> None:
        self.group = group
        self.port = port
        self.packets = 0
        self.bytes = 0
        self.first_seen = time.time()
        self.last_seen = time.time()
        self.probe = TsProbe()

    @property
    def name(self) -> str:
        return self.probe.name or ""

    def as_dict(self) -> dict:
        return {
            "group": self.group,
            "port": self.port,
            "name": self.name,
            "provider": self.probe.provider,
            "serviceId": self.probe.service_id,
            "packets": self.packets,
            "bytes": self.bytes,
            "seen": round(self.last_seen - self.first_seen, 1),
            "hasSdt": bool(self.name),
            "hasVideo": self.probe.has_video,
            "hasAudio": self.probe.has_audio,
            "hasEs": self.probe.has_es,
            "streamTypes": ["0x%02X" % t for t in sorted(self.probe.es_types)],
        }

    @classmethod
    def restore(cls, d: dict) -> "_Chan":
        """从落盘的会话文件还原一个频道。"""
        ch = cls(d.get("group") or "", int(d.get("port") or 0))
        ch.packets = int(d.get("packets") or 0)
        ch.bytes = int(d.get("bytes") or 0)
        now = time.time()
        ch.first_seen = now - float(d.get("seen") or 0)
        ch.last_seen = now
        p = ch.probe
        p.name = d.get("name") or ""
        p.provider = d.get("provider") or ""
        p.service_id = d.get("serviceId")
        p.sdt_done = bool(p.name)
        for t in d.get("streamTypes") or []:
            try:
                p.es_types.add(int(str(t), 16))
            except Exception:
                continue
        p.es_done = bool(p.es_types)
        return ch


class CaptureTask:
    """一个抓取会话：起一个 scapy 嗅探线程，收集 (group, port) 与频道名。"""

    def __init__(self, iface: str, udpxy: str = "", bpf: str = "") -> None:
        self.iface = iface
        self.udpxy = udpxy.rstrip("/")
        self.bpf = bpf or "(igmp) or (udp and ip multicast)"
        self.started = time.time()
        self.running = False
        self.error = ""
        self.igmp_groups: dict[str, float] = {}
        self.chans: dict[tuple[str, int], _Chan] = {}
        self.packets = 0
        self.use_pcap: bool | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        self.running = True
        self._thread = threading.Thread(target=self._run, name="iptv-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.running = False

    def _run(self) -> None:
        try:
            from scapy.config import conf
            # scapy 2.6 默认 use_pcap 取决于 SCAPY_USE_LIBPCAP 环境变量，
            # 库里能找到 libpcap 就显式打开，否则 sniff(filter=...) 会编译失败
            if not conf.use_pcap and _libpcap_path():
                conf.use_pcap = True
            from scapy.all import sniff  # 延迟导入，没装 scapy 时不影响别的接口
        except Exception as exc:                               # pragma: no cover
            self.error = "scapy 不可用：%s" % exc
            self.running = False
            return
        self.use_pcap = bool(conf.use_pcap)
        if not self.use_pcap:
            self.error = "libpcap 未启用：抓包能跑但没有内核过滤（BPF），" \
                         "CPU 会偏高；请确认镜像里装了 libpcap"

        def _sniff(bpf: str) -> None:
            sniff(
                iface=self.iface or None,
                filter=bpf or None,
                prn=self._handle,
                store=False,
                stop_filter=lambda _p: not self.running,
            )

        try:
            _sniff(self.bpf)
        except Exception as exc:                               # pragma: no cover
            # BPF 编译失败等情况：退回无过滤抓包，Python 里再筛
            if self.running and self.bpf:
                try:
                    _sniff("")
                    return
                except Exception:
                    pass
            self.error = "抓包失败（需要 NET_RAW/NET_ADMIN 权限和混杂模式）：%s" % exc
        finally:
            self.running = False

    def _handle(self, pkt) -> None:                            # pragma: no cover
        try:
            IP, UDP, IGMP = _scapy_classes()
        except Exception:
            return
        if IP not in pkt:
            return
        ip = pkt[IP]
        self.packets += 1

        if IGMP is not None and IGMP in pkt:
            gaddr = getattr(pkt[IGMP], "gaddr", None)
            if gaddr and _is_mcast(gaddr):
                with self._lock:
                    self.igmp_groups[gaddr] = time.time()
            return

        if UDP in pkt and _is_mcast(ip.dst):
            port = int(pkt[UDP].dport)
            payload = bytes(pkt[UDP].payload)
            with self._lock:
                key = (ip.dst, port)
                ch = self.chans.get(key)
                if ch is None:
                    ch = _Chan(ip.dst, port)
                    self.chans[key] = ch
                ch.packets += 1
                ch.bytes += len(payload)
                ch.last_seen = time.time()
                if payload and not ch.probe.done:
                    ch.probe.feed(payload)

    # ---------------------------------------------------------------- 输出

    def channels(self) -> list[dict]:
        with self._lock:
            items = [c.as_dict() for c in self.chans.values()]
        items.sort(key=lambda c: (not c["hasSdt"], c["name"] or c["group"]))
        return items

    def status(self) -> dict:
        with self._lock:
            chans = len(self.chans)
            named = sum(1 for c in self.chans.values() if c.name)
            with_es = sum(1 for c in self.chans.values() if c.probe.has_es)
            igmp = len(self.igmp_groups)
        return {
            "running": self.running,
            "iface": self.iface,
            "udpxy": self.udpxy,
            "elapsed": round(time.time() - self.started, 1),
            "packets": self.packets,
            "igmpGroups": igmp,
            "channels": chans,
            "named": named,
            "withEs": with_es,
            "pcap": self.use_pcap,
            "error": self.error,
        }

    def as_m3u_channels(self, include_unnamed: bool = False,
                        require_es: bool = False) -> list[dict]:
        """转成 /api/channels 能直接吃的结构。

        include_unnamed：SDT 没解出名字的频道也用「组播 ip:port」占位导入
        require_es：只导入 PMT 里确实有音视频流的频道
        """
        out = []
        for c in self.channels():
            if require_es and not c["hasEs"]:
                continue
            if not c["hasSdt"] and not include_unnamed:
                continue
            name = c["name"] or ("组播 %s:%d" % (c["group"], c["port"]))
            url = "%s/rtp/%s:%d" % (self.udpxy, c["group"], c["port"]) if self.udpxy \
                else "rtp://%s:%d" % (c["group"], c["port"])
            out.append({
                "name": name,
                "tvgName": name,
                "group": c["provider"] or "抓取",
                "chno": "",
                "logo": "",
                "url": url,
            })
        return out

    # ---------------------------------------------------------------- 会话落盘/恢复

    def dump(self) -> dict:
        with self._lock:
            chans = [c.as_dict() for c in self.chans.values()]
            igmp = list(self.igmp_groups)
            packets = self.packets
        return {
            "iface": self.iface,
            "udpxy": self.udpxy,
            "bpf": self.bpf,
            "started": self.started,
            "packets": packets,
            "igmpGroups": igmp,
            "channels": chans,
        }

    @classmethod
    def from_dump(cls, data: dict) -> "CaptureTask":
        """用落盘快照还原一个已停止的会话（重启后还能「加入清单」）。"""
        task = cls(iface=data.get("iface") or "", udpxy=data.get("udpxy") or "",
                   bpf=data.get("bpf") or "")
        task.started = float(data.get("started") or time.time())
        task.packets = int(data.get("packets") or 0)
        task.igmp_groups = {g: task.started for g in (data.get("igmpGroups") or [])}
        for d in data.get("channels") or []:
            ch = _Chan.restore(d)
            task.chans[(ch.group, ch.port)] = ch
        return task
