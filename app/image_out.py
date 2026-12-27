"""对外发图前的一道处理：ComfyUI 原图带着完整工作流，发出去等于公开配方。

## 它解决什么

ComfyUI 会往 PNG 的 tEXt 块里塞一份工作流 JSON（`prompt` 键，实测约 2.5 KB）。
对方把图存下来拖进 ComfyUI，整条工作流（底模、lora、采样参数、提示词）就
还原出来了。QQ 群里发图是给外人看的，这份配方不该跟着走。

## 做法

发送前把图重新编码：默认 JPEG（元数据自然留不住，顺带把体积压到原图的
1/7 左右，实测 1.19 MB → 0.18 MB）；管理页可以把某个会话切成 PNG——PNG
用无损重编码 + 显式传一个空 `PngInfo`，像素与原图逐点一致，只有那块 tEXt
没了。**ComfyUI output 目录里的原图一个字节都不动**，自己复现、调试照旧。

## PNG 有条体积上限（2026-10-26 实测，两轮逼出来的）

QQ 的 highway 上传收不下大文件，超了在 `offset=0` 就硬拒：
`error_code=323 (cmdId=1003 chunk=1048576/…)`，协议端直接报发送失败、
图根本到不了对方。实测边界（同一张 56.6 MP 的图降采样出来的 PNG，
单位 MiB）：

| 文件 | 结果 |
|---|---|
| 27.21 / 27.64 / 28.73 | 发得出去（上传约 12~13 秒） |
| 31.13 / 31.88 | 发得出去（13.5 秒） |
| 32.03 / 33.74 / 40.10 | `error_code=323`，秒失败 |

31.88 过、32.03 挂——**真实上限就是 32 MiB**（33,554,432 字节），
卡得非常准。代码里留到 **30 MiB** 当安全线（`PNG_MAX_SEND_BYTES`）。

**这不是尺寸问题**：一张 6144×9216 的纯白 PNG 只有 0.18 MB，照样发得出去。
纯粹是体积。

**所以四档从 4× 改成了 3×**：4× 出 6144×9216，PNG 40~46 MB，注定发不出去；
3× 出 4608×6912，PNG 实测 27.2~27.5 MiB，稳稳在线内。png 这条路编码完
仍要量一下体积，超了就地降 JPEG——绝不能让图卡死在这一步
（见 `prepare_for_send`）。

## 关键取舍

- **两种格式都必须是「另存一份」**：png 也不是把原图直接发出去，宁可多一次
  编码也不能让原图带上外发路径（原图要留着自己用）。
- **转不出来就回落**：任何一步失败都退化成 ComfyUI 的原图 URL。宁可
  带着元数据发出去，也不能让图卡在这一步发不出来。
- **产物放系统 temp**：一次性文件不往项目目录里堆。每次写入顺手清掉
  一小时前的旧产物——NapCat 读文件是异步的，删早了会发不出去。
- **带 alpha 的先铺白底**：PNG 有透明通道时直接 convert("RGB") 会把透明
  区压成黑色，看着像坏图。这条只对 JPEG 那条路成立——png 是无损保留 alpha 的。
- **png 太大会自动降 jpg**：QQ 上传有 32 MiB 的硬上限（实测数据见上），
  超了就是 `error_code=323`、图根本到不了对方。宁可换格式也不能让图发不出去。
"""

import io
import logging
import os
import tempfile
import threading
import time
import uuid
from urllib.parse import quote

import requests

from app.config import COMFYUI_URL

log = logging.getLogger("image_out")

# 92 是肉眼与 PNG 几乎无差的位置（实测 920×1232 只要 0.18 MB）。
JPEG_QUALITY = 92

# PNG 重编码的压缩级别。
#
# 原来传的是 `optimize=True`，那等于让 zlib 用 9 级 + 逐个试 filter：小图上
# 看不出代价，图一大就离谱。2026-10-26 实测（同一批图，只换这一个参数）：
#
# | 尺寸 | optimize=True | compress_level=6 |
# |---|---|---|
# | 1536×2304（3.5 MP） | 3.82s / 2.69 MB | 0.43s / 2.90 MB |
# | 3072×4608（14 MP） | 21.2s / 8.68 MB | 1.98s / 9.48 MB |
# | 6144×9216（56.6 MP） | **64.1s** / 40.10 MB | **7.1s** / 43.01 MB |
#
# 57 秒换 3 MB 不值——尤其 56 MP 那张反正超过上传上限、最后要降 jpg（见下）。
# 6 是 Pillow 对 PNG 的默认级别，无损性不受影响（级别只决定压缩率）。
PNG_COMPRESS_LEVEL = 6

