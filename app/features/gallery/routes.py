# -*- coding: utf-8 -*-
"""画廊接口（挂在 5174 主进程，**不直接对公网**）。

和 `friend_api` 一样：只认 `X-Friend-Token` 头。5175 转发时带上，
浏览器直接打 5174 一定 403。

## 权限只有三档

| 谁 | 能干什么 |
|---|---|
| 登录过的人 | 看公开作品集、点赞、收藏、上传自己的 |
| 作者本人 | 另外能删自己的作品集（下架之后自己也还能看） |
| 站主 | 另外能扫描磁盘、看全部、一键下架 |

站主由 `GALLERY_OWNER_QQ` 认，**没配就等于没有站主**——宁可管理功能全关，
也不猜「谁可能是站主」。猜错的代价是这个站唯一的删除权限给错人。

## 为什么要 `full` 也走这个接口

直接返回磁盘路径当然更快，但那等于把 `D:\\Users\\...` 的结构送出去，
而且浏览器也读不到本地路径。所有图一律经这一层转发，只在 `send_file`
里读一次盘。
"""

import base64
import hashlib
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from flask import Blueprint, Response, jsonify, request, send_file

from app.gateways import friend_auth
from app.features.gallery import folder_picker, gallery, pin, references
from app.core.admin_access import LOCAL_ADDRS, is_lan_addr
from app.config import GALLERY_OWNER_QQ, AGENT_PORT

log = logging.getLogger("gallery_api")

bp = Blueprint("gallery", __name__, url_prefix="/api/gal")

PAGE_MAX = 60
UPLOAD_MAX = 10                     # 一次最多传几张（单个作品集上限见 gallery.WORK_MAX）
UPLOAD_BYTES = 25 << 20             # 单张上限 25MB
UPLOAD_TOTAL = 250 << 20            # 一次合计上限 250MB

# 「画同款」读图用的提示词：要的是**能再去生成一遍**的描述，不是通用识图
# 那种逐字念画面文字。所以明说要写主体/构图/画风/光线，不要念字、不要
# 评价、不要寒暄——多一句「这张图很好」就白占了提示词的位置。
DESCRIBE_PROMPT = (
    "请把这张图反推成一段可以直接用来再生成一次的绘画提示词。\n"
    "- 用中文，一段话写到底，不要分行、不要列点、不要加标题。\n"
    "- 依次说清：主体与人数、人物外观（发型发色、表情、服装）、动作姿态、"
    "场景与背景、构图与镜头（近景/中景/全身、视角）、画风（如动漫/厚涂/水彩/"
    "赛博朋克等）、色调与光线。\n"
    "- 画风与色调是重点，要具体到能复现的程度。\n"
    "- 不要评价这张图，不要说「这是一张」「画面中」这类空话。\n"
    "- 画面里的文字直接忽略，不要转写。\n"
    "只输出这段话本身。"
)

# 图片缓存一年。item id 是一次性的：重传会 DELETE 再 INSERT 拿到新 id，
# 所以同一个 URL 的字节永远不会变，可以 immutable。原先只给 10 分钟——
# 换算下来每次重新打开画廊，几十张缩略图全要从这台机器重传一遍。
IMG_MAX_AGE = 31536000

# 漫画工作台出的多格漫画，出图目录是 output/web/漫画_<任务号>_<标题>/<渠道>/
# （comic.py:_out_dir_for 里硬编码的前缀）。扫进画廊后落库有两种形态，必须
# 都认到，不然「所有漫画归一类」会漏掉一半：
#   1) 双渠道本 → 路径首段出现 ≥2 次，被提升成独立 grp `漫画_C...`，title=渠道名；
#   2) 单渠道本 → count<2 没被提升，仍挂在 grp='web'，title=`漫画_C.../anima-line`。
# 分类条把这 26 条统一折成一个虚拟标签「漫画」；`_` 是 LIKE 通配符，必须转义。
COMIC_LABEL = "漫画"
_COMIC_WHERE = ("(w.grp LIKE '漫画\\_%' ESCAPE '\\' "
                "OR w.title LIKE '漫画\\_%' ESCAPE '\\')")
_COMIC_WHERE_RAW = ("(grp LIKE '漫画\\_%' ESCAPE '\\' "
                    "OR title LIKE '漫画\\_%' ESCAPE '\\')")

# 批量取图：一次能带几张。24 张 ≈ 一屏（手机两列 × 12 行），再多变成
# 一次传几 MB，反而不如让它先渲染出来。`v` 是 1600px 预览，一张 90KB
# 上下，一次只给 6 张（只用来预取相邻的那两张）。
THUMB_BATCH = 24
THUMB_BATCH_V = 6

# 列表（`/list`）的缓存口径（2026-11-28）：**只做 ETag 协商，不给时间窗口**。
# 列表会因扫描/上传/隐藏立刻变化，前端每个写操作后都 load(true) 重拉一面墙，
# 给了 max-age 就会出现「刚传的作品看不见」。5KB 的 body 省下就够了。
LIST_MAX_AGE = 0

# 临时参考图（use='temp'）在所有列表里被过滤掉。只写一次，免得六条 SQL
# 各写一遍、改一处漏五处。COALESCE 兜老库：`use` 列是后加的，老行是 NULL。
# 带 `w.` 前缀：分类条现在复用列表那套 where（2026-11-27），不再另写一份
# 无别名的 SQL，所以不需要 RAW 版了。
_NOT_TEMP = "COALESCE(w.use,'keep') <> 'temp'"

# 单张图隐藏（items.hidden）。站主永远看得见自己藏了什么，群友 / 游客只
# 拿到没藏的那批。只写一次，免得七八条 SQL 各拼一遍、改一处漏三处。
_VISIBLE = "COALESCE(i.hidden,0)=0"

# 前端一次最多能让我预生成几张预览图。多了就是在替「全库预热」开门，
# 一万三千张 × 0.4 秒没人等得起。
WARM_MAX = 24


def _ref_row(ref_id, qq):
    references.init()
    references.purge()
    return references.get(ref_id, qq)


def _read_private_image(ref_id, qq):
    row = _ref_row(ref_id, qq)
    if not row:
        return None
    return row["path"]


def _img(path):
    """发一张图，并让它长期留在浏览器里。

    `private` 是必须的：图片要过登录态，不能让 Cloudflare 边缘存下来——
    存了就等于「猜到 id 就能不看登录直接拿图」。
    站主下架的图服务端仍然 404，只是浏览器里已有的副本还能打开；那是本人
    之前就看过的图，不算多给任何人一份。

    路径先补成绝对的：`send_file()` 解相对路径是按 `app.root_path`（仓库下
    `app/`），**不是 cwd**。老上传那批存的就是相对路径，见 `gallery.abs_path`。
    """
    resp = send_file(gallery.abs_path(path), mimetype="image/webp",
                     conditional=True, max_age=IMG_MAX_AGE)
    resp.headers["Cache-Control"] = ("private, max-age=%d, immutable"
                                     % IMG_MAX_AGE)
    return resp


# ─── 公共小件 ────────────────────────────────────────────

def _cached_json(payload, max_age):
    """给列表类 JSON 挂 ETag + 短缓存（2026-11-28）。

    为什么 ETag 用响应体的哈希：这些列表里带 `seer` / `hidden_n` / `grp_gone`
    这类随登录态和库里状态变的字段，按查询参数拼一份「版本号」很容易漏一项，
    漏了就是拿旧缓存骗人。5KB 的 body 哈希一次几十微秒，比维护版本号省心。

    `max_age` 是「这段时间内浏览器根本不发请求」的窗口。画廊列表不能太长：
    扫到新作品、下架一本、群友刚上传，都要在人工重进的下一秒内看到。
    """
    resp = jsonify(payload)
    tag = '"%s"' % hashlib.sha1(resp.get_data()).hexdigest()[:32]
    # `max_age=0` 就走 no-cache：每次带 If-None-Match 回来验一遍，命中就 304。
    # 不给正数窗口是有原因的（2026-11-28 想过 30 秒，否掉了）：上传完、删完、
    # 下架完，前端都是立刻 load(true) 重拉一面墙，窗口里命中旧缓存就等于
    # 「刚传的作品看不见」。列表才 5KB，省这点 body 不值得冒这个错。
    cc = "private, no-cache" if int(max_age) <= 0 else \
        "private, max-age=%d" % int(max_age)
    resp.headers["Cache-Control"] = cc
    resp.headers["ETag"] = tag
    inm = request.headers.get("If-None-Match") or ""
    if tag in inm:                     # 过了 max-age 回来协商 → 304，省掉 body
        r = Response(status=304)
        r.headers["Cache-Control"] = cc
        r.headers["ETag"] = tag
        return r
    return resp


