"""切换模型时实测「这个 (provider, model) 到底能不能读图」。

为什么不看配置标记：`deepseek` 的 provider 开关是 Vision=True，但它家
`deepseek-v4-pro` 实测会回「无法读取这张图片」——**同一个 provider 的不同型号
能力不同**；而中转站 `cx_a1b2c3d4` 的开关是 False，可是它到底转发的是什么，
配置里根本看不出来。唯一可靠的办法是真发一张图让它读。

2026-12-02 现场实测（state/probe_vision_chain.py，同一张图）：
  deepseek / deepseek-flash       0.6s  正确读出「音量 我笑得好大声」   → 能
  deepseek / deepseek-v4-pro      1.5s  「无法读取这张图片」            → 不能
  cx_a1b2c3d4 / hy4flash        13.1s  HTTP 503 capacity_full          → 当下不可用
  cx_a1b2c3d4 / deepseek-v4.1-flash     HTTP 401 not available with a VPN → 不可用

判定用固定串「4271」：图是我们自己画的，模型猜不出来，比让它自由描述可靠。
比对前先去掉空格和标点，防止它读成「4 2 7 1」漏判。
"""

import json
import os
import threading
import time

from app.core.config.paths import DATA_DIR
from app.integrations import vision as V

PROBE_TOKEN = "4271"
PROBE_TEXT = "橘子 " + PROBE_TOKEN
PROBE_PROMPT = "逐字读出图中所有文字，只输出文字本身，不要解释。"

SAMPLE_PATH = os.path.join(DATA_DIR, "probe_vision_sample.png")
CACHE_PATH = os.path.join(DATA_DIR, "model_vision_probe.json")
PROBE_TIMEOUT = 30.0

_LOCK = threading.Lock()


def _font(size):
    """挑一个能画中文的系统字体；找不到就退回 PIL 内置（英文数字仍可读）。"""
    for path in (
        r"C:\Windows\Fonts\msyh.ttc",          # 微软雅黑（中文）
        r"C:\Windows\Fonts\simhei.ttf",        # 黑体
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            from PIL import ImageFont
            return ImageFont.truetype(path, size)
        except Exception:                      # noqa: BLE001
            continue
    from PIL import ImageFont
    return ImageFont.load_default()


def sample_image(force=False):
    """生成（或复用）探测样本图，返回绝对路径。

    图很小（240×120、纯白底黑字），识图请求的图片 token 只有几十个。
    """
    if not force and os.path.exists(SAMPLE_PATH):
        return SAMPLE_PATH
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (240, 120), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([2, 2, 237, 117], outline="black", width=2)
    draw.text((20, 32), PROBE_TEXT, fill="black", font=_font(48))
    os.makedirs(os.path.dirname(SAMPLE_PATH), exist_ok=True)
    img.save(SAMPLE_PATH, "PNG", optimize=True)
    return SAMPLE_PATH


def _squash(text):
    """只留字母数字：模型把「4271」读成「4 2 7 1」也能命中。"""
    return "".join(ch for ch in (text or "") if ch.isalnum())


def _classify(exc):
    """失败分三类——「不支持」和「当下不可用」是两件事，别混。"""
    msg = str(exc)
    low = msg.lower()
    for code in ("401", "403", "429", "500", "502", "503", "504"):
        if code in msg:
            return "unavailable", "HTTP %s" % code
    if "timeout" in low or "timed out" in low:
        return "unavailable", "超时"
    if "capacity" in low or "占满" in msg:
        return "unavailable", "服务端容量满"
    if "vpn" in low:
        return "unavailable", "中转站拒绝（VPN 检测）"
    return "unavailable", msg[:120]


def probe(provider, model, timeout=PROBE_TIMEOUT):
    """对单独一家发一张图，返回判定结果（不抛异常）。

    返回：
      {"provider","model","vision":bool,"reason","detail","elapsed","at"}

    reason 取值：
      ok            → 读出固定串，能读图
      no_image      → 模型明说「没看到图 / 不支持图片」
      wrong_token   → 回了文字但没有 4271（读不了这张图，或读得很差）
      unavailable   → HTTP 错误 / 超时，**当下不可用**，不能断定它不支持
    """
    pid = (provider or "").strip().lower()
    mdl = (model or "").strip()
    started = time.monotonic()
    result = {"provider": pid, "model": mdl, "vision": False,
              "reason": "", "detail": "", "elapsed": 0.0, "at": time.time()}

    try:
        path = sample_image()
        with open(path, "rb") as f:
            data_url = V.to_data_url(f.read())
    except Exception as e:                     # noqa: BLE001
        result.update(reason="unavailable", detail="样本图生成失败：%s" % e,
                      elapsed=round(time.monotonic() - started, 2))
        return result

    try:
        text = V._describe_one(data_url, timeout=timeout, prompt=PROBE_PROMPT,
                               provider=pid, model=mdl)
    except Exception as e:                     # noqa: BLE001  探测本身绝不抛
        reason, detail = _classify(e)
        result.update(reason=reason, detail=detail,
                      elapsed=round(time.monotonic() - started, 2))
        _save(result)
        return result

    text = (text or "").strip()
    result["elapsed"] = round(time.monotonic() - started, 2)
    if PROBE_TOKEN in _squash(text):
        result.update(vision=True, reason="ok", detail=text[:80])
    elif V.looks_like_no_image(text):
        result.update(reason="no_image", detail=text[:80])
    else:
        result.update(reason="wrong_token", detail=text[:80])
    _save(result)
    return result


def _load_cache():
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(result):
    """按 `provider:model` 记最后一次结果，供界面显示历史；写坏不影响探测。"""
    key = "%s:%s" % (result.get("provider"), result.get("model"))
    with _LOCK:
        data = _load_cache()
        data[key] = result
        try:
            os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
            tmp = CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.write("\n")
            os.replace(tmp, CACHE_PATH)
        except OSError:
            pass


def cached(provider, model):
    key = "%s:%s" % ((provider or "").strip().lower(), (model or "").strip())
    return _load_cache().get(key)


def all_cached():
    return _load_cache()
