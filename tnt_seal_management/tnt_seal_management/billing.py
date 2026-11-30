# Copyright (c) 2026, teamweb and contributors
# For license information, please see license.txt

"""Billing resolution + calculation service for TNT Seal Management.

A single normalized formula drives every billing scenario — default or special,
fixed-day or weekly/monthly/quarterly/etc. The only thing that varies per
customer is *which* Seal Billing Rate gets resolved, never the math:

    first <= first_period_days        -> first_period_amount
    beyond first_period_days          -> first_period_amount + extra_days * extra_day_rate

Rules are resolved through a hierarchy: a customer-specific assignment overrides
a customer-group assignment, which overrides the system-wide default rule.
"""

import math

import frappe
from frappe import _
from frappe.utils import cint, date_diff, flt, get_datetime, getdate, nowdate


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def get_applicable_billing_rule(customer, on_date=None, journey_type=None, at=None):
	"""Return the name of the Seal Billing Rate that applies to ``customer`` on
	``on_date`` (defaults to today), resolved in priority order:

	1. An active, date-valid customer-specific Customer Billing Assignment.
	2. An active, date-valid assignment on the customer's direct customer group.
	3. The system-wide default Seal Billing Rate (``is_global_default``).

	``journey_type`` (Local / Import / Export) picks which of the customer's
	rate sets applies — see ``resolve_customer_billing``.

	Returns ``None`` when nothing resolves. Thin wrapper over
	``resolve_customer_billing`` for callers that only need the rule name, not
	any per-customer rate override.
	"""
	return resolve_customer_billing(customer, on_date, journey_type, at)["billing_rule"]


_NO_OVERRIDE = {"override_first_period_amount": None, "override_currency": None}


def resolve_customer_billing(customer, on_date=None, journey_type=None, at=None):
	"""Like ``get_applicable_billing_rule``, but also returns any per-customer
	Rate/Currency override captured on the winning Customer Billing Assignment
	(see the Set Billing modal's Rate Terms section — Subscription only,
	Leasing already has its own fully private rate). Returns a dict:
	``{"billing_rule": name or None, "override_first_period_amount": value or
	None, "override_currency": value or None}``. The global-default fallback
	never carries an override (there's no assignment row to carry it on).

	``journey_type`` is the kind of journey being billed (Local / Import /
	Export, from Journey Request.journey_type). Rates differ by journey type:
	Local is the customer's primary rule — the one their assignment points at,
	so the resolution above returns it directly — while Import and Export share
	a sibling rule that carries only its own rates and has no assignment of its
	own. For those, the resolved Local rule is swapped for that sibling; see
	``_import_export_rule_for``.
	"""
	if not customer:
		return {"billing_rule": _global_default_rule(), **_NO_OVERRIDE}

	on_date = getdate(on_date) if on_date else getdate(nowdate())

	# An Import/Export journey bills off the customer's own Import/Export rate
	# set, which is reached by name rather than through the assignment
	# hierarchy. Resolved up front: it's a per-customer private contract, so it
	# outranks a customer-group assignment or the global default the same way
	# the customer's own Local rule does.
	if _is_import_export(journey_type):
		alt_rule = _import_export_rule_for(customer)
		# Deliberately no fall back to the Local rate when the Import/Export set
		# is missing or not yet approved: billing an import journey at local
		# prices is a silent revenue error, whereas leaving it unresolved
		# surfaces as "Not Billed" for Finance to fix. The Journey Request's own
		# Journey Type dropdown only offers Import/Export once the rates exist
		# (see journey_request.get_available_journey_types), so this is the
		# after-the-fact case where they were removed or sent back for approval.
		return {"billing_rule": alt_rule, **_NO_OVERRIDE}

	resolved = _resolve_assignment("Customer", "customer", customer, on_date, at)
	if resolved:
		return resolved

	group = frappe.db.get_value("Customer", customer, "customer_group")
	if group:
		resolved = _resolve_assignment("Customer Group", "customer_group", group, on_date, at)
		if resolved:
			return resolved

	return {"billing_rule": _global_default_rule(), **_NO_OVERRIDE}


