// injected.js — runs IN the page's JS context (not extension context)
// Hooks window.fetch + XMLHttpRequest to capture every API call made by Naukri's own code.
// Communicates back to the content script via window.postMessage.

(function() {
  const TAG = "[KairosInjected]";
  const REPORT = (data) => window.postMessage({ __kairos: true, ...data }, "*");

  // ── Hook window.fetch ─────────────────────────────────────────────────────────
  const _origFetch = window.fetch;
  window.fetch = async function(input, init) {
    const url   = (input instanceof Request) ? input.url : String(input);
    const method = (init && init.method) || (input instanceof Request && input.method) || "GET";
    let body = null;
    let reqHeaders = null;
    try {
      if (init && init.body) {
        body = typeof init.body === "string" ? init.body : JSON.stringify(init.body);
      } else if (input instanceof Request) {
        const clone = input.clone();
        body = await clone.text().catch(() => null);
      }
      // Capture request headers — this is how we find bswt header name
      if (init && init.headers) {
        reqHeaders = {};
        if (init.headers instanceof Headers) {
          init.headers.forEach((v, k) => { reqHeaders[k] = v; });
        } else if (typeof init.headers === "object") {
          Object.assign(reqHeaders, init.headers);
        }
      }
    } catch (_) {}

    // For advSearch, store headers in window so extension can read them
    if (url.includes("advSearch") && reqHeaders) {
      window.__kairosLastAdvSearchHeaders = reqHeaders;
      // Look for bswt-like values in headers
      const bswtEntry = Object.entries(reqHeaders).find(([k]) =>
        k.toLowerCase().includes("bswt") || k.toLowerCase().includes("bot-score") || k.toLowerCase().includes("botscore")
      );
      if (bswtEntry) {
        window.__kairosBswt = bswtEntry[1];
        window.__kairosBswtKey = bswtEntry[0];
        console.log(TAG, "Captured bswt header:", bswtEntry[0], "=", String(bswtEntry[1]).slice(0,40));
      }
    }

    const t0 = Date.now();
    let resp;
    try {
      resp = await _origFetch.apply(this, arguments);
    } catch (err) {
      REPORT({ type: "fetch_error", url, method, body, error: err.message, ts: new Date().toISOString() });
      throw err;
    }

    // Clone response to read body without consuming original
    const clone = resp.clone();
    let respBody = null;
    try {
      respBody = await clone.text();
    } catch (_) {}

    // For bot-score endpoint: save token from response
    if (url.includes("fsnet") || url.includes("bot-detection") || url.includes("botScore")) {
      window.__kairosLastBotResp = respBody ? respBody.slice(0, 500) : null;
      console.log(TAG, "Bot-detection endpoint:", url.slice(-60), "resp:", (respBody||"").slice(0,100));
    }

    REPORT({
      type: "fetch",
      url,
      method,
      requestHeaders: reqHeaders,
      requestBody: body,
      status: resp.status,
      responseBody: respBody,
      durationMs: Date.now() - t0,
      ts: new Date().toISOString(),
    });

    return resp;
  };

  // ── Hook XMLHttpRequest ───────────────────────────────────────────────────────
  const _origOpen = XMLHttpRequest.prototype.open;
  const _origSend = XMLHttpRequest.prototype.send;
  const _origSetHeader = XMLHttpRequest.prototype.setRequestHeader;

  XMLHttpRequest.prototype.open = function(method, url) {
    this._kMethod = method;
    this._kUrl    = url;
    this._kHeaders = {};
    return _origOpen.apply(this, arguments);
  };

  XMLHttpRequest.prototype.setRequestHeader = function(name, value) {
    if (this._kHeaders) this._kHeaders[name] = value;
    return _origSetHeader.apply(this, arguments);
  };

  XMLHttpRequest.prototype.send = function(body) {
    const url    = this._kUrl    || "";
    const method = this._kMethod || "GET";
    const reqBody = (body != null) ? String(body) : null;
    const t0 = Date.now();

    this.addEventListener("loadend", () => {
      REPORT({
        type: "xhr",
        url,
        method,
        requestBody: reqBody,
        requestHeaders: this._kHeaders,
        status: this.status,
        responseBody: this.responseText,
        durationMs: Date.now() - t0,
        ts: new Date().toISOString(),
      });
    });

    return _origSend.apply(this, arguments);
  };

  console.log(TAG, "fetch + XHR hooks installed");
})();
