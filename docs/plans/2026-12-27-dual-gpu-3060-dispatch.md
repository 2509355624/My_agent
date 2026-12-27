# 双机并行出图调度：5070 经 WebSocket 向 3060 派单

日期：2026-12-27

## 目标

- 5070（`my_agent_restructure`）作为唯一业务入口与 QQ 分发端；当 5070 本地显卡忙（如正在跑 Krea2 等重渠道或本地队列有积压）时，把白名单轻渠道（一期 `miao`、`anima_clear`，仅文生图）的新任务派给 3060（`My_agent`）跑。
- 3060 任务进入其 `app.qq_bot` 进程的同一个 `image_jobs` 内存队列，与 QQ 群友任务同队列串行执行，`target=None` 不自行发 QQ。
- 5070 与 3060 之间用 **WebSocket 长链接**通信：3060 主动推送排队位次、开跑状态、节点状态（`node_status`）与 PNG 二进制结果；禁止 HTTP 定时轮询状态。
- 5070 明确标记任务的执行去向（`remote_node="3060"`、状态视图新增 `gpu3060` 键），并在一期已确认的规则下把超时/故障/断连未恢复的任务交回 5070 本地 `_COMFY` 队列重跑一次（纯本机显卡，不用任何付费云端兜底）。

## 非目标

- 一期不做图生图（i2i）下放、不改云端付费模型兜底逻辑、不合并两台项目的代码库。
- 不重启两台机器任何常驻进程（重启由站主手动做）；不修改 5070 本地 `comfy_gate` 锁机制本身。

## 现状与影响面（文件/模块/接口）

- 5070：
  - `app/core/config/image.py`：新增 `REMOTE_3060_*` 配置项（默认 `REMOTE_3060_ENABLED=False`，未配置时行为与现状完全一致）。
  - `app/features/image/jobs.py`（God 文件）：本次修改时**至少抽出一个职责块**（把出图后的投递/审核拦截处理段从 `process()` 抽到 `job_deliver.py`），使 `jobs.py` 净行数下降；只挂接第三条通道 `_GPU3060`、路由选择、本地回退移交 `handoff_to_local` 与 `snapshot()["gpu3060"]`。
  - 新增 `dispatch_3060.py`（纯函数路由决策）、`ws_client_3060.py`（WS 长连接客户端 + 断线重连 + `task_id` 同步）、`remote_3060.py`（远程执行、超时预算、落盘与本地回退编排）、`job_deliver.py`（抽取出的投递逻辑）。
  - `app/features/image/comfy_status.py` 加 `gpu3060_line()`，`app/features/chat/agent_prompt.py` 状态段并列挂载一行。
- 3060（`D:\AI\My_agent`）：
  - 新增 `app/lan_ws_server.py`：`websockets.sync.server` 监听 `5180`（环境变量 `LAN_WS_PORT` 可调），IP 白名单（`192.168.0.128` + `127.0.0.1`）+ Bearer token 鉴权；任务投给本进程 `image_jobs.enqueue(target=None, ...)`；收 `ack` 后删除 3060 本地对应输出 PNG，15 分钟 TTL 兜底清扫。
  - `app/image_jobs.py`：只加极小的外部观察回调钩子（`on_remote_event`，普通 QQ 任务无此属性，零行为变化）和一个队列移除函数。
  - `app/qq_bot.py`：启动流程挂载一行启动 WS 服务。

## 方案 A / B（推荐哪个，为什么）

- 方案 A（HTTP 轮询 ComfyUI 透传）：实现短，但 5070 需频繁轮询状态，且绕过小小怪队列，会撞跨进程 `/free` 清模型缓存与重启冲突——弃用。
- 方案 B（本方案，推荐）：3060 复用 QQ bot 进程内 `image_jobs` 串行队列，5070 用 WS 长链接收事件推送与二进制原图；职责清晰，天然无模型互清冲突，3060 只需保持极薄。

## 数据与兼容性（URL、返回结构、旧 import）

- WS 地址：`ws://192.168.0.127:5180/ws`（token 放 `.env` 的 `REMOTE_3060_TOKEN`，3060 侧放 `LAN_WS_TOKEN`，不入 git；`.env` 变更本地落盘）。
- WS 两端显式设置 `max_size=64MiB`（PNG 原图常超默认 1MiB）和 `proxy=None`（避免局域网流量被环境代理劫持）。
- 消息类型：`hello/hello_ok`、`submit`、`queued(ahead)`、`running(prompt_id)`、`result` 清单 + N 个 PNG 二进制帧、`ack`、`cancel`、`sync/sync_reply(unknown)`、`error`、`node_status(can_accept)`。
- `jobs.snapshot()` 保留旧键 `running/queued/depth`（其中 `depth` 加上 `_GPU3060`），新增 `gpu3060` 视图键；远程任务 `_j` 里暴露 `node="3060"` 且 `pid` 为空，防止状态页拿远程编号去 5070 本机 ComfyUI 误判「掉队」。

## 测试计划

- 5070 新增 `tests/test_dispatch_3060.py`（纯函数路由矩阵）、`tests/test_remote_3060_ws.py`（fake WS 连接 + `tmp_path` 落盘，不连真实网络/ComfyUI）：覆盖白名单/图生图排除/路由规则、WS 鉴权失败或断线回本地、结果二进制帧哈希校验与落盘、收满后写 `ack`、超时与取消向 3060 发 `cancel` 并回本地重跑一次且不重复退额度。
- 3060 新增 `tests/test_lan_ws_server.py`（fake 连接对象 + mock `image_jobs`）：鉴权、同队列 `target=None` 入队、`queued`/`running` 推送、`result`+二进制帧发送、收到 `ack` 后删除对应本地文件、过期 TTL 清理、取消队列中任务。
- 回归：`compileall`、相关定向 unittest、`test_repo_layout.py`、`test_core_config_image.py`、`test_image_jobs.py`（对比改前基线无新增红项）。
- 真机验证（不重启常驻进程）：在 3060 起一个独立测试进程跑 `lan_ws_server`（内部走真实 `image_jobs`→本机 ComfyUI 8188），5070 用独立测试进程调 `jobs.enqueue` 连续提交 2 个 `miao` 文生图（`target=None` 不发 QQ），断言第 1 张走 5070 本机、第 2 张走 3060 通道且两图在各自 ComfyUI 真实生成、第 2 张回传写入 5070 本地 output 且 3060 端原图被删除。

## 回滚方式

- 配置开关 `REMOTE_3060_ENABLED=0`（或移除 `.env` 中该项）即完全回到原单通道路由。
- 代码回滚：`git revert` 本次提交（两台仓库均已提前做基线提交推送：3060 `d02e102`、5070 `b2098cf`）。

## 需要用户确认的点

- 已确认：分流规则、走 3060 `app.qq_bot` 内存队列、WebSocket 长链接不轮询、超时/故障交回 5070 本地显卡重跑一次、完成后 3060 删除本地结果文件。
