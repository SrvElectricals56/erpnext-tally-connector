import unittest
import xml.etree.ElementTree as ET
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from express_tally.bridge.clients import BridgeRequestError
from express_tally.bridge.godown_forward import GodownForwardSync
from express_tally.bridge.xml_gateway import build_voucher_import


class TestForwardPurchase(unittest.TestCase):
	def setUp(self):
		self.sync = GodownForwardSync(Mock(), Mock(), SimpleNamespace(tally_company="Tally"))
		self.sync.erp_company = {"default_currency": "INR"}
		self.sync.purchase_party = Mock(return_value="Supplier Ledger")
		self.sync.purchase_payload = Mock()
		self.sync.rows = Mock(return_value=[{"item_code": "SKU", "warehouse": "Stock", "actual_qty": 72}])
		self.source = {"doctype": "Purchase Receipt", "company": "ERP", "name": "PR-1",
			"currency": "INR", "is_return": 0, "items": [{
				"item_code": "SKU", "stock_qty": 72, "stock_uom": "PC", "base_net_amount": 3081.4, "warehouse": "Stock",
			}]}

	def test_purchase_receipt_stock_matches_posted_inventory(self):
		self.sync.purchase_from_supplier_document(self.source)
		self.sync.purchase_payload.assert_called_once_with(self.source, self.source, [
			{"item_code": "SKU", "qty": "72", "amount": "3081.4", "uom": "PC", "target_warehouse": "Stock"},
		], "Supplier Ledger", "PR-1", None)

	def test_rejects_mismatched_stock_ledger(self):
		self.sync.rows.return_value[0]["warehouse"] = "Wrong"
		with self.assertRaisesRegex(BridgeRequestError, "differ from the ERPNext Stock Ledger"):
			self.sync.purchase_from_supplier_document(self.source)
		self.sync.purchase_payload.assert_not_called()

	def test_rejects_invoice_reposting_a_purchase_receipt(self):
		self.source.update(doctype="Purchase Invoice", update_stock=1)
		self.source["items"][0]["purchase_receipt"] = "PR-1"
		with self.assertRaisesRegex(BridgeRequestError, "references a Purchase Receipt"):
			self.sync.purchase_from_supplier_document(self.source)

	def test_zero_purchase_keeps_explicit_zero_accounting_allocations(self):
		doc = {"name": "PR-ZERO", "source_doctype": "Purchase Receipt", "transaction_date": "2026-12-09",
			"operation": "Create", "voucher_type": "Purchase", "is_invoice": True, "supplier": {"name": "Supplier"},
			"purchase_ledger": "Purchase Ac", "grand_total": "0", "taxes": [], "items": [{
				"item_code": "SKU", "stock_qty": "1", "stock_uom": "PC", "rate": "0", "amount": "0",
				"warehouse": "Finished Goods",
			}]}
		xml = ET.fromstring(build_voucher_import(doc, "Durga 2", "target"))
		party = xml.find(".//VOUCHER/LEDGERENTRIES.LIST")
		allocation = xml.find(".//ALLINVENTORYENTRIES.LIST/ACCOUNTINGALLOCATIONS.LIST")
		self.assertEqual((party.findtext("LEDGERNAME"), Decimal(party.findtext("AMOUNT"))), ("Supplier", 0))
		self.assertEqual((allocation.findtext("LEDGERNAME"), Decimal(allocation.findtext("AMOUNT"))), ("Purchase Ac", 0))

	def test_authorized_zero_delivery_uses_a_sales_voucher_with_zero_allocations(self):
		self.sync.settings.zero_value_sales = True
		source = {"name": "DN-ZERO", "doctype": "Delivery Note", "posting_date": "2026-12-10", "base_grand_total": "0"}
		line = {"item_code": "SKU", "stock_qty": "12", "stock_uom": "PC", "rate": "0", "amount": "0",
			"warehouse": "Finished Goods"}
		payload = self.sync.accounting_payload(source, source, [line], "Sales", {
			"customer": {"name": "Customer"}, "sales_ledger": "Sale", "reference": source["name"],
		})
		self.assertTrue(payload["explicit_zero_sales_allocations"])
		xml = ET.fromstring(build_voucher_import(payload, "Durga 2", "target"))
		self.assertEqual(xml.findtext(".//VOUCHER/VOUCHERTYPENAME"), "Sales")
		self.assertEqual(xml.findtext(".//ALLINVENTORYENTRIES.LIST/ACTUALQTY"), "12 PC")
		self.assertEqual(Decimal(xml.findtext(".//ACCOUNTINGALLOCATIONS.LIST/AMOUNT")), 0)
		self.sync.purchase_payload.assert_not_called()
