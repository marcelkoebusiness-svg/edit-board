"""
Airlearn Poster - engine
Reads the scripts document, matches it to the video files (by #air code),
builds the posting schedule and sends everything to Zernio.

Only uses the Python standard library (pypdf is optional, for PDF scripts).
"""
import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

# Online (Railway) the data lives on a disk set by POSTER_DATA; on the Mac it's the folder around app/.
ONLINE = bool(os.environ.get("POSTER_DATA"))
ROOT = os.environ.get("POSTER_DATA") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.makedirs(os.path.join(ROOT, "app"), exist_ok=True)
INBOX = os.path.join(ROOT, "1 - Drop videos and script here")
POSTED = os.path.join(ROOT, "2 - Posted")
SETTINGS_FILE = os.path.join(ROOT, "settings.json")
KEY_FILE = os.path.join(ROOT, "zernio_key.txt")
LOG_FILE = os.path.join(ROOT, "app", "posted_log.json")

API = os.environ.get("ZERNIO_API_BASE", "https://zernio.com/api/v1")
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
OLD_SCRIPT_DAYS = 4
# writing systems that PDF text extraction tends to scramble (right-to-left and Indic scripts, Thai)
RISKY_PDF = re.compile("[֐-ࣿऀ-෿฀-๿יִ-﷿ﹰ-﻿]")
SCRIPT_EXT = {".docx", ".txt", ".pdf"}

# ---------------------------------------------------------------- settings

DEFAULT_SETTINGS = {
    "_help": "header = the account name above the scripts in Airlearn's doc. zernio_group = the exact group name in Zernio.",
    "groups": [
        {"header": "learnwith.marcel", "zernio_group": "Air1", "label": "Vietnamese"},
        {"header": "learnwith.marcel12", "zernio_group": "Air2", "label": "Indonesian"},
        {"header": "learnwith.marcel32", "zernio_group": "Air3", "label": "Arabic"},
        {"header": "Marcel Koehoorn — Acct 2", "zernio_group": "Air4", "label": "Test languages", "takes_extra": True},
        {"header": "Marcel Koehoorn — Acct 3", "zernio_group": "Air5", "label": "Test languages", "takes_extra": True},
    ],
    "brand": "Airlearn",
    "first_post_time": "18:00",
    "timezone": "Asia/Ho_Chi_Minh",
    "minutes_between_posts": 60,
    "slots_per_account": 5,
    "youtube_title_max": 100,
}


def load_settings():
    if not os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_SETTINGS, f, indent=2, ensure_ascii=False)
    with open(SETTINGS_FILE, encoding="utf-8") as f:
        s = json.load(f)
    for k, v in DEFAULT_SETTINGS.items():
        s.setdefault(k, v)
    defaults = {g["header"]: g for g in DEFAULT_SETTINGS["groups"]}
    for g in s["groups"]:
        d = defaults.get(g["header"], {})
        g.setdefault("label", d.get("label", ""))
        g.setdefault("takes_extra", d.get("takes_extra", False))
    return s


def load_key():
    key = os.environ.get("ZERNIO_API_KEY", "").strip()
    if not key and os.path.exists(KEY_FILE):
        with open(KEY_FILE, encoding="utf-8") as f:
            key = f.read().strip()
    if key.lower().startswith("paste"):
        key = ""
    return key


# ---------------------------------------------------------------- reading scripts

BIDI = re.compile("[​‎‏‪-‮⁦-⁩﻿]")
SLOT_RE = re.compile(r"Slot\s+(\d+)\s*(?:[·•\-–—:.|)]|$)\s*(.*)", re.I)
DATE_LINE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
# an account header right above a "Slot" line: "Marcel Koehoorn — Acct 4" or a handle like "learnwith.marcel32"
HEADER_RE = re.compile(r".{0,60}\bAcct\.?\s*\d+|@?[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", re.I)
CODE_RE = re.compile(r"#?\bair(\d{3,8})\b", re.I)
STOP_RE = re.compile(
    r"^(Expression|Note|NOTE|AI Voiceover|Persistent Hook|Inspiration|Script|"
    r"Video Structure|Video Guidelines|Creator speech|AI speech|Text overlay|Slot\s+\d|●)",
)


def _docx_lines(path):
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    lines = []
    for p in root.iter(ns + "p"):
        buf = ""
        for el in p.iter():
            if el.tag == ns + "t" and el.text:
                buf += el.text
            elif el.tag in (ns + "br", ns + "cr"):
                buf += "\n"
            elif el.tag == ns + "tab":
                buf += " "
        lines.extend(buf.split("\n"))
    return lines


def _pdf_lines(path):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise RuntimeError("PDF needs the 'pypdf' package. Easier: download the Google Doc as Word (.docx).")
    text = "\n".join((pg.extract_text(extraction_mode="layout") or "") for pg in PdfReader(path).pages)
    return text.split("\n")


