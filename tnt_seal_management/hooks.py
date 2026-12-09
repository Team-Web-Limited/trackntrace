app_name = "tnt_seal_management"
app_title = "Tnt Seal Management"
app_publisher = "teamweb"
app_description = "tnt-seal"
app_email = "teamweb@gmail.com"
app_license = "mit"

# Fixtures
# ------------------
# The Custom Fields this app owns. They used to be created only by patches
# (patches/add_customer_tax_category_field.py,
# patches/add_sales_order_customer_response_fields.py),
# which meant a *fresh* install never got them: `bench install-app` marks every
# entry in patches.txt as already-executed without running it, so the columns
# silently never existed and every read of them raised
# OperationalError (1054, "Unknown column ..."). Shipping them as fixtures makes
# them part of install and of every subsequent migrate. The patches are kept
# (idempotent) so already-installed sites still converge.
fixtures = [
	{
		"doctype": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"Customer-custom_tax_category",
					"Customer-custom_division",
					"Customer-custom_branches_section",
					"Customer-custom_division_all",
					"Customer-custom_division_fms",
					"Customer-custom_division_ects",
					"Customer-custom_division_rects",
					"Purchase Receipt Item-custom_belongs_to",
					"Warehouse-custom_division",
					"Warehouse-custom_branches_section",
					"Warehouse-custom_division_all",
					"Warehouse-custom_division_fms",
					"Warehouse-custom_division_ects",
					"Warehouse-custom_division_rects",
					"Item-custom_is_seal",
					"Warehouse-custom_seal_management_section",
					"Warehouse-custom_is_main_seal_store",
					"Warehouse-custom_show_erp_stock",
					"Warehouse-custom_seals_in_stock",
					"Warehouse-custom_customer",
					"Installation Location-custom_imei_number",
					"Installation Location-custom_container_number",
					"Sales Invoice Vehicle-custom_imei_number",
					"Sales Invoice Vehicle-custom_container_number",
					"Sales Order-custom_rects_order_type",
					"Sales Order-custom_rects_reference",
					"Warehouse-custom_location",
					"User-custom_seal_base_location",
					"User-custom_seal_manager",
					"User-custom_listed_pcb_team_leader",
					"Warehouse-custom_seal_column",
					"Sales Order-custom_customer_response",
					"Sales Order-custom_customer_response_by",
					"Sales Order-custom_customer_response_date",
					"Sales Order-custom_customer_response_remarks",
					"Quotation-custom_account_manager",
					"Quotation-custom_account_manager_name",
					"Issue-custom_device_removal_section",
					"Issue-custom_return_warehouse",
					"Issue-custom_no_device_recovered",
					"Issue-custom_no_device_reason",
					"Issue-custom_removed_devices",
				],
			]
		],
	},
	{
		# Grants the Account Manager role read/write access to the core
		# Warehouse doctype, which the "Warehouses" dashboard card on the
		# TNT Seal Management workspace links to, and read-only access to the
		# other Warehouses page roles so clicking a row opens the warehouse.
		# Shipping it as a fixture keeps the grant part of install/migrate
		# rather than a DB-only change made through the Role Permission Manager.
		"doctype": "Custom DocPerm",
		"filters": [
			[
				"parent",
				"=",
				"Warehouse",
			],
			[
				"role",
				"in",
				["Account Manager", "Operations Control Room", "Management", "Managing Director"],
			],
		],
	},
]

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": "tnt_seal_management",
		"logo": "/assets/tnt_seal_management/images/tnt-seal-management-logo.svg",
		"title": "PCB Seal Management",
		"route": "/app/tnt-seal-management",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/tnt_seal_management/css/tnt_seal_management.css"
# A .bundle.js gets a content-hashed file name on every build. A plain
# /assets/... path keeps the same URL, and Frappe Cloud serves it as
# "immutable" for a year, so browsers kept running old code after deploys.
app_include_js = "tnt_seal_management.bundle.js"

# include js, css files in header of web template
# web_include_css = "/assets/tnt_seal_management/css/tnt_seal_management.css"
# web_include_js = "/assets/tnt_seal_management/js/tnt_seal_management.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "tnt_seal_management/public/scss/website"

