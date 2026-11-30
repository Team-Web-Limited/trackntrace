import frappe
from frappe import _
from frappe.utils import cint, cstr, flt
from tnt_seal_management.tnt_seal_management.doctype.seal_billing_rate.seal_billing_rate import (
	HOURLY,
	PERIOD_TYPE_DAYS,
	days_spanned_by_hours,
)


CUSTOMER_BILLING_TYPE_FIELD = "custom_billing_type"

# Sentinel meaning "leave this field untouched" — distinct from an explicit
# None, which clears the value.
_UNSET = object()

# Per-customer tax treatment, set from the Set Billing modal. Drives the VAT
# calculation in completed_journeys.py / completed_journeys_report.py — Tax
# Exempt and Zero Rated both mean no VAT is added to the total payable.
TAX_CATEGORY_NORMAL = "Normal Tax (16% VAT)"
TAX_CATEGORY_EXEMPT = "Tax Exempt"
TAX_CATEGORY_ZERO_RATED = "Zero Rated"
TAX_CATEGORY_OPTIONS = (TAX_CATEGORY_NORMAL, TAX_CATEGORY_EXEMPT, TAX_CATEGORY_ZERO_RATED)


def _get_customer_level_assignment_map(customer_names):
	"""Return {customer: billing_rule} for active, customer-level Customer Billing
	Assignments. Highest priority (then most recent) wins per customer."""
	if not customer_names:
		return {}

	rows = frappe.get_all(
		"Customer Billing Assignment",
		filters={
			"assignment_type": "Customer",
			"customer": ["in", list(customer_names)],
			"active": 1,
		},
		fields=["customer", "billing_rule"],
		order_by="priority desc, modified desc",
	)

	mapping = {}
	for row in rows:
		# First row per customer wins thanks to the ordering above.
		mapping.setdefault(row.customer, row.billing_rule)
	return mapping


def _customers_by_billing_type():
	"""{billing_type: {customer, ...}} from each customer's active customer-level
	assignment (the primary rule, as shown in the Billing Type column)."""
	assignments = frappe.get_all(
		"Customer Billing Assignment",
		filters={"assignment_type": "Customer", "active": 1, "is_extra_billing": 0},
		fields=["customer", "billing_rule"],
		order_by="priority asc, modified asc",
	)
	rule_types = {
		r.name: r.billing_type
		for r in frappe.get_all(
			"Seal Billing Rate",
			filters={"name": ["in", list({a.billing_rule for a in assignments if a.billing_rule}) or [""]]},
			fields=["name", "billing_type"],
		)
	}
	# Later rows (higher priority, more recent) win, matching
	# _get_customer_level_assignment_map.
	customer_type = {a.customer: rule_types.get(a.billing_rule) for a in assignments}
	result = {}
	for customer, rate_type in customer_type.items():
		if rate_type:
			result.setdefault(rate_type, set()).add(customer)
	return result


def _can_approve_billing_rate():
	# Finance approves/rejects billing rules (same gate as the Seal Billing Rate
	# approve/reject actions).
	from tnt_seal_management.tnt_seal_management.doctype.seal_billing_rate.seal_billing_rate import (
		can_approve_billing_rules,
	)

	return can_approve_billing_rules()


def _get_rule_label_map(rule_names):
	"""Return {rule_name: (billing_rule_name, billing_type)} for display labels."""
	names = list({r for r in rule_names if r})
	if not names:
		return {}
	rows = frappe.get_all(
		"Seal Billing Rate",
		filters={"name": ["in", names]},
		fields=["name", "billing_rule_name", "billing_type"],
	)
	return {r.name: (r.billing_rule_name or r.name, r.billing_type or "Subscription") for r in rows}


SEED_CUSTOMERS = (
	{
		"customer_name": "Apex Transit Limited",
		"mobile_no": "0703143784",
		"email_id": "apextransit@gmail.com",
	},
	{
		"customer_name": "BlueRoute Logistics Ltd",
		"mobile_no": "0703143785",
		"email_id": "blueroutelogistics@gmail.com",
	},
	{
		"customer_name": "CargoSpan East Africa Ltd",
		"mobile_no": "0703143786",
		"email_id": "cargospan@gmail.com",
	},
	{
		"customer_name": "Delta Haulage Kenya Ltd",
		"mobile_no": "0703143787",
		"email_id": "deltahaulage@gmail.com",
	},
	{
		"customer_name": "Frontier Gate Logistics Ltd",
		"mobile_no": "0703143788",
		"email_id": "frontiergate@gmail.com",
	},
	{
		"customer_name": "HarborBridge Freight Ltd",
		"mobile_no": "0703143789",
		"email_id": "harborbridge@gmail.com",
	},
	{
		"customer_name": "Summit Link Movers Ltd",
		"mobile_no": "0703143790",
		"email_id": "summitlink@gmail.com",
	},
)


def _get_default_customer_group():
	group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
	if group:
		return group

	root_group = frappe.db.get_value("Customer Group", {"parent_customer_group": ""}, "name")
	if root_group:
		return root_group

	return None


def _get_default_territory():
	territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
	if territory:
		return territory

	root_territory = frappe.db.get_value("Territory", {"parent_territory": ""}, "name")
	if root_territory:
		return root_territory

	return None


def ensure_seed_current_customers():
	customer_group = _get_default_customer_group()
	territory = _get_default_territory()
	created = []

	for customer_data in SEED_CUSTOMERS:
		customer_name = customer_data["customer_name"]
		existing = frappe.db.exists("Customer", {"customer_name": customer_name})
		if existing:
			doc = frappe.get_doc("Customer", existing)
			updated = False
			for fieldname in ("mobile_no", "email_id"):
				if not doc.get(fieldname) and customer_data.get(fieldname):
					doc.set(fieldname, customer_data[fieldname])
					updated = True
			if updated:
				doc.save(ignore_permissions=True)
			continue

		doc = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": customer_name,
				"customer_type": "Company",
				"customer_group": customer_group,
				"territory": territory,
				"mobile_no": customer_data["mobile_no"],
				"email_id": customer_data["email_id"],
			}
		)
		doc.insert(ignore_permissions=True)
		created.append(doc.name)

	return created


# The Current Customers page lists customers ticked for the ECTS Division branch
# (Customer.custom_division_ects), whether or not they are also FMS / RECTS.


def _branch_field(system):
	"""Customer branch checkbox a system's Customer Billing lists (PCB = ECTS, RECTs = RECTS)."""
	return "custom_division_rects" if system == "RECTS" else "custom_division_ects"


def get_billing_customer_names(system="TNT"):
	"""Names of the customers listed on Customer Billing (the system's branch
	ticked). Other pages that should only deal with these customers (e.g. the
	Vehicle list) filter on this."""
	return frappe.get_all("Customer", filters={_branch_field(system): 1}, pluck="name")


