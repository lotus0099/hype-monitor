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
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
HYPE_TOKEN_ID = "0x0d01dc56dcaaca66ad901c959b4011ec"
HYPEREVM_BRIDGE_ADDR = "0x2222222222222222222222222222222222222222"
DEFAULT_HYPE_SPOT_PAIRS = {"@107", "@207", "@232", "@255"}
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


def http_request(url, payload=None, headers=None, timeout=12, retries=2):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")

    last_exc = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_exc = exc
            # Only retry rate-limit (429) or transient 5xx responses
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= retries:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt >= retries:
                raise
        time.sleep(0.8 * (2**attempt))
    raise last_exc


def write_json_atomic(path, payload):
    """Write JSON atomically via temp file + fsync + os.replace; reject NaN/Infinity."""
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    parent = os.path.dirname(os.path.abspath(path)) or "."
    tmp_path = os.path.join(
        parent,
        f".{os.path.basename(path)}.tmp.{os.getpid()}.{threading.get_ident()}",
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _date_lag_days(date_str, now_utc):
    if not isinstance(date_str, str) or len(date_str) < 10:
        return None
    try:
        d = datetime.date.fromisoformat(date_str[:10])
        return (now_utc.date() - d).days
    except ValueError:
        return None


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
            if mark_px is None or mark_px <= 0 or mark_px > 1_000_000:
                raise ValueError(f"Invalid HYPE markPx from Hyperliquid: {mark_px}")
            if oi_coins is not None and oi_coins < 0:
                oi_coins = None
            if vol_24h is not None and vol_24h < 0:
                vol_24h = None
            chg_pct = (
                round(((mark_px - prev_px) / prev_px) * 100, 4)
                if prev_px and prev_px > 0
                else None
            )
            return {
                "priceUsd": round(mark_px, 4),
                "priceChange24hPct": chg_pct,
                "openInterestHype": round(oi_coins, 2) if oi_coins is not None else None,
                "openInterestUsd": round(oi_coins * mark_px, 2)
                if oi_coins is not None
                else None,
                "openInterestChange24hPct": None,
                "fundingRate8hPct": round(funding_1h * 8 * 100, 6)
                if funding_1h is not None
                else None,
                "volume24hUsd": round(vol_24h, 2) if vol_24h is not None else None,
                "volume24hChangePct": None,
            }
    return None


def fetch_hyperliquid_volume_24h_delta():
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    start_ms = now_ms - 49 * 3600 * 1000
    raw = http_request(
        "https://api.hyperliquid.xyz/info",
        {
            "type": "candleSnapshot",
            "req": {"coin": "HYPE", "interval": "1h", "startTime": start_ms, "endTime": now_ms},
        },
        timeout=12,
        retries=1,
    )
    candles = json.loads(raw)
    if not isinstance(candles, list) or len(candles) < 36:
        return None
    cur_cutoff = now_ms - 24 * 3600 * 1000
    prev_cutoff = now_ms - 48 * 3600 * 1000
    cur_ntl = 0.0
    prev_ntl = 0.0
    cur_cnt = 0
    prev_cnt = 0
    for c in candles:
        t = c.get("t")
        v = safe_float(c.get("v"))
        h = safe_float(c.get("h"))
        l = safe_float(c.get("l"))
        cl = safe_float(c.get("c"))
        if t is None or v is None or v < 0 or cl is None or cl <= 0:
            continue
        px = (h + l + cl) / 3.0 if (h is not None and l is not None and h > 0 and l > 0) else cl
        ntl = v * px
        if t >= cur_cutoff:
            cur_ntl += ntl
            cur_cnt += 1
        elif t >= prev_cutoff:
            prev_ntl += ntl
            prev_cnt += 1
    if cur_cnt < 18 or prev_cnt < 18 or prev_ntl <= 0:
        return None
    return round(((cur_ntl - prev_ntl) / prev_ntl) * 100.0, 2)


def _load_seed_oi_history(local_snapshot_path=None):
    points = []
    # 1. Try local live_data.json
    paths = [local_snapshot_path] if local_snapshot_path else []
    default_local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_data.json")
    if default_local not in paths:
        paths.append(default_local)
    for p in paths:
        if p and os.path.exists(p):
            try:
                data = json.load(open(p, "r", encoding="utf-8"))
                hist = (data.get("meta") or {}).get("oiHistory") or []
                if isinstance(hist, list):
                    points.extend(hist)
                # Also extract the snapshot's own market point if present
                as_of = (data.get("meta") or {}).get("asOf")
                mkt = data.get("market") or {}
                oi_h = safe_float(mkt.get("openInterestHype"))
                if oi_h is None:
                    oi_u = safe_float(mkt.get("openInterestUsd"))
                    px = safe_float(mkt.get("priceUsd"))
                    if oi_u and px and px > 0:
                        oi_h = round(oi_u / px, 2)
                if as_of and oi_h and oi_h > 0:
                    points.append({"ts": as_of, "oiHype": oi_h})
            except Exception:
                pass
    # 2. Optional remote seed URL (used by GitHub Actions to preserve rolling history across deploys)
    seed_url = os.environ.get("HYPE_SEED_SNAPSHOT_URL", "").strip()
    if seed_url:
        try:
            raw = http_request(seed_url, timeout=8, retries=1)
            data = json.loads(raw)
            hist = (data.get("meta") or {}).get("oiHistory") or []
            if isinstance(hist, list):
                points.extend(hist)
            as_of = (data.get("meta") or {}).get("asOf")
            mkt = data.get("market") or {}
            oi_h = safe_float(mkt.get("openInterestHype"))
            if oi_h is None:
                oi_u = safe_float(mkt.get("openInterestUsd"))
                px = safe_float(mkt.get("priceUsd"))
                if oi_u and px and px > 0:
                    oi_h = round(oi_u / px, 2)
            if as_of and oi_h and oi_h > 0:
                points.append({"ts": as_of, "oiHype": oi_h})
        except Exception:
            pass
    return points


def _update_oi_history_and_delta(current_oi_hype, now_utc, seed_points):
    parsed = []
    for pt in seed_points:
        if not isinstance(pt, dict):
            continue
        ts_str = pt.get("ts")
        val = safe_float(pt.get("oiHype"))
        if not isinstance(ts_str, str) or val is None or val <= 0:
            continue
        try:
            dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            parsed.append((dt, round(val, 2)))
        except ValueError:
            continue

    if current_oi_hype is not None and current_oi_hype > 0:
        parsed.append((now_utc, round(current_oi_hype, 2)))

    # Keep last 7 days, deduplicate points within 5 minutes
    cutoff_7d = now_utc - datetime.timedelta(days=7)
    parsed = [(dt, val) for dt, val in parsed if dt >= cutoff_7d]
    parsed.sort(key=lambda x: x[0])

    deduped = []
    for dt, val in parsed:
        if deduped and abs((dt - deduped[-1][0]).total_seconds()) < 300:
            deduped[-1] = (dt, val)
        else:
            deduped.append((dt, val))

    # Find reference point closest to 24h ago (within [18h, 36h] window)
    delta_pct = None
    if current_oi_hype is not None and current_oi_hype > 0:
        best_ref = None
        best_diff = None
        for dt, val in deduped:
            age_h = (now_utc - dt).total_seconds() / 3600.0
            if 18.0 <= age_h <= 36.0 and val > 0:
                diff = abs(age_h - 24.0)
                if best_diff is None or diff < best_diff:
                    best_diff = diff
                    best_ref = val
        if best_ref is not None and best_ref > 0:
            delta_pct = round(((current_oi_hype - best_ref) / best_ref) * 100.0, 2)

    serialized = [{"ts": dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "oiHype": val} for dt, val in deduped]
    return serialized, delta_pct


def fetch_hyperliquid_token_details():
    raw = http_request(
        "https://api.hyperliquid.xyz/info",
        {"type": "tokenDetails", "tokenId": HYPE_TOKEN_ID},
        timeout=15,
    )
    j = json.loads(raw)
    max_supply = safe_float(j.get("maxSupply"))
    total_supply = safe_float(j.get("totalSupply"))
    circ_supply = safe_float(j.get("circulatingSupply"))
    spot_px = safe_float(j.get("markPx"))

    if max_supply is not None and max_supply <= 0:
        max_supply = None
    if total_supply is not None and total_supply <= 0:
        total_supply = None
    if circ_supply is not None and (
        circ_supply <= 0 or (total_supply is not None and circ_supply > total_supply * 1.01)
    ):
        circ_supply = None
    if spot_px is not None and (spot_px <= 0 or spot_px > 1_000_000):
        spot_px = None

    if total_supply is None and max_supply is None and circ_supply is None:
        raise ValueError("Invalid tokenDetails supply fields from Hyperliquid")

    return {
        "maxSupply": max_supply,
        "totalSupply": total_supply,
        "l1CirculatingSupply": circ_supply,
        "spotMarkPx": spot_px,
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
        timeout=12,
    )
    candles = json.loads(raw)
    by_date = {}
    for c in candles:
        ts = c.get("t")
        close_px = safe_float(c.get("c"))
        high_px = safe_float(c.get("h"))
        low_px = safe_float(c.get("l"))
        if ts is None or close_px is None or close_px <= 0 or close_px > 1_000_000:
            continue
        dt = datetime.datetime.fromtimestamp(ts / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
        typical = (
            round((high_px + low_px + close_px) / 3.0, 4)
            if high_px is not None and low_px is not None and high_px > 0 and low_px > 0
            else close_px
        )
        by_date[dt] = {"close": close_px, "typical": typical}
    if not by_date:
        raise ValueError("Empty daily candleSnapshot from Hyperliquid")
    return by_date


def fetch_defillama_fees(data_type):
    url = f"https://api.llama.fi/summary/fees/hyperliquid?dataType={data_type}"
    raw = http_request(url, timeout=15)
    j = json.loads(raw)
    chart = j.get("totalDataChart", [])
    result = {}
    for item in chart[-35:]:
        if not isinstance(item, list) or len(item) < 2:
            continue
        ts, val = item[0], safe_float(item[1])
        if val is not None and val < 0:
            val = None
        dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
        result[dt] = val
    if not result:
        raise ValueError(f"Empty totalDataChart from DefiLlama ({data_type})")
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


def fetch_hype_spot_pairs():
    """Return spot market coin symbols where HYPE is the base token (excludes HYPE perp)."""
    try:
        raw = http_request("https://api.hyperliquid.xyz/info", {"type": "spotMeta"}, timeout=10, retries=1)
        sm = json.loads(raw)
        hype_tokens = [t for t in (sm.get("tokens") or []) if t.get("name") == "HYPE"]
        if not hype_tokens:
            return set(DEFAULT_HYPE_SPOT_PAIRS)
        hype_idx = hype_tokens[0].get("index")
        pairs = {
            u["name"]
            for u in (sm.get("universe") or [])
            if isinstance(u.get("tokens"), list)
            and len(u["tokens"]) >= 2
            and u["tokens"][0] == hype_idx
            and u.get("name")
        }
        return pairs if pairs else set(DEFAULT_HYPE_SPOT_PAIRS)
    except Exception:
        return set(DEFAULT_HYPE_SPOT_PAIRS)


def _inspect_single_post_unlock_whale(entry, hype_pairs, aliases, now_ms=None):
    addr = entry["user"]
    addr_lower = addr.lower()
    unlocked_hype = round(entry["amt"], 2)
    min_ms = int(entry["min_t"])
    max_ms = int(entry["max_t"])
    if now_ms is None:
        now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    unlock_iso = datetime.datetime.fromtimestamp(max_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    label = (
        CUSTOM_ENTITY_LABELS.get(addr_lower)
        or aliases.get(addr)
        or aliases.get(addr_lower)
        or "On-Chain Staker"
    )

    try:
        spot_raw = http_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "spotClearinghouseState", "user": addr},
            timeout=10,
            retries=1,
        )
        orders_raw = http_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "openOrders", "user": addr},
            timeout=10,
            retries=1,
        )
        fills_raw = http_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "userFillsByTime", "user": addr, "startTime": max(0, min_ms - 60_000)},
            timeout=10,
            retries=1,
        )
        ledger_raw = http_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "userNonFundingLedgerUpdates", "user": addr, "startTime": max(0, min_ms - 60_000)},
            timeout=10,
            retries=1,
        )
    except Exception as exc:
        return {
            "address": addr,
            "label": str(label),
            "unlockedHype": unlocked_hype,
            "unlockTimestamp": unlock_iso,
            "spotBalanceHype": None,
            "spotHoldHype": 0.0,
            "soldSpotHype": 0.0,
            "soldAvgPriceUsd": None,
            "activeTwapCount": 0,
            "transferredOutHype": 0.0,
            "transferDest": None,
            "bridgeOutHype": 0.0,
            "restakedHype": 0.0,
            "perpShortHype": 0.0,
            "status": "UNKNOWN",
            "statusText": "链上查询失败",
            "error": str(exc),
        }

    # Supplementary TWAP slice fills & perp short hedge checks (non-fatal if transient error)
    twap_fills = []
    try:
        twap_raw = http_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "userTwapSliceFills", "user": addr},
            timeout=10,
            retries=1,
        )
        parsed_twap = json.loads(twap_raw)
        if isinstance(parsed_twap, list):
            twap_fills = parsed_twap
    except Exception:
        twap_fills = []

    perp_short_hype = 0.0
    try:
        ch_raw = http_request(
            "https://api.hyperliquid.xyz/info",
            {"type": "clearinghouseState", "user": addr},
            timeout=10,
            retries=1,
        )
        ch_state = json.loads(ch_raw)
        for ap in (ch_state.get("assetPositions") or []):
            pos = (ap or {}).get("position") or {}
            if pos.get("coin") == "HYPE":
                szi = safe_float(pos.get("szi"))
                if szi is not None and szi < 0:
                    perp_short_hype += abs(szi)
    except Exception:
        perp_short_hype = 0.0

    spot = json.loads(spot_raw)
    orders = json.loads(orders_raw)
    fills = json.loads(fills_raw)
    ledger = json.loads(ledger_raw)

    spot_bal = 0.0
    spot_hold_bal = 0.0
    for b in (spot.get("balances") or []):
        if b.get("coin") == "HYPE":
            spot_bal = safe_float(b.get("total")) or 0.0
            spot_hold_bal = safe_float(b.get("hold")) or 0.0
            break

    open_sell_hype = 0.0
    for o in (orders if isinstance(orders, list) else []):
        if not isinstance(o, dict):
            continue
        if o.get("coin") in hype_pairs and o.get("side") == "A":
            open_sell_hype += safe_float(o.get("sz")) or 0.0
    spot_hold_hype = round(max(open_sell_hype, spot_hold_bal if open_sell_hype > 0 else 0.0), 2)

    sold_hype = 0.0
    sold_ntl = 0.0
    seen_fill_keys = set()
    for f in (fills if isinstance(fills, list) else []):
        if not isinstance(f, dict):
            continue
        if f.get("coin") in hype_pairs and f.get("side") == "A":
            sz = safe_float(f.get("sz")) or 0.0
            px = safe_float(f.get("px")) or 0.0
            if sz > 0:
                fk = f.get("tid") or (f.get("hash"), f.get("time"), f.get("sz"), f.get("px"))
                seen_fill_keys.add(fk)
                sold_hype += sz
                if px > 0:
                    sold_ntl += sz * px

    # Include spot HYPE TWAP slice sells (Hyperliquid omits TWAP slices from userFillsByTime)
    active_twap_ids = set()
    active_twap_cutoff_ms = now_ms - 20 * 60 * 1000
    for tf in twap_fills:
        if not isinstance(tf, dict):
            continue
        fill = tf.get("fill")
        if not isinstance(fill, dict):
            continue
        t_ms = safe_float(fill.get("time"))
        if t_ms is None or t_ms < (min_ms - 60_000):
            continue
        if fill.get("coin") in hype_pairs and fill.get("side") == "A":
            sz = safe_float(fill.get("sz")) or 0.0
            px = safe_float(fill.get("px")) or 0.0
            if sz > 0:
                fk = fill.get("tid") or (fill.get("hash"), fill.get("time"), fill.get("sz"), fill.get("px"))
                if fk not in seen_fill_keys:
                    seen_fill_keys.add(fk)
                    sold_hype += sz
                    if px > 0:
                        sold_ntl += sz * px
                if t_ms >= active_twap_cutoff_ms and tf.get("twapId") is not None:
                    active_twap_ids.add(tf.get("twapId"))

    active_twap_count = len(active_twap_ids)
    sold_avg_px = round(sold_ntl / sold_hype, 4) if sold_hype > 0 and sold_ntl > 0 else None

    transferred_out = 0.0
    transfer_dest = None
    bridge_out = 0.0
    restaked = 0.0
    for ev in (ledger if isinstance(ledger, list) else []):
        if not isinstance(ev, dict):
            continue
        delta = ev.get("delta") or {}
        dtype = delta.get("type")
        if dtype in ("spotTransfer", "sendAsset", "send") and delta.get("token") == "HYPE":
            amt = safe_float(delta.get("amount")) or 0.0
            sender = str(delta.get("user", "")).lower()
            dest = str(delta.get("destination", ""))
            if sender == addr_lower and amt > 0:
                if dest.lower() == HYPEREVM_BRIDGE_ADDR:
                    bridge_out += amt
                else:
                    transferred_out += amt
                    if not transfer_dest and dest:
                        transfer_dest = dest
        elif dtype == "cStakingTransfer" and delta.get("token") == "HYPE" and delta.get("isDeposit") is True:
            amt = safe_float(delta.get("amount")) or 0.0
            if amt > 0:
                restaked += amt

    # Classify primary on-chain path
    sell_pressure = sold_hype + spot_hold_hype
    transfer_total = transferred_out + bridge_out
    threshold = max(1000.0, unlocked_hype * 0.08)

    if active_twap_count > 0:
        status = "PATH_A_SELLING"
        status_text = "TWAP 抛售中"
    elif sell_pressure >= threshold:
        status = "PATH_A_SELLING"
        status_text = "盘内已卖" if sold_hype >= spot_hold_hype else "挂单抛售"
    elif transfer_total >= threshold:
        status = "PATH_B_OTC"
        status_text = "跨桥 EVM" if bridge_out > transferred_out else "链上转出"
    elif restaked >= threshold:
        status = "RESTAKED"
        status_text = "回流质押"
    elif perp_short_hype >= threshold:
        status = "PATH_A_SELLING"
        status_text = "合约套保空"
    else:
        status = "HOLDING"
        status_text = "静卧现货"

    return {
        "address": addr,
        "label": str(label),
        "unlockedHype": unlocked_hype,
        "unlockTimestamp": unlock_iso,
        "spotBalanceHype": round(spot_bal, 2),
        "spotHoldHype": round(spot_hold_hype, 2),
        "soldSpotHype": round(sold_hype, 2),
        "soldAvgPriceUsd": sold_avg_px,
        "activeTwapCount": active_twap_count,
        "transferredOutHype": round(transferred_out, 2),
        "transferDest": transfer_dest,
        "bridgeOutHype": round(bridge_out, 2),
        "restakedHype": round(restaked, 2),
        "perpShortHype": round(perp_short_hype, 2),
        "status": status,
        "statusText": status_text,
    }


