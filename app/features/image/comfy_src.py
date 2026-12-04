"""图生图的源图准备：从会话里取图 → 缩放 → 交给 ComfyUI 当输入。

## 它解决什么

垫图工作流要一张「输入图」，而群里的图在机器人手上只有一个腾讯图床直链
（`multimedia.nt.qq.com.cn`），且**从不落盘**——识图时下载成字节、转成
data URL 喂给识图模型就丢了。所以图生图必须把那份字节再取一次、按目标
尺寸缩好、塞进 ComfyUI 的 input 目录，工作流的 LoadImage 才认得。

## 取哪张

**引用优先，没引用就退回「对方本轮自己发的那张」。** 两份都由 qq_bot 在开跑
前记进线程本地（`qq_api.bind_context` 的 `quoted_images` / `own_images`），
这里取来用。模型看不见图片地址（上下文里图只渲染成 `[图片]`），所以它只报
「第几张」——通常就一张，报 1 即那张；一条消息里配了好几张图时，2、3 按先后
往后数。

**但不退回「本会话最近的图」**（历史缓冲）。随手垫一张几轮前不相干的图，比
直接让对方重发一次麻烦得多——对方以为改的是自己那张，拿到的却是别人的。
本轮自己发的图指向是确定的，不在禁列：2026-10-04 用户拍板放开它——发张图 +
说一句「图生图」就该能跑，不该逼他再引用一遍那条消息。

## 关键取舍

- **QQ 会话只收「本轮出现的图」**（引用的，或他自己发的）：模型在群里本来
  就没有链接，让它给链接或本地路径，要么是它编的，要么是被人诱导去读服务器
  上的文件——两种都不该接。网页端没这个顾虑，直接收 http 链接和本地绝对路径。
- **缩放在这边做，不挂工作流节点**：群友的图尺寸完全不可控（可能
  4000×3000 也可能 200×200），在工作流里做动态尺寸要连 GetImageSize 加
  算尺寸的节点，远不如 Pillow 一把梭简单。
- **失败就报错，不静默降级**：取不到图时返回一句实话。绝不能悄悄改成
  文生图——用户以为改的是自己那张图，拿到的却是凭空画的一张。
"""

import io
import logging
import os
import time
import uuid

import requests

from app.config import COMFYUI_URL

log = logging.getLogger(__name__)

# 源图最长边缩到多少。太大跑得慢、吃显存（Anima 那边后面还有一段精修），
# 太小出图糊。1216 是 SDXL 档位附近、Anima 也吃得住的折中。
MAX_SIDE = 1216

# 尺寸取 8 的倍数：VAE 的下采样步长是 8，不是整数倍会被内部裁掉几个像素。
_ALIGN = 8

# 与 qq_api / image_out 同款：回环地址不该被环境变量 / 注册表里的代理劫持，
# 本机常驻 Clash 之类，一劫持就是 502。
_session = requests.Session()
_session.trust_env = False

# 「就那张」的几种写法（模型可能直接照抄说明里的字）
_LATEST = ("", "last", "最新", "最近", "这张", "第一张")


def _is_url(s):
    return s.lower().startswith(("http://", "https://"))


def _pick(spec, count):
    """在 count 张里挑一张，返回下标（0 = 被引消息里的第一张）。

    spec 填数字 n 就是第 n 张，**正序**——这里不是「倒数第几张」：源图范围
    是本轮出现的图（引用优先，否则他自己发的）圈定的一小份确定性列表，正着
    数比倒着数符合直觉。空串和「这张」一类也当第一张（工具层已挡住空串，
    这里只是兜底）。写错或越界抛 RuntimeError，消息能直接转述给用户。
    """
    if spec in _LATEST:
        return 0
    try:
        n = int(spec)
    except ValueError:
        raise RuntimeError("source_image 只能填数字（1 = 候选里的第一张图，"
                           "依次往后），不能填链接或路径，收到：" + spec)
    if n < 1 or n > count:
        raise RuntimeError("候选范围里只有 %d 张图，没有第 %d 张。" % (count, n))
    return n - 1


