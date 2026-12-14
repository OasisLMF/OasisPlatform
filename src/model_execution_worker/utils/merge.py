"""Merging the per-chunk output files of distributed tasks."""
import logging
import os
import shutil


logger = logging.getLogger(__name__)


_CSV_LINE_SEP = '\x1f'  # ASCII unit separator, used as a never-matching CSV delimiter
_CSV_SCAN_BLOCK = 1 << 24


def _csv_lines_mergeable(paths):
    """ True if the chunk CSVs can be merged as whole, unparsed lines: every file
        has the same header and no file contains a quote or the line separator.

        Any quote sends the merge to the column path. Line-level quote checks
        can't reliably spot a quoted field spanning lines (a stray `"` in an
        unquoted field can balance the count), and splitting such a field into
        lines would let unique() drop its continuation lines without an error.
        Quote-free files also have only one way to write each row, so matching
        rows on their raw text gives the same result as matching on fields.
    """
    header = None
    for path in paths:
        with open(path, 'rb') as f:
            first_line = f.readline().rstrip(b'\r\n')
            if header is None:
                header = first_line
            elif first_line != header:
                return False
            f.seek(0)
            while block := f.read(_CSV_SCAN_BLOCK):
                if b'"' in block or _CSV_LINE_SEP.encode() in block:
                    return False
    return True


def _merge_csv_streaming(paths, output_file):
    import polars as pl
    # scan_csv errors on a zero-byte file, so skip those first.
    non_empty_paths = []
    for path in paths:
        if os.path.getsize(path) > 0:
            non_empty_paths.append(str(path))  # polars mishandles pathlib2.Path
        else:
            logger.info(f"File {path} is empty. --skipped--")
    if not non_empty_paths:
        logger.warning(f"All files were empty: {paths}. --skipped--")
        return

    # Never infer types: inference breaks on header-only chunks (all-String),
    # rewrites values across chunks (1 -> 1.0) and fails on values past the
    # inference window. CSV in, CSV out, so values pass through as text.
    if _csv_lines_mergeable(non_empty_paths):
        # Fast path: each row is one string, so no field splitting and a single
        # hash per row in unique(). Duplicates are matched on exact text in both
        # paths (no type inference), so `1` and `1.0` are different rows.
        lazy_frames = [
            pl.scan_csv(path, separator=_CSV_LINE_SEP, quote_char=None, infer_schema=False)
            for path in non_empty_paths
        ]
        merged = pl.concat(lazy_frames, how='vertical')
        sink_kwargs = {'separator': _CSV_LINE_SEP, 'quote_style': 'never'}
    else:
        # diagonal concat: chunk files' column sets aren't always identical.
        lazy_frames = [pl.scan_csv(path, infer_schema=False) for path in non_empty_paths]
        merged = pl.concat(lazy_frames, how='diagonal')
        sink_kwargs = {}
    merged.unique(keep='first', maintain_order=True).sink_csv(str(output_file), **sink_kwargs)


def _merge_parquet_streaming(paths, output_file):
    import polars as pl
    import pyarrow as pa
    import pyarrow.parquet as pq
    # Dedup by content, not index - chunk files carry no meaningful index.
    valid_paths = []
    for path in paths:
        try:
            pq.ParquetFile(path).schema_arrow
            valid_paths.append(str(path))
        except pa.lib.ArrowInvalid:
            logger.info(f"File {path} is empty or unreadable. --skipped--")
    if not valid_paths:
        logger.warning(f"All files were empty or unreadable: {paths}. --skipped--")
        return

    # relaxed: a zero-row chunk written from pandas has all-null column types.
    lazy_frames = [pl.scan_parquet(path) for path in valid_paths]
    (
        pl.concat(lazy_frames, how='diagonal_relaxed')
        .unique(keep='first', maintain_order=True)
        .sink_parquet(str(output_file))
    )


def merge_dataframes(paths, output_file, file_type):
    if not paths:
        logger.warning("merge_dataframes was called with an empty path list.")
        return
    if file_type == 'csv':
        _merge_csv_streaming(paths, output_file)
    elif file_type == 'parquet':
        _merge_parquet_streaming(paths, output_file)


def take_first(paths, output_file):
    first_path = paths[0]
    logger.info(f"Using {first_path} and ignoring others.")
    shutil.copy2(first_path, output_file)