def get_booking_block_reason(customer, on_date=None):
	"""Why a customer cannot take a new booking yet, or None when billing is ready.

	A journey booked for a customer with no usable billing rule completes as
	"Not Billed" and then cannot be put on a Sales Order, so the booking is
	stopped up front. "Usable" means exactly what ``resolve_customer_billing``
	requires: an active, in-date assignment (the customer's own, else their
	customer group's) pointing at an active, Approved rule — or an Approved
	global default rule to fall back on. Returns a message telling the user
	what to fix and who has to do it.
	"""
	on_date = getdate(on_date) if on_date else getdate(nowdate())
	group = frappe.db.get_value("Customer", customer, "customer_group")

	targets = [("Customer", "customer", customer)]
	if group:
		targets.append(("Customer Group", "customer_group", group))

	unusable = None  # first in-date assignment whose rule can't be used
	for assignment_type, field, value in targets:
		rows = frappe.get_all(
			"Customer Billing Assignment",
			filters={"assignment_type": assignment_type, field: value, "active": 1, "is_extra_billing": 0},
			fields=["billing_rule", "effective_from", "effective_to"],
			order_by="priority desc, modified desc",
		)
		out_of_range = None  # the customer's own rule, dated so it misses this booking
		for row in rows:
			if not row.billing_rule:
				continue
			if not _date_valid(row.effective_from, row.effective_to, on_date):
				out_of_range = out_of_range or row
				continue
			if _rule_is_usable(row.billing_rule):
				return None
			unusable = unusable or row.billing_rule
		# The customer has their own rule, but its dates start after or end before
		# this booking. Without this the journey would quietly bill at the customer
		# group's or the global default rate. Finance updates the dates first.
		if assignment_type == "Customer" and out_of_range and not unusable:
			return _out_of_range_reason(customer, out_of_range, on_date)

	# The global default only covers a customer with no billing assigned at all.
	# A customer whose own rule is pending, rejected or inactive must not slip
	# through on the default: their journeys would bill at the wrong rate.
	if not unusable and _global_default_rule():
		return None

	if unusable:
		rule = frappe.db.get_value(
			"Seal Billing Rate", unusable, ["billing_rule_name", "active", "approval_status"], as_dict=True
		) or frappe._dict()
		label = rule.billing_rule_name or unusable
		if rule.get("active") and rule.get("approval_status") != "Approved":
			return _(
				"{0}'s billing rule {1} is {2}. Approve the billing rule first, then approve this booking."
			).format(customer, frappe.bold(label), frappe.bold(rule.approval_status or "awaiting approval"))
		return _(
			"{0}'s billing rule {1} is inactive. Set billing for this customer again (Set Billing) "
			"and approve it before approving this booking."
		).format(customer, frappe.bold(label))

	return _(
		"{0} has no billing set up for {1}. A journey approved now could not be billed. "
		"Use Set Billing on this customer and approve it before approving this booking."
	).format(customer, frappe.utils.formatdate(on_date))


def _out_of_range_reason(customer, row, on_date):
	label = frappe.db.get_value("Seal Billing Rate", row.billing_rule, "billing_rule_name") or row.billing_rule
	fmt = frappe.utils.formatdate
	if row.effective_from and getdate(row.effective_from) > on_date:
		when = _("starts on {0}").format(fmt(row.effective_from))
	else:
		when = _("ended on {0}").format(fmt(row.effective_to))
	return _(
		"{0}'s billing rule {1} {2}, so it does not cover this booking ({3}). "
		"Update the billing dates with Set Billing and approve them, then approve this booking."
	).format(customer, frappe.bold(label), when, fmt(on_date))


