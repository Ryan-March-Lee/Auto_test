"""设备表单设备登记事务契约（S2）。

只使用临时设备表验证：锁内重读/判重、冻结标签分配、只追加目标、非目标条目原样保留、
原子替换前失败不变、替换后释放异常附带只读核对所需字段，以及受控并发交错。
不运行或替代正式验收；S3 才会把释放异常核对接入生产应用端口。
"""

from __future__ import annotations

import copy
import errno
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import infrastructure.persistence.instrument_registry as registry_module
import infrastructure.persistence.instrument_registry_lock as registry_lock_module
from domain.instruments.models import (
    DeviceStatus,
    InstrumentEndpoint,
    InstrumentIdentity,
    make_device_key,
    normalize_full_code,
    normalize_model,
    normalize_role,
    normalize_vendor,
)
from infrastructure.filesystem.atomic_json import read_json
from infrastructure.persistence.instrument_registry import (
    SCHEMA_VERSION,
    InstrumentRegistry,
    InstrumentRegistryCommitPendingError,
    InstrumentRegistryError,
    InstrumentRegistryLabelGenerationError,
    InstrumentRegistryLockError,
    InstrumentRegistryTargetExistsError,
)
from infrastructure.persistence.instrument_registry_lock import active_registry_lock_count

DP832A_IDN = "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16"
SMW_IDN = "Rohde&Schwarz,SMW200A,1412.0000K02/105462,5.20.043.47"


def _document(*entries):
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": "2026-10-29T12:00:00+08:00",
        "instruments": list(entries),
    }


def _old_entry(full_code, *, label=None, role="", model="DP832A", **extra):
    entry = {
        "vendor": "RIGOL TECHNOLOGIES",
        "model": model,
        "full_code": full_code,
        "order_no": None,
        "firmware": None,
        "options": [],
        "status": "online",
        "current_ip": "",
        "notes": None,
        "role": role,
        "first_seen_at": "2026-01-01T00:00:00+08:00",
        "last_seen_at": "2026-01-02T00:00:00+08:00",
        "known_ips": [],
    }
    if label is not None:
        entry["label"] = label
    entry.update(extra)
    return entry


def _endpoint(ip="192.168.1.210"):
    return InstrumentEndpoint(
        ip=ip,
        mac="00:e0:33:05:c5:fe",
        idn_port=5025,
        scpi_port=5025,
        visa_address=" TCPIP0::192.168.1.210::inst0::INSTR ",
        source="",
        last_seen_at="2026-12-21T10:00:00+08:00",
    )


def _target_entry_matches(entry, expected):
    if not isinstance(entry, dict):
        return False
    try:
        key = make_device_key(
            entry.get("vendor"), normalize_full_code(entry.get("full_code"))
        )
    except ValueError:
        return False
    if key != expected["device_key"]:
        return False
    return (
        normalize_vendor(entry.get("vendor")) == expected["vendor"]
        and normalize_model(entry.get("model")) == expected["model"]
        and normalize_full_code(entry.get("full_code")) == expected["full_code"]
        and normalize_role(entry.get("role")) == expected["role"]
        and entry.get("current_ip") == expected["ip"]
        and entry.get("label") == expected["label"]
    )


def _read_only_check(error, reader=read_json):
    """测试作用域的只读核对模拟；生产只读端口与接线归 S3，不新增生产 API。"""
    try:
        payload = reader(error.path)
    except Exception as exc:  # noqa: BLE001 - 读盘失败统一归为未确认
        return "unconfirmed", f"read_failed: {exc}"
    if not isinstance(payload, dict) or not isinstance(payload.get("instruments"), list):
        return "unconfirmed", "invalid_document"
    matching_keys = []
    for entry in payload["instruments"]:
        if not isinstance(entry, dict):
            continue
        try:
            key = make_device_key(
                entry.get("vendor"), normalize_full_code(entry.get("full_code"))
            )
        except ValueError:
            continue
        if key == error.device_key:
            matching_keys.append(entry)
    if not matching_keys:
        return "unconfirmed", "missing"
    if len(matching_keys) != 1:
        return "unconfirmed", "duplicate_target"
    if not _target_entry_matches(matching_keys[0], error.expected):
        return "unconfirmed", "mismatch"
    return "confirmed", matching_keys[0]


class RegistrationTransactionTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "instruments.json"

    def write(self, document):
        self.path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def assert_lock_clean(self):
        self.assertEqual(active_registry_lock_count(), 0)


