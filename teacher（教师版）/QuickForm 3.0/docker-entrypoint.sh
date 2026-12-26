#!/bin/sh
# 容器启动入口：以 root 执行初始化，再降权到 appuser 运行应用。
# 解决群晖 bind mount 空文件夹覆盖镜像初始数据、属主非 appuser 导致 SQLite 打不开的问题。
set -e

echo "[entrypoint] 初始化 QuickForm 数据目录..."

# 确保 5 个状态子目录存在（群晖新建的空文件夹可能只有 /data 本身）
mkdir -p /data/data /data/assets /data/uploads /data/reports /data/backups

# 首次挂载空目录时，从镜像内的种子副本填充初始数据（含默认账号的 quickform.db 与示例附件）
if [ ! -f /data/data/quickform.db ] && [ -f /opt/seed/data/quickform.db ]; then
    echo "[entrypoint] 检测到空数据目录，正在填充初始数据库与示例附件..."
    cp -a /opt/seed/data/. /data/data/
    cp -a /opt/seed/assets/. /data/assets/
    cp -a /opt/seed/reports/. /data/reports/
fi

# 群晖共享文件夹 /bind mount 的属主通常是 root，需改为 appuser 才能写入 SQLite
chown -R appuser:appuser /data

# 首次启动时按 ADMIN_USER / ADMIN_PASSWORD 重置管理员账号（幂等，有标记则跳过）
if [ -n "$ADMIN_PASSWORD" ]; then
    su-exec appuser python /app/bootstrap_admin.py
fi

# 检测旧布局误挂载：若 /app/data 不再是符号链接，说明被挂载覆盖了，给出明确提示
if [ ! -L /app/data ]; then
    echo "[entrypoint] 警告：/app/data 不是符号链接，疑似被直接挂载覆盖。" >&2
    echo "[entrypoint] 正确做法是把宿主机目录映射到 /data，而不是 /app/data。" >&2
fi

echo "[entrypoint] 启动应用：$*"
exec su-exec appuser "$@"
