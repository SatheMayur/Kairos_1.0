// Kairos Naukri Spy v2.0 — background service worker (MV3)
// God-mode: auto-CDP on every naukri tab + page-level fetch/XHR hooks

// Server URL is configurable — defaults to localhost for local dev,
// change to Railway URL via the extension popup after cloud deployment.
let KAIROS_BASE = "http://localhost:8000";
let UPDATE_URL  = `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/update-cookies`;
let CAPTURE_URL = `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/captured-call`;

chrome.storage.sync.get("kairosBase", r => {
  if (r.kairosBase) {
    KAIROS_BASE = r.kairosBase.replace(/\/$/, "");
    UPDATE_URL  = `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/update-cookies`;
    CAPTURE_URL = `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/captured-call`;
  }
});

chrome.storage.onChanged.addListener((changes) => {
  if (changes.kairosBase && changes.kairosBase.newValue) {
    KAIROS_BASE = changes.kairosBase.newValue.replace(/\/$/, "");
    UPDATE_URL  = `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/update-cookies`;
    CAPTURE_URL = `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/captured-call`;
    console.log("[KairosSpy] Server URL updated to:", KAIROS_BASE);
  }
});

// ── Cookie helpers ─────────────────────────────────────────────────────────────

async function getNaukriCookieString() {
  const all = await new Promise(resolve =>
    chrome.cookies.getAll({}, cookies => resolve(
      cookies.filter(c => c.domain.includes("naukri.com"))
    ))
  );
  return all.map(c => `${c.name}=${c.value}`).join("; ");
}

async function pushToKairos(cookieStr, reason) {
  if (!cookieStr || !cookieStr.includes("UNPC=")) {
    await saveState({ lastStatus: "no_auth", lastReason: reason });
    return false;
  }
  try {
    const r = await fetch(UPDATE_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cookies: cookieStr }),
    });
    const d = await r.json();
    if (r.ok) {
      await saveState({
        lastStatus: "live", lastPushTime: Date.now(), lastReason: reason,
        lastCookieLen: cookieStr.length,
        companyId: d.company_id, email: d.email,
        cookiePreview: cookieStr.slice(0, 80),
      });
      console.log("[KairosSpy] Cookies OK:", d.email, reason);
      return true;
    } else {
      await saveState({ lastStatus: "error", lastReason: reason, error: d.detail });
      return false;
    }
  } catch (e) {
    await saveState({ lastStatus: "offline", lastReason: reason, error: e.message });
    return false;
  }
}

async function tryPush(reason) {
  return pushToKairos(await getNaukriCookieString(), reason);
}

// ── Storage helpers ────────────────────────────────────────────────────────────

async function saveState(partial) {
  const cur = await getState();
  return new Promise(resolve =>
    chrome.storage.local.set({ spyState: { ...cur, ...partial } }, resolve)
  );
}
async function getState() {
  return new Promise(resolve =>
    chrome.storage.local.get("spyState", r => resolve(r.spyState || {}))
  );
}

// ── Call ring buffer (local storage) ──────────────────────────────────────────

const MAX_CALLS = 200;

async function appendCall(call) {
  const { calls = [] } = await new Promise(resolve =>
    chrome.storage.local.get("capturedCalls", r => resolve(r))
  );
  calls.push(call);
  if (calls.length > MAX_CALLS) calls.splice(0, calls.length - MAX_CALLS);
  await new Promise(resolve => chrome.storage.local.set({ capturedCalls: calls }, resolve));
  await saveState({ totalCaptured: calls.length, lastCallUrl: call.url, lastCallTs: call.timestamp });
}

async function getCalls() {
  const { calls = [] } = await new Promise(resolve =>
    chrome.storage.local.get("capturedCalls", r => resolve(r))
  );
  return calls;
}

// ── Forward captured call to Kairos ───────────────────────────────────────────

