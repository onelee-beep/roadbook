#!/bin/bash
# _nas_deploy.sh -- roadbook 工坊 NAS 部署（经 deploy.cmd 以 `ssh nas "bash -s"` 执行）
set -e
DST=/vol1/docker/roadbook
TS=$(date +%Y%m%d-%H%M)

# 1) 留存目录（中文目录，UTF-8 经 stdin 直传无编码问题）
mkdir -p "/vol1/1000/路书"

# 2) 锚点（有旧镜像才打；红线：锚点必须在 build 之前）
if docker image inspect roadbook:1.0 >/dev/null 2>&1; then
  docker tag roadbook:1.0 "roadbook:known-good-$TS"
  echo "anchor: roadbook:known-good-$TS"
fi

# 3) build + up（compose 无 build 段，up 不带 --build）
docker build -t roadbook:1.0 "$DST"
cd "$DST" && docker compose up -d

# 4) smoke
sleep 2
docker ps --filter name=roadbook --format '{{.Names}} | {{.Status}}'
curl -s -o /dev/null -w "http=%{http_code}\n" http://127.0.0.1:8767/
curl -s http://127.0.0.1:8767/ | grep -oE "<title>[^<]*</title>"
