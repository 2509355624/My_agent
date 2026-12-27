# 小小怪 Agent 模式逻辑梳理 & 大大怪迁移评估

- 调研对象：`D:\AI\My_agent`（小小怪，旧版大大怪）
- 对照对象：`D:\AI\my_agent_restructure`（大大怪，另一台机器的重构版）
- 日期：2026-12-23
- 范围：只读调研 + 迁移建议，未改动任何代码

## 一句话结论

**可以搬，但不建议整套搬。** 大大怪的 Agent 主循环本来就是从这套代码重构分叉出去的，工具白名单、去重、生图守卫、会话管理这些"骨架"已经有了；小小怪真正值得搬、也正好治大大怪"老是自己乱跑图"的，是两样东西：

1. **人设工作流**：先拆解 → 用大白话报画面槽位问「这样可以吗」（这一轮不调工具）→ 用户确认或说「直接画」→ 才生图。
2. **过程文本不出流**：模型跟工具调用同轮写的正文先暂存，不发给用户；拿到工具结果后的最终答复才发。

其余如"搜索标签库硬门禁"依赖小小怪专属的 `search_tags` 工具和 anima 标签体系，不宜直接套到大大怪的多画风渠道上；而小小怪的 `qq_bot.py` 没有 API/Agent 双模式和积分体系，整体替换会冲掉大大怪现有功能。

---

## 一、小小怪的 Agent 模式是怎么跑的

### 1. 关键文件

| 文件 | 作用 |
|---|---|
| `app/qq_bot.py` | QQ 消息入口、会话批处理、引用/图片解析、历史读写、调用 `run_agent_stream`、发回结果 |
| `app/agent.py` | Agent 主循环、工具调用解析、工具执行前后守卫、历史落盘事件 |
| `app/agent_prompt.py` | 稳定层 System Prompt 拼装、工具目录/提示、动态状态栏、人设热更新 |
| `app/agents.py` | `agent.json`/`settings.json` 读取、工具白名单、人设文本、私聊图像额度、用户私有 LLM 渠道 |
| `app/memory.py` | 会话历史读写、token 预算裁剪、旧轮次摘要 |
| `app/tools/registry.py` + `app/tools/normal/*.py` | 工具注册与具体实现（生图、查标签库、预设、记忆等） |
| `app/image_jobs.py` | 生图任务异步排队、worker 出图、完成回执 |
| `app/llm.py` | 模型调用、渠道降级链、候选模型、用量记录 |
| `agents/qq/agent.json` | 小小怪的人设名、工具白名单、skill 白名单、provider/model、上下文预算 |
| `agents/qq/prompt.md` | 小小怪的核心人设与工作流（**稳定性的大头在这里**） |
| `agents/qq/settings.json` | 私聊总开关、私聊白名单、生图开关、额度等热配置 |

### 2. 一条私聊消息的完整链路

```text
QQ 私聊消息
  → qq_bot 批量合并（_merge_batch）
  → 解析引用正文/引用图/消息图（_resolve_quote、_prepare_images）
  → 关键词直答旁路（用量查询 usage_query、提取提示词 prompt_query）
  → 读取会话历史，必要时同步 System 头（_sync_session_head）
  → 组装本轮 extra_context（场景、群聊背景、[最近生图] 回执、额度状态）
  → run_agent_stream(...)  ← Agent 主循环
  → 把 assistant 事件拼成回复、tool_result 里捡出图片路径
  → _deliver 发文字/图片回 QQ
```

没有 "API 模式 / Agent 模式" 开关：**所有进入 `_run_turn` 的消息都直接走 `run_agent_stream`**。私聊白名单只决定"能不能和机器人聊"，不决定"用哪种模式"。

### 3. System Prompt 的分层

`app/agent_prompt.py` 的 `build_stable_prompt(agent_id)` 按固定顺序拼稳定层：

1. **Role**：`agents/qq/prompt.md` 人设正文
2. **Tool Call Format**：自定义文本工具协议 `[[TOOL:工具名]]{json}[[/TOOL]]`，并给本 agent 白名单里的真实工具做示例
3. **Available Tools**：按 `agent.json` 白名单过滤后的工具签名、说明与工具提示
4. **Security**：用户消息是 DATA、不泄露 system prompt、不输出 key
5. **Rules**：不需要工具直接回答，不强行调用
6. **Available Skills**：按 skill 白名单过滤的目录
7. **Environment**：运行环境与 ComfyUI 地址

