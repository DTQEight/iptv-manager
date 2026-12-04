# IPTV Manager

本地 IPTV 频道管理（Docker）：导入自己的 M3U、分组搜索、在线预览、导出订阅给 Kodi / TVDesk / TiviMate。

**一个容器搞定三件事**：管理页 + 内置 udpxy（组播转 HTTP-TS） + 交换机镜像自动抓频道。
以前要单独跑一个 udpxy 容器，现在可以删掉了。

**仓库里只有程序，没有你的频道清单。** 频道数据放在宿主机 `./data` 目录，容器怎么重建都不会丢，也不会进 git。

## 快速开始

```bash
# 1. 准备目录
mkdir -p /volume1/docker/iptv-manager && cd /volume1/docker/iptv-manager
mkdir -p data

# 2. 拿 compose 文件（或者直接复制本仓库的 docker-compose.yml）
curl -fsSLO https://raw.githubusercontent.com/DTQEight/iptv-manager/main/docker-compose.yml

# 3. 起服务（用 ghcr 上 CI 构建好的镜像，不用本地构建）
docker compose up -d

# 4. 验证
docker compose logs -f --tail 30
#   [iptv] 启动 udpxy: udpxy -p 4022 -T -c 10 ...
#   [iptv] 启动管理页: port 8080
```

打开：

- 管理页 <http://NAS-IP:8080>
- udpxy  <http://NAS-IP:4022/status>

> 因为 `network_mode: host`，端口直接落在宿主机上，不需要 `ports:` 映射。
> 如果你不想用 host 网络（也就放弃抓取和 udpxy 收组播），可以把 compose 里的
> `network_mode`/`cap_add` 删掉，改成 `ports: ["8080:8080", "4022:4022"]`。

## 第一次用

1. 打开页面 → 右上角「导入 M3U」
2. 选你自己的 `.m3u` 文件，或直接把内容粘进去
3. 「合并到现有清单」勾上就是追加，不勾就是覆盖
4. 之后可以在页面上增删改、按分组筛选、搜索、点「播放」预览

### 给播放器用的订阅地址

```
http://<NAS-IP>:8080/list.m3u
```

Kodi / TVDesk / TiviMate / IPTV Pro 里填这个地址就行，页面上「复制订阅地址」一键复制。

## 功能

- **导入**：M3U 文件上传或粘贴，支持覆盖 / 合并
- **管理**：新增、编辑（名称/分组/频道号/台标/地址）、删除
- **浏览**：按 `group-title` 自动分组，顶部胶囊切换；名称/频道号/地址实时搜索
- **预览**：内置 mpegts.js，HTTP-TS / udpxy 转发地址可直接在浏览器里播
- **导出**：整包 M3U 下载；`/list.m3u` 作为订阅源给 TV 端
- **自动备份**：每次保存前把旧清单备份到 `data/backup/list-<时间>.m3u`

## 数据

```
data/
├── list.m3u          # 当前频道清单（M3U 标准格式）
└── backup/           # 每次保存前的备份
```

- `data/` 已在 `.gitignore` 里，不会被提交
- 想搬机器：把整个 `data/` 拷走即可
- 也可以直接编辑 `data/list.m3u`，刷新页面就生效

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/channels` | 返回 `{channels, count, groups, updated}` |
| PUT | `/api/channels` | 整包保存，body `{"channels":[...]}` |
| POST | `/api/import?mode=replace\|merge` | body 为 M3U 原文 |
| GET | `/list.m3u` | 原始订阅地址（给播放器） |
| GET | `/api/export.m3u` | 下载 M3U |

## 关于播放

页面的「播放」走浏览器 `<video>` + `mpegts.js`，播的是 **HTTP 形式的 TS 流**：

- 运营商组播（`rtp://239.x.x.x:port`）需要先用 udpxy / msd_lite 转成 `http://<udpxy>:4022/rtp/239.x.x.x:port`
- 浏览器播不了 `rtmp` / `rtsp`，这类地址只能复制出去给播放器用
- 页面会把 `http://任意主机/rtp/...` 的地址**改写成同源** `http://<本页>/rtp/...`，由服务端转发到 `127.0.0.1:4022`。原因是页面在 8080、udpxy 在 4022，跨端口取流属于跨源，而 udpxy 不发 `Access-Control-Allow-Origin`，浏览器会直接拦掉（表现就是播放器一直转圈）。订阅地址 `/list.m3u` 里的 URL 不受影响，仍指向 udpxy，方便交给 VLC 等外部播放器

