"""EasyEDA/LCSC HTTP client using only urllib."""

import gzip
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.request
import warnings
from typing import Any, Dict, List, Optional, Tuple, Union

from . import disk_cache

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DNS cache — avoids repeated lookups that can trigger CDN rate-limiting.
# Transparent to urllib: SNI, Host headers, and cert verification all still
# use the original hostname.
#
# Two layers:
#   1. In-memory dict — avoids re-resolving within a single session.
#   2. Persistent JSON file — falls back to last known good IPs when DNS
#      fails entirely (e.g. CDN blocking automated lookups).
# ---------------------------------------------------------------------------
_dns_cache: Dict[tuple, list] = {}
_original_getaddrinfo = socket.getaddrinfo


def _dns_cache_path() -> str:
    """Path to the persistent DNS cache file."""
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Preferences/kicad")
    elif sys.platform == "win32":
        base = os.path.join(os.environ.get("APPDATA", ""), "kicad")
    else:
        base = os.path.expanduser("~/.config/kicad")
    return os.path.join(base, "jlcimport_dns_cache.json")


def _load_dns_cache() -> dict:
    """Load the persistent DNS cache from disk."""
    try:
        with open(_dns_cache_path(), encoding="utf-8") as f:
            return json.loads(f.read())
    except (OSError, ValueError):
        return {}


def _save_dns_cache(cache: dict) -> None:
    """Persist the DNS cache to disk."""
    path = _dns_cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except OSError:
        pass  # non-fatal — cache is best-effort


def _result_to_json(result: list) -> list:
    """Convert getaddrinfo result (list of tuples) to JSON-safe lists."""
    return [[fam, typ, proto, canon, list(addr)] for fam, typ, proto, canon, addr in result]


def _result_from_json(data: list) -> list:
    """Convert JSON lists back to getaddrinfo-style tuples."""
    return [(fam, typ, proto, canon, tuple(addr)) for fam, typ, proto, canon, addr in data]


def _cached_getaddrinfo(*args, **kwargs):
    key = (args, tuple(sorted(kwargs.items())))
    if key in _dns_cache:
        return _dns_cache[key]

    host = args[0] if args else ""
    try:
        result = _original_getaddrinfo(*args, **kwargs)
        _dns_cache[key] = result
        # Persist successful lookups keyed by hostname
        if host:
            disk = _load_dns_cache()
            disk[host] = _result_to_json(result)
            _save_dns_cache(disk)
        return result
    except socket.gaierror:
        # DNS failed — try the persistent cache
        if host:
            disk = _load_dns_cache()
            if host in disk:
                logger.debug("DNS lookup failed for %s, using cached address", host)
                result = _result_from_json(disk[host])
                _dns_cache[key] = result
                return result
        raise


socket.getaddrinfo = _cached_getaddrinfo

_CACERTS_PEM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cacerts.pem")

# Only the KiCad plugin loads the bundled cacerts.pem. KiCad's bundled Python
# can't see the OS certificate store, so it needs its own roots. Everywhere
# else (pip-installed CLI/GUI, the PyInstaller binaries) the OS store is used.
_USE_BUNDLED_CACERTS = False


def _bundled_ssl_context():
    """Context trusting only the bundled endpoint-specific root CAs."""
    import ssl

    if not os.path.isfile(_CACERTS_PEM):
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=_CACERTS_PEM)
    except Exception:
        logger.debug("TLS: cacerts.pem exists but failed to load", exc_info=True)
        return None
    logger.debug("TLS: using bundled cacerts.pem")
    return ctx


def _truststore_ssl_context():
    """Context that verifies through the OS trust store via truststore.

    truststore (Python 3.10+) calls the macOS Security framework, the Windows
    certificate store, or the Linux system CA files directly, so it works in
    frozen binaries whose OpenSSL can't find the system certificates.
    """
    import ssl

    try:
        import truststore
    except ImportError:
        return None
    try:
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        logger.debug("TLS: truststore available but failed to load", exc_info=True)
        return None
    logger.debug("TLS: using OS trust store via truststore")
    return ctx


