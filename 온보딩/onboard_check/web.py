"""공개 상품 페이지 자료를 입력하고 판정 결과를 보는 로컬 화면.

    python -m onboard_check web            → http://127.0.0.1:8765 를 브라우저로 연다

이 PC 안에서만 열린다(127.0.0.1). 입력한 자료는 어디에도 보내지 않고 저장하지도 않는다.
"""
from __future__ import annotations

import json
import os
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import page_input as pi
from .engine import Engine

HERE = os.path.dirname(os.path.abspath(__file__))


def judge(rules: dict, page: dict) -> dict:
    product = pi.build(page)
    result = Engine(rules).run(product)
    return {"name": product["text"]["name"], "groups": pi.groups(result),
            "facts": product["facts"], "unknown": product["unknown"]}


def make_handler(rules_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.split("?")[0] in ("/", "/index.html"):
                with open(os.path.join(HERE, "ui.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            else:
                self._send(404, "not found", "text/plain; charset=utf-8")

        def do_POST(self):
            if self.path != "/judge":
                return self._send(404, "not found", "text/plain; charset=utf-8")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                page = json.loads(self.rfile.read(n).decode("utf-8"))
                with open(rules_path, encoding="utf-8") as f:  # 규칙을 고치면 바로 반영되게 매번 읽는다
                    rules = json.load(f)
                out = judge(rules, page)
            except FileNotFoundError:
                out = {"error": f"규칙 파일이 없음: {rules_path}. 먼저 convert 명령으로 만드세요."}
            except Exception as e:
                out = {"error": f"{type(e).__name__}: {e}"}
            self._send(200, json.dumps(out, ensure_ascii=False), "application/json; charset=utf-8")

    return Handler


def serve(rules_path, port=8765, open_browser=True):
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(rules_path))
    url = f"http://127.0.0.1:{port}"
    print(f"열림: {url}  (끄려면 Ctrl+C)")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
