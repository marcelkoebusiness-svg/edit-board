"""One step of the work, run as its own process so the memory is given back when it's done.
  job.py plan   JOBDIR            listen to every clip, find its script, decide the whole edit -> JOBDIR/planned.json
  job.py replan JOBDIR CLIP CODE  plan one clip again with another script
  job.py render JOBDIR CLIP       make the video, check it, make a still -> JOBDIR/done_CLIP.json"""
import sys, os, json, re, glob, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import airlearn as A

NAMES = {v: k.capitalize() for k, v in A.LANG.items()}
MAXLEN = 25.0
def words(t): return len(re.findall(r"\w+", t))
def clean_hook(t): return re.sub(r"\s+", " ", A.EMOJI.sub("", t or "")).strip()

def issues_of(plan, rep, note, scripts, code):
    """what Marcel should look at, worst first. Small repairs that went fine are 'fixed' and don't need him."""
    out, fixed = [], []
    m = re.search(r"the hook on screen belongs to (air\d+)", note)
    if m:
        o = scripts.get(m.group(1), {}); h = clean_hook(o.get("hook") or o.get("caption", "").split("#")[0])[:70]; l = NAMES.get(plan["lang"], "")
        out.append(dict(kind="hook", tag="Wrong hook on screen", why=(f'The bar says "{h}", but ' if h else "The bar belongs to another video: ") + (f"you speak {l}." if l and o.get("lang") != plan["lang"] else f"you say the script of {code}.")))
    elif "CODE NOT CERTAIN" in note:
        x = re.search(r"second choice (air\d+)", note)
        out.append(dict(kind="code", tag="Check the air code", why=f"It looks like {code}, but I'm not sure." + (f" It could also be {x.group(1)}." if x else "")))
    big = [x for x in rep["missing"] if words(x["line"]) >= 3 and len(A.norm(x["line"])) > 7 or A.CJK(x["line"]) and len(x["line"]) > 4]
    total = max(1, len({x["line"] for x in rep["missing"]}) + len(plan["caps"]))
    if big: out.append(dict(kind="missing", tag="Line missing" if len(big) == 1 else f"{len(big)} lines missing", why=("The line " if len(big) == 1 else "The lines ") + ", ".join(f'"{x["line"][:60]}"' for x in big[:3]) + (" is" if len(big) == 1 else " are") + " not in this clip, so I left " + ("it" if len(big) == 1 else "them") + " out."))
    small = [x["line"] for x in rep["missing"] if x not in big]
    if small: fixed.append("Not in the clip, so left out: " + ", ".join(f'"{x[:40]}"' for x in small))
    long_ = [x for x in rep["unsure"] if x["e"] - x["b"] > .7 and len(A.norm(x["heard"])) > 6]
    if long_: out.append(dict(kind="extra", tag="Not in the script", why=f'I heard "{long_[0]["heard"][:70]}", which isn\'t in the script. It has no caption.'))
    if rep["shots_unsure"]: out.append(dict(kind="shots", tag="Check your lips", why="I wasn't sure which shots are your face. Check that your lips match your voice."))
    if len(rep["weak"]) >= 3 and len(rep["weak"]) > .3 * max(1, len({c[0] for c in plan["caps"]})): out.append(dict(kind="weak", tag="Hard to hear", why="Several lines were hard to understand. Check if the captions fit your words."))
    n = lambda *w: sum(c["why"] in w for c in rep["cuts"])
    if n("stammer", "false start"): fixed.append(f'{n("stammer", "false start")} stammer{"s" if n("stammer", "false start") > 1 else ""} cut')
    if n("said twice", "failed take"): fixed.append("A line said twice: the extra one is cut")
    return out, fixed

def rows_of(plan, times):
    """the caption list for the Fix screen: who says it, the texts and how long it takes"""
    return [dict(who="You" if w == "ME" else "AI", text=c[0], en=c[1] or "", t=t, sec=s, cut=False) for (_, *c), w, (t, s) in zip(plan["caps"], plan["who"], times)]

def times_of(plan):
    S, _, _ = A.timeline(plan); f = lambda x: A.fr(x)
    def m(t):
        acc = 0; x = f(t)
        for a, b in S:
            if x < a: return acc / 60
            if x < b: return (acc + x - a) / 60
            acc += b - a
        return acc / 60
    tot = sum(b - a for a, b in S) / 60; end = tot - (S[-1][1] - S[-1][0]) / 60 if plan.get("reaction") else tot
    ts = [m(c[0]) for c in plan["caps"]] + [end]
    return [(round(a, 2), round(max(0, b - a), 2)) for a, b in zip(ts, ts[1:])], round(tot, 1)

def load_scripts(d):
    main, rest = {}, {}
    for f in sorted(glob.glob(d + "/scripts/*")):
        got = A.parse_scripts([f]); (main if os.path.basename(f).startswith("0") else rest).update(got)
    return main, rest                                                        # main = the script file that lay next to the clips

