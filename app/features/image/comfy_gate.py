"""跨进程的 ComfyUI 独占闸门（2026-10-18 用户提出「漫画要和机器人一样排队」）。

## 它解决什么

漫画工作台跑在 Flask 进程（`python agent.py`），QQ 机器人在 bot 进程
（`python -m app.qq_bot`）。两边各自的 `image_jobs` 队列、worker、「连画了几张」
计数**都只在自己进程里成立**，而 ComfyUI 只有一张卡。于是：

- QQ 侧 `COMFY_RELEASE_AFTER_TOTAL` / 同渠道连画 / 内存守卫 一触发
  `_restart_comfy()`，正在跑的漫画格当场被掐——用户看到的就是「漫画任务
  突然结束」；
- 反过来漫画每 3 格重启一次 ComfyUI，QQ 里等着的那张同样被掐。

## 做法

一把**目录锁**（`state/comfy.lock/`，`os.mkdir` 是原子的，Windows 一样成立）
＋ 心跳租约：

- 拿锁 = `os.mkdir` 成功；锁里写 `owner.json`（谁在跑、哪个 pid、什么时候开始、
  最后一次心跳、一个随机 token）。
- 拿着的人起一条守护线程每 `HEARTBEAT` 秒刷一次；释放时停线程、删文件、删目录。
- 别人要判断「能不能重启 ComfyUI」只看 `busy_others()`：**有别的进程在跑就
  绝不重启**，宁可这一轮什么都不做。
- 等锁的人每秒试一次，等到对方跑完（一次 anima 20~60 秒）。

## 排队号（2026-10-26 补，用户报「漫画台写真没进 QQ 的队列」）

原来只有抢占：谁 `mkdir` 快谁上。实测 15:22 那次网页侧**等了 12 分钟一次没抢到**
——QQ 的 worker 是「释放 → 立刻取下一张 → mkdir」，间隔毫秒级；网页侧每秒才试
一次。只要 QQ 队列不断粮，网页侧就被饿死。

现在等锁前先登记一张票（`state/comfy.queue/<纳秒时间戳>-<pid>-<rand>.ticket`），
**只有队首才有资格 mkdir**，先来先跑。票用 mtime 当心跳：持锁方靠 `Gate` 的
心跳线程刷，排队方每次轮询刷；所以「卡在排队里很久的人」不会被误判成僵尸。
只有心跳真的停了（进程被强杀）才在 `TICKET_STALE` 秒后清掉。

⚠️ **两个进程都要用上这一版才有效**：老进程不登记票，`mkdir` 一空就抢，
无视队首——那等于给它开了后门。升级后必须把 5174 和 QQ 一起重启。

## 待跑计数（2026-11-25 补，用户报「我提交 5 张，QQ 那边说已经在画了」）

票是**开跑前**才登记的，所以某个进程队列里排着的 N 张一张票都没有，别人看
不见。现在另加一套「待跑计数」（`state/comfy.pending/`）：入队即 +1、终结即
-1，谁要报数就把所有进程的计数加起来。

**两套东西各管各的，别混**：

| | 排队号 `ticket` | 待跑计数 `cnt` |
|---|---|---|
| 管什么 | **顺序**（谁先 mkdir 谁先跑） | **数量**（前面还有几张） |
| 何时登记 | worker 取到任务、准备开跑 | 一进队列就登记 |
| 谁读 | `hold()` 自己 | `jobs.ahead_of()` 报数、状态页 |

## 关键取舍

- **幂等/僵尸**：进程被强杀时目录不会自己消失。心跳停顿超过 `STALE` 秒即视为
  失效，接管前先清掉。`STALE` 必须明显大于 `HEARTBEAT`，又不能长到让一次崩溃
  卡死全场——90 秒 ≈ 一格 20 秒 + 三次重试，够用。
- **只锁 ComfyUI**：NAI 走云端，压根不进这把锁（调用方在 `image_jobs._worker`
  里按 `chan.local` 分叉）。
- **不锁「等队列」**：worker 取到任务才拿锁，空闲排队时一律不持锁，否则对方
  永远等不到。
- **token 校验**：释放前比对 owner.json 里的 token，防止「自己的锁被判僵尸、
  被别人抢走之后又误删别人的」。
- **失败一律不阻塞出图**：拿不到锁（超时）由调用方决定怎么办；本模块只抛
  `TimeoutError`，不自杀、不改全局状态。
"""

import atexit
import json
import logging
import os
import sys
import threading
import time
import uuid

from app.config import state_path

log = logging.getLogger("comfy_gate")

# 锁目录名（state/ 下）。空目录 = 没人持有。
LOCK_NAME = "comfy.lock"

# 排队号目录名（state/ 下）。文件名即顺序，谁最小谁是队首。
QUEUE_NAME = "comfy.queue"

# 全局单调号源（2026-12-05 方案 A）：跨进程共享的递增序号，入队即领号，
# 闸门按号 FIFO。号落盘持久化，重启后续号不重置。
SEQ_NAME = "comfy.nextseq"
SEQ_LOCK_NAME = "comfy.seq.lock"

