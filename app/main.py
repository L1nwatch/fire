from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from csv import DictReader
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .exchange_rates import get_exchange_rates
from .db import (
    PortfolioConflict,
    connect,
    init_db,
    load_finance_state,
    load_investment_state,
    load_market_sentiment_cache,
    load_portfolio_state,
    save_finance_state,
    save_investment_state,
    save_market_sentiment_series,
    save_portfolio_state,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIST = ROOT_DIR / "frontend" / "dist"
MARKET_SENTIMENT_CACHE_SECONDS = 60 * 60

app = FastAPI(title="Fire")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup() -> None:
    with connect() as conn:
        init_db(conn)


@app.get("/api/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/api/exchange-rates")
def exchange_rates() -> dict[str, Any]:
    return get_exchange_rates()


@app.get("/api/finance")
def get_finance() -> dict[str, Any]:
    with connect() as conn:
        init_db(conn)
        return load_finance_state(conn)


@app.put("/api/finance")
def put_finance(state: dict[str, Any]) -> dict[str, bool]:
    with connect() as conn:
        init_db(conn)
        save_finance_state(conn, state)
    return {"ok": True}


@app.get("/api/investments")
def get_investments() -> dict[str, Any]:
    with connect() as conn:
        init_db(conn)
        return load_investment_state(conn)


@app.put("/api/investments")
def put_investments(state: dict[str, Any]) -> dict[str, bool]:
    with connect() as conn:
        init_db(conn)
        save_investment_state(conn, state)
    return {"ok": True}


@app.get("/api/portfolio")
def get_portfolio() -> dict[str, Any]:
    with connect() as conn:
        return load_portfolio_state(conn)


@app.put("/api/portfolio")
def put_portfolio(state: dict[str, Any]) -> dict[str, Any]:
    try:
        with connect() as conn:
            revision = save_portfolio_state(conn, state)
    except PortfolioConflict as exc:
        raise HTTPException(409, detail={"message": str(exc), "revision": exc.revision}) from exc
    except (KeyError, ValueError, TypeError, sqlite3.IntegrityError) as exc:
        raise HTTPException(422, detail="Invalid CURRENT portfolio") from exc
    return {"ok": True, "revision": revision}


@app.get("/api/market/quote")
def get_market_quote(symbol: str) -> dict[str, Any]:
    normalized = _normalize_market_symbol(symbol)
    if not normalized:
        raise HTTPException(status_code=400, detail="Symbol is required")

    is_canadian_symbol = normalized.endswith((".CA", ".TO", ".TSX"))
    provider_order = [_fetch_yahoo_quote, _fetch_yahoo_chart_quote, _fetch_nasdaq_stock_quote, _fetch_stooq_quote]
    if _is_occ_option_symbol(normalized):
        # For full option contract symbols, try Nasdaq option-chain delayed quote first.
        provider_order = [
            _fetch_nasdaq_option_quote,
            _fetch_yahoo_quote,
            _fetch_yahoo_chart_quote,
            _fetch_nasdaq_stock_quote,
            _fetch_stooq_quote,
        ]
    if is_canadian_symbol:
        # Keep Canadian listings on providers that report their trading currency.
        # Stooq's CSV feed has no currency and is treated as USD below.
        provider_order = [_fetch_yahoo_quote, _fetch_yahoo_chart_quote, _fetch_tmx_quote]

    errors: list[str] = []
    for fetcher in provider_order:
        try:
            return fetcher(normalized)
        except HTTPException as error:
            errors.append(str(error.detail))

    raise HTTPException(status_code=502, detail=f"Quote fetch failed ({'; '.join(errors)})")


def _normalize_market_symbol(symbol: str) -> str:
    normalized = (symbol or "").strip().upper()
    aliases = {
        "NVIDIA": "NVDA",
        "NVIDIA CORP": "NVDA",
        "NVIDIA CORPORATION": "NVDA",
        # The Canadian CDR is distinct from the US share, with its own CAD price.
        # .NE is the former Canadian listing; use the current TSX listing.
        "NVDA.CA": "NVDA.TO",
        "NVDA.TSX": "NVDA.TO",
        "NVDA.NE": "NVDA.TO",
        "CBIL": "CBIL.TO",
        "CBIL.CA": "CBIL.TO",
        "CBIL.TSX": "CBIL.TO",
        "CBIL.TO": "CBIL.TO",
        "CBIL ETF": "CBIL.TO",
        # TSX uses KILO.B; Yahoo uses a hyphen for the unit class and .TO
        # for the exchange. Keep the non-currency-hedged units distinct.
        "KILO.B": "KILO-B.TO",
        "KILO.B.CA": "KILO-B.TO",
        "KILO.B.TSX": "KILO-B.TO",
        "KILO.B.TO": "KILO-B.TO",
    }
    if normalized in aliases:
        return aliases[normalized]

    if re.search(r"\bCBIL\b", normalized):
        return "CBIL.TO"

    return normalized


@app.get("/api/market/sentiment")
def get_market_sentiment(refresh: bool = False) -> dict[str, Any]:
    with connect() as conn:
        init_db(conn)
        cached = load_market_sentiment_cache(conn)
        if not refresh and _market_sentiment_cache_is_fresh(cached):
            return cached

    errors: list[str] = []
    fetched_at = datetime.now(timezone.utc).isoformat()

    try:
        vxn = _fetch_yahoo_chart("^VXN", "Cboe Nasdaq-100 Volatility Index", "VXN")
        with connect() as conn:
            init_db(conn)
            save_market_sentiment_series(conn, "vxn", vxn, fetched_at)
    except HTTPException as error:
        errors.append(f"VXN: {error.detail}")

    try:
        fear_greed = _fetch_cnn_fear_greed()
        with connect() as conn:
            init_db(conn)
            save_market_sentiment_series(conn, "fear_greed", fear_greed, fetched_at)
    except HTTPException as error:
        errors.append(f"Fear & Greed: {error.detail}")

    with connect() as conn:
        init_db(conn)
        cached = load_market_sentiment_cache(conn)

    cached["errors"] = errors
    cached["cached"] = False
    return cached


def _market_sentiment_cache_is_fresh(state: dict[str, Any]) -> bool:
    series = [state.get("vxn", {}), state.get("fearGreed", {})]
    if any(not item.get("points") for item in series):
        return False

    fetched_at_values = [item.get("fetchedAt") for item in series]
    if any(not value for value in fetched_at_values):
        return False

    try:
        oldest_fetch = min(datetime.fromisoformat(str(value)) for value in fetched_at_values)
    except ValueError:
        return False

    age_seconds = (datetime.now(timezone.utc) - oldest_fetch).total_seconds()
    return age_seconds < MARKET_SENTIMENT_CACHE_SECONDS


def _fetch_yahoo_chart(symbol: str, name: str, label: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote_plus(symbol)}?range=3mo&interval=1d"
    try:
        request = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 FireApp/1.0",
                "Accept": "application/json",
            },
        )
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"Yahoo chart provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"Yahoo chart provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch Yahoo chart data") from error

    results = payload.get("chart", {}).get("result", [])
    if not results:
        raise HTTPException(status_code=404, detail=f"No chart data found for {symbol}")

    result = results[0]
    timestamps = result.get("timestamp", [])
    closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    points = []
    for timestamp, close_value in zip(timestamps, closes):
        if close_value is None:
            continue
        try:
            value = float(close_value)
        except (TypeError, ValueError):
            continue
        points.append(
            {
                "date": datetime.fromtimestamp(int(timestamp), tz=timezone.utc).date().isoformat(),
                "value": round(value, 2),
            }
        )

    if not points:
        raise HTTPException(status_code=404, detail=f"No valid chart points found for {symbol}")

    latest = points[-1]
    return {
        "name": name,
        "label": label,
        "latest": latest["value"],
        "latestDate": latest["date"],
        "source": "Yahoo Finance",
        "points": points,
    }


