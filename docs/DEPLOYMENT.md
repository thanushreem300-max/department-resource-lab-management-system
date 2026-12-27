# DRLMS Production Deployment Guide

This guide covers deploying **Department Resource & Lab Management System (DRLMS)** behind Gunicorn and Nginx with PostgreSQL 16+.

---

## 1. Release & Shared Directory Setup

Create `/opt/drlms`, the release hierarchy, and persistent shared directories with tight ownership and permissions before creating the virtualenv or extracting code (giving `drlms` ownership to create `/opt/drlms/venv`, releases, and shared subdirectories while blocking unprivileged local access):

```bash
sudo install -d -o drlms -g www-data -m 0750 /opt/drlms /opt/drlms/shared /opt/drlms/shared/staticfiles /opt/drlms/shared/media
sudo install -d -o drlms -g drlms -m 0750 /opt/drlms/releases /opt/drlms/shared/logs
```

---

## 2. Clean Release Extraction & `current` Symlink

Deploy strictly from tracked Git contents via `git archive` (never copy untracked root scripts, media binaries, presentations, SQLite databases, `.env`, or `.venv/` onto a server: `tests.py`, `ffmpeg`, `*.mp4`, `presentation/`, `db.sqlite3`, `.env`, `.venv/`).

Extract into a timestamped release directory and switch `/opt/drlms/current` before running subsequent commands:

```bash
RELEASE_DIR="/opt/drlms/releases/release_$(date +%Y%m%d_%H%M%S)"
sudo mkdir -p "$RELEASE_DIR"
git archive --format=tar HEAD | sudo tar -xf - -C "$RELEASE_DIR"
sudo chown -R drlms:www-data "$RELEASE_DIR"
sudo ln -sfn "$RELEASE_DIR" /opt/drlms/current
```

---

## 3. Virtual Environment & Gunicorn

Create `/opt/drlms/venv`, install tracked dependencies from `/opt/drlms/current/requirements.txt`, and install `gunicorn`:

```bash
sudo -u drlms python3 -m venv /opt/drlms/venv
sudo -u drlms /opt/drlms/venv/bin/pip install --upgrade pip
sudo -u drlms /opt/drlms/venv/bin/pip install -r /opt/drlms/current/requirements.txt
sudo -u drlms /opt/drlms/venv/bin/pip install gunicorn
```

---

## 4. Environment Configuration (`/opt/drlms/shared/.env`)

Store production secrets and paths outside the release directory with restricted permissions (`chmod 600` owned by `drlms:drlms`), and generate a 50+ character key (`get_random_secret_key()`). Quote or leave values unquoted without shell `source` expansion: both systemd `EnvironmentFile=` and `ENV_FILE=/opt/drlms/shared/.env` (`python-dotenv`) preserve literal `$` characters emitted by `get_random_secret_key()`.

```bash
/opt/drlms/venv/bin/python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

Required and recommended variables in `/opt/drlms/shared/.env`:

- `DJANGO_ENV=production` (ensures any stray `.env` inside a directory is ignored)
- `DEBUG=False`
- `SECRET_KEY=<unique >= 50-char random key with >= 5 unique chars>`
- `ALLOWED_HOSTS=drlms.example.edu` (empty values and wildcard patterns such as `*` are rejected on startup)
- `CSRF_TRUSTED_ORIGINS=https://drlms.example.edu` (`http://` or `https://` scheme required without paths)
- `SECURE_SSL_REDIRECT=True`
- `SESSION_COOKIE_SECURE=True`
- `CSRF_COOKIE_SECURE=True`
- `SECURE_HSTS_SECONDS=31536000`
- `SECURE_HSTS_INCLUDE_SUBDOMAINS=False` (default conservative value; enable `True` only after confirming HTTPS across all subdomains)
- `SECURE_HSTS_PRELOAD=False` (opt-in only when ready for browser preload submission)
- `USE_X_FORWARDED_PROTO=True` (when Nginx terminates TLS)
- `STATIC_ROOT=/opt/drlms/shared/staticfiles`
- `MEDIA_ROOT=/opt/drlms/shared/media`
- `DJANGO_LOG_LEVEL=INFO`
- `LOG_FILE=/opt/drlms/shared/logs/drlms.log`

