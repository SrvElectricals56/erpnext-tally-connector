import json
import tempfile
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

from express_tally.bridge.clients import BridgeRequestError, FrappeClient
from express_tally.bridge.collection_gateway import build_collection_export, parse_collection_export
from express_tally.bridge.config import SECRET_MASK, BridgeConfig, ConfigStore
from express_tally.bridge.controller import ControlCentre, validate_exclusive_flows
from express_tally.bridge.json_gateway import (
	build_master_imports,
	build_voucher_import,
	parse_import_response,
)
from express_tally.bridge.http_server import BridgeHTTPServer
from express_tally.bridge.inbound_profiles import (
	TallyLedgerMirrorProfile,
	TallyVouchersProfile,
	normalize_master,
	normalize_voucher,
	tally_balance,
)
from express_tally.bridge.profiles import AgentProfile, AgentProfileRegistry, InventorySalesVoucherProfile
from express_tally.bridge.service import SyncService, SyncSummary
from express_tally.bridge.voucher_readback import inspect_voucher
from express_tally.bridge.xml_gateway import voucher_remote_id
from express_tally.bridge.xml_gateway import ImportResult as XMLImportResult
from express_tally.bridge.xml_gateway import build_voucher_import as build_xml_voucher_import


def sample_order():
	return {
		"source_doctype": "Sales Order",
		"name": "SAL-ORD-2026-00001",
		"modified": "2026-08-28 12:00:00",
		"source_hash": "hash-1",
		"operation": "Create",
		"transaction_date": "2026-08-28",
		"delivery_date": "2026-09-05",
		"customer": {"id": "CUST-1", "name": "Customer One", "gstin": "", "country": "India"},
		"currency": "INR",
		"reference": "PO-1",
		"narration": "Test order",
		"net_total": 250,
		"grand_total": 295,
		"rounding_adjustment": 0,
		"sales_ledger": "Sales",
		"round_off_ledger": "Round Off",
		"taxes": [{"ledger": "Output IGST", "amount": 45}],
		"items": [
			{
				"item_code": "ITEM-1",
				"item_name": "Item One",
				"description": "Item One",
				"item_group": "Products",
				"hsn_code": "1234",
				"stock_uom": "Nos",
				"stock_qty": 2,
				"rate": 125,
				"amount": 250,
				"warehouse": "Stores",
				"delivery_date": "2026-09-05",
			}
		],
		"masters": {
			"item_groups": [{"name": "Products", "parent": ""}],
			"units": ["Nos"],
			"warehouses": ["Stores"],
		},
	}


def collection_response(content=""):
	return f"<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION>{content}</COLLECTION></DATA></BODY></ENVELOPE>"


def saved_voucher(document, *, master_id="42", date="20260828", stock=True):
	guid = voucher_remote_id(document, "target-1")
	inventory = """
	<LEDGERENTRIES.LIST><LEDGERNAME>Sales</LEDGERNAME>
	<INVENTORYALLOCATIONS.LIST><STOCKITEMNAME>Item One</STOCKITEMNAME>
	<ACTUALQTY> 2.000 Nos</ACTUALQTY><BILLEDQTY> 2 Nos</BILLEDQTY>
	<BATCHALLOCATIONS.LIST><GODOWNNAME>Stores</GODOWNNAME>
	<ACTUALQTY>2 Nos</ACTUALQTY><BILLEDQTY>2 Nos</BILLEDQTY></BATCHALLOCATIONS.LIST>
	</INVENTORYALLOCATIONS.LIST></LEDGERENTRIES.LIST>
	""" if stock else ""
	return collection_response(f"""
	<VOUCHER><MASTERID>{master_id}</MASTERID><GUID>{guid}</GUID>
	<VOUCHERNUMBER>{document['name']}</VOUCHERNUMBER><DATE>{date}</DATE>
	<VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><ISCANCELLED>No</ISCANCELLED><ISOPTIONAL>No</ISOPTIONAL>
	<NARRATION>Test order\n[ExpressTallyVersion:hash-1]</NARRATION>
	{inventory}</VOUCHER>
	""")


def master_readbacks():
	return [
		collection_response("<LEDGER NAME='Sales'><AFFECTSSTOCK>Yes</AFFECTSSTOCK></LEDGER>"),
		collection_response("<UNIT NAME='Nos'/>"),
	]


