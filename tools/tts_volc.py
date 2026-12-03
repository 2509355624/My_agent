# -*- coding: utf-8 -*-
"""豆包（火山）TTS 2.0 最小调用：单句合成 + 字级字幕时间戳。

凭据在 state/control/tts_volc.json（state/ 不入 git）。
用法：
  python tools/tts_volc.py "要合成的话" girl out.mp3
  python tools/tts_volc.py "要合成的话" narrator out.mp3
返回 mp3 + 同名 .subs.json（enable_subtitle 的字幕时间戳，毫秒）。
接口：/api/v3/tts/unidirectional（HTTP chunked，旧版控制台鉴权
X-Api-App-Id + X-Api-Access-Key + X-Api-Resource-Id: seed-tts-2.0）。
"""
import base64
import json
import os
import sys
import uuid

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF = os.path.join(ROOT, "state", "control", "tts_volc.json")


def load_conf():
    with open(CONF, encoding="utf-8") as f:
        return json.load(f)


def synth(text, role, out_path, speech_rate=0):
    c = load_conf()
    speaker = c["voice_girl"] if role == "girl" else c["voice_narrator"]
    headers = {
        "X-Api-App-Id": c["app_id"],
        "X-Api-Access-Key": c["access_token"],
        "X-Api-Resource-Id": c["resource_id"],
        "X-Api-Request-Id": str(uuid.uuid4()),
        "Content-Type": "application/json",
    }
    body = {
        "user": {"uid": "comic2video"},
        "req_params": {
            "text": text,
            "speaker": speaker,
            "audio_params": {
                "format": "mp3",
                "sample_rate": 24000,
                "speech_rate": speech_rate,
                "enable_subtitle": True,
            },
        },
    }
    r = requests.post(c["endpoint"], headers=headers, json=body,
                      stream=True, timeout=(15, 120))
    if r.status_code != 200:
        raise RuntimeError("HTTP %s: %s | %s" % (
            r.status_code, r.headers.get("X-Tt-Logid", ""), r.text[:400]))
    audio = bytearray()
    subs, events = [], []
    for line in r.iter_lines():
        if not line:
            continue
        s = line.decode("utf-8", "replace").strip()
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s or s == "[DONE]":
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        code = obj.get("code", 0)
        if code not in (0, 20000000):
            raise RuntimeError("API code=%s msg=%s" % (code, obj.get("message")))
        if isinstance(obj.get("data"), str) and obj["data"]:
            audio.extend(base64.b64decode(obj["data"]))
        # 字幕在 chunked 模式走 `sentence` 字段（不是文档 SSE 例子里的
        # TTSSubtitle 事件）：words[].startTime/endTime 单位是**秒**。
        # 同一句会先回一次 words=[] 的占位，再回带词的完整版，取最后一份。
        sen = obj.get("sentence")
        if isinstance(sen, dict) and sen.get("words"):
            subs = [sen]
        if obj.get("subtitle"):
            subs.append(obj["subtitle"])
        if obj.get("event"):
            events.append(obj["event"])
    if not audio:
        raise RuntimeError("没收到音频字节；events=%s" % events[:10])
    with open(out_path, "wb") as f:
        f.write(audio)
    sp = os.path.splitext(out_path)[0] + ".subs.json"
    with open(sp, "w", encoding="utf-8") as f:
        json.dump({"text": text, "speaker": speaker, "subtitle": subs},
                  f, ensure_ascii=False, indent=1)
    return out_path, sp, len(audio)


if __name__ == "__main__":
    text, role, out = sys.argv[1], sys.argv[2], sys.argv[3]
    p, sp, n = synth(text, role, out)
    print("OK %s (%.1fKB) subs=%s" % (p, n / 1024, sp))
