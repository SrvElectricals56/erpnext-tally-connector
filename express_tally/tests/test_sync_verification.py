import json
import tempfile
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from express_tally.bridge import auto_push
from express_tally.bridge.clients import BridgeRequestError
from express_tally.bridge.collection_gateway import parse_collection_export
from express_tally.bridge.config import BridgeConfig
from express_tally.bridge.godown_forward import GodownForwardSync
from express_tally.bridge.inbound_profiles import CheckpointStore
from express_tally.bridge.inbound_profiles.base import IncrementalTallyProfile
from express_tally.bridge.json_gateway import parse_import_response as parse_json_import
from express_tally.bridge.master_sync import MasterSyncService
from express_tally.bridge.xml_gateway import parse_import_response as parse_xml_import


class TestGatewayVerification(TestCase):
	def test_status_without_import_counters_is_not_success(self):
		self.assertFalse(parse_xml_import("<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER></ENVELOPE>").success)
		self.assertFalse(parse_json_import({"status": "1", "data": {"import_result": {}}}).success)
		self.assertEqual(parse_xml_import("<RESPONSE>Unknown Request</RESPONSE>").message, "Unknown Request")
		self.assertFalse(parse_xml_import("<RESPONSE><CREATED>invalid</CREATED><ALTERED>1</ALTERED></RESPONSE>").success)

	def test_export_errors_stop_consumers_that_did_not_opt_into_strict_parsing(self):
		with self.assertRaisesRegex(ValueError, "Unknown Request"):
			parse_collection_export("<RESPONSE>Unknown Request</RESPONSE>", ("VOUCHER",))
		self.assertEqual(
			parse_collection_export("<ENVELOPE><CMPINFO><LEDGER>25</LEDGER></CMPINFO></ENVELOPE>", ("LEDGER",)),
			[],
		)


class TestInboundCheckpointGaps(TestCase):
	def test_hierarchy_can_send_newer_parent_without_skipping_older_child(self):
		parent = {"_tally_type": "group", "_tally_key": "parent", "_tally_alter_id": 42, "_tally_depth": 0}
		child = {"_tally_type": "group", "_tally_key": "child", "_tally_alter_id": 10, "_tally_depth": 1}
		with tempfile.TemporaryDirectory() as directory:
			config = BridgeConfig(target_id="target", tally_company="Company", runtime_directory=directory)
			profile = IncrementalTallyProfile()
			first = profile._pending(config, [child, parent], 1)
			self.assertEqual(first, [parent])
			profile.acknowledge_collected(config, first, [{"source": "parent", "status": "Success"}])
			self.assertLess(profile._checkpoint_store(config).get("target:Company", "group"), 10)
			# A fresh process has the same pending child and does not resend the parent.
			profile = IncrementalTallyProfile()
			second = profile._pending(config, [child, parent], 1)
			self.assertEqual(second, [child])
			profile.acknowledge_collected(config, second, [{"source": "child", "status": "Success"}])
			self.assertEqual(profile._checkpoint_store(config).get("target:Company", "group"), 42)

	def test_reordered_acknowledgements_preserve_failed_older_record(self):
		older = {"_tally_type": "voucher", "_tally_key": "old", "_tally_alter_id": 10}
		newer = {"_tally_type": "voucher", "_tally_key": "new", "_tally_alter_id": 11}
		with tempfile.TemporaryDirectory() as directory:
			config = BridgeConfig(runtime_directory=directory)
			profile = IncrementalTallyProfile()
			batch = profile._pending(config, [older, newer], 2)
			profile.acknowledge_collected(config, batch, [
				{"source": "new", "source_alter_id": 11, "status": "Success"},
				{"source": "old", "source_alter_id": 10, "status": "Failed"},
			])
			self.assertEqual(profile._pending(config, [older, newer], 2), [older])
			with self.assertRaisesRegex(ValueError, "one acknowledgement per"):
				profile.acknowledge_collected(config, [older], [])


	def test_reset_includes_scoped_checkpoints_and_leaves_other_companies(self):
		with tempfile.TemporaryDirectory() as directory:
			store = CheckpointStore(directory)
			store.advance("target:Company:payments", "voucher", 20)
			store.advance("target:Company:native:1234567890abcdef", "voucher", 30)
			store.advance("target:Company:Other", "voucher", 40)
			self.assertTrue(store.reset("target:Company", include_scopes=True))
			self.assertEqual(store.get("target:Company:payments", "voucher"), 0)
			self.assertEqual(store.get("target:Company:native:1234567890abcdef", "voucher"), 0)
			self.assertEqual(store.get("target:Company:Other", "voucher"), 40)


