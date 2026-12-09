"""Adds an optional Container Number column to the Sales Order's Installation
Location table, beside the vehicle and IMEI, so it prints on the Sales Order."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
	if not frappe.db.exists("DocType", "Installation Location"):
		return
	create_custom_fields(
		{
			"Installation Location": [
				{
					"fieldname": "custom_container_number",
					"fieldtype": "Data",
					"label": "Container Number",
					"insert_after": "custom_imei_number",
					"in_list_view": 1,
				}
			]
		}
	)
