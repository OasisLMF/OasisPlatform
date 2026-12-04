import os
import shutil
from unittest import TestCase

import pandas as pd
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
from backports.tempfile import TemporaryDirectory
from mock import ANY, patch
from oasislmf.computation.generate.files import GenerateFiles
from pathlib2 import Path

from oasis_data_manager.filestore.backends.local import LocalStorage

from src.model_execution_worker.utils import (
    copy_pre_analysis_extra_files,
    load_subject_at_risk_chunk,
    load_subject_at_risk_data,
    store_subject_at_risk_chunks,
    merge_dataframes,
    split_subject_at_risk_data,
    take_first,
    get_keys_format,
)
from src.model_execution_worker.utils.merge import _csv_lines_mergeable, _merge_csv_streaming, _merge_parquet_streaming
from src.model_execution_worker.distributed_tasks import (
    merge_chunk_log_storage,
    handle_task_failure,
    generate_losses_chunk,
    generate_losses_output,
    prepare_losses_generation_directory,
    write_input_files,
    pre_analysis_hook,
)


def write_csv(path, rows):
    """rows: list of dicts with the same keys, written as a tiny CSV chunk file."""
    pl.DataFrame(rows).write_csv(str(path))


def write_parquet(path, rows):
    pl.DataFrame(rows).write_parquet(str(path))


def write_zero_row_parquet(path, columns):
    """Zero-row chunk as oasislmf writes it: every column has the arrow null type."""
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(columns=columns)), str(path))