async function forwardCall(call) {
  await appendCall(call);
  try {
    await fetch(CAPTURE_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(call),
    });
  } catch (_) {}
  // Highlight contact-related calls
  const url = call.url || "";
  if (url.includes("contact") || url.includes("phone") || url.includes("email")) {
    console.log("[KairosSpy] *** CONTACT CALL ***", call.method, url);
    console.log("[KairosSpy] RequestBody:", call.postData);
    console.log("[KairosSpy] Response:", (call.responseBody || "").slice(0, 500));
    await saveState({ contactCallFound: { url, postData: call.postData, responseBody: call.responseBody, ts: call.timestamp } });
  }
}

// ── CDP auto-capture per tab ───────────────────────────────────────────────────

const attachedTabs = new Set();
const pendingRequests = {};  // requestId → { url, method, postData }

async function attachCDP(tabId) {
  if (attachedTabs.has(tabId)) return;
  try {
    await new Promise((resolve, reject) =>
      chrome.debugger.attach({ tabId }, "1.3", () =>
        chrome.runtime.lastError ? reject(chrome.runtime.lastError) : resolve()
      )
    );
    await new Promise((resolve, reject) =>
      chrome.debugger.sendCommand({ tabId }, "Network.enable", {}, () =>
        chrome.runtime.lastError ? reject(chrome.runtime.lastError) : resolve()
      )
    );
    attachedTabs.add(tabId);
    console.log("[KairosSpy] CDP attached to tab", tabId);
  } catch (e) {
    console.warn("[KairosSpy] CDP attach failed tab", tabId, e.message);
  }
}

async function detachCDP(tabId) {
  if (!attachedTabs.has(tabId)) return;
  try {
    await new Promise(resolve => chrome.debugger.detach({ tabId }, () => resolve()));
  } catch (_) {}
  attachedTabs.delete(tabId);
}

// CDP events — fires for all tabs we're attached to
chrome.debugger.onEvent.addListener(async (source, method, params) => {
  const tabId = source.tabId;
  if (!attachedTabs.has(tabId)) return;

  if (method === "Network.requestWillBeSent") {
    const { requestId, request } = params;
    const url = request.url;
    // Skip static assets
    if (/\.(js|css|png|jpg|jpeg|gif|svg|woff|woff2|ttf|ico|webp)(\?|$)/.test(url)) return;
    if (!url.includes("naukri.com")) return;

    pendingRequests[requestId] = {
      url,
      method: request.method,
      postData: request.postData || null,
      headers: request.headers,
      tabId,
    };
  }

  if (method === "Network.responseReceived") {
    const { requestId, response } = params;
    const req = pendingRequests[requestId];
    if (!req || req.tabId !== tabId) return;

    // Fetch response body async
    chrome.debugger.sendCommand({ tabId }, "Network.getResponseBody", { requestId }, async (bodyResult) => {
      // Extract key headers (bswt detection)
      const hdrs = req.headers || {};
      const bswtHeader = hdrs["x-bswt"] || hdrs["X-Bswt"] || hdrs["bswt"] || hdrs["Bswt"] ||
                         hdrs["x-bot-score"] || hdrs["bot-score-token"] || null;
      if (bswtHeader && req.url.includes("advSearch")) {
        await chrome.storage.local.set({ lastBswt: bswtHeader, lastBswtTs: Date.now() });
        console.log("[KairosSpy] CDP captured bswt header from advSearch:", bswtHeader.slice(0,40));
      }
      // For advSearch: log ALL custom headers to help identify bswt header name
      if (req.url.includes("advSearch")) {
        const customHdrs = Object.entries(hdrs).filter(([k]) => !["host","accept","content-type","content-length","origin","referer","user-agent","accept-encoding","accept-language","cache-control","pragma","sec-fetch-dest","sec-fetch-mode","sec-fetch-site","sec-ch-ua","sec-ch-ua-mobile","sec-ch-ua-platform","connection"].includes(k.toLowerCase()));
        console.log("[KairosSpy] advSearch custom headers:", JSON.stringify(customHdrs.slice(0,20)));
      }
      if (chrome.runtime.lastError) {
        await forwardCall({
          url: req.url, method: req.method, postData: req.postData,
          requestHeaders: bswtHeader ? { detected_bswt: bswtHeader } : null,
          status: response.status, responseBody: null,
          source: "cdp", timestamp: new Date().toISOString(),
        });
        delete pendingRequests[requestId];
        return;
      }
      await forwardCall({
        url: req.url, method: req.method, postData: req.postData,
        requestHeaders: bswtHeader ? { detected_bswt: bswtHeader } : null,
        status: response.status,
        responseBody: bodyResult ? (bodyResult.body || "").slice(0, 8000) : null,
        source: "cdp", timestamp: new Date().toISOString(),
      });
      delete pendingRequests[requestId];
    });
  }
});

