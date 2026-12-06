import json
import time
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:5174"
PROMPT = r"""<|artist|>fkey
{"summary":{"meta":["comic","single","digital_painting"],"canvas":"single","caption":"A vertical black-and-white Japanese manga page with exactly four clean panels, thin white gutters, monochrome ink lineart, delicate screentone shading, expressive faces, consistent characters across panels, no words, no letters, no speech bubbles, no captions, no text, no watermark."},"items":[{"label":"character","caption":"Top horizontal wide panel: extreme close-up of the upper face of the same short-haired young person, only the wide eyes, eyebrows, forehead and a little hair visible, centered composition, startled expression, white background with sparse speed lines, no border text.","bbox":[-760,-500,-430,500]},{"label":"character","caption":"Largest middle panel occupying most of the page width: overhead view of a bright bedroom or lounge with a large round rug and bookshelves along the right wall. Five young adult friends are lying and sitting around the rug in a loose radial arrangement, all fully visible and separated: a short-haired person lying on their back near the center, a dark-haired woman sitting at the left edge, a light-haired woman reclining beside her, a dark-haired woman kneeling at the upper-right, and a long-haired woman reclining near the lower-right. Relaxed everyday clothing, natural nonsexual poses, clear separation between every body and limb, detailed floorboards and furniture in the background.","bbox":[-410,-500,360,500]},{"label":"character","caption":"Bottom-left small panel: the short-haired central person sits beside a dark-haired woman on the rug, both leaning toward each other in a quiet intimate conversation, three-quarter view, cropped close enough to show their faces and upper bodies, the same clothing and hair as in the middle panel.","bbox":[390,-500,675,-70]},{"label":"character","caption":"Bottom-right large panel: close-up diagonal composition of the long-haired woman reclining across the foreground on the rug while the short-haired person lies beside her, their faces close at the right side of the frame, one hand resting gently on the other person’s shoulder, tender surprised expressions, hair and clothing flowing across the panel, the same characters and outfits as the middle panel.","bbox":[350,-35,760,500]}],"bbox_coord_space":"abs_centralized","bbox_format":"yxyx"}"""


def request(path, payload=None, timeout=30):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read())


def main():
    submitted = request("/api/gen/submit", {"skill": "moss8", "prompt": PROMPT})
    print(json.dumps(submitted, ensure_ascii=False), flush=True)
    if not submitted.get("ok"):
        raise SystemExit(submitted.get("error") or "submit failed")
    job_id = submitted["job"]["id"]
    deadline = time.time() + 1200
    last = None
    file_ref = None
    while time.time() < deadline:
        time.sleep(5)
        status = request("/api/gen/status")
        job = next((item for item in status.get("jobs", [])
                    if item.get("id") == job_id), None)
        state = job.get("state") if job else "missing"
        if state != last:
            print("state:", state, flush=True)
            last = state
        if state == "done":
            file_ref = job.get("file")
            break
        if state == "error":
            raise SystemExit(job.get("error") or "generation failed")
    if not file_ref:
        raise SystemExit("generation timeout")
    print("file:", file_ref, flush=True)
    query = urllib.parse.urlencode({"f": file_ref})
    with urllib.request.urlopen(BASE + "/api/gen/img?" + query, timeout=60) as response:
        image = response.read()
    output = r"D:\AI\agent_my_test\web\实测_moss8\no_text_manga_page.png"
    with open(output, "wb") as handle:
        handle.write(image)
    print("saved:", output, len(image), flush=True)


if __name__ == "__main__":
    main()
