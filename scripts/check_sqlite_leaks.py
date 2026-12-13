#!/usr/bin/env python3
"""Standalone 3-channel SQLite handle & telemetry thread leak gate.

Channels:
  A. warnings.catch_warnings(record=True) + simplefilter("always", ResourceWarning)
  B. sys.unraisablehook
  C. Net delta of live threads named ``wctx-telemetry-writer`` (by ``ident``)

Runs the full ``unittest`` discovery suite via ``TextTestRunner(warnings=None)``
so unittest does not override the ResourceWarning filter, performs two ``gc.collect()``
passes, and exits non-zero on any test failure, ResourceWarning, unraisable error,
or leaked ``wctx-telemetry-writer`` thread.
"""

from __future__ import annotations

import gc
import sys
import threading
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
TESTS_DIR = ROOT / "tests"
TELEMETRY_THREAD_NAME = "wctx-telemetry-writer"


def _telemetry_thread_idents() -> set[int]:
    return {
        t.ident
        for t in threading.enumerate()
        if t.name == TELEMETRY_THREAD_NAME and t.ident is not None
    }


def _is_sqlite_warning(msg: str) -> bool:
    low = msg.lower()
    return "sqlite" in low or "unclosed database" in low


def main(argv: list[str] | None = None) -> int:
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))

    args = argv if argv is not None else sys.argv[1:]
    verbosity = 2 if ("-v" in args or "--verbose" in args) else 1

    before_threads = _telemetry_thread_idents()
    unraisables: list[str] = []
    orig_unraisablehook = sys.unraisablehook

    def _record_unraisable(unraisable: sys.UnraisableHookArgs) -> None:
        exc_repr = repr(unraisable.exc_value) if unraisable.exc_value is not None else str(unraisable.exc_type)
        obj_repr = repr(unraisable.object) if unraisable.object is not None else "<none>"
        msg = unraisable.err_msg or "Exception ignored"
        unraisables.append(f"{msg}: {exc_repr} (object={obj_repr})")
        orig_unraisablehook(unraisable)

    sys.unraisablehook = _record_unraisable
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            suite = unittest.TestLoader().discover(start_dir=str(TESTS_DIR))
            runner = unittest.TextTestRunner(verbosity=verbosity, warnings=None)
            result = runner.run(suite)
            gc.collect()
            gc.collect()
    finally:
        sys.unraisablehook = orig_unraisablehook

    after_threads = _telemetry_thread_idents()
    leaked_threads = sorted(after_threads - before_threads)

    rw_list = [w for w in caught if issubclass(w.category, ResourceWarning)]
    sqlite_rw = [w for w in rw_list if _is_sqlite_warning(str(w.message))]

    print(
        f"\n[check_sqlite_leaks] tests_run={result.testsRun} "
        f"failures={len(result.failures)} errors={len(result.errors)} "
        f"sqlite_rw={len(sqlite_rw)} total_rw={len(rw_list)} "
        f"unraisable={len(unraisables)} leaked_threads={len(leaked_threads)}"
    )

    for idx, w in enumerate(sqlite_rw, 1):
        print(f"  [SQLite ResourceWarning #{idx}] {w.filename}:{w.lineno}: {w.message}")
    for idx, u in enumerate(unraisables, 1):
        print(f"  [Unraisable #{idx}] {u}")
    for ident in leaked_threads:
        print(f"  [LeakedThread] name={TELEMETRY_THREAD_NAME} ident={ident}")

    has_leaks = bool(sqlite_rw or unraisables or leaked_threads)
    if not result.wasSuccessful() or has_leaks:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
