// Variables used by Scriptable.
// These must be at the very top of the file. Do not edit.
// icon-color: deep-gray; icon-glyph: tachometer-alt;
//
// Biz Usage: live Sarvam AI credit gauge for BizDocs Sentinel.
//
// Setup: run this script once inside the Scriptable app. It asks for the
// endpoint URL and the access token (from `sentinel-usage token` on the server)
// and keeps them in the iOS Keychain, not in this file. Then add a Scriptable
// widget (small or medium) to the home screen and choose "Biz Usage".
// Run it in the app again any time to see details, or to change the settings.
//
// Every figure is an ESTIMATE metered on the server (Sarvam has no balance API).
// A balance that Sarvam itself showed appears separately as "Sarvam showed ₹…", with its date.
// The widget always says when data is cached, outdated or the bot is offline.

const KEY_URL = "bizusage.url"
const KEY_TOKEN = "bizusage.token"
const PROVIDER = "sarvam"
const REFRESH_MIN = 15          // iOS decides the exact moment; this is the earliest
const STALE_CACHE_MIN = 60      // cached data older than this is flagged as outdated
const SYNC_REMINDER_DAYS = 30   // suggest re-syncing with the Sarvam dashboard

// ---------- palette (premium dark) ----------
const C = {
  bgTop: new Color("#15171C"),
  bgBottom: new Color("#0A0B0E"),
  track: new Color("#262A33"),
  tick: new Color("#3A3F4B"),
  text: new Color("#F2F4F8"),
  sub: new Color("#8A92A3"),
  faint: new Color("#5A6170"),
  green: new Color("#34D399"),
  amber: new Color("#FBBF24"),
  red: new Color("#F87171"),
  needle: new Color("#F2F4F8"),
  hub: new Color("#0A0B0E"),
  accent: new Color("#7C9CFF"),
}

// ---------- settings ----------
function getSetting(k) { return Keychain.contains(k) ? Keychain.get(k) : null }

async function askSettings(title) {
  const a = new Alert()
  a.title = title || "Biz Usage setup"
  a.message = "Endpoint URL (ends in /v1/usage) and the access token from:\nsentinel-usage token"
  a.addTextField("https://…/v1/usage", getSetting(KEY_URL) || "")
  a.addSecureTextField("access token", "")
  a.addAction("Save")
  a.addCancelAction("Cancel")
  if (await a.presentAlert() === -1) return false
  const url = a.textFieldValue(0).replace(/^\s*URL:/i, "").trim()
  const token = a.textFieldValue(1).replace(/^\s*TOKEN:/i, "").trim()
  if (!/^https:\/\/[^\s]+\/v1\/usage$/.test(url)) { await info("The URL must start with https:// and end with /v1/usage."); return false }
  if (token.length < 32 && !getSetting(KEY_TOKEN)) { await info("That token looks too short."); return false }
  Keychain.set(KEY_URL, url)
  if (token) Keychain.set(KEY_TOKEN, token)
  return true
}

async function info(msg) { const a = new Alert(); a.message = msg; a.addAction("OK"); await a.presentAlert() }

// ---------- cache ----------
const fm = FileManager.local()
const cachePath = fm.joinPath(fm.documentsDirectory(), "biz-usage-cache.json")

function readCache() {
  try { return fm.fileExists(cachePath) ? JSON.parse(fm.readString(cachePath)) : null } catch (e) { return null }
}
function writeCache(data) {
  try { fm.writeString(cachePath, JSON.stringify({ savedAt: Date.now(), data })) } catch (e) {}
}

// ---------- fetch ----------
async function load() {
  const url = getSetting(KEY_URL), token = getSetting(KEY_TOKEN)
  if (!url || !token) return { state: "setup" }
  const req = new Request(url)
  req.headers = { Authorization: "Bearer " + token, Accept: "application/json" }
  req.timeoutInterval = 12
  let body
  try { body = await req.loadString() } catch (e) { return fromCache("No connection. Is Tailscale on?") }
  const code = req.response ? req.response.statusCode : 0
  if (code !== 200)
    return fromCache(code === 401 ? "Token rejected" : code === 429 ? "Too many attempts" : "Server error " + code, code === 401)
  let data
  try { data = JSON.parse(body) } catch (e) { return fromCache("Unexpected answer from server") }
  if (!data.providers || !data.providers[PROVIDER]) return fromCache("No Sarvam data on server")
  writeCache(data)
  return { state: data.stale ? "bot-offline" : "live", data, at: Date.now() }
}

