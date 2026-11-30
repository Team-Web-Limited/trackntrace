from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from tnt_seal_management.tnt_seal_management.api import completed_journeys as api

NOTIFY = "tnt_seal_management.tnt_seal_management.api.customer_sales_orders.notify_customer_sales_order_ready"
FEE = {"item": "x", "label": "Seat fee", "seal_count": 1, "rate": 5000, "amount": 5000, "currency": "KES", "billing_interval": "Monthly"}


class TestPickedJourneys(FrappeTestCase):
	def setUp(self):
		for code in api._sales_order_items("RECTS"):
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
						"stock_uom": "Nos",
						"is_stock_item": 0,
					}
				).insert(ignore_mandatory=True)
		self.customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"_Test Pick {frappe.generate_hash(length=8)}",
				"customer_type": "Company",
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			}
		).insert(ignore_mandatory=True).name

	def journey(self, amount):
		doc = frappe.get_doc(
			{
				"doctype": "Seal Journey",
				"name": f"_TEST-SJ-{frappe.generate_hash(length=8)}",
				"customer": self.customer,
				"system": "RECTs",
				"journey_status": "Completed",
				"billing_status": "Pending Billing",
				"completion_date_time": now_datetime(),
				"seal_count": 1,
				"first_period_amount": amount,
				"total_charge": amount,
				"currency": "KES",
			}
		)
		doc.db_insert()
		return doc.name

	def generate(self, **kwargs):
		# Neither commit (so the test rolls back) nor email the customer.
		with (
			patch.object(frappe.db, "commit"),
			patch(NOTIFY),
			patch.object(api, "_get_recurring_fees_by_customer", return_value={self.customer: [FEE]}),
		):
			return api.generate_sales_order(self.customer, system="RECTS", **kwargs)

	def order_ref(self, journey):
		return frappe.db.get_value("Seal Journey", journey, "sales_order_reference")

	def test_only_ticked_journeys_are_billed_without_recurring_fees(self):
		a, b, c = self.journey(100), self.journey(200), self.journey(400)

		so = frappe.get_doc("Sales Order", self.generate(journey_names=frappe.as_json([a, c])))

		self.assertEqual(so.total, 500)
		self.assertEqual((self.order_ref(a), self.order_ref(c)), (so.name, so.name))
		self.assertFalse(self.order_ref(b))

		# The rest stay billable, and a billed one is refused rather than billed twice.
		self.assertRaises(frappe.ValidationError, self.generate, journey_names=frappe.as_json([a, b]))
		self.assertFalse(self.order_ref(b))

	def test_empty_selection_bills_nothing(self):
		a = self.journey(100)
		self.assertRaises(frappe.ValidationError, self.generate, journey_names="[]")
		self.assertFalse(self.order_ref(a))

	def test_billing_the_whole_period_still_includes_recurring_fees(self):
		self.journey(100)
		so = frappe.get_doc("Sales Order", self.generate())
		self.assertEqual(so.total, 5100)
