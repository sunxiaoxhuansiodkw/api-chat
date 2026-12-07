# 吃白饭的大肥鱼 · Flask + PWA（v2.0）

一个可以直接「添加到主屏幕」的聊天应用。聊天界面、PWA 清单、Service Worker 全部塞在 `app.py` 里，不依赖 `templates/` 和 `static/` 目录。

> ⚠️ **安全边界**：`/api/chat`、`/api/models` 现在要带访问口令（`X-Auth-Token`），接口地址也做了 SSRF 过滤（不允许指向内网/保留网段，本机 `127.0.0.1` 例外，留给 Ollama）。
> 但它是 **HTTP 明文**，口令在局域网里能被嗅探；也没有防爆破。所以：**自己用可以，别开公网**。要对外就套一层 TLS 反代（Nginx / Caddy）再加限流。

## 版本历史

| 版本 | 说明 |
| --- | --- |
| **v2.0** | 阅读体验大版本：Markdown 表格渲染（横向可滑动）、每条回复显示字数/耗时/模型、回复可朗读（浏览器 TTS）、对话导出为 Markdown / JSON、设置里三档阅读字号（13.2 / 15 / 17.4px，点选即生效并记住）与「发送上下文条数」上限 |
| **v1.9** | 界面改版：标题改成「吃白饭的大肥鱼」、输入框上移，附件 / 联网搜索拆成两个胶囊按钮挪到输入框左下（仿 DeepSeek）；助手头像保持「AI」字块 |
| **v1.8** | 联网搜索：博查 / Tavily / 自建 SearXNG，地球按钮开关，结果作为资料注入并列出出处；口语整句先洗成关键词，「联网开没开」这类元问题不搜 |
| **v1.7** | 访问口令：`/api/chat`、`/api/models`、`/api/search` 必须带 `X-Auth-Token`；SSRF 过滤（内网 / 保留网段一律拒绝，本机例外留给 Ollama）；上游超时 600s → 120s |
| **v1.4** | 多会话：列表、新建、切换、改名、删除，标题取首句；重新生成、编辑重发、单条复制；图片附件：选图 / 粘贴，压缩到 1024px，气泡上方预览（含原 1.5） |
| **v1.3** | 9 家厂商预设 + 一键拉模型 + DeepSeek 风格界面 + 思考过程折叠；每家独立记 Key / 模型 / systemPrompt；白天 / 黑夜主题，View Transitions 圆形揭示（含原 1.2 / 1.2.1 / 1.3.1 / 1.6） |
| **v1.0** | 首版：单厂商、手填模型名、流式输出、PWA |

> 只在里程碑打 tag，中间的修补版本都并进了对应的主版本：1.1 / 1.2 / 1.2.1 / 1.3.1 / 1.6 全在 v1.3，1.5 在 v1.4，1.8.1 在 v1.8。所以编号是 1.0 → 1.3 → 1.4 → 1.7 → 1.8 → 1.9 → 2.0，跳号代表中间没有独立发布。
>
> 想回到某一版：`git checkout v1.4`

## 联网搜索（可选）

模型自己的知识是截止到某个时间的，问"最近/现在/多少钱"这类问题就会瞎编。打开联网搜索后，问之前先去搜一遍网页，把结果当资料塞给模型，回答里会标 `[1] [2]`，气泡下面列出出处。

支持三家：

| 服务 | 配置 | 说明 |
| --- | --- | --- |
| 博查 Bocha | 填 API Key | 国内服务，中文结果好，有免费额度 |
| Tavily | 填 API Key（`tvly-` 开头） | 英文/海外内容强 |
| SearXNG | 填自建实例地址 | 自己搭的元搜索，免费、无配额 |

用法：设置 → 联网搜索 选一个 → 填 Key（SearXNG 填地址）→ 保存 → 点输入框左下角的「联网搜索」按钮点亮。开着它每次提问都会先搜，不想要就点灭。

不想申请 Key、也不想搭 SearXNG？仓库里带了 `tools/search_server.py`，只用 Python 标准库，抓 Bing 的 RSS，接口形制跟 SearXNG 一致：

```bash
python3 tools/search_server.py        # 默认 127.0.0.1:8080
```

然后设置里选 SearXNG，地址填 `http://127.0.0.1:8080`。

配额用完、搜不到、服务挂了，会弹一句提示然后**照常直接问模型**，不会卡住。

## 快速开始

装好 Python 3.8+ 之后，直接跑启动脚本：

| 系统 | 命令 |
| --- | --- |
| Windows | 双击 `start.bat` |
| Linux / macOS | `chmod +x start.sh && ./start.sh` |

脚本会自动装依赖再启动，完成后浏览器打开 <http://127.0.0.1:5000>

也可以手动来：

```bash
pip install -r requirements.txt
python app.py
```

启动后终端会打印一行：

```
访问口令：xyunpbu7wv
```

这串口令同时写在 `app.py` 同目录的 `.chat_token` 里（已加进 `.gitignore`，不会进仓库）。

