// Edit board server: logins, the board's data, and direct video uploads to Cloudflare R2.
// Settings come from environment variables (set them in Railway → Variables):
//   DATABASE_URL            Postgres (Railway fills this in when you add a database)
//   OWNER_EMAIL, OWNER_PASSWORD   your own login (created on first start)
//   R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET   video storage
//   POSTER_TOKEN            (optional) lets the Poster on your Mac fetch approved videos
const express = require("express");
const crypto = require("crypto");
const path = require("path");
const { S3Client, CreateMultipartUploadCommand, UploadPartCommand, CompleteMultipartUploadCommand,
        AbortMultipartUploadCommand, GetObjectCommand, DeleteObjectCommand, PutObjectCommand } = require("@aws-sdk/client-s3");
const { getSignedUrl } = require("@aws-sdk/s3-request-presigner");

const PORT = process.env.PORT || 3000;
const PART = 16 * 1024 * 1024;                 // upload part size: 16 MB
const COLLS = new Set(["campaigns", "videos", "tickets", "formats", "shares", "meta", "feedback", "demos"]);

// ---------- database ----------
let pool;
async function db() {
  if (pool) return pool;
  if (process.env.PGMEM) {                     // local testing only
    const { newDb } = require("pg-mem");
    const mem = newDb(); const { Pool } = mem.adapters.createPg(); pool = new Pool();
  } else {
    const { Pool } = require("pg");
    pool = new Pool({ connectionString: process.env.DATABASE_URL,
      ssl: /localhost|127\.0\.0\.1|railway\.internal/.test(process.env.DATABASE_URL || "") ? false : { rejectUnauthorized: false } });
  }
  await pool.query(`CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
    role TEXT NOT NULL, pass TEXT NOT NULL, created TEXT NOT NULL)`);
  await pool.query(`CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id TEXT NOT NULL, created TEXT NOT NULL)`);
  await pool.query(`CREATE TABLE IF NOT EXISTS docs (coll TEXT NOT NULL, id TEXT NOT NULL, data TEXT, rev BIGINT NOT NULL,
    deleted BOOLEAN NOT NULL DEFAULT FALSE, PRIMARY KEY (coll, id))`);
  await pool.query(`CREATE TABLE IF NOT EXISTS files (key TEXT PRIMARY KEY, name TEXT, size BIGINT, type TEXT, by_user TEXT, created TEXT)`);
  await pool.query(`ALTER TABLE files ADD COLUMN IF NOT EXISTS preview TEXT`).catch(() => {});
  const r = await pool.query("SELECT MAX(rev) AS m FROM docs");
  REV = Number(r.rows[0].m || 0);
  return pool;
}
let REV = 0;
const nextRev = () => (REV = Math.max(REV + 1, Date.now()));

// ---------- passwords and sessions ----------
const hash = (pw, salt = crypto.randomBytes(16).toString("hex")) =>
  salt + ":" + crypto.scryptSync(String(pw), salt, 64).toString("hex");
const check = (pw, stored) => {
  const [salt, h] = String(stored).split(":");
  const a = Buffer.from(hash(pw, salt).split(":")[1], "hex"), b = Buffer.from(h || "", "hex");
  return a.length === b.length && crypto.timingSafeEqual(a, b);
};
const newId = () => crypto.randomBytes(9).toString("base64url");

// first start: the campaigns from the old board, so tickets can be made straight away
async function seedCampaigns() {
  const p = await db();
  const r = await p.query("SELECT COUNT(*) AS n FROM docs WHERE coll = 'campaigns'");
  if (Number(r.rows[0].n) > 0) return;
  const list = [["airlearn", "Airlearn"], ["openart", "OpenArt"], ["manus", "Manus"], ["teamily", "Teamily"]];
  for (const [i, [id, name]] of list.entries())
    await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ('campaigns', $1, $2, $3, FALSE)",
      [id, JSON.stringify({ name, notion: "", notes: "", checklist: "", order: i + 1 }), nextRev()]);
  console.log("Added the starting campaigns");
}

async function ensureOwner() {
  const { OWNER_EMAIL: email, OWNER_PASSWORD: pw } = process.env;
  if (!email || !pw) { console.warn("OWNER_EMAIL / OWNER_PASSWORD not set: nobody can log in yet."); return; }
  const p = await db();
  const r = await p.query("SELECT id, pass FROM users WHERE email = $1", [email.toLowerCase()]);
  if (!r.rows.length) {
    await p.query("INSERT INTO users (id, email, name, role, pass, created) VALUES ($1,$2,$3,$4,$5,$6)",
      [newId(), email.toLowerCase(), "Marcel", "owner", hash(pw), new Date().toISOString()]);
    console.log("Owner login created for", email);
  } else if (!check(pw, r.rows[0].pass)) {          // password changed in Railway → update it
    await p.query("UPDATE users SET pass = $1, role = 'owner' WHERE id = $2", [hash(pw), r.rows[0].id]);
  }
}

function cookies(req) {
  return Object.fromEntries(String(req.headers.cookie || "").split(/;\s*/).filter(Boolean).map(c => {
    const i = c.indexOf("="); return [c.slice(0, i), decodeURIComponent(c.slice(i + 1))];
  }));
}
async function who(req) {
  const t = cookies(req).eb;
  if (!t) return null;
  const r = await (await db()).query(
    "SELECT u.id, u.email, u.name, u.role FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = $1", [t]);
  return r.rows[0] || null;
}
const need = role => async (req, res, next) => {
  try {
    const u = await who(req);
    if (!u) return res.status(401).json({ error: "Log in first." });
    if (role === "owner" && u.role !== "owner") return res.status(403).json({ error: "Only Marcel can do that." });
    req.user = u; next();
  } catch (e) { next(e); }
};

