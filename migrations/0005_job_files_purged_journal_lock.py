import django.db.models.deletion
from django.db import migrations, models


def copy_flag(apps, schema_editor):
    """Jobs purged before the field existed had it in their options."""
    Job = apps.get_model("batch", "Job")
    for job in Job.objects.filter(options__has_key="files_purged").iterator():
        if job.options.get("files_purged"):
            Job.objects.filter(pk=job.pk).update(files_purged=True)


class Migration(migrations.Migration):

    dependencies = [
        ("journal", "0071_journal_issue_article_grouping_topic_topicordering"),
        ("batch", "0004_chunkedupload_options"),
    ]

    operations = [
        migrations.AddField(
            model_name="job",
            name="files_purged",
            field=models.BooleanField(
                default=False,
                help_text="The job's files were deleted, BATCH_KEEP_DAYS after it finished.",
            ),
        ),
        migrations.RunPython(copy_flag, migrations.RunPython.noop),
        migrations.CreateModel(
            name="JournalLock",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "journal",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="journal.journal",
                    ),
                ),
            ],
        ),
    ]
