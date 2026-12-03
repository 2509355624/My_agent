"""漫画工作台：给图叠水印（2026-11-21 初版 / 2026-12-02 重做）。

用户作品被搬运 → 要在图上留下自己的平台水印（如 `dy：233`），存到**独立目录**，
绝不改动 raw/ 和 final/ 里的原图。

2026-12-02 用户提的三点，这一版才算真做到：
1. **半透明 + 微凸起的白字**。原来固定是不透明白字压黑描边，看着像贴纸；
   现在文字是半透明白、下面垫一层向右下的深色投影，透明度可调（默认 0.55），
   于是白字像浮在画面上，而不像印上去的。
2. **字号可调**。原来按图宽写死 4.5%，现在滑块给 2%~10%。
3. **来源可选 raw / final**。原来只认 final/，现在底图和成品图都能加。

设计：
- 纯函数 `stamp(src, dst, marks, opacity, size, shadow)`：读源图 → 叠字 → 原子写。
- 坐标是**相对比例** 0~1（前端点哪里就传 0~1），同一套位置套到整批图都不会跑偏，
  这正是不用一张张点的原因。
- 半透明靠 RGBA 叠加实现（draw 在透明图层上再 alpha_composite），不是把 alpha
  直接写进图片——后者转成 RGB 存盘时会被拍平成不透明。
- 目标已存在就覆盖（重做水印不留旧版本）。
- Pillow 已在 requirements.txt；中文字体用系统微软雅黑，缺字体时降级到默认。
"""
import os
import tempfile

from PIL import Image, ImageDraw, ImageFont

# 中文字体候选：优先雅黑（细、清晰），再黑体。找不到就用 PIL 默认。
_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
)

# 字号 = 图宽 * 这个比例；再按字数微调，长文字不至于顶出画面。
_SIZE_RATIO = 0.045
_MIN_SIZE = 16
# 描边宽度按比例，最小 1。
_STROKE_RATIO = 0.0035


def _font(size):
    for p in _FONT_CANDIDATES:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _clamp(v, lo=0.0, hi=1.0):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, f)) if f == f else None  # NaN 也挡掉


def _atomic_save(img, dst):
    """先写同目录 .tmp 再 os.replace，避免半张图被页面读到。"""
    directory = os.path.dirname(os.path.abspath(dst)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".wm_", suffix=".png", dir=directory)
    os.close(fd)
    try:
        img.save(tmp, "PNG")
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def normalize_marks(marks):
    """清洗前端传来的 mark 列表；返回 [(text, rx, ry), ...]。

    只保留有文字、坐标合法的项，最多 8 个——防手抖点一串把画面糊满。
    坐标已在 0~1 内，不在这里换算成像素（像素换算要等知道图宽）。
    """
    out = []
    for m in (marks or []):
        if not isinstance(m, dict):
            continue
        text = str(m.get("text") or "").strip()
        if not text:
            continue
        rx, ry = _clamp(m.get("x")), _clamp(m.get("y"))
        if rx is None or ry is None:
            continue
        out.append((text[:40], rx, ry))
        if len(out) >= 8:
            break
    return out


def stamp(src, dst, marks, opacity=0.55, size=None, shadow=True):
    """把 marks 叠到 src，写到 dst（覆盖），返回实际落地的水印数。

    src 只读、不修改。marks 为空时直接复制一份到 dst（仍走原子写）。

    opacity：0~1，默认 0.55（半透明白字，能看见字又不挡住画面）
    size：字号占图宽的比例，默认 `_SIZE_RATIO`（4.5%），前端滑块给 2%~10%
    shadow：字下垫一层向右下的深色投影。这层投影就是"凸起来"的来源——
             去掉就变成平贴的透明字。
    """
    src = os.path.abspath(src)
    dst = os.path.abspath(dst)
    items = normalize_marks(marks)
    try:
        op = float(opacity)
    except (TypeError, ValueError):
        op = 0.55
    op = max(0.05, min(1.0, op)) if op == op else 0.55
    try:
        ratio = float(size) if size else _SIZE_RATIO
    except (TypeError, ValueError):
        ratio = _SIZE_RATIO
    ratio = max(0.01, min(0.12, ratio))
    alpha = int(255 * op)

    with Image.open(src) as im:
        img = im.convert("RGBA")
    w, h = img.size
    # 画在独立透明图层上再合成：直接往 RGBA 上画，alpha 会被当成覆盖像素，
    # 存成 RGB 时拍平 → 字又变成不透明的了。
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    base = max(_MIN_SIZE, int(w * ratio))
    stroke = max(1, int(w * _STROKE_RATIO))
    for text, rx, ry in items:
        fsize = max(_MIN_SIZE, int(base * min(1.0, 12.0 / max(1, len(text)))))
        font = _font(fsize)
        # 以点击点为水印**中心**，这样所见即所得，不会因为文字长度偏到一边。
        box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        tw, th = box[2] - box[0], box[3] - box[1]
        x = int(rx * w - tw / 2.0 - box[0])
        y = int(ry * h - th / 2.0 - box[1])
        x = max(0, min(x, max(0, w - tw)))
        y = max(0, min(y, max(0, h - th)))
        if shadow:
            # 投影：向右下偏移约一个字的 1/8，深色半透明。字被"顶"起来的感觉
            # 全靠这一层；不画它就是平贴的透明字。
            dx = max(1, int(fsize * 0.10))
            dy = max(1, int(fsize * 0.12))
            draw.text((x + dx, y + dy), text, font=font,
                      fill=(0, 0, 0, int(alpha * 0.55)),
                      stroke_width=stroke,
                      stroke_fill=(0, 0, 0, int(alpha * 0.45)))
        draw.text((x, y), text, font=font, fill=(255, 255, 255, alpha),
                  stroke_width=stroke, stroke_fill=(255, 255, 255, alpha))
    img = Image.alpha_composite(img, layer)
    _atomic_save(img.convert("RGB"), dst)
    return len(items)


def safe_name(text, fallback="wm"):
    """把水印文字变成能进文件名的片段：`dy：233` → `dy233`。

    只留中文/字母/数字/下划线/短横；冒号、空格、斜杠这类全去掉。
    """
    import re
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "", str(text or "")).strip("-_")
    return (s or fallback)[:24]
