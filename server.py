"""googlenews-mcp — an MCP server in front of Google News.

One FastMCP streamable-HTTP app on :8080 that exposes Google News to agents
that have no external internet access: the agent talks only to this server,
and this server talks only to news.google.com (its public RSS endpoints plus
the batchexecute endpoint used to decode article redirect URLs). It is a
news gateway, not a general web proxy — there is deliberately no
"fetch arbitrary URL" tool.

  * MCP endpoint (bearer-gated):  https://<MCP_HOST>/mcp
      Tools: top_headlines, topic_headlines, search_news, geo_headlines,
      decode_urls.
  * /healthz is open (liveness/readiness).

Auth (client -> this server): a static bearer token, MCP_TOKEN. When MCP_TOKEN
is unset the gate is disabled (handy for local dev); set it in any real deploy.

Auth (this server -> Google News): none needed; the RSS endpoints are public.

No state is stored locally; every tool call proxies to news.google.com.
"""

import base64
import html
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlencode

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
PORT = int(os.environ.get("PORT", "8080"))
HTTP_TIMEOUT = float(os.environ.get("GNEWS_TIMEOUT", "30"))
DEFAULT_LANGUAGE = os.environ.get("GNEWS_LANGUAGE", "en")
DEFAULT_COUNTRY = os.environ.get("GNEWS_COUNTRY", "US")

BASE = "https://news.google.com"

TOPICS = {
    "WORLD", "NATION", "BUSINESS", "TECHNOLOGY", "ENTERTAINMENT",
    "SCIENCE", "SPORTS", "HEALTH",
}

# A browser-ish UA keeps Google from serving degraded/blocked responses.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

log = logging.getLogger("googlenews-mcp")

