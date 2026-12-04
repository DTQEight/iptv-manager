# 完整部署实践：从光猫到公网订阅

> 本文记录一套实际跑通的部署：**光猫 IPTV 口 → 交换机 VLAN → NAS 子接口 → 内置 udpxy → 订阅 / 公网反代**。
> 适合运营商 IPTV（组播）家庭，尤其是有多台交换机、想让全屋设备都能看的情况。
>
> 参考环境：广东移动 IPTV（佛山）+ 绿联 DXP4800（Debian 12）+ TP-Link 网管交换机 + Lucky。

---

## 一、整体拓扑

```
运营商光纤
    │
    ▼
┌──────────────┐
│    光猫      │  上网口 → 主路由 WAN（PPPoE）
│              │  IPTV口 → 交换机 A 端口 2
└──────────────┘
                    │
                    ▼
            ┌───────────────┐
            │   交换机 A    │  VLAN 30 承载 IPTV 组播
            └───────┬───────┘
                    │  trunk（端口1 ↔ 端口1）
                    ▼
            ┌───────────────┐
            │   交换机 B    │
            └──┬──┬──┬──┬───┘
               │  │  │  └── 端口4：主路由 LAN（VLAN 20 untag）
               │  │  └───── 端口3：NAS（VLAN 20 untag + VLAN 30 tag）
               │  └──────── 端口2：机顶盒（VLAN 30 untag）
               └─────────── 端口1：trunk 上行
```

要点：**组播只在 VLAN 30 内流动**，NAS 必须在这个 VLAN 里（`eth0.30`）才能收到流。

---

## 二、交换机：VLAN 30 成员

两台交换机都要配。以 6 口网管交换机为例：

| 端口 | 配置 | 用途 |
|---|---|---|
| 1 | VLAN 30 **tag** + VLAN 20 **tag** | trunk 上行 |
| 2 | VLAN 30 **untag**（PVID 30） | 机顶盒 |
| 3 | VLAN 30 **tag** + VLAN 20 **untag**（PVID 20） | NAS（混合口） |
| 4 | VLAN 20 **untag**（PVID 20） | 主路由 LAN |

对应的成员位图（TP-Link Web 的 `tagMbrs` / `untagMbrs`）：

```
VLAN 30
  tagMbrs   = 0x5     # 端口1 + 端口3
  untagMbrs = 0x2     # 端口2
```

> ⚠️ **最容易丢的一环**。如果 `tagMbrs` 变成 `0x1`（只剩端口1），NAS 就收不到任何组播，
> 现象是 `eth0.30` 的 **RX 计数一直是 0**。排查时先看这个。

---

## 三、NAS：创建 VLAN 子接口

交换机只负责"把带 tag 的帧送到 NAS 的网口"，NAS 内核还得有对应的子接口才认识这些帧。

### 手动验证

```bash
ip link add link eth0 name eth0.30 type vlan id 30
ip link set eth0.30 up
ip addr replace 10.76.47.251/16 dev eth0.30
ip -s link show eth0.30 | grep -A1 RX     # RX 的包数应该在涨
```

地址只要和 IPTV 专网同网段（一般是 `10.76.0.0/16`），不冲突就行。

### 做成 systemd 服务（重启自动重建）

`/usr/local/sbin/iptv-vlan-up.sh`：

```sh
#!/bin/sh
# 只负责创建 IPTV VLAN30 接口；udpxy 由 iptv-manager 容器管理
modprobe 8021q 2>/dev/null || true
ip link show eth0.30 >/dev/null 2>&1 || ip link add link eth0 name eth0.30 type vlan id 30
ip link set eth0.30 up
ip addr replace 10.76.47.251/16 dev eth0.30
exit 0
```

`/etc/systemd/system/iptv-vlan.service`：

```ini
[Unit]
Description=IPTV VLAN30 interface
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/iptv-vlan-up.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now iptv-vlan.service
```

再加个 cron 兜底（接口被删能自愈）：

```cron
*/2 * * * * /usr/local/sbin/iptv-vlan-up.sh >/dev/null 2>&1
```

---

## 四、部署 iptv-manager

```yaml
services:
  iptv:
    image: ghcr.io/dtqeight/iptv-manager:latest
    container_name: iptv-manager
    network_mode: host        # 抓取和 udpxy 收组播都需要
    restart: unless-stopped
    cap_add:
      - NET_RAW
      - NET_ADMIN
    volumes:
      - ./data:/data
    environment:
      - TZ=Asia/Shanghai
      - IPTV_IFACE=eth0.30   # 抓取用的网卡
      - UDPXY_IFACE=eth0.30  # 内置 udpxy 收组播的网卡 ← 关键
      - UDPXY_PORT=4022
      - UDPXY_ENABLE=1
```

```bash
docker compose up -d
docker compose logs -f --tail 30
```

正常会看到：

