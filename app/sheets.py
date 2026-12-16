"""Atomic writes for the two scanner-managed Google Sheets tabs."""

import re
import time
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote

import validated as v
from engine import NEAR, WINDOWS, qualifying_tier, tier_rows
from sheets_auth import GooglePublicationError, authorized_session

ACTION = ["G2A Product", "Supplier", "Supplier Product", "Purchase Cost (€)", "Available Quantity", "Buyer Rating",
          "Cheapest Retail Base (€)", "Expected Proceeds (€)", "Profit / Key (€)", "Margin %", "ROI %",
          "Sales 90d", "Commission", "Activation", "Last Checked", "Time Since Last Update"]
DETAILS = ["G2A Product", "G2A ID", "Supplier", "Supplier Product", "Supplier Product ID", "Supplier Seller",
           "Offer ID", "Purchase Cost (€)", "Available Quantity", "Buyer Rating", "Rating Count",
           "Seller Orders", "Minimum Order Quantity", "Quantity Tier", "Expected Proceeds (€)", "Profit / Key (€)",
           "Margin %", "ROI %", "Tested Base (€)", "Commission", "Last Checked", "Time Since Last Update"]
SALES = ["Sales 90d", "Sales 30d", "Sales 7d", "Sales 24h (est.)", "30d/7d Sales Ratio"]
OLD_ACTION = [*ACTION[:11], "Sales (90/30/7d)", *ACTION[12:]]
OLD_DETAILS = DETAILS[:]
ACTION[4] = "Profitable Stock"
ACTION[11:12] = SALES
ACTION.append("Near-profitable Stock")
DETAILS.extend(SALES)
V2_ACTION = ACTION[:]
V2_DETAILS = DETAILS[:]
WEEKLY_POTENTIAL = "Weekly Profit Potential (€)"
ACTION.insert(9, WEEKLY_POTENTIAL)
DETAILS.insert(16, WEEKLY_POTENTIAL)
TABS = {
    "Action Sheet": (ACTION, [380, 94, 210, 117, 107, 90, 126, 137, 96, 135, 83, 83,
                              100, 100, 100, 115, 115, 205, 120, 168, 175, 125]),
    "Supplier Details": (DETAILS, [340, 132, 90, 210, 130, 145, 120, 125, 105, 90, 104, 100, 116, 106,
                                    130, 106, 135, 90, 90, 110, 140, 168, 175, 100, 100, 100, 115, 115]),
}
HEADER_NOTES = {
    "Action Sheet": {
        "Purchase Cost (€)": "Lowest qualifying supplier cost per key, including Keybin’s 0.25% buyer fee.",
        "Available Quantity": "Total instant stock in profitable supplier offers and quantity tiers. Each offer is counted once. See Supplier Details for tier prices and quantities.",
        "Cheapest Retail Base (€)": "Lowest competing G2A US retail base price, excluding your own seller account. The buyer’s checkout price can differ.",
        "Expected Proceeds (€)": "Estimated seller proceeds per key after G2A commission at the tested selling base. That base can differ from the cheapest retail base shown.",
        "Commission": "STANDARD uses regular G2A commission. A label such as ‘tested €8.30’ gives the selling base used to estimate proceeds.",
        "Activation": "Whether the supplier key was independently verified to activate in the regions promised by the G2A listing. UNVERIFIED means that check is still open, even for GLOBAL listings.",
    },
    "Supplier Details": {
        "Purchase Cost (€)": "Supplier cost per key for this order tier, including Keybin’s 0.25% buyer fee.",
        "Available Quantity": "Instant stock for this offer. Rows with the same Offer ID share that stock.",
        "Expected Proceeds (€)": "Estimated seller proceeds per key after G2A commission at the selling price shown in Tested Base (€).",
        "Commission": "Commission used to estimate proceeds for this tier. STANDARD uses the regular G2A commission.",
    },
}
HEADER = 4
MARKER = "g2a_wholesale_scanner_v1"
WORKBOOK_TITLE = "Wholesale Opportunities"
SETUP_TAB = "_Wholesale scanner setup_"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
METADATA = "properties(title),sheets(properties(sheetId,title,gridProperties),developerMetadata,basicFilter,filterViews,conditionalFormats)"
SCHEMA_MARKER = "wholesale_scanner_columns_v3"
V2_SCHEMA_MARKER = "wholesale_scanner_columns_v2"
GRAY = {"red": .91, "green": .93, "blue": .95}
RED = {"red": 1, "green": .24, "blue": .24}
ORANGE = {"red": 1, "green": .84, "blue": .52}
STALE = {"red": 1, "green": .93, "blue": .72}
AVAILABLE = {"red": .90, "green": .96, "blue": .90}
RATIO_YELLOW = {"red": 1, "green": 1, "blue": 0}