# 发得出去的 PNG 体积上限。
#
# QQ 的 highway 上传超过某个体积在 offset=0 就硬拒（`error_code=323`），
# 2026-10-26 拿同一张图降采样成不同尺寸逼了两轮（单位 MiB）：
#   27.21 / 27.64 / 28.73 / 31.13 / 31.88 → 过（上传 12~13.5 秒）
#   32.03 / 33.74 / 40.10               → `error_code=323`，秒失败
# 31.88 过、32.03 挂 —— 真实上限就是 **32 MiB**（33,554,432 字节），
# 卡得很准。这里取 30 MiB，留 2 MiB 余量给协议端自己的封装开销。
#
# 只影响 png：jpg 那边 31.8 MP 也只有 2 MB 出头，永远撞不到这条线。
#
# 别往上调。四档定在 3×（4608×6912，png 27.5 MiB）就是为了钻进这条线——
# 4× 是 40 MB，调高上限救不了它，只会让图必挂。
PNG_MAX_SEND_BYTES = 30 * 1024 * 1024

# 支持的对外格式。generate_image 那边的取值见 agents.image_send_format。
FORMATS = ("jpg", "png")
DEFAULT_FORMAT = "jpg"

# 产物的保留时长（秒）。NapCat 拉取 file:// 是异步的，留足余量再删。
#
# 2026-10-01 从 3600 提到 86400：用户回头引用「几小时前那张」是常事，而引用
# 机器人自己发的图时，协议端回传的就是这个 file:// 路径（见 vision.
# _local_image_path）—— 1 小时一过就取不到图了（实测 12:20 引用 11:17 那张
# Anima_00455，文件已被 _sweep 清掉）。24 小时按每天 ~100 张、单张 1~3MB 算，
# 稳态也就几百 MB，_sweep 照旧按时间清。
KEEP_SECONDS = 86400


# 与 qq_api 同款：回环地址不该被环境变量 / 注册表里的代理劫持——本机常驻
# Clash 之类，一劫持就变成 502。
_session = requests.Session()
_session.trust_env = False


def _fallback(filename):
    """原来的行为：把 ComfyUI 的原图 URL 交给协议端，由它自己去拉。"""
    return COMFYUI_URL.rstrip("/") + "/view?filename=" + quote(str(filename))


def _out_dir():
    d = os.path.join(tempfile.gettempdir(), "wb_qq_img")
    os.makedirs(d, exist_ok=True)
    return d


def _sweep(d):
    """清掉过期的旧产物。删不掉的（正被读）跳过就是。

    ⚠️ **同步版只给测试和显式调用用**；发图链路上一律走 `_sweep_async`。
    原因见下面那条注释——`os.remove` 在 Windows 上是可能无限阻塞的。
    """
    cutoff = time.time() - KEEP_SECONDS
    try:
        names = os.listdir(d)
    except OSError:
        return
    for name in names:
        fp = os.path.join(d, name)
        try:
            if os.path.getmtime(fp) < cutoff:
                os.remove(fp)
        except OSError:
            pass


# 清扫间隔（秒）。KEEP_SECONDS 是 24 小时，六小时扫一次绰绰有余。
SWEEP_MIN_INTERVAL = 21600
_sweep_lock = threading.Lock()
_sweep_last_start = 0.0
_sweep_thread = None


def _sweep_async(d):
    """后台清扫旧产物，**绝不阻塞发图主链路**。

    2026-11-11 抓到一次真实的 3 天卡死：image-worker 线程停在
    `prepare_for_send → _sweep → os.remove` 上（py-spy 堆栈），Windows 的
    DeleteFileW 被某个仍握着句柄的读取方卡住后一直不返回。worker 是全局
    唯一的串行线程，它一停，后面所有生图任务全堵在队列里，而状态栏还照着
    `_running` 报「正在画 1 张、排队 2 张」——用户看到的就是「队列里压根
    没有那俩张」。

    清理本来就是「顺手做最好、做不成也不影响」的活，不该和出图共用一条
    生死线：扔到 daemon 线程里，卡住也只卡它自己。两道闸：
    - 时间窗（6 小时）：正常情况不必每次发图都扫一遍目录；
    - 上一个清扫线程还活着就直接跳过：万一它真卡死了，也不会一小时堆一个
      僵尸线程出来（最多留一个 daemon 线程，不占发图链路）。

    注意：`sitecustomize` 会把 `os.remove` 包一层（临时目录走原生删除），
    但这层包装不提供超时——所以「加 timeout」这条路在这里走不通，只能隔离。
    """
    global _sweep_last_start, _sweep_thread
    with _sweep_lock:
        now = time.time()
        if now - _sweep_last_start < SWEEP_MIN_INTERVAL:
            return
        if _sweep_thread is not None and _sweep_thread.is_alive():
            return
        _sweep_last_start = now

        def _run():
            try:
                _sweep(d)
            except Exception:
                log.exception("后台清扫临时发图目录失败 %s", d)

        _sweep_thread = threading.Thread(target=_run, daemon=True,
                                         name="img-temp-sweep")
        _sweep_thread.start()


