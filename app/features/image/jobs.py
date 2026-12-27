"""生图任务队列：全局单通道串行，一次只让 ComfyUI 跑一张。

## 它解决什么

原先 submit() 的前提是「调用方已经 _queue_prompt 提交给 ComfyUI 了，这里只
登记一下」。也就是说**排队发生在 ComfyUI 内部**，而 agent 侧既看不见也管不着：

- **显存**：当年 MAX_INFLIGHT 是「每个会话 2 张」，N 个会话并发就是 N×2 张灌进
  ComfyUI 队列。qwen_image_v1 单张峰值就要十几 GB（Q4_K 的 unet + 8B 文本
  编码器），塞进 12GB 显存全靠 offload 硬撑；连堆两张就会崩在
  ComfyUI-GGUF 的 Q4_K 反量化上，而且**会把整个 ComfyUI 一起带崩**。
  （⚠️ 这是**改造前**的病因记录，用来解释这个模块为什么存在。改成 agent 侧
  串行队列之后这条已经不复存在，MAX_INFLIGHT 也早不是显存闸了——见它的定义。）
- **超时**：任务已经在 ComfyUI 手里了，agent 侧只能「不等了」，没法把它摘
  出来——僵尸继续占着显存，后面的人一直等。
- **公平性**：ComfyUI 是先进先出，一个会话连点多张就能把所有人堵死。

## 做法

改成 agent 侧自己排：所有会话（QQ + 网页）都往**同一个 FIFO** 里放，由唯一
一个 worker 线程逐张喂给 ComfyUI。同一时刻 ComfyUI 里最多只有 1 个任务。

- 前一张跑完才提交下一张 → 显存不再叠加，从根上消除 OOM；
- 超时可以真取消：/interrupt + /queue delete + /free 三连，不留僵尸；
- 队列在 agent 侧，能数、能限长、能告诉对方「你排在第几」。

吞吐不会因此变差：ComfyUI 本来就是串行的（queue_running 恒为 1），这里只是
把排队位置从 ComfyUI 挪到我们这边——那边看不见，这边能。

## 关键取舍

- **超时从「真正开跑」算起**，不含排队时间。否则排在第 5 位的人还没轮到就被
  判超时了。代价是排队时间不可控，网页侧要一直等着（见 Job.wait）。
- **/free 在三种时候打**：① 异常路径（超时/失败）——超时往往伴随显存已经
  被啃满，先清干净再让下一张上，免得连锁崩；② **渠道切换**——正常跑完继续
  用同一个模型更快，但**换渠道时这个理由不成立**：旧渠道的模型下一张根本
  用不上，留着纯粹占地方；③ **显存低于水位**（2026-09-27 加，见
  _maybe_release_for_low_vram）——ComfyUI 从不把上一个任务清干净（日志
  `Unloaded partially: … remains loaded`，残留 1.6~2.1GB）。这条只是保险，
  管不了 qwen 的根因（权重 10.5GB vs 空闲可用 10.78GB），详见那个函数的注释。
- **换渠道先 /free**（2026-09-27 加）：12GB 显存 + 16GB 内存撑不住两个渠道的
  模型同时驻留（anima 单阶段约 5.4GB，qwen 约 11.1GB——光文本编码器就 6GB）。
  实测：anima 连跑两张都正常，紧接着同一个 ComfyUI 会话里跑 qwen，采样到一半
  就触发 nvlddmkm 153（TDR），ComfyUI 整个变成僵尸、8188 永久 500。
  同渠道连画不受影响，模型还是热的。
- **会话身份在入队那一刻快照**：qq_api 的上下文是线程本地的，worker 线程取
  不到，所以 target / target_id 必须随任务带过去（猜错就发错群）。
- **网页侧同步等，但等的时候不占 worker**：worker 只管跑图，网页请求线程自
  己在 Job.wait 上阻塞，两者分开。
- **重渠道那套已关闭**（2026-09-27 加、**2026-10-04 用户拍板关掉**）：原本
  qwen_image_v1 权重 5（任何普通渠道都能插到它前面）+ 跑完隔 90 秒才许再跑，
  防的是 qwen 连跑第二张 TDR。用户连着跑漫画加字时被这两条卡成「一张等
  2.5~3 分钟」，拍板「我现在没有任何的重渠道」。现在 `skills._SKILL_PRIORITY`
  已清空、`QWEN_COOLDOWN=0`：qwen 与普通渠道一样按**入队顺序**排，
  `MAX_HEAVY_IN_QUEUE`（第 4 张拒收）也随之失效。**代价是连跑风险自担**——
  崩了按 `config.py` 的 `QWEN_COOLDOWN` 注释改回三处即可。详见下面的
  「重渠道优先度」一节（保留了当初的设计理由与一个已知坑）。
- **「开跑前先要一个干净 ComfyUI」这套机制留着，但没有渠道在用了**
  （2026-09-27 加、2026-09-30 清空，见 _maybe_restart_for_clean_start）：本意是给
  「峰值显存逼近脏状态余量」的渠道预备一次重启。实践下来唯一挂进去的 anima_2
  是**误判**——09-30 实测两段采样在脏进程上连跑 8 次全成（见 CLEAN_START_SKILLS
  注释），那个门槛只在一天里白重启了 23 次 ComfyUI。机制本身留着（改 `{}` 即可
  重新启用），但没有渠道需要它。跟 _maybe_restart_for_ram 那条不冲突：那条是
  事后按**内存**水位补，这条是事前按**显存**水位拦。
- **内存水位过低就重启 ComfyUI**（2026-09-27 加，见 _maybe_restart_for_ram）：
  `/free` 治不了内存——它只把权重从显存搬到 CPU，**不删**，进程 RSS 一个字节
  都不降（实测 8025 → 8025 MB）。而 ComfyUI 的常驻内存每张图涨约 600MB、只涨
  不落，挤干物理内存后 GGUF 要从磁盘重读、采样卡死。重启是唯一能把内存真正
  还回去的手段，代价是下一张要重新加载模型（十几秒到一分钟）。
  **这跟「换渠道先 /free」不冲突**：那条管显存，这条管内存。
- **渠道切换只要沾到重渠道就重启一次**（2026-11-08 加、2026-11-14 收紧，见
  `_maybe_restart_for_heavy_switch`）：重渠道（krea2 / qwen / moss）跑完接着画
  任何别的渠道、或任何渠道切进重渠道，旧进程里都压着上一套模型，一装就撞显存
  和内存。按「上次渠道 → 本次渠道」这个**切换事件**重启一次 ComfyUI——重↔重、
  重→轻、轻→重都重启，轻→轻不重启（残留叠得慢，交给同渠道连画阈值和内存水位
  兜底）。只重启进程、**不改排队顺序**；下面的「重渠道优先度」与两张
  CLEAN_START_* 水位表都保持关闭状态。

## 重渠道优先度（2026-09-27 加；**2026-10-04 已按用户要求关闭**）

> ⚠️ **当前不生效**：`skills._SKILL_PRIORITY` 已清空、`QWEN_COOLDOWN=0`，所以
> `_order` 退化成纯先进先出、`_cooling` 恒 False、`_move_back` 与
> `MAX_HEAVY_IN_QUEUE` 都不会被触发。下面这段是**当初为什么这么设计**的记录，
> 连同恢复路径一起留着——qwen 连跑第二张必崩是实测出来的，哪天崩了就按
> `config.py` 里 `QWEN_COOLDOWN` 的注释把三处一起改回来。

### 为什么

qwen_image_v1 是唯一「一跑就把 12GB 显卡榨干」的渠道：文本编码器 6018MB +
unet 4487MB ≈ 10.5GB 权重，而空闲可用只有 10.78GB。当天实测的错误模式是
**确定性的**：

- **第 1 张必成**（48~50 秒）；
- **第 2 张必死**——提交后 2~6 秒，日志停在 `got prompt` 那行中间，没有 Python
  traceback，紧接着 `nvlddmkm` 事件 153（TDR），有时整台机器直接重启。

死因是「第 1 张的残留在 VRAM / RAM 里还没散，第 2 张就要重新摊开那 6000MB 的
编码器」——出图后显存只剩 2.35GB、内存只剩 4.21GB，两边都装不下。早先「16:09
成 / 16:12 成」那两次能连上，是因为中间隔了三分钟，缓存自己过期了。

外挂的启动参数全试过、全被推翻（`--vram-headroom` 反而拖垮了整机、
`--disable-pinned-memory` 第一张就撞出完整 TDR、`--lowvram` 在 DynamicVRAM 下是
空操作），量化也已经到底（Q4_K_M + w4a8 就是 8GB 显存档的官方最省组合，再往下
只有 Q4_0，还要掉画质）。**所以只能从 agent 侧管**：别让 qwen 紧接着 qwen 跑。

### 两条规则

1. **权重拉开**：`skill_priority()` 给每个渠道定权重（默认 1；qwen 是 5）。
   队列按 `(是否非默认, 权重, seq)` 排序，所以任何普通渠道都能插到任何重渠道
   前面，**不管它是什么时候入队的**。这就是用户要的「有其他渠道生成的时候 qwen
   必须最后自动顺位到后面」。
2. **冷却窗**：一张 qwen 跑完之后的 `QWEN_COOLDOWN`（默认 90）秒内，新的 qwen
   重新扔到队尾，并且按普通优先级参与排序——把让出来的空隙给别的渠道。冷却窗
   本来正是显存/内存把 6GB 权重还回去所花的时间。

### 已知坑（2026-10-04 发现，重开冷却前必修）

`_move_back` 是 `_take_nowait` 调用的，而 `_take_nowait` 是 worker **每秒轮询
一次**的入口（`_take` 里 `wake.wait(1)`）。于是冷却窗内每秒都会把队里每张重
渠道重新挪到队尾一次：`job.waits += 1` 且打一条 INFO 日志。后果：

- 90 秒的冷却窗刷出 90~180 条「让行」日志（2026-10-04 实测当天累计 1519 条）；
- 队里有 N 张重渠道时每秒 N 条，日志里会出现**编号相同的多行**（每张各挪一次，
  看起来像同一行重复打印）；
- `job.waits` 从此不是「被让行几次」而是「被轮询了几秒」，完全失真。

正确做法是「状态变化时挪一次」（首次撞上冷却窗时标记，之后不再重复挪）。冷却
窗既然已关（不触发），暂不动它。

### 有意不做的

- **不做「单列 qwen 通道」**：worker 是全局唯一的，第二条通道只会让两张图并行
  ——而并行正是要根除的东西。
- **不饿死 qwen**：上面两条都是「软」的——排序只在有别的活可干时把 qwen 往后放，
  队列里只剩 qwen 时它照跑。
- **不额外改 qwen 的分辨率 / cache 设置**：那会掉细节，且没有实测支撑。本来就有
  `_maybe_release_for_low_vram` 在提交前兜一道 `/free`。

## 两条通道（2026-10-03 用户提「NAI 是云端的，来我本地队列排什么队」）

队列从「一条」变成「两条」，划分标准是**占不占本机显卡**：

- **本地通道**（`_COMFY`）：ComfyUI 那一堆渠道，单 worker 串行。上面写的权重
  排序、冷却窗、换渠道 /free、内存水位重启**全归它**——那些机制的存在理由都是
  显卡（`chan.local` 一票否决云端通道用它们）。
- **NAI 通道**（`_NAI`）：`nai` / `nai_wide` 走 NovelAI 云端，本机只落盘、审核、
  发消息，一帧渲染都不占。所以它**并行**跑（`NAI_CONCURRENCY` 个 worker），
  不再排在本地图后面——拆之前 NAI 点完要等前面十几张本地图，最多十分钟。

两条通道各有一套 queue / running / 每会话计数 / 唤醒信号 / 入队序号，共用同一把
`_lock`（临界区都只有几行、没有磁盘 IO，为并行再拆一套锁不划算）。跨通道的查询
（查重、回执、每会话在途、`recent_activity`）自己遍历两条。

有意**不做同会话保序**（用户选的）：两条队列并行，同一会话的 NAI 图可能比本地图
先发出。要保序就得跨队列同步——一张 NAI 得等本地队前面那张出来，正好把这条通道
的意义抵消掉。

名额是**分通道各算**的：本地 20/5，NAI 20/5（`NAI_*` 常量，同值但独立定义，
将来想单独收紧不用碰本地）。所以理论上两条队各能排 20 张。
"""

import collections
import json
import logging
import os
import random
import re
import signal
import subprocess
import threading
import time

import requests

from app.features.image import comfy_launch
from app.features.image import comfy_progress
from app.features.image import comfy_out
from app.features.image import comfy_gate
from app.features.image import log as image_log
from app.features.image import dispatch_3060, job_deliver, remote_3060
from app.features.image.delivery import (
    _caption, _caption_note_text, _send_image, caption_note_default)
from app.core import vram_probe
from app.core.cancel import Cancelled, is_cancelled
from app.config import (BASE_DIR, COMFY_MIN_FREE_RAM_GB, COMFY_MIN_FREE_VRAM_GB,
                        COMFY_RELEASE_AFTER_COMIC,
                        COMFY_RELEASE_AFTER_SAME, COMFY_RELEASE_AFTER_SAME_MAP,
                        COMFY_RELEASE_AFTER_TOTAL,
                        COMFY_RESTART_MIN_GAP,
                        COMFY_RESTART_WAIT, COMFY_WAIT_UP, COMFYUI_URL,
                        IMAGE_GEN_TIMEOUT,
                        QQ_AGENT_ID, QWEN_COOLDOWN, state_path,
                        REMOTE_3060_ENABLED, REMOTE_3060_TOKEN,
                        REMOTE_3060_MAX_QUEUE, REMOTE_3060_MAX_INFLIGHT,
                        REMOTE_3060_SKILLS, REMOTE_3060_QUEUE_TIMEOUT,
                        REMOTE_3060_MIN_RUN_TIMEOUT)
from app.core.skills import skill_priority

log = logging.getLogger("image_jobs")

# 预先取出这两个异常类，**不要**在热路径上写 `requests.exceptions.ReadTimeout`。
# 原因：测试里会把 `image_jobs.requests` 整个换成 `mock.Mock()`（见
# test_image_jobs 里那批 `mock.patch.object(image_jobs, "requests", …)`），
# 那时 `requests.exceptions.ReadTimeout` 求值成 Mock 对象、不是类型，
# `isinstance(exc, <Mock>)` 会抛 `TypeError: arg 2 must be a type`——失败提示
# 的发文逻辑被 except 吞掉，群里就一声不吭了（2026-10-24 踩过一次）。
_REQ_TIMEOUT = requests.exceptions.Timeout
_REQ_READ_TIMEOUT = requests.exceptions.ReadTimeout
_REQ_CONN_ERROR = requests.exceptions.ConnectionError

# 漫画批量的 10 张放宽只给这两个实际渠道：漫画台的 anima-line，
# 以及下拉里显示为 sd 的 image_gen_v1。不要用模糊前缀匹配，避免把
# krea2 / qwen / moss 等高负载渠道误算进低负载档。
_COMIC_RELAXED_SKILLS = frozenset(("anima-line", "image_gen_v1"))


def _comic_release_enabled(job):
    return (getattr(job, "batch", None) == "comic"
            and getattr(job, "skill", None) in _COMIC_RELAXED_SKILLS
            and COMFY_RELEASE_AFTER_COMIC > 0)

# 同一会话同时在途（含排队中）的张数上限：防一个人连环点单把队列占满。
#
# ⚠️ 它**不是显存闸**（2026-10-03 从 2 改成 5 时确认过）：队列早已改成 agent
# 侧全局 FIFO + 单 worker 串行，同一时刻 ComfyUI 里恒为 1 张（见 _worker），
# 所以这个数**不影响**显卡上的并发，只决定「一个会话能占多少排队名额」。
# 模块开头那条「N 个会话 × 2 张灌进 ComfyUI」讲的是**改造之前**的旧架构，
# 别照它反推显存余量。
#
# 2026-11-24 用户拍板 5 → 1：串行队列下，一个人占 5 个名额就是让后面四个人
# 白等 5 张（moss 实测中位 72 秒/张，5 张 ≈ 6 分钟）。改成 1 之后，一个人
# **画完一张才能点下一张**，队列里每个会话最多占 1 个位，先来先服务才真的是
# 「5 个人各等 4 张」而不是「1 个人等 20 分钟」。
#
# 为什么不会卡死各台：moss 漫画台、漫画工作台（逐格）都是 `job.wait()` 阻塞
# ——上一张出图才发下一张，提交这一刻名额已经还回去了，永远撞不到 1 这条。
# 漫画工作台的独占通道走 `priority=True` 绕开本上限（见 enqueue），也不受影响。
# 会被拒的只有「一口气把 N 张全推上去」的入口（QQ / 群友页 / 跑图台连点），
# 那正是要限的。
#
# 当初 2 → 5 的理由是「连点被静默吞掉，对方以为只能画 2 张」；现在拒收理由
# 已经改成明说「你还有一张在画，画完再点」，用户看得见原因，不再是被吞。
MAX_INFLIGHT = 2   # 最紧一档（晚高峰），见下面的分时段表

# 分时段在途上限（2026-12-06 按真实台账重新划）。
#
# 依据 `state/image_log.jsonl` 近 30 天（22,608 条）：
#   - 单张出图均值 70.8 秒 → 单机理论上限约 51 张/小时；
#   - 20:00-02:00 实测峰值 55~57 张/小时，负载 100%+，放宽只会把等待挪进队列；
#   - 04:00-09:00 负载只有 10%~30%，机器空转，卡 2 张纯属浪费；
#   - 其余时段在 60%~85%，给到 3 张。
# 2026-11-25 那次「没有高峰」的拍板针对的是**人为时段表**（10-12/22-24 收 1），
# 这次是按逐小时负载曲线重划，不是把旧表搬回来——别用那条结论回滚。
INFLIGHT_PEAK = 2       # 20:00-02:00 晚高峰
INFLIGHT_NORMAL = 3     # 其余时段
INFLIGHT_QUIET = 4      # 04:00-09:00 凌晨低谷


def inflight_limit(ts=None):
    """一个会话最多同时在途几张。→ (上限, 高峰名, 时段文案)。

    2026-12-06 改回分时段（依据见上面 INFLIGHT_* 的注释）。`ts` 是 unix
    时间戳，不传取当前时刻；测试用它钉每个小时该给几档。

    保留这个函数（而不是让调用点直接读常量）是因为 image/routes.py、
    qq/friend_api.py、跑图台三处都在用它，签名稳定住省得一起改。
    """
    hour = time.localtime(ts if ts is not None else time.time()).tm_hour
    if hour >= 20 or hour < 2:
        return INFLIGHT_PEAK, "晚高峰", "20:00-02:00"
    if 4 <= hour < 9:
        return INFLIGHT_QUIET, "凌晨低谷", "04:00-09:00"
    return INFLIGHT_NORMAL, "", ""


def inflight_busy_text(cur, limit=None):
    """每人在途已满时给用户看的那句话，不带喂给模型的指令。

    只有一条规则：一个会话（私聊 / 群）在当前时段最多同时在途 N 张，满了就
    等前面跑完一张再提交——不问图片有没有出完，只看队列里还排着几张。
    `limit` 不传就按当前时刻的档位取。
    """
    if limit is None:
        limit = inflight_limit()[0]
    return ("这个会话已经排着 %d 张了（当前时段最多 %d 张），等前面跑完再提交。"
            % (cur, limit))


# 全局队列上限（含正在跑的那张）。十几个群同时刷图时，不能让队列无限长——
# 排到一小时之后的图，对方早就不看了。超了就让模型回一句「排队的人太多」。
#
# 2026-10-03：10 → 20，与 MAX_INFLIGHT 2 → 5 **配套**（一个人仍最多占 1/4
# 队列）。不配套的话，两个活跃群各点 5 张就能把队列占满，第三个群一张都排不
# 进来——那正是「机器人不回消息」的观感。普通档动漫图约 20~30 秒一张，
# 20 张 ≈ 8~10 分钟，还在「对方愿意等」的范围里。
#
# 2026-11-24 每会话上限改成 1 之后，20 就变成「最多 20 个会话同时在途」。
# 够用，不动它：真正的瓶颈是 20 张 / 单 worker，与上限无关。
MAX_QUEUE = 20

# 重渠道（权重 > 1）在队里最多允许多少张（含正在跑的那张）。qwen 一张约
# 100 秒，3 张就把「重活独占显卡」的时间撑到 5 分钟——再多不如让模型说画不了。
# 权重本身说明不了队有多长，所以这条单独数。
#
# ⚠️ 2026-10-03 把 MAX_INFLIGHT 提到 5 时**这条故意没动**：于是对 qwen 而言
# 真正卡住的是 3，不是 5（入队时先被这条拒）。只有 qwen_image_v1 是重渠道
# （见 skills._SKILL_PRIORITY），动漫档 anima_* / hd_* 不受它影响。
MAX_HEAVY_IN_QUEUE = 3

# ── NAI 云端通道的名额（2026-10-03 拆通道时定）─────────────────
#
# 跟本地那一组**同值但独立定义**：NAI 只对开了白名单的群开放，成本是群主的
# token（按量付），将来想单独收紧改这三个数就行，不用碰本地的 20/5。
#
# 并发必须给 1（2026-12-09 实测改的）。原先写 2 的理由是「一个群连点两张
# 别排队」，但 NAI 服务端**对同一个 token 有并发锁**：两个请求同时打过去，
# 两边一起被回 429 "Concurrent generation is locked"，两张全废。
# 实测：单张 200、串行两张 200/200、并发两张 429/429。串行只多等 10 秒，
# 并发是直接丢图，所以锁死 1。
NAI_CONCURRENCY = 1
NAI_MAX_QUEUE = 20
NAI_MAX_INFLIGHT = 5

# 单张图从「真正开跑」到出图的时限（秒）。到点还没出图就中断它、让下一个上。
TASK_TIMEOUT = IMAGE_GEN_TIMEOUT

# 按渠道分级的超时（2026-10-04 加）。**一个全局数必然在两头出错**：用户看到
# 「我任务都在 80 秒以下」就想定 80，但实测（`logs/qq_bot.log` 里「渠道 X，
# seed Y，耗时 Z 秒」统计）：
#
#   anima_clear      n=294  中位 16.6  最慢 152.8
#   image_gen_v1     n=13   中位 26.3  最慢  41.6
#   hd_2_clear       n=37   中位 35.1  最慢  82.5
#   qwen_image_v1    n=58   中位 50.3  最慢 119.6
#   nffa             n=19   中位 53.7  最慢  93.4
#   hd_3_clear       n=13   中位 60.6  最慢  83.9
#   hd_3_curvy       n=3    中位 68.3  最慢  87.4
#
# 定 80 的话：anima 那 152.8s 那次会被砍（它是内存吃紧换页拖慢的，不是画不动），
# hd_3_curvy 中位就 68.3s —— 只剩 12 秒余量，**排队等待一叠加就误杀**；qwen 也有
# 约 10~15% 在 80s 以上。反过来留 180 全局，anima_clear（中位 16.6s）真卡死时用户
# 要白等 3 分钟。所以**按渠道查表**：表里没有的用 TASK_TIMEOUT（保持原行为，
# 新渠道不会因为漏配就变慢）。
#
# ⚠️ 上面那几个 anima_* / hd_2_* 的数是**下架前**的实测值，留作参照；
# 那些渠道 2026-10-07 已下架（`app/skills.ARCHIVED_SKILLS`），表里的键也删了。
#
# 键是 `job.skill`，不是渠道文件名——Job.skill 存的是渠道名。
#
# 2026-10-04 二次上调：llama.cpp 的 MiMo 常驻占显存后，ComfyUI 每张图整体慢
# 约 40%（用户实测），80/180 两档都会开始误杀——轻量最慢 152.8s 的那次
# ×1.4 ≈ 214s，重渠道 119.6s 也会顶到 180。两档同比例放大到 120/300，
# 保持「2~4 倍中位数」的原设计余量；300 正好是 .env 兜底 IMAGE_GEN_TIMEOUT
# 的新值（5 分钟），三层闸门重新对齐。
# 2026-10-07 用户拍板：「全部改成 180 秒，是全部，不要区分」→ **清空这张表**。
#
# 空表 = 所有渠道一律回落 TASK_TIMEOUT（= .env 的 IMAGE_GEN_TIMEOUT，现 180），
# 于是 `.env` 真的成了唯一旋钮。之前用户以为「改 .env 就行」，实际被这张表
# 挡着（表里有的渠道根本不看 IMAGE_GEN_TIMEOUT）——这也是这次要清空的直接原因。
#
# 留空表而不是删掉整套机制：`task_timeout()` 的查表逻辑还在，以后要重新分档
# 往这里加键即可，调用方一行都不用动。
# ⚠️ 10-10 这张表**又被填回来了**（用户本人开口：qwen 系四条 400 秒，见下）。
# 「清空」那条口径以用户当次指令为准，别拿 10-07 的结论去覆盖它。
#
# 清空前的配置留个档（2026-10-04 定，MiMo 占显存拖慢四成后的余量）：
#   image_gen_v1 120；其余（qwen_image_v1 / nffa / hd_3_* ×4 / krea2 /
#   cunny / miao）300。
# 上面那组实测中位数别删（hd_3_clear 60.6s、hd_3_curvy 68.3s、qwen 50.3s，
# 以及历史上出现过的 152.8s）——哪天 180 又开始误杀，先看那些数再决定调哪边。
SKILL_TIMEOUTS = {
    # 10-10 17:07 用户拍板：**qwen 系四条一律 220 秒**（charsheet / restore /
    # qwen_image_v1 / qwen-hd），其余渠道保持 180 不动。
    # 历史沿革：10-10 晚一度放到 **400**（角色表画布提到 3072×2048、修复
    # resolution 提到 2048，用户原话「我能接受 5 分钟一张图」）；随后用户砍步数
    # 25/18 → 16、并把角色表画布降到 2304×1536、修复降到 resolution 1536。
    # 现在用户把上限收到 **220**。
    # ⚠️ 同一轮（17:07）用户又把角色表**改回 3072×2048**，并给角色表与修复
    #    **末尾各挂一条 4x 超分链**（`4x-AnimeSharp.pth`，照 qwen-hd 的接法）。
    #    真机实测：角色表 3072×2048 + 4x **534.88 秒仍未跑完**（用户手动取消，
    #    日志 `Cancelling running prompt`）；光 16 步采样按 §29 折算就 ≈214 s。
    #    ⇒ **220 秒这个上限装不下角色表那条配置**。上限是用户当次指令，照办；
    #    会不会被掐由用户实测确认，别再自行改动。
    # ⚠️ 17:2x~17:39 用户连改三轮：画布退回 2304×1536 → 4x 换 2x → **干脆不放大**。
    #    现行：角色表 2304×1536 / 16 步 / 不放大（≈158 s）、修复 1536 档 / 16 步 /
    #    不放大（≈138 s）⇒ **220 秒余量很足**。
    #    （2026-10-17 修复改 25 步、单独给 300，见下面那条。）
    #    （超分链整段拆了：4x-AnimeSharp 只是锐化、2x 那个是纯插值，都不加细节。）
    # ⚠️ 这张表 10-07 曾按用户要求**清空**（「全部 180，不要区分」），之后是
    #    用户本人多次重新开口调整的，不是谁偷偷加回来的。
    "qwen_image_v1": 220,
    "qwen-hd": 220,
    "qwen-charsheet": 220,
    # ⚠️ 2026-10-17 20:57 用户**只给修复这一条**抬到 **300**（原话「qwen修复改成
    #    25 步吧，这样修复的效果才能体现，然后超时改成 300 秒」）：步数 16 → 25，
    #    1536 档按每步 4.98 s 折算 ≈ 175 s（固定开销 ≈50 s），220 秒余量太薄。
    #    其余 qwen 三条**仍是 220**，别跟着一起改。
    # ⚠️ 2026-11-15 12:2x 用户给修复链加了「1.2× 潜空间放大 + 二次采样精修
    #    + 末尾 2× 超分」，300 装不下 ⇒ 抬到 **420**。估算：第一段 25 步
    #    ≈175 s（2.36 MP），第二段 8 步 @3.4 MP（1.44 倍面积）≈57 s，超分
    #    3.4 → 13.6 MP ≈40 s，合计 ≈272 s，420 留 1.5 倍余量。
    #    ⚠️ 这跟 10-17 拆掉的「纯超分」不是一回事：那次是 4x-AnimeSharp
    #    锐化 / 2x 纯插值，都不加细节；现在是放大后还有一次 KSampler 重画，
    #    新像素是模型生成的。别再拿 10-17 的结论把这条链拆了。
    #    口径：`steps=8 / denoise=0.4 / res_multistep+beta / scale_by=1.2`，
    #    末尾 `2x_Ani4Kv2`（本机唯一的 2x 模型，动漫向，写实图会描边）。
    "qwen-restore": 420,
    # 2026-10-16 用户新增：qwen 的 30 步副本（`skills/qwen30/`）。25 步那档实测
    # 约 41 秒，30 步多两成、再叠 2x 放大，给同档 220 秒余量足够。
    "qwen30": 220,
    # 2026-11-11 用户新增：qwen 默认档挂 asianMix 真人 LoRA（`skills/qwen-real/`）。
    # 步数/画布/采样与 qwen_image_v1 完全一致，只多一次 LoRA 加载，同档 220 秒。
    "qwen-real": 220,
    # ⚠️ 2026-10-28 晚起 `moss` / `moss8` / `moss50` / `moss_page` 这四条**全部下架**
    #    （进 `app/skills.ARCHIVED_SKILLS`）。下面四个键留着只为「老任务重画 /
    #    `tools/run_moss_*.py` 一次性脚本 / 4 步 DMD 链的测试样本」不炸，
    #    **不是可用渠道**，别再拿它们当实测依据。唯一活着的 moss 渠道是
    #    下面的 `moss-qunyou`（8 步）。
    # 2026-10-18 用户拍板把**默认让给 4 步那条**（原话「我喊 moss，你给我默认跑
    #    moss4，除非有人喊 moss45 才跑 45 步长的，不然太耗时了」）：
    #    `skills/moss/` = DMD **4 步**（1088×1920，实测 31.2 秒；1024×1536 时是
    #    26.7~28.1 秒，面积涨 33% 只多 3~4 秒。都含 9 GB
    #    编码器重载）；`skills/moss50/` = **50 步**原版（1024×1024）。
    #    180 秒把冷启动读盘、编码器重载、排队抖动全算进去了。
    "moss": 180,
    # 50 步慢速档（`skills/moss50/`）：只有原话点名 `moss50` 才走。
    #    改完步数当场跑了一张：**166.2 秒**（1024×1024，含模型/编码器装载）；
    #    45 步那档实测 142 秒、首张 205 秒。520 秒留了一倍余量，是全表唯一到
    #    分钟级的渠道，别按它推别的。
    #    ⚠️ 2026-10-20 用户把 45 步档改成 50 步并改名 `moss50`，旧键 `moss45`
    #    已删（`task_timeout` 查不到会落默认，别留着僵尸键）。
    "moss50": 520,
    # 整页漫画档（`skills/moss_page/`，2026-10-20 新建，只给「一张图里排好几格
    #    + 密集中英文气泡」的整页用）：1024×1536 比 moss50 多 50% 像素，SLG 又
    #    从 0~0.5 拉到官方全段 0~1（skip 分支每步都要算），所以不是 520 加一点
    #    的事——按 250 s + SLG 全段翻倍的最坏情况估，给 700 留足余量。
    "moss_page": 700,
    # 8 步 DMD2 档（`skills/moss8/`，2026-10-23 新建）：miaomiaoHaremMOSS
    #    baseV10_int8（5.1 GB）+ lodestones-8-steps-dmd2-lora，cfg 1.0。
    #    ⚠️ 2026-10-23 实测**这条链路跑不动**，300 秒也接不住：
    #      · int8 底模挂 LoRA → ComfyUI 每步 requant（`want_requant`），
    #        2 步就 >216 秒；按 bf16 反量化加载则 8 步 >350 秒；
    #      · 不挂 LoRA 8 步 85 秒，但出的是纯噪声（base 模型必须有少步适配器）；
    #      · Civitai 那份只有 lora，缺 `time_embedding` + `dataspace`。
    #    详见 `skills/moss8/skill.md`。这里的 300 是给「换成 rapid_moss 三件套
    #    之后」预留的档位——换完再按实测校正，别拿它当当前配置能跑通的证据。
    #    ⚠️ 这张表是模块级常量，改完**必须重启常驻 flask（5174）**才生效；
    #    没重启时它仍走 .env 的 IMAGE_GEN_TIMEOUT。
    "moss8": 300,
    # 群友配方（`skills/moss-qunyou/`，2026-10-28）：1024×1536、**30 步 / cfg 3**、
    #    SLG single 22 全段、8 个画风 LoRA（模板默认开 moss-nai5 @0.8 + fkey，
    #    三个台的 LoRA 面板可勾选别的槽，见 `app/lora_slots.py`）、VAEDecodeTiled。
    #    ⚠️ 2026-10-28 深夜 25 → 30：挂上群友 moss-nai5（二次元）后作者实测
    #       「30-40 步才稳」，用户确认「耗时就增加 10 秒钟的样子」。
    #    ⚠️ 2026-10-28 晚它是**唯一还活着的 moss 竖版渠道**（8/50/整页三档全下架，
    #       原话「moss 以后就一个 25 步长的渠道即可」）；
    #       横版 `moss-wide` 已于 10-29 下架（用户只要一条默认 + 一条光影），
    #       老说法「moss横屏」也落这里。
    #    实测（重启后第一张、含冷加载）：25 步 74.1 s、30 步 86.1 s、50 步约 102 s
    #    （热态）。420 秒 ≈ 冷启 130 s 的 3 倍余量，够接住首次读盘 + 编码器重载。
    #    ⚠️ 2026-10-29 用户拍板：默认档**只挂 8 号 nai5**，原来那套四件套
    #       挪到 `moss-light`（光影档）。步数仍 25，耗时同档。
    #    ⚠️ 2026-12-07 压消耗：25 步 → **8 步**、1024×1536 → **832×1216**
    #       （像素 -35%），VAEDecodeTiled 512 → 256。起因是 12-07 上午两单
    #       OOM：峰值 12082 / 12162 MB、整卡 12227 MB，图一张没出来。
    #       8 步不是额外挂加速 LoRA——`moss_image_sft_int8_convrot` 本身就是
    #       SFT 少步蒸馏档（群友原版就是 8 步 cfg1），本机 loras 里没有任何
    #       8step/lightning 文件，也不需要。cfg 保持 3：skill.md 实测
    #       8 步 cfg1 画风会漂成厚涂写实，cfg3 才是干净平涂。
    #       ⚠️ 步数不改峰值显存（每步 activation 同大），降尺寸才是真削峰；
    #       420 秒超时留着不动（8 步热态约 80 s，冷启仍吃读盘 + 编码器重载）。
    #    ⚠️ 2026-12-10 用户拍板回档：步数 8 → **20**、画布 832×1216 →
    #       **1024×1536**（原话「8 步长效果太垃圾，改成 20 步长」「1024×1536，
    #       这样就行了，不用多做别的事」）。12-07 那次小画布只当应急预案。
    #       OOM 靠重启 + 启动侧 `expandable_segments` 兜；失败时只跟对方说
    #       「重新生成一次」，不提显存/内存（见 `_fail_text`）。
    #    ⚠️ 2026-12-10 晚再拍板：1024×1536 → **896×1344**（原话「896×1344 吧，
    #       默认这个档位」）。理由：1024×1536 下 `expandable_segments` 也兜不住，
    #       峰值中位 12059 MB / 整卡 12227 MB，12-07、12-08（3 次）、12-09 都有
    #       `KSampler: torch.OutOfMemoryError`，**每次都是跑 200~235 秒才炸**
    #       （成功时只要 27~78 秒）——那 3~4 分钟不是采样慢，是 OOM 前反复换页，
    #       420 秒超时永远轮不到触发。896×1344 仍 2:3，像素 -23%。
    #       `moss-light` 同步降到同一档（见下面那条）。
    #    ⚠️ 模块级常量 —— 改完必须**重启常驻 flask（5174）**才生效。
    "moss-qunyou": 420,
    # 2026-12-10 新增 `anima-2n`（`skills/anima-2n/`）：anima-line 只换一段底模
    #    （1.3B → realskin **2.9B**）+ 一段 cfg 1 → 3，画布 1024×1536、20 步，
    #    6 条 LoRA 与两侧放大照旧（2x 那截由 `bypass_image_upscale()` 摘掉）。
    #    为什么给 300 而不是 180：2.9B 比 1.3B 深一倍多，实测 832×1216 / 20 步
    #    单张 **81 秒**（含换模型），推算 1024×1536 ≈ 145 秒；再叠冷启读盘
    #    （2.9B 冷载比 1.3B 慢）就咬到 180 了。300 ≈ 热态的 2 倍余量。
    #    ⚠️ 模块级常量，改完重启 5174 生效。
    "anima-2n": 300,
    # 光影档（`skills/moss-light/`，2026-10-29 定档）：原 moss 默认那套多 LoRA
    #    组合（光影+nai5+米山舞+光润皮肤）搬到独立渠道，与竖版同一份骨架
    #    （896×1344 / 20 步 / cfg 3）——像素数、步数全同 → 耗时同档，420 照抄。
    #    moss-wide（横版）、moss-light1/2 已于同日下架，目录移到 `skills/_off/`。
    #    ⚠️ 2026-12-10 这张在 1024×1536 / 20 步下 OOM 过：峰值 12149 MB
    #       （整卡 12227），`KSampler: torch.OutOfMemoryError`，撑了 253.8 秒才炸。
    #       历史 215 张 job_end 峰值中位 12027、最大 12176——一直在红线上。
    #       12-10 晚与 `moss-qunyou` 同步降到 **896×1344**。420 秒不用动：
    #       降尺寸后热态约 60~80 秒，420 仍留给冷启读盘 + 9B 编码器重载。
    #    ⚠️ 模块级常量，重启 5174 生效。
    "moss-light": 420,
    # 连续漫画批量（`skills/_comic_batch/`，**不是可点名渠道**，由
    #    `comic_story.COMIC_SKILL` 指定）。这条一直在表外：之前没有键，吃的是
    #    `TASK_TIMEOUT` 兜底 180（=.env `IMAGE_GEN_TIMEOUT`），10 格够用。
    #    2026-10-24 用户把格数上限 30 → **50**，原话「50 张大概也就 120 到 150
    #    秒钟的样子，也有可能是 180 秒钟，超时上限可能得 240 秒钟」。
    #    实测 10 格 ≈60 s（5 步 / 816×1024 / 整批只加载一次模型），50 格线性
    #    折算 130~180 s，240 留出 30% 余量。
    #    ⚠️ 与 `comic_story.MAX_PANELS` 是一对：只抬上限不改这里，50 格会被
    #       180 秒掐死；只改这里不抬上限，50 永远进不来。
    #    ⚠️ 模块级常量 —— 改完必须**重启常驻 flask（5174）**才生效。
    "_comic_batch": 240,
    # 2026-10-24 新建的完整版底模渠道（`skills/sf/`，sf = silver-full 缩写）：
    # SilvermoonMix-Anima-Evolved v2.3 **INT8 完整版**（非 Turbo）。现参数
    # 12+8 步 / cfg 2 / euler / 零 LoRA。
    # 提速实测（同一 Sunna 提示词）：28 步 cfg3.5 = 72 前向 / 175 s → 12 步
    # cfg3.5 = 40 / ~80 s → 12 步 cfg1 = 20 / **42~46 s**。墙钟之外还要算
    # **每画一张 ComfyUI 自动重启一次的等待**（大图显存吃紧触发自动释放，
    # 轮询虚高 40~95 s，真实执行以日志 `Prompt executed in` 为准）。
    # ⚠️ 2026-10-25 cfg 1 实测发灰（饱和度 0.31 vs 0.85）弃用，回调 3.5 后又
    #    发现 cfg 3.5+零 LoRA 出六趾 → 定 **cfg 2**（约 78 s，饱和度 0.57）。
    # 360 对 78 s 有四倍余量，是留给重启窗口 + 排队的最坏情况，别当日常耗时。
    # ⚠️ 本渠道默认**零 LoRA**：不是速度问题——2026-10-25 实测 ComfyUI 原生
    #    LoraLoaderModelOnly 挂 silver 6 LoRA 与零 LoRA 同速（78.1 vs 77.3 s），
    #    moss8 的 requant 灾难仅限 rapid_moss 插件自家挂载；是配方选择。
    "sf": 360,
    # 极光（`skills/krea2-jiguang/`）：2026-11-16 用户拍板「极光二次采样开到 2x，
    #    2x 这个是最完美的形态」——latent 放大 1.5 → **2.0**，二段 1664×2432，
    #    末尾 2x → **3328×4864（16.19 MP）**，像素是 1.5× 的 1.78 倍。
    #    实测依据（同日、1.5× 档、37 张）：51.7~131.8 秒，中位 ≈77 秒；
    #    按固定开销 ≈25~30 秒 + 其余线性折算，2.0× 落在 **90~210 秒**——
    #    180 秒接不住慢的那几次，所以单独给 **300**。
    #    ⚠️ **只给这一条**：其余 krea2 渠道仍锁 1.5× / 180 秒，别跟着抬。
    #    ⚠️ 模块级常量 —— 改完必须**重启常驻 flask（5174）**才生效。
    "krea2-jiguang": 300,
}


