"""Local files and directories: temporary dirs, run data extraction, input files."""
import os
import shutil
import tempfile

import filelock
import requests
from pathlib2 import Path

from ...common.data import ORIGINAL_FILENAME, STORED_FILENAME
from ...common.filestore.filestore import get_filestore
from ...conf.iniconf import settings


class TemporaryDir(object):
    """Context manager for mkdtemp() with option to persist"""

    def __init__(self, persist=False, basedir=None):
        self.persist = persist
        self.basedir = basedir

        if basedir:
            os.makedirs(basedir, exist_ok=True)

    def __enter__(self):
        self.name = tempfile.mkdtemp(dir=self.basedir)
        return self.name

    def __exit__(self, exc_type, exc_value, traceback):
        if not self.persist and os.path.isdir(self.name):
            shutil.rmtree(self.name, ignore_errors=True)


def extract_tar_once(filestore, filestore_ref, dst, storage_subdir=''):
    """Extract filestore_ref into dst, unless a previous extraction already completed.

    Several tasks on one worker share dst, so a file lock lets only one extract it. The archive
    is extracted into ``<dst>.partial`` and renamed to dst only once extraction succeeds, so a
    failed extraction never leaves a partial dst behind. Previously dst was extracted in place
    and its mere existence meant "done", so a run that failed part way (e.g. OasisPlatform#1500)
    left every retry running on an incomplete directory.

    Args:
        filestore: storage with ``extract(reference, target_dir, storage_subdir)``
        filestore_ref (str): reference of the archive in the filestore
        dst (str): directory to extract into
        storage_subdir (str): filestore subdirectory of the archive
    """
    with filelock.FileLock(f'{dst}.lock'):
        if Path(dst).exists():
            return
        partial = f'{dst}.partial'
        shutil.rmtree(partial, ignore_errors=True)
        try:
            filestore.extract(filestore_ref, partial, storage_subdir)
            os.rename(partial, dst)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise


def merge_dirs(src_root, dst_root):
    for root, dirs, files in os.walk(src_root):
        for f in files:
            src = os.path.join(root, f)
            rel_dst = os.path.relpath(src, src_root)
            abs_dst = os.path.join(dst_root, rel_dst)
            Path(abs_dst).parent.mkdir(exist_ok=True, parents=True)
            shutil.copy(os.path.join(root, f), abs_dst)


# written by oasislmf's 'exposure_pre_analysis' step itself (OedExposure.DEFAULT_EXPOSURE_CONFIG_NAME)
PRE_ANALYSIS_EXPOSURE_CONFIG = 'exposure_info.json'


def copy_pre_analysis_extra_files(hook_dir, hook_output, dst_dir):
    """ Copy the files a pre-analysis hook wrote into its 'input_dir', other than the
        exposure files the 'exposure_pre_analysis' step writes itself, into 'dst_dir'.

        In the MDK the hook writes straight into the generated inputs directory, so these
        (e.g. model specific data for the losses or the post-analysis hook) are part of
        the inputs. The worker runs the hook in a temporary directory, so they have to be
        carried over.

        Returns the copied paths, relative to 'hook_dir'.
    """
    hook_dir = Path(hook_dir)
    own_files = {Path(PRE_ANALYSIS_EXPOSURE_CONFIG)}
    for key in ('original', 'modified'):
        for filepath in (hook_output.get(key) or {}).values():
            filepath = Path(filepath)
            if filepath.is_absolute():
                try:
                    filepath = filepath.relative_to(hook_dir)
                except ValueError:  # e.g. the portfolio file, outside the hook's directory
                    continue
            own_files.add(filepath)

    copied = []
    for path in sorted(hook_dir.rglob('*')):
        relative = path.relative_to(hook_dir)
        if path.is_file() and relative not in own_files:
            Path(dst_dir, relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(path), str(Path(dst_dir, relative)))
            copied.append(relative.as_posix())
    return copied


def prepare_complex_model_file_inputs(complex_model_files, run_directory, filestore):
    """Places the specified complex model files in the run_directory.

    The unique upload filenames are converted back to the original upload names, so that the
    names match any input configuration file.

    On Linux, the files are symlinked, whereas on Windows the files are simply copied.

    Args:
        complex_model_files (list of complex_model_data_file): List of dicts giving the files
            to make available.
        run_directory (str): Model inputs directory to place the files in.

    Returns:
        None.

    """
    for cmf in complex_model_files:
        stored_fn = cmf[STORED_FILENAME]
        orig_fn = cmf[ORIGINAL_FILENAME]

        fpath = filestore.get(stored_fn, run_directory)
        shutil.move(fpath, os.path.join(run_directory, orig_fn))