chrome.debugger.onDetach.addListener((source, reason) => {
  const tabId = source.tabId;
  attachedTabs.delete(tabId);
  console.log("[KairosSpy] CDP detached from tab", tabId, reason);
  // Re-attach if still a naukri tab
  setTimeout(async () => {
    try {
      const tab = await new Promise(r => chrome.tabs.get(tabId, t => r(t)));
      if (tab && tab.url && tab.url.includes("naukri.com")) {
        await attachCDP(tabId);
      }
    } catch (_) {}
  }, 2000);
});

// ── Tab lifecycle — auto-attach CDP to naukri tabs ─────────────────────────────

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  if (!tab.url || !tab.url.includes("naukri.com")) return;
  if (changeInfo.status === "complete") {
    await attachCDP(tabId);
    await tryPush("tab_loaded");
  }
});

chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  try {
    const tab = await new Promise(r => chrome.tabs.get(tabId, r));
    if (tab && tab.url && tab.url.includes("naukri.com")) {
      await attachCDP(tabId);
      await tryPush("tab_activated");
    }
  } catch (_) {}
});

chrome.tabs.onRemoved.addListener((tabId) => {
  attachedTabs.delete(tabId);
  // Clean up pending requests for this tab
  for (const [reqId, req] of Object.entries(pendingRequests)) {
    if (req.tabId === tabId) delete pendingRequests[reqId];
  }
});

// ── webRequest fallback — captures POST bodies (no CDP needed) ─────────────────

chrome.webRequest.onBeforeRequest.addListener(
  details => {
    if (details.method !== "POST") return;
    const url = details.url;
    if (!url.includes("naukri.com")) return;
    if (/\.(js|css|png|jpg|jpeg|gif|svg|woff|woff2|ttf|ico|webp)(\?|$)/.test(url)) return;

    let body = null;
    try {
      const raw = details.requestBody && details.requestBody.raw;
      if (raw && raw[0] && raw[0].bytes) {
        body = new TextDecoder("utf-8").decode(new Uint8Array(raw[0].bytes));
      }
    } catch (_) {}

    // Only log — CDP will also capture this with response body
    // But if CDP is NOT attached, this is our fallback
    if (url.includes("contact") || url.includes("phone")) {
      console.log("[KairosSpy] webRequest POST (contact?):", url, body);
    }
    // Always store — in case CDP missed it
    forwardCall({
      url, method: "POST", postData: body, status: 0,
      responseBody: null, source: "webRequest",
      timestamp: new Date().toISOString(),
    });
  },
  { urls: ["*://*.naukri.com/*"] },
  ["requestBody"]
);

// Cookie interception — de-duplicated
chrome.webRequest.onSendHeaders.addListener(
  async details => {
    const cookieHeader = (details.requestHeaders || []).find(
      h => h.name.toLowerCase() === "cookie"
    );
    if (!cookieHeader || !cookieHeader.value || !cookieHeader.value.includes("UNPC=")) return;
    const state = await getState();
    const now = Date.now();
    if (
      state.cookiePreview === cookieHeader.value.slice(0, 80) &&
      state.lastPushTime && now - state.lastPushTime < 30_000
    ) return;
    await pushToKairos(cookieHeader.value, "webRequest_header");
  },
  { urls: ["*://*.naukri.com/*"] },
  ["requestHeaders"]
);

