# Copyright (c) 2024, HighFlyer and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

from nexwave_shopify_connector.nexwave_shopify.fulfillment_adapter import get_fulfillment_adapter
from nexwave_shopify_connector.nexwave_shopify.utils import create_shopify_log
from nexwave_shopify_connector.utils.logger import get_logger


def sync_fulfillment(payload: dict, request_id: str | None = None, shopify_store: str | None = None):
	"""
	Webhook handler for orders/fulfilled and orders/partially_fulfilled events.

	Creates Delivery Notes for each fulfillment in the order.

	Args:
		payload: Shopify order data with fulfillments
		request_id: Log entry name for tracking
		shopify_store: Shopify Store name
	"""
	logger = get_logger()
	logger.info(
		"Processing fulfillment webhook for order %s, store: %s",
		payload.get("id"),
		shopify_store,
	)
	frappe.flags.request_id = request_id

	# Set user context for permission checks (webhook runs as Guest)
	if frappe.session.user == "Guest":
		frappe.set_user(
			"Administrator"
		)  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- webhook handler runs as Guest; needs Admin to create Delivery Notes
	else:
		logger.info("Running as user %s, skipping elevation to Administrator", frappe.session.user)

	store = frappe.get_doc("Shopify Store", shopify_store)

	try:
		result = create_delivery_notes_from_fulfillments(payload, store)

		if result["created"]:
			logger.info("Created Delivery Notes for fulfillment: %s", result["created"])
			message = f"Created {len(result['created'])} Delivery Note(s): {', '.join(result['created'])}"
			if result.get("failed"):
				message += f". Failed to create {result['failed']} Delivery Note(s) - check item mapping or warehouse configuration."
			create_shopify_log(
				status="Success" if not result.get("failed") else "Warning",
				message=message,
				shopify_store=shopify_store,
				reference_doctype="Sales Order",
				reference_name=result.get("sales_order"),
			)
		elif result.get("failed"):
			logger.warning("Failed to create Delivery Notes for fulfillment: %s", result["failed"])
			create_shopify_log(
				status="Error",
				message=f"Failed to create {result['failed']} Delivery Note(s) - check item mapping or warehouse configuration",
				shopify_store=shopify_store,
				reference_doctype="Sales Order",
				reference_name=result.get("sales_order"),
			)
		elif result["skipped"]:
			logger.info("Skipped fulfillment(s): %s", result["skipped"])
			create_shopify_log(
				status="Warning",
				message=f"Skipped {result['skipped']} fulfillment(s) - already processed",
				shopify_store=shopify_store,
			)
		else:
			logger.warning("No fulfillments to process: %s", result.get("message"))
			create_shopify_log(
				status="Warning",
				message=result.get("message", "No fulfillments to process"),
				shopify_store=shopify_store,
			)

	except Exception as e:
		frappe.db.rollback()
		logger.error(
			"Error processing fulfillment for order %s: %s",
			payload.get("id"),
			str(e),
			exc_info=True,
		)
		create_shopify_log(
			status="Error",
			exception=frappe.get_traceback(),
			message=str(e),
			shopify_store=shopify_store,
		)
		frappe.db.commit()
		raise


def create_delivery_notes_from_fulfillments(order: dict, store) -> dict:
	"""Create fulfillment deliveries atomically, leaving failed calls retryable."""
	savepoint = "shopify_fulfillment_" + frappe.generate_hash(length=10)
	frappe.db.savepoint(savepoint)
	try:
		return _create_delivery_notes_from_fulfillments(order, store)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		frappe.db.rollback()
		raise
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		raise