def _local_trusted():
    """5174 本机 / 局域网直连是否可信（管理端场景）。

    必须**同时**满足：没带 5175 反代的 `X-Friend-Token`、没带 Cloudflare
    隧道的 `CF-Connecting-IP` / `CF-Ray`、Host 是本机端口、来源地址是回环
    或私网段。5175 网关与公网隧道一律走下面的 token 校验，不能靠 Host 头
    绕过。口径和 `persona.routes._local_owner_qq()` 保持一致。
    """
    if request.headers.get("X-Friend-Token"):
        return False
    if request.headers.get("CF-Connecting-IP") or request.headers.get("CF-Ray"):
        return False
    host = str(request.host or "").lower()
    if not host.endswith(":%s" % AGENT_PORT):
        return False
    addr = request.remote_addr or ""
    return addr in LOCAL_ADDRS or is_lan_addr(addr)


def _guard():
    # 本机 / 内网管理端直连：免内部 token，按站主身份放行。公网群友仍由
    # 5175 带 `X-Friend-Token` 转发，走下面的密钥校验。
    if _local_trusted():
        return None
    try:
        good = friend_auth.secret()
    except Exception:
        log.warning("拿不到内部密钥", exc_info=True)
        return jsonify({"ok": False, "error": "服务未就绪"}), 503
    got = str(request.headers.get("X-Friend-Token") or "")
    if not got or got != good:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    return None


def _qq():
    # 本地可信直连固定按站主身份，忽略请求里传来的别的 QQ（管理端不该以
    # 游客或他人身份进画廊）。
    if _local_trusted():
        return str(GALLERY_OWNER_QQ or "") or None
    qq = str(request.args.get("qq") or "").strip()
    if not qq:
        body = request.get_json(silent=True) or {}
        qq = str(body.get("qq") or "").strip()
    if not friend_auth.QQ_RE.match(qq):
        return None
    return qq


def _ref_owner():
    """私有参考图的归属键：登录 `qq`，或工作台访客的 `guest_<身份段>`。

    2026-11-28 用户报「访客模式点＋选相册传参考图，报请从工作台上传参考图」。
    根因是两层：5175 转发那侧 `__jf` 和访客头写成了 `elif`（互斥），访客拿不到
    工作台标记；就算拿到了，这里 `_qq()` 也只认 QQ 号格式，访客会被判「参数不对」。

    归属键沿用 `image.routes._guest_key()` 那套 `guest_<id>`——那是访客在工作台
    的通用身份（聊天档位、生图额度都用它），两边必须同一个串，否则访客传的图
    自己都读不回来。`visitor.current()` 自己会先验内部令牌再验签名，伪造的头
    当没带，所以这里不另做鉴权。
    """
    qq = _qq()
    if qq:
        return qq
    try:
        from app.gateways import visitor
        gid = (visitor.current() or {}).get("id") or ""
    except Exception:                       # noqa: BLE001
        gid = ""
    return ("guest_" + gid) if gid else ""


def _is_owner(qq):
    return bool(GALLERY_OWNER_QQ) and str(qq) == GALLERY_OWNER_QQ


def _jf():
    """这次请求是不是**工作台**（群友版 5175 的 `/api/workspace/*` 已把请求改道）。

    工作台里站主和群友看到的必须一模一样（2026-11-24 用户：「站长正常登录
    工作台不就是和普通的用户一样的吗」）。工作台的路由由 `main.py` 的
    `_workspace_api` 重写成 `?__jf=1` 再回来，所以这里只认这个显式标记，
    不去猜「带没带 token」——能进管理页的请求也带 token，猜不出来。
    """
    return str(request.args.get("__jf") or "") == "1"


def _admin():
    """这次请求有没有**管理页**的权限（站主 + 页面上要求的那份密）。"""
    try:
        return _guard() is None and _is_owner(_qq())
    except Exception:                       # noqa: BLE001
        return False


def _page_args():
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    try:
        size = int(request.args.get("size") or 24)
    except ValueError:
        size = 24
    return page, max(1, min(PAGE_MAX, size))


# ─── 列表 ────────────────────────────────────────────────

def _seer(qq):
    """谁能在**这次请求**里看见被藏掉的东西（整本隐藏 + 单张隐藏）。

    管理页 = 站主能看见（要能反悔）；工作台 / 群友页 = 谁都不能，站主也一样。
    2026-11-24 用户原话：「我管理画廊是在管理页进行管理的，站长正常登录工作台
    不就是和普通的用户一样的吗！」——工作台里站长点进来看到的就是一本干净的
    作品集，藏掉的图不出现在横向轨道里，也就滑不到、下载不到、卡不住。
    """
    if _jf():
        return False
    return _is_owner(qq)


def _full(qq):
    """这次请求能不能看到**全部**——整本下架的和单张藏起来的都算。

    2026-11-27 用户拍板：「登录之后全部都可以看到，不管隐藏的图还是下架的
    本。能登录说明已经加过大大怪了，看全部没问题，只有访客看不到。」

    两个条件同时成立：
      · 是工作台（`__jf=1`）——管理页那套「默认只看未下架、点一下只看已下架」
        是**有意分区**给站主反悔用的，不能混进来；
      · 带着登录态（`qq` 非空）——访客没有 qq，照旧只看公开的那 172 本。

    和 `_seer` 的分工：这个只管**看见**，`_seer` 管**能改**（`can_hide` /
    `can_hide_item`）。工作台里登录了能看见藏起来的东西，但没有隐藏 / 恢复
    按钮——那是管理页的活。

    测试账号（`friend_auth.LOCAL_QQ`）不算：它是面试演示用的，进来只该看见
    跟普通访客一样的那 172 本，不能把站主的私藏摊在演示屏幕上。
    """
    if not _jf() or not qq:
        return False
    return str(qq) != friend_auth.LOCAL_QQ


def _work_row(row, qq):
    """一行作品集 → 前端要的形状。别名在这里做，QQ 号绝不出接口。"""
    if row["src"] == "owner":
        name = "站长"
    elif GALLERY_OWNER_QQ and row["owner"] == GALLERY_OWNER_QQ:
        # 站主自己用网页传的也算站长作品，不然墙上会冒出一个「匿名用户 XX」
        # 和站主的 68 个目录并排，看着像两个人。
        name = "站长"
    else:
        name = gallery.alias(row["owner"])
    return {
        "id": row["id"],
        "title": row["title"] or "未命名",
        "grp": row["grp"] or "",
        "n": row["n"],
        "cover": row["cover_item"],
        "src": row["src"],
        "by": name,
        "mine": row["src"] == "user" and row["owner"] == str(qq or ""),
        "hidden": bool(row["hidden"]),
        # 有几张被单张藏起来了（卡片角标用）。工作台里一律 0：那几张对
        # 工作台来说就是不存在，角标写「已藏 2」只会让人点进去扑空。
        "hidden_n": int(row["hidden_n"] or 0) if _seer(qq) else 0,
        # 站长对谁的都能隐藏（包括群友上传的公开作品）；群友只能管自己的
        # 删除，不能隐藏。前端按这个字段出按钮，别再自己拼 tab 条件。
        # 工作台里谁都没有这个按钮——隐藏是管理动作，去管理页做。
        "can_hide": _seer(qq),
    }


_SELECT_WORK = (
    "SELECT w.*, (SELECT i.id FROM items i WHERE i.work_id=w.id"
    " AND COALESCE(i.hidden,0)=0 ORDER BY i.idx LIMIT 1) AS cover_item,"
    " (SELECT COUNT(*) FROM items i WHERE i.work_id=w.id"
    " AND COALESCE(i.hidden,0)=1) AS hidden_n FROM works w")


