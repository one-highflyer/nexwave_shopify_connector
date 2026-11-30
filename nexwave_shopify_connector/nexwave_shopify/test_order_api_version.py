# Copyright (c) 2026, HighFlyer and contributors
# For license information, please see license.txt

from unittest.mock import patch

from frappe.tests.utils import FrappeTestCase
from shopify import ShopifyResource
from shopify.api_version import ApiVersion, Release
from shopify.collection import PaginatedCollection
from shopify.resources import Order, Transaction

from nexwave_shopify_connector.nexwave_shopify._inventory_test_fixtures import ensure_test_shopify_store
from nexwave_shopify_connector.nexwave_shopify.connection import DEFAULT_API_VERSION
from nexwave_shopify_connector.nexwave_shopify.order import _fetch_order_transactions, sync_new_orders

test_dependencies = ["Company"]


class TestOrderApiVersion(FrappeTestCase):
	def setUp(self):
		super().setUp()
		ShopifyResource.clear_session()
		self.addCleanup(ShopifyResource.clear_session)
		registry = patch.object(ApiVersion, "versions", {"2024-01": Release("2024-01")})
		registry.start()
		self.addCleanup(registry.stop)
		self.store = ensure_test_shopify_store(
			shop_domain="order-api-version-test.myshopify.com",
			api_version="2026-10",
		)

	def test_manual_order_import_registers_selected_version(self):
		def find_orders(**kwargs):
			self.assertEqual(Order.get_site(), f"https://{self.store.shop_domain}/admin/api/2026-10")
			return PaginatedCollection([], metadata={"resource_class": Order})

		with patch.object(Order, "find", side_effect=find_orders) as find:
			result = sync_new_orders(self.store.name, from_date="2026-01-01", to_date="2026-01-02")

		find.assert_called_once()
		self.assertEqual(result, {"synced": 0, "skipped": 0, "errors": 0})

	def test_payment_lookup_registers_selected_version(self):
		self.assert_payment_lookup_version("2026-10")

	def test_payment_lookup_registers_default_version_when_unset(self):
		self.store.api_version = ""
		self.assert_payment_lookup_version(DEFAULT_API_VERSION)

	def assert_payment_lookup_version(self, expected_version):
		def find_transactions(**kwargs):
			self.assertEqual(
				Transaction.get_site(), f"https://{self.store.shop_domain}/admin/api/{expected_version}"
			)
			return []

		with patch.object(Transaction, "find", side_effect=find_transactions) as find:
			self.assertEqual(_fetch_order_transactions(1, self.store), [])

		find.assert_called_once_with(order_id=1)
