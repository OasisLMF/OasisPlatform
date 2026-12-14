from __future__ import absolute_import, print_function
import logging
from collections import defaultdict

from celery.result import AsyncResult
from django.conf import settings as django_settings
from django.core.files.base import File
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.choices import Choices
from model_utils.models import TimeStampedModel
from rest_framework.exceptions import ValidationError
from rest_framework.reverse import reverse

from src.server.oasisapi.celery_app_v1 import v1 as celery_app_v1
from src.server.oasisapi.celery_app_v2 import v2 as celery_app_v2
from src.server.oasisapi.permissions.group_auth import resolve_user
from src.server.oasisapi.queues.consumers import send_task_status_message, TaskStatusMessageItem, \
    TaskStatusMessageAnalysisItem, build_task_status_message, build_all_queue_status_message
from ..analysis_models.models import AnalysisModel, ModelChunkingOptions
from ..data_files.models import DataFile
from ..files.models import RelatedFile, delete_related_files, file_storage_link
from ..portfolios.models import Portfolio
from ..queues.utils import filter_queues_info
from ....common.data import STORED_FILENAME, ORIGINAL_FILENAME
from ....conf import iniconf
from ..combine.tasks import record_combine_output

from .v1_api.tasks import record_generate_input_result, record_run_analysis_result
from .v2_api.utils import delete_prev_output


class AnalysisTaskStatusQuerySet(models.QuerySet):
    @classmethod
    def _send_socket_messages(cls, objects):
        queue_names = set(o.queue_name for o in objects)
        queues = filter_queues_info(queue_names)

        # build and send the
        status_message = [TaskStatusMessageItem(
            queue=q,
            analyses=[],
        ) for q in queues]

        for message_item in status_message:
            analyses = {}

            for status in filter(lambda s: s.queue_name == message_item.queue['name'], objects):
                analyses.setdefault(status.analysis, []).append(status)

            message_item.analyses.extend([TaskStatusMessageAnalysisItem(
                analysis=analysis,
                updated_tasks=statuses,
            ) for analysis, statuses in analyses.items()])

        send_task_status_message(build_task_status_message(status_message))

    def create_statuses(self, objs):
        """
        Creates all statuses initialising `queued_time`

        :param objs: A list of instances to create, they should all be for the same
            queue and analysis
        """
        self.bulk_create(objs)

        send_task_status_message(build_all_queue_status_message())
        # self._send_socket_messages(statuses)

    # This generates too much WS traffic disableing message per sub-task update
    # def update(self, **kwargs):
    #    res = super().update(**kwargs)

    #    self._send_socket_messages(self)

    #    return res


class AnalysisQuerySet(models.QuerySet):
    def run_combine(self, request):
        # Validate queryset
        selected_analyses = self
        valid_statuses = ['RUN_COMPLETED']
        valid_analyses = selected_analyses.filter(status__in=valid_statuses)

        errors = defaultdict(list)
        if len(valid_analyses) != len(selected_analyses):
            errors['status'].append('Analyses status must be [{}]'.format(', '.join(valid_statuses)))

        # Get inputs from queryset
        analysis_output_files = []
        analysis_input_files = []
        for analysis in valid_analyses:
            input_file = file_storage_link(analysis.input_file)
            output_file = file_storage_link(analysis.output_file)

            if input_file is None:
                errors['input_file'].append(f'Analysis ID {analysis.id} does not have an input file')
            if output_file is None:
                errors['output_file'].append(f'Analysis ID {analysis.id} does not have an output_file')

            analysis_input_files.append(input_file)
            analysis_output_files.append(output_file)

        if errors:
            raise ValidationError(detail=errors)
        # Create combine analysis
        # need to add portfolio to handle permissions
        dummy_portfolio = Portfolio(name=f"{request.data['name']}-dummy-portfolio",
                                    creator=resolve_user(request.user))
        dummy_portfolio.save()
        combine_analysis = Analysis.objects.create(creator=resolve_user(request.user),
                                                   name=request.data['name'],
                                                   portfolio=dummy_portfolio)

        # Prepare celery tasks
        combine_run_task = celery_app_v2.signature('run_combine',
                                                   args=(analysis_input_files, analysis_output_files, request.data['config']),
                                                   immutable=True)

        record_combine_task = record_combine_output.s(combine_analysis.pk, resolve_user(request.user).pk)
        task = (combine_run_task | record_combine_task)
        res = task.apply_async(queue='oasis-internal-worker', priority=10)

        # Dispatch task
        combine_analysis.status = combine_analysis.status_choices.RUN_STARTED
        combine_analysis.run_task_id = res.id
        combine_analysis.task_started = timezone.now()
        combine_analysis.task_finished = None
        combine_analysis.save()

        return combine_analysis


