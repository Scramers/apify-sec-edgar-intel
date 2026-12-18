# SEC EDGAR Filings, XBRL Financials & Full-Text Search

**Get clean, structured SEC EDGAR data in seconds - company filings, normalized financial KPIs, and full-text search across every EDGAR filing since 2001.**

This Actor talks **directly to the official SEC EDGAR JSON APIs** (`data.sec.gov`, `www.sec.gov`, `efts.sec.gov`). That means:

- **Zero proxy cost** - no residential proxies, no anti-bot bypasses, no HTML scraping.
- **SEC-compliant** - sends a descriptive `User-Agent` and stays at **<= 5 requests/second** (SEC fair-access limit is 10).
- **Clean JSON output** - ready for spreadsheets, databases, quant pipelines, and AI agents.

## What it does

| Mode | What you get | Source API |
| --- | --- | --- |
| `company_filings` | Every filing for a company (10-K, 10-Q, 8-K, Form 4, 13F, ...) with direct document + index links, 8-K item codes, sizes. Automatically pages into older filing history when your date range needs it. | `data.sec.gov/submissions` |
| `financials` | Normalized **quarterly and annual** XBRL KPIs: revenue, net income, operating income, gross profit, cash, total assets, total liabilities, stockholders' equity, long-term debt, diluted EPS, shares outstanding. Falls back across common US-GAAP tags (`Revenues`, `RevenueFromContractWithCustomerExcludingAssessedTax`, `SalesRevenueNet`, ...) and records which tag each value came from in `sources`. | `data.sec.gov/api/xbrl/companyfacts` |
| `full_text_search` | Keyword / phrase search across full filing text, filterable by form type, date range and company, with a **text snippet** around the match and pagination beyond the first 100 hits. | `efts.sec.gov/LATEST/search-index` |

Tickers (AAPL, NVDA, BRK.B) or CIK numbers (320193 / 0000320193) both work.

## Use cases

- **Quant & fundamental research** - build point-in-time financial panels from XBRL without parsing filings.
- **AI agents & RAG pipelines** - feed LLM agents with filing metadata, links and search snippets (also usable as an MCP/tool backend via the Apify API).
- **Fintech & compliance monitoring** - watch new 8-Ks, Form 4 insider filings, S-1s, or keyword mentions (e.g. "material weakness", "going concern").
- **Event studies** - pull 8-K item codes (e.g. 2.02 earnings, 5.02 management changes) with timestamps.
- **Sales & market intelligence** - find companies mentioning a technology, product or competitor in their filings.

## Input

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `mode` | string | `company_filings` | `company_filings`, `financials`, or `full_text_search` |
| `tickers` | string[] | `["AAPL"]` | Tickers or CIKs. Optional company filter in `full_text_search`. |
| `formTypes` | string[] | all | e.g. `["10-K", "10-Q", "8-K", "4"]` |
| `searchQuery` | string | - | Required for `full_text_search`, e.g. `"artificial intelligence"` |
| `dateFrom` / `dateTo` | string | - | `YYYY-MM-DD`. Filing date (filings/search) or period end (financials). |
| `maxResults` | integer | 25 | 1-500, total across all tickers |
| `periodType` | string | `all` | `all`, `annual`, `quarterly` (financials) |
| `includeSnippets` | boolean | true | Fetch snippets for search results |
| `userAgent` | string | built-in | Optional custom SEC User-Agent, e.g. `"MyCompany me@example.com"` |

### Example input

```json
{
  "mode": "financials",
  "tickers": ["AAPL", "NVDA"],
  "maxResults": 25,
  "periodType": "all"
}
```

```json
{
  "mode": "full_text_search",
  "searchQuery": "\"artificial intelligence\"",
  "formTypes": ["10-K"],
  "tickers": ["AAPL"],
  "dateFrom": "2025-01-01",
  "dateTo": "2025-12-31",
  "maxResults": 10
}
```

## Output

### `company_filings`

```json
{
  "mode": "company_filings",
  "ticker": "AAPL",
  "cik": "0000320193",
  "companyName": "Apple Inc.",
  "sicDescription": "Electronic Computers",
  "form": "10-K",
  "filingDate": "2026-11-03",
  "reportDate": "2026-09-26",
  "accessionNumber": "0000320193-26-000026",
  "primaryDocument": "aapl-20260926.htm",
  "filingUrl": "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl-20260926.htm",
  "indexUrl": "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/0000320193-26-000026-index.htm",
  "items": null,
  "sizeBytes": 10902198
}
```

### `financials`

```json
{
  "mode": "financials",
  "ticker": "AAPL",
  "cik": "0000320193",
  "companyName": "Apple Inc.",
  "periodType": "annual",
  "fiscalYear": 2025,
  "fiscalPeriod": "FY",
  "periodStart": "2024-09-29",
  "periodEnd": "2025-09-27",
  "form": "10-K",
  "revenue": 416161000000,
  "netIncome": 112010000000,
  "operatingIncome": 133050000000,
  "grossProfit": 195201000000,
  "cashAndEquivalents": 35934000000,
  "totalAssets": 359241000000,
  "totalLiabilities": 285508000000,
  "longTermDebt": 90678000000,
  "epsDiluted": 7.46,
  "sharesOutstanding": 14773260000,
  "currency": "USD"
}
```

### `full_text_search`

```json
{
  "mode": "full_text_search",
  "entityName": "Apple Inc.",
  "ticker": "AAPL",
  "cik": "0000320193",
  "form": "10-K",
  "filingDate": "2025-10-31",
  "accessionNumber": "0000320193-25-000079",
  "filingUrl": "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm",
  "snippet": "... The introduction of new and complex technologies, such as artificial intelligence features, can increase these and other safety risks ..."
}
```

Results can be exported as JSON, CSV, Excel, XML or HTML, or accessed through the Apify API.

## Pricing

The Actor is designed for **pay-per-event** pricing: you pay only for the results you get (per dataset item), plus negligible platform compute. Because it uses official SEC APIs directly, there are **no proxy costs** added to your bill. You can cap spending per run with Apify's maximum cost per run setting. (Final prices are shown on the Actor's Pricing tab.)

## Notes & limitations

- SEC full-text search covers filings from **2001** onward.
- XBRL company facts are available for companies that file XBRL (US domestic filers since ~2009; foreign private issuers using IFRS may have fewer mapped KPIs).
- Quarterly figures are discrete 3-month periods; year-to-date 6/9-month values are excluded. Q4 is usually not reported separately (it is included in the annual 10-K).
- Where a value is computed rather than reported (e.g. total liabilities = assets - equity), it is flagged in `derived`.
- `fiscalYear` is the calendar year in which the period ends; `fiscalPeriod` is derived from the company's fiscal calendar.
- Please respect SEC fair-access policy. Data is provided by the U.S. SEC; this Actor is not affiliated with the SEC.

## Run locally

```bash
pip install -r requirements-dev.txt
apify run            # or: python -m src   (with INPUT.json in storage/key_value_stores/default)
pytest -v            # unit tests + live SEC API tests
```

The core client `src/edgar_client.py` has no dependency on the Apify SDK and can be reused standalone.
