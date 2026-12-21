"""Coordinate the real metadata worker with asynchronous browser start events."""
import base64
import threading
import unittest
from unittest.mock import patch

import test_unified_plugin as fixture


@unittest.skipIf(fixture.module is None, "Requires the OctoPrint Python environment")
class BrowserStartOrderTests(unittest.TestCase):
    setUp = fixture.UnifiedPluginTests.setUp
    hold = fixture.UnifiedPluginTests.hold
    received = fixture.UnifiedPluginTests.received
    connect = fixture.UnifiedPluginTests.connect
    render_job = fixture.UnifiedPluginTests.render_job

    def send(self, command, **kwargs):
        if command.startswith("M9000 B J"):
            self.browser_visible = False
        if getattr(self, "browser_visible", False) and command.startswith("M9001 B"):
            self.commands.append(command)
            raw = base64.b64decode(command[7:].replace("_", "G"))
            self.received("M9001 BUSY {:08X} 0000".format(int.from_bytes(raw[1:5], "big")))
            return
        fixture.UnifiedPluginTests.send(self, command, **kwargs)

    def arm_start(self):
        self.connect("v2")
        self.browser_visible = True
        self.settings["enable_lcd_file_browser"] = True
        browser = self.plugin._browser
        browser.session = 0xABCDEF
        browser.transport = browser.current_transport()
        browser.pending_start = (browser.session, 10, "test.gcode", float("inf"))
        self.waiting = threading.Event()
        original = browser.condition.wait

        def wait(timeout):
            self.waiting.set()
            return original(timeout)

        browser.condition.wait = wait
        return {"origin": "local", "path": "test.gcode"}

    def start_hook(self):
        self.plugin.gcode_script_hook(None, "gcode", "beforePrintStarted")
        self.assertTrue(self.waiting.wait(2), "Metadata worker did not reach the start barrier")
        self.assertEqual(self.holds, 2)
        self.assertFalse(any(c == "M9000 S1" or c.startswith("M9001 B") for c in self.commands))

    def assert_card_after_ack(self):
        self.assertTrue(self.released.wait(2))
        self.assertEqual(self.holds, 1)
        self.assertEqual(self.actions, [])
        self.assertTrue(self.plugin.sent_imagemap)
        ack = next(i for i, c in enumerate(self.commands) if c.startswith("M9000 B J"))
        begin = next(i for i, c in enumerate(self.commands) if c.startswith("M9001 B"))
        self.assertLess(ack, begin)
        self.assertEqual(self.commands[-1], "M9000 D1")

    def test_event_first_draws_after_ack(self):
        payload = self.arm_start()
        self.plugin.on_event("PrintStarted", payload)
        self.render_job()
        self.assert_card_after_ack()

    def test_hook_first_keeps_hold_until_ack_then_draws(self):
        payload = self.arm_start()
        self.start_hook()
        self.plugin.on_event("PrintStarted", payload)
        self.assert_card_after_ack()

    def test_cancel_while_waiting_releases_only_own_hold(self):
        self.arm_start()
        self.start_hook()
        self.plugin.on_event("PrintCancelled", {})
        self.assertTrue(self.released.wait(2))
        self.assertEqual(self.holds, 1)
        self.assertEqual(self.actions, [])
        self.assertFalse(any(c.startswith("M9001 B") for c in self.commands))

    def test_disconnect_while_waiting_wakes_old_worker(self):
        self.arm_start()
        self.start_hook()
        self.plugin.on_event("Disconnected", {})
        self.assertTrue(self.released.wait(2))
        self.assertEqual(self.holds, 1)
        self.assertFalse(any(c.startswith("M9001 B") for c in self.commands))

    def test_missing_event_wait_is_bounded_and_releases_hold(self):
        self.arm_start()
        browser = self.plugin._browser
        wait = browser.wait_for_print_start
        browser.wait_for_print_start = lambda cancelled: wait(cancelled, timeout=0)
        self.render_job()
        self.assertFalse(self.plugin.sent_imagemap)
        self.assertFalse(any(c.startswith("M9001 B") for c in self.commands))

    def test_failed_ack_does_not_unblock_drawing(self):
        payload = self.arm_start()
        self.start_hook()
        original = self.plugin._printer.commands

        def fail_ack(command, **kwargs):
            if command.startswith("M9000 B J"):
                raise RuntimeError("connection changed")
            return original(command, **kwargs)

        self.plugin._printer.commands = fail_ack
        self.plugin.on_event("PrintStarted", payload)
        self.assertTrue(self.released.wait(2))
        self.assertFalse(self.plugin.sent_imagemap)
        self.assertFalse(any(c.startswith("M9001 B") for c in self.commands))

    def test_disabled_browser_preserves_ordinary_print_card(self):
        self.connect("v2")
        self.assertFalse(self.settings["enable_lcd_file_browser"])
        self.plugin._settings.get_boolean = lambda keys: bool(self.settings.get(keys[0]))
        with patch("octoprint.plugin.SettingsPlugin.on_settings_save"):
            self.plugin.on_settings_save({"enable_lcd_file_browser": False})
        self.assertTrue(self.plugin._browser.closed)
        self.render_job()
        self.assertTrue(self.plugin.sent_imagemap)

    def test_disabling_does_not_cancel_an_already_accepted_start(self):
        payload = self.arm_start()
        self.start_hook()
        self.settings["enable_lcd_file_browser"] = False
        self.plugin._settings.get_boolean = lambda keys: bool(self.settings.get(keys[0]))
        with patch("octoprint.plugin.SettingsPlugin.on_settings_save"):
            self.plugin.on_settings_save({"enable_lcd_file_browser": False})
        self.assertFalse(self.plugin._browser.closed)
        self.plugin.on_event("PrintStarted", payload)
        self.assert_card_after_ack()


if __name__ == "__main__":
    unittest.main()
