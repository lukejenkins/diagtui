# diagtui

> Part of the **[cellular `diag*` toolkit](https://github.com/lukejenkins/cellular#the-diag-toolkit)**: start there for how the capture/decode pieces fit together.

A terminal app for people who know cellular modems: pick a modem plugged into
this computer, read its details, download its qdb, and record DIAG logs while
you reproduce a problem.

![diagtui recording DIAG logs: size, rate, free disk, and the busiest log codes and versions as they arrive](https://raw.githubusercontent.com/lukejenkins/diagtui/main/img/06-logging-live.png)

diagtui is only a screen. Everything it does is an ordinary Python function in
the `diagmunge`, `diaggrok` and `diaggulp` packages, which a script can call
directly without diagtui.

## Install

```sh
pip install diagtui
diagtui            # open the screen
diagtui --resume   # reopen the modem and item you were on
```

To upgrade, run `pip install --upgrade diagtui`. What changed in each version is on the
[releases page](https://github.com/lukejenkins/diagtui/releases).

It needs Python 3.11 or newer and runs on Linux. macOS support, through a DIAG
serial bridge, has not been tried on a real Mac yet. Reading a modem's ports usually needs root or membership of the
group that owns the serial devices (`dialout` on most Linux systems).

## What it does

- **Finds modems** on USB and PCIe and probes each serial port with read-only
  queries (AT, a DIAG version request, NMEA sentences) to learn what it is. A
  port that does not answer gets nothing more.
- **Reads the modem's details**: identity, SIM state, registration, signal. Raw
  answers are shown after their meaning, e.g. `registered, roaming  [0,5]`.
- **Downloads the qdb**: every file the modem's DIAG file server offers. The qdb
  is what turns the modem's terse debug messages into text.
- **Records DIAG logs** with a preset: everything, signalling only, signalling
  plus debug messages (often ten times the size), debug messages only, or GNSS.
  When a capture stops, the logging it turned on inside the modem is turned back
  off and checked. While logging, it shows the data rate, free disk space and the
  time left, and it stops a capture before the disk fills. It also lists the
  busiest log codes, one row per code and version in hex (`0xB0C0 v0x02`), and
  marks the ones the installed decoders have no parser for. `v-` means the
  code has no version. A code shown as `v?` has a single row: what is read as
  its version has taken more than four values, so it is a counter or a type
  number there and not a version.
- **Checks a finished capture**: which log codes and versions it holds, and
  which of them the installed decoders can read. This runs by itself when
  logging stops.
- **Makes a report to share** when a capture holds records in a format the
  decoder doesn't know yet (`LTE RRC messages (0xB0C0): 4,812 records in a
  format the decoder doesn't know yet (version 0x06)`). The report is
  `diaggrok.census` output, counts only, with its identity gate and self-check
  always on, saved as `census-<code>-v<version>.txt` in the session folder:
  paste its text, never the capture. If QCSuper or tshark is installed, a fuller
  report adds them; diagtui converts the capture for QCSuper itself. A capture
  of that one log code (no debug messages, QSH or events) is offered too, with a
  reminder to turn the radio off and on about two minutes in, so the modem reads
  the cell's system information again. On a model it has been tested on (the
  Inseego FX2000 so far), **Turn the radio off and on now** does that over the AT
  port: it asks first, sends `AT+CFUN=4`, waits 10 s, sends `AT+CFUN=1`, and
  writes every command and reply to the activity log. Logging keeps running.

Everything is saved under
`~/diagtui/<Vendor>/<Model>/<Firmware>/<serial or IMEI>/<session>/` (set
`DIAGTUI_HOME` to change it), including an activity log of what was done. A
firmware update starts a new `<Firmware>` folder by itself. The qdb belongs to a
firmware build, so it is kept once per build, in `<Firmware>/qdb/`, for every
modem on that build. Folders an earlier version made
(`<Vendor>_<Model>_<serial>/<session>/`) are moved into this layout at the next
start; a capture that is still running is left in place until it has stopped.

## How it looks

A dark, keyboard-only screen in the style of an old DOS utility: arrow keys,
Enter, Esc and letter keys; one tree from modems to what each modem has; the
commands on the bottom line. Nothing asks a question away from the cursor, and
slow work shows its progress in place.

![The modem list: three modems found, each checked and ready](https://raw.githubusercontent.com/lukejenkins/diagtui/main/img/01-modems.png)

After a capture stops, diagtui checks it and says in plain words when the modem
sent records in a format the decoder doesn't know yet, with the report to share
one keypress away:

![A stopped capture with a format the decoder doesn't know yet, and the report actions](https://raw.githubusercontent.com/lukejenkins/diagtui/main/img/10-unknown-format.png)

The screenshots show diagtui's real screen with made-up modems, SIM and cell.

## Tests

```sh
pip install "diagtui[test]"
pytest
```

The tests use fake serial ports and fake device trees; no modem is needed.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
