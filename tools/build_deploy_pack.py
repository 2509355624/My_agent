# -*- coding: utf-8 -*-
"""把当前项目打成一个「别人能部署」的包。

    python tools/build_deploy_pack.py

产物：dist/大大怪QQ机器人-部署包-YYYYMMDD/
     dist/大大怪QQ机器人-部署包-YYYYMMDD.zip

为什么不让对方直接拷整个项目：
  - skills/moss-qunyou 里有 793MB 的 .safetensors（模型不能在包之间传）
  - web/实测_* 是 200MB 的跑图样张
  - agents/*/session.jsonl、state/、logs/ 是本人聊天记录
  - data/custom_providers.json 里有中转站密钥
  - .env 里有真实 API Key

裁剪规则写在下面的常量里，改完重跑即可（幂等，每次全量重建）。
"""
import io
import json
import os
import shutil
import sys
import time
import zipfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAMP = time.strftime("%Y%m%d")
NAME = "大大怪QQ机器人-部署包-%s" % STAMP
OUT = os.path.join(ROOT, "dist", NAME)

# ── 带哪些东西 ───────────────────────────────────────────
# 生图渠道：只带两个「结构参考」和一个标签库。
# 模型文件一律不带 —— 工作流里按文件名引用模型，对方要用自己的模型。
SKILLS = ["hd_3_clear", "anima-line", "anima-tags"]
# agent：qq = QQ 机器人人设；main = 网页端通用助手
AGENTS = ["qq", "main"]
AGENT_KEEP = {"agent.json", "prompt.md", "image_guide.md", "characters.json"}

# 这些后缀/目录一律不带
SKIP_DIR = {"__pycache__", ".git", "node_modules", "实测_moss8"}
SKIP_EXT = {".pyc", ".pyo", ".log", ".zip", ".safetensors", ".ckpt", ".pt",
            ".pth", ".gguf", ".png", ".jpg", ".jpeg", ".webp", ".mp4"}


def log(msg):
    print(msg)


def should_skip(name):
    low = name.lower()
    if low.endswith(tuple(SKIP_EXT)):
        return True
    if ".bak" in low:          # workflow.json.bak_xxx / prompt.md.bak-2026...
        return True
    return False


def copy_tree(src, dst, keep=None, skip_dir_extra=()):
    """复制目录，按 SKIP_* 规则裁剪；keep 不为 None 时只留这些文件名。"""
    n = 0
    for base, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs
                   if d not in SKIP_DIR and d not in skip_dir_extra]
        rel = os.path.relpath(base, src)
        target = os.path.join(dst, rel) if rel != "." else dst
        os.makedirs(target, exist_ok=True)
        for f in files:
            if keep is not None and f not in keep:
                continue
            if should_skip(f):
                continue
            shutil.copy2(os.path.join(base, f), os.path.join(target, f))
            n += 1
    return n


def prune_agent_json(path, skills_dir):
    """把 agent.json 的 skills 白名单裁成「包里真有的那些」。

    不裁的话，模型会看到一堆点不动的渠道名（silver / krea2-cos…），
    点名之后报「找不到 workflow」，看起来像坏了。
    """
    with io.open(path, encoding="utf-8") as f:
        data = json.load(f)
    exist = [s for s in (data.get("skills") or [])
             if os.path.isdir(os.path.join(skills_dir, s))]
    if data.get("skills") is not None:
        data["skills"] = exist
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return exist


