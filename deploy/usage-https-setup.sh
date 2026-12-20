#!/usr/bin/env bash
# One-time: publish the read-only usage API over HTTPS for the Biz Usage widget.
#   bash /opt/bizdocs-sentinel/deploy/usage-https-setup.sh [domain]
# With no domain it uses <server-ip>.sslip.io (free wildcard DNS) so Let's Encrypt
# can issue a real certificate without buying a domain. Opens ports 80 and 443.
# Caddy exposes ONLY /v1/usage and /healthz; everything else gets 404.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
[[ -f /etc/bizdocs-sentinel/usage-api.env ]] || { echo "Run 'sentinel-usage token' first."; exit 1; }

DOMAIN="${1:-}"
if [[ -z $DOMAIN ]]; then
  IP=$(curl -4 -fsS --max-time 10 https://api.ipify.org)
  DOMAIN="${IP//./-}.sslip.io"
fi
[[ $DOMAIN =~ ^[A-Za-z0-9.-]+$ ]] || { echo "Bad domain: $DOMAIN"; exit 1; }

DEBIAN_FRONTEND=noninteractive apt-get install -y -qq caddy >/dev/null
cat > /etc/caddy/Caddyfile <<CADDY
{
	admin off
}

$DOMAIN {
	@usage path /v1/usage /healthz
	handle @usage {
		reverse_proxy 127.0.0.1:8787
	}
	handle {
		respond 404
	}
	header {
		-Server
		Strict-Transport-Security "max-age=31536000"
	}
	log {
		output discard
	}
}
CADDY
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
systemctl enable -q caddy
systemctl restart caddy
echo "Widget URL: https://$DOMAIN/v1/usage"
echo "(If the server has a Hetzner Cloud firewall, allow TCP 80 and 443 there too.)"
