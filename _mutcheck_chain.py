"""mutation check：确认「公共降级链」那几条用例真抓得住回归。

每条把关键处**故意改坏**，跑一遍 `tests.test_llm_chain`，期望它变红。
存活（仍然绿）= 那条测试没真正咬住。

    python _mutcheck_chain.py

背景（2026-10-29 用户拍板）：hfapi 网关（`deepseek-v4.1-flash`）做降级链
第一优先级；火山 volc 与超算 scnet/scnet2 两家**没 token 了**，从公共链摘掉
（「我说的是公共的部分哈」——用户私有渠道那条链不动）。
2026-11-16 用户再指定顺序：① 中转站 hfapi ② DeepSeek 官方 ③ 小米 MiMo；
本文件里所有硬编码的链片段已同步，否则变异会因「片段对不上原文」静默跳过。

**为什么这类回归值得专门守**：把一家没额度的 provider 写回链头不会有任何
报错——后面还有兜底，功能看着正常，只是每次请求先白撞一次 429，而 429 会被
拉黑一整天，日志里天天刷同一行。人眼很难发现，只能靠测试。

⚠️ 链的内容有**两个来源**：`app/config.py` 的默认值，和 `.env` 里那条显式
`LLM_FALLBACK_CHAIN`（优先级更高）。所以改链的变异必须打在 `.env` 上，
打在 config.py 上是**测不到**的（会被 .env 覆盖）。下面 M1~M3、M7 就是为此
专门打在 .env 上。
"""

import subprocess
import sys

PY = sys.executable
TESTS = ["tests.test_llm_chain"]

CONFIG = "app/config.py"
LLM = "app/llm.py"
ENV = ".env"

# .env 里那条链（改链的变异都打在这里）
# 2026-11-16 顺序：hfapi 中转站 → DeepSeek 官方 → 小米 MiMo
ENV_CHAIN = ("LLM_FALLBACK_CHAIN=hfapi:deepseek-v4.1-flash,"
             "deepseek:deepseek-flash,mimo:mimo-v2.6-flash")


def m_env_head_back_to_volc(files):
    """链头换回火山：每次请求先白撞一次 429，然后才轮到 hfapi。"""
    files[ENV] = files[ENV].replace(
        "hfapi:deepseek-v4.1-flash,deepseek",
        "volc:deepseek-v4-flash-ga-260731,deepseek")


def m_env_scnet_back(files):
    """超算塞回链尾：看着有兜底，实际是永远 429 的死项。"""
    files[ENV] = files[ENV].replace(
        "deepseek:deepseek-flash,mimo:mimo-v2.6-flash",
        "deepseek:deepseek-flash,mimo:mimo-v2.6-flash,scnet,scnet2")


def m_env_only_hfapi(files):
    """链只剩一项：等于把降级关了（hfapi 一挂整条断）。"""
    files[ENV] = files[ENV].replace(ENV_CHAIN,
                                    "LLM_FALLBACK_CHAIN=hfapi:deepseek-v4.1-flash")


def m_env_head_wrong_model(files):
    """链头模型名少个 .1：parse_chain 照收，但请求 400，第一优先级形同虚设。"""
    files[ENV] = files[ENV].replace(
        "hfapi:deepseek-v4.1-flash,deepseek",
        "hfapi:deepseek-v4-flash,deepseek")


def m_drop_provider(files):
    """PROVIDERS 里没有 hfapi：parse_chain 直接把它丢掉，链头变成 deepseek。"""
    files[CONFIG] = files[CONFIG].replace('    "hfapi": {',
                                          '    "hfapi_disabled": {')


def m_vision_false(files):
    """把 hfapi 标成不可读图：带图请求白跑一道识图预处理（实测它能读）。"""
    files[CONFIG] = files[CONFIG].replace(
        '        "needs_key": False,   # 用 .env 里配置的 key\n'
        '        "vision": True,\n'
        '    },\n'
        '    # 火山引擎（deepseek 开源模型托管）。**key 已无额度**',
        '        "needs_key": False,   # 用 .env 里配置的 key\n'
        '        "vision": False,\n'
        '    },\n'
        '    # 火山引擎（deepseek 开源模型托管）。**key 已无额度**')


