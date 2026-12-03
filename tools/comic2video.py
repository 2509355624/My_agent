# -*- coding: utf-8 -*-
"""漫画任务 → 竖屏短视频（第一版：无声，验证时间轴/字幕/推镜/画幅）。

用法（在项目根跑）：
  python tools/comic2video.py plan  comics/C20261128-02_妹妹的秘密
  python tools/comic2video.py build comics/C20261128-02_妹妹的秘密

- 素材用 raw/（无字底图），不用 final/（气泡字会和新字幕打架）。
- 口播稿 = script.md 每格的 标签1/标签2（旁白，我）+ 气泡（台词，按（女）/（我）分）。
- 无声版时长按字数估：4.5 字/秒，句间 0.25s，格首尾留白。
  第二版接豆包 TTS 后，这些估值全部被真实毫秒时间戳替换，结构不变。
- 输出 1080×1920：底图 2:3 居中，上下用同图模糊填充（不留死黑）；
  每格缓慢推镜 1.00→1.06；字幕 ASS：旁白在上方、台词在下方。
- 纯 ffmpeg/CPU，不碰 ComfyUI，不占显存，与生图队列互不影响。
"""
import json
import os
import re
import subprocess
import sys

FPS = 30
W, H = 1080, 1920
FG_W = 1080                      # 前景宽；高按比例（1232×1840 → 1080×1612）
CHARS_PER_SEC = 4.5
MIN_LINE_SEC = 1.4
LINE_GAP = 0.25
PANEL_HEAD = 0.35
PANEL_TAIL = 0.45
ZOOM_END = 1.06

FFMPEG = "ffmpeg"


def parse_script(task_dir):
    """script.md → [{no, lines:[{text, role}]}]，role: narrator / girl / me"""
    with open(os.path.join(task_dir, "script.md"), encoding="utf-8") as f:
        text = f.read()
    panels = []
    for m in re.finditer(r"^## (\d+)\s*$(.*?)(?=^## |\Z)", text, re.M | re.S):
        no, body = m.group(1), m.group(2)
        lines = []
        for lm in re.finditer(r"^标签\d*[:：]\s*(.+)$", body, re.M):
            lines.append({"text": lm.group(1).strip(), "role": "narrator"})
        bm = re.search(r"^气泡\d*[:：]\s*(.+)$", body, re.M)
        if bm:
            raw = bm.group(1).strip()
            sm = re.match(r"^[（(](.+?)[）)]\s*(.*)$", raw)
            if sm:
                who, said = sm.group(1), sm.group(2)
                role = "girl" if "女" in who or "妹" in who else "me"
            else:
                said, role = raw, "girl"
            lines.append({"text": said, "role": role})
        panels.append({"no": no, "lines": lines})
    return panels


def ff_dur(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True)
    return float(r.stdout.strip())


def audio_path(task_dir, no, idx):
    return os.path.join(task_dir, "video", "audio", "%s_%d.mp3" % (no, idx))


