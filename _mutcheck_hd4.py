"""mutation check：确认 `Hd4PixelUpscaleTest` / 白名单用例真抓得住回归。

每条把关键处**故意改坏**，跑一遍 `tests.test_image_channels` +
`tests.test_image_jobs`，期望它变红。存活（仍然绿）= 那条测试没真正咬住。

    python _mutcheck_hd4.py
"""

import json
import os
import subprocess
import sys

PY = sys.executable
TESTS = ["tests.test_image_channels", "tests.test_image_jobs"]

WF4 = "skills/hd_4_clear/workflow.json"
WF3 = "skills/hd_3_clear/workflow.json"
MD4 = "skills/hd_4_clear/skill.md"
CFG = "app/config.py"
GEN = "app/tools/normal/generate_image.py"
AGENT = "agents/qq/agent.json"


def _read(p):
    return open(p, encoding="utf-8").read()


def _write(p, s):
    open(p, "w", encoding="utf-8").write(s)


def _load(p):
    return json.loads(_read(p).replace(": __SEED__", ': "__SEED__"'))


def _dump(p, wf):
    txt = json.dumps(wf, ensure_ascii=False, indent=2)
    _write(p, txt.replace(': "__SEED__"', ": __SEED__") + "\n")


def mut_wf(path, fn):
    wf = _load(path)
    fn(wf)
    _dump(path, wf)


def m_no_upscale(wf):
    for nid in ("32", "31", "30"):
        wf.pop(nid, None)
    wf["23"]["inputs"]["images"] = ["3", 0]


def m_2x_model(wf):
    wf["30"]["inputs"]["model_name"] = "2x_Ani4Kv2_G6i2_Compact_107500.pth"


def m_save_bypasses(wf):
    wf["23"]["inputs"]["images"] = ["3", 0]


def m_no_downscale(wf):
    """跳过降采样：回到 4× = 6144×9216，PNG 40 MB，QQ 上传必挂。"""
    wf["23"]["inputs"]["images"] = ["31", 0]


def m_downscale_one(wf):
    wf["32"]["inputs"]["scale_by"] = 1.0


def m_downscale_half(wf):
    wf["32"]["inputs"]["scale_by"] = 0.5


def m_latent_4x(wf):
    wf["18"]["inputs"]["scale_by"] = 4


def m_upscale_feeds_sampler(wf):
    wf["31"]["inputs"]["image"] = ["19", 0]


def m_add_upscale(wf):
    """往 `hd_3_*` 里塞超分——那档是「大图发不出去」时的退路，不许被动。"""
    wf["30"] = {"class_type": "UpscaleModelLoader",
                "inputs": {"model_name": "4x-AnimeSharp.pth"}}
    wf["31"] = {"class_type": "ImageUpscaleWithModel",
                "inputs": {"upscale_model": ["30", 0], "image": ["3", 0]}}
    wf["32"] = {"class_type": "ImageScaleBy",
                "inputs": {"image": ["31", 0],
                           "upscale_method": "lanczos", "scale_by": 0.75}}
    wf["23"]["inputs"]["images"] = ["32", 0]


CASES = [
    ("M1 hd_4 删掉超分节点", WF4, "wf", m_no_upscale),
    ("M2 hd_4 换成 2x 模型", WF4, "wf", m_2x_model),
    ("M3 hd_4 SaveImage 绕过超分", WF4, "wf", m_save_bypasses),
    ("M4 hd_4 latent 也放大到 4", WF4, "wf", m_latent_4x),
    ("M5 hd_4 超分吃错源", WF4, "wf", m_upscale_feeds_sampler),
    ("M6 hd_3 也被塞进超分（退路被污染）", WF3, "wf", m_add_upscale),
    ("M7 hd_4 跳过降采样（回到 4×）", WF4, "wf", m_no_downscale),
    ("M8 hd_4 降采样倍数改成 1.0", WF4, "wf", m_downscale_one),
    ("M9 hd_4 降采样倍数改成 0.5", WF4, "wf", m_downscale_half),
    ("M10 hd_4 前缀超时删掉", CFG, "text",
     ("    \"hd_4_\": int(os.getenv(\"IMAGE_GEN_TIMEOUT_HD4\", \"420\")),\n", "")),
    ("M11 前缀超时误伤到 hd_", CFG, "text",
     ("\"hd_4_\": int(os.getenv", "\"hd_\": int(os.getenv")),
    ("M12 描述里的尺寸改错", GEN, "text", ("4608×6912", "4608x6912")),
    ("M13 描述里还留着 4× 的尺寸", GEN, "text",
     ("hd_4_ 最大（4608×6912", "hd_4_ 最大（6144×9216")),
    ("M14 白名单删掉 hd_4_clear", AGENT, "text",
     ("    \"hd_4_clear\",\n", "")),
    ("M15 hd_4 skill.md 写成老生成脚本", MD4, "text",
     ("_make_hd4_channel.py", "_make_hd_channels.py")),
]


def run_tests():
    r = subprocess.run([PY, "_run_tests.py"] + TESTS,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def main():
    survived = 0
    for label, path, kind, payload in CASES:
        orig = _read(path)
        try:
            if kind == "wf":
                mut_wf(path, payload)
            else:
                old, new = payload
                assert old in orig, "%s：原文里找不到要替换的片段" % label
                # **全量**替换，不是只换第一处：这两个片段在文件里出现多次
                # （描述里两处提尺寸、skill.md 里正文和 bat 块各提一次脚本名），
                # 只换第一处的话测试照样绿，会误判成「测试没咬住」（2026-10-26 踩过）。
                _write(path, orig.replace(old, new))
            ok, out = run_tests()
        finally:
            _write(path, orig)
        if ok:
            survived += 1
            print("%-40s 存活 ← 测试没咬住！" % label)
        else:
            first = ""
            for line in out.splitlines():
                if line.startswith(("FAIL:", "ERROR:")):
                    first = line.strip()
                    break
            print("%-40s 杀掉  %s" % (label, first[:88]))

    print("\n%d/%d 被杀，存活 %d" % (len(CASES) - survived, len(CASES), survived))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
