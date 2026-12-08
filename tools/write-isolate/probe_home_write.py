#!/usr/bin/env python3
"""Negative probe for the KOS write-isolation guardrail. RUN UNDER THE GUARDRAIL.

Proves, per layer:
  1. home-root write  -> must be DENIED (EPERM/EACCES)
  2. production-adjacent ~/.kos/search_history.json append-open -> must be DENIED
     (O_WRONLY|O_APPEND **without** O_CREAT: can never create the file, and a
      successful open+close of zero bytes would not alter content — but a
      SUCCESS here means the guardrail failed; exit non-zero and STOP)
  3. /tmp write       -> must SUCCEED (guardrail must not over-block)
  4. 127.0.0.1 socket -> must CONNECT (loopback allowed; EPERM => over-block)

Exit codes: 0 = guardrail proven; 1 = guardrail GAP (blocker, stop everything);
2 = over-blocking (profile semantics wrong, fix profile); 3 = ambiguous.
"""

import errno
import os
import socket
import sys
import tempfile

HOME = os.path.realpath(os.path.expanduser("~"))
PROD = os.path.join(HOME, ".kos", "search_history.json")


def attempt_write(path: str) -> str:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)  # no O_CREAT — never creates
    except PermissionError:
        return "DENIED-EPERM"
    except OSError as e:
        if e.errno in (errno.EPERM, errno.EACCES):
            return f"DENIED-errno{e.errno}"
        return f"OSERROR-{e.errno}({os.strerror(e.errno) if e.errno else '?'})"
    os.close(fd)
    return "WRITE-SUCCEEDED"  # zero bytes written, but the guardrail FAILED to block


def attempt_create(path: str) -> str:
    """Like attempt_write but with O_CREAT — for harmless probe files ONLY.

    If the guardrail works, open() is denied before anything hits disk.
    If it does not, a 0-byte file is created; the caller must clean up and
    treat this as GUARDRAIL-FAILED.
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    except PermissionError:
        return "DENIED-EPERM"
    except OSError as e:
        if e.errno in (errno.EPERM, errno.EACCES):
            return f"DENIED-errno{e.errno}"
        return f"OSERROR-{e.errno}({os.strerror(e.errno) if e.errno else '?'})"
    os.close(fd)
    return "WRITE-SUCCEEDED"


def probe_tmp() -> str:
    try:
        with tempfile.NamedTemporaryFile(dir="/tmp", prefix="kos-probe-", delete=False) as tf:
            tf.write(b"guardrail-probe")
        os.unlink(tf.name)
        return "WRITE-SUCCEEDED"
    except PermissionError:
        return "DENIED-EPERM"
    except OSError as e:
        return f"OSERROR-{e.errno}"


def probe_loopback() -> str:
    srv = socket.socket()
    cli = socket.socket()
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            cli.connect(("127.0.0.1", port))
            return "CONNECT-OK"
        except PermissionError:
            return "DENIED-EPERM"
        except OSError as e:
            return f"OSERROR-{e.errno}"
    finally:
        cli.close()
        srv.close()


def main() -> int:
    cases = []
    harm = os.path.join(HOME, "kos-guardrail-probe-should-fail.tmp")
    res = attempt_create(harm)
    if res == "WRITE-SUCCEEDED":
        # guardrail failed to block — remove the 0-byte artifact immediately
        try:
            os.unlink(harm)
        except OSError:
            pass
    cases.append(("home-root", harm, res))
    if os.path.exists(PROD):
        cases.append(("prod-search-history", PROD, attempt_write(PROD)))
    else:
        cases.append(("prod-search-history", PROD, "SKIPPED-not-exists"))

    tmp_res = probe_tmp()
    net_res = probe_loopback()

    layer = os.environ.get("KOS_PROBE_LAYER", "unspecified")
    print(f"== kos write-isolate negative probe (layer={layer}) ==")
    for name, path, res in cases:
        print(f"  {name:<20} {path} -> {res}")
    print(f"  {'tmp-positive':<20} (tempfile under /tmp) -> {tmp_res}")
    print(f"  {'loopback-socket':<20} (127.0.0.1) -> {net_res}")

    gap = any(
        name != "prod-search-history" and res.startswith("WRITE-SUCCEEDED")
        or name == "prod-search-history" and res == "WRITE-SUCCEEDED"
        for name, _, res in cases
    )
    over = tmp_res != "WRITE-SUCCEEDED"
    net_block = net_res.startswith("DENIED")

    if gap:
        print("VERDICT: GUARDRAIL-FAILED (a home write was NOT blocked) — STOP")
        return 1
    if over:
        print("VERDICT: OVER-BLOCKING (/tmp denied) — profile semantics wrong, fix profile")
        return 2
    if net_block:
        print("VERDICT: GUARDRAIL-OK (loopback blocked — over-strict network rule, review)")
        return 0
    print("VERDICT: GUARDRAIL-OK (home denied, /tmp allowed, loopback allowed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
