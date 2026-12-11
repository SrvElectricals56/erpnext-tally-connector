import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import Mock

from express_tally.bridge.forward_masters import prepare_missing, stock_item


class TestForwardMasters(unittest.TestCase):
	def test_creates_only_missing_items_with_safe_name_and_existing_masters(self):
		rows = [
			{"name": "I-1", "item_name": "New name", "item_group": "Group", "stock_uom": "PC"},
			{"name": "I-2", "item_name": "Existing   Name", "item_group": "Group", "stock_uom": "PC"},
			{"name": "I-3", "item_name": "Missing group", "item_group": "Unmapped", "stock_uom": "PC"},
		]
		tally = Mock()
		tally.import_xml.return_value = SimpleNamespace(success=True, created=1, altered=0)
		sync = SimpleNamespace(company="Tally", tally=tally, items={}, customers={}, godowns={},
			rows=Mock(return_value=rows), check_target=Mock(), collection=Mock(side_effect=[
				[{"_name": "Existing Name"}], [{"_name": "Group"}], [{"_name": "PC"}],
			]))
		sync.setup_masters = lambda: sync.items.update({"i-1": {("New name", "PC")}})
		self.assertEqual(prepare_missing(sync, "Item", "Stock Item", "STOCKITEM",
			["name", "item_name", "item_group", "stock_uom"], stock_item), 1)
		item, = ET.fromstring(tally.import_xml.call_args.args[0]).findall(".//STOCKITEM")
		self.assertEqual(item.findtext("NAME"), "New name")
		self.assertEqual(item.findtext("DESCRIPTION"), "ERPNext Item Code: I-1")
