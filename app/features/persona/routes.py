"""网页端角色扮演的 HTTP 接口（2026-11-03）。

## 为什么要有它

`persona.py` 那套引擎本来就是平台无关的——`run_turn()` 只管「一句话进、
一段叙述出」，QQ 只是其中一个调用方。用户反馈「QQ 单纯的指令很多人根本
不会玩，网页端点按钮更直观」，所以补一层网页入口。

**引擎一行都不改**：这里只做「解析请求 → 调 persona → 包成 JSON」。
会话键用 `web_<qq>`，和 QQ 的 `private_<qq>` 完全隔离——同一个人在两边
各聊各的，互不串味。

## 身份

沿用画廊那套：请求带 `qq` 参数，用 `friend_auth.QQ_RE` 校验。
没有登录态也能跑单人本地的场景（不传 qq 时退回 `web_local`）。
"""
import json
import logging
import os
import threading
import time

from flask import Blueprint, Response, jsonify, request, send_file

from app.features.persona import billing as persona_billing
from app.features.persona import writing_style
from app.core import usage
from app.core.admin_access import LOCAL_ADDRS, is_lan_addr
from app.gateways import friend_auth
from app.integrations import llm
from app.features.persona import service as persona
from app.features.persona import voice as persona_voice
from app import (config)
from app.features.chat import background as chat_bg

log = logging.getLogger("persona_api")

bp = Blueprint("persona_api", __name__)


def _persona_customs(body):
    """扮演请求里玩家自带的模型列表（2026-11-09）。

    新前端传 `custom_models`（数组顺序 = 降级顺序）；老前端传 `custom`
    （单条 dict），两种都认，语义统一是「链尾备胎」而不是整轮换人。

    ⚠️ 没带字段也必须返回 `[]`，不能返回 None：在 llm 那边 None 是「非扮演
    请求」，会接回含付费官方 DeepSeek 的全局链；`[]` 才是「扮演请求、玩家
    没配自己的模型」。
    """
    raw = body.get("custom_models")
    if isinstance(raw, list):
        return raw
    one = body.get("custom")
    return [one] if isinstance(one, dict) and one else []


@bp.before_request
def _apply_model_choice():
    """把请求里的 `model` 挂到本线程（2026-11-14）。

    body 里带 `model` 就按白名单校验后用它；没带 = 用默认（v4.1-flash）。
    **不写进任何持久状态**——前端自己记在 localStorage，切换会话不影响。
    校验失败静默回默认，不报错：玩家手里可能存着一条已经下线的模型名。
    """
    try:
        body = request.get_json(silent=True) or {}
        persona.set_model_override(body.get("model"))
    except Exception:                                     # noqa: BLE001
        persona.set_model_override("")
    return None


@bp.after_request
def _attach_model_used(resp):
    """所有扮演回包都带上本轮真正使用的模型，供「当前模型」按钮显示。

    放在 after_request 而不是每个 out = {} 里补一行：这些回包有十来处，漏一个
    就表现为「某条支线不刷新模型」。读的是请求线程的线程本地值（finally 里
    只摘链配置、不清这个标记，见 llm.set_custom_override）。
    """
    used = llm.persona_last_model()
    if used and resp.is_json:
        try:
            d = resp.get_json() or {}
            if isinstance(d, dict):
                d["model_used"] = used
                resp.set_data(json.dumps(d, ensure_ascii=False))
        except Exception:                                # noqa: BLE001
            pass                                    # 标记只是展示，坏了别拦回包
    return resp


@bp.errorhandler(llm.PersonaChainExhausted)
def _persona_chain_down(e):
    """扮演链路全挂：不回退付费官方，回一个让前端弹窗引导的码。"""
    log.warning("[persona] 扮演链路不可用：%s", e)
    return jsonify({
        "ok": False,
        "code": "relay_down",
        "error": "网页扮演暂时用不了：公共免费的 %s 连不上，且不再用站主付费的官方兜底。"
                 "请接一个你自己的模型，或充值后再试" % config.PERSONA_PUBLIC_LABEL,
        "has_custom": bool(getattr(e, "has_custom", False)),
        "detail": str(e)[:160],
    }), 503


# ─── 代充计费：请求上下文 + 玩家只读接口（2026-11-10）──────
#
# 归属挂在请求线程上：before_request 认一次登录 QQ，teardown_request 摘掉。
# 后台提炼记忆的线程拿不到它，所以不会误把站主的 Key 记到玩家头上；游客和
# 没登记过的人 `begin()` 会直接挂空，账本里连零元流水都不会多一条。
# 放在钩子而不是六个 `set_custom_override` 调用点各包一层：聊天 / 跳过 /
# 切时段 / 收场 / 跨天早晨……每条支线都会跑 LLM，漏一个就少记一笔。

@bp.before_request
def _begin_persona_billing():
    try:
        persona_billing.begin(_qq())
    except Exception:                                    # noqa: BLE001
        log.warning("[persona] 计费上下文挂载失败", exc_info=True)


@bp.teardown_request
def _end_persona_billing(exc):
    try:
        persona_billing.end()
    except Exception:                                    # noqa: BLE001
        pass


def _billing_days():
    try:
        return max(1, min(90, int(request.args.get("days") or 7)))
    except (TypeError, ValueError):
        return 7


@bp.route("/api/persona/models")
def persona_models_api():
    """网页端能挑哪几个模型（2026-11-14）。

    只读白名单，**不暴露 provider / base_url / key**：那是站主的东西。
    前端拿 `id` / `label` / `note` 画一排按钮，选中后随每轮 body 带 `model`。
    """
    cur = persona.display_model()
    # 2026-12-05 用户拍板：没充值的玩家看不到「站主付费的官方」这一项。
    # 以前白名单把官方排第一、还当默认下发，前端一切默认就选中它，
    # 后端再按「跟随全局」（全局槽也是官方）放行，等于免费烧站主的 key。
    paid_ok = False
    try:
        from app.features.persona import billing as persona_billing
        paid_ok = persona_billing.paid_enabled()
    except Exception:                                    # noqa: BLE001
        paid_ok = False
    models = [m for m in config.PERSONA_MODELS if paid_ok or not m.get("paid")]
    default = config.PERSONA_MODEL_DEFAULT
    if not any(m["id"] == default for m in models):
        default = models[0]["id"] if models else ""
    current = cur.get("id") or ""
    if not any(m["id"] == current for m in models):
        current = ""
    return jsonify({
        "ok": True,
        "models": [{"id": m["id"], "label": m.get("label") or m["id"],
                    "note": m.get("note") or ""} for m in models],
        "default": default,
        "current": current,
        # 公共免费那一行的显示名（2026-11-24）：前端别再写死「V4 Pro」，
        # 模型换了名字没换，玩家会一直看到一个已经不能用的模型名。
        "public_label": config.PERSONA_PUBLIC_LABEL,
    })


@bp.route("/api/persona/tts/cards")
def persona_tts_cards():
    """哪些角色卡接了语音（前端据此决定要不要显示「语音」按钮）。

    只读配置，不探活 3060；服务没开时按钮仍可点，点了才降级提示，
    避免每次打开角色页都去打一次内网健康检查。
    """
    return jsonify({"ok": True, "cards": list(persona_voice.voice_card_ids())})


@bp.route("/api/persona/tts", methods=["POST"])
def persona_tts():
    """把一条回复里「引号内的台词」合成 WAV（2026-11-18）。

    只认 `config/voice.json` 里登记过的角色；没登记直接 404，前端静默跳过。
    抽不到引号台词（整段都是旁白/心理）返回 204，不生成空音频。
    语音服务挂掉返回 503，调用方必须降级，不能影响聊天主链路。
    """
    body = request.get_json(silent=True) or {}
    card_id = str(body.get("card_id") or "").strip()
    text = str(body.get("text") or "")
    if not card_id or not text.strip():
        return jsonify({"ok": False, "error": "缺少角色或文本"}), 400
    if not persona_voice.profile_for_card(card_id):
        return jsonify({"ok": False, "error": "这个角色没有接语音"}), 404

    speech = persona_voice.extract_dialogue(text)
    if not speech:
        return Response(status=204)

    try:
        wav = persona_voice.synthesize(card_id, speech)
    except persona_voice.VoiceUnavailable as exc:
        log.warning("[persona] 语音合成失败 card=%s：%s", card_id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 503
    return Response(wav, mimetype="audio/wav",
                    headers={"Cache-Control": "no-store"})


@bp.route("/api/persona/billing")
def billing_view():
    """「查看」面板：余额 + 最近 N 天的命中/未命中/输出/花费 + 每日横条。

    只读，且只看自己的 QQ——身份由网关注入 / 登录 cookie 决定，客户端传的
    `qq` 在 5175 那边会被覆盖掉。游客拿到一份全零的空账本。
    """
    try:
        return jsonify({"ok": True,
                        **persona_billing.summary(_qq(), days=_billing_days())})
    except Exception:                                    # noqa: BLE001
        log.exception("[persona] 计费面板读取失败")
        return jsonify({"ok": False, "error": "账本暂时读不出来"}), 500


@bp.route("/api/persona/billing/export.csv")
def billing_export():
    """按笔明细 CSV（带 BOM，Excel 直接双击）。同样是只读、只导自己那份。

    不走 `Content-Disposition` 下载：5175 的 `_forward` 只透传少数几个头，
    附件名会丢。前端改成 fetch 文本 → Blob → <a download>，一条头都不用加。
    """
    try:
        days = _billing_days()
        rows = persona_billing.read_calls(_qq(), days=days)
        body = persona_billing.csv_text(rows)
        return Response(body, mimetype="text/csv; charset=utf-8")
    except Exception:                                    # noqa: BLE001
        log.exception("[persona] 计费明细导出失败")
        return jsonify({"ok": False, "error": "明细暂时导不出来"}), 500


# 游客身份 cookie（2026-11-03）。和登录 cookie 分开：游客换浏览器会重来，
# 这是已知且接受的——体验版是为了让人尝到甜头，不是防盗版。
GUEST_COOKIE = "gs_id"
GUEST_COOKIE_TTL = 30 * 24 * 3600      # cookie 活 30 天（对话数据只保 24 小时）

# 游客固定演这一张卡（2026-11-05 用户拍板：**只给一个角色**，不再允许换人）。
# `junior` = 学妹（谦逊、崇拜学长、略带羞涩）。
GUEST_CARD_ID = "junior"


def _guest_free(ckey):
    """游客一律自由模式（2026-11-05 用户拍板）。

    体验版没有攻略面板、没有模式开关，所以不该被档位/结局/戒备锁住。
    必须**显式**写一条 free 记录：`affection._ensure` 给没有记录的线默认建的
    是 raid（2026-11-04「一进来就是攻略模式」留下的行为），不写就会跑成攻略。
    已经有 free 记录就直接返回——不每轮都碰状态文件。
    """
    ent = persona._entry(ckey) or {}                      # noqa: SLF001
    aff = ent.get("affection") if isinstance(ent, dict) else None
    if isinstance(aff, dict) and str(aff.get("mode") or "") == "free":
        return
    try:
        from app.features.persona import affection
        affection.set_mode(ckey, False)
    except Exception:                                     # noqa: BLE001
        log.warning("游客线转自由模式失败 %s", ckey, exc_info=True)


# ── 「回复 ↔ 漫画页」映射（2026-11-03）────────────────────
#
# 出图成功后存一份「哪条回复 → 漫画第几页」到**服务器**。以前这层关联只活
# 在浏览器 localStorage（picStore）里，换设备/手机重登/清缓存就全丢——历史
# 气泡下面空空如也，但图明明在服务器磁盘上。
# 结构：{会话线 key: {"ai3": {"sid": "9J74", "page": 5}}}
_PIC_LOCK = threading.Lock()

# 射精收尾的并发闸（2026-11-06）：同一条线同一时刻只允许一次生成。
# 前端那边点得再急、或者网络重发，这里只认第一发。
_FIN_GUARD = threading.Lock()
_FIN_BUSY = set()


def _pic_map_path():
    from app.config import BASE_DIR
    return os.path.join(str(BASE_DIR), "state", "persona_pic_map.json")


def _pic_map_load():
    try:
        with open(_pic_map_path(), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def _pic_map_set(key, ai_key, val):
    with _PIC_LOCK:
        d = _pic_map_load()
        d.setdefault(key, {})[ai_key] = val
        tmp = _pic_map_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)
        os.replace(tmp, _pic_map_path())


def _pic_map_clear(key):
    """清空存档时连图映射一起抹（2026-11-04）。

    不清的话：清空后重开同一条线，归档行号从 0 重新数，旧的 `n5` 会挂到
    新对话的第 6 条上 —— 图又「自己跑到最新消息下面」了。
    """
    with _PIC_LOCK:
        d = _pic_map_load()
        if key not in d:
            return
        d.pop(key, None)
        tmp = _pic_map_path() + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False)
            os.replace(tmp, _pic_map_path())
        except OSError:
            log.exception("图片映射清理失败 %s", key)


