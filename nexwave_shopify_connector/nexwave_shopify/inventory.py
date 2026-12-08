# Copyright (c) 2024, HighFlyer and contributors
# For license information, please see license.txt

import hashlib
import math
import re
import time
import uuid
from collections import Counter
from decimal import Decimal
from functools import wraps
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, now_datetime
from shopify.api_version import ApiVersion, Release
from shopify.session import Session

from nexwave_shopify_connector.nexwave_shopify.inventory_graphql import (
	INVENTORY_BATCH_SIZE,
	NODES_BATCH_SIZE,
	THROTTLE_MIN_AVAILABLE,
	BatchResult,
	ShopifyGraphQLError,
	ThrottleStatus,
	fetch_inventory_item_ids,
	set_inventory_batch,
)
from nexwave_shopify_connector.nexwave_shopify.utils import create_shopify_log
from nexwave_shopify_connector.nexwave_shopify.variant_mapping import valid_pack_factor
from nexwave_shopify_connector.utils.logger import get_logger

if TYPE_CHECKING:
	from nexwave_shopify_connector.nexwave_shopify.doctype.shopify_store.shopify_store import ShopifyStore


INVENTORY_SYNC_MODE_FULL = "Full Inventory"
INVENTORY_SYNC_MODE_CHANGED_BINS = "Changed Bins"
MIN_INVENTORY_API_VERSION = "2026-01"

INVENTORY_SYNC_METHOD_FULL = "nexwave_shopify_connector.nexwave_shopify.inventory.sync_store_inventory"
INVENTORY_SYNC_METHOD_CHANGED_BINS = (
	"nexwave_shopify_connector.nexwave_shopify.inventory.sync_changed_bin_inventory"
)


def _get_inventory_api_version(configured_api_version: str | None) -> str:
	"""Clamp inventory API calls to the minimum supported Shopify contract."""
	if not configured_api_version:
		return MIN_INVENTORY_API_VERSION

	api_version = str(configured_api_version).strip()
	if api_version.lower() == "unstable":
		return "unstable"

	match = re.fullmatch(r"(\d{4})-(01|04|07|10)", api_version)
	if not match:
		return MIN_INVENTORY_API_VERSION

	year, month = int(match.group(1)), int(match.group(2))
	return api_version if (year, month) >= (2026, 1) else MIN_INVENTORY_API_VERSION


def update_inventory_on_shopify():
	"""
	Scheduler job - sync inventory for all enabled stores.

	Runs every 10 minutes (configured in hooks.py) but checks each store's
	inventory_sync_frequency to determine if it's time to sync.
	"""
	# Get all stores with inventory sync enabled
	stores = frappe.get_all("Shopify Store", filters={"enabled": 1, "enable_inventory_sync": 1}, pluck="name")

	for store_name in stores:
		store = frappe.get_doc("Shopify Store", store_name)

		# Check if it's time to sync based on frequency
		if not _should_sync_inventory(store):
			continue

		sync_method = INVENTORY_SYNC_METHOD_FULL
		if (store.get("inventory_sync_mode") or INVENTORY_SYNC_MODE_FULL) == INVENTORY_SYNC_MODE_CHANGED_BINS:
			sync_method = INVENTORY_SYNC_METHOD_CHANGED_BINS

		# Enqueue inventory sync for this store
		frappe.enqueue(
			sync_method,
			queue="long",
			timeout=10800,  # 3 hour timeout for large inventories
			job_id=f"inventory_sync_{store_name}",
			deduplicate=True,
			store_name=store_name,
		)


def _should_sync_inventory(store) -> bool:
	"""
	Check if inventory sync should run based on store's sync frequency.

	Args:
		store: Shopify Store document

	Returns:
		True if sync should run
	"""
	last_attempt = store.get("last_inventory_sync_attempt") or store.last_inventory_sync
	if not last_attempt:
		return True

	frequency_minutes = store.inventory_sync_frequency or 60
	next_sync_time = add_to_date(last_attempt, minutes=frequency_minutes)

	return now_datetime() >= next_sync_time


def _record_inventory_sync_attempt(store_name: str):
	"""Persist the schedule clock before a store run can fail."""
	started_at = now_datetime()
	frappe.db.set_value("Shopify Store", store_name, "last_inventory_sync_attempt", started_at)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background job attempt must survive failure
	return started_at


def _get_location_mapping(store) -> list[tuple[str, str]]:
	"""Return valid (Shopify location id, ERPNext warehouse) pairs for a store."""
	return [
		(m.shopify_location_id, m.erpnext_warehouse)
		for m in store.warehouse_mapping or []
		if m.shopify_location_id and m.erpnext_warehouse
	]


def _include_draft_order_reservations(store) -> bool:
	return bool(cint(store.get("reserve_stock_for_draft_orders")))


def _clear_successful_pending_inventory_sync(
	store_name: str,
	snapshot_items: list[dict],
	resolved_items: list[dict],
	location_mapping: list[tuple[str, str]],
	quantities_by_location: dict[str, list[dict]],
	succeeded: Counter[str],
	failed_item_codes: set[str],
	skipped_items: list[dict] | None = None,
) -> None:
	"""Clear snapshot pending rows only after every sibling target succeeds.

	Batch results identify source items, not mapping rows. Keep every pending
	row for an item until all its variants and locations succeeded together.
	Conditional updates preserve mappings changed while the request was in flight.
	"""
	if not any(cint(item.get("inventory_sync_pending")) for item in snapshot_items):
		return

	resolved_by_row = {item["item_shopify_store_name"]: item for item in resolved_items}
	order_only = {
		row["item_shopify_store_name"]
		for row in skipped_items or []
		if "pack_factor" in row and row.get("_skip_reason") in ("not_tracked", "order_only")
	}
	rows_by_item: dict[str, list[dict]] = {}
	for item in snapshot_items:
		if item["item_shopify_store_name"] in order_only:
			if item.get("inventory_sync_pending"):
				_clear_pending_row(store_name, item, item.get("shopify_inventory_item_id"))
			continue
		rows_by_item.setdefault(item["item_code"], []).append(item)

	prepared_targets: dict[str, set[tuple[str, str]]] = {}
	for location_id, quantities in quantities_by_location.items():
		for quantity in quantities:
			prepared_targets.setdefault(quantity["item_code"], set()).add(
				(str(quantity["inventory_item_id"]), str(location_id))
			)

	locations = {str(location_id) for location_id, _warehouse in location_mapping}
	for item_code, rows in rows_by_item.items():
		pending_rows = [row for row in rows if cint(row.get("inventory_sync_pending"))]
		if not pending_rows or item_code in failed_item_codes:
			continue
		if any(row["item_shopify_store_name"] not in resolved_by_row for row in rows):
			continue

		expected_targets = {
			(str(resolved_by_row[row["item_shopify_store_name"]]["shopify_inventory_item_id"]), location_id)
			for row in rows
			for location_id in locations
		}
		if not expected_targets or prepared_targets.get(item_code) != expected_targets:
			continue
		if succeeded[item_code] != len(expected_targets):
			continue

		for row in pending_rows:
			resolved_row = resolved_by_row[row["item_shopify_store_name"]]
			_clear_pending_row(store_name, row, resolved_row["shopify_inventory_item_id"])


def _clear_pending_row(store_name, row, inventory_id):
	filters = {
		"name": row["item_shopify_store_name"],
		"parent": row["item_code"],
		"parenttype": "Item",
		"parentfield": "shopify_stores",
		"shopify_store": store_name,
		"enabled": 1,
		"inventory_sync_pending": 1,
		"shopify_variant_id": row["shopify_variant_id"],
		"shopify_product_id": row.get("shopify_product_id"),
		"shopify_inventory_item_id": inventory_id,
		"shopify_sku": row.get("shopify_sku"),
		"modified": row["mapping_modified"],
	}
	frappe.db.set_value("Item Shopify Store", filters, "inventory_sync_pending", 0, update_modified=False)


def _serialize_pack_inventory(job):
	"""Keep one strict-store writer from reading a balance until its predecessor has finished sending."""

	@wraps(job)
	def run(store_name, *args, **kwargs):
		if not frappe.db.get_value("Shopify Store", store_name, "use_variant_selling_uom", ignore=True):
			return job(store_name, *args, **kwargs)

		key = hashlib.sha256(f"shopify-inventory:{frappe.local.site}:{store_name}".encode()).hexdigest()
		# A connection-scoped advisory lock survives the job's phased commits. Nested
		# changed-bin jobs can acquire it recursively on the same MariaDB connection.
		if frappe.db.sql("SELECT GET_LOCK(%s, 30)", (key,))[0][0] != 1:
			frappe.throw(
				_("Another pack inventory sync is running for {0}. Retry this sync.").format(store_name)
			)
		try:
			# At this job boundary, discard the repeatable-read snapshot opened before
			# waiting for the lock. A delayed job must calculate from current stock.
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- start a fresh inventory job snapshot
			result = job(store_name, *args, **kwargs)
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- publish acknowledgments before releasing the store lock
			return result
		finally:
			frappe.db.sql("SELECT RELEASE_LOCK(%s)", (key,))

	return run