def _populated_system_ssl_context():
    """System store context, but only when OpenSSL actually found CA certs."""
    import ssl

    try:
        ctx = ssl.create_default_context()
    except Exception:
        logger.debug("TLS: system certificate store unavailable", exc_info=True)
        return None
    if ctx.cert_store_stats().get("x509_ca", 0) == 0:
        logger.debug("TLS: system certificate store has no CA certificates loaded")
        return None
    logger.debug("TLS: using system certificate store")
    return ctx


def _certifi_ssl_context():
    """Context trusting certifi's Mozilla CA bundle, if certifi is installed."""
    import ssl

    try:
        import certifi
    except ImportError:
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        logger.debug("TLS: certifi available but failed to load", exc_info=True)
        return None
    logger.debug("TLS: using certifi CA bundle")
    return ctx


def _system_ssl_context():
    """System store context, even if OpenSSL found no CA certs up front."""
    import ssl

    try:
        ctx = ssl.create_default_context()
    except Exception:
        logger.debug("TLS: system certificate store unavailable", exc_info=True)
        return None
    logger.debug("TLS: using system certificate store")
    return ctx


def _make_ssl_context():
    """Create a verified SSL context from the best available CA source.

    Inside KiCad (after ``use_bundled_cacerts()``):
    1. Bundled cacerts.pem
    2. certifi
    3. System certificate store

    Everywhere else:
    1. OS trust store via truststore, if installed (the release binaries)
    2. System certificate store, if OpenSSL found CA certificates
    3. certifi
    4. System certificate store, unconditionally

    Returns None only if no certificate source is usable.
    """
    if _USE_BUNDLED_CACERTS:
        sources = (_bundled_ssl_context, _certifi_ssl_context, _system_ssl_context)
    else:
        sources = (
            _truststore_ssl_context,
            _populated_system_ssl_context,
            _certifi_ssl_context,
            _system_ssl_context,
        )
    for source in sources:
        ctx = source()
        if ctx is not None:
            return ctx
    return None


_SSL_CTX = None
_SSL_CTX_INITIALIZED = False
_SSL_AVAILABLE = None  # None = not yet checked


def _check_ssl_available():
    """Check whether the ssl module can actually be imported."""
    global _SSL_AVAILABLE
    if _SSL_AVAILABLE is None:
        try:
            import ssl as _ssl_test  # noqa: F811,F401

            _SSL_AVAILABLE = True
        except ImportError:
            _SSL_AVAILABLE = False
            logger.debug("ssl module unavailable — will use curl fallback")
    return _SSL_AVAILABLE


def _get_ssl_ctx():
    global _SSL_CTX, _SSL_CTX_INITIALIZED
    if not _SSL_CTX_INITIALIZED:
        if _check_ssl_available():
            _SSL_CTX = _make_ssl_context()
        _SSL_CTX_INITIALIZED = True
    return _SSL_CTX


def use_bundled_cacerts() -> None:
    """Verify TLS against the bundled cacerts.pem instead of the OS store.

    Called by the KiCad plugin at load time, because KiCad's bundled Python
    can't read the OS certificate store. The CLI and standalone GUI never call
    it.
    """
    global _USE_BUNDLED_CACERTS, _SSL_CTX, _SSL_CTX_INITIALIZED
    _USE_BUNDLED_CACERTS = True
    _SSL_CTX = None
    _SSL_CTX_INITIALIZED = False


# ---------------------------------------------------------------------------
# curl subprocess fallback — used when the ssl module cannot be loaded
# (e.g. OpenSSL version mismatch inside an AppImage).
# ---------------------------------------------------------------------------
_CURL_PATH: Optional[str] = None


def _get_curl_path() -> Optional[str]:
    """Lazily resolve and cache the path to the curl binary."""
    global _CURL_PATH
    if _CURL_PATH is None:
        _CURL_PATH = shutil.which("curl") or ""
    return _CURL_PATH or None


class _CurlResponse:
    """Minimal file-like response wrapper around curl output."""

    def __init__(self, data: bytes, status: int = 200, url: str = ""):
        self._data = data
        self.status = status
        self.url = url

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


