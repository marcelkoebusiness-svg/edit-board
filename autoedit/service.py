"""The editing server. It sleeps until the board wakes it, edits what is waiting, sends the results back and goes quiet again.
Settings: BOARD_URL (the Edit board), AUTOEDIT_TOKEN (the same text as on the board), PORT."""
import os, json, time, hashlib, hmac, shutil, subprocess, sys, threading, traceback, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HERE = os.path.dirname(os.path.abspath(__file__))
BOARD = os.environ.get("BOARD_URL", "").rstrip("/"); WORK = os.environ.get("WORK_DIR", "/tmp/autoedit")
TOKEN = hashlib.sha256(os.environ.get("AUTOEDIT_TOKEN", "").encode()).hexdigest() if os.environ.get("AUTOEDIT_TOKEN") else ""
LOCK = threading.Lock(); AGAIN = threading.Event()
log = lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)

def board(path, body, tries=5):
    for n in range(tries):
        try:
            r = urllib.request.Request(BOARD + "/api/auto/worker/" + path, data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN})
            with urllib.request.urlopen(r, timeout=60) as x: return json.load(x)
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429: raise
            err = e
        except Exception as e: err = e
        time.sleep(2 * 2 ** n)
    raise err

def fetch(src, path, tries=4):
    for n in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(src["url"], headers=src.get("headers") or {}), timeout=120) as r, open(path + ".part", "wb") as f: shutil.copyfileobj(r, f, 1 << 20)
            if src.get("size") and os.path.getsize(path + ".part") != int(src["size"]): raise IOError("the download was cut off")
            os.replace(path + ".part", path); return path
        except Exception as e: err = e; time.sleep(3 * 2 ** n)
    raise err

def put(url, path, ctype):
    err = None
    for n in range(4):
        r = subprocess.run(["curl", "-sS", "--fail", "-X", "PUT", "-H", "Content-Type: " + ctype, "-T", path, "--max-time", "900", url], capture_output=True)
        if r.returncode == 0: return
        err = r.stderr.decode()[-200:]; time.sleep(3 * 2 ** n)
    raise IOError("upload failed: " + str(err))

def step(*a, timeout=1500):
    r = subprocess.run([sys.executable, HERE + "/job.py", *a], capture_output=True, timeout=timeout)
    if r.returncode: raise RuntimeError((r.stderr.decode(errors="ignore") or "stopped")[-600:])

class Beat:
    """tells the board every 30 seconds that this job is still alive"""
    def __init__(s, job): s.job, s.stop = job, threading.Event()
    def __enter__(s):
        def go():
            while not s.stop.wait(30):
                try: board("beat", {"job": s.job}, 1)
                except Exception: pass
        threading.Thread(target=go, daemon=True).start(); return s
    def __exit__(s, *a): s.stop.set()

def get_scripts(job, d):
    os.makedirs(d + "/scripts", exist_ok=True)
    for i, s in enumerate(job.get("scripts") or []):
        p = f'{d}/scripts/{"0" if s.get("main") else "1"}_{i}.{s.get("ext", "txt")}'
        try:
            if "text" in s: open(p, "w", encoding="utf8").write(s["text"])
            else: fetch(s["src"], p)
        except Exception as e: log("script source failed", s.get("ext"), e)

def finish(job, d, cid):
    """render one clip, upload it and report"""
    try:
        step("render", d, cid, timeout=1200); R = json.load(open(f"{d}/done_{cid}.json"))
        u = board("upload", {"job": job["id"], "clip": cid, "size": R["size"]})
        put(u["video"]["url"], f"{d}/out/{cid}.mp4", "video/mp4"); put(u["still"]["url"], f"{d}/out/{cid}.jpg", "image/jpeg")
        board("done", {"job": job["id"], "clip": cid, "video": u["video"]["key"], "still": u["still"]["key"], **R}); log("done", cid, R["length"])
    except Exception as e:
        log("clip failed", cid, e); board("failed", {"job": job["id"], "clip": cid, "error": "This video couldn't be made. " + str(e).strip().split("\n")[-1][:140]})
    finally:
        for p in (f"{d}/out/{cid}.mp4", f"{d}/out/{cid}.jpg"):
            if os.path.exists(p): os.remove(p)

