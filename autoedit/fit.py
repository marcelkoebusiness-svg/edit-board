"""Decides by itself which script line is spoken where in a raw Airlearn clip.
Uses four things together: what was heard, who is on screen (Marcel's face or the phone), how long the line should take,
and whether it is a sound ("Errr", "HAHA") instead of words. Lines that were not said drop out, sounds that are not in
the script are left over, and those leftovers are cut when they are a false start, a failed take or a breath."""
import re, math
from rapidfuzz import fuzz

LAUGH, HUM, SCREAM = "laugh", "hum", "scream"
def sound(n):
    """what kind of sound a (normalised) text is, or None when it is words"""
    if not n: return None
    if re.fullmatch(r"(?:h+a+|a+h+|h+e+|h+i+)+h*a*", n) and n.count("h") >= 2 and len(n) >= 4: return LAUGH
    if re.fullmatch(r"e+r+m*|u+h*m*|h+m+|m{2,}|e+h+m*|e{2,}|o{2,}|n", n): return HUM
    if re.fullmatch(r"a{3,}h*g*h*|o{4,}h*", n): return SCREAM
    return None
AH = re.compile(r"(?:a+h*|u+h*|o+h*|e+h*|h+m+|m+|n+|ha+|e?r+m*|yeah|ya)+")
def like_sound(kind, h):
    """does what the speech model wrote down fit this kind of sound? It writes odd things for sounds."""
    if not h: return .55
    if kind == LAUGH: return .95 if h.count("ha") >= 2 or h.count("he") >= 3 else .55 if h in ("ha", "he", "yeah", "hey") else 0
    if AH.fullmatch(h): return .8
    return .35 if len(h) <= 4 else 0

def expected(n, kind):
    return 1.1 if kind else max(.28, .16 + len(n) / 15.5)

class Atom:
    __slots__ = ("b", "e", "w", "n", "ph", "on", "who")
    def __init__(s, b, e, w, n, ph, on, who): s.b, s.e, s.w, s.n, s.ph, s.on, s.who = b, e, w, n, ph, on, who
    @property
    def d(s): return s.e - s.b

def atoms(phrases, norm, who_at):
    """phrases: [(b, e, [[word, time]])] -> one atom per heard word, with its own piece of time"""
    out = []
    for k, (b, e, ws) in enumerate(phrases):
        ws = [[w, max(b, min(t, e - .04))] for w, t in ws] or [["", b]]
        ws[0][1] = b
        for i, (w, t) in enumerate(ws):
            t2 = ws[i + 1][1] if i + 1 < len(ws) else e
            if t2 - t < .02 and out and i and out[-1].ph == k: out[-1].w += " " + w; out[-1].n += norm(w); continue
            out.append(Atom(t, t2, w, norm(w), k, i == 0, who_at((t + min(t2, t + .6)) / 2)))
    return out

