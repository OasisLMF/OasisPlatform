import json
import logging
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory, NamedTemporaryFile
from unittest import TestCase

import configparser

from src.model_execution_worker.utils import (
    LoggingTaskContext,
    config_add_model_settings,
    extract_tar_once,
    get_lookup_success_file,
    get_model_settings,
    get_model_settings_path,
)


def _free_log_path():
    """ Returns a filesystem path that does not exist yet, but is safe to write to. """
    with NamedTemporaryFile(delete=False) as f:
        path = f.name
    os.remove(path)
    return path


class LoggingTaskContextTests(TestCase):
    def setUp(self):
        self.log_path = _free_log_path()

    def tearDown(self):
        if os.path.isfile(self.log_path):
            os.remove(self.log_path)

    def test_clean_exit___log_file_is_deleted(self):
        logger = logging.getLogger('test-logging-task-context-clean-exit')

        with LoggingTaskContext(logger, log_filename=self.log_path, level='INFO'):
            logger.info('some task output')

        self.assertFalse(os.path.isfile(self.log_path))

    def test_exception_during_task___log_file_is_preserved_with_its_content(self):
        logger = logging.getLogger('test-logging-task-context-exception')

        with self.assertRaises(ValueError):
            with LoggingTaskContext(logger, log_filename=self.log_path, level='INFO'):
                logger.info('KERNEL_STDERR:\nboom')
                logger.info('STDOUT:\nfailure output')
                raise ValueError('task failed')

        # The log file (including any KERNEL_STDERR/STDOUT output logged before the
        # failure) must survive so a 'task_failure' handler can still upload it.
        self.assertTrue(os.path.isfile(self.log_path))
        with open(self.log_path) as f:
            content = f.read()
        self.assertIn('KERNEL_STDERR', content)
        self.assertIn('STDOUT', content)

    def test_log_lines_are_timestamped_whatever_the_level(self):
        """ #1460: task logs (uploaded as input_generation_traceback, run_traceback_file
            and the sub-task logs) carry a timestamp and level on every line, not only in debug mode.
        """
        for level in ('INFO', 'DEBUG'):
            with self.subTest(level=level):
                logger = logging.getLogger(f'test-logging-task-context-timestamp-{level}')
                with LoggingTaskContext(logger, log_filename=self.log_path, level=level, delete_on_exit=False):
                    logger.info('some task output')
                with open(self.log_path) as f:
                    line = f.read().strip()
                self.assertRegex(line, r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - INFO - some task output$')

    def test_delete_on_exit_false___log_file_is_preserved_even_on_clean_exit(self):
        logger = logging.getLogger('test-logging-task-context-no-delete')

        with LoggingTaskContext(logger, log_filename=self.log_path, level='INFO', delete_on_exit=False):
            logger.info('some task output')

        self.assertTrue(os.path.isfile(self.log_path))

    def test_handler_and_filter_are_always_removed_regardless_of_outcome(self):
        logger = logging.getLogger('test-logging-task-context-cleanup')
        initial_handlers = list(logger.handlers)
        initial_filters = list(logger.filters)

        with self.assertRaises(ValueError):
            with LoggingTaskContext(logger, log_filename=self.log_path, level='DEBUG'):
                raise ValueError('task failed')

        self.assertEqual(logger.handlers, initial_handlers)
        self.assertEqual(logger.filters, initial_filters)

    def test_retried_task_reusing_same_log_filename___does_not_duplicate_previous_attempts_output(self):
        """ Regression test: a celery 'autoretry_for' retry re-enters
            'LoggingTaskContext' with the same 'log_filename' (it's derived from
            run_data_uuid + slug, both constant across retries). The failed first
            attempt's file is deliberately left on disk for 'task_failure' to
            upload - the second attempt must not append onto it.
        """
        logger = logging.getLogger('test-logging-task-context-retry')

        with self.assertRaises(ValueError):
            with LoggingTaskContext(logger, log_filename=self.log_path, level='INFO'):
                logger.info('attempt 1 output')
                raise ValueError('attempt 1 failed')

        self.assertTrue(os.path.isfile(self.log_path))

        with self.assertRaises(ValueError):
            with LoggingTaskContext(logger, log_filename=self.log_path, level='INFO'):
                logger.info('attempt 2 output')
                raise ValueError('attempt 2 failed')

        with open(self.log_path) as f:
            content = f.read()
        self.assertNotIn('attempt 1 output', content)
        self.assertIn('attempt 2 output', content)


class LoggingTaskContextThreadIsolation(TestCase):
    def test_concurrent_tasks_do_not_leak_into_each_others_log_file(self):
        with TemporaryDirectory() as tmp_dir:
            log_a = os.path.join(tmp_dir, 'chunk-a.log')
            log_b = os.path.join(tmp_dir, 'chunk-b.log')

            a_holding_context = threading.Event()
            b_done = threading.Event()

            def run_a():
                with LoggingTaskContext(logging.getLogger(), log_filename=log_a, level='INFO', delete_on_exit=False):
                    logging.info('chunk-a-start')
                    a_holding_context.set()
                    b_done.wait(timeout=5)
                    logging.info('chunk-a-end')

            def run_b():
                a_holding_context.wait(timeout=5)
                with LoggingTaskContext(logging.getLogger(), log_filename=log_b, level='INFO', delete_on_exit=False):
                    logging.info('chunk-b-start')
                    logging.info('chunk-b-end')
                b_done.set()

            t_a = threading.Thread(target=run_a)
            t_b = threading.Thread(target=run_b)
            t_a.start()
            t_b.start()
            t_a.join(timeout=5)
            t_b.join(timeout=5)

            with open(log_a) as f:
                content_a = f.read()
            with open(log_b) as f:
                content_b = f.read()

            self.assertIn('chunk-a-start', content_a)
            self.assertIn('chunk-a-end', content_a)
            self.assertNotIn('chunk-b-start', content_a)
            self.assertNotIn('chunk-b-end', content_a)

            self.assertIn('chunk-b-start', content_b)
            self.assertIn('chunk-b-end', content_b)
            self.assertNotIn('chunk-a-start', content_b)
            self.assertNotIn('chunk-a-end', content_b)


class LoggingTaskContextLevelIsolation(TestCase):
    def test_one_tasks_exit_does_not_drop_a_still_running_siblings_level(self):
        """ Regression test: A exiting used to reset the root logger's level to its
            own pre-entry baseline, dropping B's DEBUG logging while B was still running.
        """
        root_logger = logging.getLogger()
        original_level = root_logger.level
        root_logger.setLevel(logging.WARNING)
        try:
            with TemporaryDirectory() as tmp_dir:
                log_b = os.path.join(tmp_dir, 'chunk-b.log')

                a_entered = threading.Event()
                b_entered = threading.Event()
                a_exited = threading.Event()

                def run_a():
                    with LoggingTaskContext(root_logger, log_filename=os.path.join(tmp_dir, 'chunk-a.log'),
                                            level='DEBUG', delete_on_exit=False):
                        a_entered.set()
                        b_entered.wait(timeout=5)
                        # A exits first, while B is still running (crossing overlap, not nested)
                    a_exited.set()

                def run_b():
                    a_entered.wait(timeout=5)
                    with LoggingTaskContext(root_logger, log_filename=log_b, level='DEBUG', delete_on_exit=False):
                        b_entered.set()
                        a_exited.wait(timeout=5)
                        logging.debug('b-debug-after-a-exits')

                t_a = threading.Thread(target=run_a)
                t_b = threading.Thread(target=run_b)
                t_a.start()
                t_b.start()
                t_a.join(timeout=5)
                t_b.join(timeout=5)

                with open(log_b) as f:
                    content_b = f.read()

                self.assertIn('b-debug-after-a-exits', content_b)
                self.assertEqual(root_logger.level, logging.WARNING)
        finally:
            root_logger.setLevel(original_level)


class GetLookupSuccessFile(TestCase):
    def test_no_summary_map___none_returned(self):
        with TemporaryDirectory() as d:
            self.assertIsNone(get_lookup_success_file(d))

    def test_csv_only___csv_returned(self):
        with TemporaryDirectory() as d:
            open(os.path.join(d, 'gul_summary_map.csv'), 'w').close()
            self.assertEqual(get_lookup_success_file(d), os.path.join(d, 'gul_summary_map.csv'))

    def test_parquet_and_csv___parquet_returned(self):
        with TemporaryDirectory() as d:
            open(os.path.join(d, 'gul_summary_map.csv'), 'w').close()
            open(os.path.join(d, 'gul_summary_map.parquet'), 'w').close()
            self.assertEqual(get_lookup_success_file(d), os.path.join(d, 'gul_summary_map.parquet'))


class FakeFilestore:
    """Writes some files into target_dir, then optionally fails part way."""

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def extract(self, reference, target_dir, storage_subdir=''):
        self.calls += 1
        Path(target_dir, 'static').mkdir(parents=True)
        Path(target_dir, 'static', 'first.bin').write_text(reference)
        if self.fail:
            raise RuntimeError('extraction failed part way')
        Path(target_dir, 'static', 'footprint.bin').write_text(reference)


class ExtractTarOnce(TestCase):
    def test_extracts_into_dst(self):
        with TemporaryDirectory() as d:
            dst = os.path.join(d, 'run-data')
            extract_tar_once(FakeFilestore(), 'ref', dst)
            self.assertEqual(sorted(p.name for p in Path(dst, 'static').iterdir()), ['first.bin', 'footprint.bin'])
            self.assertFalse(Path(f'{dst}.partial').exists())

    def test_failed_extraction_leaves_no_dst_and_retry_extracts_again(self):
        with TemporaryDirectory() as d:
            dst = os.path.join(d, 'run-data')
            with self.assertRaises(RuntimeError):
                extract_tar_once(FakeFilestore(fail=True), 'ref', dst)
            self.assertFalse(Path(dst).exists())
            self.assertFalse(Path(f'{dst}.partial').exists())

            retry = FakeFilestore()
            extract_tar_once(retry, 'ref', dst)
            self.assertEqual(retry.calls, 1)
            self.assertTrue(Path(dst, 'static', 'footprint.bin').exists())

    def test_completed_extraction_is_not_repeated(self):
        with TemporaryDirectory() as d:
            dst = os.path.join(d, 'run-data')
            first, second = FakeFilestore(), FakeFilestore()
            extract_tar_once(first, 'ref', dst)
            extract_tar_once(second, 'ref', dst)
            self.assertEqual((first.calls, second.calls), (1, 0))

    def test_leftover_partial_from_a_killed_worker_is_replaced(self):
        with TemporaryDirectory() as d:
            dst = os.path.join(d, 'run-data')
            Path(f'{dst}.partial', 'static').mkdir(parents=True)
            Path(f'{dst}.partial', 'static', 'stale.bin').write_text('stale')
            extract_tar_once(FakeFilestore(), 'ref', dst)
            self.assertFalse(Path(dst, 'static', 'stale.bin').exists())
            self.assertTrue(Path(dst, 'static', 'footprint.bin').exists())


# Valid model settings, told apart by 'model_default_samples'
CONFIG_SETTINGS = {'model_settings': {}, 'lookup_settings': {}, 'model_default_samples': 1}
WORKER_SETTINGS = {'model_settings': {}, 'lookup_settings': {}, 'model_default_samples': 2}
INVALID_SETTINGS = {'model_settings': {}, 'lookup_settings': {}, 'not_a_model_setting': True}


class _ModelSettingsTestCase(TestCase):
    """ Model dir with 'oasislmf.json' and two settings files:
        - meta-data/model_settings.json  (referenced from oasislmf.json)
        - worker_settings.json            (the worker's MODEL_SETTINGS_FILE)
    """

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.model_dir = self.tmp.name
        self.config_path = os.path.join(self.model_dir, 'oasislmf.json')
        self.config_settings_file = os.path.join(self.model_dir, 'meta-data', 'model_settings.json')
        Path(self.config_settings_file).parent.mkdir()
        Path(self.config_settings_file).write_text(json.dumps(CONFIG_SETTINGS))
        self.worker_settings_file = os.path.join(self.model_dir, 'worker_settings.json')
        Path(self.worker_settings_file).write_text(json.dumps(WORKER_SETTINGS))

    def tearDown(self):
        self.tmp.cleanup()

    def _settings(self, model_settings_file=None, oasislmf_config=None):
        settings = configparser.ConfigParser()
        settings.add_section('worker')
        settings.set('worker', 'model_data_directory', self.model_dir)
        if model_settings_file is not None:
            settings.set('worker', 'MODEL_SETTINGS_FILE', model_settings_file)
        if oasislmf_config is not None:
            settings.set('worker', 'oasislmf_config', oasislmf_config)
        return settings

    def _write_config(self, config):
        Path(self.config_path).write_text(json.dumps(config))


class GetModelSettingsPath(_ModelSettingsTestCase):
    def test_relative_config_path___resolved_against_config_dir(self):
        config = {'model_settings_json': 'meta-data/model_settings.json'}

        result = get_model_settings_path(self._settings(self.worker_settings_file), config, self.config_path)

        self.assertEqual(result, self.config_settings_file)

    def test_absolute_config_path___used_as_is(self):
        config = {'model_settings_json': self.config_settings_file}

        result = get_model_settings_path(self._settings(self.worker_settings_file), config, '/somewhere/else/oasislmf.json')

        self.assertEqual(result, self.config_settings_file)

    def test_config_path_set_but_missing___still_returned_over_worker_file(self):
        config = {'model_settings_json': 'missing.json'}

        result = get_model_settings_path(self._settings(self.worker_settings_file), config, self.config_path)

        self.assertEqual(result, os.path.join(self.model_dir, 'missing.json'))

    def test_not_in_config___worker_file_used(self):
        result = get_model_settings_path(self._settings(self.worker_settings_file), {}, self.config_path)

        self.assertEqual(result, self.worker_settings_file)

    def test_not_in_config_and_worker_file_missing___none(self):
        missing = os.path.join(self.model_dir, 'missing.json')

        self.assertIsNone(get_model_settings_path(self._settings(missing), {}, self.config_path))

    def test_not_in_config_and_worker_file_not_set___none(self):
        self.assertIsNone(get_model_settings_path(self._settings(), None, self.config_path))

    def test_not_in_config_and_worker_file_invalid___none_and_warning(self):
        Path(self.worker_settings_file).write_text(json.dumps(INVALID_SETTINGS))

        with self.assertLogs(level='WARNING') as logs:
            result = get_model_settings_path(self._settings(self.worker_settings_file), {}, self.config_path)

        self.assertIsNone(result)
        self.assertIn(self.worker_settings_file, '\n'.join(logs.output))
        self.assertIn('failed validation', '\n'.join(logs.output))

    def test_config_file_invalid___still_returned(self):
        Path(self.config_settings_file).write_text(json.dumps(INVALID_SETTINGS))
        config = {'model_settings_json': 'meta-data/model_settings.json'}

        result = get_model_settings_path(self._settings(self.worker_settings_file), config, self.config_path)

        self.assertEqual(result, self.config_settings_file)


class ConfigAddModelSettings(_ModelSettingsTestCase):
    def test_not_in_config___worker_settings_file_is_added(self):
        config = {'model_data_dir': 'model_data'}

        result = config_add_model_settings(config, self._settings(self.worker_settings_file), self.config_path)

        self.assertEqual(result, {'model_data_dir': 'model_data', 'model_settings_json': self.worker_settings_file})
        self.assertNotIn('model_settings_json', config)

    def test_set_in_config___config_value_is_resolved_and_kept(self):
        config = {'model_settings_json': 'meta-data/model_settings.json'}

        result = config_add_model_settings(config, self._settings(self.worker_settings_file), self.config_path)

        self.assertEqual(result, {'model_settings_json': self.config_settings_file})

    def test_worker_settings_file_missing___config_is_unchanged(self):
        config = {'model_data_dir': 'model_data'}
        missing = os.path.join(self.model_dir, 'missing.json')

        self.assertEqual(config_add_model_settings(config, self._settings(missing), self.config_path), config)

    def test_worker_settings_file_not_set___config_is_unchanged(self):
        config = {'model_data_dir': 'model_data'}

        self.assertEqual(config_add_model_settings(config, self._settings(), self.config_path), config)

    def test_worker_settings_file_invalid___config_is_unchanged(self):
        Path(self.worker_settings_file).write_text(json.dumps(INVALID_SETTINGS))
        config = {'model_data_dir': 'model_data'}

        with self.assertLogs(level='WARNING'):
            result = config_add_model_settings(config, self._settings(self.worker_settings_file), self.config_path)

        self.assertEqual(result, config)


class GetModelSettings(_ModelSettingsTestCase):
    def test_config_sets_model_settings_json___registers_that_file(self):
        self._write_config({'model_settings_json': 'meta-data/model_settings.json'})

        result = get_model_settings(self._settings(self.worker_settings_file))

        self.assertEqual(result, CONFIG_SETTINGS)

    def test_oasislmf_config_setting___registers_that_configs_file(self):
        self._write_config({'model_data_dir': 'model_data'})
        deploy_config = os.path.join(self.model_dir, 'meta-data', 'oasislmf_deploy.json')
        Path(deploy_config).write_text(json.dumps({'model_settings_json': 'model_settings.json'}))

        result = get_model_settings(self._settings(self.worker_settings_file, oasislmf_config=deploy_config))

        self.assertEqual(result, CONFIG_SETTINGS)

    def test_model_id_prefixed_config___ignored(self):
        self._write_config({'model_data_dir': 'model_data'})
        Path(self.model_dir, 'PiWind-oasislmf.json').write_text(json.dumps({'model_settings_json': 'meta-data/model_settings.json'}))

        self.assertEqual(get_model_settings(self._settings(self.worker_settings_file)), WORKER_SETTINGS)

    def test_config_without_model_settings_json___registers_worker_file(self):
        self._write_config({'model_data_dir': 'model_data'})

        result = get_model_settings(self._settings(self.worker_settings_file))

        self.assertEqual(result, WORKER_SETTINGS)

    def test_no_config_file___registers_worker_file(self):
        self.assertEqual(get_model_settings(self._settings(self.worker_settings_file)), WORKER_SETTINGS)

    def test_invalid_config_file___registers_worker_file(self):
        Path(self.config_path).write_text('{not json')

        self.assertEqual(get_model_settings(self._settings(self.worker_settings_file)), WORKER_SETTINGS)

    def test_worker_file_invalid___nothing_registered(self):
        self._write_config({'model_data_dir': 'model_data'})
        Path(self.worker_settings_file).write_text(json.dumps(INVALID_SETTINGS))

        with self.assertLogs(level='WARNING'):
            self.assertIsNone(get_model_settings(self._settings(self.worker_settings_file)))

    def test_config_file_invalid___still_registered(self):
        self._write_config({'model_settings_json': 'meta-data/model_settings.json'})
        Path(self.config_settings_file).write_text(json.dumps(INVALID_SETTINGS))

        self.assertEqual(get_model_settings(self._settings(self.worker_settings_file)), INVALID_SETTINGS)

    def test_config_points_at_missing_file___none(self):
        self._write_config({'model_settings_json': 'missing.json'})

        self.assertIsNone(get_model_settings(self._settings(self.worker_settings_file)))

    def test_registered_and_run_settings_match(self):
        self._write_config({'model_settings_json': 'meta-data/model_settings.json'})
        settings = self._settings(self.worker_settings_file)

        run_config = config_add_model_settings(json.loads(Path(self.config_path).read_text()), settings, self.config_path)

        self.assertEqual(json.loads(Path(run_config['model_settings_json']).read_text()), get_model_settings(settings))
