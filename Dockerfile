# ---------- 1. 先编译 udpxy（Alpine 没有打包，只能自己编） ----------
FROM alpine:3.20 AS udpxy-build

RUN apk add --no-cache build-base git make
# 源码在 chipmunk/ 子目录里，make 会产出 udpxy / udpxrec
RUN git clone --depth 1 https://github.com/pcherenkov/udpxy.git /src \
 && cd /src/chipmunk \
 && make \
 && install -Dm0755 udpxy /out/udpxy \
 && install -Dm0755 udpxrec /out/udpxrec \
 && ls -l /out

# ---------- 2. 运行镜像 ----------
FROM python:3.12-alpine

LABEL org.opencontainers.image.source="https://github.com/DTQEight/iptv-manager" \
      org.opencontainers.image.description="本地 IPTV 频道管理（M3U 导入导出 / 搜索 / 播放 / 交换机镜像自动抓取 / 内置 udpxy）" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    IPTV_DATA=/data \
    PORT=8080 \
    TZ=Asia/Shanghai \
    SCAPY_USE_LIBPCAP=y \
    UDPXY_ENABLE=1 \
    UDPXY_PORT=4022 \
    UDPXY_CLIENTS=10 \
    UDPXY_BUFSIZE=65536 \
    UDPXY_BUFFERS=32 \
    UDPXY_IFACE= \
    UDPXY_BIND=

WORKDIR /app

# libpcap/tcpdump 给 scapy 抓镜像流量用
RUN apk add --no-cache libpcap tcpdump

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
 && mkdir -p /data/backup

# udpxy 二进制从编译阶段拿
COPY --from=udpxy-build /out/udpxy /usr/local/bin/udpxy

VOLUME ["/data"]

# 8080 = 管理页, 4022 = udpxy
EXPOSE 8080 4022

# 容器自检：管理页活着（udpxy 状态在 /api/health 里单独回显）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4).status == 200 else 1)"

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]