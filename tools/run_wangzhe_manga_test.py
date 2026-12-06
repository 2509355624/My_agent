import json
import time
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:5174"
PROMPT_PATH = r"D:\AI\agent_my_test\web\实测_moss8\wangzhe_color_manga_prompt.txt"
OUTPUT = r"D:\AI\agent_my_test\web\实测_moss8\wangzhe_color_manga.png"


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
    with open(PROMPT_PATH, encoding="utf-8") as handle:
        prompt = handle.read().strip()
    submitted = request("/api/gen/submit", {"skill": "moss8", "prompt": prompt})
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
    try:
        with urllib.request.urlopen(BASE + "/api/gen/img?" + query, timeout=60) as response:
            image = response.read()
    except Exception as exc:
        print("proxy fetch failed:", type(exc).__name__, flush=True)
        filename = file_ref.split("/", 1)[-1]
        subfolder = file_ref.rsplit("/", 1)[0]
        q = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": "output"})
        with urllib.request.urlopen("http://127.0.0.1:8188/view?" + q, timeout=60) as response:
            image = response.read()
    with open(OUTPUT, "wb") as handle:
        handle.write(image)
    print("saved:", OUTPUT, len(image), flush=True)


if __name__ == "__main__":
    main()
