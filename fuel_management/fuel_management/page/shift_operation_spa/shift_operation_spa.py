import frappe
from frappe.utils import getdate, nowdate, flt

@frappe.whitelist()
def get_debtors_data(station=None):
    from fuel_management.fuel_management.api import get_debtors_data as api_get_debtors_data
    return api_get_debtors_data(station=station)

@frappe.whitelist()
def get_customer_transactions(customer_id=None, customer=None, **kwargs):
    from fuel_management.fuel_management.api import get_customer_transactions as api_get_customer_transactions
    return api_get_customer_transactions(customer_id=customer_id, customer=customer, **kwargs)

@frappe.whitelist()
def get_detailed_customer_statement(customer_id=None, customer=None, start_date=None, end_date=None, **kwargs):
    from fuel_management.fuel_management.api import get_detailed_customer_statement as api_statement
    return api_statement(customer_id=customer_id, customer=customer, start_date=start_date, end_date=end_date, **kwargs)


@frappe.whitelist()
def get_debtors_aging_analysis(as_of_date=None, station=None, **kwargs):
    from fuel_management.fuel_management.api import get_debtors_aging_analysis as api_aging
    return api_aging(as_of_date=as_of_date, station=station, **kwargs)

@frappe.whitelist()
def get_daily_sales_breakdown(station=None, from_date=None, to_date=None, month=None, year=None):
    from fuel_management.fuel_management.api import get_daily_sales_breakdown as _get_dsb
    return _get_dsb(station=station, from_date=from_date, to_date=to_date, month=month, year=year)

@frappe.whitelist()
def get_monthly_volume_analysis(station=None, from_date=None, to_date=None, month=None, year=None):
    from fuel_management.fuel_management.api import get_monthly_volume_analysis as _get_mva
    return _get_mva(station=station, from_date=from_date, to_date=to_date, month=month, year=year)



