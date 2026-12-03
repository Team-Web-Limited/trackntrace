# Copyright (c) 2026, teamweb and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt
from frappe.utils.data import cstr
from frappe.utils import get_datetime, getdate, now_datetime, today
from frappe.desk.search import validate_and_sanitize_search_inputs

from tnt_seal_management.tnt_seal_management.api.geofence_arrivals import arrival_queue_journey_names
from tnt_seal_management.tnt_seal_management.billing import (
	ACTIVE_JOURNEY_STATUSES,
	BILLABLE_JOURNEY_STATUSES,
	apply_billing_overrides,
	compute_billing_amount,
	resolve_customer_billing,
	resolve_customer_extra_billing,
)
from tnt_seal_management.tnt_seal_management.api.seal_lease_billing import (
	customer_has_seat_subscription,
)

# Statuses the billing engine must not overwrite — they are set by a human /
# finance action and represent a finalized state.
TERMINAL_BILLING_STATUSES = ("Billed", "Cancelled")

FLOW_CONFIRMATION_FIELDS = ("untagging_confirmation", "seal_unlocked_confirmation")
ARRIVAL_CONFIRMATION_FIELDS = ("arrival_remarks",)
_ARRIVAL_FIELD_LABELS = {
	"untagging_confirmation": "Untagging Confirmation",
	"seal_unlocked_confirmation": "Seal Unlocked Confirmation",
	"arrival_remarks": "Arrival Remarks",
}

DEFAULT_PRE_TAGGING_CHECKLIST_ITEMS = [
	"Confirm seal device is physically available",
	"Inspect seal body for visible damage",
	"Verify battery level is sufficient",
	"Confirm assigned vehicle details are correct",
	"Capture pre-tagging photo evidence",
]