def build_post_unlock_watch(queue, aliases, now_ms):
    cutoff_past_ms = now_ms - 72 * 3600 * 1000
    expired_72h = [
        item
        for item in queue
        if isinstance(item, dict)
        and safe_float(item.get("time")) is not None
        and cutoff_past_ms <= int(item["time"]) <= now_ms
        and safe_float(item.get("wei")) is not None
        and item["wei"] > 0
    ]

    by_user = {}
    for item in expired_72h:
        addr = str(item.get("user", "Unknown"))
        key = addr.lower()
        amt = item["wei"] / 1e8
        ts = int(item["time"])
        if key not in by_user:
            by_user[key] = {"user": addr, "amt": 0.0, "min_t": ts, "max_t": ts}
        by_user[key]["amt"] += amt
        by_user[key]["min_t"] = min(by_user[key]["min_t"], ts)
        by_user[key]["max_t"] = max(by_user[key]["max_t"], ts)

    total_expired_all = round(sum(v["amt"] for v in by_user.values()), 2)
    total_expired_addrs = len(by_user)

    # Track all whales >= 10,000 HYPE (up to top 8 by unlocked volume)
    targets = sorted([v for v in by_user.values() if v["amt"] >= 10000], key=lambda x: x["amt"], reverse=True)[:8]
    if not targets:
        return [], {
            "windowHours": 72,
            "minWhaleHype": 10000,
            "totalExpiredAllHype": total_expired_all,
            "totalExpiredAllAddrs": total_expired_addrs,
            "trackedWhaleCount": 0,
            "verifiedWhaleCount": 0,
            "trackedUnlockedHype": 0.0,
            "soldSpotHype": 0.0,
            "activeSellOrderHype": 0.0,
            "transferredOrBridgedHype": 0.0,
            "restakedHype": 0.0,
            "holdingSpotHype": 0.0,
            "realizedSellRatePct": 0.0 if total_expired_all == 0 else None,
        }

    hype_pairs = fetch_hype_spot_pairs()
    watch_rows = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_inspect_single_post_unlock_whale, t, hype_pairs, aliases, now_ms) for t in targets]
        for fut in futs:
            watch_rows.append(fut.result())

    verified = [r for r in watch_rows if r.get("status") != "UNKNOWN"]
    tracked_unlocked = sum(r["unlockedHype"] for r in verified)
    sold_sum = 0.0
    order_sum = 0.0
    transfer_sum = 0.0
    restaked_sum = 0.0
    holding_sum = 0.0

    for r in verified:
        cap = r["unlockedHype"]
        s = min(cap, r["soldSpotHype"])
        rem = max(0.0, cap - s)
        o = min(rem, r["spotHoldHype"])
        rem = max(0.0, rem - o)
        tr = min(rem, r["transferredOutHype"] + r["bridgeOutHype"])
        rem = max(0.0, rem - tr)
        rs = min(rem, r["restakedHype"])
        rem = max(0.0, rem - rs)
        h = min(rem, r["spotBalanceHype"] or 0.0)
        sold_sum += s
        order_sum += o
        transfer_sum += tr
        restaked_sum += rs
        holding_sum += h

    sell_rate = round(((sold_sum + order_sum) / tracked_unlocked) * 100, 2) if tracked_unlocked > 0 else None
    summary = {
        "windowHours": 72,
        "minWhaleHype": 10000,
        "totalExpiredAllHype": total_expired_all,
        "totalExpiredAllAddrs": total_expired_addrs,
        "trackedWhaleCount": len(targets),
        "verifiedWhaleCount": len(verified),
        "trackedUnlockedHype": round(tracked_unlocked, 2),
        "soldSpotHype": round(sold_sum, 2),
        "activeSellOrderHype": round(order_sum, 2),
        "transferredOrBridgedHype": round(transfer_sum, 2),
        "restakedHype": round(restaked_sum, 2),
        "holdingSpotHype": round(holding_sum, 2),
        "realizedSellRatePct": sell_rate,
    }
    return watch_rows, summary


