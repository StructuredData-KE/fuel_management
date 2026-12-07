app_name = "fuel_management"
app_title = "Fuel Management"
app_publisher = "USER"
app_description = "Fuel Management System"
app_email = "user@example.com"
app_license = "mit"

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/fuel_management/css/fuel_management.css"
# app_include_js = "/assets/fuel_management/js/fuel_management.js"

# include js, css files in header of web template
# web_include_css = "/assets/fuel_management/css/fuel_management.css"
# web_include_js = "/assets/fuel_management/js/fuel_management.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "fuel_management/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "fuel_management/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
#	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
#	"methods": "fuel_management.utils.jinja_methods",
#	"filters": "fuel_management.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "fuel_management.install.before_install"
after_install = "fuel_management.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "fuel_management.uninstall.before_uninstall"
# after_uninstall = "fuel_management.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "fuel_management.utils.before_app_install"
# after_app_install = "fuel_management.utils.after_app_install"

# Integration Teardown
# --------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "fuel_management.utils.before_app_uninstall"
# after_app_uninstall = "fuel_management.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "fuel_management.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
#	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
#	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
#	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
#	"*": {
#		"on_update": "method",
#		"on_cancel": "method",
#		"on_trash": "method"
#	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
#	"all": [
#		"fuel_management.tasks.all"
#	],
#	"daily": [
#		"fuel_management.tasks.daily"
#	],
#	"hourly": [
#		"fuel_management.tasks.hourly"
#	],
#	"weekly": [
#		"fuel_management.tasks.weekly"
#	],
#	"monthly": [
#		"fuel_management.tasks.monthly"
#	],
# }

# Testing
# -------

# before_tests = "fuel_management.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
#	"frappe.desk.doctype.event.event.get_events": "fuel_management.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
#	"Task": "fuel_management.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["fuel_management.utils.before_request"]
# after_request = ["fuel_management.utils.after_request"]

# Job Events
# ----------
# before_job = ["fuel_management.utils.before_job"]
# after_job = ["fuel_management.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
#	{
#		"doctype": "{doctype_1}",
#		"filter_by": "{filter_by}",
#		"redact_fields": ["{field_1}", "{field_2}"],
#		"partial": 1,
#	},
#	{
#		"doctype": "{doctype_2}",
#		"filter_by": "{filter_by}",
#		"partial": 1,
#	},
#	{
#		"doctype": "{doctype_3}",
#		"strict": False,
#	},
#	{
#		"doctype": "{doctype_4}"
#	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
#	"fuel_management.auth.validate"
# ]


doc_events = {
    "Staff Shortage Correction": {
        "on_submit": "fuel_management.fuel_management.api.on_submit_shortage_correction",
        "on_cancel": "fuel_management.fuel_management.api.on_cancel_shortage_correction"
    },
    "Staff Shortage Payment": {
        "on_submit": "fuel_management.fuel_management.api.on_submit_shortage_payment",
        "on_cancel": "fuel_management.fuel_management.api.on_cancel_shortage_payment"
    },
    "Borrowed Product": {
        "after_insert": "fuel_management.fuel_management.api.on_borrowed_product_inserted"
    },
    "Stock Entry": {
        "on_submit": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
        "on_cancel": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
    },
    "Sales Invoice": {
        "on_submit": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
        "on_cancel": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
    },
    "Delivery Note": {
        "on_submit": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
        "on_cancel": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
    },
    "Purchase Receipt": {
        "on_submit": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
        "on_cancel": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
    },
    "Purchase Invoice": {
        "on_submit": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
        "on_cancel": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
    },
    "Stock Reconciliation": {
        "on_submit": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
        "on_cancel": "fuel_management.fuel_management.stock_validation.validate_no_negative_inventory_stock",
    },
}

fixtures = [
    {
        "dt": "Custom Field",
        "filters": [
            [
                "name",
                "in",
                [
                    "Customer-station",
                    "Customer-customer_vehicles",
                    "Customer-is_shared_customer",
                    "Customer-fuel_active",
                    "Customer-credit_limit",
                    "Customer-allowed_stations",
                    "Customer-running_balance",
                    "Customer Payment-is_reconciled",
                    "Customer Payment-reconciled_by",
                    "Customer Payment-reconciled_date",
                    "Employee-station",
                    "Fuel Shift Template-station",
                    "Fuel Station-default_selling_price_list",
                    "Fuel Station-enable_greasing",
                    "Item-station",
                    "Item-is_fuel",
                    "Item-is_lubricant",
                    "Item-is_gas",
                    "M-Pesa Till-bank_name",
                    "M-Pesa Till-bank_account",
                    "Mode of Payment-custom_fuel_station",
                    "Purchase Invoice-custom_kra_invoice_number",
                    "Shift-report_html",
                    "Shift Greasing Sale-is_invoice_sale",
                    "Shift Greasing Sale-reference_invoice",
                    "Shift M-Pesa Payment-bank_name",
                    "Station Cards-is_reconciled",
                    "Station Cards-reconciled_by",
                    "Station Cards-reconciled_date",
                    "Supplier-fuel_active",
                    "Supplier-credit_limit",
                    "Supplier-running_balance",
                ],
            ]
        ],
    },
    {
        "dt": "Role",
        "filters": [["name", "in", ["Fuel Manager", "Fleet Manager", "CSA"]]],
    },
    {
        "dt": "Property Setter",
        "filters": [["name", "in", ["Station Purchase-naming_series-options"]]],
    },
]