@frappe.whitelist()
def get_current_customer_list(search=None, status=None, page=1, page_length=25, billing_type=None, system="TNT"):
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length), 1), 100)

	branch = _branch_field(system)
	filters = [[branch, "=", 1]]
	if status == "Active":
		filters.append(["disabled", "=", 0])
	elif status == "Disabled":
		filters.append(["disabled", "=", 1])

	# "Rates" filter: customers whose primary billing rule is of this type
	# (Subscription / Leasing), same vocabulary as the Seal Billing Rates list.
	customers_by_type = _customers_by_billing_type()
	if billing_type in ("Subscription", "Leasing"):
		filters.append(["name", "in", list(customers_by_type.get(billing_type) or []) or [""]])

	or_filters = []
	if search:
		search_text = f"%{search.strip()}%"
		or_filters = [
			["name", "like", search_text],
			["customer_name", "like", search_text],
			["mobile_no", "like", search_text],
			["email_id", "like", search_text],
		]

	customers = frappe.get_list(
		"Customer",
		fields=[
			"name",
			"customer_name",
			"mobile_no",
			"email_id",
			"disabled",
			"modified",
		],
		filters=filters,
		or_filters=or_filters,
		order_by="modified desc, creation desc",
		limit_start=(page - 1) * page_length,
		limit_page_length=page_length,
	)

	# The page edits each customer's customer-level billing assignment directly,
	# so display the rule from that assignment (not the resolved hierarchy).
	assignment_map = _get_customer_level_assignment_map([c.name for c in customers])
	rule_label_map = _get_rule_label_map(assignment_map.values())
	approval_map = dict(
		frappe.get_all(
			"Seal Billing Rate",
			filters={"name": ["in", list(set(assignment_map.values())) or [""]]},
			fields=["name", "approval_status"],
			as_list=True,
		)
	)
	# Journey types a customer's rule covers: its own, plus any Import/Export
	# sibling sharing the rule name (see _find_customer_rule).
	rule_info = {
		r.name: r
		for r in frappe.get_all(
			"Seal Billing Rate",
			filters={"name": ["in", list(set(assignment_map.values())) or [""]]},
			fields=["name", "billing_rule_name", "journey_type", "first_period_amount", "extra_day_rate", "currency"],
		)
	}
	# Outright-purchase flag and seal count from each customer's primary assignment.
	ownership = {}
	for a in frappe.get_all(
		"Customer Billing Assignment",
		filters={
			"assignment_type": "Customer", "customer": ["in", [c.name for c in customers] or [""]],
			"active": 1, "is_extra_billing": 0,
		},
		fields=["customer", "outright_purchase", "owned_seal_count"],
		order_by="priority desc, modified desc",
	):
		ownership.setdefault(a.customer, a)
	# Customers whose billing change is waiting for Finance: their current terms
	# stay in force until it is approved (see _upsert_customer_assignment).
	change_pending = set(
		frappe.get_all(
			"Customer Billing Assignment",
			filters={
				"assignment_type": "Customer",
				"customer": ["in", [c.name for c in customers] or [""]],
				"active": 1,
				"replaces_assignment": ["is", "set"],
			},
			pluck="customer",
		)
	)
	journey_types_by_rule_name = {}
	rule_names = {r.billing_rule_name for r in rule_info.values() if r.billing_rule_name}
	if rule_names:
		for r in frappe.get_all(
			"Seal Billing Rate",
			filters={"billing_rule_name": ["in", list(rule_names)], "active": 1},
			fields=["billing_rule_name", "journey_type"],
		):
			journey_types_by_rule_name.setdefault(r.billing_rule_name, set()).add(r.journey_type or JOURNEY_TYPE_LOCAL)
	for customer in customers:
		rule_name = assignment_map.get(customer.name)
		customer.billing_type = rule_name  # rule docname (kept for compatibility)
		info = rule_label_map.get(rule_name) if rule_name else None
		customer.billing_label = info[0] if info else None
		customer.billing_kind = info[1] if info else None
		customer.billing_rule = rule_name
		customer.billing_change_pending = 1 if customer.name in change_pending else 0
		owned = ownership.get(customer.name)
		customer.outright_purchase = cint(owned.outright_purchase) if owned else 0
		customer.owned_seal_count = cint(owned.owned_seal_count) if owned and owned.outright_purchase else 0
		rule = rule_info.get(rule_name)
		customer.first_period_amount = rule.first_period_amount if rule else None
		customer.extra_day_rate = rule.extra_day_rate if rule else None
		customer.currency = rule.currency if rule else None
		types = journey_types_by_rule_name.get(rule.billing_rule_name, set()) if rule else set()
		if rule:
			types = types | {rule.journey_type or JOURNEY_TYPE_LOCAL}
		customer.journey_types = [t for t in JOURNEY_TYPE_BUCKETS if t in types]
		customer.approval_status = (approval_map.get(rule_name) or "Pending Approval") if rule_name else None

	can_read_billing_rates = frappe.has_permission("Seal Billing Rate", "read")
	can_edit_billing = can_read_billing_rates and frappe.has_permission("Customer", "write")
	can_create_customer = frappe.has_permission("Customer", "create")

	billing_rates = frappe.get_list(
		"Seal Billing Rate",
		fields=["name", "billing_rule_name"],
		filters={"active": 1},
		order_by="billing_rule_name asc, name asc",
	) if can_read_billing_rates else []

	total_rows = frappe.get_list(
		"Customer",
		fields=["count(*) as count"],
		filters=filters,
		or_filters=or_filters,
		limit_page_length=1,
	)
	total = cint(total_rows[0].count) if total_rows else 0

	summary = {"All": 0, "Active": 0, "Disabled": 0}
	summary_rows = frappe.db.sql(
		"""
		select
			ifnull(disabled, 0) as disabled,
			count(*) as count
		from `tabCustomer`
		where {branch} = 1
			{search_clause}
		group by ifnull(disabled, 0)
		""".format(
			branch=branch,
			search_clause="" if not search else """
			and (
				name like %(txt)s
				or customer_name like %(txt)s
				or ifnull(mobile_no, '') like %(txt)s
				or ifnull(email_id, '') like %(txt)s
			)
			"""
		),
		{"txt": f"%{search.strip()}%"} if search else {},
		as_dict=True,
	)
	for row in summary_rows:
		label = "Disabled" if cint(row.disabled) else "Active"
		summary[label] = cint(row.count)
		summary["All"] += cint(row.count)

	division_customers = set(
		frappe.get_all("Customer", filters={branch: 1}, pluck="name")
	)
	summary["RatesAll"] = len(division_customers)
	for rate_type in ("Subscription", "Leasing"):
		summary[rate_type] = len(division_customers & set(customers_by_type.get(rate_type) or ()))

	return {
		"customers": customers,
		"billing_rates": billing_rates,
		"total": total,
		"page": page,
		"page_length": page_length,
		"summary": summary,
		"empty_message": _("Add customers to start tracking active RECTs accounts.")
		if system == "RECTS"
		else _("Add customers to start tracking active PCB accounts."),
		"permissions": {
			"can_create_customer": can_create_customer,
			"can_edit_billing": can_edit_billing,
			"can_grant_portal_access": can_edit_billing,
			"can_approve_billing": _can_approve_billing_rate(),
		},
	}


def _require_portal_access_permission():
	if not frappe.has_permission("Customer", "write") or not frappe.has_permission("User", "create"):
		frappe.throw(_("Not permitted to grant customer portal access."), frappe.PermissionError)