class TestTallyJSONGateway(TestCase):
	def test_master_imports_are_split_by_dependency(self):
		requests = build_master_imports(sample_order(), "Test Company")

		self.assertEqual(len(requests), 3)
		unit = requests[0]["tallymessage"][0]
		self.assertEqual(unit["metadata"]["type"], "Unit")
		self.assertEqual(unit["metadata"]["action"], "create")
		self.assertEqual(unit["originalname"], "Numbers")
		self.assertEqual(requests[1]["tallymessage"][-1]["metadata"]["type"], "Ledger")
		stock_item = requests[2]["tallymessage"][0]
		self.assertEqual(stock_item["metadata"]["type"], "Stock Item")
		self.assertEqual(stock_item["name"], "Item One")
		self.assertNotIn("partno", stock_item)
		self.assertIn("ITEM-1", stock_item["language name"][0]["name"])
		self.assertNotIn("ERPNext:Item:ITEM-1", stock_item["language name"][0]["name"])
		self.assertTrue(stock_item["description"].endswith("ERPNext Item Code: ITEM-1"))

	def test_voucher_contains_balanced_order_and_inventory_details(self):
		request = build_voucher_import(sample_order(), "Test Company", "target-1")
		voucher = request["tallymessage"][0]

		self.assertEqual(voucher["metadata"]["action"], "create")
		self.assertEqual(voucher["metadata"]["vchtype"], "Sales")
		self.assertEqual(voucher["vouchertypename"], "Sales")
		self.assertTrue(voucher["isinvoice"])
		self.assertFalse(voucher["isorder"])
		self.assertEqual(voucher["date"], "20260828")
		self.assertEqual(voucher["ledgerentries"][0]["amount"], "-295.00")
		inventory = voucher["allinventoryentries"][0]
		self.assertEqual(inventory["stockitemname"], "Item One")
		self.assertEqual(inventory["actualqty"], " 2 Nos")
		self.assertEqual(inventory["rate"], "125.00/Nos")
		bill = voucher["ledgerentries"][0]["billallocations"][0]
		self.assertEqual(bill["name"], sample_order()["name"])
		self.assertEqual(bill["billtype"], "New Ref")
		self.assertNotIn("orderno", inventory["batchallocations"][0])

	def test_source_doctype_is_part_of_the_tally_identity(self):
		sales_order = sample_order()
		delivery_note = dict(sales_order, source_doctype="Delivery Note")

		so_voucher = build_voucher_import(sales_order, "Test Company", "target-1")["tallymessage"][0]
		dn_voucher = build_voucher_import(delivery_note, "Test Company", "target-1")["tallymessage"][0]

		self.assertNotEqual(so_voucher["guid"], dn_voucher["guid"])
		self.assertEqual(so_voucher["vouchertypename"], "Sales")
		self.assertEqual(dn_voucher["vouchertypename"], "Sales")

	def test_import_exceptions_are_failures_even_when_status_is_one(self):
		result = parse_import_response(
			{
				"status": "1",
				"data": {
					"import_result": {
						"line_errors": ["Unit does not exist"],
						"errors": 0,
						"exceptions": 1,
					}
				},
			}
		)

		self.assertFalse(result.success)
		self.assertEqual(result.message, "Unit does not exist")

	def test_duplicate_voucher_can_be_acknowledged_after_lost_response(self):
		result = parse_import_response(
			{
				"status": "1",
				"data": {"import_result": {"ignored": 1, "errors": 0, "exceptions": 0}},
			},
			require_change=True,
			allow_ignored=True,
		)

		self.assertTrue(result.success)