SKIP_LINE, SKIP_SEC = -.10, .55
def fit_lines(lines, A, single):
    """lines: [(who, normalised text)]; A: atoms. single = there is only one shot, so nothing is known about who speaks.
    -> ([(first atom, last atom + 1) or None per line], text score per line, total)"""
    n, m = len(lines), len(A); INF = -1e9
    pre = [0.0]
    for a in A: pre.append(pre[-1] - SKIP_SEC * a.d - .04)
    best = [[INF] * (m + 1) for _ in range(n + 1)]; back = [[None] * (m + 1) for _ in range(n + 1)]
    for j in range(m + 1): best[0][j] = pre[j]; back[0][j] = ("s", 0)
    memo = {}
    def value(i, a, b):
        who, L = lines[i]; kind = sound(L); X = expected(L, kind); seg = A[a:b]; h = "".join(x.n for x in seg); d = sum(x.d for x in seg)
        s = like_sound(kind, h) if kind else fuzz.ratio(L, h) / 100
        if not kind and sound(h) and s < .5: s = 0
        r = abs(math.log2(max(d, .05) / X)); durfit = max(0, 1 - max(0, r - (1.3 if kind else .7)) / 1.1)
        wrong = 0 if single else sum(x.d for x in seg if x.who and x.who != who) / max(d, .01)
        w = .6 + min(len(L), 90) * .06
        v = w * ((1.45 * s * s - .06) if s > .2 else 0) * (1 - .25 * wrong) + (.42 if s >= .4 or kind or len(h) < 3 else .2) * durfit * (1 - 1.6 * wrong) - .30 * max(0, r - 1.6) - .22 * wrong
        if not seg[0].on: v -= .28
        if b < m and not A[b].on and A[b].ph == seg[-1].ph: v -= .08
        gaps = [q.b - p.e for p, q in zip(seg, seg[1:])]                     # one line is one go: long silences or a flip inside it are unlikely
        v -= .45 * sum(max(0, g - .5) for g in gaps) + (0 if single else (.10 if s > .6 else .4) * sum(bool(p.who and q.who) and p.who != q.who for p, q in zip(seg, seg[1:])))
        return v + .012 * a / max(m, 1), s                                  # said twice equally well: the later take wins
    for i in range(1, n + 1):
        X = expected(lines[i - 1][1], sound(lines[i - 1][1])); cap = 2.6 * X + 1.4
        for j in range(m + 1):
            v = best[i - 1][j] + SKIP_LINE; b = ("m", j)
            if j and best[i][j - 1] + pre[j] - pre[j - 1] > v: v = best[i][j - 1] + pre[j] - pre[j - 1]; b = ("u", j - 1)
            a = j - 1; d = 0
            while a >= 0:
                d += A[a].d
                if d > cap: break
                if best[i - 1][a] > INF / 2:
                    x = memo.get((i - 1, a, j)) or memo.setdefault((i - 1, a, j), value(i - 1, a, j))
                    if best[i - 1][a] + x[0] > v: v = best[i - 1][a] + x[0]; b = ("l", a)
                a -= 1
            best[i][j] = v; back[i][j] = b
    R = [None] * n; T = [0.0] * n; i, j = n, m
    while i:
        k, a = back[i][j]
        if k == "u": j = a
        elif k == "m": i -= 1
        else: R[i - 1] = (a, j); T[i - 1] = memo[i - 1, a, j][1]; i -= 1; j = a
    # tidy up: a breath in front of or behind a line isn't part of it, and a leftover piece of a word isn't a line
    for i, r in enumerate(R):
        if not r: continue
        a, b = r; kind = sound(lines[i][1]); sc = lambda x, y: fuzz.ratio(lines[i][1], "".join(q.n for q in A[x:y]))
        while not kind and b - a > 1 and A[a].on and A[a + 1].on and A[a].d < .26 and sc(a + 1, b) >= sc(a, b): a += 1
        while not kind and b - a > 1 and A[b - 1].on and A[b - 1].d < .26 and sc(a, b - 1) >= sc(a, b): b -= 1
        R[i] = (a, b)
    for i, r in enumerate(R):                                                   # nobody says this line that fast: it was a breath
        if r and not sound(lines[i][1]) and T[i] < .5 and sum(q.d for q in A[r[0]:r[1]]) < .5 * expected(lines[i][1], None): R[i] = None
    for i, r in enumerate(R):
        if r and i and R[i - 1] and T[i] < .34 and not sound(lines[i][1]) and not A[r[0]].on and R[i - 1][1] == r[0] and T[i - 1] > T[i] \
                and fuzz.ratio(lines[i - 1][1], "".join(q.n for q in A[R[i - 1][0]:r[1]])) > 100 * T[i - 1]:
            R[i - 1] = (R[i - 1][0], r[1]); R[i] = None
    return R, T, best[n][m]

