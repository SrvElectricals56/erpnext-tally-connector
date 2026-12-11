"""Poll ERPNext for Delivery Notes and supplier-backed Godown In receipts."""

import argparse
import csv
import errno
import json
import logging
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from .auto_push import map_stock_entry_masters, stock_master_index
from .clients import BridgeRequestError, FrappeClient, TallyClient
from .collection_gateway import build_collection_export, nested_records, scalar
from .common import stable_digest, to_money
from .forward_cancellations import (
	reconcile_amendment, reconcile_cancelled_sources, supports_cancellation, write_forward_state,
)
from .forward_masters import sync_missing_masters
from .normalization import master_name, normalize_voucher
from .sales_reverse import PURCHASE_SOURCE_FIELD, SOURCE_FIELD, reverse_tick
from .voucher_readback import (
	VOUCHER_FIELDS, _inventory_entries, _quantity, is_cancelled, read_collection, read_vouchers,
	verify_stock_journal, verify_voucher,
)
from .xml_gateway import build_stock_journal_import, build_voucher_import, current_company_request


LOG = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
FIELDS = (*VOUCHER_FIELDS, "Reference", "AllLedgerEntries.*", "LedgerEntries.*",
	"AllInventoryEntries.*", "InventoryEntriesIn.*", "InventoryEntriesOut.*")


def decimal(value):
	return Decimal(str(value or 0))


