"""
Constraint Engine — tree management with scope-aware queries.

Code layer: builds structured views from raw DB data.
Does NOT call LLMs — that's the judge's job.
"""

import logging
from typing import Any, Dict, List, Optional

from .store import ConstraintStore

logger = logging.getLogger(__name__)


class ConstraintEngine:
    """Manages the constraint tree lifecycle: CRUD, fold/expand, context building."""

    def __init__(self, store: ConstraintStore):
        self._store = store

    # -- Node operations -----------------------------------------------------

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
    ) -> Optional[int]:
        # Validate scope
        if not self._store.is_valid_scope(scope):
            logger.warning("Invalid scope: %s", scope)
            # Fallback to global
            scope = "global"
        return self._store.add_node(
            scope=scope, key=key, value=value, parent_id=parent_id,
            type=type, inference_hardness=inference_hardness,
            source=source, confidence=confidence, metadata=metadata,
        )

    def get_node(self, node_id: int) -> Optional[Dict]:
        return self._store.get_node(node_id)

    def update_node(self, node_id: int, **kwargs) -> bool:
        # If scope is being changed, validate it
        if "scope" in kwargs and not self._store.is_valid_scope(kwargs["scope"]):
            logger.warning("Invalid scope in update: %s", kwargs["scope"])
            del kwargs["scope"]
        return self._store.update_node(node_id, **kwargs)

    def delete_node(self, node_id: int) -> bool:
        return self._store.delete_node(node_id)

    def move_node(self, node_id: int, new_parent_id: Optional[int]) -> bool:
        return self._store.update_node(node_id, parent_id=new_parent_id)

    # -- Relation operations -------------------------------------------------

    def add_relation(
        self,
        scope: str,
        from_node_id: int,
        to_node_id: int,
        relation_type: str = "reference",
        note: str = "",
        weight: float = 1.0,
    ) -> Optional[int]:
        if not self._store.is_valid_scope(scope):
            scope = "global"
        return self._store.add_relation(
            scope=scope, from_node_id=from_node_id, to_node_id=to_node_id,
            relation_type=relation_type, note=note, weight=weight,
        )

    def get_relations(self, node_id: int, scope: str) -> List[Dict]:
        return self._store.get_relations(node_id, scope)

    def delete_relation(self, relation_id: int) -> bool:
        return self._store.delete_relation(relation_id)

    # -- Tree views ----------------------------------------------------------

    def get_folded_view(self, scope: str, root_id: Optional[int] = None, depth: int = 1) -> Dict:
        if root_id is None:
            nodes = self._store.list_children(None, scope)
        else:
            nodes = self._store.get_subtree(root_id, max_depth=depth)
        return self._build_tree(nodes, depth)

    def get_expanded_view(self, node_id: int, depth: int = 2, scope: str = "") -> Dict:
        node = self._store.get_node(node_id)
        if not node:
            return {"error": f"Node {node_id} not found"}
        ancestors = self._store.get_ancestor_chain(node_id)
        subtree = self._store.get_subtree(node_id, max_depth=depth)
        relations = self._store.get_relations(node_id, scope) if scope else []
        return {
            "node": node,
            "ancestors": list(reversed(ancestors)),
            "subtree": self._build_tree(subtree, depth),
            "relations": self._enrich_relations(relations),
        }

    # -- Dedup & Judge context -----------------------------------------------

    def get_all_constraints_for_dedup(self, scopes: List[str]) -> List[Dict]:
        """Get flat list of all constraints in given scopes for dedup comparison."""
        return self._store.get_all_keys_values(scopes)

    def get_context_for_judge(
        self,
        scope: str,
        new_info: str,
        candidate_node_ids: Optional[List[int]] = None,
        max_depth: int = 2,
    ) -> Dict:
        overview = self.get_folded_view(scope, depth=1)

        candidates = []
        if candidate_node_ids:
            for nid in candidate_node_ids:
                expanded = self.get_expanded_view(nid, depth=max_depth, scope=scope)
                candidates.append(expanded)

        return {
            "scope": scope,
            "valid_scopes": self._store.get_valid_scopes(),
            "new_info": new_info,
            "tree_overview": overview,
            "candidate_constraints": candidates,
            "stats": self._store.get_scope_stats(scope),
        }

    # -- Search --------------------------------------------------------------

    def search(self, scope: str, query: str, limit: int = 20) -> List[Dict]:
        results = self._store.search_nodes(scope, query, limit)
        for r in results:
            if r.get("parent_id"):
                parent = self._store.get_node(r["parent_id"])
                r["_parent_key"] = parent["key"] if parent else "?"
        return results

    def find_related(self, scope: str, new_info: str, limit: int = 10) -> List[int]:
        """Code-level candidate retrieval: keyword matching."""
        keywords = [w.strip().lower() for w in new_info.split() if len(w.strip()) > 2]
        if not keywords:
            return []

        seen, ids = set(), []
        for kw in keywords[:5]:
            for r in self._store.search_nodes(scope, kw, limit=limit):
                if r["id"] not in seen:
                    seen.add(r["id"])
                    ids.append(r["id"])
        return ids[:limit]

    # -- Stats ---------------------------------------------------------------

    def get_scope_stats(self, scope: str) -> Dict:
        return self._store.get_scope_stats(scope)

    def list_scopes_with_data(self) -> List[Dict]:
        return self._store.list_scopes_with_data()

    def delete_scope_data(self, scope: str) -> bool:
        return self._store.delete_scope_data(scope)

    # Backward compat
    def get_project_stats(self, project_name: str) -> Dict:
        return self.get_scope_stats(f"project:{project_name}")

    def add_relation_compat(self, project_name, from_id, to_id, **kw):
        return self.add_relation(f"project:{project_name}", from_id, to_id, **kw)

    # -- Internal helpers ----------------------------------------------------

    def _build_tree(self, flat_nodes: List[Dict], max_depth: int) -> Dict:
        if not flat_nodes:
            return {"nodes": [], "depth": max_depth}
        by_id = {n["id"]: {**n, "children": []} for n in flat_nodes}
        roots = []
        for n in by_id.values():
            pid = n.get("parent_id")
            if pid and pid in by_id:
                by_id[pid]["children"].append(n)
            else:
                roots.append(n)
        return {"nodes": roots, "depth": max_depth}

    def _enrich_relations(self, relations: List[Dict]) -> List[Dict]:
        result = []
        for rel in relations:
            from_node = self._store.get_node(rel["from_node_id"])
            to_node = self._store.get_node(rel["to_node_id"])
            result.append({
                **rel,
                "from_key": from_node["key"] if from_node else "?",
                "to_key": to_node["key"] if to_node else "?",
            })
        return result