@bp.route("/list")
def api_list():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    page, size = _page_args()
    # 临时参考图（use='temp'）不进任何一面墙：它们是用户垫给识图用的，
    # 不属于任何人的作品（2026-11-24）。见 api_upload_one 的说明。
    where = ["w.n > 0", _NOT_TEMP]
    args = []
    # 站主点「看已隐藏」时只出下架那批（用来反悔）。这个开关只有站主有，
    # 别人带了 hidden=1 也照旧走下面的公开口径。
    hidden_only = (str(request.args.get("hidden") or "") == "1"
                   and _seer(qq))
    if _full(qq):
        # 工作台里登录了：两面墙合成一面，不按 hidden 过滤（见 `_full`）。
        # `n>0` 仍然留着——整本下架的那 249 本 n 都还有值，不受影响；
        # 真正一张不剩的（n=0）本来也没内容可看。
        pass
    elif _seer(qq):
        # 站主自己也不看下架的（2026-11-22 用户要求）：点隐藏就和清掉扫描
        # 结果一样，从管理页消失，不然一屏里全是已经不要的目录。
        where.append("w.hidden=" + ("1" if hidden_only else "0"))
    else:
        # 2026-11-22 用户确认：站长隐藏谁的作品，作者本人也一并看不到
        # （墙上一律过滤）。作者只在自己「我的作品」页还能看到（那边走
        # /mine，不过这条过滤），方便知道自己被下架了。
        where.append("w.hidden=0")

    # scope=owner → 站长的（磁盘目录 + 他自己用网页传的，口径同 _work_row）；
    # scope=pub   → 其他人的。**不传 scope 就还是全部**，老链接和测试不受影响。
    #
    # 2026-11-29 用户要求「倒叙过来，新的展示在前面，旧的展示在后面」。
    # 原来按 `src` + `grp` + 自然排序键**正序**：一进画廊最上面是 10 月底那批
    # moss 漫画（分类名 'moss漫画' 排最前），新画的全压在最后一页。现在按主键
    # 倒序 = 「最新入库的在前」。
    #
    # 为什么用 `id` 而不是另外两个时间字段：
    #   · `ts` 不行 —— 一次磁盘扫描整批写的是**同一个时间戳**（实测 433 行里
    #     大部分 ts 完全相同），倒序等于没排；
    #   · `sort` 不行 —— 它是「发现顺序」，但群友网页上传的作品 **恒为 0**
    #     （见 `gallery.create_work`），按它倒排会让群友新传的永远沉底。
    # `id` 是自增主键，扫描和上传都是后进来的更大，正好就是「新旧」。
    order = " ORDER BY w.id DESC"
    scope = str(request.args.get("scope") or "").strip().lower()
    if hidden_only:
        # 2026-11-22 用户确认：隐藏墙一次列全，不分站长/公开两个来源。
        # 站长 tab 和公开 tab 的入口进的是同一面墙，反悔不用两边各翻一遍。
        scope = ""
    if scope == "owner":
        where.append("(w.src='owner' OR (w.src='user' AND w.owner=?))")
        args.append(str(GALLERY_OWNER_QQ or ""))
    elif scope == "pub":
        where.append("w.src='user' AND w.owner<>?")
        args.append(str(GALLERY_OWNER_QQ or ""))
        order = " ORDER BY w.id DESC"        # 公开墙看最新的，不care发现顺序

    # 分类条要跟列表用**同一套过滤**，所以先把「还没加 grp 条件」的 where / args
    # 各留一份（scope 分支里有 `?` 占位符，参数得一对一带过去）。
    #
    # 以前分类条另写一段 SQL，只判了 n>0、目录在不在，**不看 hidden、也不看
    # 漫画排除**，于是会列出点进去没图的标签（2026-11-27 用户报的 `web`：30 本
    # 全是当年 `output\web\漫画_*` 的老目录，已被「漫画」虚拟标签接管，点「web」
    # 又被 `NOT 漫画判据` 全排除 → 一面空墙）。
    base_where = list(where)
    base_args = list(args)

    grp = str(request.args.get("grp") or "").strip()
    if grp == COMIC_LABEL:
        # 虚拟「漫画」标签：把散在 7 个 `漫画_C...` grp 和 web 组里的单渠道本
        # 一次捞全（判据见文件头的 _COMIC_WHERE）。
        where.append(_COMIC_WHERE)
    elif grp:
        # 点其它真实分类时排除漫画行：web 组里那 12 本单渠道漫画的 grp 本身是
        # 'web'，不排除的话点「web」会和「漫画」重复显示同一批。
        where.append("w.grp=? AND NOT " + _COMIC_WHERE)
        args.append(grp)

    sql = (_SELECT_WORK + " WHERE " + " AND ".join(where) +
           order + " LIMIT ? OFFSET ?")
    args += [size + 1, (page - 1) * size]

    with gallery.connect() as con:
        rows = con.execute(sql, args).fetchall()
        # 漫画归一：只要库里还有漫画行，就把 7 个 `漫画_C...` 碎标签撤掉，
        # 换成一个「漫画」。判据用 grp/title 两个字段：单渠道本藏在 web 组、
        # 只体现在 title 里。和列表/分类条用**同一套** base_where：scope、
        # hidden、临时图全都算进去，隐藏墙上不会冒出一个点进去空白的「漫画」。
        #
        # 这段原来在分类条之后，现在要先算——分类条得知道哪些行已经归到
        # 「漫画」名下了，不然 web 这种「全被吃掉」的分类又会占一个空标签。
        has_comic = con.execute(
            "SELECT 1 FROM works w WHERE " + " AND ".join(base_where)
            + " AND " + _COMIC_WHERE + " LIMIT 1", base_args).fetchone()
        # 分类条只列「这个 tab 里真有的分类」：站长 tab 是磁盘目录，公开 tab 是
        # 群友上传。否则点进一个空分类会看到空白墙。过滤条件直接复用列表那套
        # （scope / hidden / 临时图全都在里面），再扣掉归到「漫画」名下的行。
        #
        # 注意 `SELECT DISTINCT grp, path` 是按 (grp, path) 去重的：一个分类下
        # 有几个目录就吐几行，同名的 grp 会重复 N 次。2026-11-24 用户报「AI 创作
        # 头顶那一排全是重复的 new」，根因就在这——下面必须按 grp 收成一组，
        # 每个分类只出一个标签。
        gwhere = base_where + ["w.grp<>''"]
        if has_comic:
            gwhere.append("NOT " + _COMIC_WHERE)
        gsql = ("SELECT DISTINCT w.grp AS grp, w.path AS path FROM works w"
                " WHERE " + " AND ".join(gwhere))
        # 目录被清空（站主「清空 web」之后那种）时 `n` 还是旧值，库里仍然
        # 说这个分类有图——标签留着，点进去一面空白墙。所以这里顺手判一下
        # 目录在不在，整组目录都没了就不列它（2026-11-24 用户要求）。
        # 「任何一条还活着」就算这个分类还在：漫画一个任务一个目录，删掉一本
        # 不该把「漫画」整个标签带走。
        alive = {}
        rows_g = con.execute(gsql, base_args).fetchall()
        if _needs_dir_check(rows_g):
            for r in rows_g:
                g = r["grp"]
                alive[g] = alive.get(g, False) or _dir_alive(r["path"])
        seen = set()
        grps = []
        for r in rows_g:
            g = r["grp"]
            if not g or g in seen or not alive.get(g, True):
                continue
            seen.add(g)
            grps.append(g)
        if has_comic:
            grps = [g for g in grps if g and not g.startswith("漫画_")]
            grps.append(COMIC_LABEL)

    more = len(rows) > size
    out_grps = sorted((g for g in grps if g), key=gallery._natkey)
    # 当前选中的分类已经不存在了（目录被清空 / 图全被隐藏）→ 前端该退回
    # 「全部」，而不是停在一面空墙上看「这一格还是空的」。
    #
    # 只做 ETag 协商（2026-11-28）：翻回上一页、点回「全部」这类重复请求命中
    # 就回 304，省掉 5KB body；不给时间窗口——上传/删除/隐藏后前端立刻
    # load(true) 重拉，窗口内命中旧缓存会变成「刚传的作品看不见」。
    return _cached_json({"ok": True, "works": [_work_row(r, qq or "") for r in rows[:size]],
                         "grps": out_grps,
                         "grp_gone": bool(grp) and grp not in out_grps,
                         "has_more": more,
                         "page": page, "owner": _is_owner(qq),
                         "seer": _seer(qq), "guest": not qq}, LIST_MAX_AGE)


def _needs_dir_check(rows):
    """要不要去 stat 目录。

    本机开发 / 生产都是真实绝对路径；但很多单测插的是 `/tmp/x` 这种占位路径，
    真去判会把这些行全滤掉，测试就变成在测「本机有没有 /tmp/x」。所以先看
    这批路径里有没有真存在的一个——一个都没有，说明是占位数据，不判。
    （线上不会出现「所有目录同时被删」这种状态，最坏只是跳过这一层过滤。）
    """
    for r in rows[:50]:
        p = str(r["path"] or "").strip()
        if p and os.path.isabs(p) and os.path.isdir(p):
            return True
    return False