def repeats(R, A, lines):
    """something said twice inside one line: the first go is cut, the last one stays -> set of atoms to leave out, cuts"""
    out, cuts = set(), []
    for r, (w, L) in zip(R, lines):
        if not r or sound(L): continue
        idx = list(range(*r)); again = True
        while again:
            again = False; now = fuzz.ratio(L, "".join(A[k].n for k in idx))
            for k in range(len(idx) // 2, 0, -1):
                for x in range(len(idx) - 2 * k + 1):
                    u = "".join(A[q].n for q in idx[x:x + k]); v = "".join(A[q].n for q in idx[x + k:x + 2 * k])
                    if len(u) < 5 or fuzz.ratio(u, v) < 84 or L.count(u) > 1 or L.count(v) > 1: continue
                    rest = idx[:x] + idx[x + k:]
                    if fuzz.ratio(L, "".join(A[q].n for q in rest)) <= now + .5: continue
                    cuts.append((A[idx[x]].b, A[idx[x + k]].b, "said twice")); out.update(idx[x:x + k]); idx = rest; again = True; break
                if again: break
    return out, cuts

ADLIB = {"what": "What?", "wait": "Wait.", "huh": "Huh?", "why": "Why?", "wow": "Wow.", "okay": "Okay.", "hey": "Hey!", "stop": "Stop!", "really": "Really?"}
def leftovers(R, A, lines):
    """what to do with sound that belongs to no script line -> cuts [(b, e, why)], extra captions [(t, text, who)], unsure [(b, e, heard)]"""
    used = [False] * len(A)
    for r in R:
        if r:
            for k in range(*r): used[k] = True
    groups = []
    for k, a in enumerate(A):
        if used[k]: continue
        if groups and groups[-1][-1] == k - 1 and A[k - 1].ph == a.ph: groups[-1].append(k)
        else: groups.append([k])
    cuts, extra, unsure = [], [], []
    for g in groups:
        b, e = A[g[0]].b, A[g[-1]].e; h = "".join(A[k].n for k in g); nxt = next((i for i, r in enumerate(R) if r and r[0] > g[-1]), None)
        whole = A[g[0]].on and (g[-1] + 1 == len(A) or A[g[-1] + 1].on)          # a phrase of its own, not the start or tail of one
        gap = A[R[nxt][0]].b - e if nxt is not None else 9
        prv = next((i for i in range(len(R) - 1, -1, -1) if R[i] and R[i][1] <= g[0]), None)
        if h and nxt is not None and gap < 1.2:                                  # the same words again right after it: he started over
            head = {A[k].n for k in range(R[nxt][0], min(R[nxt][1], R[nxt][0] + len(g) + 1))}
            if all(A[k].n in head for k in g) and len(h) >= 2: cuts.append((b, A[R[nxt][0]].b, "false start")); continue
        if A[g[0]].on and len(h) >= 6 and any(fuzz.partial_ratio(h, t) >= 84 and len(h) <= 1.25 * len(t) for i in (prv, nxt) if i is not None
                               for t in ["".join(A[k].n for k in range(*R[i]))]):
            cuts.append((b, A[g[-1] + 1].b if g[-1] + 1 < len(A) and A[g[-1] + 1].ph == A[g[-1]].ph else e, "said twice")); continue
        if nxt is not None and gap < 1.6 and h:
            L = lines[nxt][1]
            if len(h) < .85 * len(L) and (L.startswith(h) and len(h) >= 1 and gap < .8 or len(h) >= 4 and fuzz.ratio(L[:len(h)], h) >= 72): cuts.append((b, A[R[nxt][0]].b, "false start")); continue
        twin = [i for i, r in enumerate(R) if r and len(h) >= 6 and A[r[0]].b > e and fuzz.ratio(lines[i][1], h) >= 62]
        if twin and twin[0] == nxt: cuts.append((b, e, "failed take")); continue
        if e - b < .22 and whole: cuts.append((b, e, "breath")); continue
        if whole and h in ADLIB and e - b < 1.2: extra.append((b, ADLIB[h], A[g[0]].who)); continue
        if whole: unsure.append((b, e, " ".join(A[k].w for k in g).strip()))
    return cuts, extra, unsure

def stammers(R, A, lines_words, T):
    """a word said twice in a row inside a line, or its first letters and then the whole word. Only when the rest of the
    line was understood well: a badly understood foreign line looks like stammering but isn't."""
    cuts = []
    for r, ws, t in zip(R, lines_words, T):
        if not r or t < .72: continue
        pairs = set(zip(ws, ws[1:])); have = set(ws); seg = A[r[0]:r[1]]
        for k, (p, q) in enumerate(zip(seg, seg[1:])):
            x, y = p.n, q.n
            if not x or not y or sound(x) or q.b - p.b > .95 or (x, y) in pairs: continue
            if (k and seg[k - 1].n == x) or (k + 2 < len(seg) and seg[k + 2].n == x == y): continue      # three times: a joke or a mishearing
            if (x == y or (len(x) <= 3 and len(y) > len(x) and y.startswith(x) and x not in have)) and y in have and ws.count(x) < 2:
                cuts.append((p.b, q.b, "stammer"))
    return cuts
