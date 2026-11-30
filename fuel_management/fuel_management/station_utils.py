import re
import frappe


def get_default_company():
    """Return the site's default Company dynamically (never hardcoded)."""
    company = (
        frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )
    if company:
        return company
    first = frappe.db.get_value("Company", {}, "name", order_by="creation asc")
    return first or ""


def get_company_abbr(company=None):
    """Return the Company abbreviation dynamically."""
    company = company or get_default_company()
    if not company:
        return ""
    return frappe.db.get_value("Company", company, "abbr") or ""


def strip_company_abbr(name, company=None):
    """Strip trailing ' - <ABBR>' from an Account/Warehouse/Cost Center name."""
    if not name:
        return ""
    abbr = get_company_abbr(company)
    if abbr and name.endswith(f" - {abbr}"):
        return name[: -(len(abbr) + 3)]
    return re.sub(r"\s*-\s*[A-Z0-9]{2,6}$", "", name)


def get_active_stations():
    """Return all Fuel Station records (ordered by creation)."""
    return frappe.get_all(
        "Fuel Station",
        fields=[
            "name",
            "station_name",
            "status",
            "cost_center",
            "default_store_warehouse",
            "default_forecourt_warehouse",
            "default_selling_price_list",
            "shift_control_account",
            "cash_account",
            "fuel_sales_account",
            "dry_stock_sales_account",
            "greasing_sales_account",
            "shortfall_account",
            "overage_account",
            "top_up_holding_account",
            "vat_control_account",
            "discount_account",
        ],
        order_by="creation asc",
    )


def get_default_station():
    """Return user's default Fuel Station or first active Fuel Station."""
    st = (
        frappe.defaults.get_user_default("Fuel Station")
        or frappe.defaults.get_user_default("station")
    )
    if st and frappe.db.exists("Fuel Station", st):
        return st
    first = frappe.db.get_value(
        "Fuel Station", {"status": "Active"}, "name", order_by="creation asc"
    )
    if first:
        return first
    return frappe.db.get_value("Fuel Station", {}, "name", order_by="creation asc") or ""


def get_station_warehouses(station_name):
    """Return non-empty [store_warehouse, forecourt_warehouse] for a station."""
    if not station_name:
        return []
    row = frappe.db.get_value(
        "Fuel Station",
        station_name,
        ["default_store_warehouse", "default_forecourt_warehouse"],
        as_dict=True,
    )
    if not row:
        return []
    return [w for w in (row.default_store_warehouse, row.default_forecourt_warehouse) if w]


def build_station_matcher(stations=None):
    """
    Build a fast, white-label station attribution matcher from all Fuel Station records.
    Matches exact linked accounts, cost centers, warehouses, and station names
    (longest/most-specific name first so e.g. 'RUBIS LITEIN' matches before 'RUBIS').
    """
    if stations is None:
        stations = get_active_stations()

    account_map = {}
    cc_map = {}
    wh_map = {}
    name_tokens = []

    acc_fields = (
        "shift_control_account",
        "cash_account",
        "fuel_sales_account",
        "dry_stock_sales_account",
        "greasing_sales_account",
        "shortfall_account",
        "overage_account",
        "top_up_holding_account",
        "vat_control_account",
        "discount_account",
    )

    for st in stations:
        st_name = st.get("name") or st.get("station_name")
        if not st_name:
            continue
        if st.get("cost_center"):
            cc_map[st["cost_center"].upper()] = st_name
        for wf in ("default_store_warehouse", "default_forecourt_warehouse"):
            if st.get(wf):
                wh_map[st[wf].upper()] = st_name
        for af in acc_fields:
            if st.get(af):
                account_map[st[af].upper()] = st_name

        # Full station name token (highest priority, sorted longest first)
        name_tokens.append((st_name.upper(), st_name))

        # Also add distinctive trailing words (e.g., "LITEIN", "GALANA", "POA PLACE")
        # only if unique across stations
    word_owners = {}
    for st in stations:
        st_name = st.get("name") or st.get("station_name") or ""
        words = [w for w in re.split(r"[\s\-_/()]+", st_name.upper()) if len(w) >= 3]
        for w in set(words):
            word_owners.setdefault(w, set()).add(st_name)

    for word, owners in word_owners.items():
        if len(owners) == 1:
            owner = next(iter(owners))
            name_tokens.append((word, owner))

    # Deduplicate and sort longest token first so specific names always win
    seen_toks = set()
    ordered_tokens = []
    for tok, st_name in sorted(name_tokens, key=lambda x: len(x[0]), reverse=True):
        if tok not in seen_toks:
            seen_toks.add(tok)
            ordered_tokens.append((tok, st_name))

    # Also map M-Pesa Till default/bank accounts & Station Card Type accounts
    for t in frappe.get_all("M-Pesa Till", fields=["station", "default_account", "bank_account"]):
        if t.station:
            if t.default_account:
                account_map.setdefault(t.default_account.upper(), t.station)
            if t.bank_account:
                account_map.setdefault(t.bank_account.upper(), t.station)

    for sc in frappe.get_all("Station Card Type", fields=["station", "default_account", "is_multi_station"]):
        if sc.station and not sc.is_multi_station and sc.default_account:
            account_map.setdefault(sc.default_account.upper(), sc.station)

    if frappe.db.exists("DocType", "Station Card Account"):
        for sca in frappe.get_all("Station Card Account", fields=["station", "account"]):
            if sca.station and sca.account:
                account_map.setdefault(sca.account.upper(), sca.station)

    if frappe.db.has_column("Mode of Payment", "custom_fuel_station"):
        mops = frappe.db.sql(
            """
            SELECT m.custom_fuel_station as station, mpa.default_account as account
            FROM `tabMode of Payment` m
            JOIN `tabMode of Payment Account` mpa ON mpa.parent = m.name
            WHERE IFNULL(m.custom_fuel_station, '') != ''
              AND IFNULL(mpa.default_account, '') != ''
            """,
            as_dict=True,
        )
        for m in mops:
            account_map.setdefault(m.account.upper(), m.station)

    def match_text(txt):
        u = (txt or "").upper().strip()
        if not u:
            return None
        if u in account_map:
            return account_map[u]
        if u in cc_map:
            return cc_map[u]
        if u in wh_map:
            return wh_map[u]
        for tok, st_name in ordered_tokens:
            if tok in u:
                return st_name
        return None

    return {
        "stations": [st["name"] for st in stations],
        "account_map": account_map,
        "cc_map": cc_map,
        "wh_map": wh_map,
        "match_text": match_text,
    }
