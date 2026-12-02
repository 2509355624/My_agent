"""攻略模式：好感度数值层（2026-11-03）。

## 它是什么

自由模式（现状）完全不经由这个模块。攻略模式下，两段式扮演的第一段
（意图判断）会顺带输出一个打分 JSON，这里负责把分数**结算**成分线状态里
持久的好感值，并按档位给出要注入主对话的提示词。

设计原则（和整个项目一致）：

  - **判断交给 AI**：这轮算多少分、算聊天还是剧情，由第一段模型斟酌；
  - **代码只做检测和记账**：夹单轮上限、降档滞回、越线判结局；
  - **不设按天的时间闸**（2026-11-04 晚）：聊天和剧情同权，玩家一次会话里
    能一路推到底，不存在「今天涨够了明天再来」；
  - 档位**文案**全部来自 `config/affection_tiers.json`（用户自己配），
    机制层只认 key / 区间 / aftercare 标记，不掺和内容。

## 数值与档位

好感 -50 ~ +100，初始 0。11 个行为档 + 1 个结局（进局子）。

**2026-11-04 晚：毕业结局退休**。原来 ≥50 就「毕业」、数值锁死，用户实测
20 轮就到了——到了反而没得玩。现在 50 只是**里程碑**（在一起，见
`config.milestones`），触发一次、不锁数值，接着往上走；100 到顶也不收场。
理由很直接：这类玩法要的是「一直有下一步」，不是一个奖状。

结局只剩**越线进局子**（≤-50），触发后数值锁定，直到「清空存档」
（回到这张卡的起点）或切回自由模式（封存原值）。切自由模式会**顺手解除结局**
（2026-11-04）：不解除的话，切回攻略模式的第一轮结算会拿同一个越线值
再判一次结局，玩家等于被关在局子里出不来。

## 状态长什么样

存在 persona 分线条目的 `affection` 字段（没有这个字段 = 自由模式）：

    {"mode": "raid" | "free", "value": 12, "tier": "touch",
     "down": 0, "ending": "" | "jail",
     "milestone": "" | "together",
     "excite": 0, "scene": false,
     "day": "2026-11-03", "chat": 0, "acts": 0,
     "hist": [{"d": 3, "r": "原因", "ts": "..."}]}

`mode` 为 "free" 时数值**封存不删**——切回 raid 原值接着来。
"""
import copy
import json
import logging
import os

from app.config import BASE_DIR

log = logging.getLogger("affection")

MIN_V = -50
MAX_V = 100             # 2026-11-04 晚从 50 抬到 100：50 处只放「在一起」里程碑
INITIAL_V = 0
ROUND_CAP = 15          # 单轮加分绝对值上限（防一句话刷满）

# 新标尺版本号。**必须放在文件前面**：`_blank()` 的默认参数在模块加载时
# 就要求值，放在末尾会 NameError。没有这个字段的老档一律按 v1 处理。
V2_SCHEMA = 2

# 新建的记录默认走 v2（新存档）。v1 契约测试在 setUp 里把它关掉，明确
# 声明自己钉的是老标尺——否则「临时建一条空线」在代码层跟真·新档完全
# 一样，175 项老测试会集体被判成新档。老档不看这个开关。
V2_AUTO_NEW = True

# 第一次进入的三个位置（12.4 用）。只在这三处记「人生第一次」；
# 手/胸/腿不写进这条规则，避免把普通接触也塞进「第一次进入」。
FIRST_ENTRY_CONTACTS = ("pussy", "anus", "mouth")

# ── 身体进度（2026-11-04 深夜改版）──────────────────────
# 「你们到哪一步了」。0~6 级，**每一级的名字就是这一级能做什么**：
# 还没碰过 / 能碰到了 / 能抱了 / 亲过了 / 碰过了 / 做过了 / 要不够。
#
# 改名的理由：原来的名字（隔得很远 / 点头之交 / 说得上话 / 说得进心里 /
# 靠得很近 / 不分彼此）是**社交距离量表**，描述「多熟」不描述「能做什么」。
# 玩家站在第 3 级，看不出这一级解锁了什么、下一级要做什么，只能靠猜。
#
# 为什么从 5 级加到 6 级：用户指出「亲过了」和「做过了」之间少了一整级——
# 脱光、亲乳头、手指、用嘴，这些**都不是做爱但都过线了**，塞进任何一边
# 都会让那一级的文案自相矛盾。现在 l4「碰过了」专门放这些。
LEVEL_MAX = 6
AROUSAL_MAX = 100       # 冲动值：她此刻有多想，持续性气氛值
AROUSAL_DECAY = 15      # 每轮回落多少（不去拱它就会凉）
# ── 冲动与高潮的分工（2026-11-04 深夜）─────────────────
# 用户把这两根轴的语义彻底定死了：
#   冲动值 = 「她此刻想不想做、想多狠」。**持续性**气氛值，靠喝酒/独处/
#            触碰/情话/深夜拱起来，每轮自然回落。它和羁绊**一起**决定
#            她接不接得住（见 `_can_cross`）——这是双轴门槛的核心。
#   高潮值 = 「这一场里她到哪了」。只在场景内累积，按**这一轮动作的强度**
#            给基数（前戏/手指/嘴/进入/抽送/加重），到 100 触发一次高潮、
#            回落到余韵值，单场最多 5 次，用满强制收场。
# 旧名 `excite`/`兴奋度` 保留成字段名兼容老存档，但对外一律叫「高潮值」。
EXCITE_MAX = 100
EXCITE_START = 15       # 刚进入场景时的起步值：不是从 0 开始，她已经有反应了
ORGASM_AFTER = 55       # 高潮之后的余韵值：不是回 0，是回到还想要的半路
ORGASM_MAX = 5          # 单场最多几次。用满强制收场——不只是她受不了，
                        # 更是再写下去就是水词了，第 6 次不会比第 5 次好看
ORGASM_STEP_MAX = 24    # 单轮高潮值涨幅上限（2026-12-02）。敏感系数最高 2.05，
                        # 不封的话一次「冲刺」能涨 80+，一轮顶满、正文却没铺垫。
ORGASM_EDGE = 85        # 临界线（2026-12-02）。低于它就想一轮跳到 100 的，
                        # 先压在 95：让她在「临界」上写一拍，下一轮才真的到。
# ── 场景中断后的处理（2026-11-05 用户拍板）──────────────────
# 原来一判「不在场景」就把高潮值和次数当场清零，线上表现是「上一轮还 70，
# 插一句日常话就没了」。现在分两层：
#   · 单轮没有身体接触 = **空闲轮**，不算收场，只让数值自然往下走一点点；
#   · 连续 ORGASM_IDLE_END 轮都没有接触，才算这一场真的结束。
# 降多少由这一轮的场景 AI 判（它给负的 excite 增量）；没给就按这个常量。
# 也**不再有冷却期**——用满 5 次这一场就收，下一轮想开随时能开。
ORGASM_IDLE_DECAY = 8   # 空闲轮的默认回落（AI 没给负值时用它）
ORGASM_IDLE_END = 2     # 连续几轮空闲才算真收场
# 高潮冷却（2026-11-05，用户拍板）：高潮值记的是**女主的体力**，不是男主的
# 蓄力条。她刚被弄到一次，身子是软的，至少要再被弄三轮才可能到第二次。
# 不写死「三轮」这个数，而是给一个逐轮松开的天花板：她爬得上去但上不到顶，
# 第三轮才放开。这样进度条一直在动（70→85→100），不是死卡在 99 不动。
ORGASM_RECOVER = 3
# recover → 这一轮最多能涨到多少（按 `max` 的比例算，配置改了也不用跟着改）。
# 递减是**先减后查**：高潮后 recover=3，下一轮先减成 2 再查表 → 85；
# 再下一轮减成 1 → 95；第三轮减成 0 → 解禁，这一轮就能到。
# 所以「至少三轮」是这么来的，`1` 那一档故意留在 95（不让她第三轮之前到）。
_RECOVER_RATIO = {2: 0.85, 1: 0.95}


def _recover_cap(recover, max_v):
    """冷却还剩 `recover` 轮时，高潮值最多涨到多少。"""
    try:
        r = int(recover or 0)
        m = int(max_v or EXCITE_MAX)
    except (TypeError, ValueError):
        return EXCITE_MAX
    ratio = _RECOVER_RATIO.get(r)
    if ratio is None:
        return m
    return max(1, int(round(m * ratio)))

# 越界被拒的代价，按当晚第几次递增（不冻结、不降级——自己哄回来）
CROSS_PENALTY = (3, 6, 10)
CROSS_HARD = 20         # 她说了不要还继续：一次就够狠
CROSS_JAIL_AT = 2       # 强行几次触发报警（这条线结束，只能重开）

# ── 戒备（2026-11-05，用户拍板的「爽要带代价」）─────────────
# 「他对我这么好，是不是有所图」。独立于好感的一根弦：
#   - 涨：关系浅却做远超关系的事（喊老婆、直接上手、带去私密空间）、
#         高频物质投入、无铺垫的表白——判据在打分 prompt 的 suspicion 字段。
#   - 降：行为和关系相称、兑现承诺、把误会圆回来（模型给负值）。
# 效果两层：prompt 层（注入她的戒备状态，模型自己演冷淡/试探）+ 代码层保底
# （戒备高时正 delta 减半——模型手松也不能让戒备变成摆设；负分不打折）。
# 区间 0~40 就够：它是个「减速带」，不是第二套好感，做满 100 等于凭空
# 再养一条进度条。
SUSPICION_MAX = 40
SUSPICION_DISCOUNT_AT = 20   # 从这个值起，正 delta 减半
SUSPICION_HARD_FLOOR = 8     # hard 越界这轮，戒备至少涨这么多（模型手松的保底）
SUSPICION_NO_FLOOR = 4       # mild 越界被明确拒绝：至少 +4
# 2026-11-04 晚：**按天的额度全部取消**。原来剧情每天 5 次大额、纯聊天按
# 「当天第几次」递减（3/2/1/1 之后每 3 轮 +1），造成的实际效果是「今天补不完，
# 明天再来」——用户拍板去掉：「没有人喜欢一个限制你 24 小时的游戏」。
# 现在聊天和剧情同权，每轮按模型给的 delta 走，只留 ROUND_CAP 兜底。
# 想再调节奏就改 ROUND_CAP，不要再往回合数上按天加闸。
DOWN_CONFIRM = 2        # 降档要连续 N 轮确认（防阈值边缘反复横跳）
HIST_KEEP = 8           # 每条线留最近 N 条变化记录（给「好感」卡片看）

MODE_RAID = "raid"
MODE_FREE = "free"

# 结局 key → 触发线
# 2026-11-04 晚：`graduated`（毕业）退休。它原来的语义是「好感触顶 = 故事收场」，
# 但用户实测 20 轮就到、到了反而没得玩。现在 50 只是里程碑（`MILESTONE_TOGETHER`），
# 不锁数值；100 到顶也不收场。只剩「进局子」这一条真结局。
ENDING_JAIL = "jail"
# 里程碑（不是结局）：到点触发一次，记在 rec["milestone"] 里，回头不再重复。
MILESTONE_TOGETHER = "together"

# 「再给我一次机会」（2026-11-04 用户定的）：进局子之后能真的重来一次，
# 但每人只给 MERCY_MAX 次，**按每条角色线各算**。
# 存在的理由不是宽容，是防人跑：只给「清空存档」的话，玩家在进局子那一刻
# 会以为存档要没了，索性不玩了。用完就只剩自由模式（封存）和重新开始。
MERCY_MAX = 3

# ── 默认配置（config 文件缺失/坏掉时的兜底；prompt 留空 = 该档只注入档位名）──
DEFAULT_CONFIG = {
    "min": MIN_V, "max": MAX_V, "initial": INITIAL_V,
    "tiers": [
        {"key": "devoted", "min": 75, "name": "交给你了",  "name_soft": "认准你了",
         "prompt": ""},
        {"key": "lover",   "min": 50, "name": "在一起了",  "name_soft": "心里有你",
         "prompt": ""},
        {"key": "full",   "min": 40,  "name": "随便凿",   "prompt": ""},
        {"key": "care",   "min": 30,  "name": "凿+关心",  "prompt": "",
         "aftercare": True},
        {"key": "start",  "min": 20,  "name": "开始凿",   "prompt": ""},
        {"key": "touch",  "min": 10,  "name": "肢体接触", "prompt": ""},
        {"key": "normal", "min": 0,   "name": "正常关系", "prompt": None},
        {"key": "miffed", "min": -10, "name": "小反感",   "prompt": ""},
        {"key": "cold",   "min": -20, "name": "爱答不理", "prompt": ""},
        # 负分两档（2026-11-04 改）：原来叫「强制爱」「堕落模式」，名字和文案
        # 都是「扭曲占有 / 自我毁掉」，等于告诉模型这时候可以更进一步——可
        # 机制上负分区间 value >= guard - 冲动//5 永远不成立（guard 最低 15），
        # 她根本接不住，文案和判定当场打架。这两档的真实含义是**赎罪期**：
        # 她在算账、在考他，身体上的靠近一律挡掉。名字改成大白话，让玩家
        # 一眼看懂「还有救，但要先把账还了」。
        {"key": "forced", "min": -30, "name": "在等你认错", "prompt": ""},
        {"key": "fallen", "min": -50, "name": "随时会走",   "prompt": ""},
    ],
    "endings": {
        "jail": {"at": -50, "name": "进局子", "prompt": ""},
    },
    # 里程碑兜底：config 缺了也不会因为「找不到 together 的文案」而崩
    "milestones": {
        "together": {"at": 50, "name": "在一起", "prompt": ""},
    },
    # 冲动档位兜底（2026-11-04 深夜改版）：五档，词义从「心里乱」改成
    # **「想不想做」**。旧的四档（平静/有点乱/很乱/不设防）描述的是心绪，
    # 玩家看不出「她现在能不能推到」，也看不出离门槛还差多少。
    "arousal_levels": [
        {"key": "burning", "min": 90, "name": "忍不住了", "short": "她这会儿自己会动手。"},
        {"key": "hot",     "min": 70, "name": "很想",     "short": "她眼神已经不一样了。"},
        {"key": "warm",    "min": 45, "name": "想",       "short": "她在往你这边靠。"},
        {"key": "mild",    "min": 20, "name": "有点想",   "short": "她比刚才近了半步。"},
        {"key": "calm",    "min": 0,  "name": "没什么",   "short": "她跟平时一样。"},
    ],
    # 高潮值兜底（2026-11-04 深夜）：旧名「兴奋度」，五档按**身体信号**排。
    # 旧四档（还没开始/有点发紧/跟着你走/快不行了）描述的是「状态」，
    # 新五档描述的是「到她身上发生到什么程度了」，写文时可以直接照着落笔。
    "orgasm_levels": [
        {"key": "over",   "min": 90, "name": "到了",     "prompt": ""},
        {"key": "edge",   "min": 75, "name": "快要",     "prompt": ""},
        {"key": "rising", "min": 55, "name": "上来了",   "prompt": ""},
        {"key": "awake",  "min": 30, "name": "有反应了", "prompt": ""},
        {"key": "cold",   "min": 0,  "name": "还没起来", "prompt": ""},
    ],
    "orgasm_hints": {
        "start": EXCITE_START, "max": EXCITE_MAX,
        "max_orgasm": ORGASM_MAX, "after": ORGASM_AFTER,
        # 这张表退成**兜底**：正常轮次涨多少由场景 AI 给的 excite 增量决定，
        # 只有当它没给（或给了 0）时才按动作档位记。
        "base": {"foreplay": 12, "hand": 22, "mouth": 28,
                 "enter": 25, "thrust": 32, "intense": 40, "stop": -10},
    },
    # 堕落 / 屈服兜底（2026-11-04 深夜）：五档，和 config 里的词对齐。
    # 堕落**只涨不掉**（soothe 是唯一的口子），屈服会回涨——两根轴的落差
    # 才是这类剧情好看的地方，别把它们的涨跌规则做成一样。
    #
    # ⚠️ `prompt` 这里**必须带正文**，不能像别的兜底表那样留空串。
    # 这三个字读起来像注释，其实是踩出来的：配置坏了的时候，堕落这段
    # 注入会只剩一个档位名（「认了」），模型拿到「认了」三个字不知道该
    # 演成什么样，整根轴等于失效。兜底文案短一点没关系，不能没有。
    "corruption_levels": [
        {"key": "unbroken", "min": 0, "name": "还是她",
         "prompt": "被逼到的时候她会反抗、会骂、会记仇，事后还会哭。"},
        # 只要不是 0，就不能再叫「还是她」（2026-11-06 用户点名）：
        # 数值动了、措辞还停在初始态，玩家会以为没生效。
        {"key": "shifted", "min": 1, "name": "有点变了",
         "prompt": "她嘴上还是原来那套，但有些地方不对了：会停顿、会避开某个词、"
                   "事后会自己坐一会儿。"},
        {"key": "cracked", "min": 25, "name": "开始松",
         "prompt": "嘴上还硬，力气先没了；开始给自己找理由，难受的时间变短。"},
        {"key": "giving", "min": 50, "name": "认了",
         "prompt": "不再每次都推，推两下就放；刻意不去想这是被逼的。"},
        {"key": "sinking", "min": 70, "name": "陷进去",
         "prompt": "开始主动凑近，然后自己被吓到；怕的是发现自己竟然想要。"},
        {"key": "ruined", "min": 90, "name": "回不去了",
         "prompt": "不再解释也不再拦，会自己开口要；最糟的是她不再哭了。"},
    ],
    "submission_levels": [
        {"key": "proud", "min": 0, "name": "不服",
         "prompt": "顶嘴、拖延、阳奉阴违，眼神不躲。"},
        {"key": "softened", "min": 1, "name": "没那么犟",
         "prompt": "还是会顶两句，但顶完会照做；动作里有点不情愿，可是没有真的拦。"},
        {"key": "reluctant", "min": 25, "name": "勉强",
         "prompt": "照做了，但动作里带着不服气。"},
        {"key": "yielding", "min": 50, "name": "让了",
         "prompt": "不争也不主动，让做什么做什么，做完不吭声。"},
        {"key": "trained", "min": 70, "name": "听话",
         "prompt": "会猜你想听什么，先一步把话递上来，做完还等你反应。"},
        {"key": "owned", "min": 90, "name": "认主",
         "prompt": "不用开口她就动了，自己给自己定规矩，还怕做得不够。"},
    ],
    "corrupt_hints": {
        "up": {}, "submit_up": {}, "soothe": -10,
    },
    # 身体进度兜底（2026-11-04 深夜）：名字 = 这一级能做什么。
    # `arousal_gate` 是新增的第二道门槛——见 `_can_cross`。
    "intimacy": {"levels": [
        {"key": "l0", "name": "还没碰过", "gate": 0,  "arousal_gate": 0,  "guard": 50, "prompt": ""},
        {"key": "l1", "name": "能碰到了", "gate": 10, "arousal_gate": 20, "guard": 46, "prompt": ""},
        {"key": "l2", "name": "能抱了",   "gate": 20, "arousal_gate": 35, "guard": 40, "prompt": ""},
        {"key": "l3", "name": "亲过了",   "gate": 30, "arousal_gate": 50, "guard": 34, "prompt": ""},
        {"key": "l4", "name": "碰过了",   "gate": 40, "arousal_gate": 65, "guard": 28, "prompt": ""},
        {"key": "l5", "name": "做过了",   "gate": 50, "arousal_gate": 77, "guard": 20, "prompt": ""},
        {"key": "l6", "name": "要不够",   "gate": 65, "arousal_gate": 88, "guard": 14, "prompt": ""},
    ]},
    # 压迫模式（2026-11-05，用户拍板）：好感低 + 堕落高 + 气氛/身体在动。
    # 这三件事同时成立，才是「她不是愿意的，可她拦不住自己」。
    # 每一档堕落降一次门槛——第一次要堆满气氛，第二次只要一半。
    # 压迫模式（2026-11-05，用户拍板）：好感低 + 堕落高 + 气氛/身体在动。
    # 这三件事同时成立，才是「她不是愿意的，可她拦不住自己」。
    # 每一档堕落降一次门槛——第一次要堆满气氛，第二次只要一半。
    "forced": {
        "_note": "压迫模式的门槛。value 好感上限 / corrupt 堕落下限 / arousal 冲动下限；"
                 "discount 是每跨一个堕落档位，冲动门槛降多少。",
        "value_max": 20,
        "corrupt_min": 45,
        "arousal_min": 30,
        "discount": 12,
        "corrupt_steps": [25, 50, 70, 90],
    },
    # 开发度（2026-11-05，用户拍板）：五个部位，**不设上限，500 当满格**。
    # 涨多少由打分 AI 按「这一轮动作的激烈程度」判，代码只做夹值和敏感系数。
    # 满格（五处都 500）= 身体开发 100%：碰一下就来，她自己都怕。
    "dev": {
        "_note": "step 是单轮单部位上限（防止模型一笔给爆），gain 是体质满格时的敏感倍数。",
        "max": 100,
        "step": 10,
        "gain": 1.5,
        "levels": [
            {"key": "full",   "min": 80, "name": "彻底开发",
             "prompt": "这一处已经被开发透了。轻轻一碰就受不了，光是被看着就会有反应；"
                       "她自己知道，也不再遮掩。"},
            {"key": "wild",   "min": 60, "name": "阈值乱了",
             "prompt": "不用碰到也能起来。看见、听见、想起，都能让她当场软掉；"
                       "她自己都怕这个反应，又挡不住。"},
            {"key": "hooked", "min": 40, "name": "离不开",
             "prompt": "在不相干的场合也会想。看到别人亲近就湿，会自己把身体往你那边送，"
                       "会拉着你的手往那里放，会用外套盖住不想被人看见。"},
            {"key": "wants",  "min": 20, "name": "会要了",
             "prompt": "会自己凑、会开口要这个，说完自己脸红但不收回；被弄到会自己跟着动。"},
            # 只要动过 1 点，就不能再叫「没碰过」（2026-11-06 用户点名）：
            # 数值已经变了，措辞还停在初始态，看着像没生效。
            {"key": "reacts", "min": 1,  "name": "起反应",
             "prompt": "被碰到会突然安静一下，装作没事，呼吸先变；嘴上不认，身体答了。"},
            {"key": "virgin", "min": 0,  "name": "没碰过",
             "prompt": "这里还没被开发过。碰了会躲、会夹、会说是第一次——按她的性格来。"},
        ],
    },
}


def config_path():
    return os.path.join(str(BASE_DIR), "config", "affection_tiers.json")