def _format_duration(total_seconds):
	"""Human-readable elapsed time for days_taken_display: hours while under a
	full day, otherwise whole days plus any leftover hours."""
	hours = total_seconds / 3600
	if hours < 24:
		return _("{0} hrs").format(flt(hours, 1))

	days = int(hours // 24)
	remaining_hours = flt(hours % 24, 1)
	day_label = _("day") if days == 1 else _("days")
	if remaining_hours <= 0:
		return f"{days} {day_label}"
	return _("{0} {1} {2} hrs").format(days, day_label, remaining_hours)


class SealJourney(Document):
	def before_insert(self):
		self.ensure_pre_tagging_checklist()

	def onload(self):
		self.refresh_mirror_fields()
		self.refresh_pre_tagging_mirror()

	def validate(self):
		self.set_days_taken()
		self.set_billing()
		self.enforce_arrival_field_locks()
		self.enforce_untagging_irreversible()

	def refresh_mirror_fields(self):
		"""Re-pull the detail (mirror) fields from the source chain every time the
		journey is opened, so the form always reflects the latest source values even
		when no status transition has fired. Applies values to the in-memory doc
		(for display) and persists them without bumping ``modified`` so it never
		triggers a timestamp conflict on the next save. Never touches
		``journey_status`` or the child tables — same contract as
		``sync_seal_journey_mirror``."""
		if self.is_new():
			return

		values = resolve_seal_journey_mirror_values(self.name)
		if not values:
			return

		changed = {}
		for field, value in values.items():
			if self.get(field) != value:
				self.set(field, value)
				changed[field] = value

		if changed:
			frappe.db.set_value("Seal Journey", self.name, changed, update_modified=False)

	def refresh_pre_tagging_mirror(self):
		if not self.journey_request:
			return
		snapshot = resolve_pre_tagging_snapshot(self.journey_request)
		if snapshot:
			apply_pre_tagging_snapshot(self, snapshot)

	def ensure_pre_tagging_checklist(self):
		if self.pre_tagging_checklist:
			return

		for item in get_pre_tagging_checklist_items():
			self.append("pre_tagging_checklist", {"checklist_item": item, "completed": 0})

	def set_days_taken(self):
		"""Elapsed days from journey start to completion — or, before completion
		is known, to arrival. This lets the figure mean something as soon as the
		seal is confirmed unlocked at arrival (confirm_arrival sets
		arrival_date_time), rather than sitting at 0 until the journey fully
		closes out at seal return.

		days_taken stays a decimal-days Float — billing/overdue comparisons
		(see journey_monitoring._attach_longer_in_journey) read it as such.
		days_taken_display is a separate human-readable string that switches to
		hours while the journey hasn't filled a full day yet, e.g. "10.6 hrs"
		instead of an opaque "0.44"."""
		end = self.completion_date_time or self.arrival_date_time
		if not self.journey_start_date_time or not end:
			self.days_taken = 0
			self.days_taken_display = ""
			return

		start = get_datetime(self.journey_start_date_time)
		end_dt = get_datetime(end)
		if end_dt < start:
			self.days_taken = 0
			self.days_taken_display = ""
			return

		total_seconds = (end_dt - start).total_seconds()
		self.days_taken = flt(total_seconds / 86400, 2)
		self.days_taken_display = _format_duration(total_seconds)

	def set_billing(self):
		"""Resolve the customer's billing rule and compute the charge on every
		save, so the Billing tab always reflects the latest rate and dates.

		Dates default from the journey timeline (start -> completion). Billing is
		inclusive whole days (start..return). When the return date is unknown the
		charge is an estimate up to today and the status stays Pending Billing.
		Billed stays terminal; Cancelled mirrors the journey lifecycle itself.
		A journey on a Sales Order (Processing Payment) is frozen too: the order
		was raised from these figures and a later save must not change them."""
		if self.billing_status in ("Billed", "Processing Payment"):
			return

		if self.journey_status == "Cancelled":
			self._clear_billing(status="Cancelled")
			return

		# Default the billing dates from the journey timeline if not set by hand.
		if not self.billing_start_date and self.journey_start_date_time:
			self.billing_start_date = getdate(self.journey_start_date_time)
		if not self.billing_return_date and self.completion_date_time:
			self.billing_return_date = getdate(self.completion_date_time)

		if not self.customer or not self.billing_start_date:
			self._clear_billing(status="Not Billed")
			return

		# journey_type (mirrored from the Journey Request) picks which of the
		# customer's rate sets applies — Local, or the shared Import/Export set.
		# Journeys with no Journey Request have no type and bill as Local, which
		# is what they did before rates were split by journey type.
		# The journey's start moment decides which version of a changed billing
		# applies — a journey that started before Finance approved a change keeps
		# the old terms, even on the same day. Dates set by hand have no moment.
		started = self.journey_start_date_time
		at = started if started and getdate(started) == getdate(self.billing_start_date) else None
		resolved = resolve_customer_billing(
			self.customer, self.billing_start_date, self.journey_type, at
		)
		rule_name = resolved["billing_rule"]
		if not rule_name:
			self._clear_billing(status="Not Billed")
			return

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
				"computation_method",
			],
			as_dict=True,
		)
		apply_billing_overrides(rule, resolved)

		# Final billing uses the return date; otherwise estimate to today.
		end_date = self.billing_return_date or getdate(today())
		if getdate(end_date) < getdate(self.billing_start_date):
			end_date = getdate(self.billing_start_date)

		total_days = (getdate(end_date) - getdate(self.billing_start_date)).days + 1
		seal_count = self._billable_seal_count()

		# Scenarios 4/5: a customer with a recurring Seal Lease Fee / Seal
		# Ownership Service Fee subscription is billed that flat recurring
		# amount instead — their per-journey base charge is zero (the picked
		# rule only supplies the billing cycle via billing_period_type, not a
		# per-journey rate). Their journeys still resolve a rule/total_days
		# above and still run set_extra_billing below — Scenario 6's overflow
		# charge is independent of the base being zeroed.
		#
		# Computation = Compound (Leasing or Non-Flat Rate Subscription, Set
		# Billing modal): a customer whose day-tiered rate is meant to be
		# batched — total seal-days summed across every journey billed together, divided by
		# first_period_days, rounded up to a whole period, times
		# first_period_amount — rather than charged per journey (which would
		# round up on *each* journey separately and overcharge). That batching
		# only makes sense in aggregate at Sales Order generation time (see
		# completed_journeys.generate_sales_order /
		# completed_journeys._billing_summary), so the per-journey charge here
		# is zeroed exactly like the seat-subscription case above —
		# billable_days still needs to survive so the aggregate total can be
		# computed later.
		if customer_has_seat_subscription(self.customer) or rule.computation_method == "Compound":
			result = {
				"billable_days": total_days, "first_period_days": 0, "first_period_amount": 0,
				"extra_days": 0, "extra_day_rate": 0, "extra_day_amount": 0,
				"seal_count": seal_count, "per_seal_amount": 0, "total_amount": 0,
			}
			billing_status = "No Per-Journey Charge"
		else:
			result = compute_billing_amount(rule, total_days, seal_count, self._elapsed_billing_hours(end_date))
			billing_status = "Pending Billing"

		self.billing_rule = rule.name
		self.currency = rule.currency
		self.billable_days = result["billable_days"]
		self.first_period_days = result["first_period_days"]
		self.first_period_amount = result["first_period_amount"]
		self.extra_days = result["extra_days"]
		self.extra_day_rate = result["extra_day_rate"]
		self.extra_day_amount = result["extra_day_amount"]
		self.first_period_hours = result.get("first_period_hours", 0)
		self.extra_hours = result.get("extra_hours", 0)
		self.extra_hour_rate = result.get("extra_hour_rate", 0)
		self.seal_count = result["seal_count"]
		self.per_seal_amount = result["per_seal_amount"]
		self.total_charge = result["total_amount"]
		self.billing_status = billing_status

		# Scenario 6: a customer with a committed base (owned or leased) may
		# also lease extra seals — bill those (seals beyond the base) on the
		# extra leasing rule, additively, once the journey is tagged and out
		# in field.
		self.set_extra_billing(rule.billing_type, total_days)

		# Scenario 6 edge case: if a journey has NO base charge because the customer
		# has a subscription, BUT it does have an extra billing charge (overflow seal),
		# then it functionally DOES have a per-journey charge.
		if self.billing_status == "No Per-Journey Charge" and flt(self.extra_billing_amount) > 0:
			self.billing_status = "Pending Billing"

	def _elapsed_billing_hours(self, end_date):
		"""Real duration of the journey in hours, for a Daily rate's hourly overrun —
		from journey start to completion (or now while still running). Only used
		while the billing dates are the ones derived from that timeline: dates set
		by hand fall back to whole days (None), so a manual correction still wins."""
		start = self.journey_start_date_time
		if not start or getdate(start) != getdate(self.billing_start_date):
			return None
		end = self.completion_date_time
		if end and getdate(end) != getdate(end_date):
			return None
		if not end:
			if self.billing_return_date:
				return None
			end = now_datetime()
		return max((get_datetime(end) - get_datetime(start)).total_seconds() / 3600, 0)

	def set_extra_billing(self, primary_billing_type, total_days):
		"""Compute the additional Extra Billing (Scenario 6) leasing charge for
		this journey's *overflow* seals — those beyond the customer's committed
		base (owned seats for an outright-purchase customer, or their current
		Scenario 4 lease count otherwise — see billing.resolve_customer_extra_billing),
		counted across all of the customer's active journeys. Applies once the
		journey is tagged and keeps the computed charge through Untagged/
		Completed (BILLABLE_JOURNEY_STATUSES) so it survives long enough to
		actually be billed — only Draft/pre-tagging/Cancelled clear it. The
		customer must be Subscription-billed with an active extra agreement;
		otherwise the extra line is cleared. Reads sibling journeys (still
		ACTIVE_JOURNEY_STATUSES — a completed sibling has returned its seal and
		shouldn't count toward another journey's base) to find this one's
		cumulative position but writes only itself (no cascading saves)."""
		if primary_billing_type != "Subscription" or self.journey_status not in BILLABLE_JOURNEY_STATUSES:
			self._clear_extra_billing()
			return

		extra = resolve_customer_extra_billing(self.customer, self.billing_start_date)
		if not extra:
			self._clear_extra_billing()
			return

		leased_here = self._leased_seal_count(cint(extra["base_seal_count"]))
		if leased_here <= 0:
			self._clear_extra_billing()
			return

		rule = frappe.db.get_value(
			"Seal Billing Rate",
			extra["billing_rule"],
			["name", "billing_period_type", "currency", "first_period_days", "first_period_amount", "extra_day_rate"],
			as_dict=True,
		)
		if not rule:
			self._clear_extra_billing()
			return

		result = compute_billing_amount(rule, total_days, leased_here)
		self.extra_billing_rule = rule.name
		self.extra_billing_seal_count = result["seal_count"]
		self.extra_billing_first_period_amount = result["first_period_amount"]
		self.extra_billing_extra_days = result["extra_days"]
		self.extra_billing_extra_day_rate = result["extra_day_rate"]
		self.extra_billing_extra_day_amount = result["extra_day_amount"]
		self.extra_billing_amount = result["total_amount"]

	def _leased_seal_count(self, base_seal_count):
		"""How many of *this* journey's seals are overflow (billed on the extra
		rule). Orders the customer's active journeys by (billing_start_date,
		name); the first ``base_seal_count`` seals across them are covered by the
		committed base (owned or leased), and any beyond are overflow. Returns
		this journey's slice."""
		my_seals = self._billable_seal_count()
		if my_seals <= 0:
			return 0

		siblings = frappe.get_all(
			"Seal Journey",
			filters={
				"customer": self.customer,
				"journey_status": ["in", ACTIVE_JOURNEY_STATUSES],
				"name": ["!=", self.name],
			},
			fields=["name", "billing_start_date", "seal_count"],
		)
		rows = siblings + [
			frappe._dict(
				{"name": self.name, "billing_start_date": self.billing_start_date, "seal_count": my_seals}
			)
		]

		# Stable order: earliest billing start first, then journey name. Journeys
		# with no billing_start_date sort last (flagged with 1 so getdate(None)
		# is never called on them).
		def _sort_key(row):
			d = row.get("billing_start_date")
			return (0, getdate(d).isoformat()) if d else (1, ""), row.get("name") or ""

		rows.sort(key=_sort_key)

		cumulative_before = 0
		for row in rows:
			if row.get("name") == self.name:
				break
			cumulative_before += cint(row.get("seal_count")) or 0

		# Seals of this journey occupy global indices
		# [cumulative_before, cumulative_before + my_seals); overflow ones are
		# the indices >= base_seal_count.
		leased = (cumulative_before + my_seals) - max(cumulative_before, base_seal_count)
		return max(0, min(my_seals, leased))

	def _clear_extra_billing(self):
		self.extra_billing_rule = None
		self.extra_billing_seal_count = 0
		self.extra_billing_first_period_amount = 0
		self.extra_billing_extra_days = 0
		self.extra_billing_extra_day_rate = 0
		self.extra_billing_extra_day_amount = 0
		self.extra_billing_amount = 0

	def _billable_seal_count(self):
		"""Number of seals billed on this journey. Each seal in ``journey_seals``
		is charged; fall back to 1 when only the primary ``assigned_seal`` is set
		and the child table hasn't been populated yet."""
		count = len(self.get("journey_seals") or [])
		if count:
			return count
		return 1 if self.assigned_seal else 0

	def enforce_arrival_field_locks(self):
		"""Untagging Confirmation / Seal Unlocked Confirmation are set only by the
		journey flow (confirm_arrival, untagging confirmation), never by hand.
		Arrival Remarks may be edited by hand only while untagging is in
		progress. The transition methods set ``ignore_field_locks`` since they
		drive these fields themselves."""
		if self.is_new() or self.flags.get("ignore_field_locks"):
			return
		previous = self.get_doc_before_save()
		if not previous:
			return

		for fieldname in FLOW_CONFIRMATION_FIELDS:
			if cint(self.get(fieldname)) != cint(previous.get(fieldname)):
				frappe.throw(
					_("{0} is set by the journey flow and can't be changed by hand.").format(
						_(_ARRIVAL_FIELD_LABELS.get(fieldname, fieldname))
					),
					title=_("Not Permitted"),
				)

		if "System Manager" in set(frappe.get_roles()) or self.journey_status == "Untagging In Progress":
			return

		for fieldname in ARRIVAL_CONFIRMATION_FIELDS:
			if self.get(fieldname) != previous.get(fieldname):
				frappe.throw(
					_("{0} can only be changed while Untagging is In Progress.").format(
						_(_ARRIVAL_FIELD_LABELS.get(fieldname, fieldname))
					),
					title=_("Not Permitted"),
				)

	def enforce_untagging_irreversible(self):
		if self.is_new():
			return
		previous = self.get_doc_before_save()
		if not previous:
			return
		for fieldname in ("untagging_confirmation", "seal_unlocked_confirmation"):
			if cint(previous.get(fieldname)) and not cint(self.get(fieldname)):
				frappe.throw(
					_("{0} cannot be unchecked once confirmed.").format(
						_(_ARRIVAL_FIELD_LABELS.get(fieldname, fieldname))
					),
					title=_("Not Permitted"),
				)

	def _clear_billing(self, status="Not Billed"):
		self.billing_rule = None
		self.currency = None
		self.billable_days = 0
		self.first_period_days = 0
		self.first_period_amount = 0
		self.extra_days = 0
		self.extra_day_rate = 0
		self.extra_day_amount = 0
		self.first_period_hours = 0
		self.extra_hours = 0
		self.extra_hour_rate = 0
		self.seal_count = 0
		self.per_seal_amount = 0
		self.total_charge = 0
		self.billing_status = status
		self._clear_extra_billing()


