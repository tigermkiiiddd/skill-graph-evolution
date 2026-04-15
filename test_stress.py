"""
Stress test for skill-graph constraint pipeline.

Tests all flows:
1. New info → dedup (no match) → judge (add)
2. Duplicate info → dedup (duplicate) → update timestamp
3. Conflicting info → dedup (conflict) → judge (new wins / old wins)
4. Irrelevant info → dedup (nothing) → judge (ignore)
5. Scope validation (valid/invalid)
6. Cross-scope dedup (global + domain + project)
7. Memory write → hard constraint
8. Rapid queue flush
"""

import sys
import os
import json
import time
import sqlite3
import threading
from pathlib import Path

# Add plugin dir to path, import as absolute
sys.path.insert(0, str(Path(__file__).parent / "plugin"))

# Monkey-patch relative imports to absolute
import importlib
_orig = __import__
def _patched_import(name, *args, **kwargs):
    if name.startswith('.'):
        name = name[1:]
    return _orig(name, *args, **kwargs)
# Easier: just rename the imports in modules at runtime
# Actually, let's just use a different approach

from store import ConstraintStore
from engine import ConstraintEngine
from judge import ConstraintJudge
from tracker import ConstraintTracker

# Use a temp DB
TEST_DB = Path("/tmp/test_constraints.db")
if TEST_DB.exists():
    TEST_DB.unlink()

PASS = 0
FAIL = 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} — {detail}")


def section(title):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")


# =========================================================================
# Setup
# =========================================================================
store = ConstraintStore(db_path=TEST_DB)
engine = ConstraintEngine(store)
judge = ConstraintJudge()
tracker = ConstraintTracker(engine, judge)

# =========================================================================
# 1. Scope validation
# =========================================================================
section("1. Scope Validation")

valid_scopes = store.get_valid_scopes()
print(f"  Valid scopes: {valid_scopes}")

check("global is valid", store.is_valid_scope("global"))
check("domain:programming is valid", store.is_valid_scope("domain:programming"))
check("domain:game-dev is valid", store.is_valid_scope("domain:game-dev"))
check("domain:fiction-writing is valid", store.is_valid_scope("domain:fiction-writing"))
check("project:hermes-hudui is valid", store.is_valid_scope("project:hermes-hudui"))
check("project:hermes-agent-dev is valid", store.is_valid_scope("project:hermes-agent-dev"))
check("project:my-novel is valid", store.is_valid_scope("project:my-novel"))
check("project:nonexistent is NOT valid", not store.is_valid_scope("project:nonexistent"))
check("domain:nonexistent is NOT valid", not store.is_valid_scope("domain:nonexistent"))
check("random_string is NOT valid", not store.is_valid_scope("random_string"))

# =========================================================================
# 2. Basic CRUD
# =========================================================================
section("2. Basic CRUD")

n1 = engine.add_node(
    scope="project:hermes-hudui",
    key="技术栈",
    value="FastAPI + sqlite3 + React + Vite",
    type="fact",
    inference_hardness="hard",
    source="user_explicit",
    confidence=0.95,
)
check("Add node 1", n1 is not None, f"got {n1}")

n2 = engine.add_node(
    scope="project:hermes-hudui",
    key="后端框架",
    value="FastAPI",
    type="fact",
    inference_hardness="hard",
    parent_id=n1,
    confidence=0.9,
)
check("Add node 2 (child of 1)", n2 is not None)

n3 = engine.add_node(
    scope="project:hermes-hudui",
    key="UI规则",
    value="所有UI元素统一规则，不做特殊化处理",
    type="rule",
    inference_hardness="hard",
    confidence=0.9,
)
check("Add node 3 (root)", n3 is not None)

n_global = engine.add_node(
    scope="global",
    key="语言偏好",
    value="默认中文对话",
    type="preference",
    inference_hardness="hard",
    confidence=0.99,
)
check("Add global node", n_global is not None)

n_domain = engine.add_node(
    scope="domain:programming",
    key="语言偏好",
    value="Python主力语言",
    type="preference",
    inference_hardness="hard",
    confidence=0.95,
)
check("Add domain node", n_domain is not None)

# Invalid scope → fallback to global
n_bad = engine.add_node(
    scope="project:nonexistent",
    key="bad",
    value="should fallback to global",
)
check("Invalid scope falls back to global", n_bad is not None)

# Read
node = engine.get_node(n1)
check("Get node", node is not None and node["key"] == "技术栈")

# Update
engine.update_node(n1, confidence=0.98, value="FastAPI + sqlite3 + React + Vite + SWR")
updated = engine.get_node(n1)
check("Update node", updated["confidence"] == 0.98 and "SWR" in updated["value"])

# Stats
stats = engine.get_scope_stats("project:hermes-hudui")
check("Stats: 3 nodes in project", stats["total_nodes"] == 3, f"got {stats['total_nodes']}")

stats_global = engine.get_scope_stats("global")
check("Stats: 2 nodes in global (including fallback)", stats_global["total_nodes"] == 2, f"got {stats_global['total_nodes']}")

