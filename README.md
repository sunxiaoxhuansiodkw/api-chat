# API 聊天 · Flask + PWA 单文件版

一个可以直接「添加到主屏幕」的聊天应用。聊天界面、PWA 清单、Service Worker 全部塞在 `app.py` 里，不依赖 `templates/` 和 `static/` 目录。

## 功能

- 接任意 OpenAI 兼容接口（DeepSeek / OpenAI / 智谱 / Kimi / Ollama ...）
- 服务端转发流式请求（SSE），页面实时打字，避免浏览器 CORS 限制
- 支持 `reasoning_content`（DeepSeek-R1 这类思考模型会显示「思考中」折叠块）
- 对话和设置存在浏览器 `localStorage` 里
- PWA：manifest + Service Worker，可全屏 standalone 运行

## 运行

```bash
pip install flask
python app.py
```

然后浏览器打开 <http://127.0.0.1:5000>

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PORT` | `5000` | 监听端口 |
| `HOST` | `127.0.0.1` | 监听地址，改成 `0.0.0.0` 可局域网访问 |

## 配置

首次打开会自动弹出设置面板，填三项：

1. **接口地址**：例如 `https://api.deepseek.com`
2. **API Key**：只存在你手机/电脑的浏览器里，服务端不落盘
3. **模型名**：例如 `deepseek-chat`

面板里的快捷按钮会帮你填好常见服务的地址和模型名。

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

## 注意

- 本项目是**本机自用**工具，没有登录校验。`/api/chat` 会把请求体里的 `baseUrl` 原样转发出去，**直接暴露到公网等于开放代理**，任何人都能拿它去请求任意地址（包括你的内网服务），务必只跑在 `127.0.0.1`。
- 用的是 Flask 自带的开发服务器，不适合对外提供生产服务。
- API Key 存在浏览器 `localStorage`，明文，别在公用设备上用。
- Service Worker 会缓存 `/`，改过页面后手机上可能要清一次缓存才看到新版。
