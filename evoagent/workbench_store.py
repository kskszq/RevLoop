"""Read projections and small review records shared by the two SQL stores."""

import json


class WorkbenchStore:
    workbench_postgres = False

    def init_workbench(self):
        with self._connect() as conn:
            for statement in (
                "CREATE INDEX IF NOT EXISTS idx_workbench_tasks ON tasks(tenant_id,created_at,id)",
                "CREATE TABLE IF NOT EXISTS finding_dispositions (tenant_id TEXT NOT NULL, scope TEXT NOT NULL, "
                "finding_key TEXT NOT NULL, state TEXT NOT NULL, actor TEXT NOT NULL, note TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, PRIMARY KEY(tenant_id,scope,finding_key))",
            ):
                conn.execute(statement)

    def _wb_sql(self, query):
        return query.replace("?", "%s") if self.workbench_postgres else query

    def _wb_text(self, column, key):
        if self.workbench_postgres:
            return f"({column}->>'{key}')"
        return f"json_extract({column}, '$.{key}')"

    @staticmethod
    def _wb_row(row):
        values = dict(row)
        for key in ("input_json", "state_json", "detail_json"):
            if key in values and isinstance(values[key], str):
                values[key] = json.loads(values[key])
        for key in ("created_at", "updated_at"):
            if hasattr(values.get(key), "isoformat"):
                values[key] = values[key].isoformat()
        return values

    def _wb_select(self, query, params):
        with self._connect() as conn:
            return [self._wb_row(row) for row in conn.execute(self._wb_sql(query), tuple(params)).fetchall()]

    def workbench_tasks(self, tenant_id, repository, pull_request, state, limit, offset):
        job_type = self._wb_text("t.input_json", "job_type")
        conditions = ["t.tenant_id=?", f"{job_type} IS NULL", """(
            NOT EXISTS(SELECT 1 FROM repository_grants g WHERE g.tenant_id=t.tenant_id)
            OR EXISTS(SELECT 1 FROM repository_grants g WHERE g.tenant_id=t.tenant_id AND g.repository=t.repository)
        )"""]
        args = [tenant_id]
        for column, value in (("repository", repository), ("pull_request", pull_request), ("state", state)):
            if value not in (None, ""):
                conditions.append(f"t.{column}=?")
                args.append(value)
        return self._wb_select(
            "SELECT t.id,t.repository,t.pull_request,t.state,t.created_at,t.updated_at FROM tasks t WHERE "
            + " AND ".join(conditions) + " ORDER BY t.created_at DESC,t.id DESC LIMIT ? OFFSET ?",
            [*args, limit + 1, offset],
        )

    def task_header(self, task_id, tenant_id):
        rows = self._wb_select(
            f"SELECT id,tenant_id,repository,pull_request,state,updated_at,created_at,input_json,error,"
            f"cancel_requested,report_json IS NOT NULL AS has_report,"
            f"(SELECT {self._wb_text('state_json', 'task_budget')} FROM checkpoints "
            f"WHERE task_id=tasks.id AND node='review-v2-snapshot') AS task_budget "
            "FROM tasks WHERE id=? AND tenant_id=?",
            [task_id, tenant_id],
        )
        if not rows:
            return None
        row = rows[0]
        row["input"] = row.pop("input_json")
        return row

    def workbench_checkpoints(self, task_id, names):
        placeholders = ",".join("?" for _ in names)
        return {row["node"]: row["state_json"] for row in self._wb_select(
            f"SELECT node,state_json FROM checkpoints WHERE task_id=? AND node IN ({placeholders})",
            [task_id, *names],
        )}

    def task_coverage_counts(self, task_id):
        total = ("jsonb_array_length(state_json->'batches')" if self.workbench_postgres
                 else "json_array_length(state_json, '$.batches')")
        row = self._wb_select(
            f"SELECT MAX(CASE WHEN node='review-v2-plan' THEN {total} END) AS total,"
            "SUM(CASE WHEN node LIKE ? AND status='completed' THEN 1 ELSE 0 END) AS completed "
            "FROM checkpoints WHERE task_id=? AND (node='review-v2-plan' OR node LIKE ?)",
            ["review-v2-result-%", task_id, "review-v2-result-%"],
        )[0]
        return row["total"], row["completed"] or 0

    def task_batch_phase(self, task_id, batch_id):
        expression = ("state_json->'session'->>'phase'" if self.workbench_postgres
                      else "json_extract(state_json, '$.session.phase')")
        rows = self._wb_select(f"SELECT {expression} AS phase FROM checkpoints WHERE task_id=? AND node=?",
                               [task_id, f"review-v2-batch-{batch_id}:agentic-lead-session"])
        return rows[0]["phase"] if rows else None

    def finding_dispositions(self, tenant_id, scopes):
        placeholders = ",".join("?" for _ in scopes)
        return {(row["scope"], row["finding_key"]): row for row in self._wb_select(
            "SELECT scope,finding_key,state,actor,note,updated_at FROM finding_dispositions "
            f"WHERE tenant_id=? AND scope IN ({placeholders})", [tenant_id, *scopes],
        )}

    def save_finding_disposition(self, tenant_id, scope, key, state, actor, note, updated_at):
        with self._connect() as conn:
            conn.execute(self._wb_sql(
                "INSERT INTO finding_dispositions VALUES (?,?,?,?,?,?,?) ON CONFLICT(tenant_id,scope,finding_key) "
                "DO UPDATE SET state=excluded.state,actor=excluded.actor,note=excluded.note,updated_at=excluded.updated_at"
            ), (tenant_id, scope, key, state, actor, note, updated_at))