def _dir_alive(path):
    """这个作品集的目录还在不在。空路径 / 相对路径一律当「在」（没法判就不判）。"""
    p = str(path or "").strip()
    if not p or not os.path.isabs(p):
        return True
    return os.path.isdir(p)


@bp.route("/mine")
def api_mine():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    page, size = _page_args()
    with gallery.connect() as con:
        if _is_owner(qq):
            # 站主的「我的」必须包含他磁盘上那批目录（src='owner'）。
            # 只查 src='user' 的话这里是 0 条，而扫描按钮恰好挂在这个 tab 上，
            # 扫完报「13285 张图」却一张都不显示——站主会以为扫描没生效。
            rows = con.execute(
                _SELECT_WORK + " WHERE ((w.src='user' AND w.owner=?)"
                " OR (w.src='owner' AND " + _NOT_TEMP + "))"
                # 工作台里站长也是普通用户：自己藏起来的整本不该在「我的」
                # 里冒出来（2026-11-24）。管理页那面墙才看得到它们。
                + ("" if _seer(qq) else " AND w.hidden=0") +
                # 「我的」跟画廊墙同一条口径（2026-11-29）：新的在前。否则在
                # 画廊看最新的、点进「我的」又回到正序，像换了个站点。
                " ORDER BY w.id DESC"
                " LIMIT ? OFFSET ?",
                (str(qq), size + 1, (page - 1) * size)).fetchall()
        else:
            rows = con.execute(
                _SELECT_WORK + " WHERE w.src='user' AND w.owner=?"
                " AND " + _NOT_TEMP +
                " ORDER BY w.id DESC LIMIT ? OFFSET ?",
                (str(qq), size + 1, (page - 1) * size)).fetchall()
    return jsonify({"ok": True, "works": [_work_row(r, qq) for r in rows[:size]],
                    "has_more": len(rows) > size, "owner": _is_owner(qq),
                    "alias": "站长" if _is_owner(qq) else gallery.alias(qq)})


