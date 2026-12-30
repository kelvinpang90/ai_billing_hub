"""A stand-in for Anthropic, run as a container next to the stack (AIH-TASK-343).

只用标准库，由测试栈以 `python /provider.py` 启动。请求正文里第一条消息的文字是
`<编号> <拖慢秒数> <填充>`：收齐正文后给这个编号记一次，拖够秒数再回一份完整的 Anthropic 应答，
应答的文字就是编号，负载据此确认拿到的是自己的那一份。

`GET /calls` 返回「编号 → 收到次数」，`GET /sources` 返回「编号 → 最近一次是从哪个地址来的」，据此认
是哪个接口在处理。都只在内存里，容器重建就清零。
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 9000

_calls: Counter[str] = Counter()
_sources: dict[str, str] = {}
_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        pass

    def _answer(self, document: object) -> None:
        body = json.dumps(document).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        with _lock:
            answer = dict(_sources if self.path == "/sources" else _calls)
        self._answer(answer)

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        content = request["messages"][0]["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        request_id, delay, _padding = text.split(" ", 2)
        with _lock:
            _calls[request_id] += 1
            _sources[request_id] = self.client_address[0]
        time.sleep(float(delay))
        self._answer(
            {
                "id": "msg_deploy_test",
                "type": "message",
                "role": "assistant",
                "model": request["model"],
                "content": [{"type": "text", "text": request_id}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            }
        )


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


if __name__ == "__main__":
    Server(("0.0.0.0", PORT), Handler).serve_forever()