portal_menu_items = [
	{
		"title": "Customer Portal",
		"route": "/customer-portal",
		"reference_doctype": "Tagging Booking",
		"role": "Customer",
	},
	{
		"title": "Docs",
		"route": "/docs",
		"role": "Customer",
	},
]

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Sales Order": "public/js/sales_order.js",
	"Warehouse": "public/js/warehouse.js",
	"Customer": "public/js/customer.js",
	"Purchase Receipt": "public/js/purchase_receipt.js",
	"Item": "public/js/item.js",
	"Issue": "public/js/issue.js",
}
doctype_list_js = {"Sales Order": "public/js/sales_order_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "tnt_seal_management/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
role_home_page = {
	"Customer": "customer-portal"
}

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
jinja = {
	"methods": [
		"tnt_seal_management.tnt_seal_management.api.print_signatures.rects_quotation_signature",
	],
}
# jinja = {
# 	"methods": "tnt_seal_management.utils.jinja_methods",
# 	"filters": "tnt_seal_management.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "tnt_seal_management.install.before_install"
after_install = "tnt_seal_management.install.after_install"

# Re-pin the TNT landing page after every migrate so it survives schema syncs.
after_migrate = "tnt_seal_management.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "tnt_seal_management.uninstall.before_uninstall"
# after_uninstall = "tnt_seal_management.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "tnt_seal_management.utils.before_app_install"
# after_app_install = "tnt_seal_management.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "tnt_seal_management.utils.before_app_uninstall"
# after_app_uninstall = "tnt_seal_management.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "tnt_seal_management.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "tnt_seal_management.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

permission_query_conditions = {
	"Seal Device": "tnt_seal_management.tnt_seal_management.doctype.seal_device.seal_device.get_permission_query_conditions",
	"PCB Assignment": "tnt_seal_management.tnt_seal_management.doctype.pcb_assignment.pcb_assignment.get_permission_query_conditions",
	"Journey Request": "tnt_seal_management.tnt_seal_management.doctype.journey_request.journey_request.get_permission_query_conditions",
}

has_permission = {
	"PCB Assignment": "tnt_seal_management.tnt_seal_management.doctype.pcb_assignment.pcb_assignment.has_permission",
	"Journey Request": "tnt_seal_management.tnt_seal_management.doctype.journey_request.journey_request.has_permission",
}

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	# Seal Manager role follows the User form's Seal Manager checkbox, even with a
	# Role Profile (which otherwise rebuilds the roles on every save).
	"User": {
		"validate": "tnt_seal_management.tnt_seal_management.api.user_flags.apply_seal_manager_flag",
	},
	# Keeps the Customer Branch checkboxes consistent (All <-> FMS + ECTS + RECTS).
	"Customer": {
		"validate": "tnt_seal_management.tnt_seal_management.api.customer_branches.normalize_branches",
		# A converted lead/prospect: fill custom_customer on its quotations.
		"after_insert": [
			"tnt_seal_management.quotation_customer.link_quotations_to_new_customer",
			# ...and its account manager (see quotation_account_manager.py).
			"tnt_seal_management.quotation_account_manager.fill_for_converted_customer",
		],
	},
	# Same for the Warehouse Branch checkboxes.
	"Warehouse": {
		"validate": "tnt_seal_management.tnt_seal_management.api.customer_branches.normalize_branches",
	},
	# Seal serials on a Material Receipt / Issue / Transfer become "Seal Transfer"
	# history rows, and move custody when the target is a seal warehouse (Branch ECTS Division or Both).
	"Stock Entry": {
		"before_submit": "tnt_seal_management.tnt_seal_management.api.stock_seal_transfers.check_stock_entry_systems",
		"on_submit": "tnt_seal_management.tnt_seal_management.api.stock_seal_transfers.on_stock_entry_submit",
		"on_cancel": "tnt_seal_management.tnt_seal_management.api.stock_seal_transfers.on_stock_entry_cancel",
	},
	# Serials received on a seal item become Seal Devices in the receiving warehouse.
	"Purchase Receipt": {
		"validate": [
			"tnt_seal_management.tnt_seal_management.api.stock_seal_transfers.set_receipt_systems",
			# Serials on an item that doesn't track them: say so on save, not as a bare error at submit.
			"tnt_seal_management.tnt_seal_management.api.serial_tracking.check_untracked_serials",
		],
		"on_submit": "tnt_seal_management.tnt_seal_management.api.stock_seal_transfers.create_seals_from_purchase_receipt",
	},
	# Customer emails when a journey starts (In Transit) and arrives.
	"Seal Journey": {
		"on_update": "tnt_seal_management.tnt_seal_management.api.customer_journey_emails.notify_customer_on_journey_event",
	},
	"Sales Invoice": {
		# Marks the linked Seal Journey(s) Billed once the invoice is fully paid.
		# on_change (not on_update) so it also catches the db_set-only status flip
		# ERPNext does when a Payment Entry is reconciled against the invoice.
		"on_change": "tnt_seal_management.tnt_seal_management.doctype.seal_journey.seal_journey.sync_billing_from_sales_invoice",
		"validate": [
			"tnt_seal_management.vehicle_links.validate_vehicle_links",
			# IMEI / container from the Sales Order's Installation Location rows.
			"tnt_seal_management.invoice_vehicle_details.fill_vehicle_details",
			# VAT-inclusive foreign-currency invoices that are a cent out (see inclusive_tax_rounding.py).
			"tnt_seal_management.inclusive_tax_rounding.absorb_rounding_gap",
		],
	},
	# Vehicle rows must name an existing Vehicle (see vehicle_links.py).
	"Quotation": {
		"validate": [
			"tnt_seal_management.vehicle_links.validate_vehicle_links",
			# Fill custom_customer from the party (see quotation_customer.py).
			"tnt_seal_management.quotation_customer.set_quotation_customer",
			# Snapshot the customer's account manager (see quotation_account_manager.py).
			"tnt_seal_management.quotation_account_manager.set_account_manager",
		],
	},
	"Sales Order": {"validate": "tnt_seal_management.vehicle_links.validate_vehicle_links"},
	"Delivery Note": {"validate": "tnt_seal_management.vehicle_links.validate_vehicle_links"},
	# Device removal: removed devices go back to the field technician by a
	# return Delivery Note, and the Issue can't close until they have.
	"Issue": {"validate": "tnt_seal_management.device_removal.validate_issue"},
}

