// Does the ghost-row transaction stay on one Postgres backend?
//
// The ghost only appears when the client uses prepared statements (postgres.js
// default). So the earlier question — is the transaction split across server
// connections? — has to be asked on that path specifically, not on a driver
// that never triggers it.
//
// Each transaction records pg_backend_pid() and txid_current() immediately
// after BEGIN and again just before COMMIT, then every row is checked on a
// separate connection. If a ghost transaction shows two different PIDs, the
// COMMIT reached a backend that never saw the INSERT.
//
//   POOL=transaction node pid-probe.js
//   POOL=transaction PREPARE=false node pid-probe.js

import 'dotenv/config';
import postgres from 'postgres';
import { randomUUID } from 'crypto';

const pool = process.env.POOL ?? 'transaction';
const url =
  pool === 'session'
    ? process.env.SESSION_POOL_URL
    : process.env.TRANSACTION_POOL_URL;
const prepare = process.env.PREPARE !== 'false';

const sql = postgres(url, { max: 10, prepare });
// A second, independent client for verification, so a ghost cannot be masked by
// reading back through the same pooled connection that wrote it.
const verify = postgres(process.env.SESSION_POOL_URL, { max: 2 });

const CONCURRENCY = 8;
const HOLD = 10;

async function main() {
  const customerId = `pidprobe-${randomUUID()}`;
  await sql`
    INSERT INTO credits (customer_id, amount, type, idempotency_key)
    VALUES (${customerId}, 100, 'GRANT', ${`grant-${randomUUID()}`})
  `;

  const rows = await Promise.all(
    Array.from({ length: CONCURRENCY }, async (_, i) => {
      const key = `hold-${i}-${randomUUID()}`;
      const rec = { i, key };
      try {
        await sql.begin('isolation level serializable', async (tx) => {
          const [a] = await tx`SELECT pg_backend_pid() AS pid, txid_current() AS txid`;
          rec.pidStart = a.pid;
          rec.txidStart = a.txid;

          const [{ balance }] = await tx`
            SELECT COALESCE(SUM(amount), 0)::int AS balance
            FROM credits WHERE customer_id = ${customerId}
          `;
          if (balance < HOLD) throw new Error('insufficient');

          const [row] = await tx`
            INSERT INTO credits (customer_id, amount, type, idempotency_key)
            VALUES (${customerId}, ${-HOLD}, 'HELD', ${key})
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
          `;
          rec.returned = row ? row.id : null;

          const [b] = await tx`SELECT pg_backend_pid() AS pid, txid_current() AS txid`;
          rec.pidEnd = b.pid;
          rec.txidEnd = b.txid;
        });
        rec.commit = 'ok';
      } catch (err) {
        rec.commit = err.code === '40001' ? '40001 serialization' : String(err.message).slice(0, 40);
      }
      return rec;
    }),
  );

  const persisted = new Set(
    (await verify`SELECT idempotency_key FROM credits WHERE customer_id = ${customerId}`).map(
      (r) => r.idempotency_key,
    ),
  );

  console.log(`\npool=${pool}  prepare=${prepare}`);
  console.log('#  commit               returned  pidStart  pidEnd    txidStart  txidEnd    persisted');
  let ghosts = 0;
  let moved = 0;
  for (const r of rows.sort((a, b) => a.i - b.i)) {
    const ok = persisted.has(r.key);
    const apparent = r.commit === 'ok' && r.returned != null;
    if (apparent && !ok) ghosts++;
    const shifted = r.pidStart && r.pidEnd && r.pidStart !== r.pidEnd;
    if (shifted) moved++;
    console.log(
      `${String(r.i).padEnd(3)}${String(r.commit).padEnd(21)}${String(r.returned).padEnd(10)}` +
        `${String(r.pidStart).padEnd(10)}${String(r.pidEnd).padEnd(10)}` +
        `${String(r.txidStart).padEnd(11)}${String(r.txidEnd).padEnd(11)}` +
        `${ok ? 'yes' : 'NO'}${shifted ? '   <-- PID CHANGED' : ''}`,
    );
  }
  console.log(`\nghost rows: ${ghosts}`);
  console.log(`transactions whose backend PID changed mid-transaction: ${moved}`);

  await sql.end();
  await verify.end();
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