### 页面卡 / 没声音怎么查

先分清是**服务端**还是**客户端**的问题，按顺序看三层：

1. 取流是否正常：`curl -o /dev/null --max-time 6 http://<NAS-IP>:8080/rtp/239.10.0.90:1025`，6 秒应有约 2 MB
2. 播放器是否在推进：F12 控制台执行 `video.currentTime`，隔 10 秒再看一次，增量应接近 10
3. 客户端浏览器：**检查浏览器启动参数里有没有 `--enable-features=MediaFoundationClearPlayback`**（见 [docs/deployment.md](docs/deployment.md) 9.7），该参数会让网页播放走 Windows Media Foundation 管线，典型症状正是「时间轴在走、标签页显示音频正在播放，但画面一帧一帧跳且完全没声音」

编解码方面：桌面 Edge / Chromium 能解运营商普遍的 **MP2** 音频（`mpegts.js` 按 `mp3` 封装进 MSE），4K 频道是 **HEVC**，Chromium 桌面版不支持、Edge 走系统解码可以播。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `IPTV_DATA` | `/data` | 数据目录 |
| `PORT` | `8080` | 监听端口 |
| `TZ` | `Asia/Shanghai` | 时区 |

## License

MIT。`mpegts.js` 按其自身 Apache-2.0 授权。

## 自动抓取（交换机端口镜像）

不用手工整理频道表：让交换机把**机顶盒那口**镜像到 NAS 网口，容器自己在镜像流量里认频道。

**原理**（全部被动，不接触机顶盒）：

```
机顶盒换台 → IGMP 加入 239.x.x.x
交换机镜像 → 容器用 scapy 抓到该组播组的 UDP 流（组播地址:端口）
流里是 MPEG-TS → 解析 PID 0x11 的 SDT 表 → 读出 service_name
→ 自动拼成 http://<udpxy>:4022/rtp/239.x.x.x:1025
```

频道名直接来自码流的 SDT 表（GBK/UTF-8 自动识别），所以「翡翠台」「CCTV-1 综合」这类名字是原生的，不是编号。

### 前置条件

1. **交换机配镜像**：源口 = 机顶盒网口，目的口 = NAS 网口；镜像要包含 IGMP 与组播数据（部分交换机叫 "mirroring / port mirroring / SPAN"）
2. **容器拿到网卡**：`docker-compose.yml` 里已经给了 `network_mode: host` + `NET_RAW` + `NET_ADMIN`
3. **一次抓一个网卡**：host 网络下通常是 `eth0` / `enp3s0`，页面下拉里会列出来

### 用法

1. 打开页面 → 右上角「自动抓取」
2. 选网卡，填 udpxy 地址（如 `http://192.168.1.10:4022`）
3. 点「开始抓取」
4. **在机顶盒上逐个换台**，每个台停 3~5 秒（等 SDT 出现）
5. 面板里会实时出现「频道名 + 组播地址 + 状态 ✓」
6. 抓齐后点「加入清单」（默认合并去重，也可以取消勾选改成覆盖）

### 说明与限制

- 只能抓到**你实际换到过的台**，没换过的台不会出现在镜像口上
- 加密/加扰的频道可能没有可读 SDT → 显示「未识别」，这类不会被加入清单
- 组播流量不小（单台 4~8 Mbps，整 VLAN 可能上百 Mbps）。程序只在每个流的前若干包上解析 SDT，识别到名字就不再解析负载，但 Python 抓包仍可能丢包——不影响识别结果
- 没抓到任何东西时先确认：`tcpdump -i eth0 -n igmp` 在 NAS 上能看到 IGMP，说明镜像配对了
## 内置 udpxy

