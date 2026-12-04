"""连续小漫画工具：一句话剧情 → N 格连续分镜 → 逐格渲染发回会话。

触发形态（用户在 QQ 里说）：`大大怪，<画风>漫画，<数量>，<剧情>`
例：`大大怪，silver漫画，10个，原神的雷电将军在樱花树下和旅行者相遇`

工具只做三件事：
  ① 把剧情交给编剧（app/comic_story.write_story）写出「固定块 + 动态块 × N」；
  ② 起一个后台线程整批渲染（app/comic_story.start），**不阻塞**适配层并发槽；
  ③ 直发一句回执，让模型闭嘴（别复述「稍等 / 马上好」，图会自己发出来）。

渲染渠道有两条（`comic_story.COMIC_SKILLS`，一次提交出全部 N 张）：
  - `silver`（默认）：连续小漫画，默认 10 格
  - `anima`：「anima多图」，anima 配方，默认 3 格
style 由 `direct_gen` 从原话判定后透传（QQ 侧），工具路径默认 silver。
硬上限取 `comic_story.MAX_PANELS`（现 50，2026-10-24 由 30 抬上来的）。
"""

import logging

from app.features.comic import story as comic_story
from app.features.image import jobs as image_jobs
from app.tools.normal import generate_image as gi

log = logging.getLogger("tool.comic")


def _generate_comic(brief, panels=None, style="silver", landscape=None):
    """brief = 剧情/角色描述；panels = 格数（按 style 取默认）；style = 渠道。

    landscape 不传（None）= 按本轮原话自动判「横屏 / 横版 / 横图」。**必须在这
    一层拍板**：真正的渲染在 `comic_story.render` 里、跑在后台线程，那时
    `qq_api` 的 threading.local 已经不在本轮了（`turn_is_landscape` 恒 False）。
    """
    # 生图总闸 + 单群闸 + 私聊额度闸（网页端不受限）。漫画复用同一套闸。
    gate = gi._qq_gate()
    if gate is not None:
        return gate
    # ⚠️ 快照要放在**写剧本之前**：`write_story` 要跑好几秒的 LLM 调用，虽然
    # 同在会话线程、上下文还绑着，但把判据尽早钉死更稳（万一日后挪进线程）。
    if landscape is None:
        landscape = image_jobs.turn_is_landscape()

    from app.features.qq import api as qq_api
    target, target_id = qq_api.current_context()
    if target is None:
        return "错误：连续漫画目前只在 QQ 里画，网页端用不了。"

    # ── 漫画硬白名单（2026-12-04 用户拍板：写死）─────────────────────
    # 用户原话：「如果用户没有指明 silver 漫画或者是 anima 多图，那么就不要给它
    # 调用漫画渠道，写死限定死」。
    # 判据与 `direct_gen._comic_requested` 同一份（延迟导入，避免模块循环）。
    # 读不到原话时按「没要漫画」处理——宁可不出，也别白跑十格。
    turn = ""
    try:
        turn = qq_api.current_turn_text() or ""
    except Exception:                                  # noqa: BLE001
        log.warning("[comic] 读本轮原话失败，按没要漫画处理")
    from app.features.image.direct_gen import _comic_requested
    if not _comic_requested(turn):
        log.info("[comic] 原话没要漫画，拒画：%r", turn[:60])
        return ("用户这轮没有要求漫画（原话里没有「漫画 / 连环画 / 四格 / 多格 / "
                "条漫 / 分镜」，也没点名「anima多图 / silver漫画」）。**一张都没画**。"
                "改用 generate_image 按他描述的那个画面出一张，不要承诺张数，"
                "也不用跟他解释这条规则。")

    style = (style or "silver").strip() or "silver"

    # 群聊一律单图（2026-10-30 用户拍板：「群聊的提示词告诉 ai 它不可以多图，
    # 私聊才能多图…群聊调用工作流的时候，就默认调用单图的即可」）。
    #
    # 这里**不再拒绝**。2026-10-20 那版是直接返回错误（防刷屏），用户实测的
    # 观感是「AI 先答应画 5 张、再撞墙、再道歉」——他要的是一张图，不是一段
    # 道歉。所以改成就地降级：格数在 `write_story` 之前钉成 1，照常写分镜、
    # 照常渲染，只是只画一格。省掉的是后面几格的分镜与采样。
    #   · 私聊照旧按 panels（silver 默认 10 / anima 默认 3）；
    #   · 网页端在上面已经因为 target is None 返回了，走不到这里；
    #   · 判据只看「会话是群」，与 style 无关——用户要的是「群里一律单图」。
    group_one = (target == "group")

    n = comic_story.clamp_panels(panels,
                                 default=comic_story.default_panels(style))
    if group_one:
        n = 1

    try:
        fixed, dyns = comic_story.write_story(brief, panels=n)
    except Exception as e:
        # 剧本没写出来 = 一张都没画，别让模型编「稍等」。说清楚，别重试。
        return ("错误：漫画剧本没写出来（%s），这一单一张都没画。"
                "直接告诉对方这次没成、别重试。" % e)

    comic_story.start(target, target_id, fixed, dyns, style=style,
                      landscape=landscape)

    # 批量模式是**一次全给**，拿不到中间产物（见 comic_story.render 的注释），
    # 所以不能说「画好一张发一张」。
    if group_one:
        # 群里已经降级成一张（格数在上面就钉死了），回执别再说「N 格」——
        # 那句话会让群里以为还有一堆在后面排着。
        receipt = "群里一次只出一张，这一张正在画，画完就发（要整组私聊我）。"
    elif style == "anima":
        receipt = "多图已开工：%d 张，正在画，画完一起发。" % len(dyns)
    else:
        receipt = "漫画已开工：%d 格，正在画，画完一起发。" % len(dyns)
    # ⚠️ 判据必须走 `gi._send_receipt`（内部 try/except + 返回 True/False）。
    # **别直接判 `image_jobs._send_text(...)` 的返回值**——那个函数没有 return
    # 语句、恒返回 None，拿它当判据永远判假 → 回执会「直发一遍 + 再走 fallback
    # 发一遍」。2026-10-08 实录：私聊 2509355624 收到两条一模一样的「漫画已开工」。
    if gi._send_receipt(target, target_id, receipt):
        return (image_jobs.RECEIPT_SENT_MARK + receipt + "\n"
                "（上面那句系统已经直接发到会话里了：**不要再复述张数，"
                "也不要说「稍等 / 马上好」**，本轮别再为这件事说什么。）")
    # 直发失败才退回「由模型转述」的老文案，至少不会一声不响。
    return (receipt + "不要输出图片地址，也不要说「图在下面 / 稍等」，"
            "直接把想说的话说完就行。")


