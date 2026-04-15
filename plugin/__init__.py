"""
Skill Graph Constraint Plugin — auto-extracting project knowledge as a constraint tree.

Registers:
  - Tools: skill_graph_constraint, skill_graph_query
  - Hooks: post_tool_call, on_session_start, on_session_end
"""

import logging

from .store import ConstraintStore
from .engine import ConstraintEngine
from .judge import ConstraintJudge
from .tracker import ConstraintTracker
from .tools import set_engine, _handle_constraint, _handle_query, CONSTRAINT_SCHEMA, QUERY_SCHEMA

logger = logging.getLogger(__name__)

# Module-level singletons (survive across register calls)
_store = None
_engine_instance = None
_judge = None
_tracker = None


def register(ctx):
    """Plugin entry point — called by hermes plugin loader."""
    global _store, _engine_instance, _judge, _tracker

    logger.info("Loading skill-graph constraint plugin...")

    # Initialize layers
    _store = ConstraintStore()
    _engine_instance = ConstraintEngine(_store)
    _judge = ConstraintJudge()
    _tracker = ConstraintTracker(_engine_instance, _judge)

    # Wire engine to tools module
    set_engine(_engine_instance)

    # Register tools
    ctx.register_tool(
        name="skill_graph_constraint",
        toolset="skill-graph",
        schema=CONSTRAINT_SCHEMA,
        handler=_handle_constraint,
        description="Manage project constraint tree (add/update/delete nodes and relations)",
        emoji="🧠",
    )

    ctx.register_tool(
        name="skill_graph_query",
        toolset="skill-graph",
        schema=QUERY_SCHEMA,
        handler=_handle_query,
        description="Query constraint tree (tree view, search, stats, expand)",
        emoji="🔍",
    )

    # Register hooks
    ctx.register_hook("post_llm_call", _tracker.on_post_llm_call)
    ctx.register_hook("post_tool_call", _tracker.on_post_tool_call)
    ctx.register_hook("on_session_start", _tracker.on_session_start)
    ctx.register_hook("on_session_end", _tracker.on_session_end)

    logger.info("Skill-graph constraint plugin loaded: 2 tools, 3 hooks")
