"""
Stories: scheduled Instagram + Facebook stories per campaign.

A story without a link is posted automatically through Zernio (contentType "story").
A story with a link sticker can't be: Instagram and Facebook don't let any tool add one.
Those become reminders: at the story's time the app opens the Stories page with the
picture or video and the link ready, and you tick off each account after posting it.
"""
import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import uuid

import campaigns
import engine

HERE = os.path.dirname(os.path.abspath(__file__))
STORIES_FILE = os.path.join(engine.ROOT, "app", "stories.json")
MEDIA = os.path.join(engine.ROOT, "Stories")          # the story files, one folder per campaign
STORY_PLATFORMS = ("instagram", "facebook")
MEDIA_EXT = {".mp4", ".mov", ".m4v", ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}


def heic_to_jpg(path):
    """iPhone photos (.heic): Instagram/Zernio and browsers don't take them, so turn them into a .jpg next to it."""
    from PIL import Image, ImageOps
    import pillow_heif
    pillow_heif.register_heif_opener()
    out = os.path.splitext(path)[0] + ".jpg"
    n = 2
    while os.path.exists(out):
        out = f"{os.path.splitext(path)[0]} {n}.jpg"
        n += 1
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.save(out, "JPEG", quality=92)
    return out
_LOCK = threading.Lock()


def _tz():
    return engine.ZoneInfo(engine.load_settings()["timezone"])


