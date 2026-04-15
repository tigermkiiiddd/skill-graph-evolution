# Skill Graph Evolution Engine — 设计文档

## 1. 核心概念

### 1.1 Skill Graph（技能图谱）

有向加权图，节点 = skill，边 = 调用/组合关系。

```
fiction-ideation → fiction-worldbuilding → fiction-characters → fiction-plot-structure → fiction-prose-style → fiction-revision
                          ↓                       ↑
                    worldbuilding ← characters（双向依赖）
```

**节点（Node）属性**：
- `skill_name`：唯一标识
- `category`：分类（creative、devops、research...）
- `source`：来源（builtin、plugin、auto-generated）
- `created_at`：创建时间
- `last_used_at`：最后使用时间
- `call_count`：总调用次数
- `success_count`：成功次数
- `avg_duration_ms`：平均耗时

**边（Edge）属性**：
- `from_skill → to_skill`
- `weight`：综合评分（0-1），越高越推荐
- `transition_count`：A 之后调 B 的次数
- `success_rate`：A→B 组合的成功率
- `avg_gap_ms`：A 结束到 B 开始的平均间隔
- `constraint_weights`：条件权重（不同约束空间下的不同权重）

### 1.2 约束树（Constraint Tree）

嵌套的约束容器，层级继承 + 下层覆盖：

```
user（全局偏好）
  └── project（项目级约束）
        ├── 模块/世界观（功能域约束）
        │     └── 角色/功能点（最细粒度约束）
        └── 模块2
              └── ...
```

**约束条目**：
- `key`：约束名（如 "genre"、"protagonist_personality"）
- `value`：约束值（如 "hard-sci-fi"、"taciturn"）
- `source`：来源（user_explicit、inferred、auto_extracted）
- `confidence`：置信度（0-1）
- `created_at`：何时产生的
- `updated_at`：最近修正时间

**约束产生方式**：
1. 用户显式声明 → confidence = 1.0
2. agent 从交互中推断 → confidence = 0.5-0.8
3. 从 skill 输出中自动提取 → confidence = 0.3-0.5
4. 从记忆 partition 中加载 → 继承原 confidence

### 1.3 执行轨迹（Trajectory）

每次 skill 调用链的完整记录：

```
trajectory_id: t_20260414_001
project: my-novel
session: s_abc123
constraints_snapshot: {...}  // 执行时的约束快照
path: [fiction-ideation, fiction-worldbuilding, fiction-characters]
result: partial_success
feedback_signals: [...]  // 成功/失败信号
duration_ms: 45000
```

轨迹是进化引擎的训练数据——关联当时的约束 + 走的路径 + 结果。

---

## 2. 数据存储

### 2.1 方案：state.db 新表（项目级隔离）

所有 graph 数据存在 state.db 中，以 project_name 为隔离键。用户级约束存在 memory partition 中。

**新增表**：

```sql
-- Skill 节点
CREATE TABLE sg_skills (
    project_name TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    category TEXT,
    source TEXT DEFAULT 'builtin',
    call_count INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    avg_duration_ms REAL DEFAULT 0,
    last_used_at REAL,
    metadata TEXT,  -- JSON
    PRIMARY KEY (project_name, skill_name)
);

-- Skill 边（A → B 转移关系）
CREATE TABLE sg_edges (
    project_name TEXT NOT NULL,
    from_skill TEXT NOT NULL,
    to_skill TEXT NOT NULL,
    weight REAL DEFAULT 0.5,
    transition_count INTEGER DEFAULT 0,
    success_rate REAL DEFAULT 0.5,
    avg_gap_ms REAL DEFAULT 0,
    constraint_weights TEXT DEFAULT '{}',  -- JSON: {"genre:scifi": 0.9, ...}
    PRIMARY KEY (project_name, from_skill, to_skill)
);

-- 约束条目
CREATE TABLE sg_constraints (
    project_name TEXT NOT NULL,
    path TEXT NOT NULL,       -- 层级路径: "project" / "project/world" / "project/world/character/hero"
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT DEFAULT 'inferred',
    confidence REAL DEFAULT 0.5,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_name, path, key)
);

-- 执行轨迹
CREATE TABLE sg_trajectories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_name TEXT NOT NULL,
    session_id TEXT,
    constraints_snapshot TEXT,  -- JSON
    path TEXT NOT NULL,         -- JSON array of skill names
    result TEXT DEFAULT 'unknown',  -- success / partial_success / failure
    feedback_signals TEXT,      -- JSON
    duration_ms REAL,
    created_at REAL NOT NULL
);

CREATE INDEX idx_sg_skills_project ON sg_skills(project_name);
CREATE INDEX idx_sg_edges_project ON sg_edges(project_name);
CREATE INDEX idx_sg_edges_from ON sg_edges(project_name, from_skill);
CREATE INDEX idx_sg_constraints_project ON sg_constraints(project_name);
CREATE INDEX idx_sg_trajectories_project ON sg_trajectories(project_name);
```