def _pic_map_drop_tail(key, dropped, total):
    """回退后抹掉被删那几条的图映射（2026-11-04）。

    归档行号是**复用**的：退掉最后一轮再聊，新一轮还是占 `n<total-2>`/
    `n<total-1>` 这两个号——旧映射不删，上一次那张图会「鬼影」到新气泡上
    （和 `_pic_map_clear` 注释里是同一类坑，只是范围小）。
    `total` 是回退**前**的归档长度，被删的是最后 `dropped` 行。
    """
    if dropped <= 0 or total <= 0:
        return
    slots = ["n%d" % i for i in range(max(0, total - dropped), total)]
    with _PIC_LOCK:
        d = _pic_map_load()
        ent = d.get(key)
        if not ent:
            return
        for s in slots:
            ent.pop(s, None)
        tmp = _pic_map_path() + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False)
            os.replace(tmp, _pic_map_path())
        except OSError:
            log.exception("回退图片映射清理失败 %s", key)


def _local_owner_qq():
    """5174 本机/局域网直连：直接按站主身份，不再弹登录。

    只认 **5174 端口**，且必须没有 5175 反代的 `X-Friend-Token`、没有
    Cloudflare 隧道的 `CF-Connecting-IP` / `CF-Ray`：
      · 5174 本机 localhost、127.0.0.1 → 站主
      · 同网段 192.168.x.x:5174 → 站主（用户 2026-11-19 确认）
      · 5175 / 公网隧道 → 保持原来的登录/游客逻辑，不能靠 Host 头绕过
    """
    owner = str(getattr(config, "GALLERY_OWNER_QQ", "") or "").strip()
    if not owner:
        return ""
    if request.headers.get("X-Friend-Token"):
        return ""
    if (request.headers.get("CF-Connecting-IP")
            or request.headers.get("CF-Ray")):
        return ""
    host = str(request.host or "").lower()
    if not host.endswith(":5174"):
        return ""
    addr = request.remote_addr or ""
    if addr in LOCAL_ADDRS or is_lan_addr(addr):
        return owner
    return ""


def _qq():
    """取当前用户。跟 `gallery_api._qq()` 同一套口径：query 或 body 里带。

    2026-11-03：加了 cookie 兜底——5175 网关会把登录态 cookie 一起转过来，
    不用每次都在 URL 上挂 `?qq=`。
    """
    qq = str(request.args.get("qq") or "").strip()
    if not qq:
        body = request.get_json(silent=True) or {}
        qq = str(body.get("qq") or "").strip()
    if qq and friend_auth.QQ_RE.match(qq):
        return qq
    # 登录 cookie（5175 网关转发时带来的）
    try:
        ck = friend_auth.check_cookie(
            request.cookies.get(friend_auth.COOKIE_NAME))
    except Exception:                              # noqa: BLE001
        ck = None
    # 5174 本机/局域网直连没有登录态时，按站主身份兜底；5175/隧道已在
    # `_local_owner_qq()` 里排除，不会因为反代 Host 看起来像本机就放行。
    return ck or _local_owner_qq()


def _guest_id():
    """取游客 id；没有就当场签一个。返回 (裸 uuid, 需要下发的 cookie 值)。"""
    from app.gateways import guest
    raw = request.cookies.get(GUEST_COOKIE) or ""
    uid = guest.check_id(raw)
    if uid:
        return uid, ""
    token = guest.issue_id()
    return guest.check_id(token), token


def _who():
    """这一轮是谁：`("member", qq)` 或 `("guest", uuid)`。

    登录优先。游客是兜底——用户 2026-11-03 定：登录能无限聊，游客体验 15 轮。
    """
    qq = _qq()
    if qq:
        return "member", qq, ""
    uid, token = _guest_id()
    return "guest", uid, token


def _attach_guest_cookie(resp, token):
    """给游客下发身份 cookie（只在第一次需要签发时调）。"""
    if token:
        resp.set_cookie(GUEST_COOKIE, token, max_age=GUEST_COOKIE_TTL,
                        httponly=True, samesite="Lax", path="/")


def _key(qq):
    """网页会话的基础键。**和 QQ 的 `private_<qq>` 分开**，两边各聊各的。

    不隔离的话，网页上说一句、QQ 上接着说，会变成同一个上下文，
    用户会看到「她怎么突然记得我在另一头说过的话」。
    """
    return "web_" + (qq or "local")


def _active_key(base):
    """「这个人此刻在跟谁演」→ 真正要用的会话键。

    2026-11-03 用户要求：「选择其他的角色就是另一个会话了」。

    所以一个 base（`web_<qq>`）下可能同时挂着多个角色的活跃态：

        web_2509355624__izumi_sagiri   演纱雾时的历史
        web_2509355624__rem            演雷姆时的历史

    怎么知道「此刻」是哪个？看 base 上记的 `card`——`switch()` 会写进去。
    base 上没有记录时（还没选过角色）就返回 base 本身，保持老行为。

    这样：
      · 切角色 → 切到另一条独立的线，历史不混
      · 切回来 → 接着原来那条线聊
      · 不传角色 → 用最近演的那个
    """
    try:
        ent = persona._entry(base) or {}                  # noqa: SLF001
    except Exception:                                     # noqa: BLE001
        return base
    cid = str(ent.get("card") or "").strip()
    if not cid:
        return base
    # 存档槽（2026-11-08）：base 上记着 slot 就派生带后缀的线键；
    # 老档没有这个字段，按 0 走——key 和以前一模一样。
    try:
        slot = int(ent.get("slot") or 0)
    except (TypeError, ValueError):
        slot = 0
    return persona._card_key_slot(base, cid, slot)        # noqa: SLF001


def _card_json(card):
    if not card:
        return None
    return {
        "id": card.get("id") or "",
        "name": card.get("name") or "",
        # 她真正的名字（2026-11-09）：页面标题优先显示它，卡名仍用于命令。
        "charName": card.get("charName") or "",
        "description": card.get("description") or "",
        "personality": card.get("personality") or "",
        "avatar": card.get("avatar") or "",
        # 自建卡标记（2026-11-09）：左栏分「官方角色 / 我的角色」两组用。
        # `owner` 是归属 QQ 号，官方卡恒为空串——列表里只给 id 和「是不是我的」，
        # 卡面正文不发（要全文走 `/api/persona/my_cards/<id>` 自己那份）。
        "owner": card.get("owner") or "",
        "mine": bool(card.get("owner")),
    }


@bp.route("/api/persona/writing_styles")
def writing_styles():
    """文风档位清单（2026-11-06）。

    前端下拉从这儿取，档位文案只在 `app/writing_style.py` 一处维护。
    纯静态、不含用户数据，游客也能读。
    """
    return jsonify({"ok": True, "styles": writing_style.style_list(),
                    "default": writing_style.DEFAULT_MODE})


@bp.route("/api/persona/cards")
def list_cards():
    """可选角色列表：网页左栏用。hidden 的卡是暂下架，不进这个列表
    （卡池页 /api/characters 仍能看到全部，那边的开关管上下架）。

    2026-11-09 玩家自建角色：`my_cards` 是**这个人自己**建的卡，只有登录用户有，
    游客恒空。它们不进 `cards`——`cards` 的语义（官方库）保持不变，别的调用点
    和管理页都不必知道自建卡的存在。
    """
    out = []
    for c in persona.load_cards():
        if c.get("hidden"):
            continue
        out.append(_card_json(c))
    role, who, _token = _who()
    mine = []
    if role != "guest":
        for c in persona.load_user_cards(who):
            if c.get("hidden"):
                continue
            mine.append(_card_json(c))
    return jsonify({"ok": True, "cards": out, "my_cards": mine,
                    "my_max": persona.USER_CARD_MAX})


def _user_card_json(card):
    """自建卡的**可编辑全字段**，够前端把表单原样回填。

    只发玩家自己能写的那些：`char_lora` / `referenceImage` / `hidden` 即便卡里
    有也不回给前端——回给了也改不动（`_clean_user_fields` 不认），白白让人
    以为那是个能填的框。
    """
    if not card:
        return None
    out = _card_json(card)
    for k in persona.USER_FIELD_MAX:
        out[k] = card.get(k) or ""
    # 起点：只回玩家能写、而且**在新档（v2）上真生效**的那几个。
    # `start_level` / `start_arousal` 是 v1 老标尺的字段，回给前端只会让人
    # 以为填了有用（2026-11-09 用户口径：关系起点删掉，冲动走 v2 的 0~4 档）。
    for k in ("start_value", "start_confess", "start_yandere",
              "start_arousal_tier"):
        out[k] = card.get(k)
    out["start_together"] = bool(card.get("start_together"))
    out["level_names"] = card.get("level_names") or []
    out["stateBehavior"] = card.get("stateBehavior") or {}
    out["pregnancyEnabled"] = bool(card.get("pregnancyEnabled", True))
    out["createdAt"] = card.get("createdAt") or 0
    return out


def _member_only():
    """自建卡接口的身份闸：登录用户 → `(qq, None)`；游客 → `(None, 403 响应)`。

    qq **只从 `_who()` 拿**（5175 网关用登录 cookie 覆写 `params["qq"]` 送过来，
    游客请求自带的 qq 会被网关剥掉），body 里传什么都不认。
    """
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "error": "登录后才能建自己的角色",
                        "limit": True})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return None, resp
    return who, None


@bp.route("/api/persona/my_cards")
def my_cards_list():
    """这个人的自建卡（全字段）。`?card=<id>` 只看一张。"""
    who, deny = _member_only()
    if deny is not None:
        return deny
    want = str(request.args.get("card") or "").strip()
    # 起点那几颗问号的文案：全从 v2 配置读（`affection.v2_start_help`），
    # 前端一份文案都不写死——改配置不用重启、也不用动 HTML。
    try:
        from app.features.persona import affection
        help_ = affection.v2_start_help()
    except Exception:                                     # noqa: BLE001
        help_ = {}
    if want:
        if persona.user_card_owner(want) != who:
            return jsonify({"ok": False, "error": "没有这张卡"}), 404
        return jsonify({"ok": True, "card": _user_card_json(persona.get_user_card(who, want)),
                        "start_help": help_,
                        "field_max": persona.USER_FIELD_MAX})
    return jsonify({"ok": True,
                    "cards": [_user_card_json(c)
                              for c in persona.load_user_cards(who)],
                    "max": persona.USER_CARD_MAX,
                    "start_help": help_,
                    "field_max": persona.USER_FIELD_MAX})


