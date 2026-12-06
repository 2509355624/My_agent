# -*- coding: utf-8 -*-
"""把 miao 渠道（SDXL 皮肤质感）打成一个可搬走的交付包。

给另一个机器人装上用。只打包**资源 + 配置**，不含底模（用户自己去下）。

包内结构：
    skills/miao/                 渠道本体（SKILL.md + API 格式 workflow.json）
    workflows/                   ComfyUI UI 版工作流（miao.json 生产用 / miao2.json 备选）
    models/loras/                3 个 LoRA 源文件
    models/upscale_models/       2x 超分模型（链上必需，顺手带上）
    custom_nodes/                ComfyUI-BatchPromptGenerator（workflow.json 依赖）
    tools/_sync_comfy_workflow.py 重新同步脚本
    安装教程.md / MANIFEST.txt

用法：
    python tools/build_miao_pack.py [--out dist] [--no-zip] [--zip-only]
"""

import argparse
import hashlib
import os
import shutil
import sys
import zipfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMFY = r"D:/AI/ComfyUI_v037"
BACKUP = r"D:/AI/ComfyUI-backup"

TAG = "miao_pack_" + datetime.now().strftime("%Y%m%d")

# (包内相对路径, 源绝对路径)
FILES = [
    ("skills/miao/SKILL.md", os.path.join(ROOT, "skills/miao/SKILL.md")),
    ("skills/miao/workflow.json", os.path.join(ROOT, "skills/miao/workflow.json")),
    ("workflows/miao.json", os.path.join(COMFY, "user/default/workflows/miao.json")),
    ("workflows/miao2.json", os.path.join(COMFY, "user/default/workflows/miao2.json")),
    ("tools/_sync_comfy_workflow.py", os.path.join(ROOT, "_sync_comfy_workflow.py")),
]
for _lora in (
    "add_contrast_XL.safetensors",
    "add_saturation_XL.safetensors",
    "facial expression style v2.1.safetensors",
):
    FILES.append(("models/loras/" + _lora, os.path.join(BACKUP, "models/loras", _lora)))
for _meta in ("add_contrast_XL.safetensors.weilin-info.json",
              "add_saturation_XL.safetensors.weilin-info.json"):
    FILES.append(("models/loras/" + _meta, os.path.join(BACKUP, "models/loras", _meta)))
FILES.append((
    "models/upscale_models/2x_Ani4Kv2_G6i2_Compact_107500.pth",
    os.path.join(BACKUP, "models/upscale_models/2x_Ani4Kv2_G6i2_Compact_107500.pth"),
))

# 目录型来源：整棵拷，跳过缓存
DIRS = [
    ("custom_nodes/ComfyUI-BatchPromptGenerator",
     os.path.join(COMFY, "custom_nodes/ComfyUI-BatchPromptGenerator")),
]
SKIP_DIR_NAMES = {"__pycache__", ".git", ".github", ".idea", ".vscode"}
SKIP_SUFFIX = (".pyc", ".pyo", ".log")