function fromCache(reason, authError = false) {
  const c = readCache()
  if (!c) return { state: "error", reason, authError }
  return { state: "cached", data: c.data, at: c.savedAt, reason, authError }
}

// ---------- formatting ----------
function money(v, cur) {
  const sym = cur === "INR" ? "₹" : (cur === "USD" ? "$" : cur + " ")
  if (v === null || v === undefined || isNaN(v)) return sym + "–"
  if (v === 0) return sym + "0.00"
  if (Math.abs(v) < 0.01) return sym + v.toFixed(4)        // tiny Sarvam amounts stay visible
  return sym + v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}
function duration(sec) {
  if (sec === null || sec === undefined || isNaN(sec)) return "–"   // server not updated yet: never show a false 0
  sec = Math.round(sec)
  if (sec < 60) return sec + "s"
  const m = Math.floor(sec / 60), s = sec % 60
  if (m < 60) return m + "m " + s + "s"
  return Math.floor(m / 60) + "h " + (m % 60) + "m"
}
function hhmm(ms) {
  const d = new Date(ms), df = new DateFormatter()
  df.dateFormat = (new Date().toDateString() === d.toDateString()) ? "HH:mm" : "d MMM HH:mm"
  return df.string(d)
}
function day(iso) { const df = new DateFormatter(); df.dateFormat = "d MMM"; return df.string(new Date(Date.parse(iso))) }
// What Sarvam's own dashboard last showed, as opposed to the running estimate.
function reported(c, cur, long) {
  const r = c.provider_reported
  if (!r) return long ? "never read" : "Sarvam balance not read yet"
  return (long ? "" : "Sarvam showed ") + money(r.balance, cur) + (long ? " · " : ", ") + (long ? hhmm(Date.parse(r.at)) : day(r.at))
}
function zoneColor(pct) { return pct >= 85 ? C.red : pct >= 60 ? C.amber : C.green }

// ---------- gauge ----------
function lerpColor(a, b, t) {
  const h = x => Math.round(x * 255).toString(16).padStart(2, "0")
  return new Color("#" + h(a.red + (b.red - a.red) * t) + h(a.green + (b.green - a.green) * t) + h(a.blue + (b.blue - a.blue) * t))
}
function gradientAt(t) { return t < 0.6 ? lerpColor(C.green, C.amber, t / 0.6) : lerpColor(C.amber, C.red, (t - 0.6) / 0.4) }

function arc(ctx, cx, cy, r, a0, a1, width, color) {
  const p = new Path(), steps = Math.max(2, Math.ceil(Math.abs(a1 - a0) / 0.03))
  for (let i = 0; i <= steps; i++) {
    const a = a0 + (a1 - a0) * i / steps, pt = new Point(cx + r * Math.cos(a), cy + r * Math.sin(a))
    i === 0 ? p.move(pt) : p.addLine(pt)
  }
  ctx.addPath(p); ctx.setStrokeColor(color); ctx.setLineWidth(width); ctx.strokePath()
}
function dot(ctx, x, y, d, color) { ctx.setFillColor(color); ctx.fillEllipse(new Rect(x - d / 2, y - d / 2, d, d)) }

