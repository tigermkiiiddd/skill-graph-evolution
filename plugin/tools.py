"""
Tools — registers constraint management tools with hermes agent.

Two tools:
1. skill_graph_constraint — CRUD for constraint nodes + relations
2. skill_graph_query — query tree structure, stats, search
"""

import json
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_engine = None


def set_engine(engine):
    global _engine
    _engine = engine


# =============================================================================
# Tool 1: skill_graph_constraint
# =============================================================================

CONSTRAINT_SCHEMA = {
    "name": "skill_graph_constraint",
    "description": (
        "Manage the project constraint tree — add/update/delete constraint nodes "
        "and cross-node relations. Constraints are project knowledge organized as "
        "a mind-map: facts, preferences, rules, and assumptions."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "update", "delete", "move", "add_relation", "delete_relation", "challenge"],
                "description": "Action to perform",
            },
            "scope": {
                "type": "string",
                "description": "Scope (e.g. 'global', 'domain:programming', 'project:hermes-hudui'). Must be from valid scope list.",
            },
            "node_id": {
                "type": "integer",
                "description": "Target node ID (for update/delete/move/challenge)",
            },
            "key": {
                "type": "string",
                "description": "Node key/label (short name, 1-3 words)",
            },
            "value": {
                "type": "string",
                "description": "Node value/content",
            },
            "parent_id": {
                "type": "integer",
                "description": "Parent node ID (null for root-level)",
            },
            "type": {
                "type": "string",
                "enum": ["fact", "preference", "rule", "assumption"],
                "description": "Constraint type",
            },
            "inference_hardness": {
                "type": "string",
                "enum": ["hard", "inferred", "extracted"],
                "description": "How certain this constraint is",
            },
            "confidence": {
                "type": "number",
                "description": "Confidence score 0-1",
            },
            "from_node_id": {"type": "integer"},
            "to_node_id": {"type": "integer"},
            "relation_type": {"type": "string"},
            "relation_id": {"type": "integer"},
            "note": {"type": "string"},
            "overturned": {"type": "boolean"},
            # backward compat
            "project": {
                "type": "string",
                "description": "Project name (backward compat, prefer scope)",
            },
        },
        "required": ["action"],
    },
}


def _handle_constraint(args: dict, **kwargs) -> str:
    if _engine is None:
        return json.dumps({"error": "Constraint engine not initialized"}, ensure_ascii=False)

    action = args.get("action", "")
    # backward compat: project → scope
    scope = args.get("scope", "global")
    project = args.get("project")
    if project and scope == "global":
        scope = f"project:{project}"

    try:
        if action == "add":
            node_id = _engine.add_node(
                scope=scope,
                key=args.get("key", ""),
                value=args.get("value", ""),
                parent_id=args.get("parent_id"),
                type=args.get("type", "assumption"),
                inference_hardness=args.get("inference_hardness", "inferred"),
                confidence=args.get("confidence", 0.5),
            )
            return json.dumps({"ok": True, "node_id": node_id, "scope": scope}, ensure_ascii=False)

        elif action == "update":
            node_id = args.get("node_id")
            if not node_id:
                return json.dumps({"error": "node_id required for update"}, ensure_ascii=False)
            fields = {}
            for k in ("key", "value", "parent_id", "type", "inference_hardness", "confidence", "scope"):
                if k in args:
                    fields[k] = args[k]
            ok = _engine.update_node(node_id, **fields)
            return json.dumps({"ok": ok}, ensure_ascii=False)

        elif action == "delete":
            node_id = args.get("node_id")
            if not node_id:
                return json.dumps({"error": "node_id required for delete"}, ensure_ascii=False)
            ok = _engine.delete_node(node_id)
            return json.dumps({"ok": ok}, ensure_ascii=False)

        elif action == "move":
            node_id = args.get("node_id")
            new_parent = args.get("parent_id")
            if not node_id:
                return json.dumps({"error": "node_id required for move"}, ensure_ascii=False)
            ok = _engine.move_node(node_id, new_parent)
            return json.dumps({"ok": ok}, ensure_ascii=False)

        elif action == "add_relation":
            rel_id = _engine.add_relation(
                scope=scope,
                from_node_id=args.get("from_node_id"),
                to_node_id=args.get("to_node_id"),
                relation_type=args.get("relation_type", "reference"),
                note=args.get("note", ""),
            )
            return json.dumps({"ok": True, "relation_id": rel_id}, ensure_ascii=False)

        elif action == "delete_relation":
            rel_id = args.get("relation_id")
            if not rel_id:
                return json.dumps({"error": "relation_id required"}, ensure_ascii=False)
            ok = _engine.delete_relation(rel_id)
            return json.dumps({"ok": ok}, ensure_ascii=False)

        elif action == "challenge":
            node_id = args.get("node_id")
            if not node_id:
                return json.dumps({"error": "node_id required for challenge"}, ensure_ascii=False)
            overturned = args.get("overturned", False)
            result = _engine._store.challenge_node(node_id, overturned=overturned)
            return json.dumps({"ok": True, "node": result}, ensure_ascii=False)

        else:
            return json.dumps({"error": f"Unknown action: {action}"}, ensure_ascii=False)

    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# =============================================================================