def task_timeout(job_or_skill):
    """这个渠道单张图的出图时限（秒）。

    接 Job 或渠道名都收——`process()` 拿得到 job，判定日志与文案在异常路径上
    有时只手里一个渠道名。原 TASK_TIMEOUT 保留为**兜底默认值**，没配的渠道
    行为不变。
    """
    skill = getattr(job_or_skill, "skill", job_or_skill)
    try:
        return SKILL_TIMEOUTS.get(skill) or TASK_TIMEOUT
    except TypeError:                       # 传了个怪东西，别在热路径上抛
        return TASK_TIMEOUT

# 轮询间隔（秒）
POLL_INTERVAL = 2

# ---- 采样降级保护（2026-10-28）------------------------------------------
# 内存被吃干后 ComfyUI 不会报错，只会**变慢**：MOSS 50 步正常 1.5~2.1 s/it，
# 降级后实测 10.8 s/it，最坏 48 s/it（50 步 = 25 分钟）。这不是懒加载，是权重
# 在内存/显存之间反复换页，等下去也不会自己好——重启 ComfyUI 才能恢复。
#
# 判据用**单步耗时**而不是总超时：总超时（SKILL_TIMEOUTS）是几百秒的粗兜底，
# 分不清「加载慢」和「每步都慢」；`task_timeout` 也救不了 48 s/it——它只会
# 在 25 分钟后判超时，白等一场。
#
# 阈值 5.0：正常档最高约 2.1，降级档最低 10.8，中间空档很大，不会误伤。
# 连续两次读数越线才动手（约 2 步 ≈ 10 秒），单次抖动不砍图。
SLOW_STEP_SIT = 5.0
SLOW_STEP_STRIKES = 2

# 采样降级后「自动重启 + 重画同一张」的次数（2026-10-28 用户拍板）。
# 重启是唯一有效的止血，所以不能把这张判死让人自己重启；但只重来一次——
# 重启后还慢说明不是换页（真不够内存 / 卡被别人占着），再重启只是白等。
SLOW_RESTART_RETRIES = 1

# 超时中断后，等 ComfyUI 真正退场的上限（秒）。等不到就是「活着但卡住」——
# 卡在一次不返回的调用里，`/interrupt` 设的协作标志它永远读不到，于是
# `queue_running` 永远不清空。这种状态不会自己好，必须重启（见 process）。
COMFY_IDLE_WAIT = 90

# 提交前等 ComfyUI 上线时的探活间隔（秒，2026-10-19 用户拍板）。
# 与 `POLL_INTERVAL`（2 秒）刻意不同：那只在本进程内部轮询，这个是朝一个
# 可能正在重启的 HTTP 服务发请求，5 秒一次足够，也不必把重启中的机器踩爆。
# 上限用的是 `COMFY_WAIT_UP`（默认 120 秒，`.env` 可调）——实测重启 14~22 秒，
# 这个上限平时碰不到，只在「ComfyUI 真被关了」时兜底。
SUBMIT_PROBE_GAP = 5

# gseq 还没领到号的单（NAI 云端 / 测试替身）在出队排序里兜底排末尾：
# 不能拿 0 插到所有本地单前面。全局号源正常远到不了这个量级。
_GSEQ_LAST = 1 << 30

# 提交（`/prompt`）本身的超时与撞上重启时的重试（秒，2026-10-22）。
#
# 30 秒是健康 ComfyUI 的提交耗时的几十倍（它是把工作流塞进队列，正常 <1 秒）；
# 能超时只说明那个进程已经不正常了——最常见的是**正在关停的旧进程**，TCP 连得
# 上但永远不回包。这种时候换一个进程再提交就成，不该把整格判死。
#
# 重试窗口取 `COMFY_WAIT_UP` 量级：ComfyUI 从 execv 到能收活实测十几秒到两分钟
# （内存被挤干时要读盘），而漫画批量一次只重启一两回，慢一点好过整格重画。
SUBMIT_TIMEOUT = 30
SUBMIT_RETRY_TRIES = 4
SUBMIT_RETRY_GAP = 15
SUBMIT_RETRY_WAIT = 180

# 提交连续这么多次「连得上却不回包」→ 判定进程假死，进程级强制重启
# （2026-10-24 用户要求：「出现这样的报错时直接强制重启 ComfyUI」）。
#
# 为什么不能只靠 `/manager/reboot`：那个接口本身也走 aiohttp，event loop 一旦
# 堵死它同样不回包。`_restart_comfy` 拿到 ReadTimeout 后 3 秒去探
# `/system_stats`——而那个 handler 恰好还能答（它是纯读内存、不碰执行队列），
# 于是记一句「已重启完成，耗时 0 秒」，**进程其实一步都没动**。
# 2026-10-24 20:00 实测：ComfyUI 日志停在 19:51:12 再无输出，之后 20:00 /
# 20:05 / 20:10 三单提交全部 ReadTimeout 30 秒，机器人每次只回一句
# 「ComfyUI 没在线（连不上）」——而 `/system_stats` 3 毫秒就回 200。
#
# 判据刻意**只认 Timeout（连得上、不回包）**，不认 ConnectionError：后者是
# 真的在重启（8188 还没监听），等它回来就行，杀了反而打断正常重启。
SUBMIT_FORCE_RESTART_AFTER = 2

# `_restart_comfy` 里「探到在线」到底要多久才算真的重启过（秒，2026-10-24）。
#
# 依据是全部历史日志：正常重启 13~24 秒（14 秒 132 次、16 秒 71 次……最慢 24 秒），
# 而 `qq_bot.log` 里出现过 **4 次「耗时 0 秒」**——那 4 次进程一步都没动，只是
# 旧进程的 `/system_stats`（纯读内存、不碰执行队列）还答得上话。取 5 秒留余量：
# 比任何一次真重启都快得多，又不会被两次探测之间的抖动误伤。
COMFY_REBOOT_MIN_SECONDS = 5

# 冷却闸只认这一个渠道（见模块开头「重渠道优先度」）。写成常量而不是判断
# 「权重 > 1」，是因为冷却的必要性来自 qwen 那套权重的具体尺寸，别的重渠道
# 不一定共用同一个死因。
QWEN_SKILL = "qwen_image_v1"

# 开跑前必须先要一个「干净 ComfyUI」的渠道：值 = 至少要有的空闲显存（GB）。
#
# ⚠️ 2026-09-30 起**清空**（原为 `{"anima_2": 6.0}`）。原因是那个 6.0 门槛站不住脚：
#
#   ① 它唯一的对象 anima_2 已删掉——那套两段采样现在是**动漫渠道共用**的骨架
#      （2026-10-07 起对外只剩三档 `hd_3_<画风>`，旧档位见
#      `app/skills.ARCHIVED_SKILLS`；默认生图渠道 2026-10-06 已改成 silver，
#      见 `generate_image.T2I_DEFAULT_SKILL`），天天跑、不能每张都重启一次 ComfyUI。
#      （2026-10-01 另加了高清档，2026-10-07 收缩成只剩三档——画布 1024×1536、
#      1.5× latent 放大 + 2x 像素放大 → 3072×4608，比常规档重得多——
#      但**仍然不设门槛**，理由同 ②。）
#
#   ② 更要紧的是：**实测证明那个门槛本身就是过保守的**。翻 09-30 的
#      comfyui_8188.log，新的两段（10+5）工作流在**同一个脏进程**上连跑 8 次
#      ——02:00、02:02、02:20、02:24、02:27:44、02:27:56、02:28:07——**一次都没
#      重启、一次都没崩**，最密的两张只隔 1 秒（02:27:55.617 完 → 02:27:56.030
#      下一个 got prompt）。每次都是正常的两段 staged（280 patches → 0 patches）
#      + `Prompt executed in 10.7~11.7 秒`。也就是说「脏状态 5.5GB 装不下 5.4GB
#      峰值」这个担心是**假的**——ComfyUI 自己的 DynamicVRAM 会在两段之间把
#      不需要的权重换出去，峰值并没有真的叠加到 5.4GB。
#
#   ③ 真正崩过的那次（01:57:30 `CUDA error: unspecified launch failure`）跑的是
#      **旧的单段 15 步**工作流，跟两段采样没有因果关系。旧结论把两件不相关的事
#      串成了一条因果链。
#
# 所以现在没有任何渠道需要「预备重启」。将来若真要加回来，**必须先看日志里的
# staged 峰值和真实崩溃点**，别按权重表算 GB 往上堆。
CLEAN_START_SKILLS = {}

# 按渠道的**事前内存**水位（GB）：开跑前系统可用内存低于它就重启 ComfyUI。
# 与 CLEAN_START_SKILLS（显存）分表，因为两者是独立的两条资源，量级也不同。
#
# ⚠️ **2026-10-04 实测后保持为空 —— 这条路被数据否决了，别按直觉填回去。**
# 原本想给 qwen 挂 8.0GB（它的权重 10.5GB，而 03:40 那次提交时内存余 4.0GB）。
# 拿日志里 275 次「开跑前水位」与后续成败配对统计，判别力接近零：
#
#   提交时内存 <4GB： 75 张，失败 1 张（1%）
#   提交时内存 ≥4GB：199 张，失败 8 张（4%）   ← 反而更高
#
# 而且 275 次采样里**最高只有 7.2GB**，<8GB 占 100% —— 定 8.0 等于每张 qwen 都
# 重启，那只是把「重渠道」换了个名字，用户 10-04 刚把它拍板关掉。
#
# 更要命的是失败本身跟提交时水位无关：9 次失败里 **8 次发生在内存还够的时候**
# （提交时 4.0 / 4.3 / 4.8 / 5.1 / 6.0GB）。真正的死因是**跑起来之后** qwen 一口
# 吃掉 10GB+ 把内存压到 0.1~0.5GB，ComfyUI 被系统杀 —— 那一刻已经提交了，水位
# 读数是事后诸葛亮。
#
# 结论：事前水位拦不住，能拦住的只有**降低峰值**（ComfyUI 启动加 `--fast-disk`，
# 权重走 NVMe 而不是全压内存）或**换更大的物理内存**。真要加回来，必须先拿出
# 「某阈值下失败率显著更高」的证据。
CLEAN_START_RAM = {}

# ─── 切进重渠道先重启一次（2026-11-08 用户拍板）──────────────────
#
# 场景：先跑 anima-line / sd 这种轻渠道，接着点 krea2 / qwen / moss，旧进程里
# 还压着上一套模型，重渠道的文本编码器 + UNet 一装就撞显存和内存，表现出来
# 就是 180 秒超时、TDR 或者直接变僵尸。用户口径是「切进重渠道就先重启一次」。
#
# ⚠️ 这**不是**上面两张 CLEAN_START_* 水位表的复活。那两张按「提交时还剩多少
# GB」判，275 次采样证明判别力接近零，已被数据否决、保持为空；这条按**事件**
# 判：只看「上一张渠道 → 这一张渠道」这一件事，不读任何水位。
# 也**不是**模块开头「重渠道优先度」（插队 / 90 秒冷却 / 队列上限）的复活，
# 那套 2026-10-04 已关掉，这里只是重启一次进程，不改排队顺序。
#
# 按前缀整族算：krea2-*、qwen*（qwen_image_v1 / qwen-hd）、moss*（moss /
# moss-light / moss-qunyou / moss50 / moss8 / moss_page）都算。
#
# ⚠️ **2026-12-06 按实测扩列**（`logs/vram_probe.jsonl` 4692 张的 peak_mb，
# 卡容量 12227MB）：原来把 miao / image_gen_v1 / anima 系当轻渠道，数据不认——
# miao 111 张峰值 12206、均值 12065，100% ≥11.5GB；image_gen_v1 35 张也是
# 100% 贴顶（峰值 12206）；anima-real 83%、anima-2s 78%、anima-line 76%。
# 12-06 11:13 那次硬挂的链条就是证据：miao（12066）→ rs29 → hd_3_clear ×2
# → anima-line，中间三次切换**都只打 /free 不重启**（因为 miao / anima 不在
# 名单里），显存余量 4 分钟从 8.9GB 掉到 5.7GB，最后 anima-line 卡死 455 秒、
# 显卡变砖。加进来以后从这些渠道切走会真重启一次（15~60 秒）。
# 反向也核过：hd_3_clear（均值 9340、仅 0.5% 超 11.5GB）、silver、rs29、
# krea2-jiguang / krea2-shanliang 确实是轻的，保持只 /free 不重启。
HEAVY_SKILL_PREFIXES = ("krea2", "qwen", "moss",
                        # 2026-12-19：MOSS 画风库编号渠道（rs-XX / gf-XX / yume-XX，
                        # 见 `tools/sync_moss_style_channels.py`）也是 moss 骨架，
                        # 同样吃 12G 显存。⚠️ 和 `routes.MOSS_STYLE_PREFIXES` /
                        # `moss_prompt.is_moss` 是同一组前缀。
                        "rs-", "gf-", "yume-",
                        "miao", "image_gen_v1",
                        "anima-real", "anima-line", "anima-2s")

# ── 重渠道切换的重启闸（2026-12-06 蓝屏复盘后加）───────────────────────
#
# 背景：上面那份重渠道名单是 12-06 上午按实测扩的（miao / sd / anima 系都
# 贴顶 12GB），扩完的口径是「上一张或本次任何一边是重渠道、且渠道变了就先
# 重启 ComfyUI」。当天下午 20:01–20:28 这套闸连开了 **16 次**强制重启
# （20:01/20:04/20:07/20:09/20:11/20:13/20:16/20:22/20:25/20:28…），
# 平均两三分钟一次。而 20:28:12 那次 `taskkill /F /T` 之后 **1 秒**，
# 系统就 0x00000116 TDR 蓝屏（nvlddmkm.sys，近 30 天第 7 次）。
#
# 结论：重启本身是必要的（残留不清会更惨），但**不必每次都重启**。C
# 以下三条把它压回正常频率：
#
#   ① `HEAVY_SWITCH_RESTART_GAP`：两次重启之间至少隔这么久。原来只有
#      `_maybe_restart_for_ram` 看 `COMFY_RESTART_MIN_GAP`（300 秒），
#      这条闸一次都没看，所以能连着重启十几次。
#   ② `HEAVY_SWITCH_MIN_FREE_VRAM_GB`：切换前先读 ComfyUI 的真显存余量，
#      够用就只 `/free` 不重启——残留多不多，显存余量比「渠道名单」准。
#   ③ `QWEN_SWITCH_MIN_FREE_VRAM_GB`：qwen 权重 10.5GB，是唯一必须接近
#      空卡才跑得动的渠道（历史实测：第 2 张必死 → TDR），单独给高门槛。
HEAVY_SWITCH_RESTART_GAP = 120.0
HEAVY_SWITCH_MIN_FREE_VRAM_GB = 7.0
QWEN_SWITCH_MIN_FREE_VRAM_GB = 10.0

# 本实例有没有 ComfyUI-Manager——`/manager/reboot` 一旦回 404 就记死，之后
# 直接走进程级重启。理由是那个 GET 的 timeout 是 15 秒：ComfyUI 的 event loop
# 被堵死时它会一直挂着（这恰恰是最需要重启的时候），白等 15 秒才开始动手
# （2026-12-06 实测 20:28 那次就是这样，从「要重启」到「真动手」隔了 39ms
# 是因为回的 404 很快，但堵死状态下就不再是这个数了）。进程重启后清空。
_MANAGER_MISSING = False

# NAI 的两个渠道名（2026-10-03 加 `nai_wide` 横版）。所有「是不是 NAI」的判断
# 都走这个元组——`job.skill` 存的是**真实渠道名**，云端分支靠它区分横竖。
NAI_SKILLS = ("nai", "nai_wide")

_lock = threading.Lock()


class _Channel:
    """一条独立队列 + 自己的 worker 线程。

    2026-10-03 之前这里只有一条队列，NAI 也得跟着本地图排——可它走的是云端，
    本机一帧都不渲染，排在十几张本地图后面纯属白等。现在按「占不占本机显卡」
    分成两条：

    - **本地通道**（ComfyUI，`local=True`）：权重排序、冷却窗、换渠道 /free、
      内存水位重启**全归它**——那些机制的存在理由都是显卡（见模块开头）。
    - **NAI 通道**（云端，`local=False`）：`workers` 个 worker 并行跑，不排序、
      不冷却。本机只负责落盘、审核、发消息。

    两条通道共用同一把 `_lock`：临界区都只有几行、没有磁盘 IO，为并行再拆一套
    锁得不偿失。跨通道的查询（查重、回执、每会话在途）自己遍历两条。
    """

    def __init__(self, name, workers=1, local=True, max_queue=MAX_QUEUE,
                 max_inflight=MAX_INFLIGHT, max_heavy=MAX_HEAVY_IN_QUEUE):
        self.name = name
        self.local = local
        self.workers = workers
        self.max_queue = max_queue
        self.max_inflight = max_inflight
        self.max_heavy = max_heavy
        self.queue = collections.deque()   # 待跑的任务（不含正在跑的）
        self.running = []                  # 正在跑的（本地恒 0/1 个）
        self.per_session = {}              # (target, target_id) -> 在途张数（含排队）
        self.seq = 0                       # 入队序号，同权重的按它先进先出
        self.wake = threading.Event()      # 有新任务入队时戳一下 worker
        self.worker_started = False
        # 下面三个只有本地通道用（全是为显卡发明的，见「重渠道优先度」）：
        self.heavy_done_at = 0.0           # 上一张重渠道**跑完**的时刻
        self.last_skill = None             # 上次提交给 ComfyUI 的渠道（判要不要 /free）
        self.same_run = 0                  # 同渠道已连续提交的张数（连画 N 张后 /free）
        self.total_run = 0                 # 自上次重启以来**总共**提交的张数（不分渠道，见 COMFY_RELEASE_AFTER_TOTAL）
        self.last_restart_try = 0.0        # 上次**尝试**重启 ComfyUI 的时刻（防抖）

    def depth(self):
        """这条通道还有几个在等 / 在跑。"""
        return len(self.queue) + len(self.running)


_COMFY = _Channel("comfy", workers=1, local=True)
# 3060 远程算力通道：不抢本机显卡、不进 comfy_gate、不触发本机重启/释放。
# 名额独立（max_queue / max_inflight 不跟本地时段表走），状态里单独一栏。
_GPU3060 = _Channel("gpu3060", workers=1, local=False,
                    max_queue=REMOTE_3060_MAX_QUEUE,
                    max_inflight=REMOTE_3060_MAX_INFLIGHT)
_NAI = _Channel("nai", workers=NAI_CONCURRENCY, local=False,
                max_queue=NAI_MAX_QUEUE, max_inflight=NAI_MAX_INFLIGHT)

# 最近跑完（含失败）的几张图，按会话可查——给模型回答「刚才那张画好没有」用。
# 有界、进程内、重启即空：它只是一条**回执**，不是账本，不需要落盘。
# 两条通道共用（模型关心的是「这个会话的图出没出」，跟哪条通道无关）。
_RECENT_MAX = 30
_recent = collections.deque(maxlen=_RECENT_MAX)


def _channel_of(skill):
    """这个 skill 该进哪条通道。NAI 的两个渠道名走云端，其余全归本地。"""
    return _NAI if skill in NAI_SKILLS else _COMFY


def _channels():
    """全部任务通道（含 3060 远程算力通道）。"""
    return (_COMFY, _NAI, _GPU3060)


def _remote_route_ready():
    """返回 (连接就绪, 3060 允许接单)。只读本地缓存，零网络请求。"""
    client = remote_3060.get_client()
    st = client.node_status()
    return client.is_ready(), bool(st.get("can_accept"))


def _local_gpu_busy():
    """本机显卡是否忙（跨进程口径）。

    agent.py 与 app.qq_bot 各有独立的内存队列 _COMFY，只查 _COMFY.depth()
    会漏掉另一个进程正在 ComfyUI 跑图/排队的情况：本进程以为本机闲，把白名单
    任务塞进本地，进跨进程 comfy_gate 才发现前面排着别的进程好几张图。
    comfy_gate.pending_total() 统计所有存活进程的待跑计数，holder() 覆盖已占锁
    但 pending 计数以外的间隙。
    """
    return (_COMFY.depth() > 0
            or comfy_gate.pending_total() > 0
            or comfy_gate.holder() is not None)


def _route_channel(skill, workflow=None, i2i_src=None, nai_i2i=None,
                   priority=False):
    """enqueue 的选路入口：NAI 不变；_COMFY 白名单轻图在本地忙时派给 3060。"""
    base = _channel_of(skill)
    if base is not _COMFY or not REMOTE_3060_ENABLED or not REMOTE_3060_TOKEN:
        return base
    local_busy = _local_gpu_busy()
    if not local_busy:
        return base
    ready, can_accept = _remote_route_ready()
    if dispatch_3060.should_route_remote(
            skill=skill, enabled=REMOTE_3060_ENABLED,
            token=REMOTE_3060_TOKEN, allowed_skills=REMOTE_3060_SKILLS,
            local_busy=local_busy, remote_ready=ready,
            remote_can_accept=can_accept, remote_depth=_GPU3060.depth(),
            remote_max_queue=_GPU3060.max_queue, workflow=workflow,
            i2i_src=i2i_src, nai_i2i=nai_i2i, priority=priority):
        return _GPU3060
    return base


def _channel_of_job(job):
    """任务所属通道。

    `job.chan` 是入队时定的；测试里手搓的 Job 没带，就按 skill 反推——这样
    `_finish` 对两条通道是同一份代码，不用调用方再传一遍。
    """
    return getattr(job, "chan", None) or _channel_of(getattr(job, "skill", None))


def _order(job):
    """队列排序键：先普通渠道（按全局号先后），再重渠道（按全局号先后）。

    排的是「出队顺序」，在**取出时**才排序（见 _take_nowait），所以入队顺序
    不丢——后入队的普通任务能插到先入队的 qwen 前面，这正是用户要的
    「有其他渠道生成的时候 qwen 必须最后自动顺位到后面」。

    四个字段：① 权重是不是默认值（False=普通，排前面）；② 权重（都非默认时
    小的先）；③ 全局号 gseq——同档内按闸门 FIFO 次序取，保证本地队首就是
    全局队首，避免重启恢复混排后抽到非队首、卡在等锁上；④ 本地入队序号 seq
    兜底（gseq 相同或还没领到号时按先进先出）。故意不用 `job.weight != 1` 而用
    `job.weight > 1`：万一以后出现权重 0（更优先），它也该排在最前面，
    而不是被当成「非默认」。gseq 还没领到号的单（NAI 云端 / 测试替身）用
    `_GSEQ_LAST` 兜底排末尾，不会拿 0 插到最前面。
    """
    gseq = getattr(job, "gseq", 0) or _GSEQ_LAST
    return (job.weight > 1, job.weight, gseq, job.seq)


def _heavy_ahead(chan=None):
    """这条通道里已经在等或正在跑的重渠道有几张（含正在跑的）。"""
    chan = chan or _COMFY
    return sum(1 for j in chan.queue if j.weight > 1) \
        + sum(1 for j in chan.running if j.weight > 1)


