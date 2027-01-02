# eventlet 协程补丁必须先于所有其他导入执行（WebSocket 实时推送依赖）
try:
    import eventlet
    eventlet.monkey_patch()
except ImportError:
    pass

import os, json, re, uuid, random, string, io, base64, logging, threading, time, hashlib
import requests, urllib.parse, csv
from datetime import datetime
from dotenv import load_dotenv
from jinja2 import Environment, FileSystemLoader, select_autoescape
from flask import Flask, render_template, redirect, url_for, request, flash, jsonify, make_response, send_file, send_from_directory, session
from sqlalchemy import create_engine, Column, Integer, String, Text, DateTime, ForeignKey, Boolean, text as db_text
from sqlalchemy.orm import sessionmaker, relationship, declarative_base
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from flask_babel import Babel, gettext, ngettext, lazy_gettext, _
# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()  # 输出到控制台
    ]
)

logger = logging.getLogger(__name__)


# 加载环境变量
load_dotenv()

import config as cfg

app = Flask(__name__)

# Cloudflare 等反向代理在边缘终止 HTTPS、回源走 HTTP，导致 request.host_url
# 生成 http:// 地址；大屏/提交页若为跨域或 HTTPS 页面会触发 CORS 301 与混合内容拦截。
# 仅信任 X-Forwarded-Proto（不启用 x_for，保留现有 X-Forwarded-For 的 IP 记录逻辑）。
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

app.config['SECRET_KEY'] = cfg.SECRET_KEY
app.config['UPLOAD_FOLDER'] = cfg.UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = cfg.MAX_CONTENT_LENGTH
app.config['JSON_AS_ASCII'] = cfg.JSON_AS_ASCII
# 会话 Cookie 加固：禁止前端脚本读取；跨站请求不自动携带（配合 before_request 的跨站拦截）
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.getenv('SESSION_COOKIE_SECURE', '').strip().lower() in ('1', 'true', 'yes'):
    app.config['SESSION_COOKIE_SECURE'] = True

# ===== WebSocket 实时推送支持（flask-sock）=====
from flask_sock import Sock
sock = Sock(app)

# WS 客户端注册表：{task_id_str: set(ws, ...)}
ws_clients = {}

def broadcast_submission(task_id_str, data):
    """向订阅了该任务的所有 WebSocket 客户端广播新提交数据"""
    clients = ws_clients.get(task_id_str)
    if not clients:
        return
    payload = json.dumps(data, ensure_ascii=False)
    dead = []
    for ws in list(clients):
        try:
            ws.send(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)

@sock.route('/ws/<task_id_str>')
def ws_endpoint(ws, task_id_str):
    """教师端/实时页面订阅通道：连接后，该任务每有新提交即推送一条 JSON"""
    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=task_id_str).first()
    finally:
        db.close()
    if not task:
        try:
            ws.send(json.dumps({'error': '任务不存在'}))
        except Exception:
            pass
        return
    # 任务未公开时，订阅同样要求令牌：/?token=... 或 X-QF-Token 头
    if not _task_read_allowed(task):
        try:
            ws.send(json.dumps({'error': '该任务的数据未公开', 'code': 'task_private'}))
        except Exception:
            pass
        return
    ws_clients.setdefault(task_id_str, set()).add(ws)
    try:
        # 发送欢迎消息，客户端可据此确认订阅成功（含教程链接，供智能体获取帮助）
        ws.send(json.dumps({
            'type': 'connected',
            'task_id': task_id_str,
            'task_title': task.title,
            'help': f'{request.host_url}tutorials',
            'note': f'New submissions will be pushed in real time. GET {request.host_url}api/{task_id_str}/all returns ALL submissions. Tutorials for AI agents: {request.host_url}tutorials'
        }, ensure_ascii=False))
        while True:
            msg = ws.receive()  # 阻塞接收；连接断开时抛异常/返回 None
            if msg is None:
                break
            if str(msg).strip() == 'ping':
                ws.send('pong')
    except Exception:
        pass
    finally:
        clients = ws_clients.get(task_id_str)
        if clients:
            clients.discard(ws)
            if not clients:
                del ws_clients[task_id_str]

APP_NAME = cfg.APP_NAME

# 初始化Flask-Babel
babel = Babel()

def get_locale():
    lang = session.get('language')
    if lang in cfg.LANGUAGES:
        return lang
    return 'zh_CN'

babel.init_app(app, locale_selector=get_locale)

@app.route('/set_language/<lang>')
def set_language(lang):
    if lang in cfg.LANGUAGES:
        session['language'] = lang
    return redirect(request.referrer or '/')

# 初始化SQLAlchemy
engine = create_engine(cfg.DATABASE_URL, connect_args={'check_same_thread': False, 'timeout': 15})

# 启用 SQLite WAL 模式，提升并发读写性能
from sqlalchemy import event

@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# 注册模板全局变量
@app.template_global()
def get_app_name():
    return APP_NAME

@app.template_global()
def get_current_language():
    return session.get('language', 'zh_CN')

@app.template_global()
def get_languages():
    return cfg.LANGUAGES

@app.template_filter('from_json')
def from_json_filter(s):
    try:
        return json.loads(s)
    except:
        return None

# 用于存储分析任务进度的字典（在生产环境中应使用Redis等）
analysis_progress = {}
analysis_results = {}
# 用于跟踪已成功生成报告的任务ID，避免重复生成
completed_reports = set()
# 线程锁，确保对共享数据的安全访问
progress_lock = threading.Lock()

# 工具函数
def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in cfg.ALLOWED_EXTENSIONS

def save_uploaded_file(file):
    try:
        if file and allowed_file(file.filename):
            ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
            random_name = uuid.uuid4().hex[:10]
            unique_filename = f"{random_name}.{ext}" if ext else random_name
            os.makedirs(cfg.UPLOAD_FOLDER, exist_ok=True)
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
            file.save(filepath)
            filepath = filepath.replace('\\', '/')
            return unique_filename, filepath
    except Exception as e:
        logger.error(f"保存文件失败: {str(e)}")
    return None, None

def generate_custom_id():
    """
    生成11位自定义ID：9位数字和字母组合 + 2位大写字母
    例如：oU59mLzPJPU
    """
    chars = string.ascii_letters + string.digits
    prefix = ''.join(random.choices(chars, k=9))
    suffix = ''.join(random.choices(string.ascii_uppercase, k=2))
    return prefix + suffix


# ===== 提交幂等：避免网络卡顿/重试导致同一条数据被重复写入 =====

def _canonical_payload(data):
    """把提交内容规范化成稳定字符串（键排序），使同一份数据得到同一个指纹"""
    try:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    except (TypeError, ValueError):
        return str(data)


def _content_fingerprint(task_api_id, payload, client_ip):
    """内容指纹：任务 + 规范化内容 + 来源 IP。用于客户端未提供幂等键时的兜底去重。"""
    raw = f'{task_api_id}|{_canonical_payload(payload)}|{client_ip or ""}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:48]


def generate_read_token():
    """任务级只读令牌（16 字节随机数的十六进制）"""
    import secrets as _secrets
    return _secrets.token_hex(16)


def _request_read_token():
    """从查询参数或请求头取只读令牌"""
    token = request.args.get('token') or request.args.get('access_token')
    if not token:
        token = request.headers.get('X-QF-Token') or request.headers.get('X-QF-Access-Token')
    return str(token or '').strip()


def _task_read_allowed(task):
    """判断当前请求能否读取该任务的数据与附件。

    规则：已登录教师放行；任务标记为公开放行；否则必须带正确的只读令牌。
    """
    if task is None:
        return False
    if getattr(current_user, 'is_authenticated', False):
        return True
    if getattr(task, 'is_public', True) is not False:
        return True
    expected = (task.read_token or '').strip()
    supplied = _request_read_token()
    if not expected or not supplied:
        return False
    try:
        import hmac as _hmac
        return _hmac.compare_digest(expected, supplied)
    except Exception:
        return expected == supplied


def _data_access_denied():
    response = jsonify({
        'error': '该任务的数据未公开',
        'code': 'task_private',
        'hint': '如需访问，请在链接后追加 ?token=<任务只读令牌>，或由教师在任务设置中开启公开'
    })
    response.headers['Access-Control-Allow-Origin'] = '*'
    return response, 403


def _client_submission_id(form_data):
    """取客户端幂等键：优先请求头 Idempotency-Key，其次请求体 _client_id / client_submission_id。"""
    raw = request.headers.get('Idempotency-Key')
    if not raw and isinstance(form_data, dict):
        raw = form_data.get('_client_id') or form_data.get('client_submission_id')
    if not raw:
        return None
    return str(raw).strip()[:120] or None