def set_journey_status(seal_journey, status, extra=None):
	"""Update the status (and optional extra fields) of a Seal Journey, if one is
	linked. Safe no-op when ``seal_journey`` is empty. Used to keep the Seal
	Journey mirror in step with the booking → job order → journey request flow."""
	if not seal_journey:
		return
	if not frappe.db.exists("Seal Journey", seal_journey):
		return
	values = {"journey_status": status}
	if extra:
		values.update(extra)
	frappe.db.set_value("Seal Journey", seal_journey, values)
	sync_seal_journey_pre_tagging(seal_journey)


# ----------------------------------------------------------------------
# Arrival / Untagging workflow actions (Operations Control Room)
# ----------------------------------------------------------------------
def _ensure_control_room_role(include_read_only=False):
	"""Gate Control Room actions to Operations Control Room (System Manager
	always passes). ``include_read_only`` also admits Account Manager, who
	may only view queues (e.g. get_arrival_queue) — never call this with
	include_read_only=True from a function that mutates a journey."""
	roles = set(frappe.get_roles())
	if "System Manager" in roles or frappe.session.user == "Administrator":
		return
	allowed_roles = {"Operations Control Room"}
	if include_read_only:
		allowed_roles.add("Account Manager")
	if not roles & allowed_roles:
		frappe.throw(
			_("Only the Operations Control Room can perform this action."),
			title=_("Insufficient Permission"),
		)


def _get_seal_journey(docname):
	doc = frappe.get_doc("Seal Journey", docname)
	doc.check_permission("write")
	return doc


def _pull_arrival_location(doc):
	"""Fetch live GPS for the journey's assigned seal at the moment of arrival.

	Mirrors the Journey Request tagging_location automation (see
	journey_request.py:_pull_tagging_location) — captured from the seal
	device's own GPS via sync_seal_device rather than typed in, so arrival
	location can't be skipped or fudged at the one moment it matters most
	for audit."""
	# RECTs seals have no seal API, so there is no live GPS to read.
	if not doc.assigned_seal or doc.system == "RECTs":
		return None

	from tnt_seal_management.tnt_seal_management.api.seal_sync import sync_seal_device

	try:
		matched = sync_seal_device(doc.assigned_seal, sync_type="Manual Device Sync")
	except Exception as exc:
		frappe.log_error(
			f"Arrival location sync failed for {doc.assigned_seal}: {exc}",
			"Seal Journey Arrival Location Sync",
		)
		return None

	location = matched.get("location")
	return str(location)[:140] if location else None


@frappe.whitelist()
def confirm_arrival(docname, unlock_method="physical"):
	"""Driver calls Control Room on arrival and the seal is unlocked — this one
	action covers both arrival and seal-unlock. The Control Room picks how the
	seal was unlocked, which routes the rest of the workflow:

	  • ``physical`` (default) — a Field Technician must physically remove the
	    seal, so this kicks off the untagging phase: it raises an Untagging
	    request to the PCB Team Leader and the journey moves to "Arrived".

	  • ``remote`` — the client called in and the seal was unlocked remotely, so
	    untagging is skipped entirely. The journey goes straight to "Awaiting Seal
	    Return" and a Seal Return request is raised so the PCB Team Leader can
	    assign a Tag Operator to collect the seal from the client.

	  • ``remote_retained`` — remote unlock at a destination too far to collect
	    from (Rwanda and the like). The seal stays fitted to the vehicle and rides
	    home with it, so there is no untagging, no collection and no seal-return
	    request at all. The journey is completed on the spot and the seal goes
	    straight back into the assignable pool, because nothing tells us when the
	    vehicle re-enters the country — the next Tagging Booking on that vehicle
	    is what picks the seal up again. Custody stays with the customer until
	    then, and the normal warehouse flow resumes from that booking.

	  • ``end_journey`` — there is nobody at the destination to unlock or collect
	    anything at all (e.g. a vehicle crossing into Uganda with no local team).
	    Distinct from ``remote_retained`` only in the reason recorded — no unlock
	    call was made, the Control Room is simply declaring the journey over.
	    Same outcome: no untagging, no collection, journey completed on the spot,
	    seal released back to the pool with custody pinned to the customer until
	    its next Tagging Booking — which can freely assign a different vehicle
	    and owner at that point.

	Captures location live from the seal's GPS and timestamps arrival, which also
	makes Days Taken non-zero immediately (see SealJourney.set_days_taken)."""
	_ensure_control_room_role()
	if unlock_method not in ("physical", "remote", "remote_retained", "end_journey", "arrival"):
		frappe.throw(_("Invalid unlock method {0}.").format(unlock_method), title=_("Invalid Request"))

	doc = _get_seal_journey(docname)
	# RECTs seals have no unlock to choose: arrival just moves the journey on to
	# the seal return assignment (no untagging), and PCB journeys can't use it.
	if doc.system == "RECTs":
		unlock_method = "arrival"
	elif unlock_method == "arrival":
		frappe.throw(_("Choose how the seal was unlocked."), title=_("Invalid Request"))
	if not _awaiting_arrival_confirmation(doc):
		frappe.throw(
			_("Arrival can only be confirmed while the journey is In Transit, or Arrived with no unlock method yet."),
			title=_("Invalid Status"),
		)

	# Pull the live GPS location FIRST: sync_seal_device writes the journey's API
	# mirror fields (api_last_update_time, location, …) straight to the row and
	# commits (see seal_sync._apply_to_journey), which bumps this Seal Journey's
	# `modified`. Reload afterwards so our own save below compares against the
	# fresh timestamp instead of tripping a "Document has been modified" conflict.
	# A journey auto-arrived on geofence entry already has its arrival
	# time and location.
	location = None if doc.arrival_location else _pull_arrival_location(doc)
	doc.reload()

	doc.arrival_date_time = doc.arrival_date_time or now_datetime()
	doc.arrival_location = location or doc.arrival_location
	doc.seal_unlocked_confirmation = 1
	doc.flags.ignore_field_locks = True

	if unlock_method == "arrival":
		_confirm_remote_unlock(doc, "Arrival Confirmed")
	elif unlock_method == "remote":
		_confirm_remote_unlock(doc)
	elif unlock_method == "remote_retained":
		_confirm_remote_unlock_seal_retained(doc)
	elif unlock_method == "end_journey":
		_confirm_end_journey_no_collection(doc)
	else:
		_confirm_physical_unlock(doc)

	frappe.db.commit()


