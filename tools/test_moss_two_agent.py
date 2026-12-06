# -*- coding: utf-8 -*-
r"""双 Agent 链路实测：编剧 AI → MOSS 编译 AI → 3 页 Layout JSON。

用法：
    D:\AI\confyui_env\Scripts\python.exe D:\AI\agent_my_test\tools\test_moss_two_agent.py

产物落在 tools/moss_two_agent_out/：
    script.md      编剧产出的分幕剧本 + 英文台账
    page1-3.json   每页 Layout JSON（可直接喂 MOSS 出图）
    check.txt      代码闸门校验结果
    usage.json     每步 token 用量

设计要点（和主对话里定下的口径一致）：
1. 编剧只写到「幕级」，不许写格子数——格级演绎归 MOSS 侧。
2. 台账（cast / outfit / state）全英文，因为要拼进 Layout JSON 的 caption。
3. 每幕 MOSS 是一次**无状态调用**：固定前缀=skill 全文+契约（可被服务端缓存），
   变的是 user 里的「该幕剧本 + 前情摘要 + 上一幕状态」。
4. 一致性靠代码闸门校验，不靠 LLM 读六万字 JSON 自查。
"""
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

ROOT = r"D:\AI\agent_my_test"
SKILL_PATH = os.path.join(ROOT, "skills", "moss-comic-script", "SKILL.md")
ENV_PATH = r"D:\AI\my_agent_restructure\.env"
OUT_DIR = os.path.join(ROOT, "tools", "moss_two_agent_out")

PAGES = 3


# ────────────────────────── 基础 ──────────────────────────
def load_env(path):
    """读 .env（只取需要的几个键，不打印任何 key）。"""
    d = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


def skill_body(path):
    """去掉 frontmatter，返回 SKILL.md 正文。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4:]
    return text.strip()


class LLM:
    """最小 DeepSeek 客户端：直连官方，不走系统代理。"""

    def __init__(self, base, key, model):
        self.url = base.rstrip("/") + "/chat/completions"
        self.key = key
        self.model = model
        self.usage = []

    def __call__(self, system, user, max_tokens=8000, temperature=0.7,
                 timeout=300, tag=""):
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "stream": False,
            # DeepSeek V4 系默认开思维链，会把 thinking token 也计入 max_tokens，
            # 结果 content 为空、finish_reason=length。这里显式关掉。
            "thinking": {"type": "disabled"},
        }
        t0 = time.time()
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.key,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:400]
            raise RuntimeError("HTTP %s: %s" % (e.code, detail))
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        content = msg.get("content") or ""
        fin = (data.get("choices") or [{}])[0].get("finish_reason")
        reasoning = msg.get("reasoning_content") or ""
        u = data.get("usage") or {}
        rec = {
            "tag": tag, "seconds": round(time.time() - t0, 1),
            "prompt": u.get("prompt_tokens"), "completion": u.get("completion_tokens"),
            "cache_hit": u.get("prompt_cache_hit_tokens"),
            "finish": fin, "chars": len(content), "reasoning_chars": len(reasoning),
        }
        self.usage.append(rec)
        print("  [llm] %-12s %5.1fs  prompt=%s out=%s cache_hit=%s finish=%s 正文%d字 思考%d字"
              % (tag, rec["seconds"], rec["prompt"], rec["completion"],
                 rec["cache_hit"], fin, rec["chars"], rec["reasoning_chars"]))
        if fin == "length":
            print("  ⚠ 被 max_tokens 截断，需调大")
        return content


def pick_json(text):
    """从模型回复里抠出 JSON 对象（容忍 markdown 围栏与前后废话）。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"```\s*$", "", t).strip()
    a, b = t.find("{"), t.rfind("}")
    if a == -1 or b == -1 or b <= a:
        raise ValueError("回复里没有 JSON 对象：" + t[:200])
    return json.loads(t[a:b + 1])


# ────────────────────── 剧本 AI 提示词 ──────────────────────
SCRIPT_SYSTEM = """你是连载条漫的编剧。用户只给一句话梗概，你要把它扩成可直接分镜的
分幕剧本。你不负责分格——格级演绎归下游编译。

=== 硬规矩（违反任一条即不合格，请自己重写 ===

1. 每一幕必须有**一个具体的想要**和一个**具体的阻碍**。
   「想要」要具体到此刻这个动作，不能写成「她想被喜欢」这种抽象。
   「阻碍」要具体到物件 / 时机 / 对方的态度，不能写成「她害羞」。

2. 每一幕必须有**信息差**：至少一方不知道另一方知道的事。写清是谁不知道什么。

3. 每一幕的**退场状态必须不同于入场状态**：位置 / 道具归属 / 两人距离或温度，
   三者至少变一个，并写出来。

4. 台词必须**改变局面**：透露新信息 / 施加压力 / 暴露态度 / 改变关系。
   纯确认句（「嗯」「好的」「知道了」）不许单独成句。台词 ≤11 字。
   疑问句用「？」，陈述句用「。」。说过的话不许在下一幕重演。

5. **不许写「第几个格子」**。只写这一幕发生什么、谁说什么、情绪从哪到哪。

6. 人物外形只写不随场景变的属性（性别年龄、发型长度与明度、脸型、常穿衣物、固定配饰）。
   **本漫画黑白印刷，颜色一律不可见**：外形串里禁止色相词
   （red / blue / brown / pink / green / yellow / orange / purple / navy / khaki / beige），
   改用明度与材质表达：dark / light / mid-grey / washed-out / patched / denim / linen。
   只有 black 与 white 可用，它们描述的是明度而非色相。

7. **整章只有一个地点**。第 1 幕定下来，第 2、3 幕不许换地点、不许换时段——
   只允许机位变化（同一空间里换角度、换景别）。换地点是最致命的画风漂移源：
   背景物件一换，明暗结构和网点密度跟着全变，三页出来就像三部不同的漫画。

8. **「角色台账」「入场状态」「退场状态」「本幕服装」这四栏一律用英文，
   一个汉字都不许出现。** 这几串会被原样拼进出图 prompt，中文在那里完全失效。

9. 只输出要求的幕数，不许额外加幕、不许写「本幕不在骨架内」这类占位行。

10. **每一幕必须指定一套版式**，只能从下面六套里选一套，不许自创：

    L0  五格｜顶上一条细横带 + 右侧一个通高主格 + 左栏三个小格
        日常对话的默认。这一幕有环境要交代、又要有主次，用这套。
    L1  五格｜L0 的镜像（主格在左、小格在右）
        想让视线从右往左走，或主角站在画面右侧时用。
    L2  四格｜上方一个宽主格 + 下方并排三个小格
        大全景开场、环境比人物重要时用。没有单独的建场条。
    L3  六格｜2×3 等权六格，没有主次
        这一幕是连续的小动作或物件交接（拿、放、递、拧），没有单一重心时用。
    L4  三格｜三条横带，上中下并列
        三个视角或三个情绪状态并列，不做时间推进时用。
    L5  三格｜左侧通高 + 右侧上下二切
        双人对峙、节奏要紧、要压得很近时用。格子最少，画面最大。

    规矩：相邻两幕不许用同一套。第一幕要建场，优先 L0 或 L2。

=== 输出格式（严格照抄结构，不要额外解释、不要前后废话 ===

# 标题
## 梗概
（一句中文，≤20 字）

## 角色台账
（这一节必须全英文，出现任何汉字即不合格）
- girl: <英文外形串 25~45 词，只写不变属性>
- boy: <英文外形串 25~45 词，只写不变属性>

## 场景
（整章共用这一句，三幕逐字相同，不许每幕重写。英文 15~30 词。
 只写三样：地点 + 2~3 个从头到尾不挪动的固定物件 + 光源从哪个方向来、软硬。
 禁止写时间 dawn/dusk/sunset/evening/night，禁止色温 warm/cool/golden/amber，
 禁止氛围 soft/glow/hazy/dreamy/cinematic，禁止镜头词。
 因为这一句会被原样贴进三页的出图 prompt——它每页不一样，三页画风就不一样。）

## 幕 1
版式：<L0 / L1 / L2 / L3 / L4 / L5，六选一，写名字即可>
欲望：<中文一句>
阻碍：<中文一句>
信息差：<中文一句，写清谁不知道什么>
入场状态：<英文短语，描述位置/道具/距离>
退场状态：<英文短语，必须与入场不同>
本幕服装：<英文短语，这幕两人的着装状态/变化，同样禁色相词>
台词：
  女「<≤11 字>」
  男「<≤11 字>」
画面要点：<中文两句，说清这幕的视觉重心与情绪落点>

## 幕 2
（同上结构）

## 幕 3
（同上结构）

=== 参考：合格 vs 不合格 ===

不合格（流水账）：
欲望：她想休息。阻碍：无。信息差：无。
台词：「写完啦？」「嗯！」
问题：没有阻碍、没有信息差、台词不改变局面。

合格：
欲望：她想在他走之前让他留下。阻碍：她已经说了「我有喜欢的人」。信息差：他不知道她说的就是他。
台词：女「那个人……你猜不到吗」→ 这一句把局面从「他在听八卦」变成「他在被逼问」。
"""


