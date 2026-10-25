"""mutation check：故意破坏实现，确认 test_image_tags_gate 真的抓得住。

每条 mutation 做三件事：改源码 → 跑测试 → 还原。测试**全绿**就是「存活」，
说明这条规矩其实没被钉住（用例形同虚设）。目标：存活 0 条。

跑法：D:/AI/my_env/Scripts/python.exe _mutcheck_tags_gate.py
"""

import io
import subprocess
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PY = r"D:/AI/my_env/Scripts/python.exe"

AGENT = "app/agent.py"
REGISTRY = "app/tools/registry.py"
TAGS = "app/tools/normal/search_tags.py"
PERSONA = "agents/qq/prompt.md"

MUTATIONS = [
    ("M1 门禁整条删掉", AGENT,
     '                elif (name == "generate_image" and tags_gate_on\n'
     '                      and not _tags_gate_used\n'
     '                      and "search_tags" not in _turn_tools_ok\n'
     '                      and not args.get("source_image")):',
     "                elif False:"),

    ("M2 只挡一次 → 每次都挡", AGENT,
     '                      and not _tags_gate_used\n',
     ""),

    ("M3 改图豁免删掉", AGENT,
     '                      and not args.get("source_image")):',
     "                      and True):"),

    ("M4 DSML 不归一", AGENT,
     "    text = _normalize_dsml(text)\n    found = []",
     "    found = []"),

    ("M5 参数过滤不接线", REGISTRY,
     'return tool["function"](**_drop_undeclared(tool, args))',
     'return tool["function"](**args)'),

    ("M6 标签分隔符不归一", TAGS,
     'return " ".join(s.replace("_", " ").replace("-", " ").lower().split())',
     "return s.lower()"),

    ("M7 人设改回 NAI 助手", PERSONA,
     "本机渠道是 anima / SDXL，**不是 NovelAI，也没有 nai 这个工具**。",
     "anime / NAI 生图助手。"),
]


def run_tests():
    r = subprocess.run([PY, "_run_tests.py", "tests.test_image_tags_gate"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def main():
    print("基线（未改动）……", end=" ", flush=True)
    ok, out = run_tests()
    if not ok:
        print("失败，先修好基线")
        print(out[-2000:])
        return 1
    print("绿\n")

    survived = []
    for label, path, old, new in MUTATIONS:
        with open(path, encoding="utf-8") as f:
            src = f.read()
        if old not in src:
            print("%-24s 跳过：找不到要替换的片段" % label)
            survived.append(label + "（未生效）")
            continue
        with open(path, "w", encoding="utf-8") as f:
            f.write(src.replace(old, new))
        try:
            ok, out = run_tests()
        finally:
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
        if ok:
            print("%-24s 存活 ← 测试没抓到" % label)
            survived.append(label)
        else:
            print("%-24s 已杀" % label)

    print("\n%d/%d 已杀，存活 %d" % (len(MUTATIONS) - len(survived),
                                   len(MUTATIONS), len(survived)))
    if survived:
        print("存活清单：")
        for s in survived:
            print("  - " + s)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