// ---------- R2 ----------
const r2Config = process.env.R2_ACCOUNT_ID || process.env.R2_ENDPOINT ? {
  region: "auto",
  endpoint: process.env.R2_ENDPOINT || `https://${process.env.R2_ACCOUNT_ID}.r2.cloudflarestorage.com`,
  forcePathStyle: !!process.env.R2_ENDPOINT && process.env.R2_STYLE !== "virtual",      // "virtual" for a Railway bucket
  credentials: { accessKeyId: process.env.R2_ACCESS_KEY_ID || "", secretAccessKey: process.env.R2_SECRET_ACCESS_KEY || "" },
} : null;
const r2 = r2Config ? new S3Client(r2Config) : null;
const BUCKET = process.env.R2_BUCKET || "edit-board-videos";
const needR2 = (req, res, next) => r2 ? next() : res.status(503).json({ error: "Video storage isn't set up yet (R2 variables missing in Railway)." });
const safeName = n => String(n || "file").replace(/[^\w.\- ()]+/g, "_").slice(-120) || "file";

// ---------- app ----------
const app = express();
app.set("trust proxy", true);
app.use(express.json({ limit: "2mb" }));
app.use((req, res, next) => { res.set("X-Content-Type-Options", "nosniff"); next(); });

app.get("/healthz", (req, res) => res.send("ok"));

app.post("/api/login", async (req, res) => {
  const { email, password } = req.body || {};
  const r = await (await db()).query("SELECT * FROM users WHERE email = $1", [String(email || "").trim().toLowerCase()]);
  const u = r.rows[0];
  if (!u || !check(password, u.pass)) { await new Promise(r => setTimeout(r, 600)); return res.status(401).json({ error: "Wrong email or password." }); }
  const token = crypto.randomBytes(32).toString("base64url");
  await (await db()).query("INSERT INTO sessions (token, user_id, created) VALUES ($1,$2,$3)", [token, u.id, new Date().toISOString()]);
  res.set("Set-Cookie", `eb=${token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=${60 * 60 * 24 * 90}${req.secure ? "; Secure" : ""}`);
  res.json({ ok: true });
});
app.post("/api/logout", async (req, res) => {
  const t = cookies(req).eb;
  if (t) await (await db()).query("DELETE FROM sessions WHERE token = $1", [t]);
  res.set("Set-Cookie", "eb=; Path=/; Max-Age=0").json({ ok: true });
});
app.get("/api/me", need(), (req, res) => res.json({ id: req.user.id, name: req.user.name, email: req.user.email, owner: req.user.role === "owner" }));

// people (owner only): add an editor login, list, remove
app.get("/api/users", need("owner"), async (req, res) => {
  const r = await (await db()).query("SELECT id, email, name, role, created FROM users ORDER BY created");
  res.json(r.rows);
});
app.post("/api/users", need("owner"), async (req, res) => {
  const { email, name, password } = req.body || {};
  if (!/^\S+@\S+\.\S+$/.test(String(email || ""))) return res.status(400).json({ error: "Type a valid email." });
  if (String(password || "").length < 8) return res.status(400).json({ error: "The password needs at least 8 characters." });
  try {
    await (await db()).query("INSERT INTO users (id, email, name, role, pass, created) VALUES ($1,$2,$3,'editor',$4,$5)",
      [newId(), email.trim().toLowerCase(), String(name || "Editor").trim().slice(0, 60), hash(password), new Date().toISOString()]);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: "There's already a login with that email." }); }
});
app.delete("/api/users/:id", need("owner"), async (req, res) => {
  const p = await db();
  await p.query("DELETE FROM users WHERE id = $1 AND role <> 'owner'", [req.params.id]);
  await p.query("DELETE FROM sessions WHERE user_id = $1", [req.params.id]);
  res.json({ ok: true });
});