def _find_contact_for_customer(customer, email=None):
	"""Return the Contact linked to ``customer`` that matches ``email`` (or the
	Customer's own mirrored email_id when unset), or None if there is no such
	link — Customer.email_id/mobile_no are Read Only fields mirrored from
	whichever Contact is primary, so this is the same identity the Current
	Customers table already shows the admin."""
	target_email = email or frappe.db.get_value("Customer", customer, "email_id")
	if not target_email:
		return None

	contact_names = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": "Contact", "link_doctype": "Customer", "link_name": customer},
		pluck="parent",
	)
	if not contact_names:
		return None

	match = frappe.get_all(
		"Contact",
		filters={"name": ["in", contact_names], "email_id": target_email},
		fields=["name"],
		limit=1,
	)
	return frappe.get_doc("Contact", match[0].name) if match else None


def _create_contact_for_customer(customer, first_name, last_name, email):
	contact = frappe.get_doc({
		"doctype": "Contact",
		"first_name": first_name,
		"last_name": last_name or "",
		"email_ids": [{"email_id": email, "is_primary": 1}],
		"links": [{"link_doctype": "Customer", "link_name": customer}],
	})
	contact.insert()
	return contact


def _add_customer_portal_user(customer, user):
	"""Link ``user`` on Customer.portal_users if not already present. Saving
	triggers Customer.on_update, which grants the Customer role to every user
	in that table (erpnext.selling.doctype.customer.customer.on_update)."""
	customer_doc = frappe.get_doc("Customer", customer)
	if any(row.user == user for row in customer_doc.portal_users):
		return False

	customer_doc.append("portal_users", {"user": user})
	customer_doc.save()
	return True


@frappe.whitelist()
def grant_customer_portal_access(customer, first_name=None, last_name=None, email=None):
	"""One-click customer registration for the Current Customers page: reuse
	(or create) a Contact, invite it as a Website User if it isn't one already,
	and grant Customer Portal access. Mirrors the manual Contact → "Invite as
	User" → Customer "Portal Users" tab workflow, minus the three separate
	trips through the desk.

	Returns {"status": "needs_contact_details"} when no email is on file and
	none was supplied — the caller should collect first_name/last_name/email
	and call again."""
	_require_portal_access_permission()

	if not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer {0} not found.").format(customer))

	contact = _find_contact_for_customer(customer, email)

	if not contact:
		if not email:
			return {"status": "needs_contact_details"}
		if not first_name:
			frappe.throw(_("Name is required to create a new contact."))
		contact = _create_contact_for_customer(customer, first_name, last_name, email)

	if contact.user:
		user = contact.user
		invited = False
	else:
		from frappe.contacts.doctype.contact.contact import invite_user

		# Existing company-style Contacts often have only company_name set, which
		# makes the User created by invite_user fail its required First Name.
		# Backfill from company_name (or the customer) before inviting.
		if not contact.first_name:
			contact.first_name = contact.company_name or customer
			contact.save(ignore_permissions=True)

		user = invite_user(contact.name)
		invited = True

	newly_linked = _add_customer_portal_user(customer, user)

	if not invited and not newly_linked:
		message = _("{0} already has customer portal access.").format(user)
	elif invited:
		message = _("Invited {0} — a welcome email with password setup instructions was sent.").format(user)
	else:
		message = _("Granted {0} customer portal access.").format(user)

	return {"status": "ok", "user": user, "contact": contact.name, "invited": invited, "message": message}


@frappe.whitelist()
def save_customer_billing_types(updates):
	if isinstance(updates, str):
		updates = frappe.parse_json(updates)

	if not isinstance(updates, list):
		frappe.throw(_("Invalid billing type update payload."))

	if not frappe.has_permission("Customer", "write"):
		frappe.throw(_("Not permitted to update customers."), frappe.PermissionError)

	valid_billing_rates = set(
		frappe.get_all("Seal Billing Rate", filters={"active": 1}, pluck="name")
	)
	saved = 0

	for update in updates:
		customer = (update or {}).get("customer")
		billing_type = (update or {}).get("billing_type") or None

		if not customer or not frappe.db.exists("Customer", customer):
			continue

		if billing_type and billing_type not in valid_billing_rates:
			frappe.throw(
				_("Billing Type {0} is not an active Seal Billing Rate.").format(
					frappe.bold(billing_type)
				)
			)

		_upsert_customer_assignment(customer, billing_type)
		saved += 1

	frappe.db.commit()
	return {"saved": saved}


def _upsert_customer_assignment(
	customer,
	billing_rule,
	effective_from=_UNSET,
	effective_to=_UNSET,
	override_first_period_amount=_UNSET,
	override_currency=_UNSET,
	outright_purchase=_UNSET,
	owned_seal_count=_UNSET,
):
	"""Persist a customer's chosen rule as a customer-level Customer Billing
	Assignment. Reuses the existing row when present, deactivates any extras, and
	clears the assignment when no rule is chosen.

	``effective_from``/``effective_to`` are the customer's own billing window.
	``override_first_period_amount``/``override_currency`` are a per-customer
	Rate/Currency override on top of a shared Subscription rule (see
	billing.apply_billing_overrides) — Leasing callers should pass ``None`` for
	both explicitly (not ``_UNSET``) so a stale Subscription-era override never
	lingers on an assignment that's since moved to Leasing.
	``outright_purchase``/``owned_seal_count`` record whether this customer owns
	their seals outright (independent of billing_type) — the Set Billing
	modal's own Seal Ownership section.

	Pass ``_UNSET`` (the default) to leave whatever is already on the assignment
	untouched — callers that don't deal in per-customer dates (e.g. bulk
	billing-type saves) rely on this. Goes through ``doc.save()`` rather than
	``db.set_value`` so the doctype's validation in
	``customer_billing_assignment.py`` runs.
	"""
	existing = frappe.get_all(
		"Customer Billing Assignment",
		# Only the customer's *primary* assignment — never the Scenario 6 extra
		# leasing agreement (is_extra_billing=1), which is managed separately by
		# set_customer_extra_billing and must survive a primary save untouched.
		filters={"assignment_type": "Customer", "customer": customer, "is_extra_billing": 0},
		fields=["name"],
		order_by="priority desc, modified desc",
	)

	if not billing_rule:
		# Clearing the rule: drop every customer-level assignment for this customer.
		for row in existing:
			frappe.delete_doc("Customer Billing Assignment", row.name, ignore_permissions=True)
		return

	if existing:
		primary = existing[0].name
		doc = frappe.get_doc("Customer Billing Assignment", primary)

		# The current assignment points at an Approved rule and the customer is
		# moving to a different one: that is a billing change, not an edit. Keep
		# the current assignment (journeys billed under it keep its terms) and add
		# the new one beside it, waiting for Finance. It takes over from the
		# approval date — see seal_billing_rate._activate_replacement_assignments.
		if (
			doc.billing_rule != billing_rule
			and doc.active
			and frappe.db.get_value("Seal Billing Rate", doc.billing_rule, "approval_status") == "Approved"
		):
			replacement = {
				"doctype": "Customer Billing Assignment",
				"assignment_type": "Customer",
				"customer": customer,
				"billing_rule": billing_rule,
				"active": 1,
				"replaces_assignment": doc.name,
				# Left open unless the user picked a start: Finance's approval date
				# decides it (_activate_replacement_assignments).
				"effective_from": None if effective_from is _UNSET else effective_from,
				"effective_to": None if effective_to is _UNSET else effective_to,
				"override_first_period_amount": (
					doc.override_first_period_amount if override_first_period_amount is _UNSET else override_first_period_amount
				),
				"override_currency": doc.override_currency if override_currency is _UNSET else override_currency,
				"outright_purchase": doc.outright_purchase if outright_purchase is _UNSET else outright_purchase,
				"owned_seal_count": doc.owned_seal_count if owned_seal_count is _UNSET else owned_seal_count,
			}
			frappe.get_doc(replacement).insert(ignore_permissions=True)
			return

		# Keep the first, point it at the new rule, remove duplicates.
		doc.billing_rule = billing_rule
		doc.active = 1
		if effective_from is not _UNSET:
			doc.effective_from = effective_from
		if effective_to is not _UNSET:
			doc.effective_to = effective_to
		if override_first_period_amount is not _UNSET:
			doc.override_first_period_amount = override_first_period_amount
		if override_currency is not _UNSET:
			doc.override_currency = override_currency
		if outright_purchase is not _UNSET:
			doc.outright_purchase = outright_purchase
		if owned_seal_count is not _UNSET:
			doc.owned_seal_count = owned_seal_count
		doc.save(ignore_permissions=True)
		return

	doc = frappe.get_doc(
		{
			"doctype": "Customer Billing Assignment",
			"assignment_type": "Customer",
			"customer": customer,
			"billing_rule": billing_rule,
			"active": 1,
			"effective_from": None if effective_from is _UNSET else effective_from,
			"effective_to": None if effective_to is _UNSET else effective_to,
			"override_first_period_amount": None if override_first_period_amount is _UNSET else override_first_period_amount,
			"override_currency": None if override_currency is _UNSET else override_currency,
			"outright_purchase": None if outright_purchase is _UNSET else outright_purchase,
			"owned_seal_count": None if owned_seal_count is _UNSET else owned_seal_count,
		}
	)
	doc.insert(ignore_permissions=True)


