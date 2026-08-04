#!/usr/bin/env python3
"""Dry-run by default. Sending requires --apply. NOT scheduled — see CHANGELOG
2026-08-02 and memehound/cielo_sync.py for why this is not on a timer."""
from memehound.cielo_sync import main


if __name__ == "__main__":
    raise SystemExit(main())
