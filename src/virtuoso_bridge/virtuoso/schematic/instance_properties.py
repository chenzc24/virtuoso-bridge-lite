"""Explicit OpenAccess instance properties for native schematic imports."""

from collections.abc import Mapping
import re


PROPERTY_ROWS = "sourceInstanceProperties"
PLANNED_PROPERTIES = "_sourceInstanceProperties"
_CDF_NAME = re.compile(r"[A-Za-z_]\w*", re.ASCII)
_RESERVED_NAMES = {"nlAction", "lvsIgnore", "vbSourceId", "vbSourceTarget"}


def validate_source_instance_properties(documents):
    if not isinstance(documents, Mapping):
        raise ValueError(f"{PROPERTY_ROWS} must be an object keyed by source document ID")
    for document, instances in documents.items():
        if not isinstance(document, str) or not document or not isinstance(instances, Mapping):
            raise ValueError(f"{PROPERTY_ROWS} requires source document IDs and instance tables")
        for identity, row in instances.items():
            label = f"{PROPERTY_ROWS}[{document!r}][{identity!r}]"
            if (not isinstance(identity, str) or not identity or not isinstance(row, Mapping)
                    or not row or set(row) - {"cdf", "nlAction", "lvsIgnore"}):
                raise ValueError(f"{label} requires an ID and supported OA properties")
            cdf = row.get("cdf", {})
            if not isinstance(cdf, Mapping) or any(
                not isinstance(name, str) or not _CDF_NAME.fullmatch(name) or name in _RESERVED_NAMES
                or not isinstance(value, str) or "\0" in value for name, value in cdf.items()
            ):
                raise ValueError(f"{label}.cdf requires named, stored CDF strings")
            if "nlAction" in row and row["nlAction"] != "ignore":
                raise ValueError(f"{label}.nlAction must be 'ignore'")
            if "lvsIgnore" in row and not isinstance(row["lvsIgnore"], bool):
                raise ValueError(f"{label}.lvsIgnore must be a boolean")


def bind_source_instance_properties(source, prepared, process):
    for item in prepared["instances"]:
        item.pop(PLANNED_PROPERTIES, None)
    documents = process.get(PROPERTY_ROWS, {})
    if not documents or source.get("nativeConnectivity") is not True:
        return
    rows = documents.get(source.get("sourceDocumentId"), {})
    if not rows:
        return
    validate_source_instance_properties({source["sourceDocumentId"]: rows})
    grouped = {member for group in source.get("instanceGroups", []) for member in group["memberIds"]}
    if rows.keys() & grouped:
        raise ValueError(f"{PROPERTY_ROWS} cannot address an individual native array member")
    identities = {row["id"] for row in prepared["instances"]}
    if unmatched := rows.keys() - identities:
        raise ValueError(f"{PROPERTY_ROWS} has unknown instance IDs: {sorted(unmatched)!r}")
    for item in prepared["instances"]:
        identity = item["id"]
        if identity in rows:
            item[PLANNED_PROPERTIES] = rows[identity]


def match_cdf_storage(item, mapped, equivalent):
    """Keep process-map CDF evidence consistent with the assigned parameters."""
    saved = item.get(PLANNED_PROPERTIES, {}).get("cdf", {})
    for name in mapped.keys() & saved.keys():
        if mapped[name] == "{" + saved[name] + "}":
            # SPICE's outer expression delimiters are not part of the OA CDF value.
            mapped[name] = saved[name]
        elif not equivalent(mapped[name], saved[name]):
            raise ValueError(f"{item['reference']}.{name}: parameters conflict with stored CDF evidence")
    return mapped


def instance_property_commands(item, quote):
    properties = item.get(PLANNED_PROPERTIES, {})
    cdf = properties.get("cdf", {})
    if cdf:
        yield "rbICDF=cdfGetInstCDF(rbInst)"
        yield 'unless(rbICDF error("native property replay requires an instance CDF"))'
        for name, value in cdf.items():
            missing = quote(f"Unknown stored CDF parameter {name}")
            failed = quote(f"Stored CDF write failed for {name}")
            yield f"unless(get(rbICDF {quote(name)}) error({missing}))"
            yield f'unless(dbReplaceProp(rbInst {quote(name)} "string" {quote(value)}) error({failed}))'
    if "nlAction" in properties:
        yield 'unless(dbReplaceProp(rbInst "nlAction" "string" "ignore") error("nlAction write failed"))'
    if "lvsIgnore" in properties:
        value = "t" if properties["lvsIgnore"] else "nil"
        yield f'unless(dbReplaceProp(rbInst "lvsIgnore" "boolean" {value}) error("lvsIgnore write failed"))'


def verify_instance_properties(expected, actual):
    planned = expected.get(PLANNED_PROPERTIES)
    if not planned:
        return []
    evidence = actual.get("param_evidence", {})
    stored, types = evidence.get("stored", {}), evidence.get("stored_types", {})
    expected_values = {name: ("string", value) for name, value in planned.get("cdf", {}).items()}
    if "nlAction" in planned:
        expected_values["nlAction"] = ("string", planned["nlAction"])
    if "lvsIgnore" in planned:
        expected_values["lvsIgnore"] = ("boolean", "TRUE" if planned["lvsIgnore"] else "FALSE")
    return [f"{expected['reference']}.{name} stored OA property differs"
            for name, (kind, value) in expected_values.items()
            if types.get(name) != kind or name not in stored or stored[name] != value]
