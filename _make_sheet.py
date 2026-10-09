# -*- coding: utf-8 -*-
"""把两轮四渠道的对比图拼成一张 contact sheet（2 行 = 2 个种子，4 列 = 4 渠道）。"""
import os
from PIL import Image, ImageDraw, ImageFont

OUT = r"D:\AI\ComfyUI\output"
DEST = os.path.join(OUT, "_channel_compare.png")

CH = [("anima_realskin_reality", "默认 · realskin→reality"),
      ("anima_anime2",           "anima_anime2 · reality→realskin"),
      ("anima_harem_reality",    "anima_harem_reality · harem→reality"),
      ("anima_realskin",         "anima_realskin · realskin→realskin")]
ROWS = [("seed\n20260930", ["Anima_00116_.png", "Anima_00117_.png",
                            "Anima_00118_.png", "Anima_00119_.png"]),
        ("seed\n777",      ["Anima_00121_.png", "Anima_00122_.png",
                            "Anima_00123_.png", "Anima_00124_.png"])]

CELL_H = 430          # 每张图统一高度
PAD = 12
LABEL_H = 34
ROW_LABEL_W = 152
BG = (24, 24, 28)
FG = (238, 238, 242)
ACCENT = (255, 196, 92)

FONT_PATHS = [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf",
              r"C:\Windows\Fonts\arial.ttf"]


def font(size):
    for p in FONT_PATHS:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


def fit(im, h):
    w = max(1, round(im.width * h / im.height))
    return im.resize((w, h), Image.LANCZOS)


cells = []
for _, files in ROWS:
    row = []
    for f in files:
        p = os.path.join(OUT, f)
        row.append(fit(Image.open(p).convert("RGB"), CELL_H) if os.path.exists(p) else None)
    cells.append(row)

col_w = [max([(c.width if c else CELL_H) for c in col] + [120]) for col in zip(*cells)]
W = ROW_LABEL_W + sum(col_w) + PAD * (len(col_w) + 1)
H = LABEL_H + len(ROWS) * (CELL_H + LABEL_H + PAD) + PAD

sheet = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(sheet)
f_hdr, f_small = font(19), font(16)

x = ROW_LABEL_W + PAD
for i, (name, desc) in enumerate(CH):
    d.text((x, 8), name, font=f_hdr, fill=ACCENT)
    d.text((x, 30), desc, font=f_small, fill=(150, 150, 160))
    x += col_w[i] + PAD

y = LABEL_H + PAD
for (rlabel, _), row in zip(ROWS, cells):
    d.multiline_text((10, y + CELL_H // 2 - 22), rlabel, font=f_hdr,
                     fill=FG, spacing=6)
    x = ROW_LABEL_W + PAD
    for i, im in enumerate(row):
        if im is not None:
            sheet.paste(im, (x, y))
        x += col_w[i] + PAD
    y += CELL_H + LABEL_H + PAD

sheet.save(DEST)
print("已写出:", DEST, sheet.size)