```
[iptv] 启动 udpxy: udpxy -p 4022 -T -c 10 -B 65536 -M 32 -m eth0.30
[iptv] 启动管理页: port 8080
```

验证：

```bash
curl -o /dev/null -w '%{http_code} %{size_download}\n' --max-time 6 \
  http://127.0.0.1:4022/rtp/239.10.0.90:1025
# 200 后面跟着几 MB 就对了
```

---

## 五、导入频道并订阅

1. 打开 `http://<NAS-IP>:8080`
2. 「导入 M3U」→ 粘贴或选文件 → 覆盖 / 合并
3. 之后在页面里增删改、按分组筛选、搜索、点「播放」预览

订阅地址：

```
http://<NAS-IP>:8080/list.m3u
```

Kodi / TVDesk / TiviMate / IPTV Pro 填这个即可。

---

## 六、公网访问（Lucky 反代）

Lucky 里加一条 Web 服务规则，后端直接指向本机 udpxy：

```
前端：https://<域名>:16666
后端：http://127.0.0.1:4022
```

之后公网就能用同一个路径格式访问：

```
https://<域名>:16666/rtp/239.10.0.47:1025
```

> 端口号、路径前缀都可以自定义；只要后端指向 `127.0.0.1:4022`（或 `<NAS-IP>:4022`）即可。

---

## 七、排错手册

| 症状 | 原因 | 处理 |
|---|---|---|
| `eth0.30` **RX 恒为 0** | 交换机 VLAN 30 的 tag 端口掉了 | 网管页面把 NAS 端口加回 VLAN 30 的 tagged |
| `eth0.30` 不存在 | NAS 重启后接口没重建 | `systemctl start iptv-vlan`（已 enable 会自动） |
| udpxy 返回 **500** | 收组播的网卡不对 / 接口没 IP | 检查 `UDPXY_IFACE` 和 `ip addr show eth0.30` |
| 4022 **连不上** | 容器 udpxy 没起来，或端口被别的 udpxy 占了 | `ss -ltnp \| grep 4022`；删掉宿主机上多余的 udpxy |
| 网页能开但**点台没反应** | 页面和流跨端口（浏览器 CORS） | udpxy 不发 CORS；网页预览只能在同源或加代理 |
| 有画面**没声音** | 运营商流是 **MP2**，浏览器 MSE 不支持 | 用 VLC / 电视 App 播；或另加一层音频转 AAC 的代理 |
| 公网 **502** | Lucky 后端指向的端口没服务 | 改回 `127.0.0.1:4022` |
| 重启后全挂 | VLAN 接口没重建 | 检查 `iptv-vlan.service` 是否 enabled |

### 快速自检

```bash
# 1) VLAN 接口 + 收包
ip -br addr show eth0.30
ip -s link show eth0.30 | grep -A1 RX

# 2) 直接收组播（绕过 udpxy）
python3 - <<'EOF'
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP)
s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
s.bind(("",1025))
s.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,
             socket.inet_aton("239.10.0.90")+socket.inet_aton("10.76.47.251"))
s.settimeout(4); print(len(s.recvfrom(2048)[0]),"字节")
EOF

# 3) udpxy 出流
timeout 5 curl -s -o /tmp/o.ts http://127.0.0.1:4022/rtp/239.10.0.90:1025
ls -l /tmp/o.ts
```

---

## 八、维护清单

重启 / 换设备后按顺序检查：

1. 交换机 VLAN 30：`tagMbrs` 是否包含 NAS 端口
2. 光猫 IPTV 口指示灯
3. `systemctl is-active iptv-vlan` → active
4. `docker ps | grep iptv-manager` → Up
5. `ss -ltnp | grep 4022` → 有监听
6. `ip -s link show eth0.30` → RX 在增长
7. 浏览器打开 `http://<NAS-IP>:8080` 点一个台

---

## 九、已知限制（逐条展开）

### 9.1 浏览器预览受 MP2 限制

**现象**：网页里点台，要么黑屏，要么有画面没声音。

**实测**（抽样 8 个频道，各拉 4 秒算码率）：

| 频道 | 码率 | 视频 | 音频 |
|---|---|---|---|
| 广东体育超清 | 15.9 Mbps | H.264 1080p | MP2 |
| CCTV-1 高清 | 8.8 Mbps | H.264 1080p | MP2 |
| 广东体育高清 | 8.8 Mbps | H.264 1080p | MP2 |
| 广东珠江 | 8.8 Mbps | H.264 1080p | MP2 |
| 佛山综合 | 8.7 Mbps | H.264 1080p | MP2 |
| 百视通 101 | 2.6 Mbps | H.264 576p | MP2 |
| 佛山城市生活 SD | 2.5 Mbps | H.264 576p | MP2 |
| **广东卫视 4K** | **24.3 Mbps** | **HEVC 2160p** | **AAC** |

