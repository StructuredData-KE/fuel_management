# -*- coding: utf-8 -*-
import frappe
from frappe.model.document import Document

def get_or_create_payments_holding_account(station=None, company=None):
    """
    Returns (and creates if missing) the station-specific Payments Holding Account
    under Current Assets so non-cash customer payments sit in holding until reconciled
    into the final Bank / M-Pesa / Cash account.
    """
    if not company:
        company = frappe.db.get_single_value("Global Defaults", "default_company") or "KILIBET INVESTMENT LTD"
    abbr = frappe.db.get_value("Company", company, "abbr") or "KIL"

    station_label = ""
    if station:
        st_upper = str(station).upper()
        if "GALANA" in st_upper:
            station_label = "Galana Annex"
        elif "RUBIS" in st_upper or "POA" in st_upper:
            station_label = "Rubis Poa Place"
        else:
            station_label = str(station).strip().title()

    base_name = f"Payments Holding Account - {station_label}" if station_label else "Payments Holding Account"
    full_name = f"{base_name} - {abbr}"

    if frappe.db.exists("Account", full_name):
        return full_name

    parent_acc = f"Current Assets - {abbr}"
    if not frappe.db.exists("Account", parent_acc):
        parent_acc = frappe.db.get_value(
            "Account",
            {"company": company, "is_group": 1, "root_type": "Asset"},
            "name",
        )

    if not parent_acc:
        return frappe.db.get_value("Company", company, "default_cash_account")

    acc = frappe.new_doc("Account")
    acc.account_name = base_name
    acc.parent_account = parent_acc
    acc.company = company
    acc.is_group = 0
    acc.root_type = "Asset"
    acc.report_type = "Balance Sheet"
    acc.account_type = "Current Asset"
    acc.flags.ignore_permissions = True
    acc.insert()
    return acc.name


def get_card_holding_account_for_mop(mode_of_payment, station=None, company=None):
    """
    If mode_of_payment is a Card (e.g. Rubis Card, Galana Card, KCB Visa Card, Equity Card),
    returns the corresponding station-specific Cards Holding Account so card-based customer payments
    go to Cards Holding first (instead of directly into Supplier A/C or Payments Holding).
    Returns None for non-card payment modes.
    """
    mop_upper = (mode_of_payment or "").upper()
    if "CARD" not in mop_upper:
        return None

    if not company:
        company = frappe.db.get_single_value("Global Defaults", "default_company") or "KILIBET INVESTMENT LTD"
    abbr = frappe.db.get_value("Company", company, "abbr") or "KIL"

    # 1. Check Station Card Type master first (works dynamically for any station/brand)
    if station:
        sct_acc = frappe.db.get_value(
            "Station Card Type",
            {"card_name": mode_of_payment, "station": station, "status": "Active"},
            "default_account",
        )
        if sct_acc and frappe.db.exists("Account", sct_acc):
            return sct_acc

    st_upper = (station or "").upper()
    if "GALANA" in st_upper:
        st_short = "Galana"
    elif "RUBIS" in st_upper or "POA" in st_upper:
        st_short = "Rubis"
    else:
        st_short = (station or "").strip()

    candidates = []
    if "KCB" in mop_upper:
        if st_short:
            candidates.append(f"KCB Cards Holding - {st_short} - {abbr}")
        candidates.append(f"KCB Cards Holding Account - {abbr}")
    elif "EQUITY" in mop_upper:
        if st_short:
            candidates.append(f"Equity Cards Holding - {st_short} - {abbr}")
        candidates.append(f"Equity Cards Holding Account - {abbr}")
    elif "RUBIS" in mop_upper:
        candidates.append(f"Rubis Cards Holding Account - {abbr}")
    elif "GALANA" in mop_upper:
        candidates.append(f"Galana Cards Holding Account - {abbr}")
    else:
        mop_clean = (mode_of_payment or "").strip()
        if st_short:
            candidates.append(f"{mop_clean} Holding - {st_short} - {abbr}")
        candidates.append(f"{mop_clean} Holding Account - {abbr}")

    for candidate in candidates:
        if candidate and frappe.db.exists("Account", candidate):
            return candidate
    return None