# 待跑计数目录名（state/ 下）。每个进程一个文件，内容是「我还有几张没跑」。
# 见文件末尾「待跑计数」那一节。
PENDING_NAME = "comfy.pending"

# 排队号被判僵尸的门槛：票的 mtime 超过这么久没被刷过 = 等的人已经死了。
# 和锁用同一个数量级：持锁方每 HEARTBEAT(10s) 刷一次、排队方每 POLL(1s) 刷一次，
# 都远小于 90 秒；而真被强杀的进程留下的票最多挡 90 秒。
TICKET_STALE = 90.0

# 多久扫一次僵尸票。排队轮询是每秒一次，扫秒表不能跟着每秒扫（listdir 白花）。
TICKET_SWEEP_EVERY = 5.0

# 心跳间隔：持锁方多久刷一次 owner.json
HEARTBEAT = 10.0

# 判僵尸的门槛：心跳停顿超过这么久就算持有者已经死了，可以抢。
# 必须 > HEARTBEAT（否则正常持锁的会被误判），95 秒 ≈ 一格 20 秒跑三次还有余。
STALE = 90.0

# 等锁的重试间隔。1 秒足够细（对方一格 20 秒起步），又不会把 CPU 烧起来。
POLL = 1.0

# 默认最长等多久。QQ 队列里排几张 + 一格两三分钟，30 分钟是「肯定出问题了」的量级。
DEFAULT_WAIT = 1800.0


def lock_dir():
    return state_path(LOCK_NAME)


def queue_dir():
    """排队号目录。不存在 = 没人排队。"""
    return state_path(QUEUE_NAME)


def _ticket_path(priority=False):
    """一张新票的路径。文件名自带顺序：纳秒时间戳定长 20 位 → 字典序即先后。

    后面两段（pid、随机串）只用来区分「同一纳秒」和排查时认出是谁，不参与
    排序（时间戳位数固定，排在前面）。

    `priority` 参数保留只为兼容老调用方，**不再影响排序**（2026-12-13 用户
    拍板）：漫画台「独占通道」的本意是一次性把 5 格推上队列、让它们连排，
    不是插到队首。原先的 `!` 前缀确实能让它们排最前，代价是 5 张还在本地
    排队、没人认领时会把队首焊死 14 分钟（见 `_beat_tickets` 那段）。现在
    一律普通票，按全局号 gseq 正常 FIFO。
    """
    return os.path.join(queue_dir(), "%020d-%08d-%s.ticket"
                        % (time.time_ns(), os.getpid(), uuid.uuid4().hex[:8]))


def make_ticket(priority=False):
    """登记一张票，返回路径。失败返回空串（调用方退化为纯抢占）。

    不抛异常：排队号是**公平性优化**，不是正确性前提。目录建不出来（权限、
    磁盘满）时宁可回到老行为继续出图，也不能让 ComfyUI 彻底用不了。
    """
    for _ in range(3):
        fp = _ticket_path(priority)
        try:
            os.makedirs(queue_dir(), exist_ok=True)
            with open(fp, "x", encoding="utf-8"):
                pass
            return fp
        except FileExistsError:
            continue                    # 文件名撞了（纳秒级几乎不可能），重抽
        except OSError as e:
            log.warning("排队号登记失败（%s）——本次退回纯抢占", e)
            return ""
    log.warning("排队号连撞三次文件名——本次退回纯抢占")
    return ""


def _tickets():
    """当前所有排队号，**按先后排好序**。读不到目录 = 空。"""
    try:
        names = os.listdir(queue_dir())
    except OSError:
        return []
    return sorted(n for n in names if n.endswith(".ticket"))


def _touch(fp):
    """刷票的心跳（mtime）。持锁方和排队方都要刷，否则被当僵尸清掉。"""
    try:
        os.utime(fp, None)
    except OSError:
        pass


def _drop_ticket(fp):
    if not fp:
        return
    try:
        os.remove(fp)
    except OSError:
        pass


def drop_ticket(fp):
    """公开摘票接口（2026-12-05）：任务终结 / 取消时由 jobs 调。幂等。"""
    _drop_ticket(fp)


# ─── 正在闸门前等的票（2026-12-13）──────────────────────────────
#
# 票改成「入队即登记」之后，任务在本地队列里排着、worker 还没接手，这段
# 空档没人刷票的 mtime，会被 90 秒僵尸扫描清掉。原先的补法是让进程心跳把
# 本进程**所有**票一起摸一遍（`_beat_tickets`）——副作用是「票在队首、却没
# 人去 mkdir」的情况永远清不掉：2026-12-13 实测漫画台 5 格一次性入队后占住
# 队首 14 分钟，后面 11 张全卡在等锁。
#
# 现在只保活**真正在 hold() 里等**的票：没被认领的票停止心跳，90 秒后自动
# 作废，队首自然让位。登记/摘除都在 hold() 的生命周期里做，set 只存 basename。
_wait_lock = threading.Lock()
_waiting = set()