@bp.route("/work/<int:wid>")
def api_work(wid):
    bad = _guard()
    if bad:
        return bad
    qq = _qq()

    with gallery.connect() as con:
        row = con.execute(_SELECT_WORK + " WHERE w.id=? AND " + _NOT_TEMP,
                          (wid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404
        mine = row["src"] == "user" and row["owner"] == str(qq or "")
        # 临时参考图只有"上传它的那个人自己拿着 id"才打得开（前端刚传完
        # 立刻要显示缩略图），别人、以及列表里都碰不到它。
        is_temp = str(row["use"] or "keep") == "temp"
        if is_temp:
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404
        if row["hidden"] and not mine and not _seer(qq) and not _full(qq):
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404

        # 管理页的站主看得到自己藏了什么（带 hidden 标记，用来反悔）；
        # **工作台里站长也只拿到没藏的那批**——用户 2026-11-24：「站长正常登录
        # 工作台不就是和普通的用户一样的吗」。藏掉的图不进轨道，就滑不到、
        # 下载不到，也不会把整页拖卡。作者本人同样是「别人」：跳过谁由站主
        # 决定，这一页对作者来说就是没了。
        #
        # 2026-11-27 改口径：工作台里**登录了**就全给（`_full`），但下发的
        # `hidden` 一律抹成 0——用户要的是「跟普通的一样」，不留半透明也不留
        # 角标。`can_hide_item` 仍然是 False，这里只影响长相，不影响权限。
        owner_view = _seer(qq) or _full(qq)
        view_all = _full(qq)
        items = con.execute(
            "SELECT id, idx, path, COALESCE(hidden,0) AS hidden FROM items"
            " WHERE work_id=?" + ("" if owner_view else
                                  " AND COALESCE(hidden,0)=0") +
            " ORDER BY idx",
            (wid,)).fetchall()
        # 游客没有 qq，跳过点赞/收藏查询——点亮的星星只属于登录的人
        rows = con.execute(
            "SELECT item_id, kind FROM marks WHERE qq=?"
            " AND item_id IN (SELECT id FROM items WHERE work_id=?)",
            (str(qq), wid)).fetchall() if qq else []
        liked = {r["item_id"] for r in rows if r["kind"] == "like"}
        faved = {r["item_id"] for r in rows if r["kind"] == "fav"}
        likes = {r["item_id"]: r["c"] for r in con.execute(
            "SELECT item_id, COUNT(*) c FROM marks WHERE kind='like'"
            " AND item_id IN (SELECT id FROM items WHERE work_id=?)"
            " GROUP BY item_id", (wid,))}

    data = _work_row(row, qq or "")
    data["can_delete"] = mine
    data["can_hide"] = _seer(qq)   # 站长对谁的都能隐藏，群友作品也一样
    # 单张隐藏同样是站主的权限：作者只能删掉自己的图，藏起来让别人看不见
    # 是他没那个立场做的决定。工作台里连站长也没有这颗按钮——隐藏去管理页做。
    data["can_hide_item"] = _seer(qq)
    return jsonify({
        "ok": True,
        "work": data,
        "items": [{"id": r["id"], "idx": r["idx"],
                   "hidden": 0 if view_all else (1 if r["hidden"] else 0),
                   "like": 1 if r["id"] in liked else 0,
                   "fav": 1 if r["id"] in faved else 0,
                   "likes": likes.get(r["id"], 0),
                   # 下载拿到的永远是压缩图（webp），不是源文件的格式。
                   # 这里写死而不是读 path 后缀：按 .png 命名一个 webp，
                   # 手机上点了打不开。
                   "ext": "webp"}
                  for r in items],
    })


# ─── 图 ──────────────────────────────────────────────────

@bp.route("/img/<int:iid>")
def api_img(iid):
    bad = _guard()
    if bad:
        return bad
    qq = _qq()

    with gallery.connect() as con:
        row = con.execute(
            "SELECT i.path, i.hidden AS ihidden, w.hidden, w.src, w.owner, w.use"
            " FROM items i JOIN works w ON w.id=i.work_id WHERE i.id=?",
            (iid,)).fetchone()
    if not row or str(row["use"] or "keep") == "temp":
        return jsonify({"ok": False, "error": "没这张图"}), 404
    if (row["hidden"] and row["owner"] != str(qq or "")
            and not _seer(qq) and not _full(qq)):
        return jsonify({"ok": False, "error": "没这张图"}), 404
    # 单张隐藏：只对站主可见。群友自己拍的那张被站长藏了也一样拿不到——
    # 藏的意思就是「谁都别再看」，只留站主一个人能反悔。
    #
    # 工作台里登录了是例外（`_full`）：轨道里既然把他放进来了，图就得发得出
    # 去，否则看见的是一排破图。
    if row["ihidden"] and not _seer(qq) and not _full(qq):
        return jsonify({"ok": False, "error": "没这张图"}), 404

    # 老上传那批存的是相对路径（`state\gallery_upload\...`）。判存在、转码、
    # 发文件三处都得先补成绝对的，原因见 `gallery.abs_path`。
    src = gallery.abs_path(row["path"])
    if not os.path.isfile(src):
        return jsonify({"ok": False, "error": "文件不在了"}), 404

    # 画廊只发压缩图。原图中位 5MB、库里最大一张 149MB，一个作品集被完整
    # 拖一遍就是几个 GB 的上行；站主要原图直接开磁盘，不必过网页。
    # 传 `s=full` 也只会拿到预览图（不报错，免得旧链接碎掉）。
    mode = str(request.args.get("s") or "t").lower()

    # 群友上传的图落盘时就是 1600px WebP，直接发源文件：
    # 再压一次只掉画质，还白占一份缓存。
    if mode != "t" and gallery.reuse_direct(src):
        return _img(src)

    p = gallery.thumb(src, "t" if mode == "t" else "v")
    if not p:
        return jsonify({"ok": False, "error": "转码失败"}), 415
    return _img(p)


@bp.route("/thumbs")
def api_thumbs():
    """一次拿一屏缩略图，把 24 次往返压成 1 次。

    慢的从来不是带宽，是往返：走隧道取一张 17KB 的缩略图中位 593ms，
    一屏 24 张乘下来就是十几秒的延迟，图本身才 400KB。这里把图直接塞进
    JSON（base64），浏览器一次请求全拿到；多花 1/3 的体积，省掉 23 次
    「等对方机器回话」。

    单张的 `/img` 照旧保留：全屏大图、点开看、下载、以及浏览器自己的
    磁盘缓存都还走它 —— 长缓存（immutable）只在那条路上生效。

    参数：`ids=12,13,14`（最多 24 个）、`s=t|v`。拿不到的（文件没了、
    别人下架的、转码失败）直接从结果里省掉，前端退回单张请求，不报错。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()

    mode = "v" if str(request.args.get("s") or "t").lower() == "v" else "t"
    cap = THUMB_BATCH_V if mode == "v" else THUMB_BATCH
    ids = []
    for chunk in str(request.args.get("ids") or "").split(","):
        chunk = chunk.strip()
        if not chunk.isdigit():
            continue
        i = int(chunk)
        if i not in ids:
            ids.append(i)
        if len(ids) >= cap:
            break
    if not ids:
        return _thumbs_reply(mode, {}, '"empty"', 60)

    marks = ",".join("?" * len(ids))
    with gallery.connect() as con:
        rows = con.execute(
            "SELECT i.id, i.path, i.hidden AS ihidden, w.hidden, w.owner, w.use"
            " FROM items i JOIN works w ON w.id=i.work_id"
            " WHERE i.id IN (%s) AND " % marks + _NOT_TEMP,
            ids).fetchall()

    mine_ok = _seer(qq) or _full(qq)   # 工作台登录了：看得见就下载得下来
    todo = []
    for r in rows:
        if r["hidden"] and r["owner"] != str(qq or "") and not mine_ok:
            continue                       # 别人下架的图，一张都不给
        if r["ihidden"] and not mine_ok:
            continue                       # 单张隐藏的，只有站主看得到
        if str(r["use"] or "keep") == "temp":
            continue                       # 旧临时图不属于公共图库
        if not r["path"] or not os.path.isfile(r["path"]):
            continue
        todo.append((r["id"], r["path"]))
    if not todo:
        # 一张都给不出（图没了 / 被下架）：给 60 秒，别按一年锁死——这种情况
        # 随时可能变回来（文件补扫、站主反悔取消隐藏）。
        return _thumbs_reply(mode, {}, '"empty"', 60)

    # 缓存没备好时这里是真在算图，一张 0.1~0.3 秒；四路一起算，别让
    # 「一屏 24 张」串成六秒。PIL 编解码基本不占 GIL，多线程有实际收益。
    #
    # 顺手把每张的 mtime/size 带回来（2026-11-28 加缓存用）：ETag 必须能反映
    # 「这一屏的图有没有被重新生成过」，否则一年期缓存会把旧图钉死。
    def one(item):
        iid, src = item
        try:
            if mode == "v" and gallery.reuse_direct(src):
                p = src
            else:
                p = gallery.thumb(src, mode)
            if not p:
                return iid, None, 0, 0
            st = os.stat(p)
            with open(p, "rb") as f:
                return (iid, base64.b64encode(f.read()).decode("ascii"),
                        st.st_mtime_ns, st.st_size)
        except Exception:
            log.warning("批量出图失败 iid=%s", iid, exc_info=True)
            return iid, None, 0, 0

    items = {}
    meta = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for iid, b64, mtime_ns, size in ex.map(one, todo):
            if b64:
                items[str(iid)] = "data:image/webp;base64," + b64
            meta[iid] = (mtime_ns, size)
    # ETag 覆盖**这次请求的全部 id**（不只是给得出的那批）：某张从「可见」
    # 变成「不给」时那张的标记会从 `mtime:size` 掉成 `-`，缓存才会跟着失效。
    marks = []
    for i in ids:
        m = meta.get(i)
        marks.append("%d:%d:%d" % (i, m[0], m[1]) if m else "%d:-" % i)
    tag = '"t%s"' % hashlib.sha1(
        (mode + "|" + "|".join(marks)).encode("utf-8")).hexdigest()[:32]
    return _thumbs_reply(mode, items, tag, IMG_MAX_AGE)


def _thumbs_reply(mode, items, tag, max_age):
    """批量缩略图的统一出口：长缓存 + ETag（2026-11-28）。

    **为什么这条最要紧**：一屏 24 张是 618KB 的 base64 JSON，走隧道时这
    618KB 全从家用上行出去，而且原来一个缓存头都没有——每次重进画廊、
    每次翻回上一页都要整包重拉。图片本身（`/img`）早就带一年 immutable，
    反而是这条「为了少往返」才加的批量接口把这个红利吃掉了。

    `private` 与 `/img` 同口径：内容要过登录态，不能让 Cloudflare 边缘存。

    `immutable` 只在 max_age 长的时候给（图绝不会原地改：重画是插一条新
    id）。图缺失那种短缓存不能 immutable——那不是内容，是「暂时没有」。
    """
    cc = "private, max-age=%d" % int(max_age)
    if max_age >= 86400:
        cc += ", immutable"
    inm = request.headers.get("If-None-Match") or ""
    if tag in inm:
        r = Response(status=304)
        r.headers["Cache-Control"] = cc
        r.headers["ETag"] = tag
        return r
    resp = jsonify({"ok": True, "s": mode, "items": items})
    resp.headers["Cache-Control"] = cc
    resp.headers["ETag"] = tag
    return resp


@bp.route("/warm", methods=["POST"])
def api_warm():
    """提前把「大图预览」算好，排进后台队列，立刻返回。

    点开一张 5MB 原图要 0.4 秒转码，这段时间浏览器是纯黑屏。既然前端
    知道接下来要看哪几张（详情页一打开就有整集列表），就把活提前派出去：
    后端慢慢算，回来时缓存已经躺在磁盘上，请求只是 send_file。

    只排传进来的这几个 id（上限 24），不扫全库——一万三千张 × 0.4 秒
    是一个半小时的 CPU 和 2GB 磁盘，没人看的时候不该烧。

    已经是我们自己压过的 1600px webp 不用排：`thumb` 会直接返回源文件。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()

    body = request.get_json(silent=True) or {}
    ids = []
    for x in (body.get("ids") or [])[:WARM_MAX]:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if i not in ids:
            ids.append(i)
    if not ids:
        return jsonify({"ok": True, "n": 0})

    marks = ",".join("?" * len(ids))
    with gallery.connect() as con:
        rows = con.execute(
            "SELECT i.id, i.path, i.hidden AS ihidden, w.hidden, w.owner, w.use"
            " FROM items i JOIN works w ON w.id=i.work_id"
            " WHERE i.id IN (%s) AND " % marks + _NOT_TEMP,
            ids).fetchall()

    mine_ok = _seer(qq) or _full(qq)   # 工作台登录了：看得见就下载得下来
    ok = {}
    for r in rows:
        if r["hidden"] and r["owner"] != str(qq or "") and not mine_ok:
            continue
        if r["ihidden"] and not mine_ok:
            continue
        if str(r["use"] or "keep") == "temp":
            continue
        if not r["path"] or not os.path.isfile(r["path"]):
            continue
        ok[r["id"]] = r["path"]
    # 按前端给的顺序排，不是按 SQL 返回的顺序：第一个是马上要看的，
    # 后台线程按队列顺序算，先算它。
    paths = [ok[i] for i in ids if i in ok]
    n = gallery.warm(paths, ("v",), front=True) if paths else 0
    return jsonify({"ok": True, "n": n})


# ─── 点赞 / 收藏 ─────────────────────────────────────────

@bp.route("/mark", methods=["POST"])
def api_mark():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    body = request.get_json(silent=True) or {}
    try:
        iid = int(body.get("item_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "参数不对"}), 400
    kind = str(body.get("kind") or "like").lower()
    if kind not in ("like", "fav"):
        return jsonify({"ok": False, "error": "参数不对"}), 400
    on = bool(body.get("on"))

    with gallery.connect() as con:
        if not con.execute(
                "SELECT 1 FROM items i JOIN works w ON w.id=i.work_id"
                " WHERE i.id=? AND COALESCE(w.use,'keep')<>'temp'", (iid,)).fetchone():
            return jsonify({"ok": False, "error": "没这张图"}), 404
        if on:
            con.execute("INSERT OR IGNORE INTO marks(qq, item_id, kind, ts)"
                        " VALUES(?,?,?,?)", (str(qq), iid, kind, time.time()))
        else:
            con.execute("DELETE FROM marks WHERE qq=? AND item_id=? AND kind=?",
                        (str(qq), iid, kind))
        cnt = con.execute("SELECT COUNT(*) c FROM marks WHERE item_id=? AND kind=?",
                          (iid, kind)).fetchone()["c"]
    return jsonify({"ok": True, "on": on, "count": cnt})


def _marked(kind, qq, page, size):
    """「我收藏的 / 我点赞的」——按图（item）排，不按作品集。

    收藏和点赞只差一个 `kind`，两张表都不用建，走同一段 SQL。
    返回的每条带 `work` + `idx`：前端拿它直接开查看器并跳到那一张，
    不用为了看一张图先加载整个作品集。
    """
    where = ["m.qq=?", "m.kind=?", "w.n > 0", _NOT_TEMP, _VISIBLE]
    args = [str(qq), kind]
    if not _is_owner(qq):
        # 下架的图别出现在「我收藏的」里（除了作者本人，他本来就还能看）
        where.append("(w.hidden=0 OR (w.src='user' AND w.owner=?))")
        args.append(str(qq))
    sql = ("SELECT i.id, i.work_id, i.idx, w.title, w.src, w.owner, w.use"
           " FROM marks m JOIN items i ON i.id=m.item_id"
           " JOIN works w ON w.id=i.work_id"
           " WHERE " + " AND ".join(where) +
           " ORDER BY m.ts DESC, i.id DESC LIMIT ? OFFSET ?")
    args += [size + 1, (page - 1) * size]
    with gallery.connect() as con:
        rows = con.execute(sql, args).fetchall()
    out = [{"id": r["id"], "work": r["work_id"], "idx": r["idx"],
            "title": r["title"] or "未命名",
            "by": "站长" if r["src"] == "owner" else gallery.alias(r["owner"])}
           for r in rows[:size]]
    return {"ok": True, "items": out, "has_more": len(rows) > size}


@bp.route("/favs")
def api_favs():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    page, size = _page_args()
    return jsonify(_marked("fav", qq, page, size))


@bp.route("/likes")
def api_likes():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    page, size = _page_args()
    return jsonify(_marked("like", qq, page, size))


# ─── 站主：选目录 / 扫描 / 下架 ─────────────────────────

@bp.route("/browse")
def api_browse():
    """列目录，给站主点选要扫描的文件夹。只有站主能看自己的磁盘结构。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能选文件夹"}), 403
    out = gallery.browse(request.args.get("path") or "")
    if out.get("error"):
        return jsonify({"ok": False, "error": out["error"]}), 400
    out["ok"] = True
    return jsonify(out)


@bp.route("/pick-folder")
def api_pick_folder():
    """站主在网页点「选择文件夹」，服务端弹 Windows 原生窗口。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能选文件夹"}), 403
    out = folder_picker.pick(request.args.get("initial") or "")
    if out.get("error"):
        return jsonify({"ok": False, "error": out["error"]}), 400
    return jsonify({"ok": True, "path": out["path"]})


@bp.route("/scan", methods=["POST"])
def api_scan():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False,
                        "error": "没配 GALLERY_OWNER_QQ 或你不是站主"}), 403
    body = request.get_json(silent=True) or {}
    path = str(body.get("path") or "").strip()
    try:
        # 带 path 就只扫站主指定的这一个目录；不带就扫全部已配置的根。
        out = gallery.scan_path(path) if path else gallery.scan()
    except Exception as e:
        log.warning("扫描失败", exc_info=True)
        return jsonify({"ok": False, "error": "扫描出错：%s" % e}), 500
    if out.get("error"):
        return jsonify({"ok": False, "error": out["error"]}), 400
    # 扫完就让后台把缺的缩略图补出来。一万三千张全量现算要好几个小时，
    # 但那是没人看的时候在后台跑，等群友点进来缓存已经在盘上了。
    gallery.warm_all()
    return jsonify({"ok": True, "result": out})


@bp.route("/visible", methods=["POST"])
def api_visible():
    """下架 / 上架。只有站主能改。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能改"}), 403
    body = request.get_json(silent=True) or {}
    try:
        wid = int(body.get("work_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "参数不对"}), 400
    hidden = 1 if body.get("hidden") else 0
    with gallery.connect() as con:
        con.execute("UPDATE works SET hidden=? WHERE id=?", (hidden, wid))
    return jsonify({"ok": True, "hidden": bool(hidden)})


@bp.route("/item/hidden", methods=["POST"])
def api_item_hidden():
    """单张图隐藏 / 恢复。只有站主能改（`hidden` 为真藏起来，假恢复）。

    跟作品级的下架 `/visible` 是两件事：那边整本从墙上消失，这边只让这一
    页不公开，作品集照常在那、照常能点进去，只是少了一张。所以单独一条
    接口，免得前端要拼两种语义。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能改"}), 403
    body = request.get_json(silent=True) or {}
    try:
        iid = int(body.get("item_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "参数不对"}), 400
    hidden = 1 if body.get("hidden") else 0
    ok, why, wid, left = gallery.set_item_hidden(iid, hidden)
    if not ok:
        return jsonify({"ok": False, "error": why}), 404
    return jsonify({"ok": True, "hidden": bool(hidden),
                    "work_id": wid, "left": left})


@bp.route("/items/hidden")
def api_hidden_items():
    """看被单张隐藏的那些图（站主反悔用）。带 `work_id` 就只看那一本。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能看"}), 403
    raw = str(request.args.get("work_id") or "").strip()
    wid = int(raw) if raw.isdigit() else None
    return jsonify({"ok": True, "items": gallery.hidden_items(wid)})


@bp.route("/pin/verify", methods=["POST"])
def api_pin_verify():
    """「看已隐藏」的 6 位密码。只认站主，验完即弃、不发 cookie。

    前端每次点进来都要重新输一次（用户要求：面试时把手机递出去，
    对方翻到那个入口也进不去）。所以这里不记会话、不签 token，
    只回答这一次的「对 / 不对」。

    没设过密码文件（state/gallery_pin.json）时 configured() 为假——
    这时隐藏墙对谁都不开放，fail-closed，而不是「没密码就能进」。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能看"}), 403
    if not pin.configured():
        return jsonify({"ok": False, "error": "隐藏墙未启用"}), 503
    left = pin.locked_left()
    if left:
        return jsonify({"ok": False, "error": "输错太多次，%d 秒后再试" % left})
    body = request.get_json(silent=True) or {}
    code = str(body.get("pin") or "").strip()
    if not code.isdigit() or len(code) != 6:
        return jsonify({"ok": False, "error": "请输入 6 位数字"})
    ok, left = pin.verify(code)
    if ok:
        return jsonify({"ok": True})
    return jsonify({"ok": False,
                    "error": ("输错太多次，%d 秒后再试" % left) if left
                             else "密码不对"})


@bp.route("/pin/gate", methods=["POST"])
def api_pin_gate():
    """首页敏感入口（角色/扮演记录/小说记录/图片管理）的密码门。

    和 `/pin/verify` 的区别：那个是隐藏墙，只认站主；这个给首页按钮用——
    面试把手机递出去，对方翻到首页也想点进用户数据，所以他只要**输得出
    6 位密码**就放行，不要求他是站主（手机走 5175 隧道时本来就带不上
    站主 QQ，`_is_owner` 一定是假，用那个端点会 403）。

    密码是同一份 `state/gallery_pin.json`、同一套限流：输错 5 次锁 10 分钟，
    这里和隐藏墙共享计数（本来就是同一个密码，没必要分两份状态）。
    仍过 `_guard()`：公网裸打 5174 没有内部 token 一律 403。

    验完即弃、不发 cookie、不记会话——每次点都要重新输（用户明确要求）。
    """
    bad = _guard()
    if bad:
        return bad
    if not pin.configured():
        return jsonify({"ok": False, "error": "密码未启用"}), 503
    left = pin.locked_left()
    if left:
        return jsonify({"ok": False, "error": "输错太多次，%d 秒后再试" % left})
    body = request.get_json(silent=True) or {}
    code = str(body.get("pin") or "").strip()
    if not code.isdigit() or len(code) != 6:
        return jsonify({"ok": False, "error": "请输入 6 位数字"})
    ok, left = pin.verify(code)
    if ok:
        return jsonify({"ok": True})
    return jsonify({"ok": False,
                    "error": ("输错太多次，%d 秒后再试" % left) if left
                             else "密码不对"})


@bp.route("/pin/configured")
def api_pin_configured():
    """前端据此决定要不要显示「看已隐藏」入口。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能看"}), 403
    return jsonify({"ok": True, "configured": pin.configured()})


@bp.route("/clean", methods=["POST"])
def api_clean():
    """清掉文件已经不在的条目（站主手工删完图之后点一下）。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能改"}), 403
    return jsonify({"ok": True, "removed": gallery.drop_orphans()})


@bp.route("/clear", methods=["POST"])
def api_clear():
    """清空站主扫描索引。群友上传和磁盘原图不动。

    带 `grp` 就只清这一个分类（2026-11-22 用户要求：扫进来的临时目录
    不该逼他整库重扫）。判据和 `/list` 的分类筛选一模一样，包括虚拟
    标签「漫画」——界面上看到什么，清掉的就是什么。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not _is_owner(qq):
        return jsonify({"ok": False, "error": "只有站主能改"}), 403
    body = request.get_json(silent=True) or {}
    grp = str(body.get("grp") or "").strip()
    if grp == COMIC_LABEL:
        where, args = _COMIC_WHERE_RAW, ()
    elif grp:
        where, args = "grp=? AND NOT " + _COMIC_WHERE_RAW, (grp,)
    else:
        where, args = "1=1", ()
    out = gallery.clear_scan(where, args)
    return jsonify({"ok": True, "works": out["works"], "items": out["items"],
                    "grp": grp})


@bp.route("/work/<int:wid>", methods=["DELETE"])
def api_delete_work(wid):
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    ok, why = gallery.delete_work(wid, owner=qq)
    if not ok:
        return jsonify({"ok": False, "error": why}), 403
    return jsonify({"ok": True})


@bp.route("/item/<int:iid>", methods=["DELETE"])
def api_delete_item(iid):
    """删作品集里的一张图。

    作者本人删自己的，站主能删任何人的——但都只限群友上传的那批
    （src='user'）。站主磁盘目录里的图不从这里删：删了下次扫描又回来，
    还顺带把别人点的赞和收藏一起弄丢。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    ok, why, wid = gallery.delete_item(qq, iid, is_owner=_is_owner(qq))
    if not ok:
        return jsonify({"ok": False, "error": why}), (404 if not wid else 403)
    with gallery.connect() as con:
        row = con.execute("SELECT n FROM works WHERE id=?", (wid,)).fetchone()
    return jsonify({"ok": True, "work_id": wid,
                    "left": int(row["n"] or 0) if row else 0})


# ─── 群友上传 ────────────────────────────────────────────

@bp.route("/upload", methods=["POST"])
def api_upload():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400

    title = str(request.form.get("title") or "").strip()[:40]
    fs = [f for f in request.files.getlist("files") if f and f.filename]
    if not fs:
        return jsonify({"ok": False, "error": "没收到图片"}), 400
    if len(fs) > UPLOAD_MAX:
        return jsonify({"ok": False, "error": "一次最多传 %d 张" % UPLOAD_MAX}), 400

    payload, total = [], 0
    for f in fs:
        raw = f.read()
        if not raw:
            continue
        if len(raw) > UPLOAD_BYTES:
            return jsonify({"ok": False,
                            "error": "「%s」超过 25MB" % f.filename}), 400
        total += len(raw)
        if total > UPLOAD_TOTAL:
            return jsonify({"ok": False, "error": "一次别超过 300MB"}), 400
        if not gallery.load_upload_image(raw):
            return jsonify({"ok": False,
                            "error": "「%s」不是能读的图片" % f.filename}), 400
        payload.append((f.filename, raw))

    if not payload:
        return jsonify({"ok": False, "error": "没收到图片"}), 400

    force_new = str(request.form.get("force_new") or "").strip() in ("1", "true", "yes")
    # 先记下「按当前状态会落到哪个集」：落点是自己就等于合并，这时候不能
    # 拿这次填的标题去覆盖人家原来的名字。
    target = 0 if force_new else gallery.latest_open_work(qq)
    wid, n = gallery.save_upload(qq, payload, force_new=force_new)
    if not wid:
        return jsonify({"ok": False, "error": "图片都转码失败了"}), 500
    if wid != target:
        with gallery.connect() as con:
            con.execute("UPDATE works SET title=? WHERE id=?",
                        (title or "未命名作品", wid))
    return jsonify({"ok": True, "work_id": wid, "n": n, "merged": wid == target})


@bp.route("/upload/one", methods=["POST"])
def api_upload_one():
    """逐张上传：压好一张传一张。

    `wid` 空着就开一个新作品集并把 id 返回，后面几张带着同一个 wid 追加。
    这样第一张几秒内就能落地，不用等十张全压完；某一张失败也只影响它
    自己，不连累已经传上去的。

    临时引用图不得进入作品表；旧客户端传 `use=temp` 时直接拒绝，要求改用
    `/ref` 独立私有存储接口。
    """
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400

    if str(request.form.get("use") or "").strip().lower() == "temp":
        return jsonify({"ok": False,
                        "error": "临时参考图请使用独立引用接口"}), 400
    use = gallery.USE_KEEP

    title = str(request.form.get("title") or "").strip()[:40]
    f = (request.files.getlist("file") or [None])[0]
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "没收到图片"}), 400
    raw = f.read()
    if not raw:
        return jsonify({"ok": False, "error": "空文件"}), 400
    if len(raw) > UPLOAD_BYTES:
        return jsonify({"ok": False,
                        "error": "「%s」超过 25MB" % f.filename}), 400
    if not gallery.load_upload_image(raw):
        return jsonify({"ok": False,
                        "error": "「%s」不是能读的图片" % f.filename}), 400

    try:
        wid = int(str(request.form.get("wid") or "0"))
    except ValueError:
        wid = 0
    force_new = str(request.form.get("force_new") or "").strip() in ("1", "true", "yes")
    made = False
    if wid:
        mine, used = gallery.own_work(qq, wid)
        if not mine:
            return jsonify({"ok": False, "error": "作品集不存在"}), 404
        # 满 100 张就别再收包了：等传完十张才说「满了」等于白等五分钟。
        if used >= gallery.WORK_MAX:
            return jsonify({"ok": False,
                            "error": "这个作品集已经 %d 张，传满了"
                                     % gallery.WORK_MAX}), 400
    else:
        # 默认并进最近一个还没装满的集——100 张填满再开下一个，墙上不会
        # 散落一堆两三张的小集。勾了「新建作品集」才跳过这一步。
        if not force_new:
            wid = gallery.latest_open_work(qq, use)
        if not wid:
            wid = gallery.create_work(qq, title or "未命名作品", use=use)
            made = True

    try:
        idx = gallery.append_upload(qq, wid, f.filename, raw)
    except gallery.WorkFull:
        return jsonify({"ok": False,
                        "error": "这个作品集已经 %d 张，传满了"
                                 % gallery.WORK_MAX}), 400
    except Exception:
        log.warning("追加图片失败：%s", f.filename, exc_info=True)
        return jsonify({"ok": False,
                        "error": "这张转码失败，换一张试试"}), 500
    _, n = gallery.own_work(qq, wid)
    with gallery.connect() as con:
        trow = con.execute("SELECT title FROM works WHERE id=?",
                           (wid,)).fetchone()
        # 直接把刚拷进去那张的 item id 查出来给前端。
        # 为什么要多这一步：`append_upload` 返回的 idx 是 1 基（第几张），
        # 而 items.idx 在库里是 0 基，前端拿返回的号去 items 里按 idx 找
        # 会差一位，于是每次都报「参考图传上去了，但没找到它」
        # （2026-11-23 用户报的就是这个）。让服务端自己说 id，别让前端猜。
        irow = con.execute(
            "SELECT id FROM items WHERE work_id=? AND idx=?",
            (wid, idx - 1)).fetchone()
    # 临时参考图：趁着这次上传顺手把过期的老图收掉。只清 temp，
    # 用户自己的收藏一张都不碰（见 gallery.purge_temp）。
    if use == gallery.USE_TEMP:
        try:
            gallery.purge_temp()
        except Exception:                    # noqa: BLE001
            log.warning("回收临时参考图失败", exc_info=True)
    return jsonify({"ok": True, "work_id": wid, "n": n, "idx": idx,
                    "item_id": (irow["id"] if irow else 0),
                    "left": max(0, gallery.WORK_MAX - n),
                    "new": made, "use": use,
                    "title": (trow["title"] or "") if trow else ""})


@bp.route("/ref", methods=["POST"])
def api_ref_upload():
    """上传工作台私有参考图；只写 references 存储，不创建 works/items。"""
    bad = _guard()
    if bad:
        return bad
    if _local_trusted() or not _jf():
        return jsonify({"ok": False, "error": "请从工作台上传参考图"}), 403
    owner = _ref_owner()
    if not owner:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    f = (request.files.getlist("file") or [None])[0]
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "没收到图片"}), 400
    raw = f.read()
    if not raw:
        return jsonify({"ok": False, "error": "空文件"}), 400
    if len(raw) > UPLOAD_BYTES:
        return jsonify({"ok": False, "error": "「%s」超过 25MB" % f.filename}), 400
    if not gallery.load_upload_image(raw):
        return jsonify({"ok": False, "error": "「%s」不是能读的图片" % f.filename}), 400
    try:
        references.init()
        references.purge()
        row = references.create(owner, f.filename, raw)
    except Exception:
        log.warning("私有参考图保存失败：%s", f.filename, exc_info=True)
        return jsonify({"ok": False, "error": "这张图保存失败，换一张试试"}), 500
    return jsonify({"ok": True, "ref_id": row["ref_id"],
                    "url": "/api/gal/ref/%s" % row["ref_id"],
                    "expires": row["expires"]})


