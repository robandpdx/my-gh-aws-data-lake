import unittest
from argparse import Namespace
from unittest.mock import MagicMock, Mock, call

from webhook_silver import job


class FakeS3:
    def __init__(self, populated_prefixes):
        self.populated_prefixes = set(populated_prefixes)
        self.requests = []

    def list_objects_v2(self, **request):
        self.requests.append(request)
        key_count = int(request["Prefix"] in self.populated_prefixes)
        return {"KeyCount": key_count}


class FakeMergeFrame:
    def __init__(self):
        self.selected_columns = None
        self.checkpoint_eager = None
        self.view_name = None
        self.unpersisted = False

    def select(self, *columns):
        self.selected_columns = columns
        return self

    def localCheckpoint(self, eager):
        self.checkpoint_eager = eager
        return self

    def createOrReplaceTempView(self, view_name):
        self.view_name = view_name

    def unpersist(self):
        self.unpersisted = True


class FakeCatalog:
    def __init__(self):
        self.dropped_views = []

    def dropTempView(self, view_name):
        self.dropped_views.append(view_name)


class FakeSpark:
    def __init__(self):
        self.catalog = FakeCatalog()
        self.statements = []

    def sql(self, statement):
        self.statements.append(statement)


class WebhookSilverJobTests(unittest.TestCase):
    def test_classifies_promoted_and_unmodeled_event_types(self):
        self.assertEqual(job.event_family("workflow_job"), "actions")
        self.assertEqual(job.event_family("push"), "pushes")
        self.assertEqual(job.event_family("pull_request"), "pull_requests")
        self.assertEqual(job.event_family("secret_scanning_alert"), "security_alerts")
        self.assertEqual(job.event_family("team"), "organization_activity")
        self.assertEqual(job.event_family("fork"), "other")

    def test_defines_every_planned_event_family_table(self):
        self.assertEqual(
            set(job.FAMILY_EVENT_TYPES),
            {
                "actions_workflow_runs",
                "actions_workflow_jobs",
                "push_events",
                "pull_requests",
                "issues",
                "security_alerts",
                "code_scanning_analyses",
                "organization_activity",
            },
        )
        self.assertTrue(set(job.FAMILY_EVENT_TYPES) < set(job.TABLE_DEFINITIONS))

    def test_defines_push_events_at_delivery_grain(self):
        definition = job.TABLE_DEFINITIONS["push_events"]
        columns = dict(definition["columns"])

        self.assertEqual(job.FAMILY_EVENT_TYPES["push_events"], ("push",))
        self.assertEqual(definition["partition_column"], "received_at")
        self.assertEqual(columns["delivery_id"], "string")
        self.assertEqual(columns["ref"], "string")
        self.assertEqual(columns["before_sha"], "string")
        self.assertEqual(columns["after_sha"], "string")
        self.assertEqual(columns["forced"], "boolean")
        self.assertEqual(columns["head_commit_timestamp"], "timestamp")
        self.assertEqual(columns["commit_count"], "bigint")
        self.assertEqual(columns["distinct_commit_count"], "bigint")

    def test_selects_event_specific_timestamp_paths(self):
        self.assertEqual(
            job.event_timestamp_paths("workflow_job"),
            (
                "$.workflow_job.completed_at",
                "$.workflow_job.started_at",
                "$.workflow_job.created_at",
            ),
        )
        self.assertEqual(job.event_timestamp_paths("fork"), job.DEFAULT_TIMESTAMP_PATHS)

    def test_promotes_issue_relationship_deliveries_without_requiring_a_related_issue(self):
        self.assertEqual(job.event_family("issue_relates_to"), "issues")
        self.assertIn("issue_relates_to", job.FAMILY_EVENT_TYPES["issues"])
        self.assertEqual(
            job.event_timestamp_paths("issue_relates_to"),
            ("$.issue.updated_at", "$.issue.created_at"),
        )
        functions = MagicMock()
        functions.length.return_value = 1

        job._family_frame(Mock(), "issues", functions)

        for path in (
            "$.issue_id",
            "$.related_issue_id",
            "$.issue_field",
            "$.issue_field_value",
            "$.changes",
        ):
            functions.get_json_object.assert_any_call("raw_payload", path)

    def test_extracts_dependabot_dependency_version_without_defaulting_missing_values(self):
        functions = MagicMock()
        functions.length.return_value = 1

        job._family_frame(Mock(), "security_alerts", functions)

        functions.get_json_object.assert_any_call(
            "raw_payload", "$.alert.dependency.version_requirement"
        )

    def test_promotes_code_scanning_analysis_deliveries(self):
        self.assertEqual(
            job.event_family("code_scanning_analysis"), "code_scanning_analyses"
        )
        functions = MagicMock()
        functions.length.return_value = 1

        job._family_frame(Mock(), "code_scanning_analyses", functions)

        for path in (
            "$.code_scanning_analysis.sarif_id",
            "$.code_scanning_analysis.conclusion",
            "$.code_scanning_analysis.tools",
            "$.code_scanning_analysis.workflow_run.id",
            "$.code_scanning_analysis.failure.errors",
        ):
            functions.get_json_object.assert_any_call("raw_payload", path)

    def test_promotes_public_monitoring_alerts_without_reusing_creation_time(self):
        event_type = "secret_scanning_public_monitoring_alert"
        self.assertEqual(job.event_family(event_type), "security_alerts")
        self.assertIn(event_type, job.FAMILY_EVENT_TYPES["security_alerts"])
        self.assertEqual(
            job.event_timestamp_paths(event_type), job.DEFAULT_TIMESTAMP_PATHS
        )
        functions = MagicMock()
        functions.length.return_value = 1

        job._family_frame(Mock(), "security_alerts", functions)

        functions.get_json_object.assert_any_call("raw_payload", "$.alert.validity")

    def test_promotes_issue_status_from_change_and_issue_objects(self):
        columns = dict(job.TABLE_DEFINITIONS["issues"]["columns"])
        self.assertEqual(columns["issue_status_id"], "bigint")
        functions = MagicMock()
        functions.length.return_value = 1

        job._family_frame(Mock(), "issues", functions)

        for field in ("id", "name", "category"):
            for prefix in ("$.status", "$.issue.status"):
                functions.get_json_object.assert_any_call(
                    "raw_payload", f"{prefix}.{field}"
                )

    def test_upgrades_existing_webhook_tables_once_and_preserves_unknown_columns(self):
        spark = Mock()
        existing = [
            name for name, _ in job.TABLE_DEFINITIONS["issues"]["columns"]
            if name != "related_issue_id"
        ] + ["future_column"]
        spark.table.return_value.columns = existing
        location = "s3://example/silver/webhooks/issues/"

        job.ensure_table(spark, "silver_dev", "issues", location)
        spark.table.return_value.columns = existing + ["related_issue_id"]
        job.ensure_table(spark, "silver_dev", "issues", location)

        create = job.create_table_sql("silver_dev", "issues", location)
        self.assertEqual(
            spark.sql.call_args_list,
            [
                call(create),
                call(
                    "ALTER TABLE `glue_catalog`.`silver_dev`.`issues`"
                    " ADD COLUMNS (`related_issue_id` bigint)"
                ),
                call(create),
            ],
        )

    def test_accepts_a_bounded_backfill_window(self):
        arguments = job.parse_job_arguments(
            self._required_arguments()
            + [
                "--start_date",
                "2026-08-01",
                "--end_date",
                "2026-08-31",
                "--job-bookmark-option",
                "job-bookmark-disable",
            ]
        )

        self.assertEqual(arguments.start_date, "2026-08-01")
        self.assertEqual(arguments.end_date, "2026-08-31")

    def test_rejects_an_incomplete_backfill_window(self):
        with self.assertRaises(SystemExit):
            job.parse_job_arguments(
                self._required_arguments() + ["--start_date", "2026-08-01"]
            )

    def test_rejects_a_reversed_backfill_window(self):
        with self.assertRaises(SystemExit):
            job.parse_job_arguments(
                self._required_arguments()
                + [
                    "--start_date",
                    "2026-09-01",
                    "--end_date",
                    "2026-08-01",
                    "--job-bookmark-option",
                    "job-bookmark-disable",
                ]
            )

    def test_rejects_a_bookmarked_calendar_backfill(self):
        with self.assertRaises(SystemExit):
            job.parse_job_arguments(
                self._required_arguments()
                + ["--start_date", "2026-08-01", "--end_date", "2026-08-31"]
            )

    def test_builds_one_bronze_path_per_backfill_day(self):
        arguments = Namespace(
            bronze_path="s3://example/bronze/webhooks/",
            start_date="2026-08-31",
            end_date="2026-09-01",
        )

        self.assertEqual(
            job.source_paths(arguments),
            [
                "s3://example/bronze/webhooks/year=2026/month=08/day=31/",
                "s3://example/bronze/webhooks/year=2026/month=09/day=01/",
            ],
        )

    def test_filters_empty_source_prefixes_before_starting_spark_read(self):
        paths = [
            "s3://example/bronze/webhooks/year=2026/month=08/day=31/",
            "s3://example/bronze/webhooks/year=2026/month=09/day=01/",
        ]
        s3 = FakeS3({"bronze/webhooks/year=2026/month=09/day=01/"})

        self.assertEqual(job.paths_with_objects(paths, s3), [paths[1]])
        self.assertEqual(s3.requests[0]["Bucket"], "example")
        self.assertEqual(s3.requests[0]["MaxKeys"], 1)

    def test_configures_source_metadata_and_partition_discovery(self):
        arguments = Namespace(bronze_path="s3://example/bronze/webhooks/")
        paths = ["s3://example/bronze/webhooks/year=2026/month=09/day=04/"]

        options = job.source_read_options(arguments, paths)

        self.assertEqual(options["connection_options"]["paths"], paths)
        self.assertEqual(
            options["connection_options"]["basePath"],
            "s3://example/bronze/webhooks/",
        )
        self.assertEqual(options["connection_options"]["mergeSchema"], "true")
        self.assertEqual(
            options["format_options"],
            {
                "attachFilename": job.BRONZE_FILENAME_COLUMN,
                "attachTimestamp": job.BRONZE_MODIFIED_AT_COLUMN,
            },
        )

    def test_extracts_partition_values_from_a_bounded_source_path(self):
        self.assertEqual(
            job.partition_values_from_path(
                "s3://example/bronze/webhooks/year=2026/month=09/day=04/"
            ),
            ("2026", "09", "04"),
        )
        self.assertIsNone(
            job.partition_values_from_path("s3://example/bronze/webhooks/")
        )

    def test_generates_iceberg_v2_ddl_with_a_dedicated_location(self):
        statement = job.create_table_sql(
            "github_webhooks_silver_dev",
            "pull_requests",
            "s3://example/silver/webhooks/pull_requests/",
        )

        self.assertIn("USING iceberg", statement)
        self.assertIn("PARTITIONED BY (days(`received_at`))", statement)
        self.assertIn("'format-version'='2'", statement)
        self.assertIn("s3://example/silver/webhooks/pull_requests/", statement)

    def test_generates_an_explicit_delivery_id_merge(self):
        statement = job.merge_sql(
            "github_webhooks_silver_dev",
            "issues",
            "incoming_issues",
            "delivery_id",
        )

        self.assertIn("ON target.`delivery_id` = source.`delivery_id`", statement)
        self.assertIn("WHEN MATCHED THEN UPDATE SET", statement)
        self.assertIn("WHEN NOT MATCHED THEN INSERT", statement)

    def test_materializes_nondeterministic_lineage_before_merge(self):
        frame = FakeMergeFrame()
        spark = FakeSpark()

        job._merge_frame(
            frame,
            spark,
            "github_webhooks_silver_dev",
            "events",
            "delivery_id",
        )

        self.assertTrue(frame.checkpoint_eager)
        self.assertEqual(frame.view_name, spark.catalog.dropped_views[0])
        self.assertTrue(frame.unpersisted)
        self.assertIn("MERGE INTO", spark.statements[0])

    @staticmethod
    def _required_arguments():
        return [
            "--JOB_NAME",
            "test-job",
            "--environment",
            "dev",
            "--bronze_path",
            "s3://example/bronze/webhooks/",
            "--silver_database",
            "github_webhooks_silver_dev",
            "--warehouse_path",
            "s3://example/silver/webhooks/",
            "--quarantine_path",
            "s3://example/quarantine/webhooks/",
        ]


if __name__ == "__main__":
    unittest.main()