# DSH 接手清单（2026-11-08）

> 本文件是**工作区交接材料，未提交 git**（仓库 public，只写技术字段名与函数边界，不写具体情节）。
> 代码基线：`bf69754`，分支 `main`，已推送 `43026d7..bf69754`。
> v2 只做了**正向关系线**；成人向那一档完全没动，留给 DSH。

---

## 1. 记忆文档在哪（让 DSH 先读这些）

| 路径 | 内容 |
|---|---|
| `D:\AI\.workbuddy\memory\2026-11-08.md` | **当天流水，最重要**。v2 从起因、用户拍板、版本隔离、备份、红夏重判，到三轮面板修正全过程都在里面（第 200~310 行最密） |
| `D:\AI\.workbuddy\memory\MEMORY.md` | 项目长期记忆：服务拓扑、生图链路、角色卡、攻略模式、写作契约、提示词原则、测试基线 |
| `D:\AI\AGENTS.md` | 项目规则 + 行为纪律（AI 不重启常驻进程、不点 bat、Git 提交规范） |
| `C:\Users\gjl\.workbuddy\user-f1f61e7d-f64b-4816-9bf2-92ff869e728c-personal\MEMORY.md` | 用户级跨项目偏好：先对方案再动手、不替用户补全需求、倾向简单方案、commit message 不写个人数据、SSH 远端当次说推送才推 |
| `D:\AI\dsh\现状说明.md` | DSH 自己的交接（2026-11-02）。⚠️ **Git 段落已过时**：写的是 `main-v2` / `80f4265`，实际是 `main` / `bf69754` |
| `D:\AI\agent_my_test\docs\handoff_20261108.md` | 上一轮出图 / 重渠道切换重启 / POV 画面契约的交接 |

历史流水在 `D:\AI\.workbuddy\memory\YYYY-MM-DD.md`，按日期倒序查即可。

---

## 2. 前面 v2 的设计思路（做成人向时照这套来）

**起因（是 bug，不是新玩法）**：v1 的 `beat` 判据是心理社交距离，却被拿去升「身体进度」；七级许可清单随好感自增；`level>=4` 又把感情面板切成硬名；`value>=50` 自动触发「在一起」，根本不需要表白。红夏线剧情实际只到「练习室意外接住 + 拨头发 + 喂食」，系统却记成 `level=4`、感情「随便凿」。

1. **版本隔离是第一条铁律**：`schema=2`，`affection.is_v2(key)` 分流。老档无 `schema` 一律走 v1，**不迁移、不补字段、不读别人的聊天原文**；`_migrate()` 对 v2 early return；`V2_AUTO_NEW` 只认「从没聊过的真新线」。改存档前整份备份，改完只读对比验证除目标线外零变化。
2. **身体接触是「已发生的事实」，不是分数、不是许可清单**：`contacts[]` 每条带 `day / place / cause / who / degree / excerpt / first`，第一次单独进 `firsts` 并写进注入。六档 `还没碰过 → 有过意外接触 → 牵过手 → 抱过 → 亲过 → 做过`。拨头发、递东西、喂食、并肩走、擦到胳膊、整理衣领**不算接触**，只加好感 / 表白值。
3. **感情是接受程度，不带身体行为**：固定软名，两段式 `正常关系 → 有点在意 → 动了心 → 心里有你 → 认准你了 → 在一起了 → 恋人`。`min>=50` 的档必须由 `together=True` 解锁，没表白时 `value=99` 也卡在「认准你了」。
4. **表白值独立**：`confess 0~50` 是「她心里那句话攒到哪一步」，不是好感、不是分数解锁。男生主动表白由编剧 AI 判 `proposal / accept`；`confess=50` + 感情线到 `sure` + 未在一起，触发一次 `auto_confess`，第一段正常回复后**追加第二段**主动告白；拒绝告白推高 `yandere`。
5. **病娇是单向棘轮**：`yandere` **只涨不掉**（2026-11-09 用户拍板，单轮增量先钳到 0 以上再累加，见 `_v2_settle`）——她记下了，好感能回、病娇不能。六档 `没有 0 → 有点不安 20 → 放不下 45 → 锁人 75 → 关起来 90 → 融为一体 100`，每档 `desc` 写清「这一档她会说什么、会做什么」。整段演法规则在 `yandere.act`，病娇 >0 时由 `_v2_yandere_block` 递给第二段演员；事件标记只有 45 那一档真会出（`yandere_event_done` 是一次性开关）。剧情的判断权仍归模型，代码不替它编剧情。
6. **代码只检测事实，判断权交给模型**：不用盖不全的词表做准入闸门；只有「它没交作业」（返回空 / JSON 解析失败）才按 0 分走，不猜、不硬兜底。
7. **给演员的是中文自然语言，不是英文字段名**：「她心里那句话」「这不是分数解锁」「拨头发不算接触」「这一轮是第一次…」。正向写、不堆禁令。
8. **配置驱动**：档位表放 `config/affection_v2.json`，代码和前端不硬编码门槛；`_v2_panel()` 只给只读字段，前端不重算；上限缺失时降级只留数字、不画假刻度。
9. **前端只展示、不重算**：默认平铺展开；状态表**只有一个当前标记**，负向档是「变坏的方向」不进表，绝不能整排打勾误导玩家以为事故都发生过。
10. **两段式链路**：第一段编剧 / 打分 AI，第二段演员 / 写作 AI，需要时追加第三段；`app/persona.py run_turn()` 里 `v2 = raid and affection.is_v2(key)` 分流。
11. **测试锁**：`tests/test_affection_v2.py` 35 项独立回归；v1 契约测试在 `setUp` 显式把 `V2_AUTO_NEW` patch 成 `False`，否则临时空线会被判成新档、175 项集体串台。
12. **成人向整段跳过**：`intimate_guide` / `body_state_block` / `pregnancy_block` / climax / finish / `dynamic_block` / `tail_line` 的 v1 部分在 v2 不走；v2 结果里 `arousal / excite / corrupt / submit / orgasms` 恒 0；**v1 代码主体一个字没动**。
13. **纪律**：改 `app/*.py` 后只做 `py_compile` + 单测 + 只读验证，**AI 不重启任何常驻进程、不点任何 .bat**，重启交用户手动；commit message 只写代码为什么改、怎么改，不写个人数据怎么重排。

