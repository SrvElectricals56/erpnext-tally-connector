"""Send new Tally-origin Sales stock movements to ERPNext as Delivery Notes."""

import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal

from .clients import BridgeRequestError
from .collection_gateway import nested_records, scalar
from .common import stable_digest, to_money
from .normalization import normalize_voucher
from .voucher_readback import _inventory_entries, _quantity, is_cancelled, read_voucher, read_vouchers, tally_xml_date


SOURCE_FIELD = "custom_tally_sales_voucher_key"
PURCHASE_SOURCE_FIELD = "custom_tally_purchase_voucher_key"
LOG = logging.getLogger(__name__)
SOURCE_FIELDS = ("PartyLedgerName", "PersistedView")


def erp_origin(voucher):
	reference = scalar(voucher, "reference").strip().casefold()
	narration = scalar(voucher, "narration").strip().casefold()
	return reference.startswith(("dn-", "mat-ste-", "pr-", "pinv-", "erpnext", "erp-")) or narration.startswith(
		("delivery note ", "purchase receipt ", "purchase invoice ", "stock entry ",
			"erpnext ", "[expresstallyorigin:", "durga 2 staging pilot")
	)


def reverse_index(index):
	reversed_index = defaultdict(set)
	for code, matches in index.items():
		if len(matches) == 1:
			name, unit = next(iter(matches))
			reversed_index[name.casefold(), unit.casefold()].add(code)
	return reversed_index


def unique_code(index, name, unit=""):
	codes = index.get((name.casefold(), unit.casefold()), ())
	if len(codes) != 1:
		raise BridgeRequestError(f"Expected one ERPNext mapping for {name}, found {len(codes)}")
	return next(iter(codes))


def delivery_payload(sync, voucher, today):
	"""Return a stock-only ERPNext delivery for an original, posted Tally sale."""
	return stock_payload(sync, voucher, today, purchase=False)


def reverse_source_key(sync, voucher):
	guid = scalar(voucher, "guid")
	if not re.fullmatch(r"[a-f0-9-]{32,80}", guid, re.I):
		raise BridgeRequestError("Tally voucher has no stable GUID")
	return stable_digest([sync.settings.company_number, guid.casefold()])


