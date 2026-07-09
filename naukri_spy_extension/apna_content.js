// Kairos — Apna Hire token capture (runs on employer.apna.co / production.apna.co).
// Apna's login JWT lives in localStorage and expires every ~7 days; Kairos server
// needs a fresh copy for live Apna sourcing. This watches the page and pushes any
// NEW token to the local Kairos app via the background worker.
// (Merged from browser_extensions/apna_connector on 2026-07-09 — that separate
// extension was never installed, so tokens silently expired.)

const APNA_TOKEN_PATTERN = /eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/;
let apnaLastSentToken = "";
let apnaLastNoticeAt = 0;

function apnaExtractJwt(value) {
  if (!value) return "";
  const match = String(value).match(APNA_TOKEN_PATTERN);
  return match ? match[0] : "";
}

function findApnaToken() {
  const preferredKeys = ["__token__", "token", "accessToken", "authToken"];
  for (const storage of [localStorage, sessionStorage]) {
    for (const key of preferredKeys) {
      const token = apnaExtractJwt(storage.getItem(key));
      if (token) return token;
    }
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      const token = apnaExtractJwt(key) || apnaExtractJwt(storage.getItem(key));
      if (token) return token;
    }
  }
  return "";
}

function apnaShowNotice(message, isError = false) {
  const now = Date.now();
  if (now - apnaLastNoticeAt < 3000) return;
  apnaLastNoticeAt = now;

  const el = document.createElement("div");
  el.textContent = message;
  el.style.cssText = [
    "position:fixed",
    "right:18px",
    "bottom:18px",
    "z-index:2147483647",
    "background:" + (isError ? "#991b1b" : "#047857"),
    "color:white",
    "font:600 13px -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif",
    "padding:10px 12px",
    "border-radius:6px",
    "box-shadow:0 12px 30px rgba(0,0,0,.22)",
  ].join(";");
  document.documentElement.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

function syncApnaToken() {
  const token = findApnaToken();
  if (!token || token === apnaLastSentToken) return;
  apnaLastSentToken = token;

  chrome.runtime.sendMessage({ type: "APNA_TOKEN_FOUND", token }, (response) => {
    if (chrome.runtime.lastError) {
      apnaShowNotice("Apna connector could not reach the Kairos app.", true);
      return;
    }
    if (response && response.ok) {
      apnaShowNotice("Apna connected to K. Girdharlal HR ✓");
    } else {
      apnaShowNotice((response && response.error) || "Apna connector failed.", true);
    }
  });
}

syncApnaToken();
setInterval(syncApnaToken, 5000);
