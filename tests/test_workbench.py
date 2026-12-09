import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from evoagent.api import ApiHandler
from evoagent.batch_review import BatchReview, ENGINE, METER, PLAN, SNAPSHOT
from evoagent.models import Finding, ReviewReport, Severity, TaskState, TraceEvent
from evoagent.store import TaskStore, utc_now
from evoagent.workbench import ReviewWorkbench


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        import os
        self.store = TaskStore(os.path.join(temp.name, "reviews.db"))
        self.service = SimpleNamespace(
            store=self.store, settings=SimpleNamespace(review_task_token_budget=64000),
            batch_review=BatchReview(self.store, None, 64000),
        )
        self.service.workbench = ReviewWorkbench(self.service)

    def request(self, path, tenant="default"):
        handler = ApiHandler.__new__(ApiHandler)
        handler.service = self.service
        handler.path = path
        handler._authenticate_or_send = lambda _permission: SimpleNamespace(tenant_id=tenant, can=lambda _: True)
        response = []
        handler._send_json = lambda status, body: response.append((status, body))
        handler.do_GET()
        return response[0]

    def create(self, repository="org/repo", pull_request=7, tenant="default", **data):
        task_id = str(uuid4())
        self.store.create(task_id, repository, pull_request, data, tenant)
        return task_id

    def test_paged_list_combines_filters_and_enforces_repository_grants(self):
        self.store.grant_repository("default", "org/repo")
        ids = {self.create() for _ in range(21)}
        self.create(repository="org/hidden")
        self.create(tenant="other")
        self.create(pull_request=8)
        self.create(job_type="evolution")
        done = self.create()
        self.store.transition(done, TraceEvent(1, TaskState.SUCCESS, "done", utc_now()))
        filters = urlencode({"repository": "org/repo", "pull_request": 7, "state": "PENDING"})
        status, first = self.request("/api/tasks?page=1&" + filters)
        _, second = self.request("/api/tasks?page=2&" + filters)
        self.assertEqual(200, status)
        self.assertEqual(20, len(first["tasks"]))
        self.assertTrue(first["has_next"])
        self.assertFalse(second["has_next"])
        actual = [row["id"] for row in first["tasks"] + second["tasks"]]
        self.assertEqual(21, len(actual))
        self.assertEqual(ids, set(actual))
        _, unfiltered = self.request("/api/tasks?page=1")
        self.assertTrue(all(row["repository"] == "org/repo" for row in unfiltered["tasks"]))
        self.assertEqual(400, self.request("/api/tasks?page=0")[0])

    def test_progress_skips_full_task_and_diff_reads(self):
        task_id = self.create(review_engine=ENGINE, additional_budget_tokens=2000)
        self.store.save_checkpoint(task_id, SNAPSHOT, {"task_budget": 8000, "skills": ["not returned"]})
        self.store.save_checkpoint(task_id, PLAN, {"batches": [{"diff": "not returned"}]})
        self.store.save_checkpoint(task_id, METER, {"charged_tokens": 450})
        self.store.save_checkpoint(task_id, "review-v2-result-1", {"report": "not returned"})
        with patch.object(self.store, "get", side_effect=AssertionError("full task fetched")), \
             patch.object(self.store, "get_task_payload", side_effect=AssertionError("Diff fetched")):
            status, payload = self.request(f"/v1/tasks/{task_id}/progress")
        self.assertEqual(200, status)
        self.assertEqual({"total": 1, "completed": 1, "complete": True}, payload["coverage"])
        self.assertEqual({"limit": 10000, "charged_tokens": 450}, payload["budget"])
        self.assertNotIn("report", payload)
        self.assertNotIn("trace", payload)
        self.assertEqual(404, self.request(f"/v1/tasks/{task_id}/progress", "other")[0])

    def test_workbench_links_anchor_both_sides_and_fix_result_is_separate(self):
        task_id = self.create()
        diff = "--- a/a.py\n+++ b/a.py\n@@ -5 +5 @@\n-old_value\n+new_value\n"
        self.store.save_task_payload(task_id, diff)
        finding = Finding("CHECK", Severity.LOW, "Changed value", "details", "a.py", 5, "new_value", "", "")
        report = ReviewReport("org/repo", 7, "Reviewed", "low", [finding])
        self.store.succeed(task_id, report, TraceEvent(1, TaskState.SUCCESS, "done", utc_now()))
        self.store.save_checkpoint(task_id, "workbench-fix", {"branch": "review/fix"})
        status, page = self.request(f"/v1/tasks/{task_id}/workbench")
        self.assertEqual(200, status)
        item = page["report"]["findings"][0]
        self.assertEqual(item["id"], self.request(f"/v1/tasks/{task_id}/workbench")[1]["report"]["findings"][0]["id"])
        self.assertEqual("review/fix", page["fix_result"]["branch"])
        self.assertNotIn("fix_result", page["report"])
        self.assertNotIn("rows", page["files"][0])
        for side, expected in (("old", "old_value"), ("new", "new_value")):
            path = f"/v1/tasks/{task_id}/diff?file={item['file_id']}&side={side}&line=5"
            status, code = self.request(path)
            self.assertEqual(200, status)
            anchor = next(r for r in code["rows"] if r["id"] == code["anchor_id"])
            self.assertEqual(expected, anchor["text"])
        self.assertEqual(404, self.request(path, "other")[0])
