# Copyright (c) 2026, HighFlyer and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from shopify import ShopifyResource
from shopify.api_version import ApiVersion, Release
from shopify.resources import Product, Variant

from nexwave_shopify_connector.nexwave_shopify._inventory_test_fixtures import (
	ensure_test_item,
	ensure_test_shopify_store,
)
from nexwave_shopify_connector.nexwave_shopify.connection import DEFAULT_API_VERSION
from nexwave_shopify_connector.nexwave_shopify.product import sync_item_to_store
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
		item = ensure_test_item(f"Test Item API {expected}")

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
