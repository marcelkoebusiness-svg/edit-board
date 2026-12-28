"""
Caption campaigns (Krea, Manus, Teamily, ...).

No scripts and no codes: every video dropped in the campaign's folder is posted,
one per time slot, and gets the next caption from the campaign's caption list.
Airlearn keeps using engine.build_plan (scripts + #air codes).
"""
import datetime as dt
import hashlib
import json
import os
import re
import time
from zoneinfo import ZoneInfo

import engine

CAMPAIGNS_DIR = os.path.join(engine.ROOT, "Campaigns")
AIRLEARN = {"id": "airlearn", "name": "Airlearn", "type": "scripts"}

DEFAULT_CAMPAIGNS = [
    {"id": "krea", "name": "Krea", "zernio_groups": ["Krea"]},
    {"id": "manus", "name": "Manus", "zernio_groups": ["Manus"]},
    {"id": "teamily", "name": "Teamily", "zernio_groups": ["Teamily"]},
]
CAMPAIGN_DEFAULTS = {
    "type": "captions", "zernio_groups": [], "first_post_time": "18:00", "timezone": "Asia/Ho_Chi_Minh",
    "minutes_between_posts": 60, "posts_per_day": 3, "split_platforms": False, "captions": [], "next_caption": 0, "caption_seed": 0, "youtube_title_max": 100,
}


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "campaign"


def _raw():
    s = engine.load_settings()
    if "campaigns" not in s:
        s["campaigns"] = [dict(c) for c in DEFAULT_CAMPAIGNS]
        _write(s)
    return s


def _write(s):
    with open(engine.SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)


def list_campaigns():
    out = [dict(AIRLEARN, name=engine.load_settings().get("brand", "Airlearn"))]
    for c in _raw()["campaigns"]:
        out.append({"id": c["id"], "name": c["name"], "type": "captions"})
    return out


def get(cid):
    for c in _raw()["campaigns"]:
        if c["id"] == cid:
            full = dict(CAMPAIGN_DEFAULTS)
            # time zone and first post follow Airlearn's settings unless set for this campaign
            base = engine.load_settings()
            full["timezone"] = base.get("timezone", full["timezone"])
            full["first_post_time"] = base.get("first_post_time", full["first_post_time"])
            full.update(c)
            return full
    return None


def folders(cid):
    """(drop folder, posted folder) for a campaign."""
    if cid in (None, "", "airlearn"):
        return engine.INBOX, engine.POSTED
    c = get(cid)
    base = os.path.join(CAMPAIGNS_DIR, c["name"] if c else cid)
    inbox, posted = os.path.join(base, "1 - Drop videos here"), os.path.join(base, "2 - Posted")
    os.makedirs(inbox, exist_ok=True)
    os.makedirs(posted, exist_ok=True)
    return inbox, posted


def save(cid, new):
    """Updates one caption campaign's settings (creates it when cid is new)."""
    s = _raw()
    camps = s["campaigns"]
    c = next((x for x in camps if x["id"] == cid), None)
    if c is None:
        name = (new.get("name") or "").strip()
        if not name:
            raise ValueError("Give the campaign a name.")
        cid = slug(name)
        if any(x["id"] == cid for x in camps) or cid == "airlearn":
            raise ValueError(f"There is already a campaign called {name}.")
        c = {"id": cid, "name": name, "zernio_groups": [name]}
        camps.append(c)
    if "name" in new and new["name"].strip():
        c["name"] = new["name"].strip()
    if "zernio_groups" in new:
        groups = new["zernio_groups"]
        if isinstance(groups, str):
            groups = groups.split(",")
        c["zernio_groups"] = [g.strip() for g in groups if g.strip()]
    for k in ("first_post_time", "timezone"):
        if new.get(k):
            c[k] = new[k]
    if new.get("caption_seed") not in (None, ""):
        c["caption_seed"] = int(new["caption_seed"])
    if new.get("posts_per_day") not in (None, ""):
        c["posts_per_day"] = min(24, max(1, int(new["posts_per_day"])))
    if new.get("minutes_between_posts") not in (None, ""):
        c["minutes_between_posts"] = max(1, int(new["minutes_between_posts"]))
    if "views_goal" in new:
        c["views_goal"] = max(0, int(new.get("views_goal") or 0))
    if "pin_comment" in new:
        c["pin_comment"] = str(new.get("pin_comment") or "").strip()[:500]
    if "split_platforms" in new:
        c["split_platforms"] = bool(new["split_platforms"])
    if "order" in new:
        c["order"] = [str(x) for x in (new["order"] or [])]
    if "captions" in new:
        caps = new["captions"]
        if isinstance(caps, str):
            caps = split_captions(caps)
        c["captions"] = [x.strip() for x in caps if x.strip()]
        if c.get("next_caption", 0) >= max(1, len(c["captions"])):
            c["next_caption"] = 0
    ZoneInfo(c.get("timezone", CAMPAIGN_DEFAULTS["timezone"]))
    _write(s)
    folders(cid)
    return cid