def _create_delivery_notes_from_fulfillments(order: dict, store) -> dict:
	"""
	Create Delivery Notes from Shopify order fulfillments.

	Args:
		order: Shopify order data containing fulfillments
		store: Shopify Store document

	Returns:
		Dict with results: {"created": [dn_names], "skipped": count, "failed": count, "sales_order": so_name, "message": str}
	"""
	logger = get_logger()
	shopify_order_id = cstr(order.get("id"))

	# Find the Sales Order
	so_name = frappe.db.get_value(
		"Sales Order",
		{"shopify_order_id": shopify_order_id, "shopify_store": store.name, "docstatus": 1},
		"name",
	)

	if not so_name:
		# Check if SO exists but is not submitted
		draft_so = frappe.db.get_value(
			"Sales Order",
			{"shopify_order_id": shopify_order_id, "shopify_store": store.name, "docstatus": 0},
			"name",
		)
		if draft_so:
			logger.warning(
				"Sales Order %s exists but is not submitted, cannot create Delivery Note",
				draft_so,
			)
			return {
				"created": [],
				"skipped": 0,
				"failed": 0,
				"sales_order": None,
				"message": f"Sales Order {draft_so} is not submitted",
			}

		logger.warning(
			"No Sales Order found for Shopify Order ID %s",
			shopify_order_id,
		)
		return {
			"created": [],
			"skipped": 0,
			"failed": 0,
			"sales_order": None,
			"message": f"Sales Order not found for Shopify Order {shopify_order_id}",
		}

	so = frappe.get_doc("Sales Order", so_name)
	adapter = get_fulfillment_adapter()

	warehouses = {
		_get_warehouse_for_location(store, cstr(value.get("location_id") or "")) or store.warehouse
		for value in order.get("fulfillments", [])
	}
	if adapter is not None:
		adapter.prepare_sources(so, order, store, warehouses - {None, ""})
	# Providers prepare source locks before order locking and retry deduplication.
	so = frappe.get_doc("Sales Order", so_name, for_update=True)
	if so.docstatus != 1 or so.shopify_store != store.name or so.shopify_order_id != shopify_order_id:
		frappe.throw(_("The Shopify Sales Order changed while fulfillment was waiting. Retry the event."))

	fulfillments = order.get("fulfillments", [])
	if not fulfillments:
		logger.info("No fulfillments in order %s", shopify_order_id)
		return {
			"created": [],
			"skipped": 0,
			"failed": 0,
			"sales_order": so_name,
			"message": "No fulfillments in order",
		}

	# Check for existing DNs against this SO
	has_existing_dns = _has_existing_delivery_notes(so_name)

	if has_existing_dns and not store.auto_fulfill_remaining_qty:
		logger.info(
			"Skipping DN creation for SO %s - existing Delivery Notes found and "
			"auto_fulfill_remaining_qty is disabled",
			so_name,
		)
		return {
			"created": [],
			"skipped": len(fulfillments),
			"failed": 0,
			"sales_order": so_name,
			"message": f"Existing Delivery Notes found for {so_name}. Enable 'Auto-create Delivery Notes for Remaining Qty' in Shopify Store settings to auto-create DNs for remaining quantities.",
		}

	created_dns = []
	skipped_count = 0
	failed_count = 0

	for fulfillment in fulfillments:
		so.reload()
		fulfillment_id = cstr(fulfillment.get("id"))

		# Check if DN already exists for this fulfillment (deduplication, store-scoped)
		existing_dn = frappe.db.get_value(
			"Delivery Note",
			{"shopify_fulfillment_id": fulfillment_id, "shopify_store": store.name},
			"name",
			for_update=True,
		)

		if existing_dn:
			logger.info(
				"Delivery Note %s already exists for fulfillment %s, skipping",
				existing_dn,
				fulfillment_id,
			)
			skipped_count += 1
			continue

		# Only process successful fulfillments
		status = fulfillment.get("status", "").lower()
		if status not in ("success", ""):
			logger.info(
				"Skipping fulfillment %s with status %s",
				fulfillment_id,
				status,
			)
			continue

		dn_name = _create_delivery_note_from_fulfillment(
			fulfillment=fulfillment,
			so=so,
			store=store,
			shopify_order_id=shopify_order_id,
			order=order,
			adapter=adapter,
		)

		if dn_name:
			created_dns.append(dn_name)
			logger.info(
				"Created Delivery Note %s for fulfillment %s",
				dn_name,
				fulfillment_id,
			)
		else:
			failed_count += 1
			logger.warning(
				"Failed to create Delivery Note for fulfillment %s - check item mapping or warehouse configuration",
				fulfillment_id,
			)

	# Update fulfillment status on Sales Order
	fulfillment_status = order.get("fulfillment_status") or "unfulfilled"
	frappe.db.set_value("Sales Order", so_name, "shopify_fulfillment_status", fulfillment_status)

	return {
		"created": created_dns,
		"skipped": skipped_count,
		"failed": failed_count,
		"sales_order": so_name,
		"message": None,
	}


