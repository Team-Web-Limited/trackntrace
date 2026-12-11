// Copyright (c) 2026, teamweb and contributors
// For license information, please see license.txt

frappe.ui.form.on("Seal Device", {
	seal_category(frm) {
		_set_leased_to(frm);
		// A leased seal is owned by the company; the server sets it on save too.
		frm.set_value(
			"seal_owner",
			frm.doc.seal_category === "Outright Purchase" ? null : frappe.defaults.get_global_default("company")
		);
	},
	refresh(frm) {
		// RECTs only for now: a saved Outright Purchase belongs to its customer for good (enforced
		// server-side too): the category and the owner can't be changed.
		const locked = !frm.is_new() && frm.doc.belongs_to === "RECTs" && frm.doc.seal_category === "Outright Purchase" && !!frm.doc.category_customer;
		frm.set_df_property("seal_category", "read_only", locked ? 1 : 0);
		frm.set_df_property("category_customer", "read_only", locked ? 1 : 0);
		// Back returns to the dashboard of the module the user is in (TNT or RECTs).
		frm.add_custom_button(__("Back"), () => {
			const route = _seal_module(frm) === "RECTS" ? "seal-device-dashboard/rects" : "seal-device-dashboard";
			frappe.set_route(...route.split("/"));
		});

		if (!frm.is_new()) {
			_add_sync_button(frm);
			if (locked) _add_replace_button(frm);
			// RECTs seals are handed over by the Seal Manager role alone.
			const can_transfer =
				frm.doc.belongs_to !== "RECTs" ||
				frappe.user.has_role("Seal Manager") ||
				frappe.session.user === "Administrator";
			if (can_transfer) frm.add_custom_button(
				__("Transfer Custody"),
				() => window.tnt_transfer_seals([frm.doc.name], () => frm.reload_doc()),
				__("Actions")
			);
		}
	},
});

// Swap a seal the customer bought for one from the store (replace_sold_seal).
function _add_replace_button(frm) {
	if (!["Seal Manager", "System Manager"].some((r) => frappe.user.has_role(r))) return;
	const api = "tnt_seal_management.tnt_seal_management.doctype.seal_device.seal_device.";

	frm.add_custom_button(__("Replace Seal"), () => {
		frappe.call({
			method: api + "get_replacement_options",
			callback({ message: options }) {
				if (!options.store || !options.recall_warehouses.length) {
					frappe.msgprint(__("Set up the RECTs store (Show ERP Stock) and a Recall warehouse first."));
					return;
				}
				const d = new frappe.ui.Dialog({
					title: __("Replace Seal {0}", [frm.doc.name]),
					fields: [
						{
							fieldname: "new_seal", fieldtype: "Link", options: "Seal Device", reqd: 1,
							label: __("Replacement Seal"),
							description: __("A Lease seal in {0}. It becomes {1}'s own.", [
								options.store, frm.doc.category_customer_name || frm.doc.category_customer,
							]),
							get_query: () => ({
								filters: {
									belongs_to: "RECTs", seal_category: "Lease", current_status: "Available",
									current_custody_type: "Warehouse", current_custodian: options.store,
								},
							}),
						},
						{
							fieldname: "recall_warehouse", fieldtype: "Select", reqd: 1,
							label: __("Send This Seal To"),
							options: options.recall_warehouses.join("\n"),
							default: options.recall_warehouses[0],
						},
						{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
					],
					primary_action_label: __("Replace"),
					primary_action(values) {
						frappe.call({
							method: api + "replace_sold_seal",
							args: { old_seal: frm.doc.name, ...values },
							freeze: true,
							callback({ message: res }) {
								if (!res) return;
								d.hide();
								frappe.msgprint(res.awaiting_approval
									? __("Seal replaced. The new seal moves to the customer once {0} is approved.", [res.stock_entry])
									: __("Seal replaced."));
								frm.reload_doc();
							},
						});
					},
				});
				d.show();
			},
		});
	}, __("Actions"));
}

function _add_sync_button(frm) {
	const allowed = ["System Manager", "Operations Control Room"];
	if (!allowed.some(r => frappe.user.has_role(r))) return;

	frm.add_custom_button(__("Sync from Seal Server"), function () {
		if (!frm.doc.imei_number) {
			frappe.msgprint({
				title: __("Cannot Sync"),
				message: __("Please set the IMEI Number on this device before syncing."),
				indicator: "orange",
			});
			return;
		}

		frappe.confirm(
			__("Fetch live data from the Seal Server API for device <b>{0}</b>?", [frm.doc.name]),
			function () {
				frappe.show_progress(__("Syncing…"), 0, 100, __("Contacting Seal Server API…"));
				frappe.call({
					method: "tnt_seal_management.tnt_seal_management.api.seal_sync.manual_sync_seal_device",
					args: { seal_device_name: frm.doc.name },
					callback(r) {
						frappe.hide_progress();
						const res = r.message || {};
						if (res.status === "success") {
							frappe.show_alert({ message: __("Device synced successfully"), indicator: "green" }, 6);
							frm.reload_doc();
						} else {
							frappe.msgprint({
								title: __("Sync Failed"),
								message: res.message || __("Unknown error — check Seal API Sync Log."),
								indicator: "red",
							});
						}
					},
					error() {
						frappe.hide_progress();
						frappe.msgprint({
							title: __("Sync Failed"),
							message: __("Unexpected error — check Seal API Sync Log for details."),
							indicator: "red",
						});
					},
				});
			}
		);
	}, __("Actions"));
}

// The module the user is working in (remembered in sessionStorage by the TNT and
// RECTs pages). Opened with none remembered (a direct link in a new tab), a
// RECTs seal counts as RECTs and every other seal as TNT.
function _seal_module(frm) {
	return window.tnt_get_module() || (frm.doc.belongs_to === "RECTs" ? "RECTS" : "TNT");
}

// "Leased To" is computed on the server from the seal's custody (see
// SealDevice.leased_to); mirror it here so switching the category on the form
// shows the customer straight away. Blank unless a leased seal is with a customer.
function _set_leased_to(frm) {
	const withCustomer = frm.doc.seal_category !== "Outright Purchase" && frm.doc.current_custody_type === "Customer";
	frm.doc.leased_to = withCustomer
		? (frm.doc.current_custody_label || frm.doc.current_custodian || "").replace(/^Customer: /, "")
		: null;
	frm.refresh_field("leased_to");
}