def _curl_fetch(
    url: str, headers: dict = None, data: bytes = None, timeout: int = 30, insecure: bool = False
) -> _CurlResponse:
    """Fetch a URL using the system curl binary.

    Raises APIError on failure.
    """
    curl = _get_curl_path()
    if not curl:
        raise APIError("SSL module unavailable and curl not found on this system. Cannot make HTTPS requests.")
    # Write the HTTP status code to stderr via -w so it never gets
    # conflated with the response body on stdout.
    cmd = [curl, "-sS", "-L", "--max-time", str(timeout), "-o", "-", "-w", "%{stderr}%{http_code}"]
    if insecure:
        cmd.append("-k")
    if headers:
        for k, v in headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
    if data is not None:
        cmd.extend(["-X", "POST", "--data-binary", "@-"])
    cmd.append("--")
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd,
            input=data,
            capture_output=True,
            timeout=timeout + 5,
        )
    except FileNotFoundError as e:
        raise APIError("curl binary not found") from e
    except subprocess.TimeoutExpired as e:
        raise APIError(f"curl timed out fetching {url}") from e

    body = proc.stdout
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()

    # -w wrote the status code as the last token on stderr
    try:
        status = int(stderr.rsplit(None, 1)[-1]) if stderr else 0
    except (ValueError, IndexError):
        status = 0

    if proc.returncode != 0 or status == 0:
        raise APIError(f"curl error fetching {url}: {stderr}")

    if status >= 400:
        raise APIError(f"HTTP {status} fetching {url}")

    return _CurlResponse(body, status=status, url=url)


def validate_lcsc_id(lcsc_id: str) -> str:
    """Validate and normalize an LCSC part number.

    Raises ValueError if the ID doesn't match the expected C<digits> format.
    """
    lcsc_id = lcsc_id.strip().upper()
    if not lcsc_id.startswith("C"):
        lcsc_id = "C" + lcsc_id
    if not re.match(r"^C\d{1,12}$", lcsc_id):
        raise ValueError(f"Invalid LCSC part number: {lcsc_id}")
    return lcsc_id


EASYEDA_API = "https://easyeda.com/api"
EASYEDA_3D_BUCKET = "https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y"
EASYEDA_3D_API = "https://easyeda.com/analyzer/api/3dmodel"

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


class APIError(Exception):
    """Raised when an API call fails."""

    pass


class SSLCertError(APIError):
    """Raised when TLS certificate verification fails.

    This is a subclass of APIError so existing ``except APIError`` handlers
    still work as a fallback.  UIs can catch ``SSLCertError`` first to show
    a targeted warning and offer an ``--insecure`` override.
    """

    pass


_allow_unverified = False


def allow_unverified_ssl():
    """Enable unverified HTTPS for the remainder of this process.

    Once called, ``_urlopen`` will skip certificate verification.  The flag
    is write-once (False → True) and never reset, so it is safe under the
    GIL without additional locking.
    """
    global _allow_unverified
    _allow_unverified = True


def _urlopen(req, timeout=30):
    """Open a URL with certificate verification.

    Uses the best available verified SSL context (see ``_make_ssl_context``).
    Falls back to unverified HTTPS **only** when no CA source
    could be loaded at all, and emits a warning each time this happens.

    When the ssl module is entirely unusable (e.g. OpenSSL version mismatch
    in an AppImage), falls back to the system curl binary.

    When a verified context *is* available but the remote certificate cannot
    be validated, raises ``SSLCertError`` so the UI layer can decide how to
    handle it (e.g. prompt the user or accept ``--insecure``).

    If ``allow_unverified_ssl()`` has been called, all requests use an
    unverified context regardless of ``_SSL_CTX``.
    """
    if not _check_ssl_available():
        # ssl module broken — use curl fallback
        url = req.full_url if hasattr(req, "full_url") else str(req)
        headers = dict(getattr(req, "headers", {})) if hasattr(req, "headers") else {}
        # Also include unredirected headers (set via add_header / add_unredirected_header)
        if hasattr(req, "unredirected_hdrs"):
            headers.update(req.unredirected_hdrs)
        data = getattr(req, "data", None)
        return _curl_fetch(url, headers=headers, data=data, timeout=timeout, insecure=_allow_unverified)

    import ssl

    if _allow_unverified:
        return urllib.request.urlopen(req, timeout=timeout, context=ssl._create_unverified_context())

    ctx = _get_ssl_ctx()
    if ctx is not None:
        try:
            return urllib.request.urlopen(req, timeout=timeout, context=ctx)
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError):
                raise SSLCertError(
                    f"TLS certificate verification failed: {e.reason}. "
                    "A proxy or firewall may be intercepting HTTPS traffic. "
                    "Use --insecure to bypass certificate checks."
                ) from e
            raise

    warnings.warn(
        "No TLS certificate source available — using unverified HTTPS. "
        "Run 'python -m kicad_jlcimport.easyeda.fetch_cacerts' to fix this.",
        stacklevel=2,
    )
    return urllib.request.urlopen(req, timeout=timeout, context=ssl._create_unverified_context())