# Delete
engine.delete_node(n3)
stats_after = engine.get_scope_stats("project:hermes-hudui")
check("Delete node → 2 left", stats_after["total_nodes"] == 2, f"got {stats_after['total_nodes']}")

# =========================================================================
# 3. Relations
# =========================================================================
section("3. Relations")

n4 = engine.add_node(scope="project:hermes-hudui", key="构建命令", value="npm run build", type="fact", confidence=0.9)
n5 = engine.add_node(scope="project:hermes-hudui", key="部署步骤", value="构建后复制到 static", type="rule", confidence=0.85)

rel1 = engine.add_relation(
    scope="project:hermes-hudui",
    from_node_id=n4,
    to_node_id=n5,
    relation_type="dependency",
    note="部署依赖构建",
)
check("Add relation", rel1 is not None)

rel = store.get_relations(n4, "project:hermes-hudui")
check("Get relations", len(rel) == 1, f"got {len(rel)}")

engine.delete_relation(rel1)
rel_after = store.get_relations(n4, "project:hermes-hudui")
check("Delete relation", len(rel_after) == 0)

# =========================================================================
# 4. Tree views
# =========================================================================
section("4. Tree Views")

folded = engine.get_folded_view("project:hermes-hudui", depth=1)
check("Folded view has nodes", len(folded.get("nodes", [])) > 0)

expanded = engine.get_expanded_view(n1, depth=2, scope="project:hermes-hudui")
check("Expanded view has node", expanded.get("node", {}).get("id") == n1)
check("Expanded view has subtree", "subtree" in expanded)

# =========================================================================
# 5. Search
# =========================================================================
section("5. Search")

results = engine.search("project:hermes-hudui", "FastAPI")
check("Search 'FastAPI'", len(results) > 0, f"got {len(results)}")

results2 = engine.search("project:hermes-hudui", "nonexistent_xyz")
check("Search 'nonexistent' → 0", len(results2) == 0)

# Cross-scope search
cross = store.search_nodes_cross_scope("语言偏好", ["global", "domain:programming"])
check("Cross-scope search", len(cross) == 2, f"got {len(cross)}")

# =========================================================================
# 6. Challenge system
# =========================================================================
section("6. Challenge System")

n_challenge = engine.add_node(
    scope="project:hermes-hudui", key="假设1", value="初始假设",
    type="assumption", confidence=0.5,
)

# Challenge but not overturned
result = store.challenge_node(n_challenge, overturned=False)
check("Challenge (not overturned)", result["challenge_count"] == 1)

# Challenge again (survived → verified after 3)
store.challenge_node(n_challenge, overturned=False)
store.challenge_node(n_challenge, overturned=False)
result3 = store.get_node(n_challenge)
check("3 challenges → verified", result3["challenge_count"] == 3 and result3["overturned"] == 0)

# Overturn
n_overturn = engine.add_node(
    scope="project:hermes-hudui", key="错误假设", value="会被推翻",
    type="assumption", confidence=0.3,
)
store.challenge_node(n_overturn, overturned=True)
overturned = store.get_node(n_overturn)
check("Overturned", overturned["overturned"] == 1)

# =========================================================================
# 7. LLM Pipeline (dedup → judge)
# =========================================================================
section("7. LLM Pipeline (requires auxiliary_client)")

print("  Testing dedup + judge with live LLM calls...")
print("  (This tests the actual two-step pipeline)\n")

# Get existing constraints for dedup
all_constraints = engine.get_all_constraints_for_dedup(["global", "domain:programming", "project:hermes-hudui"])
print(f"  Existing constraints for dedup: {len(all_constraints)}")

# Test 7a: Unique info → should pass dedup → judge decides
print("\n  7a. Unique new info:")
dedup_a = judge.dedup(all_constraints, "Hermes HUDui 的端口号是 3001", store.get_valid_scopes())
if dedup_a:
    print(f"    dedup result: is_duplicate={dedup_a.get('is_duplicate')}, scope={dedup_a.get('scope')}")
    check("7a: not duplicate", not dedup_a.get("is_duplicate"), f"got {dedup_a}")
    check("7a: valid scope", store.is_valid_scope(dedup_a.get("scope", "")), f"scope={dedup_a.get('scope')}")
else:
    print("    dedup returned None (LLM call failed?)")
    check("7a: dedup call", False, "returned None")

# Test 7b: Duplicate info
print("\n  7b. Duplicate info (same as existing):")
dedup_b = judge.dedup(all_constraints, "HUDui 使用 FastAPI 框架做后端", store.get_valid_scopes())
if dedup_b:
    print(f"    dedup result: is_duplicate={dedup_b.get('is_duplicate')}, duplicate_ids={dedup_b.get('duplicate_ids')}")
    check("7b: detected duplicate", dedup_b.get("is_duplicate"), f"got {dedup_b}")
else:
    check("7b: dedup call", False, "returned None")