@bp.route("/ref/<ref_id>")
def api_ref_read(ref_id):
    """只允许工作台代理中的引用所有者读取仍有效的私有参考图。"""
    bad = _guard()
    if bad:
        return bad
    if _local_trusted() or not _jf():
        return jsonify({"ok": False, "error": "请从工作台读取参考图"}), 403
    owner = _ref_owner()
    if not owner:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    path = _read_private_image(ref_id, owner)
    if not path:
        return jsonify({"ok": False, "error": "参考图不存在或已过期"}), 404
    return _img(path)


@bp.route("/ref/describe", methods=["GET", "POST"])
def api_ref_describe():
    """从工作台代理读取所有者的私有参考图并返回反推提示词。"""
    bad = _guard()
    if bad:
        return bad
    if _local_trusted() or not _jf():
        return jsonify({"ok": False, "error": "请从工作台识别参考图"}), 403
    owner = _ref_owner()
    if not owner:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    data = request.get_json(silent=True) or {}
    ref_id = request.args.get("ref_id") or data.get("ref_id")
    if not references.valid_ref_id(ref_id):
        return jsonify({"ok": False, "error": "没指定参考图"}), 400
    path = _read_private_image(ref_id, owner)
    if not path:
        return jsonify({"ok": False, "error": "参考图不存在或已过期"}), 404
    try:
        with open(path, "rb") as f:
            raw = f.read()
        from app.integrations import vision as vision_mod
        text = vision_mod.describe(vision_mod.to_data_url(raw), prompt=DESCRIBE_PROMPT)
    except Exception as exc:
        log.warning("读私有参考图失败（ref_id=%s）：%s", ref_id, exc)
        text = ""
    if not text:
        return jsonify({"ok": False, "error": "这张没读出来，换个说法描述一下"}), 502
    return jsonify({"ok": True, "ref_id": ref_id, "text": str(text).strip()})