def main():
    if os.path.isdir(OUT):
        shutil.rmtree(OUT)
    os.makedirs(OUT)

    log("输出目录：%s" % OUT)
    log("")

    # ── 1. 代码 ────────────────────────────────────────
    shutil.copy2(os.path.join(ROOT, "agent.py"), os.path.join(OUT, "agent.py"))
    n = copy_tree(os.path.join(ROOT, "app"), os.path.join(OUT, "app"))
    log("[代码] app/            %d 个文件" % n)

    # ── 2. 前端：只要 html，不要实测样张 ────────────────
    web_src = os.path.join(ROOT, "web")
    web_dst = os.path.join(OUT, "web")
    os.makedirs(web_dst, exist_ok=True)
    pages = 0
    for f in sorted(os.listdir(web_src)):
        if f.endswith(".html") and os.path.isfile(os.path.join(web_src, f)):
            shutil.copy2(os.path.join(web_src, f), os.path.join(web_dst, f))
            pages += 1
    log("[前端] web/*.html      %d 个页面" % pages)

    # ── 3. skills ──────────────────────────────────────
    skills_dst = os.path.join(OUT, "skills")
    os.makedirs(skills_dst, exist_ok=True)
    for name in SKILLS:
        src = os.path.join(ROOT, "skills", name)
        if not os.path.isdir(src):
            log("[!] skills/%s 不存在，跳过" % name)
            continue
        # skill 目录里除了说明书和工作流，还可能有 data/（标签库）或 references/
        n = copy_tree(src, os.path.join(skills_dst, name))
        log("[渠道] %-18s %d 个文件" % (name + "/", n))

    # ── 4. agents ──────────────────────────────────────
    agents_dst = os.path.join(OUT, "agents")
    for name in AGENTS:
        src = os.path.join(ROOT, "agents", name)
        if not os.path.isdir(src):
            log("[!] agents/%s 不存在，跳过" % name)
            continue
        dst = os.path.join(agents_dst, name)
        os.makedirs(dst, exist_ok=True)
        # 只带人设与配置。**不带 characters.json**——那是本人攒的角色卡，
        # 属于个人数据；也不带 session.jsonl / memory / settings.json。
        keep = {"prompt.md", "agent.json"}
        if name == "qq":
            keep.add("image_guide.md")
        for f in os.listdir(src):
            if f in keep and os.path.isfile(os.path.join(src, f)):
                shutil.copy2(os.path.join(src, f), os.path.join(dst, f))
        aj = os.path.join(dst, "agent.json")
        if os.path.exists(aj):
            got = prune_agent_json(aj, skills_dst)
            log("[人设] %-18s skills=%s" % (name + "/", got))

    # 人设/生图规则用「部署包版」覆盖：
    # 原项目那份写满了本机渠道（silver / moss-qunyou / krea2 系），
    # 包里没有这些渠道，模型照着挑就是「找不到 workflow」。
    tpl_agents = os.path.join(ROOT, "deploy", "templates", "agents")
    for name in AGENTS:
        src = os.path.join(tpl_agents, name)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(agents_dst, name)
        os.makedirs(dst, exist_ok=True)
        for f in sorted(os.listdir(src)):
            shutil.copy2(os.path.join(src, f), os.path.join(dst, f))
            log("[覆盖] agents/%s/%s" % (name, f))

    # ── 5. 启动脚本 / 配置 / 文档 ───────────────────────
    tpl = os.path.join(ROOT, "deploy", "templates")
    for f in sorted(os.listdir(tpl)):
        src = os.path.join(tpl, f)
        if not os.path.isfile(src):
            continue
        # .env.example 在包里改成 .env（程序只认 .env）；example 也留一份备查
        dst_name = ".env" if f == ".env.example" else f
        shutil.copy2(src, os.path.join(OUT, dst_name))
        if f == ".env.example":
            shutil.copy2(src, os.path.join(OUT, ".env.example"))
    log("[脚本] 启动脚本 + .env  已复制")

    doc_dir = os.path.join(ROOT, "deploy", "docs")
    if os.path.isdir(doc_dir):
        for f in sorted(os.listdir(doc_dir)):
            if f.endswith(".md"):
                shutil.copy2(os.path.join(doc_dir, f), os.path.join(OUT, f))
                log("[文档] %s" % f)

    # ── 6. 校验：不许把密钥/模型带出去 ───────────────────
    log("")
    bad = []
    for base, dirs, files in os.walk(OUT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIR]
        for f in files:
            low = f.lower()
            if low.endswith((".safetensors", ".gguf", ".ckpt", ".pth")):
                bad.append(os.path.join(base, f))
    if bad:
        log("[X] 包里混进了模型文件，停下：")
        for b in bad[:10]:
            log("    " + b)
        return 1

    size = 0
    count = 0
    for base, dirs, files in os.walk(OUT):
        for f in files:
            size += os.path.getsize(os.path.join(base, f))
            count += 1
    log("共 %d 个文件，%.1f MB" % (count, size / 1024.0 / 1024.0))

    # ── 7. 压缩 ────────────────────────────────────────
    zip_path = OUT + ".zip"
    if os.path.exists(zip_path):
        os.remove(zip_path)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(OUT):
            for f in files:
                p = os.path.join(base, f)
                z.write(p, os.path.join(NAME, os.path.relpath(p, OUT)))
    log("已压缩：%s（%.1f MB）"
        % (os.path.basename(zip_path), os.path.getsize(zip_path) / 1024.0 / 1024.0))
    log("")
    log("下一步：把 zip 发给对方，让他解压后先把 第一步-发给你的编程AI.md 整段粘给自己的 AI。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