class Job:
    """一次生图任务。

    QQ 侧提交完即返回（图由 worker 直接发回原会话）；网页侧用 wait() 阻塞
    等结果——注意等的是「排队 + 出图」全程，排队时间不由我们控制。
    """

    def __init__(self, target, target_id, workflow, skill=None, weight=1, seq=0,
                 nai_i2i=None, tag=None, prompt=None, intent=None, seed=None,
                 chan=None, landscape=False, quiet=False, batch=None,
                 out_dir=None, comfy_down=False, reply_to="", at_user=None,
                 i2i_src=None, i2i_name="", anima_draw=None, lock_key=None,
                 owner=""):
        self.target = target
        self.target_id = target_id
        # 归属（2026-12-10 用户拍板「我需要知道归属，不然会出大问题」）：
        # QQ 侧恒为空（target/target_id 已经够定位到具体人），**网页侧才是
        # 这个字段的全部意义**——跑图台 / 工作台的任务 target 是 "web"、
        # 没有 QQ 号，不记 owner 的话状态页只能显示「网页」，等于无主。
        # 值就是 routes 那层的 `job["owner"]`（真人是 QQ 号，未登录是
        # `guest_xxxx`）。只用于**展示与排查**，不参与限流/排队任何判断。
        self.owner = str(owner or "")
        # 限流名额的键（2026-11-24）。群聊里是 `(group, "群号:用户号")`，
        # 私聊/网页就是 `(target, target_id)`。**必须入队时算好存下来**：
        # 出队（`_finish`）要在 worker 线程里减回去，那时候 qq_api 的线程
        # 本地变量早不是本轮了，现算会取不到说话人 → 减错锁 → 名额永久泄漏。
        # None = 手工构造的 Job（测试），按 `_key(target, target_id)` 现算。
        self.lock_key = lock_key
        self.workflow = workflow
        # 生图渠道：决定进哪条通道（见 _channel_of）、要不要先 /free、权重多少
        self.skill = skill
        # 所属通道（enqueue 时定）。手工构造的 Job 这里是 None，_channel_of_job
        # 会按 skill 反推——测试里那一堆 Job(...) 不用改。
        self.chan = chan
        # 3060 远程算力通道字段：remote_node='3060' 表示这张图交给了 3060 跑。
        self.remote_node = ""
        self.remote_state = ""
        self.remote_task_id = ""
        self.remote_retried = False
        self._per_session_key = None
        # 这张图的种子（提交那一刻就定死，见 generate_image._resolve_seed）。
        # **必须在入队时快照**：worker 线程拿不到工作流里那个数（seed 已经混在
        # 几十个节点里），而 caption 要贴它、账本要存它，两处都得用同一个值。
        # None = 这次没带种子（老调用方 / NAI 那种云端图），caption 上就不写。
        self.seed = seed
        # 这次提交的「意图指纹」——模型给的原始 prompt + skill + lora（见
        # generate_image._intent_key）。用来识别「同一件事被提交了两遍」。
        # 不能拿 workflow 当指纹：那里面填进了随机 seed，两次一模一样的
        # 请求也会算出两个不同的值。
        self.intent = intent or ""
        # 模型写的那段原始提示词（**替换进工作流之前的**）。图发出去之后要连
        # 编号一起记进账本，否则以后查编号只能查到空——工作流里那份是给
        # ComfyUI 的，含固定前缀和一堆节点，不适合当「这是什么图」的答案。
        self.prompt = prompt or ""
        self.weight = weight        # 队列权重（默认 1 = 普通；qwen 是 5）
        self.seq = seq              # 入队序号，同权重的按它先进先出
        # 全局单调号（2026-12-05 方案 A）：跨进程 FIFO 的排队依据；ticket 是
        # 入队即登记好的全局票路径。NAI 云端通道不进闸门，两个都留空。
        self.gseq = 0
        self.ticket = ""
        self.created = time.time()  # 入队时刻：状态后台用它算「已等 N 秒」
        # 真正开跑的时刻（process 一进来就打）。只用来算「这张画了多久」——
        # 从 created 算会把排队时间也算进去，排在第 5 位的那张看着像画了十分钟。
        self.started = None
        # 这张图的编号（形如 HT-20261001-074112-384）。发图时当 caption 贴在
        # 图片上，群友引用那条消息时编号会跟着引用回到模型眼前
        # （见 app/features/image/log.py）。
        # **在入队这一刻定下来**：worker 发图要用它，之后写账本也要用它，两处
        # 必须是同一个值。传 tag 只给测试固定编号用。
        self.tag = tag or image_log.new_tag()
        # 存档真名（2026-12-12）：`tag` 会在入队之后被调用方**改名**——moss 台
        # 把它改成「任务名#页号」好让单页终止认得（见 moss_api._draw）。而
        # `queue_store` 的文件是用**入队那一刻**的 tag 命名的。收尾若拿改名后的
        # tag 去删，删的是个不存在的文件，真档原地留下——下次重启就被当成
        # 没跑完的单再画一遍（2026-12-12 群聊「情书撒了一地」被重跑 3 次即此）。
        # 所以入队时把原始编号单独存一份，删档一律认它（见 `_ledger_done`）。
        self.store_tag = self.tag
        # NAI 图生图的入队时快照：{"image": 纯base64, "strength": 重绘强度}。
        # 必须快照——worker 线程读不到 qq_api 线程本地的「本轮引用图」。
        self.nai_i2i = nai_i2i
        # 横屏（2026-10-07）：入队时快照的「本轮原话说了横屏/横版/横图」。
        # 跟上面 nai_i2i 是**同一个理由**：`process()` 跑在常驻的 image-worker
        # 线程里，而 qq_api 的上下文是 threading.local()、只在 qq_bot 的会话
        # 线程绑过 → worker 里读 `current_turn_text()` 恒为 None。
        # （2026-10-07 实测：主线程绑 'silver 横屏 一个女孩'，子线程读出 None。
        #   教训：判据一律在入队线程算，别在 worker 里现读。）
        self.landscape = bool(landscape)
        # 出图后把图挂回「点单那条消息」（2026-10-30，用户要的「引用 + @」）：
        # `reply_to` 是消息 id，`at_user` 是点单人的 QQ 号（只有群里 @）。
        # **必须在入队时快照**，理由和上面 landscape 一模一样：worker 线程里
        # `qq_api.current_message_id()` 恒为 ""，现读等于没带。
        self.reply_to = str(reply_to or "")
        self.at_user = at_user
        # 静默出图（2026-10-16，扮演态配图专用）：worker **只把图跑出来、不投递**，
        # 失败也不刷话术——投递由调用方 `persona.draw` 拿到文件名后自己发。
        # 聊天里每轮一张图，图后面跟一行「HT-xxxx · 480x720 · _persona_fast ·
        # seed …」，或者冷不丁来一句「这张没画出来」，都比不画还糟。
        # 只有 app/persona.py 的 draw() 会传它；别的调用方一律走默认的完整回执。
        self.quiet = bool(quiet)
        # 批量来源（2026-10-18，漫画工作台）：只影响一件事——全局累计重启的阈值
        # 走 `COMFY_RELEASE_AFTER_COMIC`（一本 10 格按全局 2 张一重启，等于白等
        # 3~5 分钟冷启动）。None = 普通单张，行为与从前完全一致。
        self.batch = batch or None
        # 输出目录（2026-10-18）：`output/<它>/<渠道>/xxx.png`。空串 = 按 target
        # 自动推断（群/私聊/生图页，见 app/comfy_out.py）。只有漫画工作台会显式
        # 传——任务号只有它在入队那一刻知道。
        self.out_dir = out_dir or ""
        # 入队那一刻 ComfyUI 不在线（2026-10-19）：多半是它正在重启。**这单照样
        # 收**——worker 在提交前会等它回来（见 `SUBMIT_PROBE_GAP`）。这个标记只
        # 影响一件事：回执不能再说「正在画了」，得说「正在重启，回来就画」。
        # 默认 False：网页端和漫画台不吃这条（漫画台自己会先 wait_comfy_up）。
        self.comfy_down = bool(comfy_down)
        # 垫图的源图字节与工作流里的占位名（2026-10-31 用户拍板）。
        #
        # 为什么不在入队前传：`/upload/image` 要求 ComfyUI 在线，而上传这一步
        # 在 `generate_image` 里跑，位于**入队之前**——碰不上 worker 那层
        # `wait_comfy_up`。于是 ComfyUI 一进重启窗口，文生图安静地等，垫图却
        # 当场报「源图传不进」，同一台机器两种口径。用户原话：「难道不应该是
        # 垫图到队列，然后等待 ComfyUI 跑起来之后自动跑吗？」
        #
        # 现在的做法：入队时工作流里先填 `i2i_name`（一个占位名），把缩放后的
        # PNG 字节挂在这里；worker 等到 ComfyUI 上线后真正上传，再把占位名
        # 换成它返回的真名（见 `_worker`）。传完立即把 `i2i_src` 置 None 释放。
        self.i2i_src = i2i_src
        self.i2i_name = i2i_name or ""
        # ANIMA 随心配抽卡参数（2026-11-13）：{"models":[m1,m2], "loras":[l1..l5]}。
        # 出图后发图时拼进 caption，让用户看到这次随机抽到了什么画风组合。
        # 默认 None = 普通渠道，行为与从前完全一致。
        self.anima_draw = anima_draw
        self.waits = 0              # 被冷却 / 被插队推回过几次（只为日志）
        self.skill_done = False     # 已经成功跑完一张？决定跑完要不要开冷却
        self.prompt_id = None
        # 真正交给 ComfyUI、它开始加载权重/采样的时刻（2026-12-06 站主要「已跑」
        # 这一列时加）。和 `started` 不是一回事：`started` 是 worker 把任务取走
        # 的时刻，此时可能还在排队等独占锁（等锁几分钟也算进去，那就不是「这
        # 张图画了多久」）。只有这一步才是「开跑」。
        self.comfy_started = None
        self.entry = None           # 出图后的 history entry
        self.error = None           # 失败原因（网页侧 wait 时抛出来）
        # 这张有没有扣过私聊每日额度（generate_image._charge_quota 打的标记）。
        # 只有它为真、且最后**没出图**，_finish 才退还一个名额。默认 False：
        # 网页端和群聊都不扣，测试里手搓的 Job 也不扣。
        self.quota_charged = False
        # 扣的是哪本账："" 没扣 / "free" 每日免费积分（quota）/ "balance" 积分
        # 余额（balance）/ "mixed" 免费+余额混扣。_finish 按具体金额原路退。
        self.quota_source = ""
        self.quota_free_charged = 0
        self.quota_balance_charged = 0
        self.quota_cost = 0
        self.quota_agent_mode = False
        # 任务级中断信号（2026-10-22，漫画台「中断全部」）：由发起方（漫画台的
        # 整本渲染）持有并置位，**不是**请求级那个线程本地事件——漫画台的渲染
        # 跑在自己的后台线程里，从来没有 bind 过 `cancel.local`，靠那个永远
        # 收不到信号。置位后：排队中的由 `cancel_batch()` 直接摘掉；正在跑的
        # 由 `wait_done(abort=...)` 每轮询一次看到，走定向 /interrupt。
        self.cancel = threading.Event()
        self.done = threading.Event()
        # 用户主动终止（2026-11-23，单格「终止」按钮）。和 `cancel` **分工不同**：
        #   · cancel —— 调用方「不等了」，但这一张**还要画完**（_draw 放弃等待
        #     时自己决定要不要连 ComfyUI 一起掐）。漫画台原来就靠这个语义；
        #   · stopped —— 用户就是不要这张了。worker 回到 _finish 之后去
        #     ComfyUI 里定向掐掉它，**绝不投递**，也不允许 `process` 再往下
        #     跑出图那一段——否则「终止了还在画」正是 2026-11-23 的 bug。
        # 默认 False：老调用方（QQ / 网页单张 / 测试）行为一个字节都不变。
        self.stopped = False

    def wait(self, poll=POLL_INTERVAL):
        """等到出图。中途用户点「停止」就放弃等待（图仍在后台跑完）。

        每隔 poll 秒醒一次查中断信号——不能一直阻塞在 Event 上，否则用户点
        了停止要等到出图才有反应。
        """
        while not self.done.wait(poll):
            if self.cancel.is_set() or is_cancelled():
                raise Cancelled("用户中断了等待")
        if self.error is not None:
            raise self.error
        return self.entry


# 无名主（各台自助提交）每次入队的流水号，只给 `_key` 拼唯一尾巴用。
# 用列表装是为了让 `_key` 直接原地 +1，不必再传一个「刚才那个序号」进来。
_LOCAL_SEQ = [0]


def _key(target, target_id, who=""):
    """限流用的会话键：(target, target_id)。

    `target` 为空（`enqueue(None, None, ...)`）时**每次入队都算一个新的主人**
    （2026-11-24 修，与 MAX_INFLIGHT=1 配套）。从前空 target 一律拼成键
    `("", "")`，全机共用一个名额：跑图台、漫画台、MOSS 台提交时都不带会话，
    于是一张漫画正在画，跑图台点发送就被判成「你已经有一张在画了」；
    用户看到的是 5174 闲着自己点不动图，排队中/失败来回跳。
    名额的**本意**是「一个人别一口气推一堆」，而机器自己排的活没有「人」可言，
    真正的总闸是 `max_queue` / `max_heavy`，那两条不受影响。

    `who` 是本轮说话的 QQ 号，**只有群聊要传**（2026-11-24）：群聊里
    `target_id` 是群号，全群共用一把锁，于是「A 在画图，B 就被拒」——
    实测群里一分钟内连着挡掉两个人。私聊的 `target_id` 本来就是用户号，
    一人一把锁，所以 `who` 传了也不拼（私聊里 target_id 已经唯一）。

    拼的是 `群号:用户号` 而不是换个 key 类型：`per_session` 的 key 一直是
    二元组，出队（`_finish`）要用同一个字符串原样减回去，拼进 target_id
    那一格最省事，也方便日志里直接看出「哪个群的谁」。

    拼出来的值**只给限流用**：`job.target_id` 保持原样，发图还发到群里
    （见 `_send_image`）。
    """
    tid = str(target_id or "")
    if who and str(target) == "group":
        tid = "%s:%s" % (tid, who)
    elif not str(target or ""):
        # 无名主：拿流水号当唯一尾巴（`_LOCAL_SEQ`，只增不减）。每次入队
        # 都不同，所以既不跟真实会话键撞、也不会被上一张占着。
        tid = "#%d" % _LOCAL_SEQ[0]
    return (str(target or ""), tid)


def _job_key(job):
    """这张图占的是哪个名额。入队时存进 `Job.lock_key`，出队/中断按原样减回去。

    手工构造的 Job（测试里那一堆 `Job(...)`）没有 lock_key，退回按
    `(target, target_id)` 现算——它们本来也不带说话人。
    """
    key = getattr(job, "lock_key", None)
    return key if key is not None else _key(job.target, job.target_id)


def _person_key(target, target_id, who=""):
    """名额统计用的「自然人键」：跨进程、跨 QQ/网页入口合并同一个人。

    旧 `_key` 按 `(target, target_id)` 分键，同一个号从 QQ 私聊进来记成
    `private.号`、从网页进来记成 `web.号`；QQ 进程和 5174 进程又各有一本
    内存账，互不通气，于是一人能在两边各排满一份。名额闸要按「人」合并，
    这里把同一自然人归一：

      · `group`：`群号:说话人号`——群里每人一个名额，不合并；
      · `private` / `web` 纯号：`person.号`，两条入口并成一人；
      · 网页访客 `guest_<id>`：`guest.<id>`；
      · target 空（无名主 / 漫画台 / moss 自助）：`anon.#seq`，各自独立。
    """
    t = str(target or "")
    tid = str(target_id or "")
    if not t:
        # 复用 lock_key / 调用方已经算好的 `#seq`；只有 enqueue 新单、target_id
        # 也为空时才现取全局序号。别在这里重新取 `_LOCAL_SEQ`——内存里旧 job
        # 存的是当时的尾号，重取会把所有匿名主并成同一个键。
        if not tid:
            tid = "#%d" % _LOCAL_SEQ[0]
        return ("anon", tid)
    if t == "group":
        if who:
            tid = "%s:%s" % (tid, who)
        return ("group", tid)
    if tid.startswith("guest_"):
        return ("guest", tid[len("guest_"):])
    return ("person", tid)


def _person_of_job(job):
    """这张图占的是哪个人的名额。

    `lock_key` 存的是旧 `(target, tid)` 二元组（存档/发图兼容不动）；手工
    构造的 Job（测试）没有 lock_key，退回按 target/target_id 现算。
    """
    lk = getattr(job, "lock_key", None)
    if lk and len(lk) >= 2:
        return _person_key(lk[0], lk[1])
    return _person_key(getattr(job, "target", ""),
                       getattr(job, "target_id", ""))


def _ledger_person_key(rec):
    """从落盘台账记录反推人键。

    processing 记录带 `lock_key`；webjobs 台账按 `owner`（qq 号或
    `guest_<id>`）记人。两边都对不齐时退回 target/target_id。
    """
    lk = rec.get("lock_key")
    if lk and len(lk) >= 2:
        return _person_key(lk[0], lk[1])
    owner = str(rec.get("owner") or "")
    if owner:
        return _person_key("web", owner)
    return _person_key(rec.get("target"), rec.get("target_id"))


def _ledger_inflight_person(person, live_tags):
    """跨进程落盘台账里，属于这个人、且不在本进程内存 live_tags 里的在途单数。

    两个进程各写各的 processing 目录，webjobs 是网页台账单，扫三层合并。
    本进程内存里的单盘上也有一份存档，按 tag 排除避免重复计。只有「活的外部
    进程」占的单才计入；崩溃 / 被杀留下的死 pid 孤儿档不算在途（否则图早跑完
    了，新需求还被误判排满）。坏文件一律跳过——台账只是保险，不能反过来把
    出图搞挂。
    """
    try:
        from app.features.image import queue_store
    except Exception:
        return 0
    n = 0
    for proc in ("qq", "web", "webjobs"):
        try:
            for rec in queue_store.load_all(proc=proc):
                tag = str(rec.get("tag") or "")
                if tag and tag in live_tags:
                    continue
                if not other_process_alive(rec.get("pid")):
                    continue
                if _ledger_person_key(rec) == person:
                    n += 1
        except Exception:
            continue
    return n


def _recent_key(rec):
    """`_recent` 里一条记录占的是哪个名额。

    新记录带 `lock`（入队时算好的那条）；老记录（进程重启前写进去的）没有，
    退回按 target/target_id 现算——它们本来就是群号，只影响升级那一刻的
    历史，不影响之后按人算。
    """
    lock = rec.get("lock")
    if lock is not None:
        return lock
    return _key(rec.get("target"), rec.get("target_id"))


def inflight_count(target, target_id, who=""):
    """这个会话还有几张在途（含排队中）——**两条通道一起算**。

    模型看到的是「这个人还有几张图在路上」，跟他点的是本地还是云端无关：
    上面那句「对方说没收到图时先想这几张」（见 agents.private_quota_line）
    数漏一张就会让它把「在跑的 NAI 图」当成没画过，再提交一遍。

    `who` 同 `_key`（2026-11-24）：群聊按人算名额，问「这个人」就得带上他
    的号，否则数出来的是整个群的。

    空 target 在这里一律按 0 算（2026-11-24）：无名主的键是每次入队现生成的
    `("", "#N")`，事后拿 `("", "")` 去问一个都对不上，会永远数出 0 张。
    各台自助提交本来就该由 `max_queue` / `max_heavy` 管，不归这条。
    """
    if not str(target or ""):
        return 0
    pkey = _person_key(target, target_id, who)
    with _lock:
        return sum(c.per_session.get(pkey, 0) for c in _channels())


def queue_depth():
    """两条通道加起来还有几个在等 / 在跑（总量，供测试与状态页用）。"""
    with _lock:
        return sum(c.depth() for c in _channels())


def queue_view(tag):
    """这个编号的任务此刻在队列里的哪一段：'running' / 'queued' / ''（不在）。

    给**前端说人话**用（2026-11-23 用户：「到底有没有任务在跑都不去探」）：
    「排队中」和「画图中」是两件不同的事，混着说等于什么都没说。所以入队
    时把编号顺手记在 job 上，前端拿它来问自己那一条现在到哪一步了。

    `tag` 是 Job.tag（生图页的 GP-xxx、moss 的页编号用 SKILL+seed 之类由
    调用方自己拼）。查不到返回 ''——调用方据此判断「这个任务已经不在这套
    队列里了」，而不是猜。
    """
    tag = str(tag or "")
    if not tag:
        return ""
    with _lock:
        for chan in _channels():
            for job in chan.running:
                if getattr(job, "tag", "") == tag:
                    return "running"
        for chan in _channels():
            for job in chan.queue:
                if getattr(job, "tag", "") == tag:
                    return "queued"
    return ""


def cancel_tag(tag, reason="用户中断了这张"):
    """摘掉/打断**某一个**编号的任务（单个格子的「终止」）。

    和 `cancel_batch` 的差别只在范围：那个按批次（整本漫画）一刀切，这个只认
    一个编号，别的图一张都不动——用户要的是「这一格我不要了」，不是「全停」。

    三件事与 `cancel_batch` 一致，少一件就停不干净：
      1. 排队中的从队列摘掉（否则名额还占着，重画会被自己劝退）；
      2. per_session 减回去；
      3. 正在跑的那张置位 `job.cancel`，由 worker 的 `wait_done` 走**定向**
         /interrupt（不带 prompt_id 的全局中断会劈掉 QQ 正在画的图）。

    返回 True = 命中了（排队中已摘 or 正在跑已置位），False = 队列里没有它
    （多半已经跑完了，或者根本没入队过）。

    命中的那一张会置上 `job.stopped`（不只是 cancel）：见 Job.stopped 那段，
    两者语义不同——这个是「不要了」，worker 会真去掐 ComfyUI 里的它。
    """
    hit_job = None
    running = False
    with _lock:
        for chan in _channels():
            for job in list(chan.running):
                if getattr(job, "tag", "") == tag:
                    hit_job, running = job, True
                    break
            if hit_job:
                break
        if hit_job is None:
            for chan in _channels():
                keep = collections.deque()
                for job in chan.queue:
                    if hit_job is None and getattr(job, "tag", "") == tag:
                        hit_job = job
                        continue
                    keep.append(job)
                if len(keep) != len(chan.queue):
                    chan.queue = keep
                    pkey = _person_of_job(hit_job)
                    n = chan.per_session.get(pkey, 0) - 1
                    if n > 0:
                        chan.per_session[pkey] = n
                    else:
                        chan.per_session.pop(pkey, None)
                    break
    if hit_job is None:
        return False
    hit_job.stopped = True
    if running:
        hit_job.cancel.set()
    else:
        hit_job.error = Cancelled(reason)
        _release_queued_slot(hit_job)
        hit_job.done.set()
    log.info("中断单个任务：%s（%s %s）", tag, "正在跑" if running else "排队中",
             hit_job.skill or "?")
    return True


def _release_queued_slot(job):
    """排队中就被摘掉的任务：把「在途名额 / 全局票 / 两份账本」还清。

    被摘掉的这张**永远不会走到 `_finish`**（worker 根本没取到它），而那三样
    都是入队时加上的：不还清的话，跨进程待跑计数只增不减（别人永远看到
    「前面还有 N 张」）、全局票占着号位、排队存档留在盘上——最后一条正是
    「重启后把取消过的单又画一遍」的来源。口径与 `_finish` 完全一致。
    """
    try:
        chan = _channel_of_job(job)
        if chan.local and not getattr(job, "_pending_counted", False):
            job._pending_counted = True
            comfy_gate.release_pending(
                1, getattr(job, "_pending_src", "") or _src_bucket())
        if getattr(job, "ticket", ""):
            comfy_gate.drop_ticket(job.ticket)
            job.ticket = ""
        _ledger_done(job)
    except Exception:
        log.warning("摘掉排队任务后清账失败：%s", getattr(job, "tag", ""),
                    exc_info=True)


def cancel_batch(batch="comic", reason="用户中断了整批渲染"):
    """把这个批次**排队中**的任务全部摘掉并置成中断，返回摘掉的数量。

    只给漫画台的「中断全部」用（2026-10-22 用户要的：点了就停，改完参数再跑）。
    两件事必须一起做，少一件都会留下后患：

      1. **从队列里摘掉**——只置标志位的话 worker 取到还会跳过，但队列名额和
         「前面还有 N 张」还挂着，用户改完参数重跑会被自己刚才那批劝退
         （enqueue 的 max_queue / max_inflight 检查）；
      2. **per_session 减回去**——那个计数就是「这个人还有几张在途」，摘了不
         退等于永久少一张额度。

    ⚠️ **正在跑的那一张不在队列里**（worker 已经 take 进 `chan.running`），
    这里摘不到，得由调用方用 `running_batch()` 找出来单独打断。
    """
    hit = []
    with _lock:
        for chan in _channels():
            keep = collections.deque()
            for job in chan.queue:
                if (job.batch or None) == batch:
                    hit.append((chan, job))
                else:
                    keep.append(job)
            if len(keep) != len(chan.queue):
                chan.queue = keep
        for chan, job in hit:
            pkey = _person_of_job(job)
            n = chan.per_session.get(pkey, 0) - 1
            if n > 0:
                chan.per_session[pkey] = n
            else:
                chan.per_session.pop(pkey, None)
    for _chan, job in hit:
        if getattr(job, "ticket", ""):
            comfy_gate.drop_ticket(job.ticket)
            job.ticket = ""
        job.error = Cancelled(reason)
        job.done.set()
        log.info("中断：从队列摘掉一张（%s %s）", job.skill or "?", job.tag or "")
    return len(hit)


def running_batch(batch="comic"):
    """这个批次**正在跑**的任务（worker 已取走、正在等 ComfyUI 出图）。

    中断接口靠它找出现在画到哪一张。本地通道是串行的，最多一张；NAI 那条是
    两个 worker，所以返回列表而不是单个。
    """
    with _lock:
        return [job for chan in _channels() for job in chan.running
                if (job.batch or None) == batch]


def nai_depth():
    """NAI 通道现在有几张在跑 / 在排（给状态栏用的本地事实）。

    ComfyUI 的排队数靠 /queue 探测（comfy_status），NAI 是云端请求，
    ComfyUI 那边根本看不见——机器人想知道「NAI 画完没有」只能看这里。
    并发是 `NAI_CONCURRENCY`（默认 2），所以 running 可能是 0/1/2。
    横竖两个渠道一起算：问的是「NAI 忙不忙」，跟出的是横是竖无关。
    """
    with _lock:
        return len(_NAI.running), len(_NAI.queue)


def recent_outcomes(target, target_id, limit=3, who=""):
    """本会话最近 limit 张图的结局（旧的在前，最新的在后）。

    只认「本会话」的：别的群/私聊画了什么跟当前对话无关，混进来只会让模型
    串台。target 为 None（网页侧）时没有会话概念，返回空。
    """
    if target is None:
        return []
    key = _key(target, target_id, who)
    with _lock:
        picked = [r for r in _recent
                  if _recent_key(r) == key]
    if limit and limit > 0:
        picked = picked[-limit:]
    return picked


def _inflight_of(target, target_id, limit=3, who=""):
    """本会话**还没出图**的任务（正在跑 + 排队中），按入队顺序，旧的在前。

    回执原先只报「已经跑完的」，模型于是分不清「刚提交、还在跑」和「早就
    跑完」——它会把上一条已完成当成对方刚发的那张。把在途任务也报出来，
    「这张到底提交过没有」就从推理题变成看得见的事实。
    """
    key = _key(target, target_id, who)
    with _lock:
        items = [(j, "排队中") for c in _channels() for j in c.queue
                 if _job_key(j) == key]
        for c in _channels():
            items += [(j, "正在跑") for j in c.running
                      if _job_key(j) == key]
    # 按**入队时刻**排，不按 seq：seq 是每条通道各自发号的，跨通道没有可比性。
    items.sort(key=lambda pair: pair[0].created)
    if limit and limit > 0:
        items = items[-limit:]
    return items


def recent_line(target, target_id, limit=3, who=""):
    """把「已完成」和「还没出图」渲染成一段给模型看；两者都没有就返回空串。

    为什么需要它（2026-09-29 用户提）：图由 worker 直接发回会话，模型在
    enqueue 拿到「已经排上队了」之后就**再也收不到任何回执**——它不知道图
    出没出，于是老说「我再帮你跑一张」。这段就是那条回执，跟着 extra_context
    每轮现取现用（出流即弃，不写回 history）。

    ⚠️ 2026-09-29 二次修（用户报「AI 会撒谎，不知道前面的生图需求完成没有」）。
    原版只说「最近 3 条已出图」，**不带时间、不带在途任务**：模型会把上一条的
    成功读成「对方刚发的那张也成了」；结尾那句「别再问『要不要重画』」更糟——
    对方说「我没看到」时它反而不敢重画，只会让人「往上翻」。实测当天 130 条
    声称出图的回复里 **32 条整轮没调过 generate_image**。现在三处改动：
    ① 每条带完成时刻；② 在途任务单列一段；③ 明说「没列出来的 = 还没提交」，
    并把「对方说没看到」的正确动作写清楚。
    """
    if target is None:
        return ""
    done = recent_outcomes(target, target_id, limit, who)
    doing = _inflight_of(target, target_id, limit, who)
    if not done and not doing:
        return ""
    lines = ["[最近生图]（只列你在这个会话提交过的，按提交先后，最新在后）"]
    if done:
        bits = []
        for i, r in enumerate(done, 1):
            when = time.strftime("%H:%M", time.localtime(r.get("ts") or 0))
            skill = r["skill"] or "默认"
            if r["ok"]:
                bits.append("%d) %s 已出图（%s）" % (i, when, skill))
            else:
                why = r["err"]
                bits.append("%d) %s 失败（%s%s）"
                            % (i, when, skill, ("：" + why) if why else ""))
        lines.append("已完成：" + "；".join(bits))
    if doing:
        bits = []
        for i, (j, state) in enumerate(doing, len(done) + 1):
            when = time.strftime("%H:%M", time.localtime(j.created))
            bits.append("%d) %s 提交（%s），%s"
                        % (i, when, j.skill or "默认", state))
        lines.append("**还没出图**：" + "；".join(bits))
    lines.append(
        "以上是你真的提交过的。对方贴了新 prompt 但这上面没多出新条目 = 这张"
        "还没提交，别说「出了/发了」；对方说没看到就是真没出图，直接重跑一张，"
        "别让他自己往上翻。")
    return "\n".join(lines)


# 守卫判「模型是不是在空口承诺」时，多久以内出过图还算「它没瞎说」。
RECENT_DONE_WINDOW = 900.0


def recent_activity(target, target_id, within=RECENT_DONE_WINDOW, who=""):
    """本会话「还在跑 + 刚出图」的条数。给 agent 的生图空头承诺守卫用。

    那道守卫的判据是「**这一轮**没调 generate_image 却声称在画图」，而
    「这一轮」是 run 级的（见 agent._IMAGE_CLAIM_NUDGE 上方那段注释）。QQ
    路径下提交完立刻返回（generate_image._generate_image），所以「上一轮提交、
    这一轮汇报进度」本来就是常态——不查队列的话，如实汇报会被判成空头承诺
    退回重来，而 nudge 里那句「那张图根本不存在」会让模型真的再提交一遍。

    实测（2026-10-01 08:13，logs/qq_bot.log）：模型说「上一张三档（hd_3）还在
    跑 出图时间本来就比二档长不少」，被判成空头承诺；下一轮它真的又调了一次
    generate_image，队列里多出一张 hd_3。
    """
    if target is None:
        return 0
    key = _key(target, target_id, who)
    now = time.time()
    with _lock:
        n = sum(1 for c in _channels()
                for j in list(c.queue) + c.running
                if _job_key(j) == key)
        n += sum(1 for r in _recent
                 if _recent_key(r) == key
                 and now - (r.get("ts") or 0.0) <= within)
    return n


def find_pending_duplicate(target, target_id, intent, who=""):
    """本会话里「还没出图、意图又完全一样」的任务；没有就返回 None。

    只认**在途**的（排队中 / 正在跑）：已经出过图的那张，对方看过之后再点一次
    同样的是有意为之——实测 2026-10-01 08:18 有人明确说「三档同一份词条原样
    重跑一张 你看看这次细节对不对」，把这种情况当重复拦下等于把正常需求堵死。
    在途的才算重复：对方什么都还没看到。
    """
    if target is None or not intent:
        return None
    key = _key(target, target_id, who)
    with _lock:
        for c in _channels():
            for j in list(c.queue) + c.running:
                if _job_key(j) == key and j.intent == intent:
                    return j
    return None


def _src_bucket(job=None):
    """这张图算哪一栏：`qq`（QQ 机器人进程）或 `web`（网页进程）。

    2026-11-29 用户拍板按**进程**分，不按 target 分：跑图台 / 漫画台 / moss /
    群友全在网页进程里，归网页；QQ 机器人的图全在 bot 进程里，归 QQ。
    所以判据只有一个 —— 本进程是谁（`comfy_gate.proc_src()`）。这也和跨进程
    计数文件天然一致：每进程只写自己那一栏。
    """
    return comfy_gate.proc_src()


_ZERO_SPLIT = {"qq": 0, "web": 0, "unknown": 0}


def _ahead_parts(job):
    """`ahead` 的两个来源：本进程队列位置 `mine` + 别的进程压着的 `others`。

    返回 `(mine, others_split)`；这个 job 根本不属于这条队列（已终结 / 手搓）
    返回 None。`others_split` 已经是 {"qq", "web", "unknown"}。
    """
    chan = _channel_of_job(job)
    in_running = False
    mine = 0
    with _lock:
        if job not in chan.queue:
            in_running = job in chan.running
            if not in_running:
                return None
            mine = 0
        else:
            order = sorted(chan.queue, key=_order)
            mine = order.index(job) + len(chan.running)
    if not chan.local:
        return (0 if in_running else mine, dict(_ZERO_SPLIT))
    if in_running:
        # 取走了不等于开画了：锁在别的进程手里时，前面还是别人那几张。
        others = (comfy_gate.pending_others_split()
                  if comfy_gate.busy_others() else dict(_ZERO_SPLIT))
        return (0, others)
    return (mine, comfy_gate.pending_others_split())


def _split_of_parts(mine, others):
    """把「本进程位置 + 别人按来源」拼成报给对方的三栏。

    本进程这几张全算自己这一栏（见 `_src_bucket` 的口径）；`unknown` 只进
    总数、不分栏——那是老格式文件，猜一边就是假数字。
    """
    src = comfy_gate.proc_src()
    qq = others.get("qq", 0) + (mine if src == "qq" else 0)
    web = others.get("web", 0) + (mine if src == "web" else 0)
    unknown = others.get("unknown", 0)
    return {"total": qq + web + unknown, "qq": qq, "web": web,
            "unknown": unknown}


def ahead_split(job):
    """「前面还有几张」按 QQ / 网页拆开（2026-11-29 用户拍板）。

    回执要能说「前面还有 10 张（QQ 10 张，网页 0 张）」，对方据此决定去
    哪边排。`total` 含认不出来源的老格式计数，所以**可能大于 qq + web**——
    调用方发现不等时退回不带拆分的老句式，别硬凑。
    """
    parts = _ahead_parts(job)
    if parts is None:
        return {"total": 0, "qq": 0, "web": 0, "unknown": 0}
    return _split_of_parts(*parts)


def ahead_of(job):
    """这个任务前面还有几张（含正在跑的）。已经开跑就返回 0 附近。

    按**出队顺序**数，不是按入队顺序：后入队的普通任务会插到先入队的 qwen
    前面，模型报给对方的「前面还有 N 张」得跟它实际要等的一致。

    跨进程口径：本进程队列里排在我前面的 + **别的进程**待跑的那几张
    （pending 计数，见 comfy_gate 末尾那一节）。全局号（gseq）只决定闸门
    出队顺序，不参与这里的报数——pending 计数本来就跨两个进程，且能罩住
    票登记失败的兜底路径。

    两条通道仍然分开算：NAI 走云端不抢锁，把本地那几张加进它的队首数字，
    会让模型对一张立刻能开画的图说「前面还有十几张」，比不报还糟。
    """
    parts = _ahead_parts(job)
    if parts is None:
        return 0
    return _split_of_parts(*parts)["total"]


def _ahead_parts_by_tag(tag, skill=""):
    """`ahead_by_tag` 的公共部分，口径与 `_ahead_parts` 完全一致。"""
    tag = str(tag or "")
    if not tag:
        return None
    chan = _NAI if skill in NAI_SKILLS else _COMFY
    running = False
    with _lock:
        for j in chan.running:
            if getattr(j, "tag", "") == tag:
                running = True
                break
        order = sorted(chan.queue, key=_order)
        mine = len(chan.running) + len(order)      # 不在队列里 = 排在最后
        for i, j in enumerate(order):
            if getattr(j, "tag", "") == tag:
                mine = len(chan.running) + i
                break
    if not chan.local:
        return (0 if running else mine, dict(_ZERO_SPLIT))
    if running:
        others = (comfy_gate.pending_others_split()
                  if comfy_gate.busy_others() else dict(_ZERO_SPLIT))
        return (0, others)
    return (mine, comfy_gate.pending_others_split())


def ahead_split_by_tag(tag, skill=""):
    """按编号问「前面还有几张」，拆成 QQ / 网页两栏。查不到编号返回 None。"""
    parts = _ahead_parts_by_tag(tag, skill)
    if parts is None:
        return None
    return _split_of_parts(*parts)


def ahead_by_tag(tag, skill=""):
    """按**编号**问「前面还有几张」（2026-11-27）。

    `ahead_of()` 吃的是 Job 对象，HTTP 层手上只有任务编号（`job["id"]`，
    入队时就是 `tag`），拿不到那个对象。所以这里补一个按编号问的口子，
    三种情况都收在这一处：

      · 已经在跑（在 running 里）        → 0
      · 排在 queue 里                    → 它前面的 + 别的进程压着的
      · 两边都没有（worker 还没取走它）  → 它排在所有现存任务后面，
                                           就等于当前队列总量 + 别人的

    第三种正是工作台最常见的那个阶段：提交成功、状态还是「正在提交」，
    前端据此能说出「前面还有 3 张」而不是一句空的「正在跑」。

    跨进程口径与 `ahead_of()` 一致（2026-11-25 用户原话：「我不在乎前面
    那 3 张是网页端的还是 QQ 端的，我只需要知道一个准确的数」；2026-11-29
    起改为两栏分开报，见 `ahead_split_by_tag`）。
    两条通道仍分开算：NAI 走云端不抢本地锁，把本地那几张加进去会让一张
    立刻能开画的图显示「前面还有十几张」，比不报还糟。

    查不到编号返回 None —— 调用方据此判断「这张不在这套队列里」，不猜。
    """
    sp = ahead_split_by_tag(tag, skill)
    return None if sp is None else sp["total"]

