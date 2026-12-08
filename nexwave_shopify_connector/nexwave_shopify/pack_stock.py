"""Refresh the sellable sizes of a bulk Item after its transaction commits."""

import frappe

from nexwave_shopify_connector.nexwave_shopify.auto_link import queue_auto_link_inventory


def on_stock_change(doc, method=None):
	if doc.doctype == "Sales Order":
		codes = {row.item_code for row in doc.items}
		previous = doc.get_doc_before_save()
		if previous:
			codes.update(row.item_code for row in previous.items)
	else:
		codes = {doc.item_code}
	_collect_items(codes)


def on_item_change(doc, method=None):
	"""Item UOM changes can alter pack availability without a stock movement."""
	if not doc.get("shopify_stores"):
		return
	previous = doc.get_doc_before_save()
	if previous and _inventory_definition(doc) == _inventory_definition(previous):
		return
	_collect_items({doc.name})


def on_order_status_change(doc, method=None):
	# Closing or reopening a submitted order updates its reservations without a save.
	if doc.docstatus == 1 and doc.has_value_changed("status"):
		on_stock_change(doc)


def _inventory_definition(item):
	return (
		item.stock_uom,
		{row.uom: row.conversion_factor for row in item.uoms},
		{
			(
				row.shopify_store,
				row.shopify_variant_id,
				row.get("selling_uom"),
				row.enabled,
				row.get("exclude_from_inventory_sync"),
			)
			for row in item.shopify_stores
		},
	)


def _collect_items(codes):
	if frappe.flags.in_install or frappe.flags.in_migrate:
		return
	pending = frappe.flags.get("shopify_pack_stock_items")
	if pending is None:
		pending = frappe.flags.shopify_pack_stock_items = set()
		frappe.db.before_commit.add(_mark_pending)
		frappe.db.after_rollback.add(_discard_items)
	pending.update(code for code in codes if code)


def _discard_items():
	frappe.flags.pop("shopify_pack_stock_items", None)


def _mark_pending():
	codes = frappe.flags.pop("shopify_pack_stock_items", None)
	if not codes or not frappe.get_meta("Shopify Store").has_field("use_variant_selling_uom"):
		return
	stores = frappe.db.get_values(
		"Shopify Store",
		filters={"enabled": 1, "enable_inventory_sync": 1, "use_variant_selling_uom": 1},
		fieldname="name",
		pluck=True,
		ignore=True,
	)
	if not stores:
		return
	rows = frappe.get_all(
		"Item Shopify Store",
		filters={
			"parenttype": "Item",
			"parentfield": "shopify_stores",
			"parent": ["in", sorted(codes)],
			"shopify_store": ["in", stores],
			"enabled": 1,
			"exclude_from_inventory_sync": 0,
			"shopify_variant_id": ["is", "set"],
		},
		fields=["name", "shopify_store", "parent"],
	)
	if not rows:
		return
	# Advance the row timestamp even when pending already equals one. An older
	# worker must not acknowledge stock or a conversion changed during its push.
	frappe.db.set_value(
		"Item Shopify Store", {"name": ["in", sorted(row.name for row in rows)]}, "inventory_sync_pending", 1
	)
	by_store = {}
	for row in rows:
		by_store.setdefault(row.shopify_store, set()).add(row.parent)
	for store_name, item_codes in by_store.items():
		queue_auto_link_inventory(store_name, sorted(item_codes), source="pack_size_change")