def build_script_user(brief, pages):
    return """需求（人给的，只有这些）：

%s

补充框架（人给的最简骨架，可以细化措辞，但不能违背事件顺序）：

%s

一共 %d 幕 = %d 页，请按上面的格式输出。""" % (brief, FRAME, pages, pages)


FRAME = """- 第 1 幕：她说起自己有喜欢的人了，男生愣住
- 第 2 幕：男生用玩笑的口吻试探是谁
- 第 3 幕：她说那个人其实是他"""


# ────────────────────── MOSS 编译契约 ──────────────────────
LAYOUT_TABLE = """L0 · 右通高主格 + 左栏三小 + 顶部条（5 格，日常默认）
  顶条(建场空镜)  [-768, -494, -692, 494]
  右通高主格      [-692, -262, 754, 494]
  左上小格        [-378, -494, 117, -272]
  左中小格        [130, -494, 540, -272]
  左下小格        [553, -494, 754, -272]

L1 · 左通高主格 + 右栏三小 + 顶部条（L0 镜像，5 格）
  顶条            [-768, -494, -692, 494]
  左通高主格      [-692, -494, 754, 262]
  右上小格        [-378, 272, 117, 494]
  右中小格        [130, 272, 540, 494]
  右下小格        [553, 272, 754, 494]

L2 · 上主格 + 下排三小（4 格，大全景开场）
  上主格          [-750, -494, 61, 494]
  左下小格        [74, -494, 750, -165]
  中下小格        [74, -165, 750, 165]
  右下小格        [74, 165, 750, 494]

L3 · 等权 2×3 六格（六步连续动作，无主次）
  上左 [-750, -494, -260, -7]   上右 [-750, 7, -260, 494]
  中左 [-246, -494, 244, -7]    中右 [-246, 7, 244, 494]
  下左 [258, -494, 748, -7]     下右 [258, 7, 748, 494]

L4 · 三条横带（3 格，三视角并列，不做推进）
  上带 [-750, -494, -250, 494]
  中带 [-236, -494, 236, 494]
  下带 [250, -494, 750, 494]

L5 · 左通高 + 右上下二切（3 格，双人主次/对峙）
  左通高 [-750, -494, 750, -7]
  右上   [-750, 7, 61, 494]
  右下   [74, 7, 750, 494]
"""

MOSS_CONTRACT = """

═══════════════════════════════════════════════
【本次任务契约 · 优先级高于上文任何示例】
═══════════════════════════════════════════════

你现在只做一件事：把「某一幕的剧本」编译成**一页** Layout JSON。

一、输出
- 只输出一个 JSON 对象，无 markdown 围栏、无解释文字。
- 字段固定：summary{meta, canvas, caption} / items[] / bbox_coord_space / bbox_format。

二、版式（必须从下表选一个，bbox 原样照抄，一个字符都不许改）
__LAYOUTS__

选法：要一个主画面 + 三拍反应 → L0/L1；大全景开场再切细节 → L2；
六步同权连拍 → L3；三视角并列 → L4；双人主次对峙 → L5。
相邻页不许用同一骨架（会读腻）。

三、summary.caption 的固定顺序（不许换序）
1. 分格句：说清一页几块、谁大谁小、白沟与墨框。**这一句丢了模型会画成无边框大图。**
2. 画风锁：`Manga page, monochrome, greyscale screentones, dense vertical wall screentone, inked lineart, bold black ink outlines, pen crosshatching.`
3. 主格人物的**完整外形串**（从台账逐字抄，不许改写、不许缩写）。
4. 场景串：地点 / 时间 / 光源 / 两三个具体物件。
5. 尾句：`Flat screentone shading, clear Chinese comic text in sharp speech bubbles.`
   （本页无任何文字时，尾句换成 `no text and no speech bubbles anywhere on the page.`）

四、items
- 每个角色 / 空镜 / 文字各自一条，bbox 钉死。
- label：character（有人物）/ object（空镜道具）/ text（台词旁白拟声）。
- 人物的 caption 结尾必须再重复一次画风锁短句：
  `monochrome greyscale screentone, bold black ink outline, flat shading, no color cast.`
- 文字 item 的 caption 只描述容器（形状+描边+竖排列数+尾巴指向），台词内容只进 text 字段。
  气泡写 `short pointer tail pointing toward <某人> face`；旁白写 `(no bubble tail)`；
  拟声写 `no bubble`。
- 空镜格在 caption 尾部声明 `No speech bubble and no text in this panel.`
  **有字的格子绝不许出现这句**。

五、文字框 bbox 公式（格子 [y0,x0,y1,x1]，h=y1-y0，w=x1-x0）
- 气泡（第 1 条，贴右下）：[y1-0.27h, x1-0.49w, y1-0.06h, x1-0.07w]
- 气泡（第 2 条，叠在上方）：[y1-0.56h, x1-0.49w, y1-0.35h, x1-0.07w]
- 旁白（贴左上）：[y0+0.05h, x0+0.07w, y0+0.28h, x0+0.56w]
- 拟声（居中）：[y0+0.34h, x0+0.24w, y0+0.66h, x1-0.24w]
**文字框离格边至少留 2%，绝不贴画面边缘（贴边会生前缀乱码）。**

六、同格多文字的上下顺序
按叙事先后**从上往下**：先发生的放上，后发生的放下。
同一格既有旁白又有气泡时，按「起念 → 落定」排，不要机械套「旁白在左上」。

七、硬禁项
- 不写采样参数、不写负向池、不写画师名。
- **人物镜头最紧只到「中近景」**：`medium close-up with head and shoulders in frame`。
  不许写 `face filling the panel` / `extreme close-up of the face` / `tight close-up`
  —— 脸占满画面时模型会把下巴拉成尖三角，同一个角色翻一页就换了一张脸
  （2026-11-21 用户实拍：第 2 页男生当主体时脸变尖）。
- 正文不出现色相词（red/blue/brown/pink/green/yellow/orange/purple），只写明暗与材质。
- 衣物动作写成**已完成的静态结果**（`her hand resting on the notebook`），
  不写拉扯过程动词。
- 台词每条 ≤11 字；全页拟声最多 1 个；一格最多两条气泡。
- 一页只有一个地点。
- 双人同框时，第二个人的句首必须显式互斥（`In sharp contrast, the boy has NO long hair, NO glasses, ...`），
  切断第一个人的特征往下传。

八、坐标与顶层字段
- bbox_coord_space 固定 "abs_centralized"，bbox_format 固定 "yxyx"。
- `canvas` 固定写字符串 `"multi_panel"`（官方 schema 只认 single / multi_panel / collage；
  写别的等于把「这是一张分格页」这个最强信号弄丢，模型会自己猜整图还是分格）。
- 画布 1024×1536：x ∈ [-512,512]，y ∈ [-768,768]，点均为整数。
- summary.caption **必须全英文**，一个汉字都不许有（中文 Mix 进去整页 prompt 会废）。

八·补：分格 bbox 必须整组照抄，不许自拼
- 一页只能用**同一套**骨架的全部格子，不许从 L0 拿两格、再从 L1 拿三格拼在一起。
- 格子之间绝不允许重叠，也不允许少一格或多一格。
- 场景只需要 3 格时就用 L4 或 L5，不要用 L0 硬凑。

九、text 字段（漏了这一页就是无字页，最致命的错）
- 每个 label=text 的 item **必须**带 `text` 字段，内容是该句台词原文，
  一字不改、不加标点、不许留空、不许把台词塞进 caption 代替。
- caption 只描述气泡容器，永远不承载台词内容。
- 台词归属：女生说的话 → 女生所在的那格；男生说的话 → 男生所在的那格。
  user 里给了几句台词，就必须产出几条带 text 的 item，数量对得上。

十、外形串的粘贴方式
- 人物 caption 结构 = 镜头与动作描述 + 该角色**整段外形串（原样连续粘贴）** + 画风锁短句。
- 外形串必须连续整段出现，不许拆开、不许调序、不许省略任何子句、不许改写用词。
- 同页同一角色出现多次，每次都要重新完整粘贴一遍，不做「同上省略」。

十一、否定句的适用范围
- 判据只看「这一格里有没有 text item」，跟格里有没有人无关。
- 格里没有 text item → 该格 caption 末尾必须写
  `No speech bubble and no text in this panel.`
- 格里有 text item → 必须删除这句，两者绝不同时出现。

十二、气泡不许自己估位置
- 一律用第五节的公式算，不许目测。
- 气泡上边不低于所在格高度的 30% 处（也就是贴下半部）；
  气泡宽度约为格宽的 42%，绝不许占满整格宽。

十三、服装只许写「变动」，不许新增
- 衣物以角色台账为唯一基准，台账里写了什么就只能画什么。
- 每格只允许写**已经发生的变化**（`cardigan buttoned`、`sleeves rolled up`、
  `jacket already open`、`cardigan slipped off one shoulder`），
  不写拉扯过程，也不重新描述整身衣服。
- 台账里没有的衣物一律不许出现。下半身（裤／裙）在任何镜头、任何格子都不许改。
- 同一个人在同页出现多次，衣服必须完全相同，只有上述「变动」可以不同。
"""

