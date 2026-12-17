import hashlib
from copy import copy
import uuid
from typing import Any, Dict, Optional

from .agentic_core import AgenticReviewer
from .auth import AuthManager
from .batch_review import BatchReview, ENGINE, ReviewConflict, SNAPSHOT
from .config import Settings
from .context_manager import ContextManager
from .evolution import EvolutionEngine
from .evolution_v2 import RootCauseEvolutionGenerator
from .fixer import SafeFixer
from .patching import SuggestionOnlyFixer, VerifiedPatchFixer
from .github import GitHubAppAuthenticator, GitHubClient
from .github_review import GitHubReview
from .harness import ReviewHarness
from .metrics import metrics
from .llm import JsonChatClient
from .modes import RunMode
from .memory import MemoryManager
from .models import TaskState, TraceEvent
from .observability import AlertManager, Observability
from .postgres_store import create_store
from .reviewer import (
    OpenAICompatibleReviewer, ReliabilityRuleReviewer, SecurityRuleReviewer,
)
from .skills import AgentSkill, SkillRegistry
from .skill_evolution import AgentSkillReplayReviewer, SkillEvolutionEngine, validate_artifact
from .store import utc_now
from .task_queue import PermanentTaskError, TaskQueue
from .rollout import ReleaseManager
from .verifier import RepairVerifier
from .workbench import ReviewWorkbench