def _awaiting_arrival_confirmation(doc):
	"""In Transit, or auto-arrived on destination geofence entry (see
	geofence_arrivals._auto_arrive) with no unlock method recorded yet."""
	return doc.journey_status == "In Transit" or (
		doc.journey_status == "Arrived" and not doc.seal_unlock_method
	)


def _confirm_physical_unlock(doc):
	"""Physical unlock: a Tag Operator must remove the seal, so kick off the
	untagging phase. Raising the untagging request is tolerated if it fails so a
	hiccup there never blocks the arrival confirmation itself."""
	doc.seal_unlock_method = "Physical"
	doc.journey_status = "Arrived"
	doc.save()

	try:
		from tnt_seal_management.tnt_seal_management.doctype.pcb_assignment.pcb_assignment import (
			create_untagging_request,
		)

		create_untagging_request(doc)
	except Exception as exc:
		frappe.log_error(
			f"Untagging request creation failed for {doc.name}: {exc}",
			"Untagging Request",
		)


def _confirm_remote_unlock(doc, method_label="Remote"):
	"""Remote unlock: the seal was opened remotely at the client's request, so
	there is no physical untagging. What happens next depends on which leg of a
	return trip this journey is (see _return_trip_leg):

	  • First leg (its Tagging Booking has Return Trip ticked) — the seal stays on
	    the vehicle for the trip back: the vehicle's return-trip booking is
	    raised, the journey completes now and the seal is released to that
	    booking (custody stays with the customer). No seal return. If the
	    booking can't be raised (e.g. the outbound booking has no Branch), it is
	    handled as "no return trip" instead, so the seal is still collected.
	  • Second leg (its booking is the return trip of an earlier journey) — the
	    seal has come back and must be collected: the journey waits in "Awaiting
	    Seal Return" and a Seal Return request goes to the PCB Team Leader.
	  • No return trip — the journey completes now (completion = arrival) and a
	    Seal Return request is raised to collect the seal.

	Raising the follow-up requests is tolerated if it fails, so a hiccup there
	never blocks the arrival confirmation itself."""
	doc.seal_unlock_method = method_label
	doc.untagging_status = "Not Required"
	leg = _return_trip_leg(doc)

	if leg == "first":
		return_booking = None
		try:
			from tnt_seal_management.tnt_seal_management.doctype.tagging_booking.tagging_booking import (
				create_return_trip_booking,
			)

			return_booking = create_return_trip_booking(doc.name)
		except Exception as exc:
			frappe.log_error(
				f"Return trip booking failed for {doc.name}: {exc}",
				"Return Trip Booking",
			)
		if return_booking:
			_complete_without_collection(
				doc,
				_("Remote unlock at {0} — seal stays on the vehicle for return trip {1}.").format(
					doc.destination or _("destination"), return_booking
				),
			)
			return
		leg = None  # no return booking: collect the seal like a single trip

	if leg == "second":
		doc.journey_status = "Awaiting Seal Return"
	else:
		doc.journey_status = "Completed"
		doc.completion_date_time = doc.arrival_date_time
	doc.save()

	try:
		from tnt_seal_management.tnt_seal_management.doctype.pcb_assignment.pcb_assignment import (
			create_seal_return_request,
		)

		create_seal_return_request(doc)
	except Exception as exc:
		frappe.log_error(
			f"Seal return request creation failed for {doc.name}: {exc}",
			"Seal Return Request",
		)


def _return_trip_leg(doc):
	"""Which leg of a return trip this journey is: "first" when its Tagging
	Booking has Return Trip ticked, "second" when the booking was raised as the
	return trip of an earlier journey (Return Trip From), else None. A booking
	can't be both (TaggingBooking._validate_return_trip)."""
	if not doc.tagging_booking:
		return None
	booking = frappe.db.get_value(
		"Tagging Booking", doc.tagging_booking, ["return_trip", "return_trip_from"], as_dict=True
	)
	if not booking:
		return None
	if cint(booking.return_trip):
		return "first"
	if booking.return_trip_from:
		return "second"
	return None


def _complete_without_collection(doc, remarks):
	"""Complete the journey at arrival with no untagging or seal return, and close
	the Journey Request side so the seal goes back into the pool (custody stays
	with the customer until its next Tagging Booking). Shared by the retained
	and end-journey closures and the first leg of a return trip."""
	doc.journey_status = "Completed"
	doc.completion_date_time = doc.arrival_date_time
	doc.save()

	try:
		from tnt_seal_management.tnt_seal_management.doctype.journey_request.journey_request import (
			close_for_retained_seal,
		)

		close_for_retained_seal(doc.name, remarks=remarks)
	except Exception as exc:
		frappe.log_error(
			f"Retained-seal closure failed for {doc.name}: {exc}",
			"Retained Seal Closure",
		)


def _confirm_remote_unlock_seal_retained(doc):
	"""Remote unlock with the seal left on the vehicle: the destination is too far
	for a Tag Operator, so the cycle ends here. Complete the journey at the moment
	of unlock (that is when the service was delivered — days_taken already stops
	at arrival, so billing is unaffected), skip untagging and seal return
	entirely, and hand the seal back to the pool via the Journey Request so it can
	be booked again the moment the vehicle turns up for its next tagging."""
	doc.seal_unlock_method = "Remote - Seal Retained"
	doc.untagging_status = "Not Required"
	_complete_without_collection(
		doc,
		_("Seal retained on vehicle at {0} — remote unlock, no collection.").format(
			doc.destination or _("destination")
		),
	)


def _confirm_end_journey_no_collection(doc):
	"""End the journey outright: nobody at the destination can unlock or collect
	anything (typically a vehicle crossing into a neighbouring country with no
	local team). No unlock call was made, so this is not a "remote unlock" —
	the Control Room is just declaring the journey over. Same closure as
	_confirm_remote_unlock_seal_retained (no untagging, no collection, seal
	back into the pool with custody pinned to the customer), recorded under
	its own unlock-method value so the audit trail reads accurately."""
	doc.seal_unlock_method = "Ended - No Collection"
	doc.untagging_status = "Not Required"
	_complete_without_collection(
		doc,
		_("Journey ended by Control Room — no one at {0} to untag or collect.").format(
			doc.destination or _("destination")
		),
	)


@frappe.whitelist()
def get_arrival_queue(search=None, page=1, page_length=30, from_date=None, to_date=None, system="PCB"):
	"""Seal Journeys awaiting the Control Room's arrival / seal-unlock
	confirmation (In Transit, or auto-arrived with no unlock method yet) — for the Approve tab's Arrivals section. Search and
	paging are applied here; `total` is the filtered count, `overall` the
	unfiltered one."""
	_ensure_control_room_role(include_read_only=True)
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or 30, 1), 100)
	search = (search or "").strip()
	# RECTs seals have no automatic arrival (no seal API to detect it): the Control
	# Room confirms those by hand from Active Journeys, so there is no queue.
	if system == "RECTs":
		return {"journeys": [], "total": 0, "overall": 0}

	# Only journeys whose seal has entered the destination geofence (or whose
	# destination has no geofence to detect) are awaiting arrival.
	queue_names = arrival_queue_journey_names()
	filters = {
		"journey_status": ["in", ("In Transit", "Arrived")],
		"name": ["in", queue_names or [""]],
		"system": "PCB",
	}
	# Created-between filter, same as the other Control Room lists.
	if from_date and to_date:
		filters["creation"] = ["between", [f"{from_date} 00:00:00", f"{to_date} 23:59:59"]]
	elif from_date:
		filters["creation"] = [">=", f"{from_date} 00:00:00"]
	elif to_date:
		filters["creation"] = ["<=", f"{to_date} 23:59:59"]
	or_filters = None
	if search:
		like = f"%{search}%"
		or_filters = [
			[field, "like", like]
			for field in (
				"name", "customer", "vehicle_plate_number", "container_number",
				"assigned_seal", "origin", "destination", "api_device_location",
			)
		]

	overall = len(
		frappe.get_list(
			"Seal Journey",
			filters={
				"journey_status": ["in", ("In Transit", "Arrived")],
				"name": ["in", queue_names or [""]],
				"system": "PCB",
			},
			pluck="name",
			limit_page_length=0,
		)
	)
	total = len(
		frappe.get_list(
			"Seal Journey", filters=filters, or_filters=or_filters, pluck="name", limit_page_length=0
		)
	)
	journeys = frappe.get_list(
		"Seal Journey",
		filters=filters,
		or_filters=or_filters,
		fields=[
			"name", "customer", "vehicle_plate_number", "container_number",
			"origin", "destination", "assigned_seal", "destination_entered_date_time",
			"journey_status", "arrival_date_time",
			"journey_start_date_time", "current_seal_status",
			"api_device_location", "api_last_update_time",
			"api_latitude", "api_longitude", "assigned_technician", "journey_request",
		],
		order_by="journey_start_date_time asc",
		limit_start=(page - 1) * page_length,
		limit_page_length=page_length,
	)
	# Same location (seal's live fix, then the journey's) as the Journey List tab.
	_attach_journey_list_details(journeys)
	return {"journeys": journeys, "total": total, "overall": overall}