def do(job):
    d = f'{WORK}/{job["id"]}'; shutil.rmtree(d, ignore_errors=True); os.makedirs(d + "/raw")
    try:
        with Beat(job["id"]):
            clips = []
            def get(c):
                p = f'{d}/raw/{c["id"]}{c.get("ext") or ".mp4"}'
                try: fetch(c["src"], p); clips.append({"id": c["id"], "file": p})
                except Exception as e: log("download failed", c["id"], e); board("failed", {"job": job["id"], "clip": c["id"], "error": "This raw clip couldn't be downloaded."})
            with ThreadPoolExecutor(3) as ex: list(ex.map(get, job["clips"]))
            order = [c["id"] for c in job["clips"]]; clips.sort(key=lambda c: order.index(c["id"])); json.dump(clips, open(d + "/clips.json", "w"))
            got = {c["id"] for c in clips}; log("job", job["type"], len(clips), "clips")
            if not clips: return
            if job["type"] == "batch":
                get_scripts(job, d)
                todo = {c["id"]: c for c in job["clips"] if c["id"] in got}; ready = [i for i, c in todo.items() if c.get("plan")]     # planned before a restart
                os.makedirs(d + "/plans", exist_ok=True)
                for i in ready: json.dump({**todo[i]["plan"], "raw": next(c["file"] for c in clips if c["id"] == i)}, open(f"{d}/plans/{i}.json", "w"), ensure_ascii=False)
                json.dump([c for c in clips if c["id"] not in ready], open(d + "/clips.json", "w"))
                if len(ready) < len(clips):
                    p = subprocess.Popen([sys.executable, HERE + "/job.py", "plan", d], stderr=open(d + "/plan.log", "w")); seen = 0; t0 = time.time()
                    while True:
                        over = p.poll() is not None; L = open(d + "/planned.jsonl").read().split("\n")[:-1] if os.path.exists(d + "/planned.jsonl") else []
                        for x in L[seen:]:
                            x = json.loads(x); seen += 1
                            if x.get("fatal"): board("noscripts", {"job": job["id"], "error": x["fatal"]}); return
                            if x.get("log"): log("  " + x["log"]); continue
                            if x.get("heard"): board("heard", {"job": job["id"], "clip": x["heard"]})
                            elif x.get("error") or x.get("noscript"): board("failed", {"job": job["id"], **x})
                            else: board("planned", {"job": job["id"], **x}); ready.append(x["clip"])
                        if over: break
                        if time.time() - t0 > 3600: p.kill(); raise RuntimeError("planning took too long")
                        time.sleep(1)
                    if p.returncode: raise RuntimeError(open(d + "/plan.log").read()[-600:])
                for i in ready: finish(job, d, i)
            else:                                                            # one video again, after a fix
                c = job["clips"][0]; cid = c["id"]; os.makedirs(d + "/plans", exist_ok=True)
                if c.get("replan"):
                    get_scripts(job, d); step("replan", d, cid, c["replan"]); x = json.load(open(f"{d}/replan_{cid}.json"))
                    if x.get("noscript"): board("failed", {"job": job["id"], "clip": cid, "error": f'There is no script for {c["replan"]}.'}); return
                    board("planned", {"job": job["id"], **x})
                else: json.dump({**c["plan"], "raw": clips[0]["file"]}, open(f"{d}/plans/{cid}.json", "w"), ensure_ascii=False)
                finish(job, d, cid)
        board("end", {"job": job["id"]})
    finally: shutil.rmtree(d, ignore_errors=True)

def work():
    """one worker at a time; it asks for jobs until there are none left"""
    if not LOCK.acquire(blocking=False): AGAIN.set(); return
    try:
        while True:
            AGAIN.clear()
            try: job = board("next", {}).get("job")
            except Exception as e: log("board unreachable", e); return
            if not job:
                if AGAIN.is_set(): continue
                log("nothing to do, going to sleep"); return
            try: do(job)
            except Exception as e:
                log(traceback.format_exc()[-1500:])
                try: board("crashed", {"job": job["id"], "error": str(e)[-300:]})
                except Exception: pass
    finally: LOCK.release()

class H(BaseHTTPRequestHandler):
    def log_message(s, *a): pass
    def say(s, code, o):
        b = json.dumps(o).encode(); s.send_response(code); s.send_header("Content-Type", "application/json"); s.send_header("Content-Length", str(len(b))); s.end_headers(); s.wfile.write(b)
    def do_GET(s): s.say(200, {"ok": True, "busy": LOCK.locked()}) if s.path == "/healthz" else s.say(404, {})
    def do_POST(s):
        n = int(s.headers.get("Content-Length") or 0); s.rfile.read(min(n, 10000))
        if not TOKEN or not hmac.compare_digest(s.headers.get("Authorization", ""), "Bearer " + TOKEN): return s.say(401, {"error": "token"})
        if s.path != "/wake": return s.say(404, {})
        threading.Thread(target=work, daemon=True).start(); s.say(200, {"ok": True})

class V6(ThreadingHTTPServer):
    """Railway's private network uses IPv6"""
    import socket; address_family = socket.AF_INET6
    def server_bind(s):
        s.socket.setsockopt(41, 26, 0); super().server_bind()
if __name__ == "__main__":
    if not BOARD or not TOKEN: log("BOARD_URL or AUTOEDIT_TOKEN is missing: the board can't reach this server yet")
    shutil.rmtree(WORK, ignore_errors=True); os.makedirs(WORK, exist_ok=True); port = int(os.environ.get("PORT", 8080)); log("editing server on port", port)
    try: srv = V6(("::", port), H)
    except OSError: srv = ThreadingHTTPServer(("0.0.0.0", port), H)          # no IPv6 here
    srv.serve_forever()
