"""DNS resolver patch to bypass ISP DNS censorship and sinkholes on Binance endpoints."""

import socket
import json
import logging
from typing import List

logger = logging.getLogger(__name__)

_orig_getaddrinfo = socket.getaddrinfo

# Verified fallback CloudFront IPs for Binance endpoints
FALLBACK_IPS = {
    "fapi.binance.com": ["108.158.46.70", "108.158.46.63", "108.158.46.38", "108.158.46.23"],
    "api.binance.com": ["18.172.73.163", "18.172.73.181", "18.172.73.176"],
    "api1.binance.com": ["18.172.73.163", "18.172.73.181"],
    "api2.binance.com": ["18.172.73.163", "18.172.73.181"],
    "api3.binance.com": ["18.172.73.163", "18.172.73.181"],
}

_cache = dict(FALLBACK_IPS)


def resolve_doh(hostname: str) -> List[str]:
    import urllib.request
    try:
        url = f"https://dns.google/resolve?name={hostname}&type=A"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode())
            ips = [ans["data"] for ans in data.get("Answer", []) if ans.get("type") == 1]
            if ips:
                return ips
    except Exception as e:
        logger.debug(f"DoH query failed for {hostname}: {e}")
    return FALLBACK_IPS.get(hostname, [])


def custom_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if isinstance(host, str) and ("binance.com" in host or host in FALLBACK_IPS):
        ips = _cache.get(host)
        if not ips:
            ips = resolve_doh(host)
            if ips:
                _cache[host] = ips
        if ips:
            # Resolve using the clean IP
            target_ip = ips[0]
            return _orig_getaddrinfo(target_ip, port, family, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


def patch_dns():
    """Apply monkeypatch to socket.getaddrinfo."""
    if socket.getaddrinfo != custom_getaddrinfo:
        socket.getaddrinfo = custom_getaddrinfo
        print("[DNS_FIX] Patched socket.getaddrinfo for Binance domains.")
