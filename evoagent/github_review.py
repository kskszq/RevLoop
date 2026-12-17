"""GitHub PR intake, commit identity, and opt-in review publication."""

import hashlib
import re
from urllib.parse import urlsplit

from .batch_review import ReviewConflict
from .metrics import metrics
from .store import utc_now
from .task_queue import PermanentTaskError, QueueLeaseBusy


REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")


def parse_pr_url(url):
    if not isinstance(url, str) or len(url) > 500:
        raise ValueError("Enter a GitHub pull request URL")
    parsed = urlsplit(url.strip())
    match = re.fullmatch(r"/([^/]+/[^/]+)/pull/([1-9]\d{0,9})(?:/(?:files|commits))?/?", parsed.path)
    if (parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or not match
            or not REPOSITORY.fullmatch(match[1]) or match[1].split("/")[1] in {".", ".."}
            or int(match[2]) > 2147483647):
        raise ValueError("Use an https://github.com/owner/repository/pull/123 URL")
    return match[1].lower(), int(match[2])


class GitHubReview:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def enqueue_url(self, url, tenant):
        repository, number = parse_pr_url(url)
        repository = self.store.github_repository(tenant, repository)
        self.service._require_agentic_model()
        self.service._authorize_repository(tenant, repository)
        if tenant != self.service.settings.default_tenant_id and not self.store.has_repository_grant(tenant, repository):
            raise PermissionError("This tenant must have an explicit grant for the GitHub repository")
        pull = self.service.github.get_pull_request(repository, number)
        return self.enqueue(repository, number, pull, tenant, None, "github-url")

    def enqueue(self, repository, number, pull, tenant, installation, source):
        if (not isinstance(repository, str) or not REPOSITORY.fullmatch(repository)
                or repository.split("/")[1] in {".", ".."} or type(number) is not int or not 0 < number <= 2147483647):
            raise ValueError("Invalid GitHub repository or PR number")
        repository = self.store.github_repository(tenant, repository)
        self.service._authorize_repository(tenant, repository)
        if source == "github-webhook" and not pull.get("head") and not pull.get("base"):
            client = self.service.github_client_for_installation(installation)
            pull = client.get_pull_request(repository, number)
        head = (pull.get("head") or {}).get("sha")
        base = (pull.get("base") or {}).get("sha")
        pinned = all(isinstance(value, str) and SHA.fullmatch(value) for value in (head, base))
        if not pinned:
            raise ValueError("GitHub did not return a valid base and head commit")
        api = f"https://api.github.com/repos/{repository}"
        data = {"diff_url": f"{api}/pulls/{number}", "head_sha": head,
                "base_sha": base, "pr_updated_at": pull.get("updated_at"), "github": {
                    "github_issue_url": f"{api}/issues/{number}", "installation_id": installation,
                    "url": f"https://github.com/{repository}/pull/{number}",
                }}
        key = f"github-pr:{tenant}:{repository.lower()}:{number}"
        with self.store.review_lock(key) as locked:
            if not locked:
                raise ReviewConflict("This PR is already being queued. Try again shortly.")
            existing = self.store.pr_snapshot_task(tenant, repository, number, head, base)
            if existing:
                task_id, state = existing["id"], existing["state"]
                self.service._authorize_repository(tenant, existing["repository"])
                task = self.store.task_header(task_id, tenant)
                updated = data.get("pr_updated_at")
                if updated and updated > (task["input"].get("pr_updated_at") or ""):
                    self.store.update_task_input(task_id, {"pr_updated_at": updated})
            else:
                task_id = self.service._create_deferred_task(repository, number, source, tenant, data)
                task = self.store.task_header(task_id, tenant)
                state = "PENDING"
            if state == "PENDING" and (not existing or task["input"].get("enqueue_failed")):
                if existing:
                    self.store.update_task_input(task_id, {"enqueue_failed": False})
                try:
                    self.service.queue.submit(self.service._review_message(task), message_id=task_id)
                except Exception:
                    self.store.update_task_input(task_id, {"enqueue_failed": True})
                    raise
                metrics.inc("reviews_enqueued_total")
        return {"task_id": task_id, "state": state, "duplicate": bool(existing), "queue": self.service.queue.backend,
                "will_post_to_github": self.publication_policy(tenant, repository) != "off"}

    def publication_policy(self, tenant, repository):
        value = self.store.repository_publication(tenant, repository)
        return value or ("summary" if self.service.settings.auto_post_review else "off")

    def publish(self, task, report, payload):
        tenant, repository, number = task["tenant_id"], task["repository"], task["pull_request"]
        data = task["input"]
        info = data.get("github") or payload
        if not info.get("github_issue_url") or number is None:
            return
        self.service._authorize_repository(tenant, repository)
        policy = self.publication_policy(tenant, repository)
        if policy == "off":
            return
        with self.store.review_lock(f"github-publish:{tenant}:{repository}:{number}") as locked:
            if not locked:
                raise QueueLeaseBusy() if self.service.settings.redis_url else RuntimeError("PR publication is busy")
            saved = self.store.workbench_checkpoints(task["id"], ("review-github-posted",)).get("review-github-posted", {})
            if saved.get("state") in {"published", "stale"} or saved.get("posted_at"):
                return
            head = data.get("head_sha")

            def current(client):
                if head:
                    try:
                        self.service._check_review_commit(client, task)
                    except PermanentTaskError:
                        self.store.save_checkpoint(task["id"], "review-github-posted", {"state": "stale"})
                        return False
                return True

            try:
                self.store.save_checkpoint(task["id"], "review-github-posted", {
                    "state": "posting", "policy": policy, "started_at": utc_now(),
                })
                client = self.service.github_client_for_installation(info.get("installation_id"))
                if not current(client):
                    return
                api = info["github_issue_url"]
                text = f"### RevLoop · PR #{number}\n\n"
                if head:
                    text += f"Commit `{head[:12]}` · "
                text += f"Risk `{report.risk}` · {len(report.findings)} finding(s)\n\n{report.summary}"
                client.upsert_comment(api, text[:60000], "<!-- evoagent-review-summary -->")
                result = {"state": "published", "posted_at": utc_now(), "policy": policy}
                if policy == "inline" and head:
                    if not current(client):
                        return
                    files, _ = self.service.workbench._files(task)
                    rows = self.service.workbench._finding_rows(task, report.to_dict(), files)
                    eligible = []
                    for row in rows:
                        if not row["file_id"]:
                            continue
                        file = files[row["file_id"]]
                        path = file["new_path"] if file["new_path"] != "/dev/null" else file["old_path"]
                        anchor = hashlib.sha256(f"{head}:{data.get('base_sha')}:{path}:{row['id']}".encode()).hexdigest()[:24]
                        eligible.append({"path": path, "line": row["line"], "side": "LEFT" if row.get("line_side") == "old" else "RIGHT",
                                         "marker": f"<!-- evoagent-inline:{anchor} -->",
                                         "body": f"**{row['severity']} · {row['title']}**\n\n{row['explanation']}"[:5000]})
                    result.update(client.publish_inline_findings(repository, number, head, eligible[:12]))
                    result["inline_skipped"] += len(rows) - min(12, len(eligible))
                if policy == "inline" and not current(client):
                    return
                self.store.save_checkpoint(task["id"], "review-github-posted", result)
            except Exception:
                self.store.save_checkpoint(task["id"], "review-github-posted", {"state": "failed", "policy": policy})
                raise
