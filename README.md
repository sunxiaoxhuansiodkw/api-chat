# API 聊天 · Flask + PWA 单文件版

一个可以直接「添加到主屏幕」的聊天应用。聊天界面、PWA 清单、Service Worker 全部塞在 `app.py` 里，不依赖 `templates/` 和 `static/` 目录。

> ⚠️ **安全提醒**：本程序**没有身份鉴权**，后端的 `/api/chat` 会把请求里带过来的 `baseUrl`、`apiKey` 原样转发出去。
> 只适合本机（`127.0.0.1`）或家里局域网使用，**不要直接丢到公网**——那等于给全网开了一个免费代理入口。真要对外提供，先加访问口令校验。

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

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | 监听地址。改成 `0.0.0.0` 同一 WiFi 下的手机就能访问（加 `http://你的电脑IP:5000`） |
| `PORT` | `5000` | 监听端口 |

局域网举例：

```bash
HOST=0.0.0.0 python app.py
```

## 配置

首次打开会自动弹出设置面板，填三项：

1. **接口地址**：例如 `https://api.deepseek.com`
2. **API Key**：只存在你手机/电脑的浏览器里，服务端不落盘
3. **模型名**：例如 `deepseek-chat`

面板里的快捷按钮会帮你填好常见服务（DeepSeek / OpenAI / 智谱 / 本地 Ollama）的地址和模型名。

## 功能

- 接任意 OpenAI 兼容接口（DeepSeek / OpenAI / 智谱 / Kimi / Ollama ...）
- 服务端转发流式请求（SSE），页面实时打字，避免浏览器 CORS 限制
- 支持 `reasoning_content`（DeepSeek-R1 这类思考模型会显示「思考中」折叠块）
- 对话和设置存在浏览器 `localStorage` 里
- PWA：manifest + Service Worker，可全屏 standalone 运行

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 聊天界面 |
| GET | `/manifest.json` | PWA 清单 |
| GET | `/sw.js` | Service Worker |
| GET | `/api/health` | 健康检查 |
| POST | `/api/models` | 转发上游模型列表（前端暂未使用） |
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

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `app.py` | 主程序，页面、样式、脚本、图标全部内嵌在这一个文件里 |
| `requirements.txt` | Python 依赖 |
| `start.sh` | Linux / macOS 一键启动 |
| `start.bat` | Windows 一键启动 |
| `.gitignore` | 忽略 `__pycache__`、`venv`、`.env` 等 |

## 已知问题

- `/api/models` 后端已经写好，但前端界面没调用，所以没有「一键拉取模型列表」的按钮
- 用的是 Flask 自带的开发服务器，不适合对外提供生产服务
- Service Worker 会缓存 `/`，改过页面后手机上可能要清一次缓存才看到新版
- API Key 明文存在浏览器 `localStorage`，别在公用设备上用