@bp.route("/api/persona/my_cards", methods=["POST"])
def my_cards_create():
    """新建自建卡。body 就是卡面字段（见 `_card_json` / `USER_FIELD_MAX`）。

    路径上没有 id = 建；`POST /api/persona/my_cards/<id>` = 改。
    **不用 PUT**：5175 的通配转发只放 GET/POST/DELETE 三种方法过来。
    """
    who, deny = _member_only()
    if deny is not None:
        return deny
    body = request.get_json(silent=True) or {}
    card, err = persona.make_user_card(who, body)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "card": _user_card_json(card)})


@bp.route("/api/persona/my_cards/<cid>", methods=["POST"])
def my_cards_edit(cid):
    """改自己的一张自建卡：只覆盖 body 点名的字段，其余保持原值。"""
    who, deny = _member_only()
    if deny is not None:
        return deny
    body = request.get_json(silent=True) or {}
    card, err = persona.edit_user_card(who, str(cid or "").strip(), body)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "card": _user_card_json(card)})


@bp.route("/api/persona/my_cards/<cid>", methods=["DELETE"])
def my_cards_delete(cid):
    """删自己的一张自建卡。正在演的那条线不受影响（按 id 存的档还在）。"""
    who, deny = _member_only()
    if deny is not None:
        return deny
    ok, err = persona.remove_user_card(who, str(cid or "").strip())
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "id": cid})


# 同一个人同时只允许一个生成在跑（2026-11-28）：2 万字输入 + 四五千字输出的
# 单次调用要十几秒到一分钟，连点几下会排进好几个一样的调用，既白等也容易把
# 中转站打到限流。中转站免费，所以**不做每日次数限制**，只挡这一层。
_GEN_RUNNING = set()
_GEN_LOCK = threading.Lock()


@bp.route("/api/persona/card_from_text", methods=["POST"])
def card_from_text_api():
    """贴一段原文 → AI 生成一张自建角色卡 → **直接落库**（2026-11-28 用户拍板）。

    为什么直接建卡而不是回草稿让前端填表：用户原话「创建完成之后自动保存，
    后期我们也是可以在创建角色之后去对这个角色进行编辑的」。落库仍然走
    `make_user_card`（权限、长度、重名、卡数上限一道不少），所以不是绕过校验。

    入参：{text: 原文(≤2 万字，超了服务端自动截), who: 以谁为基准(必填)}
    出参：{ok, card, markdown, truncated, note}
    """
    from app.features.persona import card_from_text as cft

    who, deny = _member_only()
    if deny is not None:
        return deny
    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "")
    target = str(body.get("who") or "").strip()[:40]
    if not text.strip():
        return jsonify({"ok": False, "error": "没贴原文"}), 400
    if not target:
        return jsonify({"ok": False,
                        "error": "要填「以谁为基准」——原文里那个角色的名字"}), 400
    with _GEN_LOCK:
        if who in _GEN_RUNNING:
            return jsonify({"ok": False,
                            "error": "上一张还在生成，等它出来再试"}), 429
        _GEN_RUNNING.add(who)
    try:
        with usage.scope("private_%s" % who):
            card, err, meta = cft.generate(text, target)
            if err:
                return jsonify({"ok": False, "error": err}), 400
            saved, err, renamed = cft.save(who, card)
        if not saved:
            return jsonify({"ok": False, "error": err or "建卡失败"}), 400
        return jsonify({
            "ok": True,
            "card": _user_card_json(saved),
            "markdown": cft.to_markdown(saved),
            "truncated": bool(meta.get("truncated")),
            "note": ("和你已有的卡重名，自动命名为「%s」" % saved.get("name")
                     if renamed else ""),
        })
    finally:
        with _GEN_LOCK:
            _GEN_RUNNING.discard(who)


def _card_by_id(cid, qq=""):
    """按 id 或名字找卡。

    2026-11-03：`persona.find_card()` 先查卡列表缓存，测试里换过
    `AGENTS_DIR` 之后那份缓存可能还指着旧目录。这里直接遍历
    `load_cards()` 的结果——它自己会处理缓存，不做二次 clear。

    2026-11-09 玩家自建卡：id 以 `u<qq>_` 开头的走归属分支（这条调用点上的
    id 来自**这个人自己**的线键，所以不需要再问「是谁」）；传了 `qq` 时名字
    也扫一遍自己的库。
    """
    cid = str(cid or "").strip()
    if not cid:
        return None
    owner = persona.user_card_owner(cid)
    if owner:
        if qq and owner != qq:
            return None          # 别人的自建卡对你不存在
        return persona.get_user_card(owner, cid)
    low = cid.lower()
    for c in persona.load_cards():
        if str(c.get("id") or "").lower() == low:
            return c
        if str(c.get("name") or "").lower() == low:
            return c
    for c in persona.load_user_cards(qq):
        if str(c.get("id") or "").lower() == low:
            return c
        if str(c.get("name") or "").lower() == low:
            return c
    return None


def _msgs_from(rows, start):
    """归档切片 → 前端要的消息数组。

    `n` = 归档行号（`start + i`）。前端拿它当气泡 id、图片锚点和翻页游标——
    它是稳定的：归档只增不删，而窗口序号每聊一轮就整体前移一位。
    """
    out = []
    for i, m in enumerate(rows):
        n = start + i
        if m.get("role") == "user":
            out.append({"n": n, "role": "user", "text": m.get("content") or ""})
            continue
        reply, scene, mood, intensity, state = persona.split_turn(
            m.get("content") or "")
        if reply.strip():
            out.append({"n": n, "role": "assistant", "text": reply,
                        "scene": scene, "mood": mood,
                        "intensity": intensity, "state": state})
    return out


@bp.route("/api/persona/session")
def get_session():
    """这条会话现在是什么状态：演的谁、聊了几轮、她此刻的样子。

    2026-11-04：消息从**归档**取最后 `ARCHIVE_PAGE` 条（以前是 12 条滑动窗口，
    聊过 6 轮就翻不到更早的）。更早的由 `/api/persona/history` 分页往回翻。
    """
    role, who, token = _who()

    if role == "guest":
        return _guest_session(who, token)

    key = _active_key(_key(who))
    ent = persona._entry(key) or {}                       # noqa: SLF001
    card = _card_by_id(ent.get("card"), qq=who)

    start, rows, total = persona.history_page(key)
    msgs = _msgs_from(rows, start)

    # 2026-11-19：落盘的状态偶尔没跟上（真机右栏心情/状态 `--`），
    # 用最近一条回复的元数据兜底；有落盘值仍以落盘为准。
    _b, _sc, fb_mood, fb_intensity, fb_state = persona.last_turn_meta(key)

    aff = _aff_status(key)
    # 状态行跟着「她说的最后一句话」走（2026-11-04）：刷新后历史里没有
    # 每轮的 aff 快照，手机端就整条状态凭空消失。只把**当前**状态挂到
    # 最后一条她的回复上——那条之后没再发生过任何事，所以它就是此刻。
    if aff and str(aff.get("mode") or "") == "raid":
        for m in reversed(msgs):
            if m.get("role") == "assistant":
                m["aff"] = aff
                break

    return jsonify({
        "ok": True,
        "card": _card_json(card),
        # 这条存档里她叫什么（2026-11-09）：玩家可在右栏改名，只影响本存档。
        "charName": persona.char_name(card, "", key),
        "note": str(ent.get("note") or ""),
        "intro": str(ent.get("intro") or ""),
        "state": str(ent.get("state") or fb_state or ""),
        "mood": str(ent.get("mood") or fb_mood or ""),
        "intensity": int(ent.get("intensity") or fb_intensity or 0),
        "turns": persona.turn_total(key),
        "messages": msgs,
        "total": total,                 # 归档总条数（前端翻页的游标上限）
        "more": start > 0,              # 还有更早的可以往回翻
        "affection": aff,
        "day": persona.game_day(key),
        "phase": persona.game_phase(key),
        "preg": persona.pregnancy_status(key),
        "role": "member",
        "rolled_back": bool(ent.get("rollback_done")),
        # 出图渠道：整个账号共用，前端弹窗右上角直接显示上次用的那个。
        "shotSkill": persona.shot_pref(who),
        # 还没回答的「射在哪里」（2026-11-06）：刷新/断线后前端靠它重弹，
        # 不然高潮值都扣了、正文却永远缺一块。
        "pending": persona.pending_finish(key),
    })


@bp.route("/api/persona/opening")
def persona_opening():
    """开场导读：她此刻在哪、在干什么、你们什么关系、从哪儿开口。

    2026-11-04 用户要的：「不然我就莫名其妙地开始了，都不知道怎么聊」。
    没有历史的新线上，网页先画一块灰条说明背景；生成一次就缓存进状态，
    清空存档后重铺。生成失败回空串，前端就不画那块（不该挡住整页）。
    """
    role, who, _token = _who()
    if role == "guest":
        # 游客攻略化（2026-11-05）：游客也有自己的线，同样给开场导读——
        # 「莫名其妙地开始，不知道怎么聊」对游客更是劝退。
        ckey = _guest_line(who)
        if ckey is None:
            return jsonify({"ok": True, "intro": ""})
        return jsonify({"ok": True, "intro": persona.opening(ckey)})
    key = _active_key(_key(who))
    return jsonify({"ok": True, "intro": persona.opening(key)})


@bp.route("/api/persona/history")
def history():
    """往回翻更早的聊天记录（2026-11-04）。

    以前网页只喂 12 条滑动窗口，聊过 6 轮就看不到更早的——数据其实一直在
    `persona_archive_*.jsonl` 里，只是接口没给。现在首屏给最后一页，往上滚
    一页要一页。

    query:
      - `before`：归档行号（不含），不传 = 最后一页
      - `limit`：一页多少条，默认 `persona.ARCHIVE_PAGE`

    游客攻略化（2026-11-05）后也有归档，同一套分页照给——30 轮也够翻几页的。
    """
    role, who, _token = _who()
    if role == "guest":
        ckey = _guest_line(who)
        if ckey is None:
            return jsonify({"ok": True, "messages": [], "total": 0,
                            "more": False})
        key = ckey
    else:
        key = _active_key(_key(who))
    start, rows, total = persona.history_page(
        key, request.args.get("before"), request.args.get("limit"))
    return jsonify({
        "ok": True,
        "messages": _msgs_from(rows, start),
        "total": total,
        "more": start > 0,
    })


def _aff_status(key):
    """这条线的好感状态（给网页状态条）；没开过攻略返回 None。"""
    try:
        from app.features.persona import affection
        return affection.status(key)
    except Exception:                                     # noqa: BLE001
        return None


def _aff_panel(key):
    """整张状态面板（2026-11-04 深夜）：网页右栏的竖排表直接画这个。

    和 `status` 分开是因为两者给的东西不一样：`status` 是「此刻那几个词」，
    面板是**全部档位 + 当前卡在第几个**。前端要画「一列一列看数值」，
    只有 status 是不够的——它拿不到「下一级叫什么、还差多少」之外的行。
    """
    try:
        from app.features.persona import affection
        return affection.panel(key)
    except Exception:                                     # noqa: BLE001
        return None


def _guest_line(uid):
    """游客的 persona 线键：**固定学妹，一条线，不能换人**。

    2026-11-05 用户拍板回到单角色体验：游客只演 `GUEST_CARD_ID`（学妹），
    不提供切角色——既然只有一个角色，也就没有「演谁」要记，没有多线。
    每条游客线都强制自由模式（见 `_guest_free`），体验版没有攻略模式。
    """
    card = _card_by_id(GUEST_CARD_ID)
    if card is None:
        cards = persona.load_cards()
        card = cards[0] if cards else None
    if card is None:
        return None
    ckey = persona.card_key("guest_" + str(uid or ""), str(card.get("id") or ""))
    if persona._entry(ckey) is None:                      # noqa: SLF001
        persona.switch(ckey, card)
        log.info("游客新线：%s（%s）", ckey, card["name"])
    _guest_free(ckey)
    return ckey


