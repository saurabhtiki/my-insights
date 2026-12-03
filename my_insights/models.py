"""Exceptions & Flags: the only things My Insights keeps in the host's database.

A rule's SQL, its settings and each flagged row's id, group, amount and message are saved.
The datasets themselves stay in memory (DuckDB) as everywhere else in the add-on.
Rules belong to datasets by NAME (e.g. "Sales"): dataset ids change every session.
"""

from django.db import models

SEVERITIES = [("high", "High"), ("medium", "Medium"), ("low", "Low")]


class Rule(models.Model):
    """A saved check, e.g. "price more than 15% below the item's 3-month average"."""

    NEVER, OK, FAILED, NEEDS_ATTENTION = "never", "ok", "failed", "needs_attention"
    STATUSES = [
        (NEVER, "Not run yet"),
        (OK, "OK"),
        (FAILED, "Failed"),
        (NEEDS_ATTENTION, "Needs attention"),
    ]

    name = models.CharField(max_length=200)
    scope = models.CharField(max_length=100, blank=True)  # e.g. Sales, Cash flow
    severity = models.CharField(max_length=10, choices=SEVERITIES, default="medium")
    datasets = models.JSONField(default=list)  # dataset names; the first is the main one
    prompt = models.TextField(blank=True)  # the user's words, last version
    sql = models.TextField()  # may use $settings, e.g. $months
    explanation = models.TextField(blank=True)
    settings = models.JSONField(default=dict)  # {"months": 3, "pct": 15}
    required_columns = models.JSONField(default=dict)  # {"Sales": ["Item", "Price"]}
    output_columns = models.JSONField(default=list)  # what the SQL returns: row_id … item
    # A ready-made check (phase 12): its kind and filled-in form, so the rule opens as that
    # form again. Blank for a rule written by the AI or by hand.
    check_kind = models.CharField(max_length=30, blank=True)
    check_form = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_status = models.CharField(max_length=20, choices=STATUSES, default=NEVER)
    last_message = models.TextField(blank=True)  # why it failed / needs attention
    last_run_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def main_dataset(self) -> str:
        return self.datasets[0] if self.datasets else ""


class RuleVersion(models.Model):
    """What a rule looked like at each version, so an old flag can be explained."""

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    sql = models.TextField()
    settings = models.JSONField(default=dict)
    explanation = models.TextField(blank=True)
    changed_by = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["rule", "version"], name="mi_rule_version_unique")
        ]


class DatasetKey(models.Model):
    """The columns that identify a row of a dataset, e.g. Sales → Invoice no + Line.
    Used as row_id so a flagged row is recognised again after a reload."""

    dataset_name = models.CharField(max_length=100, unique=True)
    columns = models.JSONField(default=list)
    changed_by = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(auto_now=True)


class RuleRun(models.Model):
    """One run of a rule (no AI)."""

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="runs")
    version = models.PositiveIntegerField()
    sql = models.TextField()
    settings = models.JSONField(default=dict)
    rows_checked = models.PositiveIntegerField(default=0)
    rows_flagged = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Rule.STATUSES)
    message = models.TextField(blank=True)
    ran_by = models.CharField(max_length=150, blank=True)
    ran_at = models.DateTimeField(auto_now_add=True)
    seconds = models.FloatField(default=0)

    class Meta:
        ordering = ["-ran_at", "-id"]


class Flag(models.Model):
    """One flagged row (or account, customer …) found by a rule: an "exception"."""

    OPEN, CLEARED, WAIVED = "open", "cleared", "waived"
    STATUSES = [(OPEN, "Open"), (CLEARED, "Cleared"), (WAIVED, "Waived")]

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="flags")
    version = models.PositiveIntegerField()  # the rule version that last raised it
    dataset_name = models.CharField(max_length=100)
    row_id = models.CharField(max_length=500)
    group_value = models.CharField(max_length=500, blank=True)
    amount = models.FloatField(null=True, blank=True)
    message = models.TextField(blank=True)
    details = models.TextField(blank=True)
    extra = models.JSONField(default=dict)  # any other columns the rule returns
    # A copy of the whole flagged row (every column of the main dataset), refreshed each run
    row_data = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default=OPEN)
    waive_reason = models.TextField(blank=True)
    waived_by = models.CharField(max_length=150, blank=True)
    waived_at = models.DateTimeField(null=True, blank=True)
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["rule", "row_id"]
        constraints = [
            models.UniqueConstraint(fields=["rule", "row_id"], name="mi_flag_rule_row_unique")
        ]
        indexes = [models.Index(fields=["dataset_name", "status"], name="mi_flag_dataset_status")]


