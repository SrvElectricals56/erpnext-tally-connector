"""Remove the Tally stock effect of cancelled forward-sync sources."""

import json
import logging
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime

from .clients import BridgeRequestError
from .collection_gateway import scalar
from .normalization import normalize_voucher
from .sales_reverse import PURCHASE_SOURCE_FIELD, SOURCE_FIELD, cancel_tally_source_for_erp
from .voucher_readback import _inventory_entries, is_cancelled, read_voucher, read_vouchers, tally_xml_date
from .xml_gateway import build_voucher_import


SOURCE_TYPES = {"Delivery Note", "Purchase Receipt", "Stock Entry"}
IDENTITY_FIELDS = ("MasterID", "GUID", "Date", "VoucherTypeName", "Reference", "Narration", "IsCancelled", "IsOptional")
LOG = logging.getLogger(__name__)


def supports_cancellation(document):
    kind = document["doctype"]
    return kind in SOURCE_TYPES and (
        kind != "Stock Entry" or document.get("stock_entry_type") in {"Godown In", "Material Receipt"}
    )


def write_forward_state(path, state):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(path)


def source_references(document, intent):
    name = document["name"]
    references = {name}
    if intent and intent.get("reference"):
        references.add(intent["reference"])
    if document["doctype"] == "Stock Entry":
        references.update(document[field] for field in ("purchase_invoice", "custom_purchase_invoice") if document.get(field))
    if document["doctype"] == "Delivery Note":
        references.add(name + "-FREE-STOCK")
    return references


def source_vouchers(sync, document, intent):
    refs = source_references(document, intent)
    match = "(" + " OR ".join(f"$Reference = {json.dumps(ref)}" for ref in sorted(refs)) + ")"
    return read_vouchers(sync.tally, sync.company, [match], fields=IDENTITY_FIELDS)


def has_source_narration(row, document):
    note = f'{document["doctype"]} {document["name"]}'
    narration = scalar(row, "narration")
    if scalar(row, "reference") == document["name"] + "-FREE-STOCK":
        return narration == f"ERPNext {note} free stock"
    description, marker, _ = narration.partition("[ExpressTallyVersion:")
    return narration in {note, f"ERPNext {note}"} or (
        bool(marker) and description.rstrip() in {note, f"ERPNext {note}"} and narration.endswith("]")
    )


def cancel_exact_voucher(sync, row, source, fields):
    master_id = scalar(row, "masterid")
    full = read_voucher(sync.tally, sync.company, master_id, fields=("*", *fields))
    fingerprint = ("guid", "date", "vouchertypename", "reference", "narration", "iscancelled", "isoptional")
    if not full or any(scalar(row, key) != scalar(full, key) for key in fingerprint):
        raise BridgeRequestError(f"Tally voucher {master_id} changed during cancellation validation")
    remote = full.get("_remoteid")
    if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9-]{16,100}", remote):
        raise BridgeRequestError(f"Tally voucher {master_id} has no verified remote identity")
    date = tally_xml_date(scalar(full, "date"))
    if not date:
        raise BridgeRequestError(f"Tally voucher {master_id} has no verified date")
    request = {
        "name": source["name"], "source_doctype": source["doctype"],
        "voucher_type": scalar(full, "vouchertypename"), "operation": "Cancel",
        "transaction_date": datetime.strptime(date, "%Y%m%d").date().isoformat(),
        "is_invoice": scalar(full, "vouchertypename") in {"Sales", "Purchase"},
        "tally_voucher_id": master_id, "items": [],
    }
    tree = ET.fromstring(build_voucher_import(request, sync.company, sync.settings.target_id))
    voucher = tree.find(".//VOUCHER")
    voucher.set("REMOTEID", remote)
    voucher.find("GUID").text = remote
    voucher.find("VOUCHERNUMBER").text = scalar(full, "vouchernumber")
    receipt = sync.tally.import_xml(ET.tostring(tree, encoding="unicode"), require_change=True, allow_ignored=True)
    saved = read_voucher(sync.tally, sync.company, master_id, fields=fields)
    if (
        not receipt.success or not saved or not is_cancelled(saved)
        or any(scalar(row, key) != scalar(saved, key) for key in ("guid", "date", "vouchertypename", "reference"))
        or _inventory_entries(saved) or normalize_voucher(saved)["ledger_entries"]
    ):
        raise BridgeRequestError(f"Tally did not verify cancellation of voucher {master_id}: {receipt.message}")
    return master_id


