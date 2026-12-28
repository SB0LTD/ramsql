// MySQL Connector/J, unmodified, against the server of tools/test_mysql_clients.py.
// java -cp $RAMSQL_CLIENTS_JAVA ClientTest.java HOST PORT USER PASSWORD DATABASE
// Prints one "name<TAB>value" line for each observation.
import java.math.BigDecimal;
import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.sql.*;
import java.util.Arrays;
import java.util.Properties;

public class ClientTest {
    static void see(String name, Object value) {
        System.out.println(name + "\t" + value);
    }

    static String failure(Connection db, String text) throws SQLException {
        try (Statement statement = db.createStatement()) {
            statement.execute(text);
            return "accepted";
        } catch (SQLException error) {
            return error.getErrorCode() + " " + error.getSQLState();
        }
    }

    public static void main(String[] a) throws Exception {
        String url = "jdbc:mysql://" + a[0] + ":" + a[1] + "/" + a[4];
        Properties login = new Properties();
        login.setProperty("user", a[2]);
        login.setProperty("password", a[3]);
        login.setProperty("sslMode", "DISABLED");
        login.setProperty("allowPublicKeyRetrieval", "true");
        login.setProperty("connectionAttributes", "program_name:ramsql-test");
        try (Connection db = DriverManager.getConnection(url, login)) {
            text(db);
        }
        login.setProperty("useServerPrepStmts", "true");
        login.setProperty("useCursorFetch", "true");
        login.setProperty("allowMultiQueries", "true");
        try (Connection db = DriverManager.getConnection(url, login)) {
            prepared(db);
            session(db);
        }
    }

    static void text(Connection db) throws SQLException {
        try (Statement statement = db.createStatement()) {
            statement.execute("CREATE TABLE java_items (id INT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(40) NOT NULL UNIQUE, price DECIMAL(10,2))");
            see("insert", statement.executeUpdate("INSERT INTO java_items (email, price) VALUES ('a@b', 1.50), ('c@d', NULL)", Statement.RETURN_GENERATED_KEYS));
            try (ResultSet keys = statement.getGeneratedKeys()) {
                keys.next();
                see("generated", keys.getInt(1));
            }
            // Connector/J asks for matched rows unless useAffectedRows is set.
            see("matched", statement.executeUpdate("UPDATE java_items SET price = 1.50 WHERE id = 1"));
            try (ResultSet rows = statement.executeQuery("SELECT i.id, i.email AS mail, i.price FROM java_items AS i ORDER BY i.id")) {
                ResultSetMetaData meta = rows.getMetaData();
                for (int column = 1; column <= meta.getColumnCount(); column++) {
                    see("column" + column, meta.getColumnLabel(column) + " " + meta.getColumnName(column) + " " + meta.getTableName(column) + " " +
                        meta.getColumnTypeName(column) + " " + meta.isNullable(column) + " " + meta.isAutoIncrement(column) + " " +
                        meta.getPrecision(column) + " " + meta.getScale(column));
                }
                rows.next();
                see("row1", rows.getInt(1) + " " + rows.getString(2) + " " + rows.getBigDecimal(3));
                rows.next();
                see("row2", rows.getInt(1) + " " + rows.getString(2) + " " + rows.getBigDecimal(3));
            }
        }
        see("syntax", failure(db, "SELEC 1"));
        see("table", failure(db, "SELECT * FROM java_missing"));
        see("duplicate", failure(db, "INSERT INTO java_items (email) VALUES ('a@b')"));
        see("second statement", failure(db, "SELECT 1; SELECT 2"));
    }