tool = {
    "name": "generate_comic",
    "description": (
        # 第一句会被 `agent_prompt._brief_desc` 单独截出来当「一句话用途」（简报
        # 模式连 `_TOOL_HINTS` 都砍掉），所以**判据必须写在第一句里**。
        # 2026-12-04 用户拍板：准入写死——没说漫画就不许调（原话「没指明
        # silver 漫画或 anima 多图 就别调漫画渠道」）。
        "画**连续多格漫画**（同一角色、剧情连贯的一串图）时用。\n"
        "**唯一准入**：用户原话明说「漫画 / 连环画 / 四格 / 多格 / 条漫 / 分镜」，"
        "或点名「silver漫画 / anima多图」。**没有这两个信号就绝不许用本工具**。\n"
        "**只说「N 张 / 一组 / 一套 / 多张」不算准入**——那是要几张图，不是要漫画。\n"
        "**其余所有情况一律 generate_image 出一张**：只描述一个画面"
        "（哪怕写了很长一段场景细节，也是在细化同一张，不是要多格）；"
        "画面里人多 / 多只角色 / 多个元素（那还是一张）；说「漫画风 / 动漫感 / "
        "二次元」（那是画风不是漫画）；说「再画一张 / 换个姿势 / 接着画」（那是改"
        "这一张）；拿不准时也出单张——多出一张能补，多画十格是让人白等一分多钟。\n\n"
        # 2026-10-30 用户拍板：「群聊一律单图」。这道说明是**给模型看的**——
        # 群聊里真正拦它的是下面 `_generate_comic` 开头那道硬闸（2026-10-20
        # 用户要求，防刷屏）。写在描述里是为了让它**别先承诺「画 5 张」再撞墙**，
        # 直接把需求收敛成一张。私聊不受任何影响。
        "**群聊里用不了**：QQ 群聊一次只出一张图。群里用户要 N 张 / 漫画 / 多格，"
        "就用 generate_image 画最代表他那句需求的一张，不要调这个工具、"
        "别承诺张数；回话时提一句「群里一次只能一张，要一组图私聊我」。\n\n"
        "它会自己完成三件事：① 按 skills/storyboard-prompt 的规范把剧情写成"
        "「固定块（角色外观）+ 动态块（每格动作/场景/服饰/灯光）」；② 整批渲染；"
        "③ 画完一起发回来。**格数越多越慢**（10 格约 1 分钟）。\n\n"
        # 2026-10-16 用户拍板：「点名渠道必须是最高优先级的」。批量渠道只有
        # silver / anima 两条，用户点名的 nffa / krea2 系 / 三档 全都没有批量
        # 骨架——用这个工具等于替他丢掉点名的渠道（实录：私聊「krea2 鬼针草，
        # 横屏，和泉纱雾」→ 出 silver 漫画 10 格）。
        "**用户点名了具体渠道（nffa / krea2 鬼针草 / 三档 / qwen…）时别用这个"
        "工具**——点名渠道优先级最高，那种情况用 generate_image 出一张。\n\n"
        "参数：\n"
        "- brief（必填）：剧情 + 角色。把用户想要的故事、角色、场景写清楚，"
        "不用自己写分镜——分镜交给编剧。用户提到的角色名、作品名照抄进去。\n"
        "- panels：格数。用户报了数字就用用户的（「10个」「20格」）；"
        "没报就**不传**（silver 默认 10 / anima 默认 3）。硬上限 50。\n"
        "- style：渲染渠道。默认 silver；用户点名「anima多图 / anima 多图」时"
        "传 anima（anima 配方、默认 3 张）。**除此之外的画风名（qwen / jank 等）"
        "一律忽略**，别传、也别在回话里提。\n\n"
        "提交后系统会**直接**发一句回执到会话里，你**不要再复述张数、"
        "不要说「稍等 / 马上好」**——图会自己发出来。"
    ),
    "function": _generate_comic,
    "parameters": {
        "type": "object",
        "properties": {
            "brief": {
                "type": "string",
                "description": "剧情 + 角色。写清用户要的故事、角色（名字/作品名照抄）、"
                               "场景与要求。不用自己写分镜，编剧会补全每格画面。",
            },
            "panels": {
                "type": "integer",
                "description": "格数。用户报了数字（「10个」「20格」）就用用户的；"
                               "没报就**不传**（silver 默认 10 / anima 默认 3）。上限 50。",
            },
            "style": {
                "type": "string",
                "enum": ["silver", "anima"],
                "description": "渲染渠道。默认 silver；用户点名「anima多图」时传 anima。",
            },
        },
        "required": ["brief"],
    },
}
