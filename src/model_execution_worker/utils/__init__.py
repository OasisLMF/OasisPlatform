"""Helpers for the model execution worker, grouped by area in the modules of this package.

Everything public is re-exported here, so `from .utils import X` works whatever module X is in.
Patch a name in the module that defines and uses it (e.g. `utils.merge._merge_csv_streaming`),
not here: patching the re-export doesn't change what that module calls.
"""
from .task_logging import (
    TaskLogFilter,
    LoggingTaskContext,
    log_params,
)
from .config import (
    paths_to_absolute_paths,
    config_strip_default_exposure,
    config_add_model_settings,
    get_oasislmf_config_path,
    get_model_settings,
    get_model_settings_path,
    get_oed_version,
    get_worker_versions,
    unwrap_task_args,
    update_params,
)
from .exceptions import (
    InvalidInputsException,
    MissingModelDataException,
)
from .files import (
    TemporaryDir,
    extract_tar_once,
    merge_dirs,
    PRE_ANALYSIS_EXPOSURE_CONFIG,
    copy_pre_analysis_extra_files,
    prepare_complex_model_file_inputs,
    copy_or_download,
    get_lookup_success_file,
    get_destination_file,
    get_all_exposure_files,
)
from .run import (
    run_oasis,
    run_function,
)
from .notify import (
    notify_api_status_v1,
    notify_api_status_v2,
    notify_subtask_status_v2,
)
from .keys import (
    KEYS_FORMAT_EXT,
    load_subject_at_risk_data,
    subject_at_risk_chunk_rows,
    take_subject_at_risk_rows,
    split_subject_at_risk_data,
    store_subject_at_risk_chunks,
    load_subject_at_risk_chunk,
    get_keys_format,
    generate_chunk_keys,
)
from .merge import (
    merge_dataframes,
    take_first,
)

__all__ = [
    'TaskLogFilter',
    'LoggingTaskContext',
    'log_params',
    'paths_to_absolute_paths',
    'config_strip_default_exposure',
    'config_add_model_settings',
    'get_oasislmf_config_path',
    'get_model_settings',
    'get_model_settings_path',
    'get_oed_version',
    'get_worker_versions',
    'unwrap_task_args',
    'update_params',
    'InvalidInputsException',
    'MissingModelDataException',
    'TemporaryDir',
    'extract_tar_once',
    'merge_dirs',
    'PRE_ANALYSIS_EXPOSURE_CONFIG',
    'copy_pre_analysis_extra_files',
    'prepare_complex_model_file_inputs',
    'copy_or_download',
    'get_lookup_success_file',
    'get_destination_file',
    'get_all_exposure_files',
    'run_oasis',
    'run_function',
    'notify_api_status_v1',
    'notify_api_status_v2',
    'notify_subtask_status_v2',
    'KEYS_FORMAT_EXT',
    'load_subject_at_risk_data',
    'subject_at_risk_chunk_rows',
    'take_subject_at_risk_rows',
    'split_subject_at_risk_data',
    'store_subject_at_risk_chunks',
    'load_subject_at_risk_chunk',
    'get_keys_format',
    'generate_chunk_keys',
    'merge_dataframes',
    'take_first',
]
