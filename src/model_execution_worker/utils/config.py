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


def get_oasislmf_config_path(settings, model_id=None):
    """ Search for the oasislmf confiuration file
    """
    conf_path = None
    model_root = settings.get('worker', 'model_data_directory', fallback='/home/worker/model')

    # 1: Explicit location
    conf_path = Path(settings.get('worker', 'oasislmf_config', fallback=""))
    if conf_path.is_file():
        return str(conf_path)

    # 2: try 'model specific conf'
    if model_id:
        conf_path = Path(model_root, '{}-oasislmf.json'.format(model_id))
        if conf_path.is_file():
            return str(conf_path)

    # 3: Try generic model conf
    conf_path = Path(model_root, 'oasislmf.json')
    if conf_path.is_file():
        return str(conf_path)

    # 4: check compatibility look for older model mount
    conf_path = Path('/var/oasis', 'oasislmf.json')
    if conf_path.is_file():
        return str(conf_path)

    # 5: warn and return fallback
    logging.warning("WARNING: 'oasislmf.json' Configuration file not found")
    return str(Path(model_root, 'oasislmf.json'))


def get_model_settings(settings):
    """ Read the settings file from the path OASIS_MODEL_SETTINGS
        returning the contents as a python dicself.t (none if not found)
    """
    settings_data = None
    settings_fp = settings.get('worker', 'MODEL_SETTINGS_FILE', fallback=None)
    try:
        if os.path.isfile(settings_fp):
            with open(settings_fp) as f:
                settings_data = json.load(f)
    except Exception as e:
        logging.error("Failed to load Model settings: {}".format(e))

    return settings_data


def config_add_model_settings(config, settings):
    """ Point oasislmf at the worker's model settings file ('MODEL_SETTINGS_FILE')
        when the model's 'oasislmf.json' doesn't set 'model_settings_json' itself.

        Without it, oasislmf runs without the model's settings (e.g. 'model_default_samples'),
        even though the worker registered them with the API.
    """
    if config.get('model_settings_json'):
        return config
    settings_fp = settings.get('worker', 'MODEL_SETTINGS_FILE', fallback=None)
    if settings_fp and os.path.isfile(settings_fp):
        return {**config, 'model_settings_json': settings_fp}
    return config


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
