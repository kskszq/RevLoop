import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from evoagent.api import ApiHandler
from evoagent.batch_review import BatchReview, ENGINE, METER, PLAN, SNAPSHOT
from evoagent.models import Finding, ReviewReport, Severity, TaskState, TraceEvent
from evoagent.service import ReviewService
from evoagent.store import TaskStore, utc_now
from evoagent.workbench import ReviewWorkbench


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        import os
        self.store = TaskStore(os.path.join(temp.name, "reviews.db"))
        self.service = ReviewService.__new__(ReviewService)
        self.service.store = self.store
        self.service.memory = SimpleNamespace(remember_feedback=lambda *args: None)
        self.service.settings = SimpleNamespace(review_task_token_budget=64000)
        self.service.batch_review = BatchReview(self.store, None, 64000)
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

    def post(self, path, payload, actor="reviewer", tenant="default", allowed=True):
        handler = ApiHandler.__new__(ApiHandler)
        handler.service = self.service
        handler.path = path
        handler._read_body = lambda **kwargs: json.dumps(payload).encode()

        def principal(permission):
            self.assertEqual("review", permission)
            if not allowed:
                raise PermissionError("review required")
            return SimpleNamespace(username=actor, tenant_id=tenant)

        handler._principal = principal
        response = []
        handler._send_json = lambda status, body: response.append((status, body))
        handler.do_POST()
        return response[0]

    def completed(self, line=5, evidence="value", text="new_value", duplicate=False, count=1, **data):
        task_id = self.create(review_engine=ENGINE, **data)
        added = f"+{text}\n" * (1 + duplicate)
        diff = f"--- a/a.py\n+++ b/a.py\n@@ -5 +{line},{1 + duplicate} @@\n-old_value\n{added}"
        self.store.save_task_payload(task_id, diff)
        self.store.save_checkpoint(task_id, PLAN, {"batches": [{"id": 1, "files": ["a.py"]}]})
        self.store.save_checkpoint(task_id, "review-v2-result-1", {"summary": {}, "findings": []})
        findings = [Finding("CHECK", Severity.LOW, f"Change {i}", "details", "a.py", line, evidence, "", "")
                    for i in range(count)]
        report = ReviewReport("org/repo", 7, "Reviewed", "low", findings)
        self.store.succeed(task_id, report, TraceEvent(1, TaskState.SUCCESS, "done", utc_now()))
        return f"/v1/tasks/{task_id}"

    def findings(self, path, tenant="default"):
        return self.request(path + "/workbench", tenant)[1]["report"]["findings"]

    def test_accept_is_versioned_idempotent_and_separate_from_dispositions(self):
        path = self.completed()
        revision = self.request(path + "/workbench")[1]["report_revision"]
        payload = {"report_revision": revision, "actor": "ignored"}
        self.assertEqual(64, len(revision))
        self.assertTrue(self.request(path + "/progress")[1]["actions"]["accept"])
        self.assertEqual(403, self.post(path + "/accept", payload, allowed=False)[0])
        self.assertEqual(409, self.post(path + "/accept", {"report_revision": "stale"})[0])
        status, result = self.post(path + "/accept", payload)
        self.assertEqual(200, status, result)
        confirmation = result["confirmation"]
        self.assertEqual("reviewer", confirmation["actor"])
        self.assertEqual(revision, confirmation["report_revision"])
        self.assertTrue(confirmation["accepted_at"])
        self.assertEqual(result, self.post(path + "/accept", payload, actor="another")[1])
        progress = self.request(path + "/progress")[1]
        self.assertEqual(confirmation, progress["confirmation"])
        self.assertFalse(progress["actions"]["accept"])
        self.assertEqual("pending", self.findings(path)[0]["disposition"]["state"])
        self.assertEqual(["review.accept"], [row["action"] for row in self.store.list_audit("default")])

    def test_per_finding_states_and_feedback(self):
        path = self.completed(count=2, head_sha="a" * 40)
        item = self.findings(path)[0]
        endpoint = path + "/findings/" + item["id"]
        self.assertEqual(403, self.post(endpoint, {"state": "fixed"}, allowed=False)[0])
        self.assertEqual(404, self.post(endpoint, {"state": "fixed"}, tenant="other")[0])
        self.assertEqual(400, self.post(endpoint, {"state": "closed"})[0])
        self.assertEqual(400, self.post(endpoint, {"state": "fixed", "note": "a" * 2001})[0])
        self.assertEqual(404, self.post(path + "/findings/" + "0" * 32, {"state": "fixed"})[0])
        for state in ["accepted", "false_positive", "false_positive", "fixed", "pending"]:
            status, result = self.post(endpoint, {"state": state, "note": "checked"})
            self.assertEqual(200, status, result)
            first, second = self.findings(path)
            self.assertEqual(item["id"], first["id"])
            decision = first["disposition"]
            self.assertEqual((state, "reviewer", "checked"), (decision["state"], decision["actor"], decision["note"]))
            self.assertTrue(decision["updated_at"])
            self.assertEqual("pending", second["disposition"]["state"])
        self.assertEqual(1, len(self.store.list_task_failure_cases(path.split("/")[-1])))
        self.assertEqual("finding.disposition", self.store.list_audit("default")[0]["action"])

    def test_only_unique_evidence_in_same_pr_can_carry_a_decision(self):
        path = self.completed(head_sha="a" * 40)
        endpoint = path + "/findings/" + self.findings(path)[0]["id"]
        self.assertEqual(200, self.post(endpoint, {"state": "accepted"})[0])
        for options in [dict(duplicate=True), dict(evidence="missing"), dict(text="other_value"),
                        dict(count=2), dict(pull_request=8), dict(repository="org/other"),
                        dict(tenant="other"), dict(head_sha=None)]:
            with self.subTest(options=options):
                other = self.completed(**{"head_sha": "b" * 40, **options})
                for row in self.findings(other, options.get("tenant", "default")):
                    self.assertEqual("pending", row["disposition"]["state"])
        moved = self.completed(head_sha="c" * 40, line=38)
        self.assertEqual("accepted", self.findings(moved)[0]["disposition"]["state"])

    def test_partial_review_cannot_resolve_or_confirm_missing_finding(self):
        path = self.completed(head_sha="a" * 40)
        finding_id = self.findings(path)[0]["id"]
        self.assertEqual(200, self.post(path + "/findings/" + finding_id, {"state": "accepted"})[0])
        task_id = self.create(review_engine=ENGINE, head_sha="b" * 40)
        self.store.save_checkpoint(task_id, PLAN, {"batches": [{"id": 1, "files": ["a.py"]}, {"id": 2}]})
        self.store.save_checkpoint(task_id, "review-v2-result-1", {"summary": {}, "findings": []})
        self.store.transition(task_id, TraceEvent(1, TaskState.PAUSED_BUDGET, "paused", utc_now()))
        partial = f"/v1/tasks/{task_id}"
        self.assertTrue(self.request(partial + "/workbench")[1]["partial"])
        self.assertEqual([], self.findings(partial))
        self.assertEqual(409, self.post(partial + "/accept", {"report_revision": "unknown"})[0])
        self.assertEqual(409, self.post(partial + "/findings/" + finding_id, {"state": "fixed"})[0])
        self.assertEqual("accepted", self.findings(path)[0]["disposition"]["state"])
        self.assertEqual("accepted", self.findings(self.completed(head_sha="c" * 40))[0]["disposition"]["state"])
