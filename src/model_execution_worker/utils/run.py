"""Running oasislmf (or a worker function) in-process or in a killable subprocess."""
from ..runtime.oasis_subprocess_runner import MANAGER, run_in_subprocess, subprocess_enabled


def run_oasis(method, **kwargs):
    """Run `OasisManager().<method>(**kwargs)`.

    On threads/gevent/eventlet workers (or when `OASIS_WORKER_SUBPROCESS_EXECUTION`
    says so) it runs in a separate, killable process, so cancelling the task stops it
    (see `oasis_subprocess_runner`). Otherwise it's called in-process.
    """
    if subprocess_enabled():
        return run_in_subprocess(MANAGER, kwargs, method=method)
    from oasislmf.manager import OasisManager
    return getattr(OasisManager(), method)(**kwargs)


def run_function(func, in_process_only=None, **kwargs):
    """ Call `func(**kwargs)`, in a separate killable process when `subprocess_enabled()`
        (like `run_oasis`). `func` must be importable without the celery app (e.g. from
        this package) and `kwargs` JSON serialisable.

        `in_process_only`: extra kwargs, e.g. the task's filestore, only passed when
        `func` is called in-process. `func` must default them itself.
    """
    if subprocess_enabled():
        return run_in_subprocess(f'{func.__module__}:{func.__qualname__}', kwargs)
    return func(**kwargs, **(in_process_only or {}))
