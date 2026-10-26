"""mutation check：确认「png 超限自动降 jpg」那几条用例真抓得住回归。

每条把 `app/image_out.py` 的关键处**故意改坏**，跑一遍 `tests.test_image_out`，
期望它变红。存活（仍然绿）= 那条测试没真正咬住。

    python _mutcheck_png_limit.py

背景（2026-10-26 实测）：QQ 的 highway 上传超过 **32 MiB** 会在 offset=0
硬拒（`error_code=323`：31.88 MiB 过、32.03 MiB 挂）。四档已经为这条线从
4× 降到 3×（4608×6912，PNG 27 MB）。这条分支存在的唯一理由就是
「别让图发不出去」，所以它必须被测试咬死。
"""

import subprocess
import sys

PY = sys.executable
TESTS = ["tests.test_image_out"]
SRC = "app/image_out.py"

# png 分支现在长这样（见 prepare_for_send）
PNG_SAVE = """            im.save(dst, "PNG", pnginfo=PngImagePlugin.PngInfo(),
                    compress_level=PNG_COMPRESS_LEVEL)"""


def m_optimize_back(src):
    """退回 `optimize=True`：56 MP 上白烧 57 秒。"""
    return src.replace(PNG_SAVE,
                       """            im.save(dst, "PNG", pnginfo=PngImagePlugin.PngInfo(),
                    optimize=True)""")


def m_no_size_check(src):
    """去掉体积判断：40 MB 的 png 直接交给协议端，换来 error_code=323。"""
    return src.replace("            size = os.path.getsize(dst)\n"
                       "            if size > PNG_MAX_SEND_BYTES:",
                       "            size = os.path.getsize(dst)\n"
                       "            if False:")


def m_keep_oversized(src):
    """降级时忘了删那个超限的 png：temp 里留一堆没人读的 40 MB 文件。"""
    return src.replace("                os.remove(dst)\n"
                       "                dst = os.path.splitext(dst)[0] + \".jpg\"",
                       "                dst = os.path.splitext(dst)[0] + \".jpg\"")


def m_keep_png_ext(src):
    """换了 jpg 内容却留着 .png 扩展名：协议端按扩展名认格式，会当成坏图。"""
    return src.replace("                dst = os.path.splitext(dst)[0] + \".jpg\"",
                       "                dst = os.path.splitext(dst)[0] + \".png\"")


def m_limit_too_high(src):
    """把上限调到 40 MiB（比实测的 QQ 硬线还高）：等于关掉这条保护。"""
    return src.replace("PNG_MAX_SEND_BYTES = 30 * 1024 * 1024",
                       "PNG_MAX_SEND_BYTES = 40 * 1024 * 1024")


def m_limit_too_low(src):
    """上限压到 1 MiB：三档 2.9 MB 的 png 也会被降级，等于永远发不出 png。"""
    return src.replace("PNG_MAX_SEND_BYTES = 30 * 1024 * 1024",
                       "PNG_MAX_SEND_BYTES = 1 * 1024 * 1024")


def m_fallback_writes_png(src):
    """降级后文件名叫 .jpg、内容还是 png：协议端按扩展名认格式，会当坏图。"""
    return src.replace("                _flatten(im).save(dst, \"JPEG\", quality=JPEG_QUALITY,\n"
                       "                                  optimize=True)",
                       "                im.save(dst, \"PNG\",\n"
                       "                        pnginfo=PngImagePlugin.PngInfo() if False else None)")


def m_fallback_skips_flatten(src):
    """降级没走 `_flatten`：带 alpha 的图直接存 JPEG 会抛，整张图卡住。"""
    return src.replace("                _flatten(im).save(dst, \"JPEG\", quality=JPEG_QUALITY,\n"
                       "                                  optimize=True)",
                       "                im.save(dst, \"JPEG\", quality=JPEG_QUALITY,\n"
                       "                        optimize=True)")


CASES = [
    ("M1 png 退回 optimize=True", m_optimize_back),
    ("M2 去掉体积判断", m_no_size_check),
    ("M3 降级不删超限文件", m_keep_oversized),
    ("M4 降级后仍叫 .png", m_keep_png_ext),
    ("M5 上限调到 40 MiB", m_limit_too_high),
    ("M6 上限压到 1 MiB", m_limit_too_low),
    ("M7 降级写成 png 内容", m_fallback_writes_png),
    ("M8 降级不走 _flatten", m_fallback_skips_flatten),
]


def run_tests():
    r = subprocess.run([PY, "_run_tests.py"] + TESTS,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def main():
    orig = open(SRC, encoding="utf-8").read()
    survived = 0
    try:
        for label, fn in CASES:
            mutated = fn(orig)
            if mutated == orig:
                print("%-34s 跳过 ← 变异没生效（片段对不上原文）" % label)
                survived += 1
                continue
            open(SRC, "w", encoding="utf-8").write(mutated)
            ok, out = run_tests()
            open(SRC, "w", encoding="utf-8").write(orig)
            if ok:
                survived += 1
                print("%-34s 存活 ← 测试没咬住！" % label)
            else:
                first = ""
                for line in out.splitlines():
                    if line.startswith(("FAIL:", "ERROR:")):
                        first = line.strip()
                        break
                print("%-34s 杀掉  %s" % (label, first[:80]))
    finally:
        open(SRC, "w", encoding="utf-8").write(orig)

    print("\n%d/%d 被杀，存活 %d" % (len(CASES) - survived, len(CASES), survived))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
