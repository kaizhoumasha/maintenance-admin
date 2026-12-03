\set ON_ERROR_STOP on

-- PostgreSQL-only cleanup for coarse-sorting integration history.
-- Run with: psql "$DATABASE_URL" -f scripts/cleanup_coarse_sorting.sql
-- Review the counts printed by the preflight query before removing the BEGIN/ROLLBACK guard.

BEGIN;

CREATE TEMP TABLE coarse_cleanup_jobs (id text PRIMARY KEY) ON COMMIT DROP;
CREATE TEMP TABLE coarse_cleanup_actions (id text PRIMARY KEY) ON COMMIT DROP;
CREATE TEMP TABLE coarse_cleanup_messages (id bigint PRIMARY KEY) ON COMMIT DROP;
CREATE TEMP TABLE coarse_cleanup_commands (command_code text PRIMARY KEY) ON COMMIT DROP;
CREATE TEMP TABLE coarse_cleanup_receipts (receipt_id bigint PRIMARY KEY) ON COMMIT DROP;
CREATE TEMP TABLE coarse_cleanup_transport (transport_task_id text PRIMARY KEY) ON COMMIT DROP;
CREATE TEMP TABLE coarse_cleanup_exchanges (id uuid PRIMARY KEY) ON COMMIT DROP;

INSERT INTO coarse_cleanup_jobs
SELECT id FROM enterprise_backend.coarse_sorting_job;

INSERT INTO coarse_cleanup_actions
SELECT id FROM enterprise_backend.coarse_sorting_action;

INSERT INTO coarse_cleanup_messages
SELECT id
FROM enterprise_backend.reliable_message
WHERE operation ILIKE 'inbound.coarse_sorting.%'
   OR business_key IN (SELECT id FROM coarse_cleanup_jobs)
   OR scope_owner = 'coarse_sorting';

INSERT INTO coarse_cleanup_commands
SELECT command_code
FROM enterprise_backend.ecs_command
WHERE owner_domain = 'coarse_sorting'
   OR command_code IN (
       SELECT command_code
       FROM enterprise_backend.coarse_sorting_action
       WHERE command_code IS NOT NULL
   );

INSERT INTO coarse_cleanup_receipts
SELECT receipt_id
FROM enterprise_backend.callback_receipt
WHERE owner_domain = 'coarse_sorting'
   OR receipt_id IN (
       SELECT receipt_id
       FROM enterprise_backend.coarse_sorting_job
       WHERE receipt_id IS NOT NULL
   );

INSERT INTO coarse_cleanup_transport
SELECT transport_task_id
FROM enterprise_backend.transport_task
WHERE owner_domain = 'coarse_sorting'
   OR transport_task_id IN (
       SELECT transport_task_id
       FROM enterprise_backend.rack_dispatch_action
       WHERE transport_task_id IS NOT NULL
   )
   OR transport_task_id IN (
       SELECT transport_task_id
       FROM enterprise_backend.coarse_sorting_action
       WHERE transport_task_id IS NOT NULL
   );

INSERT INTO coarse_cleanup_exchanges
SELECT id
FROM enterprise_backend.integration_exchange
WHERE owner_domain = 'coarse_sorting'
   OR operation_name ILIKE '%coarse_sorting%'
   OR message_id IN (SELECT id FROM coarse_cleanup_messages)
   OR command_code IN (SELECT command_code FROM coarse_cleanup_commands)
   OR transport_task_id IN (SELECT transport_task_id FROM coarse_cleanup_transport)
   OR receipt_id IN (SELECT receipt_id FROM coarse_cleanup_receipts);

SELECT
    (SELECT count(*) FROM coarse_cleanup_jobs) AS coarse_jobs,
    (SELECT count(*) FROM coarse_cleanup_actions) AS coarse_actions,
    (SELECT count(*) FROM coarse_cleanup_messages) AS reliable_messages,
    (SELECT count(*) FROM coarse_cleanup_commands) AS ecs_commands,
    (SELECT count(*) FROM coarse_cleanup_receipts) AS callback_receipts,
    (SELECT count(*) FROM coarse_cleanup_transport) AS transport_tasks,
    (SELECT count(*) FROM coarse_cleanup_exchanges) AS integration_exchanges;

-- Dependent evidence and execution rows first.
DELETE FROM enterprise_backend.http_projection_pending
WHERE attempt_id IN (
    SELECT id FROM enterprise_backend.reliable_delivery_attempt
    WHERE message_id IN (SELECT id FROM coarse_cleanup_messages)
);