class TestStockPushCursor(TestCase):
	def test_forward_sales_uses_readable_narration_and_retains_source_reference(self):
		tally = Mock()
		tally.import_xml.return_value = SimpleNamespace(success=True, created=1)
		runner = GodownForwardSync(Mock(), tally, SimpleNamespace(tally_company="Tally", target_id="test"))
		runner.check_target = Mock()
		runner.assert_stock_available = Mock()
		payload = {
			"name": "DN-1", "source_doctype": "Delivery Note", "voucher_type": "Sales",
			"reference": "DN-1", "transaction_date": "2026-04-01", "operation": "Create",
			"customer": {"name": "Customer"}, "grand_total": "50", "sales_ledger": "Sale",
			"items": [{"item_code": "I-1", "stock_uom": "PC", "stock_qty": "2", "rate": "25",
				"amount": "50", "warehouse": "Stores"}], "taxes": [], "is_invoice": True,
		}
		saved = {"masterid": "12", "reference": "DN-1", "narration": "Delivery Note DN-1",
			"ledgerentries_list": [{"ledgername": "Customer", "amount": "-50"},
				{"ledgername": "Sale", "amount": "50"}]}
		with patch("express_tally.bridge.godown_forward.read_vouchers", side_effect=[[], [saved]]), \
				patch("express_tally.bridge.godown_forward.verify_voucher", return_value="12") as verify:
			self.assertEqual(runner.deliver(payload), "12")
		voucher = ET.fromstring(tally.import_xml.call_args.args[0]).find(".//VOUCHER")
		self.assertEqual(voucher.findtext("NARRATION"), "Delivery Note DN-1")
		self.assertEqual(voucher.findtext("REFERENCE"), "DN-1")
		self.assertEqual(verify.call_args.args[2], "Delivery Note DN-1")
		with patch("express_tally.bridge.godown_forward.read_vouchers", return_value=[
			{"reference": "DN-1", "vouchertypename": "Godown Out", "iscancelled": "Yes"}, saved,
		]), patch("express_tally.bridge.godown_forward.verify_voucher", return_value="12"):
			self.assertEqual(runner.deliver(payload), "12")
		tally.import_xml.assert_called_once()

	def test_godown_forward_only_selects_new_submitted_documents(self):
		erp = Mock()
		erp.request.return_value = {"data": []}
		runner = GodownForwardSync(erp, Mock(), SimpleNamespace(
			tally_company="Tally", erp_company="ERP", since="2026-04-01 10:00:00",
		))
		self.assertEqual(list(runner.eligible("Stock Entry", {"stock_entry_type": "Godown In"})), [])
		filters = json.loads(erp.request.call_args.args[2]["filters"])
		self.assertEqual(filters["creation"], [">", "2026-04-01 10:00:00"])
		self.assertEqual(filters["posting_date"][1][0], "2026-04-01")
		self.assertEqual((filters["company"], filters["docstatus"], filters["stock_entry_type"]), ("ERP", 1, "Godown In"))

	def test_godown_in_posts_standard_purchase_at_invoice_values(self):
		tally = Mock()
		tally.import_xml.return_value = SimpleNamespace(success=True, created=1)
		runner = GodownForwardSync(Mock(), tally, SimpleNamespace(tally_company="Tally", target_id="test"))
		runner.check_target = Mock()
		runner.assert_stock_available = Mock()
		runner.erp_company = {"default_currency": "INR"}
		runner.ledgers = {"Supplier": {"parent": "Sundry Creditors"},
			"Purchases": {"parent": "Purchase Accounts", "affectsstock": "Yes"}}
		runner.accounts = {"input gst": {("Input GST", "")}}
		runner.suppliers = {"supp": {("Supplier", "")}}
		runner.items = {"i-1": {("Tally Item", "PC")}}
		runner.godowns = {"stores - se": {("Stores", "")}}
		runner.document = Mock(return_value={
			"name": "PINV-1", "company": "ERP", "docstatus": 1, "currency": "INR",
			"posting_date": "2026-12-05", "supplier": "SUPP", "bill_no": "SUP-235",
			"items": [{"item_code": "I-1", "stock_uom": "PC", "stock_qty": 2, "base_net_amount": 100}],
			"taxes": [{"account_head": "Input GST", "base_tax_amount_after_discount_amount": 18}],
			"base_grand_total": 118,
		})
		doc = {
			"name": "STE-1", "doctype": "Stock Entry", "company": "ERP", "stock_entry_type": "Godown In",
			"posting_date": "2026-12-05", "custom_purchase_invoice": "PINV-1",
			"items": [{"item_code": "I-1", "stock_uom": "PC", "transfer_qty": 2,
				"t_warehouse": "Stores - SE", "basic_rate": 1}],
		}
		payload = runner.purchase(doc)
		runner.document.assert_called_once_with("Purchase Invoice", "PINV-1")
		saved = {"masterid": "21", "reference": "PINV-1", "narration": "Stock Entry STE-1",
			"vouchertypename": "Purchase", "date": "20261205",
			"ledgerentries_list": [{"ledgername": "Supplier", "amount": "118"},
				{"ledgername": "Purchases", "amount": "-100"}, {"ledgername": "Input GST", "amount": "-18"}],
			"allinventoryentries_list": [{"stockitemname": "Tally Item", "actualqty": "2 PC",
				"billedqty": "2 PC", "godownname": "Stores", "isdeemedpositive": "Yes"}]}
		with patch("express_tally.bridge.godown_forward.read_vouchers", side_effect=[[], [saved], [saved]]):
			self.assertEqual(runner.deliver(payload), "21")
			self.assertEqual(runner.deliver(payload), "21")
		tally.import_xml.assert_called_once()
		runner.assert_stock_available.assert_not_called()
		voucher = ET.fromstring(tally.import_xml.call_args.args[0]).find(".//VOUCHER")
		self.assertEqual(voucher.findtext("VOUCHERTYPENAME"), "Purchase")
		self.assertEqual(voucher.findtext("PARTYLEDGERNAME"), "Supplier")
		self.assertEqual(voucher.findtext("LEDGERENTRIES.LIST/BILLALLOCATIONS.LIST/NAME"), "SUP-235")
		line = voucher.find("ALLINVENTORYENTRIES.LIST")
		self.assertEqual(line.findtext("ISDEEMEDPOSITIVE"), "Yes")
		self.assertEqual(line.findtext("BATCHALLOCATIONS.LIST/GODOWNNAME"), "Stores")
		self.assertEqual(line.findtext("ACCOUNTINGALLOCATIONS.LIST/AMOUNT"), "-100.00")
		with patch("express_tally.bridge.godown_forward.read_vouchers", return_value=[
			{"reference": "STE-1", "vouchertypename": "Material In"},
		]), self.assertRaisesRegex(BridgeRequestError, "Reconcile"):
			runner.deliver(payload)
		tally.import_xml.assert_called_once()

	def test_godown_in_without_invoice_is_held(self):
		erp = Mock()
		runner = GodownForwardSync(erp, Mock(), SimpleNamespace(tally_company="Tally"))
		with self.assertRaisesRegex(BridgeRequestError, "linked Purchase Invoice"):
			runner.purchase({"stock_entry_type": "Godown In"})
		erp.request.assert_not_called()

	def test_stock_push_resolves_existing_masters_from_erpnext_ids(self):
		tally = Mock()
		tally.export_collection.side_effect = [
			"""<ENVELOPE><STOCKITEM NAME="Tally Item"><BASEUNITS>PC</BASEUNITS>
			<LANGUAGENAME.LIST><NAME.LIST><NAME>Tally Item</NAME><NAME>ERPNext:Item:I-1</NAME>
			</NAME.LIST></LANGUAGENAME.LIST></STOCKITEM></ENVELOPE>""",
			"""<ENVELOPE><GODOWN NAME="Stores"><LANGUAGENAME.LIST><NAME.LIST>
			<NAME>ERPNext:Warehouse:Stores - SE</NAME></NAME.LIST></LANGUAGENAME.LIST></GODOWN></ENVELOPE>""",
		]
		items = auto_push.stock_master_index(tally, "Tally", "Stock Item", "STOCKITEM", "Item")
		godowns = auto_push.stock_master_index(tally, "Tally", "Godown", "GODOWN", "Warehouse")
		document = {"name": "STE-1", "items": [{
			"item_code": "I-1", "item_name": "ERP Display Name", "qty": 2, "uom": "Pc",
			"target_warehouse": "Stores - SE",
		}]}
		mapped = auto_push.map_stock_entry_masters(document, items, godowns)
		line, = mapped["items"]
		self.assertEqual((line["item_name"], line["uom"], line["target_warehouse"]), ("Tally Item", "PC", "Stores"))
		self.assertEqual(document["items"][0]["target_warehouse"], "Stores - SE")
		items["i-1"].add(("Another Item", "PC"))
		with self.assertRaisesRegex(BridgeRequestError, "Expected one Tally stock item"):
			auto_push.map_stock_entry_masters(document, items, godowns)

	def test_warehouse_sync_keeps_erp_identity_out_of_godown_picker(self):
		message = {"name": "Stores", "language name": [{"name": [
			"Stores", "Warehouse B", "Stores - SE", "ERPNext:Warehouse:Stores - SE",
		]}], "narration": "Existing note"}
		MasterSyncService._keep_warehouse_codes_out_of_picker([
			{"key": "warehouses", "tallymessage": [message]},
		])
		self.assertEqual(message["language name"][0]["name"], ["Stores", "Warehouse B"])
		self.assertEqual(message["narration"], "Existing note\nERPNext warehouse: Stores - SE")
		tally = Mock()
		tally.export_collection.return_value = (
			'<ENVELOPE><GODOWN NAME="Stores"><NARRATION>ERPNext warehouse: Stores - SE</NARRATION>'
			'</GODOWN></ENVELOPE>'
		)
		index = auto_push.stock_master_index(tally, "Tally", "Godown", "GODOWN", "Warehouse")
		self.assertEqual(index["stores - se"], {("Stores", "")})

	def test_cursor_stops_at_failed_row_even_when_timestamps_match(self):
		config = BridgeConfig(erpnext_company="ERP", tally_company="Tally", target_id="target")
		tally = Mock()
		tally.get_current_company.return_value = "Tally"
		frappe = Mock()
		stamp = "2026-07-01 08:00:00"
		rows = [{"name": name, "modified": stamp} for name in ("STE-1", "STE-2", "STE-3")]
		frappe.request.side_effect = [
			rows, {**rows[0], "company": "ERP"}, {**rows[1], "company": "ERP"}, {},
		]
		with patch.object(auto_push, "deliver_stock_entry", side_effect=["42", BridgeRequestError("stock missing")]):
			result = auto_push.run_once(config, frappe, tally)
		self.assertEqual(result["Stock Entry"]["delivered"], 1)
		self.assertEqual(result["Stock Entry"]["failed"], ["STE-2: stock missing"])
		method, path, ack = frappe.request.call_args.args
		self.assertEqual((method, path), ("POST", auto_push.ACK_PATH))
		self.assertEqual(json.loads(ack["cursor"]), [stamp, "STE-1"])
		self.assertEqual((ack["company"], ack["target_id"]), ("ERP", "target"))

	def test_stock_journal_rejects_a_transfer_with_the_source_and_destination_swapped(self):
		from express_tally.bridge.common import stable_digest
		from express_tally.bridge.xml_gateway import ImportResult, voucher_remote_id

		config = BridgeConfig(tally_company="Tally", target_id="target")
		document = {
			"name": "STE-1", "doctype": "Stock Entry", "posting_date": "2026-07-01",
			"items": [{
				"item_code": "ITEM-1", "qty": 2, "uom": "Nos", "rate": 25, "amount": 50,
				"source_warehouse": "Stores", "target_warehouse": "Dispatch",
			}],
		}
		payload = auto_push.stock_entry_document(document)
		guid = voucher_remote_id(payload, config.target_id)

		def line(tag, godown):
			return f"""<{tag}.LIST><STOCKITEMNAME>ITEM-1</STOCKITEMNAME>
				<ACTUALQTY>2 Nos</ACTUALQTY><BILLEDQTY>2 Nos</BILLEDQTY>
				<GODOWNNAME>{godown}</GODOWNNAME></{tag}.LIST>"""

		tally = Mock()
		tally.import_xml.return_value = ImportResult(success=True, created=1)
		tally.export_collection.side_effect = [
			"<ENVELOPE><BODY><DATA><COLLECTION/></DATA></BODY></ENVELOPE>",
			f"""<ENVELOPE><VOUCHER><MASTERID>42</MASTERID><GUID>{guid}</GUID>
				<VOUCHERTYPENAME>Stock Journal</VOUCHERTYPENAME><DATE>20260701</DATE>
				<REFERENCE>STE-1</REFERENCE>
				<NARRATION>[ExpressTallyVersion:{stable_digest(payload)}]</NARRATION>
				{line('INVENTORYENTRIESOUT', 'Dispatch')}{line('INVENTORYENTRIESIN', 'Stores')}
				</VOUCHER></ENVELOPE>""",
		]
		with self.assertRaisesRegex(BridgeRequestError, "did not retain InventoryEntriesOut"):
			auto_push.deliver_stock_entry(config, tally, document)
		voucher = ET.fromstring(tally.import_xml.call_args.args[0]).find(".//VOUCHER")
		self.assertEqual(voucher.get("OBJVIEW"), "Consumption Voucher View")
		self.assertEqual(voucher.findtext("PERSISTEDVIEW"), "Consumption Voucher View")
		issue = voucher.find("INVENTORYENTRIESOUT.LIST")
		receipt = voucher.find("INVENTORYENTRIESIN.LIST")
		self.assertEqual((issue.findtext("ISDEEMEDPOSITIVE"), issue.findtext("AMOUNT")), ("No", "50.00"))
		self.assertEqual((receipt.findtext("ISDEEMEDPOSITIVE"), receipt.findtext("AMOUNT")), ("Yes", "-50.00"))