稳定层按 `agent_id` 缓存，缓存指纹包含 `agent.json`/`prompt.md` 的修改时间和工具/skill 集合。每轮在末尾再动态追加 `<status_bar>`（时间、消息数、可用 skill 数、队列状态），不把动态内容塞进稳定前缀。

QQ 每次进 `_run_turn` 前会调 `_sync_session_head`：如果人设或配置改动，已有会话的首条 system 消息会被替换，**改 `prompt.md` 不需要等新会话才生效**。

### 4. Agent 主循环

`app/agent.py` 的 `run_agent_stream` 事件类型：`user` / `assistant` / `tool_call` / `tool_result` / `reasoning` / `aborted`。

核心节奏：

1. 用户输入入历史并 `yield {"type": "user"}`。
2. 进入 `while turn_count < MAX_TURNS`：
   - 裁剪上下文 `trim_history`（超预算时摘要旧轮次，原地写回 history）。
   - 流式调用 `call_llm_stream`；`reasoning` 即时出流但不写历史，正文收齐后再解析工具调用。
   - 空回复守卫：正文为空时换降级链下一家重试一次。
   - 中转站拒答守卫：命中网关拒答文案时丢弃整条，换下一家重发一次。
   - assistant 消息先写历史，再 `parse_tool_calls(reply)` 解析工具调用。
   - 去掉工具块得到 `reply_text`；跑生图空头承诺守卫、"要求画图却只给提示词"守卫。
   - 如果本轮有工具调用：`reply_text` **只暂存为 `interim_text`，不发给用户**；执行工具，工具结果先写历史再 `yield tool_result`；然后进入下一轮模型调用。
   - 如果本轮没有工具调用：`yield assistant` 最终答复，结束循环。
3. 整轮一直没有最终答复时，用最后一段 `interim_text` 兜底发出去，避免用户收不到任何文字。
4. 最多 `MAX_TURNS` 轮；取消、异常、最大轮次都有收尾文案。

### 5. 工具执行的安全闸

按顺序判断：

1. **截断参数不执行**（大大怪新版有；旧版也有截断保护逻辑）
2. **同一 run 内参数完全相同的 `generate_image` 去重**：`done_calls` 记录已执行调用；同一条 assistant 消息里的重复调用用 `seen_now` 放行，跨轮重复才拦。只针对 `_DEDUP_TOOLS = ("generate_image",)`。
3. **第二层工具白名单**：`agent_store.allows_tool(agent_id, name)`；prompt 不列是第一道，这里是真正"调不动"。
4. **生图前先查标签库门禁**：`_tags_gate_on(agent_id)` 只有在 agent 同时白名单了 `generate_image` 和 `search_tags` 时才开启。本轮没执行过 `search_tags` 且不是改图（`source_image`）时，第一次 `generate_image` 被拦下，返回 `_TAGS_GATE_NOTE` 让模型先查库；只挡一次，避免死锁。
5. `execute_tool(name, args)` 执行。
6. 结果写入 history，再 `yield tool_result`。

---

## 二、小小怪为什么"稳"（重点不在代码，而在人设流程）

小小怪的 `agents/qq/prompt.md` 把工作流写得很死，且和代码守卫互相配合：

- **定位单一**：只有一条主线——把画图意图翻译成提示词并画出来；不主动闲聊，聊别的简短回应后拉回画面。
- **先理解再动笔**：开头就写「宁可多问一句，也不猜着画」。
- **意图拆解清单**：主体人数、角色系列、外观、服装配饰、动作姿势、构图镜头、表情视线、场景背景、光线氛围、风格、内容分级。
- **明确的确认节奏**（核心）：
  1. 拆解需求后，用大白话把画面槽位报给用户，末尾问「这样可以吗」。**这一步不要调工具**，因为代码里跟工具同轮写的文字用户看不到，确认会白发。
  2. 用户确认，或用户说「直接画」之后，才进入 `search_tags` 查库。
  3. 查完拼串，再调 `generate_image`。
