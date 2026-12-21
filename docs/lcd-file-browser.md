# OctoPrint browsing from the C13 LCD

Install this plugin together with the [matching C13 host-only firmware branch](https://github.com/navaismo/Marlin_bugfix_2.1_E3V3SE/tree/c13_pure_octoprint). In an existing Alpine OctoPrint virtual environment, install the matching revision and restart the service using its existing service configuration.

```sh
python -m pip install --upgrade --force-reinstall --no-build-isolation --no-deps \
  'https://github.com/navaismo/Octoprint-LCD_E3V3SE/archive/refs/heads/main.zip'
```

For a fresh install, omit `--no-deps` or use the ZIP in OctoPrint's Plugin Manager. Enable **Browse and start OctoPrint files from the printer LCD** under **LCD Protocol**. This switch defaults OFF; the matching C13 Pure/EVA01 firmware must also enable `OCTOPRINT_FILE_BROWSER` (or `octoprint_file_browser` in Actions), which defaults OFF. C14 and combined SD/host browser support are excluded. Keep **LCD Protocol** on **Auto** or **M9001 Draw v2**, enable G-code preview, and connect at 115200 baud. Upload files to OctoPrint **local** storage. Press **Print** on the LCD, choose a folder or G-code file, and rotate to confirm on the preview. The initial selection is **Cancel**.

The plugin uses OctoPrint's internal file manager to list and resolve G-code files, read analysis, and create the native job. It uses OctoPrint's printer interface to select and start the file and observes `PrintStarted` before acknowledging it. OctoPrint owns streaming, pause, resume and cancel. The browser runs on the existing serial hook with a bounded worker queue. It sends one page at a time from a stable snapshot of the current directory and reads file details only on selection. OctoPrint analysis supplies time and filament when available. The file's initial M73 estimate and the Orca filament-length summary can fill missing values. Thumbnail previews use the existing extractor, RGB565 compositor and M9001 v2 drawing client.

## Compatibility and protocol

Browser v1 negotiates through firmware `M9000 browser Q` and host `M9000 B C`. The firmware asks for bounded pages, directory changes, file details, thumbnail, and print using `L`, `D`, `P`, `T` and `S`. The host issues a new session with each handshake, ignores obsolete or duplicate non-handshake requests, and uses short numeric IDs within the current directory. Those IDs never carry a path. A print requires a preview token from the same session and fails if the managed file vanished or changed since that preview. The host confirms only on a live `PrintStarted` event. A disconnect discards browser state. The browser's M9001 begin mode is bound to the outstanding thumbnail request and has the usual print-card bounds.

Legacy firmware continues using the original drawing and host actions. The LCD browser requires the matching firmware and plugin, and has no separate service. The switch in plugin settings enables this feature independently from thumbnails and normal host printing. Turning it OFF invalidates pending previews and start tokens; it does not cancel an already started job. Enabling it again requires a new browse session. The detailed wire format, C13 memory measurements, firmware installation, and physical validation sequence are in the [firmware browser specification](https://github.com/navaismo/Marlin_bugfix_2.1_E3V3SE/blob/c13_pure_octoprint/docs/octoprint-file-browser.md).

## Verification

Run the following inside the OctoPrint development environment.

```sh
python -m unittest discover -s tests
node tests/test_protocol_frontend.js
node tests/test_purge_frontend.js
```

The Python browser tests exercise actual OctoPrint local storage with simulated serial requests, thumbnail acknowledgements, and print events. They cover pagination, parent navigation, long names, invalid tokens, duplicate confirmations, deleted and replaced files, paths outside local storage, busy and unready printers, and disconnects. The visible labels follow the TJC panel's GBK character coverage. The preview reads thumbnails from the first 256 KiB; the existing print-card workflow retains its own recovery behavior. Physical validation on the stock C13 LCD and Alpine OctoPrint host is pending.

## Start ordering and cancellation

OctoPrint dispatches `PrintStarted` asynchronously from the `beforePrintStarted` script hook. The existing counted file-stream hold is acquired before the metadata worker waits for the browser acknowledgement to be queued. Only then can ordinary card commands be queued, preserving serial order even if the script hook executes first. The wait is bounded to 15 seconds; cancellation or disconnect wakes it. Disabling revokes an unconfirmed browser session through a session-scoped X notification. A start already accepted by OctoPrint still receives its J acknowledgement and print card; the switch does not cancel it. No serial-hook thread blocks, no extra resume command is sent, and another plugin's hold is preserved. Ordinary host printing does not wait when no browser session is active.

I verified both start-event orders with the real plugin worker and drawing client, including cancellation/disconnection during the wait, a missing event, failed acknowledgement, and browser disable/enable. This is software validation; it does not replace a physical C13 Pure/EVA01 acceptance test.
