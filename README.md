# Fire

Fire is a local-first finance workbook for monitoring monthly cash flow, daily spending, assets, liabilities, forecasts, and investment positions.

## Frontend

The app uses the same frontend stack as TriggerToDo:

- Vue 3
- TypeScript
- Vite
- Element Plus

Run it locally:

```bash
cd frontend
npm install
npm run dev
```

Build it:

```bash
cd frontend
npm run build
```

The initialization spreadsheets are intentionally ignored by Git. Use them as private reference data while shaping the local workbook.

## Exchange rates

Fire uses the Bank of Canada's latest daily reference rates for CAD, CNY, USD, and EUR across investment values, financial summaries, and the ledger. These are daily averages, not live trading or bank conversion quotes. Historical reports are displayed using the latest available reference rates, not transaction-date rates.

`GET /api/exchange-rates` returns CAD per unit of each currency, the observation date, source, fetch time, and a stale flag. The backend refreshes hourly and persists its last successful response in SQLite; the browser also keeps a validated cache. Failed updates retain that cache with a visible warning. Without any valid rates, the app asks for a retry instead of displaying invented converted totals.

Run the backend regression tests from `vendor/fire` with `../../.venv/bin/python -m unittest discover -s tests`. Run the frontend currency tests with `npm test` from `frontend`.

## Current portfolio and completed fills

The Investment page edits the snapshot whose date is `CURRENT`. Keep the existing
asset name and ticker. Both `WS-VFV` with `WS-CASH` and `WS-TFSA-VFV` with
`WS-TFSA-CASH` work without any account field. The matching prefix identifies
the account and each currency requires its own Cash row. The editor preserves
explicit accounts on older rows. Fire resolves names at read time and leaves the
stored `account` field unchanged. Ambiguous or conflicting matches cannot be booked.

`GET /api/portfolio` returns `revision` and `snapshots`. The original numeric fields
remain available. Each item also includes `holding_id` (the persisted `id`), `account_id`
(the name prefix, saved account or null), and decimal strings `sharesExact`,
`totalCost` and `amountExact`. The UI uses the stored cost for returns. Only edits to
quantity or unit cost reset a security's cost basis. A dated snapshot copy receives
new row IDs.

Send the revision from GET with `PUT /api/portfolio` and exactly one CURRENT snapshot
with its existing ID and complete items. Dated snapshots are ignored. A successful
save returns `{"ok":true,"revision":"r18"}` for a previous version of `r17`. A missing
or stale revision returns HTTP 409. Reload and reconcile the edit before resubmitting.

At startup Fire upgrades the database selected by `FIRE_DATABASE_PATH` (default
`data/fire.sqlite3`). Back up the SQLite database before upgrading. The migration
preserves IDs and derives legacy costs from stored shares and unit costs. Earlier
rounding cannot be recovered from those numbers. The version and `portfolio_trades`
audit tables are independent of snapshot replacement.

The host's [MCP contract](https://github.com/L1nwatch/FengDock/blob/main/docs/portfolio-mcp.md)
documents `record_portfolio_trade`. Fire implements this in `app/portfolio.py` for
existing Stock and ETF positions. Both it and web saves use SQLite write transactions
with the same revision. A fully sold position retains its ID, symbol and quote at zero
shares. No brokerage connection or trade HTTP endpoint is needed.

The backend test command above runs migration, accounting, concurrent writer and
rollback tests on temporary SQLite databases. Run `npm test` and `npm run build`
in `frontend` to verify ID preservation, cost display and save sequencing.
