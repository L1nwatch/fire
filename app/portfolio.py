"""Book completed fills against the current Fire portfolio."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator

from .db import advance_portfolio_revision, check_portfolio_revision, decimal_text, portfolio_values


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

    account_id: Identifier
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

    def canonical_fill(self) -> dict[str, str]:
        # The execution is independent of retries, previews and newer versions.
        return {
            "account_id": self.account_id, "symbol": self.symbol, "side": self.side,
            "quantity": decimal_text(self.quantity), "average_price": decimal_text(self.average_price),
            "net_amount": decimal_text(self.net_amount), "currency": self.currency,
            "filled_at": self.filled_at, "source": self.source,
        }


def _resolve_items(conn: sqlite3.Connection, trade: PortfolioTrade) -> tuple[sqlite3.Row, sqlite3.Row]:
    rows = [
        row for row in conn.execute(
            """SELECT i.* FROM portfolio_items i JOIN portfolio_snapshots s ON i.snapshot_id = s.id
               WHERE s.date = 'CURRENT' AND upper(trim(i.currency)) = ?""", (trade.currency,),
        )
        if (row["account"] or "").strip() == trade.account_id
    ]
    # Match only explicit fields. In particular, do not use the UI's display
    # aliases, substring matches, or type inference from a position's name.
    positions = [
        row for row in rows
        if row["symbol"].strip().upper() == trade.symbol and row["item_type"].lower() != "cash"
    ]
    cash = [row for row in rows if row["item_type"].lower() == "cash"]
    if len(positions) != 1:
        raise ValueError("Expected exactly one CURRENT holding for this account, symbol and currency")
    if positions[0]["item_type"].lower() not in {"stock", "etf"}:
        raise ValueError("Only existing Stock and ETF positions are supported")
    if len(cash) != 1:
        raise ValueError("Expected exactly one CURRENT Cash row for this account and currency")
    if any(row["category"].lower() == "liability" for row in (positions[0], cash[0])):
        raise ValueError("Cannot trade a liability")
    return positions[0], cash[0]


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
        position, cash = _resolve_items(conn, trade)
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
            "holding_id": position["id"], "cash_id": cash["id"], "fill": fill,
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
