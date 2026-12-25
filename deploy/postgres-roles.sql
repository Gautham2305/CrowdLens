\set ON_ERROR_STOP on
\getenv app_password POSTGRES_APP_PASSWORD
\getenv control_password POSTGRES_CONTROL_PASSWORD
\getenv auth_password POSTGRES_AUTH_PASSWORD
\getenv billing_password POSTGRES_BILLING_PASSWORD
\getenv platform_password POSTGRES_PLATFORM_PASSWORD

-- Safe to run again, on a new database and before an upgrade of an older one. It then resets each password.
SELECT format('CREATE ROLE %I LOGIN', name) FROM unnest(ARRAY['crowdlens_app', 'crowdlens_control', 'crowdlens_auth',
    'crowdlens_billing', 'crowdlens_platform']) AS name WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = name) \gexec

-- Only the worker's control role can bypass row security. The API never receives its DSN.
ALTER ROLE crowdlens_app LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS PASSWORD :'app_password';
ALTER ROLE crowdlens_control LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB BYPASSRLS PASSWORD :'control_password';
-- Request-path services. Grants and row policies come from migration 017.
ALTER ROLE crowdlens_auth LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS PASSWORD :'auth_password';
ALTER ROLE crowdlens_billing LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS PASSWORD :'billing_password';
ALTER ROLE crowdlens_platform LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS PASSWORD :'platform_password';
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO crowdlens_app, crowdlens_control;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO crowdlens_control;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO crowdlens_control;
