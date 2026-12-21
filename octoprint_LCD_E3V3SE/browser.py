"""Connection-scoped LCD storage browser over M9000, with M9001 previews."""
import os
import re
import secrets
import stat
import threading
import time
from queue import Empty, Full, Queue

from octoprint.filemanager import valid_file_type

from .drawing import DrawingClient
from .print_card import card_operations, rgb565
from .thumbnails import extract_thumbnail

PREFIX = "M9000 browser "
MAX_BATCH = 5
NAME_CHUNK = 26
MAX_NAME = 254
HEADER_LIMIT = 256 * 1024
ORCA_FILAMENT = re.compile(rb"(?m)^;\s*total filament length \[mm\]\s*[:=]\s*(\d+(?:\.\d+)?)")
ARITY = {"Q": 1, "K": 0, "L": 2, "D": 1, "P": 1, "T": 1, "S": 1, "X": 1}
HEX = re.compile(r"[0-9A-F]{8}\Z")
LOCAL = "local"


class BrowserError(Exception):
    pass


def parse_request(line):
    if not line.startswith(PREFIX):
        return None
    # The received hook sees the raw readline() result, including CR/LF.
    line = line.rstrip("\r\n")
    if len(line) > 80:
        return None
    fields = line[len(PREFIX):].split(" ")
    kind = fields[0]
    if kind not in ARITY or len(fields) != 2 + ARITY[kind] + (kind != "Q"):
        return None
    if not all(HEX.fullmatch(field) for field in fields[1:]):
        return None
    request = tuple(int(field, 16) for field in fields[1:])
    return (kind, *request) if request[0] else None


def lcd_chars(name):
    for char in name:
        yield char.encode("gbk", "replace") if char.isprintable() else b"?"


def lcd_chunks(chars, width):
    chunk = bytearray()
    for char in chars:
        if len(chunk) + len(char) > width:
            yield bytes(chunk)
            chunk.clear()
        chunk.extend(char)
    if chunk:
        yield bytes(chunk)


def row_label(name):
    chars = list(lcd_chars(name))
    if sum(map(len, chars)) <= 22:
        return b"".join(chars)
    head = next(lcd_chunks(chars, 13))
    tail = next(lcd_chunks(reversed(chars), 6))
    # Reverse by character, keeping GBK byte pairs intact.
    suffix = []
    remaining = len(tail)
    for char in reversed(chars):
        if not remaining:
            break
        suffix.append(char)
        remaining -= len(char)
    return head + b"..." + b"".join(reversed(suffix))


def number(value):
    try:
        return min(0xFFFFFFFF, max(0, round(float(value))))
    except (ValueError, TypeError, OverflowError):
        return 0


