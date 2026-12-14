"""Worker configuration, model settings, component versions and task parameters."""
import json
import logging
import os
from copy import deepcopy

from oasislmf import __version__ as mdk_version
from ods_tools import __version__ as ods_version
from pathlib2 import Path


def paths_to_absolute_paths(dictionary, config_path=''):
    basedir = os.path.dirname(config_path)
    if not isinstance(dictionary, dict):
        raise ValueError("Input must be a dictionary.")

    params = deepcopy(dictionary)
    for key, value in dictionary.items():
        # If the value is a string and exists as a path, convert it to absolute path
        if isinstance(value, str):
            path_value = os.path.join(basedir, value)
            if os.path.exists(path_value):
                params[key] = os.path.abspath(path_value)
        # if value is 'None' remote it
        elif value is None:
            del params[key]
    return params


def config_strip_default_exposure(config):
    """ Safeguard to make sure any 'oasislmf.json' files have platform default stripped out
    """
    exclude_list = [
        'oed_location_csv',
        'oed_accounts_csv',
        'oed_info_csv',
        'oed_scope_csv',
        'analysis_settings_json',
        'reporting_currency',
        'currency_conversion_json'
    ]
    return {k: v for k, v in config.items() if k not in exclude_list}


def get_oasislmf_config_path(settings):
    """ Search for the oasislmf configuration file, in order:

        1. The worker's 'oasislmf_config' setting ('OASIS_OASISLMF_CONFIG'), if the file exists
        2. '<model_data_directory>/oasislmf.json'
        3. '/var/oasis/oasislmf.json' (legacy model mount)

        If none exists, a warning is logged and the path from step 2 is returned.
    """
    model_root = settings.get('worker', 'model_data_directory', fallback='/home/worker/model')

    # 1: Explicit location
    conf_path = Path(settings.get('worker', 'oasislmf_config', fallback=""))
    if conf_path.is_file():
        return str(conf_path)

    # 2: Try generic model conf
    conf_path = Path(model_root, 'oasislmf.json')
    if conf_path.is_file():
        return str(conf_path)

    # 3: check compatibility look for older model mount
    conf_path = Path('/var/oasis', 'oasislmf.json')
    if conf_path.is_file():
        return str(conf_path)

    # 4: warn and return fallback
    logging.warning("WARNING: 'oasislmf.json' Configuration file not found")
    return str(Path(model_root, 'oasislmf.json'))


def get_model_settings_path(settings, config=None, config_path=''):
    """ Resolve the model settings file. The worker registers this file with the API and
        passes it to oasislmf as 'model_settings_json', so both always use the same file.

        Order of precedence:

        1. 'model_settings_json' in the model's 'oasislmf.json' ('config'), if set (strict).
           A relative path is resolved against the directory of 'config_path'; an absolute
           path is used as is. The file is not checked here: if it is missing or invalid,
           registration sends no settings and oasislmf fails the run, as it did before.
           There is no fallback to step 2.
        2. The worker's 'MODEL_SETTINGS_FILE' setting ('OASIS_MODEL_SETTINGS_FILE' or
           conf.ini, default '/home/worker/model/meta-data/model_settings.json'), if the
           file exists and passes ods_tools model settings validation (fallback). If it
           fails validation a warning is logged and it is skipped, so the model runs
           without settings, as it did before oasislmf was given this file.
        3. None: no settings are registered and oasislmf runs without a settings file.

        'config_path' is the 'oasislmf.json' found by 'get_oasislmf_config_path', which
        checks, in order:

        1. The worker's 'oasislmf_config' setting ('OASIS_OASISLMF_CONFIG'), if the file exists.
        2. '<model_data_directory>/oasislmf.json' ('model_data_directory' defaults to
           '/home/worker/model').
        3. '/var/oasis/oasislmf.json' (legacy model mount).
        4. Not found: a warning is logged and step 1 above is skipped.

        Args:
            settings: worker settings (configparser-like, with a 'worker' section)
            config (dict): the loaded 'oasislmf.json' contents, or None
            config_path (str): path 'config' was loaded from

        Returns:
            str or None: path to the model settings file
    """
    config_fp = (config or {}).get('model_settings_json')
    if config_fp:
        return os.path.abspath(os.path.join(os.path.dirname(config_path), config_fp))
    settings_fp = settings.get('worker', 'MODEL_SETTINGS_FILE', fallback=None)
    if settings_fp and os.path.isfile(settings_fp) and _model_settings_valid(settings_fp):
        return settings_fp
    return None


