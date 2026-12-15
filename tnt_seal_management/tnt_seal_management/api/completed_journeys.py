# Copyright (c) 2026, teamweb and contributors
# For license information, please see license.txt
"""
Completed Journeys — per-customer consolidated billing view.

Replaces the old "Completed Journeys Report" script report with a single
whitelisted method that returns journeys already grouped by customer, each
group carrying its own Normal/Extra/VAT/Total Payable billing summary
(first_period_amount / extra_day_amount / total_charge are already computed
per journey by Seal Journey's billing logic — see billing.py).
"""

import math

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from tnt_seal_management.tnt_seal_management.api.seal_lease_billing import (
	LEASE_ITEM,
	OWNERSHIP_ITEM,
	_interval_label,
	customer_has_seat_subscription,
)
from tnt_seal_management.tnt_seal_management.api.current_customers import (
	TAX_CATEGORY_NORMAL,
	TAX_CATEGORY_EXEMPT,
	TAX_CATEGORY_ZERO_RATED,
)
from tnt_seal_management.tnt_seal_management.api.sales_persons import add_journey_people, sales_person_for_user
from tnt_seal_management.tnt_seal_management.billing import resolve_customer_billing

VAT_RATE = 0.16

# Sales Order's "cost_center" field is relabeled "Business Line" (Property
# Setter) and set from the customer's billing type (Set Billing modal, Set
# Billing > Billing Type): Leasing customers are New Business, Subscription
# customers are Renewal Business — both PCB-specific Cost Centers under
# Track and Trace Ltd.
BUSINESS_LINE_LEASING = "New Business - PCB - TD"
BUSINESS_LINE_SUBSCRIPTION = "Renewal Business - PCB - TD"

# RECTs billing belongs to the ECTS company: orders are created under it with its
# own cost center and VAT account, so nobody has to switch the company by hand.
RECTS_COMPANY = "Track and Trace ECTS"
RECTS_COST_CENTER = "Main - TNT ECTS"
RECTS_TAX_TEMPLATE = "Kenya Tax - TNT ECTS"

# Sales Order line items for a generated order likewise follow the
# customer's billing_type: Leasing customers bill on PCB-LEASING (their
# per-journey day-tiered charge) / PCB-LEASING-EXTRADAYS (the extra-day
# portion of that same charge); Subscription customers bill everything —
# normal/extra billing plus recurring fees — on PCB SUBSCRIPTIONS.
ITEM_LEASING = "PCB-LEASING"
ITEM_LEASING_EXTRA_DAYS = "PCB-LEASING-EXTRADAYS"
ITEM_SUBSCRIPTION = "PCB SUBSCRIPTIONS"

# RECTs bills on its own item codes so its revenue is kept apart from PCB's.
RECTS_ITEM_LEASING = "RECTs-LEASING"
RECTS_ITEM_LEASING_EXTRA_DAYS = "RECTs-LEASING-EXTRADAYS"
RECTS_ITEM_SUBSCRIPTION = "RECTs SUBSCRIPTIONS"


def _sales_order_items(system):
	"""(leasing, leasing extra days, subscription) item codes for a Sales
	Order raised for ``system`` — RECTs has its own set, everything else PCB's."""
	if system == "RECTS":
		return RECTS_ITEM_LEASING, RECTS_ITEM_LEASING_EXTRA_DAYS, RECTS_ITEM_SUBSCRIPTION
	return ITEM_LEASING, ITEM_LEASING_EXTRA_DAYS, ITEM_SUBSCRIPTION


def _get_customer_billing_type(customer, journeys=None):
	"""billing_type ("Leasing"/"Subscription") the Sales Order for ``journeys``
	should be raised under — it picks the order's item codes and its Cost
	Center (see _get_business_line / generate_sales_order).

	Read from the rules the journeys were *actually* billed on
	(Seal Journey.billing_rule), not by re-resolving the customer's current
	setting — the same reasoning as the currency snapshot in
	generate_sales_order: changing a customer's billing later must not
	retroactively relabel a Sales Order for journeys already billed under the
	old terms. It matters more now that rates are split by journey type, since
	a customer's Local and Import/Export rate sets are separate rules and may
	not even share a billing_type — so this is a property of the journeys being
	billed, not of the customer alone.

	Falls back to the customer's currently resolved rule when no journey
	carries one, which is how a Sales Order covering only recurring fees (no
	journeys) still gets its items and Cost Center. Returns None when nothing
	resolves.
	"""
	rule_names = {j.get("billing_rule") for j in (journeys or []) if j.get("billing_rule")}

	if not rule_names:
		fallback = resolve_customer_billing(customer).get("billing_rule")
		if not fallback:
			return None
		rule_names = {fallback}

	billing_types = {
		bt
		for bt in frappe.get_all(
			"Seal Billing Rate",
			filters={"name": ["in", list(rule_names)]},
			pluck="billing_type",
		)
		if bt
	}

	if not billing_types:
		return None

	if len(billing_types) > 1:
		# One Sales Order carries a single Cost Center and one pair of item
		# codes (PCB-LEASING/... vs PCB SUBSCRIPTIONS), so a mix would label
		# half the lines wrongly. Refuse rather than silently pick one —
		# mirrors the mixed_currency guard in generate_sales_order.
		frappe.throw(
			_(
				"These journeys were billed under more than one billing type ({0}) — a "
				"customer's Local and Import/Export rates can differ. Bill them in "
				"separate Sales Orders per billing type instead of combining them."
			).format(", ".join(sorted(billing_types)))
		)

	return billing_types.pop()


def _get_business_line(billing_type):
	"""Cost Center ("Business Line") for a generated Sales Order, from the
	customer's billing_type. Returns None when unresolved (leaves the field
	for the user to fill in, same as Department/Project)."""
	if billing_type == "Leasing":
		return BUSINESS_LINE_LEASING
	if billing_type == "Subscription":
		return BUSINESS_LINE_SUBSCRIPTION
	return None

# Tax Exempt and Zero Rated customers both owe no VAT on their total payable —
# they differ for statutory reporting, not for this calculation.
_ZERO_VAT_CATEGORIES = frozenset({TAX_CATEGORY_EXEMPT, TAX_CATEGORY_ZERO_RATED})


def _get_customer_tax_categories(customer_names):
	"""Return {customer: tax_category}, defaulting to Normal Tax when unset."""
	if not customer_names:
		return {}
	rows = frappe.get_all(
		"Customer",
		filters={"name": ["in", list(customer_names)]},
		fields=["name", "custom_tax_category"],
	)
	return {r.name: r.custom_tax_category or TAX_CATEGORY_NORMAL for r in rows}


def _vat_rate_for_category(tax_category):
	return 0.0 if tax_category in _ZERO_VAT_CATEGORIES else VAT_RATE


def _apply_rects_sales_order_taxes(so, tax_category):
	"""VAT rows for a RECTs order, on the ECTS company's VAT account (read from
	its Kenya Tax template): 16% for normal customers, 0% for Tax Exempt / Zero
	Rated. Added on top of the amount, as the billing screen shows it."""
	template = frappe.get_doc("Sales Taxes and Charges Template", RECTS_TAX_TEMPLATE) if frappe.db.exists(
		"Sales Taxes and Charges Template", RECTS_TAX_TEMPLATE
	) else None
	if not template or not template.taxes:
		# No ECTS template to copy the VAT account from: keep the generic behaviour.
		_apply_sales_order_taxes(so, tax_category)
		return

	zero = tax_category in _ZERO_VAT_CATEGORIES
	for row in template.taxes:
		so.append("taxes", {
			"charge_type": row.charge_type,
			"account_head": row.account_head,
			"description": row.description or "VAT",
			"rate": 0 if zero else row.rate,
			"cost_center": row.cost_center or RECTS_COST_CENTER,
			"included_in_print_rate": 0,
		})


