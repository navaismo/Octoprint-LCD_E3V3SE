"""Simulate printer serial records and OctoPrint's job events end to end."""
import base64
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from octoprint.filemanager.storage import LocalFileStorage
except ImportError:
    LocalFileStorage = None

if LocalFileStorage is not None:
    from PIL import Image
    from octoprint_LCD_E3V3SE import LCD_E3V3SEPlugin
    from octoprint_LCD_E3V3SE.browser import parse_request


@unittest.skipIf(LocalFileStorage is None, "Requires OctoPrint's Python environment")
class BrowserTests(unittest.TestCase):
    def setUp(self):
        manager = SimpleNamespace(get_implementations=lambda *args: [], get_hooks=lambda *args: {})
        manager_patch = patch("octoprint.plugin.plugin_manager", return_value=manager)
        manager_patch.start()
        self.addCleanup(manager_patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "uploads"
        self.root.mkdir()
        (self.root / "Folder").mkdir()
        (self.root / "Empty").mkdir()
        for index in range(24):
            (self.root / ("file %02d.gcode" % index)).write_text("M73 P0 R15\nG28\n")
        self.long_name = "精密模型 " + "Long name " * 12 + "final.gcode"
        self.path = self.root / "Folder" / self.long_name
        self.path.write_text("M73 P0 R15\n; total filament length [mm] : 5321.2\n")
        (self.root / "ignored.stl").write_text("ignored")
        self.plugin = LCD_E3V3SEPlugin()
        self.plugin.input_stream = io.BytesIO()
        self.plugin._printer = self
        self.plugin._settings = self
        self.commands_seen = []
        self.jobs = []
        self.operational = self.ready = True
        self.busy = False
        self.current_connection = object()
        self.storage = LocalFileStorage(str(self.root))
        # OctoPrint 1.11 selects by managed disk path. 2.x constructs a PrintJob.
        self.plugin._file_manager = self if hasattr(self.storage, "create_job") else SimpleNamespace(
            list_files=self.list_files, file_exists=self.file_exists, folder_exists=self.folder_exists,
            path_on_disk=self.path_on_disk, get_metadata=self.get_metadata)
        self.auto_thumbnail_ack = False
        self.browser_enabled = True
        self.addCleanup(lambda: self.plugin._browser.close())
        self.session = 0
        self.request = 0

    def is_operational(self):
        return self.operational

    def is_ready(self):
        return self.ready

    def is_printing(self):
        return self.busy

    def is_paused(self):
        return False

    def set_job(self, job, *, print_after_select):
        self.jobs.append((job, print_after_select))

    def select_file(self, path, sd, *, printAfterSelect):
        self.assertFalse(sd)
        job = SimpleNamespace(path=self.storage.path_in_storage(path))
        self.set_job(job, print_after_select=printAfterSelect)

    def commands(self, command, **kwargs):
        self.commands_seen.append(command)
        if self.auto_thumbnail_ack and command.startswith("M9001 ") and command[6] in "BDE":
            packet = base64.b64decode(command[7:].replace("_", "G"))
            sid = int.from_bytes(packet[1:5], "big")
            kind = command[6]
            seq = int.from_bytes(packet[5:7], "big") if kind != "B" else 0
            status = "DONE" if kind == "E" else "ACK"
            self.plugin.gcode_received_handler(None, "M9001 {} {:08X} {:04X}".format(
                status, sid, seq + (kind == "D")))

    def get(self, keys):
        return keys in (["enable_gcode_preview"], ["enable_thumbnail_fallback"], ["fit_thumbnail_to_area"])

    def get_boolean(self, keys):
        if keys == ["enable_lcd_file_browser"]:
            return self.browser_enabled
        return bool(self.get(keys))

    def list_files(self, location, *, path, recursive):
        self.assertEqual(location, "local")
        self.assertFalse(recursive)
        return {location: self.storage.list_files(path=path, recursive=recursive)}

    def file_exists(self, location, path):
        return self.storage.file_exists(path)

    def folder_exists(self, location, path):
        return self.storage.folder_exists(path)

    def path_on_disk(self, location, path):
        self.assertEqual(location, "local")
        return self.storage.path_on_disk(path)

    def get_metadata(self, location, path):
        return self.storage.get_metadata(path)

    def create_job(self, location, path):
        return self.storage.create_job(path)

    def send(self, kind, *args, req=None, session=None):
        self.request += req is None
        req = self.request if req is None else req
        token = self.session if session is None else session
        fields = (req, token, *args) if kind != "Q" else (req, 1)
        line = "M9000 browser " + kind + " " + " ".join("{:08X}".format(v) for v in fields)
        start = len(self.commands_seen)
        self.plugin.gcode_received_handler(None, line + "\r\n")
        self.plugin._browser.requests.join()
        return req, self.commands_seen[start:]

    def open(self):
        _, (caps,) = self.send("Q")
        fields = caps.split()
        self.assertTrue(fields[2].startswith("C"))
        self.session = int(fields[3], 16)
        return int(fields[4], 16)

    def preview(self):
        self.open()
        self.send("D", 2)  # Folder follows Empty.
        request, response = self.send("P", 1)
        self.assertTrue(response[-1].startswith("M9000 B P"))
        return request, response

    def test_strict_request_parser(self):
        request = "M9000 browser L 00000002 AABBCCDD 00000000 00000005"
        for ending in ("", "\n", "\r\n"):
            self.assertEqual(parse_request(request + ending), ("L", 2, 0xAABBCCDD, 0, 5))
        self.assertIsNone(parse_request(request + " \r\n"))
        for line in ("M9000 browser S 00000002 AABBCCDD ../Job.gcode",
                     "M9000 browser S 00000002 AABBCCDD 12345678 extra",
                     "M9000 browser Q 00000000 00000001",
                     "M9000 browser P 00000001 aabbccdd 00000005",
                     "M9000 browser Q 00000001  00000001",
                     "M9000 browser Z 00000001 00000001"):
            with self.subTest(line=line):
                self.assertIsNone(parse_request(line))

    def test_browser_is_opt_in_and_disabled_probe_is_ignored(self):
        self.assertFalse(self.plugin.get_settings_defaults()["enable_lcd_file_browser"])
        self.browser_enabled = False
        self.assertEqual(self.send("Q")[1], [])
        self.assertFalse(self.jobs)

    def test_disable_rejects_existing_preview_and_enable_requires_new_session(self):
        preview, _ = self.preview()
        self.browser_enabled = False
        self.send("S", preview)
        self.assertTrue(self.plugin._browser.closed)
        self.assertFalse(self.jobs)
        self.browser_enabled = True
        with patch("octoprint.plugin.SettingsPlugin.on_settings_save"):
            self.plugin.on_settings_save({"enable_lcd_file_browser": True})
        self.send("S", preview)
        self.assertFalse(self.jobs)
        self.preview()
        self.assertTrue(self.plugin._browser.session)

    def test_pages_are_stable_across_uploads_and_support_parent(self):
        self.assertEqual(self.open(), 26)
        _, first = self.send("L", 0, 5)
        self.assertEqual(len(first), 6)
        (self.root / "AAA.gcode").write_text("G28\n")
        _, later = self.send("L", 20, 5)
        self.assertEqual(len(later), 6)
        _, earlier = self.send("L", 0, 5)
        self.assertEqual([x.split()[3:] for x in first], [x.split()[3:] for x in earlier])
        _, last = self.send("L", 25, 5)
        self.assertEqual(len(last), 2)
        _, empty = self.send("D", 1)
        self.assertTrue(empty[0].endswith("00000000 00000001"))
        _, parent = self.send("D", 0)
        self.assertTrue(parent[0].endswith("0000001B 00000000"))
        _, invalid = self.send("L", 0, 16)
        self.assertTrue(invalid[0].split()[2].startswith("E"))

    def test_preview_keeps_path_on_host_and_waits_for_print_event(self):
        preview, response = self.preview()
        metadata = response[0].split()
        self.assertEqual([int(v, 16) for v in metadata[-2:]], [900, 5321])
        name = b"".join(bytes.fromhex(command.split()[-1]) for command in response[1:-1])
        self.assertEqual(name.decode("gbk"), self.long_name)
        self.assertTrue(all(len(line) < 96 for line in response))
        self.assertFalse(self.jobs)
        request, commands = self.send("S", preview)
        self.assertEqual(commands, [])
        self.assertEqual(len(self.jobs), 1)
        job, print_after_select = self.jobs[0]
        self.assertEqual(job.path, "Folder/" + self.path.name)
        self.assertTrue(print_after_select)
        self.assertEqual(self.send("S", preview, req=request)[1], [])
        self.assertEqual(len(self.jobs), 1)
        self.busy = True
        self.plugin.on_event("PrintStarted", {"path": job.path, "origin": "local"})
        self.assertEqual(self.commands_seen[-1], "M9000 B J{:08X} {:08X}".format(request, self.session))

    def test_confirmation_is_single_use_and_reconnect_rejects_old_frames(self):
        preview, _ = self.preview()
        request, _ = self.send("S", preview)
        _, used = self.send("S", preview)
        self.assertTrue(used[0].split()[2].startswith("E"))
        self.plugin._reset_connection()
        old_session = self.session
        self.open()
        self.send("S", preview, req=request + 100, session=old_session)
        self.assertEqual(len(self.jobs), 1)

    def test_reboot_handshake_replaces_session_even_if_request_id_restarts(self):
        preview, _ = self.preview()
        old = self.session
        self.request = 0
        self.open()
        self.assertNotEqual(self.session, old)
        self.assertEqual(self.send("S", preview, session=old)[1], [])
        self.assertFalse(self.jobs)

    def test_missing_replaced_and_outside_files_cannot_start(self):
        preview, _ = self.preview()
        self.path.unlink()
        (self.path).write_text("M104 S120\n")
        _, replaced = self.send("S", preview)
        self.assertTrue(replaced[0].endswith("00000002"))
        self.path.unlink()
        elsewhere = self.root.parent / "outside.gcode"
        elsewhere.write_text("G28\n")
        self.path.symlink_to(elsewhere)
        _, invalid = self.send("P", 1)
        self.assertTrue(invalid[0].endswith("00000001"))
        self.path.unlink()
        _, deleted = self.send("P", 1)
        self.assertTrue(deleted[0].endswith("00000002"))
        self.assertFalse(self.jobs)

    def test_busy_or_unready_printer_rejects_confirmation(self):
        preview, _ = self.preview()
        for busy, ready, code in ((True, True, 3), (False, False, 4), (False, True, 4)):
            self.busy, self.ready = busy, ready
            self.operational = busy or not ready
            _, commands = self.send("S", preview)
            self.assertTrue(commands[0].endswith("{:08X}".format(code)))
        self.assertFalse(self.jobs)

    def test_connection_change_during_job_preparation_cannot_start(self):
        preview, _ = self.preview()
        def create_job(location, path):
            self.current_connection = object()
            return self.storage.create_job(path)
        file_manager = self.plugin._file_manager
        if hasattr(file_manager, "create_job"):
            patch_job = patch.object(file_manager, "create_job", create_job)
        else:
            def path_on_disk(location, path):
                self.current_connection = object()
                return self.path_on_disk(location, path)
            patch_job = patch.object(file_manager, "path_on_disk", path_on_disk)
        with patch_job:
            _, commands = self.send("S", preview)
        self.assertTrue(commands[0].endswith("00000004"))
        self.assertFalse(self.jobs)

    def test_cancelled_preview_cannot_start(self):
        preview, _ = self.preview()
        self.send("X", 1)
        _, commands = self.send("S", preview)
        self.assertTrue(commands[0].endswith("00000001"))
        self.assertFalse(self.jobs)

    def test_thumbnail_transfer_uses_existing_m9001_acknowledgements(self):
        stream = io.BytesIO()
        Image.new("RGB", (16, 8), "white").save(stream, "PNG")
        payload = base64.b64encode(stream.getvalue()).decode()
        self.path.write_text("; thumbnail begin 16x8 {}\n; {}\n; thumbnail end\n".format(
            len(payload), payload))
        preview, _ = self.preview()
        self.assertFalse(any(command.startswith("M9001 ") for command in self.commands_seen))
        self.auto_thumbnail_ack = True
        request, commands = self.send("T", preview)
        header = base64.b64decode(commands[0][7:].replace("_", "G"))
        self.assertEqual(header[:6], b"\x02" + request.to_bytes(4, "big") + b"\x02")
        draw_ops = b"".join(base64.b64decode(cmd[7:].replace("_", "G"))[7:-4]
                            for cmd in commands if cmd.startswith("M9001 D"))
        self.assertEqual(draw_ops, bytes((0, 0, 0, 1, 10, 25, 123, 122,
                                         0, 255, 255, 1, 52, 70, 67, 77)))
        self.assertTrue(commands[-2].startswith("M9001 E"))
        self.assertEqual(commands[-1], "M9000 B T{:08X} 00000001".format(request))
        self.assertFalse(self.jobs)

    def test_blank_thumbnail_leaves_the_native_fallback(self):
        stream = io.BytesIO()
        Image.new("RGBA", (96, 96), (255, 0, 0, 0)).save(stream, "PNG")
        payload = base64.b64encode(stream.getvalue()).decode()
        self.path.write_text("; thumbnail begin 96x96\n; {}\n; thumbnail end\n".format(payload))
        preview, _ = self.preview()
        request, commands = self.send("T", preview)
        self.assertEqual(commands, ["M9000 B T{:08X} 00000000".format(request)])

    def test_failed_thumbnail_keeps_explicit_start_available(self):
        preview, _ = self.preview()
        with patch("octoprint_LCD_E3V3SE.browser.extract_thumbnail", side_effect=ValueError("bad image")):
            request, commands = self.send("T", preview)
        self.assertEqual(commands, ["M9000 B T{:08X} 00000002".format(request)])
        self.assertFalse(self.jobs)
        self.send("S", preview)
        self.assertEqual(len(self.jobs), 1)


if __name__ == "__main__":
    unittest.main()