@_serialize_pack_inventory
def sync_store_inventory(store_name: str, force: bool = False):
	"""
	Sync inventory for all items linked to a specific store.

	Args:
		store_name: Shopify Store name
		force: When True, bypass the sync frequency check. Used by manual
			triggers so the operator can re-run the sync immediately even if
			the last successful sync was recent.
	"""
	logger = get_logger()
	logger.info("Syncing inventory for Shopify store: %s", store_name)
	store = frappe.get_doc("Shopify Store", store_name)

	if not store.enabled or not store.enable_inventory_sync:
		return

	# Guard against duplicate jobs: with a single long-queue worker, duplicate
	# jobs run sequentially. Re-check the sync interval with fresh DB data
	# so that if a previous job already completed, this one skips. Manual
	# triggers pass force=True to bypass this check.
	if not force and not _should_sync_inventory(store):
		logger.info(
			"Skipping inventory sync for %s, already synced at %s",
			store_name,
			store.last_inventory_sync,
		)
		return

	# Bench config bailout: allows operators to disable GraphQL inventory sync per-store
	# without touching doctype settings (e.g., during a production incident).
	skip_stores = frappe.conf.get("nexwave_shopify_disable_graphql_inventory_sync") or []
	if store_name in skip_stores:
		logger.warning("Inventory sync disabled via bench config for %s", store_name)
		return

	scan_started_at = _record_inventory_sync_attempt(store_name)

	if not store.warehouse_mapping:
		logger.error("No warehouse mappings configured for inventory sync for Shopify store: %s", store_name)
		frappe.log_error(
			title=f"Shopify Inventory Sync - {store_name}",
			message="No warehouse mappings configured for inventory sync",
		)
		return

	# Get auth details
	api_version = _get_inventory_api_version(store.api_version)
	_init_shopify_api_versions(api_version)
	access_token = store.get_password("access_token")

	if not access_token:
		frappe.log_error(
			title=f"Shopify Inventory Sync Error - {store_name}",
			message=f"Access token not configured for store {store_name}",
		)
		return

	# Get all items with Shopify product/variant IDs for this store
	items_to_sync = get_items_with_shopify_ids(
		store_name, pack_mode=bool(store.get("use_variant_selling_uom"))
	)

	if not items_to_sync:
		logger.warning("No items to sync for Shopify store: %s", store_name)
		frappe.db.set_value("Shopify Store", store_name, "last_inventory_sync", scan_started_at)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background sync job: phased commit
		return

	# Build location mapping from warehouse_mapping
	location_mapping = _get_location_mapping(store)
	if not location_mapping:
		logger.error("No valid location mappings for inventory sync for Shopify store: %s", store_name)
		frappe.log_error(
			title=f"Shopify Inventory Sync - {store_name}",
			message="No valid location mappings (location_id + warehouse) configured",
		)
		return

	t0 = time.monotonic()
	timestamp_iso = now_datetime().isoformat()
	total_sync = 0
	total_skip = 0
	total_error = 0
	succeeded = Counter()
	failed_item_codes = set()
	snapshot_items = items_to_sync

	# Bulk read Bin quantities for all (item, warehouse) pairs in one shot
	pairs = [(item["item_code"], wh) for item in items_to_sync for (_loc, wh) in location_mapping]
	qty_by_pair = _bulk_get_stock_qty(
		pairs,
		include_draft_order_reservations=_include_draft_order_reservations(store),
	)

	try:
		with Session.temp(store.shop_domain, api_version, access_token):
			# Lazy backfill: fill shopify_inventory_item_id on rows that are empty.
			items_to_sync, skipped_backfill, errored_backfill = _resolve_inventory_item_ids(
				store_name, items_to_sync, logger
			)
			resolved_store_items = items_to_sync
			target_owners = _build_inventory_target_owner_map(items_to_sync)
			items_to_sync, skipped_definitions = _filter_inventory_items(
				items_to_sync, location_mapping, qty_by_pair, store_name, "sync_store_inventory"
			)
			total_skip += skipped_definitions
			total_skip += len(skipped_backfill)
			total_error += len(errored_backfill)
			# Log backfill failures as errors so the sync summary surfaces them
			# instead of masking them as successful skips.
			for item in errored_backfill:
				create_shopify_log(
					status="Error",
					method="sync_store_inventory",
					shopify_store=store_name,
					message=f"Backfill failed for {item.get('item_code')}",
					exception=item.get("_error_reason", ""),
					reference_doctype="Item",
					reference_name=item.get("item_code"),
				)

			quantities_by_location, preparation_failures = _prepare_inventory_quantities(
				location_mapping, items_to_sync, qty_by_pair, target_owners
			)
			total_error += len(preparation_failures)
			failed_item_codes.update(item_code for item_code, _error in preparation_failures)
			_persist_inventory_failures(
				preparation_failures,
				method="sync_store_inventory",
				store_name=store_name,
				message_prefix="Inventory preparation conflict",
			)

			recovery = _InventoryBatchRecovery(
				store_name=store_name,
				items=resolved_store_items,
				quantities_by_location=quantities_by_location,
				logger=logger,
			)

			for location_id, qty_entries in quantities_by_location.items():
				if not qty_entries:
					continue

				num_batches = max(1, math.ceil(len(qty_entries) / INVENTORY_BATCH_SIZE))
				for i, chunk in enumerate(_chunked(qty_entries, INVENTORY_BATCH_SIZE), start=1):
					batch_t0 = time.monotonic()
					try:
						result = recovery.execute(
							chunk=chunk,
							store_name=store_name,
							timestamp_iso=timestamp_iso,
							logger=logger,
							api_version=api_version,
						)
					except ShopifyGraphQLError as e:
						# Whole batch failed after retries
						# TODO: per-item log fan-out for a 250-item batch can
						# produce a burst of Error logs for a single root cause.
						# Future PR: emit one aggregate Error log per failed
						# batch and a debug logger line listing the item codes.
						total_error += len(chunk)
						failed_item_codes.update(q["item_code"] for q in chunk)
						for q in chunk:
							create_shopify_log(
								status="Error",
								method="sync_store_inventory",
								shopify_store=store_name,
								message=f"Batch failed for {q['item_code']}",
								exception=str(e),
								reference_doctype="Item",
								reference_name=q["item_code"],
								request_data={
									"location_id": location_id,
									"qty": q["qty"],
								},
							)
						continue

					total_sync += len(result.succeeded)
					total_error += len(result.failed)
					succeeded.update(result.succeeded)
					failed_item_codes.update(item_code for item_code, _error in result.failed)
					_persist_inventory_failures(
						result.failed,
						method="sync_store_inventory",
						store_name=store_name,
					)

					batch_elapsed = time.monotonic() - batch_t0
					logger.info(
						"Processed batch %s/%s (%s items) in %.2fs for location %s, %s cost pts remaining",
						i,
						num_batches,
						len(chunk),
						batch_elapsed,
						location_id,
						result.throttle.currently_available,
					)
					_throttle_if_needed(result.throttle, logger)

		_clear_successful_pending_inventory_sync(
			store_name,
			snapshot_items,
			items_to_sync,
			location_mapping,
			quantities_by_location,
			succeeded,
			failed_item_codes,
			skipped_backfill,
		)

		# A full run also establishes the Changed Bins cursor. Keep failed targets
		# in the next scan, and do not skip changes made while this run executes.
		order_only_run = (
			bool(store.get("use_variant_selling_uom"))
			and len(skipped_backfill) == len(snapshot_items)
			and all(row.get("_skip_reason") in ("not_tracked", "order_only") for row in skipped_backfill)
		)
		if (total_sync > 0 or order_only_run) and total_error == 0:
			frappe.db.set_value("Shopify Store", store_name, "last_inventory_sync", scan_started_at)
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background sync job: phased commit

		# Determine overall status
		if total_error > 0 and total_sync == 0:
			status = "Error"  # Complete failure
		elif total_sync == 0 and total_skip > 0 and not order_only_run:
			# Zero-progress run: no errors but nothing was actually pushed.
			# Could be a legitimate state (all items untracked) or config
			# drift (e.g., mass variant deletion). Surface as Warning so
			# operators investigate rather than assume success.
			status = "Warning"
		elif total_error > 0:
			status = "Warning"  # Partial success
		else:
			status = "Success"  # All items synced

		elapsed = int(time.monotonic() - t0)
		summary = (
			f"Sync complete: {total_sync} synced, {total_skip} skipped, {total_error} errors, {elapsed}s"
		)
		logger.info("%s - store=%s status=%s", summary, store_name, status)
		create_shopify_log(
			status=status,
			method="sync_store_inventory",
			shopify_store=store_name,
			message=summary,
			reference_doctype="Shopify Store",
			reference_name=store_name,
		)

	except Exception as e:
		logger.error(
			"Store-level sync error for Shopify store: %s, error: %s", store_name, str(e), exc_info=True
		)
		create_shopify_log(
			status="Error",
			method="sync_store_inventory",
			shopify_store=store_name,
			message=f"Store-level sync error: {e!s}",
			exception=frappe.get_traceback(),
			reference_doctype="Shopify Store",
			reference_name=store_name,
		)


