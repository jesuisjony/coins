// listing-alerts-webhook: receives Cryptocurrency Alerting / CoinSentry webhooks, stores them in D1,
// and immediately forwards real listing alerts to the Grok Bot routine webhook (same payload as forwarder.py).
// Routine URL/key and CLW keys are pushed from the box to POST /admin/config (READ token auth) and stored in D1
// AES-GCM-encrypted with the Worker secret CONFIG_ENC_KEY (generated inside Cloudflare, never exported).
// The Railway CLW service registers its own random token once (claim window) and reads them via /admin/railway-config.
// Plain vars: FORWARD_UNTIL (ISO); PAUSE_FROM / PAUSE_UNTIL (ISO) = pause window: still store + 200, never forward
// (forward_log event skip_paused). Pause/resume is purely time-based, no redeploy needed.
const REDACT = /^(authorization|proxy-authorization|cookie|set-cookie|x-api-key)$|token|secret|passw|api[-_]?key|auth/i;
const KEEP = /signature/i;
const DEDUPE_MS = 30 * 60 * 1000;
const STALE_SECS = 10 * 60;
const DROP_SECS = 6 * 3600;
const ART_OFF_MS = -3 * 3600 * 1000;

async function sha256hex(s) {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, "0")).join("");
}
function tsEqual(a, b) {
  if (a.length !== b.length) return false;
  let r = 0; for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}
const json = (o, s = 200) => new Response(JSON.stringify(o), { status: s, headers: { "content-type": "application/json" } });
const artIso = ms => new Date(ms + ART_OFF_MS).toISOString().replace("Z", "-03:00");
function pauseState(env, now = Date.now()) {
  const f = Date.parse(env.PAUSE_FROM || ""), u = Date.parse(env.PAUSE_UNTIL || "");
  return { from: env.PAUSE_FROM || null, until: env.PAUSE_UNTIL || null, active: !isNaN(f) && !isNaN(u) && now >= f && now < u };
}
const ageFrom = iso => { const t = Date.parse(iso); return isNaN(t) ? null : Math.round((Date.now() - t) / 100) / 10; };

const CONFIG_NAMES = ["ROUTINE_WEBHOOK_URL", "ROUTINE_WEBHOOK_KEY", "CLW_SPEEDTRIAL_KEY", "CLW_FREEDELAYED_KEY"];
const b64 = u8 => btoa(String.fromCharCode(...u8));
const unb64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
let _aes = null;
async function aesKey(env) {
  if (!_aes) _aes = await crypto.subtle.importKey("raw", unb64(env.CONFIG_ENC_KEY), "AES-GCM", false, ["encrypt", "decrypt"]);
  return _aes;
}
async function putCfg(env, k, v) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: new TextEncoder().encode(k) }, await aesKey(env), new TextEncoder().encode(v)));
  await env.DB.prepare("INSERT INTO secure_config (k, iv, ct, updated_ms) VALUES (?,?,?,?) ON CONFLICT(k) DO UPDATE SET iv=excluded.iv, ct=excluded.ct, updated_ms=excluded.updated_ms")
    .bind(k, b64(iv), b64(ct), Date.now()).run();
}
let _cfg = null, _cfgAt = 0;
async function getCfg(env) {
  if (_cfg && Date.now() - _cfgAt < 60000) return _cfg;
  const r = await env.DB.prepare("SELECT k, iv, ct FROM secure_config").all();
  const out = {};
  for (const row of r.results || []) {
    try {
      const pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unb64(row.iv), additionalData: new TextEncoder().encode(row.k) }, await aesKey(env), unb64(row.ct));
      out[row.k] = new TextDecoder().decode(pt);
    } catch (e) { console.error("decrypt failed for", row.k); }
  }
  _cfg = out; _cfgAt = Date.now();
  return out;
}
const meta = async (env, k) => { const r = await env.DB.prepare("SELECT v FROM meta WHERE k = ?").bind(k).first(); return r ? r.v : null; };
const setMeta = (env, k, v) => env.DB.prepare("INSERT INTO meta (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v").bind(k, String(v)).run();
async function readTokOk(request, env) {
  const auth = request.headers.get("authorization") || "";
  const tok = auth.startsWith("Bearer ") ? auth.slice(7) : "";
  return !!tok && tsEqual(await sha256hex(tok), env.READ_TOKEN_SHA256);
}