def _guest_sweep():
    """清掉超过 `guest.GUEST_TTL` 没动的游客线（2026-11-05）。

    游客改走 persona 存储后，历史/归档/好感都挂在 `guest_*` 线上——
    老 guest 目录那套「只点名不删」的约定不再够用，状态文件会一直涨。
    这里按**窗口文件的 mtime** 判过期，整线擦掉（历史+好感+条目一起）。
    只在游客聊天入口调用：读 state 的 key 列表 + 每个 key 一次 getmtime，
    量级很小。
    """
    import os
    import time
    from app.gateways import guest as G
    now = time.time()
    state = persona._load_state()                         # noqa: SLF001
    stale = []
    for key in list(state):
        if not key.startswith("guest_"):
            continue
        try:
            age = now - os.path.getmtime(persona._hist_path(key))  # noqa: SLF001
        except OSError:
            continue                       # 从没聊过 / 已清：不动
        if age > G.GUEST_TTL:
            stale.append((key, age))
    for key, age in stale:
        try:
            persona.wipe(key)
            log.info("游客线过期清理：%s（%.1f 小时没动）", key, age / 3600.0)
        except Exception:                                 # noqa: BLE001
            log.exception("游客线清理失败 %s", key)


def _guest_turns(ckey):
    """游客已用轮数 = 归档里的 assistant 条数。

    ⚠️ 不能拿 persona 线的 `turns` 字段——那是**小记压缩计数**，每满
    `NOTE_EVERY_TURNS` 轮被 `compress_note` 清零，拿来当额度永远到不了 30。
    归档只增不删、每轮恰好 +2 行，数 assistant 就是真实轮数。
    """
    try:
        rows = persona.load_archive(ckey)
    except Exception:                                     # noqa: BLE001
        return 0
    return sum(1 for r in rows if (r or {}).get("role") == "assistant")


def _guest_session(uid, token):
    """游客的会话状态。

    2026-11-05：和登录用户同一个会话形状（归档分页 / 开场导读 / 状态都给），
    只多 `remaining` / `limit` 两个字段——30 轮上限保留（用户拍板），
    到顶后前端锁输入框引导登录。固定学妹、默认自由模式。
    """
    from app.gateways import guest
    ckey = _guest_line(uid)
    if ckey is None:
        return jsonify({"ok": False, "error": "没有可用角色"}), 500

    ent = persona._entry(ckey) or {}                      # noqa: SLF001
    card = _card_by_id(ent.get("card"))
    start, rows, total = persona.history_page(ckey)
    msgs = _msgs_from(rows, start)

    aff = _aff_status(ckey)
    # 和成员端同一条规则：当前状态挂到最后一她的回复上，刷新不丢状态行。
    if aff and str(aff.get("mode") or "") == "raid":
        for m in reversed(msgs):
            if m.get("role") == "assistant":
                m["aff"] = aff
                break

    turns = _guest_turns(ckey)
    resp = jsonify({
        "ok": True,
        "card": _card_json(card),
        # 游客也能在右栏改名（2026-11-09）：存在自己那条线的 state.char_name 上。
        "charName": persona.char_name(card, "", key=ckey),
        "note": str(ent.get("note") or ""),
        "intro": str(ent.get("intro") or ""),
        "state": str(ent.get("state") or ""),
        "mood": str(ent.get("mood") or ""),
        "intensity": int(ent.get("intensity") or 0),
        "turns": turns,
        "messages": msgs,
        "total": total,
        "more": start > 0,
        "affection": aff,
        "day": persona.game_day(ckey),
        "phase": persona.game_phase(ckey),
        "preg": persona.pregnancy_status(ckey),
        "role": "guest",
        "remaining": max(0, guest.GUEST_TURNS - turns),
        "limit": guest.GUEST_TURNS,
        "rolled_back": bool(ent.get("rollback_done")),
    })
    _attach_guest_cookie(resp, token)
    return resp


@bp.route("/api/persona/switch", methods=["POST"])
def switch():
    """切角色。body: {name 或 id}"""
    body = request.get_json(silent=True) or {}
    want = str(body.get("id") or body.get("name") or "").strip()
    if not want:
        return jsonify({"ok": False, "error": "没说演谁"}), 400

    role, who, token = _who()
    if role == "guest":
        # 游客固定学妹（`GUEST_CARD_ID`），不提供换人（2026-11-05 用户拍板）：
        # 体验版只给一个角色，换人等于把体验版变成免费全集，也没必要。
        resp = jsonify({
            "ok": False,
            "error": "体验版只能玩学妹。登录后可以随便换。",
            "limit": True,
        })
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp

    base = _key(who)
    card = persona.find_card(want, qq=who)
    if card is None:
        return jsonify({"ok": False, "error": "没有这个角色：%s" % want}), 404

    # 两条线都要写：
    #   base      记「此刻在演谁」（`_active_key` 靠它找）
    #   ckey      角色专属线，历史/小记/状态都挂这儿
    # 这样切角色 = 换一条独立的线，切回来还能接上。
    # （2026-11-03 起这段逻辑收进 persona.switch_line——QQ 私聊分线用的是
    #   同一套，切回旧线时小记/轮次保留的行为两边自然一致。）
    # 存档槽（2026-11-08）：不传 slot 就是老行为（slot 0，同一条线）。
    try:
        slot = int(body.get("slot") or 0)
    except (TypeError, ValueError):
        slot = 0
    slot = max(0, min(persona.SLOT_MAX - 1, slot))        # noqa: SLF001
    ckey = persona.switch_line(base, card, slot)          # noqa: SLF001
    # 默认攻略模式（2026-11-04）：切过来就把好感记录建好（按这张卡的起点），
    # 右栏一打开就有「关系 · 攻略模式」，不用等玩家先发一句话。
    try:
        from app.features.persona import affection
        affection.status(ckey)
    except Exception:                                     # noqa: BLE001
        pass
    log.info("网页切角色：%s → %s（线 %s）", base, card["name"], ckey)
    return jsonify({"ok": True, "card": _card_json(card),
                    "reply": "从现在起我是%s。" % card["name"]})


@bp.route("/api/persona/name", methods=["POST"])
def set_name():
    """给**这条存档**的女主改名（2026-11-09 用户要求）。

    只改当前线（state.char_name），不动角色卡、不影响同一张卡的其他存档；
    传空串 = 恢复用卡名 / 卡上的默认名字。
    """
    body = request.get_json(silent=True) or {}
    role, who, token = _who()
    key = _guest_line(who) if role == "guest" else _active_key(_key(who))
    if not key or not (persona._entry(key) or {}):         # noqa: SLF001
        return jsonify({"ok": False, "error": "还没有存档"}), 400
    persona.set_char_name(key, body.get("name"))
    card = persona.active_card(key)
    resp = jsonify({"ok": True, "name": persona.char_name(card, "", key=key)})
    _attach_guest_cookie(resp, token)
    return resp


# ── 存档槽（2026-11-08 用户要求）──────────────────────────
# 每张卡最多 3 个存档，玩家自己命名、自己挑一个进。
#
# 实现上**没有新建任何存储结构**：一个存档就是一条线键
# （`web_<qq>__<card>` / `_s1` / `_s2`），名字存在那条线自己的
# `slot_name` 字段上。这样列表永远和实际状态一致，不会出现
# 「索引说有存档、点进去是空的」。


def _slot_meta(base, card, slot):
    """读一个槽的摘要。不存在就返回 `{"exists": False}`。"""
    key = persona._card_key_slot(base, card["id"], slot)  # noqa: SLF001
    try:
        ent = persona._entry(key) or {}
    except Exception:                                     # noqa: BLE001
        ent = {}
    if not ent:
        return {"slot": slot, "exists": False, "name": "", "turns": 0, "day": 0}
    try:
        day = persona.game_day(key)
    except Exception:                                     # noqa: BLE001
        day = 0
    try:
        turns = persona.turn_total(key)
    except Exception:                                     # noqa: BLE001
        turns = 0
    name = str(ent.get("slot_name") or "").strip()
    return {"slot": slot, "exists": True,
            "name": name or ("存档 %d" % (slot + 1)),
            "custom": bool(name),
            "day": int(day or 0), "turns": int(turns or 0),
            "card": str(ent.get("card") or "")}


@bp.route("/api/persona/slots")
def slots_api():
    """某张卡名下的全部存档（最多 3 个）。`?card=<id 或名字>` 必传。"""
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "error": "体验版没有存档", "limit": True})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp
    want = str(request.args.get("card") or "").strip()
    card = persona.find_card(want, qq=who) if want else None
    if card is None:
        return jsonify({"ok": False, "error": "没有这个角色：%s" % want}), 404
    base = _key(who)
    out = [_slot_meta(base, card, n) for n in range(persona.SLOT_MAX)]  # noqa: SLF001
    # 当前正在用的是哪个槽
    try:
        ent = persona._entry(base) or {}                  # noqa: SLF001
        cur = int(ent.get("slot") or 0) if str(ent.get("card") or "") == card["id"] else -1
    except (TypeError, ValueError):
        cur = -1
    return jsonify({"ok": True, "card": card["id"], "cardName": card["name"],
                    "current": cur, "slots": out,
                    "max": persona.SLOT_MAX})             # noqa: SLF001


@bp.route("/api/persona/slot_name", methods=["POST"])
def slot_name_api():
    """给一个存档改名。body: {card, slot, name}。名字空 = 恢复默认「存档 N」。"""
    role, who, _token = _who()
    if role == "guest":
        return jsonify({"ok": False, "error": "体验版没有存档", "limit": True}), 403
    body = request.get_json(silent=True) or {}
    card = persona.find_card(str(body.get("card") or "").strip(), qq=who)
    if card is None:
        return jsonify({"ok": False, "error": "没有这个角色"}), 404
    try:
        slot = int(body.get("slot") or 0)
    except (TypeError, ValueError):
        slot = 0
    slot = max(0, min(persona.SLOT_MAX - 1, slot))        # noqa: SLF001
    name = str(body.get("name") or "").strip()[:16]
    base = _key(who)
    key = persona._card_key_slot(base, card["id"], slot)  # noqa: SLF001
    st = persona._load_state()                            # noqa: SLF001
    ent = st.get(key)
    if not isinstance(ent, dict) or not ent:
        return jsonify({"ok": False, "error": "这个存档还没有内容"}), 400
    if name:
        ent["slot_name"] = name
    else:
        ent.pop("slot_name", None)
    st[key] = ent
    persona._save_state(st)                               # noqa: SLF001
    return jsonify({"ok": True, "slot": slot, "name": name})


@bp.route("/api/persona/slot_wipe", methods=["POST"])
def slot_wipe_api():
    """清空一个存档（只删这个槽，不动这张卡的其它存档）。

    要玩家把确认句原样打一遍才肯删——和整份存档清空同一套防手滑。
    body: {card, slot, confirm}
    """
    role, who, _token = _who()
    if role == "guest":
        return jsonify({"ok": False, "error": "体验版没有存档", "limit": True}), 403
    body = request.get_json(silent=True) or {}
    # 确认句**带上存档名**（2026-11-08 用户要求严格）：
    # 三个存档并存时，「确认删除」这种通用句子分不出删的是哪一个。
    # 前端显示什么，这里就比什么，两个字都不能差。
    _ok_text = "删除存档：%s" % str(body.get("name") or "").strip()
    if str(body.get("confirm") or "").strip() != _ok_text:
        return jsonify({"ok": False, "error": "确认句不对，一个字都不能差"}), 400
    card = persona.find_card(str(body.get("card") or "").strip(), qq=who)
    if card is None:
        return jsonify({"ok": False, "error": "没有这个角色"}), 404
    try:
        slot = int(body.get("slot") or 0)
    except (TypeError, ValueError):
        slot = 0
    slot = max(0, min(persona.SLOT_MAX - 1, slot))        # noqa: SLF001
    base = _key(who)
    key = persona._card_key_slot(base, card["id"], slot)  # noqa: SLF001
    # 只 pop 状态条目是不够的：历史/归档/RAG 都还挂在同一个线键上，
    # 下次在同一个槽新开对话就会把旧内容读回来（2026-11-19 实测）。
    persona.wipe_slot(key)                                 # noqa: SLF001
    _pic_map_clear(key)                                   # 出图映射跟着删
    # 删的正好是当前在用的槽 → base 退回「没在演」，免得继续写进一个空档
    try:
        ent = persona._entry(base) or {}                  # noqa: SLF001
        if (str(ent.get("card") or "") == card["id"]
                and int(ent.get("slot") or 0) == slot):
            st2 = persona._load_state()                   # noqa: SLF001
            st2.pop(base, None)
            # 不传 deleted，`_save_state` 会把盘上的 base 合并回来，
            # 删完仍然是「正在演这个空槽」。
            persona._save_state(st2, deleted=[base])       # noqa: SLF001
    except (TypeError, ValueError):
        pass
    return jsonify({"ok": True, "slot": slot})


