# QuickForm教师版3.0（纯代码版）

## 软件说明

QuickForm是一个由温州科技高级中学和温州大学联合开发的开源数据服务项目，专门为大模型生成的交互网页而设计，嵌入专用地址后即可实现数据收集、分析与报告生成。QuickForm发布半年后拥有数万教师用户，称为教师创AI的最佳搭档之一。随着用户增多和需求提升，QuickForm逐步从交互网页辅助工具发展为一个通用的数据服务。

版本号：3.0.1

## 使用方法

本软件为QuickForm教师版，版本号3.0.0，仅提供源代码，需要用户自己搭建Python环境。

下载压缩包后，解压，推荐使用WorkBuddy、豆包工作等工具配置环境。参考提示词：为这个QuickForm教师版配置Python环境，并运行 "app.py" 。

第一次登录，可以用内置的管理账号（用户名：admin，密码：quickform）登录系统，也可以使用在线版的用户名和密码，记得及时修改密码。
第一次登录，可以用内置的管理账号（用户名：admin，密码：quickform）登录系统，也可以使用在线版的用户名和密码。

> 仍在使用默认口令时，除「个人中心」外的页面和接口都会被拦截，必须先修改密码——默认口令是公开的，不改等于把后台和全部学生数据对外开放。

**安全提示：**请勿在 QuickForm 中存储姓名、身份证号等敏感数据，详情查看“免责声明”。

## 最新升级说明

- 修复API输出数据格式，和quickform.cn在线版保持一致，数据任务导入即可使用，并实现同步导入数据；
- 支持数据任务的导出功能，包含数据并打包其他文件；
- 增加在线编辑网页功能，可智能替换API地址，自适应不同IP地址；
- 支持多网页上传功能（zip包），访问时自动解压并展示；
- 新增WebSocket实时推送，教师端网页可实时接收学生提交数据（详见下方"WebSocket实时推送"）；
- 所有API与WS接口响应均携带 `help` 字段，指向 `/tutorials` 教程页，方便AI智能体自助获取帮助；
- 安全加固：默认口令强制修改、会话密钥自动生成、跨站写请求拦截、破坏性操作二次确认并自动备份（详见下方「安全与数据保护」）；
- 提交幂等：网络卡顿/重试不再产生重复数据；数据量增长时大屏与导出改用分页读取；
- 新增「自定义 / 第三方中转」AI 配置，兼容 OpenAI 与 Anthropic 两种协议（MagPie 网关、NewAPI、one-api 等），内置服务商也支持填写自定义 API 地址走中转（详见下方「第三方 AI 中转配置」）；

## 第三方 AI 中转配置（OpenAI / Anthropic 兼容）

除官方服务商外，本项目支持把「智能分析」接到任意 OpenAI 或 Anthropic 兼容的第三方网关（MagPie 网关、NewAPI / one-api 中转站、自建 LiteLLM 等）。

在「个人中心 → AI配置 → 选择AI模型」中选择 **自定义 / 第三方中转（OpenAI、Anthropic 兼容）**，填写下列字段即可：

| 字段 | 说明 |
| --- | --- |
| 协议类型 | `OpenAI 兼容`（`/v1/chat/completions`）或 `Anthropic 兼容`（`/v1/messages`） |
| API 地址 | 中转站地址，可只填根域名或 `/v1`，系统会自动补全为完整端点 |
| API Key | 中转站生成的密钥；自建无鉴权网关可留空 |
| 模型名称 | 中转站「模型列表」里显示的模型标识，大小写敏感 |
| 认证方式 | 自动 / 仅 Bearer / 仅 x-api-key / 两者都带，用于适配要求不一的网关 |
| 额外请求头 | JSON 或每行 `Key: Value`，部分网关要求 `X-Title` / `X-Org` 等标识 |
| 最大输出 tokens / 温度 | 可选，留空使用默认值（4000 / 0.7） |

地址写法兼容以下四种形式，无需纠结要不要带 `/v1`：

```
https://gw.example.com                        -> https://gw.example.com/v1/chat/completions
https://gw.example.com/v1                     -> https://gw.example.com/v1/chat/completions
https://gw.example.com/v1/chat/completions    -> 原样使用
https://gw.example.com/v1/messages            -> 原样使用（Anthropic 协议）
```