def _apply_sales_order_taxes(so, tax_category):
	"""Copy the matching Sales Taxes and Charges Template's rows onto ``so``
	so the VAT already shown to Finance in the Completed Journeys review
	(_billing_summary's vat/total_payable, driven by the same tax_category)
	actually lands on the generated document instead of only being a display
	total. Picks the company's Standard (16%) or Zero Rate (0%) VAT template
	depending on whether ``tax_category`` is one of the zero-VAT categories —
	mirrors _vat_rate_for_category's own grouping."""
	name_fragment = "VAT Zero Rate" if tax_category in _ZERO_VAT_CATEGORIES else "VAT Standard"
	template_name = frappe.db.get_value(
		"Sales Taxes and Charges Template",
		{"company": so.company, "name": ["like", f"{name_fragment}%"]},
		"name",
	)
	if not template_name:
		return

	template = frappe.get_doc("Sales Taxes and Charges Template", template_name)
	so.taxes_and_charges = template_name
	for row in template.taxes:
		so.append("taxes", {
			"charge_type": row.charge_type,
			"account_head": row.account_head,
			"description": row.description,
			"rate": row.rate,
			"cost_center": row.cost_center,
			# Sales Taxes and Charges Row defaults this checkbox to checked, so
			# leaving it unset would silently flip an exclusive-tax template
			# into "rate already includes VAT" and back the tax out of the
			# item amount instead of adding it on top.
			"included_in_print_rate": row.included_in_print_rate,
		})

# Human labels for the recurring subscription line items (Scenarios 4-6).
_RECURRING_ITEM_LABELS = {
	LEASE_ITEM: _("Recurring Lease Fee (leased seals)"),
	OWNERSHIP_ITEM: _("Subscription Fee (owned seals)"),
}

_ALLOWED_ROLES = frozenset({
	"System Manager", "Finance PCB", "Accounts Manager", "Accounts User", "Account Manager",
})

_FIELDS = [
	"name", "customer", "container_number", "vehicle_plate_number", "salesperson", "assigned_technician",
	"origin", "destination", "tagging_date_time", "arrival_date_time",
	"untagging_completed_date_time", "completion_date_time",
	"assigned_seal", "file_number", "days_taken", "days_taken_display",
	"contact_person_name", "departure_card_number", "retrieval_card_number",
	"total_charge", "first_period_amount", "extra_day_amount", "seal_count",
	"extra_billing_amount", "extra_billing_seal_count",
	"extra_billing_first_period_amount", "extra_billing_extra_days",
	"extra_billing_extra_day_amount",
	"sales_order_reference", "billing_status", "extra_days", "extra_hours", "currency",
	"billable_days",
	# The rule each journey was actually billed on, and which rate set it came
	# from — a customer's Local and Import/Export rates are separate rules, so
	# the Sales Order's billing type has to be read off the journeys rather
	# than off the customer (see _get_customer_billing_type).
	"billing_rule", "journey_type",
	# How the seal was unlocked at arrival — drives the Un-tagging Date, see
	# _effective_untagging_date.
	"seal_unlock_method",
]


@frappe.whitelist()
def get_completed_journeys(from_date=None, to_date=None, customer=None, page=1, page_length=50, system=None, billing=None, search=None, billing_type=None):
	"""Return Completed journeys grouped by customer (only customers with a
	completed journey in the period), each with a billing summary.
	Shape: {"customers": [...], "grand_total": {...} | None}.

	When more than one customer matches, the journeys themselves come back as a
	single newest-first list paged server-side (``rows`` — each journey tagged
	with its ``customer`` — plus ``total_journeys``, ``page`` and
	``page_length``) while the per-customer summaries still cover every matching
	journey. A single customer keeps the full detail card, journeys included,
	since billing it needs the complete set."""
	_require_billing_permission()

	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or 50, 1), 200)

	journeys = _fetch_journeys(from_date, to_date, customer, system, billing, search, billing_type)
	result = _build_customer_groups(journeys, customer, system)

	# The page lists customers with at least one completed journey in the period;
	# ones that only carry a recurring subscription fee are left out (that fee is
	# still picked up when a Sales Order is generated for the customer).
	customers = [c for c in result.get("customers") or [] if c["journey_count"]]
	result["customers"] = customers
	result["grand_total"] = None
	if len(customers) > 1:
		result["grand_total"] = _sum_summaries([c["summary"] for c in customers])
		result["grand_total"]["journey_count"] = sum(c["journey_count"] for c in customers)

	if len(customers) > 1:
		rows = [
			{**j, "customer": c["customer"]}
			for c in customers
			for j in c.get("journeys") or []
		]
		rows.sort(key=lambda j: str(j.get("completion_date_time") or ""), reverse=True)
		start = (page - 1) * page_length
		result["rows"] = rows[start : start + page_length]
		result["total_journeys"] = len(rows)
		result["page"] = page
		result["page_length"] = page_length
		for c in customers:
			c["journeys"] = []
	return result


def _valid_filter_customers(from_date=None, to_date=None, include_recurring=True, system=None):
	"""Customers with a completed journey in the period (and, unless
	``include_recurring`` is off, those with only recurring fees)."""
	to_datetime = f"{to_date} 23:59:59" if to_date else None

	conditions = ["journey_status = 'Completed'"]
	values = []
	if system:
		conditions.append("ifnull(system, 'PCB') = 'RECTs'" if system == "RECTS" else "ifnull(system, 'PCB') != 'RECTs'")

	if from_date and to_datetime:
		conditions.append("completion_date_time between %s and %s")
		values.extend([from_date, to_datetime])
	elif from_date:
		conditions.append("completion_date_time >= %s")
		values.append(from_date)
	elif to_datetime:
		conditions.append("completion_date_time <= %s")
		values.append(to_datetime)

	journey_customers = frappe.db.sql(f"""
		select distinct customer from `tabSeal Journey`
		where {" and ".join(conditions)}
	""", tuple(values), as_dict=True)

	valid_customers = {r.customer for r in journey_customers if r.customer}
	if include_recurring:
		valid_customers.update(_get_recurring_fees_by_customer(None, system).keys())
	return valid_customers


@frappe.whitelist()
def get_filter_customers(from_date=None, to_date=None, system=None):
	"""Customers with a completed journey in the period, for the page's searchable
	Customer dropdown (the "All" option is added client-side)."""
	_require_billing_permission()
	return sorted(_valid_filter_customers(from_date or None, to_date or None, include_recurring=False, system=system))


@frappe.whitelist()
def get_customer_journey_dates(customer, system=None):
	"""Dates of a customer's first and last completed journeys, billed or not."""
	_require_billing_permission()
	filters = {"journey_status": "Completed", "customer": customer, "completion_date_time": ["is", "set"]}
	if system:
		filters["system"] = ["=", "RECTs"] if system == "RECTS" else ["!=", "RECTs"]
	row = frappe.get_all(
		"Seal Journey",
		filters=filters,
		fields=["min(completion_date_time) as first", "max(completion_date_time) as last"],
	)[0]
	return {
		"from_date": str(getdate(row.first)) if row.first else None,
		"to_date": str(getdate(row.last)) if row.last else None,
	}


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_valid_customers_for_filter(doctype, txt, searchfield, start, page_len, filters):
	valid_customers = _valid_filter_customers(filters.get("from_date"), filters.get("to_date"), system=filters.get("system"))

	if not valid_customers:
		return []

	return frappe.db.sql(f"""
		select name from `tabCustomer`
		where name in %s and name like %s
		order by name asc
		limit %s, %s
	""", (tuple(valid_customers), f"%{txt}%", cint(start), cint(page_len)))


def _require_billing_permission():
	if not set(frappe.get_roles(frappe.session.user)) & _ALLOWED_ROLES:
		frappe.throw(_("Not permitted to view completed journey billing data."), frappe.PermissionError)