def _is_import_export(journey_type):
	from tnt_seal_management.tnt_seal_management.api.current_customers import (
		JOURNEY_TYPE_BUCKET,
		JOURNEY_TYPE_IMPORT_EXPORT,
	)

	return JOURNEY_TYPE_BUCKET.get(journey_type) == JOURNEY_TYPE_IMPORT_EXPORT


def _import_export_rule_for(customer):
	"""The customer's private Import/Export rate set, or None when they have no
	usable one. Both of a customer's rate sets share a single
	``billing_rule_name`` ("<Customer Name> BR") and are told apart by
	``journey_type``, and only the Local one carries a Customer Billing
	Assignment — so this is a direct lookup, not a hierarchy walk."""
	from tnt_seal_management.tnt_seal_management.api.current_customers import (
		JOURNEY_TYPE_IMPORT_EXPORT,
		_customer_rule_name,
	)

	customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	rule_name = frappe.db.get_value(
		"Seal Billing Rate",
		{
			"billing_rule_name": _customer_rule_name(customer_name),
			"journey_type": JOURNEY_TYPE_IMPORT_EXPORT,
		},
		"name",
	)
	if not rule_name or not _rule_is_usable(rule_name):
		return None
	return rule_name


def _resolve_assignment(assignment_type, field, value, on_date, at=None):
	"""``at`` is the moment the journey started. A billing change takes effect at
	the time Finance approves it, not at the start of that day: when ``at`` is
	given, an assignment that took over (``activated_on``) only applies to
	journeys that started after that, and one that was replaced (``superseded_on``)
	only to journeys that started before it."""
	at = get_datetime(at) if at else None
	rows = frappe.get_all(
		"Customer Billing Assignment",
		# is_extra_billing rows are additional Scenario 6 leasing agreements that
		# coexist with the primary assignment — never the customer's primary
		# journey rule, so they're excluded here (see resolve_customer_extra_billing).
		filters={"assignment_type": assignment_type, field: value, "active": 1, "is_extra_billing": 0},
		fields=[
			"billing_rule", "priority", "effective_from", "effective_to",
			"override_first_period_amount", "override_currency", "activated_on", "superseded_on",
		],
		order_by="priority desc, modified desc",
	)
	for row in rows:
		if not row.billing_rule:
			continue
		if not _date_valid(row.effective_from, row.effective_to, on_date):
			continue
		if at and row.activated_on and at < get_datetime(row.activated_on):
			continue
		if at and row.superseded_on and at >= get_datetime(row.superseded_on):
			continue
		if not _rule_is_usable(row.billing_rule):
			continue
		return {
			"billing_rule": row.billing_rule,
			"override_first_period_amount": row.override_first_period_amount,
			"override_currency": row.override_currency,
		}
	return None


# Journey statuses where seals are physically tagged and out in the field —
# used to count a customer's currently-leased seals for Extra Billing (Scenario
# 6). Draft/pre-tagging and Completed/Cancelled journeys are excluded: leased
# seals are those actively deployed beyond the customer's owned pool. This is
# a *sibling* filter only — see Seal Journey._leased_seal_count, which uses it
# to find which of a customer's OTHER journeys are concurrently occupying
# seals right now. It must never gate whether *this* journey's own charge is
# computed — see BILLABLE_JOURNEY_STATUSES below for that.
ACTIVE_JOURNEY_STATUSES = (
	"Tagged",
	"Post-Tagging",
	"Ready for Journey",
	"In Transit",
	"Arrived",
	"Untagging In Progress",
)

# Statuses in which a journey's OWN Extra Billing charge (Scenario 6) is
# computed and, crucially, kept once set — see Seal Journey.set_extra_billing.
# Untagging finishes with a real doc.save() (complete_untagging), and
# Completed is reached afterwards via a raw db.set_value (no recompute), so
# both must be included here or the charge is wiped to zero during the
# journey's own routine completion, before it's ever billed — even though the
# seal genuinely was leased beyond the customer's base while the journey was
# active. ACTIVE_JOURNEY_STATUSES intentionally excludes these two because a
# journey that has already returned its seal shouldn't count against a LATER
# journey's cumulative base usage — that's a different question from whether
# THIS journey's own already-earned charge should survive.
BILLABLE_JOURNEY_STATUSES = ACTIVE_JOURNEY_STATUSES + ("Untagged", "Completed")


