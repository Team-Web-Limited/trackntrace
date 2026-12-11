import frappe

# The warehouse the RECTs team already opened for recalled seals.
EXISTING = "MOBICOM Recall -Ogera - TD"


def execute():
	"""Add the "Recall" Warehouse Type, which lists a warehouse on the RECTs
	Warehouses page, and set it on the existing recall warehouse."""
	if not frappe.db.exists("Warehouse Type", "Recall"):
		frappe.get_doc({"doctype": "Warehouse Type", "name": "Recall"}).insert(ignore_permissions=True)
	if frappe.db.exists("Warehouse", EXISTING):
		frappe.db.set_value("Warehouse", EXISTING, "warehouse_type", "Recall")
