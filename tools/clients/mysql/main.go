// go-sql-driver/mysql, unmodified, against the server of
// tools/test_mysql_clients.py. Arguments: HOST PORT USER PASSWORD DATABASE.
// Prints one "name<TAB>value" line for each observation.
package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net"
	"os"
	"time"

	"github.com/go-sql-driver/mysql"
)

func see(name string, value any) { fmt.Printf("%s\t%v\n", name, value) }

func must(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func failure(err error) string {
	var refused *mysql.MySQLError
	if errors.As(err, &refused) {
		return fmt.Sprintf("%d %s", refused.Number, refused.SQLState)
	}
	return fmt.Sprint(err)
}

func main() {
	config := mysql.NewConfig()
	config.Net, config.Addr = "tcp", net.JoinHostPort(os.Args[1], os.Args[2])
	config.User, config.Passwd, config.DBName = os.Args[3], os.Args[4], os.Args[5]
	config.ParseTime, config.MultiStatements = true, true
	config.Collation = "utf8mb4_general_ci"
	config.MaxAllowedPacket = 0 // asks SELECT @@max_allowed_packet
	config.ConnectionAttributes = "program_name:ramsql-test"
	db, err := sql.Open("mysql", config.FormatDSN())
	must(err)
	defer db.Close()
	db.SetMaxOpenConns(1)
	ctx := context.Background()
	must(db.PingContext(ctx))

	_, err = db.Exec("CREATE TABLE go_items (id INT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(40) NOT NULL UNIQUE, price DECIMAL(10,2), ratio DOUBLE, seen DATETIME(6), born DATE, raw_bytes BLOB, ubig BIGINT UNSIGNED)")
	must(err)
	// Arguments go through a prepared statement (interpolateParams is off).
	seen := time.Date(2024, 2, 29, 13, 14, 15, 123456000, time.UTC)
	result, err := db.Exec("INSERT INTO go_items (email, price, ratio, seen, born, raw_bytes, ubig) VALUES (?, ?, ?, ?, ?, ?, ?)",
		"it's \\ ש ?", "12.34", -0.25, seen, seen.Truncate(24*time.Hour), []byte{0, 255, 39, 92}, uint64(18446744073709551615))
	must(err)
	id, _ := result.LastInsertId()
	affected, _ := result.RowsAffected()
	see("insert", fmt.Sprint(id, affected))

	var email, price string
	var ratio float64
	var when, born time.Time
	var raw []byte
	var big uint64
	must(db.QueryRow("SELECT email, price, ratio, seen, born, raw_bytes, ubig FROM go_items WHERE id = ?", 1).Scan(&email, &price, &ratio, &when, &born, &raw, &big))
	see("row", fmt.Sprint(email == "it's \\ ש ?", " ", price, " ", ratio, " ", when.Format(time.RFC3339Nano), " ", born.Format("2006-01-02"), " ", raw, " ", big))

	_, err = db.Exec("INSERT INTO go_items (email) VALUES (?), (?)", "a@b", "c@d")
	must(err)
	result, err = db.Exec("UPDATE go_items SET price = 12.34")
	must(err)
	affected, _ = result.RowsAffected()
	see("changed", affected)
	var none sql.NullString
	must(db.QueryRow("SELECT ratio FROM go_items WHERE id = ?", 2).Scan(&none))
	see("null", none.Valid)

	rows, err := db.Query("SELECT id, email, price, seen, ubig FROM go_items LIMIT 0")
	must(err)
	types, err := rows.ColumnTypes()
	must(err)
	for _, column := range types {
		nullable, _ := column.Nullable()
		see("type "+column.Name(), fmt.Sprint(column.DatabaseTypeName(), " ", nullable))
	}
	must(rows.Close())

	statement, err := db.Prepare("SELECT id FROM client_rows WHERE id = ?")
	must(err)
	total := 0
	for index := 1; index <= 50; index++ {
		var value int
		must(statement.QueryRow(index).Scan(&value))
		total += value
	}
	must(statement.Close())
	see("repeated", total)

	rows, err = db.Query("SELECT 1; SELECT 'two'")
	must(err)
	several := ""
	for {
		for rows.Next() {
			var value string
			must(rows.Scan(&value))
			several += value + " "
		}
		if !rows.NextResultSet() {
			break
		}
	}
	must(rows.Err())
	see("several results", several)

	_, err = db.Exec("SELEC 1")
	see("syntax", failure(err))
	_, err = db.Exec("INSERT INTO go_items (email) VALUES (?)", "a@b")
	see("duplicate", failure(err))

	transaction, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelSerializable})
	must(err)
	_, err = transaction.Exec("DELETE FROM go_items")
	must(err)
	must(transaction.Rollback())
	var count int
	must(db.QueryRow("SELECT count(*) FROM go_items").Scan(&count))
	see("after rollback", count)
}
