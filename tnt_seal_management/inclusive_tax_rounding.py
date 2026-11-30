"""Let a foreign-currency Sales Invoice with VAT-inclusive prices submit.

With tax included in the price, ERPNext keeps the typed total while rounding net
and VAT separately, so they can add up to a cent less or more than the total
(370.00 = 318.96 net + 51.03 VAT + 0.01). In the company currency the cent is
within the ledger's tolerance; at an exchange rate of 133 it is KES 1.33, and
submit fails with "Debit and Credit not equal".

Here the cent goes into the net amount of the last line. The total and the VAT
stay as they are, and invoices that would post anyway are not touched.
"""

from frappe.utils import flt

# General Ledger's tolerance for a Sales Invoice, in company currency.
LEDGER_ALLOWANCE = 0.5


def absorb_rounding_gap(doc, method=None):
	"""Sales Invoice validate: runs after ERPNext has calculated the totals."""
	if not any(tax.included_in_print_rate for tax in doc.get("taxes")):
		return

	precision = doc.precision("net_total")
	base_precision = doc.precision("base_net_total")
	gap = flt(doc.grand_total - doc.net_total - doc.total_taxes_and_charges, precision)
	base_gap = flt(
		doc.base_grand_total - doc.base_net_total - doc.base_total_taxes_and_charges, base_precision
	)

	# 5 units of the last decimal is the most ERPNext itself treats as rounding.
	if not gap or abs(gap) > 5.0 / 10**precision or abs(base_gap) <= LEDGER_ALLOWANCE:
		return

	item = next((row for row in reversed(doc.items) if row.net_amount), None)
	if not item:
		return

	item.net_amount = flt(item.net_amount + gap, item.precision("net_amount"))
	item.base_net_amount = flt(item.base_net_amount + base_gap, item.precision("base_net_amount"))
	if item.qty:
		item.net_rate = flt(item.net_amount / item.qty, item.precision("net_rate"))
		item.base_net_rate = flt(item.base_net_amount / item.qty, item.precision("base_net_rate"))

	doc.net_total = flt(doc.net_total + gap, precision)
	doc.base_net_total = flt(doc.base_net_total + base_gap, base_precision)

	# The running total on the last tax row now reaches the invoice total.
	doc.taxes[-1].total = doc.grand_total
	doc.taxes[-1].base_total = doc.base_grand_total