def _src_label(job):
    """队列快照里给这张图标来源（状态页用，2026-11-22）。

    QQ 侧 target 是 group/private；网页端各入口 target 全是 None，只能靠
    入队时自己带的标记区分：moss 漫画的 out_dir 进 `web/moss漫画/`
    （群友的进 `工作台/群友漫画台/moss`）、漫画工作台带 batch="comic"、
    换装/扮演配图 out_dir 就是现成的标签，都没有的（跑图台直出）归「网页」。

    `工作台/` 下的一律标成「工作台·xxx」：2026-11-24 用户把群友的东西全挪进
    工作台之后，状态页上「网页」这个标签已经分不清是谁的任务了。
    """
    if getattr(job, "target", None) in ("group", "private"):
        return "QQ"
    od = str(getattr(job, "out_dir", "") or "")
    if "moss" in od:
        return "moss漫画"
    if getattr(job, "batch", "") == "comic":
        return "漫画台"
    if od:
        tail = od.rstrip("/").split("/")[-1] or "网页"
        parts = [p for p in od.replace("\\", "/").split("/") if p]
        if parts and parts[0] == "工作台":
            return "工作台·" + tail
        return tail
    return "网页"


def snapshot():
    """给状态后台用的队列快照（只读，不改任何状态）。

    返回 {"running": {...}|None, "queued": [ {...} ], "depth": N, "nai": {...}}。
    前三个键还是**本地通道**的老形状（前端 web/status.html 直接读它们，别改），
    "nai" 是云端通道的同构视图（它的 running 是列表——并发 NAI_CONCURRENCY），
    "depth" 是两条通道加起来的。
    每张暴露 target/target_id/skill/weight/已等秒数/前面还有几张/提示词预览
    ——正是「谁在排队、排了多久」这个问题需要的全部字段。

    ⚠️ 不能在持锁时调 ahead_of()——_lock 是普通 Lock（非可重入），
    嵌套获取会直接死锁。位次在这里按出队顺序就地算。
    """
    now = time.time()
    with _lock:
        def _j(job, ahead):
            wf = job.workflow
            # 「这一张到底画了多久」——`age` 是从入队算起的总时长，排队那几
            # 分钟全算在里面，所以状态页只能写出「已等」。真正开跑的时刻是
            # `job.started`（`process()` 拿到 job 的第一件事就打上），两个数
            # 一起给前端，它才能把「排队等」和「正在画」分开写（2026-12-06
            # 站主要求：他要知道这张图实际跑了多久）。
            started = getattr(job, "started", None)
            # 「已跑」只从**ComfyUI 收下这张**算起（采样中才是真的在跑）。
            # 「等锁」那几行 worker 已经接手、但显卡还没轮到它，这段算进
            # 「已等」就行——算进「已跑」会让人觉得一张刚开画的图跑了好久。
            # 老存档 / 恢复回来的单没记 comfy_started，退回 started 兜底。
            if getattr(job, "comfy_started", None):
                ran_from = job.comfy_started
            elif getattr(job, "prompt_id", None):
                ran_from = started
            else:
                ran_from = None
            return {
                "target": job.target,
                "target_id": job.target_id,
                # 归属（2026-12-10）：网页任务（跑图台 / 工作台）的提交人，
                # 真人是 QQ 号、未登录是 `guest_xxxx`；QQ 任务恒为空。
                # 状态页用它把「网页」那一行补成「网页 · 2509355624」，
                # 不然队列里全是无主任务，排查时分不清是谁排的。
                "owner": getattr(job, "owner", "") or "",
                "name": getattr(job, "owner_name", "") or "",
                "skill": job.skill or "",
                "weight": job.weight,
                "age": round(now - job.created, 1),
                # 开跑时刻（epoch，0 = 还在排 / 还没轮到）；`run` 是已跑秒数。
                "started": round(started, 1) if started else 0,
                "run": round(now - ran_from, 1) if ran_from else 0,
                "ahead": ahead,
                "tag": job.tag,
                "src": _src_label(job),
                "prompt": (wf[:60] if isinstance(wf, str) else ""),
                # 全局票号（2026-12-06）：状态页把 QQ / 网页两条本地视图合并成
                # 一条本地卡全局队列时，按它定先后；老格式没号为 0，排末尾。
                "gseq": getattr(job, "gseq", 0) or 0,
                # 交给 ComfyUI 的编号（2026-11-23）。有它才能去 ComfyUI 那边
                # 问「这一张你到底认不认识」，前端据此把「画图中」和「掉队了」
                # 分开——用户报的就是「重启了 ComfyUI，网页还写着画图中」。
                "pid": getattr(job, "prompt_id", None) or "",
                "node": "3060" if _channel_of_job(job) is _GPU3060 else "local",
                "remote_state": getattr(job, "remote_state", "") or "",
            }

        def _view(chan, single):
            order = sorted(chan.queue, key=_order)
            running = [_j(j, 0) for j in chan.running]
            if single:                      # 本地通道：老前端要的是对象或 None
                head = running[0] if running else None
            else:
                head = running
            return {
                "running": head,
                "queued": [_j(j, len(running) + i)
                           for i, j in enumerate(order)],
                "depth": chan.depth(),
            }

        comfy = _view(_COMFY, single=True)
        out = {
            "running": comfy["running"],
            "queued": comfy["queued"],
            "depth": sum(c.depth() for c in _channels()),
            "nai": _view(_NAI, single=False),
            "gpu3060": _view(_GPU3060, single=False),
            # 跨进程待跑（2026-11-25 方案 A）：本进程队列上面的 `depth` 只有自己
            # 那一条，别的进程（QQ 机器人 / 漫画台）压着的张数它看不见。
            # 这两个字段是**新增**的，老字段一个没动——管理页拿不拿都行，
            # 但排查「到底谁在排队」时它是唯一的信息来源。
            "pending_global": comfy_gate.pending_total(),
            "pending_by_pid": comfy_gate.pending_breakdown(),
        }
    return out


def enqueue(target, target_id, workflow, skill=None, nai_i2i=None, prompt=None,
            intent=None, seed=None, resample_fn=None, landscape=None,
            quiet=False, batch=None, out_dir=None, comfy_down=False,
            reply_to=None, at_user=None, i2i_src=None, i2i_name="",
            priority=False, anima_draw=None, web_job="", owner=""):
    """把一张图排进**它该去的那条通道**的队列，返回 (job, reason)。

    prompt 是模型写的那段原始提示词，只用来**出图后记进账本**（编号 → 提示词，
    见 app/features/image/log.py）；生图本身用的是 workflow，这里传不传都不影响出图。

    reason 非 None 表示没接（此时 job 为 None），它是一句可以直接转述给对方
    的话。三种拒收：这条队排太长、这个会话自己排太多、重渠道已经排了太多。

    skill 用来定三件事：进哪条通道（NAI 走云端那条，见 _channel_of）、队列
    权重（`skill_priority`，qwen 排最后）和「换渠道先 /free」的判断
    （见 _maybe_release_for_switch）。
    不传 skill 时的行为与从前完全一致（权重 1、从不主动释放）——老调用方
    不受影响。nai_i2i 只在 NAI 图生图时传（入队时快照的源图 base64 + 强度，
    见 Job.nai_i2i）。intent 是这次请求的意图指纹，只用于查重（见
    find_pending_duplicate），不传就是「不参与查重」。seed 是这张的种子，
    只在**发图那行 caption 和出图后的账本**里用（生图本身用的是 workflow 里
    那个已经填好的数），不传就是没种子、caption 上不多那段。
    quiet=True 是**静默出图**（2026-10-16，扮演态配图专用）：worker 只把图跑出来
    **不发回会话**，失败也不说话——投递由调用方拿到文件名后自己走（见 `Job.quiet`）。

    batch="comic" 是漫画工作台的批量标记（2026-10-18）：只用来放宽「累计满 N 张
    就整机重启」的阈值（见 `COMFY_RELEASE_AFTER_COMIC`），其余行为不变。

    out_dir 是**输出目录**（2026-10-18）：不传就按 target 推（群 / 私聊 / 生图页，
    见 app/comfy_out.py）；漫画工作台传 `web/漫画_<任务号>`，因为它入队时才知道
    任务号。    图会落在 `output/<out_dir>/<渠道>/`，与手动在 ComfyUI 终端跑的图分开。
    """
    # 群聊按人上锁（2026-11-24）：`who` 是本轮说话的 QQ 号，**只在这里取**——
    # 和 reply_to / 横屏同一个道理，worker 线程里 qq_api 的上下文已经不是本轮。
    # 私聊/网页取到的 who 或者为空、或者拼不进去（见 `_key`），行为不变。
    from app.features.qq import api as qq_api
    who = qq_api.current_sender_uin() if str(target) == "group" else ""
    # 无名主（各台自助提交）用流水号当唯一尾巴，见 `_key`。
    _LOCAL_SEQ[0] += 1
    key = _key(target, target_id, who)
    pkey = _person_key(target, target_id, who)
    chan = _route_channel(skill, workflow=workflow, i2i_src=i2i_src,
                          nai_i2i=nai_i2i, priority=priority)
    weight = skill_priority(skill)
    # 横屏（2026-10-07）：判据**只能在这里**算——入队线程就是 qq_bot 的会话
    # 线程，qq_api 的上下文还绑着；等 worker 拿到这个 job 时线程本地变量早就
    # 不是本轮了（见 Job.landscape 那段）。所以先拍板、存进 job。
    # landscape=None = 按本轮原话自动判（QQ 侧那两个调用方走这条）；显式
    # True/False 留给确认闸——它是在**下一条消息**（「好」）里重入队的，
    # 那时候的原话里根本没有「横屏」这个词，只能靠当初快照的值。
    if landscape is None:
        landscape = turn_is_landscape()
    # 引用 / @（2026-10-30）：同一套规矩——判据只能在入队线程算，worker 里
    # qq_api 的上下文早不是本轮了（见 Job.reply_to）。不传 = 自动取本轮那条
    # 点单消息；显式传 = 确认闸那种「下一条消息（「好」）里重入队」的场景，
    # 必须用它当初快照的值，不然引用的是那句「好」。
    if reply_to is None:
        from app.features.qq import api as qq_api
        reply_to = qq_api.current_message_id()
        if at_user is None and target == "group":
            at_user = qq_api.current_sender_uin()
    with _lock:
        depth = chan.depth()
        if depth >= chan.max_queue:
            return None, ("现在排队的人太多了（前面还有 %d 张），这一张先不画。"
                          "别跟对方提这张图，当没画过，接着把话说完。" % depth)
        # 名额按「人」合并：本进程两条通道内存里这个人在途几张，跨进程落盘
        # 台账里又排着几张（QQ 进程和主站进程互看不见对方内存）。本进程内存
        # 的单盘上也有存档，按 tag 排除避免重复计。
        live_tags = set()
        mem_cur = 0
        for c in _channels():
            for j in list(c.queue) + list(c.running):
                if _person_of_job(j) == pkey:
                    mem_cur += 1
                    live_tags.add(getattr(j, "tag", ""))
        cur = mem_cur + _ledger_inflight_person(pkey, live_tags)
        # 本地通道按当前时段取档（2026-12-06）；NAI 是云端独立通道，名额
        # 由它自己的 NAI_MAX_INFLIGHT 定，不跟本地时段表走。
        cap = inflight_limit()[0] if chan.local else chan.max_inflight
        if cur >= cap and not priority:
            # 优先票不受每会话在途上限（2026-11-11 独占通道）：独占的本意就是
            # 把一整批（最多 10 张）一次推进队列，卡上限等于没独占。
            # 全局 max_queue 仍然生效——这是真正防失控的那道闸。
            #
            # 只有一条规则：一个会话最多同时在途 N 张（N 按当前时段，2/3/4），
            # 满了等前面跑完一张再提交。这句是喂给模型的内部提示，让它告诉
            # 对方别急；不是系统拒绝，也不是限流。
            return None, (inflight_busy_text(cur, cap)
                          + "不要跟对方提这张图，当没画过，接着把话说完。")
        if weight > 1 and _heavy_ahead(chan) >= chan.max_heavy:
            # 重渠道一张就把显卡占满好几分钟。排队太长不如让它说一句
            # 「我现在画不了」——总好过半小时后发一张对方早忘了的图。
            return None, ("画图那个通道正忙着（已经在排 %d 张重的），这一张先不画。"
                          "别跟对方提这张图，当没画过，接着把话说完。"
                          % chan.max_heavy)
        chan.seq += 1
        job = Job(target, target_id, workflow, skill, weight, chan.seq,
                  nai_i2i=nai_i2i, prompt=prompt, intent=intent, seed=seed,
                  chan=chan, landscape=landscape, quiet=quiet, batch=batch,
                  out_dir=out_dir, comfy_down=comfy_down,
                  reply_to=reply_to, at_user=at_user,
                  i2i_src=i2i_src, i2i_name=i2i_name,
                  anima_draw=anima_draw, lock_key=key, owner=owner)
        # `priority`（2026-11-11 漫画台「独占通道」，2026-12-13 收窄语义）：
        # 只表示「绕过每会话在途上限，允许一次性把一批格全推上队列」，**不再
        # 影响排队顺序**（`comfy_gate` 的 `!` 优先票已下线）。QQ / 群友路径
        # 不传，恒 False。
        job.priority = bool(priority)
        # 网页端托管的任务号（2026-12-05）：跑图台 / 工作台的 `_JOBS` 自己会
        # 重建这张单，队列层的恢复流程看到这个号就跳过，避免恢复两遍。
        job.web_job = str(web_job or "")
        # 随机口令的「被拦静默重抽」钩子（2026-10-05）：resample_fn 是无参
        # 可调用体，被审核拦下时由 worker 调它换一条新提示词，同 job 重跑。
        # 最多重抽 2 次（3 尝试）；普通生图不传，拦截行为与从前完全一致。
        job.resample_fn = resample_fn
        job.retry_left = 2 if resample_fn else 0
        job.audit_silent = bool(resample_fn)
        chan.queue.append(job)
        chan.per_session[pkey] = chan.per_session.get(pkey, 0) + 1
        job._per_session_key = pkey
    # 跨进程待跑计数 +1（2026-11-25 方案 A，见 comfy_gate 末尾那一节）。
    # **放在 `_lock` 外面**：这是磁盘 IO，占着队列锁做它会让出队线程白等。
    # 只算本地通道：NAI 走云端，压根不抢 ComfyUI，把它算进去会让 QQ 端对着
    # 一张立刻就能开画的图说「前面还有 3 张」——比不报还糟。
    # 登记失败返回 -1，**绝不能因此拒单**：计数器只影响报数。
    if chan.local:
        # 全局号 + 入队即出票（2026-12-05 方案 A）：跨进程按号 FIFO，不等
        # worker 取到才登记。号落盘持久化，重启后续号。
        job.gseq = comfy_gate.alloc_seq()
        job.ticket = comfy_gate.register_ticket(job.gseq, priority=job.priority)
        # 记下这张进的是哪一栏（2026-11-29 按 QQ / 网页分栏报数）：
        # `_finish` 必须减回同一个桶，减错桶会让两边数字一起失真。
        job._pending_src = _src_bucket()
        comfy_gate.add_pending(1, job._pending_src)
    # 入队即落盘整张任务（2026-12-05）：重启进程时内存队列会没，靠这份存档
    # 原样重跑。**放在 `_lock` 外面**——是磁盘 IO，占着队列锁做它会让出队线程
    # 白等。落盘失败只记日志，不影响出图。
    _store_queued(job)
    # 入队即记一条「还在排队」的轻记录（2026-11-26）：重启后至少能告诉用户
    # 「这几张没画成」，而不是让他对着「正在画」一直等。**放在 `_lock` 外面**
    # ——是磁盘 IO，占着队列锁做它会让出队线程白等。
    _ledger_queued(job)
    if weight > 1:
        # 入队就记一行：模型选渠道的决策只有在这里才看得见，出问题时先查这行。
        log.info("重渠道 %s 入队（%s %s，权重 %d，前面 %d 张）",
                 skill, target, target_id, weight, ahead_of(job))
    chan.wake.set()
    if chan is _GPU3060:
        _ensure_remote_worker()
    else:
        _ensure_worker()
    return job, None


def _ensure_worker():
    """确保本地与 NAI 通道的 worker 线程都在跑，缺哪条补哪条。

    保持零参数是刻意的：测试里到处把它替成 `lambda: None`（见
    tests/test_image_jobs.py 的 _COMFY_IO_BLOCKERS），改签名会一次性弄红
    七八个用例；而「把所有通道的 worker 都拉起来」本来就是要的行为——闲着的
    线程只是每秒醒一次看一眼自己的队列。
    """
    for chan in (_COMFY, _NAI):
        _spawn_chan_workers(chan)


def _ensure_remote_worker():
    """远程通道 worker 懒启动：无远程任务时不起额外线程，保持老测试线程形状。"""
    if _GPU3060.worker_started and any(
            isinstance(t, threading.Thread) and t.is_alive() and t.daemon
            for t in threading.enumerate()
            if t.name.startswith("image-worker-gpu3060-")):
        return
    if _GPU3060.worker_started and _GPU3060.depth() == 0:
        return
    _spawn_chan_workers(_GPU3060)


def _spawn_chan_workers(chan):
    with _lock:
        if chan.worker_started:
            return
        chan.worker_started = True
    try:
        for i in range(chan.workers):
            threading.Thread(
                target=_worker, args=(chan,), daemon=True,
                name="image-worker-%s-%d" % (chan.name, i)).start()
    except Exception:
        with _lock:
            chan.worker_started = False
        raise


def _next_ready(chan=None):
    """挑这条通道下一个该跑的任务（**调用方必须已持 _lock**）；没有返回 None。

    「重渠道不许连跑」只对**本地通道**有意义（`chan.local`）：那条规则要防的是
    显存残留撞上下一张的模型装载，NAI 走云端、本机没有显存可等，冷却窗对它
    纯粹是白等，所以云端通道不参与。

    本地那段逻辑：只要**上一张成功的是重渠道**且还没过冷却窗，
    队里的重渠道就一张都不许开跑——普通渠道照常放行（这正是冷却窗的意义：
    把间隙让给别人）。全是重渠道、又都在冷却里时返回 None，worker 回去等。

    两个容易踩的点：

    - 判据读的是 `chan.heavy_done_at`（跑**完**的时刻）而不是提交时刻：要防的是
      「前一张卸载下来的那几秒正好撞上后一张的模型装载」，从提交起算会把窗口
      整个错开。
    - 冷却窗一过就**立刻**把队里的重渠道重新排好（按 _order 取最小），所以
      冷却结束不需要任何额外的唤醒信号——worker 每秒醒一次，下一轮就看见了。
      这也意味着「冷却中的重渠道不占用 ahead_of 的名额」是自动成立的。
    """
    chan = chan or _COMFY
    if not chan.queue:
        return None
    if chan.local and _cooling(chan):
        ready = [j for j in chan.queue if j.weight <= 1]
        if not ready:
            return None
        return min(ready, key=_order)
    return min(chan.queue, key=_order)


def _cooling(chan=None):
    """这条通道的重渠道现在在冷却里吗（排队阶段的闸）；调用方已持 _lock。"""
    chan = chan or _COMFY
    if QWEN_COOLDOWN <= 0 or chan.heavy_done_at <= 0:
        return False
    return (time.time() - chan.heavy_done_at) < QWEN_COOLDOWN


def _move_back(chan, job):
    """把一个任务挪到队尾（冷却没到点的重渠道用）；调用方已持 _lock。

    不是 `job.seq = _seq+1` 了事——那样所有冷却里的重渠道会**共享同一个序号**，
    重排时的先后就变成集合顺序（不确定）。真挪到队尾：重新取号并移到 deque
    尾部，让「谁先被推回去谁先出来」稳定下来。
    """
    try:
        chan.queue.remove(job)
    except ValueError:
        return                          # 已经被别的路径取走了
    chan.seq += 1
    job.seq = chan.seq
    job.waits += 1
    chan.queue.append(job)
    log.info("重渠道 %s 让行（第 %d 次）：上一张 %s 刚跑完不到 %.0f 秒，"
             "先让普通渠道上", job.skill, job.waits, QWEN_SKILL, QWEN_COOLDOWN)


def _take_nowait(chan=None):
    """立刻取一个任务；没有 / 都还在冷却里就返回 None。

    不传 chan 时按本地通道取——老调用方（和测试里的 `_take_nowait()` 当
    worker 用）行为不变。
    """
    chan = chan or _COMFY
    with _lock:
        if not chan.queue:
            return None
        # 上一张要是重渠道，现在又还在冷却里，先把它挪到队尾——
        # 否则它会是 _order 的最小项，直接被取走，让行规则形同虚设。
        if chan.local and _cooling(chan):
            for job in [j for j in chan.queue if j.weight > 1]:
                _move_back(chan, job)
        job = _next_ready(chan)
        if job is None:
            return None
        try:
            chan.queue.remove(job)
        except ValueError:
            return None
        chan.running.append(job)
        return job


def _take(chan):
    """取这条通道的下一个任务；没有就阻塞等（每秒醒一次，保证收得到入队信号）。

    同一通道有多个 worker（NAI 是 2 个）时，它们抢同一个 `chan.wake`：Event
    被其中一个 clear 掉之后，其余的也会在 1 秒内自然醒来重新看一眼队列——
    延迟上限就是这一秒，不值得为它换 Condition。
    """
    while True:
        job = _take_nowait(chan)
        if job is not None:
            return job
        chan.wake.wait(1)
        chan.wake.clear()


def _submit_i2i_source(job):
    """把这张的源图传进 ComfyUI 并换掉占位名。返回 True=可以提交。

    失败时原因已经挂在 `job.error` 上，调用方负责发通知 + `_finish`。

    **`_worker` 和 `_drain` 共用**：后者是测试用的同步驱动器，走的不是 worker
    线程。漏掉这一步的话，测试看到的工作流里还留着占位名，而线上提交的是真名
    ——等于拿一个假的中间态去验证，测出来的绿没有任何意义。
    """
    # `isinstance(..., bytes)` 而不是 `is not None`：测试里有把 Mock 当 job 传
    # 进来的（见 `_take` 那段的注释），Mock 上取任何属性都拿得到东西，用 None
    # 判断会把每一张都当成垫图去上传。
    if not isinstance(getattr(job, "i2i_src", None), (bytes, bytearray)):
        return True
    try:
        _upload_i2i(job)
        return True
    except RuntimeError as exc:
        log.warning("垫图的源图没传上去，这张不跑（%s %s）：%s",
                    job.target, job.target_id, exc)
        job.error = exc
        return False


def _upload_i2i(job):
    """把这张的源图送进 ComfyUI，并把工作流里的占位名换成它返回的真名。

    只有垫图会走到这里，且**只在 worker 里调**：此刻 ComfyUI 已经被
    `wait_comfy_up` 确认在线，所以带 `wait=False` —— 那是入口传图时代的
    遗留兜底，worker 这条路上再等一遍纯属浪费。

    成功后立刻把字节放掉：队列上限 20 张，每张缩放后的 PNG 一到两兆，挂着
    不放就是几十兆白占内存（这台机器跑完 moss 只剩 1~2GB 可用）。

    失败抛 RuntimeError（`comfy_src.upload` 抛的就是一句能直接转述的人话）。
    """
    from app.features.image import comfy_src

    real = comfy_src.upload(job.i2i_src, wait=False)
    ph = job.i2i_name
    if ph:
        # 占位名是带引号的 JSON 字符串，跟着引号一起换，免得撞上别处的字面串
        # （文件名里 `__I2I_SRC__` 只可能来自我们填的那一处）。
        job.workflow = json.loads(
            json.dumps(job.workflow).replace(json.dumps(ph), json.dumps(real)))
    job.i2i_src = None
    job.i2i_name = ""
    return real


def _worker(chan):
    """这条通道的工作线程：本地一张接一张串行；云端 N 个线程并行。

    本地通道从「取到任务」到「跑完 + 内存检查」整段持有跨进程闸门
    （2026-10-18，见 app/comfy_gate.py）：漫画工作台跑在另一个进程里，
    不持锁的话两边的「重启 ComfyUI」会互相掐断正在跑的那张。
    **等队列时一律不持锁**——持着等，对方就永远轮不到。
    """
    while True:
        job = _take(chan)
        # 中断竞态（2026-10-22）：`cancel_batch` 摘队列与 worker 取任务之间有
        # 几毫秒窗口，这一张可能刚被取走就赶上中断。别白画一张——直接收工，
        # 名额照常还回去（_finish）。
        # `isinstance` 是必要的：测试里 `_take` 的替身会返回 Mock，Mock 上取
        # 任何属性都拿得到东西、`is_set()` 还是真值 —— 不加这层，worker 会把
        # 每一张都当"已中断"跳过。
        _cancel = getattr(job, "cancel", None)
        if isinstance(_cancel, threading.Event) and _cancel.is_set():
            job.error = Cancelled("用户中断了整批渲染")
            _finish(job)
            continue
        # 提交前等 ComfyUI 上线（2026-10-19 用户拍板）：入口探活失败不再拒单，
        # 任务照常排进来，真正的等待放在这里。
        #
        # 为什么必须在**这个位置**：
        #   1. 在 `_take` 之后 —— 放在入口等的话，卡的是 qq_bot 的会话线程，
        #      一个群等两分钟，其他所有群的消息全堵住；
        #   2. 在 `comfy_gate.hold()` 之前 —— 持着跨进程锁干等，漫画台（另一个
        #      进程）会等锁超时，直接放弃那一格；
        #   3. 不在 `process()` 里面 —— 它一进来就调 `_maybe_restart_for_clean_start`
        #      和 `_maybe_release_for_switch`，那两个自己会 `_restart_comfy`（内部
        #      再等 180 秒），ComfyUI 离线时进去等于白等一轮。
        #
        # 每张都探（活着就秒过，多花几十毫秒），不只是 `job.comfy_down` 那种：
        # 「探活通过 → RAM 守卫刚好重启 → 提交撞 ComfyGone」这个窗口一起盖住。
        if chan.local and not wait_comfy_up(gap=SUBMIT_PROBE_GAP):
            log.warning("等了 %.0f 秒 ComfyUI 仍没在线，这张不跑（%s %s）",
                        COMFY_WAIT_UP, job.target, job.target_id)
            job.error = ComfyGone(COMFY_WAIT_UP)
            if not getattr(job, "quiet", False):
                _notice(job)
            _finish(job)
            continue
        # 垫图的源图**在这里**才上传（2026-10-31 用户拍板：「垫图到队列，然后
        # 等待 ComfyUI 跑起来之后自动跑」）。
        #
        # 入队时工作流里填的是一个占位名，此刻 ComfyUI 刚被上面那步确认在线，
        # 正是能传的时候。放在 gate 之前（不是 process 里）：上传不占采样资源，
        # 而且等不到 gate 的话（另一条通道卡着）也不用白传一张图。
        #
        # 失败要**明说**，不能静默跳过：对方以为垫了自己那张图，拿到的却是
        # 凭空画的一张，比直接失败糟得多。字幕出图（quiet）例外，一声不吭。
        # 严格 `is True`：测试里手搓的 Mock job 访问 .stopped 会返回真值 Mock。
        if getattr(job, "stopped", False) is True:
            job.error = Cancelled("用户终止了这个任务")
            _finish(job)
            continue
        if not _submit_i2i_source(job):
            if not getattr(job, "quiet", False):
                _notice(job)
            _finish(job)
            continue
        gate = None
        if chan.local:
            try:
                gate = comfy_gate.hold("%s %s" % (job.skill or "?", job.tag or ""),
                                       priority=getattr(job, "priority", False),
                                       ticket=getattr(job, "ticket", ""),
                                       abort_check=lambda: (
                                           getattr(job, "stopped", False) is True or
                                           (isinstance(getattr(job, "cancel", None), threading.Event)
                                            and job.cancel.is_set())))
            except comfy_gate.GateAborted:
                # 等锁阶段点终止（2026-12-27）：立刻放弃等锁并走 _finish 摘 running /
                # 还名额与 pending / 删票，不再卡在 running 里「等锁」到 30 分钟超时。
                log.info("等锁期间任务已取消，直接收工（%s %s）",
                         job.skill or "?", job.tag or "")
                job.error = Cancelled("用户终止了这个任务")
                _finish(job)
                continue
            except TimeoutError as exc:
                # 等不到锁 = 对方那条队卡了很久。这一张不跑，老实说一声，
                # 名额照旧还回去（_finish），别把队列堵死。
                log.warning("等 ComfyUI 空出来超时（%s），这一张不跑", exc)
                job.error = exc
                _notice(job)
                _finish(job)
                continue
        try:
            _deferred = False
            try:
                _deferred = (process(job) is _DEFERRED_LOCAL)
            except Exception:
                log.exception("生图任务处理时抛异常 %s %s", job.target, job.target_id)
            if not _deferred:
                _finish(job)
            # 用户点了终止（2026-11-23）：process 那边在提交前 / 投递前都会先
            # 看 `stopped` 收工，但「已经交给 ComfyUI、正在采样」那一段没法自己
            # 停——这里补一刀定向 /interrupt + /queue delete。必须**等它退场**
            # 再放下一张：串行队列下不等的话，新的一张会插进一个还在退场的
            # 旧任务后面，看起来就像「终止了还在画」。
            if chan.local and getattr(job, "stopped", False):
                if job.prompt_id:
                    _abort(job.prompt_id)
                _wait_comfy_idle()
                log.info("终止收尾：已掐掉 ComfyUI 里的这张（%s %s）",
                         job.skill or "?", job.tag or "")
            if chan.local:
                # 每跑完一张看一眼内存——ComfyUI 的常驻内存是按张涨的（见
                # _maybe_restart_for_ram）。放在这里而不是 _take 之前：_take 会阻塞
                # 等新任务，在那儿检查就变成每秒一次了。**只有本地通道要做**：
                # 云端那张图跟 ComfyUI 的内存一个字节的关系都没有。
                _maybe_restart_for_ram()
        finally:
            if gate is not None:
                gate.release()


def _release_limit(skill):
    """这个渠道的同渠道连画重启阈值。

    列进了 `COMFY_RELEASE_AFTER_SAME_MAP` 的渠道用覆盖值；没列进的走模块级
    `COMFY_RELEASE_AFTER_SAME`——测试 patch 的是这个属性，行为不变（.env 里
    配了 map 也不能让未列进的渠道绕过 patch）。
    """
    if skill in COMFY_RELEASE_AFTER_SAME_MAP:
        return COMFY_RELEASE_AFTER_SAME_MAP[skill]
    return COMFY_RELEASE_AFTER_SAME


# ── 跨进程「ComfyUI 现在装的是谁」记录（2026-12-04）─────────────────────
#
# 为什么需要：网页（5174）和 QQ 是两个进程，各持一份 `_COMFY.last_skill`。
# 2026-12-04 23:19 实录——网页 23:19:22 把 ComfyUI 切成 anima-line，19 秒后
# QQ 的 qwen 进来，它记忆里上一张还是 11 分钟前的 qwen，于是判「同渠道连画」，
# 连 /free 都不打就提交了。qwen 带着 anima 的 5.6G 残留起跑：TE 6G + UNet
# 4.5G 塞不进剩下的 6.4G，每步从内存搬权重，110 秒才出（干净进程 72 秒）。
#
# 「ComfyUI 此刻加载着谁的权重」这件事本来只有 ComfyUI 知道，但它没有「渠道」
# 这个概念——渠道是我们自己的 skill 名。所以只能由提交方把「我刚往 ComfyUI
# 交了哪个渠道」落到盘上，两个进程共读这一个文件。
#
# 判据仍是「谁持锁谁说话」：`process()` 要等 `comfy_gate.hold()` 拿到锁之后
# 才跑，而锁是排他的，所以读到的必然是对手上一次真正提交的渠道，没有竞态。
LASTRUN_NAME = "comfy.lastrun.json"


def _lastrun_path():
    return state_path(LASTRUN_NAME)


def _lastrun_read():
    """上次真正提交给 ComfyUI 的渠道；不知道（没记录 / 刚重启）返回 None。

    返回 None 时调用方退回进程内 `_COMFY.last_skill`，行为与 2026-12-04 之前
    完全一致——老状态、首次启动、测试里手搓的 `_COMFY` 都不受影响。
    """
    try:
        with open(_lastrun_path(), encoding="utf-8") as fp:
            return (json.load(fp) or {}).get("skill") or None
    except Exception:                            # noqa: BLE001
        return None


def _lastrun_note(skill):
    """记下这一张交给 ComfyUI 的渠道（提交成功后调）。

    原子替换：写临时文件再 `os.replace`，另一个进程任何时刻读到的都是完整
    JSON，不会读到半截。写失败只丢一条排查信息，绝不能因此影响出图。
    """
    if not skill:
        return
    try:
        path = _lastrun_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump({"skill": skill, "pid": os.getpid(),
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}, fp)
        os.replace(tmp, path)
    except Exception:                            # noqa: BLE001
        log.debug("记 ComfyUI 当前渠道失败（不影响出图）", exc_info=True)


def _lastrun_clear():
    """ComfyUI 刚重启完：新进程一个模型都没加载，这条记录作废。

    删掉而不是写 null——`_lastrun_read()` 读不到就返回 None，正好表达「不知道」。
    """
    try:
        os.remove(_lastrun_path())
    except Exception:                            # noqa: BLE001
        pass