function mk(source, channel, exchange, symbols, pair, market, listing_type, announced_at, raw, extra) {
  symbols = (symbols || []).filter(s => s != null && String(s).trim()).map(s => String(s).trim().toUpperCase());
  const a = { source, channel, exchange: String(exchange || "").toLowerCase(), symbol: symbols[0] || "", symbols, pair, market,
              listing_type, announced_at, received_at_iso_ART: artIso(Date.now()), raw };
  if (extra) Object.assign(a, extra);
  a.age_sec = announced_at ? ageFrom(announced_at) : null;
  a.stale = !!(a.age_sec != null && a.age_sec > STALE_SECS);
  return a;
}

function parseCA(p, recv_ms) {
  if (!p || typeof p !== "object" || p.type !== "new_coin") return null;   // confirmation/test messages
  const url = p.trading_pair_url;
  const pair = url ? url.replace(/\/+$/, "").split("/").pop().toUpperCase() : null;
  return mk("cryptocurrencyalerting", "webhook", p.exchange, [p.currency], pair, null, p.listing_type || "listing",
            artIso(recv_ms), p, { message: p.message, blockchain: p.blockchain, contract: p.currency_address,
            trading_pair_url: url, worker_pull_lag_ms: 0 });
}

function parseCS(p, recv_ms) {
  if (!p || typeof p !== "object" || Array.isArray(p)) return null;
  const ev = String(p.event || p.type || "").toLowerCase();
  if (!ev || ev === "test" || ev.includes("delist") || !ev.includes("list")) return null;  // tests, price alerts, delistings
  const al = (p.alert && typeof p.alert === "object") ? p.alert : {};
  const d = (p.data && typeof p.data === "object") ? p.data : {};
  const g = (...ks) => { for (const k of ks) for (const s of [p, al, d]) if (s[k]) return s[k]; return null; };
  let sym = g("symbol", "ticker", "currency", "baseAsset", "base");
  let pair = g("pairs", "pair", "pairSymbol", "market");
  if (!sym && typeof pair === "string") sym = pair.replace("/", "-").split("-")[0];
  if (Array.isArray(pair)) pair = pair.map(String).join(",");
  let ann = g("detected_at", "detectedAt", "announced_at", "triggeredAt", "timestamp");
  if (typeof ann === "number") ann = artIso(ann > 1e11 ? ann : ann * 1000);
  else if (!ann) ann = artIso(recv_ms);
  const syms = Array.isArray(sym) ? sym : String(sym || "").split(",");
  return mk("coinsentry", "webhook", g("exchange", "exchangeName"), syms, pair, null, ev, ann, p,
            { trading_starts_at: g("trading_starts_at", "tradingStartsAt"), sig_valid: null });
}

async function fwdLog(env, row) {
  try {
    await env.DB.prepare("INSERT INTO forward_log (ts_ms, record_id, source, exchange, symbols, event, status, ms, resp) VALUES (?,?,?,?,?,?,?,?,?)")
      .bind(Date.now(), row.record_id ?? null, row.source || null, row.exchange || null, JSON.stringify(row.symbols || []),
            row.event, row.status ?? null, row.ms ?? null, (row.resp || "").slice(0, 300)).run();
  } catch (e) { console.error("forward_log insert failed", String(e)); }
}

// atomic claim per (source, exchange, symbol): true if not forwarded in the last 30 min
async function claim(env, k, now) {
  const r = await env.DB.prepare(
    "INSERT INTO forward_dedupe (k, ts_ms) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET ts_ms = excluded.ts_ms WHERE forward_dedupe.ts_ms < ? RETURNING k")
    .bind(k, now, now - DEDUPE_MS).first();
  return !!r;
}