// ── Content script relay (page-level fetch/XHR hooks) ─────────────────────────

// Apna Hire login token → Kairos server (apna_content.js finds it in
// localStorage; tokens expire every ~7 days, so this keeps sourcing alive).
const APNA_CONNECTOR_KEY = "6PLfen5AXMJl8R4chybku3FiWCGgTHQUKjVY01vZraDoqsIw";

async function pushApnaToken(token, sendResponse) {
  try {
    const r = await fetch(`${KAIROS_BASE}/api/v1/import/apna-token-extension`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Apna-Connector-Key": APNA_CONNECTOR_KEY,
      },
      body: JSON.stringify({ token }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || "Kairos rejected the Apna token.");
    console.log("[KairosSpy] Apna token pushed, expires_at:", d.expires_at);
    sendResponse({ ok: true, data: d });
  } catch (e) {
    console.warn("[KairosSpy] Apna token push failed:", e);
    sendResponse({ ok: false, error: e.message || String(e) });
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "APNA_TOKEN_FOUND" && msg.token) {
    pushApnaToken(msg.token, sendResponse);
    return true;
  }
  if (msg.action === "page_call_captured") {
    forwardCall(msg.call);
    sendResponse({ ok: true });
    return false;
  }
  if (msg.action === "push_now") {
    tryPush("manual").then(ok => sendResponse({ ok }));
    return true;
  }
  if (msg.action === "get_state") {
    getState().then(s => sendResponse(s));
    return true;
  }
  if (msg.action === "get_calls") {
    getCalls().then(calls => sendResponse({ calls }));
    return true;
  }
  if (msg.action === "clear_calls") {
    chrome.storage.local.set({ capturedCalls: [] }, () => sendResponse({ ok: true }));
    return true;
  }
  if (msg.action === "get_cookies") {
    getNaukriCookieString().then(s => sendResponse({ cookies: s }));
    return true;
  }
  if (msg.action === "attach_cdp") {
    attachCDP(msg.tabId).then(() => sendResponse({ ok: true }));
    return true;
  }
  if (msg.action === "detach_cdp") {
    detachCDP(msg.tabId).then(() => sendResponse({ ok: true }));
    return true;
  }
  if (msg.action === "get_attached_tabs") {
    sendResponse({ tabs: [...attachedTabs] });
    return false;
  }
});

// ── Browser-proxy search relay ────────────────────────────────────────────────
// When the Kairos server is CAPTCHA-blocked by Naukri, it queues a search here.
// We poll for pending searches, execute the advSearch fetch from Chrome's context
// (full browser TLS fingerprint — no CAPTCHA), and POST results back to Kairos.

const SEARCH_URL    = "https://resdex.naukri.com/cloudgateway-resdex/recruiter-js-profile-listing-services/v0/search/results/advSearch";
// PENDING_URL / DONE_URL are computed dynamically from KAIROS_BASE (set above)
function getPendingUrl() { return `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/pending-search`; }
function getDoneUrl()    { return `${KAIROS_BASE}/api/v1/sourcing/naukri-resdex/search-done`; }

let _activeSearchId = null;  // prevent double-execution