def _get_json(url: str) -> Any:
    """Fetch JSON from a URL."""
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        with _urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except APIError:
        raise  # curl fallback already wraps errors as APIError
    except urllib.error.HTTPError as e:
        raise APIError(f"HTTP {e.code} fetching {url}") from e
    except urllib.error.URLError as e:
        raise APIError(f"Network error fetching {url}: {e.reason}") from e
    return data


def fetch_component_uuids(lcsc_id: str) -> List[Dict[str, Any]]:
    """Get component UUIDs from LCSC part number.

    Returns list of dicts with 'component_uuid' keys.
    Last entry is footprint, earlier entries are symbol parts.
    Cached on disk (see :mod:`.disk_cache`).
    """
    cached = disk_cache.get("uuids", lcsc_id)
    if cached:
        return cached
    url = f"{EASYEDA_API}/products/{lcsc_id}/svgs"
    data = _get_json(url)
    if not data.get("success") or not data.get("result"):
        raise APIError(f"No component found for {lcsc_id}")
    disk_cache.put("uuids", lcsc_id, data["result"])
    return data["result"]


def fetch_component_data(uuid: str) -> Dict[str, Any]:
    """Get component shape data by UUID (cached on disk, see :mod:`.disk_cache`)."""
    cached = disk_cache.get("components", uuid)
    if cached:
        return cached
    url = f"{EASYEDA_API}/components/{uuid}"
    data = _get_json(url)
    if not data.get("result"):
        raise APIError(f"No data for component UUID {uuid}")
    disk_cache.put("components", uuid, data["result"])
    return data["result"]


JLCPCB_SEARCH_API = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
# The search API returns an empty page, with a total of 0, for any pageSize
# above 100, so a larger request is split into pages of this size.
JLCPCB_MAX_PAGE_SIZE = 100
# How many results the UIs ask for in one search; their stock and type
# filters then narrow these down.
SEARCH_RESULT_LIMIT = 500


def search_components(
    keyword: str, page: int = 1, page_size: int = 10, part_type: Optional[str] = None
) -> Dict[str, Any]:
    """Search JLCPCB parts library.

    Args:
        keyword: Search term
        page: Page number (1-based), in pages of ``page_size`` results
        page_size: Results per page. JLCPCB serves at most
            :data:`JLCPCB_MAX_PAGE_SIZE` per request, so a larger page is
            fetched in pieces: the first request alone, then, only if the
            search has more matches, the rest in parallel. If one of those
            fails, the results before it are returned. A part the ranking
            repeats across two pages is listed once, so a page can come
            back one or two results short.
        part_type: Filter by "base" or "expand" (None = all)

    Returns dict with 'total' and 'results' list. Each result has:
        lcsc, name, model, brand, package, category, stock, type, price, description
    """
    page = max(page, 1)
    if page_size <= JLCPCB_MAX_PAGE_SIZE:
        total, results = _search_jlcpcb_page(keyword, page, page_size, part_type)
        return {"total": len(results) if total is None else total, "results": results}

    offset = (page - 1) * page_size
    first = offset // JLCPCB_MAX_PAGE_SIZE + 1
    last = (offset + page_size - 1) // JLCPCB_MAX_PAGE_SIZE + 1
    total, results = _search_jlcpcb_page(keyword, first, JLCPCB_MAX_PAGE_SIZE, part_type)
    if len(results) < JLCPCB_MAX_PAGE_SIZE:
        last = first  # a short page is the last one
    elif total is not None:
        # Pages past the last match would come back empty; don't ask for them.
        last = min(last, math.ceil(total / JLCPCB_MAX_PAGE_SIZE))
    results.extend(_fetch_jlcpcb_pages(keyword, list(range(first + 1, last + 1)), part_type))

    # The ranking can shift between requests, repeating a part on two pages.
    seen = set()
    unique = []
    for result in results:
        code = result["lcsc"]
        if code and code in seen:
            continue
        seen.add(code)
        unique.append(result)
    skip = offset % JLCPCB_MAX_PAGE_SIZE
    return {
        "total": len(unique) if total is None else total,
        "results": unique[skip : skip + page_size],
    }


