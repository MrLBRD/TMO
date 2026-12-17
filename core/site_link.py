"""Client signé TMO → WCBM (routes REST `wcbm-tmo/v1`, vidéo de préparation à la demande).

Contrat : wc-better-management, notes/specs/tmo-video-a-la-demande-2026-12-14.md §3 et §4.
- Requête : HMAC-SHA256(secret, "TMO1\\n" + METHOD + "\\n" + route + "\\n" + ts_ms + "\\n" + sha256(corps)).
- Réponse : HMAC-SHA256(secret, "WCBM1\\n" + ts_ms de la requête + "\\n" + sha256(corps de la réponse)) ;
  toute réponse 2xx non signée ou mal signée est rejetée.
- HTTPS seulement (http://localhost|127.0.0.1 en mode dev explicite), certificat vérifié,
  jamais de redirection suivie, une requête à la fois, au moins 1 s entre deux.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

NAMESPACE = "/wcbm-tmo/v1"
MIN_REQUEST_INTERVAL_S = 1.0
MAX_RESPONSE_BYTES = 1024 * 1024
TIMEOUT = (10, 60)
DEV_HOSTS = ("localhost", "127.0.0.1")

KEY_ID_RE = re.compile(r"^[a-z0-9]{8}$")
SECRET_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PAIR_CODE_RE = re.compile(r"^([A-Z0-9]{4})-?([A-Z0-9]{4})-?([A-Z0-9]{4})$")
PAIR_QR_PREFIX = "TMOPAIR:"

_DPAPI_PREFIX = "dpapi:"
_PLAIN_PREFIX = "b64:"


class SiteError(Exception):
    """Échec d'un échange avec le site. `kind` : network, redirect, signature, http, config."""

    def __init__(
        self,
        kind: str,
        message: str,
        status: int | None = None,
        code: str | None = None,
        server_time: int | None = None,
        signed: bool = False,
    ) -> None:
        super().__init__(message)
        self.signed = signed  # erreur signée par le site (§11.2) : seule celle-là déclenche une action
        self.kind = kind
        self.status = status
        self.code = code
        self.server_time = server_time


# ---------------------------------------------------------------------------
# Signature
# ---------------------------------------------------------------------------

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def secret_key(secret_hex: str) -> bytes:
    """Clé HMAC = les 32 octets du secret (transmis en hexadécimal par /pair)."""
    if not SECRET_HEX_RE.fullmatch(secret_hex or ""):
        raise ValueError("secret invalide")
    return bytes.fromhex(secret_hex)


def request_string(method: str, route: str, timestamp_ms: int, content_sha256: str) -> str:
    return f"TMO1\n{method.upper()}\n{route}\n{timestamp_ms}\n{content_sha256}"


def sign_request(key: bytes, method: str, route: str, timestamp_ms: int, body: bytes) -> tuple[str, str]:
    """Retourne (content_sha256, signature hex)."""
    content_sha = sha256_hex(body)
    sig = hmac.new(key, request_string(method, route, timestamp_ms, content_sha).encode(), hashlib.sha256)
    return content_sha, sig.hexdigest()


def response_signature(key: bytes, request_timestamp_ms: int, body: bytes) -> str:
    msg = f"WCBM1\n{request_timestamp_ms}\n{sha256_hex(body)}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def verify_response(key: bytes, request_timestamp_ms: int, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(response_signature(key, request_timestamp_ms, body), signature.strip().lower())


# ---------------------------------------------------------------------------
# Secret protégé (DPAPI sous Windows)
# ---------------------------------------------------------------------------

def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError("DPAPI a refusé l'opération")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect_secret(secret_hex: str, use_dpapi: bool | None = None) -> str:
    """Chiffre le secret pour config.json : DPAPI (portée utilisateur) sous Windows."""
    secret_key(secret_hex)
    if use_dpapi is None:
        use_dpapi = os.name == "nt"
    raw = secret_hex.encode()
    if use_dpapi:
        return _DPAPI_PREFIX + base64.b64encode(_dpapi(raw, protect=True)).decode()
    # shortcut: hors Windows (dev, tests) le secret est seulement encodé, TMO ne tourne en prod que sous Windows.
    return _PLAIN_PREFIX + base64.b64encode(raw).decode()


