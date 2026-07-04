const TOKEN_PATTERN = /eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/;
let lastSentToken = "";
let lastNoticeAt = 0;

function extractJwt(value) {
  if (!value) return "";
  const match = String(value).match(TOKEN_PATTERN);
  return match ? match[0] : "";
}

function findApnaToken() {
  const preferredKeys = ["__token__", "token", "accessToken", "authToken"];
  for (const storage of [localStorage, sessionStorage]) {
    for (const key of preferredKeys) {
      const token = extractJwt(storage.getItem(key));
      if (token) return token;
    }
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      const token = extractJwt(key) || extractJwt(storage.getItem(key));
      if (token) return token;
    }
  }
  return "";
}

function showNotice(message, isError = false) {
  const now = Date.now();
  if (now - lastNoticeAt < 3000) return;
  lastNoticeAt = now;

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
  if (!token || token === lastSentToken) return;
  lastSentToken = token;

  chrome.runtime.sendMessage({ type: "APNA_TOKEN_FOUND", token }, (response) => {
    if (chrome.runtime.lastError) {
      showNotice("Apna connector could not reach the local app.", true);
      return;
    }
    if (response && response.ok) {
      showNotice("Apna connected to K. Girdharlal HR.");
    } else {
      showNotice((response && response.error) || "Apna connector failed.", true);
    }
  });
}

syncApnaToken();
setInterval(syncApnaToken, 5000);
