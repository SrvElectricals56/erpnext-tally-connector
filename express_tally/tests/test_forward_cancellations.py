import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from express_tally.bridge.clients import BridgeRequestError
from express_tally.bridge.forward_cancellations import (
    cancel_exact_voucher, reconcile_amendment, reconcile_cancelled_source,
)


class TestForwardCancellations(unittest.TestCase):
    def setUp(self):
        self.sync = Mock()
        self.sync.company = "Durga 2"
        self.sync.settings = SimpleNamespace(erp_company="ERP", target_id="target")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.doc = {"doctype": "Delivery Note", "name": "DN-A", "company": "ERP", "docstatus": 2, "modified": "cancelled"}
        self.state = {"posted": {"Delivery Note:DN-A": {"master_id": "8", "modified": "posted"}}}
        self.main = {"masterid": "8", "guid": "original", "date": "20261210", "vouchernumber": "49",
                     "reference": "DN-A", "vouchertypename": "Sales", "narration": "Delivery Note DN-A",
                     "iscancelled": "No", "isoptional": "No"}

    def test_exact_cancellation_uses_the_exported_remote_identity(self):
        stored = {**self.main, "_remoteid": "6ecbde73-fc21-4337-be46-ea9254e085f0"}
        cancelled = {**self.main, "iscancelled": "Yes"}
        self.sync.tally.import_xml.return_value = SimpleNamespace(success=True, message="")
        with patch("express_tally.bridge.forward_cancellations.read_voucher", side_effect=[stored, cancelled]):
            self.assertEqual(cancel_exact_voucher(self.sync, self.main, self.doc, ()), "8")
        xml = self.sync.tally.import_xml.call_args.args[0]
        voucher = ET.fromstring(xml).find(".//VOUCHER")
        self.assertEqual(voucher.get("REMOTEID"), stored["_remoteid"])
        self.assertEqual((voucher.get("TAGNAME"), voucher.get("TAGVALUE"), voucher.get("VCHTYPE")),
                         ("MASTER ID", "8", "Sales"))

    def test_cancels_sale_and_free_stock_once_before_allowing_amendment(self):
        companion = {**self.main, "masterid": "9", "reference": "DN-A-FREE-STOCK",
                     "vouchertypename": "Stock Journal", "narration": "ERPNext Delivery Note DN-A free stock"}
        replacement = {**self.doc, "name": "DN-A-1", "docstatus": 1, "amended_from": "DN-A"}
        self.sync.document.return_value = self.doc
        with (
            patch("express_tally.bridge.forward_cancellations.source_vouchers", side_effect=[
                [self.main, companion], [{**self.main, "iscancelled": "Yes"}, {**companion, "iscancelled": "Yes"}],
            ]),
            patch("express_tally.bridge.forward_cancellations.cancel_exact_voucher", side_effect=["8", "9"]) as cancel,
        ):
            reconcile_amendment(self.sync, replacement, self.state, self.path, ())
            reconcile_amendment(self.sync, replacement, self.state, self.path, ())
        self.assertEqual([call.args[1]["masterid"] for call in cancel.call_args_list], ["8", "9"])
        self.assertEqual(json.loads(self.path.read_bytes())["cancelled"], {"Delivery Note:DN-A": "cancelled"})

    def test_failed_cancellation_blocks_amendment_and_keeps_retry_pending(self):
        replacement = {**self.doc, "name": "DN-A-1", "docstatus": 1, "amended_from": "DN-A"}
        self.sync.document.return_value = self.doc
        with (
            patch("express_tally.bridge.forward_cancellations.source_vouchers", return_value=[self.main]),
            patch("express_tally.bridge.forward_cancellations.cancel_exact_voucher",
                  side_effect=BridgeRequestError("readback failed")),
            self.assertRaisesRegex(BridgeRequestError, "readback failed"),
        ):
            reconcile_amendment(self.sync, replacement, self.state, self.path, ())
        self.assertNotIn("cancelled", self.state)

    def test_untracked_voucher_is_protected_but_inflight_posting_can_be_recovered(self):
        state = {"posted": {}}
        self.sync.document.return_value = self.doc
        with (
            patch("express_tally.bridge.forward_cancellations.source_vouchers", side_effect=[
                [self.main], [self.main], [{**self.main, "iscancelled": "Yes"}],
            ]),
            patch("express_tally.bridge.forward_cancellations.cancel_exact_voucher", return_value="8") as cancel,
        ):
            with self.assertRaisesRegex(BridgeRequestError, "outside the forward-sync record"):
                reconcile_cancelled_source(self.sync, self.doc, state, self.path, ())
            cancel.assert_not_called()
            state["posting_intent"] = {"Delivery Note:DN-A": {"reference": "DN-A"}}
            reconcile_cancelled_source(self.sync, self.doc, state, self.path, ())
            cancel.assert_called_once()


if __name__ == "__main__":
    unittest.main()