def do_tts(task_dir):
    """42 句逐句合成（断点续跑：文件在就跳过），再用真实时长重建时间轴。"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import tts_volc
    panels = parse_script(task_dir)
    os.makedirs(os.path.join(task_dir, "video", "audio"), exist_ok=True)
    for p in panels:
        for i, ln in enumerate(p["lines"]):
            out = audio_path(task_dir, p["no"], i)
            if os.path.exists(out):
                continue
            tts_volc.synth(ln["text"], ln["role"], out)
            print("tts %s_%d %s %s" % (p["no"], i, ln["role"], ln["text"][:16]))
    return make_plan(task_dir, use_audio=True)


def make_plan(task_dir, use_audio=False):
    panels = parse_script(task_dir)
    t = 0.0
    for p in panels:
        p["start"] = round(t + PANEL_HEAD, 3)
        cur = p["start"]
        for i, ln in enumerate(p["lines"]):
            if use_audio:
                dur = ff_dur(audio_path(task_dir, p["no"], i))
            else:
                dur = max(MIN_LINE_SEC,
                          len(re.sub(r"\s", "", ln["text"])) / CHARS_PER_SEC)
            ln["start"] = round(cur, 3)
            ln["end"] = round(cur + dur, 3)
            cur = ln["end"] + LINE_GAP
        p["end"] = round(cur - LINE_GAP + PANEL_TAIL, 3)
        p["dur"] = round(p["end"] - t, 3)
        t = p["end"]
    plan = {"fps": FPS, "size": [W, H], "total": round(t, 3),
            "voiced": use_audio, "panels": panels}
    vdir = os.path.join(task_dir, "video")
    os.makedirs(vdir, exist_ok=True)
    with open(os.path.join(vdir, "timeline.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)
    print("plan: %d 格 %d 句，估时 %.1fs → %s" % (
        len(panels), sum(len(p["lines"]) for p in panels), t,
        os.path.join(vdir, "timeline.json")))
    return plan


def ts(sec):
    h = int(sec // 3600); m = int(sec % 3600 // 60); s = sec % 60
    return "%d:%02d:%05.2f" % (h, m, s)


def make_ass(plan, path):
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narr,Microsoft YaHei,42,&H00FFFFFF,&H00FFFFFF,&H00202020,&H80000000,-1,0,0,0,100,100,0,0,1,2.4,0,8,60,60,96,1
Style: Girl,Microsoft YaHei,48,&H00C8F0FF,&H00FFFFFF,&H00202020,&H80000000,-1,0,0,0,100,100,0,0,1,2.6,0,2,60,60,150,1
Style: Me,Microsoft YaHei,48,&H00FFFFFF,&H00FFFFFF,&H00202020,&H80000000,-1,0,0,0,100,100,0,0,1,2.6,0,2,60,60,150,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    rows = []
    for p in plan["panels"]:
        for ln in p["lines"]:
            style = {"narrator": "Narr", "girl": "Girl", "me": "Me"}[ln["role"]]
            text = ln["text"].replace("\n", "\\N")
            rows.append("Dialogue: 0,%s,%s,%s,,0,0,0,,%s" % (
                ts(ln["start"]), ts(ln["end"]), style, text))
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(head + "\n".join(rows) + "\n")


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    if r.returncode != 0:
        raise RuntimeError("ffmpeg 失败：%s\n%s" % (" ".join(cmd[:6]), r.stderr[-1500:]))


def build(task_dir):
    vdir = os.path.join(task_dir, "video")
    with open(os.path.join(vdir, "timeline.json"), encoding="utf-8") as f:
        plan = json.load(f)
    make_ass(plan, os.path.join(vdir, "subs.ass"))
    voiced = plan.get("voiced")
    segs = []
    for p in plan["panels"]:
        img = os.path.join(task_dir, "raw", "%s_raw.png" % p["no"])
        seg = os.path.join(vdir, ("segv_%s.mp4" if voiced else "seg_%s.mp4") % p["no"])
        segs.append(seg)
        if os.path.exists(seg):
            print("seg %s 已存在，跳过" % p["no"])
            continue
        frames = max(1, int(p["dur"] * FPS))
        fg_h = int(round(FG_W * 1840 / 1232 / 2)) * 2
        vf = (
            "[0:v]scale=%d:-2,zoompan=z='1+%.4f*on/%d'"
            ":x='iw/2-(iw/zoom)/2':y='ih/2-(ih/zoom)/2'"
            ":d=1:s=%dx%d:fps=%d[fg];"
            "[0:v]scale=%d:%d:force_original_aspect_ratio=increase,"
            "crop=%d:%d,boxblur=24:2[bg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
        ) % (FG_W * 2, ZOOM_END - 1.0, frames, FG_W, fg_h, FPS, W, H, W, H)
        cmd = [FFMPEG, "-y", "-loop", "1", "-i", img]
        if voiced:
            # 每句按时间轴 adelay 后 amix（normalize=0 不压音量），补静音到格长
            parts, tags = [], []
            for i, ln in enumerate(p["lines"]):
                cmd += ["-i", audio_path(task_dir, p["no"], i)]
                ms = int(round((ln["start"] - p["start"] + PANEL_HEAD) * 1000))
                parts.append("[%d:a]adelay=%d:all=1[a%d]" % (i + 1, ms, i))
                tags.append("[a%d]" % i)
            vf += ";" + ";".join(parts) + ";" + "".join(tags) + (
                "amix=inputs=%d:normalize=0:duration=longest,"
                "apad,atrim=0:%.3f[a]" % (len(tags), p["dur"]))
        cmd += ["-filter_complex", vf, "-map", "[v]"]
        if voiced:
            cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
        cmd += ["-t", "%.3f" % p["dur"], "-r", str(FPS),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", seg]
        run(cmd)
        print("seg %s  %.2fs" % (p["no"], p["dur"]))
    lst = os.path.join(vdir, "concat.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for s in segs:
            f.write("file '%s'\n" % os.path.basename(s))
    joined = os.path.join(vdir, "joinedv.mp4" if voiced else "joined.mp4")
    run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", lst,
         "-c", "copy", joined])
    out = os.path.join(vdir, "voiced.mp4" if voiced else "silent.mp4")
    ass = os.path.join(vdir, "subs.ass").replace("\\", "/").replace(":", "\\:")
    cmd = [FFMPEG, "-y", "-i", joined, "-vf", "ass='%s'" % ass,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
    if voiced:
        cmd += ["-c:a", "copy"]
    cmd.append(out)
    run(cmd)
    print("DONE %s (%.1fs)" % (out, plan["total"]))
    return out


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    cmd, tdir = sys.argv[1], os.path.abspath(sys.argv[2])
    if cmd == "plan":
        make_plan(tdir)
    elif cmd == "tts":
        do_tts(tdir)
    elif cmd == "build":
        build(tdir)
    elif cmd == "voice":
        do_tts(tdir)
        build(tdir)
    elif cmd == "all":
        make_plan(tdir)
        build(tdir)
    else:
        print("未知子命令", cmd)
        sys.exit(1)