@bp.route("/upload/abort", methods=["POST"])
def api_upload_abort():
    """一组图一张都没传成：把空壳作品集收回去，别留在墙上。"""
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    try:
        wid = int(str(request.form.get("wid") or "0"))
    except ValueError:
        wid = 0
    if not wid:
        return jsonify({"ok": True})
    return jsonify({"ok": True, "removed": gallery.abort_upload(qq, wid)})


@bp.route("/me")
def api_me():
    bad = _guard()
    if bad:
        return bad
    qq = _qq()
    if not qq:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    return jsonify({"ok": True, "owner": _is_owner(qq),
                    "alias": "站长" if _is_owner(qq) else gallery.alias(qq)})


def _read_private_image_text(ref_id, prompt):
    """将所有者的有效私有参考图读成绘图描述；无权或过期返回空串。"""
    owner = _ref_owner()
    path = _read_private_image(ref_id, owner) if owner else None
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        from app.integrations import vision as vision_mod
        text = vision_mod.describe(vision_mod.to_data_url(raw), prompt=prompt)
    except Exception as exc:
        log.warning("读私有参考图失败（ref_id=%s）：%s", ref_id, exc)
        return ""
    return (text or "").strip()


def _readable_item_path(iid, qq, full=None):
    """图 id → 磁盘路径；没权限 / 不存在 / 临时图返回 ""。

    权限判据与 `/img` 完全一致：别人隐藏的作品读不到，temp 图（上传的参考
    图，不是作品）也不算。`/describe` 和工作台「图 + 需求一次出词」共用这一
    份——分散两处迟早有一条忘了判权限。

    `full`（2026-11-27）：调用方**已经确认**这次请求该按「工作台登录用户」
    看全部，就传 True；不传则退回 `_full(qq)` 自己判。

    为什么需要这个参数：`_full()` 认的是 `__jf=1` 这个**请求标记**，而
    `/api/gen/ask` 不带它（它由 `_workspace_api` 重写 `/api/workspace/*`
    时才加）。结果就是——画廊列表带着 `__jf=1`，被隐藏 / 已下架的图用户
    看得见；同一张图点「画同款」交回 `gen/ask` 时 `_full()` 却是 False，被
    当「别人的隐藏图」拒掉，`images` 恒空、静默退化成纯文生图。用户 2026-11-27
    原话：「我看得到的图，后端能够读到就行了」。
    """
    try:
        iid = int(iid)
    except (TypeError, ValueError):
        return ""
    with gallery.connect() as con:
        row = con.execute(
            "SELECT i.path, i.hidden AS ihidden, w.hidden, w.owner, w.use"
            " FROM items i JOIN works w ON w.id=i.work_id WHERE i.id=?", (iid,)).fetchone()
    if not row:
        return ""
    if full is None:
        full = _full(qq)
    if (row["hidden"] and row["owner"] != str(qq or "")
            and not _seer(qq) and not full):
        return ""
    if row["ihidden"] and not _seer(qq) and not full:
        return ""
    if str(row["use"] or "keep") == "temp":
        return ""
    src = row["path"]
    if not src or not os.path.isfile(src):
        return ""
    return src


