import frappe
from frappe import _
from frappe.utils import flt, cint, today, getdate, nowdate

@frappe.whitelist()
def get_csa_reconciliation_data(shift_id, csa_id):
    if not shift_id or not csa_id:
        frappe.throw(_("Shift ID and CSA ID are required"))
        
    data = {
        "meter_sales": 0.0,
        "meter_sales_breakdown": [],
        "inventory_sales": 0.0,
        "greasing_sales": 0.0,
        "customer_payments": 0.0,
        "mpesa": 0.0,
        "invoices": 0.0,
        "cards": 0.0,
        "expenses": 0.0,
        "rtt_deductions": 0.0,
        "discounts": 0.0,
        "discounts_breakdown": []
    }
    
    # 1. Meter Sales
    # Find Pump Groups assigned to this CSA in the current Shift
    assigned_groups = frappe.get_all(
        "Shift Assigned CSA",
        filters={"parent": shift_id, "parenttype": "Shift", "csa": csa_id},
        pluck="pump_group"
    )
    
    if assigned_groups:
        # Find all Nozzles belonging to these Pump Groups
        nozzles = frappe.get_all(
            "Pump Nozzle",
            filters={"pump_group": ["in", assigned_groups]},
            fields=["name", "fuel_tank", "pump_group"]
        )
        
        nozzle_tanks = {n.name: n.fuel_tank for n in nozzles}
        nozzle_groups = {n.name: n.pump_group for n in nozzles}
        nozzle_names = list(nozzle_tanks.keys())
        
        if nozzle_names:
            # Find Meter Readings for these nozzles in this shift
            readings = frappe.get_all(
                "Pump Meter Reading",
                filters={"parent": shift_id, "parenttype": "Shift", "pump_nozzle": ["in", nozzle_names]},
                fields=["pump_nozzle", "sales_quantity_electronic", "sales_quantity_manual"]
            )
            
            shift_info = frappe.db.get_value("Shift", shift_id, ["station", "shift_date"], as_dict=True) or {}
            station = shift_info.get("station")
            shift_date = shift_info.get("shift_date")
            station_pl = frappe.db.get_value("Fuel Station", station, "default_selling_price_list") or "Standard Selling" if station else "Standard Selling"

            # Aggregate Meter Sales and fetch prices
            tank_items = {} # Cache for tank -> item mapping
            item_prices = {} # Cache for item -> standard_rate mapping
            group_totals = {}
            
            for r in readings:
                qty = (r.sales_quantity_electronic or 0.0)
                if qty <= 0: continue
                
                tank = nozzle_tanks.get(r.pump_nozzle)
                if not tank: continue
                
                if tank not in tank_items:
                    tank_items[tank] = frappe.db.get_value("Fuel Tank", tank, "fuel_product")
                    
                item = tank_items[tank]
                if not item: continue
                
                if item not in item_prices:
                    price_rec = frappe.get_all("Item Price", 
                        filters={"item_code": item, "price_list": station_pl, "valid_from": ("<=", shift_date or frappe.utils.today())},
                        fields=["price_list_rate"],
                        order_by="valid_from desc",
                        limit=1
                    )
                    if not price_rec and station_pl != "Standard Selling":
                        price_rec = frappe.get_all("Item Price", 
                            filters={"item_code": item, "price_list": "Standard Selling", "valid_from": ("<=", shift_date or frappe.utils.today())},
                            fields=["price_list_rate"],
                            order_by="valid_from desc",
                            limit=1
                        )
                    price = price_rec[0].price_list_rate if price_rec else 0.0
                    if not price:
                        price = frappe.db.get_value("Item", item, "standard_rate") or 0.0
                    item_prices[item] = flt(price)
                    
                amount = qty * item_prices[item]
                data["meter_sales"] += amount
                
                grp = nozzle_groups.get(r.pump_nozzle, "Unknown")
                if grp not in group_totals:
                    group_totals[grp] = {"amount": 0.0, "petrol_liters": 0.0, "diesel_liters": 0.0}
                
                group_totals[grp]["amount"] += amount
                
                item_upper = (item or "").upper()
                is_pms = "PMS" in item_upper or "PETROL" in item_upper or "SUPER" in item_upper
                is_ago = "AGO" in item_upper or "DIESEL" in item_upper
                
                if not is_pms and not is_ago:
                    noz_upper = (r.pump_nozzle or "").upper()
                    if "AGO" in noz_upper or "DIESEL" in noz_upper: is_ago = True
                    if "PMS" in noz_upper or "SUPER" in noz_upper: is_pms = True
                
                if is_pms:
                    group_totals[grp]["petrol_liters"] += qty
                elif is_ago:
                    group_totals[grp]["diesel_liters"] += qty
                
            data["meter_sales_breakdown"] = [
                {
                    "pump_group": g, 
                    "amount": v["amount"], 
                    "petrol_liters": v["petrol_liters"], 
                    "diesel_liters": v["diesel_liters"]
                } 
                for g, v in group_totals.items()
            ]
                
    # 9. RTT Deductions
    rtts = frappe.get_all(
        "Station Return To Tank",
        filters={"shift": shift_id, "csa": csa_id},
        fields=["amount", "item", "volume_returned as quantity"]
    )
    data["rtt_breakdown"] = rtts or []
    data["rtt_deductions"] = sum([r.amount for r in rtts]) if rtts else 0.0
    
    # 2. Inventory Sales
    is_lubes_assigned = assigned_groups and any(
        "LUBE" in (g or "").upper() or "ACCESSOR" in (g or "").upper() or "DRYSTOCK" in (g or "").upper() or "STORE" in (g or "").upper()
        for g in assigned_groups
    )

    csa_name = frappe.db.get_value("Employee", csa_id, "employee_name") or csa_id
    csa_user_id = frappe.db.get_value("Employee", csa_id, "user_id") or ""

    if is_lubes_assigned:
        # Dedicated Lubes CSA: gets sales where they are sold_by, PLUS any unassigned counter sales
        inventory_data = frappe.db.sql("""
            SELECT s.name, IFNULL(it.item_name, s.item) as item, s.quantity, s.amount, s.sold_by, s.is_invoice_sale 
            FROM `tabShift Inventory Sale` s
            LEFT JOIN `tabItem` it ON s.item = it.name
            WHERE s.parent=%s AND s.parenttype='Shift' 
            AND (
                (s.sold_by=%s OR s.sold_by=%s OR (s.sold_by=%s AND %s != ''))
                OR (
                    (s.sold_by IS NULL OR s.sold_by = '' OR s.sold_by NOT IN (SELECT csa FROM `tabShift Assigned CSA` WHERE parent=%s AND csa IS NOT NULL AND csa != ''))
                    AND (s.is_invoice_sale=0 OR s.is_invoice_sale IS NULL)
                )
            )
            ORDER BY it.item_name ASC, s.item ASC
        """, (shift_id, csa_id, csa_name, csa_user_id, csa_user_id, shift_id), as_dict=True)
    else:
        # Other CSA (or Station without dedicated Lubes CSA): gets ALL sales specifically sold by this CSA
        inventory_data = frappe.db.sql("""
            SELECT s.name, IFNULL(it.item_name, s.item) as item, s.quantity, s.amount, s.sold_by, s.is_invoice_sale 
            FROM `tabShift Inventory Sale` s
            LEFT JOIN `tabItem` it ON s.item = it.name
            WHERE s.parent=%s AND s.parenttype='Shift' 
            AND (s.sold_by=%s OR s.sold_by=%s OR (s.sold_by=%s AND %s != ''))
            ORDER BY it.item_name ASC, s.item ASC
        """, (shift_id, csa_id, csa_name, csa_user_id, csa_user_id), as_dict=True)

    data["inventory_breakdown"] = inventory_data or []
    data["inventory_sales"] = sum([flt(d.amount) for d in inventory_data]) if inventory_data else 0.0
    
    # 3. Greasing Sales
    greasing_data = frappe.db.sql("""
        SELECT vehicle_type, total_amount as amount 
        FROM `tabShift Greasing Sale` 
        WHERE parent=%s AND parenttype='Shift' AND csa=%s
        ORDER BY vehicle_type ASC
    """, (shift_id, csa_id), as_dict=True)
    data["greasing_breakdown"] = greasing_data or []
    data["greasing_sales"] = sum([d.amount for d in greasing_data]) if greasing_data else 0.0
    
    # 4. Customer Payments (Cash & M-Pesa collected by this CSA count as liabilities)
    cp_data = frappe.db.sql("""
        SELECT p.name, IFNULL(c.customer_name, p.customer) as customer, p.amount, p.mode_of_payment 
        FROM `tabCustomer Payment` p
        LEFT JOIN `tabCustomer` c ON p.customer = c.name
        WHERE p.shift=%(shift)s 
        AND (p.csa=%(csa)s OR p.csa=%(csa_name)s OR (p.csa=%(csa_user)s AND %(csa_user)s != ''))
        AND p.docstatus < 2
        AND (
            LOWER(p.mode_of_payment) LIKE '%%cash%%'
            OR LOWER(p.mode_of_payment) LIKE '%%mpesa%%'
            OR LOWER(p.mode_of_payment) LIKE '%%m-pesa%%'
            OR p.mode_of_payment IN (
                SELECT name FROM `tabMode of Payment` 
                WHERE LOWER(type) IN ('cash', 'phone')
            )
        )
        ORDER BY customer ASC
    """, {"shift": shift_id, "csa": csa_id, "csa_name": csa_name, "csa_user": csa_user_id}, as_dict=True)
        
    data["customer_payments_breakdown"] = cp_data or []
    data["customer_payments"] = sum([flt(d.amount) for d in cp_data]) if cp_data else 0.0
        
    # 5. M-Pesa (Strictly from Till readings)
    mpesa_data = frappe.db.sql("""
        SELECT 
            sp.mpesa_till, 
            sp.amount 
        FROM `tabShift M-Pesa Payment` sp
        WHERE sp.parent=%s AND sp.parenttype='Shift' 
        AND sp.mpesa_till IN (
            SELECT tpg.parent 
            FROM `tabM-Pesa Till Pump Group` tpg
            WHERE tpg.parenttype = 'M-Pesa Till'
            AND tpg.pump_group IN (
                SELECT sc.pump_group
                FROM `tabShift Assigned CSA` sc
                WHERE sc.parent=%s AND sc.parenttype='Shift' AND sc.csa=%s
            )
        )
        ORDER BY sp.mpesa_till ASC
    """, (shift_id, shift_id, csa_id), as_dict=True)
    data["mpesa_breakdown"] = mpesa_data or []
    data["mpesa"] = sum([flt(d.amount) for d in mpesa_data]) if mpesa_data else 0.0

    # 6. Invoices
    csa_match_list = list(set(filter(None, [csa_id, csa_name, csa_user_id])))
    invoices_data = frappe.db.sql("""
        SELECT i.name, IFNULL(c.customer_name, i.customer) as customer, IFNULL(it.item_name, i.item) as item, i.quantity, i.entry_number, i.amount 
        FROM `tabShift Invoice` i
        LEFT JOIN `tabCustomer` c ON i.customer = c.name
        LEFT JOIN `tabItem` it ON i.item = it.name
        WHERE i.parent=%(shift)s AND i.parenttype='Shift' AND i.csa IN %(csa_list)s
        ORDER BY customer ASC, item ASC
    """, {"shift": shift_id, "csa_list": csa_match_list}, as_dict=True)
    data["invoices_breakdown"] = invoices_data or []
    data["invoices"] = sum([flt(d.amount) for d in invoices_data]) if invoices_data else 0.0
    
    # 7. Cards (Strictly from Station Cards)
    cards_data = frappe.db.sql("""
        SELECT name, card as card_type, receipt_no, memo, amount 
        FROM `tabStation Cards` 
        WHERE shift=%s AND csa=%s
        ORDER BY card ASC
    """, (shift_id, csa_id), as_dict=True)
    data["cards_breakdown"] = cards_data or []
    data["cards"] = sum([flt(d.amount) for d in cards_data]) if cards_data else 0.0
    
    # 8. Expenses (Petty Cash & Station Expenses attributed to this CSA)
    petty_cash_data = frappe.db.sql("""
        SELECT name, category, expense_account, memo, amount, payee, csa
        FROM `tabStation Petty Cash Entry` 
        WHERE shift=%s AND (csa=%s OR csa IN (SELECT user_id FROM `tabEmployee` WHERE name=%s))
        ORDER BY creation DESC
    """, (shift_id, csa_id, csa_id), as_dict=True)
    
    # Also check legacy tabStation Expense
    legacy_expenses = frappe.db.sql("""
        SELECT name, category, '' as expense_account, memo, amount, '' as payee, csa
        FROM `tabStation Expense` 
        WHERE shift=%s AND (csa=%s OR csa IN (SELECT user_id FROM `tabEmployee` WHERE name=%s))
        ORDER BY creation DESC
    """, (shift_id, csa_id, csa_id), as_dict=True)
    
    all_expenses = (petty_cash_data or []) + (legacy_expenses or [])
    data["expenses_breakdown"] = all_expenses
    data["expenses"] = sum([flt(d.amount) for d in all_expenses]) if all_expenses else 0.0
    
    # 9. Discounts Relief (Discounts credited to this CSA's cash liability)
    discounts_data = frappe.db.sql("""
        SELECT i.name, IFNULL(c.customer_name, i.customer) as customer, IFNULL(it.item_name, i.item) as item, i.quantity, i.entry_number, i.discount_amount as amount, i.discount_reason, i.discount_csa, i.csa
        FROM `tabShift Invoice` i
        LEFT JOIN `tabCustomer` c ON i.customer = c.name
        LEFT JOIN `tabItem` it ON i.item = it.name
        WHERE i.parent=%(shift)s AND i.parenttype='Shift' 
        AND (
            i.discount_csa IN %(csa_list)s
            OR ((i.discount_csa IS NULL OR i.discount_csa = '') AND i.csa IN %(csa_list)s)
        )
        AND i.discount_amount > 0
        ORDER BY customer ASC, item ASC
    """, {"shift": shift_id, "csa_list": csa_match_list}, as_dict=True)
    data["discounts_breakdown"] = discounts_data or []
    data["discounts"] = sum([flt(d.amount) for d in discounts_data]) if discounts_data else 0.0
    
    return data

@frappe.whitelist()
def get_shift_report_data(shift_id):
    recons = frappe.get_all("Shift Cash Reconciliation", filters={"shift": shift_id}, fields=["csa", "meter_sales", "inventory_sales", "greasing_sales", "invoices", "cards", "mpesa", "expenses", "rtt_deductions", "discounts", "expected_cash", "actual_cash", "variance"])
    
    # Customer Payments
    payments_breakdown = frappe.db.sql("""
        SELECT IFNULL(c.customer_name, p.customer) as customer, SUM(p.amount) as amount 
        FROM `tabCustomer Payment` p
        LEFT JOIN `tabCustomer` c ON p.customer = c.name
        WHERE p.shift=%s AND p.docstatus < 2
        GROUP BY p.customer
    """, (shift_id,), as_dict=True)
    customer_payments_total = sum([flt(p.amount) for p in payments_breakdown]) if payments_breakdown else 0.0
    customer_payments_cash_total = flt(frappe.db.sql("""
        SELECT IFNULL(SUM(p.amount), 0)
        FROM `tabCustomer Payment` p
        WHERE p.shift=%s AND p.docstatus < 2 AND UPPER(IFNULL(p.mode_of_payment, '')) LIKE '%%CASH%%'
    """, (shift_id,))[0][0])

    # Shortage Payments (Non-Shift)
    shortage_payments_breakdown = frappe.db.sql("""
        SELECT IFNULL(e.employee_name, sp.employee) as employee_name,
               sp.employee,
               IFNULL(sp.payment_mode, 'Cash') as payment_mode,
               SUM(sp.amount) as amount
        FROM `tabStaff Shortage Payment` sp
        LEFT JOIN `tabEmployee` e ON sp.employee = e.name
        WHERE sp.shift_reference=%s AND sp.docstatus = 1
        GROUP BY sp.employee, sp.payment_mode
        ORDER BY employee_name ASC
    """, (shift_id,), as_dict=True)
    shortage_payments_total = sum([flt(s.amount) for s in shortage_payments_breakdown]) if shortage_payments_breakdown else 0.0
    shortage_payments_cash_total = sum([flt(s.amount) for s in shortage_payments_breakdown if 'CASH' in (s.payment_mode or '').upper()]) if shortage_payments_breakdown else 0.0
    
    # Top Ups
    top_ups = frappe.db.sql("""
        SELECT amount 
        FROM `tabStation Supplier Top Up` 
        WHERE shift=%s AND docstatus < 2
    """, (shift_id,), as_dict=True)
    topups_total = sum([t.amount for t in top_ups]) if top_ups else 0.0
    
    # Cards Breakdown
    cards_breakdown = frappe.db.sql("""
        SELECT card as card_type, SUM(amount) as amount
        FROM `tabStation Cards`
        WHERE shift=%s
        GROUP BY card
    """, (shift_id,), as_dict=True)
    
    # Invoices Breakdown by Customer
    invoices_breakdown = frappe.db.sql("""
        SELECT IFNULL(c.customer_name, i.customer) as customer, SUM(i.amount) as amount
        FROM `tabShift Invoice` i
        LEFT JOIN `tabCustomer` c ON i.customer = c.name
        WHERE i.parent=%s AND i.parenttype='Shift'
        GROUP BY i.customer
    """, (shift_id,), as_dict=True)
    
    # Petty Cash Breakdown for Shift Report
    petty_cash_breakdown = frappe.db.sql("""
        SELECT pc.category, pc.expense_account, pc.payee, pc.memo, pc.amount, IFNULL(e.employee_name, pc.csa) as csa_name
        FROM `tabStation Petty Cash Entry` pc
        LEFT JOIN `tabEmployee` e ON pc.csa = e.name
        WHERE pc.shift=%s
        ORDER BY pc.creation ASC
    """, (shift_id,), as_dict=True)
    petty_cash_total = sum([flt(p.amount) for p in petty_cash_breakdown]) if petty_cash_breakdown else 0.0
    
    return {
        "reconciliations": recons,
        "customer_payments_total": customer_payments_total,
        "customer_payments_cash_total": customer_payments_cash_total,
        "customer_payments_breakdown": payments_breakdown,
        "shortage_payments_total": shortage_payments_total,
        "shortage_payments_cash_total": shortage_payments_cash_total,
        "shortage_payments_breakdown": shortage_payments_breakdown,
        "topups_total": topups_total,
        "cards_breakdown": cards_breakdown,
        "invoices_breakdown": invoices_breakdown,
        "petty_cash_breakdown": petty_cash_breakdown,
        "petty_cash_total": petty_cash_total
    }

def ensure_grease_service_items():
    """
    Ensures that Item Group 'Greasing Services' exists,
    and every 'Grease Vehicle Type' has a matching Item and Item Price in 'Standard Selling'.
    Also ensures custom columns exist on tabShift Greasing Sale.
    """
    try:
        from frappe.utils import flt
        
        # 1. Ensure Item Group exists
        if not frappe.db.exists("Item Group", "Greasing Services"):
            try:
                ig = frappe.get_doc({
                    "doctype": "Item Group",
                    "item_group_name": "Greasing Services",
                    "parent_item_group": "All Item Groups",
                    "is_group": 0
                })
                ig.insert(ignore_permissions=True)
            except Exception:
                frappe.db.rollback()

        # 2. Check and add columns on tabShift Greasing Sale if missing
        try:
            columns = [c[0] for c in frappe.db.sql("DESCRIBE `tabShift Greasing Sale`")]
            if "is_invoice_sale" not in columns:
                frappe.db.sql("ALTER TABLE `tabShift Greasing Sale` ADD COLUMN `is_invoice_sale` INT(1) DEFAULT 0")
            if "reference_invoice" not in columns:
                frappe.db.sql("ALTER TABLE `tabShift Greasing Sale` ADD COLUMN `reference_invoice` VARCHAR(140) DEFAULT NULL")
            frappe.db.commit()
        except Exception:
            pass

        # 3. Fetch all Grease Vehicle Types and ensure Item & Item Price
        if frappe.db.exists("DocType", "Grease Vehicle Type"):
            types = frappe.get_all("Grease Vehicle Type", fields=["name", "vehicle_type", "greasing_price"])
            for t in types:
                vt_name = (t.vehicle_type or t.name).strip()
                code = f"Greasing - {vt_name}"
                name = code
                rate = flt(t.greasing_price)
                
                # Check / Create Item
                if not frappe.db.exists("Item", code):
                    try:
                        item_doc = frappe.get_doc({
                            "doctype": "Item",
                            "item_code": code,
                            "item_name": name,
                            "item_group": "Greasing Services",
                            "stock_uom": "Nos",
                            "is_stock_item": 0,
                            "is_sales_item": 1,
                            "standard_rate": rate
                        })
                        item_doc.insert(ignore_permissions=True)
                    except Exception:
                        frappe.db.rollback()
                else:
                    curr_group = frappe.db.get_value("Item", code, "item_group")
                    if curr_group != "Greasing Services":
                        frappe.db.set_value("Item", code, "item_group", "Greasing Services", update_modified=False)

                # Check / Create / Update Item Price
                ip_name = frappe.db.get_value("Item Price", {"item_code": code, "price_list": "Standard Selling"}, "name")
                if not ip_name:
                    try:
                        ip_doc = frappe.get_doc({
                            "doctype": "Item Price",
                            "item_code": code,
                            "price_list": "Standard Selling",
                            "price_list_rate": rate,
                            "currency": "KES"
                        })
                        ip_doc.insert(ignore_permissions=True)
                    except Exception:
                        frappe.db.rollback()
                else:
                    curr_rate = flt(frappe.db.get_value("Item Price", ip_name, "price_list_rate"))
                    if curr_rate != rate and rate > 0:
                        frappe.db.set_value("Item Price", ip_name, "price_list_rate", rate, update_modified=False)
            frappe.db.commit()
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "ensure_grease_service_items error")

@frappe.whitelist()
def get_active_item_prices(station=None):
    ensure_grease_service_items()
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station")
    
    station_pl = "Standard Selling"
    if station:
        station_pl = frappe.db.get_value("Fuel Station", station, "default_selling_price_list") or "Standard Selling"
        
    station_cond = ""
    params = {"price_list": station_pl}
    if station:
        if station_pl != "Standard Selling":
            station_cond = "AND (ip.price_list = %(price_list)s OR i.station = %(station)s OR (i.station IS NULL AND i.item_group IN ('FUEL', 'FUELS')))"
        else:
            station_cond = "AND (i.station = %(station)s OR (i.station IS NULL AND i.item_group IN ('FUEL', 'FUELS')))"
        params['station'] = station
        
    sql = f"""
        SELECT ip.item_code, ip.item_name, ip.price_list_rate, i.item_group, i.station, ip.price_list
        FROM `tabItem Price` ip
        LEFT JOIN `tabItem` i ON ip.item_code = i.name
        WHERE (ip.price_list = %(price_list)s OR ip.price_list = 'Standard Selling')
        AND (ip.valid_from <= CURDATE() OR ip.valid_from IS NULL)
        AND (ip.valid_upto >= CURDATE() OR ip.valid_upto IS NULL)
        {station_cond}
        ORDER BY (ip.price_list = %(price_list)s) DESC, ip.valid_from DESC, ip.creation DESC
    """
    prices = frappe.db.sql(sql, params, as_dict=True)
    
    active_prices = []
    seen = set()
    for p in prices:
        if p.item_code not in seen:
            active_prices.append(p)
            seen.add(p.item_code)
            
    return active_prices

@frappe.whitelist()
def email_shift_report(shift_name):
    try:
        shift_doc = frappe.get_doc("Shift", shift_name)
        owner_email = frappe.db.get_value("Fuel Station", shift_doc.station, "owner_email")
        
        if not owner_email:
            return {"status": "error", "message": f"No Owner Email configured for Fuel Station {shift_doc.station}."}
            
        # Parse multiple emails if separated by comma or semicolon
        recipients = [e.strip() for e in owner_email.replace(';', ',').split(',')]
            
        # Generate the PDF of the Shift End Report
        pdf = frappe.get_print("Shift", shift_name, "End of Shift Report", as_pdf=True)
        
        # Send the email
        frappe.sendmail(
            recipients=recipients,
            subject=f"End of Shift Report - {shift_name}",
            message=f"Please find attached the End of Shift Report for Shift {shift_name}.",
            attachments=[{
                "fname": f"Shift_Report_{shift_name}.pdf",
                "fcontent": pdf
            }]
        )
        return {"status": "success", "message": f"Report successfully emailed to {owner_email}"}
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), f"Failed to email shift report for {shift_name}")
        return {"status": "error", "message": str(e)}

@frappe.whitelist()
def get_expected_dips(shift_id):
    if not shift_id:
        return {}
        
    shift = frappe.get_doc("Shift", shift_id)
    shift.calculate_expected_stock()
    
    expected = {}
    for row in (shift.dip_stick_readings or []):
        expected[row.fuel_tank] = row.expected_stock
        
    return expected



@frappe.whitelist()
def get_daily_dip_summary(shift_id):
    """
    Returns dip data for the ENTIRE DAY corresponding to a night shift,
    GROUPED BY FUEL PRODUCT (to combine multiple tanks for the same product into one row).
    """
    from frappe.utils import flt

    if not shift_id:
        return []

    night_shift = frappe.get_doc("Shift", shift_id)

    if not night_shift.dip_stick_readings:
        return []

    shift_date = night_shift.shift_date
    station = night_shift.station

    # Map tanks to fuel products
    tank_to_product = {}
    for tank in frappe.get_all("Fuel Tank", filters={"station": station}, fields=["name", "fuel_product"]):
        tank_to_product[tank.name] = tank.fuel_product or tank.name

    # Get ALL shifts on the same date for this station
    all_shifts_on_date = frappe.get_all(
        "Shift",
        filters={"station": station, "shift_date": shift_date, "docstatus": ["!=", 2]},
        pluck="name"
    )

    # --- Meter Sales: grouped by product ---
    meter_sales_by_product = {}  
    for s_name in all_shifts_on_date:
        s_doc = frappe.get_doc("Shift", s_name)
        for row in (s_doc.pump_meter_readings or []):
            tank_name = frappe.db.get_value("Pump Nozzle", row.pump_nozzle, "fuel_tank") if row.pump_nozzle else None
            if tank_name:
                product = tank_to_product.get(tank_name, tank_name)
                sales_lts = max(0, flt(row.closing_electronic_meter) - flt(row.opening_electronic_meter))
                meter_sales_by_product[product] = meter_sales_by_product.get(product, 0) + sales_lts

    # --- Purchases: grouped by product ---
    purchases_by_product = {} 
    shift_purchases = frappe.db.sql("""
        SELECT DISTINCT sp.name 
        FROM `tabStation Purchase` sp
        LEFT JOIN `tabShift` s ON sp.shift = s.name
        WHERE (s.station = %(station)s OR sp.shift IN %(all_shifts)s)
          AND COALESCE(sp.receiving_date, sp.document_date) = %(shift_date)s
          AND sp.docstatus < 2
    """, {
        "station": station,
        "all_shifts": tuple(all_shifts_on_date) if all_shifts_on_date else ("",),
        "shift_date": shift_date
    }, pluck="name")

    if shift_purchases:
        pur_items = frappe.get_all(
            "Station Purchase Item",
            filters={"parent": ["in", shift_purchases]},
            fields=["item", "quantity", "target_tank"]
        )
        for pi in pur_items:
            product = None
            if pi.target_tank and pi.target_tank in tank_to_product:
                product = tank_to_product[pi.target_tank]
            elif pi.item:
                product = pi.item
            if product:
                purchases_by_product[product] = purchases_by_product.get(product, 0) + flt(pi.quantity)

    # --- Opening Dip: per tank ---
    prev_night_shift_query = """
        SELECT name FROM `tabShift`
        WHERE station = %s
          AND name != %s
          AND (shift_date < %s OR (shift_date = %s AND LOWER(shift_template) LIKE %s))
          AND LOWER(shift_template) LIKE %s
          AND docstatus != 2
        ORDER BY shift_date DESC, creation DESC
        LIMIT 1
    """
    prev_night = frappe.db.sql(prev_night_shift_query, (
        station, shift_id,
        shift_date, shift_date, "%night%",
        "%night%"
    ), as_dict=True)

    opening_dip_by_tank = {}
    if prev_night:
        prev_doc = frappe.get_doc("Shift", prev_night[0].name)
        for r in (prev_doc.dip_stick_readings or []):
            if r.fuel_tank and r.closing_dip is not None:
                opening_dip_by_tank[r.fuel_tank] = flt(r.closing_dip)

    for row in night_shift.dip_stick_readings:
        if row.fuel_tank not in opening_dip_by_tank and flt(row.opening_dip) != 0:
            opening_dip_by_tank[row.fuel_tank] = flt(row.opening_dip)

    # --- Group dips into product ---
    product_summary = {}

    for row in night_shift.dip_stick_readings:
        tank = row.fuel_tank or ""
        product = tank_to_product.get(tank, tank)
        
        opening_dip = opening_dip_by_tank.get(tank, 0)
        closing_dip = flt(row.closing_dip)
        
        if product not in product_summary:
            product_summary[product] = {
                "opening_dip": 0.0,
                "closing_dip": 0.0,
                "tanks": []
            }
            
        product_summary[product]["opening_dip"] += opening_dip
        product_summary[product]["closing_dip"] += closing_dip
        if tank not in product_summary[product]["tanks"]:
            product_summary[product]["tanks"].append(tank)

    # --- Build final result ---
    result = []
    for product in sorted(product_summary.keys()):
        data = product_summary[product]
        
        opening_dip = data["opening_dip"]
        closing_dip = data["closing_dip"]

        purchases = 0.0
        for p_k, p_val in purchases_by_product.items():
            if str(p_k).strip().upper() == str(product).strip().upper():
                purchases += flt(p_val)

        meter_sales = 0.0
        for m_k, m_val in meter_sales_by_product.items():
            if str(m_k).strip().upper() == str(product).strip().upper():
                meter_sales += flt(m_val)
        
        tank_sales = opening_dip + purchases - closing_dip
        variance = meter_sales - tank_sales

        label = f"TOTAL {str(product).upper()}"

        result.append({
            "fuel_tank": label,
            "opening_dip": opening_dip,
            "closing_dip": closing_dip,
            "injected_purchases": purchases,
            "meter_sales": meter_sales,
            "sales_quantity": tank_sales,
            "variance": variance,
        })

    return result



@frappe.whitelist()
def setup_accounts():
    company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
    if not company:
        return "No default company found"
        
    def get_root_account(root_type):
        return frappe.db.get_value("Account", {"company": company, "root_type": root_type, "is_group": 1, "parent_account": ("is", "not set")})
        
    asset_root = get_root_account("Asset")
    income_root = get_root_account("Income")
    
    current_assets = frappe.db.get_value("Account", {"company": company, "account_name": "Current Assets", "is_group": 1})
    if not current_assets: current_assets = asset_root
    
    cash_in_hand = frappe.db.get_value("Account", {"company": company, "account_name": "Cash In Hand", "is_group": 1})
    if not cash_in_hand: cash_in_hand = current_assets
    
    direct_income = frappe.db.get_value("Account", {"company": company, "account_name": "Direct Income", "is_group": 1})
    if not direct_income: direct_income = income_root

    accounts_to_create = [
        {"account_name": "Shift Control Account", "parent_account": current_assets, "account_type": "Current Asset", "is_group": 0},
        {"account_name": "Shift Main Cash", "parent_account": cash_in_hand, "account_type": "Cash", "is_group": 0},
        {"account_name": "Fuel Sales Revenue", "parent_account": direct_income, "account_type": "Income Account", "is_group": 0},
        {"account_name": "Dry Stock Sales Revenue", "parent_account": direct_income, "account_type": "Income Account", "is_group": 0},
        {"account_name": "Greasing Sales Revenue", "parent_account": direct_income, "account_type": "Income Account", "is_group": 0},
        {"account_name": "CSA Shortfalls (Staff Liability)", "parent_account": current_assets, "account_type": "Receivable", "is_group": 0},
        {"account_name": "Shift Overages", "parent_account": direct_income, "account_type": "Income Account", "is_group": 0},
    ]
    
    created = []
    
    for acc in accounts_to_create:
        acc_id = f"{acc['account_name']} - {frappe.get_cached_value('Company', company, 'abbr')}"
        if not frappe.db.exists("Account", acc_id):
            doc = frappe.new_doc("Account")
            doc.account_name = acc["account_name"]
            doc.parent_account = acc["parent_account"]
            doc.company = company
            doc.account_type = acc["account_type"]
            doc.is_group = acc["is_group"]
            doc.insert(ignore_permissions=True)
            created.append(doc.name)
            
    # Now map them to Fuel Station
    stations = frappe.get_all("Fuel Station")
    mapped = 0
    for s in stations:
        station = frappe.get_doc("Fuel Station", s.name)
        abbr = frappe.get_cached_value('Company', company, 'abbr')
        station.shift_control_account = f"Shift Control Account - {abbr}"
        station.cash_account = f"Shift Main Cash - {abbr}"
        station.fuel_sales_account = f"Fuel Sales Revenue - {abbr}"
        station.dry_stock_sales_account = f"Dry Stock Sales Revenue - {abbr}"
        station.greasing_sales_account = f"Greasing Sales Revenue - {abbr}"
        station.shortfall_account = f"CSA Shortfalls (Staff Liability) - {abbr}"
        station.overage_account = f"Shift Overages - {abbr}"
        station.save(ignore_permissions=True)
        mapped += 1
        
    frappe.db.commit()
    return f"Created accounts: {created}. Mapped to {mapped} Fuel Stations."

@frappe.whitelist()
def get_station_inventory(station_id):
    if not station_id:
        frappe.throw("Station ID is required")
        
    station = frappe.get_doc("Fuel Station", station_id)
    warehouses = []
    if station.default_forecourt_warehouse:
        warehouses.append(station.default_forecourt_warehouse)
    if station.default_store_warehouse:
        warehouses.append(station.default_store_warehouse)
        
    if not warehouses:
        return []
        
    # Get all bins for these warehouses
    bins = frappe.get_all("Bin", 
        filters={"warehouse": ["in", warehouses]},
        fields=["item_code", "warehouse", "actual_qty"],
        order_by="item_code asc"
    )
    
    # Enrich with item name
    for b in bins:
        b.item_name = frappe.db.get_value("Item", b.item_code, "item_name") or b.item_code
        b.item_group = frappe.db.get_value("Item", b.item_code, "item_group")
        
    return bins

@frappe.whitelist()
def update_pf():
    html = """<div style="font-family: sans-serif; max-width: 900px; margin: 0 auto; padding: 20px; border: 1px solid #ddd;">
    <div style="text-align: center; border-bottom: 2px solid #333; padding-bottom: 10px; margin-bottom: 20px;">
        <h2>Consolidated CSA Cash Sign-Off</h2>
        <h4>Shift: {{ doc.get_formatted("shift_date") }} ({{ doc.shift_template }})</h4>
        <p>Station: {{ doc.station }}</p>
    </div>
    
    <table style="width: 100%; border-collapse: collapse; margin-bottom: 40px;">
        <thead>
            <tr style="background-color: #f3f4f6;">
                <th style="padding: 10px; border: 1px solid #ddd; text-align: left;">CSA Name</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: left;">Pump Group</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: right;">Expected Cash</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: right;">Actual Cash</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: right;">Variance</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: center; width: 25%;">CSA Signature</th>
            </tr>
        </thead>
        <tbody>
            {% set recons = frappe.get_all("Shift Cash Reconciliation", filters={"shift": doc.name}, fields=["csa", "expected_cash", "actual_cash", "variance"], order_by="creation asc") %}
            {% if recons %}
                {% for r in recons %}
                {% set pg = "" %}
                {% for ac in doc.assigned_csas %}
                    {% if ac.csa == r.csa %}
                        {% set pg = ac.pump_group %}
                    {% endif %}
                {% endfor %}
                <tr>
                    <td style="padding: 10px; border: 1px solid #ddd;"><b>{{ frappe.db.get_value("Employee", r.csa, "employee_name") or r.csa }}</b></td>
                    <td style="padding: 10px; border: 1px solid #ddd;">{{ pg or '' }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: right;">{{ "{:,.2f}".format(r.expected_cash) }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: right;">{{ "{:,.2f}".format(r.actual_cash) }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: right; font-weight: bold; color: {% if r.variance < 0 %}#dc2626{% else %}#16a34a{% endif %};">{{ "{:,.2f}".format(r.variance) }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: center;">________________________</td>
                </tr>
                {% endfor %}
            {% else %}
                <tr><td colspan="6" style="padding: 10px; border: 1px solid #ddd; text-align: center;">No CSA Reconciliations found for this shift.</td></tr>
            {% endif %}
        </tbody>
    </table>
    
    <div style="margin-top: 60px; display: flex; justify-content: space-between;">
        <div style="width: 45%; border-top: 1px solid #333; padding-top: 10px; text-align: center;">
            <p style="margin: 0;"><b>Manager Signature</b></p>
            <p style="margin: 5px 0 0 0; font-size: 0.9em; color: #666;">Date: ________________</p>
        </div>
    </div>
</div>"""
    
    if frappe.db.exists("Print Format", "Consolidated CSA Sign-Off"):
        pf = frappe.get_doc("Print Format", "Consolidated CSA Sign-Off")
        pf.html = html
        pf.save(ignore_permissions=True)
        frappe.db.commit()

@frappe.whitelist()
def update_pf2():
    html = """<div style="font-family: sans-serif; max-width: 900px; margin: 0 auto; padding: 20px; border: 1px solid #ddd;">
    <div style="text-align: center; border-bottom: 2px solid #333; padding-bottom: 10px; margin-bottom: 20px;">
        <h2>Consolidated CSA Cash Sign-Off</h2>
        <h4>Shift: {{ doc.get_formatted("shift_date") }} ({{ doc.shift_template }})</h4>
        <p>Station: {{ doc.station }}</p>
    </div>
    
    <table style="width: 100%; border-collapse: collapse; margin-bottom: 40px;">
        <thead>
            <tr style="background-color: #f3f4f6;">
                <th style="padding: 10px; border: 1px solid #ddd; text-align: left;">CSA Name</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: left;">Pump Group</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: right;">Expected Cash</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: right;">Actual Cash</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: right;">Variance</th>
                <th style="padding: 10px; border: 1px solid #ddd; text-align: center; width: 25%;">CSA Signature</th>
            </tr>
        </thead>
        <tbody>
            {% set recons = frappe.get_all("Shift Cash Reconciliation", filters={"shift": doc.name}, fields=["csa", "expected_cash", "actual_cash", "variance"], order_by="creation asc") %}
            {% if recons %}
                {% for r in recons %}
                {% set pg = namespace(value="") %}
                {% for ac in doc.assigned_csas %}
                    {% if ac.csa == r.csa %}
                        {% set pg.value = ac.pump_group %}
                    {% endif %}
                {% endfor %}
                <tr>
                    <td style="padding: 10px; border: 1px solid #ddd;"><b>{{ frappe.db.get_value("Employee", r.csa, "employee_name") or r.csa }}</b></td>
                    <td style="padding: 10px; border: 1px solid #ddd;">{{ pg.value or '' }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: right;">{{ "{:,.2f}".format(r.expected_cash) }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: right;">{{ "{:,.2f}".format(r.actual_cash) }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: right; font-weight: bold; color: {% if r.variance < 0 %}#dc2626{% else %}#16a34a{% endif %};">{{ "{:,.2f}".format(r.variance) }}</td>
                    <td style="padding: 10px; border: 1px solid #ddd; text-align: center;">________________________</td>
                </tr>
                {% endfor %}
            {% else %}
                <tr><td colspan="6" style="padding: 10px; border: 1px solid #ddd; text-align: center;">No CSA Reconciliations found for this shift.</td></tr>
            {% endif %}
        </tbody>
    </table>
    
    <div style="margin-top: 60px; display: flex; justify-content: space-between;">
        <div style="width: 45%; border-top: 1px solid #333; padding-top: 10px; text-align: center;">
            <p style="margin: 0;"><b>Manager Signature</b></p>
            <p style="margin: 5px 0 0 0; font-size: 0.9em; color: #666;">Date: ________________</p>
        </div>
    </div>
</div>"""
    
    if frappe.db.exists("Print Format", "Consolidated CSA Sign-Off"):
        pf = frappe.get_doc("Print Format", "Consolidated CSA Sign-Off")
        pf.html = html
        pf.save(ignore_permissions=True)
        frappe.db.commit()


@frappe.whitelist()
def get_spa_stock_transfer_data(station_id=None):
    from frappe.utils import flt
    if not station_id:
        station_id = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
        
    station = frappe.get_doc("Fuel Station", station_id)
    store_wh = station.default_store_warehouse or ""
    forecourt_wh = station.default_forecourt_warehouse or ""
    station_pl = station.default_selling_price_list or "Standard Selling"
    
    # Non-fuel items with selling prices
    station_item_filter = (
        "(i.station = %(station_id)s OR i.station IS NULL OR EXISTS (SELECT 1 FROM `tabItem Price` ip2 WHERE ip2.item_code = i.name AND ip2.price_list = %(price_list)s))"
        if station_pl != "Standard Selling"
        else "(i.station = %(station_id)s OR i.station IS NULL)"
    )
    items = frappe.db.sql(f"""
        SELECT 
            i.name as item_code, 
            i.item_name, 
            i.item_group, 
            i.stock_uom,
            IFNULL(ip.price_list_rate, i.standard_rate) as standard_rate
        FROM `tabItem` i
        LEFT JOIN `tabItem Price` ip ON (
            ip.item_code = i.name 
            AND ip.price_list = %(price_list)s
            AND (ip.valid_from <= CURDATE() OR ip.valid_from IS NULL)
            AND (ip.valid_upto >= CURDATE() OR ip.valid_upto IS NULL)
        )
        WHERE i.disabled = 0
          AND (i.item_group IS NULL OR UPPER(i.item_group) NOT IN ('FUELS', 'FUEL', 'NOT FOR SALE'))
          AND {station_item_filter}
        GROUP BY i.name
        ORDER BY i.item_group ASC, i.item_name ASC
    """, {"station_id": station_id, "price_list": station_pl}, as_dict=True)
    
    stock_levels = {}
    wh_list = [w for w in [store_wh, forecourt_wh] if w]
    if wh_list:
        bins = frappe.get_all(
            "Bin",
            filters={"warehouse": ["in", wh_list]},
            fields=["item_code", "warehouse", "actual_qty"]
        )
        for b in bins:
            code = b.item_code
            if code not in stock_levels:
                stock_levels[code] = {"store_qty": 0.0, "forecourt_qty": 0.0}
            if b.warehouse == store_wh:
                stock_levels[code]["store_qty"] = flt(b.actual_qty)
            elif b.warehouse == forecourt_wh:
                stock_levels[code]["forecourt_qty"] = flt(b.actual_qty)
                
    for item in items:
        lvl = stock_levels.get(item.item_code, {"store_qty": 0.0, "forecourt_qty": 0.0})
        item.store_qty = flt(lvl["store_qty"])
        item.forecourt_qty = flt(lvl["forecourt_qty"])
        item.total_qty = flt(item.store_qty + item.forecourt_qty)
        
    return {
        "status": "success",
        "station": station.name,
        "station_name": getattr(station, "station_name", None) or station.name,
        "store_warehouse": store_wh,
        "forecourt_warehouse": forecourt_wh,
        "items": items,
        "stock_levels": stock_levels
    }


@frappe.whitelist()
def create_spa_stock_transfer(station_id, item_code=None, qty=None, direction="Store to Forecourt", items=None):
    if not station_id:
        frappe.throw("Station ID is required")
        
    import json
    
    parsed_items = []
    if items:
        try:
            parsed_items = json.loads(items)
        except Exception:
            frappe.throw("Invalid items array")
    elif item_code and qty:
        parsed_items = [{"item": item_code, "qty": qty, "direction": direction}]
        
    if not parsed_items:
        frappe.throw("No items to transfer")
        
    station = frappe.get_doc("Fuel Station", station_id)
    
    if not station.default_store_warehouse or not station.default_forecourt_warehouse:
        frappe.throw("Station must have both Default Store Warehouse and Default Forecourt Warehouse set.")
        
    company = station.company if hasattr(station, 'company') and station.company else frappe.defaults.get_user_default("Company")
    
    # We will create ONE stock entry per unique direction just to be safe, 
    # but the UI usually sends one direction or multiple. Wait, Stock Entry requires ONE from_warehouse and ONE to_warehouse in the header.
    # Actually, ERPNext v14+ allows Material Transfer to have different from/to per row if the header is blank!
    # But usually, it's better to just set it per row.
    
    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer"
    se.company = company
    
    stock_adj_account = frappe.get_cached_value("Company", company, "stock_adjustment_account")

    for row in parsed_items:
        r_item = row.get("item")
        r_qty = float(row.get("qty") or 0)
        r_dir = row.get("direction") or direction
        
        if r_qty <= 0: continue
        
        from_w = station.default_store_warehouse
        to_w = station.default_forecourt_warehouse
        
        if r_dir == "Forecourt to Store":
            from_w = station.default_forecourt_warehouse
            to_w = station.default_store_warehouse
            
        row_dict = {
            "item_code": r_item,
            "qty": r_qty,
            "s_warehouse": from_w,
            "t_warehouse": to_w
        }
        if stock_adj_account:
            row_dict["expense_account"] = stock_adj_account

        se.append("items", row_dict)
        
    if not se.items:
        frappe.throw("No valid items with quantity > 0")
        
    se.insert()
    se.submit()
    
    frappe.clear_messages()
    
    return {"status": "success", "message": f"Successfully created Stock Transfer: {se.name}", "name": se.name}

@frappe.whitelist()
def get_inventory_status_report(station_id=None, from_date=None, to_date=None, warehouse_type=None):
    from frappe.utils import flt
    if not from_date or not to_date:
        frappe.throw("From Date and To Date are required")
        
    warehouses = []
    company = frappe.defaults.get_user_default("Company")
    
    store_warehouses = []
    forecourt_warehouses = []
    
    station_pl = "Standard Selling"
    if station_id:
        station = frappe.get_doc("Fuel Station", station_id)
        if station.default_store_warehouse: store_warehouses.append(station.default_store_warehouse)
        if station.default_forecourt_warehouse: forecourt_warehouses.append(station.default_forecourt_warehouse)
        if hasattr(station, 'company') and station.company:
            company = station.company
        if getattr(station, "default_selling_price_list", None):
            station_pl = station.default_selling_price_list
    else:
        stations = frappe.get_all("Fuel Station", fields=["default_store_warehouse", "default_forecourt_warehouse"])
        for s in stations:
            if s.default_store_warehouse: store_warehouses.append(s.default_store_warehouse)
            if s.default_forecourt_warehouse: forecourt_warehouses.append(s.default_forecourt_warehouse)

    if warehouse_type == "store":
        warehouses = store_warehouses
    elif warehouse_type == "forecourt":
        warehouses = forecourt_warehouses
    else:
        warehouses = store_warehouses + forecourt_warehouses
        
    if not warehouses:
        return {"status": "success", "company": company, "from_date": from_date, "to_date": to_date, "data": {}}
    company_name = frappe.db.get_value("Company", company, "company_name") or company

    allowed_items = frappe.get_all("Item", filters={"item_group": ["not in", ["Fuels", "FUELS", "Fuel", "FUEL"]]}, pluck="name")
    
    if not allowed_items:
        return {"status": "success", "company": company_name, "from_date": from_date, "to_date": to_date, "data": []}

    # Fetch most recent active selling rates for the station's price list (fallback to Standard Selling)
    price_records = frappe.db.sql("""
        SELECT item_code, price_list_rate
        FROM `tabItem Price`
        WHERE selling = 1
          AND (price_list = %(pl)s OR price_list = 'Standard Selling')
          AND (valid_from <= CURDATE() OR valid_from IS NULL)
          AND (valid_upto >= CURDATE() OR valid_upto IS NULL)
        ORDER BY (price_list = %(pl)s) DESC, valid_from DESC, modified DESC, creation DESC
    """, {"pl": station_pl}, as_dict=True)
    item_prices = {}
    for p in price_records:
        if p.item_code not in item_prices:
            item_prices[p.item_code] = flt(p.price_list_rate)

    sles = frappe.get_all("Stock Ledger Entry",
        filters={"warehouse": ["in", warehouses], "is_cancelled": 0, "item_code": ["in", allowed_items]},
        fields=["item_code", "warehouse", "actual_qty", "qty_after_transaction", "posting_date", "posting_time", "creation", "voucher_type", "voucher_no"],
        order_by="posting_date asc, posting_time asc, creation asc",
        limit_page_length=0
    )
    
    data = {}
    item_wh_op = {}
    item_wh_cl = {}
    
    for sle in sles:
        item = sle.item_code
        if item not in data:
            data[item] = {
                "item_code": item,
                "item_name": frappe.db.get_value("Item", item, "item_name") or item,
                "item_group": frappe.db.get_value("Item", item, "item_group"),
                "op_store": 0,
                "op_forecourt": 0,
                "purchases": 0,
                "transfer_in": 0,
                "transfer_out": 0,
                "borrowed_in": 0,
                "borrowed_out": 0,
                "sales": 0,
                "unit_price": item_prices.get(item, 0),
                "vouchers": {}
            }
        
        pdate = str(sle.posting_date)
        
        # Opening balance is the qty_after_transaction of the LAST SLE strictly BEFORE from_date
        if pdate < from_date:
            item_wh_op[(item, sle.warehouse)] = sle.qty_after_transaction
            
        # Closing balance is the qty_after_transaction of the LAST SLE up to to_date
        if pdate <= to_date:
            item_wh_cl[(item, sle.warehouse)] = sle.qty_after_transaction
        
        # Transactions
        if from_date <= pdate <= to_date:
            vid = sle.voucher_type + "|" + sle.voucher_no
            if vid not in data[item]["vouchers"]:
                data[item]["vouchers"][vid] = 0
            data[item]["vouchers"][vid] += sle.actual_qty

    # Calculate aggregated opening and closing balances
    for item, row in data.items():
        row["op_store"] = sum(qty for (it, wh), qty in item_wh_op.items() if it == item and wh in store_warehouses)
        row["op_forecourt"] = sum(qty for (it, wh), qty in item_wh_op.items() if it == item and wh in forecourt_warehouses)
        row["cl_store"] = sum(qty for (it, wh), qty in item_wh_cl.items() if it == item and wh in store_warehouses)
        row["cl_forecourt"] = sum(qty for (it, wh), qty in item_wh_cl.items() if it == item and wh in forecourt_warehouses)

    borrowed_docs = frappe.get_all("Borrowed Product", filters={"docstatus": ["!=", 2]}, fields=["stock_entry", "return_stock_entry", "type"], limit_page_length=0)
    borrowed_in_ses = set()
    borrowed_out_ses = set()
    for b in borrowed_docs:
        if b.type == "Borrowed In":
            if b.stock_entry: borrowed_in_ses.add(b.stock_entry)
            if b.return_stock_entry: borrowed_out_ses.add(b.return_stock_entry)
        else:
            if b.stock_entry: borrowed_out_ses.add(b.stock_entry)
            if b.return_stock_entry: borrowed_in_ses.add(b.return_stock_entry)
    stock_entry_ids = set()
    for item, row in data.items():
        if "vouchers" in row:
            for vid in row["vouchers"].keys():
                v_type, v_no = vid.split('|')
                if v_type == 'Stock Entry':
                    stock_entry_ids.add(v_no)
    
    se_purposes = {}
    if stock_entry_ids:
        se_records = frappe.get_all("Stock Entry", filters={"name": ["in", list(stock_entry_ids)]}, fields=["name", "purpose"], limit_page_length=0)
        se_purposes = {s.name: s.purpose for s in se_records}

    for item, row in data.items():
        if "vouchers" in row:
            for vid, qty in row["vouchers"].items():
                v_type, v_no = vid.split('|')
                if v_type == 'Stock Entry' and v_no in borrowed_in_ses:
                    row['borrowed_in'] += qty
                elif v_type == 'Stock Entry' and v_no in borrowed_out_ses:
                    row['borrowed_out'] += abs(qty)
                elif v_type in ['Purchase Invoice', 'Purchase Receipt']:
                    if qty > 0:
                        row["purchases"] += qty
                    else:
                        row["purchases"] -= abs(qty)
                elif v_type in ['Sales Invoice', 'Delivery Note']:
                    row["sales"] += abs(qty)
                elif v_type == 'Stock Entry':
                    purpose = se_purposes.get(v_no, '')
                    if purpose == 'Material Issue':
                        row["sales"] += abs(qty)
                    elif purpose == 'Material Transfer':
                        if qty > 0:
                            row["transfer_in"] += qty
                        elif qty < 0:
                            row["transfer_out"] += abs(qty)
                    elif purpose in ['Material Receipt', 'Repack']:
                        pass
                elif qty > 0:
                    row["purchases"] += qty
                elif qty < 0:
                    row["sales"] += abs(qty)
            del row["vouchers"]
            
        row["op_total"] = row["op_store"] + row["op_forecourt"]
        
        if "cl_store" not in row:
            row["cl_store"] = 0
        if "cl_forecourt" not in row:
            row["cl_forecourt"] = 0
            
        row["cl_total"] = row["cl_store"] + row["cl_forecourt"]

    # Include unposted dry stock sales from Open shifts (before close-shift Stock Entry is created)
    # so the Forecourt Stock Sheet reflects current shift sales even before the shift is closed.
    if warehouse_type != "store" and forecourt_warehouses:
        open_shift_filters = {
            "status": "Open",
            "docstatus": ["!=", 2],
            "shift_date": ["<=", to_date],
        }
        if station_id:
            open_shift_filters["station"] = station_id
        open_shifts = frappe.get_all(
            "Shift",
            filters=open_shift_filters,
            fields=["name", "shift_date", "stock_entry_reference"],
        )
        unposted_shifts = [s for s in open_shifts if not s.stock_entry_reference]
        if unposted_shifts:
            shift_dates = {s.name: str(s.shift_date or "") for s in unposted_shifts}
            allowed_set = set(allowed_items)
            pending_sales = frappe.get_all(
                "Shift Inventory Sale",
                filters={"parent": ["in", list(shift_dates.keys())], "parenttype": "Shift"},
                fields=["parent", "item", "quantity"],
                limit_page_length=0,
            )
            for ps in pending_sales:
                item = ps.item
                qty = flt(ps.quantity)
                if not item or qty <= 0 or item not in allowed_set:
                    continue
                if item not in data:
                    data[item] = {
                        "item_code": item,
                        "item_name": frappe.db.get_value("Item", item, "item_name") or item,
                        "item_group": frappe.db.get_value("Item", item, "item_group"),
                        "op_store": 0,
                        "op_forecourt": 0,
                        "cl_store": 0,
                        "cl_forecourt": 0,
                        "op_total": 0,
                        "cl_total": 0,
                        "purchases": 0,
                        "transfer_in": 0,
                        "transfer_out": 0,
                        "borrowed_in": 0,
                        "borrowed_out": 0,
                        "sales": 0,
                        "unit_price": item_prices.get(item, 0),
                    }
                s_date = shift_dates.get(ps.parent, "")
                if s_date and s_date < str(from_date):
                    data[item]["op_forecourt"] = flt(data[item].get("op_forecourt", 0)) - qty
                elif s_date and str(from_date) <= s_date <= str(to_date):
                    data[item]["sales"] = flt(data[item].get("sales", 0)) + qty
                data[item]["cl_forecourt"] = flt(data[item].get("cl_forecourt", 0)) - qty
                data[item]["op_total"] = flt(data[item].get("op_store", 0)) + flt(data[item].get("op_forecourt", 0))
                data[item]["cl_total"] = flt(data[item].get("cl_store", 0)) + flt(data[item].get("cl_forecourt", 0))

    # Group by item group
    grouped = {}
    for item, row in data.items():
        ig = row["item_group"] or "Other"
        
        # Skip Fuels completely
        if ig.upper() in ["FUELS", "FUEL"]:
            continue
            
        if ig not in grouped:
            grouped[ig] = []
        grouped[ig].append(row)
        
    def _item_sort_key(x):
        import re
        name = str(x.get("item_name") or x.get("item_code") or "").upper().strip()
        m = re.search(r'(\d+(?:\.\d+)?)\s*KG', name)
        if m:
            try:
                weight = float(m.group(1))
            except Exception:
                weight = 0.0
            return (0, weight, name)
        return (1, 0, name)

    for ig in grouped:
        grouped[ig].sort(key=_item_sort_key)
        
    return {"status": "success", "company": company_name, "from_date": from_date, "to_date": to_date, "data": grouped}

def create_borrowed_doctypes():
    import frappe
    bp_perms = [
        {"role": "Fuel Manager", "read": 1, "write": 1, "create": 1, "delete": 1, "select": 1, "report": 1},
        {"role": "Stock User", "read": 1, "write": 1, "create": 1, "delete": 0, "select": 1, "report": 1},
        {"role": "Stock Manager", "read": 1, "write": 1, "create": 1, "delete": 1, "select": 1, "report": 1},
        {"role": "System Manager", "read": 1, "write": 1, "create": 1, "delete": 1, "select": 1, "report": 1},
        {"role": "All", "read": 1, "select": 1}
    ]

    # 1. Borrowed Product Item (Child Table)
    if not frappe.db.exists("DocType", "Borrowed Product Item"):
        doc = frappe.get_doc({
            "doctype": "DocType",
            "name": "Borrowed Product Item",
            "module": "Fuel Management",
            "custom": 1,
            "istable": 1,
            "fields": [
                {"fieldname": "item_code", "label": "Item Code", "fieldtype": "Link", "options": "Item", "in_list_view": 1, "reqd": 1},
                {"fieldname": "qty", "label": "Quantity", "fieldtype": "Float", "in_list_view": 1, "reqd": 1}
            ],
            "permissions": bp_perms
        })
        doc.insert()
        print("Created Borrowed Product Item")

    # 2. Borrowed Product (Parent)
    if not frappe.db.exists("DocType", "Borrowed Product"):
        doc = frappe.get_doc({
            "doctype": "DocType",
            "name": "Borrowed Product",
            "module": "Fuel Management",
            "custom": 1,
            "autoname": "format:BOR-{YYYY}-{MM}-{####}",
            "fields": [
                {"fieldname": "station", "label": "Station", "fieldtype": "Link", "options": "Fuel Station", "reqd": 1},
                {"fieldname": "type", "label": "Type", "fieldtype": "Select", "options": "Borrowed In\nBorrowed Out", "reqd": 1},
                {"fieldname": "date", "label": "Date", "fieldtype": "Date", "reqd": 1},
                {"fieldname": "return_date", "label": "Return Date", "fieldtype": "Date", "read_only": 1},
                {"fieldname": "counterparty", "label": "Counterparty", "fieldtype": "Data", "reqd": 1},
                {"fieldname": "memo", "label": "Memo", "fieldtype": "Data"},
                {"fieldname": "status", "label": "Status", "fieldtype": "Select", "options": "Pending Return\nReturned\nPartially Returned", "default": "Pending Return"},
                {"fieldname": "stock_entry", "label": "Stock Entry", "fieldtype": "Link", "options": "Stock Entry", "read_only": 1},
                {"fieldname": "return_stock_entry", "label": "Return Stock Entry", "fieldtype": "Link", "options": "Stock Entry", "read_only": 1},
                {"fieldname": "items", "label": "Items", "fieldtype": "Table", "options": "Borrowed Product Item", "reqd": 1}
            ],
            "permissions": bp_perms
        })
        doc.insert()
        print("Created Borrowed Product")
        
    frappe.db.commit()


def ensure_borrowed_product_schema():
    import frappe
    try:
        new_cols = [
            ("return_date", "DATE NULL"),
            ("is_inter_station", "INT DEFAULT 0"),
            ("lending_station", "VARCHAR(140) NULL"),
            ("borrowing_station", "VARCHAR(140) NULL"),
            ("approval_status", "VARCHAR(40) DEFAULT 'Approved'"),
            ("approved_by", "VARCHAR(140) NULL"),
            ("approved_at", "DATETIME NULL"),
            ("rejected_by", "VARCHAR(140) NULL"),
            ("rejected_at", "DATETIME NULL"),
            ("rejection_reason", "TEXT NULL")
        ]
        modified = False
        for col, col_type in new_cols:
            if not frappe.db.has_column("Borrowed Product", col):
                frappe.db.sql(f"ALTER TABLE `tabBorrowed Product` ADD COLUMN `{col}` {col_type};")
                modified = True
                
        if modified:
            frappe.clear_cache(doctype="Borrowed Product")
            
        # Backfill return_date for already returned rows that don't have return_date populated
        frappe.db.sql("""
            UPDATE `tabBorrowed Product` bp
            INNER JOIN `tabStock Entry` se ON bp.return_stock_entry = se.name
            SET bp.return_date = se.posting_date
            WHERE (bp.return_date IS NULL OR bp.return_date = '')
              AND bp.status IN ('Returned', 'Partially Returned');
        """)
        frappe.db.commit()
    except Exception as e:
        frappe.log_error(f"Error ensuring Borrowed Product schema: {e}")


def get_or_create_transit_warehouse(station, company):
    import frappe
    warehouse_name = f"{station} - Borrowed Transit"
    existing_wh = frappe.db.get_value("Warehouse", {"warehouse_name": warehouse_name, "company": company}, ["name", "account"], as_dict=True)
    
    station_doc = frappe.get_doc("Fuel Station", station)
    store_warehouse = station_doc.default_store_warehouse
    
    if not store_warehouse:
        frappe.throw("Station default store warehouse is not configured.")
        
    store_doc = frappe.get_doc("Warehouse", store_warehouse)
    parent_warehouse = store_doc.parent_warehouse
    account = store_doc.account or frappe.get_cached_value("Company", company, "default_inventory_account")
    
    if not existing_wh:
        new_wh = frappe.get_doc({
            "doctype": "Warehouse",
            "warehouse_name": warehouse_name,
            "company": company,
            "parent_warehouse": parent_warehouse,
            "account": account,
            "is_group": 0
        })
        new_wh.insert(ignore_permissions=True)
        wh_name = new_wh.name
    else:
        wh_name = existing_wh.name
        if not existing_wh.account and account:
            frappe.db.set_value("Warehouse", wh_name, "account", account)
            
    # Reset cached warehouse account map so ERPNext can validate stock entry accounting
    frappe.flags.warehouse_account_map = {}
    return wh_name

@frappe.whitelist()
def create_borrowed_product(payload):
    import frappe
    import json
    ensure_borrowed_product_schema()
    data = json.loads(payload)
    
    station = data.get("station")
    b_type = data.get("type")
    date = data.get("date")
    counterparty = (data.get("counterparty") or "").strip()
    memo = data.get("memo")
    items = data.get("items", [])
    
    if not station or not items:
        frappe.throw("Missing station or items")
        
    station_doc = frappe.get_doc("Fuel Station", station)
    store_warehouse = station_doc.default_store_warehouse
    company = (
        station_doc.company if hasattr(station_doc, "company") and station_doc.company
        else (frappe.db.get_value("Warehouse", store_warehouse, "company") if store_warehouse else None)
        or frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )
    
    # Check if this is an inter-station transaction
    clean_cp = counterparty.replace("⛽ Station:", "").strip()
    is_inter = 1 if (data.get("is_inter_station") or frappe.db.exists("Fuel Station", clean_cp)) else 0
    
    lending_station = None
    borrowing_station = None
    initial_status = "Pending Return"
    initial_approval_status = "Approved"
    
    if is_inter:
        if clean_cp == station:
            frappe.throw("You cannot borrow from or lend to the same station.")
        if b_type == "Borrowed In":
            borrowing_station = station
            lending_station = clean_cp
            initial_status = "Pending Approval"
            initial_approval_status = "Pending Approval"
        else:
            lending_station = station
            borrowing_station = clean_cp
            initial_status = "Pending Return"
            initial_approval_status = "Approved"
            
    doc = frappe.get_doc({
        "doctype": "Borrowed Product",
        "station": station,
        "type": b_type,
        "date": date,
        "counterparty": clean_cp if is_inter else counterparty,
        "memo": memo,
        "status": initial_status,
        "is_inter_station": is_inter,
        "lending_station": lending_station,
        "borrowing_station": borrowing_station,
        "approval_status": initial_approval_status
    })
    
    for item in items:
        doc.append("items", {
            "item_code": item.get("item_code"),
            "qty": item.get("qty")
        })
        
    doc.insert(ignore_permissions=True)
    
    # Handle Stock Entry based on mode:
    # Case 1: Inter-Station Borrow Request ("Borrowed In") -> Awaiting Lending Station approval! DO NOT create stock entry yet.
    if is_inter and b_type == "Borrowed In":
        frappe.db.commit()
        return {
            "name": doc.name,
            "status": "Pending Approval",
            "message": f"Inter-station borrow request sent to {lending_station}. Stock will transfer once approved by their manager."
        }
        
    # Case 2: Inter-Station Direct Issue ("Borrowed Out") -> Lender records physical handover -> create Material Transfer immediately!
    if is_inter and b_type == "Borrowed Out":
        lender_doc = station_doc
        borrower_doc = frappe.get_doc("Fuel Station", borrowing_station)
        
        s_wh = lender_doc.default_store_warehouse
        t_wh = borrower_doc.default_store_warehouse
        
        if not s_wh or not t_wh:
            frappe.throw(f"Both stations must have a Default Store Warehouse configured (Lender: {s_wh}, Borrower: {t_wh})")
            
        frappe.flags.warehouse_account_map = {}
        se = frappe.new_doc("Stock Entry")
        se.stock_entry_type = "Material Transfer"
        se.purpose = "Material Transfer"
        se.posting_date = date
        se.posting_time = frappe.utils.nowtime()
        se.company = company
        
        for item in items:
            se.append("items", {
                "item_code": item.get("item_code"),
                "qty": item.get("qty"),
                "s_warehouse": s_wh,
                "t_warehouse": t_wh,
                "cost_center": getattr(lender_doc, 'cost_center', None) or frappe.defaults.get_user_default("Cost Center")
            })
            
        se.flags.ignore_permissions = True
        se.insert(ignore_permissions=True)
        se.submit()
        
        doc.db_set("stock_entry", se.name)
        doc.db_set("approved_by", frappe.session.user)
        doc.db_set("approved_at", frappe.utils.now_datetime())
        frappe.db.commit()
        return {
            "name": doc.name,
            "status": "Pending Return",
            "message": f"Recorded! Stock transferred from {station} store to {borrowing_station} store."
        }
        
    # Case 3: External Partner (Receipt or Issue)
    frappe.flags.warehouse_account_map = {}
    se = frappe.new_doc("Stock Entry")
    se.posting_date = date
    se.company = company
    
    if b_type == "Borrowed In":
        se.stock_entry_type = "Material Receipt"
        for item in items:
            se.append("items", {
                "item_code": item.get("item_code"),
                "qty": item.get("qty"),
                "t_warehouse": store_warehouse
            })
    else: # Borrowed Out
        se.stock_entry_type = "Material Transfer"
        transit_warehouse = get_or_create_transit_warehouse(station, company)
        for item in items:
            se.append("items", {
                "item_code": item.get("item_code"),
                "qty": item.get("qty"),
                "s_warehouse": store_warehouse,
                "t_warehouse": transit_warehouse
            })
            
    se.insert(ignore_permissions=True)
    se.submit()
    
    doc.db_set("stock_entry", se.name)
    frappe.db.commit()
    return {
        "name": doc.name,
        "status": "Pending Return",
        "message": f"Successfully recorded {b_type}."
    }

@frappe.whitelist()
def approve_inter_station_borrow(docname):
    """
    Called by the Lending Station manager to approve a Borrowed In request from another station.
    Creates a Stock Entry (Material Transfer) from Lending Station's store to Borrowing Station's store.
    """
    import frappe
    ensure_borrowed_product_schema()
    
    doc = frappe.get_doc("Borrowed Product", docname)
    if doc.status != "Pending Approval":
        frappe.throw(f"Record {docname} is not in 'Pending Approval' status (Current: {doc.status}).")
        
    if not getattr(doc, "is_inter_station", 0) or not doc.lending_station or not doc.borrowing_station:
        frappe.throw("This record is not configured as an Inter-Station transaction.")
        
    lender_doc = frappe.get_doc("Fuel Station", doc.lending_station)
    borrower_doc = frappe.get_doc("Fuel Station", doc.borrowing_station)
    
    s_wh = lender_doc.default_store_warehouse
    t_wh = borrower_doc.default_store_warehouse
    
    if not s_wh:
        frappe.throw(f"Lending station ({doc.lending_station}) does not have a Default Store Warehouse configured.")
    if not t_wh:
        frappe.throw(f"Borrowing station ({doc.borrowing_station}) does not have a Default Store Warehouse configured.")
        
    company = (
        lender_doc.company if hasattr(lender_doc, "company") and lender_doc.company
        else (frappe.db.get_value("Warehouse", s_wh, "company") if s_wh else None)
        or frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )
    
    frappe.flags.warehouse_account_map = {}
    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer"
    se.purpose = "Material Transfer"
    se.posting_date = frappe.utils.nowdate()
    se.posting_time = frappe.utils.nowtime()
    se.company = company
    
    for item in doc.items:
        se.append("items", {
            "item_code": item.item_code,
            "qty": item.qty,
            "s_warehouse": s_wh,
            "t_warehouse": t_wh,
            "cost_center": getattr(lender_doc, 'cost_center', None) or frappe.defaults.get_user_default("Cost Center")
        })
        
    se.flags.ignore_permissions = True
    se.insert(ignore_permissions=True)
    se.submit()
    
    doc.db_set("stock_entry", se.name)
    doc.db_set("status", "Pending Return")
    doc.db_set("approval_status", "Approved")
    doc.db_set("approved_by", frappe.session.user)
    doc.db_set("approved_at", frappe.utils.now_datetime())
    frappe.db.commit()
    
    return {
        "status": "success",
        "message": f"Approved! Stock transferred from {doc.lending_station} to {doc.borrowing_station} (Stock Entry: {se.name}).",
        "stock_entry": se.name
    }

@frappe.whitelist()
def reject_inter_station_borrow(docname, reason=None):
    """
    Called by the Lending Station manager to reject a Borrowed In request.
    """
    import frappe
    ensure_borrowed_product_schema()
    
    doc = frappe.get_doc("Borrowed Product", docname)
    if doc.status != "Pending Approval":
        frappe.throw(f"Record {docname} is not in 'Pending Approval' status.")
        
    doc.db_set("status", "Rejected")
    doc.db_set("approval_status", "Rejected")
    doc.db_set("rejected_by", frappe.session.user)
    doc.db_set("rejected_at", frappe.utils.now_datetime())
    if reason:
        doc.db_set("rejection_reason", reason)
    frappe.db.commit()
    
    return {
        "status": "success",
        "message": f"Request {docname} has been rejected."
    }

@frappe.whitelist()
def get_borrowed_products_counts(station=None):
    import frappe
    ensure_borrowed_product_schema()
    
    st_filter = ""
    params = {}
    if station and station not in ("ALL", "All Stations", ""):
        st_filter = "AND (bp.station = %(station)s OR (bp.is_inter_station = 1 AND (bp.lending_station = %(station)s OR bp.borrowing_station = %(station)s)))"
        params["station"] = station
        
    approval_filter = ""
    approval_params = {}
    if station and station not in ("ALL", "All Stations", ""):
        approval_filter = "AND bp.is_inter_station = 1 AND bp.lending_station = %(station)s"
        approval_params["station"] = station
    else:
        approval_filter = "AND bp.is_inter_station = 1"
        
    pending_approvals = frappe.db.sql(f"""
        SELECT COUNT(*) as count 
        FROM `tabBorrowed Product` bp 
        WHERE bp.status = 'Pending Approval' {approval_filter}
    """, approval_params, as_dict=True)[0].count
    
    pending_returns = frappe.db.sql(f"""
        SELECT COUNT(*) as count 
        FROM `tabBorrowed Product` bp 
        WHERE bp.status = 'Pending Return' {st_filter}
    """, params, as_dict=True)[0].count
    
    return {
        "pending_approvals": pending_approvals,
        "pending_returns": pending_returns
    }

@frappe.whitelist()
def get_borrowed_products(station=None, status="All", from_date=None, to_date=None, counterparty=None, filter_scope=None, limit=None):
    import frappe
    ensure_borrowed_product_schema()
    
    where_clauses = ["1=1"]
    params = {}
    
    if station and station not in ("ALL", "All Stations", ""):
        where_clauses.append("(bp.station = %(station)s OR (bp.is_inter_station = 1 AND (bp.lending_station = %(station)s OR bp.borrowing_station = %(station)s)))")
        params["station"] = station
        
    if status and status != "All":
        where_clauses.append("bp.status = %(status)s")
        params["status"] = status
        
    if filter_scope == "inter_station":
        where_clauses.append("bp.is_inter_station = 1")
    elif filter_scope == "external":
        where_clauses.append("(bp.is_inter_station IS NULL OR bp.is_inter_station = 0)")
        
    if from_date and to_date:
        where_clauses.append("bp.date BETWEEN %(from_date)s AND %(to_date)s")
        params["from_date"] = from_date
        params["to_date"] = to_date
    elif from_date:
        where_clauses.append("bp.date >= %(from_date)s")
        params["from_date"] = from_date
    elif to_date:
        where_clauses.append("bp.date <= %(to_date)s")
        params["to_date"] = to_date
        
    if counterparty:
        where_clauses.append("(bp.counterparty LIKE %(counterparty)s OR bp.lending_station LIKE %(counterparty)s OR bp.borrowing_station LIKE %(counterparty)s)")
        params["counterparty"] = f"%{counterparty}%"
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or counterparty or (status and status != "All")) else 50)
    
    where_sql = " AND ".join(where_clauses)
    records = frappe.db.sql(f"""
        SELECT 
            bp.name, bp.station, bp.date, bp.return_date, bp.counterparty, bp.type, 
            bp.status, bp.memo, bp.stock_entry, bp.return_stock_entry,
            bp.is_inter_station, bp.lending_station, bp.borrowing_station,
            bp.approval_status, bp.approved_by, bp.approved_at, bp.rejected_by, bp.rejected_at, bp.rejection_reason
        FROM `tabBorrowed Product` bp
        WHERE {where_sql}
        ORDER BY bp.date desc, bp.creation desc
        LIMIT {limit_num}
    """, params, as_dict=True)
    
    if records:
        names = [r.name for r in records]
        all_items = frappe.get_all("Borrowed Product Item",
            filters={"parent": ["in", names]},
            fields=["parent", "item_code", "qty"]
        )
        item_codes = list(set([i.item_code for i in all_items if i.item_code]))
        item_name_map = {}
        if item_codes:
            item_data = frappe.get_all("Item", filters={"name": ["in", item_codes]}, fields=["name", "item_name"])
            item_name_map = {d.name: (d.item_name or d.name) for d in item_data}

        items_map = {}
        for item in all_items:
            item["item_name"] = item_name_map.get(item.item_code, item.item_code)
            items_map.setdefault(item.parent, []).append(item)
            
        for r in records:
            r["items"] = items_map.get(r.name, [])
            if not r.get("return_date") and r.get("return_stock_entry"):
                r["return_date"] = frappe.db.get_value("Stock Entry", r["return_stock_entry"], "posting_date")
            if r.get("return_date"):
                r["return_date"] = str(r["return_date"])
            if r.get("date"):
                r["date"] = str(r["date"])
            if r.get("approved_at"):
                r["approved_at"] = str(r["approved_at"])
        
    return records




def create_counterparty_doctype():
    import frappe
    if not frappe.db.exists("DocType", "Borrowing Counterparty"):
        doc = frappe.get_doc({
            "doctype": "DocType",
            "name": "Borrowing Counterparty",
            "module": "Fuel Management",
            "custom": 1,
            "autoname": "field:counterparty_name",
            "fields": [
                {"fieldname": "counterparty_name", "label": "Counterparty Name", "fieldtype": "Data", "reqd": 1, "unique": 1, "in_list_view": 1}
            ]
        })
        doc.insert()
        print("Created Borrowing Counterparty")
    else:
        print("Borrowing Counterparty already exists")
        
    frappe.db.commit()

@frappe.whitelist()
def get_borrowing_counterparties():
    import frappe
    cps = frappe.get_all("Borrowing Counterparty", fields=["name as value", "counterparty_name as label"])
    try:
        stations = frappe.get_all("Fuel Station", fields=["name as value", "station_name as label"])
        existing = set(c["value"] for c in cps)
        for s in stations:
            val = s["value"]
            if val not in existing:
                cps.append({"value": val, "label": f"⛽ Station: {s.get('label') or val}"})
    except Exception:
        pass
    return cps

@frappe.whitelist()
def get_borrowed_product_counterparties(station=None):
    import frappe
    filters = {}
    if station and station not in ("ALL", "All Stations", ""):
        filters["station"] = station
    used = frappe.get_all("Borrowed Product", filters=filters, pluck="counterparty")
    defined = frappe.get_all("Borrowing Counterparty", pluck="counterparty_name")
    try:
        stations = frappe.get_all("Fuel Station", pluck="name")
    except Exception:
        stations = []
    combined = sorted(list(set(filter(None, [str(c).strip() for c in (used + defined + stations)]))))
    return combined

@frappe.whitelist()
def debug_prices():
    import frappe
    prices = frappe.get_all('Item Price', filters={'price_list': 'Standard Selling'}, fields=['item_code', 'price_list_rate'], limit=20)
    return [f"{p.item_code}: {p.price_list_rate}" for p in prices]

@frappe.whitelist()
def get_item_forecourt_balance(station_id, item_code):
    from frappe.utils import flt
    if not station_id or not item_code:
        return 0.0
    station = frappe.get_doc("Fuel Station", station_id)
    f_warehouse = station.default_forecourt_warehouse
    if not f_warehouse:
        return 0.0
    
    balance = frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": f_warehouse}, "actual_qty")
    return flt(balance)

@frappe.whitelist()
def reload_spa_page():
    import frappe
    frappe.reload_doc("fuel_management", "page", "shift_operation_spa", force=True)
    frappe.db.commit()
    return "Reloaded successfully"

def get_user_permitted_stations(user=None):
    """
    Returns list of allowed station names for user, or None if user has full access (Admin / Executive / Director).
    """
    if not user:
        user = frappe.session.user
    if not user or user in ("Administrator", "Guest"):
        return None
    user_roles = frappe.get_roles(user)
    if any(r in user_roles for r in ("System Manager", "Executive", "Director")):
        return None  # Unrestricted admin
        
    # 1. Check User Permission for 'Fuel Station'
    perms = frappe.db.get_all("User Permission", filters={"user": user, "allow": "Fuel Station"}, pluck="for_value")
    perms = [p for p in perms if p]
    if perms:
        return perms
        
    # 2. Check defaults
    d = frappe.defaults.get_user_default("station", user=user) or frappe.defaults.get_user_default("Fuel Station", user=user)
    if d:
        return [d]
        
    # 3. Check Employee record station
    emp_station = frappe.db.get_value("Employee", {"user_id": user}, "station")
    if emp_station:
        return [emp_station]
        
    return None

def is_customer_permitted_for_user(customer_id, user=None):
    if not customer_id:
        return False
    allowed_stations = get_user_permitted_stations(user=user)
    if not allowed_stations:
        return True  # Unrestricted user
    cust_check = frappe.db.get_value("Customer", customer_id, ["station", "is_shared_customer"], as_dict=True)
    if not cust_check:
        return False
    if cust_check.get("station") in allowed_stations or cust_check.get("is_shared_customer"):
        return True
    has_allowed = frappe.db.sql("""
        SELECT 1 FROM `tabCustomer Allowed Station`
        WHERE parent = %(parent)s AND station IN %(stations)s
        LIMIT 1
    """, {"parent": customer_id, "stations": tuple(allowed_stations)})
    return bool(has_allowed)

@frappe.whitelist()
def get_debtors_data(station=None):
    from frappe.utils import flt
    allowed_stations = get_user_permitted_stations()
    if allowed_stations:
        # User is strictly restricted to their assigned station(s)
        if not station or station in ("ALL", "All Stations", "All Stations (Consolidated)", "None", "null", ""):
            active_stations = allowed_stations
        else:
            station_str = str(station).strip()
            if station_str in allowed_stations:
                active_stations = [station_str]
            else:
                active_stations = allowed_stations
    else:
        # Unrestricted admin / executive
        if station in ("ALL", "All Stations", "All Stations (Consolidated)", "", "None", "null", None):
            active_stations = None
        else:
            active_stations = [str(station).strip()]
    
    # 1. Invoices from Shift Invoices (across ALL stations so customer balances always match statements & aging)
    invoices = frappe.db.sql("""
        SELECT 
            si.customer, 
            SUM(si.amount) as total_invoiced
        FROM 
            `tabShift Invoice` si
        JOIN 
            `tabShift` s ON si.parent = s.name
        WHERE s.docstatus < 2
        GROUP BY 
            si.customer
    """, as_dict=True)
    
    # 2. Payments from Customer Payment (across ALL stations so cross-station payments are always reflected)
    payments = frappe.db.sql("""
        SELECT 
            p.customer, 
            SUM(p.amount) as total_paid, 
            MAX(p.date) as last_payment_date
        FROM 
            `tabCustomer Payment` p
        WHERE p.docstatus < 2
        GROUP BY 
            p.customer
    """, as_dict=True)
    
    # 3. GL balances (excluding Shift Closure JEs)
    gl_balances = frappe.db.sql("""
        SELECT 
            party as customer,
            SUM(debit) as total_debit,
            SUM(credit) as total_credit
        FROM `tabGL Entry`
        WHERE party_type = 'Customer' AND is_cancelled = 0
        AND (remarks IS NULL OR (remarks NOT LIKE '%%Shift Closure Accounting%%' AND remarks NOT LIKE '%%Customer Payment Reference%%'))
        GROUP BY party
    """, as_dict=True)
    
    if active_stations:
        all_customers = frappe.db.sql("""
            SELECT c.name, c.customer_name, c.credit_limit, c.email_id, c.mobile_no, c.primary_address, c.disabled, c.station, c.is_shared_customer
            FROM `tabCustomer` c
            WHERE c.disabled = 0 
              AND (
                c.station IN %(active_stations)s 
                OR c.name IN (
                    SELECT parent FROM `tabCustomer Allowed Station`
                    WHERE station IN %(active_stations)s AND parenttype = 'Customer'
                )
                OR (
                    IFNULL(c.is_shared_customer, 0) = 1
                    AND c.name IN (
                        SELECT DISTINCT si.customer FROM `tabShift Invoice` si
                        JOIN `tabShift` s ON si.parent = s.name
                        WHERE s.docstatus < 2 AND s.station IN %(active_stations)s
                    )
                )
              )
            ORDER BY c.customer_name asc
        """, {"active_stations": tuple(active_stations)}, as_dict=True)
    else:
        all_customers = frappe.db.sql("""
            SELECT name, customer_name, credit_limit, email_id, mobile_no, primary_address, disabled, station, is_shared_customer
            FROM `tabCustomer`
            WHERE disabled = 0
            ORDER BY customer_name asc
        """, as_dict=True)
    
    customer_map = {c.name: c for c in all_customers}
    payment_map = {p.customer: p for p in payments}
    invoice_map = {i.customer: i for i in invoices}
    gl_map = {g.customer: flt(g.total_debit) - flt(g.total_credit) for g in gl_balances}
    
    all_cust_keys = set(customer_map.keys())
    if not active_stations:
        for inv in invoices:
            if inv.customer:
                all_cust_keys.add(inv.customer)
        for pay in payments:
            if pay.customer:
                all_cust_keys.add(pay.customer)
        for gl in gl_balances:
            if gl.customer:
                all_cust_keys.add(gl.customer)
            
    # Station-by-station breakdown map
    inv_by_stn = frappe.db.sql("""
        SELECT 
            si.customer,
            s.station,
            SUM(si.amount) as invoiced
        FROM `tabShift Invoice` si
        JOIN `tabShift` s ON si.parent = s.name
        WHERE s.docstatus < 2
        GROUP BY si.customer, s.station
    """, as_dict=True)

    pay_by_stn = frappe.db.sql("""
        SELECT 
            p.customer,
            COALESCE(s.station, c.station, 'RUBIS POA PLACE') as station,
            SUM(p.amount) as paid
        FROM `tabCustomer Payment` p
        LEFT JOIN `tabShift` s ON p.shift = s.name
        LEFT JOIN `tabCustomer` c ON p.customer = c.name
        WHERE p.docstatus < 2
        GROUP BY p.customer, COALESCE(s.station, c.station, 'RUBIS POA PLACE')
    """, as_dict=True)

    cust_stn_map = {}
    for item in inv_by_stn:
        c = item.customer
        st = item.station
        if not c or not st:
            continue
        cust_stn_map.setdefault(c, {}).setdefault(st, {'invoiced': 0.0, 'paid': 0.0, 'balance': 0.0})
        cust_stn_map[c][st]['invoiced'] += flt(item.invoiced)
        cust_stn_map[c][st]['balance'] += flt(item.invoiced)

    for item in pay_by_stn:
        c = item.customer
        st = item.station
        if not c or not st:
            continue
        cust_stn_map.setdefault(c, {}).setdefault(st, {'invoiced': 0.0, 'paid': 0.0, 'balance': 0.0})
        cust_stn_map[c][st]['paid'] += flt(item.paid)
        cust_stn_map[c][st]['balance'] -= flt(item.paid)

    # Resolve GL / Opening Journal Entries by cost_center / remarks to their actual station
    station_cc_map = _build_station_cc_map()
    gl_by_stn_rows = frappe.db.sql("""
        SELECT party as customer, cost_center, remarks, SUM(debit - credit) as net_amt
        FROM `tabGL Entry`
        WHERE party_type = 'Customer'
          AND is_cancelled = 0
          AND (remarks IS NULL OR (remarks NOT LIKE '%%Shift Closure Accounting%%' AND remarks NOT LIKE '%%Customer Payment Reference%%'))
        GROUP BY party, cost_center, remarks
    """, as_dict=True)
    gl_stn_assigned = {}
    for gr in gl_by_stn_rows:
        c = gr.customer
        amt = flt(gr.net_amt)
        if not c or abs(amt) < 0.005:
            continue
        resolved_st = _resolve_station_from_gl(gr.cost_center, gr.remarks, station_cc_map)
        gl_stn_assigned.setdefault(c, []).append((resolved_st, amt))

    results = []
    
    for cust in all_cust_keys:
        c_info = customer_map.get(cust, {})
        c_name = c_info.get('customer_name') if isinstance(c_info, dict) else cust
        credit_limit = flt(c_info.get('credit_limit') or 0.0) if isinstance(c_info, dict) else 0.0
        
        inv = invoice_map.get(cust, {})
        pay = payment_map.get(cust, {})
        opening_balance = gl_map.get(cust, 0.0)
        
        total_invoiced = flt(inv.get('total_invoiced', 0))
        total_paid = flt(pay.get('total_paid', 0))
        last_payment_date = pay.get('last_payment_date', None)
        
        balance = opening_balance + total_invoiced - total_paid
        
        status = 'Safe'
        if credit_limit > 0:
            if balance >= credit_limit:
                status = 'Overdue'
            elif balance >= 0.8 * credit_limit:
                status = 'Near Limit'
        elif balance > 0:
            status = 'Near Limit'
        elif balance < 0:
            status = 'In Advance'
        else:
            status = 'Settled'
            
        # Station breakdown for this customer
        stn_dict = cust_stn_map.get(cust, {})
        primary_st = c_info.get('station') or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
        if cust in gl_stn_assigned:
            for resolved_st, amt in gl_stn_assigned[cust]:
                target_st = resolved_st or primary_st
                stn_dict.setdefault(target_st, {'invoiced': 0.0, 'paid': 0.0, 'balance': 0.0})
                stn_dict[target_st]['balance'] += amt
        elif opening_balance != 0:
            stn_dict.setdefault(primary_st, {'invoiced': 0.0, 'paid': 0.0, 'balance': 0.0})
            stn_dict[primary_st]['balance'] += opening_balance

        stn_list = []
        for s_name, s_vals in stn_dict.items():
            stn_list.append({
                'station': s_name,
                'invoiced': round(s_vals['invoiced'], 2),
                'paid': round(s_vals['paid'], 2),
                'balance': round(s_vals['balance'], 2)
            })
        stn_list.sort(key=lambda x: -x['balance'])
            
        results.append({
            'id': cust,
            'name': c_name or cust,
            'fleet_id': cust, 
            'station': c_info.get('station') or '',
            'is_shared_customer': c_info.get('is_shared_customer') or 0,
            'last_payment_date': str(last_payment_date) if last_payment_date else '',
            'total_invoiced': round(total_invoiced, 2),
            'total_paid': round(total_paid, 2),
            'opening_balance': round(opening_balance, 2),
            'balance': round(balance, 2),
            'status': status,
            'credit_limit': credit_limit,
            'station_breakdown': stn_list
        })
        
    results.sort(key=lambda x: (x['balance'] == 0, -x['balance'], x['name']))
    return results

@frappe.whitelist()
def get_customer_vehicles(customer):
    if not customer:
        return []
    
    res = []
    seen = set()
    
    # 1. Registered vehicles from Customer Vehicle table
    if frappe.db.exists("DocType", "Customer Vehicle"):
        vehicles = frappe.get_all(
            "Customer Vehicle",
            filters={"parent": customer, "parenttype": "Customer", "is_active": 1},
            fields=["vehicle_registration", "vehicle_model", "driver_name", "driver_phone", "fuel_product"],
            order_by="idx asc"
        )
        for v in vehicles:
            plate = (v.vehicle_registration or "").strip().upper()
            if plate and plate not in seen:
                seen.add(plate)
                desc = plate
                if v.vehicle_model:
                    desc += f" ({v.vehicle_model})"
                if v.driver_name:
                    desc += f" - {v.driver_name}"
                res.append({
                    "plate": plate,
                    "label": desc,
                    "driver": v.driver_name or "",
                    "model": v.vehicle_model or "",
                    "fuel_product": v.fuel_product or ""
                })
                
    # 2. Historical plates from Shift Invoice
    past = frappe.db.sql("""
        SELECT DISTINCT vehicle_registration
        FROM `tabShift Invoice`
        WHERE customer = %s AND vehicle_registration IS NOT NULL AND vehicle_registration != ''
        LIMIT 50
    """, (customer,), as_dict=True)
    for p in past:
        plate = (p.vehicle_registration or "").strip().upper()
        if plate and plate not in seen:
            seen.add(plate)
            res.append({
                "plate": plate,
                "label": plate,
                "driver": "",
                "model": "",
                "fuel_product": ""
            })
            
    return res

@frappe.whitelist()
def register_customer_vehicle(customer, vehicle_registration, fuel_product=None, driver_name=None, vehicle_model=None):
    if not customer or not vehicle_registration:
        return {"status": "skipped", "message": "Missing customer or vehicle registration"}
        
    plate = vehicle_registration.strip().upper()
    if not plate:
        return {"status": "skipped", "message": "Empty plate"}
        
    if not frappe.db.exists("Customer", customer):
        return {"status": "error", "message": f"Customer '{customer}' not found"}
        
    existing = frappe.db.sql("""
        SELECT name, is_active FROM `tabCustomer Vehicle`
        WHERE parent = %s AND parenttype = 'Customer'
        AND UPPER(TRIM(vehicle_registration)) = %s
    """, (customer, plate), as_dict=True)
    
    if existing:
        if not existing[0].get("is_active"):
            frappe.db.set_value("Customer Vehicle", existing[0]["name"], "is_active", 1)
            frappe.db.commit()
        return {"status": "exists", "plate": plate, "vehicles": get_customer_vehicles(customer)}
        
    try:
        # Re-check in case another request just created it
        recheck = frappe.db.sql("""
            SELECT name, is_active FROM `tabCustomer Vehicle`
            WHERE parent = %s AND parenttype = 'Customer'
            AND UPPER(TRIM(vehicle_registration)) = %s
        """, (customer, plate), as_dict=True)
        if recheck:
            if not recheck[0].get("is_active"):
                frappe.db.set_value("Customer Vehicle", recheck[0]["name"], "is_active", 1)
                frappe.db.commit()
            return {"status": "exists", "plate": plate, "vehicles": get_customer_vehicles(customer)}

        if fuel_product and not frappe.db.exists("Item", fuel_product):
            fuel_product = None
            
        max_idx = frappe.db.sql("SELECT COALESCE(MAX(idx), 0) FROM `tabCustomer Vehicle` WHERE parent=%s", (customer,))[0][0] or 0
        child_doc = frappe.get_doc({
            "doctype": "Customer Vehicle",
            "parent": customer,
            "parenttype": "Customer",
            "parentfield": "customer_vehicles",
            "idx": max_idx + 1,
            "vehicle_registration": plate,
            "vehicle_model": vehicle_model or None,
            "driver_name": driver_name or None,
            "fuel_product": fuel_product or None,
            "is_active": 1,
            "notes": "Auto-registered from Shift Invoice"
        })
        child_doc.insert(ignore_permissions=True)
        frappe.db.commit()
        
        return {
            "status": "success",
            "plate": plate,
            "message": f"Vehicle {plate} added to {customer}",
            "vehicles": get_customer_vehicles(customer)
        }
    except Exception as e:
        frappe.log_error(title="Customer Vehicle Registration Error", message=f"Error registering vehicle {plate} for {customer}: {e}")
        return {"status": "error", "message": str(e), "vehicles": get_customer_vehicles(customer)}


@frappe.whitelist()
def get_station_customers(station=None):
    allowed_stations = get_user_permitted_stations()
    if allowed_stations:
        if not station or station in ("ALL", "All Stations", "All Stations (Consolidated)", "None", "null", ""):
            active_stations = allowed_stations
        else:
            station_str = str(station).strip()
            if station_str in allowed_stations:
                active_stations = [station_str]
            else:
                active_stations = allowed_stations
    else:
        if station in ("ALL", "All Stations", "All Stations (Consolidated)", "", "None", "null", None):
            active_stations = None
        else:
            active_stations = [str(station).strip()]

    cond = ""
    params = {}
    if active_stations:
        cond = """AND (
            c.station IN %(active_stations)s 
            OR IFNULL(c.is_shared_customer, 0) = 1
            OR c.name IN (
                SELECT parent FROM `tabCustomer Allowed Station`
                WHERE station IN %(active_stations)s AND parenttype = 'Customer'
            )
        )"""
        params["active_stations"] = tuple(active_stations)
    sql = f"""
        SELECT c.name, c.customer_name, c.station, c.is_shared_customer, c.credit_limit
        FROM `tabCustomer` c
        WHERE c.disabled = 0
        {cond}
        ORDER BY c.customer_name ASC
    """
    return frappe.db.sql(sql, params, as_dict=True)

def _build_station_cc_map():
    """Return {'by_cc': {cc_lower: station_name}, 'stations': [station_name, ...]} from Fuel Station."""
    has_cc = frappe.db.has_column("Fuel Station", "cost_center")
    fields = ["name", "cost_center"] if has_cc else ["name"]
    rows = frappe.get_all("Fuel Station", fields=fields)
    by_cc = {}
    stations = []
    for r in rows:
        st_name = r.get("name")
        if not st_name:
            continue
        stations.append(st_name)
        cc = (r.get("cost_center") or "").strip()
        if cc:
            by_cc[cc.lower()] = st_name
    return {"by_cc": by_cc, "stations": stations}


def _resolve_station_from_gl(cost_center, remarks, station_cc_map):
    """Infer Fuel Station name from a GL Entry's cost_center or remarks."""
    cc_str = (cost_center or "").strip()
    cc_l = cc_str.lower()
    if cc_l and cc_l in station_cc_map.get("by_cc", {}):
        return station_cc_map["by_cc"][cc_l]

    haystack = f"{cc_str} {remarks or ''}".lower()
    if haystack.strip():
        for st in station_cc_map.get("stations", []):
            st_l = st.lower()
            if st_l in haystack:
                return st
            # Also match distinctive token like 'galana', 'litein', 'poa place'
            for tok in ("galana", "litein", "poa place"):
                if tok in st_l and tok in haystack:
                    return st
    return ""


@frappe.whitelist()
def get_customer_transactions(customer_id=None, customer=None, **kwargs):
    cust_id = customer_id or customer or kwargs.get('customer') or kwargs.get('customer_id')
    if not cust_id:
        return []
    if not is_customer_permitted_for_user(cust_id):
        frappe.throw(frappe._("You do not have permission to view transactions for this customer as they belong to another station."), frappe.PermissionError)
    from frappe.utils import flt
    
    # 1. GL entries
    gl_entries = frappe.db.sql("""
        SELECT 
            posting_date as date,
            voucher_type as ref_type,
            voucher_no as reference,
            remarks as description,
            cost_center,
            debit,
            credit
        FROM `tabGL Entry`
        WHERE party_type = 'Customer' 
        AND party = %s 
        AND is_cancelled = 0
        AND (remarks IS NULL OR (remarks NOT LIKE '%%Shift Closure Accounting%%' AND remarks NOT LIKE '%%Customer Payment Reference%%'))
        ORDER BY posting_date ASC, creation ASC
    """, cust_id, as_dict=True)
    station_cc_map = _build_station_cc_map()
    
    # 2. Shift Invoices
    shift_invoices = frappe.db.sql("""
        SELECT 
            s.shift_date as date,
            s.station,
            si.name as reference,
            'Shift Invoice' as ref_type,
            si.vehicle_registration,
            si.purchase_order,
            si.item,
            si.quantity,
            si.rate,
            si.entry_number,
            si.csa,
            IFNULL(e.employee_name, si.csa) as csa_name,
            si.amount as debit,
            0.0 as credit,
            si.creation
        FROM `tabShift Invoice` si
        JOIN `tabShift` s ON si.parent = s.name
        LEFT JOIN `tabEmployee` e ON (si.csa = e.name OR si.csa = e.user_id)
        WHERE si.customer = %s AND s.docstatus < 2
        ORDER BY s.shift_date ASC, si.creation ASC
    """, cust_id, as_dict=True)
    
    # 3. Customer Payments
    payments = frappe.db.sql("""
        SELECT 
            p.date,
            s.station,
            p.name as reference,
            'Customer Payment' as ref_type,
            p.mode_of_payment,
            p.trans_no,
            p.csa,
            IFNULL(e.employee_name, p.csa) as csa_name,
            p.memo,
            0.0 as debit,
            p.amount as credit,
            p.creation
        FROM `tabCustomer Payment` p
        LEFT JOIN `tabShift` s ON p.shift = s.name
        LEFT JOIN `tabEmployee` e ON (p.csa = e.name OR p.csa = e.user_id)
        WHERE p.customer = %s AND p.docstatus < 2
        ORDER BY p.date ASC, p.creation ASC
    """, cust_id, as_dict=True)
    
    all_raw = []
    
    for g in gl_entries:
        gl_station = _resolve_station_from_gl(g.get('cost_center'), g.get('description'), station_cc_map)
        all_raw.append({
            'date': str(g.date),
            'station': gl_station,
            'ref_type': g.ref_type or 'GL Entry',
            'voucher_type': g.ref_type or 'GL Entry',
            'reference': g.reference or '',
            'reference_no': g.reference or '',
            'description': g.description or g.reference or 'General Ledger Entry',
            'type': 'GL Entry',
            'debit': flt(g.debit),
            'credit': flt(g.credit),
            'sort_key': f"{g.date}_1"
        })
        
    for si in shift_invoices:
        desc_parts = []
        if si.vehicle_registration:
            desc_parts.append(f"Veh: {si.vehicle_registration}")
        if si.item:
            qty_str = f"{flt(si.quantity):,.1f}L" if si.quantity else ""
            rate_str = f"@ KES {flt(si.rate):,.2f}" if si.rate else ""
            desc_parts.append(f"{si.item} ({qty_str} {rate_str})".strip())
        if si.purchase_order:
            desc_parts.append(f"PO: {si.purchase_order}")
        csa_display = si.csa_name or si.csa or ''
        if csa_display:
            desc_parts.append(f"CSA: {csa_display}")
            
        desc = " | ".join(desc_parts) if desc_parts else "Fuel Sale Invoice"
        
        all_raw.append({
            'date': str(si.date),
            'station': si.station or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or ""),
            'ref_type': 'Shift Invoice',
            'voucher_type': 'Shift Invoice',
            'reference': si.reference,
            'reference_no': si.entry_number or si.reference,
            'entry_number': si.entry_number or '',
            'vehicle_registration': si.vehicle_registration or '',
            'item': si.item or '',
            'quantity': flt(si.quantity),
            'rate': flt(si.rate),
            'csa': csa_display,
            'csa_id': si.csa or '',
            'purchase_order': si.purchase_order or '',
            'description': desc,
            'type': 'Invoice',
            'debit': flt(si.debit),
            'credit': 0.0,
            'sort_key': f"{si.date}_2"
        })
        
    for p in payments:
        desc_parts = []
        if p.mode_of_payment:
            desc_parts.append(f"Mode: {p.mode_of_payment}")
        if p.trans_no:
            desc_parts.append(f"Ref: {p.trans_no}")
        if p.memo:
            desc_parts.append(f"Memo: {p.memo}")
        csa_display = p.csa_name or p.csa or ''
        if csa_display:
            desc_parts.append(f"Received By: {csa_display}")
            
        desc = " | ".join(desc_parts) if desc_parts else "Payment Received"
        
        all_raw.append({
            'date': str(p.date),
            'station': p.station or '',
            'ref_type': 'Customer Payment',
            'voucher_type': 'Customer Payment',
            'reference': p.reference,
            'reference_no': p.trans_no or p.reference,
            'trans_no': p.trans_no or '',
            'mode_of_payment': p.mode_of_payment or '',
            'csa': csa_display,
            'csa_id': p.csa or '',
            'memo': p.memo or '',
            'description': desc,
            'type': 'Payment',
            'debit': 0.0,
            'credit': flt(p.credit),
            'sort_key': f"{p.date}_3"
        })
        
    all_raw.sort(key=lambda x: x['sort_key'])
    return all_raw

def compute_customer_aging_buckets(txns, as_of_date, balance=None, credit_days=0):
    """
    Shared FIFO aging calculation used by Debtors Aging Analysis, Customer Statement,
    and Statement PDF so aging buckets and total balances are always 100% identical.
    """
    from frappe.utils import getdate, flt, cint, add_days

    as_of_dt = getdate(as_of_date)
    credit_days = cint(credit_days or 0)

    # Filter to transactions on or before as_of_date and sort chronologically
    filtered_txns = []
    for t in (txns or []):
        t_date = t.get('date')
        if not t_date:
            filtered_txns.append(t)
        elif getdate(t_date) <= as_of_dt:
            filtered_txns.append(t)

    filtered_txns = sorted(
        filtered_txns,
        key=lambda x: (str(x.get('date', '')), str(x.get('sort_key', '')))
    )

    running = 0.0
    last_zero_idx = -1
    last_zero_date = None
    surplus_credit_at_zero = 0.0

    for idx, t in enumerate(filtered_txns):
        deb = flt(t.get('debit', 0.0))
        cred = flt(t.get('credit', 0.0))
        running += (deb - cred)
        if running <= 0.005:
            last_zero_idx = idx
            last_zero_date = t.get('date')
            surplus_credit_at_zero = abs(running) if running < 0 else 0.0

    target_balance = round(flt(running), 2) if balance is None else round(flt(balance), 2)

    b_0_30 = 0.0
    b_31_60 = 0.0
    b_61_90 = 0.0
    b_91_120 = 0.0
    b_120_plus = 0.0

    earliest_unpaid_date = None
    earliest_unpaid_days = 0
    unpaid_invoices_count = 0

    if target_balance > 0:
        subsequent_txns = filtered_txns[last_zero_idx + 1:] if last_zero_idx >= 0 else filtered_txns
        debits = [t for t in subsequent_txns if flt(t.get('debit', 0.0)) > 0]
        credits = [t for t in subsequent_txns if flt(t.get('credit', 0.0)) > 0]

        avail_credits = surplus_credit_at_zero + sum(flt(t.get('credit', 0.0)) for t in credits)
        rem_credits = avail_credits

        unpaid_invoices = []
        for deb in debits:
            deb_amt = flt(deb.get('debit', 0.0))
            if rem_credits >= deb_amt:
                rem_credits -= deb_amt
            else:
                unpaid_amt = deb_amt - rem_credits
                rem_credits = 0.0

                inv_date = getdate(deb.get('date') or as_of_dt)
                due_date = add_days(inv_date, credit_days)
                days_old = max(0, (as_of_dt - due_date).days)

                unpaid_invoices.append({
                    'date': str(deb.get('date')),
                    'amount': unpaid_amt,
                    'days_old': days_old,
                    'reference': deb.get('reference')
                })

                if days_old <= 30:
                    b_0_30 += unpaid_amt
                elif days_old <= 60:
                    b_31_60 += unpaid_amt
                elif days_old <= 90:
                    b_61_90 += unpaid_amt
                elif days_old <= 120:
                    b_91_120 += unpaid_amt
                else:
                    b_120_plus += unpaid_amt

        unpaid_invoices_count = len(unpaid_invoices)
        if unpaid_invoices:
            earliest_unpaid_date = unpaid_invoices[0]['date']
            earliest_unpaid_days = unpaid_invoices[0]['days_old']

        # Reconcile any residual opening/rounding difference so bucket sum == target_balance exactly
        alloc_total = b_0_30 + b_31_60 + b_61_90 + b_91_120 + b_120_plus
        unalloc_diff = round(target_balance - alloc_total, 2)
        if unalloc_diff > 0.005:
            b_120_plus += unalloc_diff
        elif unalloc_diff < -0.005:
            # Reduce from oldest buckets first if target_balance is smaller than allocated debits
            excess = abs(unalloc_diff)
            for b_name in ('120+', '91-120', '61-90', '31-60', '0-30'):
                if excess <= 0:
                    break
                if b_name == '120+':
                    ded = min(b_120_plus, excess); b_120_plus -= ded; excess -= ded
                elif b_name == '91-120':
                    ded = min(b_91_120, excess); b_91_120 -= ded; excess -= ded
                elif b_name == '61-90':
                    ded = min(b_61_90, excess); b_61_90 -= ded; excess -= ded
                elif b_name == '31-60':
                    ded = min(b_31_60, excess); b_31_60 -= ded; excess -= ded
                elif b_name == '0-30':
                    ded = min(b_0_30, excess); b_0_30 -= ded; excess -= ded
    elif target_balance < 0:
        b_0_30 = target_balance

    b_0_30 = round(b_0_30, 2)
    b_31_60 = round(b_31_60, 2)
    b_61_90 = round(b_61_90, 2)
    b_91_120 = round(b_91_120, 2)
    b_120_plus = round(b_120_plus, 2)

    risk = "Current"
    risk_color = "green"
    if b_120_plus > 0:
        risk = "Critical Overdue (120+ Days)"
        risk_color = "red"
    elif b_91_120 > 0:
        risk = "Critical Overdue (91-120 Days)"
        risk_color = "red"
    elif b_61_90 > 0:
        risk = "Overdue (61-90 Days)"
        risk_color = "orange"
    elif b_31_60 > 0:
        risk = "Watchlist (31-60 Days)"
        risk_color = "amber"
    elif target_balance <= 0:
        risk = "Settled / In Advance"
        risk_color = "emerald"

    return {
        'as_of_date': str(as_of_dt),
        'total_balance': target_balance,
        'current_0_30': b_0_30,
        'aging_31_60': b_31_60,
        'aging_61_90': b_61_90,
        'aging_91_120': b_91_120,
        'aging_120_plus': b_120_plus,
        'bucket_0_30': b_0_30,
        'bucket_31_60': b_31_60,
        'bucket_61_90': b_61_90,
        'bucket_91_120': b_91_120,
        'bucket_120_plus': b_120_plus,
        'last_clean_bill_date': str(last_zero_date) if last_zero_date else None,
        'days_since_clean_bill': (as_of_dt - getdate(last_zero_date)).days if last_zero_date else None,
        'earliest_unpaid_date': earliest_unpaid_date,
        'earliest_unpaid_days': earliest_unpaid_days,
        'unpaid_invoices_count': unpaid_invoices_count,
        'risk_status': risk,
        'risk_color': risk_color
    }


@frappe.whitelist()
def get_detailed_customer_statement(customer_id=None, customer=None, start_date=None, end_date=None, **kwargs):
    from frappe.utils import getdate, nowdate, flt, cint
    cust_id = customer_id or customer or kwargs.get('customer') or kwargs.get('customer_id')
    if not cust_id:
        return {}
        
    if not is_customer_permitted_for_user(cust_id):
        frappe.throw(frappe._("You do not have permission to view statements for this customer as they belong to another station."), frappe.PermissionError)
        
    if not start_date or not end_date:
        today = getdate(nowdate())
        if not start_date:
            start_date = f"{today.year}-{today.month:02d}-01"
        if not end_date:
            end_date = str(today)
            
    # 1. Customer metadata
    cust_doc = frappe.db.get_value("Customer", cust_id, 
        ["name", "customer_name", "tax_id", "email_id", "mobile_no", "primary_address", "credit_limit", "payment_terms"], 
        as_dict=True
    ) or {"name": cust_id, "customer_name": cust_id}
    
    all_raw = get_customer_transactions(cust_id)
    
    opening_bal = 0.0
    period_txns = []
    
    for t in all_raw:
        t_date = t['date']
        if t_date < start_date:
            opening_bal += (t['debit'] - t['credit'])
        elif start_date <= t_date <= end_date:
            period_txns.append(t)
            
    running = opening_bal
    tot_debits = 0.0
    tot_credits = 0.0
    tot_litres = 0.0
    
    for pt in period_txns:
        running += (pt['debit'] - pt['credit'])
        pt['running_balance'] = round(running, 2)
        pt['balance'] = round(running, 2)
        tot_debits += pt['debit']
        tot_credits += pt['credit']
        if pt.get('quantity') and flt(pt.get('quantity')) > 0:
            tot_litres += flt(pt['quantity'])
            
    # Station-by-station breakdown of owed balances
    default_cust_station = cust_doc.get("station") or frappe.db.get_value("Customer", cust_id, "station") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
    station_stats = {}
    for t in all_raw:
        stn = (t.get('station') or default_cust_station).strip()
        if not stn:
            stn = default_cust_station
        if stn not in station_stats:
            station_stats[stn] = {
                'station': stn,
                'opening_balance': 0.0,
                'period_invoiced': 0.0,
                'period_paid': 0.0,
                'period_litres': 0.0,
                'closing_balance': 0.0
            }
        t_date = t['date']
        deb = flt(t.get('debit', 0.0))
        cred = flt(t.get('credit', 0.0))
        qty = flt(t.get('quantity', 0.0))
        
        if t_date < start_date:
            station_stats[stn]['opening_balance'] += (deb - cred)
        elif start_date <= t_date <= end_date:
            station_stats[stn]['period_invoiced'] += deb
            station_stats[stn]['period_paid'] += cred
            station_stats[stn]['period_litres'] += qty

    for stn, sdata in station_stats.items():
        sdata['closing_balance'] = round(sdata['opening_balance'] + sdata['period_invoiced'] - sdata['period_paid'], 2)
        sdata['opening_balance'] = round(sdata['opening_balance'], 2)
        sdata['period_invoiced'] = round(sdata['period_invoiced'], 2)
        sdata['period_paid'] = round(sdata['period_paid'], 2)
        sdata['period_litres'] = round(sdata['period_litres'], 2)
        
    station_breakdown = sorted(list(station_stats.values()), key=lambda x: -x['closing_balance'])

    credit_days = 0
    if cust_doc.get('payment_terms'):
        credit_days = cint(frappe.db.get_value("Payment Terms Template Detail", {"parent": cust_doc.get('payment_terms')}, "credit_days") or 0)
    aging_summary = compute_customer_aging_buckets(all_raw, end_date, balance=round(running, 2), credit_days=credit_days)
        
    return {
        'customer': {
            'id': cust_id,
            'name': cust_doc.get('customer_name') or cust_id,
            'tax_id': cust_doc.get('tax_id') or '',
            'email': cust_doc.get('email_id') or '',
            'phone': cust_doc.get('mobile_no') or '',
            'address': cust_doc.get('primary_address') or '',
            'credit_limit': flt(cust_doc.get('credit_limit') or 0.0)
        },
        'start_date': start_date,
        'end_date': end_date,
        'opening_balance': round(opening_bal, 2),
        'period_debits': round(tot_debits, 2),
        'period_invoices': round(tot_debits, 2),
        'period_credits': round(tot_credits, 2),
        'period_payments': round(tot_credits, 2),
        'period_net': round(tot_debits - tot_credits, 2),
        'total_litres': round(tot_litres, 2),
        'closing_balance': round(running, 2),
        'station_breakdown': station_breakdown,
        'aging': aging_summary,
        'transactions': period_txns
    }

@frappe.whitelist()
def get_debtors_aging_analysis(as_of_date=None, station=None, **kwargs):
    from frappe.utils import getdate, nowdate, flt, cint
    today_dt = getdate(nowdate())
    date_val = as_of_date or kwargs.get('date') or kwargs.get('as_of_date')
    if not date_val:
        as_of_date = today_dt
    else:
        as_of_date = getdate(date_val)
        
    station_val = station or kwargs.get('station')
    debtors = get_debtors_data(station=station_val)
    aging_results = []
    
    tot_current = 0.0
    tot_30_60 = 0.0
    tot_60_90 = 0.0
    tot_90_120 = 0.0
    tot_over_120 = 0.0
    tot_balance = 0.0
    
    for d in debtors:
        cust_id = d['id']
        cust_name = d['name']
        credit_limit = flt(d.get('credit_limit', 0.0))
        
        payment_terms = d.get('payment_terms') or frappe.db.get_value("Customer", cust_id, "payment_terms")
        credit_days = 0
        if payment_terms:
            credit_days = cint(frappe.db.get_value("Payment Terms Template Detail", {"parent": payment_terms}, "credit_days") or 0)
            
        txns = get_customer_transactions(cust_id)
        # When viewing as of today (or future), lock balance to get_debtors_data so Debtors Balances === Aging Analysis
        target_bal = flt(d.get('balance', 0.0)) if as_of_date >= today_dt else None
        ag = compute_customer_aging_buckets(txns, as_of_date, balance=target_bal, credit_days=credit_days)

        tot_current += ag['bucket_0_30']
        tot_30_60 += ag['bucket_31_60']
        tot_60_90 += ag['bucket_61_90']
        tot_90_120 += ag['bucket_91_120']
        tot_over_120 += ag['bucket_120_plus']
        tot_balance += ag['total_balance']

        aging_results.append({
            'id': cust_id,
            'name': cust_name,
            'fleet_id': d.get('fleet_id', cust_id),
            'credit_limit': credit_limit,
            'credit_days': credit_days,
            'last_payment_date': d.get('last_payment_date', ''),
            'last_clean_bill_date': ag['last_clean_bill_date'],
            'days_since_clean_bill': ag['days_since_clean_bill'],
            'earliest_unpaid_date': ag['earliest_unpaid_date'],
            'earliest_unpaid_days': ag['earliest_unpaid_days'],
            'unpaid_invoices_count': ag['unpaid_invoices_count'],
            'total_balance': ag['total_balance'],
            'current_0_30': ag['current_0_30'],
            'aging_31_60': ag['aging_31_60'],
            'aging_61_90': ag['aging_61_90'],
            'aging_91_120': ag['aging_91_120'],
            'aging_120_plus': ag['aging_120_plus'],
            'bucket_0_30': ag['bucket_0_30'],
            'bucket_31_60': ag['bucket_31_60'],
            'bucket_61_90': ag['bucket_61_90'],
            'bucket_91_120': ag['bucket_91_120'],
            'bucket_120_plus': ag['bucket_120_plus'],
            'risk_status': ag['risk_status'],
            'risk_color': ag['risk_color']
        })
        
    aging_results.sort(key=lambda x: x['total_balance'], reverse=True)
    
    totals_bucket = {
        '0-30': round(tot_current, 2),
        '31-60': round(tot_30_60, 2),
        '61-90': round(tot_60_90, 2),
        '91-120': round(tot_90_120, 2),
        '120+': round(tot_over_120, 2),
    }
    
    pcts = {
        '0-30': round((tot_current / tot_balance * 100), 1) if tot_balance > 0 else 0.0,
        '31-60': round((tot_30_60 / tot_balance * 100), 1) if tot_balance > 0 else 0.0,
        '61-90': round((tot_60_90 / tot_balance * 100), 1) if tot_balance > 0 else 0.0,
        '91-120': round((tot_90_120 / tot_balance * 100), 1) if tot_balance > 0 else 0.0,
        '120+': round((tot_over_120 / tot_balance * 100), 1) if tot_balance > 0 else 0.0,
    }
    
    return {
        'as_of_date': str(as_of_date),
        'total_receivables': round(tot_balance, 2),
        'totals_by_bucket': totals_bucket,
        'percentages': pcts,
        'summary': {
            'total_balance': round(tot_balance, 2),
            'total_receivables': round(tot_balance, 2),
            'current_0_30': round(tot_current, 2),
            'aging_31_60': round(tot_30_60, 2),
            'aging_61_90': round(tot_60_90, 2),
            'aging_91_120': round(tot_90_120, 2),
            'aging_120_plus': round(tot_over_120, 2),
            '0-30': round(tot_current, 2),
            '31-60': round(tot_30_60, 2),
            '61-90': round(tot_60_90, 2),
            '91-120': round(tot_90_120, 2),
            '120+': round(tot_over_120, 2),
            'total_debtors_count': len(debtors),
            'overdue_debtors_count': len([r for r in aging_results if (r['bucket_31_60'] + r['bucket_61_90'] + r['bucket_91_120'] + r['bucket_120_plus']) > 0.01])
        },
        'customers': aging_results,
        'rows': aging_results
    }



from frappe.utils import today, add_days, get_first_day, get_last_day, getdate, cint, flt
import re
import json

def clear_homepage_cache(station=None):
    try:
        if station:
            frappe.cache().delete_keys(f"fm_hp_data:{station}:*")
        else:
            frappe.cache().delete_keys("fm_hp_data:*")
    except Exception:
        pass

@frappe.whitelist()
def get_active_shift(station=None):
    if not station:
        return None

    shifts = frappe.db.sql("""
        SELECT name, station, head_csa, shift_template, shift_date, status, creation, report_sent
        FROM `tabShift`
        WHERE status = 'Open' AND station = %s AND docstatus != 2
        ORDER BY creation DESC LIMIT 1
    """, (station,), as_dict=True)
    return shifts[0] if shifts else None

@frappe.whitelist()
def get_homepage_data(station=None, shift_id=None, from_date=None, to_date=None, force_refresh=0):
    """
    Consolidated, ultra-fast endpoint for the homepage.
    Returns Monthly Volume Snapshot (Litres & KGs, not KSh),
    Active / Selected Shift Volumes, Live Tank Levels, 7-Day Trend, and Recent Activity.
    Cached via Redis for instant sub-millisecond retrieval.
    """
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station")
    if not station:
        open_station = frappe.db.sql("""
            SELECT station FROM `tabShift`
            WHERE status = 'Open' AND docstatus != 2
            ORDER BY creation DESC LIMIT 1
        """, pluck=True)
        if open_station and open_station[0]:
            station = open_station[0]
        else:
            station = "RUBIS POA PLACE"
        
    cache_key = f"fm_hp_data:{station}:{shift_id or ''}:{from_date or ''}:{to_date or ''}"
    if not cint(force_refresh):
        try:
            cached = frappe.cache().get_value(cache_key)
            if cached:
                if isinstance(cached, str):
                    return json.loads(cached)
                elif isinstance(cached, dict):
                    return cached
        except Exception:
            pass

    is_date_range = bool(from_date and to_date)
    
    # 1. Context Shift / Period Resolution (Direct fast SQL)
    if is_date_range:
        context_date = f"{from_date} to {to_date}"
        context_shift = "Multiple Shifts"
        context_status = "Date Range"
        context_creation = None
        target_date = from_date
    elif shift_id:
        shift_row = frappe.db.sql("""
            SELECT name, shift_date, creation, status
            FROM `tabShift`
            WHERE name = %s LIMIT 1
        """, (shift_id,), as_dict=True)
        if shift_row:
            shift = shift_row[0]
            context_date = shift.shift_date
            context_shift = shift.name
            context_status = shift.status
            context_creation = shift.creation
            target_date = shift.shift_date
        else:
            context_date = today()
            context_shift = None
            context_status = None
            context_creation = None
            target_date = today()
    else:
        shift_row = frappe.db.sql("""
            SELECT name, shift_date, creation, status
            FROM `tabShift`
            WHERE station = %s AND docstatus != 2
            ORDER BY creation DESC LIMIT 1
        """, (station,), as_dict=True)
        if shift_row:
            shift = shift_row[0]
            context_date = shift.shift_date
            context_shift = shift.name
            context_status = shift.status
            context_creation = shift.creation
            target_date = shift.shift_date
        else:
            context_date = today()
            context_shift = None
            context_status = None
            context_creation = None
            target_date = today()

    # 2. Monthly Volume Snapshot (Litres and KGs for the month)
    target_dt = getdate(target_date)
    start_of_month = get_first_day(target_date)
    end_of_month = get_last_day(target_date)
    month_label = target_dt.strftime("%B %Y")
    
    # Monthly Fuel Volumes (Petrol, Diesel, Total Litres)
    month_fuel_rows = frappe.db.sql("""
        SELECT tank.fuel_product, SUM(child.sales_quantity_electronic) as qty
        FROM `tabPump Meter Reading` child
        JOIN `tabPump Nozzle` nozzle ON child.pump_nozzle = nozzle.name
        JOIN `tabFuel Tank` tank ON nozzle.fuel_tank = tank.name
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s AND parent.shift_date >= %s AND parent.shift_date <= %s AND parent.docstatus != 2
        GROUP BY tank.fuel_product
    """, (station, start_of_month, end_of_month), as_dict=True)
    
    monthly_fuel_breakdown = {}
    monthly_petrol = 0.0
    monthly_diesel = 0.0
    monthly_kerosene = 0.0
    
    for row in month_fuel_rows:
        prod = row.fuel_product or "Unknown"
        qty = float(row.qty or 0.0)
        monthly_fuel_breakdown[prod] = qty
        p_upper = prod.upper()
        if "PETROL" in p_upper or "PMS" in p_upper or "SUPER" in p_upper:
            monthly_petrol += qty
        elif "DIESEL" in p_upper or "AGO" in p_upper:
            monthly_diesel += qty
        elif "KEROSENE" in p_upper or "IK" in p_upper:
            monthly_kerosene += qty
            
    monthly_total_fuel = sum(monthly_fuel_breakdown.values())
    
    # Monthly Lubes, Gas, Filters Volumes and Amounts
    month_inv_rows = frappe.db.sql("""
        SELECT item.item_group, item.item_name, SUM(child.quantity) as qty, SUM(child.amount) as amount
        FROM `tabShift Inventory Sale` child
        JOIN `tabItem` item ON child.item = item.name
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s AND parent.shift_date >= %s AND parent.shift_date <= %s AND parent.docstatus != 2
        GROUP BY item.item_name, item.item_group
    """, (station, start_of_month, end_of_month), as_dict=True)
    
    monthly_lubes_qty = 0.0
    monthly_gas_kgs = 0.0
    monthly_gas_cylinders = 0
    monthly_gas_breakdown = {}
    monthly_filters_qty = 0.0
    monthly_filters_amount = 0.0
    
    for sale in month_inv_rows:
        grp = (sale.item_group or "").lower()
        iname = (sale.item_name or "").lower()
        qty = float(sale.qty or 0.0)
        amt = float(sale.amount or 0.0)
        
        if "filter" in grp or "filter" in iname:
            monthly_filters_qty += qty
            monthly_filters_amount += amt
        elif "lube" in grp or "lubricant" in grp or "oil" in grp:
            match_litres = re.search(r'(\d+(?:\.\d+)?)\s*L', sale.item_name or "", re.IGNORECASE)
            litres_per_unit = float(match_litres.group(1)) if match_litres else 1.0
            monthly_lubes_qty += (qty * litres_per_unit)
        elif "gas" in grp or "lpg" in grp:
            monthly_gas_cylinders += int(qty)
            match = re.search(r'(\d+)KG', sale.item_name or "", re.IGNORECASE)
            kg_per_cyl = int(match.group(1)) if match else 0
            kg_total = qty * kg_per_cyl
            monthly_gas_breakdown[sale.item_name] = monthly_gas_breakdown.get(sale.item_name, 0) + kg_total
            monthly_gas_kgs += kg_total

    # Monthly Greasing Sales
    month_greasing = frappe.db.sql("""
        SELECT 
            SUM(g.total_amount) as total_amount,
            SUM(g.number_of_vehicles) as total_vehicles
        FROM `tabShift Greasing Sale` g
        JOIN `tabShift` s ON g.parent = s.name
        WHERE s.station = %s 
          AND s.shift_date >= %s 
          AND s.shift_date <= %s 
          AND s.docstatus != 2
    """, (station, start_of_month, end_of_month), as_dict=True)
    monthly_greasing_amount = float(month_greasing[0].total_amount or 0.0) if month_greasing and month_greasing[0].total_amount else 0.0
    monthly_greasing_vehicles = int(month_greasing[0].total_vehicles or 0) if month_greasing and month_greasing[0].total_vehicles else 0

    if monthly_greasing_amount == 0.0:
        shift_grease_sum = frappe.db.sql("""
            SELECT SUM(total_greasing_sales) as tot
            FROM `tabShift`
            WHERE station = %s AND shift_date >= %s AND shift_date <= %s AND docstatus != 2
        """, (station, start_of_month, end_of_month), as_dict=True)
        if shift_grease_sum and shift_grease_sum[0] and shift_grease_sum[0].tot:
            monthly_greasing_amount = float(shift_grease_sum[0].tot or 0.0)

    # 3. Current Shift / Selected Period Volume Data
    fuel_breakdown = {}
    if is_date_range:
        fuel_data = frappe.db.sql("""
            SELECT tank.fuel_product, SUM(child.sales_quantity_electronic) as qty
            FROM `tabPump Meter Reading` child
            JOIN `tabPump Nozzle` nozzle ON child.pump_nozzle = nozzle.name
            JOIN `tabFuel Tank` tank ON nozzle.fuel_tank = tank.name
            JOIN `tabShift` parent ON child.parent = parent.name
            WHERE parent.station = %s AND parent.shift_date >= %s AND parent.shift_date <= %s AND parent.docstatus != 2
            GROUP BY tank.fuel_product
        """, (station, from_date, to_date), as_dict=True)
        for row in fuel_data:
            if row.fuel_product:
                fuel_breakdown[row.fuel_product] = float(row.qty or 0.0)
    elif context_shift and context_shift != "Multiple Shifts":
        fuel_data = frappe.db.sql("""
            SELECT tank.fuel_product, SUM(child.sales_quantity_electronic) as qty
            FROM `tabPump Meter Reading` child
            JOIN `tabPump Nozzle` nozzle ON child.pump_nozzle = nozzle.name
            JOIN `tabFuel Tank` tank ON nozzle.fuel_tank = tank.name
            WHERE child.parent = %s
            GROUP BY tank.fuel_product
        """, (context_shift,), as_dict=True)
        for row in fuel_data:
            if row.fuel_product:
                fuel_breakdown[row.fuel_product] = float(row.qty or 0.0)
    
    litres_sold = sum(fuel_breakdown.values())
    
    shift_lubes_qty = 0.0
    shift_gas_kgs = 0.0
    shift_cylinders = 0
    shift_gas_breakdown = {}
    shift_filters_qty = 0.0
    shift_filters_amount = 0.0
    top_selling_item = "None"
    top_selling_qty = 0
    
    inv_sales = []
    if is_date_range:
        inv_sales = frappe.db.sql("""
            SELECT item.item_group, item.item_name, SUM(child.quantity) as qty, SUM(child.amount) as amount
            FROM `tabShift Inventory Sale` child
            JOIN `tabItem` item ON child.item = item.name
            JOIN `tabShift` parent ON child.parent = parent.name
            WHERE parent.station = %s AND parent.shift_date >= %s AND parent.shift_date <= %s AND parent.docstatus != 2
            GROUP BY item.item_name, item.item_group
        """, (station, from_date, to_date), as_dict=True)
    elif context_shift and context_shift != "Multiple Shifts":
        inv_sales = frappe.db.sql("""
            SELECT item.item_group, item.item_name, SUM(child.quantity) as qty, SUM(child.amount) as amount
            FROM `tabShift Inventory Sale` child
            JOIN `tabItem` item ON child.item = item.name
            WHERE child.parent = %s
            GROUP BY item.item_name, item.item_group
        """, (context_shift,), as_dict=True)
        
    if inv_sales:
        for sale in inv_sales:
            group = (sale.item_group or "").lower()
            iname = (sale.item_name or "").lower()
            qty = float(sale.qty or 0.0)
            amt = float(sale.amount or 0.0)
            if "filter" in group or "filter" in iname:
                shift_filters_qty += qty
                shift_filters_amount += amt
            elif "lube" in group or "lubricant" in group or "oil" in group:
                match_litres = re.search(r'(\d+(?:\.\d+)?)\s*L', sale.item_name or "", re.IGNORECASE)
                litres_per_unit = float(match_litres.group(1)) if match_litres else 1.0
                shift_lubes_qty += (qty * litres_per_unit)
            elif "gas" in group or "lpg" in group:
                shift_cylinders += int(qty)
                match = re.search(r'(\d+)KG', sale.item_name or "", re.IGNORECASE)
                kg_per_cyl = int(match.group(1)) if match else 0
                kg_tot = qty * kg_per_cyl
                shift_gas_breakdown[sale.item_name] = shift_gas_breakdown.get(sale.item_name, 0) + kg_tot
                shift_gas_kgs += kg_tot
                
            if qty > top_selling_qty:
                top_selling_qty = qty
                top_selling_item = sale.item_name or ""

    # Shift / Period Greasing Sales
    shift_greasing_amount = 0.0
    shift_greasing_vehicles = 0
    if is_date_range:
        s_g = frappe.db.sql("""
            SELECT SUM(g.total_amount) as total_amount, SUM(g.number_of_vehicles) as total_vehicles
            FROM `tabShift Greasing Sale` g
            JOIN `tabShift` s ON g.parent = s.name
            WHERE s.station = %s AND s.shift_date >= %s AND s.shift_date <= %s AND s.docstatus != 2
        """, (station, from_date, to_date), as_dict=True)
        if s_g and s_g[0]:
            shift_greasing_amount = float(s_g[0].total_amount or 0.0)
            shift_greasing_vehicles = int(s_g[0].total_vehicles or 0)
        if shift_greasing_amount == 0.0:
            sg2 = frappe.db.sql("""
                SELECT SUM(total_greasing_sales) as tot
                FROM `tabShift`
                WHERE station = %s AND shift_date >= %s AND shift_date <= %s AND docstatus != 2
            """, (station, from_date, to_date), as_dict=True)
            if sg2 and sg2[0] and sg2[0].tot:
                shift_greasing_amount = float(sg2[0].tot or 0.0)
    elif context_shift and context_shift != "Multiple Shifts":
        s_g = frappe.db.sql("""
            SELECT SUM(total_amount) as total_amount, SUM(number_of_vehicles) as total_vehicles
            FROM `tabShift Greasing Sale`
            WHERE parent = %s
        """, (context_shift,), as_dict=True)
        if s_g and s_g[0]:
            shift_greasing_amount = float(s_g[0].total_amount or 0.0)
            shift_greasing_vehicles = int(s_g[0].total_vehicles or 0)
        if shift_greasing_amount == 0.0:
            sg2 = frappe.db.get_value("Shift", context_shift, "total_greasing_sales")
            if sg2:
                shift_greasing_amount = float(sg2 or 0.0)

    # 4. Tank Levels (Direct fast SQL)
    tanks = frappe.db.sql("""
        SELECT name as tank_name, fuel_product, capacity, current_volume, reorder_threshold, variance_tolerance
        FROM `tabFuel Tank`
        WHERE station = %s
    """, (station,), as_dict=True)
    
    tank_names = [t.tank_name for t in tanks]
    latest_dips = {}
    if tank_names:
        placeholders = ', '.join(['%s'] * len(tank_names))
        dips = frappe.db.sql(f"""
            SELECT child.fuel_tank, child.closing_dip as reading, parent.shift_date as posting_date, parent.end_time as posting_time, child.variance
            FROM `tabDip Stick Reading` child
            JOIN `tabShift` parent ON child.parent = parent.name
            WHERE child.fuel_tank IN ({placeholders}) AND parent.docstatus != 2 AND child.closing_dip > 0
            ORDER BY parent.shift_date DESC, parent.creation DESC
            LIMIT 50
        """, tuple(tank_names), as_dict=True)
        for d in dips:
            if d.fuel_tank not in latest_dips:
                latest_dips[d.fuel_tank] = d

    tank_list = []
    dip_flags = 0
    for t in tanks:
        latest_dip = latest_dips.get(t.tank_name)
        dip_val = float(latest_dip.reading if latest_dip and latest_dip.reading is not None else (t.current_volume or 0.0))
        variance = float(latest_dip.variance if latest_dip and latest_dip.variance is not None else 0.0)
        ts = f"{latest_dip.posting_date} {latest_dip.posting_time or ''}".strip() if latest_dip else ""
        
        cap = float(t.capacity or 0.0)
        pct = (dip_val / cap * 100.0) if cap > 0 else 0.0
        
        status = "Normal"
        if t.variance_tolerance and abs(variance) > t.variance_tolerance:
            status = "Variance flagged"
            dip_flags += 1
        elif t.reorder_threshold and pct <= t.reorder_threshold:
            status = "Low"
            
        tank_list.append({
            "name": t.tank_name,
            "product": t.fuel_product or t.tank_name,
            "capacity": cap,
            "latest_dip": dip_val,
            "percent_full": round(pct, 1),
            "reorder_threshold": t.reorder_threshold or 15,
            "variance": variance,
            "status": status,
            "timestamp": ts
        })

    # 5. 7-Day Trend
    start_trend_date = add_days(today(), -6)
    meters_trend = frappe.db.sql("""
        SELECT parent.shift_date as posting_date, tank.fuel_product, SUM(child.sales_quantity_electronic) as qty
        FROM `tabPump Meter Reading` child
        JOIN `tabPump Nozzle` nozzle ON child.pump_nozzle = nozzle.name
        JOIN `tabFuel Tank` tank ON nozzle.fuel_tank = tank.name
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s AND parent.shift_date >= %s AND parent.docstatus != 2
        GROUP BY parent.shift_date, tank.fuel_product
    """, (station, start_trend_date), as_dict=True)
    
    trend = {}
    for i in range(7):
        dt = str(add_days(start_trend_date, i))
        trend[dt] = {"Petrol": 0.0, "Diesel": 0.0}
        
    mix = {"Petrol": 0.0, "Diesel": 0.0, "Kerosene": 0.0, "Lubricants": 0.0}
    
    for m in meters_trend:
        dt = str(m.posting_date)
        prod = (m.fuel_product or "").upper()
        qty = float(m.qty or 0.0)
        
        if dt in trend:
            if "PETROL" in prod or "PMS" in prod or "SUPER" in prod:
                trend[dt]["Petrol"] += qty
            elif "DIESEL" in prod or "AGO" in prod:
                trend[dt]["Diesel"] += qty
                
        if "PETROL" in prod or "PMS" in prod or "SUPER" in prod:
            mix["Petrol"] += qty
        elif "DIESEL" in prod or "AGO" in prod:
            mix["Diesel"] += qty
        elif "KEROSENE" in prod or "IK" in prod:
            mix["Kerosene"] += qty
        else:
            mix["Lubricants"] += qty
            
    trend_dates = list(trend.keys())
    trend_dates.sort()
    
    # 6. Activity (Direct fast SQL)
    shifts_act = frappe.db.sql("""
        SELECT name, creation, shift_template, status
        FROM `tabShift`
        WHERE station = %s AND docstatus != 2
        ORDER BY creation DESC LIMIT 3
    """, (station,), as_dict=True)

    meters_act = frappe.db.sql("""
        SELECT child.name, child.creation, child.pump_nozzle, child.sales_quantity_electronic
        FROM `tabPump Meter Reading` child
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s AND parent.docstatus != 2
        ORDER BY child.creation DESC LIMIT 3
    """, (station,), as_dict=True)

    dips_act = frappe.db.sql("""
        SELECT child.name, child.creation, child.fuel_tank, child.variance
        FROM `tabDip Stick Reading` child
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s AND parent.docstatus != 2
        ORDER BY child.creation DESC LIMIT 3
    """, (station,), as_dict=True)
    
    activity = []
    for s in shifts_act:
        activity.append({"time": str(s.creation), "msg": f"Shift {s.name} ({s.shift_template or 'Shift'}) - {s.status}.", "type": "shift"})
    for m in meters_act:
        activity.append({"time": str(m.creation), "msg": f"Meter reading for {m.pump_nozzle}: {m.sales_quantity_electronic or 0} L.", "type": "meter"})
    for d in dips_act:
        status_txt = "variance flagged" if abs(d.variance or 0) > 50 else "normal"
        activity.append({"time": str(d.creation), "msg": f"Dip reading for {d.fuel_tank} ({status_txt}).", "type": "dip", "variance": d.variance})
        
    activity.sort(key=lambda x: x["time"], reverse=True)

    res = {
        "station": station,
        "month_label": month_label,
        "monthly": {
            "total_litres": round(monthly_total_fuel, 2),
            "petrol_litres": round(monthly_petrol, 2),
            "diesel_litres": round(monthly_diesel, 2),
            "kerosene_litres": round(monthly_kerosene, 2),
            "fuel_breakdown": monthly_fuel_breakdown,
            "lubes_litres": round(monthly_lubes_qty, 2),
            "gas_kgs": round(monthly_gas_kgs, 1),
            "gas_cylinders": monthly_gas_cylinders,
            "gas_breakdown": monthly_gas_breakdown,
            "filters_qty": round(monthly_filters_qty, 0),
            "filters_amount": round(monthly_filters_amount, 2),
            "greasing_amount": round(monthly_greasing_amount, 2),
            "greasing_vehicles": monthly_greasing_vehicles
        },
        "kpis": {
            "context_shift": context_shift,
            "context_date": str(context_date),
            "context_status": context_status,
            "context_creation": str(context_creation) if context_creation else "",
            "litres_sold": round(litres_sold, 2),
            "fuel_breakdown": fuel_breakdown,
            "lubes_qty": round(shift_lubes_qty, 2),
            "gas_qty": round(shift_gas_kgs, 1),
            "gas_breakdown": shift_gas_breakdown,
            "cylinders_sold": shift_cylinders,
            "filters_qty": round(shift_filters_qty, 0),
            "filters_amount": round(shift_filters_amount, 2),
            "greasing_amount": round(shift_greasing_amount, 2),
            "greasing_vehicles": shift_greasing_vehicles,
            "top_selling_item": top_selling_item,
            "top_selling_qty": top_selling_qty,
            "cash_reconciled": 0.0,
            "mpesa_posted": 0.0,
            "dip_flags": dip_flags
        },
        "tanks": tank_list,
        "trend": {
            "trend_dates": trend_dates,
            "trend_petrol": [round(trend[d]["Petrol"], 2) for d in trend_dates],
            "trend_diesel": [round(trend[d]["Diesel"], 2) for d in trend_dates],
            "fuel_mix": {k: round(v, 2) for k, v in mix.items()}
        },
        "activity": activity[:8]
    }

    try:
        frappe.cache().set_value(cache_key, json.dumps(res, default=str), expires_in_sec=60)
    except Exception:
        pass

    return res

@frappe.whitelist()
def get_daily_sales_breakdown(station=None, from_date=None, to_date=None, month=None, year=None):
    """
    Returns day-by-day daily sales breakdown for wetstock fuel (PMS, AGO, IK),
    drystock (Lubes, LPG Gas, Store), shift counts, and sales revenues for each date.
    """
    from datetime import timedelta

    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")

    # Resolve date range
    if month and year:
        from_date = f"{year}-{int(month):02d}-01"
        to_date = get_last_day(from_date)
    elif not from_date or not to_date:
        ref_date = today()
        from_date = get_first_day(ref_date)
        to_date = get_last_day(ref_date)

    start_dt = getdate(from_date)
    end_dt = getdate(to_date)
    month_label = start_dt.strftime("%B %Y") if (start_dt.month == end_dt.month and start_dt.year == end_dt.year) else f"{start_dt.strftime('%d %b %Y')} - {end_dt.strftime('%d %b %Y')}"

    # Selling item prices cache with station-specific fallback to Standard Selling
    station_pl = frappe.db.get_value("Fuel Station", station, "default_selling_price_list") or "Standard Selling" if station else "Standard Selling"
    price_records = frappe.get_all("Item Price", filters={"price_list": ["in", [station_pl, "Standard Selling"]]}, fields=["item_code", "price_list_rate", "price_list"], order_by="valid_from desc")
    item_prices = {}
    for p in price_records:
        if p.price_list == "Standard Selling" and p.item_code not in item_prices:
            item_prices[p.item_code] = flt(p.price_list_rate)
    for p in price_records:
        if p.price_list == station_pl and p.item_code not in item_prices:
            item_prices[p.item_code] = flt(p.price_list_rate)
        elif p.price_list == station_pl:
            item_prices[p.item_code] = flt(p.price_list_rate)

    # Helper to lookup price for fuel product
    def get_fuel_price(product_name):
        if not product_name:
            return 0.0
        if product_name in item_prices:
            return item_prices[product_name]
        p_up = product_name.upper()
        for k, v in item_prices.items():
            k_up = k.upper()
            if ("PETROL" in p_up or "PMS" in p_up or "SUPER" in p_up) and ("PETROL" in k_up or "PMS" in k_up or "SUPER" in k_up):
                return v
            if ("DIESEL" in p_up or "AGO" in p_up) and ("DIESEL" in k_up or "AGO" in k_up):
                return v
            if ("KEROSENE" in p_up or "IK" in p_up) and ("KEROSENE" in k_up or "IK" in k_up):
                return v
        return 0.0

    # 1. Query Pump Meter Readings by Shift Date & Product
    meter_rows = frappe.db.sql("""
        SELECT 
            parent.shift_date as date,
            tank.fuel_product,
            SUM(child.sales_quantity_electronic) as qty
        FROM `tabPump Meter Reading` child
        JOIN `tabPump Nozzle` nozzle ON child.pump_nozzle = nozzle.name
        JOIN `tabFuel Tank` tank ON nozzle.fuel_tank = tank.name
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s 
          AND parent.shift_date >= %s 
          AND parent.shift_date <= %s 
          AND parent.docstatus != 2
        GROUP BY parent.shift_date, tank.fuel_product
    """, (station, from_date, to_date), as_dict=True)

    # 2. Query Shift Inventory Sales (Lubes, LPG, Shop) by Shift Date & Item
    inv_rows = frappe.db.sql("""
        SELECT 
            parent.shift_date as date,
            item.item_group,
            item.item_name,
            SUM(child.quantity) as qty,
            SUM(child.amount) as amount
        FROM `tabShift Inventory Sale` child
        JOIN `tabItem` item ON child.item = item.name
        JOIN `tabShift` parent ON child.parent = parent.name
        WHERE parent.station = %s 
          AND parent.shift_date >= %s 
          AND parent.shift_date <= %s 
          AND parent.docstatus != 2
        GROUP BY parent.shift_date, item.item_name, item.item_group
    """, (station, from_date, to_date), as_dict=True)

    # 3. Query Shifts by Date
    shift_rows = frappe.db.sql("""
        SELECT 
            name,
            shift_date as date,
            shift_template,
            status,
            creation
        FROM `tabShift`
        WHERE station = %s 
          AND shift_date >= %s 
          AND shift_date <= %s 
          AND docstatus != 2
        ORDER BY shift_date ASC, creation ASC
    """, (station, from_date, to_date), as_dict=True)

    # 4. Map raw rows by date string
    daily_fuel = {}
    for r in meter_rows:
        dt_str = str(r.date)
        if dt_str not in daily_fuel:
            daily_fuel[dt_str] = {}
        prod = r.fuel_product or "Unknown"
        daily_fuel[dt_str][prod] = daily_fuel[dt_str].get(prod, 0.0) + float(r.qty or 0.0)

    daily_inv = {}
    for r in inv_rows:
        dt_str = str(r.date)
        if dt_str not in daily_inv:
            daily_inv[dt_str] = []
        daily_inv[dt_str].append(r)

    daily_shifts = {}
    for s in shift_rows:
        dt_str = str(s.date)
        if dt_str not in daily_shifts:
            daily_shifts[dt_str] = []
        daily_shifts[dt_str].append(s)

    # 5. Generate complete date sequence
    current_dt = start_dt
    days_list = []
    
    tot_pms_l = 0.0
    tot_ago_l = 0.0
    tot_ik_l = 0.0
    tot_fuel_l = 0.0
    tot_lubes_l = 0.0
    tot_gas_kg = 0.0
    tot_gas_cyl = 0
    tot_fuel_rev = 0.0
    tot_lubes_rev = 0.0
    tot_gas_rev = 0.0
    tot_station_rev = 0.0
    active_days_count = 0

    while current_dt <= end_dt:
        dt_str = str(current_dt)
        day_fuels = daily_fuel.get(dt_str, {})
        day_invs = daily_inv.get(dt_str, [])
        day_shifts = daily_shifts.get(dt_str, [])

        pms_l = 0.0
        ago_l = 0.0
        ik_l = 0.0
        pms_rev = 0.0
        ago_rev = 0.0
        ik_rev = 0.0

        for prod, qty in day_fuels.items():
            p_up = prod.upper()
            price = get_fuel_price(prod)
            val = qty * price
            if "PETROL" in p_up or "PMS" in p_up or "SUPER" in p_up:
                pms_l += qty
                pms_rev += val
            elif "DIESEL" in p_up or "AGO" in p_up:
                ago_l += qty
                ago_rev += val
            elif "KEROSENE" in p_up or "IK" in p_up:
                ik_l += qty
                ik_rev += val

        day_total_fuel_l = pms_l + ago_l + ik_l
        day_fuel_rev = pms_rev + ago_rev + ik_rev

        lubes_l = 0.0
        lubes_rev = 0.0
        gas_kg = 0.0
        gas_cyl = 0
        gas_rev = 0.0
        other_rev = 0.0
        gas_items = {}

        for sale in day_invs:
            grp = (sale.item_group or "").lower()
            iname = sale.item_name or ""
            qty = float(sale.qty or 0.0)
            amt = float(sale.amount or 0.0)

            if "lube" in grp or "lubricant" in grp or "oil" in grp:
                match_litres = re.search(r'(\d+(?:\.\d+)?)\s*L', iname, re.IGNORECASE)
                litres_per_unit = float(match_litres.group(1)) if match_litres else 1.0
                lubes_l += (qty * litres_per_unit)
                lubes_rev += amt
            elif "gas" in grp or "lpg" in grp:
                gas_cyl += int(qty)
                match = re.search(r'(\d+)KG', iname, re.IGNORECASE)
                kg_per_cyl = int(match.group(1)) if match else 0
                kg_total = qty * kg_per_cyl
                gas_items[iname] = gas_items.get(iname, 0) + int(qty)
                gas_kg += kg_total
                gas_rev += amt
            else:
                other_rev += amt

        day_total_rev = day_fuel_rev + lubes_rev + gas_rev + other_rev
        has_sales = bool(day_total_fuel_l > 0 or day_total_rev > 0 or len(day_shifts) > 0)

        if has_sales:
            active_days_count += 1

        tot_pms_l += pms_l
        tot_ago_l += ago_l
        tot_ik_l += ik_l
        tot_fuel_l += day_total_fuel_l
        tot_lubes_l += lubes_l
        tot_gas_kg += gas_kg
        tot_gas_cyl += gas_cyl
        tot_fuel_rev += day_fuel_rev
        tot_lubes_rev += lubes_rev
        tot_gas_rev += gas_rev
        tot_station_rev += day_total_rev

        shift_templates = [s.shift_template or "Shift" for s in day_shifts]
        shift_names = [s.name for s in day_shifts]

        days_list.append({
            "date": dt_str,
            "day_name": current_dt.strftime("%A"),
            "day_short": current_dt.strftime("%a"),
            "formatted_date": current_dt.strftime("%d %b %Y"),
            "day_number": current_dt.day,
            "pms_litres": round(pms_l, 2),
            "pms_revenue": round(pms_rev, 2),
            "ago_litres": round(ago_l, 2),
            "ago_revenue": round(ago_rev, 2),
            "kerosene_litres": round(ik_l, 2),
            "kerosene_revenue": round(ik_rev, 2),
            "total_fuel_litres": round(day_total_fuel_l, 2),
            "fuel_revenue": round(day_fuel_rev, 2),
            "lubes_litres": round(lubes_l, 2),
            "lubes_revenue": round(lubes_rev, 2),
            "gas_kgs": round(gas_kg, 1),
            "gas_cylinders": gas_cyl,
            "gas_revenue": round(gas_rev, 2),
            "gas_items": gas_items,
            "total_revenue": round(day_total_rev, 2),
            "shifts_count": len(day_shifts),
            "shift_templates": shift_templates,
            "shift_names": shift_names,
            "has_sales": has_sales
        })

        current_dt += timedelta(days=1)

    # 6. Fetch available recent months for switching
    months_query = frappe.db.sql("""
        SELECT DISTINCT DATE_FORMAT(shift_date, '%%Y-%%m') as ym, DATE_FORMAT(shift_date, '%%M %%Y') as label
        FROM `tabShift`
        WHERE station = %s AND docstatus != 2
        ORDER BY ym DESC
        LIMIT 12
    """, (station,), as_dict=True)

    available_months = [{"value": m.ym, "label": m.label} for m in months_query if m.ym]
    curr_ym = start_dt.strftime("%Y-%m")
    if not any(m["value"] == curr_ym for m in available_months):
        available_months.insert(0, {"value": curr_ym, "label": start_dt.strftime("%B %Y")})

    denom = max(active_days_count, 1)

    return {
        "station": station,
        "from_date": from_date,
        "to_date": to_date,
        "month_label": month_label,
        "active_days_count": active_days_count,
        "total_days_count": len(days_list),
        "available_months": available_months,
        "totals": {
            "pms_litres": round(tot_pms_l, 2),
            "ago_litres": round(tot_ago_l, 2),
            "kerosene_litres": round(tot_ik_l, 2),
            "total_fuel_litres": round(tot_fuel_l, 2),
            "lubes_litres": round(tot_lubes_l, 2),
            "gas_kgs": round(tot_gas_kg, 1),
            "gas_cylinders": tot_gas_cyl,
            "fuel_revenue": round(tot_fuel_rev, 2),
            "lubes_revenue": round(tot_lubes_rev, 2),
            "gas_revenue": round(tot_gas_rev, 2),
            "total_revenue": round(tot_station_rev, 2),
            "avg_daily_fuel_litres": round(tot_fuel_l / denom, 2),
            "avg_daily_pms_litres": round(tot_pms_l / denom, 2),
            "avg_daily_ago_litres": round(tot_ago_l / denom, 2),
            "avg_daily_lubes_litres": round(tot_lubes_l / denom, 2),
            "avg_daily_gas_kgs": round(tot_gas_kg / denom, 1),
            "avg_daily_revenue": round(tot_station_rev / denom, 2)
        },
        "days": days_list
    }

@frappe.whitelist()
def get_tank_levels(station=None):
    data = get_homepage_data(station=station)
    return data.get("tanks", [])

@frappe.whitelist()
def get_available_shifts(station=None, filter_date=None):
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
    if filter_date:
        return frappe.db.sql("""
            SELECT name, shift_date, creation, status
            FROM `tabShift`
            WHERE station = %s AND shift_date = %s AND docstatus != 2
            ORDER BY creation DESC LIMIT 50
        """, (station, filter_date), as_dict=True)
    else:
        return frappe.db.sql("""
            SELECT name, shift_date, creation, status
            FROM `tabShift`
            WHERE station = %s AND docstatus != 2
            ORDER BY creation DESC LIMIT 50
        """, (station,), as_dict=True)

@frappe.whitelist()
def get_homepage_kpis(station=None, shift_id=None, from_date=None, to_date=None):
    data = get_homepage_data(station=station, shift_id=shift_id, from_date=from_date, to_date=to_date)
    kpis = data.get("kpis", {})
    kpis["monthly_litres"] = data.get("monthly", {}).get("total_litres", 0)
    kpis["monthly_petrol"] = data.get("monthly", {}).get("petrol_litres", 0)
    kpis["monthly_diesel"] = data.get("monthly", {}).get("diesel_litres", 0)
    kpis["monthly_lubes"] = data.get("monthly", {}).get("lubes_litres", 0)
    kpis["monthly_gas_kgs"] = data.get("monthly", {}).get("gas_kgs", 0)
    kpis["monthly_gas_cylinders"] = data.get("monthly", {}).get("gas_cylinders", 0)
    return kpis

@frappe.whitelist()
def get_homepage_trend(station=None):
    data = get_homepage_data(station=station)
    return data.get("trend", {})

@frappe.whitelist()
def get_homepage_activity(station=None):
    data = get_homepage_data(station=station)
    return data.get("activity", [])

# ---------------------------------------------------------
# Shortage Management Hooks & API
# ---------------------------------------------------------

@frappe.whitelist()
def get_shortage_form_data(station=None):
    if not station:
        station = frappe.defaults.get_user_default("station")

    emp_filters = {'status': 'Active'}
    if station:
        emp_filters['station'] = station

    employees = frappe.get_all('Employee', fields=['name', 'employee_name', 'status', 'station'], filters=emp_filters, order_by='employee_name asc')
    
    # Calculate current live shortage balance for each employee
    emp_ids = [e.name for e in employees]
    bal_map = {}
    if emp_ids:
        balances = frappe.db.sql("""
            SELECT employee, COALESCE(SUM(amount), 0) as balance
            FROM `tabStaff Liability Ledger`
            WHERE docstatus = 1 AND employee IN %s
            GROUP BY employee
        """, [tuple(emp_ids)], as_dict=True)
        bal_map = {b.employee: float(b.balance) for b in balances}

    for e in employees:
        e['current_shortage'] = bal_map.get(e.name, 0.0)

    company = frappe.defaults.get_user_default('company')
    if station and not company:
        company = frappe.db.get_value('Fuel Station', station, 'company')
    if not company:
        company = frappe.db.get_value("Global Defaults", None, "default_company")
        
    cash_accounts = frappe.get_all('Account', fields=['name', 'account_name'], filters={'account_type': ['in', ['Cash', 'Bank']], 'is_group': 0, 'company': company})
    for acc in cash_accounts:
        acc['current_balance'] = 0.0
    
    return {
        'employees': employees,
        'cash_accounts': cash_accounts
    }

@frappe.whitelist()
def submit_shortage_correction(from_employee, to_employee, amount, date=None, remarks=None):
    from frappe.utils import flt, nowdate
    amount = flt(amount)
    if amount <= 0:
        frappe.throw('Amount must be positive.')
    if not date:
        date = nowdate()
    
    doc = frappe.get_doc({
        'doctype': 'Staff Shortage Correction',
        'from_employee': from_employee,
        'to_employee': to_employee,
        'amount': amount,
        'date': date,
        'remarks': remarks
    })
    doc.insert(ignore_permissions=True)
    doc.submit()
    return doc.name

@frappe.whitelist()
def update_shift_assignments(shift_name, assignments):
    import json
    if isinstance(assignments, str):
        assignments = json.loads(assignments)
        
    doc = frappe.get_doc("Shift", shift_name)
    doc.set("assigned_csas", [])
    for row in assignments:
        doc.append("assigned_csas", {
            "csa": row.get("csa"),
            "pump_group": row.get("pump_group")
        })
    doc.save(ignore_permissions=True)
    return "success"

@frappe.whitelist()
def submit_shortage_payment(employee, payment_mode, amount, date=None, shift_reference=None, cash_account=None, reference_no=None, remarks=None):
    from frappe.utils import flt, nowdate
    amount = flt(amount)
    if amount <= 0:
        frappe.throw('Amount must be positive.')
    if not date:
        date = nowdate()
        
    doc = frappe.get_doc({
        'doctype': 'Staff Shortage Payment',
        'employee': employee,
        'payment_mode': payment_mode,
        'amount': amount,
        'date': date,
        'shift_reference': shift_reference,
        'cash_account': cash_account,
        'reference_no': reference_no,
        'remarks': remarks
    })
    doc.insert(ignore_permissions=True)
    doc.submit()
    return doc.name

def on_submit_shortage_correction(doc, method):
    from frappe.utils import flt, nowdate
    amount = flt(doc.amount)
    
    to_emp_name = frappe.db.get_value("Employee", doc.to_employee, "employee_name") or doc.to_employee
    from_emp_name = frappe.db.get_value("Employee", doc.from_employee, "employee_name") or doc.from_employee
    
    frappe.get_doc({
        'doctype': 'Staff Liability Ledger',
        'employee': doc.from_employee,
        'date': doc.date,
        'amount': -amount,
        'reason': f'Correction/Transfer to {to_emp_name} (Ref: {doc.name})',
        'status': 'Deducted'
    }).insert(ignore_permissions=True).submit()
    
    frappe.get_doc({
        'doctype': 'Staff Liability Ledger',
        'employee': doc.to_employee,
        'date': doc.date,
        'amount': amount,
        'reason': f'Correction/Transfer from {from_emp_name} (Ref: {doc.name})',
        'status': 'Unpaid'
    }).insert(ignore_permissions=True).submit()

def on_cancel_shortage_correction(doc, method):
    ledgers = frappe.get_all('Staff Liability Ledger', filters={'reason': ['like', f'%Ref: {doc.name}%'], 'docstatus': 1})
    for l in ledgers:
        ldoc = frappe.get_doc('Staff Liability Ledger', l.name)
        ldoc.flags.ignore_permissions = True
        ldoc.cancel()


def on_submit_shortage_payment(doc, method):
    from frappe.utils import flt
    amount = flt(doc.amount)
    frappe.get_doc({
        'doctype': 'Staff Liability Ledger',
        'employee': doc.employee,
        'date': doc.date,
        'shift': doc.shift_reference,
        'amount': -amount,
        'reason': f'{doc.payment_mode} Payment (Ref: {doc.name})',
        'status': 'Deducted'
    }).insert(ignore_permissions=True).submit()
    
    company = frappe.defaults.get_user_default("company")
    if not company:
        company = frappe.db.get_value("Global Defaults", None, "default_company")
        
    emp_station = frappe.db.get_value("Employee", doc.employee, "station")
    station_id = emp_station or frappe.defaults.get_user_default("station")
    if not station_id:
        stations = frappe.get_all("Fuel Station", limit=1)
        if stations:
            station_id = stations[0].name
        
    if station_id:
        station = frappe.get_doc("Fuel Station", station_id)
        shortfall_account = station.shortfall_account
        
        debit_account = frappe.db.get_value("Mode of Payment Account", {"parent": doc.payment_mode, "company": company}, "default_account")
            
        if shortfall_account and debit_account:
            je = frappe.new_doc("Journal Entry")
            je.voucher_type = "Journal Entry"
            je.posting_date = doc.date
            je.company = company
            je.user_remark = f"Shortage Payment from {doc.employee} (Ref: {doc.name})"
            
            je.append("accounts", {
                "account": debit_account,
                "debit_in_account_currency": amount
            })
            
            je.append("accounts", {
                "account": shortfall_account,
                "credit_in_account_currency": amount,
                "party_type": "Employee",
                "party": doc.employee
            })
            
            je.insert(ignore_permissions=True)
            je.submit()

def on_cancel_shortage_payment(doc, method):
    ledgers = frappe.get_all('Staff Liability Ledger', filters={'reason': ['like', f'%Ref: {doc.name}%'], 'docstatus': 1})
    for l in ledgers:
        ldoc = frappe.get_doc('Staff Liability Ledger', l.name)
        ldoc.flags.ignore_permissions = True
        ldoc.cancel()
        
    jes = frappe.get_all('Journal Entry', filters={'user_remark': ['like', f'%Ref: {doc.name}%'], 'docstatus': 1}, fields=['name'])
    for je in jes:
        jedoc = frappe.get_doc('Journal Entry', je.name)
        jedoc.flags.ignore_permissions = True
        jedoc.cancel()


@frappe.whitelist()
def get_recent_shortage_records(start_date=None, end_date=None, employee=None, record_type=None, limit=None, station=None):
    from frappe.utils import cint
    if not station:
        station = frappe.defaults.get_user_default("station")

    filters_pay = {'docstatus': 1}
    filters_cor = {'docstatus': 1}
    
    if start_date and end_date:
        filters_pay['date'] = ['between', [start_date, end_date]]
        filters_cor['date'] = ['between', [start_date, end_date]]
    elif start_date:
        filters_pay['date'] = ['>=', start_date]
        filters_cor['date'] = ['>=', start_date]
    elif end_date:
        filters_pay['date'] = ['<=', end_date]
        filters_cor['date'] = ['<=', end_date]

    if employee:
        filters_pay['employee'] = employee
    elif station:
        st_emps = frappe.get_all('Employee', filters={'station': station}, pluck='name')
        if st_emps:
            filters_pay['employee'] = ['in', st_emps]
        else:
            return []

    query_limit = cint(limit) if limit else (0 if (start_date or end_date or employee or record_type) else 100)

    payments = []
    if record_type != 'Correction':
        payments = frappe.get_all('Staff Shortage Payment', 
            filters=filters_pay, 
            fields=['name', 'employee', 'payment_mode', 'amount', 'date', 'creation', 'reference_no', 'remarks', 'cash_account', 'shift_reference'], 
            order_by='date desc, creation desc', 
            limit=query_limit)
        
    corrections = []
    if record_type != 'Payment':
        if employee:
            date_cond = ""
            params = {'emp': employee}
            if start_date and end_date:
                date_cond = "AND date BETWEEN %(start)s AND %(end)s"
                params['start'] = start_date
                params['end'] = end_date
            elif start_date:
                date_cond = "AND date >= %(start)s"
                params['start'] = start_date
            elif end_date:
                date_cond = "AND date <= %(end)s"
                params['end'] = end_date
            
            limit_clause = f"LIMIT {query_limit}" if query_limit > 0 else ""
            corrections = frappe.db.sql(f"""
                SELECT name, from_employee, to_employee, amount, date, creation, remarks
                FROM `tabStaff Shortage Correction`
                WHERE docstatus = 1 
                  AND (from_employee = %(emp)s OR to_employee = %(emp)s)
                  {date_cond}
                ORDER BY date desc, creation desc
                {limit_clause}
            """, params, as_dict=True)
        elif station:
            st_emps = frappe.get_all('Employee', filters={'station': station}, pluck='name')
            if st_emps:
                date_cond = ""
                params = {'emps': tuple(st_emps)}
                if start_date and end_date:
                    date_cond = "AND date BETWEEN %(start)s AND %(end)s"
                    params['start'] = start_date
                    params['end'] = end_date
                elif start_date:
                    date_cond = "AND date >= %(start)s"
                    params['start'] = start_date
                elif end_date:
                    date_cond = "AND date <= %(end)s"
                    params['end'] = end_date
                
                limit_clause = f"LIMIT {query_limit}" if query_limit > 0 else ""
                corrections = frappe.db.sql(f"""
                    SELECT name, from_employee, to_employee, amount, date, creation, remarks
                    FROM `tabStaff Shortage Correction`
                    WHERE docstatus = 1 
                      AND (from_employee IN %(emps)s OR to_employee IN %(emps)s)
                      {date_cond}
                    ORDER BY date desc, creation desc
                    {limit_clause}
                """, params, as_dict=True)
            else:
                corrections = []
        else:
            corrections = frappe.get_all('Staff Shortage Correction', 
                filters=filters_cor, 
                fields=['name', 'from_employee', 'to_employee', 'amount', 'date', 'creation', 'remarks'], 
                order_by='date desc, creation desc', 
                limit=query_limit)
    
    emp_ids = set()
    for p in payments: 
        if p.get('employee'): emp_ids.add(p['employee'])
    for c in corrections: 
        if c.get('from_employee'): emp_ids.add(c['from_employee'])
        if c.get('to_employee'): emp_ids.add(c['to_employee'])
        
    emp_names = {}
    if emp_ids:
        emp_records = frappe.get_all('Employee', filters={'name': ['in', list(emp_ids)]}, fields=['name', 'employee_name'])
        emp_names = {e.name: e.employee_name for e in emp_records}
    
    combined = []
    total_payment_amount = 0.0
    total_correction_amount = 0.0
    
    for p in payments:
        p['type'] = 'Payment'
        p['employee_name'] = emp_names.get(p.get('employee')) or p.get('employee') or ''
        total_payment_amount += float(p.get('amount') or 0)
        combined.append(p)
        
    for c in corrections:
        c['type'] = 'Correction'
        c['from_employee_name'] = emp_names.get(c.get('from_employee')) or c.get('from_employee') or ''
        c['to_employee_name'] = emp_names.get(c.get('to_employee')) or c.get('to_employee') or ''
        total_correction_amount += float(c.get('amount') or 0)
        combined.append(c)
        
    combined.sort(key=lambda x: str(x.get('creation') or ''), reverse=True)
    if query_limit > 0 and len(combined) > query_limit:
        combined = combined[:query_limit]
        
    return {
        'records': combined,
        'summary': {
            'total_count': len(combined),
            'total_payments_count': len(payments),
            'total_payments_amount': total_payment_amount,
            'total_corrections_count': len(corrections),
            'total_corrections_amount': total_correction_amount
        }
    }


@frappe.whitelist()
def update_shortage_record(doctype, name, **kwargs):
    if doctype not in ['Staff Shortage Payment', 'Staff Shortage Correction']:
        frappe.throw('Invalid DocType')
        
    if not frappe.db.exists(doctype, name):
        frappe.throw(f"Record {name} not found.")
        
    doc = frappe.get_doc(doctype, name)
    doc.flags.ignore_permissions = True
    
    # 1. Cancel previous linked ledger entries and journal entries
    if doctype == 'Staff Shortage Payment':
        on_cancel_shortage_payment(doc, None)
    elif doctype == 'Staff Shortage Correction':
        on_cancel_shortage_correction(doc, None)
        
    # 2. Update doc attributes
    from frappe.utils import flt
    allowed_fields = [
        'employee', 'from_employee', 'to_employee', 'payment_mode',
        'amount', 'date', 'reference_no', 'remarks', 'cash_account'
    ]
    for key in allowed_fields:
        if key in kwargs and kwargs[key] is not None:
            val = kwargs[key]
            if key == 'amount':
                val = flt(val)
                if val <= 0:
                    frappe.throw('Amount must be greater than zero.')
            setattr(doc, key, val)
            
    doc.flags.ignore_permissions = True
    doc.flags.ignore_validate = True
    doc.db_update()
    
    # 3. Re-trigger creation of ledgers and journal entries with updated values
    if doctype == 'Staff Shortage Payment':
        on_submit_shortage_payment(doc, None)
    elif doctype == 'Staff Shortage Correction':
        on_submit_shortage_correction(doc, None)
        
    frappe.db.commit()
    return {'status': 'success', 'name': doc.name}


@frappe.whitelist()
def delete_shortage_record(doctype, name):
    if doctype not in ['Staff Shortage Payment', 'Staff Shortage Correction']:
        frappe.throw('Invalid DocType')
        
    if not frappe.db.exists(doctype, name):
        frappe.throw(f"Record {name} not found.")
        
    doc = frappe.get_doc(doctype, name)
    doc.flags.ignore_permissions = True
    
    # 1. Cancel linked ledgers and journal entries
    if doctype == 'Staff Shortage Payment':
        on_cancel_shortage_payment(doc, None)
    elif doctype == 'Staff Shortage Correction':
        on_cancel_shortage_correction(doc, None)
        
    # 2. Set docstatus to cancelled before deleting
    if doc.docstatus == 1:
        frappe.db.set_value(doctype, name, 'docstatus', 2)
        
    # 3. Force delete
    frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
    frappe.db.commit()
    return {'status': 'success', 'name': name}


@frappe.whitelist()
def get_csa_shorts_balances(start_date=None, end_date=None, employee=None, station=None):
    from frappe.utils import nowdate, getdate, flt
    if station in ("ALL", "All Stations", "All Stations (Consolidated)", "", "None", "null", None):
        user_roles = frappe.get_roles()
        if "System Manager" not in user_roles and "Executive" not in user_roles and "Director" not in user_roles:
            station = frappe.defaults.get_user_default("station")
        else:
            station = None
    else:
        station = str(station).strip()
    
    if not start_date or not end_date:
        today = getdate(nowdate())
        if not start_date:
            start_date = f"{today.year}-{today.month:02d}-01"
        if not end_date:
            end_date = str(today)
            
    # 1. Opening balances (transactions prior to start_date)
    opening_sql = f"""
        SELECT 
            employee,
            SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END) as opening_shortage,
            SUM(CASE WHEN amount < 0 THEN ABS(amount) ELSE 0 END) as opening_paid,
            SUM(amount) as opening_balance
        FROM `tabStaff Liability Ledger`
        WHERE docstatus = 1 AND date < %s {'AND employee = %s' if employee else ''}
        GROUP BY employee
    """
    op_params = [start_date, employee] if employee else [start_date]
    opening_data = frappe.db.sql(opening_sql, tuple(op_params), as_dict=True)
    opening_map = {d.employee: d for d in opening_data}
    
    # 2. Period activity (start_date <= date <= end_date)
    period_sql = f"""
        SELECT 
            employee,
            SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END) as period_shortage,
            SUM(CASE WHEN amount < 0 THEN ABS(amount) ELSE 0 END) as period_paid,
            SUM(amount) as period_net
        FROM `tabStaff Liability Ledger`
        WHERE docstatus = 1 AND date BETWEEN %s AND %s {'AND employee = %s' if employee else ''}
        GROUP BY employee
    """
    pe_params = [start_date, end_date, employee] if employee else [start_date, end_date]
    period_data = frappe.db.sql(period_sql, tuple(pe_params), as_dict=True)
    period_map = {d.employee: d for d in period_data}
    
    # 3. All employees with any liability ledger entry
    where_cond = "WHERE l.docstatus = 1"
    all_params = []
    if employee:
        where_cond += " AND l.employee = %s"
        all_params.append(employee)
    elif station:
        where_cond += " AND e.station = %s"
        all_params.append(station)

    all_emps_sql = f"""
        SELECT 
            l.employee,
            e.employee_name,
            e.status as employee_status,
            e.station,
            SUM(CASE WHEN l.amount > 0 THEN l.amount ELSE 0 END) as lifetime_shortage,
            SUM(CASE WHEN l.amount < 0 THEN ABS(l.amount) ELSE 0 END) as lifetime_paid,
            SUM(l.amount) as lifetime_balance
        FROM `tabStaff Liability Ledger` l
        LEFT JOIN `tabEmployee` e ON l.employee = e.name
        {where_cond}
        GROUP BY l.employee
        ORDER BY e.employee_name ASC
    """
    all_emps = frappe.db.sql(all_emps_sql, tuple(all_params), as_dict=True)
    
    results = []
    tot_open = 0.0
    tot_short = 0.0
    tot_paid = 0.0
    tot_close = 0.0
    
    for r in all_emps:
        emp_id = r.employee
        op = opening_map.get(emp_id, {})
        pe = period_map.get(emp_id, {})
        
        op_bal = flt(op.get('opening_balance', 0.0), 2)
        p_short = flt(pe.get('period_shortage', 0.0), 2)
        p_paid = flt(pe.get('period_paid', 0.0), 2)
        p_net = flt(p_short - p_paid, 2)
        closing_bal = flt(op_bal + p_net, 2)
        
        tot_open += op_bal
        tot_short += p_short
        tot_paid += p_paid
        tot_close += closing_bal
        
        if closing_bal > 0.01:
            status_label = "Outstanding"
            status_color = "red"
        elif closing_bal < -0.01:
            status_label = "Credit / Advance"
            status_color = "blue"
        else:
            status_label = "Cleared"
            status_color = "green"
            
        results.append({
            'employee': emp_id,
            'employee_name': r.employee_name or emp_id,
            'employee_status': r.employee_status or "Active",
            'station': r.station or "",
            'opening_balance': op_bal,
            'period_shortage': p_short,
            'period_paid': p_paid,
            'period_net': p_net,
            'closing_balance': closing_bal,
            'lifetime_balance': flt(r.lifetime_balance or 0.0, 2),
            'status_label': status_label,
            'status_color': status_color,
            # Backward compatibility fields
            'month_shortage': p_short,
            'month_paid': p_paid,
            'outstanding_balance': closing_bal
        })
        
    return {
        'start_date': start_date,
        'end_date': end_date,
        'summary': {
            'total_opening': round(tot_open, 2),
            'total_shortage': round(tot_short, 2),
            'total_paid': round(tot_paid, 2),
            'total_net': round(tot_short - tot_paid, 2),
            'total_closing': round(tot_close, 2),
            'active_debtors_count': len([r for r in results if r['closing_balance'] > 0.01]),
            'total_csas_count': len(results)
        },
        'rows': results
    }

@frappe.whitelist()
def get_csa_shorts_breakdown(employee, start_date=None, end_date=None):
    from frappe.utils import flt, nowdate, getdate
    if not employee:
        frappe.throw("Employee is required")
        
    if not start_date or not end_date:
        today = getdate(nowdate())
        if not start_date:
            start_date = f"{today.year}-{today.month:02d}-01"
        if not end_date:
            end_date = str(today)

    # 1. Opening Balance prior to start_date
    op_res = frappe.db.sql("""
        SELECT SUM(amount) as opening_balance
        FROM `tabStaff Liability Ledger`
        WHERE employee = %s AND docstatus = 1 AND date < %s
    """, (employee, start_date), as_dict=True)
    opening_balance = flt(op_res[0].opening_balance if op_res and op_res[0].opening_balance else 0.0, 2)
    
    # 2. Transactions during period
    txns = frappe.db.sql("""
        SELECT 
            sll.name, sll.date, sll.shift, sll.amount, sll.reason, sll.status,
            s.shift_template, s.shift_date
        FROM `tabStaff Liability Ledger` sll
        LEFT JOIN `tabShift` s ON s.name = sll.shift
        WHERE sll.employee = %s AND sll.docstatus = 1 AND sll.date BETWEEN %s AND %s
        ORDER BY sll.date ASC, sll.creation ASC
    """, (employee, start_date, end_date), as_dict=True)
    
    # Pre-fetch employee names to resolve employee IDs in description strings
    emp_map = {e.name: (e.employee_name or e.name) for e in frappe.get_all("Employee", fields=["name", "employee_name"])}
    
    running = opening_balance
    total_short = 0.0
    total_paid = 0.0
    
    formatted_txns = []
    for t in txns:
        amt = flt(t.amount or 0.0, 2)
        running += amt
        running = round(running, 2)
        
        short_amt = amt if amt > 0 else 0.0
        paid_amt = abs(amt) if amt < 0 else 0.0
        
        total_short += short_amt
        total_paid += paid_amt
        
        # Replace any employee IDs (e.g. HR-EMP-00004) with the actual employee name
        reason_text = t.reason or ""
        for emp_id, emp_name in emp_map.items():
            if emp_id and emp_name and emp_id != emp_name and emp_id in reason_text:
                reason_text = reason_text.replace(emp_id, emp_name)
        
        # Format friendly type/category
        entry_type = "Shortage Incurred" if amt > 0 else "Payment / Recovery"
        if "Correction" in reason_text or "Transfer" in reason_text:
            entry_type = "Shortage Transfer"
        elif "Payment" in reason_text:
            entry_type = "Cash / M-Pesa Payment"
        elif "Shift Cash Variance" in reason_text:
            entry_type = "Shift Variance"
            
        formatted_txns.append({
            "name": t.name,
            "date": t.date,
            "shift": t.shift or "",
            "shift_template": t.shift_template or "",
            "shift_date": t.shift_date or "",
            "amount": amt,
            "shortage_amount": short_amt,
            "paid_amount": paid_amt,
            "running_balance": running,
            "reason": reason_text,
            "entry_type": entry_type,
            "status": t.status or ""
        })
        
    emp_doc = frappe.db.get_value("Employee", employee, ["name", "employee_name", "department", "designation"], as_dict=True) or {"name": employee, "employee_name": employee}
    
    return {
        "employee": employee,
        "employee_name": emp_doc.get("employee_name") or employee,
        "department": emp_doc.get("department") or "",
        "designation": emp_doc.get("designation") or "",
        "start_date": start_date,
        "end_date": end_date,
        "opening_balance": opening_balance,
        "period_shortage": round(total_short, 2),
        "period_paid": round(total_paid, 2),
        "period_net": round(total_short - total_paid, 2),
        "closing_balance": running,
        "transactions": formatted_txns
    }


@frappe.whitelist()
def clear_staff_shorts_to_deductions(station=None, clearance_date=None, reason=None, deductions=None, post_journal=0):
    """
    Clears month-end staff shortage balances to salary deductions in bulk or individually.
    Creates credit entries in Staff Liability Ledger (reducing attendant shortage to 0.00).
    Optionally generates a balanced Journal Entry (Debit Salary OPEX, Credit CSA Shortfalls).
    """
    import json
    from frappe.utils import flt, getdate, nowdate
    
    if not station:
        station = frappe.defaults.get_user_default("station") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
        
    if not clearance_date:
        clearance_date = nowdate()
        
    if isinstance(deductions, str):
        deductions = json.loads(deductions)
        
    if not deductions or not isinstance(deductions, list):
        frappe.throw("No attendants provided for clearance.")
        
    if not reason:
        try:
            m_name = getdate(clearance_date).strftime('%B %Y')
        except Exception:
            m_name = "Month-End"
        reason = f"Salary Deduction - {m_name}"
        
    created_entries = []
    total_cleared = 0.0
    
    for item in deductions:
        emp_id = item.get("employee")
        amt = flt(item.get("amount"))
        if not emp_id or amt <= 0:
            continue
            
        emp_name = frappe.db.get_value("Employee", emp_id, "employee_name") or emp_id
        
        # Insert entry in Staff Liability Ledger with negative amount (credit/settlement)
        sll = frappe.get_doc({
            "doctype": "Staff Liability Ledger",
            "employee": emp_id,
            "date": clearance_date,
            "amount": -amt,
            "reason": f"{reason} ({emp_name})",
            "status": "Deducted"
        })
        sll.flags.ignore_permissions = True
        sll.insert()
        sll.submit()
        
        created_entries.append({
            "name": sll.name,
            "employee": emp_id,
            "employee_name": emp_name,
            "amount": amt,
            "date": clearance_date,
            "reason": sll.reason
        })
        total_cleared += amt
        
    # Optional: if post_journal is requested, post a Journal Entry
    je_name = None
    if (str(post_journal) in ("1", "true", "True")) and total_cleared > 0:
        company = frappe.defaults.get_user_default("company") or (frappe.db.get_value("Company", {}, "name") or "")
        shortfall_acc = None
        st_doc = frappe.get_doc("Fuel Station", station) if frappe.db.exists("Fuel Station", station) else None
        if st_doc and getattr(st_doc, "shortfall_account", None):
            shortfall_acc = st_doc.shortfall_account
        if not shortfall_acc:
            shortfall_acc = "CSA Shortfalls (Staff Liability) - KIL"
            if not frappe.db.exists("Account", shortfall_acc):
                shortfall_acc = "CSA Shortfalls - Galana Annex - KIL"
                
        salary_expense_acc = "Salary - KIL"
        if not frappe.db.exists("Account", salary_expense_acc):
            accs = frappe.db.sql_list("SELECT name FROM tabAccount WHERE account_name LIKE '%Salary%' AND root_type = 'Expense'")
            if accs:
                salary_expense_acc = accs[0]
                
        cost_center = getattr(st_doc, "cost_center", None) or "Main - KIL"
        
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.posting_date = clearance_date
        je.company = company
        je.user_remark = f"{reason} - {station} (Staff Shortages Cleared to Salary Deductions)"
        
        # Debit Salary Expense
        je.append("accounts", {
            "account": salary_expense_acc,
            "debit_in_account_currency": total_cleared,
            "cost_center": cost_center
        })
        # Credit Shortfall Account
        je.append("accounts", {
            "account": shortfall_acc,
            "credit_in_account_currency": total_cleared,
            "cost_center": cost_center
        })
        
        je.insert(ignore_permissions=True)
        je.submit()
        je_name = je.name

    frappe.db.commit()
    
    return {
        "success": True,
        "total_cleared": round(total_cleared, 2),
        "count": len(created_entries),
        "station": station,
        "clearance_date": clearance_date,
        "reason": reason,
        "journal_entry": je_name,
        "entries": created_entries
    }


@frappe.whitelist()
def clear_staff_credits_to_income(station=None, clearance_date=None, treatment="absorb", reason=None, credits=None, post_journal=0):
    """
    Clears month-end negative staff shortage balances (credits / overages) in bulk or individually.
    Creates positive entries in Staff Liability Ledger to bring the attendant's net balance to 0.00.
    Optionally generates a balanced Journal Entry:
      - If treatment == 'absorb': Debit CSA Shortfalls (Asset), Credit Shift Overages (Income).
      - If treatment == 'refund': Debit CSA Shortfalls (Asset), Credit Station Cash / Petty Cash (Asset).
      - If treatment == 'adjust': Debit CSA Shortfalls (Asset), Credit Shift Overages (Income).
    """
    import json
    from frappe.utils import flt, getdate, nowdate
    
    if not station:
        station = frappe.defaults.get_user_default("station") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
        
    if not clearance_date:
        clearance_date = nowdate()
        
    if isinstance(credits, str):
        credits = json.loads(credits)
        
    if not credits or not isinstance(credits, list):
        frappe.throw("No attendants provided for credit clearance.")
        
    if not treatment:
        treatment = "absorb"
        
    if not reason:
        try:
            m_name = getdate(clearance_date).strftime('%B %Y')
        except Exception:
            m_name = "Month-End"
        if treatment == "absorb":
            reason = f"Month-End Credit Absorbed into Station Income - {m_name}"
        elif treatment == "refund":
            reason = f"Credit Refund to Attendant - {m_name}"
        else:
            reason = f"Credit Balance Adjustment - {m_name}"
        
    created_entries = []
    total_cleared = 0.0
    
    for item in credits:
        emp_id = item.get("employee")
        amt = flt(item.get("amount"))
        if not emp_id or amt <= 0:
            continue
            
        emp_name = frappe.db.get_value("Employee", emp_id, "employee_name") or emp_id
        
        # Insert entry in Staff Liability Ledger with POSITIVE amount (debit/charge to zero out the credit)
        sll = frappe.get_doc({
            "doctype": "Staff Liability Ledger",
            "employee": emp_id,
            "date": clearance_date,
            "amount": amt,
            "reason": f"{reason} ({emp_name})",
            "status": "Deducted"
        })
        sll.flags.ignore_permissions = True
        sll.insert()
        sll.submit()
        
        created_entries.append({
            "name": sll.name,
            "employee": emp_id,
            "employee_name": emp_name,
            "amount": amt,
            "date": clearance_date,
            "reason": sll.reason
        })
        total_cleared += amt
        
    # Optional: if post_journal is requested, post a Journal Entry
    je_name = None
    if (str(post_journal) in ("1", "true", "True")) and total_cleared > 0:
        company = frappe.defaults.get_user_default("company") or (frappe.db.get_value("Company", {}, "name") or "")
        st_doc = frappe.get_doc("Fuel Station", station) if frappe.db.exists("Fuel Station", station) else None
        
        shortfall_acc = None
        if st_doc and getattr(st_doc, "shortfall_account", None):
            shortfall_acc = st_doc.shortfall_account
        if not shortfall_acc or not frappe.db.exists("Account", shortfall_acc):
            shortfall_acc = "CSA Shortfalls (Staff Liability) - KIL"
            if not frappe.db.exists("Account", shortfall_acc):
                shortfall_acc = "CSA Shortfalls - Galana Annex - KIL"
                
        # Offset account depending on treatment
        if treatment == "refund":
            offset_acc = getattr(st_doc, "cash_account", None)
            if not offset_acc or not frappe.db.exists("Account", offset_acc):
                offset_acc = "Shift Main Cash - KIL"
        else:
            # Absorb to Station Income / Shift Overages (read dynamically from Fuel Station first)
            offset_acc = getattr(st_doc, "overage_account", None) if st_doc else None
            if not offset_acc or not frappe.db.exists("Account", offset_acc):
                if station and "GALANA" in station.upper():
                    offset_acc = "Shift Overages - Galana Annex - KIL"
                else:
                    offset_acc = "Shift Overages - KIL"
            if not frappe.db.exists("Account", offset_acc):
                accs = frappe.db.sql_list("SELECT name FROM tabAccount WHERE account_name LIKE '%Overage%' AND root_type = 'Income'")
                if accs:
                    offset_acc = accs[0]
                else:
                    offset_acc = "Direct Income - KIL"
                    
        cost_center = getattr(st_doc, "cost_center", None) or "Main - KIL"
        
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.posting_date = clearance_date
        je.company = company
        je.user_remark = f"{reason} - {station} (Staff Credits Cleared/Absorbed)"
        
        # Debit Shortfall Account (reduces credit / restores asset to 0)
        je.append("accounts", {
            "account": shortfall_acc,
            "debit_in_account_currency": total_cleared,
            "cost_center": cost_center
        })
        # Credit Offset Account (Income or Cash)
        je.append("accounts", {
            "account": offset_acc,
            "credit_in_account_currency": total_cleared,
            "cost_center": cost_center
        })
        
        je.insert(ignore_permissions=True)
        je.submit()
        je_name = je.name

    frappe.db.commit()
    
    return {
        "success": True,
        "total_cleared": round(total_cleared, 2),
        "count": len(created_entries),
        "station": station,
        "clearance_date": clearance_date,
        "reason": reason,
        "treatment": treatment,
        "journal_entry": je_name,
        "entries": created_entries
    }


@frappe.whitelist()
def create_spa_bulk_stock_transfer(station_id, items, direction="Store to Forecourt"):
    if not station_id or not items:
        frappe.throw("Station ID and Items are required")
        
    import json
    if isinstance(items, str):
        items = json.loads(items)
        
    station = frappe.get_doc("Fuel Station", station_id)
    
    if not station.default_store_warehouse or not station.default_forecourt_warehouse:
        frappe.throw("Station must have both Default Store Warehouse and Default Forecourt Warehouse set.")
        
    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer"
    se.company = station.company if hasattr(station, 'company') and station.company else frappe.defaults.get_user_default("Company")
    if direction == "Forecourt to Store":
        se.from_warehouse = station.default_forecourt_warehouse
        se.to_warehouse = station.default_store_warehouse
    else:
        se.from_warehouse = station.default_store_warehouse
        se.to_warehouse = station.default_forecourt_warehouse
        
    stock_adj_account = frappe.get_cached_value("Company", se.company, "stock_adjustment_account")

    for it in items:
        item_code = it.get("item_code")
        qty = it.get("qty")
        if not item_code or not qty:
            continue
            
        try:
            qty = float(qty)
            if qty <= 0:
                continue
        except ValueError:
            continue
            
        row_dict = {
            "item_code": item_code,
            "qty": qty,
            "uom": frappe.db.get_value("Item", item_code, "stock_uom") or "Nos",
            "s_warehouse": se.from_warehouse,
            "t_warehouse": se.to_warehouse
        }
        if stock_adj_account:
            row_dict["expense_account"] = stock_adj_account

        se.append("items", row_dict)
        
    if not se.items:
        frappe.throw("No valid items to transfer")
        
    se.insert()
    se.submit()
    
    frappe.clear_messages()
    
    return {"status": "success", "message": "Bulk Stock Transfer completed successfully.", "name": se.name}

@frappe.whitelist()
def get_historical_stock_transfers(station_id, date_from=None, date_to=None, limit=None):
    if not station_id:
        frappe.throw("Station ID is required")
        
    station = frappe.get_doc("Fuel Station", station_id)
    if not station.default_store_warehouse or not station.default_forecourt_warehouse:
        return []
        
    w1 = station.default_store_warehouse
    w2 = station.default_forecourt_warehouse
    
    date_conditions = ""
    if date_from:
        date_conditions += f" AND se.posting_date >= '{date_from}'"
    if date_to:
        date_conditions += f" AND se.posting_date <= '{date_to}'"
        
    limit_num = int(limit) if limit else (1000 if (date_from or date_to) else 20)
        
    entries = frappe.db.sql(f"""
        SELECT DISTINCT se.name, se.posting_date, se.posting_time
        FROM `tabStock Entry` se
        JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
        WHERE se.docstatus = 1 AND se.stock_entry_type = 'Material Transfer'
        AND (
            (sed.s_warehouse = '{w1}' AND sed.t_warehouse = '{w2}') OR 
            (sed.s_warehouse = '{w2}' AND sed.t_warehouse = '{w1}')
        )
        {date_conditions}
        ORDER BY se.posting_date DESC, se.posting_time DESC
        LIMIT {limit_num}
    """, as_dict=1)
    
    for entry in entries:
        items = frappe.db.sql(f"""
            SELECT item_code, item_name, qty, uom, s_warehouse, t_warehouse
            FROM `tabStock Entry Detail`
            WHERE parent = '{entry.name}'
        """, as_dict=1)
        
        if items and items[0].get("s_warehouse") == w1:
            entry.direction = "Store to Forecourt"
        else:
            entry.direction = "Forecourt to Store"
            
        entry.items = items
        
    return entries


@frappe.whitelist()
def get_spa_stock_transfer_details(stock_entry_id):
    if not stock_entry_id:
        frappe.throw("Stock Entry ID is required")
        
    se = frappe.get_doc("Stock Entry", stock_entry_id)
    items = []
    for d in se.items:
        items.append({
            "item_code": d.item_code,
            "item_name": d.item_name or d.item_code,
            "qty": d.qty,
            "uom": d.uom,
            "s_warehouse": d.s_warehouse,
            "t_warehouse": d.t_warehouse
        })
        
    return {
        "name": se.name,
        "posting_date": se.posting_date,
        "posting_time": se.posting_time,
        "company": se.company,
        "from_warehouse": se.from_warehouse,
        "to_warehouse": se.to_warehouse,
        "items": items
    }


@frappe.whitelist()
def delete_spa_stock_transfer(stock_entry_id):
    if not stock_entry_id:
        frappe.throw("Stock Entry ID is required")
        
    if not frappe.db.exists("Stock Entry", stock_entry_id):
        frappe.throw(f"Stock Entry {stock_entry_id} not found")
        
    se = frappe.get_doc("Stock Entry", stock_entry_id)
    if se.docstatus == 1:
        se.cancel()
    elif se.docstatus == 0:
        frappe.delete_doc("Stock Entry", stock_entry_id, ignore_permissions=True)
        
    frappe.clear_messages()
    return {"status": "success", "message": f"Stock Transfer {stock_entry_id} deleted successfully."}


@frappe.whitelist()
def update_spa_stock_transfer(stock_entry_id, station_id, items, direction="Store to Forecourt"):
    if not stock_entry_id:
        frappe.throw("Stock Entry ID is required")
    if not station_id:
        frappe.throw("Station ID is required")
    if not items:
        frappe.throw("Items list is required")
        
    import json
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            frappe.throw("Invalid items data format")
            
    if not frappe.db.exists("Stock Entry", stock_entry_id):
        frappe.throw(f"Stock Entry {stock_entry_id} not found")
        
    station = frappe.get_doc("Fuel Station", station_id)
    if not station.default_store_warehouse or not station.default_forecourt_warehouse:
        frappe.throw("Station must have both Default Store Warehouse and Default Forecourt Warehouse configured.")
        
    old_se = frappe.get_doc("Stock Entry", stock_entry_id)
    posting_date = old_se.posting_date
    posting_time = old_se.posting_time
    company = old_se.company or (station.company if hasattr(station, 'company') and station.company else frappe.defaults.get_user_default("Company"))
    
    # Cancel old entry
    if old_se.docstatus == 1:
        old_se.cancel()
    elif old_se.docstatus == 0:
        frappe.delete_doc("Stock Entry", stock_entry_id, ignore_permissions=True)
    
    # Create new entry with updated contents
    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer"
    se.company = company
    se.posting_date = posting_date
    se.posting_time = posting_time or frappe.utils.nowtime()
    
    stock_adj_account = frappe.get_cached_value("Company", company, "stock_adjustment_account")
    
    for row in items:
        r_item = row.get("item") or row.get("item_code")
        r_qty = float(row.get("qty") or 0)
        r_dir = row.get("direction") or direction
        
        if not r_item or r_qty <= 0:
            continue
            
        from_w = station.default_store_warehouse
        to_w = station.default_forecourt_warehouse
        
        if r_dir == "Forecourt to Store":
            from_w = station.default_forecourt_warehouse
            to_w = station.default_store_warehouse
            
        row_dict = {
            "item_code": r_item,
            "qty": r_qty,
            "uom": frappe.db.get_value("Item", r_item, "stock_uom") or "Nos",
            "s_warehouse": from_w,
            "t_warehouse": to_w
        }
        if stock_adj_account:
            row_dict["expense_account"] = stock_adj_account
            
        se.append("items", row_dict)
        
    if not se.items:
        frappe.throw("No valid items with quantity > 0")
        
    se.insert(ignore_permissions=True)
    se.submit()
    
    frappe.clear_messages()
    return {"status": "success", "message": f"Stock Transfer updated successfully (New Entry: {se.name})", "name": se.name}



@frappe.whitelist()
def get_supplier_statement(station_id, card, date_from=None, date_to=None):
    if not station_id or not card:
        frappe.throw("Station ID and Supplier Card are required")
        
    # We want to fetch from Station Supplier Top Up
    # We might need to join with Shift Operation to filter by station
    # However, Station Supplier Top Up might not have station directly, it has 'shift'
    # Let's check Shift Operation first
    
    conditions = "docstatus = 1 AND card = %s"
    values = [card]
    
    if date_from:
        conditions += " AND date >= %s"
        values.append(date_from)
    if date_to:
        conditions += " AND date <= %s"
        values.append(date_to)
        
    # We need to ensure the shift belongs to this station
    # So we join
    
    sql = f"""
        SELECT t.name, t.date, t.shift, t.csa, t.rrn_number, t.mode_of_payment, t.amount
        FROM `tabStation Supplier Top Up` t
        JOIN `tabShift Operation` s ON t.shift = s.name
        WHERE {conditions} AND s.station = %s AND s.docstatus = 1
        ORDER BY t.date ASC, t.creation ASC
    """
    values.append(station_id)
    
    entries = frappe.db.sql(sql, values, as_dict=1)
    
    return entries


@frappe.whitelist()
def get_item_tax_and_tanks(item_code, station_id=None):
    from frappe.utils import flt
    
    # Get standard tax for item
    tax_rate = 0.0
    item = frappe.get_doc("Item", item_code)
    
    # Check Item Tax
    if item.taxes:
        for t in item.taxes:
            # Get the rate from Item Tax Template
            template = frappe.get_cached_doc("Item Tax Template", t.item_tax_template)
            for r in template.taxes:
                tax_rate = flt(r.tax_rate)
                break
            if tax_rate > 0:
                break
                
    # Get tanks if Fuel
    tanks = []
    if item.item_group == "Fuel":
        filters = {"fuel_product": item_code}
        if station_id:
            filters["station"] = station_id
        tanks = frappe.get_all("Fuel Tank", filters=filters, fields=["name", "tank_name", "capacity", "current_volume"])
        
    return {
        "tax_rate": tax_rate,
        "tanks": tanks
    }

@frappe.whitelist()
def get_past_shifts(start_date=None, end_date=None, limit=None):
    filters = {'status': 'Closed'}
    if start_date and end_date:
        filters['shift_date'] = ['between', [start_date, end_date]]
    elif start_date:
        filters['shift_date'] = ['>=', start_date]
    elif end_date:
        filters['shift_date'] = ['<=', end_date]
    
    limit_num = int(limit) if limit else (1000 if (start_date or end_date) else 20)
    
    shifts = frappe.get_all('Shift', filters=filters, fields=['name', 'shift_date', 'head_csa'], order_by='shift_date desc', limit_page_length=limit_num)
    
    for s in shifts:
        cashier_name = frappe.db.get_value('Employee', s.head_csa, 'employee_name')
        s['cashier_name'] = cashier_name or s.head_csa

    return shifts


def on_borrowed_product_inserted(doc, method=None):
    """
    When a Borrowed Product is recorded, create a Stock Entry.
    Borrowed Out => Material Issue
    Borrowed In => Material Receipt
    """
    import frappe
    if not doc.items:
        return
        
    station = frappe.get_doc("Fuel Station", doc.station)
    # Both use Store Warehouse
    warehouse = station.default_store_warehouse
    
    if not warehouse:
        frappe.throw(f"Fuel Station {doc.station} is missing Default Store Warehouse.")
        
    purpose = "Material Issue" if doc.type == "Borrowed Out" else "Material Receipt"
    
    se = frappe.new_doc("Stock Entry")
    se.purpose = purpose
    se.stock_entry_type = purpose
    se.posting_date = doc.date
    se.posting_time = frappe.utils.nowtime()
    se.company = station.company if hasattr(station, "company") and station.company else frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
    
    for item in doc.items:
        if purpose == "Material Issue":
            se.append("items", {
                "item_code": item.item_code,
                "qty": item.qty,
                "s_warehouse": warehouse,
                "cost_center": frappe.defaults.get_user_default("Cost Center") or getattr(station, 'cost_center', None)
            })
        else:
            se.append("items", {
                "item_code": item.item_code,
                "qty": item.qty,
                "t_warehouse": warehouse,
                "cost_center": frappe.defaults.get_user_default("Cost Center") or getattr(station, 'cost_center', None)
            })
            
    se.insert()
    se.submit()
    
    doc.db_set("stock_entry", se.name)



@frappe.whitelist()
def get_borrowed_product_details(docname):
    import frappe
    ensure_borrowed_product_schema()
    doc = frappe.get_doc("Borrowed Product", docname)
    items_out = []
    for i in doc.items:
        i_name = frappe.db.get_value("Item", i.item_code, "item_name") or i.item_code
        items_out.append({
            "item_code": i.item_code,
            "item_name": i_name,
            "qty": i.qty
        })
    return {
        "name": doc.name,
        "counterparty": doc.counterparty,
        "date": str(doc.date),
        "return_date": str(doc.return_date) if hasattr(doc, "return_date") and doc.return_date else "",
        "type": doc.type,
        "status": doc.status,
        "station": doc.station,
        "memo": doc.memo or "",
        "stock_entry": doc.stock_entry or "",
        "return_stock_entry": doc.return_stock_entry or "",
        "is_inter_station": getattr(doc, "is_inter_station", 0),
        "lending_station": getattr(doc, "lending_station", "") or "",
        "borrowing_station": getattr(doc, "borrowing_station", "") or "",
        "approval_status": getattr(doc, "approval_status", "") or "",
        "approved_by": getattr(doc, "approved_by", "") or "",
        "rejection_reason": getattr(doc, "rejection_reason", "") or "",
        "items": items_out
    }

@frappe.whitelist()
def return_borrowed_product(docname, return_date=None, returned_items=None):
    import frappe
    import json
    
    ensure_borrowed_product_schema()
    doc = frappe.get_doc("Borrowed Product", docname)
    
    if doc.status == "Returned":
        frappe.throw("Already returned.")
        
    if not return_date:
        return_date = frappe.utils.nowdate()
        
    if returned_items:
        if isinstance(returned_items, str):
            returned_items = json.loads(returned_items)
    else:
        # Default to all items on the borrow record
        returned_items = [{"item_code": i.item_code, "qty": i.qty} for i in doc.items]
        
    # Check if this is an Inter-Station loan
    if getattr(doc, "is_inter_station", 0) == 1:
        # Inter-station return: Material Transfer from borrowing_station store warehouse back to lending_station store warehouse
        lender_doc = frappe.get_doc("Fuel Station", doc.lending_station)
        borrower_doc = frappe.get_doc("Fuel Station", doc.borrowing_station)
        
        # Source is Borrower Store (returning it), Target is Lender Store (receiving it back)
        s_wh = borrower_doc.default_store_warehouse
        t_wh = lender_doc.default_store_warehouse
        
        if not s_wh or not t_wh:
            frappe.throw(f"Both stations must have a Default Store Warehouse configured (Borrower: {s_wh}, Lender: {t_wh})")
            
        company = (
            borrower_doc.company if hasattr(borrower_doc, "company") and borrower_doc.company
            else (frappe.db.get_value("Warehouse", s_wh, "company") if s_wh else None)
            or frappe.defaults.get_user_default("Company")
            or frappe.db.get_single_value("Global Defaults", "default_company")
        )
        
        se = frappe.new_doc("Stock Entry")
        se.purpose = "Material Transfer"
        se.stock_entry_type = "Material Transfer"
        se.posting_date = return_date
        se.posting_time = frappe.utils.nowtime()
        frappe.flags.warehouse_account_map = {}
        se.company = company
        
        has_items = False
        for r_item in returned_items:
            qty_val = float(r_item.get('qty', 0))
            if qty_val > 0:
                has_items = True
                se.append("items", {
                    "item_code": r_item['item_code'],
                    "qty": qty_val,
                    "s_warehouse": s_wh,
                    "t_warehouse": t_wh,
                    "cost_center": getattr(borrower_doc, 'cost_center', None) or frappe.defaults.get_user_default("Cost Center")
                })
        if not has_items:
            frappe.throw("No returned quantities provided.")
            
        se.flags.ignore_permissions = True
        se.insert(ignore_permissions=True)
        se.submit()
        
        is_partial = False
        for item in doc.items:
            returned_qty = next((float(r.get('qty', 0)) for r in returned_items if r['item_code'] == item.item_code), 0)
            if returned_qty < item.qty:
                is_partial = True
                
        doc.db_set("return_date", return_date)
        doc.db_set("return_stock_entry", se.name)
        doc.db_set("status", "Partially Returned" if is_partial else "Returned")
        frappe.db.commit()
        return "success"
        
    # Standard external partner return
    station = frappe.get_doc("Fuel Station", doc.station)
    warehouse = station.default_store_warehouse
    
    purpose = "Material Receipt" if doc.type == "Borrowed Out" else "Material Issue"
    
    se = frappe.new_doc("Stock Entry")
    se.purpose = purpose
    se.stock_entry_type = purpose
    se.posting_date = return_date
    se.posting_time = frappe.utils.nowtime()
    frappe.flags.warehouse_account_map = {}
    company = (
        station.company if hasattr(station, "company") and station.company
        else (frappe.db.get_value("Warehouse", warehouse, "company") if warehouse else None)
        or frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )
    se.company = company
    
    has_items = False
    for r_item in returned_items:
        qty_val = float(r_item.get('qty', 0))
        if qty_val > 0:
            has_items = True
            if purpose == "Material Issue":
                se.append("items", {
                    "item_code": r_item['item_code'],
                    "qty": qty_val,
                    "s_warehouse": warehouse,
                    "cost_center": frappe.defaults.get_user_default("Cost Center") or getattr(station, 'cost_center', None)
                })
            else:
                se.append("items", {
                    "item_code": r_item['item_code'],
                    "qty": qty_val,
                    "t_warehouse": warehouse,
                    "cost_center": frappe.defaults.get_user_default("Cost Center") or getattr(station, 'cost_center', None)
                })
                
    if not has_items:
        frappe.throw("No returned quantities provided.")
        
    se.flags.ignore_permissions = True
    se.insert(ignore_permissions=True)
    se.submit()
    
    # Check if partially returned
    is_partial = False
    for item in doc.items:
        returned_qty = next((float(r.get('qty', 0)) for r in returned_items if r['item_code'] == item.item_code), 0)
        if returned_qty < item.qty:
            is_partial = True
            
    doc.db_set("return_date", return_date)
    doc.db_set("return_stock_entry", se.name)
    doc.db_set("status", "Partially Returned" if is_partial else "Returned")
    frappe.db.commit()
    return "success"

@frappe.whitelist()
def undo_borrowed_product_return(docname):
    """
    Cancels the return Stock Entry for this borrowed product,
    clears return_date and return_stock_entry, and reverts status to Pending Return.
    """
    import frappe
    doc = frappe.get_doc("Borrowed Product", docname)
    if doc.status not in ("Returned", "Partially Returned"):
        frappe.throw(f"Borrowed Product {docname} is not in Returned status.")
        
    if doc.return_stock_entry and frappe.db.exists("Stock Entry", doc.return_stock_entry):
        try:
            se = frappe.get_doc("Stock Entry", doc.return_stock_entry)
            if se.docstatus == 1:
                se.flags.ignore_permissions = True
                se.cancel()
        except Exception as e:
            frappe.log_error(f"Error cancelling return stock entry {doc.return_stock_entry}: {e}")
            
    doc.db_set("return_stock_entry", None)
    if hasattr(doc, "return_date"):
        doc.db_set("return_date", None)
    doc.db_set("status", "Pending Return")
    frappe.db.commit()
    return {"status": "success", "message": f"Return for {docname} cancelled. Status reverted to Pending Return."}

@frappe.whitelist()
def edit_borrowed_product_return(docname, return_date, memo=None):
    """
    Updates the return_date (and optionally memo) for a returned borrowed product,
    and syncs the posting_date of the return Stock Entry.
    """
    import frappe
    doc = frappe.get_doc("Borrowed Product", docname)
    if not return_date:
        frappe.throw("Return Date is required.")
        
    doc.db_set("return_date", return_date)
    if memo is not None:
        doc.db_set("memo", memo)
        
    if doc.return_stock_entry and frappe.db.exists("Stock Entry", doc.return_stock_entry):
        frappe.db.set_value("Stock Entry", doc.return_stock_entry, "posting_date", return_date)
        frappe.db.sql("""
            UPDATE `tabStock Ledger Entry`
            SET posting_date = %s
            WHERE voucher_type = 'Stock Entry' AND voucher_no = %s
        """, (return_date, doc.return_stock_entry))
        
    frappe.db.commit()
    return {"status": "success", "message": f"Return date for {docname} updated to {return_date}."}

@frappe.whitelist()
def delete_borrowed_product(docname):
    """
    Deletes a borrowed product record. If stock entries exist, cancels them first.
    """
    import frappe
    doc = frappe.get_doc("Borrowed Product", docname)
    
    # 1. Cancel return stock entry if any
    if doc.return_stock_entry and frappe.db.exists("Stock Entry", doc.return_stock_entry):
        try:
            se_ret = frappe.get_doc("Stock Entry", doc.return_stock_entry)
            if se_ret.docstatus == 1:
                se_ret.flags.ignore_permissions = True
                se_ret.cancel()
        except Exception as e:
            frappe.log_error(f"Error cancelling return stock entry on delete: {e}")
            
    # 2. Cancel initial stock entry if any
    if doc.stock_entry and frappe.db.exists("Stock Entry", doc.stock_entry):
        try:
            se_init = frappe.get_doc("Stock Entry", doc.stock_entry)
            if se_init.docstatus == 1:
                se_init.flags.ignore_permissions = True
                se_init.cancel()
        except Exception as e:
            frappe.log_error(f"Error cancelling initial stock entry on delete: {e}")
            
    # 3. Delete document
    doc.delete(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": f"Borrowed Product {docname} deleted successfully."}

@frappe.whitelist()
def edit_borrowed_product(docname, date=None, counterparty=None, memo=None):
    """
    Updates date, counterparty, and/or memo on an active borrowed product.
    If date changes, syncs the initial Stock Entry AND Stock Ledger Entry posting_date.
    """
    import frappe
    doc = frappe.get_doc("Borrowed Product", docname)
    if date:
        doc.db_set("date", date)
        if doc.stock_entry and frappe.db.exists("Stock Entry", doc.stock_entry):
            frappe.db.set_value("Stock Entry", doc.stock_entry, "posting_date", date)
            frappe.db.sql("""
                UPDATE `tabStock Ledger Entry`
                SET posting_date = %s
                WHERE voucher_type = 'Stock Entry' AND voucher_no = %s
            """, (date, doc.stock_entry))
    if counterparty:
        doc.db_set("counterparty", counterparty)
    if memo is not None:
        doc.db_set("memo", memo)
        
    frappe.db.commit()
    return {"status": "success", "message": f"Borrowed Product {docname} updated successfully."}

@frappe.whitelist()
def get_inventory_sales_history(station, from_date=None, to_date=None, search=None, limit=None, shift=None):
    conditions = ["s.station = %s", "s.docstatus < 2"]
    values = [station]
    
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if shift:
        conditions.append("(s.shift_template = %s OR s.name = %s)")
        values.extend([shift, shift])
    if search:
        conditions.append("(sis.item LIKE %s OR sis.sold_by LIKE %s OR i.item_name LIKE %s OR i.item_group LIKE %s OR s.shift_template LIKE %s OR s.name LIKE %s OR sis.entry_number LIKE %s)")
        s_val = f"%{search}%"
        values.extend([s_val, s_val, s_val, s_val, s_val, s_val, s_val])
        
    limit_num = int(limit) if limit else (2000 if (from_date or to_date or search or shift) else 200)
        
    query = f"""
        SELECT 
            sis.name,
            sis.parent as shift,
            sis.parent as parent,
            sis.idx,
            sis.entry_number,
            sis.item,
            COALESCE(i.item_name, sis.item) as item_name,
            COALESCE(i.item_group, '') as item_group,
            sis.quantity,
            sis.uom_multiplier,
            sis.total_volume,
            sis.selling_price,
            sis.amount,
            sis.sold_by,
            sis.is_invoice_sale,
            sis.reference_invoice,
            sis.creation,
            s.shift_date,
            s.shift_template,
            s.shift_name_display
        FROM `tabShift Inventory Sale` sis
        JOIN `tabShift` s ON sis.parent = s.name
        LEFT JOIN `tabItem` i ON sis.item = i.name
        WHERE {' AND '.join(conditions)}
        ORDER BY COALESCE(sis.entry_number, 0) DESC, s.shift_date DESC, sis.creation DESC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, values, as_dict=True)


@frappe.whitelist()
def get_next_inventory_sale_number(station=None):
    from frappe.utils import cint
    max_entry = frappe.db.sql("""
        SELECT MAX(entry_number) 
        FROM `tabShift Inventory Sale`
    """)[0][0]
    next_num = (cint(max_entry) if max_entry else 1000) + 1
    return {"max_num": cint(max_entry) or 1000, "next_entry_number": next_num}


@frappe.whitelist()
def get_station_cards_history(station, from_date=None, to_date=None, card=None, csa=None, shift_type=None, limit=None):
    conditions = ["s.station = %s", "sc.docstatus < 2"]
    values = [station]
    
    if from_date:
        conditions.append("sc.date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("sc.date <= %s")
        values.append(to_date)
    if card:
        conditions.append("sc.card = %s")
        values.append(card)
    if csa:
        conditions.append("sc.csa = %s")
        values.append(csa)
    if shift_type:
        conditions.append("s.shift_template LIKE %s")
        values.append(f"%{shift_type}%")
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or card or csa or shift_type) else 20)
    
    query = f"""
        SELECT 
            sc.name,
            sc.date,
            sc.creation,
            sc.card,
            sc.csa,
            sc.receipt_no,
            sc.amount,
            sc.memo,
            s.name as shift,
            s.shift_template as shift_template
        FROM `tabStation Cards` sc
        JOIN `tabShift` s ON sc.shift = s.name
        WHERE {' AND '.join(conditions)}
        ORDER BY sc.date DESC, sc.creation DESC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, tuple(values), as_dict=True)

@frappe.whitelist()
def get_station_card_types(station=None):
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station")
    
    cond = "WHERE status = 'Active'"
    params = {}
    if station:
        cond += " AND (is_multi_station = 1 OR station = %(station)s OR station IS NULL OR station = '')"
        params["station"] = station
        
    return frappe.db.sql(f"""
        SELECT name, card_name, is_multi_station, station, default_account
        FROM `tabStation Card Type`
        {cond}
        ORDER BY card_name ASC
    """, params, as_dict=True)


@frappe.whitelist()
def get_mpesa_tills_history(station=None, from_date=None, to_date=None, till=None, shift_type=None, limit=None):
    conditions = ["s.docstatus < 2", "mp.posted = 1"]
    values = []
    
    if station:
        conditions.append("s.station = %s")
        values.append(station)
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if till:
        conditions.append("mp.mpesa_till = %s")
        values.append(till)
    if shift_type:
        conditions.append("s.shift_template LIKE %s")
        values.append(f"%{shift_type}%")
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or till or shift_type) else 50)
    
    query = f"""
        SELECT 
            mp.name,
            mp.parent as shift,
            s.shift_date,
            s.shift_template,
            s.station,
            mp.mpesa_till,
            mp.opening_balance,
            mp.closing_balance,
            mp.transfers_made,
            mp.amount,
            mp.bank_name,
            mp.posted,
            mp.csa,
            mp.creation
        FROM `tabShift M-Pesa Payment` mp
        JOIN `tabShift` s ON mp.parent = s.name
        WHERE {' AND '.join(conditions)}
        ORDER BY s.shift_date DESC, s.creation DESC, mp.mpesa_till ASC, mp.idx ASC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, tuple(values), as_dict=True)

@frappe.whitelist()
def get_meter_readings_history(station=None, from_date=None, to_date=None, pump_group=None, nozzle=None, shift_type=None, limit=None):
    conditions = [
        "s.docstatus < 2",
        "(pmr.closing_electronic_meter > 0 OR pmr.closing_manual_meter > 0)"
    ]
    values = []
    
    if station:
        conditions.append("s.station = %s")
        values.append(station)
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if pump_group:
        conditions.append("pn.pump_group = %s")
        values.append(pump_group)
    if nozzle:
        conditions.append("pmr.pump_nozzle = %s")
        values.append(nozzle)
    if shift_type:
        conditions.append("s.shift_template LIKE %s")
        values.append(f"%{shift_type}%")
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or pump_group or nozzle or shift_type) else 100)
    
    query = f"""
        SELECT 
            pmr.name,
            pmr.parent as shift,
            s.shift_date,
            s.shift_template,
            s.station,
            pmr.pump_nozzle,
            pn.pump_group,
            COALESCE(ft.fuel_product, pn.fuel_tank) as fuel_type,
            pmr.opening_electronic_meter,
            pmr.closing_electronic_meter,
            pmr.sales_quantity_electronic,
            pmr.opening_manual_meter,
            pmr.closing_manual_meter,
            pmr.sales_quantity_manual,
            pmr.variance,
            pmr.creation
        FROM `tabPump Meter Reading` pmr
        JOIN `tabShift` s ON pmr.parent = s.name
        LEFT JOIN `tabPump Nozzle` pn ON pmr.pump_nozzle = pn.name
        LEFT JOIN `tabFuel Tank` ft ON pn.fuel_tank = ft.name
        WHERE {' AND '.join(conditions)}
        ORDER BY s.shift_date DESC, s.creation DESC, pn.pump_group ASC, pmr.idx ASC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, tuple(values), as_dict=True)

@frappe.whitelist()
def get_shift_invoices_history(station, from_date=None, to_date=None, customer=None, limit=None):
    conditions = ["s.station = %s", "s.docstatus < 2"]
    values = [station]
    
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if customer:
        conditions.append("si.customer = %s")
        values.append(customer)
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or customer) else 20)
        
    query = f"""
        SELECT 
            si.name, si.parent as shift, s.shift_date, s.shift_template, si.customer,
            IFNULL(cust.customer_name, si.customer) as customer_name,
            si.purchase_order, si.vehicle_registration, si.item,
            IFNULL(it.item_name, si.item) as item_name,
            si.quantity, si.rate, 
            COALESCE(si.gross_amount, (si.quantity * si.rate)) as gross_amount,
            si.discount_amount, si.discount_csa, si.discount_reason,
            IFNULL(e_disc.employee_name, si.discount_csa) as discount_csa_name,
            si.amount, si.entry_number, si.csa, 
            IFNULL(e_csa.employee_name, si.csa) as csa_name,
            si.inventory_csa,
            IFNULL(e_inv.employee_name, si.inventory_csa) as inventory_csa_name
        FROM `tabShift Invoice` si
        JOIN `tabShift` s ON si.parent = s.name
        LEFT JOIN `tabCustomer` cust ON si.customer = cust.name
        LEFT JOIN `tabItem` it ON si.item = it.name
        LEFT JOIN `tabEmployee` e_csa ON (si.csa = e_csa.name OR si.csa = e_csa.user_id)
        LEFT JOIN `tabEmployee` e_inv ON (si.inventory_csa = e_inv.name OR si.inventory_csa = e_inv.user_id)
        LEFT JOIN `tabEmployee` e_disc ON (si.discount_csa = e_disc.name OR si.discount_csa = e_disc.user_id)
        WHERE {' AND '.join(conditions)}
        ORDER BY 
            CASE 
                WHEN si.entry_number LIKE 'INV%%' THEN CAST(SUBSTRING(si.entry_number, 4) AS UNSIGNED) 
                ELSE 0 
            END DESC,
            s.shift_date DESC,
            si.creation DESC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, tuple(values), as_dict=True)


@frappe.whitelist()
def get_next_shift_invoice_number(station=None):
    from frappe.utils import cint
    res = frappe.db.sql("""
        SELECT DISTINCT entry_number 
        FROM `tabShift Invoice` 
        WHERE entry_number LIKE 'INV%'
    """, as_dict=True)
    
    max_num = 0
    for r in res:
        val = (r.entry_number or "").replace("INV", "").strip()
        if val.isdigit():
            num = int(val)
            if num > max_num:
                max_num = num
                
    next_num = max_num + 1
    next_inv = f"INV{next_num:03d}"
    return {"max_num": max_num, "next_invoice_number": next_inv}


@frappe.whitelist()
def get_shift_discounts_report(station=None, shift_id=None, from_date=None, to_date=None, customer=None):
    if not station and not shift_id:
        station = frappe.db.get_value("Fuel Station", {}, "name") or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
        
    conditions = ["s.docstatus < 2", "si.discount_amount > 0"]
    values = []
    
    if station:
        conditions.append("s.station = %s")
        values.append(station)
    if shift_id:
        conditions.append("s.name = %s")
        values.append(shift_id)
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if customer:
        conditions.append("si.customer = %s")
        values.append(customer)
        
    query = f"""
        SELECT 
            si.name, si.parent as shift, s.shift_date, s.shift_template, s.station,
            si.customer, si.entry_number, si.purchase_order, si.vehicle_registration,
            si.item, item.item_name, item.item_group,
            si.quantity, si.rate, 
            COALESCE(si.gross_amount, (si.quantity * si.rate)) as gross_amount,
            si.discount_amount,
            COALESCE(si.discount_csa, si.csa) as discount_csa,
            si.discount_reason,
            si.amount as net_amount,
            si.csa as issuer_csa,
            emp_disc.employee_name as discount_csa_name,
            emp_iss.employee_name as issuer_csa_name,
            cust.customer_name
        FROM `tabShift Invoice` si
        JOIN `tabShift` s ON si.parent = s.name
        LEFT JOIN `tabItem` item ON si.item = item.name
        LEFT JOIN `tabCustomer` cust ON si.customer = cust.name
        LEFT JOIN `tabEmployee` emp_disc ON COALESCE(si.discount_csa, si.csa) = emp_disc.name
        LEFT JOIN `tabEmployee` emp_iss ON si.csa = emp_iss.name
        WHERE {' AND '.join(conditions)}
        ORDER BY s.shift_date DESC, si.creation DESC
    """
    rows = frappe.db.sql(query, values, as_dict=True)
    
    total_gross = sum(float(r.gross_amount or 0) for r in rows)
    total_discounts = sum(float(r.discount_amount or 0) for r in rows)
    total_net = sum(float(r.net_amount or 0) for r in rows)
    
    return {
        "discounts": rows,
        "count": len(rows),
        "total_gross": round(total_gross, 2),
        "total_discounts": round(total_discounts, 2),
        "total_net": round(total_net, 2),
        "summary": {
            "total_count": len(rows),
            "total_gross": round(total_gross, 2),
            "total_discounts": round(total_discounts, 2),
            "total_net": round(total_net, 2)
        }
    }

@frappe.whitelist()
def get_customer_payments_history(station, from_date=None, to_date=None, customer=None, limit=None):
    conditions = ["s.station = %s"]
    values = [station]
    
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if customer:
        conditions.append("cp.customer = %s")
        values.append(customer)
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or customer) else 20)
        
    query = f"""
        SELECT 
            cp.name, cp.shift, s.shift_date, s.shift_template, cp.customer,
            IFNULL(cust.customer_name, cp.customer) as customer_name,
            cp.csa, 
            IFNULL(e.employee_name, cp.csa) as csa_name,
            cp.mode_of_payment, cp.amount, cp.date, cp.creation
        FROM `tabCustomer Payment` cp
        JOIN `tabShift` s ON cp.shift = s.name
        LEFT JOIN `tabCustomer` cust ON cp.customer = cust.name
        LEFT JOIN `tabEmployee` e ON (cp.csa = e.name OR cp.csa = e.user_id)
        WHERE {' AND '.join(conditions)}
        ORDER BY s.shift_date DESC, cp.creation DESC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, values, as_dict=True)


@frappe.whitelist()
def get_station_payment_modes(station=None):
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station")
    
    has_custom_field = frappe.db.has_column("Mode of Payment", "custom_fuel_station")
    fields = ["name", "type"]
    if has_custom_field:
        fields.append("custom_fuel_station")
        
    all_mops = frappe.get_all("Mode of Payment", filters={"enabled": 1}, fields=fields, order_by="name asc")
    
    if not station:
        return [m.name for m in all_mops]
        
    st_lower = station.lower().strip()
    is_galana = "galana" in st_lower
    is_rubis = "rubis" in st_lower or "poa" in st_lower or "west" in st_lower
    
    filtered = []
    for m in all_mops:
        m_name = m.name
        m_station = getattr(m, "custom_fuel_station", None)
        
        # 1. Explicit station mapping takes top priority
        if m_station:
            if m_station.strip().lower() == st_lower:
                filtered.append(m_name)
            continue
            
        # 2. Universal payment modes (apply to all stations if no station is set)
        if m_name in ["Cash", "MPESA"]:
            filtered.append(m_name)
            continue
            
        # 3. Fallback name-matching if custom_fuel_station is not filled
        m_lower = m_name.lower()
        if is_galana:
            if "galana" in m_lower and "rubis" not in m_lower:
                filtered.append(m_name)
        elif is_rubis:
            if "galana" not in m_lower:
                filtered.append(m_name)
        else:
            if st_lower in m_lower or (not any(k in m_lower for k in ["galana", "rubis"])):
                filtered.append(m_name)
                
    order_map = {"Cash": 1, "MPESA": 2}
    filtered.sort(key=lambda x: (order_map.get(x, 10), x))
    return filtered


@frappe.whitelist()
def get_topups_history(station=None, from_date=None, to_date=None, limit=None):
    filters = []
    if station:
        filters.append(f"s.station = '{station}'")
    if from_date:
        filters.append(f"t.date >= '{from_date}'")
    if to_date:
        filters.append(f"t.date <= '{to_date}'")
        
    filter_cond = " AND ".join(filters)
    if filter_cond:
        filter_cond = " AND " + filter_cond
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date) else 20)
        
    sql = f'''
        SELECT 
            t.name, t.date, t.shift, t.creation, t.card, t.csa, 
            t.rrn_number, t.mode_of_payment, t.amount, s.shift_date, s.shift_template
        FROM `tabStation Supplier Top Up` t
        LEFT JOIN `tabShift` s ON t.shift = s.name
        WHERE t.docstatus < 2 {filter_cond}
        ORDER BY t.date DESC, t.creation DESC
        LIMIT {limit_num}
    '''
    return frappe.db.sql(sql, as_dict=True)

@frappe.whitelist()
def update_supplier_topup(name, card=None, csa=None, rrn_number=None, mode_of_payment=None, amount=None):
    from frappe.utils import flt
    if not name:
        frappe.throw("Top-Up ID is required")
    doc = frappe.get_doc("Station Supplier Top Up", name)
    if card:
        doc.card = card
    if csa:
        doc.csa = csa
    if rrn_number is not None:
        doc.rrn_number = str(rrn_number).strip()
    if mode_of_payment:
        doc.mode_of_payment = mode_of_payment
    if amount is not None:
        doc.amount = flt(amount)
        
    doc.save(ignore_permissions=True)
    return {"status": "success", "message": "Supplier Top-Up updated successfully"}

@frappe.whitelist()
def delete_supplier_topup(name):
    if not name:
        frappe.throw("Top-Up ID is required")
    frappe.delete_doc("Station Supplier Top Up", name, ignore_permissions=True)
    return {"status": "success", "message": "Supplier Top-Up deleted successfully"}


@frappe.whitelist()
def update_station_rtt(name, pump_nozzle=None, csa=None, item=None, amount=None, volume_returned=None, memo=None):
    from frappe.utils import flt
    if not name:
        frappe.throw("RTT ID is required")
    doc = frappe.get_doc("Station Return To Tank", name)

    if doc.shift:
        shift_status = frappe.db.get_value("Shift", doc.shift, "status")
        if shift_status != "Open":
            frappe.throw("Cannot modify Return To Tank for a closed/locked shift.")

    if pump_nozzle:
        doc.pump_nozzle = pump_nozzle
    if csa:
        doc.csa = csa
    if item:
        doc.item = item
    if amount is not None:
        doc.amount = flt(amount)
    if volume_returned is not None:
        doc.volume_returned = flt(volume_returned)
    if memo is not None:
        doc.memo = memo

    doc.save(ignore_permissions=True)
    return {"status": "success", "message": "Return To Tank updated successfully"}


@frappe.whitelist()
def delete_station_rtt(name):
    if not name:
        frappe.throw("RTT ID is required")
    doc = frappe.get_doc("Station Return To Tank", name)

    if doc.shift:
        shift_status = frappe.db.get_value("Shift", doc.shift, "status")
        if shift_status != "Open":
            frappe.throw("Cannot delete Return To Tank for a closed/locked shift.")

    frappe.delete_doc("Station Return To Tank", name, ignore_permissions=True)
    return {"status": "success", "message": "Return To Tank deleted successfully"}


@frappe.whitelist()
def get_shift_dips_history(station=None, from_date=None, to_date=None, tank=None, shift_id=None, limit=None):
    conditions = ["s.docstatus < 2"]
    values = []
    
    if station:
        conditions.append("s.station = %s")
        values.append(station)
    if shift_id:
        conditions.append("s.name = %s")
        values.append(shift_id)
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if tank:
        conditions.append("sd.fuel_tank = %s")
        values.append(tank)
        
    limit_num = int(limit) if limit else (1000 if (from_date or to_date or tank or shift_id) else 20)
        
    query = f"""
        SELECT 
            sd.name, sd.parent as shift, s.shift_date, s.shift_template, s.status as shift_status,
            s.station, sd.fuel_tank, sd.opening_dip, sd.closing_dip, sd.expected_stock, sd.variance,
            (COALESCE(sd.opening_dip, 0) - COALESCE(sd.closing_dip, 0)) as diff_dip,
            sd.creation, sd.modified
        FROM `tabDip Stick Reading` sd
        JOIN `tabShift` s ON sd.parent = s.name
        WHERE {' AND '.join(conditions)}
        ORDER BY s.shift_date DESC, sd.creation DESC, sd.name DESC
        LIMIT {limit_num}
    """
    return frappe.db.sql(query, values, as_dict=True)


@frappe.whitelist()
def update_dip_reading(reading_id, closing_dip=None, opening_dip=None):
    from frappe.utils import flt
    if not reading_id:
        frappe.throw("Reading ID is required")
        
    parent_shift = frappe.db.get_value("Dip Stick Reading", reading_id, "parent")
    if not parent_shift:
        frappe.throw("Dip Stick Reading not found")
        
    shift_doc = frappe.get_doc("Shift", parent_shift)
    
    # Check shift status
    if shift_doc.status != "Open":
        frappe.throw("This shift is closed. Dip readings can only be modified for open shifts.")
        
    row_found = False
    for r in shift_doc.dip_stick_readings:
        if r.name == reading_id:
            if closing_dip is not None and str(closing_dip).strip() != "":
                r.closing_dip = flt(closing_dip)
            else:
                r.closing_dip = None
            if opening_dip is not None and str(opening_dip).strip() != "":
                r.opening_dip = flt(opening_dip)
            row_found = True
            break
            
    if not row_found:
        frappe.throw(f"Reading row {reading_id} not found in shift {parent_shift}")
        
    shift_doc.save(ignore_permissions=True)
    return {"status": "success", "message": "Dip Stick reading updated successfully"}


@frappe.whitelist()
def clear_dip_reading(reading_id):
    if not reading_id:
        frappe.throw("Reading ID is required")
        
    parent_shift = frappe.db.get_value("Dip Stick Reading", reading_id, "parent")
    if not parent_shift:
        frappe.throw("Dip Stick Reading not found")
        
    shift_doc = frappe.get_doc("Shift", parent_shift)
    
    if shift_doc.status != "Open":
        frappe.throw("This shift is closed. Dip readings can only be cleared for open shifts.")
        
    for r in shift_doc.dip_stick_readings:
        if r.name == reading_id:
            r.closing_dip = None
            break
            
    shift_doc.save(ignore_permissions=True)
    return {"status": "success", "message": "Dip Stick reading cleared successfully"}


@frappe.whitelist()
def get_historical_greasing_sales(from_date=None, to_date=None, csa=None, vehicle_type=None, station=None):
    from frappe.utils import flt, cint
    
    conditions = ["s.docstatus < 2"]
    values = []
    
    if from_date:
        conditions.append("s.shift_date >= %s")
        values.append(from_date)
    if to_date:
        conditions.append("s.shift_date <= %s")
        values.append(to_date)
    if station:
        conditions.append("s.station = %s")
        values.append(station)
    if csa:
        conditions.append("g.csa = %s")
        values.append(csa)
    if vehicle_type:
        conditions.append("g.vehicle_type = %s")
        values.append(vehicle_type)
        
    where_clause = " AND ".join(conditions)
    
    services = frappe.db.sql(f"""
        SELECT 
            g.name,
            g.parent as shift,
            s.shift_date,
            s.shift_name_display,
            s.station,
            g.csa,
            g.vehicle_type,
            g.number_of_vehicles,
            g.amount_per_vehicle,
            g.total_amount,
            g.is_invoice_sale,
            g.reference_invoice
        FROM `tabShift Greasing Sale` g
        INNER JOIN `tabShift` s ON g.parent = s.name
        WHERE {where_clause}
        ORDER BY s.shift_date DESC, g.creation DESC
    """, values, as_dict=True)
    
    # Also fetch shift level inventory & usage summary
    shift_conditions = ["docstatus < 2"]
    shift_values = []
    if from_date:
        shift_conditions.append("shift_date >= %s")
        shift_values.append(from_date)
    if to_date:
        shift_conditions.append("shift_date <= %s")
        shift_values.append(to_date)
    if station:
        shift_conditions.append("station = %s")
        shift_values.append(station)
        
    shift_where = " AND ".join(shift_conditions)
    shift_summaries = frappe.db.sql(f"""
        SELECT 
            name as shift,
            shift_date,
            shift_name_display,
            station,
            grease_opening_balance,
            grease_top_up,
            grease_closing_balance,
            grease_used,
            total_greasing_sales
        FROM `tabShift`
        WHERE {shift_where} AND (grease_used > 0 OR total_greasing_sales > 0 OR grease_opening_balance > 0)
        ORDER BY shift_date DESC, creation DESC
    """, shift_values, as_dict=True)
    
    total_revenue = sum([flt(s.total_amount) for s in services])
    total_vehicles = sum([cint(s.number_of_vehicles) for s in services])
    total_grease_kg = sum([flt(sh.grease_used) for sh in shift_summaries])
    
    return {
        "services": services,
        "shift_summaries": shift_summaries,
        "total_revenue": total_revenue,
        "total_vehicles": total_vehicles,
        "total_grease_kg": total_grease_kg
    }


@frappe.whitelist()
def delete_greasing_sale(shift_name, row_name):
    from frappe.utils import cint
    if not shift_name or not row_name:
        frappe.throw("Shift name and Row name are required")
        
    shift = frappe.get_doc("Shift", shift_name)
    if shift.status != "Open" and not (frappe.user.has_role("System Manager") or frappe.user.has_role("Fuel Station Owner")):
        frappe.throw("This shift is closed. Only System Managers or Fuel Station Owners can modify closed shift data.")
        
    for row in shift.greasing_sales:
        if row.name == row_name and cint(getattr(row, "is_invoice_sale", 0)):
            ref = getattr(row, "reference_invoice", "") or "unknown"
            frappe.throw(f"This greasing service was automatically posted from Invoice #{ref}. Please edit or delete that invoice directly in the Invoices tab.")
            
    shift.greasing_sales = [r for r in shift.greasing_sales if r.name != row_name]
    frappe.db.sql("DELETE FROM `tabShift Greasing Sale` WHERE name = %s AND parent = %s", (row_name, shift_name))
    shift.save(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": "Greasing service deleted successfully", "doc": frappe.get_doc("Shift", shift_name)}


@frappe.whitelist()
def download_debtors_statement_pdf(customer_id=None, customer=None, start_date=None, end_date=None, station=None, vehicle=None):
    from frappe.utils.pdf import get_pdf
    from frappe.utils import formatdate, flt
    import frappe.utils
    
    cust_id = customer_id or customer
    if not cust_id:
        frappe.throw("Customer ID is required to generate statement PDF.")
        
    data = get_detailed_customer_statement(customer_id=cust_id, customer=cust_id, start_date=start_date, end_date=end_date)
    if not data:
        frappe.throw(f"No statement data found for customer {cust_id}.")
        
    cust = data.get("customer", {})
    cust_name = cust.get("name") or cust_id
    txns = data.get("transactions", [])
    
    veh_filter = (vehicle or "").strip()
    if veh_filter and veh_filter.lower() != 'all':
        txns = [t for t in txns if (t.get('vehicle_registration') or '').strip().upper() == veh_filter.upper()]

    st_filter = (frappe.form_dict.get('selected_station') or frappe.form_dict.get('filter_station') or "").strip()
    if st_filter and st_filter.lower() != 'all':
        txns = [t for t in txns if st_filter.lower() in (t.get('station') or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")).lower()]
        
    is_filtered = bool((veh_filter and veh_filter.lower() != 'all') or (st_filter and st_filter.lower() != 'all'))
    tot_litres = sum(flt(t.get('quantity') or 0) for t in txns)
    period_invoices = sum(flt(t.get('debit') or 0) for t in txns) if is_filtered else flt(data.get('period_invoices'))
    period_payments = sum(flt(t.get('credit') or 0) for t in txns) if is_filtered else flt(data.get('period_payments'))
    
    if not station:
        station = frappe.db.get_value("Fuel Station", {}, "station_name") or frappe.db.get_value("Fuel Station", {}, "name") or "RUBIS ENERGY - KILIBET SERVICE STATION"
        
    def fmt_num(val):
        try:
            v = flt(val)
            return f"{v:,.2f}"
        except:
            return "0.00"
            
    def fmt_dt(d_str):
        try:
            return formatdate(d_str, "dd/mm/yyyy")
        except:
            return str(d_str or "--")
            
    rows_html = ""
    # Opening balance
    rows_html += f"""
        <tr style="background: #f8fafc; font-weight: bold;">
            <td>{fmt_dt(data.get('start_date'))}</td>
            <td style="text-align: center; color: #64748b; font-size: 8px;">ALL</td>
            <td>OPENING B/F</td>
            <td>--</td>
            <td>--</td>
            <td>Balance brought forward from prior periods</td>
            <td style="text-align: right;">--</td>
            <td style="text-align: right;">--</td>
            <td style="text-align: right;">--</td>
            <td style="text-align: right; font-family: monospace;">{fmt_num(data.get('opening_balance'))}</td>
        </tr>
    """
    
    for t in txns:
        deb = flt(t.get('debit') or 0)
        crd = flt(t.get('credit') or 0)
        bal = flt(t.get('running_balance') if t.get('running_balance') is not None else t.get('balance', 0))
        
        ref_str = f"#{t.get('entry_number')}" if t.get('entry_number') else (t.get('trans_no') or t.get('reference_no') or '--')
        if t.get('purchase_order'):
            ref_str += f" (PO: {t.get('purchase_order')})"
            
        veh_str = t.get('vehicle_registration') or '--'
            
        desc_str = t.get('description') or '--'
        if t.get('item'):
            rate_val = flt(t.get('rate'))
            rate_part = f" @ KES {rate_val:.2f}" if rate_val > 0 else ""
            desc_str = f"{t.get('item')}{rate_part}"
        elif t.get('mode_of_payment'):
            csa_part = f" - Recv: {t.get('csa')}" if t.get('csa') else ''
            memo_part = f" - {t.get('memo')}" if t.get('memo') else ''
            desc_str = f"{t.get('mode_of_payment')}{csa_part}{memo_part}"
            
        qty_val = flt(t.get('quantity') or 0)
        qty_str = f"{qty_val:,.2f} L" if qty_val > 0 else "--"
        deb_str = fmt_num(deb) if deb > 0 else "--"
        crd_str = fmt_num(crd) if crd > 0 else "--"
        
        st_name = t.get('station') or (frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "")
        st_l = st_name.lower()
        if "galana" in st_l:
            st_color, st_bg, st_short = "#92400e", "#fef3c7", "Galana"
        elif "poa" in st_l or "rubis" in st_l:
            st_color, st_bg, st_short = "#0369a1", "#e0f2fe", "Poa Place"
        else:
            st_color, st_bg, st_short = "#065f46", "#d1fae5", frappe.utils.escape_html(st_name)
        st_display = f"""<span style="background: {st_bg}; color: {st_color}; padding: 1px 4px; border-radius: 3px; font-weight: bold; font-size: 8px;">{st_short}</span>"""
        
        rows_html += f"""
            <tr>
                <td>{fmt_dt(t.get('date'))}</td>
                <td style="text-align: center;">{st_display}</td>
                <td>{frappe.utils.escape_html(str(t.get('voucher_type') or t.get('ref_type') or 'TXN'))}</td>
                <td><b>{frappe.utils.escape_html(str(ref_str))}</b></td>
                <td style="font-family: monospace; font-weight: bold;">{frappe.utils.escape_html(str(veh_str))}</td>
                <td>{frappe.utils.escape_html(str(desc_str))}</td>
                <td style="text-align: right; color: #0284c7; font-family: monospace; font-weight: bold;">{qty_str}</td>
                <td style="text-align: right; color: #dc2626; font-family: monospace;">{deb_str}</td>
                <td style="text-align: right; color: #166534; font-family: monospace;">{crd_str}</td>
                <td style="text-align: right; font-weight: bold; font-family: monospace;">{fmt_num(bal)}</td>
            </tr>
        """
        
    # Closing balance
    rows_html += f"""
        <tr style="background: #eef2ff; font-weight: bold; border-top: 2px solid #0f172a;">
            <td>{fmt_dt(data.get('end_date'))}</td>
            <td style="text-align: center; font-size: 8px; color: #475569;">{frappe.utils.escape_html(st_filter if st_filter and st_filter.lower() != 'all' else 'All')}</td>
            <td>CLOSING C/F</td>
            <td>--</td>
            <td style="font-family: monospace; font-weight: bold;">{frappe.utils.escape_html(veh_filter) if veh_filter and veh_filter.lower() != 'all' else 'All Fleet'}</td>
            <td>TOTALS (VOLUME / INVOICED / PAID / DUE)</td>
            <td style="text-align: right; font-family: monospace; color: #0284c7; font-weight: bold;">{fmt_num(tot_litres)} L</td>
            <td style="text-align: right; font-family: monospace; color: #dc2626;">{fmt_num(period_invoices)}</td>
            <td style="text-align: right; font-family: monospace; color: #166534;">{fmt_num(period_payments)}</td>
            <td style="text-align: right; font-size: 11px; font-family: monospace; color: #1e1b4b;">{fmt_num(data.get('closing_balance'))}</td>
        </tr>
    """
    
    veh_sub_header = f"""<div style="font-size: 10px; color: #0284c7; margin-top: 3px; font-weight: bold;">Filtered Vehicle: {frappe.utils.escape_html(veh_filter)}</div>""" if (veh_filter and veh_filter.lower() != 'all') else ""
    st_sub_header = f"""<div style="font-size: 10px; color: #059669; margin-top: 3px; font-weight: bold;">Filtered Station: {frappe.utils.escape_html(st_filter)}</div>""" if (st_filter and st_filter.lower() != 'all') else ""
    
    stn_bd_html = ""
    stn_list = data.get('station_breakdown') or []
    if len(stn_list) > 1 or (stn_list and len(stn_list) == 1 and stn_list[0].get('station')):
        stn_rows = ""
        for sb in stn_list:
            stn_name = sb.get('station') or 'Other'
            is_gal = 'galana' in stn_name.lower()
            stn_short = 'Galana Annex' if is_gal else ('Rubis Poa Place' if 'poa' in stn_name.lower() else stn_name)
            s_open = fmt_num(sb.get('opening_balance'))
            s_inv = fmt_num(sb.get('period_invoiced'))
            s_pay = fmt_num(sb.get('period_paid'))
            s_due = fmt_num(sb.get('closing_balance'))
            due_color = "#16a34a" if flt(sb.get('closing_balance')) < 0 else "#0f172a"
            stn_rows += f"""
                <tr>
                    <td style="padding: 3px 5px; border: 1px solid #cbd5e1; font-weight: bold;">{frappe.utils.escape_html(stn_short)}</td>
                    <td style="padding: 3px 5px; border: 1px solid #cbd5e1; text-align: right; font-family: monospace;">{s_open}</td>
                    <td style="padding: 3px 5px; border: 1px solid #cbd5e1; text-align: right; font-family: monospace; color: #dc2626;">+ {s_inv}</td>
                    <td style="padding: 3px 5px; border: 1px solid #cbd5e1; text-align: right; font-family: monospace; color: #166534;">- {s_pay}</td>
                    <td style="padding: 3px 5px; border: 1px solid #cbd5e1; text-align: right; font-family: monospace; font-weight: bold; color: {due_color};">{s_due}</td>
                </tr>
            """
        stn_bd_html = f"""
        <div style="margin-top: 10px; margin-bottom: 10px;">
            <div style="font-size: 8.5px; font-weight: bold; color: #1e3a8a; text-transform: uppercase; margin-bottom: 3px;">
                ⛽ STATION BALANCES & OWED BREAKDOWN:
            </div>
            <table style="width: 100%; border-collapse: collapse; font-size: 8.5px; border: 1px solid #cbd5e1;">
                <thead>
                    <tr style="background: #f1f5f9; text-transform: uppercase; font-size: 8px;">
                        <th style="padding: 3px 5px; text-align: left; border: 1px solid #cbd5e1;">Station Location</th>
                        <th style="padding: 3px 5px; text-align: right; border: 1px solid #cbd5e1;">Opening (B/F)</th>
                        <th style="padding: 3px 5px; text-align: right; border: 1px solid #cbd5e1; color: #dc2626;">Invoiced (+)</th>
                        <th style="padding: 3px 5px; text-align: right; border: 1px solid #cbd5e1; color: #166534;">Paid (-)</th>
                        <th style="padding: 3px 5px; text-align: right; border: 1px solid #cbd5e1;">Net Owed (C/F)</th>
                    </tr>
                </thead>
                <tbody>
                    {stn_rows}
                </tbody>
            </table>
        </div>
        """

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>Statement of Account - {frappe.utils.escape_html(cust_name)}</title>
        <style>
            body {{ font-family: 'Helvetica Neue', Arial, sans-serif; font-size: 9.5px; color: #111; margin: 15px; line-height: 1.35; }}
            .header-table {{ width: 100%; border-bottom: 2px solid #1e3a8a; padding-bottom: 8px; margin-bottom: 12px; }}
            .brand-title {{ font-size: 16px; font-weight: 800; color: #1e3a8a; }}
            .doc-title {{ font-size: 14px; font-weight: bold; text-align: right; color: #0f172a; text-transform: uppercase; }}
            .info-grid {{ width: 100%; margin-bottom: 12px; }}
            .info-box {{ border: 1px solid #cbd5e1; padding: 8px; border-radius: 4px; background: #f8fafc; }}
            table.ledger {{ width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 9px; }}
            table.ledger th, table.ledger td {{ border: 1px solid #cbd5e1; padding: 4px 5px; }}
            table.ledger th {{ background: #f1f5f9; text-transform: uppercase; font-size: 8px; }}
            .banking-box {{ margin-top: 15px; border: 1px solid #cbd5e1; padding: 8px; border-radius: 4px; background: #fafafa; font-size: 9px; }}
        </style>
    </head>
    <body>
        <table class="header-table">
            <tr>
                <td style="vertical-align: top;">
                    <div class="brand-title">{frappe.utils.escape_html(station)}</div>
                    <div style="font-size: 9px; color: #555; margin-top: 2px;">
                        Accounts Receivable Division<br>
                        Eldoret, Kenya<br>
                        Email: accounts@kilibetcore.co.ke
                    </div>
                </td>
                <td style="vertical-align: top; text-align: right;">
                    <div class="doc-title">Statement of Account</div>
                    <div style="font-size: 9.5px; color: #333; margin-top: 2px;">
                        <b>Period:</b> {fmt_dt(data.get('start_date'))} &mdash; {fmt_dt(data.get('end_date'))}<br>
                        <b>Date Generated:</b> {fmt_dt(frappe.utils.nowdate())}
                    </div>
                    {st_sub_header}
                    {veh_sub_header}
                    <div style="margin-top: 4px; font-size: 11px; font-weight: bold; color: #1e3a8a;">
                        Closing Due: KES {fmt_num(data.get('closing_balance'))}
                    </div>
                </td>
            </tr>
        </table>

        <table class="info-grid">
            <tr>
                <td style="width: 52%; vertical-align: top; padding-right: 8px;">
                    <div class="info-box">
                        <div style="font-size: 8px; font-weight: bold; color: #64748b; text-transform: uppercase;">BILL TO CUSTOMER:</div>
                        <div style="font-size: 12px; font-weight: bold; color: #0f172a; margin: 2px 0;">{frappe.utils.escape_html(cust_name)}</div>
                        <div style="font-size: 9px; color: #475569;">
                            <b>Account / Fleet ID:</b> {frappe.utils.escape_html(str(cust.get('id') or 'N/A'))}<br>
                            {f"<b>Address:</b> {frappe.utils.escape_html(cust.get('address'))}<br>" if cust.get('address') and cust.get('address') != 'N/A' else ''}
                            {f"<b>Phone:</b> {frappe.utils.escape_html(cust.get('phone'))}<br>" if cust.get('phone') and cust.get('phone') != 'N/A' else ''}
                        </div>
                    </div>
                </td>
                <td style="width: 48%; vertical-align: top;">
                    <div class="info-box">
                        <div style="font-size: 8px; font-weight: bold; color: #64748b; text-transform: uppercase;">ACCOUNT SUMMARY:</div>
                        <table style="width: 100%; font-size: 8.5px; margin-top: 2px;">
                            <tr><td><b>Credit Limit:</b></td><td style="text-align: right; font-family: monospace;">KES {fmt_num(cust.get('credit_limit'))}</td></tr>
                            <tr><td><b>Opening Balance (B/F):</b></td><td style="text-align: right; font-family: monospace;">KES {fmt_num(data.get('opening_balance'))}</td></tr>
                            <tr><td><b>Total Fuel Litres:</b></td><td style="text-align: right; font-family: monospace; color:#0284c7; font-weight: bold;">{fmt_num(tot_litres)} L</td></tr>
                            <tr><td><b>Total Invoices (Period):</b></td><td style="text-align: right; font-family: monospace; color:#dc2626;">+ KES {fmt_num(period_invoices)}</td></tr>
                            <tr><td><b>Total Payments (Period):</b></td><td style="text-align: right; font-family: monospace; color:#166534;">- KES {fmt_num(period_payments)}</td></tr>
                            <tr style="border-top: 1px solid #cbd5e1; font-weight: bold;"><td><b>Total Amount Due:</b></td><td style="text-align: right; font-family: monospace; color:#1e3a8a; font-size: 9.5px;">KES {fmt_num(data.get('closing_balance'))}</td></tr>
                        </table>
                    </div>
                </td>
            </tr>
        </table>

        {stn_bd_html}

        <table class="ledger">
            <thead>
                <tr>
                    <th style="width: 55px;">Date</th>
                    <th style="width: 55px; text-align: center;">Station</th>
                    <th style="width: 65px;">Type</th>
                    <th style="width: 70px;">Reference #</th>
                    <th style="width: 70px;">Vehicle Plate</th>
                    <th>Description / Details</th>
                    <th style="text-align: right; width: 55px; color: #0284c7;">Litres (L)</th>
                    <th style="text-align: right; width: 65px; color: #dc2626;">Debit (+)</th>
                    <th style="text-align: right; width: 65px; color: #166534;">Credit (-)</th>
                    <th style="text-align: right; width: 75px;">Balance</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
            </tbody>
        </table>

        {f'''
        <div style="margin-top: 12px; margin-bottom: 10px;">
            <div style="font-size: 8.5px; font-weight: bold; color: #1e3a8a; text-transform: uppercase; margin-bottom: 3px;">
                ACCOUNT AGING ANALYSIS SUMMARY (AS OF {fmt_dt(data.get('end_date'))}):
            </div>
            <table style="width: 100%; border-collapse: collapse; font-size: 8.5px; border: 1px solid #cbd5e1;">
                <thead>
                    <tr style="background: #f1f5f9; text-transform: uppercase; font-size: 8px;">
                        <th style="padding: 4px 6px; text-align: right; border: 1px solid #cbd5e1; color: #166534;">0 - 30 Days (Current)</th>
                        <th style="padding: 4px 6px; text-align: right; border: 1px solid #cbd5e1; color: #b45309;">31 - 60 Days</th>
                        <th style="padding: 4px 6px; text-align: right; border: 1px solid #cbd5e1; color: #c2410c;">61 - 90 Days</th>
                        <th style="padding: 4px 6px; text-align: right; border: 1px solid #cbd5e1; color: #dc2626;">91 - 120 Days</th>
                        <th style="padding: 4px 6px; text-align: right; border: 1px solid #cbd5e1; color: #991b1b;">120+ Days</th>
                        <th style="padding: 4px 6px; text-align: right; border: 1px solid #cbd5e1; color: #1e1b4b; background: #eef2ff;">Total Due (KES)</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td style="padding: 5px 6px; text-align: right; font-family: monospace; font-weight: bold; border: 1px solid #cbd5e1; color: #166534;">{fmt_num((data.get('aging') or {}).get('bucket_0_30'))}</td>
                        <td style="padding: 5px 6px; text-align: right; font-family: monospace; font-weight: bold; border: 1px solid #cbd5e1; color: #b45309;">{fmt_num((data.get('aging') or {}).get('bucket_31_60'))}</td>
                        <td style="padding: 5px 6px; text-align: right; font-family: monospace; font-weight: bold; border: 1px solid #cbd5e1; color: #c2410c;">{fmt_num((data.get('aging') or {}).get('bucket_61_90'))}</td>
                        <td style="padding: 5px 6px; text-align: right; font-family: monospace; font-weight: bold; border: 1px solid #cbd5e1; color: #dc2626;">{fmt_num((data.get('aging') or {}).get('bucket_91_120'))}</td>
                        <td style="padding: 5px 6px; text-align: right; font-family: monospace; font-weight: bold; border: 1px solid #cbd5e1; color: #991b1b;">{fmt_num((data.get('aging') or {}).get('bucket_120_plus'))}</td>
                        <td style="padding: 5px 6px; text-align: right; font-family: monospace; font-weight: bold; border: 1px solid #cbd5e1; color: #1e1b4b; background: #eef2ff;">{fmt_num((data.get('aging') or {}).get('total_balance', data.get('closing_balance')))}</td>
                    </tr>
                </tbody>
            </table>
        </div>
        ''' if data.get('aging') else ''}

        <div class="banking-box">
            <b>PAYMENT REMITTANCE INSTRUCTIONS:</b><br>
            Please make all cheque / direct bank transfers payable to <b>Kilibet Core Ltd</b>.<br>
            <b>Bank:</b> Equity Bank Kenya &nbsp;|&nbsp; <b>Account Name:</b> Kilibet Core Ltd &nbsp;|&nbsp; <b>Payment Terms:</b> 30 Days from invoice date.
        </div>

        <div style="margin-top: 18px; display: flex; justify-content: space-between; font-size: 8.5px;">
            <div><b>Prepared By:</b> __________________________</div>
            <div><b>Accounts Manager:</b> __________________________</div>
            <div><b>Received By (Debtor):</b> __________________________</div>
        </div>
    </body>
    </html>
    """
    
    pdf_bytes = get_pdf(html, {"orientation": "Portrait", "page-size": "A4"})
    
    safe_name = "".join(c for c in cust_name if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
    veh_part = f"_{veh_filter.replace(' ', '_')}" if (veh_filter and veh_filter.lower() != 'all') else ""
    filename = f"Statement_{safe_name}{veh_part}_{data.get('start_date')}_{data.get('end_date')}.pdf"
    
    frappe.response.filename = filename
    frappe.response.filecontent = pdf_bytes
    frappe.response.type = "pdf"


@frappe.whitelist()
def get_monthly_volume_analysis(station=None, from_date=None, to_date=None, month=None, year=None):
    """
    Computes automated Monthly Fuel Volume Analysis, Pump/Nozzle Meter Throughput,
    and Tank Dip Stock Variance for a given station and month/date range.
    """
    import calendar
    from datetime import datetime, date
    from frappe.utils import flt, getdate, format_date

    # 1. Resolve Station
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.db.get_value("Fuel Station", {}, "name")
    
    station_doc = frappe.get_doc("Fuel Station", station) if station and frappe.db.exists("Fuel Station", station) else None
    station_name = getattr(station_doc, "station_name", None) if station_doc else (station or "Fuel Station")
    company_name = getattr(station_doc, "company", None) or getattr(station_doc, "company_name", None) or frappe.defaults.get_user_default("Company") or "Fuel Management"

    # 2. Resolve Date Range
    today = date.today()
    if month and year:
        try:
            m = int(month)
            y = int(year)
            num_days = calendar.monthrange(y, m)[1]
            from_date = f"{y:04d}-{m:02d}-01"
            to_date = f"{y:04d}-{m:02d}-{num_days:02d}"
        except Exception:
            pass

    if not from_date or not to_date:
        if not from_date:
            from_date = f"{today.year:04d}-{today.month:02d}-01"
        if not to_date:
            num_days = calendar.monthrange(today.year, today.month)[1]
            to_date = f"{today.year:04d}-{today.month:02d}-{num_days:02d}"

    # Parse Month & Year for metadata
    try:
        f_dt = getdate(from_date)
        month_num = f_dt.month
        year_num = f_dt.year
        month_label = calendar.month_name[month_num] + f" {year_num}"
    except Exception:
        month_label = f"{from_date} to {to_date}"

    # 3. Retrieve all completed/open shifts in range
    shifts = frappe.get_all(
        "Shift",
        filters={
            "station": station,
            "shift_date": ["between", [from_date, to_date]],
            "docstatus": ["<", 2]
        },
        fields=["name", "shift_date", "shift_template", "creation", "status"],
        order_by="shift_date asc, creation asc"
    )

    if not shifts:
        return {
            "period_info": {
                "station": station,
                "station_name": station_name,
                "company_name": company_name,
                "from_date": str(from_date),
                "to_date": str(to_date),
                "month_label": month_label,
                "total_shifts": 0,
                "first_shift": None,
                "last_shift": None
            },
            "kpis": {
                "total_net_meter_litres": 0.0,
                "total_tank_sales_litres": 0.0,
                "total_purchases_litres": 0.0,
                "total_variance_litres": 0.0,
                "total_variance_percent": 0.0,
                "pms_net_litres": 0.0,
                "ago_net_litres": 0.0,
                "pms_variance_litres": 0.0,
                "ago_variance_litres": 0.0,
                "total_shifts": 0
            },
            "products": [],
            "pump_groups": [],
            "tank_reconciliation": [],
            "purchases_ledger": [],
            "message": "No shifts found for the selected station and date range."
        }

    first_shift = frappe.get_doc("Shift", shifts[0].name)
    last_shift = frappe.get_doc("Shift", shifts[-1].name)
    shift_names = [s.name for s in shifts]

    # 4. Tanks & Product Mapping
    tanks = frappe.get_all("Fuel Tank", filters={"station": station} if station else {}, fields=["name", "tank_name", "fuel_product", "station"])
    if not tanks and station:
        tanks = frappe.get_all("Fuel Tank", fields=["name", "tank_name", "fuel_product", "station"])

    tank_product_map = {t.name: (t.fuel_product or t.name) for t in tanks}
    
    # Helper to classify fuel type (PMS vs AGO)
    def classify_fuel_type(prod_or_name):
        s = (prod_or_name or "").upper()
        if "PMS" in s or "PETROL" in s or "SUPER" in s or "GASOLINE" in s:
            return "PMS"
        if "AGO" in s or "DIESEL" in s:
            return "AGO"
        return "OTHER"

    # 5. Pump Groups & Nozzle Readings
    nozzles = frappe.get_all("Pump Nozzle", fields=["name", "nozzle_name", "pump_group", "fuel_tank"])
    station_tank_names = set(t.name for t in tanks)
    station_nozzles = [n for n in nozzles if n.fuel_tank in station_tank_names] if station_tank_names else nozzles

    first_readings = {r.pump_nozzle: r for r in (first_shift.pump_meter_readings or [])}
    last_readings = {r.pump_nozzle: r for r in (last_shift.pump_meter_readings or [])}

    all_readings = frappe.get_all(
        "Pump Meter Reading",
        filters={"parent": ["in", shift_names]},
        fields=["pump_nozzle", "sales_quantity_electronic", "sales_quantity_manual"]
    )
    period_elec_sums = {}
    period_man_sums = {}
    for r in all_readings:
        period_elec_sums[r.pump_nozzle] = period_elec_sums.get(r.pump_nozzle, 0.0) + flt(r.sales_quantity_electronic)
        period_man_sums[r.pump_nozzle] = period_man_sums.get(r.pump_nozzle, 0.0) + flt(r.sales_quantity_manual)

    # 6. RTT (Return to Tank)
    nozzle_rtt_map = {}
    tank_rtt_map = {}
    nozzle_tank_map = {n.name: n.fuel_tank for n in station_nozzles}
    station_nozzle_names = [n.name for n in station_nozzles]

    # A. Station Return To Tank (standard module in SPA)
    st_rtt_conditions = []
    st_rtt_params = []
    if shift_names:
        st_rtt_conditions.append("shift IN %s")
        st_rtt_params.append(tuple(shift_names))
    if station_nozzle_names:
        st_rtt_conditions.append("(pump_nozzle IN %s AND date BETWEEN %s AND %s)")
        st_rtt_params.extend([tuple(station_nozzle_names), from_date, to_date])

    if st_rtt_conditions:
        st_rtts = frappe.db.sql(f"""
            SELECT DISTINCT name, pump_nozzle, item, volume_returned, shift, date
            FROM `tabStation Return To Tank`
            WHERE {" OR ".join(st_rtt_conditions)}
        """, tuple(st_rtt_params), as_dict=True)

        seen_rtt_names = set()
        for r in st_rtts:
            if r.name in seen_rtt_names:
                continue
            seen_rtt_names.add(r.name)
            vol = flt(r.volume_returned)
            if r.pump_nozzle:
                nozzle_rtt_map[r.pump_nozzle] = nozzle_rtt_map.get(r.pump_nozzle, 0.0) + vol
                tank = nozzle_tank_map.get(r.pump_nozzle)
                if tank:
                    tank_rtt_map[tank] = tank_rtt_map.get(tank, 0.0) + vol

    # B. Shift Return To Tank (child table on Shift, fallback/secondary)
    if shift_names:
        child_rtts = frappe.get_all(
            "Shift Return To Tank",
            filters={"parent": ["in", shift_names]},
            fields=["pump_nozzle", "fuel_tank", "quantity", "parent"]
        )
        for r in child_rtts:
            qty = flt(r.quantity)
            if r.pump_nozzle:
                nozzle_rtt_map[r.pump_nozzle] = nozzle_rtt_map.get(r.pump_nozzle, 0.0) + qty
            if r.fuel_tank:
                tank_rtt_map[r.fuel_tank] = tank_rtt_map.get(r.fuel_tank, 0.0) + qty

    # 7. Aggregate Pump Groups & Nozzles
    pump_groups_dict = {}
    pms_gross_meter = 0.0
    ago_gross_meter = 0.0

    for n in station_nozzles:
        pg = n.pump_group or "Ungrouped"
        if pg not in pump_groups_dict:
            pump_groups_dict[pg] = {
                "group_name": pg,
                "nozzles": [],
                "total_elec_volume": 0.0,
                "total_man_volume": 0.0,
                "total_rtt": 0.0,
                "total_net_volume": 0.0
            }

        fr = first_readings.get(n.name)
        lr = last_readings.get(n.name)

        op_elec = flt(fr.opening_electronic_meter) if fr else 0.0
        cl_elec = flt(lr.closing_electronic_meter) if lr else 0.0
        diff_elec = cl_elec - op_elec

        op_man = flt(fr.opening_manual_meter) if fr else 0.0
        cl_man = flt(lr.closing_manual_meter) if lr else 0.0
        diff_man = cl_man - op_man

        prod_name = tank_product_map.get(n.fuel_tank, n.fuel_tank or "")
        ftype = classify_fuel_type(n.name + " " + prod_name)

        noz_rtt = nozzle_rtt_map.get(n.name, 0.0)
        net_elec = diff_elec - noz_rtt

        if ftype == "PMS":
            pms_gross_meter += diff_elec
        elif ftype == "AGO":
            ago_gross_meter += diff_elec

        noz_obj = {
            "nozzle_id": n.name,
            "nozzle_name": n.nozzle_name or n.name,
            "pump_group": pg,
            "fuel_tank": n.fuel_tank,
            "product_name": prod_name,
            "product_type": ftype,
            "opening_electronic": op_elec,
            "closing_electronic": cl_elec,
            "electronic_volume": diff_elec,
            "opening_manual": op_man,
            "closing_manual": cl_man,
            "manual_volume": diff_man,
            "rtt_litres": noz_rtt,
            "net_volume": net_elec,
            "shift_sales_sum": period_elec_sums.get(n.name, 0.0)
        }

        pump_groups_dict[pg]["nozzles"].append(noz_obj)
        pump_groups_dict[pg]["total_elec_volume"] += diff_elec
        pump_groups_dict[pg]["total_man_volume"] += diff_man
        pump_groups_dict[pg]["total_rtt"] += noz_rtt
        pump_groups_dict[pg]["total_net_volume"] += net_elec

    def sort_pg_key(pg_name):
        import re
        m = re.search(r'(\d+)', pg_name)
        return (int(m.group(1)) if m else 999, pg_name)

    sorted_pump_groups = sorted(pump_groups_dict.values(), key=lambda x: sort_pg_key(x["group_name"]))
    for pg_data in sorted_pump_groups:
        pg_data["nozzles"] = sorted(pg_data["nozzles"], key=lambda x: (x["product_type"], x["nozzle_id"]))

    # 8. Purchases (Fuel Injections)
    purchases = frappe.db.sql("""
        SELECT DISTINCT sp.name, sp.shift, sp.supplier, sp.receiving_date, sp.document_invoice_number, sp.grand_total
        FROM `tabStation Purchase` sp
        LEFT JOIN `tabShift` s ON sp.shift = s.name
        WHERE (s.station = %(station)s OR sp.shift IN %(shift_names)s)
          AND COALESCE(sp.receiving_date, sp.document_date) BETWEEN %(from_date)s AND %(to_date)s
          AND sp.docstatus < 2
    """, {
        "station": station,
        "shift_names": tuple(shift_names) if shift_names else ("",),
        "from_date": from_date,
        "to_date": to_date
    }, as_dict=True)
    p_items = frappe.get_all(
        "Station Purchase Item",
        filters={"parent": ["in", [p.name for p in purchases]]},
        fields=["parent", "item", "quantity", "unit_cost", "total_cost", "target_tank"]
    )

    purchases_map = {p.name: p for p in purchases}
    purchases_ledger = []
    pms_purchases = 0.0
    ago_purchases = 0.0
    tank_purchases_map = {}

    for item in p_items:
        p_doc = purchases_map.get(item.parent, {})
        it_name = item.item or ""
        ftype = classify_fuel_type(it_name)
        qty = flt(item.quantity)

        ttank = item.target_tank
        if not ttank:
            for t in tanks:
                if classify_fuel_type(t.fuel_product or t.name) == ftype:
                    ttank = t.name
                    break

        if ftype == "PMS":
            pms_purchases += qty
            if ttank:
                tank_purchases_map[ttank] = tank_purchases_map.get(ttank, 0.0) + qty
        elif ftype == "AGO":
            ago_purchases += qty
            if ttank:
                tank_purchases_map[ttank] = tank_purchases_map.get(ttank, 0.0) + qty

        if ftype in ("PMS", "AGO"):
            purchases_ledger.append({
                "purchase_name": item.parent,
                "shift": p_doc.get("shift"),
                "supplier": p_doc.get("supplier"),
                "date": str(p_doc.get("receiving_date") or ""),
                "invoice_number": p_doc.get("document_invoice_number") or p_doc.get("name"),
                "item": it_name,
                "product_type": ftype,
                "target_tank": ttank,
                "quantity": qty,
                "unit_cost": flt(item.unit_cost),
                "total_cost": flt(item.total_cost)
            })

    purchases_ledger.sort(key=lambda x: (x.get("date") or "", x.get("purchase_name") or ""))

    # 9. Opening & Closing Dips Calculation
    first_dips = {d.fuel_tank: flt(d.opening_dip) for d in (first_shift.dip_stick_readings or [])}
    
    prev_shifts = frappe.get_all(
        "Shift",
        filters={"station": station, "shift_date": ["<", from_date], "docstatus": ["<", 2]},
        fields=["name", "shift_date", "creation"],
        order_by="shift_date desc, creation desc",
        limit=1
    )
    prev_closing_dips = {}
    if prev_shifts:
        ps_doc = frappe.get_doc("Shift", prev_shifts[0].name)
        prev_closing_dips = {d.fuel_tank: flt(d.closing_dip) for d in (ps_doc.dip_stick_readings or [])}

    sod_dips = {}
    sod_balances = frappe.get_all(
        "Station Opening Balance",
        filters={"docstatus": 1},
        fields=["name", "creation"],
        order_by="creation desc"
    )
    for sb in sod_balances:
        sb_dips = frappe.get_all("Station Opening Dip", filters={"parent": sb.name}, fields=["fuel_tank", "opening_dip"])
        for d in sb_dips:
            if d.fuel_tank not in sod_dips:
                sod_dips[d.fuel_tank] = flt(d.opening_dip)

    tank_open_dips = {}
    for t in tanks:
        op_val = prev_closing_dips.get(t.name, 0.0)
        if op_val <= 0.0:
            op_val = first_dips.get(t.name, 0.0)
        if op_val <= 0.0:
            op_val = sod_dips.get(t.name, 0.0)
        tank_open_dips[t.name] = op_val

    last_dips = {d.fuel_tank: flt(d.closing_dip) for d in (last_shift.dip_stick_readings or [])}
    tank_close_dips = {t.name: last_dips.get(t.name, 0.0) for t in tanks}

    # 10. Per-Tank Detailed Reconciliation
    tank_reconciliation = []
    for t in tanks:
        ftype = classify_fuel_type(t.fuel_product or t.name)
        t_open = tank_open_dips.get(t.name, 0.0)
        t_close = tank_close_dips.get(t.name, 0.0)
        t_pur = tank_purchases_map.get(t.name, 0.0)
        t_tank_sales = t_open + t_pur - t_close

        tank_reconciliation.append({
            "tank_id": t.name,
            "tank_name": t.tank_name or t.name,
            "product_name": t.fuel_product or t.name,
            "product_type": ftype,
            "capacity": flt(getattr(t, "capacity", 0) or getattr(t, "tank_capacity", 0)),
            "opening_dip": t_open,
            "purchases": t_pur,
            "closing_dip": t_close,
            "tank_sales": t_tank_sales
        })

    # 11. Product Level Summary & Variance Reconciliations
    nozzle_type_map = {
        n.name: classify_fuel_type(n.name + " " + tank_product_map.get(n.fuel_tank, ""))
        for n in station_nozzles
    }

    pms_rtt = sum(
        v for k, v in nozzle_rtt_map.items()
        if nozzle_type_map.get(k) == "PMS" or ("PMS" in k.upper())
    )
    ago_rtt = sum(
        v for k, v in nozzle_rtt_map.items()
        if nozzle_type_map.get(k) == "AGO" or ("AGO" in k.upper())
    )

    pms_net_meter = pms_gross_meter - pms_rtt
    ago_net_meter = ago_gross_meter - ago_rtt

    pms_open = sum(tank_open_dips.get(t.name, 0.0) for t in tanks if classify_fuel_type(t.fuel_product or t.name) == "PMS")
    pms_close = sum(tank_close_dips.get(t.name, 0.0) for t in tanks if classify_fuel_type(t.fuel_product or t.name) == "PMS")
    pms_tank_sales = pms_open + pms_purchases - pms_close
    pms_variance = pms_net_meter - pms_tank_sales
    pms_var_pct = (pms_variance / pms_net_meter * 100) if pms_net_meter > 0 else 0.0

    ago_open = sum(tank_open_dips.get(t.name, 0.0) for t in tanks if classify_fuel_type(t.fuel_product or t.name) == "AGO")
    ago_close = sum(tank_close_dips.get(t.name, 0.0) for t in tanks if classify_fuel_type(t.fuel_product or t.name) == "AGO")
    ago_tank_sales = ago_open + ago_purchases - ago_close
    ago_variance = ago_net_meter - ago_tank_sales
    ago_var_pct = (ago_variance / ago_net_meter * 100) if ago_net_meter > 0 else 0.0

    def get_variance_status(var_pct):
        abs_p = abs(var_pct)
        if abs_p <= 0.5:
            return {"label": "Normal (Within ±0.5%)", "status": "normal", "color": "#16a34a"}
        elif abs_p <= 1.0:
            return {"label": "Watchlist (±0.5% - 1.0%)", "status": "warning", "color": "#f59e0b"}
        else:
            return {"label": "High Variance (> 1.0%)", "status": "danger", "color": "#dc2626"}

    products = [
        {
            "product_type": "PMS",
            "product_label": "Petrol (PMS - Super)",
            "gross_meter_litres": pms_gross_meter,
            "rtt_litres": pms_rtt,
            "net_meter_litres": pms_net_meter,
            "opening_dip": pms_open,
            "purchases": pms_purchases,
            "closing_dip": pms_close,
            "tank_sales": pms_tank_sales,
            "variance_litres": pms_variance,
            "variance_percent": round(pms_var_pct, 2),
            "status": get_variance_status(pms_var_pct)
        },
        {
            "product_type": "AGO",
            "product_label": "Diesel (AGO)",
            "gross_meter_litres": ago_gross_meter,
            "rtt_litres": ago_rtt,
            "net_meter_litres": ago_net_meter,
            "opening_dip": ago_open,
            "purchases": ago_purchases,
            "closing_dip": ago_close,
            "tank_sales": ago_tank_sales,
            "variance_litres": ago_variance,
            "variance_percent": round(ago_var_pct, 2),
            "status": get_variance_status(ago_var_pct)
        }
    ]

    total_net_meter = pms_net_meter + ago_net_meter
    total_tank_sales = pms_tank_sales + ago_tank_sales
    total_purchases = pms_purchases + ago_purchases
    total_variance = total_net_meter - total_tank_sales
    total_var_pct = (total_variance / total_net_meter * 100) if total_net_meter > 0 else 0.0

    kpis = {
        "total_net_meter_litres": total_net_meter,
        "total_tank_sales_litres": total_tank_sales,
        "total_purchases_litres": total_purchases,
        "total_variance_litres": total_variance,
        "total_variance_percent": round(total_var_pct, 2),
        "total_shifts": len(shifts),
        "pms_net_litres": pms_net_meter,
        "ago_net_litres": ago_net_meter,
        "pms_variance_litres": pms_variance,
        "ago_variance_litres": ago_variance,
        "overall_status": get_variance_status(total_var_pct)
    }

    return {
        "period_info": {
            "station": station,
            "station_name": station_name,
            "company_name": company_name,
            "from_date": str(from_date),
            "to_date": str(to_date),
            "month_label": month_label,
            "total_shifts": len(shifts),
            "first_shift_name": first_shift.name,
            "first_shift_date": str(first_shift.shift_date),
            "last_shift_name": last_shift.name,
            "last_shift_date": str(last_shift.shift_date)
        },
        "kpis": kpis,
        "products": products,
        "pump_groups": sorted_pump_groups,
        "tank_reconciliation": tank_reconciliation,
        "purchases_ledger": purchases_ledger
    }

def get_or_create_stock_loss_account(company="KILIBET INVESTMENT LTD"):
    abbr = frappe.get_cached_value('Company', company, 'abbr') or (frappe.db.get_value("Company", company, "abbr") or "")
    acc_name = f"Stock Loss - {abbr}"
    if not frappe.db.exists("Account", acc_name):
        parent = f"Stock Expenses - {abbr}"
        if not frappe.db.exists("Account", parent):
            parent = frappe.db.get_value("Account", {"company": company, "account_name": "Direct Expenses", "is_group": 1}) or frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 1})
        doc = frappe.new_doc("Account")
        doc.account_name = "Stock Loss"
        doc.parent_account = parent
        doc.company = company
        doc.root_type = "Expense"
        doc.account_type = "Expense Account"
        doc.is_group = 0
        doc.insert(ignore_permissions=True)
        frappe.db.commit()
    return acc_name

@frappe.whitelist()
def get_stock_take_inventory(station=None, warehouse=None, as_of_date=None):
    from frappe.utils import flt, nowdate
    is_admin = (
        "System Manager" in frappe.get_roles() or
        "Fuel Station Owner" in frappe.get_roles() or
        "Fuel Manager" in frappe.get_roles() or
        frappe.session.user == "Administrator"
    )
    if not is_admin:
        frappe.throw("Access Restricted: Only Administrators and Managers can access Stock Take.", frappe.PermissionError)

    station_doc = None
    if station:
        station_doc = frappe.get_doc("Fuel Station", station)

    forecourt_wh = getattr(station_doc, "default_forecourt_warehouse", None) if station_doc else None
    store_wh = getattr(station_doc, "default_store_warehouse", None) if station_doc else None

    # Handle warehouse resolution
    if not warehouse or warehouse == "combined":
        warehouse = "combined"
        target_warehouses = [w for w in [forecourt_wh, store_wh] if w]
    else:
        target_warehouses = [warehouse]

    if not target_warehouses:
        frappe.throw("Warehouse could not be resolved for the selected station.")

    # Determine whether to query live Bin or historical Stock Ledger Entry
    today = nowdate()
    use_historical = bool(as_of_date and str(as_of_date).strip() < today)

    fc_map = {}
    store_map = {}
    total_qty_map = {}
    val_rate_map = {}

    if use_historical:
        # Query Stock Ledger Entry chronologically up to as_of_date
        # To get the exact closing balance (qty_after_transaction) matching ERPNext and Total Inventory Status report
        sles = frappe.get_all(
            "Stock Ledger Entry",
            filters={
                "warehouse": ["in", target_warehouses],
                "is_cancelled": 0,
                "posting_date": ["<=", as_of_date]
            },
            fields=["item_code", "warehouse", "qty_after_transaction", "valuation_rate", "posting_date", "posting_time", "creation"],
            order_by="posting_date asc, posting_time asc, creation asc",
            limit_page_length=0
        )

        for sle in sles:
            qty = flt(sle.qty_after_transaction)
            rate = flt(sle.valuation_rate)
            if sle.warehouse == forecourt_wh:
                fc_map[sle.item_code] = qty
            elif sle.warehouse == store_wh:
                store_map[sle.item_code] = qty
            total_qty_map[sle.item_code] = total_qty_map.get(sle.item_code, 0.0)
            if rate:
                val_rate_map[sle.item_code] = rate

        # Fetch latest valuation rate from Bin if not yet in val_rate_map
        bins = frappe.get_all("Bin",
            filters={"warehouse": ["in", target_warehouses]},
            fields=["item_code", "valuation_rate"]
        )
        for b in bins:
            if b.item_code not in val_rate_map or b.valuation_rate:
                val_rate_map[b.item_code] = flt(b.valuation_rate)
    else:
        # Query live Bins
        bins = frappe.get_all("Bin",
            filters={"warehouse": ["in", target_warehouses]},
            fields=["item_code", "warehouse", "actual_qty", "valuation_rate"]
        )
        for b in bins:
            qty = flt(b.actual_qty)
            if b.warehouse == forecourt_wh:
                fc_map[b.item_code] = qty
            elif b.warehouse == store_wh:
                store_map[b.item_code] = qty
            total_qty_map[b.item_code] = total_qty_map.get(b.item_code, 0.0) + qty
            if b.item_code not in val_rate_map or b.valuation_rate:
                val_rate_map[b.item_code] = flt(b.valuation_rate)

    # Fetch selling prices from Price List with station fallback
    station_pl = "Standard Selling"
    if station_doc:
        station_pl = getattr(station_doc, "default_selling_price_list", None) or "Standard Selling"
    elif station:
        station_pl = frappe.db.get_value("Fuel Station", station, "default_selling_price_list") or "Standard Selling"

    price_map = {}
    station_pl_items = set()
    prices = frappe.get_all("Item Price",
        filters={"price_list": ["in", [station_pl, "Standard Selling"]]},
        fields=["item_code", "price_list_rate", "price_list"],
        order_by="valid_from desc"
    )
    for p in prices:
        if p.price_list == "Standard Selling" and p.item_code not in price_map:
            price_map[p.item_code] = flt(p.price_list_rate)
    for p in prices:
        if p.price_list == station_pl:
            price_map[p.item_code] = flt(p.price_list_rate)
            if station_pl != "Standard Selling":
                station_pl_items.add(p.item_code)

    # Get all active non-fuel stock items belonging to the station:
    # 1) Items tagged with station == selected station
    # 2) Items priced on the station's selling price list (shared brand catalog, e.g. Rubis Litein / Rubis Poa Place)
    # 3) Items with existing Bins or Stock Ledger Entries in the station's warehouses
    if station:
        station_item_codes = set(
            frappe.get_all(
                "Item",
                filters={"is_stock_item": 1, "disabled": 0, "station": station},
                pluck="name",
                limit_page_length=0
            )
        )
        station_item_codes.update(station_pl_items)
        station_item_codes.update(fc_map.keys())
        station_item_codes.update(store_map.keys())
        station_item_codes.update(total_qty_map.keys())
        station_item_codes.update(val_rate_map.keys())

        all_station_whs = [w for w in [forecourt_wh, store_wh] if w]
        if all_station_whs and set(all_station_whs) != set(target_warehouses):
            station_item_codes.update(
                frappe.get_all(
                    "Bin",
                    filters={"warehouse": ["in", all_station_whs]},
                    pluck="item_code",
                    limit_page_length=0
                )
            )

        if station_item_codes:
            stock_items = frappe.get_all(
                "Item",
                filters={"is_stock_item": 1, "disabled": 0, "name": ["in", list(station_item_codes)]},
                fields=["name", "item_name", "item_group", "stock_uom"],
                limit_page_length=0
            )
        else:
            stock_items = []
    else:
        stock_items = frappe.get_all(
            "Item",
            filters={"is_stock_item": 1, "disabled": 0},
            fields=["name", "item_name", "item_group", "stock_uom"],
            limit_page_length=0
        )

    # Exclude bulk fuel products and non-sale items
    stock_items = [
        it for it in stock_items
        if (it.item_group or "").strip().lower() not in ("fuels", "fuel", "not for sale")
        and not any(f in (it.item_name or "").lower() or f in (it.name or "").lower() for f in ["diesel", "pms 0", "petrol 0", "ago 0"])
    ]

    # Priority ordering for item groups: Lubes -> Gas -> Cylinders -> Accessories -> Filters
    group_priority = {
        "lubes": 1, "lubricants": 1,
        "gas": 2, "lpg": 2,
        "cylinders": 3, "cylinder": 3,
        "accessories": 4, "accessory": 4,
        "filters": 5, "filter": 5
    }

    result = []
    for it in stock_items:
        fc_q = fc_map.get(it.name, 0.0)
        st_q = store_map.get(it.name, 0.0)
        if warehouse == "combined":
            sys_q = fc_q + st_q
        elif warehouse == forecourt_wh:
            sys_q = fc_q
        elif warehouse == store_wh:
            sys_q = st_q
        else:
            sys_q = total_qty_map.get(it.name, 0.0)

        rate = val_rate_map.get(it.name, 0.0) or price_map.get(it.name, 0.0)

        grp_lower = (it.item_group or "").lower()
        prio = 99
        for k, v in group_priority.items():
            if k in grp_lower:
                prio = v
                break

        result.append({
            "item_code": it.name,
            "item_name": it.item_name or it.name,
            "item_group": it.item_group or "Other",
            "stock_uom": it.stock_uom or "Nos",
            "system_qty": sys_q,
            "fc_qty": fc_q,
            "store_qty": st_q,
            "valuation_rate": rate,
            "selling_rate": price_map.get(it.name, 0.0),
            "priority": prio
        })

    def _stock_take_sort_key(x):
        import re
        name = str(x.get("item_name") or x.get("item_code") or "").upper().strip()
        m = re.search(r'(\d+(?:\.\d+)?)\s*KG', name)
        if m:
            try:
                weight = float(m.group(1))
            except Exception:
                weight = 0.0
            return (x["priority"], x["item_group"], 0, weight, name)
        return (x["priority"], x["item_group"], 1, 0, name)

    result.sort(key=_stock_take_sort_key)
    return {
        "station": station,
        "warehouse": warehouse,
        "is_combined": (warehouse == "combined"),
        "as_of_date": as_of_date or today,
        "forecourt_wh": forecourt_wh,
        "store_wh": store_wh,
        "items": result
    }

@frappe.whitelist()
def post_stock_take_correction(station, warehouse, items, remarks=None, posting_date=None):
    import json
    from frappe.utils import flt, nowdate, cint
    
    is_admin = (
        "System Manager" in frappe.get_roles() or
        "Fuel Station Owner" in frappe.get_roles() or
        "Fuel Manager" in frappe.get_roles() or
        frappe.session.user == "Administrator"
    )
    if not is_admin:
        frappe.throw("Access Restricted: Only Administrators and Managers can post stock corrections.", frappe.PermissionError)

    if isinstance(items, str):
        items = json.loads(items)

    if not items or len(items) == 0:
        frappe.throw("No item count changes provided.")

    station_doc = frappe.get_doc("Fuel Station", station) if station else None
    forecourt_wh = getattr(station_doc, "default_forecourt_warehouse", None) if station_doc else None
    store_wh = getattr(station_doc, "default_store_warehouse", None) if station_doc else None

    company = None
    if station_doc:
        company = getattr(station_doc, "company", None)
    if not company and warehouse and warehouse != "combined":
        company = frappe.get_cached_value('Warehouse', warehouse, 'company')
    if not company:
        company = "KILIBET INVESTMENT LTD"

    abbr = frappe.get_cached_value('Company', company, 'abbr') or (frappe.db.get_value("Company", company, "abbr") or "")
    stock_loss_acc = get_or_create_stock_loss_account(company)
    stock_adj_acc = frappe.get_cached_value('Company', company, 'stock_adjustment_account') or f"Stock Adjustment - {abbr}"

    effective_date = posting_date if (posting_date and str(posting_date).strip()) else nowdate()

    shortage_items = []
    surplus_items = []
    total_shortage_val = 0.0
    total_surplus_val = 0.0

    for it in items:
        item_code = it.get("item_code")
        sys_qty = flt(it.get("system_qty", 0.0))
        phys_qty = flt(it.get("physical_qty", 0.0))
        val_rate = flt(it.get("valuation_rate", 0.0))
        fc_q = flt(it.get("fc_qty", 0.0))
        st_q = flt(it.get("store_qty", 0.0))

        # Check if UOM must be whole number
        uom = frappe.db.get_value("Item", item_code, "stock_uom") or "Nos"
        must_be_whole = frappe.db.get_value("UOM", uom, "must_be_whole_number")

        diff = round(phys_qty - sys_qty, 4)
        if diff == 0:
            continue

        if must_be_whole:
            diff_qty = abs(cint(round(diff)))
        else:
            diff_qty = abs(diff)

        if diff_qty == 0:
            continue

        if diff < 0:
            # Shortage -> Material Issue (Expense to Company: Stock Loss)
            if warehouse == "combined":
                # Intelligently split shortage between Forecourt and Store
                if fc_q > 0:
                    deduct_fc = min(cint(round(fc_q)) if must_be_whole else fc_q, diff_qty)
                    shortage_items.append({
                        "item_code": item_code,
                        "s_warehouse": forecourt_wh or warehouse,
                        "qty": deduct_fc,
                        "expense_account": stock_loss_acc
                    })
                    rem_shortage = diff_qty - deduct_fc
                    if rem_shortage > 0 and store_wh:
                        shortage_items.append({
                            "item_code": item_code,
                            "s_warehouse": store_wh,
                            "qty": rem_shortage,
                            "expense_account": stock_loss_acc
                        })
                elif st_q > 0 and store_wh:
                    deduct_st = min(cint(round(st_q)) if must_be_whole else st_q, diff_qty)
                    shortage_items.append({
                        "item_code": item_code,
                        "s_warehouse": store_wh,
                        "qty": deduct_st,
                        "expense_account": stock_loss_acc
                    })
                    rem_shortage = diff_qty - deduct_st
                    if rem_shortage > 0 and forecourt_wh:
                        shortage_items.append({
                            "item_code": item_code,
                            "s_warehouse": forecourt_wh,
                            "qty": rem_shortage,
                            "expense_account": stock_loss_acc
                        })
                else:
                    shortage_items.append({
                        "item_code": item_code,
                        "s_warehouse": forecourt_wh or store_wh or warehouse,
                        "qty": diff_qty,
                        "expense_account": stock_loss_acc
                    })
            else:
                shortage_items.append({
                    "item_code": item_code,
                    "s_warehouse": warehouse,
                    "qty": diff_qty,
                    "expense_account": stock_loss_acc
                })
            total_shortage_val += diff_qty * val_rate
        else:
            # Surplus -> Material Receipt (Gain/Adjustment)
            target_wh = (forecourt_wh or store_wh) if warehouse == "combined" else warehouse
            surplus_items.append({
                "item_code": item_code,
                "t_warehouse": target_wh,
                "qty": diff_qty,
                "basic_rate": val_rate,
                "expense_account": stock_adj_acc
            })
            total_surplus_val += diff_qty * val_rate

    if not shortage_items and not surplus_items:
        frappe.throw("No quantity differences detected between physical count and system stock.")

    issue_doc_name = None
    receipt_doc_name = None

    wh_label = "Combined (Forecourt + Store)" if warehouse == "combined" else warehouse

    # 1. Post Shortages (Material Issue)
    if shortage_items:
        se_issue = frappe.new_doc("Stock Entry")
        se_issue.stock_entry_type = "Material Issue"
        se_issue.purpose = "Material Issue"
        se_issue.company = company
        se_issue.posting_date = effective_date
        se_issue.posting_time = "23:59:59"
        se_issue.set_posting_time = 1
        se_issue.remarks = f"Stock Take Shortage Adjustment (Count Date: {effective_date}) - Station: {station or 'Station'} - Warehouse: {wh_label}. {remarks or ''}".strip()
        for s_item in shortage_items:
            se_issue.append("items", s_item)
        se_issue.insert(ignore_permissions=True)
        se_issue.submit()
        issue_doc_name = se_issue.name

    # 2. Post Surpluses (Material Receipt)
    if surplus_items:
        se_receipt = frappe.new_doc("Stock Entry")
        se_receipt.stock_entry_type = "Material Receipt"
        se_receipt.purpose = "Material Receipt"
        se_receipt.company = company
        se_receipt.posting_date = effective_date
        se_receipt.posting_time = "23:59:59"
        se_receipt.set_posting_time = 1
        se_receipt.remarks = f"Stock Take Surplus Adjustment (Count Date: {effective_date}) - Station: {station or 'Station'} - Warehouse: {wh_label}. {remarks or ''}".strip()
        for r_item in surplus_items:
            se_receipt.append("items", r_item)
        se_receipt.insert(ignore_permissions=True)
        se_receipt.submit()
        receipt_doc_name = se_receipt.name

    frappe.db.commit()

    return {
        "success": True,
        "issue_entry": issue_doc_name,
        "receipt_entry": receipt_doc_name,
        "shortage_count": len(shortage_items),
        "surplus_count": len(surplus_items),
        "total_shortage_value": total_shortage_val,
        "total_surplus_value": total_surplus_val,
        "stock_loss_account": stock_loss_acc,
        "posting_date": effective_date,
        "message": f"Stock correction successfully posted for {effective_date}. Bins and general ledger updated."
    }



@frappe.whitelist()
def get_reconciliation_data(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import get_reconciliation_data as _recon
    return _recon(*args, **kwargs)


@frappe.whitelist()
def toggle_reconciliation_status(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import toggle_reconciliation_status as _toggle
    return _toggle(*args, **kwargs)


@frappe.whitelist()
def get_cash_accounts_overview(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import get_cash_accounts_overview as _cash
    return _cash(*args, **kwargs)


@frappe.whitelist()
def get_director_expense_form_options(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import get_director_expense_form_options as _opts
    return _opts(*args, **kwargs)


@frappe.whitelist()
def submit_director_expense(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import submit_director_expense as _sub
    return _sub(*args, **kwargs)


@frappe.whitelist()
def get_director_expenses_register(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import get_director_expenses_register as _reg
    return _reg(*args, **kwargs)


@frappe.whitelist()
def get_balance_sheet_summary(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import get_balance_sheet_summary as _bs
    return _bs(*args, **kwargs)


@frappe.whitelist()
def get_cards_holding_data(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import get_cards_holding_data as _chd
    return _chd(*args, **kwargs)


@frappe.whitelist()
def post_station_cards_to_supplier(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import post_station_cards_to_supplier as _pcs
    return _pcs(*args, **kwargs)


@frappe.whitelist()
def undo_station_cards_posting(*args, **kwargs):
    from fuel_management.fuel_management.page.executive_dashboard.executive_dashboard import undo_station_cards_posting as _unc
    return _unc(*args, **kwargs)


@frappe.whitelist()
def get_station_purchase_items(station=None):
    if not station:
        station = frappe.defaults.get_user_default("station") or frappe.defaults.get_user_default("Fuel Station")

    if station:
        st_info = frappe.db.get_value(
            "Fuel Station",
            station,
            ["default_selling_price_list", "default_forecourt_warehouse", "default_store_warehouse"],
            as_dict=True,
        ) or {}
        station_pl = st_info.get("default_selling_price_list") or ""
        wh_list = [
            w for w in (st_info.get("default_forecourt_warehouse"), st_info.get("default_store_warehouse"))
            if w
        ]

        or_conditions = [
            "i.station = %(station)s",
            "i.station IS NULL",
            "i.station = ''",
        ]
        params = {"station": station}

        if station_pl and station_pl != "Standard Selling":
            or_conditions.append(
                "EXISTS (SELECT 1 FROM `tabItem Price` ip WHERE ip.item_code = i.name AND ip.price_list = %(price_list)s)"
            )
            params["price_list"] = station_pl

        if wh_list:
            or_conditions.append(
                "EXISTS (SELECT 1 FROM `tabBin` b WHERE b.item_code = i.name AND b.warehouse IN %(warehouses)s)"
            )
            params["warehouses"] = tuple(wh_list)

        items = frappe.db.sql(f"""
            SELECT i.name, i.item_name, i.item_group, i.stock_uom, i.station
            FROM `tabItem` i
            WHERE i.disabled = 0
              AND ({' OR '.join(or_conditions)})
            ORDER BY i.item_group ASC, i.item_name ASC
        """, params, as_dict=True)
    else:
        items = frappe.get_all(
            "Item",
            fields=["name", "item_name", "item_group", "stock_uom", "station"],
            filters={"disabled": 0},
            order_by="item_group asc, item_name asc",
            limit_page_length=5000
        )

    return items


@frappe.whitelist()
def delete_petty_cash_entry(entry_id):
    """Safely delete a Station Petty Cash Entry and reverse petty cash account balance."""
    if not entry_id:
        frappe.throw(_("Petty cash entry ID is required."))

    if not frappe.db.exists("Station Petty Cash Entry", entry_id):
        frappe.throw(_("Petty cash entry {0} not found.").format(entry_id))

    doc = frappe.get_doc("Station Petty Cash Entry", entry_id)
    if doc.shift:
        shift_status = frappe.db.get_value("Shift", doc.shift, "status")
        shift_docstatus = frappe.db.get_value("Shift", doc.shift, "docstatus")
        if shift_status != "Open" or shift_docstatus != 0:
            frappe.throw(_("Cannot delete entry from a closed shift ({0}).").format(doc.shift))

    doc.delete(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": _("Petty cash entry deleted successfully.")}


@frappe.whitelist()
def update_petty_cash_entry(entry_id, csa=None, petty_cash_account=None, category=None, expense_account=None, payee=None, amount=None, memo=None):
    """Safely update a Station Petty Cash Entry and rebalance petty cash accounts."""
    if not entry_id:
        frappe.throw(_("Petty cash entry ID is required."))

    if not frappe.db.exists("Station Petty Cash Entry", entry_id):
        frappe.throw(_("Petty cash entry {0} not found.").format(entry_id))

    doc = frappe.get_doc("Station Petty Cash Entry", entry_id)
    if doc.shift:
        shift_status = frappe.db.get_value("Shift", doc.shift, "status")
        shift_docstatus = frappe.db.get_value("Shift", doc.shift, "docstatus")
        if shift_status != "Open" or shift_docstatus != 0:
            frappe.throw(_("Cannot edit entry from a closed shift ({0}).").format(doc.shift))

    if csa:
        doc.csa = csa
    if petty_cash_account:
        doc.petty_cash_account = petty_cash_account
    if category:
        doc.category = category
    if expense_account:
        doc.expense_account = expense_account
    if payee:
        doc.payee = payee
    if amount is not None:
        doc.amount = flt(amount)
    if memo is not None:
        doc.memo = memo

    doc.save(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": _("Petty cash entry updated successfully.")}


@frappe.whitelist()
def delete_cash_transfer(entry_id):
    """Safely delete a Station Cash Transfer and cancel any related Journal Entry."""
    if not entry_id:
        frappe.throw(_("Cash Transfer entry ID is required."))

    if not frappe.db.exists("Station Cash Transfer", entry_id):
        frappe.throw(_("Cash Transfer {0} not found.").format(entry_id))

    doc = frappe.get_doc("Station Cash Transfer", entry_id)
    doc.delete(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": _("Cash Transfer deleted successfully.")}


@frappe.whitelist()
def update_cash_transfer(entry_id, date=None, transaction_number=None, destination_account=None, amount=None, source_account=None, station=None):
    """Safely update a Station Cash Transfer and synchronize its Journal Entry."""
    if not entry_id:
        frappe.throw(_("Cash Transfer entry ID is required."))

    if not frappe.db.exists("Station Cash Transfer", entry_id):
        frappe.throw(_("Cash Transfer {0} not found.").format(entry_id))

    doc = frappe.get_doc("Station Cash Transfer", entry_id)
    if date:
        doc.date = date
    if transaction_number:
        doc.transaction_number = transaction_number
    if source_account:
        doc.source_account = source_account
    if destination_account:
        doc.destination_account = destination_account
    if amount is not None:
        doc.amount = flt(amount)
    if station:
        doc.station = station

    doc.save(ignore_permissions=True)
    frappe.db.commit()
    return {"status": "success", "message": _("Cash Transfer updated successfully.")}


# ==============================================================================
# SERVICE BAY GREASE MATERIAL ISSUE (STORE -> SERVICE BAY)
# ==============================================================================
def _parse_grease_weight_kg(item_code, item_name=""):
    """Extract KG weight per tin/unit from item name/code (e.g. '0.5KG' -> 0.5, '17KG' -> 17.0)."""
    import re
    txt = f"{item_code or ''} {item_name or ''}".upper()
    m_kg = re.search(r'(\d+(?:\.\d+)?)\s*KG\b', txt)
    if m_kg:
        try:
            return float(m_kg.group(1))
        except Exception:
            pass
    m_g = re.search(r'(\d+(?:\.\d+)?)\s*(?:G|GM|GMS|GRAM|GRAMS)\b', txt)
    if m_g:
        try:
            return round(float(m_g.group(1)) / 1000.0, 3)
        except Exception:
            pass
    return 1.0


def _get_or_create_greasing_cogs_account(company=None):
    """Return 'Cost of Greasing Materials - <abbr>' under Cost of Goods Sold / Direct Expenses, creating if missing."""
    if not company:
        company = frappe.db.get_single_value("Global Defaults", "default_company") or (frappe.db.get_value("Company", {}, "name") or "")
    abbr = frappe.db.get_value("Company", company, "abbr") or (frappe.db.get_value("Company", company, "abbr") or "")
    acc_name = f"Cost of Greasing Materials - {abbr}"
    if frappe.db.exists("Account", acc_name):
        return acc_name

    # Find parent group under Expense / Direct Expenses / Stock Expenses
    parent = (
        frappe.db.get_value("Account", {"company": company, "account_name": "Direct Expenses", "is_group": 1}, "name")
        or frappe.db.get_value("Account", {"company": company, "account_name": "Stock Expenses", "is_group": 1}, "name")
        or frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 1}, "name")
    )
    if parent:
        try:
            acc = frappe.get_doc({
                "doctype": "Account",
                "account_name": "Cost of Greasing Materials",
                "parent_account": parent,
                "company": company,
                "root_type": "Expense",
                "report_type": "Profit and Loss",
                "account_type": "Cost of Goods Sold",
                "is_group": 0
            })
            acc.insert(ignore_permissions=True)
            frappe.db.commit()
            return acc.name
        except Exception:
            pass

    return (
        frappe.db.get_value("Account", {"company": company, "account_type": "Cost of Goods Sold", "is_group": 0}, "name")
        or f"Cost of Goods Sold - {abbr}"
    )


def _fetch_shift_grease_issues(shift_name):
    """Return all submitted Material Issue Stock Entries tagged for a given shift."""
    import re
    if not shift_name:
        return []
    tag = f"[GREASE_ISSUE:{shift_name}]"
    rows = frappe.db.sql("""
        SELECT
            se.name,
            se.posting_date,
            se.posting_time,
            se.owner,
            se.remarks,
            sed.item_code,
            sed.item_name,
            sed.s_warehouse as warehouse,
            sed.qty,
            sed.basic_rate as valuation_rate,
            sed.amount as total_cost
        FROM `tabStock Entry` se
        JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
        WHERE se.docstatus = 1
          AND se.purpose = 'Material Issue'
          AND se.remarks LIKE %s
        ORDER BY se.creation DESC
    """, (f"%{tag}%",), as_dict=True)

    logs = []
    for r in rows:
        rem = r.get("remarks") or ""
        m_kg = re.search(r'KG:\s*(\d+(?:\.\d+)?)', rem)
        kg_added = float(m_kg.group(1)) if m_kg else round(flt(r["qty"]) * _parse_grease_weight_kg(r["item_code"], r["item_name"]), 2)
        m_to = re.search(r'Issued To:\s*([^|]+)', rem)
        issued_to = m_to.group(1).strip() if m_to else (r.get("owner") or "")
        m_note = re.search(r'Note:\s*(.*)$', rem)
        note = m_note.group(1).strip() if m_note else ""
        logs.append({
            "stock_entry": r["name"],
            "posting_date": str(r["posting_date"]),
            "item_code": r["item_code"],
            "item_name": r["item_name"] or r["item_code"],
            "warehouse": r["warehouse"],
            "warehouse_short": (r["warehouse"] or "").rsplit(" - ", 1)[0],
            "qty": flt(r["qty"]),
            "kg_added": round(kg_added, 2),
            "valuation_rate": round(flt(r["valuation_rate"]), 2),
            "total_cost": round(flt(r["total_cost"]), 2),
            "issued_to": issued_to,
            "note": note,
            "owner": r.get("owner")
        })
    return logs


@frappe.whitelist()
def get_grease_issue_options(station=None, shift_name=None):
    """Return all grease items across the station's Store/Forecourt warehouses plus this shift's grease issue log."""
    if not station and shift_name:
        station = frappe.db.get_value("Shift", shift_name, "station")

    wh_clause = "is_group = 0 AND UPPER(name) NOT LIKE '%%TRANSIT%%' AND UPPER(name) NOT LIKE '%%WORK IN PROGRESS%%' AND UPPER(name) NOT LIKE '%%FINISHED GOODS%%'"
    if station:
        if "galana" in station.lower():
            wh_clause += " AND UPPER(name) LIKE '%%GALANA%%'"
        elif "poa" in station.lower() or "rubis" in station.lower():
            wh_clause += " AND (UPPER(name) LIKE '%%POA%%' OR UPPER(name) LIKE '%%RUBIS%%')"

    wh_rows = frappe.db.sql(f"SELECT name FROM `tabWarehouse` WHERE {wh_clause} ORDER BY name ASC", as_dict=True)
    warehouses = [{"name": w["name"], "label": w["name"].rsplit(" - ", 1)[0]} for w in wh_rows]

    all_grease_items = frappe.db.sql("""
        SELECT
            i.name as item_code,
            i.item_name,
            i.stock_uom,
            COALESCE(i.valuation_rate, 0) as default_rate
        FROM `tabItem` i
        WHERE i.disabled = 0
          AND i.is_stock_item = 1
          AND (
              UPPER(i.name) LIKE '%%GREASE%%'
              OR UPPER(i.item_name) LIKE '%%GREASE%%'
              OR UPPER(i.name) LIKE '%%EP2%%'
              OR UPPER(i.item_name) LIKE '%%EP2%%'
              OR UPPER(i.name) LIKE '%%EP3%%'
              OR UPPER(i.item_name) LIKE '%%EP3%%'
              OR UPPER(i.name) LIKE '%%EPLEX%%'
              OR UPPER(i.item_name) LIKE '%%EPLEX%%'
          )
        ORDER BY i.item_name ASC
    """, as_dict=True)

    bins = frappe.db.sql("""
        SELECT item_code, warehouse, actual_qty, valuation_rate
        FROM `tabBin`
    """, as_dict=True)
    bin_map = {(b["item_code"], b["warehouse"]): b for b in bins}

    items = []
    for wh in warehouses:
        wh_name = wh["name"]
        wh_short = wh["label"]
        for it in all_grease_items:
            code = it["item_code"]
            b = bin_map.get((code, wh_name), {})
            qty = flt(b.get("actual_qty", 0.0))
            rate = flt(b.get("valuation_rate")) or flt(it.get("default_rate")) or 0.0
            # If rate is still 0 in this warehouse, fallback to any non-zero bin valuation rate
            if not rate:
                for (b_code, _), b_row in bin_map.items():
                    if b_code == code and flt(b_row.get("valuation_rate")) > 0:
                        rate = flt(b_row.get("valuation_rate"))
                        break
            # Find other station warehouses that have stock of this item
            other_stock = []
            for o_wh in warehouses:
                if o_wh["name"] != wh_name:
                    o_qty = flt((bin_map.get((code, o_wh["name"])) or {}).get("actual_qty", 0.0))
                    if o_qty > 0:
                        o_short = "Forecourt" if "forecourt" in o_wh["name"].lower() else ("Store" if "store" in o_wh["name"].lower() else o_wh["label"])
                        other_stock.append({"warehouse": o_wh["name"], "label": o_short, "qty": o_qty})

            kg_per_unit = _parse_grease_weight_kg(code, it["item_name"])
            items.append({
                "item_code": code,
                "item_name": it["item_name"] or code,
                "stock_uom": it["stock_uom"] or "Nos",
                "warehouse": wh_name,
                "warehouse_short": wh_short,
                "actual_qty": qty,
                "other_stock": other_stock,
                "valuation_rate": round(rate, 2),
                "kg_per_unit": kg_per_unit
            })

    roles = set(frappe.get_roles(frappe.session.user))
    is_admin = (
        frappe.session.user == "Administrator"
        or "System Manager" in roles
        or "Station Manager" in roles
    )

    return {
        "station": station,
        "warehouses": warehouses,
        "items": items,
        "issued_logs": _fetch_shift_grease_issues(shift_name),
        "is_admin": is_admin
    }


@frappe.whitelist()
def issue_grease_to_service_bay(shift_name, warehouse, item_code, qty=1, issued_to=None, notes=None):
    """
    Removes grease tin(s) from Store/Forecourt via a submitted Stock Entry (Material Issue),
    posts exact valuation cost to Cost of Greasing Materials (Dr COGS / Cr Stock In Hand),
    and adds the equivalent KG weight to the active Shift's grease_top_up.
    """
    qty = flt(qty)
    if not shift_name or not frappe.db.exists("Shift", shift_name):
        frappe.throw(_("Active Shift is required to issue grease."))
    if qty <= 0:
        frappe.throw(_("Quantity must be greater than 0."))
    if not warehouse or not item_code:
        frappe.throw(_("Source Warehouse and Grease Item are required."))

    shift = frappe.get_doc("Shift", shift_name)
    if shift.docstatus != 0:
        frappe.throw(_("Cannot issue grease to a closed/submitted shift."))

    avail_qty = flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty") or 0)
    if avail_qty < qty:
        frappe.throw(_("Insufficient stock in {0}. Available: {1}, Requested: {2}.").format(
            warehouse.rsplit(" - ", 1)[0], avail_qty, qty
        ))

    item_name = frappe.db.get_value("Item", item_code, "item_name") or item_code
    kg_per_unit = _parse_grease_weight_kg(item_code, item_name)
    kg_added = round(qty * kg_per_unit, 2)

    company = frappe.db.get_single_value("Global Defaults", "default_company") or (frappe.db.get_value("Company", {}, "name") or "")
    cogs_account = _get_or_create_greasing_cogs_account(company)

    # Resolve station Cost Center so P&L attributes Greasing COGS to the right station
    cost_center = None
    if shift.station:
        if "galana" in shift.station.lower():
            cost_center = frappe.db.get_value("Cost Center", {"company": company, "name": ["like", "%Galana%"], "is_group": 0}, "name")
        elif "poa" in shift.station.lower() or "rubis" in shift.station.lower():
            cost_center = frappe.db.get_value("Cost Center", {"company": company, "name": ["like", "%Rubis%"], "is_group": 0}, "name")
    if not cost_center:
        cost_center = frappe.db.get_value("Company", company, "cost_center")

    issued_to_clean = (issued_to or frappe.session.user).strip()
    notes_clean = (notes or "").strip()
    remark = f"[GREASE_ISSUE:{shift_name}] Service Bay Grease Issue | Issued To: {issued_to_clean} | KG: {kg_added} | Note: {notes_clean}"

    se = frappe.get_doc({
        "doctype": "Stock Entry",
        "stock_entry_type": "Material Issue",
        "purpose": "Material Issue",
        "company": company,
        "posting_date": shift.shift_date or today(),
        "set_posting_time": 1,
        "remarks": remark,
        "items": [{
            "item_code": item_code,
            "s_warehouse": warehouse,
            "qty": qty,
            "expense_account": cogs_account,
            "cost_center": cost_center
        }]
    })
    se.insert(ignore_permissions=True)
    se.submit()

    total_cost = round(sum(flt(i.amount) for i in se.items), 2)

    # Automatically add KG to Shift's grease_top_up and recalculate grease_used
    new_top_up = round(flt(shift.grease_top_up) + kg_added, 2)
    new_used = round(max(0.0, flt(shift.grease_opening_balance) + new_top_up - flt(shift.grease_closing_balance)), 2)
    frappe.db.set_value("Shift", shift_name, {
        "grease_top_up": new_top_up,
        "grease_used": new_used
    }, update_modified=False)
    frappe.db.commit()

    return {
        "status": "success",
        "message": f"Issued {qty:g} × {item_name} ({kg_added:g} kg) to Service Bay. Stock Entry {se.name} submitted (COGS: KES {total_cost:,.2f}).",
        "stock_entry": se.name,
        "kg_added": kg_added,
        "total_cost": total_cost,
        "cogs_account": cogs_account,
        "new_grease_top_up": new_top_up,
        "new_grease_used": new_used,
        "issued_logs": _fetch_shift_grease_issues(shift_name)
    }


@frappe.whitelist()
def reverse_grease_issue(stock_entry_name, shift_name):
    """
    Admin safeguard: cancels a mistakenly issued Service Bay Grease Material Issue Stock Entry,
    restoring Store/Forecourt stock, reversing the COGS GL entry, and deducting KG from grease_top_up.
    """
    import re
    roles = set(frappe.get_roles(frappe.session.user))
    if not (frappe.session.user == "Administrator" or "System Manager" in roles or "Station Manager" in roles):
        frappe.throw(_("Only Administrators or Station Managers can reverse a grease issue."), frappe.PermissionError)

    if not stock_entry_name or not frappe.db.exists("Stock Entry", stock_entry_name):
        frappe.throw(_("Stock Entry {0} not found.").format(stock_entry_name))

    se = frappe.get_doc("Stock Entry", stock_entry_name)
    if se.docstatus != 1:
        frappe.throw(_("Stock Entry {0} is already cancelled or not submitted.").format(stock_entry_name))

    tag = f"[GREASE_ISSUE:{shift_name}]"
    if tag not in (se.remarks or ""):
        frappe.throw(_("Stock Entry {0} does not belong to Shift {1}.").format(stock_entry_name, shift_name))

    m_kg = re.search(r'KG:\s*(\d+(?:\.\d+)?)', se.remarks or "")
    kg_reversed = float(m_kg.group(1)) if m_kg else sum(
        flt(i.qty) * _parse_grease_weight_kg(i.item_code, i.item_name) for i in se.items
    )

    se.cancel()

    new_top_up = 0.0
    new_used = 0.0
    if shift_name and frappe.db.exists("Shift", shift_name):
        shift = frappe.get_doc("Shift", shift_name)
        new_top_up = round(max(0.0, flt(shift.grease_top_up) - kg_reversed), 2)
        new_used = round(max(0.0, flt(shift.grease_opening_balance) + new_top_up - flt(shift.grease_closing_balance)), 2)
        frappe.db.set_value("Shift", shift_name, {
            "grease_top_up": new_top_up,
            "grease_used": new_used
        }, update_modified=False)

    frappe.db.commit()

    return {
        "status": "success",
        "message": f"Reversed {stock_entry_name}. Stock restored to warehouse, COGS reversed, and {kg_reversed:g} kg deducted from Top-Up.",
        "kg_reversed": round(kg_reversed, 2),
        "new_grease_top_up": new_top_up,
        "new_grease_used": new_used,
        "issued_logs": _fetch_shift_grease_issues(shift_name)
    }


@frappe.whitelist()
def download_station_onboarding_template(station_name="", location=""):
    """
    Dynamically generates and downloads a 7-tab Excel (.xlsx) onboarding workbook
    pre-filled with all currently active ERPNext Fuel & Dry Stock Items and
    Standard Selling reference prices. Ready to upload directly to Google Sheets.
    """
    import io
    import re
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    st_name = (station_name or "").strip().upper()
    st_loc = (location or "").strip().upper()
    display_st = st_name or "NEW STATION"
    safe_file = re.sub(r"[^A-Za-z0-9_-]+", "_", st_name or "New_Station").strip("_")

    items = frappe.get_all(
        "Item",
        filters={"disabled": 0},
        fields=["name", "item_name", "item_group", "stock_uom", "standard_rate", "valuation_rate"],
        order_by="item_group asc, item_name asc",
        limit_page_length=2000,
    )
    prices = {
        p.item_code: p.price_list_rate
        for p in frappe.get_all(
            "Item Price",
            filters={"price_list": "Standard Selling", "selling": 1},
            fields=["item_code", "price_list_rate"],
            limit_page_length=2000,
        )
    }

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    NAVY_FILL = PatternFill("solid", fgColor="172554")
    SUBHEADER_FILL = PatternFill("solid", fgColor="DBEAFE")
    INPUT_FILL = PatternFill("solid", fgColor="FEF9C3")
    EXAMPLE_FILL = PatternFill("solid", fgColor="F8FAFC")
    ZEBRA_FILL = PatternFill("solid", fgColor="F1F5F9")
    GREEN_FILL = PatternFill("solid", fgColor="DCFCE7")

    TITLE_FONT = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    SUBTITLE_FONT = Font(name="Calibri", size=10, italic=True, color="1E3A8A")
    HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    BOLD_FONT = Font(name="Calibri", size=10, bold=True, color="0F172A")
    REG_FONT = Font(name="Calibri", size=10, color="0F172A")
    EXAMPLE_FONT = Font(name="Calibri", size=10, italic=True, color="64748B")

    THIN = Side(style="thin", color="CBD5E1")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

    def setup_sheet(title, banner_title, instructions, headers, col_widths):
        ws = wb.create_sheet(title=title)
        ws.views.sheetView[0].showGridLines = True
        ncols = len(headers)

        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncols)
        c1 = ws.cell(row=1, column=1, value=banner_title)
        c1.font = TITLE_FONT
        c1.fill = NAVY_FILL
        c1.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[1].height = 28

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncols)
        c2 = ws.cell(row=2, column=1, value=instructions)
        c2.font = SUBTITLE_FONT
        c2.fill = SUBHEADER_FILL
        c2.alignment = Alignment(horizontal="left", vertical="center", indent=1, wrap_text=True)
        ws.row_dimensions[2].height = 24

        ws.row_dimensions[3].height = 8
        ws.row_dimensions[4].height = 24
        for idx, h in enumerate(headers, start=1):
            cell = ws.cell(row=4, column=idx, value=h)
            cell.font = HEADER_FONT
            cell.fill = NAVY_FILL
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = BORDER

        for idx, w in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = w

        ws.freeze_panes = "A5"
        return ws

    # 1. Station & Banks
    ws1 = setup_sheet(
        "1. Station & Banks",
        f"{display_st} — Station Profile, Banking & Cards Setup",
        "Fill in the yellow cells below. Pre-filled fields match standard Kilibet setup — adjust if different for this station.",
        ["Field", "Value (Fill / Confirm)", "Notes / Example"],
        [34, 42, 52],
    )
    station_rows = [
        ("Station Name", st_name, "Official station name in ERPNext (e.g. RUBIS LITEIN)"),
        ("Location / Town", st_loc, "Town / County"),
        ("Go-Live Date (First Shift Date)", "", "e.g. 01/12/2026"),
        ("Owner / Director Email(s) for Shift Reports", "brimaxcom@gmail.com, bryanyego69@gmail.com", "Comma-separated emails to receive End Shift Reports"),
        ("Primary Settlement Bank 1 (Name & Branch)", "", "e.g. Equity Bank / KCB Bank"),
        ("Primary Settlement Bank 1 (Account Number)", "", "Optional, for reference"),
        ("Secondary Settlement Bank 2 (if any)", "", "Leave blank if only 1 bank"),
        ("Cards Accepted at Station", "RUBIS CARD, KCB VISA CARD, EQUITY CARD", "Confirm or add/remove any card types"),
        ("Supplier Card Used for Top-Ups", "RUBIS CARD (RUBIS KENYA)", "Confirm supplier card for cash top-ups"),
        ("Uses Petty Cash Module? (Yes / No)", "Yes", "Yes = Petty Cash tab; No = Expenses tab"),
        ("Has Greasing Service Bay? (Yes / No)", "", "Yes / No"),
        ("Opening Grease Stock (KG)", "", "Enter opening KG on Go-Live day (leave 0 if no greasing bay)"),
        ("Shift Schedule", "Day Shift (06:00-18:00), Night Shift (18:00-06:00)", "Confirm if same 2-shift schedule"),
    ]
    for i, (field, val, note) in enumerate(station_rows, start=5):
        ws1.row_dimensions[i].height = 22
        c_f = ws1.cell(row=i, column=1, value=field)
        c_v = ws1.cell(row=i, column=2, value=val)
        c_n = ws1.cell(row=i, column=3, value=note)
        c_f.font = BOLD_FONT
        c_v.font = REG_FONT
        c_n.font = EXAMPLE_FONT
        c_v.fill = INPUT_FILL if val == "" else GREEN_FILL
        for c in (c_f, c_v, c_n):
            c.border = BORDER
            c.alignment = Alignment(vertical="center", wrap_text=True)

    # 2. Tanks & Dips
    ws2 = setup_sheet(
        "2. Tanks & Dips",
        f"{display_st} — Underground Fuel Tanks & Opening Dips",
        "List every underground fuel tank. Replace the grey example rows with actual tanks and Day-0 opening dip readings (in Litres).",
        ["Tank Name", "Fuel Product (PETROL / DIESEL / KEROSENE)", "Tank Capacity (Litres)", "Opening Dip (Litres)", "Notes"],
        [28, 36, 22, 22, 32],
    )
    tank_examples = [
        ("Tank 1 - Petrol (Example)", "PETROL", 30000, "", "Replace with actual tank"),
        ("Tank 2 - Diesel (Example)", "DIESEL", 30000, "", "Replace with actual tank"),
    ]
    for i in range(5, 17):
        ws2.row_dimensions[i].height = 21
        is_ex = (i - 5) < len(tank_examples)
        for col in range(1, 6):
            val = tank_examples[i - 5][col - 1] if is_ex else ""
            cell = ws2.cell(row=i, column=col, value=val)
            cell.border = BORDER
            cell.font = EXAMPLE_FONT if is_ex else REG_FONT
            cell.fill = EXAMPLE_FILL if is_ex else (INPUT_FILL if col <= 4 else PatternFill())
            cell.alignment = Alignment(vertical="center", horizontal="right" if col in (3, 4) else "left")

    # 3. Pumps & Nozzles
    ws3 = setup_sheet(
        "3. Pumps & Nozzles",
        f"{display_st} — Pump Groups, Nozzles & Opening Meter Readings",
        "List every pump nozzle, which Pump Group/Island it belongs to, which Tank feeds it, and its Day-0 Opening Electronic & Manual meter readings.",
        ["Pump Group / Island", "Nozzle Name", "Linked Tank Name", "Fuel Product", "Opening Electronic Meter", "Opening Manual Meter"],
        [22, 22, 26, 16, 24, 24],
    )
    nozzle_examples = [
        ("PUMP 1", "PMS 1", "Tank 1 - Petrol", "PETROL", "", ""),
        ("PUMP 1", "AGO 1", "Tank 2 - Diesel", "DIESEL", "", ""),
        ("PUMP 2", "PMS 2", "Tank 1 - Petrol", "PETROL", "", ""),
        ("PUMP 2", "AGO 2", "Tank 2 - Diesel", "DIESEL", "", ""),
    ]
    for i in range(5, 31):
        ws3.row_dimensions[i].height = 21
        is_ex = (i - 5) < len(nozzle_examples)
        for col in range(1, 7):
            val = nozzle_examples[i - 5][col - 1] if is_ex else ""
            cell = ws3.cell(row=i, column=col, value=val)
            cell.border = BORDER
            cell.font = EXAMPLE_FONT if is_ex else REG_FONT
            cell.fill = EXAMPLE_FILL if is_ex else INPUT_FILL
            cell.alignment = Alignment(vertical="center", horizontal="right" if col in (5, 6) else "left")

    # 4. M-Pesa Tills
    ws4 = setup_sheet(
        "4. M-Pesa Tills",
        f"{display_st} — M-Pesa Tills & Bank Settlement Mapping",
        "List all active M-Pesa Tills at this station, which Pump Group(s) use each till, and which bank account it settles into.",
        ["Till Name", "Till Number / Shortcode", "Linked Pump Group(s)", "Settlement Bank Name", "Notes"],
        [20, 24, 30, 26, 30],
    )
    till_examples = [
        ("TILL 1", "e.g. 123456", "PUMP 1", "Equity Bank", "Replace with actual till"),
        ("TILL 2", "e.g. 123457", "PUMP 2", "Equity Bank", "Replace with actual till"),
        ("TILL LUBES", "e.g. 123458", "Lubes & Accessories", "Equity Bank", "If separate till for dry stock"),
    ]
    for i in range(5, 17):
        ws4.row_dimensions[i].height = 21
        is_ex = (i - 5) < len(till_examples)
        for col in range(1, 6):
            val = till_examples[i - 5][col - 1] if is_ex else ""
            cell = ws4.cell(row=i, column=col, value=val)
            cell.border = BORDER
            cell.font = EXAMPLE_FONT if is_ex else REG_FONT
            cell.fill = EXAMPLE_FILL if is_ex else (INPUT_FILL if col <= 4 else PatternFill())
            cell.alignment = Alignment(vertical="center")

    # 5. Staff & Logins
    ws5 = setup_sheet(
        "5. Staff & Logins",
        f"{display_st} — CSAs, Head CSAs & Station Managers",
        "List all staff assigned to this station. Email is required only for Head CSAs / Managers who will log into ERPNext.",
        ["Full Name", "Role (CSA / HEAD CSA / Manager)", "Phone Number", "Login Email (Head CSA / Manager only)", "Notes"],
        [28, 30, 18, 36, 26],
    )
    staff_examples = [
        ("Jane Doe (Example)", "HEAD CSA", "07XXXXXXXX", "jane@kilibet.co.ke", "Gets ERPNext login"),
        ("John Kiprop (Example)", "CSA", "07XXXXXXXX", "", "Forecourt attendant"),
    ]
    for i in range(5, 30):
        ws5.row_dimensions[i].height = 21
        is_ex = (i - 5) < len(staff_examples)
        for col in range(1, 6):
            val = staff_examples[i - 5][col - 1] if is_ex else ""
            cell = ws5.cell(row=i, column=col, value=val)
            cell.border = BORDER
            cell.font = EXAMPLE_FONT if is_ex else REG_FONT
            cell.fill = EXAMPLE_FILL if is_ex else (INPUT_FILL if col <= 4 else PatternFill())
            cell.alignment = Alignment(vertical="center")

    # 6. Prices & Opening Stock
    ws6 = setup_sheet(
        "6. Prices & Opening Stock",
        f"{display_st} — Fuel & Dry Stock Selling Prices + Day-0 Opening Stock Count",
        "Pre-filled live from ERPNext active items & Standard Selling prices. Update Selling Price if different, and enter Day-0 Opening Forecourt & Store quantities.",
        [
            "Item Code",
            "Item Name",
            "Item Group",
            "UOM",
            "Ref Price (Standard)",
            f"{display_st} Selling Price (KES)",
            "Opening Forecourt Qty",
            "Opening Store Qty",
            "Buying / Cost Rate (Optional)",
        ],
        [26, 36, 22, 10, 20, 26, 20, 18, 24],
    )

    def sort_key(x):
        g = (x.get("item_group") or "").upper()
        n = (x.get("item_name") or "").upper()
        is_fuel = 0 if ("FUEL" in g or n in ("PETROL", "DIESEL", "KEROSENE", "SUPER", "AGO", "PMS")) else 1
        return (is_fuel, g, n)

    sorted_items = sorted(items, key=sort_key)
    for idx, it in enumerate(sorted_items, start=5):
        ws6.row_dimensions[idx].height = 20
        ref_p = flt(prices.get(it["name"]) or it.get("standard_rate") or 0)
        val_r = flt(it.get("valuation_rate") or 0)
        vals = [
            it["name"],
            it["item_name"],
            it["item_group"],
            it["stock_uom"],
            ref_p if ref_p else "",
            ref_p if ref_p else "",
            "",
            "",
            val_r if val_r else "",
        ]
        is_fuel_row = sort_key(it)[0] == 0
        for col, v in enumerate(vals, start=1):
            cell = ws6.cell(row=idx, column=col, value=v)
            cell.border = BORDER
            cell.font = BOLD_FONT if is_fuel_row else REG_FONT
            if col in (6, 7, 8):
                cell.fill = INPUT_FILL
            elif is_fuel_row:
                cell.fill = GREEN_FILL
            elif idx % 2 == 1:
                cell.fill = ZEBRA_FILL
            if col in (5, 6, 7, 8, 9):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                if col in (5, 6, 9) and v != "":
                    cell.number_format = "#,##0.00"
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

    # 7. Credit Customers
    ws7 = setup_sheet(
        "7. Credit Customers",
        f"{display_st} — Credit Customers Allowed at This Station",
        "List any existing or new credit customers authorized to fuel on credit at this station.",
        ["Customer Name", "Existing Kilibet Customer? (Yes/No)", "Phone / Contact", "Credit Limit (KES)", "Opening Balance (KES)", "Authorized Vehicles (Optional)"],
        [32, 28, 18, 20, 22, 34],
    )
    for i in range(5, 25):
        ws7.row_dimensions[i].height = 21
        for col in range(1, 7):
            cell = ws7.cell(row=i, column=col, value="")
            cell.border = BORDER
            cell.font = REG_FONT
            cell.fill = INPUT_FILL
            cell.alignment = Alignment(vertical="center", horizontal="right" if col in (4, 5) else "left")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    frappe.local.response.filename = f"{safe_file}_Onboarding_Template.xlsx"
    frappe.local.response.filecontent = buf.getvalue()
    frappe.local.response.type = "download"


@frappe.whitelist()
def get_station_main_cash_ledger(station=None, from_date=None, to_date=None):
    """
    Returns the live balance and running GL ledger for a Fuel Station's Main Cash Account
    so CSAs / supervisors can track Shift Main Cash directly in the Shift Operation SPA.
    """
    from frappe.utils import flt, nowdate, add_days

    if not station:
        station = frappe.defaults.get_user_default("station")
    if not station:
        frappe.throw("Please select a Fuel Station.")

    cash_account = frappe.db.get_value("Fuel Station", station, "cash_account")
    if not cash_account:
        return {
            "station": station,
            "account": None,
            "current_balance": 0.0,
            "opening_balance": 0.0,
            "period_in": 0.0,
            "period_out": 0.0,
            "closing_balance": 0.0,
            "entries": [],
            "message": f"No Main Cash Account configured on Fuel Station '{station}'."
        }

    to_date = to_date or nowdate()
    from_date = from_date or add_days(to_date, -14)

    # 1. All-time live balance
    current_balance = flt(frappe.db.sql("""
        SELECT IFNULL(SUM(debit - credit), 0)
        FROM `tabGL Entry`
        WHERE account = %s AND is_cancelled = 0
    """, (cash_account,))[0][0])

    # 2. Opening balance strictly before from_date
    opening_balance = flt(frappe.db.sql("""
        SELECT IFNULL(SUM(debit - credit), 0)
        FROM `tabGL Entry`
        WHERE account = %s AND is_cancelled = 0 AND posting_date < %s
    """, (cash_account, from_date))[0][0])

    # 3. Period GL entries with Journal Entry user_remark
    rows = frappe.db.sql("""
        SELECT
            gl.name,
            gl.posting_date,
            gl.voucher_type,
            gl.voucher_no,
            gl.against,
            gl.debit,
            gl.credit,
            COALESCE(NULLIF(gl.remarks, ''), NULLIF(je.user_remark, ''), gl.against, gl.voucher_type) AS description,
            gl.creation
        FROM `tabGL Entry` gl
        LEFT JOIN `tabJournal Entry` je
            ON gl.voucher_type = 'Journal Entry' AND gl.voucher_no = je.name
        WHERE gl.account = %s
          AND gl.is_cancelled = 0
          AND gl.posting_date BETWEEN %s AND %s
        ORDER BY gl.posting_date ASC, gl.creation ASC
    """, (cash_account, from_date, to_date), as_dict=True)

    running = opening_balance
    period_in = 0.0
    period_out = 0.0
    entries = []
    for r in rows:
        dr = flt(r.debit)
        cr = flt(r.credit)
        running += (dr - cr)
        period_in += dr
        period_out += cr
        entries.append({
            "posting_date": str(r.posting_date),
            "voucher_type": r.voucher_type,
            "voucher_no": r.voucher_no,
            "description": r.description or "",
            "debit": dr,
            "credit": cr,
            "balance": running,
        })

    return {
        "station": station,
        "account": cash_account,
        "from_date": str(from_date),
        "to_date": str(to_date),
        "current_balance": current_balance,
        "opening_balance": opening_balance,
        "period_in": period_in,
        "period_out": period_out,
        "closing_balance": running,
        "entries": entries,
    }