@bp.route("/api/persona/leave", methods=["POST"])
def leave():
    """「出戏」：退出扮演，保留历史。"""
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": True, "reply": "体验版不用出戏，关掉页面就行。"})
        _attach_guest_cookie(resp, token)
        return resp
    key = _active_key(_key(who))
    if not persona.active_card(key):
        return jsonify({"ok": True, "reply": "本来就没在演。"})
    persona.leave(key)
    return jsonify({"ok": True, "reply": "出戏了。"})


@bp.route("/api/persona/clear", methods=["POST"])
def clear():
    """清空记忆，保留角色。游客没有「保留记忆」的概念，直接回一句话即可。"""
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": True,
                        "reply": "体验版不能清空。登录后可以随时重来。"})
        _attach_guest_cookie(resp, token)
        return resp
    key = _active_key(_key(who))
    reply = persona.clear(key)
    _pic_map_clear(key)          # 归档一起没了，图映射留着只会挂错位置
    return jsonify({"ok": True, "reply": reply})


@bp.route("/api/persona/finish", methods=["POST"])
def finish_api():
    """她高潮满了，玩家在弹窗里选「射在哪里 / 自己写做法」（2026-11-05）。

    body: `{spot?, text?, custom?}`

    2026-11-05 晚改：这里**直接生成**那一拍，不再只存选择。用户说
    「选完还要等玩家再发一句话」很别扭——他得猜什么时候该写射精。
    现在选完就出内容，玩家只负责推动剧情。

    `spot` 是预设位置（mouth/body/pussy/anus/none），`text` 是玩家自己
    写的做法；两个都给时以 `text` 为准。
    """
    body = request.get_json(silent=True) or {}
    spot = str(body.get("spot") or "").strip().lower()
    text = str(body.get("text") or "").strip()[:120]
    llm.set_custom_override(_persona_customs(body),
                            paid_after=bool(body.get("paid_after")),
                            force_model=body.get("force_model"))
    try:
        role, who, token = _who()
        if role == "guest":
            return jsonify({"ok": False, "error": "体验版没有这个"}), 403
        key = _active_key(_key(who))
        if persona.active_card(key) is None:
            return jsonify({"ok": False, "error": "还没选角色"}), 400
        # 什么都没给 = 玩家放弃这一下，不算错误（2026-11-06 挪到调用**之前**：
        # 以前和「生成失败」共用同一个 skipped 回包，前端分不清，失败了也当
        # 没事发生——用户就这么丢过一段射精文本）。
        if not spot and not text:
            persona._set_pending_finish(key, None)     # noqa: SLF001
            return jsonify({"ok": True, "skipped": True, "reply": ""})
        # ── 防重复（2026-11-06 用户报「点了射精之后一直刷屏」）────────────
        #
        # 一次高潮只能生成一段。两道闸：
        #   1. 没有待办就别生成——待办在第一次成功时就清掉了，后来的重复
        #      请求到这里已经是空的，直接跳过，不会再召唤一次模型；
        #   2. 进程内互斥——生成要七八秒，这期间的并发请求全部挡掉。
        # 用户那边看到的就是「点一次、等几秒、一段」，不会连出三四段。
        pend = persona.pending_finish(key)
        if pend is None:
            log.info("[finish] 没有待办，跳过重复请求 %s", key)
            return jsonify({"ok": True, "skipped": True, "reply": "",
                            "why": "no-pending"})
        with _FIN_GUARD:
            if key in _FIN_BUSY:
                log.info("[finish] 上一发还没写完，挡掉并发 %s", key)
                return jsonify({"ok": True, "skipped": True, "reply": "",
                                "why": "busy"})
            _FIN_BUSY.add(key)
        # ★ 先把待办摘掉再生成（2026-11-06 用户第三次报「还是弹」）：
        # 以前是「生成成功之后才清」，可生成要七八秒，这期间任何一次
        # `/api/persona/session`（切角色、切回标签页、翻历史）都会读到它，
        # 于是又弹一次。现在点下去就摘，生成期间弹窗不可能再出现；
        # 万一生成了却没写出来，再把待办放回去让玩家重试。
        persona._set_pending_finish(key, None)         # noqa: SLF001
        try:
            with usage.scope(key):
                turn = persona.finish_action(key, spot=spot, text=text)
        finally:
            with _FIN_GUARD:
                _FIN_BUSY.discard(key)
        if turn is None or not turn.reply.strip():
            persona._set_pending_finish(key, pend)     # noqa: SLF001
            return jsonify({"ok": False, "error": "这一下没写成，再试一次"}), 502
        out = {"ok": True, "reply": turn.reply, "scene": turn.scene,
               "mood": turn.mood, "intensity": turn.intensity,
               "state": turn.state, "role": "member"}
        total = persona.archive_len(key)
        out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
        out["preg"] = persona.pregnancy_status(key)
        return jsonify(out)
    finally:
        llm.set_custom_override(None)


@bp.route("/api/persona/finish_night", methods=["POST"])
def finish_night_api():
    """第 5 次之后：结束 / 再来最后一次（2026-11-05）。

    body: `{last, custom?}`
    · last=true  —— 写这一夜的最后一下（**不跨天**）；前端接着调
                    `/api/persona/next_morning` 写第二天，中间插「第二天」标识。
    · last=false —— 收场，留在当晚。
    """
    body = request.get_json(silent=True) or {}
    last = bool(body.get("last"))
    llm.set_custom_override(_persona_customs(body),
                            paid_after=bool(body.get("paid_after")),
                            force_model=body.get("force_model"))
    try:
        role, who, token = _who()
        if role == "guest":
            return jsonify({"ok": False, "error": "体验版没有这个"}), 403
        key = _active_key(_key(who))
        if persona.active_card(key) is None:
            return jsonify({"ok": False, "error": "还没选角色"}), 400
        with usage.scope(key):
            turn = persona.finish_night(key, last=last)
        if turn is None or not turn.reply.strip():
            return jsonify({"ok": False, "error": "没写出来，再试一次"}), 502
        return jsonify(_turn_out(key, turn, next_stage="morning" if last else ""))
    finally:
        llm.set_custom_override(None)


@bp.route("/api/persona/next_morning", methods=["POST"])
def next_morning_api():
    """跨到第二天早晨（2026-11-05）：一次单独请求。

    单独一个接口是为了让前端在两次请求之间浮出「第二天」那个标识——
    生成期间锁输入，生成完才放开。
    """
    body = request.get_json(silent=True) or {}
    llm.set_custom_override(_persona_customs(body),
                            paid_after=bool(body.get("paid_after")),
                            force_model=body.get("force_model"))
    try:
        role, who, token = _who()
        if role == "guest":
            return jsonify({"ok": False, "error": "体验版没有这个"}), 403
        key = _active_key(_key(who))
        if persona.active_card(key) is None:
            return jsonify({"ok": False, "error": "还没选角色"}), 400
        with usage.scope(key):
            turn = persona.next_morning(key)
        if turn is None or not turn.reply.strip():
            return jsonify({"ok": False, "error": "没写出来，再试一次"}), 502
        return jsonify(_turn_out(key, turn))
    finally:
        llm.set_custom_override(None)


def _turn_out(key, turn, next_stage=""):
    """三段请求共用的回包形状（和 `/chat` 对齐，前端不用分支）。"""
    out = {"ok": True, "reply": turn.reply, "scene": turn.scene,
           "mood": turn.mood, "intensity": turn.intensity,
           "state": turn.state, "role": "member"}
    total = persona.archive_len(key)
    out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
    out["day"] = persona.game_day(key)
    out["phase"] = persona.game_phase(key)
    out["preg"] = persona.pregnancy_status(key)
    out["turns"] = persona.turn_total(key)   # 累计交流轮次（不是压缩节拍）
    # 三段请求里 `finish_night` / `next_morning` 会调用 `affection.sleep`
    # 收场，冲动/高潮/场景都变了。不把最新结果带回去，右栏要等玩家手动刷新
    # 才会更新（2026-11-06 群友反馈「切到第二天状态栏不刷新」）。
    aff_now = _aff_status(key)
    if aff_now:
        out["affection"] = aff_now
    if next_stage:
        out["next"] = next_stage
    return out


@bp.route("/api/persona/chat", methods=["POST"])
def chat():
    """一轮对话。body: {text, custom_models?}

    登录用户 → 无限；游客 → 30 轮（按 AI 回复次数算），超了硬拒绝。
    `custom_models`（2026-11-09）：[{base_url, model, api_key}, ...]——玩家
    自带的 OpenAI 兼容模型，配置只存在浏览器 localStorage，随请求带给后端
    **临时用一轮**，请求结束立刻摘掉，后端不落盘。它们是降级链的第二段：
    链头永远是公用中转站 V4 Pro，同一家重试 3 次都失败才按列表顺序往下试；
    一条都没配就由 `relay_down` 弹窗引导，绝不接全局链里付费的官方。
    老前端的 `custom`（单条 dict）也认，自动包成一条列表。
    """
    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "").strip()
    # 精确输入（2026-11-06）：主输入框可以空，只要有一个分栏有内容就能发。
    manual = persona._manual_norm(body.get("fields"))       # noqa: SLF001
    if not text and not manual:
        return jsonify({"ok": False, "error": "说点什么"}), 400

    llm.set_custom_override(_persona_customs(body),
                            paid_after=bool(body.get("paid_after")),
                            force_model=body.get("force_model"))
    try:
        return _chat_turn(text, manual, body.get("writing"))
    finally:
        llm.set_custom_override(None)


def _chat_turn(text, manual=None, writing=None):
    role, who, token = _who()

    if role == "guest":
        return _guest_chat(text, who, token, manual, writing)

    key = _active_key(_key(who))
    card = persona.active_card(key)
    if card is None:
        return jsonify({"ok": False, "error": "还没选角色"}), 400

    # 用量归属（2026-11-03）：网页端的扮演调用以前没打标签，全落进 usage 的
    # "other" 兜底，和跑图台、管理页的调用混在一起——「网页端扮演烧了多少
    # token」永远统计不出来。QQ 侧是在 qq_bot 的轮次外层包的，这里补同一层，
    # 标签用活动线键（web_<qq>__<card>），能精确到「哪个角色烧了多少」。
    with usage.scope(key):
        turn = persona.run_turn(key, text, "private", "",
                                manual=manual, writing=writing)
    if not turn.reply.strip():
        return jsonify({"ok": False, "error": "她这轮没说话"}), 502
    out = {
        "ok": True,
        "reply": turn.reply,
        "scene": turn.scene,
        "mood": turn.mood,
        "intensity": turn.intensity,
        "state": turn.state,
        "role": "member",
    }
    # 这一轮落在归档的第几行（2026-11-04）：前端拿它当气泡 id 和图片锚点。
    # 归档是「首次铺底 + 每轮追加两条」，所以最后两条就是这一轮。
    total = persona.archive_len(key)
    out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
    out["day"] = persona.game_day(key)      # 游戏内第几天（2026-11-04）
    out["phase"] = persona.game_phase(key)
    out["finish"] = str(getattr(turn, "finish", "") or "")   # 这一轮有没有内射
    out["preg"] = persona.pregnancy_status(key)
    out["turns"] = persona.turn_total(key)  # 累计交流轮次（2026-11-06）
    # 攻略模式（2026-11-03）：把这一轮的结算带给前端——AI 回复下方的
    # 状态条直接用它渲染。自由模式 turn.aff 是 None，不带这个字段。
    if getattr(turn, "aff", None):
        out["affection"] = turn.aff
    return jsonify(out)


