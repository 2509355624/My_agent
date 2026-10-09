# -*- coding: utf-8 -*-
"""一次性排查：胡桃桃到底能不能走「群临时会话」，卡在哪个群。

只读为主：除了最后一步会真的往「已知能用的群」发一条测试消息，其它全是查询。
用法：python _probe_temp.py [目标QQ]
"""
import json
import sys

import app.qq_api as qq_api

TARGET = sys.argv[1] if len(sys.argv) > 1 else "3985441738"


def show(title, obj):
    print("=" * 60)
    print(title)
    print("-" * 60)
    if isinstance(obj, (dict, list)):
        print(json.dumps(obj, ensure_ascii=False, indent=2)[:4000])
    else:
        print(obj)


def main():
    # 1. 好友关系
    try:
        friends = qq_api.get_friend_list()
    except Exception as exc:  # noqa: BLE001
        friends = []
        print("拿好友列表失败：%s" % exc)
    ids = {str(f.get("user_id")) for f in friends if isinstance(f, dict)}
    print("好友总数：%d" % len(ids))
    print("目标 %s 是好友吗：%s" % (TARGET, TARGET in ids))

    # 2. 群列表
    groups = qq_api.get_group_list()
    print("\n机器人在 %d 个群：" % len(groups))
    for g in groups:
        print("  %-12s %s" % (g.get("group_id"), g.get("group_name")))

    # 3. 逐个群试着发（没有临时会话的群会回 no such temp session，消息不会真发出去）
    print("\n" + "=" * 60)
    print("逐群探测群临时会话（失败=该群没会话，消息不会送达）")
    print("-" * 60)
    ok = []
    for g in groups:
        gid = g.get("group_id")
        try:
            qq_api._call("send_private_msg",
                         {"user_id": int(TARGET), "group_id": int(gid),
                          "message": "[探测] 忽略这条"},
                         timeout=15)
        except Exception as exc:  # noqa: BLE001
            print("  %-12s ✗ %s" % (gid, str(exc)[:90]))
            continue
        ok.append(str(gid))
        print("  %-12s ✓ 可以（%s）" % (gid, g.get("group_name")))

    print("\n能走临时会话的群：%s" % (ok or "无"))

    # 4. 群本身的信息（看看有没有「禁言/全员禁言」之类的旁证）
    for gid in ok:
        try:
            info = qq_api._call("get_group_info", {"group_id": int(gid)}, timeout=15)
        except Exception as exc:  # noqa: BLE001
            print("\nget_group_info(%s) 失败：%s" % (gid, exc))
            continue
        show("get_group_info(%s)" % gid, info)


if __name__ == "__main__":
    main()