def fetch_hypurrscan_unstaking():
    q_raw = http_request("https://api.hypurrscan.io/unstakingQueue", timeout=15)
    queue = json.loads(q_raw)
    if not isinstance(queue, list):
        raise ValueError("Unexpected unstakingQueue response shape from Hypurrscan")
    aliases = {}
    try:
        a_raw = http_request("https://api.hypurrscan.io/globalAliases", timeout=10, retries=1)
        parsed_aliases = json.loads(a_raw)
        if isinstance(parsed_aliases, dict):
            aliases = parsed_aliases
    except Exception:
        aliases = {}
    return queue, aliases


def fetch_hyperliquid_staking_emission():
    raw = http_request("https://api.hyperliquid.xyz/info", {"type": "validatorSummaries"}, timeout=12)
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
    if apr_pct <= 0 or apr_pct >= 100:
        raise ValueError(f"Out-of-range PoS APR computed from validatorSummaries: {apr_pct}")
    daily_hype = (total_staked_hype * (apr_pct / 100.0)) / 365.0
    return {
        "dailyHype": round(daily_hype, 2),
        "totalStakedHype": round(total_staked_hype, 2),
        "aprPct": round(apr_pct, 4),
        "sourceMode": "live",
    }


def fetch_defillama_unlocks():
    html = http_request("https://defillama.com/unlocks/hyperliquid", timeout=15)
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html)
    if not m:
        raise ValueError("Missing __NEXT_DATA__ script in DefiLlama unlocks page (layout may have changed)")
    nd = json.loads(m.group(1))
    pp = nd.get("props", {}).get("pageProps", {})
    emissions = pp.get("emissions", {})
    market_data = pp.get("initialTokenMarketData", {})
    events = emissions.get("events", [])
    circ_float = safe_float(market_data.get("circSupply"))
    max_supply = safe_float(market_data.get("maxSupply"))
    if circ_float is not None and (circ_float <= 0 or (max_supply and circ_float > max_supply * 1.01)):
        circ_float = None
    if not isinstance(events, list) or not events:
        raise ValueError("Empty unlocks events parsed from DefiLlama unlocks page")
    return {
        "events": events,
        "circSupplyFloat": circ_float,
        "maxSupply": max_supply,
    }


