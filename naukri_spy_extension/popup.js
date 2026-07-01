// Kairos Naukri Spy v2.0 — popup script

let KAIROS = "http://localhost:8000";
chrome.storage.sync.get("kairosBase", r => {
  if (r.kairosBase) KAIROS = r.kairosBase.replace(/\/$/, "");
});

function age(ts) {
  if (!ts) return "";
  const s = Math.round((Date.now() - ts) / 1000);
  if (s < 60)   return s + "s ago";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  return Math.round(s / 3600) + "h ago";
}

function setBadge(status, html) {
  const badge = document.getElementById("badge");
  const map = { live:"LIVE", error:"ERROR", offline:"OFFLINE", no_auth:"NOT LOGGED IN", waiting:"WAITING" };
  badge.className = "badge " + status;
  badge.textContent = map[status] || status.toUpperCase();
  document.getElementById("meta").innerHTML = html || "";
}

function renderState(state) {
  if (!state || !state.lastStatus) {
    setBadge("waiting", "No push yet — click green button.");
    return;
  }
  const { lastStatus: st, lastPushTime, email, companyId, lastReason, lastCookieLen, error, totalCaptured, contactCallFound } = state;

  document.getElementById("stat-total").textContent = totalCaptured || 0;

  if (st === "live") {
    setBadge("live",
      `<strong>Account:</strong> ${email || "—"}<br>` +
      `<strong>Company:</strong> ${companyId || "—"}<br>` +
      `<strong>Pushed:</strong> ${age(lastPushTime)} &nbsp;<small>(${lastReason})</small>`
    );
  } else if (st === "offline") {
    setBadge("offline", `Kairos offline on :8000<br><small>${error || ""}</small>`);
  } else if (st === "no_auth") {
    setBadge("no_auth", "Not logged into Naukri. Open resdex.naukri.com first.");
  } else if (st === "error") {
    setBadge("error", `${error || "Unknown error"}`);
  } else {
    setBadge("waiting", st);
  }

  // Show contact alert if found
  if (contactCallFound && contactCallFound.url) {
    const el = document.getElementById("contact-alert");
    el.style.display = "block";
    document.getElementById("contact-url").textContent = contactCallFound.url;
  }
}

// ── Calls list ─────────────────────────────────────────────────────────────────

function renderCalls(calls) {
  const list = document.getElementById("calls-list");
  if (!calls || !calls.length) {
    list.innerHTML = '<div style="padding:8px;color:#888;text-align:center">No calls captured yet</div>';
    document.getElementById("stat-contact").textContent = "0";
    return;
  }

  const recent = calls.slice(-15).reverse();
  const contactCount = calls.filter(c =>
    (c.url || "").toLowerCase().includes("contact") ||
    (c.url || "").toLowerCase().includes("phone")
  ).length;
  document.getElementById("stat-contact").textContent = contactCount;

  list.innerHTML = recent.map(c => {
    const isContact = (c.url || "").toLowerCase().includes("contact") ||
                      (c.url || "").toLowerCase().includes("phone");
    const path = (c.url || "").replace(/^https?:\/\/[^/]+/, "").slice(0, 70);
    const status = c.status || "—";
    return `<div class="call-item${isContact ? " contact" : ""}">
      <span class="call-method ${c.method}">${c.method || "?"}</span>
      <span class="call-url" title="${c.url}">${path}</span>
      <span class="call-status">${status}</span>
    </div>`;
  }).join("");
}

// ── CDP status ──────────────────────────────────────────────────────────────────

async function refreshCDPStatus() {
  try {
    const r = await new Promise(resolve =>
      chrome.runtime.sendMessage({ action: "get_attached_tabs" }, resolve)
    );
    const count = (r && r.tabs) ? r.tabs.length : 0;
    document.getElementById("stat-tabs").textContent = count;
    const dot = document.getElementById("cdp-dot");
    const lbl = document.getElementById("cdp-label");
    if (count > 0) {
      dot.className = "cdp-dot on";
      lbl.textContent = `CDP: capturing ${count} Naukri tab${count > 1 ? "s" : ""}`;
    } else {
      dot.className = "cdp-dot";
      lbl.textContent = "CDP: no Naukri tabs attached";
    }
  } catch (_) {}
}