---

## 3. 没做的第二档：成人向清单（只列，未动手）

### A. v2 里恒 0 / 空的数值轴
- `arousal`（冲动）、`excite`（高潮值，旧字段名兼容）、`corrupt`（堕落）、`submit`（屈服）、`orgasms`（次数）、`dev`（开发度）、`scene`、`milestone`、`ending`
- 对应 `config/affection_tiers.json`：`arousal_levels`、`orgasm_levels`、`corruption_levels`、`submission_levels`、`intimacy.levels`（v1 七级许可清单）、`dynamic_rules`、`arousal_hints`、`orgasm_hints`、`corrupt_hints`、`forced`、`dev`、`milestones`、`endings`

### B. `app/persona.py` 里被 `not v2` 跳过的整段
- `_INTIMATE_GUIDE`（约 2600 字遗留区，仍有 31 处禁令，动它要单独确认）
- `intimate_guide()`、`body_state_block()`、`finish_block()`
- `_climax_info()`、`_set_pending_finish()` / `pending_finish()` / `set_finish()` / `take_finish()`、`_norm_finish()`
- `pregnancy_block()`、`_preg_record()`、`_preg_advance()`（配合 `app/pregnancy.py`）
- `affection.is_forced()` 压迫模式、`affection.dynamic_block()`（v2 返回空串）、`injection_block()` / `tail_line()` 的 v1 分支
- `_SCORE_PROMPT` / `_judge_intent_scored()` 里的 `beat`、`intensity`、`finish` 与成人增量判据
- `_CONTRACT` 与 `_CONTRACT_NO_INTIMATE` 两套契约

### C. `app/affection.py` 里 v1 的成人结算器
- `settle()` 的 v1 分支（`beat + gate` 自增 `level`）、`_tier_view()`、`milestone_for()`、`intimacy_gauge()`、`arousal_level*` / `orgasm_level*` / `submit_level*` / `corrupt` 系列、`dynamic_block()`、`wipe_numbers()`
- `config/affection_tiers.json` 全套老档位表（一个字不动）

### D. 前端 `web/persona.html`
- v1 面板：身体进度七级、冲动 / 高潮 / 堕落 / 屈服四条进度条、`intimacy` / `arousals` / `corrupts` 表、`devPct` / `devAllFull` / `needValue` / `needArousal`
- `climaxBadge` + `askFinish()` 弹窗（`finish_pick`）、「一次高潮只问一次」
- v2 分支目前把这些全隐藏；成人向若要做自己的面板，这块是空的

### E. 剧情与边界
- 负分线剧情、`endings`（毕业 / 进局子）、压迫模式、强制侍寝、非自愿向内容 —— 用户明确「交给另一个 AI」，本助手未做
- 成人向与未成年人 / 合规边界的判定
- 女生主动表白「两段发送」在成人向的对应机制（目前只在正向线做了）
- 生图侧遗留问题（红夏图动作幅度、蛋糕奶茶没进画面、与状态值 / 人设冲突）用户也明确「这轮先不谈」，另开一轮

### F. 测试与存档
- `tests/test_affection.py` 175 项全是 v1 契约；成人向**没有** v2 对应的测试用例
- 老存档 251 条未迁移；红夏线是唯一 `schema=2`
- 备份：`state/persona_sessions.backup_v2_20261108.json`（整份）、`state/persona_v2_single_ijichi_nijika_20261108.json`（单线）

---

## 4. 让 DSH 自己会写记忆：插件清单

### 差距在哪
WorkBuddy 有**系统级强制的记忆闭环**：云 profile 自动注入 + 用户级 `MEMORY.md` + 工作区每日 append-only 日志 + 长期 `MEMORY.md` + `AGENTS.md` + 「完成实质工作后必须追加日志」的硬规则。
DSH 内置的只有静态 `AGENTS.md`（**agent 不能自己更新它**）、会话压缩、会话持久化 —— 会话一关，这一轮学到的项目决策、踩过的坑就没了。要补的闭环是：**回合结束自动蒸馏 → 下次会话自动注入 → agent 自己能写**。

