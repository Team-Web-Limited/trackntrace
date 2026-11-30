import frappe

from tnt_seal_management.tnt_seal_management.doctype.seal_billing_rate.seal_billing_rate import (
	_same_terms,
	latest_local_rate,
)


def execute():
	"""International rates now follow Local unless "Set Separately from Local" is
	ticked. Tick it on the existing ones that differ from Local and were saved
	again after they were created, so nothing someone entered is overwritten.
	Ones still as first copied are left following. No prices change here."""
	frappe.reload_doc("tnt_seal_management", "doctype", "seal_billing_rate")
	for rule in frappe.get_all(
		"Seal Billing Rate", filters={"journey_type": "Import/Export"}, fields=["*"]
	):
		local = latest_local_rate(rule.billing_rule_name, "Approved") or latest_local_rate(rule.billing_rule_name)
		if local and _same_terms(rule, local):
			continue
		if (rule.modified - rule.creation).total_seconds() > 60:
			frappe.db.set_value("Seal Billing Rate", rule.name, "own_terms", 1, update_modified=False)
