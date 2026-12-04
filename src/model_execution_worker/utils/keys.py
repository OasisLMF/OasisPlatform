"""Distributed keys generation (lookup): splitting the exposure into chunks and looking them up."""
import functools
import logging
import os
import pathlib

import numpy as np
import pandas as pd

from ...common.filestore.filestore import get_filestore
from ...conf.iniconf import settings


logger = logging.getLogger(__name__)


# --- keys generation (lookup) helpers, used by distributed_tasks ------------ #
# Kept free of the celery app so they can also run in a subprocess (`run_function`).

KEYS_FORMAT_EXT = {'parquet': 'parquet', 'oasis': 'csv'}


@functools.lru_cache(maxsize=None)
def _worker_filestore():
    """ The worker's filestore, built from its settings (as `distributed_tasks.filestore`) """
    return get_filestore(settings)


def load_subject_at_risk_data(params):
    """ Returns the subject at risk (SAR) exposure as a DataFrame, with 'loc_id' assigned

    The SAR source depends on the class of business: the location file for
    property / marine, but the account file for cyber / liability, which can be
    run with no location file at all. Both files are loaded (when present) so the
    class of business is detected the same way as in `write_input_files`.
    """
    from ods_tools.oed.exposure import OedExposure

    def _abs_path(key):
        return pathlib.Path(os.path.abspath(params[key])) if params.get(key) else None

    exposure = OedExposure(
        location=_abs_path('oed_location_csv'),
        account=_abs_path('oed_accounts_csv'),
        oed_schema_info=params.get('oed_schema_info') or os.environ.get("OASIS_OED_SCHEMA_INFO", None),
        check_oed=params.get('check_oed', True),
        use_field=True,
        backend_dtype=params.get('oed_backend_dtype', 'pd_dtype'),
        disable_oed_version_update=params.get('disable_oed_version_update', False),
    )

    try:
        # Oasislmf 2.4.x
        from oasislmf.utils.data import prepare_oed_exposure
        prepare_oed_exposure(exposure)
    except ImportError:
        # Fallback Oasislmf LTS 2.3.x, LTS 1.28.x (location based models only)
        from oasislmf.utils.data import prepare_location_df
        exposure.location.dataframe = prepare_location_df(exposure.location.dataframe)
        return exposure.location.dataframe

    return exposure.get_subject_at_risk_source().dataframe


def subject_at_risk_chunk_rows(sar_df, num_chunks):
    """ Returns the row positions of `sar_df` in each of its `num_chunks` lookup chunks

    Split by subject id ('loc_id') rather than by row, so that every row for a
    subject (e.g. multiple layers of a cyber account) is looked up in the same chunk.
    The subjects, in order of first appearance, are split into `num_chunks` even
    blocks, and each row is assigned its chunk in one pass.
    """
    codes, sar_ids = pd.factorize(sar_df['loc_id'], use_na_sentinel=False)
    chunk_sizes = [len(ids) for ids in np.array_split(np.arange(len(sar_ids)), num_chunks)]
    row_chunks = np.repeat(np.arange(num_chunks), chunk_sizes)[codes]

    # stable, so rows keep their original order within each chunk
    rows = np.argsort(row_chunks, kind='stable')
    return np.split(rows, np.searchsorted(row_chunks[rows], np.arange(1, num_chunks)))


def take_subject_at_risk_rows(sar_df, chunk_rows):
    """ Returns the `chunk_rows` of `sar_df` as a new frame

        Slicing keeps a categorical column's full category list, so without dropping the
        unused categories every chunk carries the whole portfolio's values (e.g. a unique
        'LocNumber'), which parquet then repeats in every row group of each chunk file.
    """
    chunk_df = sar_df.iloc[chunk_rows].reset_index(drop=True)
    for col in chunk_df.select_dtypes('category').columns:
        chunk_df[col] = chunk_df[col].cat.remove_unused_categories()
    return chunk_df


def split_subject_at_risk_data(sar_df, num_chunks, chunk_idx):
    """ Returns the `chunk_idx` slice of `sar_df`, split into `num_chunks` parts
        (see `subject_at_risk_chunk_rows`)
    """
    chunk_rows = subject_at_risk_chunk_rows(sar_df, num_chunks)[chunk_idx]
    return take_subject_at_risk_rows(sar_df, chunk_rows)


