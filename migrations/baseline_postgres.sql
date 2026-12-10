--
-- PostgreSQL database dump
--

\restrict ibxuW34c4gI8BFJJnMMzwG26CRBjKvH9NMZLMCO1mbMqTtEc6FLHsmUUiNEickV

-- Dumped from database version 17.10
-- Dumped by pg_dump version 17.10

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: timescaledb; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS timescaledb WITH SCHEMA public;


--
-- Name: EXTENSION timescaledb; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION timescaledb IS 'Enables scalable inserts and complex queries for time-series data (Community Edition)';


--
-- Name: enterprise_backend; Type: SCHEMA; Schema: -; Owner: -
--

CREATE SCHEMA enterprise_backend;


--
-- Name: capture_stopped_dispatch(); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.capture_stopped_dispatch() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
            BEGIN
                IF OLD.status <> 'SENDING' THEN
                    NEW.lease_not_started := true;
                ELSIF OLD.lease_not_started IS FALSE THEN
                    NEW.scope_stopped_lease_id := OLD.lease_id;
                    NEW.delivery_uncertain := true;
                END IF;
                RETURN NEW;
            END;
            $$;


--
-- Name: enqueue_http_projection(); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.enqueue_http_projection() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
            BEGIN
                INSERT INTO enterprise_backend.http_projection_pending (attempt_id) VALUES (NEW.id)
                ON CONFLICT (attempt_id) DO NOTHING;
                RETURN NEW;
            END;
            $$;


--
-- Name: fence_reliable_dispatch(); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.fence_reliable_dispatch() RETURNS trigger
    LANGUAGE plpgsql
    AS $_$
            DECLARE exhausted boolean;
            BEGIN
                IF 
        NEW.protocol = 'wms-transport' AND EXISTS (
            SELECT 1
            FROM enterprise_backend.reliable_message m
            JOIN enterprise_backend.transport_task t
                ON t.transport_task_id = m.business_key
                AND t.submission_exchange_id = NEW.exchange_id
                AND t.operation_id = NEW.operation_id
            WHERE m.id = NEW.message_id AND m.status = 'SENDING' AND m.lease_id = NEW.lease_id
              AND m.budget_checked_lease_id IS DISTINCT FROM NEW.lease_id
              AND t.owner_domain = 'xray' AND t.kind = 'RACK_MOVE' AND t.frozen->'source'->>'kind' = 'RACK'
        )
     THEN
                    RAISE check_violation USING MESSAGE = 'rack entry requires a guarded sender';
                END IF;
                IF has_table_privilege(
                    to_regclass('enterprise_backend.integration_record'), 'SELECT'
                ) THEN
                    exhausted := 
        EXISTS (
            SELECT 1
            FROM enterprise_backend.reliable_message m
            JOIN enterprise_backend.reliable_delivery_attempt a ON a.message_id = m.id
            LEFT JOIN enterprise_backend.reliable_retry_budget p
                ON p.target = m.target AND p.protocol = m.protocol
            WHERE m.id = NEW.message_id AND m.status = 'SENDING' AND m.lease_id = NEW.lease_id
              AND m.scope_owner IS NOT NULL AND m.delivery_snapshot IS NULL
              AND (CASE WHEN p.target IS NULL THEN m.dispatch_retry_limit ELSE p.retry_limit END) IS NOT NULL
              AND m.budget_checked_lease_id IS DISTINCT FROM NEW.lease_id
              AND NOT EXISTS (
            SELECT 1 FROM enterprise_backend.integration_record opening
            WHERE opening.exchange_id = m.exchange_id
              AND opening.parent_record_id = m.request_record_id
              AND opening.record_kind = 'SEND_ATTEMPT_OPENED' AND opening.direction = 'OUTBOUND'
              AND opening.attempt_id <> NEW.lease_id
              AND NOT EXISTS (
                  SELECT 1 FROM enterprise_backend.reliable_delivery_attempt original
                  WHERE original.message_id = m.id AND original.id = opening.id
                    AND original.lease_id = opening.attempt_id
              )
        )
            GROUP BY m.id, p.target, p.retry_limit
            HAVING count(*) >= coalesce(m.dispatch_attempt_count, 0)
              AND (count(*) >= m.attempts - m.undispatched_attempts OR (
            NEW.request_wire IS NULL
            AND count(*) FILTER (WHERE EXISTS (
            SELECT 1 FROM enterprise_backend.integration_record o
            WHERE o.id = a.id AND o.exchange_id = a.exchange_id AND o.attempt_id = a.lease_id
              AND o.parent_record_id = a.request_record_id AND o.occurred_at = a.started_at
              AND o.record_kind = 'SEND_ATTEMPT_OPENED' AND o.direction = 'OUTBOUND'
        )) = count(*)
        ))
              AND (m.dispatch_started_at IS NULL
                  OR count(*) FILTER (WHERE a.started_at = m.dispatch_started_at) > 0)
              AND count(*) FILTER (WHERE (
        a.exchange_id = NEW.exchange_id AND a.request_record_id = NEW.request_record_id
        AND a.operation = NEW.operation AND a.operation_id = NEW.operation_id
        AND a.protocol = NEW.protocol AND a.finished_at IS NOT NULL
        AND a.business_key IS NOT DISTINCT FROM m.business_key
        AND ((a.request_wire = m.frozen_request_wire OR (a.request_wire IS NULL AND EXISTS (
            SELECT 1 FROM enterprise_backend.integration_record o
            WHERE o.id = a.id AND o.exchange_id = a.exchange_id AND o.attempt_id = a.lease_id
              AND o.parent_record_id = a.request_record_id AND o.occurred_at = a.started_at
              AND o.record_kind = 'SEND_ATTEMPT_OPENED' AND o.direction = 'OUTBOUND'
        ))))
        AND (
            (a.attempt_state = 'NOT_SENT' AND a.response_state IS NULL
                AND a.response_record_id IS NULL)
            OR (a.response_state = 'RESPONSE_OBSERVED'
                AND a.response_record_id IS NOT NULL AND ((
        a.response_verdict = 'NOT_RECEIVED'
        AND 
        (
            json_typeof(enterprise_backend.reliable_dispatch_reply(a.response_wire)->'operation_id') = 'string'
            AND json_typeof(enterprise_backend.reliable_dispatch_reply(a.response_wire)->'timestamp') = 'number'
            AND CASE WHEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'timestamp') ~ '^(-?0|[1-9][0-9]{0,18})$'
                THEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'timestamp')::numeric <= 9223372036854775807 ELSE false END
            AND json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')) = 'object'
        ) AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'operation_id') = a.operation_id
        AND (
            (a.protocol = 'wms-transport' AND ((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->>'transport_task_id') = a.business_key
                AND a.response_http_status = 503 AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'code') = 'UNAVAILABLE')
            OR (a.protocol IN ('wms-decisions', 'wms-facts') AND (SELECT count(*) FROM json_object_keys(enterprise_backend.reliable_dispatch_reply(a.response_wire))) = 4 AND (
                (a.response_http_status = 503 AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'code') = 'UNAVAILABLE' AND (SELECT count(*) FROM json_object_keys(CASE WHEN json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')) = 'object' THEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data') ELSE '{}'::json END)) = 0)
                OR (a.response_http_status = 429 AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'code') = 'BUSY' AND (SELECT count(*) FROM json_object_keys(CASE WHEN json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')) = 'object' THEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data') ELSE '{}'::json END)) = 1 AND (
            json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->'retry_after_ms') = 'number'
            AND CASE WHEN ((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->>'retry_after_ms') ~ '^[1-9][0-9]{0,4}$'
                THEN ((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->>'retry_after_ms')::integer <= 60000 ELSE false END
        ))
            ))
        )
    
    ) OR (a.response_wire IS NULL
          AND (a.response_verdict IS NULL OR a.response_verdict = 'NOT_RECEIVED') AND EXISTS (
            SELECT 1 FROM enterprise_backend.integration_record r
            WHERE r.id = a.response_record_id AND r.exchange_id = a.exchange_id
              AND r.attempt_id = a.lease_id AND r.record_kind = 'HTTP_RESPONSE_OBSERVED'
              AND r.direction = 'INBOUND' AND r.network_state = 'HTTP_RESPONSE_COMPLETE'
              AND r.protocol_verdict = 'NOT_RECEIVED' AND r.raw_body IS NOT NULL
              AND r.body_state IN ('FULL', 'LEGACY_REENCODED')
              AND r.stored_bytes = length(r.raw_body)
              AND encode(sha256(r.raw_body), 'hex') = r.body_sha256
              AND 
        (
            json_typeof(enterprise_backend.reliable_dispatch_reply(r.raw_body)->'operation_id') = 'string'
            AND json_typeof(enterprise_backend.reliable_dispatch_reply(r.raw_body)->'timestamp') = 'number'
            AND CASE WHEN (enterprise_backend.reliable_dispatch_reply(r.raw_body)->>'timestamp') ~ '^(-?0|[1-9][0-9]{0,18})$'
                THEN (enterprise_backend.reliable_dispatch_reply(r.raw_body)->>'timestamp')::numeric <= 9223372036854775807 ELSE false END
            AND json_typeof((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')) = 'object'
        ) AND (enterprise_backend.reliable_dispatch_reply(r.raw_body)->>'operation_id') = a.operation_id
        AND (
            (a.protocol = 'wms-transport' AND ((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')->>'transport_task_id') = a.business_key
                AND r.http_status = 503 AND (enterprise_backend.reliable_dispatch_reply(r.raw_body)->>'code') = 'UNAVAILABLE')
            OR (a.protocol IN ('wms-decisions', 'wms-facts') AND (SELECT count(*) FROM json_object_keys(enterprise_backend.reliable_dispatch_reply(r.raw_body))) = 4 AND (
                (r.http_status = 503 AND (enterprise_backend.reliable_dispatch_reply(r.raw_body)->>'code') = 'UNAVAILABLE' AND (SELECT count(*) FROM json_object_keys(CASE WHEN json_typeof((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')) = 'object' THEN (enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data') ELSE '{}'::json END)) = 0)
                OR (r.http_status = 429 AND (enterprise_backend.reliable_dispatch_reply(r.raw_body)->>'code') = 'BUSY' AND (SELECT count(*) FROM json_object_keys(CASE WHEN json_typeof((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')) = 'object' THEN (enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data') ELSE '{}'::json END)) = 1 AND (
            json_typeof((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')->'retry_after_ms') = 'number'
            AND CASE WHEN ((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')->>'retry_after_ms') ~ '^[1-9][0-9]{0,4}$'
                THEN ((enterprise_backend.reliable_dispatch_reply(r.raw_body)->'data')->>'retry_after_ms')::integer <= 60000 ELSE false END
        ))
            ))
        )
    
              AND r.body_record_id IS NULL
              AND EXISTS (
            SELECT 1 FROM enterprise_backend.integration_record o
            WHERE o.id = a.id AND o.exchange_id = a.exchange_id AND o.attempt_id = a.lease_id
              AND o.parent_record_id = a.request_record_id AND o.occurred_at = a.started_at
              AND o.record_kind = 'SEND_ATTEMPT_OPENED' AND o.direction = 'OUTBOUND'
        )
        ))))
        )
    ) IS NOT TRUE) = 0
              AND count(*) FILTER (WHERE a.counts_toward_retry_budget) >= (CASE WHEN p.target IS NULL THEN m.dispatch_retry_limit ELSE p.retry_limit END)
        )
    ;
                ELSE
                    exhausted := 
        EXISTS (
            SELECT 1
            FROM enterprise_backend.reliable_message m
            JOIN enterprise_backend.reliable_delivery_attempt a ON a.message_id = m.id
            LEFT JOIN enterprise_backend.reliable_retry_budget p
                ON p.target = m.target AND p.protocol = m.protocol
            WHERE m.id = NEW.message_id AND m.status = 'SENDING' AND m.lease_id = NEW.lease_id
              AND m.scope_owner IS NOT NULL AND m.delivery_snapshot IS NULL
              AND (CASE WHEN p.target IS NULL THEN m.dispatch_retry_limit ELSE p.retry_limit END) IS NOT NULL
              AND m.budget_checked_lease_id IS DISTINCT FROM NEW.lease_id
              
            GROUP BY m.id, p.target, p.retry_limit
            HAVING count(*) >= coalesce(m.dispatch_attempt_count, 0)
              AND (count(*) >= m.attempts - m.undispatched_attempts )
              AND (m.dispatch_started_at IS NULL
                  OR count(*) FILTER (WHERE a.started_at = m.dispatch_started_at) > 0)
              AND count(*) FILTER (WHERE (
        a.exchange_id = NEW.exchange_id AND a.request_record_id = NEW.request_record_id
        AND a.operation = NEW.operation AND a.operation_id = NEW.operation_id
        AND a.protocol = NEW.protocol AND a.finished_at IS NOT NULL
        AND a.business_key IS NOT DISTINCT FROM m.business_key
        AND (a.request_wire = m.frozen_request_wire)
        AND (
            (a.attempt_state = 'NOT_SENT' AND a.response_state IS NULL
                AND a.response_record_id IS NULL)
            OR (a.response_state = 'RESPONSE_OBSERVED'
                AND a.response_record_id IS NOT NULL AND (
        a.response_verdict = 'NOT_RECEIVED'
        AND 
        (
            json_typeof(enterprise_backend.reliable_dispatch_reply(a.response_wire)->'operation_id') = 'string'
            AND json_typeof(enterprise_backend.reliable_dispatch_reply(a.response_wire)->'timestamp') = 'number'
            AND CASE WHEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'timestamp') ~ '^(-?0|[1-9][0-9]{0,18})$'
                THEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'timestamp')::numeric <= 9223372036854775807 ELSE false END
            AND json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')) = 'object'
        ) AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'operation_id') = a.operation_id
        AND (
            (a.protocol = 'wms-transport' AND ((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->>'transport_task_id') = a.business_key
                AND a.response_http_status = 503 AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'code') = 'UNAVAILABLE')
            OR (a.protocol IN ('wms-decisions', 'wms-facts') AND (SELECT count(*) FROM json_object_keys(enterprise_backend.reliable_dispatch_reply(a.response_wire))) = 4 AND (
                (a.response_http_status = 503 AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'code') = 'UNAVAILABLE' AND (SELECT count(*) FROM json_object_keys(CASE WHEN json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')) = 'object' THEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data') ELSE '{}'::json END)) = 0)
                OR (a.response_http_status = 429 AND (enterprise_backend.reliable_dispatch_reply(a.response_wire)->>'code') = 'BUSY' AND (SELECT count(*) FROM json_object_keys(CASE WHEN json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')) = 'object' THEN (enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data') ELSE '{}'::json END)) = 1 AND (
            json_typeof((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->'retry_after_ms') = 'number'
            AND CASE WHEN ((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->>'retry_after_ms') ~ '^[1-9][0-9]{0,4}$'
                THEN ((enterprise_backend.reliable_dispatch_reply(a.response_wire)->'data')->>'retry_after_ms')::integer <= 60000 ELSE false END
        ))
            ))
        )
    
    ))
        )
    ) IS NOT TRUE) = 0
              AND count(*) FILTER (WHERE a.counts_toward_retry_budget) >= (CASE WHEN p.target IS NULL THEN m.dispatch_retry_limit ELSE p.retry_limit END)
        )
    ;
                END IF;
                IF exhausted THEN
                    RAISE check_violation USING MESSAGE = 'scoped retry budget exhausted';
                END IF;
                RETURN NEW;
            END;
            $_$;


--
-- Name: keep_reliable_settlement_evidence(); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.keep_reliable_settlement_evidence() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
            BEGIN
                IF OLD.status = 'SENDING' AND OLD.scope_owner IS NOT NULL
                    AND OLD.lease_not_started IS TRUE AND NEW.lease_id IS NULL
                    AND NEW.attempts = OLD.attempts + 1
                    AND NEW.undispatched_attempts = OLD.undispatched_attempts THEN
                    NEW.undispatched_attempts := OLD.undispatched_attempts + 1;
                END IF;
                IF OLD.status = 'STALLED' AND NEW.status = 'PENDING'
                    AND NEW.not_received_count = 0 THEN
                    NEW.settled_retry_budget := NULL;
                END IF;
                RETURN NEW;
            END;
            $$;


--
-- Name: reliable_dispatch_finite(text); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.reliable_dispatch_finite(number text) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE STRICT
    AS $_$
            DECLARE parts text[];
                    digits text;
                    exponent text;
            BEGIN
                IF number !~ '[.eE]' OR pg_input_is_valid(number, 'double precision') THEN
                    RETURN true;
                END IF;
                -- The native cast also rejects underflow, which the adapter rounds to zero.
                parts := regexp_match(number, '^(-?[0-9]+)(\.([0-9]+))?([eE]([+-]?[0-9]+))?$');
                digits := ltrim(ltrim(parts[1], '-') || coalesce(parts[3], ''), '0');
                IF digits = '' THEN
                    RETURN true;
                END IF;
                exponent := coalesce(parts[5], '0');
                IF length(ltrim(exponent, '+-0')) > 9 THEN
                    RETURN left(exponent, 1) = '-';
                END IF;
                RETURN length(digits) - length(coalesce(parts[3], '')) + exponent::integer < 309;
            END;
            $_$;