def resolve_customer_extra_billing(customer, on_date=None):
	"""Return the customer's active, date-valid Extra Billing (Scenario 6)
	leasing agreement, or None. Scenario 6 layers an *additional*, per-journey,
	day-based leasing rate on top of a customer's committed base seat count —
	this is the separate ``is_extra_billing=1`` Customer Billing Assignment
	(see current_customers.set_customer_extra_billing). ``base_seal_count`` is
	that committed base: ``owned_seal_count`` for an outright-purchase customer
	(Scenario 5), or their current Scenario 4 lease subscription's seat count
	otherwise — only seals beyond that base are billed on the extra rule.
	Returns ``{"billing_rule": name, "base_seal_count": int}`` or None."""
	if not customer:
		return None

	on_date = getdate(on_date) if on_date else getdate(nowdate())

	rows = frappe.get_all(
		"Customer Billing Assignment",
		filters={
			"assignment_type": "Customer",
			"customer": customer,
			"active": 1,
			"is_extra_billing": 1,
		},
		fields=["billing_rule", "effective_from", "effective_to"],
		order_by="modified desc",
	)
	for row in rows:
		if not row.billing_rule:
			continue
		if not _date_valid(row.effective_from, row.effective_to, on_date):
			continue
		if not _rule_is_usable(row.billing_rule):
			continue

		primary = frappe.db.get_value(
			"Customer Billing Assignment",
			{"assignment_type": "Customer", "customer": customer, "active": 1, "is_extra_billing": 0},
			["outright_purchase", "owned_seal_count"],
			order_by="priority desc, modified desc",
			as_dict=True,
		)
		if primary and cint(primary.outright_purchase):
			base_seal_count = cint(primary.owned_seal_count)
		else:
			# Not outright — the committed base is whatever they're already
			# leasing under Scenario 4 (lazy import: seal_lease_billing
			# imports current_customers, which would cycle back here if this
			# were a module-level import).
			from tnt_seal_management.tnt_seal_management.api.seal_lease_billing import (
				LEASE_ITEM,
				_get_subscription_line_info,
			)

			base_seal_count = cint(_get_subscription_line_info(customer, LEASE_ITEM)["seal_count"])

		return {"billing_rule": row.billing_rule, "base_seal_count": base_seal_count}
	return None


def apply_billing_overrides(rule, resolved):
	"""Merge a per-customer Rate/Currency override onto ``rule`` (a dict/doc
	with Seal Billing Rate fields) in place. Only Rate (first_period_amount)
	and Currency are overridable — Subscription's flat recurring rate model
	doesn't expose First Period Days/Extra Day Rate for per-customer editing
	(see the Set Billing modal). Scoped to Subscription rules only: Leasing
	already bills off the customer's own fully private rate, so an override
	left over from a prior Subscription assignment must never silently apply
	to it.

	override_first_period_amount is a Currency field — Frappe hard-codes every
	Currency/Float/Percent column as NOT NULL DEFAULT 0, so it can never
	actually be empty once an assignment row exists; nearly every assignment
	sits at its untouched default of 0.0. Checking "not in (None, '')" was
	therefore always true and silently zeroed first_period_amount for almost
	every Subscription customer. A positive value is the only override we can
	reliably tell apart from "unset" — matching the field's own description
	("leave blank to bill at the shared rule's own Rate")."""
	if rule.get("billing_type") == "Leasing":
		return
	if flt(resolved.get("override_first_period_amount")) > 0:
		rule["first_period_amount"] = resolved["override_first_period_amount"]
	if resolved.get("override_currency"):
		rule["currency"] = resolved["override_currency"]


