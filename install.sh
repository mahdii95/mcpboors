#!/bin/bash
# Installs the TSE MCP servers (TSE Technical, TSETMC, Codal) behind a local HTTP bridge and a Cloudflare
# quick tunnel, as systemd services.
# Install:  curl -fsSL https://raw.githubusercontent.com/mahdii95/mcpboors/main/install.sh | sudo bash
set -euo pipefail
REPO="${TSE_REPO:-mahdii95/mcpboors}"; RAW="https://raw.githubusercontent.com/$REPO/main"
[ "$(id -u)" = 0 ] || { echo "Run as root: curl -fsSL $RAW/install.sh | sudo bash"; exit 1; }
U="${SUDO_USER:-}"; [ -z "$U" -o "$U" = root ] && U="$(logname 2>/dev/null || true)"; [ -z "$U" -o "$U" = root ] && U=mahdi
H="$(getent passwd "$U" | cut -d: -f6)"; id "$U" >/dev/null || { echo "User $U not found"; exit 1; }
D=/opt/tse-mcp; UVX="$H/.local/bin/uvx"
echo "== user: $U  home: $H"

echo "== 1/6 uv (from GitHub)"
if [ ! -x "$UVX" ]; then
  T=$(mktemp -d); curl -fsSL -m 120 -o "$T/uv.tgz" https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-unknown-linux-gnu.tar.gz
  tar -xzf "$T/uv.tgz" -C "$T"; install -d -o "$U" -g "$U" "$H/.local/bin"
  install -o "$U" -g "$U" -m 755 "$T"/uv-x86_64-unknown-linux-gnu/uv "$T"/uv-x86_64-unknown-linux-gnu/uvx "$H/.local/bin/"; rm -rf "$T"
fi
chown -R "$U:$U" "$H/.local"   # earlier versions created ~/.local as root
sudo -u "$U" "$UVX" --version

echo "== 2/6 bridge files"
install -d "$D"
for f in bridge.py tse_technical.py; do curl -fsSL -m 60 "$RAW/$f" -o "$D/$f"; done
TOKEN=$( [ -f "$D/token" ] && cat "$D/token" || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' )
echo "$TOKEN" > "$D/token"; chmod 600 "$D/token"
cat > "$D/config.json" <<JSON
{"token": "$TOKEN", "port": 8787, "servers": {
  "tse":    {"command": ["/usr/bin/python3", "$D/tse_technical.py"], "env": {"PYTHONIOENCODING": "utf-8"}},
  "tsetmc": {"command": ["$UVX", "tsetmc-mcp@0.2.3"]},
  "codal":  {"command": ["$UVX", "codal-mcp@0.2.6"]}
}}
JSON
chown -R "$U:$U" "$D"; chmod 600 "$D/config.json"

echo "== 3/6 download tsetmc-mcp and codal-mcp, test their network library"
sudo -u "$U" "$UVX" --from tsetmc-mcp@0.2.3 python -c "import tsetmc_mcp" && sudo -u "$U" "$UVX" --from codal-mcp@0.2.6 python -c "import codal_mcp"
sudo -u "$U" "$UVX" --from tsetmc-mcp@0.2.3 python -c "
from curl_cffi import requests as r
for u in ('https://cdn.tsetmc.com/api/MarketData/GetMarketOverview/1','https://search.codal.ir/api/search/v1/categories'):
    try: print('  ', u.split('/')[2], r.get(u, impersonate='chrome', timeout=15).status_code)
    except Exception as e: print('  ', u.split('/')[2], 'FAILED', type(e).__name__)
" || true

echo "== 4/6 bridge service"
cat > /etc/systemd/system/tse-mcp.service <<UNIT
[Unit]
Description=TSE MCP bridge (127.0.0.1:8787)
After=network-online.target
Wants=network-online.target
[Service]
User=$U
ExecStart=/usr/bin/python3 $D/bridge.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT

echo "== 5/6 cloudflared (from GitHub) and quick-tunnel service"
if ! command -v cloudflared >/dev/null; then
  curl -fsSL -m 180 -o /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
  dpkg -i /tmp/cloudflared.deb; rm -f /tmp/cloudflared.deb
fi
cloudflared --version
cat > /etc/systemd/system/tse-tunnel.service <<UNIT
[Unit]
Description=Cloudflare quick tunnel to the TSE MCP bridge
After=network-online.target tse-mcp.service
Wants=network-online.target
[Service]
ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate --protocol http2 --edge-ip-version 4 --url http://127.0.0.1:8787
Restart=always
RestartSec=10
[Install]
WantedBy=multi-user.target
UNIT
cat > /usr/local/bin/tse-urls <<'SH'
#!/bin/bash
# Prints the current connector URLs (the quick-tunnel address changes when the tunnel restarts).
T=$(sudo cat /opt/tse-mcp/token)
URL=$(sudo journalctl -u tse-tunnel --no-pager -o cat | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1)
[ -z "$URL" ] && { echo "No tunnel URL yet; check: sudo journalctl -u tse-tunnel -n 30"; exit 1; }
for s in tse tsetmc codal; do echo "$s: $URL/$T/$s"; done
SH
chmod 755 /usr/local/bin/tse-urls
systemctl daemon-reload
systemctl enable tse-mcp.service
systemctl restart tse-mcp.service
sleep 2
systemctl enable tse-tunnel.service && systemctl restart tse-tunnel.service

echo "== 6/6 self-test through the bridge"
for s in tse tsetmc codal; do
  R=$(curl -s -m 120 -X POST -H 'Content-Type: application/json' "http://127.0.0.1:8787/$TOKEN/$s" \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 -c "import sys,json; r=json.load(sys.stdin); print(len(r['result']['tools']),'tools') if 'result' in r else print('ERROR', r.get('error'))" 2>/dev/null || echo "no valid answer; see: sudo journalctl -u tse-mcp -n 30")
  echo "   $s: $R"
done
echo "   live data test (tse_indicators فولاد):"
curl -s -m 120 -X POST -H 'Content-Type: application/json' "http://127.0.0.1:8787/$TOKEN/tse" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"tse_indicators","arguments":{"symbol":"فولاد","recent":1}}}' | head -c 250; echo

echo "== waiting for the tunnel address..."
for i in $(seq 1 30); do tse-urls >/dev/null 2>&1 && break; sleep 2; done
echo; echo "================ CONNECTOR URLS (keep them private) ================"
tse-urls || true
echo "===================================================================="
echo "If the tunnel restarts, run 'tse-urls' to see the new addresses."
exit 0