def _mark_waiting(ticket):
    if not ticket:
        return
    with _wait_lock:
        _waiting.add(os.path.basename(ticket))


def _unmark_waiting(ticket):
    if not ticket:
        return
    with _wait_lock:
        _waiting.discard(os.path.basename(ticket))


# ─── 全局单调号源（2026-12-05 方案 A）─────────────────────────
#
# 老机制票是「worker 取到任务、准备开跑」才登记，跨进程先后 ≠ 提交先后：
# 对方 worker 一忙，队里老单一张票都没有，这边空转就能连续拿锁。改成入队
# 即领全局号、入队即出票，闸门按号 FIFO，后来者必须等前面排完。
#
# 号源是跨进程共享的一个整数：读改写用 mkdir 目录锁串行（和 comfy.lock
# 同一套原子手法），写盘走 tmp + os.replace。失败一律不拒单——号是公平性
# 优化，不是出图前提。

def _seq_path():
    return state_path(SEQ_NAME)


def _seq_lock_dir():
    return state_path(SEQ_LOCK_NAME)


def _read_seq():
    try:
        with open(_seq_path(), encoding="utf-8") as f:
            return max(0, int((f.read() or "0").strip() or 0))
    except (OSError, ValueError):
        return 0


def _write_seq(n):
    tmp = _seq_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(int(n)))
    os.replace(tmp, _seq_path())


def _seq_critical(fn):
    """目录锁串行化读改写；拿不到锁兜底直接跑一次（单进程内几乎不会到这）。"""
    lock = _seq_lock_dir()
    for _ in range(50):
        try:
            os.mkdir(lock)
        except FileExistsError:
            time.sleep(0.02)
            continue
        try:
            return fn()
        finally:
            try:
                os.rmdir(lock)
            except OSError:
                pass
    return fn()


def alloc_seq():
    """领一个全局递增号，返回整数。写盘失败从 1 起也不抛。"""
    def _():
        n = _read_seq() + 1
        _write_seq(n)
        return n
    try:
        return _seq_critical(_)
    except OSError:
        log.warning("全局号源读写失败——本次用进程内临时号")
        return _read_seq() + 1


def note_seq(n):
    """保证号源不小于 n（恢复旧任务后调用，避免新单领到老号前面）。"""
    n = int(n or 0)
    if n <= 0:
        return
    def _():
        if n > _read_seq():
            _write_seq(n)
    try:
        _seq_critical(_)
    except OSError:
        pass


def _ticket_seq(name):
    """票文件名里的全局号（去掉优先票 `!` 前缀后的第一段定长数字）。

    老票第一段是纳秒时间戳；解析不出数字返回 None，排序/报数时跳过。
    """
    s = name[1:] if name.startswith("!") else name
    head = s.split("-", 1)[0]
    try:
        return int(head)
    except ValueError:
        return None


def ticket_ahead(gseq):
    """全局号比 gseq 小的存活票数（「前面还有几张」的全局口径）。"""
    gseq = int(gseq or 0)
    if gseq <= 0:
        return 0
    n = 0
    for name in _tickets():
        s = _ticket_seq(name)
        if s is not None and s < gseq:
            n += 1
    return n


def register_ticket(gseq, priority=False):
    """入队即占全局位，返回票路径；失败返回 ""（调用方退回纯抢占）。

    文件名第一段是定长 20 位全局号，字典序即号序。`priority` 只为兼容老
    调用方保留，**不再加 `!` 前缀、不插队**（2026-12-13 用户拍板，理由见
    `_ticket_path`）。
    """
    gseq = int(gseq or 0)
    for _ in range(2):
        fp = os.path.join(queue_dir(),
                          "%020d-%08d-%s.ticket"
                          % (gseq, os.getpid(), uuid.uuid4().hex[:8]))
        try:
            os.makedirs(queue_dir(), exist_ok=True)
            with open(fp, "x", encoding="utf-8"):
                pass
            return fp
        except FileExistsError:
            continue
        except OSError as e:
            log.warning("全局排队号登记失败（%s）——本次退回纯抢占", e)
            return ""
    log.warning("全局排队号文件名连撞——本次退回纯抢占")
    return ""


def _sweep_tickets():
    """清掉心跳已停的票（进程被强杀留下的）。别人清不到的自己下一轮再清。"""
    now = time.time()
    d = queue_dir()
    for name in _tickets():
        fp = os.path.join(d, name)
        try:
            if now - os.path.getmtime(fp) <= TICKET_STALE:
                continue
            os.remove(fp)
            log.warning("清掉一张僵尸排队号 %s（心跳已停超过 %.0f 秒）",
                        name, TICKET_STALE)
        except OSError:
            pass


