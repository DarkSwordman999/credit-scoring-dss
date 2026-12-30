-- Opt-in DBA script in the target application database, AFTER migrations.
-- psql -v runtime_role=credit_runtime -v migration_role=credit_owner
-- Run only against an isolated database first; role/password provisioning is external.
\set ON_ERROR_STOP on
BEGIN;
ALTER ROLE :"runtime_role" NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM :"runtime_role";
GRANT USAGE ON SCHEMA public TO :"runtime_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"runtime_role";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"runtime_role";
REVOKE UPDATE, DELETE, TRUNCATE ON public.audit_log FROM :"runtime_role";
REVOKE UPDATE, DELETE, TRUNCATE ON public.audit_chain_entries FROM :"runtime_role";
REVOKE INSERT, DELETE, TRUNCATE, UPDATE ON public.audit_chain_state FROM :"runtime_role";
GRANT UPDATE (last_audit_id, last_hash, entry_count) ON public.audit_chain_state TO :"runtime_role";
-- Durable scoring evidence may only change execution/lease fields.
REVOKE UPDATE, DELETE, TRUNCATE ON public.scoring_jobs FROM :"runtime_role";
GRANT UPDATE (result_id, route_mac, state, attempts, attempt_limit, available_at,
              lease_token, lease_until, failure_code, updated_at) ON public.scoring_jobs TO :"runtime_role";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migration_role" IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"runtime_role";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migration_role" IN SCHEMA public
  GRANT SELECT, USAGE ON SEQUENCES TO :"runtime_role";
ALTER ROLE :"runtime_role" SET statement_timeout = '30s';
ALTER ROLE :"runtime_role" SET lock_timeout = '5s';
ALTER ROLE :"runtime_role" SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE :"runtime_role" SET search_path = pg_catalog, public;
COMMIT;
-- Assert as the runtime login: no inherited privilege or ownership may override these grants.
SELECT current_database(), rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls
FROM pg_roles WHERE rolname = :'runtime_role';
SELECT pg_has_role(:'runtime_role', 'pg_read_server_files', 'MEMBER') AS read_server_files,
       pg_has_role(:'runtime_role', 'pg_write_server_files', 'MEMBER') AS write_server_files,
       pg_has_role(:'runtime_role', 'pg_execute_server_program', 'MEMBER') AS execute_server_program,
       has_schema_privilege(:'runtime_role', 'public', 'CREATE') AS schema_create,
       has_table_privilege(:'runtime_role', 'public.audit_log', 'TRUNCATE') AS audit_truncate;