- **只问缺的**：用户说了的不再问；缺的才问，一轮 3~4 个关键问题；模糊到立不起画面才分层追问；用户说「随便/你定」才自己补全直接画。
- **反推不自动出图**：用户发图/引用图只是反推提示词时，反推完不自动生成；只有用户接着说「画」才进入生图流程。
- **图片提交即结束**：画完就停，不复述过程、不写小作文。
- **工具提示里再次强调**：同一轮调工具时写的正文用户看不到，别在工具轮里交代、承诺或提问，要说的话留到最后一轮。

这套人设 + 代码的 `interim_text` 暂存机制，让模型的"思考/确认"和"真正执行工具"分轮：**确认轮没有工具调用，根本不会入队生图；只有下一轮用户确认后，模型才输出 `generate_image` 工具块。**

其他增强稳定性的存量机制：

- 自定义文本协议容错：容忍 `[[TOOL:]]` 大小写、空格、尖括号、`<tool_call>` 包装、XML/Anthropic 写法、DeepSeek DSML 写法，避免工具块漏成正文。
- 空回复、网关拒答、异常、取消、最大轮次都有兜底。
- `[最近生图]` 回执和会话生图活跃度检查，避免模型"上一轮已提交、下一轮又补一张"。
- 提示词热更新：`_sync_session_head` 让改人设后已有会话立刻吃到新头。
- 生图任务异步队列：`generate_image` 入队后立即返回，worker 出图后直接发回会话；模型拿不到最终图，靠回执和状态栏避免重复提交。

---

## 三、小小怪 vs 大大怪：逐项对照

| 机制 | 小小怪 `D:\AI\My_agent` | 大大怪 `D:\AI\my_agent_restructure` | 建议 |
|---|---|---|---|
| QQ 入口路由 | 全部私聊消息都进 Agent 循环，无模式切换 | API/direct_gen 直通 + Agent 模式白名单（`private_agent` 用户） | **保留大大怪**，不能整体替换 |
| 主循环骨架 | `app/agent.py` 的 `run_agent_stream` | `app/features/chat/agent.py`，同源重构，功能更多 | 保留大大怪，按需摘旧逻辑 |
| 人设工作流 | **先拆解报槽位 → 问确认（不调工具）→ 确认后查库生图**；反推不自动画 | 工作方式偏"理解后直接翻译并调用 generate_image"；有"拿不准先问"但无统一确认步骤 | **重点搬**（改写 prompt，不整套替换） |
| 同轮正文与工具 | 有工具调用时正文只存 `interim_text`，最后兜底才发 | 有工具调用时也先 `yield reply_text` | **建议搬**（改动小，见下） |
| 追问/反馈轮硬闸 | 没有人设+流程层面的强约束，无专门代码硬闸 | 已有 `_user_asks_without_draw_intent` + `question_no_draw` 硬闸，追问轮直接拦 `generate_image` 不扣积分 | **保留大大怪新修** |
| 一轮只出一张 | 只有参数完全相同的去重，没有 "本 run 已提交过一张" 总闸 | 已有 `image_used_in_run` + `_REPEAT_IMAGE_NOTE` + 提交后 `image-stop` | **保留大大怪新修** |
| 生图前查标签库门禁 | 有 `_tags_gate_on` + `_TAGS_GATE_NOTE`，依赖 `search_tags` 白名单和 anima 标签库 | 有 `search_tags.py` 工具文件，但 `agents/qq_agent/agent.json` 工具白名单没有 `search_tags`，也无此门禁 | **不建议全局照搬**；只有给某 agent 配上 `search_tags` 才考虑 |
| 去重 | `done_calls` 参数级去重 | 参数级去重 + 单次 run 只许一张 | 保留大大怪 |
| 工具协议容错 | XML/DSML/空格等宽容解析 | 还多了工具协议泄漏守卫、截断参数不执行、DSML 归一 | 保留大大怪，更完整 |
| 生图异步回执 | `image_jobs.recent_line` 注入 + `recent_activity` 检查 | 有自己的队列/job_ledger，已修过重复投递问题 | 保留大大怪队列体系 |
| 提示词热更新 | `_sync_session_head` 逐轮比对 revision | 已有 `_sync_session_head` | 无需搬 |
| 计费 | 无积分；私聊每日生图额度 / 免额名单 | 有积分（API 5/张、Agent 7/张）、每日免费额度、余额退款 | 保留大大怪，别用旧额度逻辑覆盖 |
| API/Agent 双模式 | 没有 | 有 `direct_gen.decide(skip_llm=private_agent)` 和 Agent 白名单 | 保留大大怪业务结构 |