def _global_default_rule():
	return frappe.db.get_value(
		"Seal Billing Rate",
		{"is_global_default": 1, "active": 1, "approval_status": "Approved"},
		"name",
	)


def _rule_is_usable(rule_name):
	rule = frappe.db.get_value(
		"Seal Billing Rate",
		rule_name,
		["active", "approval_status"],
		as_dict=True,
	)
	if not rule or not rule.active:
		return False
	# A rule pending (re-)approval by Finance cannot be used for
	# billing, even if a customer already has an active assignment pointing to
	# it — e.g. its terms were edited after approval and reset to Pending.
	return rule.approval_status == "Approved"


def _date_valid(effective_from, effective_to, on_date):
	on_date = getdate(on_date)
	if effective_from and getdate(effective_from) > on_date:
		return False
	if effective_to and getdate(effective_to) < on_date:
		return False
	return True


# ---------------------------------------------------------------------------
# Calculation
# ---------------------------------------------------------------------------

def compute_billing_amount(rule, total_days, seal_count=1, elapsed_hours=None):
	"""Apply the single normalized billing formula. ``rule`` is a dict/doc with
	first_period_days/first_period_amount/extra_day_rate (+ name/billing_period_type/
	currency). ``total_days`` is the inclusive billable day count.

	Billing is per seal: the formula yields the charge for a single seal
	(``per_seal_amount``), and ``total_amount`` multiplies that by ``seal_count``
	— a journey can carry several seals and each is billed. The breakdown fields
	(first_period_amount, extra_day_rate, extra_day_amount) stay per-seal.

	An Hourly rule (billing_period_type "Hourly") covers its first
	``first_period_hours`` with first_period_amount and bills every started hour
	past that at ``extra_hour_rate``, kept the same way as a Daily overrun below.

	A Daily rule (billing_period_type "Daily", first period = 24 hrs per day) with
	an ``extra_hour_rate`` bills what runs past the first period by the hour
	instead of by the day. ``elapsed_hours`` is the journey's real duration; when
	unknown it is ``total_days * 24``. Each started hour counts. The charge is kept
	in extra_day_amount (so totals, Sales Orders and reports stay correct);
	extra_days is the overrun rounded up to started days, extra_day_rate the
	resulting per-day average, and extra_hours / extra_hour_rate carry the hourly
	detail."""
	first_period_days = cint(rule.get("first_period_days"))
	first_period_amount = flt(rule.get("first_period_amount"))
	extra_day_rate = flt(rule.get("extra_day_rate"))
	total_days = cint(total_days)
	seal_count = max(cint(seal_count), 1)

	# A Non-Flat Rate Subscription has no Extra Day Rate: running into another
	# period extends the contract, so each started period past the first is
	# billed as a full renewal (30 days = 3,000 → a 31-day journey is 6,000
	# per seal). extra_days keeps the raw overrun; extra_day_amount carries
	# the renewal periods' charge so Normal + Extra still sum to the total.
	is_period_subscription = (
		rule.get("billing_type") == "Subscription"
		and rule.get("rate_type") == "Non-Flat Rate"
		and first_period_days > 0
	)

	if total_days <= first_period_days:
		extra_days = 0
		extra_day_amount = 0.0
		per_seal_amount = first_period_amount
	elif is_period_subscription:
		extra_days = total_days - first_period_days
		extra_day_rate = 0.0
		extra_day_amount = math.ceil(extra_days / first_period_days) * first_period_amount
		per_seal_amount = first_period_amount + extra_day_amount
	else:
		extra_days = total_days - first_period_days
		extra_day_amount = extra_days * extra_day_rate
		per_seal_amount = first_period_amount + extra_day_amount

	extra_hours = 0
	extra_hour_rate = flt(rule.get("extra_hour_rate"))
	first_period_hours = cint(rule.get("first_period_hours"))
	if rule.get("billing_period_type") == "Hourly" and first_period_hours > 0:
		# Hourly: the first period is first_period_hours, and each started hour
		# past it is charged at extra_hour_rate (even at a rate of 0 — the day
		# and renewal math above never applies to an Hourly rule).
		hours = flt(elapsed_hours) if elapsed_hours is not None else total_days * 24
		extra_hours = max(math.ceil(hours - first_period_hours), 0)
		extra_days = math.ceil(extra_hours / 24)
		extra_day_amount = extra_hours * extra_hour_rate
		extra_day_rate = extra_day_amount / extra_days if extra_days else 0.0
		per_seal_amount = first_period_amount + extra_day_amount
	elif rule.get("billing_period_type") == "Daily" and extra_hour_rate > 0 and first_period_days > 0:
		hours = flt(elapsed_hours) if elapsed_hours is not None else total_days * 24
		extra_hours = max(math.ceil(hours - first_period_days * 24), 0)
		extra_days = math.ceil(extra_hours / 24)
		extra_day_amount = extra_hours * extra_hour_rate
		extra_day_rate = extra_day_amount / extra_days if extra_days else 0.0
		per_seal_amount = first_period_amount + extra_day_amount
	else:
		extra_hour_rate = 0.0

	total_amount = per_seal_amount * seal_count

	return {
		"billing_rule": rule.get("name"),
		"billing_period_type": rule.get("billing_period_type"),
		"currency": rule.get("currency"),
		"billable_days": total_days,
		"first_period_days": first_period_days,
		"first_period_amount": first_period_amount,
		"extra_days": extra_days,
		"extra_day_rate": extra_day_rate,
		"extra_day_amount": extra_day_amount,
		"first_period_hours": first_period_hours if rule.get("billing_period_type") == "Hourly" else 0,
		"extra_hours": extra_hours,
		"extra_hour_rate": extra_hour_rate,
		"seal_count": seal_count,
		"per_seal_amount": per_seal_amount,
		"total_amount": total_amount,
	}