### 主推（最贴合「读我这份记忆 + 自己会写」）
| 插件 | 为什么 | 安装 |
|---|---|---|
| **`dsh-memory-palace`**（`lovezi0/dsh-memory-palace`，v1.8.2，18★） | 用户级 `~/.deepseek-harness/MEMORY.md` + 工作区双层 Markdown；**每轮自动注入、回合结束自动写日志、按期蒸馏沉淀**；**可桥接已有 WorkBuddy / CodeBuddy 记忆目录**（正好读 `D:\AI\.workbuddy\memory\`）；内置 `memory_note` / `memory_note_user` / `memory_read` 三个工具自动去重；纯文件、无数据库 | `dsh plugin --profile web add dsh-memory-palace` |

⚠️ 目录里还有个**同名不同仓库**的 `@dafantong01/dsh-memory-palace`（0★，另一套「四板块热记忆」），别装错。该插件能力标记 `fs-write / fs-read / llm`，蒸馏会调模型（见下方并发提醒）。

### 备选
| 插件 | 特点 | 安装 |
|---|---|---|
| `dsh-auto-memory`（`AskTheWay/dsh-auto-memory`，v1.3.0，123★） | Claude Code 式自动记忆：类型化文件（user/feedback/project/reference）+ `MEMORY.md` 索引自动注入；**无 embedding、无外部服务、零 LLM 调用**，无记忆时零提示词占用；跨进程文件锁 | `dsh plugin --profile web add dsh-auto-memory` |
| `dsh-workspace-memories` v1.1.1 | 最简单、有侧边栏 UI：每工作区一份 Markdown，**默认存 DSH 数据目录、不进仓库**（避免误提交）；自动注入；agent 用 `save_workspace_memory` 主动写 | `npx -y @deepseek-ai/dsh plugin --profile web add dsh-workspace-memories@1.1.1` |
| `dsh-engramory`（199★） | 一条事实一个 md 文件，`MEMORY.md` 索引硬上限 200 行 / 25KB；**插件不会自行写入**，要 agent 调工具，适合怕记忆膨胀 | `dsh plugin --profile web add dsh-engramory` |

⚠️ `@a9i5k4/dsh-auto-memory`（186★）是**另一个同名插件**（带 shell / subagent 能力、Astra 式上下文管理），别混。

### 重型备选（热度高，但多半要向量库 / 嵌入服务 / 额外模型调用，本机不一定划算）
- `hindsight#coding-agents`（58.8k★）`dsh plugin --profile web add @vectorize-io/hindsight-coding-agents`
- `MemOS#memos-local-plugin`（12.2k★）`... add github:MemTensor/MemOS#path:/apps/memos-local-plugin`
- `ReMe#dsh`（3.7k★）`... add @agentscope-ai/reme-dsh-plugin`
- `memsearch#MemSearch`（2.8k★）`... add @zilliz/memsearch-dsh`
- 插件目录索引：`https://cdn.jsdelivr.net/npm/dsh-plugin-catalog/index.json`（DSH → Plugins → Discover → Index sources），本地缓存 `D:\AI\_tmp_dshcat\package\plugins.json`（8879 条，其中 `memory` 分类 397 条）

### 零插件兜底（不装任何东西，立刻能改善）
在项目根 `D:\AI\agent_my_test\AGENTS.md`（**目前不存在**）写一条硬规则：

```
每完成一件实质工作，把结论追加到 docs/工作日志/YYYY-MM-DD.md（append-only，不覆盖），
并更新 docs/MEMORY.md 的长期条目。不要等用户提醒，不要写流水账。
```

DSH 内置会把 `AGENTS.md` 注入每个会话，但**它不会自己更新** —— 所以规则必须写成「让 agent 自己去写文件」，不是「让它记住」。这条 + 上面任一插件组合最接近 WorkBuddy 的观感。

### 本机注意事项（实测）
- profile 用 `web`（DSH 3080 网页端）；`DSH_HOME=D:\AI\dsh\.dsh`，**不是** `~/.dsh` → 默认写 `~/.dsh/...` 的插件要检查落盘位置
- 凭据 `.dsh/.credentials.yaml` 每请求现读，改 key 不用重启；改 `cordis.patch.yml` 走 HMR；**装插件一般要重启 DSH**（重启由用户手动）
- 中转 `hfapi` **并发上限 2**：带 `llm` 能力的记忆插件每轮蒸馏会多一次模型调用，可能撞 429 / 抢主任务并发 → 优先选零 LLM 或能关自动蒸馏的
- 本机只有 WorkBuddy 自带 Node `22.22.2-6`；部分插件要求 `^22.19 || >=24`，这个版本满足
- `启动DSH.bat` 不杀旧进程，重复双击 `EADDRINUSE`；打开必须用启动时打印的 `?token=...` URL
- `现状说明.md` 的 Git 段落过时，别拿它当基线；当前分支 `main`、最新 `bf69754`