class MergeCsvStreaming(TestCase):
    def test_disjoint_chunks_are_concatenated(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.csv')
            chunk_b = Path(tmp_dir, 'b.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            write_csv(chunk_a, [{'id': 1, 'value': 'x'}, {'id': 2, 'value': 'y'}])
            write_csv(chunk_b, [{'id': 3, 'value': 'z'}])

            _merge_csv_streaming([chunk_a, chunk_b], output_file)

            merged = pl.read_csv(str(output_file)).sort('id')
            self.assertEqual(merged['id'].to_list(), [1, 2, 3])

    def test_duplicate_rows_across_chunks_are_deduped(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.csv')
            chunk_b = Path(tmp_dir, 'b.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            write_csv(chunk_a, [{'id': 1, 'value': 'x'}])
            write_csv(chunk_b, [{'id': 1, 'value': 'x'}, {'id': 2, 'value': 'y'}])

            _merge_csv_streaming([chunk_a, chunk_b], output_file)

            merged = pl.read_csv(str(output_file))
            self.assertEqual(len(merged), 2)

    def test_differing_columns_are_diagonally_concatenated(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.csv')
            chunk_b = Path(tmp_dir, 'b.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            write_csv(chunk_a, [{'id': 1, 'value': 'x'}])
            write_csv(chunk_b, [{'id': 2, 'extra': 'only-in-b'}])

            _merge_csv_streaming([chunk_a, chunk_b], output_file)

            merged = pl.read_csv(str(output_file)).sort('id')
            self.assertEqual(set(merged.columns), {'id', 'value', 'extra'})
            self.assertIsNone(merged.filter(pl.col('id') == 1)['extra'][0])
            self.assertIsNone(merged.filter(pl.col('id') == 2)['value'][0])

    def test_empty_chunk_files_are_skipped(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.csv')
            empty_chunk = Path(tmp_dir, 'empty.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            write_csv(chunk_a, [{'id': 1, 'value': 'x'}])
            empty_chunk.touch()

            _merge_csv_streaming([chunk_a, empty_chunk], output_file)

            merged = pl.read_csv(str(output_file))
            self.assertEqual(merged['id'].to_list(), [1])

    def test_header_only_chunk_merges_with_typed_chunk_in_either_order(self):
        for header_first in (True, False):
            with self.subTest(header_first=header_first), TemporaryDirectory() as tmp_dir:
                header_only = Path(tmp_dir, 'header.csv')
                chunk_a = Path(tmp_dir, 'a.csv')
                output_file = Path(tmp_dir, 'merged.csv')
                header_only.write_text('id,value\n')
                write_csv(chunk_a, [{'id': 1, 'value': 'x'}])
                chunks = [header_only, chunk_a] if header_first else [chunk_a, header_only]

                _merge_csv_streaming(chunks, output_file)

                merged = pl.read_csv(str(output_file))
                self.assertEqual(merged['id'].to_list(), [1])
                self.assertEqual(merged['value'].to_list(), ['x'])

    def assert_merges_on_both_paths(self, chunk_texts, expected):
        """Merge chunk_texts via the line path and the column path; each must output `expected`."""
        for lines_path in (True, False):
            with self.subTest(lines_path=lines_path), TemporaryDirectory() as tmp_dir, \
                    patch('src.model_execution_worker.utils.merge._csv_lines_mergeable', return_value=lines_path):
                chunks = []
                for i, text in enumerate(chunk_texts):
                    chunks.append(Path(tmp_dir, f'{i}.csv'))
                    chunks[-1].write_text(text)
                output_file = Path(tmp_dir, 'merged.csv')

                _merge_csv_streaming(chunks, output_file)

                self.assertEqual(output_file.read_text(), expected)

    def test_int_and_float_chunks___values_are_not_rewritten(self):
        self.assert_merges_on_both_paths(['id,value\n1,1\n', 'id,value\n2,1.5\n'], 'id,value\n1,1\n2,1.5\n')

    def test_non_numeric_value_past_inference_window___merges(self):
        chunk = 'id,value\n' + ''.join(f'{i},{i}\n' for i in range(150)) + '150,abc\n'
        self.assert_merges_on_both_paths([chunk], chunk)

    def test_duplicate_rows___first_kept_in_order(self):
        self.assert_merges_on_both_paths(
            ['id,value\n1,x\n2,y\n', 'id,value\n2,y\n3,z\n', 'id,value\n'], 'id,value\n1,x\n2,y\n3,z\n')

    def test_quoted_fields___passed_through_unchanged(self):
        self.assert_merges_on_both_paths(
            ['id,value\n1,"x, y"\n2,"say ""hi"""\n', 'id,value\n1,"x, y"\n3,z\n'],
            'id,value\n1,"x, y"\n2,"say ""hi"""\n3,z\n')

    def test_quoted_field_spanning_lines___merged_as_one_row(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.csv')
            chunk_b = Path(tmp_dir, 'b.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            chunk_a.write_text('id,value\n1,"a\nb"\n')
            chunk_b.write_text('id,value\n1,"a\nb"\n2,b\n')

            _merge_csv_streaming([chunk_a, chunk_b], output_file)

            self.assertEqual(output_file.read_text(), 'id,value\n1,"a\nb"\n2,b\n')

    def test_same_row_quoted_and_unquoted___deduplicated(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.csv')
            chunk_b = Path(tmp_dir, 'b.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            chunk_a.write_text('id,value\n1,x\n')
            chunk_b.write_text('id,value\n1,"x"\n2,y\n')

            _merge_csv_streaming([chunk_a, chunk_b], output_file)

            self.assertEqual(output_file.read_text(), 'id,value\n1,x\n2,y\n')

    def test_stray_quotes_around_multi_line_field___raises(self):
        # Every line has an even number of quotes, so only a full CSV parse can
        # tell the field spans lines. Merging line by line would silently drop
        # record 2's continuation lines as duplicates of record 1's.
        with TemporaryDirectory() as tmp_dir:
            chunk = Path(tmp_dir, 'chunk.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            chunk.write_text(
                'id,size,note,size2\n'
                '1,5" pipe,"a\nb\nc",7" pipe\n'
                '2,5" pipe,"d\nb\nc",7" pipe\n')

            with self.assertRaises(pl.exceptions.ComputeError):
                _merge_csv_streaming([chunk], output_file)

    def test_all_chunks_empty___no_output_file_is_written(self):
        with TemporaryDirectory() as tmp_dir:
            empty_chunk = Path(tmp_dir, 'empty.csv')
            output_file = Path(tmp_dir, 'merged.csv')
            empty_chunk.touch()

            _merge_csv_streaming([empty_chunk], output_file)

            self.assertFalse(output_file.exists())


class CsvLinesMergeable(TestCase):
    def check(self, chunk_texts):
        with TemporaryDirectory() as tmp_dir:
            chunks = []
            for i, text in enumerate(chunk_texts):
                chunks.append(Path(tmp_dir, f'{i}.csv'))
                chunks[-1].write_text(text)
            return _csv_lines_mergeable([str(c) for c in chunks])

    def test_same_header_unquoted___true(self):
        self.assertTrue(self.check(['id,value\n1,x\n', 'id,value\n', 'id,value\r\n2,y\r\n']))

    def test_different_headers___false(self):
        self.assertFalse(self.check(['id,value\n1,x\n', 'id,extra\n2,y\n']))

    def test_quoted_fields_within_lines___false(self):
        self.assertFalse(self.check(['id,value\n1,x\n', 'id,value\n2,"y, z"\n3,"say ""hi"""\n']))

    def test_quoted_field_spanning_lines___false(self):
        self.assertFalse(self.check(['id,value\n1,x\n', 'id,value\n2,"y\nz"\n']))

    def test_stray_quote_in_unquoted_field___false(self):
        self.assertFalse(self.check(['id,size\n1,5" pipe\n']))

    def test_line_separator_in_data___false(self):
        self.assertFalse(self.check(['id,value\n1,x\x1fy\n']))


class MergeParquetStreaming(TestCase):
    def test_disjoint_chunks_are_concatenated(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.parquet')
            chunk_b = Path(tmp_dir, 'b.parquet')
            output_file = Path(tmp_dir, 'merged.parquet')
            write_parquet(chunk_a, [{'id': 1, 'value': 'x'}, {'id': 2, 'value': 'y'}])
            write_parquet(chunk_b, [{'id': 3, 'value': 'z'}])

            _merge_parquet_streaming([chunk_a, chunk_b], output_file)

            merged = pl.read_parquet(str(output_file)).sort('id')
            self.assertEqual(merged['id'].to_list(), [1, 2, 3])

    def test_duplicate_rows_across_chunks_are_deduped(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.parquet')
            chunk_b = Path(tmp_dir, 'b.parquet')
            output_file = Path(tmp_dir, 'merged.parquet')
            write_parquet(chunk_a, [{'id': 1, 'value': 'x'}])
            write_parquet(chunk_b, [{'id': 1, 'value': 'x'}, {'id': 2, 'value': 'y'}])

            _merge_parquet_streaming([chunk_a, chunk_b], output_file)

            merged = pl.read_parquet(str(output_file))
            self.assertEqual(len(merged), 2)

    def test_zero_row_chunk_first_keeps_typed_schema(self):
        # e.g. lookup-1 had no lookup errors but a later chunk did
        with TemporaryDirectory() as tmp_dir:
            zero_row = Path(tmp_dir, 'a.parquet')
            chunk_b = Path(tmp_dir, 'b.parquet')
            output_file = Path(tmp_dir, 'merged.parquet')
            write_zero_row_parquet(zero_row, ['id', 'value'])
            write_parquet(chunk_b, [{'id': 1, 'value': 'x'}])

            _merge_parquet_streaming([zero_row, chunk_b], output_file)

            merged = pl.read_parquet(str(output_file))
            self.assertEqual(merged['id'].to_list(), [1])
            self.assertEqual(merged.schema, {'id': pl.Int64, 'value': pl.String})

    def test_corrupt_file_is_skipped_and_valid_content_survives(self):
        with TemporaryDirectory() as tmp_dir:
            chunk_a = Path(tmp_dir, 'a.parquet')
            corrupt_chunk = Path(tmp_dir, 'corrupt.parquet')
            output_file = Path(tmp_dir, 'merged.parquet')
            write_parquet(chunk_a, [{'id': 1, 'value': 'x'}])
            corrupt_chunk.write_bytes(b'not a real parquet file')

            _merge_parquet_streaming([chunk_a, corrupt_chunk], output_file)

            merged = pl.read_parquet(str(output_file))
            self.assertEqual(merged['id'].to_list(), [1])

    def test_all_chunks_invalid___no_output_file_is_written(self):
        with TemporaryDirectory() as tmp_dir:
            corrupt_chunk = Path(tmp_dir, 'corrupt.parquet')
            output_file = Path(tmp_dir, 'merged.parquet')
            corrupt_chunk.write_bytes(b'not a real parquet file')

            _merge_parquet_streaming([corrupt_chunk], output_file)

            self.assertFalse(output_file.exists())


class MergeDataframes(TestCase):
    def test_empty_path_list___warns_and_returns_without_dispatching(self):
        with patch('src.model_execution_worker.utils.merge._merge_csv_streaming') as csv_mock, \
                patch('src.model_execution_worker.utils.merge._merge_parquet_streaming') as parquet_mock, \
                patch('src.model_execution_worker.utils.merge.logger') as logger_mock:
            merge_dataframes([], 'output.csv', 'csv')

            csv_mock.assert_not_called()
            parquet_mock.assert_not_called()
            logger_mock.warning.assert_called_once()

    def test_csv_file_type___dispatches_to_csv_streaming(self):
        with patch('src.model_execution_worker.utils.merge._merge_csv_streaming') as csv_mock, \
                patch('src.model_execution_worker.utils.merge._merge_parquet_streaming') as parquet_mock:
            merge_dataframes(['a.csv'], 'output.csv', 'csv')

            csv_mock.assert_called_once_with(['a.csv'], 'output.csv')
            parquet_mock.assert_not_called()

    def test_parquet_file_type___dispatches_to_parquet_streaming(self):
        with patch('src.model_execution_worker.utils.merge._merge_csv_streaming') as csv_mock, \
                patch('src.model_execution_worker.utils.merge._merge_parquet_streaming') as parquet_mock:
            merge_dataframes(['a.parquet'], 'output.parquet', 'parquet')

            parquet_mock.assert_called_once_with(['a.parquet'], 'output.parquet')
            csv_mock.assert_not_called()


class TakeFirst(TestCase):
    def test_first_path_is_copied_to_output___others_are_ignored(self):
        with TemporaryDirectory() as tmp_dir:
            first = Path(tmp_dir, 'first.bin')
            second = Path(tmp_dir, 'second.bin')
            output_file = Path(tmp_dir, 'out.bin')
            first.write_bytes(b'first-content')
            second.write_bytes(b'second-content')

            take_first([first, second], output_file)

            self.assertEqual(output_file.read_bytes(), b'first-content')


class SplitSubjectAtRiskData(TestCase):
    def test_all_subjects_are_covered_once_across_chunks(self):
        sar_df = pd.DataFrame({'loc_id': range(1, 11), 'value': range(10)})

        chunks = [split_subject_at_risk_data(sar_df, 3, idx) for idx in range(3)]

        self.assertEqual(sorted(pd.concat(chunks)['loc_id'].to_list()), list(range(1, 11)))
        for chunk in chunks:
            self.assertEqual(chunk.index.to_list(), list(range(len(chunk))))

    def test_rows_sharing_a_subject_id_stay_in_the_same_chunk(self):
        # e.g. an account only (cyber) portfolio, with several layers per account
        sar_df = pd.DataFrame({'loc_id': [1, 1, 2, 2, 2, 3], 'LayerNumber': [1, 2, 1, 2, 3, 1]})

        chunks = [split_subject_at_risk_data(sar_df, 2, idx) for idx in range(2)]

        self.assertEqual(chunks[0]['loc_id'].to_list(), [1, 1, 2, 2, 2])
        self.assertEqual(chunks[1]['loc_id'].to_list(), [3])

    def test_interleaved_subject_rows___split_by_first_appearance_keeping_row_order(self):
        sar_df = pd.DataFrame({'loc_id': [5, 3, 5, 9, 3, 7, 9], 'row': range(7)})

        chunks = [split_subject_at_risk_data(sar_df, 2, idx) for idx in range(2)]

        # subjects in order of first appearance are [5, 3, 9, 7], split [5, 3] / [9, 7]
        self.assertEqual(chunks[0]['row'].to_list(), [0, 1, 2, 4])
        self.assertEqual(chunks[1]['row'].to_list(), [3, 5, 6])

    def test_more_chunks_than_subjects___extra_chunks_are_empty(self):
        sar_df = pd.DataFrame({'loc_id': [1, 2]})

        chunks = [split_subject_at_risk_data(sar_df, 4, idx) for idx in range(4)]

        self.assertEqual([len(c) for c in chunks], [1, 1, 0, 0])

    def test_unused_categories_are_dropped(self):
        # slicing keeps a categorical column's full category list unless trimmed (#1508)
        sar_df = pd.DataFrame({
            'loc_id': [1, 2, 3, 4],
            'LocNumber': pd.Categorical(['a', 'b', 'c', 'd']),
            'PostalCode': pd.Categorical(['x', None, 'y', 'x']),
        })

        chunks = [split_subject_at_risk_data(sar_df, 2, idx) for idx in range(2)]

        self.assertEqual(chunks[0]['LocNumber'].cat.categories.to_list(), ['a', 'b'])
        self.assertEqual(chunks[1]['LocNumber'].cat.categories.to_list(), ['c', 'd'])
        self.assertEqual(chunks[0]['PostalCode'].cat.categories.to_list(), ['x'])
        self.assertTrue(pd.isna(chunks[0]['PostalCode'][1]))
        self.assertEqual(chunks[1]['PostalCode'].to_list(), ['y', 'x'])


class LoadSubjectAtRiskData(TestCase):
    inputs_dir = os.path.join(os.path.dirname(__file__), 'inputs')

    def test_property_portfolio___location_rows_are_returned(self):
        params = {
            'oed_location_csv': os.path.join(self.inputs_dir, 'location.csv'),
            'oed_accounts_csv': os.path.join(self.inputs_dir, 'accounts.csv'),
        }
        expected_rows = len(pd.read_csv(params['oed_location_csv']))

        sar_df = load_subject_at_risk_data(params)

        self.assertEqual(len(sar_df), expected_rows)
        self.assertIn('loc_id', sar_df.columns)
        self.assertIn('LocNumber', sar_df.columns)


class SubjectAtRiskChunkFiles(TestCase):
    """ 'pre_analysis_hook' splits the exposure once into per-chunk files, so each
        'prepare_keys_file_chunk' loads only its own rows instead of the full portfolio.
    """
    inputs_dir = os.path.join(os.path.dirname(__file__), 'inputs')

    def setUp(self):
        self.params = {
            'oed_location_csv': os.path.join(self.inputs_dir, 'location.csv'),
            'oed_accounts_csv': os.path.join(self.inputs_dir, 'accounts.csv'),
            'storage_subdir': 'analysis-1_files-abc',
        }
        self.full_sar_df = load_subject_at_risk_data(self.params)

    def _store_and_load(self, num_chunks):
        with TemporaryDirectory() as tmp_dir:
            storage = LocalStorage(root_dir=os.path.join(tmp_dir, 'media'), cache_dir=None)
            # created by '_prepare_directories' in the worker
            os.makedirs(os.path.join(tmp_dir, 'media', self.params['storage_subdir']))
            split_dir = os.path.join(tmp_dir, 'split')
            os.makedirs(split_dir)
            self.params['sar_chunks'] = store_subject_at_risk_chunks(self.params, num_chunks, split_dir, filestore=storage)
            with patch('src.model_execution_worker.utils.keys.load_subject_at_risk_data') as full_load, \
                    patch.object(storage, 'get') as storage_get:
                chunks = []
                for idx in range(num_chunks):
                    chunks.append(load_subject_at_risk_chunk(self.params, num_chunks, idx, filestore=storage))
                full_load.assert_not_called()
                # 'get' leaves a copy in the data cache on S3 / Azure
                storage_get.assert_not_called()
            self.assertEqual(os.listdir(split_dir), [])
        return chunks

    def test_stored_chunks_match_splitting_the_full_exposure(self):
        chunks = self._store_and_load(3)

        self.assertEqual(len(self.params['sar_chunks']), 3)
        for idx, chunk in enumerate(chunks):
            pd.testing.assert_frame_equal(chunk, split_subject_at_risk_data(self.full_sar_df, 3, idx))

    def test_more_chunks_than_subjects___extra_chunks_are_empty(self):
        num_chunks = len(self.full_sar_df) + 2

        chunks = self._store_and_load(num_chunks)

        self.assertTrue(chunks[-1].empty)
        self.assertEqual(sum(len(c) for c in chunks), len(self.full_sar_df))

    def test_no_stored_chunks___full_exposure_is_loaded_and_split(self):
        # e.g. an older API that doesn't send 'num_chunks' to 'pre_analysis_hook'
        chunk = load_subject_at_risk_chunk(self.params, 3, 1)

        pd.testing.assert_frame_equal(chunk, split_subject_at_risk_data(self.full_sar_df, 3, 1))

    def test_stored_chunk_count_differs___full_exposure_is_loaded_and_split(self):
        self.params['sar_chunks'] = ['a.parquet', 'b.parquet']

        chunk = load_subject_at_risk_chunk(self.params, 3, 2)

        pd.testing.assert_frame_equal(chunk, split_subject_at_risk_data(self.full_sar_df, 3, 2))

    def test_stored_chunks_only_hold_their_own_categories(self):
        # each chunk file holds only its own rows' string values, not the whole portfolio's (#1508)
        self.assertIsInstance(self.full_sar_df['LocNumber'].dtype, pd.CategoricalDtype)

        chunks = self._store_and_load(3)

        for chunk in chunks:
            for col in chunk.select_dtypes('category').columns:
                self.assertEqual(len(chunk[col].cat.categories), chunk[col].nunique(dropna=True), col)


class MergeChunkLogStorage(TestCase):
    """ Regression tests for 'collect_keys': it used to build its return value from
        only 'params[0]' (the first lookup chunk's result), which silently dropped
        every other chunk's own step log from 'log_storage'. 'merge_chunk_log_storage'
        is the extracted fix - it must combine every chunk's entries.
    """

    def test_each_chunks_own_log_entry_is_kept(self):
        chunk_results = [
            {'log_storage': {'prepare-keys-file-chunk-0': 'loc-0'}},
            {'log_storage': {'prepare-keys-file-chunk-1': 'loc-1'}},
            {'log_storage': {'prepare-keys-file-chunk-2': 'loc-2'}},
        ]

        merged = merge_chunk_log_storage(chunk_results)

        self.assertEqual(merged, {
            'prepare-keys-file-chunk-0': 'loc-0',
            'prepare-keys-file-chunk-1': 'loc-1',
            'prepare-keys-file-chunk-2': 'loc-2',
        })

    def test_shared_earlier_step_entries_are_not_duplicated(self):
        # every chunk also carries forward the log_storage from steps before the
        # chord (e.g. 'pre-analysis-hook'), which is identical across all chunks
        chunk_results = [
            {'log_storage': {'pre-analysis-hook': 'loc-hook', 'prepare-keys-file-chunk-0': 'loc-0'}},
            {'log_storage': {'pre-analysis-hook': 'loc-hook', 'prepare-keys-file-chunk-1': 'loc-1'}},
        ]

        merged = merge_chunk_log_storage(chunk_results)

        self.assertEqual(merged, {
            'pre-analysis-hook': 'loc-hook',
            'prepare-keys-file-chunk-0': 'loc-0',
            'prepare-keys-file-chunk-1': 'loc-1',
        })

    def test_missing_log_storage_key_is_tolerated(self):
        chunk_results = [{'log_storage': {'prepare-keys-file-chunk-0': 'loc-0'}}, {}]

        merged = merge_chunk_log_storage(chunk_results)

        self.assertEqual(merged, {'prepare-keys-file-chunk-0': 'loc-0'})

    def test_no_chunks___returns_empty_dict(self):
        self.assertEqual(merge_chunk_log_storage([]), {})


class HandleTaskFailureSignal(TestCase):
    """ Tests for the worker-side 'task_failure' signal handler that uploads a failed
        task's local log file (which includes any KERNEL_STDERR/STDOUT output logged
        before the failure) to the filestore.
    """

    def _task_args(self, **overrides):
        return {
            'analysis_id': 1,
            'initiator_id': 2,
            'slug': 'generate-losses-chunk-1',
            'run_data_uuid': 'run-uuid',
            **overrides,
        }

    def test_log_file_present___is_uploaded_dispatched_and_removed_locally(self):
        with TemporaryDirectory() as tmp_dir:
            task_args = self._task_args()
            log_path = os.path.join(tmp_dir, f"{task_args['run_data_uuid']}_{task_args['slug']}.log")
            with open(log_path, 'w') as f:
                f.write('KERNEL_STDERR:\nboom\nSTDOUT:\nfailure output\n')

            with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', tmp_dir), \
                    patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                    patch('src.model_execution_worker.distributed_tasks.signature') as signature_mock:
                filestore_mock.put.return_value = 'remote/log-location.txt'

                handle_task_failure(kwargs=task_args, args=[], task_id='task-99')

                filestore_mock.put.assert_any_call(log_path)
                signature_mock.assert_any_call('subtask_error_log')
                signature_mock.return_value.delay.assert_any_call(
                    task_args['analysis_id'],
                    task_args['initiator_id'],
                    task_args['slug'],
                    'task-99',
                    'remote/log-location.txt',
                )

            # local copy is removed once it has been uploaded
            self.assertFalse(os.path.isfile(log_path))

    def test_log_file_missing___no_upload_is_attempted_and_no_error_is_raised(self):
        with TemporaryDirectory() as tmp_dir:
            task_args = self._task_args(slug='some-other-task')

            with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', tmp_dir), \
                    patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                    patch('src.model_execution_worker.distributed_tasks.signature') as signature_mock:
                handle_task_failure(kwargs=task_args, args=[], task_id='task-1')

                filestore_mock.put.assert_not_called()
                dispatched_names = [c.args[0] for c in signature_mock.call_args_list]
                self.assertNotIn('subtask_error_log', dispatched_names)


class GenerateLossesOutputCombineFiles(TestCase):
    """ occurrence.bin is produced during the loss run but is needed later by the combine endpoint.
        It is shipped inside the output tarball (output/combine/occurrence.bin) so the inputs
        tarball never has to be re-uploaded.
    """

    def _run_generate_losses_output(self, run_dir, occurrence_in_run_dir=True, **chunk_params):
        root_dir = Path(run_dir, 'analysis-1_losses-run-uuid')
        oasis_files_dir = Path(root_dir, 'input-data')
        model_run_dir = Path(root_dir, 'run-data')
        oasis_files_dir.mkdir(parents=True)
        Path(model_run_dir, 'input').mkdir(parents=True)
        if occurrence_in_run_dir:
            Path(model_run_dir, 'input', 'occurrence.bin').write_bytes(b'occurrence-data')

        def settings_get(section, option, fallback=None):
            return run_dir if option == 'base_run_dir' else fallback

        params = [{
            'chunk_work_location': 'work-1.tar.gz',
            'chunk_log_location': 'log-1.tar.gz',
            'input_location': 'stored-inputs.tar.gz',
            **chunk_params,
        }]
        with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                patch('oasislmf.manager.OasisManager') as self.manager_mock:
            filestore_mock.put.side_effect = lambda ref, filename=None, **kw: filename or f'{os.path.basename(str(ref))}.tar.gz'
            result = generate_losses_output.run(params, analysis_id=1, run_data_uuid='run-uuid', slug='generate-losses-output')

        return result, filestore_mock, oasis_files_dir, model_run_dir

    def test_occurrence_file_exists___copied_to_output_combine_dir(self):
        with TemporaryDirectory() as run_dir:
            _, filestore_mock, _, model_run_dir = self._run_generate_losses_output(run_dir)

            combine_occ = Path(model_run_dir, 'output', 'combine', 'occurrence.bin')
            self.assertTrue(combine_occ.is_file())
            self.assertEqual(combine_occ.read_bytes(), b'occurrence-data')
            filestore_mock.put.assert_any_call(str(Path(model_run_dir, 'output')), arcname='output', compression=ANY)

    def test_occurrence_file_exists___inputs_are_not_reuploaded(self):
        with TemporaryDirectory() as run_dir:
            result, filestore_mock, oasis_files_dir, _ = self._run_generate_losses_output(run_dir)

            input_puts = [c for c in filestore_mock.put.call_args_list if c.args[0] == str(oasis_files_dir)]
            self.assertEqual(input_puts, [])

    def test_generate_and_run___inputs_are_not_reuploaded(self):
        with TemporaryDirectory() as run_dir:
            result, filestore_mock, oasis_files_dir, _ = self._run_generate_losses_output(
                run_dir, **{'input-location_generate-and-run': 'oasis/worker/worker-inputs.tar.gz'})

            input_puts = [c for c in filestore_mock.put.call_args_list if c.args[0] == str(oasis_files_dir)]
            self.assertEqual(input_puts, [])

    def test_occurrence_file_missing___no_combine_dir_and_no_error(self):
        with TemporaryDirectory() as run_dir:
            result, _, _, model_run_dir = self._run_generate_losses_output(run_dir, occurrence_in_run_dir=False)

            self.assertFalse(Path(model_run_dir, 'output', 'combine').exists())
            self.assertIn('output_location', result)

    def test_outputs_run___analysis_pk_is_passed_for_progress_updates(self):
        with TemporaryDirectory() as run_dir:
            self._run_generate_losses_output(run_dir, input_location='stored-inputs.tar.gz')

            output_kwargs = self.manager_mock.return_value.generate_losses_output.call_args.kwargs
            self.assertEqual(output_kwargs['analysis_pk'], 1)


class WriteInputFiles(TestCase):
    """ The collected keys must reach oasislmf under the parameter names it reads,
        otherwise 'GenerateFiles' silently re-runs the full keys lookup on the
        whole portfolio in a single task.
    """

    def _run_write_input_files(self, run_dir, keys_format=None):
        def extract_keys(archive, target_dir, subdir):
            Path(target_dir).mkdir(parents=True, exist_ok=True)
            keys = pl.DataFrame(schema=['LocID', 'PerilID', 'CoverageTypeID', 'AreaPerilID', 'VulnerabilityID'])
            errors = pl.DataFrame(schema=['LocID', 'PerilID', 'CoverageTypeID', 'Status', 'Message'])
            if keys_format == 'oasis':
                keys.write_csv(str(Path(target_dir, 'keys.csv')))
                errors.write_csv(str(Path(target_dir, 'keys-errors.csv')))
            else:
                keys.write_parquet(str(Path(target_dir, 'keys.parquet')))
                errors.write_parquet(str(Path(target_dir, 'keys-errors.parquet')))

        def settings_get(section, option, fallback=None):
            return run_dir if option == 'base_run_dir' else fallback

        params = {'keys_data': 'keys-data.tar.gz', 'log_storage': {}}
        if keys_format:
            params['keys_format'] = keys_format
        with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                patch('oasislmf.manager.OasisManager') as manager_mock:
            filestore_mock.extract.side_effect = extract_keys
            write_input_files.run(params, analysis_id=1, run_data_uuid='run-uuid', slug='write-input-files')

        manager_mock.return_value.generate_files.assert_called_once()
        return manager_mock.return_value.generate_files.call_args.kwargs

    def test_collected_keys_are_passed_to_generate_files(self):
        with TemporaryDirectory() as run_dir:
            generate_kwargs = self._run_write_input_files(run_dir)

            target_dir = generate_kwargs['target_dir']
            self.assertEqual(generate_kwargs['keys_data_path'], os.path.join(target_dir, 'keys.parquet'))
            self.assertEqual(generate_kwargs['keys_errors_path'], os.path.join(target_dir, 'keys-errors.parquet'))

    def test_oasis_keys_format___csv_keys_are_passed_to_generate_files(self):
        with TemporaryDirectory() as run_dir:
            generate_kwargs = self._run_write_input_files(run_dir, keys_format='oasis')

            target_dir = generate_kwargs['target_dir']
            self.assertEqual(generate_kwargs['keys_data_path'], os.path.join(target_dir, 'keys.csv'))
            self.assertEqual(generate_kwargs['keys_errors_path'], os.path.join(target_dir, 'keys-errors.csv'))

    def test_generate_files_receives_pre_generated_keys___lookup_is_skipped(self):
        # Build the real oasislmf step from the kwargs the worker passes, so a future
        # rename of the keys parameters in oasislmf also fails this test
        with TemporaryDirectory() as run_dir:
            generate_kwargs = self._run_write_input_files(run_dir)
            generate_files = GenerateFiles(**generate_kwargs)

            target_dir = generate_kwargs['target_dir']
            self.assertEqual(generate_files.keys_data_path, os.path.join(target_dir, 'keys.parquet'))
            self.assertEqual(generate_files.keys_errors_path, os.path.join(target_dir, 'keys-errors.parquet'))


class PreAnalysisHookChunks(TestCase):
    """ With a single lookup chunk there is nothing to split, so 'pre_analysis_hook'
        must not store per-chunk exposure files.
    """

    def test_single_chunk___sar_chunks_not_set(self):
        def settings_get(section, option, fallback=None):
            return run_dir if option == 'base_run_dir' else fallback

        with TemporaryDirectory() as run_dir:
            params = {'log_storage': {}}
            with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                    patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                    patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                    patch('src.model_execution_worker.distributed_tasks.filestore'), \
                    patch('src.model_execution_worker.distributed_tasks.store_subject_at_risk_chunks') as store_chunks:
                result = pre_analysis_hook.run(params, analysis_id=1, run_data_uuid='run-uuid', slug='pre-analysis-hook', num_chunks=1)

        store_chunks.assert_not_called()
        self.assertNotIn('sar_chunks', result)


class CopyPreAnalysisExtraFiles(TestCase):
    """ Files a pre-analysis hook writes, other than the step's own exposure files,
        are carried into the generated inputs (#1502).
    """

    def _make_hook_dir(self, hook_dir):
        for name in ['raw_location.parquet', 'location.parquet', 'exposure_info.json',
                     'model_extra.json', os.path.join('sub', 'data.bin')]:
            Path(hook_dir, name).parent.mkdir(parents=True, exist_ok=True)
            Path(hook_dir, name).write_text(name)

    def test_only_files_written_by_the_hook_are_copied(self):
        with TemporaryDirectory() as hook_dir, TemporaryDirectory() as dst_dir:
            self._make_hook_dir(hook_dir)
            hook_output = {'original': {'location': 'raw_location.parquet'},
                           'modified': {'location': 'location.parquet'}}

            copied = copy_pre_analysis_extra_files(hook_dir, hook_output, dst_dir)

            self.assertEqual(copied, ['model_extra.json', 'sub/data.bin'])
            self.assertEqual(Path(dst_dir, 'sub', 'data.bin').read_text(), os.path.join('sub', 'data.bin'))
            self.assertFalse(Path(dst_dir, 'location.parquet').exists())

    def test_absolute_paths_in_hook_output(self):
        with TemporaryDirectory() as hook_dir, TemporaryDirectory() as dst_dir:
            self._make_hook_dir(hook_dir)
            hook_output = {'original': {'location': '/somewhere/else/location.csv'},
                           'modified': {'location': os.path.join(hook_dir, 'location.parquet')}}

            copied = copy_pre_analysis_extra_files(hook_dir, hook_output, dst_dir)

            self.assertEqual(copied, ['model_extra.json', 'raw_location.parquet', 'sub/data.bin'])

    def test_no_extra_files(self):
        with TemporaryDirectory() as hook_dir, TemporaryDirectory() as dst_dir:
            Path(hook_dir, 'location.parquet').write_text('x')

            self.assertEqual(copy_pre_analysis_extra_files(hook_dir, {'modified': {'location': 'location.parquet'}}, dst_dir), [])


HOOK_WRITING_EXTRA_FILES = """
import os
import shutil


class ExposurePreAnalysis:
    def __init__(self, input_dir, **kwargs):
        self.input_dir = input_dir

    def run(self):
        with open(os.path.join(self.input_dir, 'model_extra.json'), 'w') as f:
            f.write('{"from": "pre-analysis"}')
        os.makedirs(os.path.join(self.input_dir, 'hook_data'))
        with open(os.path.join(self.input_dir, 'hook_data', 'factors.csv'), 'w') as f:
            f.write('a,b\\n1,2\\n')
"""


class PreAnalysisHookExtraFiles(TestCase):
    """ #1502: files the pre-analysis hook writes reach the generated inputs, from which
        the loss generation and post-analysis hook read them.
    """
    inputs_dir = os.path.join(os.path.dirname(__file__), 'inputs')

    def test_hook_files_are_in_the_generated_inputs(self):
        def settings_get(section, option, fallback=None):
            return run_dir if option == 'base_run_dir' else fallback

        with TemporaryDirectory() as run_dir:
            storage = LocalStorage(root_dir=os.path.join(run_dir, 'media'), cache_dir=None)
            os.makedirs(os.path.join(run_dir, 'media', 'analysis-1_files-run-uuid'))
            hook_fp = os.path.join(run_dir, 'hook.py')
            Path(hook_fp).write_text(HOOK_WRITING_EXTRA_FILES)
            params = {
                'log_storage': {},
                'exposure_pre_analysis_module': hook_fp,
                'oed_location_csv': os.path.join(self.inputs_dir, 'location.csv'),
                'check_oed': False,
            }
            with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                    patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                    patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                    patch('src.model_execution_worker.distributed_tasks.filestore', storage):
                params = pre_analysis_hook.run(params, analysis_id=1, run_data_uuid='run-uuid',
                                               slug='pre-analysis-hook', num_chunks=1)
            self.assertIn('pre_analysis_files', params)
            self.assertIn('pre_loc_file', params)

            # 'write_input_files', possibly on another worker: keys from the lookup, then the hook's files
            target_dir = os.path.join(run_dir, 'analysis-1_files-run-uuid')
            shutil.rmtree(target_dir)
            params['keys_data'] = 'keys-data.tar.gz'
            target_files = {}

            def extract(archive, dst, subdir):
                if archive == params['pre_analysis_files']:
                    return storage.extract(archive, dst, subdir)
                Path(dst).mkdir(parents=True, exist_ok=True)
                pl.DataFrame(schema=['LocID']).write_parquet(str(Path(dst, 'keys.parquet')))
                pl.DataFrame(schema=['LocID']).write_parquet(str(Path(dst, 'keys-errors.parquet')))

            def generate_files(**kwargs):
                target_files.update({
                    str(p.relative_to(kwargs['target_dir'])): p.read_text()
                    for p in Path(kwargs['target_dir']).rglob('*') if p.is_file() and p.suffix != '.parquet'})

            with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                    patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                    patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                    patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                    patch('oasislmf.manager.OasisManager') as manager_mock:
                filestore_mock.extract.side_effect = extract
                manager_mock.return_value.generate_files.side_effect = generate_files
                write_input_files.run(params, analysis_id=1, run_data_uuid='run-uuid', slug='write-input-files')

        self.assertEqual(target_files.get('model_extra.json'), '{"from": "pre-analysis"}')
        self.assertEqual(target_files.get(os.path.join('hook_data', 'factors.csv')), 'a,b\n1,2\n')
        # the hook step's own exposure snapshots are not copied into the inputs
        self.assertNotIn('exposure_info.json', target_files)


class GetKeysFormat(TestCase):
    def test_missing_keys_format___defaults_to_parquet(self):
        self.assertEqual(get_keys_format({}), ('parquet', 'parquet'))

    def test_oasis_keys_format___uses_csv(self):
        self.assertEqual(get_keys_format({'keys_format': 'oasis'}), ('oasis', 'csv'))

    def test_keys_format_is_case_insensitive(self):
        self.assertEqual(get_keys_format({'keys_format': 'Parquet'}), ('parquet', 'parquet'))

    def test_json_keys_format___falls_back_to_parquet(self):
        # chunk merging only handles tabular formats
        self.assertEqual(get_keys_format({'keys_format': 'json'}), ('parquet', 'parquet'))


class ArchiveCompressionType(TestCase):
    """ Every directory archive the worker stores follows ARCHIVE_COMPRESSION_TYPE """

    def test_zst___run_directory_is_stored_as_zstd(self):
        def settings_get(section, option, fallback=None):
            return run_dir if option == 'base_run_dir' else fallback

        with TemporaryDirectory() as run_dir, \
                patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                patch('src.model_execution_worker.distributed_tasks.ARCHIVE_COMPRESSION_TYPE', 'zst'), \
                patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                patch('oasislmf.manager.OasisManager'):
            filestore_mock.archive_suffix.side_effect = lambda compression: {'gz': 'tar.gz', 'zst': 'tar.zst'}[compression]
            prepare_losses_generation_directory.run(
                {}, analysis_id=1, run_data_uuid='run-uuid', slug='prepare-losses-generation-directory')

        run_dir_puts = [c for c in filestore_mock.put.call_args_list if c.kwargs.get('filename', '').startswith('run_directory')]
        self.assertEqual(len(run_dir_puts), 1)
        self.assertEqual(run_dir_puts[0].kwargs['filename'], 'run_directory.tar.zst')
        self.assertEqual(run_dir_puts[0].kwargs['compression'], 'zst')

    def test_zst___outputs_and_logs_are_stored_as_zstd(self):
        with TemporaryDirectory() as run_dir:
            root_dir = Path(run_dir, 'analysis-1_losses-run-uuid')
            model_run_dir = Path(root_dir, 'run-data')
            Path(root_dir, 'input-data').mkdir(parents=True)
            Path(model_run_dir, 'input').mkdir(parents=True)
            Path(model_run_dir, 'input', 'occurrence.bin').write_bytes(b'')

            def settings_get(section, option, fallback=None):
                return run_dir if option == 'base_run_dir' else fallback

            with patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                    patch('src.model_execution_worker.distributed_tasks.ARCHIVE_COMPRESSION_TYPE', 'zst'), \
                    patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                    patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                    patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                    patch('oasislmf.manager.OasisManager'):
                filestore_mock.put.side_effect = lambda ref, filename=None, **kw: filename or 'stored.tar.zst'
                params = [{'chunk_work_location': 'work-1.tar.zst', 'chunk_log_location': 'log-1.tar.zst',
                           'input_location': 'stored-inputs.tar.zst'}]
                generate_losses_output.run(params, analysis_id=1, run_data_uuid='run-uuid', slug='generate-losses-output')

            dir_puts = {c.args[0]: c.kwargs.get('compression') for c in filestore_mock.put.call_args_list}
            for name in ['output', 'log']:
                self.assertEqual(dir_puts[str(Path(model_run_dir, name))], 'zst')


class ModelStorageJson(TestCase):
    """ The worker's model data storage (OASIS_WORKER_MODEL_DATA_*) overrides the model's own
        'model_storage_json' (from its oasislmf.json); when it isn't set, the model's value is kept.
    """
    MODEL_STORAGE_JSON = '/home/worker/model/model_data/model_storage.json'

    def _run(self, task, params, model_storage, **task_kwargs):
        """Run a loss task, return (kwargs OasisManager was called with, task result, storage config file content)"""
        seen = {}

        def capture(**kwargs):
            seen.update(kwargs)
            fp = kwargs.get('model_storage_json')
            if fp and fp != self.MODEL_STORAGE_JSON:
                with open(fp) as f:
                    seen['storage_config'] = f.read()
            return {}

        def settings_get(section, option, fallback=None):
            return run_dir if option == 'base_run_dir' else fallback

        with TemporaryDirectory() as run_dir, \
                patch('src.model_execution_worker.distributed_tasks.TASK_LOG_DIR', run_dir), \
                patch('src.model_execution_worker.distributed_tasks.settings.get', side_effect=settings_get), \
                patch('src.model_execution_worker.distributed_tasks.notify_api_task_started'), \
                patch('src.model_execution_worker.distributed_tasks.model_storage', model_storage), \
                patch('src.model_execution_worker.distributed_tasks.filestore') as filestore_mock, \
                patch('oasislmf.manager.OasisManager') as manager_mock:
            filestore_mock.archive_suffix.return_value = 'tar.gz'
            manager_mock.return_value.generate_losses_dir.side_effect = capture
            manager_mock.return_value.generate_losses_partial.side_effect = capture
            params = {'model_run_dir': os.path.join(run_dir, 'run-data'), **params}
            result = task.run(params, analysis_id=1, run_data_uuid='run-uuid', slug='task', **task_kwargs)
        return seen, result

    def _worker_storage(self):
        storage = LocalStorage(root_dir='/worker/model_data')
        return storage

    def test_prepare___no_worker_storage___model_storage_json_is_kept(self):
        seen, result = self._run(prepare_losses_generation_directory,
                                 {'model_storage_json': self.MODEL_STORAGE_JSON}, model_storage=None)
        self.assertEqual(seen['model_storage_json'], self.MODEL_STORAGE_JSON)
        self.assertEqual(result['model_storage_json'], self.MODEL_STORAGE_JSON)

    def test_prepare___no_storage_set___none_is_passed(self):
        seen, result = self._run(prepare_losses_generation_directory, {}, model_storage=None)
        self.assertIsNone(seen.get('model_storage_json'))

    def test_prepare___worker_storage___overrides_and_is_not_returned(self):
        seen, result = self._run(prepare_losses_generation_directory,
                                 {'model_storage_json': self.MODEL_STORAGE_JSON},
                                 model_storage=self._worker_storage())
        self.assertNotEqual(seen['model_storage_json'], self.MODEL_STORAGE_JSON)
        self.assertIn('/worker/model_data', seen['storage_config'])
        # the temp config file is gone once the task ends, so it isn't passed on to later tasks
        self.assertEqual(result['model_storage_json'], self.MODEL_STORAGE_JSON)

    def test_chunk___no_worker_storage___model_storage_json_is_kept(self):
        seen, _ = self._run(generate_losses_chunk, {'model_storage_json': self.MODEL_STORAGE_JSON},
                            model_storage=None, chunk_idx=0, num_chunks=2)
        self.assertEqual(seen['model_storage_json'], self.MODEL_STORAGE_JSON)

    def test_chunk___worker_storage___overrides(self):
        seen, result = self._run(generate_losses_chunk, {'model_storage_json': self.MODEL_STORAGE_JSON},
                                 model_storage=self._worker_storage(), chunk_idx=0, num_chunks=2)
        self.assertNotEqual(seen['model_storage_json'], self.MODEL_STORAGE_JSON)
        self.assertIn('/worker/model_data', seen['storage_config'])
        self.assertEqual(result['model_storage_json'], self.MODEL_STORAGE_JSON)
