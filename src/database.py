import sqlite3
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional


SETTINGS_BOOL_FIELDS = ("inline_suggestions", "auto_route_models")
SETTINGS_FIELDS = SETTINGS_BOOL_FIELDS + ("preferred_model",)
PROPOSAL_STATUSES = ("draft", "accepted", "rejected", "exported")
EXECUTION_STATUSES = ("queued", "running", "succeeded", "failed", "timed_out", "cancelled")
EXECUTION_FINISHED_STATUSES = ("succeeded", "failed", "timed_out", "cancelled")
CLEANUP_STATUSES = ("pending", "cleaned", "failed", "not_required")

# History/log-style tables eligible for time-based retention cleanup.
# Deliberately excludes repositories, wiki_pages and code_proposals: those
# are work product, not logs, and should only ever be removed by an explicit
# delete call, never by an age-based sweep.
RETENTION_TABLES = ("query_logs", "token_ledger")
AGENT_TYPES = ("docs", "refactor", "test", "security")
AGENT_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
AGENT_FINISHED_STATUSES = ("succeeded", "failed", "cancelled")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL COLLATE NOCASE,
    tier TEXT NOT NULL DEFAULT 'free',
    token_balance INTEGER NOT NULL DEFAULT 50000 CHECK (token_balance >= 0),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS repositories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    local_path TEXT NOT NULL UNIQUE,
    default_branch TEXT NOT NULL DEFAULT 'main',
    indexed_commit TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS wiki_pages (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    content_markdown TEXT NOT NULL,
    source_files_json TEXT,
    ast_symbols_json TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (repo_id, slug)
);

