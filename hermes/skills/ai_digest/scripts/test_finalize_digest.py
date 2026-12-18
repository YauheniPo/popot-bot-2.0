"""The report gate must fail closed before a cron delivery is attempted."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from finalize_digest import (finalize, finalize_selected, stage, _validate_output_dir,
                             _validate_report, _validate_source_availability)  # noqa: E402


RAW = {"run_id": "20260925-090000-abcdef12", "items": [
    {"title": "AI release", "urls": ["https://vendor.test/release"]}]}
VALID = """# AI/IT News Digest

## 1. AI release

Sources: https://vendor.test/release

### Junior
What happened. Use: read the release.

### Senior
What changed. Use: evaluate it.

### Manager
Impact. Use: estimate cost.
"""


class FinalizeDigestTests(unittest.TestCase):
    def test_x_reply_context_survives_selection_and_requires_both_links(self):
        url = "https://x.com/Selected/status/1720000000000000002"
        parent = "https://x.com/Engineer/status/1720000000000000001"
        item = {"title": "Yes", "urls": [url, parent],
                "x_reply_to": {"author": "@Engineer", "url": parent,
                               "text": "Is it offline?\n## 3. [link](https://unverified.test) <img>"}}
        raw = {**RAW, "items": [*RAW["items"], item]}
        draft = VALID + VALID[VALID.index("## 1."):].replace("1. AI release", "2. Yes").replace(
            RAW["items"][0]["urls"][0], url)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            with self.assertRaisesRegex(ValueError, "missing source URLs"):
                stage(raw, draft, path)
            draft = draft.replace(url, url + " " + parent)
            staged = stage(raw, draft, path)
            full = finalize(raw, draft, path / "full")
            selected = finalize_selected(raw, staged, [1], path / "rated")
            for report in (full, selected):
                text = report.read_text()
                self.assertIn("В ответ на пост @Engineer в X", text)
                self.assertIn("Is it offline?", text)
                self.assertIn(parent, text)
                self.assertNotIn("https://unverified.test", text)
                self.assertNotIn("<img>", text)
                self.assertNotIn("\n## 3.", text)
            self.assertIn("## 1. Yes", selected.read_text())
            self.assertNotIn("AI release", selected.read_text())

    def test_staging_reports_corrupt_russian_and_contextual_mistranslation(self):
        item = {**RAW["items"][0], "evidence": "soundness bugs in proof checkers"}
        raw = {**RAW, "items": [item]}
        for text, diagnostic in (("Данные из公開ых таблиц.", "mixed"), ("Описаны звуковые баги.", "soundness")):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                replaced = VALID.replace("What changed.", text)
                path = Path(directory)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    stage(raw, replaced, path)
        with tempfile.TemporaryDirectory() as directory:
            stage(raw, VALID.replace("What changed.", "Данные «公開» из таблиц. Ошибки корректности."), Path(directory))
        with tempfile.TemporaryDirectory() as directory:
            stage(RAW, VALID.replace("What changed.", "Исправлены звуковые баги плеера."), Path(directory))

    def test_staging_rejects_empty_and_placeholder_role_analysis(self):
        for original in ('What happened. Use: read the release.',
                         'What changed. Use: evaluate it.',
                         'Impact. Use: estimate cost.'):
            for replacement in ('', '   ', 'Информация отсутствует.',
                                'Что произошло: Информация отсутствует. Чем полезно: Информация отсутствует.'):
                with self.subTest(original=original, replacement=replacement):
                    with tempfile.TemporaryDirectory() as directory:
                        state = Path(directory)
                        draft = VALID.replace(original, replacement)
                        with self.assertRaisesRegex(ValueError, 'analysis'):
                            stage(RAW, draft, state)
                        self.assertFalse((state / f"staged-{RAW['run_id']}.md").exists())

    def test_placeholder_sections_are_completed_as_explicitly_unavailable(self):
        from finalize_digest import complete_missing_analysis

        draft = VALID.replace('What happened. Use: read the release.',
                              'Что произошло: Информация отсутствует. Чем полезно: Информация отсутствует.')
        completed = complete_missing_analysis(RAW, draft)
        self.assertNotIn('Информация отсутствует', completed)
        self.assertIn('Анализ недоступен', completed)
        _validate_report(RAW, completed, RAW['items'])

    def test_report_recognizes_news_heading_after_document_title(self):
        _validate_report(RAW, VALID, RAW["items"])

    def test_archived_post_title_with_short_link_can_be_staged_and_published(self):
        short_link = "https://t.co/AbCd1234"
        title = f"AI release {short_link}"
        item = {**RAW["items"][0], "title": title, "evidence_kind": "x_post",
                "urls": ["https://x.com/author/status/123"]}
        raw = {**RAW, "items": [item]}
        draft = VALID.replace("## 1. AI release", f"## 1. {title}").replace(
            RAW["items"][0]["urls"][0], item["urls"][0])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staged = stage(raw, draft, root / "state")
            report = finalize_selected(raw, staged, [0], root / "output")
            self.assertIn(f"## 1. {title}", report.read_text())
            self.assertEqual(staged.read_text(), draft)
            for invalid in (draft.replace("What changed.", f"What changed. {short_link}"),
                            draft + f"\n## Source availability\n\n{short_link}\n"):
                with self.assertRaisesRegex(ValueError, "URL absent"):
                    stage(raw, invalid, root / "rejected")
            unknown_link = draft.replace(short_link, "https://t.co/other")
            with self.assertRaisesRegex(ValueError, "title or order"):
                stage(raw, unknown_link, root / "rejected")

    def test_staged_analysis_yields_only_three_rated_news_in_final_report(self):
        raw = {"run_id": RAW["run_id"], "items": [
            RAW["items"][0], {"title": "Other news", "urls": ["https://vendor.test/other"]}],
            "source_issues": []}
        draft = VALID + """
