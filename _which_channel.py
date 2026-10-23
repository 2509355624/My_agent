# -*- coding: utf-8 -*-
"""从 ComfyUI 产出的 PNG 里读回真正被提交的工作流，判断这张图是哪个渠道跑的。

ComfyUI 会把**实际提交的 API 工作流**整段塞进 PNG 的 `prompt` tEXt 块，
所以这是唯一可信的来源——比翻我自己的日志可靠（日志会漏、会串）。

用法：
    python _which_channel.py D:\\AI\\ComfyUI\\output\\Anima_00145_.png
"""
import json
import struct
import sys


def read_png_text(path):
    """返回 PNG 里所有 tEXt/iTXt 块的 {关键字: 文本}。"""
    out = {}
    with open(path, "rb") as f:
        if f.read(8) != b"\x89PNG\r\n\x1a\n":
            raise ValueError("不是 PNG 文件")
        while True:
            head = f.read(8)
            if len(head) < 8:
                break
            length, ctype = struct.unpack(">I4s", head)
            data = f.read(length)
            f.read(4)  # CRC
            if ctype == b"tEXt":
                k, _, v = data.partition(b"\x00")
                out[k.decode("latin-1")] = v.decode("latin-1")
            elif ctype == b"iTXt":
                # keyword\0 compflag compmethod lang\0 translated\0 text
                k, _, rest = data.partition(b"\x00")
                compflag = rest[:1]
                rest = rest[2:]  # compflag + compmethod
                _lang, _, rest = rest.partition(b"\x00")
                _trans, _, text = rest.partition(b"\x00")
                if compflag == b"\x00":
                    out[k.decode("latin-1")] = text.decode("utf-8", "replace")
            if ctype == b"IEND":
                break
    return out


def base_file(wf, ref):
    """顺着 model 引用走到最底下的加载器，返回它加载的底模文件名。"""
    seen = set()
    while isinstance(ref, list) and ref:
        nid = str(ref[0])
        if nid in seen or nid not in wf:
            return "?"
        seen.add(nid)
        nd = wf[nid]
        inp = nd["inputs"]
        if nd["class_type"] == "UNETLoader":
            return inp.get("unet_name", "?")
        if nd["class_type"] in ("LoraLoader", "LoraLoaderModelOnly"):
            ref = inp.get("model")
        elif nd["class_type"] == "CheckpointLoaderSimple":
            return inp.get("ckpt_name", "?")
        else:
            return "<%s>" % nd["class_type"]
    return "?"


def main(path):
    txt = read_png_text(path)
    if "prompt" not in txt:
        print("这张 PNG 里没有 prompt 块，无法判断（可能是别处产出的）")
        return 1
    wf = json.loads(txt["prompt"])

    unets = sorted({nd["inputs"].get("unet_name") for nd in wf.values()
                    if nd["class_type"] == "UNETLoader"})
    # SDXL 渠道（vivid）没有 UNETLoader，底模在 CheckpointLoaderSimple 里。
    # 只打 UNET 的话它会显示成 "-"，看着像「认不出渠道」。
    ckpts = sorted({nd["inputs"].get("ckpt_name") for nd in wf.values()
                    if nd["class_type"] == "CheckpointLoaderSimple"})
    loras = sorted({nd["inputs"].get("lora_name") for nd in wf.values()
                    if nd["class_type"] in ("LoraLoader", "LoraLoaderModelOnly")})
    ks = [(nid, nd["inputs"].get("model"), nd["inputs"].get("steps"),
           nd["inputs"].get("denoise"), nd["inputs"].get("sampler_name"))
          for nid, nd in sorted(wf.items(), key=lambda x: int(x[0]))
          if nd["class_type"] == "KSampler"]
    lat = [nd["inputs"] for nd in wf.values()
           if nd["class_type"] == "EmptyLatentImage"]
    up = [nd["inputs"] for nd in wf.values()
          if nd["class_type"] == "LatentUpscaleBy"]

    print("文件      : %s" % path)
    print("节点总数  : %d" % len(wf))
    print("底模(UNET): %s" % (unets or "-"))
    if ckpts:
        print("底模(CKPT): %s" % ckpts)
    print("LoRA      : %s" % (loras or "-"))
    for nid, ref, steps, den, samp in ks:
        print("KSampler %-3s model=%-10s steps=%-3s denoise=%-5s %s"
              % (nid, ref, steps, den, samp))
        print("           └ 顺链到底模 = %s" % base_file(wf, ref))
    # miao 这类渠道**没有 KSampler**（采样在自定义节点内部），只打 KSampler
    # 的话上面几行全是空的，看着像「认不出来」。这里补一条。
    for nid, nd in sorted(wf.items(), key=lambda x: int(x[0])):
        if nd["class_type"] != "BatchPromptImageGenerator":
            continue
        i = nd["inputs"]
        print("BatchGen %-3s %sx%s steps=%-3s cfg=%-3s %s/%s denoise=%s"
              % (nid, i.get("width"), i.get("height"), i.get("steps"),
                 i.get("cfg"), i.get("sampler_name"), i.get("scheduler"),
                 i.get("denoise")))
        print("           └ hires=%s %sx%s denoise=%s steps=%s | seed=%s"
              % (i.get("enable_hires"), i.get("hires_width"),
                 i.get("hires_height"), i.get("hires_denoise"),
                 i.get("hires_steps"), i.get("seed")))
    if lat:
        print("画布      : %sx%s" % (lat[0]["width"], lat[0]["height"]))
    if up:
        print("放大      : scale_by=%s" % up[0].get("scale_by"))
    upm = [nd["inputs"].get("model_name") for nd in wf.values()
           if nd["class_type"] == "UpscaleModelLoader"]
    if upm:
        print("超分模型  : %s" % upm)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
