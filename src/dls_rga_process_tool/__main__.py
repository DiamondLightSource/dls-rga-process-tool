"""Interface for ``python -m dls_rga_process_tool``."""

from __future__ import annotations

import logging
import sys
import time
from argparse import ArgumentParser, Namespace
from collections.abc import Callable, Sequence

from . import __version__

__all__ = ["main"]


def _scan(o: Namespace) -> int:
    """Headless: filament on, one complete sweep, CSV, then safe shutdown."""
    from .export import write_csv
    from .model import ScanSettings
    from .session import DeviceSession, completed
    from .sim import SimulatedRga
    from .transport import TcpTransport, Transport

    host: str = o.host
    port: int = o.port

    def factory() -> Transport:
        if host == "simulated":
            return SimulatedRga(points_per_second=2000, warmup_s=1.0)
        return TcpTransport(host, port)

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
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--out", default="rga-scan.csv")
    p.add_argument(
        "--info-only",
        action="store_true",
        help="read-only: connect, print state, disconnect",
    )
    opts = parser.parse_args(args)
    logging.basicConfig(
        level=logging.INFO if opts.debug else logging.WARNING,
        format="%(asctime)s %(message)s",
    )

    if opts.cmd == "scan":
        sys.exit(_scan(opts))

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