def _guest_chat(text, uid, token, manual=None, writing=None):
    """游客的一轮。

    直接走 `persona.run_turn` 主引擎，和登录用户同一套打分/注入/归档；
    差别只剩三样：**一律自由模式**、固定学妹、30 轮上限（不能出图/删档）。
    """
    from app.gateways import guest

    _guest_sweep()                          # 顺手清过期线，量级很小
    ckey = _guest_line(uid)
    if ckey is None:
        return jsonify({"ok": False, "error": "没有可用角色"}), 500

    used = _guest_turns(ckey)
    if used >= guest.GUEST_TURNS:
        resp = jsonify({
            "ok": False,
            "error": "体验版玩完啦。登录后可以无限对话，还能让她出图。",
            "limit": True,
            "remaining": 0,
        })
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp

    # 游客的用量单独归一类（guest_<uid前8>），和登录用户的 web_ 分开——
    # 体验版是「拉新成本」，得看清楚它值不值。run_turn 内部的两次调用
    # （打分 + 正文）都在这个 scope 里。
    with usage.scope("guest_" + str(uid or "anon")[:8]):
        turn = persona.run_turn(ckey, text, "private", "",
                                manual=manual, writing=writing)
    if not turn.reply.strip():
        return jsonify({"ok": False, "error": "她这会儿有点卡"}), 502

    out = {
        "ok": True, "reply": turn.reply, "scene": turn.scene,
        "mood": turn.mood, "intensity": turn.intensity, "state": turn.state,
        "role": "guest",
        "remaining": max(0, guest.GUEST_TURNS - used - 1),
        "limit": guest.GUEST_TURNS,
    }
    total = persona.archive_len(ckey)
    out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
    out["day"] = persona.game_day(ckey)
    out["phase"] = persona.game_phase(ckey)
    out["finish"] = str(getattr(turn, "finish", "") or "")
    out["preg"] = persona.pregnancy_status(ckey)
    out["turns"] = _guest_turns(ckey)       # 累计交流轮次（2026-11-06）
    if getattr(turn, "aff", None):
        out["affection"] = turn.aff
    resp = jsonify(out)
    _attach_guest_cookie(resp, token)
    return resp


@bp.route("/api/persona/skip_day", methods=["POST"])
def skip_day_api():
    """时间跳跃（2026-11-04；2026-11-05 支持多天）：推进 days 天，**由她先开口**。

    body 可带 custom（自定义模型）——开场那一次 LLM 调用同样走它。
    """
    body = request.get_json(silent=True) or {}
    llm.set_custom_override(_persona_customs(body),
                            paid_after=bool(body.get("paid_after")),
                            force_model=body.get("force_model"))
    try:
        days = max(1, min(365, int(body.get("days") or 1)))
    except (TypeError, ValueError):
        days = 1
    # 这段时间在干什么（2026-11-06）：有值就按它写过程，
    # 而不是把一段旅程压缩成「几天后到了」。
    doing = str(body.get("doing") or "").strip()[:200]
    try:
        role, who, token = _who()
        if role == "guest":
            from app.gateways import guest

            _guest_sweep()
            ckey = _guest_line(who)
            if ckey is None:
                return jsonify({"ok": False, "error": "没有可用角色"}), 500
            used = _guest_turns(ckey)
            if used >= guest.GUEST_TURNS:
                resp = jsonify({"ok": False, "limit": True, "remaining": 0,
                                "error": "体验版玩完啦"})
                resp.status_code = 403
                _attach_guest_cookie(resp, token)
                return resp
            with usage.scope("guest_" + str(who or "anon")[:8]):
                turn = persona.skip_day(ckey, "", days=days, doing=doing)
            if turn is None or not turn.reply.strip():
                return jsonify({"ok": False, "error": "没跳成，再试一次"}), 502
            out = {
                "ok": True, "reply": turn.reply, "scene": turn.scene,
                "mood": turn.mood, "intensity": turn.intensity,
                "state": turn.state, "role": "guest",
                "remaining": max(0, guest.GUEST_TURNS - used - 1),
                "limit": guest.GUEST_TURNS,
            }
            total = persona.archive_len(ckey)
            out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
            out["day"] = persona.game_day(ckey)
            out["phase"] = persona.game_phase(ckey)
            out["preg"] = persona.pregnancy_status(ckey)
            out["turns"] = _guest_turns(ckey)
            # 跨天会 `affection.sleep` 收场，把最新状态一起带回去。
            aff_now = _aff_status(ckey)
            if aff_now:
                out["affection"] = aff_now
            resp = jsonify(out)
            _attach_guest_cookie(resp, token)
            return resp

        key = _active_key(_key(who))
        card = persona.active_card(key)
        if card is None:
            return jsonify({"ok": False, "error": "还没选角色"}), 400
        with usage.scope(key):
            turn = persona.skip_day(key, "", days=days, doing=doing)
        if turn is None or not turn.reply.strip():
            return jsonify({"ok": False, "error": "没跳成，再试一次"}), 502
        out = {
            "ok": True, "reply": turn.reply, "scene": turn.scene,
            "mood": turn.mood, "intensity": turn.intensity,
            "state": turn.state, "role": "member",
        }
        total = persona.archive_len(key)
        out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
        if getattr(turn, "aff", None):
            out["affection"] = turn.aff
        out["day"] = persona.game_day(key)
        out["phase"] = persona.game_phase(key)
        out["preg"] = persona.pregnancy_status(key)
        out["turns"] = persona.turn_total(key)
        # 跨天会 `affection.sleep` 收场，把最新状态一起带回去。
        aff_now = _aff_status(key)
        if aff_now:
            out["affection"] = aff_now
        # 道具状态行（2026-11-08）：AI 回复下方显示「生效中 · 还剩 N 轮」，
        # 刚失效那一轮带 `fade`（前端画删除线）。数据从存档读，不重算。
        try:
            from app.features.persona import items as _items
            _rec = (persona._load_state() or {}).get(key) or {}
            out["act"] = _items.active_names(
                _items.normalize_active(_rec.get("active_item")))
            out["fade"] = persona.pop_item_fade(key)
        except Exception:                                # noqa: BLE001
            log.warning("取道具状态失败", exc_info=True)
        return jsonify(out)
    finally:
        llm.set_custom_override(None)


@bp.route("/api/persona/set_phase", methods=["POST"])
def set_phase_api():
    """切今天时段（2026-11-05）：早晨 / 中午 / 下午 / 晚上。

    不只是改状态：会让她先开口——把上一段收尾（亲密/正在做的事结束），
    再自然进入新时段。不推进天数、不掷事件、不结算怀孕。
    """
    body = request.get_json(silent=True) or {}
    llm.set_custom_override(_persona_customs(body),
                            paid_after=bool(body.get("paid_after")),
                            force_model=body.get("force_model"))
    phase = str(body.get("phase") or "").strip()
    try:
        if phase not in persona.PHASES:
            return jsonify({"ok": False,
                            "error": "时段只能是早晨/中午/下午/晚上"}), 400
        role, who, token = _who()
        if role == "guest":
            from app.gateways import guest

            _guest_sweep()
            ckey = _guest_line(who)
            if ckey is None:
                return jsonify({"ok": False, "error": "没有可用角色"}), 500
            used = _guest_turns(ckey)
            if used >= guest.GUEST_TURNS:
                resp = jsonify({"ok": False, "limit": True, "remaining": 0,
                                "error": "体验版玩完啦"})
                resp.status_code = 403
                _attach_guest_cookie(resp, token)
                return resp
            with usage.scope("guest_" + str(who or "anon")[:8]):
                turn = persona.jump_phase(ckey, phase, "")
            if turn is None or not turn.reply.strip():
                return jsonify({"ok": False, "error": "没切成，再试一次"}), 502
            out = {
                "ok": True, "reply": turn.reply, "scene": turn.scene,
                "mood": turn.mood, "intensity": turn.intensity,
                "state": turn.state, "role": "guest",
                "remaining": max(0, guest.GUEST_TURNS - used - 1),
                "limit": guest.GUEST_TURNS,
            }
            total = persona.archive_len(ckey)
            out["n"] = {"user": max(0, total - 2),
                        "assistant": max(0, total - 1)}
            out["day"] = persona.game_day(ckey)
            out["phase"] = persona.game_phase(ckey)
            out["preg"] = persona.pregnancy_status(ckey)
            out["turns"] = _guest_turns(ckey)
            resp = jsonify(out)
            _attach_guest_cookie(resp, token)
            return resp

        key = _active_key(_key(who))
        card = persona.active_card(key)
        if card is None:
            return jsonify({"ok": False, "error": "还没选角色"}), 400
        with usage.scope(key):
            turn = persona.jump_phase(key, phase, "")
        if turn is None or not turn.reply.strip():
            return jsonify({"ok": False, "error": "没切成，再试一次"}), 502
        out = {
            "ok": True, "reply": turn.reply, "scene": turn.scene,
            "mood": turn.mood, "intensity": turn.intensity,
            "state": turn.state, "role": "member",
        }
        total = persona.archive_len(key)
        out["n"] = {"user": max(0, total - 2), "assistant": max(0, total - 1)}
        if getattr(turn, "aff", None):
            out["affection"] = turn.aff
        # 时段跳转已经用 `affection.sleep` 把当前场景收掉；把最新的封存
        # 状态带回去，右栏才不会还挂着「进行中 / 高潮值」。
        aff_now = _aff_status(key)
        if aff_now:
            out["affection"] = aff_now
        out["day"] = persona.game_day(key)
        out["phase"] = persona.game_phase(key)
        out["preg"] = persona.pregnancy_status(key)
        out["turns"] = persona.turn_total(key)
        return jsonify(out)
    finally:
        llm.set_custom_override(None)


@bp.route("/api/persona/rollback", methods=["POST"])
def rollback_api():
    """回退上一轮（2026-11-04）：删掉她最后一条回复和你对应的那句话，
    好感/游戏日/心情退回这轮之前。只支持一级，没有参数。

    游客也放行（体验版发错消息同样要救），但**额度不退**——轮数已经
    烧掉了，回退不白嫖。前端拿到 ok 后整页重拉 session 刷新气泡和状态条。
    """
    role, who, token = _who()
    if role == "guest":
        from app.gateways import guest

        _guest_sweep()
        ckey = _guest_line(who)
        if ckey is None:
            return jsonify({"ok": False, "error": "没有可用角色"}), 500
        res = persona.rollback_last_turn(ckey)
        resp = jsonify(res)
        resp.status_code = 200 if res.get("ok") else 400
        _attach_guest_cookie(resp, token)
        return resp

    key = _active_key(_key(who))
    card = persona.active_card(key)
    if card is None:
        return jsonify({"ok": False, "error": "还没选角色"}), 400
    total = persona.archive_len(key)        # 回退前的行数：图映射按它算尾号
    res = persona.rollback_last_turn(key)
    if not res.get("ok"):
        return jsonify(res), 400
    _pic_map_drop_tail(key, int(res.get("dropped") or 0), total)
    # 前端成功后整页重拉 session（气泡、状态条、天数一次刷齐），
    # 这里的字段只是顺手带上：aff 是还原后的好感面板，day 是还原后的天数。
    return jsonify(res)