def unprotect_secret(stored: str, use_dpapi: bool | None = None) -> str:
    if use_dpapi is None:
        use_dpapi = os.name == "nt"
    stored = (stored or "").strip()
    if stored.startswith(_DPAPI_PREFIX) and use_dpapi:
        raw = _dpapi(base64.b64decode(stored[len(_DPAPI_PREFIX):]), protect=False)
    elif stored.startswith(_PLAIN_PREFIX) and not use_dpapi:
        raw = base64.b64decode(stored[len(_PLAIN_PREFIX):])
    else:
        # Sous Windows, un secret non protégé par DPAPI n'est jamais accepté.
        raise ValueError("secret du poste illisible")
    secret_hex = raw.decode()
    secret_key(secret_hex)
    return secret_hex


# ---------------------------------------------------------------------------
# URL du site
# ---------------------------------------------------------------------------

def check_site_url(site_url: str, dev: bool = False) -> str:
    """Base de l'API (sans « / » final). HTTPS imposé, sauf http://localhost en mode dev explicite."""
    url = (site_url or "").strip().rstrip("/")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        raise SiteError("config", "URL du site invalide")
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and dev and host in DEV_HOSTS:
        return url
    raise SiteError("config", "URL du site : HTTPS obligatoire")


def normalize_pair_code(raw: str) -> str | None:
    """`TMOPAIR:XXXX-XXXX-XXXX`, `XXXX-XXXX-XXXX` ou `XXXXXXXXXXXX` → `XXXX-XXXX-XXXX`."""
    text = (raw or "").strip().upper().replace(" ", "")
    if text.startswith(PAIR_QR_PREFIX):
        text = text[len(PAIR_QR_PREFIX):]
    m = PAIR_CODE_RE.fullmatch(text)
    return "-".join(m.groups()) if m else None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

# RLock : `_send` le tient de l'horodatage à la réponse (deux threads, vidéo et scan produit,
# ne doivent jamais envoyer leurs horodatages dans le désordre : le site y verrait un rejeu).
_throttle_lock = threading.RLock()
_last_request_at = [float("-inf")]


class SiteLink:
    def __init__(
        self,
        site_url: str,
        key_id: str,
        secret_hex: str,
        app_version: str,
        dev: bool = False,
        session: requests.Session | None = None,
    ) -> None:
        if not KEY_ID_RE.fullmatch(key_id or ""):
            raise SiteError("config", "clé du poste invalide")
        self.base = check_site_url(site_url, dev=dev)
        self.key_id = key_id
        self._key = secret_key(secret_hex)
        self.user_agent = f"TMO/{app_version}"
        self.session = session or requests.Session()
        self.min_interval = MIN_REQUEST_INTERVAL_S
        self.clock: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], None] = time.sleep
        self.wall_ms: Callable[[], int] = lambda: int(time.time() * 1000)
        self._last_ts = 0

    def post_json(self, route: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        return self._send(route, body, "application/json")

    def post_bytes_gzip_json(self, route: str, payload: dict[str, Any]) -> dict[str, Any]:
        """JSON compressé (journaux) : la signature couvre les octets compressés."""
        body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode(), mtime=0)
        return self._send(route, body, "application/gzip")

    def post_bytes(self, route: str, data: bytes) -> dict[str, Any]:
        return self._send(route, data, "application/octet-stream")

    def _send(self, route: str, body: bytes, content_type: str) -> dict[str, Any]:
        route = NAMESPACE + route
        with _throttle_lock:
            ts = max(self.wall_ms(), self._last_ts + 1)  # strictement croissant (anti-rejeu côté site)
            self._last_ts = ts
            content_sha, signature = sign_request(self._key, "POST", route, ts, body)
            headers = {
                "Content-Type": content_type,
                "User-Agent": self.user_agent,
                "X-TMO-Key": self.key_id,
                "X-TMO-Timestamp": str(ts),
                "X-TMO-Content-SHA256": content_sha,
                "X-TMO-Signature": signature,
            }
            status, resp_body, resp_headers = _post(
                self.session, self.base + "/wp-json" + route, body, headers, self.min_interval, self.clock, self.sleep
            )
        signed = verify_response(self._key, ts, resp_body, resp_headers.get("X-WCBM-Signature"))
        data = _json_or_empty(resp_body)
        if 200 <= status < 300:
            if not signed:
                raise SiteError("signature", "réponse du site non signée", status=status)
            if not isinstance(data, dict):
                raise SiteError("http", "réponse du site illisible", status=status)
            return data
        raise _http_error(status, data, signed)


