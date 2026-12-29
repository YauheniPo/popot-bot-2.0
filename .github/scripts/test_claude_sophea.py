"""Claude Code's local Messages adapter and preflight contract."""
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import ai_review_preflight as preflight
import claude_sophea as adapter
import review_execution


class SopheaTests(unittest.TestCase):
    def setUp(self):
        server = adapter.ThreadingHTTPServer(("127.0.0.1", 0), adapter.MessagesHandler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.env = {
            "CLAUDE_REVIEW_PROVIDER": "sophea", "CLAUDE_REVIEW_MODEL": "test:free",
            "DIRECT_REVIEW_PROVIDER": "sophea", "DIRECT_REVIEW_MODEL": "test:free",
            "SOPHEA_LOCAL_PORT": str(server.server_port), "SOPHEA_LOCAL_TOKEN": "local",
            "SOPHEA_API_KEY": "upstream", "API_TIMEOUT_MS": "10000",
            "CLAUDE_REVIEW_BASE_URL": "https://other.invalid",
        }
        self.enterContext(mock.patch.dict(os.environ, self.env, clear=True))
        self.url = f"http://127.0.0.1:{server.server_port}"

    def post(self, payload, path="/v1/messages?beta=true", key="local"):
        request = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                         headers={"x-api-key": key})
        return urllib.request.urlopen(request, timeout=3)

    def test_preflight_routes_through_adapter_and_validates_actual_tool_and_json(self):
        replies = [
            {"content": [{"type": "tool_use", "name": "review_model_preflight", "id": "call",
                          "input": {"status": "ok"}}], "stop_reason": "tool_use"},
            {"content": [{"type": "text", "text": '{"summary":"Ready","findings":[],"thread_verdicts":[]}'}],
             "stop_reason": "end_turn"},
        ]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            adapter.runner, "request_message", side_effect=replies,
        ) as send:
            output = Path(directory) / "output"
            os.environ["GITHUB_OUTPUT"] = str(output)
            self.assertEqual(preflight.main(["--probe", "claude"]), 0)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["primary_ready"], "true")
        self.assertEqual(values["anthropic_base_url"], self.url)
        self.assertEqual(send.call_count, 2)
        for request in send.call_args_list:
            self.assertEqual(request.args[:2], (review_execution.SOPHEA_CHAT_URL, "upstream"))
            self.assertNotIn("tool_choice", request.args[2])
            self.assertEqual(request.args[3], 10)
        report = review_execution.claude_execution_report(self.env)
        self.assertIn(review_execution.SOPHEA_CHAT_URL, report.summary())

    def test_unavailable_adapter_does_not_block_independent_fallback(self):
        os.environ.update(SOPHEA_LOCAL_PORT="", SOPHEA_LOCAL_TOKEN="", DIRECT_REVIEW_FALLBACK_PROVIDER="openrouter",
                          DIRECT_REVIEW_FALLBACK_MODEL="other:free", OPENROUTER_API_KEY="backup")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(preflight, "_request_probe_response") as send:
            send.side_effect = [
                {"content": [{"type": "tool_use", "name": "review_model_preflight", "input": {"status": "ok"}}]},
                {"content": [{"type": "text", "text": '{"summary":"Ready","findings":[],"thread_verdicts":[]}'}]},
            ]
            output = Path(directory) / "output"
            os.environ["GITHUB_OUTPUT"] = str(output)
            self.assertEqual(preflight.main(["--probe", "claude"]), 0)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["primary_ready"], "false")
        self.assertEqual(values["fallback_ready"], "true")
        self.assertEqual(values["secondary_anthropic_base_url"], "https://openrouter.ai/api")
        self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer backup")

    def test_messages_stream_preserves_tool_arguments_text_and_usage(self):
        blocks = [{"type": "text", "text": "reading"},
                  {"type": "tool_use", "id": "call", "name": "Read", "input": {"file_path": "example.py"}}]
        usage = {"input_tokens": 203, "output_tokens": 28}
        reply = {"content": blocks, "stop_reason": "tool_use", "usage": usage}
        with mock.patch.object(adapter.runner, "request_message", return_value=reply), \
                self.post({"model": "test:free", "stream": True}) as response:
            self.assertEqual(response.headers["Content-Type"], "text/event-stream")
            data = response.read()
        events = [json.loads(line[5:]) for line in data.splitlines() if line.startswith(b"data:")]
        self.assertEqual(events[0]["message"]["usage"]["input_tokens"], 203)
        self.assertEqual(events[-2]["usage"]["output_tokens"], 28)
        parsed = adapter.runner._stream_response(io.BytesIO(data), mock.Mock())
        self.assertEqual(parsed["content"], blocks)
        self.assertEqual(parsed["stop_reason"], "tool_use")

    def test_sdk_history_preserves_system_and_mixed_tool_results(self):
        payload = adapter.runner._chat_payload({
            "model": "test:free", "max_tokens": 500, "system": [{"type": "text", "text": "policy"}],
            "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "read", "content": [{"type": "text", "text": "diff"}]},
                {"type": "text", "text": "finish"},
            ]}],
        })
        self.assertEqual(payload["messages"], [{"role": "system", "content": "policy"},
                         {"role": "tool", "tool_call_id": "read", "content": "diff"},
                         {"role": "user", "content": "finish"}])
        stream = io.BytesIO(b'data: {"choices":[{"delta":{"content":"done"},"finish_reason":"stop"}]}\n'
                            b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":3}}\n'
                            b'data: [DONE]\n')
        result = adapter.runner._chat_stream_response(stream, mock.Mock())
        self.assertEqual(result["usage"], {"input_tokens": 12, "output_tokens": 3})

    def test_rejects_bad_credentials_routes_sizes_and_models_before_network(self):
        with mock.patch.object(adapter.runner, "request_message") as send:
            for status, body, args in (
                (404, {}, {"path": "/v1/messages/count_tokens"}), (401, {}, {"key": "other"}),
                (400, {}, {}), (400, {"model": "other:free"}, {}),
            ):
                with self.subTest(status=status), self.assertRaises(urllib.error.HTTPError) as raised:
                    self.post(body, **args)
                self.assertEqual(raised.exception.code, status)
                raised.exception.close()
            with mock.patch.object(adapter, "MAX_REQUEST_BYTES", 1), self.assertRaises(urllib.error.HTTPError) as raised:
                self.post({})
            self.assertEqual(raised.exception.code, 413)
            raised.exception.close()
            os.environ["SOPHEA_API_KEY"] = ""
            with self.assertRaises(urllib.error.HTTPError) as raised:
                self.post({"model": "test:free"})
            self.assertEqual(raised.exception.code, 401)
            raised.exception.close()
            send.assert_not_called()

    def test_translates_provider_errors_without_returning_private_details(self):
        for error, status in (
            (adapter.runner.RateLimitFailure({"retry_after_seconds": 30}), 429),
            (adapter.runner.ReviewFailure("http_403"), 403),
            (adapter.runner.ReviewFailure("provider_stream_incomplete"), 502),
        ):
            with mock.patch.object(adapter.runner, "request_message", side_effect=error), \
                    self.assertRaises(urllib.error.HTTPError) as raised:
                self.post({"model": "test:free"})
            with raised.exception as response:
                self.assertEqual(response.code, status)
                if status == 429:
                    self.assertEqual(response.headers["Retry-After"], "30")
                self.assertNotIn(b"upstream", response.read())

    def test_adapter_binds_only_ephemeral_loopback(self):
        with mock.patch("http.server.ThreadingHTTPServer") as create, mock.patch("sys.stdout", new_callable=io.StringIO):
            runpy.run_path(adapter.__file__, run_name="__main__")
        self.assertEqual(create.call_args.args[0], ("127.0.0.1", 0))
        create.return_value.__enter__.return_value.serve_forever.assert_called_once()

    def test_only_local_adapter_receives_upstream_secret(self):
        workflow = yaml.safe_load((Path(__file__).parents[1] / "workflows/pr-ai-review.yml").read_text())
        steps = workflow["jobs"]["claude-code-plugin-review"]["steps"]
        for step in steps:
            if step.get("id") == "sophea":
                self.assertIn("secrets.SOPHEA_API_KEY", step["env"]["SOPHEA_API_KEY"])
            else:
                self.assertNotIn("secrets.SOPHEA_API_KEY", str(step))
            if step.get("id", "").startswith("claude_review_primary"):
                self.assertIn("steps.sophea.outputs.token", step["with"]["anthropic_api_key"])
            if step.get("id", "").startswith("claude_review_fallback"):
                self.assertNotIn("steps.sophea.outputs.token", str(step))