class TestTallyXMLVoucherGateway(TestCase):
	def test_sales_order_and_delivery_note_are_both_sales_vouchers(self):
		sales_order = sample_order()
		delivery_note = dict(sales_order, source_doctype="Delivery Note", name="DN-00001")

		so_root = ET.fromstring(build_xml_voucher_import(sales_order, "Test Company", "target-1"))
		dn_root = ET.fromstring(build_xml_voucher_import(delivery_note, "Test Company", "target-1"))
		so_voucher = so_root.find(".//VOUCHER")
		dn_voucher = dn_root.find(".//VOUCHER")

		self.assertEqual(so_voucher.attrib["VCHTYPE"], "Sales")
		self.assertEqual(dn_voucher.attrib["VCHTYPE"], "Sales")
		self.assertEqual(so_voucher.findtext("VOUCHERTYPENAME"), "Sales")
		self.assertEqual(dn_voucher.findtext("VOUCHERTYPENAME"), "Sales")
		self.assertEqual(so_voucher.findtext("ISORDER"), "No")
		self.assertEqual(dn_voucher.findtext("ISORDER"), "No")
		self.assertEqual(so_voucher.findtext("PERSISTEDVIEW"), "Invoice Voucher View")
		self.assertEqual(dn_voucher.attrib["OBJVIEW"], "Invoice Voucher View")
		self.assertEqual(dn_voucher.findtext("OBJVIEW"), "Invoice Voucher View")
		self.assertEqual(dn_voucher.findtext("VCHENTRYMODE"), "Item Invoice")
		self.assertIsNone(dn_voucher.find("LEDGERENTRIES.LIST/INVENTORYALLOCATIONS.LIST"))
		self.assertEqual(
			dn_voucher.findtext("ALLINVENTORYENTRIES.LIST/STOCKITEMNAME"),
			"Item One",
		)
		self.assertEqual(
			dn_voucher.findtext(
				"ALLINVENTORYENTRIES.LIST/ACCOUNTINGALLOCATIONS.LIST/LEDGERNAME"
			),
			"Sales",
		)
		self.assertEqual(dn_voucher.findtext("ISINVOICE"), "No")
		self.assertNotEqual(so_voucher.attrib["REMOTEID"], dn_voucher.attrib["REMOTEID"])

	def test_zero_value_sales_voucher_contains_quantities_without_zero_allocations(self):
		order = sample_order()
		order.update(grand_total=0, net_total=0, taxes=[])
		order["items"][0].update(rate=0, amount=0)

		root = ET.fromstring(build_xml_voucher_import(order, "Test Company", "target-1"))
		voucher = root.find(".//VOUCHER")
		entries = voucher.findall("LEDGERENTRIES.LIST")
		inventory = voucher.find("ALLINVENTORYENTRIES.LIST")

		self.assertEqual(entries[0].findtext("LEDGERNAME"), "Customer One")
		self.assertIsNone(entries[0].find("AMOUNT"))
		self.assertEqual(voucher.findtext("PERSISTEDVIEW"), "Invoice Voucher View")
		self.assertIsNone(inventory.find("RATE"))
		self.assertIsNone(inventory.find("AMOUNT"))
		self.assertIsNone(inventory.find("ACCOUNTINGALLOCATIONS.LIST"))
		self.assertEqual(inventory.findtext("ACTUALQTY"), "2 Nos")

	def test_credit_note_uses_return_signs_and_origin_marker(self):
		invoice = sample_order()
		invoice.update(
			source_doctype="Sales Invoice",
			voucher_type="Credit Note",
			is_invoice=True,
			origin_marker="raplbaddi.sales_invoices_to_tally",
			net_total=-250,
			grand_total=-295,
			taxes=[{"ledger": "Output IGST", "amount": -45}],
		)
		invoice["items"][0].update(stock_qty=-2, amount=-250, rate=125)

		voucher = ET.fromstring(
			build_xml_voucher_import(invoice, "Test Company", "target-1")
		).find(".//VOUCHER")

		self.assertEqual(voucher.attrib["VCHTYPE"], "Credit Note")
		self.assertEqual(voucher.findtext("VOUCHERTYPENAME"), "Credit Note")
		self.assertEqual(voucher.findtext("ISINVOICE"), "Yes")
		self.assertEqual(voucher.attrib["OBJVIEW"], "Invoice Voucher View")
		self.assertEqual(voucher.findtext("PERSISTEDVIEW"), "Invoice Voucher View")
		self.assertIsNone(voucher.find("LEDGERENTRIES.LIST[LEDGERNAME='Sales']"))
		allocation = voucher.find("ALLINVENTORYENTRIES.LIST/ACCOUNTINGALLOCATIONS.LIST")
		self.assertEqual(allocation.findtext("AMOUNT"), "-250.00")
		self.assertEqual(allocation.findtext("ISDEEMEDPOSITIVE"), "Yes")
		self.assertEqual(voucher.findtext("LEDGERENTRIES.LIST/ISDEEMEDPOSITIVE"), "No")
		self.assertIn(
			"[ExpressTallyOrigin:raplbaddi.sales_invoices_to_tally]",
			voucher.findtext("NARRATION"),
		)

	def test_alter_uses_the_acknowledged_tally_master_id(self):
		order = sample_order()
		order.update(operation="Alter", tally_voucher_id="42")

		root = ET.fromstring(build_xml_voucher_import(order, "Test Company", "target-1"))
		voucher = root.find(".//VOUCHER")

		self.assertEqual(voucher.attrib["ACTION"], "Alter")
		self.assertEqual(voucher.attrib["TAGNAME"], "MASTER ID")
		self.assertEqual(voucher.attrib["TAGVALUE"], "42")

	def test_cancel_uses_previous_reference_and_skips_master_imports(self):
		document = sample_order()
		document.update(operation="Cancel", tally_voucher_id="42")
		config = BridgeConfig(target_id="target-1", tally_company="Test Company")
		tally = Mock()
		tally.import_xml.return_value = XMLImportResult(success=True, altered=1, last_voucher_id="42")
		active = saved_voucher(document)
		tally.export_collection.side_effect = [active, active.replace("<ISCANCELLED>No", "<ISCANCELLED>Yes")]

		target = InventorySalesVoucherProfile().deliver(document, config, tally)

		self.assertEqual(target, "42")
		tally.import_json.assert_not_called()
		voucher = ET.fromstring(tally.import_xml.call_args.args[0]).find(".//VOUCHER")
		self.assertEqual(voucher.attrib["ACTION"], "Cancel")
		self.assertEqual(voucher.attrib["TAGNAME"], "MASTER ID")
		self.assertEqual(voucher.attrib["TAGVALUE"], "42")

	def test_retry_reads_existing_voucher_without_reposting(self):
		document = sample_order()
		config = BridgeConfig(target_id="target-1", tally_company="Test Company")
		tally = Mock()
		tally.export_collection.return_value = saved_voucher(document)

		self.assertEqual(InventorySalesVoucherProfile().deliver(document, config, tally), "42")
		tally.import_xml.assert_not_called()
		tally.import_json.assert_not_called()

	def test_unknown_request_stops_before_any_writes(self):
		document = sample_order()
		config = BridgeConfig(target_id="target-1", tally_company="Test Company")
		tally = Mock()
		tally.export_collection.return_value = "<RESPONSE>Unknown Request</RESPONSE>"

		with self.assertRaisesRegex(BridgeRequestError, "before import.*Unknown Request"):
			InventorySalesVoucherProfile().deliver(document, config, tally)
		tally.import_xml.assert_not_called()
		tally.import_json.assert_not_called()

	def test_existing_sales_ledger_with_inventory_disabled_blocks_import(self):
		document = sample_order()
		config = BridgeConfig(target_id="target-1", tally_company="Test Company")
		tally = Mock()
		tally.export_collection.side_effect = [
			collection_response(),
			collection_response("<LEDGER NAME='Sales'><AFFECTSSTOCK>No</AFFECTSSTOCK></LEDGER>"),
		]

		with self.assertRaisesRegex(BridgeRequestError, "Enable Inventory values are affected"):
			InventorySalesVoucherProfile().deliver(document, config, tally)
		tally.import_xml.assert_not_called()
		tally.import_json.assert_not_called()

	def test_new_sales_ledger_and_units_use_inventory_safe_master_requests(self):
		document = sample_order()
		config = BridgeConfig(target_id="target-1", tally_company="Test Company")
		tally = Mock()
		tally.export_collection.side_effect = [
			collection_response(), collection_response(), collection_response(),
			master_readbacks()[0], saved_voucher(document),
		]
		tally.import_xml.return_value = tally.import_json.return_value = XMLImportResult(success=True)

		self.assertEqual(InventorySalesVoucherProfile().deliver(document, config, tally), "42")

		unit_request = ET.fromstring(tally.import_xml.call_args_list[0].args[0])
		self.assertEqual(unit_request.findtext(".//REPORTNAME"), "All Masters")
		self.assertEqual(unit_request.findtext(".//UNIT/NAME"), "Nos")
		general = tally.import_json.call_args_list[0].args[0]["tallymessage"]
		ledgers = {row["name"]: row["affectsstock"] for row in general if row["metadata"]["type"] == "Ledger"}
		self.assertEqual(ledgers, {"Customer One": False, "Sales": True, "Output IGST": False})

	def test_inspection_reads_stock_allocations_by_number_and_date(self):
		document = dict(sample_order(), name="DN-FULL")
		tally = Mock()
		tally.export_collection.return_value = saved_voucher(document, date="20260701")

		result = inspect_voucher(tally, "Test Company", "DN-FULL", "2026-07-01", "Sales")

		request = ET.fromstring(tally.export_collection.call_args.args[0])
		self.assertEqual(request.findtext("./HEADER/TYPE"), "Collection")
		self.assertEqual(request.findtext(".//SVFROMDATE"), "20260701")
		self.assertEqual(result["master_id"], "42")
		self.assertEqual(result["stock_lines"], [{
			"item": "Item One", "actual_quantity": "2.000 Nos", "billed_quantity": "2 Nos",
			"godowns": ["Stores"],
		}])