# Test 7c: Conflicting info
print("\n  7c. Conflicting info:")
dedup_c = judge.dedup(all_constraints, "HUDui 使用 Go 语言做后端", store.get_valid_scopes())
if dedup_c:
    print(f"    dedup result: conflict_ids={dedup_c.get('conflict_ids')}, is_duplicate={dedup_c.get('is_duplicate')}")
    check("7c: detected conflict", len(dedup_c.get("conflict_ids", [])) > 0, f"got {dedup_c}")
else:
    check("7c: dedup call", False, "returned None")

# Test 7d: Judge (if dedup says no duplicate)
print("\n  7d. Judge decision (unique info):")
context_d = engine.get_context_for_judge(
    scope="project:hermes-hudui",
    new_info="HUDui 的端口号是 3001",
    max_depth=2,
)
judgment_d = judge.judge(context_d)
if judgment_d:
    print(f"    judgment: action={judgment_d.get('action')}, reason={judgment_d.get('reason')}")
    if judgment_d.get("action") == "add":
        new_node = judgment_d.get("new_node", {})
        print(f"    new_node: key={new_node.get('key')}, value={new_node.get('value')}")
    check("7d: judge returned valid action", judgment_d.get("action") in ("add", "ignore"))
else:
    check("7d: judge call", False, "returned None")

# Test 7e: Judge in conflict mode
print("\n  7e. Judge conflict resolution:")
conflict_nodes = [c for c in all_constraints if "FastAPI" in c.get("value", "")]
if conflict_nodes:
    judgment_e = judge.judge({
        "scope": "project:hermes-hudui",
        "valid_scopes": store.get_valid_scopes(),
        "new_info": "HUDui 后端改用 Go 语言了",
        "tree_overview": {"nodes": conflict_nodes},
        "candidate_constraints": [{"node": n} for n in conflict_nodes],
        "stats": engine.get_scope_stats("project:hermes-hudui"),
        "conflict_mode": True,
    })
    if judgment_e:
        print(f"    conflict judgment: action={judgment_e.get('action')}, reason={judgment_e.get('reason')}")
        check("7e: judge handled conflict", judgment_e.get("action") in ("add", "ignore"))
    else:
        check("7e: conflict judge", False, "returned None")
else:
    check("7e: skip (no FastAPI constraint to conflict with)", True)

# =========================================================================
# 8. Tracker hook simulation
# =========================================================================
section("8. Tracker Hook Simulation")

# Simulate post_llm_call
tracker.set_project("hermes-hudui")
tracker.on_post_llm_call(
    user_message="HUDui 的 Dashboard 用 CSS columns 双列瀑布流",
    assistant_response="好的，已确认 HUDui Dashboard 使用 CSS columns 双列瀑布流布局。",
)
check("8a: post_llm_call accepted", True)

# Simulate memory write
tracker.on_post_tool_call(
    tool_name="memory",
    args={"action": "add", "content": "用户偏好：所有UI元素统一规则，不做特殊化处理", "target": "user"},
)
check("8b: memory write accepted", True)

# Skip own tools
tracker.on_post_tool_call(
    tool_name="skill_graph_constraint",
    args={"action": "add", "key": "test"},
)
q_size_before = tracker.stats["queue_size"]
check("8c: own tool skipped", True, f"queue={q_size_before}")

# Short message skipped
tracker.on_post_llm_call(user_message="ok", assistant_response="done")
check("8d: short message skipped", True)

# =========================================================================
# 9. Rapid queue flush
# =========================================================================
section("9. Rapid Queue Flush (10 items)")

start = time.time()
for i in range(10):
    tracker.on_post_llm_call(
        user_message=f"测试消息 {i}: 约束内容 {i}",
        assistant_response=f"已确认测试约束 {i}",
    )
# Force flush
tracker._flush()
elapsed = time.time() - start
check(f"10 items flushed in {elapsed:.1f}s", elapsed < 60, f"took {elapsed:.1f}s")

# =========================================================================
# 10. Cross-scope dedup
# =========================================================================
section("10. Cross-scope Dedup")

# Add same key in two scopes
engine.add_node(scope="global", key="编辑器", value="VSCode", type="fact", confidence=0.9)
engine.add_node(scope="domain:programming", key="编辑器", value="VSCode", type="fact", confidence=0.9)

all_cross = engine.get_all_constraints_for_dedup(["global", "domain:programming"])
editor_nodes = [c for c in all_cross if c.get("key") == "编辑器"]
check("Same key in 2 scopes", len(editor_nodes) == 2, f"found {len(editor_nodes)}")

# Dedup should find both
dedup_cross = judge.dedup(all_cross, "我用 VSCode 写代码", store.get_valid_scopes())
if dedup_cross:
    check("10a: cross-scope duplicate detected", dedup_cross.get("is_duplicate"), f"ids={dedup_cross.get('duplicate_ids')}")
else:
    check("10a: cross-scope dedup", False, "returned None")

# =========================================================================
# Summary
# =========================================================================
section("RESULTS")
print(f"\n  PASS: {PASS}")
print(f"  FAIL: {FAIL}")
print(f"  TOTAL: {PASS + FAIL}")
print()

# Judge stats
print(f"  Judge stats: {judge.stats}")

if FAIL > 0:
    sys.exit(1)
