"""Async client for the official public SEC EDGAR JSON APIs.

Works standalone (no Apify SDK required). Only depends on httpx.

Endpoints used (all official, public, no proxy needed):
  * https://www.sec.gov/files/company_tickers.json
  * https://data.sec.gov/submissions/CIK{cik10}.json (+ older -submissions-NNN.json pages)
  * https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json
  * https://efts.sec.gov/LATEST/search-index

SEC fair-access rules: send a descriptive User-Agent and stay <= 10 req/s.
This client caps itself at <= 5 req/s.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import date, datetime
from typing import Any, Iterable

import httpx

log = logging.getLogger("sec_edgar_intel")

DEFAULT_USER_AGENT = "SecEdgarIntel/1.0 (contact@tokenguard.dev)"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
FTS_URL = "https://efts.sec.gov/LATEST/search-index"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"

ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT", "10-KT/A"}
QUARTERLY_FORMS = {"10-Q", "10-Q/A", "10-QT", "10-QT/A"}

# Ordered fallback chains across common US-GAAP (plus a few IFRS/DEI) tags.
KPI_TAGS: dict[str, list[tuple[str, str]]] = {
    "revenue": [
        ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
        ("us-gaap", "Revenues"),
        ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
        ("us-gaap", "SalesRevenueNet"),
        ("us-gaap", "SalesRevenueGoodsNet"),
        ("us-gaap", "SalesRevenueServicesNet"),
        ("us-gaap", "RevenuesNetOfInterestExpense"),
        ("us-gaap", "InterestAndDividendIncomeOperating"),
        ("ifrs-full", "Revenue"),
    ],
    "netIncome": [
        ("us-gaap", "NetIncomeLoss"),
        ("us-gaap", "ProfitLoss"),
        ("us-gaap", "NetIncomeLossAvailableToCommonStockholdersBasic"),
        ("ifrs-full", "ProfitLoss"),
    ],
    "operatingIncome": [
        ("us-gaap", "OperatingIncomeLoss"),
        ("ifrs-full", "ProfitLossFromOperatingActivities"),
    ],
    "grossProfit": [("us-gaap", "GrossProfit"), ("ifrs-full", "GrossProfit")],
    "costOfRevenue": [
        ("us-gaap", "CostOfRevenue"),
        ("us-gaap", "CostOfGoodsAndServicesSold"),
        ("us-gaap", "CostOfGoodsSold"),
        ("ifrs-full", "CostOfSales"),
    ],
    "cashAndEquivalents": [
        ("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
        ("us-gaap", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"),
        ("us-gaap", "Cash"),
        ("ifrs-full", "CashAndCashEquivalents"),
    ],
    "totalAssets": [("us-gaap", "Assets"), ("ifrs-full", "Assets")],
    "totalLiabilities": [("us-gaap", "Liabilities"), ("ifrs-full", "Liabilities")],
    "stockholdersEquity": [
        ("us-gaap", "StockholdersEquity"),
        ("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
        ("ifrs-full", "Equity"),
    ],
    "longTermDebt": [
        ("us-gaap", "LongTermDebt"),
        ("us-gaap", "LongTermDebtNoncurrent"),
        ("us-gaap", "LongTermNotesPayable"),
        ("us-gaap", "LongTermDebtAndCapitalLeaseObligations"),
        ("ifrs-full", "NoncurrentBorrowings"),
    ],
    "epsDiluted": [
        ("us-gaap", "EarningsPerShareDiluted"),
        ("us-gaap", "IncomeLossFromContinuingOperationsPerDilutedShare"),
        ("ifrs-full", "DilutedEarningsLossPerShare"),
    ],
    "sharesOutstanding": [
        ("dei", "EntityCommonStockSharesOutstanding"),
        ("us-gaap", "CommonStockSharesOutstanding"),
        ("us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding"),
    ],
}
DURATION_KPIS = {"revenue", "netIncome", "operatingIncome", "grossProfit", "costOfRevenue", "epsDiluted"}
OUTPUT_KPIS = [
    "revenue", "netIncome", "operatingIncome", "grossProfit", "cashAndEquivalents",
    "totalAssets", "totalLiabilities", "longTermDebt", "epsDiluted", "sharesOutstanding",
]


class EdgarError(Exception):
    """Base error for EDGAR client problems."""


class CompanyNotFound(EdgarError):
    """Ticker/CIK could not be resolved."""


# --------------------------------------------------------------------------- utils
def normalize_cik(value: Any) -> str:
    """Return a 10-digit zero-padded CIK string."""
    s = str(value).strip().upper()
    if s.startswith("CIK"):
        s = s[3:]
    if not s.isdigit() or len(s) > 10:
        raise CompanyNotFound(f"Invalid CIK: {value!r}")
    return s.zfill(10)


def looks_like_cik(value: str) -> bool:
    s = str(value).strip().upper()
    if s.startswith("CIK"):
        s = s[3:]
    return s.isdigit()


def _norm_ticker(t: str) -> str:
    return str(t).strip().upper().replace(".", "-").replace("/", "-")


def parse_date(value: str | None) -> date | None:
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise EdgarError(f"Invalid date {value!r}; expected YYYY-MM-DD") from exc


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def filing_urls(cik: str | int, accession: str, primary_document: str | None) -> tuple[str | None, str]:
    cik_int = int(cik)
    acc_nodash = accession.replace("-", "")
    index_url = f"{ARCHIVES}/{cik_int}/{acc_nodash}/{accession}-index.htm"
    filing_url = None
    if primary_document:
        filing_url = f"{ARCHIVES}/{cik_int}/{acc_nodash}/{primary_document}"
    return filing_url, index_url


_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style|head)[^>]*>.*?</\1>", re.I | re.S)


def html_to_text(raw: str) -> str:
    raw = _SCRIPT_RE.sub(" ", raw)
    raw = re.sub(r"<(br|/p|/div|/tr|/td|/h\d)[^>]*>", " ", raw, flags=re.I)
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def make_snippet(text: str, query: str, width: int = 240) -> str | None:
    """Return a text window around the first match of query (quotes/operators stripped)."""
    q = query.strip()
    phrases = re.findall(r'"([^"]+)"', q)
    terms = phrases or [
        t for t in re.split(r"\s+", q.replace("*", " "))
        if t.upper() not in {"OR", "NOT", "AND"} and not t.startswith("-")
    ]
    low = text.lower()
    for term in terms:
        term = term.strip().lower()
        if not term:
            continue
        idx = low.find(term)
        if idx < 0:
            first = term.split(" ")[0]
            idx = low.find(first) if first else -1
            if idx < 0:
                continue
            term = first
        start = max(0, idx - width // 3)
        end = min(len(text), idx + len(term) + (2 * width) // 3)
        snip = text[start:end].strip()
        return ("…" if start > 0 else "") + snip + ("…" if end < len(text) else "")
    return None


# --------------------------------------------------------------------------- client
class RateLimiter:
    """Serializes requests so that no more than max_per_second (<= 5) are sent."""

    def __init__(self, max_per_second: float = 5.0) -> None:
        self.min_interval = 1.0 / max(0.1, min(float(max_per_second), 5.0))
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delta = now - self._last
            if delta < self.min_interval:
                await asyncio.sleep(self.min_interval - delta)
            self._last = time.monotonic()


class EdgarClient:
    def __init__(
        self,
        user_agent: str | None = None,
        max_per_second: float = 5.0,
        timeout: float = 30.0,
        max_retries: int = 4,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.user_agent = (user_agent or "").strip() or DEFAULT_USER_AGENT
        self.limiter = RateLimiter(max_per_second)
        self.max_retries = max_retries
        self._external = client is not None
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self._tickers: dict[str, dict[str, Any]] | None = None
        self._cik_to_ticker: dict[str, str] = {}
        self.request_count = 0

    async def __aenter__(self) -> "EdgarClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if not self._external:
            await self._client.aclose()

    @property
    def headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        }

    async def _get(self, url: str, params: dict[str, Any] | None = None, *, allow_404: bool = False) -> httpx.Response | None:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            await self.limiter.wait()
            self.request_count += 1
            try:
                resp = await self._client.get(url, params=params, headers=self.headers)
            except httpx.HTTPError as exc:
                last_exc = exc
                await asyncio.sleep(min(2 ** attempt, 8))
                continue
            if resp.status_code == 404 and allow_404:
                return None
            if resp.status_code in (429, 500, 502, 503, 504):
                last_exc = EdgarError(f"HTTP {resp.status_code} from {url}")
                retry_after = resp.headers.get("Retry-After")
                wait = float(retry_after) if retry_after and retry_after.isdigit() else min(2 ** attempt, 10)
                await asyncio.sleep(wait)
                continue
            if resp.status_code == 403:
                raise EdgarError(
                    f"HTTP 403 from {url}. SEC requires a descriptive User-Agent header "
                    f"(e.g. 'CompanyName contact@email'); current: {self.user_agent!r}"
                )
            if resp.status_code >= 400:
                raise EdgarError(f"HTTP {resp.status_code} from {resp.request.url}")
            return resp
        raise EdgarError(f"Failed to fetch {url} after {self.max_retries + 1} attempts: {last_exc}")

    async def get_json(self, url: str, params: dict[str, Any] | None = None, *, allow_404: bool = False) -> Any:
        resp = await self._get(url, params, allow_404=allow_404)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError as exc:
            raise EdgarError(f"Invalid JSON from {url}") from exc

    # ---------------------------------------------------------------- resolution
    async def load_tickers(self) -> dict[str, dict[str, Any]]:
        if self._tickers is None:
            data = await self.get_json(TICKERS_URL)
            mapping: dict[str, dict[str, Any]] = {}
            rows = data.values() if isinstance(data, dict) else data
            for row in rows:
                t = _norm_ticker(row.get("ticker", ""))
                cik10 = normalize_cik(row.get("cik_str"))
                if t and t not in mapping:
                    mapping[t] = {"cik": cik10, "ticker": row.get("ticker"), "title": row.get("title")}
                self._cik_to_ticker.setdefault(cik10, row.get("ticker"))
            self._tickers = mapping
        return self._tickers

    async def resolve(self, identifier: str) -> dict[str, Any]:
        """Resolve a ticker or CIK to {'cik', 'ticker', 'input'}."""
        ident = str(identifier).strip()
        if not ident:
            raise CompanyNotFound("Empty ticker/CIK")
        if looks_like_cik(ident):
            cik10 = normalize_cik(ident)
            try:
                await self.load_tickers()
            except EdgarError:
                pass
            return {"cik": cik10, "ticker": self._cik_to_ticker.get(cik10), "input": ident}
        tickers = await self.load_tickers()
        row = tickers.get(_norm_ticker(ident))
        if not row:
            raise CompanyNotFound(f"Unknown ticker {ident!r} (not in SEC company_tickers.json)")
        return {"cik": row["cik"], "ticker": row["ticker"], "input": ident}

    # ---------------------------------------------------------------- submissions
    async def get_submissions(self, cik10: str) -> dict[str, Any]:
        data = await self.get_json(SUBMISSIONS_URL.format(cik10=cik10), allow_404=True)
        if data is None:
            raise CompanyNotFound(f"No SEC submissions found for CIK {cik10}")
        return data

    @staticmethod
    def _rows_from_columns(cols: dict[str, list[Any]]) -> list[dict[str, Any]]:
        n = len(cols.get("accessionNumber", []) or [])
        return [{k: (v[i] if isinstance(v, list) and i < len(v) else None) for k, v in cols.items()} for i in range(n)]

    async def iter_filings(
        self,
        submissions: dict[str, Any],
        form_types: Iterable[str] | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        forms = {str(f).strip().upper() for f in (form_types or []) if str(f).strip()}
        filings_block = submissions.get("filings", {}) or {}
        pages: list[list[dict[str, Any]]] = [self._rows_from_columns(filings_block.get("recent", {}) or {})]
        extra = list(filings_block.get("files", []) or [])
        out: list[dict[str, Any]] = []

        def accept(row: dict[str, Any]) -> bool:
            if forms and str(row.get("form", "")).upper() not in forms:
                return False
            fd = row.get("filingDate") or ""
            if date_from and fd and fd < date_from.isoformat():
                return False
            if date_to and fd and fd > date_to.isoformat():
                return False
            return True

        page_idx = 0
        while True:
            rows = pages[page_idx]
            for row in rows:
                if accept(row):
                    out.append(row)
                    if limit is not None and len(out) >= limit:
                        return out
            if page_idx >= len(extra):
                break
            # Pages are newest-first; stop paging into history once we've passed date_from.
            oldest = min((r.get("filingDate") or "9999") for r in rows) if rows else "0000"
            if date_from and oldest < date_from.isoformat():
                break
            meta = extra[page_idx]
            page_idx += 1
            if date_to and meta.get("filingFrom") and meta["filingFrom"] > date_to.isoformat():
                pages.append([])
                continue
            page = await self.get_json(SUBMISSIONS_PAGE_URL.format(name=meta["name"]), allow_404=True)
            pages.append(self._rows_from_columns(page or {}))
        return out

    async def company_filings(
        self,
        identifiers: list[str],
        form_types: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        max_results: int = 25,
    ) -> list[dict[str, Any]]:
        df, dt = parse_date(date_from), parse_date(date_to)
        items: list[dict[str, Any]] = []
        errors: list[str] = []
        for ident in identifiers:
            if len(items) >= max_results:
                break
            try:
                res = await self.resolve(ident)
                sub = await self.get_submissions(res["cik"])
            except CompanyNotFound as exc:
                errors.append(str(exc))
                log.warning("%s", exc)
                continue
            remaining = max_results - len(items)
            rows = await self.iter_filings(sub, form_types, df, dt, limit=remaining)
            tickers = sub.get("tickers") or []
            ticker = res["ticker"] or (tickers[0] if tickers else None)
            for row in rows:
                f_url, i_url = filing_urls(res["cik"], row["accessionNumber"], row.get("primaryDocument"))
                items.append({
                    "mode": "company_filings",
                    "ticker": ticker,
                    "cik": res["cik"],
                    "companyName": sub.get("name"),
                    "sic": sub.get("sic") or None,
                    "sicDescription": sub.get("sicDescription") or None,
                    "form": row.get("form"),
                    "filingDate": row.get("filingDate"),
                    "reportDate": row.get("reportDate") or None,
                    "acceptanceDateTime": row.get("acceptanceDateTime"),
                    "accessionNumber": row.get("accessionNumber"),
                    "primaryDocument": row.get("primaryDocument") or None,
                    "primaryDocDescription": row.get("primaryDocDescription") or None,
                    "filingUrl": f_url or i_url,
                    "indexUrl": i_url,
                    "items": row.get("items") or None,
                    "sizeBytes": row.get("size"),
                    "isXBRL": bool(row.get("isXBRL")),
                    "isInlineXBRL": bool(row.get("isInlineXBRL")),
                    "fileNumber": row.get("fileNumber") or None,
                })
        if not items and errors and len(errors) == len(identifiers):
            raise CompanyNotFound("; ".join(errors))
        return items

    # ---------------------------------------------------------------- financials
    async def get_companyfacts(self, cik10: str) -> dict[str, Any]:
        data = await self.get_json(COMPANYFACTS_URL.format(cik10=cik10), allow_404=True)
        if data is None:
            raise CompanyNotFound(f"No XBRL company facts for CIK {cik10}")
        return data

    async def financials(
        self,
        identifiers: list[str],
        form_types: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        max_results: int = 25,
        period: str = "all",
    ) -> list[dict[str, Any]]:
        df, dt = parse_date(date_from), parse_date(date_to)
        out: list[dict[str, Any]] = []
        errors: list[str] = []
        for ident in identifiers:
            if len(out) >= max_results:
                break
            try:
                res = await self.resolve(ident)
                facts = await self.get_companyfacts(res["cik"])
            except CompanyNotFound as exc:
                errors.append(str(exc))
                log.warning("%s", exc)
                continue
            rows = extract_financials(facts, cik=res["cik"], ticker=res["ticker"], form_types=form_types,
                                  date_from=df, date_to=dt, period=period)
            if rows and not any(r["periodType"] == "annual" for r in rows):
                # No annual XBRL periods (e.g. newly re-registered holding companies): use the
                # fiscal year end from the submissions API to label fiscal quarters.
                fye_hint = None
                try:
                    sub = await self.get_submissions(res["cik"])
                    fye_hint = sub.get("fiscalYearEnd") or None
                except EdgarError:
                    fye_hint = None
                if fye_hint:
                    _attach_fiscal_labels(rows, fye_hint=fye_hint)
            out.extend(rows[: max_results - len(out)])
        if not out and errors and len(errors) == len(identifiers):
            raise CompanyNotFound("; ".join(errors))
        return out

    # ---------------------------------------------------------------- full-text search
    async def full_text_search(
        self,
        query: str,
        form_types: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        max_results: int = 25,
        identifiers: list[str] | None = None,
        include_snippets: bool = True,
    ) -> list[dict[str, Any]]:
        if not query or not str(query).strip():
            raise EdgarError("searchQuery is required for full_text_search mode")
        df, dt = parse_date(date_from), parse_date(date_to)
        base: dict[str, Any] = {"q": str(query).strip()}
        if form_types:
            forms = [str(f).strip().upper() for f in form_types if str(f).strip()]
            if forms:
                base["forms"] = ",".join(forms)
        if df or dt:
            base["dateRange"] = "custom"
            base["startdt"] = df.isoformat() if df else "2001-01-01"
            base["enddt"] = dt.isoformat() if dt else date.today().isoformat()
        if identifiers:
            ciks: list[str] = []
            for ident in identifiers:
                try:
                    ciks.append((await self.resolve(ident))["cik"])
                except CompanyNotFound as exc:
                    log.warning("%s", exc)
            if ciks:
                base["ciks"] = ",".join(ciks)
        hits: list[dict[str, Any]] = []
        offset = 0
        total = None
        while len(hits) < max_results and offset < 10000:
            params = dict(base)
            if offset:
                params["from"] = offset
            data = await self.get_json(FTS_URL, params)
            hits_block = (data or {}).get("hits", {}) or {}
            page = hits_block.get("hits", []) or []
            if total is None:
                total = (hits_block.get("total") or {}).get("value")
            if not page:
                break
            hits.extend(page)
            offset += len(page)
            if len(page) < 100:
                break
        items: list[dict[str, Any]] = []
        for h in hits[:max_results]:
            src = h.get("_source", {}) or {}
            doc_id = h.get("_id", "") or ""
            adsh = src.get("adsh") or doc_id.split(":")[0]
            filename = doc_id.split(":", 1)[1] if ":" in doc_id else None
            ciks_ = src.get("ciks") or []
            cik = ciks_[0] if ciks_ else None
            display = (src.get("display_names") or [""])[0] or ""
            entity = re.split(r"\s+\(", display, maxsplit=1)[0].strip() or display
            ticker = None
            tm = re.search(r"\(([A-Z][A-Z0-9.\-]*(?:,\s*[A-Z0-9.\-]+)*)\)\s+\(CIK", display)
            if tm:
                ticker = tm.group(1).split(",")[0].strip()
            if cik:
                f_url, i_url = filing_urls(cik, adsh, filename)
            else:
                f_url, i_url = None, None
            items.append({
                "mode": "full_text_search",
                "entityName": entity,
                "ticker": ticker,
                "cik": cik,
                "form": src.get("form"),
                "rootForms": src.get("root_forms"),
                "fileType": src.get("file_type"),
                "fileDescription": src.get("file_description"),
                "filingDate": src.get("file_date"),
                "periodEnding": src.get("period_ending") or None,
                "accessionNumber": adsh,
                "document": filename,
                "filingUrl": f_url or i_url,
                "indexUrl": i_url,
                "sic": (src.get("sics") or [None])[0],
                "location": (src.get("biz_locations") or [None])[0],
                "score": h.get("_score"),
                "snippet": None,
                "searchQuery": str(query).strip(),
                "totalMatches": total,
            })
        if include_snippets:
            for it in items:
                it["snippet"] = await self._fetch_snippet(it, str(query))
        return items

    async def _fetch_snippet(self, item: dict[str, Any], query: str) -> str | None:
        url = item.get("filingUrl")
        fallback = " | ".join(str(x) for x in [item.get("fileType"), item.get("fileDescription")] if x) or None
        if not url:
            return fallback
        if url.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".gif", ".zip", ".xlsx", ".xls")):
            return fallback
        try:
            resp = await self._get(url, allow_404=True)
        except EdgarError as exc:
            log.debug("snippet fetch failed: %s", exc)
            return fallback
        if resp is None:
            return fallback
        if "pdf" in resp.headers.get("content-type", ""):
            return fallback
        text = html_to_text(resp.text[:3_000_000])
        return make_snippet(text, query) or fallback


# --------------------------------------------------------------------------- XBRL normalization
def _pick_unit(units: dict[str, list[dict[str, Any]]], prefer: tuple[str, ...]) -> tuple[str | None, list[dict[str, Any]]]:
    for u in prefer:
        if u in units:
            return u, units[u]
    for u, vals in units.items():
        if u.startswith("USD") or u == "shares":
            return u, vals
    if units:
        u = next(iter(units))
        return u, units[u]
    return None, []


def _classify(fact: dict[str, Any], duration: bool) -> str | None:
    form = str(fact.get("form", "")).upper()
    if duration:
        if not fact.get("start") or not fact.get("end"):
            return None
        d = _days(fact["start"], fact["end"])
        if 350 <= d <= 380:
            return "annual"
        if 80 <= d <= 100:
            return "quarterly"
        return None
    if form in ANNUAL_FORMS:
        return "annual"
    if form in QUARTERLY_FORMS:
        return "quarterly"
    fp = str(fact.get("fp", "")).upper()
    if fp == "FY":
        return "annual"
    if fp in {"Q1", "Q2", "Q3", "Q4"}:
        return "quarterly"
    return None


def extract_financials(
    facts_doc: dict[str, Any],
    *,
    cik: str,
    ticker: str | None = None,
    form_types: list[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    period: str = "all",
) -> list[dict[str, Any]]:
    """Normalize XBRL companyfacts into one row per (periodType, periodEnd)."""
    facts = facts_doc.get("facts", {}) or {}
    forms_filter = {str(f).strip().upper() for f in (form_types or []) if str(f).strip()}

    periods: dict[tuple[str, str], dict[str, Any]] = {}
    values: dict[tuple[str, str, str], dict[str, Any]] = {}

    for kpi, chain in KPI_TAGS.items():
        for prio, (ns, tag) in enumerate(chain):
            node = (facts.get(ns) or {}).get(tag)
            if not node:
                continue
            if kpi == "sharesOutstanding":
                prefer: tuple[str, ...] = ("shares",)
            elif kpi == "epsDiluted":
                prefer = ("USD/shares",)
            else:
                prefer = ("USD",)
            unit, vals = _pick_unit(node.get("units", {}) or {}, prefer)
            duration = kpi in DURATION_KPIS
            for f in vals:
                form = str(f.get("form", "")).upper()
                if forms_filter and form not in forms_filter:
                    continue
                if kpi == "sharesOutstanding" and "start" not in f:
                    ptype = _classify(f, duration=False)
                else:
                    ptype = _classify(f, duration=duration)
                if ptype is None:
                    continue
                end = f.get("end")
                if not end or f.get("val") is None:
                    continue
                filed = f.get("filed") or ""
                key = (kpi, ptype, end)
                prev = values.get(key)
                # Prefer higher-priority tag; within the same tag prefer the latest filing (restatements).
                if prev is None or prio < prev["prio"] or (prio == prev["prio"] and filed >= prev["filed"]):
                    values[key] = {"prio": prio, "filed": filed, "val": f.get("val"), "unit": unit,
                                   "tag": f"{ns}:{tag}", "start": f.get("start"), "fp": f.get("fp"),
                                   "fy": f.get("fy"), "form": f.get("form"), "accn": f.get("accn")}

                is_primary_form = form in ANNUAL_FORMS | QUARTERLY_FORMS
                if kpi == "sharesOutstanding":
                    # Cover-page share counts are dated after the period end; never create periods from them.
                    continue
                pkey = (ptype, end)
                meta = periods.get(pkey)
                if meta is None:
                    if not is_primary_form:
                        continue
                    periods[pkey] = {"start": f.get("start") if duration else None, "form": f.get("form"),
                                     "filed": filed, "accn": f.get("accn"), "primary": True}
                else:
                    if duration and kpi in DURATION_KPIS and f.get("start") and not meta.get("start"):
                        meta["start"] = f.get("start")
                    if is_primary_form and filed >= (meta.get("filed") or ""):
                        meta.update({"form": f.get("form"), "filed": filed, "accn": f.get("accn")})

    rows: list[dict[str, Any]] = []
    for (ptype, end), meta in periods.items():
        if period in ("annual", "quarterly") and ptype != period:
            continue
        if date_from and end < date_from.isoformat():
            continue
        if date_to and end > date_to.isoformat():
            continue
        row: dict[str, Any] = {
            "mode": "financials",
            "ticker": ticker,
            "cik": cik,
            "companyName": facts_doc.get("entityName"),
            "periodType": ptype,
            "fiscalYear": None,
            "fiscalPeriod": None,
            "periodStart": meta.get("start"),
            "periodEnd": end,
            "form": meta.get("form"),
            "filedDate": meta.get("filed"),
            "accessionNumber": meta.get("accn"),
        }
        row["indexUrl"] = filing_urls(cik, meta["accn"], None)[1] if meta.get("accn") else None
        sources: dict[str, str] = {}
        currency = None
        for kpi in OUTPUT_KPIS:
            v = values.get((kpi, ptype, end))
            row[kpi] = v["val"] if v else None
            if v:
                sources[kpi] = v["tag"]
                u = str(v["unit"] or "")
                if currency is None and kpi not in ("epsDiluted", "sharesOutstanding"):
                    currency = "USD" if u.startswith("USD") else (u or None)
        derived: list[str] = []
        if row["grossProfit"] is None and row["revenue"] is not None:
            cor = values.get(("costOfRevenue", ptype, end))
            if cor is not None:
                row["grossProfit"] = row["revenue"] - cor["val"]
                derived.append("grossProfit=revenue-costOfRevenue")
                sources["grossProfit"] = "derived"
        eq = values.get(("stockholdersEquity", ptype, end))
        if row["totalLiabilities"] is None and row["totalAssets"] is not None and eq is not None:
            row["totalLiabilities"] = row["totalAssets"] - eq["val"]
            derived.append("totalLiabilities=totalAssets-stockholdersEquity")
            sources["totalLiabilities"] = "derived"
        row["stockholdersEquity"] = eq["val"] if eq else None
        if eq:
            sources["stockholdersEquity"] = eq["tag"]
        row["currency"] = currency or "USD"
        row["sources"] = sources
        row["derived"] = derived or None
        if all(row[k] is None for k in OUTPUT_KPIS):
            continue
        rows.append(row)

    # Comparative prior-year balance sheets inside 10-Qs can create a "quarterly" row at the
    # fiscal year end. Drop quarterly rows that coincide with an annual period end and carry no
    # quarterly income-statement data.
    annual_ends = {r["periodEnd"] for r in rows if r["periodType"] == "annual"}
    rows = [
        r for r in rows
        if not (r["periodType"] == "quarterly" and r["periodEnd"] in annual_ends
                and all(r[k] is None for k in ("revenue", "netIncome", "operatingIncome", "epsDiluted")))
    ]
    _attach_shares(rows, facts)
    # Drop rows whose only populated KPI is a share count (cover-page artifacts, not statement periods).
    core = [k for k in OUTPUT_KPIS if k != "sharesOutstanding"]
    rows = [r for r in rows if any(r[k] is not None for k in core)]
    _attach_fiscal_labels(rows)
    rows.sort(key=lambda r: (r["periodEnd"], r["periodType"] == "annual"), reverse=True)
    return rows


def _attach_shares(rows: list[dict[str, Any]], facts: dict[str, Any]) -> None:
    """dei:EntityCommonStockSharesOutstanding is a cover-page value dated shortly after period end."""
    points: list[tuple[str, Any, str]] = []
    for ns, tag in KPI_TAGS["sharesOutstanding"][:2]:
        node = (facts.get(ns) or {}).get(tag)
        if not node:
            continue
        _, vals = _pick_unit(node.get("units", {}) or {}, ("shares",))
        for f in vals:
            if f.get("end") and f.get("val") is not None and "start" not in f:
                points.append((f["end"], f["val"], f"{ns}:{tag}"))
        if points:
            break
    points.sort(key=lambda p: p[0])
    for row in rows:
        src = row["sources"].get("sharesOutstanding", "")
        if row.get("sharesOutstanding") is not None and "WeightedAverage" not in src:
            continue
        end = row["periodEnd"]
        best = None
        for d, val, tag in points:
            if d >= end and _days(end, d) <= 120:
                best = (val, tag)
                break
        if best is None:
            for d, val, tag in reversed(points):
                if d <= end and _days(d, end) <= 120:
                    best = (val, tag)
                    break
        if best:
            row["sharesOutstanding"] = best[0]
            row["sources"]["sharesOutstanding"] = best[1]


def _attach_fiscal_labels(rows: list[dict[str, Any]], fye_hint: str | None = None) -> None:
    """Label fiscal year/quarter from the company's fiscal calendar.

    fy/fp on XBRL facts refer to the filing they appear in, so comparative periods carry a
    later filing's fy. Instead infer the fiscal-year-end month from annual periods.
    Fiscal year label = calendar year in which the fiscal year ends.
    """
    annual_ends = sorted({r["periodEnd"] for r in rows if r["periodType"] == "annual"})
    fye_month = int(annual_ends[-1][5:7]) if annual_ends else None
    if fye_month is None and fye_hint and len(str(fye_hint)) == 4 and str(fye_hint).isdigit():
        fye_month = int(str(fye_hint)[:2])
    for r in rows:
        end = date.fromisoformat(r["periodEnd"])
        if r["periodType"] == "annual":
            r["fiscalYear"] = end.year if (fye_month is None or end.month <= fye_month or fye_month >= 6) else end.year + 1
            # Annual period end defines its own fiscal year label: year of the period end,
            # except FYEs in Jan-May which some companies label by the following year. Keep end year.
            r["fiscalYear"] = end.year
            r["fiscalPeriod"] = "FY"
            continue
        if fye_month is None:
            r["fiscalYear"] = end.year
            r["fiscalPeriod"] = None
            continue
        fy = end.year if end.month <= fye_month else end.year + 1
        r["fiscalYear"] = fy
        months_before_fye = (fye_month - end.month) % 12
        q = 4 - (months_before_fye // 3)
        r["fiscalPeriod"] = f"Q{q}" if q in (1, 2, 3, 4) else None
