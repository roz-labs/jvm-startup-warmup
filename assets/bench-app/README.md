# bench-app

A sample Spring Boot 4.2 application for learning: Web MVC + JDBC (`JdbcClient`) + validation + actuator + cache.
It is a teaching tool. Its parts (self-warmup runner, seeded database template, load generator endpoints) are not a
recipe for a real service.

Domain: category, product, customer, order, order line. Data is persistent and lives in the database; the application
does not touch the database at startup (the connection pool opens on the first request). Schema:
`src/main/resources/db/schema.sql`. Deterministic data (20 categories, 2000 products, 500 customers, 500 orders;
`bench.seed.*`) is generated only with `--bench.seed.enabled=true` and only if the tables are empty. `lab.py` does this
once into a template database and copies that template before every run.

| Endpoint | What it does |
|---|---|
| `GET /api/products?category=&page=&size=` | paged list, category join |
| `GET /api/products/{id}` | single product, `@Cacheable` |
| `GET /api/products/search?q=` | `LIKE` search |
| `POST /api/orders` | validation + transaction + conditional stock decrement (`stock >= ?`) + insert |
| `GET /api/orders/{id}` | detail with joins |
| `GET /api/customers/{id}/orders` | paged list |
| `GET /api/stats/top-products?limit=` | aggregate SQL |
| `GET /actuator/health/readiness` | readiness probe |

The port is read from `$PORT` (default 8080). The database is given with `DB_URL`, `DB_USER`, `DB_PASSWORD`
(default `jdbc:postgresql://localhost:5432/bench`, `bench`/`bench`). The jar contains both the Postgres and H2 drivers.

With `-Dbench.startup-trace=true` Spring's startup steps are recorded and can be read from `GET /actuator/startup`
(or `scripts/startup-steps.py`). `./mvnw -Paot package` generates Spring AOT code; run it with
`-Dspring.aot.enabled=true`.

When ready, the application prints one machine-readable line:
`BENCH_READY jvmUptimeMs=... springReadyMs=... pid=...`

The request mix of the load generator: 35% product detail, 25% product list, 15% search, 10% create order,
7% order detail, 5% customer orders, 3% statistics. The statistics query aggregates only the last 1000 orders;
orders grow during the load, so aggregating the whole table would slow down every second and distort the warmup curve.
