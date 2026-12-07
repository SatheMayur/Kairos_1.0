"""Central configuration — all env-var access lives here."""
from functools import lru_cache
from ipaddress import ip_address
from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # App
    app_env: str = "development"
    secret_key: str = ""
    log_level: str = "INFO"
    owner_auth_enabled: bool = True
    owner_username: str = "Hr"
    owner_password: str = ""              # set OWNER_PASSWORD to protect /ui and owner API endpoints
    cors_origins: str = (
        "http://localhost:8000,http://127.0.0.1:8000,"
        "https://kgirdharlal-recruitment.vercel.app,"
        "https://*.up.railway.app"
    )
    # When the frontend is hosted separately (for example on Vercel), point it at
    # the backend API root here. Leave empty for same-origin rendering.
    frontend_api_base_url: str = ""

    # Database
    database_url: str = "sqlite+aiosqlite:///./recruitment.db"

    # Email
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from_name: str = "HR Team"
    email_from_address: str = "hr@example.com"

    # Twilio
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_from: str = "whatsapp:+14155238886"
    twilio_sms_from: str = ""

    # Portals
    naukri_api_key: str = ""
    # Naukri Resdex live search — paste fresh cookies from Chrome (Profile 3) after
    # Naukri Launcher login.  Key cookies: UNID, UNPC, UNCC, loginMethod, session token.
    # Expires per session; refresh by running naukri_launcher_open.py + copying from DevTools.
    naukri_resdex_cookies: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    indeed_publisher_id: str = ""
    foundit_api_key: str = ""

    # Scheduling
    calendar_base_url: str = "https://calendar.example.com"
    interview_confirmation_base_url: str = "http://localhost:8000"
    # Interviews are conducted in person (offline). Address is shown in slot
    # proposals, confirmations and reminders. Set OFFICE_ADDRESS to your exact address.
    interview_mode: str = "offline"        # offline | online
    company_legal_name: str = "K Girdharlal International Pvt Ltd"
    company_website: str = "https://www.kgirdharlal.com/"
    # Neutral fallback used in candidate-facing messages. Override via env when
    # a specific recruiter name is needed again.
    hr_contact_name: str = "HR Team"
    office_address: str = (
        "Facets Gems Polishing Works Private Limited (K. Girdharlal International Pvt Ltd), "
        "X-03, X-04, X-05, Gujarat Hira Bourse, Pal-Hazira Road, Ichchhapor, Surat, Gujarat, 394510"
    )
    office_maps_url: str = "https://maps.app.goo.gl/JaSqLM62mLHSTCnX7"
    # ICS ORGANIZER for auto calendar invites. MUST differ from the recipient
    # (kirti@) — Gmail ignores invites where organizer == recipient, assuming
    # the organizer's calendar already has the event.
    calendar_organizer_email: str = "hr@kgirdharlal.com"

    # Google Sheets integration (email queue + master sheet)
    google_sa_credentials_json: str = ""   # full JSON string (for Vercel env vars)
    google_sa_credentials_file: str = ""   # path to .json file (for local dev)
    sheets_email_queue_id: str = "1u9hSfBLiAZW06x8zVNa_AAYrI-biMKQX2c7rXwiOl5c"
    use_sheets_email_queue: bool = True    # route emails through queue sheet

    # Apna Hire live search — JWT token comes from the browser (employer.apna.co
    # localStorage __token__) and is pasted into the UI per search. The endpoint
    # host is configurable in case Apna moves it (production.apna.co / employer.apna.co).
    apna_search_url: str = "https://production.apna.co/cerebro/api/v1/white-collar-search/ic"
    # Hard ceiling on paid Apna contact unlocks per day (UTC), across all jobs and runs.
    apna_daily_unlock_budget: int = 30

    # Apify — web scraping for LinkedIn / Naukri sourcing
    apify_api_token: str = ""              # from apify.com account settings
    # Apollo.io people scraper (Apify actor). Returns work emails + (often) phones.
    apify_apollo_actor: str = "coladeu/apollo-people-leads-scraper"
    apify_apollo_search_url: str = ""      # optional: a ready Apollo people-search URL to use as-is

    # OpenClaw / WAHA — WhatsApp outreach and auto-reply
    openclaw_api_url: str = ""             # WAHA base URL e.g. http://localhost:3000
    openclaw_api_key: str = ""             # WAHA X-Api-Key value
    openclaw_session: str = "default"      # WAHA session name
    openclaw_webhook_secret: str = ""      # shared secret to verify inbound webhooks

    # Apps Script Web App (no-SA alternative — see AI_HR_AutoSend_v4.gs)
    # Deploy the web app in Apps Script editor → set this URL in Vercel env
    apps_script_web_app_url: str = ""      # e.g. https://script.google.com/macros/s/.../exec
    apps_script_webhook_secret: str = ""   # shared secret — set in both Script Properties + Vercel

    # AI brain (scoring, personalization, digest, WhatsApp conversations).
    # Either provider works; 'auto' prefers Anthropic Claude when its key is set, else Gemini.
    ai_provider: str = "auto"            # auto | claude | gemini
    anthropic_api_key: str = ""
    claude_model: str = "claude-haiku-4-5-20251001"  # fast + cheap for high-volume scoring
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"           # current, fast, free-tier friendly

    # Digest notifications
    digest_recipient_email: str = "hr@kgirdharlal.com"
    digest_enabled: bool = True

    # Cron security
    cron_secret: str = ""                  # set in Vercel env — protects /cron/* endpoints
    bridge_api_secret: str = ""             # x-bridge-key header for Baileys bridge

    # Feature flags
    # Mock adapters generate FAKE candidates with random real-format phone
    # numbers labeled as NAUKRI/LINKEDIN — with auto-outreach on, that can
    # message real strangers. Must be opt-in, never the default.
    use_mock_adapters: bool = False
    # Demo seed data (fabricated candidates/interviews) — opt-in only; an empty
    # production DB must stay empty instead of silently filling with fakes.
    seed_demo_data: bool = False

    # ── Official WhatsApp Business (Cloud) API ────────────────────────────────
    # Ban-proof replacement for the linked-device bridge. Works directly with
    # Meta's Cloud API or any BSP that exposes a Cloud-API-compatible endpoint
    # (AiSensy/Interakt/WATI/Gupshup all sit on top of it). When these are set,
    # send_whatsapp() prefers this path; the bridge stays as fallback.
    wa_cloud_access_token: str = ""        # permanent token from Meta / BSP
    wa_cloud_phone_number_id: str = ""     # the API phone number id (not the number)
    wa_cloud_api_base: str = "https://graph.facebook.com"   # BSPs may override
    wa_cloud_api_version: str = "v21.0"
    # Business-initiated messages OUTSIDE the 24h reply window must use an
    # APPROVED template. Set the template name once it's approved by Meta.
    wa_cloud_outreach_template: str = ""
    wa_cloud_template_lang: str = "en"
    # webhook verify token — same value Meta app ke Webhook config mein daalna
    wa_cloud_verify_token: str = "kairos-meta-verify-2026"
    auto_outreach_enabled: bool = True
    outreach_delay_seconds: int = 5       # kept for backwards compat — overridden by min/max below
    outreach_delay_min: float = 3.0       # minimum seconds between WhatsApp messages
    outreach_delay_max: float = 12.0      # maximum seconds (random pick between min and max)
    # Anti-ban throttle at the bridge queue: /wa/poll hands out ONE message per
    # gap (jittered 1.0-1.5x), so a queued backlog drains slowly instead of
    # burst-sending — the pattern Meta bans unofficial-API numbers for. 0 = off.
    wa_send_min_gap_seconds: int = 45
    max_outreach_per_run: int = 10        # max WhatsApp/email messages per job per triggered run
    # CSV / Apna / batch / URL candidate imports. Turned OFF per Kirti — Apna
    # unlocks cost money and the bulk imports brought in low-value, no-contact
    # profiles. Set IMPORTS_ENABLED=true to re-enable.
    imports_enabled: bool = False

    @property
    def interview_confirmation_base_url_resolved(self) -> str:
        url = self.interview_confirmation_base_url
        if "localhost" in url or "127.0.0.1" in url:
            import socket
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(('8.8.8.8', 80))
                local_ip = s.getsockname()[0]
                s.close()
                url = url.replace("localhost", local_ip).replace("127.0.0.1", local_ip)
            except Exception:
                pass
        return url

    @property
    def public_app_base_url(self) -> str:
        """Return a candidate-facing public base URL, or empty string.

        Local/LAN/private hosts are intentionally rejected so we do not embed a
        dead WhatsApp link that only works on the office network.
        """
        def _is_private(host: str) -> bool:
            host = (host or "").strip().lower()
            if not host:
                return True
            host = host.split("@")[-1].split(":")[0].strip("[]")
            if host in {"localhost", "0.0.0.0", "127.0.0.1"} or host.endswith(".local"):
                return True
            try:
                ip = ip_address(host)
                return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
            except ValueError:
                return False

        for candidate in (self.frontend_api_base_url, self.interview_confirmation_base_url):
            base = (candidate or "").strip().rstrip("/")
            if not base:
                continue
            parsed = urlparse(base if "://" in base else f"https://{base}")
            if parsed.scheme not in ("http", "https") or _is_private(parsed.hostname or ""):
                continue
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        return ""


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # If an older runtime override still carries the personal name, normalize it
    # here so outbound candidate messages stay neutral without requiring a DB or
    # code-path change elsewhere.
    if "kirti" in (settings.hr_contact_name or "").strip().lower():
        settings.hr_contact_name = "HR Team"
    return settings
