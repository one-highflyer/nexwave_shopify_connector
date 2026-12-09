from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from nexwave_shopify_connector.nexwave_shopify._auto_link_test_fixtures import (
	make_item,
	make_mapping,
	make_store,
)
from nexwave_shopify_connector.nexwave_shopify.pack_stock import on_stock_change


class TestPackStock(FrappeTestCase):
	def test_stock_changes_coalesce_and_rollback_discards_the_pending_job(self):
		item = make_item()
		store = make_store(use_variant_selling_uom=1)
		sku_store = make_store()
		active = make_mapping(item, store)
		excluded = make_mapping(item, store, shopify_variant_id="602", exclude_from_inventory_sync=1)
		sku_link = make_mapping(item, sku_store)
		stock_event = frappe._dict(doctype="Stock Ledger Entry", item_code=item.name)
		with patch("nexwave_shopify_connector.nexwave_shopify.auto_link._enqueue_inventory_update") as send:
			try:
				frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- publish fixtures before exercising transaction hooks
				send.reset_mock()
				on_stock_change(stock_event)
				frappe.db.rollback()
				frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- verify a rollback discarded the queued work
				send.assert_not_called()
				on_stock_change(stock_event)
				on_stock_change(stock_event)
				send.assert_not_called()
				frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- trigger the after-commit inventory callback
				send.assert_called_once_with(store.name, [item.name], "pack_size_change")
				self.assertEqual(
					frappe.db.get_value(active.doctype, active.name, "inventory_sync_pending"), 1
				)
				self.assertFalse(
					frappe.db.get_value(excluded.doctype, excluded.name, "inventory_sync_pending")
				)
				self.assertFalse(
					frappe.db.get_value(sku_link.doctype, sku_link.name, "inventory_sync_pending")
				)
			finally:
				frappe.delete_doc("Item", item.name, force=True)
				frappe.delete_doc("Shopify Store", store.name, force=True)
				frappe.delete_doc("Shopify Store", sku_store.name, force=True)
				frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- clean up committed test fixtures