def _flatten(im):
    """转成 JPEG 能吃的 RGB。有透明通道的先铺白底再合。"""
    from PIL import Image
    if im.mode in ("RGBA", "LA") or (im.mode == "P"
                                     and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im.convert("RGB")


def prepare_for_send(filename, fmt=DEFAULT_FORMAT):
    """把一张 ComfyUI 输出图转成可对外发送的图（fmt = "jpg" 或 "png"）。

    两种格式都会甩掉 ComfyUI 塞进 PNG tEXt 块里的工作流 JSON：jpg 靠重编码，
    png 靠显式传一个空 PngInfo（像素无损）。发的都是 temp 里的副本，ComfyUI
    output 里的原图一个字节都不动。

    **png 太大时自动降 jpg**：QQ 上传有 30 MiB 左右的硬上限（实测见
    PNG_MAX_SEND_BYTES），56.6 MP 的 png 是 40 MB，硬发只会换来
    `error_code=323`。返回值的扩展名因此**不一定**等于传进来的 fmt——
    调用方要按返回路径来发，别自己拼扩展名。

    成功返回本地文件路径（协议端用 file:// 读它，见 qq_api.image_segment）；
    任何一步失败都返回 ComfyUI 的原图 URL，保证图照样发得出去。
    """
    if fmt not in FORMATS:
        fmt = DEFAULT_FORMAT
    try:
        from PIL import Image

        resp = _session.get(COMFYUI_URL.rstrip("/") + "/view",
                            params={"filename": str(filename)}, timeout=30)
        resp.raise_for_status()
        im = Image.open(io.BytesIO(resp.content))
        im.load()

        d = _out_dir()
        _sweep_async(d)              # 后台清，别拿 os.remove 赌发图主链路
        stem = os.path.splitext(os.path.basename(str(filename)))[0] or "img"
        dst = os.path.join(d, "%s_%s.%s" % (stem, uuid.uuid4().hex[:8], fmt))
        if fmt == "png":
            from PIL import PngImagePlugin
            # 空 PngInfo = 一个 tEXt 都不写。不传它的话 Pillow 会沿用
            # 打开时读到的那些块，工作流就跟着出去了。
            im.save(dst, "PNG", pnginfo=PngImagePlugin.PngInfo(),
                    compress_level=PNG_COMPRESS_LEVEL)
            size = os.path.getsize(dst)
            if size > PNG_MAX_SEND_BYTES:
                # 先编码再判断，不是先按像素数猜：压缩率和画面内容强相关
                # （大片纯色的 56 MP 可能只有几 MB），猜错了要么白降画质、
                # 要么发出一个必然 323 的文件。多花那 7 秒换确定性。
                log.warning("png 产物 %.1f MB 超过上传上限 %.0f MB，改发 jpg：%s",
                            size / 1048576.0, PNG_MAX_SEND_BYTES / 1048576.0,
                            filename)
                os.remove(dst)
                dst = os.path.splitext(dst)[0] + ".jpg"
                _flatten(im).save(dst, "JPEG", quality=JPEG_QUALITY,
                                  optimize=True)
        else:
            _flatten(im).save(dst, "JPEG", quality=JPEG_QUALITY, optimize=True)
        return dst
    except Exception as exc:
        log.warning("转 %s 失败，按原图发出 %s：%s", fmt, filename, exc)
        return _fallback(filename)


def save_bytes(data, ext=DEFAULT_FORMAT, stem="img"):
    """把一段字节（如 NAI 返回的 PNG）写到 temp，返回本地路径。

    与 prepare_for_send 同目录、同过期清理——NapCat 拉取 file:// 是异步的，
    删早了会发不出去。返回的路径可直接交给 qq_api.send_image。
    """
    d = _out_dir()
    _sweep_async(d)              # 同上：NAI 那条也不能被清扫卡住
    dst = os.path.join(d, "%s_%s.%s" % (stem, uuid.uuid4().hex[:8], ext))
    with open(dst, "wb") as f:
        f.write(data)
    return dst


def local_size(path):
    """本地图的**实际像素尺寸**，形如 "1024×1536"；读不出来返回 ""。

    量的是 `prepare_for_send` 的产物，也就是对方真正收到的那张——工作流里的
    EmptyLatentImage 只是中间尺寸，后面还有 LatentUpscaleBy，拿它当「分辨率」
    会说小一截。

    失败一律返回空串：这行字只是给图加的附注，读不出来就不写这一项，绝不能
    因为它把图卡在这一步。path 是回落用的 ComfyUI URL 时也走这条路。
    """
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        return "%d×%d" % (w, h)
    except Exception:
        return ""