内置服务商（DeepSeek、豆包、百炼、智谱、硅基流动、魔力方舟、Ollama）各自也有「高级：自定义 API 地址」一栏，
填入中转地址后，官方密钥 + 中转地址的组合同样可用，例如让 DeepSeek 走 NewAPI 计费。

点击「测试连接」会真实发一次对话请求，成功后可一键保存。更详细的示例与排错见 [docs/第三方AI中转配置.md](docs/第三方AI中转配置.md)。

## 系统要求

任何能运行Python的系统，包括Windows、MacOS、Linux等。

## WebSocket实时推送

QuickForm 3.0 内置WebSocket服务（基于flask-sock + eventlet），教师端网页无需轮询即可实时接收学生的每一条提交数据，适用于抢答、实时投票、课堂大屏等场景。

**注：**在线版不提供WebSocket服务，仅支持轮询方式获取数据。

### 连接方式

每个数据任务对应一个订阅地址（`apiid` 为任务的API ID）：

```
ws://<服务器地址>:8080/ws/<apiid>
```

例如本机部署时：`ws://192.168.31.8:8080/ws/uvauKltUpQK`（注意不要用127.0.0.1，其他设备无法访问）。

浏览器中原生 `new WebSocket()` 即可连接，无需任何第三方库。

### 消息协议

1. **连接确认**：连接成功后服务端立即推送一条 `type=connected` 的JSON消息（含任务名称、教程链接），前端可据此确认订阅成功，该消息无需展示：

```json
{
  "type": "connected",
  "task_id": "uvauKltUpQK",
  "task_title": "课堂投票",
  "help": "http://192.168.31.8:8080/tutorials",
  "note": "New submissions will be pushed in real time. ..."
}
```

2. **实时推送**：之后学生每提交一条数据，服务端实时推送一条JSON，包含学生提交的全部字段，并附加 `_submitted_at`（提交时间）、`_submission_id`（提交序号）、`_ip`（来源IP）：

```json
{
  "姓名": "张三",
  "选项": "A",
  "_submitted_at": "2026-11-20 11:30:00",
  "_submission_id": 42,
  "_ip": "192.168.31.20"
}
```

3. **心跳**：客户端可定时发送文本 `ping`，服务端回复 `pong`，用于保活检测。

### 前端代码示例（原生WebSocket + 自动降级轮询）

```javascript
const WS_URL = 'ws://192.168.31.8:8080/ws/uvauKltUpQK';   // 换成实际地址
const FETCH_URL = 'http://192.168.31.8:8080/api/uvauKltUpQK/all';

async function fetchData() {                                 // 降级方案：每5秒轮询
  const res = await fetch(FETCH_URL);
  const data = await res.json();
  render(data.submissions);
}

let ws = null, wsReady = false, pollTimer = null;
function connectWS() {
  try { ws = new WebSocket(WS_URL); } catch (e) { startPolling(); return; }
  const failTimer = setTimeout(() => {                       // 5秒连不上则降级
    if (!wsReady) { try { ws.close(); } catch (e) {} startPolling(); }
  }, 5000);
  ws.onopen = () => { clearTimeout(failTimer); wsReady = true; stopPolling(); };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === 'connected') return;                    // 忽略连接确认消息
    onData(msg);                                             // 处理每条实时提交
  };
  ws.onclose = () => {                                       // 断开后3秒重连
    if (wsReady) setTimeout(connectWS, 3000);
    else startPolling();
  };
  ws.onerror = () => { try { ws.close(); } catch (e) {} };
}
function startPolling() { if (!pollTimer) { fetchData(); pollTimer = setInterval(fetchData, 5000); } }
function stopPolling()  { if (pollTimer)  { clearInterval(pollTimer); pollTimer = null; } }

fetchData();
connectWS();
```

### 使用提示