# Tool 2: skill_graph_query
# =============================================================================

QUERY_SCHEMA = {
    "name": "skill_graph_query",
    "description": (
        "Query the project constraint tree — get tree views, search nodes, "
        "view relations, scope statistics."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["tree", "expand", "search", "stats", "relations", "ancestors", "scopes"],
                "description": "Query type",
            },
            "scope": {
                "type": "string",
                "description": "Scope to query (e.g. 'global', 'domain:programming', 'project:hermes-hudui')",
            },
            "node_id": {"type": "integer"},
            "depth": {"type": "integer"},
            "query": {"type": "string"},
            "limit": {"type": "integer"},
            # backward compat
            "project": {"type": "string"},
        },
        "required": ["action"],
    },
}


def _handle_query(args: dict, **kwargs) -> str:
    if _engine is None:
        return json.dumps({"error": "Constraint engine not initialized"}, ensure_ascii=False)

    action = args.get("action", "")
    scope = args.get("scope", "global")
    project = args.get("project")
    if project and scope == "global":
        scope = f"project:{project}"

    try:
        if action == "tree":
            root_id = args.get("node_id")
            depth = args.get("depth", 1)
            result = _engine.get_folded_view(scope, root_id=root_id, depth=depth)
            return json.dumps(result, ensure_ascii=False, default=str)

        elif action == "expand":
            node_id = args.get("node_id")
            if not node_id:
                return json.dumps({"error": "node_id required for expand"}, ensure_ascii=False)
            depth = args.get("depth", 2)
            result = _engine.get_expanded_view(node_id, depth=depth, scope=scope)
            return json.dumps(result, ensure_ascii=False, default=str)

        elif action == "search":
            query = args.get("query", "")
            if not query:
                return json.dumps({"error": "query required for search"}, ensure_ascii=False)
            limit = args.get("limit", 20)
            results = _engine.search(scope, query, limit=limit)
            return json.dumps({"results": results}, ensure_ascii=False, default=str)

        elif action == "stats":
            stats = _engine.get_scope_stats(scope)
            return json.dumps(stats, ensure_ascii=False)

        elif action == "relations":
            node_id = args.get("node_id")
            if not node_id:
                return json.dumps({"error": "node_id required for relations"}, ensure_ascii=False)
            relations = _engine.get_relations(node_id, scope)
            return json.dumps({"relations": relations}, ensure_ascii=False, default=str)

        elif action == "ancestors":
            node_id = args.get("node_id")
            if not node_id:
                return json.dumps({"error": "node_id required for ancestors"}, ensure_ascii=False)
            ancestors = _engine._store.get_ancestor_chain(node_id)
            return json.dumps({"ancestors": list(reversed(ancestors))}, ensure_ascii=False, default=str)

        elif action == "scopes":
            scopes = _engine.list_scopes_with_data()
            valid = _engine._store.get_valid_scopes()
            return json.dumps({"scopes_with_data": scopes, "valid_scopes": valid}, ensure_ascii=False)

        else:
            return json.dumps({"error": f"Unknown action: {action}"}, ensure_ascii=False)

    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