// Speedometer: 240° sweep, 0–100 % of credit used, gradient zones, ticks, needle.
function drawGauge(pct, dim, size) {
  const S = size, ctx = new DrawContext()
  ctx.size = new Size(S, S * 0.82); ctx.opaque = false; ctx.respectScreenScale = true
  const cx = S / 2, cy = S * 0.5, r = S * 0.40, w = S * 0.075
  const start = Math.PI * 5 / 6, sweep = Math.PI * 4 / 3            // 150° → 390°
  const t = Math.max(0, Math.min(1, (pct || 0) / 100))

  arc(ctx, cx, cy, r, start, start + sweep, w, C.track)              // track
  dot(ctx, cx + r * Math.cos(start), cy + r * Math.sin(start), w, C.track)
  dot(ctx, cx + r * Math.cos(start + sweep), cy + r * Math.sin(start + sweep), w, C.track)

  const segs = 48                                                     // gradient fill up to the value
  const shown = Math.max(t, 0.006)                                    // always show a sliver at 0 %
  for (let i = 0; i < segs; i++) {
    const s0 = i / segs, s1 = (i + 1) / segs
    if (s0 >= shown) break
    const col = dim ? C.faint : gradientAt(s0)
    arc(ctx, cx, cy, r, start + sweep * s0, start + sweep * Math.min(s1, shown) + 0.004, w, col)
  }
  dot(ctx, cx + r * Math.cos(start), cy + r * Math.sin(start), w, dim ? C.faint : C.green)

  for (let i = 0; i <= 10; i++) {                                     // ticks every 10 %
    const a = start + sweep * i / 10, major = i % 5 === 0
    const r1 = r - w * 0.95, r2 = r1 - (major ? S * 0.06 : S * 0.035)
    const p = new Path()
    p.move(new Point(cx + r1 * Math.cos(a), cy + r1 * Math.sin(a)))
    p.addLine(new Point(cx + r2 * Math.cos(a), cy + r2 * Math.sin(a)))
    ctx.addPath(p); ctx.setStrokeColor(major ? C.sub : C.tick); ctx.setLineWidth(major ? 2 : 1.2); ctx.strokePath()
  }

  const na = start + sweep * t, nl = r - w * 1.6                      // needle
  const tip = new Point(cx + nl * Math.cos(na), cy + nl * Math.sin(na))
  const bw = S * 0.022, b1 = new Point(cx + bw * Math.cos(na + Math.PI / 2), cy + bw * Math.sin(na + Math.PI / 2))
  const b2 = new Point(cx + bw * Math.cos(na - Math.PI / 2), cy + bw * Math.sin(na - Math.PI / 2))
  const np = new Path(); np.addLines([b1, tip, b2]); np.closeSubpath()
  ctx.addPath(np); ctx.setFillColor(dim ? C.sub : C.needle); ctx.fillPath()
  dot(ctx, cx, cy, S * 0.085, dim ? C.sub : C.needle)
  dot(ctx, cx, cy, S * 0.045, C.hub)

  ctx.setTextAlignedCenter()                                          // % used under the hub
  ctx.setFont(Font.boldRoundedSystemFont(S * 0.11)); ctx.setTextColor(dim ? C.sub : C.text)
  const label = pct === null || pct === undefined ? "–" : (pct < 1 ? pct.toFixed(2) : pct < 10 ? pct.toFixed(1) : Math.round(pct)) + "%"
  ctx.drawTextInRect(label, new Rect(0, cy + S * 0.10, S, S * 0.14))
  ctx.setFont(Font.mediumSystemFont(S * 0.06)); ctx.setTextColor(C.faint)
  ctx.drawTextInRect("USED", new Rect(0, cy + S * 0.23, S, S * 0.08))
  return ctx.getImage()
}

// ---------- status line ----------
function status(res) {
  const p = res.data && res.data.providers[PROVIDER]
  const c = p && p.credit
  if (res.state === "cached") {
    const old = Date.now() - res.at > STALE_CACHE_MIN * 60000
    return { text: (res.authError ? "TOKEN REJECTED" : /^No conn/.test(res.reason) ? "OFFLINE" : "SERVER PROBLEM") + " · last " + hhmm(res.at), color: old || res.authError ? C.red : C.amber }
  }
  if (res.state === "bot-offline") return { text: "BOT OFFLINE · may be old", color: C.red }
  if (c && c.basis === "initial") return { text: "ESTIMATE · not yet synced", color: C.amber }
  if (c && c.basis_at && Date.now() - Date.parse(c.basis_at) > SYNC_REMINDER_DAYS * 86400000)
    return { text: "ESTIMATE · sync dashboard", color: C.amber }
  return { text: "LIVE · estimated", color: C.green }
}

