from django.urls import re_path

from plugins.batch import views

urlpatterns = [
    re_path(r"^$", views.index, name="batch_index"),
    re_path(r"^import/$", views.import_upload, name="batch_import"),
    re_path(r"^import/server/$", views.import_server_file, name="batch_import_server"),
    re_path(r"^import/(?P<import_type>[a-z_]+)/$", views.import_upload, name="batch_import_type"),
    re_path(r"^template/(?P<import_type>[a-z_]+)\.csv$", views.records_template, name="batch_records_template"),
    re_path(r"^export/$", views.export_start, name="batch_export"),
    re_path(r"^upload/$", views.upload_start, name="batch_upload_start"),
    re_path(r"^upload/(?P<upload_id>[0-9a-f-]{36})/chunk/$", views.upload_chunk, name="batch_upload_chunk"),
    re_path(r"^upload/(?P<upload_id>[0-9a-f-]{36})/finish/$", views.upload_finish, name="batch_upload_finish"),
    re_path(r"^template/(?P<file_format>xlsx|csv|zip)/$", views.template_download, name="batch_template"),
    re_path(r"^changes/$", views.bulk_select, name="batch_bulk"),
    re_path(r"^changes/confirm/$", views.bulk_confirm, name="batch_bulk_confirm"),
    re_path(r"^changes/start/$", views.bulk_start, name="batch_bulk_start"),
    re_path(r"^queue/$", views.queue, name="batch_queue"),
    re_path(r"^queue/run/$", views.queue_run, name="batch_queue_run"),
    re_path(r"^queue/(?P<job_id>\d+)/cancel/$", views.queue_cancel, name="batch_queue_cancel"),
    re_path(r"^jobs/(?P<job_id>\d+)/$", views.job_detail, name="batch_job"),
    re_path(r"^jobs/(?P<job_id>\d+)/status/$", views.job_status, name="batch_job_status"),
    re_path(r"^jobs/(?P<job_id>\d+)/apply/$", views.job_apply, name="batch_job_apply"),
    re_path(r"^jobs/(?P<job_id>\d+)/discard/$", views.job_discard, name="batch_job_discard"),
    re_path(
        r"^jobs/(?P<job_id>\d+)/download/(?P<which>upload|result|problems)/$",
        views.job_download,
        name="batch_job_download",
    ),
]
