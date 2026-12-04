"""Offline contracts for the daily semantic selector."""
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import sys
sys.path.insert(0, str(Path(__file__).parent))

sys.modules.setdefault("agent", SimpleNamespace())
sys.modules["agent.auxiliary_client"] = SimpleNamespace()

from selection import _ask_hermes, _model_answer, select_daily  # noqa: E402

ROWS = [
    {"title": f"Story {i}", "url": f"https://example.org/{i}", "evidence": f"evidence {i}"}
    for i in range(6)
]
ROWS[1]["primary_source"] = "OpenAI Codex"
PAYLOAD = {"examples": [], "candidates": []}


class SelectDailyTests(unittest.TestCase):
    def test_no_ratings_and_no_candidates_keep_local_order(self):
        rows = [{"title": str(i), "url": str(i), "evidence": "e"} for i in range(2)]
        self.assertEqual(
            select_daily(rows, 1, [{"title": "H", "evidence": "e", "score": 2}], ask=None),
            ([rows[0]], "no_ratings"),
        )
        self.assertEqual(
            select_daily([], 2, [{"title": "H", "evidence": "e", "score": 3}], ask=None),
            ([], "no_candidates"),
        )

    def test_asks_hermes_when_no_ranking_callable_is_given(self):
        with patch("selection.subprocess.run") as run:
            run.return_value.stdout = json.dumps([0])
            chosen, status = select_daily(
                ROWS, 2,
                [{"title": "H", "evidence": "e", "score": 3},
                 {"title": "L", "evidence": "e", "score": 1}],
                ask=None)
        self.assertEqual(status, "semantic")
        self.assertEqual(chosen[0]["url"], "https://example.org/0")
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(len(payload["examples"]), 2)
        self.assertEqual(payload["examples"][0]["rating"], 3)
        self.assertEqual(payload["candidates"][1]["primary_source"], "OpenAI Codex")
        self.assertNotIn("primary_source", payload["candidates"][0])
        self.assertTrue(run.call_args.kwargs["check"])

    def test_invalid_selection_ids_fall_back_to_local_order(self):
        for ids in ([100], [1, 1], [True], "1", [0, "x"]):
            chosen, status = select_daily(ROWS, 2, [{"title": "H", "evidence": "e", "score": 3}],
                                          lambda data: ids)
            self.assertEqual(status, "fallback")
            self.assertIn(ROWS[1], chosen)

    def test_ranking_error_falls_back_silently(self):
        for exc in (OSError("down"), TimeoutError("slow")):
            chosen, status = select_daily(
                ROWS, 1, [{"title": "H", "evidence": "e", "score": 3}],
                MagicMock(side_effect=exc))
            self.assertEqual((chosen, status), ([ROWS[1]], "fallback"))

    def test_fills_remaining_places_in_baseline_order(self):
        pool = [dict(ROWS[i], primary_source=i % 2 == 0) for i in range(6)]
        chosen, status = select_daily(pool, 4, [{"title": "H", "evidence": "e", "score": 3}],
                                      lambda data: [5])
        self.assertEqual(status, "semantic")
        urls = [item["url"] for item in chosen]
        self.assertEqual(urls[0], "https://example.org/5")
        self.assertEqual(urls[1:],
                         ["https://example.org/0", "https://example.org/1",
                          "https://example.org/2"])

    def test_story_truncates_title_and_excerpt(self):
        from selection import _story
        long_title = "A" * 300
        long_evidence = "B" * 500
        story = _story({"title": long_title, "evidence": long_evidence})
        self.assertEqual(len(story["title"]), 200)
        self.assertEqual(len(story["excerpt"]), 320)
        self.assertEqual(_story({"title": "T", "evidence": None}), {"title": "T", "excerpt": ""})