CREATE TABLE IF NOT EXISTS impact_runs (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    commit_sha TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    changed_symbol TEXT NOT NULL,
    affected_callers_count INTEGER NOT NULL DEFAULT 0,
    affected_tests_count INTEGER NOT NULL DEFAULT 0,
    report_json TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS query_logs (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    query_type TEXT NOT NULL,
    model_used TEXT NOT NULL,
    tokens_consumed INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Feature 1: "Extend this code" proposals
CREATE TABLE IF NOT EXISTS code_proposals (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    wiki_page_id TEXT REFERENCES wiki_pages(id) ON DELETE SET NULL,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    prompt TEXT NOT NULL,
    diff_text TEXT NOT NULL,
    source_files_json TEXT,
    model_used TEXT,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'accepted', 'rejected', 'exported')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Feature 4: Docs / Refactor / Test / Security agent runs
CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    batch_id TEXT,
    agent_type TEXT NOT NULL
        CHECK (agent_type IN ('docs', 'refactor', 'test', 'security')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    input_json TEXT,
    result_json TEXT,
    error_message TEXT,
    model_used TEXT,
    tokens_consumed INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    finished_at TIMESTAMP
);

-- Feature 5: every token change (deduction, top-up, refund...) is recorded here
CREATE TABLE IF NOT EXISTS token_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    delta INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    reason TEXT NOT NULL,
    ref_id TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Feature 3 / 4: per-user preferences
CREATE TABLE IF NOT EXISTS user_settings (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    inline_suggestions INTEGER NOT NULL DEFAULT 1 CHECK (inline_suggestions IN (0, 1)),
    auto_route_models INTEGER NOT NULL DEFAULT 1 CHECK (auto_route_models IN (0, 1)),
    preferred_model TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- (UNIQUE (repo_id, slug) already indexes repo_id, so this one was redundant)
DROP INDEX IF EXISTS idx_wiki_pages_repo;
CREATE INDEX IF NOT EXISTS idx_token_ledger_user ON token_ledger(user_id, id);
CREATE INDEX IF NOT EXISTS idx_impact_runs_repo ON impact_runs(repo_id);
CREATE INDEX IF NOT EXISTS idx_impact_runs_commit ON impact_runs(repo_id, commit_sha);
CREATE INDEX IF NOT EXISTS idx_query_logs_user ON query_logs(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_proposals_repo ON code_proposals(repo_id, created_at);
CREATE INDEX IF NOT EXISTS idx_proposals_page ON code_proposals(wiki_page_id);
CREATE INDEX IF NOT EXISTS idx_agent_runs_repo ON agent_runs(repo_id, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_batch ON agent_runs(batch_id);
"""


# Schema migrations, applied in order and tracked via PRAGMA user_version.
#
# Each entry is (version_number, sql). version_number must increase by 1 each
# time and never be reused or reordered once it has shipped: a database that
# already has user_version = N will skip every entry whose version <= N.
#
# MIGRATIONS[0] (version 1) is the schema as it exists today. It's written
# entirely with "IF NOT EXISTS" / "IF EXISTS" so it's safe to run against
# either a brand-new file or an existing database created before this
# versioning system was added (which starts at user_version = 0).
#
# To change the schema later (new table, new column, etc.), do NOT edit
# SCHEMA_SQL or any old migration. Instead append a new tuple, e.g.:
#
#   MIGRATIONS.append((2, "ALTER TABLE users ADD COLUMN display_name TEXT;"))
#
# A column added this way should be nullable or have a DEFAULT, since it will
# be applied to a table that may already have rows.
EXECUTION_ATTEMPTS_SQL = """
-- Execution attempts: one row per actual run of code/tests in a sandbox,
-- e.g. triggered by the Test Agent, or to verify a proposed diff.
CREATE TABLE IF NOT EXISTS execution_attempts (
    id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    agent_run_id TEXT REFERENCES agent_runs(id) ON DELETE SET NULL,
    proposal_id TEXT REFERENCES code_proposals(id) ON DELETE SET NULL,
    commit_sha TEXT,
    command TEXT NOT NULL,
    sandbox_id TEXT,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled')),
    exit_code INTEGER,
    stdout_log TEXT,
    stderr_log TEXT,
    test_summary_json TEXT,
    artifacts_json TEXT,
    cleanup_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (cleanup_status IN ('pending', 'cleaned', 'failed', 'not_required')),
    error_message TEXT,
    duration_ms INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    finished_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_execution_attempts_repo
    ON execution_attempts(repo_id, created_at);
CREATE INDEX IF NOT EXISTS idx_execution_attempts_agent_run
    ON execution_attempts(agent_run_id);
CREATE INDEX IF NOT EXISTS idx_execution_attempts_proposal
    ON execution_attempts(proposal_id);
"""

MIGRATIONS = [
    (1, SCHEMA_SQL),
    (2, EXECUTION_ATTEMPTS_SQL),
]


def _loads(text: Optional[str], default):
    """Decode JSON, falling back to `default` if empty or corrupt."""
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class Database:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------
    @contextmanager
    def get_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a connection, commit on success, roll back on error, always close."""
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self):
        with self.get_connection() as conn:
            # WAL is stored in the database file, so it only needs setting once.
            conn.execute("PRAGMA journal_mode = WAL")

            current_version = conn.execute("PRAGMA user_version").fetchone()[0]
            for version, sql in MIGRATIONS:
                if version <= current_version:
                    continue  # already applied to this database file
                conn.executescript(sql)
                # PRAGMA doesn't accept "?" parameters; `version` is our own
                # int from MIGRATIONS, never user input, so this is safe.
                conn.execute(f"PRAGMA user_version = {int(version)}")
                current_version = version

    def schema_version(self) -> int:
        """The migration version currently applied to this database file."""
        with self.get_connection() as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------
    def create_user(self, user_id: str, email: str, tier: str = "free") -> None:
        with self.get_connection() as conn:
            conn.execute(
                "INSERT INTO users (id, email, tier) VALUES (?, ?, ?)",
                (user_id, email.strip(), tier),
            )

    def get_user(self, user_id: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_email(self, email: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ?", (email.strip(),)
            ).fetchone()
            return dict(row) if row else None

    def delete_user(self, user_id: str) -> bool:
        """Delete a user.

        Their query_logs, code_proposals, agent_runs and token_ledger rows are
        kept but have user_id set to NULL (they're history, not the user's own
        data). Their user_settings row is deleted along with them.
        """
        with self.get_connection() as conn:
            cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cur.rowcount == 1

    def update_user_tier(self, user_id: str, tier: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE users SET tier = ? WHERE id = ?", (tier, user_id)
            )
            return cur.rowcount == 1

    @staticmethod
    def _change_tokens(
        conn: sqlite3.Connection,
        user_id: str,
        delta: int,
        reason: str,
        ref_id: Optional[str] = None,
    ) -> bool:
        """Change a balance and record it in the ledger, inside the caller's transaction.

        Returns False (and writes nothing) if the user doesn't exist or the
        balance would go below zero.
        """
        cur = conn.execute(
            """
            UPDATE users
            SET token_balance = token_balance + ?
            WHERE id = ? AND token_balance + ? >= 0
            """,
            (delta, user_id, delta),
        )
        if cur.rowcount != 1:
            return False
        balance = conn.execute(
            "SELECT token_balance FROM users WHERE id = ?", (user_id,)
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO token_ledger (user_id, delta, balance_after, reason, ref_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, delta, balance, reason, ref_id),
        )
        return True

    def deduct_tokens(
        self,
        user_id: str,
        amount: int,
        reason: str = "deduction",
        ref_id: Optional[str] = None,
    ) -> bool:
        """Atomically deduct tokens. Returns False if the balance is insufficient."""
        if amount < 0:
            raise ValueError("amount must be non-negative")
        with self.get_connection() as conn:
            return self._change_tokens(conn, user_id, -amount, reason, ref_id)

    def add_tokens(
        self,
        user_id: str,
        amount: int,
        reason: str = "top_up",
        ref_id: Optional[str] = None,
    ) -> bool:
        if amount < 0:
            raise ValueError("amount must be non-negative")
        with self.get_connection() as conn:
            return self._change_tokens(conn, user_id, amount, reason, ref_id)

    def charge_and_log_query(
        self,
        log_id: str,
        user_id: str,
        query_type: str,
        model_used: str,
        tokens_consumed: int,
        latency_ms: int = 0,
    ) -> bool:
        """Deduct tokens, write the ledger entry and log the query in ONE transaction.

        Returns False (nothing written) if the balance is insufficient. If any
        step raises, everything is rolled back, so you can never be charged
        without a log, or logged without a charge.
        """
        if tokens_consumed < 0:
            raise ValueError("tokens_consumed must be non-negative")
        with self.get_connection() as conn:
            if not self._change_tokens(
                conn, user_id, -tokens_consumed, f"query:{query_type}", log_id
            ):
                return False
            conn.execute(
                """
                INSERT INTO query_logs (
                    id, user_id, query_type, model_used, tokens_consumed, latency_ms
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (log_id, user_id, query_type, model_used, tokens_consumed, latency_ms),
            )
            return True

    def list_token_ledger(self, user_id: str, limit: int = 50) -> List[dict]:
        """A user's token history, newest first."""
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM token_ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # User settings
    # ------------------------------------------------------------------
    def get_user_settings(self, user_id: str) -> dict:
        """Return the user's settings, or the defaults if they never changed any."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM user_settings WHERE user_id = ?", (user_id,)
            ).fetchone()
        settings = {
            "user_id": user_id,
            "inline_suggestions": True,
            "auto_route_models": True,
            "preferred_model": None,
        }
        if row:
            settings["inline_suggestions"] = bool(row["inline_suggestions"])
            settings["auto_route_models"] = bool(row["auto_route_models"])
            settings["preferred_model"] = row["preferred_model"]
        return settings

    def update_user_settings(self, user_id: str, **changes) -> dict:
        """Change one or more settings, e.g. update_user_settings(u, inline_suggestions=False).

        Pass preferred_model=None to clear the preferred model.
        Raises ValueError for unknown setting names and sqlite3.IntegrityError
        if the user doesn't exist.
        """
        unknown = set(changes) - set(SETTINGS_FIELDS)
        if unknown:
            raise ValueError(f"unknown settings: {sorted(unknown)}")
        if changes:
            values = {
                key: int(bool(val)) if key in SETTINGS_BOOL_FIELDS else val
                for key, val in changes.items()
            }
            assignments = ", ".join(f"{key} = ?" for key in values)
            with self.get_connection() as conn:
                conn.execute(
                    "INSERT INTO user_settings (user_id) VALUES (?) "
                    "ON CONFLICT(user_id) DO NOTHING",
                    (user_id,),
                )
                conn.execute(
                    f"UPDATE user_settings SET {assignments}, "
                    "updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                    (*values.values(), user_id),
                )
        return self.get_user_settings(user_id)

    # ------------------------------------------------------------------
    # Repositories
    # ------------------------------------------------------------------
    def save_repository(
        self,
        repo_id: str,
        name: str,
        local_path: str,
        default_branch: str = "main",
    ):
        """Insert a new repository. Raises sqlite3.IntegrityError on duplicate id/path."""
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO repositories (id, name, local_path, default_branch)
                VALUES (?, ?, ?, ?)
                """,
                (repo_id, name, local_path, default_branch),
            )

    def get_repository(self, repo_id: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM repositories WHERE id = ?", (repo_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_repositories(self) -> List[dict]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM repositories ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    def update_indexed_commit(self, repo_id: str, commit_sha: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE repositories SET indexed_commit = ? WHERE id = ?",
                (commit_sha, repo_id),
            )
            return cur.rowcount == 1

    def delete_repository(self, repo_id: str) -> bool:
        """Delete a repository; its wiki pages, impact runs, proposals, agent runs
        and execution attempts all cascade."""
        with self.get_connection() as conn:
            cur = conn.execute("DELETE FROM repositories WHERE id = ?", (repo_id,))
            return cur.rowcount == 1

    # ------------------------------------------------------------------
    # Wiki pages
    # ------------------------------------------------------------------
    def upsert_wiki_page(
        self,
        page_id: str,
        repo_id: str,
        slug: str,
        title: str,
        content_markdown: str,
        source_files: Optional[list] = None,
        ast_symbols: Optional[list] = None,
    ):
        """Create or update a page, keyed by (repo_id, slug)."""
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO wiki_pages (
                    id, repo_id, slug, title, content_markdown,
                    source_files_json, ast_symbols_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, slug) DO UPDATE SET
                    title = excluded.title,
                    content_markdown = excluded.content_markdown,
                    source_files_json = excluded.source_files_json,
                    ast_symbols_json = excluded.ast_symbols_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    page_id,
                    repo_id,
                    slug,
                    title,
                    content_markdown,
                    json.dumps(source_files, default=str) if source_files is not None else None,
                    json.dumps(ast_symbols, default=str) if ast_symbols is not None else None,
                ),
            )

    @staticmethod
    def _decode_wiki_row(row: sqlite3.Row) -> dict:
        result = dict(row)
        src = result.pop("source_files_json", None)
        sym = result.pop("ast_symbols_json", None)
        result["source_files"] = _loads(src, [])
        result["ast_symbols"] = _loads(sym, [])
        return result

    def get_wiki_page(self, repo_id: str, slug: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM wiki_pages WHERE repo_id = ? AND slug = ?",
                (repo_id, slug),
            ).fetchone()
            return self._decode_wiki_row(row) if row else None

    def list_wiki_pages(self, repo_id: str) -> List[dict]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM wiki_pages WHERE repo_id = ? ORDER BY slug",
                (repo_id,),
            ).fetchall()
            return [self._decode_wiki_row(row) for row in rows]

    def delete_wiki_page(self, repo_id: str, slug: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM wiki_pages WHERE repo_id = ? AND slug = ?",
                (repo_id, slug),
            )
            return cur.rowcount == 1

    # ------------------------------------------------------------------
    # Impact runs
    # ------------------------------------------------------------------
    def save_impact_run(
        self,
        run_id: str,
        repo_id: str,
        commit_sha: str,
        base_commit_sha: str,
        changed_symbol: str,
        callers_count: int,
        tests_count: int,
        report: dict,
    ):
        """Create or update a run. Unlike INSERT OR REPLACE, created_at is preserved."""
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO impact_runs (
                    id, repo_id, commit_sha, base_commit_sha, changed_symbol,
                    affected_callers_count, affected_tests_count, report_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    repo_id = excluded.repo_id,
                    commit_sha = excluded.commit_sha,
                    base_commit_sha = excluded.base_commit_sha,
                    changed_symbol = excluded.changed_symbol,
                    affected_callers_count = excluded.affected_callers_count,
                    affected_tests_count = excluded.affected_tests_count,
                    report_json = excluded.report_json
                """,
                (
                    run_id,
                    repo_id,
                    commit_sha,
                    base_commit_sha,
                    changed_symbol,
                    callers_count,
                    tests_count,
                    json.dumps(report, default=str),
                ),
            )

    def get_impact_run(self, run_id: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM impact_runs WHERE id = ?",
                (run_id,),
            ).fetchone()

            if row is None:
                return None

            result = dict(row)
            result["report"] = json.loads(result.pop("report_json"))
            return result

    def delete_impact_run(self, run_id: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute("DELETE FROM impact_runs WHERE id = ?", (run_id,))
            return cur.rowcount == 1

    def list_impact_runs(self, repo_id: str, limit: int = 50) -> List[dict]:
        """List runs for a repo (summary only, without the full report)."""
        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, repo_id, commit_sha, base_commit_sha, changed_symbol,
                       affected_callers_count, affected_tests_count, created_at
                FROM impact_runs
                WHERE repo_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (repo_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Code proposals ("Extend this code")
    # ------------------------------------------------------------------
    @staticmethod
    def _decode_proposal_row(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["source_files"] = _loads(result.pop("source_files_json", None), [])
        return result

    def create_proposal(
        self,
        proposal_id: str,
        repo_id: str,
        prompt: str,
        diff_text: str,
        wiki_page_id: Optional[str] = None,
        user_id: Optional[str] = None,
        source_files: Optional[list] = None,
        model_used: Optional[str] = None,
    ):
        """Store an AI-generated proposal. It starts with status 'draft'."""
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO code_proposals (
                    id, repo_id, wiki_page_id, user_id, prompt, diff_text,
                    source_files_json, model_used
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal_id,
                    repo_id,
                    wiki_page_id,
                    user_id,
                    prompt,
                    diff_text,
                    json.dumps(source_files, default=str) if source_files is not None else None,
                    model_used,
                ),
            )

    def get_proposal(self, proposal_id: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM code_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
            return self._decode_proposal_row(row) if row else None

    def list_proposals(
        self,
        repo_id: str,
        wiki_page_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[dict]:
        """List proposals for a repo, newest first. Optionally filter by page or status."""
        query = "SELECT * FROM code_proposals WHERE repo_id = ?"
        params: list = [repo_id]
        if wiki_page_id is not None:
            query += " AND wiki_page_id = ?"
            params.append(wiki_page_id)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)

        with self.get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._decode_proposal_row(row) for row in rows]

    def update_proposal_status(self, proposal_id: str, status: str) -> bool:
        if status not in PROPOSAL_STATUSES:
            raise ValueError(f"status must be one of {PROPOSAL_STATUSES}")
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE code_proposals
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (status, proposal_id),
            )
            return cur.rowcount == 1

    def delete_proposal(self, proposal_id: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM code_proposals WHERE id = ?", (proposal_id,)
            )
            return cur.rowcount == 1

    # ------------------------------------------------------------------
    # Agent runs (Docs / Refactor / Test / Security)
    # ------------------------------------------------------------------
    @staticmethod
    def _decode_agent_row(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["input"] = _loads(result.pop("input_json", None), None)
        result["result"] = _loads(result.pop("result_json", None), None)
        return result

    def create_agent_run(
        self,
        run_id: str,
        repo_id: str,
        agent_type: str,
        user_id: Optional[str] = None,
        batch_id: Optional[str] = None,
        input_data: Optional[dict] = None,
        model_used: Optional[str] = None,
    ):
        """Register a run with status 'queued'.

        Use the same `batch_id` for agents launched together in parallel.
        """
        if agent_type not in AGENT_TYPES:
            raise ValueError(f"agent_type must be one of {AGENT_TYPES}")
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_runs (
                    id, repo_id, user_id, batch_id, agent_type, input_json, model_used
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    user_id,
                    batch_id,
                    agent_type,
                    json.dumps(input_data, default=str) if input_data is not None else None,
                    model_used,
                ),
            )

    def start_agent_run(self, run_id: str) -> bool:
        """queued -> running. Returns False if the run isn't queued."""
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE agent_runs
                SET status = 'running', started_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'queued'
                """,
                (run_id,),
            )
            return cur.rowcount == 1

    def finish_agent_run(
        self,
        run_id: str,
        status: str,
        result: Optional[dict] = None,
        error_message: Optional[str] = None,
        tokens_consumed: int = 0,
    ) -> bool:
        """Mark a run succeeded/failed/cancelled. Returns False if it was already finished."""
        if status not in AGENT_FINISHED_STATUSES:
            raise ValueError(f"status must be one of {AGENT_FINISHED_STATUSES}")
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE agent_runs
                SET status = ?, result_json = ?, error_message = ?,
                    tokens_consumed = ?, finished_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (
                    status,
                    json.dumps(result, default=str) if result is not None else None,
                    error_message,
                    tokens_consumed,
                    run_id,
                ),
            )
            return cur.rowcount == 1

    def get_agent_run(self, run_id: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return self._decode_agent_row(row) if row else None

    def delete_agent_run(self, run_id: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute("DELETE FROM agent_runs WHERE id = ?", (run_id,))
            return cur.rowcount == 1

    def list_agent_runs(
        self,
        repo_id: str,
        agent_type: Optional[str] = None,
        status: Optional[str] = None,
        batch_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[dict]:
        """List runs for a repo, newest first, with optional filters."""
        query = "SELECT * FROM agent_runs WHERE repo_id = ?"
        params: list = [repo_id]
        if agent_type is not None:
            query += " AND agent_type = ?"
            params.append(agent_type)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if batch_id is not None:
            query += " AND batch_id = ?"
            params.append(batch_id)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)

        with self.get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._decode_agent_row(row) for row in rows]

    def reset_user_settings(self, user_id: str) -> dict:
        """Clear a user's settings row, so get_user_settings reports defaults again."""
        with self.get_connection() as conn:
            conn.execute("DELETE FROM user_settings WHERE user_id = ?", (user_id,))
        return self.get_user_settings(user_id)

    # ------------------------------------------------------------------
    # Execution attempts (running code/tests in a sandbox)
    # ------------------------------------------------------------------
    @staticmethod
    def _decode_execution_row(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["test_summary"] = _loads(result.pop("test_summary_json", None), None)
        result["artifacts"] = _loads(result.pop("artifacts_json", None), [])
        return result

    def create_execution_attempt(
        self,
        attempt_id: str,
        repo_id: str,
        command: str,
        agent_run_id: Optional[str] = None,
        proposal_id: Optional[str] = None,
        commit_sha: Optional[str] = None,
        sandbox_id: Optional[str] = None,
    ):
        """Register an attempt with status 'queued' and cleanup_status 'pending'."""
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO execution_attempts (
                    id, repo_id, agent_run_id, proposal_id, commit_sha,
                    command, sandbox_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (attempt_id, repo_id, agent_run_id, proposal_id, commit_sha,
                 command, sandbox_id),
            )

    def start_execution_attempt(self, attempt_id: str) -> bool:
        """queued -> running. Returns False if it wasn't queued."""
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE execution_attempts
                SET status = 'running', started_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'queued'
                """,
                (attempt_id,),
            )
            return cur.rowcount == 1

    def finish_execution_attempt(
        self,
        attempt_id: str,
        status: str,
        exit_code: Optional[int] = None,
        stdout_log: Optional[str] = None,
        stderr_log: Optional[str] = None,
        test_summary: Optional[dict] = None,
        artifacts: Optional[list] = None,
        error_message: Optional[str] = None,
        duration_ms: Optional[int] = None,
    ) -> bool:
        """Record the outcome of an attempt (status one of EXECUTION_FINISHED_STATUSES).

        `duration_ms` should come from the execution harness's own timer
        (wall-clock in the sandbox), since it's more accurate than diffing
        the second-resolution started_at/finished_at timestamps here.
        Returns False if the attempt was already finished.
        """
        if status not in EXECUTION_FINISHED_STATUSES:
            raise ValueError(f"status must be one of {EXECUTION_FINISHED_STATUSES}")
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE execution_attempts
                SET status = ?, exit_code = ?, stdout_log = ?, stderr_log = ?,
                    test_summary_json = ?, artifacts_json = ?, error_message = ?,
                    duration_ms = ?, finished_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (
                    status,
                    exit_code,
                    stdout_log,
                    stderr_log,
                    json.dumps(test_summary, default=str) if test_summary is not None else None,
                    json.dumps(artifacts, default=str) if artifacts is not None else None,
                    error_message,
                    duration_ms,
                    attempt_id,
                ),
            )
            return cur.rowcount == 1

    def mark_cleanup_status(self, attempt_id: str, cleanup_status: str) -> bool:
        """Update cleanup_status independently of execution status: cleanup
        (tearing down the sandbox/container) can happen after, and separately
        from, whether the execution itself succeeded or failed.
        """
        if cleanup_status not in CLEANUP_STATUSES:
            raise ValueError(f"cleanup_status must be one of {CLEANUP_STATUSES}")
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE execution_attempts SET cleanup_status = ? WHERE id = ?",
                (cleanup_status, attempt_id),
            )
            return cur.rowcount == 1

    def get_execution_attempt(self, attempt_id: str) -> Optional[dict]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM execution_attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
            return self._decode_execution_row(row) if row else None

    def list_execution_attempts(
        self,
        repo_id: str,
        agent_run_id: Optional[str] = None,
        proposal_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[dict]:
        """List attempts for a repo, newest first, with optional filters."""
        query = "SELECT * FROM execution_attempts WHERE repo_id = ?"
        params: list = [repo_id]
        if agent_run_id is not None:
            query += " AND agent_run_id = ?"
            params.append(agent_run_id)
        if proposal_id is not None:
            query += " AND proposal_id = ?"
            params.append(proposal_id)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)

        with self.get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._decode_execution_row(row) for row in rows]

    def delete_execution_attempt(self, attempt_id: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM execution_attempts WHERE id = ?", (attempt_id,)
            )
            return cur.rowcount == 1

    # ------------------------------------------------------------------
    # Query logs
    # ------------------------------------------------------------------
    def log_query(
        self,
        log_id: str,
        user_id: Optional[str],
        query_type: str,
        model_used: str,
        tokens_consumed: int = 0,
        latency_ms: int = 0,
    ):
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO query_logs (
                    id, user_id, query_type, model_used, tokens_consumed, latency_ms
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (log_id, user_id, query_type, model_used, tokens_consumed, latency_ms),
            )

    def get_usage_summary(self, user_id: str) -> dict:
        with self.get_connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS queries,
                       COALESCE(SUM(tokens_consumed), 0) AS total_tokens,
                       COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
                FROM query_logs
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            return dict(row)

    # ------------------------------------------------------------------
    # Backup
    # ------------------------------------------------------------------
    def backup_to(self, dest_path: "Path | str") -> Path:
        """Write a consistent copy of the whole database to dest_path.

        Uses SQLite's own backup API, so it is safe to call while the
        database is open and in use elsewhere (it does not need exclusive
        access, and it will not copy a half-written page). The destination
        is a complete, independent .db file: opening it with Database(...)
        gives a fully working copy, including WAL-pending data that hadn't
        been checkpointed into the main file yet.
        """
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        source_conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            dest_conn = sqlite3.connect(str(dest_path))
            try:
                source_conn.backup(dest_conn)
            finally:
                dest_conn.close()
        finally:
            source_conn.close()
        return dest_path

    # ------------------------------------------------------------------
    # Retention (deleting old history rows)
    # ------------------------------------------------------------------
    def purge_old_records(self, table: str, older_than_days: int) -> int:
        """Delete rows older than N days from one retention-eligible table
        (query_logs or token_ledger). Returns how many rows were deleted.

        For execution_attempts, use purge_old_execution_attempts instead:
        it only removes finished runs, never a queued or running one.
        """
        if table not in RETENTION_TABLES:
            raise ValueError(f"table must be one of {RETENTION_TABLES}")
        if older_than_days < 0:
            raise ValueError("older_than_days must be non-negative")
        with self.get_connection() as conn:
            cur = conn.execute(
                f"DELETE FROM {table} WHERE created_at < datetime('now', ?)",
                (f"-{older_than_days} days",),
            )
            return cur.rowcount

    def purge_old_execution_attempts(self, older_than_days: int) -> int:
        """Delete finished execution attempts older than N days.

        Never deletes a 'queued' or 'running' attempt, however old its
        created_at is, since that would hide an attempt that's stuck rather
        than actually old history.
        """
        if older_than_days < 0:
            raise ValueError("older_than_days must be non-negative")
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                DELETE FROM execution_attempts
                WHERE created_at < datetime('now', ?)
                  AND status IN ('succeeded', 'failed', 'timed_out', 'cancelled')
                """,
                (f"-{older_than_days} days",),
            )
            return cur.rowcount

    def apply_retention_policy(
        self,
        query_logs_days: Optional[int] = 90,
        token_ledger_days: Optional[int] = 365,
        execution_attempts_days: Optional[int] = 30,
    ) -> dict:
        """Run the standard cleanup sweep. Pass None for any argument to
        skip that table. Returns how many rows were deleted per table.

        Defaults: query logs for 90 days, the token ledger for a year
        (kept longer, since it's effectively financial history), and
        finished execution attempts for 30 days. Call this on a schedule
        (e.g. a daily cron job); it is not run automatically.
        """
        deleted = {}
        if query_logs_days is not None:
            deleted["query_logs"] = self.purge_old_records("query_logs", query_logs_days)
        if token_ledger_days is not None:
            deleted["token_ledger"] = self.purge_old_records("token_ledger", token_ledger_days)
        if execution_attempts_days is not None:
            deleted["execution_attempts"] = self.purge_old_execution_attempts(
                execution_attempts_days
            )
        return deleted

    # ------------------------------------------------------------------
    # Integrity / recovery
    # ------------------------------------------------------------------
    def check_integrity(self) -> List[str]:
        """Run SQLite's own integrity_check. Returns ["ok"] if the database
        file is structurally sound, or a list of problems found otherwise.
        Safe to run on a live database.
        """
        with self.get_connection() as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            return [row[0] for row in rows]
