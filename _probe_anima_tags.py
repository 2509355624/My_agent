"""探针：真跑一轮 QQ 私聊生图请求，看小小怪会不会自己先调 search_tags。

为什么要真跑：人设里写了「每次生图前都要先查库」、工具白名单里有 search_tags、
_TOOL_HINTS 里也有提示——这三样都齐了也不代表模型真会调。2026-10-06 就翻过
一次：工具在白名单、提示词也写了，人设全文一个字没提，结果几乎不用。

做法：
  - 把 generate_image 的实现临时换成假的（不连 ComfyUI、不占显存、不等 4 分钟），
    这样循环能跑完，能看到「查库 → 出图」的完整序列，而不是中途截断
  - 其余工具（load_skill / memory_search / web_search）允许真跑，因为「模型有没有
    去读 anima-tags 的 SKILL.md」本身就是观察项
  - 只打印工具名和参数，不打印整段 tool_result（标签库一次回 20 行，太吵）

用法：
    D:/AI/my_env/Scripts/python.exe _probe_anima_tags.py
    D:/AI/my_env/Scripts/python.exe _probe_anima_tags.py "自定义的请求"
"""

import io
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from app import tools as tools_pkg
from app.agent import run_agent_stream
from app.agent_prompt import build_system_prompt
from app.tools.registry import TOOLS

# ─── 拦截 generate_image ───────────────────────────────
# 直接改 TOOLS 里那条 dict 的 function。不用 patch 模块属性：execute_tool 是
# 从 TOOLS 取 function 的，改这里最贴近真实调用路径。
_hit = []
for _t in TOOLS:
    if _t["name"] == "generate_image":
        _orig = _t["function"]

        def _fake_generate_image(**kwargs):
            _hit.append(kwargs)
            return ("[探针拦截] generate_image 未真正执行。收到的参数：%s"
                    % {k: (v if len(str(v)) < 300 else str(v)[:300] + "…")
                       for k, v in kwargs.items()})

        _t["function"] = _fake_generate_image

DEFAULT_ASK = ("帮我画一张：银发蓝眼的女生，穿白色连衣裙，在教室窗边坐着，"
               "下午的阳光照进来，裙子有点透")

ask = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ASK

print("=" * 72)
print("请求：" + ask)
print("=" * 72)

seq = []
reply = ""
# ⚠️ 必须自己塞 system 人设：run_agent_stream **不会**内部构建 system prompt，
# 它默认 history[0] 已经是调用方拼好的 system 头（QQ / 网页端都这样）。
# 2026-11-03 之前这里传的是 `[]`，等于在**裸模型**上测——模型看不到人设、
# 看不到工具说明，于是回「我无法直接生成图片」，看着像人设失效，其实是探针
# 测错了对象。
_history = [{"role": "system",
             "content": build_system_prompt(0, "none", "qq")}]
for ev in run_agent_stream(ask, _history, agent_id="qq",
                           session_key="private_546587874"):
    kind = ev.get("type")
    if kind == "tool_call":
        name = ev.get("name")
        args = ev.get("args") or {}
        seq.append(name)
        shown = {k: (str(v) if len(str(v)) < 120 else str(v)[:120] + "…")
                 for k, v in args.items()}
        print("\n[调用 %d] %s  %s" % (len(seq), name, shown))
    elif kind == "tool_result":
        txt = str(ev.get("result") or "")
        first = txt.strip().splitlines()[0][:100] if txt.strip() else "(空)"
        print("         └─ 返回 %d 字符：%s" % (len(txt), first))
    elif kind == "assistant":
        reply = ev.get("content") or ""

print("\n" + "=" * 72)
print("工具调用序列：%s" % (" → ".join(seq) if seq else "（一次都没调）"))
print("search_tags 调用次数：%d" % seq.count("search_tags"))
print("load_skill 调用次数：%d" % seq.count("load_skill"))
print("=" * 72)
print("最终回复：\n" + (reply or "（空）"))
if _hit:
    p = _hit[-1]
    raw_prompt = str(p.get("prompt", ""))
    # 探针拦在 generate_image **之前**，所以这里看到的是模型原样给的 prompt。
    # 真实出图时 generate_image 内部还有一道质量词兜底（_ensure_quality_tags），
    # 这里手动跑一遍，才能看出最终交给 ComfyUI 的是什么。
    try:
        from app.tools.normal.generate_image import _ensure_quality_tags
        final_prompt = _ensure_quality_tags(raw_prompt)
    except Exception:
        final_prompt = raw_prompt
    print("\n出图参数：%s" % p)
    print("\n模型原样开头：%s" % raw_prompt[:80])
    print("兜底之后开头：%s" % final_prompt[:80])
    low = final_prompt.lower()
    print("\n质量词：%s" % ("有" if "masterpiece" in low or "best quality" in low
                          else "**缺**"))
    print("分级标签：%s" % next((t for t in ("nsfw", "explicit", "sensitive", "safe")
                                if t in low), "**缺**"))