def _model_settings_valid(settings_fp):
    """ Validate a model settings file with the ods_tools version oasislmf uses.
        Logs a warning with the validation errors and returns False if it fails.
    """
    from ods_tools.oed import ModelSettingHandler
    try:
        ModelSettingHandler.make().load(settings_fp)
        return True
    except Exception as e:
        logging.warning(
            "MODEL_SETTINGS_FILE '{}' failed validation, it will not be registered or used "
            "for runs (set 'model_settings_json' in oasislmf.json to require it): {}".format(settings_fp, e)
        )
        return False


def get_model_settings(settings):
    """ Load the model settings registered with the API, from the same file oasislmf
        runs with (see 'get_model_settings_path'). Returns None if it can't be loaded.
    """
    config_path = get_oasislmf_config_path(settings)
    config = {}
    if os.path.isfile(config_path):
        try:
            with open(config_path) as f:
                config = json.load(f)
        except Exception as e:
            logging.error("Failed to load oasislmf config '{}': {}".format(config_path, e))

    settings_fp = get_model_settings_path(settings, config, config_path)
    if not settings_fp:
        return None
    try:
        with open(settings_fp) as f:
            return json.load(f)
    except Exception as e:
        logging.error("Failed to load Model settings '{}': {}".format(settings_fp, e))
    return None


def config_add_model_settings(config, settings, config_path=''):
    """ Set 'model_settings_json' in the oasislmf config to the file the worker registered
        with the API (see 'get_model_settings_path'), so runs use the same model settings.
    """
    settings_fp = get_model_settings_path(settings, config, config_path)
    if not settings_fp:
        return config
    return {**config, 'model_settings_json': settings_fp}


def get_oed_version():
    try:
        from ods_tools.oed.oed_schema import OedSchema
        OedSchemaData = OedSchema.from_oed_schema_info(oed_schema_info=os.environ.get('OASIS_OED_SCHEMA_INFO', None))
        return OedSchemaData.schema['version']
    except Exception:
        logging.exception("Failed to get OED version info")
        return None


def get_worker_versions():
    """ Search and return the versions of Oasis components
    """
    ktool_ver_str = 'pytools'
    plat_ver_file = '/home/worker/VERSION'
    oed_schma_ver = get_oed_version()

    if os.path.isfile(plat_ver_file):
        with open(plat_ver_file, 'r') as f:
            plat_ver_str = f.read().strip()
    else:
        plat_ver_str = ""

    return {
        "oasislmf": mdk_version,
        "ktools": ktool_ver_str,
        "platform": plat_ver_str,
        "ods-tools": ods_version,
        "oed-schema": oed_schma_ver,
    }


def unwrap_task_args(task_args):
    """ Takes the args of a celery task return, and rolls back the nesting to the
        first dict found, then return dict by value

        called_params = unwrap_task_args(kwargs.get('args'))
    """
    value = task_args
    while isinstance(value, list) and value:
        value = value[0]
    return deepcopy(value) if isinstance(value, dict) else {}


def update_params(params, given_params):
    """
    Changes exposure run's given parameters.
    """
    ALLOWED_PARAMS = [
        'kernel_alloc_rule_il',
        'model_perils_covered',
        'loss_factor',
        'supported_oed_coverage_types',
        'fmpy_sort_output',
        'fmpy_low_memory',
        'extra_summary_cols',
        'kernel_alloc_rule_ri',
        'check_oed',
        'disaggregation',
        'verbose'
    ]
    for k, v in given_params.items():
        if k in ALLOWED_PARAMS:
            params[k] = v
    if 'disaggregation' not in given_params and given_params.get('do_disaggregation') is not None:
        params['disaggregation'] = 'items' if given_params['do_disaggregation'] else 'none'
    if params['supported_oed_coverage_types'] == [0]:
        params['supported_oed_coverage_types'] = None
    params["output_file"] = "outfile.csv"