def _remote_storage_configured():
    """ True when the worker's STORAGE_TYPE is a remote object store (S3, Azure, ...), not local / shared-fs """
    return settings.get('worker', 'STORAGE_TYPE', fallback='shared-fs').lower() not in ('local-fs', 'shared-fs')


def copy_or_download(source, destination):
    """
    Gets files needed into the storage they need to be in.

    The server hands back one of:
      - an HTTP(S) URL (remote storage without a shared bucket / container, e.g. an
        S3 presigned URL or Azure SAS URL), fetched with a plain GET;
      - a filesystem path (local / shared-fs storage), copied directly;
      - an object key (remote storage with a shared bucket / container), fetched
        through the worker's filestore with the worker's own credentials.
    """
    if not source:
        return
    if not source.startswith("http"):
        if _remote_storage_configured() and not os.path.isfile(source):
            get_filestore(settings).get(source, destination, required=True)
        else:
            # Local / shared-fs storage: a missing path (e.g. unmounted shared FS)
            # fails here with FileNotFoundError rather than in the filestore
            shutil.copy2(source, destination)
        return
    with requests.get(source, stream=True) as response:
        response.raise_for_status()
        with open(destination, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)


def get_lookup_success_file(directory):
    """Returns the path of the gul summary map stored as the analysis `lookup_success_file`,
    written as parquet by newer versions of oasislmf and as csv by older ones

    Args:
        directory: generated oasis files directory

    Returns:
        (path) path of the summary map, None if not found
    """
    for filename in ['gul_summary_map.parquet', 'gul_summary_map.csv']:
        filepath = os.path.join(directory, filename)
        if os.path.isfile(filepath):
            return filepath
    return None


def get_destination_file(filename, destination_dir, destination_title):
    """Returns desired location for file to go into as csv, parquet, tar.gz, tar.zst
    (does not move the file itself!)

    Args:
        filename: name of file existing
        destination_dir: dir to send file to
        destination_title: name to store as

    Raises:
        ValueError: file is not csv or parquet

    Returns:
        (path) path for file

    """
    _, ext = os.path.splitext(filename)
    if ext.startswith('.csv'):  # Some can be stored like '.csv_abc4def'
        return os.path.join(destination_dir, destination_title + ".csv")
    if ext.startswith('.parquet'):
        return os.path.join(destination_dir, destination_title + ".parquet")
    if ext.startswith('.gz'):
        return os.path.join(destination_dir, destination_title + '.tar.gz')
    if ext.startswith('.zst'):
        return os.path.join(destination_dir, destination_title + '.tar.zst')
    raise ValueError(f"File must be either Parquet, CSV, tar.gz, tar.zst: {filename, ext}")


def get_all_exposure_files(loc_filepath, acc_filepath, ri_filepath, rl_filepath, conv_filepath, directory):
    """Gets all files required and puts them in directory

    Args:
        loc_filepath: filepath to find location file at
        acc_filepath: filepath to find accounts file at
        ri_filepath: filepath to find reinsurance info file at
        rl_filepath: filepath to find reinsurance loss file at
        conv_filepath: filepath to find currency_converion.json at
        directory: place all files moved to

    Returns:
        (file, file, file, file, file): files in order of arguments
    """
    loc_temp = acc_temp = ri_temp = rl_temp = conv_temp = None
    if loc_filepath:
        loc_temp = get_destination_file(loc_filepath, directory, "location")
        copy_or_download(loc_filepath, loc_temp)
    if acc_filepath:
        acc_temp = get_destination_file(acc_filepath, directory, "account")
        copy_or_download(acc_filepath, acc_temp)
    if ri_filepath:
        ri_temp = get_destination_file(ri_filepath, directory, "ri_info")
        copy_or_download(ri_filepath, ri_temp)
    if rl_filepath:
        rl_temp = get_destination_file(rl_filepath, directory, "ri_scope")
        copy_or_download(rl_filepath, rl_temp)
    if conv_filepath:
        conv_temp = os.path.join(directory, "currency_conversion.json")
        copy_or_download(conv_filepath, conv_temp)
    return (loc_temp, acc_temp, ri_temp, rl_temp, conv_temp)
