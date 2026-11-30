"""Fetch and stream Douyin videos via mobile share page using browser cookies."""
from http.cookiejar import LoadError, MozillaCookieJar
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit


_DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")


def extract_video_id(url: str) -> str | None:
    """Return the numeric Douyin video ID from a Douyin URL, or None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in _DOUYIN_HOSTS):
        return None
    match = re.search(r"/(?:share/)?video/(\d+)", parts.path or "")
    if match:
        return match.group(1)
    modal_ids = parse_qs(parts.query).get("modal_id")
    if modal_ids and modal_ids[0].isdigit():
        return modal_ids[0]
    return None


def load_douyin_cookies(cookies_file: str) -> dict[str, str]:
    """Load non-expired Douyin cookies from a Netscape cookies.txt file."""
    if not cookies_file:
        return {}
    jar = MozillaCookieJar(cookies_file)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, LoadError, ValueError):
        return {}
    now = time.time()
    cookies: dict[str, str] = {}
    for cookie in jar:
        if cookie.expires and cookie.is_expired(now):
            continue
        dom = (cookie.domain or "").lstrip(".").lower()
        if (dom == "douyin.com" or dom.endswith(".douyin.com")) and cookie.value:
            cookies[cookie.name] = cookie.value
    return cookies


def parse_router_data(html: str) -> dict | None:
    """Extract the first Douyin item dictionary from window._ROUTER_DATA."""
    match = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>", html or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    loader = data.get("loaderData") or {}
    if not isinstance(loader, dict):
        return None
    page = loader.get("video_(id)/page")
    if not isinstance(page, dict) or "videoInfoRes" not in page:
        page = next(
            (v for v in loader.values() if isinstance(v, dict) and "videoInfoRes" in v),
            None,
        )
    if not isinstance(page, dict):
        return None
    items = (page.get("videoInfoRes") or {}).get("item_list") or []
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0]
    return None


def extract_media_info(item: dict) -> dict | None:
    """Extract title and deduplicated no-watermark candidate video URLs."""
    title = (item.get("desc") or "").strip()[:200]
    video_urls: list[str] = []
    seen: set[str] = set()

    def _add_url(candidate: object) -> None:
        if not isinstance(candidate, str) or not candidate.startswith(("http://", "https://")):
            return
        url = candidate.replace("/playwm/", "/play/")
        if url not in seen:
            seen.add(url)
            video_urls.append(url)

    video = item.get("video") or {}
    if isinstance(video, dict):
        for u in (video.get("play_addr") or {}).get("url_list") or []:
            _add_url(u)
        bit_rates = [br for br in (video.get("bit_rate") or []) if isinstance(br, dict)]
        bit_rates.sort(key=lambda br: int(br.get("bit_rate") or 0), reverse=True)
        for br in bit_rates:
            for u in (br.get("play_addr") or {}).get("url_list") or []:
                _add_url(u)

    if not video_urls:
        return None
    return {"title": title, "video_urls": video_urls}


def _proxies(proxy: str) -> dict[str, str] | None:
    return {"http": proxy, "https": proxy} if proxy else None


def _curl_requests():
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        return None
    return curl_requests


def fetch_share_info_sync(
    video_id: str,
    cookies_file: str = "",
    proxy: str = "",
    timeout: float = 20.0,
) -> dict | None:
    """Fetch and parse mobile Douyin share page metadata synchronously."""
    curl_requests = _curl_requests()
    if curl_requests is None:
        return None
    cookies = load_douyin_cookies(cookies_file)
    if not cookies:
        return None
    try:
        resp = curl_requests.get(
            f"https://m.douyin.com/share/video/{video_id}/",
            cookies=cookies,
            impersonate="safari_ios",
            allow_redirects=False,
            timeout=timeout,
            proxies=_proxies(proxy),
        )
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    item = parse_router_data(resp.text)
    return extract_media_info(item) if item else None


def download_step_sync(
    url: str,
    dest: Path,
    max_bytes: int,
    proxy: str = "",
    timeout: float = 180.0,
) -> tuple[str, str | None]:
    """Perform a single non-redirecting stream download step with size cap."""
    curl_requests = _curl_requests()
    if curl_requests is None:
        return ("fail", None)
    try:
        resp = curl_requests.get(
            url,
            impersonate="safari_ios",
            allow_redirects=False,
            stream=True,
            timeout=timeout,
            proxies=_proxies(proxy),
        )
    except Exception:
        return ("fail", None)
    try:
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
            return ("redirect", urljoin(url, resp.headers["location"]))
        if resp.status_code != 200:
            return ("fail", None)
        try:
            expected = int(resp.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            expected = 0
        if expected and expected > max_bytes:
            return ("toobig", None)
        written = 0
        with open(dest, "wb") as out:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_bytes:
                    return ("toobig", None)
                out.write(chunk)
        if written <= 0 or (expected and written < expected):
            return ("fail", None)
        return ("ok", None)
    except Exception:
        return ("fail", None)
    finally:
        resp.close()