def stock_payload(sync, voucher, today, *, purchase):
	if erp_origin(voucher) or is_cancelled(voucher) or scalar(voucher, "isoptional").casefold() in {"yes", "true", "1"}:
		return None
	kind = "Purchase" if purchase else "Sales"
	if scalar(voucher, "vouchertypename") != kind:
		return None
	date = tally_xml_date(scalar(voucher, "date"))
	if not date:
		raise BridgeRequestError(f"Tally {kind} voucher has an invalid date")
	date = datetime.strptime(date, "%Y%m%d").date().isoformat()
	if date > today:
		return None
	guid = scalar(voucher, "guid")
	if not re.fullmatch(r"[a-f0-9-]{32,80}", guid, re.I):
		raise BridgeRequestError(f"Tally {kind} voucher has no stable GUID")
	party = scalar(voucher, "partyledgername")
	party_type = "Supplier" if purchase else "Customer"
	party_name = ""
	clearing = getattr(sync.settings, "godown_in_party_ledger", None)
	if purchase and not party and clearing:
		clearing_rows = [
			line for line in normalize_voucher(voucher)["ledger_entries"]
			if line["ledger"] == clearing and Decimal(str(line["amount"])) > 0
		]
		if len(clearing_rows) == 1:
			party = clearing
	if not (purchase and party == clearing):
		index = sync.suppliers if purchase else sync.customers
		party_key = unique_code(reverse_index(index), party)
		partner, = sync.rows(party_type, ["name", "disabled"], {"name": party_key}, limit_page_length=2)
		if partner["disabled"]:
			raise BridgeRequestError(f"Tally {kind} party {party} is disabled in ERPNext")
		party_name = partner["name"]
	item_links = reverse_index(sync.items)
	godown_links = reverse_index(sync.godowns)
	if sync.erp_company["default_currency"] != "INR":
		raise BridgeRequestError(f"Reverse {kind} currently requires an INR ERPNext company")
	items = []
	for entry in _inventory_entries(voucher):
		name = scalar(entry, "stockitemname")
		if scalar(entry, "isdeemedpositive") != ("Yes" if purchase else "No"):
			raise BridgeRequestError(f"Tally {kind} includes an unexpected stock direction")
		quantity = _quantity(scalar(entry, "actualqty"))
		if not quantity or not quantity[0]:
			raise BridgeRequestError(f"{name} has no actual Tally stock quantity")
		qty, unit = quantity
		code = unique_code(item_links, name, unit)
		source, = sync.rows("Item", ["name", "stock_uom", "is_stock_item", "disabled"],
			{"name": code}, limit_page_length=2)
		if not source["is_stock_item"] or source["disabled"] or source["stock_uom"].casefold() != unit:
			raise BridgeRequestError(f"{name} is not an active ERPNext stock item in the Tally unit")
		batches = nested_records(entry, "BatchAllocations.LIST") or [entry]
		allocated = Decimal(0)
		for batch in batches:
			batch_quantity = _quantity(scalar(batch, "actualqty"))
			if not batch_quantity or batch_quantity[1] != unit or not batch_quantity[0]:
				raise BridgeRequestError(f"{name} has an invalid Tally godown allocation")
			if scalar(batch, "batchname").casefold() not in {"", "primary batch"}:
				raise BridgeRequestError(f"{name} needs ERPNext batch or serial-number mapping")
			godown = scalar(batch, "godownname") or scalar(entry, "godownname")
			warehouse_key = unique_code(godown_links, godown)
			warehouse, = sync.rows("Warehouse", ["name"], {
				"name": warehouse_key, "company": sync.settings.erp_company, "is_group": 0, "disabled": 0,
			}, limit_page_length=2)
			batch_qty = abs(batch_quantity[0])
			amount = scalar(batch, "amount") or (scalar(entry, "amount") if len(batches) == 1 else "")
			value = to_money(amount.replace(",", "")) * (-1 if purchase else 1)
			if value < 0 or (len(batches) > 1 and not scalar(batch, "amount")):
				raise BridgeRequestError(f"{name} has an ambiguous Tally stock-line value")
			allocated += batch_qty
			leg = {"item_code": source["name"], "qty": str(batch_qty), "uom": source["stock_uom"], "conversion_factor": 1}
			if purchase:
				leg.update(t_warehouse=warehouse["name"], basic_rate=str(value / batch_qty),
					allow_zero_valuation_rate=int(value == 0))
			else:
				leg.update(warehouse=warehouse["name"], rate=str(value / batch_qty))
				if value == 0:
					# ERPNext fills a bare zero rate from its selling price list.
					leg["discount_percentage"] = 100
			items.append(leg)
		if allocated != abs(qty):
			raise BridgeRequestError(f"{name} godown quantities do not equal the Tally stock line")
	if not items:
		raise BridgeRequestError(f"Tally {kind} voucher has no inventory movements")
	key = reverse_source_key(sync, voucher)
	if purchase:
		payload = {"doctype": "Stock Entry", "stock_entry_type": "Godown In", "purpose": "Material Receipt",
			"company": sync.settings.erp_company, "posting_date": date, "set_posting_time": 1,
			PURCHASE_SOURCE_FIELD: key, "items": items}
		if party_name:
			payload["supplier"] = party_name
		return payload
	return {"doctype": "Delivery Note", "company": sync.settings.erp_company, "customer": party_name,
		"posting_date": date, "set_posting_time": 1, "currency": "INR", "conversion_rate": 1,
		"ignore_pricing_rule": 1, SOURCE_FIELD: key, "items": items}


def verify_delivery(sync, document, payload):
	purchase = payload["doctype"] == "Stock Entry"
	warehouse = "t_warehouse" if purchase else "warehouse"
	quantity = "transfer_qty" if purchase else "stock_qty"
	sign = 1 if purchase else -1
	field = PURCHASE_SOURCE_FIELD if purchase else SOURCE_FIELD
	expected = Counter()
	actual = Counter()
	for row in payload["items"]:
		expected[row["item_code"], row[warehouse]] += sign * Decimal(row["qty"])
	keys = ("company", "posting_date", field, "stock_entry_type", "purpose") if purchase else (
		"company", "customer", "posting_date", field,
	)
	if any(document.get(key) != payload[key] for key in keys):
		raise BridgeRequestError("ERPNext stock document identity differs from the Tally source")
	if purchase and (document.get("supplier") or "") != payload.get("supplier", ""):
		raise BridgeRequestError("ERPNext Stock Entry supplier differs from the Tally source")
	for row in document["items"]:
		actual[row["item_code"], row[warehouse]] += sign * Decimal(str(row[quantity]))
	if actual != expected:
		raise BridgeRequestError("ERPNext quantities or warehouses differ from the Tally source")
	if document["docstatus"] == 1:
		ledger = Counter()
		for row in sync.rows("Stock Ledger Entry", ["item_code", "warehouse", "actual_qty"], {
			"company": document["company"], "voucher_type": payload["doctype"], "voucher_no": document["name"],
			"is_cancelled": 0,
		}, limit_page_length=1000):
			ledger[row["item_code"], row["warehouse"]] += Decimal(str(row["actual_qty"]))
		if ledger != expected:
			raise BridgeRequestError("ERPNext Stock Ledger movements differ from the Tally source")


