# Copyright (c) 2026, HighFlyer and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from nexwave_shopify_connector.nexwave_shopify._auto_link_test_fixtures import make_item, make_store
from nexwave_shopify_connector.nexwave_shopify.auto_link import auto_link_order_items
from nexwave_shopify_connector.nexwave_shopify.doctype.shopify_store.shopify_store import (
	_fetch_products_and_map_by_sku_job,
)
from nexwave_shopify_connector.nexwave_shopify.product import (
	_update_item_shopify_store_row,
	manual_sync_item_to_shopify,
	sync_item_price_to_shopify,
	sync_item_to_shopify,
	sync_item_to_store,
	sync_items_to_store,
)
from nexwave_shopify_connector.nexwave_shopify.variant_mapping import valid_pack_factor

test_dependencies = ["Company", "Warehouse", "Item"]


class TestVariantMapping(FrappeTestCase):
	def setUp(self):
		self.store = make_store(use_variant_selling_uom=1, enable_item_sync=1)
		self.item = frappe.get_doc("Item", make_item().name)
		self.link = self.item.append(
			"shopify_stores",
			{
				"shopify_store": self.store.name,
				"enabled": 1,
				"shopify_product_id": "5101",
				"shopify_variant_id": "6101",
				"selling_uom": self.item.stock_uom,
			},
		)

	def test_variant_requires_a_selling_uom_from_the_item(self):
		self.link.selling_uom = None
		self.link.enabled = 0
		self.item.save()
		self.assertFalse(self.item.reload().shopify_stores[0].enabled)
		self.item.shopify_stores[0].enabled = 1
		with self.assertRaisesRegex(frappe.ValidationError, "valid conversion factor"):
			self.item.save()
		for invalid in (float("nan"), float("inf"), -2, 0, None):
			self.assertFalse(valid_pack_factor(invalid, "Box", "Nos"))
		self.assertFalse(valid_pack_factor(2, "Nos", "Nos"))
		self.assertTrue(valid_pack_factor(2, "Box", "Nos"))

	def test_one_enabled_owner_per_variant_and_store(self):
		self.item.save()
		other = frappe.get_doc("Item", make_item().name)
		other.append(
			"shopify_stores",
			{
				"shopify_store": self.store.name,
				"enabled": 1,
				"shopify_product_id": "5101",
				"shopify_variant_id": "6101",
				"selling_uom": other.stock_uom,
			},
		)
		with self.assertRaisesRegex(frappe.ValidationError, "already linked"):
			other.save()
		self.item.append(
			"shopify_stores",
			{
				"shopify_store": self.store.name,
				"enabled": 1,
				"shopify_product_id": "5101",
				"shopify_variant_id": "6101",
				"selling_uom": self.item.stock_uom,
			},
		)
		with self.assertRaisesRegex(frappe.ValidationError, "multiple enabled links"):
			self.item.save()

	def test_store_mode_guards_manual_background_and_sku_sync(self):
		self.item.save()
		with self.assertRaisesRegex(frappe.ValidationError, "manages the product catalogue"):
			manual_sync_item_to_shopify(self.item.name)
		with self.assertRaisesRegex(frappe.ValidationError, "manages the product catalogue"):
			sync_items_to_store(self.store.name)
		with self.assertRaisesRegex(frappe.ValidationError, "Link each Shopify variant"):
			self.store.fetch_products_and_map_by_sku()
		with patch("shopify.session.Session.temp", side_effect=AssertionError("unexpected Shopify call")):
			sync_item_to_store(self.item.name, self.store.name, force=True)
			_fetch_products_and_map_by_sku_job(self.store.name)
		stale_store = frappe._dict(name=self.store.name, use_variant_selling_uom=0)
		_update_item_shopify_store_row(self.item, stale_store, frappe._dict(id=999, variants=[]), "stale")
		self.assertEqual(
			auto_link_order_items({}, self.store, frappe._dict(docstatus=1, shopify_store=self.store.name)),
			[],
		)
		self.assertEqual(self.item.reload().shopify_stores[0].shopify_variant_id, "6101")

	def test_manual_sync_queues_only_legacy_stores(self):
		legacy = make_store(enable_item_sync=1)
		self.item.append("shopify_stores", {"shopify_store": legacy.name, "enabled": 1})
		self.item.save()
		with patch("frappe.enqueue") as enqueue:
			self.assertEqual(manual_sync_item_to_shopify(self.item.name)["queued_count"], 1)
		self.assertEqual(enqueue.call_args.kwargs["store_name"], legacy.name)

	def test_item_and_price_updates_still_queue_the_sku_store(self):
		price_list = "_Test Price List"
		legacy = make_store(enable_item_sync=1, update_shopify_on_item_update=1, price_list=price_list)
		frappe.db.set_value(
			"Shopify Store", self.store.name, {"update_shopify_on_item_update": 1, "price_list": price_list}
		)
		self.item.append("shopify_stores", {"shopify_store": legacy.name, "enabled": 1})
		self.item.save()
		price = frappe.get_doc(
			{"doctype": "Item Price", "selling": 1, "item_code": self.item.name, "price_list": price_list}
		)
		with patch.dict(frappe.flags, in_test=False), patch("frappe.enqueue") as enqueue:
			for handler, doc in ((sync_item_to_shopify, self.item), (sync_item_price_to_shopify, price)):
				with self.subTest(handler=handler.__name__):
					handler(doc, "on_update")
					queued = [call.kwargs["store_name"] for call in enqueue.call_args_list]
					self.assertIn(legacy.name, queued)
					self.assertNotIn(self.store.name, queued)
					enqueue.reset_mock()