# ---------------------------------------------------------------------------
# Per-customer billing modal (Set Billing)
# ---------------------------------------------------------------------------

RULE_DISPLAY_FIELDS = [
	"name",
	"billing_rule_name",
	"billing_type",
	"journey_type",
	"rate_type",
	"computation_method",
	"billing_period_type",
	"first_period_days",
	"first_period_hours",
	"first_period_amount",
	"extra_day_rate",
	"extra_hour_rate",
	"owned_rate_per_seal",
	"lease_rate_per_seal",
	"currency",
]

# Rates differ by the kind of seal journey being billed. Import and Export are
# priced identically, so they share a single stored rate set ("Import/Export")
# rather than getting one rule each — the Journey Request's own journey_type
# (Local/Import/Export) maps onto these two buckets via JOURNEY_TYPE_BUCKET.
JOURNEY_TYPE_LOCAL = "Local"
JOURNEY_TYPE_IMPORT_EXPORT = "Import/Export"
JOURNEY_TYPE_BUCKETS = (JOURNEY_TYPE_LOCAL, JOURNEY_TYPE_IMPORT_EXPORT)
JOURNEY_TYPE_BUCKET = {
	"Local": JOURNEY_TYPE_LOCAL,
	"Import": JOURNEY_TYPE_IMPORT_EXPORT,
	"Export": JOURNEY_TYPE_IMPORT_EXPORT,
	# The UI calls the Import/Export set "International".
	"International": JOURNEY_TYPE_IMPORT_EXPORT,
	JOURNEY_TYPE_IMPORT_EXPORT: JOURNEY_TYPE_IMPORT_EXPORT,
}


def _resolve_journey_type(journey_type):
	"""Normalise a caller-supplied journey type onto one of the two stored
	buckets. Defaults to Local, which is the customer's primary rule and the
	only one that existed before per-journey-type rates."""
	if not journey_type:
		return JOURNEY_TYPE_LOCAL
	bucket = JOURNEY_TYPE_BUCKET.get(journey_type)
	if not bucket:
		frappe.throw(_("Invalid Journey Type {0}.").format(journey_type))
	return bucket


def _customer_rule_name(customer_name):
	"""Auto-name for a customer's private rule. Both journey-type rate sets
	share the one name — they're the same customer's contract, told apart by
	``journey_type`` (surfaced as its own column on the Billing Rates page so
	the approver can still distinguish them)."""
	return f"{customer_name} BR"


@frappe.whitelist()
def get_customer_billing(customer):
	"""Prefill payload for the Set Billing modal: the customer's current
	assignment. Neither billing type picks from a shared list anymore — both
	are private, per-customer contracts entered directly in the modal, so
	``current.rule`` carries their terms for prefill (rate_type/
	billing_period_type/first_period_amount/etc. for Subscription, the same
	fields for Leasing)."""
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer not found."))

	current = {
		"billing_type": "Subscription",
		"billing_rule": None,
		"rule": None,
		"period_from_date": None,
		"period_to_date": None,
		"outright_purchase": 0,
		"owned_seal_count": 0,
	}

	assignment = frappe.db.get_value(
		"Customer Billing Assignment",
		# Primary assignment only — the Scenario 6 extra leasing agreement
		# (is_extra_billing=1) has its own prefill (get_customer_extra_billing).
		{"assignment_type": "Customer", "customer": customer, "active": 1, "is_extra_billing": 0},
		[
			"billing_rule", "effective_from", "effective_to",
			"override_first_period_amount", "override_currency",
			"outright_purchase", "owned_seal_count",
		],
		order_by="priority desc, modified desc",
		as_dict=True,
	)
	if assignment:
		# Seal Ownership is independent of billing_type/billing_rule, so it's
		# carried whenever an assignment exists, even if the rule lookup below
		# doesn't resolve.
		current["outright_purchase"] = cint(assignment.outright_purchase)
		current["owned_seal_count"] = cint(assignment.owned_seal_count)

	if assignment and assignment.billing_rule:
		rule = frappe.db.get_value(
			"Seal Billing Rate", assignment.billing_rule, RULE_DISPLAY_FIELDS, as_dict=True
		)
		if rule:
			# Prefill with this customer's own effective Rate/Currency (the
			# override, if one is set) rather than the shared rule's raw values —
			# reopening the modal should show what actually bills them.
			# override_first_period_amount is a Currency field (Frappe hard-codes
			# these as NOT NULL DEFAULT 0), so it can never truly be empty once an
			# assignment exists — almost every assignment sits at its untouched
			# default of 0.0. A positive value is the only override we can
			# reliably tell apart from "unset" (see billing.apply_billing_overrides,
			# which has the same fix for the same reason).
			if flt(assignment.override_first_period_amount) > 0:
				rule.first_period_amount = assignment.override_first_period_amount
			if assignment.override_currency:
				rule.currency = assignment.override_currency

			current.update(
				{
					"billing_type": rule.billing_type or "Subscription",
					"billing_rule": rule.name,
					"rule": rule,
					# The customer's own slice of the rule's company-wide validity window.
					"period_from_date": assignment.effective_from,
					"period_to_date": assignment.effective_to,
				}
			)

	# Both journey-type rate sets, so the modal can swap between them without a
	# round trip. Local mirrors current["rule"] (the assignment-resolved rule,
	# overrides applied); Import/Export is looked up by name since it has no
	# assignment of its own. A missing set comes back as None — the modal shows
	# blank rate fields, which is how a new Import/Export set gets entered.
	customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	rules_by_journey_type = {JOURNEY_TYPE_LOCAL: current["rule"]}
	alt_rule = frappe.db.get_value(
		"Seal Billing Rate",
		{
			"billing_rule_name": _customer_rule_name(customer_name),
			"journey_type": JOURNEY_TYPE_IMPORT_EXPORT,
		},
		RULE_DISPLAY_FIELDS,
		as_dict=True,
	)
	rules_by_journey_type[JOURNEY_TYPE_IMPORT_EXPORT] = alt_rule or None

	return {
		"customer": customer,
		"customer_name": customer_name,
		"current": current,
		"rules_by_journey_type": rules_by_journey_type,
		"tax_category": frappe.db.get_value("Customer", customer, "custom_tax_category") or TAX_CATEGORY_NORMAL,
	}