**8 个里 7 个是 MP2**，唯一例外是 4K 那路（AAC）。

**原因**：MP2（MPEG-1 Layer II）是广电 / IPTV 的标准音频——机顶盒有硬件解码器，成本低、兼容老设备，所以运营商一直沿用。而浏览器走 MSE（Media Source Extensions），只认 AAC / MP3 / Opus。

**表现**：

- 部分浏览器：视频正常、**音频轨被丢弃** → 有画面没声音
- 部分浏览器：MSE 初始化直接失败 → **连画面都没有**

**为什么不能"装个解码器"**：浏览器安全模型不允许页面自行注册解码器。

**三种解法**：

| 方案 | 代价 | 适用 |
|---|---|---|
| 用 VLC / PotPlayer / TiviMate | 零 | 电脑、电视（自带 MP2 解码） |
| 加一层**只转音频**的代理（`-c:v copy -c:a aac`） | N100 单路 CPU < 3% | 想让浏览器也出声 |
| 接受无声 | 零 | 只看画面 |

> 关键点：视频用 `-c:v copy` **不重新编码**，画质零损失，CPU 只花在音频上。

---

### 9.2 无 EPG（节目单）

**现象**：播放器里只有台名，没有"正在播什么"和节目表。

**两层原因**：

1. **M3U 里没有 `tvg-id`**
   EPG 靠 `频道.tvg-id` = `节目单.xmltv_id` 匹配，清单里只有台名，播放器无从对应。

2. **本地 EPG 接口要机顶盒身份**
   广东移动的 EPG 在 `183.235.16.92:8082` / `183.235.11.39:8082`，**按机顶盒 MAC / IP 授权**。实测：
   - 从公网访问 → 超时
   - 从 IPTV VLAN 内的 NAS 访问 → 仍超时（身份不对）

**变通**：

- 央视 / 卫视：可用公开 EPG（如 `epg.112114.xyz`）补 `tvg-id`，播放器就能显示节目表
- 佛山本地台（南海 / 顺德 / 城市生活）：**没有公开 EPG**，只能空着

---

### 9.3 4K 码率很高

**实测**：广东卫视 4K = **24.3 Mbps**，其他 4K 频道此前测到 **28–38 Mbps**。

**对内网**：2.5G 网卡、千兆交换机都扛得住，单路没问题。

**对外网**：这是硬伤。

```
家庭上行 30–50 Mbps
        ×
一路 4K 24–38 Mbps
        =
一路就吃满，第二路必卡
```

另外还要考虑：服务端要读 24 Mbps 的流；客户端要解 HEVC（老设备不支持）。

**一个反直觉的点**：4K 频道的音频恰好是 **AAC**，所以在浏览器里**反而是唯一能完整播放的类型**——卡的是带宽，不是编码。

---

### 9.4 地址按区域下发

**现象**：本清单里 8 个佛山本地台（佛山综合、南海、顺德、城市生活，各 HD + SD），在外地的公开表里**一个都没有**。

**原因**：IPTV 的频道表由**本地 EPG 服务器按区域下发**，组播地址也按地市规划。换城市后本地台全部失效。

**影响**：不能跨城市复用；换运营商也要重新抓。

**我们用的处理方法**（可复用）：

1. 机顶盒翻台，同时抓 IGMP join → 得到"盒子实际加入哪些组播地址"
2. 与本地区公开表对比 → 找出表外地址
3. 逐个拉流抽帧 → 认出是哪个台
4. 交叉验证：搜索历史帖（如 2021 年恩山帖）确认地址段归属

---

### 9.5 组播依赖 IPTV 业务

**这是最根本的一条。**

组播流来自运营商的 **IPTV 城域网**，与宽带上网是**两条独立通道**：

```
光猫
 ├─ 上网口 → PPPoE → 公网（家庭上行 30–50 Mbps）
 └─ IPTV口 → 城域网 VLAN → 组播 239.x
```

| 情况 | 结果 |
|---|---|
| 停掉 IPTV 业务 | ❌ 所有台立刻没流（与宽带是否欠费无关） |
| 光猫 IPTV 口没插 | ❌ 收不到 |
| 宽带降速 | ✅ 不影响（走独立通道） |
| 欠费断网 | ⚠️ 视运营商策略，IPTV 可能还能撑一段时间 |

**推论**：这就是为什么"外网看"必须经过你家——组播地址出了城域网就不存在，必须由家里一台设备（NAS）先收组播、转 HTTP，再用家庭上行发出去。**绕不开**。

---

### 9.6 机顶盒与 NAS 抢同一个 VLAN 的带宽

VLAN 30 里通常有两台设备在收组播：机顶盒（端口 2）和 NAS（端口 3）。

**同一个台两边同时看时，交换机会复制两份分别发到两个端口**——不省带宽。

影响不大（2.5G 链路充裕），但如果将来多路并发，需要留意交换机背板带宽。