@frappe.whitelist()
def is_journey_sales_order(sales_order):
	"""True if any Seal Journey was billed onto ``sales_order`` — i.e. it came
	out of generate_sales_order rather than being an unrelated ERPNext order.
	Drives whether the desk Sales Order form shows the customer-response pill
	(see public/js/sales_order.js). Kept separate from the item-code check the
	client does first, because a journey-generated order falls back to generic
	items (SJ-Subscription / Extra Days) when the customer's billing rule
	doesn't resolve — those orders are still journey orders."""
	if not sales_order:
		return False
	if not frappe.has_permission("Sales Order", "read", doc=sales_order):
		frappe.throw(_("Not permitted to read this Sales Order."), frappe.PermissionError)
	# Seal Journey read permission is intentionally not required — this leaks
	# only a boolean about an order the caller can already read.
	return bool(
		frappe.db.exists("Seal Journey", {"sales_order_reference": sales_order})
	)


def _effective_untagging_date(journey):
	"""Only a physical unlock goes through the untagging cycle, which is what
	stamps untagging_completed_date_time. Every other unlock option (Remote,
	Remote - Seal Retained, Ended - No Collection) unlocks at the moment arrival
	is confirmed, so that moment is the Un-tagging Date."""
	if journey.get("untagging_completed_date_time"):
		return journey["untagging_completed_date_time"]
	if journey.get("seal_unlock_method") not in (None, "", "Physical"):
		return journey.get("arrival_date_time")
	return None


def _fetch_journeys(from_date, to_date, customer, system=None, billing=None, search=None, billing_type=None):
	conditions = {"journey_status": "Completed"}
	# Leasing / Subscription: by the rule each journey was billed on, as the Sales Order does.
	if billing_type in ("Leasing", "Subscription"):
		rules = frappe.get_all("Seal Billing Rate", filters={"billing_type": billing_type}, pluck="name")
		if not rules:
			return []
		conditions["billing_rule"] = ["in", rules]
	# "Billed" = already on a Sales Order; "Unbilled" = not yet on one. Anything else = both.
	if billing == "Billed":
		conditions["sales_order_reference"] = ["is", "set"]
	elif billing == "Unbilled":
		conditions["sales_order_reference"] = ["is", "not set"]
	if system:
		# The PCB list leaves out RECTs journeys, and RECTs lists only its own.
		conditions["system"] = ["=", "RECTs"] if system == "RECTS" else ["!=", "RECTs"]
	if customer:
		# Partial match: "kenya" finds every customer with kenya in its name.
		conditions["customer"] = ["like", f"%{customer.strip()}%"]

	to_datetime = f"{to_date} 23:59:59" if to_date else None
	if from_date and to_datetime:
		conditions["completion_date_time"] = ["between", [from_date, to_datetime]]
	elif from_date:
		conditions["completion_date_time"] = [">=", from_date]
	elif to_datetime:
		conditions["completion_date_time"] = ["<=", to_datetime]

	journeys = frappe.get_all(
		"Seal Journey",
		filters=conditions,
		fields=_FIELDS,
		order_by="customer asc, completion_date_time asc",
	)
	if not journeys:
		return []

	add_journey_people(journeys)
	seals_by_journey = _get_seals_by_journey([j["name"] for j in journeys])
	for j in journeys:
		# Container falls back to the vehicle plate when no container is recorded.
		j["container_number"] = j.get("container_number") or j.get("vehicle_plate_number")
		# Prefer the concatenated list of journey seals; fall back to the primary seal.
		j["seal_number"] = seals_by_journey.get(j["name"]) or j.get("assigned_seal")
		j["untagging_completed_date_time"] = _effective_untagging_date(j)

	# Free-text search over what the table shows; every word must match somewhere.
	words = (search or "").lower().split()
	if words:
		keys = (
			"name", "customer", "container_number", "vehicle_plate_number", "origin", "destination", "seal_number", "file_number",
			"contact_person_name", "sales_person_name", "tagging_operator_name", "sales_order_reference",
			"departure_card_number", "retrieval_card_number",
		)
		journeys = [
			j for j in journeys
			if all(w in " ".join(str(j.get(k) or "") for k in keys).lower() for w in words)
		]

	return journeys


def _journey_salesperson_users(journeys):
	return list(dict.fromkeys(j.get("salesperson") for j in journeys if j.get("salesperson")))


def _sales_person_label(journeys):
	"""The salesperson(s) captured on the Tagging Bookings behind these journeys,
	as full names — one name, or a comma-separated list when the journeys span
	more than one."""
	names = [
		frappe.db.get_value("User", user, "full_name") or user for user in _journey_salesperson_users(journeys)
	]
	return ", ".join(names)[:140] or None


def _append_sales_team(so, journeys):
	"""Put the booking's salesperson(s) on the Sales Order's Sales Team. The Sales
	Order's Sales Person field is filled from that table by a Server Script
	(Fetch Sales person from Sales Team Child Table), so this is what makes the
	name appear. A user with no enabled Sales Person record is left out of the
	table (ERPNext refuses a disabled one). Shares add up to exactly 100: the
	last row takes the rounding remainder (3 people = 33.33 / 33.33 / 33.34)."""
	people = list(dict.fromkeys(filter(None, (sales_person_for_user(u) for u in _journey_salesperson_users(journeys)))))
	share = flt(100 / len(people), 2) if people else 0
	for i, person in enumerate(people):
		pct = flt(100 - share * (len(people) - 1), 2) if i == len(people) - 1 else share
		so.append("sales_team", {"sales_person": person, "allocated_percentage": pct})


def _imeis_by_journey(journey_names):
	"""{seal_journey: 'IMEI1, IMEI2'} — the IMEI of each Seal Device attached to
	the journey at tagging (Seal Journey.journey_seals, carried over from the
	Journey Request's seals)."""
	if not journey_names:
		return {}
	rows = frappe.get_all(
		"Journey Request Seal",
		filters={"parenttype": "Seal Journey", "parentfield": "journey_seals", "parent": ["in", journey_names]},
		fields=["parent", "seal_device"],
		order_by="idx asc",
	)
	device_imei = {
		d.name: d.imei_number
		for d in frappe.get_all(
			"Seal Device",
			filters={"name": ["in", list({r.seal_device for r in rows if r.seal_device}) or [""]]},
			fields=["name", "imei_number"],
		)
	}
	imeis = {}
	for row in rows:
		imei = device_imei.get(row.seal_device)
		if imei and imei not in imeis.setdefault(row.parent, []):
			imeis[row.parent].append(imei)
	return {parent: ", ".join(values) for parent, values in imeis.items()}


def _container_for_print(journey):
	"""The journey's container number, or None when it is only the plate number
	copied in as a display fallback (the container is optional)."""
	container = journey.get("container_number")
	return container if container and container != journey.get("vehicle_plate_number") else None


def _append_journey_vehicles(so, journeys):
	"""One Installation Location row per journey on the Sales Order: its vehicle
	and the IMEI(s) of the seal(s) attached at tagging. A Sales Order for
	recurring fees only (no journeys) keeps the single N/A row."""
	imeis = _imeis_by_journey([j["name"] for j in journeys])
	rows = [
		(j.get("vehicle_plate_number"), imeis.get(j["name"]), _container_for_print(j))
		for j in journeys
	]
	rows = [row for row in rows if row[0] or row[1]]
	for vehicle, imei, container in rows or [("N/A", None, None)]:
		so.append("custom_installation_location", {
			"contact_name": "N/A",
			"contact_mobile_no": "N/A",
			"vehicle_registration_no": vehicle,
			"vehicle_model": "N/A",
			"vehicle_make": "N/A",
			"vehicle_colour": "N/A",
			"location": "N/A",
			"custom_imei_number": imei,
			"custom_container_number": container,
		})