class TestTallyCollectionGateway(TestCase):
	def test_collection_parser_removes_invalid_tally_control_references(self):
		payload = (
			"<ENVELOPE><GROUP><NAME>A&#4;B&#x04;C\x04D</NAME>"
			"<PARENT>Valid&#9;Tab</PARENT></GROUP></ENVELOPE>"
		)
		record = parse_collection_export(payload, ("GROUP",))[0]

		self.assertEqual(record["name"], "ABCD")
		self.assertEqual(record["parent"], "Valid\tTab")

	def test_collection_parser_retains_attribute_only_record_names(self):
		payload = (
			"<ENVELOPE><DATA><COLLECTION>"
			'<UNIT NAME="14 Pkg"></UNIT>'
			"</COLLECTION></DATA></ENVELOPE>"
		)
		record = parse_collection_export(payload, ("UNIT",))[0]

		self.assertEqual(record["_name"], "14 Pkg")
		self.assertEqual(record["_xml_tag"], "UNIT")

	def test_collection_parser_accepts_undeclared_tally_udf_tags(self):
		payload = (
			"<ENVELOPE><VOUCHER><UDF:_UDF_123.LIST>"
			"<UDF:_UDF_123>Value</UDF:_UDF_123>"
			"</UDF:_UDF_123.LIST></VOUCHER></ENVELOPE>"
		)
		record = parse_collection_export(payload, ("VOUCHER",))[0]

		self.assertEqual(record["udf_udf_123_list"]["udf_udf_123"], "Value")

	def test_built_in_registry_supports_both_sync_directions(self):
		profiles = {profile["key"]: profile for profile in AgentProfileRegistry().metadata()}

		self.assertIn("erpnext_to_tally", profiles["inventory_sales_voucher_v1"]["directions"])
		self.assertIn("tally_to_erpnext", profiles["tally_masters_v1"]["directions"])
		self.assertIn("tally_to_erpnext", profiles["tally_vouchers_v1"]["directions"])
		self.assertIn("tally_to_erpnext", profiles["tally_ledger_mirror_v1"]["directions"])

	def test_inline_collection_request_needs_no_installed_tdl(self):
		request = build_collection_export(
			"Tally Company",
			"ETControlCentreUnits",
			"Unit",
			("Name", "DecimalPlaces", "AlterID"),
		)
		root = ET.fromstring(request)

		self.assertEqual(root.findtext(".//SVCURRENTCOMPANY"), "Tally Company")
		self.assertEqual(root.findtext(".//COLLECTION/TYPE"), "Unit")
		self.assertEqual(
			[element.text for element in root.findall(".//NATIVEMETHOD")],
			["Name", "DecimalPlaces", "AlterID"],
		)

	def test_collection_request_supports_period_variables(self):
		request = build_collection_export(
			"Tally Company",
			"ETLedgers",
			"Ledger",
			("Name", "ClosingBalance"),
			static_variables={"SVFROMDATE": "20260331", "SVTODATE": "20260331"},
		)
		root = ET.fromstring(request)

		self.assertEqual(root.findtext(".//SVFROMDATE"), "20260331")
		self.assertEqual(root.findtext(".//SVTODATE"), "20260331")

	def test_tally_balances_are_normalized_to_debit_minus_credit(self):
		self.assertEqual(tally_balance("-125.50"), 125.5)
		self.assertEqual(tally_balance("125.50 Cr"), -125.5)
		self.assertEqual(tally_balance("125.50 Dr"), 125.5)

	def test_ledger_mirror_offers_previous_day_closing_as_opening_first(self):
		groups = """
		<ENVELOPE><BODY><DATA><COLLECTION>
		<GROUP NAME="Cash-in-Hand"><PARENT>Current Assets</PARENT></GROUP>
		</COLLECTION></DATA></BODY></ENVELOPE>
		"""
		ledgers = """
		<ENVELOPE><BODY><DATA><COLLECTION>
		<LEDGER NAME="Cash"><PARENT>Cash-in-Hand</PARENT><CLOSINGBALANCE>-125.50</CLOSINGBALANCE>
		<GUID>cash-guid</GUID><ALTERID>7</ALTERID></LEDGER>
		</COLLECTION></DATA></BODY></ENVELOPE>
		"""
		tally = Mock()
		tally.export_collection.side_effect = [groups, ledgers]
		with tempfile.TemporaryDirectory() as directory:
			config = BridgeConfig(
				frappe_url="https://erp.example.com",
				api_key="key",
				api_secret="secret",
				erpnext_company="ERP Company",
				target_id="target-1",
				tally_company="Tally Company",
				flow_name="test.ledger_mirror",
				runtime_directory=directory,
			)
			records = TallyLedgerMirrorProfile().collect(
				config,
				tally,
				20,
				{"fiscal_year_start": "2026-04-01"},
			)

		self.assertEqual(len(records), 1)
		self.assertEqual(records[0]["kind"], "opening_balance")
		self.assertEqual(records[0]["posting_date"], "2026-04-01")
		self.assertEqual(records[0]["snapshot_date"], "2026-03-31")
		self.assertEqual(records[0]["balance"], 125.5)
		ledger_request = ET.fromstring(tally.export_collection.call_args_list[1].args[0])
		self.assertEqual(ledger_request.findtext(".//SVFROMDATE"), "20260331")
		self.assertEqual(ledger_request.findtext(".//SVTODATE"), "20260331")

	def test_collection_response_preserves_nested_voucher_entries(self):
		response = """
		<ENVELOPE><BODY><DATA><COLLECTION>
		<VOUCHER NAME="SAL-1"><MASTERID>42</MASTERID><ALTERID>9</ALTERID>
		<VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><DATE>20260904</DATE>
		<PARTYLEDGERNAME>Customer One</PARTYLEDGERNAME>
		<ALLLEDGERENTRIES.LIST><LEDGERNAME>Customer One</LEDGERNAME><AMOUNT>-118</AMOUNT></ALLLEDGERENTRIES.LIST>
		<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Item One</STOCKITEMNAME><BILLEDQTY>2 Nos</BILLEDQTY><RATE>50/Nos</RATE><AMOUNT>100</AMOUNT></ALLINVENTORYENTRIES.LIST>
		</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>
		"""
		raw = parse_collection_export(response, ("VOUCHER",))[0]
		voucher = normalize_voucher(raw)

		self.assertEqual(voucher["voucher_number"], "SAL-1")
		self.assertEqual(voucher["date"], "2026-09-04")
		self.assertEqual(voucher["ledger_entries"][0]["amount"], -118)
		self.assertEqual(voucher["inventory_entries"][0]["item"], "Item One")

	def test_master_classification_uses_tally_group_ancestry(self):
		groups = {
			"retail customers": {"name": "Retail Customers", "parent": "Sundry Debtors"},
			"sundry debtors": {"name": "Sundry Debtors", "parent": "Primary"},
		}
		record = normalize_master(
			"ledger",
			{
				"_name": "Customer One",
				"parent": "Retail Customers",
				"alter_id": "7",
				"guid": "guid-1",
			},
			groups,
		)

		self.assertEqual(record["kind"], "customer")
		self.assertEqual(record["primary_group"], "Sundry Debtors")

	def test_inbound_checkpoint_advances_only_after_erpnext_success(self):
		response = """
		<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER NAME="SAL-1">
		<MASTERID>42</MASTERID><ALTERID>9</ALTERID><GUID>guid-1</GUID>
		<VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><DATE>20260904</DATE>
		</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>
		"""
		tally = Mock()
		tally.export_collection.return_value = response
		with tempfile.TemporaryDirectory() as directory:
			config = BridgeConfig(
				frappe_url="https://erp.example.com",
				api_key="key",
				api_secret="secret",
				erpnext_company="ERP Company",
				target_id="target-1",
				tally_company="Tally Company",
				flow_name="test.inbound",
				runtime_directory=directory,
			)
			profile = TallyVouchersProfile()
			records = profile.collect(config, tally, 20)
			self.assertEqual(len(records), 1)

			profile.acknowledge_collected(config, records, [{"status": "Success"}])
			self.assertEqual(profile.collect(config, tally, 20), [])

	def test_ledger_mirror_excludes_vouchers_created_by_rapl_outbound_flow(self):
		response = """
		<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER NAME="SINV-1">
		<MASTERID>42</MASTERID><ALTERID>9</ALTERID><GUID>guid-1</GUID>
		<VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><DATE>20260904</DATE>
		<NARRATION>[ExpressTallyOrigin:raplbaddi.sales_invoices_to_tally]</NARRATION>
		</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>
		"""
		tally = Mock()
		tally.export_collection.return_value = response
		with tempfile.TemporaryDirectory() as directory:
			config = BridgeConfig(
				frappe_url="https://erp.example.com",
				api_key="key",
				api_secret="secret",
				erpnext_company="ERP Company",
				target_id="target-1",
				tally_company="Tally Company",
				flow_name="test.ledger_mirror",
				runtime_directory=directory,
			)
			records = TallyLedgerMirrorProfile()._vouchers(
				config,
				tally,
				"2026-04-01",
				"2026-09-07",
				{},
				{"excluded_origins": ["raplbaddi.sales_invoices_to_tally"]},
			)

		self.assertEqual(records, [])

	def test_mutually_exclusive_accounting_imports_are_rejected(self):
		with self.assertRaisesRegex(ValueError, "cannot run together"):
			validate_exclusive_flows(
				[
					{"key": "standard", "exclusive_group": "tally_accounting_inbound"},
					{"key": "mirror", "exclusive_group": "tally_accounting_inbound"},
				]
			)


