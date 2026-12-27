#!/usr/bin/env python3
"""
HYPE Monitor — Production Live Data Fetcher (Zero API-Key, Stdlib Only)

Aggregates real-time production data strictly conforming to AGENTS.md DATA_PAYLOAD:
  1. Hyperliquid Public Node (api.hyperliquid.xyz/info):
     - Perp market price, 24h change, OI, 8h funding rate, 24h volume
     - HYPE tokenDetails (totalSupply / burned supply)
     - 1d candleSnapshot (daily HYPE prices for accurate USD <-> HYPE conversion)
  2. DefiLlama (api.llama.fi):
     - dailyFees (30d protocol fee revenue)
     - dailyHoldersRevenue (30d Assistance Fund HYPE buybacks in USD)
  3. CryptoETF.today Open MCP (mcp.cryptoetf.today/mcp):
     - get_asset_flows(asset="hyp") (daily US spot HYPE ETF net flows: BHYP, HYPG, THYP)
     - get_etf_holdings(asset="hyp") (ETF net assets & HYPE holdings)
  4. Hypurrscan Public API (api.hypurrscan.io):
     - unstakingQueue (live future 7-day unbonding queue & top whales)
     - globalAliases (known on-chain address labels)
  5. DefiLlama Unlocks (defillama.com/unlocks/hyperliquid):
     - Actual HyperLabs -> Core Contributors monthly on-chain distributions (6m)
     - Free-float circulating supply

Strict Degradation Guarantee:
  If any upstream source fails or times out, that field is explicitly set to None
  (never fabricated as 0 or mock numbers) so index.html degrades cleanly to
  "Data Pending / Unavailable".
"""

import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
HYPE_TOKEN_ID = "0x0d01dc56dcaaca66ad901c959b4011ec"
# Hyperliquid Core Contributors allocation: 238,000,000 HYPE over 24 monthly vesting windows (~9.9167M/mo ceiling)
CORE_CONTRIB_NOMINAL_MONTHLY_HYPE = 9916667

# Verified institutional multi-wallet entity labels (takes precedence over anonymous fallback)
CUSTOM_ENTITY_LABELS = {
    "0x1ddf630620b6f46f608f4723b569c42225bd0977": "Hyperliquid Strategies (PURR)",
    "0x6788a77eab0023851b1b7b4ad6b1cc0a79afbcf1": "Hyperliquid Strategies (PURR)",
    "0x3e71175af4d2a685411d4bb3c9550b525b2fb9eb": "Hyperliquid Strategies (PURR)",
    "0x80d70db097193ad5a60d434329e72251c19609b9": "Hyperliquid Strategies (PURR)",
    "0xdc94648b243ba2b3e627d7984018b72d96ffb55f": "Hyperliquid Strategies (PURR)",
}


def http_request(url, payload=None, headers=None, timeout=20):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def safe_float(val):
    try:
        num = float(val)
        if num != num or num in (float("inf"), float("-inf")):
            return None
        return num
    except (TypeError, ValueError):
        return None