@frappe.whitelist()
def get_control_room_journey_list(
	search=None, page=1, page_length=30, alert_status="open", alert_level="all", alert_type="all",
	view="in_transit", from_date=None, to_date=None, system="PCB",
):
	"""Seal Journeys In Transit for the Control Room's Journey List tab: client,
	vehicle, every seal on it, entry and
	container numbers, route, last known location (with coordinates for a map
	link) and the Tag Operator who tagged it. ``total`` is the filtered count,
	``overall`` every journey In Transit.

	The alert filter (status / level / type, same as the Control Room's Alert
	filter) narrows the list to the seals that have a matching Seal Alert Log
	entry; the default (open, all, all) leaves every journey in and only sets
	the per-seal open-alert count."""
	_ensure_control_room_role(include_read_only=True)
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or 30, 1), 100)
	search = (search or "").strip()

	# Journey status filter, same views as Journey Monitoring; ``overall`` (the
	# tab's count) stays the In Transit total whichever view is showing.
	filters = {"journey_status": "In Transit"}
	if view == "all":
		filters = {}
	elif view == "active":
		filters = {"journey_status": ["not in", ("Completed", "Cancelled")]}
	elif view == "completed":
		filters = {"journey_status": "Completed"}
	elif view == "longer":
		filters = {"journey_status": ["not in", ("Completed", "Cancelled")]}
	system = "RECTs" if system == "RECTs" else "PCB"
	filters["system"] = system
	# Created-between filter, as on Journey Monitoring.
	if from_date and to_date:
		filters["creation"] = ["between", [f"{from_date} 00:00:00", f"{to_date} 23:59:59"]]
	elif from_date:
		filters["creation"] = [">=", f"{from_date} 00:00:00"]
	elif to_date:
		filters["creation"] = ["<=", f"{to_date} 23:59:59"]

	# Journeys running past their billing allowance. That is derived per customer
	# and rate set, so it is worked out here for every unfinished journey rather
	# than in the query.
	longer_names = _longer_in_journey_names(from_date, to_date, system)
	if view == "longer":
		filters["name"] = ["in", longer_names or [""]]
	or_filters = None
	if search:
		like = f"%{search}%"
		or_filters = [
			[field, "like", like]
			for field in (
				"name", "customer", "vehicle_plate_number", "container_number",
				"assigned_seal", "origin", "destination", "api_device_location",
			)
		]
		# Entry numbers live on the Journey Request; seals on the seals table.
		entry_requests = frappe.get_all("Journey Request", filters={"entry_number": ["like", like]}, pluck="name")
		if entry_requests:
			or_filters.append(["journey_request", "in", entry_requests])
		seal_journeys = frappe.get_all(
			"Journey Request Seal",
			filters={"parenttype": "Seal Journey", "seal_device": ["like", like]},
			pluck="parent",
		)
		if seal_journeys:
			or_filters.append(["name", "in", seal_journeys])

	overall = len(
		frappe.get_list(
			"Seal Journey", filters={"journey_status": "In Transit", "system": system}, pluck="name", limit_page_length=0
		)
	)

	alert_status = alert_status if alert_status in ("open", "resolved", "all") else "open"
	alert_conditions = ["1=1"]
	alert_values = {}
	if alert_status != "all":
		alert_conditions.append("is_resolved = %(resolved)s")
		alert_values["resolved"] = 1 if alert_status == "resolved" else 0
	if alert_level and alert_level != "all":
		alert_conditions.append("level = %(level)s")
		alert_values["level"] = alert_level
	if alert_type and alert_type != "all":
		alert_conditions.append("alert_type = %(alert_type)s")
		alert_values["alert_type"] = alert_type
	alert_filter_active = (alert_status, alert_level, alert_type) != ("open", "all", "all")
	matching_alerts = dict(
		frappe.db.sql(
			f"""select seal_device, count(*) from `tabSeal Alert Log`
			where ifnull(seal_device, '') != '' and {' and '.join(alert_conditions)}
			group by seal_device""",
			alert_values,
		)
	)
	if alert_filter_active:
		devices = list(matching_alerts) or [""]
		on_devices = frappe.get_all(
			"Journey Request Seal",
			filters={"parenttype": "Seal Journey", "seal_device": ["in", devices]},
			pluck="parent",
		)
		on_devices += frappe.get_all(
			"Seal Journey", filters={"assigned_seal": ["in", devices]}, pluck="name"
		)
		on_devices = set(on_devices)
		if view == "longer":
			on_devices &= set(longer_names)
		filters["name"] = ["in", list(on_devices) or [""]]

	total = len(
		frappe.get_list("Seal Journey", filters=filters, or_filters=or_filters, pluck="name", limit_page_length=0)
	)
	journeys = frappe.get_list(
		"Seal Journey",
		filters=filters,
		or_filters=or_filters,
		fields=list(
			dict.fromkeys(
				[
					"name", "customer", "vehicle_plate_number", "container_number", "origin", "destination",
					"assigned_seal", "assigned_technician", "journey_request", "journey_start_date_time",
					"tagging_date_time", "completion_date_time", "arrival_date_time", "untagging_completed_date_time",
					"api_device_location", "api_latitude", "api_longitude", "api_last_update_time",
				]
				# Everything Journey Monitoring reads, so its columns (status,
				# warehouse, longer in journey, lock, battery, alerts) can be shown too.
				+ _JOURNEY_MONITORING_FIELDS()
			)
		),
		order_by="journey_start_date_time desc",
		limit_start=(page - 1) * page_length,
		limit_page_length=page_length,
	)
	_attach_journey_list_details(journeys)

	# Journey Monitoring's columns: per-seal lock/battery/location/alerts (replaces
	# the plain seals list above), days over the allowance, custodian and batch.
	from tnt_seal_management.tnt_seal_management.api import journey_monitoring as jm

	jm._attach_seals(journeys)
	jm._attach_longer_in_journey(journeys)
	jm._attach_custodian(journeys)
	jm._attach_batch(journeys)

	# Alerts matching the filter per seal: the count behind each row's Alerts
	# button. With a filter set, only the seals that have such alerts are listed.
	for j in journeys:
		for s in j.get("seals") or []:
			s["alert_count"] = matching_alerts.get(s.get("seal_device"), 0)
		if alert_filter_active:
			j["seals"] = [s for s in j.get("seals") or [] if s["alert_count"]]

	by_status = dict(
		frappe.db.sql(
			"""select journey_status, count(*) from `tabSeal Journey`
			where creation >= %(start)s and creation <= %(end)s and system = %(system)s group by journey_status""",
			{
				"start": f"{from_date} 00:00:00" if from_date else "0001-01-01",
				"end": f"{to_date} 23:59:59" if to_date else "9999-12-31",
				"system": system,
			},
			as_list=True,
		)
	)
	summary = {
		"all": sum(by_status.values()),
		"active": sum(v for k, v in by_status.items() if k not in ("Completed", "Cancelled")),
		"in_transit": by_status.get("In Transit", 0),
		"completed": by_status.get("Completed", 0),
		"longer": len(longer_names),
	}
	return {
		"journeys": journeys,
		"total": total,
		"overall": overall,
		"completed_overall": frappe.db.count("Seal Journey", {"journey_status": "Completed", "system": system}),
		"summary": summary,
	}