class AnalysisTaskStatus(models.Model):
    status_choices = Choices(
        ('PENDING', 'Task waiting to be added to the queue'),
        ('QUEUED', 'Task added to queue'),
        ('STARTED', 'Task started'),
        ('COMPLETED', 'Task completed'),
        ('CANCELLED', 'Task cancelled'),
        ('ERROR', 'Task error'),
    )

    queue_name = models.CharField(max_length=255, blank=False, editable=False)
    task_id = models.CharField(max_length=36, blank=True, default='', editable=False)
    analysis = models.ForeignKey('Analysis', related_name='sub_task_statuses', on_delete=models.CASCADE, editable=False)
    status = models.CharField(
        max_length=max(len(c) for c in status_choices._db_values),
        choices=status_choices,
        default=status_choices.PENDING,
        editable=False,
        db_index=True,
    )
    pending_time = models.DateTimeField(null=True, auto_now_add=True, editable=False)
    queue_time = models.DateTimeField(null=True, default=None, editable=False)
    start_time = models.DateTimeField(null=True, default=None, editable=False)
    end_time = models.DateTimeField(null=True, default=None, editable=False)
    name = models.CharField(max_length=255, editable=False)
    slug = models.SlugField(max_length=255, editable=False)
    retry_count = models.IntegerField(editable=False, default=0)

    output_log = models.ForeignKey(
        RelatedFile,
        on_delete=models.SET_NULL,
        blank=True, null=True,
        default=None,
        related_name='analysis_run_status_output_logs',
        editable=False,
    )
    error_log = models.ForeignKey(
        RelatedFile,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        default=None,
        related_name='analysis_run_status_error_logs',
        editable=False,
    )
    retry_log = models.ForeignKey(
        RelatedFile,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        default=None,
        related_name='analysis_run_status_retry_logs',
        editable=False,
    )

    objects = AnalysisTaskStatusQuerySet.as_manager()

    class Meta:
        ordering = ['id']
        constraints = (
            models.UniqueConstraint(fields=['task_id'], condition=~models.Q(task_id=''), name='unique_task_id'),
        )
        unique_together = (
            ('analysis', 'slug',)
        )

    def get_output_log_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else 'v2-analyses:'
        return reverse(f'{override_ns}analysis-task-status-output-log', kwargs={'pk': self.pk}, request=request)

    def get_error_log_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else 'v2-analyses:'
        return reverse(f'{override_ns}analysis-task-status-error-log', kwargs={'pk': self.pk}, request=request)

    def get_retry_log_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else 'v2-analyses:'
        return reverse(f'{override_ns}analysis-task-status-retry-log', kwargs={'pk': self.pk}, request=request)


