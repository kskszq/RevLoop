"""Task progress, code context and stable finding links for the review UI."""

import hashlib
import json
from collections import defaultdict
from functools import lru_cache

from .batch_review import ENGINE, METER
from .models import TaskState
from .review_batches import parse_changes


def _fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:32]


@lru_cache(maxsize=4)
def diff_files(diff):
    rows, metadata = parse_changes(diff)
    files = {}
    for row in rows:
        key = _fingerprint(row.old_path, row.new_path)
        if key not in files:
            files[key] = {"id": key, "path": row.path, "old_path": row.old_path, "new_path": row.new_path, "rows": []}
        files[key]["rows"].append(row)
    for key, file in files.items():
        file["lines"] = len(file["rows"])
        file["added"] = sum(row.side == "+" for row in file["rows"])
        file["removed"] = sum(row.side == "-" for row in file["rows"])
        file["anchors"] = {("old" if row.side == "-" else "new", row.line): (index, row)
                           for index, row in enumerate(file["rows"]) if row.side != " "}
    for item in metadata:
        if not any(item["path"] in (file["old_path"], file["new_path"]) for file in files.values()):
            key = _fingerprint(item["path"], item["kind"])
            files[key] = {"id": key, "path": item["path"], "old_path": item["path"], "new_path": item["path"],
                          "lines": 0, "added": 0, "removed": 0, "rows": [], "anchors": {}, "kind": item["kind"]}
    return files


class ReviewWorkbench:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def header(self, task_id, tenant):
        task = self.store.task_header(task_id, tenant)
        if not task or task["input"].get("job_type") or not self.store.repository_allowed(tenant, task["repository"]):
            raise LookupError("Review task not found")
        return task

    def tasks(self, tenant, repository, pull_request, state, page):
        if len(repository) > 250 or state and state not in {item.value for item in TaskState}:
            raise ValueError("Invalid repository or task state filter")
        if not 1 <= page <= 1000000 or pull_request is not None and not 0 < pull_request <= 2147483647:
            raise ValueError("Invalid page or pull request number")
        size = 20
        rows = self.store.workbench_tasks(tenant, repository, pull_request, state, size, (page - 1) * size)
        return {"tasks": rows[:size], "page": page, "has_next": len(rows) > size}

    def progress(self, task, may_review, may_fix):
        data = task["input"]
        state = task["state"]
        batched = data.get("review_engine") == ENGINE
        saved = self.store.workbench_checkpoints(task["id"], (
            METER, "review-v2-current",
        ))
        total, completed = self.store.task_coverage_counts(task["id"]) if batched else (None, 0)
        coverage = {"total": total or 0, "completed": completed, "complete": total is not None and total == completed} if batched else None
        error = task["error"] if state == "FAILED" else None
        current = saved.get("review-v2-current") or {}
        code = current.get("error_code")
        if current.get("id") and state in {"EXECUTING", "PAUSED_BUDGET", "FAILED"}:
            current["phase"] = self.store.task_batch_phase(task["id"], current["id"])
        return {
            **{key: task[key] for key in ("id", "repository", "pull_request", "state", "updated_at", "cancel_requested", "has_report")},
            "coverage": coverage, "error": error, "error_code": code, "current": current,
            "budget": {"limit": int(task["task_budget"] if task["task_budget"] is not None
                                    else self.service.settings.review_task_token_budget)
                         + int(data.get("additional_budget_tokens", 0)), **saved.get(METER, {})} if batched else None,
            "actions": {
                "review": may_review,
                "resume": may_review and not task["cancel_requested"] and state in {"FAILED", "PAUSED_BUDGET"},
                "cancel": may_review and not task["cancel_requested"] and state in {"PENDING", "PLANNING", "EXECUTING", "REVIEWING", "PAUSED_BUDGET"},
                "fix": may_fix and task["has_report"] and task["pull_request"] is not None
                       and self.store.repository_allowed(task["tenant_id"], task["repository"], True),
            },
        }

    def _files(self, task):
        diff = self.store.get_task_payload(task["id"])
        if not diff:
            return {}, "Diff is not available yet"
        try:
            return diff_files(diff), None
        except ValueError:
            return {}, "Stored Diff is not a supported unified Diff"

    @staticmethod
    def _finding_rows(report, files):
        lookup = defaultdict(list)
        for file in files.values():
            lookup[("old", file["old_path"])].append(file)
            lookup[("new", file["new_path"])].append(file)
        rows = []
        occurrences = defaultdict(int)
        for finding in report.get("findings", []):
            path, line = finding.get("path"), finding.get("line")
            side = finding.get("line_side", "new")
            identity = (path, side, line, finding.get("rule_id"), finding.get("title"), finding.get("evidence"))
            key = _fingerprint(*identity, occurrences[identity])
            occurrences[identity] += 1
            anchors = [file for file in lookup[(side, path)] if (side, line) in file["anchors"]]
            rows.append({**finding, "id": key, "file_id": anchors[0]["id"] if len(anchors) == 1 else None})
        return rows

    def content(self, task, may_review):
        full = self.store.get(task["id"], task["tenant_id"])
        details = self.service.batch_review.details(full, may_review)
        report = details.get("report") or details.get("partial_report")
        files, diff_error = self._files(task)
        rows = self._finding_rows(report or {}, files)
        return {"report": {"findings": rows, "summary": report.get("summary")} if report else None,
                "partial": not details.get("report") and bool(report),
                "fix_result": self.store.workbench_checkpoints(task["id"], ("workbench-fix",)).get("workbench-fix"),
                "coverage": details.get("coverage"), "trace": details.get("trace", []),
                "files": [{key: value for key, value in file.items() if key not in {"rows", "anchors"}}
                          for file in files.values()], "diff_error": diff_error}

    def diff(self, task, file_id, offset, side, line):
        if side not in {"old", "new"} or line < 0 or offset < 0:
            raise ValueError("Invalid Diff location")
        files, error = self._files(task)
        if error:
            raise LookupError(error)
        file = files.get(file_id)
        if file is None:
            raise LookupError("Diff file not found")
        anchor = file["anchors"].get((side, line)) if line else None
        if anchor:
            offset = max(0, anchor[0] - 25)
        elif line:
            raise LookupError("Finding does not match a changed line in this file")
        rows, size, used = [], 100, 0
        for index, row in enumerate(file["rows"][offset:offset + size], offset):
            text = row.text[:12000]
            text_size = len(text.encode())
            if used + text_size > 115000:
                if not anchor or index > anchor[0]:
                    break
                while rows and used + text_size > 115000:
                    used -= len(rows.pop(0)["text"].encode())
            used += text_size
            rows.append({"id": index, "kind": row.side, "hunk": row.hunk, "old": row.old_cursor if row.side != "+" else None,
                         "new": row.new_cursor if row.side != "-" else None, "text": text, "truncated": len(text) < len(row.text)})
        if rows:
            offset = rows[0]["id"]
        return {"path": file["path"], "rows": rows, "offset": offset, "total": file["lines"],
                "next_offset": offset + len(rows) if offset + len(rows) < file["lines"] else None,
                "anchor_id": anchor[0] if anchor else None}
