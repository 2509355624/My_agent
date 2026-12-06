"""
配置加载
从 .env 文件读取环境变量，提供全局配置项
"""

import os
import sys
import tempfile

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = BASE_DIR

# ─── state/ 路径与测试隔离 ───────────────────────────
# state/ 下都是**运行期真实数据**（生图账本、群名缓存…），测试跑一遍不能往里
# 写假数据。原先靠各测试文件自己 patch 模块里的 PATH，但总有人忘：2026-10-03
# 实测跑一次全量测试就把 state/qq_names.json 又覆盖成夹具内容、往
# state/image_log.jsonl 灌了一行 "a cat" 假记录（累计已 80 行）。
#
# 测试隔离：原先与 app/usage.py 一样靠 sys.modules 判定，2026-11-06 起改成
# 只认进程入口（见 _is_test_process）。测试里**显式** patch 模块的 PATH 仍然
# 优先——调用点读的始终是模块属性，不经过这里。
_TEST_STATE_DIR = None


def _is_test_process():
    """是不是「测试 runner 拉起来」的进程。

    2026-11-06 修：原判据直接看 `sys.modules` 里有没有 unittest / pytest，
    看着省事，生产进程却会中招——实测 `import matplotlib` 就会把 unittest
    带进 sys.modules。QQ 机器人运行途中一旦加载了这类库，之后**懒加载**的
    模块（image_review 的 PATH / REVIEW_DIR 是模块 import 那一刻算的）就把
    state 写进临时目录，网页端读的却是 <BASE_DIR>/state —— 两边对不上，
    人工二审列表凭空少了当晚所有被拦的图，图本身还在临时目录里。

    改成只认**进程入口**：由 unittest / pytest 驱动时才隔离；运行时谁顺手
    import 了 unittest 都不影响。临时脚本要强制隔离，显式设
    AGENT_STATE_TEST=1。
    """
    if os.environ.get("AGENT_STATE_TEST") == "1":
        return True
    if not ("unittest" in sys.modules or "pytest" in sys.modules):
        return False
    main = sys.modules.get("__main__")
    main_file = (getattr(main, "__file__", "") or "").replace("\\", "/").lower()
    argv0 = (sys.argv[0] if sys.argv else "").replace("\\", "/").lower()
    # 只看「-m 后面那个模块名」，别把整条命令行拼进来：业务参数、甚至 -c
    # 脚本正文里出现 unittest 字样都不代表这是测试进程。
    orig = list(getattr(sys, "orig_argv", None) or [])
    m_module = ""
    for i, arg in enumerate(orig[:-1]):
        if arg == "-m":
            m_module = orig[i + 1]
            break
    hay = " ".join((main_file, argv0, m_module)).lower()
    return "unittest" in hay or "pytest" in hay


def state_path(filename):
    """state/ 下某个文件的路径。

    测试 runner 进程一律导向临时目录（同一个进程内固定不变，好让多个测试共享
    一份）；生产进程恒为 <BASE_DIR>/state/<filename>。
    """
    global _TEST_STATE_DIR
    if _is_test_process():
        if _TEST_STATE_DIR is None:
            _TEST_STATE_DIR = tempfile.mkdtemp(prefix="agent_state_test_")
        return os.path.join(_TEST_STATE_DIR, filename)
    return os.path.join(BASE_DIR, "state", filename)

_env_path = os.path.join(BASE_DIR, ".env")
if os.path.exists(_env_path):
    load_dotenv(_env_path)

# ─── LLM Provider ────────────────────────────────────

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "volc").lower()

# 角色扮演专用默认模型（2026-11-06 用户拍板）：
# 扮演链路的调用（主回复 / 导演 / 开场 / 小记压缩 / RAG 提炼）默认优先用这一组；
# 请求失败仍走全局 LLM_FALLBACK_CHAIN。留空 = 用全局默认。
# 玩家在网页里临时指定自定义模型时，那个优先（见 `persona._llm_call`）。
PERSONA_PROVIDER = os.getenv("PERSONA_PROVIDER", "cx_a1b2c3d4").strip()

# 默认模型换成 v4.1-flash（2026-11-14 用户拍板 + 实测）：
# 同一段成人向 prompt，v4.1f 5.1 秒写完 730 字，v4p 11.4 秒写到 697 字突然
# 吐出「Sorry, I can't respond to this question.」然后停住——群友看到的
# 「回复被截断」就是它。v4p 更细腻，但会在露骨处自我审查，所以降级成可选项。
PERSONA_MODEL = os.getenv("PERSONA_MODEL", "deepseek-v4.1-flash").strip()

# 网页端玩家能挑的模型（2026-11-14）。**只放这一份白名单**：
# 前端不写死、也不允许玩家传任意模型名——providers 里能直连付费官方的那几个
# 露出去，等于把站主的 Key 送人。
# `default` 那个是没选过时的落点。
PERSONA_MODELS = [
    {"id": "deepseek-v4.1-flash",
     "label": "V4.1 Flash",
     "note": "快，写得完整，默认",
     "provider": "cx_a1b2c3d4"},
    {"id": "deepseek-v4-pro",
     "label": "V4 Pro",
     "note": "更细腻，慢一倍，个别情况下会中途停笔",
     "provider": "cx_a1b2c3d4"},
]
PERSONA_MODEL_DEFAULT = os.getenv("PERSONA_MODEL_DEFAULT",
                                  "deepseek-v4.1-flash").strip()


def persona_model_ids():
    """白名单里的模型 id 集合。调用方用它挡住玩家乱传的模型名。"""
    return {m["id"] for m in PERSONA_MODELS}


def persona_model_of(model_id):
    """按 id 取一条白名单记录；不在白名单里返回 None。"""
    want = str(model_id or "").strip()
    for m in PERSONA_MODELS:
        if m["id"] == want:
            return m
    return None