def literal(value):
    return '"' + str(value).replace('"', '""') + '"'


def serial(at):
    delta = at.astimezone(timezone.utc) - datetime(1899, 12, 30, tzinfo=timezone.utc)
    # Round down to a whole second so expiration is never extended by serialization.
    return format(Decimal(delta.days * 86400 + delta.seconds) / Decimal(86400), ".11f")


def cell(value=None, *, note=None, link=None, format_type=None):
    result = {}
    if value is not None:
        if link:
            result["userEnteredValue"] = {"formulaValue": f"=HYPERLINK({literal(link)},{literal(value)})"}
        elif isinstance(value, (int, Decimal)):
            result["userEnteredValue"] = {"numberValue": float(value)}
        else:
            result["userEnteredValue"] = {"stringValue": str(value)}
    if note:
        result["note"] = note
    if format_type:
        patterns = {"eur": ("CURRENCY", '"€"0.00##;-"€"0.00##'),
                    "profit": ("CURRENCY", '"€"0.00;-"€"0.00'),
                    "purchase": ("CURRENCY", '"€"0.00;-"€"0.00'),
                    "percent": ("PERCENT", "0.00%"), "rating": ("NUMBER", "0.00"),
                    "decimal": ("NUMBER", "0.00")}
        kind, pattern = patterns[format_type]
        result.setdefault("userEnteredFormat", {})["numberFormat"] = {"type": kind, "pattern": pattern}
    return result


def quote_age(checked_at, valid_until):
    checked_serial = serial(checked_at)
    age = (f'LET(minutesOld,MAX(0,INT((NOW()-{checked_serial})*1440)),'
           'IF(minutesOld>=1440,INT(minutesOld/1440)&"d ","")&'
           'IF(minutesOld>=60,MOD(INT(minutesOld/60),24)&"h ","")&MOD(minutesOld,60)&"m ago")')
    if valid_until is not None:
        age = f'IF(NOW()>={serial(valid_until)},"Stale · ","")&' + age
    return {"userEnteredValue": {"formulaValue": "=" + age},
            "note": "Last verified at " + timestring(checked_at) + "."}


def product_link(sku, name):
    ascii_name = unicodedata.normalize("NFKD", name.casefold()).encode("ascii", "ignore").decode()
    slug = "-".join(re.findall(r"[a-z0-9]+", ascii_name))
    return f"https://www.g2a.com/{slug}-i{sku}"


