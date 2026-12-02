"""Schematic manifest bus and array regressions using synthetic circuits."""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import uuid

import pytest

from tests.test_daemon_lifecycle_live import sessions
from virtuoso_bridge.virtuoso.schematic.instance_properties import (
    PLANNED_PROPERTIES,
    verify_instance_properties,
)
from virtuoso_bridge.virtuoso.schematic.manifest import (
    _bind_instance_term,
    _mapped_parameters,
    _read_master_offsets,
    _set_instance_properties,
    _verify_mapped_parameters,
    _wire_on_net,
    load_process_map,
    load_schematic_manifest,
    plan_manifest_circuit,
)


FIXTURE = Path(__file__).resolve().parents[1] / (
    "examples/01_virtuoso/schematic_manifest/native-vector.example.json"
)


def _process(library, devices=None):
    if devices is None:
        devices = {
            "vector_child": {"library": library, "cell": "vector_child", "pinOffsets": {"B<0:1>": [-16, 0]}},
            "tap_sink": {"library": library, "cell": "tap_sink", "pinOffsets": {"K": [-16, 0]}},
        }
    return {
        "schema": "virtuoso-bridge-process-map-v1", "gridUnit": 0.0625,
        "sourceScaleInGridUnits": 16, "localLabelStubInGridUnits": 4,
        "processes": {"test": {"outputLibrary": library, "devices": devices}},
    }


def test_projects_ordered_members_with_an_aggregate_geometry():
    source = load_schematic_manifest(FIXTURE)["circuits"][-1]
    prepared, layout = plan_manifest_circuit(source, _process("Fixture"), "test")
    instances = {row["reference"]: row for row in prepared["instances"]}
    assert set(instances) == {"X1", "X2", "X3", "XD<1:0>", "XU<0:1>"}
    assert prepared["nativeArrayMembers"] == {
        "XD<1:0>": ("XD<1>", "XD<0>"),
        "XU<0:1>": ("XU<0>", "XU<1>"),
    }
    assert instances["X1"]["nodes"][0]["netName"] == "A<1>,A<0>"
    assert instances["XD<1:0>"]["nodes"][0]["netName"] == "D0,D1,D2,D3"
    assert instances["XU<0:1>"]["nodes"][0]["netName"] == "U0,U1,U2,U3"
    left, right, tap = layout["routes"]
    assert left["netName"] == right["netName"] == "A<1>,A<0>"
    assert left["points"][-1] == right["points"][0] == tap["points"][0]
    assert tap["netName"] == "A<1>"
    assert source["instances"][4]["sourcePosition"] is None
    assert prepared["netAliases"] == {"A<1>": ["branch_high"]}


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: c["ports"][0].update(netNames=["A<1>", "A<0>", "D0"]), "has width 2; expected 3"),
        (lambda c: c["instanceGroups"][0].update(reference="XD<1:2:0>"), "not a native schematic name"),
        (lambda c: c["instances"][4].update(sourcePosition={"x": 1, "y": 2}), "has a separate placement"),
        (lambda c: c["instances"][4].update(sourceParameters={"r": 3}), "different master or parameters"),
        (lambda c: c["sourceGeometry"]["routes"][-1].update(netName="D0"), "junction is on a different net"),
        (lambda c: c.update(netAliases={"A<1>": ["D0"]}), "already assigned"),
    ],
)
def test_native_preflight_rejects_unrepresentable_connections(change, message):
    manifest = deepcopy(load_schematic_manifest(FIXTURE))
    change(manifest["circuits"][-1])
    with pytest.raises(ValueError, match=message):
        load_schematic_manifest(manifest)


def _stored_properties_fixture():
    source = load_schematic_manifest(FIXTURE)["circuits"][-1]
    source["sourceDocumentId"] = "parent-document"
    instance = next(row for row in source["instances"] if row["reference"] == "X2")
    instance["sourceParameters"] = {"value": "{testValue * 2}"}
    mapping = _process("Fixture")
    process = mapping["processes"]["test"]
    process["devices"]["tap_sink"]["parameterMap"] = {"value": "c"}
    process["sourceInstanceProperties"] = {
        "parent-document": {
            instance["id"]: {"cdf": {"c": "testValue * 2"}, "nlAction": "ignore", "lvsIgnore": True}
        }
    }
    return source, mapping, instance["id"]