def detect_html_encoding(html_bytes):
    """从HTML字节内容中检测编码，优先读取meta charset标签。"""
    # 1. 尝试用 UTF-8 解码前 4KB，查找 meta charset
    try:
        head = html_bytes[:4096].decode('utf-8', errors='replace')
    except Exception:
        head = html_bytes[:4096].decode('latin-1', errors='replace')

    # <meta charset="utf-8">
    m = re.search(r'<meta[^>]+charset=["\']?([^"\'>\s]+)', head, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    # <meta http-equiv="Content-Type" content="text/html; charset=utf-8">
    m = re.search(r'<meta[^>]+http-equiv=["\']?Content-Type["\']?[^>]+charset=["\']?([^"\'>\s]+)', head, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    m = re.search(r'<meta[^>]+content=["\']?[^"\']*charset=([^"\'>\s]+)', head, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    # 2. 从 XML 声明中查找 encoding
    m = re.search(r'<?xml[^>]+encoding=["\']([^"\']+)', head, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    return None


def decode_bytes(data):
    """自动检测编码并解码字节数据，支持 UTF-8/UTF-16/GBK 等。"""
    # 检测 BOM
    if data[:2] == b'\xff\xfe':
        return data[2:].decode('utf-16-le')
    elif data[:2] == b'\xfe\xff':
        return data[2:].decode('utf-16-be')
    elif data[:3] == b'\xef\xbb\xbf':
        return data[3:].decode('utf-8')
    # 无 BOM，尝试 UTF-8
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        try:
            return data.decode('gbk')
        except UnicodeDecodeError:
            return data.decode('utf-8', errors='replace')


# 数据库模型
class User(UserMixin, Base):
    __tablename__ = 'user'
    id = Column(Integer, primary_key=True)
    username = Column(String(50), unique=True, nullable=False)
    email = Column(String(100), unique=True, nullable=False)
    password = Column(String(200), nullable=False)
    created_at = Column(DateTime, default=datetime.now)

class Task(Base):
    __tablename__ = 'task'
    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    description = Column(Text)
    created_at = Column(DateTime, default=datetime.now)
    submission = relationship('Submission', back_populates='task', cascade='all, delete-orphan')
    attachments = relationship('Attachment', back_populates='task', cascade='all, delete-orphan')
    task_id = Column(String(11), unique=True, default=generate_custom_id)
    # 数据是否对「持有链接的人」公开。默认 True 保持既有行为；
    # 关闭后只有带 read_token 的请求（或已登录教师）能读取该任务的数据与附件。
    is_public = Column(Boolean, default=True, nullable=False, server_default='1')
    # 只读令牌：随任务生成，可在界面重新生成以吊销旧的分享链接
    read_token = Column(String(32), default=generate_read_token)
    analysis_report = Column(Text)
    report_file_path = Column(String(500))
    report_generated_at = Column(DateTime)

class Attachment(Base):
    __tablename__ = 'attachment'
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey('task.id'), nullable=False, index=True)
    task = relationship('Task', back_populates='attachments')
    file_name = Column(String(200), nullable=False)
    file_path = Column(String(500), nullable=False)
    created_at = Column(DateTime, default=datetime.now)

class Submission(Base):
    __tablename__ = 'submission'
    id = Column(Integer, primary_key=True)
    # index=True：按任务取数据是最热查询，SQLite 不会自动为外键建索引
    task_id = Column(Integer, ForeignKey('task.id'), index=True)
    task = relationship('Task', back_populates='submission')
    data = Column(Text, nullable=False)
    submitted_at = Column(DateTime, default=datetime.now)
    # 幂等键：同一次「逻辑提交」重复到达时据此识别，避免网络重试造成重复数据
    dedup_key = Column(String(64), index=True)

class AIConfig(Base):
    __tablename__ = 'ai_config'
    id = Column(Integer, primary_key=True)
    selected_model = Column(String(50), default='deepseek')
    model_configs = relationship('AIModelConfig', back_populates='ai_config', cascade='all, delete-orphan')

class AIModelConfig(Base):
    __tablename__ = 'ai_model_config'
    id = Column(Integer, primary_key=True)
    ai_config_id = Column(Integer, ForeignKey('ai_config.id'))
    ai_config = relationship('AIConfig', back_populates='model_configs')
    model_name = Column(String(50))
    api_key = Column(String(200))
    api_url = Column(String(200))
    extra_settings = Column(Text)

class QFConfig(Base):
    __tablename__ = 'qf_config'
    id = Column(Integer, primary_key=True)
    username = Column(String(100))
    password = Column(String(200))
    auth_code = Column(String(200))
    online_base = Column(String(200), default='https://quickform.cn')

# 创建数据库表
Base.metadata.create_all(engine)

# SQLite 迁移：添加缺失的列
def _add_column_if_not_exists(table_name, column_name, column_type):
    """为已存在的SQLite表添加缺失的列"""
    try:
        from sqlalchemy import inspect
        inspector = inspect(engine)
        columns = [c['name'] for c in inspector.get_columns(table_name)]
        if column_name not in columns:
            with engine.connect() as conn:
                conn.execute(db_text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))
            print(f"[migrate] Added column {column_name} to {table_name}")
    except Exception as e:
        print(f"[migrate] Warning: could not add column {column_name} to {table_name}: {e}")

_add_column_if_not_exists('qf_config', 'auth_code', 'VARCHAR(200)')
_add_column_if_not_exists('qf_config', 'online_base', 'VARCHAR(200)')
_add_column_if_not_exists('submission', 'dedup_key', 'VARCHAR(64)')
_add_column_if_not_exists('task', 'is_public', 'BOOLEAN DEFAULT 1')
_add_column_if_not_exists('task', 'read_token', 'VARCHAR(32)')


def _backfill_task_tokens():
    """为存量任务补只读令牌（新增列后老数据为 NULL）"""
    import secrets as _secrets
    try:
        with engine.connect() as conn:
            rows = conn.execute(db_text('SELECT id FROM task WHERE read_token IS NULL OR read_token = \'\'')).fetchall()
            for (task_pk,) in rows:
                conn.execute(
                    db_text('UPDATE task SET read_token = :t WHERE id = :i'),
                    {'t': _secrets.token_hex(16), 'i': task_pk}
                )
            conn.commit()
    except Exception as e:
        print(f"[migrate] Warning: could not backfill task read_token: {e}")


_backfill_task_tokens()


def _ensure_indexes():
    """为存量库补齐查询索引。create_all 只建新表，不会给已有表加索引。"""
    index_sql = [
        'CREATE INDEX IF NOT EXISTS ix_submission_task_id ON submission(task_id)',
        'CREATE INDEX IF NOT EXISTS ix_submission_dedup_key ON submission(dedup_key)',
        'CREATE INDEX IF NOT EXISTS ix_attachment_task_id ON attachment(task_id)',
    ]
    for sql in index_sql:
        try:
            with engine.connect() as conn:
                conn.execute(db_text(sql))
                conn.commit()
        except Exception as e:
            print(f"[migrate] Warning: could not create index: {sql} -> {e}")


_ensure_indexes()

# 公开数据接口分页上限（条）
DEFAULT_API_PAGE_SIZE = 500
MAX_API_PAGE_SIZE = 5000

# ===== 登录失败限速（进程内滑动窗口）=====
# 同一 IP 在窗口内失败次数超限后指数退避，避免在线爆破默认口令。
LOGIN_FAIL_WINDOW = 300          # 统计窗口（秒）
LOGIN_FAIL_LIMIT = 5             # 窗口内允许的失败次数
LOGIN_LOCK_SECONDS = 60          # 超限后锁定时长（每次再超限翻倍，上限 15 分钟）
_login_failures = {}             # ip -> [timestamp, ...]
_login_locks = {}                # ip -> (until_ts, level)


def _client_ip():
    raw = request.headers.get('X-Forwarded-For', request.remote_addr) or ''
    return raw.split(',')[0].strip()


def _login_locked_for(ip):
    """返回剩余锁定秒数，0 表示未锁定"""
    until, _level = _login_locks.get(ip, (0, 0))
    remain = int(until - time.time())
    return remain if remain > 0 else 0


def _record_login_failure(ip):
    now = time.time()
    hits = [t for t in _login_failures.get(ip, []) if now - t <= LOGIN_FAIL_WINDOW]
    hits.append(now)
    _login_failures[ip] = hits
    if len(hits) >= LOGIN_FAIL_LIMIT:
        _until, level = _login_locks.get(ip, (0, 0))
        level = min(level + 1, 4)
        lock = min(LOGIN_LOCK_SECONDS * (2 ** (level - 1)), 900)
        _login_locks[ip] = (now + lock, level)
        _login_failures[ip] = []


def _clear_login_failures(ip):
    _login_failures.pop(ip, None)
    _login_locks.pop(ip, None)


# 初始化Flask-Login
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# 使用werkzeug.security进行密码加密（无需初始化）

@login_manager.user_loader
def load_user(user_id):
    db = SessionLocal()
    try:
        return db.query(User).get(int(user_id))
    finally:
        db.close()


# ===== 安全守卫：跨站写操作拦截 + 默认口令强制修改 =====

# 这些页面/接口不参与「必须改密」拦截：改密入口本身、登出、静态资源、语言切换
PASSWORD_CHANGE_EXEMPT_ENDPOINTS = {'static', 'login', 'logout', 'profile', 'set_language'}


@app.before_request
def _security_guards():
    """请求进入视图前的统一检查：附件权限、跨站写操作、默认口令。"""
    # 0) 学生附件位于 static/uploads/<apiid>/<file>，由 Flask 静态托管、默认匿名可读。
    #    这里按任务的数据公开设置做一次拦截，避免「知道链接就能下载附件」。
    if request.path.startswith('/static/uploads/'):
        parts = request.path.split('/')
        if len(parts) >= 5:
            api_id = parts[3]
            _db = SessionLocal()
            try:
                _task = _db.query(Task).filter_by(task_id=api_id).first()
            finally:
                _db.close()
            if not _task_read_allowed(_task):
                return _data_access_denied()

    # 1) 跨站写操作拦截（CSRF 兜底）。
    #    浏览器会自动带 Sec-Fetch-Site；旧浏览器退化为 Origin/Referer 同源判断。
    #    相比引入 CSRF token，这种方式不需要改造任何现有表单。
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        site = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
        if site:
            if site not in ('same-origin', 'same-site', 'none'):
                return jsonify({'success': False, 'message': '已拦截跨站请求'}), 403
        else:
            src = request.headers.get('Origin') or request.headers.get('Referer') or ''
            if src:
                try:
                    src_host = urllib.parse.urlsplit(src).netloc
                except ValueError:
                    src_host = ''
                if src_host and src_host != request.host:
                    return jsonify({'success': False, 'message': '已拦截跨站请求'}), 403

    # 2) 仍在使用默认口令时，除改密相关页面外一律拦下：
    #    文档里公开写着 admin/quickform，不改密等于后台对外开放。
    if not current_user.is_authenticated:
        return None
    if request.endpoint in PASSWORD_CHANGE_EXEMPT_ENDPOINTS:
        return None
    if 'must_change_password' not in session:
        try:
            session['must_change_password'] = check_password_hash(current_user.password, 'quickform')
        except Exception:
            session['must_change_password'] = False
    if session.get('must_change_password'):
        if request.path.startswith(('/api/', '/cli/')) or request.is_json:
            return jsonify({
                'success': False,
                'code': 'password_change_required',
                'message': '当前仍在使用默认密码，请先到个人中心修改密码'
            }), 403
        return redirect(url_for('profile'))
    return None

def read_file_content(file_path):
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            return f.read()
    except UnicodeDecodeError:
        try:
            with open(file_path, 'rb') as f:
                content = f.read()
                return f"二进制文件 (大小: {len(content)} 字节)"
        except Exception as e:
            logger.error(f"读取文件内容失败: {str(e)}")
            return f"无法读取文件内容: {str(e)}"
    except Exception as e:
        logger.error(f"读取文件内容失败: {str(e)}")
        return f"无法读取文件内容: {str(e)}"

def generate_analysis_prompt(task, submission=None, file_content=None):
    """
    根据任务信息生成分析提示词
    """
    # 获取提交数据
    if not submission:
        db = SessionLocal()
        try:
            submission = db.query(Submission).filter_by(task_id=task.id).all()
        finally:
            db.close()
    
    # 构建提示词
    prompt = f"""你是一个数据分析专家，请基于以下表单数据提供详细的分析报告：

任务标题：{task.title}
任务描述：{task.description or '无'}

提交数据摘要：
"""
    
    # 添加提交数据摘要
    if submission:
        prompt += f"共有 {len(submission)} 条提交记录\n"
        
        # 分析前3条提交数据作为示例
        for i, sub in enumerate(submission[:3]):
            try:
                data = json.loads(sub.data)
                prompt += f"\n提交 #{i+1}:\n"
                for key, value in data.items():
                    prompt += f"  - {key}: {value}\n"
            except:
                prompt += f"\n提交 #{i+1}: {sub.data[:100]}...\n"
    else:
        prompt += "暂无提交数据\n"
    
    # 添加文件信息
    if file_content:
        prompt += f"\n附件内容摘要：\n{file_content[:500]}...\n" if len(file_content) > 500 else f"\n附件内容：\n{file_content}\n"
    
    # 添加分析要求
    prompt += """

请提供一个全面的数据分析报告，包括但不限于：
1. 数据概览：总提交量、关键数据分布等
2. 主要发现：数据中的趋势、模式和异常
3. 深入分析：基于数据的详细洞察
4. 建议和结论：基于分析结果的实用建议

请以中文撰写报告，使用Markdown格式，包括适当的标题、列表和表格来增强可读性。
"""
    
    return prompt

# ============================================================================
# AI 模型调用 —— 多协议适配层
# ----------------------------------------------------------------------------
# 支持两种协议，覆盖官方服务与各类第三方中转：
#   openai    OpenAI Chat Completions 兼容（/v1/chat/completions）
#             DeepSeek / 豆包 / 百炼 / 智谱 / 硅基流动 / Gitee AI / Ollama
#             MagPie 网关、NewAPI、one-api 等 OpenAI 兼容中转站
#   anthropic Anthropic Messages 兼容（/v1/messages，x-api-key + anthropic-version）
#             官方 Claude、MagPie 网关 Anthropic 通道、Claude 专用中转
#
# 内置服务商与「自定义（第三方中转）」共用同一套请求/解析逻辑：
#   · 内置服务商可填写「API 地址」，把请求导流到中转站（无需改代码）；
#   · 「自定义」可选 OpenAI / Anthropic 协议，并可自定义请求头与认证方式。
# ============================================================================

AI_PROTOCOL_OPENAI = 'openai'
AI_PROTOCOL_ANTHROPIC = 'anthropic'
AI_PROTOCOLS = (AI_PROTOCOL_OPENAI, AI_PROTOCOL_ANTHROPIC)

# Anthropic 要求显式声明协议版本
ANTHROPIC_API_VERSION = '2023-06-01'

# 地址留空时的兜底完整端点
DEFAULT_AI_ENDPOINTS = {
    AI_PROTOCOL_OPENAI: 'https://api.openai.com/v1/chat/completions',
    AI_PROTOCOL_ANTHROPIC: 'https://api.anthropic.com/v1/messages',
}

DEFAULT_AI_SYSTEM_PROMPT = (
    '你是一个专业的数据分析助手。请基于用户提供的数据，'
    '生成一份详细、专业、有洞察力的分析报告。'
)

# 各服务商默认参数：url 为官方完整端点，model 为默认模型名。
# 用户在界面上填写的 API 地址会覆盖 url（用于走第三方中转）。
AI_PROVIDER_SPECS = {
    'deepseek': {
        'label': 'DeepSeek',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': 'https://api.deepseek.com/v1/chat/completions',
        'model': 'deepseek-chat',
        'timeout': 120,
    },
    'doubao': {
        'label': '豆包',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': 'https://ark.cn-beijing.volces.com/api/v3/chat/completions',
        'model': 'doubao-seed-1-6-251015',
        'timeout': 120,
    },
    'qwen': {
        'label': '阿里云百炼',
        'protocol': AI_PROTOCOL_OPENAI,
        # 使用百炼的 OpenAI 兼容模式，便于统一走中转
        'url': 'https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions',
        'model': 'qwen-plus',
        'timeout': 120,
    },
    'glm': {
        'label': '智谱AI',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': 'https://open.bigmodel.cn/api/paas/v4/chat/completions',
        'model': 'glm-4',
        'timeout': 120,
    },
    'siliconflow': {
        'label': '硅基流动',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': 'https://api.siliconflow.cn/v1/chat/completions',
        'model': 'Qwen/Qwen2.5-72B-Instruct',
        'timeout': 120,
    },
    'gitee': {
        'label': '魔力方舟(Gitee AI)',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': 'https://ai.gitee.com/v1/chat/completions',
        'model': 'DeepSeek-V3',
        'timeout': 120,
    },
    'ollama': {
        'label': 'Ollama',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': 'http://localhost:11434/v1/chat/completions',
        'model': 'llama3.2',
        'timeout': 180,
        'auth_optional': True,
    },
    'custom': {
        'label': '自定义模型',
        'protocol': AI_PROTOCOL_OPENAI,
        'url': '',
        'model': '',
        'timeout': 120,
        'auth_optional': True,
    },
}

# 模型标识 → 中文名称（提示语、错误信息共用）
AI_MODEL_LABELS = {key: value['label'] for key, value in AI_PROVIDER_SPECS.items()}


def _ai_model_label(model_name):
    """统一取展示名：内置查表；custom:<名称> 显示为「自定义中转 · 名称」"""
    if model_name in AI_MODEL_LABELS:
        return AI_MODEL_LABELS[model_name]
    if model_name and model_name.startswith(CUSTOM_PROVIDER_PREFIX):
        return '自定义中转 · ' + _strip_custom_prefix(model_name)
    return model_name or 'AI模型'


def _coerce_int(value, default=None):
    """宽松转 int，失败或空值返回 default。"""
    try:
        if value is None or str(value).strip() == '':
            return default
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _coerce_float(value, default=None):
    """宽松转 float，失败或空值返回 default。"""
    try:
        if value is None or str(value).strip() == '':
            return default
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_extra_settings(raw):
    """解析 AIModelConfig.extra_settings。

    历史数据里该字段是纯文本模型名（如 DeepSeek-V3 / llama3.2），
    「自定义中转」则写入 JSON。统一成 dict，两种写法都兼容。
    """
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw).strip()
    if not text:
        return {}
    if text.startswith('{'):
        try:
            value = json.loads(text)
            if isinstance(value, dict):
                return value
        except (ValueError, TypeError):
            logger.warning('extra_settings 不是合法 JSON，按模型名处理: %s', text[:80])
    return {'model': text}


def make_custom_extra_settings(model='', protocol=AI_PROTOCOL_OPENAI, auth_style='auto',
                               headers='', max_tokens='', temperature='', system_prompt=''):
    """把「自定义中转」表单字段打包成可存库的 JSON 文本。"""
    proto = (protocol or AI_PROTOCOL_OPENAI).strip().lower()
    if proto not in AI_PROTOCOLS:
        proto = AI_PROTOCOL_OPENAI
    style = (auth_style or 'auto').strip().lower() or 'auto'
    if isinstance(headers, dict):
        headers = json.dumps(headers, ensure_ascii=False)
    extra = {
        'model': (model or '').strip(),
        'protocol': proto,
        'auth_style': style,
        'headers': (headers or '').strip(),
    }
    max_tokens_int = _coerce_int(max_tokens)
    if max_tokens_int:
        extra['max_tokens'] = max_tokens_int
    temperature_float = _coerce_float(temperature)
    if temperature_float is not None:
        extra['temperature'] = temperature_float
    if system_prompt:
        extra['system_prompt'] = system_prompt
    return json.dumps(extra, ensure_ascii=False)


def parse_extra_headers(raw):
    """解析自定义请求头：支持 JSON 对象文本，也支持每行 Key: Value。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    text = str(raw).strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return {str(k): str(v) for k, v in value.items()}
    except (ValueError, TypeError):
        pass
    parsed = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or ':' not in line:
            continue
        key, _, value = line.partition(':')
        key = key.strip()
        if key:
            parsed[key] = value.strip()
    return parsed


def normalize_ai_endpoint(base_url, protocol=AI_PROTOCOL_OPENAI):
    """把用户填写的地址补全成可直接 POST 的完整端点。

    兼容这些写法（MagPie / NewAPI / one-api 的地址写法各不相同）：
        https://gw.example.com                     -> …/v1/chat/completions
        https://gw.example.com/v1                  -> …/v1/chat/completions
        https://gw.example.com/v1/chat/completions -> 原样使用
        https://gw.example.com/v1/messages         -> 原样使用（Anthropic）
        gw.example.com                             -> 自动补 https://
        localhost:11434                            -> 自动补 http://
    """
    suffix = '/messages' if protocol == AI_PROTOCOL_ANTHROPIC else '/chat/completions'
    url = (base_url or '').strip()
    if not url:
        return DEFAULT_AI_ENDPOINTS.get(protocol, DEFAULT_AI_ENDPOINTS[AI_PROTOCOL_OPENAI])
    if '://' not in url:
        host = url.split('/')[0].split(':')[0].lower()
        local_hosts = ('localhost', '127.0.0.1', '0.0.0.0', '[::1]', 'host.docker.internal')
        private_lan = host.startswith('192.168.') or host.startswith('10.') or host.startswith('172.')
        scheme = 'http' if host in local_hosts or private_lan else 'https'
        url = f'{scheme}://{url}'
    url = url.rstrip('/')
    lowered = url.lower()
    if lowered.endswith('/chat/completions') or lowered.endswith('/messages') or lowered.endswith('/completions'):
        return url
    if lowered.endswith('/v1') or lowered.endswith('/v2') or lowered.endswith('/v3') or lowered.endswith('/v4'):
        return url + suffix
    return url + '/v1' + suffix


def build_ai_headers(api_key, protocol=AI_PROTOCOL_OPENAI, auth_style='auto', extra_headers=None):
    """构造请求头。

    auth_style:
        auto     —— 按协议选择：openai 用 Authorization: Bearer；
                    anthropic 用 x-api-key + anthropic-version
        bearer   —— 只用 Authorization: Bearer（部分 Claude 中转也走 Bearer）
        x-api-key—— 只用 x-api-key
        both     —— 两种都带（兼容要求不一的网关）
    """
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    style = (auth_style or 'auto').strip().lower() or 'auto'
    key = (api_key or '').strip()
    if protocol == AI_PROTOCOL_ANTHROPIC:
        headers['anthropic-version'] = ANTHROPIC_API_VERSION
        if key:
            if style in ('auto', 'x-api-key', 'both'):
                headers['x-api-key'] = key
            if style in ('bearer', 'both'):
                headers['Authorization'] = f'Bearer {key}'
    else:
        if key:
            if style in ('auto', 'bearer', 'both'):
                headers['Authorization'] = f'Bearer {key}'
            if style in ('x-api-key', 'both'):
                headers['x-api-key'] = key
    for name, value in parse_extra_headers(extra_headers).items():
        headers[name] = value
    return headers


def extract_ai_text(result, protocol=AI_PROTOCOL_OPENAI):
    """从响应 JSON 中取出正文，兼容各种中转的包装形态。"""
    if not isinstance(result, dict):
        return ''

    if protocol == AI_PROTOCOL_ANTHROPIC:
        blocks = result.get('content')
        if isinstance(blocks, list):
            parts, thinking = [], []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                block_type = str(block.get('type') or 'text')
                if block_type == 'text':
                    parts.append(str(block.get('text') or ''))
                elif block_type in ('thinking', 'reasoning'):
                    thinking.append(str(block.get('thinking') or block.get('text') or ''))
            text = ''.join(parts).strip()
            if text:
                return text
            # 只返回了思考块时退而取之，避免前端拿到空报告
            fallback = ''.join(thinking).strip()
            if fallback:
                return fallback

    containers = [result]
    data = result.get('data')
    if isinstance(data, dict):
        containers.append(data)

    for container in containers:
        choices = container.get('choices')
        if isinstance(choices, list) and choices:
            choice = choices[0]
            if isinstance(choice, dict):
                message = choice.get('message')
                if isinstance(message, dict):
                    content = message.get('content')
                    if isinstance(content, list):
                        content = ''.join(
                            str(part.get('text') or '')
                            for part in content if isinstance(part, dict)
                        )
                    if isinstance(content, str) and content.strip():
                        return content
                    # 推理模型（如 deepseek-r1）可能只给 reasoning_content
                    reasoning = message.get('reasoning_content')
                    if isinstance(reasoning, str) and reasoning.strip():
                        return reasoning
                text = choice.get('text')
                if isinstance(text, str) and text.strip():
                    return text
        # 兼容 DashScope 原生 output.text（历史配置仍在使用时）
        output = container.get('output')
        if isinstance(output, dict):
            output_text = output.get('text')
            if isinstance(output_text, str) and output_text.strip():
                return output_text
    return ''


# 自定义中转端点的 model_name 前缀：AIModelConfig 里以 'custom:<名称>' 存一行，
# 可同时存在多个端点；不带前缀的旧 'custom' 单行在读取时自动改写为 'custom:默认中转'。
CUSTOM_PROVIDER_PREFIX = 'custom:'
CUSTOM_ENDPOINT_MAX = 8


def normalize_custom_endpoint_names(names):
    """把卡片名称整理成合法且互不重复的 custom:<名称> 键，空名/重名自动编号"""
    seen = {}
    out = []
    for raw in names:
        name = re.sub(r'[\s#]+', ' ', str(raw or '')).strip()[:30]
        if not name:
            name = '默认中转'
        base = name
        n = 2
        while name in seen:
            name = f'{base} {n}'
            n += 1
        seen[name] = True
        out.append(CUSTOM_PROVIDER_PREFIX + name)
    return out[:CUSTOM_ENDPOINT_MAX]


def _strip_custom_prefix(model_name):
    """'custom:某名称' -> '某名称'；不带前缀时原样返回"""
    text = str(model_name or '')
    return text[len(CUSTOM_PROVIDER_PREFIX):] if text.startswith(CUSTOM_PROVIDER_PREFIX) else text


def fetch_ai_models(api_key, api_url, protocol=AI_PROTOCOL_OPENAI, auth_style='auto', extra_headers=None, timeout=15):
    """从网关拉取可用模型列表，返回 (models, error)。

    OpenAI 兼容：GET {地址}/v1/models，响应 {"data": [{"id": "..."}]}
    Anthropic 兼容：GET {地址}/v1/models?limit=100，响应 {"data": [{"id": "..."}]}
    """
    if not (api_url or '').strip():
        return [], '请先填写 API 地址'

    suffix = '/v1/models' if protocol == AI_PROTOCOL_ANTHROPIC else '/models'
    url = normalize_ai_endpoint(api_url, protocol)
    # normalize 出的是 chat/completions 或 messages 端点，统一改回模型列表路径
    if url.endswith('/chat/completions'):
        url = url[:-len('/chat/completions')] + '/models'
    elif url.endswith('/messages'):
        url = url[:-len('/messages')] + '/models'
    elif url.endswith('/completions'):
        url = url[:-len('/completions')] + '/models'
    elif not url.endswith(suffix):
        url = url + suffix
    if protocol == AI_PROTOCOL_ANTHROPIC:
        url += '?limit=100'

    try:
        result = requests.get(url, headers=build_ai_headers(api_key, protocol, auth_style, extra_headers), timeout=timeout)
    except Exception as e:
        return [], f'网络请求失败: {e}'

    if result.status_code != 200:
        snippet = (result.text or '')[:300]
        return [], f'HTTP {result.status_code}: {snippet}'
    try:
        payload = result.json()
    except (ValueError, TypeError):
        return [], '响应不是有效的 JSON'

    # OpenAI: {"data": [{"id": ...}]}; Anthropic: {"data": [{"id": ...}]}；部分网关直接给数组
    items = payload.get('data') if isinstance(payload, dict) else payload
    if items is None and isinstance(payload, dict):
        items = payload.get('models')
    if not isinstance(items, list):
        return [], '响应中没有模型列表（data 字段缺失）'

    models = []
    for item in items:
        if isinstance(item, dict):
            mid = str(item.get('id') or item.get('model') or item.get('name') or '').strip()
        else:
            mid = str(item).strip()
        if mid and mid not in models:
            models.append(mid)
    if not models:
        return [], '模型列表为空（网关可能未配置可用模型）'
    models.sort()
    return models, ''


def resolve_ai_request(ai_config):
    """把一条 AI 配置翻译成一次具体的请求参数。

    返回 dict：provider / label / protocol / url / model / headers / payload 构造所需参数 / timeout
    """
    provider = (getattr(ai_config, 'selected_model', '') or '').strip()
    if provider.startswith(CUSTOM_PROVIDER_PREFIX):
        spec = AI_PROVIDER_SPECS['custom']
    else:
        spec = AI_PROVIDER_SPECS.get(provider)
    if not spec:
        raise Exception(f'不支持的AI模型: {provider or "(空)"}')

    model_cfg = _find_model_cfg(ai_config, provider)

    api_key = (model_cfg.api_key or '').strip() if model_cfg else ''
    api_url = (model_cfg.api_url or '').strip() if model_cfg else ''
    extra = parse_extra_settings(model_cfg.extra_settings if model_cfg else '')

    protocol = (str(extra.get('protocol') or spec.get('protocol') or AI_PROTOCOL_OPENAI)).strip().lower()
    if protocol not in AI_PROTOCOLS:
        protocol = AI_PROTOCOL_OPENAI

    url = normalize_ai_endpoint(api_url or spec.get('url') or '', protocol)
    model_name = str(extra.get('model') or spec.get('model') or '').strip()
    if not model_name:
        model_name = 'gpt-4o-mini' if protocol == AI_PROTOCOL_OPENAI else 'claude-3-5-sonnet-20241022'

    auth_style = str(extra.get('auth_style') or 'auto').strip().lower() or 'auto'
    headers = build_ai_headers(api_key, protocol, auth_style, extra.get('headers'))

    label = spec.get('label') or 'AI模型'
    if provider.startswith(CUSTOM_PROVIDER_PREFIX):
        label = f'自定义中转 · {_strip_custom_prefix(provider)}'

    return {
        'provider': provider,
        'label': label,
        'protocol': protocol,
        'url': url,
        'model': model_name,
        'headers': headers,
        'temperature': _coerce_float(extra.get('temperature'), 0.7),
        'max_tokens': _coerce_int(extra.get('max_tokens'), 4000) or 4000,
        'system_prompt': extra.get('system_prompt') or DEFAULT_AI_SYSTEM_PROMPT,
        'timeout': _coerce_int(extra.get('timeout'), spec.get('timeout', 120)) or 120,
        'api_key': api_key,
        'api_url': api_url,
        'extra': extra,
    }


def _find_model_cfg(ai_config, provider):
    for config_item in (getattr(ai_config, 'model_configs', None) or []):
        if config_item.model_name == provider:
            return config_item
    return None


def ai_config_ready(ai_config):
    """判断当前选中的模型配置是否具备发起调用的条件。

    Ollama 与自定义中转允许不填密钥（本地服务 / 无鉴权网关），
    此时只要填了地址即可；其余服务商必须有密钥。
    """
    if not ai_config or not getattr(ai_config, 'selected_model', ''):
        return False
    provider = ai_config.selected_model
    spec = AI_PROVIDER_SPECS.get(provider, AI_PROVIDER_SPECS['custom']) if provider.startswith(CUSTOM_PROVIDER_PREFIX) else AI_PROVIDER_SPECS.get(provider)
    if not spec:
        return False
    model_cfg = _find_model_cfg(ai_config, provider)
    if not model_cfg:
        return False
    if (model_cfg.api_key or '').strip():
        return True
    if spec.get('auth_optional') and (model_cfg.api_url or '').strip():
        return True
    return False


def call_ai_model(prompt, ai_config):
    """调用AI模型生成分析报告。

    所有服务商与第三方中转都走同一套逻辑：
      1) resolve_ai_request() 解析出协议、端点、模型、请求头；
      2) 按协议组织 payload（OpenAI messages / Anthropic messages+system）；
      3) 统一解析响应并提取正文。
    这样更换网关地址或改用 Anthropic 协议都只需改配置，不需改代码。
    """
    plan = resolve_ai_request(ai_config)
    label = plan['label']
    protocol = plan['protocol']

    if protocol == AI_PROTOCOL_ANTHROPIC:
        payload = {
            'model': plan['model'],
            'system': plan['system_prompt'],
            'messages': [{'role': 'user', 'content': prompt}],
            'temperature': plan['temperature'],
            'max_tokens': plan['max_tokens'],
        }
    else:
        payload = {
            'model': plan['model'],
            'messages': [
                {'role': 'system', 'content': plan['system_prompt']},
                {'role': 'user', 'content': prompt},
            ],
            'temperature': plan['temperature'],
            'max_tokens': plan['max_tokens'],
        }

    logger.info(
        '调用%s [provider=%s, protocol=%s] URL: %s，模型: %s，超时: %ss',
        label, plan['provider'], protocol, plan['url'], plan['model'], plan['timeout']
    )

    try:
        response = requests.post(plan['url'], headers=plan['headers'], json=payload, timeout=plan['timeout'])
    except requests.exceptions.RequestException as e:
        logger.error('%s 网络请求失败: %s', label, e)
        raise Exception(f'{label} 网络请求失败: {e}（地址：{plan["url"]}）')

    if response.status_code >= 400:
        detail = (response.text or '').strip()[:300]
        logger.error('%s 返回错误状态码 %s: %s', label, response.status_code, detail)
        raise Exception(f'{label} 调用失败（HTTP {response.status_code}）: {detail}')

    try:
        result = response.json()
    except ValueError:
        detail = (response.text or '').strip()[:300]
        logger.error('%s 返回非 JSON 响应: %s', label, detail)
        raise Exception(f'{label} 返回非 JSON 响应: {detail}')

    text = extract_ai_text(result, protocol)
    if not text or not text.strip():
        brief = json.dumps(result, ensure_ascii=False)[:300]
        logger.error('%s 返回内容为空: %s', label, brief)
        raise Exception(f'{label} 返回内容为空，原始响应: {brief}')
    return text

# 创建Jinja2环境用于后台线程渲染模板
_template_env = None

def get_template_env():
    """获取Jinja2模板环境（延迟初始化）"""
    global _template_env
    if _template_env is None:
        template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates')
        _template_env = Environment(
            loader=FileSystemLoader(template_dir),
            autoescape=select_autoescape(['html', 'xml'])
        )
    return _template_env

def save_analysis_report(task_id, report_content):
    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(id=task_id).first()
        if not task:
            return

        if not report_content or not report_content.strip():
            report_content = "本次分析未能生成有效内容。可能是由于以下原因：\n\n- 提交的数据量不足\n- 数据质量问题\n- AI模型处理异常\n\n请尝试提交更多数据或修改提示词后重新分析。"

        template = get_template_env().get_template('simple_report.html')
        html_report = template.render(task_title=task.title, report_time=datetime.now().strftime('%Y-%m-%d %H:%M:%S'), report_content=report_content)

        report_dir = os.path.join(app.root_path, 'static', 'reports')
        os.makedirs(report_dir, exist_ok=True)

        if task.report_file_path and os.path.exists(task.report_file_path):
            try:
                os.remove(task.report_file_path)
            except OSError:
                pass

        report_path = os.path.join(report_dir, f"report_{task_id}.html")
        with open(report_path, 'w', encoding='utf-8') as f:
            f.write(html_report)

        task.analysis_report = report_content
        task.report_file_path = report_path
        task.report_generated_at = datetime.now()
        db.commit()

        with progress_lock:
            completed_reports.add(task_id)

        logger.info(f"任务 {task_id} 的分析报告已保存")
    except Exception as e:
        logger.error(f"保存分析报告失败: {str(e)}")
    finally:
        db.close()

def timeout(seconds, error_message="函数执行超时"):
    """
    超时装饰器（使用线程实现，避免信号处理问题）
    """
    import threading
    from functools import wraps
    
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # 结果容器
            result = [None]
            exception = [None]
            
            # 目标函数
            def target():
                try:
                    result[0] = func(*args, **kwargs)
                except Exception as e:
                    exception[0] = e
            
            # 创建并启动线程
            thread = threading.Thread(target=target)
            thread.daemon = True
            thread.start()
            thread.join(seconds)
            
            # 检查线程是否仍在运行
            if thread.is_alive():
                # 线程超时，抛出异常
                raise TimeoutError(error_message)
            elif exception[0]:
                # 函数执行中出现异常
                raise exception[0]
            else:
                # 正常返回结果
                return result[0]
        
        return wrapper
    
    return decorator

def perform_analysis_with_custom_prompt(task_id, ai_config_id, custom_prompt):
    """
    使用自定义提示词执行分析任务
    """
    db = SessionLocal()
    try:
        # 获取任务信息
        task = db.query(Task).filter_by(id=task_id).first()
        if not task:
            with progress_lock:
                analysis_progress[task_id] = {
                    'status': 'error',
                    'message': '任务不存在'
                }
            return
        
        # 获取提交数据
        submission = db.query(Submission).filter_by(task_id=task_id).all()
        
        # 读取附件内容（如果有）
        file_content = None
        if task.attachments:
            # 读取第一个附件的内容
            first_attachment = task.attachments[0]
            if os.path.exists(first_attachment.file_path):
                file_content = read_file_content(first_attachment.file_path)
        
        # 获取AI配置
        ai_config = db.query(AIConfig).filter_by(id=ai_config_id).first()
        if not ai_config:
            with progress_lock:
                analysis_progress[task_id] = {
                    'status': 'error',
                    'message': 'AI配置不存在'
                }
            return
        
        # 验证AI配置是否具备调用条件（Ollama / 自定义中转允许不填密钥）
        if not ai_config_ready(ai_config):
            model_label = _ai_model_label(ai_config.selected_model)
            with progress_lock:
                analysis_progress[task_id] = {
                    'status': 'error',
                    'message': f'{model_label} 配置不完整（缺少 API Key 或 API 地址）'
                }
            logging.error(f'任务 {task_id}：{model_label} 配置不完整')
            return
        
        logging.info(f"任务 {task_id}：使用模型 {ai_config.selected_model}")
        
        # 进度1：正在生成提示词
        with progress_lock:
            analysis_progress[task_id] = {
                'status': 'in_progress',
                'progress': 0,
                'message': '正在生成提示词...'
            }
        
        # 生成分析提示词
        prompt = custom_prompt
        
        # 进度2：大模型分析中
        with progress_lock:
            analysis_progress[task_id] = {
                'status': 'in_progress',
                'progress': 1,
                'message': '大模型分析中，这可能需要几分钟时间...'
            }
        logging.info(f"任务 {task_id}：调用AI模型进行分析")
        
        # 设置AI调用的超时时间，根据模型类型调整
        # 中转网关与本地模型通常更慢，单独放宽超时
        if ai_config.selected_model == 'ollama' or ai_config.selected_model.startswith(CUSTOM_PROVIDER_PREFIX):
            timeout_seconds = 180
        else:
            timeout_seconds = 120
        
        # 带超时的AI模型调用
        @timeout(seconds=timeout_seconds, error_message=f"调用{ai_config.selected_model}模型超时（{timeout_seconds}秒）")
        def call_ai_with_timeout(prompt, config):
            logging.info(f"开始调用 {config.selected_model} API，提示词长度: {len(prompt)} 字符，超时设置: {timeout_seconds}秒")
            return call_ai_model(prompt, config)
        
        # 调用AI模型
        try:
            analysis_report = call_ai_with_timeout(prompt, ai_config)
            logging.info(f"成功获取 {ai_config.selected_model} API 响应，报告长度: {len(analysis_report)} 字符")
        except TimeoutError as timeout_error:
            # 处理超时错误
            error_msg = str(timeout_error)
            logging.error(f"任务 {task_id}：{error_msg}")
            with progress_lock:
                analysis_progress[task_id] = {
                    'status': 'error',
                    'message': f"分析超时：{error_msg}，请检查网络连接或稍后重试"
                }
            return
        except Exception as api_error:
            logging.error(f"任务 {task_id}：AI模型调用失败: {str(api_error)}")
            logging.error(f"详细错误堆栈: {traceback.format_exc()}")
            with progress_lock:
                analysis_progress[task_id] = {
                    'status': 'error',
                    'message': f'API调用失败: {str(api_error)}'
                }
            return
        
        # 检查是否是错误消息
        if analysis_report.startswith("错误：") or \
           (analysis_report.startswith("DeepSeek API调用") and "失败" in analysis_report) or \
           (analysis_report.startswith("豆包API调用") and "失败" in analysis_report):
            logging.error(f"任务 {task_id}：AI模型返回错误: {analysis_report}")
            raise Exception(analysis_report)
        
        # 保存结果到文件和数据库
        with progress_lock:
            save_analysis_report(task_id, analysis_report)
            analysis_results[task_id] = analysis_report
            # 报告正文已落库/落盘，这里只留最近若干份做进度查询，避免长跑进程内存单调上涨
            while len(analysis_results) > 20:
                analysis_results.pop(next(iter(analysis_results)), None)
            while len(analysis_progress) > 100:
                analysis_progress.pop(next(iter(analysis_progress)), None)
            analysis_progress[task_id] = {
                'status': 'completed',
                'progress': 3,
                'message': '分析完成，请查看报告'
            }
            
    except Exception as e:
        # 处理错误
        with progress_lock:
            analysis_progress[task_id] = {
                'status': 'error',
                'message': f'分析过程中出错: {str(e)}'
            }
    finally:
        db.close()

def _cli_get_qf_config():
    """读取 QFLink 配置；没有配置或没有 auth_code 时返回 None"""
    db = SessionLocal()
    try:
        qf_config = db.query(QFConfig).first()
        if qf_config and qf_config.auth_code:
            return qf_config
        return None
    finally:
        db.close()


def _cli_enabled():
    """CLI 功能是否启用（以 QFLink 授权码是否配置为开关）"""
    return _cli_get_qf_config() is not None


def _cli_auth_response(enabled_required=True):
    """CLI 未启用或 QFLink 未配置时返回 403"""
    if enabled_required and not _cli_enabled():
        return jsonify({
            'success': False,
            'code': 'cli_disabled',
            'message': 'CLI 功能未开启。请先在个人中心填写 QFLink 授权码以启用 CLI。'
        }), 403
    return None


def _get_cli_credentials():
    """从请求中提取 CLI 认证字段，支持 JSON 和表单。返回 (username, password, auth_code)。
    username 做 NFC 规范化并去除首尾空白与常见零宽字符；password 不做空白裁剪，原样使用。
    """
    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict()

    import unicodedata
    username = str(data.get('username', '') or '')
    username = unicodedata.normalize('NFC', username)
    for zw in ('\u200b', '\u200c', '\u200d', '\ufeff', '\u00a0'):
        username = username.replace(zw, ' ' if zw == '\u00a0' else '')
    username = username.strip()
    password = data.get('password') or None
    if not isinstance(password, str):
        password = None
    auth_code = (data.get('auth_code') or '').strip() or None
    return username, password, auth_code


def _authenticate_cli(username, password=None, auth_code=None):
    """本地 CLI 认证：先校验本地用户，再校验 QFLink 授权码。
    返回 (user, error_message, status_code)
    """
    qf_config = _cli_get_qf_config()
    if not qf_config:
        return None, 'CLI 功能未开启', 403

    if not username:
        return None, '缺少 username', 400
    if not password and not auth_code:
        return None, '缺少 password 或 auth_code', 400

    db = SessionLocal()
    try:
        user = db.query(User).filter_by(username=username).first()
        if not user:
            return None, '用户名或密码错误', 401

        # 优先使用 auth_code 校验；没有时回退到本地密码
        if auth_code:
            if auth_code != qf_config.auth_code:
                return None, '用户名或授权码错误', 401
        else:
            if not check_password_hash(user.password, password):
                return None, '用户名或密码错误', 401

        return user, None, 200
    finally:
        db.close()


def qflink_verify(username, password=None, auth_code=None, online_base='https://quickform.cn', client='teacher'):
    """调用在线版 /cli/qflink/verify 校验身份
    返回: (success: bool, result: dict, message: str)
    """
    if not username:
        return False, None, '用户名不能为空'
    if not password and not auth_code:
        return False, None, '请输入密码或授权码'

    payload = {'username': username, 'client': client}
    if auth_code:
        payload['auth_code'] = auth_code
    else:
        payload['password'] = password

    try:
        verify_url = f"{online_base.rstrip('/')}/cli/qflink/verify"
        response = requests.post(verify_url, json=payload, timeout=15)
        result = response.json()
        if result.get('success'):
            return True, result, None
        else:
            return False, result, result.get('message', '认证失败')
    except Exception as e:
        return False, None, f'连接失败: {str(e)}'

# 路由函数
@app.route('/login', methods=['GET', 'POST'])
def login():
    # 判断是否显示 QuickForm.cn 登录选项（仅当存在默认用户且密码未修改时显示）
    show_qf_login = False
    db = SessionLocal()
    try:
        default_user = db.query(User).filter_by(username=cfg.ADMIN_USER).first()
        if default_user and check_password_hash(default_user.password, 'quickform'):
            show_qf_login = True
    finally:
        db.close()

    if request.method == 'POST':
        # QuickForm.cn 登录流程
        if request.form.get('qf_login'):
            qf_username = request.form.get('qf_username', '').strip()
            qf_password = request.form.get('qf_password', '').strip() or None
            qf_online_base = request.form.get('qf_online_base', '').strip() or 'https://quickform.cn'

            if not qf_username:
                flash('请输入 QuickForm.cn 用户名', 'danger')
                return render_template('login.html', show_qf_login=show_qf_login)
            if not qf_password:
                flash('请输入 QuickForm.cn 密码', 'danger')
                return render_template('login.html', show_qf_login=show_qf_login)

            success, result, message = qflink_verify(
                username=qf_username,
                password=qf_password,
                online_base=qf_online_base
            )

            if success:
                db = SessionLocal()
                try:
                    # 更新本地默认用户为 QuickForm.cn 账号
                    user = db.query(User).filter_by(username=cfg.ADMIN_USER).first()
                    if user:
                        user.username = qf_username
                        user.password = generate_password_hash(qf_password)
                        db.commit()

                        # 同步到 QF 数据互联配置（不在本地保存密码明文，保留原有授权码）
                        qf_config = db.query(QFConfig).first()
                        if not qf_config:
                            qf_config = QFConfig(
                                username=qf_username,
                                password='',  # 不保存明文密码
                                auth_code='',
                                online_base=qf_online_base
                            )
                            db.add(qf_config)
                        else:
                            qf_config.username = qf_username
                            qf_config.password = ''  # 清空明文密码
                            qf_config.online_base = qf_online_base
                            # 保留 qf_config.auth_code 原值，不覆盖
                        db.commit()

                        login_user(user)
                        session['must_change_password'] = False
                        flash(_('QuickForm.cn 登录成功，已同步账号信息'), 'success')
                        next_page = request.args.get('next')
                        return redirect(next_page) if next_page else redirect(url_for('dashboard'))
                finally:
                    db.close()
            else:
                flash('QuickForm.cn 认证失败: ' + message, 'danger')

            return render_template('login.html', show_qf_login=show_qf_login)

        # 本地登录流程
        username = request.form.get('username')
        password = request.form.get('password')

        _ip = _client_ip()
        _locked = _login_locked_for(_ip)
        if _locked:
            flash(f'登录尝试过于频繁，请 {_locked} 秒后再试', 'danger')
            return render_template('login.html', show_qf_login=show_qf_login), 429

        db = SessionLocal()
        try:
            user = db.query(User).filter_by(username=username).first()
            
            if user and check_password_hash(user.password, password):
                _clear_login_failures(_ip)
                login_user(user)
                session['must_change_password'] = (password == 'quickform')
                
                if password == 'quickform':
                    flash('请修改您的默认密码', 'warning')
                    return redirect(url_for('profile'))
                
                next_page = request.args.get('next')
                return redirect(next_page) if next_page else redirect(url_for('dashboard'))
            else:
                _record_login_failure(_ip)
                flash('用户名或密码错误', 'danger')
        finally:
            db.close()
    
    return render_template('login.html', show_qf_login=show_qf_login)

@app.route('/logout')
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/')
def index():
    return render_template('home.html')

@app.route('/dashboard')
@login_required
def dashboard():
    db = SessionLocal()
    try:
        tasks = db.query(Task).order_by(Task.created_at.desc()).all()
        return render_template('dashboard.html', tasks=tasks)
    finally:
        db.close()

@app.route('/generate_report/<int:task_id>', methods=['GET', 'POST'])
@login_required
def generate_report(task_id):
    """
    在新页面中生成分析报告
    """
    # 添加详细的请求日志
    logger.info(f"收到生成报告请求 - Task ID: {task_id}, Method: {request.method}")
    logger.info(f"请求URL: {request.url}")
    logger.info(f"请求参数: {dict(request.args)}")
    logger.info(f"表单数据: {dict(request.form)}")
    logger.info(f"请求头: {dict(request.headers)}")
    
    db = SessionLocal()
    try:
        # 检查任务权限
        task = db.query(Task).filter_by(id=task_id).first()
        if not task:
            logger.warning(f"任务不存在或无权访问 - Task ID: {task_id}")
            return render_template('generate_report.html', error='任务不存在或无权访问')

        # 获取AI配置
        ai_config = db.query(AIConfig).first()
        if not ai_config or not ai_config.selected_model:
            flash('请先在配置页面设置AI模型和API密钥', 'warning')
            return redirect(url_for('profile'))
        
        # 验证配置完整性（Ollama / 自定义中转允许不填密钥）
        if not ai_config_ready(ai_config):
            model_label = _ai_model_label(ai_config.selected_model)
            flash(f'请先完善{model_label} 的 API Key 或 API 地址配置', 'warning')
            return redirect(url_for('profile'))
        
        # 获取提示词
        custom_prompt = None
        if request.method == 'GET' and 'prompt' in request.args:
            custom_prompt = request.args.get('prompt')
            logger.info(f"从GET参数获取提示词，长度: {len(custom_prompt) if custom_prompt else 0}")
        elif request.method == 'POST' and 'custom_prompt' in request.form:
            custom_prompt = request.form.get('custom_prompt')
            logger.info(f"从POST表单获取提示词，长度: {len(custom_prompt) if custom_prompt else 0}")
        
        # 如果没有提示词，生成默认提示词
        if not custom_prompt:
            logger.info("未提供自定义提示词，生成默认提示词")
            submission = db.query(Submission).filter_by(task_id=task_id).all()
            file_content = None
            if task.attachments:
                # 读取第一个附件的内容
                first_attachment = task.attachments[0]
                if os.path.exists(first_attachment.file_path):
                    file_content = read_file_content(first_attachment.file_path)
            custom_prompt = generate_analysis_prompt(task, submission, file_content)
            logger.info(f"生成默认提示词，长度: {len(custom_prompt) if custom_prompt else 0}")
        else:
            logger.info(f"使用自定义提示词，长度: {len(custom_prompt)}")
        
        # 验证提示词不为空
        if not custom_prompt or not custom_prompt.strip():
            logger.warning("提示词为空或只包含空白字符")
            return render_template('generate_report.html', task=task, error="提示词不能为空", ai_config=ai_config)
        
        logger.info(f"开始生成报告任务 {task_id}，使用模型 {ai_config.selected_model}")
        
        # 执行分析
        try:
            # 进度显示
            progress_message = "正在使用AI模型分析数据..."
            
            # 设置超时时间
            if ai_config.selected_model == 'ollama' or ai_config.selected_model.startswith(CUSTOM_PROVIDER_PREFIX):
                timeout_seconds = 180
            else:
                timeout_seconds = 120
            
            # 调用AI模型
            @timeout(seconds=timeout_seconds, error_message=f"调用{ai_config.selected_model}模型超时（{timeout_seconds}秒）")
            def call_ai_with_timeout(prompt, config):
                return call_ai_model(prompt, config)
            
            # 执行分析
            analysis_report = call_ai_with_timeout(custom_prompt, ai_config)
            
            # 保存报告
            save_analysis_report(task_id, analysis_report)
            
            # 成功显示报告
            return render_template('generate_report.html', 
                                 task=task, 
                                 report=analysis_report,
                                 preview_prompt=custom_prompt,
                                 ai_config=ai_config)
            
        except Exception as e:
            logger.error(f"生成报告失败: {str(e)}")
            return render_template('generate_report.html', 
                                 task=task, 
                                 error=f'生成报告失败: {str(e)}',
                                 preview_prompt=custom_prompt,
                                 ai_config=ai_config)
            
    except Exception as e:
        logger.error(f"访问生成报告页面失败: {str(e)}")
        flash('生成报告时出现错误', 'danger')
        return redirect(url_for('task_detail', task_id=task_id))
    finally:
        db.close()

@app.route('/create_task', methods=['GET', 'POST'])
@login_required
def create_task():
    if request.method == 'POST':
        title = request.form.get('title')
        description = request.form.get('description')
        
        db = SessionLocal()
        try:
            task = Task(title=title, description=description)
            db.add(task)
            db.commit()
            
            # 处理多附件上传
            # 支持file、file_2、file_3等多个文件字段
            file_fields = ['file', 'file_2', 'file_3']
            for field_name in file_fields:
                if field_name in request.files and request.files[field_name].filename != '':
                    file = request.files[field_name]
                    unique_filename, filepath = save_uploaded_file(file)
                    if unique_filename:
                        attachment = Attachment(
                            task_id=task.id,
                            file_name=file.filename,
                            file_path=filepath
                        )
                        db.add(attachment)

            db.commit()
            
            flash('数据任务创建成功', 'success')
            return redirect(url_for('task_detail', task_id=task.id))
        finally:
            db.close()
    return render_template('create_task.html')

@app.route('/import_task', methods=['GET', 'POST'])
@login_required
def import_task():
    tasks = []
    error = None

    def _fetch_tasks(username, password, auth_code, online_base):
        """通过 verify + list 获取任务列表，返回 (tasks, error, verify_result)"""
        success, verify_result, msg = qflink_verify(
            username=username,
            password=password,
            auth_code=auth_code,
            online_base=online_base
        )
        if not success:
            return None, msg, None

        qflink_info = verify_result.get('qflink', {})
        cli_endpoints = qflink_info.get('cli_endpoints', {})
        list_endpoint = cli_endpoints.get('list')
        if not list_endpoint:
            return None, '服务器未返回任务列表接口', verify_result

        list_url = f"{online_base.rstrip('/')}{list_endpoint}"
        payload = {'username': username}
        if auth_code:
            payload['auth_code'] = auth_code
        else:
            payload['password'] = password
        try:
            list_resp = requests.post(list_url, json=payload, timeout=15)
            list_result = list_resp.json()
            if list_result.get('success'):
                return list_result.get('tasks', []), None, verify_result
            else:
                return None, list_result.get('message', '获取任务列表失败'), verify_result
        except Exception as e:
            return None, f'获取任务列表失败: {str(e)}', verify_result

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip() or None
        auth_code = request.form.get('auth_code', '').strip() or None
        online_base = request.form.get('online_base', '').strip() or 'https://quickform.cn'

        if not username:
            error = '请输入用户名'
        elif not password and not auth_code:
            error = '请输入密码或授权码'
        else:
            tasks, error, verify_result = _fetch_tasks(username, password, auth_code, online_base)
            if verify_result:
                # 保存 verify 结果到 session，供后续使用
                session['qflink_verify'] = verify_result
                session['qflink_username'] = username
                session['qflink_password'] = password
                session['qflink_auth_code'] = auth_code
                session['qflink_online_base'] = online_base
    else:
        # GET：尝试从 QFConfig 自动拉取
        db = SessionLocal()
        try:
            qf_config = db.query(QFConfig).first()
            if qf_config and qf_config.username:
                username = qf_config.username
                password = qf_config.password or None
                auth_code = qf_config.auth_code or None
                online_base = qf_config.online_base or 'https://quickform.cn'
                if password or auth_code:
                    tasks, error, verify_result = _fetch_tasks(username, password, auth_code, online_base)
                    if verify_result:
                        session['qflink_verify'] = verify_result
                        session['qflink_username'] = username
                        session['qflink_password'] = password
                        session['qflink_auth_code'] = auth_code
                        session['qflink_online_base'] = online_base
        finally:
            db.close()

        tasks_param = request.args.get('tasks')
        if tasks_param:
            try:
                tasks = json.loads(tasks_param)
            except:
                tasks = []

    return render_template('import_task.html', tasks=tasks, error=error)

@app.route('/import_task_action/<string:apiid>')
@login_required
def import_task_action(apiid):
    task_name = request.args.get('task_name', '导入的任务')
    is_ajax = request.args.get('ajax') == '1'
    include_data = request.args.get('include_data') == '1'

    db = SessionLocal()
    try:
        # 优先从 session 获取 qflink 配置
        qflink_username = session.get('qflink_username')
        qflink_password = session.get('qflink_password')
        qflink_auth_code = session.get('qflink_auth_code')
        qflink_online_base = session.get('qflink_online_base', 'https://quickform.cn')
        qflink_verify_result = session.get('qflink_verify')

        # 回退到旧 session 或 QFConfig
        if not qflink_username:
            qflink_username = session.get('quickform_username')
            qflink_password = session.get('quickform_password')
        if not qflink_username:
            qf_config = db.query(QFConfig).first()
            if qf_config and qf_config.username:
                qflink_username = qf_config.username
                qflink_password = qf_config.password or None
                qflink_auth_code = qf_config.auth_code or None
                qflink_online_base = qf_config.online_base or 'https://quickform.cn'

        if not qflink_username or (not qflink_password and not qflink_auth_code):
            msg = '请先获取任务列表以验证quickform.cn账号'
            if is_ajax:
                return jsonify({'success': False, 'message': msg})
            flash(msg, 'danger')
            return redirect(url_for('import_task'))

        # 如果没有 verify 结果，重新验证
        if not qflink_verify_result:
            success, qflink_verify_result, msg = qflink_verify(
                username=qflink_username,
                password=qflink_password,
                auth_code=qflink_auth_code,
                online_base=qflink_online_base
            )
            if not success:
                if is_ajax:
                    return jsonify({'success': False, 'message': msg})
                flash(msg, 'danger')
                return redirect(url_for('import_task'))
            session['qflink_verify'] = qflink_verify_result

        qflink_info = qflink_verify_result.get('qflink', {})
        cli_endpoints = qflink_info.get('cli_endpoints', {})
        show_endpoint = cli_endpoints.get('show')
        if not show_endpoint:
            msg = '服务器未返回任务详情接口'
            if is_ajax:
                return jsonify({'success': False, 'message': msg})
            flash(msg, 'danger')
            return redirect(url_for('import_task'))

        show_url = f"{qflink_online_base.rstrip('/')}{show_endpoint}"
        show_payload = {
            'username': qflink_username,
            'apiid': apiid
        }
        if qflink_auth_code:
            show_payload['auth_code'] = qflink_auth_code
        else:
            show_payload['password'] = qflink_password
        if include_data:
            show_payload['include_data'] = True

        try:
            response = requests.post(show_url, json=show_payload, timeout=60)
            logger = logging.getLogger(__name__)
            logger.info(f"CLI show response status: {response.status_code}")
            logger.info(f"CLI show response text: {response.text[:500] if response.text else 'empty'}")

            if response.status_code != 200:
                msg = f'获取任务信息失败: HTTP {response.status_code}'
                if is_ajax:
                    return jsonify({'success': False, 'message': msg})
                flash(msg, 'danger')
                return redirect(url_for('import_task'))

            task_info = response.json()
        except json.JSONDecodeError as e:
            msg = '获取任务信息失败: 响应格式错误'
            if is_ajax:
                return jsonify({'success': False, 'message': msg})
            flash(msg, 'danger')
            return redirect(url_for('import_task'))
        except Exception as e:
            msg = f'获取任务信息失败: {str(e)}'
            if is_ajax:
                return jsonify({'success': False, 'message': msg})
            flash(msg, 'danger')
            return redirect(url_for('import_task'))

        if not task_info.get('success'):
            msg = f'获取任务信息失败: {task_info.get("message", "未知错误")}'
            if is_ajax:
                return jsonify({'success': False, 'message': msg})
            flash(msg, 'danger')
            return redirect(url_for('import_task'))

        # 检查是否可导入数据
        can_import = task_info.get('can_import_submissions', True)
        import_data_note = task_info.get('import_data_note', '')
        if include_data and not can_import:
            msg = import_data_note or '该任务不支持导入数据'
            if is_ajax:
                return jsonify({'success': False, 'message': msg})
            flash(msg, 'danger')
            return redirect(url_for('import_task'))

        task_title = task_info.get('name', task_name)
        task_intro = task_info.get('intro', '')
        tutorial_link = task_info.get('tutorial', '')
        share_url = task_info.get('share_url', '')
        attachments_info = task_info.get('attachments', [])
        submissions_data = task_info.get('submissions', []) if include_data else []

        existing_task = db.query(Task).filter_by(task_id=apiid).first()
        if existing_task:
            # apiid 冲突时调用 /cli/add 新建任务
            add_endpoint = cli_endpoints.get('add')
            if add_endpoint:
                try:
                    add_url = f"{qflink_online_base.rstrip('/')}{add_endpoint}"
                    add_payload = {
                        'username': qflink_username,
                        'name': task_title,
                        'intro': task_intro
                    }
                    if qflink_auth_code:
                        add_payload['auth_code'] = qflink_auth_code
                    else:
                        add_payload['password'] = qflink_password
                    add_resp = requests.post(add_url, json=add_payload, timeout=15)
                    add_result = add_resp.json()
                    if add_result.get('success'):
                        new_api_id = add_result.get('apiid') or generate_custom_id()
                        info_msg = f'API {apiid} 已存在，已在线新建任务，新API: {new_api_id}'
                    else:
                        new_api_id = generate_custom_id()
                        info_msg = f'API {apiid} 已存在，在线新建失败，已生成本地API: {new_api_id}'
                except Exception as e:
                    new_api_id = generate_custom_id()
                    info_msg = f'API {apiid} 已存在，在线新建失败，已生成本地API: {new_api_id}'
            else:
                new_api_id = generate_custom_id()
                info_msg = f'API {apiid} 已存在，已生成新API: {new_api_id}'
            if is_ajax:
                flash(info_msg, 'info')
            else:
                flash(info_msg, 'info')
        else:
            new_api_id = apiid

        new_task = Task(
            title=task_title,
            description=task_intro,
            task_id=new_api_id
        )
        db.add(new_task)
        db.flush()

        # 导入提交数据
        if submissions_data and include_data:
            imported_count = 0
            for sub in submissions_data:
                if isinstance(sub, dict):
                    submission_data = json.dumps(sub, ensure_ascii=False)
                    new_submission = Submission(
                        task_id=new_task.id,
                        data=submission_data,
                        created_at=datetime.now()
                    )
                    db.add(new_submission)
                    imported_count += 1
            if is_ajax:
                flash(f'已导入 {imported_count} 条提交数据', 'info')
            else:
                flash(f'已导入 {imported_count} 条提交数据', 'info')

        for attachment in attachments_info:
            attachment_name = attachment.get('name', '')
            attachment_url = attachment.get('url', '')

            if not attachment_url or not attachment_name.endswith('.html'):
                continue

            try:
                html_response = requests.get(attachment_url, timeout=30)
                html_bytes = html_response.content
                detected_encoding = detect_html_encoding(html_bytes)
                if detected_encoding:
                    html_content = html_bytes.decode(detected_encoding, errors='replace')
                else:
                    html_content = html_bytes.decode('utf-8', errors='replace')

                pattern = rf'https?://quickform\.cn/api/([a-zA-Z0-9]+)'
                new_api_pattern = '/api/' + new_api_id
                modified_html = re.sub(pattern, new_api_pattern, html_content)

                short_uuid = uuid.uuid4().hex[:10]
                ext = attachment_name.rsplit('.', 1)[-1].lower() if '.' in attachment_name else ''
                short_name = attachment_name.rsplit('.', 1)[0][:10] if '.' in attachment_name else attachment_name[:10]
                unique_filename = f"{short_uuid}_{short_name}.{ext}" if ext else f"{short_uuid}_{short_name}"
                uploads_dir = os.path.join(app.root_path, 'static', 'assets')
                os.makedirs(uploads_dir, exist_ok=True)
                file_path = os.path.join(uploads_dir, unique_filename)

                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(modified_html)

                relative_path = os.path.join('static', 'assets', unique_filename)

                db_attachment = Attachment(
                    task_id=new_task.id,
                    file_name=attachment_name,
                    file_path=relative_path
                )
                db.add(db_attachment)
            except Exception as e:
                flash(f'下载附件 {attachment_name} 失败: {str(e)}', 'warning')

        db.commit()
        success_msg = f'任务"{task_title}"导入成功，API ID: {new_api_id}'

        if is_ajax:
            return jsonify({
                'success': True,
                'message': success_msg,
                'task_id': new_task.id,
                'new_api_id': new_api_id,
                'original_apiid': apiid
            })

        flash(success_msg, 'success')
        return redirect(url_for('task_detail', task_id=new_task.id))
    except Exception as e:
        msg = f'任务导入失败: {str(e)}'
        if is_ajax:
            return jsonify({'success': False, 'message': msg})
        flash(msg, 'danger')
        return redirect(url_for('import_task'))
    finally:
        db.close()

@app.route('/skills-app')
def skills_app():
    """技能应用：CLI 使用指南页面（公开访问，无需登录）"""
    return render_template('skills_app.html')

@app.route('/tutorials')
def tutorials():
    """开源教程：三种提示词写法 + 官方教程入口（公开访问，无需登录）"""
    return render_template('tutorials.html')

@app.route('/import_task_by_url')
@login_required
def import_task_by_url():
    task_url = request.args.get('url', '')
    
    match = re.search(r'/api/([a-zA-Z0-9]+)', task_url)
    if not match:
        flash('无效的任务URL格式', 'danger')
        return redirect(url_for('import_task'))
    
    apiid = match.group(1)
    
    return redirect(url_for('import_task_action', apiid=apiid, task_name=f'任务{apiid}'))

@app.route('/import_task_from_file', methods=['POST'])
@login_required
def import_task_from_file():
    import zipfile
    logger = logging.getLogger(__name__)
    logger.info(f"Request files: {request.files}")
    logger.info(f"Request form: {request.form}")
    
    if 'task_file' not in request.files:
        flash('没有文件上传', 'danger')
        return redirect(url_for('import_task'))
    
    file = request.files['task_file']
    if file.filename == '':
        flash('没有选择文件', 'danger')
        return redirect(url_for('import_task'))

    try:
        zip_bytes = file.read()
        zip_file = zipfile.ZipFile(io.BytesIO(zip_bytes))
        
        json_content = decode_bytes(zip_file.read('quickform-task-migration.json'))
        import json
        task_data = json.loads(json_content)
        
        original_api_id = task_data.get('api_id', '')
        title = task_data.get('title', '未命名任务')
        description = task_data.get('description', '')
        html_files = task_data.get('html_files', [])
        
        db = SessionLocal()
        try:
            existing_task = db.query(Task).filter_by(task_id=original_api_id).first()
            
            if existing_task:
                new_api_id = generate_custom_id()
                flash(f'API {original_api_id} 已存在，已生成新API: {new_api_id}', 'info')
            else:
                new_api_id = original_api_id
            
            new_task = Task(
                title=title,
                description=description,
                task_id=new_api_id
            )
            db.add(new_task)
            db.flush()
            
            for html_file_info in html_files:
                archive_name = html_file_info.get('archive_name', '')
                original_name = html_file_info.get('original_name', '')
                
                if archive_name and archive_name in zip_file.namelist():
                    html_content = decode_bytes(zip_file.read(archive_name))

                    pattern = rf'https?://quickform\.cn/api/([a-zA-Z0-9]+)'
                    new_api_pattern = '/api/' + new_api_id
                    modified_html = re.sub(pattern, new_api_pattern, html_content)
                    
                    if original_api_id and original_api_id != new_api_id:
                        modified_html = modified_html.replace('/api/' + original_api_id, '/api/' + new_api_id)
                    
                    unique_filename = f"{uuid.uuid4().hex[:10]}_{original_name}"
                    uploads_dir = os.path.join(app.root_path, cfg.UPLOAD_FOLDER)
                    os.makedirs(uploads_dir, exist_ok=True)
                    file_path = os.path.join(uploads_dir, unique_filename)

                    with open(file_path, 'w', encoding='utf-8') as f:
                        f.write(modified_html)

                    relative_path = f'{cfg.UPLOAD_FOLDER}/{unique_filename}'
                    
                    attachment = Attachment(
                        task_id=new_task.id,
                        file_name=original_name,
                        file_path=relative_path
                    )
                    db.add(attachment)

            # 支持旧格式（submissions 嵌入 JSON）和新格式（submissions_file 指向外部文件）
            submissions = []
            if task_data.get('submissions_file'):
                sub_file_name = task_data['submissions_file']
                if sub_file_name in zip_file.namelist():
                    sub_content = decode_bytes(zip_file.read(sub_file_name))
                    submissions = json.loads(sub_content)
                else:
                    logger.warning(f"submissions_file {sub_file_name} not found in zip")
            else:
                submissions = task_data.get('submissions', [])

            for sub_info in submissions:
                raw_data = sub_info.get('data', '{}')
                if isinstance(raw_data, dict):
                    raw_str = json.dumps(raw_data, ensure_ascii=False)
                else:
                    raw_str = str(raw_data)
                if original_api_id and original_api_id != new_api_id:
                    raw_str = raw_str.replace(original_api_id, new_api_id)

                # 新格式中有 submitted_at 字段
                sub_at = datetime.now()
                if sub_info.get('submitted_at'):
                    try:
                        sub_at = datetime.strptime(sub_info['submitted_at'], '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        try:
                            sub_at = datetime.fromisoformat(sub_info['submitted_at'].replace('Z', '+00:00'))
                        except Exception:
                            pass

                sub = Submission(
                    task_id=new_task.id,
                    data=raw_str,
                    submitted_at=sub_at
                )
                db.add(sub)

            # 支持旧格式 api_uploads 和新格式 attachment_files
            attachment_files = task_data.get('attachment_files', task_data.get('api_uploads', []))
            if attachment_files:
                upload_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER, new_api_id)
                os.makedirs(upload_dir, exist_ok=True)
                for file_info in attachment_files:
                    arc_name = file_info.get('archive_name', '')
                    original_name = file_info.get('original_name', '')
                    # 新格式可能没有 original_name，从 archive_name 提取文件名
                    if not original_name and arc_name:
                        original_name = os.path.basename(arc_name)
                    if arc_name and arc_name in zip_file.namelist() and original_name:
                        file_content = zip_file.read(arc_name)
                        # 只取文件名并过滤非法字符：任务包里的 original_name 可能带 ../ 之类的路径
                        safe_name = secure_filename(os.path.basename(original_name)) or uuid.uuid4().hex[:10]
                        save_path = os.path.join(upload_dir, safe_name)
                        if not os.path.realpath(save_path).startswith(os.path.realpath(upload_dir) + os.sep):
                            logger.warning(f'跳过非法附件路径: {original_name}')
                            continue
                        with open(save_path, 'wb') as f:
                            f.write(file_content)

            db.commit()
            flash(f'任务"{title}"导入成功，API ID: {new_api_id}', 'success')
            return redirect(url_for('task_detail', task_id=new_task.id))
        finally:
            db.close()
    except zipfile.BadZipFile:
        flash('无效的压缩包文件', 'danger')
    except KeyError as e:
        flash(f'压缩包内缺少必要文件: {str(e)}', 'danger')
    except Exception as e:
        flash(f'导入失败: {str(e)}', 'danger')
    
    return redirect(url_for('import_task'))

@app.route('/task/<int:task_id>/upload', methods=['POST'])
@login_required
def upload_task_attachment(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'})

        if 'file' not in request.files:
            return jsonify({'success': False, 'message': '没有文件'})
        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'message': '没有选择文件'})

        unique_filename, filepath = save_uploaded_file(file)
        if unique_filename:
            attachment = Attachment(
                task_id=task.id,
                file_name=file.filename,
                file_path=filepath
            )
            db.add(attachment)
            db.commit()
            return jsonify({'success': True, 'message': '文件上传成功'})
        else:
            return jsonify({'success': False, 'message': '文件保存失败'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
    finally:
        db.close()

@app.route('/task/<int:task_id>')
@login_required
def task_detail(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        submission = db.query(Submission).filter_by(task_id=task.id).order_by(Submission.submitted_at.desc()).all()
        upload_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER, task.task_id)
        has_api_uploads = os.path.exists(upload_dir) and any(os.path.isfile(os.path.join(upload_dir, f)) for f in os.listdir(upload_dir))
        return render_template('task_detail.html', task=task, submission=submission, has_api_uploads=has_api_uploads)
    finally:
        db.close()

@app.route('/task/<int:task_id>/data')
@login_required
def task_data_view(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        submission = db.query(Submission).filter_by(task_id=task.id).order_by(Submission.submitted_at.desc()).all()
        
        class SimplePagination:
            def __init__(self, page, per_page, total):
                self.page = page
                self.per_page = per_page
                self.total = total
                self.pages = 1
        
        total_submissions = len(submission)
        pagination = SimplePagination(1, 10, total_submissions)
        
        return render_template('task_data_view.html', task=task, submissions=submission, total_submissions=total_submissions, pagination=pagination)
    finally:
        db.close()

@app.route('/edit_task/<int:task_id>', methods=['GET', 'POST'])
@login_required
def edit_task(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        if request.method == 'POST':
            title = request.form.get('title')
            description = request.form.get('description')
            
            # 更新任务信息
            task.title = title
            task.description = description
            # 数据公开开关：勾选=公开（默认，兼容旧行为）；取消勾选=仅凭令牌或教师登录可读
            task.is_public = 'is_public' in request.form
            if request.form.get('rotate_token'):
                task.read_token = generate_read_token()
            
            # 处理删除附件
            remove_attachments = request.form.getlist('remove_attachments')
            for attachment_id in remove_attachments:
                attachment = db.query(Attachment).get(int(attachment_id))
                if attachment and attachment.task_id == task.id:
                    physical_path = os.path.join(app.root_path, attachment.file_path)
                    if os.path.exists(physical_path):
                        os.remove(physical_path)
                    db.delete(attachment)
            
            # 处理新附件上传：按字段类型校验后缀
            # file → html/htm，file_2 → zip
            field_ext_map = {
                'file': {'html', 'htm'},
                'file_2': {'zip'},
            }
            for field_name, allowed_exts in field_ext_map.items():
                if field_name in request.files and request.files[field_name].filename != '':
                    file = request.files[field_name]
                    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
                    if ext not in allowed_exts:
                        flash(f'{field_name} 字段仅允许扩展名: {", ".join(sorted(allowed_exts))}', 'danger')
                        return render_template('edit_task.html', task=task)
                    unique_filename, filepath = save_uploaded_file(file)
                    if unique_filename:
                        attachment = Attachment(
                            task_id=task.id,
                            file_name=file.filename,
                            file_path=filepath
                        )
                        db.add(attachment)
            
            db.commit()
            flash('任务更新成功', 'success')
            return redirect(url_for('task_detail', task_id=task.id))
        
        return render_template('edit_task.html', task=task)
    finally:
        db.close()

@app.route('/delete_submission/<int:submission_id>', methods=['POST', 'GET'])
@login_required
def delete_submission(submission_id):
    """删除单个提交数据"""
    db = SessionLocal()
    try:
        submission = db.query(Submission).get(submission_id)
        if not submission:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, 'message': '提交数据不存在'})
            flash('提交数据不存在', 'danger')
            return redirect(url_for('dashboard'))
        
        task = db.query(Task).get(submission.task_id)
        if not task:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, 'message': '任务不存在'})
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        db.delete(submission)
        db.commit()
        
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True, 'message': '提交数据已删除'})
        
        flash('提交数据已删除', 'success')
        return redirect(url_for('task_data_view', task_id=task.id))
    finally:
        db.close()

@app.route('/clear_all_submissions/<int:task_id>', methods=['POST'])
@login_required
def clear_all_submissions(task_id):
    """清空所有提交数据"""
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, 'message': '任务不存在'})
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        db.query(Submission).filter_by(task_id=task.id).delete()
        db.commit()
        
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True, 'message': '已清空所有提交数据'})
        
        flash('已清空所有提交数据', 'success')
        return redirect(url_for('task_data_view', task_id=task.id))
    finally:
        db.close()

@app.route('/delete_multiple_submissions/<int:task_id>', methods=['POST'])
@login_required
def delete_multiple_submissions(task_id):
    """批量删除提交数据"""
    db = SessionLocal()
    try:
        # 查询任务
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        # 获取要删除的提交数据ID列表
        submission_ids = request.form.getlist('submission_ids')
        if not submission_ids:
            flash('请选择要删除的提交数据', 'warning')
            return redirect(url_for('task_detail', task_id=task_id))
        
        # 转换为整数并过滤
        submission_ids = [int(sid) for sid in submission_ids if sid.isdigit()]
        
        # 查询这些提交数据
        submissions = db.query(Submission).filter(
            Submission.id.in_(submission_ids),
            Submission.task_id == task_id
        ).all()
        
        # 删除提交数据
        for submission in submissions:
            db.delete(submission)
        
        db.commit()
        flash(f'已删除 {len(submissions)} 条提交数据', 'success')
        return redirect(url_for('task_detail', task_id=task_id))
    except ValueError:
        flash('无效的提交数据ID', 'danger')
        return redirect(url_for('task_detail', task_id=task_id))
    finally:
        db.close()

@app.route('/delete_attachment/<int:attachment_id>', methods=['POST'])
@login_required
def delete_attachment(attachment_id):
    import os
    db = SessionLocal()
    try:
        attachment = db.query(Attachment).get(attachment_id)
        if not attachment:
            return jsonify({'success': False, 'message': '附件不存在'})
        
        task = db.query(Task).get(attachment.task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'})

        file_path = attachment.file_path
        physical_path = os.path.join(app.root_path, file_path)
        if os.path.exists(physical_path):
            os.remove(physical_path)
        
        db.delete(attachment)
        db.commit()
        return jsonify({'success': True, 'message': '删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
    finally:
        db.close()

@app.route('/get_attachment_content/<int:attachment_id>')
@login_required
def get_attachment_content(attachment_id):
    db = SessionLocal()
    try:
        attachment = db.query(Attachment).get(attachment_id)
        if not attachment:
            return jsonify({'success': False, 'message': '附件不存在'})

        task = db.query(Task).get(attachment.task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'})

        ext = attachment.file_name.rsplit('.', 1)[-1].lower() if '.' in attachment.file_name else ''
        if ext not in ('html', 'htm'):
            return jsonify({'success': False, 'message': '仅支持编辑 HTML/HTM 文件'})

        physical_path = os.path.join(app.root_path, attachment.file_path)
        if not os.path.exists(physical_path):
            return jsonify({'success': False, 'message': '文件不存在'})

        with open(physical_path, 'r', encoding='utf-8') as f:
            content = f.read()

        return jsonify({
            'success': True,
            'file_name': attachment.file_name,
            'content': content
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
    finally:
        db.close()

@app.route('/save_attachment_content/<int:attachment_id>', methods=['POST'])
@login_required
def save_attachment_content(attachment_id):
    db = SessionLocal()
    try:
        attachment = db.query(Attachment).get(attachment_id)
        if not attachment:
            return jsonify({'success': False, 'message': '附件不存在'})

        task = db.query(Task).get(attachment.task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'})

        ext = attachment.file_name.rsplit('.', 1)[-1].lower() if '.' in attachment.file_name else ''
        if ext not in ('html', 'htm'):
            return jsonify({'success': False, 'message': '仅支持编辑 HTML/HTM 文件'})

        physical_path = os.path.join(app.root_path, attachment.file_path)
        content = request.json.get('content', '')

        with open(physical_path, 'w', encoding='utf-8') as f:
            f.write(content)

        return jsonify({'success': True, 'message': '保存成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})
    finally:
        db.close()

@app.route('/delete_task/<int:task_id>', methods=['POST'])
@login_required
def delete_task(task_id):
    import os
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        attachments = db.query(Attachment).filter_by(task_id=task.id).all()
        for attachment in attachments:
            file_path = os.path.join(app.root_path, attachment.file_path)
            if os.path.exists(file_path):
                os.remove(file_path)
        
        upload_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER, task.task_id)
        if os.path.exists(upload_dir):
            import shutil
            shutil.rmtree(upload_dir)
        
        report_dir = os.path.join(app.root_path, 'static', 'reports')
        report_path = os.path.join(report_dir, f"report_{task.id}.html")
        if os.path.exists(report_path):
            os.remove(report_path)
        
        db.delete(task)
        db.commit()
        flash('任务已删除', 'success')
        return redirect(url_for('dashboard'))
    finally:
        db.close()

@app.route('/test_api_key', methods=['POST', 'OPTIONS'])
@login_required
def test_api_key():
    if request.method == 'OPTIONS':
        response = make_response()
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return response

    try:
        data = request.get_json(silent=True) or {}
        model = (data.get('model') or '').strip()
        api_key = (data.get('api_key') or '').strip()
        api_url = (data.get('api_url') or '').strip()
        model_name = (data.get('model_name') or '').strip()
        protocol = (data.get('protocol') or AI_PROTOCOL_OPENAI).strip().lower()
        auth_style = (data.get('auth_style') or 'auto').strip().lower()
        headers_raw = data.get('headers') or ''
        max_tokens = data.get('max_tokens') or ''
        temperature = data.get('temperature') or ''

        if not model:
            return jsonify({'success': False, 'error': '缺少必要参数'}), 400

        spec = AI_PROVIDER_SPECS['custom'] if model.startswith(CUSTOM_PROVIDER_PREFIX) else AI_PROVIDER_SPECS.get(model)
        if not spec:
            return jsonify({'success': False, 'error': f'不支持的AI模型: {model}'}), 400

        # 自定义中转与 Ollama 必须提供地址；内置服务商必须有密钥（无鉴权网关除外）
        if (model.startswith(CUSTOM_PROVIDER_PREFIX) or model == 'custom' or model == 'ollama') and not api_url:
            return jsonify({'success': False, 'error': '请先填写 API 地址'}), 400
        if not spec.get('auth_optional') and not api_key:
            return jsonify({'success': False, 'error': '请先填写 API Key'}), 400

        # 自定义中转把协议/认证方式/请求头一起打包进 extra_settings
        if model.startswith(CUSTOM_PROVIDER_PREFIX) or model == 'custom':
            extra_settings = make_custom_extra_settings(
                model=model_name,
                protocol=protocol,
                auth_style=auth_style,
                headers=headers_raw,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        else:
            extra_settings = model_name

        class TestModelConfig:
            def __init__(self, model_name, api_key, api_url, extra_settings):
                self.model_name = model_name
                self.api_key = api_key
                self.api_url = api_url
                self.extra_settings = extra_settings

        class TestAIConfig:
            def __init__(self, model, api_key, api_url, extra_settings):
                self.selected_model = model
                self.model_configs = [TestModelConfig(model, api_key, api_url, extra_settings)]

        test_config = TestAIConfig(model, api_key, api_url, extra_settings)

        test_prompt = '这是一个API密钥测试，请回复"测试成功"'

        result = call_ai_model(test_prompt, test_config)

        if result and ('测试成功' in result or 'success' in result.lower()):
            return jsonify({'success': True, 'message': 'API密钥有效'}), 200
        else:
            return jsonify({'success': True, 'message': 'API密钥有效，但返回内容不符合预期'}), 200

    except Exception as e:
        logger.error(f"API密钥测试失败: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/ai/models', methods=['POST', 'OPTIONS'])
@login_required
def ai_list_models():
    """从第三方网关拉取可用模型列表，前端用它把「手填模型名」变成下拉选择。"""
    if request.method == 'OPTIONS':
        response = make_response()
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return response

    try:
        data = request.get_json(silent=True) or {}
        models, error = fetch_ai_models(
            api_key=(data.get('api_key') or '').strip(),
            api_url=(data.get('api_url') or '').strip(),
            protocol=(data.get('protocol') or AI_PROTOCOL_OPENAI).strip().lower(),
            auth_style=(data.get('auth_style') or 'auto').strip().lower(),
            extra_headers=data.get('headers') or '',
            timeout=15,
        )
        if error:
            return jsonify({'success': False, 'error': error}), 200
        return jsonify({'success': True, 'models': models, 'count': len(models)}), 200
    except Exception as e:
        logger.error(f"模型列表拉取失败: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/qrcode')
@login_required
def generate_qrcode():
    import qrcode as qr_lib
    data = request.args.get('data', '')
    if not data:
        return 'Missing data parameter', 400
    img = qr_lib.make(data, error_correction=qr_lib.constants.ERROR_CORRECT_H)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')

def _get_all_submissions_response(task_id, include_id=False, limit=None):
    if request.method == 'OPTIONS':
        response = make_response()
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return response

    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=task_id).first()
        if not task:
            response = jsonify({'error': '任务不存在'})
            response.headers['Access-Control-Allow-Origin'] = '*'
            return response, 404

        # 任务被设为「不公开」时，必须带只读令牌（或已登录教师）才能读取
        if not _task_read_allowed(task):
            return _data_access_denied()

        # 分页：默认只返回最近 500 条，避免数据量大时一次性读全表进内存。
        # 客户端可用 ?limit= / ?offset= 翻页，或用 ?since_id= 只取新增（推荐轮询用）。
        try:
            page_limit = int(request.args.get('limit', DEFAULT_API_PAGE_SIZE))
        except (TypeError, ValueError):
            page_limit = DEFAULT_API_PAGE_SIZE
        page_limit = max(1, min(page_limit, MAX_API_PAGE_SIZE))
        try:
            page_offset = int(request.args.get('offset', 0))
        except (TypeError, ValueError):
            page_offset = 0
        page_offset = max(0, page_offset)
        since_id = request.args.get('since_id', type=int)

        query = db.query(Submission).filter_by(task_id=task.id)
        if since_id is not None:
            query = query.filter(Submission.id > since_id)
        submissions = query.order_by(Submission.id.desc()).limit(page_limit + 1).offset(page_offset).all()
        has_more = len(submissions) > page_limit
        if has_more:
            submissions = submissions[:page_limit]
        all_data = []
        for sub in reversed(submissions):
            try:
                data = json.loads(sub.data)
            except:
                try:
                    import ast
                    data = ast.literal_eval(sub.data)
                except:
                    data = {'raw_data': str(sub.data)}
            if isinstance(data, dict):
                data['submitted_at'] = sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
                if include_id:
                    data['__id'] = sub.id
                all_data.append(data)
            elif isinstance(data, list):
                entry = {'items': data, 'submitted_at': sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')}
                if include_id:
                    entry['__id'] = sub.id
                all_data.append(entry)

        submission_count = db.query(Submission).filter_by(task_id=task.id).count()
        tutorials_url = f"{request.host_url}tutorials"
        next_offset = page_offset + len(all_data) if has_more else None
        last_id = max((s.id for s in submissions), default=None)
        response_data = {
            'note': (f'Returning {len(all_data)} of {submission_count} submission(s). '
                     f'Page with ?limit=&offset=, or poll with ?since_id= for new rows only. '
                     f'Tutorials for AI agents: {tutorials_url}'),
            'submissions': all_data,
            'task_id': task_id,
            'task_title': task.title,
            'total_submissions': submission_count,
            'returned': len(all_data),
            'has_more': has_more,
            'next_offset': next_offset,
            'last_id': last_id,
            'help': tutorials_url
        }
        json_response = json.dumps(response_data, ensure_ascii=False, sort_keys=False)
        response = make_response(json_response)
        response.headers['Content-Type'] = 'application/json; charset=utf-8'
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response
    finally:
        db.close()

@app.route('/api/<string:task_id>/all', methods=['GET', 'OPTIONS'])
def get_all_submissions(task_id):
    include_id = request.args.get('include_id', '').lower() in ('1', 'true', 'yes')
    return _get_all_submissions_response(task_id, include_id=include_id)

@app.route('/api/<string:task_id>/count', methods=['GET'])
def get_submission_count(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=task_id).first()
        if not task:
            response = jsonify({'error': '任务不存在'})
            response.headers['Access-Control-Allow-Origin'] = '*'
            return response, 404

        if not _task_read_allowed(task):
            return _data_access_denied()

        total = db.query(Submission).filter_by(task_id=task.id).count()
        base_url = request.host_url.rstrip('/')

        data = {
            'task_id': task_id,
            'task_title': task.title,
            'total_submissions': total,
            'all_url': f'{base_url}/api/{task_id}/all',
            'help': f'{base_url}/tutorials',
            'note': f'Lightweight counter for polling. When total_submissions increases, fetch full JSON from {base_url}/api/{task_id}/all. Tutorials for AI agents: {base_url}/tutorials'
        }

        response = jsonify(data)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response
    finally:
        db.close()

@app.route('/api/<string:task_id>', methods=['GET', 'POST', 'OPTIONS'])
def submit_form(task_id):
    if request.method in ('GET', 'OPTIONS'):
        # 简要查询：GET /api/<apiid> 返回最新 3 条（全量请用 /api/<apiid>/all）
        include_id = request.args.get('include_id', '').lower() in ('1', 'true', 'yes')
        return _get_all_submissions_response(task_id, include_id=include_id, limit=3)

    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=task_id).first()
        if not task:
            response = jsonify({'error': '任务不存在'})
            response.headers['Access-Control-Allow-Origin'] = '*'
            return response, 404
        
        # 获取客户端IP地址
        client_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
        if client_ip and ',' in client_ip:
            client_ip = client_ip.split(',')[0].strip()
        
        # 处理POST请求 - 回收数据
        form_data = {}
        import json
        
        # 检查Content-Type并选择合适的数据获取方式
        if request.is_json:
            # 如果是JSON请求，尝试获取JSON数据
            try:
                form_data = request.get_json() or {}
            except Exception as e:
                logger.error(f"解析JSON数据失败: {str(e)}")
                form_data = {}
        else:
            # 如果不是JSON请求，获取表单数据
            form_data = request.form.to_dict()
        
        # 如果表单数据仍然为空，尝试从请求体获取原始数据
        if not form_data:
            try:
                form_data = request.get_data(as_text=True)
            except Exception as e:
                logger.error(f"获取请求体数据失败: {str(e)}")
                form_data = {}

        # ===== 幂等去重 =====
        # 网络卡顿、客户端超时重试、用户连点，都可能让同一条数据到达多次。
        # 落库前先判定：客户端给了唯一 id 就按 id 去重（永久）；
        # 没给 id 则用「内容指纹 + 时间窗」兜底（默认 30 秒，见 config.DEDUP_WINDOW_SECONDS）。
        client_submission_id = _client_submission_id(form_data)
        if isinstance(form_data, dict):
            form_data.pop('_client_id', None)
            form_data.pop('client_submission_id', None)

        if client_submission_id:
            _key_src = f'{task.task_id}|{client_submission_id}'
            dedup_key = 'c:' + hashlib.sha256(_key_src.encode('utf-8')).hexdigest()[:48]
        else:
            dedup_key = 'f:' + _content_fingerprint(task.task_id, form_data, client_ip)

        existing = db.query(Submission).filter_by(task_id=task.id, dedup_key=dedup_key).order_by(Submission.id.asc()).first()
        dedup_window = int(getattr(cfg, 'DEDUP_WINDOW_SECONDS', 30) or 0)
        is_duplicate = False
        if existing is not None:
            if client_submission_id:
                is_duplicate = True   # 客户端幂等键唯一，重复即同一次提交
            elif dedup_window > 0:
                try:
                    is_duplicate = (datetime.now() - existing.submitted_at).total_seconds() <= dedup_window
                except TypeError:
                    is_duplicate = True

        if is_duplicate:
            logger.info(f'忽略重复提交: task={task.task_id} submission_id={existing.id}')
            dup_resp = jsonify({
                'message': '提交成功',
                'status': 'success',
                'duplicate': True,
                '_submission_id': existing.id
            })
            dup_resp.headers['Access-Control-Allow-Origin'] = '*'
            return dup_resp, 200

        # 处理文件上传
        import uuid
        uploaded_files = []
        file_upload_rejected = False
        file_size_rejected = False
        file_type_rejected = False
        if request.files:
            if cfg.API_FILE_UPLOAD_ENABLED:
                max_size_bytes = cfg.DEFAULT_MAX_FILE_SIZE * 1024 * 1024
                allowed = cfg.DEFAULT_ALLOWED_EXTENSIONS
                allowed_exts = [e.strip().lower() for e in allowed.split(',') if e.strip()]
                
                upload_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER, task_id)
                os.makedirs(upload_dir, exist_ok=True)
                for file_key in request.files:
                    file = request.files[file_key]
                    if file and file.filename:
                        ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
                        if allowed_exts and ext and ext not in allowed_exts:
                            file_type_rejected = True
                            continue
                        file.seek(0, 2)
                        file_size = file.tell()
                        file.seek(0)
                        if file_size > max_size_bytes:
                            file_size_rejected = True
                            continue
                        random_name = uuid.uuid4().hex[:10] + (f'.{ext}' if ext else '')
                        file_path = os.path.join(upload_dir, random_name)
                        file.save(file_path)
                        relative_path = f'/{cfg.API_UPLOAD_FOLDER}/{task_id}/{random_name}'
                        uploaded_files.append(relative_path)
                
                if uploaded_files:
                    if isinstance(form_data, dict):
                        form_data['attachment'] = uploaded_files[0] if len(uploaded_files) == 1 else uploaded_files
                    elif isinstance(form_data, str):
                        try:
                            parsed = json.loads(form_data)
                            if isinstance(parsed, dict):
                                parsed['attachment'] = uploaded_files[0] if len(uploaded_files) == 1 else uploaded_files
                                form_data = parsed
                            else:
                                form_data = {'data': form_data, 'attachment': uploaded_files[0] if len(uploaded_files) == 1 else uploaded_files}
                        except:
                            form_data = {'data': form_data, 'attachment': uploaded_files[0] if len(uploaded_files) == 1 else uploaded_files}
            else:
                for file_key in request.files:
                    file = request.files[file_key]
                    if file and file.filename:
                        file_upload_rejected = True
                        break
        
        # 自动添加IP地址到数据包
        if isinstance(form_data, dict):
            form_data['_ip'] = client_ip
        elif isinstance(form_data, str):
            try:
                parsed = json.loads(form_data)
                if isinstance(parsed, dict):
                    parsed['_ip'] = client_ip
                    form_data = parsed
                else:
                    form_data = {'data': form_data, '_ip': client_ip}
            except:
                form_data = {'data': form_data, '_ip': client_ip}
        
        submission = Submission(task_id=task.id, data=json.dumps(form_data, ensure_ascii=False) if isinstance(form_data, dict) else str(form_data), dedup_key=dedup_key)
        db.add(submission)
        db.commit()
        db.refresh(submission)

        # 通过 WebSocket 向该任务的实时订阅页面推送新提交
        try:
            broadcast_payload = dict(form_data) if isinstance(form_data, dict) else {'data': form_data}
            broadcast_payload['_submitted_at'] = submission.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
            broadcast_payload['_submission_id'] = submission.id
            broadcast_submission(task.task_id, broadcast_payload)
        except Exception as e:
            logger.error(f'WebSocket 广播失败: {str(e)}')
        
        response_data = {'message': '提交成功', 'status': 'success'}
        if uploaded_files:
            response_data['attachment'] = uploaded_files[0] if len(uploaded_files) == 1 else uploaded_files
        warnings = []
        if file_upload_rejected:
            warnings.append(_('文件上传功能已关闭，文件未保存'))
        if file_size_rejected:
            warnings.append(_('部分文件超过大小限制，未保存'))
        if file_type_rejected:
            warnings.append(_('部分文件类型不支持，未保存'))
        if warnings:
            response_data['warning'] = '; '.join(warnings)
        response = jsonify(response_data)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response, 200
    finally:
        db.close()

@app.route('/export/<int:task_id>')
@login_required
def export_data(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        submission = db.query(Submission).filter_by(task_id=task.id).all()

        if not submission:
            flash('没有可导出的数据', 'info')
            return redirect(url_for('task_detail', task_id=task_id))

        # 尝试解析提交数据并转换为DataFrame
        data_list = []
        for sub in submission:
            try:
                data = json.loads(sub.data)
                data['submitted_at'] = sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
                data_list.append(data)
            except:
                # 如果解析失败，添加原始数据
                data_list.append({
                    'submitted_at': sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S'),
                    'raw_data': sub.data
                })
        
        # 用标准库 csv 导出，避免为一次导出引入 pandas + numpy（镜像体积大头）
        # 收集所有字段名（按首次出现顺序），行为对齐 pandas.DataFrame 的列对齐
        fieldnames = []
        for row in data_list:
            for key in row:
                if key not in fieldnames:
                    fieldnames.append(key)

        text_buf = io.StringIO()
        writer = csv.DictWriter(text_buf, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(data_list)

        # utf-8-sig 带 BOM，Excel 打开中文不乱码
        output = io.BytesIO(text_buf.getvalue().encode('utf-8-sig'))
        output.seek(0)
        
        # 发送文件（兼容不同版本的Flask）
        filename = f"{task.title}_数据导出_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        try:
            # 尝试使用新版本Flask的参数
            return send_file(output, download_name=filename, as_attachment=True, mimetype='text/csv; charset=utf-8')
        except TypeError:
            # 如果新参数不被支持，回退到旧版本的参数
            return send_file(output, attachment_filename=filename, as_attachment=True, mimetype='text/csv; charset=utf-8')
    except Exception as e:
        flash(f'导出数据时出错: {str(e)}', 'danger')
        return redirect(url_for('task_detail', task_id=task_id))
    finally:
        db.close()

@app.route('/export_json/<int:task_id>')
@login_required
def export_json(task_id):
    """
    导出任务提交数据为JSON格式
    """
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        submission = db.query(Submission).filter_by(task_id=task.id).all()

        if not submission:
            flash('没有可导出的数据', 'info')
            return redirect(url_for('task_detail', task_id=task_id))

        # 构建JSON数据
        data_list = []
        for sub in submission:
            try:
                data = json.loads(sub.data)
                data['_submitted_at'] = sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
                data['_submission_id'] = sub.id
                data_list.append(data)
            except:
                # 如果解析失败，添加原始数据
                data_list.append({
                    '_submitted_at': sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S'),
                    '_submission_id': sub.id,
                    '_raw_data': sub.data
                })
        
        # 创建JSON输出
        output = io.BytesIO()
        json_data = {
            'task_title': task.title,
            'task_id': task.id,
            'export_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'total_records': len(data_list),
            'data': data_list
        }
        output.write(json.dumps(json_data, ensure_ascii=False, indent=2).encode('utf-8'))
        output.seek(0)
        
        # 发送文件（兼容不同版本的Flask）
        filename = f"{task.title}_数据导出_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        try:
            # 尝试使用新版本Flask的参数
            return send_file(output, download_name=filename, as_attachment=True, mimetype='application/json; charset=utf-8')
        except TypeError:
            # 如果新参数不被支持，回退到旧版本的参数
            return send_file(output, attachment_filename=filename, as_attachment=True, mimetype='application/json; charset=utf-8')
    except Exception as e:
        flash(f'导出数据时出错: {str(e)}', 'danger')
        return redirect(url_for('task_detail', task_id=task_id))
    finally:
        db.close()

@app.route('/export_task/<int:task_id>')
@login_required
def export_task(task_id):
    import zipfile
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        include_submissions = request.args.get('include_submissions') == '1'
        include_api_uploads = request.args.get('include_api_uploads') == '1'

        safe_title = re.sub(r'[^a-zA-Z0-9_\u4e00-\u9fa5]', '_', task.title)
        zip_filename = f'{safe_title}_task_export.zip'

        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as zf:
            html_files_meta = []
            attachments = db.query(Attachment).filter_by(task_id=task.id).all()
            for idx, att in enumerate(attachments):
                abs_path = os.path.join(app.root_path, att.file_path)
                if os.path.exists(abs_path):
                    ext = att.file_name.rsplit('.', 1)[-1] if '.' in att.file_name else 'html'
                    archive_name = f'html_files/{idx + 1}_{att.file_name}'
                    zf.write(abs_path, archive_name)
                    html_files_meta.append({
                        'archive_name': archive_name,
                        'original_name': att.file_name
                    })

            task_data = {
                'api_id': task.task_id,
                'title': task.title,
                'description': task.description or '',
                'html_files': html_files_meta
            }

            if include_submissions:
                submissions = db.query(Submission).filter_by(task_id=task.id).all()
                sub_list = []
                for sub in submissions:
                    sub_list.append({
                        'data': sub.data,
                        'submitted_at': sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
                    })
                task_data['submissions'] = sub_list

            if include_api_uploads:
                upload_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER, task.task_id)
                api_files = []
                if os.path.exists(upload_dir):
                    for fname in os.listdir(upload_dir):
                        fpath = os.path.join(upload_dir, fname)
                        if os.path.isfile(fpath):
                            arc_name = f'api_uploads/{fname}'
                            zf.write(fpath, arc_name)
                            api_files.append({'archive_name': arc_name, 'original_name': fname})
                task_data['api_uploads'] = api_files

            zf.writestr('quickform-task-migration.json', json.dumps(task_data, ensure_ascii=False, indent=2))

        output.seek(0)
        return send_file(output, as_attachment=True, download_name=zip_filename, mimetype='application/zip')
    except Exception as e:
        flash(f'导出任务时出错: {str(e)}', 'danger')
        return redirect(url_for('task_detail', task_id=task_id))
    finally:
        db.close()

@app.route('/api/qf/test_connection', methods=['POST'])
@login_required
def test_qf_connection():
    data = request.get_json()
    username = data.get('username', '').strip()
    password = data.get('password', '').strip() or None
    auth_code = data.get('auth_code', '').strip() or None
    online_base = data.get('online_base', '').strip() or 'https://quickform.cn'

    if not username:
        return jsonify({'success': False, 'message': '请输入用户名'})
    if not password and not auth_code:
        return jsonify({'success': False, 'message': '请输入密码或授权码'})

    success, result, message = qflink_verify(
        username=username,
        password=password,
        auth_code=auth_code,
        online_base=online_base
    )
    if not success:
        return jsonify({'success': False, 'message': message})

    # verify 成功后，用 cli_endpoints 里的 list 拉取任务列表
    qflink_info = result.get('qflink', {})
    cli_endpoints = qflink_info.get('cli_endpoints', {})
    list_endpoint = cli_endpoints.get('list')
    if not list_endpoint:
        return jsonify({'success': False, 'message': '服务器未返回任务列表接口'})

    try:
        list_url = f"{online_base.rstrip('/')}{list_endpoint}"
        payload = {'username': username}
        if auth_code:
            payload['auth_code'] = auth_code
        else:
            payload['password'] = password
        list_resp = requests.post(list_url, json=payload, timeout=15)
        list_result = list_resp.json()
        if list_result.get('success'):
            return jsonify({
                'success': True,
                'message': '连接成功',
                'tasks': list_result.get('tasks', []),
                'user': result.get('user')
            })
        else:
            return jsonify({'success': False, 'message': list_result.get('message', '获取任务列表失败')})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取任务列表失败: {str(e)}'})

@app.route('/api/qf/import_data', methods=['POST'])
@login_required
def import_qf_data():
    data = request.get_json()
    task_id = data.get('task_id')
    apiid = data.get('apiid')

    if not task_id or not apiid:
        return jsonify({'success': False, 'message': '缺少参数'})

    db = SessionLocal()
    try:
        task = db.query(Task).get(int(task_id))
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'})

        try:
            response = requests.get(
                f'https://quickform.cn/api/{apiid}/all',
                timeout=30,
                headers={'User-Agent': 'Mozilla/5.0 (compatible; QuickForm/3.0)'}
            )

            if response.status_code != 200:
                return jsonify({'success': False, 'message': f'获取数据失败: HTTP {response.status_code}'})

            result = response.json()
            submissions = result.get('submissions', [])

            if not submissions:
                return jsonify({'success': False, 'message': '该任务暂无数据'})

            imported_count = 0
            for sub in submissions:
                if isinstance(sub, dict):
                    submission_data = json.dumps(sub, ensure_ascii=False)
                else:
                    submission_data = str(sub)

                new_submission = Submission(
                    task_id=task.id,
                    data=str(submission_data)
                )
                db.add(new_submission)
                imported_count += 1

            db.commit()
            return jsonify({'success': True, 'message': f'成功导入 {imported_count} 条数据', 'count': imported_count})
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({'success': False, 'message': f'获取数据失败: {str(e)}'})
    finally:
        db.close()

@app.route('/api/qf/list', methods=['GET'])
@login_required
def get_qf_task_list():
    db = SessionLocal()
    try:
        qf_config = db.query(QFConfig).first()
        if not qf_config or not qf_config.username:
            return jsonify({'success': False, 'message': '请先在设置中配置QFLink'})
        if not qf_config.password and not qf_config.auth_code:
            return jsonify({'success': False, 'message': '请配置QFLink密码或授权码'})

        success, verify_result, msg = qflink_verify(
            username=qf_config.username,
            password=qf_config.password or None,
            auth_code=qf_config.auth_code or None,
            online_base=qf_config.online_base or 'https://quickform.cn'
        )
        if not success:
            return jsonify({'success': False, 'message': msg})

        qflink_info = verify_result.get('qflink', {})
        cli_endpoints = qflink_info.get('cli_endpoints', {})
        list_endpoint = cli_endpoints.get('list')
        if not list_endpoint:
            return jsonify({'success': False, 'message': '服务器未返回任务列表接口'})

        try:
            online_base = (qf_config.online_base or 'https://quickform.cn').rstrip('/')
            list_url = f"{online_base}{list_endpoint}"
            payload = {'username': qf_config.username}
            if qf_config.auth_code:
                payload['auth_code'] = qf_config.auth_code
            else:
                payload['password'] = qf_config.password
            response = requests.post(list_url, json=payload, timeout=15)
            result = response.json()
            if result.get('success'):
                return jsonify({'success': True, 'tasks': result.get('tasks', [])})
            else:
                return jsonify({'success': False, 'message': result.get('message', '认证失败')})
        except Exception as e:
            return jsonify({'success': False, 'message': f'连接失败: {str(e)}'})
    finally:
        db.close()

@app.route('/api/system/init', methods=['POST'])
@login_required
def system_init():
    import os

    # 破坏性操作：必须显式确认，且执行前先自动备份（该接口会删除第 5 个任务之后的全部数据，
    # 并把管理员密码重置为默认值，此前没有任何二次确认，误触即丢数据）。
    confirm = (request.form.get('confirm') or '').strip()
    if not confirm:
        payload = request.get_json(silent=True) or {}
        confirm = str(payload.get('confirm') or '').strip()
    if confirm != 'RESET':
        return jsonify({
            'success': False,
            'code': 'confirm_required',
            'message': '该操作会删除第 5 个任务之后的全部数据，并把管理员密码重置为默认口令。'
                       ' 确认执行请传 confirm=RESET。'
        }), 400

    try:
        backup_info = _create_backup_zip()
        logger.warning(f'系统初始化前已自动备份：{backup_info["path"]}')
    except Exception as e:
        logger.error(f'系统初始化前备份失败，已中止：{e}')
        return jsonify({'success': False, 'message': f'初始化前备份失败，已中止：{e}'}), 500

    db = SessionLocal()
    try:
        try:
            ai_config = db.query(AIConfig).first()
            if ai_config:
                db.query(AIModelConfig).filter(
                    AIModelConfig.ai_config_id == ai_config.id,
                    AIModelConfig.model_name != 'ollama'
                ).delete(synchronize_session=False)
                ollama_cfg = db.query(AIModelConfig).filter(
                    AIModelConfig.ai_config_id == ai_config.id,
                    AIModelConfig.model_name == 'ollama'
                ).first()
                if ollama_cfg:
                    ollama_cfg.api_key = ''
                if not ollama_cfg:
                    ollama_cfg = AIModelConfig(
                        ai_config_id=ai_config.id,
                        model_name='ollama',
                        api_key='',
                        api_url='http://localhost:11434',
                        extra_settings='llama3'
                    )
                    db.add(ollama_cfg)
            
            qf_configs = db.query(QFConfig).all()
            for qf in qf_configs:
                db.delete(qf)

            user = db.query(User).filter_by(id=current_user.id).first()
            if user:
                user.username = cfg.ADMIN_USER
                user.password = generate_password_hash('quickform')

            all_tasks = db.query(Task).order_by(Task.id).all()
            tasks_to_delete = all_tasks[4:] if len(all_tasks) > 4 else []
            keep_task_ids = {t.task_id for t in all_tasks[:4]}
            
            for task in tasks_to_delete:
                attachments = db.query(Attachment).filter_by(task_id=task.id).all()
                for att in attachments:
                    file_path = os.path.join(app.root_path, att.file_path)
                    if os.path.exists(file_path):
                        os.remove(file_path)
                    db.delete(att)
                
                # 删除 API uploads 目录中对应任务的文件夹
                upload_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER, task.task_id)
                if os.path.exists(upload_dir):
                    import shutil
                    shutil.rmtree(upload_dir)
                
                # 删除报告文件
                report_dir = os.path.join(app.root_path, 'static', 'reports')
                report_path = os.path.join(report_dir, f"report_{task.id}.html")
                if os.path.exists(report_path):
                    os.remove(report_path)
                
                db.delete(task)
            
            # 彻底清理 uploads 目录：只保留前4个任务的文件夹
            uploads_base_dir = os.path.join(app.root_path, cfg.API_UPLOAD_FOLDER)
            if os.path.exists(uploads_base_dir):
                for folder_name in os.listdir(uploads_base_dir):
                    folder_path = os.path.join(uploads_base_dir, folder_name)
                    if os.path.isdir(folder_path) and folder_name not in keep_task_ids:
                        shutil.rmtree(folder_path)
            
            # 彻底清理 assets 目录：只保留前4个任务的附件文件
            keep_file_names = set()
            for t in all_tasks[:4]:
                for att in t.attachments:
                    keep_file_names.add(os.path.basename(att.file_path))
            assets_dir = os.path.join(app.root_path, cfg.UPLOAD_FOLDER)
            if os.path.exists(assets_dir):
                for fname in os.listdir(assets_dir):
                    fpath = os.path.join(assets_dir, fname)
                    if os.path.isfile(fpath) and fname not in keep_file_names:
                        os.remove(fpath)
            
            # 容器部署：密钥由环境变量管理，不回写 .env（镜像层可保持只读 / 无 .env 文件）
            if cfg.IN_CONTAINER:
                app.config['SECRET_KEY'] = cfg.SECRET_KEY
                secret_message = 'SECRET_KEY 由环境变量管理（容器模式）'
            else:
                import secrets
                new_secret_key = secrets.token_hex(32)

                env_path = os.path.join(app.root_path, '.env')
                if os.path.exists(env_path):
                    with open(env_path, 'r', encoding='utf-8') as f:
                        env_content = f.read()
                    env_content = re.sub(
                        r'SECRET_KEY\s*=\s*[^\n]*',
                        f'SECRET_KEY={new_secret_key}',
                        env_content
                    )
                else:
                    env_content = f'SECRET_KEY={new_secret_key}\n'

                with open(env_path, 'w', encoding='utf-8') as f:
                    f.write(env_content)

                app.config['SECRET_KEY'] = new_secret_key
                secret_message = 'SECRET_KEY 已更新'

            db.commit()
            return jsonify({'success': True, 'message': f'系统初始化成功，{secret_message}'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': f'初始化失败: {str(e)}'})
    finally:
        db.close()

def _prune_backups(backup_dir):
    """只保留最近 N 份备份，避免每点一次备份就把磁盘占用翻一倍"""
    keep = int(os.getenv('BACKUP_KEEP', '10') or 10)
    try:
        files = [os.path.join(backup_dir, fn) for fn in os.listdir(backup_dir)
                 if fn.startswith('quickform_backup_') and fn.endswith('.zip')]
        files.sort(key=os.path.getmtime, reverse=True)
        for old in files[max(keep, 1):]:
            try:
                os.remove(old)
                logger.info(f'清理旧备份：{os.path.basename(old)}')
            except OSError as e:
                logger.warning(f'清理旧备份失败 {old}: {e}')
    except OSError as e:
        logger.warning(f'清理旧备份失败: {e}')


def _create_backup_zip():
    """把数据库与全部附件打包到 backups/，返回 {filename, path, size}。

    供 /api/backup 与「系统初始化」等破坏性操作共用：删除数据前先落一份可回滚的备份。
    """
    import zipfile, sqlite3

    backup_dir = os.path.join(app.root_path, 'backups')
    os.makedirs(backup_dir, exist_ok=True)

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    zip_filename = f'quickform_backup_{timestamp}.zip'
    zip_path = os.path.join(backup_dir, zip_filename)
    db_path = os.path.join(app.root_path, 'data', 'quickform.db')

    # 先把 WAL 合并进主库，避免备份里只有 .db 而缺失 -wal
    try:
        conn = sqlite3.connect(db_path)
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        conn.commit()
        conn.close()
    except Exception:
        pass

    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        if os.path.exists(db_path):
            zf.write(db_path, 'data/quickform.db')
        for dir_label, rel_dir in [('static/assets', cfg.UPLOAD_FOLDER),
                                   ('static/uploads', cfg.API_UPLOAD_FOLDER),
                                   ('static/reports', os.path.join('static', 'reports'))]:
            full_dir = os.path.join(app.root_path, rel_dir)
            if not os.path.exists(full_dir):
                continue
            for root, _dirs, files in os.walk(full_dir):
                for file in files:
                    full = os.path.join(root, file)
                    zf.write(full, os.path.join(dir_label, os.path.relpath(full, full_dir)))

    _prune_backups(backup_dir)
    return {'filename': zip_filename, 'path': f'backups/{zip_filename}', 'size': os.path.getsize(zip_path)}


@app.route('/api/backup')
@login_required
def backup_data():
    info = _create_backup_zip()
    file_size = info['size']
    size_str = f'{file_size / 1024:.1f} KB' if file_size < 1024 * 1024 else f'{file_size / (1024 * 1024):.1f} MB'
    return jsonify({
        'success': True,
        'filename': info['filename'],
        'path': info['path'],
        'size': size_str
    })

@app.route('/api/backup/download/<filename>')
@login_required
def download_backup(filename):
    backup_dir = os.path.join(app.root_path, 'backups')
    safe_name = os.path.basename(filename)
    file_path = os.path.join(backup_dir, safe_name)
    if not os.path.exists(file_path):
        return jsonify({'success': False, 'message': '文件不存在'}), 404
    return send_file(file_path, as_attachment=True, download_name=safe_name, mimetype='application/zip')

@app.route('/api/backup/restore', methods=['POST'])
@login_required
def restore_backup():
    """从备份 ZIP 导入数据：库表按任务合并，附件整目录替换"""
    import zipfile
    import shutil
    import sqlite3
    import tempfile
    from datetime import datetime

    if 'file' not in request.files:
        return jsonify({'success': False, 'message': '未上传文件'}), 400

    uploaded = request.files['file']
    if not uploaded or not uploaded.filename.lower().endswith('.zip'):
        return jsonify({'success': False, 'message': '请上传 .zip 文件'}), 400

    tmp_path = None
    db_tmp_path = None

    try:
        tmp_path = os.path.join(tempfile.gettempdir(), f'qf_restore_{os.getpid()}_{int(time.time()*1000)}.zip')
        uploaded.save(tmp_path)

        # 1) 校验 ZIP
        with zipfile.ZipFile(tmp_path, 'r') as zf:
            names = zf.namelist()
            has_db = any(n.rstrip('/') == 'data/quickform.db' for n in names)
            if not has_db:
                return jsonify({'success': False, 'message': 'ZIP 格式不正确：缺少 data/quickform.db'}), 400

            for n in names:
                if n.startswith('/') or '..' in n.split('/'):
                    return jsonify({'success': False, 'message': f'ZIP 包含非法路径: {n}'}), 400

            # 提取数据库到临时文件
            db_tmp_path = os.path.join(tempfile.gettempdir(), f'qf_restore_db_{os.getpid()}_{int(time.time()*1000)}.db')
            with zf.open('data/quickform.db') as src, open(db_tmp_path, 'wb') as dst:
                shutil.copyfileobj(src, dst)

        # 2) 从备份数据库读取任务、提交、附件
        backup_conn = sqlite3.connect(db_tmp_path)
        # 确保 WAL 模式的数据已合并到主文件，并关闭 WAL，避免读取到不完整的数据
        try:
            backup_conn.execute('PRAGMA journal_mode=DELETE')
            backup_conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            backup_conn.commit()
        except Exception:
            pass
        backup_conn.row_factory = sqlite3.Row
        backup_cur = backup_conn.cursor()

        backup_tasks = []
        backup_task_ids = []
        for row in backup_cur.execute('SELECT * FROM task'):
            task = dict(row)
            backup_tasks.append(task)
            backup_task_ids.append(task.get('id'))

        backup_submissions = []
        if backup_cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='submission'").fetchone():
            for row in backup_cur.execute('SELECT * FROM submission'):
                backup_submissions.append(dict(row))

        backup_attachments = []
        if backup_cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='attachment'").fetchone():
            for row in backup_cur.execute('SELECT * FROM attachment'):
                backup_attachments.append(dict(row))

        backup_conn.close()

        # 3) 合并到当前数据库（保留当前用户和配置）
        db = SessionLocal()
        try:
            tasks_created = 0
            tasks_updated = 0
            submissions_imported = 0
            attachments_imported = 0
            old_to_new_task_id = {}

            for backup_task in backup_tasks:
                old_id = backup_task.get('id')
                task_id_public = backup_task.get('task_id')

                existing = db.query(Task).filter_by(task_id=task_id_public).first()
                if existing:
                    existing.title = backup_task.get('title', existing.title)
                    existing.description = backup_task.get('description', existing.description)
                    existing.analysis_report = backup_task.get('analysis_report', existing.analysis_report)
                    existing.report_file_path = backup_task.get('report_file_path', existing.report_file_path)
                    if backup_task.get('report_generated_at'):
                        try:
                            existing.report_generated_at = datetime.fromisoformat(backup_task['report_generated_at'])
                        except Exception:
                            pass
                    if backup_task.get('created_at'):
                        try:
                            existing.created_at = datetime.fromisoformat(backup_task['created_at'])
                        except Exception:
                            pass
                    current_task = existing
                    tasks_updated += 1
                else:
                    new_task = Task(
                        title=backup_task.get('title', ''),
                        description=backup_task.get('description', ''),
                        task_id=task_id_public,
                        analysis_report=backup_task.get('analysis_report'),
                        report_file_path=backup_task.get('report_file_path'),
                    )
                    if backup_task.get('report_generated_at'):
                        try:
                            new_task.report_generated_at = datetime.fromisoformat(backup_task['report_generated_at'])
                        except Exception:
                            pass
                    if backup_task.get('created_at'):
                        try:
                            new_task.created_at = datetime.fromisoformat(backup_task['created_at'])
                        except Exception:
                            pass
                    db.add(new_task)
                    db.flush()
                    current_task = new_task
                    tasks_created += 1

                old_to_new_task_id[old_id] = current_task.id

                # 删除该任务现有的提交和附件记录
                db.query(Submission).filter_by(task_id=current_task.id).delete()
                db.query(Attachment).filter_by(task_id=current_task.id).delete()

            # 导入提交
            for sub in backup_submissions:
                old_task_id = sub.get('task_id')
                if old_task_id not in old_to_new_task_id:
                    continue
                new_sub = Submission(
                    task_id=old_to_new_task_id[old_task_id],
                    data=sub.get('data', '{}'),
                )
                if sub.get('submitted_at'):
                    try:
                        new_sub.submitted_at = datetime.fromisoformat(sub['submitted_at'])
                    except Exception:
                        pass
                db.add(new_sub)
                submissions_imported += 1

            # 导入附件记录
            for att in backup_attachments:
                old_task_id = att.get('task_id')
                if old_task_id not in old_to_new_task_id:
                    continue
                new_att = Attachment(
                    task_id=old_to_new_task_id[old_task_id],
                    file_name=att.get('file_name', ''),
                    file_path=att.get('file_path', ''),
                )
                if att.get('created_at'):
                    try:
                        new_att.created_at = datetime.fromisoformat(att['created_at'])
                    except Exception:
                        pass
                db.add(new_att)
                attachments_imported += 1

            db.commit()
        finally:
            db.close()

        # 4) 替换附件目录（uploads/assets/reports）
        extracted_files = []
        static_categories = {
            'static/uploads/': os.path.join(app.root_path, 'static', 'uploads'),
            'static/assets/': os.path.join(app.root_path, 'static', 'assets'),
            'static/reports/': os.path.join(app.root_path, 'static', 'reports'),
        }

        with zipfile.ZipFile(tmp_path, 'r') as zf:
            names = zf.namelist()

            for prefix, dir_path in static_categories.items():
                files_in_category = [n for n in names if n.startswith(prefix) and not n.endswith('/') and os.path.basename(n) != '.DS_Store']
                if not files_in_category:
                    continue
                # 整目录替换
                if os.path.exists(dir_path):
                    shutil.rmtree(dir_path)
                os.makedirs(dir_path, exist_ok=True)

                for n in files_in_category:
                    target = os.path.join(app.root_path, n)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with zf.open(n) as src, open(target, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
                    extracted_files.append(n)

        # 5) 统计
        assets_count = sum(1 for n in extracted_files if n.startswith('static/assets/'))
        uploads_count = sum(1 for n in extracted_files if n.startswith('static/uploads/'))
        reports_count = sum(1 for n in extracted_files if n.startswith('static/reports/'))

        return jsonify({
            'success': True,
            'message': f'数据导入成功！新增 {tasks_created} 个任务，更新 {tasks_updated} 个任务，导入 {submissions_imported} 条提交、{attachments_imported} 个附件记录，{len(extracted_files)} 个文件已替换。',
            'stats': {
                'tasks_created': tasks_created,
                'tasks_updated': tasks_updated,
                'submissions_imported': submissions_imported,
                'attachments_imported': attachments_imported,
                'assets': assets_count,
                'uploads': uploads_count,
                'reports': reports_count,
                'total': len(extracted_files)
            }
        })

    except zipfile.BadZipFile:
        return jsonify({'success': False, 'message': '文件损坏或不是有效的 ZIP 压缩包'}), 400
    except Exception as e:
        logger.exception('数据导入失败')
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        if db_tmp_path and os.path.exists(db_tmp_path):
            try:
                os.remove(db_tmp_path)
            except Exception:
                pass


@app.route('/cli/version')
def cli_version():
    """qf --version 调用的版本信息"""
    return jsonify({
        'success': True,
        'version': '1.0.0',
        'app': 'QuickForm',
        'platform': 'local'
    })


# =================== QuickForm CLI 接口 ===================


@app.route('/cli/getuser', methods=['POST'])
def cli_getuser():
    """CLI 获取当前用户信息（username/password 或 username/auth_code）"""
    blocked = _cli_auth_response()
    if blocked:
        return blocked

    username, password, auth_code = _get_cli_credentials()
    user, error, status = _authenticate_cli(username, password, auth_code)
    if not user:
        return jsonify({'success': False, 'message': error}), status

    return jsonify({
        'success': True,
        'user': {
            'id': user.id,
            'username': user.username,
            'email': user.email or '',
            'created_at': user.created_at.strftime('%Y-%m-%d %H:%M:%S') if user.created_at else ''
        }
    })


@app.route('/cli/add', methods=['POST'])
def cli_add():
    """CLI 增加数据任务"""
    blocked = _cli_auth_response()
    if blocked:
        return blocked

    username, password, auth_code = _get_cli_credentials()
    user, error, status = _authenticate_cli(username, password, auth_code)
    if not user:
        return jsonify({'success': False, 'message': error}), status

    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict()

    task_name = data.get('task_name', '').strip() or data.get('title', '').strip()
    task_intro = data.get('task_intro', '').strip() or data.get('description', '').strip()

    if not task_name:
        return jsonify({'success': False, 'message': '缺少 task_name'}), 400

    db = SessionLocal()
    try:
        task = Task(title=task_name, description=task_intro)
        db.add(task)
        db.commit()
        return jsonify({'success': True, 'apiid': task.task_id})
    finally:
        db.close()


@app.route('/cli/list', methods=['POST'])
def cli_list():
    """CLI 查看任务列表"""
    blocked = _cli_auth_response()
    if blocked:
        return blocked

    username, password, auth_code = _get_cli_credentials()
    user, error, status = _authenticate_cli(username, password, auth_code)
    if not user:
        return jsonify({'success': False, 'message': error}), status

    db = SessionLocal()
    try:
        tasks = db.query(Task).order_by(Task.created_at.desc()).all()
        return jsonify({
            'success': True,
            'tasks': [{'apiid': t.task_id, 'name': t.title} for t in tasks]
        })
    finally:
        db.close()


@app.route('/cli/show', methods=['POST'])
def cli_show():
    """CLI 查看单个任务详情"""
    blocked = _cli_auth_response()
    if blocked:
        return blocked

    username, password, auth_code = _get_cli_credentials()
    user, error, status = _authenticate_cli(username, password, auth_code)
    if not user:
        return jsonify({'success': False, 'message': error}), status

    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict()

    apiid = data.get('apiid', '').strip()
    include_data = str(data.get('include_data', '')).lower() in ('true', '1', 'yes')

    if not apiid:
        return jsonify({'success': False, 'message': '缺少 apiid'}), 400

    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=apiid).first()
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'}), 404

        result = {
            'success': True,
            'apiid': task.task_id,
            'name': task.title,
            'intro': task.description or '',
            'tutorial': '',
            'share_url': '',
            'attachments': []
        }

        base_url = request.host_url.rstrip('/')
        for att in task.attachments:
            url = f"{base_url}/{att.file_path}" if att.file_path else ''
            result['attachments'].append({'name': att.file_name, 'url': url})

        if include_data:
            submissions = db.query(Submission).filter_by(task_id=task.id).order_by(Submission.submitted_at.desc()).all()
            sub_list = []
            for sub in submissions:
                try:
                    sub_data = json.loads(sub.data)
                except Exception:
                    sub_data = {'raw_data': sub.data}
                sub_data['submitted_at'] = sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S') if sub.submitted_at else ''
                sub_list.append(sub_data)
            result['submissions'] = sub_list
            result['total_submissions'] = len(sub_list)

        return jsonify(result)
    finally:
        db.close()


@app.route('/cli/export_task', methods=['POST'])
def cli_export_task():
    """CLI 导出任务迁移 ZIP"""
    import zipfile

    blocked = _cli_auth_response()
    if blocked:
        return blocked

    username, password, auth_code = _get_cli_credentials()
    user, error, status = _authenticate_cli(username, password, auth_code)
    if not user:
        return jsonify({'success': False, 'message': error}), status

    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict()

    apiid = data.get('apiid', '').strip() or data.get('task_id', '').strip() or data.get('id', '').strip()
    include_data = str(data.get('include_data', '')).lower() in ('true', '1', 'yes')

    if not apiid:
        return jsonify({'success': False, 'message': '缺少 apiid'}), 400

    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=apiid).first()
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'}), 404

        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as zf:
            html_files_meta = []
            attachments = db.query(Attachment).filter_by(task_id=task.id).all()
            for idx, att in enumerate(attachments):
                abs_path = os.path.join(app.root_path, att.file_path)
                if os.path.exists(abs_path):
                    archive_name = f'html_files/{idx + 1}_{att.file_name}'
                    zf.write(abs_path, archive_name)
                    html_files_meta.append({
                        'archive_name': archive_name,
                        'original_name': att.file_name
                    })

            task_data = {
                'api_id': task.task_id,
                'title': task.title,
                'description': task.description or '',
                'html_files': html_files_meta
            }

            if include_data:
                submissions = db.query(Submission).filter_by(task_id=task.id).all()
                sub_list = []
                for sub in submissions:
                    try:
                        data_json = json.loads(sub.data)
                    except Exception:
                        data_json = {'raw_data': sub.data}
                    data_json['submitted_at'] = sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S') if sub.submitted_at else ''
                    sub_list.append(data_json)
                task_data['submissions'] = sub_list

            zf.writestr('quickform-task-migration.json', json.dumps(task_data, ensure_ascii=False, indent=2))

        output.seek(0)
        # 使用 ASCII-only 文件名，避免 latin-1 编码问题
        safe_name = re.sub(r'[^a-zA-Z0-9_]', '_', task.title)
        zip_filename = f'{safe_name}_task_export.zip'

        # 确保 output 中的数据已稳定，避免 BytesIO 被提前回收
        zip_bytes = output.getvalue()
        response = make_response(zip_bytes)
        response.headers['Content-Type'] = 'application/zip'
        response.headers['Content-Disposition'] = f'attachment; filename={zip_filename}'
        response.headers['Content-Length'] = str(len(zip_bytes))
        # 自定义 header 中不得包含非 ASCII，X-QuickForm-Task-Apiid 已经是 ASCII
        response.headers['X-QuickForm-Export-Include-Data'] = 'true' if include_data else 'false'
        response.headers['X-QuickForm-Task-Apiid'] = task.task_id
        return response
    finally:
        db.close()


@app.route('/cli/upload', methods=['POST'])
def cli_upload():
    """CLI 上传 HTML 文件并绑定到任务"""
    blocked = _cli_auth_response()
    if blocked:
        return blocked

    username, password, auth_code = _get_cli_credentials()
    user, error, status = _authenticate_cli(username, password, auth_code)
    if not user:
        return jsonify({'success': False, 'message': error}), status

    apiid = request.form.get('apiid', '').strip() or request.form.get('task_id', '').strip() or request.form.get('taskid', '').strip() or request.form.get('id', '').strip()
    if not apiid:
        return jsonify({'success': False, 'message': '缺少 apiid/task_id'}), 400

    db = SessionLocal()
    try:
        task = db.query(Task).filter_by(task_id=apiid).first()
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'}), 404

        if 'file' not in request.files:
            return jsonify({'success': False, 'message': '没有文件'}), 400

        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'message': '没有选择文件'}), 400

        ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
        if ext not in ('html', 'htm'):
            return jsonify({'success': False, 'message': '仅支持 .html/.htm 文件'}), 400

        # 4MB 限制
        file.seek(0, 2)
        size = file.tell()
        file.seek(0)
        if size > 4 * 1024 * 1024:
            return jsonify({'success': False, 'message': '文件超过 4MB 限制'}), 400

        unique_filename, filepath = save_uploaded_file(file)
        if not unique_filename:
            return jsonify({'success': False, 'message': '文件保存失败'}), 500

        attachment = Attachment(
            task_id=task.id,
            file_name=file.filename,
            file_path=filepath
        )
        db.add(attachment)
        db.commit()

        base_url = request.host_url.rstrip('/')
        file_url = f"{base_url}/{filepath}"
        return jsonify({'success': True, 'url': file_url, 'filename': unique_filename})
    finally:
        db.close()


@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    db = SessionLocal()
    try:
        ai_config = db.query(AIConfig).first()

        if request.method == 'POST':
            if 'selected_model' in request.form:
                selected_model = request.form.get('selected_model')

                if not ai_config:
                    ai_config = AIConfig(selected_model=selected_model)
                    db.add(ai_config)
                    db.flush()
                else:
                    ai_config.selected_model = selected_model

                db.query(AIModelConfig).filter_by(ai_config_id=ai_config.id).delete()

                # 自定义（第三方中转）支持多个端点：每张卡片一行，model_name 形如 custom:<名称>。
                # 前端提交 custom_endpoints = JSON 数组（名称/协议/地址/密钥/模型/认证方式/请求头/参数）。
                custom_endpoints = []
                raw_endpoints = request.form.get('custom_endpoints', '')
                if raw_endpoints:
                    try:
                        parsed_list = json.loads(raw_endpoints)
                        if isinstance(parsed_list, list):
                            custom_endpoints = [item for item in parsed_list if isinstance(item, dict)]
                    except (ValueError, TypeError):
                        flash('自定义中转配置格式有误，已忽略该部分', 'warning')

                custom_keys = normalize_custom_endpoint_names(e.get('name', '') for e in custom_endpoints)

                # 内置服务商同样支持填写「API 地址」把请求导流到中转站，
                # 留空则使用 AI_PROVIDER_SPECS 中的官方端点。
                model_configs = [
                    ('deepseek', request.form.get('deepseek_api_key', ''), request.form.get('deepseek_api_url', ''), ''),
                    ('doubao', request.form.get('doubao_api_key', ''), request.form.get('doubao_api_url', ''), ''),
                    ('qwen', request.form.get('qwen_api_key', ''), request.form.get('qwen_api_url', ''), ''),
                    ('glm', request.form.get('glm_api_key', ''), request.form.get('glm_api_url', ''), ''),
                    ('siliconflow', request.form.get('siliconflow_api_key', ''), request.form.get('siliconflow_api_url', ''), request.form.get('siliconflow_model', 'Qwen/Qwen2.5-72B-Instruct')),
                    ('gitee', request.form.get('gitee_api_key', ''), request.form.get('gitee_api_url', ''), request.form.get('gitee_model', 'DeepSeek-V3')),
                    ('ollama', '', request.form.get('ollama_api_url', 'http://localhost:11434'), request.form.get('ollama_model', 'llama3.2')),
                ]

                # 多个自定义中转端点
                for idx, ep in enumerate(custom_endpoints[:CUSTOM_ENDPOINT_MAX]):
                    ep_protocol = (ep.get('protocol') or AI_PROTOCOL_OPENAI).strip().lower()
                    if ep_protocol not in AI_PROTOCOLS:
                        ep_protocol = AI_PROTOCOL_OPENAI
                    ep_extra = make_custom_extra_settings(
                        model=ep.get('model', ''),
                        protocol=ep_protocol,
                        auth_style=ep.get('auth_style', 'auto'),
                        headers=ep.get('headers', ''),
                        max_tokens=ep.get('max_tokens', ''),
                        temperature=ep.get('temperature', ''),
                    )
                    model_configs.append((
                        custom_keys[idx],
                        ep.get('api_key', ''),
                        ep.get('api_url', ''),
                        ep_extra,
                    ))

                for model_name, api_key, api_url, extra_settings in model_configs:
                    has_content = bool(api_key or api_url)
                    if model_name.startswith(CUSTOM_PROVIDER_PREFIX) and parse_extra_settings(extra_settings).get('model'):
                        has_content = True
                    if not has_content:
                        continue
                    model_cfg = AIModelConfig(
                        ai_config_id=ai_config.id,
                        model_name=model_name,
                        api_key=(api_key or '').strip(),
                        api_url=(api_url or '').strip(),
                        extra_settings=extra_settings
                    )
                    db.add(model_cfg)

                db.commit()
                flash('AI配置更新成功', 'success')

            elif 'update_qf_config' in request.form:
                qf_username = request.form.get('qf_username', '').strip()
                qf_password = request.form.get('qf_password', '').strip()
                qf_auth_code = request.form.get('qf_auth_code', '').strip()
                qf_online_base = request.form.get('qf_online_base', '').strip() or 'https://quickform.cn'

                qf_config = db.query(QFConfig).first()
                if not qf_config:
                    qf_config = QFConfig(
                        username=qf_username,
                        password=qf_password,
                        auth_code=qf_auth_code,
                        online_base=qf_online_base
                    )
                    db.add(qf_config)
                else:
                    qf_config.username = qf_username
                    qf_config.password = qf_password
                    qf_config.auth_code = qf_auth_code
                    qf_config.online_base = qf_online_base

                db.commit()
                flash('QF配置更新成功', 'success')

            elif 'change_username' in request.form:
                new_username = request.form.get('username', '').strip()
                user = db.query(User).filter_by(id=current_user.id).first()
                if user and new_username:
                    user.username = new_username
                    db.commit()
                    flash('用户名修改成功', 'success')
                else:
                    flash('用户名修改失败', 'danger')

            elif 'change_password' in request.form:
                current_password = request.form.get('current_password')
                new_password = request.form.get('new_password')

                user = db.query(User).filter_by(id=current_user.id).first()
                if user and check_password_hash(user.password, current_password):
                    user.password = generate_password_hash(new_password)
                    db.commit()
                    session['must_change_password'] = False
                    flash('密码修改成功', 'success')
                else:
                    flash('当前密码错误', 'danger')

            elif 'update_upload_settings' in request.form:
                max_file_size = request.form.get('max_file_size', str(cfg.DEFAULT_MAX_FILE_SIZE)).strip()
                allowed_extensions = request.form.get('allowed_extensions', cfg.DEFAULT_ALLOWED_EXTENSIONS).strip()
                api_file_upload_enabled = 'api_file_upload_enabled' in request.form
                try:
                    max_file_size = int(max_file_size)
                except:
                    max_file_size = cfg.DEFAULT_MAX_FILE_SIZE

                # 同步更新 config.py 文件并重新加载模块
                try:
                    config_path = os.path.join(app.root_path, 'config.py')
                    with open(config_path, 'r', encoding='utf-8') as f:
                        config_content = f.read()

                    # 更新 DEFAULT_MAX_FILE_SIZE
                    config_content = re.sub(
                        r"DEFAULT_MAX_FILE_SIZE\s*=\s*\d+",
                        f"DEFAULT_MAX_FILE_SIZE = {max_file_size}",
                        config_content
                    )

                    # 更新 DEFAULT_ALLOWED_EXTENSIONS
                    config_content = re.sub(
                        r"DEFAULT_ALLOWED_EXTENSIONS\s*=\s*'[^']*'",
                        f"DEFAULT_ALLOWED_EXTENSIONS = '{allowed_extensions}'",
                        config_content
                    )

                    # 更新 API_FILE_UPLOAD_ENABLED
                    config_content = re.sub(
                        r"API_FILE_UPLOAD_ENABLED\s*=\s*(True|False)",
                        f"API_FILE_UPLOAD_ENABLED = {api_file_upload_enabled}",
                        config_content
                    )

                    with open(config_path, 'w', encoding='utf-8') as f:
                        f.write(config_content)

                    # 重新加载 config 模块，使修改立即生效
                    import importlib
                    importlib.reload(cfg)
                    flash('上传文件设置保存成功', 'success')
                except Exception as e:
                    flash(f'配置文件更新失败: {str(e)}', 'warning')

            active_tab = request.form.get('active_tab', 'config')
            return redirect(url_for('profile', active_tab=active_tab))

        model_configs_dict = {}
        if ai_config:
            for mc in ai_config.model_configs:
                model_configs_dict[mc.model_name] = mc

        # 兼容旧数据：库里的 'custom' 单行自动改名为 'custom:默认中转'（读取时迁移，无需手工操作）
        if 'custom' in model_configs_dict:
            legacy = model_configs_dict.pop('custom')
            legacy.model_name = CUSTOM_PROVIDER_PREFIX + '默认中转'
            db.commit()
            model_configs_dict[legacy.model_name] = legacy
            # 旧配置里选中的还是 'custom'，同步改指向
            if ai_config.selected_model == 'custom':
                ai_config.selected_model = legacy.model_name
                db.commit()

        # 多个自定义中转端点 -> 模板渲染成卡片
        custom_endpoints = []
        for key, mc in model_configs_dict.items():
            if key.startswith(CUSTOM_PROVIDER_PREFIX):
                extra = parse_extra_settings(mc.extra_settings)
                custom_endpoints.append({
                    'key': key,
                    'name': _strip_custom_prefix(key),
                    'api_key': mc.api_key or '',
                    'api_url': mc.api_url or '',
                    'protocol': extra.get('protocol', 'openai'),
                    'model': extra.get('model', ''),
                    'auth_style': extra.get('auth_style', 'auto'),
                    'headers': extra.get('headers', ''),
                    'max_tokens': extra.get('max_tokens', ''),
                    'temperature': extra.get('temperature', ''),
                })

        qf_config = db.query(QFConfig).first()

        return render_template('profile.html', user=current_user, ai_config=ai_config, model_configs_dict=model_configs_dict, custom_endpoints=custom_endpoints, custom_endpoints_json=json.dumps(custom_endpoints, ensure_ascii=False), qf_config=qf_config, upload_default_max_size=cfg.DEFAULT_MAX_FILE_SIZE, upload_default_extensions=cfg.DEFAULT_ALLOWED_EXTENSIONS, api_file_upload_enabled=cfg.API_FILE_UPLOAD_ENABLED)
    finally:
        db.close()

@app.route('/analyze/<int:task_id>/smart_analyze', methods=['GET'])
@login_required
def smart_analyze(task_id):
    """
    智能分析页面 - 显示分析选项和数据统计
    """
    db = SessionLocal()
    try:
        # 检查任务是否存在
        task = db.query(Task).filter_by(id=task_id).first()
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        # 获取提交数据数量和列表
        submission = db.query(Submission).filter_by(task_id=task_id).all()
        submission_count = len(submission)

        # 检查是否有AI配置
        ai_config = db.query(AIConfig).first()
        
        # 检查当前模型配置是否完整（Ollama / 自定义中转允许不填密钥）
        has_api_key = ai_config_ready(ai_config) if ai_config else False
        
        # 读取附件内容（如果有）
        file_content = None
        if task.attachments:
            # 读取第一个附件的内容
            first_attachment = task.attachments[0]
            if os.path.exists(first_attachment.file_path):
                file_content = read_file_content(first_attachment.file_path)
        
        # 生成预览提示词
        preview_prompt = generate_analysis_prompt(task, submission, file_content)
        
        # 获取报告内容（如果存在）
        report = task.analysis_report if task and task.analysis_report else None
        
        sample_submissions = []
        for sub in submission[:3]:
            try:
                data = json.loads(sub.data)
            except:
                data = {'raw_data': str(sub.data)}
            if isinstance(data, dict):
                data['submitted_at'] = sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
            sample_submissions.append(data)
        
        api_url = request.host_url.rstrip('/') + '/api/' + task.task_id
        sample_response = {
            'note': 'Total ' + str(len(sample_submissions)) + ' submission(s).',
            'submissions': sample_submissions,
            'task_id': task.task_id,
            'task_title': task.title,
            'total_submissions': len(sample_submissions)
        }
        sample_data_json = json.dumps(sample_response, ensure_ascii=False, indent=2)
        
        return render_template('smart_analyze.html', 
                             task=task, 
                             report=report,
                             preview_prompt=preview_prompt,
                             submission_count=submission_count,
                             has_api_key=has_api_key,
                             now=datetime.now(),
                             api_url=api_url,
                             sample_data_json=sample_data_json)
    finally:
        db.close()

@app.route('/download_report/<int:task_id>')
@login_required
def download_report(task_id):
    db = SessionLocal()
    try:
        task = db.query(Task).get(task_id)
        if not task:
            flash('任务不存在', 'danger')
            return redirect(url_for('dashboard'))

        report_file_path = task.report_file_path
        task_title = task.title
        report_content = task.analysis_report
        safe_title = re.sub(r'[^a-zA-Z0-9_\u4e00-\u9fa5]', '_', task_title)
        safe_filename = f"{safe_title}_分析报告.html"

        if report_file_path and os.path.exists(report_file_path):
            return send_file(report_file_path, as_attachment=True, download_name=safe_filename, mimetype='text/html; charset=utf-8')

        if report_content and report_content.strip():
            report_time = task.report_generated_at.strftime('%Y-%m-%d %H:%M:%S') if task.report_generated_at else '未知'
            html_content = render_template('simple_report.html', task_title=task_title, report_time=report_time, report_content=report_content)
            return send_file(io.BytesIO(html_content.encode('utf-8')), as_attachment=True, download_name=safe_filename, mimetype='text/html; charset=utf-8')

        flash('该任务尚未生成分析报告，请先进行智能分析', 'info')
        return redirect(url_for('smart_analyze', task_id=task_id))

    except Exception as e:
        flash(f'下载报告时出错: {str(e)}', 'danger')
        return redirect(url_for('dashboard'))
    finally:
        db.close()

if __name__ == '__main__':
    # 修复socket.getfqdn()的UnicodeDecodeError问题
    import socket
    original_getfqdn = socket.getfqdn
    def safe_getfqdn(name=''):
        try:
            return original_getfqdn(name)
        except UnicodeDecodeError:
            return name if name else 'localhost'
    socket.getfqdn = safe_getfqdn
    
    # WebSocket 实时推送依赖 eventlet；缺失时直接报错退出，避免静默降级为无实时能力
    try:
        import eventlet
        import eventlet.wsgi
    except ImportError:
        logger.error('缺少 eventlet，无法启动 WebSocket 实时推送。请执行：pip install -r requirements.txt')
        raise
    logger.info(f'Starting QuickForm with eventlet on http://0.0.0.0:{cfg.PORT} (WebSocket enabled)')
    eventlet.wsgi.server(eventlet.listen(('0.0.0.0', cfg.PORT)), app, log_output=False)
