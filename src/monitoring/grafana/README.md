# Grafana Monitoring

Set unique values for `GRAFANA_ADMIN_PASSWORD` and `GRAFANA_DB_PASSWORD` in
`.env`, then build and start the monitoring profile:

```sh
docker compose --profile monitoring up -d --build
```

Grafana is bound to the VM's localhost. From your computer, connect to the VM
with port forwarding and leave the session open:

```sh
ssh -L 3000:127.0.0.1:3000 user@vm
```

Open `http://localhost:3000` and sign in as `GRAFANA_ADMIN_USER` (default
`admin`) using `GRAFANA_ADMIN_PASSWORD`. The database reader password is only
used by provisioned services and is never entered in the Grafana UI.

The **Application Data View** dashboard shows application table counts from
Flask's `GET /database/summary` endpoint through the provisioned Infinity
datasource. It refreshes hourly to avoid repeating full-table counts on the
30-second operational monitoring dashboard. It does not expand the PostgreSQL
reader's permissions beyond the monitoring tables.

The **Kafka Rejections** dashboard shows the share of consumed Kafka course-log
records the consumer rejected, and the counts by reason, from `monitoring_runs`.
Its alerts fire when the rolling 15-minute rate is above 10% (warning) or 20%
(critical) with at least 100 records consumed.

The **Gender Fairness** dashboard shows the rolling 24-hour popularity-route
precision@20 for women and men and the relative gap between them, with the 5%
fairness requirement drawn as a line (a visual indicator only, with no alert).
A gap above 15% for 1 hour sends a critical alert to Discord.

View service logs with:

```sh
docker compose logs -f monitoring-worker grafana grafana-database-init
```

Stop the monitoring profile without deleting its data:

```sh
docker compose --profile monitoring down
```

Adding `--volumes` also deletes PostgreSQL and Grafana's persistent state and
should only be used when that data is intentionally disposable.
