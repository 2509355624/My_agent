"""静态页面入口（Blueprint）：只负责把 web/ 下的页面发出去。"""
import re
import json
import os
import logging
import base64
import ipaddress
import socket
import time
import requests
from flask import (Flask, request, jsonify, send_from_directory, send_file,
                   Response, stream_with_context, redirect, make_response)
from app.core import agents
from app.core import agents as agent_store
from app.core import cancel as cancel_mod
from app.features.image import comfy_out
from app.features.image import audit as image_audit
from app.features.image import migrate as image_migrate
from app.core import logsetup
from app.core import usage as usage_stats
from app.features.qq import bill as qq_bill
# 别名 `vision_mod` 是**必须**的：本文件里已有一个叫 `vision` 的路由函数
# （POST /api/vision，网页端「让 AI 看图」），模块名直接被它盖掉，
# 写成 `from app.integrations import vision` 会在调用处炸 AttributeError:
# 'function' object has no attribute 'default_prompt'。
from app.integrations import vision as vision_mod
from app.features.comic import routes as comic_api
from app.features.comic import moss_api
from app.features.image import routes as gen_api
from app.features.qq import friend_api
from app.features.qq import friend_site
from app.features.gallery import routes as gallery_api
from app.features.card import routes as card_api
from app.features.image import output_api
from app.features.image import outfit_api
from app.features.novel import routes as novel_api
from app.config import (AGENT_PORT, WEB_DIR, COMFYUI_URL, MODEL, DOCUMENTS_DIR,
                        PROVIDERS, OLLAMA_BASE_URL, DEFAULT_AGENT_ID,
                        ADMIN_ALLOW_REMOTE, ADMIN_ALLOW_REMOTE_LAN,
                        CONTEXT_BUDGET, IMAGE_AUDIT_PROMPT_MAX,
                        QQ_PRIVATE_ENABLE, QQ_WHITELIST_USERS,
                        VISION_PROMPT_MAX, VISION_PROVIDER, VISION_MODEL,
                        QQ_AGENT_ID, provider_vision,
                        CUSTOM_PROVIDERS_FILE, load_custom_providers,
                        COMFYUI_OUTPUT_DIR)
from app.core.config.llm import get_llm_settings, update_llm_settings
from app.core.config import llm as llm_config
from app.core.config.runtime import runtime_path
from app.core import provider_store
from app.core.skills import list_skills, load_skill
from app.core import model_catalog
from app.features.chat.agent_prompt import build_stable_prompt, sync_session_system
from app.features.chat.memory import load_history, save_history, estimate_messages
from app.features.chat.agent import run_agent_stream, parse_tool_calls, _strip_tool_blocks
from app.tools import execute_tool
from app.tools.normal.documents import list_documents, file_info, read_document, search_document

from flask import Blueprint
bp = Blueprint("pages", __name__)

@bp.route("/admin")
def admin_page():
    """agent 管理页（独立页面，不动 index.html）。"""
    return send_from_directory(WEB_DIR, "admin.html")
@bp.route("/status")
def status_page():
    """状态后台：队列 / 轮次 / ComfyUI / SnowLuma 的实时看板。"""
    return send_from_directory(WEB_DIR, "status.html")
@bp.route("/comic")
def comic_page():
    """漫画工作台（站主直连 5174 用的是这个原始页）。

    2026-11-23 上午曾改发新界面，当天用户就要求「5174 用原始网页」——
    新界面还没定性，管理侧还是原来这套顺手。`/workspace/` 仍可直达。
    """
    return send_from_directory(WEB_DIR, "comic_studio.html")
@bp.route("/comic_admin")
def comic_admin_page():
    """群友漫画台管理：独立页面，不塞在 /admin 的 QQ 机器人卡片里。

    只在 5174 开：5175 不反代这个路径，群友也拿不到 /api/comic/admin 的数据。
    """
    return send_from_directory(WEB_DIR, "comic_admin.html")
@bp.route("/comic_works")
def comic_works_page():
    """群友作品浏览：站主按账号翻群友跑的漫画 / 写真作品集（只读）。

    和 /comic_admin 同一信任边界——只在 5174 开，5175 不反代这个路径；数据
    走 /api/comic/works，那个接口还会再挡一次群友态（5175 是通配反代）。
    """
    return send_from_directory(WEB_DIR, "comic_works.html")
@bp.route("/moss")
def moss_comic_page():
    """moss 漫画台（原始页，2026-11-23 改回）。"""
    return send_from_directory(WEB_DIR, "moss_studio.html")
@bp.route("/persona")
def persona_page():
    """网页端角色扮演（2026-11-03）。

    三栏：左选角色 / 中聊天 / 右看状态。和 QQ 用同一套 `persona` 引擎，
    见 `app/persona_api.py`。
    """
    return send_from_directory(WEB_DIR, "persona.html")
@bp.route("/novel")
def novel_page():
    """小说模式：丧尸末日生存模拟（见 app/novel.py、app/novel_api.py）。

    独立的第三套页面，左边玩法列表、中间小说正文、右边纯事实状态卡；
    跟 /persona 的好感数值条没有任何关系。
    """
    return send_from_directory(WEB_DIR, "novel.html")