def _my_turn(ticket):
    """轮到我了吗：是不是队首。

    票没了（被当僵尸清掉、或目录读不到）一律算「轮到我」——否则自己就永远
    等一张不存在的票，把这一格卡死到超时。
    """
    if not ticket:
        return True
    names = _tickets()
    if not names:
        return True
    me = os.path.basename(ticket)
    if me not in names:
        return True
    return names[0] == me


def _ahead(ticket):
    """前面还有几张票（只用来写日志）。"""
    if not ticket:
        return 0
    names = _tickets()
    me = os.path.basename(ticket)
    try:
        return max(0, names.index(me))
    except ValueError:
        return 0


def _owner_file():
    return os.path.join(lock_dir(), "owner.json")


def _read_owner():
    """读锁里的持有者信息；读不到（没锁/文件坏了）返回 None。"""
    try:
        with open(_owner_file(), "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _dir_age():
    try:
        return max(0.0, time.time() - os.path.getmtime(lock_dir()))
    except OSError:
        return 0.0


def _is_stale():
    """这把锁是不是僵尸（持有者已经死了）。

    两种形状都算：① owner.json 在但心跳太旧；② 目录在、owner.json 还没写出来
    （mkdir 成功后进程立刻被杀）且目录本身也旧了。
    """
    d = _read_owner()
    if d is None:
        return _dir_age() > STALE
    beat = d.get("beat") or d.get("since") or 0
    try:
        return (time.time() - float(beat)) > STALE
    except (TypeError, ValueError):
        return True


def _clear_stale():
    """清掉僵尸锁。清不掉就返回 False（别的进程正在抢先，下一轮再看）。"""
    try:
        fp = _owner_file()
        if os.path.isfile(fp):
            os.remove(fp)
        os.rmdir(lock_dir())
        log.warning("清掉一个僵尸 ComfyUI 锁（心跳已停超过 %.0f 秒）", STALE)
        return True
    except OSError:
        return False


def _write_owner(token, label):
    d = {"pid": os.getpid(), "token": token, "label": label,
         "since": time.time(), "beat": time.time()}
    try:
        os.makedirs(lock_dir(), exist_ok=True)
        with open(_owner_file(), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        return True
    except OSError as e:
        log.warning("写 ComfyUI 锁信息失败（%s）——锁仍然有效，只是没法标主人", e)
        return False


def holder():
    """当前持有者（未过期才算）；没人持有返回 None。"""
    if not os.path.isdir(lock_dir()):
        return None
    if _is_stale():
        return None
    return _read_owner()


def busy_others():
    """**别的进程**正在用 ComfyUI 吗？

    只认 pid 不同：自己持锁时（正在提交/等图）重启决策是允许的——
    那正是「提交前先重启」正常路径。同进程多线程的情况不存在
    （本地通道 `workers=1`，串行）。
    """
    d = holder()
    if not d:
        return False
    try:
        return int(d.get("pid") or 0) != os.getpid()
    except (TypeError, ValueError):
        return True


def describe(d):
    """一句话说清「现在是谁在跑」——日志和超时提示都用它。"""
    if not d:
        return "未知"
    label = str(d.get("label") or "").strip()
    pid = d.get("pid")
    try:
        age = time.time() - float(d.get("since") or time.time())
    except (TypeError, ValueError):
        age = 0.0
    return "%s%s，已跑 %.0f 秒" % (label or "另一个进程", " (pid %s)" % pid if pid else "", age)


class Gate:
    """一次持锁。用 hold() 拿，用 release() 放；也可以 with 语句。

    `ticket` 是这次持锁时占的排队号：持锁期间一直留着（不然别人会以为队首
    空了出来抢），释放时和锁一起摘掉——**而且必须是先摘锁、再摘票**，见
    `release` 里的注释。
    """

    def __init__(self, token, label, ticket=""):
        self.token = token
        self.label = label
        self.ticket = ticket
        self._stop = threading.Event()
        self._beat = threading.Thread(target=self._heartbeat, daemon=True,
                                      name="comfy-gate-heartbeat")

    def _heartbeat(self):
        while not self._stop.wait(HEARTBEAT):
            d = _read_owner()
            # token 对不上 = 锁已经被判僵尸、别人抢走了 → 自己悄悄停手，
            # 别去覆盖别人的 owner.json（那会把真正在跑的人写没）。
            if not d or d.get("token") != self.token:
                log.warning("ComfyUI 锁已易主（%s），本次心跳停止", self.label)
                return
            d["beat"] = time.time()
            try:
                with open(_owner_file(), "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
            except OSError:
                pass
            # 票也要刷：一张 anima 大图能跑两三分钟，票的 mtime 停在开跑那一刻，
            # 排队的人会把它当僵尸清掉、然后一堆人同时来抢锁。
            _touch(self.ticket)

    def release(self):
        self._stop.set()
        d = _read_owner()
        if d and d.get("token") != self.token:
            # 已经不是自己的锁了，别删别人的——**但自己的票必须摘掉**。
            # 留着的话自己永远是队首，整条队谁也不许抢，全卡到 30 分钟超时。
            _drop_ticket(self.ticket)
            return
        # 顺序不能反：先还锁、再摘票。反过来的那一瞬，下一位成了队首、锁却还
        # 在，它会 mkdir 失败白等一轮；这个顺序下是最多一次 POLL 的交接延迟。
        try:
            fp = _owner_file()
            if os.path.isfile(fp):
                os.remove(fp)
            os.rmdir(lock_dir())
        except OSError:
            pass
        _drop_ticket(self.ticket)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


class GateAborted(Exception):
    """等锁期间收到取消回调主动放弃。调用方自行走取消收尾（如 jobs._finish）。"""


def hold(label="", timeout=DEFAULT_WAIT, priority=False, ticket="", abort_check=None):
    """拿锁（阻塞直到拿到或超时/被取消）。返回 Gate；超时抛 TimeoutError，
    abort_check() 为真抛 GateAborted（票由 finally 摘掉）。

    label 只用于日志/排查（`state/comfy.lock/owner.json` 里能看到「谁在跑」）。

    `ticket`（2026-12-05 方案 A）：入队时已经登记好的全局票路径。传了就复用，
    不传（老调用方 / 测试直接 hold）才在这儿现登一张，行为与从前一致。

    排队（2026-10-26）：进来先登记一张票，**队首才有资格 mkdir**。票在自己
    拿到锁时移交给 Gate（持锁期间留着），超时/异常路径在 finally 里摘掉——
    不摘的话这张票会一直挡在队首，把后面所有人卡死。

    priority（2026-11-11 漫画台独占通道）：True 时登记优先票，排到所有已
    在排队的普通票前面（正在跑的那张不打断——打断等于废掉别人正在出的图）。
    只有站主自己的提交会传，QQ / 群友路径全是默认 False。
    """
    start = time.time()
    warned = False
    ticket_tried = False
    swept_at = 0.0
    # 票路径必须是字符串：测试替身 / 手搓 Job 上这一项可能是 Mock 或别的非串，
    # 一律按「没带票」处理、由下面现登一张；否则 os.utime 收到 Mock 会崩掉 worker 线程。
    if not isinstance(ticket, str):
        ticket = ""
    try:
        while True:
            if abort_check is not None and abort_check():
                raise GateAborted("任务已取消，放弃等待 ComfyUI")
            if not ticket_tried:
                # 只试一次：登记失败（权限/磁盘）就老老实实退回纯抢占，
                # 别每轮 POLL 都重试一遍把日志刷满。
                ticket_tried = True
                if not ticket:
                    ticket = make_ticket(priority)
                # 票一旦开始被 hold 轮询，才算「有人在认领」——进程心跳只保活
                # 这些（见 `_beat_tickets`）；入队后没人接的票会自然过期。
                _mark_waiting(ticket)
            if ticket:
                _touch(ticket)              # 排队中也要刷，别被当僵尸
                now = time.time()
                if now - swept_at > TICKET_SWEEP_EVERY:
                    swept_at = now
                    _sweep_tickets()
            if not _my_turn(ticket):
                if not warned:
                    log.info("ComfyUI 排队中：前面还有 %d 个（%s 等）",
                             _ahead(ticket), label or "未命名任务")
                    warned = True
                if time.time() - start >= timeout:
                    raise TimeoutError(
                        "等 ComfyUI 空出来超过 %.0f 分钟（%s，还在排队）"
                        % (timeout / 60.0, describe(holder())))
                time.sleep(POLL)
                continue
            try:
                os.makedirs(os.path.dirname(lock_dir()), exist_ok=True)
                os.mkdir(lock_dir())
            except FileExistsError:
                if _is_stale() and _clear_stale():
                    continue
                if not warned:
                    log.info("ComfyUI 正被 %s 占用，排队等它跑完（%s 等）",
                             describe(holder()), label or "未命名任务")
                    warned = True
                waited = time.time() - start
                if waited >= timeout:
                    raise TimeoutError(
                        "等 ComfyUI 空出来超过 %.0f 分钟（%s）"
                        % (timeout / 60.0, describe(holder())))
                time.sleep(POLL)
                continue
            except OSError as e:
                # mkdir 的其他失败（权限/路径）不该把出图卡死，退化成「没有闸门」
                log.warning("ComfyUI 闸门不可用（%s），这次不加锁直接跑", e)
                return Gate("", label)

            token = uuid.uuid4().hex
            _write_owner(token, label)
            waited = time.time() - start
            if waited > 1.0:
                log.info("取得 ComfyUI 独占（%s，排队等了 %.1f 秒）",
                         label or "未命名任务", waited)
            gate = Gate(token, label, ticket=ticket)
            # 票交给 Gate：此后由 Gate 的心跳刷，进程心跳不必再管它。
            _unmark_waiting(ticket)
            ticket = ""                     # 票交给 Gate 了，finally 别再删
            gate._beat.start()
            return gate
    finally:
        _unmark_waiting(ticket)
        _drop_ticket(ticket)


# ─── 待跑计数（2026-11-25，用户拍板「方案 A」）────────────────
#
# ## 它解决什么
#
# 用户的原话：「网页端 3 张在排队，QQ 端又发一张，那 QQ 就能看到前面还有 3 张
# 在排。我不在乎前面那 3 张是网页端的还是 QQ 端的，我只需要知道一个准确的数。」
#
# 上面那套票（ticket）解决不了这个：票只在 worker **取到任务、准备开跑**时
# 才登记（见 `hold`），所以某个进程队列里排着的 N 张**一张票都没有**。QQ 端
# 这时入队，`ahead` 数出来是 0 或 1，回执说「已经在画了」，实际要等 5 分钟
# ——2026-11-25 用户实测踩到了这个。
#
# ## 做法：一个计数器，不是队列
#
# ⚠️ 刻意**不**做成跨进程任务队列：出图调度本来就靠抢锁，谁先抢到谁跑，这对
# 用户来说是公平的；他缺的只是「一个准确的数」。把任务搬到跨进程队列要动
# `_Channel.queue` 的排序 / 冷却 / 每会话在途 / 连环取消一整套，得不偿失。
#
# 所以这里只共享一个整数：每个进程一个文件 `state/comfy.pending/<pid>-<rand>.cnt`，
# 内容是**本进程待跑（含正在跑）的本地张数**。
#
# - 入队 +1、任务终结 -1（挂载点在 `jobs.enqueue` / `jobs._finish`）。
# - 全局待跑 = 所有活着的计数文件之和。
# - 「前面还有几张」= 本进程队列位置 + **其它**进程的计数。
#
# 为什么是「每进程一个文件」而不是「每张图一个文件」：一次批量 5 张只是把同一
# 个文件重写 5 次，目录里始终只有 2~3 个文件，`sum` 一遍的成本可以忽略；也不
# 需要为 20 个文件轮询。
#
# ## 进程被强杀
#
# 计数文件不会自己消失，所以和锁一样用 **mtime 当心跳**：`add_pending`/
# `release_pending` 每次重写都会刷新 mtime，另有 `_beat_pending` 线程每
# `PENDING_BEAT` 秒刷一次（**必须要有**：一个进程可能十分钟不增不减，光靠
# 「重写时刷新」会被别家当成僵尸清掉，于是它排着的队凭空消失）。
# 超过 `PENDING_STALE` 没刷过 = 进程已经死了，不计入，并顺手删掉。
#
# ## 失败一律不阻塞出图
#
# 计数器只影响**报数**，不影响能不能出图。目录建不出来、写不进去，一律
# 当作「这个进程没登记」，`pending_others()` 少算它——数字偏差远好过出不了图。

# 计数心跳间隔。要明显小于 PENDING_STALE，又要小到不会让别的进程误判。
PENDING_BEAT = 20.0

# 计数被判僵尸的门槛（秒）。取 3 倍心跳：一次网络抖动 / GC 停顿不至于让整条
# 队凭空消失，而真的崩了的进程最多挡 60 秒。
PENDING_STALE = 60.0

# 本进程的计数文件路径（首次用到时定下）。多线程同时登记要加锁。
# ⚠️ 必须是 **RLock**：add_pending / release_pending 持锁后还会调 `_write_mine`
# → `_pending_file`，非可重入锁会自己把自己锁死。
_pending_lock = threading.RLock()
# [0] = 本进程的文件名主干（`<pid>-<随机>`）。**只存主干**，来源段按需拼，
# 见 `_pending_file`。测试直接把它清成 "" 来重置，保持老形状别改成 dict。
_pending_path = [""]
_pending_beat_started = [False]

# ─── 来源分栏（2026-11-29 用户拍板）────────────────────────────
#
# 用户原话：「任务已提交，前面还有 10 张在排队。QQ 十张，网页零张。」他要
# 拿这个数决定去哪边排。所以计数从「每进程一个整数」变成「每进程每来源一个
# 整数」——文件名 `...-qq.cnt` / `...-web.cnt`。老格式（没有来源段的
# `...-deadbeef.cnt`）读成 unknown，只计入总数、不硬塞进任何一栏：那多半是
# 还没重启的旧进程写的，猜一边就会给对方一个假数字。
#
# 判断「本进程是哪一栏」用启动命令行，不靠调用方传：`python -m app.qq_bot`
# 就是 QQ 机器人，其余（`python agent.py` / 5175 / 测试）全算网页。用户口径
# 是「一个 QQ 进程、一个网页进程」，跑图台 / 漫画台 / moss / 群友都在网页
# 进程里，归网页。
PENDING_SRCS = ("qq", "web")
_proc_src = [""]                # [0] = 缓存的本进程来源


def _is_qq_process():
    """本进程是不是 QQ 机器人（`python -m app.qq_bot`）。"""
    orig = " ".join(str(a) for a in (getattr(sys, "orig_argv", None) or []))
    orig = orig.replace("\\", "/").lower()
    if "app.qq_bot" in orig or "app/qq_bot" in orig:
        return True
    main = sys.modules.get("__main__")
    spec = getattr(main, "__spec__", None)
    return getattr(spec, "name", "") == "app.qq_bot"


def proc_src():
    """本进程算哪一栏：QQ 机器人进程 = qq，其余 = web。"""
    if not _proc_src[0]:
        _proc_src[0] = "qq" if _is_qq_process() else "web"
    return _proc_src[0]


def set_proc_src(src):
    """显式指定本进程的来源（入口处调；不是 PENDING_SRCS 里的就忽略）。"""
    src = str(src or "").strip().lower()
    if src in PENDING_SRCS:
        _proc_src[0] = src


def _src_of_name(name):
    """文件名 → 来源段。没有（老格式）返回 ""。"""
    base = name[:-4] if str(name).endswith(".cnt") else str(name)
    parts = base.split("-")
    if len(parts) >= 3 and parts[-1] in PENDING_SRCS:
        return parts[-1]
    return ""


def pending_dir():
    """待跑计数目录。不存在 = 没人登记过（也没人排队）。"""
    return state_path(PENDING_NAME)


def _pending_stem():
    """本进程的文件名主干（首次调用时定下来，之后恒定）。

    ⚠️ 只缓存**主干**、每次现拼目录：`pending_dir()` 是 `state_path()` 算出来
    的，测试会 patch 它（临时目录）。缓存整个路径的话，patch 之后还指着老目录，
    写失败判据就测不出来了。
    """
    with _pending_lock:
        if not _pending_path[0]:
            _pending_path[0] = "%08d-%s" % (os.getpid(), uuid.uuid4().hex[:8])
        return _pending_path[0]


def _pending_file(src=""):
    """本进程在某个来源下的计数文件路径（src 空 = 本进程的那一栏）。"""
    return os.path.join(pending_dir(),
                        "%s-%s.cnt" % (_pending_stem(), src or proc_src()))


def _my_files():
    """本进程所有来源的计数文件名（集合）。没登记过 = 空集。"""
    if not _pending_path[0]:
        return set()
    stem = _pending_path[0]
    return {"%s-%s.cnt" % (stem, s) for s in PENDING_SRCS}


def _live_pending_files():
    """所有**活着**的计数文件 → [(路径, 张数)]。僵尸顺手删掉。

    读不出来的（半截文件、内容坏了）按 0 算，不删——可能对方正在写。
    """
    d = pending_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return []
    now = time.time()
    out = []
    for name in names:
        if not name.endswith(".cnt"):
            continue
        fp = os.path.join(d, name)
        try:
            age = now - os.path.getmtime(fp)
        except OSError:
            continue                    # 刚好被删了，下一轮再说
        if age > PENDING_STALE:
            try:
                os.remove(fp)
                log.warning("清掉一个僵尸待跑计数 %s（心跳已停 %.0f 秒）",
                            name, age)
            except OSError:
                pass
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                n = int((f.read() or "0").strip() or 0)
        except (OSError, ValueError):
            n = 0
        out.append((fp, max(0, n)))
    return out


def _beat_tickets():
    """刷**正在闸门前等**的票心跳（2026-12-05 方案 A，2026-12-13 收窄）。

    只刷 `_waiting` 里那几张（`hold()` 已接手、正在轮询的）。原先按 pid 段
    无差别刷本进程所有票，等于给「票在队首、却没人去 mkdir」的情况强行续命，
    90 秒僵尸扫描永远清不掉——2026-12-13 就这样把整条队焊死 14 分钟。

    没人认领的票现在会正常过期：`hold()` 的 `_my_turn` 对「票已经不在了」
    一律算轮到我，所以票没了只是丢一个排队位置，不会卡住出图。
    """
    mine = "%08d" % os.getpid()
    with _wait_lock:
        live = set(_waiting)
    if not live:
        return
    try:
        names = os.listdir(queue_dir())
    except OSError:
        return
    for name in names:
        if not name.endswith(".ticket") or name not in live:
            continue
        body = name[1:] if name.startswith("!") else name
        parts = body.split("-")
        if len(parts) >= 2 and parts[1] == mine:
            try:
                os.utime(os.path.join(queue_dir(), name), None)
            except OSError:
                pass


def _beat_pending():
    """后台心跳：每 PENDING_BEAT 秒把自己那几个计数文件的 mtime 刷一下。

    只在**已经登记过**（文件路径定下来且文件存在）时才动，从不创建——
    没有待跑任务的进程不该在目录里留一张「0」的票。
    """
    while True:
        time.sleep(PENDING_BEAT)
        try:
            if _pending_path[0]:            # 登记过才刷（没登记就不该出现在目录里）
                for s in PENDING_SRCS:
                    fp = _pending_file(s)
                    if os.path.isfile(fp):
                        os.utime(fp, None)
            _beat_tickets()
        except OSError:
            pass


def _ensure_pending_beat():
    with _pending_lock:
        if _pending_beat_started[0]:
            return
        _pending_beat_started[0] = True
        threading.Thread(target=_beat_pending, daemon=True,
                         name="comfy-pending-heartbeat").start()
        # 正常退出时把自己的计数摘掉（2026-11-25）：不摘的话，用户重启 5174
        # 之后 QQ 端还会看到「前面还有 5 张」一直挂到 PENDING_STALE 过期，
        # 明明那边已经空了。
        #
        # ⚠️ atexit 只在正常退出时跑。被强杀 / `os._exit` / 断电都走不到这里，
        # 所以 `_live_pending_files` 的 mtime 僵尸判活**不能删**——那是兜底。
        atexit.register(_drop_mine)


def _drop_mine():
    """删掉本进程的计数文件（正常退出时调）。两个来源都要删。"""
    if not _pending_path[0]:
        return
    for s in PENDING_SRCS:
        try:
            os.remove(_pending_file(s))
        except OSError:
            pass


def _read_mine(src=""):
    """本进程某个来源当前登记的张数；src 空 = 所有来源之和。"""
    if not _pending_path[0]:
        return 0
    if src:
        try:
            with open(_pending_file(src), "r", encoding="utf-8") as f:
                return max(0, int((f.read() or "0").strip() or 0))
        except (OSError, ValueError):
            return 0
    return sum(_read_mine(s) for s in PENDING_SRCS)


def _write_mine(n, src=""):
    """把本进程某个来源的张数写成 n。n<=0 时删掉文件（不占着目录）。"""
    fp = _pending_file(src)
    if n <= 0:
        try:
            os.remove(fp)
        except OSError:
            pass
        return True
    try:
        os.makedirs(pending_dir(), exist_ok=True)
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(n))
        os.replace(tmp, fp)             # 原子替换：别人永远读不到半截文件
        _ensure_pending_beat()
        return True
    except OSError as e:
        log.warning("待跑计数写入失败（%s）——本次这张不计入全局排队长", e)
        return False


def add_pending(n=1, src=""):
    """本进程多排了 n 张（入队时调）。返回登记后的张数。

    `src` 不传 = 本进程那一栏（`proc_src()`）。失败返回 -1，**调用方不许
    因此拒单**：计数器只影响报数。
    """
    src = src or proc_src()
    with _pending_lock:
        cur = _read_mine(src) + n
        return cur if _write_mine(cur, src) else -1


def release_pending(n=1, src=""):
    """本进程少了 n 张（任务终结时调）。

    `src` 必须和入队时那一次一致（jobs 用 `job._pending_src` 记着），否则
    减错桶：QQ 那张减到网页头上，两边数字一起失真。
    必须保证「加了就一定减」：减多了（变成负数）按 0 处理，宁少不多——
    负数会让别人的 `ahead` 变成 0，报「已经在画了」比报多一张更伤人。
    """
    src = src or proc_src()
    with _pending_lock:
        cur = max(0, _read_mine(src) - n)
        _write_mine(cur, src)
        return cur


def pending_mine(src=""):
    """本进程待跑几张（含正在跑的那张）。src 空 = 所有来源之和。"""
    return _read_mine(src)


def pending_others(src=""):
    """**别的进程**还有几张待跑。

    自己那几个文件不算：调用方（`jobs.ahead_of`）已经把自己队列里的位置单独
    算进去了，加上自己就重复计数了。
    `src` 空 = 全部；指定则只算那一栏（老格式没有来源段的算不进任何一栏）。
    """
    mine = _my_files()
    total = 0
    for fp, n in _live_pending_files():
        name = os.path.basename(fp)
        if name in mine:
            continue
        if src and _src_of_name(name) != src:
            continue
        total += n
    return total


def pending_others_split():
    """别的进程待跑几张，**按来源拆开** → {"qq": n, "web": m, "unknown": k}。

    `unknown` 是老格式文件（没有 `-qq` / `-web` 段，多半是还没重启的旧进程
    写的）。调用方拿它只加进总数、不塞进任何一栏——猜一边就给对方一个假数字。
    """
    out = {"qq": 0, "web": 0, "unknown": 0}
    mine = _my_files()
    for fp, n in _live_pending_files():
        name = os.path.basename(fp)
        if name in mine:
            continue
        out[_src_of_name(name) or "unknown"] += n
    return out

    mine = os.path.basename(_pending_file())
    return sum(n for fp, n in _live_pending_files()
               if os.path.basename(fp) != mine)


def pending_total():
    """全局待跑总张数（所有活着的进程加起来）。状态页 / 排查用。"""
    return sum(n for _fp, n in _live_pending_files())


def pending_breakdown():
    """每个进程各排了几张 → {pid 或文件名: 张数}。排查「到底谁在排队」用。"""
    out = {}
    for fp, n in _live_pending_files():
        name = os.path.basename(fp)
        try:
            pid = int(name.split("-")[0])
        except (ValueError, IndexError):
            pid = name
        out[pid] = out.get(pid, 0) + n
    return out
