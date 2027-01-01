// Auto edit: Airlearn clips are edited by the editing server (folder autoedit/), without an editor.
// This file watches Google Drive (read-only), keeps the list of clips, talks to the editing server and serves the page /auto.
// Only Marcel can see any of it.
//   AUTOEDIT_URL      where the editing server is, e.g. http://editing-server.railway.internal:8080
//   AUTOEDIT_TOKEN    any long random text; the same text on the editing server
//   POSTER_URL        (optional) the Poster, for the scripts from the Google Doc (uses POSTER_TOKEN)
const crypto = require("crypto");
const path = require("path");
const express = require("express");
const { S3Client, CreateMultipartUploadCommand, UploadPartCommand, CompleteMultipartUploadCommand, AbortMultipartUploadCommand,
        GetObjectCommand, PutObjectCommand, DeleteObjectCommand } = require("@aws-sdk/client-s3");
const { getSignedUrl } = require("@aws-sdk/s3-request-presigner");

const MIN = 60e3, STALE = Number(process.env.AUTO_STALE_MS || 6 * MIN), SETTLE = Number(process.env.AUTO_SETTLE_MS || 8 * MIN), POLL = Number(process.env.AUTO_POLL_MS || 2 * MIN);
const GAPI = process.env.GOOGLE_API_BASE || "https://www.googleapis.com", GTOKEN = process.env.GOOGLE_TOKEN_URL || "https://oauth2.googleapis.com/token";
const RAW = /^\s*airlearn raw\b/i, VIDEO = /\.(mp4|mov|m4v)$/i;
const sha = t => crypto.createHash("sha256").update(t, "utf8").digest("hex");
const nid = () => crypto.randomBytes(8).toString("hex");
const now = () => new Date().toISOString();