// board data: everything changed since a revision (the page asks every few seconds)
app.get("/api/sync", need(), async (req, res) => {
  const since = Number(req.query.since || 0);
  const r = await (await db()).query("SELECT coll, id, data, rev, deleted FROM docs WHERE rev > $1 AND coll <> 'private' ORDER BY rev", [since]);
  let docs = r.rows.map(d => ({ c: d.coll, id: d.id, rev: Number(d.rev), del: d.deleted, data: d.deleted ? null : JSON.parse(d.data) }));
  if (req.user.role !== "owner") docs = docs.filter(d => !(d.data && d.data.auto));     // auto-edited Airlearn videos are Marcel's alone: editors never get them
  res.json({ rev: REV, docs });
});
// ---------- notifications to Marcel (Discord webhook) when editors hand things in ----------
let APP_URL = process.env.APP_URL || "";
const NQ = [];          // waiting events, sent together so a hand-in of 10 videos is one message
let nTimer = null, nFirst = 0;
async function notifyCfg() {
  const r = (await (await db()).query("SELECT data FROM docs WHERE coll = 'private' AND id = 'notify'")).rows[0];
  return r ? JSON.parse(r.data) : {};
}
// ---------- phone push notifications (web push, works for the board added to the home screen) ----------
const webpush = require("web-push");
async function privDoc(id) {
  const r = (await (await db()).query("SELECT data FROM docs WHERE coll = 'private' AND id = $1", [id])).rows[0];
  return r ? JSON.parse(r.data) : null;
}
async function putPriv(id, obj) {
  const p = await db(), json = JSON.stringify(obj);
  const cur = (await p.query("SELECT 1 FROM docs WHERE coll = 'private' AND id = $1", [id])).rows[0];
  if (cur) await p.query("UPDATE docs SET data = $1 WHERE coll = 'private' AND id = $2", [json, id]);
  else await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ('private', $1, $2, 0, FALSE)", [id, json]);
}
let VAPID = null;
async function vapid() {
  if (VAPID) return VAPID;
  let k = await privDoc("vapid");
  if (!k) { k = webpush.generateVAPIDKeys(); await putPriv("vapid", k); }
  webpush.setVapidDetails("mailto:noreply@edit-board.app", k.publicKey, k.privateKey);
  return (VAPID = k);
}
async function sendPush(title, body, url) {
  await vapid();
  const subs = ((await privDoc("pushsubs")) || {}).list || [];
  if (!subs.length) return 0;
  const keep = [];
  let sent = 0;
  for (const sub of subs) {
    try { await webpush.sendNotification(sub, JSON.stringify({ title, body, url: url || "/" }), { TTL: 86400, urgency: "high" }); keep.push(sub); sent++; }
    catch (e) { if (![404, 410].includes(e.statusCode)) keep.push(sub); else console.log("push: dropped an old phone"); }
  }
  if (keep.length !== subs.length) await putPriv("pushsubs", { list: keep });
  return sent;
}
app.get("/api/push/key", need("owner"), async (req, res) => res.json({ key: (await vapid()).publicKey }));
app.post("/api/push/subscribe", need("owner"), async (req, res) => {
  const sub = (req.body || {}).sub;
  if (!sub || typeof sub.endpoint !== "string" || !/^https:\/\//.test(sub.endpoint) || !sub.keys) return res.status(400).json({ error: "bad subscription" });
  const list = (((await privDoc("pushsubs")) || {}).list || []).filter(x => x.endpoint !== sub.endpoint);
  list.push({ endpoint: sub.endpoint, keys: { p256dh: String(sub.keys.p256dh || ""), auth: String(sub.keys.auth || "") } });
  await putPriv("pushsubs", { list: list.slice(-10) });
  try { await sendPush("Edit board", "✅ Notifications are on. You'll get one when your editor sends videos.", "/"); } catch (e) {}
  res.json({ ok: true });
});
app.post("/api/push/test", need("owner"), async (req, res) => {
  try { res.json({ sent: await sendPush("🎬 Test: Gabriel sent 3 videos", "This is what it looks like · Tap to open the board", "/") }); }
  catch (e) { res.status(500).json({ error: e.message }); }
});
app.post("/api/push/off", need("owner"), async (req, res) => {
  const ep = String((req.body || {}).endpoint || "");
  const list = (((await privDoc("pushsubs")) || {}).list || []).filter(x => x.endpoint !== ep);
  await putPriv("pushsubs", { list }); res.json({ ok: true });
});
async function sendDiscord(url, content) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ content: content.slice(0, 1900), allowed_mentions: { parse: [] } }) });
  if (!r.ok) throw new Error("Discord said " + r.status);
}
function queueNotify(ev) {
  NQ.push(ev);
  if (!nFirst) nFirst = Date.now();
  clearTimeout(nTimer);
  nTimer = setTimeout(flushNotify, Date.now() - nFirst > 150000 ? 0 : 45000);
}
async function flushNotify() {
  const evs = NQ.splice(0); nFirst = 0;
  if (!evs.length) return;
  try {
    const cfg = await notifyCfg();
    const lines = [];
    const hand = evs.filter(e => e.kind === "review");
    if (hand.length) {
      const by = [...new Set(hand.map(e => e.by))].join(" & ");
      const groups = {};
      hand.forEach(e => { const k = e.group || e.name; groups[k] = (groups[k] || 0) + 1; });
      lines.push(`🎬 **${by}** sent ${hand.length === 1 ? "a video" : hand.length + " videos"} for you to review:`);
      Object.entries(groups).forEach(([k, n]) => lines.push(`• ${k}${n > 1 ? ` (${n})` : ""}`));
    }
    evs.filter(e => e.kind === "feedback").forEach(e => lines.push(`💬 **${e.by}** left ${e.bug ? "a bug" : "an idea"}: ${e.text.slice(0, 200)}`));
    // phone: one short notification
    const fb = evs.filter(e => e.kind === "feedback");
    const pTitle = hand.length ? `🎬 ${[...new Set(hand.map(e => e.by))].join(" & ")} sent ${hand.length === 1 ? "a video" : hand.length + " videos"}` : `💬 ${fb[0].by} wrote to you`;
    const pBody = hand.length ? [...new Set(hand.map(e => e.group || e.name))].join(", ").slice(0, 150) + " · Tap to review" : fb[0].text.slice(0, 150);
    try { await sendPush(pTitle, pBody, "/"); } catch (e) { console.error("push failed:", e.message); }
    if (APP_URL) lines.push(APP_URL);
    if (cfg.discord) await sendDiscord(cfg.discord, lines.join("\n"));
  } catch (e) { console.error("notify failed:", e.message); }
}
app.get("/api/notify", need("owner"), async (req, res) => { const c = await notifyCfg(); res.json({ discord: c.discord ? "set" : "" }); });
app.post("/api/notify", need("owner"), async (req, res) => {
  const url = String((req.body || {}).discord || "").trim();
  if (url && !/^https:\/\/(discord|discordapp|ptb\.discord|canary\.discord)\.com\/api\/webhooks\/\d+\/[\w-]+$/.test(url)) return res.status(400).json({ error: "That isn't a Discord webhook link. It starts with https://discord.com/api/webhooks/" });
  const p = await db(), json = JSON.stringify({ discord: url });
  const cur = (await p.query("SELECT 1 FROM docs WHERE coll = 'private' AND id = 'notify'")).rows[0];
  if (cur) await p.query("UPDATE docs SET data = $1 WHERE coll = 'private' AND id = 'notify'", [json]);
  else await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ('private', 'notify', $1, 0, FALSE)", [json]);
  if (url && (req.body || {}).test) {
    try { await sendDiscord(url, "✅ The Edit board can reach you here. You'll get a message when an editor sends videos to review." + (APP_URL ? "\n" + APP_URL : "")); }
    catch (e) { return res.status(400).json({ error: "Saved, but the test message didn't arrive (" + e.message + "). Check the link." }); }
  }
  res.json({ ok: true });
});