def _get_seals_by_journey(journey_names):
	"""Return {seal_journey_name: 'SEAL1, SEAL2'} from the journey_seals child table."""
	if not journey_names:
		return {}

	rows = frappe.get_all(
		"Journey Request Seal",
		filters={
			"parenttype": "Seal Journey",
			"parentfield": "journey_seals",
			"parent": ["in", journey_names],
		},
		fields=["parent", "seal_number"],
		order_by="idx asc",
	)

	seals_by_journey = {}
	for row in rows:
		if not row.get("seal_number"):
			continue
		seals_by_journey.setdefault(row["parent"], []).append(row["seal_number"])

	return {parent: ", ".join(seals) for parent, seals in seals_by_journey.items()}


_COMPOUND_RULE_FIELDS = ["name", "computation_method", "first_period_days", "first_period_amount"]


def _get_customer_compound_rules(customer, journeys=None):
	"""The Compound-computation rules these journeys were billed on, keyed by
	rule name — ``{}`` when none of them are Compound.

	Computation = Compound (Set Billing modal — Leasing, or a Non-Flat Rate
	Subscription) zeroes each journey's own charge at billing time
	(Seal Journey.set_billing); the real charge only exists in aggregate, so
	it's rebuilt here from the rules the journeys were actually billed on
	(Seal Journey.billing_rule) rather than by re-resolving the customer's
	current setting — same reasoning as _get_customer_billing_type.

	A customer's Local and Import/Export rate sets are separate rules with
	their own first_period_days/first_period_amount, so more than one can come
	back and each batches independently — see _compute_compound_charge.

	Journeys carrying no rule of their own (and the recurring-fees-only case,
	where there are no journeys at all) fall back to the customer's currently
	resolved rule, keyed under ``None`` to match how _compute_compound_charge
	buckets them.
	"""
	journeys = journeys or []
	rule_names = {j.get("billing_rule") for j in journeys if j.get("billing_rule")}

	rules = {}
	if rule_names:
		for row in frappe.get_all(
			"Seal Billing Rate",
			filters={"name": ["in", list(rule_names)], "computation_method": "Compound"},
			fields=_COMPOUND_RULE_FIELDS,
		):
			rules[row.name] = row

	if not rule_names or any(not j.get("billing_rule") for j in journeys):
		fallback_name = resolve_customer_billing(customer).get("billing_rule")
		if fallback_name:
			fallback = frappe.db.get_value(
				"Seal Billing Rate", fallback_name, _COMPOUND_RULE_FIELDS, as_dict=True
			)
			if fallback and fallback.computation_method == "Compound":
				rules[None] = fallback

	return rules


def _compute_compound_charge(compound_rules, group):
	"""Batch the journeys in ``group`` per rate set: for each Compound rule,
	sum the seal-days (billable_days × seal_count) of the journeys billed on
	it, divide by that rule's first_period_days, round UP to a whole period
	(any partial period bills a full one — Set Billing modal's Computation =
	Compound spec), times its first_period_amount. Rates are per seal, so a
	5-seal journey contributes five times the days a 1-seal one does — the
	same per-seal scaling Simple applies via seal_count. Returns (total
	charge, total batched seal-days).

	Batching is per rule rather than across the whole group because a
	customer's Local and Import/Export rate sets price differently — pooling
	their days and applying one set's numbers would misprice both. Journeys
	billed on a non-Compound rule are skipped entirely: their own charge was
	never zeroed, so it's already counted in journey_total.

	Zero when there's nothing to batch (an empty group, or a customer who only
	carries a recurring fee this period)."""
	if not compound_rules:
		return 0, 0

	days_by_rule = {}
	for j in group:
		key = j.get("billing_rule") or None
		if key not in compound_rules:
			continue
		seal_days = cint(j.get("billable_days")) * max(cint(j.get("seal_count")), 1)
		days_by_rule[key] = days_by_rule.get(key, 0) + seal_days

	total_charge = 0
	total_days = 0
	for key, days in days_by_rule.items():
		if not days:
			continue
		rule = compound_rules[key]
		period_days = cint(rule.first_period_days) or 1
		total_charge += math.ceil(days / period_days) * flt(rule.first_period_amount)
		total_days += days

	return total_charge, total_days


def _build_customer_groups(journeys, customer_filter=None, system=None, include_recurring=True):
	groups = {}
	order = []
	for j in journeys:
		c = j["customer"]
		if c not in groups:
			groups[c] = []
			order.append(c)
		groups[c].append(j)

	# Recurring subscription fees (Scenarios 4-6) — billed independently of
	# journeys, but merged into each customer's summary so the per-customer
	# view reads as one consolidated invoice (the PDF's Scenario 6 requirement).
	recurring_by_customer = _get_recurring_fees_by_customer(customer_filter, system) if include_recurring else {}

	# Surface customers who carry a recurring subscription but had no completed
	# journeys in the period — they still owe the recurring fee.
	for cust in recurring_by_customer:
		if cust not in groups:
			groups[cust] = []
			order.append(cust)

	tax_category_by_customer = _get_customer_tax_categories(order)

	customers = []
	for c in order:
		group = groups[c]
		recurring = recurring_by_customer.get(c, [])
		tax_category = tax_category_by_customer.get(c, TAX_CATEGORY_NORMAL)
		# A seat-subscription customer's journeys are zeroed in favour of the
		# recurring seat fee (Seal Journey.set_billing) — batching their days
		# as Compound too would bill them twice.
		compound_rules = {} if customer_has_seat_subscription(c) else _get_customer_compound_rules(c, group)
		customers.append({
			"customer": c,
			"journeys": group,
			"journey_count": len(group),
			"total_days_taken": sum(flt(j.get("days_taken")) for j in group),
			"recurring_fees": recurring,
			"tax_category": tax_category,
			"summary": _billing_summary(group, recurring, tax_category, compound_rules),
		})

	grand_total = None
	if len(customers) > 1:
		# Customers can carry different tax categories, so the grand total is
		# summed from each customer's own already-correctly-rated summary
		# rather than recomputed with a single VAT rate.
		grand_total = _sum_summaries([c["summary"] for c in customers])
		grand_total["journey_count"] = len(journeys)

	return {"customers": customers, "grand_total": grand_total}