module.exports = function auto(app, { db, need, needR2, r2Config, BUCKET, sendPush, notifyDiscord, nextRev, safeName }) {
  const r2 = r2Config ? new S3Client({ ...r2Config, requestChecksumCalculation: "WHEN_REQUIRED", responseChecksumValidation: "WHEN_REQUIRED" }) : null;
  const owner = need("owner");

  // ---------- storage: one small table ----------
  let made;
  const q = async (sql, a) => { const p = await db(); made ??= p.query("CREATE TABLE IF NOT EXISTS auto (kind TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (kind, id))"); await made; return (await p.query(sql, a)).rows; };
  const get = async (kind, id) => { const r = (await q("SELECT data FROM auto WHERE kind = $1 AND id = $2", [kind, id]))[0]; return r ? JSON.parse(r.data) : null; };
  const all = async kind => (await q("SELECT id, data FROM auto WHERE kind = $1", [kind])).map(r => ({ id: r.id, ...JSON.parse(r.data) }));
  const put = async (kind, id, data) => { const { id: _, ...d } = data, j = JSON.stringify(d);
    if (!(await q("UPDATE auto SET data = $1 WHERE kind = $2 AND id = $3 RETURNING id", [j, kind, id])).length) await q("INSERT INTO auto (kind, id, data) VALUES ($1, $2, $3)", [kind, id, j]); };
  const del = (kind, id) => q("DELETE FROM auto WHERE kind = $1 AND id = $2", [kind, id]);
  // changes run one after the other, so two answers at the same moment can't overwrite each other
  let line = Promise.resolve();
  const inTurn = f => { const r = line.then(f); line = r.catch(() => {}); return r; };
  const edit = async (kind, id, f) => { const d = await get(kind, id); if (!d) return null; const n = (await f(d)) || d; await put(kind, id, n); return n; };
  const putDoc = async (coll, id, data) => { const p = await db(), j = JSON.stringify(data), rev = nextRev();
    const had = (await p.query("SELECT 1 FROM docs WHERE coll = $1 AND id = $2", [coll, id])).rows[0];
    if (had) await p.query("UPDATE docs SET data = $1, rev = $2, deleted = FALSE WHERE coll = $3 AND id = $4", [j, rev, coll, id]);
    else await p.query("INSERT INTO docs (coll, id, data, rev, deleted) VALUES ($1,$2,$3,$4,FALSE)", [coll, id, j, rev]); };
  const getDoc = async (coll, id) => { const r = (await (await db()).query("SELECT data FROM docs WHERE coll = $1 AND id = $2 AND deleted = FALSE", [coll, id])).rows[0]; return r ? JSON.parse(r.data) : null; };
  const wrap = f => async (req, res) => { try { await f(req, res); } catch (e) { if (!e.say) console.error("auto:", e); if (!res.headersSent) res.status(e.say ? 400 : 500).json({ error: e.say || "Something went wrong. Try again." }); } };
  const no = t => { throw Object.assign(new Error(t), { say: t }); };

  // ---------- Google Drive, read-only ----------
  let tok = null;
  async function gToken() {
    if (tok && tok.until > Date.now()) return tok.t;
    const k = await get("cfg", "drive"); if (!k) no("Google Drive isn't connected yet.");
    const b = o => Buffer.from(JSON.stringify(o)).toString("base64url"), t = Math.floor(Date.now() / 1000);
    const h = b({ alg: "RS256", typ: "JWT" }) + "." + b({ iss: k.email, scope: "https://www.googleapis.com/auth/drive.readonly", aud: "https://oauth2.googleapis.com/token", iat: t, exp: t + 3600 });
    const r = await fetch(GTOKEN, { method: "POST", signal: AbortSignal.timeout(20000), headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer", assertion: h + "." + crypto.createSign("RSA-SHA256").update(h).sign(k.key, "base64url") }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.access_token) no("Google didn't accept the key: " + (j.error_description || j.error || r.status));
    tok = { t: j.access_token, until: Date.now() + 45 * MIN }; return tok.t;
  }
  async function gList(query) {
    const out = []; let page = "";
    do {
      const u = new URL(GAPI + "/drive/v3/files");
      Object.entries({ q: query, pageSize: "200", fields: "nextPageToken,files(id,name,mimeType,size,md5Checksum,createdTime,modifiedTime)", supportsAllDrives: "true", includeItemsFromAllDrives: "true", ...(page ? { pageToken: page } : {}) }).forEach(([a, b]) => u.searchParams.set(a, b));
      const r = await fetch(u, { headers: { Authorization: "Bearer " + await gToken() }, signal: AbortSignal.timeout(30000) }), j = await r.json().catch(() => ({}));
      if (!r.ok) { if (r.status === 401) tok = null; const m = (j.error && j.error.message) || String(r.status); no(/has not been used|disabled/i.test(m) ? "The Google Drive API isn't turned on yet in your Google project." : "Google Drive: " + m.slice(0, 160)); }
      out.push(...(j.files || [])); page = j.nextPageToken || "";
    } while (page);
    return out;
  }
  const FOLDER = "mimeType = 'application/vnd.google-apps.folder' and trashed = false";
  let drive = { at: 0, error: "", home: "", folders: [] };
  // only folders called "Airlearn Raw ..." inside "Airlearn UGC" are ever opened
  async function look() {
    if (!(await get("cfg", "drive"))) return;
    try {
      const homes = (await gList(FOLDER + " and name contains 'Airlearn UGC'")).filter(f => /^\s*airlearn ugc\b/i.test(f.name));
      if (!homes.length) { drive = { at: Date.now(), error: "nofolder", home: "", folders: [] }; return; }
      const raws = [];
      for (const h of homes) raws.push(...(await gList(`${FOLDER} and '${h.id}' in parents and name contains 'Airlearn Raw'`)).filter(f => RAW.test(f.name)));
      raws.sort((a, b) => b.createdTime.localeCompare(a.createdTime));
      const cfg = await get("cfg", "drive"), known = Object.fromEntries((await all("folder")).map(f => [f.id, f]));
      for (const f of raws) {
        if (!known[f.id]) { known[f.id] = { id: f.id, name: f.name, created: f.createdTime, auto: f.createdTime > cfg.connected, taken: [] }; await put("folder", f.id, known[f.id]); }
        else if (known[f.id].name !== f.name) { known[f.id].name = f.name; await put("folder", f.id, known[f.id]); }
        if (known[f.id].auto && Date.now() - new Date(known[f.id].created) < 21 * 864e5) await watchFolder(known[f.id]);
      }
      drive = { at: Date.now(), error: "", home: homes[0].name, folders: raws.slice(0, 6).map(f => ({ id: f.id, name: f.name, created: f.createdTime, started: known[f.id].taken.length, waiting: known[f.id].waiting || 0, auto: known[f.id].auto })) };
    } catch (e) { drive = { ...drive, at: Date.now(), error: e.say || "Couldn't reach Google Drive. I'll try again in a few minutes." }; if (!e.say) console.error("drive:", e.message); }
  }
  // a folder is ready when the same complete files are in it for a while: then nothing is uploading anymore
  async function watchFolder(f, force) {
    const files = await gList(`'${f.id}' in parents and trashed = false`), vids = files.filter(x => VIDEO.test(x.name) || /^video\//.test(x.mimeType)), fresh = vids.filter(x => !f.taken.includes(x.id));
    const sig = sha(files.map(x => [x.id, x.size, x.md5Checksum].join(":")).sort().join("|")), whole = fresh.every(x => Number(x.size) > 0 && x.md5Checksum);
    const same = f.sig === sig; if (!same) { f.sig = sig; f.since = Date.now(); }
    f.waiting = fresh.length; await put("folder", f.id, f);
    if (!fresh.length) { if (force) no("There are no new videos in that folder."); return null; }
    if (!force && !(same && whole && Date.now() - f.since >= SETTLE)) return null;
    if (!whole) no("Some videos in that folder are still uploading. Try again in a few minutes.");
    const seen = new Set((await all("clip")).filter(c => !c.cancelled).map(c => c.src && c.src.md5).filter(Boolean)), use = [], here = new Set();
    for (const x of fresh.sort((a, b) => a.createdTime.localeCompare(b.createdTime) || a.name.localeCompare(b.name))) if (!here.has(x.md5Checksum) && (force || !seen.has(x.md5Checksum))) { here.add(x.md5Checksum); use.push(x); }
    f.taken.push(...fresh.map(x => x.id)); f.waiting = 0; await put("folder", f.id, f);
    if (!use.length) return null;
    const docs = files.filter(x => /\.(pdf|docx|txt)$/i.test(x.name) && /script/i.test(x.name) && Number(x.size) < 40e6);
    return newBatch(f.name, use.map(x => ({ file: x.name, src: { kind: "drive", id: x.id, size: Number(x.size), md5: x.md5Checksum } })), docs.map(x => ({ id: x.id, ext: x.name.split(".").pop().toLowerCase(), size: Number(x.size) })));
  }

  // ---------- batches and jobs ----------
  const label = n => (String(n).match(/\(([^)]+)\)/) || [, String(n).replace(RAW, "").trim()])[1] || new Date().toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  async function newBatch(name, clips, docs) {
    const id = nid();
    await put("batch", id, { name, label: label(name), created: now(), state: "editing", docs: docs || [] });
    for (const [i, c] of clips.entries()) await put("clip", id + "-" + String(i + 1).padStart(3, "0"), { batch: id, created: now(), state: "waiting", ...c });
    await put("job", nid(), { type: "batch", batch: id, state: "queued", created: now(), tries: 0 });
    wake(); return id;
  }
  let lastWake = 0, wakeErr = "";
  async function wake() {
    const url = (process.env.AUTOEDIT_URL || "").replace(/\/$/, ""), t = process.env.AUTOEDIT_TOKEN;
    if (!url || !t) { wakeErr = "The editing server isn't connected yet."; return; }
    lastWake = Date.now();
    try { const r = await fetch(url + "/wake", { method: "POST", headers: { Authorization: "Bearer " + sha(t) }, signal: AbortSignal.timeout(45000) });
      wakeErr = r.ok ? "" : r.status === 401 ? "The editing server has a different AUTOEDIT_TOKEN than the board." : "The editing server answered " + r.status + "."; }
    catch (e) { wakeErr = "The editing server doesn't answer yet. I keep trying."; }
  }
  async function getScripts(batch) {
    const out = [];
    for (const d of batch.docs || []) out.push({ main: true, ext: d.ext, src: await srcOf({ kind: "drive", id: d.id, size: d.size }) });
    const s = await scripts(true);
    if (s.text) out.push({ ext: "txt", text: s.text }); else if (s.url) out.push({ ext: "docx", src: { url: s.url } });
    return out;
  }
  // the scripts: from the Poster (it reads the Google Doc), else straight from the doc
  let sc = { at: 0 };
  const docUrl = l => { const m = String(l || "").match(/docs\.google\.com\/document\/d\/([\w-]{20,})/); return m ? `https://docs.google.com/document/d/${m[1]}/export?format=docx` : ""; };
  async function scripts(fresh) {
    if (!fresh && Date.now() - sc.at < 10 * MIN) return sc;
    const purl = (process.env.POSTER_URL || "").replace(/\/$/, ""), t = process.env.POSTER_TOKEN; let err = "";
    if (purl && t) try {
      const r = await fetch(purl + "/api/scripts-full", { headers: { Authorization: "Bearer " + sha(t) }, signal: AbortSignal.timeout(60000) }), j = r.ok ? await r.json() : null, l = j && Object.values(j.scripts || {});
      if (l && l.length) return (sc = { at: Date.now(), from: "poster", count: l.length, text: l.join("\n") });
      err = r.ok ? "The Poster has no scripts yet." : "The Poster doesn't share the scripts yet.";
    } catch (e) { err = "The Poster doesn't answer."; }
    const url = docUrl(((await get("cfg", "scripts")) || {}).link);
    if (url) try {
      const r = await fetch(url, { signal: AbortSignal.timeout(40000) }), b = Buffer.from(await r.arrayBuffer());
      if (b.subarray(0, 2).toString() === "PK") return (sc = { at: Date.now(), from: "doc", url });
      err = "The scripts doc isn't shared as 'Anyone with the link'.";
    } catch (e) { err = "The scripts doc couldn't be opened."; }
    return (sc = { at: Date.now(), from: "", error: err });
  }
  async function srcOf(s) {
    if (s.kind === "drive") return { url: `${GAPI}/drive/v3/files/${s.id}?alt=media&supportsAllDrives=true`, headers: { Authorization: "Bearer " + await gToken() }, size: s.size };
    return { url: await getSignedUrl(r2, new GetObjectCommand({ Bucket: BUCKET, Key: s.key }), { expiresIn: 6 * 3600 }), size: s.size };
  }
  // captions and cuts from the Fix screen -> the edit plan
  function applyRows(base, rows) {
    const p = JSON.parse(JSON.stringify(base)); p.drop = p.drop || [];
    const stop = p.reaction ? p.reaction[0] : p.segs.length ? p.segs[p.segs.length - 1][1] + .07 : 1e9, caps = [], who = [];
    p.caps.forEach((c, i) => { const r = rows[i] || {};
      if (r.cut) p.drop.push([i ? c[0] : Math.min(c[0], p.segs[0][0]), i + 1 < p.caps.length ? p.caps[i + 1][0] : stop]);
      else { caps.push([c[0], String(r.text ?? c[1]).trim(), String(r.en ?? c[2] ?? "").trim() || null]); who.push(p.who[i]); } });
    p.caps = caps; p.who = who; return p;
  }
  async function takeName(code, me) {
    const used = new Set((await all("clip")).filter(c => c.id !== me && c.name && !c.cancelled && !["skip"].includes(c.pick) && Date.now() - new Date(c.created) < 60 * 864e5).map(c => c.name));
    let n = 1, name = code; while (used.has(name)) name = `${code}_V${++n}`; return name;
  }
  async function rebuild(c, extra) { await put("job", nid(), { type: "one", batch: c.batch, clip: c.id, state: "queued", created: now(), tries: 0, ...extra }); wake(); }

  async function checkDone(bid) {
    const b = await get("batch", bid); if (!b || b.state !== "editing") return;
    const cs = (await all("clip")).filter(c => c.batch === bid); if (cs.some(c => !["done", "failed"].includes(c.state))) return;
    const ok = cs.filter(c => c.state === "done").length, look = cs.filter(isOpenCard).length;
    await put("batch", bid, { ...b, state: "ready", finished: now() });
    const t = ok ? `🎬 ${ok} Airlearn ${ok === 1 ? "video is" : "videos are"} ready` : "Auto edit: no videos could be made", x = `${b.label} · ${look ? `${look} need${look === 1 ? "s" : ""} a look` : "No problems found"} · Tap to check`;
    try { await sendPush(t, x, "/auto"); } catch (e) { console.error("push:", e.message); }
    try { await notifyDiscord(`${t}\n${x}`); } catch (e) { console.error("discord:", e.message); }
  }
  const issuesOf = c => [...(c.issues || []), ...(c.after || [])];
  const isOpenCard = c => c.state === "failed" || c.state === "done" && issuesOf(c).length > 0;

  // ---------- the editing server asks for work and reports back ----------
  const worker = (req, res, next) => { const t = process.env.AUTOEDIT_TOKEN, got = Buffer.from(String(req.headers.authorization || "").replace(/^Bearer\s+/i, "")), want = Buffer.from(t ? sha(t) : "");
    if (!t || got.length !== want.length || !crypto.timingSafeEqual(got, want)) return res.status(401).json({ error: "Wrong token." }); next(); };
  const W = (name, f) => app.post("/api/auto/worker/" + name, worker, wrap((req, res) => inTurn(async () => {
    const job = req.body.job ? await get("job", req.body.job) : null; if (name !== "next" && !job) return res.status(404).json({ error: "That job is gone." });
    if (job) await put("job", req.body.job, { ...job, beat: Date.now() });
    if (req.body.clip) { const c = await get("clip", req.body.clip); if (!c || c.batch !== job.batch) return res.status(404).json({ error: "That clip is gone." }); }
    res.json((await f(req.body, job)) || { ok: true });
  })));
  W("next", async () => {
    const jobs = (await all("job")).filter(j => j.state === "queued").sort((a, b) => (a.type === "one" ? 0 : 1) - (b.type === "one" ? 0 : 1) || a.created.localeCompare(b.created));
    for (const j of jobs) {
      const batch = await get("batch", j.batch), cs = (await all("clip")).filter(c => c.batch === j.batch && (j.type === "one" ? c.id === j.clip : !["done", "failed"].includes(c.state))).sort((a, b) => a.id.localeCompare(b.id));
      if (!batch || !cs.length) { await del("job", j.id); if (batch) await checkDone(j.batch); continue; }
      let clips, scr;
      try { clips = await Promise.all(cs.map(async c => ({ id: c.id, ext: (c.file.match(VIDEO) || [".mp4"])[0].toLowerCase(), src: await srcOf(c.src), ...(j.replan ? { replan: j.replan } : c.base ? { plan: applyRows(c.base, c.rows || []) } : {}) }))); scr = j.type === "one" && !j.replan ? [] : await getScripts(batch); }
      catch (e) { console.error("auto job:", e.message); wakeErr = e.say || "Couldn't prepare the clips."; continue; }
      await put("job", j.id, { ...j, state: "running", beat: Date.now(), tries: j.tries + 1 });
      return { job: { id: j.id, type: j.type, clips, scripts: scr } };
    }
    return { job: null };
  });
  W("beat", async () => {});
  W("heard", async b => { await edit("clip", b.clip, c => { if (c.state === "waiting") c.state = "heard"; }); });
  W("planned", async b => {
    const { plan } = b, c0 = await get("clip", b.clip), name = c0.name && c0.code === b.code ? c0.name : await takeName(b.code, b.clip); delete plan.raw;
    await edit("clip", b.clip, c => { Object.assign(c, { state: "planned", code: b.code, name, base: plan, rows: b.rows, issues: b.issues, fixed: b.fixed, lang: b.lang, length: b.length, error: "" }); });
  });
  W("upload", async b => {
    const c = await get("clip", b.clip), d = new Date(), dir = `u/${d.getUTCFullYear()}/${String(d.getUTCMonth() + 1).padStart(2, "0")}/${nid()}`, out = {};
    for (const [k, ext, type] of [["video", ".mp4", "video/mp4"], ["still", ".jpg", "image/jpeg"]]) {
      const key = `${dir}/${safeName(c.name)}${ext}`; out[k] = { key, url: await getSignedUrl(r2, new PutObjectCommand({ Bucket: BUCKET, Key: key, ContentType: type }), { expiresIn: 3 * 3600 }) };
      await (await db()).query("INSERT INTO files (key, name, size, type, by_user, created) VALUES ($1,$2,$3,$4,$5,$6)", [key, c.name + ext, k === "video" ? Number(b.size) || 0 : 0, type, "auto", d.toISOString()]);
    }
    return out;
  });
  W("done", async (b, job) => {
    const old = await get("clip", b.clip);
    const c = await edit("clip", b.clip, c => { Object.assign(c, { state: "done", video: b.video, still: b.still, length: b.length, after: b.issues, error: "", version: (c.version || 0) + 1 }); if (b.start && c.base) c.base.start = b.start; if (job.type === "one") { c.pick = null; c.refixed = true; } });
    if (c.doc) { const v = await getDoc("videos", c.doc); if (v) await putDoc("videos", c.doc, { ...v, name: c.name, link: `${await appUrl()}/f/${c.video}`, version: (v.version || 1) + 1, history: [...(v.history || []), { at: now(), by: "marcel", kind: "review", title: "Fixed on the Auto edit page" }] }); }
    for (const k of [old.video, old.still]) if (k && k !== b.video && k !== b.still) dropFile(k);
    await checkDone(c.batch);
  });
  W("failed", async b => { const c = await edit("clip", b.clip, c => { if (c.video) { c.state = "done"; c.after = [{ kind: "check", tag: "Not changed", why: (b.error || "The fix didn't work.") + " This is still the version from before." }]; }
      else Object.assign(c, { state: "failed", noscript: !!b.noscript, heard: b.heard || "", error: b.error || "" }); }); await checkDone(c.batch); });
  W("noscripts", async (b, job) => { await del("job", b.job); await edit("batch", job.batch, x => { x.state = "stopped"; x.error = "I couldn't find any scripts. Connect them first, then press Try again."; }); await stuck(job.batch); });
  W("end", async (b, job) => { await del("job", b.job); await checkDone(job.batch); });
  W("crashed", async (b, job) => { console.error("editing server:", b.error); await again(b.job, job); });
  async function again(id, job) {
    if (job.tries < 3) return put("job", id, { ...job, state: "queued" });
    await del("job", id);
    if (job.type === "one") return void await edit("clip", job.clip, c => { if (c.video) { c.state = "done"; c.after = [{ kind: "check", tag: "Not changed", why: "The fix didn't work. This is still the version from before." }]; } else { c.state = "failed"; c.error = "This video couldn't be made."; } });
    await edit("batch", job.batch, x => { x.state = "stopped"; x.error = "The editing stopped three times. Press Try again, or ask Claude to look at it."; }); await stuck(job.batch);
  }
  async function stuck(bid) { const b = await get("batch", bid); try { await sendPush("Auto edit needs you", `${b.label} · ${b.error}`, "/auto"); } catch (e) {} }
  const dropFile = async k => { try { await r2.send(new DeleteObjectCommand({ Bucket: BUCKET, Key: k })); await (await db()).query("DELETE FROM files WHERE key = $1", [k]); } catch (e) { console.error("delete:", e.message); } };

  // ---------- every minute: look in Drive, restart what got stuck ----------
  let busy = false, lastLook = 0;
  async function tick() {
    if (busy) return; busy = true;
    try {
      if (Date.now() - lastLook >= POLL) { lastLook = Date.now(); await inTurn(look); }
      await inTurn(async () => { for (const j of await all("job")) if (j.state === "running" && Date.now() - (j.beat || 0) > STALE) await again(j.id, j); });
      if ((await all("job")).some(j => j.state === "queued") && Date.now() - lastWake > MIN * .9) await wake();
    } catch (e) { console.error("auto tick:", e.message); } finally { busy = false; }
  }
  setInterval(tick, Math.min(MIN, POLL)).unref(); setTimeout(tick, 3000).unref();
  let host = ""; const appUrl = async () => host || process.env.APP_URL || ((await get("cfg", "url")) || {}).url || "";
  app.use("/api/auto", (req, res, next) => { const h = req.get("host") || "", u = (/^(localhost|127\.)/.test(h) ? "http://" : "https://") + h; if (!req.path.startsWith("/worker/") && h && u !== host) { host = u; put("cfg", "url", { url: u }).catch(() => {}); } next(); });

  // ---------- the page (it holds nothing private itself; all its data needs Marcel's login) ----------
  app.get("/auto", (req, res) => { res.set("Cache-Control", "no-cache"); res.sendFile(path.join(__dirname, "public", "auto.html")); });
  const view = (c, cs) => {
    const iss = issuesOf(c), others = cs.filter(x => x !== c && x.code && x.code === c.code && x.state === "done"), take = n => { const m = String(n || "").match(/_V(\d+)$/); return m ? Number(m[1]) : 1; };
    let why = iss.map(i => i.why).join(" ");
    const full = iss.some(i => i.kind === "missing") && others.find(o => !issuesOf(o).some(i => i.kind === "missing"));
    if (full) why += ` Take ${take(full.name)} is complete.`;
    return { id: c.id, name: c.name || "", code: c.code || "", file: c.file, state: c.state, take: take(c.name), takes: others.length + 1, length: c.length || 0, video: c.video ? "/f/" + c.video : "", still: c.still ? "/f/" + c.still : "",
      pick: c.pick || "", card: isOpenCard(c) || !!c.refixed, kind: c.state === "failed" ? (c.noscript ? "noscript" : "failed") : (iss[0] || {}).kind || (c.refixed ? "fixed" : ""), tag: c.state === "failed" ? (c.noscript ? "No script found" : "Couldn't edit this one") : (iss[0] || {}).tag || (c.refixed ? "Fixed" : ""),
      why: c.state === "failed" ? (c.noscript ? `I heard: "${(c.heard || "").slice(0, 120)}". Type the air code to edit it.` : c.error) : why || (c.refixed ? `${c.length} seconds after your fix.` : ""), fixed: c.fixed || [], sent: !!c.doc };
  };
  app.get("/api/auto", owner, wrap(async (req, res) => {
    const cs = await all("clip"), bs = (await all("batch")).filter(b => !b.hidden).sort((a, b) => b.created.localeCompare(a.created)).slice(0, 8), jobs = await all("job"), k = await get("cfg", "drive"), s = await scripts();
    res.json({ test: !!process.env.TEST_MODE, drive: { connected: !!k, email: k ? k.email : "", at: drive.at, error: drive.error, home: drive.home, folders: drive.folders }, scripts: { from: s.from, count: s.count || 0, error: s.error || "" },
      server: { ok: !!(process.env.AUTOEDIT_URL && process.env.AUTOEDIT_TOKEN), error: jobs.some(j => j.state === "queued") ? wakeErr : "" },
      batches: bs.map(b => { const l = cs.filter(c => c.batch === b.id).sort((x, y) => x.id.localeCompare(y.id)); return { id: b.id, name: b.name, label: b.label, state: b.state, error: b.error || "", created: b.created, share: b.share || "", running: jobs.some(j => j.batch === b.id && j.state === "running"), clips: l.map(c => view(c, l)) }; }) });
  }));
  app.post("/api/auto/drive", owner, wrap(async (req, res) => {
    let k; try { k = JSON.parse(String(req.body.key || "")); } catch (e) { no("That isn't the key file. It's the .json file Google downloaded for you."); }
    if (k.type !== "service_account" || !k.client_email || !/PRIVATE KEY/.test(k.private_key || "")) no("That isn't the right key file. It has to be the JSON key of the service account.");
    await inTurn(async () => { const old = await get("cfg", "drive"); await put("cfg", "drive", { email: k.client_email, key: k.private_key, connected: old ? old.connected : now() }); tok = null;
      try { await gToken(); } catch (e) { if (old) await put("cfg", "drive", old); else await del("cfg", "drive"); throw e; } await look(); });
    res.json({ ok: true });
  }));
  app.post("/api/auto/drive/look", owner, wrap(async (req, res) => { await inTurn(look); res.json({ ok: true }); }));
  app.post("/api/auto/drive/off", owner, wrap(async (req, res) => { await inTurn(() => del("cfg", "drive")); tok = null; drive = { at: 0, error: "", home: "", folders: [] }; res.json({ ok: true }); }));
  app.post("/api/auto/scripts", owner, wrap(async (req, res) => { const link = String(req.body.link || "").trim(); if (!docUrl(link)) no("That isn't a Google Docs link."); await put("cfg", "scripts", { link }); sc = { at: 0 }; const s = await scripts(true); if (!s.from) no(s.error); res.json({ ok: true }); }));
  app.post("/api/auto/folder", owner, needR2, wrap(async (req, res) => { const id = await inTurn(async () => { const f = await get("folder", String(req.body.id || "")); if (!f) no("I don't see that folder anymore."); f.id = String(req.body.id); if (req.body.again) f.taken = []; return watchFolder(f, true); }); res.json({ ok: true, id }); }));

  // the upload box (backup): pieces go through the board, so nothing has to be set up in Cloudflare
  app.post("/api/auto/up/start", owner, needR2, wrap(async (req, res) => {
    const n = Number(req.body.size), name = String(req.body.name || ""); if (!VIDEO.test(name)) no("Only videos (.mp4 or .mov)."); if (!(n > 0) || n > 2 * 1024 ** 3) no("That video is too big (max 2 GB).");
    const key = `auto-raw/${nid()}/${safeName(name)}`, up = await r2.send(new CreateMultipartUploadCommand({ Bucket: BUCKET, Key: key, ContentType: "video/mp4" })); res.json({ key, uploadId: up.UploadId, part: 8 * 1024 * 1024 });
  }));
  const okKey = k => { if (!/^auto-raw\/[a-f0-9]{16}\/[^/]+$/.test(String(k))) no("Bad file."); return String(k); };
  app.put("/api/auto/up/part", owner, needR2, express.raw({ type: () => true, limit: "9mb" }), wrap(async (req, res) => {
    const r = await r2.send(new UploadPartCommand({ Bucket: BUCKET, Key: okKey(req.query.key), UploadId: String(req.query.uploadId), PartNumber: Number(req.query.n), Body: req.body })); res.json({ etag: r.ETag });
  }));
  app.post("/api/auto/up/end", owner, needR2, wrap(async (req, res) => {
    const Key = okKey(req.body.key), UploadId = String(req.body.uploadId);
    if (req.body.abort) await r2.send(new AbortMultipartUploadCommand({ Bucket: BUCKET, Key, UploadId })).catch(() => {});
    else await r2.send(new CompleteMultipartUploadCommand({ Bucket: BUCKET, Key, UploadId, MultipartUpload: { Parts: (req.body.parts || []).map(p => ({ PartNumber: p.n, ETag: p.etag })).sort((a, b) => a.PartNumber - b.PartNumber) } }));
    res.json({ ok: true });
  }));
  app.post("/api/auto/batch", owner, needR2, wrap(async (req, res) => {
    const l = (req.body.files || []).slice(0, 80); if (!l.length) no("Add your raw clips first.");
    const id = await inTurn(() => newBatch(String(req.body.name || "").slice(0, 80) || `Airlearn Raw (${label("")})`, l.map(f => ({ file: String(f.name).slice(0, 160), src: { kind: "r2", key: okKey(f.key), size: Number(f.size) } })))); res.json({ ok: true, id });
  }));
  app.post("/api/auto/batch/:id/:what", owner, wrap((req, res) => inTurn(async () => {
    const id = req.params.id, b = await get("batch", id), what = req.params.what; if (!b) no("That batch is gone.");
    const cs = (await all("clip")).filter(c => c.batch === id);
    if (what === "again") {
      for (const c of cs.filter(c => c.state === "failed" && !c.noscript)) await put("clip", c.id, { ...c, state: c.base ? "planned" : "waiting", error: "" });
      await put("batch", id, { ...b, state: "editing", error: "" }); if (!(await all("job")).some(j => j.batch === id && j.type === "batch")) await put("job", nid(), { type: "batch", batch: id, state: "queued", created: now(), tries: 0 }); wake();
    } else if (what === "allgood") { for (const c of cs) if (c.state === "done" && !c.pick && !isOpenCard(c) && !c.refixed) await put("clip", c.id, { ...c, pick: "ok" }); }
    else if (what === "cancel") {
      // stops it, takes it off the page and frees the names; the clips in Google Drive are never touched
      if (b.share || cs.some(c => c.doc)) no("This batch is already with your campaign manager.");
      for (const j of await all("job")) if (j.batch === id) await del("job", j.id);
      const ids = new Set(cs.map(c => c.src && c.src.kind === "drive" && c.src.id).filter(Boolean));
      for (const c of cs) await put("clip", c.id, { ...c, cancelled: now() });
      for (const f of await all("folder")) if (!f.auto && f.taken.some(x => ids.has(x))) await put("folder", f.id, { ...f, taken: f.taken.filter(x => !ids.has(x)) });
      await put("batch", id, { ...b, state: "cancelled", hidden: true }); drive.folders = drive.folders.map(f => ({ ...f, started: f.auto ? f.started : 0 })); lastLook = 0;
    }
    else if (what === "send") {
      if (cs.some(c => !c.pick && c.state === "done" || c.state === "failed" && !c.pick || !["done", "failed"].includes(c.state))) no("Check every video first.");
      const ok = cs.filter(c => c.pick === "ok" && c.video).sort((x, y) => x.name.localeCompare(y.name, "en", { numeric: true })); if (!ok.length) no("There are no approved videos in this batch.");
      const camp = (await (await db()).query("SELECT id, data FROM docs WHERE coll = 'campaigns' AND deleted = FALSE")).rows.find(r => /^airlearn/i.test(JSON.parse(r.data).name || "")), base = await appUrl(), ids = [];
      for (const c of ok) {
        const doc = c.doc || nid(), have = c.doc && await getDoc("videos", doc);
        if (!have) await putDoc("videos", doc, { auto: true, autoClip: c.id, campaign: camp ? camp.id : "airlearn", name: c.name, batch: b.label, format: "Auto edit", status: "coach", version: 1, round: 0, link: `${base}/f/${c.video}`, created: now(), sentAt: now(), approvedAt: now(), due: new Date(Date.now() + 864e5).toISOString(), history: [{ at: now(), by: "marcel", kind: "approved", title: "Auto edit, approved by Marcel" }] });
        await put("clip", c.id, { ...c, doc }); ids.push(doc);
      }
      const share = b.share || crypto.randomBytes(16).toString("hex"); await putDoc("shares", share, { auto: true, videos: ids, title: `Airlearn · ${b.label}`, created: now() });
      await put("batch", id, { ...b, state: "sent", share, sent: b.sent || now() }); return res.json({ ok: true, link: `${base}/s/${share}` });
    } else no("Unknown.");
    res.json({ ok: true });
  })));
  app.get("/api/auto/clip/:id", owner, wrap(async (req, res) => { const c = await get("clip", req.params.id); if (!c) no("That video is gone."); c.id = req.params.id; res.json({ ...view(c, [c]), rows: c.rows || [] }); }));
  app.post("/api/auto/clip/:id/pick", owner, wrap((req, res) => inTurn(async () => {
    const p = req.body.pick; if (!["ok", "skip", ""].includes(p)) no("Unknown."); const c = await get("clip", req.params.id); if (!c) no("That video is gone.");
    if (p === "ok" && !c.video) no("There is no video yet."); if (c.doc) no("This one is already with your campaign manager."); await put("clip", req.params.id, { ...c, pick: p || null }); res.json({ ok: true });
  })));
  app.post("/api/auto/clip/:id/fix", owner, wrap((req, res) => inTurn(async () => {
    const id = req.params.id, c = await get("clip", id); if (!c) no("That video is gone."); c.id = id;
    if ((await all("job")).some(j => j.clip === id)) no("This one is already being edited again.");
    const m = String(req.body.code || "").trim().match(/^(?:air)?\s*(\d{3,8})(?:[_ ]?v(\d+))?$/i); if (!m) no("Type the air code like air60009.");
    const code = "air" + m[1], moved = code !== c.code, rows = (req.body.rows || []).slice(0, 400).map((r, i) => ({ ...(c.rows || [])[i], text: String(r.text || "").slice(0, 120), en: String(r.en || "").slice(0, 160), cut: !!r.cut }));
    if (!c.base || moved) { if (c.base && req.body.keep) { c.code = code; c.name = await takeName(code, id); c.issues = (c.issues || []).filter(i => !["hook", "code"].includes(i.kind)); }
      else { await put("clip", id, { ...c, state: "again" }); await reopen(c); await rebuild(c, { replan: code }); return res.json({ ok: true }); } }
    if (rows.length !== c.base.caps.length) no("Open this video again, it changed in the meantime."); if (rows.every(r => r.cut)) no("Keep at least one line.");
    c.rows = rows; c.issues = []; await put("clip", id, { ...c, state: "again" }); await reopen(c); await rebuild(c); res.json({ ok: true });
  })));
  async function reopen(c) { const b = await get("batch", c.batch); if (b.state === "ready" || b.state === "stopped") await put("batch", c.batch, { ...b, state: "ready" }); }

  // raw clips from the upload box are deleted two weeks after their batch was made
  setInterval(() => inTurn(async () => { for (const c of await all("clip")) if (c.cancelled && Date.now() - new Date(c.cancelled) > 7 * 864e5) { for (const k of [c.video, c.still, c.src && c.src.kind === "r2" && !c.src.gone && c.src.key]) if (k) await dropFile(k); await del("clip", c.id); } }).catch(() => {}), 6 * 3600e3).unref();
  setInterval(() => inTurn(async () => { for (const c of await all("clip")) if (c.src && c.src.kind === "r2" && !c.src.gone && Date.now() - new Date(c.created) > 14 * 864e5) { await dropFile(c.src.key); await put("clip", c.id, { ...c, src: { ...c.src, gone: true } }); } }).catch(() => {}), 6 * 3600e3).unref();
};
