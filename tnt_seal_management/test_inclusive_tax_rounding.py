import frappe
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import flt

COMPANY = "Track and Trace Ltd"
ITEM_A = "_Test Rounding Lock"
ITEM_B = "_Test Rounding Subscription"
# Production works to 2 decimals; the cent only shows up at that precision.
as_production = change_settings("System Settings", {"currency_precision": "2", "float_precision": "2"})


class TestInclusiveTaxRounding(FrappeTestCase):
	def setUp(self):
		for code in (ITEM_A, ITEM_B):
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
						"stock_uom": "Nos",
						"is_stock_item": 0,
					}
				).insert()

	def make_invoice(self, rates, currency="USD", conversion_rate=133, included=1, is_return=0):
		abbr, cost_center = frappe.db.get_value("Company", COMPANY, ["abbr", "cost_center"])
		debtors = "1100-4-2 - Debtors (USD)" if currency == "USD" else "1100-4-1 - Debtors"
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"_Test Rounding {frappe.generate_hash(length=8)}",
				"customer_type": "Company",
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			}
		).insert(ignore_mandatory=True)
		doc = frappe.new_doc("Sales Invoice")
		doc.update(
			{
				"company": COMPANY,
				"customer": customer.name,
				"currency": currency,
				"conversion_rate": conversion_rate,
				"debit_to": f"{debtors} - {abbr}",
				"cost_center": cost_center,
				"department": frappe.db.get_value("Department", {"company": COMPANY, "is_group": 0}),
				"prepared_by_user": "Administrator",
				"is_return": is_return,
				"ignore_pricing_rule": 1,
			}
		)
		for code, rate in zip((ITEM_A, ITEM_B), rates):
			doc.append(
				"items",
				{
					"item_code": code,
					"qty": -1 if is_return else 1,
					"rate": rate,
					"income_account": frappe.db.get_value(
						"Account", {"company": COMPANY, "root_type": "Income", "is_group": 0}
					),
					"cost_center": cost_center,
				},
			)
		doc.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": f"2100-3-1 - VAT - {abbr}",
				"description": "VAT",
				"rate": 16,
				"included_in_print_rate": included,
				"cost_center": cost_center,
			},
		)
		doc.insert()
		return doc

	def assert_posts_balanced(self, doc):
		doc.submit()
		entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": doc.name, "is_cancelled": 0},
			fields=["debit", "credit"],
		)
		self.assertTrue(entries)
		self.assertEqual(flt(sum(e.debit for e in entries) - sum(e.credit for e in entries), 2), 0)

	def assert_adds_up(self, doc):
		self.assertEqual(flt(doc.net_total + doc.total_taxes_and_charges, 2), doc.grand_total)
		self.assertEqual(flt(sum(i.net_amount for i in doc.items), 2), doc.net_total)
		self.assertEqual(flt(sum(i.base_net_amount for i in doc.items), 2), doc.base_net_total)

	@as_production
	def test_cent_short_goes_into_net_and_invoice_submits(self):
		# The Mobilis invoice: 350 + 20 including VAT, at 133.
		doc = self.make_invoice([350, 20])
		self.assertEqual(doc.grand_total, 370)
		self.assertEqual(doc.total_taxes_and_charges, 51.03)
		self.assertEqual(doc.net_total, 318.97)
		self.assertEqual([i.amount for i in doc.items], [350, 20])
		self.assert_adds_up(doc)

		# Saving again must not add the cent twice.
		doc.save()
		self.assertEqual(doc.net_total, 318.97)
		self.assert_posts_balanced(doc)

		doc.reload()
		self.assertEqual((doc.net_total, doc.grand_total), (318.97, 370))
		self.assert_adds_up(doc)

	@as_production
	def test_fractional_exchange_rate(self):
		doc = self.make_invoice([350, 20], conversion_rate=129.4567)
		self.assertEqual(doc.grand_total, 370)
		self.assertEqual(doc.net_total, 318.97)
		self.assert_posts_balanced(doc)

	@as_production
	def test_credit_note(self):
		doc = self.make_invoice([350, 20], is_return=1)
		self.assertEqual(doc.grand_total, -370)
		self.assert_adds_up(doc)
		self.assert_posts_balanced(doc)

	@as_production
	def test_company_currency_invoice_is_left_alone(self):
		# Same cent, but KES 0.01 posts through ERPNext's own round off.
		doc = self.make_invoice([350, 20], currency="KES", conversion_rate=1)
		self.assertEqual(doc.net_total, 318.96)
		self.assert_posts_balanced(doc)

	@as_production
	def test_vat_exclusive_invoice_is_left_alone(self):
		doc = self.make_invoice([350, 20], included=0)
		self.assertEqual(doc.net_total, 370)
		self.assertEqual(doc.grand_total, 429.2)
		self.assert_posts_balanced(doc)