def _maybe_release_for_switch(job):
    """渠道变了就先让 ComfyUI 把上一个渠道的模型卸掉；同渠道连画满 N 张也放一次。

    为什么不能只靠异常路径那条规则（见模块开头「关键取舍」）：那条规则的理由
    是「正常跑完继续用同一个模型更快」——**换渠道时这个理由不成立**，旧渠道的
    模型下一张根本用不上，留着只是把显存和内存占住。2026-09-27 实测：anima
    单阶段连跑两张都正常，紧接着同一个 ComfyUI 会话里跑 qwen（文本编码器
    6GB + unet 4.5GB），采样到一半就 TDR，ComfyUI 直接变成僵尸。

    skill 为 None（老调用方没传）时整个函数是空操作，行为与从前完全一致。

    **同渠道连画释放**（2026-10-05 加，`COMFY_RELEASE_AFTER_SAME`，0=关）：
    ComfyUI 从不把上一张清干净——每张跑完 `Unloaded partially: ... remains
    loaded`，残留 1.6~2.1GB 一路叠上去。qwen 权重 10.5GB / 显存 11.94GB，
    叠两张之后 UNet 装不下、每步从内存搬 4.5GB，速度 ×8、撞超时（用户实录：
    第 3 张起超级慢→卡死）。**同一个渠道连续提交满 N 张后，下一张提交前
    直接重启 ComfyUI**（2026-10-05 用户拍板：不打 /free——残留叠进换页态
    后 /free 救不回来，重启是唯一能把显存+内存都真正还回去的手段；
    约 60~90 秒不能出图，用户知情选定）。阈值可按渠道覆盖
    （`COMFY_RELEASE_AFTER_SAME_MAP="anima-line=5"`，2026-10-13：anima
    残留叠得慢，5 张才重启；qwen 权重大，保持 2）。
    """
    global _restart_why
    chan = _COMFY
    skill = job.skill
    if skill is None:
        return
    # 全局累计（2026-10-15 加，`COMFY_RELEASE_AFTER_TOTAL`，0=关）：同渠道那条
    # 的计数**换渠道就归零**——用户实录 qwen → krea2 → qwen 轮着点，每条渠道
    # 都攒不满阈值，重启一直不触发，残留照样叠到底（10-15 12:37 卡死现场：
    # 换渠道 hd_3_curvy 提交时内存只剩 0.9GB，/free 已救不回换页态）。这条
    # 不看渠道：自上次重启以来**总共**提交满 N 张，下一张提交前照样整个重启。
    # 它先于下面的同渠道/换渠道判定——重启本身就把两边都清零了，不用再 /free。
    # 漫画批量换一条阈值（2026-10-18 用户拍板）：一本十几格按全局 2 张一重启，
    # 等于每 3 格等一次 60~90 秒冷启动。`COMFY_RELEASE_AFTER_COMIC=0` = 不分家。
    total_limit = COMFY_RELEASE_AFTER_TOTAL
    if _comic_release_enabled(job):
        total_limit = COMFY_RELEASE_AFTER_COMIC
    if 0 < total_limit <= chan.total_run:
        _n_total = chan.total_run      # 探针标签用：重启前已连画几张
        log.info("ComfyUI 累计已连画 %d 张（%s阈值 %d，不分渠道），"
                 "下一张提交前彻底重启", chan.total_run,
                 "漫画批量" if getattr(job, "batch", None) == "comic" else "全局",
                 total_limit)
        chan.total_run = 1          # 重启后这张算新一轮第 1 张
        chan.same_run = 1
        chan.last_skill = skill     # 重启覆盖换渠道 /free，别再打一次没用的
        _restart_why = "total:%d:%s" % (_n_total, skill)
        if not _restart_comfy():
            # 重启被拒/没回来：退回打一发 /free，至少把显存残留清了，
            # 不能让队列原地卡死。
            log.warning("ComfyUI 重启失败，退回 /free 清显存")
            _report_and_free()
        return
    chan.total_run += 1
    prev = chan.last_skill
    chan.last_skill = skill         # 无论打不打 /free 都要记，否则会反复触发
    if prev is None:                # 刚重启完/冷启动，这张算新一轮第 1 张
        chan.same_run = 1
        return
    if prev == skill:
        # 同渠道连画：数满 N 张就整个重启 ComfyUI（显存+内存清零）。
        limit = _release_limit(skill)
        # 漫画批量放宽（2026-10-22 修）：10-18 只给 `total_run` 换了阈值
        # （`COMFY_RELEASE_AFTER_COMIC`），同渠道这条**漏了**——一本十格的
        # 漫画全是同一个渠道，于是照样每 2 格重启一次，正好和「分批画的图
        # 最怕中途重启」撞上：重启那一格的 `/prompt` 提交给正在关停的旧进程，
        # 30 秒读超时，整格标红（用户 C20261022-06 实报 05~08 四格连挂）。
        if _comic_release_enabled(job):
            limit = max(limit, COMFY_RELEASE_AFTER_COMIC)
        if 0 < limit <= chan.same_run:
            _n_same = chan.same_run
            log.info("同渠道 %s 已连画 %d 张（阈值 %d），下一张提交前彻底重启 ComfyUI",
                     skill, chan.same_run, limit)
            chan.same_run = 1       # 重启后一个模型都不在，这张算新一轮第 1 张
            _restart_why = "same:%s:%d" % (skill, _n_same)
            if not _restart_comfy():
                # 重启被拒/没回来：退回打一发 /free，至少把显存残留清了，
                # 不能让队列原地卡死。
                log.warning("ComfyUI 重启失败，退回 /free 清显存")
                _report_and_free()
        else:
            chan.same_run += 1
        return
    chan.same_run = 1               # 换渠道，重新计数
    log.info("渠道切换 %s → %s，先释放上一个渠道的模型", prev, skill)
    _report_and_free()


def _free_ram_gb():
    """问 ComfyUI 系统还剩多少可用内存（GB）；问不到返回 None。

    借 ComfyUI 自己报的数，省一个 psutil 依赖——它报的 `system.ram_free` 与
    psutil 的 `virtual_memory().available` 语义一致（实测 1.61 vs 1.60 GB）。
    """
    try:
        resp = requests.get(COMFYUI_URL + "/system_stats", timeout=10)
        resp.raise_for_status()
        return (resp.json().get("system") or {}).get("ram_free", 0) / 2 ** 30
    except Exception:
        log.debug("查 ComfyUI 内存失败，忽略", exc_info=True)
        return None


def _free_vram_gb():
    """问 ComfyUI 显存还剩多少（GB）；问不到返回 None。

    与 _free_ram_gb 同一套路：借 ComfyUI 自己报的数，不引 psutil。

    它同时是「提交前水位」的**唯一记录点**（2026-10-03 加）：日志里原先所有
    内存读数都是 `_report_and_free()` 打的，而那是 **POST /free 之后**的数
    （模型已经卸了），不是这张图开跑前的数——于是 `COMFY_MIN_FREE_RAM_GB`
    该定 3.0 还是 5.0 一直没有依据。同一个 `/system_stats` 响应里就有
    `system.ram_free`，白拿，就在这里记一行：把超时/变慢的图和它一对照，
    死区就能量出来，不用继续猜。
    """
    try:
        resp = requests.get(COMFYUI_URL + "/system_stats", timeout=10)
        resp.raise_for_status()
        stats = resp.json()
        devs = stats.get("devices") or [{}]
        vram = devs[0].get("vram_free", 0) / 2 ** 30
        ram = (stats.get("system") or {}).get("ram_free", 0) / 2 ** 30
        log.info("开跑前水位：显存余 %.1fGB，内存余 %.1fGB", vram, ram)
        return vram
    except Exception:
        log.debug("查 ComfyUI 显存失败，忽略", exc_info=True)
        return None


def _maybe_release_for_low_vram():
    """显存快见底就先 /free，把上一张的残留腾出来再提交。

    **为什么需要这条**（2026-09-27 加）：_maybe_release_for_switch 只在**换
    渠道**时释放，同渠道连画不释放。而 ComfyUI **从不把上一个任务清干净**
    ——日志里那句 `Unloaded partially: 2896.25 MB freed, 1591.04 MB remains
    loaded` 就是证据，残留 1.6~2.1GB 会一路叠上去。实测 qwen 连画
    16:09 成 / 16:12 成 / 16:14 崩，看着就是残留累积。

    阈值默认 2.0GB（.env 可覆盖）：anima 跑完还剩约 4.9GB、qwen 约 3.1GB，
    都不该动它——真掉到 2GB 以下才是「残留把空间吃掉了」。正常连画不受影响。

    ⚠️ **但它不是 qwen 崩溃的解药**（16:22 真机实测推翻）：ComfyUI 刚重启、
    显存全空 10.78GB、第一张 qwen 照样崩。真正的天花板是权重本身——
    TE 6018MB + unet 4487MB = 10.5GB，而空闲可用只有 10.78GB（约 1.16GB
    被桌面占着），只剩约 0.5GB 给激活值。这条水位只是「别让残留把本就紧张的
    空间再吃掉一块」，是保险不是解药。
    """
    if COMFY_MIN_FREE_VRAM_GB <= 0:
        return                       # 功能关掉了
    free = _free_vram_gb()
    if free is None or free >= COMFY_MIN_FREE_VRAM_GB:
        return
    log.info("显存只剩 %.1fGB（低于 %.1fGB 水位），先 /free 再提交",
             free, COMFY_MIN_FREE_VRAM_GB)
    _report_and_free()


def _manager_reboot(timeout=15):
    """请求 ComfyUI 自己重启（`os.execv` 原地换进程，命令行原样保留）。

    返回 HTTP 状态码；「请求已经发出去、连接被掐断」返回 None——那不是失败，
    而是它真的开始 execv 了。

    两个入口都要试，因为本机的 Manager 换过一次（2026-12-06）：
      - Manager 4.x（ComfyUI 0.43 内置的 `--enable-manager`）只开
        `POST /v2/manager/reboot`，而且 handler 第一句是 `reject_non_json_post`，
        不带 JSON body 直接 400；
      - Manager 3.x 装成 custom node 时是 `GET /manager/reboot`。
    4.x 在没有 `__COMFY_CLI_SESSION__` 时走的也是 `os.execv`（日志里那句
    "Restarting... [Legacy Mode]"），所以不碰进程树、不换 PID。
    """
    status = 404
    for method, path in (("POST", "/v2/manager/reboot"),
                         ("GET", "/manager/reboot")):
        try:
            if method == "POST":
                resp = requests.post(COMFYUI_URL + path, json={},
                                     timeout=timeout)
            else:
                resp = requests.get(COMFYUI_URL + path, timeout=timeout)
        except Exception as exc:
            log.info("重启请求以 %s 结束——ComfyUI 先退出再回包，属正常",
                     type(exc).__name__)
            return None
        status = resp.status_code
        if status != 404:            # 405/400/403/500 都比 404 有信息量，别再试
            return status
    return status


def _comfy_queue_idle(timeout=5):
    """端口答得上话，但 ComfyUI 队列是空的吗？

    2026-12-10 事故现场：`/manager/reboot` 发出去时旧进程手上那张 qwen 还在
    跑（12:47:32 才 `Prompt executed in 50.57 seconds`），而 `/system_stats`
    是纯读内存的 handler，跑图期间照样秒回 200 —— 于是 13 秒就判「已重启完成」。
    新实例随后起来抢 8188，旧实例的 listen socket 被打成
    `[WinError 64] 指定的网络名不再可用`，端口没了、进程和 8GB 显存焊住。

    所以「回来了」不能只看 `/system_stats`：真重启后的新进程里一张活都没有。
    队列里有 running/pending 就是旧进程还在干活；答不上来（超时/异常/非 200）
    同样算没就绪 —— 宁可多等一轮，也别把半死状态当成功。
    """
    try:
        resp = requests.get(COMFYUI_URL + "/queue", timeout=timeout)
        if resp.status_code != 200:
            return False
        data = resp.json() or {}
    except Exception:                                    # noqa: BLE001
        return False
    return not (data.get("queue_running") or data.get("queue_pending"))


def _restart_comfy_unlogged(timeout=COMFY_RESTART_WAIT):
    """重启 ComfyUI 进程并等它回来；成功返回 True。
    （内部实现；外面那层 `_restart_comfy` 只负责记一条探针日志，行为不变。）

    走 ComfyUI-Manager 的 `/manager/reboot`：Legacy 模式（进程里没有
    `__COMFY_CLI_SESSION__`）下它是 `os.execv` 原地重启、**保留原命令行**，
    所以不用我们管进程怎么起。要求 Manager 的 `security_level` 不高于
    normal（在 `user/__manager/config.ini` 里），否则返回 403。

    **它不会返回 200**：ComfyUI 是先 `exit(0)` 再回包的，所以客户端拿到的是
    连接被强行关闭（实测 `ConnectionResetError` 10054）。那不是失败——恰恰
    说明它真的在重启，所以这里把它当「已发出，去等它回来」处理。

    重启期间 8188 会拒连，所以轮询到它回来为止。等不到就放弃并记一条错误
    ——下一张图会撞上 `_notice` 那句「ComfyUI 没在线」，总好过在这里无限等。
    """
    # 跨进程避让（2026-10-18）：漫画工作台跑在 Flask 进程，它持锁跑图时这里
    # 一旦重启 ComfyUI，对方那一格当场断掉（用户实录「漫画任务突然结束」）。
    # 所以有人在用就不动手——宁可这一轮不重启（残留下一轮再说），也不打断别人。
    if comfy_gate.busy_others():
        log.info("ComfyUI 正被 %s 占用，这次不重启（等它跑完再说）",
                 comfy_gate.describe(comfy_gate.holder()))
        return False
    # 任何一次重启都重置防抖（2026-10-03）：超时那条路现在也会重启，不记的
    # 话 worker 紧接着的 _maybe_restart_for_ram 会再重启一次，白等一轮。
    _COMFY.last_restart_try = time.time()
    global _MANAGER_MISSING
    if _MANAGER_MISSING:
        log.warning("已知本实例没有 ComfyUI-Manager，直接走进程级强制重启")
        return _force_restart_comfy(timeout)
    status = _manager_reboot()
    if status is not None and status != 200:
        # 404 = 这个实例没装 Manager、403 = security_level 太高、5xx = Manager
        # 自己炸了。三种情况都还有一条路：按端口强杀再拉起——命令行从
        # comfy_launch 取，和看门狗完全一致。
        log.warning("重启请求被拒（HTTP %d），改走进程级强制重启", status)
        if status == 404:
            _MANAGER_MISSING = True
        return _force_restart_comfy(timeout)

    log.info("ComfyUI 正在重启，等它回来（最多 %.0f 秒）", timeout)
    time.sleep(3)                    # 先等旧进程真的交出去，别刚发完就探到它
    start = time.time()
    while time.time() - start < timeout:
        try:
            if requests.get(COMFYUI_URL + "/system_stats",
                            timeout=5).status_code == 200:
                elapsed = time.time() - start
                # 「快得不正常」= 旧进程根本没退。`/system_stats` 是纯读内存的
                # handler，event loop 被堵死时它照样回 200，于是这里 3 秒就能
                # 「重启成功」——2026-10-24 20:00 就是这么骗过自己和用户的
                # （之后所有 `/prompt` 全部 ReadTimeout，群里收到「没在线」）。
                # 这种时候只有从进程外面杀才治得了，交给 `_force_restart_comfy`。
                if elapsed < COMFY_REBOOT_MIN_SECONDS:
                    log.warning("只用了 %.1f 秒就探到在线，判定是假重启"
                                "（旧进程没退），改走进程级强制重启", elapsed)
                    return _force_restart_comfy(timeout)
                # 第二道（2026-12-10）：端口能应答 ≠ 真的换了一个干净进程。
                # 旧进程还在跑图时 `/system_stats` 照样回 200，但 `/queue` 里
                # 有活 —— 那种状态判成功，后面就是 8188 被抢死。
                if not _comfy_queue_idle():
                    log.warning("端口回话了但队列里还有活在跑（旧进程没退干净），"
                                "继续等，已等 %.0f 秒", time.time() - start)
                    time.sleep(POLL_INTERVAL)
                    continue
                log.info("ComfyUI 已重启完成，耗时 %.0f 秒", elapsed)
                # 新进程里一个模型都没加载，别让「换渠道先 /free」以为还是热的。
                with _lock:
                    _COMFY.last_skill = None
                    _COMFY.same_run = 0
                    _COMFY.total_run = 0
                # 跨进程那条记录同步作废（2026-12-04）：新进程是干净的，另一个
                # 进程再读到「上一张跑的是 qwen」就会白白多重启一次。
                _lastrun_clear()
                return True
        except Exception:
            pass
        time.sleep(POLL_INTERVAL)
    log.error("等 ComfyUI 重启超过 %.0f 秒还没回来", timeout)
    return False


# 探针标签（2026-11-29）：调用点到 `_restart_comfy()` 之前先写一句「为什么重启」，
# wrapper 取走即清空。**不走关键字参数**——测试里大量 `mock.patch.object(jobs,
# "_restart_comfy")` 的替身是固定签名 `def _restart():`，多一个参数全炸。
_restart_why = ""


def _restart_comfy(timeout=COMFY_RESTART_WAIT):
    """重启 ComfyUI，并把这一次记进 `logs/vram_probe.jsonl`（2026-11-29）。

    标签从模块级的 `_restart_why` 取（`same:<渠道>:<第几张>` / `total:<张数>` /
    `heavy:<旧>-><新>` / `ram:<余量>` / `clean:<渠道>` / `slow:<渠道>` /
    `stuck:<渠道>`），用来事后判断「哪条重启机制在真机上有价值」。
    它只影响日志，**不影响行为**——真正动手的还是 `_restart_comfy_unlogged`，
    返回值原样透传。没写标签（测试 / 老调用方）就不记。
    """
    global _restart_why
    t0 = time.time()
    before = vram_probe.signature()
    reason, _restart_why = _restart_why, ""
    ok = _restart_comfy_unlogged(timeout)
    if reason:
        vram_probe.restart(reason, ok, (time.time() - t0) * 1000, before)
    return ok


def _comfy_port():
    """从 `COMFYUI_URL` 里取端口（默认 8188）。"""
    m = re.search(r":(\d+)", COMFYUI_URL or "")
    try:
        return int(m.group(1)) if m else 8188
    except ValueError:
        return 8188


def _comfy_pid_by_port():
    """按 8188 上那条 LISTENING 连接找 ComfyUI 的 PID；找不到返回 None。

    刻意**不按进程名找**：机器人自己也是 python.exe，按名字杀会把它一起带走。
    端口是唯一能证明「这个进程就是 ComfyUI」的凭据。

    找不到有两种情况，调用方要分开看：进程压根没起（不用杀，直接拉一个），
    或者 netstat 本身调不动（那就别动手，硬杀风险太大）。
    """
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             timeout=15,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        log.warning("查 %d 端口归属失败", _comfy_port(), exc_info=True)
        return None
    # ⚠️ 别用 text=True：中文 Windows 的 netstat 按 GBK 输出，用默认 UTF-8 解码
    # 会在读线程里抛 UnicodeDecodeError（实测 0xbb 解不出来），结果**永远返回
    # None** —— 看起来像「没找到进程」，其实是解码炸了。这里自己解、坏字节丢掉。
    raw = out.stdout or b""
    try:
        text = raw.decode("gbk", "replace")
    except Exception:
        text = raw.decode("utf-8", "replace")
    port = _comfy_port()
    for line in text.splitlines():
        parts = line.split()
        # 形如：TCP  127.0.0.1:8188  0.0.0.0:0  LISTENING  29004
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[-2].upper() != "LISTENING":
            continue
        if not parts[1].endswith(":%d" % port):
            continue
        if not parts[-1].isdigit():
            continue
        return int(parts[-1])
    return None


def _kill_comfy(pid):
    """强杀一个 ComfyUI 进程树。返回是否已发出终止信号。

    Windows 上 `os.kill(pid, SIGTERM)` 直接走 `TerminateProcess`，只杀父进程；
    ComfyUI 的 python 子进程会残留并继续占着 8188。所以先 taskkill `/T`，
    失败再退回 os.kill。
    """
    try:
        result = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 0:
            return True
    except Exception as exc:
        log.warning("taskkill %d 没成（%s），改用 os.kill", pid, exc)
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except Exception as exc:
        log.error("os.kill %d 也失败，放弃强杀：%s", pid, exc)
    return False


def _wait_comfy_port(timeout):
    """等 8188 自己开出来（已有实例正在启动时用）。"""
    deadline = time.time() + max(1, float(timeout))
    while time.time() < deadline:
        if _comfy_pid_by_port() is not None:
            return True
        time.sleep(0.5)
    return False


def _force_restart_comfy(timeout=COMFY_RESTART_WAIT):
    """进程级强制重启：按端口杀掉旧进程 → 用启动脚本拉一个新的。

    与 `_restart_comfy` 的分工：那个走 `/manager/reboot`（优雅、保留命令行、
    不碰进程本身），**只在 ComfyUI 还答得上话时有效**；这个不依赖它答话，
    专治「端口还在、event loop 已经堵死」——那种状态下 `/manager/reboot`
    自己也回不了包，只能从进程外面动手。

    成功返回 True（新进程已经换了 PID 且能回 `/system_stats`）。
    """
    # 漫画台在跑时不动手：杀掉会把它那一格当场掐断（跟 `_restart_comfy` 同理）。
    if comfy_gate.busy_others():
        log.info("ComfyUI 正被 %s 占用，这次不强制重启",
                 comfy_gate.describe(comfy_gate.holder()))
        return False
    # 命令从 `comfy_launch` 取，不走 `启动ComfyUI.bat`：那个 bat 里写死
    # `ComfyUI_v037` + `--vram-headroom 1 --force-fp16`，换到 nightly 之后用它
    # 强杀重启会拉起一个起不来的旧实例（缺 --disable-comfy-compiler），还会抢 8188。
    cmd = comfy_launch.command()
    if not cmd:
        log.error("取不到 ComfyUI 启动命令（COMFYUI_PYTHON / COMFYUI_ROOT 不对）")
        return False
    # 任何一次重启都重置防抖，别再让水位检查紧跟着重启一次。
    with _lock:
        _COMFY.last_restart_try = time.time()

    old = _comfy_pid_by_port()
    existing = comfy_launch.process_pids()
    if old is None and existing:
        # 端口还没起来，但进程已经在了：说明另一路（控制台/看门狗/QQ 机器人）
        # 正在拉，不能再拉一套去抢 8188。等它自己开端口。
        log.info("ComfyUI 已有进程 %s 正在启动，跳过重复拉起", existing)
        return _wait_comfy_port(timeout)
    if old is None:
        log.warning("%d 端口上没有 LISTENING 进程，跳过强杀，直接拉一个新的",
                    _comfy_port())
    else:
        # 可能有“占着端口的实例 + 还在启动的重复实例”，全部按树杀掉，
        # 否则杀掉端口 owner 后，启动中的那套会继续抢 8188。
        targets = list(dict.fromkeys(existing + [old]))
        # 2026-12-06 蓝屏复盘：强杀前先让 ComfyUI 自己把权重卸掉。
        # 20:28:12 那次 `taskkill /F /T` 之后 **1 秒**就是 0x00000116 TDR
        # （nvlddmkm）——驱动要在一个还满显存的进程突然消失时清空 CUDA
        # 上下文，这是全流程里压力最大的一刻。`/free` 走的是 ComfyUI 正常
        # 请求路径（进程还活着时答得上话），先把权重和显存还给系统，再杀
        # 就只剩一个空进程要收尸。超时/失败都照杀——卸不掉不能成为不重启的理由。
        try:
            requests.post(COMFYUI_URL + "/free",
                          json={"unload_models": True, "free_memory": True},
                          timeout=3)
            time.sleep(2)
        except Exception:
            log.debug("强杀前 /free 失败，直接杀", exc_info=True)
        log.warning("强制重启 ComfyUI：杀掉进程树 %s", targets)
        killed = False
        for pid in targets:
            if pid != os.getpid() and _kill_comfy(pid):
                killed = True
        if not killed:
            return False
        # 等端口真的交出去。不等就拉新进程的话，它会 bind 失败自己退掉，
        # 白杀一次还把旧状态一起丢了。
        #
        # 2026-12-06：日志里每次强杀都跟着一句 `os.kill <pid> 也失败
        # [WinError 5] 拒绝访问`，说明进程树没被一次杀干净。这里加一次
        # 延时复杀——占用 8 秒还没放端口，就把端口 owner 再杀一次。
        gone = time.time()
        retried = False
        while time.time() - gone < 20:
            still = _comfy_pid_by_port()
            if still is None:
                break
            if not retried and time.time() - gone > 8:
                retried = True
                log.warning("%d 秒后 %d 还占着 %d 端口，再杀一次",
                            int(time.time() - gone), still, _comfy_port())
                _kill_comfy(still)
            time.sleep(0.5)
        else:
            log.error("杀了 %s 但 20 秒后 8188 仍被占着，放弃", targets)
            return False

    stream = comfy_launch.log_stream()
    try:
        subprocess.Popen(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=stream,
            stderr=stream, cwd=comfy_launch.cwd(),
            env=comfy_launch.env())
    except Exception:
        log.error("拉起 ComfyUI 失败：%s", " ".join(cmd), exc_info=True)
        return False
    finally:
        # 子进程已经拿到自己的句柄副本，父进程这份关掉（不关的话每次重启漏一个）。
        if hasattr(stream, "close"):
            try:
                stream.close()
            except Exception:
                pass

    # 只探 `/system_stats` 不够——假死时它也回 200。所以要求 **PID 变成一个新的**：
    # 新 PID = 真的是新进程，这才是「重启成功」的凭据。
    log.info("已拉起 ComfyUI，等新进程接活（最多 %.0f 秒）", timeout)
    start = time.time()
    while time.time() - start < timeout:
        pid = _comfy_pid_by_port()
        if pid is not None and pid != old:
            try:
                if requests.get(COMFYUI_URL + "/system_stats",
                                timeout=5).status_code == 200:
                    log.info("ComfyUI 强制重启完成，耗时 %.0f 秒（新 PID %d）",
                             time.time() - start, pid)
                    # 新进程里一个模型都没加载，别让「换渠道先 /free」以为还是热的。
                    with _lock:
                        _COMFY.last_skill = None
                        _COMFY.same_run = 0
                        _COMFY.total_run = 0
                    # 跨进程记录同步作废（2026-12-04），理由同上。
                    _lastrun_clear()
                    return True
            except Exception:
                pass
        time.sleep(POLL_INTERVAL)
    log.error("强制重启后 %.0f 秒新进程还没接活", timeout)
    return False


def _maybe_restart_for_ram():
    """可用内存过低就重启 ComfyUI，把它占的内存真正还回去。

    **为什么必须重启、而不是打 /free**：`/free` 只做
    `model.to(offload_device)`——把权重从显存搬到 CPU，**不删**。所以进程
    RSS 一个字节都不降（2026-09-27 实测 8025 → 8025 MB），而它的常驻内存
    每张图涨约 600MB、只涨不落。挤干物理内存之后的症状是「卡」不是「崩」：
    GGUF 每次从磁盘重读（5.5 秒 → 68 秒）、采样卡在 0/N 一百秒，整机跟着
    换页。重启是唯一有效的止血。

    调用点在 worker 里、**每跑完一张检查一次**——内存是按张涨的，所以按张
    看。队列空的时候重启最划算（没人在等）；队列不空也得重启，否则下一张
    照样卡死，后面排队的全陪葬。

    代价：重启会丢掉 ComfyUI 里已加载的模型，下一张要重新加载（十几秒到
    一分钟）。这是拿时间换「不卡死」。
    """
    global _restart_why
    if COMFY_MIN_FREE_RAM_GB <= 0:
        return                       # 功能关掉了
    # 别的进程正在用 ComfyUI（漫画工作台）→ 这一轮别诊断也别动手：重启会把
    # 对方那一格掐断，而内存水位是「全场空闲时」才有意义的账（2026-10-18）。
    if comfy_gate.busy_others():
        return
    now = time.time()
    if now - _COMFY.last_restart_try < COMFY_RESTART_MIN_GAP:
        return                       # 刚试过，别反复折腾（也防失败后每张刷日志）
    free = _free_ram_gb()
    if free is None or free >= COMFY_MIN_FREE_RAM_GB:
        return
    # 成败都记：不记的话重启被拒时会每张图重试一次，日志刷屏还白等 3 秒。
    _COMFY.last_restart_try = now
    log.warning("系统可用内存只剩 %.1fGB（低于 %.1fGB 水位），重启 ComfyUI 释放",
                free, COMFY_MIN_FREE_RAM_GB)
    _restart_why = "ram:%.1f" % free
    _restart_comfy()


def _maybe_restart_for_clean_start(job):
    """这个渠道要「干净的 ComfyUI」才跑得动：显存/内存不够就先重启一次。

    跟 _maybe_restart_for_ram 的区别：那条是**事后**（跑完一张发现内存被啃低
    了才补），这条是**事前**（明知道这个渠道要 10.5GB，先看够不够再说）。只有
    事前才拦得住——事后重启的时候那张图已经超时失败了。

    2026-10-04：新增**内存**这一路。原来的 CLEAN_START_SKILLS 只看显存，而 qwen
    崩的是内存——10-04 03:40 那次现场：提交时内存余 4.0GB（高于全局 3.0 水位，
    放行），跑起来 qwen 一口吃掉 10GB+，03:40:55 掉到 0.5GB、ComfyUI 被系统杀，
    180s 超时失败。全局 3.0GB 那条水位是给 5.4GB 的 anima 定的，**跟 qwen 不在
    一个量级**（当天日志里「内存余 0.1/0.3/0.5GB」反复出现，全是 qwen）。

    两个「不折腾」的早退：读不到数（None）时什么都不做——那种情况下
    ComfyUI 多半已经不在了，重启请求同样发不出去，还不如照常提交，让 _notice
    去说一句「ComfyUI 没在线」，比在这里白等 180 秒诚实。

    每张图最多重启一次（只在提交前判一次），所以不会退化成重启循环——即使
    重启完还是不够，也只是这一张照常提交、照常可能超时。
    """
    global _restart_why
    skill = job.skill or ""
    need_vram = CLEAN_START_SKILLS.get(skill) or 0
    need_ram = CLEAN_START_RAM.get(skill) or 0
    if need_vram <= 0 and need_ram <= 0:
        return
    vram, ram = _free_vram_gb(), _free_ram_gb()
    # 水位取「更紧的那个先满足」：两边都要够才放行，但先报出来的是差得最远的
    # 那个，日志里一眼能看出到底是哪一边卡住了。
    lack = ""
    if need_vram > 0 and vram is not None and vram < need_vram:
        lack = "要 %.1fGB 显存，现在只剩 %.1fGB" % (need_vram, vram)
    elif need_ram > 0 and ram is not None and ram < need_ram:
        lack = "要 %.1fGB 内存，现在只剩 %.1fGB" % (need_ram, ram)
    if not lack:
        return
    log.info("%s 开跑前%s——先重启 ComfyUI 要一个干净状态再跑", skill, lack)
    _restart_why = "clean:%s" % skill
    _restart_comfy()


# 恢复前「卡已经满了」的兜底线（GB）。2026-12-07 加。
#
# ⚠️ 这**不是** CLEAN_START_* 那两张「按提交时水位猜死区」的表复活——那两张
# 已被 275 次采样否决、保持为空（见上面那段）。这条只认一个事实：空闲显存
# 不到 1.5GB 时，这张必然是在上一张的残渣上开跑。当天 10:41:38 那单就是这么
# 开的：整卡已用 12142/12227MB，moss-qunyou 跑 214 秒后失败、一个文件都没写出来。
#
# 只挂在**重启后的恢复**这一条路径上（`_restore_queued`）：那是启动时的一次性
# 动作，不像逐张检查那样会退化成重启循环（12-06 那 16 次连着重启把卡逼到 TDR）。
FULL_VRAM_FLOOR_GB = 1.5


def _restart_if_vram_full():
    """显存几乎占满了就先重启一次 ComfyUI；返回是否动了手。

    读不到数（None）时什么都不做——那种情况下 ComfyUI 多半已经不在了，
    重启请求同样发不出去，让 `_notice` 说「没在线」比在这里白等诚实。
    """
    global _restart_why
    free = _free_vram_gb()
    if free is None or free >= FULL_VRAM_FLOOR_GB:
        return False
    now = time.time()
    if now - _COMFY.last_restart_try < HEAVY_SWITCH_RESTART_GAP:
        log.info("显存只剩 %.1fGB，但 %.0f 秒前刚重启过，这次不重启",
                 free, now - _COMFY.last_restart_try)
        return False
    log.warning("显存只剩 %.1fGB（卡已占满），先重启 ComfyUI 要干净显存再开跑",
                free)
    _restart_why = "full:%.1f" % free
    return _restart_comfy()


def _is_heavy_skill(skill):
    """渠道是不是「很吃显存」的那一族（按前缀，整族算）。"""
    return str(skill or "").lower().startswith(HEAVY_SKILL_PREFIXES)


# 同一族的渠道变体（2026-12-10 用户拍板：「anima 渠道就是同一族的呀」）。
# `_maybe_restart_for_heavy_switch` 原来是按 skill **全名**比较，于是
# `anima-line → anima-2s` 也被算成「换了渠道」→ 每张图都重启一次 ComfyUI。
# 实测 12:33~12:59 半小时里 `已重启完成` 记了 14 次（平均两分钟一次），
# 而频繁重启正是 12:47 那次事故的温床：reboot 发出去时旧进程手上那张 qwen
# 还在跑（50.57 秒后才 `Prompt executed`），新实例同时抢 8188，旧实例的
# listen socket 被打成 `[WinError 64] 指定的网络名不再可用`，端口死掉、
# 进程和 8GB 显存焊住，之后所有任务只能撞「ComfyUI 没在线」。
#
# 这两条 anima 变体共用 silvermoonmixAnimaEvolved 系底模和同一批 LoRA，两段
# 采样只是裁剪不同，进程里驻留的权重几乎一样 —— 同族互切没有重启的必要。
# 归族只放宽「要不要重启」这一个判断，显存不够那条闸（`free >= need`）照旧
# 兜底，真装不下还是会重启。
SKILL_FAMILIES = (
    # (族名, 前缀组)；前缀按小写匹配，`anima_` 那句是给 `_anima_*` 老目录留的
    ("anima", ("anima-", "anima_")),
    # 2026-12-19：MOSS 画风库编号渠道按底模族归族——rs-01 → rs-02 只是换
    # LoRA 组合（底模同一份），同类小图没必要每换一个画风就重启 ComfyUI；
    # rs ↔ gf ↔ yume 底模不同，族名不同 → 照旧算换渠道（重的照规则重启）。
    ("moss-style-rs", ("rs-",)),
    ("moss-style-gf", ("gf-",)),
    ("moss-style-yume", ("yume-",)),
)


def _skill_family(skill):
    """渠道归族名：同族变体之间不算「换渠道」。

    认不出的渠道返回自己的全名 —— 也就是维持原来「全名不同就重启」的口径，
    不会因为归族把不该省的省掉。
    """
    s = str(skill or "").lower()
    for fam, prefixes in SKILL_FAMILIES:
        if s.startswith(prefixes):
            return fam
    return s