// ---------- widget ----------
function baseWidget() {
  const w = new ListWidget()
  const g = new LinearGradient(); g.colors = [C.bgTop, C.bgBottom]; g.locations = [0, 1]
  w.backgroundGradient = g
  w.refreshAfterDate = new Date(Date.now() + REFRESH_MIN * 60000)
  return w
}
function txt(stack, s, font, color, opts = {}) {
  const t = stack.addText(s); t.font = font; t.textColor = color
  t.lineLimit = 1; t.minimumScaleFactor = opts.min || 0.6
  if (opts.center) t.centerAlignText()
  return t
}

function messageWidget(title, body) {
  const w = baseWidget(); w.setPadding(14, 14, 14, 14)
  txt(w, "BIZ USAGE", Font.semiboldSystemFont(10), C.sub)
  w.addSpacer(6)
  txt(w, title, Font.boldSystemFont(15), C.text)
  w.addSpacer(4)
  const b = w.addText(body); b.font = Font.systemFont(11); b.textColor = C.sub
  w.addSpacer()
  return w
}

function buildWidget(res, family) {
  if (res.state === "setup") return messageWidget("Setup needed", "Open Scriptable and run Biz Usage once to enter the URL and token.")
  if (res.state === "error")
    return messageWidget(res.authError ? "Token rejected" : "Can't reach server",
      res.authError ? "Run the script in Scriptable to enter the new token." : res.reason.replace(/([^?.])$/, "$1.") + " Will retry automatically.")

  const d = res.data, p = d.providers[PROVIDER], c = p.credit || {}, cur = p.currency
  const dim = res.state !== "live"
  const st = status(res)
  const pct = c.percent_used
  const w = baseWidget()

  if (family === "small") {
    w.setPadding(10, 10, 10, 10)
    const head = w.addStack(); head.centerAlignContent()
    txt(head, "BIZ USAGE", Font.semiboldSystemFont(9), C.sub)
    head.addSpacer()
    txt(head, "SARVAM", Font.semiboldSystemFont(9), C.faint)
    const gs = w.addStack(); gs.addSpacer()
    const img = gs.addImage(drawGauge(pct, dim, 220)); img.imageSize = new Size(108, 89)
    gs.addSpacer()
    const row = w.addStack(); row.addSpacer()
    txt(row, money(c.remaining, cur), Font.boldRoundedSystemFont(17), dim ? C.sub : zoneColor(pct || 0), { center: true })
    row.addSpacer()
    const sub = w.addStack(); sub.addSpacer()
    txt(sub, "left · today " + duration(p.today_audio_seconds) + " · all " + duration(p.audio_seconds), Font.mediumSystemFont(9), C.sub, { center: true })
    sub.addSpacer()
    w.addSpacer(3)
    const sr = w.addStack(); sr.addSpacer()
    txt(sr, st.text + (res.state === "cached" ? "" : " · " + hhmm(res.at)), Font.semiboldSystemFont(8), st.color, { center: true, min: 0.5 })
    sr.addSpacer()
    return w
  }

  // medium (and large): gauge left, figures right
  w.setPadding(12, 14, 12, 14)
  const head = w.addStack(); head.centerAlignContent()
  txt(head, "BIZ USAGE", Font.semiboldSystemFont(10), C.sub)
  head.addSpacer(6)
  txt(head, "· SARVAM AI", Font.semiboldSystemFont(10), C.faint)
  head.addSpacer()
  txt(head, "●", Font.systemFont(8), st.color)
  head.addSpacer(3)
  txt(head, st.text, Font.semiboldSystemFont(9), st.color, { min: 0.5 })
  w.addSpacer(4)

  const body = w.addStack(); body.centerAlignContent()
  const img = body.addImage(drawGauge(pct, dim, 260)); img.imageSize = new Size(126, 103)
  body.addSpacer(12)

  const col = body.addStack(); col.layoutVertically()
  txt(col, "REMAINING (EST.)", Font.semiboldSystemFont(9), C.faint)
  txt(col, money(c.remaining, cur), Font.boldRoundedSystemFont(26), dim ? C.sub : zoneColor(pct || 0))
  txt(col, reported(c, cur), Font.mediumSystemFont(10), C.sub)
  col.addSpacer(6)
  const grid = [
    ["Used", money(c.consumed, cur) + " of " + money(c.total ?? c.initial, cur)],
    ["Today", duration(p.today_audio_seconds)],
    ["All time", duration(p.audio_seconds)],
  ]
  for (const [k, v] of grid) {
    const r = col.addStack(); r.centerAlignContent()
    txt(r, k, Font.mediumSystemFont(10), C.faint); r.addSpacer(); txt(r, v, Font.semiboldMonospacedSystemFont(10), C.text)
  }
  w.addSpacer()
  const foot = w.addStack()
  const updated = "Last refresh " + hhmm(res.at)
  txt(foot, updated, Font.mediumSystemFont(8), C.faint)
  foot.addSpacer()
  if (p.last_usage_at) txt(foot, "Last voice note " + hhmm(Date.parse(p.last_usage_at)), Font.mediumSystemFont(8), C.faint)
  return w
}

