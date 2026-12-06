# -*- coding: utf-8 -*-
"""部署包自检：一条命令把「环境 / 配置 / 渠道 / 服务」全查一遍。

给部署的人和对方 AI 用：跑完照最后那几行 [X] 改，改完再跑，直到全绿。

用法（在包根目录）：
    .venv\\Scripts\\python.exe 自检.py
或直接双击 自检.bat
"""
import io
import json
import os
import sys

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
OK = "[OK]"
BAD = "[X ]"
WARN = "[!!]"

results = []


def add(level, item, detail=""):
    results.append((level, item, detail))
    print("%s %-28s %s" % (level, item, detail))


def read_env():
    """极简 .env 解析：不依赖第三方库，装依赖之前也能跑。"""
    path = os.path.join(ROOT, ".env")
    data = {}
    if not os.path.exists(path):
        return None, data
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip().strip('"').strip("'")
    return path, data


def main():
    print("=" * 58)
    print("  部署自检")
    print("=" * 58)
    print("目录：%s" % ROOT)
    print()

    # ── 1. .env ──────────────────────────────────────────
    path, env = read_env()
    if path is None:
        add(BAD, ".env", "不存在：把 .env.example 复制一份改名成 .env")
    else:
        add(OK, ".env", "已找到")
        key = env.get("DEEPSEEK_API_KEY") or env.get("VOLC_API_KEY") or ""
        if not key or key.startswith("sk-在这") or "你的" in key:
            add(BAD, "模型 API Key", "没填：DEEPSEEK_API_KEY 还是空/占位符")
        else:
            add(OK, "模型 API Key", "已填（长度 %d）" % len(key))
        if (env.get("QQ_ENABLE") or "").lower() == "true":
            add(OK, "QQ_ENABLE", "true")
        else:
            add(WARN, "QQ_ENABLE", "不是 true，QQ 机器人起来会立刻退出")

    # ── 2. Python 依赖 ───────────────────────────────────
    for mod, pipname in (("flask", "flask"), ("requests", "requests"),
                         ("dotenv", "python-dotenv"),
                         ("websockets", "websockets"), ("PIL", "Pillow")):
        try:
            __import__(mod)
            add(OK, "依赖 " + pipname, "")
        except Exception as e:
            add(BAD, "依赖 " + pipname, "导入失败：%s（跑 安装依赖.bat）" % e)

    # ── 3. ComfyUI ───────────────────────────────────────
    # 分两件事查：目录在不在（启动脚本要用）、服务通不通（生图要用）。
    # 只查服务的话，写错 COMFYUI_ROOT 也能「通过」，直到重启才炸。
    cfy_dir = (env.get("COMFYUI_ROOT") or "").strip()
    if not cfy_dir:
        add(WARN, "COMFYUI_ROOT", "没填，启动脚本会去猜常见路径")
    elif not os.path.exists(os.path.join(cfy_dir, "main.py")):
        add(BAD, "COMFYUI_ROOT", "%s 下面没有 main.py，填错了" % cfy_dir)
    else:
        add(OK, "COMFYUI_ROOT", cfy_dir)

    sl_dir = (env.get("SNOWLUMA_DIR") or "").strip()
    if not sl_dir:
        add(WARN, "SNOWLUMA_DIR", "没填，装不了协议端")
    elif not os.path.exists(os.path.join(sl_dir, "index.mjs")):
        add(BAD, "SNOWLUMA_DIR", "%s 下面没有 index.mjs" % sl_dir)
    else:
        add(OK, "SNOWLUMA_DIR", sl_dir)

    url = (env.get("COMFYUI_URL") or "http://127.0.0.1:8188").rstrip("/")
    try:
        import requests
        r = requests.get(url + "/system_stats", timeout=3,
                         proxies={"http": None, "https": None})
        if r.status_code == 200:
            add(OK, "ComfyUI", url + " 可访问")
        else:
            add(WARN, "ComfyUI", "%s 返回 HTTP %s" % (url, r.status_code))
    except Exception as e:
        add(BAD, "ComfyUI", "%s 连不上（%s）——先双击 启动ComfyUI.bat"
            % (url, type(e).__name__))

    # ── 4. 生图渠道 ──────────────────────────────────────
    skills_dir = os.path.join(ROOT, "skills")
    if not os.path.isdir(skills_dir):
        add(BAD, "skills/", "目录不存在")
    else:
        found = []
        for name in sorted(os.listdir(skills_dir)):
            d = os.path.join(skills_dir, name)
            if name.startswith("_") or not os.path.isdir(d):
                continue
            wf = os.path.join(d, "workflow.json")
            md = os.path.join(d, "skill.md")
            if not os.path.exists(wf):
                continue
            kind = ""
            if os.path.exists(md):
                try:
                    with open(md, encoding="utf-8", errors="replace") as f:
                        head = f.read(400)
                    if "kind:" in head:
                        for ln in head.splitlines():
                            if ln.strip().startswith("kind:"):
                                kind = ln.split(":", 1)[1].strip()
                                break
                except Exception:
                    pass
            found.append((name, kind, os.path.exists(md)))
        if not found:
            add(BAD, "生图渠道", "skills/ 下一个带 workflow.json 的目录都没有")
        for name, kind, has_md in found:
            if kind != "生图":
                add(WARN, "渠道 " + name,
                    "skill.md 里没有 kind: 生图，QQ 侧点不到它")
            elif not has_md:
                add(WARN, "渠道 " + name, "缺 skill.md，模型不知道它是什么画风")
            else:
                add(OK, "渠道 " + name, kind)

        # 默认渠道：填错不会报错，但用户每次「随便画」都会失败
        default = (env.get("IMAGE_DEFAULT_SKILL") or "").strip()
        if not default:
            add(WARN, "默认渠道", "没配 IMAGE_DEFAULT_SKILL，程序会退回内置的 "
                                   "silver（本包没有这个渠道）")
        elif not os.path.isdir(os.path.join(skills_dir, default)):
            add(BAD, "默认渠道", "IMAGE_DEFAULT_SKILL=%s，但 skills/ 下没有这个目录"
                % default)
        else:
            add(OK, "默认渠道", default)

    # ── 5. agents ────────────────────────────────────────
    agents_dir = os.path.join(ROOT, "agents")
    if not os.path.isdir(agents_dir):
        add(BAD, "agents/", "目录不存在")
    else:
        for name in sorted(os.listdir(agents_dir)):
            p = os.path.join(agents_dir, name)
            if not os.path.isdir(p) or name.startswith("_"):
                continue
            aj = os.path.join(p, "agent.json")
            if not os.path.exists(aj):
                continue
            try:
                with open(aj, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                add(BAD, "agent " + name, "agent.json 不是合法 JSON：%s" % e)
                continue
            sk = data.get("skills")
            if sk is None:
                # 没写这个键 = 不限制，全部 skill 都可见（网页端通用助手就是这样）
                add(OK, "agent " + name, "未限制 skills（全部可见）")
                continue
            missing = [s for s in sk
                       if not os.path.isdir(os.path.join(skills_dir, s))]
            if missing:
                add(WARN, "agent " + name,
                    "%d 个 skill 在 skills/ 里不存在：%s"
                    % (len(missing), ", ".join(missing[:5])))
            elif not sk:
                add(WARN, "agent " + name,
                    "skills 是空数组 —— 这个 agent 一个渠道都看不见")
            else:
                add(OK, "agent " + name, "%d 个 skill" % len(sk))

    # ── 6. 端口 ──────────────────────────────────────────
    import socket

    def listening(port):
        s = socket.socket()
        s.settimeout(0.6)
        try:
            return s.connect_ex(("127.0.0.1", port)) == 0
        finally:
            s.close()

    port = int(env.get("AGENT_PORT") or 5174)
    add(OK if listening(port) else WARN, "网页端 :%d" % port,
        "在跑" if listening(port) else "没起（双击 启动网页端.bat）")
    proto = int(env.get("QQ_WEBUI_PORT") or 5099)
    add(OK if listening(proto) else WARN, "协议端 :%d" % proto,
        "在跑" if listening(proto) else "没起（双击 启动SnowLuma.bat）")

    # ── 汇总 ─────────────────────────────────────────────
    bad = [r for r in results if r[0] == BAD]
    warn = [r for r in results if r[0] == WARN]
    print()
    print("=" * 58)
    if not bad:
        print("  通过。%d 项提醒（不影响启动）。" % len(warn))
    else:
        print("  还有 %d 项要修，" % len(bad))
        for _, item, detail in bad:
            print("    - %s：%s" % (item, detail))
    print("=" * 58)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