def load_config():
    """读档位配置。文件缺失或 JSON 坏了就用默认档位（机制不能因配置挂掉）。"""
    try:
        with open(config_path(), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return DEFAULT_CONFIG
    if not isinstance(d, dict) or not isinstance(d.get("tiers"), list):
        return DEFAULT_CONFIG
    return d


def tier_for(value, cfg=None):
    """数值 → 行为档（取 min ≤ value 的最大那一档）。不在区间返回最边缘档。"""
    cfg = cfg or load_config()
    tiers = sorted(cfg.get("tiers") or [], key=lambda t: t.get("min") or 0,
                   reverse=True)
    for t in tiers:
        try:
            lo = int(t.get("min") or 0)
        except (TypeError, ValueError):
            continue
        if value >= lo:
            return t
    return tiers[-1] if tiers else None


def bounds(cfg=None):
    """好感的上下限 `(hi, lo)`。config 可覆盖（越线判定和「退出结局」都用它）。"""
    cfg = cfg or load_config()
    try:
        hi = int(cfg.get("max") if cfg.get("max") is not None else MAX_V)
        lo = int(cfg.get("min") if cfg.get("min") is not None else MIN_V)
    except (TypeError, ValueError):
        hi, lo = MAX_V, MIN_V
    return hi, lo


def ending_for(value, cfg=None):
    """越线判定。**2026-11-04 深夜：结局全部拿掉了，这里恒返回 None。**

    用户拍板：想玩胁迫和半推半就，那两条线必然被判成 `cross=hard`；
    而旧规则是「hard 累计 2 次 → 进局子、数值锁死」，等于在最想玩的那条
    线上装了个只响两次的警报。玩到一半被强制收场，比没有处罚更难受。

    现在越界只有**软后果**：掉羁绊 + 推高堕落（见 `settle` 里那段），
    故事接着走。羁绊跌到下限也不收场——她可以很恨你，戏还能演。

    函数留着不是因为还有别的结局，是因为调用方（`settle` /
    `injection_block` / `tail_line`）和一堆测试都按「可能返回结局 key」
    写的。留着这个口子，以后想加真结局（不是报警那种）不用再把调用链
    改一遍。
    """
    return None


def milestone_for(value, rec, cfg=None):
    """跨过里程碑线时返回它的 key（已经触发过就返回空串）。

    和结局的区别只有一个：**不锁数值**。触发一次、记在 `rec["milestone"]` 里，
    回头不再重复——它的作用是给一段叙事，不是给一个奖状。
    """
    rec = rec if isinstance(rec, dict) else {}
    got = str(rec.get("milestone") or "")
    for key, m in (cfg_milestones(cfg) or {}).items():
        if not isinstance(m, dict):
            continue
        at = m.get("at")
        if at is None:
            continue
        try:
            at = int(at)
        except (TypeError, ValueError):
            continue
        if int(value or 0) >= at and got != key:
            return key
    return ""


def cfg_milestones(cfg=None):
    """里程碑配置表（key → {at, name, prompt}）。去掉注释键。"""
    cfg = cfg or load_config()
    raw = cfg.get("milestones")
    if not isinstance(raw, dict):
        raw = DEFAULT_CONFIG.get("milestones") or {}
    return {k: v for k, v in raw.items()
            if not str(k).startswith("_") and isinstance(v, dict)}


def milestone_cfg(key, cfg=None):
    return cfg_milestones(cfg).get(str(key or "")) or {}


def ending_cfg(key, cfg=None):
    cfg = cfg or load_config()
    return (cfg.get("endings") or {}).get(key) or {}


# ── 距离层级 ──────────────────────────────────────────

def levels_of(cfg=None):
    """六级的配置列表，按 0→5 顺序。配置坏了回退默认表。"""
    cfg = cfg or load_config()
    lst = (cfg.get("intimacy") or {}).get("levels")
    if not isinstance(lst, list) or not lst:
        lst = (DEFAULT_CONFIG.get("intimacy") or {}).get("levels") or []
    return lst


def level_cfg(n, cfg=None):
    """第 n 级（0~5）的配置；越界取边缘。"""
    lst = levels_of(cfg)
    if not lst:
        return {}
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 0
    return lst[max(0, min(len(lst) - 1, n))]


def level_name(n, cfg=None, card=None):
    """这一级在**这张卡**里叫什么。卡片给了 level_names 就用卡片的
    （骨科卡第 1 级可能叫「妹妹」），没给就用通用名。"""
    names = (card or {}).get("level_names") if isinstance(card, dict) else None
    if isinstance(names, list) and 0 <= int(n or 0) < len(names):
        got = str(names[int(n or 0)] or "").strip()
        if got:
            return got
    return str(level_cfg(n, cfg).get("name") or "")


def _intimacy_label(value, g):
    """亲密度那一句人话（QQ 尾行和网页共用，别在两边各写一套）。

    - 负分：只报分——这时候没有「下一档」可言，赎罪期看的是能不能回到 0；
    - 到顶：`42 到顶`；
    - 分数够但没收成：`够了 · 差一步`。**不写数字比**：好感能涨到 50，
      等级却卡在 l1 的 `50/12`，分子比分母大，看着像 bug。这句话在说的是
      「分够了，那场戏还没做成」（升一级要 `beat` + 门槛两个条件），不是卡住；
    - 其余：`21/30 · 还差 9`。
    """
    v = int(value or 0)
    if g.get("maxed"):
        return "%d 到顶" % v
    if v < 0 or not g.get("nextGate"):
        return "%d" % v
    if int(g.get("need") or 0) <= 0:
        return "够了 · 差一步"
    return "%d/%d · 还差 %d" % (v, int(g.get("nextGate") or 0),
                                int(g.get("need") or 0))


def _next_tier_gate(value, cfg=None):
    """关系等级满级之后，用**档位门槛**接着算「下一站」。

    为什么需要它：等级只有 6 档（门槛 0/5/12/20/30/40），好感上限却是 100。
    升到「不分彼此」之后等级不再变，如果这里直接报「到顶」，玩家会以为
    后面没内容了——而 50（在一起了）、75（交给你了）两档恰恰在后面。
    所以满级后把进度交给档位算：45/50 → 55/75 → 85 到顶。
    """
    cfg = cfg or load_config()
    tiers = [t for t in (cfg.get("tiers") or [])
             if isinstance(t, dict) and int(t.get("min") or 0) >= 0]
    tiers.sort(key=lambda x: int(x.get("min") or 0))
    for t in tiers:
        if int(t.get("min") or 0) > int(value or 0):
            return int(t.get("min") or 0), str(t.get("name") or "")
    return 0, ""


def intimacy_gauge(level, value, card=None, cfg=None):
    """亲密度进度：从**这一档的门槛**走到**下一档的门槛**。

    2026-11-04 用户报「只看到档名叫什么，不知道怎么触发后续剧情」——
    档名（家里的人 → 靠得很近）本身在变，但玩家看不出还差多远。这里只报
    事实：这一档的下限、下一档叫什么、还差几分。**升不升还是模型说了算**，
    分数只是门票，`beat`（这轮做成了那件事）照样要过。

    2026-11-04 晚：上限抬到 100 之后，等级满级（不分彼此）**不等于到顶**——
    50 / 75 两个档位还在后面。所以满级时改用档位门槛计算，见 `_next_tier_gate`。

    返回 dict：
        gate      这一档的门槛 = 档内进度的起点
        nextGate  下一档门槛；真的到顶时等于 gate
        nextName  下一档叫什么；到顶时空串
        need      还差几分到下一档（分数已够 / 到顶时为 0）
        pct       档内进度 0~100（低于本档门槛时压到 0，到顶 100）
        maxed     已经到顶
        label     给人看的一句，见 `_intimacy_label`
    """
    cfg = cfg or load_config()
    try:
        lv = int(level or 0)
    except (TypeError, ValueError):
        lv = 0
    lv = max(0, min(LEVEL_MAX, lv))
    gate = int(level_cfg(lv, cfg).get("gate") or 0)
    try:
        v = int(value or 0)
    except (TypeError, ValueError):
        v = 0

    if lv >= LEVEL_MAX:
        # 等级满级：下一站改由档位给。档位也没了，才算真的到顶。
        ngate, nname = _next_tier_gate(v, cfg)
        if not ngate:
            g = {"gate": gate, "nextGate": gate, "nextName": "",
                 "need": 0, "pct": 100, "maxed": True}
            g["label"] = _intimacy_label(v, g)
            return g
        # 档内起点 = 当前所在档位的门槛（比等级门槛更贴），没有就用等级门槛
        cur = 0
        for t in (cfg.get("tiers") or []):
            if isinstance(t, dict) and int(t.get("min") or 0) >= 0 \
                    and int(t.get("min") or 0) <= v:
                cur = max(cur, int(t.get("min") or 0))
        span = max(1, ngate - cur)
        pct = int(round((v - cur) * 100.0 / span))
        g = {"gate": cur, "nextGate": ngate, "nextName": nname,
             "need": max(0, ngate - v),
             "pct": max(0, min(100, pct)), "maxed": False}
        g["label"] = _intimacy_label(v, g)
        return g

    ngate = int(level_cfg(lv + 1, cfg).get("gate") or 0)
    span = max(1, ngate - gate)          # 配置被改成同级门槛也别除零
    pct = int(round((v - gate) * 100.0 / span))
    g = {"gate": gate, "nextGate": ngate,
         "nextName": level_name(lv + 1, cfg, card),
         "need": max(0, ngate - v),
         "pct": max(0, min(100, pct)), "maxed": False}
    g["label"] = _intimacy_label(v, g)
    return g


# ── 冲动档位（2026-11-04）─────────────────────────────

def arousal_levels(cfg=None):
    """冲动四档配置，按 min 从高到低。配置坏了回退默认表。"""
    cfg = cfg or load_config()
    lst = cfg.get("arousal_levels")
    if not isinstance(lst, list) or not lst:
        lst = DEFAULT_CONFIG.get("arousal_levels") or []
    return sorted(lst, key=lambda x: int(x.get("min") or 0), reverse=True)


def arousal_level(v, cfg=None):
    """冲动值 → 它落在哪一档（返回整条配置）。"""
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    v = max(0, min(AROUSAL_MAX, v))
    for l in arousal_levels(cfg):
        if v >= int(l.get("min") or 0):
            return l
    return {}


def arousal_name(v, cfg=None):
    """冲动值 → 给玩家看的那个词（没什么 / 有点想 / 想 / 很想 / 忍不住了）。

    2026-11-04 深夜改语义：这五个词说的都是**「她想不想做」**，不是心绪。
    旧版（平静/有点乱/很乱/不设防）玩家看不出离门槛还差多少，也不知道
    「不设防」是能推还是不能推。
    """
    return str(arousal_level(v, cfg).get("name") or "")


# ── 高潮值档位（2026-11-04 深夜，原「兴奋度」）──────────
# 和冲动分工：冲动 = 她**想不想**（持续性气氛，决定接不接得住）；
# 高潮值 = 她**到哪了**（只在场景内，决定这一拍怎么写）。
# 五档全是身体信号（还没起来 / 有反应了 / 上来了 / 快要 / 到了），
# 写文时可以直接照着落笔，不需要再翻译一层。

def orgasm_levels(cfg=None):
    """高潮值五档，按 min 从高到低。配置坏了回退默认表。"""
    cfg = cfg or load_config()
    lst = cfg.get("orgasm_levels")
    if not isinstance(lst, list) or not lst:
        lst = DEFAULT_CONFIG.get("orgasm_levels") or []
    return sorted(lst, key=lambda x: int(x.get("min") or 0), reverse=True)


def orgasm_level(v, cfg=None):
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    v = max(0, min(EXCITE_MAX, v))
    for l in orgasm_levels(cfg):
        if v >= int(l.get("min") or 0):
            return l
    return {}


def orgasm_name(v, cfg=None):
    """高潮值 → 给玩家看的词。0 时返回空串（没在进行，不占一行）。"""
    try:
        if int(v or 0) <= 0:
            return ""
    except (TypeError, ValueError):
        return ""
    return str(orgasm_level(v, cfg).get("name") or "")


# 旧名兼容：老代码和老测试还在叫 excite_*，指向同一套实现
excite_levels = orgasm_levels
excite_level = orgasm_level
excite_name = orgasm_name


# ── 动态状态规则（2026-11-06）────────────────────────────
# 冲动 / 高潮是**这一轮的气氛**，不是长期人设：同样的她，冲动 10 和 95
# 会做出完全不同的举动。长期轴（好感/堕落/屈服）已经有各自的长文案，
# 这里补的是「这一刻到什么档、她这一拍会怎么动」的临时规则。
#
# 三条来源：冲动档、高潮档、以及两条组合（combo key = 冲动key+高潮key）。
# 文案放在 config 的 `dynamic_rules` 里，用户可改；缺了回退这张表。
DYNAMIC_RULES = {
    "arousal": {
        "calm": "跟平时一样，不会往那方面想。你靠近她不躲，但她不主动；"
                "注意力在别的事上。",
        "mild": "比平时近了半步。会多看你两眼、找话说；被碰到会顿一下，"
                "但不承认。她不先开口，等你给台阶。",
        "warm": "开始往你这边靠。会找借口碰你——递东西、整理你的衣领、"
                "走得更近；话里有话，在等你的信号。你给明确回应，她就接。",
        "hot": "眼神不一样了，呼吸变浅，坐不住。会主动靠近、暗示、问"
               "「什么时候走」；嘴上还硬，身体已经朝你。她可能先开口，"
               "也可能等你一句话——你一给回应她就不推。",
        "burning": "已经忍不住了，不再等。会主动开口、主动靠近、找机会把你带走。"
                   "在外面或有旁人时：压着声音、拉你衣角、说「我们回去」，"
                   "不会当众做到最后，但会想办法制造独处。被拒绝会恼、会委屈，"
                   "不会退很远。",
    },
    "orgasm": {
        "cold": "身体还没跟上。嘴上可能说到，身上还是干、紧、躲；"
                "表情是忍耐或走神，不是享受。",
        "awake": "身体先答了。耳根发热、呼吸变浅、衣料底下先有反应；"
                 "她想藏，眼神躲、嘴唇抿住。情绪是慌和羞。",
        "rising": "理智只剩薄薄一层。声音拔高又压回去，手在找东西抓；"
                  "嘴上说「等一下」「不行」，实际是「别停」。眼眶开始湿。",
        "edge": "在临界上。求饶的话出来了，腿自己缠、腰自己往上顶，声音碎；"
                "会突然安静或发抖。情绪是急、怕、又想要。",
        "over": "刚到了。呼吸停住、身体一下一下地收、眼神失焦，说不出完整的话。"
                "情绪是空白、羞、想贴着你不放。余韵至少留两行，不能立刻接着推。",
    },
    "combo": {
        "burning+edge": "她自己动手或直接求，声音压不住；场合不允许就拉你走，"
                        "压着声音说「现在」。不要让她还端着。",
        "burning+over": "刚到了一次还想要，主动缠上来；但身体还敏感，碰一下就抖。"
                        "写「要不够」和「受不住」同时存在。",
        "hot+rising": "嘴还硬，身体已经跟上了，差一步就主动。你一碰她就软，"
                      "嘴上还「别」，但不会真躲。",
        "warm+cold": "想，但身体还没起来：会害羞、找台阶、怕自己不够湿。"
                     "需要前戏和耐心，别写成冷淡。",
        "hot+cold": "很想要，身体却不配合：会急、会恼、会怀疑自己；"
                    "手先动，身体慢半拍。别写成「她不想要」。",
        "calm+over": "身体到了，心没在场：可能麻木、走神、事后更空。"
                     "只在她本来就不太情愿的线上用。",
    },
    # 单场第 N 次高潮之后（2026-11-06）：次数越多越累、越敏感，
    # 不是每次都从「刚到了」重来一遍。
    "count": {
        "1": "第一次刚过去：还在余韵里，身体敏感、喘不上气；"
             "她可能不肯承认自己到了。",
        "2": "第二次之后：比第一次更快也更敏感，她开始有点怕自己；"
             "嘴上说「不要了」，身体还没退。",
        "3": "第三次之后：开始累了，声音哑、腿软，求你别太快；"
             "但身体还跟着，没到真拒绝。",
        "4": "第四次之后：明显过载，碰一下都抖，眼神散；"
             "会求你停，或者说不出完整的句子。",
        "5": "第五次之后：到极限了，几乎说不出话，只剩喘和眼泪；"
             "之后瘫软，短时间不能再要。",
    },
}


def dynamic_rules(cfg=None):
    """取动态规则表；config 里有就用（可覆盖键），缺的用默认表。"""
    cfg = cfg or load_config()
    cfg_rules = cfg.get("dynamic_rules") if isinstance(cfg, dict) else None
    if not isinstance(cfg_rules, dict):
        cfg_rules = {}
    out = {}
    for axis in ("arousal", "orgasm", "combo", "count"):
        merged = dict(DYNAMIC_RULES.get(axis) or {})
        got = cfg_rules.get(axis)
        if isinstance(got, dict):
            for key, txt in got.items():
                if str(key).startswith("_"):
                    continue
                if isinstance(txt, str) and txt.strip():
                    merged[str(key)] = txt.strip()
        out[axis] = merged
    return out


def dynamic_state(res, cfg=None):
    """这一轮的冲动/高潮档位，给导演层和主角注入共用。"""
    if not isinstance(res, dict):
        return {}
    ar = int(res.get("arousal") or 0)
    ex = int(res.get("excite") or 0)
    su = int(res.get("submit") or 0)
    cnt = int(res.get("orgasms") or 0)
    al = arousal_level(ar, cfg) or {}
    ol = orgasm_level(ex, cfg) or {}
    sl = submit_level(su, cfg) or {}
    akey = str(al.get("key") or "")
    okey = str(ol.get("key") or "")
    in_scene = bool(res.get("in_scene")) or ex > 0
    combo = ("%s+%s" % (akey, okey)) if (akey and okey and in_scene) else ""
    return {"arousal": ar, "arousalKey": akey, "arousalName": str(al.get("name") or ""),
            "excite": ex, "exciteKey": okey, "exciteName": str(ol.get("name") or ""),
            "submit": su, "submitKey": str(sl.get("key") or ""),
            "submitName": str(sl.get("name") or ""),
            "submitPrompt": str(sl.get("prompt") or ""),
            "orgasms": cnt,
            "inScene": in_scene, "comboKey": combo}


def dynamic_block(res, cfg=None):
    """导演/演员层这一轮的临时行为规则（冲动 + 高潮 + 组合）。

    只在攻略模式、且至少有一档成立时返回；空串表示这一轮不需要额外规则。
    """
    if not isinstance(res, dict) or not res.get("active"):
        return ""
    if res.get("schema") == V2_SCHEMA:
        return ""          # v2 没有冲动/高潮那套临时行为规则
    st = dynamic_state(res, cfg)
    rules = dynamic_rules(cfg)
    lines = []
    if st["arousal"] >= 20:
        txt = rules["arousal"].get(st["arousalKey"])
        if txt:
            lines.append("- 冲动：%s（%d/100）——%s"
                         % (st["arousalName"] or st["arousalKey"],
                            st["arousal"], txt))
    if st["inScene"]:
        txt = rules["orgasm"].get(st["exciteKey"])
        if txt:
            lines.append("- 高潮值：%s（%d/100）——%s"
                         % (st["exciteName"] or st["exciteKey"],
                            st["excite"], txt))
        cnt = st["orgasms"]
        if cnt >= 1:
            txt = rules["count"].get(str(cnt))
            if txt:
                lines.append("- 这一场已经到第 %d 次：%s" % (cnt, txt))
    combo = st["comboKey"]
    if combo and rules["combo"].get(combo):
        lines.append("- 两条一起：%s" % rules["combo"][combo])
    # 屈服（2026-11-06）：常驻轴，但演员层一直没拿到；这里补上她此刻听不听话。
    if st["submit"] >= 25 and st["submitPrompt"]:
        lines.append("- 她此刻服不服：%s（%d/100）——%s"
                     % (st["submitName"] or st["submitKey"],
                        st["submit"], st["submitPrompt"]))
    if not lines:
        return ""
    return ("## 她此刻的临时状态（只在这一轮有效，不是人设）\n\n"
            + "\n".join(lines)
            + "\n\n（数值变了，规则就跟着变；下一轮按新数值重新判。）")


def dynamic_brief(res, cfg=None):
    """给第一段导演 AI 看的短版：档位名 + 行为，让它判 lead 时不瞎猜。"""
    st = dynamic_state(res, cfg)
    rules = dynamic_rules(cfg)
    parts = []
    if st.get("arousal", 0) >= 20:
        txt = rules["arousal"].get(st["arousalKey"])
        if txt:
            parts.append("冲动 %d/100（%s）：%s"
                         % (st["arousal"], st["arousalName"], txt))
    if st.get("inScene"):
        txt = rules["orgasm"].get(st["exciteKey"])
        if txt:
            parts.append("高潮 %d/100（%s）：%s"
                         % (st["excite"], st["exciteName"], txt))
        cnt = int(st.get("orgasms") or 0)
        if cnt >= 1:
            txt = rules["count"].get(str(cnt))
            if txt:
                parts.append("这一场第 %d 次：%s" % (cnt, txt))
    combo = st.get("comboKey") or ""
    if combo and rules["combo"].get(combo):
        parts.append("两条一起：%s" % rules["combo"][combo])
    return "\n".join(parts)


def orgasm_hints(cfg=None):
    """高潮值的记账参数：起步值、上限、单场次数、余韵值、空闲回落、动作档基数。"""
    cfg = cfg or load_config()
    raw = cfg.get("orgasm_hints")
    if not isinstance(raw, dict):
        raw = DEFAULT_CONFIG.get("orgasm_hints") or {}
    base = raw.get("base")
    base = base if isinstance(base, dict) else {}
    return {
        "start": int(raw.get("start") or EXCITE_START),
        "max": int(raw.get("max") or EXCITE_MAX),
        "max_orgasm": int(raw.get("max_orgasm") or ORGASM_MAX),
        "after": int(raw.get("after") if raw.get("after") is not None
                     else ORGASM_AFTER),
        # 中断后的自然回落（2026-11-05）：AI 没给负增量时按这个数往下走。
        "idle_decay": int(raw.get("idle_decay") if raw.get("idle_decay") is not None
                          else ORGASM_IDLE_DECAY),
        "base": {str(k): int(v) for k, v in base.items()},
        # 单轮涨幅上限（2026-12-02）：敏感系数最高 2.05，会把「亲吻 +5」放大成
        # +10、把「冲刺 +24」放大成 +49 —— 表现就是几轮亲密动作直接顶满，
        # 正文还没有铺垫，弹窗先到了。封一刀，谁都别一轮涨过 24。
        "step_max": int(raw.get("step_max") or ORGASM_STEP_MAX),
    }


# 动作档位的别名表：模型可能回 act/motion/action 等几种写法，统一成
# 配置里 `base` 的 key。认不出来的按 foreplay 记（宁可少给，别给多）。
_ACT_ALIAS = {
    "foreplay": "foreplay", "前戏": "foreplay", "touch": "foreplay",
    "hand": "hand", "finger": "hand", "手指": "hand",
    "mouth": "mouth", "oral": "mouth", "嘴": "mouth", "口": "mouth",
    "enter": "enter", "insert": "enter", "进入": "enter",
    "thrust": "thrust", "抽送": "thrust", "piston": "thrust",
    "intense": "intense", "hard": "intense", "加重": "intense", "冲刺": "intense",
    "stop": "stop", "pause": "stop", "停": "stop", "中断": "stop",
}


def act_base(act, cfg=None):
    """这一轮**动作档位** → 高潮值基数。

    2026-11-04 深夜改法：以前是模型自己给 `excite` 增量（-40~+40），它想给
    多少给多少——换个模型、降一次智，曲线就全歪了。现在模型只判「这一轮
    在干什么」，涨多少由这张表说了算。
    """
    h = orgasm_hints(cfg)
    key = _ACT_ALIAS.get(str(act or "").strip().lower(), "foreplay")
    d = int(h["base"].get(key) or h["base"].get("foreplay") or 12)
    return key, d


# ── 堕落 / 屈服（2026-11-04 深夜，用户加的第五、第六根轴）──────
# 和羁绊的分工：
#   羁绊（value）   「她心里怎么看你」——会涨会跌，正常交流就能涨。
#   堕落（corrupt） 「她变成了什么样」——**只涨不掉**（除了主动安抚），
#                    越界、被拒后继续、事后不管她，都会推高。
#   屈服（submit）  「她此刻听不听话」——会掉，压一压就降下来。
#
# 为什么要有这两根：拿掉「进局子」之后，越界如果只是掉羁绊，那惩罚太软、
# 而且掉到 -50 就没戏可掉了。堕落值给了越界一个**不会饱和、也不会锁死**
# 的去处——账记在她身上，不在数字上。她可以很恨你（羁绊低），同时身体
# 已经完全驯服（堕落高）。这个落差就是这类剧情最有张力的地方。
CORRUPT_MAX = 100
SUBMIT_MAX = 100


def corrupt_levels(cfg=None):
    """堕落五档，按 min 从高到低。配置坏了回退默认表。"""
    cfg = cfg or load_config()
    lst = cfg.get("corruption_levels")
    if not isinstance(lst, list) or not lst:
        lst = DEFAULT_CONFIG.get("corruption_levels") or []
    return sorted(lst, key=lambda x: int(x.get("min") or 0), reverse=True)


def corrupt_level(v, cfg=None):
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    v = max(0, min(CORRUPT_MAX, v))
    for l in corrupt_levels(cfg):
        if v >= int(l.get("min") or 0):
            return l
    return {}


def corrupt_name(v, cfg=None):
    """堕落 → 词。0 时是「还是她」，不是空串——这根轴一直在，只是没动。"""
    return str(corrupt_level(v, cfg).get("name") or "")


def submit_levels(cfg=None):
    """屈服五档，按 min 从高到低。配置坏了回退默认表。"""
    cfg = cfg or load_config()
    lst = cfg.get("submission_levels")
    if not isinstance(lst, list) or not lst:
        lst = DEFAULT_CONFIG.get("submission_levels") or []
    return sorted(lst, key=lambda x: int(x.get("min") or 0), reverse=True)


def submit_level(v, cfg=None):
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    v = max(0, min(SUBMIT_MAX, v))
    for l in submit_levels(cfg):
        if v >= int(l.get("min") or 0):
            return l
    return {}


def submit_name(v, cfg=None):
    return str(submit_level(v, cfg).get("name") or "")


# ── 开发度（2026-11-05，用户加的第七组轴）─────────────────
#
# 用户原话：「把明面上的性器官都展示出来——嘴巴、乳头、小穴、肛门、身体，
# 编剧 AI 根据玩家动作的激烈程度去加，不设上限，500 当满格」。
#
# 和另外几根轴的分工：
#   羁绊   「她心里怎么看你」——双向
#   堕落   「她被怎么对待过」——只涨不掉
#   屈服   「她此刻听不听话」——会掉
#   开发度 「她身体被开发成什么样」——**只涨不掉、无上限**
#
# 为什么单列一组：堕落在讲「她愿不愿意」，开发度在讲「她身体现在是什么
# 状态」。她可以对你有 0 点好感、并且体质已经开发到 80——那正是压迫模式
# 最吃的一套数值（见 `is_forced`）。这两件事分开记，戏才写得出来。
#
# 数值用途有两处：
#   1. 敏感系数——同一个动作，开发度高的涨得更多（见 `sensitivity`）；
#   2. 编剧 AI 的勾子——单处过 `DEV_HOOK_AT` 她会在**无关的日常场景**里
#      自己发作（公交车、饭桌、看到别人牵手就湿）。这才是攻略模式压过
#      自由模式的地方。
#
# **2026-11-06 改版**：满值从 500 收到 100，五处各 0~100，每 20 一档
# （20/40/60/80/100）。旧的 `body`（身体其他部位）改名 `skin`（肌肤），
# 变成「摸皮肤、亲脖子、抚背」这一路；旧存档在 `_migrate` 里按 5:1 换算。
# 「身体/体质」不再是一个可独立增长的部位，而是**由这五处派生**——
# 见 `body_dev()`。这样某处刷满之后继续刷它，体质不会跟着虚高。
DEV_MAX = 100
DEV_KEYS = ("mouth", "nipple", "pussy", "anus", "skin")
DEV_LABELS = {"mouth": "嘴巴", "nipple": "乳头", "pussy": "小穴",
              "anus": "肛门", "skin": "肌肤"}
# 体质 = 五处加权。权重和为 1，所以体质也落在 0~100。
# 入口给最高权重：它才是「身体被开发成什么样」的主信号；肌肤最低，
# 因为摸一摸的成本远低于真的进去。
DEV_WEIGHTS = {"pussy": 0.30, "anus": 0.20, "mouth": 0.20,
               "nipple": 0.15, "skin": 0.15}
# 单处到这个值，编剧就可以在场景外给她「身体先反应」的勾子。
DEV_HOOK_AT = 40
_DEV_ALIAS = {
    "mouth": "mouth", "嘴": "mouth", "嘴巴": "mouth", "口": "mouth",
    "oral": "mouth",
    "nipple": "nipple", "乳头": "nipple", "胸": "nipple", "breast": "nipple",
    "pussy": "pussy", "小穴": "pussy", "穴": "pussy", "阴道": "pussy",
    "vagina": "pussy",
    "anus": "anus", "肛门": "anus", "后穴": "anus", "anal": "anus",
    "skin": "skin", "肌肤": "skin", "皮肤": "skin", "身体": "skin",
    "body": "skin",
}


def dev_cfg(cfg=None):
    """开发度的配置：满值、单轮上限、五档阈值、敏感系数曲线。"""
    cfg = cfg or load_config()
    raw = cfg.get("dev")
    if not isinstance(raw, dict):
        raw = DEFAULT_CONFIG.get("dev") or {}

    def _i(k, dv):
        try:
            return int(raw.get(k, dv))
        except (TypeError, ValueError):
            return dv

    levels = raw.get("levels")
    if not isinstance(levels, list) or not levels:
        levels = (DEFAULT_CONFIG.get("dev") or {}).get("levels") or []
    return {"max": _i("max", DEV_MAX),
            "step": _i("step", 25),
            "gain": float(raw.get("gain") or 1.5),
            "levels": levels}


def dev_blank():
    return {k: 0 for k in DEV_KEYS}


def norm_dev(v):
    """把模型给的 `dev` 增量洗成五部位字典。中文键、英文键都认。"""
    out = dev_blank()
    if isinstance(v, (int, float)):
        # 只给一个数：当成「这一轮整体在推进」，平均分到五个部位。
        try:
            n = int(v)
        except (TypeError, ValueError):
            n = 0
        if n:
            for k in DEV_KEYS:
                out[k] = n
        return out
    if not isinstance(v, dict):
        return out
    for key, val in v.items():
        k = _DEV_ALIAS.get(str(key or "").strip().lower())
        if not k:
            continue
        try:
            out[k] = int(val or 0)
        except (TypeError, ValueError):
            out[k] = 0
    return out


def dev_levels(cfg=None):
    """开发度五档，按 min 从高到低。"""
    return sorted(dev_cfg(cfg)["levels"],
                  key=lambda x: int(x.get("min") or 0), reverse=True)


def dev_level(v, cfg=None):
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    v = max(0, v)
    for l in dev_levels(cfg):
        if v >= int(l.get("min") or 0):
            return l
    return {}


def dev_name(v, cfg=None):
    """开发度 → 词。0 时是「没碰过」，不是空串——这根轴一直在。"""
    try:
        cur = int(v or 0)
    except (TypeError, ValueError):
        cur = 0
    if cur <= 0:
        return DEV_LABELS.get("virgin", "没碰过")
    levels = sorted(dev_levels(cfg), key=lambda x: int(x.get("min") or 0))
    # 语料里 500 是最高一档的最低线；刚好 500 时也要算「开发满了」。
    for lo, name in [(int(l.get("min") or 0), str(l.get("name") or ""))
                     for l in levels]:
        if cur == lo:
            return name
    return str(dev_level(cur, cfg).get("name") or "")


def dev_stage(v, cfg=None):
    """跨过了几道门槛（0~5）。0 分 = 0，20 = 1，100 = 5。

    注意和 `dev_level()` 的差别：`dev_level()` 返回**档位本身**（含 0 分
    那档「没碰过」），这里返回**跨过几道**。接入方要「第几档」用前者，
    要「跨过几次」用后者。两者正好差一，别混。
    """
    return sum(1 for l in dev_levels(cfg)
               if int(l.get("min") or 0) > 0 and int(v or 0) >= int(l.get("min") or 0))


def body_dev(dev, cfg=None):
    """**体质**：五处按权重折出来的总分（0~100）。

    用户原话：「身体应该是前面几个的一个系数的一个累加……这样如果我们
    把某一个嘴巴开发到 100%，继续开发嘴巴，整个身体数值并不会继续增长。」
    所以体质**不存储**，每次由五处现算——某一处刷满之后继续刷它，
    体质不会跟着虚高，必须去开发别处才推得动。
    """
    dev = dev if isinstance(dev, dict) else {}
    dc = dev_cfg(cfg)
    total = 0.0
    for k in DEV_KEYS:
        try:
            v = int(dev.get(k) or 0)
        except (TypeError, ValueError):
            v = 0
        total += max(0, min(dc["max"], v)) * DEV_WEIGHTS.get(k, 0)
    return int(round(total))


def dev_total(dev):
    """五处原始值之和（0~500）。面板只拿它算「有没有动过」，不拿它当体质。"""
    dev = dev if isinstance(dev, dict) else {}
    return sum(max(0, int(dev.get(k) or 0)) for k in DEV_KEYS)


def sensitivity(dev, spot=None, cfg=None):
    """敏感系数：1.0（没开发过）→ 1 + gain（体质满格 2.5）。

    `spot` 给了就只看那一处；没给就看**体质**（五处加权）。
    用体质而不是「最高的那一处」，是为了让「只刷小穴」不能一路推到满：
    想更敏感得把别处也开发起来。
    """
    dc = dev_cfg(cfg)
    dev = dev if isinstance(dev, dict) else {}
    if spot and spot in DEV_KEYS:
        try:
            v = int(dev.get(spot) or 0)
        except (TypeError, ValueError):
            v = 0
    else:
        v = body_dev(dev, cfg)
    v = max(0, min(dc["max"], v))
    return 1.0 + (v / float(dc["max"])) * dc["gain"]


def after_value(dev, cfg=None):
    """高潮之后的回落值。体质越高，她越缓不下来。

    固定 55 在高体质下会自相矛盾：明明「离不开」，做完却能安稳缓上半天。
    体质满格时回到 75——还是能接着要，只是没到临界。
    """
    h = orgasm_hints(cfg)
    dc = dev_cfg(cfg)
    top = body_dev(dev, cfg)
    add = int(round(min(top, dc["max"]) / float(dc["max"]) * 20))
    return min(h["max"] - 10, h["after"] + add)


def dev_all_full(dev, cfg=None):
    """五处是不是全部满格。满格 = 体质 100% = 一碰就溃。"""
    dc = dev_cfg(cfg)
    dev = dev if isinstance(dev, dict) else {}
    return all(int(dev.get(k) or 0) >= dc["max"] for k in DEV_KEYS)


def dev_text(dev, cfg=None):
    """五处开发度 + 体质，拼成一行给**编剧 AI** 看的文本。

    编剧要的是「她身体现在是什么状态」，不是进度条。所以这里给的是
    「嘴巴 30（会要了）／小穴 78（离不开）……体质 52」，它据此判勾子。
    """
    dev = dev if isinstance(dev, dict) else {}
    parts = []
    for k in DEV_KEYS:
        try:
            v = max(0, int(dev.get(k) or 0))
        except (TypeError, ValueError):
            v = 0
        if v <= 0:
            continue
        parts.append("%s %d（%s）" % (DEV_LABELS.get(k, k), v, dev_name(v, cfg)))
    body = body_dev(dev, cfg)
    if not parts:
        return "（五处都还没被开发过，体质 0）"
    return "／".join(parts) + "；体质 %d（%s）" % (body, dev_name(body, cfg))


def dev_top(dev, cfg=None):
    """五项里最高的那一处：`(key, 值, 档名)`。勾子靠它判「哪一处最敏感」。"""
    dev = dev if isinstance(dev, dict) else {}
    k = max(DEV_KEYS, key=lambda x: int(dev.get(x) or 0))
    v = max(0, int(dev.get(k) or 0))
    return k, v, dev_name(v, cfg)


def dev_hook_ready(dev, cfg=None):
    """这一轮编剧**可以**给一个「身体先失控」的勾子：最高一处到 60 以上。

    60 是「离不开」那一档的起点——过了这条线，她才会在跟性无关的场合
    自己发作。低于它硬给，就成了「明明还没被开发多少，怎么就饥渴到在
    公交车上拉你的手」——数值和剧情对不上。
    """
    _k, v, _n = dev_top(dev, cfg)
    return v >= DEV_HOOK_AT


# 戒备的模糊档（2026-11-05）。**刻意不给配置文件**：这四档是给玩家和模型看的
# 态度描述，不是数值曲线——没有「调参」需求，硬编码反而防止配置写飞。
# 玩家侧只露档名（犯嘀咕/起疑/戒备），露数字会变成「刷警戒-消警戒」的循环。
SUSPICION_BANDS = ((30, "戒备"), (20, "起疑"), (10, "犯嘀咕"), (0, "坦然"))


def suspicion_name(v, cfg=None):
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    v = max(0, min(SUSPICION_MAX, v))
    for lo, name in SUSPICION_BANDS:
        if v >= lo:
            return name
    return "坦然"


def corrupt_hints(cfg=None):
    """堕落/屈服的记账参数。配置缺失时回退默认表，机制不能因缺配置停摆。"""
    cfg = cfg or load_config()
    raw = cfg.get("corrupt_hints")
    if not isinstance(raw, dict):
        raw = DEFAULT_CONFIG.get("corrupt_hints") or {}

    def _num(d, k, dv):
        try:
            return int((d or {}).get(k, dv))
        except (TypeError, ValueError):
            return dv

    up = raw.get("up") if isinstance(raw.get("up"), dict) else {}
    sub = raw.get("submit_up") if isinstance(raw.get("submit_up"), dict) else {}
    return {"up": {str(k): _num(up, k, 0) for k in up},
            "submit_up": {str(k): _num(sub, k, 0) for k in sub},
            "soothe": _num(raw, "soothe", -10)}


def card_start(card):

    """角色卡给的起点：`{value, level, arousal}`。

    没配就从 0 / 第 0 级 / 冲动 0 开始。

    `start_arousal`（2026-11-05）是给「她一开始就已经很想」的卡用的——
    痴情师尊那种「冲你已经到顶、只是不想跟你谈感情」的开局，用默认的 0
    就演不出来：模型看到她冲动 0，会按「还没起来」写，和卡面自相矛盾。
    只影响**新建**这条线的那一刻，之后照常按每轮结算涨落。
    """
    card = card if isinstance(card, dict) else {}
    try:
        lv = int(card.get("start_level") or 0)
    except (TypeError, ValueError):
        lv = 0
    lv = max(0, min(LEVEL_MAX, lv))
    gate = int(level_cfg(lv).get("gate") or 0)
    try:
        val = int(card.get("start_value"))
    except (TypeError, ValueError):
        val = gate          # 没给分数：正好卡在这一级的门槛上
    try:
        aro = int(card.get("start_arousal") or 0)
    except (TypeError, ValueError):
        aro = 0
    return {"value": max(MIN_V, min(MAX_V, val)), "level": lv,
            "arousal": max(0, min(AROUSAL_MAX, aro))}


def _blank(line_key="", value=None, schema=1):
    """新建一份攻略记录。

    起点**不是**固定的 0：先看角色卡有没有配 `start_level` / `start_value`。
    骨科卡可以一上来就是「妹妹」（第 2 级），不用从陌生人爬。

    `schema` 默认 1（v1）：直接调这个函数的地方（测试、老线补建、v1 调用链）
    一律按老标尺。是不是新存档由 `_ensure()` 判——只有它看得到这条线
    有没有聊过，那里会显式传 2。别把默认改成 2，会让所有 v1 回归全红。
    """
    card = {}
    if line_key:
        try:
            from app.features.persona import service as persona
            card = persona.active_card(line_key) or {}
        except Exception:                                  # noqa: BLE001
            card = {}
    st = card_start(card)
    if value is not None:
        st["value"] = max(MIN_V, min(MAX_V, int(value)))
    t = tier_for(st["value"]) or {}
    rec = {"mode": MODE_RAID, "value": st["value"], "tier": str(t.get("key") or ""),
           "level": st["level"], "arousal": st.get("arousal", 0), "cross_n": 0,
           "down": 0, "ending": "", "milestone": "",
           "excite": 0, "scene": False, "orgasms": 0, "idle": 0,
           "corrupt": 0, "submit": 0,
           # 开发度（2026-11-05）：五个部位单独记，**只涨不掉、不设上限**，
           # 500 是满格（面板显示 /500）。老档在 `_migrate` 里补 0。
           "dev": dev_blank(),
           # 第一次进入某个位置（2026-11-18）：挂在角色自己的存档里，
           # 不是每轮临时推。`{"pussy": {"day": 3, "place": "房间"}}`。
           # 与 v2 的 `firsts`（按接触程度记）分开，互不覆盖。
           "first_entry": {},
           "day": 0, "chat": 0, "acts": 0,
           "streak": 1, "turns": 0, "ach": [], "hist": [],
           "mercy": MERCY_MAX, "suspicion": 0}
    rec["schema"] = int(schema or 1)
    if rec["schema"] == V2_SCHEMA:
        rec.update(_v2_blank_fields(card))
        # 冲动起点：v2 的冲动是身体线里的 0~4 档（不是 v1 那个数值），
        # 那一块要等第一次碰成人向轴才建，所以这里先播一颗种子——
        # `affection_v2_adult.load()` 读到 `adult.arousal` 就直接用。
        tier = _v2_i(card.get("start_arousal_tier"))
        if tier:
            try:
                from app.features.persona import adult as _ad
                key = _ad.arousal_key_for_tier(tier)
            except Exception:                              # noqa: BLE001
                key = ""
            if key:
                rec["adult"] = {"arousal": key}
    return rec


def _entry(line_key):
    """读分线条目（懒导入 persona，避免循环依赖）。

    2026-11-04：老存档（没 level 字段）在这里**迁移一次并落盘**。
    以前只在 `record_of` 里就地补内存，每次读都重算——用户改一次
    `affection_tiers.json` 的 gate，同一条线的层级就跟着漂。
    """
    from app.features.persona import service as persona
    ent = persona._entry(line_key)                        # noqa: SLF001
    if not isinstance(ent, dict):
        return None
    rec = ent.get("affection")
    if isinstance(rec, dict) and "level" not in rec:
        _migrate(rec)
        try:
            _save_entry(line_key, ent)
        except Exception:                                 # noqa: BLE001
            # 落盘失败不能挡住这一轮——内存里已经迁好了，下次读再试
            log.warning("老存档迁移落盘失败 %s", line_key)
    return ent


def _save_entry(line_key, ent):
    from app.features.persona import service as persona
    state = persona._load_state()                         # noqa: SLF001
    state[line_key] = ent
    persona._save_state(state)                            # noqa: SLF001


def mark_first(line_key, contact, game_day=None, place=""):
    """记下 V1 这条线的「第一次进入」；返回当前 first_entry。

    这不是「这一拍刚进去」：`contact_prev` 只说明上一拍的位置，换回来一次
    就会被误判成第一次。这里写进角色存档（`state/persona_sessions.json` 的
    `affection.first_entry`），同一条线只置一次，之后读到的永远是事实。

    V2 的第一次记录在 `firsts`（按接触程度记），这里不碰，避免两套覆盖。
    """
    ent, rec = _ensure(line_key)
    if not isinstance(rec, dict) or rec.get("mode") != MODE_RAID or _v2_is(rec):
        return {}
    first = rec.get("first_entry")
    first = first if isinstance(first, dict) else {}
    c = str(contact or "").strip().lower()
    if c not in FIRST_ENTRY_CONTACTS or c in first:
        return first
    try:
        day = int(game_day or rec.get("day") or 0)
    except (TypeError, ValueError):
        day = int(rec.get("day") or 0)
    first[c] = {"day": day, "place": str(place or "").strip()[:40]}
    rec["first_entry"] = first
    try:
        _save_entry(line_key, ent)
    except Exception:                                     # noqa: BLE001
        # 落盘失败不该让这一轮回不了话；内存里已经置上，下次读再试。
        log.warning("first_entry 落盘失败 %s", line_key)
    return first


def first_entry(line_key):
    """只读当前 first_entry，不写盘；给本轮注入用。"""
    _, rec = _ensure(line_key)
    if not isinstance(rec, dict) or rec.get("mode") != MODE_RAID or _v2_is(rec):
        return {}
    first = rec.get("first_entry")
    return first if isinstance(first, dict) else {}


def _card_of(line_key):
    """这条线现在演的角色卡（取不到就空字典）。"""
    try:
        from app.features.persona import service as persona
        card = persona.active_card(line_key)
        return card if isinstance(card, dict) else {}
    except Exception:                                      # noqa: BLE001
        return {}


def _migrate(rec):
    """老存档（只有 value/tier，没有 level/arousal/ach）就地补齐。

    2026-11-04 加距离层级之前的记录没有这两个字段，直接按 0 算会让老玩家
    一夜之间退回「隔得很远」。这里按现有好感反推一个相符的层级。

    ⚠️ 反推的是「你现在的好感够得上哪一级」，不是「你当年走过哪几级」——
    旧的单轴系统里没有距离这个概念，这个信息本来就不存在，猜不出来。
    """
    if not isinstance(rec, dict):
        return rec
    # v2 记录不进 v1 迁移：老迁移会按好感反推 level、补 ach/hist，
    # 那套标尺在 v2 里根本不用，补进来只会造脏字段、还可能触发落盘。
    if int(rec.get("schema") or 1) == V2_SCHEMA:
        return rec
    v = int(rec.get("value") or 0)
    # 按门槛反推「好感够得上第几级」
    by_gate = 0
    for i, l in enumerate(levels_of()):
        if v >= int(l.get("gate") or 0):
            by_gate = i
    if "level" not in rec:
        lv = by_gate
        # 老玩家补偿（2026-11-04 用户拍板）：旧的单轴里根本没有「距离」这个
        # 概念，按好感反推出来的层级天然偏保守——好感 20 的老档在旧系统里
        # 身体早就到了（档位叫「开始凿」），新标尺一上却退回「还隔着一层」，
        # 等于把走过的路抹了。凡是反推出至少走过一级的，一律再补一级（到顶为止）。
        # 宁可让老玩家快一步，也不让他们觉得「我的进度没了」。
        if lv >= 1:
            lv = min(LEVEL_MAX, lv + 1)
            # 但**不许白送到顶格**：「不分彼此」是终点站，靠补偿走到那里
            # 就没有下一步可走了，往后聊什么都只是原地。要顶格得自己够到
            # 最高一级的门票。
            if lv >= LEVEL_MAX and v < int(level_cfg(LEVEL_MAX).get("gate") or 0):
                lv = LEVEL_MAX - 1
        rec["level"] = lv
    else:
        # 2026-11-04 深夜：**换标尺之后才有的分支**。原来这里什么都不做，
        # 于是「已经有 level 字段」的老档被原样保留——用户那条伊蕾娜线就是
        # value=50、level=1（旧 5 级标尺下的 1 级），换到 7 级标尺后
        # 50 分本该是第 5 级「做过了」，却还挂在「能碰到了」。
        #
        # 层级**只升不降**：已经记下的层级是「走过的路」，不能因为标尺重排
        # 就收回去。所以只在「反推值比记录高」时往上抬，从不往下按。
        try:
            cur_lv = int(rec.get("level") or 0)
        except (TypeError, ValueError):
            cur_lv = 0
        if by_gate > cur_lv:
            rec["level"] = min(LEVEL_MAX, by_gate)
    if "arousal" not in rec:
        rec["arousal"] = 0
    if "cross_n" not in rec:
        rec["cross_n"] = 0
    # 2026-11-04 加成就与连续天数：老存档没有这两个，按「从今天开始算」补
    if "ach" not in rec or not isinstance(rec.get("ach"), list):
        # 补发：已经走过的层级不能因为「升级系统才做」就没记录。
        # 距离层级只升不降，反推出第 N 级 = 前 N 级都走过，可以确定地补。
        # 档位**不补**——档位会涨会掉，没法确认当年是否真的首次进过。
        rec["ach"] = [{"k": "lv%d" % i, "ts": ""}
                      for i in range(1, int(rec.get("level") or 0) + 1)]
        # 已经定格在结局的线不会再走结算，这两个只能在这里补
        ended = str(rec.get("ending") or "")
        if ended == "jail":
            rec["ach"].append({"k": "jail", "ts": ""})
        # 老档的 graduate 勋章：成就表里那条已经改成「在一起」，这里换成新 key
        if ended == "graduated" or int(rec.get("value") or 0) >= 50:
            rec["ach"].append({"k": "together", "ts": ""})
    # 已经有 ach 数组的老档同样要换：不然成就页会「7/12」却只列出 6 个
    # （graduate 已经不在 _keys 里，数得出来、画不出来）。
    for a in (rec.get("ach") or []):
        if isinstance(a, dict) and str(a.get("k") or "") == "graduate":
            a["k"] = "together"
    if "streak" not in rec:
        rec["streak"] = 1
    if "turns" not in rec:
        rec["turns"] = 0
    # 「再给我一次机会」的次数（2026-11-04 加）：老档没有这个字段，
    # 按满额算——不能因为系统后加，就把已经进过局子的人判成「机会用完了」。
    if "mercy" not in rec:
        rec["mercy"] = MERCY_MAX
    # 2026-11-04 晚 毕业结局退休：原来被锁在 graduated 的线（用户那条伊蕾娜
    # 就是 value=50 锁死、连消息都推不动）在这里**就地解锁**，把 50 转成里程碑，
    # 数值原样保留——不降级、不收走已经攒到的分。
    if str(rec.get("ending") or "") == "graduated":
        rec["ending"] = ""
        if not rec.get("milestone"):
            rec["milestone"] = MILESTONE_TOGETHER
    if "milestone" not in rec:
        rec["milestone"] = ""
    # 兴奋度（2026-11-04 晚）：只在亲密场景里累积，场景外归零
    if "excite" not in rec:
        rec["excite"] = 0
    if "scene" not in rec:
        rec["scene"] = False
    # 戒备（2026-11-05）：老档没有这个字段，从 0 起——她还没起疑。
    if "suspicion" not in rec:
        rec["suspicion"] = 0
    # 高潮次数（2026-11-04 深夜）：单场累计；只有真收场（连续空闲）才清零
    if "orgasms" not in rec:
        rec["orgasms"] = 0
    # 空闲轮计数（2026-11-05）：连续几轮没有身体接触。1 轮只是「这一轮在说别的」，
    # 2 轮才算这一场结束。
    if "idle" not in rec:
        rec["idle"] = 0
    # 冷却期（2026-11-04 深夜 → 2026-11-05 用户拍板**取消**，
    # 当天下午再取消次数上限）。
    # 老存档里还留着 `cool_left` 的线一次性收场：清掉冷却字段、场景结束。
    #
    # 2026-11-05 下午：这里原来还有一条「orgasms >= max_orgasm 就收场」——
    # 第 4 条规则取消封顶之后它就变成了**隐藏的剩余限制**：`settle` 不再封顶，
    # 但每次 `_ensure` 读到存档都按老规矩把次数清零。表现是玩家过了第 5 次，
    # 下一轮面板又变回「第 0 次」。现在只认冷却残留，不认次数。
    _cool_old = rec.pop("cool_left", 0) or 0
    try:
        had_cooldown = int(_cool_old) > 0
    except (TypeError, ValueError):
        had_cooldown = False
    if had_cooldown:
        rec["scene"] = False
        rec["excite"] = 0
        rec["orgasms"] = 0
        rec["idle"] = 0
    # 旧的 `scene_capped`（第一版补丁用过一晚上）：更早的标记，一并清掉。
    rec.pop("scene_capped", None)
    # 堕落 / 屈服（2026-11-04 深夜）：老档按 0 起——「她还是她」。
    # 不按羁绊反推：这两根轴记录的是「被怎么对待过」，旧系统里根本没这个
    # 概念，猜不出来。给 0 是最保守也最诚实的答案。
    if "corrupt" not in rec:
        rec["corrupt"] = 0
    if "submit" not in rec:
        rec["submit"] = 0
    # 高潮冷却（2026-11-05）：老档按 0 起——没有「刚高潮过」这个记录，
    # 就当她还没到过，下一轮照常可以到。
    if "recover" not in rec:
        rec["recover"] = 0
    # 开发度（2026-11-05）：老档从 0 起。已开发过的量没有痕迹可推，
    # 按 0 是最诚实的；缺某个部位（手工改过存档）也只补那一个。
    #
    # 2026-11-06 换标度：满值 500 → 100，所以老档的每个部位按 5:1 收；
    # 旧的 `body`（身体其他部位）改名 `skin`（肌肤）。
    #
    # ⚠️ 这一段**必须和上面并列**，不能缩进进 `if "recover" not in rec:`
    # 里面——缩进去之后，已经有 `recover` 的存档会一路掉到函数末尾返回
    # `None`，`record_of` 把它当成「没有好感记录」，于是每次读都新建一份
    # 空白记录：好感、开发度全被清零。踩过一次，别再缩进。
    dev = rec.get("dev") if isinstance(rec.get("dev"), dict) else {}
    # 2026-11-18：`body` 键代表真·旧标尺（500 满分），才按 5:1 收。
    # 新标尺偶尔会把某处写到 107，不能也除以 5——那会从 107 直接掉到 21。
    had_old_dev_body = "body" in dev
    if "skin" not in dev and "body" in dev:
        dev["skin"] = dev.pop("body")
    for _k in DEV_KEYS:
        if _k not in dev:
            dev[_k] = 0
        else:
            try:
                _v = int(dev[_k] or 0)
            except (TypeError, ValueError):
                _v = 0
            if _v > DEV_MAX:
                _v = int(round(_v / 5.0)) if had_old_dev_body else DEV_MAX
            dev[_k] = max(0, min(DEV_MAX, _v))
    # 旧键不留在存档里，免得两边各读一份。
    for _old in ("body",):
        dev.pop(_old, None)
    rec["dev"] = dev
    return rec


def record_of(ent):
    """条目里的好感记录；没有（自由模式从没开过）返回 None。"""
    if not isinstance(ent, dict):
        return None
    rec = ent.get("affection")
    return _migrate(rec) if isinstance(rec, dict) else None


def _ensure(line_key):
    """这条线的好感记录；没有就按角色卡起点建一份。

    2026-11-04 用户要求「一进来就是攻略模式」：以前只有手动切过一次模式的线
    才有 `affection` 记录，新线全走自由模式——网页右栏整块不显示、QQ 尾行也
    没有好感，玩家不知道自己在玩什么。现在只要有角色线就懒建一份（`_blank`
    的默认 mode 本来就是 raid，起点取角色卡的 `start_level`）。

    返回 `(ent, rec)`；没在演谁时都是 None。
    """
    ent = _entry(line_key)
    if not isinstance(ent, dict) or not str(ent.get("card") or "").strip():
        return None, None
    # 先快照再迁移：`_migrate` 是就地改，等它跑完就看不出「这原本是老档」了。
    # 老档（缺 excite/milestone，或还锁在 graduated）迁移完顺手落一次盘，
    # 否则磁盘上永远是旧结构，每次读都要重算一遍。
    raw = ent.get("affection")
    stale = (isinstance(raw, dict)
             and ("excite" not in raw or "milestone" not in raw
                  or str(raw.get("ending") or "") == "graduated"
                  or any(isinstance(a, dict) and str(a.get("k") or "") == "graduate"
                         for a in (raw.get("ach") or []))))
    rec = record_of(ent)
    if rec is not None:
        if stale:
            try:
                _save_entry(line_key, ent)
            except Exception:                             # noqa: BLE001
                log.warning("迁移后落盘失败 %s", line_key)
        return ent, rec
    rec = _blank(line_key)
    # 数据丢失警报（2026-11-06 事故）：一条**聊过**的线（有账本或轮次）
    # 却读不到好感记录，正常情况下不该发生——多半是迁移/读盘出了问题。
    # 这时候新建空白记录会把真实进度盖掉，所以先留一条 error 日志，
    # 让人能从 `.prev` 备份里捞回来（`_save_state` 每次落盘前会留一代）。
    try:
        had_history = bool(str(ent.get("note") or "").strip()
                           or int(ent.get("turns") or 0) > 0
                           or int(ent.get("turn_total") or 0) > 0)
    except (TypeError, ValueError):
        had_history = False
    if had_history:
        log.error("[affection-lost] %s 有过进度却读不到好感记录，"
                  "正在新建空白记录。请检查 state/persona_sessions.json.prev",
                  line_key)
        # 聊过的老线只是补建记录，不是新存档：保持 v1 标尺。
    else:
        # 从没聊过 = 真·新存档，用 v2 正向关系线。版本判定只在这里做：
        # `_blank` 看不到历史，让它默认 2 会把 v1 调用链和测试全带偏。
        if V2_AUTO_NEW:
            rec = _blank(line_key, schema=V2_SCHEMA)
    ent["affection"] = rec
    try:
        _save_entry(line_key, ent)
    except Exception:                                     # noqa: BLE001
        # 落盘失败不能挡住这一轮：内存里的 rec 已经能用，下次读再试。
        log.warning("新建好感记录落盘失败 %s", line_key)
    return ent, rec


def is_raid(line_key):
    """这条线现在是否在攻略模式（默认就是；切过自由模式才算不是）。"""
    _ent, rec = _ensure(line_key)
    return bool(rec) and rec.get("mode") == MODE_RAID


def mercy_left(rec):
    """这条线还剩几次「再给我一次机会」。缺字段的老档按满额算。"""
    try:
        n = int(rec.get("mercy", MERCY_MAX))
    except (TypeError, ValueError):
        n = MERCY_MAX
    return max(0, min(MERCY_MAX, n))


def status(line_key):
    """给网页/管理页看的只读快照。没在演谁返回 None。

    2026-11-04 加冲动与越界次数：网页右栏要画三轴，缺一个就得再请求一次。
    `levelMax` 一起给，前端不用把「5」写死在 JS 里。
    2026-11-04 晚：默认攻略模式——没记录的线在这里顺手建一份，所以右栏一进来
    就有东西可画，不用等玩家先发一条消息。
    """
    _ent, rec = _ensure(line_key)
    if not rec:
        return None
    if _v2_is(rec):
        return _v2_status(rec, _card_of(line_key))
    cfg = load_config()
    value = int(rec.get("value") or 0)
    t = tier_for(value, cfg) or {}
    lv = int(rec.get("level") or 0)
    ar = int(rec.get("arousal") or 0)
    card = _card_of(line_key)
    return {
        "mode": str(rec.get("mode") or MODE_FREE),
        "value": value,
        "tier": str(rec.get("tier") or ""),
        "tierName": _tier_view(t, lv).get("name") or "",
        "level": lv,
        "levelMax": LEVEL_MAX,
        "levelName": level_name(lv, cfg, card),
        "intimacy": intimacy_gauge(lv, value, card, cfg),
        "arousal": ar,
        "arousalName": arousal_name(ar, cfg),
        "arousalShort": str(arousal_level(ar, cfg).get("short") or ""),
        # 兴奋度/高潮值（2026-11-04 晚/深夜）：只在场景内大于 0，网页按这个决定要不要画第三条
        "excite": int(rec.get("excite") or 0),
        "exciteName": excite_name(rec.get("excite"), cfg),
        "orgasms": int(rec.get("orgasms") or 0),
        "orgasmMax": orgasm_hints(cfg)["max_orgasm"],
        "inScene": bool(rec.get("scene")),
        "milestone": str(rec.get("milestone") or ""),
        "crossN": int(rec.get("cross_n") or 0),
        "ending": str(rec.get("ending") or ""),
        # 堕落 / 屈服（2026-11-04 深夜）：和冲动/高潮不一样，这两根是**常驻**的，
        # 不进场景也在，所以一直给，不靠 inScene 开关。
        "corrupt": int(rec.get("corrupt") or 0),
        "corruptName": corrupt_name(rec.get("corrupt"), cfg),
        "submit": int(rec.get("submit") or 0),
        "submitName": submit_name(rec.get("submit"), cfg),
        "mercy": mercy_left(rec),
        "mercyMax": MERCY_MAX,
    }


# ── 状态面板（2026-11-04 深夜，用户要的）────────────────
# 玩家真正想看的东西：**每一行一个数值，左边现在多少、右边满是多少，
# 中间挂着这一行对应的是什么状态**。够格的行亮、不够的灰掉——
# 人看到「差 3 个」就会想去补齐，这是这类玩法最原始的驱动力。
#
# 为什么不做成「成就」：成就只回答「到没到过」，回答不了「现在卡在哪、
# 还差多少」。玩家要的是把条顶满，不是收集徽章。

def _panel_rows(levels, cur, key_field="name", extra=None):
    """把一个档位表画成面板行：每一行 = 这一级 + 它够没够。

    `levels` 要按从低到高排（面板从上往下读是「往上爬」）。
    每一行给：
        name   这一级叫什么
        gate   这一级的门槛（左边画「当前值/门槛」时用）
        state  reached（到了）/ current（就在这一级）/ locked（还没到）
    """
    rows = []
    for i, l in enumerate(levels or []):
        if not isinstance(l, dict):
            continue
        gate = int(l.get("gate") if l.get("gate") is not None
                   else l.get("min") or 0)
        st = "locked"
        if i == cur:
            st = "current"
        elif i < cur:
            st = "reached"
        r = {"key": str(l.get("key") or ""),
             "name": str(l.get(key_field) or l.get("name") or ""),
             "gate": gate, "state": st}
        if extra:
            r.update({k: l.get(k) for k in extra})
        rows.append(r)
    return rows


def panel(line_key):
    """给网页右栏和 QQ「状态」指令共用的**整张面板**。

    一次算全，两边不各写一套：网页画竖列，QQ 拼成聊天记录卡片。
    返回 None = 没在演谁（这条线还没选角色）。

    三段：
        intimacy  身体进度七级（还差多少、下一级叫什么）
        arousal   冲动五档（她此刻想不想做）
        orgasm    高潮五档 + 单场次数（只在进行中显示）
    另有 `tiers`：羁绊的档位表，用来回答「感情到哪一档了」。
    """
    _ent, rec = _ensure(line_key)
    if not rec:
        return None
    if _v2_is(rec):
        return _v2_panel(rec, _card_of(line_key))
    cfg = load_config()
    card = _card_of(line_key)
    value = int(rec.get("value") or 0)
    lv = max(0, min(LEVEL_MAX, int(rec.get("level") or 0)))
    ar = int(rec.get("arousal") or 0)
    ex = int(rec.get("excite") or 0)
    oh = orgasm_hints(cfg)

    # 身体进度：七级，从「还没碰过」往上排
    levels = levels_of(cfg)
    int_rows = []
    for i, l in enumerate(levels):
        gate = int(l.get("gate") or 0)
        agate = l.get("arousal_gate")
        int_rows.append({
            "key": str(l.get("key") or ""), "name": level_name(i, cfg, card),
            "gate": gate,
            "arousalGate": None if agate is None else int(agate),
            "state": "current" if i == lv else ("reached" if i < lv else "locked"),
        })

    # 羁绊档位：正向的几档（负向是事故，不进面板）
    tier_rows = []
    for t in sorted([x for x in (cfg.get("tiers") or [])
                     if isinstance(x, dict) and int(x.get("min") or 0) >= 0],
                    key=lambda x: int(x.get("min") or 0)):
        mn = int(t.get("min") or 0)
        tier_rows.append({
            "key": str(t.get("key") or ""),
            "name": _tier_view(t, lv).get("name") or str(t.get("name") or ""),
            "gate": mn,
            "state": "current" if mn == (tier_for(value, cfg) or {}).get("min")
                     else ("reached" if value >= mn else "locked"),
        })

    # 冲动：五档，从低到高。`_index_at` 要拿**展示顺序**的列表去查，
    # 不能用配置里的原始顺序（那是高→低，下标正好反过来）。
    ar_sorted = sorted(arousal_levels(cfg), key=lambda x: int(x.get("min") or 0))
    ar_rows = _panel_rows(ar_sorted, _index_at(ar_sorted, ar), "name",
                          extra=("short",))
    # 高潮：五档（只在进行中有意义）
    ex_sorted = sorted(orgasm_levels(cfg), key=lambda x: int(x.get("min") or 0))
    ex_rows = _panel_rows(ex_sorted, _index_at(ex_sorted, ex), "name",
                          extra=("prompt",))

    # 堕落 / 屈服（2026-11-04 深夜）：常驻两段，场景外也在。
    co = int(rec.get("corrupt") or 0)
    su = int(rec.get("submit") or 0)
    co_sorted = sorted(corrupt_levels(cfg), key=lambda x: int(x.get("min") or 0))
    co_rows = _panel_rows(co_sorted, _index_at(co_sorted, co), "name",
                          extra=("prompt",))
    su_sorted = sorted(submit_levels(cfg), key=lambda x: int(x.get("min") or 0))
    su_rows = _panel_rows(su_sorted, _index_at(su_sorted, su), "name",
                          extra=("prompt",))

    dv, da = _need_to_cross(value, lv, ar, cfg)

    # 开发度（2026-11-05）：五个部位各一行，**带 /500 的上限**给玩家看。
    # 用户原话：「你可以把那个上限 500 给它展示出来」。所以这一块不是
    # 档位表，是五条独立的进度条：名字 + 当前值 + 档名。
    dev = rec.get("dev") if isinstance(rec.get("dev"), dict) else {}
    dmax = dev_cfg(cfg)["max"]
    dev_rows = []
    for k in DEV_KEYS:
        v = max(0, int(dev.get(k) or 0))
        dev_rows.append({
            "key": k,
            "name": DEV_LABELS.get(k, k),
            "value": v,
            "max": dmax,
            "stage": dev_stage(v, cfg),
            "stageName": dev_name(v, cfg),
            "pct": int(round(v / float(dmax) * 100)),
        })
    # 体质（2026-11-06）：不是存储值，是上面五处加权折出来的。单独一行，
    # 玩家一眼看到「为什么单刷小穴推不动体质」。
    dev_body = body_dev(dev, cfg)
    dev_rows.append({
        "key": "body", "name": "体质", "value": dev_body, "max": dmax,
        "stage": dev_stage(dev_body, cfg),
        "stageName": dev_name(dev_body, cfg),
        "pct": int(round(dev_body / float(dmax) * 100)),
        "derived": True,
    })
    dev_tot = dev_body
    dev_full = dev_all_full(dev, cfg)

    return {
        "value": value,
        "max": bounds(cfg)[0],
        "min": bounds(cfg)[1],
        "level": lv,
        "levelMax": LEVEL_MAX,
        "levelName": level_name(lv, cfg, card),
        "arousal": ar,
        "arousalName": arousal_name(ar, cfg),
        "excite": ex,
        "exciteName": excite_name(ex, cfg),
        "orgasms": int(rec.get("orgasms") or 0),
        "orgasmMax": oh["max_orgasm"],
        "inScene": bool(rec.get("scene")),
        "tiers": tier_rows,
        "intimacy": int_rows,
        "arousals": ar_rows,
        "orgasms_rows": ex_rows,
        "corrupt": co,
        "corruptName": corrupt_name(co, cfg),
        "corrupts": co_rows,
        "submit": su,
        "submitName": submit_name(su, cfg),
        "submits": su_rows,
        # 开发度（2026-11-05）：五条独立进度，上限 500 外露。
        "dev": dev_rows,
        "devMax": dmax,
        "devTotal": dev_tot,
        "devTotalMax": dmax,
        "devPct": dev_tot,
        "devAllFull": dev_full,
        "sensitivity": round(sensitivity(dev, cfg=cfg), 2),
        # 戒备（2026-11-05）：只露档名不露数字——露数字会变成
        # 「刷警戒-消警戒」的循环攻略，玩家该看到的是她的态度。
        "suspicion": int(rec.get("suspicion") or 0),
        "suspicionName": suspicion_name(rec.get("suspicion"), cfg),
        "canCross": _can_cross(value, lv, ar, cfg),
        "needValue": dv,
        "needArousal": da,
        # 压迫模式（2026-11-05）：玩家要看得见「再推几次就降门槛了」，
        # 否则递减对他来说是不存在的机制。`gap` 为 0 表示现在就能进。
        "forced": forced_progress(co, ar, cfg),
        "crossN": int(rec.get("cross_n") or 0),
        "ending": str(rec.get("ending") or ""),
        "mode": str(rec.get("mode") or MODE_FREE),
    }


def _index_at(levels, v):
    """值落在第几档，返回**在给定（已按低→高排好的）列表里的下标**。

    规则是「取满足 min ≤ v 的**最后**那一个」——不是第一个。
    踩过两次：
      1. 配置里的 `arousal_levels` 是高→低序，直接查出来下标整体翻转；
      2. 改成低→高之后仍写 `第一个满足`，那列表第一个是 0，永远命中，
         于是「冲动 52」被标成 current 在「没什么」。
    升序列表要的是**从后往前找第一个满足的**，也就是最大的那个门槛。
    """
    lst = list(levels or [])
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        v = 0
    cur = 0
    for i, l in enumerate(lst):
        if v >= int(l.get("min") or 0):
            cur = i
    return cur


def panel_text(line_key):
    """「状态」指令的纯文本面板（QQ 聊天记录卡片 / 协议端发不了卡片时用）。

    排版照用户的原话：**左边当前值，斜杠，右边满值，后面挂状态词**。
    对齐用全角空格补，QQ 卡片的等宽效果比空格稳。
    """
    p = panel(line_key)
    if p is None:
        return None
    cfg = load_config()
    rows = ["📊 你们现在到哪了", ""]
    # 负分时不画「当前值/门槛」（2026-11-04 深夜修）：羁绊 -20 会写成
    # `-20/10`、而且每一档都这么写，读起来像「负 20 比 10 大」。
    # 负分区间根本不在正向档位的坐标系里，只报「欠多少」。
    neg = int(p["value"]) < 0

    # 一、身体进度：七行，到了的打勾，没到的挂门槛
    rows.append("— 身体进度 —")
    for r in p["intimacy"]:
        mark = {"reached": "✔", "current": "▶", "locked": "·"}[r["state"]]
        gate = r["gate"]
        # 第一级没有门槛（0），写「42/0」只会让人以为满了；
        # 直接从这一行开始报「离这一级还差多少」。
        if gate <= 0:
            line = "%s %s" % (mark, r["name"])
        elif neg:
            line = "%s %s" % (mark, r["name"])
        else:
            line = "%s %s  %s/%s" % (mark, r["name"], p["value"], gate)
        ag = r.get("arousalGate")
        if ag:
            line += "  冲动≥%d" % ag
        if r["state"] == "current":
            line += "   ←现在这里"
        rows.append(line)

    # 二、羁绊档位（感情那一轴）
    rows += ["", "— 感情 —"]
    for r in p["tiers"]:
        mark = {"reached": "✔", "current": "▶", "locked": "·"}[r["state"]]
        if r["gate"] <= 0 or neg:
            rows.append("%s %s" % (mark, r["name"]))
        else:
            rows.append("%s %s  %s/%s" % (mark, r["name"], p["value"], r["gate"]))

    # 三、冲动：她此刻想不想。这一档给的是「离下一个词还差多少」，
    # 不是「离 100 还差多少」——玩家要看的是下一格在哪。
    rows += ["", "— 冲动 %d/100 —" % p["arousal"]]
    for r in p["arousals"]:
        mark = {"reached": "✔", "current": "▶", "locked": "·"}[r["state"]]
        line = "%s %s" % (mark, r["name"])
        if r["gate"] <= 0:
            pass
        elif r["state"] == "current":
            line += "  %d/%d" % (p["arousal"], r["gate"])
        else:
            line += "  ≥%d" % r["gate"]
        rows.append(line)

    # 四、高潮：只在进行中有意义。
    # 2026-11-05 取消 5 次封顶，次数只报「第 N 次」，不再挂分母——
    # 挂着「/5」会让人以为到 5 就收场，而那个收场已经拿掉了。
    if p["inScene"]:
        rows += ["", "— 高潮 %d/100 · 第 %d 次 —"
                  % (p["excite"], p["orgasms"])]
        for r in p["orgasms_rows"]:
            mark = {"reached": "✔", "current": "▶", "locked": "·"}[r["state"]]
            line = "%s %s" % (mark, r["name"])
            if r["gate"] > 0:
                line += ("  %d/%d" % (p["excite"], r["gate"])
                         if r["state"] == "current" else "  ≥%d" % r["gate"])
            rows.append(line)

    # 五、堕落 / 屈服（2026-11-04 深夜）：常驻两段，场景外也在。
    # 堕落只涨不掉——它是「她变成了什么样」；屈服会回涨——它是「此刻听不听话」。
    rows.append("")
    rows.append("— 堕落 %d/100 —" % p["corrupt"])
    for r in p["corrupts"]:
        mark = {"reached": "✔", "current": "▶", "locked": "·"}[r["state"]]
        line = "%s %s" % (mark, r["name"])
        if r["gate"] > 0:
            line += ("  %d/%d" % (p["corrupt"], r["gate"])
                     if r["state"] == "current" else "  ≥%d" % r["gate"])
        rows.append(line)

    rows.append("")
    rows.append("— 屈服 %d/100 —" % p["submit"])
    for r in p["submits"]:
        mark = {"reached": "✔", "current": "▶", "locked": "·"}[r["state"]]
        line = "%s %s" % (mark, r["name"])
        if r["gate"] > 0:
            line += ("  %d/%d" % (p["submit"], r["gate"])
                     if r["state"] == "current" else "  ≥%d" % r["gate"])
        rows.append(line)

    # 六、开发度（2026-11-06 改版）：五处各 0~100，另加一行「体质」。
    # 体质是前面五处折出来的，不是独立加点——单刷一处推不动它。
    rows.append("")
    rows.append("— 开发度 · 体质 %d/%d —" % (p["devPct"], p.get("devMax") or 100))
    for d in p.get("dev") or []:
        mark = "✔" if d["value"] >= d["max"] else ("▶" if d["value"] > 0 else "·")
        line = "%s %s  %d/%d  %s" % (mark, d["name"], d["value"], d["max"],
                                     d["stageName"])
        if d.get("derived"):
            line += "  （由上面五处折算）"
        rows.append(line)
    if p.get("devAllFull"):
        rows.append("五处都满了：一碰就出水、一含就冒汁")

    # 七、结论：能不能往前一步
    rows.append("")
    if p["ending"]:
        rows.append("结局已定格。想翻过去发「自由模式」。")
    elif neg:
        # 负分区间没有「下一级」可言——她还没消气，先回到 0 再说。
        rows.append("她还在算账（羁绊 %d）。想往前推，先把这 %d 点的账还上。"
                    % (p["value"], -p["value"]))
    elif p["needValue"] or p["needArousal"]:
        gap = []
        if p["needValue"]:
            gap.append("感情还差 %d" % p["needValue"])
        if p["needArousal"]:
            gap.append("气氛还差 %d（冲动每轮回落，得自己拱）" % p["needArousal"])
        rows.append("再往前一步（%s）：%s"
                    % (level_name(p["level"] + 1, cfg, _card_of(line_key)),
                       "、".join(gap)))
    else:
        rows.append("再往前一步：两样都够了，就差那一件事。")
    return "\n".join(rows)


def panel_brief(line_key):
    """每轮自动跟在角色回复后面的「此刻」窄条（2026-11-05 用户要求）。

    和 `panel_text` 的分工：那边是**完整阶梯表**（手动发「状态」才看）；
    这边每轮都附着，所以只报**箭头 ▶ 指着的那一格**，不铺整张表——
    铺了会把卡片正文淹掉。取不到线（没在演）返回 ""。
    """
    p = panel(line_key)
    if p is None:
        return ""

    def cur(rows, value, fallback):
        """当前那一格的「档名 当前值/门槛」；门槛为 0 只报档名。"""
        for r in rows or []:
            if r.get("state") == "current":
                gate = int(r.get("gate") or 0)
                name = r.get("name") or fallback
                if gate > 0 and int(value) >= 0:
                    return "%s %d/%d" % (name, int(value), gate)
                return name
        return fallback

    rows = ["📊 此刻（发「状态」看完整面板）"]
    b1 = "身体 ▶ %s" % cur(p["intimacy"], p["value"], p["levelName"])
    heart = cur(p["tiers"], p["value"], "")
    if heart:
        b1 += " ｜ 感情 ▶ %s" % heart
    rows.append(b1)
    b2 = "冲动 ▶ %s" % cur(p["arousals"], p["arousal"], p["arousalName"])
    if p["inScene"]:
        b2 += " ｜ 高潮 ▶ %s（第 %d/%d 次）" % (
            cur(p["orgasms_rows"], p["excite"], p["exciteName"]),
            p["orgasms"], p["orgasmMax"])
    rows.append(b2)
    b3 = "堕落 ▶ %s ｜ 屈服 ▶ %s" % (
        cur(p["corrupts"], p["corrupt"], p["corruptName"]),
        cur(p["submits"], p["submit"], p["submitName"]))
    if p.get("suspicionName"):
        b3 += " ｜ 戒备 ▶ %s" % p["suspicionName"]
    rows.append(b3)
    if p["ending"]:
        rows.append("结局已定格。想翻过去发「自由模式」。")
    return "\n".join(rows)


# ── 模式切换 / 重开 ────────────────────────────────────

def _lift_ending(rec, cfg=None):
    """把结局这一页翻过去：清标记，好感往线内挪**一格**。

    为什么是挪一格而不是拉回起点：结局有两种触发方式——分数越线，或者
    越界次数到顶（`force_ending`）。后者可能停在 -30 这种远没到线的地方，
    把 -30 拉回起点等于抹掉玩家一晚上的账。「挪一格」两种情形都成立：
    进局子 -50 → -49、报警时 -30 → -29。
    挪完必须在区间内，不然切回攻略模式的第一轮结算会拿越线值再判一次结局。

    2026-11-04 晚：`graduated`（毕业）退休，现在只剩进局子这一种结局，
    所以「往上挪一格」那个分支没有实际用途了——但**老档里可能还留着**
    `ending="graduated"`（`_migrate` 会顺手解锁），这里照样兜住。

    2026-11-04 用户明确：这条和「再给我一次机会」是**同一个效果**，
    区别只在「再给我一次机会」是明面上的按钮、要扣次数。
    返回被解除的结局 key（本来没结局就是空串）。
    """
    if not isinstance(rec, dict):
        return ""
    ended = str(rec.get("ending") or "")
    if not ended:
        return ""
    hi, lo = bounds(cfg)
    v = int(rec.get("value") or 0)
    # 进局子往上挪到线内；老档的 graduated 往下挪一格（那是高线）
    v += -1 if ended == "graduated" else 1
    rec["value"] = max(lo + 1, min(hi - 1, v))
    rec["ending"] = ""
    return ended


def set_mode(line_key, raid):
    """开/关攻略模式。返回给用户看的确认话术。

    开：有封存记录就原值解冻，没有就归零新开。需要已在扮演态（有角色线）。
    关：mode 改 free，数值**封存不删**——玩崩了缓一缓还能接着来。
    ⚠️ 首次开启必须在判断「是不是已经开着」**之前**落一次盘——
    `_blank()` 的默认 mode 就是 raid，先落盘再判断，不然第一次永远命中
    「已经是攻略模式」分支，记录根本不落（实测踩过）。
    """
    ent, existing = _ensure(line_key)
    if ent is None:
        return None           # 没在演谁：当普通消息，不认
    if raid:
        rec = existing
        lv = int(rec.get("level") or 0)
        if rec.get("ending"):
            rec["mode"] = MODE_RAID
            ent["affection"] = rec
            _save_entry(line_key, ent)
            ename = str(ending_cfg(str(rec["ending"]), load_config())
                        .get("name") or "结局")
            return ("这条线还停在结局（%s），数值锁定，她留在那天的情绪里。"
                    "想从那页翻出来接着聊就发「自由模式」，想彻底删档发「清空存档」。"
                    % ename)
        if rec.get("mode") == MODE_RAID:
            return ("现在就是攻略模式，你们到【%s】，好感 %d。"
                    % (level_name(lv, card=_card_of(line_key)) or "认识",
                       int(rec.get("value") or 0)))
        was = int(rec.get("value") or 0)
        rec["mode"] = MODE_RAID
        ent["affection"] = rec
        _save_entry(line_key, ent)
        return ("攻略模式已恢复：你们到【%s】，好感 %d，接着上次来。"
                % (level_name(lv, card=_card_of(line_key)) or "认识", was))
    # → 自由模式：封存
    rec = existing
    # 结局不是死路（2026-11-04 用户提：报警结局之后想接着聊）。
    # 切自由模式 = 这一页翻过去：结局标记清掉、好感往线内挪一格，她回到平时的样子。
    # 排在 `mode == free` 判断**之前**：已经切成自由的旧线（free + ending=jail）
    # 结局还挂着，就是这个顺序卡住了玩家。
    if rec.get("ending"):
        ended = str(rec["ending"])
        ename = str(ending_cfg(ended, load_config()).get("name") or "结局")
        _lift_ending(rec)
        rec["mode"] = MODE_FREE
        ent["affection"] = rec
        _save_entry(line_key, ent)
        return ("【%s】这一页翻过去了，切回自由模式：她不再按结局那天的样子对你，"
                "数值封存着（好感 %d）。想接着攻略就发「攻略模式」，"
                "想彻底删档重来就发「清空存档」。"
                % (ename, int(rec.get("value") or 0)))
    if rec.get("mode") == MODE_FREE:
        return "现在就是自由模式（好感 %d 封存中）。发「攻略模式」接着玩。" % int(
            rec.get("value") or 0)
    rec["mode"] = MODE_FREE
    ent["affection"] = rec
    _save_entry(line_key, ent)
    return ("已切回自由模式（好感 %d 封存，她不再按档位演戏）。"
            "想接着攻略就发「攻略模式」，好感原样恢复。" % int(
                rec.get("value") or 0))


def wipe_numbers(line_key, keep_mode=True):
    """把好感记录整份换新，重置成**这张卡的起点**，供「清空存档」调用。

    2026-11-04 用户拍板：存档既然是真删，就没有「经历过的事」可言——
    好感、关系层级、结局、成就、连续天数、机会次数（mercy）全部回到初始，
    连 `wipe` 之前攒的勋章一起清掉。

    和改动前的 `restart()` 的区别：那个只删数值、留着成就、聊天记忆也不动。
    玩家删完发现她还记得上周聊的，惩罚感是假的。

    只负责好感这一层；聊天历史与扮演态由 `persona.wipe()` 删。
    返回新记录（`persona` 拿它写进状态），没开过攻略时返回 None。
    """
    ent, old = _ensure(line_key)
    if ent is None or old is None:
        return None           # 没在演谁：当普通消息
    # 清空存档保留原标尺：老线重开还是老线，新线重开还是新线。
    fresh = _blank(line_key, schema=int(old.get("schema") or 1))
    if keep_mode and old.get("mode"):
        fresh["mode"] = old["mode"]
    ent["affection"] = fresh
    _save_entry(line_key, ent)
    return fresh


def mercy(line_key):
    """「再给我一次机会」：结局之后明面上的重来按钮，每人 MERCY_MAX 次。

    效果和「切自由模式再切回攻略」**完全一样**——都是 `_lift_ending`：
    结局解除、好感往线内挪一格（-50 → -49，报警时 -30 → -29）。
    区别只有两点：
      - 它留在攻略模式里，点完就能接着玩，不用来回切两次；
      - 它扣次数；那 3 次用完，就只剩自由模式那条不扣次数的路（不对外宣传）。

    用户 2026-11-04 定的：进局子那一刻得有个看得见的出口，不然玩家会以为
    「存档要没了」，索性不玩了。
    """
    ent, rec = _ensure(line_key)
    if ent is None or rec is None:
        return None           # 没在演谁：当普通消息
    if rec.get("mode") != MODE_RAID:
        return "现在是自由模式，没有被结局锁住。想接着攻略发「攻略模式」。"
    if not rec.get("ending"):
        return "现在还没到结局，用不上这个。"
    left = mercy_left(rec)
    if left <= 0:
        return ("三次机会都用完了，这次没有了。发「自由模式」能接着聊（数值封存），"
                "发「清空存档」是把这条线彻底删掉（会要你二次确认）。")
    _lift_ending(rec)
    rec["cross_n"] = 0        # 案子了结：再犯一次不会立刻又报警
    rec["arousal"] = 0
    rec["mercy"] = left - 1
    ent["affection"] = rec
    _save_entry(line_key, ent)
    return ("她留下了，接着攻略：好感 %d。这条机会还剩 %d 次。"
            % (int(rec.get("value") or 0), left - 1))


# ── 结算 ──────────────────────────────────────────────

def scoring_ctx(line_key):
    """给第一段打分提示词的「当前关系」上下文。

    返回 dict：value / tier（档位名）/ recent（最近几条变化，拼好的多行文本）。
    没在攻略时返回 None（调用方就不用打分版提示词）。
    """
    _ent, rec = _ensure(line_key)
    if not rec or rec.get("mode") != MODE_RAID:
        return None
    if _v2_is(rec):
        return _v2_scoring_ctx(rec, _card_of(line_key))
    cfg = load_config()
    value = int(rec.get("value") or 0)
    # 最近发生（2026-11-05 扩到 8 条）：打分 prompt 的「重复衰减」要靠它数
    # 「同一类讨好他做过几次」，3 条不够看出模式。
    recent_rows = []
    hist = rec.get("hist") if isinstance(rec.get("hist"), list) else []
    for h in reversed(hist[-8:]):
        recent_rows.append("· %s（%+d）" % (h.get("r") or "", int(h.get("d") or 0)))
    recent = ("最近发生：\n" + "\n".join(recent_rows)) if recent_rows \
        else "（你们还没什么交集）"
    lv = int(rec.get("level") or 0)
    tv = _tier_view(tier_for(value, cfg), lv)
    ar = int(rec.get("arousal") or 0)
    ex = int(rec.get("excite") or 0)
    # 动态状态（2026-11-06）：导演 AI 不只要看数字，还要知道这个档位她这一拍
    # 会怎么动——否则「lead 判不判 act」全靠它瞎猜。
    dyn = {"active": True, "arousal": ar, "excite": ex,
           "in_scene": bool(rec.get("scene"))}
    return {"value": value,
            "tier": tv["name"] or "?",
            "level": level_name(lv, cfg, _card_of(line_key)) or "?",
            "levelN": lv,
            "arousal": ar,
            "arousalName": arousal_name(ar, cfg),
            "excite": ex,
            "exciteName": excite_name(ex, cfg),
            "dynamicBrief": dynamic_brief(dyn, cfg),
            # 堕落 / 屈服（2026-11-04 深夜）：打分模型要知道她现在被弄成什么样，
            # 否则「同一句话」在堕落 0 和堕落 80 时会给出一样的 delta。
            "corrupt": int(rec.get("corrupt") or 0),
            "submit": int(rec.get("submit") or 0),
            # 戒备（2026-11-05）：模型要看到她现在起没起疑，才知道这轮放行
            # 还是往回打。
            "suspicion": int(rec.get("suspicion") or 0),
            # 开发度（2026-11-05）：编剧要看到五处各到哪一档，才判得出
            # 「这一轮该不该给她一个身体先动的勾子」。
            "dev": rec.get("dev") if isinstance(rec.get("dev"), dict) else dev_blank(),
            "devText": dev_text(rec.get("dev"), cfg),
            "devMax": dev_cfg(cfg)["max"],
            "recent": recent}


def sleep(line_key):
    """过夜：把这一夜的场面收掉，返回结算后的状态（没在演返回 None）。

    2026-11-05 修（用户：「睡到第二天」剧情断片 + 状态条跨夜不对）：
    `skip_day` 以前**只推游戏日，完全不碰好感记录**。于是：
      · 第二天早上面板还挂着昨晚的高潮值和「进行中」的场景，冲动也停在
        睡前那个数——玩家看到的是「睡了一觉什么都没变」；
      · 模型拿到的状态行也是昨晚的（衣着、位置、接触点全是床上的），
        它自然接着昨晚写，白天该有的「醒来、换衣、出门」全没有。
    这里按「过夜」处理：场景结束、高潮值归零、单场次数清零、冲动回落。
    **不清零冲动**——刚醒来还记得昨晚，只是凉下去了。
    好感 / 堕落 / 屈服 / 戒备一律不动：那些是关系事实，不该因为睡一觉消失。

    和 `settle` 一样留 `_prev` 快照，回退上一轮时能整体换回去。
    """
    ent, rec = _ensure(line_key)
    if not rec:
        return None
    _snap = copy.deepcopy(rec)
    _snap.pop("_prev", None)
    rec["_prev"] = _snap
    prev_aro = int(rec.get("arousal") or 0)
    rec["arousal"] = max(0, prev_aro - AROUSAL_DECAY * 2)
    if int(rec.get("corrupt") or 0) >= 50:
        rec["arousal"] = max(45, rec["arousal"])
    rec["excite"] = 0
    rec["scene"] = False
    rec["orgasms"] = 0
    rec["idle"] = 0
    rec["afterglow"] = 0             # 过夜不保留余韵
    # v2 成人向（2026-11-10「跨天清零」）：上面几行只动 v1 的记录，九条轴
    # 存在 rec["adult"] 里，碰不到。这里只清高潮值和冷却——开发/敏感/羞耻/
    # 堕落是「发生过的事实」，睡一觉不该消失（和 v1 同一口径）。
    _adult = rec.get("adult")
    if isinstance(_adult, dict):
        # 函数内 import 用别名（项目约定）；规则只在 v2 结算器里写一份。
        from app.features.persona import adult as _adult_state
        rec["adult"] = _adult_state.night_reset(_adult)
    ent["affection"] = rec
    _save_entry(line_key, ent)
    return {"arousal": rec["arousal"],
            "arousalName": arousal_name(rec["arousal"]),
            "excite": 0, "in_scene": False,
            "value": int(rec.get("value") or 0)}


def _as_bool(v):
    """把模型可能给的几种写法统一成 bool。

    2026-11-05：实测打分模型会把 `false` 写成字符串 `"false"`，`bool("false")`
    是 True，场景判定直接翻车。这里只认「明确表示否」的那几种写法。
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    s = str(v or "").strip().lower()
    return s in ("1", "true", "yes", "y", "是", "对", "on")


def settle(line_key, score, game_day=None):
    """把第一段的打分结算进状态。返回结果 dict（调用方拼注入和尾行）。

    `score`：第一段模型输出的 {"delta": int, "turn_type": "...", "reason": "..."}。
    没交作业 / 解析失败时传 None——按 +0 处理，**不让整轮回不了话**。
    `game_day`（2026-11-06）：游戏内第几天。所有跨天/连续天数都只认它，
    **不再读现实日期**——现实零点、跨月、时区都不参与数值。
    """
    ent, rec = _ensure(line_key)
    if not rec or rec.get("mode") != MODE_RAID:
        # **mode 必须带上**：网页端拿这个回包直接渲染开关状态，
        # 缺了就会被判成「自由模式」——聊天一轮后控件自己跳到自由模式
        # （2026-11-03 群友实测：好感 +20 时突然变自由模式，其实数值没变）。
        out = {"applied": 0, "active": False, "mode": MODE_FREE}
        if _v2_is(rec):
            out["schema"] = V2_SCHEMA
        return out
    if _v2_is(rec):
        return _v2_settle(line_key, ent, rec, score, game_day)
    value = int(rec.get("value") or 0)
    cfg = load_config()

    # 结局已触发：数值锁定，不再结算
    # （2026-11-04 深夜起 `ending_for` 恒返回 None，这条分支只服务老存档里
    #   已经定格在 jail / graduated 的线——那些线还得能正常显示。）
    if rec.get("ending"):
        return {"applied": 0, "active": True, "mode": MODE_RAID, "value": value,
                "tier": rec.get("tier") or "",
                "tierName": str((tier_for(value, cfg) or {}).get("name") or ""),
                "ending": str(rec.get("ending")), "just_ended": False,
                "mercy": mercy_left(rec), "mercyMax": MERCY_MAX,
                "corrupt": int(rec.get("corrupt") or 0),
                "corruptName": corrupt_name(rec.get("corrupt"), cfg),
                "corruptDelta": 0,
                "submit": int(rec.get("submit") or 0),
                "submitName": submit_name(rec.get("submit"), cfg),
                "submitDelta": 0,
                "reason": ""}

    # ── 回退快照（2026-11-04）────────────────────────
    # 「回退上一轮」的账本基础：动手改任何字段**之前**，把整份记录原样
    # 拷一份挂在 `_prev` 里。回退时（`rollback_last`）整体还原，不用逐字段
    # 逆运算——settle 动的字段太多（value/tier/level/arousal/excite/scene/
    # corrupt/submit/suspicion/cross_n/hist…），逐个倒推漏一个就是脏账。
    # 只保一级：新快照盖旧快照时把旧的 pop 掉，不然 deep copy 会把上上次
    # 的快照也带上，存档无限膨胀。
    _snap = copy.deepcopy(rec)
    _snap.pop("_prev", None)
    rec["_prev"] = _snap

    # 跨天（2026-11-06 改）：只认**游戏内天数**，不再读现实日期。
    # 现实零点、跨月、时区都不该影响数值；冲动更不该因为日期切换清零。
    if game_day is not None:
        try:
            gd_now = int(game_day)
        except (TypeError, ValueError):
            gd_now = 0
        if gd_now > 0:
            try:
                gd_prev = int(rec.get("day") or 0)
            except (TypeError, ValueError):
                gd_prev = 0
            if gd_prev and gd_now > gd_prev:
                rec["cross_n"] = max(0, int(rec.get("cross_n") or 0) - 1)
                rec["streak"] = (int(rec.get("streak") or 0) + 1
                                 if gd_now == gd_prev + 1 else 1)
            elif not gd_prev:
                rec["streak"] = max(1, int(rec.get("streak") or 1))
            rec["day"] = gd_now
    rec["turns"] = int(rec.get("turns") or 0) + 1

    score = score if isinstance(score, dict) else {}
    try:
        delta = int(score.get("delta") or 0)
    except (TypeError, ValueError):
        delta = 0
    delta = max(-ROUND_CAP, min(ROUND_CAP, delta))
    ttype = str(score.get("turn_type") or "chat").strip().lower()
    reason = str(score.get("reason") or "").strip()[:40]

    # 聊天和剧情同权（2026-11-04 晚）：不再按「当天第几次」打折，也不再限制
    # 剧情型每天几次大额。单轮只受 ROUND_CAP 约束——那是防一句话刷满，
    # 不是时间闸。`ttype` 仍然带下来，只用于记录和展示，不参与额度计算。
    applied = delta

    # ── 戒备折减（2026-11-05，用户拍板的「付出代价」）──────
    # 她正戒备着的时候，好话和动作的收益减半。prompt 层已经压过一轮
    # （模型看得到戒备值和规则），这里是代码保底——「模型给分太慷慨」
    # 正是这套系统被用户点名的问题，不能全押在模型自觉上。
    # 负分不打折：惩罚不因为她在戒备就缩水，越界该掉还是掉。
    sus_prev = int(rec.get("suspicion") or 0)
    if applied > 0 and sus_prev >= SUSPICION_DISCOUNT_AT:
        applied = applied // 2

    # 冲动预测挪到前面（原在下面的冲动段）：这一次算出来给下面几处共用，
    # 避免同一套公式写两遍。
    try:
        arose = int(score.get("arousal") or 0)
    except (TypeError, ValueError):
        arose = 0
    arose = max(-60, min(60, arose))
    _aro_prev = int(rec.get("arousal") or 0)
    # 2026-11-06：冲动值完全按「当前状态 + AI 给的增量」走，不再固定 -15。
    # 她想要多少，由这一轮的剧情判；代码只负责夹到 0~100 和下面的堕落兜底。
    _aro_pred = max(0, min(AROUSAL_MAX, _aro_prev + arose))

    prev_value = value
    value = max(MIN_V, min(MAX_V, value + applied))
    applied = value - prev_value      # 夹到边缘后以实际变动为准

    # ── 越界与冲动（2026-11-04）────────────────────────
    # 判定权在第一段模型：它说越界了就是越界了，说她不答应就是不答应。
    # 代码只按「越界了几次」施加代价——**不冻结、不降级**，扣完自己哄回来。
    cross = str(score.get("cross") or "").strip().lower()
    if cross not in ("mild", "hard"):
        cross = ""
    allow = str(score.get("allow") or "").strip().lower()

    # 冲动是一次性的机会：本轮场景给的增量 + 回合结束回落。
    #
    # 2026-11-06 定稿（用户拍板）：**不再有固定回落**。冲动是「她想要的程度」，
    # 由 AI 按当前状态给增量；没有负增量就保持，不会因为日期切换/聊了两句
    # 就往下掉。堕落 ≥ 50 时另有 45 的下限（见下方）。
    # 计算已在上面完成（`_aro_pred`），这里只落账。
    rec["arousal"] = _aro_pred

    # ── 高潮值（2026-11-04 深夜改版，2026-11-05 用户再改两次）──────
    # 这一版的规则：
    #   1. **涨多少由场景 AI 判**（它给 `excite` 增量）；它没给才按动作档位兜底。
    #      上限还是 100——只是同一步的幅度听这一轮的戏。
    #   2. **中断不清零**。一轮没有身体接触 = 空闲轮，只自然往下走
    #      （AI 给负值，没给就减 `idle_decay`）；连续两轮空闲才算真收场。
    #      上一轮还 70、这一轮聊了两句话就变 0 —— 那是线上被反复投诉的那个 bug。
    #   3. **取消 5 次封顶**（2026-11-05 下午用户拍板）：`orgasms` 只记次数，
    #      到几次都不会强制收场。原来那句「第 6 次是水词」是设计者的偷懒，
    #      玩家在开发度高了之后本来就会连续到，硬砍反而不爽。
    #   4. **敏感系数**：开发度越高，同样的动作涨得越多（见 `sensitivity`）。
    #
    # 到 100 → 触发一次高潮：记进 `orgasms`、回落到余韵值（不是回 0）。
    prev_scene = bool(rec.get("scene"))
    oh = orgasm_hints(cfg)
    act_key, act_raise = act_base(score.get("act"), cfg)
    # 2026-11-05 修（用户：网页「高潮值消失了」）：模型给的两个字段经常打架
    # ——`act` 明明写了在做什么（foreplay/hand/…），`in_scene` 却填 false，
    # 或者把 false 写成字符串。按原逻辑这一轮会被判成「场景已结束」。
    # 以**动作**为准：它更具体，也更难随手填错。
    #
    # `act=none / stop` 不是「结束」而是「这一轮没有接触」：走空闲分支，
    # 不清零。所以这里只用它判「这一轮算不算有身体接触」。
    # 模型**漏填** act（字段缺失，不是 none）时按它给的 in_scene 判——
    # 一次字段缺失不该让记账断掉，这时按动作表兜底（老行为）。
    _raw_act = str(score.get("act") or "").strip().lower()
    _has_act = bool(_raw_act) and _raw_act not in ("none", "stop", "pause", "停", "中断")
    _flag = _as_bool(score.get("in_scene"))
    _contact = _has_act or (not _raw_act and _flag)
    in_scene = _flag or _has_act
    # 压迫模式（2026-11-05）：这一轮结算里要用两处——开发度涨得更快、
    # `res["forced"]` 给演员层和笔法层挑写法。**必须在 settle 里写进 res**，
    # `injection_block` 是纯函数不写回。
    forced_now = is_forced(value, int(rec.get("corrupt") or 0),
                           _aro_pred, int(rec.get("excite") or 0), cfg)
    # 模型给的增量：这一轮涨/落多少，由它按当下的戏判（-40 ~ +40）
    try:
        ex_mod = int(score.get("excite") or 0)
    except (TypeError, ValueError):
        ex_mod = 0
    ex_mod = max(-40, min(40, ex_mod))

    just_orgasm = 0
    total_orgasm = int(rec.get("orgasms") or 0)
    idle = int(rec.get("idle") or 0)
    # 高潮冷却（2026-11-05）：还剩几轮不能再到。高潮那一轮重新置满。
    try:
        recover = max(0, int(rec.get("recover") or 0))
    except (TypeError, ValueError):
        recover = 0
    just_recover = False
    # 开发度（2026-11-05）：先取旧值算敏感系数，再叠加这一轮的增量。
    # **先算后加**是有意的：这一轮给的开发度影响的是下一轮，不然她这一轮
    # 刚被开发、同一轮就变敏感，读起来像数值跳帧。
    dev_prev = norm_dev(rec.get("dev"))
    sens = sensitivity(dev_prev, cfg=cfg)
    after_now = after_value(dev_prev, cfg)
    dev_gain = 0
    dev_hit = ""
    if _contact:
        d = score.get("dev")
        raw_dev = norm_dev(d)
        if str(score.get("spot") or "").strip():
            dev_hit = _DEV_ALIAS.get(str(score.get("spot") or "").strip().lower(), "")
        dc = dev_cfg(cfg)
        # 兜底（2026-11-05）：模型**只给了 spot、没给 dev** 时，按动作档位
        # 补一个合理增量。线上实测打分 JSON 会被截断，`dev` 在末尾经常丢，
        # 结果玩家看得见「小穴被插了」，数值却一动不动。有了这条，
        # 只要 spot 还在，这一处至少会往前走。
        # 注意只在 `dev` **整个缺失**时补；模型明确给了 `{"pussy": 0}`
        # 是「她躲开了」的意思，那个 0 要尊重，不能替它加分。
        if d is None and dev_hit in DEV_KEYS:
            base = {"foreplay": 4, "hand": 10, "mouth": 12,
                    "enter": 14, "thrust": 18, "intense": 22}.get(act_key, 4)
            raw_dev[dev_hit] = min(dc["step"], base)
        # 压迫场里开发得更快（2026-11-05）：那些事本来就不是她同意的。
        mult = 1.5 if forced_now else 1.0
        for k in DEV_KEYS:
            try:
                dv = int(raw_dev.get(k) or 0)
            except (TypeError, ValueError):
                dv = 0
            dv = max(0, min(dc["step"], dv))
            if dv:
                dv = int(round(dv * mult))
            if dv:
                before = int(dev_prev.get(k) or 0)
                after = min(dc["max"], before + dv)
                dev_prev[k] = after
                dev_gain += after - before          # 只记真正落进去的量
        rec["dev"] = dev_prev

    # 勾子（2026-11-05）：编剧给的那一句「身体先失控」。**不消费数值**，
    # 只当这一轮的开场素材带回 res，`injection_block` 会把它交给演员。
    # 开发度还没到 300 却给了勾子：模型自己加了戏，这里截掉——低于这条线
    # 就发作会显得数值和剧情对不上。不用 `_contact` 判：场景外也会发作，
    # 那正是「离不开」这一档该有的样子。
    dev_hook = str(score.get("hook") or "").strip()[:120]
    if dev_hook and not dev_hook_ready(dev_prev, cfg):
        dev_hook = ""

    if _contact:
        # 有身体接触：在场景里，按增量累积
        idle = 0
        rec["afterglow"] = 0          # 新一轮接触开始了，收场余韵结束
        base = int(rec.get("excite") or 0) if prev_scene else oh["start"]
        # AI 判断优先（2026-12-02）：编剧 schema 里一直有 `orgasm` 字段，
        # 但 v1 结算从来没读过它——到不到顶完全靠数值爬到 100。线上表现就是
        # 「到了 98 怎么都不动了」「明明正文已经写她到了，系统还在吊着」。
        # 编剧看过这一轮正文，它说到了就到，曲线只做兜底。冷却期仍然拦（下面）。
        ai_orgasm = bool((score or {}).get("orgasm")) if isinstance(score, dict) else False
        # AI 给了就用它的；没给（0）才按动作档位记——表只做兜底
        step = ex_mod if ex_mod else act_raise
        # 敏感系数（2026-11-05）：同一个动作，开发度越高涨得越多。
        # 只有正增量乘系数——回落的时候不能也放大，不然开发度高反而更容易
        # 断崖式掉下去。
        if step > 0:
            step = int(round(step * sens))
            # 敏感系数之后再封一刀（2026-12-02）：见 orgasm_hints 的 step_max。
            # 只封正增量，回落照常。
            step = min(step, oh["step_max"])
        want = base + step
        # ── 高潮冷却（2026-11-05，用户拍板）────────────────────
        # 高潮值不是「男主的蓄力条」，是**女主的体力条**：她刚被弄到过一回，
        # 身子是软的，不可能两轮之内又到。所以高潮之后要封顶两轮：
        #
        #     第 1 轮 → 最多涨到 70
        #     第 2 轮 → 最多涨到 85
        #     第 3 轮 → 放开，可以再到
        #
        # 递减放在**算封顶之前**：这样第三轮就已经解禁，正好「至少三轮」。
        # 表现上她一轮轮往上爬（70→85→100），不是死卡在 99 不动。
        if not just_recover and recover > 0:
            recover -= 1
        if recover > 0:
            cap = _recover_cap(recover, oh["max"])
            if want > cap:
                want = cap
        # 衔接闸（2026-12-02）：从临界线以下一轮直接顶满，正文来不及写「她快到」
        # 的过程，玩家看到的就是「怎么突然就到了」。第一次想触发先压到 95，
        # 这一轮写成临界，下一轮再真的到——多一拍，才接得上。
        if 0 < base < ORGASM_EDGE and want >= oh["max"]:
            want = oh["max"] - 5
        # 编剧判了「她到了」→ 越过上面所有曲线闸，直接顶满。
        # 冷却期（recover > 0）和数值太低（base < 55，余韵线以下）仍拦：
        # 前者是她身体不可能，后者是防模型乱判。
        if ai_orgasm and recover <= 0 and base >= 55:
            want = oh["max"]
        rec["excite"] = max(0, min(oh["max"], want))
        # 触发高潮：到顶就落一次，然后回到余韵值。
        # **2026-11-05 取消 5 次封顶**（用户拍板）：只记次数，不收场。
        # 收场只由「连续两轮没接触」决定——那条在下面的空闲分支里。
        # 冷却没解禁时封顶在 95 以下，到不了 100，所以不会提前触发。
        if rec["excite"] >= oh["max"] and recover <= 0:
            total_orgasm += 1
            rec["orgasms"] = total_orgasm
            just_orgasm = total_orgasm
            rec["excite"] = after_now
            # 到过这一回，接下来两轮封顶（见上面那张表）。
            recover = ORGASM_RECOVER
            just_recover = True
    elif prev_scene:
        # 已经满着进这一轮（2026-11-06）：她其实早就到了，只是上一轮没落下账
        # （外部改过数值、或者冷却封顶刚好卡在 99）。这时候不能再走「空闲回落」，
        # 否则玩家看到她满格却不弹窗、数字还往下掉——用户就是这么被卡住的。
        #
        # 判定只认「满格 + 不在冷却 + 还在场景里」，不管这一轮聊的是不是那件事：
        # 到了就是到了，不该因为这句话是纯对话就当作没发生。
        if int(rec.get("excite") or 0) >= oh["max"] and recover <= 0:
            total_orgasm += 1
            rec["orgasms"] = total_orgasm
            just_orgasm = total_orgasm
            rec["excite"] = after_now
            recover = ORGASM_RECOVER
            just_recover = True
            in_scene = True
            idle = 0
        else:
            # 空闲轮：**不清零**。这一轮只是在说别的、在缓、在穿衣服。
            # 数值按 AI 判的负增量往下走；它没给就减默认值。
            idle += 1
            if idle >= ORGASM_IDLE_END:
                # 连续两轮都没有接触：这一场真的结束了，次数归零。
                # 2026-11-18 修（用户实测）：不能把**到过高潮**的余韵也抹成 0。
                # 以前这里无条件 `excite=0`，于是「GC 过后只剩一点」的余韵
                # 在两轮闲聊后直接消失，而且没有 `just_orgasm`，前端不会弹
                # 「射在哪里」——玩家看到的就是满格/有值突然清零。
                # 现在：到过就按空闲轮再落一次，并留一个 `afterglow` 标记，
                # 让收场后的下一轮也继续自然回落，而不是立刻归零。
                in_scene = False
                decel = ex_mod if ex_mod < 0 else -oh["idle_decay"]
                if total_orgasm > 0:
                    rec["excite"] = max(
                        0, int(rec.get("excite") or 0) + decel)
                    rec["afterglow"] = 1 if rec["excite"] > 0 else 0
                else:
                    rec["excite"] = 0
                    rec["afterglow"] = 0
                rec["orgasms"] = 0
                total_orgasm = 0
                idle = 0
            else:
                decel = ex_mod if ex_mod < 0 else -oh["idle_decay"]
                rec["excite"] = max(0, int(rec.get("excite") or 0) + decel)
                in_scene = True    # 还在这场里，只是这一轮没动
    else:
        # 本来就不在场景里：正常保持 0。
        # 2026-11-18 修：但满格记录不能被静默清零——哪怕上一轮模型把
        # `in_scene` 判成 false，数值到顶就是到了，先落一次高潮再谈收场；
        # 另外，刚收场留下的余韵（`afterglow`）也要自然回落，不能下一轮秒变 0。
        if int(rec.get("excite") or 0) >= oh["max"] and recover <= 0:
            total_orgasm += 1
            rec["orgasms"] = total_orgasm
            just_orgasm = total_orgasm
            rec["excite"] = after_now
            recover = ORGASM_RECOVER
            just_recover = True
            in_scene = True
            idle = 0
            rec["afterglow"] = 0
        elif rec.get("afterglow"):
            in_scene = False
            decel = ex_mod if ex_mod < 0 else -oh["idle_decay"]
            rec["excite"] = max(0, int(rec.get("excite") or 0) + decel)
            if rec["excite"] <= 0:
                rec["afterglow"] = 0
            rec["orgasms"] = 0
            total_orgasm = 0
            idle = 0
            recover = 0
        else:
            in_scene = False
            rec["excite"] = 0
            rec["orgasms"] = 0
            total_orgasm = 0
            idle = 0
            recover = 0              # 没在场景里就没有「刚要了」这回事
    # 注意：递减**只在上面 `_contact` 分支里做一次**，这里不要再减。
    # 之前两处都减，等于每轮扣两格，「至少三轮」变成两轮——实测过的坑。
    rec["recover"] = recover
    rec["idle"] = idle
    rec["scene"] = in_scene

    force_ending = ""
    if cross:
        if cross == "hard":
            rec["cross_n"] = int(rec.get("cross_n") or 0) + 1
            extra = -CROSS_HARD
        elif allow == "no":
            n = int(rec.get("cross_n") or 0)
            extra = -CROSS_PENALTY[min(n, len(CROSS_PENALTY) - 1)]
            rec["cross_n"] = n + 1
        else:
            extra = 0             # 半推半就 / 她答应了：这一步不罚
        if extra:
            prev_value = value
            value = max(MIN_V, min(MAX_V, value + extra))
            applied += value - prev_value
        # 2026-11-04 深夜：**不再判结局**。原来 hard 累计 2 次就进局子、锁死
        # 数值——用户要在胁迫/半推半就这条线上玩下去，那条规则等于玩到一半
        # 把桌子掀了。现在越界的代价只有：掉羁绊（上面）+ 推高堕落（下面）。
        #
        # `force_ending` 这个变量留着，方便以后加真的（非报警的）结局分支；
        # 现在是空串，`ending_for` 也恒返回 None，所以结局永远不会触发。

    # ── 堕落 / 屈服（2026-11-04 深夜）──────────────────
    # 两根轴的分工见 `corrupt_levels` 上面的注释。这里只做记账：
    #   `corrupt` 模型给增量，**负值不生效**——堕落是只涨不掉的，
    #             唯一的例外是 `soothe`（事后安抚），由模型显式给。
    #   `submit`  模型给增量，正负都收：她可以被压服，也可以顶回去。
    # 代码不做「越界自动 +N」的硬编码——涨多少交给模型判，它读得到上下文。
    # 唯一例外是 `cross=hard` 时给一个**下限**：那种事不可能毫无后果。
    ch = corrupt_hints(cfg)
    prev_corrupt = int(rec.get("corrupt") or 0)
    try:
        cor_delta = int(score.get("corrupt") or 0)
    except (TypeError, ValueError):
        cor_delta = 0
    if cross == "hard":
        # 她说过不要、还被继续了：至少按「她明确说过不要」那一档记账。
        # 这是**下限**不是加成——模型给了更多的照它给的来。
        #
        # 下限取 `她明确说过不要`（10）和 `越界被拒还继续`（12）里大的那个，
        # 再乘 2：单纯 hard 是「他越界了」，而 hard + allow=no 是「她说了不
        # 他还做」——这两件事的量级不该一样。《2026-11-04 深夜：原来只给
        # 10，用户要的三次越界连「开始松」都推不到，太慢。》
        floor = max(ch["up"].get("她明确说过不要", 10),
                    ch["up"].get("越界被拒还继续", 12))
        if str(allow or "") == "no":
            floor *= 2
        if cor_delta < floor:
            cor_delta = floor
    if cor_delta < 0 and str(score.get("soothe") or "") not in ("1", "true", "True"):
        # 模型没显式说「这是安抚」，就不许往下扣。不设这个口子的话，
        # 「堕落」会随着模型心情来回涨跌，那就不叫堕落了。
        cor_delta = 0
    # 高潮也算一次堕落（2026-11-04 深夜，用户追加）。
    # 为什么要有这一条：在此之前堕落**只有越界能涨**——玩家要是规规矩矩地
    # 顺着气氛做到底，堕落永远停在 0，两轴四格里只用得上左边一列。
    # 「她在这场里到了」本身就是一种往下陷：身体先于心意投降，这是这套设定里
    # 最不该白给的一次。
    # 只在她**已经到了**的那一拍加，不是每轮加；而且只在正常场景里加——
    # 越界那轮已经按 hard 的下限记过账了，别叠两次。
    if just_orgasm and not cross:
        cor_delta += ch["up"].get("她在这场里到了", 6)
    rec["corrupt"] = max(0, min(CORRUPT_MAX, prev_corrupt + cor_delta))
    # 冲动下限（2026-11-06 用户拍板）：堕落 ≥ 50 之后，她再怎么说不要、
    # AI 给再大的负增量，冲动也不会低于 45——身体已经被调成这样了。
    if int(rec.get("corrupt") or 0) >= 50:
        rec["arousal"] = max(45, int(rec.get("arousal") or 0))

    prev_submit = int(rec.get("submit") or 0)
    try:
        sub_delta = int(score.get("submit") or 0)
    except (TypeError, ValueError):
        sub_delta = 0
    sub_delta = max(-40, min(40, sub_delta))
    rec["submit"] = max(0, min(SUBMIT_MAX, prev_submit + sub_delta))

    # ── 戒备记账（2026-11-05）────────────────────────────
    # 涨落全由打分模型判（判据在 prompt 的 suspicion 字段），代码只做两件
    # 事：clamp 到 -20~+20，和给「越界被拒」兜下限——同 corrupt 的 hard
    # 下限同构：她说过不要还被继续，这种事不可能不起戒心，模型手松也不能
    # 让它记成 0。
    try:
        sus_delta = int(score.get("suspicion") or 0)
    except (TypeError, ValueError):
        sus_delta = 0
    sus_delta = max(-20, min(20, sus_delta))
    if cross == "hard":
        sus_delta = max(sus_delta, SUSPICION_HARD_FLOOR)
    elif cross == "mild" and allow == "no":
        sus_delta = max(sus_delta, SUSPICION_NO_FLOOR)
    rec["suspicion"] = max(0, min(SUSPICION_MAX, sus_prev + sus_delta))

    # ── 距离升级 ─────────────────────────────────────
    # 升一级要两个条件：模型判定「这轮做成了那件事」+ 好感够这一级的门票。
    # 缺一个都不升，**只升不降**（身体和记忆不会因为分数掉回去而复原）。
    cfg_levels = levels_of(cfg)
    lv = int(rec.get("level") or 0)
    rose = 0
    if bool(score.get("beat")) and lv < LEVEL_MAX:
        nxt = lv + 1
        gate = int(level_cfg(nxt, cfg).get("gate") or 0)
        if value >= gate:
            lv = nxt
            rose = nxt
            rec["level"] = lv

    # 越线结局：一次就触发
    just_ended = ""
    ending = force_ending or ending_for(value, cfg)
    if ending:
        rec["ending"] = ending
        just_ended = ending

    # 里程碑（2026-11-04 晚）：和结局长得很像，但**不锁数值**。
    # 跨过 50 的那一刻给一段叙事（「在一起」），记下来，回头不再重复。
    # 结局回合不再判里程碑——那一轮要说的是收场，不是开工。
    just_milestone = ""
    if not ending:
        mk = milestone_for(value, rec, cfg)
        if mk:
            rec["milestone"] = mk
            just_milestone = mk

    # 档位：升档立即，降档连续 DOWN_CONFIRM 轮才认
    cur_key = str(rec.get("tier") or "")
    new_t = tier_for(value, cfg) or {}
    changed = False
    if new_t.get("key") != cur_key:
        cur_t = next((t for t in (cfg.get("tiers") or [])
                      if t.get("key") == cur_key), None)
        cur_min = int(cur_t.get("min") or 0) if cur_t else 0
        new_min = int(new_t.get("min") or 0)
        if new_min > cur_min:                 # 升档（或升回来）：立即
            rec["tier"] = str(new_t.get("key") or "")
            rec["down"] = 0
            changed = True
        else:                                 # 掉档：要连续确认
            rec["down"] = int(rec.get("down") or 0) + 1
            if rec["down"] >= DOWN_CONFIRM:
                rec["tier"] = str(new_t.get("key") or "")
                rec["down"] = 0
                changed = True
    else:
        rec["down"] = 0

    hist = rec.get("hist") if isinstance(rec.get("hist"), list) else []
    hist.append({"d": applied, "r": reason,
                 "ts": (("第%d天" % int(game_day)) if game_day else "")})
    rec["hist"] = hist[-HIST_KEEP:]
    rec["value"] = value

    # 对外报**生效档位**（滞回扣着的那个），不是按值现算的——不然注入和
    # 尾行会先一步换档，玩家看到她态度跳来跳去。
    eff_key = str(rec.get("tier") or "")
    eff_t = next((t for t in (cfg.get("tiers") or [])
                  if t.get("key") == eff_key), None) or new_t
    tv = _tier_view(eff_t, lv)
    gauge = intimacy_gauge(lv, value, _card_of(line_key), cfg)
    res = {"applied": applied, "active": True, "mode": MODE_RAID, "value": value,
           "tier": eff_key, "changed": changed,
           "tierName": tv["name"] or str(eff_t.get("name") or ""),
           "level": lv, "levelMax": LEVEL_MAX,
           "levelName": level_name(lv, cfg, _card_of(line_key)),
           "intimacy": gauge,
           "milestone": str(rec.get("milestone") or ""),
           "just_milestone": just_milestone,
           "excite": int(rec.get("excite") or 0),
           "exciteName": excite_name(rec.get("excite"), cfg),
           "in_scene": bool(rec.get("scene")),
           "act": act_key, "just_orgasm": just_orgasm,
           "orgasms": total_orgasm,
           "orgasmMax": oh["max_orgasm"],
           "sceneCapped": False,
           # 冷却（2026-11-05）：还剩几轮到不了。前端据此在进度条上标
           # 「缓一缓」，玩家才知道不是数值坏了。
           "recover": recover,
           "exciteCap": _recover_cap(recover, oh["max"]) if recover > 0 else oh["max"],
           # 开发度（2026-11-05）：五部位原值 + 每部位档名 + 总百分比。
           # 面板要「当前/500」，演员要「她身上哪里被开发到什么程度」。
           "dev": {k: int(rec.get("dev", {}).get(k) or 0) for k in DEV_KEYS},
           "devNames": {k: dev_name(rec.get("dev", {}).get(k), cfg)
                        for k in DEV_KEYS},
           "devDelta": dev_gain,
           "devHit": dev_hit,
           "devHook": dev_hook,
           "devTotal": body_dev(rec.get("dev"), cfg),
           "devMax": dev_cfg(cfg)["max"],
           "devPct": body_dev(rec.get("dev"), cfg),
           "devBody": body_dev(rec.get("dev"), cfg),
           "devAllFull": dev_all_full(rec.get("dev"), cfg),
           "sensitivity": round(sens, 2),
           "forced": bool(forced_now),
           "rose": rose, "arousal": int(rec.get("arousal") or 0),
           "arousalName": arousal_name(rec.get("arousal"), cfg),
           "cross": cross, "allow": allow, "crossN": int(rec.get("cross_n") or 0),
           "corrupt": int(rec.get("corrupt") or 0),
           "corruptName": corrupt_name(rec.get("corrupt"), cfg),
           "corruptDelta": int(rec.get("corrupt") or 0) - prev_corrupt,
           "submit": int(rec.get("submit") or 0),
           "submitName": submit_name(rec.get("submit"), cfg),
           "submitDelta": int(rec.get("submit") or 0) - prev_submit,
           "suspicion": int(rec.get("suspicion") or 0),
           "suspicionName": suspicion_name(rec.get("suspicion"), cfg),
           "suspicionDelta": int(rec.get("suspicion") or 0) - sus_prev,
           "ending": str(rec.get("ending") or ""),
           "mercy": mercy_left(rec), "mercyMax": MERCY_MAX,
           "just_ended": just_ended, "reason": reason}

    # 成就（2026-11-04）：只认确定性事实，判定在 `achievements` 里。
    # 放在最后——升级、结局、越界次数这一刻才都定下来了。
    from app.features.persona import achievements
    fresh = achievements.check(rec, res, cfg, _card_of(line_key))
    if fresh:
        achievements.mark(rec, fresh)
        res["ach"] = fresh

    ent["affection"] = rec
    _save_entry(line_key, ent)
    return res


def rollback_last(line_key):
    """把最近一次 settle 的效果整体退回去（2026-11-04 回退功能）。

    实现靠 settle 动手前的 `_prev` 快照：整份记录原样换回去，不逐字段
    倒推。**只支持一级**——再上一轮的快照早被这轮盖掉了，这是设计：
    回退是「发错了救一下」，不是时光机。

    返回还原后的状态 dict（和 settle 的返回同构，调用方可直接回给前端
    刷新状态条）；没有可退的（自由模式没结算过 / 结局定格轮 / 已经退过）
    返回 None。历史和归档的删除不归这里管——在 `persona.rollback_last_turn`。
    """
    ent = _entry(line_key)
    if not ent:
        return None
    rec = ent.get("affection")
    if not isinstance(rec, dict) or "_prev" not in rec:
        return None
    prev = rec.pop("_prev")
    ent["affection"] = prev
    _save_entry(line_key, ent)
    cfg = load_config()
    card = _card_of(line_key)
    lv = int(prev.get("level") or 0)
    value = int(prev.get("value") or 0)
    return {"applied": 0, "rolled_back": True, "active": True,
            "mode": str(prev.get("mode") or MODE_RAID), "value": value,
            "tier": str(prev.get("tier") or ""),
            "tierName": str((tier_for(value, cfg) or {}).get("name") or ""),
            "level": lv, "levelMax": LEVEL_MAX,
            "levelName": level_name(lv, cfg, card),
            "arousal": int(prev.get("arousal") or 0),
            "arousalName": arousal_name(prev.get("arousal"), cfg),
            "excite": int(prev.get("excite") or 0),
            "in_scene": bool(prev.get("scene")),
            "corrupt": int(prev.get("corrupt") or 0),
            "corruptName": corrupt_name(prev.get("corrupt"), cfg),
            "corruptDelta": 0,
            "submit": int(prev.get("submit") or 0),
            "submitName": submit_name(prev.get("submit"), cfg),
            "submitDelta": 0,
            "suspicion": int(prev.get("suspicion") or 0),
            "suspicionName": suspicion_name(prev.get("suspicion"), cfg),
            "suspicionDelta": 0,
            "ending": str(prev.get("ending") or ""),
            "milestone": str(prev.get("milestone") or ""),
            "just_ended": "", "just_milestone": ""}


# ── 注入与展示 ────────────────────────────────────────

# 场外能翻到多深（2026-11-03）：给主模型一个**事实**——她现在让你看到哪一层。
# 代码只报事实，写不写、写多深、翻到什么，全交给模型判断。
# 2026-11-04：从「绑好感档位」改成「绑距离层级」。以前好感一过 20 就说
# 「几乎不再藏了」，可她连你的手都没碰过——场外那段当场穿帮。
_DEPTH_BY_LEVEL = {0: "low", 1: "low", 2: "mid", 3: "mid", 4: "high", 5: "high"}
# 老调用（传档位 key）的映射，保留兼容
_DEPTH_LEVEL = {
    "miffed": "low", "cold": "low", "forced": "low", "fallen": "low",
    "normal": "mid", "touch": "mid",
    "start": "high", "care": "high", "full": "high",
}
_DEPTH_TEXT = {
    "low": "她**不打算让你看到什么**——你能翻到的只有她无所谓的东西"
           "（外卖单、没关的屏幕、随手扔的衣服）。往深里翻，她会当成冒犯。",
    "mid": "她**允许你看到一部分**——衣柜、书桌、写了一半的东西会自然落进"
           "你眼里；真正私密的还锁着。",
    "high": "她**几乎不再藏了**——速写本、旧照片、她偷偷留着的东西，"
            "都摆在你翻得到的地方。",
}


def depth_hint(level):
    """按**距离层级**给出「她现在让你看到多深」。未知返回空串——
    多注入一句反而会被模型当成硬规则。"""
    if isinstance(level, str) and not level.strip().isdigit():
        return _DEPTH_TEXT.get(_DEPTH_LEVEL.get(level.strip(), ""), "")
    try:
        lv = int(level)
    except (TypeError, ValueError):
        return ""
    return _DEPTH_TEXT.get(_DEPTH_BY_LEVEL.get(lv, ""), "")


def _tier_view(t, level):
    """这一档在你现在这个距离上该怎么念。

    前四档的原文案写的是**身体进度**（「界限已经松了」「开始凿」），
    那是距离 4~5 级才成立的画面。距离还没到的时候只有感情，
    用 `prompt_soft`（用户随时可以改），没有 soft 版就退回原文。
    """
    t = t if isinstance(t, dict) else {}
    try:
        lv = int(level or 0)
    except (TypeError, ValueError):
        lv = 0
    if lv >= 4:
        return {"name": str(t.get("name") or ""),
                "prompt": str(t.get("prompt") or "")}
    soft_name = str(t.get("name_soft") or "").strip()
    soft_txt = str(t.get("prompt_soft") or "").strip()
    return {"name": soft_name or str(t.get("name") or ""),
            "prompt": soft_txt or str(t.get("prompt") or "")}


def _can_cross(value, level, arousal, cfg=None):
    """**双轴门槛**：以你们现在的进度，她接不接得住。

    2026-11-04 深夜改法——这是整套机制最重要的一处。旧版是单轴的：

        value >= guard - arousal // 5

    也就是说**冲动从来不是门槛**，只是给好感打个 -5~-20 的折扣。结果就是
    用户实测到的那个毛病：好感 40、冲动 0，`40 >= 15` 成立，她「挡不住」，
    玩家可以直接推倒——「好感够了就能做爱」，中间没有气氛这一环。

    现在两条都要过：

        value >= 这一级的 gate   （羁绊够不够）
        arousal >= 这一级的 arousal_gate   （她此刻想不想要）

    想推倒她得多堆几轮气氛：喝酒、独处、触碰、情话、深夜，每轮还会自然
    回落 15——所以「今天晚上推不了」是真的推不了，得先把气氛拱起来。

    这两个都成立只是「她能接得住」，**不是「她一定答应」**：她还是可以
    装没听懂、可以绕、可以嘴上说不要身体不躲。判定权始终在模型手里。

    **压迫模式（2026-11-05）**：`_ensure` 之后 `settle` 会把 `forced` 标进
    `res`，注入层据此换一套说法。这里不掺和——好感门槛照旧是门槛，
    压迫戏也不该白给。
    """
    lc = level_cfg(level, cfg)
    gate = int(lc.get("gate") or 0)
    agate = lc.get("arousal_gate")
    if agate is None:
        # 老配置没这个字段：退回旧单轴判法（至少不要让老配置炸掉）
        guard = int(lc.get("guard") or 0)
        return int(value or 0) >= guard - int(arousal or 0) // 5
    return (int(value or 0) >= gate
            and int(arousal or 0) >= int(agate))


# ── 压迫模式（2026-11-05）──────────────────────────────
#
# 用户原话：「好感度低 + 堕落值 + 高潮，就可以写这种有点屈辱的、有点强迫的
# 感觉，因为都是不同的玩法」。
#
# 为什么需要它单独一层，而不是让模型自己看着办：原来的注入是**双轴门槛**
# 的教学式写法——「感情够 + 气氛够才接得住」，「接不住」时注入会说「她挡得
# 住，越界她躲得开，也说得出口」。这句话和「她堕落 60」同时出现时，模型
# 手里是两条互相打架的指令，最后写出来的通常是半推半就的温吞水。
#
# 所以这里给一道**显式覆盖**：三件事同时成立时，机制层面承认这一场是压迫戏，
# 注入换成那一套说法，并把笔法层切到 `forced` 轴。
#
# 三个条件缺一不可：
#   · 好感低  —— 「她愿意」这个托词不成立，她要的不是你
#   · 堕落高  —— 她已经被弄坏了一截，不会真的翻脸走人
#   · 气氛/身体在动 —— 这一拍真的会发生（光有前两个只是「她怕你」）
#
# 缺一样都不算：好感低 + 堕落也低 → 她挡得住，就是普通的越界被拒；
# 堕落高但气氛没起来 → 她还没到那一步，硬写就是无来由的崩塌。

def forced_cfg(cfg=None):
    """压迫模式的门槛配置。配置坏了就用兜底值，机制不能因配置挂掉。"""
    cfg = cfg or load_config()
    raw = cfg.get("forced")
    if not isinstance(raw, dict):
        raw = DEFAULT_CONFIG.get("forced") or {}

    def _i(k, dv):
        try:
            return int(raw.get(k, dv))
        except (TypeError, ValueError):
            return dv

    steps = raw.get("corrupt_steps")
    if not isinstance(steps, list) or not steps:
        steps = (DEFAULT_CONFIG.get("forced") or {}).get("corrupt_steps") or []
    try:
        steps = sorted(int(x) for x in steps)
    except (TypeError, ValueError):
        steps = [25, 50, 70, 90]
    return {"value_max": _i("value_max", 20),
            "corrupt_min": _i("corrupt_min", 45),
            "arousal_min": _i("arousal_min", 30),
            "discount": _i("discount", 0),
            "corrupt_steps": steps}


def corrupt_stage(corrupt, cfg=None):
    """堕落跨到第几档（0~4）。跨一档，压迫模式的门槛降一次。"""
    co = int(corrupt or 0)
    n = 0
    for step in forced_cfg(cfg)["corrupt_steps"]:
        if co >= int(step):
            n += 1
    return n


def forced_arousal_min(corrupt, cfg=None):
    """这一档堕落对应的冲动门槛。第一次要堆满气氛，第二次只要一半。"""
    fc = forced_cfg(cfg)
    floor = max(0, fc["arousal_min"] - corrupt_stage(corrupt, cfg) * fc["discount"])
    return floor


def is_forced(value, corrupt, arousal=0, excite=0, cfg=None):
    """这一拍是不是压迫戏。**只在攻略模式里判**（调用方保证）。"""
    fc = forced_cfg(cfg)
    return (int(value or 0) < fc["value_max"]
            and int(corrupt or 0) >= fc["corrupt_min"]
            and (int(arousal or 0) >= forced_arousal_min(corrupt, cfg)
                 or int(excite or 0) > 0))


def forced_progress(corrupt, arousal=0, cfg=None):
    """压迫模式给面板看的进度：她已经被推到哪一档、还差多少冲动。

    返回 `{on, stage, need, gap}`——`gap` 为 0 表示现在就能进这一场。
    """
    fc = forced_cfg(cfg)
    stage = corrupt_stage(corrupt, cfg)
    need = forced_arousal_min(corrupt, cfg)
    gap = max(0, need - int(arousal or 0))
    return {"on": int(corrupt or 0) >= fc["corrupt_min"],
            "stage": stage, "need": need, "gap": gap}


def forced_gap(corrupt, arousal=0, cfg=None):
    """压迫模式还差多少冲动。已经够了返回 0。

    单独给一个函数是因为注入里那句要**说具体**（「还差 8 点」），
    但只用得上一个数，不用把整个 dict 搬过去。
    """
    return forced_progress(corrupt, arousal, cfg)["gap"]




def _cross_gap(value, level, arousal, cfg=None):
    """**当前这一级**还差多少才接得住。返回 `(缺羁绊, 缺冲动)`。

    和 `_need_to_cross` 的分工（2026-11-04 深夜拆开）：
      - `_cross_gap`    —— 「这一轮她挡不挡得住」。`_can_cross` 的判据，
                          缺口也是按**当前级**算，因为问的是「现在能不能做」。
      - `_need_to_cross` —— 「升到下一级还差什么」。面板和结论句用，
                          按**下一级**门槛算，因为问的是「再往前一步」。
    这两个数字一样，语义差一整级。混用一次就会让注入说错话。
    """
    lc = level_cfg(level, cfg)
    dv = max(0, int(lc.get("gate") or 0) - int(value or 0))
    ag = lc.get("arousal_gate")
    da = 0 if ag is None else max(0, int(ag) - int(arousal or 0))
    return dv, da


def _need_to_cross(value, level, arousal, cfg=None):
    """离「再往前一步」还差什么。返回 `(缺羁绊多少, 缺冲动多少)`，都够是 (0, 0)。

    2026-11-04 深夜修正：这里原来算的是**当前这一级**的门槛，
    也就是「以现在的进度她接不接得住」。但面板和注入里那句话说的是
    「再往前一步」——玩家想知道的是**升到下一级**还差什么。
    两者差整整一级：站在 lv1、羁绊 15、冲动 12 时，
    按当前级算是「差 0 / 差 8」（看着快到了），按下一级算才是
    「差 5 / 差 23」——这才是真实的距离。

    已经到顶（lv 是最高一级）时没有「下一级」，退回按当前级算，
    免得报一个不存在的门槛。
    """
    lv = int(level or 0)
    try:
        lv = max(0, min(LEVEL_MAX, lv))
    except (TypeError, ValueError):
        lv = 0
    target = lv + 1 if lv < LEVEL_MAX else lv
    return _cross_gap(value, target, arousal, cfg)



def injection_block(res, cfg=None):
    """主对话（第二段）系统头里追加的那段。自由模式返回空串。"""
    if not isinstance(res, dict) or not res.get("active"):
        return ""
    if res.get("schema") == V2_SCHEMA:
        return _v2_injection(res)
    cfg = cfg or load_config()
    lines = ["## 你们现在到这一步了（系统按状态结算的事实，照这个演，不要自己改）", ""]
    value = int(res.get("value") or 0)
    if res.get("ending") and not res.get("just_ended"):
        # 结局已定格（切模式回来接着演的线）：维持结局情绪，不再结算
        ec = ending_cfg(res["ending"], cfg)
        lines.append("剧情已经停在结局【%s】，关系不会再变。" % (ec.get("name") or ""))
        txt = str(ec.get("prompt") or "").strip()
        if txt:
            lines += ["", txt]
        return "\n".join(lines)
    if res.get("just_ended"):
        ec = ending_cfg(res["just_ended"], cfg)
        lines.append("**剧情到达结局：【%s】**" % (ec.get("name") or ""))
        txt = str(ec.get("prompt") or "").strip()
        if txt:
            lines += ["", txt]
        lines += ["", "这是收场回合：把这段结局剧情演完、收住。"]
        return "\n".join(lines)

    # 里程碑（2026-11-04 晚）：不是收场。**必须和历史结局撇干净**——
    # 模型见过太多「关系确立 = 全文完」的收尾，这里要把话说死。
    if res.get("just_milestone"):
        mc = milestone_cfg(res["just_milestone"], cfg)
        lines.append("**关系走到里程碑：【%s】**" % (mc.get("name") or ""))
        txt = str(mc.get("prompt") or "").strip()
        if txt:
            lines += ["", txt]
        lines += ["", "这一轮把这一刻演出来。**这不是收场**：故事接着往下走，"
                      "数值照常结算，后面还有日子要过——别写「全剧终」那种收尾。"]

    lv = int(res.get("level") or 0)
    # 不报好感数字：好感和「进度」本来就可以不同步（好感够了但没做成事，
    # 你们还是原来那一步）。两个数字一起摆出来，模型会纠结该信哪个。
    lines.append("关系：【%s】  她对你的感觉：【%s】"
                 % (res.get("levelName") or "?", res.get("tierName") or "?"))
    lp = str(level_cfg(lv, cfg).get("prompt") or "").strip()
    if lp:
        lines += ["", lp]

    # 这一刻的气氛：冲动决定「她此刻想不想」，双轴门槛决定「接不接得住」
    ar = int(res.get("arousal") or 0)
    ex = int(res.get("excite") or 0)
    can = _can_cross(value, lv, ar, cfg)
    co = int(res.get("corrupt") or 0)
    # 压迫模式（2026-11-05）：三件事同时成立才算——好感低、堕落高、气氛在动。
    # 判定放在注入里做而不是 settle 里，是因为它**随这一轮的气氛变**：
    # 同一段堕落，冲动掉下来这一场就不是压迫戏了，下一轮拱起来又是。
    forced = is_forced(value, co, ar, ex, cfg)

    # 档位文案按**生效档位**取（res["tier"]），不能用 tier_for(value)——
    # 降档滞回期间两者不一致，会提前把新档位的语气漏给模型。
    #
    # 2026-11-04 深夜：**在场景里（高潮值 > 0）且这个档位有 `prompt_intimate`，
    # 就改用做爱版文案**。这是「露骨方向」最关键的一处改动——旧版只按距离
    # 挑 soft/荤两版，导致「关系冷着她还让你做」这件事根本没有文案支撑，
    # 模型只能自己往「她不情愿→你该停」的方向找补。现在 cold / fallen 都有
    # 自己那一版：做了，但冷着做、麻木地做。
    t = next((x for x in (cfg.get("tiers") or [])
              if x.get("key") == res.get("tier")), None) or tier_for(value, cfg) or {}
    # 压迫戏的档位文案另取一套（2026-11-05）：`prompt_intimate` 是写给
    # 「她其实愿意」的那条线的（「她什么都要，也什么都敢要」），这一场用那句
    # 就没有屈辱可言了。有 `prompt_forced` 就用它，没有退回原文案——
    # 老配置不改也能跑。
    intimate = str(t.get("prompt_intimate") or "").strip()
    t_forced = str(t.get("prompt_forced") or "").strip()
    if ex > 0 and forced and t_forced:
        tv = {"name": str(t.get("name") or ""), "prompt": t_forced}
    elif ex > 0 and intimate:
        tv = {"name": str(t.get("name") or ""), "prompt": intimate}
    else:
        tv = _tier_view(t, lv)
    txt = tv["prompt"].strip()
    if txt:
        lines += ["", txt]
    hint = depth_hint(lv)
    if hint:
        lines += ["", "（她现在让你看到多深：%s）" % hint]

    # 门槛这一句要**说具体**：只写「她挡得住」等于什么都没说，
    # 模型不知道差的是感情还是气氛，只能瞎猜。
    dv, da = _need_to_cross(value, lv, ar, cfg)
    if ar >= 35 and value < 0:
        # 负分档（2026-11-04）：她这时候不可能「有点乱到会绕」——气还没消，
        # 冲动高也只是把火拱得更旺。原来的暧昧句会让模型演成「半推半就」，
        # 和这几档「一路挡掉身体靠近」的文案打架。这里只纠方向，不判结果。
        #
        # 2026-11-04 深夜补：负分档**不是清教徒**。cold / fallen 有
        # `prompt_intimate` 那一版——如果已经在场景里，就是「做了，但冷着做 /
        # 麻木地做」。这里只纠正「被动情」的误读，不禁止场景本身。
        if ex > 0:
            lines += ["", "（她心里是有波动的，但那不是心动——是气，是失望，是还没算完的账。"
                          "这一场可以是她让了、认了、或者根本不在乎了；但别写成她动情。）"]
        else:
            lines += ["", "（她心里是有波动的，但那不是心动——是气，是失望，是还没算完的账。"
                          "别把这点波动演成愿意。）"]
    elif forced:
        # 压迫模式（2026-11-05）：**顶掉**「她挡得住」和「她接得住」两句。
        # 这两句和「她已经堕落成这样」同时出现时，模型只能写半推半就，
        # 那正好是最没劲的写法。这里只陈述事实，不催它写，写多狠仍由它判。
        gap = forced_gap(co, ar, cfg)
        tail = ("门槛还差 %d 点冲动" % gap) if gap else "这一场现在就能开"
        lines += ["", "（这一拍不是她愿意的。她心里清楚你不是她想要的那种人——"
                      "可她已经被弄成现在这样了，拦不住的是她自己的反应。%s。"
                      "写的时候把这两件事分开：嘴上、眼里在拒，身上在应，"
                      "中间那道裂缝才是这一场的看点。）" % tail]
    elif can:
        # 已经接得住了（当前这一级门槛过了）。这里**不再报「还差多少」**——
        # 那句数字现在算的是「升到下一级还差什么」（见 `_need_to_cross`），
        # 和「这一轮能不能做」不是一回事，混在一起说模型会以为还不能。
        lines += ["", "（她这会儿接得住：感情够，气氛也到这儿了。"
                      "这个状态下的她可能主动——先开口、先靠近、先留下你。）"]
    else:
        # 只在「接不住」的时候报缺口。数字是当前这一级的门槛，
        # 也就是「她要答应，你还得补多少」。
        cdv, cda = _cross_gap(value, lv, ar, cfg)
        gap = []
        if cdv:
            gap.append("感情还差 %d 点" % cdv)
        if cda:
            gap.append("这会儿的气氛还差 %d 点（冲动会每轮回落，得自己拱）" % cda)
        lines += ["", "（她挡得住——%s。这个状态下越界，她躲得开，也说得出口。"
                      "她不会一上来就把门关死：多半是先按住你的手、说一句「等一下」，"
                      "把话头岔开，或者干脆装作没听懂。）" % "、".join(gap or ["两样都还差点"])]


    if res.get("cross"):
        if res.get("cross") == "hard":
            lines += ["", "（她刚才明确表示不愿意，你还是继续了。她现在的反应不是害羞，"
                          "是怕，或者恼。）"]
        elif str(res.get("allow") or "") == "no":
            lines += ["", "（她拒绝了。这一轮她不会松口——除非你先退回到安全的位置。）"]
        elif forced:
            # 压迫场里「没明确答应也没走开」不是暧昧，是**拦不住**。
            # 同一句原文在别的场合最好看，在这里会把屈辱改写成半推半就。
            lines += ["", "（她没答应，也没能走开。这一刻她脸上的东西不是欲拒还迎，"
                          "是「怎么会这样」——写她的表情和呼吸，别写她配合。）"]
        else:
            lines += ["", "（她没有明确答应，也没有走开。这个状态最难看也最好看。）"]

    # 一条硬约束：不许每轮都给干脆答案
    lines += ["", "（怎么反应由你演，但**别每轮都给干脆的答案**：她可以装没听懂、可以反问、"
                  "可以嘴上说不要但没躲、可以答应完自己后悔。真实的犹豫比干脆的拒绝好看。）"]

    # ── 压迫戏的主旋律（2026-11-05）────────────────────────
    # 上面那句「别给干脆答案」在压迫场里方向是反的：那一场**必须要有一个
    # 干脆的拒绝**——她得真的不愿意，屈辱才立得住。所以这里给它一道覆盖，
    # 并把「她不知道自己要什么」改写成「她知道自己不要什么」。
    if forced:
        lines += ["", "（**这一场的主旋律是屈辱，不是甜。** 和上面那句相反："
                      "这一场**必须有一个明确的、具体的拒绝**——她别过脸、她说「不要」、"
                      "她推着你的胸口说「松开」，而且要写实，不要写成「她挣扎了一下」。"
                      "她清楚自己在被怎么对待，别让她中途变成心甘情愿。"
                      "快感是加在她身上的，不是她要的：她会为自己的反应感到羞耻，"
                      "这个羞耻比快感更该被写出来。）"]
        lines += ["", "（事后必须留痕：她躲开、不说话、去洗手、第二天不敢看你，"
                      "或者把被弄乱的衣服一件件穿回去、穿得很慢。这一场不会因为结束就不存在。"
                      "**别写事后温存**——那是另一条线的写法。）"]

    # ── 反客为主（2026-11-04 晚，用户要的；深夜调阈值）────────
    # 冲动和**高潮值**都会把她往「自己先动」的方向推：冲动是「她此刻想要」，
    # 高潮值是「这一场里她已经到了」。两个都高的时候，她不该还躺在那里
    # 等他下一步——那样再高的数值也只是个装饰。
    #
    # 深夜调整：旧阈值（冲动 75 / 高潮 60 就「可能会」）太松——她第一次做
    # 的时候不该就自己坐上来。现在分两档，而且**必须先过了双轴门槛**。
    #
    # 2026-11-05 压迫场里**整段跳过**：那一场她不是「想要」，是自己先动
    # 就等于把屈辱线写成了甜线。她能做的极限是身体先贴上去再自己停下、
    # 骂自己一句——这个张力放在 `forced` 那段里写，不走「反客为主」。
    if can and value >= 0 and not forced:
        lead = ""
        if ar >= 88 or ex >= 85:
            lead = "will"
        elif ar >= 65 or ex >= 55:
            lead = "may"
        if lead == "will":
            lines += ["", "（她这会儿不是在等你。**这一轮大概率由她先动**——先开口、先凑过来、"
                          "先伸手，动作比她平时快，也比平时不客气。她已经顾不上谁先谁后了，"
                          "你别抢着替她做决定；她要什么就让她自己说出来、自己做到。）"]
        elif lead == "may":
            lines += ["", "（她有可能会自己先动一下——不保证，但别把她写成只能被动等着。"
                          "她伸手、她凑近、她说出那句平时不会说的话，都算。）"]

    # ── 冲动满格：她主动推进（2026-11-06 用户点名）────────────
    # 用户原话：「冲动值已经满 100，已经忍不住了，那她是不是把你带到小巷
    # 那边？是不是就已经想要给你？结合好感度，能抱了就会过来抱你。」
    #
    # 所以这一条**不看双轴门槛**（`_can_cross` 判的是「他能不能推倒她」），
    # 只看她自己有多想要 + 她的身体进度到哪一步：想要到顶了，她会主动做到
    # 自己这一步允许的范围——能抱就抱、能亲就亲、做过了就直接挑明。
    # 压迫场里不给：那一场她不是「想要」。
    if ar >= AROUSAL_MAX and not forced:
        lv_now = int(res.get("level") or 0)
        # 她这一步能主动到哪儿：按身体进度给上限，别越级。
        if lv_now >= 5:
            reach = "做到底、自己脱、自己坐上来"
        elif lv_now >= 3:
            reach = "主动亲、拉你的手、把身体贴上来"
        elif lv_now >= 1:
            reach = "主动抱你、牵你的手、把脸埋过来"
        else:
            reach = "只是靠近、找由头碰一下"
        lines += ["", "（**她这会儿已经忍不住了。** 不是「等你来」，是**她要**。"
                      "这一轮让她先动、主动往前推：她会自己找地方（拉你去没人的地方、"
                      "把你按在墙上、把门关上），会说出平时不会说的话。"
                      "以你们现在这一步，她能主动做到的是「%s」——到这儿为止，"
                      "再往上要你接。她一边做一边知道自己在做什么，"
                      "别写成她「不小心」或者「顺势」。）" % reach]

    # 高潮值（2026-11-04 深夜）：只在场景里报。报的是「她身上正发生到什么
    # 程度」，五档正文直接是身体信号，写的时候照抄那个层次就行。
    if ex > 0:
        el = orgasm_level(ex, cfg)
        en = str(el.get("name") or "")
        ep = str(el.get("prompt") or "").strip()
        if en:
            body = "（这一场进行到现在，她已经到【%s】了。" % en
            if ep:
                body += " " + ep
            lines += ["", body + "）"]

    # 刚高潮（2026-11-04 深夜）：这一拍是**余韵**，不是重新开始。
    # 2026-11-05：如果这一轮编剧同时判了内射（`finish=inside`），就不是
    # 单纯的余韵——用户要的是「她到顶和射精同一拍」，别把射精拆到下一轮。
    jo = int(res.get("just_orgasm") or 0)
    if jo:
        if str(res.get("finish") or "") == "inside":
            lines += ["", "（她刚刚到了一次（第 %d 次），而这一轮**同时射了**。"
                          "把这两件事写在同一拍：她的里面一下一下收紧、声音断掉，"
                          "你在里面跟着跳、一起到；不要写「先到她、下一轮再射」。"
                          "余韵可以留到最后两句。）" % jo]
        else:
            lines += ["", "（她刚刚到了一次（第 %d 次）。**这一轮写的是余韵**：人还软着、"
                          "抖还没停、说不出完整的话。别立刻接着往下推——她想缓，"
                          "或者嘴上说着不行了身体却还缠着你不放，两种都行。"
                          "剩下的空间留到下一轮。）" % jo]
    if res.get("sceneCapped"):
        lines += ["", "（这一场到这儿收住。不是她不想了，是已经累到没力气再要。"
                      "**这一轮要写收尾**：擦、抱、缓过来，或者干脆让她睡过去。"
                      "别再接着写这一场。）"]

    # ── 堕落 / 屈服（2026-11-04 深夜）────────────────────
    # 这两段注入**不写数字**，只写「她现在是个什么状态」——数字是给玩家看的，
    # 模型该看到的是人。堕落那段尤其重要：它是**越界之后唯一的叙事回报**，
    # 拿掉「进局子」之后，戏的张力全落在这里。
    #
    # `co` 开头那段几行前已经取过一次（压迫模式判定要用），这里不再重取。
    su = int(res.get("submit") or 0)
    co_d = int(res.get("corruptDelta") or 0)
    su_d = int(res.get("submitDelta") or 0)
    if co > 0:
        cp = str(corrupt_level(co, cfg).get("prompt") or "").strip()
        if cp:
            lines += ["", "（她被你弄成这样了：%s）" % cp]
    if co_d > 0:
        lines += ["", "（这一轮她又碎了一点。**别写成她突然乐意了**——堕落不是喜欢，"
                      "是她越来越挡不住自己、越来越不想去想了。写那个过程。）"]
    if co_d < 0:
        lines += ["", "（这一轮你把她往回拉了一点。她会缓过来，但那道裂缝还在。）"]
    if su > 0:
        sp = str(submit_level(su, cfg).get("prompt") or "").strip()
        if sp:
            lines += ["", "（她现在对你是什么态度：%s）" % sp]
    if su_d > 0:
        lines += ["", "（她这一轮服软了。服软不等于心甘情愿——把她心里那点不服气留着。）"]
    if su_d < 0:
        lines += ["", "（她这一轮顶回来了。让她硬气一回，别下一句又软下去。）"]
    if str(res.get("cross") or "") == "hard":
        # 越界那一轮专门说一句：堕落是拿关系换来的，不是白得的
        lines += ["", "（她说了不要，你还是继续了。这件事会记在她身上——她也许当下没反抗，"
                      "但那不是同意。堕落值越高，她越不会为了这个跟你吵，可那反而更糟。）"]

    # ── 开发度（2026-11-05）──────────────────────────────
    # 给演员的只有两件事：**她身上哪一处已经被开发到什么程度**，以及
    # **这一档的身体会自己背叛到什么地步**。不给数字当门槛——数字是给玩家
    # 看进度用的，演员要的是画面。
    dev = res.get("dev") if isinstance(res.get("dev"), dict) else {}
    dev_names = res.get("devNames") if isinstance(res.get("devNames"), dict) else {}
    if isinstance(dev, dict) and any(int(dev.get(k) or 0) for k in DEV_KEYS):
        parts = []
        for k in DEV_KEYS:
            v = int(dev.get(k) or 0)
            if v <= 0:
                continue
            parts.append("%s %d（%s）" % (DEV_LABELS.get(k, k), v,
                                          dev_names.get(k) or dev_name(v, cfg)))
        body_v = body_dev(dev, cfg)
        if parts:
            lines += ["", "（她身上被开发到的程度：%s。整体体质 %d（%s）。）"
                      % ("／".join(parts), body_v, dev_name(body_v, cfg))]
        # 取最高的那一处说「这一档会发生什么」——五处分开列太啰嗦，
        # 而演员需要的正是最强的那个信号。
        top_k, top_v, _tn = dev_top(dev, cfg)
        tp = str(dev_level(top_v, cfg).get("prompt") or "").strip()
        if tp and top_v >= 20:
            lines += ["", "（拿%s来说：%s）" % (DEV_LABELS.get(top_k, top_k), tp)]
        if res.get("devDelta"):
            lines += ["", "（这一轮她的身体又往那边走了一步。写的时候要让人看出来"
                          "和上一轮不一样——不是靠她说，是靠那一处的反应变快了。）"]
        if res.get("devAllFull"):
            # 五处全满 = 体质 100%。这是攻略模式压过自由模式最直接的一段：
            # 没有数值体系的地方，演不出「碰一下就不行了」这件事。
            lines += ["", "（**她身上已经没有一处是没被开发过的了。** 这一档碰一下就会"
                          "起反应：皮肤先热，水自己出来，腰跟着手走。她会主动——"
                          "不是装出来的主动，是被身体推着走，自己都拦不住。"
                          "写的时候让这个「一碰就溃」的落差被看见：她嘴上还可以骂你，"
                          "身体已经先答应了。）"]
            # 怀孕/产后（2026-11-06 用户点名）：体质满格 + 这两个阶段，
            # 反应要再上一个台阶——摸一下就出水、乳头冒汁。
            preg_stage = str(res.get("pregStage") or "").strip().lower()
            if preg_stage in ("mid", "late", "postpartum"):
                lines += ["", "（她现在还在%s。体质已经满格，所以这一档是"
                              "**一碰就出水、一含就冒汁**：光是手掌贴上去，"
                              "那一处就先湿了；吸一下，奶水自己就出来。"
                              "她自己也知道，所以会羞、会遮，身体却更诚实。）"
                          % ("孕中期" if preg_stage == "mid"
                             else ("孕晚期" if preg_stage == "late"
                                   else "产后"))]
        # 编剧给的勾子（2026-11-05）：这一轮她身体先失控的那个瞬间。
        # 直接当成「这一拍要写的事」交给演员——不是建议，是素材。
        hook = str(res.get("devHook") or "").strip()
        if hook:
            lines += ["", "（这一拍她的身体先了一步：%s。写出来，别总结成"
                          "「她有点动情」——要写她在什么场合、身体怎么先背叛、"
                          "她怎么试图掩饰或者掩饰不住。）" % hook]
        elif dev_stage(top_v, cfg) >= 3:
            # 只在**这一轮没有具体勾子**时才给这句泛泛的。有勾子的时候两句话
            # 说的是同一件事，叠在一起会让演员把注意力摊平（实测出来是
            # 三段都在讲「她会自己贴上来」，正文反而没细节）。
            lines += ["", "（这一档她会在**不相干的时候发起作来**：看到别人亲近、"
                          "闻到你的味道、坐得久了一点，都能让她当场软掉。"
                          "这种勾子不用等他先动手，她自己会找个由头凑过来。）"]

    # ── 戒备（2026-11-05，模糊档，不报数字）────────────────
    # 玩家在面板上看到的是档名（犯嘀咕/起疑/戒备），模型看到的这句也一样
    # 不带数字——「她开始琢磨你图什么」比「戒备 23」更像一个人。
    # 降价台词要和好感档位的文案叠着读：戒备是「他图什么」，好感是「她烦不烦他」，
    # 两件事可以同时成立。
    su_v = int(res.get("suspicion") or 0)
    su_d = int(res.get("suspicionDelta") or 0)
    if su_v >= 30:
        lines += ["", "（她现在对你有明显的戒备：你的好她接着，但心里一直挂着「他到底想干什么」。"
                      "眼神会躲、话题会岔、身体接触会退。这时候他说什么她都先过一遍脑子——"
                      "他得用**行动**给她一个说法，说破嘴皮子没用。）"]
    elif su_v >= 20:
        lines += ["", "（她开始琢磨你对她的好到底图什么了。对你的投入她会迟疑着收下，"
                      "收下之后反而不自在。她想听你亲口把事情说清楚——或者看你做不做得到。）"]
    elif su_v >= 10:
        lines += ["", "（她有点在意你为什么对她这么好。没到反感的程度，甚至有点受用——"
                      "但那点「无事献殷勤」的嘀咕压不下去了，问出来的话会带刺。）"]
    if su_d >= 8:
        lines += ["", "（你这轮的做法让她心里那根弦绷紧了一截。她会记住这件事——"
                      "下次再这样，就不是嘀咕了。）"]
    elif su_d <= -8:
        lines += ["", "（你这一轮把她的戒备卸下去了一点。她自己也说不清为什么松了口气。）"]

    if res.get("rose"):
        lines += ["", "（你们的关系刚刚往前跨了一步，到了【%s】。这一步要有实感——"
                      "她的某个反应、某句话，得和之前不一样。）"
                  % (res.get("levelName") or "")]
    if res.get("changed"):
        lines += ["", "（你们的关系刚刚跨进【%s】这一档——这一轮开始，"
                      "她对你的态度要和之前**明显不一样**，转折要自然。）"
                  % (res.get("tierName") or "")]
    reason = str(res.get("reason") or "").strip()
    applied = int(res.get("applied") or 0)
    if applied and reason:
        lines += ["", "（刚才那件事：%s。）" % reason]

    # 压迫模式的进度（2026-11-05）：**给玩家看的那句**不走这里，这里只
    # 告诉演员「这一条路还没关」。跨一档堕落，门槛降一次——她越是被弄成
    # 这样，下一次越容易，这是这套玩法能反复玩下去的核心。
    if co > 0:
        fp = forced_progress(co, ar, cfg)
        if fp["on"]:
            stage_word = ("第一次" if fp["stage"] == 0
                          else "已经走过 %d 次" % fp["stage"])
            lines += ["", "（她能被你推到这一步，%s。堕落每往上走一档，"
                          "下一回需要的气氛就少一截——这个门槛不该被说出来，"
                          "但你的演法该让它自己显出来。）" % stage_word]
    return "\n".join(lines)


def tail_line(res):
    """QQ 回复尾部追加的状态块。

    2026-11-04 早先的版本**不报数字**（怕玩家算账）；当天晚些时候用户拍板
    反过来要数字：「看到数值浮动才有成就感」。所以数值**一行一个**，
    正数不带加号、负数才带负号。

    格式（当日四次修订）：`第 3 级 / 共 5 级` 也是行话——玩家不懂「级」是量什么，
    要的是能直接读懂的词。关系行只留**关系叫什么**；第四次修订（同日）把
    「好感 21」换成 **`亲密 21/30 · 还差 9`**——用户报「看不出怎么触发后续
    剧情」，只给档名不够，得让「离下一档多远」直接读得出来：

        ❤ 关系 家里的人
        气氛 平静
        亲密 21/30 · 还差 9
        冲动 0

    越界那一轮气氛让位给「她退开了」——那轮的信号是「她退开了」，不是气氛；
    数字照给，因为这一轮的掉分正是要看的东西。
    """
    if not isinstance(res, dict) or not res.get("active"):
        return ""
    if res.get("schema") == V2_SCHEMA:
        return _v2_tail(res)
    ending = str(res.get("ending") or "")
    if ending:
        # 只剩进局子一种结局了（毕业 2026-11-04 晚退休）；老档若还留着
        # graduated，照样给个标记，别让它变成「❤ 已结局【】」这种空壳。
        mark = {"graduated": "🎓", ENDING_JAIL: "🚨"}.get(ending, "❤")
        name = (ending_cfg(ending, load_config()) or {}).get("name") or "结局"
        return "%s 已结局【%s】" % (mark, name)
    lname = res.get("levelName") or level_name(int(res.get("level") or 0)) or "?"
    head = "❤ 关系 %s" % lname
    if res.get("rose"):
        head += " ↑"
    # 第二行：气氛。越界那一轮不是重点——那轮要说的是「她退开了」。
    if res.get("cross") == "hard":
        mood = "她退开了"
    else:
        ar = arousal_name(res.get("arousal") or 0)
        mood = ("气氛 " + ar) if ar else ""
    if int(res.get("crossN") or 0) > 0:
        part = "被拒 %d 次" % int(res.get("crossN") or 0)
        mood = (mood + " · " + part) if mood else part
    rows = [head]
    if mood:
        rows.append(mood)
    g = res.get("intimacy") or intimacy_gauge(
        res.get("level"), res.get("value"))
    rows.append("亲密 " + str(g.get("label") or int(res.get("value") or 0)))
    rows.append("冲动 %d" % int(res.get("arousal") or 0))
    # 高潮值（2026-11-04 深夜，原「兴奋」）：**只在**场景内出现。
    # 没在进行时这一行不该有——它不是常驻状态条，是「这一场里她到哪了」。
    # 2026-11-05：取消 5 次封顶，次数只报「第 N 次」，不再报分母。
    ex = int(res.get("excite") or 0)
    if ex > 0:
        n = int(res.get("orgasms") or 0)
        rows.append("高潮 %d · 第 %d 次" % (ex, n))
    # 堕落 / 屈服（2026-11-04 深夜）：常驻两行。堕落**只在动了之后**才出现——
    # 「堕落 0」天天挂着像在提醒玩家「你还没下手」，那是压力不是信息。
    co = int(res.get("corrupt") or 0)
    if co > 0:
        rows.append("堕落 %d · %s" % (co, res.get("corruptName") or ""))
        # 压迫模式的进度（2026-11-05）：玩家要看得见「再推几次就降门槛了」，
        # 否则那套递减对他是隐藏机制，等于没用。
        fp = forced_progress(co, res.get("arousal") or 0)
        if fp["on"]:
            if fp["gap"] > 0:
                rows.append("压迫 差 %d 冲动 · 已降 %d 档" % (fp["gap"], fp["stage"]))
            else:
                rows.append("压迫 现在就能开 · 已降 %d 档" % fp["stage"])
    su = int(res.get("submit") or 0)
    if su > 0:
        rows.append("屈服 %d · %s" % (su, res.get("submitName") or ""))
    # 开发度（2026-11-06 改版）：五处被开发过的才报，末尾挂体质。
    # 体质是折出来的，所以它可能比任何单处都低——玩家看这行就知道
    # 「只刷一处推不动体质」。
    dev = res.get("dev") if isinstance(res.get("dev"), dict) else {}
    bits = []
    for k in DEV_KEYS:
        v = int(dev.get(k) or 0)
        if v > 0:
            bits.append("%s %d" % (DEV_LABELS.get(k, k), v))
    if bits:
        mx = int(res.get("devMax") or dev_cfg()["max"])
        pct = int(res.get("devPct") or 0)
        rows.append("开发 " + " · ".join(bits) + "｜体质 %d/%d" % (pct, mx))
        if res.get("devAllFull"):
            rows.append("体质满 · 一碰就出水")
    return "\n".join(rows)


def detail_nodes(line_key):
    """「好感」指令的聊天记录卡片：档案页 + 最近变化页。没开过返回 None。"""
    ent = _entry(line_key)
    rec = record_of(ent)
    if not rec:
        return None
    from app.features.persona import service as persona
    cfg = load_config()
    card = persona.active_card(line_key) or {}
    name = card.get("name") or "她"
    value = int(rec.get("value") or 0)
    mode = str(rec.get("mode") or MODE_FREE)
    ending = str(rec.get("ending") or "")

    head = ["❤ 攻略档案 · %s" % name, ""]
    if mode == MODE_FREE:
        head.append("状态：自由模式（进度封存中）")
    elif ending:
        head.append("状态：已结局【%s】" % (ending_cfg(ending, cfg).get("name") or ""))
    else:
        head.append("状态：攻略中")
    lv = int(rec.get("level") or 0)
    # 只写关系叫什么（2026-11-04 三次修订：「第 3 级 / 共 5 级」是行话，
    # 玩家看不懂级是在量什么。叫法本身就会随关系往前而变）。
    # 2026-11-04 深夜：级名改成身体进度（能抱了 / 亲过了 / 做过了），
    # 这一行现在直接回答「我们能到哪一步」。
    head.append("你们：%s" % (level_name(lv, cfg, card) or "?"))
    head.append("她对你的感觉：%s"
                % (_tier_view(tier_for(value, cfg), lv).get("name") or "?"))
    # 气氛（2026-11-04）：冲动是一次性的，查档案这一刻看到的就是「此刻」。
    # 卡片第一页给词，第二页不重复——重复就变成刷状态了。
    # 深夜改：这行改成「她现在有多想」，因为冲动值的新语义就是「想不想做」。
    ar = int(rec.get("arousal") or 0)
    an = arousal_name(ar, cfg)
    if an:
        head.append("此刻的气氛：%s（%d）" % (an, ar))
    # 卡在哪一步要说清楚：两条门槛都过才进得去（2026-11-04 深夜）
    dv, da = _need_to_cross(value, lv, ar, cfg)
    if not ending and lv < LEVEL_MAX and (dv or da):
        need = []
        if dv:
            need.append("感情还差 %d" % dv)
        if da:
            need.append("气氛还差 %d" % da)
        head.append("再往前一步：「%s」——%s"
                    % (level_name(lv + 1, cfg, card) or "下一级", "、".join(need)))
    if int(rec.get("cross_n") or 0) > 0:
        head.append("越界被拒：%d 次" % int(rec.get("cross_n") or 0))
    if not ending:
        # 2026-11-04 第四次修订：原来只报「好感 21」，看不出还差多远。
        # 现在和尾行同一句（`亲密 21/30 · 还差 9`），下面那句解释照旧——
        # 分数只是门票，升一级还得有一件能让她愿意往前走的事。
        head.append("亲密 %s"
                    % intimacy_gauge(lv, value, card, cfg).get("label", value))
        if lv < LEVEL_MAX:
            head += ["", "再往前一步不靠攒分——得有一件能让她愿意往前走的事。"]
        else:
            head += ["", "她已经不设防了。剩下的只看这一刻的气氛。"]
    page1 = "\n".join(head)

    hist = rec.get("hist") if isinstance(rec.get("hist"), list) else []
    rows = ["📋 最近的变化", ""]
    if hist:
        for h in reversed(hist[-6:]):
            rows.append("%s  %+d  %s" % (h.get("ts") or "", int(h.get("d") or 0),
                                         h.get("r") or ""))
    else:
        rows.append("还没有记录，多陪她聊聊？")
    # 成就（2026-11-04）：只在解到过东西时追问一句，没解到不提——
    # 每次都写「成就 0/12」等于提醒玩家「你还没解锁」，是负担不是奖励。
    got = [a for a in (rec.get("ach") or []) if isinstance(a, dict)]
    if got:
        from app.features.persona import achievements
        rows += ["", "🏅 成就 %d 个（发「成就」看全部）" % len(got)]
        for a in got[-3:]:
            # 名字要跟着这张卡的叫法走——同名成就换张卡就不一样了
            rows.append("%s %s" % (achievements.icon(a.get("k")),
                                   achievements.name(a.get("k"), cfg, card, lv)))
    page2 = "\n".join(rows)
    return [page1, page2]


def detail_text(line_key):
    """「好感」指令的纯文本兜底（协议端发不了卡片时用）。没开过返回 None。"""
    nodes = detail_nodes(line_key)
    if nodes is None:
        return None
    return "\n\n".join(nodes)


def achievement_nodes(line_key):
    """「成就」指令的卡片。没开过攻略返回 None（当普通消息）。"""
    rec = record_of(_entry(line_key))
    if not rec:
        return None
    from app.features.persona import achievements
    return [achievements.nodes(rec, load_config(), _card_of(line_key))]


def achievement_text(line_key):
    """「成就」的纯文本兜底。"""
    nodes = achievement_nodes(line_key)
    if nodes is None:
        return None
    return "\n\n".join(nodes)


# ══════════════════════════════════════════════════════════════════════
# v2 正向关系线（2026-11-08）
#
# 两套标尺靠记录里的 `schema` 分开，互不污染：
#   · 没有 schema / schema != 2 → 老档，走本文件上半部 v1 的全部逻辑，
#     **不迁移、不补字段、不改写任何数值**；
#   · schema == 2              → 新档 + 指定的测试线，走下面这一套。
#
# 四条轴：
#   value     好感，只描述关系与接受程度，档名固定软名、两段式
#   contacts  身体接触，只记**已经发生的事实**，不是分数也不是许可
#   confess   表白值，她心里那句话攒到哪一步（0~50）
#   yandere   病娇值，只做数值和事件标记，剧情交给演员 AI
#
# 冲动 / 高潮 / 堕落 / 屈服是 v1 的东西。v2 里它们恒 0、不参与任何判定；
# 它们的实现一行没动，老档该怎么玩还怎么玩。
#
# 分流点集中在几个入口函数开头，v1 主体保持原样——这是「超大更新不改老
# 玩家存档」最省事也最不容易出错的做法。
# ══════════════════════════════════════════════════════════════════════
_V2_CFG_FILE = "affection_v2.json"

# 配置丢了也不能让新线聊不下去：一份够用的最小兜底，机制照跑，只是没文案。
_V2_FALLBACK = {
    "value": {"min": -50, "max": 100, "initial": 0, "clamp_per_turn": 15},
    "tiers": [
        {"key": "lovers", "min": 75, "name": "恋人", "desc": ""},
        {"key": "together", "min": 50, "name": "在一起了", "desc": "",
         "needs_confession": True},
        {"key": "sure", "min": 40, "name": "认准你了", "desc": "", "gate": True},
        {"key": "inheart", "min": 30, "name": "心里有你", "desc": ""},
        {"key": "moved", "min": 20, "name": "动了心", "desc": ""},
        {"key": "aware", "min": 10, "name": "有点在意", "desc": ""},
        {"key": "normal", "min": 0, "name": "正常关系", "desc": ""},
    ],
    "contacts": {"levels": [
        {"key": "none", "degree": 0, "name": "还没碰过", "hint": ""},
        {"key": "accident", "degree": 1, "name": "有过意外接触", "hint": ""},
        {"key": "hand", "degree": 2, "name": "牵过手", "hint": ""},
        {"key": "hug", "degree": 3, "name": "抱过", "hint": ""},
        {"key": "kiss", "degree": 4, "name": "亲过", "hint": ""},
        {"key": "made", "degree": 5, "name": "做过", "hint": ""},
    ], "not_contact": []},
    "confess": {"max": 50, "initial": 0,
                "stages": [{"key": "none", "min": 0, "name": "还没想过",
                            "desc": ""}],
                "auto": {"requires_tier": "sure", "requires_confess": 50}},
    "proposal": {"refuse_yandere": 35},
    "yandere": {"max": 100, "initial": 0, "event_threshold": 45, "stages": []},
}


def _v2_i(x, default=0):
    try:
        return int(x or 0)
    except (TypeError, ValueError):
        return default


def _v2_config():
    try:
        with open(os.path.join(str(BASE_DIR), "config", _V2_CFG_FILE),
                  encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict) and isinstance(d.get("tiers"), list):
            return d
    except (OSError, ValueError):
        log.warning("v2 档位配置读不到，用内嵌兜底")
    return _V2_FALLBACK


def _v2_is(rec):
    return isinstance(rec, dict) and _v2_i(rec.get("schema"), 1) == V2_SCHEMA


def is_v2(line_key):
    """给 persona 用：这条线是不是新标尺。老线一律 False。"""
    try:
        ent = _entry(line_key)
    except Exception:                                     # noqa: BLE001
        return False
    rec = ent.get("affection") if isinstance(ent, dict) else None
    return _v2_is(rec)


def _v2_blank_fields(card=None):
    """新 v2 线的四条轴起点。

    2026-11-09：以前这里硬写 0/0/False，卡面根本开不了口——想建一张
    「一上来就绷着的病娇卡」或「已经是恋人」的卡做不到。现在按角色卡起，
    没配（或配的是老 v1 卡）就还是 0 / 没在一起，行为和以前一样。
    """
    c = card if isinstance(card, dict) else {}
    return {
        "contacts": [],          # 已发生的事实，一条一行
        "firsts": {},            # degree -> 第一次那条记录
        "confess": _v2_i(c.get("start_confess")),
        "yandere": _v2_i(c.get("start_yandere")),
        "together": bool(c.get("start_together")),
        "auto_confess_done": False,
        "yandere_event_done": False,
    }


def _v2_tier(value, together=False, cfg=None):
    """两段式：50 / 75 两档必须由表白成功解锁，没表白就卡在「认准你了」。"""
    cfg = cfg or _v2_config()
    tiers = sorted(cfg.get("tiers") or [],
                   key=lambda t: _v2_i(t.get("min")), reverse=True)
    v = _v2_i(value)
    for t in tiers:
        # 50 及以上的档一律要表白成功才解锁（两段式）。**按门槛判，不靠
        # 配置里逐个标 needs_confession**——漏标一档就会出现「没表白直接
        # 跳到恋人」，实测 value=99 时踩过一次。
        if _v2_i(t.get("min")) >= 50 and not together:
            continue
        if t.get("gate") and together:
            continue
        if v >= _v2_i(t.get("min")):
            return t
    return tiers[-1] if tiers else {"key": "normal", "name": "正常关系",
                                   "desc": ""}


def _v2_contact_level(rec, cfg=None):
    """现在到哪一步 = 记录里最远的一条，不是攒分解锁。"""
    cfg = cfg or _v2_config()
    levels = sorted((cfg.get("contacts") or {}).get("levels") or [],
                    key=lambda x: _v2_i(x.get("degree")))
    deg = 0
    for c in (rec.get("contacts") or []):
        if isinstance(c, dict):
            deg = max(deg, _v2_i(c.get("degree")))
    hit = levels[0] if levels else {"key": "none", "degree": 0,
                                    "name": "还没碰过", "hint": ""}
    for l in levels:
        if deg >= _v2_i(l.get("degree")):
            hit = l
    return hit, deg


def _v2_stage(section, value, cfg=None):
    """通用阶段查询（confess / yandere 都用这张表）。"""
    cfg = cfg or _v2_config()
    stages = sorted((cfg.get(section) or {}).get("stages") or [],
                    key=lambda x: _v2_i(x.get("min")), reverse=True)
    for s in stages:
        if _v2_i(value) >= _v2_i(s.get("min")):
            return s
    return stages[-1] if stages else {"key": "none", "name": "—", "desc": ""}


def _v2_recent(rec):
    rows = []
    for h in reversed((rec.get("hist") or [])[-8:]):
        if isinstance(h, dict):
            rows.append("· %s（%+d）" % (h.get("r") or "", _v2_i(h.get("d"))))
    return ("最近发生：\n" + "\n".join(rows)) if rows else "（你们还没什么交集）"


def _confess_label(rec, cfg):
    """表白那一行的名字/说明。已经在一起 → 「已表白」（配置可改）。

    2026-11-09 用户拍板：表白值开口之后，这一行不要再写「该她开口了」，
    统一改成「已表白」——否则面板一边显示恋人，一边显示「等她开口」。
    """
    cscfg = cfg.get("confess") or {}
    done = cscfg.get("done") if isinstance(cscfg.get("done"), dict) else {}
    if bool(rec.get("together")):
        return (str(done.get("name") or "已表白"),
                str(done.get("desc")
                    or "这句话已经说出口了，名分定了；不用再攒，也不用再等她开口。"))
    cs = _v2_stage("confess", rec.get("confess"), cfg)
    return str(cs.get("name") or ""), str(cs.get("desc") or "")


def _v2_status(rec, card=None):
    """网页/管理页的只读快照。字段名沿用 v1，前端旧的 renderAff 不会崩。"""
    cfg = _v2_config()
    value = _v2_i(rec.get("value"))
    together = bool(rec.get("together"))
    t = _v2_tier(value, together, cfg)
    contact, deg = _v2_contact_level(rec, cfg)
    ys = _v2_stage("yandere", rec.get("yandere"), cfg)
    cname, _cdesc = _confess_label(rec, cfg)
    return {
        "schema": V2_SCHEMA,
        "mode": str(rec.get("mode") or MODE_RAID),
        "value": value,
        "tier": str(t.get("key") or ""),
        "tierName": str(t.get("name") or ""),
        "level": deg,
        "levelMax": 5,
        "levelName": "",                 # v2 关系名走 tierName，别再显示 v1 距离层级
        "intimacy": None,                # 不列门槛数字
        "arousal": 0, "arousalName": "", "arousalShort": "",
        "excite": 0, "exciteName": "", "orgasms": 0, "orgasmMax": 0,
        "inScene": False, "milestone": "", "crossN": 0, "ending": "",
        "corrupt": 0, "corruptName": "", "submit": 0, "submitName": "",
        "contactName": str(contact.get("name") or ""),
        "confess": _v2_i(rec.get("confess")),
        "confessName": cname,
        "yandere": _v2_i(rec.get("yandere")),
        "yandereName": str(ys.get("name") or ""),
        "together": together,
        "mercy": mercy_left(rec), "mercyMax": MERCY_MAX,
    }


def _v2_rows(items, cur_key, cur_gate, gate_field="min", together=True,
             confess_gate=None, degree_fmt=False):
    """展开面板用的档位表：升序，只有当前这一档高亮。

    2026-11-08 实机踩坑：早先按「gate <= 当前值 = reached」打勾，负向档
    门槛是负数（-50 / -30 / -20 / -10），好感 26 比它们都大，结果
    「随时会走 / 在等你认错 / 爱答不理 / 小反感」整排 ✔，玩家会以为
    这些事故都发生过。现在 state 只有三种：
      current（粉色 ▶，仅一行）/ passed（走过，中性）/ locked（还没到）。
    不再产 reached，也不再打勾。负向档由调用方直接过滤掉，不进这张表。
    """
    rows = []
    for it in sorted([x for x in (items or []) if isinstance(x, dict)],
                     key=lambda x: _v2_i(x.get(gate_field))):
        g = _v2_i(it.get(gate_field))
        k = str(it.get("key") or "")
        if k == cur_key:
            state = "current"
        elif g < cur_gate:
            state = "passed"
        else:
            state = "locked"
        name = str(it.get("name") or "")
        if confess_gate is not None and g >= confess_gate and not together:
            state = "locked"
            name += "（要先表白）"
        if degree_fmt:
            gate_text = "第" + str(g) + "档"
        elif state == "current":
            gate_text = str(cur_gate)
        elif g <= 0:
            gate_text = "起点"
        else:
            gate_text = "≥" + str(g)
        rows.append({
            "key": k, "name": name, "gate": g, "state": state,
            "gateText": gate_text,
            "desc": str(it.get("desc") or ""),
            "hint": str(it.get("hint") or ""),
        })
    return rows


def _v2_help(cfg):
    """v2 关系轴那几行的说明文案。**从配置读，前端不写死**。

    缺哪一条就少哪一条——前端拿不到就不画问号，不会留一个点了没反应的壳。
    """
    out = {}
    for key in ("value", "confess", "yandere", "contacts", "proposal"):
        h = (cfg.get(key) or {}).get("help")
        if isinstance(h, dict):
            out[key] = {"title": str(h.get("title") or ""),
                        "body": [str(x) for x in (h.get("body") or [])]}
    return out


def v2_start_help():
    """自建卡表单「起点」那几颗问号的文案，一次给全。

    和右栏面板同一套口径：**全从配置读，前端不写死**——改了 `affection_v2.json`
    / `affection_v2_adult.json` 不用重启、也不用改 HTML。缺哪条前端就不画哪颗
    问号，不留点了没反应的壳。

    `ladders` 是各轴的档位表（档名 + 门槛），玩家填数字时得知道 40 叫
    「认准你了」、75 叫「恋人」而且要先表白成功。
    """
    cfg = _v2_config()
    axes = _v2_help(cfg)
    tiers = []
    for t in sorted(cfg.get("tiers") or [],
                    key=lambda x: _v2_i(x.get("min")), reverse=True):
        need = _v2_i(t.get("min")) >= 50
        tiers.append({"name": str(t.get("name") or ""),
                      "min": _v2_i(t.get("min")),
                      "note": "要先表白" if need else ""})
    ladders = {"value": tiers,
               "confess": [{"name": str(s.get("name") or ""),
                            "min": _v2_i(s.get("min"))}
                           for s in ((cfg.get("confess") or {}).get("stages") or [])],
               "yandere": [{"name": str(s.get("name") or ""),
                            "min": _v2_i(s.get("min")),
                            "desc": str(s.get("desc") or "")}
                           for s in ((cfg.get("yandere") or {}).get("stages") or [])]}
    try:
        from app.features.persona import adult as _ad
        ladders["arousal"] = _ad.arousal_ladder()
        h = _ad.arousal_help()
        if h:
            axes["arousal"] = h
    except Exception:                                     # noqa: BLE001
        ladders["arousal"] = []
    return {"axes": axes, "ladders": ladders}


def _v2_adult_panel(rec):
    """身体这条线的只读视图。**算好给前端，前端不重算**。

    单独包一层是为了吞异常：面板数据坏了不该让整页白屏，
    缺了这块前端会自动跳过（`if (ad && ad.rows)`）。
    """
    try:
        from app.features.persona import adult as _ad
        return _ad.panel(_ad.load(rec))
    except Exception:                                     # noqa: BLE001
        log.warning("v2 身体面板生成失败，本次不给这块", exc_info=True)
        return None


def _v2_panel(rec, card=None):
    """右栏整张面板。v2 默认只给「关系一行 + 已发生的事」，不画解锁清单；
    展开区要用的数值上限和四张状态表也在这里一并给全（2026-11-08）。

    这里全是只读展示数据：不写存档、不参与结算，v1 标尺也不受影响。
    """
    cfg = _v2_config()
    value = _v2_i(rec.get("value"))
    confess = _v2_i(rec.get("confess"))
    yandere = _v2_i(rec.get("yandere"))
    together = bool(rec.get("together"))
    t = _v2_tier(value, together, cfg)
    contact, deg = _v2_contact_level(rec, cfg)
    cs = _v2_stage("confess", confess, cfg)
    ys = _v2_stage("yandere", yandere, cfg)
    cname, cdesc = _confess_label(rec, cfg)
    vcfg = cfg.get("value") or {}
    ccfg = cfg.get("contacts") or {}
    cscfg = cfg.get("confess") or {}
    ycfg = cfg.get("yandere") or {}
    levels = sorted(ccfg.get("levels") or [],
                    key=lambda x: _v2_i(x.get("degree")))
    contact_max = max([_v2_i(l.get("degree")) for l in levels] or [5])
    # 两段式门槛取配置里的主动表白条件，和结算器同一个数。
    confess_gate = _v2_i((cscfg.get("auto") or {}).get("requires_confess"), 50)
    # 感情表只列正向 7 档。负向档是「关系变坏时会走到的方向」，不是走过的路，
    # 列进这张表就会像一排事故打卡（和 v1 面板「负向是事故，不进面板」一致）。
    pos_tiers = [t for t in (cfg.get("tiers") or [])
                 if isinstance(t, dict) and _v2_i(t.get("min")) >= 0]
    contacts = []
    for c in (rec.get("contacts") or []):
        if not isinstance(c, dict):
            continue
        contacts.append({
            "day": _v2_i(c.get("day")),
            "place": str(c.get("place") or ""),
            "cause": str(c.get("cause") or ""),
            "who": str(c.get("who") or ""),
            "degree": _v2_i(c.get("degree")),
            "excerpt": str(c.get("excerpt") or "")[:120],
            "first": bool(c.get("first")),
        })
    confess_rows = _v2_rows(cscfg.get("stages"), str(cs.get("key") or ""),
                            confess)
    if together:
        # 已经在一起：配置里「该她开口了」那一档降成「走过」，末尾补一行
        # 「已表白」作为当前档（2026-11-09 用户拍板）。
        confess_rows = [dict(r, state=("passed" if r.get("state") == "current"
                                       else r.get("state")))
                        for r in confess_rows]
        confess_rows.append({"key": "done", "name": cname, "gate": confess,
                             "state": "current", "gateText": str(confess),
                             "desc": cdesc, "hint": ""})
    return {
        "schema": V2_SCHEMA,
        "value": value,
        "relation": str(t.get("name") or ""),
        "relationDesc": str(t.get("desc") or ""),
        "relationKey": str(t.get("key") or ""),
        "contact": str(contact.get("name") or ""),
        "contactDegree": deg,
        "contacts": contacts,
        "confess": confess,
        "confessMax": _v2_i(cscfg.get("max"), 50),
        "confessName": cname,
        "confessDesc": cdesc,
        "yandere": yandere,
        "yandereName": str(ys.get("name") or ""),
        "together": together,
        # 展开区：数值上限 + 四张状态表。旧进程没加载到这段时前端只画
        # 已有数字，不会拿假门槛去凑一张表。
        "valueMin": _v2_i(vcfg.get("min"), -50),
        "valueMax": _v2_i(vcfg.get("max"), 100),
        "contactMax": contact_max,
        "yandereMax": _v2_i(ycfg.get("max"), 100),
        "yandereThreshold": _v2_i(ycfg.get("event_threshold"), 45),
        "notContact": [str(x) for x in (ccfg.get("not_contact") or [])],
        "tierRows": _v2_rows(pos_tiers, str(t.get("key") or ""), value,
                             together=together, confess_gate=confess_gate),
        "contactRows": _v2_rows(levels, str(contact.get("key") or ""), deg,
                                gate_field="degree", degree_fmt=True),
        "confessRows": confess_rows,
        "yandereRows": _v2_rows(ycfg.get("stages"), str(ys.get("key") or ""),
                                yandere),
        "day": _v2_i(rec.get("day")),
        "turns": _v2_i(rec.get("turns")),
        "mode": str(rec.get("mode") or MODE_RAID),
        # 身体这条线（2026-11-08 晚）：九条轴交给前端画。算好给，前端一个数
        # 都不重算；老进程没加载到这段时前端整块跳过，页面照旧能用。
        "adult": _v2_adult_panel(rec),
        # 关系轴的说明（2026-11-08 晚）：和身体那条一样，文案写在配置里，
        # 前端只负责显示。漏一条就是面板上有个没说明的数字。
        "help": _v2_help(cfg),
        # v1 前端读到的字段一律给空，避免 undefined 报错
        "intimacy": [], "tiers": [], "arousals": [], "corrupts": [],
        "arousal": 0, "arousalName": "", "corrupt": 0, "corruptName": "",
        "submit": 0, "submitName": "", "orgasm": 0, "orgasmName": "",
        "excite": 0, "exciteName": "", "dev": {}, "devPct": 0,
        "devAllFull": False, "needValue": None,
    }


def _v2_scoring_ctx(rec, card=None):
    """给 v2 第一段打分模型看的事实。返回的全是中文自然语言，不扔英文字段名。"""
    cfg = _v2_config()
    value = _v2_i(rec.get("value"))
    together = bool(rec.get("together"))
    t = _v2_tier(value, together, cfg)
    contact, deg = _v2_contact_level(rec, cfg)
    ys = _v2_stage("yandere", rec.get("yandere"), cfg)
    cname, cdesc = _confess_label(rec, cfg)
    # 身体这条线（2026-11-08）：编剧判涨幅时要看到「现在到哪了」，否则它没有
    # 参照系——实测全给 0（压墙、「叫主人」都判了个 corrupt=0、submit=0）。
    _value_negative = value < 0
    adult_txt = ""
    try:
        from app.features.persona import adult as _ad
        _ast = _ad.load(rec)
        _lines = []
        _a = _ad.arousal_of(_ast)
        _lines.append("冲动：%s" % (_a.get("name") or "?"))
        _e = _ad._level_of("excite", _ast["excite"])
        _lines.append("高潮：%d/100（%s）" % (_ast["excite"], _e.get("name") or "?"))
        _lines.append("羞耻：%d/100（先看这一项再判 shame）" % _ast["shame"])
        _lines.append("主动权：%d/100（50 是对等）" % _ast["control"])
        if _value_negative:
            _lines.append("堕落：%d/100 · 屈服：%d/100（负好感，这两条可以涨）"
                          % (_ast["corrupt"], _ast["submit"]))
        else:
            _lines.append("堕落 / 屈服：好感是正的，这两条这一轮保持 0")
        _dev_txt = "，".join(
            "%s%d" % (((_ad._cfg().get("dev") or {}).get("part_names") or {}).get(p, p),
                      _ast["dev"][p]) for p in _ad.PARTS if _ast["dev"][p] > 0)
        _lines.append("开发度：%s" % (_dev_txt or "五处都还没动过"))
        _lines.append("接触：%s" % (((_ad._cfg().get("contact") or {}).get("names") or {})
                                    .get(_ast["contact"], "无")))
        adult_txt = "\n".join("- " + x for x in _lines)
    except Exception:                                     # noqa: BLE001
        adult_txt = ""
    return {
        "schema": V2_SCHEMA,
        "value": value,
        "tier": str(t.get("name") or ""),
        "level": str(contact.get("name") or ""),
        "levelN": deg,
        "arousal": 0, "arousalName": "", "excite": 0, "exciteName": "",
        "dynamicBrief": "（这一轮没有额外的动态规则）",
        "corrupt": 0, "submit": 0, "suspicion": 0,
        "devText": adult_txt, "devMax": 0,
        "recent": _v2_recent(rec),
        "relation_name": str(t.get("name") or ""),
        "relation_desc": str(t.get("desc") or ""),
        "contact_name": str(contact.get("name") or ""),
        "confess": _v2_i(rec.get("confess")),
        "confess_max": _v2_i((cfg.get("confess") or {}).get("max"), 50),
        "confess_name": cname,
        "confess_desc": cdesc,
        "yandere": _v2_i(rec.get("yandere")),
        "yandere_name": str(ys.get("name") or ""),
        "together": together,
    }


def _v2_stage_line(label, value, stages, vmax):
    """一条轴的读数：`感情 43/100 —— 认准你了（40~74）`，下面跟一句这一档的她。

    2026-11-09 用户拍板：写作层必须知道每个数**落在什么区间**、这个区间对应
    什么行为，否则它只能靠编剧的二手摘要演。区间和文案全部从配置读，代码
    只算「这一档从哪到哪」，不另造一套标准。
    """
    rows = [s for s in (stages or []) if isinstance(s, dict)]
    if not rows:
        return ""
    rows = sorted(rows, key=lambda s: _v2_i(s.get("min")), reverse=True)
    cur = rows[-1]
    for s in rows:
        if value >= _v2_i(s.get("min")):
            cur = s
            break
    lo = _v2_i(cur.get("min"))
    ups = [s for s in rows if _v2_i(s.get("min")) > lo]
    hi = ((_v2_i(min(ups, key=lambda s: _v2_i(s.get("min"))).get("min")) - 1)
          if ups else vmax)
    out = ["%s %d/%d —— %s（%d~%d）"
           % (label, value, vmax, cur.get("name") or "?", lo, hi)]
    desc = str(cur.get("desc") or "").strip()
    if desc:
        out.append("  " + desc)
    return "\n".join(out)


def _v2_yandere_block(cfg, yandere):
    """病娇这一层的演法规则，递给第二段演员（2026-11-09）。

    文案全部在 `config/affection_v2.json` 的 `yandere.act` 里，代码不写死——
    这个文件每轮重读，站主改文案不用重启进程。两道闸：病娇 0 的时候不给
    （她还没往那方面想，给了是白占预算），配置里没有 `act` 也不给（不留一段
    空标题）。档位那一行由 `_v2_stage_line` 单独给，这里只补「怎么演」。
    """
    if _v2_i(yandere) <= 0:
        return ""
    rules = [str(x).strip() for x in ((cfg.get("yandere") or {}).get("act") or [])
             if str(x or "").strip()]
    if not rules:
        return ""
    return "\n".join(["病娇这一层怎么演（这是给你的规则，不是台词，别照抄进正文）："]
                     + ["· " + r for r in rules])


def _v2_tier_line(value, together, cfg, vmax):
    """感情轴读数：按**两段式闸后**的档位写，没表白不会显示「恋人」。

    2026-11-09 修：原先这里直接拿 `value` 去套 `tiers`，value=100 但
    `together=False` 时会写成「恋人」——面板上是「认准你了」，演员却被
    告知是恋人，两边对不上。档位必须和 `_v2_tier` 走同一套闸门。
    """
    cur = _v2_tier(value, together, cfg)
    rows = [t for t in (cfg.get("tiers") or []) if isinstance(t, dict)]
    lo = _v2_i(cur.get("min"))
    ups = [t for t in rows
           if _v2_i(t.get("min")) > lo
           and not (_v2_i(t.get("min")) >= 50 and not together)]
    hi = (_v2_i(min(ups, key=lambda t: _v2_i(t.get("min"))).get("min")) - 1
          if ups else vmax)
    out = ["感情 %d/%d —— %s（%d~%d）"
           % (value, vmax, cur.get("name") or "?", lo, hi)]
    desc = str(cur.get("desc") or "").strip()
    if desc:
        out.append("  " + desc)
    return "\n".join(out)


def _v2_injection(res):
    """给第二段演员的事实块。**全部中文自然语言**——只扔 confess / yandere
    这种英文字段名，演员根本不知道前面那个数是什么意思，等于白算。

    2026-11-09 加「读数」：以前这里只给 `关系：【恋人】` 一个名字，数值、区间、
    档位含义一条都没有，写作层只能照编剧的摘要演。现在四条关系轴各给
    「数值 / 满分 / 档位名 / 区间 / 这一档的她」——配置里怎么写，这里就怎么给。
    """
    if not isinstance(res, dict) or not res.get("active"):
        return ""
    cfg = _v2_config()
    vmax = _v2_i((cfg.get("value") or {}).get("max"), 100)
    cmax = _v2_i((cfg.get("confess") or {}).get("max"), 50)
    ymax = _v2_i((cfg.get("yandere") or {}).get("max"), 100)
    together = bool(res.get("together"))
    confess = _v2_i(res.get("confess"))
    lines = ["## 她现在在哪（系统按状态结算的事实，照这个演，不要自己改）", ""]
    rows = [_v2_tier_line(_v2_i(res.get("value")), together, cfg, vmax)]
    if together:
        # 已经在一起：表白这件事是**既成事实**，不能再让她演「还没说出口」。
        # 2026-11-09 修：原先无论在不在一起都写「该她开口了 / 不是她现在就要
        # 开口」，玩家明明已经是恋人，正文还在拉扯「这样算什么」。
        rows.append("她心里那句话 %d/%d —— 已经说开了（表白/答应这件事已经发生，"
                    "不用再攒，也不用再等她开口）" % (confess, cmax))
    else:
        rows.append(_v2_stage_line("她心里那句话", confess,
                                   (cfg.get("confess") or {}).get("stages"), cmax))
    rows.append(_v2_stage_line("病娇", _v2_i(res.get("yandere")),
                               (cfg.get("yandere") or {}).get("stages"), ymax))
    for row in rows:
        if row:
            lines.append(row)
            lines.append("")
    lines.append("这些数是后台记的，她不会说出口，也不会拿它当理由；你按档位对应的"
                 "那个她去演，别自己改数、别在正文里报数。")
    if together:
        lines.append("**你们已经在一起了。**名分是既成事实，按恋人的方式说话做事，"
                     "不要再演「我们这样算什么」「还没跟他挑明」那一套。")
    else:
        lines.append("「她心里那句话」只说明她把话攒到了哪一步——这不是分数解锁，"
                     "也不是她现在就要开口。")
    # 2026-11-18：状态原书不再整本进 system 头；V1 由 state_inject 按当前数值
    # 注入命中档位，V2 的身体轴由 `adult_state.block()` 直接给中文。这里只保留
    # 一句口径，避免模型再去翻已经不在提示词里的整本书。
    lines.append("（这条线以这里给的读数为准；身体那几条轴的分档写法会另给一段，"
                 "用得上才给，不用回书里找。）")

    yblock = _v2_yandere_block(cfg, res.get("yandere"))
    if yblock:
        lines += ["", yblock]

    contacts = res.get("contacts") or []
    lines += ["", "已经发生的身体接触（只记事实，不是许可）："]
    if contacts:
        for c in contacts[-6:]:
            bit = "· 第%s天，%s，%s：%s" % (
                c.get("day") or "?", c.get("place") or "当时的地方",
                c.get("cause") or "自然发生的", c.get("excerpt") or c.get("name") or "")
            if c.get("first"):
                bit += "（这是你们第一次到这一步）"
            lines.append(bit)
    else:
        lines.append("· 还没有超出客套的接触。")
    lines.append("现在到哪一步：【%s】。拨头发、递东西、喂食、并肩走都只让她心里软一点，"
                 "不算接触，不要拿它们当进度。" % (res.get("contactName") or "还没碰过"))

    if res.get("just_together"):
        lines += ["", "**这一刻你们在一起了。**把这一拍演出来，不要写成收场——"
                      "故事接着往下走，后面还有日子要过。"]
    if res.get("new_first"):
        nf = res["new_first"]
        lines += ["", "**这一轮是第一次【%s】。**第一次是要在正文里写清楚的："
                      "她愣了多久、手停在哪里、有没有躲，按她的性格写，别一笔带过。"
                      % (nf.get("name") or "接触")]
    if res.get("yandere_event"):
        lines += ["", "她刚经历了一次很重的落空，这件事在她心里翻来覆去。"
                      "这一拍该发生点什么了——具体怎么演由你定，别替她把情绪说破。"]

    lines += ["", "她接不接得住更近一步，看你们现在的关系、这一刻的气氛和她是谁；"
                  "别把档位当成许可，也别在面板之外编数字。"]
    return "\n".join(lines)


def _v2_tail(res):
    """QQ 尾行：v2 不列门槛数字，只给关系与已发生的事。"""
    if not isinstance(res, dict) or not res.get("active"):
        return ""
    rows = ["❤ 关系 %s" % (res.get("tierName") or "?")]
    rows.append("已发生：%s" % (res.get("contactName") or "还没碰过"))
    rows.append("她心里那句话：%s" % (res.get("confessName") or "还没想过"))
    return "\n".join(rows)


def _v2_settle(line_key, ent, rec, score, game_day=None):
    """v2 结算。v1 那几百行一个字不动，这里只处理四条正向轴。"""
    cfg = _v2_config()
    score = score if isinstance(score, dict) else {}
    vc = cfg.get("value") or {}
    lo, hi = _v2_i(vc.get("min"), -50), _v2_i(vc.get("max"), 100)
    cap = _v2_i(vc.get("clamp_per_turn"), 15)

    _snap = copy.deepcopy(rec)
    _snap.pop("_prev", None)
    rec["_prev"] = _snap
    rec["turns"] = _v2_i(rec.get("turns")) + 1
    if game_day is not None:
        try:
            rec["day"] = int(game_day)
        except (TypeError, ValueError):
            pass

    def _clamp(v, a, b):
        return max(a, min(b, _v2_i(v)))

    delta = _clamp(score.get("delta"), -cap, cap)
    value = _clamp(_v2_i(rec.get("value")) + delta, lo, hi)
    rec["value"] = value
    reason = str(score.get("reason") or "").strip()[:30]
    hist = rec.get("hist") if isinstance(rec.get("hist"), list) else []
    if delta or reason:
        hist.append({"d": delta, "r": reason, "ts": ""})
        rec["hist"] = hist[-40:]

    # 表白值：模型逐轮给增量，代码只夹单轮上限（防一句话刷满）。
    cmax = _v2_i((cfg.get("confess") or {}).get("max"), 50)
    confess = _clamp(_v2_i(rec.get("confess"))
                     + _clamp(score.get("confess"), -10, 10), 0, cmax)
    rec["confess"] = confess

    # 病娇值：**单向棘轮，只涨不掉**（2026-11-09 用户拍板）。她已经把这件事记下
    # 了，哄回来、圆回去都抹不掉——这正是病娇和好感最本质的差别，好感能回，
    # 病娇不能。所以单轮增量先钳到 0 以上再累加：编剧那侧就算按老习惯给了负值，
    # 也掉不下去。拒绝她主动表白另加一笔（`proposal.refuse_yandere`）。
    ymax = _v2_i((cfg.get("yandere") or {}).get("max"), 100)
    yandere = _clamp(_v2_i(rec.get("yandere"))
                     + max(0, _clamp(score.get("yandere"), -20, 20)), 0, ymax)
    if score.get("refused_confession"):
        yandere = _clamp(
            yandere + _v2_i((cfg.get("proposal") or {}).get("refuse_yandere"), 35),
            0, ymax)
    rec["yandere"] = yandere

    # 身体接触：只记事实。第一次单独留一条，并且这一轮要写进正文。
    new_first = None
    c = score.get("contact")
    levels = (cfg.get("contacts") or {}).get("levels") or []
    max_deg = max([_v2_i(l.get("degree")) for l in levels] or [5])
    if isinstance(c, dict) and _v2_i(c.get("degree")) > 0:
        deg = _clamp(c.get("degree"), 0, max_deg)
        item = {
            "day": _v2_i(game_day) or _v2_i(rec.get("day")),
            "place": str(c.get("place") or "").strip()[:40],
            "cause": str(c.get("cause") or "").strip()[:40],
            "who": str(c.get("who") or "").strip()[:20],
            "degree": deg,
            "excerpt": str(c.get("excerpt") or "").strip()[:120],
        }
        firsts = rec.get("firsts") if isinstance(rec.get("firsts"), dict) else {}
        is_first = str(deg) not in firsts
        item["first"] = is_first
        if is_first:
            firsts[str(deg)] = item
            rec["firsts"] = firsts
            lname = next((str(l.get("name") or "") for l in levels
                          if _v2_i(l.get("degree")) == deg), "接触")
            new_first = {"degree": deg, "name": lname, "excerpt": item["excerpt"]}
        contacts = rec.get("contacts") if isinstance(rec.get("contacts"), list) else []
        contacts.append(item)
        rec["contacts"] = contacts[-60:]

    # 男生主动表白：编剧 AI 判「是不是表白」+「她答不答应」，代码只落事实。
    just_together = False
    if (score.get("proposal") == "he" and score.get("accept") == "yes"
            and not rec.get("together")):
        rec["together"] = True
        just_together = True
        if value < 50:                       # 表白成功就跨过 50 这条线
            value = 50
            rec["value"] = value

    t = _v2_tier(value, bool(rec.get("together")), cfg)
    rec["tier"] = str(t.get("key") or "")
    ys = _v2_stage("yandere", yandere, cfg)
    cname, cdesc = _confess_label(rec, cfg)

    # 女生主动表白：满值 + 感情线到「认准你了」+ 还没在一起，只触发一次。
    auto = (cfg.get("confess") or {}).get("auto") or {}
    auto_confess = False
    if (not rec.get("together") and not rec.get("auto_confess_done")
            and confess >= _v2_i(auto.get("requires_confess"), 50)
            and str(t.get("key") or "") == str(auto.get("requires_tier") or "sure")):
        auto_confess = True
        rec["auto_confess_done"] = True

    # 病娇事件标记：只给方向，具体剧情交给演员 AI。
    yandere_event = ""
    if (ys.get("event") and not rec.get("yandere_event_done")):
        yandere_event = str(ys.get("desc") or "她心里那件事翻来覆去。")
        rec["yandere_event_done"] = True

    contact, deg = _v2_contact_level(rec, cfg)
    res = {
        "schema": V2_SCHEMA, "active": True,
        "mode": str(rec.get("mode") or MODE_RAID),
        "applied": delta, "value": value, "reason": reason,
        "tier": str(t.get("key") or ""),
        "tierName": str(t.get("name") or ""),
        "relationDesc": str(t.get("desc") or ""),
        "levelName": "", "intimacy": None, "rose": 0,
        "contactName": str(contact.get("name") or ""),
        "contactDegree": deg,
        "contacts": rec.get("contacts") or [],
        "new_first": new_first,
        "confess": confess, "confessName": cname,
        "confessDesc": cdesc,
        "yandere": yandere, "yandereName": str(ys.get("name") or ""),
        "yandere_event": yandere_event,
        "together": bool(rec.get("together")),
        "just_together": just_together,
        "auto_confess": auto_confess,
        # v1 调用链会读到的字段一律给 0/空，避免 KeyError 与旧样式串台
        "arousal": 0, "arousalName": "", "excite": 0, "exciteName": "",
        "orgasms": 0, "inScene": False, "milestone": "", "crossN": 0,
        "ending": "", "just_ended": "", "just_milestone": "",
        "corrupt": 0, "corruptName": "", "corruptDelta": 0,
        "submit": 0, "submitName": "", "submitDelta": 0,
        "suspicion": 0, "suspicionName": "", "suspicionDelta": 0,
        "forced": False, "cross": "none", "allow": "",
        "mercy": mercy_left(rec), "mercyMax": MERCY_MAX,
    }
    ent["affection"] = rec
    _save_entry(line_key, ent)
    return res

