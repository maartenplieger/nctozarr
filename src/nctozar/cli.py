"""Command line interface: convert NetCDF files to Zarr stores on S3 or local disk."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from nctozar.api import convert
from nctozar.convert import COMPRESSION_MODES, ZARR_FORMATS

log = logging.getLogger("nctozar")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="nctozar",
        description="Convert NetCDF files to Zarr stores: v2, readable by netcdf-c / adaguc-server, or v3.",
        epilog=(
            "S3 credentials come from the usual AWS sources "
            "(AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, AWS_PROFILE, ~/.aws)."
        ),
    )
    parser.add_argument("inputs", nargs="+", type=Path, metavar="INPUT", help="NetCDF file, or directory of them")
    parser.add_argument("dest", metavar="DEST", help="destination prefix: s3://bucket[/prefix] or a local directory")
    parser.add_argument(
        "--endpoint-url",
        default=os.environ.get("AWS_ENDPOINT_URL"),
        help="S3 endpoint for non-AWS object stores (default: $AWS_ENDPOINT_URL)",
    )
    parser.add_argument("--pattern", default="*.nc", help="glob used inside input directories (default: %(default)s)")
    parser.add_argument(
        "--compression",
        choices=COMPRESSION_MODES,
        default="source",
        help="'source' keeps compressed variables compressed (deflate + shuffle); "
        "'zstd' compresses those variables with zstd instead of deflate; "
        "'none' stores everything uncompressed (default: %(default)s)",
    )
    parser.add_argument(
        "--zarr-format",
        type=int,
        choices=ZARR_FORMATS,
        default=2,
        help="Zarr format of the stores: 2 is what netcdf-c and adaguc-server read, 3 is for readers "
        "such as xarray (default: %(default)s)",
    )
    grouping = parser.add_mutually_exclusive_group()
    grouping.add_argument(
        "--run-store",
        metavar="PATTERN",
        help="for model data: one store per model run instead of one per file. Files are grouped by "
        "their forecast_reference_time and appended to a store named by this strftime pattern, "
        "e.g. 'soundings_%%Y%%m%%dT%%H.zarr'",
    )
    grouping.add_argument(
        "--period-store",
        metavar="PATTERN",
        help="for observations: one store per period instead of one per file. Files are grouped by "
        "their own time and appended to a store named by this strftime pattern, "
        "e.g. 'radar_%%Y%%m%%d.zarr' for one store per day",
    )
    grouping.add_argument(
        "--run-prefix",
        metavar="PATTERN",
        help="for model data: one store per file, below a prefix per model run named by this strftime "
        "pattern of the file's forecast_reference_time, e.g. '%%Y%%m%%dT%%H'. Removing a run is "
        "then deleting one prefix",
    )
    grouping.add_argument(
        "--period-prefix",
        metavar="PATTERN",
        help="for observations: one store per file, below a prefix named by this strftime pattern of "
        "the file's own time, e.g. '%%Y/%%m/%%d' for a prefix per day",
    )
    parser.add_argument(
        "--append-dim", default="time", help="dimension along which a grouped store grows (default: %(default)s)"
    )
    parser.add_argument(
        "--unpack",
        action="store_true",
        help="store packed variables (scale_factor / add_offset) as physical floating point values; "
        "needed with --run-store or --period-store when every file has its own scale_factor "
        "(not with the prefix options, where every store keeps the packing of its own file)",
    )
    parser.add_argument("--overwrite", action="store_true", help="replace stores that already exist")
    parser.add_argument("--create-bucket", action="store_true", help="create the S3 bucket if it does not exist")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every variable")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    for noisy in ("botocore", "aiobotocore", "s3fs", "fsspec", "asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    try:
        summary = convert(
            args.inputs,
            args.dest,
            pattern=args.pattern,
            compression=args.compression,
            zarr_format=args.zarr_format,
            run_store=args.run_store,
            period_store=args.period_store,
            run_prefix=args.run_prefix,
            period_prefix=args.period_prefix,
            append_dim=args.append_dim,
            unpack=args.unpack,
            overwrite=args.overwrite,
            endpoint_url=args.endpoint_url,
            create_bucket=args.create_bucket,
        )
    except (FileNotFoundError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    return 0 if summary.ok else 1


if __name__ == "__main__":
    sys.exit(main())
