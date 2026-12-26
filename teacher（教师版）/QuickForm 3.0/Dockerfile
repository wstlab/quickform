# QuickForm 教师版 3.0 容器镜像
# 两阶段构建：builder 只准备依赖，runtime 只保留运行必需文件
# 构建上下文请指向本目录（teacher（教师版）/QuickForm 3.0），不要指向仓库根
FROM python:3.11-alpine AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build
COPY requirements.txt .

# 全部依赖走 musllinux / py3-none-any wheel；一旦退回源码编译就立即失败
# --no-compile 不生成 .pyc；装完再清一次缓存和字节码
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-compile --only-binary=:all: -r requirements.txt \
    && (find /opt/venv -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true) \
    && rm -rf /root/.cache/pip

# ---------- 运行时阶段 ----------
FROM python:3.11-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    QUICKFORM_IN_CONTAINER=1 \
    PORT=8080 \
    TZ=Asia/Shanghai \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# tzdata：保证 datetime.now() 与备份文件名使用北京时间
# su-exec：entrypoint 完成初始化后降权到 appuser 运行应用
# 顺带删除运行时用不到的 pip 与 CPython 测试/图形模块，减小镜像
# 保留 setuptools：部分传递依赖会用到 pkg_resources，删除收益小但有隐患
RUN apk add --no-cache tzdata su-exec \
    && rm -rf /usr/local/lib/python3.11/site-packages/pip* \
              /usr/local/lib/python3.11/ensurepip \
              /usr/local/lib/python3.11/idlelib \
              /usr/local/lib/python3.11/lib2to3 \
              /usr/local/lib/python3.11/tkinter \
              /usr/local/lib/python3.11/test \
              /usr/local/lib/python3.11/turtledemo \
    && (find /usr/local/lib/python3.11 -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true) \
    && rm -rf /root/.cache/pip

COPY --from=builder /opt/venv /opt/venv
# venv 里的 pip 运行时用不到，删掉只留依赖
RUN rm -rf /opt/venv/bin/pip* /opt/venv/lib/python3.11/site-packages/pip* \
    && (find /opt/venv -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true)

# 应用源码。data/quickform.db 为初始数据库（含默认账号），必须随镜像提供
COPY . .

# 只读种子副本：entrypoint 据此填充空卷（含初始数据库与示例附件）
# /data 本身只建空目录，不再复制一份相同数据——原来两份重复浪费约 1.5MB
RUN mkdir -p /opt/seed/data /opt/seed/assets /opt/seed/reports \
    && cp -a /app/data/. /opt/seed/data/ \
    && cp -a /app/static/assets/. /opt/seed/assets/ \
    && cp -a /app/static/reports/. /opt/seed/reports/ \
    && mkdir -p /data/data /data/assets /data/uploads /data/reports /data/backups \
    && rm -rf /app/data /app/static/assets /app/static/uploads /app/static/reports /app/backups \
    && ln -s /data/data /app/data \
    && ln -s /data/assets /app/static/assets \
    && ln -s /data/uploads /app/static/uploads \
    && ln -s /data/reports /app/static/reports \
    && ln -s /data/backups /app/backups

RUN addgroup -S appuser \
    && adduser -S -G appuser -H appuser \
    && chown -R appuser:appuser /app /data /opt/seed

# 默认监听 8080（非 root 无法绑定 80 特权端口），本地与容器一致
EXPOSE 8080

# 所有运行时状态集中在 /data，宿主机只需映射这一个路径
VOLUME ["/data"]

# entrypoint 以 root 启动：初始化空卷、修正属主后用 su-exec 降权到 appuser。
# 应用本身仍以非 root 运行；CMD 保持 python app.py 以满足 eventlet.monkey_patch() 顺序要求
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "app.py"]
