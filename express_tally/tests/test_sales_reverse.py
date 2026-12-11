import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from express_tally.bridge.clients import BridgeRequestError
from express_tally.bridge.sales_reverse import (
	PURCHASE_SOURCE_FIELD, SOURCE_FIELD, delivery_payload, erp_origin, post_delivery, reverse_source_key,
	reverse_tick, stock_payload,
)


class TestSalesReverse(unittest.TestCase):
	def test_native_cancellation_happens_before_a_reissued_voucher_posts(self):
		sync = Mock()
		sync.settings = SimpleNamespace(company_number="100001", erp_company="ERP")
		fields = [{"fieldtype": "Data", "unique": 1, "no_copy": 1}]
		sync.rows.return_value = fields
		old = {"masterid": "25", "guid": "65adb820-ebc4-4e01-9b71-f1bad4ab0643", "vouchertypename": "Sales",
			"iscancelled": "Yes"}
		new = {**old, "masterid": "26", "guid": "ffadb820-ebc4-4e01-9b71-f1bad4ab0643", "iscancelled": "No"}
		old_document = {"doctype": "Delivery Note", "name": "DN-1", "docstatus": 1}
		order = Mock()
		with (
			patch("express_tally.bridge.sales_reverse.read_vouchers", return_value=[old, new]),
			patch("express_tally.bridge.sales_reverse.read_voucher", return_value=new),
			patch("express_tally.bridge.sales_reverse.linked_reverse_document", side_effect=[old_document, None]),
			patch("express_tally.bridge.sales_reverse.stock_payload", return_value={"doctype": "Delivery Note"}),
			patch("express_tally.bridge.sales_reverse.cancel_linked_erp_document", order.cancel),
			patch("express_tally.bridge.sales_reverse.post_delivery", order.post),
		):
			order.post.return_value = "DN-2"
			self.assertEqual(reverse_tick(sync, "2026-12-10", 20, preview=False, fields=()), [("26", "DN-2")])
			self.assertEqual([entry[0] for entry in order.mock_calls], ["cancel", "post"])
			order.cancel.side_effect = BridgeRequestError("old cancellation failed")
			order.post.reset_mock()
			with patch("express_tally.bridge.sales_reverse.linked_reverse_document", return_value=old_document):
				with self.assertRaisesRegex(BridgeRequestError, "old cancellation failed"):
					reverse_tick(sync, "2026-12-10", 20, preview=False, fields=())
			order.post.assert_not_called()

	def test_erp_cancellation_selects_native_voucher_by_source_key(self):
		from express_tally.bridge.sales_reverse import cancel_tally_source_for_erp

		sync = Mock()
		sync.settings = SimpleNamespace(company_number="100001", erp_company="ERP", reverse_after_master_id=20)
		row = {"masterid": "25", "guid": "65adb820-ebc4-4e01-9b71-f1bad4ab0643", "vouchertypename": "Sales",
			"vouchernumber": "7", "iscancelled": "No"}
		other = {**row, "masterid": "26", "guid": "ffadb820-ebc4-4e01-9b71-f1bad4ab0643"}
		doc = {"doctype": "Delivery Note", "name": "DN-1", "company": "ERP", "docstatus": 2,
			SOURCE_FIELD: reverse_source_key(sync, row)}
		with (
			patch("express_tally.bridge.sales_reverse.read_vouchers", return_value=[other, row]),
			patch("express_tally.bridge.forward_cancellations.cancel_exact_voucher") as cancel,
		):
			cancel_tally_source_for_erp(sync, doc, ())
		cancel.assert_called_once_with(sync, row, doc, ())

	def test_original_sale_uses_actual_stock_and_godown(self):
		sync = SimpleNamespace(settings=SimpleNamespace(company_number="100001", erp_company="ERP"),
			erp_company={"default_currency": "INR"}, customers={"customer": {("Party", "")}},
			items={"sku": {("Stock Item", "PC")}}, godowns={"finished - se": {("Finished", "")}},
			rows=Mock(side_effect=[
				[{"name": "Customer", "disabled": 0}],
				[{"name": "SKU", "stock_uom": "PC", "is_stock_item": 1, "disabled": 0}],
				[{"name": "Finished - SE"}],
			]))
		voucher = {"guid": "65adb820-ebc4-4e01-9b71-f1bad4ab0643", "vouchertypename": "Sales",
			"date": "20261209", "partyledgername": "Party", "allinventoryentries_list": [{
				"stockitemname": "Stock Item", "actualqty": "3 PC", "billedqty": "4 PC",
				"isdeemedpositive": "No", "batchallocations_list": [{
					"godownname": "Finished", "actualqty": "3 PC", "amount": "90.00", "batchname": "Primary Batch",
				}],
			}]}
		payload = delivery_payload(sync, voucher, "2026-12-09")
		self.assertEqual(payload["items"], [{"item_code": "SKU", "warehouse": "Finished - SE", "qty": "3",
			"uom": "PC", "conversion_factor": 1, "rate": "30.00"}])
		self.assertEqual(len(payload[SOURCE_FIELD]), 64)
		self.assertTrue(erp_origin({**voucher, "reference": "DN-26-02524"}))
		self.assertIsNone(delivery_payload(sync, {**voucher, "narration": "Delivery Note DN-26-02524"}, "2026-12-09"))

	def test_submit_and_retry_reuse_one_delivery_note(self):
		payload = {"doctype": "Delivery Note", "company": "ERP", "customer": "Customer", "posting_date": "2026-12-09",
			SOURCE_FIELD: "source", "items": [{"item_code": "SKU", "warehouse": "Finished - SE", "qty": "3", "rate": "0"}]}
		draft = {**payload, "name": "DN-1", "docstatus": 0, "items": [{
			"item_code": "SKU", "warehouse": "Finished - SE", "stock_qty": 3, "qty": 3, "rate": 0, "amount": 0,
		}]}
		posted = {**draft, "docstatus": 1}
		stock = [{"item_code": "SKU", "warehouse": "Finished - SE", "actual_qty": -3}]
		sync = SimpleNamespace(rows=Mock(side_effect=[[], stock, [{"name": "DN-1"}], stock]),
			document=Mock(return_value=posted), erp=SimpleNamespace(request=Mock(side_effect=[{"data": draft}, posted])))
		self.assertEqual(post_delivery(sync, payload), "DN-1")
		self.assertEqual(post_delivery(sync, payload), "DN-1")
		self.assertEqual(sync.erp.request.call_count, 2)
		doc = json.loads(sync.erp.request.call_args.args[2]["doc"])
		self.assertEqual(doc["name"], "DN-1")
		sync.rows = Mock(return_value=[])
		draft["items"][0].update(rate=10, amount=30)
		sync.erp.request = Mock(return_value={"data": draft})
		with self.assertRaisesRegex(BridgeRequestError, "applied a price"):
			post_delivery(sync, payload)
		sync.erp.request.assert_called_once()

	def test_original_purchase_maps_inward_stock_and_supplier(self):
		sync = SimpleNamespace(settings=SimpleNamespace(company_number="100001", erp_company="ERP"),
			erp_company={"default_currency": "INR"}, suppliers={"supplier": {("Vendor", "")}},
			items={"sku": {("Stock Item", "PC")}}, godowns={"finished - se": {("Finished", "")}},
			rows=Mock(side_effect=[
				[{"name": "Supplier", "disabled": 0}],
				[{"name": "SKU", "stock_uom": "PC", "is_stock_item": 1, "disabled": 0}],
				[{"name": "Finished - SE"}],
			]))
		voucher = {"guid": "65adb820-ebc4-4e01-9b71-f1bad4ab0643", "vouchertypename": "Purchase",
			"date": "20261209", "partyledgername": "Vendor", "allinventoryentries_list": [{
				"stockitemname": "Stock Item", "actualqty": "3 PC", "isdeemedpositive": "Yes",
				"batchallocations_list": [{"godownname": "Finished", "actualqty": "3 PC", "amount": "-90.00"}],
			}]}
		result = stock_payload(sync, voucher, "2026-12-09", purchase=True)
		self.assertEqual((result["doctype"], result["stock_entry_type"], result["supplier"]),
			("Stock Entry", "Godown In", "Supplier"))
		self.assertIn(PURCHASE_SOURCE_FIELD, result)
		self.assertEqual(result["items"][0]["t_warehouse"], "Finished - SE")
		self.assertEqual(result["items"][0]["basic_rate"], "30.00")
		self.assertIsNone(stock_payload(sync, {**voucher, "reference": "PR-26-00199"},
			"2026-12-09", purchase=True))
