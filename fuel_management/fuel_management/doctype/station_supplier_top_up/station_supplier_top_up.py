# -*- coding: utf-8 -*-
import frappe
from frappe.model.document import Document

class StationSupplierTopUp(Document):
    def validate(self):
        if self.mode_of_payment:
            mop_type = frappe.db.get_value("Mode of Payment", self.mode_of_payment, "type") or ""
            if mop_type.lower() != "cash" and "cash" not in self.mode_of_payment.lower():
                frappe.throw(f"Only Cash mode of payment is allowed for Supplier Top-Ups (got '{self.mode_of_payment}').")
