#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
API 聊天 · Flask + PWA 单文件版（v1.8）
=================================

一个可以直接「添加到主屏幕」的聊天应用：聊天界面、PWA 清单、Service Worker
全部塞在这一个 app.py 里，不依赖 templates/ 和 static/ 目录。

版本
----
v1.8（当前）：联网搜索，可接博查 / Tavily / 自建 SearXNG，结果作为资料注入并列出出处
v1.7：/api/* 要带 X-Auth-Token；接口地址做 SSRF 过滤；上游超时 120s
v1.6：修主题切换，连点不再打断圆形揭示
v1.5：图片附件
v1.4：多会话、重新生成、编辑重发
v1.3：白天/黑夜主题
v1.2：多厂商 + 按厂商记忆
v1.0：单厂商、手填模型名

功能
----
- 接任意 OpenAI 兼容接口（DeepSeek / Kimi / 智谱 / 通义 / 混元 / 方舟 / 硅基流动 / OpenAI / Ollama）
- 设置面板内置 9 家厂商预设，点一下自动填好地址和默认模型
- 「拉取列表」按钮走 /api/models 取回该接口全部可用模型，点输入框即可选
- 服务端转发流式请求（SSE），页面实时打字，避免浏览器 CORS 限制
- 支持 reasoning_content（DeepSeek-R1 这类思考模型会显示「思考中」折叠块）
- 对话和设置存在浏览器 localStorage 里
- PWA：manifest + Service Worker，可全屏 standalone 运行

运行
----
    pip install flask
    python app.py

然后浏览器打开 http://127.0.0.1:5000

环境变量：PORT（默认 5000）、HOST（默认 127.0.0.1）
"""

import base64
import json
import os
import hmac
import ipaddress
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request

from flask import Flask, Response, jsonify, request, stream_with_context

app = Flask(__name__)
app.json.ensure_ascii = False
# 带图片的请求会大一些，给个上限，超过直接 413
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024

IMAGE_PART_LIMIT = 8 * 1024 * 1024  # 单张 dataURL 上限（约 6MB 原图）



def _clean_content(content, allow_image):
    """把消息内容收敛成两种安全形态：纯字符串，或 [{type:text}, {type:image_url}]"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None

    parts = []
    img_bytes = 0
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            text = part["text"]
            if text:
                parts.append({"type": "text", "text": text})
        elif kind == "image_url" and allow_image:
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str):
                continue
            if not url.startswith("data:image/"):
                continue
            if len(url) > IMAGE_PART_LIMIT:
                raise ValueError("图片太大，换小一点的")
            img_bytes += len(url)
            if img_bytes > 24 * 1024 * 1024:
                raise ValueError("一次贴的图片太多了")
            parts.append({"type": "image_url", "image_url": {"url": url}})

    return parts or None

PORT = int(os.environ.get("PORT", "5000"))
HOST = os.environ.get("HOST", "127.0.0.1")
VERSION = "2.0"

# ---------------------------------------------------------------------------
# 访问口令：/api/* 必须带 X-Auth-Token，否则谁都能拿它当免费代理
# ---------------------------------------------------------------------------

TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".chat_token")
AUTH_HEADER = "X-Auth-Token"


def _load_token():
    env_token = str(os.environ.get("CHAT_TOKEN") or "").strip()
    if env_token:
        return env_token, "环境变量 CHAT_TOKEN"
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            saved = fh.read().strip()
        if saved:
            return saved, TOKEN_FILE
    except OSError:
        pass
    new_token = "".join(secrets.choice("23456789abcdefghjkmnpqrstuvwxyz") for _ in range(10))
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as fh:
            fh.write(new_token)
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return new_token, TOKEN_FILE


ACCESS_TOKEN, TOKEN_SOURCE = _load_token()

# urllib 的 timeout 是单个数字（不是 requests 的 (connect, read) 元组），
# 它是 socket 级超时：连不上 120 秒就放弃，流式中途卡 120 秒也会断
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "120"))

# Ollama 这种跑在本机的，允许直连
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _token_ok():
    got = str(request.headers.get(AUTH_HEADER) or "")
    if not got:
        return False
    return hmac.compare_digest(got, ACCESS_TOKEN)


@app.before_request
def _guard_api():
    if request.method == "POST" and request.path in ("/api/chat", "/api/models", "/api/search"):
        if not _token_ok():
            return (
                jsonify(
                    error="访问口令不对。口令在服务器启动时打印，也保存在 app.py 同目录的 .chat_token 里"
                ),
                401,
            )
    return None


# ---------------------------------------------------------------------------
# PWA 配置
# ---------------------------------------------------------------------------

MANIFEST = {
    "name": "吃白饭的大肥鱼",
    "short_name": "大肥鱼",
    "description": "接任意 OpenAI 兼容接口的聊天应用",
    "lang": "zh-CN",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#000000",
    "theme_color": "#000000",
    "icons": [
        {
            "src": "/icon-192.png",
            "sizes": "192x192",
            "type": "image/png",
            "purpose": "any",
        },
        {
            "src": "/icon-512.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "any maskable",
        },
    ],
}

SW_JS = r"""/* API 聊天 · Service Worker
 * 只缓存界面资源；接口请求一律走网络，断网时界面还能打开。
 */
