#!/usr/bin/env python3
"""kos_write_isolate — Layer B (audit-hook) write isolation for KOS test runs.

Fail-closed ``sys.addaudithook`` guard: blocks write-mode file operations whose
target resolves outside the allowed roots, and raises ``PermissionError`` from
inside ``open()``/``os.open()`` so nothing is ever written.

Complements the sandbox-exec profile (layer A). Use alone when sandbox-exec is
unavailable; use together for defense in depth. Known limitation (by design):
the hook only sees operations issued through the Python interpreter of THIS
process — C-extension calls that bypass Python (e.g. the sqlite3 C library
calling open(2) directly) are invisible to layer B; layer A (seatbelt) covers
those at the OS level.

Usage:
    python -m kos_write_isolate <script.py | module> [args...]

Env:
    KOS_WRITE_ISOLATE_ROOTS  colon-separated allowed write roots
                             (default: /tmp:/private/tmp:/var/folders:/private/var/folders:/dev/null)
"""

from __future__ import annotations

import errno
import os
import runpy
import sys

_DEFAULT_ROOTS = (
    "/tmp:/private/tmp:/var/folders:/private/var/folders:/dev/null"
)

# os.open flag bits that make an open() a write-side open.
_WRITE_BITS = (
    getattr(os, "O_WRONLY", 0x1)
    | getattr(os, "O_RDWR", 0x2)
    | getattr(os, "O_APPEND", 0x8)
    | getattr(os, "O_CREAT", 0x200)
    | getattr(os, "O_TRUNC", 0x400)
)

_ALLOWED_ROOTS: tuple[str, ...] = ()

_PATH_EVENTS = (
    "os.mkdir",
    "os.remove",
    "os.rmdir",
    "os.symlink",
    "os.link",
    "os.truncate",
)
_SRC_DST_EVENTS = ("os.rename", "os.replace")
_DST_EVENTS = ("shutil.copyfile", "shutil.move")


def _compute_roots() -> tuple[str, ...]:
    raw = os.environ.get("KOS_WRITE_ISOLATE_ROOTS", _DEFAULT_ROOTS)
    # ":" separator; keep "," tolerated for typo-resilience.
    parts = raw.replace(",", ":").split(":")
    return tuple(
        os.path.realpath(p)
        for p in parts
        if p.strip()
    )


def _is_allowed(path: object) -> bool:
    if not isinstance(path, str) or not path:
        # Non-path args (fds, ints, None) cannot be judged -> do not block here.
        return True
    try:
        resolved = os.path.realpath(os.path.abspath(path))
    except Exception:
        return False  # fail-closed on unresolvable paths
    return resolved.startswith(_ALLOWED_ROOTS)


def _check_write(path: object) -> None:
    if _is_allowed(path):
        return
    raise PermissionError(
        errno.EPERM,
        "kos-write-isolate: write outside allowed roots blocked",
        path if isinstance(path, str) else repr(path),
    )


def _audit(event: str, args: tuple) -> None:  # type: ignore[no-untyped-def]
    try:
        if event == "open":
            path = args[0] if len(args) > 0 else None
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else None
            write = False
            if isinstance(flags, int):
                write = bool(flags & _WRITE_BITS)
            elif isinstance(mode, str):
                write = any(c in mode for c in "wxa+")
            if write:
                _check_write(path)
        elif event in _PATH_EVENTS or event in _DST_EVENTS:
            for a in args:
                _check_write(a)
        elif event in _SRC_DST_EVENTS:
            for a in args[:2]:
                _check_write(a)
    except PermissionError:
        raise  # this is the block signal — must propagate
    except Exception:
        # Never crash the interpreter on unrelated events; a crash here would
        # fail OPEN. Blocking decisions themselves never reach this handler.
        pass


def install() -> None:
    """Install the audit hook. Cannot be undone (CPython restriction)."""
    global _ALLOWED_ROOTS
    _ALLOWED_ROOTS = _compute_roots()
    sys.addaudithook(_audit)


def main(argv: list[str]) -> int:
    if not argv:
        sys.stderr.write(__doc__ or "")
        return 64
    install()
    sys.stderr.write(
        f"[kos-write-isolate] audit hook active, allowed roots: {_ALLOWED_ROOTS}\n"
    )
    target = argv[0]
    sys.argv = [target] + list(argv[1:])
    if target.endswith(".py"):
        runpy.run_path(target, run_name="__main__")
    else:
        runpy.run_module(target, run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
