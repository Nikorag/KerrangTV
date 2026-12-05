# Using PostgreSQL instead of SQLite

By default everything is stored in a SQLite file in the data volume. If you would rather keep it in a PostgreSQL server (to back it up with your other databases, keep the data off the container's disk, or run the app on a node with throw-away storage), point the app at one with environment variables. Nothing else changes.

This is an alternative database for **one** application instance. It does not make the app a cluster: run exactly one replica (see [Limitations](#limitations)).

## Turning it on

Set either `DATABASE_URL`, or `DB_HOST` plus the parts. If neither is set the app uses SQLite, exactly as before.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | *(empty)* | A full connection URL, e.g. `postgresql://kerrang:secret@db.example:5432/kerrang?sslmode=require`. Wins over the parts below |
| `DB_HOST` | *(empty)* | Server host name. Setting it selects PostgreSQL |
| `DB_PORT` | `5432` | |
| `DB_NAME` | `kerrang` | Database name |
| `DB_USER` | `kerrang` | |
| `DB_PASSWORD` | *(empty)* | Password. Or use `DB_PASSWORD_FILE` |
| `DB_PASSWORD_FILE` | *(empty)* | Path of a file holding the password (a Docker or Kubernetes secret mounted as a file). Wins over `DB_PASSWORD` |
| `DB_SSLMODE` | *(empty)* | `disable`, `prefer`, `require`, `verify-full`... as in libpq. Empty = the server's default behaviour |
| `DB_SCHEMA` | *(empty)* | Keep the tables in this schema instead of `public`. Created if missing. Useful to share one database with other apps |

The database itself must already exist and the user must be able to create tables in it (or in `DB_SCHEMA`). The app creates its tables on first start and upgrades them itself afterwards (versioned migrations, the same ones SQLite uses).

The startup log and the control room never show the password.

### Docker Compose

`docker-compose.postgres.yml` adds a PostgreSQL container next to the app and wires them together:

```sh
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d
```

Set `POSTGRES_PASSWORD` in `.env` first (the default is only for trying it out). The PostgreSQL data lives in the `kerrang-pg` volume. The app waits for the database to be healthy before it starts.

To use a server you already have, skip that file and set `DATABASE_URL` (or the `DB_*` variables) in `.env`; `docker-compose.yml` passes them through.

### Kubernetes

Keep the single-replica Deployment in `deploy/kubernetes.yaml` and add the database variables, with the password from a Secret:

```yaml
          env:
            - name: DB_HOST
              value: postgres.databases.svc
            - name: DB_NAME
              value: kerrang
            - name: DB_USER
              value: kerrang
            - name: DB_PASSWORD
              valueFrom:
                secretKeyRef: { name: kerrang-db, key: password }
            - name: DB_SSLMODE
              value: require
```

The pod still needs its volume for local media, the generated station ident and caches, but the library, schedule, settings, accounts and API key now live in PostgreSQL, so losing that volume costs nothing but local files.

## Moving an existing SQLite install across

The copy tool reads the SQLite file (it is only read) and writes everything into an **empty** PostgreSQL database: library, schedule and history, settings, accounts, API key, polls, messages, requests, still-image scan results. Sessions and rate-limit counters are not copied, so everyone signs in again.

1. Create the empty database and user on your PostgreSQL server.
2. Start the container as usual once with the `DB_*` / `DATABASE_URL` variables **added**, or run the tool from any machine that can reach both the SQLite file and the server:

```sh
# inside the running container (it already has the SQLite file at /data/kerrang.db and the variables set)
docker exec -it kerrang-tv-00s python -m app.dbcopy

# or from a checkout, pointing at a copy of the file
DATABASE_URL=postgresql://kerrang:secret@db:5432/kerrang python -m app.dbcopy --from ./kerrang.db
```

3. Restart the app with the PostgreSQL variables set. It carries on where it left off: same library, same channel schedules, same settings.

The tool refuses to run if the target already has library items, so it cannot overwrite a database in use. The SQLite file is left in place; delete it when you are happy. To go back, remove the PostgreSQL variables: the app returns to the SQLite file (which will not have anything done after the switch).

**Do the switch while nobody is watching if you can.** The app must be stopped between the copy and the restart (or the copy repeated into a fresh database), or changes made in between stay behind in SQLite.

## Backups

Back up the database with your usual PostgreSQL tools (`pg_dump`, snapshots, WAL archiving). Then the data volume only holds local media and caches. *Library → Export library (JSON)* still works for a portable manifest.

## Behaviour and differences

- **Single connection.** The app talks to PostgreSQL over one connection, from its event loop, like it does with SQLite. A restart of the server is survived: the connection is re-opened on the next query. Latency to the server matters a little, because queries wait on the network: keep it on the same host or network (a LAN round trip is fine, a trip across the internet is not a good idea).
- **Transactions.** Multi-step changes (planning the schedule, inserting a vote winner, closing a poll) run in a transaction and roll back together, as with SQLite.
- **Case.** Searching the library and usernames ignore case on both databases.
- **Ordering.** Library lists sorted by a column that can be empty (year, last checked) put empty values last on PostgreSQL and first on SQLite.
- **Timestamps** are stored as double-precision seconds on both.
- **Tests.** The whole test suite also runs against PostgreSQL: `TEST_DATABASE_URL=postgresql://user:pw@host/db pytest` (each test gets its own schema, removed at the end).

## Limitations

- One application instance only. There is no leader election, and some state is held in the process (the schedule's candidate cache, the settings cache, the running encoders, import jobs), so a second instance would not see changes made through the first until it restarted, would run its own encoders and could plan the schedule twice. Do not scale the Deployment above one, and do not run a DaemonSet.
- PostgreSQL 13 or newer is expected (tested on 16).
- Uploaded logos and local media are still files in the data volume, not in the database.
