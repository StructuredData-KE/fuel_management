import frappe
from frappe.utils import cint, flt


def _is_fuel_item(item_code):
    """Return True if item_code is a bulk fuel product (excluded from inventory negative-stock block)."""
    if not item_code:
        return False

    item_info = frappe.db.get_value(
        "Item",
        item_code,
        ["item_group", "is_fuel"],
        as_dict=True,
    )
    if not item_info:
        return False

    if cint(item_info.get("is_fuel")):
        return True

    group_upper = (item_info.get("item_group") or "").strip().upper()
    if group_upper in ("FUEL", "FUELS"):
        return True

    if frappe.db.exists("Fuel Tank", {"fuel_product": item_code}):
        return True

    return False


def _get_item_display(item_code):
    item_name = frappe.db.get_value("Item", item_code, "item_name") or item_code
    if item_name and item_name != item_code:
        return f"{item_code} ({item_name})"
    return item_code


def _find_negative_eod_sle(item_code, warehouse, posting_date):
    """
    Return the first date (>= posting_date) where the end-of-day balance for
    (item_code, warehouse) drops below zero.

    Uses end-of-day balance rather than intraday timestamps so that same-day
    Stock Take adjustments (posted at 23:59:59) or same-day receipts don't
    falsely block valid transfers/sales earlier in the same day.
    """
    rows = frappe.db.sql(
        """
        SELECT t.posting_date, t.qty_after_transaction
        FROM (
            SELECT posting_date,
                   qty_after_transaction,
                   ROW_NUMBER() OVER (
                       PARTITION BY posting_date
                       ORDER BY posting_time DESC, creation DESC
                   ) AS rn
            FROM `tabStock Ledger Entry`
            WHERE item_code = %s
              AND warehouse = %s
              AND is_cancelled = 0
              AND posting_date >= %s
        ) t
        WHERE t.rn = 1
          AND t.qty_after_transaction < -0.0001
        ORDER BY t.posting_date ASC
        LIMIT 1
        """,
        (item_code, warehouse, posting_date),
        as_dict=True,
    )
    return rows[0] if rows else None


def validate_no_negative_inventory_stock(doc, method=None):
    """
    Block any stock transaction (submit or cancel) that causes a non-fuel
    inventory item to have negative stock in any warehouse.
    """
    if getattr(frappe.flags, "ignore_negative_stock_validation", False):
        return

    if doc.doctype in ("Sales Invoice", "Purchase Invoice") and not cint(doc.get("update_stock")):
        return

    is_cancel = method == "on_cancel"

    if is_cancel:
        sles = frappe.db.sql(
            """
            SELECT item_code, warehouse, actual_qty, qty_after_transaction, posting_date, posting_time
            FROM `tabStock Ledger Entry`
            WHERE voucher_type = %s
              AND voucher_no = %s
            """,
            (doc.doctype, doc.name),
            as_dict=True,
        )
    else:
        sles = frappe.db.sql(
            """
            SELECT item_code, warehouse, actual_qty, qty_after_transaction, posting_date, posting_time
            FROM `tabStock Ledger Entry`
            WHERE voucher_type = %s
              AND voucher_no = %s
              AND is_cancelled = 0
            """,
            (doc.doctype, doc.name),
            as_dict=True,
        )

    if not sles:
        return

    # Aggregate earliest (posting_date, posting_time) per (item_code, warehouse)
    # Only check pairs where this action reduces stock (or Stock Reconciliation).
    pairs_to_check = {}
    for sle in sles:
        actual_qty = flt(sle.actual_qty)
        if is_cancel:
            # Cancelling a positive receipt/transfer removes stock; cancelling an issue adds stock back.
            reduces_stock = actual_qty > 0 or doc.doctype == "Stock Reconciliation"
        else:
            reduces_stock = actual_qty < 0 or (
                doc.doctype == "Stock Reconciliation" and flt(sle.qty_after_transaction) < -0.0001
            )

        if not reduces_stock:
            continue

        key = (sle.item_code, sle.warehouse)
        ts = (sle.posting_date, sle.posting_time)
        if key not in pairs_to_check or ts < pairs_to_check[key]:
            pairs_to_check[key] = ts

    if not pairs_to_check:
        return

    violations = []
    for (item_code, warehouse), (posting_date, _posting_time) in pairs_to_check.items():
        if _is_fuel_item(item_code):
            continue

        neg_sle = _find_negative_eod_sle(item_code, warehouse, posting_date)
        if neg_sle:
            violations.append(
                {
                    "item_code": item_code,
                    "warehouse": warehouse,
                    "qty_after": flt(neg_sle.qty_after_transaction),
                    "posting_date": neg_sle.posting_date,
                }
            )
        else:
            bin_qty = flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"))
            if bin_qty < -0.0001:
                violations.append(
                    {
                        "item_code": item_code,
                        "warehouse": warehouse,
                        "qty_after": bin_qty,
                        "posting_date": posting_date,
                    }
                )

    if not violations:
        return

    lines = []
    for v in violations:
        item_label = _get_item_display(v["item_code"])
        lines.append(
            f"<li><b>{frappe.utils.escape_html(item_label)}</b> in "
            f"<b>{frappe.utils.escape_html(v['warehouse'])}</b> "
            f"would drop to <b>{v['qty_after']:.2f}</b> on {v['posting_date']}</li>"
        )

    action_text = "Cancelling this document" if is_cancel else "This transaction"
    frappe.throw(
        f"{action_text} is blocked because inventory items cannot have negative stock in any warehouse:"
        f"<ul style='margin-top:8px; padding-left:18px;'>{''.join(lines)}</ul>"
        f"<p style='margin-top:8px;'>Please post a Stock Transfer, Purchase Receipt, or Stock Correction first so sufficient stock is available.</p>",
        title="Negative Stock Not Allowed",
    )