def _fetch_cnn_fear_greed() -> dict[str, Any]:
    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    try:
        request = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 FireApp/1.0",
                "Accept": "application/json",
                "Origin": "https://www.cnn.com",
                "Referer": "https://www.cnn.com/",
            },
        )
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"CNN provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"CNN provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch CNN Fear & Greed data") from error

    historical = payload.get("fear_and_greed_historical", {})
    raw_points = historical.get("data", []) if isinstance(historical, dict) else []
    points = []
    for point in raw_points[-90:]:
        if not isinstance(point, dict):
            continue
        timestamp = _parse_numeric(point.get("x"))
        value = _parse_numeric(point.get("y"))
        if timestamp is None or value is None:
            continue
        seconds = int(timestamp / 1000) if timestamp > 10_000_000_000 else int(timestamp)
        points.append(
            {
                "date": datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat(),
                "value": round(value, 1),
            }
        )

    current = payload.get("fear_and_greed", {})
    latest_value = _parse_numeric(current.get("score") if isinstance(current, dict) else None)
    latest_date = None
    if isinstance(current, dict):
        latest_timestamp = _parse_numeric(current.get("timestamp"))
        if latest_timestamp is not None:
            seconds = int(latest_timestamp / 1000) if latest_timestamp > 10_000_000_000 else int(latest_timestamp)
            latest_date = datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat()

    if points:
        latest_point = points[-1]
        latest_value = latest_value if latest_value is not None else latest_point["value"]
        latest_date = latest_date or latest_point["date"]
    elif latest_value is not None:
        latest_date = latest_date or date.today().isoformat()
        points = [{"date": latest_date, "value": round(latest_value, 1)}]
    else:
        raise HTTPException(status_code=404, detail="No valid CNN Fear & Greed points found")

    return {
        "name": "CNN Fear & Greed Index",
        "label": "Fear & Greed",
        "latest": round(float(latest_value), 1),
        "latestDate": latest_date,
        "source": "CNN",
        "points": points,
    }