@_serialize_pack_inventory
def sync_changed_bin_inventory(store_name: str, force: bool = False):
	"""
	Sync only items with changed stock Bin rows or recently synced Shopify mappings.

	An empty cursor falls back to a full inventory sync to establish the first
	baseline. The cursor only advances after all selected items are processed
	without errors; no-op scans also advance the cursor.
	"""
	logger = get_logger()
	logger.info("Syncing changed Bin inventory for Shopify store: %s", store_name)
	store = frappe.get_doc("Shopify Store", store_name)

	if not store.enabled or not store.enable_inventory_sync:
		return

	if not force and not _should_sync_inventory(store):
		logger.info(
			"Skipping changed Bin inventory sync for %s, already synced at %s",
			store_name,
			store.last_inventory_sync,
		)
		return

	skip_stores = frappe.conf.get("nexwave_shopify_disable_graphql_inventory_sync") or []
	if store_name in skip_stores:
		logger.warning("Changed Bin inventory sync disabled via bench config for %s", store_name)
		return

	if not store.last_inventory_sync:
		logger.info("No inventory sync cursor for %s; running full inventory sync baseline", store_name)
		sync_store_inventory(store_name, force=True)
		return

	scan_started_at = _record_inventory_sync_attempt(store_name)

	if not store.warehouse_mapping:
		logger.error("No warehouse mappings configured for inventory sync for Shopify store: %s", store_name)
		frappe.log_error(
			title=f"Shopify Inventory Sync - {store_name}",
			message="No warehouse mappings configured for inventory sync",
		)
		return

	location_mapping = _get_location_mapping(store)
	if not location_mapping:
		logger.error("No valid location mappings for inventory sync for Shopify store: %s", store_name)
		frappe.log_error(
			title=f"Shopify Inventory Sync - {store_name}",
			message="No valid location mappings (location_id + warehouse) configured",
		)
		return

	t0 = time.monotonic()
	item_codes = _get_changed_inventory_item_codes(
		store=store,
		since=store.last_inventory_sync,
		until=scan_started_at,
		location_mapping=location_mapping,
	)

	if not item_codes:
		frappe.db.set_value("Shopify Store", store_name, "last_inventory_sync", scan_started_at)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background sync job: phased commit
		elapsed = int(time.monotonic() - t0)
		summary = f"Changed Bin sync complete: 0 synced, 0 skipped, 0 errors, {elapsed}s"
		logger.info("%s - store=%s status=Success", summary, store_name)
		create_shopify_log(
			status="Success",
			method="sync_changed_bin_inventory",
			shopify_store=store_name,
			message=summary,
			reference_doctype="Shopify Store",
			reference_name=store_name,
		)
		return

	stats = sync_items_inventory(store_name, item_codes, source="changed_bins")
	if stats["errors"] == 0:
		frappe.db.set_value("Shopify Store", store_name, "last_inventory_sync", scan_started_at)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- background sync job: phased commit

	if stats["errors"] > 0 and stats["synced"] == 0:
		status = "Error"
	elif stats["errors"] > 0:
		status = "Warning"
	else:
		status = "Success"

	summary = (
		f"Changed Bin sync complete: {stats['synced']} synced, {stats['skipped']} skipped, "
		f"{stats['errors']} errors, {stats['elapsed']}s"
	)
	logger.info("%s - store=%s status=%s", summary, store_name, status)
	create_shopify_log(
		status=status,
		method="sync_changed_bin_inventory",
		shopify_store=store_name,
		message=summary,
		reference_doctype="Shopify Store",
		reference_name=store_name,
	)


@_serialize_pack_inventory
def sync_items_inventory(
	store_name: str,
	item_codes: list[str] | tuple[str, ...] | set[str],
	source: str = "changed_bins",
) -> dict[str, int]:
	"""Sync inventory for a provided set of item codes using the bulk GraphQL path."""
	logger = get_logger()
	method = "sync_changed_bin_inventory" if source == "changed_bins" else "sync_items_inventory"
	t0 = time.monotonic()
	stats = {"synced": 0, "skipped": 0, "errors": 0, "elapsed": 0}
	succeeded = Counter()
	failed_item_codes = set()
	item_codes = sorted({item_code for item_code in item_codes if item_code})

	if not item_codes:
		return stats

	try:
		store = frappe.get_doc("Shopify Store", store_name)
		if not store.enabled or not store.enable_inventory_sync:
			return stats

		skip_stores = frappe.conf.get("nexwave_shopify_disable_graphql_inventory_sync") or []
		if store_name in skip_stores:
			logger.warning("Inventory sync disabled via bench config for %s", store_name)
			return stats

		location_mapping = _get_location_mapping(store)
		if not location_mapping:
			logger.error("No valid location mappings for inventory sync for Shopify store: %s", store_name)
			create_shopify_log(
				status="Error",
				method=method,
				shopify_store=store_name,
				message="No valid location mappings (location_id + warehouse) configured",
				reference_doctype="Shopify Store",
				reference_name=store_name,
			)
			stats["errors"] = len(item_codes)
			return stats

		api_version = _get_inventory_api_version(store.api_version)
		_init_shopify_api_versions(api_version)
		access_token = store.get_password("access_token")
		if not access_token:
			create_shopify_log(
				status="Error",
				method=method,
				shopify_store=store_name,
				message=f"Access token not configured for store {store_name}",
				reference_doctype="Shopify Store",
				reference_name=store_name,
			)
			stats["errors"] = len(item_codes)
			return stats

		pack_mode = bool(store.get("use_variant_selling_uom"))
		store_items = get_items_with_shopify_ids(
			store_name, item_codes if pack_mode else None, pack_mode=pack_mode
		)
		if not store_items:
			return stats

		selected_item_codes = set(item_codes)
		pairs = [(item_code, wh) for item_code in selected_item_codes for (_loc, wh) in location_mapping]
		qty_by_pair = _bulk_get_stock_qty(
			pairs,
			include_draft_order_reservations=_include_draft_order_reservations(store),
		)
		timestamp_iso = now_datetime().isoformat()

		with Session.temp(store.shop_domain, api_version, access_token):
			resolved_store_items, skipped_store_items, errored_store_items = _resolve_inventory_item_ids(
				store_name, store_items, logger
			)
			items_to_sync = [
				item for item in resolved_store_items if item.get("item_code") in selected_item_codes
			]
			items_to_sync, skipped_definitions = _filter_inventory_items(
				items_to_sync, location_mapping, qty_by_pair, store_name, method
			)
			stats["skipped"] += skipped_definitions
			skipped_backfill = [
				item for item in skipped_store_items if item.get("item_code") in selected_item_codes
			]
			errored_backfill = [
				item for item in errored_store_items if item.get("item_code") in selected_item_codes
			]
			stats["skipped"] += len(skipped_backfill)
			stats["errors"] += len(errored_backfill)
			for item in errored_backfill:
				create_shopify_log(
					status="Error",
					method=method,
					shopify_store=store_name,
					message=f"Backfill failed for {item.get('item_code')}",
					exception=item.get("_error_reason", ""),
					reference_doctype="Item",
					reference_name=item.get("item_code"),
				)

			target_owners = _build_inventory_target_owner_map(resolved_store_items)
			quantities_by_location, preparation_failures = _prepare_inventory_quantities(
				location_mapping, items_to_sync, qty_by_pair, target_owners
			)
			stats["errors"] += len(preparation_failures)
			failed_item_codes.update(item_code for item_code, _error in preparation_failures)
			_persist_inventory_failures(
				preparation_failures,
				method=method,
				store_name=store_name,
				message_prefix="Inventory preparation conflict",
			)

			recovery = _InventoryBatchRecovery(
				store_name=store_name,
				items=resolved_store_items,
				quantities_by_location=quantities_by_location,
				logger=logger,
			)

			for location_id, qty_entries in quantities_by_location.items():
				if not qty_entries:
					continue

				num_batches = max(1, math.ceil(len(qty_entries) / INVENTORY_BATCH_SIZE))
				for i, chunk in enumerate(_chunked(qty_entries, INVENTORY_BATCH_SIZE), start=1):
					batch_t0 = time.monotonic()
					try:
						result = recovery.execute(
							chunk=chunk,
							store_name=store_name,
							timestamp_iso=timestamp_iso,
							logger=logger,
							api_version=api_version,
						)
					except ShopifyGraphQLError as e:
						stats["errors"] += len(chunk)
						failed_item_codes.update(q["item_code"] for q in chunk)
						for q in chunk:
							create_shopify_log(
								status="Error",
								method=method,
								shopify_store=store_name,
								message=f"Batch failed for {q['item_code']}",
								exception=str(e),
								reference_doctype="Item",
								reference_name=q["item_code"],
								request_data={
									"location_id": location_id,
									"qty": q["qty"],
								},
							)
						continue

					stats["synced"] += len(result.succeeded)
					stats["errors"] += len(result.failed)
					succeeded.update(result.succeeded)
					failed_item_codes.update(item_code for item_code, _error in result.failed)
					_persist_inventory_failures(
						result.failed,
						method=method,
						store_name=store_name,
					)

					batch_elapsed = time.monotonic() - batch_t0
					logger.info(
						"Processed %s batch %s/%s (%s items) in %.2fs for location %s, %s cost pts remaining",
						source,
						i,
						num_batches,
						len(chunk),
						batch_elapsed,
						location_id,
						result.throttle.currently_available,
					)
					_throttle_if_needed(result.throttle, logger)

		_clear_successful_pending_inventory_sync(
			store_name,
			store_items,
			resolved_store_items,
			location_mapping,
			quantities_by_location,
			succeeded,
			failed_item_codes,
			skipped_backfill,
		)

	except Exception as e:
		logger.error(
			"Item inventory sync error for Shopify store: %s, error: %s",
			store_name,
			str(e),
			exc_info=True,
		)
		create_shopify_log(
			status="Error",
			method=method,
			shopify_store=store_name,
			message=f"Item inventory sync error: {e!s}",
			exception=frappe.get_traceback(),
			reference_doctype="Shopify Store",
			reference_name=store_name,
		)
		stats["errors"] += max(len(item_codes), 1)
	finally:
		stats["elapsed"] = int(time.monotonic() - t0)

	return stats


