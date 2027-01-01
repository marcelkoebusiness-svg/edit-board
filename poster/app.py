"""
Airlearn Poster - local review page.
Runs a small web server on this Mac only (127.0.0.1) and opens the page in the browser.
"""
import json
import uuid
import re
import shutil
import mimetypes
import os
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import engine  # noqa: E402
import campaigns  # noqa: E402
import stories  # noqa: E402

PORT = int(os.environ.get("PORT") or 8765)
HOST = "0.0.0.0" if engine.ONLINE else "127.0.0.1"
EDITBOARD = os.environ.get("EDITBOARD_URL", "https://edit-board-production.up.railway.app").rstrip("/")


# ---------- login (online only) ----------
import hashlib  # noqa: E402
import hmac  # noqa: E402
_SECRET = (os.environ.get("POSTER_SECRET") or hashlib.sha256(("poster|" + os.environ.get("POSTER_PASSWORD", "")).encode()).hexdigest()).encode()


def _sign(exp):
    return f"{exp}.{hmac.new(_SECRET, str(exp).encode(), hashlib.sha256).hexdigest()}"


def _cookie_ok(header):
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == "ps" and "." in v:
            exp, sig = v.split(".", 1)
            if exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(_sign(int(exp)), v):
                return True
    return False


LOGIN_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Poster</title><script>try{var t=localStorage.getItem("poster.theme");if(!t){var h=new Date().getHours();t=(h>=19||h<7)?"dark":"light"}document.documentElement.dataset.theme=t}catch(e){}</script>
<link rel="stylesheet" href="/look.css"><style>
form{max-width:400px;margin:12vh auto;display:flex;flex-direction:column;gap:14px;background:var(--surface);border:1px solid var(--line);border-radius:20px;padding:28px;box-shadow:var(--shade)}
h1{margin:0;font-size:34px}input{font:inherit;font-size:16px;padding:12px;border-radius:12px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
button{font:inherit;font-weight:700;font-size:17px;padding:14px;border-radius:14px;border:0;background:var(--go);color:var(--go-ink);cursor:pointer}p{margin:0;color:var(--stop)}
</style></head><body><form method="post" action="/login"><h1>Poster</h1><label>Password<br><input type="password" name="password" autocomplete="current-password" required autofocus style="width:100%"></label>
<button type="submit">Log in</button><p>%ERR%</p></form></body></html>"""


# ---------- approved videos from the Edit board ----------
def _eb_token():
    """A fingerprint (sha256) of the shared token: plain letters, whatever characters the token has."""
    t = os.environ.get("POSTER_TOKEN", "").strip()
    if not t:
        try:
            with open(os.path.join(engine.ROOT, "editboard_token.txt"), encoding="utf-8") as f:
                t = f.read().strip()
        except OSError:
            t = ""
    return hashlib.sha256(t.encode("utf-8")).hexdigest() if t else ""


_READY = {"at": 0, "videos": [], "error": ""}


def _eb_ready(force=False):
    """The approved videos waiting on the Edit board (asked at most every 30 s)."""
    import urllib.request
    tok = _eb_token()
    if not tok:
        return {"videos": [], "error": "no_token"}
    if not force and time.time() - _READY["at"] < 30:
        return _READY
    try:
        req = urllib.request.Request(EDITBOARD + "/api/poster/ready", headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=8) as r:
            _READY.update(at=time.time(), videos=json.load(r).get("videos", []), error="")
    except Exception as e:  # noqa
        _READY.update(at=time.time(), error=str(e)[:200])
    return _READY
STATE = {"running": False, "done": 0, "total": 0, "errors": [], "finished": False, "dry": False, "current": "",
         "campaign": ""}
SKIPPED = {}          # campaign id -> set of skipped keys


def skipped(cid):
    return SKIPPED.setdefault(cid or "airlearn", set())


def is_airlearn(cid):
    return cid in (None, "", "airlearn")


def valid(cid):
    """Only known campaign ids are accepted; anything else means Airlearn."""
    if cid and cid != "airlearn" and campaigns.get(cid):
        return cid
    return "airlearn"
CONN = {"at": 0, "key": None, "groups": None, "result": None}


def connection(key, groups):
    """Checks Zernio (cached for a minute so the page stays fast)."""
    if not key:
        return {"ok": False, "state": "nokey", "text": "Add your Zernio key in Settings to post for real."}
    if CONN["key"] == key and CONN["groups"] == groups and time.time() - CONN["at"] < 60:
        return CONN["result"]
    try:
        targets = engine.get_group_targets(key, groups)
        res = {"ok": True, "state": "ok", "text": "Connected to Zernio",
               "platforms": {g: sorted(t["platform"] for t in targets[g]) for g in groups}}
    except engine.ZernioError as e:
        res = {"ok": False, "state": "error", "text": str(e)}
    CONN.update(at=time.time(), key=key, groups=groups, result=res)
    return res


def plan_for(cid, date, tm, skip=True, refresh=False):
    sk = skipped(cid) if skip else ()
    if is_airlearn(cid):
        s = engine.load_settings()
        data = engine.build_plan(s, date, tm, sk, refresh_doc=refresh)
        data["minutes_between_posts"] = s["minutes_between_posts"]
        return data, s
    data = campaigns.build_plan(cid, date, tm, sk)
    return data, data["campaign_settings"]


# ---------- pause a campaign (e.g. the brand ran out of budget) ----------
PAUSE_FILE = os.path.join(engine.ROOT, "app", "paused.json")


def load_paused():
    try:
        with open(PAUSE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_paused(d):
    tmp = PAUSE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, PAUSE_FILE)


def pause_campaign(cid):
    """Every post of this campaign that hasn't gone out yet goes back to a draft in Zernio (nothing is deleted)."""
    cid = cid or "airlearn"
    key = engine.load_key()
    if not key:
        raise ValueError("Zernio isn't connected.")
    allp = load_paused()
    held = (allp.get(cid) or {}).get("posts", [])
    seen = {x["id"] for x in held}
    now = engine.dt.datetime.now(engine.dt.timezone.utc)
    errors = []
    for e in engine.load_log():
        if (e.get("campaign") or "airlearn") != cid:
            continue
        for pid in str(e.get("post_id") or "").split(","):
            pid = pid.strip()
            if not pid or pid == "?" or pid in seen:
                continue
            try:
                w = engine.dt.datetime.fromisoformat(str(e.get("when", "")).replace("Z", "+00:00"))
                if w.tzinfo is None:
                    w = w.replace(tzinfo=engine.ZoneInfo(engine.load_settings()["timezone"]))
            except ValueError:
                continue
            if w <= now:
                continue
            try:
                post = engine._call("GET", f"/posts/{pid}", key, tries=2)
                post = post.get("post", post)
                if str(post.get("status") or "").lower() != "scheduled":
                    continue
                engine._call("PUT", f"/posts/{pid}", key, {"isDraft": True}, tries=2)
                held.append({"id": pid, "when": str(post.get("scheduledFor") or w.isoformat()), "tz": post.get("timezone") or ""})
                seen.add(pid)
            except Exception as err:  # noqa
                errors.append(str(err)[:120])
    allp[cid] = {"at": now.isoformat(), "posts": held}
    save_paused(allp)
    return {"paused": len(held), "errors": errors}


def resume_campaign(cid):
    """Puts the held posts back on the schedule, moved forward by as long as the pause lasted (same order and spacing)."""
    cid = cid or "airlearn"
    key = engine.load_key()
    allp = load_paused()
    pz = allp.get(cid)
    if not pz:
        return {"resumed": 0}
    now = engine.dt.datetime.now(engine.dt.timezone.utc)
    shift = now - engine.dt.datetime.fromisoformat(pz["at"])
    left, done, errors = [], 0, []
    log = engine.load_log()
    for x in sorted(pz.get("posts", []), key=lambda x: x["when"]):
        try:
            w = engine.dt.datetime.fromisoformat(x["when"].replace("Z", "+00:00"))
            if w.tzinfo is None:
                w = w.replace(tzinfo=engine.dt.timezone.utc)
            nw = max(w + shift, now + engine.dt.timedelta(minutes=15))
            body = {"isDraft": False, "scheduledFor": nw.astimezone(engine.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            engine._call("PUT", f"/posts/{x['id']}", key, body, tries=2)
            done += 1
            for e in log:
                if x["id"] in str(e.get("post_id") or "").split(","):
                    tz = engine.ZoneInfo(engine.load_settings()["timezone"])
                    e["when"] = nw.astimezone(tz).isoformat()
        except Exception as err:  # noqa
            left.append(x)
            errors.append(str(err)[:120])
    engine.save_log(log)
    if left:
        allp[cid] = {**pz, "posts": left}
    else:
        allp.pop(cid, None)
    save_paused(allp)
    return {"resumed": done, "errors": errors}


def state(cid, date=None, tm=None, refresh=False):
    key = engine.load_key()
    if tm == "now":   # "Now" button: today, starting as soon as possible
        tz = engine.ZoneInfo(engine.load_settings()["timezone"])
        date, tm = engine.dt.datetime.now(tz).date().isoformat(), engine.earliest_start(tz).strftime("%H:%M")
    data, s = plan_for(cid, date, tm, refresh=refresh)
    data.pop("campaign_settings", None)
    data["connection"] = connection(key, data["groups"])
    data["campaign"] = cid or "airlearn"
    data["campaigns"] = campaigns.list_campaigns()
    data["kind"] = "scripts" if is_airlearn(cid) else "captions"
    data["brand"] = next((c["name"] for c in data["campaigns"] if c["id"] == data["campaign"]), "Airlearn")
    data["has_key"] = bool(key)
    data["pins"] = engine.load_settings().get("pins", {}) if is_airlearn(cid) else {}
    try:
        data["ready"] = ready_files(cid)
    except OSError:
        data["ready"] = {"drive": False, "folder": False, "files": []}
    data["today"] = engine.dt.datetime.now(engine.ZoneInfo(data["timezone"])).date().isoformat()
    pz = load_paused().get(data["campaign"])
    data["paused"] = {"at": pz["at"], "count": len(pz.get("posts", []))} if pz else None
    return data


def stories_chosen(camps, today):
    ids = {r["id"] for r in stories_runway(camps, today)}
    return [{"id": c["id"], "name": c["name"], "on": c["id"] in ids} for c in camps]


def stories_runway(camps, today):
    """Per campaign that uses stories (1 a day): which of the next 14 days already have a story, and when to make new ones."""
    try:
        allst = stories.load()
    except Exception:  # noqa
        return []
    out = []
    chosen = engine.load_settings().get("stories_campaigns")
    if chosen is None:      # not picked yet: the campaigns that have a story coming up
        chosen = sorted({st.get("campaign") for st in allst if st.get("status") != "draft" and st.get("date", "") >= today.isoformat()})
    for c in camps:
        if c["id"] not in chosen:
            continue
        mine = [st for st in allst if st.get("campaign") == c["id"]]
        end = (today + engine.dt.timedelta(days=13)).isoformat()
        days = {st["date"] for st in mine if st.get("status") != "draft" and today.isoformat() <= st.get("date", "") <= end}
        drafts = sum(1 for st in mine if st.get("status") == "draft")
        strip = [(today + engine.dt.timedelta(days=i)).isoformat() for i in range(14)]
        covered = 0
        while (today + engine.dt.timedelta(days=covered)).isoformat() in days:
            covered += 1
        # month view like the iPhone calendar: this month (Monday-first weeks), plus the next weeks if the month is ending
        alld = {st["date"] for st in mine if st.get("status") != "draft" and st.get("date")}
        first = min(alld) if alld else today.isoformat()
        # 1 week back, this week, 3 weeks ahead
        start = today - engine.dt.timedelta(days=today.weekday() + 7)
        month = []
        for i in range(5 * 7):
            d = start + engine.dt.timedelta(days=i)
            iso = d.isoformat()
            st = "y" if iso in alld else ("" if iso < first else "n")
            month.append([iso, d.day, st, True])
        last = start + engine.dt.timedelta(days=34)
        out.append({"id": c["id"], "name": c["name"], "covered": covered, "gap": (today + engine.dt.timedelta(days=covered)).isoformat(),
                    "days": [[d, d in days] for d in strip], "drafts": drafts, "planned": len(days), "month": month,
                    "month_name": start.strftime("%B") if start.month == last.month else f"{start.strftime('%B')} – {last.strftime('%B')}"})
    return out


def calendar_data(refresh_views=False):
    """Everything the app has scheduled, per campaign and day (in the posting time zone), plus daily targets."""
    s = engine.load_settings()
    tz = engine.ZoneInfo(s["timezone"])
    camps = [{"id": "airlearn", "name": s.get("brand", "Airlearn"), "views_goal": int(s.get("views_goal") or 0),
              "target": s["slots_per_account"] * len(s["groups"]), "accounts": [g["zernio_group"] for g in s["groups"]]}]
    for c in campaigns.list_campaigns():
        if c["id"] == "airlearn":
            continue
        full = campaigns.get(c["id"]) or {}
        groups = full.get("zernio_groups") or []
        camps.append({"id": c["id"], "name": c["name"], "target": int(full.get("posts_per_day", 3)) * max(1, len(groups)),
                      "accounts": groups, "views_goal": int(full.get("views_goal") or 0)})
    known = {c["id"] for c in camps}
    log = engine.load_log()
    oldest = min((e.get("when", "")[:10] for e in log if e.get("when")), default=None)
    vc = engine.views_in_background(engine.load_key(), oldest, refresh_views)
    vmap = vc.get("views") or {}
    vmeta = vc.get("meta") or {}
    now_utc = engine.dt.datetime.now(engine.dt.timezone.utc)
    posts = []
    for e in log:
        cid = e.get("campaign") or ("airlearn" if str(e.get("key", "")).startswith("air") else "")
        if cid not in known:
            continue
        try:
            w = engine.dt.datetime.fromisoformat(e["when"]).astimezone(tz)
        except (KeyError, ValueError):
            continue
        name = e.get("file") or ""
        if ":pair:" in str(e.get("key", "")):
            name = str(e["key"]).split(":pair:")[1].rsplit(":", 2)[0] + " (IG + TikTok)"
        ids = [x for x in str(e.get("post_id") or "").split(",") if x and x != "?"]
        got = [vmap[i] for i in ids if i in vmap]
        views = sum(got) if got else None
        if views is None and w < now_utc and ids and vmap:
            views = None            # posted, but Zernio has no numbers for it (yet)
        mt = next((vmeta[i] for i in ids if i in vmeta), {})
        posts.append({"campaign": cid, "group": e.get("group", ""), "day": w.date().isoformat(),
                      "time": w.strftime("%H:%M"), "when": w.isoformat(), "file": name, "views": views,
                      "source": e.get("source"), "thumb": mt.get("thumb", ""), "url": mt.get("url", ""), "plat": mt.get("plat", {})})
    for c in camps:
        pl = _pipeline_for(c["name"])
        c["coming"] = {"poster": _waiting_in_poster(c["id"]), "ready": int(pl.get("ready", 0)),
                       "review": int(pl.get("review", 0)), "editing": int(pl.get("editing", 0))}
    now = engine.dt.datetime.now(tz)
    return {"campaigns": camps, "posts": posts, "today": now.date().isoformat(), "now": now.isoformat(), "stories": stories_runway(camps, now.date()), "stories_campaigns": stories_chosen(camps, now.date()),
            "timezone": s["timezone"], "views_updated": vc.get("updated"), "views_error": vc.get("error"), "views_loading": bool(vc.get("loading"))}


# ---------- videos approved on the Edit board (copied to Google Drive / Ready to post / <campaign>) ----------
def _camp_name(cid):
    return next((c["name"] for c in campaigns.list_campaigns() if c["id"] == (cid or "airlearn")), "")


_PIPE = {"at": 0, "campaigns": {}, "error": ""}


def _eb_pipeline():
    """Videos still on the Edit board per campaign name: editing / review / ready (asked at most every 60 s)."""
    import urllib.request
    tok = _eb_token()
    if not tok:
        return {"campaigns": {}, "error": "no_token"}
    if time.time() - _PIPE["at"] < 60:
        return _PIPE
    try:
        req = urllib.request.Request(EDITBOARD + "/api/poster/pipeline", headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=8) as r:
            j = json.load(r)
            _PIPE.update(at=time.time(), campaigns=j.get("campaigns", {}), feedback=j.get("feedback", 0), notion=j.get("notion", {}), error="")
    except Exception as e:  # noqa
        _PIPE.update(at=time.time(), error=str(e)[:200])
    return _PIPE


def _pipeline_for(name):
    """Match a Poster campaign to an Edit board campaign by name ("OpenArt id krea" ~ "OpenArt")."""
    pipe = _eb_pipeline().get("campaigns", {})
    n = name.strip().lower()
    for k, v in pipe.items():
        k2 = k.strip().lower()
        if k2 == n or n.startswith(k2 + " ") or k2.startswith(n + " ") or n.split(" ")[0] == k2.split(" ")[0]:
            return v
    return {"editing": 0, "review": 0, "ready": 0}


def _waiting_in_poster(cid):
    """Videos dropped in Posting that aren't scheduled yet."""
    try:
        inbox = campaigns.folders(cid)[0]
        return sum(1 for f in os.listdir(inbox) if f.lower().endswith((".mp4", ".mov", ".m4v")) and not f.startswith("."))
    except OSError:
        return 0


def ready_files(cid):
    r = _eb_ready()
    name = _camp_name(cid).strip().lower()
    files = [v["name"] for v in r["videos"] if str(v.get("campaign", "")).strip().lower() == name]
    return {"drive": True, "folder": True, "files": files, "error": r.get("error", "")}


def ready_add(cid, inbox, names):
    import urllib.request
    r = _eb_ready(force=True)
    name = _camp_name(cid).strip().lower()
    want = set(names or [])
    todo = [v for v in r["videos"] if str(v.get("campaign", "")).strip().lower() == name and (not want or v["name"] in want)]
    if r.get("error") and not todo:
        raise ValueError("Couldn't reach the Edit board: " + r["error"])
    added, taken = [], []
    for v in todo:
        stem, ext = os.path.splitext(os.path.basename(v["name"]))
        dest, k = os.path.join(inbox, stem + ext), 2
        while os.path.exists(dest):
            dest, k = os.path.join(inbox, f"{stem} ({k}){ext}"), k + 1
        tmp = dest + ".part"
        with urllib.request.urlopen(v["url"], timeout=120) as resp, open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out, 1024 * 1024)
        os.replace(tmp, dest)
        engine.remember_source(inbox, os.path.basename(dest), "Edit board")
        added.append(os.path.basename(dest)); taken.append(v["id"])
    if taken:
        req = urllib.request.Request(EDITBOARD + "/api/poster/taken", data=json.dumps({"ids": taken}).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + _eb_token(), "Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=15).read()
        except Exception:  # noqa  (the files are here; worst case they show once more)
            pass
        _READY["at"] = 0
    return added


NOTION_RE = re.compile(r"^https://([\w-]+\.)?(notion\.so|notion\.site|notion\.com)/", re.I)


def push_notion_links(links):
    """A Notion link added under Quick links also becomes that campaign's Notion page on the Edit board."""
    tok = _eb_token()
    if not tok:
        return
    import urllib.request
    names = {c["id"]: c["name"] for c in campaigns.list_campaigns()}
    names.setdefault("airlearn", "Airlearn")
    for cid, items in (links or {}).items():
        url = next((l.get("url") for l in items if NOTION_RE.match(str(l.get("url", "")))), "")
        if not url or cid not in names:
            continue
        try:
            req = urllib.request.Request(EDITBOARD + "/api/poster/campaign-notion", data=json.dumps({"name": names[cid], "notion": url}).encode(),
                                         method="POST", headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:  # noqa
            print("notion push failed:", str(e)[:120], flush=True)


def quick_links(camps):
    """Per campaign: its Notion page (from the Edit board), the scripts doc (Airlearn) and links Marcel added himself."""
    notion = _eb_pipeline().get("notion") or {}
    s = engine.load_settings()
    mine = s.get("links") or {}
    out = []
    for c in camps:
        nm = c["name"]
        keys = {nm.lower().split(" ")[0]} | ({"openart", "krea"} if c["id"] == "krea" else set())
        n = next((u for k, u in notion.items() if u and (k.lower().split(" ")[0] in keys or k.lower() == nm.lower())), "")
        auto = []
        if n:
            auto.append({"label": "Notion", "url": n, "auto": True})
        if c["id"] == "airlearn" and str(s.get("scripts_url", "")).startswith("https://"):
            auto.append({"label": "Scripts (Google Doc)", "url": s["scripts_url"], "auto": True})
        out.append({"id": c["id"], "name": nm, "links": auto + [l for l in mine.get(c["id"], []) if str(l.get("url", "")).startswith("https://")]})
    return out


def home_data():
    """Summary for the home page: today per campaign, next post, views this week vs last week."""
    D = calendar_data()
    tz = engine.ZoneInfo(D["timezone"])
    now = engine.dt.datetime.now(tz)
    today = engine.posting_day(now)
    t0 = engine.dt.date.fromisoformat(today)
    per = {c["id"]: 0 for c in D["campaigns"]}
    nxt, v_now, v_prev, have_views = None, 0, 0, False
    for p in D["posts"]:
        w = engine.dt.datetime.fromisoformat(p["when"])
        day = engine.posting_day(w)
        if day == today:
            per[p["campaign"]] = per.get(p["campaign"], 0) + 1
        if w > now and (nxt is None or w < nxt[0]):
            nxt = (w, p["campaign"])
        age = (t0 - engine.dt.date.fromisoformat(day)).days
        if p["views"] is not None:
            have_views = True
            if 0 <= age < 7:
                v_now += p["views"]
            elif 7 <= age < 14:
                v_prev += p["views"]
    names = {c["id"]: c["name"] for c in D["campaigns"]}
    # what went viral: videos over 10k views in the last 7 days (topped up with the week's best), and views per account
    week = [p for p in D["posts"] if p["views"] is not None and 0 <= (t0 - engine.dt.date.fromisoformat(p["day"])).days < 7]
    best = sorted(week, key=lambda p: -p["views"])
    hits = [p for p in best if p["views"] >= 10000]
    show = hits if len(hits) >= 4 else best[:max(4, len(hits))]
    accts = {}
    for p in week:
        nm = p["group"] or names.get(p["campaign"], "?")
        a = accts.setdefault(nm, {"name": nm, "campaign": names.get(p["campaign"], ""), "views": 0, "posts": 0, "best": 0})
        a["views"] += p["views"]; a["posts"] += 1; a["best"] = max(a["best"], p["views"])
    viral = {"count": len(hits), "views": sum(p["views"] for p in hits),
             "cards": [{"views": p["views"], "file": p["file"], "account": p["group"], "campaign": names.get(p["campaign"], ""), "cid": p["campaign"],
                        "day": p["day"], "thumb": p.get("thumb", ""), "url": p.get("url", ""), "hit": p["views"] >= 10000} for p in show[:24]],
             "accounts": sorted(accts.values(), key=lambda a: -a["views"])}
    camps = [{"id": c["id"], "name": c["name"], "done": per.get(c["id"], 0), "target": c["target"]} for c in D["campaigns"]]
    key = engine.load_key()
    s = engine.load_settings()
    conn = connection(key, [g["zernio_group"] for g in s["groups"]]) if key else {"ok": False, "state": "nokey"}
    return {"now": now.isoformat(), "today": today, "campaigns": camps,
            "next": {"time": nxt[0].strftime("%H:%M"), "day": nxt[0].date().isoformat(), "campaign": names.get(nxt[1], "")} if nxt else None,
            "views": v_now if have_views else None, "views_prev": v_prev if have_views else None,
            "views_loading": D.get("views_loading"), "zernio": bool(conn.get("ok")), "viral": viral,
            "feedback": int(_eb_pipeline().get("feedback", 0) or 0), "links": quick_links(D["campaigns"])}


def posted_dir(cid, sub):
    """A day folder inside the campaign's Posted folder (for thumbnails of scheduled posts), or None."""
    if not sub or not re.fullmatch(r"[\w\- ]{1,40}", sub):
        return None
    d = os.path.join(campaigns.folders(cid)[1], sub)
    return d if os.path.isdir(d) else None


def post_now(cid, date, tm, vkey):
    """One video out right away (a few minutes from now) on the account it sits on, even past the 5-a-day limit."""
    if (cid or "airlearn") in load_paused():
        raise ValueError("This campaign is paused. Resume it first.")
    key = engine.load_key()
    if not key:
        raise ValueError("Add your Zernio key in Settings first.")
    if STATE["running"]:
        raise ValueError("The Poster is busy scheduling. Try again in a minute.")
    data, s = plan_for(cid, date, tm)
    item = next((p for p in data["plan"] if p["key"] == vkey and not p.get("scheduled")), None)
    if not item:
        raise ValueError("That video isn't in the list anymore. Reload the page.")
    inbox, posted = campaigns.folders(cid)
    tz = engine.ZoneInfo(engine.load_settings()["timezone"])
    now = engine.dt.datetime.now(tz)
    item = dict(item, when=(now + engine.dt.timedelta(minutes=3)).replace(second=0, microsecond=0).isoformat())
    today = now.date().isoformat()
    targets = engine.get_group_targets(key, [item["group"]])
    if item.get("pair"):
        pid = campaigns.schedule_pair(key, item, targets[item["group"]], s, today, inbox)
        engine.finish_item(item, pid, today, inbox, posted, cid)
        campaigns.move_posted(item["file_clean"], today, inbox, posted)
    else:
        pid = engine.schedule_item(key, item, targets[item["group"]], s, today, inbox)
        engine.finish_item(item, pid, today, inbox, posted, cid or "airlearn")
    if not is_airlearn(cid):
        campaigns.advance_caption(cid, 1)
    return {"ok": True, "group": item["group"], "when": item["when"][11:16]}


def run_posting(cid, date, tm):
    key = engine.load_key()
    data, s = plan_for(cid, date, tm)
    inbox, posted = campaigns.folders(cid)
    # already scheduled posts: only the ones you moved are sent again (new time), the rest stay as they are
    plan = [p for p in data["plan"] if not p.get("scheduled") or p.get("moved")]
    STATE.update(running=True, done=0, total=len(plan), errors=[], finished=False, dry=not key, current="",
                 campaign=cid or "airlearn")
    try:
        if not key:
            for item in plan:
                STATE["current"] = item["key"]
                time.sleep(0.15)
                STATE["done"] += 1
            return
        targets = engine.get_group_targets(key, data["groups"])
        moves = [p for p in plan if p.get("scheduled")]
        # move the scheduled ones first, so their old times are free before new videos take them
        for item in moves + [p for p in plan if not p.get("scheduled")]:
            STATE["current"] = item["key"]
            try:
                if item.get("scheduled"):
                    for pid in str(item["post_id"]).split(","):
                        engine._call("PUT", f"/posts/{pid}", key,
                                     {"scheduledFor": item["when"], "timezone": s["timezone"]})
                    log = engine.load_log()
                    for e in log:
                        if str(e.get("post_id")) == str(item["post_id"]):
                            e["when"] = item["when"]
                            e["moved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    engine.save_log(log)
                    STATE["done"] += 1
                    continue
                if item.get("pair"):
                    pid = campaigns.schedule_pair(key, item, targets[item["group"]], s, data["date"], inbox)
                    engine.finish_item(item, pid, data["date"], inbox, posted, cid)
                    campaigns.move_posted(item["file_clean"], data["date"], inbox, posted)
                else:
                    pid = engine.schedule_item(key, item, targets[item["group"]], s, data["date"], inbox)
                    engine.finish_item(item, pid, data["date"], inbox, posted, cid or "airlearn")
                if not is_airlearn(cid):
                    campaigns.advance_caption(cid, 1)
                STATE["done"] += 1
            except engine.ZernioError as e:
                STATE["errors"].append(f"{item['group']} · {item.get('title') or item['file']}: {e}")
            except Exception as e:  # noqa  (one bad video never stops the rest)
                STATE["errors"].append(f"{item['group']} · {item.get('title') or item['file']}: unexpected problem ({e})")
        if not STATE["errors"]:
            skipped(cid).clear()
            if not is_airlearn(cid):
                campaigns.save(cid, {"order": []})   # done: the next batch is mixed in fresh
            if is_airlearn(cid):
                again = engine.build_plan(s, date, tm)
                if not again["missing"]:
                    engine.archive_scripts(data["scripts"], data["date"])
    except engine.ZernioError as e:
        STATE["errors"].append(str(e))
    except Exception as e:  # noqa
        STATE["errors"].append(f"Unexpected problem: {e}")
    finally:
        STATE.update(running=False, finished=True, current="")
        if STATE["errors"]:          # keep a record, so it can be checked later
            try:
                with open(os.path.join(engine.ROOT, "app", "posting_errors.log"), "a", encoding="utf-8") as f:
                    f.write(f"\n{time.strftime('%Y-%m-%d %H:%M:%S')}  {cid or 'airlearn'}  "
                            f"{STATE['done']} of {STATE['total']} scheduled\n")
                    for e in STATE["errors"]:
                        f.write(f"   {e}\n")
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _gate(self, u):
        """Online: everything needs the login, except the login page itself."""
        if not engine.ONLINE or u.path in ("/login", "/healthz", "/look.css") or u.path.startswith("/proof/"):
            return True
        if not os.environ.get("POSTER_PASSWORD"):
            self._send(503, "POSTER_PASSWORD isn't set in Railway yet.", "text/plain; charset=utf-8"); return False
        if _cookie_ok(self.headers.get("Cookie")):
            return True
        if self.command == "GET" and not u.path.startswith("/api/"):
            self.send_response(302); self.send_header("Location", "/login"); self.end_headers()
        else:
            self._json({"error": "Log in first."}, 401)
        return False

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/scripts-full":          # the Edit board asks for the scripts, with the shared token instead of the login
            import hmac
            tok = _eb_token()
            if not tok or not hmac.compare_digest((self.headers.get("Authorization") or "").encode(), ("Bearer " + tok).encode()):
                return self._json({"error": "Wrong token."}, 401)
            try:
                return self._json({"scripts": engine.full_scripts(engine.load_settings())})
            except Exception as e:  # noqa
                return self._json({"error": str(e)[:200]}, 500)
        if not self._gate(u):
            return
        if u.path == "/healthz":
            return self._send(200, "ok", "text/plain")
        if u.path == "/login":
            return self._send(200, LOGIN_PAGE.replace("%ERR%", ""), "text/html; charset=utf-8")
        if u.path == "/import":
            with open(os.path.join(HERE, "import.html"), encoding="utf-8") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        cid = valid(q.get("c"))
        inbox, _ = campaigns.folders(cid)
        try:
            if u.path == "/":
                with open(os.path.join(HERE, "home.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path == "/nav.js":
                with open(os.path.join(HERE, "nav.js"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/javascript; charset=utf-8")
            elif u.path == "/look.css":
                with open(os.path.join(HERE, "look.css"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/css; charset=utf-8")
            elif u.path == "/api/home":
                self._json(home_data())
            elif u.path in ("/post", "/post/"):
                with open(os.path.join(HERE, "page.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path in ("/variations", "/variations/"):
                with open(os.path.join(HERE, "variations.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path in ("/stories", "/stories/"):
                with open(os.path.join(HERE, "stories.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path == "/api/stories":
                self._json(stories.view(cid))
            elif u.path.startswith("/proof/"):
                parts = u.path.split("/")      # /proof/<token>  or  /proof/<token>/m/<story id>
                cid = stories.proof_campaign(parts[2] if len(parts) > 2 else "")
                if not cid:
                    return self._send(404, "This link doesn't exist (anymore).", "text/plain; charset=utf-8")
                if len(parts) == 5 and parts[3] == "m":
                    st = next((x for x in stories.load() if x["id"] == parts[4] and x["campaign"] == cid), None)
                    if not st or not os.path.exists(stories.media_path(st)):
                        return self._send(404, "{}")
                    if stories.is_image(st["file"]):
                        with open(stories.media_path(st), "rb") as f:
                            data = f.read()
                        self.send_response(200); self.send_header("Content-Type", mimetypes.guess_type(st["file"])[0] or "image/jpeg")
                        self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "private, max-age=3600"); self.end_headers()
                        self.wfile.write(data); return
                    return self.serve_video(st["file"], os.path.dirname(stories.media_path(st)))
                if len(parts) == 4 and parts[3] == "data":
                    return self._json(stories.proof_view(cid))
                with open(os.path.join(HERE, "proof.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path == "/api/stories/proof":
                self._json({"url": "/proof/" + stories.proof_token(valid(q.get("c", "")))})
            elif u.path.startswith("/story-media/"):
                st = next((x for x in stories.load() if x["id"] == u.path[13:]), None)
                p = stories.media_path(st) if st else None
                if not p or not os.path.exists(p):
                    return self._send(404, "{}")
                ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
                with open(p, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                if q.get("dl"):
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(st['file'])}")
                self.end_headers()
                self.wfile.write(data)
            elif u.path in ("/calendar", "/calendar/"):
                with open(os.path.join(HERE, "calendar.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path == "/api/disk":
                if q.get("archive"):
                    threading.Thread(target=archive_posted, daemon=True).start()
                    return self._json({"started": True, **disk_report()})
                if q.get("clean"):
                    freed = clean_leftovers(part_age=600, piece_age=1800)
                    return self._json({"freed_mb": round(freed / 1e6), **disk_report()})
                self._json(disk_report())
            elif u.path == "/api/caption-check":
                # posts in Zernio whose caption holds more than one #air code (glued captions)
                key, out, page = engine.load_key(), [], 1
                while page <= 30:
                    res = engine._call("GET", f"/posts?limit=100&page={page}", key, tries=1)
                    items = res.get("posts") or res.get("data") or []
                    for it in items:
                        codes = engine.CODE_RE.findall(it.get("content") or "")
                        if len(set(codes)) > 1:
                            out.append({"id": it.get("_id") or it.get("id"), "status": it.get("status"),
                                        "when": it.get("scheduledFor") or it.get("publishedAt"), "codes": codes,
                                        "platforms": [p.get("platform") for p in it.get("platforms") or []]})
                    if len(items) < 100:
                        break
                    page += 1
                self._json({"pages": page, "bad": out})
            elif u.path == "/api/zernio-recent":
                # read-only: Zernio posts created in the last N days (to check what really got scheduled)
                key, out, page = engine.load_key(), [], 1
                since = (engine.dt.datetime.now(engine.dt.timezone.utc) - engine.dt.timedelta(days=int(q.get("days") or 3))).isoformat()
                while page <= 10:
                    res = engine._call("GET", f"/posts?limit=100&page={page}", key, tries=1)
                    items = res.get("posts") or res.get("data") or []
                    for it in items:
                        if str(it.get("createdAt") or "") < since[:19]:
                            continue
                        out.append({"id": it.get("_id") or it.get("id"), "status": it.get("status"), "created": it.get("createdAt"),
                                    "when": it.get("scheduledFor") or it.get("publishedAt"), "text": (it.get("content") or "")[:60],
                                    "accounts": sorted({str((p.get("accountId") or {}).get("username") or (p.get("accountId") or {}).get("name") or "") if isinstance(p.get("accountId"), dict) else str(p.get("accountId")) for p in it.get("platforms") or []}),
                                    "media": [str(m.get("filename") or m.get("url") or "")[-60:] for m in it.get("mediaItems") or []]})
                    if len(items) < 100:
                        break
                    page += 1
                self._json({"posts": out})
            elif u.path == "/api/calendar":
                self._json(calendar_data(q.get("refresh") == "1"))
            elif u.path == "/api/campaigns":
                out = []
                for c in campaigns.list_campaigns():
                    if c["id"] == "airlearn":
                        continue
                    full = campaigns.get(c["id"]) or {}
                    out.append({"id": c["id"], "name": c["name"], "split": bool(full.get("split_platforms"))})
                self._json(out)
            elif u.path == "/api/state":
                self._json(state(cid, q.get("date"), q.get("time"), q.get("refresh") == "1"))
            elif u.path == "/api/status":
                self._json(STATE)
            elif u.path == "/api/pending-disconnect":
                self._json({"pending": campaigns.pending()})
            elif u.path == "/api/zernio-accounts":
                name = q.get("name", "")
                p = next((x for x in campaigns.pending(True) if x["name"] == name), None)
                groups = p["groups"] if p else ([g for g in q.get("groups", "").split(",") if g.strip()] or [name])
                key = engine.load_key()
                if not key:
                    raise ValueError("No Zernio key yet. Add it in Settings.")
                used = campaigns.groups_in_use()
                accs = engine.accounts_in_groups(key, groups)
                mine = {g.strip().lower() for g in groups}
                for x in accs:
                    x["also_used_by"] = sorted({used[g.strip().lower()] for g in x["groups"]
                                                if g.strip().lower() in used and g.strip().lower() not in mine})
                self._json({"name": name, "groups": groups, "accounts": accs})
            elif u.path == "/api/settings":
                s = engine.load_settings() if is_airlearn(cid) else campaigns.get(cid)
                s = dict(s)
                s.pop("campaigns", None)
                if not is_airlearn(cid):
                    s["captions_text"] = "\n\n".join(s.get("captions", []))
                k = engine.load_key()
                s["key_hint"] = f"{k[:6]}…{k[-4:]}" if k else ""
                s["kind"] = "scripts" if is_airlearn(cid) else "captions"
                s["pin_status"] = pin_status(cid or "airlearn")
                self._json(s)
            elif u.path.startswith("/zthumb/") or u.path.startswith("/zvideo/"):
                # a scheduled video that's no longer on the disk: picture / video straight from Zernio
                pid = re.sub(r"[^A-Za-z0-9_-]", "", unquote(u.path[8:]).split(",")[0])[:40]
                url = zernio_media(pid)
                if not url:
                    self._send(404, "{}")
                elif u.path.startswith("/zvideo/"):
                    self.send_response(302); self.send_header("Location", url); self.end_headers()
                else:
                    out = os.path.join(engine.THUMBS, f"z_{pid}.jpg")
                    if not os.path.exists(out):
                        os.makedirs(engine.THUMBS, exist_ok=True)
                        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", "0.5", "-i", url, "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", out],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40)
                    if os.path.exists(out):
                        with open(out, "rb") as f:
                            self._send(200, f.read(), "image/jpeg")
                    else:
                        self._send(404, "{}")
            elif u.path.startswith("/thumb/"):
                p = engine.thumbnail(unquote(u.path[7:]), posted_dir(cid, q.get("p")) or inbox)
                if p:
                    with open(p, "rb") as f:
                        self._send(200, f.read(), "image/png")
                else:
                    self._send(404, "{}")
            elif u.path.startswith("/video/"):
                self.serve_video(unquote(u.path[7:]), posted_dir(cid, q.get("p")) or inbox)
            else:
                self._send(404, "{}")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa
            self._json({"error": str(e)}, 500)

    def serve_video(self, name, inbox):
        path = engine.video_path(name, inbox)
        if not path:
            return self._send(404, "{}")
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a) if a else 0
            end = min(int(b) if b else size - 1, size - 1)
        length = end - start + 1
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "video/quicktime" if name.lower().endswith(".mov") else "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    # ---------------------------------------------------------------- PUT (drag & drop)
    def do_PUT(self):
        u = urlparse(self.path)
        if not self._gate(u):
            return
        if u.path == "/api/upload-piece":
            qs = parse_qs(u.query)
            try:
                return self._json(upload_piece(qs.get("id", [""])[0], int(qs.get("i", ["-1"])[0]), self.rfile,
                                               int(self.headers.get("Content-Length") or 0)))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                clean_leftovers(part_age=600, piece_age=3600)
                msg = "The Poster's storage is full." if getattr(e, "errno", 0) == 28 else f"Couldn't save the piece: {e}"
                return self._json({"error": msg}, 507)
        if u.path == "/api/import-part":
            qs = parse_qs(u.query)
            try:
                return self._json(import_part(qs.get("id", [""])[0], int(qs.get("i", ["0"])[0]), self.rfile,
                                              int(self.headers.get("Content-Length") or 0)))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        qs = parse_qs(u.query)
        if u.path == "/api/story-upload":
            try:
                st = stories.add(valid(qs.get("c", [""])[0]), qs.get("name", [""])[0], self.rfile,
                                 int(self.headers.get("Content-Length") or 0))
                return self._json({"story": st})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if u.path != "/api/upload":
            return self._send(404, "{}")
        name = qs.get("name", [""])[0]
        cid = valid(qs.get("c", [""])[0])
        src = qs.get("src", [""])[0].strip()[:120] or None
        try:
            saved = engine.save_upload(name, self.rfile, int(self.headers.get("Content-Length") or 0),
                                       campaigns.folders(cid)[0], src)
            self._json({"saved": saved})
        except ValueError as e:
            self._json({"error": str(e)}, 400)

    # ---------------------------------------------------------------- POST
    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/login":
            n = int(self.headers.get("Content-Length") or 0)
            pw = parse_qs((self.rfile.read(n) if n else b"").decode()).get("password", [""])[0]
            want = os.environ.get("POSTER_PASSWORD", "")
            if want and hmac.compare_digest(pw.encode(), want.encode()):
                exp = int(time.time()) + 90 * 86400
                self.send_response(302)
                self.send_header("Set-Cookie", f"ps={_sign(exp)}; Path=/; HttpOnly; SameSite=Lax; Max-Age={90 * 86400}; Secure")
                self.send_header("Location", "/"); self.end_headers()
            else:
                time.sleep(0.6)
                self._send(401, LOGIN_PAGE.replace("%ERR%", "Wrong password."), "text/html; charset=utf-8")
            return
        if u.path == "/logout":
            self.send_response(302); self.send_header("Set-Cookie", "ps=; Path=/; Max-Age=0"); self.send_header("Location", "/login"); self.end_headers()
            return
        if not self._gate(u):
            return
        try:
            body = self._body()
            cid = valid(body.get("c"))
            inbox, posted = campaigns.folders(cid)
            if u.path == "/api/upload-finish":
                try:
                    self._json(upload_finish(body.get("id"), body.get("pieces"), body.get("size"), str(body.get("name") or ""),
                                             inbox, (str(body.get("src") or "").strip()[:120] or None)))
                except (ValueError, TypeError) as e:
                    self._json({"error": str(e)}, 400)
                except OSError as e:
                    self._json({"error": "The Poster's storage is full." if getattr(e, "errno", 0) == 28 else str(e)}, 507)
                return
            if u.path == "/api/import-finish":
                try:
                    self._json(import_finish(body.get("id"), body.get("size")))
                except ValueError as e:
                    self._json({"error": str(e)}, 400)
                return
            if u.path == "/api/story-save":
                try:
                    self._json({"story": stories.update(body.get("id"), body)})
                except ValueError as e:
                    self._json({"error": str(e)}, 400)
                return
            if u.path == "/api/story-delete":
                self._json(stories.remove(body.get("id"), engine.load_key()))
                return
            if u.path == "/api/story-done":
                try:
                    self._json({"story": stories.mark_done(body.get("id"), body.get("group"), body.get("done"))})
                except ValueError as e:
                    self._json({"error": str(e)}, 400)
                return
            if u.path == "/api/stories-schedule":
                key = engine.load_key()
                if not key:
                    self._json({"problems": ["Add your Zernio key in Settings first."]})
                    return
                self._json({"problems": stories.schedule_all(cid, key)})
                return
            if u.path == "/api/post-now":
                try:
                    self._json(post_now(cid, body.get("date"), body.get("time"), body.get("key", "")))
                except (ValueError, engine.ZernioError) as e:
                    self._json({"error": str(e)}, 400)
                return
            if u.path in ("/api/pause", "/api/resume"):
                try:
                    self._json(pause_campaign(cid) if u.path == "/api/pause" else resume_campaign(cid))
                except (ValueError, engine.ZernioError) as e:
                    self._json({"error": str(e)}, 400)
                return
            if u.path == "/api/post" and (cid or "airlearn") in load_paused():
                self._json({"error": "This campaign is paused. Resume it first."}, 400)
                return
            if u.path == "/api/post":
                if not STATE["running"]:
                    threading.Thread(target=run_posting, args=(cid, body.get("date"), body.get("time")),
                                     daemon=True).start()
                self._json({"started": True})
            elif u.path == "/api/skip":
                sk = skipped(cid)
                (sk.add if body.get("skip", True) else sk.discard)(body.get("key", ""))
                self._json({"ok": True})
            elif u.path == "/api/settings":
                if isinstance(body.get("links"), dict):
                    threading.Thread(target=push_notion_links, args=(body["links"],), daemon=True).start()
                if is_airlearn(cid):
                    engine.save_settings(body)
                else:
                    campaigns.save(cid, body)
                    if (body.get("zernio_key") or "").strip():
                        engine.save_settings({"zernio_key": body["zernio_key"]})
                CONN["at"] = 0
                self._json({"ok": True})
            elif u.path == "/api/views-goal":
                goal = max(0, int(body.get("goal") or 0))
                if is_airlearn(cid):
                    engine.save_settings({"views_goal": goal})
                else:
                    campaigns.save(cid, {"views_goal": goal})
                self._json({"ok": True})
            elif u.path == "/api/new-campaign":
                new_id = campaigns.save("__new__", body)
                eb = False
                try:      # same campaign on the Edit board, so tickets can use it
                    import urllib.request
                    if _eb_token():
                        req = urllib.request.Request(EDITBOARD + "/api/poster/campaign", data=json.dumps({"name": (campaigns.get(new_id) or {}).get("name") or body.get("name", "")}).encode(),
                                                     method="POST", headers={"Authorization": "Bearer " + _eb_token(), "Content-Type": "application/json"})
                        urllib.request.urlopen(req, timeout=15).read(); eb = True
                except Exception:  # noqa
                    pass
                self._json({"ok": True, "id": new_id, "editboard": eb})
            elif u.path == "/api/open-folder":
                if engine.ONLINE:
                    raise ValueError("The Poster is online now: drag your videos onto the page instead of opening a folder.")
                subprocess.Popen(["open", posted if body.get("which") == "posted" else inbox])
                self._json({"ok": True})
            elif u.path == "/api/rename":
                old = engine.video_path(body.get("file", ""), inbox)
                new = os.path.basename((body.get("new") or "").strip())
                if not old:
                    raise ValueError("That file isn't in the folder anymore. Click Refresh.")
                if not new:
                    raise ValueError("Type a new name.")
                if not os.path.splitext(new)[1]:
                    new += os.path.splitext(old)[1]          # keep .mp4 / .mov when it's left out
                if os.path.splitext(new)[1].lower() not in engine.VIDEO_EXT:
                    raise ValueError("Keep the video extension (.mp4 or .mov).")
                dest = os.path.join(inbox, new)
                if os.path.exists(dest) and os.path.normcase(dest) != os.path.normcase(old):
                    raise ValueError(f"There is already a file called {new}.")
                os.rename(old, dest)
                src = engine.take_source(inbox, os.path.basename(old))
                if src:
                    engine.remember_source(inbox, new, src)
                self._json({"ok": True, "file": new})
            elif u.path == "/api/ready-add":
                files = body.get("files") or ready_files(cid)["files"]
                self._json({"ok": True, "added": ready_add(cid, inbox, files)})
            elif u.path == "/api/delete-video":
                p = engine.video_path(body.get("file", ""), inbox)
                if p:
                    campaigns.to_bin(p)
                    engine.take_source(inbox, os.path.basename(p))
                skipped(cid).discard(body.get("key", ""))
                self._json({"ok": True})
            elif u.path == "/api/clear-duplicates":
                self._json({"moved": clear_duplicates(0, [cid] if body.get("only") else None)})
            elif u.path == "/api/recover-log":
                self._json(recover_log(int(body.get("days") or 4)))
            elif u.path == "/api/delete-campaign":
                if is_airlearn(cid):
                    raise ValueError("Airlearn can't be deleted.")
                gone = campaigns.delete(cid)
                SKIPPED.pop(cid, None)
                CONN["at"] = 0
                self._json({"ok": True, **gone})
            elif u.path == "/api/disconnect":
                key = engine.load_key()
                done, failed = [], []
                for aid in body.get("ids", []):
                    try:
                        engine.disconnect_account(key, aid)
                        done.append(aid)
                    except Exception as ex:  # noqa
                        failed.append({"id": aid, "error": str(ex)})
                if not failed:
                    campaigns.set_pending(body.get("name", ""), None)
                self._json({"ok": not failed, "done": done, "failed": failed})
            elif u.path == "/api/pending-later":
                campaigns.set_pending(body.get("name", ""), None if body.get("keep") else 24 * 3600)
                self._json({"ok": True})
            elif u.path == "/api/remove":
                p = engine.video_path(body.get("file", ""), inbox)
                if p:
                    trash = os.path.join(posted, "removed")
                    os.makedirs(trash, exist_ok=True)
                    os.replace(p, os.path.join(trash, os.path.basename(p)))
                self._json({"ok": True})
            else:
                self._send(404, "{}")
        except Exception as e:  # noqa
            self._json({"error": str(e)}, 400)


IMPORT_OK = re.compile(r"^(settings\.json|zernio_key\.txt|editboard_token\.txt|app/(posted_log|saved_scripts|stories|upload_sources|views_cache)\.json"
                       r"|1 - Drop videos and script here/[^/]+|Campaigns/[^/]+/1 - Drop videos here/[^/]+|Stories/.+)$")


def _import_path(uid):
    if not re.fullmatch(r"[a-z0-9]{6,32}", uid or ""):
        raise ValueError("Bad upload id.")
    return os.path.join(engine.ROOT, "app", f"import-{uid}.zip")


# ---- videos uploaded in pieces of 8 MB (a slow connection never hits Railway's 5-minute limit per request)
PIECE_DIR = os.path.join(engine.ROOT, "app", "pieces")


def _piece_dir(uid):
    if not re.fullmatch(r"[a-z0-9]{16,40}", str(uid or "")):
        raise ValueError("Bad upload id.")
    return os.path.join(PIECE_DIR, uid)


def upload_piece(uid, index, stream, length):
    if length <= 0 or length > 16 * 1024 * 1024 or index < 0 or index > 20000:
        raise ValueError("Piece too big.")
    d = _piece_dir(uid)
    os.makedirs(d, exist_ok=True)
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("The piece didn't arrive whole. Try again.")
    tmp = os.path.join(d, f"{index}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, os.path.join(d, str(index)))
    return {"ok": True}


def upload_finish(uid, pieces, size, name, inbox, src):
    """Puts the pieces together and saves the video like a normal upload."""
    d = _piece_dir(uid)
    paths = [os.path.join(d, str(i)) for i in range(int(pieces))]
    missing = [i for i, p in enumerate(paths) if not os.path.exists(p)]
    if missing:
        raise ValueError(f"{name}: {len(missing)} pieces are missing. Try again.")
    total = sum(os.path.getsize(p) for p in paths)
    if int(size) != total:
        raise ValueError(f"{name}: the file didn't arrive whole. Try again.")

    class Joined:
        def __init__(self):
            self.i, self.f = 0, None

        def read(self, n):
            while self.i < len(paths):
                if not self.f:
                    self.f = open(paths[self.i], "rb")
                b = self.f.read(n)
                if b:
                    return b
                self.f.close(); self.f = None; self.i += 1
            return b""

    try:
        saved = engine.save_upload(name, Joined(), total, inbox, src)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return {"saved": saved}


def import_part(uid, index, stream, length):
    """One piece of the backup (pieces arrive in order; a repeated piece overwrites its own spot)."""
    if not engine.ONLINE:
        raise ValueError("Importing is only for the online Poster.")
    if length <= 0 or length > 32 * 1024 * 1024:
        raise ValueError("Piece too big.")
    p = _import_path(uid)
    data = stream.read(length)
    if index == 0:                  # a new upload: clear half-finished ones from earlier tries
        d = os.path.join(engine.ROOT, "app")
        for f in os.listdir(d):
            if f.startswith("import-") and f.endswith(".zip"):
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass
    with open(p, "r+b" if os.path.exists(p) else "wb") as f:
        f.seek(index * IMPORT_PIECE)
        f.write(data)
        f.truncate(index * IMPORT_PIECE + len(data))
    return {"ok": True, "have": os.path.getsize(p)}


IMPORT_PIECE = 8 * 1024 * 1024


def import_finish(uid, size):
    p = _import_path(uid)
    if not os.path.exists(p) or os.path.getsize(p) != int(size or -1):
        raise ValueError("Part of the file is missing. Try again.")
    try:
        return import_backup_file(p)
    finally:
        try:
            os.remove(p)
        except OSError:
            pass


def import_backup_file(path):
    """Restores the Mac backup (a .zip) onto the online disk. Only the Poster's own files are taken."""
    import zipfile
    try:
        n = 0
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                name = info.filename.replace("\\", "/").lstrip("/")
                name = name.split("/", 1)[1] if name.startswith("Airlearn Poster/") else name
                if info.is_dir() or ".." in name.split("/") or not IMPORT_OK.match(name) or "/." in "/" + name:
                    continue
                dest = os.path.join(engine.ROOT, *name.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                n += 1
        campaigns.list_campaigns()
        return {"ok": True, "files": n}
    except zipfile.BadZipFile:
        raise ValueError("That isn't a valid backup .zip.")


def runway_now():
    """Days of posts each campaign has without the editor: what's scheduled + what's waiting in Posting."""
    d = calendar_data(False)
    today, now = d.get("today"), d.get("now")
    out = {}
    for c in d["campaigns"]:
        days = sorted({p["day"] for p in d["posts"] if p["campaign"] == c["id"] and p["day"] >= today})
        upcoming = any(p["campaign"] == c["id"] and p["when"] > now for p in d["posts"])
        left = 0
        if days and upcoming:
            left = (engine.dt.date.fromisoformat(days[-1]) - engine.dt.date.fromisoformat(today)).days
        tgt = max(1, int(c.get("target") or 1))
        out[c["name"]] = {"days": round(left + (c.get("coming") or {}).get("poster", 0) / tgt, 1), "target": tgt}
    return out


_ZMEDIA = {}


def zernio_media(pid):
    """The video file Zernio keeps for a post (cached)."""
    if not pid:
        return ""
    if pid in _ZMEDIA:
        return _ZMEDIA[pid]
    try:
        post = engine._call("GET", f"/posts/{pid}", engine.load_key(), tries=1)
        post = post.get("post", post)
        m = (post.get("mediaItems") or [{}])[0]
        url = str(m.get("url") or "")
    except Exception:  # noqa
        url = ""
    if url.startswith("https://"):
        _ZMEDIA[pid] = url
    return url if url.startswith("https://") else ""


def recover_log(days=4):
    """Posts that are in Zernio but missing from the posting log (e.g. after the log got cut off): add them back."""
    key = engine.load_key()
    if not key:
        return {"added": 0, "error": "no Zernio key"}
    groups = engine._call("GET", "/account-groups", key).get("groups", [])
    group_of = {}
    for g in groups:
        for aid in g.get("accountIds", []):
            group_of.setdefault(aid, g.get("name", ""))
    camp_of = {}          # zernio group name (lower) -> (campaign id, group label)
    for g in engine.load_settings().get("groups", []):
        camp_of[str(g.get("zernio_group", "")).strip().lower()] = ("airlearn", g.get("zernio_group", ""))
    for c in campaigns.list_campaigns():
        for gname in (campaigns.get(c["id"]) or {}).get("zernio_groups") or []:
            camp_of[str(gname).strip().lower()] = (c["id"], gname)
    log = engine.load_log()
    have = {x.strip() for e in log for x in str(e.get("post_id") or "").split(",")}
    since = (engine.dt.datetime.now(engine.dt.timezone.utc) - engine.dt.timedelta(days=days)).isoformat()[:19]
    added, page = [], 1
    while page <= 10:
        res = engine._call("GET", f"/posts?limit=100&page={page}", key, tries=1)
        items = res.get("posts") or res.get("data") or []
        for it in items:
            pid = str(it.get("_id") or it.get("id") or "")
            if not pid or pid in have or str(it.get("createdAt") or "") < since:
                continue
            if str(it.get("status") or "").lower() not in ("scheduled", "published", "posted", "publishing"):
                continue
            accs = [(p.get("accountId") or {}).get("_id") if isinstance(p.get("accountId"), dict) else p.get("accountId") for p in it.get("platforms") or []]
            gname = next((group_of.get(a) for a in accs if group_of.get(a)), "")
            cid, glabel = camp_of.get(gname.strip().lower(), (None, gname))
            when = it.get("scheduledFor") or it.get("publishedAt")
            if not cid or not when:
                continue
            media = (it.get("mediaItems") or [{}])[0]
            fname = str(media.get("filename") or str(media.get("url") or "").rsplit("/", 1)[-1] or "video.mp4")
            log.append({"key": f"recovered:{pid}", "campaign": cid, "group": glabel, "when": str(when).replace("Z", "+00:00"),
                        "post_id": pid, "file": fname, "source": "recovered", "logged_at": engine.dt.datetime.now().isoformat()})
            have.add(pid)
            added.append(f"{cid}/{glabel}")
        if len(items) < 100:
            break
        page += 1
    if added:
        engine.save_log(log)
    from collections import Counter
    return {"added": len(added), "per_group": dict(Counter(added))}


PIN_FILE = os.path.join(engine.ROOT, "app", "pinned.json")


def _pin_text(cid):
    if cid in (None, "", "airlearn"):
        return str(engine.load_settings().get("pin_comment") or "").strip()
    return str((campaigns.get(cid) or {}).get("pin_comment") or "").strip()


def _acc_id(a):
    return str(a.get("_id") or a.get("id") or "") if isinstance(a, dict) else str(a or "")


def pin_round():
    """For every TikTok post that went out in the last 2 days: add the campaign's comment and pin it (once)."""
    key = engine.load_key()
    if not key:
        return
    try:
        with open(PIN_FILE, encoding="utf-8") as f:
            done = json.load(f)
    except (OSError, ValueError):
        done = {}
    now = engine.dt.datetime.now(engine.dt.timezone.utc)
    changed = False
    rows = [(p.strip(), e) for e in engine.load_log() for p in str(e.get("post_id") or "").split(",")]
    for pid, e in rows:      # a two-version video has two Zernio posts ("id1,id2")
        cid = e.get("campaign") or "airlearn"
        if not pid or pid == "?":
            continue
        text = _pin_text(cid)
        if not text:
            continue
        try:
            w = engine.dt.datetime.fromisoformat(str(e.get("when", "")).replace("Z", "+00:00"))
            if w.tzinfo is None:
                w = w.replace(tzinfo=engine.dt.timezone.utc)
        except ValueError:
            continue
        if not (now - engine.dt.timedelta(days=2) < w < now - engine.dt.timedelta(minutes=5)) or (done.get(pid) or {}).get("all"):
            continue
        try:
            post = engine._call("GET", f"/posts/{pid}", key, tries=1)
            post = post.get("post", post)
        except Exception:  # noqa
            continue
        for pl in post.get("platforms") or []:
            if pl.get("platform") != "tiktok":
                continue
            acc = _acc_id(pl.get("accountId"))
            k = f"{pid}|{acc}"
            d = done.get(k) or {}
            if d.get("ok") or d.get("tries", 0) >= 3 or not acc:
                continue
            if str(pl.get("status") or post.get("status") or "").lower() not in ("published", "posted", "live"):
                continue
            d.update(tries=d.get("tries", 0) + 1, at=now.isoformat(), campaign=cid)
            try:
                cmt = d.get("comment")
                if not cmt:
                    idem = str(uuid.uuid5(uuid.NAMESPACE_URL, f"poster-pin/{k}"))
                    r = engine._call("POST", f"/inbox/comments/{pid}", key, {"accountId": acc, "message": text}, {"Idempotency-Key": idem}, tries=1)
                    cmt = d["comment"] = str((r.get("data") or r).get("commentId") or "")
                if not cmt:
                    raise RuntimeError("Zernio didn't return the comment")
                ok = False
                for target in [pid] + ([str(pl["platformPostId"])] if pl.get("platformPostId") else []):
                    try:
                        engine._call("POST", f"/inbox/comments/{target}/{cmt}/pin", key, {"accountId": acc}, tries=1)
                        ok = True
                        break
                    except Exception as err:  # noqa
                        last = err
                if not ok:
                    raise last
                d.update(ok=True, error="")
            except Exception as err:  # noqa
                d["error"] = str(err)[:200]
            done[k] = d
            changed = True
            time.sleep(12)          # TikTok allows about one pin call per 10 seconds
        tks = [f"{pid}|{_acc_id(pl.get('accountId'))}" for pl in post.get("platforms") or [] if pl.get("platform") == "tiktok"]
        if all((done.get(t) or {}).get("ok") or (done.get(t) or {}).get("tries", 0) >= 3 for t in tks):
            done[pid] = {"all": True, "campaign": "_"}      # nothing left to do for this post
            changed = True
    if changed:
        with open(PIN_FILE, "w", encoding="utf-8") as f:
            json.dump(done, f, indent=1)


def pin_status(cid):
    try:
        with open(PIN_FILE, encoding="utf-8") as f:
            done = json.load(f)
    except (OSError, ValueError):
        return {"pinned": 0, "error": ""}
    mine = [d for d in done.values() if (d.get("campaign") or "airlearn") == (cid or "airlearn")]
    errs = sorted((d for d in mine if not d.get("ok") and d.get("error")), key=lambda d: d.get("at", ""))
    return {"pinned": sum(1 for d in mine if d.get("ok")), "error": errs[-1]["error"] if errs else ""}


def pin_loop():
    time.sleep(90)
    while True:
        try:
            pin_round()
        except Exception as e:  # noqa
            print("pin round failed:", str(e)[:200], flush=True)
        time.sleep(15 * 60)


def runway_loop():
    """Tell the Edit board every 10 minutes which campaigns are running out, so their videos go to the top."""
    import urllib.request
    time.sleep(30)
    while True:
        try:
            tok = _eb_token()
            if tok:
                body = json.dumps({"campaigns": runway_now()}).encode()
                req = urllib.request.Request(EDITBOARD + "/api/poster/runway", data=body, method="POST",
                                             headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # noqa
            print("runway push failed:", str(e)[:200], flush=True)
        time.sleep(600)


# ---- posted videos move to R2 (through the Edit board) so the small disk never fills up
ARCHIVE_FILE = os.path.join(engine.ROOT, "app", "archive.json")
_ARCH_LOCK = threading.Lock()


def load_archive():
    try:
        with open(ARCHIVE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save_archive(lst):
    tmp = ARCHIVE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(lst, f)
    os.replace(tmp, ARCHIVE_FILE)


def archive_posted(keep_days=0, limit=None):
    """Posted videos older than keep_days: fingerprint, upload to R2, then remove from the disk."""
    import urllib.request
    tok = _eb_token()
    if not tok or not _ARCH_LOCK.acquire(blocking=False):
        return {"moved": 0, "error": "no_token" if not tok else "busy"}
    moved, freed, err = 0, 0, ""
    try:
        if shutil.disk_usage(engine.ROOT).free < 300e6:   # a full disk can't even write the list: drop the preview cache first
            tdir = os.path.join(engine.ROOT, "app", "thumbs")
            if os.path.isdir(tdir):
                shutil.rmtree(tdir, ignore_errors=True)
                os.makedirs(tdir, exist_ok=True)
        lst = load_archive()
        today = engine.dt.date.today()
        roots = [("airlearn", engine.POSTED)]
        cdir = os.path.join(engine.ROOT, "Campaigns")
        if os.path.isdir(cdir):
            roots += [(d.lower(), os.path.join(cdir, d, "2 - Posted")) for d in os.listdir(cdir)]
        for cname, root in roots:
            if not os.path.isdir(root):
                continue
            for day in sorted(os.listdir(root)):
                try:
                    if (today - engine.dt.date.fromisoformat(day)).days <= keep_days:
                        continue
                except ValueError:
                    continue
                ddir = os.path.join(root, day)
                for dp, _, files in os.walk(ddir):
                    for f in files:
                        if os.path.splitext(f)[1].lower() not in engine.VIDEO_EXT:
                            continue
                        pth = os.path.join(dp, f)
                        size = os.path.getsize(pth)
                        rel = os.path.relpath(pth, root).replace(os.sep, "/")
                        key = f"poster-archive/{cname}/{rel}"
                        try:
                            fp = engine._fingerprint(pth)
                            req = urllib.request.Request(EDITBOARD + "/api/poster/archive-url", data=json.dumps({"key": key}).encode(),
                                                         method="POST", headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
                            url = json.load(urllib.request.urlopen(req, timeout=20))["url"]
                            with open(pth, "rb") as fh:
                                put = urllib.request.Request(url, data=fh, method="PUT", headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"})
                                urllib.request.urlopen(put, timeout=900).read()
                            lst.append({"campaign": cname, "root": os.path.relpath(root, engine.ROOT), "day": day, "file": f,
                                        "key": key, "size": size, "fp": fp, "at": time.time()})
                            _save_archive(lst)
                            os.remove(pth)
                            moved += 1; freed += size
                            if limit and moved >= limit:
                                return {"moved": moved, "freed_mb": round(freed / 1e6), "error": ""}
                        except Exception as e:  # noqa
                            err = f"{f}: {str(e)[:150]}"
                            print("archive failed:", err, flush=True)
    finally:
        _ARCH_LOCK.release()
    return {"moved": moved, "freed_mb": round(freed / 1e6), "error": err}


def clean_leftovers(part_age=1800, piece_age=6 * 3600):
    """Uploads that were cut off leave .part files and pieces behind; on a 5 GB disk they fill it up."""
    freed, now = 0, time.time()
    for root, _, files in os.walk(engine.ROOT):
        for f in files:
            pth = os.path.join(root, f)
            try:
                if f.endswith(".part") and now - os.path.getmtime(pth) > part_age:
                    freed += os.path.getsize(pth); os.remove(pth)
            except OSError:
                pass
    if os.path.isdir(PIECE_DIR):
        for d in os.listdir(PIECE_DIR):
            pd = os.path.join(PIECE_DIR, d)
            try:
                if now - os.path.getmtime(pd) > piece_age:
                    for r2, _, fs in os.walk(pd):
                        freed += sum(os.path.getsize(os.path.join(r2, x)) for x in fs)
                    shutil.rmtree(pd, ignore_errors=True)
            except OSError:
                pass
    return freed


def disk_report():
    tot, used, free = shutil.disk_usage(engine.ROOT)
    sizes = {}
    for root, _, files in os.walk(engine.ROOT):
        top = os.path.relpath(root, engine.ROOT).split(os.sep)[:3]
        k = "/".join(top)
        for f in files:
            try:
                sizes[k] = sizes.get(k, 0) + os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    big = sorted(sizes.items(), key=lambda x: -x[1])[:12]
    return {"total_gb": round(tot / 1e9, 2), "used_gb": round(used / 1e9, 2), "free_gb": round(free / 1e9, 2),
            "biggest": [[k, round(v / 1e6)] for k, v in big]}


def clear_duplicates(min_age_h=24, cids=None):
    """Videos that were already posted (dropped in twice by mistake) go to the Bin after a day."""
    gone = 0
    ids = cids or (["airlearn"] + [c["id"] for c in campaigns.list_campaigns() if c["id"] != "airlearn"])
    for cid in ids:
        try:
            st = state(cid)
        except Exception:  # noqa
            continue
        inbox = campaigns.folders(cid)[0]
        for h in st.get("held") or []:
            if "already posted" not in str(h.get("reason", "")):
                continue
            p = engine.video_path(h.get("file", ""), inbox)
            if not p or time.time() - os.path.getmtime(p) < min_age_h * 3600:
                continue
            try:
                campaigns.to_bin(p)
                engine.take_source(inbox, os.path.basename(p))
                gone += 1
            except OSError:
                pass
    if gone:
        print(f"moved {gone} already-posted duplicates to the Bin", flush=True)
    return gone


def cleanup_loop():
    """Online the disk is small: posted videos go to R2 after a day and leave the disk after 2 days; the Bin is emptied after 1 day."""
    while True:
        try:
            clean_leftovers()
            # Zernio already has every scheduled video, so the disk copy can go to R2 right away;
            # when space runs low, today's posted videos go too
            archive_posted(keep_days=-1 if shutil.disk_usage(engine.ROOT).free < 1.2e9 else 0)
            clear_duplicates()
            cut = time.time() - 7 * 86400
            if os.path.isdir(PIECE_DIR):        # half-finished uploads older than a day
                for d in os.listdir(PIECE_DIR):
                    pd = os.path.join(PIECE_DIR, d)
                    if os.path.getmtime(pd) < time.time() - 86400:
                        shutil.rmtree(pd, ignore_errors=True)
            dirs = [(engine.POSTED, 2), (os.path.join(engine.ROOT, "Bin"), 1)]
            cdir = os.path.join(engine.ROOT, "Campaigns")
            if os.path.isdir(cdir):
                dirs += [(os.path.join(cdir, d, "2 - Posted"), 2) for d in os.listdir(cdir)]
            for d, days in dirs:
                cut = time.time() - days * 86400
                for root, _, files in os.walk(d):
                    for f in files:
                        p = os.path.join(root, f)
                        if os.path.getmtime(p) < cut and os.path.splitext(f)[1].lower() in engine.VIDEO_EXT | {".png", ".jpg", ".jpeg"}:
                            os.remove(p)
        except Exception:  # noqa
            pass
        time.sleep(1800)


def main():
    os.makedirs(engine.INBOX, exist_ok=True)
    os.makedirs(engine.POSTED, exist_ok=True)
    engine.load_settings()
    def doc_watch():
        while True:
            try:
                engine.background_doc_check(engine.load_settings())
            except Exception:  # noqa  (no internet etc.: try again next round)
                pass
            time.sleep(15 * 60)
    threading.Thread(target=doc_watch, daemon=True).start()
    threading.Thread(target=stories.reminder_loop, args=(PORT,), daemon=True).start()
    if engine.ONLINE:
        threading.Thread(target=cleanup_loop, daemon=True).start()
        threading.Thread(target=runway_loop, daemon=True).start()
        threading.Thread(target=pin_loop, daemon=True).start()
        threading.Thread(target=lambda: (time.sleep(60), push_notion_links(engine.load_settings().get("links"))), daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://127.0.0.1:{PORT}/"
    campaigns.list_campaigns()
    print(f"Poster is running at {url}\nKeep this window open while you post. Close it when you're done.")
    if "--no-browser" not in sys.argv and not engine.ONLINE:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