def verify_zero_delivery_amounts(document, payload):
	if payload["doctype"] != "Delivery Note":
		return
	zero_lines = Counter(
		(row["item_code"], row["warehouse"], Decimal(row["qty"]))
		for row in payload["items"] if Decimal(row["rate"]) == 0
	)
	if not zero_lines:
		return
	saved_zero_lines = Counter(
		(row["item_code"], row["warehouse"], Decimal(str(row["qty"])))
		for row in document["items"] if to_money(row.get("amount")) == 0 and to_money(row.get("rate")) == 0
	)
	if zero_lines - saved_zero_lines or (
		sum(zero_lines.values()) == len(payload["items"]) and to_money(document.get("base_grand_total")) != 0
	):
		raise BridgeRequestError("ERPNext applied a price to a zero-value Tally Sales line")


def linked_reverse_document(sync, doctype, field, key):
	hits = sync.rows(doctype, ["name"], {field: key}, limit_page_length=2)
	if len(hits) > 1:
		raise BridgeRequestError("Tally voucher links to multiple ERPNext documents")
	if not hits:
		return None
	document = sync.document(doctype, hits[0]["name"])
	if document.get(field) != key or document.get("company") != sync.settings.erp_company:
		raise BridgeRequestError("ERPNext reverse document does not belong to this Tally voucher and company")
	if doctype == "Stock Entry" and (
		document.get("stock_entry_type") != "Godown In" or document.get("purpose") != "Material Receipt"
	):
		raise BridgeRequestError("The linked ERPNext Stock Entry is not a Godown In receipt")
	return document


def post_delivery(sync, payload):
	doctype = payload["doctype"]
	field = PURCHASE_SOURCE_FIELD if doctype == "Stock Entry" else SOURCE_FIELD
	hits = sync.rows(doctype, ["name"], {field: payload[field]}, limit_page_length=2)
	if hits:
		identity, = hits
		document = sync.document(doctype, identity["name"])
	else:
		document = sync.erp.request("POST", "/api/resource/" + doctype.replace(" ", "%20"), payload)["data"]
	verify_delivery(sync, document, payload)
	if document["docstatus"] == 0:
		verify_zero_delivery_amounts(document, payload)
		sync.erp.request("POST", "/api/method/frappe.client.submit", {"doc": json.dumps(document)})
		document = sync.document(doctype, document["name"])
		verify_delivery(sync, document, payload)
		verify_zero_delivery_amounts(document, payload)
	if document["docstatus"] != 1:
		raise BridgeRequestError(f"Reverse-sync {doctype} is not submitted")
	return document["name"]


def cancel_linked_erp_document(sync, row, document, fields):
	if document["docstatus"] == 2:
		return
	if document["docstatus"] == 0:
		# The stopped Tally posting has no ERP stock effect. Preserve the draft record.
		return
	master = scalar(row, "masterid")
	current = read_voucher(sync.tally, sync.company, master, fields=fields)
	if not current or not is_cancelled(current) or scalar(current, "guid") != scalar(row, "guid"):
		raise BridgeRequestError(f"Tally voucher {master} changed before ERPNext cancellation")
	doctype, name = document["doctype"], document["name"]
	sync.erp.request("POST", "/api/method/frappe.client.cancel", {"doctype": doctype, "name": name})
	saved = sync.document(doctype, name)
	field = PURCHASE_SOURCE_FIELD if doctype == "Stock Entry" else SOURCE_FIELD
	if saved["docstatus"] != 2 or saved.get(field) != document[field] or saved["company"] != document["company"]:
		raise BridgeRequestError(f"ERPNext did not confirm cancellation of {name}")
	LOG.info("Cancelled ERPNext %s %s for Tally %s master %s", doctype, name, scalar(row, "vouchertypename"), master)