def _fetch_yahoo_quote(symbol: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v7/finance/quote?symbols={quote_plus(symbol)}"
    try:
        request = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 FireApp/1.0",
                "Accept": "application/json",
            },
        )
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"Quote provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"Quote provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch quote") from error

    results = payload.get("quoteResponse", {}).get("result", [])
    if not results:
        raise HTTPException(status_code=404, detail=f"No quote found for {symbol}")

    quote = results[0]
    price = quote.get("regularMarketPrice")
    if price is None:
        raise HTTPException(status_code=404, detail=f"No market price for {symbol}")

    return {
        "symbol": quote.get("symbol", symbol),
        "price": float(price),
        "currency": quote.get("currency", "USD"),
        "source": "Yahoo Finance",
    }


def _fetch_yahoo_chart_quote(symbol: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote_plus(symbol)}?range=5d&interval=1d"
    try:
        request = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 FireApp/1.0",
                "Accept": "application/json",
            },
        )
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"Yahoo chart quote provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"Yahoo chart quote provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch Yahoo chart quote") from error

    results = payload.get("chart", {}).get("result", [])
    if not results:
        raise HTTPException(status_code=404, detail=f"No Yahoo chart quote found for {symbol}")

    result = results[0]
    meta = result.get("meta", {}) or {}
    price = _parse_numeric(meta.get("regularMarketPrice"))
    if price is None:
        closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
        for close_value in reversed(closes):
            price = _parse_numeric(close_value)
            if price is not None:
                break

    if price is None:
        raise HTTPException(status_code=404, detail=f"No Yahoo chart market price for {symbol}")

    return {
        "symbol": meta.get("symbol") or symbol,
        "price": float(price),
        "currency": meta.get("currency") or "USD",
        "source": "Yahoo Finance Chart",
    }


def _fetch_nasdaq_stock_quote(symbol: str) -> dict[str, Any]:
    if "." in symbol or _is_occ_option_symbol(symbol):
        raise HTTPException(status_code=404, detail=f"Nasdaq stock quote not supported for {symbol}")

    errors: list[str] = []
    for asset_class in ("stocks", "etf"):
        try:
            return _fetch_nasdaq_quote_for_asset_class(symbol, asset_class)
        except HTTPException as error:
            errors.append(str(error.detail))

    raise HTTPException(status_code=404, detail=f"No Nasdaq market price for {symbol} ({'; '.join(errors)})")


def _fetch_nasdaq_quote_for_asset_class(symbol: str, asset_class: str) -> dict[str, Any]:
    url = f"https://api.nasdaq.com/api/quote/{quote_plus(symbol)}/info?assetclass={asset_class}"
    try:
        request = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "Origin": "https://www.nasdaq.com",
                "Referer": "https://www.nasdaq.com/",
            },
        )
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"Nasdaq quote provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"Nasdaq quote provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch Nasdaq quote") from error

    data = payload.get("data") or {}
    if not data:
        raise HTTPException(status_code=404, detail=f"No Nasdaq {asset_class} quote for {symbol}")
    primary = data.get("primaryData") or {}
    raw_price = str(primary.get("lastSalePrice") or "").strip()
    match = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)", raw_price)
    if not match:
        raise HTTPException(status_code=404, detail=f"No Nasdaq {asset_class} market price for {symbol}")

    return {
        "symbol": data.get("symbol") or symbol,
        "price": float(match.group(1).replace(",", "")),
        "currency": "USD",
        "source": f"Nasdaq {asset_class.upper()}",
    }