def reconcile_cancelled_source(sync, doc, state, path, fields):
    if not supports_cancellation(doc):
        return
    key = f'{doc["doctype"]}:{doc["name"]}'
    posted = state["posted"].get(key)
    intent = state.get("posting_intent", {}).get(key)
    known = posted is not None or intent is not None
    if doc["docstatus"] != 2 or doc["company"] != sync.settings.erp_company:
        raise BridgeRequestError(f"{key} is not a cancelled source for the configured company")
    if doc.get(SOURCE_FIELD) or doc.get(PURCHASE_SOURCE_FIELD):
        cancel_tally_source_for_erp(sync, doc, fields)
        state.setdefault("cancelled", {})[key] = doc["modified"]
        write_forward_state(path, state)
        return
    voucher_identity = intent or posted
    rows = source_vouchers(sync, doc, voucher_identity)
    if posted:
        master_id = str(posted["master_id"])
        if not any(scalar(row, "masterid") == master_id for row in rows):
            raise BridgeRequestError(f"{key} is missing its recorded Tally voucher {master_id}")
    active = [row for row in rows if not is_cancelled(row)]
    if active and not known:
        raise BridgeRequestError(f"{key} has Tally vouchers outside the forward-sync record")
    seen = set()
    for row in active:
        ref, kind = scalar(row, "reference"), scalar(row, "vouchertypename")
        is_companion = ref == doc["name"] + "-FREE-STOCK"
        allowed = {"Stock Journal"} if is_companion else (
            {"Sales"} if doc["doctype"] == "Delivery Note" else {"Purchase", "Stock Journal"}
        )
        if (
            not has_source_narration(row, doc) or kind not in allowed or ref in seen
            or (posted and not is_companion and scalar(row, "masterid") != str(posted["master_id"]))
        ):
            raise BridgeRequestError(f"{key} has ambiguous or unowned Tally vouchers")
        seen.add(ref)
    for row in active:
        # Re-read the source before every mutation, including a companion voucher.
        fresh = sync.document(doc["doctype"], doc["name"])
        if fresh["docstatus"] != 2 or fresh["company"] != doc["company"]:
            raise BridgeRequestError(f"{key} changed during cancellation")
        master_id = cancel_exact_voucher(sync, row, doc, fields)
        LOG.info("Cancelled Tally %s master %s for ERPNext %s", scalar(row, "vouchertypename"), master_id, key)
    if active and any(not is_cancelled(row) for row in source_vouchers(sync, doc, voucher_identity)):
        raise BridgeRequestError(f"{key} still has an uncancelled Tally voucher")
    if known:
        state.setdefault("cancelled", {})[key] = doc["modified"]
        write_forward_state(path, state)


def reconcile_cancelled_sources(sync, state, path, fields):
    by_type = defaultdict(list)
    keys = state["posted"].keys() | state.get("posting_intent", {}).keys()
    for key in sorted(keys - state.get("cancelled", {}).keys()):
        doctype, name = key.split(":", 1)
        if doctype in SOURCE_TYPES:
            by_type[doctype].append(name)
    for doctype, names in by_type.items():
        for offset in range(0, len(names), 75):
            batch = names[offset:offset + 75]
            for match in sync.rows(doctype, ["name"], {
                "company": sync.settings.erp_company, "docstatus": 2, "name": ["in", batch],
            }, limit_page_length=len(batch)):
                try:
                    reconcile_cancelled_source(sync, sync.document(doctype, match["name"]), state, path, fields)
                except (BridgeRequestError, KeyError, ValueError) as error:
                    LOG.warning("Cancellation pending for %s:%s: %s", doctype, match["name"], error)


def reconcile_amendment(sync, doc, state, path, fields):
    if not supports_cancellation(doc):
        return
    seen = {doc["name"]}
    parent = doc.get("amended_from")
    while parent:
        if parent in seen:
            raise BridgeRequestError(f"{doc['name']} has a circular amendment chain")
        seen.add(parent)
        original = sync.document(doc["doctype"], parent)
        if not supports_cancellation(original):
            raise BridgeRequestError(f"{parent} is outside the supported cancellation scope")
        key = f'{original["doctype"]}:{original["name"]}'
        if key not in state.get("cancelled", {}):
            reconcile_cancelled_source(sync, original, state, path, fields)
        parent = original.get("amended_from")
