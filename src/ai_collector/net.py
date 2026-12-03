"""Bezpieczne pobieranie adresów pochodzących z obcych treści (ochrona przed SSRF).

Adresy stron narzędzi podaje Gemini na podstawie opisów filmów, a więc pośrednio obcy ludzie.
Bez tej kontroli spreparowany film mógłby skłonić bota do pobrania adresu z sieci lokalnej
(router, panel serwera, metadane chmury). Dlatego:
- tylko http/https, bez danych logowania w adresie,
- każdy adres IP, na który rozwiązuje się nazwa, musi być publiczny (is_global),
- przekierowania są śledzone ręcznie i każde przechodzi tę samą kontrolę.
Pozostałe ryzyko: DNS rebinding między sprawdzeniem a połączeniem (mało prawdopodobne, wymaga
kontroli nad serwerem DNS domeny; odpowiedź i tak trafia tylko do Gemini jako dane).
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 5


class BlockedURL(ValueError):
    """Adres niedozwolony (nie-http(s) albo prowadzi do sieci prywatnej)."""


def resolve(host: str) -> list[str]:
    """Wszystkie adresy IP nazwy (osobna funkcja, żeby testy mogły ją podmienić)."""
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedURL(f"niedozwolony schemat: {parts.scheme or '(brak)'}")
    if parts.username or parts.password:
        raise BlockedURL("adres z danymi logowania")
    host = parts.hostname
    if not host:
        raise BlockedURL("brak nazwy hosta")
    try:
        addrs = resolve(host)
    except OSError as exc:
        raise BlockedURL(f"nie można rozwiązać {host}: {exc}") from exc
    if not addrs:
        raise BlockedURL(f"brak adresów dla {host}")
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise BlockedURL(f"{host} → {ip}: adres niepubliczny")


def safe_get(http: httpx.Client, url: str) -> httpx.Response:
    """GET z kontrolą adresu i każdego przekierowania (klient może mieć follow_redirects=True — tu wyłączamy)."""
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url)
        r = http.get(url, follow_redirects=False)
        if not r.is_redirect:
            return r
        loc = r.headers.get("location")
        if not loc:
            return r
        url = urljoin(str(r.url), loc)
    raise BlockedURL(f"za dużo przekierowań (>{MAX_REDIRECTS})")