def get_billable_days(start_date, return_date):
	"""Inclusive whole-day count between two dates: Jun 1 -> Jun 10 = 10 days."""
	if getdate(return_date) < getdate(start_date):
		frappe.throw(_("Return Date cannot be before Start Date."))
	return date_diff(return_date, start_date) + 1


@frappe.whitelist()
def calculate_billing(customer, start_date, return_date=None, on_date=None, seal_count=1):
	"""Resolve the applicable rule for ``customer`` and compute the charge over
	``start_date`` -> ``return_date`` (inclusive). When ``return_date`` is not yet
	known the result is left ``pending`` (no amount). ``on_date`` controls which
	rule version applies and defaults to ``start_date``. ``seal_count`` bills each
	seal on the journey (per-seal charging)."""
	if not start_date:
		frappe.throw(_("Start Date is required to calculate billing."))

	resolved = resolve_customer_billing(customer, on_date or start_date)
	rule_name = resolved["billing_rule"]
	if not rule_name:
		return {"billing_rule": None, "status": "no_rule", "total_amount": 0}

	rule = frappe.db.get_value(
		"Seal Billing Rate",
		rule_name,
		[
			"name",
			"billing_type",
			"rate_type",
			"billing_period_type",
			"currency",
			"first_period_days",
			"first_period_amount",
			"extra_day_rate",
			"extra_hour_rate",
			"first_period_hours",
		],
		as_dict=True,
	)
	apply_billing_overrides(rule, resolved)

	if not return_date:
		# Final billing needs a return date; surface the rule but keep it pending.
		result = compute_billing_amount(rule, 0, seal_count)
		result.update({"status": "pending", "billable_days": None, "total_amount": None})
		return result

	billable_days = get_billable_days(start_date, return_date)
	result = compute_billing_amount(rule, billable_days, seal_count)
	result["status"] = "final"
	return result