@bp.route("/api/persona/custom_test", methods=["POST"])
def custom_test():
    """「测试链接」（2026-11-05）：拿用户填的模型配置发一条 ping。

    body: {base_url, model, api_key}——就是弹窗里那三个框的现值，**不读
    localStorage 也不落盘**，测的是草稿。成功回 {ok, elapsed, info}（模型
    的回话），失败回 {ok:false, error}（错误原文，含 HTTP 状态和 detail）。
    """
    body = request.get_json(silent=True) or {}
    base_url = str(body.get("base_url") or "").strip()
    model = str(body.get("model") or "").strip()
    api_key = str(body.get("api_key") or "").strip()
    if not (base_url.startswith(("http://", "https://"))
            and model and api_key):
        return jsonify({"ok": False,
                        "error": "接口地址（http/https）、模型名、API Key 都要填"}), 400
    ok, elapsed, info = llm.test_custom(base_url, model, api_key)
    if not ok:
        return jsonify({"ok": False, "elapsed": elapsed, "error": info})
    return jsonify({"ok": True, "elapsed": elapsed, "info": info})


@bp.route("/api/persona/affection", methods=["POST"])
def affection_mode():
    """攻略模式开关。body: {mode: "raid" | "free"}

    同一条线在 QQ 端发「攻略模式 / 自由模式」是同一套状态（affection 模块），
    两边切来切去互不冲突。没在演谁时返回 400。
    """
    from app.features.persona import affection
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in ("raid", "free"):
        return jsonify({"ok": False, "error": "mode 要是 raid 或 free"}), 400

    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "error": "体验版没有攻略模式。"})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp

    key = _active_key(_key(who))
    reply = affection.set_mode(key, raid=(mode == "raid"))
    if reply is None:
        return jsonify({"ok": False, "error": "先选一个角色再开攻略模式"}), 400
    return jsonify({"ok": True, "reply": reply,
                    "affection": affection.status(key)})


@bp.route("/api/persona/affection/panel")
def affection_panel_api():
    """状态面板（2026-11-04 深夜）：网页右栏的整张竖排表。

    一次给全：身体进度七级、感情七档、冲动五档、高潮五档，
    每行带 `gate`（门槛）和 `state`（reached / current / locked）。
    前端不重算任何东西——档位表都在 config 里，前端算一遍就会两边不一致。

    游客攻略化（2026-11-05）：游客也有面板——体验版要展示的就是攻略玩法
    本身，藏着等于白改。
    """
    role, who, token = _who()
    if role == "guest":
        ckey = _guest_line(who)
        if ckey is None:
            resp = jsonify({"ok": False, "error": "没有可用角色"})
            resp.status_code = 500
            _attach_guest_cookie(resp, token)
            return resp
        p = _aff_panel(ckey)
        resp = jsonify({"ok": True, "panel": p})
        _attach_guest_cookie(resp, token)
        return resp
    key = _active_key(_key(who))
    p = _aff_panel(key)
    return jsonify({"ok": True, "panel": p})


@bp.route("/api/persona/items")
def items_api():
    """道具面板（2026-11-08）：目录 + 她已经给过的信物。

    目录来自 `config/items.json`，前端只负责显示（改配置就改面板，
    不用动前端）。信物从当前这条线的存档里取——只有她会记得你带着什么。
    """
    from app.features.persona import items
    keepsakes = []
    try:
        key = _active_key(_key(_who()[1]))
        rec = (persona._load_state() or {}).get(key) or {}
        keepsakes = [r for r in items.normalize(rec.get("items"))
                     if str(r.get("kind") or "") == "keepsake"]
    except Exception:                                     # noqa: BLE001
        log.warning("取信物失败，只给目录", exc_info=True)
    active = None
    try:
        rec2 = (persona._load_state() or {}).get(key) or {}
        active = items.active_names(items.normalize_active(rec2.get("active_item")))
    except Exception:                                     # noqa: BLE001
        log.warning("取生效道具失败", exc_info=True)
    return jsonify({"ok": True,
                    "catalog": items.panel(keepsakes)["catalog"],
                    "keepsakes": keepsakes,
                    "active": active})


@bp.route("/api/persona/affection/wipe", methods=["POST"])
@bp.route("/api/persona/affection/restart", methods=["POST"])
def affection_wipe():
    """「清空存档」：真删 —— 聊天记录 + 好感 + 成就 + 结局，角色卡保留。

    2026-11-04 用户定：这是不可逆操作，前端弹输入框要玩家手打
    「我同意清空存档」。后端照样校验一遍 —— 前端那道是防手滑，这道是
    防有人直接打接口绕过前端。

    老的 `/restart` 路径保留：玩家可能开着旧页面没刷新，点下去不该报 404。
    两条路径行为一致，都是真删。
    """
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "error": "体验版没有攻略模式。"})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp
    key = _active_key(_key(who))
    body = request.get_json(silent=True) or {}
    if str(body.get("confirm") or "").strip() != persona.WIPE_CONFIRM:
        return jsonify({"ok": False, "error": "确认句不对，存档没有删。"}), 400
    reply = persona.wipe(key)
    if reply is None:
        return jsonify({"ok": False, "error": "现在没有在演谁，没什么可删的。"}), 400
    _pic_map_clear(key)          # 归档和窗口都删了，映射不删就会挂到新对话上
    return jsonify({"ok": True, "reply": reply})


@bp.route("/api/persona/affection/mercy", methods=["POST"])
def affection_mercy():
    """「再给我一次机会」（2026-11-04）：结局解除、好感往线内挪一格，每人 3 次。

    效果和「切自由模式再切回攻略」一样，只是它留在攻略模式里、并且扣次数。

    游客攻略化（2026-11-05）：游客也能用——进局子是攻略玩法的一部分，
    把出口对游客关上等于让人卡死在结局页面。它只是一次数值搬移，没有
    LLM 成本。
    """
    from app.features.persona import affection
    role, who, token = _who()
    if role == "guest":
        ckey = _guest_line(who)
        if ckey is None:
            resp = jsonify({"ok": False, "error": "没有可用角色"})
            resp.status_code = 500
            _attach_guest_cookie(resp, token)
            return resp
        reply = affection.mercy(ckey)
        if reply is None:
            resp = jsonify({"ok": False, "error": "先选一个角色再开攻略模式"})
            resp.status_code = 400
            _attach_guest_cookie(resp, token)
            return resp
        resp = jsonify({"ok": True, "reply": reply,
                        "affection": affection.status(ckey)})
        _attach_guest_cookie(resp, token)
        return resp
    key = _active_key(_key(who))
    reply = affection.mercy(key)
    if reply is None:
        return jsonify({"ok": False, "error": "先选一个角色再开攻略模式"}), 400
    return jsonify({"ok": True, "reply": reply,
                    "affection": affection.status(key)})


def _img_rel(f):
    """磁盘相对名 → URL 里能用的相对路径（统一正斜杠）。

    2026-11-04 用户报「网页端出图没有显示成果」：图其实出好了，17:30 那次
    `image_jobs` 交回的是 `web\\生图页\\anima-line/Anima_00049_.png`（Windows
    反斜杠和正斜杠混着），拼成 `/api/image/web\\生图页\\...` 塞给 `<img src>`，
    浏览器/5175 网关那一段不认，一个取图请求都没发出来。
    落盘和读盘两头都过一遍，老映射里的反斜杠也能被纠正。
    """
    return "/".join(x for x in str(f or "").replace("\\", "/").split("/") if x)


@bp.route("/api/persona/shot_pref", methods=["POST"])
def shot_pref_api():
    """记住/清除账号级默认出图渠道（2026-11-19）。

    选渠道时就落盘，而不是等出图成功——用户选完又取消画幅，下次仍应沿用
    这次的选择。空 skill = 恢复默认 silver。
    """
    role, who, _token = _who()
    if role == "guest":
        return jsonify({"ok": False, "error": "体验版不能设置出图渠道"}), 403
    body = request.get_json(silent=True) or {}
    skill = str(body.get("skill") or "").strip()
    if skill:
        from app.features.image import routes as gen_api
        if skill not in {str(c.get("id") or "") for c in gen_api.channels()
                         if not c.get("cloud")}:
            return jsonify({"ok": False,
                            "error": "没有「%s」这个生图渠道" % skill}), 400
    persona.set_shot_pref(who, skill)
    return jsonify({"ok": True, "skill": skill})


@bp.route("/api/persona/shot", methods=["POST"])
def shot():
    """「出图」→ `persona.SHOT_SKILL`（silver）单张 CG，竖屏/横屏可选。

    仍走 `image_jobs` 那条全局队列（`persona.draw_shot` → `image_jobs.enqueue`），
    不绕过队列的串行/水位控制。**后台线程**出图，这个接口立刻返回；完成情况
    写进 pic_map 的 `n<归档行号>` 条目：
    - 排队中：`{"pending": true}`
    - 成功：`{"file": 文件名}`
    - 失败：`{"error": 原因}`
    前端轮询 `/api/persona/shot_status?n=<行号>` 拿结果。

    body: {msgIndex?, orient?, skill?}
      - `msgIndex` 指定画哪一条回复：**归档行号**（每条回复下面的按钮传它）
      - 不传 = 画最后一轮
      - `orient`：`wide` 横屏（网页背景用）/ `tall` 竖屏（手机、默认）。
        缺省竖屏——手机端不传也是对的，网页端由前端弹窗显式给。
      - `skill`：指定本次出图渠道；不传就用账号上次记的，再没有就是 silver。
    """
    body = request.get_json(silent=True) or {}
    idx = body.get("msgIndex")
    if idx is not None:
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "msgIndex 不是数字"}), 400
    # 方向（2026-11-09）：只认显式 wide，别的（含拼错、None）都当竖屏。
    # 不猜「窗口宽就是横屏」——手机横过来时窗口也是宽的，那不是她要的背景。
    landscape = str(body.get("orient") or "").strip().lower() in (
        "wide", "landscape", "land", "横", "横屏", "横版")

    role, who, _token = _who()
    if role == "guest":
        # 用户 2026-11-03 定：游客不能出图。出图占 GPU，是最贵的那一环。
        return jsonify({
            "ok": False,
            "error": "体验版不能出图。登录后可以让她画出来。",
            "limit": True,
        }), 403

    key = _active_key(_key(who))
    card = persona.active_card(key)
    if card is None:
        return jsonify({"ok": False, "error": "还没选角色"}), 400

    # 出图渠道（2026-11-19）：不传 = 用账号上次选过的；都没有 = silver。
    # 画面词已经是英文定稿，这里只换「用哪套工作流出图」，不经过跑图台的
    # 中文需求翻译，避免把画面行再翻一遍。
    skill = str(body.get("skill") or "").strip()
    if skill:
        from app.features.image import routes as gen_api
        valid = {str(c.get("id") or "") for c in gen_api.channels()
                 if not c.get("cloud")}
        if skill not in valid:
            return jsonify({"ok": False,
                            "error": "没有「%s」这个生图渠道" % skill}), 400
        persona.set_shot_pref(who, skill)
    else:
        skill = persona.shot_pref(who)
        if skill:
            from app.features.image import routes as gen_api
            if skill not in {str(c.get("id") or "") for c in gen_api.channels()
                             if not c.get("cloud")}:
                skill = ""                    # 渠道下架了，退回默认

    if idx is None:
        idx = max(0, persona.archive_len(key) - 1)

    # 先取画面：正常轮次直接返回；模型只写了 `画面：` 空标签的旧轮，在这里
    # 用那一轮正文补一行（2026-11-19 真机），补不出来才拒绝，别让后台线程白排。
    scene = persona.ensure_shot_scene(key, idx)
    if not scene:
        return jsonify({"ok": False,
                        "error": "这一轮没有可画的画面"}), 400

    slot = "n%d" % idx
    _pic_map_set(key, slot, {"pending": True})

    def _work():
        try:
            name, note = persona.draw_shot(card, key, msg_index=idx,
                                           landscape=landscape,
                                           skill=skill or None,
                                           scene=scene)
        except Exception:                          # noqa: BLE001
            log.exception("网页出图异常 %s", key)
            name, note = "", "出图这步出了岔子，再试一次"
        _pic_map_set(key, slot,
                     {"file": _img_rel(name)} if name
                     else {"error": note or "出图失败"})

    threading.Thread(target=_work, daemon=True, name="persona-shot").start()
    return jsonify({"ok": True, "msgIndex": idx, "orient":
                    "wide" if landscape else "tall",
                    "skill": skill or persona.SHOT_SKILL,
                    "reply": "在画了，%s，几十秒。"
                             % ("横屏单图" if landscape else "竖屏单图")})


