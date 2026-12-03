-- Least-privilege PostgreSQL roles for Zebra (#336). Idempotent; run as a superuser with psql:
--
--   { printf '\set owner_pw %s\n\set app_pw %s\n' "$OWNER_PW" "$APP_PW"; cat roles.sql; } \
--     | psql -v ON_ERROR_STOP=1 -U postgres -d postgres -f -
--
-- Optional psql variables (defaults below): db, owner, app. Passwords go in on stdin, never on a
-- command line. Re-running updates the passwords and re-applies every grant.
--
--   owner (zebra_owner): owns the database and the public schema; used only by `migrate`.
--   app   (zebra_app):   DML only (SELECT / INSERT / UPDATE / DELETE, sequences); no DDL, no
--                        TEMP, not superuser, not a member of pg_execute_server_program,
--                        pg_read_server_files or pg_write_server_files. Web and daemon use it.
--
-- pgvector is created here by the superuser, so the owner never needs superuser either.

\if :{?db}
\else
  \set db zebra
\endif
\if :{?owner}
\else
  \set owner zebra_owner
\endif
\if :{?app}
\else
  \set app zebra_app
\endif
\if :{?owner_pw}
\else
  DO $$ BEGIN RAISE EXCEPTION 'roles.sql: set owner_pw and app_pw'; END $$;
\endif
\if :{?app_pw}
\else
  DO $$ BEGIN RAISE EXCEPTION 'roles.sql: set owner_pw and app_pw'; END $$;
\endif

SELECT format('CREATE ROLE %I LOGIN', :'owner')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'owner') \gexec
SELECT format('CREATE ROLE %I LOGIN', :'app')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app') \gexec

ALTER ROLE :"owner" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD :'owner_pw';
ALTER ROLE :"app" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD :'app_pw';
-- Never members of the server-file / server-program roles (a superuser could have granted them).
SET client_min_messages = error;  -- "has not been granted membership" warnings on a clean run
REVOKE pg_execute_server_program, pg_read_server_files, pg_write_server_files FROM :"app";
REVOKE pg_execute_server_program, pg_read_server_files, pg_write_server_files FROM :"owner";
RESET client_min_messages;

SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'owner')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db') \gexec
ALTER DATABASE :"db" OWNER TO :"owner";
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
-- CONNECT only: no CREATE (schemas) and no TEMPORARY (temp tables) for the app.
GRANT CONNECT ON DATABASE :"db" TO :"app";

\connect :"db"

SET client_min_messages = warning;
CREATE EXTENSION IF NOT EXISTS vector;

ALTER SCHEMA public OWNER TO :"owner";
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO :"app";

-- Existing objects (a re-run after migrations) ...
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"app";
-- ... and everything the owner creates later (each migration).
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app";
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"app";