const CACHE = 'api-chat-v13';
const ASSETS = ['/', '/manifest.json', '/icon-192.png', '/icon-512.png'];

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(ASSETS)).catch(() => {})
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;

  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response && response.ok) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(request, copy)).catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(request))
  );
});
"""

ICON_192_B64 = "iVBORw0KGgoAAAANSUhEUgAAAMAAAADABAMAAACg8nE0AAAAMFBMVEUQEBhbbvX///8aHTc1PoZXauwpL2Lz9P9qfPZGU7ff4v5RYdeDkfiapfm0vfvK0PxeGZTbAAAACXBIWXMAAAsTAAALEwEAmpwYAAAEp0lEQVR42u1bvU9TURRv0trEMF2h0NpW411KmiIlgIlhaQMhMS40JibGpURkp5MxCqmLi1+N+gfQBWKCgah/ACwaowMsOBgNToQoxk4OKLb1UXj3fZ1zXk/CcH+LMHh+3PN1zz3nvEBAQ0NDQ0NDQ0Pj+GFwempsbHx6kEf6hUtvhIHrz260XfzUc2HCtfG2ih9SxDcpRtsmPnhZ2OJ1tj3ywxXhgFixLepZEY6It0FNQwXhgsgor3z/DCEP+XWGnC/7rghPxH1YOlgRAMTo3npTgHCVKv+iAOIpnwF8mSEvwOiiyD8pEHhC8KAVDEEc70kjAoVX6AMUcAQR7BGGBRJXeA+APgL6AMgj4A+APMKIIADjSBUKQZwpiCnhnKcRgDNSmCZfRIqcJsaYuUIliPnUUOLLz/39vz/eOTMU/UTxwx1pYO572Vc022oo+lUeQfqTDx3ZaihRk2b8oeuow05+VaqYtVXTMi3KbOQ7MHSREmm0JiWQAZBSQ9b/tSntcdfmCDmCkz6WTvhNcVSLCaJVR4LUOsEIFhO8lc44jzeCxQRJ6YZFtBEsUbDhSpAqYyNhEnUAKe+oBN3IRLTmQZBaxaWjoOpCJYk9QhZl49Ne8q1WyKFsXPMkkPMoKw8oWc5bvuxXCDoxcXwfQCDXMbGsONE3CMEtjBsV0Bqy6CiCuC7PggjkKvzaDOGizN6PcvCqtwYjyMBr4BPmMIbJV40wAQ6DM0ACWQYHwiQyT9hGQjc4ztagBPPgSKvgw6yBXnCkmfsTVShBBvxWMweyqdxdMH54YdwQtxec7v4I9Lo5mijOl8X75g/bIlkyiq5NJz/NAgmSZj9p1kcZI8U2bspE67ZLQwnCTmHQf+BUW8bJ+kwFRwqajMJOYZA5+L0ZUvW/fKbxb49Pgp5DgnPGiVIHKWre/BdACUJOBL3uBCloOjUTnKKqCEpwD2zktG8CnJtSCFCBRiFwTxV9UIKwk5FxdyYhDlDpmhLJHpiBEgQpVVEdv2jZFHznq9VpFnjhJCWtqohAr0xoWaSGQRx86ZeABH3w8jpPqRxVJ+oCF14bQIIt+EN2wDlXwJ+BneDiFxgIasNiAly+wx446hPKtXxXHiBVSpi5PkDCAm/lNKrzWMCnu16BeAQqkZakaCiGeYjX8A99j4f4APqlr7YqPFoJHQKpI2zLS23nVLFB4NXOURtSJfQBPBpSiht5xvIiusM/ibo109YDdKPamj24RA1pa4YwL2VSd7wAfyn3k/r7ebAT2bTGIc3xYagTpbZoc6gQ0IlS9oOoHGrE0nKivUdqSKfXyVPrvMWJGlOzxI5J/lKZPpDtUJ1o7n/T78FOy+QvHaeNy7hBXcn8x0Y/7taHmbufyz6HmRWTE+21fxw7fMSJ0tsMqw/hQyeaXcUNlIu4gfXaUpllYN0auX/gGrlTlwagGuJfe+Bf3GBfPeFfnmFf/2FfYOJfwWJfIuNfg2Nf5AMus/pZauVepgTvy5LXQfkXWuFKIq7k8i8V869Fsy9286+m8y/X838eUNeSix3iuUDg+H+iwf+RCf9nMgH+D30C/J8qBfg/ttLQ0NDQ0NDQ0PCFf/XZad8dKZyDAAAAAElFTkSuQmCC"
ICON_512_B64 = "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"

# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="theme-color" content="#000000">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="吃白饭的大肥鱼">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon-192.png" type="image/png">
<link rel="apple-touch-icon" href="/icon-192.png">
<title>吃白饭的大肥鱼</title>
<style>
:root {
  color-scheme: dark;
  --bg: #000000;
  --panel: #0c0c11;
  --bar: rgba(0, 0, 0, 0.72);
  --bar-2: rgba(14, 14, 20, 0.94);
  --sheet-bg: #0d0d13;
  --toast-bg: rgba(24, 24, 33, 0.97);
  --scrim: rgba(0, 0, 0, 0.68);
  --code-bg: #07070b;
  --surface-2: #1c1c26;
  --line: #1f1f29;
  --line-2: #2d2d3a;
  --text: #eef0f7;
  --text-strong: #ffffff;
  --muted: #8b90a2;
  --dim: #5d6172;
  --accent: #5b8cff;
  --accent-2: #a06bff;
  --accent-ink: #a9b8ff;
  --link: #86a8ff;
  --link-line: rgba(134, 168, 255, 0.3);
  --quote-ink: #b9c3d6;
  --inline-ink: #d6e2ff;
  --code-ink: #cfe0ff;
  --danger: #ff6b6b;
  --danger-ink: #ffb3b3;
  --danger-bg: rgba(255, 107, 107, 0.08);
  --ov-1: rgba(255, 255, 255, 0.032);
  --ov-2: rgba(255, 255, 255, 0.06);
  --ov-3: rgba(255, 255, 255, 0.08);
  --ov-4: rgba(255, 255, 255, 0.10);
  --ov-5: rgba(255, 255, 255, 0.03);
  --hair: rgba(255, 255, 255, 0.06);
  --hair-2: rgba(255, 255, 255, 0.08);
  --hair-3: rgba(255, 255, 255, 0.13);
  --phi: rgba(0, 0, 0, 0.22);
  --shadow: rgba(0, 0, 0, 0.5);
  --shadow-lg: rgba(0, 0, 0, 0.55);
  --glow-a: rgba(91, 140, 255, 0.16);
  --glow-b: rgba(160, 107, 255, 0.12);
  --font: -apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC",
    "Noto Sans CJK SC", "Microsoft YaHei", system-ui, sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --read: 1;
}

:root[data-theme="light"] {
  color-scheme: light;
  --bg: #ffffff;
  --panel: #ffffff;
  --bar: rgba(255, 255, 255, 0.82);
  --bar-2: rgba(255, 255, 255, 0.97);
  --sheet-bg: #ffffff;
  --toast-bg: rgba(252, 252, 254, 0.98);
  --scrim: rgba(18, 22, 34, 0.34);
  --code-bg: #f5f6f9;
  --surface-2: #eceff5;
  --line: #e4e7ee;
  --line-2: #d2d6e0;
  --text: #14161c;
  --text-strong: #000000;
  --muted: #5f6675;
  --dim: #98a0ad;
  --accent-ink: #2b4ad0;
  --link: #2456d8;
  --link-line: rgba(36, 86, 216, 0.24);
  --quote-ink: #4a5261;
  --inline-ink: #253b66;
  --code-ink: #1b2434;
  --danger-ink: #c62d2d;
  --danger-bg: rgba(214, 52, 52, 0.08);
  --ov-1: rgba(17, 20, 30, 0.035);
  --ov-2: rgba(17, 20, 30, 0.055);
  --ov-3: rgba(17, 20, 30, 0.075);
  --ov-4: rgba(17, 20, 30, 0.10);
  --ov-5: rgba(17, 20, 30, 0.028);
  --hair: rgba(17, 20, 30, 0.07);
  --hair-2: rgba(17, 20, 30, 0.09);
  --hair-3: rgba(17, 20, 30, 0.15);
  --phi: rgba(17, 20, 30, 0.04);
  --shadow: rgba(17, 20, 30, 0.12);
  --shadow-lg: rgba(17, 20, 30, 0.18);
  --glow-a: rgba(91, 140, 255, 0.10);
  --glow-b: rgba(160, 107, 255, 0.07);
}

* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
[hidden] { display: none !important; }

/* 隐藏系统滚动条 */
::-webkit-scrollbar { width: 0; height: 0; display: none; }
* { scrollbar-width: none; -ms-overflow-style: none; }

html, body {
  margin: 0;
  height: 100%;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font);
  font-size: 15px;
  line-height: 1.6;
  overflow: hidden;
  overscroll-behavior: none;
  -webkit-font-smoothing: antialiased;
}

body::before {
  content: "";
  position: fixed;
  inset: 0;
  pointer-events: none;
  background:
    radial-gradient(620px 420px at 18% -8%, var(--glow-a), transparent 62%),
    radial-gradient(520px 400px at 100% 6%, var(--glow-b), transparent 62%);
}

button, input, textarea { font: inherit; color: inherit; }
button { cursor: pointer; border: 0; background: none; }

.app {
  position: relative;
  z-index: 1;
  display: flex;
  flex-direction: column;
  height: 100vh;
  height: 100dvh;
}

/* ---------- 顶栏（留出刘海安全区） ---------- */
.topbar {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: calc(12px + env(safe-area-inset-top)) 16px 12px;
  border-bottom: 1px solid var(--hair);
  background: var(--bar);
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
  z-index: 5;
}

.logo {
  flex: 0 0 34px;
  width: 34px;
  height: 34px;
  border-radius: 11px;
  display: grid;
  place-items: center;
  color: #fff;
  background: linear-gradient(135deg, #3f6df0, #8a5cff);
  box-shadow: 0 6px 16px rgba(80, 90, 255, 0.3);
}
.logo svg { width: 18px; height: 18px; }

.head-text { flex: 1; min-width: 0; display: flex; align-items: center; gap: 8px; }
.head-text h1 {
  margin: 0;
  flex: 0 0 auto;
  font-size: 15px;
  font-weight: 650;
  letter-spacing: 0.2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.badge {
  flex: 0 1 auto;
  min-width: 0;
  max-width: 110px;
  padding: 2px 7px;
  border-radius: 99px;
  border: 1px solid rgba(91, 140, 255, 0.24);
  background: rgba(91, 140, 255, 0.1);
  color: var(--accent-ink);
  font-family: var(--mono);
  font-size: 9.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
@media (max-width: 440px) {
  .ver { display: none; }
  .head-text h1 { font-size: 14.5px; }
}
@media (max-width: 380px) {
  .badge { display: none; }
}

.icon {
  flex: 0 0 34px;
  width: 34px;
  height: 34px;
  display: grid;
  place-items: center;
  border-radius: 9px;
  color: var(--muted);
  transition: background 0.15s ease, color 0.15s ease;
}
.icon svg { width: 17px; height: 17px; }
.icon:hover { background: var(--ov-2); color: var(--text); }
.icon:active { background: var(--ov-4); }

/* ---------- 消息区 ---------- */
.chat { position: relative; flex: 1; min-height: 0; }

.messages {
  position: absolute;
  inset: 0;
  overflow-y: auto;
  -webkit-overflow-scrolling: touch;
  padding: 18px 14px 6px;
  overscroll-behavior: contain;
}

.msg {
  display: flex;
  gap: 10px;
  max-width: 760px;
  margin: 0 auto 16px;
}
.msg:last-child { animation: rise 0.25s ease both; }
@keyframes rise {
  from { opacity: 0; transform: translateY(5px); }
  to { opacity: 1; transform: none; }
}

.msg.user { justify-content: flex-end; }
.bubble { min-width: 0; max-width: 100%; }

.msg.user .bubble {
  max-width: 82%;
  padding: 9px 14px;
  border-radius: 16px 16px 5px 16px;
  color: #fff;
  background: linear-gradient(135deg, #3b68ea, #7a4df2);
  box-shadow: 0 8px 22px rgba(55, 80, 220, 0.22);
}

.msg.assistant .bubble {
  flex: 1;
  padding: 11px 14px;
  border: 1px solid var(--hair-2);
  border-radius: 5px 16px 16px 16px;
  background: var(--ov-1);
}

.avatar {
  flex: 0 0 28px;
  width: 28px;
  height: 28px;
  margin-top: 3px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.3px;
  color: #fff;
  background: linear-gradient(135deg, #3f6df0, #8a5cff);
  box-shadow: 0 4px 12px rgba(80, 90, 255, 0.25);
  user-select: none;
}

.utext { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: calc(15px * var(--read)); line-height: 1.65; }

/* 思考过程 */
.reasoning {
  margin: 0 0 8px;
  border: 1px dashed var(--hair-3);
  border-radius: 10px;
  background: var(--phi);
  overflow: hidden;
}
.reasoning summary {
  padding: 7px 11px;
  list-style: none;
  color: var(--muted);
  font-size: 11.5px;
  cursor: pointer;
}
.reasoning summary::-webkit-details-marker { display: none; }
.reasoning .r-body {
  padding: 0 11px 9px;
  max-height: 220px;
  overflow-y: auto;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}

/* Markdown */
.md { font-size: calc(15px * var(--read)); line-height: 1.72; word-break: break-word; }
.md > *:first-child { margin-top: 0 !important; }
.md > *:last-child { margin-bottom: 0 !important; }
.md p { margin: 0 0 9px; }
.md h1, .md h2, .md h3, .md h4, .md h5, .md h6 { margin: 16px 0 7px; line-height: 1.4; font-weight: 650; }
.md h1 { font-size: 1.34em; }
.md h2 { font-size: 1.2em; }
.md h3 { font-size: 1.1em; }
.md h4, .md h5, .md h6 { font-size: 1.03em; }
.md ul, .md ol { margin: 0 0 9px; padding-left: 21px; }
.md li { margin: 2px 0; }
.md blockquote {
  margin: 9px 0;
  padding: 6px 12px;
  border-left: 3px solid rgba(91, 140, 255, 0.6);
  border-radius: 0 8px 8px 0;
  background: rgba(91, 140, 255, 0.07);
  color: var(--quote-ink);
}
.md blockquote p:last-child { margin-bottom: 0; }
.md hr { margin: 15px 0; border: 0; border-top: 1px solid var(--line); }
.md a { color: var(--link); text-decoration: none; border-bottom: 1px solid var(--link-line); }
.md strong { color: var(--text-strong); font-weight: 650; }
.md del { color: var(--dim); }
.md code {
  padding: 1px 5px;
  border-radius: 5px;
  background: var(--surface-2);
  color: var(--inline-ink);
  font-family: var(--mono);
  font-size: 0.87em;
}

.tbl { margin: 10px 0; overflow-x: auto; border: 1px solid var(--line); border-radius: 10px; -webkit-overflow-scrolling: touch; }
.tbl table { border-collapse: collapse; width: 100%; min-width: 100%; font-size: calc(13.5px * var(--read)); }
.tbl th, .tbl td { padding: 7px 11px; border-bottom: 1px solid var(--line); text-align: left; white-space: nowrap; }
.tbl th { background: var(--ov-3); font-weight: 650; color: var(--text-strong); }
.tbl tr:last-child td { border-bottom: 0; }
.tbl td { color: var(--text); }

.meta {
  margin-top: 7px;
  font-size: 11px;
  color: var(--dim);
  font-variant-numeric: tabular-nums;
}

.seg { display: flex; gap: 6px; }
.seg button {
  flex: 1;
  height: 34px;
  border: 1px solid var(--line);
  border-radius: 9px;
  background: var(--ov-5);
  color: var(--muted);
  font-size: 13px;
}
.seg button.on { border-color: rgba(91, 140, 255, 0.5); background: rgba(91, 140, 255, 0.13); color: var(--accent-ink); }

.code { margin: 10px 0; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; background: var(--code-bg); }
.code-h {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 10px;
  border-bottom: 1px solid var(--line);
  background: var(--ov-5);
  color: var(--dim);
  font-family: var(--mono);
  font-size: 10.5px;
}
.copy { padding: 2px 5px; border-radius: 4px; color: var(--dim); font-size: 10.5px; }
.copy:hover { color: var(--text); background: var(--ov-3); }
.code pre {
  margin: 0;
  padding: 10px 12px;
  overflow-x: auto;
  color: var(--code-ink);
  font-family: var(--mono);
  font-size: 12.4px;
  line-height: 1.6;
  tab-size: 2;
}
.code pre code { padding: 0; background: none; color: inherit; font-size: inherit; }

.dots { display: inline-flex; gap: 5px; padding: 4px 0; }
.dots i {
  width: 6px; height: 6px; border-radius: 50%;
  background: var(--muted);
  animation: bounce 1.2s infinite ease-in-out;
}
.dots i:nth-child(2) { animation-delay: 0.15s; }
.dots i:nth-child(3) { animation-delay: 0.3s; }
@keyframes bounce {
  0%, 60%, 100% { transform: translateY(0); opacity: 0.4; }
  30% { transform: translateY(-4px); opacity: 1; }
}

.caret {
  display: inline-block;
  width: 7px;
  height: 15px;
  margin-left: 2px;
  vertical-align: -2px;
  border-radius: 2px;
  background: linear-gradient(180deg, #6f9bff, #a06bff);
  animation: blink 1s steps(2, start) infinite;
}
@keyframes blink { 50% { opacity: 0; } }

.err {
  margin-top: 9px;
  padding: 8px 11px;
  border: 1px solid rgba(255, 107, 107, 0.3);
  border-radius: 9px;
  background: var(--danger-bg);
  color: var(--danger-ink);
  font-size: 12.5px;
  line-height: 1.55;
  word-break: break-word;
}

/* 空状态 */
.empty {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 24px;
  text-align: center;
}
.empty[hidden] { display: none; }
.orb {
  width: 76px;
  height: 76px;
  border-radius: 50%;
  background:
    radial-gradient(circle at 32% 28%, rgba(255, 255, 255, 0.9), transparent 34%),
    radial-gradient(circle at 70% 74%, #a06bff, transparent 60%),
    linear-gradient(135deg, #3f6df0, #7a4bff);
  box-shadow: 0 16px 46px rgba(80, 90, 255, 0.35), inset 0 0 30px rgba(255, 255, 255, 0.12);
  animation: float 6s ease-in-out infinite;
}
@keyframes float {
  0%, 100% { transform: translateY(0); }
  50% { transform: translateY(-7px); }
}
.empty h2 { margin: 18px 0 5px; font-size: 20px; font-weight: 650; }
.empty p { margin: 0 0 20px; color: var(--muted); font-size: 13px; }

.chips { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; max-width: 420px; }
.chips button {
  padding: 8px 13px;
  border: 1px solid var(--line);
  border-radius: 99px;
  background: var(--ov-5);
  color: var(--muted);
  font-size: 12.5px;
  transition: border-color 0.15s ease, color 0.15s ease, background 0.15s ease;
}
.chips button:hover { border-color: rgba(91, 140, 255, 0.5); color: var(--text); background: rgba(91, 140, 255, 0.08); }

/* ---------- 输入区（留出底部安全区） ---------- */
.composer-wrap {
  position: relative;
  z-index: 3;
  padding: 6px 12px calc(20px + env(safe-area-inset-bottom));
  background: linear-gradient(to top, var(--bg) 58%, transparent);
}

.composer {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  max-width: 760px;
  margin: 0 auto;
  padding: 6px 6px 6px 14px;
  border: 1px solid var(--line);
  border-radius: 22px;
  background: var(--bar-2);
  box-shadow: 0 12px 34px var(--shadow);
  transition: border-color 0.18s ease, box-shadow 0.18s ease;
}
.composer:focus-within {
  border-color: rgba(91, 140, 255, 0.55);
  box-shadow: 0 0 0 3px rgba(91, 140, 255, 0.1), 0 12px 34px var(--shadow);
}

#input {
  flex: 1;
  min-width: 0;
  max-height: 130px;
  padding: 9px 0;
  border: 0;
  outline: 0;
  resize: none;
  background: transparent;
  color: var(--text);
  font-size: 15px;
  line-height: 1.5;
}
#input::placeholder { color: var(--dim); }

.send {
  flex: 0 0 38px;
  width: 38px;
  height: 38px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  color: #fff;
  background: linear-gradient(135deg, #3f6df0, #8a5cff);
  box-shadow: 0 6px 16px rgba(70, 90, 240, 0.35);
  transition: transform 0.15s ease, opacity 0.15s ease;
}
.send svg { width: 18px; height: 18px; }
.send:active { transform: scale(0.94); }
.send:disabled { opacity: 0.35; cursor: default; }
.send.stop {
  background: var(--surface-2);
  color: var(--text);
  border: 1px solid var(--line-2);
  box-shadow: none;
}

/* ---------- 设置弹窗 ---------- */
.modal {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 0;
  background: var(--scrim);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
}
.modal[hidden] { display: none; }

.sheet {
  width: 100%;
  max-width: 520px;
  max-height: 92dvh;
  overflow-y: auto;
  padding: 18px 16px calc(16px + env(safe-area-inset-bottom));
  border: 1px solid var(--line);
  border-bottom: 0;
  border-radius: 20px 20px 0 0;
  background: var(--sheet-bg);
  box-shadow: 0 -20px 60px var(--shadow-lg);
  animation: up 0.24s cubic-bezier(0.22, 0.8, 0.35, 1);
}
@keyframes up { from { transform: translateY(30px); opacity: 0.4; } }

.sheet h2 { margin: 0 0 3px; font-size: 17px; font-weight: 650; }
.sheet .sub { margin: 0 0 14px; color: var(--dim); font-size: 11.5px; }

.presets { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
.presets button {
  padding: 5px 11px;
  border: 1px solid var(--line);
  border-radius: 99px;
  color: var(--muted);
  font-size: 11.5px;
}
.presets button:hover { border-color: rgba(91, 140, 255, 0.5); color: var(--text); }

.field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 12px; }
.field > span { color: var(--muted); font-size: 12px; }
.field input, .field textarea {
  width: 100%;
  padding: 9px 11px;
  border: 1px solid var(--line);
  border-radius: 9px;
  outline: 0;
  background: var(--code-bg);
  color: var(--text);
  font-size: 13.5px;
}
.field textarea { resize: vertical; min-height: 60px; line-height: 1.55; font-family: var(--font); }
.field select {
  width: 100%;
  padding: 9px 11px;
  border: 1px solid var(--line);
  border-radius: 9px;
  outline: 0;
  background: var(--code-bg);
  color: var(--text);
  font-size: 13.5px;
  font-family: var(--font);
  -webkit-appearance: none;
  appearance: none;
  background-image: linear-gradient(45deg, transparent 50%, var(--muted) 50%),
    linear-gradient(135deg, var(--muted) 50%, transparent 50%);
  background-position: calc(100% - 16px) 51%, calc(100% - 11px) 51%;
  background-size: 5px 5px, 5px 5px;
  background-repeat: no-repeat;
}
.field select:focus { border-color: rgba(91, 140, 255, 0.6); }
.field input:focus, .field textarea:focus { border-color: rgba(91, 140, 255, 0.6); }
.field input::placeholder, .field textarea::placeholder { color: var(--dim); }

.sheet-foot { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
.btn {
  padding: 9px 18px;
  border: 1px solid var(--line);
  border-radius: 9px;
  color: var(--muted);
  font-size: 13px;
}
.btn.primary {
  border: 0;
  color: #fff;
  background: linear-gradient(135deg, #3f6df0, #8a5cff);
  box-shadow: 0 6px 16px rgba(70, 90, 240, 0.3);
}

.install-tip { margin: 14px 0 0; color: var(--dim); font-size: 11px; line-height: 1.55; text-align: center; }

/* ---------- v1.1：厂商切换 / 模型拉取 / DeepSeek 风格 ---------- */
.ver {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--ov-2);
  color: var(--dim);
  font-family: var(--mono);
  font-size: 10px;
}

.row { display: flex; gap: 8px; }
.row input { flex: 1; min-width: 0; }

.mini {
  flex: 0 0 auto;
  padding: 0 13px;
  border: 1px solid rgba(77, 107, 254, 0.42);
  border-radius: 9px;
  color: var(--accent-ink);
  background: rgba(77, 107, 254, 0.1);
  font-size: 12.5px;
  white-space: nowrap;
  transition: background 0.15s ease, opacity 0.15s ease;
}
.mini:hover { background: rgba(77, 107, 254, 0.18); }
.mini:disabled { opacity: 0.45; cursor: default; }

.model-status {
  min-height: 15px;
  color: var(--dim);
  font-size: 11px;
  line-height: 1.45;
  word-break: break-all;
}

.presets button.on {
  border-color: rgba(77, 107, 254, 0.62);
  color: var(--text-strong);
  background: rgba(77, 107, 254, 0.16);
}

/* DeepSeek 客户端那种感觉：助手回答不套气泡，文字直接铺开 */
.msg.assistant .bubble {
  padding-left: 0;
  padding-right: 0;
  border-color: transparent;
  background: transparent;
}
.msg.assistant .avatar { background: #4d6bfe; }
.send { background: #4d6bfe; box-shadow: 0 6px 16px rgba(77, 107, 254, 0.3); }
.msg.user .bubble { background: #4d6bfe; }

/* ---------- Toast ---------- */
.exp-row { display: flex; gap: 8px; margin: 4px 0 10px; }
.exp-row .btn { flex: 1; }

.toast {
  position: fixed;
  left: 50%;
  bottom: calc(140px + env(safe-area-inset-bottom));
  transform: translate(-50%, 10px);
  z-index: 60;
  max-width: 86vw;
  padding: 9px 16px;
  border: 1px solid var(--line-2);
  border-radius: 99px;
  background: var(--toast-bg);
  color: var(--text);
  font-size: 12.5px;
  box-shadow: 0 12px 30px var(--shadow);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s ease, transform 0.2s ease;
}
.toast.show { opacity: 1; transform: translate(-50%, 0); }

/* ---------- v1.3：白天 / 黑夜 ---------- */
.ico-sun { display: none; }
:root[data-theme="dark"] .ico-sun { display: block; }
:root[data-theme="dark"] .ico-moon { display: none; }
:root[data-theme="light"] .ico-sun { display: none; }
:root[data-theme="light"] .ico-moon { display: block; }

/* 主题切换：新旧两帧叠一起，用圆形从按钮处揭新帧，交界处文字当场换色 */
::view-transition-old(root),
::view-transition-new(root) {
  animation: none;
  mix-blend-mode: normal;
}
::view-transition-old(root) { z-index: 1; }
::view-transition-new(root) {
  z-index: 2;
  /* 首帧先裁成 0，避免动画开始前闪一下整屏新色 */
  clip-path: circle(0px at var(--vt-x, 50%) var(--vt-y, 50%));
  -webkit-clip-path: circle(0px at var(--vt-x, 50%) var(--vt-y, 50%));
}

/* ---------- v1.8：联网搜索 ---------- */
.tool.on {
  color: var(--accent-ink);
  border-color: rgba(91, 140, 255, 0.45);
  background: rgba(91, 140, 255, 0.12);
}
.tool.on svg { animation: webPulse 2.4s ease-in-out infinite; }
@keyframes webPulse { 0%,100% { opacity: 1; } 50% { opacity: .55; } }

.srch-state {
  display: flex;
  align-items: center;
  gap: 7px;
  margin: 2px 0 8px;
  font-size: 12.5px;
  color: var(--muted);
}
.srch-state i {
  width: 6px; height: 6px; border-radius: 50%;
  background: var(--accent);
  animation: srchBlink 1.1s ease-in-out infinite;
}
@keyframes srchBlink { 0%,100% { opacity: .25; } 50% { opacity: 1; } }

.sources {
  margin-top: 10px;
  padding-top: 9px;
  border-top: 1px solid var(--hair-2);
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.sources .src-title {
  font-size: 11.5px;
  color: var(--muted);
  letter-spacing: .02em;
}
.sources a {
  display: flex;
  gap: 6px;
  font-size: 12.5px;
  line-height: 1.45;
  color: var(--accent-ink);
  text-decoration: none;
  opacity: .9;
}
.sources a:hover { text-decoration: underline; }
.sources a span.n {
  flex: 0 0 auto;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.sources a em {
  flex: 1;
  font-style: normal;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ---------- v1.5：图片附件 ---------- */
/* 输入框下面那排小按钮（附件 / 联网搜索） */
.tools {
  display: flex;
  gap: 8px;
  max-width: 760px;
  margin: 9px auto 0;
  padding: 0 3px;
}
.tool {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 33px;
  padding: 0 13px;
  border: 1px solid var(--line);
  border-radius: 99px;
  background: var(--ov-5);
  color: var(--muted);
  font-size: 12.5px;
  transition: color .15s ease, border-color .15s ease, background .15s ease;
}
.tool svg { width: 15px; height: 15px; flex: 0 0 15px; }
.tool:active { transform: scale(0.97); }
.tool:hover { color: var(--text); border-color: var(--line-2); }

.attach-strip {
  display: flex;
  gap: 8px;
  max-width: 760px;
  margin: 0 auto 7px;
  padding: 1px;
  overflow-x: auto;
}
.thumb {
  position: relative;
  flex: 0 0 auto;
  width: 54px;
  height: 54px;
  border: 1px solid var(--line);
  border-radius: 9px;
  overflow: hidden;
  background: var(--surface-2);
}
.thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.thumb button {
  position: absolute;
  top: 2px;
  right: 2px;
  width: 18px;
  height: 18px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.6);
  color: #fff;
  font-size: 12px;
  line-height: 1;
}

.uimgs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 7px; }
.uimgs img {
  display: block;
  max-width: 178px;
  max-height: 178px;
  border-radius: 12px;
  border: 1px solid var(--hair-2);
  background: var(--surface-2);
}

/* ---------- v1.4：多会话 / 重新生成 / 编辑重发 ---------- */
.msg-acts { display: flex; gap: 12px; margin-top: 7px; }
.msg.user .msg-acts { justify-content: flex-end; }
.msg-acts button {
  padding: 2px 0;
  color: var(--muted);
  font-size: 11.5px;
  opacity: 0.75;
}
.msg-acts button:hover { color: var(--accent-ink); opacity: 1; }
.msg.user { flex-wrap: wrap; }
.msg.user.media { flex-direction: column; align-items: flex-end; }
.msg.user.media .uimgs { justify-content: flex-end; margin-bottom: 6px; }
.msg.user .msg-acts.under { width: 100%; justify-content: flex-end; margin-top: 2px; margin-bottom: 0; }

.editbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  max-width: 760px;
  margin: 0 auto 6px;
  padding: 7px 12px;
  border: 1px solid rgba(77, 107, 254, 0.35);
  border-radius: 10px;
  background: rgba(77, 107, 254, 0.09);
  color: var(--muted);
  font-size: 11.5px;
}
.editbar button { color: var(--accent-ink); font-size: 11.5px; white-space: nowrap; }

.cv-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
  max-height: 46vh;
  overflow-y: auto;
  margin: 10px 0 4px;
  padding-right: 2px;
}
.cv {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 8px 8px 8px 12px;
  border: 1px solid var(--line);
  border-radius: 11px;
  background: var(--ov-1);
}
.cv.on { border-color: rgba(77, 107, 254, 0.5); background: rgba(77, 107, 254, 0.09); }
.cv-main { flex: 1; min-width: 0; padding: 2px 0; text-align: left; }
.cv-t { display: block; font-size: 13.5px; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cv-m { display: block; margin-top: 2px; color: var(--dim); font-size: 10.5px; font-family: var(--mono); }
.cv-btn {
  flex: 0 0 30px;
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border-radius: 8px;
  color: var(--muted);
  font-size: 15px;
  line-height: 1;
}
.cv-btn:hover { background: var(--ov-2); color: var(--text); }

@media (max-width: 639px) {
  /* iOS 上输入框小于 16px 会在聚焦时自动放大页面 */
  #input, .field input, .field textarea { font-size: 16px; }
}

@media (min-width: 640px) {
  .modal { align-items: center; padding: 20px; }
  .sheet { border: 1px solid var(--line-2); border-radius: 18px; padding-bottom: 18px; }
  .messages { padding: 22px 22px 8px; }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation-duration: 0.001ms !important; transition-duration: 0.001ms !important; }
}
</style>
<script>
/* 首帧就定好主题，避免白屏闪一下 */
(function () {
  try {
    var t = localStorage.getItem('flask-chat-theme');
    if (t !== 'light' && t !== 'dark') {
      t = (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
    }
    document.documentElement.setAttribute('data-theme', t);
  } catch (e) {
    document.documentElement.setAttribute('data-theme', 'dark');
  }
})();
</script>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="logo" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
        <path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 9.6 9.6 0 0 1-3.9-.8L3 21l1.9-4.6A8.3 8.3 0 0 1 3.6 11 8.4 8.4 0 0 1 12 2.6a8.4 8.4 0 0 1 9 8.9Z"/>
      </svg>
    </div>
    <div class="head-text">
      <h1>吃白饭的大肥鱼</h1>
      <span class="badge" id="modelBadge">deepseek-chat</span>
      <span class="ver">v1.5</span>
    </div>
    <button class="icon" id="themeBtn" type="button" aria-label="切换白天/黑夜" title="切换白天/黑夜">
      <svg class="ico-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="4.2"/>
        <path d="M12 2.4v2.2M12 19.4v2.2M2.4 12h2.2M19.4 12h2.2M5.2 5.2l1.6 1.6M17.2 17.2l1.6 1.6M18.8 5.2l-1.6 1.6M6.8 17.2l-1.6 1.6"/>
      </svg>
      <svg class="ico-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path d="M20.6 13.4A8.6 8.6 0 0 1 10.6 3.4a6.9 6.9 0 1 0 10 10Z"/>
      </svg>
    </button>
    <button class="icon" id="convosBtn" type="button" aria-label="对话列表" title="对话列表">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path d="M9 6h12M9 12h12M9 18h12M4 6h.01M4 12h.01M4 18h.01"/>
      </svg>
    </button>
    <button class="icon" id="settingsBtn" type="button" aria-label="设置" title="设置">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <circle cx="12" cy="12" r="3"/>
        <path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1 1.55V21a2 2 0 1 1-4 0v-.09a1.7 1.7 0 0 0-1.1-1.55 1.7 1.7 0 0 0-1.88.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.55-1H3a2 2 0 1 1 0-4h.09a1.7 1.7 0 0 0 1.55-1.1 1.7 1.7 0 0 0-.34-1.88l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.7 1.7 0 0 0 1.87.34H9a1.7 1.7 0 0 0 1-1.55V3a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1 1.55 1.7 1.7 0 0 0 1.88-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.7 1.7 0 0 0-.34 1.87V9a1.7 1.7 0 0 0 1.55 1H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.51 1Z"/>
      </svg>
    </button>
  </header>

  <div class="chat">
    <main class="messages" id="messages" aria-live="polite"></main>
    <div class="empty" id="empty">
      <div class="orb" aria-hidden="true"></div>
      <h2>想聊点什么？</h2>
      <p>填好 API Key 就能开始</p>
      <div class="chips" id="chips">
        <button type="button">用三句话解释什么是 PWA</button>
        <button type="button">帮我写一个周末计划</button>
        <button type="button">讲个冷笑话</button>
      </div>
    </div>
  </div>

  <footer class="composer-wrap">
    <div class="editbar" id="editBar" hidden>
      <span>正在编辑历史消息，发送后会替换它后面全部内容</span>
      <button type="button" id="editCancel">取消</button>
    </div>
    <div class="attach-strip" id="attachStrip" hidden></div>
    <div class="composer">
      <textarea id="input" rows="1" placeholder="说点什么…" enterkeyhint="send" aria-label="输入消息"></textarea>
      <button class="send" id="sendBtn" type="button" aria-label="发送">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 19V5M5 12l7-7 7 7"/>
        </svg>
      </button>
      <button class="send stop" id="stopBtn" type="button" aria-label="停止生成" hidden>
        <svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>
      </button>
    </div>
    <div class="tools">
      <button class="tool" id="attachBtn" type="button" aria-label="加图片" title="加图片">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M21.2 12.2 12.6 20.8a5.5 5.5 0 0 1-7.8-7.8l8.7-8.7a3.6 3.6 0 0 1 5.1 5.1l-8.6 8.6a1.8 1.8 0 0 1-2.6-2.6l8-8"/>
        </svg>
        <span>附件</span>
      </button>
      <button class="tool" id="webBtn" type="button" aria-label="联网搜索" title="联网搜索">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="9"/>
          <path d="M3 12h18M12 3a15 15 0 0 1 0 18a15 15 0 0 1 0-18"/>
        </svg>
        <span>联网搜索</span>
      </button>
    </div>
    <input type="file" id="fileInput" accept="image/*" multiple hidden>
  </footer>
</div>

<div class="modal" id="settingsModal" hidden>
  <div class="sheet" role="dialog" aria-modal="true" aria-labelledby="sheetTitle">
    <h2 id="sheetTitle">设置</h2>
    <p class="sub">Key 只存在这台手机的浏览器里，不会上传到别处</p>

    <div class="presets" id="presets">
      <button type="button" data-base="https://api.deepseek.com" data-model="deepseek-chat">DeepSeek</button>
      <button type="button" data-base="https://api.moonshot.cn/v1" data-model="kimi-k2.6">Kimi</button>
      <button type="button" data-base="https://open.bigmodel.cn/api/paas/v4" data-model="glm-4-flash">智谱 GLM</button>
      <button type="button" data-base="https://dashscope.aliyuncs.com/compatible-mode/v1" data-model="qwen-plus">通义千问</button>
      <button type="button" data-base="https://api.hunyuan.cloud.tencent.com/v1" data-model="hunyuan-turbos-latest">腾讯混元</button>
      <button type="button" data-base="https://ark.cn-beijing.volces.com/api/v3" data-model="doubao-seed-1-6">火山方舟</button>
      <button type="button" data-base="https://api.siliconflow.cn/v1" data-model="Qwen/Qwen3-8B">硅基流动</button>
      <button type="button" data-base="https://api.openai.com/v1" data-model="gpt-4o-mini">OpenAI</button>
      <button type="button" data-base="http://127.0.0.1:11434/v1" data-model="qwen2.5:7b">本地 Ollama</button>
    </div>

    <label class="field">
      <span>接口地址</span>
      <input id="setBaseUrl" type="url" placeholder="https://api.deepseek.com" autocapitalize="off" autocorrect="off" spellcheck="false">
    </label>

    <label class="field">
      <span>API Key</span>
      <input id="setApiKey" type="password" placeholder="sk-..." autocomplete="off" autocapitalize="off" spellcheck="false">
    </label>

    <label class="field">
      <span>访问口令</span>
      <input id="setToken" type="text" placeholder="服务器启动时打印的那串" autocapitalize="off" autocorrect="off" spellcheck="false">
      <div class="model-status">服务器第一次启动会生成一串口令并打印在终端；填一次就记住</div>
    </label>

    <label class="field">
      <span>模型</span>
      <div class="row">
        <input id="setModel" list="modelList" placeholder="deepseek-chat" autocapitalize="off" autocorrect="off" spellcheck="false">
        <button class="mini" id="fetchModels" type="button">拉取列表</button>
      </div>
      <datalist id="modelList"></datalist>
      <div class="model-status" id="modelStatus"></div>
    </label>

    <div class="field">
      <span>联网搜索（可选）</span>
      <div class="row">
        <select id="setSearchProvider">
          <option value="">不用</option>
          <option value="bocha">博查 Bocha</option>
          <option value="tavily">Tavily</option>
          <option value="searxng">SearXNG（自建）</option>
        </select>
      </div>
      <input id="setSearchKey" type="password" placeholder="搜索服务的 API Key" autocomplete="off" autocapitalize="off" spellcheck="false" style="margin-top:7px">
      <input id="setSearchBase" type="url" placeholder="SearXNG 实例地址，如 http://127.0.0.1:8080（其他服务不用填）" autocapitalize="off" autocorrect="off" spellcheck="false" style="margin-top:7px" hidden>
      <div class="model-status">填好后，输入框左边的地球按钮就会亮；开着它提问会先搜网页</div>
    </div>

    <label class="field">
      <span>系统提示词（可选）</span>
      <textarea id="setSystem" rows="2" placeholder="例如：你是一个说话简短、温柔的朋友。"></textarea>
    </label>

    <div class="field">
      <span>阅读字号</span>
      <div class="seg" id="setScale">
        <button type="button" data-v="0.88">小</button>
        <button type="button" data-v="1">标准</button>
        <button type="button" data-v="1.16">大</button>
      </div>
    </div>

    <label class="field">
      <span>发送上下文（最近几条）</span>
      <input id="setMaxCtx" type="number" min="0" max="60" step="1" value="20" inputmode="numeric">
      <div class="model-status">0 = 不限。条数越多越贵、越慢，默认只发最近 20 条</div>
    </label>

    <div class="sheet-foot">
      <button class="btn" id="cancelSettings" type="button">取消</button>
      <button class="btn primary" id="saveSettings" type="button">保存</button>
    </div>

    <p class="install-tip">想装到桌面？浏览器菜单里选「安装应用 / 添加到主屏幕」。</p>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<div class="modal" id="convosModal" hidden>
  <div class="sheet" role="dialog" aria-modal="true" aria-labelledby="convosTitle">
    <h2 id="convosTitle">对话</h2>
    <p class="sub">点一条切换，右边的笔改名字、叉删掉</p>
    <div class="cv-list" id="cvList"></div>
    <div class="exp-row">
      <button class="btn" id="exportMd" type="button">导出 Markdown</button>
      <button class="btn" id="exportJson" type="button">导出 JSON</button>
    </div>
    <div class="sheet-foot">
      <button class="btn" id="closeConvos" type="button">关闭</button>
      <button class="btn primary" id="newConvoBtn" type="button">新建对话</button>
    </div>
  </div>
</div>

<script>
(function () {
  'use strict';

  var SETTINGS_KEY = 'flask-chat-settings';
  var HISTORY_KEY = 'flask-chat-history';
  var CONVOS_KEY = 'flask-chat-convos';
  var CUR_KEY = 'flask-chat-current';
  var DEFAULTS = {
    baseUrl: 'https://api.deepseek.com',
    apiKey: '',
    model: 'deepseek-chat',
    systemPrompt: '',
    accessToken: '',
    searchProvider: '',
    searchKey: '',
    searchBase: '',
    webSearch: false,
    fontScale: 1,
    maxCtx: 20,
    byProvider: {}
  };

  var settings = Object.assign({}, DEFAULTS);
  var convos = [];
  var currentId = '';
  var messages = [];
  var editingIndex = -1;
  var pendingImages = [];
  var streaming = false;
  var controller = null;
  var paintRaf = 0;
  var live = null;
  var nearBottom = true;
  var toastTimer = null;

  function $(sel) { return document.querySelector(sel); }

  var els = {
    messages: $('#messages'),
    empty: $('#empty'),
    input: $('#input'),
    send: $('#sendBtn'),
    stop: $('#stopBtn'),
    badge: $('#modelBadge'),
    modal: $('#settingsModal'),
    toast: $('#toast'),
    baseUrl: $('#setBaseUrl'),
    apiKey: $('#setApiKey'),
    model: $('#setModel'),
    modelStatus: $('#modelStatus'),
    system: $('#setSystem'),
    accessToken: $('#setToken'),
    webBtn: $('#webBtn'),
    searchProvider: $('#setSearchProvider'),
    searchKey: $('#setSearchKey'),
    searchBase: $('#setSearchBase'),
    attachBtn: $('#attachBtn'),
    attachStrip: $('#attachStrip'),
    fileInput: $('#fileInput'),
    convosModal: $('#convosModal'),
    cvList: $('#cvList'),
    editBar: $('#editBar'),
    scale: $('#setScale'),
    maxCtx: $('#setMaxCtx')
  };

  function applyReadScale() {
    var v = Number(settings.fontScale) || 1;
    document.documentElement.style.setProperty('--read', String(v));
  }

  /* ---------------- 存储 ---------------- */

  function load() {
    // 设置
    try {
      var saved = JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}');
      if (saved && typeof saved === 'object' && !Array.isArray(saved)) {
        settings = Object.assign({}, DEFAULTS, saved);
      }
      if (!settings.byProvider || typeof settings.byProvider !== 'object' || Array.isArray(settings.byProvider)) {
        settings.byProvider = {};
      }
      // 1.0/1.1 升级上来：把当前这一份配置登记成「这个厂商的记忆」
      applyReadScale();
      if (settings.baseUrl && settings.apiKey && !settings.byProvider[normBase(settings.baseUrl)]) {
        settings.byProvider[normBase(settings.baseUrl)] = {
          key: settings.apiKey,
          model: settings.model || ''
        };
      }
    } catch (err) { /* 本地数据坏了就当第一次用 */ }

    // 对话列表
    convos = [];
    var hadConvos = false;
    try {
      var cs = JSON.parse(localStorage.getItem(CONVOS_KEY) || 'null');
      if (Array.isArray(cs)) {
        hadConvos = cs.length > 0;
        convos = cs.filter(function (c) {
          return c && typeof c.id === 'string';
        }).map(function (c) {
          return {
            id: c.id,
            title: typeof c.title === 'string' ? c.title : '',
            createdAt: c.createdAt || Date.now(),
            updatedAt: c.updatedAt || c.createdAt || Date.now(),
            messages: (Array.isArray(c.messages) ? c.messages : []).filter(function (m) {
              return m && (m.role === 'user' || m.role === 'assistant') && typeof m.content === 'string';
            }).map(function (m) {
              return {
                role: m.role,
                content: m.content,
                images: (Array.isArray(m.images) ? m.images : []).filter(function (u) {
                  return typeof u === 'string' && u.indexOf('data:image/') === 0;
                }),
                reasoning: m.reasoning || '',
                error: m.error || '',
                stopped: !!m.stopped,
                searchQuery: String(m.searchQuery || ''),
                sources: (Array.isArray(m.sources) ? m.sources : []).filter(function (r) {
                  return r && typeof r.url === 'string' && r.url.indexOf('http') === 0;
                }).map(function (r) {
                  return { title: String(r.title || ''), url: r.url, snippet: String(r.snippet || '') };
                })
              };
            })
          };
        });
        if (convos.length > 1) {
          convos.sort(function (a, b) { return b.updatedAt - a.updatedAt; });
        }
      }
    } catch (err) { convos = []; }

    // 老版本（1.0~1.3）只有一个会话，把那份历史搬进来
    if (!convos.length) {
      var oldMsgs = [];
      try {
        var h = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]');
        if (Array.isArray(h)) {
          oldMsgs = h.filter(function (m) {
            return m && (m.role === 'user' || m.role === 'assistant') && typeof m.content === 'string';
          }).map(function (m) {
            return { role: m.role, content: m.content, reasoning: m.reasoning || '', error: m.error || '', stopped: !!m.stopped };
          });
        }
      } catch (err) { oldMsgs = []; }
      convos = [mkConv(oldMsgs)];
    }

    var savedCur = null;
    try { savedCur = localStorage.getItem(CUR_KEY); } catch (err) { savedCur = null; }
    currentId = savedCur || '';
    if (!convos.some(function (c) { return c.id === currentId; })) currentId = convos[0].id;
    messages = curConv().messages;

    // 第一次跑 v1.4（或是从单会话升上来的）：把结构落盘，顺手清掉老键
    if (!hadConvos) persist();
  }

  /* ---------------- 厂商记忆 ---------------- */

  function normBase(url) {
    return String(url || '').trim().replace(/\/+$/, '').toLowerCase();
  }

  function savedOf(base) {
    var rec = settings.byProvider[normBase(base)];
    return rec && typeof rec === 'object' ? rec : null;
  }

  /* 换了厂商：把该厂商上次用的 Key 和模型填回去，没有就清空 Key */
  function applyProvider(base, model) {
    // 切走之前先把当前这家记下来，避免没点保存就丢
    var oldBase = els.baseUrl.value.trim();
    var oldKey = els.apiKey.value.trim();
    if (oldBase && oldKey && normBase(oldBase) !== normBase(base)) {
      settings.byProvider[normBase(oldBase)] = { key: oldKey, model: els.model.value.trim() };
    }

    var rec = savedOf(base);
    els.baseUrl.value = base;
    if (rec && rec.key) {
      els.apiKey.value = rec.key;
    } else {
      els.apiKey.value = '';
    }
    els.model.value = (rec && rec.model) || model || '';
    els.modelStatus.textContent = rec
      ? '已恢复这个厂商上次的配置'
      : (base ? '' : '');
    document.getElementById('modelList').innerHTML = '';
    return !!rec;
  }

  function persist() {
    try {
      if (messages.length > 120) setMessages(messages.slice(-120));

      var cur = curConv();
      if (cur) {
        cur.messages = messages;
        cur.updatedAt = Date.now();
        if (!cur.title) {
          var first = null;
          for (var i = 0; i < messages.length; i++) {
            if (messages[i].role === 'user' && messages[i].content) { first = messages[i]; break; }
          }
          if (first) cur.title = first.content.replace(/\s+/g, ' ').slice(0, 24);
        }
      }

      // 太多就扔掉最旧的，当前这条一定留着
      if (convos.length > 40) {
        var keep = convos.slice().sort(function (a, b) { return b.updatedAt - a.updatedAt; }).slice(0, 40);
        if (cur && !keep.some(function (c) { return c.id === cur.id; })) keep[keep.length - 1] = cur;
        convos = keep;
      }

      function buildDoc() {
        return convos.map(function (c) {
          return {
            id: c.id,
            title: c.title || '',
            createdAt: c.createdAt,
            updatedAt: c.updatedAt,
            messages: c.messages.map(function (m) {
              return {
                role: m.role,
                content: m.content || '',
                images: (m.images || []).slice(),
                reasoning: m.reasoning || '',
                error: m.error || '',
                stopped: m.stopped || false,
                searchQuery: m.searchQuery || '',
                sources: (m.sources || []).slice(),
                elapsed: m.elapsed || 0,
                model: m.model || ''
              };
            })
          };
        });
      }

      try {
        localStorage.setItem(CONVOS_KEY, JSON.stringify(buildDoc()));
      } catch (quotaErr) {
        // 存不下：先扔掉别的对话里的图片，再不行就全扔，宁可丢图也别丢对话
        convos.forEach(function (c) {
          if (c.id !== currentId) c.messages.forEach(function (m) { m.images = []; });
        });
        try {
          localStorage.setItem(CONVOS_KEY, JSON.stringify(buildDoc()));
        } catch (quotaErr2) {
          convos.forEach(function (c) {
            c.messages.forEach(function (m) { m.images = []; });
          });
          pendingImages = [];
          renderAttach();
          localStorage.setItem(CONVOS_KEY, JSON.stringify(buildDoc()));
          toast('本地存不下了，历史里的图片已清掉');
        }
      }
      localStorage.setItem(CUR_KEY, currentId);
      try { localStorage.removeItem(HISTORY_KEY); } catch (e) { /* 老键留着也没用 */ }
    } catch (err) { /* 配额满了就放弃 */ }
  }

  function isLocal(url) {
    return /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:|\/|$)/i.test(String(url || ''));
  }

  /* ---------------- 多会话 ---------------- */

  function mkConv(msgs) {
    return {
      id: 'c' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
      title: '',
      createdAt: Date.now(),
      updatedAt: Date.now(),
      messages: msgs || []
    };
  }

  function curConv() {
    for (var i = 0; i < convos.length; i++) {
      if (convos[i].id === currentId) return convos[i];
    }
    return convos[0] || null;
  }

  /* 换对话时 messages 指向另一个数组，必须同时更新当前会话里的引用 */
  function setMessages(list) {
    messages = list;
    var cur = curConv();
    if (cur) cur.messages = list;
  }

  function chatCount(c) {
    var n = 0;
    for (var i = 0; i < c.messages.length; i++) if (c.messages[i].content) n++;
    return n;
  }

  function whenText(ts) {
    var diff = Math.max(0, Date.now() - (ts || Date.now()));
    var m = Math.floor(diff / 60000);
    if (m < 1) return '刚刚';
    if (m < 60) return m + ' 分钟前';
    var h = Math.floor(m / 60);
    if (h < 24) return h + ' 小时前';
    var d = new Date(ts);
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function renderConvos() {
    els.cvList.innerHTML = '';
    var sorted = convos.slice().sort(function (a, b) { return b.updatedAt - a.updatedAt; });

    sorted.forEach(function (c) {
      var row = document.createElement('div');
      row.className = 'cv' + (c.id === currentId ? ' on' : '');

      var main = document.createElement('button');
      main.type = 'button';
      main.className = 'cv-main';
      var t = document.createElement('span');
      t.className = 'cv-t';
      t.textContent = c.title || '新对话';
      var meta = document.createElement('span');
      meta.className = 'cv-m';
      meta.textContent = chatCount(c) + ' 条 · ' + whenText(c.updatedAt);
      main.appendChild(t);
      main.appendChild(meta);
      main.addEventListener('click', function () { switchConvo(c.id); });
      row.appendChild(main);

      var ren = document.createElement('button');
      ren.type = 'button';
      ren.className = 'cv-btn';
      ren.title = '改名字';
      ren.textContent = '✎';
      ren.addEventListener('click', function () { renameConvo(c.id); });
      row.appendChild(ren);

      var del = document.createElement('button');
      del.type = 'button';
      del.className = 'cv-btn';
      del.title = '删掉';
      del.textContent = '×';
      del.addEventListener('click', function () { deleteConvo(c.id); });
      row.appendChild(del);

      els.cvList.appendChild(row);
    });
  }

  function openConvos() {
    renderConvos();
    els.convosModal.hidden = false;
  }

  function closeConvos() {
    els.convosModal.hidden = true;
  }

  function switchConvo(id) {
    if (streaming) { toast('等这条回完再切'); return; }
    if (id === currentId) { closeConvos(); return; }
    cancelEdit();
    currentId = id;
    pendingImages = [];
    renderAttach();
    setMessages(curConv().messages);
    renderAll();
    persist();
    closeConvos();
    scrollBottom(true);
  }

  function renameConvo(id) {
    var c = null;
    for (var i = 0; i < convos.length; i++) if (convos[i].id === id) c = convos[i];
    if (!c) return;
    var name = prompt('给这段对话起个名字', c.title || '');
    if (name === null) return;
    c.title = String(name).trim().slice(0, 40);
    persist();
    renderConvos();
  }

  function deleteConvo(id) {
    var c = null;
    for (var i = 0; i < convos.length; i++) if (convos[i].id === id) c = convos[i];
    if (!c) return;
    if (streaming) { toast('等这条回完再删'); return; }
    if (!confirm('删掉这段对话？删了就找不回来')) return;
    convos = convos.filter(function (x) { return x.id !== id; });
    if (!convos.length) convos = [mkConv([])];
    if (currentId === id) {
      currentId = convos[0].id;
      setMessages(convos[0].messages);
      renderAll();
    }
    persist();
    renderConvos();
  }

  /* ---------------- 消息操作：重新生成 / 编辑重发 / 复制 ---------------- */

  function lastUserIndex() {
    for (var i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'user') return i;
    }
    return -1;
  }

  function startEdit(i) {
    if (streaming) { toast('等这条回完再改'); return; }
    if (!messages[i] || messages[i].role !== 'user') return;
    editingIndex = i;
    els.input.value = messages[i].content || '';
    pendingImages = (messages[i].images || []).slice();
    renderAttach();
    autoGrow();
    updateSendState();
    els.editBar.hidden = false;
    els.input.focus();
    try { els.input.setSelectionRange(els.input.value.length, els.input.value.length); } catch (e) {}
  }

  function cancelEdit(keepText) {
    editingIndex = -1;
    pendingImages = [];
    if (els.attachStrip) renderAttach();
    if (els.editBar) els.editBar.hidden = true;
    if (!keepText) {
      els.input.value = '';
      autoGrow();
      updateSendState();
    }
  }

  function regenerate() {
    if (streaming) return;
    if (!settings.model) { openSettings(); toast('先填一下模型名'); return; }
    if (!settings.apiKey && !isLocal(settings.baseUrl)) { openSettings(); toast('先填一下 API Key'); return; }
    cancelEdit(true);

    while (messages.length && messages[messages.length - 1].role === 'assistant') messages.pop();
    if (!messages.length) return;

    var asst = { role: 'assistant', content: '', reasoning: '', pending: true };
    messages.push(asst);
    renderAll();
    persist();
    live = bindLive();
    scrollBottom(true);
    updateSendState();
    runStream(asst);
  }

  function copyText(text, okText) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { toast(okText || '已复制'); })
        .catch(function () { toast('复制失败，长按选择吧'); });
    } else {
      toast('这个浏览器不支持自动复制');
    }
  }

  var speakingIdx = -1;

  function stopSpeak() {
    speakingIdx = -1;
    if (window.speechSynthesis) window.speechSynthesis.cancel();
  }

  function speakMsg(i) {
    var m = messages[i];
    if (!m || !m.content) return;
    if (!('speechSynthesis' in window) || !window.SpeechSynthesisUtterance) {
      toast('这个浏览器不支持朗读');
      return;
    }
    if (speakingIdx === i) {
      stopSpeak();
      renderAll();
      return;
    }
    stopSpeak();
    var plain = String(m.content)
      .replace(/```[\s\S]*?```/g, ' 代码块，跳过 ')
      .replace(/\[(.*?)\]\(.*?\)/g, '$1')
      .replace(/[*#`>_~]/g, ' ');
    var u = new SpeechSynthesisUtterance(plain);
    u.lang = 'zh-CN';
    u.rate = 1;
    speakingIdx = i;
    u.onend = function () { if (speakingIdx === i) { speakingIdx = -1; renderAll(); } };
    u.onerror = function () { if (speakingIdx === i) { speakingIdx = -1; renderAll(); } };
    window.speechSynthesis.speak(u);
    renderAll();
  }

  function onMsgAction(act, i) {
    if (act === 'edit') startEdit(i);
    else if (act === 'regen') regenerate();
    else if (act === 'copy') copyText(messages[i] && messages[i].content, '已复制这条回复');
    else if (act === 'speak') speakMsg(i);
  }

  /* ---------------- 图片附件 ---------------- */

  function compressImage(file) {
    return new Promise(function (resolve, reject) {
      if (!file || !/^image\//.test(file.type || '')) { reject(new Error('不是图片文件')); return; }
      var src = URL.createObjectURL(file);
      var img = new Image();

      img.onload = function () {
        var w = img.naturalWidth || 1;
        var h = img.naturalHeight || 1;
        var max = 1024;
        var quality = 0.72;
        var data = '';

        for (var round = 0; round < 3; round++) {
          var scale = Math.min(1, max / Math.max(w, h));
          var cw = Math.max(1, Math.round(w * scale));
          var ch = Math.max(1, Math.round(h * scale));
          var cv = document.createElement('canvas');
          cv.width = cw;
          cv.height = ch;
          var ctx = cv.getContext('2d');
          ctx.fillStyle = '#fff';           // 透明 PNG 转 JPEG 会变黑，先垫白
          ctx.fillRect(0, 0, cw, ch);
          ctx.drawImage(img, 0, 0, cw, ch);
          data = cv.toDataURL('image/jpeg', quality);
          if (data.length <= 300000) break;
          max = Math.round(max * 0.75);
          quality = Math.max(0.4, quality - 0.1);
        }

        URL.revokeObjectURL(src);
        if (data.length > 460000) { reject(new Error('这张图压不小，换一张试试')); return; }
        resolve(data);
      };

      img.onerror = function () { URL.revokeObjectURL(src); reject(new Error('这张图读不出来')); };
      img.src = src;
    });
  }

  function renderAttach() {
    els.attachStrip.innerHTML = '';
    if (!pendingImages.length) { els.attachStrip.hidden = true; return; }
    els.attachStrip.hidden = false;

    pendingImages.forEach(function (url, idx) {
      var box = document.createElement('div');
      box.className = 'thumb';
      var im = document.createElement('img');
      im.src = url;
      im.alt = '待发送图片';
      box.appendChild(im);

      var x = document.createElement('button');
      x.type = 'button';
      x.textContent = '×';
      x.title = '移除';
      x.addEventListener('click', function () {
        pendingImages.splice(idx, 1);
        renderAttach();
        updateSendState();
      });
      box.appendChild(x);
      els.attachStrip.appendChild(box);
    });
  }

  function addFiles(files) {
    var list = Array.prototype.slice.call(files || []);
    if (!list.length) return;
    if (!pendingImages.length && list.length > 4) toast('一条消息最多带 4 张图');
    list = list.slice(0, Math.max(0, 4 - pendingImages.length));

    list.forEach(function (f) {
      compressImage(f).then(function (data) {
        if (pendingImages.length >= 4) return;
        pendingImages.push(data);
        renderAttach();
        updateSendState();
      }).catch(function (err) {
        toast((err && err.message) || '图片处理失败');
      });
    });
  }

  /* ---------------- Markdown ---------------- */

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }

  function markdown(src) {
    if (!src) return '';
    var text = String(src).replace(/\r\n?/g, '\n');
    var blocks = [];

    if ((text.match(/```/g) || []).length % 2 === 1) text += '\n```';

    text = text.replace(/```([^\n`]*)\n?([\s\S]*?)```/g, function (m, info, code) {
      blocks.push({ lang: String(info || '').trim().split(/\s+/)[0] || '', code: code });
      return '\n\u0000CB' + (blocks.length - 1) + '\u0000\n';
    });

    text = esc(text);

    function inline(s) {
      var codes = [];
      var out = s.replace(/`([^`\n]+)`/g, function (m, c) {
        codes.push(c);
        return '\u0000IC' + (codes.length - 1) + '\u0000';
      });
      out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
      out = out.replace(/\*\*([^\n]+?)\*\*/g, '<strong>$1</strong>');
      out = out.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
      out = out.replace(/~~([^\n]+?)~~/g, '<del>$1</del>');
      out = out.replace(/(^|[\s(])(https?:\/\/[^\s<)"]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
      out = out.replace(/\n/g, '<br>');
      out = out.replace(/\u0000IC(\d+)\u0000/g, function (m, i) {
        return '<code>' + codes[Number(i)] + '</code>';
      });
      return out;
    }

    var lines = text.split('\n');
    var out = [];
    var para = [];
    var i = 0;

    function flush() {
      if (para.length) {
        out.push('<p>' + inline(para.join('\n')) + '</p>');
        para = [];
      }
    }

    while (i < lines.length) {
      var line = lines[i].trim();
      if (!line) { flush(); i++; continue; }

      var cb = line.match(/^\u0000CB(\d+)\u0000$/);
      if (cb) {
        flush();
        var block = blocks[Number(cb[1])];
        out.push(
          '<div class="code"><div class="code-h"><span>' + esc(block.lang || 'code') +
          '</span><button type="button" class="copy">复制</button></div><pre><code>' +
          esc(block.code.replace(/\n$/, '')) + '</code></pre></div>'
        );
        i++;
        continue;
      }

      var heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        flush();
        var level = heading[1].length;
        out.push('<h' + level + '>' + inline(heading[2]) + '</h' + level + '>');
        i++;
        continue;
      }

      if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) {
        flush();
        out.push('<hr>');
        i++;
        continue;
      }

      if (line.charAt(0) === '>' || line.indexOf('&gt;') === 0) {
        flush();
        var quote = [];
        while (i < lines.length && (lines[i].trim().charAt(0) === '>' || lines[i].trim().indexOf('&gt;') === 0)) {
          quote.push(lines[i].trim().replace(/^(&gt;|>)\s?/, ''));
          i++;
        }
        out.push('<blockquote>' + inline(quote.join('\n')) + '</blockquote>');
        continue;
      }

      // 表格：一行有 |，下一行是 |---|--- 这种分隔线
      if (line.indexOf('|') >= 0 && i + 1 < lines.length &&
          /^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$/.test(lines[i + 1].trim())) {
        flush();
        var splitRow = function (row) {
          var t = row.trim().replace(/^\|/, '').replace(/\|$/, '');
          return t.split('|').map(function (c) { return c.trim(); });
        };
        var head = splitRow(line);
        i += 2;
        var rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0) {
          rows.push(splitRow(lines[i].trim()));
          i++;
        }
        var th = head.map(function (c) { return '<th>' + inline(c) + '</th>'; }).join('');
        var tb = rows.map(function (r) {
          return '<tr>' + r.map(function (c) { return '<td>' + inline(c) + '</td>'; }).join('') + '</tr>';
        }).join('');
        out.push('<div class="tbl"><table><thead><tr>' + th + '</tr></thead><tbody>' + tb + '</tbody></table></div>');
        continue;
      }

      if (/^([-*+]|\d+[.)])\s+/.test(line)) {
        flush();
        var ordered = /^\d/.test(line);
        var items = [];
        while (i < lines.length) {
          var t = lines[i].trim();
          var item = t.match(/^([-*+]|\d+[.)])\s+(.*)$/);
          if (item) {
            // 从无序列表切到有序列表（或反过来）时，另起一个列表
            if (/^\d/.test(item[1]) !== ordered) break;
            items.push(item[2]);
            i++;
            continue;
          }
          if (!t) {
            var next = lines[i + 1] ? lines[i + 1].trim() : '';
            if (/^([-*+]|\d+[.)])\s+/.test(next)) { i++; continue; }
          }
          break;
        }
        var tag = ordered ? 'ol' : 'ul';
        out.push('<' + tag + '>' + items.map(function (x) {
          return '<li>' + inline(x) + '</li>';
        }).join('') + '</' + tag + '>');
        continue;
      }

      para.push(line);
      i++;
    }

    flush();
    return out.join('');
  }

  /* ---------------- 渲染 ---------------- */

  function renderMsg(m, i) {
    var wrap = document.createElement('div');
    wrap.className = 'msg ' + m.role;

    if (m.role === 'assistant') {
      var avatar = document.createElement('div');
      avatar.className = 'avatar';
      avatar.textContent = 'AI';
      wrap.appendChild(avatar);
    }

    var bubble = document.createElement('div');
    bubble.className = 'bubble';

    if (m.role === 'user') {
      if (m.images && m.images.length) {
        var uimgs = document.createElement('div');
        uimgs.className = 'uimgs';
        m.images.forEach(function (u) {
          var im = document.createElement('img');
          im.src = u;
          im.alt = '图片';
          uimgs.appendChild(im);
        });
        wrap.classList.add('media');
        wrap.appendChild(uimgs);
      }
      if (m.content) {
        var p = document.createElement('p');
        p.className = 'utext';
        p.textContent = m.content;
        bubble.appendChild(p);
      }
    } else {
      if (m.reasoning || m.pending) {
        var details = document.createElement('details');
        details.className = 'reasoning';
        details.hidden = !m.reasoning;
        if (m.reasoning && !m.content) details.open = true;

        var summary = document.createElement('summary');
        summary.textContent = m.content ? '已思考' : '思考中…';
        var body = document.createElement('div');
        body.className = 'r-body';
        body.textContent = m.reasoning || '';

        details.appendChild(summary);
        details.appendChild(body);
        bubble.appendChild(details);
      }

      var mdEl = document.createElement('div');
      mdEl.className = 'md';
      if (m.pending && !m.content) {
        mdEl.innerHTML = '<span class="dots"><i></i><i></i><i></i></span>';
      } else {
        mdEl.innerHTML = markdown(m.content) + (m.pending ? '<span class="caret"></span>' : '');
      }
      bubble.appendChild(mdEl);

      if (m.content && m.elapsed) {
        var meta = document.createElement('div');
        meta.className = 'meta';
        meta.textContent = fmtCount(m.content.length) + ' 字 · ' + (m.elapsed / 1000).toFixed(1) + ' 秒' +
          (m.model ? ' · ' + m.model : '');
        bubble.appendChild(meta);
      }

      if (m.searching) {
        var st = document.createElement('div');
        st.className = 'srch-state';
        st.innerHTML = '<i></i>';
        st.appendChild(document.createTextNode('正在搜索：' + (m.searchQuery || '…')));
        bubble.appendChild(st);
      }

      if (m.sources && m.sources.length) {
        var box = document.createElement('div');
        box.className = 'sources';
        var cap = document.createElement('div');
        cap.className = 'src-title';
        cap.textContent = '来源 · ' + m.sources.length + ' 条';
        box.appendChild(cap);
        m.sources.forEach(function (r, k) {
          var a = document.createElement('a');
          a.href = r.url;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          var n = document.createElement('span');
          n.className = 'n';
          n.textContent = (k + 1) + '.';
          var t = document.createElement('em');
          t.textContent = r.title || r.url;
          a.appendChild(n);
          a.appendChild(t);
          box.appendChild(a);
        });
        bubble.appendChild(box);
      }

      if (m.error) {
        var err = document.createElement('div');
        err.className = 'err';
        err.textContent = m.error;
        bubble.appendChild(err);
      }
    }

    if (m.content || m.role !== 'user') wrap.appendChild(bubble);

    // 小按钮行：用户那条放到气泡外面，免得跟消息内容混在一起
    var acts = [];
    if (m.role === 'assistant') {
      if (!m.pending && !m.searching && i === messages.length - 1) acts.push({ act: 'regen', text: '重新生成' });
      if (m.content) acts.push({ act: 'speak', text: speakingIdx === i ? '停止' : '朗读' });
      if (m.content) acts.push({ act: 'copy', text: '复制' });
    } else if (i === lastUserIndex() && !m.pending) {
      acts.push({ act: 'edit', text: '编辑' });
    }

    if (acts.length) {
      var row = document.createElement('div');
      row.className = 'msg-acts' + (m.role === 'user' ? ' under' : '');
      acts.forEach(function (a) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = a.text;
        btn.addEventListener('click', function () { onMsgAction(a.act, i); });
        row.appendChild(btn);
      });
      if (m.role === 'user') wrap.appendChild(row);
      else bubble.appendChild(row);
    }

    return wrap;
  }

  function renderAll() {
    els.messages.innerHTML = '';
    els.empty.hidden = messages.length > 0;
    for (var i = 0; i < messages.length; i++) {
      els.messages.appendChild(renderMsg(messages[i], i));
    }
    els.badge.textContent = settings.model || '未设置';
  }

  function fmtCount(n) {
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }

  function bindLive() {
    var nodes = els.messages.querySelectorAll('.msg');
    var last = nodes[nodes.length - 1];
    if (!last) return null;
    return {
      md: last.querySelector('.md'),
      reasoning: last.querySelector('.reasoning'),
      rbody: last.querySelector('.r-body'),
      summary: last.querySelector('summary')
    };
  }

  function schedulePaint() {
    if (paintRaf) return;
    paintRaf = requestAnimationFrame(function () {
      paintRaf = 0;
      paintLive();
    });
  }

  function paintLive() {
    if (!live || !live.md || !live.md.isConnected) live = bindLive();
    if (!live || !live.md) return;

    var a = messages[messages.length - 1];
    if (!a || a.role !== 'assistant') return;

    if (live.reasoning) {
      live.reasoning.hidden = !a.reasoning;
      if (a.reasoning) {
        live.rbody.textContent = a.reasoning;
        if (live.summary) live.summary.textContent = a.content ? '已思考' : '思考中…';
      }
    }

    live.md.innerHTML = (a.content ? markdown(a.content) : '') + (a.pending ? '<span class="caret"></span>' : '');
    if (nearBottom) els.messages.scrollTop = els.messages.scrollHeight;
  }

  /* ---------------- 发送 / 流式 ---------------- */

  function updateSendState() {
    els.send.hidden = streaming;
    els.stop.hidden = !streaming;
    els.send.disabled = !els.input.value.trim() && !pendingImages.length;
  }

  function autoGrow() {
    els.input.style.height = 'auto';
    els.input.style.height = Math.min(els.input.scrollHeight, 130) + 'px';
  }

  function scrollBottom(instant) {
    if (instant) {
      els.messages.scrollTop = els.messages.scrollHeight;
    } else {
      els.messages.scrollTo({ top: els.messages.scrollHeight, behavior: 'smooth' });
    }
  }

  async function runStream(asst) {
    streaming = true;
    updateSendState();
    controller = new AbortController();

    var history = messages.filter(function (m) {
      if (m.pending) return false;
      if (m.role === 'assistant' && m.error && !m.content) return false;
      return !!(m.content || (m.images && m.images.length));
    }).map(function (m) {
      if (m.role === 'user' && m.images && m.images.length) {
        var parts = [];
        if (m.content) parts.push({ type: 'text', text: m.content });
        m.images.forEach(function (u) {
          parts.push({ type: 'image_url', image_url: { url: u } });
        });
        return { role: 'user', content: parts };
      }
      return { role: m.role, content: m.content };
    });

    // 只发最近 N 条，省 token，也避免超长上下文直接 400
    if (settings.maxCtx > 0 && history.length > settings.maxCtx) {
      history = history.slice(-settings.maxCtx);
    }

    try {
      var res = await fetch('/api/chat', {
        method: 'POST',
        headers: authHeaders(),
        body: JSON.stringify({
          baseUrl: settings.baseUrl,
          apiKey: settings.apiKey,
          model: settings.model,
          systemPrompt: settings.systemPrompt,
          searchContext: asst.sources && asst.sources.length ? buildSearchContext(asst.sources, asst.searchQuery) : '',
          messages: history
        }),
        signal: controller.signal
      });

      if (res.status === 401) {
        openSettings();
        throw new Error('访问口令不对，去设置里填一下');
      }
      if (!res.ok) {
        var msg = '请求失败（HTTP ' + res.status + '）';
        try {
          var data = await res.json();
          if (data && data.error) msg = data.error;
        } catch (e) { /* 忽略 */ }
        throw new Error(msg);
      }
      if (!res.body) throw new Error('这个浏览器不支持流式读取');

      var reader = res.body.getReader();
      var decoder = new TextDecoder();
      var buffer = '';
      var sawDone = false;

      while (true) {
        var chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });

        var sep;
        while ((sep = buffer.indexOf('\n\n')) >= 0) {
          var rawEvent = buffer.slice(0, sep);
          buffer = buffer.slice(sep + 2);
          var lines = rawEvent.split('\n');

          for (var k = 0; k < lines.length; k++) {
            var line = lines[k];
            if (line.indexOf('data:') !== 0) continue;
            var raw = line.slice(5).trim();
            if (!raw) continue;

            var evt;
            try {
              evt = JSON.parse(raw);
            } catch (e) {
              continue;
            }

            if (evt.type === 'delta') {
              asst.content += evt.text || '';
              schedulePaint();
            } else if (evt.type === 'reasoning') {
              asst.reasoning = (asst.reasoning || '') + (evt.text || '');
              schedulePaint();
            } else if (evt.type === 'error') {
              asst.error = evt.message || '接口返回错误';
              schedulePaint();
            } else if (evt.type === 'done') {
              sawDone = true;
            }
          }
        }
      }

      if (!sawDone && !asst.content && !asst.error) {
        throw new Error('接口没有返回内容，检查一下地址和模型名');
      }
    } catch (err) {
      if (err && err.name === 'AbortError') {
        asst.stopped = true;
      } else {
        asst.error = (err && err.message) || String(err);
      }
    } finally {
      if (asst.t0) asst.elapsed = Math.max(1, Date.now() - asst.t0);
      asst.pending = false;
      streaming = false;
      controller = null;
      live = null;
      renderAll();
      persist();
      updateSendState();
      scrollBottom(true);
    }
  }

  async function sendMessage(text) {
    if (streaming) return;

    var content = String(text || '').trim();
    if (!content && !pendingImages.length) return;

    if (!settings.model) {
      openSettings();
      toast('先填一下模型名');
      return;
    }
    if (!settings.apiKey && !isLocal(settings.baseUrl)) {
      openSettings();
      toast('先填一下 API Key');
      return;
    }

    // 编辑重发：砍掉这条消息之后的所有内容
    if (editingIndex >= 0) {
      var cut = Math.max(0, Math.min(editingIndex, messages.length));
      setMessages(messages.slice(0, cut));
      editingIndex = -1;
      if (els.editBar) els.editBar.hidden = true;
    }

    var imgs = pendingImages.slice();
    messages.push({ role: 'user', content: content, images: imgs });
    var asst = { role: 'assistant', content: '', reasoning: '', pending: true, t0: Date.now(), model: settings.model };
    messages.push(asst);

    var willSearch = !!settings.webSearch && !!content && !isMetaQuestion(content);
    if (willSearch && !searchReady()) {
      settings.webSearch = false;
      paintWebBtn();
      try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) { /* 忽略 */ }
      willSearch = false;
      openSettings();
      toast('先选一个搜索服务并填 Key');
    }

    pendingImages = [];
    renderAttach();
    els.input.value = '';
    autoGrow();
    if (willSearch) {
      asst.searching = true;
      asst.pending = false;
    }
    renderAll();
    persist();
    scrollBottom(true);
    updateSendState();

    if (willSearch) {
      var sq = toSearchQuery(content);
      asst.searchQuery = sq;
      renderAll();
      try {
        asst.sources = await doSearch(sq);
        if (!asst.sources.length) toast('没搜到结果，直接问模型');
      } catch (err) {
        asst.sources = [];
        toast((err && err.message) || '搜索失败，直接问模型');
      }
      asst.searching = false;
      asst.pending = true;
      renderAll();
      persist();
    }

    live = bindLive();
    scrollBottom(true);
    runStream(asst);
  }

  /* ---------------- 联网搜索 ---------------- */

  function searchReady() {
    if (!settings.searchProvider) return false;
    if (settings.searchProvider === 'searxng') return !!settings.searchBase;
    return !!settings.searchKey;
  }

  function paintWebBtn() {
    if (!els.webBtn) return;
    var on = !!settings.webSearch;
    els.webBtn.classList.toggle('on', on);
    els.webBtn.title = on ? '联网搜索：开（点一下关掉）' : '联网搜索：关（点一下打开）';
    els.webBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  function toggleSearchBase() {
    if (!els.searchBase) return;
    var isSearx = els.searchProvider.value === 'searxng';
    els.searchBase.hidden = !isSearx;
    if (els.searchKey) {
      els.searchKey.hidden = isSearx;
      els.searchKey.placeholder = els.searchProvider.value === 'tavily'
        ? 'tvly-...' : '博查的 API Key（sk-...）';
    }
  }

  // 把口语整句洗成能搜的词。注意别过度清洗：
  // 「我的世界怎么玩」里的"我的"是名词的一部分，不能被当成代词删掉
  function toSearchQuery(text) {
    var q = String(text || '')
      .replace(/[，。！？、；：""''（）\[\]【】《》…~～,.!?;:]/g, ' ')
      .replace(/^\s*(帮我|麻烦你|麻烦|请帮我|请问|请|能不能|可不可以|你可以|我想问|我想知道|想问一下|问一下|查一下|查查|搜一下|搜搜|搜一搜|找一下|看看)\s*/, '')
      .replace(/^\s*(帮我|麻烦你|麻烦|请帮我|请问|请|能不能|可不可以|你可以|我想问|我想知道|想问一下|问一下|查一下|查查|搜一下|搜搜|搜一搜|找一下|看看)\s*/, '')
      .replace(/^\s*(我|你)(想问|想|要|觉得|感觉|看|说)\s*/, '')
      .replace(/(你知道吗|你知道|你晓得吗|你说说|你说是吧|是不是|对不对|有没有|行不行|好不好)/g, ' ')
      .replace(/[吗呢吧啊呀哦嘛哈呗]+$/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
    if (q.length < 2) q = String(text || '').replace(/\s+/g, ' ').trim();
    // 只丢一个「新闻」进去，搜回来是一堆门户首页；带上今天才有用
    if (/^(新闻|热点|资讯|时事|大事)$/.test(q)) q = '今日' + q;
    if (q.length > 50) q = q.slice(0, 50);
    return q;
  }

  // 问"联网开没开""你怎么不搜"这种关于设置本身的句子，搜了只会返回垃圾
  function isMetaQuestion(text) {
    var t = String(text || '').replace(/\s+/g, '');
    if (t.length > 30) return false;
    if (/(联网|搜索|上网|实时|抓取)/.test(t) && /(吗|呢|吧|了|没|不|开|关|有没有|为什么|怎么)/.test(t)) return true;
    if (/^(你好|在吗|测试|哈哈|嗯|哦|啊)+$/.test(t)) return true;
    return false;
  }

  async function doSearch(query) {
    var res = await fetch('/api/search', {
      method: 'POST',
      headers: authHeaders(),
      body: JSON.stringify({
        provider: settings.searchProvider,
        apiKey: settings.searchKey,
        baseUrl: settings.searchBase,
        query: query,
        count: 6
      })
    });
    var data = {};
    try { data = await res.json(); } catch (e) { /* 忽略 */ }
    if (res.status === 401) {
      openSettings();
      throw new Error('访问口令不对，去设置里填一下');
    }
    if (!res.ok || data.error) throw new Error(data.error || ('搜索失败 HTTP ' + res.status));
    return data.results || [];
  }

  function buildSearchContext(sources, searchWord) {
    var lines = [
      '下面是刚从网上搜到的资料（搜索词：' + (searchWord || '未知') + '，抓取时间：' + new Date().toLocaleString() + '，可能不完整或过时）。',
      '回答时优先依据这些资料；引用到的内容在句末用 [1] [2] 这样的编号标注。',
      '如果这些资料和用户的问题无关（搜歪了），直接用一句话说明「我搜到的是别的东西，没查到相关的」，然后可以凭你自己的知识回答，但不要假装资料里有。'
    ];
    sources.forEach(function (r, i) {
      var body = '[' + (i + 1) + '] ' + (r.title || r.url) + '\n' + r.url;
      if (r.snippet) body += '\n' + r.snippet;
      lines.push(body);
    });
    return lines.join('\n\n');
  }

  function authHeaders() {
    var h = { 'Content-Type': 'application/json' };
    var t = String(settings.accessToken || '').trim();
    if (t) h['X-Auth-Token'] = t;
    return h;
  }

  /* ---------------- 设置 ---------------- */

  function openSettings() {
    els.baseUrl.value = settings.baseUrl;
    var rec = savedOf(settings.baseUrl);
    els.apiKey.value = (rec && rec.key) || settings.apiKey;
    els.model.value = (rec && rec.model) || settings.model;
    els.system.value = settings.systemPrompt;
    if (els.maxCtx) els.maxCtx.value = String(settings.maxCtx);
    if (els.scale) {
      var sc = Number(settings.fontScale) || 1;
      [].forEach.call(els.scale.children, function (b) {
        b.classList.toggle('on', Number(b.dataset.v) === sc);
      });
    }
    els.accessToken.value = settings.accessToken || '';
    els.searchProvider.value = settings.searchProvider || '';
    els.searchKey.value = settings.searchKey || '';
    els.searchBase.value = settings.searchBase || '';
    toggleSearchBase();
    els.modelStatus.textContent = rec ? '这个厂商已存过 Key' : '';
    document.getElementById('modelList').innerHTML = '';
    var all = document.querySelectorAll('#presets button');
    for (var i = 0; i < all.length; i++) {
      all[i].classList.toggle('on', normBase(all[i].dataset.base) === normBase(settings.baseUrl));
    }
    els.modal.hidden = false;
    setTimeout(function () { els.apiKey.focus(); }, 80);
  }

  function closeSettings() {
    els.modal.hidden = true;
  }

  function saveSettingsFromForm() {
    var baseUrl = els.baseUrl.value.trim();
    var model = els.model.value.trim();

    if (!baseUrl) {
      toast('接口地址不能为空');
      els.baseUrl.focus();
      return;
    }
    if (!model) {
      toast('模型名不能为空');
      els.model.focus();
      return;
    }

    var key = els.apiKey.value.trim();
    settings.byProvider[normBase(baseUrl)] = { key: key, model: model };

    settings = {
      baseUrl: baseUrl,
      apiKey: key,
      model: model,
      systemPrompt: els.system.value.trim(),
      accessToken: els.accessToken.value.trim(),
      searchProvider: els.searchProvider.value,
      searchKey: els.searchKey.value.trim(),
      searchBase: els.searchBase.value.trim(),
      webSearch: settings.webSearch,
      fontScale: (function () {
        var on = els.scale ? els.scale.querySelector('.on') : null;
        return on ? Number(on.dataset.v) : (Number(settings.fontScale) || 1);
      })(),
      maxCtx: (function () {
        var n = els.maxCtx ? parseInt(els.maxCtx.value, 10) : 20;
        if (!isFinite(n) || n < 0) n = 20;
        return Math.min(n, 60);
      })(),
      byProvider: settings.byProvider
    };

    applyReadScale();

    try {
      localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
    } catch (err) { /* 忽略 */ }

    els.badge.textContent = settings.model;
    closeSettings();
    toast('已保存');
  }

  /* ---------------- 模型列表 ---------------- */

  var fetching = false;

  function fillModelList(ids) {
    var list = document.getElementById('modelList');
    list.innerHTML = '';
    var frag = document.createDocumentFragment();
    for (var i = 0; i < ids.length; i++) {
      var opt = document.createElement('option');
      opt.value = ids[i];
      frag.appendChild(opt);
    }
    list.appendChild(frag);
  }

  function fetchModels() {
    if (fetching) return;

    var baseUrl = els.baseUrl.value.trim();
    if (!baseUrl) {
      toast('先填接口地址');
      els.baseUrl.focus();
      return;
    }

    var btn = document.getElementById('fetchModels');
    fetching = true;
    btn.disabled = true;
    btn.textContent = '拉取中…';
    els.modelStatus.textContent = '正在请求 ' + baseUrl + '/models';

    function done() {
      fetching = false;
      btn.disabled = false;
      btn.textContent = '拉取列表';
    }

    fetch('/api/models', {
      method: 'POST',
      headers: authHeaders(),
      body: JSON.stringify({ baseUrl: baseUrl, apiKey: els.apiKey.value.trim() })
    })
      .then(function (res) {
        return res.json().then(function (data) { return { ok: res.ok, data: data }; });
      })
      .then(function (r) {
        var data = r.data || {};
        if (data.error && /口令/.test(data.error)) openSettings();
        if (!r.ok || data.error) throw new Error(data.error || ('HTTP ' + r.status));
        var ids = data.models || [];
        if (!ids.length) throw new Error('这个接口没有返回模型列表');
        fillModelList(ids);
        els.modelStatus.textContent = '共 ' + ids.length + ' 个模型，点模型输入框可直接选';
        if (!els.model.value.trim()) els.model.value = ids[0];
        toast('拉到 ' + ids.length + ' 个模型');
        done();
      })
      .catch(function (err) {
        els.modelStatus.textContent = '拉取失败：' + ((err && err.message) || '网络错误');
        toast('拉取失败');
        done();
      });
  }

  /* ---------------- 小工具 ---------------- */

  function toast(text) {
    els.toast.textContent = text;
    els.toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      els.toast.classList.remove('show');
    }, 2200);
  }

  /* ---------------- 事件 ---------------- */

  els.input.addEventListener('input', function () {
    autoGrow();
    updateSendState();
  });

  els.input.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' || e.shiftKey) return;
    if (e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    sendMessage(els.input.value);
  });

  els.send.addEventListener('click', function () {
    sendMessage(els.input.value);
  });

  els.stop.addEventListener('click', function () {
    if (controller) controller.abort();
  });

  els.messages.addEventListener('scroll', function () {
    nearBottom = els.messages.scrollHeight - els.messages.scrollTop - els.messages.clientHeight < 80;
  });

  els.attachBtn.addEventListener('click', function () { els.fileInput.click(); });

  els.webBtn.addEventListener('click', function () {
    if (!settings.webSearch && !searchReady()) {
      openSettings();
      toast('先选一个搜索服务并填 Key');
      return;
    }
    settings.webSearch = !settings.webSearch;
    paintWebBtn();
    try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) { /* 忽略 */ }
    toast(settings.webSearch ? '联网搜索已开' : '联网搜索已关');
  });

  els.searchProvider.addEventListener('change', toggleSearchBase);
  els.fileInput.addEventListener('change', function () {
    addFiles(els.fileInput.files);
    els.fileInput.value = '';
  });

  document.addEventListener('paste', function (e) {
    var items = (e.clipboardData && e.clipboardData.items) || [];
    var files = [];
    for (var i = 0; i < items.length; i++) {
      if (items[i].kind === 'file' && /^image\//.test(items[i].type || '')) {
        var f = items[i].getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length) { e.preventDefault(); addFiles(files); }
  });

  document.getElementById('convosBtn').addEventListener('click', openConvos);
  if (els.scale) {
    els.scale.addEventListener('click', function (e) {
      var b = e.target.closest('button');
      if (!b) return;
      [].forEach.call(els.scale.children, function (x) { x.classList.remove('on'); });
      b.classList.add('on');
      settings.fontScale = Number(b.dataset.v) || 1;
      applyReadScale();
      try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (err) { /* 忽略 */ }
      toast('字号已改为「' + b.textContent + '」');
    });
  }

  function exportConv(kind) {
    var c = curConv();
    if (!c) { toast('没有可导出的对话'); return; }
    var stamp = new Date();
    var day = stamp.getFullYear() + '-' +
      ('0' + (stamp.getMonth() + 1)).slice(-2) + '-' + ('0' + stamp.getDate()).slice(-2);
    var base = (c.title || '对话').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 40) || '对话';
    var text, mime, ext;

    if (kind === 'json') {
      text = JSON.stringify({
        title: c.title || '',
        createdAt: c.createdAt,
        exportedAt: stamp.toISOString(),
        messages: c.messages.map(function (m) {
          return { role: m.role, content: m.content || '', images: m.images || [], sources: m.sources || [] };
        })
      }, null, 2);
      mime = 'application/json';
      ext = 'json';
    } else {
      text = '# ' + (c.title || '对话') + '\n\n' + day + '\n\n';
      c.messages.forEach(function (m) {
        text += (m.role === 'user' ? '## 我\n\n' : '## AI\n\n') + (m.content || '') + '\n\n';
        if (m.sources && m.sources.length) {
          text += m.sources.map(function (r, k) {
            return (k + 1) + '. [' + (r.title || r.url) + '](' + r.url + ')';
          }).join('\n') + '\n\n';
        }
      });
      mime = 'text/markdown';
      ext = 'md';
    }

    var blob = new Blob([text], { type: mime + ';charset=utf-8' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = base + '-' + day + '.' + ext;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 800);
    toast('已导出 ' + ext.toUpperCase());
  }

  document.getElementById('exportMd').addEventListener('click', function () { exportConv('md'); });
  document.getElementById('exportJson').addEventListener('click', function () { exportConv('json'); });

  document.getElementById('closeConvos').addEventListener('click', closeConvos);
  document.getElementById('editCancel').addEventListener('click', function () { cancelEdit(); });

  document.getElementById('newConvoBtn').addEventListener('click', function () {
    if (streaming) { toast('等这条回完再新建'); return; }
    var cur = curConv();
    if (cur && !cur.messages.length) { closeConvos(); setTimeout(function () { els.input.focus(); }, 80); return; }
    var c = mkConv([]);
    convos.unshift(c);
    currentId = c.id;
    pendingImages = [];
    renderAttach();
    setMessages(c.messages);
    cancelEdit();
    renderAll();
    persist();
    renderConvos();
    closeConvos();
    setTimeout(function () { els.input.focus(); }, 80);
  });

  els.convosModal.addEventListener('click', function (e) {
    if (e.target === els.convosModal) closeConvos();
  });

  document.getElementById('settingsBtn').addEventListener('click', openSettings);
  document.getElementById('themeBtn').addEventListener('click', toggleTheme);
  document.getElementById('saveSettings').addEventListener('click', saveSettingsFromForm);
  document.getElementById('cancelSettings').addEventListener('click', closeSettings);

  els.modal.addEventListener('click', function (e) {
    if (e.target === els.modal) closeSettings();
  });

  document.getElementById('presets').addEventListener('click', function (e) {
    var btn = e.target.closest('button[data-base]');
    if (!btn) return;
    var all = document.querySelectorAll('#presets button');
    for (var i = 0; i < all.length; i++) all[i].classList.remove('on');
    btn.classList.add('on');
    var restored = applyProvider(btn.dataset.base, btn.dataset.model);
    toast(restored ? ('已恢复 ' + btn.textContent.trim() + ' 的配置') : ('已填入 ' + btn.textContent.trim()));
  });

  els.baseUrl.addEventListener('change', function () {
    var rec = savedOf(els.baseUrl.value);
    if (!rec) return;
    if (!els.apiKey.value.trim() && rec.key) els.apiKey.value = rec.key;
    if (rec.model && !els.model.value.trim()) els.model.value = rec.model;
    els.modelStatus.textContent = '已恢复这个厂商上次的配置';
  });

  document.getElementById('fetchModels').addEventListener('click', fetchModels);

  document.getElementById('chips').addEventListener('click', function (e) {
    var btn = e.target.closest('button');
    if (!btn) return;
    sendMessage(btn.textContent.trim());
  });

  document.addEventListener('click', function (e) {
    var btn = e.target.closest('.copy');
    if (!btn) return;
    var pre = btn.closest('.code').querySelector('pre');
    if (!pre) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(pre.innerText).then(function () {
        btn.textContent = '已复制';
        setTimeout(function () { btn.textContent = '复制'; }, 1200);
      }).catch(function () { toast('复制失败，长按选择吧'); });
    }
  });

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    if (!els.convosModal.hidden) { closeConvos(); return; }
    if (!els.modal.hidden) closeSettings();
  });

  /* ---------------- 白天 / 黑夜 ---------------- */

  var THEME_KEY = 'flask-chat-theme';
  var themeBusy = false;

  function reducedMotion() {
    try { return window.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (e) { return false; }
  }

  function currentTheme() {
    return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
  }

  function paintTheme(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', theme === 'light' ? '#ffffff' : '#000000');
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) { /* 无痕模式下存不了，忽略 */ }
  }

  function toggleTheme() {
    // 动画期间锁死：双击会把上一段动画打断，结果就是"圆扩散了但没变色"
    if (themeBusy) return;
    var target = currentTheme() === 'dark' ? 'light' : 'dark';

    // 老浏览器 / 省电模式：直接换，不做动画，但绝不遮住界面
    if (!document.startViewTransition || reducedMotion()) {
      paintTheme(target);
      return;
    }

    var btn = document.getElementById('themeBtn');
    var box = btn.getBoundingClientRect();
    var x = Math.round(box.left + box.width / 2);
    var y = Math.round(box.top + box.height / 2);
    var vw = document.documentElement.clientWidth;
    var vh = document.documentElement.clientHeight;
    var radius = Math.round(Math.sqrt(Math.pow(Math.max(x, vw - x), 2) + Math.pow(Math.max(y, vh - y), 2)) + 8);

    // 先记下圆心，给 CSS 里的初始 0 半径用
    document.documentElement.style.setProperty('--vt-x', x + 'px');
    document.documentElement.style.setProperty('--vt-y', y + 'px');

    themeBusy = true;
    var finished_one = false;
    var fallback = null;

    function finish() {
      if (finished_one) return;
      finished_one = true;
      if (fallback) { clearTimeout(fallback); fallback = null; }
      themeBusy = false;
      // 兜底：动画被跳过或没生效时，主题也必须真的换过去
      if (currentTheme() !== target) paintTheme(target);
    }

    var vt;
    try {
      vt = document.startViewTransition(function () {
        paintTheme(target);
        // 强制刷一次样式，保证新快照里已经是新配色
        void document.documentElement.offsetHeight;
      });
    } catch (e) {
      paintTheme(target);
      themeBusy = false;
      return;
    }

    // 固定锁 820ms（动画 720ms），不依赖任何 promise：
    // VT 的内置动画被我们设成 none，finished 会立刻 resolve，锁早了就会被双击打断
    fallback = setTimeout(finish, 820);

    vt.ready.then(function () {
      var anim;
      try {
        anim = document.documentElement.animate(
          {
            clipPath: [
              'circle(0px at ' + x + 'px ' + y + 'px)',
              'circle(' + radius + 'px at ' + x + 'px ' + y + 'px)'
            ]
          },
          {
            duration: 720,
            easing: 'cubic-bezier(0.65, 0, 0.35, 1)',
            pseudoElement: '::view-transition-new(root)'
          }
        );
      } catch (e) { finish(); return; }
      // 结束时机交给上面的定时器，这里不等动画自己的 promise
      if (!anim) { finish(); }
    }).catch(function () { /* ready 失败：动画没起来的，等定时器兜底换色 */ });
  }

  /* ---------------- 启动 ---------------- */

  load();
  renderAll();
  paintWebBtn();
  updateSendState();
  autoGrow();

  // 顶栏底色的系统同步：首帧主题在 head 里已经定好，这里补一下状态栏颜色
  (function () {
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', currentTheme() === 'light' ? '#ffffff' : '#000000');
    var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;
    if (mq && mq.addEventListener) {
      mq.addEventListener('change', function () {
        var picked = null;
        try { picked = localStorage.getItem(THEME_KEY); } catch (e) {}
        if (picked === 'light' || picked === 'dark') return; // 用户手动选过，就不跟随系统
        paintTheme(mq.matches ? 'light' : 'dark');
      });
    }
  })();

  if (!settings.apiKey && !isLocal(settings.baseUrl)) {
    setTimeout(function () {
      if (!settings.apiKey) openSettings();
    }, 500);
  }

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js').catch(function () { /* 忽略注册失败 */ });
    });
  }
})();
</script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# 上游接口辅助
# ---------------------------------------------------------------------------


def _assert_safe_url(url):
    """拒绝指向内网 / 本机其他端口 / 保留地址的地址（SSRF 过滤）。"""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("接口地址只支持 http / https")
    host = parts.hostname or ""
    if not host:
        raise ValueError("接口地址里没有主机名")
    if host.lower() in LOCAL_HOSTS:
        return  # 本机 Ollama 之类，放行
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise ValueError("解析不了这个域名：%s" % host)
    for info in infos:
        addr = str(info[4][0])
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not ip.is_global:
            raise ValueError("这个地址指向内网或保留网段（%s），已拒绝" % addr)


def _normalize_base(raw):
    base = str(raw or "").strip()
    if not base:
        raise ValueError("接口地址不能为空")
    if not base.startswith(("http://", "https://")):
        base = "https://" + base
    base = base.rstrip("/")
    _assert_safe_url(base)
    return base


def _chat_url(base):
    return base if base.lower().endswith("/chat/completions") else base + "/chat/completions"


def _error_message(raw, status):
    try:
        data = json.loads(raw)
        error = data.get("error")
        if isinstance(error, dict):
            error = error.get("message") or error.get("msg")
        if isinstance(error, str) and error.strip():
            return error.strip()
        if isinstance(data.get("message"), str):
            return data["message"]
    except (json.JSONDecodeError, AttributeError, TypeError):
        pass
    text = " ".join(str(raw or "").split())
    return text[:300] or "上游返回 %s" % status


def _sse(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _apply_event(raw, state, out):
    """把上游的一条 SSE data 转成前端用的简化事件，返回是否结束。"""
    if raw == "[DONE]":
        return True
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(obj, dict):
        return False

    if obj.get("error"):
        out.append({"type": "error", "message": _error_message(json.dumps(obj), 200)})
        return True

    choices = obj.get("choices") or [{}]
    choice = choices[0] if isinstance(choices[0], dict) else {}
    delta = choice.get("delta") or {}

    reasoning = delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        out.append({"type": "reasoning", "text": reasoning})

    content = delta.get("content")
    if isinstance(content, str) and content:
        out.append({"type": "delta", "text": content})

    if choice.get("finish_reason"):
        state["finish"] = choice["finish_reason"]
    if obj.get("usage"):
        state["usage"] = obj["usage"]

    return False


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@app.get("/")
def index():
    # 页面本身不缓存：改了 UI 之后浏览器/Service Worker 才不会一直塞旧版
    html = INDEX_HTML.replace('<span class="ver">v1.5</span>', '<span class="ver">v%s</span>' % VERSION)
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.get("/manifest.json")
def manifest():
    body = json.dumps(MANIFEST, ensure_ascii=False, indent=2)
    return Response(
        body,
        mimetype="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js")
def service_worker():
    return Response(
        SW_JS,
        mimetype="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/icon-192.png")
def icon_192():
    return Response(
        base64.b64decode(ICON_192_B64),
        mimetype="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/icon-512.png")
def icon_512():
    return Response(
        base64.b64decode(ICON_512_B64),
        mimetype="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/health")
def health():
    return jsonify(ok=True, name="flask-api-chat")


@app.get("/api/version")
def version():
    return jsonify(version=VERSION, name="flask-api-chat")


@app.post("/api/models")
def api_models():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    try:
        base = _normalize_base(data.get("baseUrl"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    url = base if base.lower().endswith("/models") else base + "/models"
    headers = {"Accept": "application/json"}
    key = str(data.get("apiKey") or "").strip()
    if key:
        headers["Authorization"] = "Bearer " + key

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        return jsonify(error=_error_message(body, exc.code)), exc.code
    except Exception as exc:  # noqa: BLE001
        return jsonify(error="连接失败：%s" % exc), 502

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return jsonify(error="上游返回的模型列表不是合法 JSON"), 502

    items = payload.get("data") if isinstance(payload, dict) else None
    if items is None and isinstance(payload, dict):
        items = payload.get("models")
    ids = []
    for item in items or []:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
    return jsonify(models=sorted(set(i for i in ids if i.strip())))


SEARCH_PROVIDERS = ("bocha", "tavily", "searxng")


def _search_bocha(key, query, count):
    body = json.dumps(
        {"query": query, "summary": True, "count": count, "freshness": "noLimit"},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.bochaai.com/v1/web-search",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
        obj = json.loads(resp.read().decode("utf-8", "replace"))
    pages = (((obj or {}).get("data") or {}).get("webPages") or {}).get("value") or []
    out = []
    for item in pages:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": str(item.get("name") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "snippet": str(item.get("summary") or item.get("snippet") or "").strip(),
            }
        )
    return out


def _search_tavily(key, query, count):
    body = json.dumps(
        {
            "api_key": key,
            "query": query,
            "max_results": count,
            "search_depth": "basic",
            "include_answer": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
        obj = json.loads(resp.read().decode("utf-8", "replace"))
    out = []
    for item in (obj or {}).get("results") or []:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": str(item.get("title") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "snippet": str(item.get("content") or "").strip(),
            }
        )
    return out


def _search_searxng(base, query, count):
    base = _normalize_base(base)
    qs = urllib.parse.urlencode({"q": query, "format": "json", "language": "zh-CN"})
    url = base + ("/search?" if base.lower().endswith("/search") else "/search?") + qs
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
        obj = json.loads(resp.read().decode("utf-8", "replace"))
    out = []
    for item in (obj or {}).get("results") or []:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": str(item.get("title") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "snippet": str(item.get("content") or "").strip(),
            }
        )
    return out


@app.post("/api/search")
def api_search():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}

    provider = str(data.get("provider") or "").strip().lower()
    if provider not in SEARCH_PROVIDERS:
        return jsonify(error="不支持的搜索服务：%s" % (provider or "空")), 400

    query = str(data.get("query") or "").strip()
    if not query:
        return jsonify(error="搜索内容不能为空"), 400
    if len(query) > 400:
        query = query[:400]

    try:
        count = int(data.get("count") or 6)
    except (TypeError, ValueError):
        count = 6
    count = max(1, min(count, 10))

    key = str(data.get("apiKey") or "").strip()
    base = str(data.get("baseUrl") or "").strip()

    if provider in ("bocha", "tavily") and not key:
        return jsonify(error="先用 %s 的 API Key" % provider), 400
    if provider == "searxng" and not base:
        return jsonify(error="SearXNG 要填实例地址"), 400

    try:
        if provider == "bocha":
            results = _search_bocha(key, query, count)
        elif provider == "tavily":
            results = _search_tavily(key, query, count)
        else:
            results = _search_searxng(base, query, count)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return jsonify(error=_error_message(raw, exc.code)), exc.code
    except urllib.error.URLError as exc:
        return jsonify(error="连不上搜索服务：%s" % (exc.reason,)), 502
    except socket.timeout:
        return jsonify(error="搜索超时，换网络或稍后再试"), 504
    except Exception as exc:  # noqa: BLE001
        return jsonify(error="搜索失败：%s" % exc), 502

    clean = []
    seen = set()
    for item in results:
        url = item.get("url") or ""
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        clean.append(
            {
                "title": (item.get("title") or url)[:120],
                "url": url[:800],
                "snippet": " ".join((item.get("snippet") or "").split())[:400],
            }
        )
        if len(clean) >= count:
            break

    if not clean:
        return jsonify(error="这个搜索服务没有返回结果", results=[]), 200
    return jsonify(results=clean, provider=provider)


@app.post("/api/chat")
def api_chat():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}

    try:
        base = _normalize_base(data.get("baseUrl"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    model = str(data.get("model") or "").strip()
    if not model:
        return jsonify(error="模型名不能为空"), 400

    raw_messages = data.get("messages")
    if not isinstance(raw_messages, list):
        raw_messages = []

    messages = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("system", "user", "assistant"):
            continue
        try:
            content = _clean_content(item.get("content"), allow_image=(role == "user"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if content:
            messages.append({"role": role, "content": content})

    # 顺序很重要：先放用户自己的 systemPrompt，再放搜索资料，
    # 这样搜索资料不会把 systemPrompt 挤掉
    system_prompt = str(data.get("systemPrompt") or "").strip()
    if system_prompt and not any(m["role"] == "system" for m in messages):
        messages.insert(0, {"role": "system", "content": system_prompt})

    search_context = str(data.get("searchContext") or "").strip()
    if search_context:
        if len(search_context) > 20000:
            search_context = search_context[:20000]
        pos = 1 if messages and messages[0]["role"] == "system" else 0
        messages.insert(pos, {"role": "system", "content": search_context})

    if not any(m["role"] == "user" for m in messages):
        return jsonify(error="缺少用户消息"), 400

    payload = {"model": model, "messages": messages, "stream": True}
    temperature = data.get("temperature")
    try:
        temperature = float(temperature)
        if 0 <= temperature <= 2:
            payload["temperature"] = temperature
    except (TypeError, ValueError):
        pass

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    key = str(data.get("apiKey") or "").strip()
    if key:
        headers["Authorization"] = "Bearer " + key

    req = urllib.request.Request(_chat_url(base), data=body, headers=headers, method="POST")

    def generate():
        yield ": connected\n\n"

        try:
            upstream = urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            yield _sse({"type": "error", "status": exc.code, "message": _error_message(raw, exc.code)})
            return
        except urllib.error.URLError as exc:
            yield _sse({"type": "error", "message": "连不上接口地址：%s" % (exc.reason,)})
            return
        except socket.timeout:
            yield _sse({"type": "error", "message": "接口地址超时，没响应"})
            return
        except Exception as exc:  # noqa: BLE001
            yield _sse({"type": "error", "message": "连接失败：%s" % exc})
            return

        state = {"finish": None, "usage": None}

        try:
            content_type = upstream.headers.get("Content-Type", "")

            # 有些服务不理会 stream:true，直接回一段 JSON，兼容一下
            if "application/json" in content_type:
                raw = upstream.read().decode("utf-8", "replace")
                try:
                    obj = json.loads(raw)
                    if not isinstance(obj, dict):
                        raise ValueError("not an object")
                except (json.JSONDecodeError, ValueError):
                    yield _sse({"type": "error", "message": "上游返回了无法解析的内容"})
                    return

                choices = obj.get("choices") or [{}]
                choice = choices[0] if isinstance(choices[0], dict) else {}
                message = choice.get("message") or {}

                if message.get("reasoning_content"):
                    yield _sse({"type": "reasoning", "text": str(message["reasoning_content"])})
                if message.get("content"):
                    yield _sse({"type": "delta", "text": str(message["content"])})
                yield _sse(
                    {
                        "type": "done",
                        "finishReason": choice.get("finish_reason"),
                        "usage": obj.get("usage"),
                    }
                )
                return

            buffer = ""
            finished = False

            while not finished:
                # read1：有多少读多少，别等缓冲区填满，否则会把流式输出攒到最后
                chunk = upstream.read1(1024) if hasattr(upstream, "read1") else upstream.read(1024)
                if not chunk:
                    break

                buffer += chunk.decode("utf-8", "replace")

                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.rstrip("\r")
                    if not line.startswith("data:"):
                        continue

                    event_data = line[5:].strip()
                    if not event_data:
                        continue

                    events = []
                    finished = _apply_event(event_data, state, events)
                    for event in events:
                        yield _sse(event)

                    if finished:
                        break

            # 处理末尾没带换行的最后一条
            if not finished:
                tail = buffer.strip()
                if tail.startswith("data:"):
                    events = []
                    _apply_event(tail[5:].strip(), state, events)
                    for event in events:
                        yield _sse(event)

        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass

        yield _sse({"type": "done", "finishReason": state["finish"], "usage": state["usage"]})

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


if __name__ == "__main__":
    print("\n  API 聊天 v%s（Flask + PWA）" % VERSION)
    print("  访问口令：%s" % ACCESS_TOKEN)
    print("  （来源：%s；改它就直接改这个值或设 CHAT_TOKEN）" % TOKEN_SOURCE)
    print("  本机访问: http://127.0.0.1:%d" % PORT)
    if HOST == "0.0.0.0":
        print("  局域网访问: http://<本机局域网 IP>:%d" % PORT)
    print("  Ctrl+C 停止\n")
    app.run(host=HOST, port=PORT, threaded=True, debug=False)
