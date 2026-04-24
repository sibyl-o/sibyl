-- MLflow backend store schema for Sibyl.
--
-- Run once against the `sibyl` database on sibyl-db-1:
--   docker exec -i sibyl-db-1 psql -U sibyl -d sibyl < deploy/postgres/init_mlflow_schema.sql
--
-- MLflow manages its own tables inside this schema on first server
-- start. Using `IF NOT EXISTS` makes this script idempotent.

CREATE SCHEMA IF NOT EXISTS mlflow AUTHORIZATION sibyl;