def read_lines(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        lines = _docx_lines(path)
    elif ext == ".pdf":
        lines = _pdf_lines(path)
    else:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    # a slot marker glued to the end of the previous line (PDF page breaks)
    out = []
    for ln in lines:
        ln = BIDI.sub("", ln).replace(" ", " ").rstrip()
        m = re.search(r"Slot\s+\d+\s*·", ln)
        if m and m.start() > 0:
            out.append(ln[: m.start()].rstrip())
            out.append(ln[m.start():])
        else:
            out.append(ln)
    return out


_PARSE_CACHE = {}


def parse_scripts(path, known_headers):
    """Same as _parse_scripts, but remembers the result until the file changes (PDFs are slow to read)."""
    import copy
    key = (path, os.path.getmtime(path), os.path.getsize(path), tuple(known_headers))
    if key not in _PARSE_CACHE:
        _PARSE_CACHE.clear() if len(_PARSE_CACHE) > 20 else None
        _PARSE_CACHE[key] = _parse_scripts(path, known_headers)
    return copy.deepcopy(_PARSE_CACHE[key])


def _parse_scripts(path, known_headers):
    """Returns list of dicts: header, slot, code, language, title, caption."""
    lines = read_lines(path)
    known = {h.strip().lower(): h for h in known_headers}
    scripts, cur, header = [], None, None
    caption_mode = False
    # a doc can hold several days: a date line, or an account heading that comes round again, starts a new day
    day = {"n": 0, "label": "", "seen": set()}

    def set_header(h):
        nonlocal header
        if h in day["seen"]:
            day["n"] += 1
            day["seen"] = set()
        day["seen"].add(h)
        header = h

    def finish():
        if cur:
            cap = re.sub(r"\s+", " ", " ".join(cur["_cap"])).strip()
            cur["caption"] = cap
            if not cur["code"]:
                m = CODE_RE.search(cap)
                cur["code"] = m.group(1) if m else None
            del cur["_cap"]
            cur.pop("_capdone", None)
            scripts.append(cur)

    prev_text = ""
    for i, raw in enumerate(lines):
        line = raw.strip()
        # markdown export: "# learnwith.marcel", "## Slot 1 · …", "**\#air123**", "**Caption:** …"
        heading = re.match(r"^#{1,6}\s+", line) is not None
        line = re.sub(r"^#{1,6}\s+", "", line).replace("**", "").replace("\\#", "#").replace("\\_", "_").strip()
        if not line:
            continue
        low = line.lower()
        dm = DATE_LINE_RE.fullmatch(line)
        if dm:
            if day["seen"] or scripts or cur:
                day["n"] += 1
            day["seen"] = set()
            day["label"] = dm.group(1)
            caption_mode = False
            prev_text = ""
            continue
        if low in known:
            set_header(known[low])
            caption_mode = False
            prev_text = line
            continue
        m = SLOT_RE.match(line)
        if heading and not m and not dm and not HEADER_RE.fullmatch(line):
            # e.g. "# Tab 1": a new part of the doc, not part of the script above
            finish(); cur = None; caption_mode = False; prev_text = line
            continue
        if m:
            finish()
            caption_mode = False
            slot = int(m.group(1))
            if prev_text and prev_text.lower() not in known and HEADER_RE.fullmatch(prev_text):
                set_header(prev_text)  # a new account header (e.g. "Marcel Koehoorn — Acct 4")
            title = m.group(2)
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if not title.rstrip().endswith(")") and nxt.startswith("("):
                title += " " + nxt
            lang = re.findall(r"\(([^()]*)\)\s*$", title)
            cur = {"header": header, "slot": slot, "code": None, "day": day["n"], "day_label": day["label"],
                   "language": lang[-1] if lang else "", "title": title, "_cap": []}
            prev_text = line
            continue
        prev_text = line
        if cur is None:
            continue
        if not cur["code"]:
            m = re.fullmatch(r"#air(\d{3,8})", line, re.I)
            if m:
                cur["code"] = m.group(1)
                continue
        if caption_mode:
            if STOP_RE.match(line):
                caption_mode = False
            else:
                cur["_cap"].append(line)
                continue
        if line.startswith("Caption:") and cur.get("_capdone"):
            continue                       # a second caption under the same slot is never this video's
        if line.startswith("Caption:"):
            caption_mode = True
            cur["_capdone"] = True
            rest = line[len("Caption:"):].strip()
            if rest:
                cur["_cap"].append(rest)
        elif line.endswith(":Caption"):  # right-to-left text
            caption_mode = True
            cur["_cap"].append(line[: -len(":Caption")].strip())
    finish()
    return scripts


# ---------------------------------------------------------------- videos

FILE_RE = re.compile(r"air[\s_\-]?(\d{3,8})(?!\d)(?:[\s_\-]*v(\d+))?(?:[\s_\-]*g(\d+))?", re.I)


def _fingerprint(path):
    """Cheap way to spot two identical files: size plus a hash of the start and end."""
    import hashlib
    size = os.path.getsize(path)
    h = hashlib.md5(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(1 << 20))
        if size > 2 << 20:
            f.seek(-(1 << 20), 2)
            h.update(f.read())
    return h.hexdigest()


_FP_CACHE = {}


def posted_fingerprints():
    """Fingerprints of every video that was really posted: from the log, plus the files in the Posted folder."""
    fps = {e["fp"] for e in load_log() if e.get("fp")}
    try:   # videos that moved to R2 (see app.archive_posted) keep counting as posted
        with open(os.path.join(ROOT, "app", "archive.json"), encoding="utf-8") as f:
            fps |= {a["fp"] for a in json.load(f) if a.get("fp")}
    except (OSError, ValueError):
        pass
    for root, dirs, files in os.walk(POSTED):
        dirs[:] = [d for d in dirs if d not in ("removed", "old scripts")]
        for f in files:
            if os.path.splitext(f)[1].lower() in VIDEO_EXT:
                p = os.path.join(root, f)
                k = (p, os.path.getmtime(p), os.path.getsize(p))
                if k not in _FP_CACHE:
                    _FP_CACHE[k] = _fingerprint(p)
                fps.add(_FP_CACHE[k])
    return fps


def scan_videos(folder):
    """Finds the air code in each video name. Takes are numbered automatically:
    every file with the same code is another take (air47621, air47621 2, air47621 (1), air47621 copy...).
    An explicit _v2 is respected when it's free. Exact copies of the same file are set aside."""
    found, bad, copies = [], [], []
    seen_prints = {}
    # shortest name first, so "air47621.mp4" counts as take 1 and as the original of "air47621 copy.mp4"
    for name in sorted(os.listdir(folder), key=lambda n: (len(os.path.splitext(n)[0]), n.lower())):
        if name.startswith("."):
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in VIDEO_EXT:
            continue
        m = FILE_RE.search(name)
        if not m:
            bad.append(name)
            continue
        fp = _fingerprint(os.path.join(folder, name))
        if fp in seen_prints:
            copies.append((name, seen_prints[fp]))
            continue
        seen_prints[fp] = name
        found.append({"file": name, "code": m.group(1), "fp": fp,
                      "asked": int(m.group(2)) if m.group(2) else None,
                      "group_override": int(m.group(3)) if m.group(3) else None})
    # number the takes per code: explicit _vN first (if free), the rest get the next free number
    vids = []
    by_code = {}
    for v in found:
        by_code.setdefault(v["code"], []).append(v)
    for code, vs in by_code.items():
        taken = set()
        rest = []
        for v in vs:
            if v["asked"] and v["asked"] not in taken:
                v["version"] = v["asked"]
                taken.add(v["asked"])
            else:
                rest.append(v)
        n = 1
        for v in rest:
            while n in taken:
                n += 1
            v["version"] = n
            taken.add(n)
        vids += vs
    vids.sort(key=lambda v: (v["code"], v["version"]))
    return vids, bad, copies


def save_log(log):
    """Write the posting log safely: a full disk or a crash can never leave half a file behind."""
    tmp = LOG_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=1, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, LOG_FILE)


def _repair_log(text):
    """Read every complete entry from a log that was cut off halfway."""
    dec, out, i = json.JSONDecoder(), [], text.find("[") + 1
    while True:
        while i < len(text) and text[i] in " \t\r\n,":
            i += 1
        if i >= len(text) or text[i] == "]":
            break
        try:
            obj, i = dec.raw_decode(text, i)
        except ValueError:
            break
        if isinstance(obj, dict):
            out.append(obj)
    return out


def load_log():
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
        text = f.read()
    try:
        return json.loads(text)
    except ValueError:
        log = _repair_log(text)
        try:      # keep the broken file next to it, then save the repaired list
            shutil.copyfile(LOG_FILE, LOG_FILE + ".broken-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
            save_log(log)
            print(f"posting log was cut off: repaired, kept {len(log)} entries", flush=True)
        except OSError:
            pass
        return log


# ---------------------------------------------------------------- planning

LEAD_MINUTES = 10   # a post is never scheduled sooner than this from now


def earliest_start(tz):
    """The first time that can still be used today: now + a few minutes, rounded up to the next 5 minutes."""
    t = dt.datetime.now(tz) + dt.timedelta(minutes=LEAD_MINUTES)
    t = t.replace(second=0, microsecond=0)
    return t + dt.timedelta(minutes=(-t.minute) % 5)


GDOC_CACHE = os.path.join(ROOT, "app", "cache", "scripts-google-doc.docx")
GDOC_MAX_AGE = 180     # seconds: the doc is downloaded again at most every 3 minutes (or right away with Refresh)


def gdoc_export_url(link):
    m = re.search(r"/document/d/([A-Za-z0-9_-]{20,})", link or "")
    return f"https://docs.google.com/document/d/{m.group(1)}/export?format=docx" if m else None


def fetch_gdoc(link, force=False):
    """Downloads the scripts Google Doc (needs 'anyone with the link can view'). Returns (path or None, problem)."""
    url = gdoc_export_url(link)
    if not url:
        return None, "The Google Doc link in Settings doesn't look like a Google Docs link."
    fresh = os.path.exists(GDOC_CACHE) and dt.datetime.now().timestamp() - os.path.getmtime(GDOC_CACHE) < GDOC_MAX_AGE
    if fresh and not force:
        return GDOC_CACHE, None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Poster)"})
        with urllib.request.urlopen(req, timeout=40) as r:
            data = r.read()
        if not data.startswith(b"PK"):
            raise ValueError("Google sent a page instead of the document. Is the doc shared as 'Anyone with the link'?")
        os.makedirs(os.path.dirname(GDOC_CACHE), exist_ok=True)
        tmp = GDOC_CACHE + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, GDOC_CACHE)
        return GDOC_CACHE, None
    except Exception as e:  # noqa
        why = str(e.reason) if isinstance(e, urllib.error.URLError) else str(e)
        if os.path.exists(GDOC_CACHE):
            age = int((dt.datetime.now().timestamp() - os.path.getmtime(GDOC_CACHE)) / 60)
            return GDOC_CACHE, f"Couldn't update the Google Doc ({why}), so the copy from {age} minutes ago is used."
        return None, f"Couldn't download the Google Doc ({why})."


