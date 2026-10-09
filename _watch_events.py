# -*- coding: utf-8 -*-
"""临时观察器：把协议端推来的**原始事件**原样打出来。

用途：判断 NapCat 上报的私聊事件里到底有没有 `group_id` / `sub_type`
——这决定了「群临时会话」的兜底能不能自动认出对方是从哪个群来的。

只读：只连 WS、只打印，不发任何消息、不改任何状态。
机器人在跑也不冲突（NapCat 的 WS 服务端会把事件广播给所有客户端）。

用法：
    python _watch_events.py 90        # 观察 90 秒
"""
import asyncio
import json
import sys

import websockets

from app.config import QQ_TOKEN

URL = "ws://127.0.0.1:3001"


async def main(seconds):
    n = 0
    print("连 %s，观察 %s 秒……" % (URL, seconds))
    # 协议端开了 token 校验，不带就 401（QQ_TOKEN 在 .env 里）
    headers = {"Authorization": "Bearer " + QQ_TOKEN} if QQ_TOKEN else {}
    async with websockets.connect(URL, additional_headers=headers) as ws:
        async def pump():
            nonlocal n
            async for raw in ws:
                n += 1
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("post_type") != "message":
                    continue
                mtype = ev.get("message_type")
                # 私聊事件全部打；群聊只打一行摘要（免得刷屏）
                if mtype == "private":
                    print("\n" + "=" * 70)
                    print("【私聊原始事件】")
                    print(json.dumps(ev, ensure_ascii=False, indent=2))
                    print("=" * 70)
                else:
                    print("[群] %s sub_type=%s group=%s user=%s"
                          % (mtype, ev.get("sub_type"),
                             ev.get("group_id"), ev.get("user_id")))
        try:
            await asyncio.wait_for(pump(), timeout=float(seconds))
        except asyncio.TimeoutError:
            pass
    print("\n观察结束，共收到 %d 个事件。" % n)


if __name__ == "__main__":
    secs = sys.argv[1] if len(sys.argv) > 1 else "60"
    asyncio.run(main(secs))
