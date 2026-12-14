"""Per-task log files and log levels."""
import json
import logging
import os
import threading


class TaskLogFilter(logging.Filter):
    """Block infrastructure loggers from flooding task logs at DEBUG level.

    Allows all task-relevant loggers (oasislmf and its dependencies) through
    while suppressing unrelated infrastructure packages.
    """
    BLOCKED = (
        'psycopg', 'django', 'celery', 'kombu', 'amqp',
        'billiard', 'urllib3', 'boto3', 'botocore', 'azure',
        'numba',
    )

    def filter(self, record):
        if any(record.name == b or record.name.startswith(b + '.') for b in self.BLOCKED):
            return record.levelno >= logging.INFO
        return True


class _ThreadScopedFilter(logging.Filter):
    """ Restricts a handler to records from the thread that installed it.

        The root logger is shared process-wide, so under a thread-based Celery
        pool multiple tasks can have their own FileHandler attached to it at
        once; without this, every handler receives every thread's records.
    """

    def __init__(self):
        super().__init__()
        self.thread_id = threading.get_ident()

    def filter(self, record):
        return record.thread == self.thread_id


def _level_to_int(level):
    return level if isinstance(level, int) else logging.getLevelNamesMapping()[level]


class _LevelTracker:
    """ Tracks concurrently active level requests per logger, so one task
        finishing early can't drop the effective level out from under a
        still-running sibling task using the same logger.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._state = {}  # logger -> (baseline_level, [requested_levels])

    def acquire(self, logger, level):
        numeric_level = _level_to_int(level)
        with self._lock:
            baseline, requests = self._state.setdefault(logger, (logger.level, []))
            requests.append(numeric_level)
            logger.setLevel(min(requests))

    def release(self, logger, level):
        numeric_level = _level_to_int(level)
        with self._lock:
            baseline, requests = self._state[logger]
            requests.remove(numeric_level)
            if requests:
                logger.setLevel(min(requests))
            else:
                logger.setLevel(baseline)
                del self._state[logger]


_level_tracker = _LevelTracker()

# Format of the per-task log files, the same as the worker's own log file (src/conf/iniconf.py)
TASK_LOG_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"


class LoggingTaskContext:
    """ Adds a file log handler to the root logger and pushes a copy all logs to
        the 'log_filename'

        Docs: https://docs.python.org/3/howto/logging-cookbook.html#using-a-context-manager-for-selective-logging
    """

    def __init__(self, logger, log_filename, level=None, close=True, delete_on_exit=True):
        self.logger = logger
        self.level = level
        self.log_filename = log_filename
        self.close = close
        # 'w' (truncate) rather than the FileHandler default of 'a' (append) - on a
        # failed task the file is deliberately left on disk for 'task_failure' to
        # upload (see __exit__ below); if the task is then retried by celery, that
        # retry must not append onto the previous failed attempt's leftover content.
        self.handler = logging.FileHandler(log_filename, mode='w')
        # Always timestamp task logs (input_generation_traceback, run_traceback_file, sub-task logs), see #1460
        self.handler.setFormatter(logging.Formatter(TASK_LOG_FORMAT))
        self.handler.addFilter(_ThreadScopedFilter())
        self.delete_on_exit = delete_on_exit
        self._filter = None

    def __enter__(self):
        if self.level:
            self.handler.setLevel(self.level)
            _level_tracker.acquire(self.logger, self.level)
            if _level_to_int(self.level) <= logging.DEBUG:
                self._filter = TaskLogFilter()
                self.logger.addFilter(self._filter)
        if self.handler:
            self.logger.addHandler(self.handler)

    def __exit__(self, et, ev, tb):
        if self.level:
            _level_tracker.release(self.logger, self.level)
            if self._filter:
                self.logger.removeFilter(self._filter)
        if self.handler:
            self.logger.removeHandler(self.handler)
        if self.handler and self.close:
            self.handler.close()
        # On failure leave the log file in place - 'task_failure' handlers read it
        # from disk (after the context manager has exited) to attach the full
        # output (including kernel STDOUT/STDERR) to the failed task/analysis.
        if os.path.isfile(self.log_filename) and self.delete_on_exit and et is None:
            os.remove(self.log_filename)


def log_params(params, kwargs, exclude_keys=[]):
    if isinstance(params, list):
        params = params[0]
    print_params = {k: params[k] for k in set(list(params.keys())) - set(exclude_keys)}
    logging.info('task params: \nparams={}, \nkwargs={}'.format(
        json.dumps(print_params, indent=2),
        json.dumps(kwargs, indent=2),
    ))