@bp.route("/novel_admin")
def novel_admin_page():
    """小说模式记录：站主按 QQ 翻别人写了什么（只读）。

    跟 `/comic_admin` 同一个信任边界——只在 5174 开，5175 不反代这个路径；
    接口 `/api/novel/admin/*` 还会再挡一次群友态（5175 是通配反代）。
    """
    return send_from_directory(WEB_DIR, "novel_admin.html")
@bp.route("/persona_admin")
def persona_admin_page():
    """角色扮演查看台（2026-11-03）：谁玩过、聊了什么。

    只在 5174，且 5174 不对外——公网只映射 5175 的网关。同 `admin` / `comic`
    那些管理页一个口径。
    """
    return send_from_directory(WEB_DIR, "persona_admin.html")
@bp.route("/compat")
def compat_page():
    """兼容自检（2026-11-03）。

    群友反馈「看不到输入框」，但不同手机/浏览器表现不一样。这一页把
    UA、视口实测值、各特性是否支持全列出来，让问题可以截图定位，
    不用靠猜。
    """
    return send_from_directory(WEB_DIR, "compat.html")
@bp.route("/output")
def output_page():
    """图片管理台：ComfyUI output 目录的网页资源管理器（见 app/output_api.py）。"""
    return send_from_directory(WEB_DIR, "output_manager.html")
@bp.route("/characters")
def characters_page():
    """人设卡池：QQ 角色扮演用的人设卡（见 app/persona.py）。"""
    return send_from_directory(WEB_DIR, "characters.html")

@bp.route("/gallery")
def gallery_page():
    """画廊（原始页）。

    2026-11-23 上午曾改发新界面，当天用户要求改回原始网页：「我 5174 使用
    原始的网页，不要使用新版的」。新界面仍在 `/workspace/`，要试直接去那。
    """
    return send_from_directory(WEB_DIR, "gallery.html")


# ─── 新界面（聊天优先 workspace）────────────────────────────
#
# 2026-11-23 用户拍板：旧路由直接改发新界面，旧页面文件保留不删——
# 想回退只需把下面的 redirect 换成原来那行 send_from_directory。
# 新界面是单页 App（chat.html 里用页面栈切子页），所以这里只发一个壳，
# 具体是画廊还是漫画由界面内部决定，路由层不再区分。

WORKSPACE_DIR = os.path.join(WEB_DIR, "workspace")


@bp.route("/workspace")
def workspace_page():
    """新界面入口（无尾斜杠）：302 到带斜杠的地址再发页面。

    页面里写成相对路径 `css/tokens.css`。若停在 `/workspace`，浏览器会把它
    解析成 `/css/tokens.css`——撞上 5174 把 web/ 当静态根的设置（那是别的
    css），样式和脚本全 404。所以入口统一带斜杠。
    """
    return redirect("/workspace/")


@bp.route("/workspace/")
def workspace_index():
    """新界面壳体。登录页在 /workspace/index.html。

    **强刷**（2026-12-03 用户：「加一个强刷，现在依旧加载缓慢」）：带 `?hb=…`
    进来时，把壳子里所有 `?v=…` 换成 `?v=hb<那个值>`。静态资源是按版本号
    做一年 immutable 的，版本号一变就是全新的 URL —— 浏览器和 Cloudflare
    都不会再拿旧副本，等于一次性重下整套前端，用来判断「到底是缓存旧了
    还是线路本来就慢」。不加 `hb` 时还是原来的直发，一分钱开销都不多。
    """
    hb = re.sub(r"[^0-9a-zA-Z]", "", (request.args.get("hb") or ""))[:24]
    if not hb:
        return send_from_directory(WORKSPACE_DIR, "chat.html")
    try:
        with open(os.path.join(WORKSPACE_DIR, "chat.html"), "rb") as f:
            html = f.read().decode("utf-8")
    except OSError:
        return send_from_directory(WORKSPACE_DIR, "chat.html")
    html = re.sub(r"\?v=[0-9a-zA-Z]+", "?v=hb" + hb, html)
    resp = make_response(html)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache, no-store"
    return resp


@bp.route("/workspace/<path:sub>")
def workspace_asset(sub):
    """workspace 下的静态资源（css/、js/）。

    5174 的 static_folder 指向 web/，本来能直接取到这些文件；这条路由是为了
    让路径口径和 5175 一致（那边没有静态服务，必须显式发），也顺手挡掉路径穿越。

    **带 `?v=` 的给一年 immutable（2026-12-03）**：工作台壳子是 30 个 CSS/JS，
    原来每个响应都是 `no-cache`，进一次工作台就要跟服务器逐个协商一遍。
    隧道上单次往返 1.3 秒、6 并发，光这一圈就 5~9 秒白屏——这是「卡在同一个
    地方」的主因之一。页面里的引用本来就都带版本号（`gallery.js?v=20261127d`
    这种），改文件就改版本号，所以带 `v` 的可以放心长缓存。没带 `v` 的（手敲
    地址、老页面）只给 60 秒，避免拿旧文件。
    """
    ver = request.args.get("v")
    resp = send_from_directory(WORKSPACE_DIR, sub,
                               max_age=31536000 if ver else 60)
    if ver:
        # 过登录态的私有资源：浏览器可以存，中间的公共代理不能存。
        # `public` 是 send_file 默认给的，不清掉会变成 public+private 自相矛盾。
        resp.cache_control.public = False
        resp.cache_control.private = True
        resp.cache_control.immutable = True
    return resp

