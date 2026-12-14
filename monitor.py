import smtplib
import math
import json
import os
import csv
import io
import re
import time
from functools import lru_cache
from datetime import datetime, date, timedelta, timezone
from email.utils import parsedate_to_datetime

import yfinance as yf
import pytz
import requests

from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from html import escape
from urllib.parse import urlparse

import config


REPORT_TITLE = "Daily Market Review"


# ---------------------------------------------------------------------------
# Configuration and environment overrides
# ---------------------------------------------------------------------------

config.EMAIL_SENDER = os.environ.get("EMAIL_SENDER", config.EMAIL_SENDER)
config.EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD", config.EMAIL_PASSWORD)
config.EMAIL_RECIPIENT = os.environ.get(
    "EMAIL_RECIPIENT", ",".join(config.EMAIL_RECIPIENT)
).split(",")
config.OPENROUTER_API_KEY = os.environ.get(
    "OPENROUTER_API_KEY", getattr(config, "OPENROUTER_API_KEY", "")
)
config.GROQ_API_KEY = os.environ.get(
    "GROQ_API_KEY", getattr(config, "GROQ_API_KEY", "")
)
config.GIST_ID = os.environ.get("GIST_ID", config.GIST_ID)
config.GIST_TOKEN = os.environ.get("GIST_TOKEN_GITHUB", config.GIST_TOKEN)
config.TAVILY_API_KEY = os.environ.get(
    "TAVILY_API_KEY", getattr(config, "TAVILY_API_KEY", "")
)

MARKET_TZ = pytz.timezone("America/New_York")


# Default sector ETF proxies; can be overridden in config.py.
DEFAULT_SECTOR_ETFS = {
    "Information Technology": "XLK",
    "Communication Services": "XLC",
    "Consumer Discretionary": "XLY",
    "Industrials": "XLI",
    "Financials": "XLF",
    "Health Care": "XLV",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Utilities": "XLU",
    "Real Estate": "XLRE",
    "Materials": "XLB",
}

# Default factor/style ETF proxies; can be overridden in config.py.
DEFAULT_FACTOR_ETFS = {
    "Growth": "VUG",
    "Momentum": "MTUM",
    "Quality": "QUAL",
    "Value": "VTV",
    "Minimum Volatility": "USMV",
    "Small Cap": "IWM",
    "Equal Weight": "RSP",
}

SECTOR_ETFS = getattr(config, "SECTOR_ETFS", DEFAULT_SECTOR_ETFS)
FACTOR_ETFS = getattr(config, "FACTOR_ETFS", DEFAULT_FACTOR_ETFS)

# How many calendar days of history the Treasury yields chart covers.
RATES_CHART_DAYS = getattr(config, "RATES_CHART_DAYS", 90)

# Optional custom security names and news keywords.
TICKER_NAMES = getattr(config, "TICKER_NAMES", {})

# Name credited in the header line, e.g. "Prepared by Jane Doe". Leave blank
# in config.py to hide the credit.
REPORT_AUTHOR = getattr(config, "REPORT_AUTHOR", "")
READING_WPM = 230  # average adult reading speed for prose
TICKER_KEYWORDS = getattr(config, "TICKER_KEYWORDS", {})

# Tracked-ticker news settings (overridable in config.py).
# A day's move is flagged as unusual when it is at least this many times
# the stock's typical daily move, and at least BIG_MOVE_MIN_PCT.
BIG_MOVE_MULTIPLE = getattr(config, "BIG_MOVE_MULTIPLE", 2.5)
BIG_MOVE_MIN_PCT = getattr(config, "BIG_MOVE_MIN_PCT", 2.5)
# How many days the report remembers headlines it has already shown.
SEEN_HEADLINE_DAYS = getattr(config, "SEEN_HEADLINE_DAYS", 14)
# Extra news sources to skip, as website domains or publisher names.
NEWS_BLOCKED_SOURCES = getattr(config, "NEWS_BLOCKED_SOURCES", [])

# Portfolio definitions and weights. The old config names (INDEX_PORTFOLIO,
# PASSIVE_PORTFOLIO) still work as a fallback.
PORTFOLIO_WEIGHTS = getattr(config, "PORTFOLIO_WEIGHTS", {})
GROWTH_PORTFOLIO = getattr(config, "GROWTH_PORTFOLIO",
                           getattr(config, "INDEX_PORTFOLIO", []))
GROWTH_PORTFOLIO_WEIGHTS = getattr(config, "GROWTH_PORTFOLIO_WEIGHTS",
                                   getattr(config, "INDEX_PORTFOLIO_WEIGHTS", {}))
PASSIVE_PORTFOLIO = getattr(config, "PASSIVE_PORTFOLIO",
                            getattr(config, "AVANTIS_PORTFOLIO", []))
PASSIVE_PORTFOLIO_WEIGHTS = getattr(config, "PASSIVE_PORTFOLIO_WEIGHTS",
                                    getattr(config, "AVANTIS_PORTFOLIO_WEIGHTS", {}))

# Tickers shown side by side as a plain comparison, not a portfolio, so it
# has no weights. Leave empty to hide it.
CANADIAN_COMPARISON = getattr(config, "CANADIAN_COMPARISON", [])

# Section titles under "Portfolio Movements" (overridable in config.py).
PORTFOLIO_TITLE = getattr(config, "PORTFOLIO_TITLE", "Factor Strategy (Current)")
GROWTH_PORTFOLIO_TITLE = getattr(config, "GROWTH_PORTFOLIO_TITLE", "Growth Strategy")
PASSIVE_PORTFOLIO_TITLE = getattr(config, "PASSIVE_PORTFOLIO_TITLE", "Passive Core")
CANADIAN_COMPARISON_TITLE = getattr(config, "CANADIAN_COMPARISON_TITLE",
                                    "Canadian Equity: Passive vs. Factor")

# Earnings settings (overridable in config.py).
RECENT_EARNINGS_LIMIT = getattr(config, "RECENT_EARNINGS_LIMIT", 6)
RECENT_EARNINGS_MIN_CAP = getattr(config, "RECENT_EARNINGS_MIN_CAP", 10e9)
UPCOMING_EARNINGS_DAYS = getattr(config, "UPCOMING_EARNINGS_DAYS", 2)
UPCOMING_EARNINGS_LIMIT = getattr(config, "UPCOMING_EARNINGS_LIMIT", 8)
UPCOMING_EARNINGS_MIN_CAP = getattr(config, "UPCOMING_EARNINGS_MIN_CAP", 20e9)


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def market_today():
    """Return the current calendar date in New York time."""
    return datetime.now(MARKET_TZ).date()


def market_is_open():
    """True during the regular U.S. session (9:30 AM-4:00 PM ET, weekdays)."""
    now = datetime.now(MARKET_TZ)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def next_day(d):
    return d + timedelta(days=1)


def previous_business_day(d):
    d = d - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def parse_published(value):
    """Parse RFC-2822 or ISO timestamps into an aware UTC datetime."""
    if not value:
        return None
    s = str(value).strip()
    dt = None
    try:
        dt = parsedate_to_datetime(s)
    except Exception:
        dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def hours_old(dt):
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


def fmt_published(dt):
    if not dt:
        return "time unknown"
    return dt.astimezone(MARKET_TZ).strftime("%b %d, %I:%M %p ET")


# ---------------------------------------------------------------------------
# Fresh-data and duplicate-run checks
# ---------------------------------------------------------------------------

def has_fresh_data(ticker):
    """Check whether Yahoo Finance has a daily observation for today."""
    try:
        hist = yf.Ticker(ticker).history(period="5d")
        if hist.empty:
            return False
        return hist.index[-1].date() == market_today()
    except Exception as e:
        print(f"Fresh-data check failed for {ticker}: {e}")
        return False


def _gist_headers():
    return {
        "Authorization": f"token {config.GIST_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }


_RUN_STATE = None


def get_run_state():
    """The saved run record, fetched once per run."""
    global _RUN_STATE
    if _RUN_STATE is None:
        _RUN_STATE = _fetch_run_state()
    return _RUN_STATE


def _fetch_run_state():
    if not config.GIST_ID or not config.GIST_TOKEN:
        return {}
    try:
        r = requests.get(
            f"https://api.github.com/gists/{config.GIST_ID}",
            headers=_gist_headers(),
            timeout=15,
        )
    except Exception as e:
        print(f"Failed to fetch Gist: {e}")
        return {}

    if r.status_code != 200:
        print(f"Failed to fetch Gist: {r.status_code}")
        return {}

    content = (
        r.json().get("files", {}).get("run_state.json", {}).get("content", "{}")
    )
    try:
        state = json.loads(content)
    except json.JSONDecodeError:
        return {}
    return state if isinstance(state, dict) else {}


def already_ran_today():
    return get_run_state().get("last_run_date") == market_today().isoformat()


def last_run_date():
    """Date of the last report that went out, or None."""
    value = get_run_state().get("last_run_date")
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def mark_run_success(seen_items=None):
    """
    Records today's run, plus the tracked-ticker headlines and analyst
    actions shown today, so tomorrow's report only shows what's new.
    """
    today = market_today()
    cutoff = (today - timedelta(days=SEEN_HEADLINE_DAYS)).isoformat()
    seen = {
        ticker: [s for s in items if str(s.get("date", "")) >= cutoff]
        for ticker, items in (get_run_state().get("seen") or {}).items()
        if isinstance(items, list)
    }
    for ticker, keys in (seen_items or {}).items():
        existing = seen.setdefault(ticker, [])
        known = {s.get("key") for s in existing}
        existing += [
            {"key": k, "date": today.isoformat()} for k in keys
            if k not in known
        ]
    seen = {ticker: items for ticker, items in seen.items() if items}
    state = {"last_run_date": today.isoformat(), "seen": seen}
    payload = {"files": {"run_state.json": {"content": json.dumps(state)}}}
    try:
        r = requests.patch(
            f"https://api.github.com/gists/{config.GIST_ID}",
            headers=_gist_headers(),
            data=json.dumps(payload),
            timeout=15,
        )
    except Exception as e:
        print(f"Failed to save run state: {e}")
        return
    if r.status_code != 200:
        print(f"Failed to save run state: {r.status_code}")


# ---------------------------------------------------------------------------
# Quotes and performance
# ---------------------------------------------------------------------------

_QUOTE_CACHE = {}


def _today_intraday_close(stock, today):
    """Last intraday price for today, used when the daily bar is late."""
    try:
        intra = stock.history(
            period="5d", interval="15m", auto_adjust=False, prepost=False
        )
    except Exception:
        return None
    if intra.empty:
        return None
    intra = intra.dropna(subset=["Close"])
    todays = intra[[ts.date() == today for ts in intra.index]]
    if todays.empty:
        return None
    return float(todays["Close"].iloc[-1])


def _fetch_quote(ticker):
    today = market_today()
    try:
        stock = yf.Ticker(ticker)
        # Start in mid-December so we capture last year's final close,
        # which is the correct base for a YTD return.
        hist = stock.history(
            start=date(today.year - 1, 12, 15).isoformat(),
            end=next_day(today).isoformat(),
            auto_adjust=False,
        )
    except Exception as e:
        print(f"Error fetching {ticker}: {e}")
        return None

    if hist.empty or "Close" not in hist:
        return None

    closes = hist["Close"].dropna()
    series = [
        (ts.date(), float(c)) for ts, c in zip(closes.index, closes.tolist())
    ]
    if not series:
        return None

    prior_year = [s for s in series if s[0].year < today.year]
    this_year = [s for s in series if s[0].year == today.year]
    if not this_year:
        return None
    ytd_base = prior_year[-1][1] if prior_year else this_year[0][1]

    # Yahoo's daily bar for today is sometimes late for individual
    # securities even after the close. If it's missing, fall back to the
    # last intraday price from today's session.
    if series[-1][0] < today:
        intraday = _today_intraday_close(stock, today)
        if intraday is not None:
            series.append((today, intraday))
            print(f"{ticker}: daily bar missing, used intraday close")

    if len(series) < 2:
        return None

    as_of, current = series[-1]
    prev_close = series[-2][1]
    if prev_close == 0 or ytd_base == 0:
        return None

    return {
        "price": current,
        "prev_close": prev_close,
        "daily": (current - prev_close) / prev_close * 100,
        "ytd": (current - ytd_base) / ytd_base * 100,
        "as_of": as_of,
        "stale": as_of < today,
        "typical_move": _typical_move([c for _, c in series[:-1]]),
    }


def _typical_move(closes, sessions=60):
    """
    Median size of the stock's daily moves (in %) over recent sessions,
    excluding today, so one big day doesn't raise its own bar.
    """
    closes = closes[-(sessions + 1):]
    moves = sorted(
        abs(b - a) / a * 100 for a, b in zip(closes, closes[1:]) if a
    )
    if len(moves) < 10:
        return None
    mid = len(moves) // 2
    return moves[mid] if len(moves) % 2 else (moves[mid - 1] + moves[mid]) / 2


def is_big_move(row):
    """True when today's move is unusually large for this stock."""
    typical = row.get("typical_move")
    move = abs(row.get("daily") or 0)
    if move < BIG_MOVE_MIN_PCT:
        return False
    return typical is None or move >= BIG_MOVE_MULTIPLE * typical


def get_quote(ticker):
    if ticker not in _QUOTE_CACHE:
        _QUOTE_CACHE[ticker] = _fetch_quote(ticker)
        q = _QUOTE_CACHE[ticker]
        if q and q["stale"]:
            print(f"WARNING: {ticker} latest data is from {q['as_of']}")
    return _QUOTE_CACHE[ticker]


# ---------------------------------------------------------------------------
# Names and news relevance
# ---------------------------------------------------------------------------

DEFAULT_TICKER_NAMES = {
    "^GSPC": "S&P 500 Index",
    "^IXIC": "Nasdaq Composite Index",
    "^RUT": "Russell 2000 Index",
    "^DJI": "Dow Jones Industrial Average",
    "EFA": "iShares MSCI EAFE ETF",
    "^GSPTSE": "S&P/TSX Composite Index",
    "EL.PA": "EssilorLuxottica",
    "SPGI": "S&P Global",
    "CAUS.TO": "Avantis CIBC U.S. Equity ETF",
    "CALV.TO": "Avantis CIBC U.S. Large Cap Value ETF",
    "VCN.TO": "Vanguard FTSE Canada All Cap Index ETF",
    "CADE.TO": "Avantis CIBC International Equity ETF",
    "ZSP.TO": "BMO S&P 500 Index ETF",
    "ZEA.TO": "BMO MSCI EAFE Index ETF",
    "CACE.TO": "Avantis CIBC Canadian Equity ETF",
}

# Words that must appear in a headline or snippet for it to count as news
# about the company. Add more in config.TICKER_KEYWORDS.
DEFAULT_TICKER_KEYWORDS = {
    "EL.PA": ["essilorluxottica", "essilor", "luxottica"],
    "SPGI": ["s&p global"],
}

# Names discovered at runtime (e.g., from the earnings calendar).
_EXTRA_NAMES = {}

_CORPORATE_SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "co", "company", "ltd",
    "limited", "plc", "sa", "se", "nv", "ag", "holdings", "holding",
    "group", "class", "a", "b", "c", "common", "stock", "shares", "&",
}

_GENERIC_WORDS = {
    "american", "united", "general", "national", "first", "global",
    "international", "advanced", "the", "new", "bank", "energy",
}


@lru_cache(maxsize=None)
def company_name(ticker):
    """Return a readable display name for a stock, index, or ETF."""
    if ticker in TICKER_NAMES:
        return TICKER_NAMES[ticker]
    if ticker in DEFAULT_TICKER_NAMES:
        return DEFAULT_TICKER_NAMES[ticker]
    if ticker in _EXTRA_NAMES:
        return _EXTRA_NAMES[ticker]
    try:
        info = yf.Ticker(ticker).info or {}
        name = info.get("longName") or info.get("shortName")
        if name:
            return str(name).strip()
    except Exception:
        pass
    return ticker


@lru_cache(maxsize=None)
def company_profile(ticker):
    """Return Yahoo's industry and business description for a company.

    Used to tell the reader what an unfamiliar company does. Returns
    empty strings if Yahoo has nothing, so callers never need to guard.
    """
    try:
        info = yf.Ticker(ticker).info or {}
    except Exception as e:
        print(f"Profile lookup failed for {ticker}: {e}")
        return {"industry": "", "summary": ""}
    industry = str(info.get("industry") or info.get("sector") or "").strip()
    summary = " ".join(str(info.get("longBusinessSummary") or "").split())
    if len(summary) > 600:
        summary = summary[:600].rsplit(" ", 1)[0] + "..."
    return {"industry": industry, "summary": summary}


@lru_cache(maxsize=None)
def company_keywords(ticker):
    custom = TICKER_KEYWORDS.get(ticker) or DEFAULT_TICKER_KEYWORDS.get(ticker)
    if custom:
        return tuple(k.lower() for k in custom)

    words = [
        w.strip(".,()") for w in company_name(ticker).lower().split()
    ]
    words = [w for w in words if w]
    while words and words[-1] in _CORPORATE_SUFFIXES:
        words.pop()
    if words and words[0] == "the":
        words = words[1:]

    keywords = []
    core = " ".join(words).strip()
    if core and core != ticker.lower():
        keywords.append(core)
    if words and len(words[0]) >= 5 and words[0] not in _GENERIC_WORDS:
        keywords.append(words[0])
    return tuple(dict.fromkeys(keywords))


def mentions_company(ticker, text):
    """True if the text is plausibly about this specific company."""
    if not text:
        return False
    low = text.lower()
    if any(k in low for k in company_keywords(ticker)):
        return True
    # Plain US tickers can also match as a standalone symbol (e.g. "AAPL").
    # Exchange-suffixed tickers like EL.PA are never matched this way,
    # which prevents "EL" from pulling in unrelated companies.
    if "." not in ticker and "^" not in ticker and len(ticker) >= 2:
        pattern = rf"(?<![A-Za-z]){re.escape(ticker)}(?![A-Za-z])"
        if re.search(pattern, text):
            return True
    return False


def news_publisher(result):
    """Return the publisher name, falling back to the article URL's domain."""
    source = str(result.get("source") or "").strip()
    if source:
        return source
    hostname = (urlparse(str(result.get("url") or "")).hostname or "").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    return hostname or "Unknown source"


def dedupe_headlines(items):
    out, seen_titles, seen_urls = [], set(), set()
    for h in items:
        key = h.get("title", "").strip().lower()
        url = h.get("url") or ""
        if not key or key in seen_titles or (url and url in seen_urls):
            continue
        seen_titles.add(key)
        if url:
            seen_urls.add(url)
        out.append(h)
    return out


def sort_by_recency(items):
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(items, key=lambda h: h.get("published") or floor, reverse=True)


def is_recent(headline, max_hours):
    published = headline.get("published")
    if published is None:
        return True
    return hours_old(published) <= max_hours


# ---------------------------------------------------------------------------
# News sources
# ---------------------------------------------------------------------------

def get_headlines(ticker, limit=5):
    """Return Yahoo Finance headlines for a ticker (unfiltered)."""
    try:
        news = yf.Ticker(ticker).news or []
    except Exception as e:
        print(f"Yahoo headlines failed for {ticker}: {e}")
        return []

    out = []
    for article in news:
        content = article.get("content", {}) or {}
        title = (content.get("title") or "").strip()
        if not title:
            continue
        publisher = (
            (content.get("provider") or {}).get("displayName")
            or article.get("publisher")
            or "Unknown"
        )
        url = (
            (content.get("canonicalUrl") or {}).get("url")
            or (content.get("clickThroughUrl") or {}).get("url")
            or article.get("link")
            or ""
        )
        out.append({
            "title": title,
            "publisher": publisher,
            "url": url,
            "snippet": str(content.get("summary") or "").strip(),
            "published": parse_published(
                content.get("pubDate") or content.get("displayTime")
            ),
        })

    return dedupe_headlines(out)[:limit]