第一次打开网页点发送会收到 `401`，去「设置 → 访问口令」把那串贴进去，保存，之后就记住在浏览器里。

想换口令：直接改 `.chat_token`（或重启时设环境变量 `CHAT_TOKEN=新口令`），手机端设置里同步改一下。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | 监听地址。改成 `0.0.0.0` 同一 WiFi 下的手机就能访问（加 `http://你的电脑IP:5000`） |
| `PORT` | `5000` | 监听端口 |

## 内置厂商预设

设置面板里点一下就会自动填好接口地址和默认模型：

| 厂商 | 接口地址 | 默认模型 |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` |
| Kimi（月之暗面） | `https://api.moonshot.cn/v1` | `kimi-k2.6` |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` |
| 通义千问（百炼） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| 腾讯混元 | `https://api.hunyuan.cloud.tencent.com/v1` | `hunyuan-turbos-latest` |
| 火山方舟（豆包） | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-seed-1-6` |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `Qwen/Qwen3-8B` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 本地 Ollama | `http://127.0.0.1:11434/v1` | `qwen2.5:7b` |

> 预设只负责省事，模型名不一定是最新的。点「拉取列表」会向当前地址请求 `/models`，把该 Key 下所有可用模型取回来，点模型输入框就能选。
> 每家厂商的 Key 和上次用的模型会分别记住：切过去自动填回来，切走前没保存也会先替你记下。

## 功能

- 图片附件：一条消息最多 4 张，自动压到 1024px / 约 100KB，支持选择与直接粘贴
- 多会话管理：对话列表里新建、切换、改名、删除，标题自动取第一句话
- 任意一条回复都能「重新生成」；最后一问能「编辑」后重发（会替换它后面的内容）
- 接任意 OpenAI 兼容接口，9 家厂商一键切换
- 每家厂商独立记 Key 和模型，切换自动恢复，刷新后回到上次用的那家
- 一键拉取模型列表（走服务端 `/api/models`，绕开浏览器 CORS）
- 服务端转发流式请求（SSE），页面实时打字
- 支持 `reasoning_content`：思考模型会先显示「思考中…」折叠块，回答出来后折叠成「已思考」
- 对话和设置存在浏览器 `localStorage` 里
- 白天 / 黑夜双主题：右上角太阳/月亮按钮切换，圆形从按钮处扩散，交界处文字同步换成新配色，无遮盖、无跳变
- 首次打开跟随系统深浅色；手动切过一次后就一直记住（存在 `localStorage` 的 `flask-chat-theme`）
- PWA：manifest + Service Worker，可全屏 standalone 运行

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 聊天界面 |
| GET | `/manifest.json` | PWA 清单 |
| GET | `/sw.js` | Service Worker |
| GET | `/api/health` | 健康检查 |
| GET | `/api/version` | 版本号 |
| POST | `/api/models` | 转发上游模型列表 |
| POST | `/api/chat` | 转发上游 `/chat/completions` 流式请求 |

`/api/chat` 的请求体：

```json
{
  "baseUrl": "https://api.deepseek.com",
  "apiKey": "sk-...",
  "model": "deepseek-chat",
  "systemPrompt": "",
  "messages": [{ "role": "user", "content": "你好" }]
}
```

`/api/models` 的请求体只要 `{ "baseUrl": "...", "apiKey": "..." }`。

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `app.py` | 主程序，页面、样式、脚本、图标全部内嵌在这一个文件里 |
| `requirements.txt` | Python 依赖 |
| `start.sh` | Linux / macOS 一键启动 |
| `start.bat` | Windows 一键启动 |
| `.gitignore` | 忽略 `__pycache__`、`venv`、`.env` 等 |

## 已知问题

- 多厂商 Key 都存在浏览器 `localStorage`，明文；公用电脑上用完记得点清空
- 每段对话最多保留 120 条消息，超了从最早的开始丢；对话最多 40 段，最旧的会被顶掉
- 全部数据都在浏览器本地，换浏览器/清缓存等于清空，没有云端备份
- 图片以 base64 存在 localStorage，占地方；存不下时会先清掉老对话里的图，再不行连当前的也清
- 图片走 `image_url` 的 data URL，仅对支持视觉的模型有效（DeepSeek 等纯文本模型会报错或不理图）
- 升级后第一次打开可能仍是旧页面，刷新一次即可（新版会自动清掉旧缓存）
- 用的是 Flask 自带的开发服务器，不适合对外提供生产服务
- 火山方舟的模型名是推理接入点 ID，不是模型代号，拉取列表拿到的可能是 endpoint，选之前看清楚

## 许可

MIT License，见 [LICENSE](LICENSE)。代码随便改、随便用、随便再发。

但请注意：**本项目没有鉴权，不要把我部署的实例当作公共接口用，也不要在没有加访问权限的情况下直接暴露到公网。** 你自己部署的话，请先想清楚谁能访问。
