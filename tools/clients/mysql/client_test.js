// mysql2, unmodified, against the server of tools/test_mysql_clients.py.
// NODE_PATH=$RAMSQL_CLIENTS_NODE node client_test.js HOST PORT USER PASSWORD DATABASE
// Prints one "name<TAB>value" line for each observation.
'use strict';
const mysql = require('mysql2/promise');
const [host, port, user, password, database] = process.argv.slice(2);
const see = (name, value) => console.log(`${name}\t${typeof value === 'string' ? value : JSON.stringify(value)}`);

async function failure(db, text) {
  try {
    await db.query(text);
    return 'accepted';
  } catch (error) {
    return `${error.errno} ${error.sqlState} ${error.code}`;
  }
}

async function main() {
  const options = { host, port: Number(port), user, password, database, multipleStatements: true, dateStrings: true, supportBigNumbers: true };
  const db = await mysql.createConnection(options);
  await db.query('CREATE TABLE node_items (id INT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(40) NOT NULL UNIQUE, price DECIMAL(10,2), big BIGINT, seen DATETIME(6), raw_bytes BLOB, doc JSON)');
  let [result] = await db.query("INSERT INTO node_items (email, price) VALUES ('a@b', 1.5), ('c@d', 2)");
  see('insert', [result.affectedRows, result.insertId]);
  [result] = await db.query('UPDATE node_items SET price = 2');
  // mysql2 asks for matched rows; the changed ones come from the message.
  see('update', [result.affectedRows, result.changedRows]);
  const [, fields] = await db.query('SELECT i.id, i.email AS mail, i.price, i.id + 1 AS next FROM node_items i ORDER BY i.id');
  see('columns', fields.map((f) => [f.name, f.orgName, f.table, f.orgTable, f.columnType, f.orgTable ? f.flags & 3 : null]));

  [result] = await db.execute('INSERT INTO node_items (email, price, big, seen, raw_bytes, doc) VALUES (?, ?, ?, ?, ?, ?)',
    ["it's \\ \u05e9 ?", '3.25', '-9223372036854775808', '2024-02-29 13:14:15.123456', Buffer.from([0, 255, 39, 92]), '{}']);
  see('execute insert', [result.affectedRows, result.insertId]);
  const [rows] = await db.execute('SELECT email, price, big, seen, raw_bytes, doc FROM node_items WHERE id = ?', [3]);
  see('execute', [rows[0].email, rows[0].price, String(rows[0].big), rows[0].seen, rows[0].raw_bytes.toString('hex'), rows[0].doc]);
  const [nulls] = await db.execute('SELECT price, doc FROM node_items WHERE big IS NULL AND id > ? ORDER BY id', [0]);
  see('execute nulls', nulls);
  // The same statement again: prepared once, executed many times.
  let total = 0;
  for (let index = 0; index < 50; index += 1) total += (await db.execute('SELECT id FROM client_rows WHERE id = ?', [index + 1]))[0][0].id;
  see('repeated', total);

  const [several] = await db.query("SELECT 1 AS one; UPDATE node_items SET price = 5 WHERE id = 1; SELECT ';' AS two");
  see('several results', [several[0], several[1].affectedRows, several[2]]);
  see('syntax', await failure(db, 'SELEC 1'));
  see('duplicate', await failure(db, "INSERT INTO node_items (email) VALUES ('a@b')"));
  see('second fails', await failure(db, 'SELECT 1; SELECT * FROM node_missing; SELECT 3'));
  await db.ping();

  await db.beginTransaction();
  await db.query('DELETE FROM node_items');
  await db.rollback();
  see('after rollback', (await db.query('SELECT count(*) AS n FROM node_items'))[0]);

  // Rows as they arrive.
  let streamed = 0;
  await new Promise((resolve, reject) => {
    db.connection.query('SELECT a.id, b.words FROM client_rows a JOIN client_rows b ON b.id <= 20').stream()
      .on('data', () => { streamed += 1; }).on('end', resolve).on('error', reject);
  });
  see('streamed', streamed);

  await db.query('SET @before = 1');
  await db.changeUser({ user, password, database });
  see('after change user', (await db.query('SELECT 7 AS seven'))[0]);
  await db.end();

  // A pool gives connections back and takes them again.
  const pool = mysql.createPool({ ...options, connectionLimit: 2 });
  const answers = await Promise.all(Array.from({ length: 10 }, (_, index) => pool.query('SELECT ? AS n', [index])));
  see('pool', answers.map(([[row]]) => row.n));
  await pool.end();
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
