"""One-way ERPNext -> TallyPrime master synchronization."""

import copy
import json
import logging
import re
import time
from dataclasses import replace
from datetime import date
from pathlib import Path

from express_tally import __version__ as bridge_version

from .clients import BridgeRequestError
from .collection_gateway import build_collection_export, parse_collection_export
from .common import ITEM_CODE_MARKER, WAREHOUSE_CODE_MARKER, stock_item_description
from .master_trace import MasterTrace
from .normalization import master_name
from .voucher_readback import tally_xml_date
from .xml_gateway import resolve_unit_names, unit_name_error

LOGGER = logging.getLogger("erpnext_tally_bridge.master_sync")

MASTER_TYPES = (
	{
		"key": "Group",
		"label": "Accounting groups",
		"tally_type": "Group",
		"description": "Chart-of-accounts groups",
	},
	{
		"key": "Ledger",
		"label": "Ledgers",
		"tally_type": "Ledger",
		"description": "Chart-of-accounts ledgers (includes groups)",
	},
	{
		"key": "Unit",
		"label": "Units of measure",
		"tally_type": "Unit",
		"description": "UOM masters; existing Tally units are skipped",
	},
	{
		"key": "Item Group",
		"label": "Item groups",
		"tally_type": "Stock Group",
		"description": "Stock group hierarchy",
	},
	{
		"key": "Item",
		"label": "Items",
		"tally_type": "Stock Item",
		"description": "Stock Items only; sync Units and Item Groups first",
	},
	{
		"key": "Warehouse",
		"label": "Warehouses",
		"tally_type": "Godown",
		"description": "Warehouse hierarchy as Tally godowns",
	},
	{
		"key": "Customer",
		"label": "Customers",
		"tally_type": "Ledger",
		"description": "Customers as Sundry Debtors ledgers",
	},
	{
		"key": "Supplier",
		"label": "Suppliers",
		"tally_type": "Ledger",
		"description": "Suppliers as Sundry Creditors ledgers",
	},
	{
		"key": "Party Group",
		"label": "Customer/Supplier groups",
		"tally_type": "Group",
		"description": "Party groups as Tally groups; sync these before customers and suppliers",
	},
)

MASTER_KEYS = tuple(master["key"] for master in MASTER_TYPES)

SUMMARY_PATH = "/api/method/express_tally.integrations.master_sync_export.get_master_sync_summary"
PAYLOAD_PATH = "/api/method/express_tally.integrations.master_sync_export.get_master_sync_payload"
UNIT_ALIAS_FILE = "unit-aliases.json"
ITEM_ALIAS_FILE = "item-aliases.json"
ITEM_RENAME_SUFFIXES = (" (2)",)
LEDGER_BATCH_KEYS = ("customers", "suppliers", "account_ledgers")
PARTY_GROUP_DOCTYPES = {
	"Customer": ("Customer Group", "parent_customer_group"),
	"Supplier": ("Supplier Group", "parent_supplier_group"),
}
PARTY_GROUP_FIELD = {"Customer": "customer_group", "Supplier": "supplier_group"}
PARTY_DEFAULT_PARENT = {
	"Customer": "Sundry Debtors",
	"Supplier": "Sundry Creditors",
}

# Keep individual JSONEx requests modest so Tally remains responsive on large
# item/customer sets and a single failed request does not lose the whole run.
MASTER_BATCH_SIZE = 10
MAX_MASTER_BATCH_SIZE = 25
MAX_MASTER_REQUEST_BYTES = 64 * 1024

DUPLICATE_POLICIES = frozenset({"skip", "suffix"})
DEFAULT_CUSTOMER_PARENT = "Sundry Debtors"
DEFAULT_SUPPLIER_PARENT = "Sundry Creditors"

# Batch key -> (Tally object type, record tags). Existing masters are altered
# instead of created, preventing Tally's duplicate-master modal error.
EXISTING_MASTER_COLLECTIONS = {
	"units": ("Unit", ("UNIT",)),
	"item_groups": ("Stock Group", ("STOCKGROUP", "STOCKGROUPS")),
	"account_groups": ("Group", ("GROUP",)),
	"party_groups": ("Group", ("GROUP",)),
	"account_ledgers": ("Ledger", ("LEDGER",)),
	"warehouses": ("Godown", ("GODOWN",)),
	"customers": ("Ledger", ("LEDGER",)),
	"suppliers": ("Ledger", ("LEDGER",)),
	"items": ("Stock Item", ("STOCKITEM", "STOCKITEMS")),
}


def retryable_batch_rejection(result):
	"""Replay only an explicit rejection with no writes or ignored objects."""
	return not result.success and result.errors and not (
		result.created or result.altered or result.combined or result.ignored
	)