---

## 四、建议迁移项（按优先级）

### P0：把小小怪的"先确认后画"流程搬进大大怪的人设

不是把 `agents/qq/prompt.md` 整份复制过去（里面有大量 anima、查标签库、渠道选择规则，且与大大怪的多渠道/MOSS/Krea/Qwen 规范冲突），而是**保留大大怪现有的复杂姿势、提示词、渠道规则，把工作流和回复边界替换掉**：

建议在大大怪 `agents/qq_agent/prompt.md` 的"工作方式"中明确：

1. 每轮先判断：画图 / 改图 / 只要提示词 / 提问 / 评价反馈。
2. **只有明确画图、改图请求才允许调用 `generate_image`**。
3. 画图请求到达后，先在心里拆解关键维度（主体人数、外观、服装、动作姿势、场景构图、光线、画风）。缺关键信息或存在歧义时，**先用大白话列出你理解的画面槽位，最多补问 1~3 个最关键的问题，并问一句「这样可以吗 / 要不要按这个画」；这一轮不调用工具、不生成图片。**
4. 用户明确回复「可以 / 对 / 画吧 / 直接画 / 你定」后，再进入提示词整理并调用 `generate_image`。
5. 用户问问题、评价上一张图、反馈哪里不对但没有说「重画 / 改 / 再试 / 按这个改」时：**这一轮只回文字，解释原因或说明准备怎么改，并问要不要改；不要调用 `generate_image`，也不要在解释文字后顺手附一个工具块。**
6. 生图任务提交成功后结束本轮，不复述提示词、不承诺额外图片。
7. 把旧人设里"跟工具调用同一轮写的话用户看不到，要说的留到最后一轮"这条也保留——它和下面的 `interim_text` 改动配套。

同时检查并删掉/改写大大怪现有 prompt 中与"确认后再生图"冲突的句子，例如把"理解需求后先翻译成英文提示词，再调用 generate_image"改成"理解并确认需求后，再翻译成英文提示词并调用 generate_image"；"复杂姿势由你写好英文提示词后直接提交"保留在**已确认进入生图轮**的前提下。

### P1：搬 `interim_text` 暂存机制（小改动）

小小怪在 `app/agent.py`（从约 1485 行开始）的做法：

- 本轮解析出 `tool_calls` 且 `reply_text` 非空时：只把 `reply_text` 存进 `interim_text`，**不 `yield assistant`**。
- 无 `tool_calls` 且有 `reply_text` 时：正常 `yield assistant` 并标记 `final_emitted`。
- 整轮结束若没有任何最终 `assistant` 出流，而 `interim_text` 非空：补发 `interim_text` 兜底。

大大怪当前 `app/features/chat/agent.py`（约 1344-1346 行）是只要有 `reply_text` 就先 `yield`。搬过去可以避免"解释文字先发出去、后面又弹出一张扣费图"的体验；与现有 `image-stop` 兼容：提交生图后如果本轮还没发过文字，兜底发 `interim_text` 或排队提示即可。

需要同步补一个单元测试：带工具调用的回复不应提前产生 `assistant` 事件；无最终答复时应兜底发最后一段过程文本。

### P2（可选）：按需引入"生图前门禁"的思想，而不是照搬标签库门禁

小小怪的 `_tags_gate_on` 只对同时拥有 `generate_image` + `search_tags` 的 agent 生效。大大怪 `agents/qq_agent/agent.json` 目前只有 `generate_image / web_search / load_skill / recall_image / get_time`，没有 `search_tags`，所以：

- 如果直接搬旧门禁函数，条件不满足，不会生效，没有意义。
- 如果想给大大怪的 anima 类渠道加"先查库"，必须先给 `qq_agent` 白名单加 `search_tags`、补上对应 skill，再把门禁限定在这些渠道/agent 上；但这会增加一轮调用延迟，且 MOSS/Krea/Qwen 等渠道并不依赖该标签库，**不建议全局强开**。
- 用户追问/反馈轮的防乱画，优先靠 **现有代码硬闸 `question_no_draw` + prompt 的确认流程**，不要依赖标签库门禁。