def cancel_tally_source_for_erp(sync, document, fields, row=None):
	from .forward_cancellations import cancel_exact_voucher

	purchase = document["doctype"] == "Stock Entry"
	field = PURCHASE_SOURCE_FIELD if purchase else SOURCE_FIELD
	kind = "Purchase" if purchase else "Sales"
	cutover = getattr(sync.settings, "reverse_purchase_after_master_id" if purchase else "reverse_after_master_id", None)
	key = document.get(field)
	if not key or document["docstatus"] != 2 or document["company"] != sync.settings.erp_company or cutover is None:
		raise BridgeRequestError("Cancelled ERPNext document has no verified reverse voucher scope")
	if row is None:
		rows = read_vouchers(sync.tally, sync.company,
			[f'$VoucherTypeName = "{kind}"', f"$MasterID > {cutover}"], fields=fields)
		matches = [voucher for voucher in rows if scalar(voucher, "guid") and reverse_source_key(sync, voucher) == key]
		if len(matches) != 1:
			raise BridgeRequestError("Could not identify one original Tally voucher for the cancelled ERPNext document")
		row = matches[0]
	if (scalar(row, "vouchertypename") != kind or int(scalar(row, "masterid")) <= cutover
		or reverse_source_key(sync, row) != key or erp_origin(row)):
		raise BridgeRequestError("The original Tally voucher does not match the cancelled ERPNext document")
	if not is_cancelled(row):
		master = cancel_exact_voucher(sync, row, document, fields)
		LOG.info("Cancelled original Tally %s master %s for ERPNext %s %s", kind, master,
			document["doctype"], document["name"])


def reverse_tick(sync, today, after_master_id, *, preview, fields, reference=None, purchase=False):
	"""Publish verified new Sales vouchers while leaving ERPNext-origin records alone."""
	sync.check_target()
	kind = "Purchase" if purchase else "Sales"
	doctype = "Stock Entry" if purchase else "Delivery Note"
	field = PURCHASE_SOURCE_FIELD if purchase else SOURCE_FIELD
	filters = [f'$VoucherTypeName = "{kind}"', f"$MasterID > {after_master_id}"]
	if reference:
		filters.append(f"$Reference = {json.dumps(reference)}")
	fields = (*fields, *SOURCE_FIELDS)
	rows = read_vouchers(sync.tally, sync.company, filters, fields=fields)
	native = [row for row in rows if not erp_origin(row)]
	candidates = [row for row in native if not is_cancelled(row)
		and scalar(row, "isoptional").casefold() not in {"yes", "true", "1"}]
	cancelled = [row for row in native if is_cancelled(row)]
	if not candidates and (preview or not cancelled):
		if preview:
			LOG.info("Reverse preview: no new Tally-origin %s vouchers after master %s", kind, after_master_id)
		return []
	if not preview:
		fields_found = sync.rows("Custom Field", ["fieldtype", "unique", "no_copy"], {
			"dt": doctype, "fieldname": field,
		}, limit_page_length=2)
		if fields_found != [{"fieldtype": "Data", "unique": 1, "no_copy": 1}]:
			raise BridgeRequestError(f"ERPNext needs a unique, no-copy Tally {kind} key on {doctype}")
		# Finish old stock reversals before accepting newly issued vouchers of this type.
		for row in cancelled:
			if not scalar(row, "guid"):
				continue
			linked = linked_reverse_document(sync, doctype, field, reverse_source_key(sync, row))
			if linked:
				cancel_linked_erp_document(sync, row, linked, fields)
	if not candidates:
		return []
	sync.setup_masters()
	results = []
	for row in sorted(candidates, key=lambda row: int(scalar(row, "masterid"))):
		source = scalar(row, "masterid")
		try:
			if not preview:
				linked = linked_reverse_document(sync, doctype, field, reverse_source_key(sync, row))
				if linked and linked["docstatus"] == 2:
					cancel_tally_source_for_erp(sync, linked, fields, row=row)
					continue
			payload = stock_payload(sync, row, today, purchase=purchase)
			if not payload:
				continue
			if preview:
				LOG.info("Reverse preview: Tally %s %s maps to %d %s lines", kind, source, len(payload["items"]), doctype)
				results.append((source, None))
				continue
			sync.check_target()
			if read_voucher(sync.tally, sync.company, source, fields=fields) != row:
				raise BridgeRequestError(f"Tally {kind} changed during reverse validation")
			target = post_delivery(sync, payload)
			LOG.info("Verified reverse sync: Tally %s %s to ERPNext %s", kind, source, target)
			results.append((source, target))
		except (BridgeRequestError, ArithmeticError, KeyError, ValueError) as exc:
			LOG.warning("Reverse sync pending for Tally %s %s: %s", kind, source, exc)
	return results