def _create_delivery_note_from_fulfillment(
	fulfillment: dict,
	so,
	store,
	shopify_order_id: str,
	order: dict,
	adapter=None,
) -> str | None:
	"""
	Create a single Delivery Note from a Shopify fulfillment.

	Args:
		fulfillment: Shopify fulfillment data
		so: Sales Order document
		store: Shopify Store document
		shopify_order_id: Shopify order ID
		order: Full Shopify order data

	Returns:
		Delivery Note name if created, None otherwise
	"""
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	logger = get_logger()
	fulfillment_id = cstr(fulfillment.get("id"))
	location_id = cstr(fulfillment.get("location_id") or "")
	line_items = fulfillment.get("line_items", [])

	logger.info(
		"Creating DN from fulfillment %s: location_id=%s, line_items_count=%s, SO=%s",
		fulfillment_id,
		location_id,
		len(line_items),
		so.name,
	)

	if not line_items:
		logger.warning("No line items in fulfillment %s", fulfillment_id)
		return None

	# Create DN from SO (skip item mapping so we can manually add fulfillment items)
	logger.info("Creating DN from SO %s (skip_item_mapping=True)", so.name)
	dn = make_delivery_note(so.name, kwargs={"skip_item_mapping": True})
	logger.info("DN created from SO, customer=%s", dn.customer)

	# Set Shopify fields
	dn.shopify_store = store.name
	dn.shopify_order_id = shopify_order_id
	dn.shopify_order_number = order.get("name")
	dn.shopify_fulfillment_id = fulfillment_id
	dn.shopify_customer_note = order.get("note")

	# Set naming series if configured
	if store.delivery_note_series:
		dn.naming_series = store.delivery_note_series

	# Set cost center if configured
	if store.cost_center:
		dn.cost_center = store.cost_center

	# Get warehouse for the location
	warehouse = _get_warehouse_for_location(store, location_id)
	logger.info("Resolved warehouse for location %s: %s", location_id, warehouse)

	# Build items from fulfillment line items
	logger.info(
		"Building DN items from %s fulfillment line items, SO has %s items",
		len(line_items),
		len(so.items),
	)
	dn_items = (
		adapter.get_delivery_items(so, line_items, warehouse or store.warehouse, store)
		if adapter is not None
		else None
	)
	if dn_items is not None and (
		not isinstance(dn_items, list) or any(not isinstance(item, dict) for item in dn_items)
	):
		frappe.throw(_("The Shopify fulfillment adapter must return None or a list of item dictionaries."))
	if dn_items is None:
		dn_items = _get_fulfillment_items(
			so_items=so.items,
			fulfillment_items=line_items,
			warehouse=warehouse,
			store=store,
			so_name=so.name,
		)
	else:
		# Providers may reuse their rows across fulfillments; shipping is local.
		dn_items = [dict(item) for item in dn_items]

	# Add shipping items if configured
	if store.add_shipping_as_item and store.shipping_item:
		# Get delivered qty map for shipping item check if auto_fulfill_remaining_qty is enabled
		delivered_qty_map = {}
		if store.auto_fulfill_remaining_qty:
			delivered_qty_map = _get_delivered_qty_map(so.name)

		for so_item in so.items:
			if so_item.item_code == store.shipping_item:
				if any(item.get("so_detail") == so_item.name for item in dn_items):
					continue
				qty = so_item.qty

				# Check remaining qty if setting is enabled
				if store.auto_fulfill_remaining_qty:
					already_delivered = delivered_qty_map.get(so_item.name, 0)
					remaining_qty = so_item.qty - already_delivered
					if remaining_qty <= 0:
						logger.info("Shipping item %s already delivered, skipping", so_item.item_code)
						continue
					qty = min(qty, remaining_qty)

				dn_items.append(
					{
						"item_code": so_item.item_code,
						"item_name": so_item.item_name,
						"description": so_item.description,
						"qty": qty,
						"rate": so_item.rate,
						"warehouse": warehouse or store.warehouse,
						"against_sales_order": so_item.parent,
						"so_detail": so_item.name,
						"cost_center": store.cost_center,
					}
				)
				logger.info("Added shipping item %s to DN (qty: %s)", so_item.item_code, qty)

	if not dn_items:
		logger.warning(
			"No matching items found for fulfillment %s",
			fulfillment_id,
		)
		return None

	logger.info("Built %s DN items from fulfillment", len(dn_items))
	for idx, item in enumerate(dn_items):
		logger.info(
			"  DN item %s: item_code=%s, qty=%s, warehouse=%s, so_detail=%s",
			idx + 1,
			item.get("item_code"),
			item.get("qty"),
			item.get("warehouse"),
			item.get("so_detail"),
		)

	dn.items = []
	for item in dn_items:
		dn.append("items", item)

	logger.info("Inserting and submitting DN for fulfillment %s", fulfillment_id)
	dn.flags.ignore_mandatory = True
	dn.insert(ignore_permissions=True)
	dn.submit()
	logger.info("DN %s created and submitted successfully", dn.name)

	# Add tracking info as comment (must be after insert/submit)
	tracking_info = _get_tracking_info(fulfillment)
	if tracking_info:
		logger.info("Adding tracking info to DN %s: %s", dn.name, tracking_info[:100])
		try:
			dn.add_comment(text=tracking_info, comment_type="Comment")
		except Exception as e:
			logger.warning("Failed to add tracking comment to DN %s: %s", dn.name, str(e))

	return dn.name


