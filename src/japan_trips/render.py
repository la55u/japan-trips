from __future__ import annotations

import html
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .config import CACHE_VERSION
from .google import build_query, plan_queries
from .ranking import (
    build_with_optional_skyscanner,
    label_itins,
    load_rows,
    prev_totals,
)
from .skyscanner import _ss_multicity_url, _ss_oj_universe, _ss_universe, _ss_url


def fmt_date(iso):
    # The scan window never crosses years — keep table dates compact.
    return date.fromisoformat(iso).strftime("%a %d %b")


def render_html(cfg, itins, prev, prev_ts, run_ts, conn, args, progress):
    top_n = args.top or cfg["scan"]["top_n"]
    huf = cfg["currency"]["huf_per_eur"]
    bucket_counts = {}
    shown = []
    seen_keys = set()
    for it in itins:
        trip_days = (date.fromisoformat(it["d2"]) - date.fromisoformat(it["d1"])).days
        bucket = (it["out_origin"], trip_days)
        if bucket_counts.get(bucket, 0) >= top_n:
            continue
        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
        shown.append(it)
        seen_keys.add(it["key"])
    # Also ensure the top_n cheapest base-airfare rows per bucket are included
    # so default airfare sorting (with bags/transfers unchecked) never misses
    # cheap-fare rows whose higher transfer costs pushed them down the total list.
    fare_bucket_counts = {}
    for it in sorted(
        itins, key=lambda x: x.get("fare_base", x["airfare"])
    ):
        trip_days = (date.fromisoformat(it["d2"]) - date.fromisoformat(it["d1"])).days
        bucket = (it["out_origin"], trip_days)
        if fare_bucket_counts.get(bucket, 0) >= top_n:
            continue
        fare_bucket_counts[bucket] = fare_bucket_counts.get(bucket, 0) + 1
        if it["key"] not in seen_keys:
            shown.append(it)
            seen_keys.add(it["key"])

    def _base_fare(it):
        return it.get("fare_base", it["airfare"])

    by_base = sorted(itins, key=_base_fare)
    best_all = by_base[0] if by_base else None
    best_rt = next((i for i in by_base if i["kind"] == "RT"), None)
    best_oj = next((i for i in by_base if i["kind"] == "OJ"), None)
    best_ss = next((i for i in by_base if i["kind"] == "SS"), None)

    def card(label, it, card_id, best=False):
        cls = "card best" if best else "card"
        if not it:
            return (
                f'<div class="{cls}" data-card="{card_id}">'
                f'<div class="card-top"><div class="card-label">{label}</div>'
                f'<span class="card-mode">Base fare</span></div>'
                f'<div class="card-value">no data yet</div>'
                f'<div class="card-sub">&nbsp;</div></div>'
            )
        val = _base_fare(it)
        return (
            f'<div class="{cls}" data-card="{card_id}">'
            f'<div class="card-top"><div class="card-label">{label}</div>'
            f'<span class="card-mode">Base fare</span></div>'
            f'<div class="card-value" data-eur="{val:.0f}">{val:.0f} <span class="cur">EUR</span></div>'
            f'<div class="card-sub">{html.escape(it["label"])}</div></div>'
        )

    def _dur_cls(h):
        if h <= 20:
            return "dur-ok"
        if h <= 24:
            return "dur-mid"
        return "dur-bad"

    def leg_cell(d, unavailable=False, label=None):
        lbl = f' data-label="{label}"' if label else ""
        if not d:
            return f'<td{lbl} data-sort-number="999999">—</td>'
        if unavailable:
            return (
                f'<td{lbl} data-sort-number="999999"><small>return leg details not exposed by API</small><br>'
                f"<small>{', '.join(html.escape(a) for a in d.get('airlines', []))}</small></td>"
            )
        names = d.get("airports") or {}
        route = d.get("route", "")
        ref = d.get("is_reference")
        route_html = ("≈ " if ref else "") + " → ".join(
            f'<span title="{html.escape(names.get(c, c))}">{html.escape(c)}</span>'
            for c in route.split(" -> ")
        )
        times = ""
        if d.get("dep"):
            times = f"{html.escape(d['dep'])} → {html.escape(d['arr'])}"
            if d.get("plus"):
                times += f" (+{d['plus']})"
            if d.get("dur_h"):
                times += f' · <span class="{_dur_cls(d["dur_h"])}">{d["dur_h"]}h</span>'
        stops = d.get("stops")
        stops_txt = f" ({stops} stop{'s' if stops != 1 else ''})" if stops else ""
        ref_txt = (
            "<br><small><i>reference: best one-way on this date</i></small>"
            if ref
            else ""
        )
        return (
            f'<td{lbl} data-sort-number="{d.get("dur_h") or 999999}">{route_html}{stops_txt}<br>'
            f"<small>{times}</small><br>"
            f"<small>{', '.join(html.escape(a) for a in d.get('airlines', []))}</small>"
            f"{ref_txt}</td>"
        )

    def slim(d):
        if not isinstance(d, dict):
            return d
        return {k: v for k, v in d.items() if k not in ("blob", "legs")}

    rows_html = []
    shown_json = []
    ss_domain = cfg.get("skyscanner", {}).get("domain", "skyscanner.hu")
    for i, it in enumerate(shown, 1):
        o, r = it["out_detail"], it["ret_detail"]
        trip_days = (date.fromisoformat(it["d2"]) - date.fromisoformat(it["d1"])).days
        is_ss_oj = it["kind"] == "SS" and it.get("ss_oj")
        kind_label = {
            "RT": "Round trip",
            "OJ": "Open jaw",
            "SS": "Open jaw · OTA" if is_ss_oj else "Round trip · OTA",
        }[it["kind"]]
        route_txt = f"{it['out_origin']} → {it['in_city']} · {it['out_city']} → {it['ret_dest']}"
        route_td = (
            f'<span class="rleg">{html.escape(it["out_origin"])} → {html.escape(it["in_city"])}</span>'
            f'<span class="rleg">{html.escape(it["out_city"])} → {html.escape(it["ret_dest"])}</span>'
        )
        delta_html = ""
        if it["key"] in prev and prev[it["key"]] != it["total"]:
            diff = it["total"] - prev[it["key"]]
            cls = "down" if diff < 0 else "up"
            arrow = "▼" if diff < 0 else "▲"
            delta_html = f' <span class="{cls}" title="vs previous run">{arrow} {abs(diff):.0f}</span>'
        gf_links = []
        is_gf_oj = it["kind"] == "OJ" or is_ss_oj
        q1 = build_query(
            "OW" if is_gf_oj else "RT",
            it["out_origin"],
            it["in_city"],
            it["d1"],
            None if is_gf_oj else it["d2"],
            cfg,
        )
        gf_links.append(("Google out" if is_gf_oj else "Google", q1.url()))
        if is_gf_oj:
            q2 = build_query("OW", it["out_city"], it["ret_dest"], it["d2"], None, cfg)
            gf_links.append(("Google ret", q2.url()))
        if it["kind"] == "SS":
            if is_ss_oj:
                gf_links.append(
                    (
                        "Skyscanner",
                        _ss_multicity_url(
                            [
                                (it["out_origin"], it["in_city"], it["d1"]),
                                (it["out_city"], it["ret_dest"], it["d2"]),
                            ],
                            ss_domain,
                            cfg["search"].get("adults", 2),
                        ),
                    )
                )
            else:
                gf_links.append(
                    (
                        "Skyscanner",
                        _ss_url(
                            it["out_origin"],
                            it["in_city"],
                            it["d1"],
                            it["d2"],
                            ss_domain,
                            cfg["search"].get("adults", 2),
                        ),
                    )
                )
        links = " ".join(
            f'<a class="gf{" gf-ss" if name == "Skyscanner" else ""}" href="{u}" target="_blank" rel="noopener">{name} ↗</a>'
            for name, u in gf_links
        )
        tr_items = "; ".join(f"{n} ({v:.0f})" for n, v in it["transfer_items"])
        idx = i - 1
        if it["kind"] == "RT":
            badge_cls = "badge"
        elif it["kind"] == "OJ":
            badge_cls = "badge oj"
        elif is_ss_oj:
            badge_cls = "badge oj ota"
        else:
            badge_cls = "badge ota"
        agent_html = ""
        if it["kind"] == "SS":
            extras = []
            if it.get("self_transfer"):
                extras.append("self-transfer")
            if it.get("protected"):
                extras.append("protected")
            if it.get("indicative"):
                extras.append(
                    f"<b>indicative</b>, checked {it.get('ss_age_hours', 0):.0f}h ago"
                )
            suffix = (" · " + " · ".join(extras)) if extras else ""
            agent_html = (
                f'<br><small class="muted">via {html.escape(it.get("agent", ""))}'
                f"{suffix}</small>"
            )
        bag_pp = it.get("bag_fee_pp") or 0
        fare_base = it.get("fare_base")
        if fare_base is None:
            fare_base = it["airfare"] - bag_pp
        if bag_pp > 0:
            airfare_cell = (
                f'<td class="num" data-label="Fare" data-sort-number="{it["airfare"]:.2f}"'
                f' data-base-fare="{fare_base:.2f}">'
                f'<span data-eur="{it["airfare"]:.0f}">{it["airfare"]:.0f}</span><br>'
                f'<small title="base fare plus airline bag fees: 1 shared checked bag '
                f'+ 1 carry-on per person, per airline published rates">'
                f'<span data-eur="{fare_base:.0f}">{fare_base:.0f}</span> fare + '
                f'<span data-eur="{bag_pp:.0f}">{bag_pp:.0f}</span> bags</small></td>'
            )
        else:
            airfare_cell = (
                f'<td class="num" data-label="Fare" data-eur="{it["airfare"]:.0f}" '
                f'data-sort-number="{it["airfare"]:.2f}" '
                f'data-base-fare="{fare_base:.2f}">{it["airfare"]:.0f}</td>'
            )
        rows_html.append(
            f'<tr data-eur-total="{it["total"]:.2f}" data-origin="{html.escape(it["out_origin"])}" '
            f'data-days="{trip_days}" data-kind="{it["kind"]}" data-i="{idx}" title="click for details"'
            f' data-bag="{bag_pp:.2f}"'
            f' data-out-dur="{o.get("dur_h", "") if isinstance(o, dict) else ""}"'
            f' data-ret-dur="{r.get("dur_h", "") if isinstance(r, dict) else ""}">'
            f'<td class="rank" data-label="#">{i}</td>'
            f'<td><span class="{badge_cls}">{kind_label}</span>{agent_html}</td>'
            f'<td data-label="Route">{route_td}</td>'
            f'<td data-label="Depart" data-sort="{it["d1"]}">{fmt_date(it["d1"])}</td>'
            f'<td data-label="Return" data-sort="{it["d2"]}">{fmt_date(it["d2"])}</td>'
            f'<td class="num" data-label="Days" data-sort-number="{trip_days}">{trip_days}</td>'
            f"{leg_cell(o, label='Outbound')}"
            f"{leg_cell(r, unavailable=it.get('ret_unavailable', False), label='Return')}"
            f"{airfare_cell}"
            f'<td class="num" data-label="Transfers" data-eur="{it["transfers"]:.0f}" data-sort-number="{it["transfers"]:.2f}" title="{html.escape(tr_items)}">{it["transfers"]:.0f}</td>'
            f'<td class="num total" data-sort-number="{it["total"]:.2f}" data-transfers="{it["transfers"]:.2f}"><span data-eur="{it["total"]:.0f}">{it["total"]:.0f}</span>{delta_html}</td>'
            f'<td data-label="Book">{links}</td></tr>'
        )
        shown_json.append(
            {
                "kind": it["kind"],
                "label": it.get("label", ""),
                "kind_label": kind_label,
                "route_txt": route_txt,
                "d1": it["d1"],
                "d2": it["d2"],
                "days": trip_days,
                "airfare": it["airfare"],
                "transfers": it["transfers"],
                "total": it["total"],
                "prev_total": prev.get(it["key"]),
                "transfer_items": it["transfer_items"],
                "gf_links": gf_links,
                "out": slim(o),
                "ret": slim(r),
                "ret_unavailable": it.get("ret_unavailable", False),
                "self_transfer": it.get("self_transfer", False),
                "protected": it.get("protected", False),
                "indicative": it.get("indicative", False),
                "ss_age_hours": it.get("ss_age_hours"),
                "bag_included": it.get("bag_included", True),
                "ota_base_fare": it.get("ota_base_fare"),
                "fare_base": it.get("fare_base", it["airfare"]),
                "bag_fee_pp": bag_pp,
                "bag_items": it.get("bag_items") or [],
                "fetched_at": it.get("fetched_at"),
            }
        )

    def _pareto(records, price_fn):
        """Keep the non-dominated (max_h asc, price asc) frontier so client-side
        Max-leg-h filtering stays exact with only ~2-4 records per bucket."""
        best = float("inf")
        out = []
        for rec in sorted(records, key=lambda x: (x["h"], price_fn(x))):
            p = price_fn(rec)
            if p < best:
                best = p
                out.append(rec)
        return out

    def _compact_bucket(records):
        if not records:
            return []
        by_base = _pareto(records, lambda r: r["b"])
        by_all = _pareto(records, lambda r: r["b"] + r["g"] + r["t"])
        seen_ids = set()
        merged = []
        for rec in by_base + by_all:
            key = (rec["h"], rec["b"], rec["g"], rec["t"], rec.get("d1", ""), rec["d"])
            if key not in seen_ids:
                seen_ids.add(key)
                merged.append(rec)
        merged.sort(key=lambda r: (r["h"], r["b"]))
        return merged

    # Build compact per-departure-date and per-route datasets for live charts.
    cal_buckets = {}
    route_buckets = {}
    for it in itins:
        o_det, r_det = it.get("out_detail"), it.get("ret_detail")
        out_h = o_det.get("dur_h") if isinstance(o_det, dict) else None
        ret_h = r_det.get("dur_h") if isinstance(r_det, dict) else None
        max_h = round(max((h for h in (out_h, ret_h) if h is not None), default=0.0), 1)
        src = "ota" if it["kind"] == "SS" else "google"
        orig = it["out_origin"]
        is_oj = it["kind"] == "OJ" or (it["kind"] == "SS" and it.get("ss_oj"))
        route_grp = f"{orig} Open jaw" if is_oj else f"{orig} → {it['in_city']}"
        days = (date.fromisoformat(it["d2"]) - date.fromisoformat(it["d1"])).days
        airlines = (
            ", ".join((o_det.get("airlines") or [])[:2])
            if isinstance(o_det, dict)
            else ""
        )
        base = round(it.get("fare_base", it["airfare"]), 1)
        bag = round(it.get("bag_fee_pp") or 0.0, 1)
        tr = round(it["transfers"], 1)
        route_short = (
            f"{orig}→{it['in_city']} · {it['out_city']}→{it['ret_dest']}"
            if is_oj
            else f"{orig}→{it['in_city']}"
        )
        cal_buckets.setdefault((it["d1"], orig, src), []).append(
            {
                "o": orig,
                "s": src,
                "h": max_h,
                "b": base,
                "g": bag,
                "t": tr,
                "d": days,
                "r": route_short,
                "a": airlines,
            }
        )
        route_buckets.setdefault((route_grp, src), []).append(
            {
                "s": src,
                "h": max_h,
                "b": base,
                "g": bag,
                "t": tr,
                "d1": it["d1"],
                "d": days,
                "a": airlines,
            }
        )

    cal_dates = sorted({d1 for d1, _, _ in cal_buckets})
    cal_items = {}
    for (d1, _orig, _src), recs in cal_buckets.items():
        cal_items.setdefault(d1, []).extend(_compact_bucket(recs))
    cal_chart_data = {"dates": cal_dates, "items": cal_items}

    origins_cfg = cfg["search"]["origins"]
    dests_cfg = cfg["search"]["destinations"]
    route_order = []
    for orig in origins_cfg:
        for dest in dests_cfg:
            route_order.append(f"{orig} → {dest}")
        route_order.append(f"{orig} Open jaw")
    route_items = {}
    for (r_grp, _src), recs in route_buckets.items():
        route_items.setdefault(r_grp, []).extend(_compact_bucket(recs))
    route_chart_data = {"routes": route_order, "items": route_items}

    # Daily price floor history (1 point per calendar day instead of 700+ hourly runs).
    history_cutoff = (
        datetime.now(UTC)
        - timedelta(days=cfg.get("history", {}).get("retention_days", 180))
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    daily_rows = conn.execute(
        "SELECT substr(run_ts, 1, 10) AS day, MIN(total), MIN(airfare) "
        "FROM itinerary_history WHERE run_ts>=? GROUP BY day ORDER BY day",
        (history_cutoff,),
    ).fetchall()
    hist_daily = [
        {"d": day, "tot": round(float(tot), 1), "air": round(float(air), 1)}
        for day, tot, air in daily_rows
        if tot is not None and air is not None
    ]

    def fmt_run_ts(ts):
        if not ts:
            return "none"
        d = datetime.fromisoformat(ts)
        return d.strftime("%d %b, %H:%M UTC")

    def _stats_age(ts):
        if not ts:
            return None
        dt = datetime.fromisoformat(ts)
        return (datetime.now(UTC) - dt).total_seconds() / 3600

    key_pattern = (
        f"v{CACHE_VERSION}|%|economy|EUR|en|{cfg['search'].get('adults', 2)}|%"
    )
    priced = conn.execute(
        "SELECT COUNT(*) FROM price_cache WHERE key LIKE ? AND price IS NOT NULL",
        (key_pattern,),
    ).fetchone()[0]
    empty = conn.execute(
        "SELECT COUNT(*) FROM price_cache WHERE key LIKE ? "
        "AND detail LIKE '%no_exact_results%'",
        (key_pattern,),
    ).fetchone()[0]
    kinds = dict(
        conn.execute(
            "SELECT kind, COUNT(*) FROM price_cache "
            "WHERE key LIKE ? AND price IS NOT NULL GROUP BY kind",
            (key_pattern,),
        ).fetchall()
    )
    hist = conn.execute(
        "SELECT COUNT(*) FROM price_history WHERE key LIKE ?", (key_pattern,)
    ).fetchone()[0]
    runs_n = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    oldest, newest = conn.execute(
        "SELECT MIN(fetched_at), MAX(fetched_at) FROM price_cache "
        "WHERE key LIKE ? AND price IS NOT NULL",
        (key_pattern,),
    ).fetchone()
    planned = len(plan_queries(cfg))

    kind_txt = " · ".join(f"{kinds[k]:,} {k}" for k in ("RT", "OW") if kinds.get(k))
    newest_age = _stats_age(newest)
    oldest_age = _stats_age(oldest)
    freshness_note = None
    if oldest_age is not None:
        ttl = cfg["cache"]["ttl_hours"]
        freshness_note = (
            f"within {ttl}h refresh target"
            if oldest_age <= ttl
            else f"{oldest_age - ttl:.0f}h beyond {ttl}h refresh target"
        )
    stat_items = [
        (f"{priced:,}", "prices tracked", kind_txt),
        (f"{priced + empty}/{planned}", "date pairs checked", f"{empty} flexible-only"),
        (
            f"{newest_age:.0f}h" if newest_age is not None else "–",
            "newest cached price",
            None,
        ),
        (
            f"{oldest_age:.0f}h" if oldest_age is not None else "–",
            "stalest cached price",
            freshness_note,
        ),
        (f"{hist:,}", "history points", None),
        (f"{runs_n}", "runs recorded", None),
        (
            f"{progress['n']}",
            "fetched this run",
            (
                f"{progress.get('empty', 0)} flexible-only, "
                f"{progress.get('too_long', 0)} over max leg, {progress['fail']} failed"
            ),
        ),
        (
            f"{progress.get('deferred', 0)}",
            "stale queries deferred",
            None,
        ),
    ]
    ss_prefix = f"v{CACHE_VERSION}_{cfg['search'].get('adults', 2)}|%"
    ss_checked, ss_oldest = conn.execute(
        "SELECT COUNT(*), MIN(last_success_at) FROM skyscanner_attempts "
        "WHERE key LIKE ? AND last_success_at IS NOT NULL",
        (ss_prefix,),
    ).fetchone()
    sk_cfg_stats = cfg.get("skyscanner", {})
    ss_total = len(_ss_universe(cfg))
    if sk_cfg_stats.get("oj_enabled", True):
        ss_total += len(_ss_oj_universe(cfg))
    ss_stored = conn.execute(
        "SELECT COUNT(*) FROM skyscanner_prices WHERE key LIKE ?", (ss_prefix,)
    ).fetchone()[0]
    if ss_total:
        sk_cfg = sk_cfg_stats
        n_explore = max(1, sk_cfg_stats.get("explore_combos", 25))
        if sk_cfg_stats.get("oj_enabled", True):
            n_explore += sk_cfg_stats.get("explore_oj_combos", 10)
        remaining = max(0, ss_total - ss_checked)
        runs_needed = (remaining + n_explore - 1) // n_explore
        sweep_days = runs_needed * sk_cfg.get("min_age_hours", 3) / 24
        oldest_txt = f"{_stats_age(ss_oldest):.0f}h" if ss_oldest else "–"
        stat_items.append(
            (
                f"{ss_checked}/{ss_total}",
                "Skyscanner pairs checked",
                (
                    f"{ss_stored} stored with deals · oldest {oldest_txt}"
                    f" · full sweep ≈ {sweep_days:.0f}d"
                ),
            )
        )
    stats_html = ""
    for value, label, sub in stat_items:
        sub_html = f"<small>{html.escape(str(sub))}</small>" if sub else ""
        stats_html += (
            f'<div class="srow"><span class="slabel">{html.escape(label)}</span>'
            f'<span class="sval">{html.escape(str(value))}{sub_html}</span></div>'
        )

    html_doc = TEMPLATE
    html_doc = html_doc.replace("__RUN_TS__", run_ts)
    html_doc = html_doc.replace("__HUF__", str(huf))
    html_doc = html_doc.replace("__ADULTS__", str(cfg["search"].get("adults", 2)))
    html_doc = html_doc.replace("__MAX_STOPS__", str(cfg["search"]["max_stops"]))
    html_doc = html_doc.replace("__TABLE_LIMIT__", str(top_n))
    html_doc = html_doc.replace("__MIN_DAYS__", str(cfg["search"]["trip_min_days"]))
    html_doc = html_doc.replace("__MAX_DAYS__", str(cfg["search"]["trip_max_days"]))
    html_doc = html_doc.replace(
        "__MAX_LEG_FILTER__",
        str(cfg.get("ranking", {}).get("max_leg_filter_hours", 35)),
    )
    city_names = {"BUD": "Budapest", "VIE": "Vienna"}
    default_origin = "BUD" if "BUD" in cfg["search"]["origins"] else ""
    origin_options = '<option value="">All departure cities</option>' + "".join(
        f'<option{" selected" if origin == default_origin else ""} value="{html.escape(origin)}">'
        f"{html.escape(city_names.get(origin, origin))} ({html.escape(origin)})</option>"
        for origin in cfg["search"]["origins"]
    )
    html_doc = html_doc.replace("__ORIGIN_OPTIONS__", origin_options)
    html_doc = html_doc.replace(
        "__CARDS__",
        card("Cheapest overall", best_all, "all", best=True)
        + card("Cheapest round trip", best_rt, "rt")
        + card("Cheapest open jaw", best_oj, "oj")
        + card("Cheapest OTA (Skyscanner)", best_ss, "ss"),
    )
    html_doc = html_doc.replace("__STATS__", stats_html)
    html_doc = html_doc.replace("__ROWS__", "\n".join(rows_html))

    def script_json(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace(
            "<", "\\u003c"
        )

    html_doc = html_doc.replace("__CAL_DATA__", script_json(cal_chart_data))
    html_doc = html_doc.replace("__ROUTE_DATA__", script_json(route_chart_data))
    html_doc = html_doc.replace("__HIST_DAILY__", script_json(hist_daily))
    html_doc = html_doc.replace("__ITINS__", script_json(shown_json))
    html_doc = html_doc.replace(
        "__META__",
        f"Updated {fmt_run_ts(run_ts)} · per person ({cfg['search'].get('adults', 2)} adults)",
    )
    html_doc = html_doc.replace(
        "__WINDOW__",
        f"{cfg['search']['date_start']} → {cfg['search']['date_end']}",
    )
    return html_doc


TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Japan Flights</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='90'%3E%E2%9C%88%EF%B8%8F%3C/text%3E%3C/svg%3E">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap">
<script src="https://unpkg.com/chart.js@4.4.3/dist/chart.umd.js" onerror="var s=document.createElement('script');s.src='https://cdn.jsdelivr.net/npm/chart.js@4.4.3/dist/chart.umd.min.js';s.onload=function(){if(typeof updateCharts==='function')updateCharts();};document.head.appendChild(s);"></script>
<link rel="stylesheet" href="assets/results.css">
</head>
<body>
<div class="accent-bar" aria-hidden="true"></div>
<div class="wrap">
 <header class="top">
  <div class="top-row">
   <div class="brand">
    <span class="brand-dot" aria-hidden="true"></span>
    <h1>Japan Flights</h1>
   </div>
   <div class="pills">
    <span class="pill">BUD/VIE &harr; TYO/OSA</span>
    <span class="pill">__MIN_DAYS__&ndash;__MAX_DAYS__d</span>
    <span class="pill pill-window" id="window">__WINDOW__</span>
   </div>
  </div>
  <div class="meta">__META__</div>
 </header>
 <div class="cards">__CARDS__</div>
 <div class="toolbar">
  <div class="seg" role="group" aria-label="Currency">
   <button id="btn-eur" class="active" onclick="setCur('EUR')">EUR</button>
   <button id="btn-huf" onclick="setCur('HUF')">HUF</button>
  </div>
   <div class="filters" aria-label="Table filters">
    <label class="filter">Departure city
     <select id="filter-origin">__ORIGIN_OPTIONS__</select>
    </label>
    <label class="filter">Source
     <select id="filter-source">
      <option value="">All sources</option>
      <option value="google">Google (RT / open jaw)</option>
      <option value="ota">OTA (Skyscanner)</option>
     </select>
    </label>
    <label class="filter">Max leg h
     <input id="filter-leg-max" type="number" min="1" step="1" value="__MAX_LEG_FILTER__" aria-label="Maximum single-leg duration in hours">
    </label>
    <label class="filter">Trip days
     <span class="day-range">
      <input id="filter-days-min" type="number" min="__MIN_DAYS__" max="__MAX_DAYS__" value="__MIN_DAYS__" aria-label="Minimum trip days">
      <span>to</span>
      <input id="filter-days-max" type="number" min="__MIN_DAYS__" max="__MAX_DAYS__" value="__MAX_DAYS__" aria-label="Maximum trip days">
     </span>
    </label>
    <div class="toggles">
     <label class="filter check">
      <input id="filter-bags" type="checkbox" aria-label="Include airline bag fees (1 shared checked bag, 1 carry-on pp)">
      <span class="toggle-ui" aria-hidden="true"></span>
      <span class="toggle-lbl">Bag fees</span>
     </label>
     <label class="filter check">
      <input id="filter-transfers" type="checkbox" aria-label="Include transfer costs (shinkansen, domestic flight, FlixBus)">
      <span class="toggle-ui" aria-hidden="true"></span>
      <span class="toggle-lbl">Transfers</span>
     </label>
    </div>
   </div>
  </div>
  <div class="panel table-wrap">
  <table id="tbl" class="no-bags no-transfers">
  <thead><tr>
   <th data-k="0">#</th><th data-k="1">Type</th><th data-k="2">Route</th>
   <th data-k="3">Outbound</th><th data-k="4">Return</th><th data-k="5" class="num">Days</th>
   <th data-k="6">Outbound leg</th><th data-k="7">Return leg</th>
   <th data-k="8" class="num">Airfare</th><th data-k="9" class="num">Transfers</th><th data-k="10" class="num">Total</th>
   <th>Links</th>
  </tr></thead>
  <tbody>
__ROWS__
</tbody>
  </table>
  </div>
  <div class="insights">
   <div class="panel stats-panel">
    <h3>Scan status</h3>
    <div class="stat-grid">__STATS__</div>
   </div>
   <div class="chart-box">
    <div class="chart-head">
     <div>
      <h3>Cheapest fare by departure date</h3>
      <div class="chart-sub" id="c3-sub">Lowest fare per departure day · follows active filters</div>
     </div>
     <div class="chart-seg" role="group" aria-label="Calendar grouping">
      <button id="cal-origin" class="active" onclick="setCalMode('origin')">BUD vs VIE</button>
      <button id="cal-source" onclick="setCalMode('source')">Google vs OTA</button>
     </div>
    </div>
    <div class="chart-canvas"><canvas id="c3"></canvas></div>
   </div>
  </div>
  <details class="foot-details">
   <summary>About the data &amp; how to read the table</summary>
   <p class="foot">Prices per person from __ADULTS__-adult queries, max __MAX_STOPS__ stops.
   Google and OTA fares are <b>base fares without baggage</b> (Google returns the same
   prices with or without the checked-bag filter — verified). Bag fees are therefore added
   per airline, from each carrier's published online rates, for the actual need:
   <b>1 checked bag shared between the 2 travellers + 1 carry-on per person</b>, charged
   per direction (e.g. Scoot €45, Finnair Light €75, Lufthansa-group Light €70, Condor
   Zero €60 + €30 cabin pp; full-service Asian carriers include both bags). Rates checked
   Sep 2026 — verify the exact amount at booking. Rows marked <i>indicative</i> were
   last checked more than a day ago — re-verify via the Skyscanner link before booking.
   The <i>Max leg h</i> filter (default __MAX_LEG_FILTER__) hides rows where any single leg is longer —
   raise it to uncover cheaper but slower OTA itineraries (durations turn red above 24h).
   By default the table sorts by base <i>Airfare</i> with <i>Bag fees</i> and <i>Transfers</i>
   unchecked — tick either toggle to add per-airline bag fees or transfer estimates and re-rank;
   the detail dialog itemizes every component per airline and direction.
   Open jaw = sum of two one-ways (verify the true multi-city price via the Google links).
   <i>Open jaw · OTA</i> rows come from true Skyscanner multi-city searches (single
   OTA booking for both legs) — still OTA fares with the same caveats.
  Times are local; (+n) = arrival n days after departure; duration includes layovers.
  For round trips the return leg is the actual flight paired with the shown outbound when
  available (fetched via Google's selection API), otherwise a <i>reference</i> (the best
  one-way on the same date, marked &asymp;) &mdash; verify via the Google links.
   Transfers are config estimates, added per person: open jaw = shinkansen;
   round trip = shinkansen + domestic flight; FlixBus per Vienna leg
   (shinkansen €90, domestic flight €65, FlixBus €15/direction). &Delta; vs previous run.
   Airport codes carry full names on hover &mdash; or click any row for a detail card.</p>
  </details>
  <div class="charts">
   <div class="chart-box">
    <div class="chart-head">
     <div>
      <h3>Best deal by route &mdash; Google vs OTA</h3>
      <div class="chart-sub" id="c1-sub">Side-by-side lowest fare per route · follows active filters</div>
     </div>
    </div>
    <div class="chart-canvas"><canvas id="c1"></canvas></div>
   </div>
   <div class="chart-box">
    <div class="chart-head">
     <div>
      <h3>Price history &mdash; daily floor</h3>
      <div class="chart-kpis" id="c2-kpis"></div>
     </div>
     <div class="chart-seg" role="group" aria-label="History window">
      <button id="hist-14" onclick="setHistRange(14)">14d</button>
      <button id="hist-30" class="active" onclick="setHistRange(30)">30d</button>
      <button id="hist-0" onclick="setHistRange(0)">All</button>
     </div>
    </div>
    <div class="chart-canvas"><canvas id="c2"></canvas></div>
   </div>
  </div>
</div>
<dialog id="dlg">
 <div class="dlg-head">
  <h2 id="dlg-title"></h2>
  <button class="dlg-close" aria-label="Close" onclick="document.getElementById('dlg').close()">&#10005;</button>
 </div>
 <div class="dlg-body" id="dlg-body"></div>
</dialog>
<script>
const HUF = __HUF__;
let cur = 'EUR';
function fmt(v) {
  return cur === 'EUR' ? Math.round(v).toLocaleString('en') + ' €'
    : Math.round(v * HUF).toLocaleString('hu') + ' Ft';
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}
function apply() {
  document.querySelectorAll('[data-eur]').forEach(el => { el.textContent = fmt(parseFloat(el.dataset.eur)); });
  document.getElementById('btn-eur').classList.toggle('active', cur === 'EUR');
  document.getElementById('btn-huf').classList.toggle('active', cur === 'HUF');
  redrawSort();
  if (typeof updateCharts === 'function') updateCharts();
}
document.querySelectorAll('#tbl th[data-k]').forEach(th => {
  th.dataset.label = th.innerHTML;
  th.addEventListener('click', () => sortBy(th));
});
let sortKey = 8, sortAsc = true;
const TABLE_LIMIT = __TABLE_LIMIT__;
function applyFilters() {
  const origin = document.getElementById('filter-origin').value;
  const source = document.getElementById('filter-source').value;
  const rawMin = Number(document.getElementById('filter-days-min').value);
  const rawMax = Number(document.getElementById('filter-days-max').value);
  const minDays = Math.min(rawMin, rawMax), maxDays = Math.max(rawMin, rawMax);
  const maxLeg = Number(document.getElementById('filter-leg-max').value);
  const rows = [...document.querySelectorAll('#tbl tbody tr')];
  let matching = 0, visible = 0;
  rows.forEach(row => {
    const kind = row.dataset.kind || 'RT';
    const sourceMatch = !source ||
      (source === 'ota' && kind === 'SS') ||
      (source === 'google' && (kind === 'RT' || kind === 'OJ'));
    const outH = parseFloat(row.dataset.outDur), retH = parseFloat(row.dataset.retDur);
    const legMatch = !maxLeg || ((isNaN(outH) || outH <= maxLeg) &&
                                 (isNaN(retH) || retH <= maxLeg));
    const match = sourceMatch && legMatch &&
      (!origin || row.dataset.origin === origin) &&
      Number(row.dataset.days) >= minDays && Number(row.dataset.days) <= maxDays;
    if (match) matching++;
    const show = match && visible < TABLE_LIMIT;
    row.hidden = !show;
    if (show) {
      visible++;
      const rankEl = row.querySelector('.rank');
      rankEl.textContent = visible;
      rankEl.classList.toggle('top-rank', visible <= 3);
    }
  });
}
function redrawSort() {
  const tb = document.querySelector('#tbl tbody');
  const rows = [...tb.querySelectorAll('tr')];
  rows.sort((a, b) => {
    const ca = a.children[sortKey], cb = b.children[sortKey];
    if (ca.dataset.sortNumber != null && cb.dataset.sortNumber != null) {
      const r = Number(ca.dataset.sortNumber) - Number(cb.dataset.sortNumber);
      return sortAsc ? r : -r;
    }
    let va = ca.dataset.sort ?? ca.innerText.trim(), vb = cb.dataset.sort ?? cb.innerText.trim();
    const na = parseFloat(va.replace(/[^0-9.,-]/g, '').replace(',', '')) || null;
    const nb = parseFloat(vb.replace(/[^0-9.,-]/g, '').replace(',', '')) || null;
    let r;
    if (na !== null && nb !== null) r = na - nb; else r = va.localeCompare(vb);
    return sortAsc ? r : -r;
  });
  rows.forEach(r => tb.appendChild(r));
  document.querySelectorAll('#tbl th[data-k]').forEach(th => {
    const active = parseInt(th.dataset.k) === sortKey;
    th.classList.toggle('sorted', active);
    th.innerHTML = active
      ? th.dataset.label + ' <span class="ind">' + (sortAsc ? '▲' : '▼') + '</span>'
      : th.dataset.label;
  });
  applyFilters();
}
function sortBy(th) {
  const k = parseInt(th.dataset.k);
  if (sortKey === k) sortAsc = !sortAsc; else { sortKey = k; sortAsc = true; }
  redrawSort();
}
function setCur(c) { cur = c; apply(); }
let includeBags = false, includeTransfers = false;
function activePrice(it) {
  const base = it.fare_base != null ? it.fare_base : it.airfare;
  return base + (includeBags ? (it.bag_fee_pp || 0) : 0)
              + (includeTransfers ? (it.transfers || 0) : 0);
}
function updateCards() {
  const mode = includeBags && includeTransfers ? 'All-in'
    : includeBags ? 'Fare + bags'
    : includeTransfers ? 'Fare + transfers'
    : 'Base fare';
  const buckets = {
    all: ITINS,
    rt: ITINS.filter(i => i.kind === 'RT'),
    oj: ITINS.filter(i => i.kind === 'OJ'),
    ss: ITINS.filter(i => i.kind === 'SS'),
  };
  Object.entries(buckets).forEach(([id, list]) => {
    const card = document.querySelector(`.card[data-card="${id}"]`);
    if (!card) return;
    const modeEl = card.querySelector('.card-mode');
    if (modeEl) modeEl.textContent = mode;
    if (!list.length) return;
    let best = list[0], bestP = activePrice(list[0]);
    for (let i = 1; i < list.length; i++) {
      const p = activePrice(list[i]);
      if (p < bestP) { best = list[i]; bestP = p; }
    }
    const valEl = card.querySelector('.card-value');
    if (valEl) valEl.dataset.eur = bestP.toFixed(0);
    const subEl = card.querySelector('.card-sub');
    if (subEl && best.label) subEl.textContent = best.label;
  });
}
function recalc() {
  includeBags = document.getElementById('filter-bags').checked;
  includeTransfers = document.getElementById('filter-transfers').checked;
  const tbl = document.getElementById('tbl');
  tbl.classList.toggle('no-bags', !includeBags);
  tbl.classList.toggle('no-transfers', !includeTransfers);
  document.querySelectorAll('#tbl tbody tr').forEach(tr => {
    const fareTd = tr.children[8], totalTd = tr.children[10];
    if (!fareTd || !totalTd) return;
    const base = parseFloat(fareTd.dataset.baseFare || '0') || 0;
    const bag = parseFloat(tr.dataset.bag || '0') || 0;
    const transfers = parseFloat(totalTd.dataset.transfers || '0') || 0;
    const air = base + (includeBags ? bag : 0);
    const total = air + (includeTransfers ? transfers : 0);
    const fareSpan = fareTd.querySelector('span[data-eur]');
    if (fareSpan) {
      fareSpan.dataset.eur = air.toFixed(0);
    } else if (fareTd.dataset.eur != null) {
      fareTd.dataset.eur = air.toFixed(0);
    }
    fareTd.dataset.sortNumber = air.toFixed(2);
    const totalSpan = totalTd.querySelector('span[data-eur]');
    if (totalSpan) totalSpan.dataset.eur = total.toFixed(0);
    tr.dataset.eurTotal = total.toFixed(2);
    totalTd.dataset.sortNumber = total.toFixed(2);
  });
  updateCards();
  apply();
}
document.getElementById('filter-bags').addEventListener('change', recalc);
document.getElementById('filter-transfers').addEventListener('change', recalc);
document.getElementById('filter-origin').addEventListener('change', applyFilters);
document.getElementById('filter-source').addEventListener('change', applyFilters);
document.getElementById('filter-days-min').addEventListener('input', () => { applyFilters(); updateCharts(); });
document.getElementById('filter-days-max').addEventListener('input', () => { applyFilters(); updateCharts(); });
document.getElementById('filter-leg-max').addEventListener('input', () => { applyFilters(); updateCharts(); });
const ITINS = __ITINS__;
function fdate(iso) {
  return new Date(iso + 'T12:00:00').toLocaleDateString('en-GB',
    { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
}
function durCls(h) {
  return h <= 20 ? 'dur-ok' : (h <= 24 ? 'dur-mid' : 'dur-bad');
}
function legHtml(d, label, unavailable) {
  if (!d || (unavailable && !d.is_reference)) {
    return `<div class="dlg-leg"><h3>${label}</h3>
      <div class="muted">No leg details available for this row &mdash;
      use the Google Flights link below to verify.</div></div>`;
  }
  const ref = !!d.is_reference;
  const names = d.airports || {};
  const codes = (d.route || '').split(' -> ');
  const route = (ref ? '≈ ' : '') + codes.map(c => `<span title="${esc(names[c] || c)}">${esc(c)}</span>`).join(' → ');
  const nameList = [...new Set(codes.map(c => names[c] || c))].join(' · ');
  const times = d.dep ? `${esc(d.dep)} → ${esc(d.arr)}` +
    (d.plus ? ` (+${d.plus})` : '') +
    (d.dur_h ? ` · <span class="${durCls(d.dur_h)}">${d.dur_h}h</span>` : '') : '';
  const stops = (d.stops ?? null) === null ? '' :
    ` · ${d.stops} stop${d.stops === 1 ? '' : 's'}`;
  const fetched = d.fetched_at ? `fetched ${esc(d.fetched_at.replace('T', ' ').replace('Z', ' UTC'))}` : '';
  const refNote = ref
    ? `<div class="muted" style="font-size:.78rem;margin-top:4px">Reference only: the API does not expose
       round-trip return legs, so this is the best one-way on the same date &mdash; your actual
       return flight may differ. Verify via the Google Flights link.</div>`
    : '';
  return `<div class="dlg-leg"><h3>${label}${ref ? ' (reference)' : ''}</h3>
    <div class="route">${route}</div>
    <div class="airports">${esc(nameList)}</div>
    <div>${times}${stops}</div>
    <div><small>${esc((d.airlines || []).join(', '))}</small></div>
    ${refNote}
    <div class="fetched">${fetched}</div></div>`;
}
function showDetails(it) {
  document.getElementById('dlg-title').textContent =
    `${it.kind_label} — ${it.route_txt}`;
  let delta = '';
  if (it.prev_total != null && it.prev_total !== it.total) {
    const diff = it.total - it.prev_total;
    delta = diff < 0
      ? `<span class="delta-chip down">▼ ${fmt(Math.abs(diff)).trim()} cheaper</span>`
      : `<span class="delta-chip up">▲ ${fmt(diff).trim()} more</span>`;
  }
  const bagOff = !includeBags && (it.bag_fee_pp || 0) > 0;
  const trOff = !includeTransfers && (it.transfers || 0) > 0;
  const bagLines = (it.bag_items || []).map(([n, v]) => [esc(n), fmt(v)]);
  const rows = [
    ...(it.ota_base_fare != null
      ? [['OTA base fare', fmt(it.ota_base_fare)]]
      : [['Airfare (base fare)', fmt(it.fare_base != null ? it.fare_base : it.airfare)]]),
    ...(bagOff ? [['Bag fees (excluded by toggle)', '—']] : bagLines),
    ...(trOff ? [['Transfers (excluded by toggle)', '—']]
              : it.transfer_items.map(([n, v]) => [esc(n), fmt(v)])),
  ];
  const grand = it.total - (bagOff ? it.bag_fee_pp || 0 : 0)
                          - (trOff ? it.transfers || 0 : 0);
  const costs = rows.map(([n, v]) =>
    `<tr><td>${n}</td><td>${v}</td></tr>`).join('');
  const links = it.gf_links
    .map(([name, u]) => `<a class="${name === 'Skyscanner' ? 'btn-ss' : ''}" href="${u}" target="_blank" rel="noopener">${esc(name)} ↗</a>`)
    .join('');
  const bagNote = (it.bag_items || []).length
    ? `<div class="dlg-note"><b>Bag fees:</b> computed from each airline's published online rates
       for 1 shared checked bag + 1 carry-on per person &mdash; not a verified quote; verify at booking.</div>`
    : '';
  const otaNote = it.ota_base_fare != null
    ? `<div class="dlg-note dlg-note-warn"><b>OTA caveat:</b> this is an agent fare (separate tickets / self-transfer).` +
      `${it.self_transfer ? ' This is a self-transfer itinerary.' : ''}` +
      `${it.protected ? ' The provider marks the transfer as protected.' : ''}` +
      `${it.indicative ? ' <b>Indicative:</b> this pair was last checked ' +
        Math.round(it.ss_age_hours || 0) + 'h ago &mdash; re-verify via the Skyscanner link before booking.' : ''}` +
      `${it.fetched_at ? ' Fetched ' + esc(it.fetched_at.replace('T', ' ').replace('Z', ' UTC')) + '.' : ''}</div>`
    : '';
  document.getElementById('dlg-body').innerHTML = `
    <div class="dlg-dates">${fdate(it.d1)} → ${fdate(it.d2)} · ${it.days} days · price per person</div>
    <div class="dlg-legs">
     ${legHtml(it.out, 'Outbound')}
     ${legHtml(it.ret, 'Return', it.ret_unavailable)}
    </div>
    ${bagNote}
    ${otaNote}
    <table class="dlg-costs">
      ${costs}
      <tr class="grand"><td>Total per person</td><td class="grand">${fmt(grand)}</td></tr>
    </table>
    <div>${delta}</div>
    <div class="dlg-links">${links}</div>`;
  document.getElementById('dlg').showModal();
}
const dlg = document.getElementById('dlg');
document.querySelectorAll('#tbl tbody tr').forEach(tr => {
  tr.addEventListener('click', e => {
    if (e.target.closest('a')) return;
    const it = ITINS[parseInt(tr.dataset.i)];
    if (it) showDetails(it);
  });
});
dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); });
const CAL_DATA = __CAL_DATA__;
const ROUTE_DATA = __ROUTE_DATA__;
const HIST_DAILY = __HIST_DAILY__;
let calMode = 'origin', histRange = 30;
let c3Chart = null, c1Chart = null, c2Chart = null;
function setCalMode(m) {
  calMode = m;
  document.getElementById('cal-origin').classList.toggle('active', m === 'origin');
  document.getElementById('cal-source').classList.toggle('active', m === 'source');
  updateCharts();
}
function setHistRange(days) {
  histRange = days;
  [14, 30, 0].forEach(d => {
    const el = document.getElementById('hist-' + d);
    if (el) el.classList.toggle('active', d === days);
  });
  updateCharts();
}
function shortDate(iso) {
  const dt = new Date(iso + 'T12:00:00');
  return dt.toLocaleDateString('en-GB', { day: '2-digit', month: 'short' });
}
function curVal(eur) {
  if (eur == null) return null;
  return cur === 'EUR' ? Math.round(eur) : Math.round(eur * HUF);
}
function fmtAxis(v) {
  if (cur === 'EUR') return Math.round(v).toLocaleString('en') + ' €';
  return Math.round(v / 1000) + 'k Ft';
}
function recPrice(r) {
  return r.b + (includeBags ? r.g : 0) + (includeTransfers ? r.t : 0);
}
function makeGrad(ctx, rgbaTop, rgbaBot) {
  const g = ctx.createLinearGradient(0, 0, 0, 240);
  g.addColorStop(0, rgbaTop);
  g.addColorStop(1, rgbaBot);
  return g;
}
function baseChartOpts(tooltipCb) {
  return {
    responsive: true,
    maintainAspectRatio: false,
    interaction: { mode: 'index', intersect: false },
    scales: {
      x: {
        grid: { display: false },
        border: { display: false },
        ticks: { maxTicksLimit: 9, maxRotation: 0, autoSkipPadding: 14, font: { size: 11 }, color: '#64748b' }
      },
      y: {
        grid: { color: 'rgba(15, 23, 42, 0.06)', drawTicks: false },
        border: { display: false, dash: [3, 3] },
        ticks: { padding: 8, maxTicksLimit: 6, font: { size: 11 }, color: '#64748b', callback: fmtAxis }
      }
    },
    plugins: {
      legend: {
        position: 'bottom',
        labels: { usePointStyle: true, pointStyle: 'circle', boxWidth: 7, boxHeight: 7, padding: 14, font: { size: 11, weight: '600' }, color: '#475569' }
      },
      tooltip: {
        backgroundColor: '#0f172a',
        titleColor: '#f8fafc',
        bodyColor: '#e2e8f0',
        borderColor: 'rgba(255,255,255,0.08)',
        borderWidth: 1,
        padding: 11,
        cornerRadius: 10,
        displayColors: true,
        boxPadding: 5,
        titleFont: { size: 12, weight: '700' },
        bodyFont: { size: 11 },
        callbacks: tooltipCb
      }
    }
  };
}
function updateCharts() {
  const maxLeg = Number(document.getElementById('filter-leg-max').value) || 0;
  const rawMin = Number(document.getElementById('filter-days-min').value);
  const rawMax = Number(document.getElementById('filter-days-max').value);
  const minDays = Math.min(rawMin, rawMax), maxDays = Math.max(rawMin, rawMax);
  const okRec = r => (!maxLeg || !r.h || r.h <= maxLeg) && r.d >= minDays && r.d <= maxDays;

  // Always update history KPI chips even if Chart.js is still loading
  const slice = histRange > 0 && HIST_DAILY.length > histRange
    ? HIST_DAILY.slice(-histRange)
    : HIST_DAILY;
  const eurVals = slice.map(x => includeTransfers ? x.tot : x.air);
  const kpiEl = document.getElementById('c2-kpis');
  if (kpiEl) {
    if (eurVals.length) {
      const latest = eurVals[eurVals.length - 1];
      const low = Math.min(...eurVals), high = Math.max(...eurVals);
      const modeTxt = includeTransfers ? 'incl. transfers' : 'airfare';
      kpiEl.innerHTML =
        `<span class="kpi-chip">Latest <b>${fmt(latest)}</b></span>` +
        `<span class="kpi-chip kpi-good">Low <b>${fmt(low)}</b></span>` +
        `<span class="kpi-chip">High <b>${fmt(high)}</b></span>` +
        `<span class="kpi-note">${modeTxt}</span>`;
    } else {
      kpiEl.innerHTML = '<span class="kpi-note">No history recorded yet</span>';
    }
  }
  if (typeof Chart === 'undefined') return;
  Chart.defaults.font.family = '"Plus Jakarta Sans", system-ui, -apple-system, sans-serif';

  // --- C3: Cheapest fare by departure date ---
  const c3El = document.getElementById('c3');
  if (c3El) {
    const ctx3 = c3El.getContext('2d');
    const dates = CAL_DATA.dates || [];
    const labels = dates.map(shortDate);
    const groups = calMode === 'origin'
      ? [
          { key: 'BUD', label: 'Budapest (BUD)', match: r => r.o === 'BUD', color: '#2563eb', top: 'rgba(37,99,235,0.16)', bot: 'rgba(37,99,235,0.0)' },
          { key: 'VIE', label: 'Vienna (VIE)', match: r => r.o === 'VIE', color: '#f97316', top: 'rgba(249,115,22,0.12)', bot: 'rgba(249,115,22,0.0)' }
        ]
      : [
          { key: 'google', label: 'Google (RT / OJ)', match: r => r.s === 'google', color: '#4f46e5', top: 'rgba(79,70,229,0.12)', bot: 'rgba(79,70,229,0.0)' },
          { key: 'ota', label: 'OTA (Skyscanner)', match: r => r.s === 'ota', color: '#0284c7', top: 'rgba(2,132,199,0.16)', bot: 'rgba(2,132,199,0.0)' }
        ];
    const metaByDs = [];
    const datasets = groups.map(g => {
      const vals = [], metas = [];
      for (const d1 of dates) {
        const list = (CAL_DATA.items[d1] || []).filter(r => g.match(r) && okRec(r));
        let best = null, bestP = Infinity;
        for (const r of list) {
          const p = recPrice(r);
          if (p < bestP) { bestP = p; best = r; }
        }
        vals.push(best ? curVal(bestP) : null);
        metas.push(best);
      }
      metaByDs.push(metas);
      return {
        label: g.label,
        data: vals,
        borderColor: g.color,
        backgroundColor: makeGrad(ctx3, g.top, g.bot),
        fill: true,
        spanGaps: true,
        tension: 0.3,
        borderWidth: 2.2,
        pointRadius: 0,
        pointHoverRadius: 5,
        pointHoverBackgroundColor: g.color,
        pointHoverBorderColor: '#fff',
        pointHoverBorderWidth: 2,
      };
    });
    const opts3 = baseChartOpts({
      title: items => items.length ? fdate(dates[items[0].dataIndex]) : '',
      label: ctx => {
        const m = metaByDs[ctx.datasetIndex]?.[ctx.dataIndex];
        if (!m) return null;
        const p = fmt(recPrice(m));
        const extra = [m.r, m.d + 'd', m.a].filter(Boolean).join(' · ');
        return ` ${ctx.dataset.label}: ${p} (${extra})`;
      }
    });
    if (c3Chart) c3Chart.destroy();
    c3Chart = new Chart(ctx3, { type: 'line', data: { labels, datasets }, options: opts3 });
  }

  // --- C1: Best deal by route (Google vs OTA grouped bars) ---
  const c1El = document.getElementById('c1');
  if (c1El) {
    const routes = ROUTE_DATA.routes || [];
    const metaG = [], metaO = [];
    const dataG = [], dataO = [];
    for (const rName of routes) {
      const list = (ROUTE_DATA.items[rName] || []).filter(okRec);
      let bestG = null, pG = Infinity, bestO = null, pO = Infinity;
      for (const r of list) {
        const p = recPrice(r);
        if (r.s === 'google' && p < pG) { pG = p; bestG = r; }
        if (r.s === 'ota' && p < pO) { pO = p; bestO = r; }
      }
      dataG.push(bestG ? curVal(pG) : null);
      dataO.push(bestO ? curVal(pO) : null);
      metaG.push(bestG);
      metaO.push(bestO);
    }
    const opts1 = baseChartOpts({
      label: ctx => {
        const m = (ctx.datasetIndex === 0 ? metaG : metaO)[ctx.dataIndex];
        if (!m) return ` ${ctx.dataset.label}: no match`;
        const extra = [shortDate(m.d1), m.d + 'd', m.a].filter(Boolean).join(' · ');
        return ` ${ctx.dataset.label}: ${fmt(recPrice(m))} (${extra})`;
      }
    });
    opts1.scales.x.ticks.maxTicksLimit = 10;
    const ds1 = [
      { label: 'Google', data: dataG, backgroundColor: '#4f46e5', hoverBackgroundColor: '#4338ca', borderRadius: 6, borderSkipped: false, maxBarThickness: 28 },
      { label: 'OTA (Skyscanner)', data: dataO, backgroundColor: '#0ea5e9', hoverBackgroundColor: '#0284c7', borderRadius: 6, borderSkipped: false, maxBarThickness: 28 }
    ];
    if (c1Chart) c1Chart.destroy();
    c1Chart = new Chart(c1El.getContext('2d'), { type: 'bar', data: { labels: routes, datasets: ds1 }, options: opts1 });
  }

  // --- C2: Price history — daily floor + 7d moving average ---
  const c2El = document.getElementById('c2');
  if (c2El) {
    const ctx2 = c2El.getContext('2d');
    const labels2 = slice.map(x => shortDate(x.d));
    const vals2 = eurVals.map(curVal);
    const ma7 = eurVals.map((_, i) => {
      const w = eurVals.slice(Math.max(0, i - 6), i + 1);
      return curVal(w.reduce((a, b) => a + b, 0) / w.length);
    });
    const opts2 = baseChartOpts({
      title: items => items.length ? fdate(slice[items[0].dataIndex].d) : '',
      label: ctx => ctx.raw == null ? null : ` ${ctx.dataset.label}: ${fmt(cur === 'EUR' ? ctx.raw : ctx.raw / HUF)}`
    });
    const ds2 = [
      {
        label: includeTransfers ? 'Daily lowest total' : 'Daily lowest airfare',
        data: vals2,
        borderColor: '#2563eb',
        backgroundColor: makeGrad(ctx2, 'rgba(37,99,235,0.18)', 'rgba(37,99,235,0.0)'),
        fill: true,
        tension: 0.28,
        borderWidth: 2.3,
        pointRadius: slice.length <= 16 ? 2.5 : 0,
        pointHoverRadius: 5,
        pointHoverBackgroundColor: '#2563eb',
        pointHoverBorderColor: '#fff',
        pointHoverBorderWidth: 2,
      },
      {
        label: '7-day avg',
        data: ma7,
        borderColor: '#94a3b8',
        borderDash: [5, 4],
        fill: false,
        tension: 0.35,
        borderWidth: 1.6,
        pointRadius: 0,
        pointHoverRadius: 4,
      }
    ];
    if (c2Chart) c2Chart.destroy();
    c2Chart = new Chart(ctx2, { type: 'line', data: { labels: labels2, datasets: ds2 }, options: opts2 });
  }
}
recalc();
</script>
</body>
</html>
"""


def refresh_html(cfg, conn, args, run_ts, progress):
    rows = load_rows(conn, cfg)
    itins = build_with_optional_skyscanner(cfg, conn, rows)
    label_itins(itins)
    prev, prev_ts = prev_totals(conn)
    html_doc = render_html(cfg, itins, prev, prev_ts, run_ts, conn, args, progress)
    Path(args.out).write_text(html_doc, encoding="utf-8")
    return itins, prev, prev_ts