def _get_changed_inventory_item_codes(
	store,
	since,
	until,
	location_mapping: list[tuple[str, str]] | None = None,
) -> list[str]:
	"""Return mapped item codes whose Bin or store mapping changed inside the cursor window."""
	location_mapping = location_mapping or _get_location_mapping(store)
	warehouses = tuple(sorted({warehouse for (_location, warehouse) in location_mapping if warehouse}))
	if not warehouses or not since or not until:
		return []

	params = {
		"store_name": store.name,
		"pack_mode": bool(store.get("use_variant_selling_uom")),
		"warehouses": warehouses,
		"since": since,
		"until": until,
	}
	bin_rows = frappe.db.sql(
		"""
		SELECT DISTINCT iss.parent AS item_code
		FROM `tabItem Shopify Store` iss
		JOIN `tabItem` item ON item.name = iss.parent
		JOIN `tabBin` bin ON bin.item_code = iss.parent
		WHERE iss.shopify_store = %(store_name)s
		  AND iss.enabled = 1
		  AND (%(pack_mode)s OR NULLIF(iss.shopify_variant_id, '') IS NOT NULL)
		  AND item.disabled = 0
		  AND bin.warehouse IN %(warehouses)s
		  AND bin.modified > %(since)s
		  AND bin.modified <= %(until)s
		""",
		params,
		as_dict=True,
	)
	mapping_rows = frappe.db.sql(
		"""
		SELECT DISTINCT iss.parent AS item_code
		FROM `tabItem Shopify Store` iss
		JOIN `tabItem` item ON item.name = iss.parent
		WHERE iss.shopify_store = %(store_name)s
		  AND iss.enabled = 1
		  AND (%(pack_mode)s OR NULLIF(iss.shopify_variant_id, '') IS NOT NULL)
		  AND item.disabled = 0
		  AND iss.last_sync_at IS NOT NULL
		  AND iss.last_sync_at > %(since)s
		  AND iss.last_sync_at <= %(until)s
		""",
		params,
		as_dict=True,
	)
	pending_rows = frappe.db.sql(
		"""
		SELECT DISTINCT iss.parent AS item_code
		FROM `tabItem Shopify Store` iss
		JOIN `tabItem` item ON item.name = iss.parent
		WHERE iss.shopify_store = %(store_name)s
		  AND iss.enabled = 1
		  AND (%(pack_mode)s OR NULLIF(iss.shopify_variant_id, '') IS NOT NULL)
		  AND item.disabled = 0
		  AND iss.inventory_sync_pending = 1
		""",
		params,
		as_dict=True,
	)

	# Bundle parents have no Bin of their own. Recalculate mapped bundles on
	# each scan so component stock and definition changes cannot be missed.
	bundle_rows = frappe.db.sql(
		"""
		SELECT DISTINCT iss.parent AS item_code
		FROM `tabItem Shopify Store` iss
		JOIN `tabItem` item ON item.name = iss.parent
		JOIN `tabProduct Bundle` bundle ON bundle.new_item_code = iss.parent
		WHERE iss.shopify_store = %(store_name)s
		  AND iss.enabled = 1
		  AND (%(pack_mode)s OR NULLIF(iss.shopify_variant_id, '') IS NOT NULL)
		  AND item.disabled = 0
		  AND bundle.disabled = 0
		""",
		params,
		as_dict=True,
	)
	return sorted({row["item_code"] for row in [*bin_rows, *mapping_rows, *pending_rows, *bundle_rows]})


class _InventoryBatchRecovery:
	"""Repair each invalid cached target at most once during a sync run."""

	def __init__(self, *, store_name, items, quantities_by_location, logger):
		self.store_name = store_name
		self.items = items
		self.quantities_by_location = quantities_by_location
		self.logger = logger
		self.checked_ids = set()
		self.blocked_ids = {}

	def _refresh(self, inventory_ids):
		self.checked_ids.update(inventory_ids)
		rows = [item for item in self.items if str(item.get("shopify_inventory_item_id")) in inventory_ids]
		by_variant = {}
		for row in rows:
			by_variant.setdefault(str(row["shopify_variant_id"]), []).append(row)
		lookup = {}
		options = {"include_product": True} if rows and "pack_factor" in rows[0] else {}
		try:
			for variant_ids in _chunked(list(by_variant), NODES_BATCH_SIZE):
				lookup.update(fetch_inventory_item_ids(variant_ids, logger=self.logger, **options))
		except ShopifyGraphQLError as error:
			for inventory_id in inventory_ids:
				self.blocked_ids[inventory_id] = f"Inventory ID refresh failed: {error}"
			return

		replacements = {inventory_id: set() for inventory_id in inventory_ids}
		for row in rows:
			old_id = str(row["shopify_inventory_item_id"])
			info = lookup.get(str(row["shopify_variant_id"]))
			new_id = str(info["inventory_item_id"]) if info and info.get("inventory_item_id") else None
			if not info:
				if _cache_inventory_item_id(row, self.store_name, None, logger=self.logger):
					row["shopify_inventory_item_id"] = None
				self.blocked_ids[old_id] = "Shopify variant no longer exists; review the item mapping"
			elif problem := _pack_product_error(row, info):
				self.blocked_ids[old_id] = problem
			elif not info.get("tracked") or not new_id:
				if _cache_inventory_item_id(row, self.store_name, None, logger=self.logger):
					row["shopify_inventory_item_id"] = None
				self.blocked_ids[old_id] = "Shopify variant has no tracked inventory item"
			elif not _cache_inventory_item_id(row, self.store_name, new_id, logger=self.logger):
				self.blocked_ids[old_id] = "Item mapping changed during inventory ID refresh"
			else:
				row["shopify_inventory_item_id"] = new_id
				replacements[old_id].add(new_id)
				self.checked_ids.add(new_id)

		resolved_ids = {}
		for old_id, replacement_ids in replacements.items():
			if old_id in self.blocked_ids:
				continue
			if len(replacement_ids) != 1:
				self.blocked_ids[old_id] = "Inventory ID refresh did not resolve one safe target"
				continue
			resolved_ids[old_id] = next(iter(replacement_ids))
		for quantities in self.quantities_by_location.values():
			for quantity in quantities:
				old_id = str(quantity["inventory_item_id"])
				if old_id in resolved_ids:
					quantity["inventory_item_id"] = resolved_ids[old_id]

		# Check the whole store snapshot, including rows outside this batch.
		owners = _build_inventory_target_owner_map(self.items)
		for inventory_id, item_codes in owners.items():
			if len(item_codes) > 1:
				self.blocked_ids[inventory_id] = "Refreshed inventory ID belongs to multiple source items"
		for quantities in self.quantities_by_location.values():
			counts = Counter(str(quantity["inventory_item_id"]) for quantity in quantities)
			for inventory_id, count in counts.items():
				if count > 1:
					self.blocked_ids[inventory_id] = (
						"Refreshed inventory ID creates duplicate quantity targets"
					)

	def execute(self, chunk, **kwargs):
		if not self.items or "pack_factor" not in self.items[0]:
			return self._execute(chunk, **kwargs)

		# Stock changes mark the affected links pending in the same transaction as
		# the Bin or reservation. Check their current versions before the mutation.
		# Hold locks only on this batch while Shopify processes it.
		ids = {q["inventory_item_id"] for q in chunk}
		snapshots = [row for row in self.items if row["shopify_inventory_item_id"] in ids]
		rows = self._lock_pack_rows(snapshots) if snapshots else []
		current = {row.name: row for row in rows}
		ready = set()
		for snapshot in snapshots:
			row = current.get(snapshot["item_shopify_store_name"])
			if (
				row
				and row.parent == snapshot["item_code"]
				and row.modified == snapshot["mapping_modified"]
				and all(
					row[k] == snapshot[k]
					for k in (
						"shopify_product_id",
						"shopify_variant_id",
						"shopify_inventory_item_id",
						"selling_uom",
					)
				)
			):
				ready.add(row.shopify_inventory_item_id)

		active = [q for q in chunk if q["inventory_item_id"] in ready]
		stale = [
			(q["item_code"], "Stock or variant mapping changed during sync; recalculate the packs")
			for q in chunk
			if q["inventory_item_id"] not in ready
		]
		try:
			result = self._execute(active, **kwargs) if active else BatchResult()
		except Exception:
			frappe.db.rollback()
			raise
		result.failed.extend(stale)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- release batch locks before the next network call
		return result

	def _lock_pack_rows(self, snapshots):
		query = """
			SELECT name, parent, modified, shopify_product_id, shopify_variant_id,
			       shopify_inventory_item_id, selling_uom
			FROM `tabItem Shopify Store`
			WHERE name IN %(names)s AND shopify_store = %(store)s
			  AND enabled = 1 AND exclude_from_inventory_sync = 0
			  AND parenttype = 'Item' AND parentfield = 'shopify_stores'
			ORDER BY name FOR UPDATE
		"""
		params = {
			"names": tuple(row["item_shopify_store_name"] for row in snapshots),
			"store": self.store_name,
		}
		# Inventory lookup can take several seconds. Start a current transaction before
		# locking; preserve the earlier snapshot in memory to detect intervening writes.
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- start the inventory batch lock phase
		try:
			return frappe.db.sql(query, params, as_dict=True)
		except frappe.QueryDeadlockError:
			# With InnoDB snapshot isolation, a mapping changed by another writer
			# during lock acquisition can raise error 1020. Retry before sending.
			frappe.db.rollback()
			return frappe.db.sql(query, params, as_dict=True)

	def _execute(self, chunk, **kwargs):
		blocked = [
			(q["item_code"], self.blocked_ids[str(q["inventory_item_id"])])
			for q in chunk
			if str(q["inventory_item_id"]) in self.blocked_ids
		]
		active = [q for q in chunk if str(q["inventory_item_id"]) not in self.blocked_ids]
		if not active:
			return BatchResult(failed=blocked)
		result = _execute_batch_with_retry(chunk=active, **kwargs)
		invalid_ids = {
			str(active[index]["inventory_item_id"]) for index in result.invalid_inventory_item_indexes
		}
		if not invalid_ids:
			result.failed.extend(blocked)
			return result
		# Shopify can report only the first invalid target. Check every
		# unacknowledged target before the one repair mutation, so a second
		# stale cache does not block the rest of this batch again.
		refresh_ids = {
			str(active[index]["inventory_item_id"]) for index in result.failed_indexes
		} - self.checked_ids
		for inventory_id in invalid_ids & self.checked_ids:
			self.blocked_ids[inventory_id] = "Inventory item remains invalid after one refresh"
		if refresh_ids:
			self._refresh(refresh_ids)
		# Only retry rows not acknowledged by the first request. A null group
		# with user errors leaves every row unacknowledged, including healthy rows.
		retry_rows = []
		retained_failures = list(blocked)
		for index in sorted(result.failed_indexes):
			quantity = active[index]
			error = self.blocked_ids.get(str(quantity["inventory_item_id"]))
			if error:
				retained_failures.append((quantity["item_code"], error))
			else:
				retry_rows.append(quantity)
		if not retry_rows:
			return BatchResult(succeeded=result.succeeded, failed=retained_failures, throttle=result.throttle)
		try:
			# A changed payload needs a new key; the transport helper owns that key.
			retried = _execute_batch_with_retry(chunk=retry_rows, **kwargs)
		except ShopifyGraphQLError as error:
			retained_failures.extend((q["item_code"], str(error)) for q in retry_rows)
			return BatchResult(succeeded=result.succeeded, failed=retained_failures, throttle=result.throttle)
		for index in retried.invalid_inventory_item_indexes:
			inventory_id = str(retry_rows[index]["inventory_item_id"])
			self.checked_ids.add(inventory_id)
			self.blocked_ids[inventory_id] = "Inventory item remains invalid after one refresh"
		return BatchResult(
			succeeded=result.succeeded + retried.succeeded,
			failed=retained_failures + retried.failed,
			throttle=retried.throttle,
		)