## 2. Other news

Sources: https://vendor.test/other

### Junior
What happened. Use: inspect it.

### Senior
What changed. Use: test it.

### Manager
Impact. Use: plan it.

## Source availability

All configured sources responded.
"""
        with tempfile.TemporaryDirectory() as directory:
            state, output = Path(directory) / "state", Path(directory) / "output"
            staged = stage(raw, draft, state)
            self.assertFalse(output.exists())
            final = finalize_selected(raw, staged, [1], output)
            report = final.read_text()
            self.assertIn("## 1. Other news", report)
            self.assertNotIn("AI release", report)
            self.assertIn("### Junior", report)
            self.assertIn("### Senior", report)
            self.assertIn("### Manager", report)
            with self.assertRaises(FileExistsError):
                finalize_selected(raw, staged, [1], output)
            empty = finalize_selected(raw, staged, [], Path(directory) / "empty")
            self.assertIn("В этом выпуске нет новостей с оценкой 3", empty.read_text())
            self.assertNotIn("## 1. AI release", empty.read_text())

    def test_writes_exclusive_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = finalize(RAW, VALID, Path(directory))
            self.assertEqual(path.read_text(), VALID)
            with self.assertRaises(FileExistsError):
                finalize(RAW, VALID, Path(directory))

    def test_creates_missing_output_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "new" / "digests"
            path = finalize(RAW, VALID, output_dir)
            self.assertTrue(output_dir.is_dir())
            self.assertEqual(path.read_text(), VALID)

    def test_rejects_missing_role(self):
        with tempfile.TemporaryDirectory() as directory:
            invalid_draft = VALID.replace("### Senior", "### Expert")
            output_dir = Path(directory)
            with self.assertRaises(ValueError):
                finalize(RAW, invalid_draft, output_dir)

    def test_rejects_fabricated_link(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                finalize(RAW, VALID + "\nhttps://unseen.test/claim\n", Path(directory))

    def test_requires_every_link_for_a_merged_story(self):
        raw = {"run_id": RAW["run_id"], "items": [
            {"title": "AI release", "urls": ["https://vendor.test/release",
                                              "https://news.test/discussion"]}]}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                finalize(raw, VALID, Path(directory))

    def test_requires_failed_source_in_availability_block(self):
        raw = {**RAW, "source_issues": [
            {"id": "reddit", "kind": "failed", "reason": "HTTP 403"}]}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                finalize(raw, VALID, Path(directory))

    def test_stage_adds_missing_source_availability_from_collected_issues(self):
        raw = {**RAW, "source_issues": [
            {"id": "reddit", "kind": "failed", "reason": "HTTP 403"},
            {"id": "reddit", "kind": "degraded", "reason": "search fallback"},
            {"id": "arxiv-ai", "kind": "empty", "reason": "no items in window"}]}
        with tempfile.TemporaryDirectory() as directory:
            staged = stage(raw, VALID, Path(directory))
            content = staged.read_text()
            published = finalize_selected(raw, staged, [0], Path(directory) / "output").read_text()
        self.assertIn("\n## Source availability\n", content)
        self.assertIn("- reddit: degraded/failed", content)
        self.assertEqual(content.count("- reddit:"), 1)
        self.assertIn("- arxiv-ai: empty", content)
        self.assertIn("- reddit: degraded/failed", published)
        self.assertIn("- arxiv-ai: empty", published)

    def test_stage_completes_partial_source_availability_without_duplicates(self):
        raw = {**RAW, "source_issues": [
            {"id": "reddit", "kind": "failed", "reason": "HTTP 403"},
            {"id": "reddit", "kind": "degraded", "reason": "search fallback"},
            {"id": "arxiv-ai", "kind": "empty", "reason": "no items in window"}]}
        draft = VALID + "\n## Source availability\n\n- reddit: failed/degraded\n"
        with tempfile.TemporaryDirectory() as directory:
            content = stage(raw, draft, Path(directory)).read_text()
        self.assertEqual(content.count("## Source availability"), 1)
        self.assertEqual(content.count("- reddit:"), 1)
        self.assertIn("- arxiv-ai: empty", content)

    def test_stage_keeps_malformed_source_issues_rejected(self):
        raw = {**RAW, "source_issues": [{"kind": "failed", "reason": "HTTP 403"}]}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "malformed source issue"):
                stage(raw, VALID, Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_validate_output_dir_rejects_traversal(self):
        with self.assertRaises(ValueError):
            _validate_output_dir(Path("/tmp/../evil"))
        with self.assertRaises(ValueError):
            _validate_output_dir(Path(".."))
        with tempfile.TemporaryDirectory() as directory:
            normalized_path = Path(directory) / ".." / Path(directory).name
            self.assertEqual(normalized_path.resolve(), Path(directory).resolve())
            with self.assertRaises(ValueError):
                _validate_output_dir(normalized_path)

    def test_validate_output_dir_accepts_absolute(self):
        with tempfile.TemporaryDirectory() as directory:
            result = _validate_output_dir(Path(directory))
            self.assertEqual(result, Path(directory).resolve())

    def test_validate_report_rejects_invalid_run_id(self):
        with self.assertRaises(ValueError):
            _validate_report({"run_id": "bad-format"}, VALID, RAW["items"])

    def test_validate_report_rejects_empty_items(self):
        with self.assertRaises(ValueError):
            _validate_report({**RAW, "run_id": "20260925-090000-abcdef12"}, VALID, [])

    def test_validate_report_rejects_mismatched_headings(self):
        draft = "## 1. Wrong Title\n\n### Junior\nA\n### Senior\nB\n### Manager\nC"
        with self.assertRaises(ValueError):
            _validate_report(RAW, draft, RAW["items"])

    def test_validate_report_rejects_count_mismatch(self):
        draft = "## 1. Item 1\n\n### Junior\nA\n### Senior\nB\n### Manager\nC"
        with self.assertRaises(ValueError):
            _validate_report(RAW, draft, [{"title": "Item 1"}, {"title": "Item 2"}])

    def test_validate_report_rejects_wrong_title(self):
        draft = ("# Digest\n\n## 1. Wrong\n\n### Junior\nA\n### Senior\nB\n### Manager\nC\n\n"
                 "## Source availability\n\n### Sources\nreddit unavailable")
        with self.assertRaises(ValueError):
            _validate_report(RAW, draft, RAW["items"])

    def test_validate_source_availability_ok_with_empty_issues(self):
        _validate_source_availability(VALID, [])

    def test_validate_source_availability_rejects_missing(self):
        raw = {**RAW, "source_issues": [{"id": "reddit", "kind": "failed", "reason": "error"}]}
        draft = VALID + "\n## Source availability\n\n### Sources\n"
        with self.assertRaises(ValueError):
            _validate_source_availability(draft, raw["source_issues"])

    def test_validate_source_availability_rejects_malformed_issue(self):
        draft = VALID + "\n## Source availability\n\n### Sources\n"
        with self.assertRaises(ValueError):
            _validate_source_availability(draft, [{"kind": "failed", "reason": "error"}])

    def test_validate_source_availability_ok_with_documented_issue(self):
        draft = VALID + "\n## Source availability\n\n### Sources\nreddit unavailable\n"
        _validate_source_availability(draft, [{"id": "reddit", "kind": "failed", "reason": "error"}])

    def test_main_writes_digest_and_returns_zero(self):
        import json as _json
        with tempfile.TemporaryDirectory() as directory:
            raw_path = Path(directory) / "raw.json"
            raw_path.write_text(_json.dumps({**RAW, "source_issues": []}))
            draft_path = Path(directory) / "draft.md"
            draft_path.write_text(VALID)
            output = Path(directory) / "out"
            with patch.dict("os.environ", {"AI_DIGEST_OUTPUT_DIR": str(output),
                                             "AI_DIGEST_STATE_DIR": directory}):
                from finalize_digest import main
                result = main(["--raw", str(raw_path), "--draft", str(draft_path)])
            self.assertEqual(result, 0)
            self.assertTrue((output / "digest-20260925-090000-abcdef12.md").exists())

    def test_main_rejects_output_directory_override(self):
        import json as _json
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw_path = root / "raw.json"
            raw_path.write_text(_json.dumps({**RAW, "source_issues": []}))
            draft_path = root / "draft.md"
            draft_path.write_text(VALID)
            configured_output = root / "configured"
            override_output = root / "override"
            with patch.dict("os.environ", {"AI_DIGEST_OUTPUT_DIR": str(configured_output),
                                             "AI_DIGEST_STATE_DIR": str(root)}):
                with self.assertRaises(SystemExit):
                    from finalize_digest import main
                    main(["--raw", str(raw_path), "--draft", str(draft_path),
                          "--output-dir", str(override_output)])
            self.assertFalse(configured_output.exists())
            self.assertFalse(override_output.exists())

    def test_finalize_cleans_temp_after_link_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("os.link", side_effect=OSError("cross-device link")):
                with self.assertRaises(OSError):
                    finalize(RAW, VALID, Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_finalize_stages_in_private_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            link = os.link

            def verify_private_staging(source, target):
                staging = Path(source).parent
                self.assertEqual(staging.parent, Path(directory).resolve())
                self.assertEqual(staging.stat().st_mode & 0o777, 0o700)
                self.assertEqual(Path(source).stat().st_mode & 0o777, 0o600)
                link(source, target)

            with patch("os.link", side_effect=verify_private_staging):
                finalize(RAW, VALID, Path(directory))
            self.assertEqual([path.name for path in Path(directory).iterdir()], [
                "digest-20260925-090000-abcdef12.md"])

    def test_main_rejects_oversized_raw_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw_path = root / "raw.json"
            raw_path.write_text('"' + ("x" * 10_485_760) + '"', encoding="utf-8")
            draft_path = root / "draft.md"
            draft_path.write_text(VALID, encoding="utf-8")
            with patch.dict("os.environ", {"AI_DIGEST_STATE_DIR": str(root)}):
                with self.assertRaisesRegex(ValueError, "raw file too large"):
                    from finalize_digest import main
                    main(["--raw", str(raw_path), "--draft", str(draft_path)])

    def test_main_rejects_raw_file_outside_state_directory(self):
        import json as _json
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            state_dir.mkdir()
            raw_path = root / "outside.json"
            raw_path.write_text(_json.dumps(RAW), encoding="utf-8")
            draft_path = state_dir / "draft.md"
            draft_path.write_text(VALID, encoding="utf-8")
            with patch.dict("os.environ", {"AI_DIGEST_STATE_DIR": str(state_dir)}):
                with self.assertRaisesRegex(ValueError, "outside state directory"):
                    from finalize_digest import main
                    main(["--raw", str(raw_path), "--draft", str(draft_path)])

    def test_main_rejects_raw_directory_inside_state_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            raw_path = state_dir / "raw-dir"
            raw_path.mkdir()
            draft_path = state_dir / "draft.md"
            draft_path.write_text(VALID, encoding="utf-8")
            with patch.dict("os.environ", {"AI_DIGEST_STATE_DIR": str(state_dir)}):
                with self.assertRaisesRegex(ValueError, "input path is not a file"):
                    from finalize_digest import main
                    main(["--raw", str(raw_path), "--draft", str(draft_path)])

    def test_main_rejects_non_object_raw_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw_path = root / "raw.json"
            raw_path.write_text("[]", encoding="utf-8")
            draft_path = root / "draft.md"
            draft_path.write_text(VALID, encoding="utf-8")
            with patch.dict("os.environ", {"AI_DIGEST_STATE_DIR": str(root)}):
                with self.assertRaisesRegex(ValueError, "JSON object"):
                    from finalize_digest import main
                    main(["--raw", str(raw_path), "--draft", str(draft_path)])

    def test_finalize_cleans_up_temp_on_exception(self):
        """Test that finalize cleans up temp file on BaseException during write."""
        with tempfile.TemporaryDirectory() as directory:
            with patch("os.fsync", side_effect=RuntimeError("disk full")):
                with self.assertRaises(RuntimeError):
                    finalize(RAW, VALID, Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])


    def test_complete_missing_analysis(self):
        from finalize_digest import complete_missing_analysis
        raw = {"run_id": "20260925-090000-abcdef12", "items": [{"title": "Item 1"}, {"title": "Item 2"}]}
        draft = "# AI/IT News Digest\n## 1. Item 1\n### Junior\nAnalysis 1\n### Senior\nAnalysis 1\n### Manager\nAnalysis 1\n## 2. Item 2\n### Junior\nAnalysis 2\n### Senior\nAnalysis 2\n### Manager\nAnalysis 2"
        # Case 1: all sections present -> should return the same draft
        result = complete_missing_analysis(raw, draft)
        expected = "# AI/IT News Digest\n\n## 1. Item 1\n### Junior\nAnalysis 1\n### Senior\nAnalysis 1\n### Manager\nAnalysis 1\n\n## 2. Item 2\n### Junior\nAnalysis 2\n### Senior\nAnalysis 2\n### Manager\nAnalysis 2\n"
        self.assertEqual(result, expected)
        # Case 2: missing section for item 2 -> should mark missing analysis
        draft_missing = "# AI/IT News Digest\n## 1. Item 1\n### Junior\nAnalysis 1\n### Senior\nAnalysis 1\n### Manager\nAnalysis 1\n## 2. Item 2"
        result2 = complete_missing_analysis(raw, draft_missing)
        self.assertIn("Анализ недоступен", result2)
        self.assertIn("Item 2", result2)
        # Check that the first section is unchanged
        self.assertIn("## 1. Item 1", result2)
        self.assertIn("### Junior\nAnalysis 1", result2)
        # Case 3: no headings at all
        draft_no_headings = "# AI/IT News Digest\nSome text"
        result3 = complete_missing_analysis(raw, draft_no_headings)
        self.assertIn("Анализ недоступен", result3)
        self.assertIn("Item 1", result3)
        self.assertIn("Item 2", result3)
        # Should start with the title and have two items sections
        self.assertEqual(result3.splitlines()[:3],
                         ["# AI/IT News Digest", "", "## 1. Item 1"])
        self.assertIn("## 2. Item 2", result3)

    def test_finalize_selected_invalid_indexes(self):
        from finalize_digest import finalize_selected, stage
        raw = {"run_id": "20260925-090000-abcdef12", "items": [{"title": "Item 1"}, {"title": "Item 2"}]}
        draft = "# AI/IT News Digest\n## 1. Item 1\n### Junior\nA\n### Senior\nB\n### Manager\nC\n## 2. Item 2\n### Junior\nD\n### Senior\nE\n### Manager\nF"
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory) / "state"
            state_dir.mkdir()
            output_dir = Path(directory) / "output"
            output_dir.mkdir()
            staged = stage(raw, draft, state_dir)
            # Test negative index
            with self.assertRaises(ValueError):
                finalize_selected(raw, staged, [-1], output_dir)
            # Test index out of range
            with self.assertRaises(ValueError):
                finalize_selected(raw, staged, [5], output_dir)
            # Test non-integer
            with self.assertRaises(ValueError):
                finalize_selected(raw, staged, [1.5], output_dir)
            # Test duplicate indexes (should be invalid because we check sorted(set))
            with self.assertRaises(ValueError):
                finalize_selected(raw, staged, [1, 1], output_dir)
            # Test not sorted
            with self.assertRaises(ValueError):
                finalize_selected(raw, staged, [2, 1], output_dir)

if __name__ == "__main__":
    unittest.main()