def fetch_hyperliquid_market():
    raw = http_request("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
    j = json.loads(raw)
    universe = j[0]["universe"]
    ctxs = j[1]
    for i, u in enumerate(universe):
        if u.get("name") == "HYPE":
            c = ctxs[i]
            mark_px = safe_float(c.get("markPx"))
            prev_px = safe_float(c.get("prevDayPx"))
            oi_coins = safe_float(c.get("openInterest"))
            funding_1h = safe_float(c.get("funding"))
            vol_24h = safe_float(c.get("dayNtlVlm"))
            chg_pct = (
                round(((mark_px - prev_px) / prev_px) * 100, 4)
                if mark_px is not None and prev_px and prev_px > 0
                else None
            )
            return {
                "priceUsd": round(mark_px, 4) if mark_px is not None else None,
                "priceChange24hPct": chg_pct,
                "openInterestUsd": round(oi_coins * mark_px, 2)
                if oi_coins is not None and mark_px is not None
                else None,
                "fundingRate8hPct": round(funding_1h * 8 * 100, 6)
                if funding_1h is not None
                else None,
                "volume24hUsd": round(vol_24h, 2) if vol_24h is not None else None,
            }
    return None


def fetch_hyperliquid_token_details():
    raw = http_request(
        "https://api.hyperliquid.xyz/info",
        {"type": "tokenDetails", "tokenId": HYPE_TOKEN_ID},
        timeout=25,
    )
    j = json.loads(raw)
    return {
        "maxSupply": safe_float(j.get("maxSupply")),
        "totalSupply": safe_float(j.get("totalSupply")),
        "l1CirculatingSupply": safe_float(j.get("circulatingSupply")),
        "spotMarkPx": safe_float(j.get("markPx")),
    }


def fetch_hyperliquid_daily_prices(days=200):
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    raw = http_request(
        "https://api.hyperliquid.xyz/info",
        {
            "type": "candleSnapshot",
            "req": {"coin": "HYPE", "interval": "1d", "startTime": start_ms, "endTime": now_ms},
        },
        timeout=20,
    )
    candles = json.loads(raw)
    by_date = {}
    for c in candles:
        ts = c.get("t")
        close_px = safe_float(c.get("c"))
        high_px = safe_float(c.get("h"))
        low_px = safe_float(c.get("l"))
        if ts is None or close_px is None:
            continue
        dt = datetime.datetime.fromtimestamp(ts / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
        typical = (
            round((high_px + low_px + close_px) / 3.0, 4)
            if high_px is not None and low_px is not None
            else close_px
        )
        by_date[dt] = {"close": close_px, "typical": typical}
    return by_date


def fetch_defillama_fees(data_type):
    url = f"https://api.llama.fi/summary/fees/hyperliquid?dataType={data_type}"
    raw = http_request(url, timeout=25)
    j = json.loads(raw)
    chart = j.get("totalDataChart", [])
    result = {}
    for item in chart[-35:]:
        if not isinstance(item, list) or len(item) < 2:
            continue
        ts, val = item[0], safe_float(item[1])
        dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
        result[dt] = val
    return result


def call_cryptoetf_mcp(tool_name, arguments):
    raw = http_request(
        "https://mcp.cryptoetf.today/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        headers={"Accept": "application/json, text/event-stream"},
        timeout=20,
    )
    data_obj = None
    for line in raw.splitlines():
        if line.startswith("data:"):
            data_obj = json.loads(line[5:].strip())
            break
    if data_obj is None:
        data_obj = json.loads(raw)
    text = data_obj.get("result", {}).get("content", [{}])[0].get("text", "")
    return json.loads(text)


def fetch_cryptoetf_hype():
    flows_json = call_cryptoetf_mcp("get_asset_flows", {"asset": "hyp"})
    holdings_json = None
    try:
        holdings_json = call_cryptoetf_mcp("get_etf_holdings", {"asset": "hyp"})
    except Exception:
        holdings_json = None
    return flows_json, holdings_json


def fetch_hypurrscan_unstaking():
    q_raw = http_request("https://api.hypurrscan.io/unstakingQueue", timeout=25)
    queue = json.loads(q_raw)
    aliases = {}
    try:
        a_raw = http_request("https://api.hypurrscan.io/globalAliases", timeout=15)
        aliases = json.loads(a_raw)
    except Exception:
        aliases = {}
    return queue, aliases


def fetch_hyperliquid_staking_emission():
    raw = http_request("https://api.hyperliquid.xyz/info", {"type": "validatorSummaries"}, timeout=20)
    validators = json.loads(raw)
    if not isinstance(validators, list) or not validators:
        return None

    total_staked_hype = 0.0
    weighted_gross_apr_sum = 0.0
    weighted_stake_hype = 0.0

    for v in validators:
        if not isinstance(v, dict) or not v.get("isActive") or v.get("isJailed"):
            continue
        stake_wei = safe_float(v.get("stake"))
        if stake_wei is None or stake_wei <= 0:
            continue
        stake_hype = stake_wei / 1e8
        total_staked_hype += stake_hype

        comm = safe_float(v.get("commission"))
        if comm is None or comm < 0 or comm >= 0.99:
            comm = 0.0

        day_apr = None
        for stat_entry in v.get("stats") or []:
            if isinstance(stat_entry, list) and len(stat_entry) >= 2 and stat_entry[0] == "day":
                day_apr = safe_float((stat_entry[1] or {}).get("predictedApr"))
                break
        if day_apr is not None and day_apr > 0:
            gross_apr = day_apr / (1.0 - comm)
            weighted_gross_apr_sum += stake_hype * gross_apr
            weighted_stake_hype += stake_hype

    if total_staked_hype <= 0 or weighted_stake_hype <= 0:
        return None

    apr_pct = (weighted_gross_apr_sum / weighted_stake_hype) * 100.0
    daily_hype = (total_staked_hype * (apr_pct / 100.0)) / 365.0
    return {
        "dailyHype": round(daily_hype, 2),
        "totalStakedHype": round(total_staked_hype, 2),
        "aprPct": round(apr_pct, 4),
        "sourceMode": "live",
    }


def fetch_defillama_unlocks():
    html = http_request("https://defillama.com/unlocks/hyperliquid", timeout=25)
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html)
    if not m:
        return None
    nd = json.loads(m.group(1))
    pp = nd.get("props", {}).get("pageProps", {})
    emissions = pp.get("emissions", {})
    market_data = pp.get("initialTokenMarketData", {})
    return {
        "events": emissions.get("events", []),
        "circSupplyFloat": safe_float(market_data.get("circSupply")),
        "maxSupply": safe_float(market_data.get("maxSupply")),
    }


def fetch_all():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    today_str = now_utc.strftime("%Y-%m-%d")

    tasks = {
        "market": fetch_hyperliquid_market,
        "tokenDetails": fetch_hyperliquid_token_details,
        "stakingEmission": fetch_hyperliquid_staking_emission,
        "dailyPrices": fetch_hyperliquid_daily_prices,
        "dailyFees": lambda: fetch_defillama_fees("dailyFees"),
        "dailyHoldersRevenue": lambda: fetch_defillama_fees("dailyHoldersRevenue"),
        "cryptoEtf": fetch_cryptoetf_hype,
        "hypurrscanUnstaking": fetch_hypurrscan_unstaking,
        "defillamaUnlocks": fetch_defillama_unlocks,
    }

    results = {}
    errors = {}
    with ThreadPoolExecutor(max_workers=9) as pool:
        futures = {k: pool.submit(fn) for k, fn in tasks.items()}
        for k, fut in futures.items():
            try:
                results[k] = fut.result()
            except Exception as exc:
                results[k] = None
                errors[k] = str(exc)

    market = results["market"]
    token_details = results["tokenDetails"] or {}
    daily_prices = results["dailyPrices"] or {}
    spot_price = (
        market.get("priceUsd")
        if market and market.get("priceUsd") is not None
        else token_details.get("spotMarkPx")
    )

    def lookup_price(date_str):
        if date_str in daily_prices:
            return daily_prices[date_str]["typical"]
        # Fallback to closest prior date if available
        prior = [d for d in daily_prices.keys() if d <= date_str]
        if prior:
            return daily_prices[max(prior)]["typical"]
        return spot_price

    # -------------------------------------------------------------------------
    # 1. Buybacks30d (DefiLlama dailyHoldersRevenue = Assistance Fund buybacks)
    #    & ProtocolRevenue30d (DefiLlama dailyFees)
    # -------------------------------------------------------------------------
    fees_map = results["dailyFees"]
    holders_rev_map = results["dailyHoldersRevenue"]

    protocol_revenue_30d = None
    if isinstance(fees_map, dict) and fees_map:
        sorted_fee_dates = sorted(fees_map.keys())[-30:]
        protocol_revenue_30d = [
            {"date": d, "feeRevenueUsd": round(fees_map[d], 2) if fees_map[d] is not None else None}
            for d in sorted_fee_dates
        ]

    buybacks_30d = None
    if isinstance(holders_rev_map, dict) and holders_rev_map:
        sorted_bb_dates = sorted(holders_rev_map.keys())[-30:]
        buybacks_30d = []
        for d in sorted_bb_dates:
            usd_val = holders_rev_map[d]
            px = lookup_price(d)
            if usd_val is not None and px and px > 0:
                hype_amt = round(usd_val / px, 2)
                buybacks_30d.append(
                    {
                        "date": d,
                        "hypeAmount": hype_amt,
                        "usdValue": round(usd_val, 2),
                        "avgPriceUsd": round(px, 4),
                    }
                )
            else:
                buybacks_30d.append(
                    {
                        "date": d,
                        "hypeAmount": None,
                        "usdValue": round(usd_val, 2) if usd_val is not None else None,
                        "avgPriceUsd": round(px, 4) if px else None,
                    }
                )

    # -------------------------------------------------------------------------
    # 2. ETF Flows (CryptoETF.today MCP: US Spot HYPE ETFs — BHYP, HYPG, THYP)
    #    Weekends and unclosed current day with 0 are strictly mapped to null
    #    (never fabricating 0 on non-trading / unclosed days).
    # -------------------------------------------------------------------------
    etf_flows = None
    etf_meta = None
    if results["cryptoEtf"]:
        flows_json, holdings_json = results["cryptoEtf"]
        raw_days = (flows_json or {}).get("days", [])
        if raw_days:
            # Exclude today if today has not reported yet (netFlowUsdM == 0 and date >= today_str)
            filtered_days = [
                d for d in raw_days if not (d.get("date") == today_str and safe_float(d.get("netFlowUsdM")) == 0.0)
            ][-30:]
            etf_flows = []
            for row in filtered_days:
                d_str = row.get("date")
                flow_m = safe_float(row.get("netFlowUsdM"))
                if not d_str:
                    continue
                weekday = datetime.date.fromisoformat(d_str).weekday()
                # Sat (5) / Sun (6) US ETF market closed -> null (do not fabricate 0)
                if weekday >= 5 and (flow_m is None or flow_m == 0.0):
                    etf_flows.append({"date": d_str, "netFlowUsd": None, "netFlowHype": None})
                    continue
                if flow_m is None:
                    etf_flows.append({"date": d_str, "netFlowUsd": None, "netFlowHype": None})
                    continue
                flow_usd = round(flow_m * 1_000_000, 2)
                px = lookup_price(d_str)
                flow_hype = round(flow_usd / px, 2) if px and px > 0 else None
                etf_flows.append(
                    {
                        "date": d_str,
                        "netFlowUsd": flow_usd,
                        "netFlowHype": flow_hype,
                    }
                )

        if holdings_json and isinstance(holdings_json.get("assets"), list) and holdings_json["assets"]:
            a0 = holdings_json["assets"][0]
            etf_meta = {
                "asOf": a0.get("asOf"),
                "netAssetsUsd": safe_float(a0.get("netAssetsUsd")),
                "coinsHeld": safe_float(a0.get("coins")),
                "supplyPct": safe_float(a0.get("supplyPct")),
                "funds": [f.get("ticker") for f in a0.get("funds", []) if f.get("ticker")],
            }

    # -------------------------------------------------------------------------
    # 3. Whale Unstaking Queue (Hypurrscan /unstakingQueue, future 7 days)
    # -------------------------------------------------------------------------
    unstaking = None
    if results["hypurrscanUnstaking"]:
        queue, aliases = results["hypurrscanUnstaking"]
        if isinstance(queue, list):
            # Future pending expirations only (time > now_ms, within next 7-8 days)
            upcoming = [
                item
                for item in queue
                if isinstance(item, dict)
                and safe_float(item.get("time")) is not None
                and item["time"] > now_ms
                and safe_float(item.get("wei")) is not None
                and item["wei"] > 0
            ]
            # Build contiguous 7-day buckets starting from today_utc (or tomorrow if nothing left today)
            by_day = {}
            for offset in range(7):
                day_str = (now_utc + datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
                by_day[day_str] = {"hype": 0.0, "whaleCount": 0, "txCount": 0}

            # Include 8th day if timestamps extend slightly past 7*24h due to timezone alignment
            for item in upcoming:
                ts_ms = int(item["time"])
                day_str = datetime.datetime.fromtimestamp(ts_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
                hype_amt = item["wei"] / 1e8
                if day_str not in by_day:
                    by_day[day_str] = {"hype": 0.0, "whaleCount": 0, "txCount": 0}
                by_day[day_str]["hype"] += hype_amt
                by_day[day_str]["txCount"] += 1
                if hype_amt >= 10000:
                    by_day[day_str]["whaleCount"] += 1

            sorted_days = sorted(by_day.keys())[:7]
            schedule_7d = []
            for d_str in sorted_days:
                h_amt = round(by_day[d_str]["hype"], 2)
                schedule_7d.append(
                    {
                        "date": d_str,
                        "hypeAmount": h_amt,
                        "usdValue": round(h_amt * spot_price, 2) if spot_price else None,
                        "whaleCount": by_day[d_str]["whaleCount"],
                    }
                )

            # Top 12 upcoming whale unstaking entries by HYPE size
            top_whales = sorted(upcoming, key=lambda x: x["wei"], reverse=True)[:12]
            whales = []
            for w in top_whales:
                addr = str(w.get("user", "Unknown"))
                h_amt = round(w["wei"] / 1e8, 2)
                ts_iso = datetime.datetime.fromtimestamp(w["time"] / 1000, datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                alias = (
                    CUSTOM_ENTITY_LABELS.get(addr.lower())
                    or aliases.get(addr)
                    or aliases.get(addr.lower())
                    or "On-Chain Staker"
                )
                whales.append(
                    {
                        "address": addr,
                        "amountHype": h_amt,
                        "unlockTimestamp": ts_iso,
                        "label": str(alias),
                    }
                )

            unstaking = {"schedule7d": schedule_7d, "whales": whales}

    # -------------------------------------------------------------------------
    # 4. Monthly Unlocks & Actual Distributions (DefiLlama Unlocks — last 6m)
    #    Tracks actual on-chain HYPE transferred from HyperLabs to Core Contributors
    #    against the ~9.92M/mo nominal vesting ceiling.
    #    Conservative sell pressure bound: estimatedSellHype = actual claimed/distributed.
    # -------------------------------------------------------------------------
    unlocks_monthly_6m = None
    circ_supply_float = None
    if results["defillamaUnlocks"]:
        ul = results["defillamaUnlocks"]
        circ_supply_float = ul.get("circSupplyFloat")
        events = ul.get("events", [])
        # Aggregate Core Contributors events by YYYY-MM
        claimed_by_month = {}
        for ev in events:
            desc = str(ev.get("description", ""))
            if "Core Contributors" not in desc:
                continue
            ts = ev.get("timestamp")
            tokens = ev.get("noOfTokens") or []
            if ts is None or not tokens:
                continue
            amt = sum(safe_float(x) or 0.0 for x in tokens)
            ym = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m")
            claimed_by_month[ym] = claimed_by_month.get(ym, 0.0) + amt

        # Build last 6 months ending at current month (now_utc)
        months_6 = []
        y, m = now_utc.year, now_utc.month
        for _ in range(6):
            months_6.append(f"{y:04d}-{m:02d}")
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        months_6.reverse()

        # Monthly average HYPE prices from Hyperliquid candleSnapshot
        month_prices = {}
        for d_str, px_obj in daily_prices.items():
            ym = d_str[:7]
            month_prices.setdefault(ym, []).append(px_obj["close"])

        if any(ym in claimed_by_month for ym in months_6):
            unlocks_monthly_6m = []
            for ym in months_6:
                claimed = round(claimed_by_month.get(ym, 0.0), 2) if ym in claimed_by_month else None
                avg_px = (
                    round(sum(month_prices[ym]) / len(month_prices[ym]), 2)
                    if ym in month_prices and month_prices[ym]
                    else spot_price
                )
                unlocks_monthly_6m.append(
                    {
                        "month": ym,
                        "nominalUnlockHype": CORE_CONTRIB_NOMINAL_MONTHLY_HYPE,
                        "claimedHype": claimed,
                        # Conservative upper bound: actual on-chain distributed tokens from HyperLabs
                        "estimatedSellHype": claimed,
                        "avgPriceUsd": avg_px,
                    }
                )

    # Active source provenance list
    active_sources = []
    if market:
        active_sources.append("Hyperliquid Public Node")
    if fees_map or holders_rev_map or results["defillamaUnlocks"]:
        active_sources.append("DefiLlama")
    if etf_flows:
        active_sources.append("CryptoETF.today")
    if unstaking:
        active_sources.append("Hypurrscan")

    total_supply = token_details.get("totalSupply") or token_details.get("maxSupply")
    circ_supply = circ_supply_float or token_details.get("l1CirculatingSupply")

    staking_emission = results["stakingEmission"] or {
        "dailyHype": None,
        "totalStakedHype": None,
        "aprPct": None,
        "sourceMode": "fallback",
    }

    payload = {
        "meta": {
            "asOf": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "PRODUCTION LIVE: " + (" + ".join(active_sources) if active_sources else "Unavailable"),
            "currency": "USD",
            "totalSupplyHype": round(total_supply, 2) if total_supply else None,
            "circulatingSupplyHype": round(circ_supply, 2) if circ_supply else None,
            "l1CirculatingSupplyHype": round(token_details["l1CirculatingSupply"], 2)
            if token_details.get("l1CirculatingSupply")
            else None,
            "etfMeta": etf_meta,
            "fetchErrors": errors if errors else None,
        },
        "market": market,
        "stakingEmission": staking_emission,
        "buybacks30d": buybacks_30d,
        "etfFlows": etf_flows,
        "protocolRevenue30d": protocol_revenue_30d,
        "unstaking": unstaking,
        "unlocksMonthly6m": unlocks_monthly_6m,
    }
    return payload


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_data.json")
    payload = fetch_all()
    if payload["meta"]["source"].endswith("Unavailable"):
        print("Error: All upstream sources failed; preserving existing snapshot.", file=sys.stderr)
        sys.exit(1)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")

    # Print audit summary
    bb_hype = sum(x["hypeAmount"] for x in (payload["buybacks30d"] or []) if x["hypeAmount"] is not None)
    bb_usd = sum(x["usdValue"] for x in (payload["buybacks30d"] or []) if x["usdValue"] is not None)
    fee_usd = sum(x["feeRevenueUsd"] for x in (payload["protocolRevenue30d"] or []) if x["feeRevenueUsd"] is not None)
    etf_usd = sum(x["netFlowUsd"] for x in (payload["etfFlows"] or []) if x["netFlowUsd"] is not None)
    etf_hype = sum(x["netFlowHype"] for x in (payload["etfFlows"] or []) if x["netFlowHype"] is not None)
    unstake_hype = sum(x["hypeAmount"] for x in ((payload["unstaking"] or {}).get("schedule7d") or []))
    latest_ul = (payload["unlocksMonthly6m"] or [{}])[-1]

    print(f"Saved live snapshot -> {out_path}")
    print(f"  Source   : {payload['meta']['source']}")
    print(f"  AsOf     : {payload['meta']['asOf']}")
    if payload["market"]:
        print(f"  Price    : ${payload['market']['priceUsd']} (OI: ${payload['market']['openInterestUsd'] or 0:,.0f}, Funding8h: {payload['market']['fundingRate8hPct']}%)")
    else:
        print("  Price    : Data Pending / Unavailable")
    print(f"  Supply   : Circ {payload['meta']['circulatingSupplyHype'] or 0:,.0f} / Total {payload['meta']['totalSupplyHype'] or 0:,.0f}")
    se = payload.get("stakingEmission") or {}
    print(f"  PoS Emit : {se.get('dailyHype')} HYPE/day (Staked: {se.get('totalStakedHype')}, APR: {se.get('aprPct')}%, mode={se.get('sourceMode')})")
    conv_str = f"{bb_usd / fee_usd * 100:.1f}%" if fee_usd > 0 else "N/A"
    print(f"  Buyback30: {bb_hype:,.0f} HYPE (${bb_usd:,.0f}) | Fees30: ${fee_usd:,.0f} ({conv_str})")
    print(f"  ETF 30d  : ${etf_usd:,.0f} ({etf_hype:,.0f} HYPE) | NetAssets: {payload['meta'].get('etfMeta')}")
    print(f"  Unstake7d: {unstake_hype:,.0f} HYPE | Top whale: {payload['unstaking']['whales'][0] if payload['unstaking'] and payload['unstaking']['whales'] else None}")
    print(f"  UnlockDec: {latest_ul}")
    if payload["meta"].get("fetchErrors"):
        print(f"  Errors   : {payload['meta']['fetchErrors']}")


if __name__ == "__main__":
    main()