def tavily_search(query, days=1, max_results=10, depth="advanced",
                  include_domains=None, exclude_domains=None):
    """Run a Tavily news search and return normalized results."""
    api_key = getattr(config, "TAVILY_API_KEY", "")
    if not api_key:
        return []

    body = {
        "api_key": api_key,
        "query": query,
        "topic": "news",
        "search_depth": depth,
        "days": days,
        "max_results": max_results,
        "include_answer": False,
    }
    if include_domains:
        body["include_domains"] = list(include_domains)
    if exclude_domains:
        body["exclude_domains"] = list(exclude_domains)

    try:
        response = requests.post(
            "https://api.tavily.com/search",
            headers={"Content-Type": "application/json"},
            json=body,
            timeout=30,
        )
    except Exception as e:
        print(f"Tavily exception for '{query}': {e}")
        return []

    if response.status_code != 200:
        print(
            f"Tavily search failed: {response.status_code} "
            f"{response.text[:300]}"
        )
        return []

    out = []
    for result in response.json().get("results", []) or []:
        title = str(result.get("title") or "").strip()
        url = str(result.get("url") or "").strip()
        if not title or not url:
            continue
        out.append({
            "title": title,
            "publisher": news_publisher(result),
            "url": url,
            "snippet": str(result.get("content") or "").strip(),
            "published": parse_published(result.get("published_date")),
        })
    return out


# ---------------------------------------------------------------------------
# Tracked tickers: what's new since the last report
# ---------------------------------------------------------------------------

# Sites that mostly publish auto-generated filings write-ups ("XYZ Capital
# buys shares of ..."), listicles or promotional pieces. Add more in
# config.NEWS_BLOCKED_SOURCES.
LOW_VALUE_DOMAINS = {
    "marketbeat.com", "defenseworld.net", "etfdailynews.com",
    "tickerreport.com", "americanbankingnews.com", "themarketsdaily.com",
    "thelincolnianonline.com", "modernreaders.com", "dailypolitical.com",
    "thecerbatgem.com", "theenterpriseleader.com", "wkrb13.com",
    "zolmax.com", "com-unik.info", "sportsperspectives.com",
    "transcriptdaily.com", "stocknewstimes.com", "theolympiareport.com",
    "insidermonkey.com", "simplywall.st", "zacks.com", "fool.com",
    "fool.ca", "investorplace.com", "gurufocus.com", "247wallst.com",
    "stocktitan.net", "marketscreener.com", "investing.com",
    "financialcontent.com", "newsbreak.com", "msn.com",
}
LOW_VALUE_PUBLISHERS = {
    "marketbeat", "insider monkey", "simply wall st", "simply wall st.",
    "zacks", "zacks equity research", "motley fool", "the motley fool",
    "investorplace", "gurufocus", "24/7 wall st.", "gurufocus.com",
}
# Sources ranked first when there are more headlines than space.
PREFERRED_DOMAINS = {
    "reuters.com", "bloomberg.com", "ft.com", "wsj.com", "cnbc.com",
    "barrons.com", "marketwatch.com", "economist.com", "nytimes.com",
    "lesechos.fr", "lefigaro.fr", "lemonde.fr", "afp.com",
    "businesswire.com", "prnewswire.com", "globenewswire.com",
    "spglobal.com", "essilorluxottica.com",
}

# Headlines that are filler rather than news.
_FILLER_TITLE = re.compile(
    # Fund-filing write-ups: "Shares Sold by X", "Stake in Y Lowered by X",
    # "X Acquires New Stake in Y", "X Purchases 1,234 Shares of Y".
    r"\b(?:shares|stake|position|holdings?)(?: (?:of|in) [^!?]{1,60}?)? "
    r"(?:sold|bought|acquired|purchased|trimmed|raised|lowered|boosted|"
    r"cut|increased|decreased|reduced|grew|lessened|upped) by\b"
    r"|\b(?:acquires?|buys?|purchases?|takes?|makes?|establishes?|opens?)"
    r" (?:a )?new (?:\$[\d.,]+[mbk]? )?(?:stake|position|investment)\b"
    r"|\b(?:buys?|purchases?|sells?|acquires?) [\d,]+ shares\b"
    r"|\b\d+ (?:reasons?|things?|stocks?|ways)\b"
    r"|\bshould you (?:buy|sell|hold)\b|\bis it (?:time|too late) to\b"
    r"|\b(?:stocks?|shares) to (?:buy|sell|watch|own)\b"
    r"|\bbest (?:\w+ ){0,3}stocks?\b|\btop \d+\b"
    r"|\bhere'?s (?:why|what|how)\b|\bprediction\b|\bprice prediction\b"
    r"|\bstock (?:forecast|price target analysis)\b"
    r"|\bunusual options activity\b|\bshort interest\b"
    r"|\b(?:is|was) (?:\w+ ){0,3}(?:a buy|undervalued|overvalued)\b"
    r"|\bvaluation (?:check|check-in)\b|\binsider (?:selling|buying)\b",
    re.IGNORECASE,
)


def _source_blocked(h):
    domain = _domain(h.get("url", ""))
    publisher = str(h.get("publisher", "")).strip().lower()
    blocked = {s.lower() for s in NEWS_BLOCKED_SOURCES}
    if publisher in LOW_VALUE_PUBLISHERS or publisher in blocked:
        return True
    return any(
        domain == d or domain.endswith("." + d)
        for d in LOW_VALUE_DOMAINS | blocked
    )


def is_low_value(h):
    """True for filler: filings spam, listicles and stock-tip pieces."""
    return _source_blocked(h) or bool(_FILLER_TITLE.search(h.get("title", "")))


def headline_key(h):
    """A stable key for remembering a headline across runs."""
    title = re.sub(r"[^a-z0-9]+", " ", str(h.get("title", "")).lower())
    return "t:" + " ".join(title.split())[:120]


def news_window_hours():
    """
    How far back to look for news: since the last report went out (so
    Monday's report catches the weekend), and at least a day. Capped at a
    week in case the report hasn't run for a while.
    """
    last = last_run_date()
    if last is None:
        return 72
    since = datetime.now(MARKET_TZ) - MARKET_TZ.localize(
        datetime.combine(last, datetime.min.time()).replace(hour=16)
    )
    return min(max(since.total_seconds() / 3600 + 6, 24), 7 * 24)


def search_company_news(ticker, days, limit=10):
    """Search the web for company news since the last report."""
    name = company_name(ticker)
    if "." in ticker or "^" in ticker:
        # Don't put exchange-suffixed tickers in the query; search engines
        # read "EL.PA" as "El Paso" and similar.
        query = f'"{name}" company news'
    else:
        query = f'"{name}" ({ticker}) company news'
    return tavily_search(
        query, days=days, max_results=limit,
        exclude_domains=sorted(LOW_VALUE_DOMAINS),
    )


