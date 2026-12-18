"""Apify Actor entry point: SEC EDGAR Filings, XBRL Financials & Full-Text Search."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from apify import Actor

from .edgar_client import CompanyNotFound, EdgarClient, EdgarError

log = logging.getLogger("sec_edgar_intel")

MODES = ("company_filings", "financials", "full_text_search")
PPE_EVENT_RESULT = "result-item"
PPE_EVENT_START = "actor-start"


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in value.replace("\n", ",").replace(";", ",").split(",")]
        return [p for p in parts if p]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for v in value:
            if isinstance(v, dict):  # requestListSources-style objects
                v = v.get("value") or v.get("url") or ""
            out.extend(_as_list(v) if not isinstance(v, (int, float)) else [str(v)])
        return out
    if isinstance(value, (int, float)):
        return [str(int(value))]
    return []


def normalize_input(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}
    mode = str(raw.get("mode") or "company_filings").strip()
    if mode not in MODES:
        raise EdgarError(f"Unknown mode {mode!r}; expected one of {', '.join(MODES)}")
    try:
        mr = raw.get("maxResults")
        max_results = 25 if mr in (None, "") else int(mr)
    except (TypeError, ValueError):
        max_results = 25
    max_results = max(1, min(max_results, 500))
    period = str(raw.get("periodType") or "all").strip().lower()
    if period not in ("all", "annual", "quarterly"):
        period = "all"
    cfg = {
        "mode": mode,
        "tickers": _as_list(raw.get("tickers")),
        "formTypes": [f.upper() for f in _as_list(raw.get("formTypes"))],
        "searchQuery": (raw.get("searchQuery") or "").strip() if isinstance(raw.get("searchQuery"), str) else "",
        "dateFrom": (raw.get("dateFrom") or None),
        "dateTo": (raw.get("dateTo") or None),
        "maxResults": max_results,
        "userAgent": (raw.get("userAgent") or None),
        "periodType": period,
        "includeSnippets": bool(raw.get("includeSnippets", True)),
    }
    if cfg["mode"] in ("company_filings", "financials") and not cfg["tickers"]:
        cfg["tickers"] = ["AAPL"]
    if cfg["mode"] == "full_text_search" and not cfg["searchQuery"]:
        raise EdgarError("searchQuery is required when mode = full_text_search")
    return cfg


async def run_mode(client: EdgarClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    mode = cfg["mode"]
    if mode == "company_filings":
        return await client.company_filings(cfg["tickers"], cfg["formTypes"], cfg["dateFrom"], cfg["dateTo"], cfg["maxResults"])
    if mode == "financials":
        return await client.financials(cfg["tickers"], cfg["formTypes"], cfg["dateFrom"], cfg["dateTo"],
                                       cfg["maxResults"], period=cfg["periodType"])
    return await client.full_text_search(cfg["searchQuery"], cfg["formTypes"], cfg["dateFrom"], cfg["dateTo"],
                                         cfg["maxResults"], identifiers=cfg["tickers"] or None,
                                         include_snippets=cfg["includeSnippets"])


async def _charge(event_name: str, count: int = 1) -> bool:
    """Charge a pay-per-event event. Returns False if the user's max charge limit is reached.

    No-ops gracefully when running locally or when the Actor is not PPE-priced.
    """
    charge = getattr(Actor, "charge", None)
    if charge is None or count <= 0:
        return True
    try:
        result = await charge(event_name=event_name, count=count)
    except Exception as exc:  # local runs / PPE not configured / unknown event
        log.debug("charge(%s) skipped: %s", event_name, exc)
        return True
    if getattr(result, "event_charge_limit_reached", False):
        return False
    return True


async def main() -> None:
    async with Actor:
        cfg = normalize_input(await Actor.get_input())
        Actor.log.info("SEC EDGAR Intel starting: mode=%s tickers=%s forms=%s maxResults=%s",
                       cfg["mode"], cfg["tickers"], cfg["formTypes"], cfg["maxResults"])
        await _charge(PPE_EVENT_START, 1)
        try:
            async with EdgarClient(user_agent=cfg["userAgent"]) as client:
                items = await run_mode(client, cfg)
                Actor.log.info("Fetched %d items in %d SEC requests", len(items), client.request_count)
        except CompanyNotFound as exc:
            await Actor.set_status_message(f"Company not found: {exc}")
            await Actor.fail(status_message=f"Company not found: {exc}", exit_code=1)
            return
        except EdgarError as exc:
            await Actor.fail(status_message=str(exc), exit_code=1)
            return

        pushed = 0
        for item in items:
            if not await _charge(PPE_EVENT_RESULT, 1):
                Actor.log.warning("User max charge limit reached after %d items; stopping.", pushed)
                break
            await Actor.push_data(item)
            pushed += 1
        await Actor.set_status_message(f"Done: {pushed} {cfg['mode']} items saved to dataset.")
        summary = {"mode": cfg["mode"], "itemsPushed": pushed, "input": cfg}
        await Actor.set_value("SUMMARY", summary)


if __name__ == "__main__":
    asyncio.run(main())
