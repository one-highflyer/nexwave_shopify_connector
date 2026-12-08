# Copyright (c) 2026, HighFlyer and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase, change_settings, patch_hooks

from nexwave_shopify_connector.nexwave_shopify._fulfillment_adapter_test_fixtures import (
	RecordingAdapter,
	make_shipping_service,
)
from nexwave_shopify_connector.nexwave_shopify._fulfillment_test_fixtures import (
	TEST_ITEM,
	TEST_WAREHOUSE,
	create_fulfillment_stock_item,
	create_fulfillment_test_delivery,
	create_fulfillment_test_order,
	create_fulfillment_test_store,
	fulfillment_payload,
)
from nexwave_shopify_connector.nexwave_shopify.fulfillment import (
	_get_fulfillment_items,
	create_delivery_notes_from_fulfillments,
)
from nexwave_shopify_connector.nexwave_shopify.order import _create_sales_invoice, _create_sales_order

test_dependencies = ["Company", "Customer", "Warehouse", "Item"]


class TestFulfillmentAllocation(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self.store = create_fulfillment_test_store()

	def tearDown(self):
		frappe.db.rollback()
		super().tearDown()

	def get_items(self, so, lines):
		return _get_fulfillment_items(so.items, lines, None, self.store, so.name)

	def process(self, so, *lines):
		result = create_delivery_notes_from_fulfillments(fulfillment_payload(so, *lines), self.store)
		return [frappe.get_doc("Delivery Note", name) for name in result["created"]]

	def assert_allocations(self, dn, so, quantities):
		self.assertEqual(
			{row.so_detail for row in dn.items},
			{row.name for row, qty in zip(so.items, quantities, strict=True) if qty},
		)
		for row, qty in zip(so.items, quantities, strict=True):
			matches = [item for item in dn.items if item.so_detail == row.name]
			self.assertEqual(sum(item.qty for item in matches), qty)
			for item in matches:
				self.assertEqual(item.rate, row.rate)
				self.assertEqual(item.against_sales_order, so.name)
				self.assertEqual(item.warehouse, TEST_WAREHOUSE)

	def test_duplicate_sku_is_delivered_and_billed_on_each_order_row(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		for mode in (0, 1):
			with self.subTest(mode=mode):
				self.store.auto_fulfill_remaining_qty = mode
				so = create_fulfillment_test_order()
				si = make_sales_invoice(so.name)
				si.insert()
				si.submit()
				dn = self.process(so, [{"sku": TEST_ITEM, "quantity": 5}])[0]
				self.assert_allocations(dn, so, [2, 3])
				self.assertEqual(dn.total, 425)
				self.assertEqual(dn.per_billed, 100)
				self.assertEqual(dn.status, "Completed")
				self.assertEqual([row.billed_amt for row in dn.items], [200, 225])
				so.reload()
				self.assertEqual([row.delivered_qty for row in so.items], [2, 3])
				self.assertEqual(so.status, "Completed")

	def test_repeated_payload_lines_share_remaining_capacity(self):
		for mode in (0, 1):
			with self.subTest(mode=mode):
				self.store.auto_fulfill_remaining_qty = mode
				so = create_fulfillment_test_order()
				dn = self.process(so, [{"sku": TEST_ITEM, "quantity": 1}, {"sku": TEST_ITEM, "quantity": 4}])[
					0
				]
				self.assert_allocations(dn, so, [2, 3])

	def test_multiple_fulfillments_use_fresh_delivered_quantities_in_both_modes(self):
		for mode in (0, 1):
			with self.subTest(mode=mode):
				self.store.auto_fulfill_remaining_qty = mode
				so = create_fulfillment_test_order([{"qty": 1, "rate": 100}, {"qty": 1, "rate": 75}])
				dns = self.process(
					so, [{"sku": TEST_ITEM, "quantity": 1}], [{"sku": TEST_ITEM, "quantity": 1}]
				)
				self.assertEqual(len(dns), 2)
				self.assertEqual([dn.items[0].so_detail for dn in dns], [row.name for row in so.items])
				so.reload()
				self.assertEqual(so.per_delivered, 100)

	def test_remaining_mode_allocates_after_prior_partial_delivery(self):
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order()
		create_fulfillment_test_delivery(so, {so.items[0].name: 1})
		dn = self.process(so, [{"sku": TEST_ITEM, "quantity": 5}])[0]
		self.assert_allocations(dn, so, [1, 3])
		so.reload()
		self.assertEqual(so.per_delivered, 100)

	def test_remaining_mode_skips_fully_delivered_first_row(self):
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order()
		create_fulfillment_test_delivery(so, {so.items[0].name: 2})
		dn = self.process(so, [{"sku": TEST_ITEM, "quantity": 3}])[0]
		self.assert_allocations(dn, so, [0, 3])

	def test_exact_line_id_preserves_out_of_order_partial_price(self):
		so = create_fulfillment_test_order(
			[
				{"qty": 2, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 3, "rate": 75, "shopify_line_item_id": "102"},
			]
		)
		so.reload()
		dn = self.process(so, [{"id": 102, "sku": TEST_ITEM, "quantity": 1}])[0]
		self.assert_allocations(dn, so, [0, 1])
		self.assertEqual(dn.total, 75)

	def test_exact_line_id_handles_changed_or_missing_sku(self):
		so = create_fulfillment_test_order([{"qty": 2, "rate": 75, "shopify_line_item_id": "102"}])
		for sku in ("old-sku", None):
			with self.subTest(sku=sku):
				items = self.get_items(so, [{"id": 102, "sku": sku, "quantity": 1}])
				self.assertEqual(items[0]["so_detail"], so.items[0].name)
				self.assertEqual(items[0]["rate"], 75)

	def test_sku_store_leaves_delivery_defaults_to_erpnext(self):
		self.assertFalse(self.store.use_variant_selling_uom)
		so = create_fulfillment_test_order()
		rows = self.get_items(so, [{"sku": TEST_ITEM, "quantity": 1}])
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["rate"], so.items[0].rate)
		self.assertFalse(
			rows[0].keys()
			& {
				"uom",
				"stock_uom",
				"conversion_factor",
				"price_list_rate",
				"discount_percentage",
				"discount_amount",
				"item_tax_template",
				"item_tax_rate",
			}
		)

	def test_unknown_or_missing_id_cannot_use_known_id_rows(self):
		so = create_fulfillment_test_order([{"qty": 2, "rate": 75, "shopify_line_item_id": "102"}])
		for line_id in (999, None):
			with self.subTest(line_id=line_id):
				with self.assertRaisesRegex(ValueError, "line.*match"):
					self.get_items(so, [{"id": line_id, "sku": TEST_ITEM, "quantity": 1}])

	def test_legacy_fallback_never_consumes_known_id_row(self):
		so = create_fulfillment_test_order(
			[
				{"qty": 2, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 3, "rate": 75},
			]
		)
		for pack_mode in (0, 1):
			self.store.use_variant_selling_uom = pack_mode
			for line_id in (999, None):
				with self.subTest(pack_mode=pack_mode, line_id=line_id):
					items = self.get_items(so, [{"id": line_id, "sku": TEST_ITEM, "quantity": 1}])
					self.assertEqual(items[0]["so_detail"], so.items[1].name)

	def test_exact_exhausted_row_does_not_spill_into_other_row(self):
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order(
			[
				{"qty": 1, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 1, "rate": 75, "shopify_line_item_id": "102"},
			]
		)
		create_fulfillment_test_delivery(so, {so.items[1].name: 1})
		self.assertEqual(self.get_items(so, [{"id": 102, "sku": TEST_ITEM, "quantity": 1}]), [])

	def test_identity_conflict_prevents_partial_dn_insertion(self):
		so = create_fulfillment_test_order([{"qty": 2, "rate": 75, "shopify_line_item_id": "102"}])
		with self.assertRaisesRegex(ValueError, "line.*match"):
			self.process(
				so,
				[{"id": 102, "sku": TEST_ITEM, "quantity": 1}, {"id": 999, "sku": TEST_ITEM, "quantity": 1}],
			)
		self.assertFalse(frappe.db.exists("Delivery Note", {"shopify_order_id": so.shopify_order_id}))

	def test_duplicate_stored_line_ids_are_rejected(self):
		so = create_fulfillment_test_order(
			[
				{"qty": 1, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 1, "rate": 75, "shopify_line_item_id": "101"},
			]
		)
		with self.assertRaisesRegex(ValueError, "Duplicate Shopify line"):
			self.get_items(so, [{"id": 101, "sku": TEST_ITEM, "quantity": 1}])

	def test_order_import_persists_line_ids_as_strings(self):
		so = _create_sales_order(
			{
				"id": frappe.generate_hash(length=12),
				"created_at": frappe.utils.nowdate(),
				"currency": frappe.get_cached_value("Company", self.store.company, "default_currency"),
				"total_price": "175.00",
				"line_items": [
					{"id": 101, "sku": TEST_ITEM, "price": "100", "quantity": 1},
					{"id": 102, "sku": TEST_ITEM, "price": "75", "quantity": 1},
				],
			},
			self.store,
			"_Test Customer",
		)
		so.submit()
		so.reload()
		self.assertEqual([row.get("shopify_line_item_id") for row in so.items], ["101", "102"])
		dns = self.process(
			so,
			[{"id": 102, "sku": TEST_ITEM, "quantity": 1}],
			[{"id": 101, "sku": TEST_ITEM, "quantity": 1}],
		)
		self.assertEqual([dn.items[0].so_detail for dn in dns], [so.items[1].name, so.items[0].name])
		self.assertEqual([dn.items[0].rate for dn in dns], [75, 100])

	def test_remaining_mode_caps_repeated_lines_at_row_capacity(self):
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order([{"qty": 2, "rate": 100, "shopify_line_item_id": "101"}])
		dn = self.process(
			so,
			[{"id": 101, "sku": TEST_ITEM, "quantity": 1}, {"id": 101, "sku": TEST_ITEM, "quantity": 5}],
		)[0]
		self.assert_allocations(dn, so, [2])

	def test_variant_order_preserves_discounted_pack_on_invoice_and_partial_delivery(self):
		self.store.use_variant_selling_uom = 1
		item = create_fulfillment_stock_item()
		item.append("uoms", {"uom": "Box", "conversion_factor": 3})
		for variant, unit in (("35111", "Box"), ("35112", item.stock_uom)):
			item.append(
				"shopify_stores",
				{
					"shopify_store": self.store.name,
					"shopify_product_id": "3511",
					"shopify_variant_id": variant,
					"selling_uom": unit,
					"enabled": 1,
				},
			)
		item.save()
		order = {
			"id": frappe.generate_hash(length=12),
			"created_at": frappe.utils.nowdate(),
			"currency": frappe.get_cached_value("Company", self.store.company, "default_currency"),
			"total_price": "31",
			"line_items": [
				{
					"id": 41,
					"variant_id": 35111,
					"sku": item.name,
					"quantity": 2,
					"price": "15",
					"discount_allocations": [{"amount": "3"}],
				},
				{"id": 42, "variant_id": 35112, "sku": "", "quantity": 1, "price": "4"},
			],
		}
		so = _create_sales_order(order, self.store, "_Test Customer")
		so.submit()
		box = so.items[0]
		self.assertEqual((box.qty, box.uom, box.conversion_factor, box.stock_qty), (2, "Box", 3, 6))
		self.assertEqual((box.rate, box.shopify_item_discount, box.amount), (13.5, 1.5, 27))
		self.assertEqual((so.items[1].uom, so.items[1].stock_qty), (item.stock_uom, 1))

		# Later master data edits cannot change the pack already sold.
		row = next(row for row in item.uoms if row.uom == "Box")
		row.conversion_factor = 4
		item.save()
		invoice = _create_sales_invoice(so.reload(), order, self.store)
		line = next(row for row in invoice.items if row.so_detail == box.name)
		self.assertEqual((line.uom, line.qty, line.stock_qty, line.amount), ("Box", 2, 6, 27))
		dn = self.process(so, [{"id": 41, "sku": "", "quantity": 1}])[0]
		line = dn.items[0]
		self.assertEqual((line.uom, line.qty, line.conversion_factor, line.stock_qty), ("Box", 1, 3, 3))
		self.assertEqual((line.rate, line.so_detail), (13.5, box.name))

	@change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_default_mode_excess_reaches_native_validation(self):
		from erpnext.controllers.status_updater import OverAllowanceError

		item = create_fulfillment_stock_item()
		so = create_fulfillment_test_order([{"item_code": item.name, "qty": 2, "rate": 100}])
		with self.assertRaises(OverAllowanceError):
			self.process(so, [{"sku": item.name, "quantity": 3}])

	@change_settings("Stock Settings", {"over_delivery_receipt_allowance": 50})
	def test_default_mode_preserves_allowed_overdelivery_quantity(self):
		item = create_fulfillment_stock_item()
		so = create_fulfillment_test_order([{"item_code": item.name, "qty": 2, "rate": 100}])
		dn = self.process(so, [{"sku": item.name, "quantity": 3}])[0]
		self.assertEqual(len(dn.items), 1)
		self.assertEqual(dn.items[0].qty, 3)

	def test_replaying_fulfillment_creates_no_second_dn(self):
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order()
		payload = fulfillment_payload(so, [{"sku": TEST_ITEM, "quantity": 5}])
		first = create_delivery_notes_from_fulfillments(payload, self.store)
		second = create_delivery_notes_from_fulfillments(payload, self.store)
		self.assertEqual(len(first["created"]), 1)
		self.assertEqual(second["created"], [])
		self.assertEqual(second["skipped"], 1)

	def test_default_mode_still_blocks_existing_draft_and_submitted_dns(self):
		for submit in (False, True):
			with self.subTest(submit=submit):
				so = create_fulfillment_test_order()
				create_fulfillment_test_delivery(so, {so.items[0].name: 1}, submit=submit)
				self.assertEqual(self.process(so, [{"sku": TEST_ITEM, "quantity": 5}]), [])

	def test_nonpositive_and_unknown_lines_do_not_create_dn_rows(self):
		so = create_fulfillment_test_order()
		self.assertEqual(
			self.get_items(
				so,
				[
					{"sku": TEST_ITEM, "quantity": 0},
					{"sku": TEST_ITEM, "quantity": -1},
					{"sku": "missing-test-sku", "quantity": 1},
				],
			),
			[],
		)

	def test_variant_id_fallback_remains_available_for_legacy_rows(self):
		so = create_fulfillment_test_order()
		items = self.get_items(so, [{"variant_id": TEST_ITEM, "quantity": 1}])
		self.assertEqual(items[0]["so_detail"], so.items[0].name)

	def test_declining_adapter_preserves_repeated_rows_across_fulfillments(self):
		"""A provider returning None retains ordinary exact-ID and legacy allocation."""
		for exact in (False, True):
			with self.subTest(exact=exact):
				so = create_fulfillment_test_order(
					[
						{"qty": 2, "rate": 100, "shopify_line_item_id": "101" if exact else None},
						{"qty": 3, "rate": 75, "shopify_line_item_id": "102" if exact else None},
					]
				)
				RecordingAdapter.instances.clear()
				with patch_hooks(
					{
						"shopify_fulfillment_adapter": [
							"nexwave_shopify_connector.nexwave_shopify._fulfillment_adapter_test_fixtures.RecordingAdapter"
						]
					}
				):
					dns = self.process(
						so,
						[{"id": 102, "sku": TEST_ITEM, "quantity": 3}],
						[{"id": 101, "sku": TEST_ITEM, "quantity": 2}],
					)
				self.assertEqual(len(RecordingAdapter.instances), 1)
				self.assertEqual(len(RecordingAdapter.instances[0].calls), 3)
				self.assert_allocations(dns[0], so, [0, 3] if exact else [2, 1])
				self.assert_allocations(dns[1], so, [2, 0] if exact else [0, 2])
				so.reload()
				self.assertEqual([row.delivered_qty for row in so.items], [2, 3])
		RecordingAdapter.instances.clear()

	def test_later_identity_error_rolls_back_deliveries_and_allows_retry(self):
		"""A bad second fulfillment rolls back the first submitted DN and order state."""
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order(
			[
				{"qty": 2, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 3, "rate": 75, "shopify_line_item_id": "102"},
			]
		)
		payload = fulfillment_payload(
			so,
			[{"id": 102, "sku": TEST_ITEM, "quantity": 3}],
			[{"id": 999, "sku": TEST_ITEM, "quantity": 2}],
		)
		original_status = so.status
		with self.assertRaisesRegex(ValueError, "line.*match"):
			create_delivery_notes_from_fulfillments(payload, self.store)
		self.assertFalse(frappe.db.exists("Delivery Note", {"shopify_order_id": so.shopify_order_id}))
		so.reload()
		self.assertEqual([row.delivered_qty for row in so.items], [0, 0])
		self.assertEqual(so.status, original_status)
		payload["fulfillments"][1]["line_items"][0]["id"] = 101
		result = create_delivery_notes_from_fulfillments(payload, self.store)
		self.assertEqual(len(result["created"]), 2)
		so.reload()
		self.assertEqual([row.delivered_qty for row in so.items], [2, 3])
		self.assertEqual(create_delivery_notes_from_fulfillments(payload, self.store)["skipped"], 2)

	def test_shipping_payload_row_is_not_added_twice(self):
		"""Explicit shipping retains its source row once alongside repeated products."""
		service = make_shipping_service()
		self.store.add_shipping_as_item = 1
		self.store.shipping_item = service.name
		so = create_fulfillment_test_order(
			[
				{"qty": 2, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 3, "rate": 75, "shopify_line_item_id": "102"},
				{"item_code": service.name, "qty": 1, "rate": 5, "shopify_line_item_id": "103"},
			]
		)
		dn = self.process(
			so,
			[
				{"id": 102, "sku": TEST_ITEM, "quantity": 3},
				{"id": 101, "sku": TEST_ITEM, "quantity": 2},
				{"id": 103, "sku": service.name, "quantity": 1},
			],
		)[0]
		self.assert_allocations(dn, so, [2, 3, 1])
		self.assertEqual(len(dn.items), 3)
		self.assertEqual(dn.total, 430)

	def test_shipping_is_delivered_once_across_partial_fulfillments(self):
		"""Remaining mode avoids charging shipping again on later partial deliveries."""
		self.store.auto_fulfill_remaining_qty = 1
		service = make_shipping_service()
		self.store.add_shipping_as_item = 1
		self.store.shipping_item = service.name
		so = create_fulfillment_test_order(
			[
				{"qty": 2, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 3, "rate": 75, "shopify_line_item_id": "102"},
				{"item_code": service.name, "qty": 1, "rate": 5},
			]
		)
		dns = self.process(so, [{"id": 102, "sku": TEST_ITEM, "quantity": 1}])
		dns += self.process(
			so,
			[{"id": 101, "sku": TEST_ITEM, "quantity": 2}, {"id": 102, "sku": TEST_ITEM, "quantity": 2}],
		)
		self.assert_allocations(dns[0], so, [0, 1, 1])
		self.assert_allocations(dns[1], so, [2, 2, 0])
		self.assertEqual(sum(row.qty for dn in dns for row in dn.items if row.item_code == service.name), 1)

	def test_exact_repeated_requests_share_remaining_commercial_row_quantity(self):
		"""Repeated requests use their priced row's balance after an earlier shipment."""
		self.store.auto_fulfill_remaining_qty = 1
		so = create_fulfillment_test_order(
			[
				{"qty": 2, "rate": 100, "shopify_line_item_id": "101"},
				{"qty": 3, "rate": 75, "shopify_line_item_id": "102"},
			]
		)
		self.process(so, [{"id": 102, "sku": TEST_ITEM, "quantity": 1}])
		dn = self.process(
			so,
			[{"id": 102, "sku": TEST_ITEM, "quantity": 1}, {"id": 102, "sku": TEST_ITEM, "quantity": 5}],
		)[0]
		self.assert_allocations(dn, so, [0, 2])
		self.assertEqual(dn.total, 150)
		so.reload()
		self.assertEqual([row.delivered_qty for row in so.items], [0, 3])

	def test_whitespace_line_ids_remain_eligible_for_legacy_fallback(self):
		"""Whitespace-only stored identities behave consistently as missing IDs."""
		so = create_fulfillment_test_order()
		frappe.db.set_value("Sales Order Item", so.items[0].name, "shopify_line_item_id", " \t ")
		dn = self.process(so, [{"sku": TEST_ITEM, "quantity": 5}])[0]
		self.assert_allocations(dn, so, [2, 3])