@frappe.whitelist()
def generate_sales_order(customer, from_date=None, to_date=None, system=None, journey_names=None):
	"""Generate a Sales Order for a customer's unbilled completed journeys.

	``journey_names`` bills only the journeys ticked on the page. Recurring
	subscription fees are left off such an order, since a period's journeys can
	be picked in several batches and each would charge the fee again."""
	_require_billing_permission()

	if not customer:
		frappe.throw(_("Customer is required to generate a Sales Order."))

	# Filter specifically for unbilled journeys
	conditions = {
		"journey_status": "Completed",
		"customer": customer,
		"billing_status": ["in", ["Pending Billing", "No Per-Journey Charge"]],
		"sales_order_reference": ["in", ["", None]]
	}
	if system:
		conditions["system"] = ["=", "RECTs"] if system == "RECTS" else ["!=", "RECTs"]
	picked = None
	if journey_names is not None:
		picked = set(frappe.parse_json(journey_names) or [])
		if not picked:
			frappe.throw(_("Select at least one journey to bill."))
		conditions["name"] = ["in", list(picked)]
	to_datetime = f"{to_date} 23:59:59" if to_date else None
	if from_date and to_datetime:
		conditions["completion_date_time"] = ["between", [from_date, to_datetime]]
	elif from_date:
		conditions["completion_date_time"] = [">=", from_date]
	elif to_datetime:
		conditions["completion_date_time"] = ["<=", to_datetime]

	journeys = frappe.get_all(
		"Seal Journey",
		filters=conditions,
		fields=_FIELDS,
		order_by="completion_date_time asc",
	)

	if picked:
		unavailable = picked - {j["name"] for j in journeys}
		if unavailable:
			frappe.throw(
				_("These journeys can no longer be billed for {0}: {1}. Refresh the page and select again.").format(
					customer, ", ".join(sorted(unavailable))
				)
			)

	seals_by_journey = _get_seals_by_journey([j["name"] for j in journeys])
	for j in journeys:
		j["container_number"] = j.get("container_number") or j.get("vehicle_plate_number")
		j["seal_number"] = seals_by_journey.get(j["name"]) or j.get("assigned_seal")

	# We reuse _build_customer_groups to calculate the total charges
	group_data = _build_customer_groups(journeys, customer, system, include_recurring=not picked)
	customer_data = group_data["customers"][0] if group_data["customers"] else None

	if not customer_data or (not journeys and not customer_data.get("recurring_fees")):
		frappe.throw(_("No unbilled completed journeys or active recurring subscription fees found for this customer in the selected period."))

	summary = customer_data["summary"]
	recurring_fees = customer_data["recurring_fees"]

	if summary.get("mixed_currency"):
		frappe.throw(
			_(
				"These journeys were billed in more than one currency (the customer's "
				"billing currency changed between them). Bill them in separate Sales "
				"Orders per currency instead of combining them."
			)
		)

	so = frappe.new_doc("Sales Order")
	so.customer = customer
	if system == "RECTS":
		so.company = RECTS_COMPANY
	so.transaction_date = frappe.utils.today()
	if summary.get("currency"):
		# Snapshot from the journeys' own billed currency (Seal Journey.currency)
		# rather than re-resolving the customer's *current* billing currency —
		# a later change to that setting must not retroactively affect a Sales
		# Order for journeys already billed under the old currency.
		so.currency = summary["currency"]
	# The VAT itself comes from the taxes template (_apply_sales_order_taxes); the
	# ERPNext Tax Category link is only a label, so a missing record must not block billing.
	if (
		summary.get("tax_category")
		and summary["tax_category"] != TAX_CATEGORY_NORMAL
		and frappe.db.exists("Tax Category", summary["tax_category"])
	):
		so.tax_category = summary["tax_category"]

	if system == "RECTS":
		# Stamp the order so the Sales Order list colours it (public/js/sales_order_list.js).
		so.custom_rects_order_type = "RECTs Billing"

	billing_type = _get_customer_billing_type(customer, journeys)
	business_line = RECTS_COST_CENTER if system == "RECTS" else _get_business_line(billing_type)
	if business_line:
		so.cost_center = business_line

	_append_sales_team(so, journeys)
	_append_journey_vehicles(so, journeys)

	def add_item(item_code, qty, rate, description):
		if flt(rate) > 0 or flt(qty) > 0:
			so.append("items", {
				"item_code": item_code,
				"qty": qty,
				"rate": rate,
				"price_list_rate": rate,
				"description": description,
				"delivery_date": frappe.utils.today()
			})

	item_leasing, item_leasing_extra_days, item_subscription = _sales_order_items(system)

	if billing_type == "Leasing":
		rental_item = item_leasing
		extra_item = item_leasing_extra_days
	elif billing_type == "Subscription":
		rental_item = item_subscription
		extra_item = item_subscription
	else:
		# No resolved rule (shouldn't normally happen) — fall back to the
		# original generic items rather than fail Sales Order creation.
		rental_item = "SJ-Subscription"
		extra_item = "Extra Days" if frappe.db.exists("Item", "Extra Days") else "SJ-Subscription"

	if flt(summary["normal_charges"]) > 0:
		# Quantity is the total seal count across all journeys — each seal is
		# billed individually (see billing.compute_billing_amount) — and rate
		# is the per-seal baseline charge. A journey-count quantity would
		# collapse a multi-seal journey into one inflated rate instead of
		# reflecting the actual per-seal contract terms.
		seal_total = sum(max(cint(j.get("seal_count")), 1) for j in journeys) or 1
		rate = flt(summary["normal_charges"]) / seal_total
		add_item(rental_item, seal_total, rate, "Completed Journeys - Normal Charges")
	
	# Journeys billed by the hour past their first period (Hourly, or Daily with
	# an Extra Hour Rate) get their own line in hours: quantity is the extra
	# hours across their seals, rate the per-hour charge. Everything else keeps
	# the day / renewal-period lines below.
	def seals(j):
		return max(cint(j.get("seal_count")), 1)

	hourly = [j for j in journeys if cint(j.get("extra_hours")) > 0]
	day_journeys = [j for j in journeys if cint(j.get("extra_hours")) <= 0]
	extra_hour_qty = sum(cint(j.get("extra_hours")) * seals(j) for j in hourly)
	extra_hour_amount = sum(flt(j.get("extra_day_amount")) * seals(j) for j in hourly)
	if extra_hour_amount > 0 and extra_hour_qty > 0:
		add_item(
			extra_item, extra_hour_qty, extra_hour_amount / extra_hour_qty,
			"Completed Journeys - Extra Charges for Extra Hours",
		)
	day_extra_charges = flt(summary["extra_charges"]) - extra_hour_amount

	if day_extra_charges > 0.005 and billing_type == "Subscription":
		# A Subscription journey's extra charge is whole renewal periods, not
		# day-rated (billing.compute_billing_amount) — quantity is the
		# additional periods across all journeys' seals, rate the period amount.
		extra_periods = sum(
			math.ceil(cint(j.get("extra_days")) / cint(j.get("first_period_days"))) * seals(j)
			for j in day_journeys
			if flt(j.get("extra_day_amount")) > 0 and cint(j.get("first_period_days")) > 0
		)
		if extra_periods > 0:
			rate = day_extra_charges / extra_periods
			add_item(extra_item, extra_periods, rate, "Completed Journeys - Additional Subscription Periods")
	elif day_extra_charges > 0.005:
		# Quantity is the total extra days across all journeys, and rate is the extra day rate
		extra_days = sum(cint(j.get("extra_days")) * seals(j) for j in day_journeys)
		if extra_days > 0:
			rate = day_extra_charges / extra_days
			add_item(extra_item, extra_days, rate, "Completed Journeys - Extra Charges for Extra Days")
		else:
			# Fallback if extra days is 0 (should not happen if extra_charges > 0)
			add_item(extra_item, 1, day_extra_charges, "Completed Journeys - Extra Charges for Extra Days")

	if flt(summary["extra_billing_total"]) > 0:
		# Scenario 6's leasing component is always billed on PCB-LEASING /
		# PCB-LEASING-EXTRADAYS, distinct from the customer's own PCB
		# SUBSCRIPTIONS/PCB-LEASING lines above — even a Subscription
		# (outright-purchase) customer's overflow seals are a leasing charge,
		# not a subscription one. Split the same way Normal/Extra Charges
		# are split above: a base line (per overflow seal) and, only when
		# the overflow ran past the rule's first period, a separate
		# extra-days line — instead of one lump "Extra Billing" amount that
		# hides whether it came from the base rate or extra days.
		extra_billing_seals = sum(cint(j.get("extra_billing_seal_count")) for j in journeys)
		if extra_billing_seals > 0:
			if flt(summary["extra_billing_base"]) > 0:
				rate = flt(summary["extra_billing_base"]) / extra_billing_seals
				add_item(item_leasing, extra_billing_seals, rate, "Completed Journeys - Extra Billing (leased seals)")

			if flt(summary["extra_billing_extra_day_total"]) > 0:
				extra_billing_extra_days = sum(
					cint(j.get("extra_billing_extra_days")) * cint(j.get("extra_billing_seal_count"))
					for j in journeys
				)
				if extra_billing_extra_days > 0:
					rate = flt(summary["extra_billing_extra_day_total"]) / extra_billing_extra_days
					add_item(
						item_leasing_extra_days, extra_billing_extra_days, rate,
						"Completed Journeys - Extra Billing - Extra Days",
					)
		else:
			# Fallback if seal count is 0 (should not happen if extra_billing_total > 0)
			add_item(item_leasing, 1, summary["extra_billing_total"], "Completed Journeys - Extra Billing (leased seals)")

	if flt(summary.get("compound_charges")) > 0:
		# Computation = Compound (Set Billing modal, Leasing or Non-Flat Rate
		# Subscription):
		# each journey's own charge was already zeroed at billing time — this is
		# the one batched line for the whole period (see _compute_compound_charge),
		# a single quantity-1 line rather than per-journey/per-seal, since the
		# amount only exists in aggregate.
		add_item(
			rental_item, 1, summary["compound_charges"],
			_("Completed Journeys - Compound Billing ({0} seal-days)").format(cint(summary.get("compound_days"))),
		)

	for r in recurring_fees:
		if flt(r["amount"]) > 0:
			# The recurring items might be set up in ERPNext, but we fallback to rental_item if needed.
			# Using rental_item to avoid Missing Item errors.
			add_item(rental_item, r["seal_count"], r["rate"], f"{r['label']} - {r['billing_interval']}")

	if not so.items:
		frappe.throw(_("Total billable amount is zero. No Sales Order created."))

	if system == "RECTS":
		_apply_rects_sales_order_taxes(so, summary["tax_category"])
	else:
		_apply_sales_order_taxes(so, summary["tax_category"])

	so.insert(ignore_permissions=True, ignore_mandatory=True)

	# The Server Script fills Sales Person from the Sales Team table, so a
	# salesperson with no Sales Person record would be blanked — keep the name.
	sales_person_text = _sales_person_label(journeys)
	if sales_person_text and not so.custom_sales_person:
		so.db_set("custom_sales_person", sales_person_text, update_modified=False)

	for j in journeys:
		frappe.db.set_value("Seal Journey", j["name"], {
			"sales_order_reference": so.name,
			"billing_status": "Processing Payment"
		})

	frappe.db.commit()

	from tnt_seal_management.tnt_seal_management.api.customer_sales_orders import (
		notify_customer_sales_order_ready,
	)

	notify_customer_sales_order_ready(so)
	return so.name