class GodownForwardSync:
	def __init__(self, erp, tally, settings):
		self.erp, self.tally, self.settings = erp, tally, settings
		self.company = settings.tally_company

	def collection(self, kind, tag, fields):
		request = build_collection_export(self.company, "ETForward" + tag, kind, fields)
		return read_collection(self.tally, request, tag)

	def check_target(self, kind="Sales"):
		if self.tally.get_current_company(current_company_request()) != self.company:
			raise BridgeRequestError(f"Load {self.company} in Tally")
		companies = self.collection("Company", "COMPANY", ("Name", "CompanyNumber", "BooksFrom"))
		matches = [row for row in companies if master_name(row) == self.company]
		if len(matches) != 1 or scalar(matches[0], "companynumber") != self.settings.company_number:
			raise BridgeRequestError("Tally company number differs from the configured target")
		company = matches[0]
		types = {master_name(row): row for row in self.collection("Voucher Type", "VOUCHERTYPE", ("Name", "Parent", "IsActive"))}
		row = types.get(kind, {})
		if scalar(row, "parent") != kind or scalar(row, "isactive") != "Yes":
			raise BridgeRequestError(f"The standard {kind} voucher type is inactive or has the wrong parent")
		self.books_from = scalar(company, "booksfrom")
		if len(self.books_from) != 8 or not self.books_from.isdigit():
			raise BridgeRequestError("Tally books start date could not be verified")

	def rows(self, doctype, fields, filters, **params):
		return self.erp.request("GET", "/api/resource/" + quote(doctype, safe=""), {
			"fields": json.dumps(fields), "filters": json.dumps(filters), **params,
		})["data"]

	def document(self, doctype, name):
		return self.erp.request("GET", "/api/resource/" + quote(doctype, safe="") + "/" + quote(name, safe=""))["data"]

	def eligible(self, doctype, extra):
		if doctype == "Delivery Note" and getattr(self.settings, "sales_only", False):
			yield from self.posted_stock_documents(doctype, self.settings.since, extra)
			return
		if doctype != "Delivery Note" and getattr(self.settings, "purchase_since", None):
			yield from self.posted_stock_documents(doctype, self.settings.purchase_since, extra)
			return
		filters = {
			"company": self.settings.erp_company, "docstatus": 1, "creation": [">", self.settings.since],
			"posting_date": ["between", [self.settings.since[:10], datetime.now(IST).date().isoformat()]],
			**extra,
		}
		start = 0
		while True:
			page = self.rows(doctype, ["name", "modified"], filters, order_by="name asc",
				limit_start=start, limit_page_length=100)
			yield from page
			if len(page) < 100:
				break
			start += len(page)

	def posted_stock_documents(self, doctype, since, extra):
		"""Select documents by the creation of their posted stock movements."""
		now = datetime.now(IST)
		today = now.date().isoformat()
		elapsed_seconds = now.hour * 3600 + now.minute * 60 + now.second + decimal(now.microsecond) / 1000000
		filters = {
			"company": self.settings.erp_company, "voucher_type": doctype, "is_cancelled": 0,
			"creation": [">", since], "posting_date": ["between", [since[:10], today]],
		}
		references = set()
		start = 0
		while True:
			page = self.rows("Stock Ledger Entry", ["voucher_no", "posting_date", "posting_time"], filters, order_by="name asc",
				limit_start=start, limit_page_length=500)
			for row in page:
				if row["posting_date"] == today:
					hour, minute, second = row["posting_time"].split(":")
					if int(hour) * 3600 + int(minute) * 60 + decimal(second) > elapsed_seconds:
						continue
				references.add(row["voucher_no"])
			if len(page) < 500:
				break
			start += len(page)
		names = sorted(references)
		for offset in range(0, len(names), 100):
			yield from self.rows(doctype, ["name", "modified"], {
				"company": self.settings.erp_company, "docstatus": 1,
				"name": ["in", names[offset:offset + 100]], **extra,
			}, order_by="posting_date asc,posting_time asc,name asc", limit_page_length=100)

	def setup_masters(self):
		self.items = stock_master_index(self.tally, self.company, "Stock Item", "STOCKITEM", "Item")
		self.godowns = stock_master_index(self.tally, self.company, "Godown", "GODOWN", "Warehouse")
		self.ledgers = {master_name(row): row for row in self.collection(
			"Ledger", "LEDGER", ("Name", "Parent", "AffectsStock", "LanguageName.*"),
		)}
		self.customers = stock_master_index(self.tally, self.company, "Ledger", "LEDGER", "Customer")
		self.suppliers = stock_master_index(self.tally, self.company, "Ledger", "LEDGER", "Supplier")
		party_file = getattr(self.settings, "state", Path("godown-forward-state.json")).with_name("godown-forward-party-ids.json")
		if party_file.is_file():
			parties = json.loads(party_file.read_text(encoding="utf-8"))
			if parties["company_number"] != self.settings.company_number:
				raise BridgeRequestError("The saved party links belong to a different Tally company")
			records = self.collection("Ledger", "LEDGER", ("Name", "Parent", "GUID"))
			by_guid = {scalar(row, "guid"): row for row in records}
			for group, parent, index in (
				("customers", "Sundry Debtors", self.customers),
				("suppliers", "Sundry Creditors", self.suppliers),
			):
				for code, guid in parties.get(group, {}).items():
					row = by_guid.get(guid, {})
					if scalar(row, "parent") == parent:
						index[code.casefold()].add((master_name(row), ""))
			if parties.get("items"):
				stock = self.collection("Stock Item", "STOCKITEM", ("Name", "GUID", "BaseUnits"))
				by_guid = {scalar(row, "guid"): row for row in stock}
				for code, guid in parties["items"].items():
					row = by_guid.get(guid, {})
					if master_name(row) and scalar(row, "baseunits"):
						self.items[code.casefold()].add((master_name(row), scalar(row, "baseunits")))
		self.accounts = stock_master_index(self.tally, self.company, "Ledger", "LEDGER", "Account")
		self.erp_company = self.document("Company", self.settings.erp_company)
		ledger = self.ledgers.get(self.settings.sales_ledger, {})
		if scalar(ledger, "parent") != "Sales Accounts" or scalar(ledger, "affectsstock") != "Yes":
			raise BridgeRequestError("The selected sales ledger must be under Sales Accounts and affect inventory")

	def mapped(self, doc, rows):
		return map_stock_entry_masters({"name": doc["name"], "doctype": doc["doctype"],
			"posting_date": doc["posting_date"], "items": rows}, self.items, self.godowns)["items"]

	def purchase(self, doc):
		if doc.get("stock_entry_type") not in {"Godown In", "Material Receipt"}:
			raise BridgeRequestError("Purchase requires a Godown In or Material Receipt Stock Entry")
		links = {doc[key] for key in ("purchase_invoice", "custom_purchase_invoice") if doc.get(key)}
		internal_party = getattr(self.settings, "godown_in_party_ledger", None)
		if not links and internal_party:
			if doc.get("supplier"):
				return self.internal_purchase(doc, self.purchase_party(doc), expected_supplier=doc["supplier"])
			return self.internal_purchase(doc, internal_party)
		if len(links) != 1:
			raise BridgeRequestError("Godown In requires one linked Purchase Invoice for supplier and accounting values")
		invoice = self.document("Purchase Invoice", next(iter(links)))
		if (invoice.get("docstatus") != 1 or invoice.get("company") != doc["company"]
				or invoice.get("is_return") or invoice.get("update_stock")
				or invoice.get("currency") != self.erp_company["default_currency"]
				or invoice.get("posting_date") != doc["posting_date"]):
			raise BridgeRequestError("Purchase requires a submitted, same-day company-currency invoice without stock posting")
		if doc.get("supplier") and doc["supplier"] != invoice.get("supplier"):
			raise BridgeRequestError("Godown In supplier differs from the linked Purchase Invoice")
		supplier, _ = self.resolve(self.suppliers, invoice.get("supplier"), "supplier ledger")
		if scalar(self.ledgers[supplier], "parent") != "Sundry Creditors":
			raise BridgeRequestError("Purchase requires a Sundry Creditors ledger")
		invoiced = {}
		for row in invoice["items"]:
			key = (row["item_code"], row["stock_uom"], decimal(row["stock_qty"]))
			if key in invoiced:
				raise BridgeRequestError("Purchase Invoice has ambiguous duplicate item lines")
			invoiced[key] = row
		rows = []
		for row in doc["items"]:
			qty = decimal(row["transfer_qty"])
			line = invoiced.pop((row["item_code"], row["stock_uom"], qty), None)
			if (line is None or qty <= 0 or row.get("s_warehouse") or not row.get("t_warehouse")
					or (line.get("warehouse") and line["warehouse"] != row["t_warehouse"])):
				raise BridgeRequestError("Purchase Invoice items, stock quantities and warehouse must match the Godown In")
			value = decimal(line["base_net_amount"])
			if value < 0:
				raise BridgeRequestError("Purchase item value must be nonnegative")
			rows.append({"item_code": row["item_code"], "qty": str(qty), "amount": str(value),
				"uom": row["stock_uom"], "target_warehouse": row["t_warehouse"]})
		if invoiced:
			raise BridgeRequestError("Purchase Invoice includes items outside the Godown In")
		return self.purchase_payload(doc, invoice, rows, supplier, invoice["name"], invoice.get("bill_no"))

	def purchase_from_supplier_document(self, doc):
		"""Map a supplier receipt or stock-updating purchase invoice once."""
		kind = doc["doctype"]
		if kind not in {"Purchase Receipt", "Purchase Invoice"}:
			raise BridgeRequestError("Unsupported supplier purchase source")
		if doc.get("is_return") or doc.get("currency") != self.erp_company["default_currency"]:
			raise BridgeRequestError("Purchase requires a non-return in company currency")
		if kind == "Purchase Invoice" and not doc.get("update_stock"):
			raise BridgeRequestError("Only stock-updating Purchase Invoices can create an inward Purchase")
		if kind == "Purchase Invoice" and any(row.get("purchase_receipt") for row in doc["items"]):
			raise BridgeRequestError("Invoice references a Purchase Receipt; reconcile the existing stock voucher")
		supplier = self.purchase_party(doc)
		rows = []
		for row in doc["items"]:
			qty = decimal(row["stock_qty"])
			value = decimal(row["base_net_amount"])
			if qty <= 0 or value < 0 or not row.get("warehouse") or decimal(row.get("rejected_qty")):
				raise BridgeRequestError("Purchase requires a positive accepted stock quantity and one warehouse per line")
			if row.get("serial_and_batch_bundle") or row.get("serial_no") or row.get("batch_no"):
				raise BridgeRequestError("Serial or batch-controlled purchases require the corresponding Tally allocation")
			rows.append({"item_code": row["item_code"], "qty": str(qty), "amount": str(value),
				"uom": row["stock_uom"], "target_warehouse": row["warehouse"]})
		self.verify_inward_stock_ledger(doc, rows)
		return self.purchase_payload(doc, doc, rows, supplier, doc["name"], doc.get("bill_no"))

	def purchase_party(self, doc):
		if doc["doctype"] == "Purchase Receipt" and getattr(self.settings, "unbilled_receipt_ledger", None):
			party = self.settings.unbilled_receipt_ledger
			if scalar(self.ledgers.get(party, {}), "parent") not in {"Sundry Creditors", "Stock Liabilities"}:
				raise BridgeRequestError("The unbilled receipts ledger is missing or has an unexpected group")
			return party
		party, _ = self.resolve(self.suppliers, doc.get("supplier"), "supplier ledger")
		if scalar(self.ledgers[party], "parent") != "Sundry Creditors":
			raise BridgeRequestError("Purchase requires a mapped Sundry Creditors ledger")
		return party

	def verify_inward_stock_ledger(self, doc, rows):
		expected = Counter()
		for row in rows:
			expected[row["item_code"], row["target_warehouse"]] += decimal(row["qty"])
		actual = Counter()
		movements = self.rows("Stock Ledger Entry", ["item_code", "warehouse", "actual_qty"], {
			"company": doc["company"], "voucher_type": doc["doctype"], "voucher_no": doc["name"], "is_cancelled": 0,
		}, limit_page_length=1000)
		if len(movements) == 1000:
			raise BridgeRequestError("Purchase stock movements exceed the verification limit")
		for row in movements:
			qty = decimal(row["actual_qty"])
			if qty <= 0:
				raise BridgeRequestError("Purchase source has a non-inward Stock Ledger movement")
			actual[row["item_code"], row["warehouse"]] += qty
		if not expected or expected != actual:
			raise BridgeRequestError("Purchase quantities or warehouses differ from the ERPNext Stock Ledger")

	def internal_purchase(self, doc, party, expected_supplier=None):
		"""Post approved internal receipts at ERPNext stock values using a dedicated Tally ledger."""
		if (doc.get("purchase_receipt") or doc.get("custom_purchase_receipt") or doc.get("purchase_order")
				or (doc.get("supplier") or "") != (expected_supplier or "")
				or (not expected_supplier and (doc.get("bill_from_gstin") or doc.get("bill_from_address")))
				or doc.get("taxes_and_charges") or doc.get("taxes") or decimal(doc.get("total_taxes"))):
			raise BridgeRequestError("Internal Godown In Purchase requires a receipt without supplier or tax details")
		if doc.get("purpose") != "Material Receipt":
			raise BridgeRequestError("Internal Godown In Purchase requires Material Receipt")
		if scalar(self.ledgers.get(party, {}), "parent") not in {"Sundry Creditors", "Stock Liabilities"}:
			raise BridgeRequestError("The configured internal receipt clearing ledger is missing or has an unexpected group")
		rows = []
		for row in doc["items"]:
			qty = decimal(row["transfer_qty"])
			amount = decimal(row["amount"])
			if qty <= 0 or amount < 0 or row.get("s_warehouse") or not row.get("t_warehouse"):
				raise BridgeRequestError("Internal Godown In Purchase requires positive inward stock into a warehouse")
			if row.get("serial_and_batch_bundle") or row.get("serial_no") or row.get("batch_no"):
				raise BridgeRequestError("Serial or batch-controlled receipts require the corresponding Tally allocation")
			rows.append({"item_code": row["item_code"], "qty": str(qty), "amount": str(amount),
				"uom": row["stock_uom"], "target_warehouse": row["t_warehouse"]})
		self.verify_inward_stock_ledger(doc, rows)
		values = {"base_grand_total": doc["total_incoming_value"]}
		return self.purchase_payload(doc, values, rows, party, doc["name"])

	def stock_journal(self, doc):
		movements = self.rows("Stock Ledger Entry", ["item_code", "warehouse", "actual_qty", "stock_value_difference"], {
			"company": doc["company"], "voucher_type": doc["doctype"], "voucher_no": doc["name"], "is_cancelled": 0,
		}, limit_page_length=1000)
		if not movements or len(movements) == 1000:
			raise BridgeRequestError("Stock Journal requires a complete ERPNext Stock Ledger readback")
		quantities, values = Counter(), Counter()
		for row in movements:
			quantity = decimal(row["actual_qty"])
			value = decimal(row["stock_value_difference"])
			if not quantity or quantity * value < 0:
				raise BridgeRequestError("Stock Journal has value adjustments needing separate reconciliation")
			name, unit = self.resolve(self.items, row["item_code"], "stock item")
			godown, _ = self.resolve(self.godowns, row["warehouse"], "godown")
			key = name, godown, unit, quantity > 0
			quantities[key] += abs(quantity)
			values[key] += abs(value)
		if any(row.get("serial_and_batch_bundle") or row.get("serial_no") or row.get("batch_no") for row in doc["items"]):
			raise BridgeRequestError("Stock Journal needs mapped ERPNext serial or batch numbers")
		entries = []
		for (name, godown, unit, inward), quantity in quantities.items():
			amount = to_money(values[name, godown, unit, inward])
			location = "target_godown" if inward else "source_godown"
			entries.append({"item": name, "uom": unit, "quantity": str(quantity), "rate": str(amount / quantity),
				"amount": str(amount), location: godown})
		name = doc["name"]
		return {"name": name, "source_name": name, "source_doctype": doc["doctype"], "voucher_type": "Stock Journal",
			"transaction_date": doc["posting_date"], "operation": "Create", "reference": name, "items": entries,
			"narration": f"ERPNext {doc['doctype']} {name}"}

	def verify_stock_journal_lines(self, row, payload, *, existing=False):
		expected, actual = Counter(), Counter()
		for item in payload["items"]:
			inward = "target_godown" in item
			key = item["item"], item["target_godown" if inward else "source_godown"], item["uom"].casefold(), inward
			expected[key, decimal(item["quantity"]), decimal(item["amount"])] += 1
		for tag, inward, sign in (("InventoryEntriesIn.LIST", True, -1), ("InventoryEntriesOut.LIST", False, 1)):
			for entry in nested_records(row, tag):
				batch, = nested_records(entry, "BatchAllocations.LIST")
				quantity = _quantity(scalar(entry, "actualqty"))
				amount = sign * decimal(scalar(entry, "amount").replace(",", ""))
				if (not quantity or quantity != _quantity(scalar(batch, "actualqty"))
						or amount != sign * decimal(scalar(batch, "amount").replace(",", ""))
						or scalar(entry, "isdeemedpositive") != ("Yes" if inward else "No")):
					raise BridgeRequestError("Stock Journal contains an unverified quantity, amount, or direction")
				key = scalar(entry, "stockitemname"), scalar(batch, "godownname"), quantity[1], inward
				actual[key, quantity[0], amount] += 1
		if expected != actual or normalize_voucher(row)["ledger_entries"]:
			raise BridgeRequestError("Tally Stock Journal differs from the posted ERPNext stock movements")
		note = payload["narration"] if not existing else f"ERPNext {payload['source_doctype']} {payload['name']}"
		return verify_voucher(row, payload, note, check_inventory=False)

	def deliver_stock_journal(self, payload):
		selector = [f"$Reference = {json.dumps(payload['reference'])}"]
		existing = read_vouchers(self.tally, self.company, selector, fields=FIELDS)
		if not existing:
			issued = [{"tally_name": row["item"], "warehouse": row["source_godown"],
				"stock_qty": row["quantity"], "stock_uom": row["uom"]} for row in payload["items"]
				if "source_godown" in row]
			if issued:
				self.assert_stock_available({**payload, "items": issued})
			self.check_target("Stock Journal")
			result = self.tally.import_xml(build_stock_journal_import(payload, self.company, self.settings.target_id),
				require_change=True)
			if not result.success or result.created != 1:
				raise BridgeRequestError(result.message or f"Tally did not create {payload['name']}")
			existing = read_vouchers(self.tally, self.company, selector, fields=FIELDS)
		row, = existing
		return self.verify_stock_journal_lines(row, payload)

	def purchase_payload(self, doc, values, rows, supplier, reference, bill=None):
		purchase_ledgers = [name for name, row in self.ledgers.items()
			if scalar(row, "parent") == "Purchase Accounts" and scalar(row, "affectsstock") == "Yes"]
		configured = getattr(self.settings, "purchase_ledger", None)
		if configured:
			purchase_ledgers = [name for name in purchase_ledgers if name == configured]
		if len(purchase_ledgers) != 1:
			raise BridgeRequestError("Purchase requires one inventory-enabled Purchase Accounts ledger")
		mapped = self.mapped(doc, rows)
		if any(row["uom"].casefold() != original["uom"].casefold() for row, original in zip(mapped, rows, strict=True)):
			raise BridgeRequestError("Purchase stock unit differs between ERPNext and Tally")
		items = [{"item_code": row["item_code"], "tally_name": row["item_name"],
			"stock_uom": row["uom"], "stock_qty": row["qty"], "amount": row["amount"],
			"rate": str(decimal(row["amount"]) / decimal(row["qty"])), "warehouse": row["target_warehouse"]}
			for row in mapped]
		return self.accounting_payload(doc, values, items, "Purchase", {
			"supplier": {"name": supplier}, "supplier_bill": bill,
			"purchase_ledger": purchase_ledgers[0], "reference": reference,
		})

	def sales(self, doc):
		if doc.get("is_return") or doc.get("currency") != self.erp_company["default_currency"]:
			raise BridgeRequestError("Delivery Note to Sales requires a dispatch in company currency")
		customer, _ = self.resolve(self.customers, doc["customer"], "customer")
		if scalar(self.ledgers[customer], "parent") != "Sundry Debtors":
			raise BridgeRequestError("Sales requires a Sundry Debtors ledger")
		mapped = self.mapped(doc, [{"item_code": row["item_code"], "uom": row["stock_uom"],
			"source_warehouse": row["warehouse"], "qty": row["stock_qty"], "amount": row["base_net_amount"]}
			for row in doc["items"]])
		lines = []
		for row in mapped:
			qty, value = decimal(row["qty"]), decimal(row["amount"])
			if qty <= 0 or value < 0 or not row["source_warehouse"]:
				raise BridgeRequestError("Sales requires a positive quantity and source godown")
			lines.append({"item_code": row["item_code"], "tally_name": row["item_name"],
				"stock_uom": row["uom"], "stock_qty": str(qty), "amount": str(value), "rate": str(value / qty),
				"warehouse": row["source_warehouse"]})
		return self.accounting_payload(doc, doc, lines, "Sales", {
			"customer": {"name": customer}, "sales_ledger": self.settings.sales_ledger, "reference": doc["name"],
		})

	def accounting_payload(self, doc, values, lines, kind, party):
		taxes = [{"ledger": self.resolve(self.accounts, row["account_head"], "tax ledger")[0],
			"amount": str(decimal(row["base_tax_amount_after_discount_amount"]))}
			for row in values.get("taxes", []) if decimal(row.get("base_tax_amount_after_discount_amount"))]
		adjustment = decimal(values.get("base_rounding_adjustment")) if not values.get("disable_rounded_total") else Decimal(0)
		total = decimal(values["base_rounded_total"] if adjustment else values["base_grand_total"])
		allow_zero = kind == "Purchase" or getattr(self.settings, "zero_value_sales", False)
		if (not lines or total < 0 or (not allow_zero and total == 0)
				or sum(decimal(row["amount"]) for row in lines + taxes) + adjustment != total):
			raise BridgeRequestError(f"{kind} amounts do not reconcile to a valid ERPNext total")
		payload = {"name": doc["name"], "source_doctype": doc["doctype"], "source_name": doc["name"], "voucher_type": kind,
			"transaction_date": doc["posting_date"], "operation": "Create", "is_invoice": True,
			"grand_total": str(total), "items": lines, "taxes": taxes, **party}
		if kind == "Sales" and total == 0 and allow_zero:
			payload["explicit_zero_sales_allocations"] = True
		if adjustment:
			payload["rounding_adjustment"] = str(adjustment)
			payload["round_off_ledger"] = self.resolve(self.accounts, self.erp_company["round_off_account"], "round off ledger")[0]
		return payload

	@staticmethod
	def resolve(index, code, kind):
		hits = index.get(str(code or "").casefold(), ())
		if len(hits) != 1:
			raise BridgeRequestError(f"Expected one Tally {kind} for {code}, found {len(hits)}")
		return next(iter(hits))

	def assert_stock_available(self, payload):
		required = Counter()
		for row in payload["items"]:
			required[row["tally_name"], row["warehouse"], row["stock_uom"].casefold()] += decimal(row["stock_qty"])
		date = payload["transaction_date"].replace("-", "")
		request = build_collection_export(self.company, "ETForwardStock", "Voucher", FIELDS,
			static_variables={"SVFROMDATE": self.books_from, "SVTODATE": date})
		balances = Counter()
		for voucher in read_collection(self.tally, request, "VOUCHER"):
			if is_cancelled(voucher) or scalar(voucher, "isoptional") == "Yes":
				continue
			for row in _inventory_entries(voucher):
				item = scalar(row, "stockitemname")
				direction = scalar(row, "isdeemedpositive")
				batches = nested_records(row, "BatchAllocations.LIST") or [row]
				for batch in batches:
					quantity = _quantity(scalar(batch, "actualqty"))
					godown = scalar(batch, "godownname") or scalar(row, "godownname")
					if quantity and godown and direction in {"Yes", "No"}:
						qty, unit = quantity
						balances[item, godown, unit] += abs(qty) if direction == "Yes" else -abs(qty)
		for key, quantity in required.items():
			if balances[key] < quantity:
				raise BridgeRequestError(f"Insufficient verified Tally stock for {key[0]} in {key[1]}: {balances[key]} {key[2]} available")

	def deliver(self, payload):
		if payload["voucher_type"] == "Stock Journal":
			return self.deliver_stock_journal(payload)
		if (getattr(self.settings, "sales_only", False) and payload["voucher_type"] == "Sales"
				and decimal(payload["grand_total"]) > 0):
			free = [item for item in payload["items"] if not decimal(item["amount"])]
			if free:
				return self.deliver_sale_with_free_stock(payload, free)
		return self.deliver_accounting(payload)

	def deliver_sale_with_free_stock(self, payload, free):
		name = payload["name"]
		paid = [item for item in payload["items"] if decimal(item["amount"])]
		free_by_location = {}
		for item in free:
			key = item["item_code"], item["warehouse"]
			if key not in free_by_location:
				free_by_location[key] = {**item, "stock_qty": decimal(item["stock_qty"])}
				continue
			entry = free_by_location[key]
			if (entry["tally_name"], entry["stock_uom"]) != (item["tally_name"], item["stock_uom"]):
				raise BridgeRequestError(f"{name} has inconsistent mappings for repeated free stock")
			entry["stock_qty"] += decimal(item["stock_qty"])
		if free_by_location.keys() & {(item["item_code"], item["warehouse"]) for item in paid}:
			raise BridgeRequestError(f"{name} requires disambiguation of repeated free stock items")
		free = list(free_by_location.values())
		ledger = self.rows("Stock Ledger Entry", ["item_code", "warehouse", "actual_qty", "stock_value_difference"], {
			"company": self.settings.erp_company, "voucher_type": "Delivery Note", "voucher_no": name, "is_cancelled": 0,
		}, limit_page_length=1000)
		if len(ledger) == 1000:
			raise BridgeRequestError(f"{name} has too many Stock Ledger rows to verify in one request")
		quantities, values = Counter(), Counter()
		for row in ledger:
			godown, _ = self.resolve(self.godowns, row["warehouse"], "godown")
			key = row["item_code"], godown
			quantities[key] -= decimal(row["actual_qty"])
			values[key] -= decimal(row["stock_value_difference"])
		entries = []
		for item in free:
			key = item["item_code"], item["warehouse"]
			quantity, value = decimal(item["stock_qty"]), to_money(values[key])
			if quantities[key] != quantity or value < 0:
				raise BridgeRequestError(f"{name} free stock differs from its ERPNext Stock Ledger")
			entries.append({"item": item["tally_name"], "uom": item["stock_uom"], "quantity": str(quantity),
				"amount": str(value), "rate": str(value / quantity), "source_godown": item["warehouse"]})
		ref = f"{name}-FREE-STOCK"
		note = f"ERPNext Delivery Note {name} free stock"
		journal = {**payload, "name": ref, "source_name": ref, "voucher_type": "Stock Journal",
			"narration": note, "items": entries}
		filters = [f"$Reference = {json.dumps(ref)}"]
		rows = read_vouchers(self.tally, self.company, filters, fields=FIELDS)
		if not rows:
			sales_ref = [f"$Reference = {json.dumps(payload['reference'])}"]
			sales_rows = read_vouchers(self.tally, self.company, sales_ref, fields=FIELDS)
			self.assert_stock_available({**payload, "items": free if sales_rows else payload["items"]})
		sales_id = self.deliver_accounting({**payload, "items": paid})
		if not rows:
			self.assert_stock_available({**payload, "items": free})
			self.check_target()
			result = self.tally.import_xml(build_stock_journal_import(journal, self.company, self.settings.target_id),
				require_change=True)
			if not result.success or result.created != 1:
				raise BridgeRequestError(result.message or f"Tally did not create free stock voucher for {name}")
			rows = read_vouchers(self.tally, self.company, filters, fields=FIELDS)
		row, = rows
		verify_stock_journal(row, journal, note, {"InventoryEntriesIn.LIST": [], "InventoryEntriesOut.LIST": free})
		actual = Counter()
		for entry in nested_records(row, "InventoryEntriesOut.LIST"):
			batch, = nested_records(entry, "BatchAllocations.LIST")
			key = scalar(entry, "stockitemname"), scalar(batch, "godownname")
			value = decimal(scalar(entry, "amount").replace(",", ""))
			if value != decimal(scalar(batch, "amount").replace(",", "")) or scalar(entry, "isdeemedpositive") != "No":
				raise BridgeRequestError(f"Tally free stock voucher for {name} has an unexpected amount or direction")
			actual[key] += value
		expected = Counter({(entry["item"], entry["source_godown"]): decimal(entry["amount"]) for entry in entries})
		if actual != expected or normalize_voucher(row)["ledger_entries"]:
			raise BridgeRequestError(f"Tally free stock voucher for {name} did not retain inventory-only values")
		return sales_id

	def deliver_accounting(self, payload):
		name, kind = payload["name"], payload["voucher_type"]
		purchase = kind == "Purchase"
		if kind not in {"Sales", "Purchase"}:
			raise BridgeRequestError(f"Unsupported forward voucher type {kind}")
		marker = f"[ExpressTallyVersion:{stable_digest(payload)}]"
		note = f"{payload['source_doctype']} {name}"
		payload = {**payload, "narration": note}
		reference = payload["reference"]
		ref_filter = f"$Reference = {json.dumps(reference)}"
		match = ref_filter
		if purchase:
			match = f"({ref_filter} OR $Reference = {json.dumps(name)} OR $Narration = {json.dumps(note)})"
		rows = read_vouchers(self.tally, self.company, [match], fields=FIELDS)
		if rows:
			active = [row for row in rows if not is_cancelled(row)]
			if (len(active) != 1 or scalar(active[0], "reference") != reference
					or (purchase and scalar(active[0], "narration") != note)):
				raise BridgeRequestError(f"Reconcile the existing Tally reference {name} before retrying")
			rows = active
		if not rows:
			if not purchase:
				self.assert_stock_available(payload)
			if (purchase and any(to_money(item["amount"]) == 0 for item in payload["items"])) or not decimal(
					payload["grand_total"]):
				types = self.collection("Voucher Type", "VOUCHERTYPE", ("Name", "UseZeroEntries"))
				if not any(master_name(row) == kind and scalar(row, "usezeroentries") == "Yes" for row in types):
					raise BridgeRequestError(f"Tally {kind} must allow zero-valued stock lines before this document can post")
			request = build_voucher_import(payload, self.company, self.settings.target_id)
			self.check_target(kind)
			response = self.tally.import_xml(request, require_change=True)
			if not response.success or response.created != 1:
				raise BridgeRequestError(response.message or f"Tally did not create {name}")
			date = payload["transaction_date"].replace("-", "")
			rows = read_vouchers(self.tally, self.company,
				[ref_filter, "$Date = ##SVFromDate"], date, fields=FIELDS)
		voucher, = rows
		if scalar(voucher, "reference") != reference or (purchase and scalar(voucher, "narration") != note):
			raise BridgeRequestError(f"Tally did not retain the ERPNext reference for {name}")
		# Existing vouchers may still carry the earlier technical marker.
		readback_note = marker if marker in scalar(voucher, "narration") else note
		result = verify_voucher(voucher, payload, readback_note)
		direction = "Yes" if purchase else "No"
		if any(scalar(row, "isdeemedpositive") != direction for row in _inventory_entries(voucher)):
			raise BridgeRequestError(f"Tally {kind} did not retain the expected stock direction for {name}")
		sign = -1 if purchase else 1
		actual = Counter()
		expected = Counter()
		for row in normalize_voucher(voucher)["ledger_entries"]:
			actual[row["ledger"]] += decimal(row["amount"])
		expected[payload["supplier" if purchase else "customer"]["name"]] -= sign * decimal(payload["grand_total"])
		expected[payload["purchase_ledger" if purchase else "sales_ledger"]] += sign * sum(
			decimal(row["amount"]) for row in payload["items"])
		for row in payload["taxes"]:
			expected[row["ledger"]] += sign * decimal(row["amount"])
		if payload.get("rounding_adjustment"):
			expected[payload["round_off_ledger"]] += sign * decimal(payload["rounding_adjustment"])
		if actual != expected:
			raise BridgeRequestError(f"Tally accounting lines did not match the ERPNext values for {name}")
		return result

	def tick(self, state, path, preview):
		self.check_target()
		if not preview:
			reconcile_cancelled_sources(self, state, path, FIELDS)
		configs = (
			("Delivery Note", {"is_return": 0}, self.sales),
			("Stock Entry", {"stock_entry_type": "Godown In"}, self.purchase),
		)
		if getattr(self.settings, "sales_only", False):
			configs = configs[:1]
		if getattr(self.settings, "purchase_since", None):
			configs = (
				("Purchase Receipt", {"is_return": 0}, self.purchase_from_supplier_document),
				("Purchase Invoice", {"is_return": 0, "update_stock": 1}, self.purchase_from_supplier_document),
				("Stock Entry", {"stock_entry_type": ["in", ["Godown In", "Material Receipt"]]}, self.purchase),
				("Stock Entry", {"purpose": ["in", [
					"Material Transfer", "Material Transfer for Manufacture", "Manufacture",
					"Material Consumption for Manufacture", "Disassemble", "Repack",
				]]}, self.stock_journal),
				configs[0],
			)
		masters_loaded = False
		for doctype, filters, prepare in configs:
			for row in self.eligible(doctype, filters):
				name = row["name"]
				key = f"{doctype}:{name}"
				if key in state["posted"]:
					if row["modified"] != state["posted"][key]["modified"]:
						LOG.warning("Source changed after posting, review %s in ERPNext and Tally", key)
					continue
				if preview:
					LOG.info("Eligible for forward sync: %s", key)
					continue
				try:
					if not masters_loaded:
						self.setup_masters()
						masters_loaded = True
					doc = self.document(doctype, name)
					if doc["docstatus"] != 1 or doc["company"] != self.settings.erp_company or doc["modified"] != row["modified"]:
						raise BridgeRequestError("Source changed after selection; will recheck")
					if doctype == "Delivery Note" and doc.get(SOURCE_FIELD):
						continue
					if doctype == "Stock Entry" and doc.get(PURCHASE_SOURCE_FIELD):
						continue
					reconcile_amendment(self, doc, state, path, FIELDS)
					master_id = None
					reference = name
					if getattr(self.settings, "purchase_since", None) and prepare == self.purchase:
						matches = read_vouchers(self.tally, self.company, [f"$Reference = {json.dumps(name)}"], fields=FIELDS)
						if len(matches) == 1 and scalar(matches[0], "vouchertypename") == "Stock Journal":
							master_id = self.verify_stock_journal_lines(matches[0], self.stock_journal(doc), existing=True)
					if master_id is None:
						payload = prepare(doc)
						reference = payload["reference"]
						if supports_cancellation(doc):
							intent = state.setdefault("posting_intent", {})
							if key not in intent:
								intent[key] = {"reference": reference}
								write_forward_state(path, state)
							elif intent[key]["reference"] != reference:
								raise BridgeRequestError("Tally reference changed after a posting attempt")
						master_id = self.deliver(payload)
					state["posted"][key] = {"modified": row["modified"], "master_id": master_id, "reference": reference}
					state.get("posting_intent", {}).pop(key, None)
					write_forward_state(path, state)
					LOG.info("Verified %s in Tally master %s", key, master_id)
				except (BridgeRequestError, ArithmeticError, KeyError, ValueError) as exc:
					LOG.warning("Pending %s: %s", key, exc)
		LOG.info("Finished forward scan; %s document(s) verified", len(state["posted"]))


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	for name in ("erp-url", "erp-company", "tally-company", "company-number", "sales-ledger", "target-id", "since"):
		parser.add_argument("--" + name, required=True)
	parser.add_argument("--credentials-csv", type=Path, required=True)
	parser.add_argument("--purchase-ledger", help="Inventory-enabled Tally Purchase Accounts ledger")
	parser.add_argument("--purchase-since", help="Enable incoming Purchase flows from this Stock Ledger creation cutoff")
	parser.add_argument("--unbilled-receipt-ledger", help="Approved Tally clearing ledger for unbilled Purchase Receipts")
	parser.add_argument("--godown-in-party-ledger", help="Approved Tally creditor for untaxed internal Godown In receipts at ERPNext stock values")
	parser.add_argument("--state", type=Path, required=True)
	parser.add_argument("--log-file", type=Path)
	parser.add_argument("--tally-url", default="http://127.0.0.1:9000")
	parser.add_argument("--watch", action="store_true")
	parser.add_argument("--preview", action="store_true")
	parser.add_argument("--sales-only", action="store_true", help="Post Delivery Notes as Sales without polling Stock Entries")
	parser.add_argument("--zero-value-sales", action="store_true", help="Post fully unpriced Delivery Notes as zero-value Sales")
	parser.add_argument("--reverse-after-master-id", type=int,
		help="Only consider original Tally Sales vouchers above this verified cutover ID")
	parser.add_argument("--reverse-preview", action="store_true", help="Validate reverse Sales without creating Delivery Notes")
	parser.add_argument("--reverse-purchase-after-master-id", type=int,
		help="Create Godown In documents only for original Tally Purchases above this cutover master ID")
	parser.add_argument("--sync-missing-masters", action="store_true",
		help="Copy new, unambiguous ERPNext item, customer, and warehouse masters to Tally")
	settings = parser.parse_args()
	if settings.purchase_since:
		datetime.strptime(settings.purchase_since, "%Y-%m-%d %H:%M:%S")
		if not settings.sales_only:
			parser.error("--purchase-since uses the stock-aware --sales-only worker")
	if settings.reverse_after_master_id is not None and (not settings.sales_only or settings.reverse_after_master_id < 1):
		parser.error("Reverse Sales requires --sales-only and a positive cutover master ID")
	if settings.reverse_preview and settings.reverse_after_master_id is None:
		parser.error("--reverse-preview requires --reverse-after-master-id")
	if settings.reverse_purchase_after_master_id is not None and (
			not settings.purchase_since or settings.reverse_purchase_after_master_id < 1):
		parser.error("Reverse Purchase requires --purchase-since and a positive cutover master ID")
	if settings.sync_missing_masters and (not settings.sales_only or settings.preview):
		parser.error("--sync-missing-masters requires a live --sales-only worker")
	datetime.strptime(settings.since, "%Y-%m-%d %H:%M:%S")
	logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
		filename=settings.log_file, encoding="utf-8")
	import msvcrt
	scope = [settings.erp_url, settings.erp_company, settings.tally_url, settings.tally_company,
		settings.company_number, settings.target_id, settings.since, settings.sales_ledger]
	with settings.credentials_csv.open(encoding="utf-8-sig", newline="") as handle:
		token, = csv.DictReader(handle)
	erp = FrappeClient(settings.erp_url, token["api_key"].strip(), token["api_secret"].strip(), timeout=40)
	tally = TallyClient(settings.tally_url, 45)
	runner = GodownForwardSync(erp, tally, settings)
	with settings.state.with_suffix(".lock").open("a+b") as lock:
		try:
			msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
		except OSError as exc:
			if exc.errno != errno.EACCES:
				raise
			LOG.info("A forward-sync watcher already holds this state lock")
			return
		state = (json.loads(settings.state.read_text(encoding="utf-8")) if settings.state.exists()
			else {"scope": scope, "posted": {}})
		if state["scope"] != scope:
			raise ValueError("Existing forward-sync state belongs to a different target or cutoff")
		if not settings.preview and not settings.state.exists():
			settings.state.write_text(json.dumps(state, indent=2), encoding="utf-8")
		last_master_sync = float("-inf")
		while True:
			if settings.sync_missing_masters and time.monotonic() - last_master_sync >= 300:
				last_master_sync = time.monotonic()
				try:
					total = sync_missing_masters(runner)
					LOG.info("Finished automatic item, customer, and warehouse scan; %s created", total)
				except (BridgeRequestError, ArithmeticError, KeyError, ValueError) as exc:
					LOG.warning("Automatic master sync pending: %s", exc)
			try:
				runner.tick(state, settings.state, settings.preview)
				if settings.reverse_after_master_id is not None:
					reverse_tick(runner, datetime.now(IST).date().isoformat(), settings.reverse_after_master_id,
						preview=settings.preview or settings.reverse_preview, fields=FIELDS)
				if settings.reverse_purchase_after_master_id is not None:
					reverse_tick(runner, datetime.now(IST).date().isoformat(), settings.reverse_purchase_after_master_id,
						preview=settings.preview, fields=FIELDS, purchase=True)
			except BridgeRequestError as exc:
				if not settings.watch:
					raise
				LOG.warning("Forward sync paused for this scan: %s", exc)
			if not settings.watch:
				break
			time.sleep(60)


if __name__ == "__main__":
	main()