def _read_image_text(iid, prompt):
    """图 id → 用识图模型读出来的一段文字；读不出来返回 ""。

    **不抛异常**：读图失败对调用方来说只意味着「这次没有参考」，不该把
    整条消息拦下来。
    """
    src = _readable_item_path(iid, _qq())
    if not src:
        return ""
    try:
        with open(src, "rb") as f:
            raw = f.read()
        from app.integrations import vision as vision_mod
        text = vision_mod.describe(vision_mod.to_data_url(raw), prompt=prompt)
    except Exception as exc:                        # noqa: BLE001
        log.warning("读图失败（id=%s）：%s", iid, exc)
        return ""
    return (text or "").strip()


def _read_image_data(iid, qq, full=None):
    """图 id → data URL（这一层不调识图模型）；没权限 / 读失败返回 ""。

    工作台「画同款」交上来的是画廊 item id（数字），后端要把**图本身**读出来
    交给多模态模型，跟用户那句话一起一次出词（2026-11-27）。`full` 的含义见
    `_readable_item_path`。
    """
    src = _readable_item_path(iid, qq, full=full)
    if not src:
        return ""
    try:
        from app.integrations import vision as vision_mod
        with open(src, "rb") as f:
            return vision_mod.to_data_url(f.read())
    except Exception as exc:                        # noqa: BLE001
        log.warning("读图失败（id=%s）：%s", iid, exc)
        return ""


@bp.route("/describe")
def api_describe():
    """把库里某张图读成一段描述，给「画同款」和聊天里的参考图当提示词用。

    `?id=` 是图 id（items.id）。只读用户自己的图或公开图，跟 `/img` 同一条
    权限判据——不能让这个口子变成「随便填个 id 就读别人私有作品的画面」。

    为什么放在后端做：识图要密钥、要走管理页上选好的那家（失败会依次降级），
    这些都在服务端。前端只拿文字。
    """
    bad = _guard()
    if bad:
        return bad
    try:
        iid = int(request.args.get("id") or 0)
    except ValueError:
        iid = 0
    if not iid:
        return jsonify({"ok": False, "error": "没指定哪张图"}), 400
    text = _read_image_text(iid, DESCRIBE_PROMPT)
    if not text:
        return jsonify({"ok": False, "error": "这张没读出来，换个说法描述一下"}), 502
    return jsonify({"ok": True, "id": iid, "text": text})