def test_source_oa_properties_apply_after_callbacks_and_verify_stored_values():
    source, mapping, identity = _stored_properties_fixture()
    prepared, _ = plan_manifest_circuit(source, load_process_map(mapping), "test")
    instance = next(row for row in prepared["instances"] if row["id"] == identity)
    unmodified = next(row for row in source["instances"] if row["id"] == identity)
    assert PLANNED_PROPERTIES not in unmodified
    assert [row["id"] for row in prepared["instances"] if PLANNED_PROPERTIES in row] == [identity]
    device = mapping["processes"]["test"]["devices"]["tap_sink"]
    assert _mapped_parameters(instance, device) == {"c": "testValue * 2"}
    skill = _set_instance_properties(instance, device)
    assert skill.index("cdfUpdateInstParam(rbInst)") < skill.index('dbReplaceProp(rbInst "c" "string" "testValue * 2")')
    assert 'dbReplaceProp(rbInst "nlAction" "string" "ignore")' in skill
    assert 'dbReplaceProp(rbInst "lvsIgnore" "boolean" t)' in skill
    data = {"param_evidence": {
        "stored": {"c": "testValue * 2", "nlAction": "ignore", "lvsIgnore": "TRUE"},
        "stored_types": {"c": "string", "nlAction": "string", "lvsIgnore": "boolean"},
    }}
    assert verify_instance_properties(instance, data) == []
    data["param_evidence"]["stored_types"]["lvsIgnore"] = "string"
    del data["param_evidence"]["stored"]["nlAction"]
    assert verify_instance_properties(instance, data) == [
        "X2.nlAction stored OA property differs", "X2.lvsIgnore stored OA property differs",
    ]


def test_stored_cdf_conflict_and_unknown_instance_fail_in_preflight():
    source, mapping, identity = _stored_properties_fixture()
    rows = mapping["processes"]["test"]["sourceInstanceProperties"]["parent-document"]
    rows[identity]["cdf"]["c"] = "unrelated"
    with pytest.raises(ValueError, match="conflict with stored CDF"):
        plan_manifest_circuit(source, load_process_map(mapping), "test")
    rows["no-such-occurrence"] = rows.pop(identity)
    with pytest.raises(ValueError, match="unknown instance IDs"):
        plan_manifest_circuit(source, load_process_map(mapping), "test")


def test_explicit_driver_equal_to_master_default_is_stored_after_callbacks():
    source, mapping, identity = _stored_properties_fixture()
    process = mapping["processes"]["test"]
    del process["sourceInstanceProperties"]
    device = process["devices"]["tap_sink"]
    device["parameterMap"] = {"m": "count", "nf": "segments"}
    item = next(row for row in source["instances"] if row["id"] == identity)
    item.update(sourceParameters={"m": "1"}, persistMappedParameters=True)
    prepared, _ = plan_manifest_circuit(source, load_process_map(mapping), "test")
    explicit = next(row for row in prepared["instances"] if row["id"] == identity)
    command = _set_instance_properties(explicit, device)
    assert command.index('evalstring(rbCallback)') < command.index('cdfUpdateInstParam(rbInst)')
    assert command.index('cdfUpdateInstParam(rbInst)') < command.index('dbReplaceProp(rbInst "count" rbPropType rbVal)')
    assert '(integerp(rbVal) "int")' in command
    assert '"segments"' not in command
    readback = {"params": {"count": "1", "segments": "4"}, "param_evidence": {"stored": {}}}
    assert _verify_mapped_parameters(explicit, readback, device) == ["X2.count explicit OA property differs"]
    readback["param_evidence"]["stored"]["count"] = "1"
    assert _verify_mapped_parameters(explicit, readback, device) == []

    explicit["sourceParameters"].clear()
    assert 'cdfUpdateInstParam' not in _set_instance_properties(explicit, device)
    assert _verify_mapped_parameters(explicit, readback, device) == []


def test_stored_cdf_rejects_individual_array_policy_and_reserved_storage_names():
    source, mapping, identity = _stored_properties_fixture()
    rows = mapping["processes"]["test"]["sourceInstanceProperties"]["parent-document"]
    rows[source["instanceGroups"][0]["memberIds"][-1]] = {"nlAction": "ignore"}
    with pytest.raises(ValueError, match="individual native array"):
        plan_manifest_circuit(source, load_process_map(mapping), "test")
    rows[identity]["cdf"]["vbSourceId"] = "other-occurrence"
    with pytest.raises(ValueError, match="stored CDF strings"):
        load_process_map(mapping)


def test_native_wires_and_pins_reuse_the_created_oa_net():
    wire = _wire_on_net((0, 0), (1, 0), "v,v", label=True, bus=True, native=True)
    pin = _bind_instance_term("X<0:1>", "B", "v,v", native=True)
    assert 'rbNet = vbNativeNets["v,v"]' in wire
    assert 'rbNet = vbNativeNets["v,v"]' in pin
    assert 'rbNet = car(setof(x cv~>nets x~>name == "v"))' in _bind_instance_term("X", "B", "v")


def _install_basic(session, library, path, *, create=False):
    basic = Path(os.environ["VB_TEST_BASIC_LIB"])
    if not basic.is_dir():
        pytest.fail("VB_TEST_BASIC_LIB must name the installed basic library directory")
    if create:
        session["evaluate"](f'ddCreateLib("{library}" {json.dumps(str(path))})')
    with (session["cwd"] / "cds.lib").open("w") as config:
        config.write(f"DEFINE basic {basic}\nDEFINE {library} {path}\n")
    session["evaluate"]("ddUpdateLibList()")
    assert session["evaluate"]('ddGetObj("basic" "ipin" "symbol")') != "nil"