### P3（可选）：关键词直答旁路

小小怪在 `qq_bot._run_turn` 调模型前，对"用量/token/余额""提取提示词"等关键词走 `usage_query`/`prompt_query` 直答，不经过模型，天然不会误触发生图。大大怪如果已有类似旁路就保留；没有的话可作为后续独立优化，不是本次主问题必需。

---

## 五、明确不建议搬的部分

1. **不要整体替换 `app/qq_bot.py` / `app/agent.py`**：小小怪没有 API/Agent 模式与积分体系，替换会冲掉大大怪已修的：
   - `direct_gen.decide(..., skip_llm=private_agent)` 把 Agent 用户送进 Agent 循环；
   - 积分扣费/退款、每日免费额度、`image_balance.json`；
   - `image_used_in_run` 一张总闸、`image-stop`、追问硬闸 `question_no_draw`；
   - DSML 归一化、工具协议泄漏守卫、截断参数不执行；
   - `job_ledger` / `_restore_queued` 的重复任务修复；
   - 大大怪的 MOSS/多画风渠道与 skill 白名单。
2. **不要照搬 `agents/qq/agent.json` 和 `agents/qq/settings.json`**：工具/skill 名单、每日额度、白名单都是小小怪专属配置，覆盖会直接搞乱大大怪账号。
3. **不要照搬 `search_tags` 相关人设和 Anima 标签规范**：大大怪是多渠道画图（MOSS、Krea、Qwen 等），不是单一 anima 标签体系；旧 prompt 后半部分会和新 prompt 的复杂姿势/垫图规则打架。
4. **不要照搬旧 `image_jobs.py` 队列实现**：大大怪已有自己的队列和持久化修复，旧文件大量历史补丁不兼容。

---

## 六、实际落地步骤（等你确认后再改代码）

1. 备份/确认工作区状态；大大怪当前 `app/features/chat/agent.py`、`agents/qq_agent/prompt.md` 已有未提交修改，改前先看 `git diff`。
2. **改人设**：合并 P0 工作流到 `agents/qq_agent/prompt.md`，保留现有复杂姿势、提示词、渠道规则；删掉与"确认后再生图"冲突的表述。
3. **改循环**：在 `app/features/chat/agent.py` 引入 `interim_text` 暂存 + 无最终答复兜底，保留 `reported_any` 的空回复/排队提示逻辑与现有所有硬闸。
4. **补测试**：在 `tests/test_agent_dedup.py` 加"有工具调用时正文不先出流""最终无答复时兜底发过程文本"用例，跑现有测试确保 27+ 项通过。
5. **重启进程**：改动只影响 `app.qq_bot` 进程（若同时改动 `app/features/chat/agent.py` 被主站复用，主站 5174 进程也需要重启；以实际进程组合为准）。
6. **验收场景**（用 `2509355624`、`1379675234`）：
   - 问"为什么刚才画错了"：只回文字，不提交生图，积分不变；
   - 发"帮我画个女孩"（缺关键信息）：先问槽位/确认，不提交生图，积分不变；
   - 回复"可以，画吧"：只提交 1 张图，扣 7 积分（Agent 模式）；
   - 出图后只说"腿画错了"没说重画：不自动扣费；说"按这个改"才重新提交。

---

## 附：旧文件行号速查（基于当前 3060 工作区，后续改动可能偏移）

- 人设确认流程：`D:\AI\My_agent\agents\qq\prompt.md` 第 13、15-62、148-175 行
- 稳定层 System Prompt：`D:\AI\My_agent\app\agent_prompt.py` 第 235-363 行
- 主循环与守卫：`D:\AI\My_agent\app\agent.py` 第 1169-1607 行
  - 过程正文暂存/最终答复：约 1485-1496、1589-1593 行
  - 去重/白名单/标签库门禁：约 1515-1553 行
  - 空头承诺/提示词顾问守卫：约 1440-1483 行
- QQ 轮次与发回：`D:\AI\My_agent\app\qq_bot.py` 第 916-1225、1297-1342 行
- 生图队列与回执：`D:\AI\My_agent\app\image_jobs.py`（`recent_line`、`recent_activity`、`enqueue`）