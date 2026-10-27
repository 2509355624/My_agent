"""mutation check：确认 `AnimaLinesTest` 真抓得住回归。

每条把关键处**故意改坏**，跑一遍 `tests.test_image_channels` +
`tests.test_image_jobs`，期望它变红。存活（仍然绿）= 那条测试没真正咬住。

    python _mutcheck_anima_lines.py

为什么这个渠道值得单独一套
--------------------------
`anima_lines` 的接线**看起来像错的**：二段绕过整条 LoRA 链、换了一块完全不同的
底模、同一个 LoRA 还挂了两次。这些都是用户 ComfyUI 里的原样，谁「顺手修正」
一下图就变了，而且**不会报错**——只会悄悄画出另一张。所以每一处都得有测试咬住。
"""

import json
import os
import subprocess
import sys

PY = sys.executable
TESTS = ["tests.test_image_channels", "tests.test_image_jobs"]

WF = "skills/anima_lines/workflow.json"
MD = "skills/anima_lines/skill.md"
CFG = "app/config.py"
GEN = "app/tools/normal/generate_image.py"
AGENT = "agents/qq/agent.json"


def _read(p):
    return open(p, encoding="utf-8").read()


def _write(p, s):
    open(p, "w", encoding="utf-8", newline="\n").write(s)


def _load(p):
    return json.loads(_read(p).replace(": __SEED__", ': "__SEED__"'))


def _dump(p, wf):
    txt = json.dumps(wf, ensure_ascii=False, indent=2)
    _write(p, txt.replace(': "__SEED__"', ": __SEED__") + "\n")


def mut_wf(path, fn):
    wf = _load(path)
    fn(wf)
    _dump(path, wf)


# ─── 工作流变异 ───────────────────────────────────────────

def m_stage2_same_base(wf):
    """二段换成一段那块底模——那它就跟 `anima_soft` 没区别了。"""
    wf["35"]["inputs"]["unet_name"] = "miaomiaoRealskin_anima13.safetensors"


def m_stage2_into_lora_chain(wf):
    """二段接进 LoRA 链尾（看着像「修好了」，其实是另一张图）。"""
    wf["27"]["inputs"]["model"] = ["31", 0]


def m_drop_one_lora(wf):
    """少挂一个 LoRA（MODARE）：节点 29 的上游改成节点 15，链少一环。"""
    wf["29"]["inputs"]["model"] = ["15", 0]
    wf.pop("28", None)


def m_lora_strength(wf):
    """强度改歪 0.35 → 0.5。"""
    wf["16"]["inputs"]["strength_model"] = 0.5


def m_dedupe_detailer(wf):
    """把重复的 context_detailer（节点 16）去掉——「顺手去重」的典型改法。"""
    wf["15"]["inputs"]["model"] = ["5", 0]
    wf.pop("16", None)


def m_cfg_to_five(wf):
    """cfg 1 → 5（拿 anima_* 的习惯套过来，distilled 底模会崩）。"""
    wf["2"]["inputs"]["cfg"] = 5
    wf["27"]["inputs"]["cfg"] = 5


def m_scale_by(wf):
    """放大 1.2 → 1.5。"""
    wf["25"]["inputs"]["scale_by"] = 1.5


def m_prefix_added(wf):
    """正向被加上 `@kibro, ` 前缀（重导时忘了传 --prefix ""）。"""
    wf["4"]["inputs"]["text"] = "@kibro, __MULTI_PROMPTS__"


def m_save_bypasses_upscale(wf):
    """SaveImage 绕过末端 2x 超分。"""
    wf["23"]["inputs"]["images"] = ["3", 0]


def m_upscale_4x(wf):
    """末端换成 4x 模型——出图会变 4928×7360，超出预期。"""
    wf["32"]["inputs"]["model_name"] = "4x-AnimeSharp.pth"


def m_stage2_not_upscaled(wf):
    """二段直接吃一段的 latent，跳过 LatentUpscaleBy。"""
    wf["27"]["inputs"]["latent_image"] = ["2", 0]


CASES = [
    ("M1 二段换成同一块底模", WF, "wf", m_stage2_same_base),
    ("M2 二段接进 LoRA 链尾", WF, "wf", m_stage2_into_lora_chain),
    ("M3 少挂一个 LoRA", WF, "wf", m_drop_one_lora),
    ("M4 LoRA 强度改歪", WF, "wf", m_lora_strength),
    ("M5 把重复的 detailer 去重", WF, "wf", m_dedupe_detailer),
    ("M6 cfg 1 → 5", WF, "wf", m_cfg_to_five),
    ("M7 放大 1.2 → 1.5", WF, "wf", m_scale_by),
    ("M8 正向被加 @kibro 前缀", WF, "wf", m_prefix_added),
    ("M9 SaveImage 绕过超分", WF, "wf", m_save_bypasses_upscale),
    ("M10 末端换成 4x 模型", WF, "wf", m_upscale_4x),
    ("M11 二段跳过 latent 放大", WF, "wf", m_stage2_not_upscaled),
    ("M12 config 删掉 anima_lines 时限", CFG, "text",
     ('    "anima_lines": int(os.getenv("IMAGE_GEN_TIMEOUT_ANIMA_LINES", "420")),\n',
      "")),
    ("M13 config 时限压到 180", CFG, "text",
     ('"IMAGE_GEN_TIMEOUT_ANIMA_LINES", "420"', '"IMAGE_GEN_TIMEOUT_ANIMA_LINES", "180"')),
    ("M14 白名单删掉 anima_lines", AGENT, "text",
     ('    "anima_lines",\n', "")),
    ("M15 描述里的尺寸改掉", GEN, "text",
     ("2464×3680", "2464x3680")),
    ("M16 混进 _I2I_SKILLS", GEN, "text",
     ("_I2I_SKILLS = _I2I_ANIMA_SKILLS",
      '_I2I_SKILLS = _I2I_ANIMA_SKILLS + ("anima_lines",)')),
    ("M17 skill.md 漏掉二段底模", MD, "text",
     ("silvermoonmixAnimaEvolved_v2329BTurbo", "silvermoonmix")),
    ("M18 skill.md 重导命令丢了 --prefix", MD, "text",
     ('--prefix ""', "")),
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
                # **全量**替换：`2464×3680` 在工具描述里出现两处，只换第一处
                # 会误判成「测试没咬住」（2026-10-26 在 hd_4 上踩过）。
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
