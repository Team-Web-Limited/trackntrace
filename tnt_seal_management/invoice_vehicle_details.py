# Sales Invoice Vehicle carries the IMEI and container number of each vehicle,
# copied from the matching row of the Sales Order's Installation Location table
# (matched on registration number) when the invoice is saved.

import frappe


def fill_vehicle_details(doc, method=None):
	rows = [r for r in doc.get("sales_invoice_vehicle") or [] if r.get("vehicle")]
	if not rows:
		return

	orders = list(
		dict.fromkeys(
			[r.get("sales_order") for r in rows if r.get("sales_order")]
			+ [i.get("sales_order") for i in doc.get("items") or [] if i.get("sales_order")]
		)
	)
	if not orders:
		return

	details = {}
	for loc in frappe.get_all(
		"Installation Location",
		filters={"parenttype": "Sales Order", "parent": ["in", orders]},
		fields=["parent", "vehicle_registration_no", "custom_imei_number", "custom_container_number"],
		order_by="idx asc",
	):
		if loc.vehicle_registration_no:
			details.setdefault((loc.parent, loc.vehicle_registration_no.rstrip().casefold()), loc)

	for row in rows:
		key = row.vehicle.rstrip().casefold()
		sources = [row.sales_order] if row.get("sales_order") else orders
		loc = next((details[(so, key)] for so in sources if (so, key) in details), None)
		if not loc:
			continue
		# Never overwrite what the user typed.
		if not row.get("custom_imei_number") and loc.custom_imei_number:
			row.custom_imei_number = loc.custom_imei_number
		if not row.get("custom_container_number") and loc.custom_container_number:
			row.custom_container_number = loc.custom_container_number
