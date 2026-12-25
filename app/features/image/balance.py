# -*- coding: utf-8 -*-
"""私聊生图「积分余额」：按人记账、永不过期、接单扣积分、失败原路退回。

2026-12-23 起改为积分制：1 积分 = 1 分钱面值，API 5 积分/张、Agent 7 积分/张；
旧账本里的「张数」按 1 张 = 5 积分平移（文件没有 unit 字段时首次读到自动迁移）。
免费积分仍在 `quota.py`（每天 0 点翻页归零），**这里只管扣完免费后那本不会
归零的账**。扣费顺序：先用免费积分，剩余部分再扣余额。

## 存储形态

`state/image_balance.json`（`state/` 不入 git）：

    {
      "unit": "points",
      "balances": {"455242826": 7275, "...": 0},
      "alias": {"3972249400": "455242826"},
      "pending": {"老大加油": 1000}
    }

- `balances`：{QQ: 剩余积分}，**永不过期**，扣到 0 就删掉这条；
- `alias`：同一个人的小号 → 主号（糕手不是糕手 + 温一壶月光 两号共用一池）；
- `pending`：没有 QQ 号的赞助（老大加油 1 元 → 100 积分），认领前先挂这里。

## 没有内存镜像

跟 `quota.py` 不同，这里**每次都读盘、改完原子写回**（tmp + os.replace）：
账本只在「超出免费额度的第 21 张起」才被碰，一天没几次，读盘成本可以忽略；
不设内存镜像就不存在「两个进程各有一份、谁覆盖谁」的问题。

## 绝不抛错

它在生图热路径上（`_charge_quota`），也在 worker 的收尾里（`_finish`）。
磁盘满、JSON 被手改坏，都只当「余额 0」或「写盘失败」处理，不能让出图挂掉。
"""

import json
import logging
import os
import threading

from app.config import state_path

log = logging.getLogger("image_balance")

# 测试进程里 state_path 自动落临时目录（见 config.state_path）。
# 生产恒为 state/image_balance.json。
PATH = state_path("image_balance.json")

_lock = threading.Lock()

UNIT = "points"
LEGACY_IMAGE_POINT_FACTOR = 5


def _blank():
    return {"unit": UNIT, "balances": {}, "alias": {}, "pending": {}}


def _read_disk():
    """读文件；坏掉 / 不存在一律当空账。"""
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return _blank()
    if not isinstance(data, dict):
        return _blank()
    out = _blank()
    out["unit"] = str(data.get("unit") or "images")
    legacy = out["unit"] != UNIT
    factor = LEGACY_IMAGE_POINT_FACTOR if legacy else 1
    bal = data.get("balances")
    if isinstance(bal, dict):
        for k, v in bal.items():
            try:
                out["balances"][str(k)] = int(v) * factor
            except (TypeError, ValueError):
                continue
    alias = data.get("alias")
    if isinstance(alias, dict):
        out["alias"] = {str(k): str(v) for k, v in alias.items()}
    pending = data.get("pending")
    if isinstance(pending, dict):
        for k, v in pending.items():
            try:
                out["pending"][str(k)] = int(v) * factor
            except (TypeError, ValueError):
                continue
    out["unit"] = UNIT
    if legacy:
        # 旧文件存的是「张」：首次读到按 1 张 = 5 积分平移并落盘，
        # 以后不会再乘第二次（unit 已写成 points）。
        _write_disk(out)
    return out


def _write_disk(data):
    """原子落盘。失败只记日志，不抛。调用方必须已持 _lock。"""
    try:
        d = os.path.dirname(PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PATH)
        return True
    except OSError:
        log.warning("余额账本写盘失败", exc_info=True)
        return False


def _resolve(data, target_id):
    """小号 → 主号；没有 alias 就是自己。"""
    key = str(target_id or "")
    if not key:
        return ""
    return data["alias"].get(key, key)


def get(target_id):
    """某人当前积分余额。没开过 / 余额 0 → 0。"""
    key = str(target_id or "")
    if not key:
        return 0
    with _lock:
        data = _read_disk()
        return int(data["balances"].get(_resolve(data, key), 0))


def charge(target_id, amount=1):
    """扣 amount 积分余额 → (是否扣到, 扣完剩余)。

    余额不足时不扣、返回 (False, 0)——调用方（`_charge_quota`）据此决定这张
    是按余额出的还是根本没扣到。闸（`image_quota_allowed`）平时已经先拦过，
    这里是并发下的最后一道保险。
    """
    key = str(target_id or "")
    if not key:
        return False, 0
    with _lock:
        data = _read_disk()
        who = _resolve(data, key)
        n = int(data["balances"].get(who, 0))
        amount = int(amount)
        if amount <= 0 or n < amount:
            return False, n if n > 0 else 0
        n -= amount
        if n == 0:
            data["balances"].pop(who, None)
        else:
            data["balances"][who] = n
        _write_disk(data)
        return True, n


def refund(target_id, amount=1):
    """退 amount 积分余额（没出图退还），返回退完剩余。

    跟 `quota.refund` 一样只管「退一张」：只有确实扣过余额的 job 才会走到这。
    """
    key = str(target_id or "")
    if not key:
        return 0
    with _lock:
        data = _read_disk()
        who = _resolve(data, key)
        n = int(data["balances"].get(who, 0)) + max(0, int(amount))
        data["balances"][who] = n
        _write_disk(data)
        return n


def snapshot():
    """全体余额 {主号QQ: 积分}（alias 已并到主号）。管理页 / 看板用。"""
    with _lock:
        data = _read_disk()
        out = {}
        for k, v in data["balances"].items():
            canon = data["alias"].get(k, k)
            out[canon] = out.get(canon, 0) + int(v)
        return out


def pending():
    """还没认领的挂账 {名字: 积分}（没有 QQ 号的老赞助）。"""
    with _lock:
        return dict(_read_disk()["pending"])