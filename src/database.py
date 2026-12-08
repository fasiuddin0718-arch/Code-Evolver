import sqlite3
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional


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

CREATE INDEX IF NOT EXISTS idx_wiki_pages_repo ON wiki_pages(repo_id);
CREATE INDEX IF NOT EXISTS idx_impact_runs_repo ON impact_runs(repo_id);
CREATE INDEX IF NOT EXISTS idx_impact_runs_commit ON impact_runs(repo_id, commit_sha);
CREATE INDEX IF NOT EXISTS idx_query_logs_user ON query_logs(user_id, created_at);
"""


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
        conn.execute("PRAGMA journal_mode = WAL")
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
            conn.executescript(SCHEMA_SQL)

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

    def update_user_tier(self, user_id: str, tier: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE users SET tier = ? WHERE id = ?", (tier, user_id)
            )
            return cur.rowcount == 1

    def deduct_tokens(self, user_id: str, amount: int) -> bool:
        """Atomically deduct tokens. Returns False if the balance is insufficient."""
        if amount < 0:
            raise ValueError("amount must be non-negative")
        with self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET token_balance = token_balance - ?
                WHERE id = ? AND token_balance >= ?
                """,
                (amount, user_id, amount),
            )
            return cur.rowcount == 1

    def add_tokens(self, user_id: str, amount: int) -> bool:
        if amount < 0:
            raise ValueError("amount must be non-negative")
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE users SET token_balance = token_balance + ? WHERE id = ?",
                (amount, user_id),
            )
            return cur.rowcount == 1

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
        """Delete a repository; its wiki pages and impact runs cascade."""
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
        result["source_files"] = json.loads(src) if src else []
        result["ast_symbols"] = json.loads(sym) if sym else []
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

