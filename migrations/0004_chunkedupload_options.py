from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("batch", "0003_job_preparing_state"),
    ]

    operations = [
        migrations.AddField(
            model_name="chunkedupload",
            name="options",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="The import's options, e.g. what it imports, passed to its job.",
            ),
        ),
    ]