def load():
    try:
        with open(STORIES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save(stories):
    tmp = STORIES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(stories, f, indent=1, ensure_ascii=False)
    os.replace(tmp, STORIES_FILE)


def groups_of(cid):
    """The campaign's Zernio groups (accounts)."""
    if cid == "airlearn":
        return [g["zernio_group"] for g in engine.load_settings()["groups"]]
    c = campaigns.get(cid) or {}
    return list(c.get("zernio_groups", []))


def media_path(story):
    return os.path.join(MEDIA, story["campaign"], story["file"])


def is_image(name):
    return os.path.splitext(name)[1].lower() in {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}


def when(story):
    h, m = map(int, story["time"].split(":"))
    return dt.datetime.combine(dt.date.fromisoformat(story["date"]), dt.time(h, m), tzinfo=_tz())


def default_slot():
    """Next whole hour at least 20 minutes from now."""
    now = dt.datetime.now(_tz())
    t = (now + dt.timedelta(minutes=20)).replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
    return t.date().isoformat(), t.strftime("%H:%M")


def add(cid, name, stream, length):
    name = os.path.basename(name).strip()
    ext = os.path.splitext(name)[1].lower()
    if ext not in MEDIA_EXT:
        raise ValueError(f"{name}: a story has to be a video (.mp4, .mov) or a picture (.jpg, .png).")
    folder = os.path.join(MEDIA, cid)
    os.makedirs(folder, exist_ok=True)
    stem, n, final = os.path.splitext(name)[0], 2, name
    while os.path.exists(os.path.join(folder, final)):
        final = f"{stem} {n}{ext}"
        n += 1
    tmp = os.path.join(folder, final + ".part")
    left = length
    with open(tmp, "wb") as f:
        while left > 0:
            chunk = stream.read(min(1 << 20, left))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    if left:
        os.remove(tmp)
        raise ValueError(f"{name}: the upload was cut off. Try again.")
    os.replace(tmp, os.path.join(folder, final))
    if ext in (".heic", ".heif"):
        try:
            jpg = heic_to_jpg(os.path.join(folder, final))
            os.remove(os.path.join(folder, final))
            final = os.path.basename(jpg)
        except Exception as e:  # noqa
            raise ValueError(f"{name}: couldn't read this iPhone photo ({e}). Export it as JPG and drop it again.")
    d, t = default_slot()
    story = {"id": uuid.uuid4().hex[:12], "campaign": cid, "file": final, "date": d, "time": t,
             "groups": groups_of(cid), "link": "", "sticker": "", "status": "draft",
             "results": {}, "created": dt.datetime.now().isoformat(timespec="seconds")}
    with _LOCK:
        s = load()
        s.append(story)
        save(s)
    return story


def update(sid, fields):
    with _LOCK:
        s = load()
        for st in s:
            if st["id"] == sid:
                if st["status"] != "draft":
                    raise ValueError("This story is already scheduled. Remove it and add it again to change it.")
                for k in ("date", "time", "link", "sticker"):
                    if k in fields:
                        st[k] = str(fields[k]).strip()
                if "groups" in fields:
                    st["groups"] = [g for g in fields["groups"] if g in groups_of(st["campaign"])]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", st["date"]) or not re.fullmatch(r"\d{1,2}:\d{2}", st["time"]):
                    raise ValueError("Pick a date and a time.")
                save(s)
                return st
    raise ValueError("Story not found.")


def remove(sid, key=None):
    """Removes a story. Automatic stories that are already scheduled are deleted in Zernio too."""
    with _LOCK:
        s = load()
        st = next((x for x in s if x["id"] == sid), None)
        if not st:
            return {"ok": True}
        problems = []
        for g, r in st.get("results", {}).items():
            pid = r.get("post_id")
            if pid and key and when(st) > dt.datetime.now(_tz()):
                try:
                    engine._call("DELETE", f"/posts/{pid}", key)
                except engine.ZernioError as e:
                    problems.append(f"{g}: {e}")
        s = [x for x in s if x["id"] != sid]
        save(s)
    p = media_path(st)
    if os.path.exists(p) and not any(x["file"] == st["file"] and x["campaign"] == st["campaign"] for x in s):
        done = os.path.join(MEDIA, st["campaign"], "removed")
        os.makedirs(done, exist_ok=True)
        shutil.move(p, os.path.join(done, st["file"]))
    return {"ok": not problems, "problems": problems}


def mark_done(sid, group, done):
    with _LOCK:
        s = load()
        for st in s:
            if st["id"] == sid and group in st.get("results", {}):
                st["results"][group]["done"] = bool(done)
                save(s)
                return st
    raise ValueError("Story not found.")


def _upload(key, path):
    """Uploads a picture or video to Zernio; returns (url, 'image'|'video')."""
    name = os.path.basename(path)
    if os.path.splitext(name)[1].lower() in (".heic", ".heif"):     # an older upload: turn it into a .jpg first
        path = heic_to_jpg(path)
        name = os.path.basename(path)
    if is_image(name):
        ctype = mimetypes.guess_type(name)[0] or "image/jpeg"
        pre = engine._call("POST", "/media/presign", key,
                           {"filename": name, "contentType": ctype, "size": os.path.getsize(path)})
        import urllib.request
        with open(path, "rb") as f:
            req = urllib.request.Request(pre["uploadUrl"], data=f.read(), method="PUT")
        req.add_header("Content-Type", ctype)
        with urllib.request.urlopen(req, timeout=300):
            pass
        return pre["publicUrl"], "image"
    return engine.upload_video(key, path), "video"


def schedule_all(cid, key):
    """Schedules every draft story of the campaign. Returns a list of problems (empty = all fine)."""
    s = load()
    drafts = [st for st in s if st["campaign"] == cid and st["status"] == "draft"]
    if not drafts:
        return ["There are no stories to schedule."]
    problems = []
    now = dt.datetime.now(_tz())
    targets = None
    for st in drafts:
        if not st["groups"]:
            problems.append(f"{st['file']}: tick at least one account.")
            continue
        if when(st) <= now + dt.timedelta(minutes=2):
            problems.append(f"{st['file']}: {st['time']} on {st['date']} has already passed. Pick a later time.")
            continue
        if st.get("link"):
            # link sticker: no tool may add it, so it's a reminder for you
            st["results"] = {g: {"reminder": True, "done": False} for g in st["groups"]}
            st["status"] = "scheduled"
            continue
        if targets is None:
            try:
                targets = engine.get_group_targets(key, groups_of(cid))
            except engine.ZernioError as e:
                return [str(e)]
        try:
            url, kind = _upload(key, media_path(st))
        except (engine.ZernioError, OSError) as e:
            problems.append(f"{st['file']}: upload failed ({e})")
            continue
        results = {}
        for g in st["groups"]:
            plats = [dict(t, platformSpecificData={"contentType": "story"})
                     for t in targets.get(g, []) if t["platform"] in STORY_PLATFORMS]
            if not plats:
                results[g] = {"error": "no Instagram or Facebook account in this Zernio group"}
                problems.append(f"{st['file']} · {g}: no Instagram or Facebook account in this group.")
                continue
            body = {"content": "", "mediaItems": [{"type": kind, "url": url}], "platforms": plats,
                    "scheduledFor": when(st).isoformat(), "timezone": engine.load_settings()["timezone"],
                    "metadata": {"source": "airlearn-poster", "story": st["id"]}}
            idem = str(uuid.uuid5(uuid.NAMESPACE_URL, f"poster-story/{st['id']}/{g}"))
            try:
                res = engine._call("POST", "/posts", key, body, {"Idempotency-Key": idem})
                post = res.get("post", res)
                results[g] = {"post_id": post.get("_id") or post.get("id") or "?",
                              "platforms": sorted({p["platform"] for p in plats})}
            except engine.ZernioError as e:
                results[g] = {"error": str(e)}
                problems.append(f"{st['file']} · {g}: {e}")
        st["results"] = results
        if any("post_id" in r for r in results.values()):
            st["status"] = "scheduled"
            st["groups"] = [g for g in st["groups"] if "post_id" in results.get(g, {})]
            failed = [g for g in results if "error" in results[g]]
            if failed:   # keep the failed accounts as a new draft, so you can try again
                retry = dict(st, id=uuid.uuid4().hex[:12], groups=failed, status="draft", results={})
                s.append(retry)
    with _LOCK:
        cur = {x["id"]: x for x in load()}
        for st in s:
            cur[st["id"]] = st if st["campaign"] == cid else cur.get(st["id"], st)
        save(list(cur.values()))
    return problems


def view(cid):
    """Everything the Stories page shows for a campaign."""
    now = dt.datetime.now(_tz())
    out = []
    for st in load():
        if st["campaign"] != cid:
            continue
        w = when(st)
        if st["status"] != "draft" and w < now - dt.timedelta(days=2):
            continue                                  # older than 2 days: off the page
        st = dict(st)
        st["due"] = bool(st["status"] == "scheduled" and st.get("link") and w <= now
                         and any(not r.get("done") for r in st["results"].values()))
        st["past"] = w <= now
        st["image"] = is_image(st["file"])
        st["missing"] = not os.path.exists(media_path(st))
        out.append(st)
    out.sort(key=lambda x: (x["status"] != "draft", x["date"], x["time"]))
    return {"stories": out, "groups": groups_of(cid), "today": now.date().isoformat(),
            "story_days": sorted({st["date"] for st in load() if st.get("campaign") == cid and st.get("status") != "draft" and st.get("date")}),
            "now": now.strftime("%H:%M")}


def due_anywhere():
    now = dt.datetime.now(_tz())
    return [st for st in load() if st["status"] == "scheduled" and st.get("link") and when(st) <= now
            and any(not r.get("done") for r in st["results"].values())]


def reminder_loop(port):
    """Every 30 seconds: a link story whose time has come → Mac notification + open the Stories page."""
    import time
    import webbrowser
    while True:
        try:
            with _LOCK:
                s = load()
                fire = [st for st in s if st["status"] == "scheduled" and st.get("link") and not st.get("notified")
                        and when(st) <= dt.datetime.now(_tz())]
                for st in fire:
                    st["notified"] = True
                if fire:
                    save(s)
            for st in fire:
                accounts = ", ".join(st["results"])
                msg = f"Time for your link story ({st['file']}) on {accounts}."
                if engine.ONLINE:      # online there's no Mac to pop up on: the Stories page shows it's due
                    continue
                try:
                    subprocess.run(["osascript", "-e",
                                    f'display notification {json.dumps(msg)} with title "Poster" sound name "Glass"'],
                                   timeout=10, check=False)
                except (OSError, subprocess.SubprocessError):
                    pass
                webbrowser.open(f"http://127.0.0.1:{port}/stories?c={st['campaign']}")
        except Exception:  # noqa  (never stop the reminders)
            pass
        time.sleep(30)


# ---------- proof for the campaign manager: one secret link per campaign, past + upcoming stories
PROOF_FILE = os.path.join(engine.ROOT, "app", "story_proof.json")


def proof_token(cid):
    try:
        with open(PROOF_FILE, encoding="utf-8") as f:
            toks = json.load(f)
    except (OSError, ValueError):
        toks = {}
    for t, c in toks.items():
        if c == cid:
            return t
    t = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    toks[t] = cid
    tmp = PROOF_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(toks, f)
    os.replace(tmp, PROOF_FILE)
    return t


def proof_campaign(token):
    if not re.fullmatch(r"[a-f0-9]{40}", str(token or "")):
        return None
    try:
        with open(PROOF_FILE, encoding="utf-8") as f:
            return json.load(f).get(token)
    except (OSError, ValueError):
        return None


def _live_status(key, pid):
    """Asks Zernio whether a scheduled story really went out (cached once it did)."""
    try:
        res = engine._call("GET", f"/posts/{pid}", key, tries=1)
        post = res.get("post", res)
        return str(post.get("status") or "").lower()
    except Exception:  # noqa
        return ""


def proof_view(cid, days=14):
    now = dt.datetime.now(_tz())
    start = (now - dt.timedelta(days=days - 1)).date()
    key = engine.load_key()
    s, changed, checks, out = load(), False, 0, []
    for st in s:
        if st["campaign"] != cid or st["status"] == "draft":
            continue
        w = when(st)
        if w.date() < start:
            continue
        accts = []
        for g, r in (st.get("results") or {}).items():
            if r.get("reminder"):
                state = "posted" if r.get("done") else ("to post" if w > now else "not ticked")
            elif r.get("error"):
                state = "failed"
            elif w > now:
                state = "scheduled"
            else:
                live = r.get("live")
                if live not in ("published", "failed") and key and r.get("post_id") and checks < 25:
                    checks += 1
                    got = _live_status(key, r["post_id"])
                    if got in ("published", "failed"):
                        r["live"] = live = got; changed = True
                state = "failed" if live == "failed" else "posted"
            accts.append({"group": g, "state": state, "verified": r.get("live") == "published" or bool(r.get("done"))})
        out.append({"id": st["id"], "day": w.date().isoformat(), "time": w.strftime("%H:%M"), "image": is_image(st["file"]),
                    "future": w > now, "accounts": accts, "has_media": os.path.exists(media_path(st))})
    if changed:
        with _LOCK:
            cur = {x["id"]: x for x in load()}
            for st in s:
                if st["id"] in cur and st["campaign"] == cid:
                    cur[st["id"]]["results"] = st["results"]
            save(list(cur.values()))
    out.sort(key=lambda x: (x["day"], x["time"]))
    past_days = [(start + dt.timedelta(days=i)).isoformat() for i in range(days)]
    posted_days = {x["day"] for x in out if not x["future"] and any(a["state"] == "posted" for a in x["accounts"])}
    return {"stories": out, "days": past_days, "posted_days": sorted(posted_days), "today": now.date().isoformat(),
            "campaign": (campaigns.get(cid) or {}).get("name") or ("Airlearn" if cid == "airlearn" else cid)}