// ---------- in-app details ----------
async function showDetails(res) {
  const t = new UITable(); t.showSeparators = true
  const add = (k, v, color) => {
    const r = new UIRow(); const a = r.addText(k); a.widthWeight = 55
    const b = r.addText(String(v)); b.rightAligned(); b.widthWeight = 45
    if (color) b.titleColor = color
    t.addRow(r)
  }
  const h = new UIRow(); h.isHeader = true; h.addText("Biz Usage · Sarvam AI"); t.addRow(h)
  if (res.data) {
    const p = res.data.providers[PROVIDER], c = p.credit || {}, cur = p.currency, st = status(res)
    add("Status", st.text, st.color)
    if (res.reason) add("Problem", res.reason, C.red)
    add("Remaining (estimated)", money(c.remaining, cur))
    add("Credit used", money(c.consumed, cur) + " of " + money(c.total ?? c.initial, cur) + " (" + (c.percent_used ?? "–") + "%)")
    add("Sarvam's own figure", reported(c, cur, true))
    add("Today's spend", money(p.today_spend, cur) + " · " + p.today_requests + " req")
    add("Metered total", money(p.metered_spend, cur) + " · " + p.requests + " req")
    add("Transcribed today", duration(p.today_audio_seconds))
    add("Transcribed in total", duration(p.audio_seconds))
    add("Balance based on", c.basis === "dashboard" ? "dashboard " + hhmm(Date.parse(c.basis_at)) : "starting credit")
    add("Bot heartbeat", res.data.bot.heartbeat_at ? hhmm(Date.parse(res.data.bot.heartbeat_at)) : "never")
    add("Last successful refresh", hhmm(res.at))
    for (const day of p.last_7_days || []) add("  " + day.date, money(day.spent, cur))
  } else {
    add("Status", res.reason || "Not configured", C.red)
  }
  const s = new UIRow(); s.addText("⚙︎ Change URL / token"); s.onSelect = async () => { await askSettings() }; s.dismissOnSelect = true
  t.addRow(s)
  await t.present()
}

// ---------- main ----------
if (config.runsInApp && (!getSetting(KEY_URL) || !getSetting(KEY_TOKEN))) await askSettings()
let res = await load()
// A rejected token is asked for again at once, until it works or Cancel is tapped.
while (config.runsInApp && res.authError && await askSettings("Token rejected: enter the new one")) res = await load()
if (config.runsInWidget) {
  Script.setWidget(buildWidget(res, config.widgetFamily || "medium"))
} else {
  await buildWidget(res, "medium").presentMedium()
  await showDetails(res)
}
Script.complete()