// ── Push cookies ─────────────────────────────────────────────────────────────────

async function pushNow() {
  const btn = document.getElementById("push-btn");
  btn.disabled = true;
  btn.textContent = "Pushing…";
  try {
    const cookies = await new Promise(resolve =>
      chrome.cookies.getAll({}, all => resolve(
        all.filter(c => c.domain.includes("naukri.com")).map(c => `${c.name}=${c.value}`).join("; ")
      ))
    );
    if (!cookies.includes("UNPC=")) {
      setBadge("no_auth", "No Naukri auth cookies. Log in first.");
      return;
    }
    const r = await fetch(`${KAIROS}/api/v1/sourcing/naukri-resdex/update-cookies`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cookies }),
    });
    const d = await r.json();
    if (r.ok) {
      setBadge("live",
        `<strong>Account:</strong> ${d.email || "—"}<br>` +
        `<strong>Company:</strong> ${d.company_id}<br>` +
        `<strong>Status:</strong> Session LIVE ✓`
      );
    } else {
      setBadge("error", d.detail || "Push failed");
    }
  } catch (e) {
    setBadge("offline", "Kairos not running on :8000");
  } finally {
    btn.disabled = false;
    btn.textContent = "Push Cookies to Kairos Now";
  }
}

// ── Init ─────────────────────────────────────────────────────────────────────────

document.addEventListener("DOMContentLoaded", () => {
  // Load saved server URL into input
  chrome.storage.sync.get("kairosBase", r => {
    const val = r.kairosBase || "http://localhost:8000";
    KAIROS = val.replace(/\/$/, "");
    document.getElementById("server-url").value = val;
  });

  // Save server URL
  document.getElementById("save-url").addEventListener("click", () => {
    const val = document.getElementById("server-url").value.trim().replace(/\/$/, "");
    if (!val) return;
    KAIROS = val;
    chrome.storage.sync.set({ kairosBase: val }, () => {
      const saved = document.getElementById("url-saved");
      saved.style.display = "block";
      setTimeout(() => { saved.style.display = "none"; }, 2000);
    });
  });

  document.getElementById("push-btn").addEventListener("click", pushNow);

  document.getElementById("open-naukri").addEventListener("click", () =>
    chrome.tabs.create({ url: "https://resdex.naukri.com/v3?activeTab=advSrch" })
  );
  document.getElementById("open-kairos").addEventListener("click", () =>
    chrome.tabs.create({ url: `${KAIROS}/ui/naukri` })
  );
  document.getElementById("view-calls-btn").addEventListener("click", () =>
    chrome.tabs.create({ url: `${KAIROS}/api/v1/sourcing/naukri-resdex/captured-calls` })
  );
  document.getElementById("clear-btn").addEventListener("click", () => {
    chrome.runtime.sendMessage({ action: "clear_calls" });
    document.getElementById("stat-total").textContent = "0";
    document.getElementById("stat-contact").textContent = "0";
    document.getElementById("calls-list").innerHTML =
      '<div style="padding:8px;color:#888;text-align:center">Cleared.</div>';
    document.getElementById("contact-alert").style.display = "none";
  });

  // Load state + calls
  chrome.runtime.sendMessage({ action: "get_state" }, renderState);
  chrome.runtime.sendMessage({ action: "get_calls" }, r => renderCalls(r && r.calls));
  refreshCDPStatus();

  // Live refresh every 2s while popup is open
  setInterval(() => {
    chrome.runtime.sendMessage({ action: "get_state" }, renderState);
    chrome.runtime.sendMessage({ action: "get_calls" }, r => renderCalls(r && r.calls));
    refreshCDPStatus();
  }, 2000);
});