async function forward(env, service, body, recv_ms, record_id) {
  let p; try { p = JSON.parse(body); } catch (e) { return; }
  const isTest = !!(p && p.__grokbot_test === true);
  let alert = service === "cryptocurrencyalerting" ? parseCA(p, recv_ms) : parseCS(p, recv_ms);
  if (!alert) return;
  if (isTest) Object.assign(alert, { test: true, note: "SYNTHETIC TEST from the Cloudflare Worker direct-forward path. Not a real listing. Do not trade." });
  const until = Date.parse(env.FORWARD_UNTIL || "");
  if (!isNaN(until) && Date.now() >= until) { await fwdLog(env, { ...alert, record_id, event: "skip_after_end" }); return; }
  if (pauseState(env).active) { await fwdLog(env, { ...alert, record_id, event: "skip_paused" }); return; }
  const cfg = await getCfg(env);
  if (!cfg.ROUTINE_WEBHOOK_URL || !cfg.ROUTINE_WEBHOOK_KEY) { await fwdLog(env, { ...alert, record_id, event: "config_missing" }); return; }
  if (alert.age_sec != null && alert.age_sec > DROP_SECS) { await fwdLog(env, { ...alert, record_id, event: "drop_old" }); return; }
  const now = Date.now();
  const syms = alert.symbols.length ? alert.symbols : [`?${alert.announced_at}`];
  const fresh = [];
  for (const s of syms) if (await claim(env, `${alert.source}|${alert.exchange}|${s}`, now)) fresh.push(s);
  if (!fresh.length) { await fwdLog(env, { ...alert, record_id, event: "dedupe_skip" }); return; }
  if (alert.symbols.length && fresh.length !== syms.length)
    alert = { ...alert, symbols: fresh, symbol: fresh[0], deduped_symbols: syms.filter(s => !fresh.includes(s)) };
  alert.forwarded_at_iso_ART = artIso(Date.now());
  alert.forwarded_by = "cloudflare-worker:listing-alerts-webhook";
  let key = String(cfg.ROUTINE_WEBHOOK_KEY).trim();
  if (/^authorization:/i.test(key)) key = key.split(":").slice(1).join(":").trim();
  if (/^bearer /i.test(key)) key = key.slice(7).trim();
  const headers = { "Content-Type": "application/json", "User-Agent": "clw-listing-forwarder/1.0 (cf-worker)",
                    "Authorization": `Bearer ${key}`, "X-Automation-Key": key };
  const payload = JSON.stringify(alert);
  for (const [attempt, backoff] of [[1, 0], [2, 2000], [3, 5000]]) {
    if (backoff) await new Promise(r => setTimeout(r, backoff));
    const t0 = Date.now(); let status = null, resp = "";
    try {
      const r = await fetch(cfg.ROUTINE_WEBHOOK_URL.trim(), { method: "POST", headers, body: payload });
      status = r.status; resp = (await r.text()).slice(0, 300);
    } catch (e) { resp = String(e).slice(0, 300); }
    const ok = status >= 200 && status < 300;
    await fwdLog(env, { ...alert, record_id, event: ok ? "forwarded" : `forward_failed_${attempt}`, status, ms: Date.now() - t0, resp });
    if (ok || [400, 401, 403, 404].includes(status)) return;
  }
}

