-- Additive upgrade for the login-period voice accumulator and bounded audio staging.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '20s';

CREATE TABLE IF NOT EXISTS public.robot_voice_sega_staging (
    session_id integer PRIMARY KEY REFERENCES public.robot_record_sessions(id) ON DELETE CASCADE,
    owner integer NOT NULL REFERENCES public.users(id),
    is_test boolean NOT NULL,
    expires double precision NOT NULL,
    inputs json NOT NULL,
    audio bytea,
    gate_after double precision
);
CREATE INDEX IF NOT EXISTS ix_robot_voice_sega_staging_expires
    ON public.robot_voice_sega_staging (expires);
CREATE INDEX IF NOT EXISTS ix_robot_voice_sega_staging_gate_after
    ON public.robot_voice_sega_staging (gate_after);

CREATE TABLE IF NOT EXISTS public.robot_voice_negative_emotion_state (
    key varchar(80) PRIMARY KEY,
    owner integer NOT NULL REFERENCES public.users(id),
    is_test boolean NOT NULL,
    negative_count integer NOT NULL,
    last_counted_record_id integer NOT NULL,
    counted_record_ids json NOT NULL,
    last_session_id integer,
    last_status varchar(32),
    updated_at varchar(32) NOT NULL
);
REVOKE ALL ON public.robot_voice_sega_staging, public.robot_voice_negative_emotion_state FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.robot_voice_sega_staging,
    public.robot_voice_negative_emotion_state TO robot_care_edge;
COMMIT;
