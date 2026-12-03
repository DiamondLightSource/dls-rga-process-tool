"""Interface for ``python -m dls_rga_process_tool``."""

from __future__ import annotations

import logging
import sys
import time
from argparse import ArgumentParser, Namespace
from collections.abc import Callable, Sequence
from dataclasses import replace

from . import __version__

__all__ = ["main"]


def _scan(o: Namespace) -> int:
    """Headless: filament on, one complete sweep, CSV, then safe shutdown."""
    from .export import write_csv
    from .model import ScanSettings
    from .session import DeviceSession, completed, easyview_source
    from .sim import SimulatedRga
    from .transport import RecordingTransport, TcpTransport, Transport

    host: str = o.host
    port: int = o.port

    def factory() -> Transport:
        if host == "simulated":
            return SimulatedRga(points_per_second=2000, warmup_s=1.0)
        t: Transport = TcpTransport(host, port)
        if o.record:
            t = RecordingTransport(t, o.record)
        return t

    sim_holder: list[Transport] = []

    def once() -> Transport:
        if not sim_holder:
            sim_holder.append(factory())
        return sim_holder[0]

    settings = ScanSettings(
        first_mass=o.first,
        last_mass=o.last,
        accuracy=o.accuracy,
        points_per_peak=o.ppp,
        detector=o.detector,
        egain=0,
        source=o.source if o.source is not None else 0,
    )
    settings.validate()
    s = DeviceSession(once, f"{host}:{port}", o.serial)
    s.start()

    def wait(cond: Callable[[], bool], timeout: float) -> bool:
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                return False
            time.sleep(0.1)
        return True

    rc = 1
    try:
        if not wait(lambda: s.snapshot().connected and s.idle(), 15):
            print("could not connect:", s.snapshot().last_error)
            return 1
        st = s.snapshot()
        print(
            f"{st.serial} {st.name} {st.greeting} state={st.sensor_state} "
            f"owner={st.owner or '-'} filament={st.filament.get('SummaryState')}"
        )
        if o.source is None:
            ev = easyview_source(st.source_names)
            settings = replace(settings, source=ev if ev is not None else 0)
        print(
            f"source settings {settings.source}"
            + (
                f" ({st.source_names[settings.source]})"
                if settings.source < len(st.source_names)
                else ""
            )
            + f"; X-trip {st.filament.get('ExternalTripEnable', '?')}"
        )
        if o.info_only:
            return 0
        s.submit("filament_on", 1)
        wait(s.idle, 300)
        st = s.snapshot()
        if st.filament.get("SummaryState") != "ON":
            print("filament not ON:", st.last_error)
            return 1
        print("filament ON; scanning", settings)
        s.submit("start", settings)
        ok = wait(
            lambda: bool(completed(s.sweeps())) or bool(s.snapshot().last_error),
            o.timeout,
        )
        done = completed(s.sweeps())
        if not ok or not done:
            print(
                "no completed sweep:",
                s.snapshot().last_error,
                [x.label() + " " + x.note for x in s.sweeps()],
            )
            for x in s.sweeps():  # grid diagnostics for commissioning
                if x.masses:
                    print(
                        f"  #{x.scan_id}: {len(x.masses)} samples "
                        f"(expected {x.settings.expected_points}), "
                        f"first mass {x.masses[0]!r}, last {x.masses[-1]!r}, "
                        f"zero {x.zero}"
                    )
            return 1
        n = write_csv(done[0], o.out)
        print(f"wrote {n} rows to {o.out}")
        rc = 0
    finally:
        s.close(120)
        print("shutdown:", s.snapshot().shutdown_result or s.snapshot().last_error)
    return rc


def _sources(o: Namespace) -> int:
    """Read-only dump of SourceInfo and DetectorInfo for every source set."""
    from .probe import read_sources
    from .sim import SimulatedRga
    from .transport import TcpTransport, Transport

    t: Transport = (
        SimulatedRga() if o.host == "simulated" else TcpTransport(o.host, o.port)
    )
    try:
        sets = read_sources(t)
    except (OSError, TimeoutError, ValueError) as e:
        print(f"failed: {type(e).__name__}: {e}")
        return 1
    keys = sorted({k for s in sets for k in s.fields} - {"SourceIndex"})
    print(f"{'':24}" + "".join(f"{s.index:>14}" for s in sets))
    for k in keys:
        vals = [s.fields.get(k, "-") for s in sets]
        flag = "  <- differs" if len(set(vals)) > 1 else ""
        print(f"{k:24}" + "".join(f"{v[:13]:>14}" for v in vals) + flag)
    names = [d.name for d in sets[0].detectors] if sets else []
    for n in names:
        for attr in ("factor", "voltage"):
            vals = [
                next(
                    (f"{getattr(d, attr):.4g}" for d in s.detectors if d.name == n), "-"
                )
                for s in sets
            ]
            flag = "  <- differs" if len(set(vals)) > 1 else ""
            print(f"{n + ' ' + attr:24}" + "".join(f"{v:>14}" for v in vals) + flag)
    return 0


def main(args: Sequence[str] | None = None) -> None:
    """Start the RGA scan GUI, or run a headless scan."""
    parser = ArgumentParser(description="Analogue scans on MKS RGAs (ASCII TCP)")
    parser.add_argument("-v", "--version", action="version", version=__version__)
    parser.add_argument(
        "--demo", action="store_true", help="GUI against a simulated RGA (no network)"
    )
    parser.add_argument("--debug", action="store_true", help="log protocol traffic")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("scan", help="headless: one analogue sweep to CSV")
    p.add_argument("host", help="RGA address, or 'simulated'")
    p.add_argument("--port", type=int, default=10014)
    p.add_argument("--serial", default=None)
    p.add_argument("--first", type=int, default=1)
    p.add_argument("--last", type=int, default=10)
    p.add_argument("--accuracy", type=int, default=5)
    p.add_argument("--ppp", type=int, default=32)
    p.add_argument(
        "--detector",
        type=int,
        default=0,
        help="0 Faraday, 1-3 multiplier settings (default 0)",
    )
    p.add_argument(
        "--source",
        type=int,
        default=None,
        help="ion source settings index (default: the RGA's EasyView set, as "
        "Process Eye; 0 if it has none)",
    )
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--out", default="rga-scan.csv")
    p.add_argument(
        "--record",
        metavar="FILE",
        help="append every byte sent to and received from the RGA to FILE "
        "(for replay tests)",
    )
    p.add_argument(
        "--info-only",
        action="store_true",
        help="read-only: connect, print state, disconnect",
    )
    p = sub.add_parser(
        "sources",
        help="read-only: print every ion source settings set and its detector "
        "calibration",
    )
    p.add_argument("host", help="RGA address, or 'simulated'")
    p.add_argument("--port", type=int, default=10014)
    opts = parser.parse_args(args)
    logging.basicConfig(
        level=logging.INFO if opts.debug else logging.WARNING,
        format="%(asctime)s %(message)s",
    )

    if opts.cmd == "scan":
        sys.exit(_scan(opts))
    if opts.cmd == "sources":
        sys.exit(_sources(opts))

    # Qt is imported here so --version/--help/scan work without a display
    from PySide6.QtWidgets import QApplication

    from .gui import MainWindow
    from .store import Store

    app = QApplication.instance() or QApplication(sys.argv[:1])
    win = MainWindow(Store(), demo=opts.demo)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