MOSS_CONTRACT = MOSS_CONTRACT.replace("__LAYOUTS__", LAYOUT_TABLE)

SKELETONS = {
    "L0": [[-768, -494, -692, 494], [-692, -262, 754, 494],
           [-378, -494, 117, -272], [130, -494, 540, -272],
           [553, -494, 754, -272]],
    "L1": [[-768, -494, -692, 494], [-692, -494, 754, 262],
           [-378, 272, 117, 494], [130, 272, 540, 494], [553, 272, 754, 494]],
    "L2": [[-750, -494, 61, 494], [74, -494, 750, -165],
           [74, -165, 750, 165], [74, 165, 750, 494]],
    "L3": [[-750, -494, -260, -7], [-750, 7, -260, 494],
           [-246, -494, 244, -7], [-246, 7, 244, 494],
           [258, -494, 748, -7], [258, 7, 748, 494]],
    "L4": [[-750, -494, -250, 494], [-236, -494, 236, 494], [250, -494, 750, 494]],
    "L5": [[-750, -494, 750, -7], [-750, 7, 61, 494], [74, 7, 750, 494]],
}

# ── 画风与分格句：由代码写死，不让模型每页自己措辞 ──
# 三页画风漂移的根因就是这段每页文字不同，等于每页重新抽一次画风。
STYLE_LOCK = (
    "manga page, monochrome, greyscale, screentones, inked lineart, "
    "bold black ink outlines, pen crosshatching, Japanese manga illustration, "
    "dense vertical wall screentone on every surface, flat two-tone shading, "
    "hard-edged shadow blocks, deep crushed blacks, uniform screentone texture, "
    "no soft gradient, no color, no color cast."
)

STYLE_ITEM = (
    "monochrome, greyscale, screentones, inked lineart, bold black ink outlines, "
    "flat two-tone shading, hard shadow edges, no color."
)

# 年龄与体型双向锁（官方 SKILL.md §4）：不写这两句，模型会把 17 岁自由长成成年人或幼童
BODY_LOCK = {
    "girl": "slender teenage frame, narrow shoulders, visible collarbone, bare-faced, zero makeup",
    "boy": "tall slender teenage frame, narrow shoulders, long straight limbs, bare-faced",
}
# 下半身从第一页到最后一页不许改：裤子/裙子来回变是最扎眼的崩坏
FIXED_LOWER = {
    "girl": "dark straight trousers",
    "boy": "dark straight trousers",
}


def stamp_cast_body(cast):
    """把体型锁与固定下半身写进台账，并清掉会穿透黑白的金属/颜色词。"""
    for k, v in list(cast.items()):
        v = re.sub(r"\bsilver\b", "metal", v, flags=re.I)
        lock = BODY_LOCK.get(k, "")
        if lock and lock not in v:
            m = re.search(r"(\d+-year-old\s+%s\s*)," % k, v)
            if m:
                v = v[:m.end()] + " " + lock + "," + v[m.end():]
            else:
                v = lock + ", " + v
        fix = FIXED_LOWER.get(k, "")
        if fix and "trousers" not in v and "skirt" not in v:
            v = v.rstrip(".") + ", " + fix
        cast[k] = v
    return cast

LAYOUT_SENTENCE = {
    "L0": ("Manga page divided into five panels: a thin establishing strip across the top, "
           "one tall full-height main panel on the right, and three stacked small panels "
           "down the left column, separated by clean white gutters and bold ink borders."),
    "L1": ("Manga page divided into five panels: a thin establishing strip across the top, "
           "one tall full-height main panel on the left, and three stacked small panels "
           "down the right column, separated by clean white gutters and bold ink borders."),
    "L2": ("Manga page divided into four panels: one wide main panel across the top and "
           "three equal small panels in a row across the bottom, separated by clean white "
           "gutters and bold ink borders."),
    "L3": ("Manga page divided into six equal panels in two columns and three rows, "
           "separated by clean white gutters and bold ink borders."),
    "L4": ("Manga page divided into three full-width horizontal bands stacked top to "
           "bottom, separated by clean white gutters and bold ink borders."),
    "L5": ("Manga page divided into three panels: one tall full-height panel on the left "
           "and two stacked panels on the right, separated by clean white gutters and "
           "bold ink borders."),
}

TAIL_WITH_TEXT = "Flat screentone shading, clear Chinese text in sharp speech bubbles."
TAIL_NO_TEXT = "no text and no speech bubbles anywhere on the page."


def detect_layout(js):
    """从产出的分格 bbox 反推它实际用了哪套骨架（用于校验版式和避免相邻页撞版式）。
    要求格数与骨架完全一致——少一格会在页面上留一块空白，出图会跑偏。"""
    bs = [tuple(i["bbox"]) for i in js.get("items") or []
          if i.get("label") in ("character", "object")]
    if not bs:
        return None
    for name, sk in SKELETONS.items():
        if len(bs) != len(sk):
            continue
        skt = sorted(tuple(s) for s in sk)
        if all(all(abs(a - b) <= 5 for a, b in zip(x, y))
               for x, y in zip(sorted(bs), skt)):
            return name
    return None


def build_moss_user(script, page_n, prev_state, prev_layout, must_layout):
    lineup = []
    for m in script["acts"]:
        lineup.append("%d. %s" % (m["n"], m["oneshot"]))
    act = script["acts"][page_n - 1]

    lines = act.get("lines") or []
    who1 = lines[0]["who"] if lines else next(iter(script["cast"]), "girl")
    who_other = next((ln["who"] for ln in lines if ln["who"] != who1), None)
    if lines:
        # 台词落格**由代码定死**（按骨架槽位算），模型只负责把话说对。
        slots = line_slots(lines, must_layout)
        rows = []
        for i, ln in enumerate(lines):
            rows.append("  第 %d 句 ｜ 说话人 %s ｜ 只放进第 %d 格 ｜ text 字段填「%s」"
                        % (i + 1, ln["who"], slots[i], ln["text"]))
        line_block = "\n".join(rows)
        line_block += "\n  共 %d 句，本页必须有 %d 个带 text 的 text item。" % (
            len(lines), len(lines))
    else:
        line_block = "  本幕无台词，整页所有格都要写否定句。"
    slot_plan = slot_plan_text(must_layout, who1, who_other)

    prev = "（本页是第一页，无前情）"
    if page_n > 1:
        prev = "（上一幕退场状态）" + (prev_state or "unknown")

    return """第 %d 幕 / 共 %d 幕

本页指定版式：**%s**。必须严格使用 %s 的全部格子，bbox 逐字照抄，
不许增减格子、不许换别的骨架、不许从别的骨架借格子。

本页五格语义（写死，不许调换、不许改谁在哪格）：
%s
前情（按顺序，每幕一句）：
%s

本幕剧本：
欲望：%s
阻碍：%s
信息差：%s
入场状态：%s
退场状态：%s
本幕服装：%s
画面要点：%s

台词（落格已由代码指定，照做；每条都必须落成一个带 text 字段的 text item）：
%s

整章场景串（summary.caption 第４段必须**逐字照抄**这一句，一个字都不许改；
不许补充时间、色温、氛围词——三页共用同一句，画风才不漂）：
%s

角色外形串（**整段原样连续粘贴，不许拆开调序省略**）：
%s

%s
上一页版式：%s

请按契约输出这一页的 Layout JSON。""" % (
        page_n, len(script["acts"]), must_layout, must_layout,
        slot_plan,
        "\n".join(lineup),
        act["want"], act["block"], act["gap"],
        act["state_in"], act["state_out"], act.get("outfit") or "same as cast sheet",
        act["visual"],
        line_block,
        script.get("scene") or act["visual"],
        script["cast_text"],
        prev, prev_layout or "无")


