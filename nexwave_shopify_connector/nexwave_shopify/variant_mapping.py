# Copyright (c) 2026, HighFlyer and contributors
# For license information, please see license.txt

"""Selling-unit rules for store-specific Shopify variant links."""

import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cstr


def valid_pack_factor(factor, selling_uom: str | None, stock_uom: str | None) -> bool:
	if not selling_uom or not stock_uom or factor is None:
		return False
	try:
		factor = float(factor)
	except (ValueError, TypeError, OverflowError):
		return False
	return math.isfinite(factor) and factor > 0 and (selling_uom != stock_uom or factor == 1)


def stores_using_variant_uoms(store_names) -> set[str]:
	if not store_names:
		return set()
	return set(
		frappe.db.get_values(
			"Shopify Store",
			{"name": ["in", list(store_names)], "use_variant_selling_uom": 1},
			"name",
			pluck=True,
			ignore=True,
		)
		or []
	)


def lock_store_variant_uom_mode(store: str) -> bool:
	"""Read the current mode and hold it until the mapping transaction finishes."""
	return bool(
		frappe.db.get_value("Shopify Store", store, "use_variant_selling_uom", for_update=True, ignore=True)
	)


def lock_catalogue_store_mode(store: str) -> bool:
	"""Check the mode before a catalogue worker writes its local mapping."""
	try:
		return lock_store_variant_uom_mode(store)
	except frappe.QueryDeadlockError:
		# An inventory cursor update can invalidate the pre-request snapshot.
		# No mapping has been written yet. Retry only the local phase.
		frappe.db.rollback()
		return lock_store_variant_uom_mode(store)


def validate_item_variant_mappings(doc, method=None):
	rows_by_store = defaultdict(list)
	for row in doc.get("shopify_stores") or []:
		if row.enabled and row.shopify_store:
			rows_by_store[row.shopify_store].append(row)
	if not rows_by_store:
		return

	# Only serialize edits that must protect variant ownership. Ordinary SKU stores
	# do not need this lock. Existing sites without the new column retain SKU mode.
	factors = {row.uom: row.conversion_factor for row in doc.get("uoms") or []}
	for store in sorted(stores_using_variant_uoms(rows_by_store)):
		if not lock_store_variant_uom_mode(store):
			continue
		variant_ids = set()
		for row in rows_by_store[store]:
			row.shopify_product_id = cstr(row.shopify_product_id).strip()
			row.shopify_variant_id = cstr(row.shopify_variant_id).strip()
			if not row.shopify_product_id or not row.shopify_variant_id:
				frappe.throw(
					_("Shopify link in row {0} requires a product ID and a variant ID.").format(row.idx)
				)
			if not valid_pack_factor(factors.get(row.selling_uom), row.selling_uom, doc.stock_uom):
				frappe.throw(
					_(
						"Select an Item selling UOM with a valid conversion factor for Shopify variant {0}."
					).format(row.shopify_variant_id)
				)
			if row.shopify_variant_id in variant_ids:
				frappe.throw(
					_("Shopify variant {0} has multiple enabled links for store {1}.").format(
						row.shopify_variant_id, store
					)
				)
			variant_ids.add(row.shopify_variant_id)

		# A locking read sees an owner that committed while this transaction waited.
		owner = frappe.db.get_value(
			"Item Shopify Store",
			{
				"shopify_store": store,
				"parenttype": "Item",
				"parentfield": "shopify_stores",
				"parent": ["!=", doc.name],
				"enabled": 1,
				"shopify_variant_id": ["in", list(variant_ids)],
			},
			["shopify_variant_id", "parent"],
			for_update=True,
		)
		if owner:
			frappe.throw(
				_("Shopify variant {0} in store {1} is already linked to Item {2}.").format(
					owner[0], store, owner[1]
				)
			)