class ReviewService:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.validate_evolution()
        self.llm_config = settings.resolved_llm()
        self.store = create_store(settings.database_url, settings.db_path)
        self.memory = MemoryManager(
            self.store, settings.memory_enabled, settings.memory_recall_limit,
            settings.memory_working_ttl_seconds,
        )
        self.context_manager = ContextManager(
            settings.agent_context_window_tokens,
            settings.agent_context_input_tokens,
            settings.context_diff_token_budget,
            settings.context_observation_token_budget,
            settings.context_recent_observations,
            settings.context_map_chunk_tokens,
        )
        self.observability = Observability(settings.otel_service_name, settings.otel_endpoint)
        self.registry = SkillRegistry(settings.skills_dir)
        self.registry.register(
            "security-review", SecurityRuleReviewer(),
            "1.0.0", "Security, injection and secret detection",
        )
        self.registry.register(
            "reliability-review", ReliabilityRuleReviewer(),
            "1.0.0", "Reliability and observability review",
        )
        if self.llm_config:
            active = self.store.get_active_skill_version("llm-review")
            self.registry.register(
                "llm-review",
                self._build_llm_reviewer(active["prompt"] if active else ""),
                "1.0.0", "Context-aware AI code review via %s" % self.llm_config["provider"],
            )
        self.registry.reload()
        self.chat_client = (
            JsonChatClient(
                str(self.llm_config["base_url"]), str(self.llm_config["api_key"]),
                str(self.llm_config["model"]), str(self.llm_config["provider"]),
                settings.timeout_seconds, dict(self.llm_config.get("headers") or {}),
            ) if self.llm_config else None
        )
        self.reviewer = self._build_agentic_reviewer()
        self.batch_review = BatchReview(self.store, self._batch_reviewer, settings.review_task_token_budget)
        self.workbench = ReviewWorkbench(self)
        self.harness = ReviewHarness(
            self.store, self.reviewer, settings.max_steps, settings.timeout_seconds,
            observability=self.observability,
        )
        self.github = GitHubClient(settings.github_token)
        self.github_review = GitHubReview(self)
        repair_verifier = RepairVerifier(
            settings.repair_test_command, settings.repair_verify_timeout_seconds
        )
        self.fixer = (
            VerifiedPatchFixer(self.chat_client, repair_verifier)
            if self.chat_client else SuggestionOnlyFixer()
        )
        self.auth = AuthManager(
            self.store, settings.auth_secret, settings.session_ttl_seconds,
            settings.bootstrap_admin_username, settings.bootstrap_admin_password,
            settings.default_tenant_id,
        )
        self.releases = ReleaseManager(self.store)
        self.alerts = AlertManager(
            self.store, settings.alert_failure_rate, settings.alert_min_samples
        )
        self.evolution = EvolutionEngine(
            self.store,
            reviewer_factory=self._build_llm_reviewer if self.llm_config else None,
            min_cases=settings.eval_min_cases,
            max_cases=settings.eval_max_cases,
            min_improvement=settings.eval_min_improvement,
            min_holdout_cases=settings.eval_min_holdout_cases,
            max_metric_regression=settings.eval_max_metric_regression,
            candidate_generator=(
                RootCauseEvolutionGenerator(self.chat_client)
                if self.chat_client else None
            ),
        )
        self.skill_evolution = SkillEvolutionEngine(
            self.store,
            reviewer_factory=(lambda artifact: AgentSkillReplayReviewer(
                    artifact, self.chat_client,
                    settings.agent_token_budget,
                    settings.agent_time_budget_seconds,
                )) if self.chat_client else None,
            min_cases=settings.eval_min_cases,
            max_cases=settings.eval_max_cases,
            min_improvement=settings.eval_min_improvement,
            min_holdout_cases=settings.eval_min_holdout_cases,
            max_metric_regression=settings.eval_max_metric_regression,
        )
        self.queue = TaskQueue(
            self._process_queued, settings.async_workers, settings.redis_url,
            settings.queue_max_attempts, settings.queue_lease_seconds,
            self._on_dead_letter,
        )

    def _build_llm_reviewer(self, prompt: str = "") -> OpenAICompatibleReviewer:
        if not self.llm_config:
            raise RuntimeError("no LLM provider is configured")
        return OpenAICompatibleReviewer(
            str(self.llm_config["base_url"]),
            str(self.llm_config["api_key"]),
            str(self.llm_config["model"]),
            self.settings.timeout_seconds,
            system_prompt=prompt,
            provider=str(self.llm_config["provider"]),
            extra_headers=dict(self.llm_config.get("headers") or {}),
        )

    def _build_agentic_reviewer(self) -> AgenticReviewer:
        enabled = {
            item.strip() for item in self.settings.enabled_agents.split(",") if item.strip()
        }
        unknown = enabled.difference({
            "lead", "security", "correctness-reliability", "critic"
        })
        if unknown:
            raise ValueError("unsupported enabled Agent role(s): %s" % ", ".join(sorted(unknown)))
        active_prompt = self.store.get_active_skill_version("llm-review")
        structured_config = {}
        if active_prompt:
            run = next((
                item for item in self.store.list_evolution_runs(200)
                if int(item.get("candidate_version") or 0) == int(active_prompt["version"])
                and (item.get("metrics") or {}).get("structured_candidate")
            ), None)
            if run:
                structured_config = (
                    run["metrics"]["structured_candidate"].get("candidate") or {}
                )
        return AgenticReviewer(
            self.store, self.chat_client,
            self.settings.agent_token_budget,
            self.settings.agent_time_budget_seconds,
            self.settings.llm_input_cost_per_million,
            self.settings.llm_output_cost_per_million,
            enabled,
            [
                item for item in self.registry.reviewers()
                if not isinstance(item, OpenAICompatibleReviewer)
            ],
            None,
            self.settings.repair_test_command,
            active_prompt["prompt"] if active_prompt else "",
            structured_config,
            self.memory,
            self.context_manager,
            self._active_agent_skills,
        )

    def _run_review(
        self, task_id: str, repository: str, pull_request: Optional[int],
        diff: str, tenant_id: str,
    ):
        task = self.store.get(task_id, tenant_id)
        if task and task["input"].get("review_engine") == ENGINE:
            with self.store.review_lock(task_id) as acquired:
                if not acquired:
                    raise ReviewConflict("Task is already running")
                task = self.store.get(task_id, tenant_id)
                if task["state"] == "SUCCESS" and task["report"]:
                    return self.harness._report_from_dict(task["report"])
                if task["state"] in {"CANCELLED", "PAUSED_BUDGET"}:
                    return None
                return self.batch_review.run(task, diff)
        return self.harness.run(task_id, repository, pull_request, diff, tenant_id)

    def _batch_reviewer(self, scoped_store, snapshot):
        client = self.chat_client
        if (getattr(client, "provider", None), getattr(client, "model", None), getattr(client, "base_url", None)) != (
            snapshot["provider"], snapshot["model"], snapshot["base_url"],
        ):
            raise ReviewConflict("The pinned model is unavailable. Restore its configuration and resume.")
        reviewer = copy(self.reviewer)
        reviewer.store = scoped_store
        reviewer.client = client
        reviewer.prompt_overlay = snapshot["prompt"]
        reviewer.structured_config = snapshot["structured"]
        reviewer.default_token_budget = snapshot["role_budget"]
        reviewer.enabled_roles = set(snapshot["roles"])
        reviewer.context_manager = ContextManager(**snapshot["context"])
        skills = [AgentSkill.from_artifact(item["artifact"], item["version"]) for item in snapshot["skills"]]
        reviewer.skill_provider = lambda _tenant_id: skills
        reviewer._summaries = {}
        # Whole-task memory is consolidated only after the full PR review.
        reviewer.persist_review_memory = False
        return reviewer

    def _save_review_snapshot(self, task_id, tenant_id, enabled_agents=None):
        if not self.settings.review_batching_enabled:
            return
        active = self.store.get_active_skill_version("llm-review")
        reviewer = self.reviewer
        selected_roles = set(enabled_agents or reviewer.enabled_roles)
        sizes = [reviewer._token_budget(role) for role in selected_roles]
        context = reviewer.context_manager
        skills = {skill.name: skill for skill in self._active_agent_skills(tenant_id)}
        client = self.chat_client
        snapshot = {
            "provider": getattr(client, "provider", None), "model": getattr(client, "model", None),
            "base_url": getattr(client, "base_url", None), "prompt": reviewer.prompt_overlay,
            "prompt_version": active["version"] if active else None,
            "structured": reviewer.structured_config, "roles": sorted(selected_roles),
            "role_budget": reviewer.default_token_budget,
            "task_budget": self.settings.review_task_token_budget,
            "context": {key: getattr(context, key) for key in (
                "context_window_tokens", "input_token_budget", "diff_token_budget", "observation_token_budget",
                "recent_observations", "map_chunk_tokens",
            )},
            "batch_tokens": max(128, min(context.diff_token_budget, context.input_token_budget // 4,
                                         context.context_window_tokens // 4, min(sizes) // 5, 1600)),
            "skill_versions": {name: item.version for name, item in skills.items()},
            "skills": [{"version": item.version, "artifact": item.to_artifact()} for item in skills.values()],
        }
        self.store.save_checkpoint(task_id, SNAPSHOT, snapshot)

    def reload_skills(self) -> list:
        if self.llm_config:
            active = self.store.get_active_skill_version("llm-review")
            self.registry.register(
                "llm-review",
                self._build_llm_reviewer(active["prompt"] if active else ""),
                "1.0.0", "Context-aware AI code review via %s" % self.llm_config["provider"],
            )
        self.registry.reload()
        skills = self.registry.list()
        self.reviewer = self._build_agentic_reviewer()
        self.harness = ReviewHarness(
            self.store, self.reviewer, self.settings.max_steps, self.settings.timeout_seconds,
            observability=self.observability,
        )
        return skills

    def _active_agent_skills(self, tenant_id: str) -> list:
        values = {skill.name: skill for skill in self.registry.agent_skills()}
        for version in self.store.list_active_skill_artifacts(tenant_id):
            artifact = validate_artifact(version["artifact"], version["skill_name"])
            values[version["skill_name"]] = AgentSkill.from_artifact(
                artifact, str(version["version"])
            )
        return [values[name] for name in sorted(values)]

    def list_skills(self, tenant_id: str) -> list:
        scanners = [item for item in self.registry.list() if item.get("kind") == "scanner"]
        return scanners + [{
            "name": skill.name, "version": skill.version,
            "description": skill.description, "source": skill.source,
            "kind": "agent-skill", "sandboxed": False,
            "permissions": list(skill.allowed_tools),
            "content_sha256": skill.content_sha256,
            "resources": list(skill.resource_paths),
        } for skill in self._active_agent_skills(tenant_id)]

    def _validate_review(self, repository: str, diff: str) -> None:
        if not repository or len(repository) > 250:
            raise ValueError("repository is required and must be at most 250 characters")
        size = len(diff.encode("utf-8"))
        if size == 0:
            raise ValueError("diff is required")
        if size > self.settings.max_diff_bytes:
            raise ValueError("diff exceeds maximum size of %d bytes" % self.settings.max_diff_bytes)

    def _require_agentic_model(self) -> None:
        if self.chat_client is None:
            raise RuntimeError("agentic review requires a configured model")

    def _create_task(
        self, repository: str, diff: str, pull_request: Optional[int], source: str,
        tenant_id: str = "default", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
    ) -> str:
        task_id = str(uuid.uuid4())
        encoded = diff.encode("utf-8")
        assignment = self.releases.assignment(tenant_id, "llm-review", task_id)
        self.store.create(task_id, repository, pull_request, {
            "source": source, "diff_bytes": len(encoded), "diff_sha256": hashlib.sha256(encoded).hexdigest(),
            "release_lane": assignment["lane"], "shadow": assignment["shadow"],
            "mode": RunMode.AGENTIC.value,
            **({"review_engine": ENGINE} if self.settings.review_batching_enabled else {}),
            "repository_root": repository_root,
            "enabled_agents": enabled_agents or [],
            "enabled_skills": enabled_skills or [],
        }, tenant_id)
        self.store.save_task_payload(task_id, diff)
        self._save_review_snapshot(task_id, tenant_id, enabled_agents)
        return task_id

    def _create_deferred_task(
        self, repository: str, pull_request: Optional[int], source: str,
        tenant_id: str, payload: Dict[str, Any],
    ) -> str:
        task_id = str(uuid.uuid4())
        assignment = self.releases.assignment(tenant_id, "llm-review", task_id)
        self.store.create(task_id, repository, pull_request, {
            "source": source, "diff_pending": True,
            "release_lane": assignment["lane"], "shadow": assignment["shadow"],
            **payload,
            "mode": RunMode.AGENTIC.value,
            **({"review_engine": ENGINE} if self.settings.review_batching_enabled else {}),
        }, tenant_id)
        self._save_review_snapshot(task_id, tenant_id)
        return task_id

    def create_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", tenant_id: str = "default", mode: str = "",
        repository_root: str = "", enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
    ) -> Dict[str, Any]:
        self._validate_review(repository, diff)
        RunMode.parse(mode) if mode else None
        self._require_agentic_model()
        self._validate_repository_root(repository_root)
        self._validate_enabled_agents(enabled_agents)
        self._validate_enabled_skills(enabled_skills, tenant_id)
        self._authorize_repository(tenant_id, repository)
        task_id = self._create_task(
            repository, diff, pull_request, source, tenant_id,
            repository_root, enabled_agents, enabled_skills,
        )
        try:
            with self.observability.span(
                "review", task_id, task_id=task_id, tenant_id=tenant_id,
                repository=repository,
            ), metrics.timer("review_duration"):
                report = self._run_review(
                    task_id, repository, pull_request, diff, tenant_id
                )
            if report is None:
                return {"task_id": task_id, "state": self.store.get(task_id, tenant_id)["state"]}
            metrics.inc("reviews_total")
            lane = (self.store.get(task_id, tenant_id).get("input") or {}).get(
                "release_lane", "stable"
            )
            self.releases.observe(tenant_id, "llm-review", False, lane)
            return {"task_id": task_id, "state": "SUCCESS", "report": report.to_dict()}
        except Exception:
            task = self.store.get(task_id, tenant_id) or {}
            lane = (task.get("input") or {}).get("release_lane", "stable")
            self.releases.observe(tenant_id, "llm-review", True, lane)
            self.alerts.evaluate(tenant_id)
            raise

    def enqueue_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", github_issue_url: str = "", installation_id: Optional[int] = None,
        tenant_id: str = "default", mode: str = "", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
    ) -> Dict[str, Any]:
        self._validate_review(repository, diff)
        RunMode.parse(mode) if mode else None
        self._require_agentic_model()
        self._validate_repository_root(repository_root)
        self._validate_enabled_agents(enabled_agents)
        self._validate_enabled_skills(enabled_skills, tenant_id)
        self._authorize_repository(tenant_id, repository)
        task_id = self._create_task(
            repository, diff, pull_request, source, tenant_id,
            repository_root, enabled_agents, enabled_skills,
        )
        self.queue.submit({
            "task_id": task_id, "repository": repository, "pull_request": pull_request,
            "github_issue_url": github_issue_url, "installation_id": installation_id,
            "tenant_id": tenant_id,
        }, message_id=task_id)
        metrics.inc("reviews_enqueued_total")
        return {"task_id": task_id, "state": "PENDING", "queue": self.queue.backend}

    @staticmethod
    def _review_message(task):
        return {"task_id": task["id"], "repository": task["repository"], "pull_request": task.get("pull_request"),
                "tenant_id": task["tenant_id"], "diff_url": task["input"].get("diff_url"),
                "github_issue_url": task["input"].get("github_issue_url"),
                "installation_id": task["input"].get("installation_id"), **(task["input"].get("github") or {})}

    @staticmethod
    def _check_review_commit(client, task):
        live = client.get_pull_request(task["repository"], task["pull_request"])
        for side in ("head", "base"):
            sha = task["input"].get(f"{side}_sha")
            if sha and (live.get(side) or {}).get("sha") != sha:
                raise PermanentTaskError("The GitHub PR moved to a different commit")

    def _process_queued(self, payload: Dict[str, Any]) -> None:
        task_id = payload["task_id"]
        task = self.store.get(task_id)
        if not task:
            raise PermanentTaskError("task record no longer exists")
        tenant_id = payload.get("tenant_id") or task.get("tenant_id") or "default"
        if task["state"] in {"PAUSED_BUDGET", "CANCELLED"}:
            return
        diff = self.store.get_task_payload(task_id)
        if diff is None and payload.get("diff_url"):
            client = (
                self.github_client_for_installation(payload.get("installation_id"))
                if payload.get("installation_id") else self.github
            )
            client.ensure_repository_access(payload["repository"])
            expected = task["input"].get("head_sha")
            try:
                if expected:
                    self._check_review_commit(client, task)
                diff = client.fetch_diff(payload["diff_url"])
                if expected:
                    self._check_review_commit(client, task)
            except PermanentTaskError:
                self.store.save_checkpoint(task_id, "workbench-pr-stale", {"updated_at": utc_now()})
                raise
            self._validate_review(payload["repository"], diff)
            encoded = diff.encode("utf-8")
            self.store.save_task_payload(task_id, diff)
            self.store.update_task_input(task_id, {
                "diff_pending": False, "diff_bytes": len(encoded),
                "diff_sha256": hashlib.sha256(encoded).hexdigest(),
            })
        if diff is None:
            raise PermanentTaskError("task payload no longer exists")
        try:
            with self.observability.span(
                "review.async", task_id, task_id=task_id, tenant_id=tenant_id,
            ), metrics.timer("review_duration"):
                report = self._run_review(
                    task_id, payload["repository"], payload.get("pull_request"), diff,
                    tenant_id,
                )
            if report is None:
                return
            if task["state"] != "SUCCESS":
                metrics.inc("reviews_total")
                lane = task["input"].get("release_lane", "stable")
                self.releases.observe(tenant_id, "llm-review", False, lane)
        except Exception:
            metrics.inc("reviews_failed_total")
            lane = (task.get("input") or {}).get("release_lane", "stable")
            self.releases.observe(tenant_id, "llm-review", True, lane)
            self.alerts.evaluate(tenant_id)
            raise

        # A failed GitHub write must not count as a failed model review.
        self.github_review.publish(task, report, payload)

    def _on_dead_letter(self, payload: Dict[str, Any], error: str) -> None:
        task_id = payload.get("task_id", "")
        tenant_id = payload.get("tenant_id", "default")
        task = self.store.get(task_id, tenant_id) if task_id else None
        if task and task.get("state") not in {
            TaskState.SUCCESS.value, TaskState.FAILED.value, TaskState.CANCELLED.value, TaskState.PAUSED_BUDGET.value,
        }:
            step = max(
                [int(item.get("step", 0)) for item in task.get("trace", [])] or [0]
            ) + 1
            self.store.fail(
                task_id, error,
                TraceEvent(
                    step, TaskState.FAILED,
                    "Task entered the dead-letter queue: %s" % error, utc_now(),
                ),
            )
        self.store.create_alert(
            tenant_id, "dlq:%s" % (task_id or "unknown"), "critical",
            "Task %s entered the dead-letter queue: %s" % (task_id, error),
        )
        metrics.inc("dead_letters_total")

    def handle_github_pull_request(
        self, payload: Dict[str, Any], delivery_id: str,
        payload_sha256: str, tenant_id: str = "",
    ) -> Dict[str, Any]:
        installation_id = (payload.get("installation") or {}).get("id")
        tenant_id = tenant_id or (
            self.store.installation_tenant(installation_id) if installation_id else None
        ) or self.settings.default_tenant_id
        if not self.store.claim_webhook(
            delivery_id, tenant_id, "pull_request", payload_sha256
        ):
            existing = self.store.get_webhook(delivery_id) or {}
            header = self.store.task_header(existing["task_id"], tenant_id) if existing.get("task_id") else None
            return {"duplicate": True, "task_id": header["id"] if header else None,
                    "state": header["state"] if header else "ACCEPTED"}
        action = payload.get("action")
        if action not in {"opened", "reopened", "synchronize"}:
            self.store.complete_webhook(delivery_id, None)
            return {"ignored": True, "reason": "unsupported pull_request action: %s" % action}
        try:
            self._require_agentic_model()
            pull = payload.get("pull_request") or {}
            repository = (payload.get("repository") or {}).get("full_name", "")
            number = payload.get("number")
            result = self.github_review.enqueue(repository, number, pull, tenant_id, installation_id, "github-webhook")
        except Exception:
            self.store.release_unassigned_webhook(delivery_id, tenant_id)
            raise
        self.store.complete_webhook(delivery_id, result["task_id"])
        return result

    def github_client_for_installation(self, installation_id: Optional[int] = None) -> GitHubClient:
        if installation_id is None:
            return self.github
        if not self.settings.github_app_id or not self.settings.github_private_key_path:
            raise ValueError("GitHub App credentials are not configured")
        token = GitHubAppAuthenticator(
            self.settings.github_app_id, self.settings.github_private_key_path
        ).installation_token(installation_id)
        return GitHubClient(token)

    def create_fix(
        self, task_id: str, installation_id: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task or not task.get("report"):
            raise ValueError("completed task not found")
        if task.get("pull_request") is None:
            raise ValueError("fix commits require a GitHub pull request task")
        actual_tenant = task.get("tenant_id") or tenant_id or "default"
        if not self.store.repository_allowed(actual_tenant, task["repository"], True):
            raise PermissionError("automatic repair is not enabled for this repository")
        report = {**task["report"], "findings": [item for item in task["report"].get("findings", [])
                                                  if item.get("line_side", "new") == "new"]}
        github = task["input"].get("github") or task["input"]
        client = self.github_client_for_installation(installation_id or github.get("installation_id"))
        if task["input"].get("head_sha"):
            try:
                self._check_review_commit(client, task)
            except PermanentTaskError as exc:
                self.store.save_checkpoint(task_id, "workbench-pr-stale", {"updated_at": utc_now()})
                raise ReviewConflict(str(exc)) from exc
        result = self.fixer.create_fix_commits(client, task["repository"], task["pull_request"], report)
        self.store.save_checkpoint(task_id, "workbench-fix", result)
        metrics.inc("fix_runs_total")
        return result

    def record_feedback(
        self, task_id: str, category: str, finding: Optional[dict], note: str,
        tenant_id: Optional[str] = None,
    ) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task.get("state") != "SUCCESS" or not task.get("report"):
            raise ValueError("feedback requires a completed review task")
        if category not in {"false_positive", "missed_issue", "bad_fix", "accepted"}:
            raise ValueError("unsupported feedback category")
        self.store.record_failure_case(task_id, category, {"finding": finding, "note": note[:2000]})
        self.memory.remember_feedback(
            task.get("tenant_id") or tenant_id or "default", task["repository"],
            task_id, category, finding, note[:2000],
        )
        metrics.inc("feedback_total")
        return {"recorded": True, "category": category}

    def resume_task(self, task_id: str, tenant_id: Optional[str] = None, additional_tokens: int = 0) -> dict:
        if type(additional_tokens) is not int or not 0 <= additional_tokens <= 1000000:
            raise ValueError("additional_tokens must be an integer between 0 and 1000000")
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        self._authorize_repository(task["tenant_id"], task["repository"])
        if task["state"] == "SUCCESS":
            return {"task_id": task_id, "state": "SUCCESS", "report": task["report"]}
        if task["input"].get("head_sha"):
            header = self.workbench.header(task_id, task["tenant_id"])
            if self.workbench.progress(header, True, False)["stale"]:
                raise ReviewConflict("Open the latest PR review before resuming")
        if self.store.get_task_payload(task_id) is None:
            raise ValueError("task payload is no longer available")
        data = task["input"]
        is_batched = data.get("review_engine") == ENGINE
        if additional_tokens and not is_batched:
            raise ValueError("additional_tokens requires a batched review")
        if is_batched:
            with self.store.review_lock(task_id) as acquired:
                if not acquired:
                    raise ReviewConflict("Task is already running")
                task = self.store.get(task_id, tenant_id)
                data = task["input"]
                if task["state"] not in {"PAUSED_BUDGET", "FAILED"} or task["cancel_requested"]:
                    raise ReviewConflict("Only paused or failed reviews can be resumed")
                if task["state"] == "PAUSED_BUDGET" and not additional_tokens:
                    raise ValueError("additional_tokens is required to resume a budget-paused review")
                previous_tokens = int(data.get("additional_budget_tokens", 0))
                self.store.update_task_input(
                    task_id, {"additional_budget_tokens": previous_tokens + additional_tokens},
                    event=self.batch_review._event(task, TaskState.PENDING, "Resume queued"),
                )
        try:
            self.queue.submit(self._review_message(task), message_id=task_id)
        except Exception:
            if is_batched:
                with self.store.review_lock(task_id) as acquired:
                    current = self.store.get(task_id, tenant_id)
                    if acquired and current["state"] == "PENDING":
                        state = TaskState.CANCELLED if current["cancel_requested"] else TaskState(task["state"])
                        self.store.update_task_input(
                            task_id, {"additional_budget_tokens": previous_tokens},
                            event=self.batch_review._event(current, state, "Resume could not be queued"),
                        )
            raise
        return {"task_id": task_id, "state": "PENDING", "resumed": True}

    def cancel_task(self, task_id: str, tenant_id: Optional[str] = None) -> bool:
        requested = self.store.request_cancel(task_id, tenant_id)
        if requested:
            task = self.store.get(task_id, tenant_id)
            if task["state"] == "PAUSED_BUDGET":
                self.store.cancel(task_id, self.batch_review._event(task, TaskState.CANCELLED, "Review cancelled"))
        return requested

    def accept_review(self, task_id, tenant_id, actor, revision):
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        self._authorize_repository(tenant_id, task["repository"])
        with self.store.review_lock(task_id) as acquired:
            if not acquired:
                raise ReviewConflict("The review is still running")
            task = self.batch_review.details(self.store.get(task_id, tenant_id), True)
            if not revision or revision != task.get("report_revision"):
                raise ReviewConflict("Open the latest completed report before confirming")
            if task.get("confirmation"):
                return task["confirmation"]
            if not task.get("actions", {}).get("accept"):
                raise ReviewConflict("Only completed reports with full text coverage can be confirmed")
            confirmation = {"report_revision": revision, "actor": actor, "accepted_at": utc_now()}
            self.store.save_checkpoint(task_id, "review-v2-confirmation", confirmation)
            self.store.audit(tenant_id, actor, "review.accept", task_id, {"report_revision": revision})
            return confirmation

    def _authorize_repository(self, tenant_id: str, repository: str) -> None:
        if not self.store.repository_allowed(tenant_id, repository):
            raise PermissionError("repository is not authorized for this tenant")

    @staticmethod
    def _validate_repository_root(repository_root: str) -> None:
        if not repository_root:
            return
        import os
        if not os.path.isabs(repository_root) or not os.path.isdir(repository_root):
            raise ValueError("repository_root must be an existing absolute directory")

    @staticmethod
    def _validate_enabled_agents(enabled_agents: Optional[list]) -> None:
        if enabled_agents is None:
            return
        allowed = {"lead", "security", "correctness-reliability", "critic"}
        unknown = set(enabled_agents).difference(allowed)
        if unknown:
            raise ValueError("unsupported enabled Agent role(s): %s" % ", ".join(sorted(unknown)))

    def _validate_enabled_skills(
        self, enabled_skills: Optional[list], tenant_id: str,
    ) -> None:
        if enabled_skills is None:
            return
        if not all(isinstance(item, str) for item in enabled_skills):
            raise ValueError("enabled_skills must contain Agent Skill names")
        available = {skill.name for skill in self._active_agent_skills(tenant_id)}
        unknown = set(enabled_skills).difference(available)
        if unknown:
            raise ValueError(
                "unknown enabled Agent Skill(s): %s" % ", ".join(sorted(unknown))
            )