@bp.route("/api/persona/shot_status")
def shot_status():
    """轮询单张 CG 出完没有。query: n（归档行号）。

    status: none（没这张的记录）/ running / done（带 url）/ failed。
    """
    role, who, _token = _who()
    if role == "guest":
        return jsonify({"ok": True, "status": "none"})
    try:
        n = int(request.args.get("n", -1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "要数字 n"}), 400
    key = _active_key(_key(who))
    ent = (_pic_map_load().get(key) or {}).get("n%d" % max(0, n))
    if not ent:
        return jsonify({"ok": True, "status": "none"})
    if ent.get("pending"):
        return jsonify({"ok": True, "status": "running"})
    f = _img_rel(ent.get("file"))
    if f:
        return jsonify({"ok": True, "status": "done",
                        "url": "/api/image/" + f})
    return jsonify({"ok": True, "status": "failed",
                    "error": str(ent.get("error") or "出图失败")})



@bp.route("/api/persona/comics")
def comic_map():
    """当前会话线的「第几条回复 → 漫画第几页」映射。

    前端登录后拉一次，按映射逐条调 `/api/persona/comic` 恢复图。
    这是**服务器上的权威关联**——换设备、手机重登、清 localStorage 都在。
    """
    role, who, _token = _who()
    if role == "guest":
        # 游客不能出图，自然没有映射
        return jsonify({"ok": True, "pics": {}})
    key = _active_key(_key(who))
    # 只回 `n<行号>` 这一套（2026-11-04）。老的 `ai<窗口序号>` 已经对不上任何
    # 消息了，回给前端只会挂到错误的气泡上——用户定：老图直接作废。
    # 两种条目都回：老 moss 漫画 `{sid,page}`（前端走 /api/persona/comic 查）、
    # 新单张 CG `{file}`（前端直接用）。pending / error 不回——恢复时没意义。
    raw = (_pic_map_load().get(key) or {})
    pics = {k: v for k, v in raw.items()
            if k.startswith("n") and isinstance(v, dict)
            and (v.get("file") or (v.get("sid") and v.get("page")))}
    # 老映射里的 `file` 可能是 Windows 反斜杠（见 `_img_rel`），恢复时也纠正，
    # 否则刷新页面后图又「凭空消失」。
    for v in pics.values():
        if v.get("file"):
            v["file"] = _img_rel(v["file"])
    return jsonify({"ok": True, "pics": pics})


@bp.route("/api/persona/comic")
def comic_status():
    """查某一页出完没有。前端轮询这个，出完把图挂到对应回复**气泡的下方**。

    query: sid, page
    返回 status: pending / done / failed，done 时带 url。

    图片地址不在系列档案里，在**任务目录的 `state.json`**：
    系列页记 `task`（绝对路径），那下面每页有 `{status, file, error}`。
    见 `moss_api._load_state` 的写法。
    """
    import json
    import os
    from app.features.comic import moss_api
    from app.features.comic import moss_series
    sid = str(request.args.get("sid") or "").strip()
    page = str(request.args.get("page") or "").strip()
    if not sid or not page.isdigit():
        return jsonify({"ok": False, "error": "要 sid 和数字 page"}), 400

    series = moss_series.load(sid)
    if not series:
        return jsonify({"ok": False, "error": "这条线不在了"}), 404
    # owner 要和 `shot` 里建档时一致（`web_<qq>`）。传空串在私聊线上能查到，
    # 但网页系列的页 owner 是 `web_xxx`，用 "" 查会漏。
    owner = "web_" + (_qq() or "local")
    pg = (moss_series.by_n(series, int(page), owner=owner)
          or moss_series.by_n(series, int(page), owner=""))
    if not pg:
        return jsonify({"ok": False, "error": "没有这一页"}), 404

    task = str(pg.get("task") or "")
    if not task:
        return jsonify({"ok": True, "status": "pending", "sid": sid,
                        "page": int(page)})
    try:
        with open(os.path.join(task, "state.json"), encoding="utf-8") as fh:
            st = json.load(fh) or {}
    except Exception:                              # noqa: BLE001
        # 还没落盘 = 正在画
        return jsonify({"ok": True, "status": "pending", "sid": sid,
                        "page": int(page)})

    # ⚠️ 2026-11-03：这里**不能用系列页号**去查 `state.json`。
    #
    # 每个系列页有自己的任务目录（`moss_comic/20261103_1459_xxx/`），
    # 而每次渲染只出一页，所以那个目录的 `state.json` 里页号**永远是 "1"**。
    # 拿系列第 2 页的 2 去查，永远查不到 → 前端一直认为 pending
    # （用户报「网页端出图有问题」就是这个）。
    #
    # 正确做法：任务目录里只有一页，直接取它的唯一记录。
    pages_map = st.get("pages") or {}
    rec = pages_map.get("1") or {}
    if not rec and pages_map:
        # 兜底：万一哪天一目录多页，取最后一条
        rec = pages_map[sorted(pages_map.keys())[-1]]
    status = rec.get("status") or "pending"

    # 僵尸 running（2026-11-03）：进程被重启后，`state.json` 会永远停在
    # `running`——出图线程死了，没人回写结果。前端会一直轮询到超时。
    #
    # 判据：状态是 running，但 `updated` 已经超过 12 分钟。单张图实测
    # 100~180 秒，12 分钟还没动静一定是死了。
    if status == "running":
        try:
            upd = str(st.get("updated") or "")
            if upd:
                import time as _t
                ts = _t.mktime(_t.strptime(upd, "%Y-%m-%d %H:%M:%S"))
                if _t.time() - ts > 12 * 60:
                    log.warning("[web] 出图卡死超 12 分钟，判失败：%s", task)
                    status = "failed"
                    rec = dict(rec)
                    rec["error"] = "出图中途断了（进程重启），重出一次"
        except Exception:                          # noqa: BLE001
            pass

    out = {"ok": True, "status": status, "sid": sid, "page": int(page)}
    if status == "done":
        rel = str(rec.get("file") or "")
        out["file"] = rel
        # 走已有的出图接口取文件（它只认 state.json 里记过的相对路径）。
        # `n` 也要传 "1"——那是任务目录内的页号，不是系列页号。
        out["url"] = ("/api/moss/img?task=%s&n=1"
                      % (request.args.get("task") or _rel_task(task)))
    elif status == "failed":
        out["error"] = rec.get("error") or "出图失败"
    return jsonify(out)


def _rel_task(task):
    """任务绝对路径 → `/api/moss/img` 认的那个相对值。

    `moss_api._task_dir()` 只认 `state/moss_comic` 下的目录名，所以这里取
    末段目录名。取不出来就回空串（前端会显示「查不到」而不是炸掉）。
    """
    import os
    return os.path.basename(str(task or "").rstrip("\\/"))


# ─── 聊天背景（2026-11-05）─────────────────────────────────
#
# 三种来源的优先级在 `chat_bg.resolve()` 里：账号 > 这张卡 > 全局默认 >
# 内置图。游客不参与账号层——体验版没有稳定身份，存了也会随浏览器丢；
# 所以游客只看卡/全局默认，上传接口直接 403。

def _bg_card_id(role, who):
    """当前这条会话演的是哪张卡；没有就返回空。"""
    if role == "guest":
        ckey = _guest_line(who)
        ent = persona._entry(ckey) if ckey else {}
    else:
        key = _active_key(_key(who))
        ent = persona._entry(key) or {}
    if not isinstance(ent, dict):
        return GUEST_CARD_ID if role == "guest" else ""
    cid = str(ent.get("card") or "").strip()
    return cid or (GUEST_CARD_ID if role == "guest" else "")


@bp.route("/api/persona/background")
def get_background():
    """当前账号应该用哪张背景：账号自己的 > 卡的默认 > 全局默认。"""
    role, who, token = _who()
    guest = role == "guest"
    bg = chat_bg.resolve("" if guest else who, _bg_card_id(role, who),
                         allow_user=not guest)
    resp = jsonify({
        "ok": True,
        "role": role,
        "editable": not guest,
        **bg,
    })
    if guest:
        _attach_guest_cookie(resp, token)
    return resp


@bp.route("/api/persona/background", methods=["POST"])
def upload_background():
    """账号换一张自己的背景。游客 403。"""
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "limit": True,
                        "error": "体验版不能换背景，登录后可以。"})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp
    try:
        bg = chat_bg.save(request.files.get("file"), "user", who)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    # 上传 = 明确要背景，顺手清掉之前点过的「移除」标记（2026-11-12）。
    # 不清的话 resolve 会先看到 off 层，刚传的图永远不显示，用户会以为上传失败。
    chat_bg.set_off(who, False)
    return jsonify({"ok": True, "source": "user", **bg})


@bp.route("/api/persona/background/reset", methods=["POST"])
def reset_background():
    """删掉账号自己的背景，回落到这张卡/全局默认。"""
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "limit": True,
                        "error": "体验版不能换背景，登录后可以。"})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp
    chat_bg.delete("user", who)
    # 恢复到默认（= 要背景，只是不想要自己那张），所以也得清掉「移除」标记。
    chat_bg.set_off(who, False)
    bg = chat_bg.resolve(who, _bg_card_id(role, who), allow_user=True)
    return jsonify({"ok": True, **bg})


@bp.route("/api/persona/background/off", methods=["POST"])
def set_background_off():
    """「移除背景 / 恢复背景」的服务端标记（2026-11-12）。游客 403。

    前端点一次就写一次。原来这一步只写 localStorage，而 localStorage 按
    origin 隔离（5174 与 5175 是两个 origin），换设备 / 换浏览器就没了，
    于是回落到服务端那张账号图，表现成「移除了又自己冒出来」。

    body: `{"on": true}` 关闭，`{"on": false}` 恢复。返回当前解析结果，
    前端拿 `source` 判断该显示图还是显示「已移除」。
    """
    role, who, token = _who()
    if role == "guest":
        resp = jsonify({"ok": False, "limit": True,
                        "error": "体验版不能改背景，登录后可以。"})
        resp.status_code = 403
        _attach_guest_cookie(resp, token)
        return resp
    data = request.get_json(silent=True) or {}
    on = bool(data.get("on", True))
    chat_bg.set_off(who, on)
    bg = chat_bg.resolve(who, _bg_card_id(role, who), allow_user=True)
    return jsonify({"ok": True, "off": chat_bg.is_off(who), **bg})


@bp.route("/api/persona/background/file")
def background_file():
    """背景图本身。账号层只认当前身份，不能拿别人的 hash 来读。"""
    kind = str(request.args.get("kind") or "default").strip().lower()
    ident = str(request.args.get("id") or "").strip()
    thumb = str(request.args.get("thumb") or "") in ("1", "true", "yes")
    if kind == "user":
        role, who, token = _who()
        if role == "guest":
            resp = jsonify({"ok": False, "error": "没有背景"})
            resp.status_code = 403
            _attach_guest_cookie(resp, token)
            return resp
        ident = who
    p = chat_bg.path_for(kind, ident, thumb=thumb)
    if not p or not os.path.isfile(p):
        return jsonify({"ok": False, "error": "没有背景"}), 404
    return send_file(p, conditional=True, max_age=3600)