def _fetch_jlcpcb_pages(keyword: str, pages: List[int], part_type: Optional[str]) -> List[Dict[str, Any]]:
    """Fetch several full pages of a JLCPCB search in parallel, in order.

    Each page runs on a daemon thread, so a search still in flight never
    holds up the interpreter's exit, as ThreadPoolExecutor's workers would.
    If a page fails, the failure is logged and only the pages before it are
    returned, so the results stay an unbroken run of the ranking; the pages
    still in flight after it are not waited for.
    """
    outcomes: List[Union[List[Dict[str, Any]], Exception, None]] = [None] * len(pages)

    def fetch(index: int, api_page: int) -> None:
        try:
            outcomes[index] = _search_jlcpcb_page(keyword, api_page, JLCPCB_MAX_PAGE_SIZE, part_type)[1]
        except Exception as e:  # logged by the joining thread below
            outcomes[index] = e

    threads = [
        threading.Thread(target=fetch, args=(i, p), name=f"jlcpcb-search-page-{p}", daemon=True)
        for i, p in enumerate(pages)
    ]
    for thread in threads:
        thread.start()
    results: List[Dict[str, Any]] = []
    for index, (api_page, thread) in enumerate(zip(pages, threads)):
        thread.join()
        outcome = outcomes[index]
        if not isinstance(outcome, list):
            logger.warning(
                "JLCPCB search page %d failed; keeping the %d results before it: %s", api_page, len(results), outcome
            )
            break
        results.extend(outcome)
    return results


def _search_jlcpcb_page(
    keyword: str, page: int, page_size: int, part_type: Optional[str]
) -> Tuple[Optional[int], List[Dict[str, Any]]]:
    """Fetch one page (at most :data:`JLCPCB_MAX_PAGE_SIZE`) of a JLCPCB search.

    Returns the search's total match count, or None if JLCPCB gave none
    usable, and this page's results.
    """
    payload = {
        "keyword": keyword,
        "currentPage": page,
        "pageSize": page_size,
    }
    if part_type:
        payload["componentLibraryType"] = part_type

    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        JLCPCB_SEARCH_API,
        data=data,
        headers={
            **_HEADERS,
            "Content-Type": "application/json",
            "Origin": "https://jlcpcb.com",
            "Referer": "https://jlcpcb.com/parts",
        },
    )
    try:
        with _urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except APIError:
        raise  # curl fallback already wraps errors as APIError
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise APIError(f"Search failed: {e}") from e

    # A failed request can still come back as HTTP 200, with
    # ``success: false`` and no data; that is an error, not "no results".
    if not isinstance(raw, dict) or raw.get("success") is False or raw.get("code", 200) != 200:
        message = raw.get("message") if isinstance(raw, dict) else None
        code = raw.get("code") if isinstance(raw, dict) else None
        raise APIError(f"Search failed: {message or 'JLCPCB returned an error'} (code {code})")

    page_info = raw.get("data") or {}
    page_info = page_info.get("componentPageInfo") or {}
    try:
        total: Optional[int] = int(page_info["total"])
    except (KeyError, TypeError, ValueError):
        total = None  # unknown; callers fall back to what they received
    items = page_info.get("list") or []

    results = []
    for item in items:
        prices = item.get("componentPrices", [])
        unit_price = prices[0]["productPrice"] if prices else None
        lcsc_code = item.get("componentCode", "")
        url = item.get("lcscGoodsUrl") or ""
        if not url and lcsc_code and not lcsc_code.startswith("C99"):
            url = f"https://www.lcsc.com/product-detail/{lcsc_code}.html"
        results.append(
            {
                "lcsc": lcsc_code,
                "name": item.get("componentName", ""),
                "model": item.get("componentModelEn", ""),
                "brand": item.get("componentBrandEn", ""),
                "package": item.get("componentSpecificationEn", ""),
                "category": item.get("componentTypeEn", ""),
                "stock": item.get("stockCount", 0),
                "type": "Basic" if item.get("componentLibraryType") == "base" else "Extended",
                # Preferred Extended: no feeder loading fee on Economic PCBA.
                "preferred": bool(item.get("preferredComponentFlag")),
                "price": unit_price,
                "price_breaks": _price_breaks(prices),
                "description": item.get("describe", ""),
                "url": url,
                "datasheet": item.get("dataManualUrl", ""),
            }
        )

    return total, results


