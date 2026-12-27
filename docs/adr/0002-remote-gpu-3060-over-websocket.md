# 0002 远程算力副卡（3060）通过 WebSocket 长链接与本地非 GPU 锁通道接入

## 状态

已确认（2026-12-27）

## 背景

5070 单机串行出图时吞吐受限；同局域网有一台空闲时间较多的 RTX 3060 Laptop 6GB，其 `My_agent` 已具备 `miao`、`anima_clear` 等渠道的模型与节点，并有自己的 `image_jobs` 内存队列。HTTP 轮询会产生频繁状态请求且无法及时感知 3060 队列变化；直接让 5070 连 3060 ComfyUI `/prompt` 又会绕过小小怪队列并与 3060 QQ bot 撞换渠道 `/free` / 重启。

## 决策

1. 3060 只暴露一个受 IP 白名单 + Bearer Token 保护的 WebSocket 服务（在 `app.qq_bot` 进程内），接收 5070 已拼好的 `workflow` 字典，以 `target=None` 投进本进程 `image_jobs` 队列。
2. 5070 新增第三条通道 `_GPU3060`（`local=False`），不持 `comfy_gate` 本机显卡锁、不触发本机 ComfyUI 重启；通过 `websockets.sync` 长链接收发状态与 PNG 二进制帧，收到图片并落盘校验后才回 `ack`，3060 收到 `ack` 后删除本地原图。
3. 任务失败或超时只回退到 5070 本地 `_COMFY` 显卡重跑一次（`job.remote_retried` 防循环），禁止自动转任何云端付费模型。

## 后果

- 正面：双机并行、5070 QQ 入口零改动、3060 QQ bot 正常对外服务且与远程任务同队列公平排队；两端无需新增 Python 依赖（`websockets` 16 已预装）。
- 约束：远程任务不进 `comfy_gate` 跨进程票号与待跑计数；跨进程状态页通过 `snapshot()["gpu3060"]` 查看各自进程的 3060 通道视图。多进程同时各派单给 3060 时，3060 接口层按总承接上限限流，超限直接留 5070 本地。
