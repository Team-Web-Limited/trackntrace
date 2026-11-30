# Copyright (c) 2026, teamweb and Contributors
# See license.txt

import frappe
from frappe.tests.utils import FrappeTestCase

from tnt_seal_management.tnt_seal_management.doctype.seal_billing_rate.seal_billing_rate import (
	approve_seal_billing_rate,
)



class IntegrationTestSealBillingRate(FrappeTestCase):
	def setUp(self):
		self.rule_name = f"_Test Follow {frappe.generate_hash(length=8)} BR"
		self.local = self.make("Local", 100)
		self.international = self.make("Import/Export", 100)

	def make(self, journey_type, amount):
		return frappe.get_doc({
			"doctype": "Seal Billing Rate", "billing_rule_name": self.rule_name,
			"billing_type": "Subscription", "journey_type": journey_type,
			"rate_type": "Non-Flat Rate", "computation_method": "Simple",
			"billing_period_type": "Custom", "currency": "KES", "active": 1,
			"first_period_days": 1, "first_period_amount": amount,
		}).insert(ignore_permissions=True)

	def edit(self, doc, amount):
		doc.reload()
		doc.first_period_amount = amount
		doc.save(ignore_permissions=True)

	def approve(self, doc):
		approve_seal_billing_rate(doc.name)
		doc.reload()
		self.international.reload()

	def test_international_follows_every_local_edit(self):
		self.approve(self.local)
		for amount in (200, 300):
			self.edit(self.local, amount)
			self.international.reload()
			self.assertNotEqual(self.international.first_period_amount, amount)  # not before approval
			self.approve(self.local)
			self.assertEqual(self.international.first_period_amount, amount)
			self.assertEqual(self.international.approval_status, "Approved")
			self.assertFalse(self.international.own_terms)

	def test_new_local_rule_is_followed(self):
		self.approve(self.local)
		replacement = self.make("Local", 250)
		self.approve(replacement)
		self.assertEqual(self.international.first_period_amount, 250)

	def test_own_international_terms_are_kept_until_set_back(self):
		self.approve(self.local)
		self.edit(self.international, 500)
		self.assertTrue(self.international.own_terms)
		self.edit(self.local, 200)
		self.approve(self.local)
		self.assertEqual(self.international.first_period_amount, 500)

		self.edit(self.international, 200)
		self.assertFalse(self.international.own_terms)
		self.edit(self.local, 300)
		self.approve(self.local)
		self.assertEqual(self.international.first_period_amount, 300)