class TestSyncService(TestCase):
	def setUp(self):
		self.config = BridgeConfig(
			frappe_url="https://erp.example.com",
			api_key="key",
			api_secret="secret",
			erpnext_company="ERP Company",
			target_id="target-1",
			tally_company="Tally Company",
			flow_name="srv.sales_documents_to_tally",
		)

	def test_company_mismatch_stops_before_fetch(self):
		frappe_client = Mock()
		tally_client = Mock()
		tally_client.get_current_company.return_value = "Wrong Company"
		tally_client.get_logical_function.return_value = True
		service = SyncService(self.config, frappe_client, tally_client)

		result = service.sync_once()

		self.assertIn("company mismatch", result.error)
		frappe_client.get_unsynced_documents.assert_not_called()

	def test_success_is_acknowledged_only_after_all_imports(self):
		frappe_client = Mock()
		frappe_client.get_unsynced_documents.return_value = {
			"schema_version": 1,
			"flow": "srv.sales_documents_to_tally",
			"agent_profile": "inventory_sales_voucher_v1",
			"documents": [sample_order()],
		}
		tally_client = Mock()
		tally_client.get_current_company.return_value = "Tally Company"
		tally_client.get_logical_function.return_value = True
		tally_client.import_json.return_value = XMLImportResult(success=True, altered=1)
		tally_client.export_collection.side_effect = [
			collection_response(), *master_readbacks(), saved_voucher(sample_order()),
		]
		tally_client.import_xml.return_value = XMLImportResult(
			success=True, created=1, last_voucher_id="42"
		)
		service = SyncService(self.config, frappe_client, tally_client)

		result = service.sync_once()

		self.assertEqual(result.succeeded, 1)
		self.assertEqual(tally_client.import_json.call_count, 2)
		tally_client.import_xml.assert_called_once()
		acknowledgement = frappe_client.acknowledge.call_args.args[1][0]
		self.assertEqual(acknowledgement["status"], "Success")
		self.assertEqual(acknowledgement["tally_voucher_id"], "42")

	def test_created_voucher_with_missing_stock_is_acknowledged_as_failed(self):
		document = dict(sample_order(), source_doctype="Delivery Note", name="DN-FULL")
		frappe_client = Mock()
		frappe_client.get_unsynced_documents.return_value = {
			"schema_version": 1,
			"flow": self.config.flow_name,
			"agent_profile": "inventory_sales_voucher_v1",
			"documents": [document, dict(document, name="DN-NEXT")],
		}
		tally = Mock()
		tally.get_current_company.return_value = self.config.tally_company
		tally.import_xml.return_value = XMLImportResult(success=True, created=1, last_voucher_id="42")
		tally.export_collection.side_effect = [
			collection_response(), *master_readbacks(), saved_voucher(document, stock=False),
		]

		result = SyncService(self.config, frappe_client, tally).sync_once()

		self.assertEqual((result.succeeded, result.failed, result.skipped), (0, 1, 1))
		tally.import_xml.assert_called_once()
		ack = frappe_client.acknowledge.call_args.args[1][0]
		self.assertEqual(ack["status"], "Failed")
		self.assertIn("did not retain the expected stock items", ack["error"])
		self.assertEqual(ack["target_reference"], "")

	def test_educational_date_override_preserves_original_date_in_narration(self):
		frappe_client = Mock()
		frappe_client.get_unsynced_documents.return_value = {
			"schema_version": 1,
			"flow": "srv.sales_documents_to_tally",
			"agent_profile": "inventory_sales_voucher_v1",
			"documents": [sample_order()],
		}
		tally_client = Mock()
		tally_client.get_current_company.return_value = "Tally Company"
		tally_client.get_logical_function.return_value = True
		tally_client.import_json.return_value = XMLImportResult(success=True, altered=1)
		tally_client.export_collection.side_effect = [
			collection_response(), *master_readbacks(),
			saved_voucher(sample_order(), master_id="43", date="20260801"),
		]
		tally_client.import_xml.return_value = XMLImportResult(
			success=True, created=1, last_voucher_id="43"
		)
		config = replace(self.config, voucher_date_override="2026-08-01")

		result = SyncService(config, frappe_client, tally_client).sync_once()

		self.assertEqual(result.succeeded, 1)
		voucher = ET.fromstring(tally_client.import_xml.call_args.args[0]).find(".//VOUCHER")
		self.assertEqual(voucher.findtext("DATE"), "20260801")
		self.assertIn("original date 2026-08-28", voucher.findtext("NARRATION"))

	def test_unknown_agent_profile_is_rejected_before_import(self):
		frappe_client = Mock()
		frappe_client.get_unsynced_documents.return_value = {
			"schema_version": 1,
			"flow": "srv.sales_documents_to_tally",
			"agent_profile": "purchase_voucher_v1",
			"documents": [sample_order()],
		}
		tally_client = Mock()
		tally_client.get_current_company.return_value = "Tally Company"
		tally_client.get_logical_function.return_value = True

		result = SyncService(self.config, frappe_client, tally_client).sync_once()

		self.assertIn("Unsupported Tally agent profile", result.error)
		tally_client.import_json.assert_not_called()

	def test_inbound_profile_collects_and_sends_records_to_erpnext(self):
		class ExampleInboundProfile(AgentProfile):
			key = "example_inbound_v1"

			def collect(self, config, tally_client, limit, options=None):
				return [
					{
						"name": "TALLY-1",
						"voucher_type": options["voucher_type"],
						"fiscal_year_start": options["fiscal_year_start"],
					}
				]

		frappe_client = Mock()
		frappe_client.receive.return_value = {"results": [{"status": "Success"}]}
		tally_client = Mock()
		tally_client.get_current_company.return_value = "Tally Company"
		config = replace(self.config, flow_options={"test.inbound": {"voucher_type": "Receipt"}})
		profiles = AgentProfileRegistry([ExampleInboundProfile])

		result = SyncService(config, frappe_client, tally_client, profiles).sync_flow(
			"test.inbound",
			"tally_to_erpnext",
			"example_inbound_v1",
			default_options={"voucher_type": "Payment", "fiscal_year_start": "2026-04-01"},
		)

		self.assertEqual(result.fetched, 1)
		self.assertEqual(result.succeeded, 1)
		frappe_client.receive.assert_called_once_with(
			config,
			"test.inbound",
			[
				{
					"name": "TALLY-1",
					"voucher_type": "Receipt",
					"fiscal_year_start": "2026-04-01",
				}
			],
		)

	def test_outbound_preview_is_read_only_and_summarized(self):
		frappe_client = Mock()
		frappe_client.get_unsynced_documents.return_value = {
			"schema_version": 1,
			"flow": "srv.sales_documents_to_tally",
			"documents": [sample_order()],
		}
		tally_client = Mock()
		tally_client.get_current_company.return_value = "Tally Company"

		result = SyncService(self.config, frappe_client, tally_client).preview_flow(
			"srv.sales_documents_to_tally", "erpnext_to_tally", limit=10
		)

		self.assertEqual(result["count"], 1)
		self.assertEqual(result["records"][0]["source"], "SAL-ORD-2026-00001")
		frappe_client.acknowledge.assert_not_called()