README = """# miao 渠道 · 安装教程

生成时间：{stamp}

**miao = SDXL「皮肤质感」渠道**（用户口径：「这个其实就是皮肤质感滑嫩」）。
底模 + 3 个 LoRA + 两段采样 + 2x 超分，最终出 **3072×4608**。

> 本包**不含底模**（用户自己下载）。其余全在里面，解压照下表落位即可。

---

## 包内结构 → 目标位置

| 包内路径 | 目标位置 | 说明 |
|---|---|---|
| `skills/miao/` | `<机器人根>/skills/miao/` | 整个目录拷过去，**目录名必须叫 miao**（渠道 id = 目录名） |
| `workflows/miao.json` | `ComfyUI/user/default/workflows/` | UI 版，生产用（BatchPromptImageGenerator + hires） |
| `workflows/miao2.json` | 同上 | UI 版备选：标准 KSampler 单段，同底模同 LoRA，降级用 |
| `models/loras/*.safetensors` | `ComfyUI/models/loras/` | 3 个 LoRA，文件名**一个字都别改** |
| `models/upscale_models/2x_Ani4Kv2_G6i2_Compact_107500.pth` | `ComfyUI/models/upscale_models/` | 2x 超分，链上必需 |
| `custom_nodes/ComfyUI-BatchPromptGenerator/` | `ComfyUI/custom_nodes/` | `BatchPromptImageGenerator` 节点来源 |
| `tools/_sync_comfy_workflow.py` | `<机器人根>/` | 以后改完 UI 版要重新同步时用 |

## 一、底模（自己下）

`miaomiaoRealskin_epsV13.safetensors`（SDXL，约 6.5 GB）→ `ComfyUI/models/checkpoints/`

⚠️ 本机同系列还有 `_anima13` / `_cknEPSVE10` 两个版本，**这个渠道只用 epsV13**，别下错。

## 二、LoRA（本包已带，无需下载）

| 文件 | 大小 | strength_model | 作用 |
|---|---|---|---|
| `add_contrast_XL.safetensors` | 57.4 MB | **-1**（负强度） | 降对比 |
| `add_saturation_XL.safetensors` | 57.4 MB | 0.2 | 轻微提饱和 |
| `facial expression style v2.1.safetensors` | 170.1 MB | 0.8 | 表情风格 |

三个都要放 `ComfyUI/models/loras/` 根下（不要建子目录，`lora_name` 写的是裸文件名）。

## 三、自定义节点

`ComfyUI-BatchPromptGenerator` 提供 `BatchPromptImageGenerator`（采样在这个节点**内部**，
所以这份工作流里**没有 KSampler**）。没有它，工作流一打开就是一片红。

包内那份是可用的现成版本，直接整个目录放进 `custom_nodes/` 后重启 ComfyUI 即可。

## 四、机器人侧接线（先确认代码里有没有，没有才补）

如果目标机就是同一份代码（`agent_my_test` / 大大怪），**下面 5 处本来就都在，跳过本节**。
核实命令（在机器人根目录跑）：

```bash
grep -n '"miao"' app/direct_gen.py app/gen_api.py
grep -n 'cunny|miao' app/direct_gen.py
```

| # | 文件 | 位置 | 内容 |
|---|---|---|---|
| 1 | `app/direct_gen.py` | `_FIXED_CHAN` 字典（约 L281） | `"cunny": "cunny", "miao": "miao",` |
| 2 | `app/direct_gen.py` | `_FIXED_CHAN_RE` 正则（约 L385） | `\\|sd\\|qwen-hd\\|qwen\\|nffa\\|nai\\|cunny\\|miao\\|moss...` |
| 3 | `app/direct_gen.py` | 渠道菜单（约 L918） | `"【★miao】miao\\n"` + L854 的说明行 |
| 4 | `app/gen_api.py` | 渠道白名单（约 L77） | `... "cunny", "miao", "jank", "nffa")` |
| 5 | `app/image_jobs.py` | `SKILL_TIMEOUTS` | **不要加 miao**，留空表 → 走全局 `IMAGE_GEN_TIMEOUT=180` |

其中 1、2 是**硬门槛**：缺了这两处，机器人根本认不出「miao」这个词，连点名的机会都没有。
3、4 只影响提示词和网页端列表，可以先不补。

`skills/` 是**目录扫描**自动注册的（`app/skills.py` 找 `SKILL.md` / `skill.md`），
所以拷完目录不用改任何清单文件。skills 是热加载，机器人不重启也能识别新目录——
但如果它启动时就缓存了渠道列表，重启一次最稳。

## 五、参数口径（照抄，别调）

| 项 | 值 |
|---|---|
| 主采样 | 1024×1536 / **45 步** / cfg 6 / dpmpp_2m + karras / denoise 1 |
| hires 第二遍 | 1536×2304（底图 1.5×）/ 20 步 / **denoise 0.4** |
| 2x 超分 | `2x_Ani4Kv2_G6i2_Compact_107500.pth` → 输出 3072×4608 |
| 负面词 | 写死在 `CLIPTextEncode`（节点 7），推走 `realistic / 3d / heavy shadow / sharp eyeliner` 和一堆眼妆词 —— **这是「滑嫩」的一半来源，别动** |
| 队列优先级 | 普通（1），frontmatter 不写 `priority` |
| 图生图 | **不支持**：没有 `workflow_i2i.json`，也不在 `_I2I_SKILLS` 里 |

## 六、耗时（本机实测）

| 配置 | 耗时 |
|---|---|
| 单段无 hires（1024×1536，33.66 s，ComfyUI 日志实测） | 33.7 s |
| hires 1080×1920 | 51.5 s |
| hires 1536×2304（**生产配置**） | 预估 60~70 s（未坐实，装完第一次跑请核对日志 `Prompt executed in`） |

全局超时 180 s，余量够。

## 七、三个坑

1. **重新同步会把 hires 改回 1080×1920。**
   UI 版 `miao.json` 的 `enable_hires` 现在是开着的，但 hires 尺寸是 **1080×1920**；
   生产口径 1536×2304 **只写在 `skills/miao/workflow.json` 里**。
   要重新同步就先在 UI 里把 hires 改成 1536×2304 再保存，否则同步后手工补回
   `hires_width/hires_height`。
   同步命令（`--prefix ""` 必带，否则报「没识别出触发词前缀」）：
   ```
   python _sync_comfy_workflow.py miao miao --prefix "" --drop 55 \\
       --ui-dir "D:/AI/ComfyUI_v037/user/default/workflows" --write
   ```

2. **`--drop 55` 必带。** 节点 55 是 `EnvString`，读 `DEEPSEEK_API_KEY`，**没接任何下游**，
   但环境变量没设时它会直接抛错，让整个渠道报一个毫不相关的错。

3. **正面提示词不在 `CLIPTextEncode.text` 里。** 这份工作流没有 KSampler，正向词进
   `BatchPromptImageGenerator.multi_prompts`，上游是 `PrimitiveStringMultiline`（节点 37）
   的 `value` —— 占位符 `__MULTI_PROMPTS__` 就写在那儿。改提示词别改错节点。

## 八、装完怎么验

1. ComfyUI 重启后，把 `workflows/miao.json` 拖进去 → 三个 LoRA 下拉、底模、超分模型
   **都能选到**（能选到 = 路径都对）。
2. 点运行，看日志出现 `Prompt executed in XX seconds`，输出 3072×4608。
3. 机器人里发：`miao 一个女孩`
   期望：回一张 3072×4608，耗时 60~70 秒。
4. 如果机器人不认这个词（当成普通聊天），回第 4 节补代码接线。

## 九、校验

`MANIFEST.txt` 里是每个文件的字节数 + sha256，拷完可以核对：

```bash
python -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" <文件>
```
"""


