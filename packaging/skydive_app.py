#!/usr/bin/env python3
"""Frozen macOS app entrypoint for Skydive.

Finder launches open the floating command bar in auto mode. Terminal launches
support the normal CLI flags. The bar/overlay helper children re-enter this same
executable via ``--skydive-helper`` so no Python interpreter is required on the
target Mac.
"""

from __future__ import annotations

import sys


def _dispatch_helper() -> None:
    if len(sys.argv) < 3 or sys.argv[1] != "--skydive-helper":
        return
    helper = sys.argv[2]
    # bar.py reads target at sys.argv[2]; overlay.py reads geometry there too.
    sys.argv = [helper] + sys.argv[3:]
    if helper == "bar":
        import bar

        raise SystemExit(bar._serve())
    if helper == "overlay":
        import overlay

        raise SystemExit(overlay._serve())
    raise SystemExit(f"Unknown Skydive helper: {helper}")


def main() -> None:
    _dispatch_helper()
    args = [arg for arg in sys.argv[1:] if not arg.startswith("-psn_")]
    if not args:
        args = ["--bar", "--mode", "auto"]
    import skydive

    raise SystemExit(skydive.main(args))


if __name__ == "__main__":
    main()