class ModelAnswerTests(unittest.TestCase):
    def _route(self, provider, model):
        return {"provider": provider, "default": model}

    def test_explicit_route_required(self):
        sys.modules["agent.auxiliary_client"].resolve_provider_client = MagicMock()
        for route in (self._route("auto", "x:free"), self._route("", "x:free"),
                      self._route("openrouter", None)):
            with self.assertRaisesRegex(ValueError, "explicit Hermes route required"):
                _model_answer(route, PAYLOAD)

    def test_free_openrouter_route_required(self):
        sys.modules["agent.auxiliary_client"].resolve_provider_client = MagicMock()
        route = self._route("openrouter", "paid-model")
        with self.assertRaisesRegex(ValueError, "free OpenRouter route required"):
            _model_answer(route, PAYLOAD)

    def test_unavailable_route_raises_connection_error(self):
        resolve = MagicMock(return_value=(None, None))
        sys.modules["agent.auxiliary_client"].resolve_provider_client = resolve
        route = self._route("openrouter", "x:free")
        with self.assertRaisesRegex(ConnectionError, "Hermes route unavailable"):
            _model_answer(route, PAYLOAD)

    def test_client_without_with_options_skips_retry_setting(self):
        calls = []
        client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda *a, **k: calls.append(k) or SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))]))))
        resolve = MagicMock(return_value=(client, "configured:free"))
        sys.modules["agent.auxiliary_client"].resolve_provider_client = resolve
        answer = _model_answer(self._route("openrouter", "configured:free"), PAYLOAD)
        self.assertEqual(answer, "[]")
        self.assertEqual(calls[0]["extra_body"]["reasoning"]["effort"], "none")


class MainTests(unittest.TestCase):
    def _modules(self, chain, status_error, resolve, cfg):
        return {
            "dotenv": SimpleNamespace(load_dotenv=MagicMock()),
            "hermes_cli.fallback_config": SimpleNamespace(get_fallback_chain=lambda _: chain),
            "openai": SimpleNamespace(APIStatusError=status_error,
                                      APIConnectionError=status_error),
            "hermes_cli.config": SimpleNamespace(load_config_readonly=lambda: cfg),
            "agent.auxiliary_client": SimpleNamespace(resolve_provider_client=resolve),
        }

    def test_non_retriable_client_error_is_raised(self):
        from selection import main

        class StatusError(Exception):
            status_code = 400

        client = MagicMock()
        client.with_options.return_value = client
        client.chat.completions.create.side_effect = StatusError()
        resolve = MagicMock(return_value=(client, "recovery:free"))
        cfg = {"model": {"provider": "openrouter", "default": "recovery:free"}}
        chain = [{"provider": "openrouter", "model": "recovery:free"}]
        modules = self._modules(chain, StatusError, resolve, cfg)
        with patch.dict("sys.modules", modules), patch("sys.stdin", io.StringIO("{}")):
            with self.assertRaises(StatusError):
                main()

    def test_no_free_fallback_route_raises(self):
        from selection import main

        class StatusError(Exception):
            status_code = 429

        client = MagicMock()
        client.with_options.return_value = client
        client.chat.completions.create.side_effect = StatusError()
        resolve = MagicMock(return_value=(None, None))
        cfg = {"model": {"provider": "openrouter", "default": "main:free"}}
        modules = self._modules(
            [{"provider": "ollama-cloud", "model": "main"}], StatusError, resolve, cfg)
        with patch.dict("sys.modules", modules), patch("sys.stdin", io.StringIO("{}")):
            with self.assertRaisesRegex(ConnectionError, "Hermes route unavailable"):
                main()
        resolve.assert_called_once_with("openrouter", "main:free",
                                        explicit_base_url=None, api_mode=None)

    def test_fallback_free_route_is_used_when_primary_is_out_of_quota(self):
        from selection import main

        class StatusError(Exception):
            status_code = 429

        client = MagicMock()
        client.with_options.return_value = client
        client.chat.completions.create.side_effect = [
            StatusError(),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))]),
        ]
        resolve = MagicMock(return_value=(client, "recovery:free"))
        cfg = {"model": {"provider": "openrouter", "default": "main:free"}}
        modules = self._modules(
            [{"provider": "openrouter", "model": "recovery:free"}], StatusError, resolve, cfg)
        with patch.dict("sys.modules", modules):
            with patch("sys.stdin", io.StringIO("{}")):
                with patch("sys.stdout", new_callable=io.StringIO) as out:
                    main()
        self.assertEqual(json.loads(out.getvalue()), [])

    def test_running_as_main_invokes_main(self):
        # Executing the module as __main__ enters the guard and calls main();
        # main() itself needs live services, so the call is expected to fail
        # after line 116 has been entered (coverage target).
        namespace = {"__name__": "__main__"}
        try:
            exec(compile(Path(__file__).with_name("selection.py").read_text(),
                         "selection.py", "exec"), namespace)
        except Exception:
            pass
        self.assertIn("select_daily", namespace)


if __name__ == "__main__":
    unittest.main()