def _execute_batch_with_retry(
	chunk: list[dict],
	store_name: str,
	timestamp_iso: str,
	logger,
	api_version: str | None = None,
) -> BatchResult:
	"""Wrap set_inventory_batch with retry logic.

	- 429: sleep retry_after if provided, else fall back to exponential
	  backoff (2s, 4s). Retry up to 2 times (3 total attempts).
	- Network / transport (http_status is None): exponential backoff (2s, 4s),
	  up to 2 retries.
	- 5xx: exponential backoff (2s, 4s), up to 2 retries.
	- Top-level GraphQL errors (http_status == -1): non-retryable, raise
	  immediately. These are schema/auth failures that won't recover on retry.
	- Other ShopifyGraphQLError (4xx other than 429): re-raise immediately.
	"""
	backoff = [2.0, 4.0]
	last_error: ShopifyGraphQLError | None = None
	idempotency_key = str(uuid.uuid4())
	for attempt in range(3):
		try:
			return set_inventory_batch(
				chunk,
				store_name,
				timestamp_iso,
				logger,
				api_version=api_version,
				idempotency_key=idempotency_key,
			)
		except ShopifyGraphQLError as e:
			last_error = e
			status = e.http_status
			# Top-level GraphQL error (schema/auth): never retry. These are
			# deterministic failures; retrying wastes time and muddies logs
			# with spurious "network error" messages.
			if status == -1:
				raise
			if status == 429:
				if attempt < 2:
					# Fall back to exponential backoff if Shopify did not
					# supply a Retry-After header (the header is optional
					# per HTTP spec and Shopify sometimes omits it).
					sleep_for = e.retry_after if e.retry_after else backoff[attempt]
					logger.warning(
						"Rate limited, sleeping %.1fs (attempt %s)",
						sleep_for,
						attempt + 1,
					)
					time.sleep(sleep_for)
					continue
				raise
			if status is None or (500 <= (status or 0) < 600):
				if attempt < 2:
					logger.warning(
						"GraphQL error (attempt %s), backing off %ss",
						attempt + 1,
						backoff[attempt],
					)
					time.sleep(backoff[attempt])
					continue
				raise
			# Non-retryable error (4xx other than 429)
			raise
	# Defensive; loop either returns or raises
	if last_error:
		raise last_error
	raise ShopifyGraphQLError("Unknown batch failure")


def _bulk_get_stock_qty(
	pairs: list[tuple[str, str]],
	include_draft_order_reservations: bool = False,
) -> dict[tuple[str, str], float | None]:
	"""Return warehouse availability, or None when a non-stock item must be skipped."""
	if not pairs:
		return {}
	item_codes = sorted({item_code for item_code, _warehouse in pairs})
	items = {
		row.name: row
		for row in frappe.get_all(
			"Item", filters={"name": ["in", item_codes]}, fields=["name", "is_stock_item", "disabled"]
		)
	}
	components = {}
	non_stock_codes = [code for code, item in items.items() if not item.is_stock_item and not item.disabled]
	if non_stock_codes:
		rows = frappe.db.sql(
			"""
			SELECT bundle.new_item_code, component.item_code, component.qty, component.uom,
			       item.is_stock_item, item.disabled, item.stock_uom
			FROM `tabProduct Bundle` bundle
			JOIN `tabProduct Bundle Item` component ON component.parent = bundle.name
			LEFT JOIN `tabItem` item ON item.name = component.item_code
			WHERE bundle.disabled = 0 AND bundle.new_item_code IN %(item_codes)s
			""",
			{"item_codes": tuple(non_stock_codes)},
			as_dict=True,
		)
		invalid = set()
		for row in rows:
			qty = flt(row.qty)
			if (
				not row.is_stock_item
				or row.disabled
				or not math.isfinite(qty)
				or qty <= 0
				or (row.uom and row.uom != row.stock_uom)
			):
				invalid.add(row.new_item_code)
				continue
			definition = components.setdefault(row.new_item_code, {})
			definition[row.item_code] = definition.get(row.item_code, Decimal(0)) + Decimal(str(qty))
		for code in invalid:
			components.pop(code, None)

	stock_pairs = set()
	for code, warehouse in pairs:
		item = items.get(code)
		if item and not item.disabled and item.is_stock_item:
			stock_pairs.add((code, warehouse))
		elif code in components:
			stock_pairs.update((component, warehouse) for component in components[code])
	stock = _bulk_get_available_stock_qty(list(stock_pairs), include_draft_order_reservations)
	result = {}
	for code, warehouse in pairs:
		item = items.get(code)
		if item and not item.disabled and item.is_stock_item:
			result[code, warehouse] = stock.get((code, warehouse), 0)
		elif code in components:
			result[code, warehouse] = min(
				math.floor(Decimal(str(stock.get((component, warehouse), 0))) / qty)
				for component, qty in components[code].items()
			)
		else:
			result[code, warehouse] = None
	return result


def _filter_inventory_items(items, location_mapping, qty_by_pair, store_name, method):
	"""Leave undefined non-stock items unchanged in Shopify and report their omission."""
	eligible = []
	skipped = 0
	logged = set()
	for item in items:
		code = item["item_code"]
		if any(
			qty_by_pair.get((code, warehouse), 0) is not None for _location, warehouse in location_mapping
		):
			eligible.append(item)
			continue
		skipped += 1
		if code not in logged:
			create_shopify_log(
				status="Warning",
				method=method,
				shopify_store=store_name,
				message="Stock sync skipped: non-stock item has no valid active Product Bundle with stock components",
				reference_doctype="Item",
				reference_name=code,
			)
			logged.add(code)
	return eligible, skipped


def _bulk_get_available_stock_qty(
	pairs: list[tuple[str, str]],
	include_draft_order_reservations: bool = False,
) -> dict[tuple[str, str], float]:
	"""Read available-for-sale quantity from tabBin for many (item_code, warehouse) pairs.

	Available quantity is calculated as actual_qty minus submitted Sales Order
	reserved_qty. When include_draft_order_reservations is enabled for a store,
	active draft Sales Order stock reservations are also subtracted. Missing
	pairs are absent; callers should default to 0.
	"""
	if not pairs:
		return {}

	# Deduplicate to reduce WHERE clause bloat
	unique_pairs = list({p for p in pairs})
	item_codes = list({p[0] for p in unique_pairs})
	warehouses = list({p[1] for p in unique_pairs})

	if not item_codes or not warehouses:
		return {}

	rows = frappe.db.sql(
		"""
		SELECT item_code, warehouse, actual_qty, reserved_qty
		FROM `tabBin`
		WHERE item_code IN %(item_codes)s
		  AND warehouse IN %(warehouses)s
		""",
		{"item_codes": tuple(item_codes), "warehouses": tuple(warehouses)},
		as_dict=True,
	)

	draft_reserved_qty = (
		_bulk_get_draft_reserved_stock_qty(item_codes, warehouses) if include_draft_order_reservations else {}
	)

	# Use actual_qty - reserved_qty - draft reservations to get the
	# available-for-sale quantity. reserved_qty covers submitted Sales Order
	# commitments pending delivery. Draft Sales Orders are not included there,
	# but Stock Reservation Entries against draft orders represent confirmed
	# Shopify demand that must also be excluded.
	# Future: this could be made configurable per Shopify Store with options
	# such as Actual Qty, Actual minus Reserved, or Projected Qty.
	result: dict[tuple[str, str], float] = {}
	for row in rows:
		key = (row["item_code"], row["warehouse"])
		available = (
			Decimal(str(flt(row["actual_qty"])))
			- Decimal(str(flt(row["reserved_qty"])))
			- Decimal(str(flt(draft_reserved_qty.get(key, 0))))
		)
		result[key] = float(max(available, Decimal(0)))
	return result