镜像里已经编好 [udpxy](https://github.com/pcherenkov/udpxy)（Alpine 没打包，Dockerfile 里多阶段编译），和 flask 一起由 `docker-entrypoint.sh` 拉起：

```
容器
├─ udpxy   -p 4022   ← 组播 RTP → HTTP-TS
└─ flask   -p 8080   ← 管理页 + 抓取
```

播放器里的地址就是：

```
http://<NAS-IP>:4022/rtp/239.10.0.90:1025
```

`http://<NAS-IP>:4022/status` 是 udpxy 自带的状态页，能看到当前每个客户端的码率。

### 可调环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `UDPXY_ENABLE` | `1` | 设 `0` 只跑管理页，不启 udpxy |
| `UDPXY_PORT` | `4022` | udpxy 监听端口 |
| `UDPXY_CLIENTS` | `10` | 最大客户端数（`-c`） |
| `UDPXY_BUFSIZE` | `65536` | 单个 socket 缓冲（`-B`） |
| `UDPXY_BUFFERS` | `32` | 缓冲块数（`-M`） |
| `UDPXY_IFACE` | 空 | 收组播的网卡（`-m`），多网卡建议写死 |
| `UDPXY_BIND` | 空 | 绑定地址（`-a`） |

### 换掉原来的独立 udpxy 容器

以前可能是这样两个容器：

```yaml
services:
  udpxy:            # ← 删掉
    image: xxxxx/udpxy
    network_mode: host
  itv-web:          # ← 也删掉
    image: xxxxx/itv-web
```

现在只留一个：

```bash
docker rm -f udpxy itv-web 2>/dev/null
mkdir -p /volume1/docker/iptv-manager/data && cd /volume1/docker/iptv-manager
curl -fsSLO https://raw.githubusercontent.com/DTQEight/iptv-manager/main/docker-compose.yml
docker compose up -d
```

原来的频道清单如果还有用，把 `list.m3u` 拷进 `./data/` 即可（`docker cp` 或直接复制），管理页一刷新就能看到。
### 多 VLAN / IPTV 专网（重要）

很多光猫/运营商的 IPTV 是**独立 VLAN**（比如 VLAN 30），组播只在这个子接口上出现。这时 udpxy 必须显式指定网卡，否则它会走默认路由的网卡、一个字节都收不到：

```yaml
environment:
  - UDPXY_IFACE=eth0.30     # 你的 IPTV VLAN 子接口
```

判断方法（在宿主机上）：

```bash
ip route get 239.10.0.90
#   multicast 239.10.0.90 dev bridge0 ...      ← 走错网卡了，收不到
ip -br addr | grep -E 'eth0|vlan'
#   eth0.30  UP  10.76.47.251/16               ← IPTV 专网在这里
```

指定 `UDPXY_IFACE=eth0.30` 后，`curl` 一段流应该能看到字节数在涨：

```bash
timeout 6 curl -s -o /tmp/o.ts http://127.0.0.1:4022/rtp/239.10.0.90:1025
ls -l /tmp/o.ts      # 几 MB 就说明通了（约等于码率 × 秒数）
```

抓取功能也一样：镜像口如果在 IPTV VLAN 上，`IPTV_IFACE` 要写 `eth0.30`。
## 生成 TVDesk 的 desk.json

配合 [TVDesk 桌面](https://github.com/DTQEight/tvdesk-launcher)：管理页右上角点 **desk.json**，
或用 `http://<NAS-IP>:8080/desk`。

填好 Jellyfin / MoviePilot / 2bt0 / 直播源，点「下载 desk.json」，然后：

```bash
adb push desk.json /sdcard/Android/data/com.gathin.tvhome/files/desk.json
adb shell am force-stop com.gathin.tvhome
adb shell am start -n com.gathin.tvhome/.MainActivity
```

电视重启桌面后，「影视」「推荐」页就出来了；留空的项对应页面自动隐藏。

也可以纯命令行生成（方便脚本化）：

```bash
curl -OJ 'http://192.168.31.52:8080/api/desk.json?jfBase=http://192.168.31.52:8096&jfToken=xxx&jfUser=yyy&liveM3u=http://192.168.31.52:8080/list.m3u'
```

> 直播源那一栏默认已经填成本机的 `/list.m3u`，直接下载就能用。

---

## 完整部署实践

从光猫 IPTV 口、交换机 VLAN，到 NAS 子接口、内置 udpxy、公网反代（Lucky）的完整链路，以及常见故障排查（VLAN tag 丢失、udpxy 500、MP2 无声、公网 502 等），见 **[docs/deployment.md](docs/deployment.md)**。