def _price_breaks(prices: List[Dict[str, Any]]) -> List[tuple]:
    """Convert JLCPCB ``componentPrices`` into sorted ``(min_qty, unit_price)`` tuples."""
    breaks = []
    for p in prices or []:
        price = p.get("productPrice")
        if price is None:
            continue
        try:
            breaks.append((int(p.get("startNumber") or 1), float(price)))
        except (TypeError, ValueError):
            continue
    return sorted(breaks)


def lookup_part(lcsc_id: str) -> Optional[Dict[str, Any]]:
    """Look up a single part in the JLCPCB assembly library by exact LCSC number.

    Searches for the part number and returns the result whose ``lcsc`` field
    matches exactly (same schema as :func:`search_components` results), or
    None when JLCPCB does not list the part.  Raises APIError on failure.
    """
    lcsc_id = validate_lcsc_id(lcsc_id)
    for item in search_components(lcsc_id, page_size=10)["results"]:
        if (item.get("lcsc") or "").upper() == lcsc_id:
            return item
    return None


SZLCSC_SEARCH_API = "https://so.szlcsc.com/query/product"
SZLCSC_ATTA_BASE = "https://atta.szlcsc.com"

_SMT_LABEL_MAP = {
    "SMT基础库": "Basic",
    "SMT扩展库": "Extended",
}


def _extract_cn_datasheet(pv: dict) -> str:
    """Extract datasheet PDF URL from SZLCSC fileTypeVOList."""
    for ft in pv.get("fileTypeVOList") or []:
        if ft.get("fileType") == "pdf_property":
            details = ft.get("detailVOList") or []
            if details:
                rel = details[0].get("fileUrl", "")
                if rel and rel.startswith("/"):
                    return f"{SZLCSC_ATTA_BASE}{rel}"
    return ""