def _longer_in_journey_names(from_date=None, to_date=None, system=None):
	"""Names of unfinished Seal Journeys that have run past the grace period of
	their billing rate set (the Longer in Journey column > 0)."""
	from tnt_seal_management.tnt_seal_management.api.journey_monitoring import (
		_attach_longer_in_journey,
	)

	filters = {"journey_status": ["not in", ("Completed", "Cancelled")]}
	if system:
		filters["system"] = system
	if from_date and to_date:
		filters["creation"] = ["between", [f"{from_date} 00:00:00", f"{to_date} 23:59:59"]]
	elif from_date:
		filters["creation"] = [">=", f"{from_date} 00:00:00"]
	elif to_date:
		filters["creation"] = ["<=", f"{to_date} 23:59:59"]

	journeys = frappe.get_list(
		"Seal Journey",
		filters=filters,
		fields=["name", "customer", "journey_type", "journey_status", "days_taken", "journey_start_date_time"],
		limit_page_length=0,
	)
	_attach_longer_in_journey(journeys)
	return [j.name for j in journeys if j.get("longer_in_journey")]


def _JOURNEY_MONITORING_FIELDS():
	from tnt_seal_management.tnt_seal_management.api.journey_monitoring import _FIELDS

	return list(_FIELDS)


def _attach_journey_list_details(journeys):
	names = [j.name for j in journeys]
	if not names:
		return

	seals_by_journey = {}
	for row in frappe.get_all(
		"Journey Request Seal",
		filters={"parenttype": "Seal Journey", "parent": ["in", names]},
		fields=["parent", "seal_device"],
		order_by="idx asc",
	):
		if row.seal_device:
			seals_by_journey.setdefault(row.parent, []).append(row.seal_device)
	for j in journeys:
		devices = seals_by_journey.get(j.name) or []
		if j.assigned_seal and j.assigned_seal not in devices:
			devices.insert(0, j.assigned_seal)
		j.seal_devices = devices

	all_devices = list({d for j in journeys for d in j.seal_devices})
	devices = {
		d.name: d
		for d in frappe.get_all(
			"Seal Device",
			filters={"name": ["in", all_devices or [""]]},
			fields=["name", "seal_number", "seal_category", "last_known_api_location", "latitude", "longitude"],
		)
	}
	entries = dict(
		frappe.get_all(
			"Journey Request",
			filters={"name": ["in", [j.journey_request for j in journeys if j.journey_request] or [""]]},
			fields=["name", "entry_number"],
			as_list=True,
		)
	)
	technicians = dict(
		frappe.get_all(
			"User",
			filters={"name": ["in", [j.assigned_technician for j in journeys if j.assigned_technician] or [""]]},
			fields=["name", "full_name"],
			as_list=True,
		)
	)

	for j in journeys:
		j.seals = [
			{
				"seal_device": name,
				"seal_number": (devices.get(name) or {}).get("seal_number") or name,
				"seal_category": (devices.get(name) or {}).get("seal_category"),
			}
			for name in j.seal_devices
		]
		# Same rule as Journey Monitoring: the seal's own live fix first, then the
		# journey-level one; 0/0 (no GPS fix yet) counts as no position.
		from tnt_seal_management.tnt_seal_management.api.journey_monitoring import _coords

		first = devices.get(j.seal_devices[0]) if j.seal_devices else None
		lat, lng = _coords((first or {}).get("latitude"), (first or {}).get("longitude"))
		if lat is None:
			lat, lng = _coords(j.api_latitude, j.api_longitude)
		j.location = j.api_device_location or (first or {}).get("last_known_api_location") or ""
		j.latitude, j.longitude = lat, lng
		j.entry_number = entries.get(j.journey_request) or ""
		j.tagged_by = technicians.get(j.assigned_technician) or j.assigned_technician or ""
		del j.seal_devices


BACKDATE_TAGGING_ROLES = {"System Manager", "Operations Control Room", "Management", "Managing Director"}


@frappe.whitelist()
def backdate_tagging(docname, tagging_date_time, reason):
	"""Correct a Seal Journey's tagging date/time after the fact.

	The Seal Journey's Tagging Date and Time is mirrored from the Journey Request
	(or its vehicle row), so the correction is written at the source and the
	mirror is refreshed, otherwise the next sync would overwrite it. The change is
	recorded as a comment on both documents."""
	if not BACKDATE_TAGGING_ROLES & set(frappe.get_roles()):
		frappe.throw(_("You are not permitted to change the tagging date."), frappe.PermissionError)
	if not (reason or "").strip():
		frappe.throw(_("A reason is required to change the tagging date."))

	new_dt = get_datetime(tagging_date_time)
	if new_dt > now_datetime():
		frappe.throw(_("Tagging date and time cannot be in the future."))

	sj = frappe.db.get_value(
		"Seal Journey", docname, ["name", "journey_request", "tagging_date_time"], as_dict=True
	)
	if not sj:
		frappe.throw(_("Seal Journey {0} not found.").format(docname))
	if not sj.journey_request or not sj.tagging_date_time:
		frappe.throw(_("This journey has not been tagged yet; there is no tagging date to change."))

	vehicle_row = journey_vehicle_row(sj.journey_request, docname)
	if vehicle_row and frappe.db.get_value(
		"Journey Request Vehicle", vehicle_row.name, "actual_tagging_date_time"
	):
		frappe.db.set_value(
			"Journey Request Vehicle", vehicle_row.name, "actual_tagging_date_time", new_dt
		)
	else:
		frappe.db.set_value("Journey Request", sj.journey_request, "actual_tagging_date_time", new_dt)
	frappe.db.set_value("Seal Journey", docname, "tagging_date_time", new_dt)

	msg = _("Tagging date changed from {0} to {1}. Reason: {2}").format(
		sj.tagging_date_time, new_dt, reason.strip()
	)
	for doctype, name in (("Seal Journey", docname), ("Journey Request", sj.journey_request)):
		frappe.get_doc(
			{"doctype": "Comment", "comment_type": "Info", "reference_doctype": doctype,
			 "reference_name": name, "content": msg}
		).insert(ignore_permissions=True)
	return str(new_dt)


@frappe.whitelist()
def start_untagging(docname):
	_ensure_control_room_role()
	doc = _get_seal_journey(docname)
	if doc.journey_status != "Arrived" or not doc.seal_unlock_method:
		frappe.throw(
			_("Untagging can only start after arrival has been confirmed."),
			title=_("Invalid Status"),
		)

	doc.untagging_started_date_time = doc.untagging_started_date_time or now_datetime()
	doc.untagging_status = "In Progress"
	doc.journey_status = "Untagging In Progress"
	doc.flags.ignore_field_locks = True
	doc.save()
	frappe.db.commit()


@frappe.whitelist()
def complete_untagging(docname):
	_ensure_control_room_role()
	doc = _get_seal_journey(docname)
	if doc.journey_status != "Untagging In Progress":
		frappe.throw(
			_("Untagging can only be completed once it has started."),
			title=_("Invalid Status"),
		)
	doc.untagging_confirmation = 1
	doc.seal_unlocked_confirmation = 1
	doc.untagging_completed_date_time = doc.untagging_completed_date_time or now_datetime()
	doc.untagging_status = "Completed"
	doc.journey_status = "Untagged"
	doc.flags.ignore_field_locks = True
	doc.save()
	frappe.db.commit()



