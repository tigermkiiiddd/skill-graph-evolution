"""
Constraint Judge — two-step LLM pipeline:
1. Dedup: check if new info duplicates existing constraints
2. Judge: decide add/update/challenge/ignore
"""

import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Step 1: Dedup prompt
DEDUP_SYSTEM_PROMPT = """You are a constraint deduplicator. You check if new information duplicates or contradicts existing constraints.

You receive:
- existing_constraints: list of all constraints in relevant scopes [{id, scope, key, value, type, confidence, overturned}]
- new_info: the new information to check

Your job: find if any existing constraint is semantically the same as (or contradicts) the new info.

OUTPUT FORMAT — respond with ONLY a JSON object:
{
  "is_duplicate": true/false,
  "duplicate_ids": [1, 2],      // IDs of constraints that say the same thing
  "conflict_ids": [3],           // IDs of constraints that contradict the new info
  "scope": "project:hermes-hudui", // which scope this belongs to (MUST be from valid_scopes list)
  "reason": "one sentence"
}

Rules:
- Semantic matching: "主角叫张三" and "主角的名字是张三" are duplicates
- If a constraint is overturned, it's not a duplicate
- Be conservative: only flag clear duplicates/conflicts
- scope MUST be one of the valid_scopes provided. NEVER invent a scope.
- If unsure about scope, use "global"
- Respond with ONLY the JSON, no other text.
"""

# Step 2: Judge prompt (only called if dedup says "not a duplicate")
JUDGE_SYSTEM_PROMPT = """You are a constraint judge. You analyze new information and decide what constraint to create.

You receive:
- tree_overview: folded view of the constraint tree in the target scope
- candidate_constraints: expanded nodes that may be related
- new_info: the new information
- valid_scopes: list of allowed scopes (use ONLY these)
- stats: scope statistics

Decide ONE action:
- "add": Create a new constraint node (also used in conflict mode: means new info wins)
- "ignore": Not relevant / old constraint still holds (in conflict mode: old wins)

OUTPUT FORMAT — respond with ONLY a JSON object:
{
  "action": "add|ignore",
  "reason": "one sentence explanation",
  "new_node": {
    "key": "short name",
    "value": "the constraint content",
    "parent_id": null,
    "type": "fact|preference|rule|assumption",
    "inference_hardness": "hard|inferred|extracted",
    "confidence": 0.8
  }
}

Rules:
- Only include fields relevant to your action.
- Keep "key" short (1-3 words). Put detail in "value".
- Be conservative. When in doubt, "ignore".
- scope is already determined — just decide if this is worth adding.
- Respond with ONLY the JSON, no other text.
"""


def _call_llm(messages: list, temperature: float = 0.1, max_tokens: int = 500, timeout: int = 15) -> Optional[str]:
    """Call LLM via auxiliary_client."""
    try:
        from agent.auxiliary_client import call_llm
        response = call_llm(
            task="compression",
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        )
        return response.choices[0].message.content or None
    except Exception as e:
        logger.debug("LLM call failed: %s", e)
        return None


def _parse_json(content: str) -> Optional[Dict]:
    """Parse JSON from LLM response, handling markdown fences."""
    text = content.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end])
            except json.JSONDecodeError:
                pass
    logger.debug("Failed to parse JSON: %s", text[:200])
    return None


class ConstraintJudge:
    """Two-step judge: dedup then decide."""

    def __init__(self):
        self._call_count = 0
        self._dedup_count = 0
        self._last_error = None

    def dedup(self, existing_constraints: List[Dict], new_info: str, valid_scopes: List[str]) -> Optional[Dict]:
        """Step 1: Check if new info duplicates or conflicts with existing constraints."""
        # Format constraints for LLM
        constraint_list = []
        for c in existing_constraints:
            constraint_list.append({
                "id": c["id"],
                "scope": c.get("scope", "?"),
                "key": c["key"],
                "value": c.get("value", ""),
                "type": c.get("type", "?"),
                "confidence": c.get("confidence", 0),
                "overturned": c.get("overturned", False),
            })

        user_msg = json.dumps({
            "existing_constraints": constraint_list,
            "new_info": new_info,
            "valid_scopes": valid_scopes,
        }, ensure_ascii=False)

        content = _call_llm([
            {"role": "system", "content": DEDUP_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ])
        if not content:
            return None

        result = _parse_json(content)
        if result:
            self._dedup_count += 1
        return result

    def judge(self, context: Dict) -> Optional[Dict]:
        """Step 2: Decide what to do with non-duplicate new info."""
        user_msg = self._build_judge_message(context)

        content = _call_llm([
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ])
        if not content:
            return None

        result = _parse_json(content)
        if result:
            action = result.get("action")
            if action not in ("add", "ignore"):
                logger.debug("Judge returned invalid action: %s", action)
                return None
            self._call_count += 1
        return result

    def _build_judge_message(self, context: Dict) -> str:
        parts = []
        parts.append(f"Target scope: {context.get('scope', 'unknown')}")
        parts.append(f"Valid scopes: {json.dumps(context.get('valid_scopes', []))}")
        parts.append(f"Stats: {json.dumps(context.get('stats', {}), ensure_ascii=False)}")

        overview = context.get("tree_overview", {})
        if overview.get("nodes"):
            parts.append("\nConstraint tree overview:")
            parts.append(self._format_tree(overview["nodes"], indent=0))

        parts.append(f"\nNew information: {context.get('new_info', '')}")

        candidates = context.get("candidate_constraints", [])
        if candidates:
            parts.append(f"\nRelated constraints ({len(candidates)} expanded):")
            for c in candidates:
                node = c.get("node", {})
                parts.append(f"  [{node.get('id')}] {node.get('key')}: {node.get('value')}")

        return "\n".join(parts)

    def _format_tree(self, nodes: List[Dict], indent: int = 0) -> str:
        lines = []
        prefix = "  " * indent
        for n in nodes:
            lines.append(f"{prefix}├── [{n.get('id')}] {n.get('key')}: {n.get('value')} ({n.get('type', '?')})")
            children = n.get("children", [])
            if children:
                lines.append(self._format_tree(children, indent + 1))
        return "\n".join(lines)

    @property
    def stats(self) -> Dict:
        return {
            "judge_calls": self._call_count,
            "dedup_calls": self._dedup_count,
            "last_error": self._last_error,
        }
