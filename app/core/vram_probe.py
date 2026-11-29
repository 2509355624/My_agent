"""显存峰值 / 重启成本探针（2026-11-29）。

只观测、不干预：不改任何阈值、不触发重启，只在 `logs/vram_probe.jsonl`
里多记一份事实，用来回答两个问题：

1. **「同渠道跑两张就重启」还要不要留**——每张记整卡显存峰值，同渠道
   第 1 / 2 / 3 张拉出来一比就知道峰值到底会不会叠（叠不到 1.5GB 就该放宽）。
2. **「换渠道重启」值不值**——每次重启记原因、耗时、重启前后的水位；
   重启后第一张的峰值比不重启时低多少，一次就对上了。

为什么是整卡 used 而不是 ComfyUI 报的 `vram_free`：崩的那次是 TDR
（`0xc000009a` = STATUS_INSUFFICIENT_RESOURCES），整卡额度全被吃掉才崩；
`vram_free` 只算 ComfyUI 自己那本账，桌面/别的进程占的看不见。
`pynvml` 读整卡 used 是 0.1ms 级，200ms 采一次不干扰出图。

**崩溃定位**：`job_start` 每张都写，`job_end` 在 `_finish` 里写（所有终态
都走那里）。进程被蓝屏/TDR 带走时这一对会缺尾巴——jsonl 里剩下的
`job_start` 就是「崩在哪张、当时峰值多少」，不用再从 ComfyUI 日志猜。
"""

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime

log = logging.getLogger("vram_probe")

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG_DIR = os.path.join(_ROOT, "logs")
LOG_PATH = os.path.join(LOG_DIR, "vram_probe.jsonl")

# 采样间隔（秒）。出图的显存爬升是秒级的，200ms 足够抓到峰顶；
# 再密就是白烧 CPU（一张 60 秒的图要 300 次 NVML 调用）。
INTERVAL = 0.2

_lock = threading.Lock()
_handle = None


def _nvml_handle():
    """懒初始化 NVML 句柄；第一次失败后返回 None（后面的采样直接跳过）。"""
    global _handle
    if _handle is not None:
        return _handle
    try:
        import pynvml
        pynvml.nvmlInit()
        _handle = pynvml.nvmlDeviceGetHandleByIndex(0)
    except Exception as exc:                      # noqa: BLE001
        log.warning("NVML 初始化失败，显存探针关闭：%s", exc)
        _handle = False                           # 哨兵：标记「不可用」
    return _handle


def used_mb():
    """整卡已用显存（MB）；读不到返回 None。"""
    h = _nvml_handle()
    if not h or h is False:
        return None
    try:
        import pynvml
        return pynvml.nvmlDeviceGetMemoryInfo(h).used / 2 ** 20
    except Exception:                             # noqa: BLE001
        return None


def _in_test_run():
    """当前进程是不是在跑测试。

    单测里有好几处直接调真实的 `_restart_comfy(timeout=…)` 去走轮询循环，
    那些调用会写进同一个 jsonl、把当天真机数据搅浑（假的重启、假的峰值）。
    生产进程（agent.py / friend_app.py）的 argv 里不会有 unittest / pytest。
    """
    try:
        return any(("unittest" in a) or ("pytest" in a) for a in sys.argv)
    except Exception:                             # noqa: BLE001
        return False


def _write(row):
    """追加一行 JSON。任何 IO 异常都吞掉——探针绝不能影响出图。"""
    if _in_test_run():
        return
    row.setdefault("ts", datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with _lock:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:                             # noqa: BLE001
        log.debug("写显存探针失败", exc_info=True)


class Probe:
    """一张图的全程采样器。`begin()` 起线程，`end()` 停并写一行汇总。"""

    def __init__(self, key, skill="", chan=""):
        self.key = key
        self.skill = skill or ""
        self.chan = chan or ""
        self.start = time.time()
        self.peak = 0.0
        self.start_mb = used_mb()
        self._stop = threading.Event()
        self._th = None

    def begin(self):
        _write({
            "ev": "job_start",
            "key": self.key,
            "skill": self.skill,
            "chan": self.chan,
            "used_mb": None if self.start_mb is None else round(self.start_mb),
        })
        self._th = threading.Thread(target=self._loop, name="vram-probe",
                                    daemon=True)
        self._th.start()
        return self

    def _loop(self):
        while not self._stop.is_set():
            u = used_mb()
            if u is not None and u > self.peak:
                self.peak = u
            self._stop.wait(INTERVAL)

    def end(self, ok=None, err=""):
        self._stop.set()
        if self._th is not None:
            self._th.join(timeout=1.5)
        _write({
            "ev": "job_end",
            "key": self.key,
            "skill": self.skill,
            "chan": self.chan,
            "ok": ok,
            "err": err or "",
            "peak_mb": round(self.peak) if self.peak else None,
            "start_mb": None if self.start_mb is None else round(self.start_mb),
            "signature": signature(),
            "dur_s": round(time.time() - self.start, 1),
        })


def signature():
    """当前「显存温度」的定性标签，给重启前的快照用。

    hot  = 整卡已用 > 10GB（离 12GB 的墙很近，TDR 风险区）
    warm = 8~10GB
    cool = < 8GB
    """
    u = used_mb()
    if u is None:
        return ""
    if u >= 10 * 1024:
        return "hot"
    if u >= 8 * 1024:
        return "warm"
    return "cool"


def job_start(job, chan=""):
    """在 `process()` 里给 job 挂一个采样器（同一个 job 只挂一次）。"""
    key = (getattr(job, "tag", "") or "") + "|" + (getattr(job, "skill", "") or "")
    probe = Probe(key, skill=getattr(job, "skill", "") or "", chan=chan)
    probe.begin()
    return probe


def job_end(probe, ok=None, err=""):
    try:
        probe.end(ok=ok, err=err)
    except Exception:                             # noqa: BLE001
        log.debug("收尾显存探针失败", exc_info=True)


def restart(reason="", ok=None, ms=None, before=None, after=None):
    """记一次 ComfyUI 重启。`before` / `after` 是两次 `signature()` 快照。"""
    _write({
        "ev": "restart",
        "reason": reason or "",
        "ok": ok,
        "ms": None if ms is None else round(ms),
        "before": before or signature(),
        "after": after or signature(),
    })
