from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
DB_PATH = Path(os.getenv("FIRE_DATABASE_PATH", DATA_DIR / "fire.sqlite3"))
PASSIVE_INCOME_TOKENS = (
    "interest",
    "dividend",
    "passive",
    "rent",
    "利息",
    "分红",
    "被动",
    "租金",
    "余额宝",
    "招商银行理财",
    "理财",
    "ws-cash",
    "ws-tfsa",
    "ws-rrsp",
    "ws-etf",
    "ibkr",
)
LEDGER_EXPENSE_CATEGORIES = ("food", "transport", "shopping", "insurance", "telecom", "utilities", "event", "rent")


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS financial_months (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'CAD',
            passive_income REAL NOT NULL DEFAULT 0,
            conclusion TEXT NOT NULL DEFAULT '',
            source_workbook TEXT NOT NULL DEFAULT '',
            source_sheet TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS money_items (
            id TEXT PRIMARY KEY,
            month_id TEXT NOT NULL REFERENCES financial_months(id) ON DELETE CASCADE,
            section TEXT NOT NULL CHECK (section IN ('income', 'expense', 'asset', 'liability')),
            name TEXT NOT NULL,
            amount REAL NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'CAD',
            category TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS daily_ledger (
            id TEXT PRIMARY KEY,
            date TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            amount REAL NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'CNY',
            income REAL NOT NULL DEFAULT 0,
            expense REAL NOT NULL DEFAULT 0,
            food REAL NOT NULL DEFAULT 0,
            transport REAL NOT NULL DEFAULT 0,
            shopping REAL NOT NULL DEFAULT 0,
            insurance REAL NOT NULL DEFAULT 0,
            telecom REAL NOT NULL DEFAULT 0,
            utilities REAL NOT NULL DEFAULT 0,
            event REAL NOT NULL DEFAULT 0,
            rent REAL NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            source_workbook TEXT NOT NULL DEFAULT '',
            source_sheet TEXT NOT NULL DEFAULT '',
            source_row INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS forecast_entries (
            id TEXT PRIMARY KEY,
            event TEXT NOT NULL DEFAULT '',
            year INTEGER NOT NULL DEFAULT 0,
            period TEXT NOT NULL DEFAULT '',
            months REAL NOT NULL DEFAULT 0,
            tuition REAL NOT NULL DEFAULT 0,
            rent REAL NOT NULL DEFAULT 0,
            utilities REAL NOT NULL DEFAULT 0,
            food REAL NOT NULL DEFAULT 0,
            phone REAL NOT NULL DEFAULT 0,
            other REAL NOT NULL DEFAULT 0,
            income REAL NOT NULL DEFAULT 0,
            comment TEXT NOT NULL DEFAULT '',
            source_workbook TEXT NOT NULL DEFAULT '',
            source_sheet TEXT NOT NULL DEFAULT '',
            source_row INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS raw_sheet_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workbook TEXT NOT NULL,
            sheet TEXT NOT NULL,
            row_index INTEGER NOT NULL,
            cells_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS investment_snapshots (
            id TEXT PRIMARY KEY,
            date TEXT NOT NULL UNIQUE,
            currency TEXT NOT NULL DEFAULT 'CAD',
            notes TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS investment_items (
            id TEXT PRIMARY KEY,
            snapshot_id TEXT NOT NULL REFERENCES investment_snapshots(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '',
            item_type TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            shares REAL NOT NULL DEFAULT 0,
            unit_price REAL NOT NULL DEFAULT 0,
            cost_basis REAL NOT NULL DEFAULT 0,
            amount REAL NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'CAD',
            notes TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS portfolio_snapshots (
            id TEXT PRIMARY KEY,
            date TEXT NOT NULL UNIQUE,
            currency TEXT NOT NULL DEFAULT 'CAD',
            notes TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS portfolio_items (
            id TEXT PRIMARY KEY,
            snapshot_id TEXT NOT NULL REFERENCES portfolio_snapshots(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '',
            item_type TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            shares REAL NOT NULL DEFAULT 0,
            unit_price REAL NOT NULL DEFAULT 0,
            cost_basis REAL NOT NULL DEFAULT 0,
            amount REAL NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'CAD',
            notes TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS portfolio_version (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            revision INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO portfolio_version VALUES (1, 0);

        CREATE TABLE IF NOT EXISTS portfolio_trades (
            trade_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            actor TEXT NOT NULL,
            request_json TEXT NOT NULL,
            result_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS market_sentiment_series (
            series_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            label TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS market_sentiment_points (
            series_key TEXT NOT NULL REFERENCES market_sentiment_series(series_key) ON DELETE CASCADE,
            date TEXT NOT NULL,
            value REAL NOT NULL,
            PRIMARY KEY (series_key, date)
        );
        """
    )
    investment_item_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(investment_items)").fetchall()
    }
    if "currency" not in investment_item_columns:
        conn.execute("ALTER TABLE investment_items ADD COLUMN currency TEXT NOT NULL DEFAULT 'CAD'")
        conn.execute(
            """
            UPDATE investment_items
            SET currency = (
                SELECT investment_snapshots.currency
                FROM investment_snapshots
                WHERE investment_snapshots.id = investment_items.snapshot_id
            )
            WHERE EXISTS (
                SELECT 1
                FROM investment_snapshots
                WHERE investment_snapshots.id = investment_items.snapshot_id
            )
            """
        )
    if "item_type" not in investment_item_columns:
        conn.execute("ALTER TABLE investment_items ADD COLUMN item_type TEXT NOT NULL DEFAULT ''")
    if "symbol" not in investment_item_columns:
        conn.execute("ALTER TABLE investment_items ADD COLUMN symbol TEXT NOT NULL DEFAULT ''")
    if "shares" not in investment_item_columns:
        conn.execute("ALTER TABLE investment_items ADD COLUMN shares REAL NOT NULL DEFAULT 0")
    if "unit_price" not in investment_item_columns:
        conn.execute("ALTER TABLE investment_items ADD COLUMN unit_price REAL NOT NULL DEFAULT 0")
    if "cost_basis" not in investment_item_columns:
        conn.execute("ALTER TABLE investment_items ADD COLUMN cost_basis REAL NOT NULL DEFAULT 0")
        conn.execute(
            """
            UPDATE investment_items
            SET cost_basis = unit_price
            WHERE abs(cost_basis) <= 1e-9 AND abs(unit_price) > 1e-9
            """
        )
    portfolio_item_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(portfolio_items)").fetchall()
    }
    # Nullable for legacy rows. Derive their initial values once from the stored
    # numbers, without rewriting historical snapshots or rounding to cents.
    for column in ("shares_exact", "total_cost", "amount_exact"):
        if column not in portfolio_item_columns:
            conn.execute(f"ALTER TABLE portfolio_items ADD COLUMN {column} TEXT")
    if "account" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN account TEXT NOT NULL DEFAULT ''")
    if "currency" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN currency TEXT NOT NULL DEFAULT 'CAD'")
        conn.execute(
            """
            UPDATE portfolio_items
            SET currency = (
                SELECT portfolio_snapshots.currency
                FROM portfolio_snapshots
                WHERE portfolio_snapshots.id = portfolio_items.snapshot_id
            )
            WHERE EXISTS (
                SELECT 1
                FROM portfolio_snapshots
                WHERE portfolio_snapshots.id = portfolio_items.snapshot_id
            )
            """
        )
    if "item_type" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN item_type TEXT NOT NULL DEFAULT ''")
    if "symbol" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN symbol TEXT NOT NULL DEFAULT ''")
    if "shares" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN shares REAL NOT NULL DEFAULT 0")
    if "unit_price" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN unit_price REAL NOT NULL DEFAULT 0")
    if "cost_basis" not in portfolio_item_columns:
        conn.execute("ALTER TABLE portfolio_items ADD COLUMN cost_basis REAL NOT NULL DEFAULT 0")
        conn.execute(
            """
            UPDATE portfolio_items
            SET cost_basis = unit_price
            WHERE abs(cost_basis) <= 1e-9 AND abs(unit_price) > 1e-9
            """
        )
    conn.execute(
        """
        UPDATE investment_items
        SET amount = shares * unit_price * 100
        WHERE lower(item_type) = 'option'
          AND abs(shares) > 1e-9
          AND abs(unit_price) > 1e-9
          AND abs(amount - (shares * unit_price)) <= 1e-6
        """
    )
    conn.execute(
        """
        UPDATE portfolio_items
        SET amount = shares * unit_price * 100
        WHERE lower(item_type) = 'option' AND amount_exact IS NULL
          AND snapshot_id IN (SELECT id FROM portfolio_snapshots WHERE date = 'CURRENT')
          AND abs(shares) > 1e-9
          AND abs(unit_price) > 1e-9
          AND abs(amount - (shares * unit_price)) <= 1e-6
        """
    )
    money_item_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(money_items)").fetchall()
    }
    if "currency" not in money_item_columns:
        conn.execute("ALTER TABLE money_items ADD COLUMN currency TEXT NOT NULL DEFAULT 'CAD'")
        conn.execute(
            """
            UPDATE money_items
            SET currency = (
                SELECT financial_months.currency
                FROM financial_months
                WHERE financial_months.id = money_items.month_id
            )
            WHERE EXISTS (
                SELECT 1
                FROM financial_months
                WHERE financial_months.id = money_items.month_id
            )
            """
        )
    if "category" not in money_item_columns:
        conn.execute("ALTER TABLE money_items ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            UPDATE money_items
            SET category = CASE
                WHEN section <> 'income' THEN ''
                WHEN lower(name) LIKE '%interest%'
                  OR lower(name) LIKE '%dividend%'
                  OR lower(name) LIKE '%passive%'
                  OR lower(name) LIKE '%rent%'
                  OR name LIKE '%利息%'
                  OR name LIKE '%分红%'
                  OR name LIKE '%被动%'
                  OR name LIKE '%租金%'
                THEN 'Passive'
                ELSE 'Active'
            END
            """
        )
    daily_ledger_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(daily_ledger)").fetchall()
    }
    if "category" not in daily_ledger_columns:
        conn.execute("ALTER TABLE daily_ledger ADD COLUMN category TEXT NOT NULL DEFAULT ''")
    if "amount" not in daily_ledger_columns:
        conn.execute("ALTER TABLE daily_ledger ADD COLUMN amount REAL NOT NULL DEFAULT 0")
    if "currency" not in daily_ledger_columns:
        conn.execute("ALTER TABLE daily_ledger ADD COLUMN currency TEXT NOT NULL DEFAULT 'CNY'")
    conn.executescript(
        """
        UPDATE daily_ledger
        SET
            amount = CASE
                WHEN lower(trim(category)) = 'income' THEN abs(amount)
                WHEN trim(category) <> '' THEN -abs(amount)
                ELSE amount
            END,
            income = abs(income),
            expense = -abs(expense),
            food = -abs(food),
            transport = -abs(transport),
            shopping = -abs(shopping),
            insurance = -abs(insurance),
            telecom = -abs(telecom),
            utilities = -abs(utilities),
            event = -abs(event),
            rent = -abs(rent)
        """
    )
    conn.commit()


def load_finance_state(conn: sqlite3.Connection) -> dict[str, Any]:
    months = []
    month_rows = conn.execute("SELECT * FROM financial_months ORDER BY label DESC").fetchall()
    existing_month_labels: set[str] = set()
    for month in month_rows:
        existing_month_labels.add(month["label"])
        items = conn.execute(
            "SELECT * FROM money_items WHERE month_id = ? ORDER BY section, position, name",
            (month["id"],),
        ).fetchall()
        grouped = {"income": [], "expenses": [], "assets": [], "liabilities": []}
        for item in items:
            key = {
                "income": "income",
                "expense": "expenses",
                "asset": "assets",
                "liability": "liabilities",
            }[item["section"]]
            grouped[key].append(
                {
                    "id": item["id"],
                    "name": item["name"],
                    "amount": item["amount"],
                    "currency": item["currency"] or month["currency"],
                    "category": (
                        item["category"]
                        if item["section"] == "income" and item["category"] in {"Active", "Passive"}
                        else infer_income_category(item["name"])
                    )
                    if item["section"] == "income"
                    else "",
                    "notes": item["notes"],
                }
            )
        months.append(
            {
                "id": month["id"],
                "label": month["label"],
                "currency": month["currency"],
                "passiveIncome": month["passive_income"],
                "conclusion": month["conclusion"],
                **grouped,
            }
        )

    ledger_rows = conn.execute("SELECT * FROM daily_ledger ORDER BY date DESC, source_row DESC").fetchall()
    ledger_month_currencies: dict[str, str] = {}
    for row in ledger_rows:
        month_label = ledger_month_label(row["date"])
        if not month_label or month_label in existing_month_labels or month_label in ledger_month_currencies:
            continue
        ledger_month_currencies[month_label] = normalize_currency(row["currency"], "CNY")

    for month_label in sorted(ledger_month_currencies.keys(), reverse=True):
        months.append(
            {
                "id": f"ledger-month-{month_label}",
                "label": month_label,
                "currency": ledger_month_currencies[month_label],
                "passiveIncome": 0,
                "conclusion": "Auto-generated from daily ledger.",
                "income": [],
                "expenses": [],
                "assets": [],
                "liabilities": [],
            }
        )

    months.sort(key=lambda month: month["label"], reverse=True)
    legacy_generated_bases_with_detailed_expense: set[str] = set()
    for row in ledger_rows:
        parsed = parse_legacy_generated_ledger_id(row["id"])
        category = normalize_ledger_category(row["category"])
        if not parsed or category not in LEDGER_EXPENSE_CATEGORIES:
            continue
        base_id, parsed_category = parsed
        if parsed_category == category:
            legacy_generated_bases_with_detailed_expense.add(base_id)

    ledger: list[dict[str, Any]] = []
    for row in ledger_rows:
        category = normalize_ledger_category(row["category"])
        if category:
            parsed = parse_legacy_generated_ledger_id(row["id"])
            if category == "expense" and parsed:
                base_id, parsed_category = parsed
                if (
                    parsed_category == "expense"
                    and base_id in legacy_generated_bases_with_detailed_expense
                ):
                    continue
            amount = float(row["amount"] or 0)
            if amount == 0:
                amount = ledger_event_amount_for_category(row, category)
            amount = normalize_ledger_amount(category, amount)
            ledger.append(
                {
                    "id": row["id"],
                    "date": row["date"],
                    "category": category.title(),
                    "amount": amount,
                    "currency": normalize_currency(row["currency"], "CNY"),
                    "notes": row["notes"],
                }
            )
            continue

        ledger.extend(expand_legacy_ledger_events(row))

    forecast = [
        {
            "id": row["id"],
            "event": row["event"],
            "year": row["year"],
            "period": row["period"],
            "months": row["months"],
            "tuition": row["tuition"],
            "rent": row["rent"],
            "utilities": row["utilities"],
            "food": row["food"],
            "phone": row["phone"],
            "other": row["other"],
            "income": row["income"],
            "comment": row["comment"],
        }
        for row in conn.execute("SELECT * FROM forecast_entries ORDER BY year, source_row").fetchall()
    ]

    return {"months": months, "ledger": ledger, "forecast": forecast}


def save_finance_state(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    conn.execute("DELETE FROM money_items")
    conn.execute("DELETE FROM financial_months")
    conn.execute("DELETE FROM daily_ledger")
    conn.execute("DELETE FROM forecast_entries")

    for month in state.get("months", []):
        conn.execute(
            """
            INSERT INTO financial_months
              (id, label, currency, passive_income, conclusion)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                month["id"],
                month["label"],
                month.get("currency", "CAD"),
                float(month.get("passiveIncome") or 0),
                month.get("conclusion", ""),
            ),
        )
        for section, key in [
            ("income", "income"),
            ("expense", "expenses"),
            ("asset", "assets"),
            ("liability", "liabilities"),
        ]:
            for position, item in enumerate(month.get(key, [])):
                conn.execute(
                    """
                    INSERT INTO money_items
                      (id, month_id, section, name, amount, currency, category, notes, position)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        month["id"],
                        section,
                        item.get("name", ""),
                        float(item.get("amount") or 0),
                        item.get("currency", month.get("currency", "CAD")),
                        ("Passive" if item.get("category") == "Passive" else infer_income_category(item.get("name", "")))
                        if section == "income"
                        else "",
                        item.get("notes", ""),
                        position,
                    ),
                )

    for row in state.get("ledger", []):
        date_value = row.get("date", "")
        if isinstance(date_value, dict):
            date_value = str(date_value.get("date", ""))
        else:
            date_value = str(date_value or "")
        category_value = row.get("category")
        if isinstance(category_value, dict):
            category_value = category_value.get("label") or category_value.get("value") or ""
        category = normalize_ledger_category(str(category_value))
        currency_value = row.get("currency", "CNY")
        if isinstance(currency_value, dict):
            currency_value = currency_value.get("label") or currency_value.get("value") or ""
        currency = normalize_currency(str(currency_value), "CNY")
        amount = normalize_ledger_amount(category, float(row.get("amount") or 0))
        income = amount if category == "income" else 0.0
        expense = amount if category != "income" else 0.0
        conn.execute(
            """
            INSERT INTO daily_ledger
              (id, date, category, amount, currency, income, expense, food, transport, shopping, insurance, telecom, utilities, event, rent, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                date_value,
                category.title() if category else "",
                amount,
                currency,
                income,
                expense,
                amount if category == "food" else 0,
                amount if category == "transport" else 0,
                amount if category == "shopping" else 0,
                amount if category == "insurance" else 0,
                amount if category == "telecom" else 0,
                amount if category == "utilities" else 0,
                amount if category == "event" else 0,
                amount if category == "rent" else 0,
                row.get("notes", ""),
            ),
        )

    for row in state.get("forecast", []):
        conn.execute(
            """
            INSERT INTO forecast_entries
              (id, event, year, period, months, tuition, rent, utilities, food, phone, other, income, comment)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                row.get("event", ""),
                int(row.get("year") or 0),
                row.get("period", ""),
                float(row.get("months") or 0),
                float(row.get("tuition") or 0),
                float(row.get("rent") or 0),
                float(row.get("utilities") or 0),
                float(row.get("food") or 0),
                float(row.get("phone") or 0),
                float(row.get("other") or 0),
                float(row.get("income") or 0),
                row.get("comment", ""),
            ),
        )
    conn.commit()


def insert_raw_row(conn: sqlite3.Connection, workbook: str, sheet: str, row_index: int, cells: list[Any]) -> None:
    conn.execute(
        "INSERT INTO raw_sheet_rows (workbook, sheet, row_index, cells_json) VALUES (?, ?, ?, ?)",
        (workbook, sheet, row_index, json.dumps(cells, ensure_ascii=False)),
    )


def infer_income_category(name: str) -> str:
    lower_name = (name or "").lower()
    if any(token in lower_name for token in PASSIVE_INCOME_TOKENS):
        return "Passive"
    return "Active"


def normalize_ledger_category(category: str | None) -> str:
    value = (category or "").strip().lower()
    if value == "income":
        return value
    if value in {"expense", "expense-other", "expense other"}:
        return "expense-other"
    if value in LEDGER_EXPENSE_CATEGORIES:
        return value
    return ""


def normalize_ledger_amount(category: str | None, amount: float) -> float:
    value = abs(float(amount or 0))
    return value if normalize_ledger_category(category) == "income" else -value


def ledger_month_label(date_text: str | None) -> str:
    value = (date_text or "").strip()
    if len(value) < 7:
        return ""
    month_label = value[:7]
    if len(month_label) == 7 and month_label[4] == "-":
        return month_label
    return ""


def normalize_currency(currency: str | None, fallback: str = "CNY") -> str:
    value = (currency or "").strip().upper()
    if value in {"CNY", "CAD", "USD", "EUR"}:
        return value
    return fallback


def normalize_investment_type(item_type: str | None, name: str | None = "") -> str:
    value = (item_type or "").strip().lower()
    if value in {"cash", "stock", "etf", "option", "bond", "crypto", "fund", "other"}:
        return value.upper() if value == "etf" else value.title()
    if value in {"credit card", "credit-card", "card"}:
        return "Credit Card"
    if value in {"loan", "debt", "liability"}:
        return "Loan"

    name_value = (name or "").strip().lower()
    if any(token in name_value for token in ("credit card", "card bill", "debit bill")):
        return "Credit Card"
    if any(token in name_value for token in ("loan", "debt", "liability")):
        return "Loan"
    if any(token in name_value for token in ("cash", "bank", "savings", "wallet")):
        return "Cash"
    if any(token in name_value for token in ("etf", "index")):
        return "ETF"
    if any(token in name_value for token in ("option", "call", "put")):
        return "Option"
    if any(token in name_value for token in ("bond", "treasury")):
        return "Bond"
    if any(token in name_value for token in ("crypto", "btc", "eth")):
        return "Crypto"
    if any(token in name_value for token in ("fund", "mutual")):
        return "Fund"
    if any(token in name_value for token in ("stock", "equity", "share")):
        return "Stock"
    return "Other"


def normalize_investment_category(category: str | None) -> str:
    value = (category or "").strip()
    lower_value = value.lower()
    if lower_value in {"liability", "debt", "debit", "credit card"}:
        return "Liability"
    if value in {"Locked", "Retirement", "Housing Fund", "Insurance", "Deposit"}:
        return "Locked"
    return "Available"


def normalize_investment_amount(category: str | None, amount: float) -> float:
    value = abs(float(amount or 0))
    return -value if normalize_investment_category(category) == "Liability" else value


def is_share_based_type(item_type: str | None) -> bool:
    value = normalize_investment_type(item_type)
    return value in {"Stock", "ETF", "Option", "Crypto", "Bond", "Fund"}


def investment_contract_multiplier(item_type: str | None) -> float:
    value = normalize_investment_type(item_type)
    if value == "Option":
        return 100.0
    return 1.0


def parse_legacy_generated_ledger_id(entry_id: str | None) -> tuple[str, str] | None:
    value = (entry_id or "").strip()
    parts = value.rsplit(":", 2)
    if len(parts) != 3:
        return None
    base_id, category, index = parts
    if not base_id or not index.isdigit():
        return None
    parsed_category = normalize_ledger_category(category)
    if not parsed_category:
        return None
    return base_id, parsed_category


def ledger_event_amount_for_category(row: sqlite3.Row, category: str) -> float:
    if category == "income":
        return normalize_ledger_amount(category, float(row["income"] or 0))
    if category == "expense":
        return normalize_ledger_amount(category, float(row["expense"] or 0))
    if category in LEDGER_EXPENSE_CATEGORIES:
        return normalize_ledger_amount(category, float(row[category] or 0))
    return 0.0


def expand_legacy_ledger_events(row: sqlite3.Row) -> list[dict[str, Any]]:
    events: list[tuple[str, float]] = []
    income_amount = normalize_ledger_amount("income", float(row["income"] or 0))
    if abs(income_amount) > 1e-9:
        events.append(("income", income_amount))

    detailed_expense_sum = 0.0
    for category in LEDGER_EXPENSE_CATEGORIES:
        amount = normalize_ledger_amount(category, float(row[category] or 0))
        if abs(amount) > 1e-9:
            events.append((category, amount))
            detailed_expense_sum += amount

    expense_amount = normalize_ledger_amount("expense", float(row["expense"] or 0))
    if abs(detailed_expense_sum) <= 1e-9 and abs(expense_amount) > 1e-9:
        events.append(("expense", expense_amount))

    if not events:
        return []

    if len(events) == 1:
        category, amount = events[0]
        return [
            {
                "id": row["id"],
                "date": row["date"],
                "category": category.title(),
                "amount": amount,
                "currency": normalize_currency(row["currency"], "CNY"),
                "notes": row["notes"],
            }
        ]

    return [
        {
            "id": f'{row["id"]}:{category}:{index}',
            "date": row["date"],
            "category": category.title(),
            "amount": amount,
            "currency": normalize_currency(row["currency"], "CNY"),
            "notes": row["notes"],
        }
        for index, (category, amount) in enumerate(events, start=1)
    ]


def load_investment_state(conn: sqlite3.Connection) -> dict[str, Any]:
    return _load_snapshot_state(conn, "investment_snapshots", "investment_items")


def save_investment_state(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    with conn:
        conn.execute("DELETE FROM investment_items")
        conn.execute("DELETE FROM investment_snapshots")
        _insert_snapshots(conn, state["snapshots"], "investment_snapshots", "investment_items")


class PortfolioConflict(ValueError):
    def __init__(self, revision: str):
        self.revision = revision
        super().__init__(f"Portfolio revision conflict (current {revision}). Reload before saving.")


def portfolio_revision(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT revision FROM portfolio_version WHERE id = 1").fetchone()
    return f"r{row[0]}"


def check_portfolio_revision(conn: sqlite3.Connection, expected: str | None) -> None:
    current = portfolio_revision(conn)
    if expected != current:
        raise PortfolioConflict(current)


def advance_portfolio_revision(conn: sqlite3.Connection) -> str:
    conn.execute("UPDATE portfolio_version SET revision = revision + 1 WHERE id = 1")
    return portfolio_revision(conn)


def decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def portfolio_values(row: sqlite3.Row) -> tuple[Decimal, Decimal, Decimal]:
    """Exact quantity, total cost and amount. REAL columns are display mirrors."""
    shares = Decimal(row["shares_exact"] or str(row["shares"]))
    amount = Decimal(row["amount_exact"] or str(row["amount"]))
    if row["total_cost"] is not None:
        total = Decimal(row["total_cost"])
    elif is_share_based_type(row["item_type"]):
        with localcontext(prec=60):
            total = shares * Decimal(str(row["cost_basis"])) * int(investment_contract_multiplier(row["item_type"]))
    else:
        total = amount if row["item_type"].lower() == "cash" else Decimal(str(row["cost_basis"]))
    return shares, total, amount


def portfolio_name_parts(row: sqlite3.Row) -> tuple[str, str] | None:
    """Split ACCOUNT-ASSET or BROKER-ACCOUNT-ASSET without changing stored names."""
    name = row["name"].strip().upper()
    if not re.fullmatch(r"(?:[A-Z0-9_]+-)+[A-Z0-9_]+(?:[.][A-Z0-9_]+)*", name):
        return None
    account, _, asset = name.rpartition("-")
    kind = row["item_type"].lower()
    if kind == "cash":
        return (account, asset) if asset == "CASH" else None
    if kind not in {"stock", "etf"}:
        return None
    # Fire names often omit the exchange (VFV vs VFV.TO). Match the longest
    # ticker first so that e.g. KILO-B stays together as a single asset.
    ticker = row["symbol"].strip().upper()
    for suffix in (ticker, ticker.rpartition(".")[0]):
        if name == suffix:
            return None
        if suffix and name.endswith("-" + suffix):
            return name[:-(len(suffix) + 1)], suffix
    return account, asset


def portfolio_account(row: sqlite3.Row) -> str | None:
    explicit = (row["account"] or "").strip()
    parts = portfolio_name_parts(row)
    named = parts[0] if parts else None
    if named and explicit and explicit.upper() != named:
        return None
    return named or explicit or None


def _portfolio_fields(row: sqlite3.Row) -> dict[str, Any]:
    shares, total, amount = portfolio_values(row)
    account = (row["account"] or "").strip()
    return {
        "holding_id": row["id"],
        "account": account,
        # Keep account raw so that saving a quote does not freeze a derived ID.
        "account_id": portfolio_account(row),
        "sharesExact": decimal_text(shares),
        "totalCost": decimal_text(total),
        "amountExact": decimal_text(amount),
    }


def load_portfolio_state(conn: sqlite3.Connection) -> dict[str, Any]:
    # Pin the version and all snapshot/item reads to the same SQLite snapshot.
    with conn:
        conn.execute("BEGIN")
        revision = portfolio_revision(conn)
        state = _load_snapshot_state(conn, "portfolio_snapshots", "portfolio_items")
        return {"revision": revision, **state}


def save_portfolio_state(conn: sqlite3.Connection, state: dict[str, Any]) -> str:
    """Replace CURRENT under the same lock as trades. Never replace dated history."""
    with conn, localcontext(prec=60):
        conn.execute("BEGIN IMMEDIATE")
        check_portfolio_revision(conn, state.get("revision"))
        snapshots = state.get("snapshots")
        if not isinstance(snapshots, list) or not all(isinstance(s, dict) for s in snapshots):
            raise ValueError("Expected portfolio snapshots")
        current = [s for s in snapshots if s.get("date") == "CURRENT"]
        if len(current) != 1 or not isinstance(current[0].get("items"), list):
            raise ValueError("Expected one CURRENT snapshot with items")
        snapshot = current[0]
        for entity in (snapshot, *snapshot["items"]):
            if not isinstance(entity, dict) or not isinstance(entity.get("id"), str) or not entity["id"].strip():
                raise ValueError("Snapshot and item IDs are required")
        old = conn.execute("SELECT id FROM portfolio_snapshots WHERE date = 'CURRENT'").fetchone()
        previous = {}
        if old:
            if snapshot["id"] != old["id"]:
                raise ValueError("CURRENT snapshot id cannot change")
            previous = {row["id"]: row for row in conn.execute(
                "SELECT * FROM portfolio_items WHERE snapshot_id = ?", (old["id"],)
            )}
            conn.execute("DELETE FROM portfolio_items WHERE snapshot_id = ?", (old["id"],))
            conn.execute("DELETE FROM portfolio_snapshots WHERE id = ?", (old["id"],))
        _insert_snapshots(conn, current, "portfolio_snapshots", "portfolio_items", previous)
        return advance_portfolio_revision(conn)


def _save_exact_values(
    conn: sqlite3.Connection, item: dict[str, Any], old: sqlite3.Row | None,
    item_type: str, shares: float, cost_basis: float, amount: float, unit_price: float,
) -> None:
    # A price refresh or note edit must not convert exact values back through
    # JavaScript numbers. Only intentional quantity / basis edits reset cost.
    quantity = Decimal(str(shares))
    balance = Decimal(str(amount))
    total = None
    if old is not None and old["item_type"] == item_type:
        old_shares, old_total, old_amount = portfolio_values(old)
        if shares == old["shares"]:
            quantity = old_shares
            if cost_basis == old["cost_basis"]:
                total = old_total
        if amount == old["amount"]:
            balance = old_amount
    if is_share_based_type(item_type):
        units = quantity * int(investment_contract_multiplier(item_type))
        if total is None:
            total = units * Decimal(str(cost_basis))
        if units and unit_price:
            balance = abs(units * Decimal(str(unit_price))).copy_sign(Decimal(str(amount)))
    else:
        total = balance if item_type == "Cash" else Decimal(str(cost_basis))
    conn.execute(
        "UPDATE portfolio_items SET shares_exact = ?, total_cost = ?, amount_exact = ? WHERE id = ?",
        (decimal_text(quantity), decimal_text(total), decimal_text(balance), item["id"]),
    )


def load_market_sentiment_cache(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "vxn": _load_market_sentiment_series(conn, "vxn", "Cboe Nasdaq-100 Volatility Index", "VXN"),
        "fearGreed": _load_market_sentiment_series(conn, "fear_greed", "CNN Fear & Greed Index", "Fear & Greed"),
        "errors": [],
        "cached": True,
    }


def save_market_sentiment_series(conn: sqlite3.Connection, series_key: str, series: dict[str, Any], fetched_at: str) -> None:
    conn.execute(
        """
        INSERT INTO market_sentiment_series (series_key, name, label, source, fetched_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(series_key) DO UPDATE SET
            name = excluded.name,
            label = excluded.label,
            source = excluded.source,
            fetched_at = excluded.fetched_at
        """,
        (
            series_key,
            series.get("name", ""),
            series.get("label", ""),
            series.get("source") or "",
            fetched_at,
        ),
    )
    for point in series.get("points", []):
        conn.execute(
            """
            INSERT INTO market_sentiment_points (series_key, date, value)
            VALUES (?, ?, ?)
            ON CONFLICT(series_key, date) DO UPDATE SET value = excluded.value
            """,
            (
                series_key,
                point.get("date", ""),
                float(point.get("value") or 0),
            ),
        )
    conn.commit()


def _load_market_sentiment_series(conn: sqlite3.Connection, series_key: str, fallback_name: str, fallback_label: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM market_sentiment_series WHERE series_key = ?",
        (series_key,),
    ).fetchone()
    point_rows = conn.execute(
        """
        SELECT date, value
        FROM market_sentiment_points
        WHERE series_key = ?
        ORDER BY date
        """,
        (series_key,),
    ).fetchall()
    points = [{"date": point["date"], "value": float(point["value"])} for point in point_rows]
    latest = points[-1] if points else None
    return {
        "name": row["name"] if row else fallback_name,
        "label": row["label"] if row else fallback_label,
        "latest": latest["value"] if latest else None,
        "latestDate": latest["date"] if latest else None,
        "source": row["source"] if row and row["source"] else None,
        "fetchedAt": row["fetched_at"] if row and row["fetched_at"] else None,
        "points": points,
    }


def _load_snapshot_state(conn: sqlite3.Connection, snapshot_table: str, item_table: str) -> dict[str, Any]:
    snapshots = []
    rows = conn.execute(f"SELECT * FROM {snapshot_table} ORDER BY date DESC").fetchall()
    for snapshot in rows:
        items = conn.execute(
            f"SELECT * FROM {item_table} WHERE snapshot_id = ? ORDER BY position, name",
            (snapshot["id"],),
        ).fetchall()
        snapshots.append(
            {
                "id": snapshot["id"],
                "date": snapshot["date"],
                "currency": snapshot["currency"],
                "notes": snapshot["notes"],
                "items": [
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "symbol": item["symbol"],
                        "account": item["account"],
                        "type": normalize_investment_type(item["item_type"], item["name"]),
                        "category": item["category"],
                        "shares": float(item["shares"] or 0),
                        "unitPrice": float(item["unit_price"] or 0),
                        "costBasis": float(item["cost_basis"] or 0),
                        "amount": item["amount"],
                        "currency": item["currency"] or snapshot["currency"],
                        "notes": item["notes"],
                        **(_portfolio_fields(item) if item_table == "portfolio_items" else {}),
                    }
                    for item in items
                ],
            }
        )
    return {"snapshots": snapshots}


def _insert_snapshots(
    conn: sqlite3.Connection, snapshots: list[dict[str, Any]], snapshot_table: str,
    item_table: str, previous: dict[str, sqlite3.Row] | None = None,
) -> None:
    for snapshot in snapshots:
        conn.execute(
            f"""
            INSERT INTO {snapshot_table} (id, date, currency, notes)
            VALUES (?, ?, ?, ?)
            """,
            (
                snapshot["id"],
                snapshot["date"],
                snapshot.get("currency", "CAD"),
                snapshot.get("notes", ""),
            ),
        )
        for position, item in enumerate(snapshot.get("items", [])):
            item_type = normalize_investment_type(item.get("type", ""), item.get("name", ""))
            item_category = normalize_investment_category(item.get("category", ""))
            shares = float(item.get("shares") or 0)
            unit_price = float(item.get("unitPrice") or item.get("unit_price") or 0)
            input_cost_basis = float(item.get("costBasis") or item.get("cost_basis") or 0)
            input_amount = float(item.get("amount") or 0)
            multiplier = investment_contract_multiplier(item_type)
            computed_amount = shares * unit_price * multiplier
            amount = computed_amount if is_share_based_type(item_type) and abs(computed_amount) > 1e-9 else input_amount
            amount = normalize_investment_amount(item_category, amount)
            account = item.get("account", "")
            if previous is not None:
                account = item.get("account", item.get("account_id")) or ""
                if not isinstance(account, str):
                    raise ValueError("Account ID must be text")
                account = account.strip()
                if not all(math.isfinite(n) for n in (shares, unit_price, input_cost_basis, amount)):
                    raise ValueError("Portfolio numbers must be finite")
            if previous is not None and item_type == "Cash":
                cost_basis = amount
            elif previous is not None and is_share_based_type(item_type) and item.get("costBasis") is not None:
                cost_basis = input_cost_basis
            elif is_share_based_type(item_type):
                cost_basis = input_cost_basis if abs(input_cost_basis) > 1e-9 else unit_price
            else:
                cost_basis = input_cost_basis if abs(input_cost_basis) > 1e-9 else input_amount
            conn.execute(
                f"""
                INSERT INTO {item_table}
                  (id, snapshot_id, name, symbol, account, item_type, category, shares, unit_price, cost_basis, amount, currency, notes, position)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["id"],
                    snapshot["id"],
                    item.get("name", ""),
                    item.get("symbol", ""),
                    account,
                    item_type,
                    item_category,
                    shares,
                    unit_price,
                    cost_basis,
                    amount,
                    item.get("currency") or snapshot.get("currency", "CAD"),
                    item.get("notes", ""),
                    position,
                ),
            )
            if previous is not None:
                _save_exact_values(
                    conn, item, previous.get(item["id"]), item_type, shares, cost_basis, amount, unit_price,
                )