class Browser:
    def __init__(self, plugin, connection):
        self.plugin = plugin
        self.connection = connection
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.requests = Queue(maxsize=4)
        self.worker = None
        self.closed = False
        self.session = 0
        self.last = 0
        self.directory = ""
        self.entries = []
        self.preview = None
        self.pending_start = None
        self.start_acknowledged = False
        self.transport = None
        self.draw = DrawingClient(self.send)

    def send(self, command):
        if self.closed:
            raise RuntimeError("LCD browser is closed")
        self.plugin._send_drawing_command(command, self.connection)

    def enabled(self):
        return self.plugin._settings.get_boolean(["enable_lcd_file_browser"])

    def wake(self):
        with self.condition:
            self.condition.notify_all()

    def wait_for_print_start(self, cancelled, timeout=15):
        """Queue the native card only after this browser's J acknowledgement.

        OctoPrint dispatches PrintStarted asynchronously from beforePrintStarted.
        The caller already owns a counted file-stream hold; plugin commands can
        still drain. No serial-hook thread waits here.
        """
        until = time.monotonic() + timeout
        with self.condition:
            if not self.session:
                return not cancelled()  # Ordinary host printing also works with the browser disabled.
            while self.session and not self.closed and not cancelled():
                remaining = until - time.monotonic()
                if remaining <= 0:
                    return False
                self.condition.wait(remaining)
            return (not self.closed or self.start_acknowledged) and not cancelled()

    def reply(self, kind, request, *args):
        line = "M9000 B {}{:08X}".format(kind, request)
        for arg in args:
            line += " " + (arg.hex().upper() if isinstance(arg, bytes) else "{:08X}".format(arg))
        self.send(line)

    def close(self):
        with self.condition:
            if self.session and not self.closed:
                try:
                    self.reply("X", 0, self.session)
                except RuntimeError:
                    pass  # Reconnect already invalidated this connection's sender.
            self.closed = True
            self.session = 0
            self.pending_start = None
            self.condition.notify_all()
        self.draw.cancel(disconnected=True)

    def received(self, line):
        if line.startswith("M9001 "):
            self.draw.received(line)
            return
        parsed = parse_request(line)
        if parsed is None:
            return
        if not self.enabled():
            if not self.pending_start:
                self.close()
            return
        with self.lock:
            if self.closed:
                return
            try:
                self.requests.put_nowait(parsed)
            except Full:
                return  # Firmware expires the request. A start is never retried.
            if self.worker is None:
                self.worker = threading.Thread(target=self.run, name="lcd-browser", daemon=True)
                self.worker.start()

    def run(self):
        while True:
            try:
                command = self.requests.get(timeout=2)
            except Empty:
                with self.lock:
                    if self.requests.empty():
                        self.worker = None
                        return
                continue
            try:
                if not self.closed:
                    self.handle(*command)
            except BrowserError as error:
                self.reply_error(command[1], error.args[0])
            except Exception:
                if not self.closed:
                    self.plugin._plugin_logger.exception("LCD browser request failed")
                    self.reply_error(command[1], 6)
            finally:
                self.requests.task_done()

    def reply_error(self, request, code):
        try:
            self.reply("E", request, code)
        except RuntimeError:
            pass  # The connection changed during the request.

    def handle(self, kind, request, session, *args):
        if not self.enabled():
            if not self.pending_start:
                self.close()
            return
        if kind == "Q":
            if session != 1:
                return
            # A fresh Q may come from firmware that rebooted without closing USB.
            # Rotate the session, so any queued request from the old UI is invalid.
            self.last = request
            if not self.plugin._printer.is_operational():
                return
            self.transport = self.current_transport()
            self.directory, self.entries = "", self.list_directory("")
            self.preview = None
            self.start_acknowledged = False
            with self.lock:
                if self.closed:
                    return
                self.session = secrets.randbelow(0xFFFFFFFF) + 1
                self.reply("C", request, self.session, len(self.entries))
            return
        if not self.session or session != self.session or request <= self.last:
            return
        self.last = request
        if kind == "K":
            self.reply("K", request)
        elif kind == "X":
            self.preview = None
            if args[0] == 0:
                with self.lock:
                    self.session = 0
        elif kind == "D":
            index = args[0]
            directory = self.entry(index, folder=True)[1] if index else self.directory.rpartition("/")[0]
            self.entries = self.list_directory(directory)
            self.directory, self.preview = directory, None
            self.reply("D", request, len(self.entries), bool(directory))
        elif kind == "L":
            start, count = args
            if start > len(self.entries) or not 1 <= count <= MAX_BATCH:
                raise BrowserError(1)
            for index in range(start, min(start + count, len(self.entries))):
                folder, _, name = self.entries[index]
                self.reply("I", request, index, bytes((int(folder) + 48,)) + row_label(name))
            self.reply("L", request)
        elif kind == "P":
            self.inspect(request, self.entry(args[0], folder=False))
        elif kind in ("T", "S"):
            if self.preview is None or self.preview[0] != args[0]:
                raise BrowserError(1)
            _, path, fingerprint = self.preview
            disk_path, current = self.resolve_file(path)
            if current != fingerprint:
                self.preview = None
                raise BrowserError(2)
            if kind == "T":
                self.thumbnail(request, disk_path)
            else:
                self.start(request, path, fingerprint)

    def entry(self, index, folder):
        if not 1 <= index <= len(self.entries) or self.entries[index - 1][0] != folder:
            raise BrowserError(1)
        return self.entries[index - 1]

    def list_directory(self, directory):
        manager = self.plugin._file_manager
        if directory:
            self.resolve_path(directory)
            if not manager.folder_exists(LOCAL, directory):
                raise BrowserError(2)
        files = manager.list_files(LOCAL, path=directory or None, recursive=False).get(LOCAL, {})
        entries = []
        for key, data in files.items():
            key = data.get("name", key)  # OctoPrint may normalize the original directory key.
            if not key or key in (".", "..") or any(char in key for char in "/\\\0"):
                continue
            path = directory + "/" + key if directory else key
            folder = data.get("type") == "folder"
            if folder or valid_file_type(path, type="gcode"):
                display = data.get("display") or key
                entries.append((folder, path, display))
        return sorted(entries, key=lambda entry: (not entry[0], entry[2].casefold(), entry[1]))

    def resolve_path(self, path):
        manager = self.plugin._file_manager
        root = os.path.realpath(manager.path_on_disk(LOCAL, ""))
        disk_path = manager.path_on_disk(LOCAL, path)
        resolved = os.path.realpath(disk_path)
        if os.path.commonpath((root, resolved)) != root or os.path.relpath(resolved, root) != path:
            raise BrowserError(1)
        return resolved

    def resolve_file(self, path):
        resolved = self.resolve_path(path)
        if not valid_file_type(path, type="gcode") or not self.plugin._file_manager.file_exists(LOCAL, path):
            raise BrowserError(2)
        try:
            info = os.stat(resolved)
        except OSError as error:
            raise BrowserError(2) from error
        if not stat.S_ISREG(info.st_mode):
            raise BrowserError(1)
        return resolved, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    def inspect(self, request, entry):
        _, path, name = entry
        disk_path, fingerprint = self.resolve_file(path)
        native = self.plugin._file_manager.get_metadata(LOCAL, path) or {}
        analysis = native.get("analysis") or {}
        seconds = number(analysis.get("estimatedPrintTime"))
        filament = min(0xFFFFFFFF, sum(number(tool.get("length")) for tool in
                                      (analysis.get("filament") or {}).values()
                                      if isinstance(tool, dict)))
        if not seconds or not filament:
            # Orca writes job statistics near the end. M73 R is usually in the header.
            with open(disk_path, "rb") as stream:
                if not seconds:
                    header = stream.read(HEADER_LIMIT).decode("utf-8", errors="replace")
                    _, estimate = self.plugin.find_first_m73_from_content(header)
                    seconds = number(number(estimate) * 60)
                if not filament:
                    stream.seek(max(0, fingerprint[2] - 65536))
                    match = ORCA_FILAMENT.search(stream.read(65536))
                    if match:
                        filament = number(match[1])
        self.preview = (request, path, fingerprint)
        self.reply("M", request, seconds, filament)
        offset = 0
        for chunk in lcd_chunks(lcd_chars(name), NAME_CHUNK):
            if offset + len(chunk) > MAX_NAME - 3:
                self.reply("N", request, offset, b"...")
                offset += 3
                break
            self.reply("N", request, offset, chunk)
            offset += len(chunk)
        self.reply("P", request, offset)

    def thumbnail(self, request, disk_path):
        settings = self.plugin._settings
        result = 0
        try:
            if settings.get(["enable_gcode_preview"]) and settings.get(["lcd_protocol"]) != "v1":
                fallback = bool(settings.get(["enable_thumbnail_fallback"]))
                with open(disk_path, encoding="utf-8", errors="replace") as stream:
                    lines = stream.read(HEADER_LIMIT).splitlines()
                    encoded = extract_thumbnail(lines, allow_fallback=fallback)
                if encoded:
                    with self.plugin.decode_base64_image(encoded) as image:
                        pixels = rgb565(image)
                    if any(pixels):
                        # Browser v1 is itself proof of a firmware with M9001 v2.
                        self.draw.received("M9001 CAPS 2 42 240 320")
                        self.draw.render(card_operations(pixels, border=False), sid=request, preview=True)
                        result = 1
        except Exception:
            self.plugin._plugin_logger.debug("LCD file preview failed", exc_info=True)
            result = 2
        self.reply("T", request, result)

    def current_transport(self):
        printer = self.plugin._printer
        return getattr(printer, "current_connection", getattr(printer, "_comm", None))

    def start(self, request, path, fingerprint):
        printer = self.plugin._printer
        manager = self.plugin._file_manager
        self.check_ready(printer)
        session = self.session
        # Native selection with start-after-select is one OctoPrint operation.
        # Prepare before taking the connection lock, then check the file and link again.
        modern = hasattr(manager, "create_job")
        job = manager.create_job(LOCAL, path) if modern else manager.path_on_disk(LOCAL, path)
        with self.plugin._connection_lock:
            if (self.closed or not session or session != self.session
                    or not self.enabled()
                    or self.connection != self.plugin._connection_generation
                    or self.current_transport() is not self.transport):
                raise BrowserError(4)
            self.check_ready(printer)
            if self.resolve_file(path)[1] != fingerprint:
                raise BrowserError(2)
            self.pending_start = (self.session, request, path, time.monotonic() + 15)
            self.preview = None  # The confirmation token is single use.
            try:
                if modern:
                    printer.set_job(job, print_after_select=True)
                else:
                    printer.select_file(job, False, printAfterSelect=True)
            except Exception:
                self.pending_start = None
                raise

    def check_ready(self, printer):
        if (self.pending_start and time.monotonic() < self.pending_start[3]
                or printer.is_printing() or printer.is_paused()):
            raise BrowserError(3)
        if not printer.is_operational() or not printer.is_ready():
            raise BrowserError(4)

    def print_started(self, payload):
        with self.condition:
            if (self.closed or not self.session or self.current_transport() is not self.transport
                    or not self.plugin._printer.is_printing()):
                return
            pending = self.pending_start
            self.pending_start = None
            request = 0
            if pending and payload.get("origin") == LOCAL and payload.get("path") == pending[2]:
                if self.session == pending[0]:
                    request = pending[1]
            self.preview = None
            try:
                self.reply("J", request, self.session)
                self.start_acknowledged = True
            except RuntimeError:
                self.closed = True
            finally:
                self.session = 0
                self.condition.notify_all()

    def print_failed(self):
        with self.lock:
            if self.pending_start:
                session, request, _, _ = self.pending_start
                self.pending_start = None
                if session == self.session:
                    self.reply_error(request, 5)
