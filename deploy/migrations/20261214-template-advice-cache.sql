-- Run as the PostgreSQL administrator in the central application database.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '10s';

CREATE TABLE IF NOT EXISTS public.robot_record_template_advice_cache (
    cache_key varchar(64) PRIMARY KEY,
    suggestions_json json NOT NULL,
    provider varchar(32) NOT NULL,
    model varchar(160) NOT NULL,
    updated_at varchar(32) NOT NULL
);

-- The report service in this deployment logs in as robot_care_report.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'robot_care_central') THEN
        CREATE ROLE robot_care_central NOLOGIN;
    END IF;
END
$$;

REVOKE ALL ON public.robot_record_template_advice_cache FROM PUBLIC, robot_care_edge, robot_care_central, robot_care_report;
GRANT SELECT, INSERT, UPDATE ON public.robot_record_template_advice_cache TO robot_care_edge;
GRANT SELECT ON public.robot_record_template_advice_cache TO robot_care_central, robot_care_report;
COMMIT;