def _bulk_get_draft_reserved_stock_qty(
	item_codes: list[str], warehouses: list[str]
) -> dict[tuple[str, str], float]:
	if not item_codes or not warehouses:
		return {}

	rows = frappe.db.sql(
		"""
		SELECT
			sre.item_code,
			sre.warehouse,
			SUM(sre.reserved_qty - sre.delivered_qty) AS reserved_qty
		FROM `tabStock Reservation Entry` sre
		INNER JOIN `tabSales Order` so
			ON so.name = sre.voucher_no
		WHERE sre.docstatus = 1
		  AND sre.voucher_type = 'Sales Order'
		  AND sre.item_code IN %(item_codes)s
		  AND sre.warehouse IN %(warehouses)s
		  AND sre.status NOT IN ('Delivered', 'Cancelled')
		  AND sre.reserved_qty > sre.delivered_qty
		  AND so.docstatus = 0
		GROUP BY sre.item_code, sre.warehouse
		""",
		{"item_codes": tuple(item_codes), "warehouses": tuple(warehouses)},
		as_dict=True,
	)

	return {(row["item_code"], row["warehouse"]): flt(row["reserved_qty"]) for row in rows}


def _resolve_inventory_item_ids(
	store_name: str, items: list[dict], logger
) -> tuple[list[dict], list[dict], list[dict]]:
	"""Ensure every item has shopify_inventory_item_id. Lazy-backfill via GraphQL nodes query.

	Items already with a cached id are kept as-is unless the same item has
	multiple enabled rows for this store. Multi-row item mappings are rechecked
	against Shopify so a stale cached inventory ID cannot leak into the final
	quantity payload. Items are classified into three buckets:

	- resolved: ready to sync (has inventory_item_id and tracking is enabled)
	- skipped: intentionally not synced (variant deleted, tracking disabled, etc.)
	- errored: failed to resolve due to a Shopify API error; these should be
	  reported as errors in the sync summary, not silent skips.

	Returns:
		(resolved_items, skipped_items, errored_items)
	"""
	has_cache: list[dict] = []
	needs_lookup: list[dict] = []
	skipped: list[dict] = []
	errored: list[dict] = []
	item_codes_requiring_recheck = _get_item_codes_requiring_inventory_cache_recheck(items)
	for item in items:
		item_code = str(item.get("item_code") or "")
		if "pack_factor" in item:
			if not item.get("shopify_variant_id"):
				errored.append({**item, "_error_reason": f"Missing Shopify variant ID for Item {item_code}"})
			elif item["mapping_count"] != 1:
				errored.append(
					{
						**item,
						"_error_reason": f"Multiple enabled links for variant {item['shopify_variant_id']}",
					}
				)
			elif not item.get("shopify_product_id"):
				errored.append(
					{**item, "_error_reason": f"Missing product ID for variant {item['shopify_variant_id']}"}
				)
			elif item["exclude_from_inventory_sync"]:
				skipped.append({**item, "_skip_reason": "order_only"})
			elif not valid_pack_factor(item["pack_factor"], item["selling_uom"], item["stock_uom"]):
				errored.append(
					{
						**item,
						"_error_reason": f"Variant {item['shopify_variant_id']} requires a valid selling UOM conversion on Item {item_code}",
					}
				)
			else:
				# A cached ID does not indicate whether Shopify still tracks stock.
				needs_lookup.append(item)
		elif item.get("shopify_inventory_item_id") and item_code not in item_codes_requiring_recheck:
			has_cache.append(item)
		else:
			needs_lookup.append(item)

	if not needs_lookup:
		return has_cache, skipped, errored

	logger.info(
		"Backfilling inventory_item_id for %s items in store %s",
		len(needs_lookup),
		store_name,
	)

	# Map variant_id -> item rows so duplicate mapping rows for the same
	# variant are fetched once, then each child row cache is kept consistent.
	by_variant: dict[str, list[dict]] = {}
	for item in needs_lookup:
		variant_id = str(item.get("shopify_variant_id") or "")
		if variant_id:
			by_variant.setdefault(variant_id, []).append(item)

	variant_ids = list(by_variant.keys())
	resolved: list[dict] = []
	options = {"include_product": True} if "pack_factor" in needs_lookup[0] else {}
	for chunk in _chunked(variant_ids, NODES_BATCH_SIZE):
		updated_pack_cache = False
		try:
			lookup_result = fetch_inventory_item_ids(chunk, logger=logger, **options)
		except ShopifyGraphQLError as e:
			logger.error(
				"Failed to fetch inventory_item_ids for %s variants in store %s: %s",
				len(chunk),
				store_name,
				e,
				exc_info=True,
			)
			# Classify as errors (not skips). These items wanted to be synced
			# but a Shopify API failure prevented it. The sync summary should
			# surface this as an Error, not a silent skip.
			for vid in chunk:
				for item in by_variant.get(vid, []):
					errored.append({**item, "_error_reason": f"lookup_failed: {e}"})
			continue

		for vid in chunk:
			variant_items = by_variant.get(vid) or []
			if not variant_items:
				continue
			info = lookup_result.get(vid)
			if not info:
				# Variant not found in Shopify (likely deleted)
				for item in variant_items:
					logger.info(
						"Variant %s (item %s) missing from Shopify; skipping",
						vid,
						item.get("item_code"),
					)
					skipped.append({**item, "_skip_reason": "variant_not_found"})
				continue
			# A selling-UOM link has exactly one enabled owner per store and variant.
			if problem := _pack_product_error(variant_items[0], info):
				errored.append({**variant_items[0], "_error_reason": problem})
				continue
			tracked = info.get("tracked", False)
			inv_item_id = info.get("inventory_item_id")
			if not tracked:
				for item in variant_items:
					logger.info(
						"Variant %s (item %s) inventory not tracked by Shopify; skipping",
						vid,
						item.get("item_code"),
					)
					skipped.append({**item, "_skip_reason": "not_tracked"})
				continue
			if not inv_item_id:
				for item in variant_items:
					logger.info(
						"Variant %s (item %s) has no inventoryItem; skipping",
						vid,
						item.get("item_code"),
					)
					skipped.append({**item, "_skip_reason": "no_inventory_item"})
				continue

			for item in variant_items:
				# Cache the inventory_item_id back to the DB for next time
				pack_link = "pack_factor" in item
				if not pack_link or item.get("shopify_inventory_item_id") != str(inv_item_id):
					if not _cache_inventory_item_id(item, store_name, str(inv_item_id), logger=logger):
						errored.append({**item, "_error_reason": "Mapping changed during inventory lookup"})
						continue
					updated_pack_cache |= pack_link

				enriched = dict(item)
				enriched["shopify_inventory_item_id"] = str(inv_item_id)
				resolved.append(enriched)
		if updated_pack_cache:
			# Exact mapping versions are checked again in each outgoing pack batch.
			frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit -- release lookup chunk locks before further network I/O

	return has_cache + resolved, skipped, errored


def _pack_product_error(row, info):
	if "pack_factor" not in row or row["shopify_product_id"] == info.get("product_id"):
		return None
	return (
		f"Variant {row['shopify_variant_id']} belongs to Shopify product "
		f"{info.get('product_id') or '(unknown)'}, but its Item mapping specifies {row['shopify_product_id']}"
	)


def _get_item_codes_requiring_inventory_cache_recheck(items: list[dict]) -> set[str]:
	"""Find item codes where multiple mapping rows make cached IDs unsafe to trust."""
	rows_by_item_code: dict[str, int] = {}
	for item in items:
		item_code = str(item.get("item_code") or "")
		if not item_code:
			continue
		rows_by_item_code[item_code] = rows_by_item_code.get(item_code, 0) + 1

	return {item_code for item_code, row_count in rows_by_item_code.items() if row_count > 1}


def _cache_inventory_item_id(item: dict, store_name: str, inventory_item_id: str | None, logger=None) -> bool:
	"""Update only the mapping snapshot used for the Shopify lookup."""
	if not item.get("item_shopify_store_name"):
		return False
	filters = {
		"name": item["item_shopify_store_name"],
		"parent": item["item_code"],
		"parenttype": "Item",
		"parentfield": "shopify_stores",
		"shopify_store": store_name,
		"enabled": 1,
		"shopify_variant_id": item["shopify_variant_id"],
		"shopify_inventory_item_id": item.get("shopify_inventory_item_id"),
		"modified": item["mapping_modified"],
	}
	frappe.db.set_value(
		"Item Shopify Store", filters, "shopify_inventory_item_id", inventory_item_id, update_modified=False
	)
	filters["shopify_inventory_item_id"] = inventory_item_id
	# A consistent read can still match the old mapping under REPEATABLE READ.
	return bool(frappe.db.get_value("Item Shopify Store", filters, "name", for_update=True))


