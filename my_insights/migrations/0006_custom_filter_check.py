"""Phase 13a: the old Row check is split. Rules that only had tests (no format) become
Custom filter rules; rules with a format stay as the Row check, now called "Wrong format"."""

from django.db import migrations


def split_row_checks(apps, schema_editor):
    rule_model = apps.get_model("my_insights", "Rule")
    for rule in rule_model.objects.filter(check_kind="row"):
        if not (rule.check_form or {}).get("format"):
            rule.check_kind = "custom"
            rule.save(update_fields=["check_kind"])


def join_row_checks(apps, schema_editor):
    apps.get_model("my_insights", "Rule").objects.filter(check_kind="custom").update(
        check_kind="row"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("my_insights", "0005_flag_row_data"),
    ]

    operations = [migrations.RunPython(split_row_checks, join_row_checks)]
