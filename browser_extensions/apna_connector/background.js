const LOCAL_API = "http://127.0.0.1:8000/api/v1/import/apna-token-extension";
const CONNECTOR_KEY = "6PLfen5AXMJl8R4chybku3FiWCGgTHQUKjVY01vZraDoqsIw";

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.type !== "APNA_TOKEN_FOUND" || !message.token) return false;

  fetch(LOCAL_API, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Apna-Connector-Key": CONNECTOR_KEY,
    },
    body: JSON.stringify({ token: message.token }),
  })
    .then(async (response) => {
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || "Local app rejected the Apna login.");
      sendResponse({ ok: true, data });
    })
    .catch((error) => {
      sendResponse({ ok: false, error: error.message || String(error) });
    });

  return true;
});