def normalize_masters(masters):
	if masters in (None, ""):
		return list(MASTER_KEYS)
	if isinstance(masters, str):
		masters = json.loads(masters)
	if not isinstance(masters, (list, tuple)) or not masters:
		raise ValueError("Select at least one master type")
	normalized = []
	for value in masters:
		value = str(value or "").strip()
		if value not in MASTER_KEYS:
			raise ValueError(f"Unsupported master type: {value}")
		if value not in normalized:
			normalized.append(value)
	return normalized


def normalize_duplicate_policy(value):
	policy = str(value or "skip").strip().lower()
	if policy not in DUPLICATE_POLICIES:
		raise ValueError("duplicate_names must be skip or suffix")
	return policy


def configured_batch_size(config):
	value = int(getattr(config, "master_batch_size", MASTER_BATCH_SIZE) or MASTER_BATCH_SIZE)
	return min(max(value, 1), MAX_MASTER_BATCH_SIZE)


def batch_result(
	batch,
	status,
	message="",
	*,
	created=0,
	altered=0,
	ignored=0,
	errors=0,
	requests=0,
	total=0,
):
	return {
		"batch": batch["key"],
		"label": batch["label"],
		"status": status,
		"message": message,
		"created": created,
		"altered": altered,
		"ignored": ignored,
		"errors": errors,
		"requests": requests,
		"total": total,
	}


def batch_parts(batch):
	key = str(batch.get("key") or "")
	label = str(batch.get("label") or key)
	return {"key": key, "label": label}, batch.get("tallymessage") or []


def message_name(message):
	return str(
		message.get("name") or message.get("metadata", {}).get("name") or ""
	)


def _unsafe_numeric_text(value):
	"""True for text Tally's JSON importer misreads as a number ("006- S.Oil").

	Any value that starts with a zero followed by a digit is parsed as numeric
	and rejected; the same text is fine when it does not look like a number.
	"""
	return bool(re.match(r"0\d", str(value or "").strip()))


def _unsafe_partno(value):
	"""True for a part number TallyPrime rejects on a Stock Item import."""
	text = str(value or "")
	return _unsafe_numeric_text(text) or any(character.isspace() for character in text)


def sanitize_item_messages(batches):
	"""Drop Stock Item values that Tally's JSON importer throws on.

	TallyPrime reports exceptions=1 for a Stock Item carrying a leading-zero
	number such as part number "000000". The value cannot be sent as text, so
	it is dropped and reported instead of failing the whole item.
	"""
	dropped = []
	for batch in batches:
		if batch.get("key") != "items":
			continue
		for message in batch.get("tallymessage") or []:
			name = message_name(message)
			partno = message.get("partno")
			if _unsafe_partno(partno):
				message.pop("partno", None)
				dropped.append(f"{name}: partno {partno!r}")
			groups = message.get("language name")
			if isinstance(groups, list):
				for group in groups:
					if not isinstance(group, dict):
						continue
					names = group.get("name")
					if not isinstance(names, list):
						continue
					kept = [
						entry
						for entry in names
						if not (
							isinstance(entry, str)
							and _unsafe_numeric_text(entry)
						)
					]
					if len(kept) != len(names):
						dropped.append(f"{name}: alias {group.get('name')!r}")
						group["name"] = kept
	return batches, dropped


def clamp_mailing_details(batches, books_from):
	"""Date mailing details on or before the Tally company's books start.

	TallyPrime ignores a LEDMAILINGDETAILS entry whose Applicable From is later
	than its current date, which is the start of the open period. A payload
	dated today therefore loses the whole address block silently.
	"""
	books_from = str(books_from or "").strip()
	if not books_from:
		return 0
	changed = 0
	for batch in batches:
		if batch.get("key") not in ("customers", "suppliers"):
			continue
		for message in batch.get("tallymessage") or []:
			for detail in message.get("ledmailingdetails") or ():
				if not isinstance(detail, dict):
					continue
				current = str(detail.get("applicablefrom") or "").strip()
				if current and current <= books_from:
					continue
				detail["applicablefrom"] = books_from
				changed += 1
	return changed


def apply_unit_name_mapping(batches):
	"""Rename UOMs TallyPrime cannot accept and keep the ERPNext original.

	Tally only accepts letters and underscores in a Unit name, while ERPNext
	UOMs such as "14 Pkg" or "Btu/Hour" use other characters. Each affected UOM
	gets a stable Tally-safe name, and the original name is recorded as its
	alias so the ERPNext identity is never lost.
	"""
	originals = []
	for batch in batches:
		key = batch.get("key")
		messages = batch.get("tallymessage") or []
		if key == "units":
			originals.extend(message_name(message) for message in messages)
		elif key == "items":
			for message in messages:
				if message.get("base units"):
					originals.append(message["base units"])
				for conversion in message.get("uoms") or ():
					if isinstance(conversion, dict) and conversion.get("uom"):
						originals.append(conversion["uom"])
	mapping = {
		original: mapped
		for original, mapped in resolve_unit_names(originals).items()
		if original != mapped
	}
	if not mapping:
		return batches, {}

	for batch in batches:
		key = batch.get("key")
		for message in batch.get("tallymessage") or []:
			if key == "units":
				original = message_name(message)
				renamed = mapping.get(original)
				if renamed:
					message["name"] = renamed
					metadata = message.setdefault("metadata", {})
					metadata["name"] = renamed
					metadata["unit_alias"] = original
			elif key == "items":
				base = str(message.get("base units") or "").strip()
				if base in mapping:
					message["base units"] = mapping[base]
				for conversion in message.get("uoms") or ():
					if not isinstance(conversion, dict):
						continue
					original = str(conversion.get("uom") or "").strip()
					if original in mapping:
						conversion["uom"] = mapping[original]
	return batches, mapping