def timestring(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def pricing_note(row, tier):
    retail = row["retail"]
    term = row.get("term")
    pieces = [f"Tested seller base €{tier['tested_base_eur']}.",
              f"Lowest competing US base €{retail['market_lowest_base_eur']}.",
              f"Lowest observed competing US final €{retail['market_cheapest_final_eur']} "
              f"at seller base €{retail['market_cheapest_base_eur']}.",
              f"Simulator OTHER buyer quote €{tier['other_buyer_eur']}.",
              f"Simulated OTHER income €{tier['other_income_eur']}. Proceeds shown are an estimate.",
              f"Additional cost reserve €{row['reserve']} / key.",
              f"Best modeled standard profit €{tier['best_standard_profit_eur']} / key at "
              f"€{tier['best_standard_tested_base_eur']}."]
    if "withdrawal_fee_rate" in tier:
        pieces.append(f"Withdrawal fee {Decimal(tier['withdrawal_fee_rate'])*100:g}% of seller proceeds "
                      f"(€{tier['withdrawal_fee_eur']} / key). Total effective fees €{tier['effective_fee_eur']} / key.")
    if term is not None:
        pieces.append(f"Official reduced rate {Decimal(term['promo_rate'])*100:g}% plus "
                      f"€{term['promo_fixed_eur']} at base up to €{term['cap_eur']} until {term['ends_cet']}.")
    return " ".join(pieces)


def sales_cells(row):
    counts = row["demand"]["counts"]
    monthly, weekly = counts.get(30), counts.get(7)
    ratio = Decimal(monthly) / weekly if monthly is not None and weekly else None
    return [*(cell(counts.get(window)) for window in WINDOWS),
            cell(row.get("estimated_sales_24h"), note="Estimate from rolling demand history."),
            cell(ratio, format_type="decimal")]


def weekly_profit(row, tier):
    sales = row["demand"]["counts"].get(7)
    profit = tier.get("current_profit_eur")
    return sales * profit if sales is not None and profit is not None else None


def action_row(row, lost=False, *, current_quote=False):
    listing, tier = row["selection"]
    retail = row["retail"]
    valid = row["valid_until"] if not lost or current_quote else None
    cost_note = (f"Offer {listing['offer_id']}. Listed cost, feedback, profit and ROI apply to "
                 f"{tier['minimum']}–{tier['maximum']} keys from this offer. See Supplier Details for other offers.")
    status = "NO LONGER PROFITABLE" if lost else row["status"]
    if row.get("refresh_status"):
        status += " · refresh " + row["refresh_status"]
    time_note = ("Last verified negative price check." if valid is None
                 else "Prices become stale at " + timestring(valid))
    commission = "Standard Games and DLC commission 9.9% plus €0.40."
    if row.get("term"):
        term = row["term"]
        commission += f" Official promotion terms are {Decimal(term['promo_rate']) * 100:g}% plus €{term['promo_fixed_eur']}."
    if tier["tested_base_eur"] != retail["market_lowest_base_eur"]:
        status += f" · tested €{tier['tested_base_eur']}"
    return [
        cell(row["name"], link=product_link(row["sku"], row["name"])),
        cell(listing["supplier"]),
        cell(listing["supplier_id"], note=listing["supplier_name"]),
        cell(tier["cost"], format_type="purchase", note=cost_note),
        cell(row["profitable_stock"], note="Total instant stock available in profitable order tiers. "
             "Each offer contributes its largest profitable tier once. Prices vary by offer and quantity."),
        cell(listing["rating"], format_type="rating"),
        cell(retail["market_lowest_base_eur"], format_type="eur"),
        cell(tier["current_proceeds_eur"], format_type="eur", note=pricing_note(row, tier)),
        cell(tier.get("current_profit_eur"), format_type="profit"),
        cell(weekly_profit(row, tier), format_type="profit"),
        cell(tier["current_margin_pct"] / 100, format_type="percent"),
        cell(tier["roi"], format_type="percent"),
        *sales_cells(row),
        cell(status, note=commission),
        cell(row["activation"]),
        cell(timestring(row["checked_at"]), note=time_note),
        quote_age(row["checked_at"], valid),
        cell(row.get("near_profitable_stock", 0)),
    ]


def details_rows(row):
    verified_at = row["checked_at"] if row.get("refresh_status") else row["presented_at"]
    for listing, tier in tier_rows(row):
        valid = tier["valid_until"]
        if not qualifying_tier(tier) or valid is None or valid <= verified_at:
            continue
        values = [row["name"], row["sku"], listing["supplier"], listing["supplier_name"], listing["supplier_id"],
                  listing["merchant"], listing["offer_id"], tier["cost"], listing["stock"], listing["rating"],
                  listing["rating_count"], listing["order_count"], listing["minimum_order"],
                  f"{tier['minimum']}–{tier['maximum']}", tier["current_proceeds_eur"], tier.get("current_profit_eur"),
                  weekly_profit(row, tier),
                  tier["current_margin_pct"] / 100, tier["roi"], tier["tested_base_eur"],
                  (tier["status"] if tier["status"] in v.POSITIVE else NEAR)
                  + (" · refresh " + row["refresh_status"] if row.get("refresh_status") else ""),
                  timestring(row["checked_at"])]
        formats = {7: "purchase", 9: "rating", 14: "eur", 15: "profit", 16: "profit", 17: "percent", 18: "percent", 19: "eur"}
        notes = {8: "Instant stock for this offer. Repeated values across this Offer ID's tiers refer to the same stock.",
                 14: pricing_note(row, tier)}
        yield [cell(value, link=product_link(row["sku"], row["name"]) if pos == 0 else None,
                    format_type=formats.get(pos), note=notes.get(pos)) for pos, value in enumerate(values)] + [quote_age(row["checked_at"], valid), *sales_cells(row)]


def content(report, active, lost):
    counts = report["coverage"]
    status = report["status"]
    actionable = report.get("active_count", sum(row["status"] in v.POSITIVE for row in active))
    near = sum(row["status"] == NEAR for row in active)
    if status == "SETUP":
        headline = "READY • Run Full Scan to publish live opportunities."
    elif status == "FAILED":
        headline = f"SCAN FAILED • {report['message']} • Prior evaluations remain in local history."
    else:
        headline = (f"{status} • {report['mode']} • {actionable} profitable at refresh • "
                    f"{near} near-profitable • {len(lost)} new losses • "
                    f"{counts.get('checked', 0)} checked • {counts.get('unchecked', 0)} unchecked")
        if counts.get("carried_forward"):
            headline += f" • {counts['carried_forward']} prior quotes retained for review"
    if not actionable and status == "COMPLETE":
        headline += " • No currently verified profitable products in this scan scope"
    checked = f"Last run {report['finished_at']} • {report['message']} • Time Since Last Update shows quote age and marks stale quotes. Last verified values stay visible until refresh."
    if report.get("publication_receipt"):
        checked = f"{publication_marker(report['publication_receipt'])} • {checked}"
    intro = [[cell(headline)], [cell(checked)], [promotion_line(report)],
             [cell("Research only. Proceeds are estimates. Activation requires human verification. Unsold keys may lose margin after the promotion.")]]
    loss_by_sku = {row["sku"]: row for row in lost}
    active_ids = {row["sku"] for row in active}
    actions = []
    for row in active:
        loss = loss_by_sku.get(row["sku"])
        if loss is None:
            actions.append(action_row(row))
        elif row["checked_at"] >= loss["checked_at"]:
            actions.append(action_row(row, True, current_quote=True))
        else:
            actions.append(action_row(loss, True))
    return {
        "Action Sheet": intro + [header_cells("Action Sheet")]
        + actions
        + [action_row(row, True) for row in lost if row["sku"] not in active_ids],
        "Supplier Details": intro[:3] + [[cell("Each offer's instant stock is shared across its displayed quantity tiers.")]]
        + [header_cells("Supplier Details")] + [detail for row in active for detail in details_rows(row)],
    }


def header_cells(tab):
    return [cell(title, note=HEADER_NOTES[tab].get(title)) for title in TABS[tab][0]]


def promotion_line(report):
    windows = report["promotions"]
    if not windows:
        return cell("No active promotion in the imported terms.", link=report["promotion_source_url"])
    snippets = []
    for item in windows:
        expiry = datetime.fromisoformat(item["expires"])
        deadline = expiry.strftime("%Y-%m-%d %H:%M") + " " + item["timezone"]
        remaining = f"MAX(0,{serial(expiry)}-NOW())"
        label = literal(f"{item['products']} listed products • {deadline} • ")
        snippets.append(f'{label}&IF({remaining}=0,"expired",TEXT({remaining},"[h]")&"h "&TEXT({remaining},"mm")&"m remaining")')
    expr = '&" | "&'.join(snippets)
    formula = f"=HYPERLINK({literal(report['promotion_source_url'])},{expr})"
    return {"userEnteredValue": {"formulaValue": formula}}


def gr(sheet_id, r0, r1, c0, c1):
    return dict(sheetId=sheet_id, startRowIndex=r0, endRowIndex=r1, startColumnIndex=c0, endColumnIndex=c1)


def column_letter(index):
    first, last = divmod(index, 26)
    return (chr(64 + first) if first else "") + chr(65 + last)


def retain_filter(settings, target, index_map):
    result = {"range": target}
    for key, field in (("filterSpecs", "columnIndex"), ("sortSpecs", "dimensionIndex")):
        kept = [{**item, field: index_map[item[field]]} for item in settings.get(key, [])
                if item.get(field) in index_map]
        if kept:
            result[key] = kept
    if not settings.get("filterSpecs"):
        criteria = {str(index_map[int(index)]): value for index, value in settings.get("criteria", {}).items()
                    if int(index) in index_map}
        if criteria:
            result["criteria"] = criteria
    return result


def managed_tabs(grid):
    return {item["properties"]["title"]: item for item in grid
            if any(mark.get("metadataKey") == MARKER and mark.get("metadataValue") == item["properties"]["title"]
                   for mark in item.get("developerMetadata", []))}


def batch(request_data, grid):
    """Build one atomic batch. Sheets with matching names must be scanner-managed."""
    body = [{"updateSpreadsheetProperties": {
        "properties": {"autoRecalc": "MINUTE", "timeZone": "Etc/UTC", "locale": "en_US"},
        "fields": "autoRecalc,timeZone,locale",
    }}]
    by_title = {item["properties"]["title"]: item for item in grid}
    ids = {item["properties"]["sheetId"] for item in grid}
    managed = managed_tabs(grid)
    for title, rows in request_data.items():
        columns, sizes = TABS[title]
        width = len(columns)
        existing = by_title.get(title)
        need = max(len(rows), HEADER + 2)
        if existing is None:
            sheet_id = max(ids, default=0) + 1
            ids.add(sheet_id)
            height = max(need, 100)
            grid_data = {"rowCount": height, "columnCount": width, "frozenRowCount": HEADER + 1}
            body.extend([
                {"addSheet": {"properties": {"title": title, "sheetId": sheet_id, "gridProperties": grid_data}}},
                {"createDeveloperMetadata": {"developerMetadata": {
                    "metadataKey": MARKER, "metadataValue": title, "location": {"sheetId": sheet_id},
                    "visibility": "DOCUMENT"}}},
            ])
            for i in range(HEADER):
                body.append({"mergeCells": {"range": gr(sheet_id, i, i + 1, 0, width), "mergeType": "MERGE_ALL"}})
        else:
            if title not in managed:
                raise ValueError(f"Existing tab {title!r} is not managed by this scanner. Use a separate spreadsheet.")
            sheet_id = existing["properties"]["sheetId"]
            current = existing["properties"]["gridProperties"]
            height = max(current["rowCount"], need)
            body.append({"updateSheetProperties": {"properties": {
                "sheetId": sheet_id, "gridProperties": {"rowCount": height, "frozenRowCount": HEADER + 1,
                                                        "columnCount": max(current["columnCount"], width)}},
                "fields": "gridProperties(rowCount,columnCount,frozenRowCount)"}})
            for index in reversed(range(len(existing.get("conditionalFormats", [])))):
                body.append({"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": index}})
            if existing.get("basicFilter"):
                body.append({"clearBasicFilter": {"sheetId": sheet_id}})
        markers = {item.get("metadataKey") for item in (existing or {}).get("developerMetadata", [])}
        migrated = SCHEMA_MARKER in markers
        source = columns if migrated else OLD_ACTION if title == "Action Sheet" else OLD_DETAILS
        if not migrated and V2_SCHEMA_MARKER in markers:
            source = V2_ACTION if title == "Action Sheet" else V2_DETAILS
        names = {"Available Quantity": "Profitable Stock"} if title == "Action Sheet" else {}
        index_map = {index: columns.index(names.get(name, name)) for index, name in enumerate(source)
                     if names.get(name, name) in columns}
        if not migrated:
            body.append({"createDeveloperMetadata": {"developerMetadata": {
                "metadataKey": SCHEMA_MARKER, "metadataValue": title, "location": {"sheetId": sheet_id},
                "visibility": "DOCUMENT"}}})
            if existing is not None:
                for i in range(HEADER):
                    body.extend([{"unmergeCells": {"range": gr(sheet_id, i, i + 1, 0, len(source))}},
                                 {"mergeCells": {"range": gr(sheet_id, i, i + 1, 0, width), "mergeType": "MERGE_ALL"}}])
        # Entries outside the supplied rows are cleared for the fields in the mask.
        body.append({"updateCells": {"range": gr(sheet_id, 0, height, 0, width),
                                     "rows": [{"values": line} for line in rows],
                                     "fields": "userEnteredValue,userEnteredFormat,note"}})
        body.append({"repeatCell": {"range": gr(sheet_id, HEADER, HEADER + 1, 0, width),
                                    "cell": {"userEnteredFormat": {"backgroundColor": GRAY,
                                                                  "textFormat": {"bold": True},
                                                                  "wrapStrategy": "WRAP"}},
                                    "fields": "userEnteredFormat"}})
        body.append({"repeatCell": {"range": gr(sheet_id, 0, 1, 0, width),
                                    "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                                    "fields": "userEnteredFormat.textFormat"}})
        for i, pixels in enumerate(sizes):
            body.append({"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
                "properties": {"pixelSize": pixels}, "fields": "pixelSize"}})
        body.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": HEADER, "endIndex": HEADER + 1},
            "properties": {"pixelSize": 36}, "fields": "pixelSize"}})
        target = gr(sheet_id, HEADER, need, 0, width)
        body.append({"setBasicFilter": {"filter": retain_filter((existing or {}).get("basicFilter", {}), target, index_map)}})
        for view in (existing or {}).get("filterViews", []):
            area = view.get("range", {})
            if (view.get("tableId") or view.get("namedRangeId") or area.get("startRowIndex", 0) != HEADER
                    or area.get("startColumnIndex", 0) != 0 or area.get("endColumnIndex", len(source)) != len(source)):
                continue
            settings = retain_filter(view, {**target, "endRowIndex": height}, index_map)
            body.append({"updateFilterView": {"filter": dict(settings, filterViewId=view["filterViewId"]),
                                             "fields": "range,criteria,filterSpecs,sortSpecs"}})
        status_index = columns.index("Commission")
        freshness_index = columns.index("Time Since Last Update")
        column = column_letter(status_index)
        freshness_column = column_letter(freshness_index)
        first_row = HEADER + 2
        available = (f'=AND(REGEXMATCH(${column}{first_row},"^(STANDARD|PROMO ENHANCED|PROMO ONLY)"),'
                     f'ISERROR(SEARCH(" · refresh ",${column}{first_row})),'
                     f'LEFT(${freshness_column}{first_row},5)<>"Stale")')
        body.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [gr(sheet_id, HEADER + 1, need, 0, width)],
            "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": available}]},
                            "format": {"backgroundColor": AVAILABLE}},
        }}})
        for text, color in (("NO LONGER PROFITABLE", RED), ("PROMO ONLY", ORANGE)):
            if title != "Action Sheet" and color == RED:
                continue
            formula = f'=LEFT(${column}{HEADER+2},{len(text)})="{text}"'
            body.append({"addConditionalFormatRule": {"index": 0, "rule": {
                "ranges": [gr(sheet_id, HEADER + 1, need, 0, width) if color == RED else
                           gr(sheet_id, HEADER + 1, need, status_index, status_index + 1)],
                "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]},
                                "format": {"backgroundColor": color}},
            }}})
        body.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [gr(sheet_id, HEADER + 1, need, 0, 1), gr(sheet_id, HEADER + 1, need, freshness_index, freshness_index + 1)],
            "booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                         "values": [{"userEnteredValue": f'=LEFT(${freshness_column}{HEADER+2},5)="Stale"'}]},
                            "format": {"backgroundColor": STALE}},
        }}})
        ratio = columns.index("30d/7d Sales Ratio")
        ratio_ref = f"${column_letter(ratio)}{first_row}"
        body.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [gr(sheet_id, HEADER + 1, need, ratio, ratio + 1)],
            "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [
                {"userEnteredValue": f"=AND(ISNUMBER({ratio_ref}),{ratio_ref}>=5)"}]},
                "format": {"backgroundColor": RATIO_YELLOW}},
        }}})
    if len(grid) == 1 and grid[0]["properties"]["title"] == SETUP_TAB and grid[0]["properties"]["sheetId"] == 0:
        body.append({"deleteSheet": {"sheetId": 0}})
    return body


