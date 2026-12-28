// MySqlConnector, unmodified, against the server of
// tools/test_mysql_clients.py. Arguments: HOST PORT USER PASSWORD DATABASE.
// Prints one "name<TAB>value" line for each observation.
using System.Globalization;
using MySqlConnector;

CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
void See(string name, object? value) => Console.WriteLine($"{name}\t{value}");

var login = new MySqlConnectionStringBuilder
{
    Server = args[0], Port = uint.Parse(args[1]), UserID = args[2], Password = args[3], Database = args[4],
    SslMode = MySqlSslMode.Disabled, AllowPublicKeyRetrieval = true, ApplicationName = "ramsql-test", MaximumPoolSize = 1,
};

string Failure(MySqlConnection db, string text)
{
    try
    {
        using var command = new MySqlCommand(text, db);
        command.ExecuteNonQuery();
        return "accepted";
    }
    catch (MySqlException error)
    {
        return $"{error.Number} {error.SqlState}";
    }
}

int Run(MySqlConnection db, string text)
{
    using var command = new MySqlCommand(text, db);
    return command.ExecuteNonQuery();
}

object? One(MySqlConnection db, string text)
{
    using var command = new MySqlCommand(text, db);
    return command.ExecuteScalar();
}

using (var db = new MySqlConnection(login.ConnectionString))
{
    db.Open();
    Run(db, "CREATE TABLE net_items (id INT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(40) NOT NULL UNIQUE, price DECIMAL(10,2), ratio DOUBLE, seen DATETIME(6), clock TIME, raw_bytes BLOB, ubig BIGINT UNSIGNED, flag BOOLEAN)");
    using (var insert = new MySqlCommand("INSERT INTO net_items (email, price, ratio, seen, clock, raw_bytes, ubig, flag) VALUES (@email, @price, @ratio, @seen, @clock, @raw, @ubig, @flag)", db))
    {
        insert.Parameters.AddWithValue("@email", "it's \\ \u05e9 ?");
        insert.Parameters.AddWithValue("@price", 12.34m);
        insert.Parameters.AddWithValue("@ratio", -0.25);
        insert.Parameters.AddWithValue("@seen", new DateTime(2024, 2, 29, 13, 14, 15).AddTicks(1234560));
        insert.Parameters.AddWithValue("@clock", new TimeSpan(1, 2, 3));
        insert.Parameters.AddWithValue("@raw", new byte[] { 0, 255, 39, 92 });
        insert.Parameters.AddWithValue("@ubig", ulong.MaxValue);
        insert.Parameters.AddWithValue("@flag", true);
        insert.Prepare();
        See("insert", $"{insert.ExecuteNonQuery()} {insert.LastInsertedId}");
        insert.Parameters["@email"].Value = "nulls";
        foreach (var name in new[] { "@price", "@ratio", "@seen", "@clock", "@raw", "@ubig", "@flag" }) insert.Parameters[name].Value = DBNull.Value;
        See("insert nulls", $"{insert.ExecuteNonQuery()} {insert.LastInsertedId}");
    }
    using (var select = new MySqlCommand("SELECT id, email, price, ratio, seen, clock, raw_bytes, ubig, flag FROM net_items WHERE id = @id", db))
    {
        select.Parameters.AddWithValue("@id", 1);
        select.Prepare();
        using (var row = select.ExecuteReader())
        {
            row.Read();
            See("types", string.Join(" ", Enumerable.Range(0, row.FieldCount).Select(row.GetDataTypeName)));
            See("row", $"{row.GetInt32(0)} {row.GetString(1) == "it's \\ \u05e9 ?"} {row.GetDecimal(2)} {row.GetDouble(3)} {row.GetDateTime(4):yyyy-MM-dd HH:mm:ss.ffffff} {row.GetTimeSpan(5)} {Convert.ToHexString((byte[])row[6])} {row.GetUInt64(7)} {row.GetBoolean(8)}");
        }
        select.Parameters["@id"].Value = 2;
        using (var row = select.ExecuteReader())
        {
            row.Read();
            See("nulls", Enumerable.Range(0, row.FieldCount).Count(row.IsDBNull));
        }
    }
    // Matched rows, as the driver asks (UseAffectedRows is off).
    See("matched", Run(db, "UPDATE net_items SET price = 12.34"));
    using (var several = new MySqlCommand("SELECT 1; UPDATE net_items SET price = 1 WHERE id = 1; SELECT 'two'", db))
    using (var rows = several.ExecuteReader())
    {
        var seen = new List<string>();
        do
        {
            while (rows.Read()) seen.Add(rows.GetValue(0).ToString()!);
        } while (rows.NextResult());
        See("several results", string.Join(" ", seen));
    }
    See("syntax", Failure(db, "SELEC 1"));
    See("duplicate", Failure(db, "INSERT INTO net_items (email) VALUES ('nulls')"));
    See("ping", db.Ping());
    using (var transaction = db.BeginTransaction())
    {
        using var delete = new MySqlCommand("DELETE FROM net_items", db, transaction);
        delete.ExecuteNonQuery();
        transaction.Rollback();
    }
    See("after rollback", One(db, "SELECT count(*) FROM net_items"));
    // Left open for the pool, which resets the session (COM_RESET_CONNECTION).
    Run(db, "START TRANSACTION");
    Run(db, "DELETE FROM net_items");
}
using (var db = new MySqlConnection(login.ConnectionString))
{
    db.Open();
    See("after reset", One(db, "SELECT count(*) FROM net_items"));
}
