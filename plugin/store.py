"""
Constraint Store — SQLite persistence layer for the skill-graph constraint system.

Uses a dedicated database file (~/.hermes/plugins/skill-graph/constraints.db)
to keep plugin data fully self-contained.
"""

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sg_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL DEFAULT 'project:default',
    parent_id INTEGER,
    key TEXT NOT NULL,
    value TEXT DEFAULT '',
    type TEXT DEFAULT 'assumption',        -- fact | preference | rule | assumption
    inference_hardness TEXT DEFAULT 'inferred', -- hard | inferred | extracted
    source TEXT DEFAULT 'inferred',
    confidence REAL DEFAULT 0.5,
    challenge_count INTEGER DEFAULT 0,
    overturned INTEGER DEFAULT 0,           -- boolean as int
    last_challenged_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    metadata TEXT DEFAULT '{}',
    FOREIGN KEY (parent_id) REFERENCES sg_nodes(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sg_relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL DEFAULT 'project:default',
    from_node_id INTEGER NOT NULL,
    to_node_id INTEGER NOT NULL,
    relation_type TEXT DEFAULT 'reference', -- reference | dependency | conflict | custom
    note TEXT DEFAULT '',
    weight REAL DEFAULT 1.0,
    created_at REAL NOT NULL,
    FOREIGN KEY (from_node_id) REFERENCES sg_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY (to_node_id) REFERENCES sg_nodes(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sg_schema_version (
    version INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sg_nodes_scope ON sg_nodes(scope);
CREATE INDEX IF NOT EXISTS idx_sg_nodes_parent ON sg_nodes(parent_id);
CREATE INDEX IF NOT EXISTS idx_sg_relations_scope ON sg_relations(scope);
CREATE INDEX IF NOT EXISTS idx_sg_relations_from ON sg_relations(from_node_id);
CREATE INDEX IF NOT EXISTS idx_sg_relations_to ON sg_relations(to_node_id);
"""

# Migration from v1 (project_name) to v2 (scope)
MIGRATION_V2 = """
-- Add scope column
ALTER TABLE sg_nodes ADD COLUMN scope TEXT NOT NULL DEFAULT 'project:default';
ALTER TABLE sg_relations ADD COLUMN scope TEXT NOT NULL DEFAULT 'project:default';

-- Migrate: project_name → scope
UPDATE sg_nodes SET scope = 'project:' || project_name WHERE scope = 'project:default';
UPDATE sg_relations SET scope = 'project:' || project_name WHERE scope = 'project:default';

-- Drop old project_name column (SQLite can't DROP COLUMN before 3.35)
-- We keep it for backward compat but all new code uses scope
"""


class ConstraintStore:
    """Thread-safe SQLite store for constraint nodes and relations."""

    def __init__(self, db_path: Optional[Path] = None):
        if db_path is None:
            db_path = Path.home() / ".hermes" / "plugins" / "skill-graph" / "constraints.db"
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._init_db()

    # -- connection management -----------------------------------------------

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self._db_path), timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def _execute_write(self, fn):
        """Thread-safe write with retry."""
        with self._write_lock:
            for attempt in range(3):
                try:
                    conn = self._get_conn()
                    result = fn(conn)
                    conn.commit()
                    return result
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 2:
                        time.sleep(0.1 * (attempt + 1))
                        continue
                    raise
        return None

    def _init_db(self):
        def _do(conn):
            # Check if DB exists and has data
            has_nodes = False
            try:
                count = conn.execute("SELECT COUNT(*) FROM sg_nodes").fetchone()[0]
                has_nodes = count > 0
            except Exception:
                pass

            conn.executescript(SCHEMA_SQL)

            # Migrate from v1 if needed
            if has_nodes:
                try:
                    # Check if project_name column exists (v1 schema)
                    conn.execute("SELECT project_name FROM sg_nodes LIMIT 1")
                    # v1 schema detected — migrate
                    try:
                        conn.executescript(MIGRATION_V2)
                        logger.info("Migrated constraint DB from v1 to v2 (scope)")
                    except Exception as e:
                        logger.debug("Migration v2 skipped (may already be done): %s", e)
                except Exception:
                    pass  # Already v2

            # Record schema version
            conn.execute("DELETE FROM sg_schema_version")
            conn.execute("INSERT INTO sg_schema_version VALUES (?)", (SCHEMA_VERSION,))

        self._execute_write(_do)

    # -- Scope management ----------------------------------------------------

    @staticmethod
    def get_valid_scopes() -> List[str]:
        """Get all valid scopes: global + domains + projects from state.db.

        Projects are pulled from state.db's projects table.
        Domains are hardcoded from memory partition config.
        """
        scopes = ["global"]

        # Domains (aligned with memory partitions)
        scopes.extend(["domain:programming", "domain:game-dev", "domain:fiction-writing"])

        # Projects from state.db
        state_db = Path.home() / ".hermes" / "state.db"
        if state_db.exists():
            try:
                conn = sqlite3.connect(str(state_db), timeout=5)
                rows = conn.execute("SELECT name FROM projects").fetchall()
                conn.close()
                for r in rows:
                    scopes.append(f"project:{r[0]}")
            except Exception:
                pass

        return scopes

    @staticmethod
    def is_valid_scope(scope: str) -> bool:
        """Check if a scope is in the whitelist."""
        return scope in ConstraintStore.get_valid_scopes()

    # -- Node CRUD -----------------------------------------------------------

    def add_node(
        self,
        scope: str,
        key: str,
        value: str = "",
        parent_id: Optional[int] = None,
        type: str = "assumption",
        inference_hardness: str = "inferred",
        source: str = "inferred",
        confidence: float = 0.5,
        metadata: Optional[Dict] = None,
        # Backward compat
        project_name: str = None,
    ) -> Optional[int]:
        # Backward compat: project_name → scope
        if project_name and scope == "project:default":
            scope = f"project:{project_name}"

        now = time.time()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)

        def _do(conn):
            cursor = conn.execute(
                """INSERT INTO sg_nodes
                   (scope, parent_id, key, value, type, inference_hardness,
                    source, confidence, challenge_count, overturned,
                    last_challenged_at, created_at, updated_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, NULL, ?, ?, ?)""",
                (scope, parent_id, key, value, type, inference_hardness,
                 source, confidence, now, now, meta_json),
            )
            return cursor.lastrowid
        return self._execute_write(_do)

    def get_node(self, node_id: int) -> Optional[Dict]:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM sg_nodes WHERE id = ?", (node_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def update_node(self, node_id: int, **kwargs) -> bool:
        """Update arbitrary fields on a node. Pass field=value as kwargs."""
        if not kwargs:
            return False
        kwargs["updated_at"] = time.time()
        sets = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [node_id]

        def _do(conn):
            conn.execute(f"UPDATE sg_nodes SET {sets} WHERE id = ?", vals)
            return True
        return self._execute_write(_do) or False

    def delete_node(self, node_id: int) -> bool:
        """Delete a node and all its descendants (cascade)."""
        def _do(conn):
            descendants = conn.execute(
                """WITH RECURSIVE sub(id) AS (
                    SELECT ? UNION ALL
                    SELECT n.id FROM sg_nodes n JOIN sub s ON n.parent_id = s.id
                ) SELECT id FROM sub""",
                (node_id,),
            ).fetchall()
            ids = [node_id] + [r[0] for r in descendants]
            placeholders = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM sg_relations WHERE from_node_id IN ({placeholders}) OR to_node_id IN ({placeholders})", ids + ids)
            conn.execute(f"DELETE FROM sg_nodes WHERE id IN ({placeholders})", ids)
            return True
        return self._execute_write(_do) or False

    def list_children(self, parent_id: Optional[int], scope: str) -> List[Dict]:
        conn = self._get_conn()
        if parent_id is None:
            rows = conn.execute(
                "SELECT * FROM sg_nodes WHERE parent_id IS NULL AND scope = ? ORDER BY key",
                (scope,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sg_nodes WHERE parent_id = ? AND scope = ? ORDER BY key",
                (parent_id, scope),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_subtree(self, node_id: int, max_depth: int = 10) -> List[Dict]:
        conn = self._get_conn()
        rows = conn.execute(
            """WITH RECURSIVE sub(id, depth) AS (
                SELECT ?, 0 UNION ALL
                SELECT n.id, s.depth + 1
                FROM sg_nodes n JOIN sub s ON n.parent_id = s.id
                WHERE s.depth < ?
            )
            SELECT n.* FROM sg_nodes n JOIN sub s ON n.id = s.id ORDER BY s.depth, n.key""",
            (node_id, max_depth),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_ancestor_chain(self, node_id: int) -> List[Dict]:
        conn = self._get_conn()
        rows = conn.execute(
            """WITH RECURSIVE anc(id) AS (
                SELECT parent_id FROM sg_nodes WHERE id = ? AND parent_id IS NOT NULL
                UNION ALL
                SELECT n.parent_id FROM sg_nodes n JOIN anc a ON n.id = a.id
                WHERE n.parent_id IS NOT NULL
            )
            SELECT n.* FROM sg_nodes n JOIN anc a ON n.id = a.id""",
            (node_id,),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def search_nodes(self, scope: str, query: str, limit: int = 20) -> List[Dict]:
        """Search nodes by key or value substring match within a scope."""
        conn = self._get_conn()
        like = f"%{query}%"
        rows = conn.execute(
            """SELECT * FROM sg_nodes
               WHERE scope = ? AND (key LIKE ? OR value LIKE ?)
               ORDER BY updated_at DESC LIMIT ?""",
            (scope, like, like, limit),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def search_nodes_cross_scope(self, query: str, scopes: List[str], limit: int = 20) -> List[Dict]:
        """Search across multiple scopes (for dedup check)."""
        conn = self._get_conn()
        like = f"%{query}%"
        placeholders = ",".join("?" * len(scopes))
        rows = conn.execute(
            f"""SELECT * FROM sg_nodes
                WHERE scope IN ({placeholders}) AND (key LIKE ? OR value LIKE ?)
                ORDER BY updated_at DESC LIMIT ?""",
            scopes + [like, like, limit],
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_all_keys_values(self, scopes: List[str]) -> List[Dict]:
        """Get all key+value pairs from given scopes (for dedup comparison)."""
        conn = self._get_conn()
        placeholders = ",".join("?" * len(scopes))
        rows = conn.execute(
            f"""SELECT id, scope, key, value, type, confidence, overturned
                FROM sg_nodes WHERE scope IN ({placeholders})
                ORDER BY scope, key""",
            scopes,
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # -- Relation CRUD -------------------------------------------------------

    def add_relation(
        self,
        scope: str,
        from_node_id: int,
        to_node_id: int,
        relation_type: str = "reference",
        note: str = "",
        weight: float = 1.0,
        # Backward compat
        project_name: str = None,
    ) -> Optional[int]:
        if project_name and scope == "project:default":
            scope = f"project:{project_name}"

        now = time.time()

        def _do(conn):
            cursor = conn.execute(
                """INSERT INTO sg_relations
                   (scope, from_node_id, to_node_id, relation_type, note, weight, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (scope, from_node_id, to_node_id, relation_type, note, weight, now),
            )
            return cursor.lastrowid
        return self._execute_write(_do)

    def get_relations(self, node_id: int, scope: str) -> List[Dict]:
        conn = self._get_conn()
        rows = conn.execute(
            """SELECT r.* FROM sg_relations r
               WHERE r.scope = ? AND (r.from_node_id = ? OR r.to_node_id = ?)""",
            (scope, node_id, node_id),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def delete_relation(self, relation_id: int) -> bool:
        def _do(conn):
            conn.execute("DELETE FROM sg_relations WHERE id = ?", (relation_id,))
            return True
        return self._execute_write(_do) or False

    # -- Challenge system ----------------------------------------------------

    def challenge_node(self, node_id: int, overturned: bool = False) -> Optional[Dict]:
        now = time.time()
        def _do(conn):
            conn.execute(
                """UPDATE sg_nodes
                   SET challenge_count = challenge_count + 1,
                       overturned = ?,
                       last_challenged_at = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (1 if overturned else 0, now, now, node_id),
            )
            row = conn.execute("SELECT * FROM sg_nodes WHERE id = ?", (node_id,)).fetchone()
            return self._row_to_dict(row) if row else None
        return self._execute_write(_do)

    # -- Scope-level stats ---------------------------------------------------

    def get_scope_stats(self, scope: str) -> Dict:
        conn = self._get_conn()
        node_count = conn.execute(
            "SELECT COUNT(*) as c FROM sg_nodes WHERE scope = ?", (scope,)
        ).fetchone()[0]
        relation_count = conn.execute(
            "SELECT COUNT(*) as c FROM sg_relations WHERE scope = ?", (scope,)
        ).fetchone()[0]
        verified = conn.execute(
            "SELECT COUNT(*) as c FROM sg_nodes WHERE scope = ? AND challenge_count >= 3 AND overturned = 0",
            (scope,),
        ).fetchone()[0]
        overturned = conn.execute(
            "SELECT COUNT(*) as c FROM sg_nodes WHERE scope = ? AND overturned = 1",
            (scope,),
        ).fetchone()[0]
        return {
            "scope": scope,
            "total_nodes": node_count,
            "total_relations": relation_count,
            "verified": verified,
            "overturned": overturned,
            "unverified": node_count - verified - overturned,
        }

    def list_scopes_with_data(self) -> List[Dict]:
        """List all scopes that have constraints."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT scope, COUNT(*) as node_count FROM sg_nodes GROUP BY scope ORDER BY scope"
        ).fetchall()
        return [{"scope": r[0], "node_count": r[1]} for r in rows]

    def delete_scope_data(self, scope: str) -> bool:
        def _do(conn):
            conn.execute("DELETE FROM sg_relations WHERE scope = ?", (scope,))
            conn.execute("DELETE FROM sg_nodes WHERE scope = ?", (scope,))
            return True
        return self._execute_write(_do) or False

    # Backward compat
    def get_project_stats(self, project_name: str) -> Dict:
        return self.get_scope_stats(f"project:{project_name}")

    def delete_project_data(self, project_name: str) -> bool:
        return self.delete_scope_data(f"project:{project_name}")

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _row_to_dict(row) -> Dict:
        if row is None:
            return {}
        if isinstance(row, sqlite3.Row):
            d = dict(row)
        elif isinstance(row, dict):
            d = row
        else:
            d = dict(row)
        if "metadata" in d and isinstance(d["metadata"], str):
            try:
                d["metadata"] = json.loads(d["metadata"])
            except (json.JSONDecodeError, TypeError):
                d["metadata"] = {}
        return d