class RegistrationSuccessTests(RegistrationTransactionTestCase):
    def test_appends_single_target_schema_4_and_preserves_non_target_semantics(self):
        missing_label_power = _old_entry(
            "DP8B214901519",
            role="",
            calibration_due={"date": "2027-03-01", "note": "keep"},
        )
        self.assertNotIn("label", missing_label_power)
        history_entry = _old_entry(
            "OLD-HISTORY",
            label="OLDH",
            role="",
            model="OLD",
            current_ip="192.168.1.50",
            known_ips=[
                {
                    "ip": "192.168.1.50",
                    "mac": "AA-BB-CC-DD-EE-FF",
                    "idn_port": 5555,
                    "visa_address": "TCPIP0::192.168.1.50::inst0::INSTR",
                    "source": "manual",
                    "last_seen": "2026-01-03T00:00:00+08:00",
                    "extra_endpoint_field": [1, 2],
                },
                {
                    "ip": "192.168.1.40",
                    "mac": None,
                    "last_seen": "2025-12-01T00:00:00+08:00",
                },
            ],
            unknown_top={"keep": True},
        )
        document = _document(missing_label_power, history_entry)
        document["custom_metadata"] = {"preserve": ["a", "b"]}
        self.write(document)
        before = self.path.read_bytes()
        before_document = copy.deepcopy(document)

        registry = InstrumentRegistry.load(self.path)
        identity = InstrumentIdentity.from_idn(SMW_IDN)
        endpoint = _endpoint()
        created = registry.register_new(identity, "signal_generator", endpoint)

        self.assertEqual(created.device_key, identity.device_key)
        self.assertEqual(created.vendor, "Rohde&Schwarz")
        self.assertEqual(created.model, "SMW200A")
        self.assertEqual(created.full_code, "105462")
        self.assertEqual(created.order_no, "1412.0000K02")
        self.assertEqual(created.firmware, "5.20.043.47")
        self.assertEqual(created.role, "signal_generator")
        self.assertEqual(created.label, "5462")
        self.assertEqual(created.status, DeviceStatus.UNKNOWN)
        self.assertEqual(created.current_ip, "192.168.1.210")
        self.assertEqual(created.options, ())
        self.assertEqual(len(created.endpoints), 1)
        current_endpoint = created.current_endpoint
        self.assertIsNotNone(current_endpoint)
        self.assertEqual(current_endpoint.mac, "00-E0-33-05-C5-FE")
        self.assertEqual(current_endpoint.idn_port, 5025)
        self.assertEqual(current_endpoint.scpi_port, 5025)
        self.assertEqual(
            current_endpoint.visa_address, "TCPIP0::192.168.1.210::inst0::INSTR"
        )
        self.assertEqual(current_endpoint.source, "scan")
        self.assertEqual(current_endpoint.last_seen_at, "2026-12-21T10:00:00+08:00")

        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(disk["schema_version"], 4)
        self.assertNotEqual(bytes(self.path.read_bytes()), before)
        self.assertEqual(len(disk["instruments"]), 3)
        self.assertEqual(disk["instruments"][0], before_document["instruments"][0])
        self.assertEqual(disk["instruments"][1], before_document["instruments"][1])
        self.assertEqual(disk["custom_metadata"], {"preserve": ["a", "b"]})
        target = disk["instruments"][2]
        self.assertEqual(target["vendor"], "Rohde&Schwarz")
        self.assertEqual(target["model"], "SMW200A")
        self.assertEqual(target["full_code"], "105462")
        self.assertEqual(target["label"], "5462")
        self.assertEqual(target["role"], "signal_generator")
        self.assertEqual(target["current_ip"], "192.168.1.210")
        self.assertEqual(len(target["known_ips"]), 1)
        self.assertEqual(
            target["known_ips"][0],
            {
                "ip": "192.168.1.210",
                "mac": "00-E0-33-05-C5-FE",
                "idn_port": 5025,
                "scpi_port": 5025,
                "visa_address": "TCPIP0::192.168.1.210::inst0::INSTR",
                "source": "scan",
                "last_seen": "2026-12-21T10:00:00+08:00",
            },
        )
        self.assertEqual(registry.raw, disk)
        self.assert_lock_clean()

    def test_power_supply_label_is_frozen_and_routable_as_supply_id(self):
        self.write(_document())
        registry = InstrumentRegistry.load(self.path)
        created = registry.register_new(
            InstrumentIdentity.from_idn(DP832A_IDN),
            "power_supply",
            _endpoint("192.168.1.102"),
        )
        self.assertEqual(created.role, "power_supply")
        self.assertEqual(created.label, "DP8B1519")
        self.assertTrue(created.label)
        self.assertNotIn("/", created.label)
        self.assertFalse(any(char.isspace() for char in created.label))
        route_supply_id, channel = f"{created.label}/CH1".split("/", 1)
        self.assertEqual(route_supply_id, created.label)
        self.assertEqual(channel, "CH1")
        reloaded = InstrumentRegistry.load(self.path).get_by_device_key(
            created.device_key
        )
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.label, "DP8B1519")

    def test_missing_file_creates_new_document_with_schema_4(self):
        registry = InstrumentRegistry(self.path)
        created = registry.register_new(
            InstrumentIdentity.from_idn(DP832A_IDN),
            "power_supply",
            _endpoint(),
        )
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(disk["schema_version"], 4)
        self.assertEqual(len(disk["instruments"]), 1)
        self.assertEqual(disk["instruments"][0]["label"], created.label)
        self.assert_lock_clean()