def search_components_cn(keyword: str, page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    """Search the domestic Chinese SZLCSC (立创商城) parts library.

    Uses the same return format as :func:`search_components` so callers can
    swap between international and Chinese endpoints transparently.

    Args:
        keyword: Search term.
        page: Logical page number (1-based).
        page_size: Desired number of results.

    Returns dict with 'total' and 'results' list (same schema as
    :func:`search_components`).
    """
    # CN API returns max 30 items per request; cap total to avoid excessive
    # sequential calls (e.g. page_size=500 would need 17 round-trips).
    page_size = min(page_size, 100)
    max_apipage = 30
    pages_needed = math.ceil(page_size / max_apipage)
    start_page = (page - 1) * pages_needed + 1

    all_items: list = []
    total = 0

    for i in range(pages_needed):
        current_p = start_page + i
        req_data = {
            "currentPage": current_p,
            "pageSize": max_apipage,
            "keyword": keyword,
            "sortNumber": 0,
            "spotFilter": 1,
            "discountFilter": 1,
            "hasDataFile": False,
        }
        data = json.dumps(req_data).encode()
        req = urllib.request.Request(
            SZLCSC_SEARCH_API,
            data=data,
            headers={
                **_HEADERS,
                "Content-Type": "application/json",
                "Origin": "https://so.szlcsc.com",
                "Referer": "https://so.szlcsc.com/global.html",
            },
        )
        try:
            with _urlopen(req, timeout=15) as resp:
                raw_bytes = resp.read()
                if raw_bytes[:2] == b"\x1f\x8b":
                    raw_bytes = gzip.decompress(raw_bytes)
                raw = json.loads(raw_bytes.decode("utf-8"))
        except APIError:
            raise
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            raise APIError(f"Search failed: {e}") from e

        search_result = raw.get("result", {}).get("searchResult", {})
        total = search_result.get("totalCount", 0)
        items = search_result.get("productRecordList") or []

        all_items.extend(items)
        if len(items) < max_apipage:
            break  # no more pages

    results = []
    for item in all_items[:page_size]:
        pv = item.get("productVO", {})
        # Price: first entry from productPriceList
        price_list = pv.get("productPriceList") or []
        unit_price = price_list[0].get("productPrice") if price_list else None

        # Map Chinese SMT labels to Basic/Extended
        smt_label = pv.get("smtLabel", "")
        part_type = _SMT_LABEL_MAP.get(smt_label, "Extended")

        product_id = pv.get("productId", "")
        results.append(
            {
                "lcsc": pv.get("productCode", ""),
                "name": pv.get("productName", ""),
                "model": pv.get("productModel", ""),
                "brand": pv.get("productGradePlateName", ""),
                "package": pv.get("encapsulationModel", ""),
                "category": pv.get("productType", ""),
                "stock": pv.get("stockNumber", 0),
                "type": part_type,
                "price": unit_price,
                "currency": "¥",
                "description": pv.get("productName", ""),
                "url": f"https://item.szlcsc.com/{product_id}.html" if product_id else "",
                "datasheet": _extract_cn_datasheet(pv),
                "image_url": pv.get("bigImageUrl", ""),
            }
        )

    return {"total": total, "results": results}


def filter_by_min_stock(results: list, min_stock: int) -> list:
    """Filter search results by minimum stock count.

    Args:
        results: List of result dicts from search_components()
        min_stock: Minimum stock threshold (0 means no filter)

    Returns filtered list (original list unchanged).
    """
    if min_stock <= 0:
        return list(results)
    return [r for r in results if r.get("stock") and r["stock"] >= min_stock]


def filter_by_type(results: list, part_type: str) -> list:
    """Filter search results by part type.

    Args:
        results: List of result dicts from search_components()
        part_type: "Basic", "Extended", or None/empty for all

    Returns filtered list (original list unchanged).
    """
    if not part_type:
        return list(results)
    return [r for r in results if r.get("type") == part_type]


_ALLOWED_IMAGE_HOSTS = (
    "jlcpcb.com",
    "www.jlcpcb.com",
    "lcsc.com",
    "www.lcsc.com",
)

_ALLOWED_DIRECT_IMAGE_HOSTS = ("alimg.szlcsc.com",)


def fetch_product_image(lcsc_url: str, direct_image_url: str = "") -> Optional[bytes]:
    """Fetch product image. Returns image bytes or None.

    If *direct_image_url* is provided (e.g. from the CN search API's
    ``bigImageUrl``), it is fetched directly — no HTML scraping needed.
    Otherwise, *lcsc_url* is loaded as an HTML page and scraped for an
    ``assets.lcsc.com`` image URL (the international path).
    """
    if direct_image_url:
        return _fetch_direct_image(direct_image_url)

    if not lcsc_url:
        return None
    # SSRF protection: only allow fetching from known LCSC/JLCPCB domains
    try:
        from urllib.parse import urlparse

        parsed = urlparse(lcsc_url)
        if parsed.hostname not in _ALLOWED_IMAGE_HOSTS:
            return None
        if parsed.scheme not in ("http", "https"):
            return None
    except Exception:
        return None

    req = urllib.request.Request(
        lcsc_url,
        headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with _urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, APIError):
        return None

    # Find product image URL on international LCSC CDN
    match = re.search(r'https://assets\.lcsc\.com/images/lcsc/900x900/[^\s"<>]+', html)
    if not match:
        return None

    img_url = match.group(0)
    if not img_url.startswith("https://assets.lcsc.com/"):
        return None
    req2 = urllib.request.Request(
        img_url,
        headers={
            "User-Agent": _UA,
            "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": lcsc_url,
        },
    )
    try:
        with _urlopen(req2, timeout=10) as resp:
            return resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, APIError):
        return None