def _sum_summaries(summaries):
	total_cost = sum(s["total_cost"] for s in summaries)
	vat = sum(s["vat"] for s in summaries)

	# Customers can carry different tax categories, so there is no single VAT
	# rate to report once mixed — a blended average (e.g. "VAT @11%") reads as
	# a real rate and confuses. When every customer shares the same rate we
	# still show it; otherwise the client just labels the line "VAT".
	distinct_rates = {s["vat_rate"] for s in summaries}
	mixed_vat_rates = len(distinct_rates) > 1

	# Same reasoning as _billing_summary's own mixed_currency: once any
	# customer in the grand total carries mixed_currency, or two customers
	# were billed in different currencies, there's no single currency to sum
	# into — the grand total figure is still shown (as raw numbers) but the
	# client must not label it with one currency symbol.
	distinct_currencies = {s["currency"] for s in summaries if s["currency"]}
	mixed_currency = any(s.get("mixed_currency") for s in summaries) or len(distinct_currencies) > 1

	payable_by_currency = {}
	for s in summaries:
		for code, amount in s["payable_by_currency"].items():
			payable_by_currency[code] = payable_by_currency.get(code, 0) + amount

	return {
		"normal_charges": sum(s["normal_charges"] for s in summaries),
		"extra_charges": sum(s["extra_charges"] for s in summaries),
		"journey_total": sum(s["journey_total"] for s in summaries),
		"extra_billing_total": sum(s["extra_billing_total"] for s in summaries),
		"extra_billing_base": sum(s["extra_billing_base"] for s in summaries),
		"extra_billing_extra_day_total": sum(s["extra_billing_extra_day_total"] for s in summaries),
		"recurring_total": sum(s["recurring_total"] for s in summaries),
		"compound_charges": sum(s.get("compound_charges") or 0 for s in summaries),
		"total_cost": total_cost,
		"vat_rate": None if mixed_vat_rates else next(iter(distinct_rates), 0.0),
		"mixed_vat_rates": mixed_vat_rates,
		"vat": vat,
		"total_payable": total_cost + vat,
		"currency": None if mixed_currency else next(iter(distinct_currencies), None),
		"mixed_currency": mixed_currency,
		"payable_by_currency": payable_by_currency,
	}


def _get_recurring_fees_by_customer(customer_filter=None, system=None):
	"""Return {customer: [fee, ...]} of active recurring subscription line items
	(Seal Lease Fee / Seal Ownership Service Fee) for the given customer, or all
	customers when unfiltered. Each fee is one Subscription Plan row expanded to
	its per-cycle amount (seal_count * rate)."""
	sub_filters = {"party_type": "Customer", "status": ["!=", "Cancelled"]}
	if customer_filter:
		sub_filters["party"] = ["like", f"%{customer_filter.strip()}%"]
	if system:
		# Only customers on the system's branch carry their subscription fees here.
		from tnt_seal_management.tnt_seal_management.api.current_customers import get_billing_customer_names

		sub_filters["party"] = ["in", get_billing_customer_names(system) or [""]]
		if customer_filter:
			sub_filters["party"] = ["in", [c for c in sub_filters["party"][1] if customer_filter.strip().lower() in c.lower()] or [""]]

	subs = frappe.get_all("Subscription", filters=sub_filters, fields=["name", "party"])
	if not subs:
		return {}

	party_by_sub = {s.name: s.party for s in subs}
	rows = frappe.get_all(
		"Subscription Plan Detail",
		filters={"parent": ["in", list(party_by_sub)]},
		fields=["parent", "plan", "qty"],
	)
	if not rows:
		return {}

	plan_names = list({r.plan for r in rows})
	plans = {
		p.name: p
		for p in frappe.get_all(
			"Subscription Plan",
			filters={"name": ["in", plan_names]},
			fields=["name", "item", "cost", "currency", "billing_interval", "billing_interval_count"],
		)
	}

	fees_by_customer = {}
	for row in rows:
		plan = plans.get(row.plan)
		if not plan or plan.item not in _RECURRING_ITEM_LABELS:
			continue
		seal_count = cint(row.qty)
		rate = flt(plan.cost)
		interval_label = _interval_label(plan.billing_interval, plan.billing_interval_count)
		fees_by_customer.setdefault(party_by_sub[row.parent], []).append({
			"item": plan.item,
			"label": _RECURRING_ITEM_LABELS[plan.item],
			"seal_count": seal_count,
			"rate": rate,
			"amount": seal_count * rate,
			"currency": plan.currency,
			"billing_interval": interval_label,
		})

	return fees_by_customer