def pair(
    site_url: str,
    code: str,
    label: str,
    app_version: str,
    dev: bool = False,
    session: requests.Session | None = None,
) -> tuple[str, str, int]:
    """Associe le poste : retourne (key_id, secret_hex, poll_seconds). Pas de signature possible ici
    (aucun secret encore) : seuls HTTPS et le code à usage unique protègent l'échange."""
    normalized = normalize_pair_code(code)
    if normalized is None:
        raise SiteError("config", "code d'association mal formé")
    base = check_site_url(site_url, dev=dev)
    body = json.dumps({"code": normalized, "label": label[:60]}, separators=(",", ":")).encode()
    headers = {"Content-Type": "application/json", "User-Agent": f"TMO/{app_version}"}
    status, resp_body, _ = _post(session or requests.Session(), base + "/wp-json" + NAMESPACE + "/pair", body, headers)
    data = _json_or_empty(resp_body)
    if not 200 <= status < 300:
        raise _http_error(status, data)
    key_id = str(data.get("key_id", "")) if isinstance(data, dict) else ""
    secret_hex = str(data.get("secret", "")) if isinstance(data, dict) else ""
    if not KEY_ID_RE.fullmatch(key_id) or not SECRET_HEX_RE.fullmatch(secret_hex):
        raise SiteError("http", "réponse d'association invalide", status=status)
    return key_id, secret_hex.lower(), clamp_poll_seconds(data.get("poll_seconds"))


def clamp_poll_seconds(value: Any, default: int = 120) -> int:
    try:
        return max(60, min(3600, int(value)))
    except (TypeError, ValueError):
        return default


def _post(
    session: requests.Session,
    url: str,
    body: bytes,
    headers: dict[str, str],
    min_interval: float = MIN_REQUEST_INTERVAL_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, bytes, Any]:
    with _throttle_lock:  # une requête à la fois, ≥ 1 s entre deux (prod mutualisée, IP déjà bannie une fois)
        wait = _last_request_at[0] + min_interval - clock()
        if wait > 0:
            sleep(wait)
        try:
            resp = session.post(
                url,
                data=body,
                headers=headers,
                timeout=TIMEOUT,
                allow_redirects=False,  # une redirection garderait les en-têtes X-TMO-* vers un autre hôte
                verify=True,
                stream=True,
            )
            try:
                if 300 <= resp.status_code < 400:
                    raise SiteError("redirect", "redirection refusée", status=resp.status_code)
                content = resp.raw.read(MAX_RESPONSE_BYTES + 1, decode_content=True) or b""
                if len(content) > MAX_RESPONSE_BYTES:
                    raise SiteError("http", "réponse trop grosse", status=resp.status_code)
                return resp.status_code, content, resp.headers
            finally:
                resp.close()
        except requests.RequestException as e:
            raise SiteError("network", f"site injoignable ({type(e).__name__})") from e
        finally:
            _last_request_at[0] = clock()


def _json_or_empty(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        return {}


def _http_error(status: int, data: Any, signed: bool = False) -> SiteError:
    data = data if isinstance(data, dict) else {}
    code = data.get("code")
    server_time: int | None = None
    try:
        server_time = int(data["server_time"]) if "server_time" in data else None
    except (TypeError, ValueError):
        server_time = None
    return SiteError(
        "http", f"HTTP {status}", status=status, code=str(code)[:40] if code else None,
        server_time=server_time, signed=signed,
    )