def _fetch_direct_image(image_url: str) -> Optional[bytes]:
    """Fetch an image directly from a CDN URL (e.g. alimg.szlcsc.com)."""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(image_url)
        if parsed.hostname not in _ALLOWED_DIRECT_IMAGE_HOSTS:
            return None
        if parsed.scheme not in ("http", "https"):
            return None
    except Exception:
        return None

    req = urllib.request.Request(
        image_url,
        headers={
            "User-Agent": _UA,
            "Accept": "image/jpeg,image/png,image/*;q=0.8,*/*;q=0.5",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with _urlopen(req, timeout=10) as resp:
            return resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, APIError):
        return None


def download_step(uuid_3d: str) -> Optional[bytes]:
    """Download STEP file binary for a 3D model UUID."""
    url = f"{EASYEDA_3D_BUCKET}/{uuid_3d}"
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        with _urlopen(req, timeout=60) as resp:
            data = resp.read()
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            return data
    except (urllib.error.HTTPError, urllib.error.URLError, APIError):
        return None


def download_wrl_source(uuid_3d: str) -> Optional[str]:
    """Download OBJ-like text source for WRL conversion."""
    url = f"{EASYEDA_3D_API}/{uuid_3d}"
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        with _urlopen(req, timeout=60) as resp:
            data = resp.read()
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            return data.decode("utf-8")
    except (urllib.error.HTTPError, urllib.error.URLError, APIError):
        return None


def _strip_cjk_parens(text: str) -> str:
    """Strip parenthesized CJK text from strings like 'UMW(友台半导体)'."""
    return re.sub(r"\([^\x00-\x7F]+\)", "", text).strip()


def fetch_full_component(lcsc_id: str) -> Dict[str, Any]:
    """High-level: fetch all data needed for a component.

    Returns dict with keys:
        title, prefix, lcsc_id, datasheet,
        symbol_uuids, footprint_uuid,
        symbol_data (list of shape data dicts),
        footprint_data (shape data dict),
        description, manufacturer, manufacturer_part
    """
    lcsc_id = validate_lcsc_id(lcsc_id)
    uuids = fetch_component_uuids(lcsc_id)

    # Last UUID is footprint, others are symbol parts
    footprint_uuid = uuids[-1]["component_uuid"]
    symbol_uuids = [u["component_uuid"] for u in uuids[:-1]]

    # Fetch footprint data (from the footprint UUID)
    fp_data = fetch_component_data(footprint_uuid)

    # Fetch symbol data (from first symbol UUID - contains packageDetail too)
    sym_data_list = []
    for suuid in symbol_uuids:
        sym_data_list.append(fetch_component_data(suuid))

    # Primary symbol data has the main metadata
    primary = sym_data_list[0] if sym_data_list else fp_data

    # Extract metadata from primary symbol's c_para
    c_para = {}
    if sym_data_list:
        c_para = primary.get("dataStr", {}).get("head", {}).get("c_para", {})

    # Fallback to footprint head c_para
    fp_c_para = fp_data.get("dataStr", {}).get("head", {}).get("c_para", {})

    prefix = c_para.get("pre", fp_c_para.get("pre", "U?"))
    if prefix.endswith("?"):
        prefix = prefix[:-1]

    datasheet = c_para.get("link", fp_c_para.get("link", ""))
    if datasheet and not datasheet.startswith("http"):
        datasheet = "https:" + datasheet if datasheet.startswith("//") else ""

    # 3D model UUID from footprint head
    uuid_3d = fp_data.get("dataStr", {}).get("head", {}).get("uuid_3d", "")

    return {
        "title": primary.get("title", fp_data.get("title", lcsc_id)),
        "prefix": prefix,
        "lcsc_id": lcsc_id,
        "datasheet": datasheet,
        "description": primary.get("description", ""),
        "package": c_para.get("package", fp_c_para.get("package", "")),
        "manufacturer": _strip_cjk_parens(c_para.get("Manufacturer", "")),
        "manufacturer_part": c_para.get("Manufacturer Part", ""),
        "symbol_uuids": symbol_uuids,
        "footprint_uuid": footprint_uuid,
        "symbol_data_list": sym_data_list,
        "footprint_data": fp_data,
        "uuid_3d": uuid_3d,
        "fp_origin_x": fp_data.get("dataStr", {}).get("head", {}).get("x", 0),
        "fp_origin_y": fp_data.get("dataStr", {}).get("head", {}).get("y", 0),
        "sym_origin_x": primary.get("dataStr", {}).get("head", {}).get("x", 0) if sym_data_list else 0,
        "sym_origin_y": primary.get("dataStr", {}).get("head", {}).get("y", 0) if sym_data_list else 0,
    }
