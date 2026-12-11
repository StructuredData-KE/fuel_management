import json
import frappe
from frappe.utils import flt, now_datetime, nowdate, formatdate, escape_html


def ensure_fuel_delivery_schema():
    """Ensure the Fuel Delivery Analysis DocType exists in Frappe."""
    if frappe.db.exists("DocType", "Fuel Delivery Analysis"):
        return

    dt = frappe.get_doc(
        {
            "doctype": "DocType",
            "name": "Fuel Delivery Analysis",
            "module": "Fuel Management",
            "custom": 1,
            "autoname": "format:FDA-{YYYY}-{#####}",
            "track_changes": 1,
            "fields": [
                {"fieldname": "station", "label": "Fuel Station", "fieldtype": "Link", "options": "Fuel Station", "reqd": 1, "in_list_view": 1},
                {"fieldname": "shift", "label": "Shift", "fieldtype": "Link", "options": "Shift"},
                {"fieldname": "delivery_date", "label": "Delivery Date", "fieldtype": "Date", "reqd": 1, "in_list_view": 1},
                {"fieldname": "offload_start_time", "label": "Offload Start Time", "fieldtype": "Data"},
                {"fieldname": "offload_end_time", "label": "Offload End Time", "fieldtype": "Data"},
                {"fieldname": "supplier", "label": "Supplier", "fieldtype": "Data", "in_list_view": 1},
                {"fieldname": "delivery_note_no", "label": "Delivery Note / Invoice No", "fieldtype": "Data", "in_list_view": 1},
                {"fieldname": "truck_reg", "label": "Tanker Registration", "fieldtype": "Data"},
                {"fieldname": "driver_name", "label": "Driver Name", "fieldtype": "Data"},
                {"fieldname": "total_ordered_litres", "label": "Total Ordered (L)", "fieldtype": "Float", "in_list_view": 1},
                {"fieldname": "total_dip_gain_litres", "label": "Total Dip Gain (L)", "fieldtype": "Float"},
                {"fieldname": "total_sales_during_offload", "label": "Sales During Offload (L)", "fieldtype": "Float"},
                {"fieldname": "total_actual_received", "label": "Total Actual Received (L)", "fieldtype": "Float", "in_list_view": 1},
                {"fieldname": "total_variance_litres", "label": "Total Variance (L)", "fieldtype": "Float", "in_list_view": 1},
                {"fieldname": "overall_variance_pct", "label": "Variance (%)", "fieldtype": "Float"},
                {"fieldname": "variance_status", "label": "Variance Status", "fieldtype": "Data", "in_list_view": 1},
                {"fieldname": "email_sent", "label": "Email Sent", "fieldtype": "Check", "default": "0"},
                {"fieldname": "email_sent_to", "label": "Email Sent To", "fieldtype": "Data"},
                {"fieldname": "email_sent_at", "label": "Email Sent At", "fieldtype": "Datetime"},
                {"fieldname": "remarks", "label": "Remarks / Observations", "fieldtype": "Small Text"},
                {"fieldname": "tanks_json", "label": "Tanks & Meters JSON", "fieldtype": "Long Text"},
            ],
            "permissions": [
                {"role": "System Manager", "read": 1, "write": 1, "create": 1, "delete": 1},
                {"role": "Fuel Manager", "read": 1, "write": 1, "create": 1, "delete": 1},
                {"role": "Fleet Manager", "read": 1, "write": 1, "create": 1},
            ],
        }
    )
    dt.flags.ignore_permissions = True
    dt.insert(ignore_permissions=True)
    frappe.db.commit()


def _classify_variance(variance_litres, ordered_litres):
    if ordered_litres <= 0:
        return "Normal"
    pct = (variance_litres / ordered_litres) * 100.0
    if pct < -1.0:
        return "Shortage Alert"
    if pct < -0.5:
        return "Watchlist"
    if pct > 1.0:
        return "Overage"
    return "Normal"


