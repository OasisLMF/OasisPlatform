"""Task and sub-task status notifications sent to the API."""
import logging
from datetime import datetime

from celery import signature


logger = logging.getLogger(__name__)


def notify_api_status_v1(analysis_pk, task_status):
    logger.info("Notify API: analysis_id={}, status={}".format(
        analysis_pk,
        task_status
    ))
    signature(
        'set_task_status',
        args=(analysis_pk, task_status),
        queue='celery'
    ).delay()


def notify_api_status_v2(analysis_pk, task_status):
    logger.info("Notify API: analysis_id={}, status={}".format(
        analysis_pk,
        task_status
    ))
    signature(
        'set_task_status_v2',
        args=(analysis_pk, task_status, datetime.now().timestamp()),
        queue='celery-v2'
    ).delay()


def notify_subtask_status_v2(analysis_id, initiator_id, task_slug, subtask_status, error_msg=''):
    logger.info(f"Notify API: analysis_id={analysis_id}, task_slug={task_slug}  status={subtask_status}, error={error_msg}")
    signature(
        'set_subtask_status',
        args=(analysis_id, initiator_id, task_slug, subtask_status, error_msg),
        queue='celery-v2'
    ).delay()
