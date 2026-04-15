"""
Tracker — passive constraint extraction from conversation flow.

Two-step pipeline:
1. Dedup: LLM checks if info duplicates/conflicts existing constraints
2. Judge: If new, LLM decides how to add it

Scope is always validated against whitelist (global + domains + projects from state.db).
"""

import json
import logging
import time
import threading
from typing import Any, Dict, List, Optional

from .store import ConstraintStore
from .engine import ConstraintEngine
from .judge import ConstraintJudge

logger = logging.getLogger(__name__)

MIN_CONTENT_LENGTH = 20

OWN_TOOLS = {"skill_graph_constraint", "skill_graph_query"}

FLUSH_INTERVAL = 30


class ConstraintTracker:
    """Passively extracts constraints from conversation flow."""

    def __init__(self, engine: ConstraintEngine, judge: ConstraintJudge):
        self._engine = engine
        self._judge = judge
        self._store = engine._store
        self._queue: List[Dict] = []
        self._lock = threading.Lock()
        self._current_project: Optional[str] = None
        self._flush_timer: Optional[threading.Timer] = None

    def set_project(self, project_name: str):
        self._current_project = project_name

    # -- Hooks ---------------------------------------------------------------

    def on_post_llm_call(self, **kwargs):
        assistant_reply = kwargs.get("assistant_response", "")
        user_message = kwargs.get("user_message", "")

        if hasattr(assistant_reply, "choices"):
            try:
                assistant_reply = assistant_reply.choices[0].message.content or ""
            except (IndexError, AttributeError):
                assistant_reply = str(assistant_reply)

        combined = f"{user_message} {assistant_reply}".strip()
        if len(combined) < MIN_CONTENT_LENGTH:
            return
        if any(t in combined for t in OWN_TOOLS):
            return

        self._enqueue({
            "source": "conversation",
            "user_message": str(user_message)[:2000],
            "assistant_reply": str(assistant_reply)[:2000],
            "timestamp": time.time(),
        })

    def on_post_tool_call(self, **kwargs):
        tool_name = kwargs.get("tool_name", "")
        args = kwargs.get("args", {})

        if tool_name in OWN_TOOLS:
            return

        if tool_name == "memory" and isinstance(args, dict):
            action = args.get("action")
            content = args.get("content", "")
            if action in ("add", "replace") and content:
                self._enqueue({
                    "source": "memory_write",
                    "content": content[:2000],
                    "timestamp": time.time(),
                    "hardness": "hard",
                })

    def on_session_start(self, **kwargs):
        self._start_flush_timer()

    def on_session_end(self, **kwargs):
        self._flush()
        self._stop_flush_timer()

    # -- Internal ------------------------------------------------------------

    def _enqueue(self, info: Dict):
        with self._lock:
            self._queue.append(info)
            if len(self._queue) >= 10:
                self._do_flush_unlocked()

    def _flush(self):
        with self._lock:
            if not self._queue:
                return
            batch = self._queue[:]
            self._queue.clear()
        for info in batch:
            try:
                self._process_one(info)
            except Exception as e:
                logger.debug("Constraint processing error: %s", e)

    def _do_flush_unlocked(self):
        if not self._queue:
            return
        batch = self._queue[:]
        self._queue.clear()
        for info in batch:
            try:
                self._process_one(info)
            except Exception as e:
                logger.debug("Constraint processing error: %s", e)

    def _resolve_scope(self, info: Dict) -> str:
        """Determine target scope based on current context."""
        if self._current_project:
            scope = f"project:{self._current_project}"
            if self._store.is_valid_scope(scope):
                return scope
        return "global"

    def _process_one(self, info: Dict):
        scope = self._resolve_scope(info)

        # Build new_info
        if info["source"] == "conversation":
            user_msg = info.get("user_message", "")
            assistant_msg = info.get("assistant_reply", "")
            new_info = f"User: {user_msg}\nAssistant: {assistant_msg}"
        elif info["source"] == "memory_write":
            new_info = info.get("content", "")
        else:
            return

        if not new_info.strip():
            return

        valid_scopes = self._store.get_valid_scopes()

        # Collect scopes to check for dedup: target scope + global
        dedup_scopes = list(set([scope, "global"]))
        # Add domain scopes that match
        for s in valid_scopes:
            if s.startswith("domain:"):
                dedup_scopes.append(s)
        dedup_scopes = list(set(dedup_scopes))

        # Step 1: Get all existing constraints for dedup
        existing = self._engine.get_all_constraints_for_dedup(dedup_scopes)

        # Step 2: Dedup check
        dedup_result = self._judge.dedup(existing, new_info, valid_scopes)
        if not dedup_result:
            return

        duplicate_ids = dedup_result.get("duplicate_ids", [])
        conflict_ids = dedup_result.get("conflict_ids", [])
        deduped_scope = dedup_result.get("scope", scope)

        # Validate deduped scope
        if not self._store.is_valid_scope(deduped_scope):
            deduped_scope = scope

        # Handle duplicates: update existing
        if duplicate_ids:
            logger.info("Dedup found %d duplicates, updating latest", len(duplicate_ids))
            latest_id = duplicate_ids[-1]
            self._store.update_node(latest_id, updated_at=time.time())
            return

        # Handle conflicts: let judge decide who wins
        if conflict_ids:
            conflict_nodes = []
            for cid in conflict_ids:
                node = self._store.get_node(cid)
                if node:
                    conflict_nodes.append(node)

            # Judge decides: keep old (ignore new) or overturn old (add new)
            judgment = self._judge.judge({
                "scope": deduped_scope,
                "valid_scopes": valid_scopes,
                "new_info": new_info,
                "tree_overview": {"nodes": conflict_nodes},
                "candidate_constraints": [{"node": n} for n in conflict_nodes],
                "stats": self._engine.get_scope_stats(deduped_scope),
                "conflict_mode": True,  # hint: this is a conflict resolution
            })

            if judgment and judgment.get("action") == "add":
                # Judge says new info wins → overturn old, add new
                for cid in conflict_ids:
                    self._store.challenge_node(cid, overturned=True)
                    logger.info("Constraint %d overturned by new info", cid)

                new_node = judgment.get("new_node", {})
                if new_node.get("key"):
                    self._engine.add_node(
                        scope=deduped_scope,
                        key=new_node["key"],
                        value=new_node.get("value", ""),
                        type=new_node.get("type", "assumption"),
                        inference_hardness="extracted",
                        source="conflict_resolution",
                        confidence=new_node.get("confidence", 0.6),
                    )
                    logger.info("New constraint added after conflict: %s", new_node["key"])
            else:
                # Judge says old constraint holds → just increment challenge count
                for cid in conflict_ids:
                    self._store.challenge_node(cid, overturned=False)
                    logger.info("Constraint %d survived challenge", cid)
            return

        # No duplicate, no conflict → judge decides if worth adding
        candidate_ids = self._engine.find_related(deduped_scope, new_info, limit=5)
        context = self._engine.get_context_for_judge(
            scope=deduped_scope,
            new_info=new_info,
            candidate_node_ids=candidate_ids if candidate_ids else None,
            max_depth=2,
        )

        judgment = self._judge.judge(context)
        if not judgment or judgment.get("action") != "add":
            return

        # Execute: add new node
        new_node = judgment.get("new_node", {})
        if new_node.get("key"):
            hardness = info.get("hardness") or new_node.get("inference_hardness", "extracted")
            source = "user_explicit" if info.get("source") == "memory_write" else "inferred"
            self._engine.add_node(
                scope=deduped_scope,
                key=new_node["key"],
                value=new_node.get("value", ""),
                parent_id=new_node.get("parent_id"),
                type=new_node.get("type", "assumption"),
                inference_hardness=hardness,
                source=source,
                confidence=new_node.get("confidence", 0.3),
            )
            logger.info("Constraint added: %s (scope=%s, source=%s)", new_node["key"], deduped_scope, source)

    def _auto_add(self, scope: str, new_info: str, source_info: Dict):
        """Auto-add a constraint when we know it's needed (e.g. after conflict)."""
        # Extract a short key from the info
        key = new_info[:30].replace("\n", " ").strip()
        if len(key) == 30:
            key += "…"
        hardness = source_info.get("hardness", "extracted")
        source = "user_explicit" if source_info.get("source") == "memory_write" else "inferred"
        self._engine.add_node(
            scope=scope,
            key=key,
            value=new_info[:500],
            type="fact",
            inference_hardness=hardness,
            source=source,
            confidence=0.7,
        )

    def _start_flush_timer(self):
        self._stop_flush_timer()
        self._flush_timer = threading.Timer(FLUSH_INTERVAL, self._flush)
        self._flush_timer.daemon = True
        self._flush_timer.start()

    def _stop_flush_timer(self):
        if self._flush_timer:
            self._flush_timer.cancel()
            self._flush_timer = None

    @property
    def stats(self) -> Dict:
        with self._lock:
            return {
                "queue_size": len(self._queue),
                "current_project": self._current_project,
            }