class CustomerPayment(Document):
    def on_update(self):
        self.create_or_update_journal_entry()

    def on_trash(self):
        self.delete_journal_entry()

    def create_or_update_journal_entry(self):
        from frappe.utils import flt
        
        # Prevent posting zero or negative payments
        if flt(self.amount) <= 0:
            return

        # Cancel and delete any existing Journal Entry for this payment reference
        self.delete_journal_entry()

        company = frappe.defaults.get_user_default("Company")
        if not company:
            # Fallback to first company in the system if default not set
            companies = frappe.get_all("Company")
            if companies:
                company = companies[0].name
            else:
                frappe.throw("No Company found in the system.")

        # 1. Determine Debit Account
        debit_account = None
        is_card_holding = False
        if self.shift:
            # Route through Shift Control if linked to a shift, regardless of payment mode
            station = frappe.db.get_value("Shift", self.shift, "station")
            if station:
                debit_account = frappe.db.get_value("Fuel Station", station, "shift_control_account")
        else:
            # Direct (non-shift) non-cash payments:
            # - Card payments -> station Cards Holding Account
            # - Other non-cash (Bank/M-Pesa/Cheque) -> station Payments Holding Account
            if "CASH" not in (self.mode_of_payment or "").upper():
                station = getattr(self, "station", None)
                if not station and self.mode_of_payment and frappe.db.has_column("Mode of Payment", "custom_fuel_station"):
                    station = frappe.db.get_value("Mode of Payment", self.mode_of_payment, "custom_fuel_station")
                if not station and frappe.db.has_column("Customer", "station") and self.customer:
                    station = frappe.db.get_value("Customer", self.customer, "station")
                if not station:
                    station = frappe.db.get_value("Fuel Station", {"status": "Active"}, "name") or "RUBIS POA PLACE"
                card_acc = get_card_holding_account_for_mop(self.mode_of_payment, station=station, company=company)
                if card_acc:
                    debit_account = card_acc
                    is_card_holding = True
                else:
                    debit_account = get_or_create_payments_holding_account(station=station, company=company)
        
        if not debit_account:
            # Get default account mapped to the Mode of Payment
            debit_account = frappe.db.get_value("Mode of Payment Account", {"parent": self.mode_of_payment, "company": company}, "default_account")

        if not debit_account:
            frappe.throw(f"Accounting Configuration Error: No Default Account found for Mode of Payment '{self.mode_of_payment}' for Company '{company}'.")

        # 2. Determine Credit Account (Customer AR)
        credit_account = frappe.db.get_value("Party Account", {"parent": self.customer, "parenttype": "Customer", "company": company}, "account")
        if not credit_account:
            credit_account = frappe.db.get_value("Company", company, "default_receivable_account")

        if not credit_account:
            frappe.throw(f"Accounting Configuration Error: No Accounts Receivable account found for Customer '{self.customer}'.")

        # 3. Create and submit standard ERPNext Journal Entry
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.posting_date = self.date or frappe.utils.nowdate()
        je.company = company
        je.user_remark = f"Customer Payment Reference: {self.name}"
        
        je.append("accounts", {
            "account": debit_account,
            "debit_in_account_currency": self.amount,
            "user_remark": f"Customer Payment via {self.mode_of_payment} (Ref: {self.trans_no or ''})"
        })
        je.append("accounts", {
            "account": credit_account,
            "party_type": "Customer",
            "party": self.customer,
            "credit_in_account_currency": self.amount,
            "user_remark": f"Customer Payment collected by {self.csa or 'System'}"
        })
        
        je.flags.ignore_permissions = True
        je.insert()
        je.submit()

    def delete_journal_entry(self):
        # Find active linked Journal Entries
        existing_jes = frappe.get_all(
            "Journal Entry", 
            filters={"user_remark": f"Customer Payment Reference: {self.name}", "docstatus": ["<", 2]},
            fields=["name", "docstatus"]
        )
        for je in existing_jes:
            je_doc = frappe.get_doc("Journal Entry", je.name)
            if je.docstatus == 1:
                je_doc.flags.ignore_permissions = True
                je_doc.cancel()
            elif je.docstatus == 0:
                frappe.delete_doc("Journal Entry", je.name, ignore_permissions=True)