def _get_fulfillment_items(
	so_items: list,
	fulfillment_items: list,
	warehouse: str,
	store,
	so_name: str,
) -> list:
	"""
	Match fulfillment line items to Sales Order items and build DN item list.

	Args:
		so_items: Sales Order items
		fulfillment_items: Shopify fulfillment line items
		warehouse: Warehouse to set on items
		store: Shopify Store document
		so_name: Sales Order name (for remaining qty calculation)

	Returns:
		List of item dicts for Delivery Note
	"""
	logger = get_logger()
	dn_items = []
	use_variant_selling_uom = cint(store.get("use_variant_selling_uom"))

	# Keep every order row; repeated SKUs can have different quantities and rates.
	so_items_by_sku = {}
	so_item_by_id = {}
	for so_item in so_items:
		so_items_by_sku.setdefault(so_item.item_code, []).append(so_item)
		line_id = cstr(so_item.get("shopify_line_item_id")).strip()
		if line_id:
			if line_id in so_item_by_id:
				raise ValueError(f"Duplicate Shopify line item ID '{line_id}' in Sales Order '{so_name}'.")
			so_item_by_id[line_id] = so_item

	# The outer gate still controls existing DNs in default mode. Refresh here
	# because an earlier fulfillment in this payload may just have submitted a DN.
	delivered_qty_map = _get_delivered_qty_map(so_name)
	remaining_by_row = {
		row.name: max(flt(row.qty) - flt(delivered_qty_map.get(row.name)), 0) for row in so_items
	}

	for f_item in fulfillment_items:
		qty = flt(f_item.get("quantity", 1))
		if qty <= 0:
			continue

		line_id = cstr(f_item.get("id")).strip()
		if line_id and line_id in so_item_by_id:
			# Identity survives changed SKUs and out-of-order partial fulfillments.
			candidates = [so_item_by_id[line_id]]
		else:
			if use_variant_selling_uom and len(so_item_by_id) == len(so_items):
				raise ValueError(
					f"Shopify fulfillment line '{line_id or '(missing ID)'}' does not match "
					f"the stored line IDs in Sales Order '{so_name}'."
				)
			sku = cstr(f_item.get("sku")).strip()
			if not sku:
				sku = cstr(f_item.get("variant_id") or f_item.get("product_id"))

			if sku not in so_items_by_sku:
				item_code = frappe.db.get_value("Item", {"name": sku}) or frappe.db.get_value(
					"Item", {"item_code": sku}
				)
				if item_code and item_code in so_items_by_sku:
					sku = item_code
				else:
					logger.warning("SKU %s from fulfillment not found in Sales Order items", sku)
					continue

			# Older imports lack line IDs. Allocate those rows in order, without
			# borrowing the price or capacity of a row with a different known ID.
			candidates = [
				row for row in so_items_by_sku[sku] if not cstr(row.get("shopify_line_item_id")).strip()
			]
			if not candidates:
				raise ValueError(
					f"Shopify fulfillment line '{line_id or '(missing ID)'}' does not match "
					f"the stored line IDs for item '{sku}' in Sales Order '{so_name}'."
				)

		allocations = []
		pending_qty = qty
		for so_item in candidates:
			allocated_qty = min(pending_qty, max(remaining_by_row[so_item.name], 0))
			if allocated_qty > 0:
				allocations.append((so_item, allocated_qty))
				remaining_by_row[so_item.name] -= allocated_qty
				pending_qty -= allocated_qty
			if pending_qty <= 0:
				break

		if pending_qty > 0:
			if store.auto_fulfill_remaining_qty:
				logger.info(
					"Capping fulfillment line %s by %s to remaining order quantity", line_id, pending_qty
				)
			else:
				# Preserve native over-delivery allowance/validation in default mode.
				so_item = candidates[-1]
				if allocations and allocations[-1][0].name == so_item.name:
					allocations[-1] = (so_item, allocations[-1][1] + pending_qty)
				else:
					allocations.append((so_item, pending_qty))
				remaining_by_row[so_item.name] -= pending_qty

		for so_item, allocated_qty in allocations:
			row = {
				"item_code": so_item.item_code,
				"item_name": so_item.item_name,
				"description": so_item.description,
				"qty": allocated_qty,
				"rate": so_item.rate,
				"warehouse": warehouse or store.warehouse,
				"against_sales_order": so_item.parent,
				"so_detail": so_item.name,
				"cost_center": store.cost_center,
			}
			if use_variant_selling_uom:
				row.update(
					uom=so_item.uom,
					stock_uom=so_item.stock_uom,
					conversion_factor=so_item.conversion_factor,
					price_list_rate=so_item.price_list_rate,
					discount_percentage=so_item.discount_percentage,
					discount_amount=so_item.discount_amount,
					item_tax_template=so_item.item_tax_template,
					item_tax_rate=so_item.item_tax_rate,
				)
			dn_items.append(row)

	return dn_items


