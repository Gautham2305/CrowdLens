-- Development only: the account that the application uses, with the password from .env.example.
-- Row rules apply to it, as in production.
CREATE ROLE crowdlens_app LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 'change_me_local_app';