export default {
  async fetch(request, env, ctx) {
    const recv_ms = Date.now();
    const url = new URL(request.url);
    const routes = { [env.PATH_CA]: "cryptocurrencyalerting", [env.PATH_CS]: "coinsentry" };
    const service = routes[url.pathname];

    if (service) {
      let body = "", len = 0;
      try {
        const buf = await request.arrayBuffer();
        len = buf.byteLength;
        body = new TextDecoder("utf-8", { fatal: false }).decode(buf.slice(0, 1048576));
      } catch (e) { body = ""; }
      const headers = {};
      for (const [k, v] of request.headers) headers[k] = (KEEP.test(k) || !REDACT.test(k)) ? v : "[REDACTED]";
      const cf = request.cf || {};
      const cfs = { colo: cf.colo, country: cf.country, city: cf.city, asn: cf.asn, asOrganization: cf.asOrganization,
                    httpProtocol: cf.httpProtocol, tlsVersion: cf.tlsVersion, clientTcpRtt: cf.clientTcpRtt };
      const q = Object.fromEntries(url.searchParams);
      let record_id = null;
      try {
        const r = await env.DB.prepare("INSERT INTO records (service, recv_ms, method, path, query, headers, cf, body, body_len) VALUES (?,?,?,?,?,?,?,?,?)")
          .bind(service, recv_ms, request.method, url.pathname, JSON.stringify(q), JSON.stringify(headers), JSON.stringify(cfs), body, len).run();
        record_id = r.meta && r.meta.last_row_id;
      } catch (e) {
        // still answer 200 so the sender does not disable the hook; log for wrangler tail
        console.error("d1 insert failed", String(e));
      }
      ctx.waitUntil(forward(env, service, body, recv_ms, record_id).catch(e => console.error("forward error", String(e))));
      return json({ ok: true });
    }

    if (url.pathname === "/read" && request.method === "GET") {
      const auth = request.headers.get("authorization") || "";
      const tok = auth.startsWith("Bearer ") ? auth.slice(7) : "";
      if (!tok || !tsEqual(await sha256hex(tok), env.READ_TOKEN_SHA256)) return json({ error: "unauthorized" }, 401);
      const since = parseInt(url.searchParams.get("since") || "0", 10) || 0;
      const limit = Math.min(parseInt(url.searchParams.get("limit") || "500", 10) || 500, 1000);
      const r = await env.DB.prepare("SELECT * FROM records WHERE id > ? ORDER BY id ASC LIMIT ?").bind(since, limit).all();
      return json({ now_ms: Date.now(), records: r.results });
    }
    if (url.pathname === "/admin/config" && request.method === "POST") {
      if (!(await readTokOk(request, env))) return json({ error: "unauthorized" }, 401);
      let b; try { b = await request.json(); } catch (e) { return json({ error: "bad json" }, 400); }
      const stored = [];
      for (const k of CONFIG_NAMES) if (typeof b[k] === "string" && b[k].trim()) { await putCfg(env, k, b[k].trim()); stored.push(k); }
      if (b.open_railway_claim_minutes) await setMeta(env, "railway_claim_until_ms", Date.now() + Math.min(60, +b.open_railway_claim_minutes) * 60000);
      if (b.reset_railway_token) await env.DB.prepare("DELETE FROM meta WHERE k = 'railway_token_sha256'").run();
      _cfg = null;
      const have = (await env.DB.prepare("SELECT k, updated_ms FROM secure_config").all()).results;
      return json({ stored, have, railway_claim_until_ms: +(await meta(env, "railway_claim_until_ms")) || null,
                    railway_token_registered: !!(await meta(env, "railway_token_sha256")) });
    }
    if (url.pathname === "/admin/railway-claim" && request.method === "POST") {
      let b; try { b = await request.json(); } catch (e) { return json({ error: "bad json" }, 400); }
      const tok = typeof b.token === "string" ? b.token : "";
      if (tok.length < 32) return json({ error: "bad token" }, 400);
      const h = await sha256hex(tok), cur = await meta(env, "railway_token_sha256");
      if (cur) return cur === h ? json({ ok: true, already: true }) : json({ error: "already claimed" }, 403);
      const until = +(await meta(env, "railway_claim_until_ms")) || 0;
      if (Date.now() > until) return json({ error: "claim window closed" }, 403);
      await setMeta(env, "railway_token_sha256", h);
      await setMeta(env, "railway_claim_until_ms", 0);
      return json({ ok: true });
    }
    if (url.pathname === "/admin/railway-config" && request.method === "GET") {
      const auth = request.headers.get("authorization") || "";
      const tok = auth.startsWith("Bearer ") ? auth.slice(7) : "";
      const cur = await meta(env, "railway_token_sha256");
      if (!tok || !cur || !tsEqual(await sha256hex(tok), cur)) return json({ error: "unauthorized" }, 401);
      const c = await getCfg(env);
      return json({ ...Object.fromEntries(CONFIG_NAMES.map(k => [k, c[k] || null])), FORWARD_UNTIL: env.FORWARD_UNTIL || null,
                    PAUSE_FROM: env.PAUSE_FROM || null, PAUSE_UNTIL: env.PAUSE_UNTIL || null });
    }
    if (url.pathname === "/forward-log" && request.method === "GET") {
      if (!(await readTokOk(request, env))) return json({ error: "unauthorized" }, 401);
      const r = await env.DB.prepare("SELECT * FROM forward_log ORDER BY id DESC LIMIT 50").all();
      return json({ now_ms: Date.now(), forward_until: env.FORWARD_UNTIL || null, pause: pauseState(env), rows: r.results });
    }
    return new Response("not found", { status: 404 });
  },
};