@frappe.whitelist()
def get_pending_billing_queue():
	"""Seal Journeys whose charge is computed but not yet settled — the
	completed-but-unbilled journeys that would otherwise be invisible once they
	leave the active monitoring views. Honours Seal Journey permissions."""
	journeys = frappe.get_list(
		"Seal Journey",
		filters={"billing_status": ["in", ["Pending Billing", "Processing Payment"]]},
		fields=[
			"name", "customer", "journey_status", "vehicle_plate_number",
			"container_number", "billing_start_date", "billing_return_date",
			"billable_days", "total_charge", "completion_date_time", "billing_status"
		],
		order_by="completion_date_time asc, modified asc",
		limit_page_length=0,
	)
	return {"journeys": journeys}


def sync_billing_from_sales_invoice(sales_invoice, method=None):
	"""Flip Seal Journeys to Billed once their Sales Order's invoice is fully paid.

	Hooked on Sales Invoice's on_change, which fires both on a normal save/submit
	and on the db_set-only status flip ERPNext does when a Payment Entry is
	reconciled against the invoice (set_status(update=True) never runs a full
	document save, only db_set, which still triggers on_change)."""
	if sales_invoice.docstatus != 1 or sales_invoice.status != "Paid":
		return

	sales_orders = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": sales_invoice.name, "sales_order": ["is", "set"]},
		pluck="sales_order",
		distinct=True,
	)
	if not sales_orders:
		return

	journeys = frappe.get_all(
		"Seal Journey",
		filters={
			"sales_order_reference": ["in", sales_orders],
			"billing_status": "Processing Payment",
		},
		pluck="name",
	)
	for name in journeys:
		frappe.db.set_value("Seal Journey", name, "billing_status", "Billed")


def resolve_pre_tagging_snapshot(journey_request):
	"""Return the Journey Request checklist and its derived completion status."""
	if not journey_request:
		return None

	jr = (
		frappe.get_doc("Journey Request", journey_request)
		if isinstance(journey_request, str)
		else journey_request
	)
	rows = [
		{
			"checklist_item": row.checklist_item,
			"completed": cint(row.completed),
		}
		for row in jr.pre_tagging_checklist
		if row.checklist_item
	]
	if not rows:
		return None

	return {
		"rows": rows,
		"status": "Completed" if all(row["completed"] for row in rows) else "Pending",
	}


def apply_pre_tagging_snapshot(journey, snapshot):
	"""Apply a resolved checklist snapshot to an in-memory Seal Journey."""
	source_signature = [
		(row["checklist_item"], cint(row["completed"])) for row in snapshot["rows"]
	]
	target_signature = [
		(row.checklist_item, cint(row.completed)) for row in journey.pre_tagging_checklist
	]
	rows_changed = source_signature != target_signature
	status_changed = journey.pre_tagging_status != snapshot["status"]

	if rows_changed:
		journey.set("pre_tagging_checklist", [])
		for row in snapshot["rows"]:
			journey.append("pre_tagging_checklist", row.copy())
	if status_changed:
		journey.pre_tagging_status = snapshot["status"]

	return rows_changed, status_changed


def sync_seal_journey_pre_tagging(seal_journey, journey_request=None):
	"""Persist the Journey Request checklist as the Seal Journey source of truth."""
	if not seal_journey or not frappe.db.exists("Seal Journey", seal_journey):
		return False

	journey_request = journey_request or frappe.db.get_value(
		"Seal Journey", seal_journey, "journey_request"
	)
	snapshot = resolve_pre_tagging_snapshot(journey_request)
	if not snapshot:
		return False

	journey = frappe.get_doc("Seal Journey", seal_journey)
	rows_changed, status_changed = apply_pre_tagging_snapshot(journey, snapshot)
	if rows_changed:
		frappe.db.delete(
			"Pre Tagging Checklist Item",
			{
				"parent": seal_journey,
				"parenttype": "Seal Journey",
				"parentfield": "pre_tagging_checklist",
			},
		)
		for index, row in enumerate(journey.pre_tagging_checklist, 1):
			row.idx = index
			row.db_insert()
	if status_changed:
		frappe.db.set_value(
			"Seal Journey",
			seal_journey,
			"pre_tagging_status",
			snapshot["status"],
			update_modified=False,
		)

	return rows_changed or status_changed

def sync_seal_journey_mirror(seal_journey):
	"""Idempotently rewrite the detail (mirror) fields on a Seal Journey from its
	source documents: Tagging Booking -> PCB Job Order -> PCB Assignment ->
	Journey Request.

	This NEVER writes ``journey_status`` — the transition methods retain status
	authority; this only fills detail so each tab is populated as the journey
	shifts stages. Safe no-op when ``seal_journey`` is empty/missing. Only
	non-empty resolved values are written, so a later-stage source doc that does
	not exist yet never clobbers detail captured at an earlier stage. Child
	tables (journey_seals, photos) are intentionally left to
	``_finalize_seal_journey_from_request`` which owns them at the In Transit step.
	"""
	if not seal_journey:
		return
	if not frappe.db.exists("Seal Journey", seal_journey):
		return

	values = resolve_seal_journey_mirror_values(seal_journey)
	if values:
		frappe.db.set_value("Seal Journey", seal_journey, values)
	sync_seal_journey_pre_tagging(seal_journey)