def _get_warehouse_for_location(store, location_id: str) -> str:
	"""
	Get ERPNext warehouse for a Shopify location ID.

	Args:
		store: Shopify Store document
		location_id: Shopify location ID

	Returns:
		Warehouse name, falls back to store default warehouse
	"""
	if not location_id:
		return store.warehouse

	# Look up in warehouse mapping
	for mapping in store.warehouse_mapping or []:
		if mapping.shopify_location_id == location_id:
			return mapping.erpnext_warehouse

	# Fallback to default warehouse
	return store.warehouse


def _get_tracking_info(fulfillment: dict) -> str | None:
	"""
	Build tracking information string from fulfillment data.

	Args:
		fulfillment: Shopify fulfillment data

	Returns:
		Formatted tracking info string or None
	"""
	tracking_company = fulfillment.get("tracking_company")
	tracking_numbers = fulfillment.get("tracking_numbers") or []
	tracking_urls = fulfillment.get("tracking_urls") or []

	if not tracking_company and not tracking_numbers:
		return None

	parts = []
	if tracking_company:
		parts.append(f"Carrier: {tracking_company}")

	if tracking_numbers:
		parts.append(f"Tracking Number(s): {', '.join(tracking_numbers)}")

	if tracking_urls:
		parts.append(f"Tracking URL(s): {', '.join(tracking_urls)}")

	return "\n".join(parts)


def _has_existing_delivery_notes(so_name: str) -> bool:
	"""
	Check if any Delivery Notes exist against a Sales Order.

	Includes both draft (docstatus=0) and submitted (docstatus=1) DNs.

	Args:
		so_name: Sales Order name

	Returns:
		True if at least one DN exists
	"""
	return bool(
		frappe.db.sql(
			"SELECT name FROM `tabDelivery Note Item` "
			"WHERE against_sales_order=%s AND docstatus IN (0, 1) FOR UPDATE",
			(so_name,),
		)
	)


def _get_delivered_qty_map(so_name: str) -> dict[str, float]:
	"""
	Get total delivered quantities for each SO item.

	Only counts submitted DNs (docstatus=1) for qty calculation.

	Args:
		so_name: Sales Order name

	Returns:
		Dict mapping so_detail (SO Item name) → total delivered qty
	"""
	delivered_items = frappe.db.sql(
		"SELECT so_detail, qty FROM `tabDelivery Note Item` "
		"WHERE against_sales_order=%s AND docstatus=1 FOR UPDATE",
		(so_name,),
		as_dict=True,
	)

	delivered_qty_map = {}
	for item in delivered_items:
		so_detail = item.get("so_detail")
		if so_detail:
			delivered_qty_map[so_detail] = delivered_qty_map.get(so_detail, 0) + item.get("qty", 0)

	return delivered_qty_map