class TestFrappeFlowClient(TestCase):
	def setUp(self):
		self.config = BridgeConfig(
			frappe_url="https://erp.example.com",
			api_key="key",
			api_secret="secret",
			erpnext_company="ERP Company",
			target_id="target-1",
			tally_company="Tally Company",
			flow_name="srv.sales_documents_to_tally",
		)
		self.client = FrappeClient("https://erp.example.com", "key", "secret")
		self.client.request = Mock(return_value={})

	def test_client_uses_the_bundled_ca_for_https(self):
		from express_tally.bridge.clients import DEFAULT_CA_BUNDLE

		self.assertTrue(DEFAULT_CA_BUNDLE.is_file())
		self.assertIsNotNone(self.client.ssl_context)
		self.assertGreater(self.client.ssl_context.cert_store_stats()["x509_ca"], 0)

	def test_client_uses_the_framework_api(self):
		config = replace(
			self.config,
			to_date="2026-08-31",
		)

		self.client.get_unsynced_documents(config)
		path = self.client.request.call_args.args[1]
		params = self.client.request.call_args.args[2]
		self.assertEqual(path, "/api/method/express_tally.framework.api.pull")
		self.assertEqual(params["flow"], "srv.sales_documents_to_tally")
		self.assertEqual(params["to_date"], "2026-08-31")

		self.client.acknowledge(config, [{"request_id": "request-1"}])
		path = self.client.request.call_args.args[1]
		data = self.client.request.call_args.args[2]
		self.assertEqual(path, "/api/method/express_tally.framework.api.acknowledge")
		self.assertEqual(data["company"], "ERP Company")
		self.assertEqual(data["flow"], "srv.sales_documents_to_tally")

	def test_client_fetches_flow_configuration_and_diagnostics(self):
		self.client.get_flow_configuration(self.config, "srv.sales_documents_to_tally")
		self.assertEqual(
			self.client.request.call_args.args[1],
			"/api/method/express_tally.framework.api.get_configuration",
		)

		self.client.get_flow_diagnostics(self.config, "srv.sales_documents_to_tally", 75)
		self.assertEqual(
			self.client.request.call_args.args[1],
			"/api/method/express_tally.framework.api.get_diagnostics",
		)
		self.assertEqual(self.client.request.call_args.args[2]["limit"], 75)


