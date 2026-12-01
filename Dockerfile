# 使用官方 Python 3.9 Alpine 镜像
FROM python:3.9-alpine

# 系统依赖：tini(信号转发) / dcron(定时兜底) / tzdata(时区)
RUN apk add --no-cache \
    ca-certificates \
    tini \
    dcron \
    curl \
    tzdata \
    && update-ca-certificates

# 时区
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1

# 设置工作目录
WORKDIR /app

# 复制 requirements.txt 并安装 Python 依赖（含 watchdog）
# 国内网络构建时可指定镜像源：--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
COPY requirements.txt .
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" --timeout 60 --retries 5 -r requirements.txt

# 复制应用文件
COPY fnPhotoScan.py .
COPY watcher.py .
COPY sdk/ ./sdk/

RUN chmod +x fnPhotoScan.py

# 日志目录
RUN mkdir -p /var/log

# 创建非 root 用户
RUN adduser -D -s /bin/sh fnos-user

COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# 使用 tini 作为入口（正确转发 SIGTERM，监听进程可优雅退出）
ENTRYPOINT ["/sbin/tini", "--", "/app/entrypoint.sh"]