def _fetch_stooq_quote(symbol: str) -> dict[str, Any]:
    stooq_symbol = symbol.lower()
    if "." not in stooq_symbol:
        stooq_symbol = f"{stooq_symbol}.us"
    url = f"https://stooq.com/q/l/?s={quote_plus(stooq_symbol)}&f=sd2t2ohlcv&h&e=csv"
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0 FireApp/1.0", "Accept": "text/csv"})
        with urlopen(request, timeout=8) as response:
            text = response.read().decode("utf-8", errors="replace")
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"Stooq provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"Stooq provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch quote from stooq") from error

    rows = list(DictReader(StringIO(text)))
    if not rows:
        raise HTTPException(status_code=404, detail=f"No stooq quote found for {symbol}")

    row = rows[0]
    close_value = row.get("Close", "").strip()
    symbol_value = row.get("Symbol", "").strip().upper()
    if not close_value or close_value.lower() == "n/a":
        raise HTTPException(status_code=404, detail=f"No stooq market price for {symbol}")

    try:
        price = float(close_value)
    except ValueError as error:
        raise HTTPException(status_code=502, detail=f"Invalid stooq price for {symbol}") from error

    # Stooq does not provide currency in this endpoint, defaulting to USD.
    return {
        "symbol": symbol_value or symbol,
        "price": price,
        "currency": "USD",
        "source": "Stooq",
    }


def _fetch_tmx_quote(symbol: str) -> dict[str, Any]:
    tmx_symbol = _normalize_symbol_for_tmx(symbol)
    if not tmx_symbol:
        raise HTTPException(status_code=404, detail=f"TMX symbol not supported for {symbol}")

    url = f"https://r.jina.ai/http://money.tmx.com/en/quote/{quote_plus(tmx_symbol)}"
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0 FireApp/1.0", "Accept": "text/plain"})
        with urlopen(request, timeout=8) as response:
            text = response.read().decode("utf-8", errors="replace")
    except HTTPError as error:
        raise HTTPException(status_code=502, detail=f"TMX provider error: {error.code}") from error
    except URLError as error:
        raise HTTPException(status_code=502, detail=f"TMX provider unavailable: {error.reason}") from error
    except Exception as error:  # pragma: no cover - defensive
        raise HTTPException(status_code=502, detail="Failed to fetch quote from TMX") from error

    price = _extract_tmx_price(text, symbol)
    parsed_symbol = _extract_tmx_symbol(text) or tmx_symbol
    exchange = _extract_tmx_exchange(text)

    return {
        "symbol": parsed_symbol,
        "price": price,
        "currency": "CAD" if exchange == "TSX" else "USD",
        "source": "TMX Money",
    }


def _fetch_nasdaq_option_quote(symbol: str) -> dict[str, Any]:
    parsed = _parse_occ_option_symbol(symbol)
    if not parsed:
        raise HTTPException(status_code=404, detail=f"Invalid OCC option symbol: {symbol}")

    underlying = parsed["underlying"]
    expiry = parsed["expiry"]
    strike = parsed["strike"]
    option_side = parsed["side"]

    requests = [
        (
            "etf",
            f"https://api.nasdaq.com/api/quote/{quote_plus(underlying)}/option-chain"
            f"?assetclass=etf&fromdate={expiry.isoformat()}&todate={expiry.isoformat()}"
            f"&strikeprice={strike:.3f}&callput={option_side}",
        ),
        (
            "stocks",
            f"https://api.nasdaq.com/api/quote/{quote_plus(underlying)}/option-chain"
            f"?assetclass=stocks&fromdate={expiry.isoformat()}&todate={expiry.isoformat()}"
            f"&strikeprice={strike:.3f}&callput={option_side}",
        ),
    ]

    last_error: HTTPException | None = None
    for _, url in requests:
        try:
            request = Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 FireApp/1.0",
                    "Accept": "application/json",
                },
            )
            with urlopen(request, timeout=8) as response:
                payload = json.loads(response.read().decode("utf-8"))
            price = _extract_nasdaq_option_price(payload, strike, option_side)
            return {
                "symbol": symbol,
                "price": price,
                "currency": "USD",
                "source": "Nasdaq Options",
            }
        except HTTPException as error:
            last_error = error
            continue
        except HTTPError as error:
            last_error = HTTPException(status_code=502, detail=f"Nasdaq options provider error: {error.code}")
            continue
        except URLError as error:
            last_error = HTTPException(status_code=502, detail=f"Nasdaq options provider unavailable: {error.reason}")
            continue
        except Exception as error:  # pragma: no cover - defensive
            last_error = HTTPException(status_code=502, detail=f"Failed to fetch options quote: {error}")
            continue

    if last_error is not None:
        raise last_error
    raise HTTPException(status_code=404, detail=f"No Nasdaq option quote found for {symbol}")