class TestBridgeHTTPServer(TestCase):
	def test_click_returns_before_background_sync_finishes(self):
		entered = threading.Event()
		release = threading.Event()
		service = Mock()

		def slow_sync(limit=None):
			entered.set()
			release.wait(2)
			return SyncSummary(fetched=1, succeeded=1)

		service.sync_once.side_effect = slow_sync
		server = BridgeHTTPServer(("127.0.0.1", 0), service)
		server_thread = threading.Thread(target=server.serve_forever, daemon=True)
		server_thread.start()
		base_url = f"http://127.0.0.1:{server.server_port}"
		try:
			with urllib.request.urlopen(f"{base_url}/sync", timeout=1) as response:
				payload = json.loads(response.read())
			self.assertEqual(response.status, 202)
			self.assertTrue(payload["started"])
			self.assertTrue(entered.wait(1))

			with urllib.request.urlopen(f"{base_url}/sync", timeout=1) as response:
				second_payload = json.loads(response.read())
			self.assertFalse(second_payload["started"])

			with urllib.request.urlopen(f"{base_url}/sync-status", timeout=1) as response:
				status = json.loads(response.read())
			self.assertTrue(status["running"])
		finally:
			release.set()
			server.shutdown()
			server.server_close()
			server_thread.join(2)

	def test_control_centre_serves_ui_and_masks_secret(self):
		with tempfile.TemporaryDirectory() as directory:
			config_path = Path(directory) / "tally-bridge.json"
			ConfigStore(config_path).update(
				{
					"frappe_url": "https://erp.example.com",
					"api_key": "key",
					"api_secret": "secret",
					"erpnext_company": "ERP Company",
					"target_id": "target-1",
					"tally_company": "Tally Company",
					"enabled_flows": ["test.outbound"],
				}
			)
			controller = ControlCentre(config_path)
			web_root = Path(__file__).parents[1] / "bridge" / "web"
			server = BridgeHTTPServer(("127.0.0.1", 0), controller, web_root=web_root)
			server_thread = threading.Thread(target=server.serve_forever, daemon=True)
			server_thread.start()
			base_url = f"http://127.0.0.1:{server.server_port}"
			try:
				with urllib.request.urlopen(f"{base_url}/", timeout=1) as response:
					self.assertIn(b"Express Tally Control Centre", response.read())
				with urllib.request.urlopen(f"{base_url}/api/v1/config", timeout=1) as response:
					config = json.loads(response.read())
				self.assertEqual(config["api_secret"], SECRET_MASK)
			finally:
				server.shutdown()
				server.server_close()
				server_thread.join(2)