def resolve_seal_journey_mirror_values(seal_journey):
	"""Resolve (but do not write) the detail (mirror) field values for a Seal
	Journey from its source chain. Returns a dict of non-empty field -> value, or
	an empty dict when there is nothing to mirror yet. See
	``sync_seal_journey_mirror`` for the contract."""
	booking_name = frappe.db.get_value("Seal Journey", seal_journey, "tagging_booking")
	if not booking_name:
		return {}

	values = {}

	def put(field, value):
		if value not in (None, ""):
			values[field] = value

	# --- Tagging Booking -------------------------------------------------
	booking = frappe.db.get_value(
		"Tagging Booking",
		booking_name,
		[
			"client_name",
			"consignment_category",
			"salesperson",
			"location",
			"contact_person_name",
			"contact_person_phone",
			"finance_pcb_approval_status",
			"finance_pcb_approver",
			"finance_pcb_approval_date_time",
			"finance_pcb_remarks",
			"pcb_job_order_reference",
		],
		as_dict=True,
	)
	if booking:
		put("customer", booking.client_name)
		put("consignment_category", booking.consignment_category)
		put("salesperson", booking.salesperson)
		put("booking_location", booking.location)
		put("contact_person_name", booking.contact_person_name)
		put("contact_person_phone", booking.contact_person_phone)
		put("finance_pcb_approval_status", booking.finance_pcb_approval_status)
		put("finance_pcb_approver", booking.finance_pcb_approver)
		put("finance_pcb_approval_date_time", booking.finance_pcb_approval_date_time)
		put("finance_pcb_remarks", booking.finance_pcb_remarks)
		put("pcb_job_order", booking.pcb_job_order_reference)

	job_order_name = booking.pcb_job_order_reference if booking else None

	# --- PCB Job Order ---------------------------------------------------
	assignment_name = None
	if job_order_name:
		job_order = frappe.db.get_value(
			"PCB Job Order",
			job_order_name,
			[
				"scheduled_date_time",
				"assigned_pcb_team_leader",
				"team_leader_assignment_date_time",
				"assignment_reference",
			],
			as_dict=True,
		)
		if job_order:
			put("scheduled_date_time", job_order.scheduled_date_time)
			put("assigned_team_lead", job_order.assigned_pcb_team_leader)
			put("team_lead_assignment_date_time", job_order.team_leader_assignment_date_time)
			# A Cancelled assignment belongs to a prior, unwound cycle (see
			# PCBAssignment._cancel_assignment) — never mirror it as "the" active
			# assignment for this job order.
			assignment_name = job_order.assignment_reference or frappe.db.get_value(
				"PCB Assignment",
				{"pcb_job_order": job_order_name, "assignment_status": ["!=", "Cancelled"]},
				"name",
			)

	# --- PCB Assignment --------------------------------------------------
	if assignment_name:
		assignment = frappe.db.get_value(
			"PCB Assignment",
			assignment_name,
			["assigned_field_technician", "assignment_date_time"],
			as_dict=True,
		)
		if assignment:
			put("pcb_assignment", assignment_name)
			put("assigned_technician", assignment.assigned_field_technician)
			put("technician_assignment_date_time", assignment.assignment_date_time)

	# --- Journey Request -------------------------------------------------
	# A Cancelled Journey Request belongs to a prior, unwound assignment cycle —
	# never mirror its (now stale) technician/route data onto the journey.
	jr_name = frappe.db.get_value(
		"Journey Request",
		{"job_order": job_order_name, "journey_request_status": ["!=", "Cancelled"]},
		"name",
	) if job_order_name else None
	if jr_name:
		jr = frappe.db.get_value(
			"Journey Request",
			jr_name,
			[
				"vehicle",
				"container_number",
				"file_number",
				"departure_card_number",
				"origin",
				"destination",
				"origin_location",
				"destination_location",
				"assigned_technician",
				"control_room_approver",
				"control_room_approval_date_time",
				"control_room_remarks",
				"actual_tagging_date_time",
				"tagging_location",
				"tagging_remarks",
				"approval_date_time",
				"seal_returned",
				"seal_return_confirmed_by_technician",
				"seal_return_condition",
				"seal_return_location",
				"retrieval_card_number",
			],
			as_dict=True,
		)
		if jr:
			put("journey_request", jr_name)
			# Plain text carried over from the Tagging Booking — see
			# start_seal_journey in journey_request.py.
			vehicle_row = journey_vehicle_row(jr_name, seal_journey)
			# A multi-vehicle request joins every plate into jr.vehicle, so each
			# Seal Journey takes its own vehicle's plate from its row instead.
			put("vehicle_plate_number", (vehicle_row.registration_number or vehicle_row.vehicle) if vehicle_row else jr.vehicle)
			put("container_number", jr.container_number)
			put("file_number", jr.file_number)
			put("departure_card_number", jr.departure_card_number)
			# Seal Journey keeps the geofence's name as text for display, and the
			# geofence itself for arrival detection.
			# A RECTs request may name a place that isn't a geofence (text only).
			put("origin", _geofence_label(jr.origin) or jr.origin_location)
			put("destination", _geofence_label(jr.destination) or jr.destination_location)
			put("origin_geofence", jr.origin)
			put("destination_geofence", jr.destination)
			put("assigned_technician", jr.assigned_technician)
			cr = vehicle_row or jr
			put("control_room_approver", cr.control_room_approver)
			put("control_room_approval_date_time", cr.control_room_approval_date_time)
			put("control_room_remarks", cr.control_room_remarks)
			tg = vehicle_row if vehicle_row and vehicle_row.actual_tagging_date_time else jr
			put("tagging_date_time", tg.actual_tagging_date_time)
			put("tagging_location", tg.tagging_location)
			put("tagging_remarks", tg.tagging_remarks)
			put("departure_confirmation", 1 if jr.approval_date_time else 0)

			# --- Seal Return (mirrored onto the Seal Return tab) -------------
			ret = vehicle_row if vehicle_row and vehicle_row.seal_return_condition else jr
			put("return_location", ret.seal_return_location)
			put("seal_return_confirmed_by_technician", cint(jr.seal_return_confirmed_by_technician))
			put("seal_condition_after_journey", ret.seal_return_condition)
			put("retrieval_card_number", ret.retrieval_card_number)
			# Returned By is the technician who untagged/returned the seal, but only
			# once the technician confirms the return.
			returned = (vehicle_row.status == "Seal Returned") if vehicle_row else cint(jr.seal_returned)
			if returned:
				put("returned_by", jr.assigned_technician)

	return values


def get_pre_tagging_checklist_items():
	settings = frappe.get_single("Seal API Settings")
	items = [
		row.checklist_item.strip()
		for row in settings.pre_tagging_checklist_template
		if row.checklist_item and row.checklist_item.strip()
	]
	return items or DEFAULT_PRE_TAGGING_CHECKLIST_ITEMS


@frappe.whitelist()
def get_pre_tagging_checklist_template():
	return get_pre_tagging_checklist_items()


@frappe.whitelist()
@validate_and_sanitize_search_inputs
def pcb_team_leader_query(doctype, txt, searchfield, start, page_len, filters):
	from tnt_seal_management.tnt_seal_management.doctype.pcb_job_order.pcb_job_order import (
		get_enabled_team_leaders,
	)

	# Only the Team Leaders offered for work (see get_enabled_team_leaders).
	listed = {user for user, _name in get_enabled_team_leaders()}
	rows = _user_role_query("PCB Team Leader", txt, searchfield, 0, 500)
	return [r for r in rows if r[0] in listed][cint(start) : cint(start) + cint(page_len)]


@frappe.whitelist()
@validate_and_sanitize_search_inputs
def field_technician_query(doctype, txt, searchfield, start, page_len, filters):
	return _user_role_query("Field Technician", txt, searchfield, start, page_len)


def _user_role_query(role, txt, searchfield, start, page_len):
	return frappe.db.sql(
		f"""
		select
			u.name,
			concat_ws(' ', u.first_name, u.last_name) as full_name
		from `tabUser` u
		inner join `tabHas Role` hr on hr.parent = u.name
		where hr.role = %(role)s
			and u.enabled = 1
			and u.docstatus < 2
			and u.user_type = 'System User'
			and (
				u.{searchfield} like %(txt)s
				or concat_ws(' ', u.first_name, u.last_name) like %(txt)s
			)
		order by
			case when u.name like %(txt)s then 0 else 1 end,
			case when concat_ws(' ', u.first_name, u.last_name) like %(txt)s then 0 else 1 end,
			u.full_name asc,
			u.name asc
		limit %(start)s, %(page_len)s
		""",
		{
			"role": role,
			"txt": f"%{cstr(txt)}%",
			"start": cint(start),
			"page_len": cint(page_len),
		},
	)


def booking_journey_names(booking):
	"""Every Seal Journey raised for a Tagging Booking — one per vehicle. Falls
	back to the booking's single seal_journey_reference for bookings created
	before per-vehicle journeys."""
	if not booking:
		return []
	names = frappe.get_all(
		"Tagging Booking Seal Journey",
		filters={"parent": booking, "parenttype": "Tagging Booking"},
		pluck="seal_journey",
		order_by="idx",
	)
	names = [n for n in names if n]
	if names:
		return names
	legacy = frappe.db.get_value("Tagging Booking", booking, "seal_journey_reference")
	return [legacy] if legacy else []


def journey_request_for_seal_journey(seal_journey):
	"""The Journey Request covering a Seal Journey: found through its vehicle rows
	(any vehicle of a multi-vehicle request), else the legacy journey_reference."""
	if not seal_journey:
		return None
	parent = frappe.db.get_value(
		"Journey Request Vehicle",
		{"seal_journey": seal_journey, "parenttype": "Journey Request"},
		"parent",
	)
	return parent or frappe.db.get_value("Journey Request", {"journey_reference": seal_journey}, "name")


def journey_vehicle_row(journey_request, seal_journey):
	"""The Journey Request Vehicle row for a Seal Journey, or None (legacy)."""
	if not journey_request or not seal_journey:
		return None
	return frappe.db.get_value(
		"Journey Request Vehicle",
		{"parent": journey_request, "parenttype": "Journey Request", "seal_journey": seal_journey},
		[
			"name",
			"vehicle",
			"registration_number",
			"status",
			"control_room_approver",
			"control_room_approval_date_time",
			"control_room_remarks",
			"seal_return_condition",
			"seal_return_location",
			"retrieval_card_number",
			"actual_tagging_date_time",
			"tagging_location",
			"tagging_remarks",
		],
		as_dict=True,
	)


def _geofence_label(geofence):
	"""Readable name of an Uffizio Geofence, for the text Origin/Destination."""
	if not geofence:
		return None
	return frappe.db.get_value("Uffizio Geofence", geofence, "geofence_name") or geofence