def _maybe_restart_for_heavy_switch(job):
    """渠道切换只要沾到重渠道（重↔重、重→轻、轻→重）就先重启一次 ComfyUI。

    2026-11-14 用户拍板收紧口径：原来只在「切进重渠道」时重启（轻渠道直接
    return），漏了**重→轻**——krea2 跑完切 silver，旧进程里还压着 krea2 的
    权重，内存 16G 本来就紧，不重启的话下一张要拖着残留跑，实测慢 90~100 秒；
    重启只要十几秒，把内存真正还回去，是这台机器上的最优解。所以口径改成
    「**上一张或本次任何一边是重渠道，且渠道变了**就重启」：

      - 重→重（krea2 → moss）：两边都重，重启；
      - 轻→重（anima → qwen）：本次重，重启；
      - 重→轻（krea2 → silver）：上一张重，重启；
      - 轻→轻（anima → sd）：两边都轻，**不重启**（残留叠得慢，交给
        COMFY_RELEASE_AFTER_SAME / 内存水位兜底）。

    三条同时满足才动手：
      1. 本次渠道或上一张渠道至少一个是重渠道；
      2. `_COMFY.last_skill` 有值——冷启动 / 刚重启完本来就是干净进程，不用再开；
      3. 上次渠道 != 本次渠道。同渠道连画不在这里管，交给
         `_maybe_release_for_switch` 的 `COMFY_RELEASE_AFTER_SAME`。

    放在 `_maybe_release_for_switch` 之前：`_restart_comfy()` 成功后会把
    `last_skill / same_run / total_run` 清零，下游看到 `prev is None` 就不会再
    补一发没用的 `/free`；同一批漫画的后续格子因为 `last_skill` 已被下游记回
    本次渠道，整批只会触发这一次。

    漫画工作台正持锁跑图时 `_restart_comfy()` 会自己避让并返回 False；这时不
    阻断提交，下游换渠道 `/free` 兜底，宁可这一轮不重启也不打断别人的格。
    """
    global _restart_why
    skill = job.skill or ""
    prev = _COMFY.last_skill
    if not prev or prev == skill:
        return
    # 同族变体（2026-12-10）：anima-line ↔ anima-2s 这类只在采样裁剪上不同的
    # 兄弟渠道，权重几乎一样，重启纯属浪费（半小时 14 次）。判据放在重渠道
    # 判定**之前**：同族哪怕两边都重也不重启。
    fam = _skill_family(skill)
    if fam == _skill_family(prev):
        log.info("渠道 %s → %s 同族（%s），不重启 ComfyUI，残留交给下游 /free",
                 prev, skill, fam)
        return
    if not (_is_heavy_skill(skill) or _is_heavy_skill(prev)):
        return
    # ① 冷却：刚重启过就别再来一次（2026-12-06）。当天 16 次强杀里有一半是
    # 两三分钟内连着来的，最后一次直接撞上 TDR 蓝屏。冷却期内照样提交，
    # 残留交给下游 `/free` 和内存水位兜。
    now = time.time()
    if now - _COMFY.last_restart_try < HEAVY_SWITCH_RESTART_GAP:
        log.info("渠道切换 %s → %s 沾到重渠道，但 %.0f 秒前刚重启过，"
                 "这次只 /free 不重启", prev, skill,
                 now - _COMFY.last_restart_try)
        return
    # ② 显存够就不重启：读 ComfyUI 自己报的余量，够装下一套权重就只 /free。
    # `_free_vram_gb` 读的是上一张跑完、模型还驻留时的数，正好反映「残留有多脏」。
    # 读不到（ComfyUI 卡死）就当不够，老老实实重启。
    need = (QWEN_SWITCH_MIN_FREE_VRAM_GB if str(skill).lower().startswith("qwen")
            else HEAVY_SWITCH_MIN_FREE_VRAM_GB)
    free = _free_vram_gb()
    if free is not None and free >= need:
        log.info("渠道切换 %s → %s 沾到重渠道，但显存还余 %.1fGB（够 %.1fGB），"
                 "只 /free 不重启", prev, skill, free, need)
        return
    log.info("渠道切换 %s → %s 沾到重渠道（显存余 %s），先重启 ComfyUI 要一个干净进程",
             prev, skill, "?" if free is None else "%.1fGB" % free)
    _restart_why = "heavy:%s->%s" % (prev, skill)
    if not _restart_comfy():
        log.warning("切进 %s 前的重启没成（被占用或没回来），照常提交；"
                    "下游换渠道 /free 兜底", skill)


def _send_image_bytes(target, target_id, path):
    """直接发一张本地文件（NAI 这种不走 ComfyUI 的图用）。"""
    from app.features.qq import api as qq_api
    qq_api.send_image(target, target_id, path)


def _process_nai(job):
    """NAI 云端生图分支：完全不碰 ComfyUI。

    图由 NovelAI 的服务器直接出（群主独立 token），worker 只负责把字节发回
    原会话。job.workflow 在这里其实是 prompt 字符串（enqueue 时这么塞的）。
    """
    try:
        from app.features.image import nai
        i2i = getattr(job, "nai_i2i", None)
        if i2i:
            # 图生图的尺寸**跟着源图走**（prepare_image 算好并快照进 i2i），
            # 跟渠道横竖无关；缺尺寸的老快照退回竖版兜底。
            png = nai.generate_img2img(
                job.workflow, i2i["image"], strength=i2i.get("strength"),
                width=i2i.get("width", nai.NAI_WIDTH),
                height=i2i.get("height", nai.NAI_HEIGHT))
        else:
            # 文生图看渠道：`nai_wide` 出横版 1216×832；入队时快照说本轮原话
            # 带「横屏 / 横版 / 横图」也走横版（用户口径：「说 nai 横屏」=
            # nai_wide，见上面那段注释）。**读快照不现读原话**——worker 线程
            # 里读不到，见 Job.landscape。
            png = nai.generate(
                job.workflow,
                wide=(job.skill == "nai_wide" or job.landscape))
    except Exception as exc:
        job.error = exc
        log.warning("NAI 生图失败 %s %s：%s", job.target, job.target_id, exc)
        _notice(job)
        return
    job.skill_done = True
    if job.target is None:
        # NAI 仅限 QQ 群，正常走不到这里（generate_image 已挡 web）；保险起见
        # 仍把图落盘，网页侧可下载。job.entry 直接放文件路径。
        from app.features.image import out as image_out
        job.entry = {"images": [image_out.save_bytes(png, "png", "nai")]}
        return
    try:
        from app.features.image import audit as image_audit
        from app.features.image import out as image_out
        path = image_out.save_bytes(png, "png", "nai")
        # 审核闸门。拦下时**不设 job.error**：图确实出出来了，只是没过审，
        # 而且 image_audit 已经回过一句提示了，再报错是重复。
        if not image_audit.allow_send(
                path, QQ_AGENT_ID, job.target, job.target_id,
                meta={"tag": job.tag, "skill": job.skill or "", "seed": None,
                      "caption": "", "file": "",
                      "prompt": job.workflow or ""}):
            log.info("NAI 生图被审核拦下，未发回 %s %s",
                     job.target, job.target_id)
            return
        _send_image_bytes(job.target, job.target_id, path)
        log.info("NAI 生图完成已发回 %s %s（耗时 %.1f 秒）",
                 job.target, job.target_id, _elapsed(job))
    except Exception as exc:
        job.error = exc
        _notice(job, stage="send")


def _store_queued(job):
    """入队即把**整张任务**落盘（2026-12-05 用户拍板：队列要能重启恢复）。

    跟 `_ledger_queued` 的区别：那条只记「哪张没画成」，救不回任务本身
    （不存 workflow、不存源图）；这条存够了重跑所需的全部东西——workflow
    原样存（seed / lora / 尺寸 / 节点参数都已经填在里面），垫图的源图字节
    单独落成 `<tag>.png`。

    跳过口径跟 `_ledger_queued` 一致：
      · `quiet`（扮演态配图）——投递权在调用方，上下文随进程消失，恢复出来
        也没人要；
      · NAI——云端同步 HTTP，重启后既没任务可等、源图 base64 又有几 MB。

    网页端（跑图台 / 工作台）的任务带 `web_job` 标记：它们由 routes 那层
    `_JOBS` 台账负责重建（从 job 参数重新 build workflow），这里只落一份
    备份但**恢复时跳过**，否则两边各恢复一遍就是画两张。

    落盘失败只记日志——存档是保险，不能反过来把出图搞挂。
    """
    if getattr(job, "skill", None) in NAI_SKILLS \
            or getattr(job, "quiet", False):
        return
    # 网页端（跑图台 / 工作台）的任务由 routes 的 `_JOBS` 台账自己存档、自己
    # 重建——它存的是 job 参数（比这里更全，源图就是 data URL）。这里再存一份
    # 是死数据，而且 `_run` 入队后会把 `job.tag` 改成网页任务号，`_ledger_done`
    # 拿新 tag 删不到旧档，只会越积越多，重启时还会被当成 QQ 任务再画一遍。
    if getattr(job, "web_job", ""):
        return
    tag = getattr(job, "tag", "")
    if not tag:
        return
    try:
        from app.features.image import queue_store
        rec = {
            "tag": tag,
            # 重跑的唯一依据：seed / lora / 尺寸 / 节点参数都填在里面了，
            # 原样塞回 `Job` 就能再提交一次。
            "workflow": job.workflow,
            "target": job.target,
            "target_id": job.target_id,
            "owner": getattr(job, "owner", "") or "",
            "skill": job.skill or "",
            "prompt": job.prompt or "",
            "seed": job.seed,
            "intent": job.intent or "",
            "landscape": bool(job.landscape),
            "batch": job.batch or None,
            "out_dir": job.out_dir or "",
            "comfy_down": bool(job.comfy_down),
            "reply_to": job.reply_to or "",
            "at_user": job.at_user,
            "i2i_name": job.i2i_name or "",
            "i2i_blob": bool(job.i2i_src),
            "priority": bool(getattr(job, "priority", False)),
            "anima_draw": job.anima_draw,
            "weight": job.weight,
            "seq": job.seq,
            "gseq": job.gseq,
            "lock_key": list(job.lock_key) if job.lock_key else None,
            "created": job.created,
            "pid": os.getpid(),
            # 网页端托管的任务在这里留个号：恢复时跳过，交给 routes 的
            # `_JOBS` 台账重建（见函数头）。
            "web_job": getattr(job, "web_job", "") or "",
        }
        queue_store.save(rec, blob=job.i2i_src)
    except Exception:
        log.warning("排队任务存档失败（不影响出图）", exc_info=True)


def _ledger_queued(job):
    """入队即记一条 `queued` 轻记录（2026-11-26 用户拍板「第一步」）。

    只为了让重启后能说一句「你之前排的这几张没画成」——**不存 workflow、
    不存源图 base64**，几十字节，救不回任务本身（理由见 job_ledger 模块头）。

    跳过 quiet / NAI，与 `_ledger_add` 同一口径：前者上下文随进程消失、
    后者云端同步，重启后都没有「告诉谁」的意义。
    """
    if getattr(job, "skill", None) in NAI_SKILLS \
            or getattr(job, "quiet", False):
        return
    # 网页端托管的单由 routes 的 `_JOBS` 台账自己存档/重建，队列层不记
    # 这份账本——否则跑完任务号被换成 GP 号，收尾按新号删不到旧记录，
    # 残档留到重启会被当成没跑完重画一张（与 `_store_queued` 同款跳过口径）。
    if getattr(job, "web_job", ""):
        return
    if not getattr(job, "tag", ""):
        return
    try:
        from app.features.image import job_ledger
        job_ledger.add({
            "tag": job.tag,
            "state": job_ledger.STATE_QUEUED,
            "pid": os.getpid(),
            "target": job.target,
            "target_id": job.target_id,
            # 归属（2026-12-10）：网页任务在这里原本是彻底无主的——target
            # 是 "web"、target_id 是空，状态页只能写「网页」。往后写进
            # pending_jobs.json，重启恢复后仍能说清是谁排的。
            "owner": getattr(job, "owner", "") or "",
            "skill": job.skill or "",
            "prompt": job.prompt or "",
            "created": job.created,
        })
    except Exception:
        log.warning("排队记录写入失败（不影响出图）", exc_info=True)


def _ledger_add(job):
    """把「已提交、还没投递完」的任务记进账本（重启后靠它捞图补发）。

    只记本地 ComfyUI 渠道、且不记 quiet——理由见 app/job_ledger.py 的模块注释。
    落盘失败只记日志：账本是保险，不能反过来把出图搞挂。
    """
    if job.skill in NAI_SKILLS or getattr(job, "quiet", False):
        return
    pid = getattr(job, "prompt_id", None)
    if not pid:
        return
    try:
        from app.features.image import job_ledger
        job_ledger.add({
            "tag": job.tag,
            "prompt_id": pid,
            "target": job.target,
            "target_id": job.target_id,
            "owner": getattr(job, "owner", "") or "",
            "skill": job.skill or "",
            "prompt": job.prompt or "",
            "seed": job.seed,
            "created": job.created,
            "submitted": time.time(),
        })
    except Exception:
        log.warning("任务账本写入失败（不影响本次出图）", exc_info=True)


def _ledger_done(job):
    """任务终结（投递完 / 失败 / 超时 / 取消都算）→ 从两份账本划掉。幂等。

    `_finish` 是所有终态的**唯一出口**，所以排队存档也在这里删：留着它，
    下次重启会把一张早就出过的图再画一遍。

    删档认 `store_tag`（入队那一刻的真名），不是 `tag`：调用方可能把 tag 改名
    （moss 台改成「任务名#页号」），拿改后的名字删，文件根本不存在。
    """
    tag = getattr(job, "store_tag", "") or getattr(job, "tag", "")
    if not tag:
        return
    try:
        from app.features.image import job_ledger
        job_ledger.remove(tag)
    except Exception:
        log.warning("任务账本清理失败（重启后可能重投一张）", exc_info=True)
    try:
        from app.features.image import queue_store
        queue_store.drop(tag)
        # 改过名的也清一遍（幂等）：万一是老版本留下的、按新名存过档。
        now_tag = getattr(job, "tag", "")
        if now_tag and now_tag != tag:
            queue_store.drop(now_tag)
    except Exception:
        log.warning("排队存档清理失败（重启后可能重画一张）", exc_info=True)


_DEFERRED_LOCAL = remote_3060.DEFERRED_TO_LOCAL


def _dec_per_session(chan, job):
    pkey = getattr(job, "_per_session_key", None) or _person_of_job(job)
    n = chan.per_session.get(pkey, 0) - 1
    if n > 0:
        chan.per_session[pkey] = n
    else:
        chan.per_session.pop(pkey, None)


def _handoff_remote_to_local(job):
    """3060 超时/离线：干净交回本地 _COMFY 重跑一次（不重复扣额度、tag 不变）。

    不调用 _finish（本地最终跑完时才统一 _finish），名额从远程通道挪到本地，
    重新登记 comfy_gate 票号与跨进程待跑计数。
    """
    job.remote_retried = True
    job.remote_node = ""
    job.remote_state = ""
    job.prompt_id = None
    job.comfy_started = None
    job.started = None
    job.error = None
    job.ticket = ""
    with _lock:
        if job in _GPU3060.queue:
            _GPU3060.queue.remove(job)
        elif job in _GPU3060.running:
            _GPU3060.running.remove(job)
        _dec_per_session(_GPU3060, job)
        job.chan = _COMFY
        pkey = _person_of_job(job)
        job._per_session_key = pkey
        _COMFY.per_session[pkey] = _COMFY.per_session.get(pkey, 0) + 1
        _COMFY.queue.append(job)
    job._pending_counted = False
    job.gseq = comfy_gate.alloc_seq()
    job.ticket = comfy_gate.register_ticket(
        job.gseq, priority=getattr(job, "priority", False))
    job._pending_src = _src_bucket()
    comfy_gate.add_pending(1, job._pending_src)
    _store_queued(job)
    _COMFY.wake.set()
    _ensure_worker()
    return True


def _remote_fail_notice(job, exc):
    if not getattr(job, "quiet", False) and not getattr(job, "stopped", False):
        _notice(job)


def _delivery_hooks():
    from types import SimpleNamespace
    return SimpleNamespace(
        output_images=output_images, comfy_body=comfy_out.body_for,
        send_image=_send_image, notice=_notice,
        notify_batch_blocked=_notify_batch_blocked,
        notify_random_blocked=_notify_random_blocked,
        image_log=image_log, elapsed=_elapsed, process=process)


def _deliver_remote_outputs(job, entry):
    failed = comfy_failure(entry)
    if failed:
        node, detail = failed
        job.error = ComfyFailed(detail=detail, node=node)
        job.skill_done = False
        log.warning("3060 远程 ComfyUI 执行失败 %s %s：%s",
                    job.skill or "?", job.tag or "", detail)
        if not job.quiet:
            _notice(job)
        return None
    return job_deliver.deliver_outputs(job, entry, _delivery_hooks())


def _process_remote_3060(job, quiet):
    from app.features.image import remote_3060 as rmod
    deps = rmod.RemoteDeps(
        landscape_wf=lambda j, wf: landscape_workflow(wf),
        timeout_for=task_timeout,
        handoff_local=_handoff_remote_to_local,
        deliver=_deliver_remote_outputs,
        fail_notice=_remote_fail_notice,
        queue_timeout=REMOTE_3060_QUEUE_TIMEOUT,
        run_timeout_floor=REMOTE_3060_MIN_RUN_TIMEOUT,
        disconnect_grace=30.0)
    return rmod.process_remote(job, deps)


def process(job):
    """跑一个任务：提交 → 限时等出图 → 发回原会话 / 存给网页侧。

    独立成函数是为了能同步调用（测试直接调它，不依赖真线程）。
    """
    global _restart_why
    job.started = time.time()       # 排队到此为止，后面都算「画这张用了多久」
    # 静默出图（2026-10-16，扮演态配图）：失败一律**不吭声**。聊天里每隔几秒
    # 就冒一句「图没画出来 / 排队的人太多」，比干脆不画还扫兴——用户要的是
    # 图片当附赠，不是每轮一条报错。手搓的 Job（老测试）没有这个属性。
    quiet = bool(getattr(job, "quiet", False))
    # NAI 云端生图：完全不碰 ComfyUI（token 是群主独立的，图由 NovelAI 出）。
    if job.skill in NAI_SKILLS:
        return _process_nai(job)
    if _channel_of_job(job) is _GPU3060:
        return _process_remote_3060(job, quiet)
    # 显存探针（2026-11-29）：从提交前到 `_finish` 全程 200ms 采一次整卡 used。
    # 同一个 job 只挂一次——超时 / 掉线会递归重跑 `process`，重跑期间峰值要
    # 接着算，不能重新开一段（否则峰值只剩最后一段）。NAI 上面已经分流走了。
    if getattr(job, "_vram_probe", None) is None:
        try:
            job._vram_probe = vram_probe.job_start(
                job, chan=_channel_of_job(job).name)
        except Exception:                        # noqa: BLE001
            job._vram_probe = False
    # 用户已经终止（2026-11-23）：连「换渠道 /free」「等 ComfyUI 上线」都别做，
    # 直接收工——见 Job.stopped。
    if getattr(job, "stopped", False):
        job.error = Cancelled("用户终止了这个任务")
        return
    # 跨进程对齐（2026-12-04）：把本进程的记忆换成 ComfyUI 里**真实**装着的
    # 渠道。网页和 QQ 各记各的，交替提交时谁都看不见对方刚跑过什么——而这里
    # 已经持着 `comfy_gate` 的锁，读到的就是对手最后提交的那一个渠道。
    # 读不到（首次 / 刚重启过）就保持进程内原值，行为与从前完全一致。
    _seen = _lastrun_read()
    if _seen:
        with _lock:
            _COMFY.last_skill = _seen
    # 放在换渠道 /free 之前：两条重启成功后 _COMFY.last_skill 会被清成 None
    # （新进程里一个模型都没加载），换渠道那条就不会再打一次没用的 /free。
    # `clean_start` 是按水位的老机制（当前两表为空，恒不动手）；
    # `heavy_switch` 是 2026-11-08 新加的按渠道切换事件。
    _maybe_restart_for_clean_start(job)
    _maybe_restart_for_heavy_switch(job)
    _maybe_release_for_switch(job)
    _maybe_release_for_low_vram()
    try:
        # 横屏：入队时快照的 `job.landscape`（见 Job.landscape 那段）。放在
        # `_queue_prompt` 之前、而不是 `_generate_image` 里，是为了连静默重抽
        # 那条「重建 job.workflow 再递归调 process」的路径也一起覆盖——
        # 快照存在 job 上，重抽几次都对调得一样。
        wf = (landscape_workflow(job.workflow) if job.landscape
              else job.workflow)
        # 默认挂载 LoRA（2026-11-07）：渠道级的底层风格，`config/default_loras.json`
        # 里按组配置。放在这里而不是各渠道的 build 里——所有入口（QQ / 网页 /
        # 漫画 / 重抽）最后都从这里提交，一处覆盖全部。
        # 插在 UNETLoader 与消费者之间，角色 LoRA（char_loras，build 时已插）
        # 会落在它的下游，互不干扰。
        try:
            from app.features.image import default_loras
            wf = default_loras.apply(job.skill, wf)
        except Exception:                             # noqa: BLE001
            log.exception("默认 LoRA 装填失败 %s，这一图按原样提交", job.skill)
        # 输出目录（2026-10-18）：把 SaveImage 的前缀改成 `<会话>/<渠道>/<原名>`，
        # 让 ComfyUI 自己往子目录里写（它建目录）。**每张图只改这一处**——
        # 所有渠道、所有入口（QQ / 网页 / 漫画）最后都从这儿提交。
        # 静默重抽会重建 job.workflow 再递归进来，stamp 幂等，不会叠目录。
        body = comfy_out.body_for(job)
        if body:
            wf = comfy_out.stamp(wf, body)
        # 用户已经终止（2026-11-23）：**别提交**。上面那几步（换渠道 /free、
        # 等 ComfyUI 上线、装 LoRA）都可能耗上一两分钟，期间点了终止的话，
        # 原来会照样提交、照样画完、照样投递——这就是「终止了还在跑」。
        # 提前一步接到交作业之前，比事后去 ComfyUI 里掐它干净得多。
        if getattr(job, "stopped", False):
            job.error = Cancelled("用户终止了这个任务")
            return
        job.prompt_id = _queue_prompt_retry(wf, quiet=quiet)
        # ComfyUI 收下了 = 采样从这里开始算。「已跑」用这个点，不用 `started`
        # ——后者含等独占锁的那几分钟，会让一张刚开画的图显示成「已跑 3 分」。
        job.comfy_started = time.time()
        # 跨进程记录（2026-12-04）：ComfyUI 收下这张，就一定开始加载这个渠道的
        # 权重了，记下来给另一个进程看——它下一张进来才知道要不要先重启。
        _lastrun_note(job.skill)
    except Exception as exc:
        job.error = exc
        if not quiet:
            _notice(job)
        return
    # 编号回填（2026-11-23）：跑图台要知道「这一张到底交没交给 ComfyUI」，
    # 才能去探它还在不在队列里。回调是可选钩子，出错不影响出图。
    _sink = getattr(job, "_pid_sink", None)
    if callable(_sink):
        try:
            _sink(job.prompt_id)
        except Exception:
            log.warning("回填 prompt_id 失败（%s）", job.tag or "", exc_info=True)
    # 提交成功、拿到 prompt_id 之后才记账：账本要的就是这个 id，没它既认不出
    # ComfyUI 里是哪张图，也没法在重启后把结果捞回来。
    _ledger_add(job)

    try:
        # 中断信号只在 job 真带着它时才往下传：老调用方（和测试里手搓的 Job /
        # 替身）没有这个属性；Mock 上取属性什么都拿得到、`is_set()` 还是真值，
        # 不认类型的话每一张都会立刻被判成"已中断"。
        _abort_ev = getattr(job, "cancel", None)
        # 漫画批次要盯 ComfyUI 是否中途掉线：一本 10 格串行，每格等满 180 秒
        # 再判死会把整本拖成半小时。QQ / 网页单张保持原样，少一次探活。
        _watch = getattr(job, "batch", "") == "comic"
        if isinstance(_abort_ev, threading.Event):
            if _watch:
                entry = wait_done(job.prompt_id, task_timeout(job),
                                  abort=_abort_ev, watch_comfy=True)
            else:
                entry = wait_done(job.prompt_id, task_timeout(job),
                                  abort=_abort_ev)
        else:
            if _watch:
                entry = wait_done(job.prompt_id, task_timeout(job),
                                  watch_comfy=True)
            else:
                entry = wait_done(job.prompt_id, task_timeout(job))
    except Cancelled as exc:
        # 用户点「中断全部」（2026-10-22）：定向中断掉 ComfyUI 里这一张，等它
        # ⚠️ 2026-11-23：单格 / 单张「终止」走的是 job.stopped，worker 收尾时
        # 已经掐过一遍了；这里保持原样，只负责让 wait 立刻返回。
        # 退场，直接收工。**不走下面超时那条路**——那条会判「状态不对」然后
        # 重启 ComfyUI，可我们只是自己不想画了，重启纯属连累别人。
        _abort(job.prompt_id)
        _wait_comfy_idle()
        job.error = exc
        log.info("已中断正在画的那张（%s %s）", job.skill or "?", job.tag or "")
        return
    except ComfyGone as exc:
        # 等图期间 ComfyUI 重启：先把这张的账本清掉，再等它回来重画同一张。
        # 不做 `_abort`：进程都离线了，/interrupt 只会再等一轮超时。漫画
        # 批次只重试一次，避免 ComfyUI 反复崩时一本 10 格无限拖。
        _ledger_done(job)
        comfy_progress.forget(job.prompt_id)
        if _watch and getattr(job, "comfy_gone_retries", 0) < 1:
            job.comfy_gone_retries = getattr(job, "comfy_gone_retries", 0) + 1
            log.warning("等图时 ComfyUI 掉线，等它回来重画这张（%s %s）",
                        job.skill or "?", job.tag or "")
            if wait_comfy_up():
                return process(job)
        job.error = exc
        if not quiet:
            _notice(job)
        return
    except TooSlow as exc:
        # 每步都在换页：不是「画得慢」，是 ComfyUI 的内存被吃干了（`/free` 只把
        # 权重搬回 CPU、进程 RSS 一字节不降，所以只有重启真的有效）。
        #
        # 2026-10-28 用户拍板：**自己重启再重画同一张**，别把这单判死、更别写
        # 「等群主清理一下」让用户去手动处理。重画用同一个 seed / 同一份工作流，
        # 出来后就是这张图本来该有的样子。
        _abort(job.prompt_id)
        _wait_comfy_idle()
        comfy_progress.forget(job.prompt_id)
        tries = getattr(job, "slow_restarts", 0)
        _restart_why = "slow:%s" % (job.skill or "?")
        if tries >= SLOW_RESTART_RETRIES or not _restart_comfy():
            job.error = exc
            log.warning("采样降到 %.1f s/步，重启后仍没恢复，放弃这张（%s）",
                        getattr(exc, "sit", 0) or 0, job.skill or "?")
            if not quiet:
                _notice(job)
            return
        job.slow_restarts = tries + 1
        log.warning("采样降到 %.1f s/步（阈值 %.1f），ComfyUI 已重启，"
                    "重画这张（%s %s）", getattr(exc, "sit", 0) or 0,
                    SLOW_STEP_SIT, job.skill or "?", job.tag or "")
        return process(job)
    except TimeoutError as exc:
        # 关键：中断 + 从队列摘掉 + 释放显存。串行队列下「当前正在执行」的
        # 就是我们这一张，所以 /interrupt 是准的——这也是改成全局串行之后
        # 才敢用它（从前不知道在跑的是不是自己的图，只能干等）。
        _abort(job.prompt_id)
        # /interrupt 是异步的：ComfyUI 要等当前节点跑完这一步才真正停下，
        # 这期间提交的新任务只会被排进它的 pending。在这里等到 running 清空、
        # 显存真的腾出来，才把下一个任务交出去——不靠盲等固定秒数。
        idle = _wait_comfy_idle()
        # 超时有两种：画得慢，或者 ComfyUI 中途没了。探一下就能分辨（09-30
        # 实测：ComfyUI 01:19:41 崩了，01:24:00 那张却报「画超时了…麻烦重新
        # 生成一次」，对方照着重试也不会成）。探活放在 _wait_comfy_idle 之后
        # ——那张图的中断/清理先跑完，之后进程还在不在才是真信号。
        alive = _comfy_up()
        if alive:
            # 只要 ComfyUI 还活着就清一次——两种成因都算数：
            # ① **退不了场**（not idle）：卡在一次不返回的 CUDA 调用里
            #    （TDR / 僵尸），`/interrupt` 设的协作标志它永远读不到，
            #    后面每一张都会撞上同一个忙队列、逐张超时；
            # ② **退场了、但这张烧满了时限**（idle）：说明机器
            #    状态已经不对了。2026-10-03 实测的级联：03:05:09 超时（内存
            #    还有 6.3GB）之后，03:08:19 紧接着又超时（内存 0.1GB）——
            #    第一张慢死，第二张接着死。清一次比继续往下塞划算。
            # 两种情况 ComfyUI 都**不会自己好**。
            # ⚠️ 真挂了（not alive）**不能**重启：`_restart_comfy` 会白等满
            # COMFY_RESTART_WAIT(180s) 才放弃，而下一张本来也只会撞上
            # 「ComfyUI 没在线」——那句话比这里诚实。
            why = ("被中断后 %.0f 秒仍未退场（活着但卡住）" % COMFY_IDLE_WAIT
                   if not idle else
                   "退场了，但这张烧满了 %.0f 秒（状态已不对）" % task_timeout(job))
            log.warning("ComfyUI %s，重启它", why)
            _restart_why = "stuck:%s" % (job.skill or "?")
            _restart_comfy()
            alive = _comfy_up()      # 重启成没成，以重启后再探一次为准
        job.error = exc if alive else ComfyGone()
        if not quiet:
            _notice(job)
        return

    # 先问一句「ComfyUI 是不是自己判了失败」（2026-12-07）：执行出错时 history
    # 里照样有 entry、outputs 是空的，只看「有 entry」会把失败当跑完，最后报成
    # 「跑完了但没找到图片」，把真正的 OOM / 节点报错全吞掉。
    failed = comfy_failure(entry)
    if failed:
        node, detail = failed
        job.error = ComfyFailed(detail=detail, node=node)
        log.warning("ComfyUI 执行失败 %s %s：%s（节点 %s）",
                    job.skill or "?", job.tag or "", detail, node or "?")
        if not quiet:
            _notice(job)
        return

    return job_deliver.deliver_outputs(job, entry, _delivery_hooks())


def _finish(job):
    """还名额、把任务移出 running、唤醒等结果的网页侧。失败路径也一定要走到。

    两条通道共用这一份：通道从任务自己身上取（见 _channel_of_job），所以
    `_take` 那边不用把 chan 一层层传下来。
    """
    # 跨进程待跑计数 -1（2026-11-25 方案 A）。**放在最前面**：下面任何一条
    # return / 抛异常之前都得走到，否则这个进程的计数只增不减，别人会永远
    # 看到「前面还有 N 张」。
    #
    # 用 `job._pending_counted` 标记防重：`_finish` 在测试里会被同一个 Job 调
    # 两次（手搓 Job、_drain 的异常路径），重复减会让别人的 ahead 变小、
    # 报「已经在画了」——比多报一张伤人得多。
    if _channel_of_job(job).local and not getattr(job, "_pending_counted", False):
        job._pending_counted = True
        # 减回**入队时那一栏**（`_pending_src` 是 `enqueue` 记的）。取不到
        # （手搓的 Job / 老代码路径）就按本进程当前那一栏减，和入队口径一致。
        comfy_gate.release_pending(1, getattr(job, "_pending_src", "") or _src_bucket())
    # 摘全局票（2026-12-05 方案 A）：持锁路径 Gate.release 已经摘过，这里兜底
    # 取消 / 超时 / 没走到拿锁就终结的路径。幂等，重复摘不报错。
    if getattr(job, "ticket", ""):
        comfy_gate.drop_ticket(job.ticket)
        job.ticket = ""
    # 任务到此终结（出图投递完 / 失败 / 超时都走这里）→ 从任务账本划掉。
    # 放在最前面：下面任何一条 return 之前都得先走到，否则重启后的恢复流程
    # 会去追一张已经处理完的图。唯一的窗口是「图发出去 → 走到这里」这几毫秒，
    # 崩在这儿的结果是重启后重投一张（多给一张），比丢了强。
    _ledger_done(job)
    chan = _channel_of_job(job)
    refund = False
    with _lock:
        pkey = _person_of_job(job)
        n = chan.per_session.get(pkey, 0) - 1
        if n > 0:
            chan.per_session[pkey] = n
        else:
            chan.per_session.pop(pkey, None)
        try:
            chan.running.remove(job)
        except ValueError:
            pass                        # 没在跑（测试手搓的 Job）——不是错误
        # 只有**真出图了**的重渠道才开冷却窗。失败/超时那张已经把 ComfyUI 的
        # 队列和显存清干净了（_abort + _wait_comfy_idle），没有残留要等它散，
        # 再罚它 90 秒只是白等。云端通道不参与：它没有显存要等（见 _next_ready）。
        if chan.local and job.weight > 1 and job.skill_done:
            chan.heavy_done_at = time.time()
            log.info("重渠道 %s 跑完，%.0f 秒内不再接重活",
                     job.skill, QWEN_COOLDOWN)
        # 记一条回执：模型在 enqueue 拿到「已经排上队了」之后就**再也收不到
        # 任何消息**，全靠这条知道上一张到底出没出图（见 recent_line）。
        # ok 的判据是「真出图了」且投递没出错——图没发回会话，对群友就等于没画。
        ok = bool(job.skill_done) and job.error is None
        _recent.append({
            "target": job.target,
            "target_id": job.target_id,
            # 名额键单独记一份（2026-11-24）：群聊里 target_id 是群号，
            # 查「这个人最近出了几张」不能拿群号去比。
            "lock": _job_key(job),
            "skill": job.skill or "",
            "ok": ok,
            "err": (_reason(job.error) if job.error else ""),
            "ts": time.time(),
        })
        # 私聊每日额度：接单时扣过了，但**这张没出图**就得退回去——额度管的是
        # 「你能拿到几张图」，不是「你能让我们失败几次」。判据跟上面的 ok 同源，
        # 不另立一套，免得出现「回执说失败、额度却照扣」这种自相矛盾的状态。
        refund = job.quota_charged and not ok
        quota_source = (getattr(job, "quota_source", "") or "") if refund else ""
        quota_free = int(getattr(job, "quota_free_charged", 0) or 0) if refund else 0
        quota_bal = int(getattr(job, "quota_balance_charged", 0) or 0) if refund else 0
        if refund and quota_free == 0 and quota_bal == 0:
            # 兼容旧 job / 手搓 Job：没有分项金额时按旧口径退（免费 5 积分，
            # 余额 1 单位）。
            if quota_source == "balance":
                quota_bal = 1
            else:
                quota_free = 5
    if refund:
        # 放在锁外：退款要落盘，不该占着队列锁做磁盘 IO。
        from app.features.image import quota as image_quota
        if quota_bal > 0:
            from app.features.image import balance as image_balance
            left = image_balance.refund(job.target_id, quota_bal)
            log.info("这张没出图，退还私聊积分余额：%s 退 %d 剩余 %d",
                     job.target_id, quota_bal, left)
        if quota_free > 0:
            left = image_quota.refund(job.target_id, quota_free)
            log.info("这张没出图，退还私聊免费积分：%s 退 %d 今日已用 %d",
                     job.target_id, quota_free, left)
    # 显存探针收尾（2026-11-29）：`_finish` 是所有终态的唯一出口（出图/失败/
    # 超时/取消都走这里），所以 job_end 记在这儿。**被 TDR / 蓝屏带走的那张
    # 不会执行到这里**——jsonl 里就会剩一条没有 job_end 的 job_start，那正是
    # 「崩在哪张、当时峰值多少」的证据，别把它改成 try/finally 兜住。
    _vprobe = getattr(job, "_vram_probe", None)
    if _vprobe:
        vram_probe.job_end(_vprobe, ok=ok,
                           err=(_reason(job.error) if job.error else ""))
    job.done.set()


