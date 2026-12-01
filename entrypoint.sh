#!/bin/sh
set -e

export PYTHONUNBUFFERED=1
PY=/usr/local/bin/python
APP=/app/fnPhotoScan.py
LOG_FILE="${LOG_FILE:-/var/log/fnPhotoScan.log}"

mkdir -p "$(dirname "$LOG_FILE")"
touch "$LOG_FILE"

echo "🚀 fnPhotosAutoScan 启动"

# ---------- 1. 文件监听（实时通道，可选） ----------
if [ -n "${WATCH_PATHS}" ]; then
    echo "👀 文件监听已启用: ${WATCH_PATHS}"
    (
        while true; do
            ${PY} ${APP} --watch >>"${LOG_FILE}" 2>&1 || true
            echo "[$(date '+%F %T')] ⚠️ 监听进程已退出，5 秒后自动重启..." >>"${LOG_FILE}"
            sleep 5
        done
    ) &
else
    echo "ℹ️  未设置 WATCH_PATHS，文件监听未启用（仅 cron/单次模式）"
fi

# ---------- 2. cron 定时扫描（兜底通道，可选） ----------
CROND_PID=""
if [ -n "${CRON_SCHEDULE}" ]; then
    echo "⏰ 配置 cron 兜底任务: ${CRON_SCHEDULE}"

    mkdir -p /var/spool/cron/crontabs
    CRON_JOB="${CRON_SCHEDULE} cd /app && ${PY} fnPhotoScan.py --scan >>${LOG_FILE} 2>&1"
    echo "${CRON_JOB}" | crontab -

    echo "📋 当前 cron 作业:"
    crontab -l

    crond -f &
    CROND_PID=$!
fi

# ---------- 3. 单次执行（既没监听也没 cron） ----------
if [ -z "${WATCH_PATHS}" ] && [ -z "${CRON_SCHEDULE}" ]; then
    echo "⚡ 单次执行模式"
    exec ${PY} ${APP} --scan
fi

# ---------- 4. 日志统一从文件输出到容器 stdout ----------
tail -F "${LOG_FILE}" &
TAIL_PID=$!

echo "📝 日志文件: ${LOG_FILE}"

# cron 意外退出时让容器退出，交由 restart 策略恢复
if [ -n "${CROND_PID}" ]; then
    wait "${CROND_PID}"
    kill "${TAIL_PID}" 2>/dev/null || true
    exit 1
else
    wait
fi