# Volcengine (Doubao)
VOLC_API_KEY = os.getenv("VOLC_API_KEY", "")
VOLC_BASE_URL = os.getenv("VOLC_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
VOLC_CHAT_MODEL = os.getenv("VOLC_CHAT_MODEL", "deepseek-v4-flash-ga-260731")

# DeepSeek Official
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

# SCNet 超算互联网（Token Plan 套餐）。注意：控制台页面上写的「专用地址
# /api/aim/v1」是错的（实测恒 404），真正能用的是通用 OpenAI 兼容端点
# /api/llm/v1。套餐只支持 DeepSeek-V4.1-Flash-Event 一个模型，别的不认
# （403 "The current model does not support Token Plan"）。
SCNET_API_KEY = os.getenv("SCNET_API_KEY", "")
SCNET_BASE_URL = os.getenv("SCNET_BASE_URL", "https://api.scnet.cn/api/llm/v1")
SCNET_MODEL = os.getenv("SCNET_MODEL", "DeepSeek-V4.1-Flash-Event")

# SCNet 第二个 Token Plan（另一把 key、另一个 1000 万 credits 账本）。
# 套餐模型是 DeepSeek-V4.1-Flash（不带 Event 后缀）；这个 key 的 /models
# 会列出全平台模型，但免费额度只覆盖套餐模型，其他模型要真金白银。
SCNET2_API_KEY = os.getenv("SCNET2_API_KEY", "")
SCNET2_MODEL = os.getenv("SCNET2_MODEL", "DeepSeek-V4.1-Flash")

# 小米 MiMo 开放平台（OpenAI 兼容端点）。mimo-v2.6-flash 按量价：
# 缓存命中输入 ¥0.02/百万、普通输入 ¥1/百万、输出 ¥2/百万。
# 注意：Token Plan 套餐额度与普通 API 余额**互不通用**（官方文档明说，
# 套餐是给 Claude Code / Codex 等编程工具订阅用的），这里走的是按量计费。
MIMO_API_KEY = os.getenv("MIMO_API_KEY", "")
MIMO_BASE_URL = os.getenv("MIMO_BASE_URL", "https://api.xiaomimimo.com/v1")
MIMO_MODEL = os.getenv("MIMO_MODEL", "mimo-v2.6-flash")

# ─── 主备模型降级链 ──────────────────────────────────
# 一次请求失败（额度不足 / 超时 / 5xx / 模型退役）时依次往下试的顺序。
# 格式 "provider:model,provider:model"，第一项是主模型；留空 = 关闭降级。
# 调用方指定了 provider/model（管理页、agent 配置）时，那一项会排在链头，
# 链里重复的项自动去掉——所以管理页手动切换依然优先。
#
# ⚠️ 2026-10-14：.env 里现在也显式写着同一条链（用户拍板「.env 是改链入口」，
# 10-11 那次挪去代码结果紧急时找不到入口）。**两边必须同值**——.env 缺失时
# 用的就是这里的默认值（新部署 / MIGRATION 场景），分叉过一次（10-11：.env 3 条
# vs 代码 6 条）差点耽误事，改链请两边一起改。
#
# 2026-10-14 排序理由（火山/超算额度集体耗尽，用户：「火山不关、只降温」）：
#   deepseek 官方活着 → 打头；mimo 活着 → 第二；火山只剩 glm-5.2 还有额度
#   → 第三；欠费的火山三项留着垫底等充值（_DEAD 拉黑期内自动跳过）。
LLM_FALLBACK_CHAIN = os.getenv(
    "LLM_FALLBACK_CHAIN",
    "deepseek:deepseek-flash,"
    "mimo:mimo-v2.6-flash,"
    "volc:glm-5-2-260617,"
    "volc:deepseek-v4-flash-ga-260731,"
    "volc:deepseek-v4-pro-ga-260813,"
    "volc:doubao-seed-2-1-turbo-260628")

# 单次尝试的超时。流式下这是「两块数据之间的最大间隔」而不是总时长——
# 60 秒一个字节都没回就认为卡死，换下一个候选。原先默认 600 秒等于不切。
LLM_REQUEST_TIMEOUT = float(os.getenv("LLM_REQUEST_TIMEOUT", "60"))

# 扮演链路里「裁判 / 意图 / 打分」这类内部短调用单独的可配超时（2026-11-10）：
# grok 这类慢模型首次出字要 30s+，之前硬编码 30 会把裁判掐断、兜底成 0 分，
# 表现为「第一次打分失败、第二次成功」。默认跟随 LLM_REQUEST_TIMEOUT（60s），
# 真有更慢的模型就在 .env 里单独给 LLM_JUDGE_TIMEOUT 加长。
_LLM_JUDGE_TIMEOUT_RAW = os.getenv("LLM_JUDGE_TIMEOUT", "")
LLM_JUDGE_TIMEOUT = (float(_LLM_JUDGE_TIMEOUT_RAW)
                     if _LLM_JUDGE_TIMEOUT_RAW else LLM_REQUEST_TIMEOUT)

# 某个候选失败后「拉黑」多久不再试。到期自动回头重试主模型，所以额度
# 充值、服务恢复之后能自愈，不用重启进程。
LLM_FALLBACK_TTL = float(os.getenv("LLM_FALLBACK_TTL", "600"))

# HTTP 429 的拉黑时长（2026-11-09 用户改口径：86400 → **30 秒**）。
#
# 原来是「429 = 额度到顶，免费额度按天重置，短时间重试纯属白撞」→ 拉黑一整天。
# 实战打脸：hfapi 中转站的并发上限只有 2，角色扮演一轮要打编剧+写作两次调用，
# 两个玩家同时在线就撞 429——那是**限流**，不是额度。拉黑一整天 = 站明明活着，
# 后面所有轮次全走付费的官方 DeepSeek（11-09 实录：17:46 起连黑 86400s，
# 用户看到的就是「中转站正常，角色扮演却用官方，很费钱」）。
#
# 用户拍板：中转站出问题就同一家重试 3 次，失败拉黑 30 秒走降级链，
# 到期自动回头再试。「对我没有损失，只是等待久一点」——就算真是额度到顶，
# 代价也只是降级链每轮多白撞一次 429，比黑一整天便宜得多。
LLM_RATE_LIMIT_TTL = float(os.getenv("LLM_RATE_LIMIT_TTL", "30"))

# 429 里还得分一层：**并发冲突**和 5xx / 读超时这类瞬时抖动同档（2026-11-09
# 用户统一拍板 30 秒：「重试 3 次，失败就 30 秒拉黑，之后再尝试」）。
# 2026-10-26 实测 hfapi 中转站的并发上限只有 2，报
#   {"code":"concurrency","message":"too many concurrent requests for this
#    api key (2 in flight, limit 2)"}
# 角色扮演一轮要打编剧+写作两次调用，两个玩家同时在线就撞——这是**限流**
# 不是故障，等几十秒、在飞的请求返回就能再用。这里的 30 秒是「等同时在飞的
# 那一两个请求返回」的量级，到期自动回头试链头，不会长时间待在付费官方。
LLM_CONCURRENCY_TTL = float(os.getenv("LLM_CONCURRENCY_TTL", "30"))

# 同一候选内部的**重试**（2026-11-09，用户拍板「重试 3 次之后再降级」）。
#
# 起因：中转站常常只是这一秒抽风（502 / 读超时 / 连接被掐），而旧逻辑一失败
# 就把这个候选拉黑一小时，后面所有轮次都得走付费的官方 DeepSeek——一次瞬时
# 抖动换一整小时的账单。现在瞬时故障先在**同一个候选**上重试，3 次都不过才
# 换下一家。
#
#   LLM_RETRY_TIMES   单个候选最多尝试几次（含第一次，默认 3）
#   LLM_RETRY_DELAY   第 n 次重试前等 n×该值秒（默认 1.0 → 等 1s、2s）
#   LLM_RETRY_BUDGET  单个候选花在重试上的**总时长上限**（秒，默认 20）
#
# 预算这条是给「读超时」留的闸：一次超时已经吃满 LLM_REQUEST_TIMEOUT（60s），
# 再重试三次等于让用户干等三分钟。超预算就直接降级，下一轮反正有 60 秒短
# 拉黑兜着（见 llm._ttl_for）。
LLM_RETRY_TIMES = max(1, int(os.getenv("LLM_RETRY_TIMES", "3") or 3))
LLM_RETRY_DELAY = max(0.0, float(os.getenv("LLM_RETRY_DELAY", "1.0") or 1.0))
LLM_RETRY_BUDGET = max(0.0, float(os.getenv("LLM_RETRY_BUDGET", "20") or 20))

# 动态 API 地址和模型名（根据 provider 切换）
if LLM_PROVIDER == "deepseek":
    API_URL = DEEPSEEK_BASE_URL.rstrip("/") + "/chat/completions"
    API_KEY = DEEPSEEK_API_KEY
    MODEL = DEEPSEEK_MODEL
else:
    API_URL = VOLC_BASE_URL.rstrip("/") + "/chat/completions"
    API_KEY = VOLC_API_KEY
    MODEL = VOLC_CHAT_MODEL

# ─── 多 Provider 配置表（web 端模型切换用）───────────

# Ollama 本地
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")

# llama.cpp 的 llama-server（2026-10-04 接入，主对话+识图都指向它）。
# base_url **带 /v1**：llama-server 只有 OpenAI 兼容端点（/v1/chat/completions），
# 没有 ollama 那个 /api/chat——provider 分派里它走通用 OpenAI 分支，URL 直接
# 拼在这个尾巴上。model 名 llama-server 不校验（服务端就载了一个模型），这里
# 填文件名只是让日志/下拉里能认出是谁。识图能力取决于启动时有没有 --mmproj，
# 有 = vision True（实测 MiMo Q5_K_M + mmproj f16 一张图 3.6 秒）。
LLAMA_BASE_URL = os.getenv("LLAMA_BASE_URL", "http://127.0.0.1:8081/v1")
LLAMA_MODEL = os.getenv("LLAMA_MODEL", "MiMo-V2.6-Distill-Qwen-9B-Q5_K_M")

# provider 元信息：每种提供商的默认 base_url / model / 是否需要 api_key
# vision 表示「这个 provider 的默认模型能不能读图」。它决定带图请求走哪条路：
# 有视觉的直接多模态下发；没有的先过一道识图（见 app/vision.py）转成文字。
#
# 为什么必须显式标注、不能只靠模型名猜：火山那条线的 v4flash 与 v4-pro 都是
# 纯文本模型，把 base64 图塞进去不会报错，而是**整条请求挂死**（实测
# ReadTimeout 卡满 180 秒）——模型把 base64 当普通文本读，token 涨到几万，
# 服务端一直不返回。这是"必须预处理"而不是"预处理效果更好"。
PROVIDERS = {
    # 火山引擎（deepseek 开源模型托管）
    "volc": {
        "label": "火山引擎",
        "base_url": VOLC_BASE_URL,
        "model": VOLC_CHAT_MODEL,
        "api_key": VOLC_API_KEY,
        "needs_key": False,   # 用 .env 里配置的 key
        "vision": False,
    },
    # 豆包（Doubao 自家模型）
    # 2026-10-07：默认模型换成 doubao-seed-2-1-turbo-260628（多模态，能读图）。
    # 用户在管理页把「识图模型」选成豆包时，下拉存的是 `doubao:`（模型留空），
    # 生效时回落到**这里的默认模型**——所以默认值必须是能读图的那个，否则
    # 识图会拿纯文本模型去读 base64，整条请求挂死（见文件顶部的说明）。
    # 纯文本的旧型号（doubao-1-5-thinking-pro-*）仍可显式指定，届时靠模型名
    # 判定为准（见 _VISION_MODEL_HINTS），不会误当视觉模型。
    "doubao": {
        "label": "豆包",
        "base_url": VOLC_BASE_URL,   # 火山方舟兼容 OpenAI 接口
        "model": os.getenv("DOUBAO_MODEL", "doubao-seed-2-1-turbo-260628"),
        "api_key": VOLC_API_KEY,
        "needs_key": False,
        "vision": False,
    },
    # DeepSeek 官方
    "deepseek": {
        "label": "DeepSeek 官方",
        "base_url": DEEPSEEK_BASE_URL,
        "model": DEEPSEEK_MODEL,
        "api_key": DEEPSEEK_API_KEY,
        "needs_key": False,
        "vision": True,
    },
    # Ollama 本地（能不能读图取决于拉的是哪个模型，默认按不能算）
    "ollama": {
        "label": "Ollama 本地",
        "base_url": OLLAMA_BASE_URL,
        "model": OLLAMA_MODEL,
        "api_key": "",
        "needs_key": False,
        "vision": False,
    },
    # llama.cpp 的 llama-server（2026-10-04）：OpenAI 兼容端点，主对话+识图
    # 都走它。vision=True 的前提是启动命令带了 --mmproj（见 start-server.bat）；
    # 不带 mmproj 时带图请求会 500，表现为该轮识图失败降级纯文本。
    # 注意与 ollama 是**两个独立服务**（8081 vs 11434），同时常驻会各占一份显存。
    "llama": {
        "label": "llama.cpp 本地",
        "base_url": LLAMA_BASE_URL,
        "model": LLAMA_MODEL,
        "api_key": "",
        "needs_key": False,
        "vision": True,
    },
    # SCNet 超算互联网（国家超算 Token Plan，免费 credits 计费）。模型是
    # DeepSeek-V4.1-Flash（带深度思考），套餐页面只承诺文本生成/深度思考，
    # 没提图像理解 → vision 按 False 走识图预处理，稳妥。
    "scnet": {
        "label": "SCNet 超算",
        "base_url": SCNET_BASE_URL,
        "model": SCNET_MODEL,
        "api_key": SCNET_API_KEY,
        "needs_key": False,
        "vision": False,
    },
    # SCNet 第二把 key（1000 万 credits 账本独立）。默认用 scnet（2000 万
    # 那本），这把留作备胎/分流——管理页可切。
    "scnet2": {
        "label": "SCNet 超算 2",
        "base_url": SCNET_BASE_URL,
        "model": SCNET2_MODEL,
        "api_key": SCNET2_API_KEY,
        "needs_key": False,
        "vision": False,
    },
    # 小米 MiMo。mimo-v2.6-flash 官方标注全模态（文本/图像/语音），vision=True
    # 让带图请求直接多模态下发，省掉 DeepSeek 识图预处理那一跳。
    # 模型名不含 vl/vision/omni 关键字，所以必须靠这个开关显式声明。
    "mimo": {
        "label": "小米 MiMo",
        "base_url": MIMO_BASE_URL,
        "model": MIMO_MODEL,
        "api_key": MIMO_API_KEY,
        "needs_key": False,
        "vision": True,
    },
}

# 模型名里出现这些词就认为它有视觉能力，用来覆盖上面的 provider 开关。
# 场景：豆包换成 doubao-1-5-vision、本地换 qwen-vl-max，都不用改代码。
# 小米 mimo 全系列都是全模态（文本/图像/语音），但模型名 "mimo-v2.6-flash"
# 不含 vl/vision/omni 关键字——只靠 provider 的 vision 开关会在「只覆盖
# 模型、没改 provider」时漏判（误当非视觉→多跑一道识图预处理）。把 mimo
# 也加进关键字，保证只要生效模型是 mimo 就直接多模态下发。
# "seed" 同理：豆包 Seed 系列（doubao-seed-2-1-*）是多模态，而 doubao
# provider 的开关仍是 False（纯文本的 doubao-1-5-thinking-pro-* 还在用），
# 靠模型名兜住——换回纯文本型号时这里不命中，自然退回非视觉，不会挂死。
_VISION_MODEL_HINTS = ("vl", "vision", "omni", "mimo", "seed")


def provider_vision(provider=None, model=None):
    """判断这个 (provider, model) 组合能不能直接读图。

    两级判断：模型名命中关键字 → 有视觉（覆盖 provider 开关）；否则看
    provider 自己的 vision 开关。这样默认行为由 PROVIDERS 管住，个别型号
    又不用回来改代码。
    """
    pid = (provider or LLM_PROVIDER or "").lower()
    cfg = PROVIDERS.get(pid) or PROVIDERS.get(LLM_PROVIDER, {})
    name = (model if model is not None else cfg.get("model", "")) or ""
    if any(h in name.lower() for h in _VISION_MODEL_HINTS):
        return True
    return bool(cfg.get("vision"))


# ─── 图片识别（视觉预处理）───────────────────────────
# 给没有视觉能力的模型用的：先把图交给这里识别成文字，再让 agent 接着跑。
# （实测一张图 246 + 340 token，比跑一轮对话还低。）
#
# 2026-10-03 试过把读图改走本机 ollama 省成本，实测**热态 24~42 秒**（冷启 65 秒，
# 见下面 OLLAMA_VISION_* 的注释），而云端 MiMo 只要 1~2 秒 —— 用户当天拍板
# **改回云端**。本地这条路留着当备选，不用改代码：把 .env 的 VISION_PROVIDER
# 改成 `ollama`、VISION_MODEL 填 `qwen3-vl:2b` 即可（app/vision.py 里那条原生
# /api/chat 分支还在，且实测 OCR 正确、英文报错原样保留不翻译）。
#
# 审核（app/image_audit.py）**不做本地档**：它超时只有 30 秒且 fail-closed，
# 本地那个速度会把每张图都拦死。审核永远走这里配的 VISION_PROVIDER。
VISION_PROVIDER = os.getenv("VISION_PROVIDER", "deepseek")
# 空 = 用该 provider 的默认模型
VISION_MODEL = os.getenv("VISION_MODEL", "")

# 本地识图（ollama）跑在 CPU/内存，别跟 ComfyUI 抢显存。为什么不用给 ollama
# 服务设 CUDA_VISIBLE_DEVICES：那要重启 ollama，且会影响**所有** ollama 调用；
# 走原生 /api/chat 的 options 就能按次指定（见 app/vision.py 的 _post_ollama）。
# 实测生效（`ollama ps` 显示 100% CPU、2.0GB 常驻内存、显存零占用）。
OLLAMA_VISION_NUM_GPU = int(os.getenv("OLLAMA_VISION_NUM_GPU", "0"))
# 用完多久卸载模型。2B 模型常驻内存不划算，而且这台机器可用内存常在
# 1.2~2.9GB 之间晃——给个 5 分钟，闲下来就还回去。冷启要重付一次加载成本
# （实测冷 65s / 热 24~42s），但常驻 2GB 更不划算。
OLLAMA_VISION_KEEP_ALIVE = os.getenv("OLLAMA_VISION_KEEP_ALIVE", "5m")

# 识图是单次同步调用，正常几秒返回；超时按失败降级。
# 2026-09-29 从 30 秒放宽到 120 秒：识图走的是 mimo（火山 429 后所有请求都压到它），
# 高峰期实测单张能拖到 30 秒以上——30 秒会把「慢但成功」的调用误判成失败。
# 注意：这是 requests 的「单次 socket 操作」超时（含首字节等待），不是整次请求
# 的总时长上限；服务端若持续滴数据，仍可能超过这个值。
VISION_TIMEOUT = float(os.getenv("VISION_TIMEOUT", "120"))
# 发出去前把图缩到最长边这么多像素。QQ 群里的图有 8MB 级的，直接 base64
# 是 11MB 字符串——既慢又贵，还可能撞服务端请求体上限。
#
# 2026-11-21 从 1024 放到 1568，依据是同一天用中转站 deepseek-v4.1-flash-1017
# 实测的两组对比（1080×2400 手机截图 + 1600×1000 桌面截图，各压一档问同一组
# 小字问题）：
#   · 1024：竖版截图宽度只剩 461px，`deepseek-v4.1-flash-1017` 被读成
#     `deepseek-v4.1.flash-1017`（连字符认成句点）——正文能懂，型号/编号这类
#     小字开始出错；
#   · 1568：同一个问题全对，图 58KB、prompt_tokens 5038（比 1024 的 4654
#     多 8%）；
#   · 2048/2400：还是全对，但 token 停在 5299 不再涨（模型内部 patch 上限），
#     等于多花带宽不换准确率。
# 所以 1568 是「小字不出错」和「别白烧 token」的交点。要更省就调回 1024，
# 要更狠可以到 2048——都走 .env 的 VISION_MAX_EDGE，不用改代码。
VISION_MAX_EDGE = int(os.getenv("VISION_MAX_EDGE", "1568"))

# 生图审核（app/image_audit.py）单张的识图超时。**故意比 VISION_TIMEOUT 短**：
# 识图预处理卡住只是让这轮对话慢，而审核卡住是**挡在发图这一步前面**，
# 用户在群里干等。实测正常 1.3~2.1 秒返回，30 秒足够宽松。注意口径已改成
# fail-closed：超时是**拦下不发**（见那个模块的注释），所以这个值往下砍等于
# 更容易误拦——识图偶尔慢一点，本来合规的图也发不出去。别乱调短。
IMAGE_AUDIT_TIMEOUT = float(os.getenv("IMAGE_AUDIT_TIMEOUT", "30"))

# 自定义审核提示词的长度上限（字符）。审核提示词**每张图都要重发一遍**，
# 它是尾巴的一部分、每次都全价计费，所以给个上限防手滑贴进来一整篇文章。
# 内置默认那份约 300 字。2026-10-06 用户从 2000 放宽到 **3000**：实际那份
# 口径已经写到 1961 字、只剩 39 字余量，改一个字就存不进去了。
# ——别再往下砍：明细口径写不下 = 误拦变多，而误拦现在有人二审兜底
# （见人工审核队列），比少烧几十 token 值钱得多。
IMAGE_AUDIT_PROMPT_MAX = int(os.getenv("IMAGE_AUDIT_PROMPT_MAX", "3000"))

# 自定义**识图（通用读图）提示词**的长度上限（字符），2026-10-02 加。
# 口径与上面那条一致：识图也是**每张图都要重发一遍**的隐形调用，写长了纯烧
# token；但它不像审核那样「丢了输出格式就全拦」，所以长度之外不再做别的校验。
# 内置默认那份约 100 字，2000 够写一版很细的读图要求。
VISION_PROMPT_MAX = int(os.getenv("VISION_PROMPT_MAX", "2000"))

# ─── Web 搜索（豆包搜索）─────────────────────────────
# 豆包搜索（原 联网搜索/融合信息搜索）专用 API Key，在火山「联网搜索控制台」创建：
# https://console.volcengine.com/search-infinity/api-key?tab=post_paid
# 注意：与方舟 ARK 的 VOLC_API_KEY 不同，需单独开通。未配置时 web_search 自动回退 DuckDuckGo。
SEARCH_API_KEY = os.getenv("SEARCH_API_KEY", "")
DOUBAO_SEARCH_ENDPOINT = os.getenv("DOUBAO_SEARCH_ENDPOINT",
                                   "https://open.feedcoopapi.com/search_api/web_search")

# ─── ComfyUI ────────────────────────────────────────
# 没装 ComfyUI 的机器设为 false：不再注册 generate_image 工具，
# 避免 LLM 白白尝试调用一个必然失败的工具
ENABLE_IMAGE_GEN = os.getenv("ENABLE_IMAGE_GEN", "true").lower() not in ("0", "false", "no")


def rag_enabled():
    """RAG 向量知识库能不能用（2026-10-19）。三态：

        ENABLE_RAG 未配置 → 按「chromadb 能不能 import」自判（装了就有）
        ENABLE_RAG=1/0    → 强制开 / 强制关

    为什么要这一层：chromadb + sentence-transformers + torch 装完 2~3 GB，
    很多人只要生图和助手、根本不想要知识库。`tools/registry.py` 原来无条件注册
    kb / preset / memory 三套工具，没装的机器一调就拉起 rag_daemon → ImportError。
    现在没装就整套不注册，模型也看不见这些工具。
    """
    raw = os.getenv("ENABLE_RAG", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    try:
        import chromadb  # noqa: F401
    except Exception:
        return False
    return True

COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")
# 看门狗重启 ComfyUI 时使用的固定解释器和项目目录。
# 默认值对应本机实际启动命令，也允许以后迁移环境时只改 .env。
COMFYUI_PYTHON = os.getenv(
    "COMFYUI_PYTHON", "D:\\AI\\confyui_env\\Scripts\\python.exe"
)
COMFYUI_ROOT = os.getenv("COMFYUI_ROOT", "D:\\AI\\ComfyUI_v037")
# 重启 ComfyUI 时用的启动参数（看门狗与强杀重启共用，见 app/comfy_launch.py）。
# 2026-10-28 主实例是 nightly 0.43.0，四个参数缺一不可：
#   --disable-comfy-compiler  不加会 aimdo memory compile error 直接起不来
#   --enable-triton-backend   nightly 的 int8_convrot 走这条路径
#   --enable-cors-header "*"  网页端（5174）要能直接拉 8188 的图
#   --enable-manager          （2026-12-06 加）启用 0.43 内置的官方
#                             ComfyUI-Manager 集成（pip 包 comfyui-manager 4.5）。
#                             它提供 `POST /v2/manager/reboot`——`os.execv`
#                             原地重启，不杀进程树。以前没有它时每次重启只能
#                             taskkill /F /T，12-06 20:28 强杀完 1 秒就
#                             0x116 TDR 蓝屏。`启动ComfyUI.bat` 取的就是这份参数。
# 端口不写在这份字符串里也行——`comfy_launch` 会按 COMFYUI_URL 对齐。
COMFYUI_LAUNCH_ARGS = os.getenv(
    "COMFYUI_LAUNCH_ARGS",
    "--listen 127.0.0.1 --port 8188 --disable-comfy-compiler "
    "--enable-triton-backend --enable-manager --enable-cors-header *",
)

# 默认生图渠道（2026-10-19）：用户没点名渠道、模型也没填 skill 时落这里。
#
# 为什么要做成配置：`skills/` 里没装的渠道等于不存在，写死一个名字就会让
# 「没点名渠道」的每一张图都去找一个不存在的 workflow 报错。默认值是 silver
# （本机一直这么用），把项目打包给别人时，对方只要在 .env 里改成他实际有的
# 那个渠道（比如 anima-line）即可，代码不用动。
#
# ⚠️ 消费方有三处，都读这个常量：`direct_gen._FALLBACK_SKILL`、
# `generate_image.T2I_DEFAULT_SKILL`、`card_maker.COVER_SKILL`。改默认渠道的
# 时候记得同步检查模板里对「默认渠道」的描述（见 direct_gen 里那条老注释）。
IMAGE_DEFAULT_SKILL = os.getenv("IMAGE_DEFAULT_SKILL", "silver").strip() or "silver"

# ComfyUI 的 output 目录，**只服务于「下载兜底」**：图其实早就写好在磁盘上了，
# 被掐掉的只是 HTTP 那一跳（RAM 守卫重启 ComfyUI 时撞上下载，实测两次丢图都
# 是这么来的）。这时直接从本目录把同名文件复制过来，比丢掉整格强。
# 留空 = 关掉兜底，只靠 app/comic.py 里 `_download` 的重试。
# 文件名取自 ComfyUI 的 history，是 SaveImage 写下的真实名字，所以**同名即同图**；
# 兜底故意不做「找最新一张」的猜测——猜错会静默落一张别的图，比报错难查得多。
COMFYUI_OUTPUT_DIR = os.getenv("COMFYUI_OUTPUT_DIR", "")

# 单张图的出图上限（秒）。**注意这是「一张」的时限，不是「一次调用」的**：
# 生图在 image_jobs 里是逐张串行排队的，计时从每张**真正开跑**算起（排队时
# 间不算，否则排在第 5 位的人还没轮到就被判超时了）。
#
# 但「开跑」= 任务提交进 ComfyUI 那一刻，**模型加载也算在里面**：模型不在显存
# 里时要现加载（冷启动约 20~30s，换渠道重载更久，qwen 的 Q4_K 还要反量化）。
# 所以时限要留出这段余量，否则每次冷启动的第一张都必被掐。
#
# 到点还没出图就把这张中断掉、顺手清掉 ComfyUI 里的残留任务和显存，让后面排
# 队的人先跑——一张卡住的图不该堵着所有人。
IMAGE_GEN_TIMEOUT = int(os.getenv("IMAGE_GEN_TIMEOUT", "180"))

# ─── ComfyUI 内存水位（自动重启）─────────────────────
#
# ComfyUI 的常驻内存**只涨不落**：每张图约 +600MB，`/free` 也降不下来
# （它只把权重从显存搬到 CPU，不删）。16GB 物理内存被挤干之后，GGUF 要从
# 磁盘重读（实测 5.5 秒 → 68 秒）、采样卡在 0/N 一百秒，最后被
# IMAGE_GEN_TIMEOUT 掐掉——整机还跟着换页变卡。
#
# 唯一能把内存真正还回去的手段是重启进程（走 ComfyUI-Manager 的
# /manager/reboot，Legacy 模式下 os.execv 原地重启、保留原命令行）。
#
# 这里定的是**系统可用内存**的下限：低于它就重启。用绝对水位而不是百分比，
# 因为要防的是「整机换页」这件事，跟总内存多大无关。
#
# 0 = 关掉这个功能（回到从前：只涨，从不主动重启）。
COMFY_MIN_FREE_RAM_GB = float(os.getenv("COMFY_MIN_FREE_RAM_GB", "3.0"))

# 两次**尝试**重启之间的最小间隔（秒）。防抖用：内存要是被别的程序吃掉的，
# 重启 ComfyUI 也救不回来，这个间隔保证不会退化成「每张图都重启」。
# 成功失败都算，所以重启接口被拒时也不会每张图刷一条警告。
COMFY_RESTART_MIN_GAP = float(os.getenv("COMFY_RESTART_MIN_GAP", "300"))

# 等 ComfyUI 重启回来的上限（秒）。冷启动到能接第一张图约 60 秒，留够余量。
COMFY_RESTART_WAIT = float(os.getenv("COMFY_RESTART_WAIT", "180"))

# 提交前等 ComfyUI 在线的上限（秒）。与上面那个的区别：COMFY_RESTART_WAIT 是
# 「我们主动重启它、再等它回来」，这个是「它被别的进程/用户重启了，我们还没
# 提交，先等它活」。实测重启 14~22 秒，留 120 秒够慢启动。
COMFY_WAIT_UP = float(os.getenv("COMFY_WAIT_UP", "180"))

# ─── ComfyUI 显存水位（提交前先 /free）───────────────
#
# ComfyUI **从不把上一个任务清干净**。日志里那句
#   Unloaded partially: 2896.25 MB freed, 1591.04 MB remains loaded
# 就是证据：它每次只卸一部分，残留 1.6~2.1GB 会一路叠上去。实测 qwen 连画
# 16:09 成 / 16:12 成 / 16:14 崩，看着像残留累积。
#
# 现有逻辑只在**换渠道**时打 /free，同渠道连画不释放——qwen 连画正好是唯一
# 漏掉的那种情况。低于这个水位就补一次 /free，把残留腾出来。
#
# 2.0 是实测定的：anima 跑完还剩约 4.9GB、qwen 跑完约 3.1GB —— 两种都不该触发
# （模型保持热的，下一张马上还要用）。真掉到 2GB 以下才是「残留把空间吃掉了」。
# 0 = 关掉（回到从前：只在换渠道时释放）。
#
# ⚠️ **2026-10-04：.env 里那份 5.0 已改回 2.0（.env 优先于这里的默认值）。**
# 5.0 是 **12GB 卡**上量出来的（anima 跑完剩 5.5GB，刚够不触发）。本机换过机器，
# 实测 **RTX 5070 / 11.94GB**：anima 仍剩约 4.9GB、qwen 剩约 3.1GB —— 都**恒低于
# 5.0**，于是每张提交前都白打一次 /free，把刚跑热的权重整个卸掉、下一张再去磁盘
# 重读 6GB 文本编码器（01:33:40 那次只腾出 0.1GB）。同渠道耗时因此差一倍：
# 热跑 49.2s vs 冷跑 109.4s。2.0 只在真见底时才动手。
#
# ⚠️ **这条不是 qwen 崩溃的解药**（2026-09-27 16:22 真机实测推翻）：
# ComfyUI 刚重启、显存全空 10.78GB、连第一张 qwen 照样崩（3 条 nvlddmkm 153）。
# 真正的天花板是**权重本身**：TE 6018MB + unet 4487MB = 10.5GB，而 12GB 卡
# 空闲时只有 10.78GB 可用（约 1.16GB 被桌面/浏览器占着），只剩约 0.5GB 给
# 激活值——1024×1024 采样时不够，所以是概率性崩，不是必崩。
# 日志 `loaded completely; 5129.88 MB usable` 也印证：算这个「可用」时
# 6018MB 的编码器还驻留着。
# 这条水位只管「别让残留把本就紧张的空间再吃掉一块」，是保险不是解药。
COMFY_MIN_FREE_VRAM_GB = float(os.getenv("COMFY_MIN_FREE_VRAM_GB", "2.0"))

# ─── 同渠道连画释放（2026-10-05 加）─────────────────────
#
# 上面那条水位是「快见底才动手」的兜底，防不住这种场景：同渠道连画时模型
# 保持热的（换渠道才 /free），但 ComfyUI 从不把上一张清干净——每张跑完
# `Unloaded partially: ... remains loaded`，**残留 1.6~2.1GB 一路叠上去**。
# qwen 权重 10.5GB / 显存 11.94GB，连画到第 3 张 UNet 就装不下了，每步从
# 内存搬 4.5GB，速度 ×8 → 撞 IMAGE_GEN_TIMEOUT（用户实录：第 3 张超级慢
# → 卡死超时）。而且一旦进了这个换页态，/free 也救不回来，只能重启。
#
# 这里的数 = 同一个渠道**连续提交满 N 张后，下一张提交前彻底重启 ComfyUI**
# （2026-10-05 用户拍板：直接重启而不是 /free——残留叠进换页态后 /free 救
# 不回来，重启是唯一能把显存+内存都真正还回去的手段；约 60~90 秒不能出图，
# 用户知情选定）。计数在换渠道/ComfyUI 重启后归零。
# 0 = 关掉（回到从前：同渠道连画永不释放，只靠上面那条水位兜底）。
COMFY_RELEASE_AFTER_SAME = int(os.getenv("COMFY_RELEASE_AFTER_SAME", "2"))

# 按渠道覆盖上面的默认阈值（2026-10-13 用户：anima 残留叠得慢，5 张才重启；
# qwen 权重 10.5GB 保持 2）。格式：COMFY_RELEASE_AFTER_SAME_MAP="anima-line=5"，
# 多条用逗号分隔。没列到的渠道用 COMFY_RELEASE_AFTER_SAME。
#
# 这里带了内置默认（`.env` 配了同名键就覆盖它）：`_persona_fast` 是**扮演态**
# 的配图渠道（480×720 / 3 步，见 skills/_persona_fast），每轮聊天都出一张。
# 按全局的 2 张就会每两轮撞一次「提交前彻底重启」（60~90 秒不能出图）——那等于
# 不能聊。它跟 anima 系是同一套权重、残留叠得一样慢，就按 anima 的口径给 8。
COMFY_RELEASE_AFTER_SAME_MAP = {"_persona_fast": 8}
for _kv in (os.getenv("COMFY_RELEASE_AFTER_SAME_MAP") or "").split(","):
    if "=" in _kv:
        _k, _v = _kv.split("=", 1)
        try:
            COMFY_RELEASE_AFTER_SAME_MAP[_k.strip()] = int(_v)
        except ValueError:
            pass

# 全局累计重启（2026-10-15 用户拍板）：上面的计数**换渠道就归零**——用户实录
# qwen → krea2 → qwen 轮着点，每条渠道都攒不满阈值，重启一直不触发，残留
# 照样叠到底（10-15 12:37 卡死现场：换渠道提交时内存只剩 0.9GB）。这条不看
# 渠道：自上次重启以来**总共**提交满 N 张，下一张提交前彻底重启。
# 注意它会盖住 map 里的例外（全局 2 < anima-line 的 5 时后者永远轮不到）；
# 0 = 关。
COMFY_RELEASE_AFTER_TOTAL = int(os.getenv("COMFY_RELEASE_AFTER_TOTAL", "0"))

# 漫画批量（`Job.batch == "comic"`）专用的全局累计阈值（2026-10-18 用户拍板）。
#
# 漫画一次跑一整本（默认 10 格），按全局的 2 张一重启，10 格就要停 3 次、
# 每次 60~90 秒等冷启动，整本白扔 3~5 分钟。用户实测单格 812×1024 / 10 步
# 只要 20 秒，所以他要求「给漫画工作台设置 6 个图片」——6 格重启一次：
# 既不会让 anima 的残留（1.6~2.1GB/张，叠得慢）叠爆 12G 卡，整本也只停一次。
# 0 = 跟随 COMFY_RELEASE_AFTER_TOTAL（不单独放宽）。
COMFY_RELEASE_AFTER_COMIC = int(os.getenv("COMFY_RELEASE_AFTER_COMIC", "6"))

# ─── 重渠道（qwen）优先度：2026-10-04 按用户要求关闭 ───────────────
#
# ⚠️ **2026-10-04 用户拍板关闭（原值 90）**。触发场景：他连着跑漫画加字
#   （连环 qwen i2i），每两张之间被强制插 90 秒，观感是「一个生图任务卡死
#   3 分钟」。关掉后 qwen 之间不再强制间隔，按入队顺序连着跑。
#
# **恢复办法**（真要回滚，改这三处）：① 这里或 .env 写 QWEN_COOLDOWN=90；
#   ② `skills._SKILL_PRIORITY` 加回 `{"qwen_image_v1": 5}`；
#   ③ `skills/qwen_image_v1/SKILL.md` 的 frontmatter 加回 `priority: 5`。
#   ②③ 少了任何一条，权重就回到 1，冷却窗不开（见 image_jobs._finish 的
#   `job.weight > 1` 判据）。
#
# 为什么当初要有它（保留备查）：qwen 一套权重 10.5GB（文本编码器 6018MB +
#   unet 4487MB），本机 12GB 显卡空闲可用只有 10.78GB。2026-09-27 实测的错误
#   模式是确定性的：**第 1 张必成、第 2 张必死**（提交后 2~6 秒日志断在
#   `got prompt` 中间 → nvlddmkm 153，有时整机重启）。外挂启动参数与更低的
#   量化都试到底、全被推翻（见 image_jobs 模块开头），所以当初只能从 agent
#   侧管：别让 qwen 紧接着 qwen 跑。冷却窗本意是显存/内存把 6GB 权重还回去
#   所花的时间——文档自己记着实测 **3 分钟**的间隔才足以自然恢复，90 秒已经
#   是打折后的折中值。**关掉 = 接受连跑风险**，出问题时表现是 ComfyUI 变僵尸
#   （8188 永久 500）或整机重启。
#
# ⚠️ 这个数值**跟「一张图跑多快」无关**：步数（10 / 12 / 20）只决定采样迭代
#   几轮，权重加载量一个字节都不变。用户 2026-10-04 的疑问「我都搞到 10 步长
#   了还这么重吗」就是混淆了这两件事。
#
# 0 = 关掉冷却（当前值）。
QWEN_COOLDOWN = float(os.getenv("QWEN_COOLDOWN", "0"))

# ─── 停用的生图渠道（硬件跑不动，不是配置问题）──────
#
# 逗号分隔的 skill 名；**留空 = 全部可用（当前就是空的）**。被列进来的渠道
# **代码全保留**，只是 `generate_image` 不再放行——模型点名也没用，会拿到一句
# 能直接转述的错话。要临时停掉某个渠道，在这里（或 .env）写上它的名字即可。
#
# ⚠️ **2026-10-01 用户拍板全部解封，本列表清空**：qwen_image_v1 与 krea2 都放开。
# 下面是各渠道的来历与风险，保留备查：
#
# ⚠️ 2026-10-01 起把**尺寸档**独立成 3 档，跟 4 个画风正交，凑成 16 个生图渠道：
# 普通档 `anima_<画风>`（728~768×1024，默认不放大）+ 大图档 `hd_fast_<画风>`
# （1024×1536，不放大，最快）/ `hd_2_<画风>`（1328×2000，1.3× 放大，中间档）/
# `hd_3_<画风>`（1536×2304，1.5× 放大，最大最慢、最吃显存）。hd_* 三档**比普通档
# 重得多**（`hd_2` 起就明显慢、`hd_3` 最吃显存），还没经过长期稳定性验证——
# 显存吃紧时优先走普通档。
#
# **qwen_image_v1**（2026-10-01 解封）：
# 2026-09-27 停用它，根因是**内存不足**——一套权重 10.5GB（文本编码器 6018MB +
# unet 4487MB），当时本机只有 16GB 内存，单张就能把整机拖崩（实测五次连崩、
# 三次整机重启；最后一次 17:42:05 入队、17:43:18 重启，日志停在第一张图提交后，
# 队列里**只排了它一张**）。当时外挂启动参数（`--vram-headroom` /
# `--disable-pinned-memory` / `--lowvram`）与更低量化都试到底并被推翻。
#
# ⚠️ 解封当天实测本机总内存**仍是 16GB**（`Win32_PhysicalMemory` 只有一条
# 16GiB，`TotalVisibleMemorySize` 也是 15.62GB），不是早先文档里写的 32GB。
# 用户知悉这个出入，仍拍板「照常解封、风险自担」。也就是说 qwen 的**内存风险
# 并没有真正解除**，只是用户选择接受——真跑崩了别当成新问题。
# 队列侧那套软保护**原样保留**（`skill_priority` 权重 5 排最后 + `QWEN_COOLDOWN`
# 冷却窗，见 image_jobs 的「重渠道优先度」）——它们只管调度顺序，不影响能不能跑。
#
# **krea2**（2026-10-01 解封）：2026-09-27 曾停用，合并后权重 7521.96 MB，比
# anima 重得多，出图还要经 2x Ani4K 放大到 2048×3072（当时的输出尺寸）。
# **没有崩机记录**——当初是「跑不动 / 不稳」的判断，不是像 qwen 那样实测必崩，
# 别把 qwen 那套结论套到它头上。2026-10-01 用户一并拍板解封。
# 同日按用户要求**去掉超分**：画布 1024×1536 → 832×1216，`UpscaleModelLoader` +
# `ImageUpscaleWithModel` 两个节点从工作流里删掉，现在单段直出 832×1216
# （跟 qwen / SD 一个尺寸）。"本机最大输出"这个说法已经作废——最大的是 `hd_3_*`
# （1536×2304）。
#
# **image_gen_v1（SD / SDXL）**：2026-10-01 同日写进工具描述、并加进 QQ 白名单，
# 跟 `agents/draw` 共用。832×1216 单段 30 步，它跟 krea2 都只算**普通权重**（1）。
#
# 停用渠道**代码全留**，只是不再放行；要重新打开：把这里清空即可。
DISABLED_IMAGE_SKILLS = [s.strip() for s in
                         os.getenv("DISABLED_IMAGE_SKILLS", "").split(",")
                         if s.strip()]

# ─── NovelAI（群主独立生图 token）────────────────────
# NAI 是一个**云端**动漫生图 API，跟本机 ComfyUI 完全独立：token 是群主自己的，
# 只在管理员为指定群开通后才可用（见 app/agents.nai_allowed），不共享给别的群。
#
# 为什么单独配代理：本机常驻 Clash 把代理写进了**注册表**，而项目里所有出网口
# 一律 trust_env=False（为了 localhost 的 ComfyUI 不被劫持）。NAI 是外网，必须
# 走代理——这里单独读注册表 / 显式代理，不跟 ComfyUI 那套混在一起。
#
# NAI_API_KEY：群主给的持久 token，只放 .env（已在 .gitignore），绝不进仓库。
# NAI_PROXY：显式代理地址；留空 = 自动读本机注册表系统代理（用户开 VPN 后写在这）。
# NAI_ENABLED：.env 级的硬总闸（默认开），纯紧急熔断用——真正控制「开不开」的
#   是管理页 settings.json 的 nai_enabled（默认关）+ 单群白名单 nai_groups。
# NAI_OPEN_ACCESS：.env 级的使用范围开关。开启后跳过群/私聊白名单，仍受
#   NAI_ENABLED、agent 的 nai_enabled、API Key、额度和队列限制约束。
NAI_API_KEY = os.getenv("NAI_API_KEY", "")
NAI_PROXY = os.getenv("NAI_PROXY", "")
NAI_ENABLED = os.getenv("NAI_ENABLED", "true").lower() not in ("0", "false", "no", "")
NAI_OPEN_ACCESS = os.getenv("NAI_OPEN_ACCESS", "true").lower() not in ("0", "false", "no", "")

# ─── Agent ──────────────────────────────────────────

AGENT_PORT = int(os.getenv("AGENT_PORT", "5174"))
MAX_TURNS = int(os.getenv("MAX_TURNS", "10"))

# 上下文预算：**单次请求允许携带的 prompt token 上限**。
# 注意它跟模型的物理上下文上限（火山/DeepSeek 是 128K~1M）是两件事——
# 这里管的是「我愿意为每一轮付多少钱」，不是「模型装不装得下」。超了就
# 压缩历史（见 app/memory.py）。
# **这是压缩的唯一判据**（2026-09-29 起）：到预算就压，不再看轮数。
# 判据用 memory.estimate_messages 的**本地估算**，刻意不读 API 的 usage：
# usage 走 threading.local，而 QQ 适配层用 asyncio.to_thread 从线程池取线程，
# 同一会话的不同消息落在不同线程上，读到的 total_tokens 常常是 0 ——
# 这就是「预算设了却从来没压缩过」的根因（实测一个群攒到 18 万字全量重发）。
# 折算参考：一个中文字符约 0.6 token，32000 约合 5.3 万汉字、50~60 轮对话。
# 单个 agent 可在 agent.json 里用 context_budget 覆盖（0 = 用这里的全局值）。
CONTEXT_BUDGET = int(os.getenv("CONTEXT_BUDGET", "32000"))

# 各provider 的**物理上下文窗口**（token）。用于给 CONTEXT_BUDGET 封顶：
# 预算是「我愿意为这一轮付多少钱」，物理窗口是「模型装不装得下」——
# 预算线高过物理墙时，压缩这条闸门就形同虚设（prompt 撞满窗口后才想起
# 已经超了，可那时已经截断完了）。
#
# 只列**明显小于全局预算**的 provider。云端（volc/deepseek/scnet/mimo）都是
# 128K~1M，装得下 32000，不列= 不封顶，行为与从前完全一致。
#
# ollama 的窗口不是模型属性，而是 Modelfile 里写死的 num_ctx（实测这台
# 机器上 qwen3.8-9b-heretic = 16384）。要改就改 Modelfile 的 num_ctx，
# 这里只是读同一个数、提前一步拦住，别指望它等于模型上限。
_PROVIDER_CONTEXT_WINDOW = {
    "ollama": int(os.getenv("OLLAMA_NUM_CTX", "16384")),
    # llama-server 的窗口由启动参数 -c 决定（start-server.bat 里 16384），
    # 两边保持同一个数：改启动脚本时这里要跟着改。
    "llama": int(os.getenv("LLAMA_NUM_CTX", "16384")),
    # DeepSeek 官方（2026-10-09 实测 GET /models）：
    #   deepseek-flash (V4.1-Flash) context_window = 1,048,576，max_output 393,216
    # 云端本来就是「不列 = 不封顶」，这里列出来**只为给「把预算开到最大」的
    # agent（`agents/writing`）留出 30% 余量**：不列的话预算 100 万就等于物理
    # 窗口 104.8 万，压缩闸门形同虚设（真撞墙才想起已经超了）。对预算 3 万的
    # agent 是彻底的 no-op（min(30000, 734003) 还是 30000）。
    "deepseek": int(os.getenv("DEEPSEEK_CONTEXT_WINDOW", "1048576")),
}

# 压缩后的目标水位 = 窗口的这个比例。留出的余量给状态栏、extra_context
# 这些挂在尾巴上的东西（实测≈465 token）以及本轮新发的消息。
_CONTEXT_WINDOW_SAFE_RATIO = 0.7


def physical_budget(provider=None, model=None, budget=None):
    """把 token 预算压到模型物理窗口以内。

    provider 不在 _PROVIDER_CONTEXT_WINDOW 里（或窗口 >= 预算）就原样返回，
    所以对云端 provider 是彻底的 no-op。
    """
    if budget is None:
        budget = CONTEXT_BUDGET
    pid = (provider or LLM_PROVIDER or "").lower()
    window = _PROVIDER_CONTEXT_WINDOW.get(pid)
    if not window:
        return budget
    cap = int(window * _CONTEXT_WINDOW_SAFE_RATIO)
    return min(budget, cap) if cap > 0 else budget

# 会话历史窗口（**已废弃，只作兼容开关**）。
#
# 2026-09-27 曾按轮数开窗（保留最近 N 轮），理由是「轮数不用读 usage」。
# 2026-09-29 又改回 token 判据（见 CONTEXT_BUDGET）：轮数开窗挡不住
# 「100 轮里塞了 500 条消息」的群——实测那个群到 384 条 / 13.2 万字，
# 按轮数裁完全压不住，单轮又慢又贵。
#
# 现在 trim_window 只在 max_turns<=0 时**关闭裁剪**，正数一律忽略。
# 保留这个配置项是为了「一键关掉压缩」这条退路。
CONTEXT_MAX_TURNS = int(os.getenv("CONTEXT_MAX_TURNS", "20"))

# 滚出窗口的那批轮次要摘成的摘要字数上限。比群聊归档摘要（300 字）更短：
# 细节由窗口里的原文兜着，摘要只需要留住「常聊的群友 + 他的偏好」。
MEMORY_TURN_DIGEST_CHARS = int(os.getenv("MEMORY_TURN_DIGEST_CHARS", "150"))

# 搜索结果截断上限（字符）。联网搜索单次返回动辄三四千字，而它会作为
# tool_result **永久留在历史里**——不截断的话，用过一次之后每一轮请求都要
# 重发这几千 token。截断只影响「查资料的详尽程度」，不影响聊天。
WEB_SEARCH_MAX_CHARS = int(os.getenv("WEB_SEARCH_MAX_CHARS", "800"))

# 后台管理接口是否允许非本机访问。三档（大小写不敏感）：
#   "" / "0" / "false"  → 只允许回环地址（默认）
#   "lan"               → 回环 + 内网地址（手机/平板从同一个路由器进来）
#   "1" / "true"        → 任何来源
# 服务监听 0.0.0.0 且**没有任何鉴权**，一个能改 agent 配置的口子不该顺带
# 暴露到整个网络，所以默认收得最紧。「lan」是给「手机要能改配置」这种常见
# 诉求留的中间档：比 true 少暴露一层，端口转发/公网直连进来的请求会被挡掉
# （判定在 app/main.py 的 `_is_lan_addr`）。
_ADMIN_REMOTE_RAW = os.getenv("ADMIN_ALLOW_REMOTE", "false").strip().lower()
ADMIN_ALLOW_REMOTE = _ADMIN_REMOTE_RAW not in ("0", "false", "no", "")
ADMIN_ALLOW_REMOTE_LAN = _ADMIN_REMOTE_RAW == "lan"

# ─── 路径 ───────────────────────────────────────────

SKILLS_DIR = os.path.join(BASE_DIR, "skills")
WEB_DIR = os.path.join(BASE_DIR, "web")
DATA_DIR = os.path.join(BASE_DIR, "data")
DOCUMENTS_DIR = os.path.join(BASE_DIR, "documents")
VECTOR_STORE_DIR = os.path.join(BASE_DIR, "vector_store", "chroma")

# ─── 角色扮演的长期记忆 RAG（2026-11-05）─────────────────
#
# 和主 RAG **分库分模型**：主库是 BGE-M3（1024 维），这里用 CPU 小模型
# bge-small-zh-v1.5（512 维）。混在一个 daemon 里会维度不匹配，
# 所以向量目录也单独一份，互不影响。
#
#   PERSONA_RAG=0            关掉（默认开，模型缺失时会自动降级为不检索）
#   PERSONA_RAG_MODEL        模型名或本地目录（ModelScope 缓存能命中就不用下载）
#   PERSONA_RAG_DATA_DIR     向量库目录（只放扮演记忆）
#   PERSONA_RAG_K            每轮最多注入几条回忆
#   PERSONA_RAG_MAX_DISTANCE 余弦距离上限，超过的不注入（0.60 来自实测：
#                            相关记忆约 0.34~0.51，闲聊约 0.63+；
#                            2026-11-10 放宽到 0.66，配合 MMR 去重）
PERSONA_RAG = os.getenv("PERSONA_RAG", "1").strip().lower() not in (
    "0", "false", "no", "off")
PERSONA_RAG_MODEL = os.getenv(
    "PERSONA_RAG_MODEL", "BAAI/bge-small-zh-v1.5").strip()
PERSONA_RAG_DATA_DIR = os.getenv(
    "PERSONA_RAG_DATA_DIR",
    os.path.join(BASE_DIR, "vector_store", "chroma_persona"))
try:
    # 2026-11-08 用户拍板 3 → 5：演进到几百条记忆之后，top-3 经常把
    # 「馄饨摊」这种具体场景挤掉，只剩几条泛泛的偏好。5 条大约多 400~600 字，
    # 锚点（第一次/初夜）另算、不占这个名额。
    # 2026-11-10 再放到 7：跨天问「昨天约好的事」时，弱相关的那条常排在
    # 第 6~7 位，5 条正好被切掉。
    PERSONA_RAG_K = max(1, int(os.getenv("PERSONA_RAG_K", "7")))
except ValueError:
    PERSONA_RAG_K = 7
try:
    PERSONA_RAG_MAX_DISTANCE = float(
        os.getenv("PERSONA_RAG_MAX_DISTANCE", "0.66"))
except ValueError:
    PERSONA_RAG_MAX_DISTANCE = 0.66
try:
    PERSONA_RAG_TIMEOUT = float(os.getenv("PERSONA_RAG_TIMEOUT", "2.5"))
except ValueError:
    PERSONA_RAG_TIMEOUT = 2.5
try:
    PERSONA_RAG_INGEST_EVERY = max(
        1, int(os.getenv("PERSONA_RAG_INGEST_EVERY", "5")))
except ValueError:
    PERSONA_RAG_INGEST_EVERY = 5

# ─── 角色卡世界书（2026-11-07）──────────────────────────
#
# 酒馆卡的 `character_book` 自带 `token_budget`，实测两张卡是 500 / 512
# token（约 4 条）。我们把它当参考值而不是上限：本机 token 预算充足，而少
# 注一条就是「她不知道自己在哪」。
#
#   PERSONA_LORE_TOKENS  每轮世界书预算（默认 1200，约 2.4 倍于卡自带值）
#   PERSONA_LORE_RAG=0   关掉「关键词没命中时按语义补条目」那一路
PERSONA_LORE_TOKENS = max(0, int(os.getenv("PERSONA_LORE_TOKENS", "1200") or 1200))
PERSONA_LORE_RAG = os.getenv("PERSONA_LORE_RAG", "1").strip().lower() not in (
    "0", "false", "no", "off")


# ─── 画廊 ───────────────────────────────────────────
#
# 站主磁盘上的图片根目录。**只登记路径，不复制文件**：那 60G 本来就在盘上，
# 画廊是「把磁盘挂出来看」，不是「再存一份」。
#
# 格式：多个用分号隔开，每项 `显示名|绝对路径`（显示名可省，则取目录名）。
# 不用冒号分隔，因为 Windows 盘符本身就带冒号。
def _parse_gallery_roots(raw):
    out = []
    for part in str(raw or "").split(";"):
        part = part.strip()
        if not part:
            continue
        name, _, path = part.partition("|")
        path = (path or name).strip()
        if not path:
            continue
        name = (name if _ else "").strip() or os.path.basename(path.rstrip("\\/")) or path
        out.append((name, path))
    return tuple(out)


GALLERY_ROOTS = _parse_gallery_roots(os.getenv("GALLERY_ROOTS", ""))

# 站主的 QQ：只有它登录能看到「扫描文件夹」「全部作品」这些管理动作。
# 留空 = 管理功能整体关闭（宁可关掉也不猜，猜错了等于把删除权限给了别人）。
GALLERY_OWNER_QQ = os.getenv("GALLERY_OWNER_QQ", "").strip()

# 本机 / 内网直连 5174 打开画廊时免登录，默认落到这个 QQ 身份。
# 只对「不带反代 token、来自回环/私网、无隧道头」的直连生效；5175 群友页、
# 隧道/公网请求不享受，仍按各自登录态隔离。留空 = 关闭本地免登录（fail-closed）。
GALLERY_LOCAL_DEFAULT_QQ = os.getenv("GALLERY_LOCAL_DEFAULT_QQ", "").strip()

# ─── 内置角色卡（2026-11-03 用户要求「创建角色不能动我的默认角色」）──────
#
# 这些 id 对应的卡是随项目一起长出来的（改过人设、定过年龄），用户明确说
# 不能改、不能删。
#
# 两个卡库都要认这份名单：
#   · `persona`（扮演态）→ `agents/qq/characters.json`
#   · `card_maker`（造卡页）→ `state/xingyun_cards.json`
#
# 除了这份名单，卡上带 `"builtin": true` 也算内置——以后想保护新卡，
# 改 json 就行，不用改代码。等全部卡都补上那个字段，这份名单就可以删。
BUILTIN_CARD_IDS = frozenset({
    "izumi_sagiri", "rem", "asuna", "1787749573788", "sister",
    "sister_friend", "childhood_friend", "junior", "senior",
    "big_sister", "mature_woman",
})


# ─── 提示词工坊 ─────────────────────────────────────────
#
# 一个完全自包含的单文件 HTML（别人的工具，原样发出去，一个字都不改）。
# **不复制进 `web/`**：4.6MB 进 git 没意义，而且它按版本号换目录
# （1.3.5 → 1.3.6），配置一行比复制一份好维护。
#
# 留空 = 这个入口整个不存在（返回 404），不会在页面上留一个点不开的链接。
WORKSHOP_HTML = os.getenv("WORKSHOP_HTML", "").strip()

# 多 agent：每个 agent 一个自包含目录（agents/<id>/ 里放 agent.json 配置、
# prompt.md 人设、session.jsonl 会话）。会话文件路径由 app/agents.py 解析，
# 不再有「全局单会话文件」这种东西。
AGENTS_DIR = os.path.join(BASE_DIR, "agents")
DEFAULT_AGENT_ID = os.getenv("DEFAULT_AGENT_ID", "main")

# ─── QQ 接入（NapCat / OneBot 11）─────────────────────
# 适配层是独立进程（app/qq_bot.py），本段配置只在它里面用到；网页端进程
# 仅用到 QQ_ENABLE（决定是否注册 send_qq_message 工具）。
def _env_bool(name, default=False):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "")


def _env_list(name):
    """逗号分隔的字符串列表，去空项。"""
    raw = os.getenv(name, "")
    return [x.strip() for x in raw.split(",") if x.strip()]


QQ_ENABLE = _env_bool("QQ_ENABLE", False)

# NapCat 协议端地址：WS 收事件，HTTP 发消息（WebUI 里要分别启用这两个）
QQ_WS_URL = os.getenv("QQ_WS_URL", "ws://127.0.0.1:3001")
QQ_HTTP_URL = os.getenv("QQ_HTTP_URL", "http://127.0.0.1:3000").rstrip("/")
# OneBot 访问令牌（NapCat 网络配置里设的那个）。空表示不鉴权，仅限本机使用
QQ_TOKEN = os.getenv("QQ_TOKEN", "")

# 协议端的 **WebUI 端口**。NapCat = 6099，SnowLuma = 5099。
#
# 这个口只给看门狗用：:3000 只在登录成功后才监听，光看它分不出「进程没起来」和
# 「起来了但登录态失效」。WebUI 口**登录前就监听**，正好把两者分开。
# 2026-09-30 起协议端可换（SnowLuma 与 NapCat 的 OneBot 端口 3000/3001 完全一致，
# 只有 WebUI 口不同），所以这里改成可配。默认保持 6099，不影响现有部署。
WEBUI_PORT = int(os.getenv("QQ_WEBUI_PORT", "6099"))

# 用哪个 agent 的人设与工具白名单
QQ_AGENT_ID = os.getenv("QQ_AGENT_ID", "qq")

# 触发规则
QQ_PRIVATE_ENABLE = _env_bool("QQ_PRIVATE_ENABLE", True)   # 是否响应私聊
QQ_GROUP_AT_ONLY = _env_bool("QQ_GROUP_AT_ONLY", True)     # 群里必须 @ 才回
QQ_GROUP_KEYWORDS = _env_list("QQ_GROUP_KEYWORDS")         # 群里命中即回（免 @）

# 名单：留空表示不限。黑名单优先于白名单
QQ_WHITELIST_GROUPS = _env_list("QQ_WHITELIST_GROUPS")
QQ_WHITELIST_USERS = _env_list("QQ_WHITELIST_USERS")
QQ_BLACKLIST_USERS = _env_list("QQ_BLACKLIST_USERS")

# 并发：同一条会话线永远串行，这里是跨会话的并行上限。
# agent 一轮可能跑几十秒（生图更久），开太大没什么收益，还容易顶满 LLM 限流
QQ_MAX_CONCURRENCY = int(os.getenv("QQ_MAX_CONCURRENCY", "2"))

# 单轮硬上限：一轮超过这么久还没跑完就放弃（线程留在后台自生自灭，会话线
# 立刻恢复干活）。这是「单群卡死传染」的保险丝——2026-09-27 实测出现过
# runner 卡 ~16 分钟、积压消息全部迟到的事故，且卡点不在任何已设超时的
# 网络调用上。正常一轮（LLM + 工具）远到不了这个数；MAX_TURNS=10 的极端
# 链路重试也撑不到 600s，能被砍掉的只有真卡死的轮次。
QQ_TURN_TIMEOUT = float(os.getenv("QQ_TURN_TIMEOUT", "600"))

# 单条 QQ 消息的字数上限，超出按段落切分成多条发送
QQ_REPLY_MAX_CHARS = int(os.getenv("QQ_REPLY_MAX_CHARS", "700"))

# QQ 机器人长回复从这里起改发为一张聊天记录卡片，避免群聊/私聊刷屏。
# 200 字以内仍作为一条普通消息发送；这里按字符数计算纯文本正文。
QQ_LONG_REPLY_CARD_CHARS = int(os.getenv("QQ_LONG_REPLY_CARD_CHARS", "200"))

# 一条消息里最多处理几张图（超出的只记一句"还有 N 张没看"，不下载）。
# 群里刷图时，每张都要先下载再送一次识图，没有上限就是开口子的花销
QQ_IMAGE_MAX_COUNT = int(os.getenv("QQ_IMAGE_MAX_COUNT", "3"))
# 图片下载超时（秒）。实测腾讯的图床很快，但断连时会一直挂
QQ_IMAGE_TIMEOUT = float(os.getenv("QQ_IMAGE_TIMEOUT", "20"))
# 下载体积上限（字节）。超过就不下——8MB 的图压完也未必划算，直接说明看不到
QQ_IMAGE_MAX_BYTES = int(os.getenv("QQ_IMAGE_MAX_BYTES", str(16 * 1024 * 1024)))

# 被引用的消息带进模型的字数上限。引用是「这一轮问题的上下文」，但它可能是
# 机器人自己的一条长回复，或一张转发了几十条的聊天记录卡——不封顶就会把
# 预算吃光。超出只截断并附一句说明：引用内容只是补充，不该让整轮失败。
QQ_QUOTE_MAX_CHARS = int(os.getenv("QQ_QUOTE_MAX_CHARS", "3000"))

# 每轮结束后的静默窗口，把这段时间内到达的同一会话消息合并成一次处理
# （群里连发几句时，避免逐句各跑一轮 LLM）
QQ_DEBOUNCE_SECONDS = float(os.getenv("QQ_DEBOUNCE_SECONDS", "1.5"))

# 排队合并的上限。静默窗口只是「等连发到齐」，本身不限制攒多少——群里被
# 刷屏时 _pending 会一直涨，合并出来的那一条会长到离谱，一次全灌进模型。
# 所以合并时设两道闸：条数上限（只取最近的 N 条）与字数上限（从最新往前
# 累计，装不下就丢掉更旧的）。两个都 <=0 表示不限制（不建议）。
QQ_PENDING_MAX_ITEMS = int(os.getenv("QQ_PENDING_MAX_ITEMS", "20"))
QQ_PENDING_MAX_CHARS = int(os.getenv("QQ_PENDING_MAX_CHARS", "2000"))

# 群聊短句分条（qq_api.split_chat）：群里真人一条 5~15 字，一条 300 字的
# 回复在群里就是「小作文」，拆成两三句发才像有人在说话。私聊不分。
#   TRIGGER = 短于这个字数且只有一行 → 原样发，拆了反而碎
#   CHARS   = 攒句时每条约多少字（不是硬上限，是攒到超了才断）
#   MAX_PARTS = 一条回复最多拆几条，超出的并进最后一条，绝不刷屏
QQ_CHAT_SPLIT_TRIGGER = int(os.getenv("QQ_CHAT_SPLIT_TRIGGER", "25"))
QQ_CHAT_SPLIT_CHARS = int(os.getenv("QQ_CHAT_SPLIT_CHARS", "18"))
QQ_CHAT_SPLIT_MAX_PARTS = int(os.getenv("QQ_CHAT_SPLIT_MAX_PARTS", "3"))

# 任务回执尾巴带不带「跑图台 / 角色扮演 / 画廊」的入口链接（2026-11-13 用户要求）。
#
# 用户原话：「可以做到每次任务回执给跑图台的最新链接吗？……反正回执是给到消息
# 卡片的，这样大家其实能够直接从回执去进到跑图台的链接」「角色扮演的链接也给吧，
# 画廊也给」。回执本来就是合并转发的卡片，收起来一行，链接藏在里面不占版面。
#
# **必须在回执构造时现读 `friend_site.url()`，绝不能写进 `receipt_note`**：
# Quick Tunnel 每次重启都换域名，写死在设置文本里的地址第二天就是 1033。
# 这条开关只用来一键关掉（隧道没开时也会自动不出链接，见 `_receipt_links`）。
QQ_RECEIPT_LINKS = os.getenv("QQ_RECEIPT_LINKS", "1") not in ("0", "false", "False")

# 回执里跑图台令牌的有效期（小时）。`/跑图台` 指令给的是 6 小时（对齐一次
# 闲聊的时长）；回执是留在聊天记录里给人回头点的，给一天，但不能更长——
# 隧道重启后旧域名本来就打不开了，令牌活再久也没有意义。
QQ_RECEIPT_LINK_TTL_HOURS = int(os.getenv("QQ_RECEIPT_LINK_TTL_HOURS", "24"))

# 群聊背景：被 @ 时顺带把群里最近这几条消息送去，让它知道刚才在聊什么。
# 原先收到群消息、不 @ 就整个丢掉，模型每轮只看得到「有人问了它一句」，
# 所以只能一问一答、像个问答助手。0 表示不带（退回旧行为）。
QQ_CONTEXT_MESSAGES = int(os.getenv("QQ_CONTEXT_MESSAGES", "30"))
# 背景的字数上限，从最新往前累计。群聊刷屏时不封顶会吃光单轮预算。
QQ_CONTEXT_MAX_CHARS = int(os.getenv("QQ_CONTEXT_MAX_CHARS", "1500"))

# ─── 主动接话 ─────────────────────────────────────────
# 让机器人在群里像个人一样自己开口，而不是只在被 @ 时回复。没 @ 也没命中
# 触发词的消息，会先问一次模型「此刻值不值得插一句」，判「接」且过了冷却闸
# 才叫主模型开口。详见 app/interject.py 开头（含为什么不用本地小模型的实测）。
#
# off 完全不做（默认，零开销）；shadow 照常判断、记日志，但不发言——用来
# 观察判得准不准；on 才真的开口。**建议先 shadow 跑一两天**。
QQ_INTERJECT_MODE = os.getenv("QQ_INTERJECT_MODE", "off").strip().lower()

# 只在这些群里生效，留空表示所有群。主动说话说错撤不回来，建议先填一个群。
QQ_INTERJECT_GROUPS = _env_list("QQ_INTERJECT_GROUPS")

# 同一个群两次主动开口的最小间隔（秒）。这是防刷屏的硬闸：判错一次是意外，
# 连着说就是骚扰。0 表示不限制（不建议）。
QQ_INTERJECT_COOLDOWN = int(os.getenv("QQ_INTERJECT_COOLDOWN", "180"))

# 同一个群两次「判断」之间的最小间隔（秒）。判断本身也是一次 API 调用，
# 群聊刷屏时不能每条都问。0 表示不限制（不建议）。
QQ_INTERJECT_MIN_GAP = int(os.getenv("QQ_INTERJECT_MIN_GAP", "15"))

# 判断时看多少条群聊上下文 / 字数上限。窗口要能盖住一个冷却期里攒下的消息，
# 不然冷却结束只能看到最新一条，冷却期的发言全错过了。
QQ_INTERJECT_CONTEXT_MESSAGES = int(
    os.getenv("QQ_INTERJECT_CONTEXT_MESSAGES", "20"))
QQ_INTERJECT_CONTEXT_MAX_CHARS = int(
    os.getenv("QQ_INTERJECT_CONTEXT_MAX_CHARS", "1000"))

# 机器人在群里的名字（跟 agents/<id>/prompt.md 的人设保持一致）。机器人自己
# 发出去的回复会以这个名字记进群聊缓存——主模型靠它认出「哪些是我刚说过的」，
# 认不出来就会换个说法复读上一句。
QQ_BOT_NAME = os.getenv("QQ_BOT_NAME", "小小怪").strip() or "小小怪"

# ─── 长期记忆（群聊摘要） ─────────────────────────────
# 群聊缓存写满裁剪时，把丢掉的那批消息交给模型压成一条「回忆」，按群存进
# agents/<id>/memory/，回复时随群聊背景一起注入——让它记得住以前聊过什么。
# 详见 app/longterm.py。
# 每轮注入最近几条摘要 / 字数上限（从最新往前累计）。条数 0 = 不注入。
QQ_MEMORY_INJECT_LIMIT = int(os.getenv("QQ_MEMORY_INJECT_LIMIT", "10"))
QQ_MEMORY_INJECT_MAX_CHARS = int(os.getenv("QQ_MEMORY_INJECT_MAX_CHARS", "1500"))
# 摘要调用的超时（秒）。在后台线程跑，卡不到聊天主链路，给宽一点没关系。
QQ_MEMORY_DIGEST_TIMEOUT = int(os.getenv("QQ_MEMORY_DIGEST_TIMEOUT", "60"))

# ─── 掉线通知（微信推送） ─────────────────────────────
# 机器人掉线需要扫码时，把二维码推到手机。它自己发不出消息 —— 掉线的号就是
# 发消息的号 —— 所以必须走一个不在 QQ 里的通道。用 PushPlus：手机扫码登录
# https://www.pushplus.plus/ 拿 token 填这里，留空则整个功能关闭。
# 触发点见 app/notify.py：盯 NapCat 的 qrcode.png，一变就推。
NOTIFY_PUSHPLUS_TOKEN = os.getenv("PUSHPLUS_TOKEN", "").strip()
# NapCat 需要人工扫码时会重写这个文件，它的修改时间就是掉线时刻。
NOTIFY_QRCODE_PATH = os.getenv(
    "NAPCAT_QRCODE_PATH", r"D:\AI\NapCat\napcat\cache\qrcode.png").strip()

# 静默告警：连续这么多小时零收发且探活正常 → 推一条「疑似冻结」。
# 抓的是「冻而不掉」（2026-09-27 事故：协议层活着、消息同步停摆，二维码
# 机制完全无感）。半夜安静群会误报，用户拍板宁可误报。0 = 关闭。
NOTIFY_SILENCE_HOURS = float(os.getenv("NOTIFY_SILENCE_HOURS", "4"))

# ── 看门狗的「静默判据」（假在线）──────────────────────────────
# 看门狗的三态探针**探不出「假在线」**：:3000 接口全好、登录态在，只有
# 「腾讯 → QQ 客户端」的下行推送死了（2026-09-29 22:36~22:53 实测）。能观测到的
# 唯一信号是「本该到的消息没到」。所以改看 qq_bot 的静默时长（状态快照里的
# last_activity_ago），超过 WATCHDOG_SILENCE_SECONDS 一条都没有 → 重启当探针。
#
# ⚠️ 重启当探针为什么成立（用户 2026-09-29 的判断，已被日志证实）：
#   自动登录 → 会话本来是好的，就是「群里本来就安静」→ 静默放过、不通知；
#   要扫码   → 会话早被腾讯作废，这正是假在线/掉线的本质 → 推二维码。
# 所以误报的代价只是一次静默重启，真故障却能第一时间暴露。
WATCHDOG_SILENCE_SECONDS = float(os.getenv("WATCHDOG_SILENCE_SECONDS", "1200"))

# 连续静默时两次重启之间的**起步**间隔（秒）。每静默重启一次就翻倍，封顶
# WATCHDOG_SILENCE_MAX_GAP；一旦收到消息立刻清零。
# ⚠️ 没有它就会出事：静默重启成功后 qq_bot 一起重启、静默计时归零，整夜没人
# 说话就变成每 WATCHDOG_SILENCE_SECONDS 杀一次 QQ —— 反过来招风控。
WATCHDOG_SILENCE_COOLDOWN = float(os.getenv("WATCHDOG_SILENCE_COOLDOWN", "3600"))
WATCHDOG_SILENCE_MAX_GAP = float(os.getenv("WATCHDOG_SILENCE_MAX_GAP", "14400"))

# ⚠️ 静默时**要不要真的重启**。默认 0 = **只记日志、不重启**。
#
# 原来是 1（重启当探针），09-30 用户拍板改成默认关。原因是一天 32 次实测：
#
#   静默重启 → 一键启动全部 force → taskkill /IM QQ.exe /F → -q 快速登录
#     → 腾讯判定「刚登过又登」= 异常登录 → 作废会话
#     → 真掉线（tag=下线通知 / 你的账号当前登录已失效）
#     → 又没人说话 → 又静默 → 又重启 …… 死循环
#
# 09-30 硬证据：08:57:50 静默重启（08:57:59 还报过「已有 QQ 适配层在运行」），
# 08:58:55 重连成功，**09:00:57 就掉了线**——间隔 3 分钟。05:37 那次更直接：
# 重启后看门狗自己因为锁冲突退出（05:37:18），机器人反而活下来了。
#
# 所以「假在线」很可能是这个循环**制造**出来的，不是根因。先关掉静默重启，
# 用一天观察真实掉线频率：明显下降 = 推断成立；照旧 1 小时一次 = 真是风控。
# 想恢复老行为把 .env 里设 WATCHDOG_SILENCE_RESTART=1（改完要重启看门狗）。
WATCHDOG_SILENCE_RESTART = os.getenv("WATCHDOG_SILENCE_RESTART", "0") not in ("0", "false", "False", "")

# ── ComfyUI 看门狗分支总闸（2026-09-30）──────────────────
# ⚠️ 默认 0 = 整个 ComfyUI 分支不动作（只探活不重启）。
# 09-30 凌晨它过度重启：05:20/05:51/06:26 各触发一轮（含 1800 秒退避），
# 因为 ComfyUI 是**按需启动、常常故意不开**，看门狗却当成「崩了」。
# 现在默认开启；`comfy_seen` 闩仍保留，只在 ComfyUI 曾经在线后持续失联时执行恢复。
WATCHDOG_COMFY_ENABLED = os.getenv("WATCHDOG_COMFY_ENABLED", "1") not in ("0", "false", "False", "")


# ─── 自定义 LLM 中转站（2026-10-22）─────────────────────────
# 用户在漫画台自己加的中转站（第一家是 relaycore 的 grok-4.5），存在
# `data/custom_providers.json`，启动时合并进 PROVIDERS。
#
# **为什么合并进 PROVIDERS 而不是另开一张表**：`llm.get_effective_config`、
# `model_catalog._fetch`、`/api/providers`、漫画台的两级下拉全都在读这张
# dict。合并进去，这些地方一行都不用改；另开一张表就得在每一处加分支。
#
# 合并是**幂等**的：先摘掉上一次合并进去的那几个（靠 cfg["custom"] 认），
# 再按文件重新加。否则改完一个渠道调一次 reload，PROVIDERS 里就会堆同名旧值，
# 删掉的渠道也永远留在下拉里。
CUSTOM_PROVIDERS_FILE = os.path.join(DATA_DIR, "custom_providers.json")


def load_custom_providers():
    """把自定义渠道合并进 PROVIDERS，返回合并了几个。

    这个函数在模块末尾调用一次；网页上增删改之后由 `app/main.py` 再调，
    所以不重启进程也能让新渠道立刻可用。
    """
    from app import provider_store

    for pid in [k for k, v in PROVIDERS.items() if (v or {}).get("custom")]:
        PROVIDERS.pop(pid, None)

    items = provider_store.load(CUSTOM_PROVIDERS_FILE)
    n = 0
    for pid, cfg in items.items():
        if pid in PROVIDERS:      # 内置 id 优先，绝不覆盖
            continue
        PROVIDERS[pid] = cfg
        n += 1
    return n


# 启动即合并一次。出错只吞掉——自定义渠道是加分项，配置坏了不该让整个进程
# 起不来（它是被 QQ 机器人、网页端、漫画台共同 import 的）。
try:
    CUSTOM_PROVIDER_COUNT = load_custom_providers()
except Exception:                                    # pragma: no cover
    import logging as _logging
    _logging.getLogger("config").warning("自定义渠道加载失败（忽略）", exc_info=True)
    CUSTOM_PROVIDER_COUNT = 0