class Analysis(TimeStampedModel):
    status_choices = Choices(
        ('NEW', 'New'),
        ('INPUTS_GENERATION_ERROR', 'Inputs generation error'),
        ('INPUTS_GENERATION_NO_KEYS', 'Inputs generation no keys'),
        ('INPUTS_GENERATION_CANCELLED', 'Inputs generation cancelled'),
        ('INPUTS_GENERATION_STARTED', 'Inputs generation started'),
        ('INPUTS_GENERATION_QUEUED', 'Inputs generation added to queue'),
        ('READY', 'Ready'),
        ('RUN_QUEUED', 'Run added to queue'),
        ('RUN_STARTED', 'Run started'),
        ('RUN_COMPLETED', 'Run completed'),
        ('RUN_CANCELLED', 'Run cancelled'),
        ('RUN_ERROR', 'Run error'),
    )
    run_mode_choices = Choices(
        ('V1', 'Single-Instance Execution'),
        ('V2', 'Distributed Execution'),
    )

    INPUTS_GENERATION_VALID_STATUSES = [
        status_choices.NEW,
        status_choices.INPUTS_GENERATION_ERROR,
        status_choices.INPUTS_GENERATION_NO_KEYS,
        status_choices.INPUTS_GENERATION_CANCELLED,
        status_choices.READY,
        status_choices.RUN_COMPLETED,
        status_choices.RUN_CANCELLED,
        status_choices.RUN_ERROR,
    ]
    RUN_VALID_STATUSES = [
        status_choices.READY,
        status_choices.RUN_COMPLETED,
        status_choices.RUN_ERROR,
        status_choices.RUN_CANCELLED,
    ]
    # Cleared before a V2 run is dispatched. On failure the V2 chain only stores the files
    # it has, so stale outputs from an earlier run would be returned as the failed run's.
    RUN_OUTPUT_FIELDS = ['output_file', 'run_log_file', 'run_traceback_file']

    input_generation_traceback_file_id = None

    creator = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='analyses')
    portfolio = models.ForeignKey(Portfolio, on_delete=models.CASCADE,
                                  related_name='analyses',
                                  help_text=_('The portfolio to link the analysis to'))
    model = models.ForeignKey(AnalysisModel, on_delete=models.CASCADE,
                              related_name='analyses',
                              help_text=_('The model to link the analysis to'),
                              null=True)
    name = models.CharField(help_text='The name of the analysis', max_length=255)
    status = models.CharField(max_length=max(len(c) for c in status_choices._db_values),
                              choices=status_choices, default=status_choices.NEW, editable=False, db_index=True)
    run_mode = models.CharField(max_length=max(len(c) for c in run_mode_choices._db_values),
                                choices=run_mode_choices, default=None, editable=False, null=True)
    task_started = models.DateTimeField(editable=False, null=True, default=None)

    task_finished = models.DateTimeField(editable=False, null=True, default=None)
    run_task_id = models.CharField(max_length=255, editable=False, default='', blank=True)
    generate_inputs_task_id = models.CharField(max_length=255, editable=False, default='', blank=True)
    complex_model_data_files = models.ManyToManyField(DataFile, blank=True, related_name='complex_model_files_analyses')

    settings_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True,
                                      default=None, related_name='settings_file_analyses')
    input_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True, default=None, related_name='input_file_analyses')
    input_generation_traceback_file = models.ForeignKey(RelatedFile, on_delete=models.SET_NULL,
                                                        blank=True, null=True, default=None, related_name='input_generation_traceback_analyses')
    output_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True, default=None, related_name='output_file_analyses')
    run_traceback_file = models.ForeignKey(RelatedFile, on_delete=models.SET_NULL, blank=True, null=True,
                                           default=None, related_name='run_traceback_file_analyses')
    run_log_file = models.ForeignKey(RelatedFile, on_delete=models.SET_NULL, blank=True,
                                     null=True, default=None, related_name='run_log_file_analyses')

    analysis_chunks = models.IntegerField(editable=False, default=None, blank=True, null=True)
    lookup_chunks = models.IntegerField(editable=False, default=None, blank=True, null=True)
    priority = models.IntegerField(null=False, default=4, validators=[MinValueValidator(1), MaxValueValidator(
        10)], help_text='Priority of this analysis for input generation and execution. Set from 1 to 10 where 10 is the highest priority.')

    lookup_errors_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True,
                                           default=None, related_name='lookup_errors_file_analyses')
    lookup_success_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True,
                                            default=None, related_name='lookup_success_file_analyses')
    lookup_validation_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True,
                                               default=None, related_name='lookup_validation_file_analyses')
    summary_levels_file = models.ForeignKey(RelatedFile, on_delete=models.CASCADE, blank=True, null=True,
                                            default=None, related_name='summary_levels_file_analyses')

    chunking_options = models.OneToOneField(ModelChunkingOptions, on_delete=models.CASCADE, auto_created=True, default=None, null=True)
    num_events_total = models.IntegerField(null=False, default=0, blank=True)
    num_events_complete = models.IntegerField(null=False, default=0, blank=True)
    num_gul_processes = models.IntegerField(null=False, default=0, blank=True)
    num_gul_ready = models.IntegerField(null=False, default=0, blank=True)
    num_outputs_total = models.IntegerField(null=False, default=0, blank=True)
    num_outputs_complete = models.IntegerField(null=False, default=0, blank=True)

    objects = AnalysisQuerySet.as_manager()

    class Meta:
        ordering = ['id']
        verbose_name_plural = 'analyses'

    def __str__(self):
        return self.name

    def _update_ns(self, request=None):
        """ WORKAROUND - this is needed for when a copy request is issued
                         from the portfolio view '/{ver}/portfolios/{id}/create_analysis/'

                         The inncorrect namespace '{ver}-portfolios' is inherited from the
                         original request. This needs to be replaced with '{ver}-analyses'
        """
        if not request:
            return None
        ns_ver, ns_view = request.version.split('-', 1)
        if ns_view != 'analyses':
            request.version = f'{ns_ver}-analyses'
        return request

    def get_absolute_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-detail', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_run_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-run', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_cancel_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-cancel', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_cancel_analysis_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-cancel-analysis-run', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_generate_inputs_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-generate-inputs', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_cancel_inputs_generation_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-cancel-generate-inputs', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_copy_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-copy', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_settings_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-settings-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_settings_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-settings', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_input_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-input-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_lookup_errors_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-lookup-errors-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_lookup_success_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-lookup-success-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_lookup_validation_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-lookup-validation-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_summary_levels_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-summary-levels-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_input_generation_traceback_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-input-generation-traceback-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_output_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-output-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_run_traceback_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-run-traceback-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_run_log_file_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-run-log-file', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_storage_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-storage-links', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_subtask_list_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-sub-task-list', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_absolute_chunking_configuration_url(self, request=None, namespace=None):
        override_ns = f'{namespace}:' if namespace else ''
        return reverse(f'{override_ns}analysis-chunking-configuration', kwargs={'pk': self.pk}, request=self._update_ns(request))

    def get_groups(self):
        groups = []

        if self.portfolio is None:
            return groups

        try:
            portfolio_groups = self.portfolio.groups.all()
        except Portfolio.DoesNotExist as e:
            portfolio_groups = []
            logger = logging.getLogger(__name__)
            logger.exception(f"Analyses ID: {self.id} portfolio not found, {e}")

        for group in portfolio_groups:
            groups.append(group.name)
        return groups

    @staticmethod
    def get_fallback_num_events(selected_event_set, model_settings):
        """ Returns 'event_set.fallback_number_of_events' from the model settings when no
        event set is selected in the analysis settings and the model has no default event set,
        otherwise None.
        """
        event_set = model_settings.get('model_settings', {}).get('event_set', {})
        if selected_event_set or event_set.get('default'):
            return None
        return event_set.get('fallback_number_of_events')

    def get_num_events(self):

        chunking_options = self.get_chunking_options()

        # Esc if not DYNAMIC
        DYNAMIC_CHUNKS = chunking_options.chunking_types.DYNAMIC_CHUNKS
        if chunking_options.loss_strategy != DYNAMIC_CHUNKS:
            return None

        # Return num of selected User events from settings
        analysis_settings = self.settings_file.read_json()
        model_settings = self.model.resource_file.read_json()
        user_selected_events = analysis_settings.get('event_ids', [])
        selected_event_set = analysis_settings.get('model_settings', {}).get('event_set', "")
        if len(user_selected_events) > 1:
            return len(user_selected_events)

        # No event set selected (run reads 'events.bin'), use the model's fallback size
        fallback_num_events = self.get_fallback_num_events(selected_event_set, model_settings)
        if fallback_num_events:
            return fallback_num_events

        # Read event_set_size for model settings
        event_set_options = model_settings.get('model_settings', {}).get('event_set').get('options', [])
        event_set_sizes = {e['id']: e['number_of_events'] for e in event_set_options if 'number_of_events' in e}
        if selected_event_set not in event_set_sizes:
            raise ValidationError(
                f"Failed to read event set size for chunking: selected event_id: {selected_event_set}, options: {event_set_options}")
        return event_set_sizes.get(selected_event_set)

    # --- V1 task signatures ------------------------------------------------ #

    @property
    def v1_run_analysis_signature(self):
        complex_data_files = self.create_complex_model_data_file_dicts()
        input_file = file_storage_link(self.input_file)
        settings_file = file_storage_link(self.settings_file)

        return celery_app_v1.signature(
            'run_analysis',
            args=(self.pk, input_file, settings_file, complex_data_files),
            queue=self.model.queue_name,
        )

    @property
    def v1_generate_input_signature(self):
        loc_file = file_storage_link(self.portfolio.location_file)
        acc_file = file_storage_link(self.portfolio.accounts_file)
        info_file = file_storage_link(self.portfolio.reinsurance_info_file)
        scope_file = file_storage_link(self.portfolio.reinsurance_scope_file)
        settings_file = file_storage_link(self.settings_file)
        complex_data_files = self.create_complex_model_data_file_dicts()
        currency_conversion_json = file_storage_link(self.portfolio.currency_conversion_json)
        reporting_currency = self.portfolio.reporting_currency
        args = [self.pk, loc_file, acc_file, info_file, scope_file, settings_file, complex_data_files]
        if currency_conversion_json and reporting_currency:
            logging.warning("Using currency conversion will cause worker images before 1.28 without **kwargs to fail.")
            args.extend([currency_conversion_json, reporting_currency])

        return celery_app_v1.signature(
            'generate_input',
            args=tuple(args),
            queue=self.model.queue_name,
        )

    # --- V2 task signatures ------------------------------------------------ #

    @property
    def v2_run_analysis_signature(self):
        return celery_app_v2.signature(
            'start_loss_generation_task',
            options={'queue': iniconf.settings.get('worker', 'TASK_CONTROLLER_QUEUE', fallback='celery-v2')}
        )

    @property
    def v2_start_input_and_loss_generation_signature(self):
        return celery_app_v2.signature(
            'start_input_and_loss_generation_task',
            options={'queue': iniconf.settings.get('worker', 'TASK_CONTROLLER_QUEUE', fallback='celery-v2')}
        )

    @property
    def v2_cancel_subtasks_signature(self):
        return celery_app_v2.signature(
            'cancel_subtasks',
            options={
                'queue': iniconf.settings.get('worker', 'TASK_CONTROLLER_QUEUE', fallback='celery-v2')
            }
        )

    @property
    def v2_generate_input_signature(self):
        return celery_app_v2.signature(
            'start_input_generation_task',
            options={
                'queue': iniconf.settings.get('worker', 'TASK_CONTROLLER_QUEUE', fallback='celery-v2')
            }
        )

    def run_callback(self, body):
        self.status = self.status_choices.RUN_STARTED
        self.save()

    def get_chunking_options(self):
        if self.chunking_options is None:
            return self.model.chunking_options
        return self.chunking_options

    def raise_validate_errors(self, errors):
        raise ValidationError(detail=errors)

    def validate_standard_analysis(self):
        if self.model is None:
            raise ValidationError({'model': 'Model not assigned to analysis'})

    def resolve_run_mode(self, run_mode_override=None):
        if (self.model.run_mode is None) and (run_mode_override is None):
            raise ValidationError({
                'model': ['Model pk "{}" - "run_mode" must not be null'.format(self.model.id)]})

        run_mode = run_mode_override if run_mode_override else self.model.run_mode
        valid_run_modes = [
            self.run_mode_choices.V1,
            self.run_mode_choices.V2,
        ]
        if run_mode not in valid_run_modes:
            raise ValidationError({'run_mode': ['run_mode must be  [{}]'.format(', '.join(valid_run_modes))]})
        return run_mode

    def validate_v2_location_file(self, errors):
        """ Checks the portfolio's location file for V2 input generation, adding any
        problems to `errors`. Returns the location file row count, or None if there isn't one.

        "location_file" is only mandatory when the lookup chunking strategy is
        DYNAMIC_CHUNKS, since that strategy needs the row count to scale the number
        of chunks - FIXED_CHUNKS has no such dependency (e.g. account only cyber models)
        """
        chunking_options = self.get_chunking_options()

        loc_lines = None
        if self.portfolio.location_file:
            try:
                loc_lines = self.portfolio.location_file_len()
            except Exception as e:
                errors['portfolio'] = [f"Failed to read location file size for chunking: {e}"]
            else:
                if loc_lines < 1:
                    errors['portfolio'] = ['"location_file" must at least one row']
        elif chunking_options.lookup_strategy == chunking_options.chunking_types.DYNAMIC_CHUNKS:
            errors['portfolio'] = [
                '"location_file" must not be null for run_mode = V2 when the lookup chunking strategy is DYNAMIC_CHUNKS'
            ]
        return loc_lines

    def validate_input_generation(self, run_mode, errors):
        """ Adds portfolio problems for input generation to `errors`.
        Returns the location file row count for V2 lookup chunking, or None.
        """
        if run_mode == self.run_mode_choices.V1:
            if (not self.portfolio.location_file) and (not self.portfolio.accounts_file):
                errors['portfolio'] = ['Either "location_file" or "accounts_file" must not be null for run_mode = V1']
            return None
        return self.validate_v2_location_file(errors)

    def validate_loss_generation(self, run_mode, errors):
        """ Adds settings problems for loss generation to `errors`, only DYNAMIC_CHUNKS
        loss chunking (V2) depends on the settings files, to size the selected event set.
        """
        if run_mode != self.run_mode_choices.V2:
            return

        chunking_options = self.get_chunking_options()
        if chunking_options.loss_strategy != chunking_options.chunking_types.DYNAMIC_CHUNKS:
            return

        if not self.model.resource_file:
            errors['model_settings_file'] = ['Must not be null for Dynamic chunking']
        elif self.settings_file:
            # cross check model and analysis settings if not given a set of events
            model_settings = self.model.resource_file.read_json()
            analysis_settings = self.settings_file.read_json()
            if not analysis_settings.get('event_ids'):
                events_selected = analysis_settings.get('model_settings', {}).get('event_set', "")
                if self.get_fallback_num_events(events_selected, model_settings):
                    return
                events_options = model_settings.get("model_settings", {}).get('event_set', {}).get('options', [])
                events_matched = [opt for opt in events_options if opt.get('id') == events_selected]
                if not events_selected:
                    errors['analysis_settings_file'] = ['event_set, Must not be null for Dynamic chunking']
                if not events_options:
                    errors['model_settings_file'] = ['event_set, No options given in Model settings']
                if not events_matched:
                    errors['settings_files'] = [f"selected event_set '{events_selected}' from analysis_settings not found in model_settings"]
                elif not events_matched[0].get('number_of_events'):
                    errors['model_settings_file'] = [f"Option 'number_of_events' is not set for event_set = '{events_selected}'"]

    def _reset_input_generation(self):
        self.status = self.status_choices.INPUTS_GENERATION_QUEUED
        self.lookup_errors_file = None
        self.lookup_success_file = None
        self.lookup_validation_file = None
        self.summary_levels_file = None
        self.input_generation_traceback_file_id = None
        self.input_file = None

    def _reset_loss_progress(self):
        self.num_events_total = 0
        self.num_events_complete = 0
        self.num_gul_processes = 0
        self.num_gul_ready = 0
        self.num_outputs_total = 0
        self.num_outputs_complete = 0

    def _dispatch_v1(self, task, initiator, success_callback, failure_callback_name):
        task.link(success_callback.s(self.pk, initiator.pk))
        task.link_error(
            celery_app_v1.signature('on_error', args=(failure_callback_name, self.pk, initiator.pk), queue=self.model.queue_name)
        )
        self.run_mode = self.run_mode_choices.V1
        return task.delay().id

    def _dispatch_v2(self, task, initiator, args, traceback_property, failure_status):
        task.on_error(celery_app_v2.signature('handle_task_failure', kwargs={
            'analysis_id': self.pk,
            'initiator_id': initiator.pk,
            'traceback_property': traceback_property,
            'failure_status': failure_status,
        }, queue='celery-v2'))
        self.run_mode = self.run_mode_choices.V2
        return task.apply_async(args=[self.pk, initiator.pk, *args], priority=self.priority).id

    def _record_dispatch(self, task_id_field, task_id):
        setattr(self, task_id_field, task_id)
        self.task_started = timezone.now()
        self.task_finished = None
        self.save()
        celery_app_v2.send_task('send_queue_status_digest')

    def run(self, initiator, run_mode_override=None):
        self.validate_standard_analysis()

        if self.status not in self.RUN_VALID_STATUSES:
            raise ValidationError(
                {'status': ['Analysis must be in one of the following states [{}]'.format(', '.join(self.RUN_VALID_STATUSES))]})
        run_mode = self.resolve_run_mode(run_mode_override)

        errors = {}
        if self.model.deleted:
            errors['model'] = ['Model pk "{}" has been deleted'.format(self.model.id)]
        if not self.settings_file:
            errors['analysis_settings_file'] = ['Must not be null']
        if not self.input_file:
            errors['input_file'] = ['Must not be null']
        self.validate_loss_generation(run_mode, errors)
        if errors:
            raise ValidationError(detail=errors)
        events_total = self.get_num_events() if run_mode == self.run_mode_choices.V2 else None

        self.status = self.status_choices.RUN_QUEUED
        self._reset_loss_progress()
        self.save()
        if run_mode == self.run_mode_choices.V2:
            delete_prev_output(self, self.RUN_OUTPUT_FIELDS)

        if run_mode == self.run_mode_choices.V1:
            task_id = self._dispatch_v1(
                self.v1_run_analysis_signature, initiator, record_run_analysis_result, 'record_run_analysis_failure')
        else:
            task_id = self._dispatch_v2(
                self.v2_run_analysis_signature, initiator, [events_total],
                'run_traceback_file', self.status_choices.RUN_ERROR)
        self._record_dispatch('run_task_id', task_id)

    def generate_inputs(self, initiator, run_mode_override=None):
        self.validate_standard_analysis()
        run_mode = self.resolve_run_mode(run_mode_override)

        errors = {}
        if self.status not in self.INPUTS_GENERATION_VALID_STATUSES:
            errors['status'] = ['Analysis status must be one of [{}]'.format(', '.join(self.INPUTS_GENERATION_VALID_STATUSES))]
        if self.model.deleted:
            errors['model'] = ['Model pk "{}" has been deleted'.format(self.model.id)]
        loc_lines = self.validate_input_generation(run_mode, errors)
        if errors:
            raise ValidationError(errors)

        self._reset_input_generation()
        self.save()

        if run_mode == self.run_mode_choices.V1:
            task_id = self._dispatch_v1(
                self.v1_generate_input_signature, initiator, record_generate_input_result, 'record_generate_input_failure')
        else:
            task_id = self._dispatch_v2(
                self.v2_generate_input_signature, initiator, [loc_lines],
                'input_generation_traceback_file', self.status_choices.INPUTS_GENERATION_ERROR)
        self._record_dispatch('generate_inputs_task_id', task_id)

    def generate_and_run(self, initiator):
        self.validate_standard_analysis()
        run_mode = self.run_mode_choices.V2

        errors = {}
        if self.status not in self.INPUTS_GENERATION_VALID_STATUSES:
            errors['status'] = ['Analysis status must be one of [{}]'.format(', '.join(self.INPUTS_GENERATION_VALID_STATUSES))]
        if self.model.deleted:
            errors['model'] = ['Model pk "{}" has been deleted'.format(self.model.id)]
        if self.model.run_mode != run_mode:
            errors['model'] = ['Model pk "{}" - Unsupported Operation, "run_mode" must be "V2", not "{}"'.format(self.model.id, self.model.run_mode)]
        if not self.settings_file:
            errors['settings_file'] = ['Must not be null']
        loc_lines = self.validate_input_generation(run_mode, errors)
        self.validate_loss_generation(run_mode, errors)
        if errors:
            raise ValidationError(detail=errors)
        events_total = self.get_num_events()

        self._reset_input_generation()
        self._reset_loss_progress()
        self.save()
        delete_prev_output(self, self.RUN_OUTPUT_FIELDS)

        task_id = self._dispatch_v2(
            self.v2_start_input_and_loss_generation_signature, initiator, [loc_lines, events_total],
            'input_generation_traceback_file', self.status_choices.INPUTS_GENERATION_ERROR)
        self._record_dispatch('generate_inputs_task_id', task_id)

    def cancel_subtasks(self):
        if self.run_mode == self.run_mode_choices.V2:
            cancel_tasks = self.v2_cancel_subtasks_signature
            cancel_tasks.apply_async(args=[self.pk], priority=1).id

    def cancel_any(self):
        INPUTS_GENERATION_STATES = [
            self.status_choices.INPUTS_GENERATION_QUEUED,
            self.status_choices.INPUTS_GENERATION_STARTED
        ]
        RUN_ANALYSIS_STATES = [
            self.status_choices.RUN_QUEUED,
            self.status_choices.RUN_STARTED
        ]
        valid_choices = INPUTS_GENERATION_STATES + RUN_ANALYSIS_STATES
        if self.status not in valid_choices:
            raise ValidationError({'status': ['Analysis is not running or queued']})

        if self.status in INPUTS_GENERATION_STATES:
            self.cancel_generate_inputs()

        if self.status in RUN_ANALYSIS_STATES:
            self.cancel_analysis()

    def cancel_analysis(self):
        valid_choices = [
            self.status_choices.RUN_QUEUED,
            self.status_choices.RUN_STARTED
        ]
        if self.status not in valid_choices:
            raise ValidationError({'status': ['Analysis execution is not running or queued']})

        AsyncResult(self.run_task_id).revoke(
            signal='SIGTERM',
            terminate=True,
        )
        self.status = self.status_choices.RUN_CANCELLED
        self.run_mode = None
        self.task_finished = timezone.now()
        self.save()

    def cancel_generate_inputs(self):
        valid_choices = [
            self.status_choices.INPUTS_GENERATION_QUEUED,
            self.status_choices.INPUTS_GENERATION_STARTED
        ]
        if self.status not in valid_choices:
            raise ValidationError({'status': ['Analysis input generation is not running or queued']})

        AsyncResult(self.generate_inputs_task_id).revoke(
            signal='SIGTERM',
            terminate=True,
        )
        self.status = self.status_choices.INPUTS_GENERATION_CANCELLED
        self.run_mode = None
        self.task_finished = timezone.now()
        self.save()

    def create_complex_model_data_file_dicts(self):
        """Creates a list of tuples containing metadata for the complex model data files.

        Returns:
            list of dict: Dicts containing (stored filename, original filename) as the keys.

        """
        complex_data_files = [
            {
                STORED_FILENAME: file_storage_link(cmdf.file),
                ORIGINAL_FILENAME: cmdf.file.filename
            } for cmdf in self.complex_model_data_files.all()
        ]
        return complex_data_files

    def copy_file(self, obj):
        """ Duplicate a conneced DB object and
        store under a new ID
        """
        if obj is None:
            return None
        return RelatedFile.objects.create(
            file=File(obj.file),
            filename=obj.filename,
            content_type=obj.content_type,
            creator=obj.creator,
        )

    def copy(self):
        new_instance = self
        new_instance.pk = None
        new_instance.name = '{} - Copy'.format(new_instance.name[:248])
        new_instance.run_task_id = ''
        new_instance.generate_inputs_task_id = ''
        new_instance.status = self.status_choices.NEW
        new_instance.settings_file = self.copy_file(new_instance.settings_file)

        new_instance.input_file = None
        new_instance.input_generation_traceback_file = None
        new_instance.output_file = None
        new_instance.run_traceback_file = None
        new_instance.run_log_file = None

        new_instance.lookup_errors_file = None
        new_instance.lookup_success_file = None
        new_instance.lookup_validation_file = None
        new_instance.summary_levels_file = None
        return new_instance


@receiver(post_delete, sender=Analysis)
def delete_connected_files(sender, instance, **kwargs):
    """ Post delete handler to clear out any dangaling analyses files
    """
    for_removal = [
        'settings_file',
        'input_file',
        'input_generation_traceback_file',
        'output_file',
        'run_traceback_file',
        'run_log_file',
        'lookup_errors_file',
        'lookup_success_file',
        'lookup_validation_file',
        'summary_levels_file',
    ]
    delete_related_files(instance, for_removal)

    if instance.chunking_options_id is not None:
        ModelChunkingOptions.objects.filter(pk=instance.chunking_options_id).delete()


@receiver(post_delete, sender=AnalysisTaskStatus)
def delete_connected_task_logs(sender, instance, **kwargs):
    """ Post delete handler to clear out any dangaling log files
    """
    delete_related_files(instance, [
        'output_log',
        'error_log',
        'retry_log',
    ])
