import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agentic_fake import FakeAgenticClient, enable_agentic_service
from evoagent.batch_review import BatchReview, ReviewConflict
from evoagent.config import Settings
from evoagent.llm import JsonChatClient, ModelResponseError
from evoagent.report import to_markdown
from evoagent.review_batches import parse_changes, plan_batches, token_bound
from evoagent.service import ReviewService
from evoagent.task_queue import PermanentTaskError


DIFF = "--- a/a.py\n+++ b/a.py\n@@ -5 +5 @@\n-old_value\n+new_value\n"


class ReviewBatchTests(unittest.TestCase):
    def test_large_lines_and_deletions_are_preserved(self):
        old = "old_" * 1000
        new = "ä中x" * 2000
        diff = (f"--- a/previous name.txt\n+++ b/new name.txt\n@@ -10 +28 @@\n-{old}\n+{new}\n"
                "--- a/removed.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-removed content\n"
                "diff --git a/picture.png b/picture.png\nBinary files a/picture.png and b/picture.png differ\n")
        batches, excluded = plan_batches(diff, 410)
        changed = [item for batch in batches for item in parse_changes(batch["diff"])[0]]
        self.assertTrue(all(token_bound(batch["diff"]) <= 410 for batch in batches))
        self.assertEqual(old, "".join(item.text for item in changed if item.side == "-" and item.line == 10))
        self.assertEqual(new, "".join(item.text for item in changed if item.side == "+" and item.line == 28))
        self.assertEqual(["removed content"], [item.text for item in changed if item.old_path == "removed.txt"])
        self.assertEqual([{"path": "picture.png", "kind": "binary"}], excluded)

    def test_inconsistent_hunk_cannot_be_marked_covered(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            plan_batches("--- a/a\n+++ b/a\n@@ -1,2 +1,2 @@\n-old\n+new\n", 410)

    def test_adaptive_split_preserves_original_long_line_offsets(self):
        content = "0123456789" * 1000
        batches, _ = plan_batches(f"--- a/a\n+++ b/a\n@@ -2,0 +3 @@\n+{content}\n", 800)
        plan = {"batches": batches}
        parent = batches[1]
        original_offset = parent["ranges"][0]["offset"]
        self.assertGreater(original_offset, 0)
        last_id = max(batch["id"] for batch in batches)
        self.assertTrue(BatchReview._split_batch(plan, 1))
        children = [batch for batch in plan["batches"] if batch["id"] > last_id]
        self.assertEqual(original_offset, children[0]["ranges"][0]["offset"])
        self.assertEqual(parse_changes(parent["diff"])[0][0].text, "".join(
            row.text for batch in children for row in parse_changes(batch["diff"])[0]
        ))


    def test_repository_signals_reorder_batches_without_dropping_changes(self):
        parts = [
            "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new\n",
            "--- a/base.py\n+++ b/base.py\n@@ -1 +1 @@\n-def old():\n+def updated():\n",
            "--- a/shared.py\n+++ b/shared.py\n@@ -1 +1 @@\n-def old():\n+def updated():\n",
        ]
        diff = "".join(parts)
        limit = max(token_bound(part) for part in parts) + 8
        baseline, metadata = plan_batches(diff, limit)
        self.assertEqual([1, 2, 3], [batch["id"] for batch in baseline])
        with tempfile.TemporaryDirectory() as root:
            for name in ("base.py", "shared.py"):
                (Path(root) / name).write_text("def updated():\n    pass\n", encoding="utf-8")
            fallback, _ = plan_batches(diff, limit, str(Path(root) / "missing"))
            (Path(root) / "consumer.py").write_text("from shared import updated\n", encoding="utf-8")
            ranked, ranked_metadata = plan_batches(diff, limit, root)

        self.assertEqual(baseline, fallback)
        self.assertEqual([3, 2, 1], [batch["id"] for batch in ranked])
        self.assertEqual(["consumer.py"], ranked[0]["structural_signals"][0]["importers"])
        self.assertEqual([], ranked[-1]["structural_signals"])
        self.assertEqual(metadata, ranked_metadata)
        self.assertEqual(baseline, [
            {key: value for key, value in batch.items() if key != "structural_signals"}
            for batch in sorted(ranked, key=lambda batch: batch["id"])
        ])

    def test_available_repository_with_no_evidence_keeps_batch_order(self):
        diff = "".join(
            f"--- a/{name}.py\n+++ b/{name}.py\n@@ -1 +1 @@\n-old\n+new\n"
            for name in ("first", "second")
        )
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "first.py").write_text("def invalid(\n", encoding="utf-8")
            batches, _ = plan_batches(diff, 80, root)
        self.assertEqual([1, 2], [batch["id"] for batch in batches])
        self.assertEqual([[], []], [batch["structural_signals"] for batch in batches])

    def test_model_response_failures_keep_distinct_codes(self):
        client = JsonChatClient("https://example.invalid", "test", "test")
        for raw, code in (
            (b"", "empty_http_response"),
            (b'{"choices":[{"message":{"content":""}}]}', "empty_model_content"),
            (b'{"choices":[{"message":{"content":"{"}}]}', "invalid_model_json"),
            (b'{"choices":[{"finish_reason":"length","message":{"content":"{"}}]}', "output_truncated"),
        ):
            with self.subTest(code=code), patch("evoagent.llm.urllib.request.urlopen") as request:
                request.return_value.__enter__.return_value.read.return_value = raw
                with self.assertRaises(ModelResponseError) as raised:
                    client.complete_json("lead", "system", "user")
                self.assertEqual(code, raised.exception.code)