def fetch_all():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    today_str = now_utc.strftime("%Y-%m-%d")

    tasks = {
        "market": fetch_hyperliquid_market,
        "volume24hDelta": fetch_hyperliquid_volume_24h_delta,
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
    latencies = {}

    def _run_timed(fn):
        t0 = time.monotonic()
        val = fn()
        return val, round((time.monotonic() - t0) * 1000)

    with ThreadPoolExecutor(max_workers=9) as pool:
        futures = {k: pool.submit(_run_timed, fn) for k, fn in tasks.items()}
        for k, fut in futures.items():
            try:
                results[k], latencies[k] = fut.result()
            except Exception as exc:
                results[k] = None
                latencies[k] = None
                errors[k] = str(exc)

    market = results["market"]
    oi_history = []
    if isinstance(market, dict):
        if results.get("volume24hDelta") is not None:
            market["volume24hChangePct"] = results["volume24hDelta"]
        seed_pts = _load_seed_oi_history()
        oi_history, oi_delta_24h = _update_oi_history_and_delta(
            market.get("openInterestHype"), now_utc, seed_pts
        )
        market["openInterestChange24hPct"] = oi_delta_24h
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
    #    Strictly exclude today's incomplete UTC bucket and any unsettled
    #    trailing yesterday placeholder (0.0 / None) to never fabricate 0.
    # -------------------------------------------------------------------------
    fees_map = results["dailyFees"]
    holders_rev_map = results["dailyHoldersRevenue"]
    yesterday_str = (now_utc - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    def _settled_defillama_dates(val_map):
        settled = []
        for d in sorted(val_map.keys()):
            v = val_map[d]
            if d >= today_str:
                continue
            if d >= yesterday_str and (v is None or v <= 0.0):
                continue
            settled.append(d)
        # Also trim any trailing unsettled 0/None row in the last 2 days just in case
        while settled and settled[-1] >= yesterday_str and (val_map[settled[-1]] is None or val_map[settled[-1]] <= 0.0):
            settled.pop()
        return settled[-30:]

    protocol_revenue_30d = None
    if isinstance(fees_map, dict) and fees_map:
        valid_fee_dates = _settled_defillama_dates(fees_map)
        protocol_revenue_30d = [
            {"date": d, "feeRevenueUsd": round(fees_map[d], 2) if fees_map[d] is not None else None}
            for d in valid_fee_dates
        ]

    buybacks_30d = None
    if isinstance(holders_rev_map, dict) and holders_rev_map:
        valid_bb_dates = _settled_defillama_dates(holders_rev_map)
        buybacks_30d = []
        for d in valid_bb_dates:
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
    #    Weekends and unclosed/unreported days with 0 are strictly excluded or
    #    mapped to null (never fabricating 0 on non-trading / unclosed days).
    # -------------------------------------------------------------------------
    etf_flows = None
    etf_meta = None
    if results["cryptoEtf"]:
        flows_json, holdings_json = results["cryptoEtf"]
        if holdings_json and isinstance(holdings_json.get("assets"), list) and holdings_json["assets"]:
            a0 = holdings_json["assets"][0]
            etf_meta = {
                "asOf": a0.get("asOf"),
                "netAssetsUsd": safe_float(a0.get("netAssetsUsd")),
                "coinsHeld": safe_float(a0.get("coins")),
                "supplyPct": safe_float(a0.get("supplyPct")),
                "funds": [f.get("ticker") for f in a0.get("funds", []) if f.get("ticker")],
            }
        etf_meta_as_of = (etf_meta or {}).get("asOf")

        raw_days = (flows_json or {}).get("days", [])
        if raw_days:
            filtered_days = []
            for d in raw_days:
                d_str = d.get("date")
                flow_m = safe_float(d.get("netFlowUsdM"))
                if not d_str:
                    continue
                if d_str >= today_str and (flow_m is None or flow_m == 0.0):
                    continue
                if (
                    d_str == yesterday_str
                    and (flow_m is None or flow_m == 0.0)
                    and isinstance(etf_meta_as_of, str)
                    and len(etf_meta_as_of) >= 10
                    and etf_meta_as_of[:10] < yesterday_str
                ):
                    continue
                filtered_days.append(d)
            filtered_days = filtered_days[-30:]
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

            # Exact next 24h expiring unstaking queue across ALL queued addresses
            cutoff_24h_ms = now_ms + 86400 * 1000
            upcoming_24h = [item for item in upcoming if int(item["time"]) <= cutoff_24h_ms]
            addr_totals_24h = {}
            for item in upcoming_24h:
                addr_key = str(item.get("user", "Unknown")).lower()
                addr_totals_24h[addr_key] = addr_totals_24h.get(addr_key, 0.0) + (item["wei"] / 1e8)
            next_24h_hype = round(sum(addr_totals_24h.values()), 2)
            next_24h = {
                "hypeAmount": next_24h_hype,
                "usdValue": round(next_24h_hype * spot_price, 2) if spot_price else None,
                "addressCount": len(addr_totals_24h),
                "whaleCount": sum(1 for amt in addr_totals_24h.values() if amt >= 10000),
                "txCount": len(upcoming_24h),
            }

            post_watch, post_summary = build_post_unlock_watch(queue, aliases, now_ms)

            unstaking = {
                "schedule7d": schedule_7d,
                "whales": whales,
                "next24h": next_24h,
                "postUnlockWatch": post_watch,
                "postUnlockSummary72h": post_summary,
            }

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
    if circ_supply is not None and total_supply is not None and circ_supply > total_supply * 1.01:
        errors["supplySanity"] = f"circulatingSupply ({circ_supply}) exceeds totalSupply ({total_supply})"
        circ_supply = token_details.get("l1CirculatingSupply")

    staking_emission = results["stakingEmission"] or {
        "dailyHype": None,
        "totalStakedHype": None,
        "aprPct": None,
        "sourceMode": "fallback",
    }

    as_of_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _latest_valid_date(rows, val_key):
        if not rows:
            return None
        valid = [r.get("date") for r in rows if r.get("date") and r.get(val_key) is not None]
        return max(valid) if valid else None

    def _build_health(label, ok, latest_at, err_key, max_lag_days=None):
        err = errors.get(err_key)
        if not ok:
            return {
                "label": label,
                "status": "error",
                "latestDataAt": None,
                "latencyMs": latencies.get(err_key),
                "error": err or "Unavailable / validation failed",
            }
        status = "ok"
        if max_lag_days is not None and latest_at:
            lag = _date_lag_days(latest_at, now_utc)
            if lag is not None and lag > max_lag_days:
                status = "stale"
                err = f"Latest data date {latest_at} lags by {lag}d"
        return {
            "label": label,
            "status": status,
            "latestDataAt": latest_at,
            "latencyMs": latencies.get(err_key),
            "error": err,
        }

    latest_bb_date = _latest_valid_date(buybacks_30d, "usdValue")
    latest_fee_date = _latest_valid_date(protocol_revenue_30d, "feeRevenueUsd")
    latest_etf_date = _latest_valid_date(etf_flows, "netFlowUsd")
    latest_unlock_month = (
        max(
            (r["month"] for r in (unlocks_monthly_6m or []) if r.get("claimedHype") is not None),
            default=None,
        )
        if unlocks_monthly_6m
        else None
    )

    source_health = {
        "hyperliquidMarket": _build_health("Hyperliquid 盘口行情", bool(market), as_of_iso, "market"),
        "hyperliquidToken": _build_health(
            "Hyperliquid 供给链上数据", bool(results["tokenDetails"]), as_of_iso, "tokenDetails"
        ),
        "hyperliquidStaking": _build_health(
            "Hyperliquid PoS 质押通胀", bool(results["stakingEmission"]), as_of_iso, "stakingEmission"
        ),
        "defillamaBuybacks": _build_health(
            "DefiLlama 回购销毁", bool(buybacks_30d), latest_bb_date, "dailyHoldersRevenue", max_lag_days=2
        ),
        "defillamaFees": _build_health(
            "DefiLlama 协议收入", bool(protocol_revenue_30d), latest_fee_date, "dailyFees", max_lag_days=2
        ),
        "hypurrscanUnstaking": _build_health(
            "Hypurrscan 解质押队列", bool(unstaking), as_of_iso, "hypurrscanUnstaking"
        ),
        "defillamaUnlocks": _build_health(
            "DefiLlama 解锁追踪", bool(unlocks_monthly_6m), latest_unlock_month, "defillamaUnlocks"
        ),
        "cryptoEtf": _build_health(
            "CryptoETF 现货流向", bool(etf_flows), latest_etf_date, "cryptoEtf", max_lag_days=5
        ),
    }

    payload = {
        "meta": {
            "asOf": as_of_iso,
            "source": "PRODUCTION LIVE: " + (" + ".join(active_sources) if active_sources else "Unavailable"),
            "currency": "USD",
            "totalSupplyHype": round(total_supply, 2) if total_supply else None,
            "circulatingSupplyHype": round(circ_supply, 2) if circ_supply else None,
            "l1CirculatingSupplyHype": round(token_details["l1CirculatingSupply"], 2)
            if token_details.get("l1CirculatingSupply")
            else None,
            "etfMeta": etf_meta,
            "oiHistory": oi_history if oi_history else None,
            "sourceHealth": source_health,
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
    write_json_atomic(out_path, payload)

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