def _normalize_symbol_for_tmx(symbol: str) -> str | None:
    candidate = symbol.strip().upper()
    if not candidate:
        return None

    for suffix in (".TO", ".TSX", ".CA"):
        if candidate.endswith(suffix):
            candidate = candidate[: -len(suffix)]
            break

    if not candidate:
        return None
    if candidate == "KILO-B":
        return "KILO.B"
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9\-.]{0,9}", candidate):
        return None
    return candidate


def _extract_tmx_price(text: str, symbol: str) -> float:
    patterns = (
        r"Price:\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
        r"\n\$([0-9][0-9,]*(?:\.[0-9]+)?)\n",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        raw_price = match.group(1).replace(",", "")
        try:
            return float(raw_price)
        except ValueError:
            continue
    raise HTTPException(status_code=404, detail=f"No TMX market price for {symbol}")


def _extract_tmx_symbol(text: str) -> str | None:
    title_match = re.search(r"\(([A-Z0-9.\-]{1,12})\)\s*\|\s*TSX Stock Price", text)
    if title_match:
        return title_match.group(1)

    block_match = re.search(r"\n([A-Z0-9.\-]{1,12})\n\nExchange:\s*\n*\s*TSX\b", text)
    if block_match:
        return block_match.group(1)
    return None


def _extract_tmx_exchange(text: str) -> str | None:
    match = re.search(r"Exchange:\s*\n*\s*([A-Z]+)\b", text)
    if not match:
        return None
    return match.group(1).upper()


def _is_occ_option_symbol(symbol: str) -> bool:
    return _parse_occ_option_symbol(symbol) is not None


def _parse_occ_option_symbol(symbol: str) -> dict[str, Any] | None:
    match = re.fullmatch(r"([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})", symbol.strip().upper())
    if not match:
        return None
    underlying = match.group(1)
    yy = int(match.group(2))
    mm = int(match.group(3))
    dd = int(match.group(4))
    side = "call" if match.group(5) == "C" else "put"
    strike = int(match.group(6)) / 1000.0
    try:
        expiry = date(2000 + yy, mm, dd)
    except ValueError:
        return None
    return {
        "underlying": underlying,
        "expiry": expiry,
        "side": side,
        "strike": strike,
    }


def _extract_nasdaq_option_price(payload: dict[str, Any], strike: float, option_side: str) -> float:
    rows = payload.get("data", {}).get("table", {}).get("rows", [])
    if not isinstance(rows, list):
        raise HTTPException(status_code=404, detail="No option rows in Nasdaq response")

    target_key = "p" if option_side == "put" else "c"
    strike_match: dict[str, Any] | None = None
    for row in rows:
        row_strike = _parse_numeric(row.get("strike"))
        if row_strike is None:
            continue
        if abs(row_strike - strike) <= 1e-6:
            strike_match = row
            break
    if strike_match is None:
        raise HTTPException(status_code=404, detail=f"No Nasdaq option row for strike {strike:.3f}")

    bid = _parse_numeric(strike_match.get(f"{target_key}_Bid"))
    ask = _parse_numeric(strike_match.get(f"{target_key}_Ask"))
    if bid is not None and ask is not None and bid > 0 and ask > 0:
        return float((bid + ask) / 2.0)
    if bid is not None and bid > 0:
        return float(bid)
    if ask is not None and ask > 0:
        return float(ask)

    last_value = _parse_numeric(strike_match.get(f"{target_key}_Last"))
    if last_value is not None and last_value > 0:
        return float(last_value)
    raise HTTPException(status_code=404, detail="No valid Nasdaq option price fields")


def _parse_numeric(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("$", "")
    if not text or text in {"--", "N/A", "n/a", "-"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


assets_dir = FRONTEND_DIST / "assets"
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


@app.get("/{full_path:path}")
def spa_fallback(full_path: str):
    if full_path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    index_html = FRONTEND_DIST / "index.html"
    if index_html.exists():
        return FileResponse(index_html)
    return JSONResponse(
        status_code=503,
        content={"detail": "Frontend build not found. Run npm run build in frontend."},
    )