def resolve(spec):
    """把 source_image 参数解析成图片原始字节，返回 (字节, 来源说明)。

    QQ 会话走「本轮引用的那张图」（见模块开头的「取哪张」）；网页端收链接
    或本地路径。来源说明是给模型转述用的一句话（「引用的那张图」），免得它
    把垫了哪张说错。失败抛 RuntimeError。
    """
    from app.features.qq import api as qq_api
    from app.integrations.vision import fetch_image

    spec = str(spec or "").strip()
    target, target_id = qq_api.current_context()

    if target is not None:
        # QQ 会话：**引用优先，没引用就退回对方本轮自己发的那张**（2026-10-04
        # 用户拍板：发张图 + 说一句「图生图」就该能跑，不该逼他再引用一遍）。
        # 两份都取不到就说实话，**绝不翻历史缓冲**——「本会话最近一张」会翻出
        # 几轮前不相干的图，而本轮自己发的图指向是确定的，没这个问题。
        quoted = qq_api.current_quoted_images()
        if quoted:
            imgs = quoted
            single, many = "引用的那张图", "引用的消息里的第 %d 张图"
        else:
            imgs = qq_api.current_own_images()
            single, many = "他自己刚发的那张图", "他自己发的第 %d 张图"
        if not imgs:
            raise RuntimeError(
                "没看到能垫的图，垫不了图。让对方**引用那张图**（群里也可以把图"
                "重新发一遍）再 @ 你一次，把想要的效果说清楚。")
        idx = _pick(spec, len(imgs))
        note = single if len(imgs) == 1 else many % (idx + 1)
        return fetch_image(imgs[idx]), note

    # 网页端：链接或本地文件都收
    if _is_url(spec):
        return fetch_image(spec), "链接图片"
    if spec and os.path.isfile(spec):
        with open(spec, "rb") as f:
            return f.read(), "本地文件 " + os.path.basename(spec)
    if not spec:
        raise RuntimeError("网页端要垫图得给出源图：图片链接或本地路径。")
    raise RuntimeError("找不到这个文件：" + spec)