mcp = FastMCP(
    "googlenews",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_client = httpx.Client(
    timeout=HTTP_TIMEOUT,
    follow_redirects=True,
    headers={"User-Agent": USER_AGENT},
)


class GoogleNewsError(RuntimeError):
    """Raised when Google News answers with an error or unparseable body."""


# --- RSS fetching / parsing -------------------------------------------------

def _locale_params(language: str, country: str) -> dict:
    lang = (language or DEFAULT_LANGUAGE).strip()
    ctry = (country or DEFAULT_COUNTRY).strip().upper()
    return {"hl": f"{lang}-{ctry}", "gl": ctry, "ceid": f"{ctry}:{lang}"}


def _fetch_rss(path: str, params: dict) -> ET.Element:
    url = f"{BASE}{path}"
    r = _client.get(url, params=params)
    if r.status_code >= 400:
        raise GoogleNewsError(f"Google News {path} -> HTTP {r.status_code}: {r.text[:200]}")
    try:
        return ET.fromstring(r.content)
    except ET.ParseError as exc:
        raise GoogleNewsError(f"Google News {path} returned unparseable XML: {exc}") from exc


_A_TAG = re.compile(r'<a\s+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_FONT_TAG = re.compile(r'<font[^>]*>(.*?)</font>', re.S)
_TAGS = re.compile(r"<[^>]+>")


def _related_from_description(desc: str) -> list[dict]:
    """Clustered stories pack 'full coverage' links into the item description.

    The description is an HTML <ol> of <a href>Title</a>...<font>Source</font>
    rows; project it down to [{title, url, source}].
    """
    out = []
    for li in desc.split("<li>")[1:]:
        m = _A_TAG.search(li)
        if not m:
            continue
        src = _FONT_TAG.search(li)
        out.append({
            "title": html.unescape(_TAGS.sub("", m.group(2))).strip(),
            "url": html.unescape(m.group(1)),
            "source": html.unescape(_TAGS.sub("", src.group(1))).strip() if src else None,
        })
    return out


def _fmt_item(item: ET.Element) -> dict:
    """Project an RSS <item> down to the fields callers care about."""
    get = lambda tag: (item.findtext(tag) or "").strip() or None  # noqa: E731
    source_el = item.find("source")
    desc = get("description") or ""
    related = _related_from_description(desc)
    # Single-article descriptions are just the linked title again — no value.
    summary = None
    if desc and not related:
        summary = html.unescape(_TAGS.sub("", desc)).strip() or None
        if summary == get("title"):
            summary = None
    return {
        "title": get("title"),
        "url": get("link"),
        "published": get("pubDate"),
        "source": (source_el.text or "").strip() if source_el is not None else None,
        "source_url": source_el.get("url") if source_el is not None else None,
        "summary": summary,
        # Sibling coverage of the same story, when Google clusters it.
        "related": related or None,
    }


def _feed(path: str, params: dict, count: int) -> dict:
    root = _fetch_rss(path, params)
    channel = root.find("channel")
    if channel is None:
        raise GoogleNewsError(f"Google News {path} returned no <channel>")
    count = max(1, min(int(count), 100))
    articles = [_fmt_item(i) for i in channel.findall("item")[:count]]
    return {
        "feed": (channel.findtext("title") or "").strip(),
        "articles": articles,
    }


# --- MCP tools --------------------------------------------------------------

@mcp.tool()
def top_headlines(language: str = "", country: str = "", count: int = 20) -> dict:
    """Current Google News front-page top stories.

    language: two-letter code (default "en"). country: two-letter code
    (default "US"). count: max articles (1-100, default 20).

    Returns {feed, articles}. Each article has {title, url, published, source,
    source_url, summary, related}. `url` is a news.google.com redirect link —
    pass it to decode_urls to resolve the publisher's real URL. `related` lists
    other outlets' coverage of the same story when Google clusters it.
    """
    return _feed("/rss", _locale_params(language, country), count)


@mcp.tool()
def topic_headlines(topic: str, language: str = "", country: str = "", count: int = 20) -> dict:
    """Top stories for one Google News topic section.

    topic: one of WORLD, NATION, BUSINESS, TECHNOLOGY, ENTERTAINMENT, SCIENCE,
    SPORTS, HEALTH (case-insensitive). Other args as in top_headlines.
    """
    t = (topic or "").strip().upper()
    if t not in TOPICS:
        raise ValueError(f"unknown topic {topic!r}; pick one of {sorted(TOPICS)}")
    return _feed(
        f"/rss/headlines/section/topic/{t}",
        _locale_params(language, country),
        count,
    )


@mcp.tool()
def search_news(
    query: str,
    when: str = "",
    language: str = "",
    country: str = "",
    count: int = 20,
) -> dict:
    """Full-text search over Google News, newest-relevant first.

    query: search terms; Google News operators work here, e.g.
        'site:reuters.com', '"exact phrase"', 'intitle:...', 'source:bbc',
        'after:2026-07-01 before:2026-07-10', boolean OR / - exclusion.
    when: optional recency window like "1h", "12h", "1d", "7d", "1m" —
        shorthand for the `when:` operator (ignored if the query already
        carries after:/before:/when:).
    language / country / count: as in top_headlines.
    """
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required")
    w = (when or "").strip()
    if w and not any(op in q for op in ("when:", "after:", "before:")):
        if not re.fullmatch(r"\d+[hdm]", w):
            raise ValueError('when must look like "1h", "12h", "1d", "7d" or "1m"')
        q = f"{q} when:{w}"
    params = {**_locale_params(language, country), "q": q}
    return _feed("/rss/search", params, count)


@mcp.tool()
def geo_headlines(location: str, language: str = "", country: str = "", count: int = 20) -> dict:
    """Local news for a place (city, state/region, or country name).

    location: e.g. "Denver", "New York", "Bavaria". Google matches it fuzzily.
    Other args as in top_headlines.
    """
    loc = (location or "").strip()
    if not loc:
        raise ValueError("location is required")
    return _feed(
        f"/rss/headlines/section/geo/{loc}",
        _locale_params(language, country),
        count,
    )


# --- article-URL decoding ---------------------------------------------------
# RSS item links point at news.google.com/rss/articles/<id> redirect pages.
# Old-style ids embed the publisher URL in base64; new-style (AU_yqL...) ids
# need a round-trip through Google's batchexecute RPC (same technique as the
# googlenewsdecoder package). Both paths only ever talk to news.google.com.

_ARTICLE_ID = re.compile(r"news\.google\.com/(?:rss/)?articles/([^?/]+)")
_SIG = re.compile(r'data-n-a-sg="([^"]+)"')
_TS = re.compile(r'data-n-a-ts="([^"]+)"')


def _decode_base64_id(article_id: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(article_id + "=" * (-len(article_id) % 4))
    except Exception:  # noqa: BLE001
        return None
    # Old ids wrap one or two length-prefixed strings; the URL is printable.
    m = re.search(rb"(https?://[\x20-\x7e]+)", raw)
    if not m:
        return None
    url = m.group(1).decode("ascii", "replace")
    # Two concatenated URLs (AMP variant second) — keep the first.
    second = url.find("http", 8)
    return url[:second] if second != -1 else url


def _decode_via_batchexecute(article_id: str) -> str:
    page = _client.get(f"{BASE}/rss/articles/{article_id}")
    sig_m, ts_m = _SIG.search(page.text), _TS.search(page.text)
    if not sig_m or not ts_m:
        raise GoogleNewsError("could not find decoding signature on article page")
    sig, ts = sig_m.group(1), ts_m.group(1)
    inner = json.dumps([
        "garturlreq",
        [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None,
          None, None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0,
         None, 0],
        article_id, ts, sig,
    ])
    payload = urlencode({"f.req": json.dumps([[["Fbv4je", inner, None, "generic"]]])})
    r = _client.post(
        f"{BASE}/_/DotsSplashUi/data/batchexecute",
        content=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
    )
    if r.status_code >= 400:
        raise GoogleNewsError(f"batchexecute -> HTTP {r.status_code}")
    for line in r.text.splitlines():
        if "garturlres" in line or "Fbv4je" in line:
            try:
                outer = json.loads(line)
                inner_resp = json.loads(outer[0][2])
                return inner_resp[1]
            except Exception:  # noqa: BLE001
                continue
    raise GoogleNewsError("batchexecute response did not contain a decoded URL")


@mcp.tool()
def decode_urls(urls: list[str]) -> list[dict]:
    """Resolve news.google.com article redirect URLs to real publisher URLs.

    urls: news.google.com/rss/articles/... links as returned by the other
    tools (max 10 per call — each new-style id costs two upstream requests).

    Returns [{url, decoded_url, error}] in input order; on failure
    decoded_url is null and error says why. Decoding is best-effort — Google
    changes this endpoint occasionally.
    """
    if not urls:
        raise ValueError("provide at least one url")
    if len(urls) > 10:
        raise ValueError("max 10 urls per call")
    out = []
    for u in urls:
        entry: dict = {"url": u, "decoded_url": None, "error": None}
        m = _ARTICLE_ID.search(u or "")
        if not m:
            entry["error"] = "not a news.google.com article url"
            out.append(entry)
            continue
        article_id = m.group(1)
        try:
            entry["decoded_url"] = (
                _decode_base64_id(article_id) or _decode_via_batchexecute(article_id)
            )
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)[:300]
        out.append(entry)
    return out


# --- HTTP plumbing ----------------------------------------------------------

async def _healthz(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


class Gate(BaseHTTPMiddleware):
    """Bearer auth for the MCP endpoint only; everything else 404s.

    The bearer is required on /mcp (and /mcp/*). Any other path — including the
    OAuth discovery probes MCP clients make on startup (/.well-known/oauth-*,
    /register) — returns 404, NOT 401. A 401 on those probes makes a client
    believe OAuth is required and attempt an interactive authorization flow,
    which hangs in headless/sandboxed clients and surfaces as a connection
    timeout. /healthz stays open.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path == "/healthz":
            return await call_next(request)
        if path == "/mcp" or path.startswith("/mcp/"):
            if MCP_TOKEN and request.headers.get("authorization", "") != f"Bearer {MCP_TOKEN}":
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)
        return PlainTextResponse("not found", status_code=404)


app = mcp.streamable_http_app()
app.add_middleware(Gate)
app.router.routes.append(Route("/healthz", _healthz, methods=["GET"]))


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    if not MCP_TOKEN:
        log.warning("MCP_TOKEN is unset; the MCP endpoint is UNAUTHENTICATED")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