def _drain():
    """把**两条通道**里的任务同步跑完，不依赖 worker 线程（测试用）。

    有了它，测试就能像从前那样「调用 → 立刻断言提交了什么」，不必陪真线程
    玩时序。本地通道优先取：拆通道之前只有一条队列，测试里本地任务先入队、
    就该先跑——先取本地能让那批老用例的先后关系原样保留。
    """
    while True:
        job = (_take_nowait(_COMFY) or _take_nowait(_NAI)
               or _take_nowait(_GPU3060))
        if job is None:
            return
        _ret = None
        try:
            if not _submit_i2i_source(job):
                continue
            _ret = process(job)
        finally:
            if _ret is not _DEFERRED_LOCAL:
                _finish(job)


def _reset():
    """清空两条通道的队列与计数（测试用）。不动 worker_started——测试自己把
    _ensure_worker mock 成空操作，真线程不该被这里牵起来。"""
    with _lock:
        for chan in _channels():
            chan.queue.clear()
            chan.per_session.clear()
            chan.running = []
            chan.seq = 0
            chan.heavy_done_at = 0.0
            chan.last_skill = None
            chan.same_run = 0
            chan.total_run = 0
            chan.last_restart_try = 0.0
        _recent.clear()
    # 跨进程那条「ComfyUI 现在装的是谁」也要清（2026-12-04）：它落在 state
    # 目录里不会自己消失，留着会让下一条用例读到上一条写进去的渠道。
    _lastrun_clear()
    # 跨进程待跑计数也要归零（2026-11-25）：测试之间它落在 state 目录里不会
    # 自己消失，留着会让下一条用例读到上一条的残留。
    # 两个来源各自清（2026-11-29 分栏后同一个进程可能两个文件都有）。
    for _s in comfy_gate.PENDING_SRCS:
        comfy_gate.release_pending(comfy_gate.pending_mine(_s), _s)
    # 全局票也清掉（2026-12-05 方案 A）：测试之间落在 state 目录不自己消失，
    # 留着会让下一条用例凭空多一张「前面的单」。
    for _name in comfy_gate._tickets():
        comfy_gate.drop_ticket(os.path.join(comfy_gate.queue_dir(), _name))
    # 排队存档也要清（2026-12-05）：测试进程共用一个 state 目录，不清的话上
    # 一条用例留下的单会被下一条的 `_restore_queued` 读走，一跑全量就串味。
    try:
        from app.features.image import queue_store
        queue_store.clear()
    except Exception:
        log.warning("排队存档清理失败（清场用，不影响出图）", exc_info=True)


# ─── ComfyUI 交互 ────────────────────────────────────

class TooSlow(RuntimeError):
    """采样降级到每步几秒——提前收工，别让人干等 20 分钟。

    为什么和 `TimeoutError` 分开：成因和处置完全不同。
    - 超时 = 可能真在画，也可能 ComfyUI 卡死；要走「探活 → 决定是否重启」那条。
    - 太慢 = 进程好好的、任务也正常在推进，只是**每步都在换页**。处置是
      「重启 ComfyUI → 重画同一张」（见 `process` 的 `except TooSlow`），因为
      `/free` 只搬不删、进程 RSS 一字节不降，重启才是唯一有效的止血
      （2026-10-28 用户拍板：自己处理掉，别再让人手动重启）。

    `sit` 是实测的单步秒数，写进日志和文案里，方便下次一眼认出是不是同一回事。
    """

    def __init__(self, sit=None, steps=None):
        super().__init__()
        self.sit = sit
        self.steps = steps

    def __str__(self):
        if self.sit is None:
            return "采样太慢，已中断"
        return "采样太慢（%.1f 秒/步），已中断" % self.sit


class ComfyGone(RuntimeError):
    """等图期间 ComfyUI 掉线了——**不是**「画得慢」。

    为什么要单独一个类型：超时有两种，话术必须分开（2026-09-30 实测）。
    01:19:41 ComfyUI 原生崩溃（faulthandler 只有 C 栈），而 01:24:00 那张报给
    用户的却是「画超时了（超过 180 秒没出图），麻烦重新生成一次」——把「服务
    没了」说成「画得慢」，对方会一直重试，而重试一次也不会成。探一下就能分辨，
    不该让用户去猜。
    """

    def __init__(self, waited=None):
        super().__init__()
        # 非 None = 「提交前一共等了这么多秒它都没起来」（见 `_worker`）。
        # 与「等图等到一半它没了」区分开：后者不知道该说等了多久，只能说掉线。
        self.waited = waited

    def __str__(self):
        return "ComfyUI 掉线"


class ComfyFailed(RuntimeError):
    """ComfyUI 把这张跑失败了——history 里有 entry，但 outputs 是空的。

    为什么要单列（2026-12-07）：ComfyUI 执行出错时**也会**往 `/history` 里写
    一条 entry（`status.status_str == "error"`、`outputs` 为 `{}`），而
    `poll_once` 只认「有没有这个 prompt_id」，于是失败被当成「跑完了」，
    最后只说一句「跑完了但没找到图片」。当天 moss-qunyou 两单（峰值
    12082 / 12162MB，卡总共 12227MB）的真因（大概率 OOM）就是这么被吞掉的，
    查了半天只能从显存曲线反推。

    `detail` 是 ComfyUI 自己报的异常（`exception_type: exception_message`），
    `node` 是出错节点（`node_type` 优先，没有就用 `node_id`）。
    """

    def __init__(self, detail="", node=""):
        super().__init__()
        self.detail = str(detail or "")
        self.node = str(node or "")

    def __str__(self):
        if self.node and self.detail:
            return "ComfyUI 执行失败（%s：%s）" % (self.node, self.detail)
        if self.detail:
            return "ComfyUI 执行失败（%s）" % self.detail
        return "ComfyUI 执行失败"


def _comfy_up(timeout=3):
    """ComfyUI 还在不在——只探，不写日志。

    和 comfy_alive 分开，是因为那条日志写着「本次不入队」，而这里是在**等图
    期间**探的，「不入队」这句话放这儿是错的。
    """
    try:
        requests.get(COMFYUI_URL + "/system_stats",
                     timeout=timeout).raise_for_status()
        return True
    except Exception:
        return False


def comfy_alive(timeout=3):
    """ComfyUI 现在活着吗——**只用来决定回执口径和要不要等，不再拿它拒单**。

    从前这里是「探不到就当场拒掉」，结果 ComfyUI 每次重启的那十几秒里，用户
    点单 100% 收到「ComfyUI 没在线」；可实测十几天，重启全部成功，根本没有
    「起不来」这回事——拒的是自己正在重启的窗口。

    2026-10-19 起语义变了：探不到只说明「这单要先等」，调用方照常 `enqueue`，
    真正的等待由 worker 在提交前做（见 `_worker` / `SUBMIT_PROBE_GAP`）。
    探活本身仍然有用：它决定回执说「正在画了」还是「正在重启，回来就画」，
    不然模型会替后台承诺一件暂时还开不了工的事。
    """
    try:
        requests.get(COMFYUI_URL + "/system_stats",
                     timeout=timeout).raise_for_status()
        return True
    except Exception as exc:
        log.info("ComfyUI 探活失败（%s）：%s，这单先排进队列等它回来",
                 COMFYUI_URL, type(exc).__name__)
        return False


def comfy_up(timeout=3):
    """只探不喊——`_comfy_up` 的公开名，给「页面顶部显示 ComfyUI 在线状态」用。

    和 `comfy_alive` 的区别只有日志：那个失败会 warning「本次不入队」，可状态
    轮询每 5 秒问一次，ComfyUI 挂着的整段时间会刷屏。判断逻辑完全一样。
    """
    return _comfy_up(timeout=timeout)


# 等 ComfyUI 回来的上限与探测间隔（2026-10-18）。
# 实测重启要 14~22 秒（logs/agent.log 里四次：14/16/18/20/22），而原来的
# `comic._require_comfy` 只探一次、3 秒判死——用户在重启窗口里点「换种子重跑」
# 必然当场失败；失败还不落盘（state.json 里那格仍是 pending），界面上看着就是
# 「永远排队」。这里给一个等待窗口：它一活就继续提交，不用用户盯着手动再点。
# 上限走 config（.env 可覆盖），间隔是本模块的轮询粒度。
COMFY_PROBE_GAP = 2
# 等图期间探活的间隔（秒）。漫画批次专用：ComfyUI 重启窗口只有十几秒，
# 但旧逻辑要等满 180 秒总超时才发现；10 秒一次能把“整格白等”缩到十几秒。
COMFY_GONE_PROBE = 10


def wait_comfy_up(limit=None, gap=COMFY_PROBE_GAP):
    """等 ComfyUI 起来再返回 True；窗口用完仍不通返回 False。

    **不写每轮日志**：120 秒 / 2 秒一探会刷 60 行。只在「开始等」和「等到」
    各说一句——`comfy_alive` 里那句「本次不入队」是给「压根没开」的场景说的，
    放进轮询就是噪音。

    与 `_restart_comfy` 的分工：那个是**我们主动重启**它再等；这个是「别的
    进程（QQ 侧 / RAM 守卫）刚重启完、或用户手动重启」而我们还没提交，先等它
    活过来。等不到就返回 False，由调用方决定怎么报错。
    """
    limit = COMFY_WAIT_UP if limit is None else float(limit)
    if _comfy_up():
        return True
    start = time.time()
    log.warning("ComfyUI 没在线（%s），等它回来（最多 %.0f 秒）",
                COMFYUI_URL, limit)
    while time.time() - start < limit:
        time.sleep(gap)
        if _comfy_up():
            log.info("ComfyUI 已回来，继续（等了 %.0f 秒）", time.time() - start)
            return True
    log.warning("等了 %.0f 秒 ComfyUI 仍没在线（%s）", limit, COMFYUI_URL)
    return False


# ── 横屏（2026-10-07）────────────────────────────────────────
# 用户口径：「到时候我们就说，silver，横屏，这样就可以触发了」。所以判据就是
# **本轮原话里有没有那三个词**——与 `generate_image._hd_tier_guard` /
# `_t2i_guard` 同一个证据源（`qq_api.current_turn_text`，理由见那边的长注释）。
#
# ⚠️ 但这个证据源**只能在入队线程读**：`_hd_tier_guard` 是在工具里同步判的
#    （会话线程，上下文还绑着），而这里要落到 worker 线程执行。所以判据在
#    `enqueue()` 里算一次、存进 `job.landscape`，`process()` 只读快照。
#    2026-10-07 第一版就是直接在 `process()` 里读 `current_turn_text()`，
#    单测（同线程调 process）全绿、生产必挂——worker 读出来恒为 None。
#    教训：**「跟某某守卫同源」不等于「可以在同一个位置读」**，先问这行代码
#    跑在哪个线程。
#
# 落地 = 把工作流里**那个尺寸节点的宽高对调**。为什么不像 `nai_wide` 那样每个
# 渠道存一份横版工作流：本机 13 个渠道的尺寸节点 id 各不相同（8/9/15/23/30/53），
# class_type 也有三种，逐个复制要手工维护 13 份；对调只需认「哪个节点带
# width+height」这一条，而且以后新增渠道自动生效。
# 后面几级放大全是**倍率**（`LatentUpscaleBy` / `ImageUpscaleWithModel`），
# 所以只改这一处，最终尺寸自动跟着翻。
_LANDSCAPE_RE = re.compile(r"(横屏|横版|横图)")
# 带画布的节点类型（实测这三种）。**按 class_type 认、不按节点 id**——id 各渠道不同。
_SIZE_NODE_TYPES = ("EmptyLatentImage", "EmptySD3LatentImage",
                    "BatchPromptImageGenerator",
                    "DualModelBatchPromptImageGenerator",
                    # MOSS-Image（moss 渠道）用的是 Flux2 那套空 latent 节点，
                    # 不登记它的话「moss 横屏 xxx」会被静默无视（还是 1088×1920）。
                    "EmptyFlux2LatentImage")


def turn_is_landscape():
    """本轮原话里有没有「横屏 / 横版 / 横图」。

    拿不到原话（网页端 / 单测直接调工具）→ False，即**不改尺寸**。跟
    `_hd_tier_guard` 一样：没有证据源就不替调用方猜。

    ⚠️ **只能在会话线程调**（`enqueue` 里那一处）。worker 线程读出来是 None。
    """
    from app.features.qq import api as qq_api
    text = qq_api.current_turn_text()
    return bool(text) and bool(_LANDSCAPE_RE.search(text))


def _find_size_node(workflow):
    """找那个「带画布」的节点 id；找不到返回 None。"""
    for nid, node in workflow.items():
        if not isinstance(node, dict):
            continue
        if node.get("class_type") not in _SIZE_NODE_TYPES:
            continue
        inputs = node.get("inputs")
        if isinstance(inputs, dict) and "width" in inputs and "height" in inputs:
            return nid
    return None


def landscape_workflow(workflow):
    """把尺寸节点的宽高对调，返回**新的** workflow（不改原对象）。

    找不到尺寸节点 / 宽高不是数 → 原样返回（绝不因为这点事把图卡住）。
    返回新对象而不是原地改：静默重抽那条分支会重建 `job.workflow` 再递归调
    `process`，原地改会被对调两次（等于没改）。

    `BatchPromptImageGenerator` 还带一组 `hires_width` / `hires_height`
    （`enable_hires` 默认 false），一并换掉——不然哪天开了它，放大那级还是竖的。
    """
    nid = _find_size_node(workflow)
    if nid is None:
        return workflow
    node = workflow[nid]
    inputs = node["inputs"]
    w, h = inputs.get("width"), inputs.get("height")
    if not (isinstance(w, int) and isinstance(h, int)):
        return workflow
    new_inputs = dict(inputs)
    new_inputs["width"], new_inputs["height"] = h, w
    if "hires_width" in new_inputs and "hires_height" in new_inputs:
        new_inputs["hires_width"], new_inputs["hires_height"] = (
            new_inputs["hires_height"], new_inputs["hires_width"])
    new_node = dict(node)
    new_node["inputs"] = new_inputs
    out = dict(workflow)
    out[nid] = new_node
    return out


def set_canvas_size(workflow, width, height):
    """把画布节点设成 width×height（原地改），返回「有没有找到并设上」。

    跑图台「横屏」用（2026-11-10）：和 `landscape_workflow()` 共用
    `_find_size_node`，所以横屏 QQ 侧认得的画布这里也认得，以后新增渠道不用
    逐个登记。**只改这一处**——后面的 `LatentUpscaleBy` 1.2× 和
    `ImageUpscaleWithModel` 2x 都是倍率，最终像素自动跟着翻，用户要的
    「正常 2x 放大」原样保留，不用为了凑某个成品尺寸去动已验证的放大链。

    `hires_width` / `hires_height` 一并设成同尺寸：`enable_hires` 开着时留旧值
    等于把出图尺寸悄悄改回去（和 `gen_params.apply_size` 同一条理由）。

    找不到画布节点返回 False，调用方按模板跑，绝不因为这点事把图卡住。
    """
    if not isinstance(workflow, dict):
        return False
    nid = _find_size_node(workflow)
    if nid is None:
        return False
    ins = workflow[nid]["inputs"]
    ins["width"], ins["height"] = width, height
    if "hires_width" in ins and "hires_height" in ins:
        ins["hires_width"], ins["hires_height"] = width, height
    return True


def _queue_prompt(workflow, timeout=SUBMIT_TIMEOUT):
    # client_id 必须是**进程级固定值**（comfy_progress.client_id），不是每次随机：
    # nightly 的 progress 消息定向推给发起客户端，随机 id 会让监听 WS 一条都收
    # 不到（2026-10-28 实测：同 id 收得到 8 条 progress，不同 id 收不到）。
    comfy_progress.ensure_started(COMFYUI_URL)
    resp = requests.post(COMFYUI_URL + "/prompt", json={
        "prompt": workflow,
        "client_id": comfy_progress.client_id(),
    }, timeout=timeout)
    if resp.status_code >= 400:
        # 2026-11-12：`raise_for_status()` 把响应体（里面就是哪个节点、哪个输入
        # 不合法）连同异常一起丢掉了，日志里只剩一句 "400 Client Error: Bad
        # Request"，只能靠猜。nffa 那次真因是 UltralyticsDetectorProvider 的
        # 模型列表为空、传 `bbox/face_yolov8m.pt` 判 value_not_in_list。这里只
        # 登记事实（状态码 + 前 600 字），判断仍交给看日志的人。
        log.warning("[comfy-reject] %s /prompt：%s",
                    resp.status_code, (resp.text or "")[:600])
    resp.raise_for_status()
    return resp.json()["prompt_id"]


def _queue_prompt_retry(workflow, deadline=None, quiet=False):
    """提交撞上 ComfyUI 重启窗口时重试，而不是把这一格判死。

    **为什么需要**（2026-10-22 用户实报）：漫画台一次跑 10 格，中途触发
    「同渠道连画满 N 张 → 重启 ComfyUI」，紧接着那张的 `/prompt` 正好提交给
    一个**正在关停的旧进程**——TCP 连得上、却永远不回包，30 秒后
    `ReadTimeout: HTTPConnectionPool(host='127.0.0.1', port=8188): Read timed
    out. (read timeout=30)`，格子直接标红。实测 C20261022-06：05/06/07/08
    四格连挂，全是这一条，图本身一点问题没有。

    探活救不了这件事：`/system_stats` 在旧进程退出前一直回 200（`_restart_comfy`
    就是被这个骗到「已重启完成，耗时 0 秒」），所以**唯一可信的信号是提交
    本身成不成功**。这里就按它重试。

    代价：真撞上重启时这一格要多等十来秒；如果第一次其实已经排上队了，重试
    会多排一张同 seed 的图——ComfyUI 对同 seed 同参数直接命中缓存，代价可忽略。

    `quiet=True`（扮演态配图）时不打日志：那一路失败本来就不吭声。
    """
    limit = SUBMIT_RETRY_WAIT if deadline is None else float(deadline)
    end = time.time() + limit
    attempt = 0
    forced = False
    while True:
        attempt += 1
        try:
            return _queue_prompt(workflow)
        except (_REQ_CONN_ERROR, _REQ_TIMEOUT) as exc:
            # 只重试「连不上 / 等不到回包」——参数错、工作流坏这类 4xx/5xx
            # 重试多少次都一样，直接抛给上层。
            if time.time() >= end or attempt >= SUBMIT_RETRY_TRIES:
                # 记下「已经强杀过一轮」，让 _fail_text 别提「稍后再试」那种
                # 没用的话（进程都被杀过重启过了，还不好就不是等一下的事）。
                if forced:
                    try:
                        exc.force_restart_tried = True
                    except Exception:
                        pass
                raise
            # 连续「连得上却不回包」= 进程假死。这种状态下 `wait_comfy_up`
            # 完全帮倒忙：它探的 `/system_stats` 恰恰还能回 200，于是立刻返回，
            # 我们就在同一个死进程上白试到 4 次用完。必须从进程外面杀掉重来。
            # （只认 Timeout，不认 ConnectionError —— 后者是真在重启窗口里。）
            hung = isinstance(exc, _REQ_TIMEOUT)
            if hung and not forced and attempt >= SUBMIT_FORCE_RESTART_AFTER:
                forced = True
                if not quiet:
                    log.warning("提交连续 %d 次连得上却不回包，判定 ComfyUI "
                                "进程假死，强制重启", attempt)
                _fr_t0 = time.time()
                _fr_before = vram_probe.signature()
                _fr_ok = _force_restart_comfy()
                vram_probe.restart("retry:submit", _fr_ok,
                                   (time.time() - _fr_t0) * 1000, _fr_before)
                if _fr_ok:
                    # 重启耗时不该吃掉原有重试窗口，重给一轮（只给一次，
                    # `forced` 已经置位，再挂就直接抛）。
                    end = time.time() + limit
                    attempt = 0
                    continue
                if not quiet:
                    log.warning("强制重启没成功，退回普通等待重试")
            if not quiet:
                log.warning("提交没成功（%s），%.0f 秒后重试（第 %d 次，共 %d 次）",
                            type(exc).__name__, SUBMIT_RETRY_GAP, attempt,
                            SUBMIT_RETRY_TRIES)
            # 先等它回来再试：重启期间 8188 是拒连的，硬提交只是白等。
            wait_comfy_up(limit=SUBMIT_RETRY_GAP)
            time.sleep(SUBMIT_RETRY_GAP)


def _abort(prompt_id):
    """超时/中断：把任务从 ComfyUI 里摘掉并释放显存。

    三步都尽力而为——ComfyUI 可能已经崩了，那也没得清；清理失败不该再抛错，
    因为调用方接下来还要去发「超时了请重画」那句话。
    """
    # /interrupt 带 prompt_id 做定向中断：只有当前正在跑的就是这张时才会停，
    # 否则 ComfyUI 直接跳过。不带 id 是全局中断，会把别的 worker（web/qq_bot
    # 共用一个 ComfyUI）正在跑的图劈掉——出过这种事故。
    for path, payload in (("/interrupt", {"prompt_id": prompt_id}),
                          ("/queue", {"delete": [prompt_id]}),
                          ("/free", {"unload_models": True,
                                     "free_memory": True})):
        try:
            requests.post(COMFYUI_URL + path, json=payload, timeout=15)
        except Exception:
            log.debug("清理 ComfyUI(%s) 失败，忽略", path)


def _wait_comfy_idle(timeout=COMFY_IDLE_WAIT):
    """等 ComfyUI 真正闲下来（queue_running 清空）再返回。

    被中断的任务要等当前节点跑完才退场，早于此提交的新任务只会堆进 ComfyUI
    的 pending——虽然它不会跟旧任务抢显存（装载被排在退场之后），但旧任务的
    退场清理和显存回收就和新任务搅在一起，出了慢图分不清是谁的锅。这里轮询
    到 running 清空、补一次 /free 并记一行资源状态，保证下一张从干净状态起跑。

    ComfyUI 挂了也照常返回（False）——清不了就清不了，不能因为清理把队列卡死。
    """
    start = time.time()
    while time.time() - start < timeout:
        try:
            resp = requests.get(COMFYUI_URL + "/queue", timeout=10)
            resp.raise_for_status()
            q = resp.json()
            if isinstance(q, dict) and not (q.get("queue_running") or []):
                _report_and_free()
                return True
        except Exception:
            log.debug("查 ComfyUI 队列失败，忽略", exc_info=True)
        time.sleep(POLL_INTERVAL)
    log.warning("等 ComfyUI 退场超过 %ds，放弃等待直接继续", timeout)
    return False


def _report_and_free():
    """补一次 /free，并记一行显存/内存——下次再慢，一眼看出是被谁挤爆的。"""
    try:
        requests.post(COMFYUI_URL + "/free",
                      json={"unload_models": True, "free_memory": True},
                      timeout=15)
    except Exception:
        pass
    try:
        resp = requests.get(COMFYUI_URL + "/system_stats", timeout=10)
        stats = resp.json()
        dev = (stats.get("devices") or [{}])[0]
        sysinfo = stats.get("system") or {}
        g = 2 ** 30
        log.info("ComfyUI 已空闲，显存余 %.1fGB（共 %.1fGB），内存余 %.1fGB",
                 dev.get("vram_free", 0) / g, dev.get("vram_total", 0) / g,
                 sysinfo.get("ram_free", 0) / g)
    except Exception:
        pass


def poll_once(prompt_id):
    """问一次 ComfyUI 出图没有；没出或问不到返回 None。

    网络抖动、半截 JSON 一律当「还没好」——轮询本来就是容错手段，一次失败
    不影响大局，真出不了图最后由超时兜住。
    """
    try:
        resp = requests.get(COMFYUI_URL + "/history/" + str(prompt_id),
                            timeout=10)
        resp.raise_for_status()
        history = resp.json()
    except Exception:
        return None
    if isinstance(history, dict) and prompt_id in history:
        return history[prompt_id]
    return None


def wait_done(prompt_id, timeout=None, abort=None, watch_comfy=False):
    """轮询等到出图，返回 history entry；超时抛 TimeoutError。

    `abort` 是一个 `threading.Event`（Job.cancel）：每轮询一次看一眼，置位就
    抛 `Cancelled`，**不**当成超时——两者后续处理完全不同：超时要先判断
    ComfyUI 死没死、再决定要不要重启；中断是我们自己停的，定向 /interrupt
    收工就行（2026-10-22，漫画台「中断全部」）。

    `watch_comfy`：漫画批次专用。ComfyUI 重启时 `/history` 会连不上，旧逻辑
    只 `poll_once` 返回 None，然后一直等到总超时（180s）才探活；一本 10 格
    每格都这么耗，就是用户看到的「半小时后回来还没图」。开着它时按
    `COMFY_GONE_PROBE` 探 `/system_stats`，掉了立刻抛 `ComfyGone`，让
    `process` 去等它回来再重画这一张，而不是把整格判死。
    """
    limit = timeout if timeout and timeout > 0 else TASK_TIMEOUT
    start = time.time()
    last_probe = start
    strikes = 0                 # 连续几次读到「太慢」
    while time.time() - start < limit:
        if abort is not None and abort.is_set():
            raise Cancelled("用户中断了整批渲染")
        entry = poll_once(prompt_id)
        if entry is not None:
            comfy_progress.forget(prompt_id)
            return entry
        if watch_comfy and time.time() - last_probe >= COMFY_GONE_PROBE:
            last_probe = time.time()
            if not _comfy_up():
                raise ComfyGone()
        # 采样降级检测：拿不到读数就一直是 None，那就当成没有这个功能。
        sit = comfy_progress.sit(prompt_id)
        if sit is not None:
            if sit > SLOW_STEP_SIT:
                strikes += 1
                if strikes >= SLOW_STEP_STRIKES:
                    log.warning("采样降级：%.1f s/步（阈值 %.1f），中断这张",
                                sit, SLOW_STEP_SIT)
                    raise TooSlow(sit)
            else:
                strikes = 0
        time.sleep(POLL_INTERVAL)
    raise TimeoutError("生成超时 (" + str(limit) + "s)")


def exec_seconds(entry):
    """ComfyUI **真正执行**这张图的耗时（秒），拿不到返回 None。

    口径是 `execution_start` → `execution_success` 两个时间戳之差（history
    entry 的 `status.messages` 里，毫秒）。这两个事件都在 worker 取到任务**之后**
    才打，所以**不含排队时间**——跑图台要的正是「模型开跑到出图」这一段，
    而不是「我点了生成之后过了多久」（那里面还混着前面 QQ 的图在排队）。

    `execution_error` 也当结束点：失败了照样要告诉用户跑了多久才崩的。
    老版本 ComfyUI 没有 messages 时返回 None，界面那边按「无数据」显示。
    """
    if not isinstance(entry, dict):
        return None
    msgs = (entry.get("status") or {}).get("messages") or []
    start = end = None
    for item in msgs:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        name, data = item[0], item[1]
        if not isinstance(data, dict):
            continue
        ts = data.get("timestamp")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        if name == "execution_start" and start is None:
            start = float(ts)
        elif name in ("execution_success", "execution_error") and end is None:
            end = float(ts)
    if start is None or end is None or end < start:
        return None
    return round((end - start) / 1000.0, 2)


# ComfyUI 报「撑爆」时常见的措辞（英文原样，别翻译后比对——那是它自己写的）。
_OOM_HINTS = ("out of memory", "outofmemory", "allocation on device",
              "not enough memory", "cuda error", "oom")


def comfy_failure(entry):
    """这张在 ComfyUI 里跑失败了吗？失败返回 `(节点, 原因)`，否则 None。

    ComfyUI 的 history entry 形如（2026-12-07 真机确认过）::

        {"status": {"status_str": "error",
                    "messages": [["execution_error",
                                  {"node_id": "80", "node_type": "VAEDecodeTiled",
                                   "exception_type": "torch.OutOfMemoryError",
                                   "exception_message": "Allocation on device ..."}]]},
         "outputs": {}}

    `status_str` 为 `error`、或者 messages 里真有 `execution_error`，都算失败；
    两者任一命中就返回，原因尽量取 ComfyUI 自己那句话，别让上层猜。
    老版本没有 `status` 字段时返回 None（照旧走「取图空」那条路）。
    """
    if not isinstance(entry, dict):
        return None
    status = entry.get("status") or {}
    if not isinstance(status, dict):
        return None
    node = detail = ""
    for item in (status.get("messages") or []):
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        name, data = item[0], item[1]
        if name != "execution_error" or not isinstance(data, dict):
            continue
        node = str(data.get("node_type") or data.get("node_id") or "")
        etype = str(data.get("exception_type") or "")
        emsg = " ".join(str(data.get("exception_message") or "").split())
        if len(emsg) > 200:
            emsg = emsg[:200] + "…"
        detail = ("%s: %s" % (etype, emsg)).strip(": ") if emsg else etype
        break
    if str(status.get("status_str") or "").lower() != "error" and not detail:
        return None
    return node, detail or "状态是 error，但 ComfyUI 没给错误详情"


def output_images(entry, job=None, body=""):
    """从 history entry 里掏出图片的**相对路径**列表；没有返回空列表。

    2026-10-18 起输出图按会话分目录，history 里的 `filename` 只是文件名，
    真正的目录在同级 `subfolder` 里。这里直接拼成 `qq/群_1/anima/Anima_1_.png`：
    下游（发图、记账、网页地址）拿到的仍然是一个字符串，签名一个都不用改；
    真拆开只在打 `/view` 那几处（`comfy_out.split_rel`）。

    ⚠️ **不能只信 `subfolder`**：`BatchPromptImageGenerator`（扮演态配图、漫画
    批量用的就是它）确实把图写进了子目录，但 history 里 `subfolder` 恒为空串
    （2026-10-18 真机实测）。只信它的话，那些渠道会把**根目录里同名的老图**
    当成刚画的那张发出去。所以传 `job`（或直接传 `body`）时，空 subfolder
    一律补成「这次提交时算出来的目录」。
    """
    if not body and job is not None:
        body = comfy_out.body_for(job)
    out = []
    for node in (entry.get("outputs") or {}).values():
        if not isinstance(node, dict):
            continue
        for img in (node.get("images") or []):
            if not (isinstance(img, dict) and img.get("filename")):
                continue
            sub = str(img.get("subfolder") or "").strip("/\\") or body
            name = str(img["filename"])
            rel = "%s/%s" % (sub, name) if sub else name
            out.append(comfy_out.compact_image(rel))
    return out


# ─── 回话 ────────────────────────────────────────────

def _is_unreachable(exc):
    """这个失败是「连不上 ComfyUI」吗？

    requests 的 ConnectionError 继承 OSError，str() 出来是一长串
    「HTTPConnectionPool(host='127.0.0.1', port=8188)…」，被 _reason 截 30
    字就只剩半截乱码丢进群里。这类失败原因单一，值得单独说人话。

    两个例外不算：wait_done 的超时另有说法（是画得慢，不是连不上）；带
    response 的异常说明 ComfyUI 活着、是它把工作流拒了（requests 的
    RequestException 一律有 response 属性，只有拿到回应才非 None——所以
    这里认 response 而不认异常类型，也省得依赖 requests 模块对象）。

    ⚠️ 第三个例外（2026-10-24 修）：**`requests.ReadTimeout` 也不算**。
    它是 `requests.Timeout → RequestException → IOError = OSError` 的子孙，
    所以 `isinstance(exc, OSError)` 为真、而内置 `TimeoutError` 判不出来，
    结果「连上了但进程卡死不回包」被说成「ComfyUI 没在线（连不上）」——一句
    纯谎话，还把对方引向「等一等再试」这个完全没用的方向（8188 明明 3 毫秒
    就回 200）。`ConnectTimeout` 不在此列：它同时继承 ConnectionError，
    那才是真的连不上。
    """
    if isinstance(exc, _REQ_READ_TIMEOUT):
        return False
    if isinstance(exc, TimeoutError):
        return False
    if getattr(exc, "response", None) is not None:
        return False
    return isinstance(exc, OSError)


def _reason(exc):
    """失败原因一句话（截断防刷屏）。

    OneBot 的失败单独解析：它的原因藏在返回体的 `wording` 里，硬截 30 字只会
    把原因整段切掉（2026-10-31 的事故，解析在 `qq_api.onebot_reason`）。
    """
    if isinstance(exc, TimeoutError):
        return "超时"
    from app.features.qq import api as qq_api
    text = str(exc) or type(exc).__name__
    return qq_api.onebot_reason(text) or text[:30]


