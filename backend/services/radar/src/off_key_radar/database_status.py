"""Status and fencing statements RADAR runs against shared service rows."""

from sqlalchemy import text

# A failed or ended Run fences its service: no admission, no status publication.
TERMINAL_RUN = "(status = 'failed' OR ended_at IS NOT NULL)"

TERMINAL_RUN_EXISTS = text(
    "SELECT EXISTS (SELECT 1 FROM monitoring_pipeline_runs "
    f"WHERE service_id = :service_id AND {TERMINAL_RUN})"
)

LOCK_SERVICE_ROW = text(
    "SELECT id FROM services WHERE id = :service_id FOR NO KEY UPDATE"
)

# A service has at most one run. A graph launch need not carry its run ID.
FAIL_PIPELINE_RUN = text(
    "UPDATE monitoring_pipeline_runs SET status = 'failed', "
    "error = :error, ended_at = now(), final_status = CAST(:status AS jsonb) "
    "WHERE service_id = :service_id "
    "AND (CAST(:run_id AS text) IS NULL OR id = :run_id) "
    "AND ended_at IS NULL AND status IN ('reserved', 'starting', 'running') "
    "RETURNING id"
)

RUNNING_INTENT = "(desired_state = 'running' AND stop_requested_at IS NULL)"

# A component graph may have no run row. Record its failure and stop together.
FAIL_SERVICE_STATUS = text(
    "UPDATE services SET operational_stage = 'failed', "
    "operational_status = CAST(:status AS jsonb), operational_updated_at = now(), "
    "desired_state = 'stopped', stop_requested_at = now(), stop_reason = 'run_failed', "
    "lifecycle_version = lifecycle_version + 1 "
    f"WHERE id = :service_id AND {RUNNING_INTENT}"
)

STOP_REQUESTED = text(
    f"SELECT NOT {RUNNING_INTENT} FROM services WHERE id = :service_id"
)

# Heartbeat receipt evidence and checkpoint fencing in one atomic status write.

HEARTBEAT_UPDATE = text(
    """
    UPDATE services
    SET operational_stage = :stage,
        operational_status = CAST(:status_payload AS jsonb) ||
            CASE WHEN :stage NOT IN ('failed', 'stopped') THEN
                jsonb_build_object('first_heartbeat_at', COALESCE(
                    NULLIF(operational_status->'first_heartbeat_at', 'null'::jsonb),
                    to_jsonb(clock_timestamp())
                ))
            ELSE '{}'::jsonb END,
        operational_updated_at = :updated_at
    WHERE id = :service_id
        AND ((:stage IN ('failed', 'stopped') AND stop_requested_at IS NOT NULL
            AND stop_reason IS DISTINCT FROM 'run_failed') OR """
    + RUNNING_INTENT
    + """)
        AND (NOT :managed OR EXISTS (
            SELECT 1 FROM radar_runtime_checkpoints
            WHERE service_id = :service_id
                AND signature IN (:signature, :pending_signature)
        ))
"""
)
