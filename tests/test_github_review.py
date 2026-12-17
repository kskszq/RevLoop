import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agentic_fake import enable_agentic_service
from evoagent.api import ApiHandler
from evoagent.batch_review import ReviewConflict
from evoagent.config import Settings
from evoagent.github import GitHubClient
from evoagent.github_review import parse_pr_url
from evoagent.models import Finding, ReviewReport, Severity
from evoagent.service import ReviewService


URL = "https://github.com/Org/Repo/pull/7"
DIFF = "--- a/a.py\n+++ b/a.py\n@@ -5 +5 @@\n-old_value\n+new_value\n"


def snapshot(head="a", base="b", minute=0):
    return {"head": {"sha": head * 40}, "base": {"sha": base * 40},
            "updated_at": f"2026-12-17T08:{minute:02d}:00Z"}


class PullReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        settings = Settings(
            host="127.0.0.1", port=8080, db_path=str(Path(temp.name) / "test.db"), max_diff_bytes=100000,
            max_steps=8, timeout_seconds=10, llm_base_url="", llm_api_key="", llm_model="",
            github_webhook_secret="", github_token="", auto_post_review=False,
        )
        self.service = enable_agentic_service(ReviewService(settings))
        self.addCleanup(self.service.queue.close)
        self.service.queue.submit = Mock()
        self.github = self.service.github = Mock(spec=GitHubClient)
        self.github.get_pull_request.return_value = snapshot()
        self.github.fetch_diff.return_value = DIFF
        self.service.store.save_repository_publication("default", "org/repo", "off")
        self.store = self.service.store
        self.pr = self.service.github_review

    def api(self, path, body=None, tenant="default", permissions=("review", "manage")):
        handler = ApiHandler.__new__(ApiHandler)
        handler.path, handler.service = path, self.service
        principal = SimpleNamespace(tenant_id=tenant, username="tester", can=permissions.__contains__)

        def require(permission):
            if not principal.can(permission):
                raise PermissionError("permission denied")
            return principal

        handler._authenticate_or_send = lambda _: principal
        handler._principal = require
        handler._read_body = lambda **kwargs: json.dumps(body).encode()
        result = []
        handler._send_json = lambda status, value: result.append((status, value))
        handler.do_GET() if body is None else handler.do_POST()
        return result[0]

    def webhook(self, pull, delivery="event"):
        return self.service.handle_github_pull_request({
            "action": "synchronize", "repository": {"full_name": "Org/Repo"},
            "number": 7, "pull_request": pull,
        }, delivery, "digest")

    def test_import_and_webhook_share_snapshot_and_one_queue_message(self):
        status, first = self.api("/v1/reviews/github", {"pr_url": URL + "/files?view=all"})
        self.assertEqual(202, status, first)
        self.assertFalse(first["duplicate"])
        task_id = first["task_id"]
        for result in [self.webhook(snapshot()), self.webhook(snapshot()), self.pr.enqueue_url(URL, "default")]:
            self.assertTrue(result["duplicate"])
            self.assertEqual(task_id, result["task_id"])
        self.service.queue.submit.assert_called_once()
        self.service._process_queued(self.service.queue.submit.call_args.args[0])
        self.github.upsert_comment.assert_not_called()
        self.assertEqual("SUCCESS", self.store.get(task_id)["state"])
        self.assertEqual("SUCCESS", self.pr.enqueue_url(URL, "default")["state"])
        self.assertEqual("SUCCESS", self.webhook(snapshot())["state"])
        self.service.queue.submit.assert_called_once()
        self.assertEqual("https://github.com/org/repo/pull/7", self.api(f"/v1/tasks/{task_id}/progress")[1]["github_url"])

    def test_history_tracks_base_and_head_and_ignores_late_webhook(self):
        first = self.webhook(snapshot())["task_id"]
        second = self.webhook(snapshot(base="c", minute=2), "second")["task_id"]
        third = self.webhook(snapshot(head="d", base="c", minute=3), "third")["task_id"]
        late = self.webhook(snapshot(head="e", minute=1), "late")["task_id"]
        self.assertEqual(4, len({first, second, third, late}))
        history = self.api(f"/v1/tasks/{third}/workbench")[1]["history"]
        self.assertEqual([third, second, late, first], [row["id"] for row in history])
        for task_id in [first, second, late]:
            progress = self.api(f"/v1/tasks/{task_id}/progress")[1]
            self.assertTrue(progress["stale"])
            self.assertFalse(progress["actions"]["fix"])
            with self.assertRaises(ReviewConflict):
                self.service.resume_task(task_id)
        self.assertFalse(self.api(f"/v1/tasks/{third}/progress")[1]["stale"])
        self.assertEqual(404, self.api(f"/v1/tasks/{third}/workbench", tenant="other")[0])

    def test_queue_failure_can_be_redelivered_without_creating_another_task(self):
        self.service.queue.submit.side_effect = RuntimeError("queue unavailable")
        with self.assertRaises(RuntimeError):
            self.webhook(snapshot())
        self.assertIsNone(self.store.get_webhook("event"))
        self.service.queue.submit.side_effect = None
        retried = self.webhook(snapshot())
        self.assertTrue(retried["duplicate"])
        self.assertEqual(2, self.service.queue.submit.call_count)
        self.assertEqual(1, len(self.store.list_tasks(10)))

    def test_reject_invalid_urls_and_enforce_tenant_grants_before_fetch(self):
        for url in ["http://github.com/org/repo/pull/7", URL + "/edit", "https://example.org/a/b/pull/7",
                    "https://github.com/a/../pull/7", "https://github.com/a/b/pull/0"]:
            with self.assertRaises(ValueError):
                parse_pr_url(url)
        self.assertEqual(403, self.api("/v1/reviews/github", {"pr_url": URL}, tenant="other")[0])
        self.assertEqual(403, self.api("/v1/reviews/github", {"pr_url": URL}, permissions=())[0])
        self.github.get_pull_request.assert_not_called()
        self.store.grant_repository("other", "Org/Repo")
        other = self.pr.enqueue_url(URL, "other")
        default = self.pr.enqueue_url(URL, "default")
        self.assertNotEqual(other["task_id"], default["task_id"])
        self.github.get_pull_request.return_value = {"head": {"sha": "short"}}
        self.assertEqual(400, self.api("/v1/reviews/github", {"pr_url": URL})[0])

    def test_settings_require_manage_and_override_global_default(self):
        path = "/v1/review-settings"
        query = path + "?repository=Org%2FRepo"
        body = {"repository": "Org/Repo", "publication": "inline"}
        self.assertEqual(403, self.api(path, body, permissions=("review",))[0])
        self.assertEqual(403, self.api(query, permissions=("review",))[0])
        self.assertEqual(400, self.api(path, {**body, "publication": "other"})[0])
        self.assertEqual(200, self.api(path, body)[0])
        self.assertEqual("inline", self.api(query)[1]["publication"])
        self.assertEqual("off", self.pr.publication_policy("other", "org/repo"))
        with patch.object(self.service, "settings", SimpleNamespace(auto_post_review=True)):
            self.assertEqual("summary", self.pr.publication_policy("default", "org/another"))
            self.assertEqual(200, self.api(path, {**body, "publication": "off"})[0])
            self.assertEqual("off", self.api(query)[1]["publication"])

    def task_and_report(self, mode):
        self.store.save_repository_publication("default", "org/repo", mode)
        task_id = self.pr.enqueue_url(URL, "default")["task_id"]
        self.store.save_task_payload(task_id, DIFF)
        findings = [Finding("CHECK", Severity.LOW, "Title", "Explanation", "a.py", line,
                            "private evidence", "", "", line_side=side)
                    for line, side in [(5, "old"), (5, "new"), (8, "new")]]
        return self.store.get(task_id), ReviewReport("org/repo", 7, "Review summary", "low", findings)

    def test_summary_only_excludes_evidence_and_duplicate_delivery(self):
        task, report = self.task_and_report("summary")
        self.pr.publish(task, report, {})
        self.pr.publish(task, report, {})
        self.github.upsert_comment.assert_called_once()
        url, body, _ = self.github.upsert_comment.call_args.args
        self.assertEqual("https://api.github.com/repos/org/repo/issues/7", url)
        self.assertIn("Review summary", body)
        self.assertNotIn("private evidence", body)
        self.assertNotIn("Explanation", body)
        self.github.publish_inline_findings.assert_not_called()

    def test_inline_requires_diff_anchor_and_uses_correct_side(self):
        task, report = self.task_and_report("inline")
        self.github.publish_inline_findings.return_value = {"inline_posted": 2, "inline_skipped": 0}
        self.pr.publish(task, report, {})
        self.github.upsert_comment.assert_called_once()
        repo, number, head, rows = self.github.publish_inline_findings.call_args.args
        self.assertEqual(("org/repo", 7, "a" * 40), (repo, number, head))
        self.assertEqual(["LEFT", "RIGHT"], [item["side"] for item in rows])
        self.assertNotEqual(rows[0]["marker"], rows[1]["marker"])
        result = self.api("/v1/tasks/" + task["id"] + "/progress")[1]["publication"]
        self.assertEqual((2, 1), (result["inline_posted"], result["inline_skipped"]))

    def test_moved_commit_blocks_publication(self):
        task, report = self.task_and_report("inline")
        self.github.get_pull_request.return_value = snapshot(base="c")
        self.pr.publish(task, report, {})
        self.github.upsert_comment.assert_not_called()
        self.github.publish_inline_findings.assert_not_called()
        self.assertTrue(self.api("/v1/tasks/" + task["id"] + "/progress")[1]["stale"])

    def test_stale_fix_stops_before_creating_a_branch(self):
        task_id = self.webhook(snapshot())["task_id"]
        self.service._process_queued(self.service.queue.submit.call_args.args[0])
        self.github.get_pull_request.return_value = snapshot(head="c")
        with patch.object(self.service.fixer, "create_fix_commits") as fix:
            with self.assertRaises(ReviewConflict):
                self.service.create_fix(task_id, tenant_id="default")
            fix.assert_not_called()
        self.assertTrue(self.api(f"/v1/tasks/{task_id}/progress")[1]["stale"])

    def test_failed_publication_preserves_report_for_retry(self):
        self.store.save_repository_publication("default", "org/repo", "summary")
        task_id = self.webhook(snapshot())["task_id"]
        message = self.service.queue.submit.call_args.args[0]
        self.github.upsert_comment.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            self.service._process_queued(message)
        self.assertEqual("SUCCESS", self.store.get(task_id)["state"])
        self.assertEqual("failed", self.api(f"/v1/tasks/{task_id}/progress")[1]["publication"]["state"])
        self.github.upsert_comment.side_effect = None
        with patch.object(self.service.batch_review, "run", side_effect=AssertionError("review repeated")):
            self.service._process_queued(message)
        self.assertEqual("published", self.api(f"/v1/tasks/{task_id}/progress")[1]["publication"]["state"])


class GitHubCommentTests(unittest.TestCase):
    def test_paginated_summary_upsert_and_inline_deduplication(self):
        client = GitHubClient("")
        issue = "https://api.github.com/repos/org/repo/issues/7"
        with patch.object(client, "_request") as request:
            request.side_effect = [[{"body": "other"}] * 100, [{"id": 42, "body": "marker\nold"}], {}]
            client.upsert_comment(issue, "new", "marker")
            self.assertIn("page=2", request.call_args_list[1].args[1])
            self.assertEqual(("PATCH", "https://api.github.com/repos/org/repo/issues/comments/42"),
                             request.call_args.args[:2])
        with patch.object(client, "_request") as request:
            request.side_effect = [[{"body": "marker\nexisting", "commit_id": "a" * 40}], {}]
            row = {"marker": "marker", "body": "text", "path": "a.py", "line": 5, "side": "RIGHT"}
            result = client.publish_inline_findings("org/repo", 7, "a" * 40, [row, {**row, "marker": "other"}])
            self.assertEqual(2, request.call_count)
            self.assertEqual(2, result["inline_posted"])
            self.assertFalse(request.call_args.kwargs["retry"])
