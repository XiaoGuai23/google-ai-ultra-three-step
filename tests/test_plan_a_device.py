import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import multiline_ultra as mu
import plan_a_device as device
import plan_a_envcheck as envcheck


class _DummyProc:
    def __init__(self):
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


class AdbStdinIsolationTests(unittest.TestCase):
    def test_sh_detaches_stdin_and_console(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return SimpleNamespace(returncode=0, stdout=b"ok\n", stderr=b"")

        with patch.object(device, "ADB", "adb.exe"), \
             patch.object(device, "SERIAL", "127.0.0.1:7555"), \
             patch.object(device.subprocess, "run", side_effect=fake_run):
            out = device.sh("shell", "id")

        self.assertEqual(out, "ok")
        self.assertEqual(captured["kwargs"].get("stdin"), subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(
                captured["kwargs"].get("creationflags"),
                subprocess.CREATE_NO_WINDOW,
            )

    def test_find_adb_detaches_stdin_and_console(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with patch.object(device, "ADB_CANDIDATES", ["adb.exe"]), \
             patch.object(device.subprocess, "run", side_effect=fake_run):
            found = device.find_adb()

        self.assertEqual(found, "adb.exe")
        self.assertEqual(captured["kwargs"].get("stdin"), subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(
                captured["kwargs"].get("creationflags"),
                subprocess.CREATE_NO_WINDOW,
            )

    def test_ensure_frida_server_prefers_daemonize_without_background_adb(self):
        calls = []

        def fake_sh(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("shell", "ls /data/local/tmp/frida-server-16.7.19 2>/dev/null"):
                return "/data/local/tmp/frida-server-16.7.19"
            if len(args) >= 2 and args[0] == "shell" and "ss -ltnp" in args[1]:
                return "LISTEN 0 10 0.0.0.0:27042"
            return ""

        old_frida = device.FRIDA_PROCESS
        try:
            device.FRIDA_PROCESS = None
            with patch.dict(sys.modules, {"frida": SimpleNamespace(__version__="16.7.19")}), \
                 patch.object(device, "ADB", "adb.exe"), \
                 patch.object(device, "SERIAL", "127.0.0.1:7555"), \
                 patch.object(device, "sh", side_effect=fake_sh), \
                 patch.object(device.subprocess, "Popen", side_effect=AssertionError("should not spawn Popen")):
                device.ensure_frida_server(port=27042)
            self.assertIsNone(device.FRIDA_PROCESS)
        finally:
            device.FRIDA_PROCESS = old_frida

        self.assertTrue(
            any(
                len(args) >= 2 and args[0] == "shell" and "-D </dev/null >/dev/null 2>&1" in args[1]
                for args in calls
            )
        )

    def test_ensure_frida_server_fallback_detaches_stdin_and_console(self):
        captured = {}
        dummy_proc = _DummyProc()
        popen_called = False

        def fake_popen(cmd, **kwargs):
            nonlocal popen_called
            popen_called = True
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return dummy_proc

        def fake_sh(*args, **kwargs):
            if args[:2] == ("shell", "ls /data/local/tmp/frida-server-16.7.19 2>/dev/null"):
                return "/data/local/tmp/frida-server-16.7.19"
            if len(args) >= 2 and args[0] == "shell" and "ss -ltnp" in args[1]:
                return "LISTEN 0 10 0.0.0.0:27042" if popen_called else ""
            return ""

        old_frida = device.FRIDA_PROCESS
        try:
            device.FRIDA_PROCESS = None
            with patch.dict(sys.modules, {"frida": SimpleNamespace(__version__="16.7.19")}), \
                 patch.object(device, "ADB", "adb.exe"), \
                 patch.object(device, "SERIAL", "127.0.0.1:7555"), \
                 patch.object(device, "sh", side_effect=fake_sh), \
                 patch.object(device.time, "sleep", return_value=None), \
                 patch.object(device.subprocess, "Popen", side_effect=fake_popen):
                device.ensure_frida_server(port=27042)
        finally:
            device.FRIDA_PROCESS = old_frida

        self.assertTrue(popen_called)
        self.assertEqual(captured["kwargs"].get("stdin"), subprocess.DEVNULL)
        self.assertEqual(captured["kwargs"].get("stdout"), subprocess.DEVNULL)
        self.assertEqual(captured["kwargs"].get("stderr"), subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(
                captured["kwargs"].get("creationflags"),
                subprocess.CREATE_NO_WINDOW,
            )
        else:
            self.assertTrue(captured["kwargs"].get("start_new_session"))

    def test_envcheck_run_detaches_stdin_and_console(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

        with patch.object(envcheck.subprocess, "run", side_effect=fake_run):
            code, out, _err = envcheck.run(["adb.exe", "start-server"])

        self.assertEqual(code, 0)
        self.assertEqual(out, "ok")
        self.assertEqual(captured["kwargs"].get("stdin"), subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(
                captured["kwargs"].get("creationflags"),
                subprocess.CREATE_NO_WINDOW,
            )

    def test_stage_controller_prints_verify_progress_after_confirm(self):
        offers = [
            {"product": "g1.30gb", "id": "regular", "token": "b", "phases": [{"micros": "10", "period": "P1M"}]},
            {"product": "g1.workspace_addon", "id": "regular", "token": "g", "phases": [{"micros": "10", "period": "P1M"}]},
        ]

        class _Bridge:
            def __init__(self):
                self.verified = 0

            def query(self, _products):
                return offers

            def launch(self, _msg):
                return {"code": 0, "message": ""}

            def verify(self):
                self.verified += 1
                if self.verified == 1:
                    return []
                return [{"products": ["g1.30gb", "g1.workspace_addon"], "purchaseToken": "p0", "purchaseTime": 1, "purchaseState": 1}]

        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(_Bridge(), store, confirm=lambda _m: True, verify_retries=2, retry_delay=0)
            out = io.StringIO()
            with redirect_stdout(out):
                purchase = controller.run(mu.STAGE_INITIAL)
        self.assertEqual(purchase["purchaseToken"], "p0")
        self.assertIn("正在回查订单（1/2）", out.getvalue())


if __name__ == "__main__":
    unittest.main()