DELETE FROM enterprise_backend.ecs_result_evidence
WHERE command_code IN (SELECT command_code FROM coarse_cleanup_commands);

DELETE FROM enterprise_backend.ecs_send_evidence
WHERE command_code IN (SELECT command_code FROM coarse_cleanup_commands);

DELETE FROM enterprise_backend.ecs_http_exchange
WHERE command_code IN (SELECT command_code FROM coarse_cleanup_commands)
   OR receipt_id IN (SELECT receipt_id FROM coarse_cleanup_receipts);

DELETE FROM enterprise_backend.wms_http_exchange
WHERE operation ILIKE 'inbound.coarse_sorting.%'
   OR message_id IN (SELECT id FROM coarse_cleanup_messages);

DELETE FROM enterprise_backend.transport_http_exchange
WHERE transport_task_id IN (SELECT transport_task_id FROM coarse_cleanup_transport);

DELETE FROM enterprise_backend.reliable_delivery_attempt
WHERE message_id IN (SELECT id FROM coarse_cleanup_messages);

DELETE FROM enterprise_backend.transport_task
WHERE transport_task_id IN (SELECT transport_task_id FROM coarse_cleanup_transport);

DELETE FROM enterprise_backend.callback_receipt
WHERE receipt_id IN (SELECT receipt_id FROM coarse_cleanup_receipts);

DELETE FROM enterprise_backend.ecs_command
WHERE command_code IN (SELECT command_code FROM coarse_cleanup_commands);

DELETE FROM enterprise_backend.reliable_message
WHERE id IN (SELECT id FROM coarse_cleanup_messages);

DELETE FROM enterprise_backend.rack_dispatch_action
WHERE job_id IN (
    SELECT id
    FROM enterprise_backend.rack_dispatch_job
    WHERE owner_domain = 'coarse_sorting'
       OR id IN (SELECT rack_job_id FROM enterprise_backend.coarse_sorting_action WHERE rack_job_id IS NOT NULL)
);

DELETE FROM enterprise_backend.rack_dispatch_job
WHERE owner_domain = 'coarse_sorting';

DELETE FROM enterprise_backend.coarse_sorting_action;
DELETE FROM enterprise_backend.coarse_sorting_job;
DELETE FROM enterprise_backend.coarse_sorting_mock_round;
DELETE FROM enterprise_backend.coarse_sorting_rack_preparation;

-- Canonical integration history is retired on current deployments. Delete only
-- rows whose exchange identity was captured above when those tables still exist.
DELETE FROM enterprise_backend.integration_reference
WHERE exchange_id IN (SELECT id FROM coarse_cleanup_exchanges);

DELETE FROM enterprise_backend.integration_record
WHERE exchange_id IN (SELECT id FROM coarse_cleanup_exchanges);

DELETE FROM enterprise_backend.integration_exchange
WHERE id IN (SELECT id FROM coarse_cleanup_exchanges);

-- Final assertions. Any remaining coarse runtime identity aborts the transaction.
DO $$
DECLARE
    remaining bigint;
BEGIN
    SELECT COALESCE(SUM(n), 0)
    INTO remaining
    FROM (
        SELECT count(*) AS n FROM enterprise_backend.coarse_sorting_job
        UNION ALL SELECT count(*) FROM enterprise_backend.coarse_sorting_action
        UNION ALL SELECT count(*) FROM enterprise_backend.coarse_sorting_rack_preparation
        UNION ALL SELECT count(*) FROM enterprise_backend.ecs_command WHERE owner_domain = 'coarse_sorting'
        UNION ALL SELECT count(*) FROM enterprise_backend.callback_receipt WHERE owner_domain = 'coarse_sorting'
        UNION ALL SELECT count(*) FROM enterprise_backend.reliable_message WHERE operation ILIKE 'inbound.coarse_sorting.%'
        UNION ALL SELECT count(*) FROM enterprise_backend.wms_http_exchange WHERE operation ILIKE 'inbound.coarse_sorting.%'
        UNION ALL SELECT count(*) FROM enterprise_backend.rack_dispatch_job WHERE owner_domain = 'coarse_sorting'
    ) counts;

    IF remaining <> 0 THEN
        RAISE EXCEPTION 'coarse sorting runtime history remains: % rows', remaining;
    END IF;
END
$$;

COMMIT;
