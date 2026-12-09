"""Adds IMEI Number and Container Number columns to Sales Invoice Vehicle; they
are filled from the Sales Order's Installation Location rows on save."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
	if not frappe.db.exists("DocType", "Sales Invoice Vehicle"):
		return
	create_custom_fields(
		{
			"Sales Invoice Vehicle": [
				{
					"fieldname": "custom_imei_number",
					"fieldtype": "Data",
					"label": "IMEI Number",
					"insert_after": "vehicle",
					"in_list_view": 1,
				},
				{
					"fieldname": "custom_container_number",
					"fieldtype": "Data",
					"label": "Container Number",
					"insert_after": "custom_imei_number",
					"in_list_view": 1,
				},
			]
		}
	)
