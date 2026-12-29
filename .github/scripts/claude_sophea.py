"""Job-local Messages endpoint for Claude Code's read-only Sophea review."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
from urllib.parse import urlsplit

import claude_review_runner as runner
from review_execution import SOPHEA_CHAT_URL

MAX_REQUEST_BYTES = 16 * 1024 * 1024


def _events(message):
    """Translate a complete, validated Chat Completions turn into Messages SSE."""
    usage = message["usage"]
    yield {"type": "message_start", "message": {
        **message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 0},
    }}
    for index, block in enumerate(message["content"]):
        if block["type"] == "tool_use":
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        yield {"type": "content_block_start", "index": index, "content_block": start}
        yield {"type": "content_block_delta", "index": index, "delta": delta}
        yield {"type": "content_block_stop", "index": index}
    yield {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
           "usage": {"output_tokens": usage["output_tokens"]}}
    yield {"type": "message_stop"}


class MessagesHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_):
        # Never log incoming URLs, headers, prompts or provider responses.
        return

    def _reply(self, status, body, content_type="application/json", retry_after=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status, retry_after=None):
        error = {"type": "error", "error": {"type": "api_error", "message": f"Review request failed ({status})"}}
        self._reply(status, json.dumps(error).encode(), retry_after=retry_after)

    def do_POST(self):
        if urlsplit(self.path).path != "/v1/messages":
            return self._error(404)
        token = self.headers.get("Authorization", "").removeprefix("Bearer ") or self.headers.get("x-api-key", "")
        if not token or not secrets.compare_digest(token.encode(), os.environ["SOPHEA_LOCAL_TOKEN"].encode()):
            return self._error(401)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_REQUEST_BYTES:
                return self._error(413)
            payload = json.loads(self.rfile.read(size))
            model = payload["model"]
            if model != os.environ["CLAUDE_REVIEW_MODEL"] or not model.endswith(":free"):
                return self._error(400)
            self._complete(payload)
        except (ValueError, KeyError, TypeError, AttributeError):
            self._error(400)

    def _complete(self, payload):
        key = os.environ.get("SOPHEA_API_KEY", "").strip()
        if not key:
            return self._error(401)
        try:
            result = runner.request_message(SOPHEA_CHAT_URL, key, payload, int(os.environ["API_TIMEOUT_MS"]) / 1000)
        except runner.RateLimitFailure as error:
            return self._error(429, error.details.get("retry_after_seconds"))
        except runner.ReviewFailure as error:
            return self._error(int(str(error)[5:]) if str(error).startswith("http_") else 502)
        message = {**result, "id": "msg_" + secrets.token_hex(12), "type": "message",
                   "model": payload["model"], "role": "assistant", "stop_sequence": None}
        if payload.get("stream"):
            body = "".join(f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n' for event in _events(message))
            self._reply(200, body.encode(), "text/event-stream")
        else:
            self._reply(200, json.dumps(message).encode())


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), MessagesHandler) as server:
        print(server.server_port, flush=True)
        server.serve_forever()