@frappe.whitelist()
def get_delivery_analysis_setup(station=None):
    """Return active tanks, their connected pump nozzles, suppliers, and director email for the station."""
    ensure_fuel_delivery_schema()

    if not station:
        station = frappe.defaults.get_user_default("station")

    tank_filters = {}
    if station and frappe.db.has_column("Fuel Tank", "station"):
        tank_filters["station"] = station

    tank_fields = ["name", "fuel_product"]
    for opt_f in ("tank_name", "capacity", "station"):
        if frappe.db.has_column("Fuel Tank", opt_f):
            tank_fields.append(opt_f)

    tanks = frappe.get_all("Fuel Tank", filters=tank_filters, fields=tank_fields, order_by="name asc", limit_page_length=0)

    nozzle_fields = ["name", "fuel_tank"]
    for opt_f in ("nozzle_name", "pump_group", "last_electronic_reading"):
        if frappe.db.has_column("Pump Nozzle", opt_f):
            nozzle_fields.append(opt_f)

    tank_names = [t.name for t in tanks]
    nozzles_by_tank = {}
    if tank_names:
        nozzles = frappe.get_all(
            "Pump Nozzle",
            filters={"fuel_tank": ["in", tank_names]},
            fields=nozzle_fields,
            order_by="name asc",
            limit_page_length=0,
        )
        for n in nozzles:
            nozzles_by_tank.setdefault(n.fuel_tank, []).append(
                {
                    "nozzle": n.name,
                    "label": n.get("nozzle_name") or n.name,
                    "last_reading": flt(n.get("last_electronic_reading") or 0),
                }
            )

    tank_list = []
    for t in tanks:
        tank_list.append(
            {
                "tank": t.name,
                "tank_name": t.get("tank_name") or t.name,
                "fuel_product": t.get("fuel_product") or "",
                "capacity": flt(t.get("capacity") or 0),
                "nozzles": nozzles_by_tank.get(t.name, []),
            }
        )

    suppliers = frappe.get_all("Supplier", filters={"disabled": 0}, pluck="name", order_by="name asc", limit_page_length=0)
    owner_email = ""
    if station and frappe.db.has_column("Fuel Station", "owner_email"):
        owner_email = frappe.db.get_value("Fuel Station", station, "owner_email") or ""

    return {
        "station": station or "",
        "tanks": tank_list,
        "suppliers": suppliers,
        "owner_email": owner_email,
    }


