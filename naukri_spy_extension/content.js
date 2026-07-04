// content.js — runs in the content script context (isolated from page JS)
// Injects the page-level hook script and relays captured calls to the background worker.

const KAIROS = "http://localhost:8000";
const CAPTURE_URL = `${KAIROS}/api/v1/sourcing/naukri-resdex/captured-call`;

// ── Inject page-level script ──────────────────────────────────────────────────
// content scripts can't hook window.fetch directly — we inject a <script> tag
const s = document.createElement("script");
s.src = chrome.runtime.getURL("injected.js");
s.onload = () => s.remove();
(document.head || document.documentElement).appendChild(s);

// ── Receive messages from injected.js ─────────────────────────────────────────
window.addEventListener("message", (evt) => {
  if (!evt.data || !evt.data.__kairos) return;
  const call = evt.data;

  // Filter to only relay API calls (not static assets)
  const url = call.url || "";
  const isApi = (
    url.includes("naukri.com") &&
    !url.match(/\.(js|css|png|jpg|jpeg|gif|svg|woff|woff2|ttf|ico|webp)(\?|$)/)
  );
  if (!isApi) return;

  // Relay to background — background will store + forward to Kairos
  chrome.runtime.sendMessage({
    action: "page_call_captured",
    call: {
      url: call.url,
      method: call.method,
      postData: call.requestBody,
      requestHeaders: call.requestHeaders || null,
      status: call.status || 0,
      responseBody: (call.responseBody || "").slice(0, 8000),
      durationMs: call.durationMs,
      source: call.type,  // "fetch" or "xhr"
      timestamp: call.ts || new Date().toISOString(),
    },
  });

  // Also log contact-related calls loud
  if (url.toLowerCase().includes("contact") || url.toLowerCase().includes("phone")) {
    console.log("[KairosContent] CONTACT CALL:", call.method, url, call.requestBody);
  }
});

console.log("[KairosContent] content script loaded on", location.href);
