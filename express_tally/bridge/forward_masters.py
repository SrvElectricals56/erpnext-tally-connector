"""Create unambiguous missing item, customer, and warehouse masters in Tally."""

import logging
import re
import xml.etree.ElementTree as ET

from .clients import BridgeRequestError
from .collection_gateway import scalar
from .common import CUSTOMER_CODE_MARKER, WAREHOUSE_CODE_MARKER, stock_item_description
from .normalization import master_name
from .xml_gateway import _element, _godown, _import_envelope, _ledger, _stock_item


LOG = logging.getLogger(__name__)


def active_rows(sync, doctype, fields, **filters):
	start = 0
	while True:
		page = sync.rows(doctype, fields, {"disabled": 0, **filters}, order_by="name asc",
			limit_start=start, limit_page_length=1000)
		yield from page
		if len(page) < 1000:
			return
		start += len(page)


def normalized_name(name):
	return re.sub(r"[\s-]+", "", name).casefold()


def prepare_missing(sync, doctype, object_type, tag, fields, build, filters=None):
	index = {"Item": sync.items, "Customer": sync.customers, "Warehouse": sync.godowns}[doctype]
	missing = [row for row in active_rows(sync, doctype, fields, **(filters or {}))
		if not index.get(row["name"].casefold())]
	if not missing:
		return 0
	claimed = {normalized_name(master_name(row)) for row in sync.collection(object_type, tag, ("Name",))}
	if doctype == "Item":
		groups = {master_name(row) for row in sync.collection("Stock Group", "STOCKGROUP", ("Name",))}
		units = {master_name(row) for row in sync.collection("Unit", "UNIT", ("Name",))}
	else:
		groups, units = set(), set()
	root, message = _import_envelope("All Masters", sync.company)
	created = []
	display_field = {"Item": "item_name", "Customer": "customer_name", "Warehouse": "warehouse_name"}[doctype]
	for row in missing:
		name = row.get(display_field) or row["name"]
		key = normalized_name(name)
		if not key or key in claimed:
			LOG.warning("Master sync pending for %s %s: Tally name needs review", doctype, row["name"])
			continue
		if doctype == "Item" and (row["item_group"] not in groups or row["stock_uom"] not in units):
			LOG.warning("Master sync pending for Item %s: missing Tally group or unit", row["name"])
			continue
		try:
			build(sync, message, row, name)
		except BridgeRequestError as exc:
			LOG.warning("Master sync pending for %s %s: %s", doctype, row["name"], exc)
			continue
		claimed.add(key)
		created.append(row["name"])
	if not created:
		return 0
	sync.check_target()
	receipt = sync.tally.import_xml(ET.tostring(root, encoding="unicode"), require_change=True)
	sync.setup_masters()
	index = {"Item": sync.items, "Customer": sync.customers, "Warehouse": sync.godowns}[doctype]
	verified = [code for code in created if len(index.get(code.casefold(), ())) == 1]
	if len(verified) != len(created) or not receipt.success or receipt.created != len(created) or receipt.altered:
		raise BridgeRequestError(f"Tally {doctype} master import verified {len(verified)} of {len(created)} records. "
			f"{receipt.message}")
	LOG.info("Automatic master sync verified %s new %s records", len(verified), doctype)
	return len(verified)


def stock_item(sync, message, row, name):
	_stock_item(message, {**row, "item_code": row["name"], "tally_name": name,
		"description": stock_item_description("", row["name"])})


def customer(sync, message, row, name):
	details = {}
	if row.get("customer_primary_address"):
		address = sync.document("Address", row["customer_primary_address"])
		if not any(link.get("link_doctype") == "Customer" and link.get("link_name") == row["name"]
				for link in address.get("links", ())):
			raise BridgeRequestError("primary address does not belong to the customer")
		details = address
	gstin = (row.get("tax_id") or "").strip()
	if gstin and not re.fullmatch(r"[0-9A-Z]{15}", gstin):
		raise BridgeRequestError("tax ID needs review")
	_ledger(message, name, "Sundry Debtors", billwise=True, gstin=gstin, country=details.get("country", ""))
	_element(message[-1], "NARRATION", CUSTOMER_CODE_MARKER + row["name"])
	if details:
		mailing = _element(message[-1], "LEDMAILINGDETAILS.LIST")
		_element(mailing, "APPLICABLEFROM", sync.books_from)
		_element(mailing, "MAILINGNAME", name)
		for field in ("state", "country", "pincode"):
			if details.get(field):
				_element(mailing, field.upper(), details[field])
		address = _element(mailing, "ADDRESS.LIST", TYPE="String")
		for field in ("address_line1", "address_line2", "city"):
			if details.get(field):
				_element(address, "ADDRESS", details[field])


def warehouse(sync, message, row, name):
	parent = row.get("parent_warehouse")
	tally_parent = "Primary"
	if parent:
		details = sync.document("Warehouse", parent)
		if details.get("parent_warehouse") or not details.get("is_group"):
			tally_parent, _ = sync.resolve(sync.godowns, parent, "parent godown")
	_godown(message, name)
	message[-1].find("PARENT").text = tally_parent
	_element(message[-1], "NARRATION", WAREHOUSE_CODE_MARKER + row["name"])


def sync_missing_masters(sync):
	sync.check_target()
	sync.setup_masters()
	return sum((
		prepare_missing(sync, "Item", "Stock Item", "STOCKITEM",
			["name", "item_name", "stock_uom", "item_group"], stock_item),
		prepare_missing(sync, "Customer", "Ledger", "LEDGER",
			["name", "customer_name", "tax_id", "customer_primary_address"], customer),
		prepare_missing(sync, "Warehouse", "Godown", "GODOWN",
			["name", "warehouse_name", "parent_warehouse"], warehouse,
			{"company": sync.settings.erp_company, "is_group": 0}),
	))
