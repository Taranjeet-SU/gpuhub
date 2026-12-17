#!/usr/bin/env bash
# Open GPU Hub's LLM API (/gpuhub/v1/) to the internet; the rest of GPU Hub stays office-only.
# Every API call still needs a GPU Hub API key. Run: sudo bash ~/gpuhub/deploy/expose-llm-api.sh
# Undo: sudo cp /etc/nginx/sites-available/default.bak-llmapi-* /etc/nginx/sites-available/default && sudo systemctl reload nginx
set -euo pipefail
F=/etc/nginx/sites-available/default
if grep -q "location /gpuhub/v1/" "$F"; then echo "Already set up."; exit 0; fi
B="$F.bak-llmapi-$(date +%Y%m%d%H%M%S)"
cp -p "$F" "$B"
python3 - "$F" <<'EOF'
import sys
p = sys.argv[1]; s = open(p).read()
anchor = "    location = /gpuhub {"
assert anchor in s, "GPU Hub block not found"
block = '''    # LLM API only: open to everyone (API key required); the rest of /gpuhub/ stays office-only
    location /gpuhub/v1/ {
          proxy_pass http://127.0.0.1:8095;
          proxy_http_version 1.1;
          proxy_set_header Host $host;
          proxy_set_header X-Real-IP $remote_addr;
          proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
          proxy_set_header X-Forwarded-Proto $scheme;
          proxy_buffering off;                          # streamed responses
          proxy_request_buffering off;
          client_max_body_size 50m;                     # images in prompts
          proxy_read_timeout 600s;                      # long generations
          proxy_send_timeout 600s;
      }
'''
s = s.replace(anchor, block + anchor, 1)
open(p, "w").write(s)
EOF
if nginx -t; then
  systemctl reload nginx
  echo "Done. Test from outside the office: curl http://<this server's public IP>:7007/gpuhub/v1/models"
else
  cp -p "$B" "$F"; echo "nginx config test failed; restored $B, nothing changed."; exit 1
fi