def publication_requests(report, sheet_data, grid):
    managed = managed_tabs(grid)
    if report["status"] != "FAILED" or not TABS.keys() <= managed.keys():
        return batch(sheet_data, grid)
    banner = (f"LATEST SCAN FAILED • {report['finished_at']} • {report['message']} • "
              "Last verified values stay visible with their original freshness cutoff.")
    return [{"updateCells": {
        "start": {"sheetId": managed[title]["properties"]["sheetId"], "rowIndex": 0, "columnIndex": 0},
        "rows": [{"values": [cell(banner)]}], "fields": "userEnteredValue",
    }} for title in TABS]


class SheetsPublisher:
    def __init__(self, spreadsheet_id, session=None):
        if re.fullmatch(r"[A-Za-z0-9_-]{15,150}", spreadsheet_id) is None:
            raise ValueError("Provide the Google spreadsheet ID from its URL")
        self.session = session if session is not None else authorized_session()
        self.api = SHEETS_API + "/" + quote(spreadsheet_id, safe="")
        self.url = "https://docs.google.com/spreadsheets/d/" + spreadsheet_id + "/edit"

    @staticmethod
    def create(session):
        response = session.post(SHEETS_API, json={"properties": {"title": WORKBOOK_TITLE},
                                "sheets": [{"properties": {"sheetId": 0, "title": SETUP_TAB}}]},
                                timeout=25, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f"Google spreadsheet creation failed (HTTP {response.status_code})")
        workbook_id = response.json().get("spreadsheetId", "")
        if not isinstance(workbook_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{15,150}", workbook_id) is None:
            raise ValueError("Google did not return a valid spreadsheet ID")
        return workbook_id

    def metadata(self):
        response = self.session.get(self.api, params={"fields": METADATA}, timeout=20, allow_redirects=False)
        if response.status_code != 200:
            raise GooglePublicationError.response("metadata_read", response)
        return response.json()

    def publish(self, report, active, lost, *, attempts=4):
        sheet_data = content(report, active, lost)
        for attempt in range(attempts):
            response = self.session.get(self.api, params={"fields": METADATA},
                timeout=20, allow_redirects=False)
            operation = "metadata_read"
            if response.status_code == 200:
                requests = publication_requests(report, sheet_data, response.json().get("sheets", []))
                response = self.session.post(self.api + ":batchUpdate", json={"requests": requests},
                                             timeout=45, allow_redirects=False)
                operation = "batch_write"
                if response.status_code == 200:
                    return self.url
            delay = v.retry_delay(response.status_code, response.headers.get("Retry-After"), attempt)
            if delay is None or attempt == attempts - 1:
                raise GooglePublicationError.response(operation, response)
            # Re-read metadata after a write response that might follow a committed update.
            time.sleep(delay)

    def verify(self):
        """Read back the structure and a bounded sample of rendered cells from Google."""
        meta = self.metadata()
        managed = managed_tabs(meta.get("sheets", []))
        if not TABS.keys() <= managed.keys():
            raise ValueError("Google Sheets is missing one or both scanner-managed tabs")
        fields = "sheets(properties(title),data(startRow,rowData(values(formattedValue,effectiveValue,userEnteredValue,hyperlink,userEnteredFormat,note))))"
        ranges = [f"'{title}'!A1:{column_letter(len(columns)-1)}12" for title, (columns, _) in TABS.items()]
        response = self.session.get(self.api, params={"fields": fields, "ranges": ranges, "includeGridData": "true"},
                                    timeout=20, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f"Google Sheets read-back failed (HTTP {response.status_code})")
        result = {"title": meta.get("properties", {}).get("title"), "tabs": {}}
        for tab in response.json().get("sheets", []):
            title = tab["properties"]["title"]
            if title not in TABS:
                continue
            rows = (tab.get("data") or [{}])[0].get("rowData", [])
            cells = [row.get("values", []) for row in rows]
            if len(cells) <= HEADER or [c.get("formattedValue") for c in cells[HEADER]] != TABS[title][0]:
                raise ValueError(f"Google Sheets header read-back failed for {title}")
            header = cells[HEADER][0].get("userEnteredFormat", {})
            if not header.get("textFormat", {}).get("bold") or not managed[title].get("basicFilter"):
                raise ValueError(f"Google Sheets formatting read-back failed for {title}")
            if any("errorValue" in c.get("effectiveValue", {}) for row in cells for c in row):
                raise ValueError(f"Google Sheets reported a formula error in {title}")
            sample_rows = [row for row in cells[HEADER + 1:] if row and row[0].get("formattedValue")]
            rules = managed[title].get("conditionalFormats", [])
            cost_col = 3 if title == "Action Sheet" else 7
            proceeds_col = 7 if title == "Action Sheet" else 14
            urls = [row[0].get("hyperlink") or row[0].get("userEnteredFormat", {}).get("textFormat", {})
                    .get("link", {}).get("uri", "") for row in sample_rows]
            red_rule = any("NO LONGER PROFITABLE" in str(rule.get("booleanRule", {}).get("condition", {}))
                           for rule in rules)
            freshness = TABS[title][0].index("Time Since Last Update")
            result["tabs"][title] = {
                "headers": len(TABS[title][0]), "frozen_rows": managed[title]["properties"]["gridProperties"].get("frozenRowCount", 0),
                "promotion": cells[2][0].get("formattedValue", ""), "visible_sample_rows": len(sample_rows),
                "stale_sample_rows": sum(row[freshness].get("formattedValue", "").startswith("Stale") for row in sample_rows if len(row) > freshness),
                "product_links": sum(url.startswith("https://www.g2a.com/") for url in urls),
                "currency_sample_rows": sum(len(row) > cost_col and row[cost_col].get("userEnteredFormat", {})
                                            .get("numberFormat", {}).get("type") == "CURRENCY" for row in sample_rows),
                "pricing_note_samples": sum(len(row) > proceeds_col and bool(row[proceeds_col].get("note"))
                                            for row in sample_rows),
                "conditional_rules": len(rules), "nonpositive_rule": red_rule,
            }
        if result["tabs"].keys() != TABS.keys():
            raise ValueError("Google Sheets read-back did not return both tabs")
        return result

    def read_receipt(self, operation="receipt_read"):
        response = self.session.get(
            self.api + "/values:batchGet", params={"ranges": [f"'{title}'!A2" for title in TABS]},
            timeout=20, allow_redirects=False,
        )
        if response.status_code != 200:
            raise GooglePublicationError.response(operation, response)
        values = response.json().get("valueRanges", [])
        observed = {}
        for item in values:
            name, _, selection = item.get("range", "").rpartition("!")
            rows = item.get("values")
            if selection != "A2" or name.strip("'") not in TABS:
                raise GooglePublicationError(operation, "incomplete_receipt")
            observed[name.strip("'")] = rows[0][0] if rows and rows[0] else ""
        if len(values) != len(TABS) or observed.keys() != TABS.keys():
            raise GooglePublicationError(operation, "incomplete_receipt")
        markers = [re.match(r"^Scanner run ([a-zA-Z0-9_-]+) • ", str(value)) for value in observed.values()]
        if not any(markers):
            return None
        if not all(markers) or len({marker[1] for marker in markers}) != 1:
            raise GooglePublicationError(operation, "mismatched_tabs")
        return markers[0][1]

    def verify_receipt(self, receipt):
        if self.read_receipt("receipt_verify") != receipt:
            raise GooglePublicationError("receipt_verify", "snapshot_unverified")


def publication_marker(receipt):
    return f"Scanner run {receipt}"