@frappe.whitelist()
def set_customer_billing(
	customer,
	billing_type,
	billing_rule=None,
	rate_type=None,
	computation_method=None,
	billing_period_type=None,
	period_from_date=None,
	period_to_date=None,
	first_period_days=None,
	first_period_amount=None,
	extra_day_rate=None,
	extra_hour_rate=None,
	currency=None,
	tax_category=None,
	first_period_hours=None,
	outright_purchase=None,
	owned_seal_count=None,
	journey_type=None,
	owned_rate_per_seal=None,
	lease_rate_per_seal=None,
):
	"""Assign billing to the customer.

	Neither billing type picks from a shared list of pre-approved rate cards
	anymore — both are private, per-customer contracts entered directly here
	and saved onto the customer's own auto-named rule ("<Customer> BR"):

	- Subscription: classified as ``rate_type`` (Flat Rate — a fixed charge
	  per journey — or Non-Flat Rate — First Period Amount per started period)
	  with ``billing_period_type`` (the modal's "Frequency") driving
	  ``first_period_days`` — see ``_upsert_customer_subscription_rule``.
	- Leasing has never had a rule to pick — its terms
	  (``first_period_days``/``first_period_amount``/``extra_day_rate``/
	  ``currency``) are entered directly here — see
	  ``_upsert_customer_leasing_rule``.

	``computation_method`` (Simple/Compound) applies to Leasing and to a
	Non-Flat Rate Subscription. Compound never uses ``extra_day_rate`` (a
	partial period bills a full one — see
	completed_journeys._compute_compound_charge), so it isn't required then
	and is stored as 0.

	``period_from_date``/``period_to_date`` are the customer's own billing
	window. ``outright_purchase``/``owned_seal_count`` (Set Billing modal's
	Seal Ownership section) record whether this customer owns their seals
	outright — independent of ``billing_type``, so captured the same way for
	both Subscription and Leasing.

	``journey_type`` selects which of the customer's two rate sets this save
	targets — ``Local`` (the primary rule, and the only one carrying the
	contract-level settings) or ``Import/Export`` (a sibling rule holding only
	its own rates). Saving the Import/Export set deliberately touches nothing
	but that rule: the assignment, tax category, seal-ownership flags and the
	recurring Subscription all belong to the customer as a whole, not to one
	journey type, and rewriting them from the alternate tab would clobber the
	Local contract. ``owned_rate_per_seal``/``lease_rate_per_seal`` are stored
	per journey type; only the Local values feed the live Subscription (see
	seal_lease_billing.py), so an Import/Export rate never double-bills the
	customer's recurring fee."""
	if not frappe.has_permission("Customer", "write"):
		frappe.throw(_("Not permitted to update customers."), frappe.PermissionError)
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer not found."))

	journey_type = _resolve_journey_type(journey_type)
	# Only the Local save owns the customer-wide contract (assignment, tax
	# category, disabled flag). The Import/Export save is rates-only.
	is_primary_journey_type = journey_type == JOURNEY_TYPE_LOCAL

	if tax_category and is_primary_journey_type:
		if tax_category not in TAX_CATEGORY_OPTIONS:
			frappe.throw(_("Invalid tax category."))
		frappe.db.set_value("Customer", customer, "custom_tax_category", tax_category)

	outright_purchase = cint(outright_purchase)
	if outright_purchase and cint(owned_seal_count) <= 0:
		frappe.throw(_("Enter the Number of Seals Owned for an Outright Purchase."))
	owned_seal_count = cint(owned_seal_count) if outright_purchase else 0

	# Mirrors the Set Billing modal's own guard (current_customer_list.js) —
	# enforced here too since this endpoint is reachable directly, not just via
	# the UI. An outright-purchase customer is always Subscription-billed per
	# journey (Scenario 5); any leasing for them belongs on the Extra Billing
	# agreement (Scenario 6), never as their primary Leasing rate (Scenario 4).
	if outright_purchase and billing_type == "Leasing":
		frappe.throw(
			_("Customers who own their seals outright cannot be billed as Leasing here. Use the Extra Billing agreement instead.")
		)

	customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer

	if computation_method not in (None, "", "Simple", "Compound"):
		frappe.throw(_("Invalid Computation."))

	# Hourly: First Period Hours replaces First Period Days (which becomes the
	# whole days those hours span), and each started hour past it is billed at
	# the Extra Hour Rate. Compound pools days, so it isn't offered with Hourly.
	is_hourly = billing_period_type == HOURLY
	if is_hourly:
		if cint(first_period_hours) <= 0:
			frappe.throw(_("Enter First Period Hours."))
		if computation_method == "Compound":
			frappe.throw(_("Hourly billing can't use Compound computation."))
		first_period_days = days_spanned_by_hours(first_period_hours)
	first_period_hours = cint(first_period_hours) if is_hourly else 0

	if billing_type == "Leasing":
		# Billing Rule for Leasing: Non-Flat Rate (the default, and what every
		# Leasing rule was before it had one) is day-tiered — First Period
		# Amount + Extra Day Rate, Simple or Compound. Flat Rate is one fixed
		# Rate per journey: no Extra Day Rate, always Simple.
		rate_type = rate_type or "Non-Flat Rate"
		if rate_type not in ("Flat Rate", "Non-Flat Rate"):
			frappe.throw(_("Choose a Rate Type — Flat Rate or Non-Flat Rate."))
		is_flat = rate_type == "Flat Rate"
		is_compound = not is_flat and computation_method == "Compound"
		uses_extra_rate = not is_flat and not is_compound
		# A Daily rule's first period is 24 hrs and what runs past it is billed per
		# hour (Extra Hour Rate) rather than per day.
		is_daily = billing_period_type == "Daily"
		bills_by_hour = is_daily or is_hourly
		uses_extra_day_rate = uses_extra_rate and not bills_by_hour
		uses_extra_hour_rate = uses_extra_rate and bills_by_hour
		if not first_period_days or first_period_amount in (None, ""):
			frappe.throw(_("Enter First Period Days and First Period Amount."))
		if uses_extra_day_rate and extra_day_rate in (None, ""):
			frappe.throw(_("Enter the Extra Day Rate."))
		if uses_extra_hour_rate and extra_hour_rate in (None, ""):
			frappe.throw(_("Enter the Extra Hour Rate."))

		# Frequency drives First Period Days for Leasing too (Set Billing modal);
		# derived here rather than in Seal Billing Rate.validate, which leaves
		# every Leasing rule's days alone — the Extra Billing leasing rule
		# carries no Frequency of its own, only the doctype's default.
		first_period_days = PERIOD_TYPE_DAYS.get(billing_period_type) or first_period_days
		rule_name = _upsert_customer_leasing_rule(
			customer,
			customer_name,
			first_period_days,
			first_period_amount,
			extra_day_rate if uses_extra_day_rate else 0,
			currency,
			journey_type=journey_type,
			owned_rate_per_seal=owned_rate_per_seal,
			lease_rate_per_seal=lease_rate_per_seal,
			extra_hour_rate=extra_hour_rate if uses_extra_hour_rate else 0,
			computation_method="Compound" if is_compound else "Simple",
			billing_period_type=billing_period_type or "Custom",
			rate_type=rate_type,
			first_period_hours=first_period_hours,
		)
		if is_primary_journey_type:
			_upsert_customer_assignment(
				customer,
				rule_name,
				effective_from=period_from_date or None,
				effective_to=period_to_date or None,
				# Leasing already bills off the customer's own fully private rate —
				# clear out any override left over from a prior Subscription
				# assignment so it can never silently apply here.
				override_first_period_amount=None,
				override_currency=None,
				outright_purchase=outright_purchase,
				owned_seal_count=owned_seal_count,
			)

		if is_primary_journey_type:
			_ensure_international_defaults(customer_name, rule_name)

		frappe.db.commit()
		rule = frappe.db.get_value(
			"Seal Billing Rate", rule_name, ["name", "billing_rule_name", "billing_type"], as_dict=True
		)
		return {
			"customer": customer,
			"billing_rule": rule.name,
			"billing_rule_name": rule.billing_rule_name,
			"billing_type": rule.billing_type,
		}

	if rate_type not in ("Flat Rate", "Non-Flat Rate"):
		frappe.throw(_("Choose a Rate Type — Flat Rate or Non-Flat Rate."))
	if not billing_period_type:
		frappe.throw(_("Choose a Frequency."))
	if first_period_amount in (None, ""):
		frappe.throw(_("Enter the Rate."))
	# Computation (Simple/Compound) only applies to Non-Flat Rate — Flat Rate
	# has no per-journey day-tiering to batch, so it's always Simple.
	resolved_computation = computation_method if rate_type == "Non-Flat Rate" and computation_method else "Simple"
	# Frequency drives First Period Days (Seal Billing Rate re-derives it for
	# any standard Frequency); Custom/Days need it entered.
	if cint(first_period_days) <= 0:
		frappe.throw(_("Enter First Period Days."))

	rule_name = _upsert_customer_subscription_rule(
		customer,
		customer_name,
		rate_type,
		resolved_computation,
		billing_period_type,
		first_period_days,
		first_period_amount,
		# Subscription never uses Extra Day Rate — past the first period each
		# started period is a full renewal (billing.compute_billing_amount).
		0,
		currency,
		journey_type=journey_type,
		owned_rate_per_seal=owned_rate_per_seal,
		lease_rate_per_seal=lease_rate_per_seal,
		# A Daily Non-Flat Rate Subscription bills hours past its first 24 hrs
		# at this rate instead of renewing the period.
		extra_hour_rate=(
			flt(extra_hour_rate)
			if billing_period_type in ("Daily", HOURLY)
			and rate_type == "Non-Flat Rate"
			and resolved_computation != "Compound"
			else 0
		),
		first_period_hours=first_period_hours,
	)
	if is_primary_journey_type:
		_upsert_customer_assignment(
			customer,
			rule_name,
			effective_from=period_from_date or None,
			effective_to=period_to_date or None,
			# Subscription now bills off the customer's own fully private rate too
			# (same as Leasing) — no shared rule left to override on top of.
			override_first_period_amount=None,
			override_currency=None,
			outright_purchase=outright_purchase,
			owned_seal_count=owned_seal_count,
		)

	if is_primary_journey_type:
		_ensure_international_defaults(customer_name, rule_name)

	frappe.db.commit()
	rule = frappe.db.get_value(
		"Seal Billing Rate", rule_name, ["name", "billing_rule_name", "billing_type"], as_dict=True
	)
	return {
		"customer": customer,
		"billing_rule": rule.name,
		"billing_rule_name": rule.billing_rule_name,
		"billing_type": rule.billing_type,
	}