def _persist_inventory_failures(
	failures: list[tuple[str, str]],
	*,
	method: str,
	store_name: str,
	message_prefix: str = "Shopify userError",
) -> None:
	"""Persist per-item inventory failures in the integration log."""
	for item_code, error_message in failures:
		create_shopify_log(
			status="Error",
			method=method,
			shopify_store=store_name,
			message=f"{message_prefix} for {item_code}",
			exception=error_message,
			reference_doctype="Item",
			reference_name=item_code,
		)


def _build_inventory_target_owner_map(items: list[dict]) -> dict[str, set[str]]:
	"""Map each resolved Shopify inventory item to its distinct source items."""
	target_owners: dict[str, set[str]] = {}
	for item in items:
		inventory_item_id = item.get("shopify_inventory_item_id")
		item_code = str(item.get("item_code") or "")
		if not inventory_item_id or not item_code:
			continue
		target_owners.setdefault(str(inventory_item_id), set()).add(item_code)
	return target_owners


def _prepare_inventory_quantities(
	location_mapping: list[tuple[str, str]],
	items: list[dict],
	qty_by_pair: dict[tuple[str, str], float | None],
	target_owners: dict[str, set[str]],
) -> tuple[dict[str, list[dict]], list[tuple[str, str]]]:
	"""Prepare conflict-safe quantities for all configured Shopify locations."""
	logger = get_logger()
	entries_by_target: dict[tuple[str, str], list[dict]] = {}
	dropped_missing_inventory_id = 0
	for item in items:
		inv_item_id = item.get("shopify_inventory_item_id")
		if not inv_item_id:
			dropped_missing_inventory_id += 1
			continue
		inv_item_id = str(inv_item_id)
		item_code = str(item["item_code"])
		for location_id, warehouse in location_mapping:
			target_location_id = str(location_id)
			raw_qty = qty_by_pair.get((item_code, warehouse), 0)
			if raw_qty is None:
				continue
			if "pack_factor" in item:
				qty = int(max(Decimal(str(raw_qty)), 0) // Decimal(str(item["pack_factor"])))
			else:
				qty = max(int(raw_qty), 0)
			entry = {
				"item_code": item_code,
				"inventory_item_id": inv_item_id,
				"location_id": target_location_id,
				"qty": qty,
			}
			entries_by_target.setdefault((inv_item_id, target_location_id), []).append(entry)

	quantities_by_location: dict[str, list[dict]] = {}
	failures: list[tuple[str, str]] = []
	collapsed_duplicates = 0
	reported_owner_conflicts: set[str] = set()
	for (inv_item_id, target_location_id), entries in entries_by_target.items():
		item_codes = {entry["item_code"] for entry in entries}
		owners = sorted(target_owners.get(inv_item_id, set()) | item_codes)
		if len(owners) > 1:
			if inv_item_id not in reported_owner_conflicts:
				error_message = (
					f"Multiple source items target Shopify inventory item {inv_item_id}: {', '.join(owners)}"
				)
				failures.extend((item_code, error_message) for item_code in owners)
				reported_owner_conflicts.add(inv_item_id)
			continue

		entry_signatures = {
			(
				entry["item_code"],
				entry["qty"],
				entry["inventory_item_id"],
				str(entry["location_id"]),
			)
			for entry in entries
		}

		if len(entry_signatures) > 1:
			item_code = owners[0]
			error_message = (
				f"Source item {item_code} has conflicting desired quantities for Shopify inventory item "
				f"{inv_item_id} at location {target_location_id}"
			)
			failures.append((item_code, error_message))
			continue

		quantities_by_location.setdefault(target_location_id, []).append(entries[0])
		collapsed_duplicates += len(entries) - 1

	if dropped_missing_inventory_id:
		logger.debug(
			"_prepare_inventory_quantities: dropped %s item(s) without inventory_item_id",
			dropped_missing_inventory_id,
		)
	if collapsed_duplicates:
		logger.info(
			"Collapsed %s duplicate Shopify inventory mapping or location row(s)",
			collapsed_duplicates,
		)
	if failures:
		logger.warning(
			"Omitted %s item(s) from Shopify inventory payload due to mapping conflicts",
			len(failures),
		)
	return quantities_by_location, failures


def _throttle_if_needed(throttle: ThrottleStatus, logger) -> None:
	"""Sleep if throttle.currently_available < THROTTLE_MIN_AVAILABLE.

	Pause duration math:
	- deficit: how many cost points we are below the safety floor.
	- restore_rate: Shopify returns points per second (typically 50.0).
	- deficit / restore_rate: raw seconds to recover back to the floor.
	- Clamped to [0.5, 10.0] seconds so:
	  * We never busy-loop (min 0.5s).
	  * We never block a worker for a full minute on a single pause
	    (max 10.0s). A long-running sync with repeated throttling still
	    progresses; a stuck bucket surfaces as Shopify 429s instead of
	    a silent stall.
	"""
	if throttle.currently_available >= THROTTLE_MIN_AVAILABLE:
		return
	deficit = THROTTLE_MIN_AVAILABLE - throttle.currently_available
	restore_rate = max(throttle.restore_rate, 1.0)
	pause = max(0.5, min(deficit / restore_rate, 10.0))
	logger.info(
		"Throttling: %s points available (min %s), sleeping %.2fs",
		throttle.currently_available,
		THROTTLE_MIN_AVAILABLE,
		pause,
	)
	time.sleep(pause)


def _chunked(seq, size):
	for i in range(0, len(seq), size):
		yield seq[i : i + size]


def _init_shopify_api_versions(api_version: str) -> None:
	"""Register the selected inventory API version with the installed Shopify SDK."""
	if not ApiVersion.versions:
		ApiVersion.define_known_versions()

	if api_version == "unstable":
		if api_version not in ApiVersion.versions:
			ApiVersion.define_known_versions()
	elif api_version not in ApiVersion.versions:
		ApiVersion.define_version(Release(api_version))


def get_items_with_shopify_ids(
	store_name: str,
	item_codes: list[str] | tuple[str, ...] | set[str] | None = None,
	*,
	pack_mode: bool = False,
) -> list[dict]:
	"""Read the inventory mappings. Strict mode counts variant owners across the store before filtering."""
	codes = tuple(sorted({code for code in item_codes or () if code}))
	if item_codes is not None and not codes:
		return []
	# An unrestricted scan still needs a valid IN operand in each parameterized query.
	params = {"store": store_name, "all_items": item_codes is None, "codes": codes or ("",)}
	if not pack_mode:
		return frappe.db.sql(
			"""
			SELECT iss.name AS item_shopify_store_name, iss.parent AS item_code,
				iss.shopify_product_id, iss.shopify_variant_id, iss.shopify_inventory_item_id,
				iss.shopify_sku, iss.inventory_sync_pending, iss.modified AS mapping_modified
			FROM `tabItem Shopify Store` iss
			JOIN `tabItem` item ON item.name = iss.parent
			WHERE iss.shopify_store = %(store)s AND iss.enabled = 1 AND item.disabled = 0
				AND NULLIF(iss.shopify_variant_id, '') IS NOT NULL
				AND (%(all_items)s OR iss.parent IN %(codes)s)
			""",
			params,
			as_dict=True,
		)

	return frappe.db.sql(
		"""
		SELECT * FROM (
			SELECT iss.name AS item_shopify_store_name, iss.parent AS item_code,
				iss.shopify_product_id, iss.shopify_variant_id, iss.shopify_inventory_item_id,
				iss.shopify_sku, iss.inventory_sync_pending, iss.modified AS mapping_modified,
				iss.selling_uom, item.stock_uom, iss.exclude_from_inventory_sync,
				COUNT(*) OVER (PARTITION BY iss.shopify_variant_id) AS mapping_count,
				(SELECT CASE WHEN COUNT(*) = 1 THEN MIN(u.conversion_factor) END
				 FROM `tabUOM Conversion Detail` u
				 WHERE u.parenttype = 'Item' AND u.parentfield = 'uoms'
				 AND u.parent = iss.parent AND u.uom = iss.selling_uom) AS pack_factor
			FROM `tabItem Shopify Store` iss
			JOIN `tabItem` item ON item.name = iss.parent
			WHERE iss.shopify_store = %(store)s AND iss.enabled = 1 AND item.disabled = 0
				AND iss.parenttype = 'Item' AND iss.parentfield = 'shopify_stores'
		) AS mappings
		WHERE %(all_items)s OR item_code IN %(codes)s
		""",
		params,
		as_dict=True,
	)


def get_stock_qty(
	item_code: str,
	warehouse: str,
	include_draft_order_reservations: bool = False,
) -> float | None:
	"""
	Get available-for-sale warehouse stock, including Product Bundle components.

	Available quantity is actual_qty minus submitted Sales Order reserved_qty.
	When include_draft_order_reservations is enabled for a store, active draft
	Sales Order stock reservations are also subtracted.

	Args:
		item_code: Item code
		warehouse: Warehouse name

	Returns:
		Available quantity, or None for a non-stock item without a valid active bundle.
	"""
	return _bulk_get_stock_qty([(item_code, warehouse)], include_draft_order_reservations)[
		item_code, warehouse
	]


def _get_draft_reserved_stock_qty(item_code: str, warehouse: str) -> float:
	return flt(
		frappe.db.sql(
			"""
			SELECT SUM(sre.reserved_qty - sre.delivered_qty)
			FROM `tabStock Reservation Entry` sre
			INNER JOIN `tabSales Order` so
				ON so.name = sre.voucher_no
			WHERE sre.docstatus = 1
			  AND sre.voucher_type = 'Sales Order'
			  AND sre.item_code = %(item_code)s
			  AND sre.warehouse = %(warehouse)s
			  AND sre.status NOT IN ('Delivered', 'Cancelled')
			  AND sre.reserved_qty > sre.delivered_qty
			  AND so.docstatus = 0
			""",
			{"item_code": item_code, "warehouse": warehouse},
		)[0][0]
	)


def sync_single_item_inventory(item_code: str, store_name: str | None = None):
	"""
	Sync inventory for a single item to one or all stores.

	Can be called manually or from stock entry hooks.

	Args:
		item_code: ERPNext Item code
		store_name: Optional specific store (syncs to all eligible stores if not provided)
	"""
	logger = get_logger()
	item = frappe.get_doc("Item", item_code)

	if item.disabled:
		return

	# Get stores to sync to
	if store_name:
		stores = [frappe.get_doc("Shopify Store", store_name)]
	else:
		store_names = sorted(
			set(
				frappe.get_all(
					"Item Shopify Store",
					filters={"parent": item_code, "enabled": 1, "shopify_variant_id": ["is", "set"]},
					pluck="shopify_store",
				)
			)
		)
		stores = [frappe.get_doc("Shopify Store", name) for name in store_names]

	# Bench config bailout: same kill-switch honoured by the bulk sync path.
	# Without this, stock entries would keep syncing to a "disabled" store.
	skip_stores = frappe.conf.get("nexwave_shopify_disable_graphql_inventory_sync") or []

	for store in stores:
		if store.get("use_variant_selling_uom"):
			sync_items_inventory(store.name, [item_code], source="single_item")
			continue
		if not store.enabled or not store.enable_inventory_sync:
			# Intentionally silent: disabled stores are an expected state,
			# not an error. No log needed.
			continue

		if store.name in skip_stores:
			logger.warning(
				"Single-item inventory sync disabled via bench config for %s (item %s)",
				store.name,
				item_code,
			)
			continue

		if not store.warehouse_mapping:
			logger.info(
				"Skipping single-item sync for %s -> %s (no warehouse mapping)",
				item_code,
				store.name,
			)
			continue

		api_version = _get_inventory_api_version(store.api_version)
		_init_shopify_api_versions(api_version)
		access_token = store.get_password("access_token")
		if not access_token:
			# Token rotation or misconfiguration: loud error, not silent.
			# If this silently drops, ERPNext and Shopify drift indefinitely.
			logger.error(
				"Access token missing for Shopify Store %s; single-item sync for %s cannot proceed",
				store.name,
				item_code,
			)
			create_shopify_log(
				status="Error",
				method="sync_single_item_inventory",
				shopify_store=store.name,
				message=f"Access token missing for {store.name}; cannot sync {item_code}",
				reference_doctype="Item",
				reference_name=item_code,
			)
			continue

		if not any(
			row.shopify_store == store.name and row.shopify_variant_id and cint(row.enabled)
			for row in item.shopify_stores
		):
			# Expected when a specific store was supplied for an unmapped item.
			continue

		location_mapping = _get_location_mapping(store)
		if not location_mapping:
			# Has warehouse_mapping rows but all are incomplete (missing
			# either the Shopify location_id or the ERPNext warehouse).
			# This is a config error worth surfacing.
			logger.warning(
				"Single-item sync skipped for %s -> %s: warehouse_mapping has no valid (location, warehouse) pairs",
				item_code,
				store.name,
			)
			create_shopify_log(
				status="Warning",
				method="sync_single_item_inventory",
				shopify_store=store.name,
				message=f"No valid warehouse mapping for {store.name}; cannot sync {item_code}",
				reference_doctype="Item",
				reference_name=item_code,
			)
			continue

		store_items = get_items_with_shopify_ids(store.name)
		if not store_items:
			continue

		pairs = [(item_code, wh) for (_loc, wh) in location_mapping]
		qty_by_pair = _bulk_get_stock_qty(
			pairs,
			include_draft_order_reservations=_include_draft_order_reservations(store),
		)

		timestamp_iso = now_datetime().isoformat()
		succeeded = Counter()
		failed_item_codes = set()

		try:
			with Session.temp(store.shop_domain, api_version, access_token):
				resolved_store_items, skipped_store_items, errored_store_items = _resolve_inventory_item_ids(
					store.name, store_items, logger
				)
				items_payload = [
					store_item
					for store_item in resolved_store_items
					if store_item.get("item_code") == item_code
				]
				items_payload, _skipped_definitions = _filter_inventory_items(
					items_payload, location_mapping, qty_by_pair, store.name, "sync_single_item_inventory"
				)
				skipped = [
					store_item
					for store_item in skipped_store_items
					if store_item.get("item_code") == item_code
				]
				errored = [
					store_item
					for store_item in errored_store_items
					if store_item.get("item_code") == item_code
				]
				for errored_item in errored:
					create_shopify_log(
						status="Error",
						method="sync_single_item_inventory",
						shopify_store=store.name,
						message=f"Backfill failed for {item_code}",
						exception=errored_item.get("_error_reason", ""),
						reference_doctype="Item",
						reference_name=item_code,
					)

				if not items_payload:
					reasons = [s.get("_skip_reason") for s in skipped] + [
						e.get("_error_reason") for e in errored
					]
					logger.info(
						"Single-item sync skipped for %s -> %s (reasons=%s)",
						item_code,
						store.name,
						reasons,
					)
					continue

				target_owners = _build_inventory_target_owner_map(resolved_store_items)
				quantities_by_location, preparation_failures = _prepare_inventory_quantities(
					location_mapping, items_payload, qty_by_pair, target_owners
				)
				failed_item_codes.update(item_code for item_code, _error in preparation_failures)
				_persist_inventory_failures(
					preparation_failures,
					method="sync_single_item_inventory",
					store_name=store.name,
					message_prefix="Inventory preparation conflict",
				)

				recovery = _InventoryBatchRecovery(
					store_name=store.name,
					items=resolved_store_items,
					quantities_by_location=quantities_by_location,
					logger=logger,
				)

				for location_id, qty_entries in quantities_by_location.items():
					if not qty_entries:
						continue
					try:
						result = recovery.execute(
							chunk=qty_entries,
							store_name=store.name,
							timestamp_iso=timestamp_iso,
							logger=logger,
							api_version=api_version,
						)
					except ShopifyGraphQLError as e:
						failed_item_codes.update(q["item_code"] for q in qty_entries)
						logger.error(
							"Single-item sync failed for %s -> %s at location %s: %s",
							item_code,
							store.name,
							location_id,
							e,
							exc_info=True,
						)
						create_shopify_log(
							status="Error",
							method="sync_single_item_inventory",
							shopify_store=store.name,
							message=f"Single-item sync failed for {item_code}",
							exception=str(e),
							reference_doctype="Item",
							reference_name=item_code,
						)
						continue

					_persist_inventory_failures(
						result.failed,
						method="sync_single_item_inventory",
						store_name=store.name,
					)
					succeeded.update(result.succeeded)
					failed_item_codes.update(item_code for item_code, _error in result.failed)
					_throttle_if_needed(result.throttle, logger)

			_clear_successful_pending_inventory_sync(
				store.name,
				store_items,
				resolved_store_items,
				location_mapping,
				quantities_by_location,
				succeeded,
				failed_item_codes,
			)

		except Exception as e:
			logger.error(
				"Single-item sync error for %s -> %s: %s",
				item_code,
				store.name,
				str(e),
				exc_info=True,
			)
			frappe.log_error(
				title=f"Shopify Inventory Sync Error - {store.name}",
				message=f"Failed to sync inventory for {item_code}: {e!s}",
			)


def manual_inventory_sync(store_name: str):
	"""
	Manual trigger to sync all inventory for a store.

	Called from "Sync Inventory" button on Shopify Store.

	Args:
		store_name: Shopify Store name
	"""
	logger = get_logger()
	logger.info("Manual inventory sync for Shopify store: %s", store_name)
	store: ShopifyStore = frappe.get_doc("Shopify Store", store_name)

	if not store.enabled:
		logger.error("Shopify store: %s is not enabled", store_name)
		frappe.throw(_("Store is not enabled"))

	if not store.enable_inventory_sync:
		logger.error("Inventory sync is not enabled for Shopify store: %s", store_name)
		frappe.throw(_("Inventory sync is not enabled for this store"))

	if not store.warehouse_mapping:
		logger.error("No warehouse mappings configured for Shopify store: %s", store_name)
		frappe.throw(_("No warehouse mappings configured"))

	# Enqueue sync job with force=True so manual triggers bypass the
	# per-store sync frequency guard. Without this, clicking "Sync Inventory"
	# shortly after a successful run would silently no-op.
	frappe.enqueue(
		"nexwave_shopify_connector.nexwave_shopify.inventory.sync_store_inventory",
		queue="long",
		timeout=10800,
		job_id=f"inventory_sync_{store_name}",
		deduplicate=True,
		store_name=store_name,
		force=True,
	)

	frappe.msgprint(_("Inventory sync has been queued for {0}").format(store_name), indicator="green")
	logger.info("Successfully queued inventory sync for Shopify store: %s", store_name)
