import os
import re
import secrets
from dotenv import load_dotenv

load_dotenv()

# 容器部署标记：Dockerfile 注入 QUICKFORM_IN_CONTAINER=1
# 开启后初始化接口不再回写 .env，密钥完全由 SECRET_KEY 环境变量管理
IN_CONTAINER = os.getenv('QUICKFORM_IN_CONTAINER', '') == '1'

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
_SECRET_KEY_FILE = os.path.join(_APP_DIR, '.secret_key')


def _load_or_create_secret_key():
    """获取 Flask 会话密钥：环境变量 > .env > 本地密钥文件 > 首次生成。

    原先缺省值是公开常量 'dev_secret_key'，任何人都能拿它伪造 session Cookie 直接登录后台。
    这里改为首次运行生成随机密钥并落盘（.secret_key，已在 .gitignore 中忽略），
    既消除默认值风险，也不会因为重启导致所有人掉登录。
    """
    key = (os.getenv('SECRET_KEY') or '').strip()
    if key and key != 'dev_secret_key':
        return key

    env_path = os.path.join(_APP_DIR, '.env')
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.strip().startswith('SECRET_KEY='):
                        value = line.split('=', 1)[1].strip().strip('"').strip("'")
                        if value and value != 'dev_secret_key':
                            return value
        except OSError:
            pass

    if os.path.exists(_SECRET_KEY_FILE):
        try:
            with open(_SECRET_KEY_FILE, 'r', encoding='utf-8') as f:
                value = f.read().strip()
            if value:
                return value
        except OSError:
            pass

    new_key = secrets.token_hex(32)
    try:
        with open(_SECRET_KEY_FILE, 'w', encoding='utf-8') as f:
            f.write(new_key)
        try:
            os.chmod(_SECRET_KEY_FILE, 0o600)
        except OSError:
            pass
    except OSError:
        pass
    return new_key


# Flask 应用密钥，用于会话加密等安全功能（首次运行自动生成并持久化）
SECRET_KEY = _load_or_create_secret_key()

# 管理员账号：容器首次启动时由 docker-entrypoint.sh 调用 bootstrap_admin.py 重置种子账号。
# 仅在首次启动生效，之后用户在 Web 界面改的密码不会被环境变量覆盖。
ADMIN_USER = os.getenv('ADMIN_USER', 'admin').strip() or 'admin'
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', '')
if IN_CONTAINER and not ADMIN_PASSWORD:
    raise RuntimeError('容器部署必须设置 ADMIN_PASSWORD 环境变量，例如 -e ADMIN_PASSWORD=$(openssl rand -base64 18)')

# 服务监听端口，默认 8080（非 root 无法绑定 80 特权端口）。
# 本地直接运行与容器部署保持一致，均可通过 PORT 环境变量覆盖
PORT = int(os.getenv('PORT', '8080'))

# SQLite 数据库连接地址
# 格式: sqlite:///相对路径 或 sqlite:////绝对路径
DATABASE_URL = 'sqlite:///data/quickform.db'

# 网页附件上传目录（任务编辑中上传的 HTML 等文件）
UPLOAD_FOLDER = 'static/assets'

# API 表单提交文件上传目录（通过 /api/<task_id> POST 上传的附件）
API_UPLOAD_FOLDER = 'static/uploads'

# Flask 请求体大小限制（16MB）
# 超过此限制会返回 413 Request Entity Too Large
MAX_CONTENT_LENGTH = 16 * 1024 * 1024

# JSON 响应是否转义非 ASCII 字符
# False 表示中文直接输出，不做 Unicode 转义
JSON_AS_ASCII = False

# 任务附件允许上传的扩展名（白名单）
ALLOWED_EXTENSIONS = {'html', 'htm', 'zip'}

# 应用显示名称，用于页面标题、邮件模板等
APP_NAME = 'QuickForm教师版'

# 支持的语言列表
# key 为语言代码（Babel 格式），value 为显示名称
LANGUAGES = {
    'zh_CN': '简体中文',
    'zh_TW': '繁體中文',
    'en': 'English'
}

# API 文件上传默认大小限制（单位：MB）
# 用户可在「上传文件设置」中自定义，此为缺省值
DEFAULT_MAX_FILE_SIZE = 20

# API 文件上传默认允许扩展名
# 用户可在「上传文件设置」中自定义，此为缺省值
# 注意：不含 html/htm —— 学生附件与任务页面同源托管，允许 HTML 会形成存储型 XSS。
# 任务页面（教师上传）走 edit_task 里独立的 file/file_2 校验，不受此处影响。
DEFAULT_ALLOWED_EXTENSIONS = 'jpg,jpeg,png,gif,webp,wav,mp3,webm,mp4,txt,pdf,doc,docx,xls,xlsx,zip'

# 提交去重时间窗（秒）
# 客户端未提供幂等键时，同一任务下「内容完全相同 + 来源 IP 相同」的提交，
# 在该时间窗内只保留第一条，用于兜底网络重试造成的重复数据。
# 设为 0 表示关闭内容指纹兜底（仍保留客户端幂等键去重）。
DEDUP_WINDOW_SECONDS = int(os.getenv('DEDUP_WINDOW_SECONDS', '30'))

# API 接口是否开启文件上传
# True 表示允许通过 API 上传文件，False 表示禁止
API_FILE_UPLOAD_ENABLED = True