/**
 * Kairos — Google Calendar bridge (Apps Script Web App)
 *
 * Creates/updates Google Calendar events for CONFIRMED face-to-face interviews.
 * Runs as Kirti, so events land directly on kirti@kgirdharlal.com's calendar —
 * no Gmail invite parsing, no service account needed.
 *
 * DEPLOY (one-time, ~5 min):
 *   1. Open https://script.google.com → New project → name it "KairosCalendar"
 *   2. Paste this whole file into Code.gs
 *   3. Project Settings (gear icon) → Script properties → Add:
 *        SECRET = <same value as APPS_SCRIPT_WEBHOOK_SECRET in Kairos .env>
 *   4. Deploy → New deployment → type "Web app"
 *        Execute as: Me (kirti@kgirdharlal.com)
 *        Who has access: Anyone with the link
 *   5. Copy the /exec URL → paste into Kairos .env as APPS_SCRIPT_WEB_APP_URL
 *   6. Restart the Kairos server
 *
 * Kairos POSTs JSON:
 *   { "secret": "...", "action": "interview_event", "uid": "kairos-interview-15",
 *     "summary": "...", "description": "...", "location": "...",
 *     "start_iso": "2026-07-05T04:30:00Z", "end_iso": "2026-07-05T05:15:00Z" }
 *
 * Same uid again → the existing event is UPDATED (reschedule-safe, no duplicates).
 */

function doPost(e) {
  var out = { ok: false };
  try {
    var body = JSON.parse(e.postData.contents || "{}");
    var props = PropertiesService.getScriptProperties();
    var secret = props.getProperty("SECRET") || "";
    if (secret && body.secret !== secret) {
      out.error = "bad_secret";
      return _json(out);
    }

    if (body.action === "interview_event") {
      out = _upsertInterviewEvent(body, props);
    } else {
      out.error = "unknown_action";
    }
  } catch (err) {
    out.error = String(err);
  }
  return _json(out);
}

function _upsertInterviewEvent(body, props) {
  var cal = CalendarApp.getDefaultCalendar();
  var start = new Date(body.start_iso);
  var end = new Date(body.end_iso);
  var key = "evt:" + body.uid;
  var existingId = props.getProperty(key);

  if (existingId) {
    try {
      var ev = cal.getEventById(existingId);
      if (ev) {
        ev.setTitle(body.summary);
        ev.setTime(start, end);
        ev.setDescription(body.description || "");
        ev.setLocation(body.location || "");
        return { ok: true, updated: true, event_id: existingId };
      }
    } catch (err) { /* fall through to create */ }
  }

  var created = cal.createEvent(body.summary, start, end, {
    description: body.description || "",
    location: body.location || "",
  });
  created.addPopupReminder(30);
  created.addEmailReminder(60);
  props.setProperty(key, created.getId());
  return { ok: true, created: true, event_id: created.getId() };
}

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
