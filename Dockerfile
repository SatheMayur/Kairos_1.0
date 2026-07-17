FROM python:3.11-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source (.dockerignore keeps secrets, DBs and sessions out)
COPY . .

# Data dirs: SQLite fallback + uploaded resumes (mounted as volumes in compose)
RUN mkdir -p /app/data /app/app/static/resumes \
    && useradd --create-home --uid 1000 kairos \
    && chown -R kairos:kairos /app
USER kairos

ENV DATABASE_URL=sqlite+aiosqlite:////app/data/recruitment.db
ENV APP_ENV=production

EXPOSE 8000

# --proxy-headers: behind Caddy/nginx the app must trust X-Forwarded-Proto so
# request.url.scheme == "https" (secure session cookies depend on it).
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
