// Package clients keeps the unmodified Go drivers of the MySQL and SQL Server
// protocol tests in this module's requirements (tools/install_client_drivers.py).
package clients

import (
	_ "github.com/go-sql-driver/mysql"
	_ "github.com/microsoft/go-mssqldb"
)
