"""Book completed fills against the current Fire portfolio."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator

from .db import (
    advance_portfolio_revision, check_portfolio_revision, decimal_text,
    portfolio_account, portfolio_name_parts, portfolio_values,
)


Identifier = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)]
TradeAmount = Annotated[Decimal, Field(gt=0, max_digits=24, decimal_places=12, allow_inf_nan=False)]
FilledAt = Annotated[str, Field(
    strict=True, pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$",
    description="RFC 3339 execution time with UTC offset",
)]
Revision = Annotated[str, Field(strict=True, pattern=r"^r[0-9]+$", max_length=32)]
Currency = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z]{3}$")]


class PortfolioTrade(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: Identifier | None = None
    symbol: Identifier
    side: Literal["BUY", "SELL"]
    quantity: TradeAmount
    average_price: TradeAmount
    net_amount: TradeAmount
    currency: Currency
    filled_at: FilledAt
    source: Identifier
    idempotency_key: Identifier
    expected_revision: Revision
    dry_run: StrictBool = True

    @field_validator("symbol", "currency")
    @classmethod
    def uppercase(cls, value: str) -> str:
        return value.upper()

    @field_validator("filled_at")
    @classmethod
    def execution_time(cls, value: str) -> str:
        return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()

    def canonical_fill(self) -> dict[str, str | None]:
        # The execution is independent of retries, previews and newer versions.
        return {
            "account_id": self.account_id, "symbol": self.symbol, "side": self.side,
            "quantity": decimal_text(self.quantity), "average_price": decimal_text(self.average_price),
            "net_amount": decimal_text(self.net_amount), "currency": self.currency,
            "filled_at": self.filled_at, "source": self.source,
        }


def _matches_security(row: sqlite3.Row, symbol: str) -> bool:
    if row["item_type"].lower() == "cash":
        return False
    ticker = row["symbol"].strip().upper()
    if ticker == symbol:
        return True
    # Accept the complete Fire name, including the broker and account. A
    # descriptive label cannot redirect a trade to a different ticker.
    parts = portfolio_name_parts(row)
    return bool(
        parts and row["name"].strip().upper() == symbol
        and (not ticker or parts[1] in {ticker, ticker.rpartition(".")[0]})
    )


def _resolve_items(conn: sqlite3.Connection, trade: PortfolioTrade) -> tuple[sqlite3.Row, sqlite3.Row, str]:
    rows = conn.execute(
        """SELECT i.* FROM portfolio_items i JOIN portfolio_snapshots s ON i.snapshot_id = s.id
           WHERE s.date = 'CURRENT' AND upper(trim(i.currency)) = ?""", (trade.currency,),
    ).fetchall()
    broker = {"wealthsimple": "WS", "ws": "WS", "ibkr": "IBKR", "interactive brokers": "IBKR"}.get(
        trade.source.casefold()
    )
    positions = []
    for row in rows:
        if not _matches_security(row, trade.symbol):
            continue
        account = portfolio_account(row)
        if trade.account_id is not None and account != trade.account_id:
            continue
        prefix = (account or "").split("-", 1)[0].upper()
        if broker and prefix in {"WS", "IBKR"} and prefix != broker:
            continue
        positions.append((row, account))
    if len(positions) != 1:
        raise ValueError("Expected exactly one CURRENT holding. Use the full Fire name or exact account_id.")
    position, account = positions[0]
    if not account:
        raise ValueError("Missing or conflicting account. Check the Fire holding name and account.")
    if position["item_type"].lower() not in {"stock", "etf"}:
        raise ValueError("Only existing Stock and ETF positions are supported")
    # Never use the availability of cash to choose between securities.
    cash = [row for row in rows if row["item_type"].lower() == "cash" and portfolio_account(row) == account]
    if len(cash) != 1:
        raise ValueError(f"Expected exactly one CURRENT {trade.currency} Cash row for {account}")
    if any(row["category"].lower() == "liability" for row in (position, cash[0])):
        raise ValueError("Cannot trade a liability")
    return position, cash[0], account


def _balances(shares: Decimal, total: Decimal, cash: Decimal) -> dict[str, str]:
    # Keep guard digits in the stored total. The per-unit value is for display
    # and never feeds back into the calculation of the next fill.
    with localcontext(prec=28):
        average = total / shares if shares else Decimal(0)
    return {
        "shares": decimal_text(shares), "total_cost": decimal_text(total),
        "average_cost": decimal_text(average), "cash_balance": decimal_text(cash),
    }


def record_portfolio_trade(
    conn: sqlite3.Connection, trade: PortfolioTrade, *, actor: str,
) -> dict[str, Any]:
    """Serialize deduplication, revision check, balances and receipt in one transaction."""
    with conn, localcontext(prec=60):
        conn.execute("BEGIN" if trade.dry_run else "BEGIN IMMEDIATE")
        fill = trade.canonical_fill()
        prior = conn.execute(
            "SELECT request_json, result_json FROM portfolio_trades WHERE idempotency_key = ?",
            (trade.idempotency_key,),
        ).fetchone()
        if prior:
            if json.loads(prior["request_json"]) != fill:
                raise ValueError("idempotency_key already used for a different fill")
            return {**json.loads(prior["result_json"]), "replayed": True, "dry_run": trade.dry_run}

        check_portfolio_revision(conn, trade.expected_revision)
        position, cash, account = _resolve_items(conn, trade)
        shares, total, _ = portfolio_values(position)
        balance = portfolio_values(cash)[2]
        price = Decimal(str(position["unit_price"]))
        if not all(n.is_finite() and n >= 0 for n in (shares, total, balance, price)) or (not shares and total):
            raise ValueError("Invalid existing portfolio balances")
        before = _balances(shares, total, balance)
        if trade.side == "BUY":
            if trade.net_amount > balance:
                raise ValueError("Insufficient cash")
            shares += trade.quantity
            total += trade.net_amount
            balance -= trade.net_amount
        else:
            if trade.quantity > shares:
                raise ValueError("Insufficient shares")
            remaining = shares - trade.quantity
            total = total * remaining / shares
            shares = remaining
            balance += trade.net_amount

        after = _balances(shares, total, balance)
        if trade.side == "SELL" and shares:
            after["average_cost"] = before["average_cost"]
        result = {
            "dry_run": trade.dry_run, "replayed": False, "trade_id": None,
            "previous_revision": trade.expected_revision, "revision": trade.expected_revision,
            "holding_id": position["id"], "cash_id": cash["id"],
            "holding_name": position["name"], "cash_name": cash["name"],
            "fill": {**fill, "account_id": account, "symbol": position["symbol"].strip().upper() or trade.symbol},
            "market_price": decimal_text(price), "before": before, "after": after,
        }
        if trade.dry_run:
            return result

        value = price * shares
        conn.execute(
            """UPDATE portfolio_items SET shares = ?, shares_exact = ?, cost_basis = ?, total_cost = ?,
               amount = ?, amount_exact = ? WHERE id = ?""",
            (float(shares), after["shares"], float(after["average_cost"]), after["total_cost"],
             float(value), decimal_text(value), position["id"]),
        )
        conn.execute(
            """UPDATE portfolio_items SET amount = ?, amount_exact = ?, cost_basis = ?, total_cost = ?
               WHERE id = ?""",
            (float(balance), after["cash_balance"], float(balance), after["cash_balance"], cash["id"]),
        )
        result.update(trade_id=str(uuid4()), revision=advance_portfolio_revision(conn))
        conn.execute(
            """INSERT INTO portfolio_trades (trade_id, idempotency_key, actor, request_json, result_json)
               VALUES (?, ?, ?, ?, ?)""",
            (result["trade_id"], trade.idempotency_key, actor, json.dumps(fill), json.dumps(result)),
        )
        return result
