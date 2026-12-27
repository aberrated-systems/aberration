ALTER TABLE services
    ADD COLUMN stop_reason text,
    ADD CONSTRAINT ck_services_stop_reason CHECK (
        stop_reason IS NULL OR (
            desired_state = 'stopped' AND stop_requested_at IS NOT NULL
            AND stop_reason IN ('collection_changed', 'run_failed', 'worker_exited')
        )
    );
