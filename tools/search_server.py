#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
轻量搜索服务（SearXNG 兼容）
============================

在 Termux 里跑一个只用标准库的搜索接口，给「API 聊天」的联网搜索用。
接口形状照抄 SearXNG：GET /search?q=关键词&format=json
数据来源是 Bing 的 RSS 输出，不需要 Key、不需要 Key 也不需要装依赖。

用法：
    python3 search_server.py                # 监听 127.0.0.1:8080
    SEARCH_PORT=9000 python3 search_server.py
    SEARCH_HOST=0.0.0.0 python3 search_server.py   # 想让局域网其他设备用

然后在聊天应用里：设置 → 联网搜索 → 选 SearXNG → 地址填 http://127.0.0.1:8080
"""

import json
import os
import socket
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("SEARCH_PORT", "8080"))
HOST = os.environ.get("SEARCH_HOST", "127.0.0.1")

UA = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
)

MAX_RESULTS = 10


def _clean(text, limit=400):
    text = " ".join((text or "").split())
    return text[:limit]


def bing_rss(query, count):
    """Bing 的 format=rss 输出，结构简单、反爬弱，最适合脚本用。"""
    qs = urllib.parse.urlencode({"q": query, "format": "rss", "count": count})
    req = urllib.request.Request(
        "https://cn.bing.com/search?" + qs,
        headers={
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
    root = ET.fromstring(raw)
    out = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue
        out.append(
            {
                "title": _clean(item.findtext("title"), 120) or link,
                "url": link,
                "content": _clean(item.findtext("description"), 400),
            }
        )
        if len(out) >= count:
            break
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        args = urllib.parse.parse_qs(parts.query)

        if parts.path.rstrip("/") in ("/health", ""):
            self._send(200, {"ok": True, "engine": "bing-rss"})
            return

        if parts.path.rstrip("/") != "/search":
            self._send(404, {"error": "只支持 /search"})
            return

        query = (args.get("q") or [""])[0].strip()
        if not query:
            self._send(400, {"error": "缺 q 参数"})
            return

        try:
            count = int((args.get("count") or ["6"])[0])
        except ValueError:
            count = 6
        count = max(1, min(count, MAX_RESULTS))

        try:
            results = bing_rss(query, count)
        except ET.ParseError:
            self._send(502, {"error": "Bing 返回的不是合法 RSS（可能被风控了）"})
            return
        except urllib.error.HTTPError as exc:
            self._send(502, {"error": "Bing 返回 %s" % exc.code})
            return
        except urllib.error.URLError as exc:
            self._send(502, {"error": "连不上 Bing：%s（先确认手机能上网）" % (exc.reason,)})
            return
        except socket.timeout:
            self._send(504, {"error": "Bing 超时"})
            return

        if not results:
            self._send(200, {"query": query, "number_of_results": 0, "results": []})
            return

        self._send(
            200,
            {
                "query": query,
                "number_of_results": len(results),
                "results": results,
            },
        )

    def log_message(self, fmt, *args):
        print("[search] " + (fmt % args))


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("轻量搜索服务已启动：http://%s:%s/search?q=测试&format=json" % (HOST, PORT))
    print("在聊天应用里选 SearXNG，地址填 http://%s:%s" % (HOST, PORT))
    print("Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