Validate configuration before migrating or starting the service:

```bash
sudo -u drlms env ENV_FILE=/opt/drlms/shared/.env /opt/drlms/venv/bin/python /opt/drlms/current/manage.py check --deploy
```

---

## 5. Database Backup & Migrations

Always create and verify a custom PostgreSQL backup before applying migrations:

```bash
pg_dump --format=custom --no-password -h localhost -p 5432 -U drlms_user -d drlms_db -f /var/backups/drlms/drlms_pre_deploy.dump
pg_restore --list /var/backups/drlms/drlms_pre_deploy.dump > /dev/null
sudo -u drlms env ENV_FILE=/opt/drlms/shared/.env /opt/drlms/venv/bin/python /opt/drlms/current/manage.py migrate --plan
sudo -u drlms env ENV_FILE=/opt/drlms/shared/.env /opt/drlms/venv/bin/python /opt/drlms/current/manage.py migrate
```

---

## 6. Collect Static Assets (`collectstatic`) & Media Notes

Django does **not** serve static or uploaded media files when `DEBUG=False` (`urls.py` registers `MEDIA_URL` only in `DEBUG=True`). Run `collectstatic` using the `.env`-configured `STATIC_ROOT=/opt/drlms/shared/staticfiles`:

```bash
sudo -u drlms env ENV_FILE=/opt/drlms/shared/.env /opt/drlms/venv/bin/python /opt/drlms/current/manage.py collectstatic --noinput
```

- **Persistent Media**: Setting `MEDIA_ROOT=/opt/drlms/shared/media` ensures uploaded files survive code releases.
- **CDN Assets**: `templates/base.html` loads Bootstrap 5.3.3 CSS/JS and Bootstrap Icons 1.11.3 from `cdn.jsdelivr.net`, so client browsers need outbound HTTPS access to `cdn.jsdelivr.net`.

---

## 7. Systemd Service (Gunicorn) & Nginx Reverse Proxy

Create `/etc/systemd/system/drlms.service`:

```ini
[Unit]
Description=DRLMS Gunicorn Daemon
After=network.target postgresql.service

[Service]
User=drlms
Group=www-data
RuntimeDirectory=drlms
RuntimeDirectoryMode=0755
WorkingDirectory=/opt/drlms/current
Environment="DJANGO_ENV=production"
EnvironmentFile=/opt/drlms/shared/.env
ExecStart=/opt/drlms/venv/bin/gunicorn drlms_project.wsgi:application \
  --bind unix:/run/drlms/gunicorn.sock \
  --workers 3 \
  --timeout 60 \
  --access-logfile - \
  --error-logfile -
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Bind Gunicorn only to the local Unix socket (`unix:/run/drlms/gunicorn.sock`) so external clients cannot spoof `X-Forwarded-Proto`.

Configure `/etc/nginx/sites-available/drlms`:

```nginx
server {
    listen 80;
    server_name drlms.example.edu;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name drlms.example.edu;

    location /static/ {
        alias /opt/drlms/shared/staticfiles/;
        access_log off;
        expires 30d;
    }

    location /media/ {
        alias /opt/drlms/shared/media/;
        add_header X-Content-Type-Options nosniff always;
    }

    location / {
        proxy_pass http://unix:/run/drlms/gunicorn.sock;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }
}
```

---

## 8. Service Startup & Final Verification

Enable and start Gunicorn, validate Nginx syntax, reload Nginx, and smoke-test the live endpoints:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now drlms
sudo systemctl status drlms --no-pager
sudo nginx -t && sudo systemctl reload nginx
curl -sSI https://drlms.example.edu/ | head -n 10
```