def pack(d, cid, plan, rep, code, conf, note, scripts):
    os.makedirs(d + "/plans", exist_ok=True); plan["code"] = cid
    json.dump(plan, open(f"{d}/plans/{cid}.json", "w"), ensure_ascii=False)
    iss, fixed = issues_of(plan, rep, note, scripts, code); t, tot = times_of(plan)
    return dict(clip=cid, code=code, conf=conf, lang=plan["lang"], plan=plan, issues=iss, fixed=fixed, rows=rows_of(plan, t), length=tot)

def plan(d):
    os.chdir(d); clips = json.load(open("clips.json")); main, rest = load_scripts(d); both = {**rest, **main}; out = open("planned.jsonl", "a")
    def say(x): out.write(json.dumps(x, ensure_ascii=False) + "\n"); out.flush()
    if not both: say(dict(fatal="No scripts found")); return
    heard, ids = {}, {}; T = [time.time()]
    def lap(n): T.append(time.time()); say(dict(log=f'{n} {T[-1]-T[-2]:.0f}s'))
    lap(f'start, {A.NT} of {os.cpu_count()} processors')
    A.parakeet(); lap('load speech model')
    for c in clips:
        f = c["file"]; ids[f] = c["id"]
        try: heard[f] = A.listen(f); assert heard[f]["S"], "no speech found"
        except Exception as e: heard.pop(f, None); say(dict(clip=c["id"], error=f"This clip couldn't be read ({str(e)[:80]}).")); continue
        say(dict(heard=c["id"]))
    raws = list(heard)
    if not raws: return
    lap('listen'); M = A.match_clips(raws, main or both, heard); lap('match')
    poor = [f for f in raws if M[f][1] < .45] if main and rest else []       # not in that day's file: look in the whole doc
    if poor:
        for f, r in A.match_clips(poor, both, heard).items():
            if r[1] > M[f][1] + .08: M[f] = r
    for f in sorted(raws, key=lambda f: (both[M[f][0]]["lang"] in A.PK, both[M[f][0]]["lang"] or "")):       # same language together: the big model loads once
        code, conf, note, _ = M[f]; cid = ids[f]
        if conf < .2: say(dict(clip=cid, noscript=True, heard=heard[f]["text"][:200])); continue
        try:
            p, r = A.plan_clip(f, both[code], cid, heard[f]); say(pack(d, cid, p, r, code, conf, note, both)); lap(f'plan {code} {p["lang"]}')
        except Exception as e:
            import traceback; traceback.print_exc(); say(dict(clip=cid, error=f"The edit of this clip failed ({str(e)[:80]})."))

def replan(d, cid, code):
    os.chdir(d); main, rest = load_scripts(d); both = {**rest, **main}; f = next(c["file"] for c in json.load(open("clips.json")) if c["id"] == cid)
    if code not in both: json.dump(dict(noscript=True), open(f"replan_{cid}.json", "w")); return
    h = A.listen(f); p, r = A.plan_clip(f, both[code], cid, h); json.dump(pack(d, cid, p, r, code, 1, "", both), open(f"replan_{cid}.json", "w"), ensure_ascii=False)

def render(d, cid):
    os.chdir(d); A.build(cid); out = f"out/{cid}.mp4"
    if not os.path.exists(f"tmp/{cid}/r.json") or not os.path.exists(out): raise SystemExit("render failed")
    R, bad = A.check_one(cid); P = json.load(open(f"plans/{cid}.json")); L = R["tot"] / 60; iss = []
    if any("swapped" in b for b in bad):                                     # it opened on the other shot than expected: turn it around and make it again
        P["start"] = "phone" if P.get("start", "face") == "face" else "face"; json.dump(P, open(f"plans/{cid}.json", "w"), ensure_ascii=False); A.build(cid); R, bad = A.check_one(cid); L = R["tot"] / 60
    real = [b for b in bad if not b.startswith(("very short", "starts late")) and not (b.startswith("long pauses") and all(float(x) < .7 for x in re.findall(r", ([\d.]+)\)", b)))]
    if real: iss.append(dict(kind="check", tag="Check this one", why="My check found: " + "; ".join(real)[:160] + "."))
    if L > MAXLEN: iss.append(dict(kind="long", tag=f"{L:.1f} seconds", why="It is over 25 seconds."))
    t = min(1.2, L / 3); A.run("ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", out, "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", f"out/{cid}.jpg")
    json.dump(dict(length=round(L, 1), issues=iss, start=P.get("start", "face"), size=os.path.getsize(out)), open(f"done_{cid}.json", "w"), ensure_ascii=False)

if __name__ == "__main__":
    {"plan": plan, "replan": replan, "render": render}[sys.argv[1]](*[os.path.abspath(sys.argv[2])] + sys.argv[3:])