def _billing_summary(group, recurring=None, tax_category=None, compound_rules=None):
	"""Normal Charges / Extra Charges / Extra Billing / Recurring Fees / Total
	Cost / VAT / Total Payable for a set of journeys plus any recurring
	subscription fees. first_period_amount and extra_day_amount are stored
	per-seal on Seal Journey, so scale each by the journey's seal_count before
	summing (mirrors how total_charge itself is computed). extra_billing_amount
	(Scenario 6 — leased seals beyond an outright-purchase customer's owned
	pool, see billing.resolve_customer_extra_billing) is already a per-journey
	total, not per-seal, so it's summed as-is. Tax Exempt / Zero Rated
	customers owe no VAT — see ``_vat_rate_for_category``.

	``compound_rules`` (Set Billing modal's Computation = Compound, Leasing or
	Non-Flat Rate Subscription — see _get_customer_compound_rules) means
	normal_charges/journey_total are already zero for the journeys billed on
	those rules (each such journey's own charge was zeroed at billing time);
	the real charge is compound_charges, batched per rate set across the
	journeys in ``group`` — see _compute_compound_charge."""
	recurring = recurring or []
	tax_category = tax_category or TAX_CATEGORY_NORMAL
	vat_rate = _vat_rate_for_category(tax_category)

	def scaled(fieldname, j):
		return flt(j.get(fieldname)) * max(cint(j.get("seal_count")), 1)

	# extra_billing_first_period_amount/extra_billing_extra_day_amount are also
	# per-seal (see billing.compute_billing_amount), scaled by the OVERFLOW
	# seal count (extra_billing_seal_count), not the journey's own seal_count —
	# together they split extra_billing_total into its base vs extra-day
	# portions, the same distinction Normal/Extra Charges already make.
	def scaled_extra_billing(fieldname, j):
		return flt(j.get(fieldname)) * cint(j.get("extra_billing_seal_count"))

	normal_charges = sum(scaled("first_period_amount", j) for j in group)
	extra_charges = sum(scaled("extra_day_amount", j) for j in group)
	journey_total = sum(flt(j.get("total_charge")) for j in group)
	extra_billing_total = sum(flt(j.get("extra_billing_amount")) for j in group)
	extra_billing_base = sum(scaled_extra_billing("extra_billing_first_period_amount", j) for j in group)
	extra_billing_extra_day_total = sum(scaled_extra_billing("extra_billing_extra_day_amount", j) for j in group)
	recurring_total = sum(flt(f["amount"]) for f in recurring)
	compound_charges, compound_days = _compute_compound_charge(compound_rules, group)
	total_cost = journey_total + extra_billing_total + recurring_total + compound_charges
	vat = total_cost * vat_rate
	total_payable = total_cost + vat

	# Each journey's currency was snapshotted at the time it was billed (see
	# Seal Journey.set_billing) — a customer whose billing currency changed
	# between journeys can carry more than one here. When they all agree we
	# report the single currency; otherwise there's no one right answer to
	# display/bill in, so callers must handle mixed_currency explicitly
	# (Sales Order generation refuses to combine currencies into one order).
	currencies = {j.get("currency") for j in group if j.get("currency")}
	currencies.update(f.get("currency") for f in recurring if f.get("currency"))
	mixed_currency = len(currencies) > 1
	currency = None if mixed_currency else next(iter(currencies), None)

	# A journey or fee with no currency recorded counts in the site's default one.
	default_currency = frappe.db.get_default("currency") or ""
	if mixed_currency:
		payable_by_currency = {}
		for code in sorted(currencies | {default_currency}):
			journeys = [j for j in group if (j.get("currency") or default_currency) == code]
			cost = (
				sum(flt(j.get("total_charge")) + flt(j.get("extra_billing_amount")) for j in journeys)
				+ sum(flt(f["amount"]) for f in recurring if (f.get("currency") or default_currency) == code)
				+ _compute_compound_charge(compound_rules, journeys)[0]
			)
			if cost:
				payable_by_currency[code] = cost * (1 + vat_rate)
	else:
		payable_by_currency = {currency or default_currency: total_payable} if total_payable else {}

	return {
		"normal_charges": normal_charges,
		"extra_charges": extra_charges,
		"journey_total": journey_total,
		"extra_billing_total": extra_billing_total,
		"extra_billing_base": extra_billing_base,
		"extra_billing_extra_day_total": extra_billing_extra_day_total,
		"recurring_total": recurring_total,
		"compound_charges": compound_charges,
		"compound_days": compound_days,
		"total_cost": total_cost,
		"tax_category": tax_category,
		"vat_rate": vat_rate,
		"vat": vat,
		"total_payable": total_payable,
		"currency": currency,
		"mixed_currency": mixed_currency,
		"payable_by_currency": payable_by_currency,
	}

_STATEMENT_CSS = """
	body { font-family: sans-serif; font-size: 9px; color: #1f2937; }
	.hdr { width: 100%; border-collapse: collapse; border-bottom: 2px solid #1e3a5f; margin-bottom: 10px; }
	.hdr td { border: 0; padding: 0 0 6px; vertical-align: middle; }
	.hdr .r { text-align: right; }
	.tnt-pdf-logo { height: 46px; }
	.ttl { font-size: 16px; font-weight: bold; color: #1e3a5f; margin: 0; }
	.sub { font-size: 9px; color: #64748b; margin: 2px 0 0; }
	h3 { margin: 14px 0 4px; font-size: 11px; color: #1e3a5f; } small { font-weight: normal; color: #64748b; }
	table.j { border-collapse: collapse; width: 100%; table-layout: fixed; }
	table.j th, table.j td { border: 1px solid #d5dde6; padding: 3px 4px; text-align: left; font-size: 8px; word-wrap: break-word; }
	table.j th { background: #1e3a5f; color: #fff; font-weight: bold; }
	table.j tr:nth-child(even) td { background: #f6f8fb; }
	table.j thead { display: table-header-group; } table.j tr { page-break-inside: avoid; }
	.tot { text-align: right; margin: 4px 0 0; font-size: 9px; }
"""


def _statement_header(title, subtitle=""):
	"""Logo-and-title banner shared by the Completed Journeys PDFs."""
	from tnt_seal_management.tnt_seal_management.api.seal_sync import _get_tnt_logo_img_tag

	esc = frappe.utils.escape_html
	return (
		f"<table class='hdr'><tr><td>{_get_tnt_logo_img_tag()}</td>"
		f"<td class='r'><p class='ttl'>{esc(title)}</p><p class='sub'>{esc(subtitle)}</p></td></tr></table>"
	)


@frappe.whitelist()
def export_pdf(html, filename):
	from frappe.utils.pdf import get_pdf

	# Strip columns that should not appear on the exported statement.
	html = _strip_pdf_columns(html, {"Seal Number", "Departure Card #", "Retrieval Card #"})
	html = html.replace("<body>", "<body>" + _statement_header("Completed Journeys Statement"), 1)

	options = {
		"page-size": "A4",
		"orientation": "Landscape",
		"margin-top": "15mm",
		"margin-right": "15mm",
		"margin-bottom": "15mm",
		"margin-left": "15mm"
	}

	frappe.local.response.filename = f"{filename}.pdf"
	frappe.local.response.filecontent = get_pdf(html, options=options)
	frappe.local.response.type = "pdf"


def _strip_pdf_columns(html, drop_labels):
	"""Remove table columns whose header text is in ``drop_labels``.

	Runs server-side so the export is unaffected by any stale client asset.
	"""
	from bs4 import BeautifulSoup

	soup = BeautifulSoup(html, "html.parser")

	for table in soup.find_all("table"):
		header_row = table.find("tr")
		if not header_row:
			continue

		headers = header_row.find_all(["th", "td"])
		drop_idx = [
			i for i, cell in enumerate(headers)
			if cell.get_text(strip=True) in drop_labels
		]
		if not drop_idx:
			continue

		for row in table.find_all("tr"):
			cells = row.find_all(["th", "td"])
			for i in drop_idx:
				if i < len(cells):
					cells[i].decompose()

	return str(soup)

def _export_groups(from_date, to_date, system, billing, customers, billing_type=None, customer=None, search=None):
	"""Customers with their completed journeys and summaries for an export: every
	matching journey (not paged), limited to the ``customers`` picked (a JSON list)
	when given."""
	import json

	_require_billing_permission()
	picked = set(json.loads(customers)) if isinstance(customers, str) and customers else set(customers or [])

	journeys = _fetch_journeys(from_date, to_date, customer or None, system, billing, search or None, billing_type)
	if picked:
		journeys = [j for j in journeys if j["customer"] in picked]
	groups = [
		c for c in _build_customer_groups(journeys, customer or None, system)["customers"]
		if c["journey_count"] and (not picked or c["customer"] in picked)
	]
	if not groups:
		frappe.throw(_("No completed journeys found for the selected filters."))
	return groups


