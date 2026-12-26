"""容器首次启动时按环境变量重置管理员账号（用户名 + 密码）。

由 docker-entrypoint.sh 在数据初始化之后、降权前调用。
幂等：重置成功后写入 /data/.admin_initialized 标记，后续重启不再覆盖，
避免用户在 Web 界面修改后的密码被环境变量再次重置。
"""
import os
import sys
import sqlite3

DB_PATH = '/data/data/quickform.db'
MARKER = '/data/.admin_initialized'


def main():
    username = os.getenv('ADMIN_USER', 'admin').strip() or 'admin'
    password = os.getenv('ADMIN_PASSWORD', '')

    if not password:
        print('[bootstrap] 未设置 ADMIN_PASSWORD，跳过管理员账号重置')
        return 0

    if os.path.exists(MARKER):
        print('[bootstrap] 检测到初始化标记，保留现有账号（不会覆盖已修改的密码）')
        return 0

    if not os.path.exists(DB_PATH):
        print(f'[bootstrap] 数据库不存在: {DB_PATH}', file=sys.stderr)
        return 1

    # 延迟导入，仅在需要重置时才加载 werkzeug
    try:
        from werkzeug.security import generate_password_hash
    except ImportError:
        print('[bootstrap] 缺少 werkzeug，无法生成密码哈希', file=sys.stderr)
        return 1

    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute('SELECT id FROM "user" ORDER BY id LIMIT 1').fetchone()
        if not row:
            print('[bootstrap] 数据库中没有账号，跳过', file=sys.stderr)
            return 1
        conn.execute(
            'UPDATE "user" SET username = ?, email = ?, password = ? WHERE id = ?',
            (username, f'{username}@localhost', generate_password_hash(password), row[0]),
        )
        conn.commit()
        print(f'[bootstrap] 管理员账号已重置为: {username}')
    finally:
        conn.close()

    with open(MARKER, 'w', encoding='utf-8') as f:
        f.write('initialized\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