--
-- Name: reliable_dispatch_reply(bytea); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.reliable_dispatch_reply(wire bytea) RETURNS json
    LANGUAGE plpgsql IMMUTABLE STRICT
    AS $_$
            DECLARE body text;
            BEGIN
                body := convert_from(wire, 'UTF8');
                IF body IS NOT JSON OBJECT THEN
                    RETURN NULL;
                END IF;
                IF EXISTS (
                    SELECT 1 FROM regexp_matches(body,
                        $p$"([^"\\]|\\.)*"|(-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?)$p$, 'gs'
                    ) AS fragment(token)
                    WHERE NOT enterprise_backend.reliable_dispatch_finite(token[2])
                ) THEN
                    RETURN NULL;
                END IF;
                IF body IS NOT JSON OBJECT WITH UNIQUE KEYS THEN
                    -- Preserve ASCII identity fields when JSON strings contain escapes
                    -- PostgreSQL cannot represent as text. Reserve the marker injectively.
                    SELECT string_agg(
                        CASE
                            WHEN token[1] ~ $p$^\\u(000[01]|[dD][89a-fA-F][0-9a-fA-F]{2})$$p$
                            THEN $marker$\u0001$marker$ || lower(substr(token[1], 3))
                            ELSE token[1] END, '' ORDER BY position
                    )
                    INTO body
                    FROM regexp_matches(body,
                        $pattern$([^\\]+|\\u[dD][89a-bA-B][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|\\(u[0-9a-fA-F]{4}|.)|\\)$pattern$,
                        'gs'
                    ) WITH ORDINALITY AS fragment(token, position);
                    IF body IS NOT JSON OBJECT WITH UNIQUE KEYS THEN
                        RETURN NULL;
                    END IF;
                END IF;
                RETURN body::json;
            EXCEPTION WHEN data_exception THEN
                RETURN NULL;
            END;
            $_$;


--
-- Name: reset_resumed_retry_budget(); Type: FUNCTION; Schema: enterprise_backend; Owner: -
--

CREATE FUNCTION enterprise_backend.reset_resumed_retry_budget() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
            BEGIN
                UPDATE enterprise_backend.reliable_delivery_attempt
                SET counts_toward_retry_budget = false
                WHERE message_id = NEW.id AND counts_toward_retry_budget;
                RETURN NEW;
            END;
            $$;


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: alembic_version; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.alembic_version (
    version_num character varying(32) NOT NULL
);


--
-- Name: audit_logs; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.audit_logs (
    id integer NOT NULL,
    user_id integer,
    action character varying(255) NOT NULL,
    trace_id character varying(64) NOT NULL,
    user_agent character varying(255),
    ip character varying(45),
    resource_id integer,
    resource character varying(255),
    detail json,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: audit_logs_archive; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.audit_logs_archive (
    id integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    archived_at timestamp with time zone DEFAULT now() NOT NULL,
    user_id integer,
    action character varying(255) NOT NULL,
    trace_id character varying(64) NOT NULL,
    user_agent character varying(255),
    ip character varying(45),
    resource_id integer,
    resource character varying(255),
    detail json
);


--
-- Name: audit_logs_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.audit_logs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: audit_logs_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.audit_logs_id_seq OWNED BY enterprise_backend.audit_logs.id;


--
-- Name: bin_roller_bin_passage; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.bin_roller_bin_passage (
    scope_kind character varying NOT NULL,
    bin_code character varying,
    scan1_event_id bigint,
    scan1_visit_key character varying,
    scan2_event_id bigint,
    scan2_visit_key character varying,
    scan1_command_code character varying,
    scan1_consumed_result_id character varying,
    production_record_id character varying,
    release_command_code character varying,
    release_consumed_result_id character varying,
    id character varying NOT NULL,
    owner_domain character varying NOT NULL,
    work_line_id integer NOT NULL,
    scope_id character varying NOT NULL,
    revision bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    closed_at timestamp with time zone,
    close_reason character varying,
    CONSTRAINT bin_roller_bin_passage_closure_check CHECK ((((closed_at IS NULL) AND (close_reason IS NULL)) OR ((closed_at IS NOT NULL) AND (close_reason IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_passage_consumption_check CHECK ((((scan1_consumed_result_id IS NULL) OR (scan1_command_code IS NOT NULL)) AND ((release_consumed_result_id IS NULL) OR (release_command_code IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_passage_events_check CHECK ((((scan1_event_id IS NULL) = (scan1_visit_key IS NULL)) AND ((scan2_event_id IS NULL) = (scan2_visit_key IS NULL)) AND ((scan1_event_id IS NOT NULL) OR (scan2_event_id IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_passage_identity_check CHECK ((((scope_id)::text <> ''::text) AND (revision >= 0))),
    CONSTRAINT bin_roller_bin_passage_scope_kind_check CHECK (((scope_kind)::text = ANY ((ARRAY['TASK'::character varying, 'LINE'::character varying])::text[])))
);


--
-- Name: bin_roller_bin_return; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.bin_roller_bin_return (
    bin_code character varying,
    scan3_event_id bigint,
    scan3_visit_key character varying,
    scan3_command_code character varying,
    scan3_consumed_result_id character varying,
    first_scan4_event_id bigint,
    first_scan4_received_at timestamp with time zone,
    fifo_visit_key character varying,
    scan4_event_id bigint,
    scan4_visit_key character varying,
    scan4_command_code character varying,
    scan4_consumed_result_id character varying,
    is_current boolean DEFAULT true NOT NULL,
    return_state character varying DEFAULT 'OBSERVED'::character varying NOT NULL,
    selected_face_work_id character varying,
    selected_step_id character varying,
    transport_task_id character varying,
    client_request_id character varying,
    caller json,
    consumed_outcome_revision bigint,
    id character varying NOT NULL,
    owner_domain character varying NOT NULL,
    work_line_id integer NOT NULL,
    scope_id character varying NOT NULL,
    revision bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    closed_at timestamp with time zone,
    close_reason character varying,
    CONSTRAINT bin_roller_bin_return_closure_check CHECK ((((closed_at IS NULL) AND (close_reason IS NULL)) OR ((closed_at IS NOT NULL) AND (close_reason IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_return_consumption_check CHECK ((((scan3_consumed_result_id IS NULL) OR (scan3_command_code IS NOT NULL)) AND ((scan4_consumed_result_id IS NULL) OR (scan4_command_code IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_return_events_check CHECK ((((scan3_event_id IS NULL) = (scan3_visit_key IS NULL)) AND ((scan4_event_id IS NULL) = (scan4_visit_key IS NULL)) AND ((scan3_event_id IS NOT NULL) OR (scan4_event_id IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_return_fact_only_check CHECK (((closed_at IS NOT NULL) OR ((return_state)::text <> 'WAIT_FACT'::text) OR (selected_face_work_id IS NULL))),
    CONSTRAINT bin_roller_bin_return_fifo_check CHECK ((((first_scan4_event_id IS NULL) AND (first_scan4_received_at IS NULL) AND (fifo_visit_key IS NULL)) OR ((first_scan4_event_id IS NOT NULL) AND (first_scan4_received_at IS NOT NULL) AND (fifo_visit_key IS NOT NULL)))),
    CONSTRAINT bin_roller_bin_return_identity_check CHECK ((((scope_id)::text <> ''::text) AND (revision >= 0))),
    CONSTRAINT bin_roller_bin_return_selected_execution_check CHECK (((closed_at IS NOT NULL) OR ((return_state)::text <> ALL ((ARRAY['ALLOCATING'::character varying, 'MOVING'::character varying])::text[])) OR (selected_face_work_id IS NOT NULL))),
    CONSTRAINT bin_roller_bin_return_selection_check CHECK (((selected_face_work_id IS NULL) = (selected_step_id IS NULL))),
    CONSTRAINT bin_roller_bin_return_state_check CHECK (((return_state)::text = ANY ((ARRAY['OBSERVED'::character varying, 'WAITING'::character varying, 'READY'::character varying, 'ALLOCATING'::character varying, 'MOVING'::character varying, 'WAIT_FACT'::character varying])::text[]))),
    CONSTRAINT bin_roller_bin_return_transport_check CHECK (((closed_at IS NOT NULL) OR ((return_state)::text <> ALL ((ARRAY['MOVING'::character varying, 'WAIT_FACT'::character varying])::text[])) OR ((transport_task_id IS NOT NULL) AND (client_request_id IS NOT NULL) AND (caller IS NOT NULL))))
);


--
-- Name: bin_roller_face_work; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.bin_roller_face_work (
    purpose character varying NOT NULL,
    plan_revision integer,
    change_id character varying,
    rack_id character varying NOT NULL,
    rack_face character varying NOT NULL,
    rack_job_id character varying,
    preparation_action_id character varying,
    demand_state character varying,
    phase character varying DEFAULT 'WAIT_RACK'::character varying NOT NULL,
    feed_operation_id character varying,
    feed_message_id bigint,
    feed_cursor integer,
    window_id character varying,
    window_kind character varying,
    step_id character varying,
    return_operation_id character varying,
    return_message_id bigint,
    return_members json,
    current_client_request_id character varying,
    current_transport_task_id character varying,
    consumed_outcome_revision bigint,
    review_reason character varying,
    id character varying NOT NULL,
    owner_domain character varying NOT NULL,
    work_line_id integer NOT NULL,
    scope_id character varying NOT NULL,
    revision bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    closed_at timestamp with time zone,
    close_reason character varying,
    CONSTRAINT bin_roller_face_work_closure_check CHECK ((((closed_at IS NULL) AND (close_reason IS NULL)) OR ((closed_at IS NOT NULL) AND (close_reason IS NOT NULL)))),
    CONSTRAINT bin_roller_face_work_cursor_check CHECK (((feed_cursor IS NULL) OR (feed_cursor >= 0))),
    CONSTRAINT bin_roller_face_work_identity_check CHECK ((((scope_id)::text <> ''::text) AND (revision >= 0))),
    CONSTRAINT bin_roller_face_work_phase_check CHECK (((phase)::text = ANY ((ARRAY['WAIT_RACK'::character varying, 'WAIT_FEED_DECISION'::character varying, 'FEED_MOVE'::character varying, 'RETURN_WINDOW'::character varying, 'WAIT_RETURN_DECISION'::character varying, 'RETURN_MOVE'::character varying])::text[]))),
    CONSTRAINT bin_roller_face_work_purpose_check CHECK (((((purpose)::text = 'SUPPLY'::text) AND (plan_revision IS NOT NULL) AND (change_id IS NOT NULL) AND (demand_state IS NOT NULL) AND ((demand_state)::text = ANY ((ARRAY['ACTIVE'::character varying, 'WITHDRAWN'::character varying])::text[]))) OR (((purpose)::text = 'DRAIN'::text) AND (plan_revision IS NULL) AND (change_id IS NULL) AND (demand_state IS NULL) AND (feed_cursor IS NULL) AND (feed_operation_id IS NULL) AND (feed_message_id IS NULL)))),
    CONSTRAINT bin_roller_face_work_step_check CHECK (((closed_at IS NOT NULL) OR ((((phase)::text = ANY ((ARRAY['FEED_MOVE'::character varying, 'WAIT_RETURN_DECISION'::character varying, 'RETURN_MOVE'::character varying])::text[])) AND (step_id IS NOT NULL)) OR (((phase)::text <> ALL ((ARRAY['FEED_MOVE'::character varying, 'WAIT_RETURN_DECISION'::character varying, 'RETURN_MOVE'::character varying])::text[])) AND (step_id IS NULL))))),
    CONSTRAINT bin_roller_face_work_transport_check CHECK (((closed_at IS NOT NULL) OR ((phase)::text <> ALL ((ARRAY['FEED_MOVE'::character varying, 'RETURN_MOVE'::character varying])::text[])) OR ((current_client_request_id IS NOT NULL) AND (current_transport_task_id IS NOT NULL)))),
    CONSTRAINT bin_roller_face_work_window_check CHECK ((((window_id IS NULL) AND (window_kind IS NULL)) OR ((window_id IS NOT NULL) AND (window_kind IS NOT NULL) AND ((window_kind)::text = ANY ((ARRAY['SEGMENT'::character varying, 'FACE_END'::character varying, 'PURE_RETURN'::character varying])::text[])))))
);


--
-- Name: bin_roller_workline_state; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.bin_roller_workline_state (
    owner_domain character varying NOT NULL,
    work_line_id integer NOT NULL,
    line_run_id character varying,
    revision bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    drain_phase character varying DEFAULT 'IDLE'::character varying NOT NULL,
    drain_operation_id character varying,
    drain_message_id bigint,
    drain_retry_at timestamp with time zone,
    candidate_cursor integer,
    drain_review_reason character varying,
    CONSTRAINT bin_roller_workline_state_drain_check CHECK (((((drain_phase)::text = 'IDLE'::text) AND (drain_operation_id IS NULL) AND (drain_message_id IS NULL) AND (drain_retry_at IS NULL) AND (candidate_cursor IS NULL)) OR (((drain_phase)::text <> 'IDLE'::text) AND (line_run_id IS NOT NULL) AND (drain_operation_id IS NOT NULL) AND (drain_message_id IS NOT NULL) AND (candidate_cursor IS NOT NULL) AND (candidate_cursor >= 0) AND ((((drain_phase)::text = 'WAIT'::text) AND (drain_retry_at IS NOT NULL)) OR (((drain_phase)::text <> 'WAIT'::text) AND (drain_retry_at IS NULL)))))),
    CONSTRAINT bin_roller_workline_state_phase_check CHECK (((drain_phase)::text = ANY ((ARRAY['IDLE'::character varying, 'REQUESTED'::character varying, 'WAIT'::character varying, 'USING'::character varying])::text[])))
);


--
-- Name: callback_receipt; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.callback_receipt (
    receipt_id bigint NOT NULL,
    id uuid NOT NULL,
    operation text NOT NULL,
    operation_id text NOT NULL,
    protocol text NOT NULL,
    owner_domain text,
    device_code text,
    active boolean NOT NULL,
    raw_digest text NOT NULL,
    effective_digest text,
    compare_mode text NOT NULL,
    status_code integer NOT NULL,
    resp_timestamp bigint NOT NULL,
    created_at timestamp with time zone NOT NULL,
    reply_wire bytea,
    reply_sha256 text,
    reply_attempt_id text,
    event_envelope json,
    event_context json,
    application_ref json,
    diagnostic json
);


--
-- Name: coarse_sorting_action; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.coarse_sorting_action (
    id character varying(36) NOT NULL,
    job_id character varying,
    kind character varying(32) NOT NULL,
    round_no integer NOT NULL,
    predecessor_action_id character varying(36),
    rack_generation_no integer,
    request_data json NOT NULL,
    resource_snapshot json,
    operation character varying,
    operation_id character varying(36),
    message_id bigint,
    command_owner character varying,
    call_key character varying,
    command_code character varying,
    device_code character varying,
    evidence_history json NOT NULL,
    created_at timestamp with time zone NOT NULL,
    last_consumed_at timestamp with time zone,
    preparation_id character varying(36),
    input_preparation_id character varying(36),
    result_preparation_id character varying(36),
    rack_job_id character varying,
    rack_action_id character varying,
    transport_task_id character varying,
    client_request_id character varying(36),
    cycle_id character varying(36),
    transport_caller json,
    CONSTRAINT coarse_sorting_action_generation_check CHECK (((((kind)::text = 'ALLOCATE_STORAGE'::text) = (rack_generation_no IS NOT NULL)) AND ((rack_generation_no IS NULL) OR (rack_generation_no >= 0)))),
    CONSTRAINT coarse_sorting_action_kind_check CHECK (((kind)::text = ANY ((ARRAY['VALIDATE_BIND'::character varying, 'MOVE_FORWARD'::character varying, 'ALLOCATE_STORAGE'::character varying, 'PUT_TO_BIN'::character varying, 'REPORT_COMPLETION'::character varying, 'MOVE_TO_NG'::character varying, 'DEPARTURE_DECIDE'::character varying, 'MOVE_RACK_OUT'::character varying, 'MOVE_RACK_IN'::character varying])::text[]))),
    CONSTRAINT coarse_sorting_action_owner_check CHECK (((job_id IS NULL) <> (preparation_id IS NULL))),
    CONSTRAINT coarse_sorting_action_owner_kind_check CHECK (((job_id IS NULL) = ((kind)::text = ANY ((ARRAY['DEPARTURE_DECIDE'::character varying, 'MOVE_RACK_IN'::character varying, 'MOVE_RACK_OUT'::character varying])::text[])))),
    CONSTRAINT coarse_sorting_action_protocol_check CHECK (((((kind)::text = ANY ((ARRAY['VALIDATE_BIND'::character varying, 'ALLOCATE_STORAGE'::character varying, 'REPORT_COMPLETION'::character varying, 'DEPARTURE_DECIDE'::character varying])::text[])) AND (operation IS NOT NULL) AND (operation_id IS NOT NULL) AND (message_id IS NOT NULL) AND (command_owner IS NULL) AND (call_key IS NULL) AND (command_code IS NULL) AND (device_code IS NULL)) OR (((kind)::text = ANY ((ARRAY['MOVE_FORWARD'::character varying, 'PUT_TO_BIN'::character varying, 'MOVE_TO_NG'::character varying])::text[])) AND (operation IS NULL) AND (operation_id IS NULL) AND (message_id IS NULL) AND (command_owner IS NOT NULL) AND (call_key IS NOT NULL) AND (command_code IS NOT NULL) AND (device_code IS NOT NULL) AND (resource_snapshot IS NOT NULL)) OR (((kind)::text = ANY ((ARRAY['MOVE_RACK_IN'::character varying, 'MOVE_RACK_OUT'::character varying])::text[])) AND (operation IS NULL) AND (operation_id IS NULL) AND (message_id IS NULL) AND (command_owner IS NULL) AND (call_key IS NULL) AND (command_code IS NULL) AND (device_code IS NULL) AND (resource_snapshot IS NOT NULL) AND (transport_task_id IS NOT NULL) AND (client_request_id IS NOT NULL) AND (cycle_id IS NOT NULL) AND (transport_caller IS NOT NULL)))),
    CONSTRAINT coarse_sorting_action_round_check CHECK (((round_no >= 1) AND (((kind)::text = ANY ((ARRAY['ALLOCATE_STORAGE'::character varying, 'DEPARTURE_DECIDE'::character varying])::text[])) OR (round_no = 1))))
);


--
-- Name: coarse_sorting_job; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.coarse_sorting_job (
    id character varying NOT NULL,
    event_digest character varying(64) NOT NULL,
    receipt_id integer NOT NULL,
    work_line_id integer NOT NULL,
    workline_code character varying NOT NULL,
    device_id integer NOT NULL,
    device_code character varying NOT NULL,
    device_role character varying NOT NULL,
    device_version integer NOT NULL,
    work_line_version integer NOT NULL,
    binding_revision character varying NOT NULL,
    "timestamp" bigint NOT NULL,
    payload json NOT NULL,
    received_at timestamp with time zone NOT NULL,
    pending boolean NOT NULL,
    wait_reason character varying NOT NULL,
    validation_operation_id character varying,
    validation_message_id integer,
    validation_response json,
    binding_id character varying,
    conveyor_device_id integer,
    conveyor_device_code character varying,
    conveyor_device_version integer,
    command_code character varying,
    move_result json,
    next_check_at timestamp with time zone,
    rack_position_code character varying,
    rack_binding_version integer,
    current_action_id character varying(36),
    allocation_action_id character varying(36),
    placed_at_ms bigint,
    completed_at timestamp with time zone,
    state character varying(32) DEFAULT 'AWAITING_VALIDATION'::character varying NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    ng_reason_code character varying,
    rack_preparation_id character varying(36),
    put_result character varying(16),
    report_status character varying(16),
    CONSTRAINT coarse_sorting_job_allocation_check CHECK ((((state)::text <> ALL ((ARRAY['AWAITING_PUT'::character varying, 'AWAITING_REPORT'::character varying, 'COMPLETED'::character varying])::text[])) OR ((current_action_id IS NOT NULL) AND (allocation_action_id IS NOT NULL)))),
    CONSTRAINT coarse_sorting_job_completion_check CHECK ((((state)::text = ANY ((ARRAY['COMPLETED'::character varying, 'NG_COMPLETED'::character varying])::text[])) = (completed_at IS NOT NULL))),
    CONSTRAINT coarse_sorting_job_ng_check CHECK ((((ng_reason_code IS NULL) OR (binding_id IS NULL)) AND (((state)::text <> 'NG_COMPLETED'::text) OR ((ng_reason_code IS NOT NULL) AND (current_action_id IS NOT NULL))))),
    CONSTRAINT coarse_sorting_job_placement_check CHECK (((put_result IS NULL) OR (((put_result)::text = 'SUCCESS'::text) = (placed_at_ms IS NOT NULL)))),
    CONSTRAINT coarse_sorting_job_position_check CHECK (((rack_position_code IS NULL) = (rack_binding_version IS NULL))),
    CONSTRAINT coarse_sorting_job_put_result_check CHECK (((((state)::text = ANY ((ARRAY['AWAITING_REPORT'::character varying, 'COMPLETED'::character varying])::text[])) = (put_result IS NOT NULL)) AND ((put_result IS NULL) OR ((put_result)::text = ANY ((ARRAY['SUCCESS'::character varying, 'FAILED'::character varying])::text[]))))),
    CONSTRAINT coarse_sorting_job_report_status_check CHECK (
CASE state
    WHEN 'AWAITING_REPORT'::text THEN COALESCE(((report_status)::text = 'PENDING'::text), false)
    WHEN 'COMPLETED'::text THEN COALESCE(((report_status)::text = 'COMPLETED'::text), false)
    ELSE (report_status IS NULL)
END),
    CONSTRAINT coarse_sorting_job_state_check CHECK (((state)::text = ANY ((ARRAY['AWAITING_VALIDATION'::character varying, 'AWAITING_MOVE'::character varying, 'AWAITING_ALLOCATION'::character varying, 'AWAITING_RACK'::character varying, 'AWAITING_PUT'::character varying, 'AWAITING_REPORT'::character varying, 'AWAITING_NG'::character varying, 'COMPLETED'::character varying, 'NG_COMPLETED'::character varying])::text[])))
);


--
-- Name: coarse_sorting_rack_preparation; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.coarse_sorting_rack_preparation (
    id character varying(36) NOT NULL,
    work_line_id integer NOT NULL,
    workline_code character varying NOT NULL,
    rack_position_code character varying NOT NULL,
    rack_binding_version integer NOT NULL,
    generation_no integer NOT NULL,
    mode character varying(16) NOT NULL,
    old_rack_id character varying,
    incoming_rack_id character varying,
    incoming_target_face character varying(10),
    source_allocation_action_id character varying(36) NOT NULL,
    predecessor_action_ids json NOT NULL,
    state character varying(32) NOT NULL,
    wait_reason character varying,
    next_check_at timestamp with time zone,
    current_action_id character varying(36),
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    ready_at timestamp with time zone,
    CONSTRAINT coarse_sorting_rack_preparation_generation_check CHECK ((generation_no >= 1)),
    CONSTRAINT coarse_sorting_rack_preparation_plan_check CHECK (((((mode)::text = 'REPLENISH'::text) AND (old_rack_id IS NULL) AND (incoming_rack_id IS NOT NULL)) OR (((mode)::text = 'REPLACE'::text) AND (old_rack_id IS NOT NULL) AND (incoming_rack_id IS NOT NULL) AND ((incoming_rack_id)::text <> (old_rack_id)::text)) OR (((mode)::text = 'DEPART_ONLY'::text) AND (old_rack_id IS NOT NULL) AND (incoming_rack_id IS NULL) AND (incoming_target_face IS NULL)))),
    CONSTRAINT coarse_sorting_rack_preparation_ready_check CHECK ((((state)::text = 'READY'::text) = (ready_at IS NOT NULL))),
    CONSTRAINT coarse_sorting_rack_preparation_state_check CHECK (((state)::text = ANY ((ARRAY['AWAITING_DEPARTURE'::character varying, 'MOVING_OUT'::character varying, 'MOVING_IN'::character varying, 'READY'::character varying, 'DEPART_ACCEPTED'::character varying])::text[])))
);


--
-- Name: device_routes; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.device_routes (
    id character varying(36) NOT NULL,
    device_code character varying(100) NOT NULL,
    ecs_origin character varying(255) NOT NULL,
    created_by integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: devices; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.devices (
    id integer NOT NULL,
    device_code character varying(100) NOT NULL,
    display_name character varying(200) NOT NULL,
    work_line_id integer,
    description character varying(500),
    sort_order integer DEFAULT 0 NOT NULL,
    current_route_id character varying(36) NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: devices_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.devices_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: devices_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.devices_id_seq OWNED BY enterprise_backend.devices.id;


--
-- Name: ecs_command; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.ecs_command (
    command_code text NOT NULL,
    id uuid NOT NULL,
    owner_domain text NOT NULL,
    call_key text NOT NULL,
    call_key_digest text NOT NULL,
    input_raw bytea NOT NULL,
    request_wire bytea NOT NULL,
    request_sha256 text NOT NULL,
    device_code text NOT NULL,
    task_type text NOT NULL,
    route json NOT NULL,
    target text NOT NULL,
    delivery_snapshot json NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone NOT NULL,
    status text NOT NULL,
    delivery_status text NOT NULL,
    dispatch_started_at timestamp with time zone,
    hold_reason text,
    blocked boolean NOT NULL,
    needs_reconciliation boolean NOT NULL,
    applied_result_id text,
    ack_record_id uuid,
    ack_wire bytea
);


--
-- Name: ecs_http_exchange; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.ecs_http_exchange (
    command_code text,
    device_code text,
    task_type text,
    event_type text,
    id uuid NOT NULL,
    initiator text NOT NULL,
    interaction_kind text NOT NULL,
    traffic_source text NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    response_observed_at timestamp with time zone,
    http_method text NOT NULL,
    endpoint_path text NOT NULL,
    peer_endpoint text,
    trace_id text,
    request_headers jsonb,
    response_headers jsonb,
    request_query jsonb,
    request_wire bytea,
    response_wire bytea,
    request_payload jsonb,
    response_payload jsonb,
    request_wire_state text NOT NULL,
    response_wire_state text NOT NULL,
    request_wire_sha256 text,
    response_wire_sha256 text,
    request_wire_bytes bigint,
    response_wire_bytes bigint,
    attempt_state text NOT NULL,
    failure_kind text,
    close_reason text,
    http_status smallint,
    protocol_code text,
    protocol_verdict text,
    handling_outcome text,
    reason_code text,
    reported_result text,
    replayed_from_id uuid,
    message_id bigint,
    lease_id text,
    receipt_id bigint,
    late_response_at timestamp with time zone,
    source_revision integer NOT NULL,
    CONSTRAINT ecs_http_exchange_finish_check CHECK (((attempt_state = 'OPEN'::text) = (finished_at IS NULL))),
    CONSTRAINT ecs_http_exchange_http_status_check CHECK (((http_status >= 100) AND (http_status <= 599))),
    CONSTRAINT ecs_http_exchange_initiator_check CHECK ((initiator = ANY (ARRAY['PEER'::text, 'WES'::text]))),
    CONSTRAINT ecs_http_exchange_interaction_kind_check CHECK ((interaction_kind = ANY (ARRAY['COMMAND'::text, 'RESULT'::text, 'EVENT'::text, 'STATUS'::text, 'REQUEST'::text]))),
    CONSTRAINT ecs_http_exchange_lease_pair_check CHECK (((message_id IS NULL) = (lease_id IS NULL))),
    CONSTRAINT ecs_http_exchange_request_body_check CHECK (((((request_wire_state = ANY (ARRAY['FULL'::text, 'PREVIEW'::text])) AND (request_wire IS NOT NULL) AND (request_wire_sha256 IS NOT NULL) AND (request_wire_bytes IS NOT NULL) AND (request_wire_bytes = length(request_wire))) OR ((request_wire_state = ANY (ARRAY['UNAVAILABLE'::text, 'PURGED'::text])) AND (request_wire IS NULL))) AND ((request_wire_state = 'FULL'::text) OR (request_payload IS NULL)))),
    CONSTRAINT ecs_http_exchange_response_body_check CHECK (((((response_wire_state = ANY (ARRAY['FULL'::text, 'PREVIEW'::text])) AND (response_wire IS NOT NULL) AND (response_wire_sha256 IS NOT NULL) AND (response_wire_bytes IS NOT NULL) AND (response_wire_bytes = length(response_wire))) OR ((response_wire_state = ANY (ARRAY['UNAVAILABLE'::text, 'PURGED'::text])) AND (response_wire IS NULL))) AND ((response_wire_state = 'FULL'::text) OR (response_payload IS NULL)))),
    CONSTRAINT ecs_http_exchange_traffic_source_check CHECK ((traffic_source = ANY (ARRAY['PEER'::text, 'MOCK'::text])))
);


--
-- Name: ecs_result_evidence; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.ecs_result_evidence (
    command_code text NOT NULL,
    semantic_digest text NOT NULL,
    effective_payload json NOT NULL,
    applied boolean NOT NULL,
    http_status integer NOT NULL,
    response_wire bytea NOT NULL,
    response_sha256 text NOT NULL,
    attempt_id text,
    occurred_at timestamp with time zone,
    receipt_id bigint
);


--
-- Name: ecs_send_evidence; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.ecs_send_evidence (
    command_code text NOT NULL,
    lease_id text NOT NULL,
    attempt_revision integer NOT NULL,
    outcome text NOT NULL,
    occurred_at timestamp with time zone,
    observation_id uuid,
    http_status integer,
    response_wire bytea,
    late boolean
);


--
-- Name: http_projection_pending; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.http_projection_pending (
    attempt_id uuid NOT NULL
);


--
-- Name: reliable_message; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.reliable_message (
    id integer NOT NULL,
    target text NOT NULL,
    operation text NOT NULL,
    operation_id text NOT NULL,
    status character varying(16) NOT NULL,
    fail_reason character varying(32),
    attempts integer NOT NULL,
    next_attempt_at timestamp with time zone,
    last_attempt_at timestamp with time zone,
    last_http_status integer,
    last_failure_kind character varying(64),
    last_verdict character varying(32),
    lease_id character varying(64),
    lease_until timestamp with time zone,
    business_key text,
    expires_at timestamp with time zone,
    trace_id text,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    not_received_count integer DEFAULT 0 NOT NULL,
    delivery_uncertain boolean DEFAULT false NOT NULL,
    delivery_snapshot json,
    pause_reason character varying(64),
    scope_owner text,
    scope_kind character varying(4),
    scope_id text,
    dispatch_started_at timestamp with time zone,
    exchange_id uuid NOT NULL,
    request_record_id uuid NOT NULL,
    terminal_response_record_id uuid,
    last_response_record_id uuid,
    frozen_request_wire bytea,
    frozen_request_sha256 character varying(64),
    terminal_response_wire bytea,
    last_response_wire bytea,
    terminal_response_at timestamp with time zone,
    protocol text,
    superseded_by_message_id integer,
    lease_not_started boolean,
    replacement_blocked boolean DEFAULT false NOT NULL,
    dispatch_attempt_count integer,
    undispatched_attempts integer DEFAULT 0 NOT NULL,
    settled_retry_budget integer,
    dispatch_retry_limit integer,
    scope_stopped_lease_id character varying(64),
    budget_checked_lease_id character varying(64),
    CONSTRAINT reliable_message_next_attempt_check CHECK (((((status)::text = ANY ((ARRAY['STALLED'::character varying, 'HELD'::character varying, 'ABANDONED'::character varying])::text[])) AND (next_attempt_at IS NULL)) OR (((status)::text <> ALL ((ARRAY['STALLED'::character varying, 'HELD'::character varying, 'ABANDONED'::character varying])::text[])) AND (next_attempt_at IS NOT NULL)))),
    CONSTRAINT reliable_message_scope_check CHECK ((((scope_owner IS NULL) AND (scope_kind IS NULL) AND (scope_id IS NULL)) OR ((scope_owner IS NOT NULL) AND (scope_owner <> ''::text) AND (scope_kind IS NOT NULL) AND ((scope_kind)::text = ANY ((ARRAY['TASK'::character varying, 'LINE'::character varying])::text[])) AND (scope_id IS NOT NULL) AND (scope_id <> ''::text)))),
    CONSTRAINT reliable_message_status_check CHECK (((status)::text = ANY ((ARRAY['PENDING'::character varying, 'SENDING'::character varying, 'STALLED'::character varying, 'HELD'::character varying, 'DONE'::character varying, 'FAILED'::character varying, 'EXPIRED'::character varying, 'ABANDONED'::character varying])::text[])))
);


--
-- Name: transport_http_exchange; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.transport_http_exchange (
    transport_task_id text,
    task_match_state text NOT NULL,
    outcome_revision bigint,
    id uuid NOT NULL,
    initiator text NOT NULL,
    interaction_kind text NOT NULL,
    traffic_source text NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    response_observed_at timestamp with time zone,
    http_method text NOT NULL,
    endpoint_path text NOT NULL,
    peer_endpoint text,
    trace_id text,
    request_headers jsonb,
    response_headers jsonb,
    request_query jsonb,
    request_wire bytea,
    response_wire bytea,
    request_payload jsonb,
    response_payload jsonb,
    request_wire_state text NOT NULL,
    response_wire_state text NOT NULL,
    request_wire_sha256 text,
    response_wire_sha256 text,
    request_wire_bytes bigint,
    response_wire_bytes bigint,
    attempt_state text NOT NULL,
    failure_kind text,
    close_reason text,
    http_status smallint,
    protocol_code text,
    protocol_verdict text,
    handling_outcome text,
    reason_code text,
    reported_result text,
    replayed_from_id uuid,
    message_id bigint,
    lease_id text,
    receipt_id bigint,
    late_response_at timestamp with time zone,
    source_revision integer NOT NULL,
    CONSTRAINT transport_http_exchange_finish_check CHECK (((attempt_state = 'OPEN'::text) = (finished_at IS NULL))),
    CONSTRAINT transport_http_exchange_http_status_check CHECK (((http_status >= 100) AND (http_status <= 599))),
    CONSTRAINT transport_http_exchange_initiator_check CHECK ((initiator = ANY (ARRAY['PEER'::text, 'WES'::text]))),
    CONSTRAINT transport_http_exchange_interaction_kind_check CHECK ((interaction_kind = ANY (ARRAY['SUBMIT'::text, 'POSITION_CALLBACK'::text, 'RESULT_CALLBACK'::text]))),
    CONSTRAINT transport_http_exchange_lease_pair_check CHECK (((message_id IS NULL) = (lease_id IS NULL))),
    CONSTRAINT transport_http_exchange_request_body_check CHECK (((((request_wire_state = ANY (ARRAY['FULL'::text, 'PREVIEW'::text])) AND (request_wire IS NOT NULL) AND (request_wire_sha256 IS NOT NULL) AND (request_wire_bytes IS NOT NULL) AND (request_wire_bytes = length(request_wire))) OR ((request_wire_state = ANY (ARRAY['UNAVAILABLE'::text, 'PURGED'::text])) AND (request_wire IS NULL))) AND ((request_wire_state = 'FULL'::text) OR (request_payload IS NULL)))),
    CONSTRAINT transport_http_exchange_response_body_check CHECK (((((response_wire_state = ANY (ARRAY['FULL'::text, 'PREVIEW'::text])) AND (response_wire IS NOT NULL) AND (response_wire_sha256 IS NOT NULL) AND (response_wire_bytes IS NOT NULL) AND (response_wire_bytes = length(response_wire))) OR ((response_wire_state = ANY (ARRAY['UNAVAILABLE'::text, 'PURGED'::text])) AND (response_wire IS NULL))) AND ((response_wire_state = 'FULL'::text) OR (response_payload IS NULL)))),
    CONSTRAINT transport_http_exchange_task_match_check CHECK ((task_match_state = ANY (ARRAY['MATCHED'::text, 'UNMATCHED'::text, 'UNKNOWN'::text]))),
    CONSTRAINT transport_http_exchange_traffic_source_check CHECK ((traffic_source = ANY (ARRAY['PEER'::text, 'MOCK'::text])))
);


--
-- Name: transport_task; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.transport_task (
    id integer NOT NULL,
    client_request_id text NOT NULL,
    transport_task_id text NOT NULL,
    operation_id text NOT NULL,
    workline_id text NOT NULL,
    kind character varying(16) NOT NULL,
    input_digest character varying(64) NOT NULL,
    station_id text,
    created_at timestamp with time zone NOT NULL,
    frozen json,
    member_positions json,
    outcome_status character varying(16),
    applied_outcome json,
    applied_outcome_revision bigint,
    outcome_digests json,
    pending_outcome json,
    cycle_id text,
    owner_domain text,
    position_observation json,
    submission_acceptance json,
    submission_exchange_id uuid NOT NULL,
    acceptance_request_record_id uuid,
    acceptance_response_record_id uuid,
    pending_result_receipt_id bigint,
    applied_result_receipt_id bigint,
    applied_trigger_receipt_id bigint,
    pending_result_source_unknown boolean,
    CONSTRAINT transport_task_kind_check CHECK (((kind)::text = ANY ((ARRAY['RACK_MOVE'::character varying, 'RACK_ROTATE'::character varying, 'BIN_MOVE'::character varying, 'BIN_EXCHANGE'::character varying])::text[])))
);


--
-- Name: wms_http_exchange; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.wms_http_exchange (
    operation_id uuid,
    operation text,
    id uuid NOT NULL,
    initiator text NOT NULL,
    interaction_kind text NOT NULL,
    traffic_source text NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    response_observed_at timestamp with time zone,
    http_method text NOT NULL,
    endpoint_path text NOT NULL,
    peer_endpoint text,
    trace_id text,
    request_headers jsonb,
    response_headers jsonb,
    request_query jsonb,
    request_wire bytea,
    response_wire bytea,
    request_payload jsonb,
    response_payload jsonb,
    request_wire_state text NOT NULL,
    response_wire_state text NOT NULL,
    request_wire_sha256 text,
    response_wire_sha256 text,
    request_wire_bytes bigint,
    response_wire_bytes bigint,
    attempt_state text NOT NULL,
    failure_kind text,
    close_reason text,
    http_status smallint,
    protocol_code text,
    protocol_verdict text,
    handling_outcome text,
    reason_code text,
    reported_result text,
    replayed_from_id uuid,
    message_id bigint,
    lease_id text,
    receipt_id bigint,
    late_response_at timestamp with time zone,
    source_revision integer NOT NULL,
    CONSTRAINT wms_http_exchange_finish_check CHECK (((attempt_state = 'OPEN'::text) = (finished_at IS NULL))),
    CONSTRAINT wms_http_exchange_http_status_check CHECK (((http_status >= 100) AND (http_status <= 599))),
    CONSTRAINT wms_http_exchange_initiator_check CHECK ((initiator = ANY (ARRAY['PEER'::text, 'WES'::text]))),
    CONSTRAINT wms_http_exchange_interaction_kind_check CHECK ((interaction_kind = ANY (ARRAY['DECISION'::text, 'FACT'::text, 'CALLBACK'::text]))),
    CONSTRAINT wms_http_exchange_lease_pair_check CHECK (((message_id IS NULL) = (lease_id IS NULL))),
    CONSTRAINT wms_http_exchange_request_body_check CHECK (((((request_wire_state = ANY (ARRAY['FULL'::text, 'PREVIEW'::text])) AND (request_wire IS NOT NULL) AND (request_wire_sha256 IS NOT NULL) AND (request_wire_bytes IS NOT NULL) AND (request_wire_bytes = length(request_wire))) OR ((request_wire_state = ANY (ARRAY['UNAVAILABLE'::text, 'PURGED'::text])) AND (request_wire IS NULL))) AND ((request_wire_state = 'FULL'::text) OR (request_payload IS NULL)))),
    CONSTRAINT wms_http_exchange_response_body_check CHECK (((((response_wire_state = ANY (ARRAY['FULL'::text, 'PREVIEW'::text])) AND (response_wire IS NOT NULL) AND (response_wire_sha256 IS NOT NULL) AND (response_wire_bytes IS NOT NULL) AND (response_wire_bytes = length(response_wire))) OR ((response_wire_state = ANY (ARRAY['UNAVAILABLE'::text, 'PURGED'::text])) AND (response_wire IS NULL))) AND ((response_wire_state = 'FULL'::text) OR (response_payload IS NULL)))),
    CONSTRAINT wms_http_exchange_traffic_source_check CHECK ((traffic_source = ANY (ARRAY['PEER'::text, 'MOCK'::text])))
);


--
-- Name: integration_exchange_summary; Type: VIEW; Schema: enterprise_backend; Owner: -
--

CREATE VIEW enterprise_backend.integration_exchange_summary AS
 SELECT h.id,
    3 AS schema_version,
        CASE
            WHEN (h.receipt_id IS NOT NULL) THEN 'RECEIPT'::text
            WHEN (h.interaction_kind = 'COMMAND'::text) THEN 'ECS_COMMAND'::text
            WHEN (h.message_id IS NOT NULL) THEN 'OUTGOING'::text
            ELSE 'DIAGNOSTIC'::text
        END AS role,
    h.peer AS peer_system,
        CASE h.interaction_kind
            WHEN 'DECISION'::text THEN 'wms-decisions'::text
            WHEN 'FACT'::text THEN 'wms-facts'::text
            WHEN 'CALLBACK'::text THEN 'wms-callback'::text
            WHEN 'COMMAND'::text THEN 'ecs-command'::text
            WHEN 'EVENT'::text THEN 'ecs-event'::text
            WHEN 'REQUEST'::text THEN 'ecs-request'::text
            WHEN 'RESULT'::text THEN 'ecs-result'::text
            WHEN 'STATUS'::text THEN 'ecs-status'::text
            ELSE 'wms-transport'::text
        END AS protocol,
    h.initiator,
    h.interaction_kind,
    h.operation_name AS operation,
    COALESCE(h.wms_id, r.operation_id) AS operation_id,
    h.message_type,
        CASE
            WHEN ((h.peer = 'TRANSPORT'::text) AND (h.transport_task_id IS NOT NULL)) THEN 'TRANSPORT_TASK_ID'::text
            WHEN (h.command_code IS NOT NULL) THEN 'COMMAND_CODE'::text
            WHEN ((h.interaction_kind = ANY (ARRAY['EVENT'::text, 'REQUEST'::text])) AND (r.receipt_id IS NOT NULL)) THEN 'EVENT_DIGEST'::text
            WHEN (h.wms_id IS NOT NULL) THEN 'OPERATION_ID'::text
            WHEN (h.device_code IS NOT NULL) THEN 'DEVICE_CODE'::text
            ELSE 'REQUEST_ID'::text
        END AS identity_kind,
    COALESCE(h.transport_task_id, h.command_code, h.wms_id,
        CASE
            WHEN (h.interaction_kind = ANY (ARRAY['EVENT'::text, 'REQUEST'::text])) THEN r.operation_id
            ELSE NULL::text
        END, h.device_code, (h.id)::text) AS identity_value,
    COALESCE(c.owner_domain, t.owner_domain, r.owner_domain, m.scope_owner) AS owner_domain,
    h.device_code,
    h.started_at AS created_at,
    h.started_at AS recorded_at,
    'LIVE'::text AS capture_origin,
        CASE
            WHEN ((h.request_wire_state = 'FULL'::text) AND (h.response_wire_state = 'FULL'::text)) THEN 'DECLARED'::text
            ELSE 'PARTIAL'::text
        END AS coverage,
    COALESCE(m.status, (c.delivery_status)::character varying, 'UNKNOWN'::character varying) AS delivery_state,
    m.delivery_uncertain,
    h.protocol_verdict,
    h.http_status AS protocol_http_status,
        CASE
            WHEN (h.http_status IS NULL) THEN NULL::text
            WHEN (h.initiator = 'PEER'::text) THEN 'PROTOCOL_PREPARED'::text
            ELSE 'PEER_OBSERVATION'::text
        END AS response_scope,
        CASE
            WHEN (h.http_status IS NOT NULL) THEN (((substr(replace((h.id)::text, '-'::text, ''::text), 1, 12) || '5'::text) || substr(replace((h.id)::text, '-'::text, ''::text), 14)))::uuid
            ELSE NULL::uuid
        END AS protocol_source_record_id,
    h.protocol_code,
        CASE
            WHEN ((h.interaction_kind = 'EVENT'::text) AND (r.application_ref IS NOT NULL)) THEN 'RECORDED_APPLICATION'::text
            ELSE COALESCE(c.status, (t.outcome_status)::text, 'UNKNOWN'::text)
        END AS application_state,
    t.applied_outcome_revision AS outcome_revision,
    c.needs_reconciliation,
    NULL::uuid AS application_source_record_id,
    h.trace_id,
    h.reason_code,
    h.failure_kind,
    h.close_reason,
    h.late_response_at,
    h.started_at,
    h.finished_at,
    h.response_observed_at,
    h.attempt_state,
    h.request_wire_state,
    h.response_wire_state,
    h.request_wire_sha256,
    h.response_wire_sha256,
    h.request_wire_bytes,
    h.response_wire_bytes,
    h.reported_result,
    h.handling_outcome,
    h.message_id,
    h.lease_id,
    h.receipt_id,
    r.active AS receipt_active,
    h.command_code,
    h.transport_task_id,
    h.task_match_state,
    h.outcome_revision AS reported_revision,
    (c.command_code IS NOT NULL) AS command_matched,
    (c.ack_record_id IS NOT NULL) AS ack_saved,
    h.replayed_from_id,
    t.pending_result_receipt_id,
    t.applied_result_receipt_id,
    t.applied_trigger_receipt_id,
    c.applied_result_id AS applied_result_digest,
    (((substr(replace((h.id)::text, '-'::text, ''::text), 1, 12) || '4'::text) || substr(replace((h.id)::text, '-'::text, ''::text), 14)))::uuid AS request_record_id,
        CASE
            WHEN (h.http_status IS NOT NULL) THEN (((substr(replace((h.id)::text, '-'::text, ''::text), 1, 12) || '5'::text) || substr(replace((h.id)::text, '-'::text, ''::text), 14)))::uuid
            ELSE NULL::uuid
        END AS response_record_id,
    m.superseded_by_message_id
   FROM ((((( SELECT h_1.id,
            h_1.initiator,
            h_1.interaction_kind,
            h_1.started_at,
            h_1.finished_at,
            h_1.response_observed_at,
            h_1.attempt_state,
            h_1.trace_id,
            h_1.reason_code,
            h_1.failure_kind,
            h_1.close_reason,
            h_1.http_status,
            h_1.protocol_code,
            h_1.protocol_verdict,
            h_1.reported_result,
            h_1.handling_outcome,
            h_1.late_response_at,
            h_1.message_id,
            h_1.lease_id,
            h_1.receipt_id,
            h_1.replayed_from_id,
            h_1.request_wire_state,
            h_1.response_wire_state,
            h_1.request_wire_sha256,
            h_1.response_wire_sha256,
            h_1.request_wire_bytes,
            h_1.response_wire_bytes,
            'WMS'::text AS peer,
            (h_1.operation_id)::text AS wms_id,
            h_1.operation AS operation_name,
            NULL::text AS command_code,
            NULL::text AS device_code,
            NULL::text AS message_type,
            NULL::text AS transport_task_id,
            NULL::text AS task_match_state,
            NULL::bigint AS outcome_revision
           FROM enterprise_backend.wms_http_exchange h_1
        UNION ALL
         SELECT h_1.id,
            h_1.initiator,
            h_1.interaction_kind,
            h_1.started_at,
            h_1.finished_at,
            h_1.response_observed_at,
            h_1.attempt_state,
            h_1.trace_id,
            h_1.reason_code,
            h_1.failure_kind,
            h_1.close_reason,
            h_1.http_status,
            h_1.protocol_code,
            h_1.protocol_verdict,
            h_1.reported_result,
            h_1.handling_outcome,
            h_1.late_response_at,
            h_1.message_id,
            h_1.lease_id,
            h_1.receipt_id,
            h_1.replayed_from_id,
            h_1.request_wire_state,
            h_1.response_wire_state,
            h_1.request_wire_sha256,
            h_1.response_wire_sha256,
            h_1.request_wire_bytes,
            h_1.response_wire_bytes,
            'ECS'::text,
            NULL::text,
                CASE
                    WHEN (h_1.interaction_kind = 'COMMAND'::text) THEN 'ecs.command'::text
                    WHEN (h_1.interaction_kind = 'EVENT'::text) THEN 'ecs.event'::text
                    WHEN (h_1.interaction_kind = 'REQUEST'::text) THEN 'ecs.request'::text
                    WHEN (h_1.interaction_kind = 'RESULT'::text) THEN 'ecs.result'::text
                    ELSE 'ecs.status'::text
                END AS "case",
            h_1.command_code,
            h_1.device_code,
            COALESCE(h_1.task_type, h_1.event_type) AS "coalesce",
            NULL::text,
            NULL::text,
            NULL::bigint
           FROM enterprise_backend.ecs_http_exchange h_1
        UNION ALL
         SELECT h_1.id,
            h_1.initiator,
            h_1.interaction_kind,
            h_1.started_at,
            h_1.finished_at,
            h_1.response_observed_at,
            h_1.attempt_state,
            h_1.trace_id,
            h_1.reason_code,
            h_1.failure_kind,
            h_1.close_reason,
            h_1.http_status,
            h_1.protocol_code,
            h_1.protocol_verdict,
            h_1.reported_result,
            h_1.handling_outcome,
            h_1.late_response_at,
            h_1.message_id,
            h_1.lease_id,
            h_1.receipt_id,
            h_1.replayed_from_id,
            h_1.request_wire_state,
            h_1.response_wire_state,
            h_1.request_wire_sha256,
            h_1.response_wire_sha256,
            h_1.request_wire_bytes,
            h_1.response_wire_bytes,
            'TRANSPORT'::text,
            NULL::text,
                CASE
                    WHEN (h_1.interaction_kind = 'SUBMIT'::text) THEN 'transport.task.submit@v1'::text
                    WHEN (h_1.interaction_kind = 'RESULT_CALLBACK'::text) THEN 'transport.task.resulted@v1'::text
                    ELSE 'transport.task.member_position_changed@v1'::text
                END AS "case",
            NULL::text,
            NULL::text,
            NULL::text,
            h_1.transport_task_id,
            h_1.task_match_state,
            h_1.outcome_revision
           FROM enterprise_backend.transport_http_exchange h_1) h
     LEFT JOIN enterprise_backend.reliable_message m ON ((m.id = h.message_id)))
     LEFT JOIN enterprise_backend.callback_receipt r ON ((r.receipt_id = h.receipt_id)))
     LEFT JOIN enterprise_backend.ecs_command c ON (((c.command_code = h.command_code) AND (c.device_code = h.device_code))))
     LEFT JOIN enterprise_backend.transport_task t ON (((t.transport_task_id = h.transport_task_id) AND (h.task_match_state = 'MATCHED'::text))));


--
-- Name: integration_receipt_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.integration_receipt_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: integration_record_summary; Type: VIEW; Schema: enterprise_backend; Owner: -
--

CREATE VIEW enterprise_backend.integration_record_summary AS
 SELECT (((substr(replace((h.id)::text, '-'::text, ''::text), 1, 12) || '4'::text) || substr(replace((h.id)::text, '-'::text, ''::text), 14)))::uuid AS id,
    h.id AS exchange_id,
        CASE
            WHEN (h.initiator = 'PEER'::text) THEN 'CALLBACK_RECEIVED'::text
            ELSE 'REQUEST_REGISTERED'::text
        END AS record_kind,
    'DIAGNOSTIC'::text AS evidence_class,
    h.lease_id AS attempt_id,
    NULL::uuid AS parent_record_id,
    h.initiator,
    h.started_at AS occurred_at,
    h.started_at AS recorded_at,
    'LIVE'::text AS capture_origin,
    NULL::integer AS http_status,
    NULL::text AS network_state,
    NULL::text AS protocol_verdict,
    NULL::text AS protocol_code,
    NULL::text AS business_result,
    NULL::text AS application_state,
    NULL::boolean AS late,
    h.reported_revision AS outcome_revision,
    h.request_wire_state AS body_state,
    h.request_wire_sha256 AS body_sha256,
    h.request_wire_bytes AS stored_bytes,
    NULL::uuid AS body_record_id,
    NULL::text AS source_kind,
    NULL::text AS source_key,
    NULL::text AS source_version,
    h.response_record_id,
    'request'::text AS side,
    h.peer_system,
    h.trace_id,
    h.reason_code
   FROM enterprise_backend.integration_exchange_summary h
UNION ALL
 SELECT h.response_record_id AS id,
    h.id AS exchange_id,
        CASE
            WHEN (h.initiator = 'PEER'::text) THEN 'RESPONSE_PREPARED'::text
            ELSE 'HTTP_RESPONSE_OBSERVED'::text
        END AS record_kind,
    'DIAGNOSTIC'::text AS evidence_class,
    h.lease_id AS attempt_id,
    h.request_record_id AS parent_record_id,
    h.initiator,
    COALESCE(h.late_response_at, h.response_observed_at, h.finished_at, h.started_at) AS occurred_at,
    COALESCE(h.late_response_at, h.response_observed_at, h.finished_at, h.started_at) AS recorded_at,
    'LIVE'::text AS capture_origin,
    h.protocol_http_status AS http_status,
    h.attempt_state AS network_state,
    h.protocol_verdict,
    h.protocol_code,
    h.reported_result AS business_result,
    h.handling_outcome AS application_state,
    (h.late_response_at IS NOT NULL) AS late,
    h.reported_revision AS outcome_revision,
    h.response_wire_state AS body_state,
    h.response_wire_sha256 AS body_sha256,
    h.response_wire_bytes AS stored_bytes,
    NULL::uuid AS body_record_id,
    NULL::text AS source_kind,
    NULL::text AS source_key,
    NULL::text AS source_version,
    NULL::uuid AS response_record_id,
    'response'::text AS side,
    h.peer_system,
    h.trace_id,
    h.reason_code
   FROM enterprise_backend.integration_exchange_summary h
  WHERE (h.response_record_id IS NOT NULL);


--
-- Name: integration_runtime_retention_hold; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.integration_runtime_retention_hold (
    subject_kind text NOT NULL,
    subject_id text NOT NULL,
    owner_kind text NOT NULL,
    owner_domain text NOT NULL,
    owner_id text NOT NULL
);


--
-- Name: menu; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.menu (
    id integer NOT NULL,
    parent_id integer,
    name character varying(64) NOT NULL,
    path character varying(255) NOT NULL,
    component character varying(255) NOT NULL,
    redirect character varying(255),
    title character varying(64) NOT NULL,
    icon character varying(64),
    sort integer DEFAULT 0 NOT NULL,
    hidden boolean DEFAULT false NOT NULL,
    keep_alive boolean DEFAULT false NOT NULL,
    permission_code character varying(64),
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: menu_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.menu_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: menu_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.menu_id_seq OWNED BY enterprise_backend.menu.id;


--
-- Name: opening_machine_action; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.opening_machine_action (
    id character varying(36) NOT NULL,
    task_id character varying(128) NOT NULL,
    carton_id character varying(128),
    kind character varying(32) NOT NULL,
    sequence_no bigint NOT NULL,
    state character varying(16) DEFAULT 'PENDING'::character varying NOT NULL,
    call_key character varying(128) NOT NULL,
    command_code character varying(36),
    device_code character varying(128) NOT NULL,
    request_data json NOT NULL,
    pending boolean DEFAULT true NOT NULL,
    CONSTRAINT opening_machine_action_opening_machine_action_kind_check_check CHECK (((kind)::text = ANY ((ARRAY['PICK_AND_PUT'::character varying, 'OPEN_CARTON'::character varying, 'PICK_LAYER_QUOTA'::character varying])::text[]))),
    CONSTRAINT opening_machine_action_opening_machine_action_state_check_check CHECK (((state)::text = ANY ((ARRAY['PENDING'::character varying, 'SENT'::character varying, 'APPLIED'::character varying, 'FAILED'::character varying])::text[])))
);


--
-- Name: opening_machine_carton; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.opening_machine_carton (
    id character varying(36) NOT NULL,
    carton_id character varying(128) NOT NULL,
    task_id character varying(128) NOT NULL,
    product_code character varying(128) NOT NULL,
    cover_type character varying(8) NOT NULL,
    barcode character varying(512) NOT NULL,
    available_pcs bigint NOT NULL,
    state character varying(16) DEFAULT 'AVAILABLE'::character varying NOT NULL,
    CONSTRAINT opening_machine_carton_opening_machine_carton_available_9e34 CHECK ((available_pcs >= 0)),
    CONSTRAINT opening_machine_carton_opening_machine_carton_cover_typ_aa66 CHECK (((cover_type)::text = ANY ((ARRAY['UPPER'::character varying, 'LOWER'::character varying])::text[]))),
    CONSTRAINT opening_machine_carton_opening_machine_carton_state_check_check CHECK (((state)::text = ANY ((ARRAY['AVAILABLE'::character varying, 'RESERVED'::character varying, 'CONSUMED'::character varying])::text[])))
);


--
-- Name: opening_machine_supply_entry; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.opening_machine_supply_entry (
    id character varying(36) NOT NULL,
    task_id character varying(128) NOT NULL,
    carton_id character varying(128),
    product_code character varying(128) NOT NULL,
    cover_type character varying(8) NOT NULL,
    sequence_no bigint NOT NULL,
    drawn_pcs bigint NOT NULL,
    success_pcs bigint NOT NULL,
    ng_pcs bigint NOT NULL,
    operation_id character varying(36),
    pending boolean DEFAULT true NOT NULL,
    payload json NOT NULL,
    CONSTRAINT opening_machine_supply_entry_opening_machine_supply_cou_9cba CHECK ((drawn_pcs = (success_pcs + ng_pcs))),
    CONSTRAINT opening_machine_supply_entry_opening_machine_supply_cou_c3c4 CHECK (((drawn_pcs >= 0) AND (success_pcs >= 0) AND (ng_pcs >= 0))),
    CONSTRAINT opening_machine_supply_entry_opening_machine_supply_cov_5099 CHECK (((cover_type)::text = ANY ((ARRAY['UPPER'::character varying, 'LOWER'::character varying])::text[])))
);


--
-- Name: opening_machine_task; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.opening_machine_task (
    id character varying(36) NOT NULL,
    task_id character varying(128) NOT NULL,
    workline_code character varying(128) NOT NULL,
    product_code character varying(128) NOT NULL,
    task_version bigint NOT NULL,
    requested_sets bigint NOT NULL,
    execution_target_sets bigint,
    dispatch_sequence bigint NOT NULL,
    state character varying(16) DEFAULT 'QUEUED'::character varying NOT NULL,
    pending boolean DEFAULT true NOT NULL,
    started_operation_id character varying(36),
    completed_operation_id character varying(36),
    started_message_id bigint,
    upper_carton_id character varying(128),
    lower_carton_id character varying(128),
    CONSTRAINT opening_machine_task_opening_machine_task_quantities_ch_09b8 CHECK (((requested_sets > 0) AND ((execution_target_sets IS NULL) OR ((execution_target_sets > 0) AND ((execution_target_sets % (2)::bigint) = 0))))),
    CONSTRAINT opening_machine_task_opening_machine_task_state_check_check CHECK (((state)::text = ANY ((ARRAY['QUEUED'::character varying, 'STARTING'::character varying, 'STARTED'::character varying, 'COMPLETED'::character varying, 'CANCELLED'::character varying])::text[])))
);


--
-- Name: permission; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.permission (
    id integer NOT NULL,
    code character varying(64) NOT NULL,
    name character varying(64) NOT NULL
);


--
-- Name: permission_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.permission_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: permission_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.permission_id_seq OWNED BY enterprise_backend.permission.id;


--
-- Name: rack_dispatch_action; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.rack_dispatch_action (
    id character varying NOT NULL,
    job_id character varying NOT NULL,
    owner_domain character varying NOT NULL,
    work_line_id integer NOT NULL,
    ordinal integer NOT NULL,
    kind character varying NOT NULL,
    source_ref character varying NOT NULL,
    phase character varying NOT NULL,
    completion_rule character varying,
    previous_action_id character varying,
    previous_decision_phase character varying,
    caller json,
    template character varying,
    source json,
    target json,
    target_face character varying,
    client_request_id character varying,
    transport_task_id character varying,
    submit_operation_id character varying,
    submit_message_id bigint,
    submit_target character varying,
    outcome json,
    outcome_revision bigint,
    position_observation json,
    observation_revision bigint,
    actual_position json,
    actual_face character varying,
    position_revision bigint,
    pending_revision bigint,
    acceptance_basis json,
    accepted_at_ms bigint,
    operation character varying,
    decision_operation_id character varying,
    message_id bigint,
    request json,
    decision json,
    decision_consumed_at_ms bigint,
    due_at_ms bigint,
    basis json,
    CONSTRAINT rack_dispatch_action_applied_result_check CHECK ((((phase)::text <> 'APPLIED'::text) OR ((outcome_revision IS NOT NULL) AND (outcome IS NOT NULL)))),
    CONSTRAINT rack_dispatch_action_departure_acceptance_check CHECK ((((phase)::text <> 'ACCEPTED'::text) OR ((acceptance_basis IS NOT NULL) AND (accepted_at_ms IS NOT NULL)))),
    CONSTRAINT rack_dispatch_action_predecessor_check CHECK (((((kind)::text = 'DEPARTURE_DECIDE'::text) AND (((previous_action_id IS NULL) AND (previous_decision_phase IS NULL)) OR ((previous_action_id IS NOT NULL) AND (previous_decision_phase IS NOT NULL) AND ((previous_decision_phase)::text = 'WAIT'::text)))) OR (((kind)::text = 'DEPART'::text) AND ((((phase)::text = 'LEGACY_CLOSED'::text) AND (previous_decision_phase IS NULL)) OR ((previous_action_id IS NOT NULL) AND (previous_decision_phase IS NOT NULL) AND ((previous_decision_phase)::text = 'READY'::text)))) OR (((kind)::text = ANY ((ARRAY['ENTER'::character varying, 'ROTATE'::character varying])::text[])) AND (previous_decision_phase IS NULL)))),
    CONSTRAINT rack_dispatch_action_ready_decision_check CHECK ((((phase)::text <> 'READY'::text) OR (COALESCE((decision ->> 'result'::text), ''::text) = 'READY'::text))),
    CONSTRAINT rack_dispatch_action_rule_phase_check CHECK (((((kind)::text = 'DEPARTURE_DECIDE'::text) AND (completion_rule IS NULL) AND ((phase)::text = ANY ((ARRAY['REGISTERED'::character varying, 'REVIEW'::character varying, 'READY'::character varying, 'WAIT'::character varying])::text[]))) OR (((kind)::text = ANY ((ARRAY['ENTER'::character varying, 'ROTATE'::character varying])::text[])) AND (completion_rule IS NOT NULL) AND ((completion_rule)::text = 'APPLIED_RESULT'::text) AND ((phase)::text = ANY ((ARRAY['REGISTERED'::character varying, 'APPLIED'::character varying, 'REVIEW'::character varying])::text[]))) OR (((kind)::text = 'ROTATE'::text) AND ((phase)::text = 'WITHDRAWN'::text) AND (completion_rule IS NOT NULL) AND ((completion_rule)::text = 'APPLIED_RESULT'::text) AND (client_request_id IS NOT NULL) AND (COALESCE((basis ->> 'registration_at_cutover'::text), ''::text) = 'LOCAL_ONLY'::text) AND (COALESCE((basis ->> 'withdrawal_reason'::text), ''::text) = 'NO_FACE_DEMAND'::text) AND (transport_task_id IS NULL) AND (submit_message_id IS NULL) AND (submit_operation_id IS NULL) AND (submit_target IS NULL) AND (outcome_revision IS NULL) AND (outcome IS NULL) AND (position_observation IS NULL) AND (observation_revision IS NULL) AND (pending_revision IS NULL) AND (position_revision IS NULL) AND (actual_position IS NULL) AND (actual_face IS NULL) AND (acceptance_basis IS NULL) AND (accepted_at_ms IS NULL)) OR (((kind)::text = 'DEPART'::text) AND (completion_rule IS NOT NULL) AND ((((completion_rule)::text = 'ACCEPTED_DEPARTURE'::text) AND ((phase)::text = ANY ((ARRAY['REGISTERED'::character varying, 'ACCEPTED'::character varying, 'REVIEW'::character varying])::text[]))) OR (((completion_rule)::text = 'LEGACY_RECORDED_CLOSURE'::text) AND ((phase)::text = 'LEGACY_CLOSED'::text) AND (basis IS NOT NULL)))))),
    CONSTRAINT rack_dispatch_action_wait_decision_check CHECK ((((phase)::text <> 'WAIT'::text) OR ((COALESCE((decision ->> 'result'::text), ''::text) = 'WAIT'::text) AND (due_at_ms IS NOT NULL))))
);


--
-- Name: rack_dispatch_job; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.rack_dispatch_job (
    id character varying NOT NULL,
    owner_domain character varying NOT NULL,
    work_line_id integer NOT NULL,
    source_kind character varying NOT NULL,
    source_ref character varying NOT NULL,
    rack_id character varying NOT NULL,
    original_cycle_id character varying NOT NULL,
    task_id character varying,
    workline_code character varying,
    point character varying,
    initial_face character varying,
    caller json,
    resources json,
    state character varying NOT NULL,
    pending boolean NOT NULL,
    current_action_id character varying,
    release_requested boolean NOT NULL,
    release_basis json,
    facts_revision bigint NOT NULL,
    review_reason character varying,
    actual_position json,
    actual_face character varying,
    position_action_id character varying,
    closure_reason character varying,
    closure_basis json,
    completed_at_ms bigint,
    admission_order bigint,
    scope_owner text,
    scope_kind character varying(4),
    scope_id text,
    CONSTRAINT rack_dispatch_job_admission_order_check CHECK ((((admission_order IS NULL) OR (admission_order > 0)) AND ((task_id IS NOT NULL) OR (admission_order IS NULL)))),
    CONSTRAINT rack_dispatch_job_closure_check CHECK (((((state)::text = ANY ((ARRAY['ACTIVE'::character varying, 'RELEASING'::character varying])::text[])) AND pending AND (closure_reason IS NULL) AND (closure_basis IS NULL)) OR ((NOT pending) AND (closure_reason IS NOT NULL) AND (closure_basis IS NOT NULL) AND ((((state)::text = 'COMPLETED'::text) AND (((closure_reason)::text = 'LEGACY_CLOSED'::text) OR (((closure_reason)::text = ANY ((ARRAY['DEPARTURE_ACK'::character varying, 'RACK_ALREADY_IN_STORAGE'::character varying])::text[])) AND (completed_at_ms IS NOT NULL)))) OR (((state)::text = ANY ((ARRAY['WITHDRAWN'::character varying, 'NOT_ARRIVED'::character varying])::text[])) AND ((closure_reason)::text = (state)::text)))) OR (((state)::text = 'CLOSED_BY_SCOPE'::text) AND (closure_reason IS NOT NULL) AND ((closure_reason)::text = (state)::text) AND (closure_basis IS NOT NULL)))),
    CONSTRAINT rack_dispatch_job_execution_scope_check CHECK ((((scope_owner IS NULL) AND (scope_kind IS NULL) AND (scope_id IS NULL)) OR ((scope_owner IS NOT NULL) AND (scope_owner <> ''::text) AND (scope_kind IS NOT NULL) AND ((scope_kind)::text = ANY ((ARRAY['TASK'::character varying, 'LINE'::character varying])::text[])) AND (scope_id IS NOT NULL) AND (scope_id <> ''::text)))),
    CONSTRAINT rack_dispatch_job_source_kind_check CHECK (((source_kind)::text = ANY ((ARRAY['MANUAL_RETURN'::character varying, 'MANUAL_TRANSFER'::character varying, 'ROLLER_ORDINARY'::character varying, 'ROLLER_DRAIN'::character varying, 'AUTO_INBOUND_SOURCE'::character varying, 'AUTO_OUTBOUND_RETURN'::character varying, 'AUTO_OUTBOUND_TARGET'::character varying, 'COARSE_INCOMING'::character varying, 'COARSE_WMS_PRESENT'::character varying, 'XRAY_RETURN'::character varying])::text[])))
);


--
-- Name: reliable_delivery_attempt; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.reliable_delivery_attempt (
    message_id bigint NOT NULL,
    lease_id text NOT NULL,
    id uuid NOT NULL,
    protocol text NOT NULL,
    exchange_id uuid NOT NULL,
    request_record_id uuid NOT NULL,
    response_record_id uuid,
    response_state text,
    operation text NOT NULL,
    operation_id text NOT NULL,
    business_key text,
    trace_id text,
    peer_endpoint text NOT NULL,
    traffic_source text NOT NULL,
    http_method text NOT NULL,
    endpoint_path text NOT NULL,
    request_headers jsonb,
    request_query jsonb,
    response_headers jsonb,
    started_at timestamp with time zone NOT NULL,
    response_observed_at timestamp with time zone,
    response_completed_at timestamp with time zone,
    finished_at timestamp with time zone,
    close_reason text,
    attempt_state text NOT NULL,
    failure_kind text,
    late boolean NOT NULL,
    revision integer NOT NULL,
    request_wire bytea,
    response_wire bytea,
    response_http_status smallint,
    response_verdict text,
    counts_toward_retry_budget boolean DEFAULT true NOT NULL
);


--
-- Name: reliable_message_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.reliable_message_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: reliable_message_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.reliable_message_id_seq OWNED BY enterprise_backend.reliable_message.id;


--
-- Name: reliable_retry_budget; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.reliable_retry_budget (
    target character varying(64) NOT NULL,
    protocol character varying(32) NOT NULL,
    retry_limit integer
);


--
-- Name: role; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.role (
    id integer NOT NULL,
    name character varying(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: role_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.role_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: role_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.role_id_seq OWNED BY enterprise_backend.role.id;


--
-- Name: role_permission; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.role_permission (
    role_id integer NOT NULL,
    permission_id integer NOT NULL
);


--
-- Name: smt_auto_bin_work; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_bin_work (
    id integer NOT NULL,
    work_line_id integer NOT NULL,
    arrival_id character varying(200) NOT NULL,
    device_code character varying(100) NOT NULL,
    raw_bin_code character varying(100) NOT NULL,
    bin_code character varying(100),
    scanned_at bigint NOT NULL,
    task_id character varying(100),
    business_type character varying(20),
    association character varying(20) NOT NULL,
    production_hold_reason character varying(100),
    exception_basis json,
    terminal_basis json,
    terminal_at_ms bigint,
    release_decided_at_ms bigint,
    release_command_code character varying(100),
    release_result_ref character varying(200),
    release_result_snapshot json,
    release_consumed_at_ms bigint,
    pending boolean DEFAULT true NOT NULL,
    next_check_at_ms bigint,
    normal_plan_due boolean DEFAULT false NOT NULL,
    CONSTRAINT smt_auto_bin_work_smt_auto_bin_work_association_check CHECK (((association)::text = ANY ((ARRAY['TASK'::character varying, 'NO_TASK'::character varying, 'EXCEPTION'::character varying])::text[])))
);


--
-- Name: smt_auto_bin_work_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_bin_work_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_bin_work_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_bin_work_id_seq OWNED BY enterprise_backend.smt_auto_bin_work.id;


--
-- Name: smt_auto_inbound_decision_round; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_inbound_decision_round (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    purpose character varying(30) NOT NULL,
    bin_work_id integer,
    source_preparation_action_id character varying(100),
    plate_id integer,
    trigger_plate_id integer,
    stage_key character varying(200) NOT NULL,
    round_no integer NOT NULL,
    previous_round_id integer,
    operation character varying(200) NOT NULL,
    operation_id character varying(200) NOT NULL,
    message_id bigint NOT NULL,
    request_data json NOT NULL,
    source_rack_bindings json,
    response_snapshot json,
    response_recorded_at_ms bigint,
    consumed_at_ms bigint,
    unresolved boolean NOT NULL,
    wait_recorded_at_ms bigint,
    retry_after_ms bigint,
    next_eligible_at_ms bigint,
    CONSTRAINT smt_auto_inbound_decision_round_inbound_round_purpose_check CHECK ((((purpose)::text = ANY ((ARRAY['WORK_PLAN'::character varying, 'MATERIAL_DECIDE'::character varying, 'EMPTY_DECIDE'::character varying])::text[])) AND (round_no >= 1))),
    CONSTRAINT smt_auto_inbound_decision_round_inbound_round_subject_check CHECK ((((bin_work_id IS NOT NULL) AND (source_preparation_action_id IS NULL) AND (plate_id IS NULL) AND ((purpose)::text = 'WORK_PLAN'::text)) OR ((bin_work_id IS NULL) AND (source_preparation_action_id IS NOT NULL) AND (plate_id IS NULL) AND ((purpose)::text = 'WORK_PLAN'::text)) OR ((bin_work_id IS NULL) AND (source_preparation_action_id IS NULL) AND (plate_id IS NOT NULL) AND ((purpose)::text = ANY ((ARRAY['MATERIAL_DECIDE'::character varying, 'EMPTY_DECIDE'::character varying])::text[])))))
);


--
-- Name: smt_auto_inbound_decision_round_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_inbound_decision_round_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_inbound_decision_round_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_inbound_decision_round_id_seq OWNED BY enterprise_backend.smt_auto_inbound_decision_round.id;


--
-- Name: smt_auto_inbound_plate; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_inbound_plate (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    bin_work_id integer,
    source_rack_job_id character varying(100),
    source_preparation_action_id character varying(100),
    target_rack_job_id character varying(100),
    target_preparation_action_id character varying(100),
    grant_kind character varying(20) NOT NULL,
    grant_round_id integer,
    grant_snapshot json NOT NULL,
    source_locator json NOT NULL,
    source_params json NOT NULL,
    source_arrival_snapshot json NOT NULL,
    pick_call_key character varying(200) NOT NULL,
    pick_command_code character varying(200),
    pick_result_ref character varying(200),
    barcode character varying(1000),
    put_call_key character varying(200),
    put_command_code character varying(200),
    put_result_ref character varying(200),
    report_operation_id character varying(200),
    pick_result_snapshot json,
    empty_observation json,
    target_snapshot json,
    put_result_snapshot json,
    report_data json,
    report_response json,
    source_closed_basis json,
    physical_closure_basis json,
    pick_consumed_at_ms bigint,
    scanned_at_ms bigint,
    put_consumed_at_ms bigint,
    report_message_id bigint,
    report_consumed_at_ms bigint,
    direct_obligations_closed_at_ms bigint,
    next_check_at_ms bigint,
    final_decision_round_id integer,
    pending boolean NOT NULL,
    CONSTRAINT smt_auto_inbound_plate_inbound_plate_grant_check CHECK (((grant_kind)::text = ANY ((ARRAY['READY'::character varying, 'RETRY'::character varying])::text[]))),
    CONSTRAINT smt_auto_inbound_plate_inbound_plate_grant_origin_check CHECK ((grant_round_id IS NOT NULL)),
    CONSTRAINT smt_auto_inbound_plate_inbound_plate_subject_check CHECK ((bin_work_id IS NOT NULL))
);


--
-- Name: smt_auto_inbound_plate_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_inbound_plate_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_inbound_plate_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_inbound_plate_id_seq OWNED BY enterprise_backend.smt_auto_inbound_plate.id;


--
-- Name: smt_auto_inbound_source_member; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_inbound_source_member (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    plan_input_id integer NOT NULL,
    plan_revision bigint NOT NULL,
    rack_id character varying(100) NOT NULL,
    rack_array_index integer NOT NULL,
    withdrawn_by_input_id integer,
    withdrawn_at_ms bigint,
    rack_job_id character varying(100),
    preparation_action_id character varying(100)
);


--
-- Name: smt_auto_inbound_source_member_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_inbound_source_member_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_inbound_source_member_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_inbound_source_member_id_seq OWNED BY enterprise_backend.smt_auto_inbound_source_member.id;


--
-- Name: smt_auto_outbound_decision_round; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_outbound_decision_round (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    purpose character varying(30) NOT NULL,
    bin_work_id integer,
    source_preparation_action_id character varying(100),
    plate_id integer,
    trigger_plate_id integer,
    stage_key character varying(200) NOT NULL,
    round_no integer NOT NULL,
    previous_round_id integer,
    operation character varying(200) NOT NULL,
    operation_id character varying(200) NOT NULL,
    message_id bigint NOT NULL,
    request_data json NOT NULL,
    source_rack_bindings json,
    response_snapshot json,
    response_recorded_at_ms bigint,
    consumed_at_ms bigint,
    unresolved boolean NOT NULL,
    wait_recorded_at_ms bigint,
    retry_after_ms bigint,
    next_eligible_at_ms bigint,
    normal_continuation boolean DEFAULT false NOT NULL,
    CONSTRAINT smt_auto_outbound_decision_round_outbound_round_purpose_check CHECK ((((purpose)::text = ANY ((ARRAY['WORK_PLAN'::character varying, 'MATERIAL_DECIDE'::character varying, 'EMPTY_DECIDE'::character varying])::text[])) AND (round_no >= 1))),
    CONSTRAINT smt_auto_outbound_decision_round_outbound_round_subject_check CHECK ((((bin_work_id IS NOT NULL) AND (source_preparation_action_id IS NULL) AND (plate_id IS NULL) AND ((purpose)::text = 'WORK_PLAN'::text)) OR ((bin_work_id IS NULL) AND (source_preparation_action_id IS NOT NULL) AND (plate_id IS NULL) AND ((purpose)::text = 'WORK_PLAN'::text)) OR ((bin_work_id IS NULL) AND (source_preparation_action_id IS NULL) AND (plate_id IS NOT NULL) AND ((purpose)::text = ANY ((ARRAY['MATERIAL_DECIDE'::character varying, 'EMPTY_DECIDE'::character varying])::text[])))))
);


--
-- Name: smt_auto_outbound_decision_round_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_outbound_decision_round_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_outbound_decision_round_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_outbound_decision_round_id_seq OWNED BY enterprise_backend.smt_auto_outbound_decision_round.id;


--
-- Name: smt_auto_outbound_plate; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_outbound_plate (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    bin_work_id integer,
    source_rack_job_id character varying(100),
    source_preparation_action_id character varying(100),
    target_rack_job_id character varying(100),
    target_preparation_action_id character varying(100),
    source_member_id integer,
    grant_kind character varying(20) NOT NULL,
    grant_round_id integer,
    grant_snapshot json NOT NULL,
    source_locator json NOT NULL,
    source_params json NOT NULL,
    source_arrival_snapshot json NOT NULL,
    pick_call_key character varying(200) NOT NULL,
    pick_command_code character varying(200),
    pick_result_ref character varying(200),
    barcode character varying(1000),
    put_call_key character varying(200),
    put_command_code character varying(200),
    put_result_ref character varying(200),
    report_operation_id character varying(200),
    pick_result_snapshot json,
    empty_observation json,
    target_snapshot json,
    put_result_snapshot json,
    report_data json,
    report_response json,
    source_closed_basis json,
    physical_closure_basis json,
    pick_consumed_at_ms bigint,
    scanned_at_ms bigint,
    put_consumed_at_ms bigint,
    report_message_id bigint,
    report_consumed_at_ms bigint,
    direct_obligations_closed_at_ms bigint,
    next_check_at_ms bigint,
    final_decision_round_id integer,
    pending boolean NOT NULL,
    CONSTRAINT smt_auto_outbound_plate_outbound_plate_grant_check CHECK (((grant_kind)::text = ANY ((ARRAY['READY'::character varying, 'RETRY'::character varying])::text[]))),
    CONSTRAINT smt_auto_outbound_plate_outbound_plate_grant_origin_check CHECK ((grant_round_id IS NOT NULL)),
    CONSTRAINT smt_auto_outbound_plate_outbound_plate_subject_check CHECK ((((bin_work_id IS NOT NULL) AND (source_member_id IS NULL)) OR ((bin_work_id IS NULL) AND (source_member_id IS NOT NULL))))
);


--
-- Name: smt_auto_outbound_plate_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_outbound_plate_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_outbound_plate_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_outbound_plate_id_seq OWNED BY enterprise_backend.smt_auto_outbound_plate.id;


--
-- Name: smt_auto_outbound_source_member; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_outbound_source_member (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    plan_input_id integer NOT NULL,
    plan_revision bigint NOT NULL,
    rack_id character varying(100) NOT NULL,
    rack_face character varying(50) NOT NULL,
    rack_array_index integer NOT NULL,
    withdrawn_by_input_id integer,
    withdrawn_at_ms bigint,
    rack_job_id character varying(100),
    preparation_action_id character varying(100),
    first_work_plan_round_id integer,
    terminal_basis json,
    terminal_at_ms bigint,
    arrived_at_ms bigint,
    normal_plan_due boolean DEFAULT false NOT NULL
);


--
-- Name: smt_auto_outbound_source_member_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_outbound_source_member_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_outbound_source_member_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_outbound_source_member_id_seq OWNED BY enterprise_backend.smt_auto_outbound_source_member.id;


--
-- Name: smt_auto_supply_member; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_supply_member (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    plan_input_id integer NOT NULL,
    plan_revision bigint NOT NULL,
    rack_id character varying(100) NOT NULL,
    rack_face character varying(50),
    rack_array_index integer NOT NULL,
    face_array_index integer,
    withdrawn_by_input_id integer,
    withdrawn_at_ms bigint,
    supply_change_id character varying(200) NOT NULL,
    manual_bypass_evidence json
);


--
-- Name: smt_auto_supply_member_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_supply_member_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_supply_member_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_supply_member_id_seq OWNED BY enterprise_backend.smt_auto_supply_member.id;


--
-- Name: smt_auto_task_input; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_task_input (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    operation character varying(200) NOT NULL,
    operation_id character varying(200) NOT NULL,
    request_timestamp bigint NOT NULL,
    first_received_at_ms bigint NOT NULL,
    effective_digest character varying(128) NOT NULL,
    contract_version character varying(50) NOT NULL,
    effective_request json NOT NULL,
    disposition character varying(20) NOT NULL,
    block_reason character varying(100),
    business_outcome json,
    outcome_recorded_at_ms bigint,
    requested_revision bigint,
    applied_plan_revision bigint,
    applied_queue_revision bigint,
    canonical_input_id integer,
    supply_change_id character varying(200),
    supply_change json,
    target_job_id character varying(100),
    target_preparation_action_id character varying(100),
    source_rack_job_id character varying(100),
    source_preparation_action_id character varying(100),
    CONSTRAINT smt_auto_task_input_smt_auto_input_disposition_check CHECK (((disposition)::text = ANY ((ARRAY['BLOCKED'::character varying, 'REJECTED'::character varying, 'APPLIED'::character varying, 'DUPLICATE'::character varying])::text[])))
);


--
-- Name: smt_auto_task_input_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_task_input_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_task_input_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_task_input_id_seq OWNED BY enterprise_backend.smt_auto_task_input.id;


--
-- Name: smt_auto_task_request; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_auto_task_request (
    id integer NOT NULL,
    task_id character varying(100) NOT NULL,
    purpose character varying(20) NOT NULL,
    operation character varying(200) NOT NULL,
    operation_id character varying(200) NOT NULL,
    message_id bigint NOT NULL,
    requested_plan_revision bigint,
    request_data json NOT NULL,
    response_snapshot json,
    response_recorded_at_ms bigint,
    consumed_at_ms bigint,
    unresolved boolean DEFAULT true NOT NULL,
    completion_result json,
    retry_after_ms bigint,
    next_eligible_at_ms bigint,
    CONSTRAINT smt_auto_task_request_smt_auto_request_purpose_check CHECK (((purpose)::text = ANY ((ARRAY['PREPARE'::character varying, 'COMPLETION'::character varying])::text[])))
);


--
-- Name: smt_auto_task_request_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.smt_auto_task_request_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: smt_auto_task_request_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.smt_auto_task_request_id_seq OWNED BY enterprise_backend.smt_auto_task_request.id;


--
-- Name: smt_manual_bin; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_manual_bin (
    arrival_id character varying NOT NULL,
    work_line_id integer NOT NULL,
    device_code character varying NOT NULL,
    raw_bin_code character varying NOT NULL,
    bin_code character varying,
    scanned_at bigint NOT NULL,
    task_id character varying,
    state character varying NOT NULL,
    reason character varying,
    pending boolean NOT NULL,
    admission_operation_id character varying,
    completed_operation_id character varying,
    completed_result character varying,
    command_code character varying,
    target_job_id character varying,
    target_action_id character varying
);


--
-- Name: smt_manual_input; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_manual_input (
    operation character varying NOT NULL,
    operation_id character varying NOT NULL,
    receipt_id bigint,
    task_id character varying NOT NULL,
    work_line_id integer NOT NULL,
    "timestamp" bigint NOT NULL,
    payload json NOT NULL,
    state character varying NOT NULL,
    reason character varying,
    is_plan_record boolean NOT NULL,
    plan_revision bigint,
    rack_id character varying,
    rack_face character varying,
    bin_code character varying,
    arrival_id character varying,
    completed_at bigint,
    completion_result character varying,
    original_operation_id character varying,
    target_job_id character varying,
    target_action_id character varying,
    CONSTRAINT smt_manual_input_smt_manual_input_plan_record_check CHECK (((NOT is_plan_record) OR (((operation)::text = 'sorting.task.plan_delta@v1'::text) AND (plan_revision IS NOT NULL) AND ((state)::text = 'APPLIED'::text)))),
    CONSTRAINT smt_manual_input_smt_manual_input_shape_check CHECK (((((operation)::text = ANY ((ARRAY['sorting.task.issued@v1'::character varying, 'sorting.task.queue_changed@v1'::character varying, 'sorting.task.plan_delta@v1'::character varying, 'sorting.task.cancel@v1'::character varying])::text[])) AND ((state)::text = ANY ((ARRAY['APPLIED'::character varying, 'DEFERRED'::character varying, 'REJECTED'::character varying])::text[])) AND (rack_id IS NULL) AND (rack_face IS NULL) AND (bin_code IS NULL) AND (arrival_id IS NULL) AND (completed_at IS NULL) AND (completion_result IS NULL) AND (original_operation_id IS NULL) AND ((((operation)::text = 'sorting.task.plan_delta@v1'::text) AND (plan_revision IS NOT NULL)) OR (((operation)::text <> 'sorting.task.plan_delta@v1'::text) AND (plan_revision IS NULL)))) OR (((operation)::text = 'manual_bin.work_completed@v1'::text) AND (receipt_id IS NOT NULL) AND (bin_code IS NOT NULL) AND (completed_at IS NOT NULL) AND (completion_result IS NOT NULL) AND (plan_revision IS NULL) AND (rack_id IS NULL) AND (rack_face IS NULL) AND ((state)::text = ANY ((ARRAY['PENDING'::character varying, 'APPLIED'::character varying, 'DUPLICATE'::character varying, 'REVIEW'::character varying])::text[]))) OR (((operation)::text = ANY ((ARRAY['manual_rack.direct_pick_completed@v1'::character varying, 'outbound.return_rack.task_completed@v1'::character varying])::text[])) AND (receipt_id IS NOT NULL) AND (rack_id IS NOT NULL) AND (plan_revision IS NOT NULL) AND (completed_at IS NOT NULL) AND (bin_code IS NULL) AND (arrival_id IS NULL) AND (completion_result IS NULL) AND (original_operation_id IS NULL) AND (reason IS NULL) AND ((state)::text = ANY ((ARRAY['PENDING'::character varying, 'APPLIED'::character varying])::text[])) AND ((((operation)::text = 'manual_rack.direct_pick_completed@v1'::text) AND (rack_face IS NOT NULL)) OR (((operation)::text = 'outbound.return_rack.task_completed@v1'::text) AND (rack_face IS NULL)))))),
    CONSTRAINT smt_manual_input_smt_manual_input_state_check CHECK (((state)::text = ANY ((ARRAY['APPLIED'::character varying, 'DEFERRED'::character varying, 'REJECTED'::character varying, 'PENDING'::character varying, 'DUPLICATE'::character varying, 'REVIEW'::character varying])::text[])))
);


--
-- Name: smt_manual_request; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_manual_request (
    operation character varying NOT NULL,
    operation_id character varying NOT NULL,
    kind character varying NOT NULL,
    message_id bigint NOT NULL,
    task_id character varying NOT NULL,
    work_line_id integer NOT NULL,
    arrival_id character varying,
    rack_work_id character varying,
    action_id character varying,
    plan_revision bigint,
    request_snapshot json,
    basis json,
    response json,
    state character varying NOT NULL,
    decision_code character varying,
    saved_at_ms bigint,
    due_at_ms bigint,
    previous_operation_id character varying,
    CONSTRAINT smt_manual_request_smt_manual_confirmation_decision_check CHECK ((((kind)::text <> 'COMPLETION_CONFIRM'::text) OR ((state)::text = ANY ((ARRAY['REQUESTED'::character varying, 'CONFLICT'::character varying])::text[])) OR (decision_code IS NOT NULL))),
    CONSTRAINT smt_manual_request_smt_manual_request_action_check CHECK (((((kind)::text = 'RACK_ARRIVAL_REPORT'::text) AND (action_id IS NOT NULL)) OR (((kind)::text <> 'RACK_ARRIVAL_REPORT'::text) AND (action_id IS NULL)))),
    CONSTRAINT smt_manual_request_smt_manual_request_basis_check CHECK (((((kind)::text = 'COMPLETION_CONFIRM'::text) AND (basis IS NOT NULL)) OR (((kind)::text <> 'COMPLETION_CONFIRM'::text) AND (basis IS NULL)))),
    CONSTRAINT smt_manual_request_smt_manual_request_due_check CHECK ((((state)::text <> 'WAITING'::text) OR (due_at_ms IS NOT NULL))),
    CONSTRAINT smt_manual_request_smt_manual_request_kind_check CHECK (((((kind)::text = 'PREPARE'::text) AND ((operation)::text = 'sorting.task.prepare@v1'::text)) OR (((kind)::text = 'COMPLETION_CONFIRM'::text) AND ((operation)::text = 'sorting.task.completion_confirm@v1'::text)) OR (((kind)::text = 'BIN_ADMISSION'::text) AND ((operation)::text = 'manual_bin.work_admission_decide@v1'::text)) OR (((kind)::text = 'RACK_ARRIVAL_REPORT'::text) AND ((operation)::text = 'outbound.return_rack.arrival_report@v1'::text)))),
    CONSTRAINT smt_manual_request_smt_manual_request_revision_check CHECK (((((kind)::text = 'COMPLETION_CONFIRM'::text) AND (plan_revision IS NOT NULL)) OR (((kind)::text <> 'COMPLETION_CONFIRM'::text) AND (plan_revision IS NULL)))),
    CONSTRAINT smt_manual_request_smt_manual_request_state_check CHECK (((state)::text = ANY ((ARRAY['REQUESTED'::character varying, 'WAITING'::character varying, 'CONSUMED'::character varying, 'CONFLICT'::character varying])::text[]))),
    CONSTRAINT smt_manual_request_smt_manual_request_subject_check CHECK (((((kind)::text = 'BIN_ADMISSION'::text) AND (arrival_id IS NOT NULL) AND (rack_work_id IS NULL)) OR (((kind)::text = 'RACK_ARRIVAL_REPORT'::text) AND (rack_work_id IS NOT NULL) AND (arrival_id IS NULL)) OR (((kind)::text = ANY ((ARRAY['PREPARE'::character varying, 'COMPLETION_CONFIRM'::character varying])::text[])) AND (rack_work_id IS NULL) AND (arrival_id IS NULL))))
);


--
-- Name: smt_manual_task_member; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.smt_manual_task_member (
    id character varying NOT NULL,
    task_id character varying NOT NULL,
    plan_revision bigint NOT NULL,
    kind character varying NOT NULL,
    rack_id character varying NOT NULL,
    rack_face character varying NOT NULL,
    slot_id character varying NOT NULL,
    member_order integer NOT NULL,
    status character varying NOT NULL,
    cancelled_operation_id character varying,
    rack_work_id character varying,
    preparation_action_id character varying,
    arrival_report_operation_id character varying
);


--
-- Name: sorting_task; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.sorting_task (
    task_id character varying(100) NOT NULL,
    task_type character varying(20) NOT NULL,
    business_type character varying(20) NOT NULL,
    work_line_id integer NOT NULL,
    workline_code character varying(100) NOT NULL,
    issued_operation_id character varying(200) NOT NULL,
    issued_timestamp bigint NOT NULL,
    issued_data json NOT NULL,
    status character varying(20) DEFAULT 'QUEUED'::character varying NOT NULL,
    queue_revision bigint DEFAULT '1'::bigint NOT NULL,
    dispatch_sequence bigint NOT NULL,
    not_before_ms bigint,
    plan_revision bigint DEFAULT '0'::bigint NOT NULL,
    prepare_accepted_at_ms bigint,
    first_plan_wait_ms bigint,
    first_plan_deadline_ms bigint,
    confirmation_next_check_at_ms bigint,
    confirmation_basis json,
    closed_at_ms bigint,
    cancel_reason character varying(200),
    direct_obligations_closed_at_ms bigint,
    rack_retention_basis json,
    details_cleaned_at_ms bigint,
    details_cleaned boolean DEFAULT false NOT NULL,
    pending boolean DEFAULT true NOT NULL,
    next_check_at_ms bigint,
    owner_domain character varying(20) GENERATED ALWAYS AS (
CASE task_type
    WHEN 'MANUAL'::text THEN 'smt_manual'::text
    WHEN 'AUTO'::text THEN 'smt_auto'::text
    ELSE NULL::text
END) STORED NOT NULL,
    auto_task_id character varying(100) GENERATED ALWAYS AS (
CASE
    WHEN ((task_type)::text = 'AUTO'::text) THEN task_id
    ELSE NULL::character varying
END) STORED,
    prepare_operation_id character varying,
    prepare_message_id bigint,
    prepare_accepted boolean DEFAULT false NOT NULL,
    prepare_response_timestamp bigint,
    confirmation_operation_id character varying,
    received_work json DEFAULT '[]'::json NOT NULL,
    target_rack json,
    CONSTRAINT sorting_task_sorting_task_business_type_check CHECK (((business_type)::text = ANY ((ARRAY['inbound'::character varying, 'outbound'::character varying])::text[]))),
    CONSTRAINT sorting_task_sorting_task_revisions_check CHECK (((queue_revision >= 1) AND (plan_revision >= 0))),
    CONSTRAINT sorting_task_sorting_task_status_check CHECK (((status)::text = ANY ((ARRAY['QUEUED'::character varying, 'PREPARING'::character varying, 'EXECUTING'::character varying, 'COMPLETED'::character varying, 'CANCELLED'::character varying])::text[]))),
    CONSTRAINT sorting_task_sorting_task_type_check CHECK (((task_type)::text = ANY ((ARRAY['MANUAL'::character varying, 'AUTO'::character varying])::text[])))
);


--
-- Name: transport_task_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.transport_task_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: transport_task_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.transport_task_id_seq OWNED BY enterprise_backend.transport_task.id;


--
-- Name: user; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend."user" (
    id integer NOT NULL,
    username character varying(64) NOT NULL,
    email character varying(255) NOT NULL,
    hashed_password character varying(255) NOT NULL,
    is_active boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    allow_multi_login boolean DEFAULT false NOT NULL,
    session_version integer DEFAULT 0 NOT NULL
);


--
-- Name: user_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.user_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: user_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.user_id_seq OWNED BY enterprise_backend."user".id;


--
-- Name: user_role; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.user_role (
    user_id integer NOT NULL,
    role_id integer NOT NULL
);


--
-- Name: work_lines; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.work_lines (
    id integer NOT NULL,
    line_code character varying(50) NOT NULL,
    line_name character varying(100) NOT NULL,
    zone_name character varying(100),
    description character varying(500),
    sort_order integer DEFAULT 0 NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    device_bindings json DEFAULT '{}'::json NOT NULL,
    position_bindings json DEFAULT '{}'::json NOT NULL,
    business_code character varying(100),
    is_enabled boolean DEFAULT true NOT NULL
);


--
-- Name: work_lines_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.work_lines_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: work_lines_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.work_lines_id_seq OWNED BY enterprise_backend.work_lines.id;


--
-- Name: workline_positions; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.workline_positions (
    id integer NOT NULL,
    work_line_id integer NOT NULL,
    position_code character varying(100) NOT NULL,
    capacity integer,
    CONSTRAINT workline_positions_capacity_check CHECK (((capacity IS NULL) OR (((capacity >= 1) AND (capacity <= 2147483647)) AND (capacity = capacity))))
);


--
-- Name: workline_positions_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.workline_positions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: workline_positions_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.workline_positions_id_seq OWNED BY enterprise_backend.workline_positions.id;


--
-- Name: xray_rack_preparations; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.xray_rack_preparations (
    id integer NOT NULL,
    work_line_id integer NOT NULL,
    point character varying(100) NOT NULL,
    operation_id character varying(36) NOT NULL,
    old_job_id character varying(36),
    incoming_job_id character varying(36),
    action_id character varying(36),
    pending boolean NOT NULL,
    next_check_at_ms bigint DEFAULT 0
);


--
-- Name: xray_rack_preparations_id_seq; Type: SEQUENCE; Schema: enterprise_backend; Owner: -
--

CREATE SEQUENCE enterprise_backend.xray_rack_preparations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: xray_rack_preparations_id_seq; Type: SEQUENCE OWNED BY; Schema: enterprise_backend; Owner: -
--

ALTER SEQUENCE enterprise_backend.xray_rack_preparations_id_seq OWNED BY enterprise_backend.xray_rack_preparations.id;


--
-- Name: xray_reel_events; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.xray_reel_events (
    receipt_id bigint NOT NULL,
    work_line_id integer NOT NULL,
    device_id integer NOT NULL,
    reel_key character varying(36) NOT NULL,
    event_id character varying(36) NOT NULL,
    stage character varying(10) NOT NULL,
    "timestamp" bigint NOT NULL,
    payload json NOT NULL
);


--
-- Name: xray_reel_operations; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.xray_reel_operations (
    operation_id character varying(36) NOT NULL,
    reel_key character varying(36) NOT NULL,
    stage character varying(10) NOT NULL,
    round integer NOT NULL,
    operation character varying(64) NOT NULL,
    message_id bigint NOT NULL,
    source_event_id character varying(36),
    response json,
    retry_at bigint,
    rack_basis json,
    rack_preparation_id integer
);


--
-- Name: xray_reels; Type: TABLE; Schema: enterprise_backend; Owner: -
--

CREATE TABLE enterprise_backend.xray_reels (
    id character varying(36) NOT NULL,
    work_line_id integer NOT NULL,
    workline_code character varying(50) NOT NULL,
    device_id integer NOT NULL,
    device_code character varying(100) NOT NULL,
    reel_id character varying(36) NOT NULL,
    pending boolean NOT NULL,
    conflict character varying(64),
    wait_reason character varying(64),
    arm_device_code character varying(100),
    actions json NOT NULL,
    destination json,
    next_check_at_ms bigint DEFAULT 0
);


--
-- Name: audit_logs id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.audit_logs ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.audit_logs_id_seq'::regclass);


--
-- Name: devices id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.devices ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.devices_id_seq'::regclass);


--
-- Name: menu id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.menu ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.menu_id_seq'::regclass);


--
-- Name: permission id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.permission ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.permission_id_seq'::regclass);


--
-- Name: reliable_message id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.reliable_message ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.reliable_message_id_seq'::regclass);


--
-- Name: role id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.role ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.role_id_seq'::regclass);


--
-- Name: smt_auto_bin_work id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_bin_work ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_bin_work_id_seq'::regclass);


--
-- Name: smt_auto_inbound_decision_round id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_inbound_decision_round_id_seq'::regclass);


--
-- Name: smt_auto_inbound_plate id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_inbound_plate_id_seq'::regclass);


--
-- Name: smt_auto_inbound_source_member id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_source_member ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_inbound_source_member_id_seq'::regclass);


--
-- Name: smt_auto_outbound_decision_round id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_outbound_decision_round_id_seq'::regclass);


--
-- Name: smt_auto_outbound_plate id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_outbound_plate_id_seq'::regclass);


--
-- Name: smt_auto_outbound_source_member id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_outbound_source_member_id_seq'::regclass);


--
-- Name: smt_auto_supply_member id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_supply_member ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_supply_member_id_seq'::regclass);


--
-- Name: smt_auto_task_input id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_input ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_task_input_id_seq'::regclass);


--
-- Name: smt_auto_task_request id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_request ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.smt_auto_task_request_id_seq'::regclass);


--
-- Name: transport_task id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.transport_task ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.transport_task_id_seq'::regclass);


--
-- Name: user id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend."user" ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.user_id_seq'::regclass);


--
-- Name: work_lines id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.work_lines ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.work_lines_id_seq'::regclass);


--
-- Name: workline_positions id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.workline_positions ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.workline_positions_id_seq'::regclass);


--
-- Name: xray_rack_preparations id; Type: DEFAULT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_rack_preparations ALTER COLUMN id SET DEFAULT nextval('enterprise_backend.xray_rack_preparations_id_seq'::regclass);


--
-- Name: alembic_version alembic_version_pkc; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.alembic_version
    ADD CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num);


--
-- Name: audit_logs_archive audit_logs_archive_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.audit_logs_archive
    ADD CONSTRAINT audit_logs_archive_pkey PRIMARY KEY (id);


--
-- Name: audit_logs audit_logs_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.audit_logs
    ADD CONSTRAINT audit_logs_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_outbound_source_member auto_source_first_round_unique; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT auto_source_first_round_unique UNIQUE (first_work_plan_round_id);


--
-- Name: bin_roller_bin_passage bin_roller_bin_passage_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_bin_passage
    ADD CONSTRAINT bin_roller_bin_passage_pkey PRIMARY KEY (id);


--
-- Name: bin_roller_bin_passage bin_roller_bin_passage_scope; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_bin_passage
    ADD CONSTRAINT bin_roller_bin_passage_scope UNIQUE (id, owner_domain, work_line_id);


--
-- Name: bin_roller_bin_return bin_roller_bin_return_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_bin_return
    ADD CONSTRAINT bin_roller_bin_return_pkey PRIMARY KEY (id);


--
-- Name: bin_roller_bin_return bin_roller_bin_return_scope; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_bin_return
    ADD CONSTRAINT bin_roller_bin_return_scope UNIQUE (id, owner_domain, work_line_id);


--
-- Name: bin_roller_face_work bin_roller_face_step_scope; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_face_work
    ADD CONSTRAINT bin_roller_face_step_scope UNIQUE (id, step_id, owner_domain, work_line_id);


--
-- Name: bin_roller_face_work bin_roller_face_work_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_face_work
    ADD CONSTRAINT bin_roller_face_work_pkey PRIMARY KEY (id);


--
-- Name: bin_roller_face_work bin_roller_face_work_scope; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_face_work
    ADD CONSTRAINT bin_roller_face_work_scope UNIQUE (id, owner_domain, work_line_id);


--
-- Name: bin_roller_workline_state bin_roller_workline_state_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_workline_state
    ADD CONSTRAINT bin_roller_workline_state_pkey PRIMARY KEY (owner_domain, work_line_id);


--
-- Name: callback_receipt callback_receipt_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.callback_receipt
    ADD CONSTRAINT callback_receipt_id_key UNIQUE (id);


--
-- Name: callback_receipt callback_receipt_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.callback_receipt
    ADD CONSTRAINT callback_receipt_pkey PRIMARY KEY (receipt_id);


--
-- Name: opening_machine_carton carton_id; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_carton
    ADD CONSTRAINT carton_id UNIQUE (carton_id);


--
-- Name: coarse_sorting_action coarse_sorting_action_client_request_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_client_request_id_key UNIQUE (client_request_id);


--
-- Name: coarse_sorting_action coarse_sorting_action_command_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_command_code_key UNIQUE (command_code);


--
-- Name: coarse_sorting_action coarse_sorting_action_ecs_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_ecs_key UNIQUE (command_owner, call_key);


--
-- Name: coarse_sorting_action coarse_sorting_action_job_kind_round_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_job_kind_round_key UNIQUE (job_id, kind, round_no);


--
-- Name: coarse_sorting_action coarse_sorting_action_message_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_message_id_key UNIQUE (message_id);


--
-- Name: coarse_sorting_action coarse_sorting_action_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_pkey PRIMARY KEY (id);


--
-- Name: coarse_sorting_action coarse_sorting_action_preparation_kind_round_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_preparation_kind_round_key UNIQUE (preparation_id, kind, round_no);


--
-- Name: coarse_sorting_action coarse_sorting_action_transport_task_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_transport_task_id_key UNIQUE (transport_task_id);


--
-- Name: coarse_sorting_action coarse_sorting_action_wms_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_wms_key UNIQUE (operation, operation_id);


--
-- Name: coarse_sorting_job coarse_sorting_job_event_digest_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_job
    ADD CONSTRAINT coarse_sorting_job_event_digest_key UNIQUE (event_digest);


--
-- Name: coarse_sorting_rack_preparation coarse_sorting_preparation_generation_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_rack_preparation
    ADD CONSTRAINT coarse_sorting_preparation_generation_key UNIQUE (work_line_id, rack_position_code, generation_no);


--
-- Name: coarse_sorting_rack_preparation coarse_sorting_rack_preparation_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_rack_preparation
    ADD CONSTRAINT coarse_sorting_rack_preparation_pkey PRIMARY KEY (id);


--
-- Name: coarse_sorting_rack_preparation coarse_sorting_rack_preparation_source_allocation_action_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_rack_preparation
    ADD CONSTRAINT coarse_sorting_rack_preparation_source_allocation_action_id_key UNIQUE (source_allocation_action_id);


--
-- Name: coarse_sorting_job coarse_sorting_scan_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_job
    ADD CONSTRAINT coarse_sorting_scan_pkey PRIMARY KEY (id);


--
-- Name: device_routes device_routes_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.device_routes
    ADD CONSTRAINT device_routes_pkey PRIMARY KEY (id);


--
-- Name: devices devices_device_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.devices
    ADD CONSTRAINT devices_device_code_key UNIQUE (device_code);


--
-- Name: devices devices_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.devices
    ADD CONSTRAINT devices_pkey PRIMARY KEY (id);


--
-- Name: ecs_command ecs_command_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.ecs_command
    ADD CONSTRAINT ecs_command_id_key UNIQUE (id);


--
-- Name: ecs_command ecs_command_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.ecs_command
    ADD CONSTRAINT ecs_command_pkey PRIMARY KEY (command_code);


--
-- Name: ecs_http_exchange ecs_http_exchange_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.ecs_http_exchange
    ADD CONSTRAINT ecs_http_exchange_pkey PRIMARY KEY (id);


--
-- Name: ecs_result_evidence ecs_result_evidence_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.ecs_result_evidence
    ADD CONSTRAINT ecs_result_evidence_pkey PRIMARY KEY (command_code, semantic_digest);


--
-- Name: ecs_send_evidence ecs_send_evidence_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.ecs_send_evidence
    ADD CONSTRAINT ecs_send_evidence_pkey PRIMARY KEY (command_code, lease_id, attempt_revision);


--
-- Name: http_projection_pending http_projection_pending_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.http_projection_pending
    ADD CONSTRAINT http_projection_pending_pkey PRIMARY KEY (attempt_id);


--
-- Name: smt_auto_inbound_plate inbound_plate_task; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT inbound_plate_task UNIQUE (id, task_id);


--
-- Name: smt_auto_inbound_decision_round inbound_round_operation; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT inbound_round_operation UNIQUE (operation, operation_id);


--
-- Name: smt_auto_inbound_decision_round inbound_round_stage; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT inbound_round_stage UNIQUE (task_id, stage_key, round_no);


--
-- Name: smt_auto_inbound_decision_round inbound_round_task; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT inbound_round_task UNIQUE (id, task_id);


--
-- Name: integration_runtime_retention_hold integration_runtime_retention_hold_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.integration_runtime_retention_hold
    ADD CONSTRAINT integration_runtime_retention_hold_pkey PRIMARY KEY (subject_kind, subject_id, owner_kind, owner_domain, owner_id);


--
-- Name: menu menu_name_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.menu
    ADD CONSTRAINT menu_name_key UNIQUE (name);


--
-- Name: menu menu_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.menu
    ADD CONSTRAINT menu_pkey PRIMARY KEY (id);


--
-- Name: opening_machine_action opening_machine_action_call_key_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_action
    ADD CONSTRAINT opening_machine_action_call_key_key UNIQUE (call_key);


--
-- Name: opening_machine_action opening_machine_action_command_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_action
    ADD CONSTRAINT opening_machine_action_command_code_key UNIQUE (command_code);


--
-- Name: opening_machine_action opening_machine_action_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_action
    ADD CONSTRAINT opening_machine_action_pkey PRIMARY KEY (id);


--
-- Name: opening_machine_carton opening_machine_carton_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_carton
    ADD CONSTRAINT opening_machine_carton_pkey PRIMARY KEY (id);


--
-- Name: opening_machine_supply_entry opening_machine_supply_entry_operation_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_supply_entry
    ADD CONSTRAINT opening_machine_supply_entry_operation_id_key UNIQUE (operation_id);


--
-- Name: opening_machine_supply_entry opening_machine_supply_entry_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_supply_entry
    ADD CONSTRAINT opening_machine_supply_entry_pkey PRIMARY KEY (id);


--
-- Name: opening_machine_task opening_machine_task_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_task
    ADD CONSTRAINT opening_machine_task_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_outbound_plate outbound_plate_task; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT outbound_plate_task UNIQUE (id, task_id);


--
-- Name: smt_auto_outbound_decision_round outbound_round_operation; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT outbound_round_operation UNIQUE (operation, operation_id);


--
-- Name: smt_auto_outbound_decision_round outbound_round_stage; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT outbound_round_stage UNIQUE (task_id, stage_key, round_no);


--
-- Name: smt_auto_outbound_decision_round outbound_round_task; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT outbound_round_task UNIQUE (id, task_id);


--
-- Name: permission permission_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.permission
    ADD CONSTRAINT permission_code_key UNIQUE (code);


--
-- Name: permission permission_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.permission
    ADD CONSTRAINT permission_pkey PRIMARY KEY (id);


--
-- Name: rack_dispatch_action rack_dispatch_action_client_request_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_client_request_id_key UNIQUE (client_request_id);


--
-- Name: rack_dispatch_action rack_dispatch_action_decision_ref; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_decision_ref UNIQUE (job_id, id, phase);


--
-- Name: rack_dispatch_action rack_dispatch_action_operation_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_operation_key UNIQUE (operation, decision_operation_id);


--
-- Name: rack_dispatch_action rack_dispatch_action_order; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_order UNIQUE (job_id, ordinal);


--
-- Name: rack_dispatch_action rack_dispatch_action_origin; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_origin UNIQUE (job_id, kind, source_ref);


--
-- Name: rack_dispatch_action rack_dispatch_action_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_pkey PRIMARY KEY (id);


--
-- Name: rack_dispatch_action rack_dispatch_action_ref; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_ref UNIQUE (job_id, id);


--
-- Name: rack_dispatch_action rack_dispatch_action_submit_operation_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_submit_operation_id_key UNIQUE (submit_operation_id);


--
-- Name: rack_dispatch_action rack_dispatch_action_transport_task_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_transport_task_id_key UNIQUE (transport_task_id);


--
-- Name: rack_dispatch_job rack_dispatch_job_owner_domain_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_job
    ADD CONSTRAINT rack_dispatch_job_owner_domain_key UNIQUE (owner_domain, work_line_id, source_kind, source_ref, rack_id);


--
-- Name: rack_dispatch_job rack_dispatch_job_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_job
    ADD CONSTRAINT rack_dispatch_job_pkey PRIMARY KEY (id);


--
-- Name: rack_dispatch_job rack_dispatch_job_scope; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_job
    ADD CONSTRAINT rack_dispatch_job_scope UNIQUE (id, owner_domain, work_line_id);


--
-- Name: reliable_delivery_attempt reliable_delivery_attempt_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.reliable_delivery_attempt
    ADD CONSTRAINT reliable_delivery_attempt_id_key UNIQUE (id);


--
-- Name: reliable_delivery_attempt reliable_delivery_attempt_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.reliable_delivery_attempt
    ADD CONSTRAINT reliable_delivery_attempt_pkey PRIMARY KEY (message_id, lease_id);


--
-- Name: reliable_message reliable_message_identity_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.reliable_message
    ADD CONSTRAINT reliable_message_identity_key UNIQUE (target, operation, operation_id);


--
-- Name: reliable_message reliable_message_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.reliable_message
    ADD CONSTRAINT reliable_message_pkey PRIMARY KEY (id);


--
-- Name: reliable_retry_budget reliable_retry_budget_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.reliable_retry_budget
    ADD CONSTRAINT reliable_retry_budget_pkey PRIMARY KEY (target, protocol);


--
-- Name: role role_name_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.role
    ADD CONSTRAINT role_name_key UNIQUE (name);


--
-- Name: role_permission role_permission_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.role_permission
    ADD CONSTRAINT role_permission_pkey PRIMARY KEY (role_id, permission_id);


--
-- Name: role role_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.role
    ADD CONSTRAINT role_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_bin_work smt_auto_bin_work_arrival; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_bin_work
    ADD CONSTRAINT smt_auto_bin_work_arrival UNIQUE (work_line_id, arrival_id);


--
-- Name: smt_auto_bin_work smt_auto_bin_work_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_bin_work
    ADD CONSTRAINT smt_auto_bin_work_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_message_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_message_id_key UNIQUE (message_id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_previous_round_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_previous_round_id_key UNIQUE (previous_round_id);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_grant_round_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_grant_round_id_key UNIQUE (grant_round_id);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_pick_call_key_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_pick_call_key_key UNIQUE (pick_call_key);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_put_call_key_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_put_call_key_key UNIQUE (put_call_key);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_put_command_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_put_command_code_key UNIQUE (put_command_code);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_report_operation_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_report_operation_id_key UNIQUE (report_operation_id);


--
-- Name: smt_auto_inbound_source_member smt_auto_inbound_source_member_identity; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_source_member
    ADD CONSTRAINT smt_auto_inbound_source_member_identity UNIQUE (task_id, plan_revision, rack_id);


--
-- Name: smt_auto_inbound_source_member smt_auto_inbound_source_member_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_source_member
    ADD CONSTRAINT smt_auto_inbound_source_member_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_task_input smt_auto_input_identity; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_input
    ADD CONSTRAINT smt_auto_input_identity UNIQUE (operation, operation_id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_message_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_message_id_key UNIQUE (message_id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_previous_round_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_previous_round_id_key UNIQUE (previous_round_id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_grant_round_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_grant_round_id_key UNIQUE (grant_round_id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_pick_call_key_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_pick_call_key_key UNIQUE (pick_call_key);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_put_call_key_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_put_call_key_key UNIQUE (put_call_key);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_put_command_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_put_command_code_key UNIQUE (put_command_code);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_report_operation_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_report_operation_id_key UNIQUE (report_operation_id);


--
-- Name: smt_auto_outbound_source_member smt_auto_outbound_source_member_identity; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT smt_auto_outbound_source_member_identity UNIQUE (task_id, rack_id, rack_face);


--
-- Name: smt_auto_outbound_source_member smt_auto_outbound_source_member_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT smt_auto_outbound_source_member_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_task_request smt_auto_request_identity; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_request
    ADD CONSTRAINT smt_auto_request_identity UNIQUE (operation, operation_id);


--
-- Name: smt_auto_task_request smt_auto_request_message; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_request
    ADD CONSTRAINT smt_auto_request_message UNIQUE (message_id);


--
-- Name: smt_auto_supply_member smt_auto_supply_member_identity; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_supply_member
    ADD CONSTRAINT smt_auto_supply_member_identity UNIQUE (task_id, plan_revision, rack_id, rack_face);


--
-- Name: smt_auto_supply_member smt_auto_supply_member_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_supply_member
    ADD CONSTRAINT smt_auto_supply_member_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_task_input smt_auto_task_input_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_input
    ADD CONSTRAINT smt_auto_task_input_pkey PRIMARY KEY (id);


--
-- Name: smt_auto_task_request smt_auto_task_request_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_request
    ADD CONSTRAINT smt_auto_task_request_pkey PRIMARY KEY (id);


--
-- Name: smt_manual_bin smt_manual_bin_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_manual_bin
    ADD CONSTRAINT smt_manual_bin_pkey PRIMARY KEY (arrival_id);


--
-- Name: smt_manual_input smt_manual_input_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_manual_input
    ADD CONSTRAINT smt_manual_input_pkey PRIMARY KEY (operation, operation_id);


--
-- Name: smt_manual_request smt_manual_request_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_manual_request
    ADD CONSTRAINT smt_manual_request_pkey PRIMARY KEY (operation, operation_id);


--
-- Name: smt_manual_task_member smt_manual_task_member_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_manual_task_member
    ADD CONSTRAINT smt_manual_task_member_pkey PRIMARY KEY (id);


--
-- Name: smt_manual_task_member smt_manual_task_member_task_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_manual_task_member
    ADD CONSTRAINT smt_manual_task_member_task_id_key UNIQUE (task_id, plan_revision, kind, rack_id, rack_face, slot_id);


--
-- Name: sorting_task sorting_task_auto_task_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.sorting_task
    ADD CONSTRAINT sorting_task_auto_task_id_key UNIQUE (auto_task_id);


--
-- Name: sorting_task sorting_task_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.sorting_task
    ADD CONSTRAINT sorting_task_pkey PRIMARY KEY (task_id);


--
-- Name: opening_machine_supply_entry task_carton_sequence; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_supply_entry
    ADD CONSTRAINT task_carton_sequence UNIQUE (task_id, carton_id, sequence_no);


--
-- Name: opening_machine_task task_id; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_task
    ADD CONSTRAINT task_id UNIQUE (task_id);


--
-- Name: opening_machine_action task_kind_sequence; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.opening_machine_action
    ADD CONSTRAINT task_kind_sequence UNIQUE (task_id, kind, sequence_no);


--
-- Name: transport_http_exchange transport_http_exchange_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.transport_http_exchange
    ADD CONSTRAINT transport_http_exchange_pkey PRIMARY KEY (id);


--
-- Name: transport_task transport_task_client_request_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.transport_task
    ADD CONSTRAINT transport_task_client_request_id_key UNIQUE (client_request_id);


--
-- Name: transport_task transport_task_operation_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.transport_task
    ADD CONSTRAINT transport_task_operation_id_key UNIQUE (operation_id);


--
-- Name: transport_task transport_task_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.transport_task
    ADD CONSTRAINT transport_task_pkey PRIMARY KEY (id);


--
-- Name: transport_task transport_task_transport_task_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.transport_task
    ADD CONSTRAINT transport_task_transport_task_id_key UNIQUE (transport_task_id);


--
-- Name: user user_email_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend."user"
    ADD CONSTRAINT user_email_key UNIQUE (email);


--
-- Name: user user_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend."user"
    ADD CONSTRAINT user_pkey PRIMARY KEY (id);


--
-- Name: user_role user_role_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.user_role
    ADD CONSTRAINT user_role_pkey PRIMARY KEY (user_id, role_id);


--
-- Name: user user_username_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend."user"
    ADD CONSTRAINT user_username_key UNIQUE (username);


--
-- Name: wms_http_exchange wms_http_exchange_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.wms_http_exchange
    ADD CONSTRAINT wms_http_exchange_pkey PRIMARY KEY (id);


--
-- Name: work_lines work_lines_line_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.work_lines
    ADD CONSTRAINT work_lines_line_code_key UNIQUE (line_code);


--
-- Name: work_lines work_lines_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.work_lines
    ADD CONSTRAINT work_lines_pkey PRIMARY KEY (id);


--
-- Name: workline_positions workline_positions_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.workline_positions
    ADD CONSTRAINT workline_positions_pkey PRIMARY KEY (id);


--
-- Name: workline_positions workline_positions_position_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.workline_positions
    ADD CONSTRAINT workline_positions_position_code_key UNIQUE (position_code);


--
-- Name: workline_positions workline_positions_work_line_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.workline_positions
    ADD CONSTRAINT workline_positions_work_line_id_key UNIQUE (work_line_id, position_code);


--
-- Name: xray_reel_operations xray_operation_round; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reel_operations
    ADD CONSTRAINT xray_operation_round UNIQUE (reel_key, stage, round);


--
-- Name: xray_rack_preparations xray_rack_preparations_operation_id_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_rack_preparations
    ADD CONSTRAINT xray_rack_preparations_operation_id_key UNIQUE (operation_id);


--
-- Name: xray_rack_preparations xray_rack_preparations_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_rack_preparations
    ADD CONSTRAINT xray_rack_preparations_pkey PRIMARY KEY (id);


--
-- Name: xray_reel_events xray_reel_events_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reel_events
    ADD CONSTRAINT xray_reel_events_pkey PRIMARY KEY (receipt_id);


--
-- Name: xray_reels xray_reel_identity; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reels
    ADD CONSTRAINT xray_reel_identity UNIQUE (work_line_id, device_id, reel_id);


--
-- Name: xray_reel_operations xray_reel_operations_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reel_operations
    ADD CONSTRAINT xray_reel_operations_pkey PRIMARY KEY (operation_id);


--
-- Name: xray_reels xray_reels_arm_device_code_key; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reels
    ADD CONSTRAINT xray_reels_arm_device_code_key UNIQUE (arm_device_code);


--
-- Name: xray_reels xray_reels_pkey; Type: CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reels
    ADD CONSTRAINT xray_reels_pkey PRIMARY KEY (id);


--
-- Name: audit_logs_action_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_action_idx ON enterprise_backend.audit_logs USING btree (action);


--
-- Name: audit_logs_archive_action_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_archive_action_idx ON enterprise_backend.audit_logs_archive USING btree (action);


--
-- Name: audit_logs_archive_created_at_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_archive_created_at_idx ON enterprise_backend.audit_logs_archive USING btree (created_at);


--
-- Name: audit_logs_archive_resource_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_archive_resource_id_idx ON enterprise_backend.audit_logs_archive USING btree (resource_id);


--
-- Name: audit_logs_archive_user_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_archive_user_id_idx ON enterprise_backend.audit_logs_archive USING btree (user_id);


--
-- Name: audit_logs_created_at_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_created_at_idx ON enterprise_backend.audit_logs USING btree (created_at);


--
-- Name: audit_logs_resource_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_resource_id_idx ON enterprise_backend.audit_logs USING btree (resource_id);


--
-- Name: audit_logs_user_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX audit_logs_user_id_idx ON enterprise_backend.audit_logs USING btree (user_id);


--
-- Name: bin_roller_bin_passage_work; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX bin_roller_bin_passage_work ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, closed_at, id);


--
-- Name: bin_roller_bin_return_work; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX bin_roller_bin_return_work ON enterprise_backend.bin_roller_bin_return USING btree (owner_domain, work_line_id, closed_at, id);


--
-- Name: bin_roller_current_return_root; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_current_return_root ON enterprise_backend.bin_roller_bin_return USING btree (owner_domain, work_line_id, bin_code) WHERE (is_current AND (closed_at IS NULL) AND (bin_code IS NOT NULL) AND (scan3_event_id IS NOT NULL) AND ((return_state)::text <> 'OBSERVED'::text));


--
-- Name: bin_roller_drain_face; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_drain_face ON enterprise_backend.bin_roller_face_work USING btree (rack_job_id, rack_face) WHERE ((purpose)::text = 'DRAIN'::text);


--
-- Name: bin_roller_face_step; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_face_step ON enterprise_backend.bin_roller_face_work USING btree (step_id) WHERE ((step_id IS NOT NULL) AND (closed_at IS NULL));


--
-- Name: bin_roller_face_work_work; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX bin_roller_face_work_work ON enterprise_backend.bin_roller_face_work USING btree (owner_domain, work_line_id, closed_at, id);


--
-- Name: bin_roller_fifo; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX bin_roller_fifo ON enterprise_backend.bin_roller_bin_return USING btree (owner_domain, work_line_id, first_scan4_received_at, fifo_visit_key);


--
-- Name: bin_roller_passage_predecessor; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX bin_roller_passage_predecessor ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, scope_id, bin_code) WHERE (((scope_kind)::text = 'TASK'::text) AND (closed_at IS NULL) AND (scan1_event_id IS NOT NULL) AND (scan2_event_id IS NULL));


--
-- Name: bin_roller_release_command_code_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_release_command_code_key ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, release_command_code) WHERE (release_command_code IS NOT NULL);


--
-- Name: bin_roller_return_selection; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX bin_roller_return_selection ON enterprise_backend.bin_roller_bin_return USING btree (selected_face_work_id, selected_step_id);


--
-- Name: bin_roller_scan1_event_id_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_scan1_event_id_key ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, scan1_event_id) WHERE (scan1_event_id IS NOT NULL);


--
-- Name: bin_roller_scan1_visit_key_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_scan1_visit_key_key ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, scan1_visit_key) WHERE (scan1_visit_key IS NOT NULL);


--
-- Name: bin_roller_scan2_event_id_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_scan2_event_id_key ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, scan2_event_id) WHERE (scan2_event_id IS NOT NULL);


--
-- Name: bin_roller_scan2_visit_key_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_scan2_visit_key_key ON enterprise_backend.bin_roller_bin_passage USING btree (owner_domain, work_line_id, scan2_visit_key) WHERE (scan2_visit_key IS NOT NULL);


--
-- Name: bin_roller_scan3_visit_key_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_scan3_visit_key_key ON enterprise_backend.bin_roller_bin_return USING btree (owner_domain, work_line_id, scan3_visit_key) WHERE (scan3_visit_key IS NOT NULL);


--
-- Name: bin_roller_scan4_visit_key_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_scan4_visit_key_key ON enterprise_backend.bin_roller_bin_return USING btree (owner_domain, work_line_id, scan4_visit_key) WHERE (scan4_visit_key IS NOT NULL);


--
-- Name: bin_roller_supply_face; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX bin_roller_supply_face ON enterprise_backend.bin_roller_face_work USING btree (owner_domain, work_line_id, scope_id, plan_revision, rack_id, rack_face) WHERE ((purpose)::text = 'SUPPLY'::text);


--
-- Name: callback_receipt_active_identity; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX callback_receipt_active_identity ON enterprise_backend.callback_receipt USING btree (operation, operation_id) WHERE active;


--
-- Name: callback_receipt_expiry_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX callback_receipt_expiry_idx ON enterprise_backend.callback_receipt USING btree (created_at, receipt_id);


--
-- Name: callback_receipt_operation_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX callback_receipt_operation_id_idx ON enterprise_backend.callback_receipt USING btree (operation_id);


--
-- Name: coarse_sorting_job_line_state_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX coarse_sorting_job_line_state_idx ON enterprise_backend.coarse_sorting_job USING btree (work_line_id, state);


--
-- Name: coarse_sorting_job_pending_due_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX coarse_sorting_job_pending_due_idx ON enterprise_backend.coarse_sorting_job USING btree (next_check_at, id) WHERE pending;


--
-- Name: coarse_sorting_job_state_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX coarse_sorting_job_state_id_idx ON enterprise_backend.coarse_sorting_job USING btree (state, id);


--
-- Name: coarse_sorting_preparation_active_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX coarse_sorting_preparation_active_key ON enterprise_backend.coarse_sorting_rack_preparation USING btree (work_line_id, rack_position_code) WHERE ((state)::text <> ALL ((ARRAY['READY'::character varying, 'DEPART_ACCEPTED'::character varying])::text[]));


--
-- Name: device_routes_device_code_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX device_routes_device_code_idx ON enterprise_backend.device_routes USING btree (device_code);


--
-- Name: devices_work_line_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX devices_work_line_id_idx ON enterprise_backend.devices USING btree (work_line_id);


--
-- Name: ecs_command_call_key; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX ecs_command_call_key ON enterprise_backend.ecs_command USING btree (owner_domain, call_key_digest);


--
-- Name: ecs_http_exchange_command_code_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX ecs_http_exchange_command_code_idx ON enterprise_backend.ecs_http_exchange USING btree (command_code, started_at, id) WHERE (command_code IS NOT NULL);


--
-- Name: ecs_http_exchange_device_code_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX ecs_http_exchange_device_code_idx ON enterprise_backend.ecs_http_exchange USING btree (device_code, started_at, id) WHERE (device_code IS NOT NULL);


--
-- Name: ecs_http_exchange_lease_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX ecs_http_exchange_lease_idx ON enterprise_backend.ecs_http_exchange USING btree (message_id, lease_id) WHERE (lease_id IS NOT NULL);


--
-- Name: ecs_http_exchange_replay_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX ecs_http_exchange_replay_idx ON enterprise_backend.ecs_http_exchange USING btree (replayed_from_id) WHERE (replayed_from_id IS NOT NULL);


--
-- Name: ecs_http_exchange_time_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX ecs_http_exchange_time_idx ON enterprise_backend.ecs_http_exchange USING btree (started_at, id);


--
-- Name: ecs_http_exchange_trace_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX ecs_http_exchange_trace_id_idx ON enterprise_backend.ecs_http_exchange USING btree (trace_id, started_at, id) WHERE (trace_id IS NOT NULL);


--
-- Name: inbound_round_unresolved; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX inbound_round_unresolved ON enterprise_backend.smt_auto_inbound_decision_round USING btree (task_id, stage_key) WHERE unresolved;


--
-- Name: menu_parent_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX menu_parent_id_idx ON enterprise_backend.menu USING btree (parent_id);


--
-- Name: opening_machine_task_pending_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX opening_machine_task_pending_idx ON enterprise_backend.opening_machine_task USING btree (pending, id);


--
-- Name: outbound_round_unresolved; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX outbound_round_unresolved ON enterprise_backend.smt_auto_outbound_decision_round USING btree (task_id, stage_key) WHERE unresolved;


--
-- Name: rack_action_snapshot_latest_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX rack_action_snapshot_latest_idx ON enterprise_backend.rack_dispatch_action USING btree (owner_domain, work_line_id, job_id, kind, ordinal);


--
-- Name: rack_dispatch_action_root; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX rack_dispatch_action_root ON enterprise_backend.rack_dispatch_action USING btree (job_id) WHERE (((kind)::text = 'DEPARTURE_DECIDE'::text) AND (previous_action_id IS NULL));


--
-- Name: rack_dispatch_action_single_move; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX rack_dispatch_action_single_move ON enterprise_backend.rack_dispatch_action USING btree (job_id, kind) WHERE ((kind)::text = ANY ((ARRAY['ENTER'::character varying, 'DEPART'::character varying])::text[]));


--
-- Name: rack_dispatch_action_wait_child; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX rack_dispatch_action_wait_child ON enterprise_backend.rack_dispatch_action USING btree (job_id, previous_action_id) WHERE (((kind)::text = 'DEPARTURE_DECIDE'::text) AND (previous_action_id IS NOT NULL));


--
-- Name: rack_dispatch_job_admission_order; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX rack_dispatch_job_admission_order ON enterprise_backend.rack_dispatch_job USING btree (work_line_id, task_id, point, admission_order) WHERE ((task_id IS NOT NULL) AND (admission_order IS NOT NULL));


--
-- Name: rack_dispatch_job_admission_scan; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX rack_dispatch_job_admission_scan ON enterprise_backend.rack_dispatch_job USING btree (work_line_id, task_id, point, pending, admission_order);


--
-- Name: rack_dispatch_job_execution_scope; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX rack_dispatch_job_execution_scope ON enterprise_backend.rack_dispatch_job USING btree (scope_owner, scope_kind, scope_id);


--
-- Name: rack_dispatch_job_source_work; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX rack_dispatch_job_source_work ON enterprise_backend.rack_dispatch_job USING btree (owner_domain, work_line_id, source_kind, pending, id);


--
-- Name: rack_dispatch_job_work; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX rack_dispatch_job_work ON enterprise_backend.rack_dispatch_job USING btree (owner_domain, work_line_id, pending, id);


--
-- Name: reliable_message_business_key_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_business_key_idx ON enterprise_backend.reliable_message USING btree (business_key);


--
-- Name: reliable_message_due_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_due_idx ON enterprise_backend.reliable_message USING btree (status, next_attempt_at);


--
-- Name: reliable_message_exchange_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_exchange_id_idx ON enterprise_backend.reliable_message USING btree (exchange_id) WHERE (exchange_id IS NOT NULL);


--
-- Name: reliable_message_expiry_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_expiry_idx ON enterprise_backend.reliable_message USING btree (status, expires_at);


--
-- Name: reliable_message_last_response_record_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_last_response_record_id_idx ON enterprise_backend.reliable_message USING btree (last_response_record_id) WHERE (last_response_record_id IS NOT NULL);


--
-- Name: reliable_message_lease_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_lease_idx ON enterprise_backend.reliable_message USING btree (status, lease_until);


--
-- Name: reliable_message_operation_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_operation_id_idx ON enterprise_backend.reliable_message USING btree (operation_id);


--
-- Name: reliable_message_request_record_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_request_record_id_idx ON enterprise_backend.reliable_message USING btree (request_record_id) WHERE (request_record_id IS NOT NULL);


--
-- Name: reliable_message_retention_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_retention_idx ON enterprise_backend.reliable_message USING btree (status, updated_at);


--
-- Name: reliable_message_scope_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_scope_idx ON enterprise_backend.reliable_message USING btree (scope_owner, scope_kind, scope_id);


--
-- Name: reliable_message_terminal_response_record_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX reliable_message_terminal_response_record_id_idx ON enterprise_backend.reliable_message USING btree (terminal_response_record_id) WHERE (terminal_response_record_id IS NOT NULL);


--
-- Name: smt_auto_bin_work_pending_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_bin_work_pending_idx ON enterprise_backend.smt_auto_bin_work USING btree (id) WHERE pending;


--
-- Name: smt_auto_bin_work_release_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_bin_work_release_idx ON enterprise_backend.smt_auto_bin_work USING btree (id) WHERE ((release_command_code IS NOT NULL) AND (release_consumed_at_ms IS NULL));


--
-- Name: smt_auto_inbound_plate_pending_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_inbound_plate_pending_idx ON enterprise_backend.smt_auto_inbound_plate USING btree (id) WHERE pending;


--
-- Name: smt_auto_inbound_plate_report_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_inbound_plate_report_idx ON enterprise_backend.smt_auto_inbound_plate USING btree (id) WHERE ((report_message_id IS NOT NULL) AND (report_consumed_at_ms IS NULL));


--
-- Name: smt_auto_input_plan; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX smt_auto_input_plan ON enterprise_backend.smt_auto_task_input USING btree (task_id, applied_plan_revision) WHERE (applied_plan_revision IS NOT NULL);


--
-- Name: smt_auto_outbound_plate_pending_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_outbound_plate_pending_idx ON enterprise_backend.smt_auto_outbound_plate USING btree (id) WHERE pending;


--
-- Name: smt_auto_outbound_plate_report_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_outbound_plate_report_idx ON enterprise_backend.smt_auto_outbound_plate USING btree (id) WHERE ((report_message_id IS NOT NULL) AND (report_consumed_at_ms IS NULL) AND (direct_obligations_closed_at_ms IS NULL));


--
-- Name: smt_auto_outbound_source_member_terminal_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_outbound_source_member_terminal_idx ON enterprise_backend.smt_auto_outbound_source_member USING btree (id) WHERE ((arrived_at_ms IS NOT NULL) AND (terminal_basis IS NULL));


--
-- Name: smt_auto_task_input_task_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_task_input_task_id_idx ON enterprise_backend.smt_auto_task_input USING btree (task_id);


--
-- Name: smt_auto_task_request_task_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_auto_task_request_task_id_idx ON enterprise_backend.smt_auto_task_request USING btree (task_id);


--
-- Name: smt_manual_original_plan; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX smt_manual_original_plan ON enterprise_backend.smt_manual_input USING btree (task_id, plan_revision) WHERE is_plan_record;


--
-- Name: smt_manual_pending_input; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_manual_pending_input ON enterprise_backend.smt_manual_input USING btree (task_id, operation, state);


--
-- Name: smt_manual_report_action; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX smt_manual_report_action ON enterprise_backend.smt_manual_request USING btree (action_id) WHERE ((kind)::text = 'RACK_ARRIVAL_REPORT'::text);


--
-- Name: smt_manual_request_subject_state; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX smt_manual_request_subject_state ON enterprise_backend.smt_manual_request USING btree (kind, task_id, state);


--
-- Name: sorting_task_execution_slot; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX sorting_task_execution_slot ON enterprise_backend.sorting_task USING btree (work_line_id) WHERE ((status)::text = ANY ((ARRAY['PREPARING'::character varying, 'EXECUTING'::character varying])::text[]));


--
-- Name: sorting_task_queue; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX sorting_task_queue ON enterprise_backend.sorting_task USING btree (work_line_id, dispatch_sequence, issued_timestamp, task_id);


--
-- Name: sorting_task_snapshot_queue_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX sorting_task_snapshot_queue_idx ON enterprise_backend.sorting_task USING btree (work_line_id, status, issued_timestamp, dispatch_sequence, task_id);


--
-- Name: transport_http_exchange_lease_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX transport_http_exchange_lease_idx ON enterprise_backend.transport_http_exchange USING btree (message_id, lease_id) WHERE (lease_id IS NOT NULL);


--
-- Name: transport_http_exchange_replay_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_http_exchange_replay_idx ON enterprise_backend.transport_http_exchange USING btree (replayed_from_id) WHERE (replayed_from_id IS NOT NULL);


--
-- Name: transport_http_exchange_time_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_http_exchange_time_idx ON enterprise_backend.transport_http_exchange USING btree (started_at, id);


--
-- Name: transport_http_exchange_trace_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_http_exchange_trace_id_idx ON enterprise_backend.transport_http_exchange USING btree (trace_id, started_at, id) WHERE (trace_id IS NOT NULL);


--
-- Name: transport_http_exchange_transport_task_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_http_exchange_transport_task_id_idx ON enterprise_backend.transport_http_exchange USING btree (transport_task_id, started_at, id) WHERE (transport_task_id IS NOT NULL);


--
-- Name: transport_task_acceptance_request_record_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_task_acceptance_request_record_id_idx ON enterprise_backend.transport_task USING btree (acceptance_request_record_id) WHERE (acceptance_request_record_id IS NOT NULL);


--
-- Name: transport_task_acceptance_response_record_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_task_acceptance_response_record_id_idx ON enterprise_backend.transport_task USING btree (acceptance_response_record_id) WHERE (acceptance_response_record_id IS NOT NULL);


--
-- Name: transport_task_cycle_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_task_cycle_idx ON enterprise_backend.transport_task USING btree (cycle_id);


--
-- Name: transport_task_submission_exchange_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX transport_task_submission_exchange_id_idx ON enterprise_backend.transport_task USING btree (submission_exchange_id) WHERE (submission_exchange_id IS NOT NULL);


--
-- Name: wms_http_exchange_lease_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE UNIQUE INDEX wms_http_exchange_lease_idx ON enterprise_backend.wms_http_exchange USING btree (message_id, lease_id) WHERE (lease_id IS NOT NULL);


--
-- Name: wms_http_exchange_operation_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX wms_http_exchange_operation_id_idx ON enterprise_backend.wms_http_exchange USING btree (operation_id, started_at, id) WHERE (operation_id IS NOT NULL);


--
-- Name: wms_http_exchange_replay_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX wms_http_exchange_replay_idx ON enterprise_backend.wms_http_exchange USING btree (replayed_from_id) WHERE (replayed_from_id IS NOT NULL);


--
-- Name: wms_http_exchange_time_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX wms_http_exchange_time_idx ON enterprise_backend.wms_http_exchange USING btree (started_at, id);


--
-- Name: wms_http_exchange_trace_id_idx; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX wms_http_exchange_trace_id_idx ON enterprise_backend.wms_http_exchange USING btree (trace_id, started_at, id) WHERE (trace_id IS NOT NULL);


--
-- Name: xray_event_device_identity; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX xray_event_device_identity ON enterprise_backend.xray_reel_events USING btree (device_id, event_id);


--
-- Name: xray_event_reel; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX xray_event_reel ON enterprise_backend.xray_reel_events USING btree (reel_key, receipt_id);


--
-- Name: xray_preparation_due; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX xray_preparation_due ON enterprise_backend.xray_rack_preparations USING btree (pending, next_check_at_ms, id);


--
-- Name: xray_preparation_point; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX xray_preparation_point ON enterprise_backend.xray_rack_preparations USING btree (work_line_id, point, id);


--
-- Name: xray_reel_arm_held; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX xray_reel_arm_held ON enterprise_backend.xray_reels USING btree (work_line_id, arm_device_code);


--
-- Name: xray_reel_due; Type: INDEX; Schema: enterprise_backend; Owner: -
--

CREATE INDEX xray_reel_due ON enterprise_backend.xray_reels USING btree (pending, next_check_at_ms, id);


--
-- Name: reliable_delivery_attempt http_projection_enqueue; Type: TRIGGER; Schema: enterprise_backend; Owner: -
--

CREATE TRIGGER http_projection_enqueue AFTER INSERT OR UPDATE OF revision ON enterprise_backend.reliable_delivery_attempt FOR EACH ROW WHEN (((new.endpoint_path <> ''::text) AND (new.protocol = ANY (ARRAY['wms-decisions'::text, 'wms-facts'::text, 'wms-transport'::text, 'ecs-command'::text])))) EXECUTE FUNCTION enterprise_backend.enqueue_http_projection();


--
-- Name: reliable_delivery_attempt reliable_dispatch_budget; Type: TRIGGER; Schema: enterprise_backend; Owner: -
--

CREATE TRIGGER reliable_dispatch_budget BEFORE INSERT ON enterprise_backend.reliable_delivery_attempt FOR EACH ROW EXECUTE FUNCTION enterprise_backend.fence_reliable_dispatch();


--
-- Name: reliable_message reliable_resume_retry_budget; Type: TRIGGER; Schema: enterprise_backend; Owner: -
--

CREATE TRIGGER reliable_resume_retry_budget AFTER UPDATE OF status, not_received_count ON enterprise_backend.reliable_message FOR EACH ROW WHEN ((((old.status)::text = 'STALLED'::text) AND ((new.status)::text = 'PENDING'::text) AND (new.not_received_count = 0))) EXECUTE FUNCTION enterprise_backend.reset_resumed_retry_budget();


--
-- Name: reliable_message reliable_settlement_evidence; Type: TRIGGER; Schema: enterprise_backend; Owner: -
--

CREATE TRIGGER reliable_settlement_evidence BEFORE UPDATE OF attempts, status ON enterprise_backend.reliable_message FOR EACH ROW EXECUTE FUNCTION enterprise_backend.keep_reliable_settlement_evidence();


--
-- Name: reliable_message reliable_stopped_dispatch; Type: TRIGGER; Schema: enterprise_backend; Owner: -
--

CREATE TRIGGER reliable_stopped_dispatch BEFORE UPDATE OF status ON enterprise_backend.reliable_message FOR EACH ROW WHEN ((((old.status)::text <> 'ABANDONED'::text) AND (old.scope_owner IS NOT NULL) AND ((new.status)::text = 'ABANDONED'::text) AND (new.lease_id IS NULL))) EXECUTE FUNCTION enterprise_backend.capture_stopped_dispatch();


--
-- Name: smt_auto_outbound_source_member auto_source_first_round_fk; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT auto_source_first_round_fk FOREIGN KEY (first_work_plan_round_id) REFERENCES enterprise_backend.smt_auto_outbound_decision_round(id);


--
-- Name: bin_roller_bin_return bin_roller_bin_return_selected_face_work_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.bin_roller_bin_return
    ADD CONSTRAINT bin_roller_bin_return_selected_face_work_id_fkey FOREIGN KEY (selected_face_work_id, selected_step_id, owner_domain, work_line_id) REFERENCES enterprise_backend.bin_roller_face_work(id, step_id, owner_domain, work_line_id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_action coarse_sorting_action_input_preparation_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_input_preparation_id_fkey FOREIGN KEY (input_preparation_id) REFERENCES enterprise_backend.coarse_sorting_rack_preparation(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_action coarse_sorting_action_job_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_job_id_fkey FOREIGN KEY (job_id) REFERENCES enterprise_backend.coarse_sorting_job(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_action coarse_sorting_action_predecessor_action_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_predecessor_action_id_fkey FOREIGN KEY (predecessor_action_id) REFERENCES enterprise_backend.coarse_sorting_action(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_action coarse_sorting_action_preparation_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_preparation_id_fkey FOREIGN KEY (preparation_id) REFERENCES enterprise_backend.coarse_sorting_rack_preparation(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_action coarse_sorting_action_result_preparation_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_action
    ADD CONSTRAINT coarse_sorting_action_result_preparation_id_fkey FOREIGN KEY (result_preparation_id) REFERENCES enterprise_backend.coarse_sorting_rack_preparation(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_job coarse_sorting_job_allocation_action_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_job
    ADD CONSTRAINT coarse_sorting_job_allocation_action_id_fkey FOREIGN KEY (allocation_action_id) REFERENCES enterprise_backend.coarse_sorting_action(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_job coarse_sorting_job_current_action_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_job
    ADD CONSTRAINT coarse_sorting_job_current_action_id_fkey FOREIGN KEY (current_action_id) REFERENCES enterprise_backend.coarse_sorting_action(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_job coarse_sorting_job_rack_preparation_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_job
    ADD CONSTRAINT coarse_sorting_job_rack_preparation_id_fkey FOREIGN KEY (rack_preparation_id) REFERENCES enterprise_backend.coarse_sorting_rack_preparation(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_rack_preparation coarse_sorting_rack_preparation_current_action_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_rack_preparation
    ADD CONSTRAINT coarse_sorting_rack_preparation_current_action_id_fkey FOREIGN KEY (current_action_id) REFERENCES enterprise_backend.coarse_sorting_action(id) ON DELETE RESTRICT;


--
-- Name: coarse_sorting_rack_preparation coarse_sorting_rack_preparation_source_allocation_actio_98b1; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.coarse_sorting_rack_preparation
    ADD CONSTRAINT coarse_sorting_rack_preparation_source_allocation_actio_98b1 FOREIGN KEY (source_allocation_action_id) REFERENCES enterprise_backend.coarse_sorting_action(id) ON DELETE RESTRICT;


--
-- Name: devices devices_current_route_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.devices
    ADD CONSTRAINT devices_current_route_id_fkey FOREIGN KEY (current_route_id) REFERENCES enterprise_backend.device_routes(id) ON DELETE RESTRICT;


--
-- Name: devices devices_work_line_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.devices
    ADD CONSTRAINT devices_work_line_id_fkey FOREIGN KEY (work_line_id) REFERENCES enterprise_backend.work_lines(id) ON DELETE RESTRICT;


--
-- Name: http_projection_pending http_projection_pending_attempt_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.http_projection_pending
    ADD CONSTRAINT http_projection_pending_attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES enterprise_backend.reliable_delivery_attempt(id) ON DELETE CASCADE;


--
-- Name: smt_auto_inbound_plate inbound_plate_round_fk; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT inbound_plate_round_fk FOREIGN KEY (grant_round_id, task_id) REFERENCES enterprise_backend.smt_auto_inbound_decision_round(id, task_id);


--
-- Name: smt_auto_inbound_decision_round inbound_round_previous_fk; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT inbound_round_previous_fk FOREIGN KEY (previous_round_id, task_id) REFERENCES enterprise_backend.smt_auto_inbound_decision_round(id, task_id);


--
-- Name: menu menu_parent_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.menu
    ADD CONSTRAINT menu_parent_id_fkey FOREIGN KEY (parent_id) REFERENCES enterprise_backend.menu(id) ON DELETE RESTRICT;


--
-- Name: smt_auto_outbound_plate outbound_plate_round_fk; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT outbound_plate_round_fk FOREIGN KEY (grant_round_id, task_id) REFERENCES enterprise_backend.smt_auto_outbound_decision_round(id, task_id);


--
-- Name: smt_auto_outbound_decision_round outbound_round_previous_fk; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT outbound_round_previous_fk FOREIGN KEY (previous_round_id, task_id) REFERENCES enterprise_backend.smt_auto_outbound_decision_round(id, task_id);


--
-- Name: rack_dispatch_action rack_dispatch_action_decision_predecessor; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_decision_predecessor FOREIGN KEY (job_id, previous_action_id, previous_decision_phase) REFERENCES enterprise_backend.rack_dispatch_action(job_id, id, phase) ON DELETE RESTRICT;


--
-- Name: rack_dispatch_action rack_dispatch_action_job_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_job_id_fkey FOREIGN KEY (job_id, owner_domain, work_line_id) REFERENCES enterprise_backend.rack_dispatch_job(id, owner_domain, work_line_id) ON DELETE RESTRICT;


--
-- Name: rack_dispatch_action rack_dispatch_action_predecessor; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.rack_dispatch_action
    ADD CONSTRAINT rack_dispatch_action_predecessor FOREIGN KEY (job_id, previous_action_id) REFERENCES enterprise_backend.rack_dispatch_action(job_id, id) ON DELETE RESTRICT;


--
-- Name: role_permission role_permission_permission_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.role_permission
    ADD CONSTRAINT role_permission_permission_id_fkey FOREIGN KEY (permission_id) REFERENCES enterprise_backend.permission(id) ON DELETE CASCADE;


--
-- Name: role_permission role_permission_role_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.role_permission
    ADD CONSTRAINT role_permission_role_id_fkey FOREIGN KEY (role_id) REFERENCES enterprise_backend.role(id) ON DELETE CASCADE;


--
-- Name: smt_auto_bin_work smt_auto_bin_work_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_bin_work
    ADD CONSTRAINT smt_auto_bin_work_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_bin_work_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_bin_work_id_fkey FOREIGN KEY (bin_work_id) REFERENCES enterprise_backend.smt_auto_bin_work(id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_plate_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_plate_id_fkey FOREIGN KEY (plate_id) REFERENCES enterprise_backend.smt_auto_inbound_plate(id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_inbound_decision_round smt_auto_inbound_decision_round_trigger_plate_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_decision_round
    ADD CONSTRAINT smt_auto_inbound_decision_round_trigger_plate_id_fkey FOREIGN KEY (trigger_plate_id) REFERENCES enterprise_backend.smt_auto_inbound_plate(id);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_bin_work_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_bin_work_id_fkey FOREIGN KEY (bin_work_id) REFERENCES enterprise_backend.smt_auto_bin_work(id);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_final_decision_round_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_final_decision_round_id_fkey FOREIGN KEY (final_decision_round_id) REFERENCES enterprise_backend.smt_auto_inbound_decision_round(id);


--
-- Name: smt_auto_inbound_plate smt_auto_inbound_plate_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_plate
    ADD CONSTRAINT smt_auto_inbound_plate_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_inbound_source_member smt_auto_inbound_source_member_plan_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_source_member
    ADD CONSTRAINT smt_auto_inbound_source_member_plan_input_id_fkey FOREIGN KEY (plan_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_inbound_source_member smt_auto_inbound_source_member_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_source_member
    ADD CONSTRAINT smt_auto_inbound_source_member_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_inbound_source_member smt_auto_inbound_source_member_withdrawn_by_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_inbound_source_member
    ADD CONSTRAINT smt_auto_inbound_source_member_withdrawn_by_input_id_fkey FOREIGN KEY (withdrawn_by_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_bin_work_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_bin_work_id_fkey FOREIGN KEY (bin_work_id) REFERENCES enterprise_backend.smt_auto_bin_work(id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_plate_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_plate_id_fkey FOREIGN KEY (plate_id) REFERENCES enterprise_backend.smt_auto_outbound_plate(id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_outbound_decision_round smt_auto_outbound_decision_round_trigger_plate_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_decision_round
    ADD CONSTRAINT smt_auto_outbound_decision_round_trigger_plate_id_fkey FOREIGN KEY (trigger_plate_id) REFERENCES enterprise_backend.smt_auto_outbound_plate(id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_bin_work_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_bin_work_id_fkey FOREIGN KEY (bin_work_id) REFERENCES enterprise_backend.smt_auto_bin_work(id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_final_decision_round_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_final_decision_round_id_fkey FOREIGN KEY (final_decision_round_id) REFERENCES enterprise_backend.smt_auto_outbound_decision_round(id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_source_member_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_source_member_id_fkey FOREIGN KEY (source_member_id) REFERENCES enterprise_backend.smt_auto_outbound_source_member(id);


--
-- Name: smt_auto_outbound_plate smt_auto_outbound_plate_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_plate
    ADD CONSTRAINT smt_auto_outbound_plate_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_outbound_source_member smt_auto_outbound_source_member_plan_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT smt_auto_outbound_source_member_plan_input_id_fkey FOREIGN KEY (plan_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_outbound_source_member smt_auto_outbound_source_member_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT smt_auto_outbound_source_member_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_outbound_source_member smt_auto_outbound_source_member_withdrawn_by_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_outbound_source_member
    ADD CONSTRAINT smt_auto_outbound_source_member_withdrawn_by_input_id_fkey FOREIGN KEY (withdrawn_by_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_supply_member smt_auto_supply_member_plan_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_supply_member
    ADD CONSTRAINT smt_auto_supply_member_plan_input_id_fkey FOREIGN KEY (plan_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_supply_member smt_auto_supply_member_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_supply_member
    ADD CONSTRAINT smt_auto_supply_member_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_supply_member smt_auto_supply_member_withdrawn_by_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_supply_member
    ADD CONSTRAINT smt_auto_supply_member_withdrawn_by_input_id_fkey FOREIGN KEY (withdrawn_by_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_task_input smt_auto_task_input_canonical_input_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_input
    ADD CONSTRAINT smt_auto_task_input_canonical_input_id_fkey FOREIGN KEY (canonical_input_id) REFERENCES enterprise_backend.smt_auto_task_input(id);


--
-- Name: smt_auto_task_input smt_auto_task_input_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_input
    ADD CONSTRAINT smt_auto_task_input_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: smt_auto_task_request smt_auto_task_request_task_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.smt_auto_task_request
    ADD CONSTRAINT smt_auto_task_request_task_id_fkey FOREIGN KEY (task_id) REFERENCES enterprise_backend.sorting_task(auto_task_id);


--
-- Name: user_role user_role_role_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.user_role
    ADD CONSTRAINT user_role_role_id_fkey FOREIGN KEY (role_id) REFERENCES enterprise_backend.role(id) ON DELETE CASCADE;


--
-- Name: user_role user_role_user_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.user_role
    ADD CONSTRAINT user_role_user_id_fkey FOREIGN KEY (user_id) REFERENCES enterprise_backend."user"(id) ON DELETE CASCADE;


--
-- Name: workline_positions workline_positions_work_line_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.workline_positions
    ADD CONSTRAINT workline_positions_work_line_id_fkey FOREIGN KEY (work_line_id) REFERENCES enterprise_backend.work_lines(id) ON DELETE RESTRICT;


--
-- Name: xray_rack_preparations xray_rack_preparations_operation_id_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_rack_preparations
    ADD CONSTRAINT xray_rack_preparations_operation_id_fkey FOREIGN KEY (operation_id) REFERENCES enterprise_backend.xray_reel_operations(operation_id);


--
-- Name: xray_reel_events xray_reel_events_reel_key_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reel_events
    ADD CONSTRAINT xray_reel_events_reel_key_fkey FOREIGN KEY (reel_key) REFERENCES enterprise_backend.xray_reels(id);


--
-- Name: xray_reel_operations xray_reel_operations_reel_key_fkey; Type: FK CONSTRAINT; Schema: enterprise_backend; Owner: -
--

ALTER TABLE ONLY enterprise_backend.xray_reel_operations
    ADD CONSTRAINT xray_reel_operations_reel_key_fkey FOREIGN KEY (reel_key) REFERENCES enterprise_backend.xray_reels(id);


--
-- PostgreSQL database dump complete
--

\unrestrict ibxuW34c4gI8BFJJnMMzwG26CRBjKvH9NMZLMCO1mbMqTtEc6FLHsmUUiNEickV

