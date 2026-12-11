"""Pull Stock Entry changes from ERPNext and push them to Tally.

The ERPNext site is remote and this agent runs behind NAT, so the site cannot
call us. This module polls the site's cursor feed instead: ask for documents
changed since the last cursor, deliver each one, acknowledge, repeat.

Run it beside the bridge:

    python -m express_tally.bridge.auto_push --interval 15
"""

import argparse
import json
import logging
import time
from collections import defaultdict
from decimal import Decimal

from .clients import BridgeRequestError, FrappeClient, TallyClient
from .collection_gateway import build_collection_export, nested_records, scalar
from .common import CUSTOMER_CODE_MARKER, ITEM_CODE_MARKER, WAREHOUSE_CODE_MARKER, stable_digest
from .config import BridgeConfig
from .normalization import master_name
from .voucher_readback import (
	VOUCHER_FIELDS, is_cancelled, read_collection, read_voucher, read_vouchers, tally_xml_date, verify_stock_journal,
)
from .xml_gateway import build_stock_journal_import, current_company_request

LOGGER = logging.getLogger("erpnext_tally_bridge.auto_push")

PUSH_DOCTYPE = "Stock Entry"
PENDING_PATH = "/api/method/express_tally.integrations.auto_push.get_changed_documents"
DOCUMENT_PATH = "/api/method/express_tally.integrations.auto_push.get_document"
ACK_PATH = "/api/method/express_tally.integrations.auto_push.acknowledge"


def stock_master_index(tally, company, object_type, tag, erp_doctype):
	fields = ("Name", "BaseUnits", "Description", "LanguageName.*")
	marker = {"Warehouse": WAREHOUSE_CODE_MARKER, "Customer": CUSTOMER_CODE_MARKER}.get(erp_doctype)
	if marker:
		fields += ("Narration",)
	request = build_collection_export(
		company, "ETStockPush" + tag, object_type, fields,
	)
	index = defaultdict(set)
	prefix = f"ERPNext:{erp_doctype}:".casefold()
	for record in read_collection(tally, request, tag):
		master = master_name(record), scalar(record, "baseunits")
		for group in nested_records(record, "Name.LIST"):
			names = group.get("name", [])
			for name in [names] if isinstance(names, str) else names:
				if isinstance(name, str) and name.casefold().startswith(prefix):
					index[name[len(prefix):].casefold()].add(master)
		if erp_doctype == "Item":
			# Keep the ERP item code searchable by the connector without exposing a technical alias.
			_, separator, code = scalar(record, "description").rpartition(ITEM_CODE_MARKER)
			if separator and code:
				index[code.casefold()].add(master)
		if marker:
			_, separator, code = scalar(record, "narration").rpartition(marker)
			if separator and code.strip():
				index[code.strip().casefold()].add(master)
	return index


def map_stock_entry_masters(document, items, godowns):
	def resolve(index, code, label):
		matches = index.get(str(code or "").casefold(), ())
		if len(matches) != 1:
			raise BridgeRequestError(f"Expected one Tally {label} for ERPNext {code!r}, found {len(matches)}")
		return next(iter(matches))

	rows = []
	for row in document["items"]:
		name, unit = resolve(items, row.get("item_code"), "stock item")
		if not unit or not row.get("uom"):
			raise BridgeRequestError(f"Stock Entry {document['name']} has a row without a stock unit")
		mapped = {**row, "item_name": name, "uom": unit}
		for key in ("source_warehouse", "target_warehouse"):
			if row.get(key):
				mapped[key], _ = resolve(godowns, row[key], "godown")
		rows.append(mapped)
	return {**document, "items": rows}


def stock_entry_document(document):
	"""Translate an ERPNext Stock Entry into a Tally Stock Journal."""
	rows = []
	for row in document.get("items") or []:
		source = row.get("source_warehouse") or ""
		target = row.get("target_warehouse") or ""
		rows.append(
			{
				"item": row.get("item_name") or row.get("item_code"),
				"quantity": row.get("qty") or 0,
				"rate": row.get("rate") or 0,
				"amount": row.get("amount") or 0,
				"uom": row.get("uom") or "",
				"source_godown": source,
				"target_godown": target,
			}
		)
	return {
		"name": document["name"],
		"source_doctype": document["doctype"],
		"source_name": document["name"],
		"voucher_type": "Stock Journal",
		"operation": "Create",
		"transaction_date": document["posting_date"],
		"narration": f"ERPNext {document['doctype']} {document['name']}",
		"items": rows,
	}


