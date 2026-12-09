# Copyright (c) 2026, HighFlyer and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from shopify import ShopifyResource
from shopify.api_version import ApiVersion, Release
from shopify.resources import Product, Variant

from nexwave_shopify_connector.nexwave_shopify._auto_link_test_fixtures import make_item, make_store
from nexwave_shopify_connector.nexwave_shopify._inventory_test_fixtures import (
	ensure_test_shopify_store,
)
from nexwave_shopify_connector.nexwave_shopify.connection import DEFAULT_API_VERSION
from nexwave_shopify_connector.nexwave_shopify.product import (
	_update_item_shopify_store_row,
	sync_item_to_store,
)
from nexwave_shopify_connector.nexwave_shopify.utils import get_item_shopify_store_row

test_dependencies = ["Company"]


class TestProductApiVersion(FrappeTestCase):
	def setUp(self):
		super().setUp()
		ShopifyResource.clear_session()
		self.addCleanup(ShopifyResource.clear_session)

	def test_item_sync_registers_selected_version(self):
		self.assert_item_sync_version("2026-10", "2026-10", {"2024-01": Release("2024-01")})

	def test_item_sync_registers_default_version_from_empty_registry(self):
		self.assert_item_sync_version("", DEFAULT_API_VERSION, {})

	def assert_item_sync_version(self, selected, expected, versions):
		store = ensure_test_shopify_store(
			shop_domain="item-api-version-test.myshopify.com",
			api_version=selected,
			enable_item_sync=1,
			enable_image_sync=0,
		)
		item = make_item()

		def save_product(product):
			self.assertEqual(Product.get_site(), f"https://{store.shop_domain}/admin/api/{expected}")
			product.id = 101
			product.variants = [Variant({"id": 102, "inventory_item_id": 103})]
			return True

		with (
			patch.object(ApiVersion, "versions", versions),
			patch.object(Product, "save", autospec=True, side_effect=save_product) as save,
			patch.object(Variant, "save", return_value=True),
			patch.object(frappe.db, "commit"),
			patch("nexwave_shopify_connector.nexwave_shopify.product.create_shopify_log"),
		):
			sync_item_to_store(item.name, store.name, force=True)

		save.assert_called_once()
		mapping = get_item_shopify_store_row(item.reload(), store)
		self.assertEqual(mapping.shopify_product_id, "101")
		self.assertEqual(mapping.shopify_variant_id, "102")


class TestCatalogueMappingConcurrency(FrappeTestCase):
	def test_sku_store_keeps_created_product_link_after_concurrent_inventory_sync(self):
		store, item = make_store(), make_item()
		original_isolation = frappe.db.sql("SELECT @@tx_isolation")[0][0]
		frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- publish the two fixtures to the inventory connection
		try:
			self.assertFalse(frappe.db.get_value("Shopify Store", store.name, "use_variant_selling_uom"))
			connection = frappe.db.get_connection()
			try:
				with connection.cursor() as cursor:
					cursor.execute(
						"UPDATE `tabShopify Store` SET last_inventory_sync = NOW() WHERE name = %s",
						store.name,
					)
				connection.commit()
			finally:
				connection.close()

			product = frappe._dict(id=101, variants=[frappe._dict(id=102, inventory_item_id=103)])
			_update_item_shopify_store_row(item, store, product, "catalogue")
			mapping = get_item_shopify_store_row(item.reload(), store)
			self.assertEqual((mapping.shopify_product_id, mapping.shopify_variant_id), ("101", "102"))
		finally:
			frappe.db.rollback()
			frappe.db.sql("SET SESSION tx_isolation = %s", (original_isolation,))
			frappe.delete_doc("Item", item.name, force=True)
			frappe.delete_doc("Shopify Store", store.name, force=True)
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- remove committed synthetic fixtures