@frappe.whitelist()
def save_fuel_delivery_analysis(payload):
    """Save a Fuel Delivery Analysis record with server-verified dip & meter variance calculations."""
    ensure_fuel_delivery_schema()

    if isinstance(payload, str):
        payload = json.loads(payload)

    station = (payload.get("station") or "").strip()
    if not station:
        frappe.throw("Fuel Station is required.")

    delivery_date = payload.get("delivery_date") or nowdate()
    tanks_in = payload.get("tanks") or []
    if not tanks_in:
        frappe.throw("Please select at least one tank and enter dip readings.")

    cleaned_tanks = []
    tot_ordered = 0.0
    tot_dip_gain = 0.0
    tot_sales_offload = 0.0
    tot_actual = 0.0

    for t in tanks_in:
        ordered = flt(t.get("ordered_litres") or 0)
        dip_before = flt(t.get("dip_before") or 0)
        dip_after = flt(t.get("dip_after") or 0)
        if ordered <= 0 and dip_before <= 0 and dip_after <= 0:
            continue

        dip_gain = round(dip_after - dip_before, 2)

        cleaned_nozzles = []
        tank_sales = 0.0
        for nz in (t.get("nozzles") or []):
            m_before = flt(nz.get("meter_before") or 0)
            m_after = flt(nz.get("meter_after") or 0)
            dispensed = round(max(0.0, m_after - m_before), 2) if (m_after > 0 or m_before > 0) else 0.0
            if m_after > 0 and m_before > 0 and m_after < m_before:
                frappe.throw(f"Meter After ({m_after}) cannot be less than Meter Before ({m_before}) for nozzle {nz.get('nozzle')}.")
            tank_sales += dispensed
            cleaned_nozzles.append(
                {
                    "nozzle": nz.get("nozzle") or "",
                    "label": nz.get("label") or nz.get("nozzle") or "",
                    "meter_before": round(m_before, 2),
                    "meter_after": round(m_after, 2),
                    "dispensed": dispensed,
                }
            )

        tank_sales = round(tank_sales, 2)
        actual_received = round(dip_gain + tank_sales, 2)
        variance_l = round(actual_received - ordered, 2)
        variance_pct = round((variance_l / ordered) * 100.0, 2) if ordered > 0 else 0.0
        t_status = _classify_variance(variance_l, ordered)

        cleaned_tanks.append(
            {
                "tank": t.get("tank") or "",
                "tank_name": t.get("tank_name") or t.get("tank") or "",
                "fuel_product": t.get("fuel_product") or "",
                "ordered_litres": round(ordered, 2),
                "dip_before": round(dip_before, 2),
                "dip_after": round(dip_after, 2),
                "dip_gain": dip_gain,
                "sales_during_offload": tank_sales,
                "actual_received": actual_received,
                "variance_litres": variance_l,
                "variance_pct": variance_pct,
                "status": t_status,
                "nozzles": cleaned_nozzles,
            }
        )

        tot_ordered += ordered
        tot_dip_gain += dip_gain
        tot_sales_offload += tank_sales
        tot_actual += actual_received

    if not cleaned_tanks:
        frappe.throw("Please enter valid Ordered / Dip readings for at least one tank.")

    tot_ordered = round(tot_ordered, 2)
    tot_dip_gain = round(tot_dip_gain, 2)
    tot_sales_offload = round(tot_sales_offload, 2)
    tot_actual = round(tot_actual, 2)
    tot_var = round(tot_actual - tot_ordered, 2)
    tot_var_pct = round((tot_var / tot_ordered) * 100.0, 2) if tot_ordered > 0 else 0.0
    overall_status = _classify_variance(tot_var, tot_ordered)

    doc_name = (payload.get("name") or "").strip()
    if doc_name and frappe.db.exists("Fuel Delivery Analysis", doc_name):
        doc = frappe.get_doc("Fuel Delivery Analysis", doc_name)
    else:
        doc = frappe.new_doc("Fuel Delivery Analysis")

    doc.station = station
    doc.shift = payload.get("shift") or None
    doc.delivery_date = delivery_date
    doc.offload_start_time = (payload.get("offload_start_time") or "").strip()
    doc.offload_end_time = (payload.get("offload_end_time") or "").strip()
    doc.supplier = (payload.get("supplier") or "").strip()
    doc.delivery_note_no = (payload.get("delivery_note_no") or "").strip()
    doc.truck_reg = (payload.get("truck_reg") or "").strip().upper()
    doc.driver_name = (payload.get("driver_name") or "").strip()
    doc.total_ordered_litres = tot_ordered
    doc.total_dip_gain_litres = tot_dip_gain
    doc.total_sales_during_offload = tot_sales_offload
    doc.total_actual_received = tot_actual
    doc.total_variance_litres = tot_var
    doc.overall_variance_pct = tot_var_pct
    doc.variance_status = overall_status
    doc.remarks = (payload.get("remarks") or "").strip()
    doc.tanks_json = json.dumps(cleaned_tanks)

    doc.flags.ignore_permissions = True
    if doc.is_new():
        doc.insert(ignore_permissions=True)
    else:
        doc.save(ignore_permissions=True)
    frappe.db.commit()

    return {
        "status": "success",
        "name": doc.name,
        "record": _serialize_delivery_doc(doc),
    }


def _serialize_delivery_doc(doc):
    try:
        tanks = json.loads(doc.tanks_json or "[]")
    except Exception:
        tanks = []
    return {
        "name": doc.name,
        "station": doc.station,
        "shift": doc.shift or "",
        "delivery_date": str(doc.delivery_date or ""),
        "offload_start_time": doc.offload_start_time or "",
        "offload_end_time": doc.offload_end_time or "",
        "supplier": doc.supplier or "",
        "delivery_note_no": doc.delivery_note_no or "",
        "truck_reg": doc.truck_reg or "",
        "driver_name": doc.driver_name or "",
        "total_ordered_litres": flt(doc.total_ordered_litres),
        "total_dip_gain_litres": flt(doc.total_dip_gain_litres),
        "total_sales_during_offload": flt(doc.total_sales_during_offload),
        "total_actual_received": flt(doc.total_actual_received),
        "total_variance_litres": flt(doc.total_variance_litres),
        "overall_variance_pct": flt(doc.overall_variance_pct),
        "variance_status": doc.variance_status or "Normal",
        "email_sent": int(doc.email_sent or 0),
        "email_sent_to": doc.email_sent_to or "",
        "email_sent_at": str(doc.email_sent_at or ""),
        "remarks": doc.remarks or "",
        "tanks": tanks,
        "owner": doc.owner,
        "creation": str(doc.creation or ""),
    }