def split_captions(text):
    """Captions are separated by an empty line (so one caption may span several lines)."""
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip())
    return [b.strip() for b in blocks if b.strip()]


def advance_caption(cid, n):
    s = _raw()
    for c in s["campaigns"]:
        if c["id"] == cid and c.get("captions"):
            c["next_caption"] = (c.get("next_caption", 0) + n) % len(c["captions"])
    _write(s)


def video_format(name):
    """'jobless 2.mov' -> 'jobless', 'tier 1 .mov' -> 'tier', 'IMG_0042.MOV' -> 'img'."""
    stem = os.path.splitext(name)[0].strip().lower()
    base = re.sub(r"[\s_\-#.]*\(?\d+\)?\s*$", "", stem).strip(" _-.")
    return base or stem


def mix_formats(names):
    """Round-robin over formats, so the same format doesn't land on the same day:
    jobless 1, tier 1, watch this 1, worth 1, jobless 2, tier 2, ..."""
    groups = {}
    for n in sorted(names, key=lambda x: (video_format(x), [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", x.lower())])):
        groups.setdefault(video_format(n), []).append(n)
    if len(groups) <= 1:
        return sorted(names, key=str.lower)
    out, queues = [], list(groups.values())
    while any(queues):
        for q in queues:
            if q:
                out.append(q.pop(0))
    return out


def mix_by(ids, label):
    """mix_formats for items that aren't plain file names: label(id) gives the name whose format counts."""
    by_name = {}
    for i in ids:
        by_name.setdefault(label(i), []).append(i)
    out = []
    for n in mix_formats(list(by_name)):
        out += by_name[n]
    return out


def find_posted(cid, name):
    """Folder (relative to the campaign's Posted folder) that holds a posted file, newest first."""
    _, posted = folders(cid)
    try:
        days = sorted((d for d in os.listdir(posted) if os.path.isdir(os.path.join(posted, d)) and d != "removed"),
                      reverse=True)
    except OSError:
        return None
    for d in days:
        if os.path.isfile(os.path.join(posted, d, name)):
            return d
    return None


# Two versions of one video: "hook 1 captions.mov" (Instagram) and "hook 1 clean.mov" (TikTok and the rest)
CLEAN_WORDS = re.compile(r"(?<![a-z])((?:no|without|wo|w[\s_\-]*o|zonder|sans|non)[\s_\-]*(?:cap(?:tion)?s?|sub(?:title)?s?|text|txt)|uncaptioned|unsubbed|unsubtitled|clean|raw|tiktok|tt)(?![a-z])", re.I)
IG_WORDS = re.compile(r"(?<![a-z])((?:with|w)?[\s_\-]*(?:cap(?:tion)?s?|sub(?:title)?s?)|(?:with|w)[\s_\-]*text|captioned|subbed|subtitled|ig|insta|instagram)(?![a-z])", re.I)


def version_side(name):
    """('clean' | 'ig' | None, base name without the version word)."""
    stem = os.path.splitext(name)[0]
    for side, rx in (("clean", CLEAN_WORDS), ("ig", IG_WORDS)):
        if rx.search(stem):
            base = re.sub(r"[\s_\-]+", " ", rx.sub(" ", stem)).strip(" _-.()").lower()
            return side, base or stem.lower()
    return None, stem.lower()


def pair_versions(names):
    """Returns ({base: {"ig": file, "clean": file}}, [(file, reason)]).
    A file without a version word counts as the captions version when it has a 'no cap' partner:
    same name ('hook 1' + 'hook 1 no cap'), or when there's just one of each left over."""
    pairs, plain, bad = {}, {}, []
    for n in names:
        side, base = version_side(n)
        if not side:
            plain[base] = n
            continue
        slot = pairs.setdefault(base, {})
        if side in slot:
            bad.append((n, f"There are two '{'captions' if side == 'ig' else 'clean'}' versions of \"{base}\". "
                           "Keep one."))
            continue
        slot[side] = n
    # 'hook 1' + 'hook 1 no cap'
    for base, sides in pairs.items():
        if "clean" in sides and "ig" not in sides and base in plain:
            sides["ig"] = plain.pop(base)
    # just one 'no cap' file and one other file left: they belong together
    lone_clean = [b for b, sd in pairs.items() if "clean" in sd and "ig" not in sd]
    lone_ig = [(b, sd["ig"]) for b, sd in pairs.items() if "ig" in sd and "clean" not in sd] + \
              [(b, f) for b, f in plain.items()]
    if len(lone_clean) == 1 and len(lone_ig) == 1:
        b_ig, f_ig = lone_ig[0]
        pairs[lone_clean[0]]["ig"] = f_ig
        pairs.pop(b_ig, None) if b_ig != lone_clean[0] else None
        plain.pop(b_ig, None)
        if b_ig in pairs and b_ig != lone_clean[0] and "clean" not in pairs[b_ig]:
            pairs.pop(b_ig)
        # name the pair after the file with the most name in it
        cb = lone_clean[0]
        if cb in ("", "no cap") or len(b_ig) > len(cb):
            pairs[b_ig] = pairs.pop(cb)
    for base, f in plain.items():
        bad.append((f, "Can't tell which version this is. Put 'no cap' in the name of the version without "
                       "captions (TikTok), e.g. 'hook 1' and 'hook 1 no cap'."))
    complete = {}
    for base, sides in pairs.items():
        if "ig" in sides and "clean" in sides:
            complete[base] = sides
        else:
            missing = "clean (TikTok)" if "ig" in sides else "captions (Instagram)"
            for f in sides.values():
                bad.append((f, f"The {missing} version of \"{base}\" is missing. Drop both versions."))
    return complete, bad


def schedule_pair(key, item, targets, c, date_str, inbox):
    """One video, two versions: Instagram gets the captions version, every other platform the clean one."""
    ig = [t for t in targets if t["platform"] == "instagram"]
    rest = [t for t in targets if t["platform"] != "instagram"]
    ids = []
    for tgts, f in ((ig, item["file"]), (rest, item["file_clean"])):
        if not tgts:
            continue
        one = dict(item, file=f, key=f"{item['key']}:{'ig' if f == item['file'] else 'clean'}")
        ids.append(engine.schedule_item(key, one, tgts, c, date_str, inbox))
    if not ids:
        raise engine.ZernioError("The Zernio group has no Instagram or TikTok account.")
    return ",".join(ids)


def move_posted(name, date_str, inbox, posted):
    dest = os.path.join(posted, date_str)
    os.makedirs(dest, exist_ok=True)
    target, n = os.path.join(dest, name), 2
    while os.path.exists(target):
        b, e = os.path.splitext(name)
        target, n = os.path.join(dest, f"{b} ({n}){e}"), n + 1
    if os.path.exists(os.path.join(inbox, name)):
        os.replace(os.path.join(inbox, name), target)


def _fp(path):
    k = (path, os.path.getmtime(path), os.path.getsize(path))
    if k not in engine._FP_CACHE:
        engine._FP_CACHE[k] = engine._fingerprint(path)
    return engine._FP_CACHE[k]


def file_key(cid, name, path):
    return f"{cid}:{name}:{os.path.getsize(path)}"


def build_plan(cid, date_str=None, time_str=None, skipped=()):
    c = get(cid)
    inbox, _ = folders(cid)
    issues, plan, held = [], [], []
    skipped = set(skipped)
    date_str = date_str or engine.default_date(c)
    time_str = time_str or c["first_post_time"]
    groups = c["zernio_groups"]
    caps = c["captions"]

    if not groups:
        issues.append({"level": "error", "text": "No Zernio group set for this campaign. Add one in Settings."})
    if not caps:
        issues.append({"level": "error", "text": "No captions yet. Type at least one caption in the Captions box below."})

    log = engine.load_log()
    done = {e["key"] for e in log}
    # exact same video (same content, any file name): already posted in this campaign, or dropped twice
    posted_fps = {e["fp"] for e in log if e.get("fp") and e.get("campaign") == cid}
    _, posted_dir = folders(cid)
    try:   # posted videos that moved to R2 still count
        with open(os.path.join(engine.ROOT, "app", "archive.json"), encoding="utf-8") as f:
            rel = os.path.relpath(posted_dir, engine.ROOT)
            posted_fps |= {a["fp"] for a in json.load(f) if a.get("fp") and a.get("root") == rel}
    except (OSError, ValueError):
        pass
    for root, dirs, files in os.walk(posted_dir):
        dirs[:] = [d for d in dirs if d not in ("removed", "old scripts")]   # removed with ×: not posted
        for f in files:
            if os.path.splitext(f)[1].lower() in engine.VIDEO_EXT:
                posted_fps.add(_fp(os.path.join(root, f)))
    seen_fp, fp_of = {}, {}
    vids = []
    for name in sorted(os.listdir(inbox), key=str.lower):
        p = os.path.join(inbox, name)
        if name.startswith(".") or not os.path.isfile(p):
            continue
        if os.path.splitext(name)[1].lower() not in engine.VIDEO_EXT:
            if not name.endswith(".part"):
                held.append({"file": name, "key": None, "code": None,
                             "reason": "Not a video (only .mp4 and .mov are posted)."})
            continue
        key = file_key(cid, name, p)
        if key in done:
            held.append({"file": name, "key": key, "code": None,
                         "reason": "This exact file was already posted before, so it won't be posted again."})
            continue
        if f"{cid}:{name}" in skipped:
            held.append({"file": name, "key": f"{cid}:{name}", "code": None, "reason": "Skipped by you.",
                         "skipped": True})
            continue
        fp = _fp(p)
        if fp in posted_fps:
            held.append({"file": name, "key": key, "code": None,
                         "reason": "This exact video was already posted before (maybe under another name), "
                                   "so it won't be posted again."})
            continue
        if fp in seen_fp:
            held.append({"file": name, "key": key, "code": None,
                         "reason": f"Exact copy of {seen_fp[fp]}, so it would be the same video twice. Remove it."})
            continue
        seen_fp[fp] = name
        fp_of[name] = fp
        vids.append((name, key))

    split = bool(c.get("split_platforms"))
    pair_of = {}
    if split:
        pairs, bad = pair_versions([n for n, _ in vids])
        for f, why in bad:
            held.append({"file": f, "key": None, "code": None, "reason": why})
        vids = []
        for base, sides in sorted(pairs.items()):
            sizes = [os.path.getsize(os.path.join(inbox, sides[k])) for k in ("ig", "clean")]
            key = f"{cid}:pair:{base}:{sizes[0]}:{sizes[1]}"
            if key in done:
                held.append({"file": sides["ig"], "key": key, "code": None,
                             "reason": "This video was already posted before, so it won't be posted again."})
                continue
            if f"{cid}:{base}" in skipped:
                held.append({"file": sides["ig"], "key": f"{cid}:{base}", "code": None, "reason": "Skipped by you.",
                             "skipped": True})
                continue
            pair_of[base] = sides
            vids.append((base, key))

    tz = ZoneInfo(c["timezone"])
    # posts of this campaign that are scheduled but not out yet: shown in the schedule, so new videos can be
    # mixed in between them and you can drag them around (their new time is sent to Zernio). One account
    # group only, and not the ones going out in the next 20 minutes.
    sched = {}
    if len(groups) == 1:
        lock = dt.datetime.now(tz) + dt.timedelta(minutes=20)
        for e in log:
            if e.get("campaign") != cid or e.get("group") != groups[0] or not e.get("post_id") \
                    or "?" in str(e["post_id"]) or e.get("file_clean"):
                continue
            try:
                w = dt.datetime.fromisoformat(e["when"]).astimezone(tz)
            except (KeyError, ValueError):
                continue
            if w > lock:
                sched["sched:" + str(e["post_id"])] = (e, w)

    # order: the order you dragged into place first, then the rest mixed by format
    # (already scheduled posts only join the mix when there are new videos; otherwise they keep their times)
    keys = dict(vids)
    label = lambda i: sched[i][0]["file"] if i in sched else i  # noqa: E731
    all_ids = list(keys) + list(sched)
    saved = [n for n in c.get("order", []) if n in all_ids]
    rest = [n for n in all_ids if n not in saved]
    if keys:
        rest = mix_by(rest, label)
    else:
        rest.sort(key=lambda i: sched[i][1])
    order = saved + rest
    vids = [(n, keys.get(n)) for n in order]

    h, m = map(int, time_str.split(":"))
    start = dt.datetime.combine(dt.date.fromisoformat(date_str), dt.time(h, m), tzinfo=tz)
    step = dt.timedelta(minutes=c["minutes_between_posts"])
    n_groups = max(1, len(groups))
    start_cap = c.get("next_caption", 0)
    per_day = max(1, int(c.get("posts_per_day", 3)))
    now = dt.datetime.now(tz)
    # times already taken on the same accounts (this campaign or any other posting to the same Zernio group)
    used = {}
    for e in engine.load_log():
        try:
            used.setdefault(e["group"], set()).add(dt.datetime.fromisoformat(e["when"]).astimezone(tz))
        except (KeyError, ValueError):
            pass

    early = engine.earliest_start(tz)
    notes_shift = []
    day_count = engine.posts_per_day(cid, tz)

    def slots(g):
        """Free posting times for one group: per_day a day, starting on the chosen date.
        Today: times that already passed move up to 'from now on', keeping the spacing (also past midnight)."""
        day = 0
        while True:
            base = start + dt.timedelta(days=day)
            if day and start.date() == early.date():      # started today (e.g. "Now"): later days at the normal time
                fh, fm = map(int, c.get("first_post_time", "18:00").split(":"))
                base = base.replace(hour=fh, minute=fm)
            if base.date() == early.date() and base < early:
                if not notes_shift:
                    notes_shift.append((base.strftime("%H:%M"), early.strftime("%H:%M")))
                base = early
            room = per_day - day_count.get((g, base.date().isoformat()), 0)   # never more than per_day a day
            # a little past midnight is fine (22:40, 23:40, 00:40), the next day starts fresh
            day_end = dt.datetime.combine(base.date() + dt.timedelta(days=1), dt.time(3, 0), tzinfo=tz)
            t = base
            while room > 0 and t < day_end:
                if t < early:
                    t = early
                    continue
                near = [u for u in used.get(g, ()) if abs(t - u) < step]
                if near:                       # too close to a post that's already planned: go after it
                    t = max(near) + step
                    continue
                used.setdefault(g, set()).add(t)
                room -= 1
                yield t
                t += step
            day += 1

    gens = {g: slots(g) for g in (groups or ["?"])}
    seed = c.get("caption_seed", 0)
    last_pick = {}
    # times: the scheduled posts keep theirs in the pool, new videos get free ones; then handed out in order
    n_new = sum(1 for n, _ in vids if n not in sched)
    if sched:
        pool = sorted([w for _, w in sched.values()] + [next(gens[groups[0]]) for _ in range(n_new)])
    i_new = 0
    for i, (name, key) in enumerate(vids):
        if sched:
            g, when = groups[0], pool[i]
        else:
            g = groups[i % n_groups] if groups else "?"
            when = next(gens[g])
        day_no = (when.date() - start.date()).days
        if name in sched:
            e, was = sched[name]
            moved = abs((when - was).total_seconds()) >= 60
            plan.append({
                "key": e["key"], "scheduled": True, "post_id": e["post_id"], "skip_key": None,
                "file": e["file"], "posted_dir": find_posted(cid, e["file"]), "order_id": name,
                "zernio": not find_posted(cid, e["file"]),    # the file left the disk: show it from Zernio
                "title": e["file"], "code": "", "version": 1, "group": g, "group_index": 0, "header": "",
                "slot": i + 1, "language": "", "caption": "", "caption_no": 0, "moved": moved,
                "was": was.isoformat(), "notes": [f"Moves from {was.strftime('%a %H:%M')}" if moved else "Already scheduled"],
                "when": when.isoformat(), "when_label": when.strftime("%H:%M"), "day": when.date().isoformat(),
                "day_no": day_no,
            })
            continue
        i_new += 1
        # random but fixed per video (same answer on every refresh and when posting); never twice in a row
        pick = None
        if caps:
            pick = int(hashlib.md5(f"{seed}:{name}".encode()).hexdigest(), 16) % len(caps)
            if len(caps) > 1 and pick == last_pick.get(g):
                pick = (pick + 1) % len(caps)
            last_pick[g] = pick
        caption = caps[pick] if caps else ""
        sides = pair_of.get(name)
        plan.append({
            "key": key, "fp": None if sides else fp_of.get(name), "skip_key": f"{cid}:{name}",
            "file": sides["ig"] if sides else name,
            "file_clean": sides["clean"] if sides else None, "pair": bool(sides), "order_id": name,
            "title": name, "code": "", "version": 1,
            "group": g, "group_index": 0 if sched else i % n_groups, "header": "",
            "slot": i + 1 if sched else i // n_groups + 1, "language": "",
            "caption": caption, "caption_no": pick + 1 if caps else 0,
            "notes": ["IG: captions version, TikTok: clean version"] if sides else [],
            "when": when.isoformat(), "when_label": when.strftime("%H:%M"), "day": when.date().isoformat(),
            "day_no": day_no,
        })

    if plan and notes_shift and any(p["day"] == early.date().isoformat() for p in plan):
        a, b = notes_shift[0]
        issues.append({"level": "info", "text": f"{a} has already passed today, so today's posts start at {b} "
                                                f"({tz.key.split('/')[-1].replace('_', ' ')} time)."})
    return {"plan": plan, "held": held, "missing": [], "issues": issues, "target": None, "empty": [],
            "slots_per_account": max([p["slot"] for p in plan], default=0),
            "date": date_str, "time": time_str, "timezone": c["timezone"],
            "groups": groups, "group_info": [{"name": g, "label": "", "header": "", "takes_extra": False}
                                             for g in groups],
            "scripts": [], "captions_count": len(caps), "captions": caps, "caption_seed": seed, "next_caption": start_cap + 1 if caps else 0,
            "minutes_between_posts": c["minutes_between_posts"], "posts_per_day": per_day,
            "days": sorted({p["day"] for p in plan}), "split": split, "campaign_settings": c}


def to_bin(path):
    """Moves a file or folder to the Mac's Bin (so it can still be restored from there)."""
    if not path or not os.path.exists(path):
        return
    trash = os.path.join(engine.ROOT, "Bin") if engine.ONLINE else os.path.expanduser("~/.Trash")
    os.makedirs(trash, exist_ok=True)
    name = os.path.basename(path.rstrip("/"))
    dest = os.path.join(trash, name)
    if os.path.exists(dest):
        stem, ext = os.path.splitext(name)
        dest = os.path.join(trash, f"{stem} {time.strftime('%H.%M.%S')}{ext}")
    try:
        os.rename(path, dest)
        if engine.ONLINE:          # the Bin is emptied a day after things land in it, not a day after they were made
            now = time.time()
            for dp, _, files in os.walk(dest) if os.path.isdir(dest) else [(os.path.dirname(dest), [], [os.path.basename(dest)])]:
                for f in files:
                    try:
                        os.utime(os.path.join(dp, f), (now, now))
                    except OSError:
                        pass
        return
    except OSError:
        pass
    import subprocess
    r = subprocess.run(["osascript", "-e", f'tell application "Finder" to delete POSIX file {json.dumps(path)}'],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise ValueError("Couldn't move it to the Bin: " + (r.stderr.strip() or "unknown error"))


def delete(cid):
    """Removes a caption campaign: its settings go, its folder goes to the Bin. Returns what it had."""
    s = _raw()
    c = next((x for x in s["campaigns"] if x["id"] == cid), None)
    if not c:
        raise ValueError("That campaign doesn't exist anymore.")
    folder = os.path.join(CAMPAIGNS_DIR, c["name"])
    s["campaigns"] = [x for x in s["campaigns"] if x["id"] != cid]
    groups = list(c.get("zernio_groups") or [c["name"]])
    pend = [p for p in s.get("pending_disconnect", []) if p.get("name") != c["name"]]
    pend.append({"name": c["name"], "groups": groups, "remind_at": 0})
    s["pending_disconnect"] = pend
    _write(s)
    to_bin(folder)
    return {"name": c["name"], "groups": groups}


def groups_in_use(except_name=None):
    """{zernio group name (lowercase): campaign name} for every campaign still in the app, Airlearn included."""
    s = engine.load_settings()
    out = {}
    for g in s.get("groups", []):
        if g.get("zernio_group"):
            out[g["zernio_group"].strip().lower()] = s.get("brand", "Airlearn")
    for c in s.get("campaigns", []):
        if c["name"] == except_name:
            continue
        for g in c.get("zernio_groups") or [c["name"]]:
            out[g.strip().lower()] = c["name"]
    return out


def pending(all_=False):
    now = time.time()
    return [p for p in engine.load_settings().get("pending_disconnect", []) if all_ or p.get("remind_at", 0) <= now]


def set_pending(name, remind_in=None):
    """remind_in seconds: ask again later. None: forget it (done or kept on purpose)."""
    s = _raw()
    pend = s.get("pending_disconnect", [])
    if remind_in is None:
        pend = [p for p in pend if p.get("name") != name]
    else:
        for p in pend:
            if p.get("name") == name:
                p["remind_at"] = time.time() + remind_in
    s["pending_disconnect"] = pend
    _write(s)