### 2.2 与 memory partition 的联动

约束同时写入 memory partition，双向同步：
- 新约束 → 写入 `sg_constraints` 表 + 对应 memory partition
- skill graph 推荐路径时 → 从 memory 提取相关约束作为上下文
- 约束更新 → 两处同步更新

---

## 3. 核心引擎

### 3.1 追踪器（Tracker）

通过 plugin hook `post_tool_call` 被动记录每次 skill 调用。

```
每次 skill 调用：
1. 记录 skill_name、args、耗时、结果
2. 更新 sg_skills 的 call_count、success_count、avg_duration_ms
3. 如果前一个也是 skill → 更新 sg_edges 的 transition_count
4. 记录到当前轨迹
```

不需要主动调用，对 agent 完全透明。

### 3.2 路径推荐器（Recommender）

输入：用户意图 + 当前约束上下文
输出：推荐的 skill 路径 + 每条路径的评分 + 理由

算法（不是最短路径，而是最优路径）：
1. 从意图匹配候选起始 skill（通过 skill name/description/category）
2. 从起始节点 BFS/DFS 搜索可达路径（深度限制 6）
3. 每条路径的评分 = 边权重 × 约束匹配度 × 历史成功率
4. 约束匹配度：路径上的 skill 与当前约束树的匹配程度
5. 返回 top-3 路径

**关键**：边权重不是固定的，而是 `base_weight × constraint_modifier`。
同一条边在不同约束空间下权重不同。

### 3.3 约束引擎（Constraint Engine）

管理约束树的生命周期：

1. **约束收集**：
   - 用户显式 → 直接写入
   - skill 输出解析 → 提取关键信息作为约束（LLM 辅助）
   - 交互推断 → 从对话中推断用户偏好

2. **约束传播**：
   - 上层约束自动继承到下层
   - 下层有同名约束则覆盖
   - 查询时 merge 整条路径上的所有约束

3. **约束老化**：
   - 长期未使用且 confidence < 0.7 → 逐渐衰减
   - 每次被验证（用户确认/推断吻合）→ confidence 提升

### 3.4 进化引擎（Evolution Engine）

定期或触发的元认知循环：

1. **结构洞检测**：
   - 两个 skill 经常在同一路径中出现但没直接边
   - 或用户手动把两个 skill 的输出/输入连起来
   - → 建议生成新的 composite skill

2. **死节点清理**：
   - call_count = 0 且存在超过 N 天
   - → 标记为 inactive，从推荐路径中移除

3. **瓶颈检测**：
   - 某条边 success_rate 低但 transition_count 高
   - → 建议优化中间 skill 或插入新的辅助 skill

4. **模式提取**：
   - 分析 sg_trajectories 中高评分轨迹的共性
   - 自动识别常见的 skill 组合模式
   - 将高频成功路径固化为 composite skill

---

## 4. 对外接口（注册为 hermes tools）

### 4.1 skill_graph_recommend

```json
{
  "name": "skill_graph_recommend",
  "description": "基于当前约束和目标，推荐最优的 skill 执行路径",
  "parameters": {
    "goal": "用户意图描述",
    "project": "项目名（可选，默认当前项目）",
    "max_paths": 3,
    "context": "额外上下文（可选）"
  }
}
```

返回：
```json
{
  "paths": [
    {
      "skills": ["fiction-ideation", "fiction-worldbuilding", "fiction-characters"],
      "score": 0.87,
      "reason": "完整创作流，约束匹配：硬科幻(0.95) × 角色驱动(0.82)",
      "estimated_steps": 3
    }
  ],
  "active_constraints": {"genre": "hard-sci-fi", "style": "character-driven"}
}
```

### 4.2 skill_graph_constraint

```json
{
  "name": "skill_graph_constraint",
  "description": "管理约束树——添加/查询/更新约束",
  "parameters": {
    "action": "add | query | list | remove",
    "path": "约束层级路径（如 project/world/character/hero）",
    "key": "约束名",
    "value": "约束值（add时必填）",
    "project": "项目名（可选）"
  }
}
```