// Auto-refresh Naukri session: open resdex in foreground so user can solve CAPTCHA.
// Called when advSearch returns 401/403 — opens an active resdex tab, shows a
// desktop notification, then waits 18 s (enough time to solve CAPTCHA) before retry.
async function refreshNaukriSession() {
  const tabs = await new Promise(r =>
    chrome.tabs.query({ url: "*://resdex.naukri.com/*" }, r)
  );
  if (tabs.length > 0) {
    // Bring tab to foreground and reload
    await new Promise(r => chrome.tabs.update(tabs[0].id, { active: true }, r));
    await new Promise(r => chrome.tabs.reload(tabs[0].id, {}, r));
    console.log("[KairosSpy] Activated + reloaded resdex tab", tabs[0].id, "for session refresh");
  } else {
    await new Promise(r =>
      chrome.tabs.create({ url: "https://resdex.naukri.com/v3?activeTab=advSrch", active: true }, r)
    );
    console.log("[KairosSpy] Opened active resdex tab for session refresh / CAPTCHA");
  }
  // Notify user to solve CAPTCHA if it appears
  try {
    chrome.notifications.create("kairos-session", {
      type: "basic",
      iconUrl: "icon48.png",
      title: "Kairos: Naukri Session Refresh",
      message: "Naukri ne session block kiya. resdex.naukri.com khula hai — agar CAPTCHA aaye toh 18 seconds mein solve karo.",
      priority: 2,
    });
  } catch (_) {}
  // Wait 18 s — gives user time to solve CAPTCHA if shown
  await new Promise(r => setTimeout(r, 18000));
  await tryPush("session_refresh_after_captcha");
}

// Run advSearch from inside the open resdex.naukri.com tab — MAIN world so Naukri's
// own fetch hook (which adds the bswt anti-bot token) fires naturally. ISOLATED world
// bypasses that hook, which is why bswt was null.
async function doAdvSearchInTab(tabId, searchBody) {
  const tid = "adv" + Math.random().toString(36).slice(2,22) + "~~" + Math.random().toString(36).slice(2,8);
  const searchUrl = "https://resdex.naukri.com/cloudgateway-resdex/recruiter-js-profile-listing-services/v0/search/results/advSearch";
  try {
    const rs = await chrome.scripting.executeScript({
      target: { tabId },
      world: "MAIN",   // ← MAIN world: goes through Naukri's fetch hook → bswt added
      func: async (u, b, t) => {
        try {
          // We're in MAIN world — Naukri's fetch hook (which adds bswt) is active here.
          // Check if injected.js stored a known bswt value from a prior manual search.
          const knownBswt = window.__kairosBswt || null;
          const knownBswtKey = window.__kairosBswtKey || null;
          const knownHeaders = window.__kairosLastAdvSearchHeaders || null;

          // Also scan window for anything bswt-ish
          let windowBswt = null;
          try {
            for (const k of ["__bswt","bswt","_bswt","bswtToken","botScore","__botScore","botScoreToken","_botScore"]) {
              if (window[k] && typeof window[k] === "string") { windowBswt = window[k]; break; }
            }
          } catch (_) {}

          const bswtVal = knownBswt || windowBswt;
          if (bswtVal) {
            b = { ...b, bswt: bswtVal };
            b.miscellaneousInfo = { ...b.miscellaneousInfo, bswt: bswtVal };
            console.log("[KairosExec] Injecting bswt from window:", String(bswtVal).slice(0,40), "key:", knownBswtKey);
          }

          // Build headers: start with known headers from manual search, override with ours
          const baseHeaders = {};
          if (knownHeaders) {
            Object.assign(baseHeaders, knownHeaders);
          }
          Object.assign(baseHeaders, {
            "Content-Type": "application/json",
            "accept": "application/json",
            "appid": "109",
            "clientid": "d3skt0p",
            "systemid": "employer",
            "origin": "https://resdex.naukri.com",
            "referer": "https://resdex.naukri.com/v3?activeTab=advSrch",
            "x-transaction-id": t,
          });

          console.log("[KairosExec] MAIN world fetch, bswt present:", !!bswtVal,
            "headers keys:", Object.keys(baseHeaders).join(","));

          const r = await fetch(u, {
            method: "POST",
            headers: baseHeaders,
            credentials: "include",
            body: JSON.stringify(b),
          });
          const text = await r.text();
          return { status: r.status, text, bswtUsed: !!bswtVal, bswtKey: knownBswtKey };
        } catch (e) { return { error: e.message }; }
      },
      args: [searchUrl, searchBody, tid],
    });
    const res = rs[0]?.result;
    if (res && !res.error) {
      console.log("[KairosSpy] doAdvSearchInTab (MAIN world) status:", res.status, "bswt found:", res.bswt);
      return res;
    }
  } catch (e) {
    console.warn("[KairosSpy] doAdvSearchInTab failed:", e.message);
  }
  return null;
}