// write one document: op = set | update | delete | add
app.post("/api/doc", need(), async (req, res) => {
  if (!APP_URL && req.get("host")) APP_URL = (req.get("host").startsWith("localhost") ? "http://" : "https://") + req.get("host");
  let { coll, id: givenId, op, data } = req.body || {};
  if (!COLLS.has(coll)) return res.status(400).json({ error: "Unknown collection." });
  // editors may update videos and send ideas/bugs; everything else is Marcel's
  const editorOk = (coll === "videos" && op === "update") || (coll === "feedback" && op === "add") || (coll === "demos" && op === "add");
  if (req.user.role !== "owner" && !editorOk) return res.status(403).json({ error: "Only Marcel can do that." });
  if (coll === "feedback" && op === "add") {
    const text = String((data || {}).text || "").trim().slice(0, 3000);
    if (!text) return res.status(400).json({ error: "Write something first." });
    data = { text, kind: (data || {}).kind === "bug" ? "bug" : "idea", by: req.user.name || req.user.email, at: new Date().toISOString(), done: false };
  }
  const id = op === "add" ? newId() : String(givenId || "");
  if (!id || id.length > 80) return res.status(400).json({ error: "Missing id." });
  const p = await db();
  const cur = (await p.query("SELECT data, deleted FROM docs WHERE coll = $1 AND id = $2", [coll, id])).rows[0];
  const isAuto = coll === "videos" && cur && !cur.deleted && JSON.parse(cur.data).auto;
  if (isAuto && req.user.role !== "owner") return res.status(404).json({ error: "That item doesn't exist anymore." });
  if (isAuto && op !== "delete" && data && data.status && !["coach", "done"].includes(data.status)) return res.status(400).json({ error: "Auto-edited videos never go to an editor. Fix them on the Auto edit page." });
  let next;
  if (op === "delete") next = null;
  else if (op === "update") {
    if (!cur || cur.deleted) return res.status(404).json({ error: "That item doesn't exist anymore." });
    const upd = { ...(data || {}) };
    if (req.user.role !== "owner") { delete upd.priority; delete upd.campaign; }  // only Marcel flags or moves videos
    next = { ...JSON.parse(cur.data), ...upd };
  } else next = data || {};
  const json = next === null ? null : JSON.stringify(next);
  if (json && json.length > 900000) return res.status(413).json({ error: "Too much text in one item." });
  const rev = nextRev();
  if (cur) await p.query("UPDATE docs SET data = $1, rev = $2, deleted = $3 WHERE coll = $4 AND id = $5", [json, rev, next === null, coll, id]);
  else await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ($1,$2,$3,$4,$5)", [coll, id, json, rev, next === null]);
  res.json({ ok: true, id, rev });
  // tell Marcel when an editor hands something in or writes to him
  try {
    if (req.user.role !== "owner") {
      const who = req.user.name || req.user.email;
      if (coll === "videos" && op === "update" && next && next.status === "review" && JSON.parse(cur.data).status !== "review") {
        const c = (await p.query("SELECT data FROM docs WHERE coll = 'campaigns' AND id = $1", [next.campaign || ""])).rows[0];
        const cname = c ? JSON.parse(c.data).name : "";
        queueNotify({ kind: "review", by: who, name: next.name, group: [cname, next.kind === "demo" ? "Demo: " + next.name : (next.batch ? next.format || "" : next.name)].filter(Boolean).join(" · ") });
      }
      if (coll === "feedback" && op === "add") queueNotify({ kind: "feedback", by: who, text: next.text || "", bug: next.kind === "bug" });
    }
  } catch (e) { console.error("notify queue:", e.message); }
});