# ---------------------------------------------------------------- saved scripts
SCRIPT_ARCHIVE = os.path.join(ROOT, "app", "saved_scripts.json")
SAVED_SOURCE = "saved scripts"
ARCHIVE_DAYS = 60
_KEEP = ("header", "slot", "code", "language", "title", "caption", "day_label")


def _load_archive():
    try:
        with open(SCRIPT_ARCHIVE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def remember_scripts(scripts):
    """Keeps a copy of every script with a code, so it still works after it's deleted from the doc."""
    arc = _load_archive()
    now = dt.datetime.now()
    changed = False
    for s in scripts:
        if not s.get("code") or s.get("source") == SAVED_SOURCE:
            continue
        rec = {k: s.get(k) for k in _KEEP}
        old = arc.get(s["code"])
        if not old or any(old.get(k) != rec[k] for k in _KEEP):
            rec["saved"] = now.isoformat(timespec="seconds")
            arc[s["code"]] = rec
            changed = True
    cutoff = (now - dt.timedelta(days=ARCHIVE_DAYS)).isoformat()
    for code in [c for c, r in arc.items() if r.get("saved", "") < cutoff]:
        del arc[code]
        changed = True
    if changed:
        tmp = SCRIPT_ARCHIVE + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(arc, f, ensure_ascii=False)
        os.replace(tmp, SCRIPT_ARCHIVE)


def saved_scripts_missing_from(scripts):
    have = {s.get("code") for s in scripts}
    out = []
    for code, r in _load_archive().items():
        if code in have:
            continue
        s = {k: r.get(k) for k in _KEEP}
        s.update(source=SAVED_SOURCE, day="saved:" + (r.get("day_label") or r.get("saved", "")[:10]))
        out.append(s)
    return out


FULL_ARCHIVE = os.path.join(ROOT, "app", "saved_scripts_full.json")


def remember_full(path):
    """Keeps the whole text of every script (who says what), for the Auto edit page of the Edit board.
    A script stays available for a while after it's deleted from the doc."""
    try:
        with open(FULL_ARCHIVE, encoding="utf-8") as f:
            arc = json.load(f)
    except (OSError, ValueError):
        arc = {}
    now, blocks, cur = dt.datetime.now().isoformat(timespec="seconds"), {}, None
    for ln in read_lines(path):
        m = re.fullmatch(r"\s*#air\s*(\d{3,8})\s*", ln, re.I)
        if m:
            cur = blocks.setdefault("air" + m.group(1), ["#air" + m.group(1)])
        elif cur is not None and len(cur) < 300:
            cur.append(ln)
    cutoff = (dt.datetime.now() - dt.timedelta(days=30)).isoformat()
    new = {c: r for c, r in arc.items() if r.get("seen", "") >= cutoff and c not in blocks}
    new.update({c: {"seen": now, "text": "\n".join(b)} for c, b in blocks.items()})
    tmp = FULL_ARCHIVE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(new, f, ensure_ascii=False)
    os.replace(tmp, FULL_ARCHIVE)
    return new


def full_scripts(settings):
    """{air code: whole script text}, freshly read from the Google Doc when that works."""
    path, _ = fetch_gdoc((settings.get("scripts_url") or "").strip())
    if path:
        return {c: r["text"] for c, r in remember_full(path).items()}
    try:
        with open(FULL_ARCHIVE, encoding="utf-8") as f:
            return {c: r["text"] for c, r in json.load(f).items()}
    except (OSError, ValueError):
        return {}


def background_doc_check(settings):
    """Reads the Google Doc and saves its scripts (used every 15 minutes while the app runs)."""
    link = (settings.get("scripts_url") or "").strip()
    if not link:
        return
    path, _ = fetch_gdoc(link, force=True)
    if path:
        got = parse_scripts(path, [g["header"] for g in settings["groups"]])
        for s in got:
            s["source"] = "Google Doc"
        remember_scripts(got)
        remember_full(path)


def default_date(settings):
    """Today. If the first post time already passed, posting simply starts from now on."""
    return dt.datetime.now(ZoneInfo(settings["timezone"])).date().isoformat()


EXISTING = ("existing", None)    # a slot already used by a post scheduled earlier


NIGHT_END = 6   # posts between midnight and 06:00 belong to the evening before (a batch running past midnight)


def posting_day(w):
    """The day a post counts for: 00:35 on Friday is still Thursday's batch."""
    return (w - dt.timedelta(hours=NIGHT_END)).date().isoformat()


def existing_times(campaign, tz):
    """{(group, 'YYYY-MM-DD'): [datetime, ...]} of posts already scheduled (posting log)."""
    out = {}
    for e in load_log():
        cid = e.get("campaign") or ("airlearn" if str(e.get("key", "")).startswith("air") else "")
        if cid != campaign:
            continue
        try:
            w = dt.datetime.fromisoformat(e["when"]).astimezone(tz)
        except (KeyError, ValueError):
            continue
        out.setdefault((e.get("group", ""), posting_day(w)), []).append(w)
    return out


def plan_will_exist(taken):
    return any(x is not EXISTING for g in taken for x in taken[g].values())


def _old_plan_will_exist(taken):
    return any(taken[g] for g in taken)


def fmt_day(iso):
    d = dt.date.fromisoformat(iso)
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def posts_per_day(campaign, tz):
    """{(group, 'YYYY-MM-DD'): number of posts already scheduled} for one campaign, from the posting log."""
    out = {}
    for e in load_log():
        cid = e.get("campaign") or ("airlearn" if str(e.get("key", "")).startswith("air") else "")
        if cid != campaign:
            continue
        try:
            d = posting_day(dt.datetime.fromisoformat(e["when"]).astimezone(tz))
        except (KeyError, ValueError):
            continue
        k = (e.get("group", ""), d)
        out[k] = out.get(k, 0) + 1
    return out


def build_plan(settings, date_str=None, time_str=None, skipped=(), refresh_doc=False):
    """Works out what gets posted when.

    Returns plan (posts), held (videos that will NOT be posted, with the reason),
    missing (scripts without a video) and issues (general notes: level error / warn / info).
    """
    os.makedirs(INBOX, exist_ok=True)
    os.makedirs(POSTED, exist_ok=True)
    issues, plan, held, missing = [], [], [], []
    groups = settings["groups"]
    headers = [g["header"] for g in groups]
    date_str = date_str or default_date(settings)
    time_str = time_str or settings["first_post_time"]
    skipped = set(skipped)

    def issue(level, text):
        issues.append({"level": level, "text": text})

    # scripts (files older than a few days are moved out of the way automatically)
    for f in os.listdir(INBOX):
        p = os.path.join(INBOX, f)
        if os.path.splitext(f)[1].lower() in SCRIPT_EXT and \
                dt.datetime.now().timestamp() - os.path.getmtime(p) > OLD_SCRIPT_DAYS * 86400:
            old = os.path.join(POSTED, "old scripts")
            os.makedirs(old, exist_ok=True)
            shutil.move(p, os.path.join(old, f))
    script_files = [f for f in sorted(os.listdir(INBOX))
                    if os.path.splitext(f)[1].lower() in SCRIPT_EXT and not f.startswith(("~", "."))]
    scripts = []
    gdoc_link = (settings.get("scripts_url") or "").strip()
    sources = [(sf, os.path.join(INBOX, sf)) for sf in sorted(script_files, key=lambda f: (f.lower().endswith(".pdf"), f.lower()))]
    if gdoc_link:
        gpath, problem = fetch_gdoc(gdoc_link, refresh_doc)
        if problem:
            issue("warn" if gpath else "error", problem)
        if gpath:   # local Word/text files first, then the Google Doc, then PDFs
            local = [x for x in sources if not x[0].lower().endswith(".pdf")]
            pdfs = [x for x in sources if x[0].lower().endswith(".pdf")]
            sources = local + [("Google Doc", gpath)] + pdfs
    if not sources:
        issue("error", "No scripts file yet. Drop the scripts here (Word .docx from Google Docs works best).")
    # Word and text files first: when the same script is in a .docx and a .pdf, the .docx version wins
    for sf, spath in sources:
        try:
            got = parse_scripts(spath, headers)
        except Exception as e:  # noqa
            issue("error", f"Couldn't read {sf}: {e}")
            continue
        if not got:
            issue("error", f"No scripts found inside {sf}. Is it Airlearn's scripts doc?")
        elif sf == "Google Doc":
            days = sorted({(s["day"], s["day_label"]) for s in got})
            labels = [l for _, l in days if l]
            issue("info", f"Scripts come from the Google Doc: {len(got)} scripts over {len(days)} "
                          f"day{'s' if len(days) != 1 else ''}" + (f" ({labels[-1]} to {labels[0]})" if len(labels) > 1 else "") + ".")
        for s in got:
            s["source"] = sf
        scripts += got
    # scripts Airlearn deleted from the doc after filming: use the copy saved the last time the app saw them
    scripts += saved_scripts_missing_from(scripts)
    remember_scripts(scripts)
    by_code, notes_for = {}, {}
    pool_headers = set()
    no_code = []
    for s in scripts:
        if not s["code"]:
            no_code.append(s["title"][:50])
            continue
        if s["header"] not in headers:
            # an account that isn't linked to a Zernio group (e.g. a new "Acct 4"): its videos fill the others
            s["pool"] = True
            pool_headers.add(s["header"] or "an unnamed account")
        if s["code"] in by_code:
            first = by_code[s["code"]]
            if first["source"] == s["source"] and first.get("day", 0) == s.get("day", 0):   # same day: really a mistake
                issue("warn", f"air{s['code']} appears twice in {s['source']}. The first one is used.")
            continue          # same script in another file (e.g. the .docx and the .pdf): keep the first
        if not s["caption"]:
            s["blocked"] = "The script has no caption."
        elif s["source"].lower().endswith(".pdf") and RISKY_PDF.search(s["caption"]):
            # PDFs scramble Arabic, Hindi, Malayalam... : post with only the hashtags instead
            tags = re.findall(r"#[A-Za-z0-9_]+", s["caption"])
            if tags:
                s["caption"] = " ".join(dict.fromkeys(tags))
                notes_for.setdefault(s["code"], []).append("Hashtags only: the non-Latin text came out scrambled")
            else:
                s["blocked"] = ("Caption is scrambled in the PDF and has no hashtags to fall back on. "
                                "Download the scripts as Word (.docx) instead.")
        caption_codes = set(CODE_RE.findall(s["caption"]))
        if caption_codes - {s["code"]} and not s.get("blocked"):
            s["blocked"] = (f"The caption also holds other videos' codes (#air{', #air'.join(sorted(caption_codes - {s['code']}))}). "
                            "Check this script in the Google Doc.")
        by_code[s["code"]] = s

    if no_code:
        issue("info", f"{len(no_code)} script{'s have' if len(no_code) > 1 else ' has'} no #air code and can't be matched: "
                      + ", ".join(no_code[:3]) + (" …" if len(no_code) > 3 else "") + ".")
    for ph in sorted(pool_headers):
        issue("info", f"\"{ph}\" has no account of its own, so its videos are used to fill the test accounts "
                      "(and the language accounts if they're short).")
    pdf_used = sorted({s["source"] for s in by_code.values() if s["source"].lower().endswith(".pdf")})
    if pdf_used:
        issue("info", f"Some scripts come from {', '.join(pdf_used)}. Word (.docx) keeps Arabic, Hindi and similar "
                      "text intact; from a PDF those captions are posted with hashtags only.")

    # videos
    vids, bad, copies = scan_videos(INBOX)
    for name, original in copies:
        held.append({"file": name, "code": None, "key": None,
                     "reason": f"Exact copy of {original}, so it would be the same video twice. Remove it."})
    for b in bad:
        held.append({"file": b, "code": None, "key": None,
                     "reason": "No air code in the file name. Rename it like air47621.mp4."})
    done = {e["key"]: e for e in load_log()}
    posted_fps = posted_fingerprints()
    seen, usable = {}, []
    for v in vids:
        key = f"air{v['code']}_v{v['version']}"
        v["key"] = key
        h = {"file": v["file"], "code": v["code"], "key": key}
        if key in seen:
            held.append({**h, "reason": f"Same code and take as {seen[key]}. Only one file per take."})
            continue
        seen[key] = v["file"]
        if v["fp"] in posted_fps:
            held.append({**h, "reason": "This exact video was already posted before, so it won't be posted again."})
            continue
        if v["code"] not in by_code:
            held.append({**h, "reason": f"air{v['code']} isn't in the scripts. Typo in the name?"})
            continue
        if by_code[v["code"]].get("blocked"):
            held.append({**h, "reason": by_code[v["code"]]["blocked"]})
            continue
        if key in skipped:
            held.append({**h, "reason": "Skipped by you.", "skipped": True})
            continue
        usable.append(v)

    # slots per group
    n_groups = len(groups)
    P = n_groups                                   # index used for the test pool (no Zernio group of its own)
    taken = {gi: {} for gi in range(n_groups)}   # gi -> {slot: (script, video)}
    per = settings["slots_per_account"]
    tz = ZoneInfo(settings["timezone"])
    # max `per` posts per account per day. Posts scheduled earlier that day keep their slots, so a
    # second batch only fills the accounts that still have room. Only when every account is full,
    # the batch goes to the next day.
    existing = existing_times("airlearn", tz)
    asked = date_str

    def day_full(d):
        return all(len(existing.get((g["zernio_group"], d), [])) >= per for g in groups)

    while day_full(date_str):
        date_str = (dt.date.fromisoformat(date_str) + dt.timedelta(days=1)).isoformat()
    if date_str != asked:
        time_str = settings["first_post_time"]       # a later day starts at the normal first post time
    h, m = map(int, time_str.split(":"))
    start = dt.datetime.combine(dt.date.fromisoformat(date_str), dt.time(h, m), tzinfo=tz)
    step = dt.timedelta(minutes=settings["minutes_between_posts"])
    shifted = None
    early = earliest_start(tz)
    if start < early and start.date() == early.date():   # today, but the first time already passed: from now on
        shifted = start.strftime("%H:%M")
        start = early
    # posts already on this day: line the new ones up with them, so they're always a full step apart
    same_day = sorted(w for gg in groups for w in existing.get((gg["zernio_group"], date_str), []))
    if same_day:
        off = (same_day[0] - start) % step
        if off:
            start += off
    n_existing = {}
    for gi, g in enumerate(groups):
        times = sorted(existing.get((g["zernio_group"], date_str), []))
        n_existing[gi] = len(times)
        for w in times:
            slot = round((w - start) / step) + 1
            if slot < 1 or slot in taken[gi]:
                slot = 1
                while slot in taken[gi]:
                    slot += 1
            taken[gi][slot] = EXISTING

    def room(g):    # how many more posts this account can get that day
        return per - n_existing[g] - sum(1 for x in taken[g].values() if x is not EXISTING)
    extras = []
    by_code_vids = {}
    for v in usable:
        by_code_vids.setdefault(v["code"], []).append(v)
    for code, vs in by_code_vids.items():
        vs.sort(key=lambda x: x["version"])
        s = by_code[code]
        gi = P if s.get("pool") else headers.index(s["header"])
        for idx, v in enumerate(vs):
            if gi == P and not v["group_override"]:
                extras.append((P, s, v, 0))
                continue
            if v["group_override"]:
                go = v["group_override"] - 1
                if 0 <= go < n_groups:
                    extras.append((go, s, v, 1))
                    continue
                issue("warn", f"{v['file']}: there is no group {v['group_override']}, so it goes to its normal account.")
            if idx == 0 and s["slot"] not in taken[gi] and room(gi) > 0:
                taken[gi][s["slot"]] = (s, v)
            else:
                extras.append((gi, s, v, 0))
    extras.sort(key=lambda e: (e[0], e[3], e[1]["slot"], e[2]["version"]))
    extra_slot, moved = set(), {}

    def free_slot(g):
        n = 1
        while n in taken[g]:
            n += 1
        return n

    # pass 1: extra takes fill free slots on their own account
    overflow = []
    for gi, s, v, forced in extras:
        if gi == P:
            overflow.append((gi, s, v, forced))
            continue
        slot = free_slot(gi)
        if room(gi) > 0 or forced:
            if room(gi) <= 0:
                extra_slot.add(v["key"])
            taken[gi][slot] = (s, v)
        else:
            overflow.append((gi, s, v, forced))
    # pass 2: balance so every account gets `per` posts.
    #  - language accounts (no "takes_extra") are topped up with test-language videos only
    #  - test accounts ("takes_extra") are topped up with whatever is left
    #  - anything still left becomes an extra post on its own account
    is_test = [bool(groups[g].get("takes_extra")) for g in range(n_groups)] + [True]   # last one: the pool
    pool = [(gi, s, v) for gi, s, v, forced in overflow]
    for gi, s, v, forced in [o for o in overflow if o[3]]:   # explicit _g overrides stay where asked
        pool.remove((gi, s, v))
        if room(gi) <= 0:
            extra_slot.add(v["key"])
        taken[gi][free_slot(gi)] = (s, v)

    def need(g):
        return room(g)

    def src_name(src, s):
        return groups[src]["zernio_group"] if src < n_groups else (s["header"] or "the test pool")

    def place(g, src, s, v):
        moved[v["key"]] = (src_name(src, s), s["language"])
        taken[g][free_slot(g)] = (s, v)

    for g in [g for g in range(n_groups) if not is_test[g]]:
        while need(g) > 0:
            cand = [x for x in pool if is_test[x[0]]]
            if cand:
                src, s, v = cand[0]
                pool.remove(cand[0])
                place(g, src, s, v)
                continue
            # borrow from the test account with the most posts (its last slot); it gets refilled below
            def real(d):
                return [k for k, x in taken[d].items() if x is not EXISTING]
            donors = [d for d in range(n_groups) if is_test[d] and real(d)]
            if not donors:
                break
            d = max(donors, key=lambda d: (len(taken[d]), -d))
            last = max(real(d))
            s, v = taken[d].pop(last)
            if v["key"] in moved:      # was already a filler: keep its original source
                name, _ = moved.pop(v["key"])
                src = next((i for i in range(n_groups) if groups[i]["zernio_group"] == name), P)
            else:
                src = d
            place(g, src, s, v)
    tests = [g for g in range(n_groups) if is_test[g]]
    while pool and tests and max(need(g) for g in tests) > 0:
        g = max(tests, key=lambda t: (need(t), -t))     # neediest test account first, so gaps are shared
        pool.sort(key=lambda x: not is_test[x[0]])      # test-language videos first
        src, s, v = pool.pop(0)
        if src == g:
            taken[g][free_slot(g)] = (s, v)
        else:
            place(g, src, s, v)
    for src, s, v in pool:
        extra_slot.add(v["key"])
        if src == P:              # pool video with no room anywhere: extra post on the emptiest test account
            g = min(tests or range(n_groups), key=lambda t: (len(taken[t]), t))
            place(g, src, s, v)
        else:
            taken[src][free_slot(src)] = (s, v)

    # language accounts first: Air1 (Vietnamese) gets as many Vietnamese videos as there are, wherever
    # Airlearn put the script in the doc. Done by swapping, so every account keeps the same number of posts.
    def speaks(g, sc):
        label = (groups[g].get("label") or "").strip().lower()
        lang = (sc.get("language") or "").strip().lower()
        return bool(label) and "test" not in label and (lang == label or lang.startswith(label + " to"))

    lang_groups = [g for g in range(n_groups) if speaks(g, {"language": groups[g].get("label", "")})]
    for g in lang_groups:
        def reals(x):
            return [(k, t) for k, t in sorted(taken[x].items()) if t is not EXISTING]
        mine_wrong = [k for k, (sc, v) in reals(g) if not speaks(g, sc)]
        for o in range(n_groups):
            if o == g:
                continue
            for k_o, (sc_o, v_o) in reals(o):
                if not mine_wrong:
                    break
                if not speaks(g, sc_o) or (o in lang_groups and speaks(o, sc_o)):
                    continue
                # give the other account one of ours, preferably in its own language
                pick = next((k for k in mine_wrong if o in lang_groups and speaks(o, taken[g][k][0])), mine_wrong[0])
                mine_wrong.remove(pick)
                sc_g, v_g = taken[g][pick]
                taken[g][pick], taken[o][k_o] = (sc_o, v_o), (sc_g, v_g)
                for vv, frm in ((v_o, o), (v_g, g)):
                    moved.pop(vv["key"], None)
                    home = P if by_code[vv["code"]].get("pool") else headers.index(by_code[vv["code"]]["header"])
                    if home != (g if vv is v_o else o):
                        moved[vv["key"]] = (src_name(home, by_code[vv["code"]]), by_code[vv["code"]]["language"])
                extra_slot.discard(v_o["key"])

    # scripts without video
    have_codes = {v["code"] for v in vids}
    # only the day(s) the dropped videos come from (a doc with a whole week would otherwise list every script)
    active_days = {(by_code[c]["source"], by_code[c].get("day", 0)) for c in have_codes if c in by_code}
    for c, s in by_code.items():
        multi_day = s["source"] in ("Google Doc", SAVED_SOURCE) or s.get("day", 0) != 0
        if multi_day and (s["source"], s.get("day", 0)) not in active_days:
            continue
        if c not in have_codes and f"air{c}_v1" not in done:
            name = "Test pool" if s.get("pool") else groups[headers.index(s["header"])]["zernio_group"]
            missing.append({"code": c, "group": name, "slot": s["slot"]})

    # never more than `per` posts on one account on one day: what doesn't fit waits for another day
    for gi in range(n_groups):
        allowed = per - n_existing[gi]
        order = sorted((k for k, x in taken[gi].items() if x is not EXISTING),
                       key=lambda k: (gi in lang_groups and not speaks(gi, taken[gi][k][0]), k))
        keep = set(order[:max(allowed, 0)])
        for slot in order:
            if slot in keep:
                continue
            if True:
                sc, v = taken[gi].pop(slot)
                moved.pop(v["key"], None)
                held.append({**v, "reason": f"No room: every account is full ({per} posts) on "
                                            f"{fmt_day(date_str)}. It stays here, so schedule it on another day."})
        # close the gaps, so the posts stay one after another
        real = sorted(k for k, x in taken[gi].items() if x is not EXISTING)
        items = [taken[gi].pop(k) for k in real]
        n = 1
        for it in items:
            while n in taken[gi]:
                n += 1
            taken[gi][n] = it
            n += 1
    if date_str != asked and plan_will_exist(taken):
        issue("info", f"{fmt_day(asked)} is full (every account has {per} Airlearn posts), "
                      f"so this batch goes on {fmt_day(date_str)}.")
    elif any(n_existing.values()) and plan_will_exist(taken):
        full = [groups[g]["zernio_group"] for g in range(n_groups) if n_existing[g] >= per]
        if full:
            issue("info", f"{', '.join(full)} already {'has' if len(full) == 1 else 'have'} {per} posts on "
                          f"{fmt_day(date_str)}, so this batch only fills the accounts that still have room.")
    # videos you dragged to another account or time: {video key: {"group": name, "slot": n}}
    placed = set()
    gnames = [g["zernio_group"] for g in groups]
    for key, pin in (settings.get("pins") or {}).items():
        src = next(((gi, k) for gi in range(n_groups) for k, x in taken[gi].items()
                    if x is not EXISTING and x[1]["key"] == key), None)
        if not src or pin.get("group") not in gnames:
            continue
        tg, ts = gnames.index(pin["group"]), int(pin.get("slot") or 0)
        if ts < 1 or taken[tg].get(ts) is EXISTING or (tg, ts) == src:
            continue
        here = taken[src[0]].pop(src[1])
        other = taken[tg].pop(ts, None)
        taken[tg][ts] = here
        if other:
            taken[src[0]][src[1]] = other
        moved.pop(here[1]["key"], None)
        placed.add(here[1]["key"])
    for gi in range(n_groups):
        for slot, x in sorted(taken[gi].items()):
            if x is EXISTING:
                continue
            s, v = x
            when = start + step * (slot - 1)
            notes = []
            if v["key"] in moved:
                src_name, lang = moved[v["key"]]
                notes.append(f"Filler from {src_name}" + (f" ({lang})" if lang else ""))
            if v["key"] in placed:
                notes.append("Placed here by you")
            notes += notes_for.get(s["code"], [])
            plan.append({
                "key": v["key"], "file": v["file"], "code": s["code"], "version": v["version"], "fp": v["fp"],
                "group": groups[gi]["zernio_group"], "group_index": gi, "header": s["header"],
                "slot": slot, "language": s["language"], "caption": s["caption"], "notes": notes,
                "when": when.isoformat(), "when_label": when.strftime("%H:%M"),
            })
    if plan and shifted:
        issue("info", f"{shifted} has already passed today, so posting starts at {start.strftime('%H:%M')} "
                      f"({tz.key.split('/')[-1].replace('_', ' ')} time) and continues every "
                      f"{settings['minutes_between_posts']} minutes.")
    if plan and start < dt.datetime.now(tz):
        issue("error", "That date is in the past. Pick today or a later day.")
    empty = [{"group": groups[g]["zernio_group"], "slot": n}
             for g in range(n_groups) for n in range(1, max(room(g), 0) + 1)]
    busy = [{"group": groups[g]["zernio_group"], "slot": n}
            for g in range(n_groups) for n, x in taken[g].items() if x is EXISTING]
    return {"plan": plan, "held": held, "missing": missing, "issues": issues, "busy": busy,
            "target": sum(max(per - n_existing[g], 0) for g in range(n_groups)), "empty": empty, "slots_per_account": per,
            "date": date_str, "asked_date": asked, "time": time_str, "timezone": settings["timezone"],
            "groups": [g["zernio_group"] for g in groups],
            "group_info": [{"name": g["zernio_group"], "label": g.get("label", ""), "header": g["header"],
                            "takes_extra": g.get("takes_extra", False)}
                           for g in groups],
            "scripts": script_files}


def video_path(name, inbox=None):
    """Safe path to a file in the drop folder (or None)."""
    p = os.path.join(inbox or INBOX, os.path.basename(name))
    return p if os.path.isfile(p) else None


THUMBS = os.path.join(ROOT, "app", "thumbs")


def thumbnail(name, inbox=None):
    """Makes (and caches) a still image of a video with macOS Quick Look. Returns a path or None."""
    src = video_path(name, inbox)
    if not src:
        return None
    os.makedirs(THUMBS, exist_ok=True)
    import hashlib
    tag = hashlib.md5(src.encode()).hexdigest()[:8]
    stamp = f"{tag}.{int(os.path.getmtime(src))}.{os.path.getsize(src)}.png"
    out = os.path.join(THUMBS, stamp)
    if os.path.exists(out):
        return out
    import subprocess
    import tempfile
    tmp = tempfile.mkdtemp()
    try:
        if shutil.which("qlmanage"):            # Mac: Quick Look
            subprocess.run(["qlmanage", "-t", "-s", "540", "-o", tmp, src],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            made = os.path.join(tmp, os.path.basename(src) + ".png")
        else:                                    # online: ffmpeg grabs a frame
            made = os.path.join(tmp, "frame.png")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", "0.5", "-i", src, "-frames:v", "1",
                            "-vf", "scale=540:-2", made], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if os.path.exists(made):
            shutil.move(made, out)
            return out
    except Exception:  # noqa  (no thumbnail tool, or it failed)
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return None


SOURCES_FILE = os.path.join(ROOT, "app", "upload_sources.json")


def _sources():
    try:
        with open(SOURCES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def remember_source(inbox, name, source):
    """Which dropped folder a file came from (shown in the calendar)."""
    src = _sources()
    k = os.path.join(inbox, name)
    if source:
        src[k] = source
    else:
        src.pop(k, None)
    with open(SOURCES_FILE, "w", encoding="utf-8") as f:
        json.dump(src, f, indent=1, ensure_ascii=False)


def take_source(inbox, name):
    src = _sources()
    v = src.pop(os.path.join(inbox, name), None)
    if v is not None:
        with open(SOURCES_FILE, "w", encoding="utf-8") as f:
            json.dump(src, f, indent=1, ensure_ascii=False)
    return v


def save_upload(name, stream, length, inbox=None, source=None):
    """Saves a file dragged onto the page into the drop folder."""
    INBOX_ = inbox or INBOX
    name = os.path.basename(name).strip()
    ext = os.path.splitext(name)[1].lower()
    if ext not in VIDEO_EXT | SCRIPT_EXT:
        raise ValueError(f"{name}: only videos (.mp4, .mov) and scripts (.docx, .pdf, .txt) can be added.")
    os.makedirs(INBOX_, exist_ok=True)
    dest = os.path.join(INBOX_, name)
    if os.path.exists(dest) and ext in VIDEO_EXT:
        if os.path.getsize(dest) == length:          # the same file again: keep the one that's there
            stream.read(length)
            if source:
                remember_source(INBOX_, name, source)
            return name
        stem, n = os.path.splitext(name)[0], 2       # same name, different video (e.g. another take): keep both
        while os.path.exists(os.path.join(INBOX_, f"{stem} {n}{ext}")):
            n += 1
        name = f"{stem} {n}{ext}"
        dest = os.path.join(INBOX_, name)
    tmp = dest + ".part"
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
    os.replace(tmp, dest)
    if ext in VIDEO_EXT:
        remember_source(INBOX_, name, source)
    return name


def save_settings(new):
    s = load_settings()
    if isinstance(new.get("stories_campaigns"), list):   # campaigns you post stories for (Calendar shows only these)
        s["stories_campaigns"] = [str(x)[:40] for x in new["stories_campaigns"]][:30]
    if "pin_comment" in new:                    # comment the Poster adds and pins under every TikTok post
        s["pin_comment"] = str(new.get("pin_comment") or "").strip()[:500]
    if "views_goal" in new:
        s["views_goal"] = max(0, int(new.get("views_goal") or 0))
    if isinstance(new.get("links"), dict):      # quick links per campaign on the Home page
        s["links"] = {str(k)[:40]: [{"label": str(l.get("label", ""))[:60] or "Link", "url": str(l.get("url", ""))[:500]}
                                    for l in v if isinstance(l, dict) and str(l.get("url", "")).startswith("https://")][:20]
                      for k, v in new["links"].items() if isinstance(v, list)}
    if isinstance(new.get("pins"), dict):      # videos you dragged to another account / time
        s["pins"] = {str(k)[:300]: {"group": str(v.get("group", ""))[:80], "slot": int(v.get("slot") or 0)}
                     for k, v in list(new["pins"].items())[-200:] if isinstance(v, dict)}
    if "scripts_url" in new:
        s["scripts_url"] = (new.get("scripts_url") or "").strip()
    for k in ("first_post_time", "timezone", "minutes_between_posts"):
        if k in new and new[k] not in (None, ""):
            s[k] = new[k]
    if "minutes_between_posts" in new:
        s["minutes_between_posts"] = max(1, int(new["minutes_between_posts"]))
    if isinstance(new.get("groups"), list) and new["groups"]:
        s["groups"] = [{"header": g.get("header", "").strip(), "zernio_group": g.get("zernio_group", "").strip(),
                        "label": g.get("label", "").strip(), "takes_extra": bool(g.get("takes_extra"))}
                       for g in new["groups"] if g.get("header")]
    ZoneInfo(s["timezone"])  # raises if the time zone name is wrong
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)
    key = (new.get("zernio_key") or "").strip()
    if key:
        with open(KEY_FILE, "w", encoding="utf-8") as f:
            f.write(key + "\n")
    return s


# ---------------------------------------------------------------- Zernio

class ZernioError(Exception):
    pass


def _call(method, path, key, body=None, headers=None, tries=4):
    """Zernio request. Busy / rate limited / connection hiccup: waits and tries again (posts are
    sent with an Idempotency-Key, so a retry never makes a double post)."""
    for attempt in range(tries):
        try:
            return _call_once(method, path, key, body, headers)
        except ZernioError as e:
            code = getattr(e, "code", None)
            if attempt == tries - 1 or not (code is None or code == 429 or code >= 500):
                raise
            time.sleep(getattr(e, "retry_after", None) or (5, 15, 30)[min(attempt, 2)])


def _call_once(method, path, key, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="replace")[:400]
        err = ZernioError(f"Zernio said {e.code}: {msg}")
        err.code = e.code
        try:
            err.retry_after = min(int(e.headers.get("Retry-After") or 0), 120) or None
        except ValueError:
            err.retry_after = None
        raise err
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise ZernioError(f"No connection to Zernio ({getattr(e, 'reason', e)}). Check your internet.")


def get_group_targets(key, group_names):
    """{group name: [{'platform':..., 'accountId':...}, ...]}"""
    groups = _call("GET", "/account-groups", key).get("groups", [])
    accs = _call("GET", "/accounts", key)
    accs = accs.get("accounts", accs.get("data", [])) if isinstance(accs, dict) else accs
    platform_of = {}
    for a in accs:
        aid = a.get("_id") or a.get("id")
        platform_of[aid] = a.get("platform")
    out, missing = {}, []
    lookup = {g.get("name", "").strip().lower(): g for g in groups}
    for name in group_names:
        g = lookup.get(name.strip().lower())
        if not g:
            missing.append(name)
            continue
        out[name] = [{"platform": platform_of.get(a), "accountId": a}
                     for a in g.get("accountIds", []) if platform_of.get(a)]
    if missing:
        have = ", ".join(g.get("name", "?") for g in groups) or "none"
        raise ZernioError(f"Group(s) not found in Zernio: {', '.join(missing)}. Groups I see: {have}. "
                          "Fix the group names in Settings (gear icon).")
    return out


def accounts_in_groups(key, group_names):
    """Accounts in the given Zernio groups: [{id, platform, name, groups: [...]}]."""
    groups = _call("GET", "/account-groups", key).get("groups", [])
    accs = _call("GET", "/accounts", key)
    accs = accs.get("accounts", accs.get("data", [])) if isinstance(accs, dict) else accs
    info = {}
    for a in accs:
        aid = a.get("_id") or a.get("id")
        info[aid] = {"id": aid, "platform": a.get("platform") or "",
                     "name": a.get("username") or a.get("displayName") or a.get("name") or aid}
    want = {n.strip().lower() for n in group_names}
    member_of = {}
    for g in groups:
        for aid in g.get("accountIds", []):
            member_of.setdefault(aid, []).append(g.get("name", ""))
    out = []
    for g in groups:
        if g.get("name", "").strip().lower() in want:
            for aid in g.get("accountIds", []):
                if aid in info and all(x["id"] != aid for x in out):
                    out.append({**info[aid], "groups": member_of.get(aid, [])})
    return out


def disconnect_account(key, account_id):
    try:
        _call_once("DELETE", "/accounts/" + urllib.parse.quote(account_id, safe=""), key)
    except ZernioError as e:
        if getattr(e, "code", None) != 404:      # 404: already disconnected
            raise


# ---------------------------------------------------------------- views (Zernio analytics)
VIEWS_CACHE = os.path.join(ROOT, "app", "views_cache.json")
VIEWS_MAX_AGE = 30 * 60


def _num(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _views_of(item):
    """Views of one analytics item: the post total, or the sum over its platforms (impressions as a fallback)."""
    a = item.get("analytics") or {}
    v = _num(a.get("views"))
    if v is None:
        per = [(_num((p.get("analytics") or {}).get("views")), p.get("platform")) for p in item.get("platformAnalytics") or []]
        if any(x for x, _ in per if x is not None):
            v = sum(x or 0 for x, _ in per)
    if v is None:
        v = _num(a.get("impressions"))
    return v


def load_views():
    try:
        with open(VIEWS_CACHE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"views": {}, "updated": None, "error": None}


_VIEWS_LOCK = threading.Lock()


def views_in_background(key, oldest_day=None, force=False):
    """Returns the cached views right away and, if they're old, refreshes them in the background,
    so the calendar never waits for Zernio. cache["loading"] is True while that runs."""
    cache = load_views()
    fresh = cache.get("updated") and \
        (dt.datetime.now() - dt.datetime.fromisoformat(cache["updated"])).total_seconds() < VIEWS_MAX_AGE
    if key and (force or not fresh or cache.get("error")) and not _VIEWS_LOCK.locked():
        def run():
            with _VIEWS_LOCK:
                try:
                    fetch_views(key, oldest_day, True)
                except Exception:  # noqa  (views are a nice-to-have)
                    pass
        threading.Thread(target=run, daemon=True).start()
        cache["loading"] = True
    elif _VIEWS_LOCK.locked():
        cache["loading"] = True
    if not key:
        cache["error"] = "Add your Zernio key to see views."
    return cache


def fetch_views(key, oldest_day=None, force=False):
    """Views per Zernio post id, cached for 30 minutes. Returns the cache dict."""
    cache = load_views()
    if not key:
        cache["error"] = "Add your Zernio key to see views."
        return cache
    fresh = cache.get("updated") and \
        (dt.datetime.now() - dt.datetime.fromisoformat(cache["updated"])).total_seconds() < VIEWS_MAX_AGE
    if fresh and not force and not cache.get("error"):
        return cache
    frm = oldest_day or (dt.date.today() - dt.timedelta(days=60)).isoformat()
    frm = max(frm, (dt.date.today() - dt.timedelta(days=365)).isoformat())
    views = dict(cache.get("views") or {})
    # Zernio lists one item per platform (Instagram, TikTok, YouTube…) with the same latePostId:
    # add them up, so a post's views are the total over all its platforms
    per_post, seen = {}, set()
    meta = dict(cache.get("meta") or {})   # post id -> {"thumb": cover picture, "url": link to the post, "plat": {platform: views}}
    try:
        page = 1
        while page <= 50:
            res = _call("GET", f"/analytics?source=late&limit=100&page={page}&fromDate={frm}", key, tries=2)
            items = res.get("posts") or res.get("data") or []
            for it in items:
                v = _views_of(it)
                if v is None:
                    continue
                own = str(it.get("_id") or it.get("id") or "")
                par = str(it.get("latePostId") or it.get("postId") or own)
                if par:
                    m = meta.setdefault(par, {})
                    th = it.get("thumbnailUrl") or ((it.get("mediaItems") or [{}])[0] or {}).get("thumbnailUrl") or ""
                    if th and not m.get("thumb"):
                        m["thumb"] = th
                    plat, u = it.get("platform") or "", it.get("platformPostUrl") or ""
                    if u and (plat == "tiktok" or not m.get("url")):
                        m["url"] = u
                    if plat:
                        m.setdefault("plat", {})[plat] = v
                if own:
                    views[own] = v
                parent = str(it.get("latePostId") or it.get("postId") or "")
                if parent and parent != own:
                    if (parent, own) not in seen:
                        seen.add((parent, own))
                        per_post[parent] = per_post.get(parent, 0) + v
                elif parent:
                    per_post[parent] = max(per_post.get(parent, 0), v)
            pg = res.get("pagination") or {}
            total_pages = _num(pg.get("totalPages") or pg.get("pages")) or 0
            if not items or (total_pages and page >= total_pages) or (not total_pages and len(items) < 100):
                break
            page += 1
        views.update(per_post)
        cache = {"views": views, "meta": meta, "updated": dt.datetime.now().isoformat(timespec="seconds"), "error": None}
    except ZernioError as e:
        msg = str(e)
        if "402" in msg or "analytics_addon" in msg:
            msg = "Your Zernio plan doesn't include analytics yet (Zernio calls it the Analytics add-on)."
        cache["error"] = msg
    tmp = VIEWS_CACHE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    os.replace(tmp, VIEWS_CACHE)
    return cache


def upload_video(key, path):
    name = os.path.basename(path)
    ctype = mimetypes.guess_type(name)[0] or "video/mp4"
    pre = _call("POST", "/media/presign", key,
                {"filename": name, "contentType": ctype, "size": os.path.getsize(path)})
    up = pre["uploadUrl"]
    if re.search(r"[\s\x00-\x1f]", up):          # make sure odd characters in the link are encoded
        up = urllib.parse.quote(up, safe=":/?&=%#+@,;~!$'()*[]")
    with open(path, "rb") as f:
        req = urllib.request.Request(up, data=f.read(), method="PUT")
    req.add_header("Content-Type", ctype)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=600):
                pass
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == 2:
                raise ZernioError(f"Upload of {name} failed: {e}")
            time.sleep(10)
    return pre["publicUrl"]


def youtube_title(caption, maxlen):
    first = re.split(r"\s#", caption)[0].strip() or caption
    return first if len(first) <= maxlen else first[: maxlen - 1].rstrip() + "…"


def schedule_item(key, item, targets, settings, date_str, inbox=None):
    url = upload_video(key, os.path.join(inbox or INBOX, item["file"]))
    platforms = []
    for t in targets:
        p = dict(t)
        if t["platform"] == "youtube":
            p["platformSpecificData"] = {"title": youtube_title(item["caption"], settings["youtube_title_max"])}
        elif t["platform"] == "instagram" and str(settings.get("pin_comment") or "").strip():
            # Instagram can't pin from outside the app: the comment goes out as the first comment instead
            p["platformSpecificData"] = {"firstComment": str(settings["pin_comment"]).strip()}
        platforms.append(p)
    body = {
        "content": item["caption"],
        "mediaItems": [{"type": "video", "url": url}],
        "platforms": platforms,
        "scheduledFor": item["when"],
        "timezone": settings["timezone"],
        "metadata": {"airCode": item["key"], "source": "airlearn-poster"},
    }
    idem = str(uuid.uuid5(uuid.NAMESPACE_URL, f"airlearn-poster/{item['key']}/{date_str}/{item.get('fp', '')}"))
    res = _call("POST", "/posts", key, body, {"Idempotency-Key": idem})
    post = res.get("post", res)
    return post.get("_id") or post.get("id") or "?"


def finish_item(item, post_id, date_str, inbox=None, posted=None, campaign="airlearn"):
    dest = os.path.join(posted or POSTED, date_str)
    os.makedirs(dest, exist_ok=True)
    target = os.path.join(dest, item["file"])
    n = 2
    while os.path.exists(target):                      # never overwrite an earlier file with the same name
        base, ext = os.path.splitext(item["file"])
        target = os.path.join(dest, f"{base} ({n}){ext}")
        n += 1
    shutil.move(os.path.join(inbox or INBOX, item["file"]), target)
    source = take_source(inbox or INBOX, item["file"])
    if item.get("file_clean"):
        source = take_source(inbox or INBOX, item["file_clean"]) or source
    log = load_log()
    entry = {"key": item["key"], "fp": item.get("fp"), "campaign": campaign, "group": item["group"], "when": item["when"],
             "post_id": post_id, "file": item["file"], "logged_at": dt.datetime.now().isoformat()}
    if source:
        entry["source"] = source
    log.append(entry)
    save_log(log)


def archive_scripts(script_files, date_str):
    dest = os.path.join(POSTED, date_str)
    os.makedirs(dest, exist_ok=True)
    for sf in script_files:
        src = os.path.join(INBOX, sf)
        if os.path.exists(src):
            shutil.move(src, os.path.join(dest, sf))