_INTERNATIONAL_COPY_FIELDS = (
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


def _ensure_international_defaults(customer_name, local_rule_name):
	"""A customer's International (stored "Import/Export") rates default to
	their Local rates: the first time Local billing is set and no International
	set exists yet, copy it across. After that International keeps following
	Local (each Local approval copies the terms over) until it is saved with
	different terms via Set Billing -> Journey Type — see
	seal_billing_rate.sync_import_export_with_local. The copy goes through the
	normal approval gate like any other rule."""
	expected_name = _customer_rule_name(customer_name)
	if frappe.db.exists(
		"Seal Billing Rate",
		{"billing_rule_name": expected_name, "journey_type": JOURNEY_TYPE_IMPORT_EXPORT},
	):
		return

	local = frappe.db.get_value(
		"Seal Billing Rate", local_rule_name, list(_INTERNATIONAL_COPY_FIELDS), as_dict=True
	)
	if not local:
		return

	frappe.flags.in_import = True
	try:
		frappe.get_doc(
			{
				"doctype": "Seal Billing Rate",
				"billing_rule_name": expected_name,
				"journey_type": JOURNEY_TYPE_IMPORT_EXPORT,
				"active": 1,
				"is_global_default": 0,
				**local,
			}
		).insert(ignore_permissions=True)
	finally:
		frappe.flags.in_import = False


def _find_customer_rule(expected_name, billing_type, journey_type):
	"""Locate one of a customer's private rules.

	The Local rule is reachable through the customer's active assignment, but
	the Import/Export sibling deliberately has no assignment of its own (it
	only carries a rate set). Since both share ``billing_rule_name``, the pair
	is told apart by ``journey_type``. Scoped to billing_type too, so a rule
	that has since switched type is rebuilt rather than silently reused with
	the wrong shape."""
	row = frappe.db.get_value(
		"Seal Billing Rate",
		{
			"billing_rule_name": expected_name,
			"billing_type": billing_type,
			"journey_type": journey_type,
		},
		["name"],
		as_dict=True,
	)
	return row.name if row else None


def _upsert_customer_leasing_rule(
	customer,
	customer_name,
	first_period_days,
	first_period_amount,
	extra_day_rate,
	currency=None,
	journey_type=None,
	owned_rate_per_seal=None,
	lease_rate_per_seal=None,
	computation_method="Simple",
	billing_period_type=None,
	rate_type="Non-Flat Rate",
	extra_hour_rate=0,
	first_period_hours=0,
):
	"""Create or update the customer's private Leasing rate, auto-named
	"<Customer Name> BR". There is exactly one per customer — found via the
	customer's current Customer Billing Assignment, not a separate lookup table.

	"Leasing" is intentionally no longer one of Seal Billing Rate.billing_type's
	Select options (that field is now Subscription-only, to keep the Billing Rate
	page limited to shared rate cards). Writes here run under
	``frappe.flags.in_import`` to bypass that per-field options check — the same
	escape hatch Frappe's own Data Import tooling uses for values outside the
	current option list — while every other validation on the doctype (pricing,
	single-global-default, etc.) still runs normally."""
	journey_type = _resolve_journey_type(journey_type)
	expected_name = _customer_rule_name(customer_name)
	existing_rule = None

	if journey_type == JOURNEY_TYPE_LOCAL:
		current_rule_name = frappe.db.get_value(
			"Customer Billing Assignment",
			{"assignment_type": "Customer", "customer": customer, "active": 1},
			"billing_rule",
			order_by="priority desc, modified desc",
		)
		if current_rule_name:
			row = frappe.db.get_value(
				"Seal Billing Rate", current_rule_name, ["name", "billing_type", "journey_type"], as_dict=True
			)
			# Guard on journey_type as well: the two sets share a name, so the
			# assignment must never be followed into the Import/Export sibling.
			if row and row.billing_type == "Leasing" and (row.journey_type or JOURNEY_TYPE_LOCAL) == JOURNEY_TYPE_LOCAL:
				existing_rule = row.name
	else:
		# No assignment points at the Import/Export sibling — find it directly.
		existing_rule = _find_customer_rule(expected_name, "Leasing", journey_type)

	values = {
		"billing_rule_name": expected_name,
		"billing_type": "Leasing",
		"journey_type": journey_type,
		"active": 1,
		"is_global_default": 0,
		# Leasing rules now require Finance approval
		# workflow that applies to shared Subscription rate cards.
		"currency": currency or "KES",
		"first_period_days": cint(first_period_days),
		"first_period_hours": cint(first_period_hours),
		"first_period_amount": flt(first_period_amount),
		"extra_day_rate": flt(extra_day_rate),
		"extra_hour_rate": flt(extra_hour_rate),
		"owned_rate_per_seal": flt(owned_rate_per_seal),
		"lease_rate_per_seal": flt(lease_rate_per_seal),
		"computation_method": computation_method or "Simple",
		"billing_period_type": billing_period_type or "Custom",
		"rate_type": rate_type or "Non-Flat Rate",
	}

	frappe.flags.in_import = True
	try:
		doc = _write_customer_rule(existing_rule, values, journey_type)
	finally:
		frappe.flags.in_import = False

	return doc.name


def _rule_terms_changed(doc, values):
	"""True when ``values`` change any term Finance approves on ``doc``."""
	from tnt_seal_management.tnt_seal_management.doctype.seal_billing_rate.seal_billing_rate import (
		_NUMERIC_TERMS,
		APPROVAL_WATCHED_FIELDS,
	)

	for field in APPROVAL_WATCHED_FIELDS:
		if field not in values:
			continue
		if field in _NUMERIC_TERMS:
			if flt(doc.get(field)) != flt(values[field]):
				return True
		elif field in ("active", "is_global_default"):
			if cint(doc.get(field)) != cint(values[field]):
				return True
		elif cstr(doc.get(field)) != cstr(values[field]):
			return True
	return False


def _write_customer_rule(existing_rule, values, journey_type):
	"""Save a customer's private rule. An *Approved* Local rule whose terms change
	is never edited in place — journeys billed under it must keep its terms — so
	the change is a new rule (pending Finance approval) and the old one stays in
	force until it is approved (see _upsert_customer_assignment and
	seal_billing_rate._activate_replacement_assignments). A rule nobody has
	approved yet, and the Import/Export set (which has no dated assignment), are
	edited in place."""
	if existing_rule:
		doc = frappe.get_doc("Seal Billing Rate", existing_rule)
		if (
			journey_type == JOURNEY_TYPE_LOCAL
			and doc.approval_status == "Approved"
			and _rule_terms_changed(doc, values)
		):
			doc = frappe.get_doc({"doctype": "Seal Billing Rate", **values})
			doc.insert(ignore_permissions=True)
			return doc
		doc.update(values)
		doc.save(ignore_permissions=True)
		return doc
	doc = frappe.get_doc({"doctype": "Seal Billing Rate", **values})
	doc.insert(ignore_permissions=True)
	return doc


def _upsert_customer_subscription_rule(
	customer,
	customer_name,
	rate_type,
	computation_method,
	billing_period_type,
	first_period_days,
	first_period_amount,
	extra_day_rate,
	currency=None,
	journey_type=None,
	owned_rate_per_seal=None,
	lease_rate_per_seal=None,
	extra_hour_rate=0,
	first_period_hours=0,
):
	"""Create or update the customer's private Subscription rate, auto-named
	"<Customer Name> BR" — same mechanism as ``_upsert_customer_leasing_rule``,
	just billing_type Subscription. Reused only when the customer's *current*
	assignment already points at a rule bearing this exact auto-generated
	name — never a rule with any other name, so an old shared rate card (one
	of the previously-picked, Managing-Director-approved cards other
	customers may still reference) is never mutated in place.

	rate_type classifies the private rule as Flat Rate (a fixed charge per
	journey) or Non-Flat Rate (First Period Amount per started period of
	first_period_days — see billing.compute_billing_amount). extra_day_rate
	is always zeroed by the caller. billing_period_type is the modal's
	"Frequency", which drives first_period_days (Custom/Days: entered).

	computation_method (Non-Flat Rate only — caller forces "Simple" for Flat
	Rate) is Simple (each journey billed on its own day count, the historical
	behavior — see Seal Journey.set_billing) or Compound (the per-journey
	charge is zeroed and instead batched across every journey billed together
	at Sales Order generation time — see completed_journeys.generate_sales_order
	/ _billing_summary's compound_charges)."""
	journey_type = _resolve_journey_type(journey_type)
	expected_name = _customer_rule_name(customer_name)
	existing_rule = None

	if journey_type == JOURNEY_TYPE_LOCAL:
		current_rule_name = frappe.db.get_value(
			"Customer Billing Assignment",
			{"assignment_type": "Customer", "customer": customer, "active": 1},
			"billing_rule",
			order_by="priority desc, modified desc",
		)
		if current_rule_name:
			row = frappe.db.get_value(
				"Seal Billing Rate",
				current_rule_name,
				["name", "billing_type", "billing_rule_name", "journey_type"],
				as_dict=True,
			)
			# Guard on journey_type as well: the two sets share a name, so the
			# assignment must never be followed into the Import/Export sibling.
			if (
				row
				and row.billing_type == "Subscription"
				and row.billing_rule_name == expected_name
				and (row.journey_type or JOURNEY_TYPE_LOCAL) == JOURNEY_TYPE_LOCAL
			):
				existing_rule = row.name
	else:
		# No assignment points at the Import/Export sibling — find it directly.
		existing_rule = _find_customer_rule(expected_name, "Subscription", journey_type)

	values = {
		"billing_rule_name": expected_name,
		"billing_type": "Subscription",
		"journey_type": journey_type,
		"rate_type": rate_type,
		"computation_method": computation_method,
		"active": 1,
		"is_global_default": 0,
		"currency": currency or "KES",
		"billing_period_type": billing_period_type,
		"first_period_days": cint(first_period_days),
		"first_period_hours": cint(first_period_hours),
		"first_period_amount": flt(first_period_amount),
		"extra_day_rate": flt(extra_day_rate),
		"extra_hour_rate": flt(extra_hour_rate),
		"owned_rate_per_seal": flt(owned_rate_per_seal),
		"lease_rate_per_seal": flt(lease_rate_per_seal),
	}

	# frappe.flags.in_import bypasses the Select options check on
	# billing_period_type for a value like "Bi-Weekly" not yet in every
	# existing rule's option list, and lets this private rule skip the
	# Finance approval workflow meant for shared rate cards — same
	# escape hatch _upsert_customer_leasing_rule already relies on.
	frappe.flags.in_import = True
	try:
		doc = _write_customer_rule(existing_rule, values, journey_type)
	finally:
		frappe.flags.in_import = False

	return doc.name


# ---------------------------------------------------------------------------
# Extra Billing — Scenario 6 (leasing agreement on top of a Subscription)
# ---------------------------------------------------------------------------
#
# An outright-purchase customer billed per journey on Subscription can also
# lease extra seals. That leasing agreement is a *second* Customer Billing
# Assignment (is_extra_billing=1) pointing at the customer's own auto-named
# "<Customer> Extra BR" leasing rule — it coexists with the primary
# Subscription assignment rather than replacing it (see _upsert_customer_assignment
# and billing._resolve_assignment, both scoped to is_extra_billing=0). The
# per-journey billing engine applies it at tagging (see
# billing.resolve_customer_extra_billing / seal_journey.set_billing).


def _find_extra_billing_assignment(customer):
	"""Name of the customer's extra-billing assignment (is_extra_billing=1), or
	None. There is at most one per customer."""
	rows = frappe.get_all(
		"Customer Billing Assignment",
		filters={"assignment_type": "Customer", "customer": customer, "is_extra_billing": 1},
		fields=["name"],
		order_by="modified desc",
	)
	return rows[0].name if rows else None


def _upsert_customer_extra_leasing_rule(
	customer, customer_name, first_period_days, first_period_amount, extra_day_rate, currency=None
):
	"""Create or update the customer's private *extra* Leasing rate, auto-named
	"<Customer Name> Extra BR" — the sibling of _upsert_customer_leasing_rule for
	the Scenario 6 extra agreement, found via the extra-billing assignment so it
	stays distinct from the customer's primary "<Customer Name> BR" rule."""
	existing_rule = None
	extra_assignment = _find_extra_billing_assignment(customer)
	if extra_assignment:
		current_rule_name = frappe.db.get_value("Customer Billing Assignment", extra_assignment, "billing_rule")
		if current_rule_name:
			row = frappe.db.get_value("Seal Billing Rate", current_rule_name, ["name", "billing_type"], as_dict=True)
			if row and row.billing_type == "Leasing":
				existing_rule = row.name

	values = {
		"billing_rule_name": f"{customer_name} Extra BR",
		"billing_type": "Leasing",
		"active": 1,
		"is_global_default": 0,
		# Leasing rules now require Finance approval
		# workflow that applies to shared Subscription rate cards.
		"currency": currency or "KES",
		"first_period_days": cint(first_period_days),
		"first_period_amount": flt(first_period_amount),
		"extra_day_rate": flt(extra_day_rate),
	}

	# See _upsert_customer_leasing_rule: bypass the (Subscription-only) billing_type
	# options check while keeping every other doctype validation.
	frappe.flags.in_import = True
	try:
		if existing_rule:
			doc = frappe.get_doc("Seal Billing Rate", existing_rule)
			doc.update(values)
			doc.save(ignore_permissions=True)
		else:
			doc = frappe.get_doc({"doctype": "Seal Billing Rate", **values})
			doc.insert(ignore_permissions=True)
	finally:
		frappe.flags.in_import = False

	return doc.name


def _upsert_extra_billing_assignment(customer, billing_rule, active, effective_from, effective_to):
	"""Persist the customer's single extra-billing (is_extra_billing=1)
	assignment, independent of the primary one."""
	existing = frappe.get_all(
		"Customer Billing Assignment",
		filters={"assignment_type": "Customer", "customer": customer, "is_extra_billing": 1},
		fields=["name"],
		order_by="modified desc",
	)
	if existing:
		doc = frappe.get_doc("Customer Billing Assignment", existing[0].name)
		doc.billing_rule = billing_rule
		doc.active = cint(active)
		doc.is_extra_billing = 1
		doc.effective_from = effective_from
		doc.effective_to = effective_to
		doc.save(ignore_permissions=True)
		for row in existing[1:]:
			frappe.delete_doc("Customer Billing Assignment", row.name, ignore_permissions=True)
		return doc.name

	doc = frappe.get_doc(
		{
			"doctype": "Customer Billing Assignment",
			"assignment_type": "Customer",
			"customer": customer,
			"billing_rule": billing_rule,
			"active": cint(active),
			"is_extra_billing": 1,
			"effective_from": effective_from,
			"effective_to": effective_to,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


@frappe.whitelist()
def get_customer_extra_billing(customer):
	"""Prefill payload for the Set Billing modal's Extra Billing tab: the
	customer's extra leasing agreement (if any), whether it's active, and its
	leasing terms + customer period."""
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer not found."))

	empty = {
		"active": 0,
		"first_period_days": None,
		"first_period_amount": None,
		"extra_day_rate": None,
		"currency": "KES",
		"period_from_date": None,
		"period_to_date": None,
	}

	name = _find_extra_billing_assignment(customer)
	if not name:
		return empty

	assignment = frappe.db.get_value(
		"Customer Billing Assignment",
		name,
		["billing_rule", "active", "effective_from", "effective_to"],
		as_dict=True,
	)
	rule = (
		frappe.db.get_value(
			"Seal Billing Rate",
			assignment.billing_rule,
			["first_period_days", "first_period_amount", "extra_day_rate", "currency"],
			as_dict=True,
		)
		if assignment and assignment.billing_rule
		else None
	)

	return {
		"active": cint(assignment.active) if assignment else 0,
		"first_period_days": rule.first_period_days if rule else None,
		"first_period_amount": rule.first_period_amount if rule else None,
		"extra_day_rate": rule.extra_day_rate if rule else None,
		"currency": (rule.currency if rule else None) or "KES",
		"period_from_date": assignment.effective_from if assignment else None,
		"period_to_date": assignment.effective_to if assignment else None,
	}


@frappe.whitelist()
def set_customer_extra_billing(
	customer,
	activate,
	first_period_days=None,
	first_period_amount=None,
	extra_day_rate=None,
	currency=None,
	period_from_date=None,
	period_to_date=None,
):
	"""Upsert the customer's Scenario 6 extra leasing agreement. When ``activate``
	is on the leasing terms are required and the extra assignment is (re)activated;
	when off, an existing agreement is deactivated (its terms are preserved so it
	can be re-activated later)."""
	if not frappe.has_permission("Customer", "write"):
		frappe.throw(_("Not permitted to update customers."), frappe.PermissionError)
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer not found."))

	activate = cint(activate)
	has_terms = (
		first_period_days
		and first_period_amount not in (None, "")
		and extra_day_rate not in (None, "")
	)

	if activate and not has_terms:
		frappe.throw(_("Enter First Period Days, First Period Amount and Extra Day Rate for Extra Billing."))

	existing = _find_extra_billing_assignment(customer)

	# Nothing to store and nothing to keep active — just make sure any prior
	# agreement is switched off.
	if not activate and not has_terms:
		if existing:
			frappe.db.set_value("Customer Billing Assignment", existing, "active", 0)
			frappe.db.commit()
		return {"customer": customer, "active": 0}

	customer_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	rule_name = _upsert_customer_extra_leasing_rule(
		customer, customer_name, first_period_days, first_period_amount, extra_day_rate, currency
	)
	assignment_name = _upsert_extra_billing_assignment(
		customer,
		rule_name,
		active=activate,
		effective_from=period_from_date or None,
		effective_to=period_to_date or None,
	)

	frappe.db.commit()
	return {
		"customer": customer,
		"assignment": assignment_name,
		"billing_rule": rule_name,
		"active": activate,
	}