def store_subject_at_risk_chunks(params, num_chunks, chunks_dir, filestore=None):
    """ Load the SAR exposure once, split it into `num_chunks` parquet files and
        store them, returning one filestore reference per lookup chunk

        Without this every 'prepare_keys_file_chunk' task loads and checks the
        whole portfolio just to keep its own rows, so lookup memory and CPU grow
        with the chunk count.

        `filestore` defaults to the worker's (built from its settings), e.g. when
        run in a subprocess.
    """
    filestore = filestore or _worker_filestore()
    sar_df = load_subject_at_risk_data(params)

    chunk_refs = []
    for chunk_idx, chunk_rows in enumerate(subject_at_risk_chunk_rows(sar_df, num_chunks)):
        chunk_fp = os.path.join(chunks_dir, f'sar-chunk-{chunk_idx + 1}.parquet')
        chunk_df = take_subject_at_risk_rows(sar_df, chunk_rows)
        chunk_df.to_parquet(chunk_fp, index=False)
        chunk_refs.append(filestore.put(
            chunk_fp,
            filename=os.path.basename(chunk_fp),
            subdir=params['storage_subdir']
        ))
        os.remove(chunk_fp)
    return chunk_refs


def load_subject_at_risk_chunk(params, num_chunks, chunk_idx, filestore=None):
    """ Returns this lookup chunk's SAR rows, from the file stored by
        'pre_analysis_hook' when there is one, otherwise by loading and splitting
        the full exposure (e.g. the API didn't send 'num_chunks' to the hook)

        The chunk file is read straight from the filestore, as 'filestore.get'
        on S3 / Azure also leaves a copy in the worker's data cache. `filestore`
        defaults to the worker's (built from its settings).
    """
    sar_chunks = params.get('sar_chunks') or []
    if len(sar_chunks) != num_chunks:
        if sar_chunks:
            logger.warning(f'Expected {num_chunks} pre-split exposure chunks, got {len(sar_chunks)}, loading the full exposure')
        elif num_chunks > 1:
            logger.info('No pre-split exposure chunks, loading the full exposure')
        return split_subject_at_risk_data(load_subject_at_risk_data(params), num_chunks, chunk_idx)

    with (filestore or _worker_filestore()).open(sar_chunks[chunk_idx], 'rb') as f:
        return pd.read_parquet(f)


def get_keys_format(params):
    """ Return the oasislmf 'keys_format' and matching file extension for the
        distributed lookup. Chunk merging only supports the tabular formats, so
        'json' falls back to the default, 'parquet'.
    """
    keys_format = (params.get('keys_format') or 'parquet').lower()
    if keys_format not in KEYS_FORMAT_EXT:
        logger.warning(f'keys_format "{keys_format}" is not supported for distributed lookups, using "parquet"')
        keys_format = 'parquet'
    return keys_format, KEYS_FORMAT_EXT[keys_format]


def generate_chunk_keys(params, num_chunks, chunk_idx, chunk_target_dir, filestore=None):
    """ Run the keys lookup for one chunk of the exposure, writing its keys files
        to `chunk_target_dir` (the body of the 'prepare_keys_file_chunk' task).
    """
    from oasislmf.preparation.lookup import OasisLookupFactory
    _, lookup = OasisLookupFactory.create(
        lookup_config_fp=params.get('lookup_config_json', None),
        model_keys_data_path=params.get('lookup_data_dir', None),
        model_version_file_path=params.get('model_version_csv', None),
        lookup_module_path=params.get('lookup_module_path', None),
        complex_lookup_config_fp=params.get('lookup_complex_config_json', None),
        user_data_dir=params.get('user_data_dir', None),
        output_directory=chunk_target_dir,
    )

    sar_df = load_subject_at_risk_chunk(params, num_chunks, chunk_idx, filestore=filestore)

    # With no location file the chunk count isn't capped by the row count
    # (see `_get_inputs_generation_chunks`), so a chunk can be empty. Skip the
    # lookup, `collect_keys` merges whatever the other chunks produced.
    if sar_df.empty:
        logger.info(f'Lookup chunk {chunk_idx + 1}/{num_chunks} is empty --skipped--')
    else:
        keys_format, keys_ext = get_keys_format(params)
        chunk_keys_fp = os.path.join(chunk_target_dir, f'keys.{keys_ext}')
        chunk_keys_errors_fp = os.path.join(chunk_target_dir, f'keys-errors.{keys_ext}')
        lookup.generate_key_files(
            location_fp=None,
            location_df=sar_df,
            successes_fp=chunk_keys_fp,
            errors_fp=chunk_keys_errors_fp,
            output_format=keys_format,
            keys_success_msg=False,
            multiproc_enabled=params.get('lookup_multiprocessing', False),
            multiproc_num_cores=params.get('lookup_num_processes', -1),
            multiproc_num_partitions=params.get('lookup_num_chunks', -1),
        )