def _fail_text(exc, stage="submit", skill=None, peak_mb=None):
    """给对方看的失败说明。

    超时单独给一句——它最常见，而且对方重画一次就好（重画时模型已经加载在
    显存里，通常几秒到几十秒就出）。连不上 ComfyUI 也只给一句人话，不把
    半截 HTTPConnectionPool 甩出去。

    stage="send" 是投递阶段挂的（图都画好了，是发回会话那步失败），跟
    ComfyUI 在不在没关系，别往它头上安。

    skill 是 NAI 那两个渠道（`nai` / `nai_wide`）时走云端 NovelAI，失败是网络 /
    代理问题，跟 ComfyUI 完全无关——绝不把「ComfyUI 没在线」甩给群友看。

    `peak_mb`（2026-12-07）：这张跑的时候整卡显存的峰值，MB。爆显存那类失败
    光说「执行失败」对方不知道有多满，带上这个数就能一眼判断是「这张太重」
    还是「进程本来就脏」。
    """
    if stage == "send":
        # 走到这儿**图一定已经画出来了**（`_notice(stage="send")` 只在
        # `job.skill_done = True` 之后的投递步骤被调用），所以绝不能再说
        # 「图没画出来」——那是在撒谎，而且会把对方引向「重画一次」这个
        # 完全没用的方向。
        # 2026-10-01 03:44 就是这么坑了胡桃桃：Anima_00276_.png 明明出图了
        # （3.89MB），它收到的却是「图没画出来（OneBot 调用失败 send_private_msg: ）」。
        # 根因在 qq_api（QQ 换了种措辞、没被认出来，兜底链路没启动），但
        # 「说图没画出来」这句谎话是这里说的。
        from app.features.qq import api as qq_api
        if qq_api.friend_required_error(exc):
            return "图画好了，但私聊发不出去——得先加好友。加完再喊我一次。"
        return "图画好了，但没发出去（%s）。稍后再喊我一次。" % _reason(exc)
    # ComfyUI 自己报的执行失败（2026-12-07）。**不能走最后的 `_reason()`**：
    # 那把 `str(exc)` 截 30 字，`exception_message` 恰好全在 30 字之后。
    if isinstance(exc, ComfyFailed):
        detail = (exc.detail or "")[:80]
        if len(exc.detail or "") > 80:
            detail += "…"
        tail = "，这次显存峰值 %d MB" % int(peak_mb) if peak_mb else ""
        if any(k in (exc.detail or "").lower() for k in _OOM_HINTS):
            # 2026-12-10 用户拍板：**不跟对方解释显存/内存**。对方既看不懂也
            # 决定不了（尺寸、步数、LoRA 都在我们这边定），把「撑爆了」甩给他
            # 只会变成一句无用的技术噪音。所以 OOM 也统一成「失败→重喊一次」，
            # 真正的原因留在 `process` 的 log.warning 里，排查时看日志。
            return "这张图没画出来，重新生成一次就行。"
        return "图没画出来——ComfyUI 跑这张时报错了（%s%s）。" % (detail, tail)
    if skill in NAI_SKILLS:
        if isinstance(exc, TimeoutError) or _is_unreachable(exc):
            return ("图没画出来——连不上 NovelAI 的服务器（多半是网络或代理问题）。"
                    "让对方稍后再试；一直连不上就让群主检查 NAI 的代理设置。")
        # 2026-12-09：402 和 429 必须分开说。前者是额度不够，后者是同一个 token
        # 被并发锁（两张同时打过去，两张一起废，见 NAI_CONCURRENCY）。混成一句
        # 「图没画出来（NAI：402 Client Error: Payment Required for url…）」，
        # 对方不知道是该等、该换渠道、还是该充钱。
        text = str(exc or "")[:120]
        if "429" in text or "并发被锁" in text:
            return ("图没画出来——NovelAI 说这个号正在生成，同一时间只能跑一张。"
                    "等十几秒再喊我一次就行。")
        if "402" in text or "余额" in text or "配额" in text:
            return ("图没画出来——NovelAI 的额度不够了（这个渠道按张扣 Anlas）。"
                    "让群主看一眼账户余量，或者换别的渠道。")
        return "图没画出来（NAI：%s）" % _reason(exc)
    if isinstance(exc, ComfyGone):
        # 「掉线」和「超时」是两回事：前者重画也没用，得先把服务拉起来。
        # 两种来源分开说（2026-10-19）：`waited` 非空 = 提交前等满 `COMFY_WAIT_UP`
        # 都没起来；为 None = 等图等到一半它没了（见 process 的超时分支）。
        waited = getattr(exc, "waited", None)
        if waited:
            return ("图没画出来——ComfyUI 一直没上线（等了 %.0f 秒），不是画得慢。"
                    "等它重新起来再让对方重画。" % waited)
        return ("图没画出来——ComfyUI 掉线了（不是画得慢）。"
                "等它重新起来再让对方重画。")
    if isinstance(exc, TimeoutError):
        return ("画超时了（超过 %d 秒没出图），已经中断这张。"
                "麻烦重新生成一次。" % task_timeout(skill))
    if isinstance(exc, TooSlow):
        # 走到这句话只剩一种情况：已经自动重启 + 重画过一次，还是慢。
        # 不再给「等群主清理一下」这种要用户动手的话——能自动做的已经做完了，
        # 这里只如实说结论：这张先别急着重试。
        return ("图没画出来——ComfyUI 自动重启后还是画不动（每步 %.1f 秒），"
                "这张先放一放，稍后再喊我。"
                % (getattr(exc, "sit", None) or SLOW_STEP_SIT))
    if stage != "send" and isinstance(exc, _REQ_READ_TIMEOUT):
        # 连得上、但不回包：进程卡死了，跟「没开机」是两回事。旧文案把它说成
        # 「没在线（连不上）」，群友照做「等一等再来」永远是白等（2026-10-24）。
        if getattr(exc, "force_restart_tried", False):
            return ("图没画出来——ComfyUI 卡住了（能连上，提交不进去），"
                    "已经强制重启过一轮也没恢复。这一单先别重试，"
                    "让群主看一眼 ComfyUI 的窗口。")
        return ("图没画出来——ComfyUI 卡住了（能连上，但提交不进去，"
                "不是画得慢也不是没开机）。对方稍后再试一次。")
    if stage != "send" and _is_unreachable(exc):
        return ("图没画出来——ComfyUI 没在线（%s 连不上）。"
                "让对方稍后再试。" % COMFYUI_URL)
    # 源图上传失败（2026-10-31）：上传现在在 worker 里、**入队之后**，失败时
    # 这句就是对方能看到的全部解释。`comfy_src` 那边已经把 HTTPConnectionPool
    # 翻成了人话，直接用它——再套一层并按 40 字截断，截出来是「图没画出来
    # （源图传不进 ComfyUI：ComfyUI 没在运行（连接被）」，括号都没闭合。
    if isinstance(exc, RuntimeError) and str(exc).startswith("源图没能传进"):
        return str(exc)
    return "图没画出来（%s）" % _reason(exc)


def _peak_mb(job):
    """这张跑到现在为止的显存峰值（MB）；没挂探针 / 读不到返回 None。

    `process` 一开始就把 `vram_probe.Probe` 挂在 `job._vram_probe` 上，探针
    后台每 200ms 采一次整卡已用。失败时把峰值一起说出来（2026-12-07），
    「执行失败」和「跑到 12.0/12.2GB 撑爆」是两种完全不同的处置。
    """
    probe = getattr(job, "_vram_probe", None)
    peak = getattr(probe, "peak", None) if probe else None
    try:
        return int(peak) if peak else None
    except (TypeError, ValueError):
        return None


def _peak_hint(job):
    mb = _peak_mb(job)
    return "（显存峰值 %d MB）" % mb if mb else ""


def _notice(job, stage="submit"):
    """QQ 侧失败了就吭一声——对方点了单，图没了却一声不吭会让人干等。

    网页侧不用：异常会由 job.wait() 抛给调用方，再由工具结果告诉模型。
    """
    log.warning("生图任务失败 %s %s：%s%s", job.target, job.target_id, job.error,
                _peak_hint(job))
    if job.target is None:
        return
    try:
        _send_text(job.target, job.target_id,
                   _fail_text(job.error, stage, job.skill,
                              peak_mb=_peak_mb(job)))
    except Exception as exc:
        # 对方不是好友时，连这句失败说明都发不出去（QQ 不允许给非好友发私聊）。
        # 那是同一条策略限制，别在这儿再留一段看着像崩溃的堆栈——qq_bot 那边
        # 已经有一条说得清的 WARNING 加一次管理员通知了。
        from app.features.qq import api as qq_api
        if qq_api.friend_required_error(exc):
            log.warning("生图失败说明也发不出去 %s %s：对方还不是好友",
                        job.target, job.target_id)
        else:
            log.exception("生图失败说明也发不出去 %s %s", job.target, job.target_id)


def _send_text(target, target_id, text):
    """把系统那句话发进会话：**优先聊天记录卡片**（2026-11-05 用户要求）。

    用户原话：「任务回执用消息卡片的形式去发送」——回执是后台发的系统话，
    不是聊天内容；一条条气泡插在对话里既打断剧情，长回执还会把会话刷屏。
    卡片点开才展开，收起来就是一行，正好。

    卡片发不出去（协议端偶发不支持合并转发、私聊临时会话）再退回普通消息，
    不能让一句回执因为卡片折了而彻底消失。
    """
    from app.features.qq import api as qq_api
    from app.config import QQ_BOT_NAME
    body = str(text or "").strip()
    if not body:
        return
    try:
        qq_api.send_forward(target, target_id,
                            [qq_api.node_segment(body, name=QQ_BOT_NAME)])
        return
    except Exception:
        log.warning("回执卡片发送失败，退回普通消息 %s %s", target, target_id,
                    exc_info=True)
    if target == "group":
        qq_api.send_group(target_id, body)
    else:
        qq_api.send_private(target_id, body)


# ─── 提交回执「后台直发」标记（2026-10-04 用户拍板）─────────────
#
# 用户原话：「AI 提交任务之后直接发一个回执，就说任务已经提交、前面还有 XX 在
# 排队；这个是**直接发的，不是经过 AI**——这个 AI 老是瞎编东西，我要的是最直接
# 的来自后台的回执。」所以提交成功那一刻由 `generate_image` 工具**自己**把回执
# 发进会话，模型不再转述（它一转述就编张数）。
#
# 工具返回给模型的那段以这个标记开头，QQ 适配层（qq_bot）看到它就知道：
#   1. 人话那半句已经发出去了，**本轮不要再采纳模型的正文**；
#   2. 冷却计时 / 群聊背景要按「机器人说过话」处理。
# 唯一的真相源就在这里：解析只用 `receipt_line()`，别在别处再写一遍格式。
RECEIPT_SENT_MARK = "【回执已直发】"


def receipt_line(result):
    """从工具回执里取出后台**已经直接发出**的那句话；不是直发回执返回 ""。

    直发回执长这样（第二行起才是写给模型的叮嘱）：

        【回执已直发】任务已提交，前面还有 1 张在排队（QQ 1 张，网页 0 张）。
        （系统已经把上面那句直接发到会话里了…）

    第一行**仍是完整一句**：带两栏（2026-11-29）之后也只有一个换行，`split("\n", 1)`
    取到的仍是整句——QQ 适配层靠它判「后台已经回话了」，别在这一行中间再插换行。

    网页端、失败退回、被闸拦下的回执都没有这个标记，一律返回 ""——
    调用方据此区分「后台已经回话了」和「还得让模型开口」。
    """
    text = str(result or "")
    if not text.startswith(RECEIPT_SENT_MARK):
        return ""
    body = text[len(RECEIPT_SENT_MARK):]
    return body.split("\n", 1)[0].strip()


def _elapsed(job):
    """这张图从**真正开跑**到此刻的秒数（不含排队）。

    started 没打上（异常路径、测试手搓的 Job）就退回入队时刻——宁可把排队
    时间算进去，也别在日志里报个负数或 None。
    """
    return max(0.0, time.time() - (job.started or job.created))


def _notify_random_blocked(job):
    """随机口令重抽尽的兜底话术。**绝不提审核**——用户视角这只是机器人
    自己出的图没画好，提「审核」反而引人去故意试探边界。发不出去就算了，
    不抛异常（跟 _notify_blocked 同一纪律）。"""
    from app.features.qq import api as qq_api
    try:
        if job.target == "group":
            qq_api.send_group(job.target_id, RANDOM_BLOCKED_NOTICE)
        else:
            qq_api.send_private(job.target_id, RANDOM_BLOCKED_NOTICE)
    except Exception as exc:
        log.warning("随机图兜底话术发送失败 %s %s：%s",
                    job.target, job.target_id, exc)


def _notify_batch_blocked(target, target_id, sent, blocked, total):
    """一批图里有没过的 → **只回一句**汇总（2026-10-18 用户报刷屏）。

    从前每张图各自过一次 `allow_send`、各自回一句「这张图没过审，没发出去。
    换个描述再试试？」，而漫画一批就是 10 格：全被拦时群里连出 10 句一模一
    一样的话，用户连着重发几次就是一整屏。

    这里不新增判断，只改「说几遍」：图还是逐张过审、逐张进人工二审队列
    （管理员在 /review 看着图能点过审补发），只是把结果按批汇总成一句。

    话术不劝「换个描述」——漫画的画面是模型自己按剧本写的分镜，用户改不了
    描述。发不出去就算了，不抛异常（跟 `_notify_blocked` 同一纪律）。
    """
    if sent:
        text = ("这批 %d 张里有 %d 张没过审，另外 %d 张已发；"
                "没过的在人工二审里，管理员可以看着放行。"
                % (total, blocked, sent))
    else:
        text = ("这批 %d 张都没过审，一张也没发出去；"
                "已经放进人工二审，管理员看着图可以放行。" % total)
    try:
        _send_text(target, target_id, text)
    except Exception as exc:
        log.warning("批次审核提示发送失败 %s %s：%s", target, target_id, exc)


# ─── 重启恢复：把上一次没投递完的图捞回来补发（2026-10-17 用户提出）─────
#
# 场景：ComfyUI 正在跑一张，这时重启机器人。ComfyUI 是**独立进程**，那张图
# 会照常画完、落在 COMFYUI_OUTPUT_DIR 里；但新进程里没有任何人知道它存在——
# 结果躺在 /history 里没人取，用户永远收不到，而且**不会有任何报错**。
#
# 所以提交成功就把 (tag, prompt_id, 会话) 写进 state/pending_jobs.json（见
# app/job_ledger.py），投递完由 `_finish` 划掉。进程起来、WS 连上之后调
# `resume_pending()`：
#
#   /history 里有结果 → 直接取图投递（**不重画**，这是最值钱的一段）
#   还在 /queue 里    → 等它跑完再取图投递
#   两边都没有        → ComfyUI 也重启过（整机重启 / 死机），任务已经不存在，
#                       只能老实告诉用户重画
#
# ⚠️ 只对**本地 ComfyUI** 成立。NAI 是云端同步请求，重启后没有东西可等，
# 这类任务压根没记账（见 job_ledger 的模块注释）。

# 同一条记录最多补发几次。给的是「目标群把机器人踢了」这种永远发不出去的
# 情况兜底——不然账本里会一直躺着一条发不掉的记录，每次启动都白试一遍。
_RESUME_MAX_ATTEMPTS = 3

# 排队残留最多一次报几张（2026-11-26）。上界是 MAX_QUEUE=20，超出只是理论上
# 可能；真要超出就报个总数，别刷一屏。
_RESUME_QUEUED_MAX = 20


def _pid_alive(pid):
    """这个 pid 现在还有人在跑吗？（重启残留判定用）

    判不了（pid 空、系统调用不支持）一律当**活着**——宁可不报，也不能把
    另一个进程正在排队、马上就出图的任务说成「没画成」。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    if pid == os.getpid():
        return False        # 自己的任务在内存里，账本里留着就只能是死记录
    if os.name == "nt":
        # Windows 没有 os.kill(pid, 0)，用 kernel32 的 OpenProcess 探：
        # 拿得到句柄就是还活着（哪怕它已经要退出了，也比误判成死强）。
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True                 # 无权限 = 进程在，只是不是我们的
    return True


def other_process_alive(pid):
    """存档里的这个 pid 是**另一个**还在跑的进程吗？

    存档恢复前必须问这一句：只重启了 qq_bot 的时候，5174 还活着、它队列里
    的单是好的，被另一个进程「恢复」走就成了两边各画一张。
    自己的 pid 一律不算「另一个」（`_pid_alive` 对自身返回 False，这里再
    兜一层，免得将来有人改了那边语义）。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    return _pid_alive(pid)


def _notify_lost(recs):
    """把「重启时还在排队、现在确实没了」的那几张汇总成一句话发出去。

    按会话归并：一次重启最多 20 张，逐张回就是刷屏（2026-10-18 那次的教训）。
    `quiet` / NAI 在入队时就没记，这里不会碰到。
    """
    by_target = collections.OrderedDict()
    for rec in recs:
        target = rec.get("target")
        target_id = rec.get("target_id")
        if not target or not target_id:
            continue                # 网页侧（target=None）没有「回一句」的去处
        by_target.setdefault((target, target_id), []).append(rec)

    for (target, target_id), items in by_target.items():
        n = len(items)
        skills = []
        for rec in items:
            s = rec.get("skill") or ""
            if s and s not in skills:
                skills.append(s)
        detail = "（%s）" % "、".join(skills[:3]) if skills else ""
        if n == 1:
            text = ("刚才重启的时候，你排着的那张图%s还没开始画，"
                    "已经没了。要的话把需求再发我一次。" % detail)
        else:
            text = ("刚才重启的时候，你排着的 %d 张图%s还没开始画，"
                    "已经没了。要的话把需求再发我一次。" % (n, detail))
        try:
            _send_text(target, target_id, text)
            log.info("排队残留：已告知 %s %s 共 %d 张没画成",
                     target, target_id, n)
        except Exception:
            log.warning("排队残留：告知 %s %s 失败（记录已清，不再重试）",
                        target, target_id, exc_info=True)


def _only_really_lost(recs):
    """从「旧进程留下的 queued」里挑出**连重跑存档都没有**的那几条。

    入队时会同时写两份盘（见 `_enqueue`）：`queue_store` 整套可重跑参数 +
    `job_ledger` 的 queued 轻记录。重启后 `_restore_queued` 按存档把任务原样
    排回去跑，而告知路径只看得到「旧 pid 死了」。于是同一条任务一边被重跑、
    一边被告知「已经没了」（2026-12-06 18:20 怀远收到「2 张没画成」，实际
    队列照跑）。这里按 tag 对齐存档：存档还在的**不报**，交给恢复流程；
    只有存档也没了的，才是真丢。
    """
    try:
        from app.features.image import queue_store
        # 自己这一层（`qq` / `web`）+ 网页任务台账那层（`webjobs`）：后者由
        # routes 的 `_JOBS` 重建，同样算「任务还在」。
        saved = set()
        for layer in (None, "webjobs"):
            saved.update(str(r.get("tag") or "")
                         for r in queue_store.load_all(layer))
    except Exception:                              # noqa: BLE001
        # 读不到存档就按「全丢」处理：宁可多报一句，也别让用户干等。
        log.warning("排队残留：读恢复存档失败，按全部丢失处理", exc_info=True)
        return list(recs)
    return [r for r in recs if str(r.get("tag") or "") not in saved]


def _report_queued_lost():
    """重启后第一件事：把上一个进程留下的排队记录处理掉（2026-11-26）。

    只处理 `state="queued"`——已提交的（有 prompt_id）走 `resume_pending`
    老老实实捞图，两条路互不干扰。返回报出去的张数（主要给测试看）。
    """
    try:
        from app.features.image import job_ledger
        lost = job_ledger.drop_queued(_pid_alive)
    except Exception:
        log.warning("排队残留：处理失败，本次跳过", exc_info=True)
        return 0
    if not lost:
        return 0
    recs = list(lost.values())
    # 2026-12-06 用户拍板：任务还在（存档能重跑）就别报「没了」。他原话：
    # 「我在生队列里面这两张图片其实还是正常跑的…没有必要再给它说什么图
    # 刚才跑没了」。
    kept = _only_really_lost(recs)
    if not kept:
        log.info("排队残留：%d 张都在恢复存档里，会重跑，不告知", len(recs))
        return 0
    if len(kept) < len(recs):
        log.info("排队残留：%d 张有存档会重跑、%d 张真丢了",
                 len(recs) - len(kept), len(kept))
    log.info("排队残留：上个进程留下 %d 张没开画的，开始告知", len(kept))
    _notify_lost(kept[:_RESUME_QUEUED_MAX])
    return len(kept)


def _restore_queued():
    """重启后把上次**还没开跑**的任务重新排进队列（2026-12-05 用户拍板）。

    只在**自己这一层目录**里找（`queue_store` 按进程分开），所以 5174 不会去
    恢复 qq_bot 的任务，反过来也一样。

    三种跳过：

      · `web_job` 有号的——那是网页端 `_JOBS` 台账管的单，由 routes 那层重建
        （它从 job 参数重新 build workflow），这里再恢复一遍就是画两张；
      · pid 还活着的——那是**另一个还在跑的进程**留下的（比如只重启了 qq_bot，
        5174 还活着），动了就是把人家的任务偷走；
      · workflow 坏了 / 垫图源图丢了——恢复不了，删档并告知。

    恢复的活**绕过每会话在途上限**：这是机器欠下的账，不是用户新点的单，
    被 `max_inflight` 挡住就等于永远排在队尾。
    """
    from app.features.image import queue_store
    try:
        recs = queue_store.load_all()
    except Exception:
        log.warning("恢复队列：读存档失败，本次跳过", exc_info=True)
        return 0
    if not recs:
        return 0

    # 2026-12-23 重复投递修复：已经提交给 ComfyUI、留在 `job_ledger` 里等
    # `resume_pending` 补发的单，不能再从 `queue_store` 重排一遍。否则补发
    # 路径先发一次，重排出来的 Job 跑完又发一次，同一编号会给用户发两张一样
    # 的图（HT-20261223-192313-885 现场）。这里交给补发路径独占处理。
    try:
        from app.features.image import job_ledger
        submitted = set(job_ledger.load())
    except Exception:
        log.warning("恢复队列：读补发账本失败，跳过已提交去重", exc_info=True)
        submitted = set()

    mine = []
    for rec in recs:
        if rec.get("web_job"):
            continue
        if str(rec.get("tag") or "") in submitted:
            log.info("恢复队列：%s 已在补发账本里，交给 resume_pending，不重排",
                     rec.get("tag"))
            continue
        if other_process_alive(rec.get("pid")):
            log.info("恢复队列：%s 属于还活着的进程 %s，不动",
                     rec.get("tag"), rec.get("pid"))
            continue
        mine.append(rec)

    if not mine:
        return 0
    if len(mine) > _RESUME_QUEUED_MAX:
        # 超上限的先不恢复，但**不删档**：下次启动还有机会。
        log.warning("恢复队列：%d 张超过上限 %d，这次只恢复最早的 %d 张",
                    len(mine), _RESUME_QUEUED_MAX, _RESUME_QUEUED_MAX)
        mine = mine[:_RESUME_QUEUED_MAX]

    # 恢复前先看卡（2026-12-07）：重启后活下来的 ComfyUI 里可能还压着上一张
    # 的权重，直接在几乎满卡的状态下开跑，moss-qunyou 那类重渠道必爆。
    _restart_if_vram_full()

    n = 0
    for rec in mine:
        tag = str(rec.get("tag") or "")
        try:
            if _restore_one(rec):
                n += 1
                continue
            # 坏 workflow / 垫图丢：_restore_one 内部已 drop，这里兜底清一次。
            queue_store.drop(tag)
        except Exception:
            # 接不回的死 pid 残档直接清掉，别留在盘上被名额闸误算在途。
            log.warning("恢复队列：%s 接不回，清掉死档", tag, exc_info=True)
            queue_store.drop(tag)
    if n:
        log.info("恢复队列：重新入队 %d 张", n)
    return n


def _restore_one(rec):
    """把一条存档重建成 Job 塞回队列。返回 True = 已接手。"""
    from app.features.image import queue_store
    tag = rec.get("tag")
    wf = rec.get("workflow")
    if not isinstance(wf, dict) or not wf:
        log.warning("恢复队列：%s 没有 workflow，丢弃", tag)
        queue_store.drop(tag)
        return False
    blob = None
    if rec.get("i2i_blob"):
        blob = queue_store.load_blob(tag)
        if not blob:
            # 骨架里还留着 LoadImage 占位，没源图直接跑就是一张废图/一次报错，
            # 不如当场说清。
            log.warning("恢复队列：%s 的垫图源图丢了，放弃", tag)
            queue_store.drop(tag)
            try:
                _send_text(rec.get("target"), rec.get("target_id"),
                           "刚才重启的时候，你那张垫图任务没来得及存下原图，"
                           "重跑不出一样的效果。要的话把图再发我一次。")
            except Exception:
                log.warning("恢复队列：%s 告知失败", tag, exc_info=True)
            return False
    skill = rec.get("skill") or None
    chan = _channel_of(skill)
    gseq = int(rec.get("gseq") or 0)
    lk = rec.get("lock_key")
    job = Job(rec.get("target"), rec.get("target_id"), wf, skill,
              rec.get("weight") or 1, rec.get("seq") or 0,
              prompt=rec.get("prompt") or "",
              intent=rec.get("intent") or "",
              seed=rec.get("seed"), chan=chan,
              landscape=bool(rec.get("landscape")),
              quiet=False, batch=rec.get("batch"),
              out_dir=rec.get("out_dir") or "",
              comfy_down=bool(rec.get("comfy_down")),
              reply_to=rec.get("reply_to") or "",
              at_user=rec.get("at_user"),
              i2i_src=blob, i2i_name=rec.get("i2i_name") or "",
              anima_draw=rec.get("anima_draw"),
              tag=tag,
              lock_key=tuple(lk) if lk else None,
              owner=rec.get("owner") or "")
    job.priority = bool(rec.get("priority"))
    job.web_job = ""
    # 重抽钩子（`resample_fn`）是 callable，存不下来：恢复的这张没有「被审核
    # 拦下就静默换词重抽」的能力，拦了就按普通失败处理。
    job.resample_fn = None
    job.retry_left = 0
    job.audit_silent = False
    pkey = _person_of_job(job)
    with _lock:
        # 序号不能倒退：恢复的活等得最久，但新单的 seq 已经往后走了。
        chan.seq = max(chan.seq, job.seq)
        chan.queue.append(job)
        chan.per_session[pkey] = chan.per_session.get(pkey, 0) + 1
    if chan.local:
        # 恢复保号（2026-12-05 方案 A）：老存档带 gseq 就沿用，保持它在全局
        # 队里的相对位置；没带（老格式）才领新号。票重新登记占坑，号源推到
        # 不小于本号，避免新单从老号前面插进来。
        if gseq > 0:
            job.gseq = gseq
        else:
            job.gseq = comfy_gate.alloc_seq()
        job.ticket = comfy_gate.register_ticket(job.gseq, priority=job.priority)
        comfy_gate.note_seq(job.gseq)
        job._pending_src = _src_bucket()
        comfy_gate.add_pending(1, job._pending_src)
    # 存档**先留着**：等它真跑完 `_finish` 才删。中途再崩一次还能接着恢复。
    chan.wake.set()
    _ensure_worker()
    log.info("恢复队列：%s 重新入队（%s %s %s）", tag, skill,
             rec.get("target"), rec.get("target_id"))
    return True

# 等一张「重启前就已经在跑」的图时，比正常时限多给几秒。它的计时起点在我们
# 重新接上之前，剩下的只是收尾；卡着正常时限判死会把一张马上就好的图丢掉。
_RESUME_EXTRA_WAIT = 60

_resume_lock = threading.Lock()
_resumed = False


def _comfy_queue_has(prompt_id):
    """这个 prompt_id 还在 ComfyUI 的队列里吗？

    三态：True = 在（跑着或排着）/ False = 不在 / None = 问不到。
    **「问不到」必须和「不在」分开**：ComfyUI 重启后要几十秒才响应，这时候
    要是当成「任务没了」，就会把一张其实正在画的图判死、给用户回一句
    「没画成」，然后真去重画——白烧一次显卡，还多发一张。
    """
    try:
        resp = requests.get(COMFYUI_URL + "/queue", timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for part in ("queue_running", "queue_pending"):
        for item in (data.get(part) or []):
            # 每项形如 [number, prompt_id, prompt, extra_data, to_execute]
            if isinstance(item, (list, tuple)) and len(item) > 1 \
                    and item[1] == prompt_id:
                return True
    return False


def _resume_tell_dead(target, target_id, why=""):
    """任务确实没了 → 老实说一句，别让人一直等一张永远不会来的图。

    `why` 是本次的真实原因（2026-12-07：ComfyUI 执行报错时别再统一说成
    「机器人重启中断了」，那句会把 OOM 说成重启，方向全错）。
    """
    try:
        _send_text(target, target_id,
                   why or ("刚才那张图因为机器人重启中断了，没画成。"
                           "要的话把需求再发我一次。"))
    except Exception:
        log.warning("恢复：连「没画成」这句都没发出去", exc_info=True)


def _resume_one(tag, rec):
    """补发一条残留任务。返回 True = 这条到此为止（可以从账本删掉）。

    返回 False 只有两种可能：ComfyUI 此刻问不到（留到下次启动），或者图
    一次都没发出去（网络/协议端问题，也留着下次再试）。
    """
    pid = rec.get("prompt_id")
    target = rec.get("target")
    target_id = rec.get("target_id")
    if not pid or not target or not target_id:
        return True
    skill = rec.get("skill") or ""

    entry = poll_once(pid)
    if entry is None:
        has = _comfy_queue_has(pid)
        if has is None:
            log.warning("恢复：问不到 ComfyUI 队列，%s 留到下次启动", tag)
            return False
        if not has:
            # history 没有、队列里也没有 → ComfyUI 也重启过，这单已经不存在
            log.warning("恢复：%s 在 ComfyUI 里已经没了（多半是整机重启过）", tag)
            _resume_tell_dead(target, target_id)
            return True
        log.info("恢复：%s 还在 ComfyUI 队列里，等它跑完", tag)
        try:
            entry = wait_done(pid, task_timeout(skill) + _RESUME_EXTRA_WAIT)
        except TimeoutError:
            entry = None
        if entry is None:
            log.warning("恢复：%s 等到超时还没出图", tag)
            _resume_tell_dead(target, target_id)
            return True

    # 先看 ComfyUI 是不是自己判了失败（2026-12-07，同 `process` 那处）：
    # 失败也有 entry、outputs 空，一律说成「重启中断」会把真因埋掉。
    failed = comfy_failure(entry)
    if failed:
        node, detail = failed
        log.warning("恢复：%s 在 ComfyUI 里执行失败（节点 %s）：%s",
                    tag, node or "?", detail)
        why = ("刚才那张图 ComfyUI 跑到一半报错了（%s），没画成。"
               "要的话把需求再发我一次。" % detail[:80]) if detail else ""
        _resume_tell_dead(target, target_id, why)
        return True

    # ⚠️ 补发的是「上一次进程提交的单」：老版本提交的图平铺在 output 根目录，
    # 新版按 body 算出来的目录对它是错的。所以这里只补 body 当参考，
    # `image_out.prepare_for_send` 那条 404 自愈会退回裸文件名再取一次。
    names = output_images(entry, body=comfy_out.body_for_target(
        target, target_id, skill))
    if not names:
        log.warning("恢复：%s 跑完了但 history 里没有图片", tag)
        _resume_tell_dead(target, target_id)
        return True

    seed = rec.get("seed")
    prompt = rec.get("prompt") or ""
    # 多图批次（漫画 10 格）同样**按批汇总**，不逐张回「这张图没过审」——
    # 2026-10-18 用户报的刷屏现场就是重启后补发这批：10 句一样的话。
    batch = len(names) > 1
    sent = blocked = 0
    for name in names:
        try:
            if _send_image(target, target_id, name, tag, skill=skill,
                           seed=seed, prompt=prompt,
                           **({"notify": False} if batch else {})):
                sent += 1
            else:
                # 返回 False 只有一种原因：审核拦下（发送失败是抛异常）。
                blocked += 1
        except Exception:
            log.warning("恢复：%s 补发抛异常", tag, exc_info=True)
    if not sent:
        if blocked and blocked == len(names):
            # **全是审核拦的**：图本身过不了，重试还是同一批图、同一个审核，
            # 唯一的效果是每次启动再刷一遍提示。当成处理完——图已经在人工
            # 二审队列里，管理员能看着放行。
            log.info("恢复：%s 的 %d 张全被审核拦下（已进人工二审），不再重试",
                     tag, len(names))
            if batch:
                _notify_batch_blocked(target, target_id, 0, blocked, len(names))
            return True
        # 一张都没发出去（协议端没连上之类）。审核拦下的**不算**失败——那种
        # 情况 image_audit 已经回过话了、也进了人工二审队列，这里当处理完。
        attempts = int(rec.get("attempts") or 0) + 1
        if attempts >= _RESUME_MAX_ATTEMPTS:
            log.warning("恢复：%s 试了 %d 次都发不出去，放弃", tag, attempts)
            return True
        rec["attempts"] = attempts
        try:
            from app.features.image import job_ledger
            job_ledger.add(rec)
        except Exception:
            log.warning("恢复：%s 记尝试次数失败", tag, exc_info=True)
        return False
    if blocked and batch:
        _notify_batch_blocked(target, target_id, sent, blocked, len(names))
    # 编号 → 提示词 + 种子：跟正常投递那条路一样，发成功才记账。
    image_log.save(tag, prompt=prompt, file=names[0], skill=skill,
                   target=target, target_id=target_id,
                   seed="" if seed is None else seed)
    log.info("恢复：%s 补发成功（%d/%d 张）", tag, sent, len(names))
    return True


def resume_pending():
    """进程起来、WS 连上之后调一次：把上次没投递完的图补发回去。

    只跑一次（模块级闩）；**后台线程**执行——补发可能要在 ComfyUI 队列里等
    好几分钟，绝不能挡住收消息。没东西可补时直接返回 None。
    """
    global _resumed
    with _resume_lock:
        if _resumed:
            return None
        _resumed = True
    # 排队残留先处理（2026-11-26）：这几张**救不回来**，只能告诉用户一声。
    # 放在读账本之前——`_report_queued_lost` 自己会清掉那几条，后面的补发
    # 流程就不会把它们当成「已提交没投递」误追一遍。
    _report_queued_lost()
    # 上次没开跑的任务重新排队（2026-12-05）：跟上面那条互补——上面处理的是
    # **老账本**里的 `queued`（历史遗留，救不回来，只能告知）；这条处理
    # `queue_store` 里存够了重跑参数的任务，真的把它们排回队列。
    try:
        _restore_queued()
    except Exception:
        log.warning("恢复队列：失败，本次跳过", exc_info=True)
    try:
        from app.features.image import job_ledger
        pending = job_ledger.load()
    except Exception:
        log.warning("恢复：读账本失败，本次跳过", exc_info=True)
        return None
    if not pending:
        return None
    log.info("恢复：账本里有 %d 张没投递完的图，开始补发", len(pending))

    def run():
        from app.features.image import job_ledger
        for tag, rec in pending.items():
            try:
                done = _resume_one(tag, rec)
            except Exception:
                log.warning("恢复：%s 处理失败，留到下次启动", tag, exc_info=True)
                continue
            if not done:
                continue
            try:
                # 补发/告知处理完就把重跑存档一起清掉，否则这条已提交的单
                # 下次启动还会被 `_restore_queued` 当成没开跑的任务再排一次。
                from app.features.image import queue_store
                queue_store.drop(tag)
            except Exception:
                log.warning("恢复：%s 清队列存档失败", tag, exc_info=True)
            try:
                job_ledger.remove(tag)
            except Exception:
                log.warning("恢复：%s 划账失败", tag, exc_info=True)
        log.info("恢复：补发流程结束")

    t = threading.Thread(target=run, name="resume-pending", daemon=True)
    t.start()
    return t