def m_drop_extra_fields(files):
    """从 extras 白名单摘掉 hfapi：流式拿不到 usage，压缩判断退回估算。"""
    files[LLM] = files[LLM].replace('_EXTRA_FIELDS_PROVIDERS = ("volc", "doubao", "hfapi")',
                                    '_EXTRA_FIELDS_PROVIDERS = ("volc", "doubao")')


def m_base_url_typo(files):
    """base_url 少写 /v1：请求打到 404，整条链第一项永远失败。

    打在 `.env` 上而不是 config.py：`.env` 里也有一份 HFAPI_BASE_URL，
    优先级更高，改 config.py 的默认值根本走不到。
    """
    files[ENV] = files[ENV].replace("HFAPI_BASE_URL=https://hfapi.cloud/v1",
                                    "HFAPI_BASE_URL=https://hfapi.cloud")


def m_model_typo(files):
    """默认模型名写错：不带 model 的调用（互评 / 摘要）会 400。

    同样打在 `.env`（那里有一份 HFAPI_MODEL 覆盖 config.py 的默认值）。
    """
    files[ENV] = files[ENV].replace("HFAPI_MODEL=deepseek-v4.1-flash",
                                    "HFAPI_MODEL=deepseek-v4-flash")


CASES = [
    ("M1 .env 链头换回火山", m_env_head_back_to_volc),
    ("M2 .env 超算塞回链尾", m_env_scnet_back),
    ("M3 .env 链只剩 hfapi 一项", m_env_only_hfapi),
    ("M4 .env 链头模型名写错", m_env_head_wrong_model),
    ("M5 PROVIDERS 里没有 hfapi", m_drop_provider),
    ("M6 hfapi 标成不可读图", m_vision_false),
    ("M7 extras 白名单摘掉 hfapi", m_drop_extra_fields),
    ("M8 base_url 少写 /v1", m_base_url_typo),
    ("M9 默认模型名写错", m_model_typo),
]


def run_tests():
    r = subprocess.run([PY, "_run_tests.py"] + TESTS,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


# 各文件的原始换行符。`app/llm.py` 是 CRLF，其余是 LF——读写都按原样还原，
# 否则跑一轮变异检查就把整个文件的行尾洗一遍，diff 会脏成几千行。
NEWLINE = {CONFIG: "\n", LLM: "\r\n", ENV: "\n"}


def _read(p):
    # newline=None：把 CRLF 统一成 \n，替换片段里才好只写 \n
    return open(p, encoding="utf-8").read()


def _write(p, text):
    open(p, "w", encoding="utf-8", newline=NEWLINE[p]).write(text)


def main():
    paths = [CONFIG, LLM, ENV]
    orig = {p: _read(p) for p in paths}
    survived = 0
    try:
        for label, fn in CASES:
            files = dict(orig)
            fn(files)
            changed = [p for p in paths if files[p] != orig[p]]
            if not changed:
                print("%-30s 跳过 ← 变异没生效（片段对不上原文）" % label)
                survived += 1
                continue
            for p in changed:
                _write(p, files[p])
            ok, out = run_tests()
            for p in changed:
                _write(p, orig[p])
            if ok:
                survived += 1
                print("%-30s 存活 ← 测试没咬住！" % label)
            else:
                first = ""
                for line in out.splitlines():
                    if line.startswith(("FAIL:", "ERROR:")):
                        first = line.strip()
                        break
                print("%-30s 杀掉  %s" % (label, first[:78]))
    finally:
        for p in paths:
            _write(p, orig[p])

    print("\n%d/%d 被杀，存活 %d" % (len(CASES) - survived, len(CASES), survived))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