async function executeBrowserSearch(job) {
  const { id, keywords, location, experience_min, experience_max, limit } = job;
  if (_activeSearchId === id) return;
  _activeSearchId = id;

  console.log("[KairosSpy] Executing browser-proxy search:", keywords, location);

  const cookieStr = await getNaukriCookieString();
  const cookieDict = {};
  for (const part of cookieStr.split(";")) {
    const eq = part.indexOf("=");
    if (eq > 0) cookieDict[part.slice(0, eq).trim()] = part.slice(eq + 1).trim();
  }
  const companyId = parseInt(cookieDict["UNPC"] || "0");
  const userId    = cookieDict["UNCC"] || "";
  const email     = cookieDict["lastLoggedInUser"] || "hr@kgirdharlal.com";

  const txId = "adv" + Math.random().toString(36).slice(2, 22) + "~~" + Math.random().toString(36).slice(2, 8);
  const kws  = Array.isArray(keywords) ? keywords : [keywords];
  const kwStr = kws.length === 1 ? `"${kws[0]}"` : kws.map(k => `"${k}"`).join(" OR ");

  // Resolve location string → Naukri globalID using Chrome session
  let locList = [];
  if (location) {
    try {
      const entityUrl = "https://resdex.naukri.com/cloudgateway-resdex/recruiter-data-directories-services/v0/entity/detection";
      const er = await fetch(entityUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "accept": "application/json", "appid": "109", "clientid": "d3skt0p", "systemid": "employer", "origin": "https://resdex.naukri.com", "referer": "https://resdex.naukri.com/v3?activeTab=advSrch" },
        credentials: "include",
        body: JSON.stringify({ location: [location.toLowerCase()] }),
      });
      if (er.ok) {
        const ed = await er.json();
        const entities = ed.locationEntities || [];
        if (entities.length > 0) {
          locList = [String(entities[0].globalID)];
          console.log("[KairosSpy] Resolved location '" + location + "' → id=" + locList[0]);
        }
      }
    } catch (le) {
      console.warn("[KairosSpy] Location resolution failed:", le);
    }
  }

  const params = {
    boolKeywords: kwStr,
    booleanSearch: true,
    currentLocations: locList,
    prefLocations: locList,
    prefLocationCriteria: locList.length > 0,
    prefLocationChecked: locList.length > 0,
    prefLocationDd: 0,
    currency: "rs",
    searchOnZeroCtc: false,
    noticePeriod: [0, 15, 30, 45, 60, 90],
    gender: "n",
    allOrNewCV: "ALL",
    resPerPage: Math.min(limit || 20, 40),
    sortType: "RELEVANCE",
    activeIn: 63,
  };
  if (experience_min != null || experience_max != null) {
    params.workExp = { minExperience: experience_min || 0, maxExperience: experience_max || 30 };
  }

  const body = {
    advSearchParams: params,
    miscellaneousInfo: {
      companyId, rdxUserId: userId, rdxUserName: email,
      flowName: "search", fetchClusters: false, fetchResumeTuples: true,
    },
  };

  let tuples = [], total = 0, error = null, sid = 0;

  // Find an open resdex tab — page-context searches carry valid anti-bot fingerprint
  const resdexTabs = await new Promise(r => chrome.tabs.query({ url: "*://resdex.naukri.com/*", status: "complete" }, r));
  const resdexTabId = resdexTabs.length > 0 ? resdexTabs[0].id : null;
  console.log("[KairosSpy] resdex tab available:", resdexTabId != null, resdexTabId);

  // doSearch: tries tab-context first (avoids bswt/CAPTCHA), falls back to SW fetch
  const doSearch = async () => {
    if (resdexTabId) {
      const res = await doAdvSearchInTab(resdexTabId, body);
      if (res) return res;
      console.warn("[KairosSpy] Tab-context search failed, falling back to SW fetch");
    }
    const tid = "adv" + Math.random().toString(36).slice(2,22) + "~~" + Math.random().toString(36).slice(2,8);
    const r = await fetch(SEARCH_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json", "accept": "application/json",
        "appid": "109", "clientid": "d3skt0p", "systemid": "employer",
        "origin": "https://resdex.naukri.com",
        "referer": "https://resdex.naukri.com/v3?activeTab=advSrch",
        "x-transaction-id": tid,
      },
      credentials: "include",
      body: JSON.stringify(body),
    });
    return { status: r.status, text: await r.text() };
  };

  try {
    let res = await doSearch();
    let rawText1 = res.text;
    let data;
    try { data = JSON.parse(rawText1); } catch(_) { data = { _raw: rawText1.slice(0, 500) }; }
    console.log("[KairosSpy] advSearch response:", res.status, JSON.stringify(data).slice(0, 300));
    forwardCall({ url: SEARCH_URL, method: "POST", status: res.status, responseBody: rawText1.slice(0, 800), source: "extension_advsearch", timestamp: new Date().toISOString() });

    // Still blocked after tab-context attempt → refresh session and retry once
    if (res.status >= 400) {
      console.warn("[KairosSpy] advSearch blocked (status=" + res.status + ") — refreshing Naukri session and retrying...");
      await refreshNaukriSession();
      res = await doSearch();
      rawText1 = res.text;
      try { data = JSON.parse(rawText1); } catch(_) { data = { _raw: rawText1.slice(0, 500) }; }
      console.log("[KairosSpy] advSearch retry:", res.status, JSON.stringify(data).slice(0, 300));
      forwardCall({ url: SEARCH_URL, method: "POST", status: res.status, responseBody: rawText1.slice(0, 800), source: "extension_advsearch_retry", timestamp: new Date().toISOString() });
    }

    if (res.status >= 400) {
      error = `HTTP ${res.status}: ${JSON.stringify(data).slice(0, 200)}`;
    } else {
      tuples = data.tuples || [];
      total  = data.totalResumes || tuples.length;
      sid    = data.sid || 0;
      console.log("[KairosSpy] Browser search returned", tuples.length, "/", total, "for", kwStr);

      // Fetch phone+email for each candidate using Chrome's live session
      // (Python can't do this — Naukri rejects non-browser requests with INVALID_DEVICE)
      if (!companyId || !userId) {
        console.warn("[KairosSpy] Cannot fetch contacts: companyId=", companyId, "userId=", userId,
          "— check UNPC/UNCC cookies");
      }
      const contactUrl = `https://resdex.naukri.com/cloudgateway-resdex/recruiter-js-profile-services/v0/companies/${companyId}/recruiters/${userId}/jsprofile/contactdetails`;
      console.log("[KairosSpy] Contact fetch URL template:", contactUrl.replace(String(companyId), "CID").replace(userId, "UID"));
      let fetched = 0;
      for (let i = 0; i < tuples.length; i++) {
        const key = tuples[i].key;
        if (!key) continue;
        const reqBody = JSON.stringify({ key, hfFlowName: "search", hiringForId: "", source: "srp", paramString: "", fetchAppInstalledDetails: true, sid });
        try {
          const cr = await fetch(contactUrl, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "accept": "application/json",
              "appid": "109",
              "clientid": "d3skt0p",
              "systemid": "employer",
              "origin": "https://resdex.naukri.com",
              "referer": "https://resdex.naukri.com/v3?activeTab=advSrch",
              "x-transaction-id": "adv" + Math.random().toString(36).slice(2,22) + "~~" + Math.random().toString(36).slice(2,8),
            },
            credentials: "include",
            body: reqBody,
          });
          const respText = await cr.text();
          if (cr.ok) {
            let cd = {};
            try { cd = JSON.parse(respText); } catch (_) {}
            console.log("[KairosSpy] Contact[" + i + "] HTTP", cr.status, "| parsedPhoneNos:", (cd.parsedPhoneNos||[]).length, "phoneNo:", cd.phoneNo, "email:", cd.email);
            const parsedPhones = (cd.parsedPhoneNos || []).filter(p => p.validIndianPhoneNumber).map(p => p.number);
            const phone = parsedPhones[0] || cd.phoneNo || cd.mobileNo || "";
            const email = cd.email || "";
            if (phone) { tuples[i]._phone = phone; fetched++; }
            if (email) tuples[i]._email = email;
            // Forward to captured-calls so server can show it in the debug viewer
            forwardCall({ url: contactUrl, method: "POST", postData: reqBody, status: cr.status, responseBody: respText.slice(0, 800), source: "extension_contact", timestamp: new Date().toISOString() });
          } else {
            console.warn("[KairosSpy] Contact HTTP", cr.status, "for key", (key||"").slice(0,20), "body:", respText.slice(0, 300));
            forwardCall({ url: contactUrl, method: "POST", postData: reqBody, status: cr.status, responseBody: respText.slice(0, 500), source: "extension_contact_error", timestamp: new Date().toISOString() });
          }
        } catch (ce) {
          console.warn("[KairosSpy] Contact fetch exception for", (key||"").slice(0,20), ce.message);
        }
        if (i < tuples.length - 1) await new Promise(r => setTimeout(r, 600));
      }
      console.log("[KairosSpy] Contacts fetched:", fetched, "/", tuples.length);
    }
  } catch (e) {
    error = e.message;
    console.error("[KairosSpy] Browser search failed:", e);
  }

  try {
    await fetch(getDoneUrl(), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ search_id: id, tuples, total, error }),
    });
  } catch (e) {
    console.error("[KairosSpy] Could not post search result to Kairos:", e);
  }
  _activeSearchId = null;
}

