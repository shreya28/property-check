#!/usr/bin/env python3
"""
Score the matching engine against a dataset's answer key (synthetic data only).

Kept for compatibility; this is the same as:
    property-check evaluate --data <data_dir> [--config FILE] [--out DIR]
"""
import sys

from property_check.cli import main

if __name__ == "__main__":
    args = sys.argv[1:]
    if args and not args[0].startswith("-"):
        args = ["--data", args[0]] + args[1:]
    main(["evaluate"] + [a for a in args if a != "--verbose"])