@frappe.whitelist()
def get_fuel_delivery_analyses(station=None, from_date=None, to_date=None):
    """Fetch historical Fuel Delivery Analysis records for the station."""
    ensure_fuel_delivery_schema()

    filters = {}
    if station:
        filters["station"] = station
    if from_date and to_date:
        filters["delivery_date"] = ["between", [from_date, to_date]]
    elif from_date:
        filters["delivery_date"] = [">=", from_date]
    elif to_date:
        filters["delivery_date"] = ["<=", to_date]

    rows = frappe.get_all(
        "Fuel Delivery Analysis",
        filters=filters,
        fields=[
            "name", "station", "shift", "delivery_date", "offload_start_time", "offload_end_time",
            "supplier", "delivery_note_no", "truck_reg", "driver_name",
            "total_ordered_litres", "total_dip_gain_litres", "total_sales_during_offload",
            "total_actual_received", "total_variance_litres", "overall_variance_pct",
            "variance_status", "email_sent", "email_sent_to", "email_sent_at",
            "remarks", "tanks_json", "owner", "creation",
        ],
        order_by="delivery_date desc, creation desc",
        limit_page_length=100,
    )

    out = []
    for r in rows:
        out.append(_serialize_delivery_doc(r))
    return out


@frappe.whitelist()
def delete_fuel_delivery_analysis(name):
    ensure_fuel_delivery_schema()
    if not name or not frappe.db.exists("Fuel Delivery Analysis", name):
        frappe.throw("Fuel Delivery Analysis record not found.")
    frappe.delete_doc("Fuel Delivery Analysis", name, ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": f"Deleted {name}."}


def build_delivery_analysis_email_html(rec):
    """Render a clean executive HTML report for Fuel Delivery Analysis."""
    status = rec.get("variance_status") or "Normal"
    if status == "Shortage Alert":
        badge_bg, badge_fg = "#fee2e2", "#dc2626"
    elif status == "Watchlist":
        badge_bg, badge_fg = "#fef3c7", "#b45309"
    elif status == "Overage":
        badge_bg, badge_fg = "#dbeafe", "#1d4ed8"
    else:
        badge_bg, badge_fg = "#dcfce7", "#047857"

    var_l = flt(rec.get("total_variance_litres"))
    var_sign = "+" if var_l > 0 else ""
    var_color = "#dc2626" if var_l < 0 else ("#047857" if var_l >= 0 else "#0f172a")

    tank_rows_html = ""
    meter_rows_html = ""
    for t in (rec.get("tanks") or []):
        tv = flt(t.get("variance_litres"))
        tv_sign = "+" if tv > 0 else ""
        tv_col = "#dc2626" if tv < 0 else "#047857"
        tank_rows_html += f"""
            <tr>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; font-weight:700; color:#0f172a;">{escape_html(t.get('tank_name') or t.get('tank') or '')}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; color:#334155;">{escape_html(t.get('fuel_product') or '')}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace;">{flt(t.get('ordered_litres')):,.2f}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace;">{flt(t.get('dip_before')):,.2f}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace;">{flt(t.get('dip_after')):,.2f}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace;">{flt(t.get('dip_gain')):,.2f}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace; color:#1d4ed8;">{flt(t.get('sales_during_offload')):,.2f}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace; font-weight:700;">{flt(t.get('actual_received')):,.2f}</td>
                <td style="padding:8px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace; font-weight:800; color:{tv_col};">{tv_sign}{tv:,.2f} ({tv_sign}{flt(t.get('variance_pct')):.2f}%)</td>
            </tr>
        """
        for nz in (t.get("nozzles") or []):
            if flt(nz.get("meter_before")) > 0 or flt(nz.get("meter_after")) > 0:
                meter_rows_html += f"""
                    <tr>
                        <td style="padding:6px 10px; border:1px solid #e2e8f0;">{escape_html(t.get('tank_name') or t.get('tank') or '')}</td>
                        <td style="padding:6px 10px; border:1px solid #e2e8f0; font-weight:600;">{escape_html(nz.get('label') or nz.get('nozzle') or '')}</td>
                        <td style="padding:6px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace;">{flt(nz.get('meter_before')):,.2f}</td>
                        <td style="padding:6px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace;">{flt(nz.get('meter_after')):,.2f}</td>
                        <td style="padding:6px 10px; border:1px solid #e2e8f0; text-align:right; font-family:monospace; font-weight:700; color:#1d4ed8;">{flt(nz.get('dispensed')):,.2f} L</td>
                    </tr>
                """

    meters_section = ""
    if meter_rows_html:
        meters_section = f"""
            <h3 style="margin:20px 0 8px; font-size:14px; color:#0f172a;">Pump Meter Readings During Offload</h3>
            <table style="width:100%; border-collapse:collapse; font-size:12px;">
                <thead>
                    <tr style="background:#f8fafc; color:#475569; text-transform:uppercase; font-size:11px;">
                        <th style="padding:7px 10px; border:1px solid #e2e8f0; text-align:left;">Tank</th>
                        <th style="padding:7px 10px; border:1px solid #e2e8f0; text-align:left;">Nozzle</th>
                        <th style="padding:7px 10px; border:1px solid #e2e8f0; text-align:right;">Meter Before</th>
                        <th style="padding:7px 10px; border:1px solid #e2e8f0; text-align:right;">Meter After</th>
                        <th style="padding:7px 10px; border:1px solid #e2e8f0; text-align:right;">Dispensed (L)</th>
                    </tr>
                </thead>
                <tbody>{meter_rows_html}</tbody>
            </table>
        """

    remarks_html = ""
    if rec.get("remarks"):
        remarks_html = f"""
            <div style="margin-top:16px; padding:10px 14px; background:#f8fafc; border-left:4px solid #2563eb; border-radius:6px; font-size:12.5px; color:#334155;">
                <b>Remarks / Observations:</b> {escape_html(rec.get('remarks'))}
            </div>
        """

    time_window = ""
    if rec.get("offload_start_time") or rec.get("offload_end_time"):
        time_window = f"{rec.get('offload_start_time') or '--'} to {rec.get('offload_end_time') or '--'}"

    return f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; color:#0f172a; max-width:860px; margin:0 auto;">
        <div style="background:#0b162a; color:#ffffff; padding:18px 22px; border-radius:12px 12px 0 0;">
            <div style="font-size:11px; text-transform:uppercase; letter-spacing:0.08em; color:#94a3b8;">Fuel Delivery Variance Report</div>
            <div style="font-size:20px; font-weight:800; margin-top:3px;">{escape_html(rec.get('station') or '')} &mdash; {escape_html(rec.get('name') or '')}</div>
            <div style="font-size:12px; color:#cbd5e1; margin-top:4px;">
                Date: <b>{formatdate(rec.get('delivery_date')) if rec.get('delivery_date') else ''}</b>
                {f' &bull; Offload Window: <b>{escape_html(time_window)}</b>' if time_window else ''}
                &bull; Status: <span style="background:{badge_bg}; color:{badge_fg}; padding:2px 8px; border-radius:999px; font-weight:700;">{escape_html(status)}</span>
            </div>
        </div>
        <div style="border:1px solid #e2e8f0; border-top:none; padding:18px 22px; border-radius:0 0 12px 12px; background:#ffffff;">
            <table style="width:100%; border-collapse:collapse; margin-bottom:16px; font-size:12.5px;">
                <tr>
                    <td style="padding:6px 0; color:#64748b;">Supplier:</td>
                    <td style="padding:6px 0; font-weight:700;">{escape_html(rec.get('supplier') or '--')}</td>
                    <td style="padding:6px 0; color:#64748b;">Delivery Note / Inv #:</td>
                    <td style="padding:6px 0; font-weight:700;">{escape_html(rec.get('delivery_note_no') or '--')}</td>
                </tr>
                <tr>
                    <td style="padding:6px 0; color:#64748b;">Tanker Plate:</td>
                    <td style="padding:6px 0; font-weight:700;">{escape_html(rec.get('truck_reg') or '--')}</td>
                    <td style="padding:6px 0; color:#64748b;">Driver:</td>
                    <td style="padding:6px 0; font-weight:700;">{escape_html(rec.get('driver_name') or '--')}</td>
                </tr>
            </table>

            <table style="width:100%; border-collapse:separate; border-spacing:8px 0; margin:0 -8px 18px;">
                <tr>
                    <td style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:10px 12px; width:25%;">
                        <div style="font-size:10px; text-transform:uppercase; color:#64748b; font-weight:700;">Invoiced / Ordered</div>
                        <div style="font-size:17px; font-weight:800; color:#0f172a; margin-top:2px;">{flt(rec.get('total_ordered_litres')):,.2f} L</div>
                    </td>
                    <td style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:10px 12px; width:25%;">
                        <div style="font-size:10px; text-transform:uppercase; color:#64748b; font-weight:700;">Dip Gain + Offload Sales</div>
                        <div style="font-size:17px; font-weight:800; color:#1d4ed8; margin-top:2px;">{flt(rec.get('total_actual_received')):,.2f} L</div>
                    </td>
                    <td style="background:{badge_bg}; border:1px solid {badge_fg}33; border-radius:8px; padding:10px 12px; width:25%;">
                        <div style="font-size:10px; text-transform:uppercase; color:{badge_fg}; font-weight:700;">Net Variance</div>
                        <div style="font-size:17px; font-weight:800; color:{var_color}; margin-top:2px;">{var_sign}{var_l:,.2f} L</div>
                    </td>
                    <td style="background:{badge_bg}; border:1px solid {badge_fg}33; border-radius:8px; padding:10px 12px; width:25%;">
                        <div style="font-size:10px; text-transform:uppercase; color:{badge_fg}; font-weight:700;">Variance %</div>
                        <div style="font-size:17px; font-weight:800; color:{var_color}; margin-top:2px;">{var_sign}{flt(rec.get('overall_variance_pct')):.2f}%</div>
                    </td>
                </tr>
            </table>

            <h3 style="margin:0 0 8px; font-size:14px; color:#0f172a;">Tank-by-Tank Offload Breakdown</h3>
            <table style="width:100%; border-collapse:collapse; font-size:12px;">
                <thead>
                    <tr style="background:#0f172a; color:#ffffff; text-transform:uppercase; font-size:10.5px;">
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:left;">Tank</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:left;">Product</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Ordered (L)</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Dip Before</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Dip After</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Dip Gain</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Sales Offload</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Actual Recv</th>
                        <th style="padding:8px 10px; border:1px solid #1e293b; text-align:right;">Variance</th>
                    </tr>
                </thead>
                <tbody>{tank_rows_html}</tbody>
            </table>

            {meters_section}
            {remarks_html}
        </div>
    </div>
    """


@frappe.whitelist()
def email_fuel_delivery_analysis(name, recipients=None):
    """Send the Fuel Delivery Analysis report via email to the station Directors."""
    ensure_fuel_delivery_schema()

    if not name or not frappe.db.exists("Fuel Delivery Analysis", name):
        frappe.throw("Fuel Delivery Analysis record not found.")

    doc = frappe.get_doc("Fuel Delivery Analysis", name)
    rec = _serialize_delivery_doc(doc)

    raw_recips = (recipients or "").strip()
    if not raw_recips and doc.station and frappe.db.has_column("Fuel Station", "owner_email"):
        raw_recips = (frappe.db.get_value("Fuel Station", doc.station, "owner_email") or "").strip()

    if not raw_recips:
        frappe.throw(f"No Director/Owner email configured for {doc.station}. Please enter recipient email(s).")

    recip_list = [e.strip() for e in raw_recips.replace(";", ",").split(",") if e.strip()]
    if not recip_list:
        frappe.throw("Please provide at least one valid recipient email address.")

    var_l = flt(rec.get("total_variance_litres"))
    var_sign = "+" if var_l > 0 else ""
    subject = (
        f"Fuel Delivery Analysis [{rec.get('variance_status')}] - {doc.station} "
        f"({formatdate(doc.delivery_date)}) | Var: {var_sign}{var_l:,.1f} L ({var_sign}{flt(rec.get('overall_variance_pct')):.2f}%)"
    )
    html_body = build_delivery_analysis_email_html(rec)

    frappe.sendmail(
        recipients=recip_list,
        subject=subject,
        message=html_body,
        now=True,
    )

    doc.db_set("email_sent", 1)
    doc.db_set("email_sent_to", ", ".join(recip_list))
    doc.db_set("email_sent_at", now_datetime())
    frappe.db.commit()

    return {
        "status": "success",
        "message": f"Fuel Delivery Analysis report emailed to {', '.join(recip_list)}",
        "recipients": recip_list,
    }