def _independent_top_read(library):
    return f'''
let((cv vPort one high low branch near far down up da db ua ub alias)
  cv = dbOpenCellViewByType("{library}" "vector_parent" "schematic" "schematic" "r")
  unless(cv error("could not reopen parent"))
  unwindProtect(progn(
    vPort = car(setof(terminal cv~>terminals terminal~>name == "A<1:0>"))
    high = dbFindSigByName(cv "A<1>")
    low = dbFindSigByName(cv "A<0>")
    unless(high && low && high != low && equal(vPort~>net~>signals list(high low))
      error("parent formal bits wrong"))
    one = car(dbFindMemInstByName(cv "X1"))
    unless(one~>master~>libName == "{library}" &&
           one~>master~>cellName == "vector_child" && one~>master~>viewName == "symbol"
      error("wrong master view"))
    branch = car(setof(it one~>instTerms it~>term~>name == "B<0:1>"))
    unless(equal(branch~>net~>signals list(high low)) error("reversed call lanes wrong"))
    near = car(car(dbFindMemInstByName(cv "X2"))~>instTerms)
    far = car(car(dbFindMemInstByName(cv "X3"))~>instTerms)
    unless(equal(near~>net~>signals list(high)) && equal(far~>net~>signals list(high))
      error("tap islands are not both on the high bit"))
    alias = dbGetPropByName(cv "vbManifestNetAliases")
    unless(alias && rexMatchp("branch_high" alias~>value) && !dbFindSigByName(cv "branch_high")
      error("display alias became an electrical signal or was lost"))
    da = dbFindMemInstByName(cv "XD<1>")
    db = dbFindMemInstByName(cv "XD<0>")
    ua = dbFindMemInstByName(cv "XU<0>")
    ub = dbFindMemInstByName(cv "XU<1>")
    down = car(da)
    up = car(ua)
    unless(down && up && down == car(db) && up == car(ub) && down != up &&
           down~>numInst == 2 && up~>numInst == 2 &&
           equal(dbProduceMemName(down~>name) list("XD<1>" "XD<0>")) &&
           equal(dbProduceMemName(up~>name) list("XU<0>" "XU<1>"))
      error("wrong native array membership"))
    unless(equal(cadr(da) 0) && equal(cadr(db) 1) && equal(cadr(ua) 0) && equal(cadr(ub) 1)
      error("wrong native array member index"))
    unless(equal(foreach(mapcar sig car(down~>instTerms)~>net~>signals sig~>name)
                 list("D0" "D1" "D2" "D3")) &&
           equal(foreach(mapcar sig car(up~>instTerms)~>net~>signals sig~>name)
                 list("U0" "U1" "U2" "U3"))
      error("wrong ordered array member nets"))
    unless(length(setof(i cv~>instances i~>purpose != "pin")) == 5
      error("a folded member was separately placed"))
    t
  ) dbClose(cv)))
'''


@pytest.mark.skipif(
    sys.platform != "linux" or os.getenv("VB_RUN_NATIVE_MANIFEST_TESTS") != "1",
    reason="set VB_RUN_NATIVE_MANIFEST_TESTS=1 on a licensed Linux Virtuoso host",
)
def test_native_manifest_after_independent_reopen(sessions, tmp_path):
    library = "VB_V3_" + uuid.uuid4().hex[:12]
    scratch = tmp_path / "oa"
    writer = sessions("native-manifest-writer")
    _install_basic(writer, library, scratch, create=True)
    client = writer["client"]
    basic_device = {"library": "basic", "cell": "ipin"}
    basic_device["pinOffsets"] = _read_master_offsets(client, basic_device, 0.0625)
    for leaf in ("vector_child", "tap_sink"):
        outcome = client.schematic.import_manifest(
            FIXTURE, _process(library, {"pin": basic_device}), cells=[leaf],
        )
        assert outcome["passed"]
        check = outcome["circuits"][0]["finalCheck"]
        assert check["saved"] and check["check_error_count"] == 0
        client.symbol.generate_from_schematic(library, leaf)
    devices = _process(library)["processes"]["test"]["devices"]
    for device in devices.values():
        device["pinOffsets"] = _read_master_offsets(client, device, 0.0625)
    result = client.schematic.import_manifest(
        FIXTURE, _process(library, devices), cells=["vector_parent"]
    )["circuits"][0]
    assert result["finalCheck"]["saved"] and result["finalCheck"]["check_error_count"] == 0
    assert result["verification"]["passed"]
    assert result["instances"] == 5 and result["logicalInstances"] == 7
    reader = sessions("native-manifest-reader")
    _install_basic(reader, library, scratch)
    assert reader["evaluate"](_independent_top_read(library)) == "t"
    assert reader["evaluate"](f'''
let((cv symbol term)
  cv = dbOpenCellViewByType("{library}" "vector_child" "schematic" "schematic" "r")
  symbol = dbOpenCellViewByType("{library}" "vector_child" "symbol" "schematicSymbol" "r")
  unwindProtect(progn(
    term = car(cv~>terminals)
    unless(term~>name == "B<0:1>" && term~>direction == "input" &&
           equal(foreach(mapcar s term~>net~>signals s~>name) list("B<0>" "B<1>")) &&
           car(symbol~>terminals)~>name == "B<0:1>"
      error("child formal interface not retained"))
    t
  ) progn(dbClose(symbol) dbClose(cv))))
''') == "t"