class TestConfigStore(TestCase):
	def test_first_run_settings_can_be_saved_before_flow_selection(self):
		with tempfile.TemporaryDirectory() as directory:
			store = ConfigStore(Path(directory) / "tally-bridge.json")
			self.assertEqual(store.load().frappe_url, "")

			stored = store.update(
				{
					"frappe_url": "https://erp.example.com",
					"api_key": "key",
					"api_secret": "secret",
					"erpnext_company": "ERP Company",
					"target_id": "target-1",
					"tally_company": "Tally Company",
				}
			)

			self.assertEqual(stored.selected_flows, ())
			self.assertEqual(stored.public_dict()["api_secret"], SECRET_MASK)
			store.update({"api_secret": SECRET_MASK, "enabled_flows": ["test.outbound"]})
			self.assertEqual(store.load().api_secret, "secret")
			self.assertEqual(store.load().selected_flows, ("test.outbound",))

	def test_master_sync_settings_are_configurable_and_validated(self):
		with tempfile.TemporaryDirectory() as directory:
			store = ConfigStore(Path(directory) / "tally-bridge.json")
			stored = store.update(
				{
					"frappe_url": "https://erp.example.com",
					"api_key": "key",
					"api_secret": "secret",
					"erpnext_company": "ERP Company",
					"target_id": "target-1",
					"tally_company": "Tally Company",
					"customer_parent": "Trade Debtors",
					"supplier_parent": "Trade Creditors",
					"master_batch_size": 500,
					"ca_bundle": "C:/certs/ca.pem",
					"verify_tls": False,
				}
			)

			self.assertEqual(stored.customer_parent, "Trade Debtors")
			self.assertEqual(stored.supplier_parent, "Trade Creditors")
			self.assertEqual(stored.master_batch_size, 500)
			self.assertEqual(stored.ca_bundle, "C:/certs/ca.pem")
			self.assertFalse(stored.verify_tls)
			with self.assertRaises(ValueError):
				store.update({"master_batch_size": 0})
