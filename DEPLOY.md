# Kairos — Production Deployment (P0 runbook)

Target: one cloud VPS (Hetzner CX22 / DigitalOcean 4GB / any Ubuntu 22.04+ box)
running the full stack via docker-compose — FastAPI app + Postgres 16 + Caddy
(automatic HTTPS). The Windows machine then runs only the **connectors**
(Naukri scout, WhatsApp bridge) pointed at the cloud URL.

---

## 1. One-time server setup

```bash
# as root on a fresh Ubuntu server
apt update && apt install -y docker.io docker-compose-v2 git
git clone <your-repo-url> /opt/kairos
cd /opt/kairos
```

DNS: create an **A record** (e.g. `hr.kgirdharlal.com`) pointing to the server IP
*before* first start — Caddy needs it to issue the HTTPS certificate.

## 2. Configure secrets

```bash
cp .env.production.example .env.production
nano .env.production
```

Every secret must be **newly generated** (`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`).
Minimum required: `KAIROS_DOMAIN`, `POSTGRES_PASSWORD`, `SECRET_KEY`,
`OWNER_PASSWORD`, `BRIDGE_API_SECRET`, `ANTHROPIC_API_KEY`.

> The app **refuses to start** in production without a real `SECRET_KEY` (main.py guard).

## 3. Start the stack

```bash
docker compose --env-file .env.production up -d --build
docker compose --env-file .env.production logs -f app   # watch first boot
```

Visit `https://<KAIROS_DOMAIN>/health` → `{"status":"ok","env":"production"}`.

## 4. Migrate existing data (from the Windows machine)

```powershell
# on the Windows machine, repo root — copy current SQLite data into cloud Postgres.
# Temporarily expose Postgres OR run the script on the server with recruitment.db copied there:
scp recruitment.db root@SERVER:/opt/kairos/
# then on the server:
docker compose --env-file .env.production exec db psql -U kairos -c "select 1"  # sanity
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/migrate_sqlite_to_postgres.py \
    "postgresql://kairos:<POSTGRES_PASSWORD>@127.0.0.1:5432/kairos" --no-ssl
```

(Postgres port is not published by default; run the migration on the server, or add a
temporary `ports: ["127.0.0.1:5432:5432"]` to the `db` service and remove it after.)

## 5. Backups

```bash
chmod +x scripts/backup_db.sh
crontab -e
# add:
0 2 * * * /opt/kairos/scripts/backup_db.sh >> /opt/kairos/backups/backup.log 2>&1
```

Keeps 14 daily dumps in `/opt/kairos/backups/`. Test a restore once
(command in the script header). Off-server copy (rclone to Drive/R2) recommended.

## 6. Repoint the connectors (Windows machine)

- **WhatsApp bridge** (`waha-bridge/`): set its Kairos URL to `https://<KAIROS_DOMAIN>`
  and `BRIDGE_API_KEY` to the new `BRIDGE_API_SECRET`. Re-link (QR) if session resets.
- **Naukri scout** (`naukri_playwright_scout.py --relay`): point relay base URL to
  `https://<KAIROS_DOMAIN>` (currently hardcoded `http://127.0.0.1:8000` — override or edit).
- **Naukri Spy extension**: update its endpoint to the cloud URL.

## 7. Secret rotation checklist (do once, now)

| Secret | Why | Action |
|---|---|---|
| `BRIDGE_API_SECRET` | old value `kgirdharlal-bridge-secret` was committed in vercel.json | new random value on server + bridge |
| `OWNER_PASSWORD` | old value lived in plaintext .env for months | new long password; after first login rotate again via Users page |
| `SECRET_KEY` | was `change-me`/empty | new token_urlsafe(48) |
| Vercel env vars | vercel.json no longer carries BRIDGE_API_SECRET | if the Vercel deployment stays alive, set SECRET_KEY + BRIDGE_API_SECRET in the Vercel dashboard, else delete the project |

## Notes

- `.dockerignore` keeps `.env*`, SQLite DBs, Naukri cookies and the WA session
  out of the image — do not remove entries from it.
- App runs as non-root (`kairos`, uid 1000) inside the container.
- Uvicorn runs with `--proxy-headers` so secure cookies work behind Caddy.
- `DATABASE_SSL=disable` applies only to the in-network docker Postgres;
  external DBs (Neon) keep TLS required.
- SQLite stays the default for local development — nothing changes on dev machines.