def deliver_stock_entry(config, tally, document):
	payload = stock_entry_document(document)
	movements = (
		("source_godown", "InventoryEntriesOut.LIST"),
		("target_godown", "InventoryEntriesIn.LIST"),
	)
	legs = {tag: [] for _, tag in movements}
	for row in payload["items"]:
		quantity = Decimal(str(row["quantity"]))
		if not quantity.is_finite() or quantity <= 0 or not row["item"] or not row["uom"]:
			raise BridgeRequestError(f"{document['name']} has a stock row without a valid item, quantity or unit")
		if not row["source_godown"] and not row["target_godown"]:
			raise BridgeRequestError(f"{document['name']} has a stock row without a warehouse")
		for field, tag in movements:
			if row[field]:
				legs[tag].append({
					"item_code": row["item"], "stock_qty": quantity, "stock_uom": row["uom"],
					"warehouse": row[field],
				})
	if not any(legs.values()):
		raise BridgeRequestError(f"{document['name']} has no stock movements")
	marker = f"[ExpressTallyVersion:{stable_digest(payload)}]"
	payload["narration"] += f"\n{marker}"
	date = tally_xml_date(payload["transaction_date"])
	reference = payload["source_name"]

	def read_saved():
		rows = read_vouchers(
			tally, config.tally_company,
			["$VoucherTypeName = \"Stock Journal\"", "$Date = ##SVFromDate", f"$Reference = {json.dumps(reference)}"],
			date, fields=(*VOUCHER_FIELDS, "Reference"),
		)
		active = [row for row in rows if not is_cancelled(row)]
		if len(active) > 1 or (active and scalar(active[0], "reference") != reference):
			raise BridgeRequestError(f"Tally Stock Journal reference {reference} is ambiguous")
		return active[0] if active else None

	existing = read_saved()
	if existing:
		return verify_stock_journal(existing, payload, marker, legs)
	result = tally.import_xml(
		build_stock_journal_import(payload, config.tally_company, config.target_id),
		require_change=True,
		allow_ignored=True,
	)
	if not result.success:
		raise BridgeRequestError(result.message or "Tally rejected the Stock Journal")
	saved = read_voucher(tally, config.tally_company, result.last_voucher_id) if result.last_voucher_id else read_saved()
	return verify_stock_journal(saved, payload, marker, legs)


def run_once(config, frappe, tally, limit=20):
	"""Acknowledge only the contiguous group of verified Stock Entries."""
	if tally.get_current_company(current_company_request()) != config.tally_company:
		raise BridgeRequestError(f"Load the configured Tally company '{config.tally_company}' first")
	scope = {"doctype": PUSH_DOCTYPE, "company": config.erpnext_company, "target_id": config.target_id}
	pending = frappe.request("GET", PENDING_PATH, {**scope, "limit": limit}) or []
	delivered = 0
	failed = []
	cursor = ""
	masters = None
	for entry in pending:
		try:
			document = frappe.request("GET", DOCUMENT_PATH, {**scope, "name": entry["name"]})
			if document["modified"] != entry["modified"] or document["company"] != config.erpnext_company:
				raise BridgeRequestError("Stock Entry changed after it was selected for delivery")
			if document.get("items"):
				if masters is None:
					masters = (
						stock_master_index(tally, config.tally_company, "Stock Item", "STOCKITEM", "Item"),
						stock_master_index(tally, config.tally_company, "Godown", "GODOWN", "Warehouse"),
					)
				document = map_stock_entry_masters(document, *masters)
			deliver_stock_entry(config, tally, document)
		except Exception as exc:
			failed.append(f"{entry['name']}: {exc}")
			LOGGER.warning("Push failed for Stock Entry %s: %s", entry["name"], exc)
			break
		delivered += 1
		cursor = json.dumps([str(entry["modified"]), entry["name"]])
	if cursor:
		frappe.request("POST", ACK_PATH, {**scope, "cursor": cursor})
	return {PUSH_DOCTYPE: {"delivered": delivered, "failed": failed}}


def main():
	parser = argparse.ArgumentParser(description="Push ERPNext documents to Tally")
	parser.add_argument("--interval", type=int, default=15)
	parser.add_argument("--limit", type=int, default=20)
	parser.add_argument("--config", default="")
	args = parser.parse_args()

	config = BridgeConfig.load(args.config or "tally-bridge.json", validate=False)
	config.validate(require_flows=False)
	frappe = FrappeClient(
		config.frappe_url,
		config.api_key,
		config.api_secret,
		timeout=config.request_timeout_seconds,
		ca_bundle=config.ca_bundle or None,
		verify_tls=config.verify_tls,
	)
	tally = TallyClient(url=config.tally_url, timeout=config.request_timeout_seconds)

	LOGGER.info("Auto push started: interval=%ss limit=%s", args.interval, args.limit)
	while True:
		try:
			summary = run_once(config, frappe, tally, limit=args.limit)
			LOGGER.info("Auto push tick: %s", summary)
		except Exception as exc:
			LOGGER.warning("Auto push tick failed: %s", exc)
		time.sleep(args.interval)


if __name__ == "__main__":
	main()
