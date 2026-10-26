"""mutation check：确认 `Hd3PixelUpscaleTest` 真抓得住回归。

每条把关键处**故意改坏**，跑一遍 `tests.test_image_channels`，期望它变红。
存活（仍然绿）= 那条测试没真正咬住。

    python _mutcheck_hd3.py
"""

import json
import os
import subprocess
import sys

PY = sys.executable
SKILLS = "skills"
TESTS = ["tests.test_image_channels"]

WF = "skills/hd_3_clear/workflow.json"
WF2 = "skills/hd_2_clear/workflow.json"
CFG = "app/config.py"
GEN = "app/tools/normal/generate_image.py"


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
    del wf["31"]
    wf["23"]["inputs"]["images"] = ["3", 0]


def m_2x_model(wf):
    wf["30"]["inputs"]["model_name"] = "2x_Ani4Kv2_G6i2_Compact_107500.pth"


def m_save_bypasses(wf):
    wf["23"]["inputs"]["images"] = ["3", 0]


def m_latent_4x(wf):
    wf["18"]["inputs"]["scale_by"] = 4


def m_upscale_feeds_sampler(wf):
    wf["31"]["inputs"]["image"] = ["19", 0]


def m_add_to_hd2(wf):
    wf["30"] = {"class_type": "UpscaleModelLoader",
                "inputs": {"model_name": "4x-AnimeSharp.pth"}}
    wf["31"] = {"class_type": "ImageUpscaleWithModel",
                "inputs": {"upscale_model": ["30", 0], "image": ["3", 0]}}
    wf["23"]["inputs"]["images"] = ["31", 0]


CASES = [
    ("M1 hd_3 删掉超分节点", WF, "wf", m_no_upscale),
    ("M2 hd_3 换成 2x 模型", WF, "wf", m_2x_model),
    ("M3 SaveImage 绕过超分", WF, "wf", m_save_bypasses),
    ("M4 hd_3 latent 也放大到 4", WF, "wf", m_latent_4x),
    ("M5 超分吃错源（接成二段 KSampler）", WF, "wf", m_upscale_feeds_sampler),
    ("M6 hd_2 也塞超分节点", WF2, "wf", m_add_to_hd2),
    ("M7 hd_3 前缀超时删掉", CFG, "text",
     ("    \"hd_3_\": int(os.getenv(\"IMAGE_GEN_TIMEOUT_HD3\", \"420\")),\n", "")),
    ("M8 前缀超时改成误伤 hd_", CFG, "text",
     ("\"hd_3_\": int(os.getenv", "\"hd_\": int(os.getenv")),
    ("M9 描述里的尺寸删掉", GEN, "text", ("（6144×9216，要 3~4 分钟）", "")),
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
            print("%-40s 杀掉  %s" % (label, first[:90]))

    print("\n%d/%d 被杀，存活 %d" % (len(CASES) - survived, len(CASES), survived))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
