# Copyright (c) 2026, teamweb and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, cstr, date_diff, flt, getdate, now_datetime, nowdate

# Default number of days a fixed contract period covers.
PERIOD_TYPE_DAYS = {
	"Daily": 1,
	"Weekly": 7,
	"Bi-Weekly": 14,
	"Monthly": 30,
	"Quarterly": 90,
	"Semi-Annually": 180,
	"Annually": 365,
}

# Hourly rules price a first period of N hours (first_period_hours) plus an
# Extra Hour Rate for each started hour past it. first_period_days is kept as
# the whole days those hours span, for everything that still reasons in days.
HOURLY = "Hourly"


def days_spanned_by_hours(hours):
	"""Whole days a first period of ``hours`` spans: 6 hrs = 1, 30 hrs = 2."""
	hours = cint(hours)
	return max(-(-hours // 24), 1) if hours > 0 else 0


# Finance (Finance PCB) approves billing rules: whoever sets a customer's
# billing can approve it themselves.
BILLING_APPROVER_ROLE = "Finance PCB"

# A change to any of these fields on an already-Approved rule means the terms
# Finance signed off on no longer hold — the rule must be
# re-approved before it can be used again. See validate_approval_status().
APPROVAL_WATCHED_FIELDS = (
	"billing_type",
	"journey_type",
	"active",
	"currency",
	"billing_period_type",
	"is_global_default",
	"period_from_date",
	"period_to_date",
	"first_period_days",
	"first_period_hours",
	"first_period_amount",
	"extra_day_rate",
	"extra_hour_rate",
	# Per-seal rates are prices like any other term here, so re-pricing them on
	# an already-approved rule sends it back for approval too.
	"owned_rate_per_seal",
	"lease_rate_per_seal",
)

# The priced terms of a customer's rate: an Import/Export (International) rate
# whose terms all match its approved Local rate needs no approval of its own.
TERM_FIELDS = (
	"billing_type",
	"rate_type",
	"computation_method",
	"billing_period_type",
	"first_period_days",
	"first_period_hours",
	"first_period_amount",
	"extra_day_rate",
	"extra_hour_rate",
	"currency",
	"owned_rate_per_seal",
	"lease_rate_per_seal",
)
_NUMERIC_TERMS = {"first_period_days", "first_period_hours", "first_period_amount", "extra_day_rate", "extra_hour_rate", "owned_rate_per_seal", "lease_rate_per_seal"}
SAME_AS_LOCAL_REMARK = "Same terms as the approved Local rate"


def _same_terms(a, b):
	return all(
		flt(a.get(f)) == flt(b.get(f)) if f in _NUMERIC_TERMS else cstr(a.get(f)) == cstr(b.get(f))
		for f in TERM_FIELDS
	)


def _approved_local_with_same_terms(doc):
	"""The approved Local rate an Import/Export rate shares its name and every
	term with, or None."""
	if doc.journey_type != "Import/Export" or not doc.billing_rule_name or not cint(doc.active):
		return None
	for local in frappe.get_all(
		"Seal Billing Rate",
		filters={"billing_rule_name": doc.billing_rule_name, "name": ["!=", doc.name or ""], "approval_status": "Approved", "active": 1},
		fields=["name", "journey_type", *TERM_FIELDS],
	):
		if (local.journey_type or "Local") == "Local" and _same_terms(doc, local):
			return local.name
	return None


def latest_local_rate(billing_rule_name, approval_status=None):
	"""The newest active Local rate under a customer's rule name, or None."""
	filters = {"billing_rule_name": billing_rule_name, "journey_type": ["!=", "Import/Export"], "active": 1}
	if approval_status:
		filters["approval_status"] = approval_status
	rows = frappe.get_all(
		"Seal Billing Rate", filters=filters, fields=["name", *TERM_FIELDS], order_by="creation desc", limit=1
	)
	return rows[0] if rows else None


class SealBillingRate(Document):
	def validate(self):
		self.set_period_days_from_range()
		self.validate_pricing()
		self.validate_single_global_default()
		self.validate_approval_status()
		self.set_own_terms()
		self.approve_if_same_as_local()

	def set_own_terms(self):
		"""An International rate follows its Local rate until someone saves it with
		different terms; saving it with the Local terms makes it follow again.
		Saves that leave the terms alone keep whatever the checkbox says."""
		if self.journey_type != "Import/Export":
			self.own_terms = 0
			return
		if self.flags.following_local:
			return
		previous = self.get_doc_before_save()
		if previous and _same_terms(previous, self):
			return
		local = latest_local_rate(self.billing_rule_name)
		self.own_terms = 0 if local and _same_terms(self, local) else 1

	def approve_if_same_as_local(self):
		"""An Import/Export rate with the same terms as its approved Local rate is
		approved with it; any differing term leaves it for Finance to approve."""
		if self.flags.approval_action or self.approval_status == "Approved":
			return
		if _approved_local_with_same_terms(self):
			self.approval_status = "Approved"
			self.approved_by = frappe.session.user
			self.approved_on = now_datetime()
			self.approval_remarks = SAME_AS_LOCAL_REMARK

	def on_update(self):
		if self.approval_status == "Pending Approval" and self.has_value_changed("approval_status"):
			_notify_approvers_pending(self)

	def set_period_days_from_range(self):
		"""Derive first_period_days from the period type. For Date Range, use the
		inclusive span between the two dates — the dates are only a calculator for
		the day count, the billing engine still consumes first_period_days alone.
		For Days, keep the user-entered value.
		For other period types, use the standard day count for that period.

		Leasing rules skip all of this — they're a private contract with
		first_period_days entered directly, no period type or date range.
		Every Subscription rule (Flat or Non-Flat Rate) derives it from the
		period type, same as the Set Billing modal's Frequency; Custom, like
		Days, keeps the entered value."""
		if self.billing_period_type == HOURLY:
			self.first_period_days = days_spanned_by_hours(self.first_period_hours)
			return
		self.first_period_hours = 0

		if self.billing_type == "Leasing":
			return

		if self.billing_period_type == "Date Range":
			if not self.period_from_date or not self.period_to_date:
				frappe.throw(_("Period From Date and Period To Date are required for a Date Range period."))
			if getdate(self.period_to_date) < getdate(self.period_from_date):
				frappe.throw(_("Period To Date cannot be before Period From Date."))
			self.first_period_days = date_diff(self.period_to_date, self.period_from_date) + 1
			return

		if self.billing_period_type in ("Days", "Custom"):
			return

		mapped = PERIOD_TYPE_DAYS.get(self.billing_period_type)
		if mapped:
			self.first_period_days = mapped

	def validate_pricing(self):
		if self.billing_period_type == HOURLY:
			if cint(self.first_period_hours) <= 0:
				frappe.throw(_("First Period Hours must be greater than 0."))
			if self.computation_method == "Compound":
				frappe.throw(_("An Hourly rule can't use Compound computation: Compound pools days, not hours."))
		if cint(self.first_period_days) <= 0:
			frappe.throw(_("First Period Days must be greater than 0."))
		if flt(self.first_period_amount) < 0:
			frappe.throw(_("First Period Amount cannot be negative."))
		if flt(self.extra_day_rate) < 0:
			frappe.throw(_("Extra Day Rate cannot be negative."))
		if flt(self.extra_hour_rate) < 0:
			frappe.throw(_("Extra Hour Rate cannot be negative."))

	def validate_single_global_default(self):
		if self.billing_type == "Leasing":
			# Leasing is a private, per-customer contract — never a fallback default.
			self.is_global_default = 0
			return

		if not self.is_global_default:
			return

		other = frappe.db.get_value(
			"Seal Billing Rate",
			{"is_global_default": 1, "name": ["!=", self.name]},
			"name",
		)
		if other:
			frappe.throw(
				_("{0} is already the global default billing rule. Only one is allowed.").format(
					frappe.bold(other)
				)
			)

	def validate_approval_status(self):
		"""New Subscription rules start Pending Approval. Any edit to the watched
		terms on an already-Approved rule resets it back to Pending Approval — the
		Finance must sign off on the terms actually in effect. The
		approve/reject whitelisted actions set flags.approval_action so their own
		save() doesn't trigger this reset.

		Leasing rules are private, per-customer contracts entered directly by
		Finance in the Set Billing modal (see
		current_customers._upsert_customer_leasing_rule) but are now subject to
		this same approval process: a new leasing rule starts Pending Approval and
		any edit to an approved one's terms resets it back to Pending, exactly like
		a shared Subscription rate card."""

		if self.is_new():
			if not self.approval_status:
				self.approval_status = "Pending Approval"
			return

		if self.flags.approval_action:
			return

		previous = self.get_doc_before_save()
		if not previous:
			return

		# Saving a Rejected rule again (Finance revising the billing after a
		# rejection) resubmits it for approval.
		if previous.approval_status == "Rejected":
			self.approval_status = "Pending Approval"
			self.approved_by = None
			self.approved_on = None
			return

		if previous.approval_status != "Approved":
			return

		if any(frappe.utils.cstr(previous.get(f)) != frappe.utils.cstr(self.get(f)) for f in APPROVAL_WATCHED_FIELDS):
			self.approval_status = "Pending Approval"
			self.approved_by = None
			self.approved_on = None
			self.approval_remarks = None


def can_approve_billing_rules(user=None):
	user = user or frappe.session.user
	roles = set(frappe.get_roles(user))
	return user == "Administrator" or "System Manager" in roles or BILLING_APPROVER_ROLE in roles


def _ensure_billing_approver_role():
	if not can_approve_billing_rules():
		frappe.throw(
			_("Only Finance can approve or reject billing rules."),
			title=_("Insufficient Permission"),
		)


@frappe.whitelist()
def approve_seal_billing_rate(name, remarks=None):
	_ensure_billing_approver_role()
	doc = frappe.get_doc("Seal Billing Rate", name)
	if doc.approval_status == "Approved":
		return doc.as_dict()

	doc.flags.approval_action = True
	doc.approval_status = "Approved"
	doc.approved_by = frappe.session.user
	doc.approved_on = now_datetime()
	doc.approval_remarks = remarks or None
	# billing_type's Select options only list "Subscription" — Leasing rules are
	# a deliberate exception written through frappe.flags.in_import (see
	# current_customers._upsert_customer_leasing_rule) since they're created
	# outside this doctype's form. Re-saving one here needs the same bypass.
	frappe.flags.in_import = True
	try:
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.in_import = False
	approve_matching_import_export(doc)
	sync_import_export_with_local(doc)
	_activate_replacement_assignments(doc)
	frappe.db.commit()
	_notify_rule_owner_decision(doc, approved=True)
	return doc.as_dict()


def _activate_replacement_assignments(rule):
	"""A billing change waits beside the current assignment until Finance approves
	its rule (see current_customers._upsert_customer_assignment). On approval it
	takes over at the moment of approval: journeys that started before it keep the
	old terms (even earlier the same day), the next journey to start bills on the
	new ones. (Seat fees are different:
	they are paid in advance and change on the paid-through date — see
	api.seal_lease_billing._line_or_schedule.)"""
	assignments = frappe.get_all(
		"Customer Billing Assignment",
		filters={"billing_rule": rule.name, "replaces_assignment": ["is", "set"], "active": 1},
		fields=["name", "replaces_assignment", "effective_from"],
	)
	for row in assignments:
		start = getdate(nowdate())
		if row.effective_from and getdate(row.effective_from) > start:
			start = getdate(row.effective_from)

		now = now_datetime()
		# Approved today: the cut-off is this moment, so both assignments cover today
		# and the journey's start time picks between them. A start date in the future
		# (picked in the modal) is a plain date boundary.
		same_day = start == getdate(nowdate())
		old_end = frappe.db.get_value("Customer Billing Assignment", row.replaces_assignment, "effective_to")
		old_values = {}
		if same_day:
			old_values["superseded_on"] = now
		if not old_end or getdate(old_end) >= start:
			old_values["effective_to"] = start if same_day else add_days(start, -1)
		# modified is left alone on the old one so the newest assignment still sorts first.
		if old_values:
			frappe.db.set_value(
				"Customer Billing Assignment", row.replaces_assignment, old_values, update_modified=False
			)
		frappe.db.set_value(
			"Customer Billing Assignment",
			row.name,
			{"effective_from": start, "replaces_assignment": None, "activated_on": now if same_day else None},
		)


def _drop_replacement_assignments(rule_name):
	"""Finance rejected the rule of a pending billing change: the change never
	happens and the current assignment carries on."""
	for name in frappe.get_all(
		"Customer Billing Assignment",
		filters={"billing_rule": rule_name, "replaces_assignment": ["is", "set"]},
		pluck="name",
	):
		frappe.delete_doc("Customer Billing Assignment", name, ignore_permissions=True, force=True)


def approve_matching_import_export(local_doc):
	"""Local rate just approved: approve its pending Import/Export sibling(s)
	whose terms are the same."""
	if (local_doc.journey_type or "Local") != "Local" or not local_doc.billing_rule_name:
		return []
	approved = []
	for name in frappe.get_all(
		"Seal Billing Rate",
		filters={"billing_rule_name": local_doc.billing_rule_name, "journey_type": "Import/Export",
			"approval_status": ["!=", "Approved"], "active": 1},
		pluck="name",
	):
		doc = frappe.get_doc("Seal Billing Rate", name)
		if not _same_terms(doc, local_doc):
			continue
		doc.flags.approval_action = True
		doc.approval_status = "Approved"
		doc.approved_by = frappe.session.user
		doc.approved_on = now_datetime()
		doc.approval_remarks = SAME_AS_LOCAL_REMARK
		frappe.flags.in_import = True
		try:
			doc.save(ignore_permissions=True)
		finally:
			frappe.flags.in_import = False
		approved.append(name)
	return approved


def sync_import_export_with_local(local_doc):
	"""Local rate just approved: copy its terms onto the Import/Export sibling(s)
	still following it, approved along with it. Run at approval, not on save, so
	International never bills on terms Finance hasn't approved for Local."""
	if (local_doc.journey_type or "Local") != "Local" or not local_doc.billing_rule_name:
		return []
	synced = []
	for name in frappe.get_all(
		"Seal Billing Rate",
		filters={"billing_rule_name": local_doc.billing_rule_name, "journey_type": "Import/Export",
			"own_terms": 0, "active": 1},
		pluck="name",
	):
		doc = frappe.get_doc("Seal Billing Rate", name)
		if _same_terms(doc, local_doc) and doc.approval_status == "Approved":
			continue
		for field in TERM_FIELDS:
			doc.set(field, local_doc.get(field))
		doc.flags.approval_action = True
		doc.flags.following_local = True
		doc.approval_status = "Approved"
		doc.approved_by = frappe.session.user
		doc.approved_on = now_datetime()
		doc.approval_remarks = SAME_AS_LOCAL_REMARK
		frappe.flags.in_import = True
		try:
			doc.save(ignore_permissions=True)
		finally:
			frappe.flags.in_import = False
		synced.append(name)
	return synced


def _rule_summary_lines(doc):
	return [
		_("Billing Rule: {0}").format(doc.billing_rule_name or doc.name),
		_("Billing Type: {0}").format(doc.billing_type or "-"),
		_("First Period: {0} for {1} days").format(
			frappe.utils.fmt_money(doc.first_period_amount, currency=doc.currency), doc.first_period_days or "-"
		),
		_("Extra Day Rate: {0}").format(frappe.utils.fmt_money(doc.extra_day_rate, currency=doc.currency)),
	]


def _notify_approvers_pending(doc):
	"""Ask Finance to sign off on a new billing rule, or on an approved one whose
	terms just changed, via desk notification and email. Whoever saved it is left
	out: they can approve it straight away."""
	from tnt_seal_management.tnt_seal_management.api.notifications import (
		get_users_with_role,
		notify_users,
	)

	lines = [
		_("A billing rule is awaiting your approval. Bookings for customers on it cannot be approved by Finance until it is."),
		*_rule_summary_lines(doc),
	]
	lines.extend(_blocked_booking_lines(doc))
	notify_users(
		[u for u in get_users_with_role(BILLING_APPROVER_ROLE) if u[0] != frappe.session.user],
		_("Billing Rule Awaiting Approval: {0}").format(doc.billing_rule_name or doc.name),
		"<br>".join(str(line) for line in lines),
		document_type="Seal Billing Rate",
		document_name=doc.name,
		link=f"/app/seal-billing-rate/{doc.name}",
	)


def _blocked_booking_lines(doc):
	"""Links to the tagging bookings waiting on Finance whose customer is on this
	rule (by its own assignment or its customer group's), so the approver can open
	the booking straight from the email. Best effort: never breaks the save."""
	try:
		assignments = frappe.get_all(
			"Customer Billing Assignment",
			filters={"billing_rule": doc.name, "active": 1},
			fields=["customer", "customer_group"],
		)
		customers = {a.customer for a in assignments if a.customer}
		groups = [a.customer_group for a in assignments if a.customer_group]
		if groups:
			customers.update(frappe.get_all("Customer", filters={"customer_group": ["in", groups]}, pluck="name"))
		if not customers:
			return []
		bookings = frappe.get_all(
			"Tagging Booking",
			filters={"client_name": ["in", list(customers)], "booking_status": "Pending Finance PCB Approval"},
			fields=["name", "client_name"],
			order_by="creation desc",
			limit=20,
		)
	except Exception:
		frappe.log_error(title="TNT Notify", message=frappe.get_traceback())
		return []

	if not bookings:
		return []
	lines = [_("Tagging bookings waiting on this rule:")]
	for b in bookings:
		url = frappe.utils.get_url_to_form("Tagging Booking", b.name)
		lines.append(f'<a href="{url}">{b.name}</a> - {frappe.utils.escape_html(b.client_name or "")}')
	return lines


def _notify_rule_owner_decision(doc, approved, remarks=None):
	"""Tell whoever created the billing rule how Finance ruled."""
	from tnt_seal_management.tnt_seal_management.api.notifications import notify_users

	user = doc.owner
	if not user or user == frappe.session.user or not frappe.db.get_value("User", user, "enabled"):
		return

	verdict = _("approved") if approved else _("rejected")
	lines = [_("Finance {0} this billing rule.").format(verdict), *_rule_summary_lines(doc)]
	if (remarks or "").strip():
		lines.append(_("Remarks: {0}").format(remarks.strip()))
	if not approved:
		lines.append(_("Revise the rule's terms to send it for approval again."))

	email = frappe.db.get_value("User", user, "email")
	notify_users(
		[(user, email or user)],
		_("Billing Rule {0}: {1}").format(_("Approved") if approved else _("Rejected"), doc.billing_rule_name or doc.name),
		"<br>".join(str(line) for line in lines),
		document_type="Seal Billing Rate",
		document_name=doc.name,
		link=f"/app/seal-billing-rate/{doc.name}",
	)


def _reenable_customers_pending_on_rule(rule_name):
	"""LEGACY — no longer called: Customer.disabled is not a billing gate any more
	(pending billing is enforced when Finance approves a booking). Kept only for
	old patches that import it.

	Customer.disabled is set to 1 by current_customers.set_customer_billing /
	set_customer_extra_billing whenever billing is (re)assigned, as a gate that
	holds until Finance signs off. Once this rule is approved,
	re-enable every customer whose assignment points at it — unless that
	customer has another active assignment (primary or extra-billing) still
	sitting on a not-yet-approved rule, in which case they stay disabled."""
	customers = set(
		frappe.get_all(
			"Customer Billing Assignment",
			filters={"assignment_type": "Customer", "billing_rule": rule_name, "active": 1},
			pluck="customer",
		)
	)

	# The Import/Export rate set has no assignment of its own (see
	# current_customers._upsert_customer_*_rule — only Local gets one), so
	# approving THAT rule would otherwise never reach the customer it
	# belongs to via the lookup above. Reverse its private
	# "<Customer Name> BR" name (current_customers._customer_rule_name) back
	# to the customer directly.
	rule = frappe.db.get_value(
		"Seal Billing Rate", rule_name, ["billing_rule_name", "journey_type"], as_dict=True
	)
	if rule and rule.journey_type == "Import/Export" and (rule.billing_rule_name or "").endswith(" BR"):
		owner = frappe.db.get_value("Customer", {"customer_name": rule.billing_rule_name[: -len(" BR")]}, "name")
		if owner:
			customers.add(owner)

	for customer in customers:
		if _customer_billing_fully_approved(customer):
			frappe.db.set_value("Customer", customer, "disabled", 0)


def _customer_billing_fully_approved(customer):
	rule_names = frappe.get_all(
		"Customer Billing Assignment",
		filters={"assignment_type": "Customer", "customer": customer, "active": 1},
		pluck="billing_rule",
	)
	rule_names = {r for r in rule_names if r}

	# The Import/Export rate set is a private sibling rule with no assignment
	# of its own (see current_customers._upsert_customer_*_rule — only Local
	# gets a Customer Billing Assignment), so it's invisible to the lookup
	# above. Include it here too, by the same (name, journey_type) it's
	# findable by, or a customer with a pending Import/Export rate would be
	# wrongly treated as fully approved.
	from tnt_seal_management.tnt_seal_management.api.current_customers import (
		JOURNEY_TYPE_IMPORT_EXPORT,
		_customer_rule_name,
	)

	customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	alt_rule = frappe.db.get_value(
		"Seal Billing Rate",
		{
			"billing_rule_name": _customer_rule_name(customer_name),
			"journey_type": JOURNEY_TYPE_IMPORT_EXPORT,
			"active": 1,
		},
		"name",
	)
	if alt_rule:
		rule_names.add(alt_rule)

	if not rule_names:
		return True

	statuses = frappe.get_all(
		"Seal Billing Rate",
		filters={"name": ["in", list(rule_names)]},
		pluck="approval_status",
	)
	return all(status == "Approved" for status in statuses)


@frappe.whitelist()
def reject_seal_billing_rate(name, remarks=None):
	_ensure_billing_approver_role()
	doc = frappe.get_doc("Seal Billing Rate", name)
	doc.flags.approval_action = True
	doc.approval_status = "Rejected"
	doc.approved_by = frappe.session.user
	doc.approved_on = now_datetime()
	doc.approval_remarks = remarks
	# See approve_seal_billing_rate: Leasing rules need the same
	# in_import bypass to re-save past the Subscription-only options check.
	frappe.flags.in_import = True
	try:
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.in_import = False
	_drop_replacement_assignments(doc.name)
	frappe.db.commit()
	_notify_rule_owner_decision(doc, approved=False, remarks=remarks)
	return doc.as_dict()