def is_cancelled(cancel_event):
	return bool(cancel_event and cancel_event.is_set())


class MasterSyncService:
	def __init__(self, config, frappe_client, tally_client):
		self.config = config
		self.frappe = frappe_client
		self.tally = tally_client
		self._existing_names_by_type = {}
		self._trace = None

	def metadata(self):
		return {"masters": [dict(master) for master in MASTER_TYPES]}

	def summary(self):
		return self.frappe.request(
			"GET",
			SUMMARY_PATH,
			{"company": self.config.erpnext_company},
		)

	def sync(
		self,
		masters=None,
		include_disabled=False,
		include_opening_balances=False,
		limit=None,
		duplicate_names="skip",
		cancel_event=None,
	):
		self._existing_names_by_type.clear()
		self._tally_group_names = None
		selected = normalize_masters(masters)
		duplicate_policy = normalize_duplicate_policy(duplicate_names)
		batch_size = configured_batch_size(self.config)
		trace = MasterTrace(
			self.config,
			selected,
			{
				"batch_size": batch_size,
				"include_disabled": bool(include_disabled),
				"include_opening_balances": bool(include_opening_balances),
				"limit": limit,
				"duplicate_names": duplicate_policy,
				"erpnext_company": self.config.erpnext_company,
				"tally_company": self.config.tally_company,
			},
			bridge_version=bridge_version,
		)
		self._trace = trace
		self._item_alias_updates = {}
		try:
			payload = self._fetch_payload(
				[m for m in selected if m != "Party Group"],
				include_disabled=include_disabled,
				include_opening_balances=include_opening_balances,
				limit=limit,
				duplicate_names=duplicate_policy,
			) if any(m != "Party Group" for m in selected) else {"batches": []}
			batches = payload.get("batches") or []
			if "Party Group" in selected:
				batches = [
					{
						"key": "party_groups",
						"label": "Customer/Supplier groups",
						"tallymessage": self._party_group_messages(),
					}
				] + batches
			batches, unit_aliases = apply_unit_name_mapping(batches)
			has_mailing_details = any(
				row.get("ledmailingdetails")
				for batch in batches if batch.get("key") in ("customers", "suppliers")
				for row in batch.get("tallymessage") or ()
			)
			if has_mailing_details:
				books_from = self._books_from()
				clamped = clamp_mailing_details(batches, books_from)
				if clamped:
					trace.write(
						"mailing_details_clamped",
						count=clamped,
						books_from=books_from,
					)
			else:
				clamped = 0
			batches, dropped_item_values = sanitize_item_messages(batches)
			self._keep_warehouse_codes_out_of_picker(batches)
			party_groups_applied = self._apply_party_groups(batches)
			if party_groups_applied:
				trace.write("party_groups_applied", count=party_groups_applied)
			self._apply_item_aliases(
				batches, self._runtime_mapping(ITEM_ALIAS_FILE)
			)
			trace.write(
				"payload",
				connector_version=payload.get("connector_version"),
				tally_company=payload.get("tally_company"),
				counts=payload.get("counts"),
				skipped=payload.get("skipped") or [],
				batches=[
					{
						"key": batch.get("key"),
						"label": batch.get("label"),
						"count": len(batch.get("tallymessage") or []),
					}
					for batch in batches
				],
			)
			if not batches:
				raise BridgeRequestError("ERPNext returned no master batches")

			if unit_aliases:
				self._record_unit_aliases(unit_aliases)
				trace.write(
					"unit_name_mapped",
					count=len(unit_aliases),
					aliases=dict(list(unit_aliases.items())[:200]),
				)
				LOGGER.info(
					"Renamed %s UOM(s) to Tally-safe unit names", len(unit_aliases)
				)

			if dropped_item_values:
				trace.write(
					"item_value_dropped",
					count=len(dropped_item_values),
					values=dropped_item_values[:200],
				)
				LOGGER.warning(
					"Dropped %s Stock Item value(s) Tally cannot read",
					len(dropped_item_values),
				)

			LOGGER.info(
				"Master sync started: masters=%s batch_size=%s batches=%s trace=%s",
				selected,
				batch_size,
				len(batches),
				trace.trace_id or "unavailable",
			)
			results, failed, was_cancelled = self._run_batches(
				batches, batch_size, cancel_event
			)
			if self._item_alias_updates:
				self._store_runtime_mapping(
					ITEM_ALIAS_FILE, self._item_alias_updates
				)
				trace.write(
					"item_name_mapped",
					count=len(self._item_alias_updates),
					aliases=dict(list(self._item_alias_updates.items())[:200]),
				)
			summary, summary_error = self._safe_summary()

			result = {
				"ok": not failed,
				"masters": selected,
				"include_disabled": bool(include_disabled),
				"include_opening_balances": bool(include_opening_balances),
				"duplicate_names": duplicate_policy,
				"cancelled": was_cancelled,
				"skipped": payload.get("skipped") or [],
				"results": results,
				"summary": summary,
				"summary_error": summary_error,
				"trace_id": trace.trace_id,
			}
			trace.write(
				"sync_end",
				ok=result["ok"],
				cancelled=result["cancelled"],
				summary_error=summary_error,
				results=results,
			)
			LOGGER.info(
				"Master sync finished: ok=%s cancelled=%s failed_batches=%s",
				result["ok"],
				result["cancelled"],
				sum(row["status"] == "Failed" for row in results),
			)
			return result
		except Exception as exc:
			trace.write("sync_error", error=str(exc)[:4000], error_type=type(exc).__name__)
			exc.trace_id = trace.trace_id
			raise
		finally:
			self._trace = None

	def _trace_write(self, event, **fields):
		if self._trace:
			self._trace.write(event, **fields)

	@staticmethod
	def _trace_names(messages, limit=100):
		names = [message_name(message) for message in messages]
		return {
			"names": names[:limit],
			"truncated": len(names) > limit,
		}

	def _fetch_payload(
		self,
		selected,
		*,
		include_disabled,
		include_opening_balances,
		limit,
		duplicate_names,
	):
		params = {
			"company": self.config.erpnext_company,
			"masters": json.dumps(selected),
			"include_disabled": int(bool(include_disabled)),
			"include_opening_balances": int(bool(include_opening_balances)),
			"posting_date": getattr(self.config, "from_date", None) or date.today().isoformat(),
			"duplicate_names": duplicate_names,
			"customer_parent": getattr(self.config, "customer_parent", DEFAULT_CUSTOMER_PARENT),
			"supplier_parent": getattr(self.config, "supplier_parent", DEFAULT_SUPPLIER_PARENT),
		}
		if limit:
			params["limit"] = int(limit)
		return self.frappe.request("GET", PAYLOAD_PATH, params)

	def _record_unit_aliases(self, aliases):
		"""Persist the ERPNext UOM name for every renamed Tally unit."""
		runtime = str(getattr(self.config, "runtime_directory", "") or "").strip()
		if not runtime:
			return
		path = Path(runtime) / UNIT_ALIAS_FILE
		existing = {}
		try:
			if path.is_file():
				existing = json.loads(path.read_text(encoding="utf-8"))
		except (OSError, ValueError):
			existing = {}
		existing.update(aliases)
		try:
			path.parent.mkdir(parents=True, exist_ok=True)
			path.write_text(
				json.dumps(existing, indent=2, sort_keys=True), encoding="utf-8"
			)
		except OSError as exc:
			LOGGER.warning("Could not save unit aliases: %s", exc)

	def _import_ledgers_individually(self, chunk, rejected_ledgers):
		"""Import rejected party/ledger records one at a time, keeping the good ones."""
		totals = {"created": 0, "altered": 0, "ignored": 0, "errors": 0}
		for row in chunk:
			result = self._import_chunk([row], "ledger")
			if retryable_batch_rejection(result) and row.get("language name"):
				# Tally refuses some ledgers because of the alias list. The
				# ledger itself is valid, so retry without the alias instead
				# of losing the party entirely.
				fallback = copy.deepcopy(row)
				fallback.pop("language name", None)
				retry = self._import_chunk([fallback], "ledger")
				if retry.success:
					self._trace_write(
						"ledger_alias_dropped", name=message_name(row)
					)
					result = retry
			if result.success:
				totals["created"] += result.created
				totals["altered"] += result.altered + result.combined
				totals["ignored"] += result.ignored
			else:
				totals["errors"] += 1
				rejected_ledgers.append(message_name(row))
		return totals

	def _import_items_individually(self, chunk, rejected_items):
		"""Import rejected item records one at a time, keeping the good ones.

		Tally's JSON importer refuses some item names outright without saying
		why, while the same record is accepted under a suffixed name. Retry
		with a suffix and retain the ERPNext item code.
		"""
		totals = {"created": 0, "altered": 0, "ignored": 0, "errors": 0}
		for row in chunk:
			result = self._import_chunk([row], "items")
			if result.success:
				totals["created"] += result.created
				totals["altered"] += result.altered + result.combined
				totals["ignored"] += result.ignored
				continue
			original = message_name(row)
			recovered = False
			for suffix in ITEM_RENAME_SUFFIXES if retryable_batch_rejection(result) else ():
				candidate = copy.deepcopy(row)
				renamed = original + suffix
				candidate["name"] = renamed
				candidate.setdefault("metadata", {})["name"] = renamed
				self._set_item_alias_after_rename(candidate, original, renamed)
				retry = self._import_chunk([candidate], "items")
				if retry.success:
					self._item_alias_updates[original] = renamed
					totals["created"] += retry.created
					totals["altered"] += retry.altered + retry.combined
					totals["ignored"] += retry.ignored
					recovered = True
					break
			if not recovered:
				totals["errors"] += 1
				rejected_items.append(original)
		return totals

	def _runtime_mapping(self, filename):
		runtime = str(getattr(self.config, "runtime_directory", "") or "").strip()
		if not runtime:
			return {}
		path = Path(runtime) / filename
		try:
			if path.is_file():
				return json.loads(path.read_text(encoding="utf-8"))
		except (OSError, ValueError):
			return {}
		return {}

	def _runtime_mapping_path(self, filename):
		runtime = str(getattr(self.config, "runtime_directory", "") or "").strip()
		if not runtime:
			return None
		return Path(runtime) / filename

	def _store_runtime_mapping(self, filename, updates):
		path = self._runtime_mapping_path(filename)
		if path is None or not updates:
			return
		existing = self._runtime_mapping(filename)
		existing.update(updates)
		try:
			path.parent.mkdir(parents=True, exist_ok=True)
			path.write_text(
				json.dumps(existing, indent=2, sort_keys=True), encoding="utf-8"
			)
		except OSError as exc:
			LOGGER.warning("Could not save %s: %s", filename, exc)

	@staticmethod
	def _keep_warehouse_codes_out_of_picker(batches):
		prefix = "ERPNext:Warehouse:"
		for batch in batches:
			if batch.get("key") != "warehouses":
				continue
			for message in batch.get("tallymessage") or ():
				for group in message.get("language name") or ():
					names = group.get("name")
					if not isinstance(names, list):
						continue
					for alias in names:
						if not isinstance(alias, str) or not alias.startswith(prefix):
							continue
						code = alias.removeprefix(prefix)
						marker = WAREHOUSE_CODE_MARKER + code
						narration = (message.get("narration") or "").rstrip()
						if not narration.endswith(marker):
							message["narration"] = (narration + "\n" + marker).lstrip()
						group["name"] = [
							name for name in names if name != alias
							and (name != code or name == message_name(message))
						]
						break

	def _apply_item_aliases(self, batches, aliases):
		"""Rename items previously mapped, and keep the ERPNext name as alias."""
		if not aliases:
			return
		for batch in batches:
			if batch.get("key") != "items":
				continue
			for message in batch.get("tallymessage") or []:
				original = message_name(message)
				renamed = aliases.get(original)
				if not renamed:
					continue
				message["name"] = renamed
				message.setdefault("metadata", {})["name"] = renamed
				self._set_item_alias_after_rename(message, original, renamed)

	@staticmethod
	def _set_item_alias_after_rename(message, original, renamed):
		description = message.get("description") or ""
		_, marker, code = description.rpartition(ITEM_CODE_MARKER)
		code = (code.strip() if marker else "") or message.get("partno") or original
		message["description"] = stock_item_description(description, code)
		for group in message.get("language name") or ():
			if isinstance(group, dict) and isinstance(group.get("name"), list):
				names = group["name"]
				metadata = [value for value in names if isinstance(value, dict)]
				group["name"] = [*metadata, renamed, code]

	def _books_from(self):
		"""Return the configured Tally company's books-start date as yyyymmdd."""
		request = build_collection_export(
			self.config.tally_company, "ETCompanyBooksFrom", "Company", ("Name", "StartingFrom"),
		)
		records = parse_collection_export(self.tally.export_collection(request), ("COMPANY",))
		matching = [
			row for row in records
			if master_name(row).casefold() == self.config.tally_company.casefold()
		]
		if len(matching) == 1:
			value = tally_xml_date(str(matching[0].get("startingfrom") or "").strip())
			if value:
				return value
		raise BridgeRequestError("Tally did not return the configured company's books start date")

	def _erpnext_rows(self, doctype, fields, limit=5000):
		return (
			self.frappe.request(
				"GET",
				"/api/method/frappe.client.get_list",
				{
					"doctype": doctype,
					"fields": json.dumps(fields),
					"limit_page_length": limit,
				},
			)
			or []
		)

	def _party_group_messages(self):
		"""Mirror the ERPNext party group tree as Tally account groups."""
		messages = []
		for party_doctype, (group_doctype, parent_field) in PARTY_GROUP_DOCTYPES.items():
			rows = self._erpnext_rows(group_doctype, ["name", parent_field])
			parents = {
				row["name"]: str(row.get(parent_field) or "").strip() for row in rows
			}
			base = PARTY_DEFAULT_PARENT[party_doctype]

			def depth(name, seen=()):
				parent = parents.get(name, "")
				if not parent or parent not in parents or parent in seen:
					return 0
				return 1 + depth(parent, seen + (name,))

			for name in sorted(parents, key=lambda value: (depth(value), value)):
				if name.startswith("All "):
					continue
				parent = parents.get(name) or ""
				if not parent or parent not in parents or parent.startswith("All "):
					parent = base
				messages.append(
					{
						"metadata": {"type": "Group", "action": "create", "name": name},
						"name": name,
						"parent": parent,
					}
				)
		return messages

	def _apply_party_groups(self, batches):
		"""Place each party under its ERPNext group when Tally has that group."""
		if not any(
			batch.get("key") in ("customers", "suppliers") and batch.get("tallymessage")
			for batch in batches
		):
			return 0
		if getattr(self, "_tally_group_names", None) is None:
			request = build_collection_export(
				self.config.tally_company, "ETGroupNames", "Group", ("Name",)
			)
			rows = parse_collection_export(self.tally.export_collection(request), ("GROUP",))
			self._tally_group_names = {master_name(row) for row in rows if master_name(row)}
		groups = self._tally_group_names
		if not groups:
			return 0

		assignments = {}
		for party_doctype, field in PARTY_GROUP_FIELD.items():
			try:
				rows = self._erpnext_rows(party_doctype, ["name", field])
			except Exception as exc:
				LOGGER.warning("Could not read %s groups: %s", party_doctype, exc)
				continue
			for row in rows:
				group = str(row.get(field) or "").strip()
				if group:
					assignments[row["name"]] = group

		applied = 0
		for batch in batches:
			if batch.get("key") not in ("customers", "suppliers"):
				continue
			for message in batch.get("tallymessage") or []:
				group = assignments.get(message_name(message))
				if group and group in groups:
					message["parent"] = group
					applied += 1
		return applied

	def _existing_names(self, batch_key):
		collection = EXISTING_MASTER_COLLECTIONS.get(batch_key)
		if not collection:
			return set()
		object_type, tags = collection
		if object_type in self._existing_names_by_type:
			names = self._existing_names_by_type[object_type]
			self._trace_write(
				"lookup_cached",
				batch_key=batch_key,
				object_type=object_type,
				count=len(names),
			)
			return names
		collection_name = f"ETExisting{object_type.replace(' ', '')}"
		request = build_collection_export(
			self.config.tally_company,
			collection_name,
			object_type,
			("Name",),
		)
		self._trace_write(
			"lookup_start",
			batch_key=batch_key,
			object_type=object_type,
			collection=collection_name,
			tally_company=self.config.tally_company,
		)
		try:
			response = self.tally.export_collection(request)
			records = parse_collection_export(response, tags, raise_on_error=True)
		except Exception as exc:
			self._trace_write(
				"lookup_error",
				batch_key=batch_key,
				object_type=object_type,
				error=str(exc)[:4000],
				error_type=type(exc).__name__,
			)
			raise
		names = {master_name(row) for row in records if master_name(row)}
		self._existing_names_by_type[object_type] = names
		self._trace_write(
			"lookup_result",
			batch_key=batch_key,
			object_type=object_type,
			count=len(names),
			**self._trace_names([{"name": name} for name in sorted(names)], limit=200),
		)
		LOGGER.info("Existing Tally %s masters: %s", object_type, len(names))
		return names

	@staticmethod
	def _apply_actions(messages, existing_names):
		existing_folded = {name.casefold() for name in existing_names}
		for message in messages:
			metadata = message.setdefault("metadata", {})
			name = message.get("name") or metadata.get("name") or ""
			metadata["action"] = "alter" if str(name).casefold() in existing_folded else "create"
			existing_folded.add(str(name).casefold())

	def _run_batches(self, batches, batch_size, cancel_event):
		results = []
		failed = False
		was_cancelled = False
		for batch in batches:
			parts, messages = batch_parts(batch)
			if is_cancelled(cancel_event):
				was_cancelled = True
				result = batch_result(
					parts,
					"Cancelled",
					"Cancelled by operator",
					total=len(messages),
				)
			elif failed:
				result = batch_result(
					parts,
					"Skipped",
					"Skipped after an earlier batch failed",
					total=len(messages),
				)
			elif not messages:
				result = batch_result(parts, "Success", "Nothing to sync")
			else:
				try:
					existing_names = self._existing_names(parts["key"])
				except Exception as exc:
					result = batch_result(
						parts,
						"Failed",
						f"{parts['label']} lookup failed: {exc}"[:4000],
						errors=len(messages),
						total=len(messages),
					)
					LOGGER.warning("Master lookup %s failed: %s", parts["key"], exc)
				else:
					if parts["key"] == "units":
						# Units do not support aliases and altering a unit that is
						# already used by stock/vouchers can crash TallyPrime.
						# Keep existing units untouched; only create new ones.
						existing_folded = {name.casefold() for name in existing_names}
						skipped = [
							message
							for message in messages
							if message_name(message).casefold() in existing_folded
						]
						messages[:] = [
							message
							for message in messages
							if message_name(message).casefold() not in existing_folded
						]
						if skipped:
							self._trace_write(
								"skip_existing",
								batch_key=parts["key"],
								reason="existing Tally units are never altered",
								count=len(skipped),
								**self._trace_names(skipped, limit=200),
							)
						if not messages:
							result = batch_result(
								parts,
								"Success",
								"All Tally units already exist; existing units were not altered",
							)
						else:
							result = self._run_batch(
								parts, messages, batch_size, cancel_event, existing_names
							)
					else:
						result = self._run_batch(
							parts, messages, batch_size, cancel_event, existing_names
						)
			if result["status"] == "Cancelled":
				was_cancelled = True
			if result["status"] in {"Failed", "Cancelled"}:
				failed = True
			self._trace_write("batch_result", **result)
			results.append(result)
		return results, failed, was_cancelled

	def _run_batch(self, parts, messages, batch_size, cancel_event, existing_names=None):
		# TallyPrime answers "BAD UNIT NAME" for a unit it cannot name, and a
		# rejected name can leave the import request unusable. Screen them out
		# here so one unsupported ERPNext UOM cannot fail the whole batch.
		rejected_names = []
		if parts["key"] == "units" and messages:
			accepted = []
			for row in messages:
				reason = unit_name_error(message_name(row))
				if reason:
					rejected_names.append((message_name(row), reason))
				else:
					accepted.append(row)
			if rejected_names:
				self._trace_write(
					"unit_name_rejected",
					batch_key=parts["key"],
					count=len(rejected_names),
					reason=rejected_names[0][1],
					names=[name for name, _ in rejected_names][:200],
				)
			messages = accepted
		if not messages:
			if rejected_names:
				sample = ", ".join(name for name, _ in rejected_names[:5])
				return batch_result(
					parts,
					"Failed",
					(
						f"{len(rejected_names)} unit(s) cannot be created in TallyPrime"
						f" because {rejected_names[0][1]}. Rename them in ERPNext, "
						f"for example: {sample}"
					)[:4000],
					errors=len(rejected_names),
				)
			return batch_result(parts, "Success", "Nothing to sync")

		created = altered = ignored = errors = requests = 0
		status = "Success"
		message = ""
		rejected_items = []
		rejected_ledgers = []
		offset = 0
		while offset < len(messages):
			if is_cancelled(cancel_event):
				status = "Cancelled"
				message = "Cancelled by operator"
				break
			chunk = messages[offset : offset + batch_size]
			try:
				if existing_names is not None:
					self._apply_actions(chunk, existing_names)
				if parts["key"] == "account_ledgers":
					for row in chunk:
						if row.get("metadata", {}).get("action") == "alter":
							row.pop("affectsstock", None)
				while self._request_size(chunk) > MAX_MASTER_REQUEST_BYTES and len(chunk) > 1:
					chunk = chunk[:max(1, len(chunk) // 2)]
				request_bytes = self._request_size(chunk)
				if request_bytes > MAX_MASTER_REQUEST_BYTES:
					raise BridgeRequestError("A single master exceeds the safe 64 KiB request limit")
				actions = {}
				for row in chunk:
					action = row.get("metadata", {}).get("action") or "create"
					actions[action] = actions.get(action, 0) + 1
				self._trace_write(
					"chunk_start",
					batch_key=parts["key"],
					offset=offset,
					size=len(chunk),
					bytes=request_bytes,
					actions=actions,
					batch_size=batch_size,
					**self._trace_names(chunk, limit=25),
				)
				requests += 1
				started = time.monotonic()
				imported = self._import_chunk(chunk, parts["key"])
				elapsed = time.monotonic() - started
				offset += len(chunk)
				# Reduce future work before a slow response becomes a timeout.
				target = min(2.0, float(getattr(self.config, "request_timeout_seconds", 30)) / 5)
				if elapsed > target:
					batch_size = max(1, min(batch_size, len(chunk)) // 2)
				self._trace_write(
					"chunk_result",
					batch_key=parts["key"],
					size=len(chunk),
					seconds=round(elapsed, 3),
					success=bool(imported.success),
					created=imported.created,
					altered=imported.altered,
					ignored=imported.ignored,
					errors=imported.errors,
					message=str(imported.message or "")[:4000],
					next_batch_size=batch_size,
				)
				LOGGER.info("Master chunk %s: records=%s seconds=%.2f next_size=%s",
					parts["key"], len(chunk), elapsed, batch_size)
			except Exception as exc:
				status = "Failed"
				chunk_names = ", ".join(message_name(row) for row in chunk[:5])
				self._trace_write(
					"chunk_error",
					batch_key=parts["key"],
					offset=offset,
					size=len(chunk),
					error=str(exc)[:4000],
					error_type=type(exc).__name__,
					**self._trace_names(chunk, limit=25),
				)
				message = (
					f"{parts['label']} batch failed: {exc} "
					f"[chunk: {chunk_names}]"
				)[:4000]
				errors += len(chunk)
				LOGGER.warning("Master batch %s failed: %s", parts["key"], exc)
				break
			if (
				retryable_batch_rejection(imported)
				and len(chunk) > 1
				and parts["key"] in LEDGER_BATCH_KEYS
			):
				# One rejected party used to abort the whole batch. Retry the
				# records one at a time and keep the ones Tally accepts. Names
				# are not changed: a renamed ledger would break its identity.
				salvaged = self._import_ledgers_individually(chunk, rejected_ledgers)
				created += salvaged["created"]
				altered += salvaged["altered"]
				ignored += salvaged["ignored"]
				errors += salvaged["errors"]
				if rejected_ledgers:
					self._trace_write(
						"ledger_rejected",
						batch_key=parts["key"],
						count=len(rejected_ledgers),
						names=rejected_ledgers[:200],
					)
				continue
			if retryable_batch_rejection(imported) and parts["key"] == "items" and len(chunk) > 1:
				# Tally rejects an item it cannot read without naming it, which
				# used to stop the whole run. Retry one at a time so the items
				# Tally accepts still land.
				salvaged = self._import_items_individually(chunk, rejected_items)
				created += salvaged["created"]
				altered += salvaged["altered"]
				ignored += salvaged["ignored"]
				errors += salvaged["errors"]
				if rejected_items:
					self._trace_write(
						"item_rejected",
						batch_key=parts["key"],
						count=len(rejected_items),
						names=rejected_items[:200],
					)
				continue
			created += imported.created
			altered += imported.altered + imported.combined
			ignored += imported.ignored
			errors += imported.errors
			if not imported.success:
				status = "Failed"
				message = imported.message or f"{parts['label']} was rejected by Tally"
				LOGGER.warning("Master batch %s rejected: %s", parts["key"], message)
				break
			if existing_names is not None:
				existing_names.update(message_name(row) for row in chunk)

		if rejected_names and status == "Success":
			status = "Failed"
			errors += len(rejected_names)
			message = (
				f"Skipped {len(rejected_names)} unit(s) whose names TallyPrime cannot "
				f"accept ({rejected_names[0][1]}). First: "
				+ ", ".join(name for name, _ in rejected_names[:5])
			)[:4000]
		if rejected_items and status == "Success":
			status = "Failed"
			message = (
				f"{len(rejected_items)} item(s) were rejected by Tally and skipped. "
				"First: " + ", ".join(rejected_items[:5])
			)[:4000]
		if rejected_ledgers and status == "Success":
			status = "Failed"
			message = (
				f"{len(rejected_ledgers)} ledger(s) were rejected by Tally and skipped. "
				"First: " + ", ".join(rejected_ledgers[:5])
			)[:4000]
		if status == "Success":
			LOGGER.info(
				"Master batch %s complete: created=%s altered=%s ignored=%s errors=%s requests=%s",
				parts["key"],
				created,
				altered,
				ignored,
				errors,
				requests,
			)
		return batch_result(
			parts,
			status,
			message,
			created=created,
			altered=altered,
			ignored=ignored,
			errors=errors,
			requests=requests,
			total=len(messages),
		)

	def _request(self, chunk):
		return {
			"static_variables": [
				{"name": "svMstImportFormat", "value": "jsonex"},
				{"name": "svCurrentCompany", "value": self.config.tally_company},
			],
			"tallymessage": chunk,
		}

	def _request_size(self, chunk):
		return len(json.dumps(self._request(chunk), ensure_ascii=False).encode("utf-8"))

	def _import_chunk(self, chunk, batch_key=""):
		if batch_key == "units":
			# TallyPrime's JSON importer can open a modal when importing units.
			from .xml_gateway import build_unit_import

			result = self.tally.import_xml(build_unit_import(self.config.tally_company, chunk))
		else:
			result = self.tally.import_json(self._request(chunk), "All Masters")
		applied = result.created + result.altered + result.combined
		if result.success and (applied != len(chunk) or result.ignored):
			return replace(
				result, success=False,
				message=f"Tally confirmed {applied} of {len(chunk)} master writes (ignored={result.ignored})",
			)
		return result

	def _safe_summary(self):
		try:
			return self.summary(), ""
		except Exception as exc:
			LOGGER.warning("Could not read master summary: %s", exc)
			return {}, str(exc)
