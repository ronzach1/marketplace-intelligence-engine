"""Render a self-contained HTML view of persisted scanner results."""

from decimal import Decimal
from html import escape


CSS = """
:root { color-scheme: light; --ink: #172432; --muted: #516273; --line: #dce5eb;
        --paper: #fff; --base: #f3f7f8; --navy: #142d3a; --green: #00645a; }
* { box-sizing: border-box; }
body { margin: 0; color: var(--ink); background: var(--base); font: 15px/1.55 system-ui, sans-serif; }
main, .hero-inner { width: min(1100px, calc(100% - 36px)); margin: auto; }
.hero { color: white; background: var(--navy); padding: 37px 0 33px; }
.hero p { color: #c5d9dd; }
h1 { font-size: clamp(2.15rem, 6vw, 3.4rem); line-height: 1.05; margin: 6px 0 13px; letter-spacing: -.045em; }
h2 { margin: 0 0 12px; letter-spacing: -.027em; font-size: 1.55rem; }
h3 { margin: 16px 0 8px; font-size: 1.04rem; }
p { margin: 0 0 12px; }
nav { display: flex; flex-wrap: wrap; gap: 18px; margin-top: 16px; }
a { color: var(--green); text-underline-offset: .18em; }
.hero a { color: #8fe8d7; }
main { padding: 24px 0 36px; }
section { background: var(--paper); border: 1px solid var(--line); border-radius: 12px; margin: 0 0 18px; padding: 20px; }
.stats { display: grid; grid-template-columns: repeat(auto-fit,minmax(125px,1fr)); gap: 10px; margin: 14px 0; }
.stat { background: #eef5f5; padding: 10px 12px; border-radius: 7px; }
.stat b { display: block; font-size: 1.42rem; font-variant-numeric: tabular-nums; }
.muted { color: var(--muted); }
.scroll { overflow: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { border-bottom: 1px solid var(--line); padding: 8px 9px; text-align: left; vertical-align: top; }
th { background: #eef5f5; font-size: .85rem; }
tbody tr:last-child td { border-bottom: 0; }
.good { color: #00645a; }
.loss { color: #9b3037; }
.review { color: #875005; }
small { display: block; }
code { overflow-wrap: anywhere; }
@media print { body, section { background: white; } .hero { background: white; color: black; } .hero p, .hero a { color: black; } }
"""


def e(value):
    return escape(str(value), quote=True)


def table(headers, rows):
    headings = "".join(f'<th scope="col">{e(item)}</th>' for item in headers)
    body = "".join("<tr>" + "".join(f"<td>{item}</td>" for item in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>'


def money(value):
    return "—" if value is None else f"€{Decimal(value):,.2f}"


def decorated(status, style):
    return f'<strong class="{style}">{e(status)}</strong>'


def scan_section(index, scan):
    report = scan["report"]
    coverage = report["coverage"]
    stats = [("Checked", coverage["checked"]), ("Fresh opportunities", report["active_count"]),
             ("Carried forward", coverage["carried_forward"]), ("Confirmed losses", report["new_loss_count"])]
    cards = "".join(f'<div class="stat"><b>{e(count)}</b>{e(label)}</div>' for label, count in stats)
    evaluations = {row["sku"]: row for row in scan["evaluations"]}
    visible = {row["sku"]: row for row in scan["active"]}
    losses = {row["sku"] for row in scan["new_losses"]}
    rows = []
    tiers = []
    for sku, observed in sorted(evaluations.items()):
        row = visible.get(sku, observed)
        selected = row.get("selection")
        tier = selected[1] if selected else {}
        demand = observed["demand"]["counts"]
        warning = row.get("refresh_status")
        status = observed["status"] if sku not in visible or not warning else f'{row["status"]} · carried'
        display = decorated(status, "loss" if sku in losses else "good" if row.get("actionable") else "review")
        if sku in losses:
            display += '<small class="loss">Confirmed loss transition</small>'
        if warning:
            display += f'<small class="muted">{e(warning)} · {e(row.get("pricing_freshness"))}</small>'
        rows.append([f'<strong>{e(row["name"])}</strong><small class="muted">{e(sku)}</small>', display,
                     e(demand.get("30", "—")), e(demand.get("7", "—")), money(tier.get("cost")),
                     money(tier.get("current_profit_eur")), e(row.get("checked_at", "—"))])
        for listing in row.get("listings", ()):
            for item in listing["tiers"]:
                tiers.append([e(row["name"]), e(listing["merchant"]), f'{item["minimum"]}–{item["maximum"]}',
                              money(item.get("cost")), money(item.get("current_profit_eur")), e(item["status"])])
    headers = ("Product", "Evidence", "30d", "7d", "Landed cost", "Profit / unit", "Quote checked")
    labels = ("Product", "Merchant", "Quantity", "Landed cost", "Profit / unit", "Assessment")
    mode = "Cold catalog and first discovery" if index == 1 else "Warm catalog and changed evidence"
    catalog = "Reused structural cache" if report["catalog"].get("reused") else "Reconciled supplier pages"
    return f"""<section id="scan-{index}">
<h2>{mode}</h2><p class="muted">{e(report["status"])} · {e(catalog)} · {e(report["finished_at"])}</p>
<div class="stats">{cards}</div>
{table(headers, rows)}
<details><summary>Show offer and quantity-tier evidence</summary>{table(labels, tiers)}</details>
<p><small>Audit path <code>{e(scan["audit_path"])}</code></small></p>
</section>"""


def render(path, results):
    reference = results["reference"]
    changes = results["reference_changes"]
    names = {row["sku"]: row.get("original_title", row.get("name", row["sku"])) for row in reference["products"]}
    movements = [[e(names.get(sku, sku)), "Entered", "Qualified ranked observation"] for sku in changes["entered"]]
    movements.extend([e(item["sku"]), "Left", e(item["reason"]).replace("_", " ")] for item in changes["left"])
    scans = "".join(scan_section(number, scan) for number, scan in enumerate(results["scans"], 1))
    tracking = [[e(sku), e(state)] for sku, state in sorted(results["tracking"].items())]
    path.write_text(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Marketplace Intelligence Engine · Offline scan report</title><style>{CSS}</style></head>
<body><header class="hero"><div class="hero-inner">
<p>Synthetic data · Offline scan report</p><h1>Marketplace Intelligence Engine</h1>
<p>Two complete scans show how supplier evidence changes opportunity and reference catalog decisions.</p>
<nav aria-label="Report sections"><a href="#scan-1">Initial scan</a><a href="#scan-2">Follow-up scan</a>
<a href="#reference">Reference catalog</a><a href="#tracking">Tracked state</a></nav>
</div></header><main>
{scans}
<section id="reference"><h2>Independent reference catalog</h2>
<p>{len(reference["products"])} current members · minimum {e(reference["minimum"])} observed sales in 30 days</p>
{table(("Product or SKU", "Change", "Reason"), movements)}
<p class="muted">The failed refresh kept the previous version. {e(results["reference_refresh_failure"])}</p>
</section>
<section id="tracking"><h2>Tracked state after follow-up</h2>{table(("SKU", "Ledger state"), tracking)}</section>
<p class="muted">External transport attempts: {e(results["network_attempts"])}. Data is generated for this demonstration. Review the evidence before acting.</p>
</main></body></html>
""", encoding="utf-8", newline="\n")