### 4.3 skill_graph_query

```json
{
  "name": "skill_graph_query",
  "description": "查询 skill graph 的结构和统计",
  "parameters": {
    "action": "stats | neighbors | path_exists | hot_skills | dead_skills",
    "skill_name": "skill 名称（可选）",
    "project": "项目名（可选）"
  }
}
```

### 4.4 skill_graph_evolve

```json
{
  "name": "skill_graph_evolve",
  "description": "触发进化引擎——分析 graph 并建议/执行进化操作",
  "parameters": {
    "action": "analyze | suggest | execute",
    "project": "项目名（可选）"
  }
}
```

---

## 5. 实现计划

### Phase 1：基础设施（核心可用）
- [ ] sg_skills, sg_edges, sg_constraints, sg_trajectories 四张表
- [ ] Tracker：post_tool_call hook 追踪
- [ ] 基础路径推荐（BFS + 边权重）
- [ ] skill_graph_recommend tool 注册

### Phase 2：约束系统
- [ ] 约束树 CRUD
- [ ] 约束传播和继承
- [ ] 与 memory partition 双向同步
- [ ] 约束辅助路径评分

### Phase 3：进化引擎
- [ ] 结构洞检测
- [ ] 死节点清理
- [ ] 瓶颈检测
- [ ] 模式提取 → composite skill 建议

### Phase 4：自动约束发现
- [ ] 从 skill 输出中提取约束（LLM 辅助）
- [ ] 从对话中推断用户偏好
- [ ] 约束置信度管理

---

## 6. 插件结构

```
~/code-projects/skill-graph-evolution/plugin/   → 安装到 ~/.hermes/plugins/skill-graph/
├── plugin.yaml              # 插件清单
├── __init__.py              # register(ctx) 入口，初始化所有层
├── store.py                 # SQLite 读写层（独立 constraints.db）
├── engine.py                # 约束树管理（折叠/展开/搜索/关联）
├── judge.py                 # 专项 LLM agent（判定：新增/更新/挑战/忽略）
├── tracker.py               # post_tool_call hook + 被动信息收集
└── tools.py                 # 注册到 hermes 的 2 个 tool
```

数据存在 `~/.hermes/plugins/skill-graph/constraints.db`（独立 DB，不侵入 state.db）。

### 6.1 数据流

```
被动追踪流（对主 agent 透明）:
  skill 输出 / 用户显式声明
    → tracker (post_tool_call hook)
    → 代码检索候选约束 (engine.find_related)
    → 构建折叠视图 (engine.get_context_for_judge)
    → 专项 judge agent (LLM 判定)
    → 代码执行判决 (add/update/challenge)

主动查询流:
  主 agent 调 skill_graph_constraint / skill_graph_query tool
    → 代码构建视图
    → 返回给主 agent 作为 tool result
```

### 6.2 约束节点属性

- `type`: fact | preference | rule | assumption
- `inference_hardness`: hard（用户显式）| inferred（agent 推断）| extracted（从输出提取）
- `challenge_count`: 被挑战次数
- `overturned`: 是否被推翻
- `confidence`: 置信度 0-1

验证逻辑：challenge_count >= 3 且未推翻 → verified（真约束）。被推翻 → overturned（假约束）。

### 6.3 Judge Agent

专项小 agent，只做一件事：看约束图，判断新信息怎么处理。

- 输入：折叠视图（可控制粒度）+ 新信息
- 输出：结构化 JSON（action: add/update/challenge/ignore）
- 使用 hermes auxiliary_client.call_llm，小模型即可
- 低 temperature (0.1)，严格 JSON 输出

### 6.4 折叠/展开

代码控制粒度，LLM 拿到的是结构化视图：
- depth=1: 只看顶层骨架
- 展开特定节点: 祖先链 + 子树 + 跨节点关联
- 按需递归，不一次加载全树

---

## 7. 设计原则

1. **被动优先**：追踪靠 hook，不靠 agent 主动调用
2. **约束驱动**：所有推荐都基于约束上下文，不是纯统计
3. **渐进式**：Phase 1 就能用，后续 phase 逐步增强
4. **项目隔离**：不同 project 独立的 graph 和约束
5. **与现有系统共生**：不重建 skill 系统，而是在现有 skill 上加元数据层