def _flatten(im):
    """转成 VAE 能吃的样子。有透明通道的先铺白底再合（直接转会变黑块）。"""
    from PIL import Image
    if im.mode in ("RGBA", "LA") or (im.mode == "P"
                                     and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im.convert("RGB")


def fit(raw, max_side=MAX_SIDE):
    """把源图等比缩到长边 max_side，返回 (PNG 字节, (宽, 高))。

    比例不变形；尺寸取 8 的倍数。小图也会被放大——垫图的输出分辨率就等于
    这里的尺寸，不放大等于主动出小图。失败抛 RuntimeError。
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise RuntimeError("本机没装 Pillow，缩放不了源图。")

    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im)    # 手机直出照片带方向标记
        im.load()
    except Exception as exc:
        raise RuntimeError("这张图读不出来（%s），换个格式再试。" % exc)

    w, h = im.size
    if w <= 0 or h <= 0:
        raise RuntimeError("这张图的宽高是 %dx%d，没法当源图。" % (w, h))

    scale = float(max_side) / max(w, h)
    nw = max(64, int(round(w * scale / _ALIGN)) * _ALIGN)
    nh = max(64, int(round(h * scale / _ALIGN)) * _ALIGN)
    if (nw, nh) != (w, h):
        im = im.resize((nw, nh), Image.LANCZOS)

    buf = io.BytesIO()
    _flatten(im).save(buf, "PNG")
    return buf.getvalue(), (nw, nh)


# 上传前等 ComfyUI 上线的探测间隔。上限用 `image_jobs.COMFY_WAIT_UP`
# （`.env` 可覆盖，默认 120 秒）——跟 worker 提交前那层等待是同一条线，
# 两处口径一致，不会出现「文生图在等、垫图在报错」。
_UP_GAP = 5

# 失败后重发几次。**只对连接层失败重发**：ComfyUI 被内存水位重启时，连接会在
# 请求中途被 reset，它起来之后重发一次就过了；读超时说明它卡在别的任务上，
# 重发只会再白等一个 timeout。
_ATTEMPTS = 2

# 重发前的间隔（秒）。
_RETRY_GAP = 2


def _explain(exc):
    """把 requests 的原始异常翻成一句人话。

    回执里给对方看的就是这句。原来直接把 `str(exc)` 塞进消息，群友收到的是
    `HTTPConnectionPool(host='127.0.0.1', port=8188): Max retries exceeded ...`，
    既看不懂也不知道该不该重发。
    """
    s = str(exc)
    low = s.lower()
    if "10061" in s or "refused" in low or "积极拒绝" in s:
        return "ComfyUI 没在运行（连接被拒）"
    if "timed out" in low or "timeout" in low:
        return "ComfyUI 60 秒没应答"
    if "reset" in low or "broken pipe" in low or "aborted" in low:
        return "ComfyUI 中途断开了连接"
    return type(exc).__name__ + "：" + s[:80]


def _retryable(exc):
    """连接层失败才值得重发；超时重发是白等。"""
    s = str(exc).lower()
    return ("10061" in s or "refused" in s or "积极拒绝" in s
            or "reset" in s or "broken pipe" in s or "aborted" in s
            or "disconnected" in s)


def upload(raw, suffix=".png", wait=True):
    """把图片字节送进 ComfyUI 的 input 目录，返回它在那边认得的名字。

    `/upload/image` 是 ComfyUI 自带接口（实测返回 {"name","subfolder",...}），
    工作流的 LoadImage 就认这个名字。失败抛 RuntimeError。

    **wait=True 时先等 ComfyUI 上线再传**（2026-10-31）。这条路是给「调用方
    自己就要拿文件名、后面紧接着要拼工作流」的场景兜底的。

    **正常生图不走 wait=True**：垫图的源图现在跟着任务进队列，由 worker 等到
    ComfyUI 上线后才调这里（见 `image_jobs._upload_i2i`，传 `wait=False`）。
    原来在 `generate_image` 里（入队**之前**）同步上传，够不着 worker 那层
    `wait_comfy_up`，于是 ComfyUI 一进重启窗口，文生图安静地等、垫图却当场
    报「源图传不进」——同一台机器两种口径。
    """
    if wait:
        from app.features.image import jobs as image_jobs

        limit = image_jobs.COMFY_WAIT_UP
        if not image_jobs.wait_comfy_up(limit=limit, gap=_UP_GAP):
            log.warning("源图上传前等了 %.0f 秒，ComfyUI 仍没上线（%s）",
                        limit, COMFYUI_URL)
            raise RuntimeError(
                "源图没能传进 ComfyUI——它正在重启，等了 %.0f 秒还没起来。"
                "过一两分钟把这张图再发一次就行。" % limit)

    name = "i2isrc_" + uuid.uuid4().hex[:10] + suffix
    url = COMFYUI_URL.rstrip("/") + "/upload/image"
    info, last = None, None
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            resp = _session.post(url,
                                 files={"image": (name, raw, "image/png")},
                                 data={"overwrite": "true"}, timeout=60)
            resp.raise_for_status()
            info = resp.json()
            break
        except Exception as exc:
            last = exc
            log.warning("源图上传失败（第 %d/%d 次，%s）：%s: %s",
                        attempt, _ATTEMPTS, url, type(exc).__name__, exc)
            if attempt >= _ATTEMPTS or not _retryable(exc):
                raise RuntimeError("源图没能传进 ComfyUI：%s。"
                                   "稍后把这张图再发一次就行。" % _explain(exc))
            time.sleep(_RETRY_GAP)

    if info is None:        # 理论上到不了；失败分支已经在循环里 raise 了
        raise RuntimeError("源图没能传进 ComfyUI：%s。"
                           "稍后把这张图再发一次就行。" % _explain(last))

    got = str(info.get("name") or name)
    sub = str(info.get("subfolder") or "")
    return (sub + "/" + got) if sub else got