@frappe.whitelist()
def export_all_journeys_pdf(from_date=None, to_date=None, system=None, billing=None, customers=None, filename=None, billing_type=None, customer=None, search=None):
	"""The same export as export_all_journeys_xlsx, as a PDF statement: one table per
	customer with its totals."""
	from frappe.utils.pdf import get_pdf

	groups = _export_groups(from_date, to_date, system, billing, customers, billing_type, customer, search)
	esc = frappe.utils.escape_html
	rects = system == "RECTS"

	def dt(v):
		return frappe.utils.format_datetime(v, "dd-MM-yyyy HH:mm") if v else ""

	def money(v, currency):
		return frappe.utils.fmt_money(flt(v), currency=currency)

	head = [
		"Journey", "Container/Truck #", "Origin", "Destination", "Tagging Date", "Arrival Date", "Un-tagging Date",
		"File Number", "Hours/Days Taken", "Contact Person", *(["Sales Person", "Tagging Operator"] if rects else []),
		"Status", "Amount",
	]
	period = " to ".join(x for x in (from_date, to_date) if x)
	body = []
	for c in groups:
		sm = c["summary"]
		cur = sm.get("currency")
		rows = "".join(
			"<tr>" + "".join(f"<td>{esc(str(v if v is not None else ''))}</td>" for v in [
				j["name"], j.get("container_number"), j.get("origin"), j.get("destination"),
				dt(j.get("tagging_date_time")), dt(j.get("arrival_date_time")), dt(_effective_untagging_date(j)),
				j.get("file_number"), j.get("days_taken_display"), j.get("contact_person_name"),
				*([j.get("sales_person_name"), j.get("tagging_operator_name")] if rects else []),
				j.get("billing_status"), money(j.get("total_charge"), cur),
			]) + "</tr>"
			for j in c["journeys"]
		)
		body.append(
			f"<h3>{esc(c['customer'])} <small>({c['journey_count']} journeys)</small></h3>"
			f"<table class='j'><thead><tr>{''.join(f'<th>{esc(h)}</th>' for h in head)}</tr></thead>{rows}</table>"
			f"<p class='tot'>Total Cost {money(sm.get('total_cost'), cur)} &nbsp; VAT {money(sm.get('vat'), cur)} "
			f"&nbsp; <b>Total Payable {money(sm.get('total_payable'), cur)}</b></p>"
		)

	html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>{_STATEMENT_CSS}</style></head><body>
		{_statement_header(groups[0]["customer"] if len(groups) == 1 else "Completed Journeys Statement", ("Completed Journeys Statement — " + period) if len(groups) == 1 else period)}{''.join(body)}
	</body></html>"""

	frappe.local.response.filename = f"{filename or 'Completed Journeys'}.pdf"
	frappe.local.response.filecontent = get_pdf(html, options={
		"page-size": "A4", "orientation": "Landscape",
		"margin-top": "12mm", "margin-right": "10mm", "margin-bottom": "12mm", "margin-left": "10mm",
	})
	frappe.local.response.type = "pdf"


@frappe.whitelist()
def export_all_journeys_xlsx(from_date=None, to_date=None, system=None, billing=None, customers=None, filename=None, billing_type=None, customer=None, search=None):
	"""One Excel file with every completed journey in the period, across all
	customers or just the ``customers`` picked (a JSON list). Not paged, unlike the
	screen. Sheet "Journeys" lists them; sheet "Summary" has each customer's totals."""
	from io import BytesIO

	import openpyxl
	from openpyxl.styles import Font

	from frappe.desk.utils import provide_binary_file

	groups = _export_groups(from_date, to_date, system, billing, customers, billing_type, customer, search)

	def dt(v):
		return frappe.utils.format_datetime(v, "dd-MM-yyyy HH:mm:ss") if v else ""

	def num(v):
		return round(flt(v), 2)

	rects = system == "RECTS"
	bold = Font(name="Calibri", bold=True)
	wb = openpyxl.Workbook()

	ws = wb.active
	ws.title = "Journeys"
	ws.append([
		"Customer", "Journey", "Container/Truck #", "Origin", "Destination", "Tagging Date", "Arrival Date",
		"Un-tagging Date", "Seal Number", "File Number", "Hours/Days Taken", "Contact Person",
		"Departure Card #", "Retrieval Card #", *(["Sales Person", "Tagging Operator"] if rects else []),
		"Billing Status", "Sales Order", "Amount",
	])
	for c in groups:
		for j in c["journeys"]:
			ws.append([
				c["customer"], j["name"], j.get("container_number"), j.get("origin"), j.get("destination"),
				dt(j.get("tagging_date_time")), dt(j.get("arrival_date_time")),
				dt(_effective_untagging_date(j)), j.get("seal_number"), j.get("file_number"),
				j.get("days_taken_display"), j.get("contact_person_name"),
				j.get("departure_card_number"), j.get("retrieval_card_number"),
				*([j.get("sales_person_name"), j.get("tagging_operator_name")] if rects else []),
				j.get("billing_status"), j.get("sales_order_reference"), num(j.get("total_charge")),
			])

	ss = wb.create_sheet("Summary")
	ss.append(["Customer", "Journeys", "Total Days Taken", "Currency", "Total Cost", "VAT", "Total Payable"])
	for c in groups:
		sm = c["summary"]
		ss.append([
			c["customer"], c["journey_count"], num(c["total_days_taken"]), sm.get("currency"),
			num(sm.get("total_cost")), num(sm.get("vat")), num(sm.get("total_payable")),
		])

	from openpyxl.styles import Alignment, PatternFill

	head_font = Font(name="Calibri", bold=True, color="FFFFFF")
	head_fill = PatternFill("solid", fgColor="1E3A5F")
	for sheet in (ws, ss):
		for cell in sheet[1]:
			cell.font = head_font
			cell.fill = head_fill
			cell.alignment = Alignment(vertical="center", wrap_text=True)
		sheet.freeze_panes = "A2"
		sheet.auto_filter.ref = sheet.dimensions
		for row in sheet.iter_rows(min_row=2):
			for cell in row:
				if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
					cell.number_format = "#,##0.00" if isinstance(cell.value, float) else "0"
		for col in sheet.columns:
			width = max((len(str(cell.value)) for cell in col if cell.value), default=0)
			sheet.column_dimensions[col[0].column_letter].width = min(width + 3, 40)

	xlsx_file = BytesIO()
	wb.save(xlsx_file)
	provide_binary_file(filename or "Completed Journeys", "xlsx", xlsx_file.getvalue())


@frappe.whitelist()
def export_xlsx(data, filename):
	import json
	from io import BytesIO

	import openpyxl
	from openpyxl.styles import Font

	from frappe.desk.utils import provide_binary_file

	data_list = json.loads(data)

	# Labels whose rows should be bolded
	bold_labels = {
		"Customer", "Total Journeys", "Total Days Taken",
		"Journey",  # column header row
		"Summary", "Recurring Subscription Fees",
		"Normal Charges", "Extra Charges for Extra Days",
		"Extra Billing (leased seals)",
		"Total Cost", "Total Payable",
	}
	# Also bold any row whose first cell starts with "VAT"
	bold_font = Font(name="Calibri", bold=True)

	wb = openpyxl.Workbook()
	ws = wb.active
	ws.title = filename[:31] if filename else "Sheet1"

	for row_data in data_list:
		ws.append(row_data if row_data else [])

	# Apply bold formatting
	for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
		first_val = row[0].value
		if first_val and (
			str(first_val) in bold_labels
			or str(first_val).startswith("VAT")
		):
			for cell in row:
				cell.font = bold_font

	from openpyxl.styles import PatternFill

	for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
		if row[0].value == "Journey":
			for cell in row:
				cell.font = Font(name="Calibri", bold=True, color="FFFFFF")
				cell.fill = PatternFill("solid", fgColor="1E3A5F")
			ws.freeze_panes = ws.cell(row=row[0].row + 1, column=1)
		for cell in row[1:]:
			if isinstance(cell.value, float):
				cell.number_format = "#,##0.00"

	# Auto-fit column widths (approximate)
	for col in ws.columns:
		max_len = 0
		col_letter = col[0].column_letter
		for cell in col:
			if cell.value:
				max_len = max(max_len, len(str(cell.value)))
		ws.column_dimensions[col_letter].width = min(max_len + 3, 40)

	xlsx_file = BytesIO()
	wb.save(xlsx_file)
	provide_binary_file(filename, "xlsx", xlsx_file.getvalue())