def sha256(path, chunk=4 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def walk_dir(src):
    out = []
    for base, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
        for n in names:
            if n.endswith(SKIP_SUFFIX):
                continue
            full = os.path.join(base, n)
            rel = os.path.relpath(full, src).replace("\\", "/")
            out.append((rel, full))
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"))
    ap.add_argument("--no-zip", action="store_true")
    ap.add_argument("--zip-only", action="store_true",
                    help="打完 zip 后删掉解压目录，dist 里只留 zip")
    args = ap.parse_args()

    stage = os.path.join(args.out, TAG)
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    os.makedirs(stage, exist_ok=True)

    manifest = []
    total = 0
    missing = []

    for rel, src in FILES:
        if not os.path.isfile(src):
            missing.append(src)
            continue
        dst = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        size = os.path.getsize(dst)
        total += size
        manifest.append((rel, size, sha256(dst)))
        print("  + %-62s %9.2f MB" % (rel, size / 1e6))

    for rel_dir, src_dir in DIRS:
        if not os.path.isdir(src_dir):
            missing.append(src_dir)
            continue
        for sub, src in walk_dir(src_dir):
            dst = os.path.join(stage, rel_dir, sub)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            size = os.path.getsize(dst)
            total += size
            manifest.append((rel_dir + "/" + sub, size, sha256(dst)))
        print("  + %-62s (dir)" % rel_dir)

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(os.path.join(stage, "安装教程.md"), "w", encoding="utf-8") as f:
        f.write(README.format(stamp=stamp))

    with open(os.path.join(stage, "MANIFEST.txt"), "w", encoding="utf-8") as f:
        f.write("# miao 渠道搬运包文件清单  %s\n" % stamp)
        f.write("# 格式: sha256  bytes  path\n")
        for rel, size, h in manifest:
            f.write("%s  %12d  %s\n" % (h, size, rel))

    print("\n共 %d 个文件，%.2f MB" % (len(manifest), total / 1e6))
    if missing:
        print("!! 缺失源文件：")
        for m in missing:
            print("   ", m)
        return 1

    if not args.no_zip:
        zpath = stage + ".zip"
        if os.path.exists(zpath):
            os.remove(zpath)
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for base, _dirs, names in os.walk(stage):
                for n in names:
                    full = os.path.join(base, n)
                    rel = os.path.relpath(full, stage).replace("\\", "/")
                    # 大权重已压缩过，直接 store 省时间
                    if os.path.getsize(full) > 10 << 20:
                        zi = zipfile.ZipInfo.from_file(full, TAG + "/" + rel)
                        zi.compress_type = zipfile.ZIP_STORED
                        with open(full, "rb") as fh, z.open(zi, "w") as dst:
                            shutil.copyfileobj(fh, dst)
                    else:
                        z.write(full, TAG + "/" + rel)
        zsize = os.path.getsize(zpath)
        print("zip: %s  %.2f MB" % (zpath, zsize / 1e6))
        # 自检
        with zipfile.ZipFile(zpath) as z:
            bad = z.testzip()
            cnt = len(z.namelist())
        print("zip 自检: %d 项, %s" % (cnt, "全部可读" if bad is None else "损坏 " + bad))

        if args.zip_only:
            shutil.rmtree(stage, ignore_errors=True)
            left = sorted(os.listdir(args.out))
            print("已删解压目录，dist 现剩：%s" % left)
    return 0


if __name__ == "__main__":
    sys.exit(main())
