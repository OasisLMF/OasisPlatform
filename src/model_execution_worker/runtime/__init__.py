"""How worker tasks run: the Celery task base class and the killable oasislmf subprocess.

Keep this file free of imports. The subprocess runner starts its child with
`python -m <package>.runtime.oasis_subprocess_runner`, which imports this package first;
if it imported the runner, the child would execute that module twice.
"""