# ────────────────────── 剧本解析 ──────────────────────
HUE_CLEAN = [
    (re.compile(r"light[- ]brown", re.I), "light-grey"),
    (re.compile(r"dark[- ]brown", re.I), "dark-grey"),
    (re.compile(r"\b(red|blue|navy|purple)\b", re.I), "dark"),
    (re.compile(r"\b(brown|green|orange|khaki|olive|maroon)\b", re.I), "mid-grey"),
    (re.compile(r"\b(yellow|pink|beige|blonde)\b", re.I), "light"),
]


def clean_hue(s):
    """黑白页不许抱色相：把台账里的颜色词确定性映射成明度词。
    这是模型改不干净、代码一改就准的那一类。顺带把括号旁注一并去掉。"""
    for pat, rep in HUE_CLEAN:
        s = pat.sub(rep, s)
    s = re.sub(r"\s*\([^)]*\)", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def normalize_scene(s):
    """压平场景基调：时间、色温、氛围词一律清掉，只留「地点 + 物件 + 光源方向/软硬」。
    这三页的背景与明暗结构必须落在同一个区间，否则网点密度会一页一变。"""
    s = re.sub(r"\b(warm|soft|glow|glowing|sunny|bright|golden|amber|cool|hazy|"
               r"dreamy|cinematic|dusky|dim|moody|mellow)\b", "", s, flags=re.I)
    s = re.sub(r"\b(dawn|sunrise|dusk|twilight|sunset|evening|night|daybreak|"
               r"noon|midday|morning)\b", "late afternoon", s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\s+([,.;])", r"\1", s)
    return s.strip()
def parse_script(md):
    """把编剧产出的 Markdown 拆成结构化 dict。"""
    out = {"title": "", "logline": "", "cast": {}, "cast_text": "",
           "scene": "", "acts": []}

    m = re.search(r"^# (.*)$", md, re.M)
    if m:
        out["title"] = m.group(1).strip()
    m = re.search(r"## 梗概\n+(.*?)\n", md)
    if m:
        out["logline"] = m.group(1).strip()

    # 角色台账：- girl: xxx
    for mm in re.finditer(r"^- ([a-z_]+)\s*:\s*(.+)$", md, re.M):
        out["cast"][mm.group(1)] = mm.group(2).strip()

    # 整章场景：一次，三页共用（画风一致性的关键——背景与光源不许每页重写）
    m = re.search(r"^## 场景\s*\n(.*?)(?=\n## |\Z)", md, re.S | re.M)
    if m:
        out["scene"] = " ".join(m.group(1).split()).strip()

    blocks = re.split(r"^## 幕\s*(\d+)\s*$", md, flags=re.M)
    # blocks: [前言, "1", 内容1, "2", 内容2, ...]
    for i in range(1, len(blocks) - 1, 2):
        n = int(blocks[i])
        body = blocks[i + 1]
        d = {"n": n}
        # 本幕版式（编剧按场景自己选，只能 L0–L5，代码校验）
        lm = re.search(r"(?:版式|layout)\s*[：:]\s*(L\s*[0-5])", body, re.I)
        d["layout"] = re.sub(r"\s+", "", lm.group(1)).upper() if lm else ""

        def grab(label, nxt_list):
            pat = r"%s\s*[:：]\s*(.*?)(?=\n(?:%s)\s*[:：]|\Z)" % (
                label, "|".join(nxt_list))
            mm = re.search(pat, body, re.S)
            return mm.group(1).strip() if mm else ""

        d["want"] = grab("欲望", ["阻碍"])
        d["block"] = grab("阻碍", ["信息差"])
        d["gap"] = grab("信息差", ["入场状态"])
        d["state_in"] = grab("入场状态", ["退场状态"])
        d["state_out"] = grab("退场状态", ["台词"])
        d["lines_text"] = grab("台词", ["画面要点"])
        d["visual"] = grab("画面要点", [])

        # 退场状态里可能带中文注解，取英文短语前半段
        def en_only(s):
            s = re.sub(r"（.*?）|\(.*?\)", "", s)
            return " ".join(s.split()).strip()

        d["state_in"] = en_only(d["state_in"])
        d["state_out"] = en_only(d["state_out"])

        outfit_m = re.search(r"(?:本幕服装|服装)\s*[:：]\s*(.+)", body)
        d["outfit"] = en_only(outfit_m.group(1)) if outfit_m else ""

        # 一句话前情：优先「画面要点」首句
        oneshot = re.split(r"[。；;]", d["visual"])[0].strip() or d["want"]
        d["oneshot"] = oneshot

        # 台词：结构化，带说话人归属（只取「台词」栏，防止画面要点后面的溢出句混进来）
        pairs = re.findall(r"([女男])[「\"](.+?)[」\"]", d["lines_text"])
        d["lines"] = [{"who": "girl" if w == "女" else "boy", "text": t.strip()}
                      for w, t in pairs]
        d["line_count"] = len(d["lines"])
        out["acts"].append(d)

    cast_lines = []
    for k, v in out["cast"].items():
        clean = clean_hue(v)
        out["cast"][k] = clean
        cast_lines.append("- %s: %s" % (k, clean))
    out["cast_text"] = "\n".join(cast_lines)

    # 英文台账栏统一过一遍色相清洗
    for act in out["acts"]:
        for f in ("state_in", "state_out", "outfit"):
            act[f] = clean_hue(act.get(f) or "")
    return out


# ────────────────────── 代码闸门 ──────────────────────
HUE = re.compile(r"\b(red|blue|brown|pink|green|yellow|orange|purple)\b", re.I)
STYLE_LOCK_KEYS = ("screentone", "monochrome", "inked lineart")
NEG_SENT = "No speech bubble and no text in this panel."


def _kind(cap):
    """按 caption 判定文字元素类型：气泡 / 旁白 / 拟声。"""
    low = (cap or "").lower()
    if "no bubble tail" in low:
        return "caption"
    if "no bubble" in low:
        return "sfx"
    return "bubble"


def bbox_bubble(cell, idx):
    y0, x0, y1, x1 = cell
    h, w = y1 - y0, x1 - x0
    if idx == 0:
        return [int(y1 - 0.27 * h), int(x1 - 0.49 * w),
                int(y1 - 0.06 * h), int(x1 - 0.07 * w)]
    return [int(y1 - 0.56 * h), int(x1 - 0.49 * w),
            int(y1 - 0.35 * h), int(x1 - 0.07 * w)]


def bbox_caption(cell, idx):
    y0, x0, y1, x1 = cell
    h, w = y1 - y0, x1 - x0
    if idx == 0:
        return [int(y0 + 0.05 * h), int(x0 + 0.07 * w),
                int(y0 + 0.28 * h), int(x0 + 0.56 * w)]
    return [int(y0 + 0.31 * h), int(x0 + 0.07 * w),
            int(y0 + 0.54 * h), int(x0 + 0.56 * w)]


def bbox_sfx(cell):
    y0, x0, y1, x1 = cell
    h, w = y1 - y0, x1 - x0
    return [int(y0 + 0.34 * h), int(x0 + 0.24 * w),
            int(y0 + 0.66 * h), int(x1 - 0.24 * w)]


# 每套骨架的「角色槽位」——台词落格和每一格的语义都从这里取，不写死格号。
# 换骨架时格号的含义全变，只要槽位表跟着换，落格规则就不用改。
#   scene 建场空镜（禁人禁字）  main 第一说话人全身
#   s1 第一说话人中近景（先说话，放上面）  s2 第二说话人中景（后说话，放下面）
#   prop 道具特写  extra 第六格的多余位（只 L3 有）
LAYOUT_SLOTS = {
    "L0": {"scene": 1, "main": 2, "s1": 3, "s2": 4, "prop": 5},
    "L1": {"scene": 1, "main": 2, "s1": 3, "s2": 4, "prop": 5},
    "L2": {"scene": None, "main": 1, "s1": 2, "s2": 3, "prop": 4},
    "L3": {"scene": 1, "main": 2, "s1": 3, "s2": 4, "prop": 5, "extra": 6},
    "L4": {"scene": None, "main": 1, "s1": 2, "s2": 3, "prop": None},
    "L5": {"scene": None, "main": 1, "s1": 2, "s2": 3, "prop": None},
}


def line_slots(lines, layout="L0"):
    """每句台词的目标格号（1 基），按骨架的槽位表算。

    口径只有这一处，`build_moss_user` 和 `autofix` 都调它——写在两个地方，
    prompt 里说的和代码补的就一定会错开。

    **按说话先后从上往下排**（中文读者从上到下、从左到右）：
      第 1 句 → s1（上面那格，第一说话人中近景）
      同一个人再说 → main（他的全身主格）
      另一个人说 → s2（下面那格，第二说话人中景）
    """
    if not lines:
        return []
    m = LAYOUT_SLOTS.get(layout) or LAYOUT_SLOTS["L0"]
    s1 = m["s1"]
    s2 = m.get("s2") or s1
    main = m["main"]
    who1 = lines[0]["who"]
    slots = []
    for i, ln in enumerate(lines):
        slots.append((s1 if i == 0 else main) if ln["who"] == who1 else s2)
    return slots


# 每套骨架里每个格的方位名，用来给模型写「第几格画谁」的指令
_CELL_ROLE = {
    "L0": {1: "顶部横条", 2: "右侧通高主格", 3: "左栏最上", 4: "左栏中间", 5: "左栏最下"},
    "L1": {1: "顶部横条", 2: "左侧通高主格", 3: "右栏最上", 4: "右栏中间", 5: "右栏最下"},
    "L2": {1: "上方宽主格", 2: "下排最左", 3: "下排中间", 4: "下排最右"},
    "L3": {1: "上排左", 2: "上排右", 3: "中排左", 4: "中排右", 5: "下排左", 6: "下排右"},
    "L4": {1: "上带", 2: "中带", 3: "下带"},
    "L5": {1: "左侧通高主格", 2: "右上", 3: "右下"},
}


def slot_plan_text(layout, who1, who_other):
    """按骨架生成「第几格画谁」的硬指令；格位语义与 LAYOUT_SLOTS 同源。"""
    roles = _CELL_ROLE.get(layout) or _CELL_ROLE["L0"]
    s = LAYOUT_SLOTS.get(layout) or LAYOUT_SLOTS["L0"]
    other = who_other or "另一人"
    desc = {}
    if s.get("scene"):
        desc[s["scene"]] = "空镜，只有背景与物件；**不许画人、不许有任何文字**"
    desc[s["main"]] = "%s 的全身；只画这一个人" % who1
    desc[s["s1"]] = ("%s 的中近景，头与肩完整入画，脸不许占满画面；只画这一个人" % who1)
    if s.get("s2"):
        desc[s["s2"]] = "%s 的中景；只画这一个人" % other
    if s.get("prop"):
        desc[s["prop"]] = "道具特写，不画人脸"
    if s.get("extra"):
        desc[s["extra"]] = "背景细节或另一人的手部，不画正脸"
    out = []
    for i in sorted(roles):
        out.append("  第 %d 格（%s）：%s。" % (i, roles[i], desc.get(i, "背景空镜，不画人、不写字")))
    return "\n".join(out) + "\n"


def norm_text(s):
    """去掉标点空白，只留字，用于把模型改写过标点的台词对回剧本。"""
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", s or "")


def panel_owner(item):
    """判定一个格子主要画的是谁。取 caption 里最早出现的角色名，
    因为模型有时写 "the girl"，有时写裸的 "girl standing..."。"""
    c = (item.get("caption") or "").lower()
    found = []
    for k in ("girl", "boy"):
        m = re.search(r"\b%s\b" % k, c)
        if m:
            found.append((m.start(), k))
    return min(found)[1] if found else None


BANNED_IN_SCENE = (
    "monochrome", "screentone", "greyscale", "grayscale", "inked", "lineart",
    "crosshatch", "manga page", "flat screentone", "ink outline", "color cast",
    "no soft", "divided into", "panels", "speech bubble", "speech bubbles",
    "17-year-old", "16-year-old",
)


def scene_only(cap, cast):
    """从模型写的 summary 里剥掉画风句、分格句、人物句，只留场景描述。
    场景可以每页不同，画风不能。"""
    parts = re.split(r"(?<=[.!?])\s+", (cap or "").strip())
    keep = []
    for p in parts:
        low = p.lower()
        if any(b in low for b in BANNED_IN_SCENE):
            continue
        if any(k.lower() in low for k in cast):
            continue
        keep.append(p.strip())
    return " ".join(keep).strip()


def rebuild_summary(js, cast, layout, has_text, scene=""):
    """summary.caption 由代码拼装：分格句 + 画风锁 + 人物串 + 场景 + 尾句。
    前三段是常量或台账，第四段用**整章共用**的场景串（不是模型每页新写的），
    这样三页的 summary.caption 逐字相同，模型没有任何余地每页重新定调。"""
    items = js.get("items") or []
    owners = set()
    for it in items:
        if it.get("label") == "character":
            ow = panel_owner(it)
            if ow:
                owners.add(ow)
    vals = [c for k, c in cast.items() if k in owners] or list(cast.values())
    cast_block = " ; ".join(v.rstrip(".") + "." for v in vals if v)
    # 优先用剧本给的整章场景串；没有才回退到模型这一页写的（还要洗一遍）
    if scene:
        scene_text = normalize_scene(scene)
    else:
        scene_text = normalize_scene(scene_only((js.get("summary") or {}).get("caption"), cast))
    # 兜底：caption 里一个汉字都不能有，混进去整页 prompt 会失效
    if re.search(r"[\u4e00-\u9fff]", scene_text or ""):
        scene_text = ("Same location in every panel, fixed background objects, "
                      "hard directional light from one side.")

    s = js.setdefault("summary", {})
    s["meta"] = ["comic", "manga", "screentone"]
    s["canvas"] = "multi_panel"
    parts = [LAYOUT_SENTENCE.get(layout, ""), STYLE_LOCK, cast_block, scene_text,
             TAIL_WITH_TEXT if has_text else TAIL_NO_TEXT]
    s["caption"] = " ".join(p for p in parts if p).strip()


def autofix(js, cast=None, lines=None, layout=None, scene=""):
    """把模型不该负责的确定性部分接过来：整数化、台词按说话人落格、文字框按公式重排、
    否定句校正、顶层字段归位、外形串补齐。
    模型只管「写什么」；「放哪」和「多宽」一律由代码算。"""
    notes = []
    cast = cast or {}
    items = js.get("items") or []
    panels = [i for i in items if i.get("label") in ("character", "object")]

    # 台词 → 说话人（用剧本的标准答案，不信模型给的 bbox）
    smap = {}
    for i, ln in enumerate(lines or []):
        smap[norm_text(ln["text"])] = (ln["who"], i)
    owner_panels = {}
    for p in panels:
        ow = panel_owner(p)
        if ow:
            owner_panels.setdefault(ow, []).append(p)

    # 0) 顶层坐标声明归位（模型有时会把它塞进 summary）
    s = js.get("summary") or {}
    for k in ("bbox_coord_space", "bbox_format"):
        if k not in js and k in s:
            js[k] = s.pop(k)
            notes.append("%s 从 summary 提到顶层" % k)

    # 1) bbox 整数化
    for it in items:
        b = it.get("bbox") or []
        if len(b) >= 4:
            ib = [int(round(float(v))) for v in b[:4]]
            if ib != list(b[:4]):
                notes.append("bbox 取整")
            it["bbox"] = ib

    # 1.4) 剧本里写了、模型却漏掉的台词，由代码直接补成 text item。
    # 模型偶尔一条 text 都不写（整页变成无字页），重跑三次也未必补上；
    # 落格规则和 bbox 公式都是确定的，代码补出来比再花一次调用更便宜也更准。
    if lines and layout in SKELETONS:
        present = {norm_text(it.get("text") or "") for it in items
                   if it.get("label") == "text"}
        slots = line_slots(lines, layout)
        for i, ln in enumerate(lines):
            nt = norm_text(ln["text"])
            if nt in present:
                continue
            slot = slots[i]
            if not (1 <= slot <= len(SKELETONS[layout])):
                continue
            cell = list(SKELETONS[layout][slot - 1])
            ncol = 1 if len(ln["text"]) <= 16 else 2
            items.append({
                "label": "text",
                "caption": ("Vertical speech bubble with a clean black outline, %d column%s of text, "
                            "short pointer tail pointing toward the %s's face, "
                            "single bubble only in this panel."
                            % (ncol, "" if ncol == 1 else "s", ln["who"])),
                "text": ln["text"],
                "bbox": bbox_bubble(cell, 0),
            })
            present.add(nt)
            notes.append("补漏台词「%s」→第%d格" % (ln["text"], slot))

    # 1.5) 台词去重 + 删无字气泡：一句台词全页只许出现一次，空气泡会画成空白框
    kept, seen_txt = [], {}
    for it in items:
        if it.get("label") == "text":
            t = (it.get("text") or "").strip()
            if not t:
                notes.append("删无字气泡")
                continue
            nt = norm_text(t)
            if nt in seen_txt:
                notes.append("删重复台词「%s」" % t)
                continue
            seen_txt[nt] = it
        kept.append(it)
    if len(kept) != len(items):
        items[:] = kept

    # 2) 文字元素归到所属格：气泡按说话人归，**绝不落进顶部建立镜头条**
    TOP = tuple(SKELETONS[layout][0]) if layout in SKELETONS else None
    groups = {}
    for t in items:
        if t.get("label") != "text":
            continue
        host = None
        who_idx = smap.get(norm_text(t.get("text")))
        if who_idx:
            # 候选只能是**画人的格**：只有手的道具特写格也含 "the boy"，
            # 一旦落进去，气泡就挂在一只手上——这就是「没指向正确角色」。
            cands = [p for p in owner_panels.get(who_idx[0], [])
                     if p.get("label") == "character"
                     and (TOP is None or tuple(p["bbox"]) != TOP)]
            if not cands:
                cands = [p for p in panels
                         if p.get("label") == "character"
                         and (TOP is None or tuple(p["bbox"]) != TOP)
                         and panel_owner(p) == who_idx[0]]
            if cands:
                # 有特写就先给特写：特写格里气泡才贴得住脸
                host = sorted(cands, key=lambda p: 0 if re.search(
                    r"close[- ]up", p.get("caption") or "", re.I) else 1)[0]
                t["_ord"] = who_idx[1]
                if _kind(t.get("caption")) == "bubble":
                    notes.append("台词按说话人归格")
        if host is None:
            tb = t["bbox"]
            cy, cx = (tb[0] + tb[2]) / 2, (tb[1] + tb[3]) / 2
            for p in panels:
                if TOP is not None and tuple(p["bbox"]) == TOP:
                    continue          # 顶条只放空镜，不放字
                pb = p["bbox"]
                if pb[0] <= cy <= pb[2] and pb[1] <= cx <= pb[3]:
                    host = p
                    break
        if host is None and panels:
            ok = [p for p in panels if TOP is None or tuple(p["bbox"]) != TOP] or panels
            host = max(ok, key=lambda p: (p["bbox"][2] - p["bbox"][0])
                       * (p["bbox"][3] - p["bbox"][1]))
            notes.append("文字框落在格外，归入最大格")
        if host is None:
            continue
        groups.setdefault(tuple(host["bbox"]), []).append(t)

    # 3) 按公式重算 bbox（气泡自下往上叠、旁白自上往下、拟声居中）
    for cell, ts in groups.items():
        kinds = {"bubble": [], "caption": [], "sfx": []}
        for t in ts:
            kinds[_kind(t.get("caption"))].append(t)
        # 气泡：后说的贴最下（idx 0），先说的往上叠
        if all(t.get("_ord") is not None for t in kinds["bubble"]):
            kinds["bubble"].sort(key=lambda t: t["_ord"], reverse=True)
        else:
            kinds["bubble"].sort(key=lambda t: t["bbox"][0], reverse=True)
        for i, t in enumerate(kinds["bubble"]):
            if i >= 2:
                break
            t["bbox"] = bbox_bubble(list(cell), i)
        kinds["caption"].sort(key=lambda t: t["bbox"][0])
        for i, t in enumerate(kinds["caption"]):
            if i >= 2:
                break
            t["bbox"] = bbox_caption(list(cell), i)
        if kinds["sfx"]:
            kinds["sfx"][0]["bbox"] = bbox_sfx(list(cell))
    if groups:
        notes.append("按公式重排 %d 格的文字框" % len(groups))

    # 4) 否定句校正（判据只看格里有没有 text item）
    for p in panels:
        pb = p["bbox"]
        inside = [t for t in items if t.get("label") == "text"
                  and pb[0] <= (t["bbox"][0] + t["bbox"][2]) / 2 <= pb[2]
                  and pb[1] <= (t["bbox"][1] + t["bbox"][3]) / 2 <= pb[3]]
        cap = p.get("caption") or ""
        has_neg = "no speech bubble and no text in this panel" in cap.lower()
        if inside and has_neg:
            p["caption"] = re.sub(r",?\s*No speech bubble and no text in this panel\.?\s*",
                                  "", cap, flags=re.I).strip()
            notes.append("有字格删否定句")
        elif (not inside) and (not has_neg):
            p["caption"] = cap.rstrip().rstrip(".") + ". " + NEG_SENT
            notes.append("空格补否定句")

    # 5) 外形串补齐：模型漏抄时按台账原串确定性地插回去
    for it in items:
        if it.get("label") != "character":
            continue
        cap = it.get("caption") or ""
        low = cap.lower()
        m = re.match(r".*?\b(boy|girl)\b", low)
        who = m.group(1) if m else None
        if not who or who not in cast:
            continue
        clauses = [x.strip() for x in cast[who].split(",") if len(x.split()) >= 2]
        if not clauses:
            continue
        hit = sum(1 for x in clauses if x.lower() in low)
        if hit / len(clauses) >= 0.6:
            continue
        marker = "monochrome greyscale screentone"
        idx = low.find(marker)
        if idx != -1:
            it["caption"] = cap[:idx] + cast[who] + ", " + cap[idx:]
        else:
            it["caption"] = cap.rstrip().rstrip(".") + ", " + cast[who] + "."
        notes.append("补齐 %s 外形串" % who)

    # 6) 清理 + 统一人物画风短句（同一句、同一位置，避免每格措辞不同）
    for it in items:
        it.pop("_ord", None)
        if it.get("label") != "text" and "text" in it:
            it.pop("text")
            notes.append("清理空 text 字段")
        cap = it.get("caption")
        if not isinstance(cap, str) or not cap:
            continue
        cleaned = re.sub(r"\s*\((?:use|note|i\.e\.|e\.g\.)[^)]*\)", "", cap, flags=re.I)
        if it.get("label") == "text":
            k = _kind(cleaned)
            if k == "bubble" and "single bubble" not in cleaned.lower():
                cleaned = cleaned.rstrip().rstrip(".") + ", single bubble only in this panel."
                notes.append("气泡加单气泡约束")
        if it.get("label") == "character":
            # 脸占满画面 → 下巴被拉成尖三角，翻页就换脸。统一收回到头肩中近景。
            before = cleaned
            cleaned = re.sub(r"(?:extreme|tight)\s+close-up", "medium close-up",
                             cleaned, flags=re.I)
            cleaned = re.sub(r"face fill(?:ing|s)[^.]*(?:panel|frame)",
                             "head and shoulders in frame", cleaned, flags=re.I)
            if cleaned != before:
                notes.append("收紧景别（防尖下巴）")
            # 下半身锁定：台账是 trousers 的，格子里写了 skirt 一律掰回来
            if "trousers" in cast.get("girl", "") and re.search(r"\bskirt\b", cleaned, re.I):
                cleaned = re.sub(r"\bskirt\b", "trousers", cleaned, flags=re.I)
                notes.append("纠正裙子→裤子")
            # 去掉模型自己写的画风句，换成代码固定的一句
            cleaned = re.sub(r"monochrome\s+greyscale\s+screentone.*?no\s+color\s+cast\.?",
                             "", cleaned, flags=re.I | re.S)
            cleaned = re.sub(r"(manga page|monochrome|greyscale|screentones|inked lineart|"
                             r"pen crosshatching|Japanese manga illustration).*?no\s+color(?: cast)?\.?",
                             "", cleaned, flags=re.I | re.S)
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
            neg = "No speech bubble and no text in this panel."
            if neg in cleaned:
                cleaned = cleaned.replace(neg, STYLE_ITEM + " " + neg)
            else:
                cleaned = cleaned.rstrip().rstrip(".") + ". " + STYLE_ITEM
        if cleaned != cap:
            it["caption"] = re.sub(r"\s{2,}", " ", cleaned).strip()
            notes.append("统一画风短句")
    sc = (js.get("summary") or {}).get("caption")
    if isinstance(sc, str):
        cleaned = re.sub(r"\s*\((?:use|note|i\.e\.|e\.g\.)[^)]*\)", "", sc, flags=re.I)
        if cleaned != sc:
            js["summary"]["caption"] = cleaned

    # 7) summary 整体重建：分格句与画风段全部由代码给，模型只贡献场景
    has_text = any((t.get("text") or "").strip() for t in items if t.get("label") == "text")
    rebuild_summary(js, cast, layout, has_text, scene)
    notes.append("重建 summary（画风锁由代码写死）")

    return notes


def check_page(js, page_n, cast, layout=None, lines=None):
    """返回 issues 列表（空 = 通过）。查的都是确定性硬约束。"""
    issues = []

    if js.get("bbox_coord_space") != "abs_centralized":
        issues.append("bbox_coord_space 不是 abs_centralized")
    if js.get("bbox_format") != "yxyx":
        issues.append("bbox_format 不是 yxyx")

    items = js.get("items") or []
    if not items:
        issues.append("items 为空")

    # 台词落格硬校验：顶条只放空镜；字必须落在说话人自己的格
    if layout in SKELETONS and lines:
        TOP = tuple(SKELETONS[layout][0])
        panels = [i for i in items if i.get("label") in ("character", "object")]
        smap = {norm_text(ln["text"]): ln["who"] for ln in lines}
        have = {norm_text(i.get("text") or "") for i in items if i.get("label") == "text"}
        for ln in lines:
            if norm_text(ln["text"]) not in have:
                issues.append("台词缺失「%s」" % ln["text"])
        for it in items:
            if it.get("label") != "text":
                continue
            txt = (it.get("text") or "").strip()
            who = smap.get(norm_text(txt))
            if not who:
                continue
            b = it.get("bbox") or []
            if len(b) < 4:
                continue
            cy, cx = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            for p in panels:
                pb = p["bbox"]
                if pb[0] <= cy <= pb[2] and pb[1] <= cx <= pb[3]:
                    if tuple(pb) == TOP:
                        issues.append("顶条格有台词「%s」" % txt)
                    elif panel_owner(p) and panel_owner(p) != who:
                        issues.append("台词「%s」落在 %s 格（应属 %s）"
                                      % (txt, panel_owner(p), who))
                    break

    for it in items:
        b = it.get("bbox")
        if not (isinstance(b, list) and len(b) == 4):
            issues.append("bbox 格式错: %r" % (b,))
            continue
        y0, x0, y1, x1 = b
        if not (-768 <= y0 < y1 <= 768):
            issues.append("y 越界 %s (%s)" % (b, it.get("label")))
        if not (-512 <= x0 < x1 <= 512):
            issues.append("x 越界 %s (%s)" % (b, it.get("label")))
        if any(not isinstance(v, int) for v in b):
            issues.append("bbox 含非整数 %s" % (b,))

    # 分格句在不在（放宽：只要交代了几块版面即可）
    cap0 = ((items and js.get("summary", {}).get("caption")) or "")
    if not re.search(r"(divided into|laid out|split into|\b\w+\s+panels\b|single full-page)",
                     cap0.lower()):
        issues.append("summary.caption 缺分格句")

    # 画风锁
    if js.get("summary", {}).get("meta") != ["comic", "manga", "screentone"]:
        issues.append("summary.meta 不是黑白网点三元组")
    low = cap0.lower()
    if not all(k in low for k in ("monochrome", "screentone")):
        issues.append("summary.caption 缺黑白画风锁")

    # 画布声明必须是字符串，出图端按这个解析
    if str(js.get("summary", {}).get("canvas")) not in ("multi_panel", "single", "collage"):
        issues.append("canvas 不在官方三值（single/multi_panel/collage）")

    # summary.caption 混中文会让整页 prompt 失效
    if re.search(r"[\u4e00-\u9fff]", cap0):
        issues.append("summary.caption 含中文，出图 prompt 会失效")

    # 色相词
    for it in items:
        for m in HUE.finditer(it.get("caption") or ""):
            issues.append("色相词 %s: %s" % (m.group(0), (it.get("caption") or "")[:40]))

    # cast 逐字复用：只拿「这一格的主语」去比。
    # caption 里常出现 "the girl facing the boy"，宾语不该被当成格子的主角，
    # 所以取最早出现的那个角色名。
    for it in items:
        if it.get("label") != "character":
            continue
        c = (it.get("caption") or "").lower()
        found = []
        for key in cast:
            m = re.search(r"\b%s\b" % key, c)
            if m:
                found.append((m.start(), key))
        if not found:
            continue
        _, key = min(found)
        clauses = [x.strip() for x in cast[key].split(",") if len(x.split()) >= 2]
        if not clauses:
            continue
        hit = sum(1 for s in clauses if s.lower() in c)
        ratio = hit / len(clauses)
        if ratio < 0.6:
            issues.append("角色 %s 外形子句复用 %d/%d：%s"
                          % (key, hit, len(clauses), it.get("bbox")))

    # 人物 item 结尾画风锁
    for it in items:
        if it.get("label") == "character":
            c = (it.get("caption") or "").lower()
            if not ("monochrome" in c and "screentone" in c):
                issues.append("人物 item 缺尾部画风锁: %s" % (it.get("bbox"),))

    # 台词字数 / 拟声数
    bubbles = [i for i in items if i.get("label") == "text"
               and "no bubble" not in (i.get("caption") or "").lower()]
    sfxs = [i for i in items if i.get("label") == "text"
            and "no bubble" in (i.get("caption") or "").lower()
            and "tail" not in (i.get("caption") or "").lower()]
    for t in bubbles:
        n = len(re.sub(r"\s", "", str(t.get("text") or "")))
        if n > 11:
            issues.append("台词超 11 字(%d): %s" % (n, t.get("text")))
        if not t.get("text"):
            issues.append("text item 没有 text 字段")
    if len(sfxs) > 1:
        issues.append("拟声超过 1 个")

    # 否定句一致性：格子内有没有 text item，决定该不该写否定句
    panels = [i for i in items if i.get("label") in ("character", "object")]
    for p in panels:
        pb = p["bbox"]
        inside = [t for t in items if t.get("label") == "text"
                  and pb[0] <= (t["bbox"][0] + t["bbox"][2]) / 2 <= pb[2]
                  and pb[1] <= (t["bbox"][1] + t["bbox"][3]) / 2 <= pb[3]]
        neg = "no speech bubble and no text in this panel" in (p.get("caption") or "").lower()
        if inside and neg:
            issues.append("有字格写了否定句 %s" % (pb,))
        if (not inside) and (not neg):
            issues.append("空格缺否定句 %s" % (pb,))

    # 文字框：必须落在某个格内、尺寸不能吃满整格、气泡要贴下半部
    for t in items:
        if t.get("label") != "text":
            continue
        tb = t.get("bbox") or [0, 0, 0, 0]
        cy = (tb[0] + tb[2]) / 2
        cx = (tb[1] + tb[3]) / 2
        host = None
        for p in panels:
            pb = p["bbox"]
            if pb[0] <= cy <= pb[2] and pb[1] <= cx <= pb[3]:
                host = pb
                break
        if host is None:
            issues.append("文字框不在任何格内 %s" % (tb,))
            continue
        h = host[2] - host[0]
        w = host[3] - host[1]
        if (tb[2] - tb[0]) > 0.42 * h:
            issues.append("文字框占格高 %d%%（应 ≤42%%）%s"
                          % (int((tb[2] - tb[0]) / h * 100), tb))
        if (tb[3] - tb[1]) > 0.62 * w:
            issues.append("文字框占格宽 %d%%（应 ≤62%%）%s"
                          % (int((tb[3] - tb[1]) / w * 100), tb))
        if "tail" in (t.get("caption") or "").lower() and tb[0] < host[0] + 0.30 * h:
            issues.append("气泡没贴格子下半部 %s" % (tb,))

    # 格子之间不许重叠（character/object 是分格容器）
    for i in range(len(panels)):
        for j in range(i + 1, len(panels)):
            a, b = panels[i]["bbox"], panels[j]["bbox"]
            oy = min(a[2], b[2]) - max(a[0], b[0])
            ox = min(a[3], b[3]) - max(a[1], b[1])
            if oy > 8 and ox > 8:
                issues.append("分格重叠 %s / %s" % (a, b))

    return issues


# ────────────────────── 主流程 ──────────────────────
BRIEF = ("一直暗恋着的青梅竹马，好像喜欢上了别人——我会赢吗？")


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    env = load_env(ENV_PATH)
    key = env.get("DEEPSEEK_API_KEY", "")
    base = env.get("DEEPSEEK_BASE_URL", "")
    model = env.get("DEEPSEEK_MODEL", "")
    if not (key and base and model):
        print("缺少 DEEPSEEK 配置，停止")
        return 2
    print("model=%s  base=%s  key=***%s" % (model, base, key[-4:]))

    llm = LLM(base, key, model)
    skill = skill_body(SKILL_PATH)
    print("skill 正文 %d 字符" % len(skill))

    # ── 第 1 步：编剧 ──
    script_path = os.path.join(OUT_DIR, "script.md")
    if "--reuse" in sys.argv[1:] and os.path.exists(script_path):
        print("\n[1/3] 复用已有剧本 script.md（省一次调用）")
        with open(script_path, encoding="utf-8") as f:
            script_md = f.read()
    else:
        print("\n[1/3] 编剧 AI 生成分幕剧本…")
        script_md = llm(SCRIPT_SYSTEM, build_script_user(BRIEF, PAGES),
                        max_tokens=6000, temperature=0.85, tag="script")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(script_md)
    script = parse_script(script_md)
    # 场景串是整章画风的锚，必须英文。编剧偶尔会无视「必须英文」写成中文，
    # 这里单独翻一次（一次几百 token），比整篇重写剧本便宜得多。
    if re.search(r"[\u4e00-\u9fff]", script.get("scene") or ""):
        print("  场景串写成了中文，单独翻译一次（不动剧本其余内容）")
        en = llm(
            "You translate a Chinese scene note into ONE short English line.\n"
            "Output ONLY that English line, 15-30 words, no quotes, no explanation.\n"
            "Describe: the location + two or three fixed objects that never move + "
            "the direction and hardness of the light.\n"
            "Do NOT mention time of day, color temperature, or mood words "
            "(no warm/cool/golden/soft/glow/hazy/sunset/dusk/evening).",
            "中文场景：\n%s" % script["scene"], max_tokens=200, temperature=0.2,
            tag="scene_en")
        line = (en or "").strip().split("\n")[0].strip(' "')
        script["scene"] = line
        print("  场景（英文）：%s" % (line or "(空)"))
    stamp_cast_body(script["cast"])
    script["cast_text"] = "\n".join("- %s: %s" % (k, v) for k, v in script["cast"].items())
    print("  台账已加体型锁：")
    for k, v in script["cast"].items():
        print("    %s: %s" % (k, v))
    print("  解析：%d 幕，角色 %s" % (len(script["acts"]), list(script["cast"].keys())))
    if len(script["acts"]) < PAGES:
        print("  ⚠ 解析出的幕数不足，剧本原文见 script.md")
        return 3

    # ── 第 2 步：逐幕编译（无状态调用，固定前缀=skill+契约） ──
    system = skill + MOSS_CONTRACT
    print("\n[2/3] MOSS 编译 AI 逐幕生成 Layout JSON（固定前缀 %d 字符）…" % len(system))

    pages = []
    prev_state = None
    prev_layout = None
    # 版式由编剧按场景自己选（每幕一个「版式：」字段）。
    # 落格规则改成按骨架的槽位表算（LAYOUT_SLOTS），所以换骨架不会再让台词落错格。
    PAGE_LAYOUTS = ["L0"]
    for n in range(1, PAGES + 1):
        print("\n  ── 第 %d 幕 ──" % n)
        # 硬错（自拼格子、丢台词、混中文）直接重跑，温度递减；软错只记录
        HARD = ("分格重叠", "canvas 不是", "含中文", "没有 text 字段",
                "文字框不在任何格", "版式不符")
        js, issues, notes = None, [], []
        want = (script["acts"][n - 1].get("layout") or "").strip().upper()
        must = want if want in SKELETONS else PAGE_LAYOUTS[(n - 1) % len(PAGE_LAYOUTS)]
        print("  版式：编剧选 %s → 采用 %s" % (want or "(未给)", must))
        for attempt in range(3):
            tag = "moss_p%d" % n if attempt == 0 else "moss_p%d_r%d" % (n, attempt)
            raw = llm(system,
                      build_moss_user(script, n, prev_state, prev_layout, must),
                      max_tokens=12000, temperature=0.6 - 0.15 * attempt, tag=tag)
            try:
                js = pick_json(raw)
            except Exception as e:
                print("  ✗ JSON 解析失败：%s" % e)
                with open(os.path.join(OUT_DIR, "page%d.raw.txt" % n), "w",
                          encoding="utf-8") as f:
                    f.write(raw)
                js = None
                continue

            notes = autofix(js, script["cast"], script["acts"][n - 1].get("lines"),
                            must, script.get("scene") or "")
            if notes:
                print("  代码修正 %d 项：%s" % (len(notes), "；".join(notes[:5])))
            issues = check_page(js, n, script["cast"], must,
                                script["acts"][n - 1].get("lines"))
            used = detect_layout(js)
            if used != must:
                issues.append("版式不符：要求 %s，实际 %s" % (must, used or "自拼格子"))
            hard = [s for s in issues if any(k in s for k in HARD)]
            if not hard:
                break
            print("  ↻ 硬错重跑：%s" % hard[0])

        if js is None:
            return 4

        if issues:
            print("  ⚠ 闸门 %d 条：" % len(issues))
            for s in issues[:8]:
                print("    - " + s)
        else:
            print("  ✓ 闸门通过")

        js["_checked"] = {"page": n, "issues": issues, "autofix": notes}
        pages.append(js)
        # 落盘给跑图端的是纯净 JSON：不带任何 _ 开头的诊断字段
        pure = {k: v for k, v in js.items() if not k.startswith("_")}
        with open(os.path.join(OUT_DIR, "page%d.json" % n), "w", encoding="utf-8") as f:
            json.dump(pure, f, ensure_ascii=False, indent=2)

        prev_state = script["acts"][n - 1]["state_out"]
        used = detect_layout(js)
        print("  识别版式：%s（要求 %s）" % (used or "未识别", must))
        prev_layout = used or prev_layout

    # ── 第 3 步：落盘校验报告 ──
    total_issues = sum(len(p["_checked"]["issues"]) for p in pages)
    with open(os.path.join(OUT_DIR, "check.txt"), "w", encoding="utf-8") as f:
        for p in pages:
            f.write("page %d：%d 条问题\n" % (p["_checked"]["page"],
                                              len(p["_checked"]["issues"])))
            for s in p["_checked"]["issues"]:
                f.write("  - " + s + "\n")
        f.write("\n合计 %d 条\n" % total_issues)

    with open(os.path.join(OUT_DIR, "usage.json"), "w", encoding="utf-8") as f:
        json.dump(llm.usage, f, ensure_ascii=False, indent=2)

    print("\n[3/3] 完成。产物在 %s" % OUT_DIR)
    print("  合计闸门问题 %d 条（见 check.txt）" % total_issues)
    total_out = sum(u["completion"] or 0 for u in llm.usage)
    total_in = sum(u["prompt"] or 0 for u in llm.usage)
    print("  本次 token：输入 %s / 输出 %s" % (total_in, total_out))
    return 0 if total_issues == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