- 详细的提示词写法（普通提交 / 多模态提交 / 实时交互提交）见系统内置教程页：`http://<服务器地址>:8080/tutorials`；
- 数据任务的"数据提交说明"卡片中提供了三种现成提示词，可直接复制给AI助手生成学生端和教师端网页；
- WebSocket地址规则：REST接口 `http(s)://` 对应 `ws(s)://`，路径由 `/api/<apiid>` 改为 `/ws/<apiid>`；
- REST接口始终可用（`GET /api/<apiid>/all` 一次获取全部数据），WebSocket仅用于实时推送，两者可并用。

## 安全与数据保护

| 机制 | 说明 |
| --- | --- |
| 默认口令强制修改 | 仍在使用 `quickform` 时，除「个人中心」外一律拦截，先改密再使用 |
| 会话密钥自动生成 | 首次运行生成随机 `SECRET_KEY` 存到 `.secret_key`（已 `.gitignore`），不再使用公开默认值 |
| 跨站写请求拦截 | 所有写操作校验来源，第三方页面无法通过 `<img src>` 之类触发删除 |
| 破坏性操作确认 | 「系统初始化」必须传 `confirm=RESET`，且执行前自动打包备份到 `backups/` |
| 清空数据改 POST | 避免被浏览器预取或爬虫误触发 |
| 提交幂等 | 客户端带 `_client_id`（或 `Idempotency-Key`）时重试不产生重复数据；未带时「内容 + IP 完全相同」的提交在 30 秒内只留一条（`DEDUP_WINDOW_SECONDS`，0 关闭） |
| 查询分页 | `/api/<apiid>/all` 默认返回最近 500 条，用 `limit` / `offset` / `since_id` 翻页，避免全量读进内存 |
| 查询索引 | `submission.task_id`、`submission.dedup_key`、`attachment.task_id` 均建索引，存量库启动时自动补齐 |
| 任务数据公开开关 | 任务编辑页可关闭「允许持有链接的人读取本任务数据」。关闭后，数据接口、实时推送、学生附件都必须带 `?token=<任务令牌>`（教师登录状态除外），令牌可一键轮换 |
| 登录失败限速 | 同一 IP 5 分钟内失败 5 次即锁定，锁定时长逐次翻倍（上限 15 分钟） |
| 备份保留 | `backups/` 只保留最近 10 份（`BACKUP_KEEP` 可调），避免备份把磁盘占满 |
| 学生附件白名单 | 默认不再允许 `html/htm`，避免同源托管造成的存储型 XSS；任务页面（教师上传）不受影响 |

## 部署建议（安全与运维）

下面几件事**不改代码、只调整部署方式**，但能挡掉大部分实际风险，建议部署后逐条确认：

| 事项 | 做法 | 为什么 |
| --- | --- | --- |
| 含个人信息的任务关闭公开 | 任务编辑页取消勾选「允许持有链接的人读取本任务数据」 | 默认公开是为了兼容旧的分享链接；学生姓名、手机号、照片这类数据，不该靠「链接没有外传」来保护。关闭后分享链接需追加 `?token=<任务令牌>` |
| 上 HTTPS | 反向代理终止 TLS，并设置环境变量 `SESSION_COOKIE_SECURE=1` | 纯 HTTP 下会话 Cookie 可被同网段嗅探，等于把后台交出去 |
| 数据库不要放网络盘 | `data/` 放在本机磁盘，只把 `backups/` 放共享目录 | SQLite 依赖文件锁，SMB/NFS 上锁不可靠，容易出现 `database is locked` |
| 学期末压缩数据库 | 停服务后执行 `sqlite3 data/quickform.db "VACUUM;"` | 删除大量提交后 SQLite 只复用空闲页，文件不会自动变小，磁盘占用一直停在高位 |
| 定期清理备份 | `backups/` 默认保留最近 10 份，可用 `BACKUP_KEEP` 调整 | 每次备份是「整库 + 全部附件」的完整副本，点几次就翻几倍 |
| 部署后立即改默认口令 | 不改则除「个人中心」外全站拦截 | 默认口令写在本文档里，等于公开 |
| 升级前先备份 | 个人中心 →「备份数据」，或复制 `data/` 与 `static/` | 数据库结构变更会在启动时自动迁移，备份让你随时可回退 |

## 系统演示

https://quickform.cn

## 开源地址

https://gitee.com/wstlab/quickform
