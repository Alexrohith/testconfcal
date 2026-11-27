# Staging PostgreSQL Integration Tests

Run the PostgreSQL-only integration suite from `backend/` in PowerShell:

```powershell
$env:CONFCAL_ENV = "staging"
python -m unittest discover -s integration_tests -p "test_staging_postgres.py" -v
```

The suite loads the database URL only through the staging runtime configuration.
Before writing fixtures, it verifies the PostgreSQL URL matches
`CONFCAL_STAGING_PROJECT_REF`, connects to PostgreSQL, checks the session
timezone is UTC, and requires a role with superuser or `BYPASSRLS` privileges.
It aborts before fixture creation if any guard fails.

Tests create uniquely marked `.invalid` user records and conference records,
exercise database operations directly, and remove only those fixtures in
teardown. They do not send email, invoke background workers, run migrations,
or change schema. Keep this suite separate from SQLite unit-test discovery.
