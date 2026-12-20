"""设备注册表条件更新与保存锁契约。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import infrastructure.persistence.instrument_registry as registry_module
import infrastructure.persistence.instrument_registry_lock as registry_lock_module
from domain.instruments.models import DeviceStatus, InstrumentIdentity
from infrastructure.persistence.instrument_registry import (
    SCHEMA_VERSION,
    InstrumentRegistry,
    InstrumentRegistryConflictError,
    InstrumentRegistryLabelConflictError,
    InstrumentRegistryLockError,
)
from infrastructure.persistence.instrument_registry_lock import (
    active_registry_lock_count,
    registry_save_lock,
)


def _entry(code, *, label, model="FAKE"):
    return {
        "vendor": "TestVendor",
        "model": model,
        "full_code": code,
        "label": label,
        "role": "power_supply",
        "status": "online",
        "current_ip": "",
        "known_ips": [],
    }


def _document(*entries):
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": "2026-12-06T00:00:00+08:00",
        "instruments": list(entries),
    }


class RegistryConditionalSaveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "instruments.json"
        self.path.write_text(
            json.dumps(_document(_entry("A", label="A"), _entry("B", label="B"))),
            encoding="utf-8",
        )
        self.first = InstrumentRegistry.load(self.path)
        self.second = InstrumentRegistry.load(self.path)

    def _set_status(self, registry, code, status):
        identity = InstrumentIdentity.from_idn(f"TestVendor,FAKE,{code},1.0")
        registry.set_status(identity.device_key, status)

    def test_different_devices_merge_in_both_instances(self):
        self._set_status(self.first, "A", DeviceStatus.OFFLINE)
        self._set_status(self.second, "B", DeviceStatus.UNKNOWN)
        self.first.save()
        self.second.save()

        saved = InstrumentRegistry.load(self.path)
        self.assertEqual(saved.get_by_full_code("A")[0].status, DeviceStatus.OFFLINE)
        self.assertEqual(saved.get_by_full_code("B")[0].status, DeviceStatus.UNKNOWN)
        self.assertEqual(self.second.raw, saved.raw)
        self.assertEqual(active_registry_lock_count(), 0)

    def test_same_device_conflict_preserves_disk_and_stale_instance(self):
        self._set_status(self.first, "A", DeviceStatus.OFFLINE)
        self._set_status(self.second, "A", DeviceStatus.UNKNOWN)
        self.first.save()
        before = self.path.read_bytes()
        stale_document = self.second.raw

        with self.assertRaises(InstrumentRegistryConflictError) as raised:
            self.second.save()

        self.assertIn("testvendor:a", str(raised.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.second.raw, stale_document)
        self.assertEqual(active_registry_lock_count(), 0)
        # 重读后可正常重试；不是死锁或损坏状态。
        self.second.reload()
        self._set_status(self.second, "B", DeviceStatus.OFFLINE)
        self.second.save()
        self.assertEqual(InstrumentRegistry.load(self.path).get_by_full_code("A")[0].status,
                         DeviceStatus.OFFLINE)

    def test_identical_same_device_changes_are_idempotent(self):
        for registry in (self.first, self.second):
            self._set_status(registry, "A", DeviceStatus.OFFLINE)
        self.first.save()
        self.second.save()
        self.assertEqual(InstrumentRegistry.load(self.path).get_by_full_code("A")[0].status,
                         DeviceStatus.OFFLINE)

    def test_unmodified_instance_does_not_restore_stale_device(self):
        self._set_status(self.second, "A", DeviceStatus.OFFLINE)
        self.second.save()
        self.first.save()
        self.assertEqual(InstrumentRegistry.load(self.path).get_by_full_code("A")[0].status,
                         DeviceStatus.OFFLINE)

    def test_legacy_slot_role_migration_and_unmodified_fields_survive(self):
        document = _document(_entry("A", label="A"))
        document["instruments"][0]["role"] = ""
        document["custom_metadata"] = {"keep": True}
        self.path.write_text(json.dumps(document), encoding="utf-8")
        registry = InstrumentRegistry.load(self.path)
        registry.save()
        raw = InstrumentRegistry.load(self.path).raw
        self.assertEqual(raw["instruments"][0]["role"], None)
        self.assertEqual(raw["instruments"][0]["label"], "A")
        self.assertEqual(raw["custom_metadata"], {"keep": True})

    def test_document_initialization_creates_missing_file(self):
        self.path.unlink()
        registry = InstrumentRegistry(self.path, document=_document(_entry("A", label="A")))
        registry.save()
        self.assertEqual(InstrumentRegistry.load(self.path).get_by_full_code("A")[0].label, "A")

    def test_deleted_baseline_file_is_not_silently_recreated(self):
        self.path.unlink()
        self._set_status(self.first, "A", DeviceStatus.OFFLINE)
        with self.assertRaises(InstrumentRegistryConflictError):
            self.first.save()
        self.assertFalse(self.path.exists())

    def test_migration_only_change_does_not_conflict_with_another_instance(self):
        document = _document(_entry("A", label="A"), _entry("B", label="B"))
        document["instruments"][0]["role"] = ""
        self.path.write_text(json.dumps(document), encoding="utf-8")
        first = InstrumentRegistry.load(self.path)
        second = InstrumentRegistry.load(self.path)

        self._set_status(first, "A", DeviceStatus.OFFLINE)
        first.save()
        second.save()

        saved = InstrumentRegistry.load(self.path)
        self.assertEqual(saved.get_by_full_code("A")[0].status, DeviceStatus.OFFLINE)
        self.assertIsNone(saved.get_by_full_code("A")[0].role)
        self.assertEqual(len(saved.list()), 2)

    def test_same_new_device_converges_without_duplicate(self):
        self.path.unlink()
        first = InstrumentRegistry(self.path)
        second = InstrumentRegistry(self.path)
        for registry in (first, second):
            registry.upsert(
                InstrumentIdentity.from_idn("TestVendor,FAKE,A,1.0"),
                role="power_supply",
                seen_at="2026-12-20T00:00:00+00:00",
            )
        first.save()
        second.save()
        self.assertEqual(len(InstrumentRegistry.load(self.path).list()), 1)

    def test_same_new_device_with_different_seen_at_conflicts(self):
        self.path.unlink()
        first = InstrumentRegistry(self.path)
        second = InstrumentRegistry(self.path)
        identity = InstrumentIdentity.from_idn("TestVendor,FAKE,A,1.0")
        first.upsert(
            identity,
            role="power_supply",
            seen_at="2026-12-20T00:00:00+00:00",
        )
        second.upsert(
            identity,
            role="power_supply",
            seen_at="2026-12-20T00:00:01+00:00",
        )
        first.save()
        before = self.path.read_bytes()
        stale = second.raw
        with self.assertRaises(InstrumentRegistryConflictError) as raised:
            second.save()
        self.assertEqual(raised.exception.device_key, "testvendor:a")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(second.raw, stale)
        self.assertEqual(active_registry_lock_count(), 0)

    def test_label_collision_is_explicit_and_does_not_commit(self):
        self.path.unlink()
        first = InstrumentRegistry(self.path)
        second = InstrumentRegistry(self.path)
        first.upsert(
            InstrumentIdentity.from_idn("VendorOne,FAKE,A12,1.0"),
            role="signal_generator",
        )
        second.upsert(
            InstrumentIdentity.from_idn("VendorTwo,FAKE,A12,1.0"),
            role="signal_generator",
        )
        first.save()
        before = self.path.read_bytes()
        stale = second.raw
        with self.assertRaises(InstrumentRegistryLabelConflictError) as raised:
            second.save()
        self.assertEqual(raised.exception.label, "A12")
        self.assertIn(raised.exception.device_key, str(raised.exception))
        self.assertIn(raised.exception.other_device_key, str(raised.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(second.raw, stale)

    def test_first_save_creates_missing_parent_directories(self):
        self.path = self.path.parent / "nested" / "instruments.json"
        registry = InstrumentRegistry(self.path)
        registry.upsert(InstrumentIdentity.from_idn("TestVendor,FAKE,A,1.0"))
        registry.save()
        self.assertEqual(len(InstrumentRegistry.load(self.path).list()), 1)

    def test_fdopen_failure_closes_descriptor_and_releases_thread_lock(self):
        real_close = registry_lock_module.os.close
        with mock.patch.object(
            registry_lock_module.os, "fdopen", side_effect=OSError("fdopen failed")
        ), mock.patch.object(registry_lock_module.os, "close", wraps=real_close) as close:
            with self.assertRaises(registry_module.InstrumentRegistryLockError):
                self.first.save()
        close.assert_called_once()
        self.assertEqual(active_registry_lock_count(), 0)
        self.first.save()

    def test_concurrent_new_registries_preserve_both_devices(self):
        self.path.unlink()
        registries = [InstrumentRegistry(self.path), InstrumentRegistry(self.path)]
        for registry, code in zip(registries, ("A", "B")):
            registry.upsert(
                InstrumentIdentity.from_idn(f"TestVendor,FAKE,{code},1.0"),
                role="power_supply",
            )
        errors = []
        barrier = threading.Barrier(2)

        def save(registry):
            try:
                barrier.wait(timeout=5)
                registry.save()
            except BaseException as error:  # 子线程错误必须传回主测试
                errors.append(error)

        threads = [threading.Thread(target=save, args=(registry,)) for registry in registries]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(InstrumentRegistry.load(self.path).list()), 2)

    def test_thread_lock_serializes_same_snapshot_saves(self):
        entered = threading.Event()
        release = threading.Event()
        real_write = registry_module.write_json_atomic

        def blocked_write(*args, **kwargs):
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("test release timeout")
            return real_write(*args, **kwargs)

        self._set_status(self.first, "A", DeviceStatus.OFFLINE)
        self._set_status(self.second, "B", DeviceStatus.UNKNOWN)
        errors = []

        def save(registry):
            try:
                registry.save()
            except BaseException as error:
                errors.append(error)

        with mock.patch.object(registry_module, "write_json_atomic", side_effect=blocked_write):
            thread = threading.Thread(target=save, args=(self.second,))
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                # 第一把锁仍在写入，第二个保存者不能进入提交区。
                self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
            finally:
                release.set()
                thread.join(timeout=10)
        self.first.save()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        saved = InstrumentRegistry.load(self.path)
        self.assertEqual(saved.get_by_full_code("A")[0].status, DeviceStatus.OFFLINE)
        self.assertEqual(saved.get_by_full_code("B")[0].status, DeviceStatus.UNKNOWN)

    def test_write_failure_releases_lock_and_keeps_instance_state(self):
        before_document = self.first.raw
        before_bytes = self.path.read_bytes()
        with mock.patch.object(
            registry_module, "write_json_atomic", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                self.first.save()
        self.assertEqual(self.first.raw, before_document)
        self.assertEqual(self.path.read_bytes(), before_bytes)
        self.assertEqual(active_registry_lock_count(), 0)
        self.first.save()
        self.assertEqual(active_registry_lock_count(), 0)


@unittest.skipUnless(os.name == "nt", "设备表保存锁只承诺 Windows")
class RegistryProcessLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "instruments.json"
        self.path.write_text(json.dumps(_document(_entry("A", label="A"))), encoding="utf-8")

    def _holder(self, *, crash=False):
        code = (
            "import sys, time\n"
            "from infrastructure.persistence.instrument_registry_lock import registry_save_lock\n"
            "with registry_save_lock(sys.argv[1]):\n"
            "    print('acquired', flush=True)\n"
            "    sys.stdin.readline()\n"
            "    if sys.argv[2] == 'crash': os._exit(7)\n"
        )
        if crash:
            code = "import os\n" + code
        return subprocess.Popen(
            [sys.executable, "-c", code, str(self.path), "crash" if crash else "release"],
            cwd=str(Path(__file__).resolve().parents[1]),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _stop(self, process):
        if process.stdin:
            process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        finally:
            for stream in (process.stdout, process.stderr):
                if stream:
                    stream.close()

    def test_cross_process_lock_contention_timeout_and_crash_release(self):
        process = self._holder()
        self.addCleanup(self._stop, process)
        self.assertEqual(process.stdout.readline().strip(), "acquired")
        with self.assertRaises(InstrumentRegistryLockError):
            with registry_save_lock(self.path, timeout=0.02):
                self.fail(" contended lock must not be acquired")
        self._stop(process)
        with registry_save_lock(self.path, timeout=0.1):
            pass

        crashed = self._holder(crash=True)
        self.addCleanup(self._stop, crashed)
        self.assertEqual(crashed.stdout.readline().strip(), "acquired")
        self._stop(crashed)
        self.assertEqual(crashed.returncode, 7)
        with registry_save_lock(self.path, timeout=0.1):
            pass

    def test_two_processes_create_same_device_idempotently(self):
        self.path.unlink()
        code = (
            "import sys\n"
            "from infrastructure.persistence.instrument_registry import InstrumentRegistry\n"
            "from domain.instruments.models import InstrumentIdentity\n"
            "r = InstrumentRegistry(sys.argv[1])\n"
            "r.upsert(InstrumentIdentity.from_idn('TestVendor,FAKE,A,1.0'), role='power_supply', seen_at='2026-12-20T00:00:00+00:00')\n"
            "r.save()\n"
        )
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", code, str(self.path)],
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            for _ in range(2)
        ]
        for process in processes:
            self.assertEqual(process.wait(timeout=15), 0)
        self.assertEqual(len(InstrumentRegistry.load(self.path).list()), 1)

    def test_two_processes_save_different_devices_without_lost_update(self):
        self.path.write_text(
            json.dumps(_document(_entry("A", label="A"), _entry("B", label="B"))),
            encoding="utf-8",
        )
        code = (
            "import sys\n"
            "from infrastructure.persistence.instrument_registry import InstrumentRegistry\n"
            "from domain.instruments.models import DeviceStatus, InstrumentIdentity\n"
            "r = InstrumentRegistry.load(sys.argv[1])\n"
            "r.set_status(InstrumentIdentity.from_idn('TestVendor,FAKE,' + sys.argv[2] + ',1.0').device_key, DeviceStatus.OFFLINE)\n"
            "r.save()\n"
        )
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", code, str(self.path), code_value],
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            for code_value in ("A", "B")
        ]
        for process in processes:
            self.assertEqual(process.wait(timeout=15), 0)
        saved = InstrumentRegistry.load(self.path)
        self.assertEqual(saved.get_by_full_code("A")[0].status, DeviceStatus.OFFLINE)
        self.assertEqual(saved.get_by_full_code("B")[0].status, DeviceStatus.OFFLINE)


if __name__ == "__main__":
    unittest.main()