class PlaybookAction(models.Model):
    """One step of a rule's playbook, checked in order like if / else-if / otherwise.
    E.g. if amount > 100000: Investigate, one task per customer, Sales Head, approval needed."""

    ALL, GROUP, ROW = "all", "group", "row"
    GROUPINGS = [
        (ALL, "All rows (one task)"),
        (GROUP, "One task per group"),
        (ROW, "One task per row"),
    ]

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="actions")
    order = models.PositiveIntegerField()
    # {"join": "and" | "or", "parts": [{"column": "amount", "op": ">", "value": 100}]}
    condition = models.JSONField(default=dict)
    is_otherwise = models.BooleanField(default=False)  # rows no earlier step took
    task = models.CharField(max_length=200)  # what to do, e.g. Investigate
    grouping = models.CharField(max_length=10, choices=GROUPINGS, default=ALL)
    group_by = models.CharField(max_length=100, blank=True)  # a column, e.g. group_value
    assign_to = models.CharField(max_length=150, blank=True)
    due_days = models.PositiveIntegerField(default=3)
    needs_approval = models.BooleanField(default=False)
    template = models.TextField(blank=True)  # e.g. "Dear {group}, {count} invoices …"

    class Meta:
        ordering = ["rule", "order"]


class Task(models.Model):
    """Work made from flagged rows, by a playbook step or by hand."""

    WAITING, OPEN, CLOSED = "waiting", "open", "closed"
    STATUSES = [(WAITING, "Waiting for approval"), (OPEN, "Open"), (CLOSED, "Closed")]

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="tasks")
    action = models.ForeignKey(
        PlaybookAction, null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks"
    )  # None: made by hand, or its playbook step was changed since
    group_key = models.CharField(max_length=500, blank=True)  # "" all rows, a group, a row id
    title = models.CharField(max_length=300)
    assign_to = models.CharField(max_length=150, blank=True)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default=OPEN)
    needs_approval = models.BooleanField(default=False)
    approved_by = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    template = models.TextField(blank=True)  # copied from the step when the task was made
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["rule", "status"], name="mi_task_rule_status")]


class TaskItem(models.Model):
    """One flagged row in a task. `current` is False once the row cleared: if it comes back
    later it may go into a task again; while True, it is never put in a second task."""

    OPEN, DONE, WAIVED, CLEARED = "open", "done", "waived", "cleared"
    STATUSES = [(OPEN, "Open"), (DONE, "Done"), (WAIVED, "Waived"), (CLEARED, "Cleared")]

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="items")
    flag = models.ForeignKey(Flag, on_delete=models.CASCADE, related_name="task_items")
    status = models.CharField(max_length=10, choices=STATUSES, default=OPEN)
    current = models.BooleanField(default=True)
    done_by = models.CharField(max_length=150, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["task", "id"]
        constraints = [models.UniqueConstraint(fields=["task", "flag"], name="mi_task_item_unique")]
        indexes = [models.Index(fields=["flag", "current"], name="mi_task_item_flag_current")]


class AuditEntry(models.Model):
    """Who did what and when: created, changed, ran, waived, deleted."""

    at = models.DateTimeField(auto_now_add=True)
    who = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=30)  # created | changed | waived | deleted | key …
    rule = models.ForeignKey(Rule, null=True, blank=True, on_delete=models.SET_NULL)
    text = models.TextField(blank=True)

    class Meta:
        ordering = ["-at", "-id"]


class CompanyList(models.Model):
    """A list the whole company shares (holidays, limits or keywords), typed one item per
    line. Rules that use it read it again on every run (it becomes a small table)."""

    HOLIDAYS, LIMITS, KEYWORDS = "holidays", "limits", "keywords"
    KINDS = [(HOLIDAYS, "Holidays"), (LIMITS, "Limits"), (KEYWORDS, "Keywords")]

    name = models.CharField(max_length=60, unique=True)
    kind = models.CharField(max_length=20, choices=KINDS)
    text = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["kind", "name"]

    def __str__(self) -> str:
        return self.name
