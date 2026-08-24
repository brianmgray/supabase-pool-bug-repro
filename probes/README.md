# Probes

Three variations on `repro.js` used to narrow down what actually triggers the
ghost row, discussed in
[supabase/supavisor#1051](https://github.com/supabase/supavisor/issues/1051).

They all need the `credits` table from `schema.sql` and the same `.env` as the
main repro.

## The finding

**The ghost row only appears when the client uses prepared statements.**

Measured against a Supabase project on PostgreSQL 17.6 (Seoul, Nano), two
independent batches of 10 and 6 runs:

| | ghost rows | apparent commits |
|---|---|---|
| `prepare: true` (postgres.js default) | **10 / 16 runs** | 42 |
| `prepare: false` | **0 / 16 runs** | 32 |

The apparent-commit totals are the clearest part: the prepared path reports
exactly 10 more "successful" commits than the unprepared path over the same
number of runs, and there were exactly 10 ghosts. The extra commits *are* the
ghosts. Nothing else differs between the two arms.

That points at the extended-protocol path in transaction mode rather than at SSI
conflict-detection timing. SERIALIZABLE may simply be what makes the failure
visible, by producing the aborts that then go unreported.

## The probes

### `repro-noprepare.js`

`repro.js` with one option changed:

```js
const sql = postgres(url, { max: 10, prepare: false });
```

```bash
POOL=transaction node probes/repro-noprepare.js
```

Run it against `repro.js` a few times each — that is where the table above comes
from. **`prepare: false` is a usable workaround** for postgres.js users on the
transaction pooler, though 16 runs is not proof of absence.

### `pid-probe.js`

Tests whether the transaction is being split across server backends: records
`pg_backend_pid()` and `txid_current()` immediately after `BEGIN` and again just
before `COMMIT`, then verifies every row on a separate connection. If a ghost
transaction showed two different PIDs, the `COMMIT` reached a backend that never
saw the `INSERT`.

```bash
POOL=transaction node probes/pid-probe.js
POOL=transaction PREPARE=false node probes/pid-probe.js
```

**This did not produce a usable answer, and that is itself informative.** With
the instrumentation in place the bug stopped reproducing entirely — 0 ghosts in
12 runs — so no ghost was ever captured with PIDs attached. Two extra round-trips
inside the transaction are enough to close the window, which says the trigger
depends on the short pipelined sequence `BEGIN` / `SELECT` / `INSERT ...
RETURNING` / `COMMIT` with nothing in between.

### `psycopg2-probe.py`

The same race from Python. psycopg2 does not send named prepared statements by
default, and it does not reproduce the bug — every transaction either committed
and persisted, or failed cleanly with `40001`. That is the control for the table
above.

```bash
pip install psycopg2-binary
TRANSACTION_POOL_URL=... SESSION_POOL_URL=... python probes/psycopg2-probe.py
```

## What is still unknown

Distinguishing "the `COMMIT`'s error response was dropped" from "the `COMMIT`
reached a different server connection" needs Supavisor-side visibility that a
client cannot get. Correlating a ghost transaction against the pooler's
server-connection assignment and the backend's actual commit or abort should
settle it.