def gather_company_headlines(ticker, limit=8):
    """
    Headlines about this company that are new since the last report and
    weren't shown before, with filler removed. Better sources come first.
    """
    hours = news_window_hours()
    seen = {
        s.get("key") for s in (get_run_state().get("seen") or {}).get(ticker, [])
    }
    candidates = get_headlines(ticker, limit=30) + search_company_news(
        ticker, days=max(1, int(-(-hours // 24))),
    )
    fresh = [
        h for h in dedupe_headlines(candidates)
        if is_recent(h, hours)
        and mentions_company(ticker, f"{h['title']} {h.get('snippet', '')}")
        and not is_low_value(h)
        and headline_key(h) not in seen
        and h.get("url") not in seen
    ]
    print(
        f"{ticker}: {len(fresh)} new headlines kept of {len(candidates)} "
        f"found (last {hours:.0f}h)"
    )
    fresh = sort_by_recency(fresh)
    fresh.sort(key=lambda h: not is_preferred_source(h))
    return fresh[:limit]


PREFERRED_PUBLISHERS = {
    "reuters", "bloomberg", "financial times", "the wall street journal",
    "wall street journal", "cnbc", "barron's", "marketwatch",
    "associated press", "ap", "afp", "les echos", "le figaro",
    "business wire", "pr newswire", "globenewswire", "dow jones",
}


def is_preferred_source(h):
    # Yahoo-hosted stories carry the original outlet as the publisher.
    publisher = str(h.get("publisher", "")).strip().lower()
    return (publisher in PREFERRED_PUBLISHERS
            or _from_domain(h.get("url", ""), PREFERRED_DOMAINS))


def _fmt_target(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return ""
    return f"{value:,.0f}" if value >= 100 else f"{value:,.2f}"


_GRADE_ACTIONS = {
    "up": "upgrades", "down": "downgrades", "init": "initiates",
    "main": "maintains", "reit": "reiterates",
}


def gather_analyst_actions(ticker):
    """
    Rating and price-target changes since the last report that weren't
    shown before, newest first. Yahoo mostly covers U.S.-listed stocks.
    """
    last = last_run_date() or (market_today() - timedelta(days=3))
    seen = {
        s.get("key") for s in (get_run_state().get("seen") or {}).get(ticker, [])
    }
    try:
        table = yf.Ticker(ticker).upgrades_downgrades
    except Exception as e:
        print(f"Analyst actions unavailable for {ticker}: {e}")
        return []
    if table is None or getattr(table, "empty", True):
        return []

    out = []
    for when, row in table.iterrows():
        try:
            when = when.to_pydatetime() if hasattr(when, "to_pydatetime") else when
            day = when.date() if isinstance(when, datetime) else when
        except Exception:
            continue
        if not isinstance(day, date) or day < last:
            continue
        firm = str(row.get("Firm") or "").strip()
        if not firm:
            continue
        action = str(row.get("Action") or "").strip().lower()
        to_grade = str(row.get("ToGrade") or "").strip()
        from_grade = str(row.get("FromGrade") or "").strip()
        target = _fmt_target(row.get("currentPriceTarget"))
        prior = _fmt_target(row.get("priorPriceTarget"))

        verb = _GRADE_ACTIONS.get(action, action or "rates")
        if action in ("up", "down") and from_grade:
            text = f"{firm} {verb} to {to_grade} from {from_grade}"
        elif to_grade:
            text = f"{firm} {verb} {to_grade}"
        else:
            text = f"{firm} {verb} its rating"
        if target and prior and target != prior:
            text += f"; target {prior} → {target}"
        elif target:
            text += f"; target {target}"

        key = f"a:{firm.lower()}|{action}|{to_grade.lower()}|{target}|{day}"
        if key in seen:
            continue
        out.append({"text": text, "date": day, "key": key})

    out.sort(key=lambda a: a["date"], reverse=True)
    return dedupe_by_key(out)[:6]


def dedupe_by_key(items):
    known, out = set(), []
    for item in items:
        if item["key"] not in known:
            known.add(item["key"])
            out.append(item)
    return out


def gather_company_calendar(ticker):
    """Next earnings date and next ex-dividend date, if known."""
    today = market_today()
    try:
        cal = yf.Ticker(ticker).calendar
    except Exception as e:
        print(f"Calendar unavailable for {ticker}: {e}")
        return {}
    earnings = [d for d in extract_earnings_dates(cal) if d >= today]
    ex_div = None
    if isinstance(cal, dict):
        raw = cal.get("Ex-Dividend Date")
        if isinstance(raw, datetime):
            raw = raw.date()
        if isinstance(raw, date) and raw >= today:
            ex_div = raw
    return {
        "next_earnings": min(earnings) if earnings else None,
        "ex_dividend": ex_div,
    }


def gather_ticker_updates(row):
    """Adds news, analyst actions and key dates to a tracked ticker's row."""
    ticker = row["ticker"]
    row["headlines"] = gather_company_headlines(ticker)
    row["analyst_actions"] = gather_analyst_actions(ticker)
    row["calendar"] = gather_company_calendar(ticker)
    row["big_move"] = is_big_move(row)
    # Benchmarks only matter for putting an unusual move in context.
    row["benchmarks"] = gather_benchmarks(ticker) if row["big_move"] else []
    return row


def seen_items_for(tickers):
    """Keys of everything shown today, saved so it isn't repeated."""
    return {
        r["ticker"]: [headline_key(h) for h in r.get("headlines", [])]
        + [h["url"] for h in r.get("headlines", []) if h.get("url")]
        + [a["key"] for a in r.get("analyst_actions", [])]
        for r in tickers
    }


def gather_group(tickers, with_headlines=False):
    rows = []
    for ticker in tickers:
        quote = get_quote(ticker)
        if quote is None:
            print(f"Skipping {ticker}: no quote data available")
            continue
        row = {
            "ticker": ticker,
            "name": company_name(ticker),
            **quote,
            "headlines": [],
        }
        if with_headlines:
            gather_ticker_updates(row)
        rows.append(row)
    return rows


# Yahoo's sector names mapped to the sector ETF labels above.
_YF_SECTOR_TO_LABEL = {
    "Technology": "Information Technology",
    "Communication Services": "Communication Services",
    "Consumer Cyclical": "Consumer Discretionary",
    "Industrials": "Industrials",
    "Financial Services": "Financials",
    "Healthcare": "Health Care",
    "Consumer Defensive": "Consumer Staples",
    "Energy": "Energy",
    "Utilities": "Utilities",
    "Real Estate": "Real Estate",
    "Basic Materials": "Materials",
}

# Home-market index for exchange-suffixed tickers.
_SUFFIX_INDEX = {
    "PA": ("CAC 40", "^FCHI"),
    "TO": ("S&P/TSX Composite", "^GSPTSE"),
    "L": ("FTSE 100", "^FTSE"),
    "DE": ("DAX", "^GDAXI"),
    "AS": ("AEX", "^AEX"),
    "SW": ("SMI", "^SSMI"),
}

# Optional overrides in config.py, e.g.
# TICKER_BENCHMARKS = {"EL.PA": {"CAC 40": "^FCHI", "Euro Stoxx 50": "^STOXX50E"}}
TICKER_BENCHMARKS = getattr(config, "TICKER_BENCHMARKS", {})


def ticker_benchmarks(ticker):
    """The market (and, for U.S. stocks, sector) to compare a stock against."""
    if ticker in TICKER_BENCHMARKS:
        return list(TICKER_BENCHMARKS[ticker].items())
    if "." in ticker:
        suffix = ticker.rsplit(".", 1)[1].upper()
        return [_SUFFIX_INDEX[suffix]] if suffix in _SUFFIX_INDEX else []
    out = [("S&P 500", "^GSPC")]
    try:
        sector = (yf.Ticker(ticker).info or {}).get("sector")
    except Exception:
        sector = None
    label = _YF_SECTOR_TO_LABEL.get(sector)
    if label and label in SECTOR_ETFS:
        out.append((f"{label} sector", SECTOR_ETFS[label]))
    return out


def gather_benchmarks(ticker):
    out = []
    for label, symbol in ticker_benchmarks(ticker):
        quote = get_quote(symbol)
        if quote is None:
            continue
        out.append({"label": label, "ticker": symbol,
                    "daily": quote["daily"], "stale": quote["stale"],
                    "as_of": quote["as_of"]})
    return out


# Headlines about a company's results are covered in the Earnings Recap,
# so they're kept out of Top Market Stories.
_EARNINGS_TITLE = re.compile(
    r"earnings|\beps\b"
    r"|(?:raises?|raised|cuts?|lowers?|lowered|reaffirms?|boosts?|hikes?|"
    r"trims?|slashes|withdraws?|maintains?) (?:(?:its|their|full-year|"
    r"annual|sales|profit|revenue|\d{4}) ){0,2}(?:guidance|outlook|forecast)"
    r"|(?:strong|weak|solid|record|blowout|disappointing|upbeat|downbeat|"
    r"mixed|soft|stellar|dismal) (?:quarter|results)"
    r"|(?:profit|revenue|net income) (?:jumps?|rises?|falls?|drops?|slumps?|"
    r"surges?|soars?|beats?|misses?|tops?|declines?|grows?|climbs?|slides?)"
    r"|results? (?:beats?|miss(?:es)?|tops?|disappoints?)"
    r"|ahead of (?:its |their )?(?:results|report)"
    r"|(?:to |will )report (?:results|earnings)",
    re.IGNORECASE,
)
# "Beats estimates" is earnings language unless the headline is about an
# economic data release (jobs, inflation, GDP and so on).
_BEAT_MISS = re.compile(
    r"(?:beats?|miss(?:es|ed)?|tops?|topped|exceeds?|exceeded|lags?)"
    r" (?:[\w'.]+ ){0,2}(?:estimates|expectations|forecasts|consensus)",
    re.IGNORECASE,
)
_MACRO_DATA = re.compile(
    r"\b(?:jobs?|payrolls?|employment|unemployment|jobless|inflation|cpi|"
    r"ppi|pce|gdp|economy|economic|retail sales|pmi|housing|home sales|"
    r"consumer confidence|sentiment|wages|claims|data|deficit|trade "
    r"balance|exports|imports|factory|manufacturing|services)\b",
    re.IGNORECASE,
)
# "Quarter"/"Q3" only counts as earnings alongside a results word, so
# macro items like "third-quarter GDP" stay in.
_QUARTER = re.compile(r"\bquarter(?:ly)?\b|\bq[1-4]\b", re.IGNORECASE)
_RESULTS_WORDS = re.compile(
    r"\b(?:results|profits?|revenues?|sales|loss(?:es)?|margins?|"
    r"guidance)\b",
    re.IGNORECASE,
)
# Tell-tale phrases near the top of an article's summary, for stories
# whose headline doesn't mention results (e.g. "Shares slide despite
# strong quarter").
_EARNINGS_SNIPPET = re.compile(
    r"reported (?:its )?(?:first|second|third|fourth|fiscal)[- ]quarter"
    r"|quarterly (?:results|earnings|profit|revenue)"
    r"|earnings per share|adjusted (?:earnings|eps)"
    r"|(?:beat|missed|topped) (?:analysts'? |wall street )?"
    r"(?:estimates|expectations|forecasts)"
    r"|after (?:the company )?report(?:ed|ing) (?:results|earnings)",
    re.IGNORECASE,
)

_OPINION_URL = re.compile(
    r"/opinion|/commentary|/column|breakingviews|/views/|/op-?ed",
    re.IGNORECASE,
)
_OPINION_TITLE = re.compile(r"^\s*(opinion|column|commentary|view)\s*[:|]",
                            re.IGNORECASE)


def is_earnings_story(headline):
    """True if a story is mainly about a company's results."""
    title = headline.get("title", "") or ""
    if _EARNINGS_TITLE.search(title):
        return True
    if _BEAT_MISS.search(title) and not _MACRO_DATA.search(title):
        return True
    if _QUARTER.search(title) and _RESULTS_WORDS.search(title):
        return True
    lead = (headline.get("snippet") or "")[:300]
    return bool(_EARNINGS_SNIPPET.search(lead))


def looks_like_opinion(headline):
    return bool(_OPINION_URL.search(headline.get("url", ""))
                or _OPINION_TITLE.search(headline.get("title", "")))


# ---------------------------------------------------------------------------
# News focus: who the review is for and which sources to trust.
# Everything here can be overridden in config.py.
# ---------------------------------------------------------------------------

DEFAULT_READER_PROFILE = (
    "a Canadian finance student with broad interests "
    "across markets, the economy and business. They hold Canadian, U.S. "
    "and international (developed markets) equity ETFs, as well as "
    "tracking various companies globally. They care most about the U.S. "
    "and Canada: the Fed, the Bank of Canada, Treasury and Canadian "
    "yields, the Canadian dollar, oil, trade and tariffs, banks, credit, "
    "deals and corporate news. From Europe they want only ECB decisions "
    "and ECB policy signals, not other European news. Tech and AI matter "
    "only when a story clearly moves broad markets. The asset-management "
    "and ETF industry is one interest among these, not the main lens. "
    "They like stories with a clear 'so what' and thoughtful, "
    "contrarian analysis."
)

# Outlets searched first for Top Market Stories and the opinion piece.
DEFAULT_NEWS_DOMAINS = [
    "reuters.com", "bloomberg.com", "ft.com", "wsj.com", "cnbc.com",
    "marketwatch.com", "barrons.com", "economist.com", "apnews.com",
    "nytimes.com", "axios.com", "fortune.com", "businessinsider.com",
    "morningstar.com", "theglobeandmail.com", "financialpost.com",
    "bnnbloomberg.ca", "cbc.ca",
]

# Outlets never used (mostly regional business sites that flood the
# results with local-market stories).
DEFAULT_NEWS_EXCLUDE_DOMAINS = [
    "economictimes.indiatimes.com", "timesofindia.indiatimes.com",
    "livemint.com", "business-standard.com", "moneycontrol.com",
    "thehindubusinessline.com", "financialexpress.com", "ndtvprofit.com",
    "businesstoday.in", "zeebiz.com", "thehindu.com", "hindustantimes.com",
    "indianexpress.com", "jakartaglobe.id", "thejakartapost.com",
    "antaranews.com", "tempo.co", "kontan.co.id", "cnbcindonesia.com",
    "bisnis.com", "theedgemalaysia.com", "thestar.com.my",
    "bworldonline.com", "inquirer.net", "bangkokpost.com",
    "vietnamnews.vn", "dawn.com", "tribune.com.pk",
]

# Extra outlets searched for tech and AI news, on top of the ones above
# (big tech stories often break at tech outlets before the business press).
# Empty by default, so tech stories come only from the business press
# above. Add outlets (e.g. "techcrunch.com") in config.py to widen it.
DEFAULT_TECH_NEWS_DOMAINS = []

READER_PROFILE = getattr(config, "READER_PROFILE", DEFAULT_READER_PROFILE)
TECH_NEWS_DOMAINS = getattr(config, "TECH_NEWS_DOMAINS",
                            DEFAULT_TECH_NEWS_DOMAINS)
NEWS_DOMAINS = getattr(config, "NEWS_DOMAINS", DEFAULT_NEWS_DOMAINS)
NEWS_EXCLUDE_DOMAINS = getattr(config, "NEWS_EXCLUDE_DOMAINS",
                               DEFAULT_NEWS_EXCLUDE_DOMAINS)

def _domain(url):
    host = (urlparse(str(url or "")).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _from_domain(url, domains):
    host = _domain(url)
    return any(host == d or host.endswith("." + d) for d in domains)


def is_off_interest(headline):
    """True for stories from excluded outlets."""
    return _from_domain(headline.get("url"), NEWS_EXCLUDE_DOMAINS)


def _focused_search(queries, days, per_query=10, min_results=12,
                    domains=None):
    """
    Search the preferred outlets first. If that comes back thin, widen to
    the whole web (minus excluded outlets) so the section isn't empty.
    """
    domains = NEWS_DOMAINS if domains is None else domains
    results = []
    for query in queries:
        results.extend(tavily_search(
            query, days=days, max_results=per_query,
            include_domains=domains or None,
            exclude_domains=NEWS_EXCLUDE_DOMAINS or None,
        ))
    if len(dedupe_headlines(results)) < min_results:
        print("Preferred outlets returned few results; widening search.")
        for query in queries:
            results.extend(tavily_search(
                query, days=days, max_results=per_query,
                exclude_domains=NEWS_EXCLUDE_DOMAINS or None,
            ))
    return results


def _preferred_first(items, domains=None):
    """Newest first, but stories from preferred outlets ahead of others."""
    domains = NEWS_DOMAINS if domains is None else domains
    items = sort_by_recency(items)
    return ([h for h in items if _from_domain(h.get("url"), domains)]
            + [h for h in items
               if not _from_domain(h.get("url"), domains)])


def gather_market_news(limit=20, opinion_limit=8, tech_limit=3):
    """
    Major stories since the last report, from markets, the economy and
    tech, minus earnings coverage and excluded outlets, plus a separate
    pool of opinion pieces.
    """
    print("Gathering market news from the web...")
    today = market_today().strftime("%B %d, %Y")
    # Look back to the last report, so Monday's edition picks up weekend
    # news instead of only the last day.
    window = max(news_window_hours(), 30)
    days = max(1, math.ceil(window / 24))
    print(f"News window: {window:.0f} hours")

    queries = getattr(config, "NEWS_QUERIES", None) or [
        f"Wall Street stocks bonds Federal Reserve markets {today}",
        f"Treasury yields inflation economy investors {today}",
        f"Bank of Canada TSX Canadian dollar economy {today}",
        f"Canada U.S. trade tariffs markets {today}",
        f"ECB European Central Bank interest rates Lagarde {today}",
        f"oil gold dollar commodities markets {today}",
        f"asset management ETF fund flows private credit wealth {today}",
        f"banks mergers deals Wall Street {today}",
    ]
    results = _focused_search(queries, days=days)

    # Keep only stories since the last report; drop earnings and stories
    # from excluded outlets.
    results = [h for h in results if is_recent(h, window)]
    dropped = [h for h in results if is_earnings_story(h)]
    results = [h for h in results if not is_earnings_story(h)]
    off_topic = [h for h in results if is_off_interest(h)]
    results = [h for h in results if not is_off_interest(h)]
    # Opinion pieces that turn up in the news search join the opinion pool.
    found_opinion = [h for h in results if looks_like_opinion(h)]
    results = [h for h in results if not looks_like_opinion(h)]
    results = _preferred_first(dedupe_headlines(results))[:limit]

    # Tech and AI headlines join the same pool, so a big tech story can
    # win one of the four slots. They're searched separately (including
    # tech outlets) so they aren't crowded out by markets coverage.
    tech_queries = getattr(config, "TECH_NEWS_QUERIES", None) or [
        f"megacap tech stocks Nasdaq market moves Nvidia Apple {today}",
        f"tech antitrust regulation market impact {today}",
    ]
    tech_domains = list(dict.fromkeys(list(NEWS_DOMAINS)
                                      + list(TECH_NEWS_DOMAINS)))
    tech = _focused_search(tech_queries, days=days, min_results=8,
                           domains=tech_domains)
    tech = [h for h in tech
            if is_recent(h, window) and not is_earnings_story(h)
            and not is_off_interest(h) and not looks_like_opinion(h)]
    titles = {h["title"].strip().lower() for h in results}
    tech = [h for h in _preferred_first(dedupe_headlines(tech), tech_domains)
            if h["title"].strip().lower() not in titles][:tech_limit]
    results += tech
    for h in results:
        h["kind"] = "news"

    opinion_queries = getattr(config, "OPINION_QUERIES", None) or [
        f"opinion column markets economy investors {today}",
        f"columnist Fed interest rates stocks bubble {today}",
        f"Breakingviews FT Alphaville Bloomberg Opinion markets {today}",
        f"Globe and Mail Financial Post opinion economy markets {today}",
    ]
    opinions = list(found_opinion) + _focused_search(
        opinion_queries, days=max(2, days), min_results=6
    )
    opinions = [h for h in opinions
                if is_recent(h, max(54, window)) and not is_earnings_story(h)
                and not is_off_interest(h)]
    titles = {h["title"].strip().lower() for h in results}
    opinions = [h for h in _preferred_first(dedupe_headlines(opinions))
                if h["title"].strip().lower() not in titles]
    # Clearly labelled opinion pieces first, then other commentary results.
    opinions.sort(key=lambda h: not looks_like_opinion(h))

    # Only offer opinion pieces whose full text can be read. An opinion
    # column is too specific for other outlets to cover the same story, so
    # a paywalled one could only ever get a one-paragraph summary.
    candidates = opinions[:OPINION_READ_LIMIT]
    texts = tavily_extract([h.get("url") for h in candidates])
    readable = []
    for h in candidates:
        text = texts.get(h.get("url"), "")
        if len(text) >= FULL_TEXT_MIN_CHARS:
            h["full_text"] = text
            readable.append(h)
    unreadable = len(candidates) - len(readable)
    # Prefer pieces that are clearly labelled opinion; otherwise let the
    # AI judge from the readable commentary search results.
    labelled = [h for h in readable if looks_like_opinion(h)]
    opinions = (labelled or readable)[:opinion_limit]
    for h in opinions:
        h["kind"] = "opinion"

    print(
        f"Market news: {len(results)} stories ({len(tech)} from the tech "
        f"search), {len(opinions)} readable opinion "
        f"candidates ({len(labelled)} clearly labelled, {unreadable} "
        f"dropped as unreadable), "
        f"{len(dropped)} earnings and {len(off_topic)} excluded-outlet "
        f"headlines removed"
    )
    combined = results + opinions
    for i, r in enumerate(combined, start=1):
        print(f"  [{i}] ({r['kind']}) {r['title']} — {r['publisher']}")
    return combined


def gather_sectors(mapping):
    rows = []
    for label, ticker in mapping.items():
        quote = get_quote(ticker)
        if quote is None:
            print(f"Could not fetch ETF data for {label} ({ticker})")
            continue
        rows.append({"label": label, "ticker": ticker, **quote})
    return rows


# ---------------------------------------------------------------------------
# Portfolio calculations
# ---------------------------------------------------------------------------

def calculate_weighted_portfolio_return(rows, field, weights=None):
    if weights is None:
        weights = PORTFOLIO_WEIGHTS
    if not weights:
        return None
    weighted_sum = total_weight = 0.0
    for row in rows:
        value = row.get(field)
        weight = weights.get(row["ticker"])
        if value is None or weight is None:
            continue
        weighted_sum += value * weight
        total_weight += weight
    if total_weight == 0:
        return None
    return weighted_sum / total_weight


# ---------------------------------------------------------------------------
# Rates and cross-asset
# ---------------------------------------------------------------------------

def get_treasury_curve():
    """
    Daily par yield curve straight from the U.S. Treasury, which publishes
    the same afternoon. (FRED's copy lags a day, which is why the old
    report showed yesterday's yields.)
    """
    today = market_today()
    earliest_needed = today - timedelta(days=RATES_CHART_DAYS)
    year = today.year
    rows = []
    for y in (year, year - 1):
        url = (
            "https://home.treasury.gov/resource-center/data-chart-center/"
            f"interest-rates/daily-treasury-rates.csv/{y}/all"
            f"?type=daily_treasury_yield_curve&field_tdr_date_value={y}"
            "&page&_format=csv"
        )
        try:
            r = requests.get(
                url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}
            )
            r.raise_for_status()
        except Exception as e:
            print(f"Treasury curve fetch failed for {y}: {e}")
            continue
        for row in csv.DictReader(io.StringIO(r.text)):
            try:
                d = datetime.strptime(row.get("Date", ""), "%m/%d/%Y").date()
            except ValueError:
                continue
            rows.append((d, row))
        # Stop once we have the latest two days and enough chart history.
        if len(rows) >= 2 and min(d for d, _ in rows) <= earliest_needed:
            break
    rows.sort(key=lambda x: x[0])
    return rows


def get_fred_series(series_id):
    """Fallback: two latest observations from FRED (lags by one day)."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
    except Exception as e:
        print(f"FRED {series_id} failed: {e}")
        return None
    obs = []
    for row in csv.DictReader(io.StringIO(response.text)):
        raw = row.get(series_id)
        if raw in (None, "", "."):
            continue
        try:
            obs.append({"date": row.get("observation_date"), "value": float(raw)})
        except ValueError:
            continue
    if len(obs) < 2:
        return None
    return obs[-2], obs[-1]


def _to_float(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def gather_rates(curve=None):
    tenors = [("2Y Treasury", "2 Yr", "DGS2"),
              ("10Y Treasury", "10 Yr", "DGS10"),
              ("30Y Treasury", "30 Yr", "DGS30")]
    rates = []

    if curve is None:
        curve = get_treasury_curve()
    if len(curve) >= 2:
        (prev_date, prev_row), (last_date, last_row) = curve[-2], curve[-1]
        for label, column, _ in tenors:
            latest = _to_float(last_row.get(column))
            previous = _to_float(prev_row.get(column))
            if latest is None or previous is None:
                continue
            rates.append({
                "label": label,
                "value": latest,
                "daily_bps": (latest - previous) * 100,
                "as_of": last_date.isoformat(),
            })
    if not rates:
        print("Treasury curve unavailable; falling back to FRED.")
        for label, _, series_id in tenors:
            result = get_fred_series(series_id)
            if not result:
                continue
            previous, latest = result
            rates.append({
                "label": label,
                "value": latest["value"],
                "daily_bps": (latest["value"] - previous["value"]) * 100,
                "as_of": latest["date"],
            })

    # 2s10s curve slope
    by_label = {r["label"]: r for r in rates}
    two, ten = by_label.get("2Y Treasury"), by_label.get("10Y Treasury")
    if two and ten:
        rates.append({
            "label": "2s10s Spread",
            "value": ten["value"] - two["value"],
            "daily_bps": ten["daily_bps"] - two["daily_bps"],
            "as_of": ten["as_of"],
            "is_spread": True,
        })
    return rates


def rate_history(curve):
    """Daily 2Y / 10Y / 30Y yields and 2s10s over the chart window."""
    cutoff = market_today() - timedelta(days=RATES_CHART_DAYS)
    history = []
    for d, row in curve:
        if d < cutoff:
            continue
        two = _to_float(row.get("2 Yr"))
        ten = _to_float(row.get("10 Yr"))
        thirty = _to_float(row.get("30 Yr"))
        if two is None or ten is None or thirty is None:
            continue
        history.append({"date": d, "2Y": two, "10Y": ten, "30Y": thirty,
                        "2s10s": (ten - two) * 100})
    return history


def build_rates_chart(history):
    """
    Two-panel PNG: yields on top, 2s10s spread (bps) underneath.
    Returns the image bytes, or None if there's too little data or the
    chart can't be drawn, in which case the email simply goes without it.
    """
    if len(history) < 5:
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except Exception as e:
        print(f"Rates chart skipped (matplotlib unavailable): {e}")
        return None

    try:
        plt.rcParams.update({
            "font.family": "serif",
            "font.serif": ["Times New Roman", "Liberation Serif",
                           "DejaVu Serif"],
            "font.size": 10,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": "#444",
            "axes.grid": True,
            "grid.color": "#e3e3e3",
            "grid.linewidth": 0.6,
        })
        dates = [h["date"] for h in history]
        fig, (top, bottom) = plt.subplots(
            2, 1, figsize=(7.2, 5.2), sharex=True,
            gridspec_kw={"height_ratios": [2.2, 1], "hspace": 0.12},
        )

        series = [("2Y", "#1b6ca8"), ("10Y", "#d95f02"), ("30Y", "#2e8b57")]
        for key, color in series:
            values = [h[key] for h in history]
            top.plot(dates, values, color=color, linewidth=1.8)
            top.annotate(
                f"{key} {values[-1]:.2f}%", xy=(dates[-1], values[-1]),
                xytext=(6, 0), textcoords="offset points",
                va="center", color=color, fontweight="bold",
            )
        top.set_ylabel("Yield (%)")
        top.yaxis.set_major_formatter(
            matplotlib.ticker.FormatStrFormatter("%.2f")
        )
        top.set_title(
            f"U.S. Treasury yields, last {RATES_CHART_DAYS} days",
            loc="left", fontsize=12, fontweight="bold",
        )

        spread = [h["2s10s"] for h in history]
        bottom.plot(dates, spread, color="#333", linewidth=1.6)
        bottom.fill_between(dates, spread, 0, where=[v >= 0 for v in spread],
                            color="#008000", alpha=0.12, interpolate=True)
        bottom.fill_between(dates, spread, 0, where=[v < 0 for v in spread],
                            color="#b00000", alpha=0.12, interpolate=True)
        bottom.axhline(0, color="#777", linewidth=0.8)
        bottom.annotate(
            f"2s10s {spread[-1]:+.0f} bps", xy=(dates[-1], spread[-1]),
            xytext=(6, 0), textcoords="offset points",
            va="center", color="#333", fontweight="bold",
        )
        bottom.set_ylabel("2s10s (bps)")
        bottom.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
        bottom.xaxis.set_major_locator(
            mdates.AutoDateLocator(minticks=4, maxticks=8)
        )
        # leave room on the right for the end-of-line labels
        top.set_xlim(dates[0], dates[-1] + (dates[-1] - dates[0]) * 0.16)

        fig.text(0.01, 0.005, "Source: U.S. Treasury daily par yield curve",
                 fontsize=8, color="#555")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=150, bbox_inches="tight",
                    facecolor="white")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print(f"Rates chart failed: {e}")
        return None


def gather_macro_data():
    curve = get_treasury_curve()
    data = {"rates": gather_rates(curve), "cross_asset": []}
    data["rates_chart"] = build_rates_chart(rate_history(curve))
    cross_asset_map = {
        "DXY": "DX-Y.NYB",
        "Gold": "GC=F",
        "Brent Crude": "BZ=F",
        "VIX": "^VIX",
    }
    for label, ticker in cross_asset_map.items():
        quote = get_quote(ticker)
        if quote is None:
            continue
        data["cross_asset"].append({
            "label": label,
            "ticker": ticker,
            "value": quote["price"],
            **quote,
        })
    return data


# ---------------------------------------------------------------------------
# Earnings: recent results and upcoming reports
# ---------------------------------------------------------------------------

_NASDAQ_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}

_TIME_LABELS = {
    "time-pre-market": "Before open",
    "time-after-hours": "After close",
    "time-not-supplied": "Time n/a",
}


def parse_money(value):
    if not value:
        return 0.0
    cleaned = re.sub(r"[^0-9.\-]", "", str(value))
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def format_cap(value):
    if not value:
        return "—"
    if value >= 1e12:
        return f"${value / 1e12:.2f}T"
    if value >= 1e9:
        return f"${value / 1e9:.1f}B"
    return f"${value / 1e6:.0f}M"


def fmt_clock(dt):
    """'6:42 PM ET' style label for an aware datetime."""
    if not dt:
        return ""
    return dt.astimezone(MARKET_TZ).strftime("%I:%M %p ET").lstrip("0")


def _after_hours_quote(ticker, regular_close):
    """
    Latest after-hours (post-4:00 PM ET) price for today, and its change
    versus today's regular-session close. Returns None if nothing has
    traded after the close yet or the data isn't available.
    """
    if not regular_close or "^" in ticker:
        return None
    today = market_today()
    stock = yf.Ticker(ticker)
    price = stamp = None

    # Primary source: one-minute bars including extended hours.
    try:
        intra = stock.history(
            period="5d", interval="1m", prepost=True, auto_adjust=False
        )
    except Exception as e:
        print(f"After-hours fetch failed for {ticker}: {e}")
        intra = None
    if intra is not None and not intra.empty and "Close" in intra:
        intra = intra.dropna(subset=["Close"])
        for ts, close in zip(intra.index, intra["Close"].tolist()):
            local = (ts.tz_convert(MARKET_TZ) if ts.tzinfo is not None
                     else ts.tz_localize(MARKET_TZ))
            if local.date() == today and local.hour >= 16:
                price, stamp = float(close), local.to_pydatetime()

    # Fallback: Yahoo's quote summary, which carries a post-market price.
    if price is None:
        try:
            info = stock.info or {}
            p, t = info.get("postMarketPrice"), info.get("postMarketTime")
            if p and t:
                local = datetime.fromtimestamp(int(t), tz=timezone.utc)
                local = local.astimezone(MARKET_TZ)
                if local.date() == today and local.hour >= 16:
                    price, stamp = float(p), local
        except Exception:
            pass

    if price is None:
        return None
    return {
        "price": price,
        "change": (price - regular_close) / regular_close * 100,
        "as_of": stamp,
    }


def fetch_earnings_calendar(day):
    """All companies reporting on a given date (Nasdaq earnings calendar)."""
    try:
        r = requests.get(
            "https://api.nasdaq.com/api/calendar/earnings",
            params={"date": day.isoformat()},
            headers=_NASDAQ_HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        payload = r.json() or {}
    except Exception as e:
        print(f"Earnings calendar failed for {day}: {e}")
        return None

    rows = ((payload.get("data") or {}).get("rows")) or []
    out = []
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        out.append({
            "ticker": symbol,
            "name": str(row.get("name") or symbol).strip(),
            "date": day,
            "timing": _TIME_LABELS.get(row.get("time"), "Time n/a"),
            "market_cap": parse_money(row.get("marketCap")),
            "eps_forecast": str(row.get("epsForecast") or "").strip(),
            "eps_actual": str(row.get("eps") or "").strip(),
            "surprise": str(row.get("surprise") or "").strip(),
        })
    return out


def gather_recent_earnings():
    """
    Biggest companies reporting today (before the open, after the close,
    or time not supplied). Companies that reported after the previous
    session's close are left out: they were already covered, with their
    after-hours move, in the previous day's email.
    """
    today = market_today()

    candidates = []
    calendar_ok = False

    today_rows = fetch_earnings_calendar(today)
    if today_rows is not None:
        calendar_ok = True
        candidates += today_rows

    candidates = [
        c for c in candidates if c["market_cap"] >= RECENT_EARNINGS_MIN_CAP
    ]
    candidates.sort(key=lambda c: c["market_cap"], reverse=True)
    candidates = list({c["ticker"]: c for c in candidates}.values())
    candidates = candidates[:RECENT_EARNINGS_LIMIT]

    for c in candidates:
        _EXTRA_NAMES.setdefault(c["ticker"], c["name"])
        quote = get_quote(c["ticker"])
        fresh = quote is not None and not quote["stale"]

        # Regular-session move and close today, and any trading since the
        # 4 PM close.
        c["session"] = quote["daily"] if fresh else None
        c["close"] = quote["price"] if fresh else None
        c["prev_close"] = quote.get("prev_close") if fresh else None
        ah = _after_hours_quote(c["ticker"], c["close"])
        c["after_hours"] = ah["change"] if ah else None
        c["after_hours_price"] = ah["price"] if ah else None
        c["after_hours_time"] = ah["as_of"] if ah else None

        reported_after_today_close = (
            c["date"] == today and c["timing"] == "After close"
        )
        c["reported_after_today_close"] = reported_after_today_close
        if reported_after_today_close:
            # The session move happened before the numbers came out, so
            # the after-hours move is the real earnings reaction.
            c["reaction"] = c["after_hours"]
            c["reaction_source"] = "after_hours"
            if ah:
                c["reaction_note"] = (
                    f"Reported after today's close; stock "
                    f"{format_pct(ah['change'])} in after-hours trading "
                    f"as of {fmt_clock(ah['as_of'])} (preliminary, thin volume)"
                )
            else:
                c["reaction_note"] = (
                    "Reported after today's close; no after-hours trades "
                    "recorded yet"
                )
        elif c["session"] is not None:
            c["reaction"] = c["session"]
            c["reaction_source"] = "session"
            c["reaction_note"] = f"Stock {format_pct(c['session'])} today"
            if ah:
                c["reaction_note"] += (
                    f", {format_pct(ah['change'])} after hours"
                )
        else:
            c["reaction"] = None
            c["reaction_source"] = None
            c["reaction_note"] = "Price reaction unavailable"

        news = tavily_search(
            f'"{c["name"]}" quarterly earnings results revenue guidance',
            days=3,
            max_results=6,
        )
        relevant = [
            h for h in news
            if mentions_company(c["ticker"], f"{h['title']} {h['snippet']}")
        ]
        c["headlines"] = sort_by_recency(dedupe_headlines(relevant))[:4]

    general = []
    if len(candidates) < 3:
        print("Few earnings candidates; adding general earnings news search.")
        general = tavily_search(
            f"major company quarterly earnings results "
            f"{today.strftime('%B %d, %Y')}",
            days=2,
            max_results=8,
        )
        general = dedupe_headlines(general)

    print(
        f"Recent earnings: {len(candidates)} companies "
        f"(calendar {'ok' if calendar_ok else 'unavailable'})"
    )
    return {"companies": candidates, "general": general}


def extract_earnings_dates(calendar):
    """Handle common yfinance earnings calendar formats."""
    results = []
    if calendar is None:
        return results

    def norm(value):
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if hasattr(value, "to_pydatetime"):
            try:
                return value.to_pydatetime().date()
            except Exception:
                return None
        return None

    if isinstance(calendar, dict):
        raw = calendar.get("Earnings Date")
        if raw is None:
            return results
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        return [d for d in (norm(v) for v in raw) if d]

    try:
        if hasattr(calendar, "index") and "Earnings Date" in calendar.index:
            row = calendar.loc["Earnings Date"]
            values = row.tolist() if hasattr(row, "tolist") else [row]
            results = [d for d in (norm(v) for v in values) if d]
    except Exception:
        pass
    return results


def next_business_days(start, count):
    days, d = [], start
    while len(days) < count:
        d = next_day(d)
        if d.weekday() < 5:
            days.append(d)
    return days


def gather_upcoming_earnings():
    """
    Largest reports over the next two business days, plus any tracked
    holdings in that window, each with preview coverage for the AI blurb.
    """
    today = market_today()
    window = next_business_days(today, UPCOMING_EARNINGS_DAYS)
    horizon = window[-1]
    tracked = list(dict.fromkeys(config.TICKERS + config.PORTFOLIO))

    upcoming = []
    for day in window:
        rows = fetch_earnings_calendar(day) or []
        upcoming += [
            r for r in rows if r["market_cap"] >= UPCOMING_EARNINGS_MIN_CAP
        ]

    upcoming.sort(key=lambda r: r["market_cap"], reverse=True)
    upcoming = upcoming[:UPCOMING_EARNINGS_LIMIT]
    listed = {r["ticker"] for r in upcoming}

    # Always include tracked holdings reporting in the window.
    for ticker in tracked:
        try:
            dates = extract_earnings_dates(yf.Ticker(ticker).calendar)
        except Exception as e:
            print(f"Calendar check failed for {ticker}: {e}")
            continue
        for d in dates:
            if today < d <= horizon:
                base = ticker.split(".")[0]
                if ticker in listed or base in listed:
                    for r in upcoming:
                        if r["ticker"] in (ticker, base):
                            r["tracked"] = True
                else:
                    try:
                        cap = float(
                            yf.Ticker(ticker).fast_info.get("marketCap") or 0
                        )
                    except Exception:
                        cap = 0.0
                    upcoming.append({
                        "ticker": ticker,
                        "name": company_name(ticker),
                        "date": d,
                        "timing": "Time n/a",
                        "market_cap": cap,
                        "eps_forecast": "",
                        "tracked": True,
                    })
                break

    for r in upcoming:
        r.setdefault("tracked", r["ticker"] in tracked)
        _EXTRA_NAMES.setdefault(r["ticker"], r["name"])

        news = tavily_search(
            f'"{r["name"]}" earnings preview what to expect analysts',
            days=7,
            max_results=6,
            # Basic search costs 1 Tavily credit instead of 2; previews
            # only need a few headlines about one named company.
            depth="basic",
        )
        relevant = [
            h for h in news
            if mentions_company(r["ticker"], f"{h['title']} {h['snippet']}")
        ]
        r["headlines"] = sort_by_recency(dedupe_headlines(relevant))[:3]

    upcoming.sort(key=lambda r: (r["date"], -r["market_cap"]))
    print(
        f"Upcoming earnings ({window[0]} to {horizon}): "
        f"{', '.join(r['ticker'] for r in upcoming) or 'none'}"
    )
    return upcoming


def gather_macro_headlines():
    """Macro-related headlines from Yahoo's market feeds."""
    macro_keywords = [
        "fed", "inflation", "cpi", "ppi", "jobs", "payroll", "rate",
        "treasury", "yield", "gdp", "employment", "consumer", "economic",
    ]
    out, seen = [], set()
    for source in ["SPY", "^TNX", "^VIX", "TLT"]:
        for h in get_headlines(source, limit=10):
            if not is_recent(h, 48):
                continue
            title = h["title"].lower()
            if not any(k in title for k in macro_keywords):
                continue
            if title in seen:
                continue
            seen.add(title)
            out.append(h)
            if len(out) >= 6:
                return out
    return out


def gather_lookahead():
    return {
        "earnings": gather_upcoming_earnings(),
        "macro": gather_macro_headlines(),
    }


# ---------------------------------------------------------------------------
# AI models
#
# Each run, the commentary is written by the best free model on OpenRouter,
# chosen fresh from the benchmark scores OpenRouter publishes alongside its
# model list (Artificial Analysis indices). The next few best free models
# are lined up behind it, and the fallback (gpt-oss on Groq) comes last, so
# a single provider's bad night never stops the email. If the ranking can't
# be fetched, the report goes straight to the fallback.
#
# Settings in config.py (all optional):
#   AI_AUTO_PICK         True to rank free OpenRouter models (default True)
#   AI_AUTO_PICK_COUNT   how many top-ranked free models to try (default 3)
#   AI_RANK_BY           which score to rank on (default "intelligence_index";
#                        "finance_and_accounting_index" also works)
#   AI_FALLBACK_MODELS   models tried after the ranked ones
#   AI_MODELS            a fixed list, used instead when AI_AUTO_PICK is False
# ---------------------------------------------------------------------------

DEFAULT_FALLBACK_MODELS = [
    {"provider": "groq",
     "model": "openai/gpt-oss-120b",
     "name": "gpt-oss"},
]

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
# Skip free models too small to hold the longest prompts plus the answer.
MIN_CONTEXT_TOKENS = 64000

AI_PROVIDERS = {
    "openrouter": {
        "label": "OpenRouter",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "key_setting": "OPENROUTER_API_KEY",
        # Requests are counted, not tokens, on OpenRouter's free tier, and
        # the newer models think for longer before answering. Their hidden
        # reasoning counts against max_tokens, so give them more room.
        "token_multiplier": 3,
        "max_attempts": 3,
    },
    "groq": {
        "label": "Groq",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key_setting": "GROQ_API_KEY",
        "token_multiplier": 1,
        "max_attempts": 6,
    },
}

# A model that fails this many separate requests in one run is skipped for
# the rest of that run, so an outage costs a few minutes, not twenty.
MAX_MODEL_FAILURES_PER_RUN = 2

_skipped_models = set()
_skipped_providers = set()
_model_failures = {}
# Display names of the models that actually wrote parts of this report,
# in order of first use, for the email footer.
AI_MODELS_USED = []
# Which model wrote each AI request that ended up in the report, keyed by
# the request's label, with how much text it wrote. A retry overwrites
# the first attempt; callers that keep the first attempt restore it.
AI_CONTRIBUTIONS = {}

# Report parts, in email order, and the AI request label(s) behind each.
# "story" covers every individual "story: <headline>" request.
AI_REPORT_PARTS = [
    ("Executive Summary", "overview"),
    ("Company Review", "tickers"),
    ("Story Selection", "story picks"),
    ("Top Market Stories", "story"),
    ("Earnings Recap", "earnings recap"),
    ("Earnings Previews", "earnings previews"),
    ("Investment Implications", "overview"),
    ("Forward View", "overview"),
    ("Bottom Line", "overview"),
]
# Picking stories is a selection, not writing, so it's named in the note
# but left out of the percentages.
AI_UNWRITTEN_LABELS = {"story picks"}


def _is_free(model):
    """True if OpenRouter charges nothing for this model."""
    if model.get("id", "").endswith(":free"):
        return True
    pricing = model.get("pricing") or {}
    try:
        return (float(pricing.get("prompt", 1)) == 0
                and float(pricing.get("completion", 1)) == 0)
    except (TypeError, ValueError):
        return False


def _benchmark_score(model, metric):
    """The model's Artificial Analysis score on `metric`, or None."""
    scores = ((model.get("benchmarks") or {}).get("artificial_analysis")
              or {})
    value = scores.get(metric)
    return value if isinstance(value, (int, float)) else None


def _display_name(model):
    """'DeepSeek: DeepSeek V4.1 Flash (free)' -> 'DeepSeek V4.1 Flash'."""
    name = model.get("name") or model["id"]
    name = re.sub(r"\s*\(free\)\s*$", "", name, flags=re.I)
    return name.split(": ", 1)[-1].strip() or model["id"]


def rank_free_openrouter_models(metric="intelligence_index", limit=3):
    """Free OpenRouter models that write text, best score on `metric`
    first, as AI_MODELS entries. Free versions often carry no score of
    their own, so the paid version of the same model lends its score.
    Models with no score at all are left out rather than guessed at.
    Returns [] if the list can't be fetched."""
    headers = {}
    if config.OPENROUTER_API_KEY:
        headers["Authorization"] = f"Bearer {config.OPENROUTER_API_KEY}"
    try:
        response = requests.get(OPENROUTER_MODELS_URL, headers=headers,
                                timeout=30)
        response.raise_for_status()
        models = response.json().get("data") or []
    except Exception as e:
        print(f"Couldn't fetch OpenRouter's model list ({type(e).__name__}: "
              f"{e}); using the fallback model(s).")
        return []

    by_id = {m.get("id"): m for m in models if m.get("id")}
    by_slug = {m.get("canonical_slug"): m for m in models
               if m.get("canonical_slug")}
    today = datetime.now(timezone.utc).date().isoformat()

    ranked = []
    for m in models:
        model_id = m.get("id", "")
        if not _is_free(m):
            continue
        # Aliases ("~vendor/latest") and OpenRouter's own routers would
        # duplicate or hide a real model.
        if model_id.startswith(("~", "openrouter/")) or m.get("alias_target"):
            continue
        arch = m.get("architecture") or {}
        if "text" not in (arch.get("input_modalities") or ["text"]):
            continue
        if "text" not in (arch.get("output_modalities") or ["text"]):
            continue
        if (m.get("context_length") or 0) < MIN_CONTEXT_TOKENS:
            continue
        expires = m.get("expiration_date")
        if expires and str(expires)[:10] <= today:
            continue

        score = _benchmark_score(m, metric)
        if score is None:
            paid = (by_id.get(model_id.rsplit(":free", 1)[0])
                    or by_slug.get(m.get("canonical_slug")))
            if paid:
                score = _benchmark_score(paid, metric)
        if score is None:
            continue
        ranked.append((score, m.get("created") or 0, m))

    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)

    print(f"Free OpenRouter models ranked by {metric}:")
    for score, _, m in ranked[:10]:
        print(f"  {score:>5}  {m['id']}")
    if not ranked:
        print("  (none with a published score)")

    return [{"provider": "openrouter", "model": m["id"],
             "name": _display_name(m), "score": score}
            for score, _, m in ranked[:limit]]


_model_order = None


def _ai_models():
    """The models to try, in order. Worked out once per run."""
    global _model_order
    if _model_order is None:
        fallback = (getattr(config, "AI_FALLBACK_MODELS", None)
                    or DEFAULT_FALLBACK_MODELS)
        if getattr(config, "AI_AUTO_PICK", True):
            picked = rank_free_openrouter_models(
                metric=getattr(config, "AI_RANK_BY", "intelligence_index"),
                limit=getattr(config, "AI_AUTO_PICK_COUNT", 3),
            )
            models = picked + [f for f in fallback
                               if f["model"] not in {p["model"] for p in picked}]
        else:
            models = getattr(config, "AI_MODELS", None) or fallback
        _model_order = [m for m in models if m.get("provider") in AI_PROVIDERS]
        print("AI model order for this run: "
              + " -> ".join(m.get("name", m["model"]) for m in _model_order))
    return _model_order


def ai_credit():
    """Name(s) of the AI model(s) that wrote this report, for the footer."""
    names = []
    for c in AI_CONTRIBUTIONS.values():
        if c["model"] not in names:
            names.append(c["model"])
    return names or AI_MODELS_USED or [m.get("name", m["model"])
                                       for m in _ai_models()[:1]]


def _written_chars(value):
    """Characters of text in a parsed model reply (all string values)."""
    if isinstance(value, str):
        return len(value.strip())
    if isinstance(value, dict):
        return sum(_written_chars(v) for v in value.values())
    if isinstance(value, list):
        return sum(_written_chars(v) for v in value)
    return 0


def _whole_percentages(amounts):
    """Round shares to whole percentages that still add up to 100."""
    total = sum(amounts.values())
    if not total:
        return {k: 0 for k in amounts}
    exact = {k: v * 100 / total for k, v in amounts.items()}
    result = {k: int(v) for k, v in exact.items()}
    leftover = 100 - sum(result.values())
    for k in sorted(exact, key=lambda k: exact[k] - result[k],
                    reverse=True)[:leftover]:
        result[k] += 1
    return result


def build_ai_attribution_note():
    """One line per model: its share of the AI-written text and the
    report parts it wrote. Empty if no AI text made it into the report."""
    if not AI_CONTRIBUTIONS:
        return ""

    def entries_for(key):
        if key == "story":
            return [c for k, c in AI_CONTRIBUTIONS.items()
                    if k.startswith("story: ")]
        return [AI_CONTRIBUTIONS[key]] if key in AI_CONTRIBUTIONS else []

    chars, parts = {}, {}
    for key, c in AI_CONTRIBUTIONS.items():
        chars.setdefault(c["model"], 0)
        parts.setdefault(c["model"], [])
        if key not in AI_UNWRITTEN_LABELS:
            chars[c["model"]] += c["chars"]

    for part, key in AI_REPORT_PARTS:
        entries = entries_for(key)
        for model in parts:
            mine = sum(1 for c in entries if c["model"] == model)
            if not mine:
                continue
            if key == "story" and mine < len(entries):
                parts[model].append(f"{part} ({mine} of {len(entries)})")
            else:
                parts[model].append(part)

    shares = _whole_percentages(chars)
    lines = [
        f"<b>{html_escape(model)}</b> {shares[model]}%: "
        f"{html_escape(', '.join(parts[model]))}"
        for model in sorted(parts, key=lambda m: -shares[m])
    ]
    return "AI-written content, by share of text:<br>" + "<br>".join(lines)


def build_sources_credit():
    """Footer list of data sources, ending with the AI model(s) used."""
    sources = ["Yahoo Finance", "Tavily", "U.S. Treasury", "Nasdaq", "FRED"]
    sources += ai_credit()
    sources = [html_escape(s) for s in sources]
    return ", ".join(sources[:-1]) + " &amp; " + sources[-1]


def _retry_after_seconds(response, default=20.0, cap=65.0):
    header = response.headers.get("retry-after")
    if header:
        try:
            return min(float(header) + 1, cap)
        except ValueError:
            pass
    match = re.search(r"try again in ([\d.]+)(ms|s|m)", response.text)
    if match:
        value, unit = float(match.group(1)), match.group(2)
        secs = value / 1000 if unit == "ms" else value * 60 if unit == "m" else value
        return min(secs + 1, cap)
    return default


def _ai_call(prompt, max_tokens=4000, temperature=0.3, label="ai"):
    """Ask each configured model in turn until one returns usable JSON."""
    for entry in _ai_models():
        model, provider = entry["model"], entry["provider"]
        name = entry.get("name", model)
        if model in _skipped_models or provider in _skipped_providers:
            continue
        settings = AI_PROVIDERS[provider]
        api_key = getattr(config, settings["key_setting"], "")
        if not api_key:
            print(f"{settings['label']} key missing ({settings['key_setting']}); "
                  f"skipping {name}.")
            _skipped_providers.add(provider)
            continue

        parsed = _call_model(entry, settings, api_key, prompt, max_tokens,
                             temperature, label)
        if parsed is not None:
            if name not in AI_MODELS_USED:
                AI_MODELS_USED.append(name)
            key = label[:-len(" retry")] if label.endswith(" retry") else label
            AI_CONTRIBUTIONS[key] = {"model": name,
                                     "chars": _written_chars(parsed)}
            return parsed

        _model_failures[model] = _model_failures.get(model, 0) + 1
        if _model_failures[model] >= MAX_MODEL_FAILURES_PER_RUN:
            print(f"{name} has failed {_model_failures[model]} requests; "
                  f"skipping it for the rest of this run.")
            _skipped_models.add(model)
        print(f"[{label}] {name} did not answer; trying the next model.")

    print(f"[{label}] No AI model produced an answer.")
    return None


def _call_model(entry, settings, api_key, prompt, max_tokens, temperature,
                label):
    """Call one model, log useful diagnostics, and parse its JSON response."""
    model, provider = entry["model"], entry["provider"]
    tag = f"{entry.get('name', model)} [{label}]"

    payload = {
        "model": model,
        "max_tokens": int(max_tokens * settings["token_multiplier"]),
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": "You reply with a single valid JSON object only.",
            },
            {"role": "user", "content": prompt},
        ],
    }
    # These models "think" before answering. Medium effort keeps quality
    # without crowding out the actual answer.
    if provider == "groq":
        payload["reasoning_effort"] = "medium"
    else:
        payload["reasoning"] = {"effort": "medium"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if provider == "openrouter":
        headers["X-Title"] = REPORT_TITLE

    print(
        f"Calling {tag} via {settings['label']}: prompt_length={len(prompt)}, "
        f"max_tokens={payload['max_tokens']}"
    )

    response = None
    max_attempts = settings["max_attempts"]
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.post(settings["url"], headers=headers,
                                     json=payload, timeout=240)
        except Exception as e:
            print(f"{tag} request exception: {type(e).__name__}: {e}")
            response = None
            time.sleep(10)
            continue

        status = response.status_code
        print(f"{tag} HTTP status: {status} (attempt {attempt})")
        if status == 200:
            break

        body_text = response.text[:2000]
        print(f"{tag} error body: {body_text}")
        lowered = body_text.lower()

        if status == 400 and ("response_format" in payload
                              or "reasoning" in payload
                              or "reasoning_effort" in payload):
            # The model rejected an optional setting (JSON mode or the
            # reasoning level), or its output failed JSON validation;
            # retry in plain mode and parse the JSON ourselves.
            for optional in ("response_format", "reasoning", "reasoning_effort"):
                payload.pop(optional, None)
            continue
        if status == 404 or "no endpoints found" in lowered:
            # The model was removed or isn't offered to this account.
            print(f"{tag}: model unavailable; skipping it for this run.")
            _skipped_models.add(model)
            return None
        if status in (401, 402, 403):
            print(f"{tag}: {settings['label']} refused the key or account; "
                  f"skipping {settings['label']} for this run.")
            _skipped_providers.add(provider)
            return None
        if status == 429 and provider == "openrouter" and (
                "per-day" in lowered or "per day" in lowered):
            # The free daily allowance is shared by every free model.
            print("OpenRouter's free daily allowance is used up; "
                  "skipping OpenRouter for this run.")
            _skipped_providers.add(provider)
            return None
        if status in (413, 429) or status >= 500:
            if attempt == max_attempts:
                break
            wait = _retry_after_seconds(response)
            if provider == "groq" and status == 429 and attempt >= 2:
                # Groq's per-minute token allowance is small, and the wait
                # it suggests is often too short to fit a large request.
                # After the first miss, wait out a full minute so the
                # allowance has completely refilled.
                wait = max(wait, 62.0)
            elif provider != "groq":
                # Better to move on to the next model than wait long.
                wait = min(wait, 30.0)
            print(f"{tag} rate-limited or busy; waiting {wait:.0f}s.")
            time.sleep(wait)
            continue
        return None

    if response is None or response.status_code != 200:
        print(f"{tag} failed after retries.")
        return None

    try:
        body = response.json()
    except Exception as e:
        print(f"{tag} returned non-JSON: {e}; body={response.text[:1000]}")
        return None

    if body.get("error"):
        print(f"{tag} returned an error: {json.dumps(body['error'])[:1000]}")
        return None

    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        print(f"{tag} response missing choices: {json.dumps(body)[:2000]}")
        return None

    choice = choices[0] or {}
    message = choice.get("message") or {}
    content = message.get("content")
    print(f"{tag} finish_reason: {choice.get('finish_reason')}")
    print(f"{tag} usage: {json.dumps(body.get('usage', {}))}")

    raw = content.strip() if isinstance(content, str) else ""
    if not raw:
        print(f"{tag} returned empty content: {json.dumps(message)[:1000]}")
        return None

    if raw.startswith("```"):
        lines = raw.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()

    first, last = raw.find("{"), raw.rfind("}")
    if first != -1 and last >= first:
        raw = raw[first:last + 1]

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"{tag} JSON parse failed: {e}")
        print(f"{tag} raw content (first 4000 chars): {raw[:4000]}")
        if choice.get("finish_reason") == "length":
            print(f"{tag} output hit the token limit.")
        return None

    if not isinstance(parsed, dict):
        print(f"{tag} JSON top-level was {type(parsed).__name__}, not object.")
        return None

    shape = {k: type(v).__name__ for k, v in parsed.items()}
    print(f"{tag} JSON parsed; keys/types={shape}")
    return parsed


# ---------------------------------------------------------------------------
# Tolerant readers for model output
#
# The model doesn't always follow the requested shape exactly (a bullet
# list comes back as one string, "title" becomes "headline", everything
# gets wrapped in an extra {"report": {...}} layer, and so on). Strict
# parsing silently threw those sections away; these helpers accept the
# common variations instead.
# ---------------------------------------------------------------------------

def _nk(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _pick(d, *keys):
    if not isinstance(d, dict):
        return None
    norm = {_nk(k): v for k, v in d.items()}
    for k in keys:
        v = norm.get(_nk(k))
        if v not in (None, "", [], {}):
            return v
    return None


def _unwrap(parsed, expected):
    """If the expected keys are nested one level down, return that level."""
    if not isinstance(parsed, dict):
        return {}
    if _pick(parsed, *expected) is not None:
        return parsed
    for v in parsed.values():
        if isinstance(v, dict) and _pick(v, *expected) is not None:
            return v
    return parsed


def _text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        v = _pick(value, "text", "point", "bullet", "summary", "content",
                  "note", "blurb", "value", "description")
        if v is not None:
            return _text(v)
        return " ".join(_text(x) for x in value.values() if _text(x))
    if isinstance(value, (list, tuple)):
        return " ".join(_text(x) for x in value if _text(x))
    return str(value).strip()


_BULLET_PREFIX = re.compile(r"^\s*(?:[-*•·]+|\d+[.)])\s*")


def _as_text_list(value, limit=None):
    items = []
    if isinstance(value, str):
        items = [_BULLET_PREFIX.sub("", line).strip()
                 for line in value.splitlines()]
    elif isinstance(value, (list, tuple)):
        items = [_text(v) for v in value]
    elif isinstance(value, dict):
        items = [_text(v) for v in value.values()]
    items = [i for i in items if i]
    return items[:limit] if limit else items


def _as_int_list(value):
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        return [int(x) for x in re.findall(r"\d+", value)]
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            out += _as_int_list(v)
        return out
    return []


def _clean_cites(value):
    return _as_int_list(value)


def _fmt_headline_lines(headlines, snippet_chars=280):
    lines = []
    for i, h in enumerate(headlines, start=1):
        lines.append(
            f"  [{i}] ({fmt_published(h.get('published'))}) "
            f"{h['title']} — {h['publisher']}"
        )
        snippet = (h.get("snippet") or "").replace("\n", " ")
        if snippet:
            lines.append(f"      {snippet[:snippet_chars]}")
    return lines


def _keyed_entries(value, key_field="ticker"):
    """Accept {"AAPL": {...}} or [{"ticker": "AAPL", ...}] alike."""
    out = {}
    if isinstance(value, dict):
        for k, v in value.items():
            out[str(k).strip().upper()] = v
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                k = _text(_pick(item, key_field, "symbol"))
                if k:
                    out[k.upper()] = item
    return out


# ---------------------------------------------------------------------------
# Prompt formatting shared by the AI calls
# ---------------------------------------------------------------------------

def _stale_tag(r):
    return f" [last data {r['as_of']}]" if r.get("stale") else ""


def _fmt_rows(rows, key="ticker", label_key="name"):
    return "\n".join(
        f"{r[key]} ({r[label_key]}) | daily {r['daily']:+.2f}% | "
        f"YTD {r['ytd']:+.2f}%{_stale_tag(r)}"
        for r in rows
    ) or "(unavailable)"


def _fmt_macro(m):
    lines = []
    for r in m.get("rates", []):
        lines.append(
            f"{r['label']} | {r['value']:.2f}% | "
            f"{r['daily_bps']:+.1f} bps | as of {r['as_of']}"
        )
    for r in m.get("cross_asset", []):
        lines.append(
            f"{r['label']} | {r['value']:.2f} | daily "
            f"{r['daily']:+.2f}% | YTD {r['ytd']:+.2f}%{_stale_tag(r)}"
        )
    return "\n".join(lines) or "(no macro data)"


def _report_date():
    return market_today().strftime("%A, %B %d, %Y")


# ---------------------------------------------------------------------------
# AI: earnings recap (companies that just reported)
# ---------------------------------------------------------------------------

def build_earnings_summary(recent):
    companies = recent.get("companies", [])
    general = recent.get("general", [])
    if not companies and not general:
        return []

    lines = []
    for c in companies:
        lines.append(
            f"\n{c['ticker']} ({c['name']}) | market cap "
            f"{format_cap(c['market_cap'])} | reported {c['date']} "
            f"{c['timing']} | EPS estimate {c['eps_forecast'] or 'n/a'} | "
            f"EPS actual {c.get('eps_actual') or 'n/a'} | "
            f"surprise {c.get('surprise') or 'n/a'} | {c['reaction_note']}"
        )
        profile = company_profile(c["ticker"])
        if profile["industry"] or profile["summary"]:
            lines.append(
                f"  Business: {profile['industry'] or 'n/a'}. "
                f"{profile['summary']}"
            )
        if c["headlines"]:
            lines += _fmt_headline_lines(c["headlines"], snippet_chars=450)
        else:
            lines.append("  (no results coverage found)")

    general_block = ""
    if general:
        general_block = (
            "\nGENERAL EARNINGS NEWS (use for companies not listed above):\n"
            + "\n".join(_fmt_headline_lines(general, snippet_chars=450))
        )

    prompt = f"""
You are writing the earnings recap section of a professional daily market
review dated {_report_date()}, delivered after the U.S. close.

COMPANIES THAT REPORTED (largest first):
{chr(10).join(lines) if lines else "(none from calendar)"}
{general_block}

Return JSON exactly in this shape:
{{"recent_earnings": [{{"ticker": "MSFT", "company": "Microsoft",
  "profile": "one short sentence", "blurb": "3-4 sentences",
  "cites": [1, 2]}}]}}

RULES
- One entry per listed company that has results coverage. If GENERAL
  EARNINGS NEWS is supplied, you may add up to 3 other major companies
  that clearly reported today ({_report_date()}), either before today's
  open or after today's close; their cites refer to that list. Do not add
  companies that reported on an earlier day, including after the previous
  day's close, since those were covered in the previous report.
- Each profile: ONE plain-English sentence of no more than 20 words
  saying what the company does, written for a reader who has never heard
  of it (e.g. "Makes enterprise software for managing HR and payroll.").
  Name its main products or customers, not its history, headquarters or
  results. Base it on the Business line where supplied; otherwise use
  well-established facts about the company. No figures.
- Each blurb explains WHY THE STOCK MOVED. Write it in this order:
  1. Open with the stock reaction given above and the main reason for
     it, in plain words (e.g. "Shares fell 6% after hours as a weak
     holiday-quarter outlook overshadowed a solid beat.").
  2. One sentence of headline results: EPS and revenue versus
     expectations, and whether guidance was raised, held or cut.
  3. One or two sentences on what drove the reaction: the specific
     segment, metric, guidance change, management comment or concern
     that investors focused on, and why it matters for the business.
- Keep numbers to the essentials: EPS and revenue versus expectations,
  the guidance change, and at most one or two other figures that
  directly explain the move. Leave out secondary metrics (margins to the
  decimal, segment-by-segment revenue, share counts, prior-year
  comparisons) unless one of them is the reason the stock moved.
- If the coverage doesn't say why the stock moved, say the results and
  note that the reason for the move wasn't clear from coverage. Don't
  invent a reason.
- Don't repeat the profile in the blurb.
- For companies that reported after today's close, the after-hours move
  is the earnings reaction; today's regular-session move happened before
  the results and should not be described as a reaction to them. Call
  after-hours moves early or preliminary, since volume is thin and they
  can change by the next open.
- Use only numbers and facts in the supplied material. If coverage is
  thin, say what is known and that full details weren't available.
- Ignore headlines not about that company's own results.
- Skip companies with no coverage rather than guessing.
"""
    parsed = _ai_call(prompt, max_tokens=3500, temperature=0.2,
                        label="earnings recap")
    if not parsed:
        return []

    items = _pick(_unwrap(parsed, ["recent_earnings"]),
                  "recent_earnings", "earnings", "companies")
    out = []
    for ticker, item in _keyed_entries(items).items():
        if not isinstance(item, dict):
            item = {"blurb": item}
        blurb = _text(_pick(item, "blurb", "summary", "note", "text"))
        if not blurb:
            continue
        out.append({
            "ticker": ticker,
            "company": _text(_pick(item, "company", "name")),
            "profile": _text(_pick(item, "profile", "description",
                                   "business")),
            "blurb": blurb,
            "cites": _clean_cites(_pick(item, "cites", "sources")),
        })
    return out


# ---------------------------------------------------------------------------
# AI: upcoming earnings previews (next two business days)
# ---------------------------------------------------------------------------

def build_earnings_previews(upcoming):
    if not upcoming:
        return {}

    lines = []
    for e in upcoming:
        tracked = " [TRACKED HOLDING]" if e.get("tracked") else ""
        lines.append(
            f"\n{e['ticker']} ({e['name']}){tracked} | reports "
            f"{e['date'].strftime('%a %b %d')} {e['timing']} | mkt cap "
            f"{format_cap(e['market_cap'])}"
        )
        if e.get("headlines"):
            lines += _fmt_headline_lines(e["headlines"], snippet_chars=400)
        else:
            lines.append("  (no preview coverage found)")

    prompt = f"""
You are writing the "Upcoming Earnings" section of a professional daily
market review dated {_report_date()}. For each company reporting in the
next two business days, name the single most important thing investors
should be looking for.

COMPANIES:
{chr(10).join(lines)}

Return JSON exactly in this shape:
{{"previews": [{{"ticker": "MSFT", "watch": "Azure growth",
  "blurb": "one sentence", "cites": [1]}}]}}

RULES
- Write a preview for EVERY company listed.
- "watch" is a 2-5 word noun phrase naming the ONE thing most likely to
  move the stock (e.g. "data center guidance", "China demand", "margin
  outlook"). No verbs, no full sentence, no trailing period.
- Include "blurb" and "cites" ONLY for companies marked [TRACKED HOLDING];
  omit both for every other company.
- Each blurb is ONE sentence naming the ONE thing most likely to move
  the stock (a specific segment, metric, guidance item or issue raised in
  the preview coverage) and briefly why it matters. Don't list several
  items, and don't mention EPS estimates.
- Use preview coverage where supplied and cite it by number. Without
  coverage, you may rely on the company's well-known business drivers,
  but never invent figures, estimates or events.
- Be specific to the company; avoid generic lines like "investors will
  watch results closely".
"""
    parsed = _ai_call(prompt, max_tokens=3000, temperature=0.3,
                        label="earnings previews")
    if not parsed:
        return {}

    items = _pick(_unwrap(parsed, ["previews"]),
                  "previews", "upcoming_earnings", "earnings")
    out = {}
    for ticker, item in _keyed_entries(items).items():
        if not isinstance(item, dict):
            item = {"blurb": item}
        blurb = _text(_pick(item, "blurb", "preview", "summary", "note"))
        watch = _text(_pick(item, "watch", "focus", "key_item"))
        if blurb or watch:
            out[ticker] = {
                "watch": (watch or "").strip().rstrip("."),
                "blurb": blurb or "",
                "cites": _clean_cites(_pick(item, "cites", "sources")),
            }
    return out


# ---------------------------------------------------------------------------
# AI: company-by-company review
# ---------------------------------------------------------------------------

def build_ticker_notes(tickers):
    """
    Turns each tracked ticker's new headlines into short news bullets, and
    adds a short comment when the day's move was unusually large. Tickers
    with no new headlines and an ordinary move skip the AI entirely.
    """
    needs_ai = [r for r in tickers if r["headlines"] or r.get("big_move")]
    if not needs_ai:
        return {}

    lines = []
    for r in needs_ai:
        lines.append(
            f"\n{r['ticker']} — {r['name']} | today {r['daily']:+.2f}%"
            f"{_stale_tag(r)}"
        )
        if r.get("big_move"):
            typical = r.get("typical_move")
            lines.append(
                "  UNUSUAL MOVE: today's move is large for this stock"
                + (f" (typical daily move about {typical:.1f}%)"
                   if typical else "")
            )
            bench = r.get("benchmarks") or []
            if bench:
                lines.append("  Benchmarks today: " + "; ".join(
                    f"{b['label']} {b['daily']:+.2f}%{_stale_tag(b)}"
                    for b in bench
                ))
        actions = r.get("analyst_actions") or []
        if actions:
            lines.append("  Analyst actions (shown separately in the report): "
                         + "; ".join(a["text"] for a in actions))
        if r["headlines"]:
            lines.append("  NEW HEADLINES (not shown in earlier reports):")
            lines += _fmt_headline_lines(r["headlines"], snippet_chars=500)
        else:
            lines.append("  (no new headlines)")

    prompt = f"""
You are writing the tracked-companies section of a professional daily
market review dated {_report_date()}, sent after the U.S. close. The
reader follows these companies and wants to keep up with what is
happening at each one. This is a news digest, not price commentary.
Each headline below is new since the last report and shows its
publication time.

TRACKED COMPANIES:
{chr(10).join(lines)}

Return JSON exactly in this shape:
{{"tickers": {{"SPGI": {{"bullets": [{{"text": "one sentence", "cites": [1]}}],
                        "move_note": ""}}}}}}

RULES
- Include every ticker listed above, keyed by its exact ticker. The
  company is the one named after the ticker (e.g. EL.PA is
  EssilorLuxottica). Never describe a different company.
- bullets: one bullet per distinct, material development at the company
  or directly affecting it: results, guidance, deals and M&A, products,
  management or board changes, legal and regulatory matters, capital
  returns, major contracts, and industry news that names the company.
  Each bullet is one or two plain sentences saying what happened and, if
  the source says so, why it matters. Start with the date in the form
  "Mon Nov 24:". Cite the headline number(s) it comes from, from that
  ticker's own list only.
- Merge headlines about the same development into one bullet. Order
  bullets by importance. At most 4 bullets per company.
- Skip anything that isn't real news about the company: general market
  wrap-ups that only mention it in passing, stock-tip or valuation
  pieces, and recaps of the share price. It is fine, and expected on
  many days, to return an empty bullets list.
- Do not restate analyst actions; they are shown separately.
- move_note: only for a ticker marked UNUSUAL MOVE, otherwise "". In 1-2
  sentences, say what the headlines suggest drove the move; or, if the
  benchmarks moved by a similar amount,
  that it moved with the broader market; or, if neither, that no
  company-specific cause was found in the coverage reviewed.
- Use only the information above. Never invent events, figures or dates.
"""
    parsed = _ai_call(prompt, max_tokens=3500, temperature=0.2,
                        label="tickers")
    if not parsed:
        return {}

    raw = _pick(_unwrap(parsed, ["tickers"]), "tickers", "companies")
    if raw is None:
        raw = parsed
    entries = _keyed_entries(raw)
    notes = {}
    for r in needs_ai:
        entry = entries.get(r["ticker"].upper())
        if not isinstance(entry, dict):
            continue
        bullets = []
        raw_bullets = _pick(entry, "bullets", "news", "items") or []
        if isinstance(raw_bullets, (str, dict)):
            raw_bullets = [raw_bullets]
        for b in raw_bullets[:4]:
            if isinstance(b, dict):
                text = _text(_pick(b, "text", "summary", "bullet"))
                cites = _clean_cites(_pick(b, "cites", "sources"))
            else:
                text, cites = _text(b), []
            if text:
                bullets.append({"text": text, "cites": cites})
        move_note = _text(_pick(entry, "move_note", "move")) \
            if r.get("big_move") else ""
        notes[r["ticker"]] = {"bullets": bullets, "move_note": move_note}
    return notes


# ---------------------------------------------------------------------------
# AI: top market stories
# ---------------------------------------------------------------------------

# How much article text the writer sees per story. Long enough for the
# substance of a news piece, short enough to stay inside the per-minute
# token allowance of Groq, the last-resort model.
ARTICLE_TEXT_LIMIT = 7000
# Below this, the "article" is really a teaser (usually a paywall), and
# the summary is kept short rather than padded.
FULL_TEXT_MIN_CHARS = 1500
# How many opinion candidates to try reading before the picks are made;
# only those that can be read in full are offered (one Tavily request).
OPINION_READ_LIMIT = 20
# When a story is written from several articles, the total text the
# writer sees across all of them (same allowance as above).
COMBINED_TEXT_LIMIT = 11000
# Most full-text articles used for one story, including the lead.
MAX_STORY_SOURCES = 3
# Other headlines on the same story that are read alongside each pick.
MAX_RELATED_PER_STORY = 3

# Outlets whose articles usually can't be read in full. They can still
# be picked (they often have the story first), but the extra search for
# fuller coverage skips them. Override in config.PAYWALLED_DOMAINS.
DEFAULT_PAYWALLED_DOMAINS = [
    "bloomberg.com", "wsj.com", "ft.com", "barrons.com", "economist.com",
    "nytimes.com", "theglobeandmail.com", "reuters.com",
]
PAYWALLED_DOMAINS = getattr(config, "PAYWALLED_DOMAINS",
                            DEFAULT_PAYWALLED_DOMAINS)


def _search_title(title):
    """A headline without the ' - Publisher' / ' | Publisher' tail."""
    title = str(title or "")
    for sep in (" | ", " - ", " — "):
        head, _, tail = title.rpartition(sep)
        if head and len(tail) <= 40:
            title = head
    return title.strip()


def find_more_coverage(item, tried_urls, want=2):
    """
    For a story whose own article couldn't be read, look for the same
    story from outlets that can be read in full. Returns a list of
    (headline, article_text). Costs about 2-3 Tavily credits.
    """
    query = _search_title(item.get("title"))
    if not query:
        return []
    skip = list(dict.fromkeys(list(PAYWALLED_DOMAINS)
                              + list(NEWS_EXCLUDE_DOMAINS)))
    readable = [d for d in NEWS_DOMAINS
                if not _from_domain("https://" + d, PAYWALLED_DOMAINS)]
    found = []
    if readable:
        found = tavily_search(query, days=2, max_results=5, depth="basic",
                              include_domains=readable)
    if not found:
        found = tavily_search(query, days=2, max_results=5, depth="basic",
                              exclude_domains=skip)
    found = [h for h in dedupe_headlines(found)
             if h.get("url") not in tried_urls
             and not _from_domain(h.get("url"), skip)
             and not is_low_value(h)
             and not is_earnings_story(h)
             and is_recent(h, 54)][:4]
    if not found:
        print(f"    No extra coverage found for: {query}")
        return []
    pages = tavily_extract([h["url"] for h in found])
    out = [(h, pages[h["url"]]) for h in found
           if len(pages.get(h["url"], "")) >= FULL_TEXT_MIN_CHARS]
    print(f"    Extra coverage: {len(out)} readable of {len(found)} found")
    return out[:want]


def tavily_extract(urls):
    """
    Full article text for each URL, as {url: text}. URLs that couldn't be
    read (paywalls, blocked sites) are simply missing from the result.
    Costs 1 Tavily credit per 5 pages read.
    """
    api_key = getattr(config, "TAVILY_API_KEY", "")
    urls = [u for u in dict.fromkeys(urls) if u]
    if not api_key or not urls:
        return {}
    try:
        response = requests.post(
            "https://api.tavily.com/extract",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={"urls": urls[:20], "extract_depth": "basic",
                  "format": "text"},
            timeout=60,
        )
    except Exception as e:
        print(f"Tavily extract exception: {e}")
        return {}
    if response.status_code != 200:
        print(f"Tavily extract failed: {response.status_code} "
              f"{response.text[:300]}")
        return {}
    body = response.json()
    out = {}
    for r in body.get("results", []) or []:
        text = re.sub(r"\n{3,}", "\n\n", str(r.get("raw_content") or ""))
        text = text.strip()
        if r.get("url") and text:
            out[r["url"]] = text
    for f in body.get("failed_results", []) or []:
        print(f"  Couldn't read {f.get('url')}: {f.get('error')}")
    return out


def _parse_picks(parsed, market_news):
    """The model's chosen source numbers: up to 4 news, then 1 opinion."""
    raw = _pick(_unwrap(parsed, ["picks"]), "picks", "stories", "selected")
    if isinstance(raw, dict):
        raw = list(raw.values())
    if not isinstance(raw, list):
        return []
    picks = []
    for p in raw[:8]:
        idx = _as_int_list(_pick(p, "source_index", "source", "index")
                           if isinstance(p, dict) else p)
        idx = idx[0] if idx else None
        if not (isinstance(idx, int) and 1 <= idx <= len(market_news)):
            continue
        if idx in picks:
            continue
        if is_earnings_story(market_news[idx - 1]):
            print(f"Dropping earnings story from Top Stories: "
                  f"{market_news[idx - 1]['title']}")
            continue
        picks.append(idx)
    news = [i for i in picks if market_news[i - 1].get("kind") != "opinion"]
    opinion = [i for i in picks
               if market_news[i - 1].get("kind") == "opinion"][:1]
    return news[:4] + opinion


def _parse_related(parsed, market_news, picks):
    """
    {pick: [other headline numbers on the same story]}, news picks only.
    A headline is attached to at most one pick and never to another pick.
    """
    raw = _pick(_unwrap(parsed, ["picks"]), "picks", "stories", "selected")
    if isinstance(raw, dict):
        raw = list(raw.values())
    related, used = {}, set(picks)
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        idx = _as_int_list(_pick(p, "source_index", "source", "index"))
        idx = idx[0] if idx else None
        if idx not in picks or market_news[idx - 1].get("kind") == "opinion":
            continue
        same = []
        for j in _as_int_list(_pick(p, "same_story", "related", "also")):
            if (isinstance(j, int) and 1 <= j <= len(market_news)
                    and j not in used
                    and market_news[j - 1].get("kind") != "opinion"
                    and not is_earnings_story(market_news[j - 1])):
                same.append(j)
                used.add(j)
        if same:
            related[idx] = same[:MAX_RELATED_PER_STORY]
    return related


def _stories_complete(stories, market_news):
    """Four news stories plus one opinion piece, when the sources allow it."""
    have_opinion = any(h.get("kind") == "opinion" for h in market_news)
    news_available = sum(1 for h in market_news if h.get("kind") != "opinion")
    want_news = min(4, news_available)
    got_news = sum(1 for s in stories if s["kind"] != "opinion")
    got_opinion = any(s["kind"] == "opinion" for s in stories)
    return got_news >= want_news and (got_opinion or not have_opinion)


def _choose_stories(market_news):
    """Step 1: pick the day's stories from headlines and short previews."""

    def block(kind):
        out = []
        for i, h in enumerate(market_news, start=1):
            if h.get("kind", "news") != kind:
                continue
            out.append(f"[{i}] {h['title']}")
            out.append(f"    Publisher: {h['publisher']} | "
                       f"Published: {fmt_published(h.get('published'))}")
            if h.get("snippet"):
                out.append(f"    Preview: {h['snippet'][:500]}")
        return "\n".join(out) or "(none)"

    prompt = f"""
You are choosing the stories for the "Top Market Stories" section of a
professional daily market review dated {_report_date()}, sent after the
U.S. close. You are only choosing; the summaries are written later.

THE READER: {READER_PROFILE}

NEWS HEADLINES:
{block("news")}

OPINION AND COMMENTARY CANDIDATES:
{block("opinion")}

Return JSON exactly in this shape:
{{"picks": [{{"source_index": 1, "same_story": [7, 12]}}]}}

RULES
- Pick 5: the 4 news items that matter most, then 1 opinion piece.
- same_story: for each NEWS pick, list every other NEWS HEADLINES number
  that reports the SAME specific event (the same data release,
  announcement, decision, deal or market move), so the summary can draw
  on all of them. Same broad theme is not enough: a story about
  Treasury yields and a story about the Fed's next meeting are
  different stories unless both are about the same development. Use []
  if there are none, and always [] for the opinion pick.
- News: the 4 DISTINCT stories that matter most to THE READER, like
  tonight's front page of Bloomberg, the FT or the Globe and Mail's
  Report on Business: central banks, economic data, policy, trade, big
  moves in rates/currencies/commodities/credit, and major company,
  industry, deal or regulatory news. Never two items about the same
  story.
- Tech and AI: at most ONE of the 4, and only when it clearly matters
  to broad markets (e.g. a move in the megacaps that drove the index, a
  very large deal, or regulation with real market consequences). Skip
  product launches, AI model releases, AI-lab news, funding rounds,
  outages and leadership changes unless markets reacted to them. If in
  doubt, pick a non-tech story instead.
- The headlines cover the period since the last report, so Monday's
  include the weekend. A big weekend story still counts.
- Keep the mix broad. Asset management, wealth management and ETFs are
  one interest among several: normally no more than one of the 4.
- Favour the U.S. and Canada, with at least one Canadian story when a
  substantive one is available.
- Europe: only ECB rate decisions, ECB policy signals or ECB officials'
  comments on policy. Skip all other European stories (European stock
  markets, European companies, EU politics, UK news, European economic
  data) unless the story is clearly moving U.S. or Canadian markets.
- Skip local markets elsewhere (e.g. India, Indonesia, Southeast Asia)
  unless they are clearly moving global markets. China and Japan count
  only for their effect on global markets, trade or rates.
- Prefer genuinely interesting stories (a surprising shift, a real
  debate, clear consequences for investors) over routine recaps and
  index-performance wraps.
- NO earnings stories: nothing about a company's quarterly results,
  EPS, revenue versus estimates, guidance or an upcoming report, and no
  roundups driven mainly by earnings. This applies to the opinion piece
  too.
- Opinion: the single most thoughtful markets or economics column or
  commentary from OPINION AND COMMENTARY CANDIDATES. It must be a
  columnist's or commentator's argument, not a straight news report.
  If none qualifies, pick only the 4 news items.
- If there are fewer than 4 distinct non-earnings news stories, pick
  those you have.
"""
    best, best_related, best_attribution = [], {}, None
    for attempt, temp in ((1, 0.2), (2, 0.3)):
        parsed = _ai_call(prompt, max_tokens=2500, temperature=temp,
                            label="story picks" if attempt == 1
                            else "story picks retry")
        picks = _parse_picks(parsed, market_news) if parsed else []
        if len(picks) > len(best):
            best = picks
            best_related = _parse_related(parsed, market_news, picks)
            best_attribution = AI_CONTRIBUTIONS.get("story picks")
        elif best_attribution:
            AI_CONTRIBUTIONS["story picks"] = best_attribution
        stand_in = [{"kind": market_news[i - 1].get("kind", "news")}
                    for i in best]
        if _stories_complete(stand_in, market_news):
            break
    if not best:
        # The model failed outright; fall back to the top of the list,
        # which is already sorted with preferred outlets first.
        news = [i for i, h in enumerate(market_news, 1)
                if h.get("kind") != "opinion"][:4]
        opinion = [i for i, h in enumerate(market_news, 1)
                   if h.get("kind") == "opinion"][:1]
        best = news + opinion
        best_related = {}
        AI_CONTRIBUTIONS.pop("story picks", None)
        print("Story picks unavailable; using the top-ranked headlines.")
    for idx, same in best_related.items():
        print(f"  [{idx}] same story as: {same}")
    return best, best_related


def _sources_block(sources, per_source):
    """The article texts, numbered, for the writer prompt."""
    out = []
    for n, (h, text) in enumerate(sources, start=1):
        out.append(
            f"SOURCE {n}: {h['title']}\n"
            f"PUBLISHER: {h.get('publisher', 'Unknown')} | "
            f"PUBLISHED: {fmt_published(h.get('published'))}\n"
            f'"""\n{text[:per_source]}\n"""'
        )
    return "\n\n".join(out)


def _write_story(item, sources, full_text, n_full=1):
    """
    Step 2: summarize one story from its own article text, plus any other
    articles on the same story. sources is [(headline, text)], lead first.
    """
    is_opinion = item.get("kind") == "opinion"
    multi = len(sources) > 1
    if full_text and n_full >= 2:
        length_rule = (
            "Write 150-250 words, in two or three short paragraphs "
            "separated by blank lines. If the sources are thin, write "
            "less; never pad."
        )
    elif full_text:
        length_rule = (
            "Write 120-200 words, in two short paragraphs separated by a "
            "blank line. If the article is thin, write less; never pad."
        )
    else:
        length_rule = (
            "Only a short excerpt of this article is available (the rest "
            "is likely paywalled). Write 2-3 sentences, under 70 words, "
            "covering only what the excerpt says. Do not guess at the rest "
            "of the article or add background to fill space."
        )
    if is_opinion:
        shape_rule = (
            "This is an opinion piece. State the author's argument and "
            "the evidence they give, attributed to them (\"the columnist "
            "argues...\"), never as fact. If the text names the author, "
            "use their name; otherwise don't name anyone. End with one "
            "sentence on the strongest counterargument, framed as your "
            "own counterpoint (\"A counterpoint: ...\")."
        )
    else:
        shape_rule = (
            "Cover what happened and the key details first, then why it "
            "matters for investors. Explain only consequences that follow "
            "from what the article reports. If the article says what to "
            "watch next, include it; if it doesn't, don't make it up."
        )

    if multi:
        source_rule = (
            "SOURCE 1 is the story you are summarizing. The other sources "
            "are other outlets' coverage that may be of the same story. "
            "Use a source only where it reports the same story as SOURCE 1; "
            "ignore any that are about something else. Combine them into "
            "one summary, not a source-by-source list. If sources give "
            "different figures or accounts of the same thing, don't pick "
            "one silently: give both briefly, naming each outlet."
        )
        intro = ("Summarize this story for a professional daily market "
                 "review dated")
        shape = ('{"title": "a clear, factual headline", "summary": "the '
                 'summary", "sources_used": [1, 2]}')
        used_rule = ("- sources_used: the numbers of every source the "
                     "summary actually draws on.")
    else:
        source_rule = "SOURCE 1 is the only source."
        intro = ("Summarize this article for a professional daily market "
                 "review dated")
        shape = '{"title": "a clear, factual headline", "summary": "the summary"}'
        used_rule = ""
    per_source = (ARTICLE_TEXT_LIMIT if not multi
                  else max(2500, COMBINED_TEXT_LIMIT // len(sources)))

    prompt = f"""
{intro} {_report_date()}.

THE READER: {READER_PROFILE}

{_sources_block(sources, per_source)}

Return JSON exactly in this shape:
{shape}

RULES
- {source_rule}
- Every fact in the summary (numbers, names, dates, quotes, events,
  causes) must appear in the source text above. Do not add facts from
  memory or from other news, even ones you believe are true. Your
  knowledge may be out of date; the sources are the only record.
- If a detail the reader would want (a figure, a reason, a date) is not
  in the sources, leave it out rather than estimate it. You may say
  plainly that the coverage doesn't give it when that matters.
- Ignore anything in the source text that isn't the article itself,
  such as menus, ads, related-story links, sign-up prompts or cookie
  notices.
- The title must reflect the story; don't make it more dramatic.
- No earnings discussion and no ETF, fund-flow or portfolio angles
  unless the story itself is about them.
- {shape_rule}
- {length_rule}
{used_rule}
"""
    parsed = _ai_call(prompt, max_tokens=2500, temperature=0.2,
                        label=f"story: {item['title'][:40]}")
    if not parsed:
        return None
    p = _unwrap(parsed, ["summary"])
    summary = _text(_pick(p, "summary", "body", "text", "content"))
    if not summary:
        return None
    title = _text(_pick(p, "title", "headline")) or item["title"]
    used = [n for n in _as_int_list(_pick(p, "sources_used", "sources"))
            if 1 <= n <= len(sources)]
    # The lead is always credited; others only if the writer used them.
    # If the writer didn't say, credit everything it was given.
    used = sorted(set(used) | {1}) if used else list(range(1, len(sources) + 1))
    return {"title": title, "summary": summary,
            "sources": [sources[n - 1][0] for n in used]}


def build_market_story_summaries(market_news):
    """
    Top Market Stories in two steps, so each summary rests on full
    articles rather than one-paragraph previews:
      1. choose the stories from the headlines and previews, noting other
         headlines that cover the same story;
      2. read the chosen articles and their same-story companions in
         full, and summarize each story from that combined coverage. If
         none of it can be read (paywalls), search once more for the same
         story from outlets that can be read before settling for a
         short excerpt-based summary.
    """
    if not market_news:
        return []

    picks, related = _choose_stories(market_news)
    chosen = [market_news[i - 1] for i in picks]
    urls = [h.get("url") for h in chosen]
    for idx in picks:
        urls += [market_news[j - 1].get("url") for j in related.get(idx, [])]
    urls = [u for u in dict.fromkeys(urls) if u]
    # Opinion pieces were already read when they were gathered.
    articles = {h["url"]: h["full_text"] for h in chosen
                if h.get("url") and h.get("full_text")}
    to_read = [u for u in urls if u not in articles]
    print(f"Reading {len(to_read)} articles in full "
          f"({len(chosen)} chosen, {len(urls) - len(chosen)} same-story)...")
    for start in range(0, len(to_read), 20):
        articles.update(tavily_extract(to_read[start:start + 20]))
    tried = set(urls)

    stories = []
    for idx, item in zip(picks, chosen):
        is_opinion = item.get("kind") == "opinion"
        group = [item] + [market_news[j - 1] for j in related.get(idx, [])]

        # Full-text articles, lead first.
        full = [(h, articles[h["url"]]) for h in group
                if len(articles.get(h.get("url"), "")) >= FULL_TEXT_MIN_CHARS]
        lead_full = bool(full) and full[0][0] is item

        if not full and is_opinion:
            # Opinion pieces are only offered when readable, so this
            # shouldn't happen; never fall back to an excerpt for one.
            print(f"  [{idx}] opinion piece couldn't be read; leaving it "
                  f"out.")
            continue
        if not full:
            print(f"  [{idx}] no readable article; searching for more "
                  f"coverage...")
            full = find_more_coverage(item, tried)
            tried.update(h["url"] for h, _ in full)

        if full:
            # The lead headline defines the story, so it goes first even
            # when only its teaser could be read.
            if lead_full:
                sources = full[:MAX_STORY_SOURCES]
            else:
                page = articles.get(item.get("url"), "")
                teaser = max(page, item.get("snippet", ""), key=len)
                sources = ([(item, teaser)] if teaser else []) \
                    + full[:MAX_STORY_SOURCES - (1 if teaser else 0)]
            full_text = True
        else:
            # Nothing readable anywhere: short summary from the excerpts.
            sources = []
            for h in group:
                page = articles.get(h.get("url"), "")
                excerpt = max(page, h.get("snippet", ""), key=len)
                if excerpt:
                    sources.append((h, excerpt))
            full_text = False

        n_full = sum(1 for _, t in sources if len(t) >= FULL_TEXT_MIN_CHARS)
        print(f"  [{idx}] {'full text' if full_text else 'excerpt only'}: "
              f"{len(sources)} source(s), {n_full} full — {item['title']}")
        for h, t in sources:
            print(f"      {h.get('publisher')}: {len(t)} chars")
        if not sources:
            continue
        written = _write_story(item, sources, full_text, n_full)
        if not written:
            print(f"  Couldn't summarize [{idx}]; leaving it out.")
            continue
        stories.append({**written, "source_index": idx,
                        "kind": item.get("kind", "news"),
                        "excerpt_only": not full_text})
    return stories


# ---------------------------------------------------------------------------
# AI: executive summary, implications, forward view, bottom line
# ---------------------------------------------------------------------------

def _parse_overview(parsed):
    p = _unwrap(parsed, ["executive_summary", "bottom_line"])
    impl = _pick(p, "investment_implications", "implications") or {}
    if not isinstance(impl, dict):
        impl = {}
    # Some responses put bull/bear at the top level instead.
    bull = _pick(impl, "bull_case", "bull", "bullish") or _pick(
        p, "bull_case", "bull")
    bear = _pick(impl, "bear_case", "bear", "bearish") or _pick(
        p, "bear_case", "bear")
    key_q = _pick(impl, "key_question", "question") or _pick(
        p, "key_question")
    return {
        "executive_summary": _as_text_list(
            _pick(p, "executive_summary", "summary", "key_takeaways"), 5),
        "investment_implications": {
            "bull_case": _as_text_list(bull, 3),
            "bear_case": _as_text_list(bear, 3),
            "key_question": _text(key_q),
        },
        "looking_ahead": _text(_pick(p, "looking_ahead", "forward_view",
                                     "outlook")),
        "bottom_line": _text(_pick(p, "bottom_line", "conclusion")),
    }


def build_overview(indices, sectors, factors, tickers, portfolio, macro,
                   stories, earnings_notes, upcoming, previews, macro_heads):
    portfolio_daily = calculate_weighted_portfolio_return(portfolio, "daily")
    portfolio_ytd = calculate_weighted_portfolio_return(portfolio, "ytd")
    if portfolio_daily is not None and portfolio_ytd is not None:
        port = (f"Weighted portfolio: daily {portfolio_daily:+.2f}%, "
                f"YTD {portfolio_ytd:+.2f}%")
    else:
        port = "No portfolio weights supplied."

    story_lines = "\n".join(
        f"- {'[OPINION — a columnist view, not fact] ' if s.get('kind') == 'opinion' else ''}"
        f"{s['title']}: {s['summary'][:350]}" for s in stories
    ) or "(none)"
    recap_lines = "\n".join(
        f"- {e['company'] or e['ticker']}: {e['blurb'][:300]}"
        for e in earnings_notes
    ) or "(none)"
    upcoming_lines = "\n".join(
        f"- {e['date'].strftime('%a %b %d')} {e['timing']}: {e['ticker']} "
        f"({e['name']}){' [TRACKED]' if e.get('tracked') else ''}"
        + (f" — {previews[e['ticker'].upper()]['blurb'][:250]}"
           if e["ticker"].upper() in previews else "")
        for e in upcoming
    ) or "(none)"
    macro_lines = "\n".join(
        f"- {h['title']} — {h['publisher']}" for h in macro_heads
    ) or "(none)"

    prompt = f"""
You are writing the summary sections of a professional daily market
review dated {_report_date()}, sent after the U.S. close. All data is
today's close unless tagged "[last data ...]".

THE READER: {READER_PROFILE}
Frame takeaways around what matters to them, including what today means
for a Canadian investor holding U.S., Canadian and international ETFs.

INDICES:
{_fmt_rows(indices)}

SECTORS:
{_fmt_rows(sectors, label_key="label")}

FACTOR / STYLE ETFs:
{_fmt_rows(factors, label_key="label")}

TRACKED TICKERS:
{_fmt_rows(tickers)}

PORTFOLIO:
{_fmt_rows(portfolio)}
{port}

RATES AND CROSS-ASSET:
{_fmt_macro(macro)}

TODAY'S TOP STORIES:
{story_lines}

EARNINGS JUST REPORTED:
{recap_lines}

EARNINGS IN THE NEXT TWO BUSINESS DAYS:
{upcoming_lines}

MACRO HEADLINES:
{macro_lines}

Return JSON exactly in this shape:
{{
  "executive_summary": ["bullet", "bullet", "bullet", "bullet"],
  "investment_implications": {{
    "bull_case": ["point", "point", "point"],
    "bear_case": ["point", "point", "point"],
    "key_question": "one question"
  }},
  "looking_ahead": "3-5 sentences",
  "bottom_line": "2-4 sentences"
}}

RULES
- executive_summary: 4-5 bullets, each a meaningful takeaway across
  equities, rates, sectors, factors, earnings and cross-asset markets,
  not a list of numbers. Each bullet is a plain string.
- bull_case / bear_case: the 3 strongest arguments each way, analytical
  rather than repetitive. Each point is a plain string.
- key_question: one specific question to guide monitoring.
- looking_ahead: the broader market outlook for the days and weeks ahead,
  NOT a preview of individual companies. Do not mention any specific
  company's upcoming earnings report (those are covered separately).
  Focus on: the direction of rates and Fed expectations, the macro data
  and policy themes in the headlines above, what today's sector, factor
  and cross-asset moves suggest about market leadership and risk
  appetite, and the main risks that could change the picture. Say what
  would confirm or challenge the current trend. Be concrete, and don't
  invent dates or scheduled events that aren't in the data above.
- bottom_line: was today constructive, mixed or defensive and why, and
  the single most important thing to monitor next.
- Use only the data above; don't invent facts.
"""
    parsed = _ai_call(prompt, max_tokens=3000, temperature=0.3,
                        label="overview")
    result = _parse_overview(parsed) if parsed else None

    def incomplete(r):
        return (r is None or not r["executive_summary"]
                or not r["investment_implications"]["bull_case"])

    if incomplete(result):
        first_attribution = AI_CONTRIBUTIONS.get("overview")
        print("Overview incomplete; retrying once.")
        parsed = _ai_call(prompt, max_tokens=3000, temperature=0.2,
                            label="overview retry")
        retry = _parse_overview(parsed) if parsed else None
        if retry and (result is None or not incomplete(retry)):
            result = retry
            first_attribution = None
        if first_attribution:
            AI_CONTRIBUTIONS["overview"] = first_attribution

    if result is None:
        AI_CONTRIBUTIONS.pop("overview", None)
    return result or {
        "executive_summary": [],
        "investment_implications": {
            "bull_case": [], "bear_case": [], "key_question": "",
        },
        "looking_ahead": "",
        "bottom_line": "",
    }


def build_ai_summary(indices, sectors, factors, tickers, portfolio, macro,
                     market_news, lookahead, earnings_notes, previews):
    """
    Runs the analysis as several smaller requests instead of one large one,
    so a single oversized or malformed reply can't blank out the report.
    """
    ticker_notes = build_ticker_notes(tickers)
    stories = build_market_story_summaries(market_news)
    overview = build_overview(
        indices, sectors, factors, tickers, portfolio, macro, stories,
        earnings_notes, lookahead["earnings"], previews, lookahead["macro"],
    )
    return {"tickers": ticker_notes, "stories": stories, **overview}


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

def html_escape(value):
    return escape(str(value), quote=True)


def pct_class(value):
    if value > 0:
        return "positive"
    if value < 0:
        return "negative"
    return "neutral"


def format_pct(value):
    return f"{value:+.2f}%"


STALE_MARK = "†"


def stale_footnote(rows):
    stale = [r for r in rows if r.get("stale")]
    if not stale:
        return ""
    dates = sorted({str(r["as_of"]) for r in stale})
    return (
        f'<p class="note">{STALE_MARK} No price for today yet; showing the '
        f"last available close ({', '.join(dates)}). Usually a local market "
        "holiday or a late data feed.</p>"
    )


def build_quote_table(rows, include_price=False):
    if not rows:
        return "<p>Unavailable.</p>"

    html = ['<table class="data-table"><thead><tr>'
            "<th>Ticker</th><th>Name</th>"]
    if include_price:
        html.append("<th>Price</th>")
    html.append("<th>Daily</th><th>YTD</th></tr></thead><tbody>")

    for row in rows:
        mark = STALE_MARK if row.get("stale") else ""
        html.append("<tr>")
        html.append(
            f'<td class="ticker">{html_escape(row["ticker"])}{mark}</td>'
        )
        html.append(f'<td class="name">{html_escape(row["name"])}</td>')
        if include_price:
            html.append(f'<td class="number">{row["price"]:.2f}</td>')
        html.append(
            f'<td class="number {pct_class(row["daily"])}">'
            f'{format_pct(row["daily"])}</td>'
            f'<td class="number {pct_class(row["ytd"])}">'
            f'{format_pct(row["ytd"])}</td>'
        )
        html.append("</tr>")

    html.append("</tbody></table>")
    return "".join(html) + stale_footnote(rows)


def build_labeled_table(rows, first_header="Category", second_header="Ticker"):
    if not rows:
        return "<p>Unavailable.</p>"

    html = [
        '<table class="data-table"><thead><tr>'
        f"<th>{html_escape(first_header)}</th>"
        f"<th>{html_escape(second_header)}</th>"
        "<th>Daily</th><th>YTD</th></tr></thead><tbody>"
    ]
    for row in rows:
        mark = STALE_MARK if row.get("stale") else ""
        html.append(
            "<tr>"
            f'<td class="name">{html_escape(row["label"])}</td>'
            f'<td class="ticker">{html_escape(row["ticker"])}{mark}</td>'
            f'<td class="number {pct_class(row["daily"])}">'
            f'{format_pct(row["daily"])}</td>'
            f'<td class="number {pct_class(row["ytd"])}">'
            f'{format_pct(row["ytd"])}</td>'
            "</tr>"
        )
    html.append("</tbody></table>")
    return "".join(html) + stale_footnote(rows)


def build_factor_tables(factors):
    return build_labeled_table(
        sorted(factors, key=lambda x: x["daily"], reverse=True)
    )


def build_macro_table(macro):
    html = ""
    today = market_today().isoformat()

    if macro.get("rates"):
        html += (
            "<h2>Treasury Rates</h2>"
            '<table class="data-table"><thead><tr>'
            "<th>Rate</th><th>Yield</th><th>Daily Change</th><th>As of</th>"
            "</tr></thead><tbody>"
        )
        for row in macro["rates"]:
            change = row["daily_bps"]
            as_of = str(row["as_of"])
            mark = STALE_MARK if as_of < today else ""
            value = (
                f"{row['value'] * 100:+.0f} bps" if row.get("is_spread")
                else f"{row['value']:.2f}%"
            )
            html += (
                "<tr>"
                f'<td class="name">{html_escape(row["label"])}</td>'
                f'<td class="number">{value}</td>'
                f'<td class="number {pct_class(change)}">{change:+.1f} bps</td>'
                f'<td class="number">{html_escape(as_of)}{mark}</td>'
                "</tr>"
            )
        html += "</tbody></table>"
        if macro.get("rates_chart"):
            html += (
                '<p><img src="cid:rates_chart" width="680" '
                'alt="Chart of 2Y, 10Y and 30Y Treasury yields and the '
                '2s10s spread over recent months" '
                'style="max-width:100%;height:auto;display:block;"></p>'
            )

    if macro.get("cross_asset"):
        html += (
            "<h2>Cross-Asset</h2>"
            '<table class="data-table"><thead><tr>'
            "<th>Asset</th><th>Value</th><th>Daily</th><th>YTD</th>"
            "</tr></thead><tbody>"
        )
        for row in macro["cross_asset"]:
            mark = STALE_MARK if row.get("stale") else ""
            html += (
                "<tr>"
                f'<td class="name">{html_escape(row["label"])}{mark}</td>'
                f'<td class="number">{row["value"]:.2f}</td>'
                f'<td class="number {pct_class(row["daily"])}">'
                f'{format_pct(row["daily"])}</td>'
                f'<td class="number {pct_class(row["ytd"])}">'
                f'{format_pct(row["ytd"])}</td>'
                "</tr>"
            )
        html += "</tbody></table>" + stale_footnote(macro["cross_asset"])

    return html or "<p>Unavailable.</p>"


def build_bullet_list(items):
    if not items:
        return "<p>Unavailable.</p>"
    return "<ul>" + "".join(
        f"<li>{html_escape(item)}</li>" for item in items
    ) + "</ul>"


def build_source_link(headline):
    publisher = html_escape(headline.get("publisher", "Unknown"))
    url = headline.get("url", "")
    if url:
        return (
            f'<p class="source">Source: '
            f'<a href="{html_escape(url)}">{publisher}</a></p>'
        )
    return f'<p class="source">Source: {publisher}</p>'


def build_paragraph(text):
    if not text:
        return "<p>Unavailable.</p>"
    return "".join(
        f"<p>{html_escape(p.strip())}</p>"
        for p in text.split("\n\n") if p.strip()
    )


def _cited(headlines, cites):
    return [
        headlines[i - 1] for i in cites
        if isinstance(i, int) and 1 <= i <= len(headlines)
    ]


def _fmt_short_date(d):
    return f"{d.strftime('%a %b')} {d.day}"


def _fmt_price(value):
    return f"{value:,.2f}"


def build_ticker_review(tickers, ai):
    ticker_ai = ai.get("tickers", {})
    html = ""
    for row in tickers:
        entry = ticker_ai.get(row["ticker"], {})
        if not isinstance(entry, dict):
            entry = {}
        bullets = entry.get("bullets") or []
        move_note = str(entry.get("move_note", "") or "").strip()
        actions = row.get("analyst_actions") or []
        cal = row.get("calendar") or {}

        html += '<div class="ticker-review">'
        html += (
            f"<h2>{html_escape(row['ticker'])} — "
            f"{html_escape(row['name'])}</h2>"
        )
        stale = (f" (last data {row['as_of']:%b %d})"
                 if row.get("stale") else "")
        html += (
            f'<p class="ticker-line">Closed {_fmt_price(row["price"])}, '
            f"{_pct_span(row['daily'])} today{stale} · "
            f"YTD {_pct_span(row['ytd'])}</p>"
        )

        if row.get("big_move"):
            note = move_note or (
                "Unusually large move for this stock; no explanation was "
                "found in the coverage reviewed."
            )
            html += (f'<p class="move-flag"><strong>Unusual move.</strong> '
                     f"{html_escape(note)}</p>")

        items = []
        for b in bullets:
            cited = _cited(row["headlines"], b.get("cites") or [])
            links = ", ".join(_inline_source(h) for h in cited)
            items.append(
                f"<li>{html_escape(b['text'])}"
                + (f' <span class="source-inline">({links})</span>'
                   if links else "")
                + "</li>"
            )
        if items:
            html += '<ul class="ticker-news">' + "".join(items) + "</ul>"
        elif not row.get("big_move"):
            html += ('<p class="quiet">No new company news since the last '
                     "report.</p>")

        if actions:
            html += '<p class="ticker-meta"><strong>Analyst actions:</strong> '
            html += "; ".join(
                f"{html_escape(a['text'])} ({_fmt_short_date(a['date'])})"
                for a in actions
            ) + "</p>"

        dates = []
        if cal.get("next_earnings"):
            dates.append(f"Next earnings: {_fmt_short_date(cal['next_earnings'])}")
        if cal.get("ex_dividend"):
            dates.append(f"Ex-dividend: {_fmt_short_date(cal['ex_dividend'])}")
        if dates:
            html += f'<p class="ticker-meta">{" · ".join(dates)}</p>'
        html += "</div>"
    return html or "<p>Unavailable.</p>"


def _inline_source(h):
    publisher = html_escape(h.get("publisher", "Source"))
    url = h.get("url", "")
    if url:
        return f'<a href="{html_escape(url)}">{publisher}</a>'
    return publisher


def build_market_stories(market_news, ai):
    stories = ai.get("stories", [])
    if not stories:
        return "<p>Unavailable.</p>"
    html = ""
    for story in stories:
        title = str(story.get("title") or "").strip()
        if story.get("kind") == "opinion":
            title = _OPINION_TITLE.sub("", title).strip()
        title = html_escape(title)
        if story.get("kind") == "opinion":
            html += f"<h2>Opinion: {title}</h2>" if title else "<h2>Opinion</h2>"
        elif title:
            html += f"<h2>{title}</h2>"
        idx = story.get("source_index")
        sources = story.get("sources") or []
        if len(sources) > 1:
            html += ('<p class="source">Sources: '
                     + " · ".join(_inline_source(h) for h in sources)
                     + "</p>")
        elif sources:
            html += build_source_link(sources[0])
        elif isinstance(idx, int) and 1 <= idx <= len(market_news):
            html += build_source_link(market_news[idx - 1])
        html += build_paragraph(str(story.get("summary") or "").strip())
        if story.get("excerpt_only"):
            html += ('<p class="source"><em>Based on a short excerpt; '
                     'the full article wasn\'t accessible.</em></p>')
    return html


def _pct_span(value, bold=False):
    if value is None:
        return "—"
    tag = "strong" if bold else "span"
    return f'<{tag} class="{pct_class(value)}">{format_pct(value)}</{tag}>'


def build_after_hours_box(c, summary=""):
    """
    Shaded box for one company: the move that reflects the earnings
    reaction as the headline (after-hours for companies that reported
    after today's close, regular session otherwise), a small price table,
    and the summary of the results underneath. If no summary is available,
    a plain-English note on how to read the prices is shown instead.
    """
    ah = c.get("after_hours")
    session = c.get("session")
    after_close = c.get("reported_after_today_close", False)
    open_now = market_is_open()

    if after_close:
        label, headline_value = "After-Hours Movement", ah
    else:
        label, headline_value = "Regular Session Movement", session
    headline = (_pct_span(headline_value) if headline_value is not None
                else '<span class="neutral">n/a</span>')
    html = '<div class="ah-box">'
    html += f'<p class="ah-title">{label}: {headline}</p>'

    # The table shows the other trading window, so it adds information
    # instead of repeating the headline: regular-session prices under an
    # after-hours headline, after-hours prices under a regular-session one.
    close = c.get("close")
    if after_close:
        prev = c.get("prev_close")
        price_label = "Last Price" if open_now else "Today's Close"
        html += (
            '<table class="ah-table"><thead><tr>'
            f"<th>Previous Close</th><th>{price_label}</th>"
            "<th>Regular Session Change</th>"
            "</tr></thead><tbody><tr>"
            f'<td>{f"{prev:.2f}" if prev else "—"}</td>'
            f'<td>{f"{close:.2f}" if close is not None else "—"}</td>'
            f"<td>{_pct_span(session)}</td>"
            "</tr></tbody></table>"
        )
    else:
        ah_price = c.get("after_hours_price") if ah is not None else None
        close_label = "Last Price" if open_now else "Today's Close"
        html += (
            '<table class="ah-table"><thead><tr>'
            f"<th>{close_label}</th><th>After-Hours Price</th>"
            "<th>After-Hours Change</th><th>Last Trade</th>"
            "</tr></thead><tbody><tr>"
            f'<td>{f"{close:.2f}" if close is not None else "—"}</td>'
            f'<td>{f"{ah_price:.2f}" if ah_price is not None else "—"}</td>'
            f"<td>{_pct_span(ah)}</td>"
            f'<td>{html_escape(fmt_clock(c.get("after_hours_time"))) if ah is not None else "—"}</td>'
            "</tr></tbody></table>"
        )

    thin = ("After-hours trading is thin, so the price can shift by "
            "tomorrow's open.")
    if open_now and after_close:
        note = ("Results are due after today's close, so the market's "
                "reaction will show in after-hours trading. The move shown "
                "is from today's session so far, before the report.")
    elif open_now:
        note = ("Results came out before today's open, so the "
                "regular-session move is the reaction. The market was still "
                "open when this report ran, so the move isn't final.")
    elif after_close and ah is not None:
        note = ("Results came out after today's close, so this is the "
                "market's first reaction to them. The regular-session move "
                f"happened before the report. {thin}")
    elif after_close:
        note = ("Results came out after today's close, but no after-hours "
                "trades were available, so the market's first reaction will "
                "show at tomorrow's open.")
        if session is not None:
            note += (f" Regular session today: {format_pct(session)} "
                     "(before the report).")
    elif ah is not None:
        note = ("Results were already out during today's session, so the "
                "regular-session move is the main reaction. The after-hours "
                f"change reflects trading since the close. {thin}")
    elif session is not None:
        note = ("Results were already out during today's session, so the "
                f"regular-session move ({format_pct(session)}) is the main "
                "reaction. No after-hours trades were recorded since the "
                "close.")
    else:
        note = "Price data for today was unavailable."

    # The summary of the results sits inside the shaded box with the price
    # table; the note on how to read the prices always goes underneath it.
    summary = (summary or "").strip()
    if summary:
        html += f'<p class="blurb ah-summary">{html_escape(summary)}</p>'
    html += "</div>"
    html += f'<p class="ah-note ah-note-below">{html_escape(note)}</p>'
    return html


def build_earnings_recap(recent, earnings_notes):
    if not earnings_notes:
        if recent.get("companies"):
            # The written recap is missing (usually because the AI service
            # was busy), but the calendar and price data are still worth
            # showing, so list each company without a write-up.
            earnings_notes = [
                {"ticker": c["ticker"], "company": c["name"], "blurb": "",
                 "cites": []}
                for c in recent["companies"]
            ]
            intro = (
                "<p><em>The written earnings recap was unavailable for "
                "this report, so the reported figures and price moves are "
                "shown without commentary.</em></p>"
            )
            return intro + build_earnings_recap(recent, earnings_notes)
        return "<p>No major earnings reports since the last session.</p>"

    by_ticker = {c["ticker"]: c for c in recent.get("companies", [])}
    html = ""
    for e in earnings_notes:
        c = by_ticker.get(e["ticker"])
        name = (c["name"] if c else e["company"]) or e["ticker"]
        html += '<div class="ticker-review">'
        html += (
            f"<h2>{html_escape(name)} ({html_escape(e['ticker'])})</h2>"
        )
        # One line on what the company does. If the AI didn't supply one
        # (e.g. the recap request failed), fall back to Yahoo's industry.
        profile = e.get("profile") or ""
        if not profile and c:
            industry = company_profile(c["ticker"])["industry"]
            profile = f"Industry: {industry}" if industry else ""
        if profile:
            html += f'<p class="note"><em>{html_escape(profile)}</em></p>'
        if c:
            details = [f"Reported {c['date'].strftime('%b %d')}, "
                       f"{c['timing'].lower()}"]
            if c.get("eps_actual") and c.get("eps_forecast"):
                details.append(
                    f"EPS {c['eps_actual']} vs. {c['eps_forecast']} est."
                )
            elif c.get("eps_forecast"):
                details.append(f"EPS est. {c['eps_forecast']}")
            html += (
                f'<p class="note">{html_escape(" · ".join(details))}</p>'
            )
            html += build_after_hours_box(c, e.get("blurb"))
            headlines = c["headlines"]
        else:
            headlines = recent.get("general", [])
            html += f'<p class="blurb">{html_escape(e["blurb"])}</p>'
        cited = _cited(headlines, e["cites"])
        if cited:
            html += "".join(build_source_link(h) for h in cited)
        html += "</div>"
    return html


def build_upcoming_earnings(upcoming, previews):
    if not upcoming:
        return (
            "<p>No major earnings reports scheduled for the next two "
            "business days.</p>"
        )
    # One compact line per company, in date order. Tracked holdings keep
    # the fuller block (heading, one-sentence preview, sources) in place.
    html = ""
    in_list = False
    for e in upcoming:
        preview = previews.get(e["ticker"].upper()) or {}
        when = f"{e['date'].strftime('%a')}, {e['timing'].lower()}"
        cap = format_cap(e["market_cap"]) if e.get("market_cap") else ""

        if e.get("tracked"):
            if in_list:
                html += "</ul>"
                in_list = False
            html += '<div class="ticker-review">'
            html += (
                f"<h3>{html_escape(e['name'])} ({html_escape(e['ticker'])})"
                " — tracked holding</h3>"
            )
            details = [when] + ([f"Mkt cap {cap}"] if cap else [])
            html += f'<p class="note">{html_escape(" · ".join(details))}</p>'
            blurb = preview.get("blurb") or preview.get("watch")
            if blurb:
                html += f"<p>{html_escape(blurb)}</p>"
                cited = _cited(e.get("headlines", []), preview.get("cites", []))
                html += "".join(build_source_link(h) for h in cited)
            else:
                html += "<p>Preview unavailable.</p>"
            html += "</div>"
            continue

        if not in_list:
            html += '<ul class="earnings-list">'
            in_list = True
        line = (
            f"<b>{html_escape(when)} · {html_escape(e['name'])} "
            f"({html_escape(e['ticker'])})</b>"
        )
        if cap:
            line += f" · {html_escape(cap)}"
        if preview.get("watch"):
            line += f" — {html_escape(preview['watch'])}"
        html += f"<li>{line}</li>"
    if in_list:
        html += "</ul>"
    return html


# ---------------------------------------------------------------------------
# Email composition
# ---------------------------------------------------------------------------

EMAIL_CSS = """
body { font-family: "Times New Roman", Times, serif; font-size: 14px;
       line-height: 1.5; color: #000; margin: 0; padding: 20px;
       background: #fff; }
.container { max-width: 1000px; margin: 0 auto; }
h1 { font-family: "Times New Roman", Times, serif; font-size: 25px;
     margin-top: 34px; margin-bottom: 12px; padding-bottom: 7px;
     border-bottom: 1px solid #000; }
h2 { font-family: "Times New Roman", Times, serif; font-size: 19px;
     margin-top: 23px; margin-bottom: 8px; }
h3 { font-family: "Times New Roman", Times, serif; font-size: 16px;
     margin-top: 16px; margin-bottom: 6px; }
p { font-family: "Times New Roman", Times, serif; margin-top: 0;
    margin-bottom: 12px; }
ul { margin-top: 5px; margin-bottom: 16px; padding-left: 28px; }
li { font-family: "Times New Roman", Times, serif; margin-bottom: 5px; }
.date { font-size: 15px; margin-bottom: 27px; }
.data-table { width: 100%; border-collapse: collapse; margin-top: 8px;
              margin-bottom: 23px; table-layout: auto; }
.data-table th { text-align: left; font-weight: bold;
                 border-bottom: 2px solid #000; padding: 7px 10px;
                 white-space: nowrap;
                 font-family: "Times New Roman", Times, serif; }
.data-table td { padding: 6px 10px; border-bottom: 1px solid #ddd;
                 vertical-align: top;
                 font-family: "Times New Roman", Times, serif; }
.data-table .ticker { white-space: nowrap; font-weight: bold; }
.data-table .name { min-width: 260px; white-space: normal;
                    overflow-wrap: break-word; }
.data-table .number { text-align: right; white-space: nowrap;
                      font-variant-numeric: tabular-nums; }
.positive { color: #008000; }
.negative { color: #b00000; }
.neutral { color: #000; }
.ticker-review { margin-bottom: 26px; }
.ticker-line { margin-bottom: 8px; }
.ticker-news { margin-top: 0; margin-bottom: 10px; }
.source-inline { font-size: 12px; }
.source-inline a { color: #000; text-decoration: underline; }
.quiet { color: #444; font-style: italic; }
.move-flag { border-left: 3px solid #000; padding-left: 10px; }
.ticker-meta { font-size: 13px; color: #333; margin-bottom: 6px; }
.source { font-size: 12px; margin-top: -4px; margin-bottom: 8px; }
.source a { color: #000; text-decoration: underline; }
.note { font-size: 12px; color: #444; margin-top: -4px; }
.ah-box { background: #f4f4f4; border-left: 4px solid #000;
          padding: 12px 16px; margin: 6px 0 16px 0; }
.ah-title { font-size: 17px; font-weight: bold; margin-bottom: 8px; }
.ah-table { border-collapse: collapse; margin-bottom: 10px; }
.ah-table th { text-align: left; font-size: 13px; font-weight: bold;
               border-bottom: 1px solid #000; padding: 3px 16px 4px 0;
               white-space: nowrap;
               font-family: "Times New Roman", Times, serif; }
.ah-table td { font-size: 16px; padding: 6px 16px 2px 0;
               white-space: nowrap; font-variant-numeric: tabular-nums;
               font-family: "Times New Roman", Times, serif; }
.ah-note { font-size: 12px; color: #444; margin: 0; }
.ah-summary { margin: 10px 0 0 0; }
.ah-note-below { margin: -10px 0 16px 0; }
.blurb { font-size: 16px; line-height: 1.6; color: #000;
         margin-bottom: 10px; }
.footer { margin-top: 38px; padding-top: 10px; border-top: 1px solid #999;
          font-size: 12px; color: #555; }
"""


def compose_email(indices, sectors, factors, tickers, portfolio,
                  growth_portfolio, passive_portfolio, canadian_comparison,
                  macro, market_news, lookahead, recent_earnings, earnings_notes, previews, ai):

    now = datetime.now(MARKET_TZ).strftime("%A, %B %d, %Y")
    impl = ai.get("investment_implications", {})

    html = f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><style>{EMAIL_CSS}</style></head>
<body><div class="container">

<h1>{REPORT_TITLE}</h1>
<p class="date">__HEADER_LINE__</p>

<h1>1. Executive Summary</h1>
{build_bullet_list(ai.get("executive_summary", []))}

<h1>2. Market Dashboard</h1>

<h2>Major Indices</h2>
{build_quote_table(indices)}

<h2>Portfolio Movements</h2>
"""

    portfolio_definitions = [
        (PORTFOLIO_TITLE, portfolio, PORTFOLIO_WEIGHTS),
        (GROWTH_PORTFOLIO_TITLE, growth_portfolio, GROWTH_PORTFOLIO_WEIGHTS),
        (PASSIVE_PORTFOLIO_TITLE, passive_portfolio, PASSIVE_PORTFOLIO_WEIGHTS),
    ]
    for name, rows, weights in portfolio_definitions:
        daily = calculate_weighted_portfolio_return(rows, "daily", weights)
        ytd = calculate_weighted_portfolio_return(rows, "ytd", weights)
        html += f"<h3>{html_escape(name)}</h3>"
        if daily is not None and ytd is not None:
            html += (
                "<p><strong>Weighted Return:</strong> "
                f'<span class="{pct_class(daily)}">{format_pct(daily)}</span>'
                " today &nbsp;&nbsp;|&nbsp;&nbsp; YTD "
                f'<span class="{pct_class(ytd)}">{format_pct(ytd)}</span></p>'
            )
        else:
            html += (
                "<p>Weighted return unavailable; check portfolio weights "
                "and holdings data.</p>"
            )
        html += build_quote_table(rows, include_price=True)

    if canadian_comparison:
        html += f"<h3>{html_escape(CANADIAN_COMPARISON_TITLE)}</h3>"
        html += build_quote_table(canadian_comparison, include_price=True)

    html += f"""
<h2>Sector Performance</h2>
{build_labeled_table(sorted(sectors, key=lambda x: x["daily"], reverse=True))}

<h2>Factor / Style Performance</h2>
{build_factor_tables(factors)}

<h2>Tracked Tickers</h2>
{build_quote_table(tickers, include_price=True)}

<h2>Tracked Companies</h2>
{build_ticker_review(tickers, ai)}

<h1>3. Rates, Macro &amp; Cross-Asset</h1>
{build_macro_table(macro)}

<h1>4. Top Market Stories</h1>
{build_market_stories(market_news, ai)}

<h1>5. Earnings Recap</h1>
{build_earnings_recap(recent_earnings, earnings_notes)}

<h1>6. Investment Implications</h1>
<h2>Bull Case</h2>
{build_bullet_list(impl.get("bull_case", []))}
<h2>Bear Case</h2>
{build_bullet_list(impl.get("bear_case", []))}
<h2>Key Question</h2>
{build_paragraph(impl.get("key_question", ""))}

<h1>7. Looking Ahead</h1>
<h2>Upcoming Earnings (Next Two Business Days)</h2>
{build_upcoming_earnings(lookahead["earnings"], previews)}
"""

    if lookahead["macro"]:
        html += "<h2>Macro Developments to Monitor</h2><ul>"
        for h in lookahead["macro"]:
            html += (
                f"<li>{html_escape(h['title'])} — "
                f"{html_escape(h['publisher'])}</li>"
            )
        html += "</ul>"

    html += f"""
<h2>Forward View</h2>
{build_paragraph(ai.get("looking_ahead", ""))}

<h1>8. Bottom Line</h1>
{build_paragraph(ai.get("bottom_line", ""))}

<div class="footer">
{(build_ai_attribution_note() + "<br><br>") if AI_CONTRIBUTIONS else ""}Generated automatically via {build_sources_credit()}
</div>

</div></body></html>
"""
    return html.replace("__HEADER_LINE__", build_header_line(now, html), 1)


def estimate_read_minutes(html):
    """Estimated reading time for the report's prose. Tables, charts and
    styling are left out because readers scan figures rather than read them
    word by word, and counting every number would overstate the time."""
    text = re.sub(r"(?is)<(style|table)\b.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    words = len(re.findall(r"\w+", text))
    return max(1, -(-words // READING_WPM))  # round up


def build_header_line(date_text, html):
    parts = [html_escape(date_text), f"{estimate_read_minutes(html)} min read"]
    if REPORT_AUTHOR:
        parts.append(f"Prepared by {html_escape(REPORT_AUTHOR)}")
    return " &nbsp;&middot;&nbsp; ".join(parts)


# ---------------------------------------------------------------------------
# Email sending
# ---------------------------------------------------------------------------

def send_email(subject, html_body, plain_text_body=None, images=None):
    """images: optional {content_id: png_bytes}, shown via <img src="cid:...">."""
    images = {k: v for k, v in (images or {}).items() if v}
    body = MIMEMultipart("alternative")
    msg = MIMEMultipart("related") if images else body
    msg["Subject"] = subject
    msg["From"] = config.EMAIL_SENDER
    msg["To"] = ", ".join(config.EMAIL_RECIPIENT)

    if not plain_text_body:
        plain_text_body = "Please view this email in an HTML-capable email client."

    body.attach(MIMEText(plain_text_body, "plain", "utf-8"))
    body.attach(MIMEText(html_body, "html", "utf-8"))
    if images:
        msg.attach(body)
        for cid, data in images.items():
            img = MIMEImage(data, "png")
            img.add_header("Content-ID", f"<{cid}>")
            img.add_header("Content-Disposition", "inline",
                           filename=f"{cid}.png")
            msg.attach(img)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(config.EMAIL_SENDER, config.EMAIL_PASSWORD)
        server.sendmail(
            config.EMAIL_SENDER, config.EMAIL_RECIPIENT, msg.as_string()
        )


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------

def main():
    if not has_fresh_data("^GSPC"):
        print("No fresh market data for today — exiting.")
        return

    if already_ran_today():
        print("Already ran today — exiting.")
        return

    print("Gathering indices...")
    indices = gather_group(config.INDICES)

    print("Gathering tracked tickers...")
    tickers = gather_group(config.TICKERS, with_headlines=True)

    print("Gathering portfolios...")
    portfolio = gather_group(config.PORTFOLIO)
    growth_portfolio = gather_group(GROWTH_PORTFOLIO)
    passive_portfolio = gather_group(PASSIVE_PORTFOLIO)
    canadian_comparison = gather_group(CANADIAN_COMPARISON)

    print("Gathering sectors and factors...")
    sectors = gather_sectors(SECTOR_ETFS)
    factors = gather_sectors(FACTOR_ETFS)

    print("Gathering macro data...")
    macro = gather_macro_data()

    print("Gathering market headlines...")
    market_news = gather_market_news()

    print("Gathering recent earnings...")
    recent_earnings = gather_recent_earnings()

    print("Gathering lookahead...")
    lookahead = gather_lookahead()

    if not (indices or tickers or portfolio or growth_portfolio
            or passive_portfolio):
        print("No data gathered — exiting without email.")
        return

    print("Building earnings recap...")
    earnings_notes = build_earnings_summary(recent_earnings)

    print("Building upcoming earnings previews...")
    previews = build_earnings_previews(lookahead["earnings"])

    print("Building AI analysis...")
    ai = build_ai_summary(
        indices=indices,
        sectors=sectors,
        factors=factors,
        tickers=tickers,
        portfolio=portfolio,
        macro=macro,
        market_news=market_news,
        lookahead=lookahead,
        earnings_notes=earnings_notes,
        previews=previews,
    )

    subject = f"{REPORT_TITLE} — {market_today().strftime('%a, %b %d %Y')}"

    html_body = compose_email(
        indices=indices,
        sectors=sectors,
        factors=factors,
        tickers=tickers,
        portfolio=portfolio,
        growth_portfolio=growth_portfolio,
        passive_portfolio=passive_portfolio,
        canadian_comparison=canadian_comparison,
        macro=macro,
        market_news=market_news,
        lookahead=lookahead,
        recent_earnings=recent_earnings,
        earnings_notes=earnings_notes,
        previews=previews,
        ai=ai,
    )

    send_email(subject=subject, html_body=html_body,
               images={"rates_chart": macro.get("rates_chart")})
    print(f"{REPORT_TITLE} email sent.")
    mark_run_success(seen_items_for(tickers))


if __name__ == "__main__":
    main()