# Scheduled Tasks
# ---------------

# The scheduler fires every minute; actual sync frequency is controlled by
# "Sync Frequency Minutes" in Seal API Settings (default 15). The function
# checks elapsed time since the last successful sync and exits early if the
# configured interval has not yet passed.
#
# scheduled_sync_all_devices follows the same pattern: it only runs a
# full-fleet sync (all devices with an IMEI) when "Full Fleet Sync Enabled"
# is checked in Seal API Settings, gated by its own
# "Full Fleet Sync Frequency Minutes" interval (default 10).
scheduler_events = {
	"cron": {
		"* * * * *": [
			"tnt_seal_management.tnt_seal_management.api.seal_sync.scheduled_sync_active_journeys",
			"tnt_seal_management.tnt_seal_management.api.seal_sync.scheduled_sync_all_devices",
		],
		# Pulls a trailing 30-minute window (see sync_alert_data), so every
		# 15 minutes overlaps the previous run; the dedupe key absorbs it.
		# Uffizio geofences change rarely; refresh the staging copy daily at 03:00.
		"0 3 * * *": [
			"tnt_seal_management.tnt_seal_management.api.geofence_sync.scheduled_sync_geofences",
		],
		# Seat-fee changes wait for the customer's paid-through date, then apply.
		"30 0 * * *": [
			"tnt_seal_management.tnt_seal_management.api.seal_lease_billing.apply_due_seat_fee_changes",
		],
		"*/15 * * * *": [
			"tnt_seal_management.tnt_seal_management.api.seal_sync.scheduled_sync_alert_data",
		],
	}
}

# Testing
# -------

# before_tests = "tnt_seal_management.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "tnt_seal_management.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "tnt_seal_management.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "tnt_seal_management.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
before_request = ["tnt_seal_management.print_link_titles.apply"]
# after_request = ["tnt_seal_management.utils.after_request"]

# Job Events
# ----------
before_job = ["tnt_seal_management.print_link_titles.apply"]
# after_job = ["tnt_seal_management.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"tnt_seal_management.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