class RegistrationConflictTests(RegistrationTransactionTestCase):
    def test_existing_target_is_rejected_even_with_identical_request(self):
        self.write(_document())
        first_registry = InstrumentRegistry.load(self.path)
        stale_registry = InstrumentRegistry.load(self.path)
        identity = InstrumentIdentity.from_idn(SMW_IDN)
        endpoint = _endpoint()
        first_registry.register_new(identity, "signal_generator", endpoint)
        before = self.path.read_bytes()
        stale_document = stale_registry.raw

        with self.assertRaises(InstrumentRegistryTargetExistsError) as raised:
            stale_registry.register_new(identity, "signal_generator", endpoint)

        self.assertEqual(raised.exception.path, self.path.resolve())
        self.assertEqual(raised.exception.device_key, identity.device_key)
        self.assertEqual(raised.exception.existing_entry["label"], "5462")
        self.assertIn(identity.device_key, str(raised.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(stale_registry.raw, stale_document)
        self.assertEqual(len(InstrumentRegistry.load(self.path).list()), 1)
        self.assert_lock_clean()

    def test_label_candidates_exhausted_reports_target_and_preserves_state(self):
        self.write(_document(_old_entry("B2", label="A12", model="OTHER")))
        before = self.path.read_bytes()
        registry = InstrumentRegistry.load(self.path)
        document_before = registry.raw
        identity = InstrumentIdentity.from_idn("TargetVendor,MODEL,A12,1.0")

        with self.assertRaises(InstrumentRegistryLabelGenerationError) as raised:
            registry.register_new(identity, "signal_generator", _endpoint())

        error = raised.exception
        self.assertEqual(error.device_key, "targetvendor:a12")
        self.assertEqual(error.full_code, "A12")
        self.assertEqual(len(error.occupied), 1)
        self.assertEqual(error.occupied[0][0], "rigol technologies:b2")
        self.assertEqual(error.occupied[0][1], "A12")
        self.assertIn("targetvendor:a12", str(error))
        self.assertIn("A12", str(error))
        self.assertIn("rigol technologies:b2", str(error))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(registry.raw, document_before)
        self.assert_lock_clean()

    def test_whole_table_conflict_is_not_weakened_and_reports_both_parties(self):
        for entries, expected_parts in (
            (
                [
                    _old_entry("DUP1", label="D1", model="MODEL_ONE"),
                    _old_entry("DUP1", label="D2", model="MODEL_TWO"),
                ],
                ("MODEL_ONE（D1）", "MODEL_TWO（D2）"),
            ),
            (
                [
                    _old_entry("C1", label="SAME", model="MODEL_ONE"),
                    _old_entry("C2", label="SAME", model="MODEL_TWO"),
                ],
                ("MODEL_ONE（SAME）", "MODEL_TWO（SAME）"),
            ),
        ):
            with self.subTest(expected_parts=expected_parts):
                self.write(_document(*entries))
                before = self.path.read_bytes()
                registry = InstrumentRegistry(self.path)
                instance_document = registry.raw
                with self.assertRaises(InstrumentRegistryError) as raised:
                    registry.register_new(
                        InstrumentIdentity.from_idn(SMW_IDN),
                        "signal_generator",
                        _endpoint(),
                    )
                message = str(raised.exception)
                for part in expected_parts:
                    self.assertIn(part, message)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(registry.raw, instance_document)
                self.assert_lock_clean()

    def test_invalid_identity_role_or_endpoint_is_rejected_without_changes(self):
        self.write(_document())
        before = self.path.read_bytes()
        registry = InstrumentRegistry.load(self.path)
        instance_document = registry.raw
        good_identity = InstrumentIdentity.from_idn(SMW_IDN)
        bad_identities = [
            InstrumentIdentity("", "SMW200A", "105462", SMW_IDN),
            InstrumentIdentity("R&S", "", "105462", SMW_IDN),
            InstrumentIdentity("R&S", "SMW200A", "   ", SMW_IDN),
            object(),
        ]
        for identity in bad_identities:
            with self.subTest(identity=identity):
                with self.assertRaises(InstrumentRegistryError):
                    registry.register_new(identity, "signal_generator", _endpoint())
        for role in (None, "", "PS1", "amplifier"):
            with self.subTest(role=role):
                with self.assertRaises(InstrumentRegistryError):
                    registry.register_new(good_identity, role, _endpoint())
        for endpoint in (
            InstrumentEndpoint(ip="   "),
            {"ip": "192.168.1.210"},
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(InstrumentRegistryError):
                    registry.register_new(good_identity, "signal_generator", endpoint)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(registry.raw, instance_document)
        self.assert_lock_clean()


class RegistrationFailureTests(RegistrationTransactionTestCase):
    def test_failure_before_atomic_replace_keeps_disk_bytes_and_instance_memory(self):
        self.write(_document(_old_entry("B2", label="OLD", model="OTHER")))
        before = self.path.read_bytes()
        registry = InstrumentRegistry.load(self.path)
        instance_document = registry.raw
        with mock.patch.object(
            registry_module, "write_json_atomic", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                registry.register_new(
                    InstrumentIdentity.from_idn(SMW_IDN),
                    "signal_generator",
                    _endpoint(),
                )
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(registry.raw, instance_document)
        self.assert_lock_clean()
        self.assertEqual(
            sorted(item.name for item in self.directory.iterdir()),
            [".instruments.json.save.lock", "instruments.json"],
        )

    def test_release_failure_exposes_expected_fields_and_read_only_check(self):
        self.write(_document(_old_entry("B2", label="OLD", model="OTHER")))
        registry = InstrumentRegistry.load(self.path)
        identity = InstrumentIdentity.from_idn(SMW_IDN)
        padded_ip = " 192.168.1.210 "
        endpoint = _endpoint(padded_ip)
        real_write = registry_module.write_json_atomic
        write_calls = []

        def counted_write(path, payload):
            write_calls.append((path, copy.deepcopy(payload)))
            return real_write(path, payload)

        real_locking = registry_lock_module.msvcrt.locking

        def fail_unlock(fd, mode, nbytes):
            if mode == registry_lock_module.msvcrt.LK_UNLCK:
                raise OSError(errno.EACCES, "simulated unlock failure")
            return real_locking(fd, mode, nbytes)

        with mock.patch.object(
            registry_module, "write_json_atomic", side_effect=counted_write
        ), mock.patch.object(
            registry_lock_module.msvcrt, "locking", side_effect=fail_unlock
        ):
            with self.assertRaises(InstrumentRegistryCommitPendingError) as raised:
                registry.register_new(identity, "signal_generator", endpoint)

        error = raised.exception
        self.assertEqual(len(write_calls), 1)
        self.assertEqual(error.path, self.path.resolve())
        self.assertEqual(error.device_key, identity.device_key)
        self.assertEqual(error.identity.vendor, "Rohde&Schwarz")
        self.assertEqual(error.identity.model, "SMW200A")
        self.assertEqual(error.identity.full_code, "105462")
        self.assertEqual(error.identity.order_no, "1412.0000K02")
        self.assertEqual(error.role, "signal_generator")
        self.assertEqual(error.label, "5462")
        self.assertEqual(error.endpoint.ip, padded_ip)
        self.assertEqual(
            error.expected,
            {
                "device_key": identity.device_key,
                "vendor": "Rohde&Schwarz",
                "model": "SMW200A",
                "full_code": "105462",
                "role": "signal_generator",
                "label": "5462",
                "ip": "192.168.1.210",
            },
        )
        self.assertEqual(error.expected_entry, write_calls[0][1]["instruments"][-1])
        disk_target = json.loads(self.path.read_text(encoding="utf-8"))[
            "instruments"
        ][-1]
        self.assertEqual(error.expected["ip"], error.expected_entry["current_ip"])
        self.assertEqual(error.expected["ip"], disk_target["current_ip"])
        self.assertEqual(error.expected["ip"], "192.168.1.210")
        self.assertIsInstance(error.lock_error, InstrumentRegistryLockError)
        self.assertIn("未确认", str(error))
        self.assert_lock_clean()

        status, found = _read_only_check(error)
        self.assertEqual(status, "confirmed")
        self.assertTrue(_target_entry_matches(found, error.expected))

        # 只读核对区分未确认：目标缺失、字段不符或读盘失败，且全程不写盘。
        target_document = json.loads(self.path.read_text(encoding="utf-8"))
        missing = copy.deepcopy(target_document)
        missing["instruments"] = missing["instruments"][:-1]
        self.path.write_text(json.dumps(missing, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(_read_only_check(error)[0], "unconfirmed")
        self.assertEqual(_read_only_check(error)[1], "missing")

        mismatched = copy.deepcopy(target_document)
        mismatched["instruments"][-1]["current_ip"] = "192.168.1.211"
        self.path.write_text(
            json.dumps(mismatched, ensure_ascii=False), encoding="utf-8"
        )
        self.assertEqual(_read_only_check(error), ("unconfirmed", "mismatch"))

        def unreadable(_path):
            raise OSError("simulated read failure")

        self.assertEqual(_read_only_check(error, unreadable)[0], "unconfirmed")
        self.assertEqual(len(write_calls), 1)
        self.assert_lock_clean()


class RegistrationControlledInterleavingTests(RegistrationTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.write(_document(_old_entry("B2", label="OLD", model="OTHER")))

    def _interleaved(
        self, *, first_identity, second_identity, role="power_supply", same_endpoint=False
    ):
        first_registry = InstrumentRegistry.load(self.path)
        second_registry = InstrumentRegistry.load(self.path)
        first_endpoint = _endpoint("192.168.1.101")
        second_endpoint = (
            first_endpoint if same_endpoint else _endpoint("192.168.1.102")
        )
        gate_entered = threading.Event()
        release_gate = threading.Event()
        lock_states = {}
        read_records = []
        write_calls = []
        errors = {}
        results = {}
        threads = []
        real_lock = registry_lock_module.registry_save_lock
        real_write = registry_module.write_json_atomic
        real_read = registry_module.read_json

        def wrapped_lock(path, **kwargs):
            name = threading.current_thread().name
            state = lock_states.setdefault(
                name, {"entered": threading.Event(), "acquired": threading.Event()}
            )

            @contextmanager
            def _lock():
                state["entered"].set()
                try:
                    with real_lock(path, **kwargs) as target:
                        state["acquired"].set()
                        yield target
                finally:
                    state["released"] = True

            return _lock()

        def gated_write(path, payload):
            name = threading.current_thread().name
            write_calls.append(name)
            if name == "first":
                gate_entered.set()
                if not release_gate.wait(timeout=5):
                    raise RuntimeError("test release gate timeout")
            return real_write(path, payload)

        def spy_read(path):
            payload = real_read(path)
            read_records.append(
                (threading.current_thread().name, copy.deepcopy(payload))
            )
            return payload

        def run(name, registry, identity, endpoint):
            try:
                results[name] = registry.register_new(identity, role, endpoint)
            except BaseException as error:  # noqa: BLE001 - 子线程异常回传主测试
                errors[name] = error

        first_thread = threading.Thread(
            target=run,
            args=("first", first_registry, first_identity, first_endpoint),
            name="first",
        )
        second_thread = threading.Thread(
            target=run,
            args=("second", second_registry, second_identity, second_endpoint),
            name="second",
        )
        with mock.patch.object(
            registry_module, "registry_save_lock", side_effect=wrapped_lock
        ), mock.patch.object(
            registry_module, "write_json_atomic", side_effect=gated_write
        ), mock.patch.object(
            registry_module, "read_json", side_effect=spy_read
        ):
            try:
                threads.append(first_thread)
                first_thread.start()
                self.assertTrue(
                    gate_entered.wait(timeout=5),
                    "第一事务未到达原子写入前屏障",
                )
                self.assertTrue(lock_states["first"]["acquired"].is_set())
                self.assertTrue(
                    lock_states["first"]["entered"].is_set()
                )
                threads.append(second_thread)
                second_thread.start()
                self.assertTrue(
                    lock_states["second"]["entered"].wait(timeout=5),
                    "第二事务未进入真实路径锁入口",
                )
                # 第一事务仍持有路径锁并停在原子写入前，第二事务必须阻塞在同一把锁。
                self.assertFalse(
                    lock_states["second"]["acquired"].wait(timeout=0.2),
                    "第二事务在第一事务释放前取得了路径锁",
                )
                self.assertTrue(second_thread.is_alive())
            finally:
                release_gate.set()
                for thread in threads:
                    thread.join(timeout=10)
        for thread in threads:
            self.assertFalse(thread.is_alive(), "受控并发线程未在超时内结束")
        self.assert_lock_clean()
        self.assertTrue(lock_states["first"]["acquired"].is_set())
        self.assertTrue(lock_states["first"]["released"])
        self.assertTrue(lock_states["second"]["entered"].is_set())
        self.assertTrue(lock_states["second"]["acquired"].is_set())
        self.assertTrue(lock_states["second"]["released"])
        return results, errors, read_records, write_calls

    def test_same_device_key_exact_same_request_first_wins_second_rejected(self):
        identity = InstrumentIdentity.from_idn(DP832A_IDN)
        results, errors, read_records, write_calls = self._interleaved(
            first_identity=identity,
            second_identity=identity,
            same_endpoint=True,
        )
        self.assertIn("first", results)
        self.assertNotIn("first", errors)
        self.assertNotIn("second", results)
        self.assertIsInstance(errors.get("second"), InstrumentRegistryTargetExistsError)
        self.assertEqual(write_calls, ["first"])
        self.assertEqual([record[0] for record in read_records], ["first", "second"])
        first_read = read_records[0][1]
        second_read = read_records[1][1]
        self.assertEqual(len(first_read["instruments"]), 1)
        self.assertEqual(len(second_read["instruments"]), 2)
        second_read_keys = {
            make_device_key(entry["vendor"], entry["full_code"])
            for entry in second_read["instruments"]
        }
        self.assertIn(identity.device_key, second_read_keys)
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(disk["instruments"]), 2)
        target_keys = [
            make_device_key(entry["vendor"], entry["full_code"])
            for entry in disk["instruments"]
            if make_device_key(entry["vendor"], entry["full_code"])
            == identity.device_key
        ]
        self.assertEqual(target_keys, [identity.device_key])
        self.assertEqual(disk["instruments"][0]["label"], "OLD")
        self.assertEqual(disk["instruments"][1]["label"], results["first"].label)

    def test_different_device_keys_both_succeed_and_reread_latest_labels(self):
        first_identity = InstrumentIdentity.from_idn(
            "VendorOne,DP832A,DP8B214901519,1.0"
        )
        second_identity = InstrumentIdentity.from_idn(
            "VendorTwo,DP832A,DP8B214901519,1.0"
        )
        results, errors, read_records, write_calls = self._interleaved(
            first_identity=first_identity, second_identity=second_identity
        )
        self.assertEqual(errors, {})
        self.assertEqual(set(results), {"first", "second"})
        self.assertEqual(write_calls, ["first", "second"])
        self.assertEqual([record[0] for record in read_records], ["first", "second"])
        self.assertEqual(len(read_records[0][1]["instruments"]), 1)
        self.assertEqual(len(read_records[1][1]["instruments"]), 2)
        second_read_keys = {
            make_device_key(entry["vendor"], entry["full_code"])
            for entry in read_records[1][1]["instruments"]
        }
        self.assertIn(first_identity.device_key, second_read_keys)
        self.assertNotEqual(results["first"].label, results["second"].label)
        self.assertEqual(results["first"].label, "DP8B1519")
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(disk["instruments"]), 3)
        self.assertEqual(disk["instruments"][0]["label"], "OLD")
        entries = {
            make_device_key(entry["vendor"], entry["full_code"]): entry
            for entry in disk["instruments"][1:]
        }
        self.assertEqual(
            set(entries),
            {first_identity.device_key, second_identity.device_key},
        )
        self.assertEqual(entries[first_identity.device_key]["label"], "DP8B1519")
        self.assertEqual(
            entries[second_identity.device_key]["label"], results["second"].label
        )
        self.assertNotIn("/", entries[second_identity.device_key]["label"])
        self.assertFalse(
            any(
                char.isspace()
                for char in entries[second_identity.device_key]["label"]
            )
        )


if __name__ == "__main__":
    unittest.main()
