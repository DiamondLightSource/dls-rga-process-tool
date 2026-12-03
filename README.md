[![CI](https://github.com/DiamondLightSource/dls-rga-process-tool/actions/workflows/ci.yml/badge.svg)](https://github.com/DiamondLightSource/dls-rga-process-tool/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/DiamondLightSource/dls-rga-process-tool/branch/main/graph/badge.svg)](https://codecov.io/gh/DiamondLightSource/dls-rga-process-tool)
[![PyPI](https://img.shields.io/pypi/v/dls-rga-process-tool.svg)](https://pypi.org/project/dls-rga-process-tool)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://www.apache.org/licenses/LICENSE-2.0)

# dls_rga_process_tool

A Linux replacement for the Process Eye EasyView analogue scan. It talks
directly to an MKS RGA (MicroVision 2 etc.) over the MKS ASCII protocol on
TCP port 10014. You don't need Windows, an IOC or Process Eye.

What            | Where
:---:           | :---:
Source          | <https://github.com/DiamondLightSource/dls-rga-process-tool>
PyPI            | `pip install dls-rga-process-tool`
Releases        | <https://github.com/DiamondLightSource/dls-rga-process-tool/releases>

```
uvx dls-rga-process-tool            # GUI (device list seeded with Oven 2)
uvx dls-rga-process-tool --demo     # GUI against a simulated RGA
uvx dls-rga-process-tool scan 172.23.242.77 --info-only       # read-only check
uvx dls-rga-process-tool sources 172.23.242.77  # read-only: ion source sets + detector cals
uvx dls-rga-process-tool scan 172.23.242.77 --first 1 --last 10 --out s.csv
```

From a checkout: `uv run dls-rga-process-tool [...]`. Add `--debug` to log
every command sent.

## GUI workflow

1. **Device**: filter the list by alias, serial or address. Use **Add
   endpoint…** to add a device and **Refresh** to read its state with Sensors/Info
   (read-only). **Connect** opens the device in *observation* mode. It does not
   take control, and reconnecting never replays earlier commands.
2. **Filament ON** asks you to confirm the vacuum permissive and warns if the
   RGA's external trip (X-trip) interlock is disabled. The X-trip state is shown
   next to the filament state. It then takes control, sends `FilamentControl On` and waits for the filament to report ON
   (warm-up, trip and bad emission are shown). **Filament OFF** and **Release
   control** undo this. Closing the window or pressing Disconnect stops the scan,
   turns the filament off if this session turned it on, and releases control. If
   any of these steps fails, the window says so and stays open.
3. **Start** runs continuous analogue sweeps. The plot fills as data arrives,
   with mass in AMU on the x axis and a log mbar axis. The heading shows the scan
   number and whether the sweep is acquiring, complete or partial.
4. Accuracy (0–8), detector (Faraday, Mult1–3), points per peak, eGain (what
   operators call sensitivity) and ion source settings set are separate
   controls. The source set defaults to the RGA's factory "EasyView" set, as
   Process Eye uses, unless you have saved settings for that serial. The display scale (log/linear, auto/fixed) changes only the
   plot, never the stored data.
5. **Apply at next sweep** queues new settings for the next sweep boundary.
   **Apply now** interrupts the current sweep, which is then marked partial.
   Settings are saved per serial in `~/.config/dls-rga-process-tool/`.
6. **Save CSV…** exports the selected completed sweep (or the latest completed
   one) while acquisition continues. Partial sweeps are refused.

## Modes

The buttons above the plot pick the mode. The banner next to them is coloured
for that mode (blue analogue, green trend, orange leak check) and says whether
it is running, so you can tell what the RGA is doing from across the room. The
mode cannot be changed while a measurement is running: Stop first.

- **Analogue scan**: the full spectrum as above. Common gas peaks are labelled
  (a guide only: 28 may be N₂ or CO) and hovering shows the mass and pressure
  under the cursor. **Pin as reference** draws the selected (or latest
  complete) sweep as a grey dashed line under the live one; **Load reference
  CSV…** does the same with a sweep saved earlier by this tool.
- **Trend**: a peak jump measurement (`AddPeakJump` + `MeasurementAddMass`) on
  the listed whole masses, default 2, 18, 28, 32, 44, plotted against time.
  Filter is PeakMax by default (max over the central ½ AMU). **Save trend
  CSV…** writes one row per sweep: UTC time and mbar per mass.
- **Leak check**: a fast peak jump on one mass (default 4, helium, accuracy 2)
  with a large live reading, the last two minutes plotted, and the reading
  turning red (with a beep) above the alarm threshold.

Trend and leak check use the same peak jump commands. They are written from
the MKS ASCII manual and the simulator, and have not yet been run on Oven 2.

CSV: UTF-8, one row per fractional-mass reading, columns `serial, scan_id,
utc_start, first_mass_amu, last_mass_amu, accuracy_code, points_per_peak,
detector, egain_index, source_index, mass_amu, partial_pressure_mbar,
raw_reading`. Floats
are written with `repr` so the values round-trip exactly. Each file is written
to a temporary file and then renamed into place.

## Hardware status (Oven 2, MKS104-J0123245)

- **Units**: the RGA reports Pa, converted to mbar by dividing by 100
  (`WIRE_PER_MBAR` in `model.py`). Checked on Oven 2: EasyView displays 1/100
  of the value Process Eye stores in its file (and that we read), and Diamond's
  rgamv2 driver also assumed Pa. The unconverted value is kept in `raw_reading`.
- **Completion**: a sweep is complete when the sample at
  `last + 0.5 - 1/ppp` arrives *and* every point of the
  `(last-first+1)*ppp` grid starting at `first - 0.5` is present exactly once.
  Anything else is marked partial. A sweep also becomes partial if no data
  arrives for 120 s. Confirmed on Oven 2: 3200 points from 0.5 to 100.46875
  AMU for 1-100 at 32 ppp, about 2 min 13 s per sweep at accuracy 5.
- Control, filament on, continuous scanning and stop were run on Oven 2 on
  2026-12-02 with no errors. Peaks fall on whole masses.
- **Unclean exit** (`kill -9` mid-scan, filament on, 2026-12-03): the RGA
  released control and switched the filament off by itself; seconds later it
  was `Ready` with no owner and a new session could take control.

## Code layout

`protocol` (framing and parsing), `transport` (TCP, replay and recording),
`session` (one worker thread per device; its `Phase` enum and `TRANSITIONS`
table define the lifecycle: disconnected, observing, controlling, scanning,
closed), `model` (settings, sweeps and the sweep assembler), `replay`
(sweeps rebuilt from a recording), `export`, `store`, `probe`, `sim`
(simulated MicroVision 2 used by `--demo` and the tests), `plotscale`,
`spectrum` (the plot widget, peak labels, cursor, reference), `trendview`
(trend plot and leak-check view), `scanform` (the settings forms) and `gui`.

## Recording real traffic for tests

`scan HOST --record FILE` appends every byte sent to and received from the
RGA to FILE. Copy a recording into `tests/fixtures/recordings/` (with the
`.rec` extension) and `tests/test_lifecycle.py` replays it through the decoder
and sweep assembler alone, checking that every finished sweep is a complete
grid. This tests the code against the RGA itself rather than the simulator. The handoff material is in `Linux-scan-handoff/`.