class BatchedServiceTests(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.settings = Settings(
            host="127.0.0.1", port=8080, db_path=self.path, max_diff_bytes=100000,
            max_steps=8, timeout_seconds=10, llm_base_url="", llm_api_key="", llm_model="",
            github_webhook_secret="", github_token="", auto_post_review=False,
        )

    def tearDown(self):
        if hasattr(self, "service"):
            self.service.queue.close()
        os.unlink(self.path)

    def create_service(self, **options):
        self.service = enable_agentic_service(ReviewService(replace(self.settings, **options)))
        return self.service

    def test_service_passes_repository_signals_into_agent_context(self):
        service = self.create_service()
        observed = []

        class Client(FakeAgenticClient):
            def complete_json(self, role, system, user, ledger=None, max_tokens=None):
                task = json.loads(json.loads(user)["task"])
                if role == "lead" and task.get("phase") == "delegate":
                    observed.extend(task.get("change_overview", {}).get("structural_signals", []))
                return super().complete_json(role, system, user, ledger, max_tokens=max_tokens)

        service.chat_client = Client()
        diff = "--- a/shared.py\n+++ b/shared.py\n@@ -1 +1 @@\n-def old():\n+def updated():\n"
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "shared.py").write_text("def updated():\n    pass\n", encoding="utf-8")
            (Path(root) / "consumer.py").write_text("from shared import updated\n", encoding="utf-8")
            report = service.create_review("org/repo", diff, repository_root=root)["report"]

        self.assertTrue(report["execution"]["coverage"]["complete"])
        self.assertEqual([{"path": "shared.py", "line": 1, "kind": "FunctionDef",
                           "importers": ["consumer.py"]}], observed)

    def test_failed_review_exports_partial_ranges_and_reuses_completed_batches(self):
        service = self.create_service()
        calls = []
        reject_second = True

        class Client(FakeAgenticClient):
            def complete_json(self, role, system, user, ledger=None, max_tokens=None):
                task = json.loads(json.loads(user)["task"])
                batch = task.get("change_overview", {}).get("batch_id")
                calls.append((role, task.get("phase"), batch))
                if reject_second and batch and batch != 1 and task.get("phase") == "delegate":
                    raise ModelResponseError(self.provider, "invalid_model_json")
                return super().complete_json(role, system, user, ledger, max_tokens=max_tokens)

        service.chat_client = Client()
        diff = "".join(
            f"--- a/file{i}.txt\n+++ b/file{i}.txt\n@@ -1 +1 @@\n-old\n+{'abcde' * 400}\n"
            for i in range(4)
        )
        with self.assertRaises(ModelResponseError):
            service.create_review("org/repo", diff)
        task_id = service.store.list_tasks(1)[0]["id"]
        details = service.batch_review.details(service.store.get(task_id))
        self.assertFalse(details["coverage"]["complete"])
        self.assertFalse(details["actions"]["accept"])
        with self.assertRaises(ReviewConflict):
            service.accept_review(task_id, "default", "reviewer", "wrong-revision")
        partial = to_markdown(details["partial_report"])
        self.assertIn("**Reviewed batch", partial)
        self.assertIn("**Unreviewed batch", partial)
        complete_ids = {batch["id"] for batch in details["coverage"]["batches"]
                        if batch["status"] == "completed"}

        before_resume = len(calls)
        reject_second = False
        service.resume_task(task_id)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            task = service.store.get(task_id)
            if task["state"] == "SUCCESS":
                break
            time.sleep(.03)
        self.assertEqual("SUCCESS", task["state"], task["error"])
        self.assertFalse(complete_ids & {bid for _, _, bid in calls[before_resume:]})
        self.assertTrue(task["report"]["execution"]["coverage"]["complete"])

        detail = service.batch_review.details(task)
        self.assertTrue(detail["actions"]["accept"])
        accepted = service.accept_review(task_id, "default", "reviewer", detail["report_revision"])
        self.assertEqual(accepted, service.accept_review(task_id, "default", "second", detail["report_revision"]))
        self.assertEqual("reviewer", accepted["actor"])
        with self.assertRaises(ValueError):
            service.accept_review(task_id, "other", "second", detail["report_revision"])

    def test_pr_diff_must_match_both_commits_before_and_after_fetch(self):
        service = self.create_service()
        pull = {"head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}, "diff_url": "https://example.invalid"}
        payload = {"repository": {"full_name": "org/repo"}, "number": 7, "action": "synchronize", "pull_request": pull}
        for number, side in enumerate(("head", "base"), start=7):
            payload["number"] = number
            with self.subTest(side=side), patch.object(service.queue, "submit") as submit, patch.object(service, "github") as github:
                result = service.handle_github_pull_request(payload, "delivery-" + side, "hash")
                task_id = result["task_id"]
                self.assertEqual(pull["head"]["sha"], service.store.get(task_id)["input"]["head_sha"])
                github.get_pull_request.side_effect = [pull, {**pull, side: {"sha": "c" * 40}}]
                github.fetch_diff.return_value = DIFF
                with self.assertRaises(PermanentTaskError):
                    service._process_queued(submit.call_args.args[0])
                github.fetch_diff.assert_called_once_with(f"https://api.github.com/repos/org/repo/pulls/{number}")
                header = service.workbench.header(task_id, "default")
                self.assertTrue(service.workbench.progress(header, True, True)["stale"])
                self.assertIsNone(service.store.get_task_payload(task_id))

    def test_budget_pause_resumes_without_repeating_completed_batches(self):
        service = self.create_service(review_task_token_budget=6200)
        calls = []

        class Client(FakeAgenticClient):
            def complete_json(self, role, system, user, ledger=None, max_tokens=None):
                task = json.loads(json.loads(user)["task"])
                calls.append((task.get("phase"), task.get("change_overview", {}).get("batch_id")))
                ledger.record_model(role, self.provider, self.model, {"input_tokens": 250, "output_tokens": 50}, 1)
                return super().complete_json(role, system, user, None, max_tokens=max_tokens)

        service.chat_client = Client()
        diff = "".join(
            f"--- a/file{i}.txt\n+++ b/file{i}.txt\n@@ -1 +1 @@\n-old\n+{'abcde' * 600}\n"
            for i in range(12)
        )
        result = service.create_review("org/repo", diff)
        task_id = result["task_id"]
        self.assertEqual("PAUSED_BUDGET", result["state"])
        paused = service.batch_review.details(service.store.get(task_id))
        completed = {b["id"] for b in paused["coverage"]["batches"] if b["status"] == "completed"}
        self.assertTrue(completed)
        self.assertFalse(paused["partial_report"]["execution"]["coverage"]["complete"])
        self.assertLessEqual(paused["budget"]["charged_tokens"], paused["budget"]["limit"])
        with self.assertRaisesRegex(ValueError, "additional_tokens is required"):
            service.resume_task(task_id)
        with patch.object(service.queue, "submit", side_effect=RuntimeError("queue unavailable")):
            with self.assertRaisesRegex(RuntimeError, "queue unavailable"):
                service.resume_task(task_id, additional_tokens=40000)
        restored = service.batch_review.details(service.store.get(task_id))
        self.assertEqual("PAUSED_BUDGET", restored["state"])
        self.assertEqual(6200, restored["budget"]["limit"])

        before_resume = len(calls)
        service.resume_task(task_id, additional_tokens=40000)
        deadline = time.monotonic() + 10
        task = service.store.get(task_id)
        while task["state"] not in {"FAILED", "SUCCESS"} and time.monotonic() < deadline:
            time.sleep(.03)
            task = service.store.get(task_id)
        self.assertEqual("SUCCESS", task["state"], task["error"])
        self.assertTrue(task["report"]["execution"]["coverage"]["complete"])
        self.assertFalse(completed & {bid for _, bid in calls[before_resume:]})
        self.assertFalse(any(phase == "overview" for phase, _ in calls[before_resume:]))

    def test_invalid_action_is_retried_once_and_exposed_on_failure(self):
        service = self.create_service()
        requests = []

        class Client(FakeAgenticClient):
            def complete_json(self, role, system, user, ledger=None, max_tokens=None):
                task = json.loads(json.loads(user)["task"])
                if task.get("phase") == "delegate":
                    requests.append(system)
                    ledger.record_model(role, self.provider, self.model, {"input_tokens": 80, "output_tokens": 10}, 1)
                    return {"action": "unsupported"}
                return super().complete_json(role, system, user, ledger, max_tokens=max_tokens)

        service.chat_client = Client()
        with self.assertRaises(ModelResponseError) as raised:
            service.create_review("org/repo", DIFF)
        self.assertEqual("invalid_action", raised.exception.code)
        self.assertEqual(2, len(requests))
        self.assertIn("required complete JSON object", requests[1])
        task = service.store.get(service.store.list_tasks(1)[0]["id"])
        self.assertEqual("invalid_action", service.batch_review.details(task)["error_code"])

    def test_provider_input_limit_splits_and_reviews_full_diff(self):
        service = self.create_service()
        received = []

        class Client(FakeAgenticClient):
            def complete_json(self, role, system, user, ledger=None, max_tokens=None):
                task = json.loads(json.loads(user)["task"])
                if task.get("phase") == "delegate" and len(task["diff"]) > 1200:
                    raise ModelResponseError(self.provider, "context_length_exceeded")
                if role == "security":
                    received.append(task["diff"])
                return super().complete_json(role, system, user, ledger, max_tokens=max_tokens)

        service.chat_client = Client()
        old, new = "a" * 1300, "z" * 1300
        diff = f"--- a/test.txt\n+++ b/test.txt\n@@ -7 +8 @@\n-{old}\n+{new}\n"
        report = service.create_review("org/repo", diff)["report"]
        rows = [row for batch in received for row in parse_changes(batch)[0]]
        self.assertEqual(old, "".join(row.text for row in rows if row.side == "-" and row.line == 7))
        self.assertEqual(new, "".join(row.text for row in rows if row.side == "+" and row.line == 8))
        self.assertTrue(report["execution"]["coverage"]["complete"])
        self.assertIn("old line 7", to_markdown(report))