// uploads straight from the browser to R2, in parts (big videos are fine)
app.post("/api/upload/start", need(), needR2, async (req, res) => {
  const { name, type, size } = req.body || {};
  const n = Number(size);
  if (!(n > 0) || n > 20 * 1024 ** 3) return res.status(400).json({ error: "That file size isn't supported (max 20 GB)." });
  const d = new Date();
  const key = `u/${d.getUTCFullYear()}/${String(d.getUTCMonth() + 1).padStart(2, "0")}/${newId()}/${safeName(name)}`;
  const up = await r2.send(new CreateMultipartUploadCommand({ Bucket: BUCKET, Key: key, ContentType: String(type || "application/octet-stream") }));
  const count = Math.max(1, Math.ceil(n / PART));
  const urls = await Promise.all(Array.from({ length: count }, (_, i) =>
    getSignedUrl(r2, new UploadPartCommand({ Bucket: BUCKET, Key: key, UploadId: up.UploadId, PartNumber: i + 1 }), { expiresIn: 6 * 3600 })));
  await (await db()).query("INSERT INTO files (key, name, size, type, by_user, created) VALUES ($1,$2,$3,$4,$5,$6)",
    [key, String(name || ""), n, String(type || ""), req.user.id, d.toISOString()]);
  res.json({ key, uploadId: up.UploadId, partSize: PART, urls });
});
app.post("/api/upload/complete", need(), needR2, async (req, res) => {
  const { key, uploadId, parts } = req.body || {};
  await r2.send(new CompleteMultipartUploadCommand({ Bucket: BUCKET, Key: key, UploadId: uploadId,
    MultipartUpload: { Parts: (parts || []).map(p => ({ PartNumber: p.n, ETag: p.etag })).sort((a, b) => a.PartNumber - b.PartNumber) } }));
  res.json({ ok: true, key });
  makePreview(key);
});
app.post("/api/upload/abort", need(), needR2, async (req, res) => {
  const { key, uploadId } = req.body || {};
  await r2.send(new AbortMultipartUploadCommand({ Bucket: BUCKET, Key: key, UploadId: uploadId })).catch(() => {});
  await (await db()).query("DELETE FROM files WHERE key = $1", [key]);
  res.json({ ok: true });
});
// iPhone videos (.MOV, HEVC) don't play in Chrome on Windows, so each upload also gets a normal H.264 .mp4 copy to watch.
// "preview" in the files table: the copy's R2 key, "-" = the original already plays everywhere, "x" = couldn't convert.
const { spawn } = require("child_process");
const fsp = require("fs/promises"), osm = require("os"), pathm = require("path");
let FFMPEG = null; try { FFMPEG = require("ffmpeg-static"); } catch { }
const VIDEXT = /\.(mov|mp4|m4v|hevc|mkv|avi|3gp|webm)$/i;
const PV = { queue: [], busy: false, active: new Set() };
function ff(args) {
  return new Promise(ok => { const p = spawn(FFMPEG, args); let err = "";
    p.stderr.on("data", d => { err = (err + d).slice(-20000); }); p.on("close", code => ok({ code, err })); p.on("error", e => ok({ code: -1, err: String(e) })); });
}
function makePreview(key) {
  if (!FFMPEG || !r2 || PV.active.has(key)) return;
  PV.active.add(key); PV.queue.push(key); pvNext();
}
async function pvNext() {
  if (PV.busy || !PV.queue.length) return;
  PV.busy = true;
  const key = PV.queue.shift();
  const dir = await fsp.mkdtemp(pathm.join(osm.tmpdir(), "pv-"));
  try {
    const p = await db();
    const f = (await p.query("SELECT name, preview FROM files WHERE key = $1", [key])).rows[0];
    if (f && !f.preview && VIDEXT.test(f.name || "")) {
      const src = pathm.join(dir, "in"), out = pathm.join(dir, "out.mp4");
      const obj = await r2.send(new GetObjectCommand({ Bucket: BUCKET, Key: key }));
      await fsp.writeFile(src, obj.Body);
      const probe = (await ff(["-hide_banner", "-i", src])).err;
      const vcodec = (probe.match(/Video: (\w+)/) || [, ""])[1];
      const acodec = (probe.match(/Audio: (\w+)/) || [, ""])[1];
      let mark = "-";
      if (vcodec && !(vcodec === "h264" && /\.(mp4|m4v)$/i.test(f.name) && (!acodec || acodec === "aac" || acodec === "mp3"))) {
        const r = await ff(["-hide_banner", "-y", "-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
          "-vf", "scale='if(gt(iw,ih),min(1920,iw),-2)':'if(gt(iw,ih),-2,min(1920,ih))',format=yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]);
        if (r.code === 0) {
          const pkey = "pv/" + key.replace(/\.[^./]+$/, "") + ".mp4";
          await r2.send(new PutObjectCommand({ Bucket: BUCKET, Key: pkey, Body: await fsp.readFile(out), ContentType: "video/mp4" }));
          mark = pkey;
        } else { mark = "x"; console.error("preview failed", key, r.err.slice(-400)); }
      }
      await p.query("UPDATE files SET preview = $1 WHERE key = $2", [mark, key]);
    }
  } catch (e) { console.error("preview:", key, e.message); }
  finally { await fsp.rm(dir, { recursive: true, force: true }).catch(() => {}); PV.active.delete(key); PV.busy = false; pvNext(); }
}
// once after start: make copies for older iPhone uploads (newest first)
setTimeout(async () => {
  try { const rows = (await (await db()).query("SELECT key, name FROM files WHERE preview IS NULL ORDER BY created DESC")).rows;
    rows.filter(r => /\.(mov|hevc|mkv|avi|3gp)$/i.test(r.name || "")).forEach(r => makePreview(r.key)); } catch (e) { console.error("preview sweep:", e.message); }
}, 20000);
app.get("/api/preview/*key", need(), async (req, res) => {
  const key = req.params.key.join ? req.params.key.join("/") : req.params.key;
  const f = (await (await db()).query("SELECT preview FROM files WHERE key = $1", [key])).rows[0];
  if (!f) return res.status(404).json({ error: "Not found" });
  if (!f.preview) makePreview(key);
  res.json({ state: !f.preview ? "making" : f.preview === "x" ? "failed" : "ready" });
});

// watch or download a file: a short-lived link straight to R2
async function fileLink(req, res) {
  let key = req.params.key.join ? req.params.key.join("/") : req.params.key;
  const f = (await (await db()).query("SELECT name, preview FROM files WHERE key = $1", [key])).rows[0];
  if (!f) return res.status(404).send("Not found");
  const dl = req.query.dl ? `attachment; filename="${safeName(f.name)}"` : undefined;
  if (!dl && f.preview && f.preview.startsWith("pv/")) {     // watching: the copy that plays everywhere
    return res.redirect(302, await getSignedUrl(r2, new GetObjectCommand({ Bucket: BUCKET, Key: f.preview, ResponseContentDisposition: "inline", ResponseContentType: "video/mp4" }), { expiresIn: 3 * 3600 }));
  }
  const ext = (String(f.name).match(/\.(\w+)$/) || [, ""])[1].toLowerCase();
  const type = dl ? undefined : { mp4: "video/mp4", m4v: "video/mp4", mov: "video/mp4", webm: "video/webm", jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", mp3: "audio/mpeg", m4a: "audio/mp4", wav: "audio/wav" }[ext];
  const url = await getSignedUrl(r2, new GetObjectCommand({ Bucket: BUCKET, Key: key, ResponseContentDisposition: dl || (type ? "inline" : undefined), ResponseContentType: type }), { expiresIn: 3 * 3600 });
  res.redirect(302, url);
}
app.get("/f/*key", need(), needR2, fileLink);
app.get("/_blob/*key", need(), needR2, fileLink);

// the Poster on Marcel's Mac: list approved videos and mark them as taken (needs POSTER_TOKEN)
const posterAuth = (req, res, next) => {
  if (process.env.TEST_MODE) return res.status(503).json({ error: "This is the test version: it never hands videos to the Poster." });
  // the Poster sends a fingerprint (sha256) of the token, so any characters in the token work
  const t = process.env.POSTER_TOKEN, got = String(req.headers.authorization || "").replace(/^Bearer\s+/i, "");
  const want = t ? crypto.createHash("sha256").update(t, "utf8").digest("hex") : "";
  if (!t || got.length !== want.length || !crypto.timingSafeEqual(Buffer.from(got), Buffer.from(want))) return res.status(401).json({ error: "Wrong Poster token." });
  next();
};
app.get("/api/poster/ready", posterAuth, needR2, async (req, res) => {
  const p = await db();
  const vids = (await p.query("SELECT id, data FROM docs WHERE coll = 'videos' AND deleted = FALSE")).rows.map(r => ({ id: r.id, ...JSON.parse(r.data) }));
  const camps = Object.fromEntries((await p.query("SELECT id, data FROM docs WHERE coll = 'campaigns' AND deleted = FALSE")).rows.map(r => [r.id, JSON.parse(r.data).name]));
  const out = [];
  for (const v of vids) {
    if (v.status !== "done" || v.archived || v.posterTaken || v.kind === "demo") continue;   // demos only go to the Demos library
    const m = String(v.link || "").match(/\/f\/(u\/.+)$/);
    if (!m) continue;
    const key = decodeURIComponent(m[1]);
    const f = (await p.query("SELECT name FROM files WHERE key = $1", [key])).rows[0];
    const ext = (String(f && f.name || "").match(/\.(mp4|mov|m4v)$/i) || [".mp4"])[0].toLowerCase();
    const url = await getSignedUrl(r2, new GetObjectCommand({ Bucket: BUCKET, Key: key }), { expiresIn: 3 * 3600 });
    out.push({ id: v.id, campaign: camps[v.campaign] || v.campaign, name: String(v.name || "video") + ext, url });
  }
  res.json({ videos: out });
});
// how many videos each campaign still has coming (for the Poster's calendar: when to film again)
app.get("/api/poster/pipeline", posterAuth, async (req, res) => {
  const p = await db();
  const camps = Object.fromEntries((await p.query("SELECT id, data FROM docs WHERE coll = 'campaigns' AND deleted = FALSE")).rows.map(r => [r.id, JSON.parse(r.data).name]));
  const out = {};
  for (const r of (await p.query("SELECT data FROM docs WHERE coll = 'videos' AND deleted = FALSE")).rows) {
    const v = JSON.parse(r.data);
    if (v.archived || v.kind === "demo" || v.posterTaken) continue;
    const stage = ["todo", "editing", "revision"].includes(v.status) ? "editing" : ["review", "coach"].includes(v.status) ? "review" : v.status === "done" ? "ready" : "";
    if (!stage) continue;
    const name = camps[v.campaign] || v.campaign;
    out[name] ??= { editing: 0, review: 0, ready: 0 };
    out[name][stage]++;
  }
  const fb = (await p.query("SELECT data FROM docs WHERE coll = 'feedback' AND deleted = FALSE")).rows.filter(r => !JSON.parse(r.data).done).length;
  const notion = {};
  for (const r of (await p.query("SELECT data FROM docs WHERE coll = 'campaigns' AND deleted = FALSE")).rows) {
    const c = JSON.parse(r.data); if (c.name) notion[c.name] = /^https:\/\//.test(c.notion || "") ? c.notion : "";
  }
  res.json({ campaigns: out, feedback: fb, notion });
});
// the Poster moves posted videos to R2 (its own disk is small): we hand out a one-time upload link
app.post("/api/poster/archive-url", posterAuth, needR2, async (req, res) => {
  const key = String((req.body || {}).key || "");
  if (!/^poster-archive\/[^\u0000-\u001f\\]{1,300}$/.test(key) || key.includes("..")) return res.status(400).json({ error: "Bad key" });
  const url = await getSignedUrl(r2, new PutObjectCommand({ Bucket: BUCKET, Key: key }), { expiresIn: 6 * 3600 });
  res.json({ url });
});
// the Poster tells us how many days of posts each campaign has left (scheduled + waiting in Posting)
app.post("/api/poster/runway", posterAuth, async (req, res) => {
  const camps = (req.body && req.body.campaigns) || {};
  const clean = {};
  for (const [k, v] of Object.entries(camps).slice(0, 50)) clean[String(k).slice(0, 80)] = { days: Number(v.days) || 0, target: Number(v.target) || 1 };
  const p = await db(), rev = nextRev(), json = JSON.stringify({ campaigns: clean, at: new Date().toISOString() });
  const cur = (await p.query("SELECT 1 FROM docs WHERE coll = 'meta' AND id = 'runway'")).rows[0];
  if (cur) await p.query("UPDATE docs SET data = $1, rev = $2, deleted = FALSE WHERE coll = 'meta' AND id = 'runway'", [json, rev]);
  else await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ('meta', 'runway', $1, $2, FALSE)", [json, rev]);
  res.json({ ok: true });
});
// a campaign added on the Poster shows up here too (skipped if one with that name exists)
app.post("/api/poster/campaign", posterAuth, async (req, res) => {
  const name = String((req.body && req.body.name) || "").trim().slice(0, 80);
  if (!name) return res.status(400).json({ error: "name" });
  const p = await db();
  const rows = (await p.query("SELECT id, data FROM docs WHERE coll = 'campaigns' AND deleted = FALSE")).rows;
  const all = rows.map(r => ({ id: r.id, ...JSON.parse(r.data) }));
  const hit = all.find(c => String(c.name || "").toLowerCase() === name.toLowerCase());
  if (hit) return res.json({ ok: true, id: hit.id, existed: true });
  const base = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "campaign";
  let id = base, n = 2; while (all.some(c => c.id === id)) id = base + "-" + n++;
  const json = JSON.stringify({ name, notion: "", notes: "", checklist: "", order: all.length + 1 });
  await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ('campaigns', $1, $2, $3, FALSE)", [id, json, nextRev()]);
  res.json({ ok: true, id });
});
// a Notion link added on the Poster's Home becomes the campaign's Notion page here (unless you already set one here)
app.post("/api/poster/campaign-notion", posterAuth, async (req, res) => {
  const name = String((req.body || {}).name || "").trim().toLowerCase(), url = String((req.body || {}).notion || "").trim();
  if (!name || !/^https:\/\/[^\s]+$/.test(url)) return res.status(400).json({ error: "bad" });
  const p = await db();
  const rows = (await p.query("SELECT id, data FROM docs WHERE coll = 'campaigns' AND deleted = FALSE")).rows;
  const hit = rows.map(r => ({ id: r.id, d: JSON.parse(r.data) })).find(c => String(c.d.name || "").toLowerCase() === name || (name.split(" ")[0] && String(c.d.name || "").toLowerCase().split(" ")[0] === name.split(" ")[0]));
  if (!hit) return res.json({ ok: false, reason: "no such campaign" });
  if (hit.d.notion && hit.d.notionFrom !== "poster") return res.json({ ok: true, kept: true });
  if (hit.d.notion === url) return res.json({ ok: true, same: true });
  const rev = nextRev();
  await p.query("UPDATE docs SET data = $1, rev = $2 WHERE coll = 'campaigns' AND id = $3", [JSON.stringify({ ...hit.d, notion: url, notionFrom: "poster" }), rev, hit.id]);
  res.json({ ok: true, id: hit.id });
});
app.post("/api/poster/taken", posterAuth, async (req, res) => {
  const p = await db();
  for (const id of (req.body && req.body.ids) || []) {
    const cur = (await p.query("SELECT data FROM docs WHERE coll = 'videos' AND id = $1 AND deleted = FALSE", [String(id)])).rows[0];
    if (!cur) continue;
    const d = { ...JSON.parse(cur.data), posterTaken: new Date().toISOString() };
    await p.query("UPDATE docs SET data = $1, rev = $2 WHERE coll = 'videos' AND id = $3", [JSON.stringify(d), nextRev(), String(id)]);
  }
  res.json({ ok: true });
});

const archiver = require("archiver");
// the files Marcel added to a demo, as one zip
app.get("/api/zipv/:vid", need(), needR2, async (req, res) => {
  const r = (await (await db()).query("SELECT data FROM docs WHERE coll = 'videos' AND id = $1 AND deleted = FALSE", [String(req.params.vid)])).rows[0];
  const v = r && JSON.parse(r.data);
  if (!v || !(v.assets || []).length) return res.status(404).send("Not found");
  res.set("Content-Type", "application/zip").set("Content-Disposition", `attachment; filename="${safeName(v.name || "demo")} files.zip"`);
  const zip = archiver("zip", { store: true });
  zip.on("error", e => { console.error(e); res.destroy(e); });
  zip.pipe(res);
  for (const f of v.assets) {
    const m = String(f.url || "").match(/\/f\/(u\/.+)$/); if (!m) continue;
    const name = String(f.name || "file").split("/").map(x => safeName(x) || "file").join("/");
    const obj = await r2.send(new GetObjectCommand({ Bucket: BUCKET, Key: decodeURIComponent(m[1]) })).catch(() => null);
    if (!obj) continue;
    await new Promise(ok => { zip.once("entry", ok); zip.append(obj.Body, { name }); });
  }
  zip.finalize();
});

// one folder of a ticket as a zip (for the editor)
app.get("/api/zip/:tid/:fid", need(), needR2, async (req, res) => {
  const r = (await (await db()).query("SELECT data FROM docs WHERE coll = 'tickets' AND id = $1 AND deleted = FALSE", [String(req.params.tid)])).rows[0];
  const F = r && (JSON.parse(r.data).folders || []).find(f => f.id === req.params.fid);
  if (!F) return res.status(404).send("Not found");
  res.set("Content-Type", "application/zip").set("Content-Disposition", `attachment; filename="${safeName(F.name) || "folder"}.zip"`);
  const zip = archiver("zip", { store: true });
  zip.on("error", e => { console.error(e); res.destroy(e); });
  zip.pipe(res);
  for (const f of F.files || []) {
    const m = String(f.url || "").match(/\/f\/(u\/.+)$/); if (!m) continue;
    const name = String(f.name || "file").split("/").map(x => safeName(x) || "file").join("/");
    const obj = await r2.send(new GetObjectCommand({ Bucket: BUCKET, Key: decodeURIComponent(m[1]) })).catch(() => null);
    if (!obj) continue;
    await new Promise(ok => { zip.once("entry", ok); zip.append(obj.Body, { name }); });
  }
  zip.finalize();
});

// ---------- share page for the campaign manager: no login, one long random link per batch ----------
const escH = t => String(t ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
async function shareData(token) {
  if (!/^[a-f0-9]{32}$/.test(String(token))) return null;
  const p = await db();
  const sh = (await p.query("SELECT data FROM docs WHERE coll = 'shares' AND id = $1 AND deleted = FALSE", [token])).rows[0];
  if (!sh) return null;
  const s = JSON.parse(sh.data), out = [];
  for (const id of s.videos || []) {
    const r = (await p.query("SELECT data FROM docs WHERE coll = 'videos' AND id = $1 AND deleted = FALSE", [String(id)])).rows[0];
    if (!r) continue;
    const v = JSON.parse(r.data), m = String(v.link || "").match(/\/f\/(u\/.+)$/);
    if (!m) continue;
    const key = decodeURIComponent(m[1]);
    const f = (await p.query("SELECT name FROM files WHERE key = $1", [key])).rows[0];
    const ext = (String(f && f.name || "").match(/\.(mp4|mov|m4v|webm)$/i) || [".mp4"])[0].toLowerCase();
    out.push({ id: String(id), key, name: String(v.name || "video"), file: safeName(String(v.name || "video")) + ext });
  }
  return { ...s, list: out };
}
app.get("/s/:token", needR2, async (req, res) => {
  const s = await shareData(req.params.token);
  if (!s) return res.status(404).send("This link doesn't exist (anymore).");
  const n = s.list.length, day = new Date(s.created || Date.now()).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
  const base = "/s/" + req.params.token;
  res.set("Cache-Control", "no-store").set("X-Robots-Tag", "noindex").type("html").send(`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>${escH(s.title)} — ${n} ${n === 1 ? "video" : "videos"}</title>
<style>*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif;background:#f6f6f5;color:#111}
main{max-width:1100px;margin:0 auto;padding:44px 24px 60px}.k{font-size:12px;letter-spacing:.14em;color:#777;text-transform:uppercase;margin:0 0 6px}
h1{font-size:28px;margin:0 0 6px}.sub{color:#555;margin:0}.top{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin-bottom:28px}
.all{background:#111;color:#fff;text-decoration:none;font-weight:700;border-radius:12px;padding:12px 18px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:18px}
.v{background:#fff;border:1px solid #e6e6e4;border-radius:14px;overflow:hidden}.v video{width:100%;aspect-ratio:9/16;background:#000;display:block;object-fit:contain}
.f{display:flex;justify-content:space-between;align-items:center;padding:10px 12px;gap:8px}.f span{font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.f a{border:1px solid #ddd;border-radius:8px;padding:5px 9px;color:#111;text-decoration:none;font-size:14px}.foot{text-align:center;color:#999;font-size:12px;margin-top:40px}</style></head>
<body><main><p class="k">Video handoff</p><div class="top"><div><h1>${escH(s.title)} — ${n} ${n === 1 ? "video" : "videos"}</h1>
<p class="sub">shared by Marcel · ${escH(day)} · previews play right here, downloads are full quality</p></div>
${n > 1 ? `<a class="all" href="${base}/all.zip">Download all (${n})</a>` : ""}</div>
<div class="grid">${s.list.map((v, i) => `<div class="v"><video crossorigin="anonymous" src="${base}/v/${i}" controls playsinline preload="metadata"></video>
<div class="f"><span>${escH(v.name)}</span><a href="${base}/v/${i}?dl=1" aria-label="Download ${escH(v.name)}">↓</a></div></div>`).join("")}</div>
${n ? "" : `<p class="sub">No videos in this link.</p>`}<p class="foot">Edit board</p></main></body></html>`);
});
app.get("/s/:token/v/:i", needR2, async (req, res) => {
  const s = await shareData(req.params.token), v = s && s.list[Number(req.params.i)];
  if (!v) return res.status(404).send("Not found");
  const dl = req.query.dl ? `attachment; filename="${v.file}"` : undefined;
  res.redirect(302, await getSignedUrl(r2, new GetObjectCommand({ Bucket: BUCKET, Key: v.key, ResponseContentDisposition: dl }), { expiresIn: 3 * 3600 }));
});
app.get("/s/:token/all.zip", needR2, async (req, res) => {
  const s = await shareData(req.params.token);
  if (!s || !s.list.length) return res.status(404).send("Not found");
  res.set("Content-Type", "application/zip").set("Content-Disposition", `attachment; filename="${safeName(s.title).replace(/\s+/g, " ")}.zip"`);
  const zip = archiver("zip", { store: true });
  zip.on("error", e => { console.error(e); res.destroy(e); });
  zip.pipe(res);
  const used = new Set();
  for (const v of s.list) {
    let name = v.file, k = 2; while (used.has(name)) name = v.file.replace(/(\.\w+)$/, ` (${k++})$1`); used.add(name);
    // one video at a time, so the downloads from R2 don't sit idle and time out
    const obj = await r2.send(new GetObjectCommand({ Bucket: BUCKET, Key: v.key }));
    await new Promise(ok => { zip.once("entry", ok); zip.append(obj.Body, { name }); });
  }
  zip.finalize();
});

require("./auto")(app, { db, need, needR2, r2Config, BUCKET, sendPush, nextRev, safeName,
  notifyDiscord: async t => { const c = await notifyCfg(); if (c.discord) await sendDiscord(c.discord, t + (APP_URL ? "\n" + APP_URL + "/auto" : "")); } });

// the page itself is never cached, so a reload always gets the newest version
app.get(["/", "/index.html"], (req, res, next) => { res.set("Cache-Control", "no-cache"); next(); });
app.use(express.static(path.join(__dirname, "public"), { index: "index.html", maxAge: 0 }));
app.use((err, req, res, next) => { console.error(err); res.status(500).json({ error: "Something went wrong on the server." }); });

(async () => {
  await db(); await ensureOwner(); await seedCampaigns();
  app.listen(PORT, () => console.log(`Edit board running on port ${PORT}`));
})().catch(e => { console.error(e); process.exit(1); });