    static void prepared(Connection db) throws Exception {
        try (Statement statement = db.createStatement()) {
            statement.execute("CREATE TABLE java_kinds (id INT PRIMARY KEY, small SMALLINT, big BIGINT, ubig BIGINT UNSIGNED, price DECIMAL(10,2), ratio DOUBLE," +
                " born DATE, seen DATETIME(6), clock TIME, words TEXT, short VARCHAR(20), raw_bytes BLOB, flag BOOLEAN)");
        }
        try (PreparedStatement insert = db.prepareStatement("INSERT INTO java_kinds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")) {
            see("parameters", insert.getParameterMetaData().getParameterCount());
            insert.setInt(1, 1);
            insert.setShort(2, (short) -5);
            insert.setLong(3, Long.MIN_VALUE);
            insert.setObject(4, new BigInteger("18446744073709551615"));
            insert.setBigDecimal(5, new BigDecimal("12.34"));
            insert.setDouble(6, -0.25);
            insert.setDate(7, Date.valueOf("2024-02-29"));
            insert.setTimestamp(8, Timestamp.valueOf("2024-02-29 13:14:15.123456"));
            insert.setTime(9, Time.valueOf("01:02:03"));
            insert.setString(10, "it's \\ \"\u05e9\" ?;");
            insert.setString(11, "abc");
            insert.setBytes(12, new byte[] { 0, -1, 39, 92 });
            insert.setBoolean(13, true);
            see("prepared insert", insert.executeUpdate());
            insert.setInt(1, 2);
            for (int column = 2; column <= 13; column++) insert.setNull(column, Types.NULL);
            insert.executeUpdate();
            // A stream goes as COM_STMT_SEND_LONG_DATA.
            insert.setInt(1, 3);
            insert.setBinaryStream(12, new java.io.ByteArrayInputStream("streamed".getBytes(StandardCharsets.US_ASCII)));
            insert.executeUpdate();
        }
        try (PreparedStatement select = db.prepareStatement("SELECT * FROM java_kinds WHERE id = ?")) {
            select.setInt(1, 1);
            try (ResultSet row = select.executeQuery()) {
                row.next();
                see("kinds", row.getInt(1) + "|" + row.getShort(2) + "|" + row.getLong(3) + "|" + row.getObject(4) + "|" + row.getBigDecimal(5) + "|" + row.getDouble(6) +
                    "|" + row.getDate(7) + "|" + row.getTimestamp(8) + "|" + row.getTime(9) + "|" + row.getString(10).equals("it's \\ \"\u05e9\" ?;") + "|" + row.getString(11) +
                    "|" + Arrays.toString(row.getBytes(12)) + "|" + row.getBoolean(13));
            }
            select.setInt(1, 2);
            try (ResultSet row = select.executeQuery()) {
                row.next();
                int nulls = 0;
                for (int column = 1; column <= 13; column++) if (row.getObject(column) == null) nulls++;
                see("nulls", nulls);
            }
            select.setInt(1, 3);
            try (ResultSet row = select.executeQuery()) {
                row.next();
                see("streamed", new String(row.getBytes(12), StandardCharsets.US_ASCII));
            }
        }
        // A read-only cursor: COM_STMT_EXECUTE and COM_STMT_FETCH by 7 rows.
        try (PreparedStatement select = db.prepareStatement("SELECT id FROM client_rows ORDER BY id")) {
            select.setFetchSize(7);
            long total = 0;
            int count = 0;
            try (ResultSet rows = select.executeQuery()) {
                while (rows.next()) {
                    total += rows.getInt(1);
                    count++;
                }
            }
            see("cursor", count + " " + total);
        }
        db.setAutoCommit(false);
        try (PreparedStatement batch = db.prepareStatement("INSERT INTO java_items (email, price) VALUES (?, ?)")) {
            for (int index = 0; index < 5; index++) {
                batch.setString(1, "batch" + index);
                batch.setInt(2, index);
                batch.addBatch();
            }
            see("batch", Arrays.toString(batch.executeBatch()));
        }
        db.rollback();
        db.setAutoCommit(true);
        try (Statement statement = db.createStatement(); ResultSet rows = statement.executeQuery("SELECT count(*) FROM java_items")) {
            rows.next();
            see("after rollback", rows.getLong(1));
        }
    }

    static void session(Connection db) throws SQLException {
        try (Statement statement = db.createStatement()) {
            boolean rows = statement.execute("SELECT 1; UPDATE java_items SET price = 9 WHERE id = 1; SELECT 'two'");
            StringBuilder out = new StringBuilder();
            while (true) {
                if (rows) {
                    try (ResultSet result = statement.getResultSet()) {
                        result.next();
                        out.append(result.getString(1)).append(' ');
                    }
                } else {
                    int count = statement.getUpdateCount();
                    if (count == -1) break;
                    out.append('u').append(count).append(' ');
                }
                rows = statement.getMoreResults();
            }
            see("several results", out.toString().trim());
        }
        see("valid", db.isValid(5));
        db.setTransactionIsolation(Connection.TRANSACTION_SERIALIZABLE);
        see("isolation", db.getTransactionIsolation());
        db.setTransactionIsolation(Connection.TRANSACTION_READ_COMMITTED);
        see("isolation again", db.getTransactionIsolation());
        db.setCatalog(db.getCatalog());
        see("product", db.getMetaData().getDatabaseProductName() + " " + db.getMetaData().getDatabaseMajorVersion());
    }
}
