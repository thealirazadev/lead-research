# Migrations

One Alembic history per part that owns tables, run through `teamcore.schema` (there is no
`alembic.ini`). Add a revision with `<team> db revision <history> -m "what changes"
[--autogenerate]`, review it, then check it with the test suite (it fails when the migrations and
the table definitions disagree, on SQLite and on Postgres).

Name new constraints and indexes explicitly so they are the same on every database.
