#!/usr/bin/env bash
# Idempotent deployment script for DeepDive Download Portal + Analytics Server
# Mounts under /deepdive/ on www.apidetect.top without disturbing the root site.
# Usage:
#   DEEPDIVE_ADMIN_PASSWORD='your-strong-password' bash deploy_apidetect.sh
set -euo pipefail

if [ -z "${DEEPDIVE_ADMIN_PASSWORD:-}" ]; then
  echo "ERROR: DEEPDIVE_ADMIN_PASSWORD must be set in environment." >&2
  exit 1
fi

SITE_DIR="/opt/deepdive-site"
PORT="8790"
VHOST="/www/server/panel/vhost/nginx/www.apidetect.top.conf"
REPO_RAW="https://raw.githubusercontent.com/Ray-zuo/DeepDive/main/website"
EXE_URL="https://github.com/Ray-zuo/DeepDive/releases/download/v0.2.0/DeepDive.exe"

mkdir -p "$SITE_DIR/assets" "$SITE_DIR/downloads" "$SITE_DIR/data"

# Pick best Python 3 binary (prefer Baota pyenv Python 3.7+ on CentOS 7)
PY_BIN=""
for cand in /www/server/panel/pyenv/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [ -x "$cand" ]; then
    PY_BIN="$cand"
    break
  fi
done
if [ -z "$PY_BIN" ]; then
  echo "ERROR: python3 not found" >&2
  exit 1
fi
echo "[deploy] Using Python: $PY_BIN ($($PY_BIN --version 2>&1))"

fetch_file() {
  local rel="$1"
  local dst="$2"
  for base in \
    "https://raw.githubusercontent.com/Ray-zuo/DeepDive/main/website" \
    "https://ghfast.top/https://raw.githubusercontent.com/Ray-zuo/DeepDive/main/website" \
    "https://gh-proxy.com/https://raw.githubusercontent.com/Ray-zuo/DeepDive/main/website"; do
    if curl -fsSL --connect-timeout 15 --max-time 60 "$base/$rel" -o "$dst.tmp" && [ -s "$dst.tmp" ]; then
      mv -f "$dst.tmp" "$dst"
      echo "[deploy] Fetched $rel from $base"
      return 0
    fi
  done
  echo "ERROR: Failed to fetch $rel" >&2
  return 1
}

fetch_file "server.py" "$SITE_DIR/server.py"
fetch_file "index.html" "$SITE_DIR/index.html"
fetch_file "admin.html" "$SITE_DIR/admin.html"
fetch_file "assets/deepdive-icon.png" "$SITE_DIR/assets/deepdive-icon.png"
fetch_file "assets/deepdive.ico" "$SITE_DIR/assets/deepdive.ico"
chmod +x "$SITE_DIR/server.py"

# Write secrets strictly into root-only env file (mode 600)
COOKIE_SECRET="$($PY_BIN -c 'import secrets; print(secrets.token_hex(32))')"
cat > "$SITE_DIR/.env" <<EOF
DEEPDIVE_HOST=127.0.0.1
DEEPDIVE_PORT=$PORT
DEEPDIVE_VERSION=v0.2.0
DEEPDIVE_DATA_DIR=$SITE_DIR/data
DEEPDIVE_DOWNLOAD_DIR=$SITE_DIR/downloads
DEEPDIVE_ADMIN_PASSWORD=$DEEPDIVE_ADMIN_PASSWORD
DEEPDIVE_COOKIE_SECRET=$COOKIE_SECRET
EOF
chmod 600 "$SITE_DIR/.env"

# Install and start systemd service
cat > /etc/systemd/system/deepdive-site.service <<EOF
[Unit]
Description=DeepDive Download Portal & Analytics Server
After=network.target

[Service]
Type=simple
WorkingDirectory=$SITE_DIR
EnvironmentFile=$SITE_DIR/.env
ExecStart=$PY_BIN $SITE_DIR/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable deepdive-site.service
systemctl restart deepdive-site.service
sleep 1
curl -fsS "http://127.0.0.1:$PORT/healthz"
echo ""

# Inject /deepdive/ location block idempotently into www.apidetect.top.conf
if [ -f "$VHOST" ]; then
  cp -a "$VHOST" "$VHOST.bak.$(date +%Y%m%d%H%M%S)"
  $PY_BIN - "$VHOST" "$PORT" <<'PYEOF'
import pathlib, re, sys

vhost = pathlib.Path(sys.argv[1])
port = sys.argv[2]
txt = vhost.read_text(encoding="utf-8", errors="ignore")

START = "    # >>> DEEPDIVE_DOWNLOAD_PORTAL >>>"
END = "    # <<< DEEPDIVE_DOWNLOAD_PORTAL <<<"
BLOCK = f"""{START}
    location = /deepdive {{
        return 301 /deepdive/;
    }}
    location ^~ /deepdive/ {{
        proxy_pass http://127.0.0.1:{port}/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }}
{END}"""

# Remove existing managed block if re-deploying
pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
if pattern.search(txt):
    txt = pattern.sub(lambda _m: BLOCK, txt)
else:
    # Insert right before the final closing brace of the server {} block
    idx = txt.rfind("}")
    assert idx != -1, "Invalid nginx vhost file"
    txt = txt[:idx] + "\n" + BLOCK + "\n" + txt[idx:]

vhost.write_text(txt, encoding="utf-8")
print("[deploy] Updated", vhost)
PYEOF

  # Ensure both nginx binary locations work (Baota uses /www/server/nginx/sbin/nginx)
  NGINX_BIN="$(command -v nginx || echo /www/server/nginx/sbin/nginx)"
  "$NGINX_BIN" -t
  "$NGINX_BIN" -s reload
  echo "[deploy] Nginx reloaded cleanly!"
else
  echo "WARNING: $VHOST not found!" >&2
fi

# Download DeepDive.exe onto server for high-speed China direct downloads
if [ ! -s "$SITE_DIR/downloads/DeepDive.exe" ] || [ "$(stat -c%s "$SITE_DIR/downloads/DeepDive.exe" 2>/dev/null || echo 0)" -lt 100000000 ]; then
  echo "[deploy] Downloading DeepDive.exe (143 MB) to server..."
  for url in \
    "$EXE_URL" \
    "https://ghfast.top/$EXE_URL" \
    "https://gh-proxy.com/$EXE_URL"; do
    echo "[deploy] Trying $url ..."
    if curl -fL --connect-timeout 20 --max-time 600 "$url" -o "$SITE_DIR/downloads/DeepDive.exe.tmp"; then
      sz="$(stat -c%s "$SITE_DIR/downloads/DeepDive.exe.tmp" 2>/dev/null || echo 0)"
      if [ "$sz" -gt 100000000 ]; then
        mv -f "$SITE_DIR/downloads/DeepDive.exe.tmp" "$SITE_DIR/downloads/DeepDive.exe"
        echo "[deploy] DeepDive.exe ready ($sz bytes)!"
        break
      fi
    fi
    rm -f "$SITE_DIR/downloads/DeepDive.exe.tmp"
  done
fi

ls -lh "$SITE_DIR/downloads/DeepDive.exe" 2>/dev/null || echo "[deploy] Note: DeepDive.exe not cached locally yet (will redirect to GitHub Release)"
echo "=== DEPLOY_COMPLETE ==="
