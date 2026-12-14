import logging
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory, NamedTemporaryFile
from unittest import TestCase
from unittest.mock import patch, MagicMock

from src.model_execution_worker.utils import LoggingTaskContext, copy_or_download, extract_tar_once, get_lookup_success_file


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


class CopyOrDownload(TestCase):
    def test_no_source___nothing_done(self):
        with patch('src.model_execution_worker.utils.files.get_filestore') as get_filestore, \
                patch('src.model_execution_worker.utils.files.requests.get') as get:
            copy_or_download(None, '/unused')
        get_filestore.assert_not_called()
        get.assert_not_called()

    def test_local_path___file_copied(self):
        with TemporaryDirectory() as d:
            src = os.path.join(d, 'src.csv')
            dst = os.path.join(d, 'dst.csv')
            with open(src, 'w') as f:
                f.write('a,b\n1,2\n')
            with patch('src.model_execution_worker.utils.files.get_filestore') as get_filestore:
                copy_or_download(src, dst)
            get_filestore.assert_not_called()
            with open(dst) as f:
                self.assertEqual(f.read(), 'a,b\n1,2\n')

    def test_local_storage_missing_path___file_not_found_raised(self):
        with TemporaryDirectory() as d:
            with patch('src.model_execution_worker.utils.files._remote_storage_configured', return_value=False), \
                    patch('src.model_execution_worker.utils.files.get_filestore') as get_filestore:
                with self.assertRaises(FileNotFoundError):
                    copy_or_download(os.path.join(d, 'missing.csv'), os.path.join(d, 'dst.csv'))
            get_filestore.assert_not_called()

    def test_object_key___fetched_through_filestore(self):
        filestore = MagicMock()
        with patch('src.model_execution_worker.utils.files._remote_storage_configured', return_value=True), \
                patch('src.model_execution_worker.utils.files.get_filestore', return_value=filestore), \
                patch('src.model_execution_worker.utils.files.requests.get') as get:
            copy_or_download('oasis/files/abc123.csv', '/tmp/run/location.csv')
        filestore.get.assert_called_once_with('oasis/files/abc123.csv', '/tmp/run/location.csv', required=True)
        get.assert_not_called()

    def test_url___fetched_over_http(self):
        response = MagicMock()
        response.iter_content.return_value = [b'a,b\n', b'1,2\n']
        response.__enter__.return_value = response
        with TemporaryDirectory() as d:
            dst = os.path.join(d, 'dst.csv')
            with patch('src.model_execution_worker.utils.files.get_filestore') as get_filestore, \
                    patch('src.model_execution_worker.utils.files.requests.get', return_value=response) as get:
                copy_or_download('https://bucket.s3.amazonaws.com/abc123.csv?X-Amz-Signature=x', dst)
            get.assert_called_once()
            get_filestore.assert_not_called()
            response.raise_for_status.assert_called_once()
            with open(dst, 'rb') as f:
                self.assertEqual(f.read(), b'a,b\n1,2\n')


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