async function pollPendingSearch() {
  try {
    const r = await fetch(getPendingUrl());
    if (!r.ok) return;
    const d = await r.json();
    if (d.pending) await executeBrowserSearch(d.pending);
  } catch (_) {}
}

// DISABLED: search relay is now handled by the Playwright scout (naukri_playwright_scout.py
// --relay), which does the 7/15-day recency merge. The extension used to also poll and serve
// searches (plain, no recency) and would race the relay — posting untagged results first.
// The extension still pushes cookies (tryPush) which the relay depends on.
// setInterval(pollPendingSearch, 2000);

// ── Alarms ────────────────────────────────────────────────────────────────────

chrome.alarms.create("kairos-auto-push", { periodInMinutes: 10 });
chrome.alarms.onAlarm.addListener(async alarm => {
  if (alarm.name === "kairos-auto-push") {
    await tryPush("alarm");
    // Re-attach CDP to any naukri tabs that lost it
    const tabs = await new Promise(r => chrome.tabs.query({ url: "*://*.naukri.com/*" }, r));
    for (const tab of tabs) await attachCDP(tab.id);
  }
});

// ── Installed ─────────────────────────────────────────────────────────────────

chrome.runtime.onInstalled.addListener(async () => {
  console.log("[KairosSpy] v2.0 installed");
  await tryPush("installed");
  // Attach to any already-open naukri tabs
  const tabs = await new Promise(r => chrome.tabs.query({ url: "*://*.naukri.com/*" }, r));
  for (const tab of tabs) await attachCDP(tab.id);
});

// ── Top-level init (every service worker restart) ──────────────────────────────

console.log("[KairosSpy] v2.0 service worker started");
tryPush("sw_start");

// Re-attach CDP to open naukri tabs
(async () => {
  try {
    const tabs = await new Promise(r => chrome.tabs.query({ url: "*://*.naukri.com/*" }, r));
    for (const tab of tabs) await attachCDP(tab.id);
    if (tabs.length > 0) console.log("[KairosSpy] Re-attached CDP to", tabs.length, "naukri tab(s)");
  } catch (_) {}
})();
