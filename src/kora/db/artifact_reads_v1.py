ARTIFACT_READS_REVISION = "artifact_reads_0039"
ARTIFACT_RUN_STATUS_INDEX = "ix_artifact_version_run_status_id"
ARTIFACT_LINEAGE_DOWNSTREAM_INDEX = "ix_artifact_lineage_consumed_input_artifact"
ARTIFACT_READS_INDEXES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (ARTIFACT_RUN_STATUS_INDEX, "artifact_version", ("run_id", "status", "id")),
    (
        ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
        "artifact_lineage",
        ("consumed_artifact_version_id", "input_name", "artifact_version_id"),
    ),
)
