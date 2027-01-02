# 第三方 AI 中转配置（OpenAI / Anthropic 兼容）

QuickForm 教师版 3.0 的「智能分析」不再写死服务商分支，而是走统一的**协议适配层**：

- `openai` 协议 → `POST {地址}/v1/chat/completions`，请求头 `Authorization: Bearer <key>`；
- `anthropic` 协议 → `POST {地址}/v1/messages`，请求头 `x-api-key: <key>` + `anthropic-version: 2023-06-01`。

因此任何宣称「OpenAI 兼容」或「Anthropic 兼容」的网关都能直接接入：MagPie 网关、NewAPI、one-api、LiteLLM、企业自建代理等。

---

## 一、使用「自定义（第三方中转）」接入

个人中心 → **AI配置** → 选择 **自定义 / 第三方中转（OpenAI、Anthropic 兼容）**。

### 1. OpenAI 兼容网关（最常见）

| 字段 | 填写示例 |
| --- | --- |
| 协议类型 | OpenAI 兼容 |
| API 地址 | `https://your-gateway.com` |
| API Key | `sk-xxxxxxxx` |
| 模型名称 | `gpt-4o-mini` / `deepseek-chat` / `qwen-plus`（按网关模型列表填） |
| 认证方式 | 自动 |

实际发出的请求：

```http
POST https://your-gateway.com/v1/chat/completions
Authorization: Bearer sk-xxxxxxxx
Content-Type: application/json

{"model":"gpt-4o-mini","messages":[{"role":"system",...},{"role":"user",...}],"temperature":0.7,"max_tokens":4000}
```

### 2. Anthropic 兼容网关（Claude 中转）

| 字段 | 填写示例 |
| --- | --- |
| 协议类型 | Anthropic 兼容 |
| API 地址 | `https://your-gateway.com/v1` |
| API Key | `sk-ant-xxxxxxxx` |
| 模型名称 | `claude-3-5-sonnet-20241022` |
| 认证方式 | 自动（网关要求 Bearer 时改「仅 Bearer」或「两者都带」） |

实际发出的请求：

```http
POST https://your-gateway.com/v1/messages
x-api-key: sk-ant-xxxxxxxx
anthropic-version: 2023-06-01
Content-Type: application/json

{"model":"claude-3-5-sonnet-20241022","system":"...","messages":[{"role":"user",...}],"max_tokens":4000}
```

> Anthropic 协议要求 `max_tokens` 必填，且系统提示词走顶层 `system` 字段——适配层已按规范组包，无需手工处理。

### 3. 地址写法：四种都能用

```
https://gw.example.com                      -> https://gw.example.com/v1/chat/completions
https://gw.example.com/v1                   -> https://gw.example.com/v1/chat/completions
https://gw.example.com/v1/chat/completions  -> 原样使用
https://gw.example.com/v1/messages          -> 原样使用（Anthropic 协议）
gw.example.com                             -> 自动补 https://
localhost:11434                            -> 自动补 http://
192.168.1.9:3000                           -> 自动补 http://（内网地址）
```

### 4. 无鉴权网关

自建 LiteLLM、局域网 Ollama、内网代理等不需要密钥的网关，**API Key 留空即可**，系统不会再发送任何认证头；
此时只要「API 地址 + 模型名称」两项就够（就绪判断也只要求这两项）。

### 5. 需要额外请求头的网关

部分中转站会校验 `X-Title`、`X-Org`、`HTTP-Referer` 等标识，可在「额外请求头」中填写，两种格式都支持：

```json
{"X-Title": "QuickForm", "X-Org": "school"}
```

```
X-Title: QuickForm
X-Org: school
```

---

## 二、让内置服务商走中转

每个内置服务商（DeepSeek、豆包、百炼、智谱、硅基流动、魔力方舟、Ollama）都有一个折叠的
**「高级：自定义 API 地址（第三方中转时填写）」**，留空则使用官方端点。

典型场景：

| 场景 | 配置方式 |
| --- | --- |
| DeepSeek 走 NewAPI 计费 | 选 DeepSeek，API Key 填中转密钥，轮次地址填 NewAPI 的 `/v1` |
| 豆包走企业网关 | 选 豆包，API 地址填网关 OpenAI 兼容地址，模型名仍为 `doubao-seed-1-6-251015` |
| 本地大模型 | 选 Ollama，地址填 `http://192.168.1.9:11434` |
| 百炼走兼容模式 | 选 百炼即可（默认已使用 `/compatible-mode/v1`），也可换成中转地址 |

> 说明：百炼已统一改用 OpenAI 兼容模式（`/compatible-mode/v1/chat/completions`），与界面帮助里的端点一致，便于走中转。

---

## 三、认证方式怎么选

| 网关的行为 | 建议选择 |
| --- | --- |
| 标准 OpenAI（`Authorization: Bearer`） | 自动 或 仅 Bearer |
| 标准 Anthropic（`x-api-key`） | 自动 |
| Anthropic 协议但只认 Bearer 令牌 | 仅 Authorization: Bearer |
| 两种头都要校验 | 两种都带上 |
| 非标准头（如 `api-key`） | 把该头写进「额外请求头」，认证方式选「仅 Bearer」以外均可 |

---

## 四、排错对照表

| 现象 | 常见原因 | 处理 |
| --- | --- | --- |
| `HTTP 401 / invalid api key` | 密钥错误、协议选错、认证头不匹配 | 核对 Key；Anthropic 协议别选「仅 Bearer」，除非网关确实这么要求 |
| `HTTP 404 not found` | 地址多了或少了路径 | 只填根域名或 `/v1` 即可，系统会自动补全；也可直接粘贴完整端点 |
| `HTTP 400 ... max_tokens` | 模型对 `max_tokens` 敏感 | 在「最大输出 tokens」填一个较小值（如 2000） |
| `返回内容为空` | 网关把内容放在非标准字段，或模型只返回推理内容 | 换模型/协议重试；报错信息里会带原始响应，便于定位 |
| `网络请求失败` | 地址写错、容器内访问不到内网、证书问题 | 用浏览器或 `curl` 先验证该地址可达；容器内访问宿主机用 `host.docker.internal` |
| `配置不完整`（分析页提示） | 内置服务商缺 Key，或自定义中转缺地址 | 补齐后重新点「测试连接」 |

---

## 五、数据是怎么存的

- 中转配置存在数据库表 `ai_model_config`：
  - `model_name = 'custom'`（固定标识）
  - `api_key`：密钥
  - `api_url`：中转地址
  - `extra_settings`：JSON 文本，形如

```json
{"model": "gpt-4o-mini", "protocol": "openai", "auth_style": "auto", "headers": "X-Title: QuickForm", "max_tokens": 4000, "temperature": 0.7}
```

- 历史数据兼容：内置服务商的 `extra_settings` 原本是纯模型名（如 `DeepSeek-V3`），解析层会自动识别为 `{"model": "DeepSeek-V3"}`，无需迁移。

---

## 六、安全提示

- 中转站会看到你的完整提示词与数据摘要，请选择可信网关，不要在提示词中放身份证号等敏感信息；
- 密钥以明文存于本地 SQLite（`data/quickform.db`），请控制服务器文件权限，不要提交到代码仓库；
- 容器部署建议通过反向代理加 HTTPS，避免密钥在局域网明文传输。