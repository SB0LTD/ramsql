"""MySQL's SQL on RAMSQL's MySQL port: schemas, statements and answers.

  python tools/test_mysql_dialect.py --binary PATH [--report FILE] [--only AREA]

Each area runs its statements in order over PyMySQL in a database of its own.
Every statement has a fixed expectation (rows as MySQL's text protocol sends
them, or MySQL's error number). With a reference server the same statements
run there too: then the expectation itself is checked, and statements marked
REFERENCE are compared row by row with what that MySQL answers.

Environment (tools/run_dialect_tests.py):
  RAMSQL_REQUIRE_CLIENTS=1  a missing driver or reference server is a failure
  RAMSQL_MYSQL_REFERENCE    mysql://user:password@host:port, a real MySQL 8
What could not run is reported as skipped, never as passed.
docs/MYSQL_DIALECT.md lists what the port does not do; an area below holds
statements for those limits too, so a silent wrong answer would show.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import traceback
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))


class Marker:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return self.name


OK = Marker("OK")                # runs; the rows are not compared
REFERENCE = Marker("REFERENCE")  # the rows must be the reference server's


class Error:
    """MySQL's number for the failure."""

    def __init__(self, code):
        self.code = code

    def __repr__(self):
        return f"error {self.code}"


class Rows:
    """Affected rows."""

    def __init__(self, count):
        self.count = count

    def __repr__(self):
        return f"{self.count} rows affected"


def one(*cells):
    return [tuple(cells)]


AREAS = {}

AREAS["lexing"] = [
    ("SELECT 'it''s', \"dq\", 'a\\'b', 'tab\\tx', '\\%'", one("it's", "dq", "a'b", "tab\tx", "\\%")),
    ("SELECT 1 # comment\n + 1", one("2")),
    ("SELECT 1 -- comment\n + 2", one("3")),
    ("SELECT 5--1", one("6")),
    ("SELECT /* c */ 1 /*!40101 + 3 */ /*!99999 + 100 */", one("4")),
    ("SELECT _utf8mb4'x', N'y', 'a' 'b'", one("x", "y", "ab")),
    ("SELECT HEX(x'4d7953'), HEX(0x4D79), b'101' + 0, 0x10 + 0", one("4D7953", "4D79", "5", "16")),
    ("SELECT 1 AS `odd ``name`, 2 AS 'quoted'", one("1", "2")),
    ("SELECT .5, 1.50, 1e3, 1.5e-2", one("0.5", "1.50", "1000", "0.015")),
    ("SELECT FROM WHERE", Error(1064)),
    ("SELECT `unclosed", Error(1064)),
]

AREAS["expressions"] = [
    ("SELECT 1/2, 7 DIV 2, 7 MOD 3, -7 % 3, 5.5 DIV 2", one("0.5000", "3", "1", "-1", "2")),
    ("SELECT 1/0, 1 DIV 0, 5 MOD 0", one(None, None, None)),
    ("SELECT NULL <=> NULL, 1 <=> NULL, 1 <=> 1, NOT NULL", one("1", "0", "1", None)),
    ("SELECT 1 || 0, 1 && 0, !1, 1 XOR 1, 1 XOR 0, NULL OR 1", one("1", "0", "0", "0", "1", "1")),
    ("SELECT '10' + 5, '3abc' + 1, '1.5' * 2, 'x' + 0", one("15", "4", "3", "0")),
    ("SELECT 'abc' = 'ABC', 'abc' = BINARY 'ABC', 'a' < 'B', 'a' = 'a '", REFERENCE),
    ("SELECT '10' = 10, '2' > '10', 2 > 10, '1a' = 1, NULL = NULL", one("1", "1", "0", "1", None)),
    ("SELECT 'abc' REGEXP '^A', 'abc' NOT REGEXP 'z', 'abc' RLIKE 'b.'", one("1", "1", "1")),
    ("SELECT 'abc' LIKE 'AB%', 'a_c' LIKE 'a\\_c', 'abc' LIKE 'a\\_c', 'a%' LIKE 'a|%' ESCAPE '|'", one("1", "1", "0", "1")),
    ("SELECT 6 & 3, 6 | 3, 6 ^ 3, 1 << 4, 256 >> 4, ~0", one("2", "7", "5", "16", "16", "18446744073709551615")),
    ("SELECT TRUE, FALSE, NOT 0, IF(0, 'a', 'b'), IF(NULL, 1, 2)", one("1", "0", "1", "b", "2")),
    ("SELECT IFNULL(NULL, 'x'), NULLIF(1, 1), COALESCE(NULL, 2), ISNULL(NULL)", one("x", None, "2", "1")),
    ("SELECT 5 BETWEEN 1 AND 9, 3 IN (1, 2, 3), 'B' IN ('a', 'b'), 4 NOT IN (1, NULL)", one("1", "1", "1", None)),
    ("SELECT GREATEST(1, 5, 3), LEAST(4, 2, 8), GREATEST('a', 'b'), LEAST(1, NULL)", one("5", "2", "b", None)),
    ("SELECT CASE 2 WHEN 1 THEN 'a' WHEN 2 THEN 'b' END, CASE WHEN 0 THEN 1 END", one("b", None)),
    ("SELECT 9223372036854775807 + 1", Error(1690)),
    ("SELECT @x := 5", one("5")),
    ("SELECT @x + 1, @missing", one("6", None)),
]

AREAS["functions"] = [
    ("SELECT CONCAT('a', 1, 'b'), CONCAT('a', NULL), CONCAT_WS('-', 'a', NULL, 'b')", one("a1b", None, "a-b")),
    ("SELECT SUBSTRING_INDEX('www.example.com', '.', 2), SUBSTRING_INDEX('www.example.com', '.', -2)", one("www.example", "example.com")),
    ("SELECT FIND_IN_SET('b', 'a,b,c'), FIELD('c', 'a', 'b', 'c'), ELT(2, 'x', 'y'), ELT(9, 'x')", one("2", "3", "y", None)),
    ("SELECT LPAD('7', 3, '0'), RPAD('ab', 4, '-'), LPAD('abcd', 2, 'x')", one("007", "ab--", "ab")),
    ("SELECT HEX('MySQL'), HEX(255), HEX(UNHEX('4D79')), HEX(CAST('a' AS BINARY))", one("4D7953514C", "FF", "4D79", "61")),
    ("SELECT MD5('a'), SHA1('a'), SHA2('a', 256)", one("0cc175b9c0f1b6a831c399e269772661", "86f7e437faa5a7fce15d1ddcb9eaeaea377667b8",
                                                     "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb")),
    ("SELECT LENGTH('hé'), CHAR_LENGTH('hé'), UPPER('é'), LCASE('AB'), ASCII('A'), CHAR(77 USING utf8mb4)", one("3", "2", "É", "ab", "65", "M")),
    ("SELECT LOCATE('b', 'abcb'), LOCATE('b', 'abcb', 3), INSTR('foobar', 'BAR'), POSITION('o' IN 'foo')", one("2", "4", "4", "2")),
    ("SELECT LEFT('abcdef', 2), RIGHT('abcdef', 2), MID('abcdef', 2, 3), SUBSTR('abcdef', -2), SUBSTRING('abc' FROM 2 FOR 1)", one("ab", "ef", "bcd", "ef", "b")),
    ("SELECT REPLACE('aXbX', 'X', '-'), REVERSE('abc'), REPEAT('ab', 2), TRIM('  x '), TRIM(LEADING 'x' FROM 'xxa'), SPACE(2), INSERT('Quadratic', 3, 4, 'What')",
     one("a-b-", "cba", "abab", "x", "a", "  ", "QuWhattic")),
    ("SELECT ROUND(2.5), ROUND(-2.5), ROUND(1.235, 2), TRUNCATE(1.999, 1), CEIL(1.2), FLOOR(-1.2), ABS(-3), SIGN(-9), POW(2, 3), MOD(10, 3)",
     one("3", "-3", "1.24", "1.9", "2", "-2", "3", "-1", "8", "1")),
    ("SELECT CONV('ff', 16, 10), BIN(5), OCT(8), CRC32('MySQL'), FORMAT(12345.678, 2), STRCMP('a', 'b')", one("255", "101", "10", "3259397556", "12,345.68", "-1")),
    ("SELECT CAST('12' AS SIGNED), CAST('2024-01-02' AS DATE), CONVERT('7', UNSIGNED), CAST(3 AS CHAR), CAST('1.239' AS DECIMAL(5,2))", one("12", "2024-01-02", "7", "3", "1.24")),
    ("SELECT DATE_FORMAT('2024-03-05 04:06:07', '%Y/%m/%d %H:%i:%s'), DATE_FORMAT('2024-03-05', '%W %M %e %y %D %j')", one("2024/03/05 04:06:07", "Tuesday March 5 24 5th 065")),
    ("SELECT STR_TO_DATE('05,3,2024', '%d,%m,%Y'), DATEDIFF('2024-03-01', '2024-02-01'), TO_DAYS('2024-01-01')", one("2024-03-05", "29", "739251")),
    ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 MONTH), DATE_SUB('2024-01-01', INTERVAL 1 DAY), ADDDATE('2024-01-01', 5)", one("2024-02-29", "2023-12-31", "2024-01-06")),
    ("SELECT '2024-01-01' + INTERVAL 90 MINUTE, DATE '2024-01-01' + INTERVAL 1 DAY, DATE_ADD('2024-01-01 00:00:00', INTERVAL '1:30' HOUR_MINUTE)",
     one("2024-01-01 01:30:00", "2024-01-02", "2024-01-01 01:30:00")),
    ("SELECT TIMESTAMPDIFF(MONTH, '2024-01-31', '2024-03-30'), TIMESTAMPDIFF(HOUR, '2024-01-01', '2024-01-02 03:00:00'), TIMESTAMPADD(WEEK, 1, '2024-01-01')", one("1", "27", "2024-01-08")),
    ("SELECT YEAR('2024-05-06'), QUARTER('2024-05-06'), DAYOFWEEK('2024-05-06'), LAST_DAY('2024-02-05'), WEEKDAY('2024-05-06'), WEEK('2024-05-06'), DAYNAME('2024-05-06')",
     one("2024", "2", "2", "2024-02-29", "0", "18", "Monday")),
    ("SELECT EXTRACT(YEAR_MONTH FROM '2024-05-06'), HOUR('10:20:30'), SEC_TO_TIME(3661), TIME_TO_SEC('01:01:01'), MAKEDATE(2024, 60)", one("202405", "10", "01:01:01", "3661", "2024-02-29")),
    ("SELECT DATE_FORMAT('2024-02-30', '%Y'), DATEDIFF('nonsense', '2024-01-01')", one(None, None)),
    ("SET time_zone = '+00:00'", OK),
    ("SELECT UNIX_TIMESTAMP('1970-01-02 00:00:00'), FROM_UNIXTIME(86400), FROM_UNIXTIME(0, '%Y'), CONVERT_TZ('2024-01-01 00:00:00', '+00:00', '+02:00')",
     one("86400", "1970-01-02 00:00:00", "1970", "2024-01-01 02:00:00")),
    ("SELECT NOW() = CURRENT_TIMESTAMP, LENGTH(NOW(3)), CURDATE() = DATE(NOW()), LENGTH(UTC_TIMESTAMP())", one("1", "23", "1", "19")),
    ("SELECT LENGTH(UUID()), DATABASE() IS NOT NULL, CONNECTION_ID() > 0, LENGTH(VERSION()) > 0", one("36", "1", "1", "1")),
    ("SELECT JSON_EXTRACT('{\"a\": [1, 2]}', '$.a[1]'), JSON_UNQUOTE(JSON_EXTRACT('{\"a\": \"x\"}', '$.a')), JSON_EXTRACT('{}', '$.a')", one("2", "x", None)),
    ("SELECT JSON_LENGTH('[1,2,3]'), JSON_VALID('{'), JSON_CONTAINS('[1,2]', '2'), JSON_TYPE('[1]'), JSON_KEYS('{\"a\": 1, \"b\": 2}')", one("3", "0", "1", "ARRAY", '["a", "b"]')),
    ("SELECT JSON_OBJECT('k', 1), JSON_ARRAY(1, 'a', NULL), JSON_SET('{\"a\": 1}', '$.b', 2), JSON_REMOVE('{\"a\": 1, \"b\": 2}', '$.a')",
     one('{"k": 1}', '[1, "a", null]', '{"a": 1, "b": 2}', '{"b": 2}')),
    ("SELECT INET_ATON('10.0.0.1'), INET_NTOA(167772161), TO_BASE64('abc'), FROM_BASE64('YWJj')", one("167772161", "10.0.0.1", "YWJj", "abc")),
    ("SELECT NO_SUCH_FUNCTION(1)", Error(1305)),
]

# Shapes of common applications' tables, written for this test.
AREAS["blog"] = [
    ("""CREATE TABLE wp_posts (
  ID bigint(20) unsigned NOT NULL auto_increment,
  post_author bigint(20) unsigned NOT NULL default '0',
  post_date datetime NOT NULL default '2000-01-01 00:00:00',
  post_content longtext NOT NULL,
  post_title text NOT NULL,
  post_status varchar(20) NOT NULL default 'publish',
  post_name varchar(200) NOT NULL default '',
  menu_order int(11) NOT NULL default '0',
  PRIMARY KEY  (ID),
  KEY post_name (post_name(191)),
  KEY type_status_date (post_status,post_date,ID)
) DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_520_ci""", OK),
    ("""CREATE TABLE wp_options (
  option_id bigint(20) unsigned NOT NULL auto_increment,
  option_name varchar(191) NOT NULL default '',
  option_value longtext NOT NULL,
  autoload varchar(20) NOT NULL default 'yes',
  PRIMARY KEY  (option_id),
  UNIQUE KEY option_name (option_name),
  KEY autoload (autoload)
) DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_520_ci""", OK),
    ("INSERT INTO `wp_options` (`option_name`, `option_value`, `autoload`) VALUES ('siteurl', 'http://x', 'yes') ON DUPLICATE KEY UPDATE `option_name` = VALUES(`option_name`), `option_value` = VALUES(`option_value`), `autoload` = VALUES(`autoload`)", Rows(1)),
    ("INSERT INTO `wp_options` (`option_name`, `option_value`, `autoload`) VALUES ('siteurl', 'http://y', 'yes') ON DUPLICATE KEY UPDATE `option_name` = VALUES(`option_name`), `option_value` = VALUES(`option_value`), `autoload` = VALUES(`autoload`)", Rows(2)),
    ("SELECT option_name, option_value FROM wp_options WHERE autoload IN ( 'yes', 'on', 'auto' )", one("siteurl", "http://y")),
    ("INSERT INTO `wp_posts` (`post_author`, `post_date`, `post_content`, `post_title`, `post_name`) VALUES (1, '2024-05-01 10:00:00', 'Body', 'Hello', 'hello'), (1, '2024-06-01 10:00:00', 'More', 'World', 'world')", Rows(2)),
    ("SELECT LAST_INSERT_ID()", one("1")),
    ("SELECT SQL_CALC_FOUND_ROWS  wp_posts.ID FROM wp_posts  WHERE 1=1  AND ((wp_posts.post_status = 'publish'))  ORDER BY wp_posts.post_date DESC LIMIT 0, 1", one("2")),
    ("SELECT FOUND_ROWS()", one("2")),
    ("SELECT YEAR(post_date) AS `year`, MONTH(post_date) AS `month`, count(ID) as posts FROM wp_posts WHERE post_status = 'publish' GROUP BY YEAR(post_date), MONTH(post_date) ORDER BY post_date DESC", Error(1055)),
    ("SELECT YEAR(post_date) AS `year`, MONTH(post_date) AS `month`, count(ID) as posts FROM wp_posts GROUP BY `year`, `month` ORDER BY `year` DESC, `month` DESC", [("2024", "6", "1"), ("2024", "5", "1")]),
    ("SHOW FULL COLUMNS FROM `wp_options`", REFERENCE),
    ("SHOW INDEX FROM wp_posts WHERE Key_name = 'type_status_date'", OK),
    ("DESCRIBE wp_posts", OK),
]

AREAS["laravel"] = [
    ("create table `users` (`id` bigint unsigned not null auto_increment primary key, `name` varchar(255) not null, `email` varchar(255) not null, `email_verified_at` timestamp null, `remember_token` varchar(100) null, `created_at` timestamp null, `updated_at` timestamp null) default character set utf8mb4 collate 'utf8mb4_unicode_ci'", OK),
    ("alter table `users` add unique `users_email_unique`(`email`)", OK),
    ("create table `posts` (`id` bigint unsigned not null auto_increment primary key, `user_id` bigint unsigned not null, `state` enum('draft', 'live') not null default 'draft', `tags` json null, `score` double null, `price` decimal(8, 2) unsigned null, `deleted_at` timestamp null) default character set utf8mb4 collate 'utf8mb4_unicode_ci'", OK),
    ("alter table `posts` add constraint `posts_user_id_foreign` foreign key (`user_id`) references `users` (`id`) on delete cascade", OK),
    ("alter table `posts` add index `posts_state_index`(`state`)", OK),
    ("select exists (select 1 from information_schema.tables where table_schema = schema() and table_name = 'users' and table_type in ('BASE TABLE', 'SYSTEM VERSIONED')) as `exists`", one("1")),
    ("insert into `users` (`name`, `email`, `updated_at`, `created_at`) values ('Ann', 'ann@x.com', '2024-01-01 00:00:00', '2024-01-01 00:00:00')", Rows(1)),
    ("insert into `users` (`name`, `email`) values ('Dup', 'ANN@x.com')", Error(1062)),
    ("insert into `posts` (`user_id`, `state`, `tags`, `price`) values (1, 'live', '[\"a\", \"b\"]', 9.99)", Rows(1)),
    ("insert into `posts` (`user_id`) values (77)", Error(1452)),
    ("insert into `posts` (`user_id`, `state`) values (1, 'gone')", Error(1265)),
    ("select * from `posts` where json_contains(`tags`, '\"a\"') and `posts`.`deleted_at` is null limit 1", OK),
    ("select `posts`.`id`, `users`.`name` from `posts` inner join `users` on `users`.`id` = `posts`.`user_id` where `state` = 'live'", one("1", "Ann")),
    ("select count(*) as aggregate from `users`", one("1")),
    ("update `users` set `name` = 'Anna', `users`.`updated_at` = '2024-02-02 00:00:00' where `id` = 1", Rows(1)),
    ("insert into `users` (`id`, `name`, `email`) values (1, 'B', 'b@x.com') on duplicate key update `name` = values(`name`)", Rows(2)),
    ("delete from `users` where `id` = 1", Rows(1)),
    ("select count(*) from `posts`", one("0")),
    ("select `column_name` as `name`, `data_type` as `type_name`, `column_type` as `type`, `is_nullable` as `nullable`, `column_default` as `default`, `extra` as `extra` from information_schema.columns where table_schema = schema() and table_name = 'posts' order by ordinal_position asc", REFERENCE),
    ("select kc.constraint_name as `name`, group_concat(kc.column_name order by kc.ordinal_position) as `columns`, kc.referenced_table_name as `foreign_table`, rc.update_rule as `on_update`, rc.delete_rule as `on_delete` from information_schema.key_column_usage kc join information_schema.referential_constraints rc on kc.constraint_schema = rc.constraint_schema and kc.constraint_name = rc.constraint_name where kc.table_schema = schema() and kc.table_name = 'posts' and kc.referenced_table_name is not null group by kc.constraint_name, kc.referenced_table_name, rc.update_rule, rc.delete_rule",
     one("posts_user_id_foreign", "user_id", "users", "NO ACTION", "CASCADE")),
    ("drop table if exists `posts`, `users`", OK),
]

AREAS["django"] = [
    ("CREATE TABLE `app_item` (`id` bigint AUTO_INCREMENT NOT NULL PRIMARY KEY, `name` varchar(100) NOT NULL, `count` integer UNSIGNED NOT NULL CHECK (`count` >= 0), `seen` bool NOT NULL, `at` datetime(6) NOT NULL, `ref` char(32) NOT NULL, `span` bigint NOT NULL, `ip` char(39) NULL)", OK),
    ("CREATE TABLE `app_child` (`id` bigint AUTO_INCREMENT NOT NULL PRIMARY KEY, `item_id` bigint NOT NULL)", OK),
    ("ALTER TABLE `app_child` ADD CONSTRAINT `app_child_item_id_fk` FOREIGN KEY (`item_id`) REFERENCES `app_item` (`id`)", OK),
    ("CREATE INDEX `app_item_name_idx` ON `app_item` (`name`)", OK),
    ("INSERT INTO `app_item` (`name`, `count`, `seen`, `at`, `ref`, `span`) VALUES ('One', 3, 1, '2024-01-02 03:04:05.678901', 'abc', 5)", Rows(1)),
    ("SELECT `app_item`.`id`, `app_item`.`seen`, `app_item`.`at` FROM `app_item` WHERE `app_item`.`name` LIKE BINARY 'One' LIMIT 21", one("1", "1", "2024-01-02 03:04:05.678901")),
    ("SELECT (1) AS `a` FROM `app_item` WHERE `app_item`.`name` = 'one' LIMIT 1", one("1")),
    ("INSERT INTO `app_item` (`name`, `count`, `seen`, `at`, `ref`, `span`) VALUES ('One', -3, 1, '2024-01-02', 'abc', 5)", Error(1264)),
    ("INSERT INTO `app_child` (`item_id`) VALUES (9)", Error(1452)),
    ("ALTER TABLE `app_item` ADD COLUMN `extra` varchar(10) DEFAULT 'x' NOT NULL", OK),
    ("ALTER TABLE `app_item` ALTER COLUMN `extra` DROP DEFAULT", OK),
    ("ALTER TABLE `app_item` MODIFY `name` varchar(120) NULL", OK),
    ("ALTER TABLE `app_item` RENAME COLUMN `extra` TO `more`", OK),
    ("SELECT `name`, `more` FROM `app_item`", one("One", "x")),
    ("SELECT DISTINCT engine FROM information_schema.tables WHERE table_name = 'app_item' AND table_schema = DATABASE()", one("InnoDB")),
    ("SELECT CAST(DATE_FORMAT(`app_item`.`at`, '%Y-%m-01') AS DATE) AS `m`, COUNT(*) FROM `app_item` GROUP BY `m`", one("2024-01-01", "1")),
    ("SELECT `id` FROM `app_item` ORDER BY `id` ASC LIMIT 18446744073709551615 OFFSET 1", []),
]

AREAS["dump"] = [
    ("/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */", OK),
    ("/*!50503 SET NAMES utf8mb4 */", OK),
    ("/*!40103 SET @OLD_TIME_ZONE=@@TIME_ZONE */", OK),
    ("/*!40103 SET TIME_ZONE='+00:00' */", OK),
    ("/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */", OK),
    ("/*!40014 SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0 */", OK),
    ("/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */", OK),
    ("DROP TABLE IF EXISTS `catalog_item`", OK),
    ("/*!50503 SET character_set_client = utf8mb4 */", OK),
    ("""CREATE TABLE `catalog_item` (
  `entity_id` int unsigned NOT NULL AUTO_INCREMENT COMMENT 'Entity ID',
  `store_id` smallint unsigned NOT NULL DEFAULT '0' COMMENT 'Store ID',
  `sku` varchar(64) DEFAULT NULL COMMENT 'SKU',
  `price` decimal(20,6) NOT NULL DEFAULT '0.000000' COMMENT 'Price',
  `is_on` smallint unsigned NOT NULL DEFAULT '1',
  `body` mediumtext,
  `data` varbinary(16) DEFAULT NULL,
  `created_at` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'Creation Time',
  `updated_at` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT 'Update Time',
  PRIMARY KEY (`entity_id`),
  UNIQUE KEY `ITEM_SKU_STORE` (`sku`,`store_id`),
  KEY `ITEM_STORE` (`store_id`),
  CONSTRAINT `ITEM_STORE_FK` FOREIGN KEY (`store_id`) REFERENCES `store` (`store_id`) ON DELETE CASCADE
) ENGINE=InnoDB AUTO_INCREMENT=4 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='Item Table'""", OK),
    ("LOCK TABLES `catalog_item` WRITE", OK),
    ("/*!40000 ALTER TABLE `catalog_item` DISABLE KEYS */", OK),
    ("INSERT INTO `catalog_item` VALUES (1,0,'A-1',10.500000,1,'x\\ny',_binary 'ab\\0c','2024-01-01 00:00:00','2024-01-01 00:00:00'),(3,1,'B',0.000000,0,NULL,NULL,'2024-01-02 00:00:00','2024-01-02 00:00:00')", Rows(2)),
    ("/*!40000 ALTER TABLE `catalog_item` ENABLE KEYS */", OK),
    ("UNLOCK TABLES", OK),
    ("""CREATE TABLE `store` (
  `store_id` smallint unsigned NOT NULL AUTO_INCREMENT,
  `code` varchar(32) DEFAULT NULL,
  PRIMARY KEY (`store_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""", OK),
    ("INSERT INTO `store` VALUES (0,'admin'),(1,'default')", Rows(2)),
    ("/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */", OK),
    ("/*!40101 SET SQL_MODE=@OLD_SQL_MODE */", OK),
    ("/*!40014 SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS */", OK),
    ("/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */", OK),
    ("SELECT entity_id, store_id, sku, price, HEX(data), body FROM catalog_item ORDER BY entity_id", [("1", "0", "A-1", "10.500000", "61620063", "x\ny"), ("3", "1", "B", "0.000000", None, None)]),
    ("INSERT INTO catalog_item (store_id, sku) VALUES (9, 'z')", Error(1452)),
    ("INSERT INTO catalog_item (store_id, sku) VALUES (1, 'z')", Rows(1)),
    ("SELECT LAST_INSERT_ID() >= 4", one("1")),
    ("DELETE FROM store WHERE store_id = 1", Rows(1)),
    ("SELECT COUNT(*) FROM catalog_item", one("1")),
    ("SHOW CREATE TABLE `store`", OK),
    ("SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME", [("catalog_item", "Item Table"), ("store", "")]),
    ("SHOW TABLES", [("catalog_item",), ("store",)]),
    ("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'", [("catalog_item", "BASE TABLE"), ("store", "BASE TABLE")]),
]

AREAS["types"] = [
    ("CREATE TABLE n (t TINYINT, tu TINYINT UNSIGNED, s SMALLINT, m MEDIUMINT, mu MEDIUMINT UNSIGNED, i INT, iu INT UNSIGNED, b BIGINT, bu BIGINT UNSIGNED, d DECIMAL(6,2), f FLOAT, g DOUBLE, y YEAR, bi BIT(8))", OK),
    ("INSERT INTO n VALUES (-128, 255, 32767, -8388608, 16777215, 2147483647, 4294967295, -9223372036854775808, 18446744073709551615, 1234.567, 1.5, 2.25, 2024, b'101')", Rows(1)),
    ("SELECT t, tu, s, m, mu, i, iu, b, bu, d, f, g, y, bi + 0 FROM n", one("-128", "255", "32767", "-8388608", "16777215", "2147483647", "4294967295", "-9223372036854775808", "18446744073709551615", "1234.57", "1.5", "2.25", "2024", "5")),
    ("INSERT INTO n (t) VALUES (128)", Error(1264)),
    ("INSERT INTO n (iu) VALUES (-1)", Error(1264)),
    ("INSERT INTO n (bu) VALUES (18446744073709551616)", Error(1264)),
    ("INSERT INTO n (i) VALUES ('abc')", Error(1366)),
    ("INSERT INTO n (d) VALUES (99999)", Error(1264)),
    ("INSERT INTO n (i) VALUES ('12')", Rows(1)),
    ("CREATE TABLE s (c CHAR(5), v VARCHAR(5) NOT NULL, x TINYTEXT, b BLOB, e ENUM('x','y'), z SET('a','b','c'), vb VARBINARY(4))", OK),
    ("INSERT INTO s VALUES ('ab ', 'ab ', 't', 'b', 2, 'c,a', 'ab')", Rows(1)),
    ("SELECT LENGTH(c), LENGTH(v), x, e, e + 0, z, LENGTH(vb) FROM s", one("2", "3", "t", "y", "2", "a,c", "2")),
    ("INSERT INTO s (v) VALUES ('toolong')", Error(1406)),
    ("INSERT INTO s (v) VALUES (NULL)", Error(1048)),
    ("INSERT INTO s (c) VALUES ('a')", Error(1364)),
    ("SELECT e FROM s WHERE e = 'Y'", one("y")),
    ("SELECT z FROM s WHERE FIND_IN_SET('a', z)", one("a,c")),
    ("CREATE TABLE dt (d DATE, t TIME, dt DATETIME, d6 DATETIME(6), ts TIMESTAMP NULL)", OK),
    ("INSERT INTO dt VALUES ('2024-01-02', '10:20:30', '2024-01-02 03:04:05.6', '2024-01-02 03:04:05.678901', '2024-01-02 03:04:05')", Rows(1)),
    ("SELECT d, t, dt, d6, ts FROM dt", one("2024-01-02", "10:20:30", "2024-01-02 03:04:06", "2024-01-02 03:04:05.678901", "2024-01-02 03:04:05")),
    ("INSERT INTO dt (d) VALUES ('2024-02-30')", Error(1292)),
    ("INSERT INTO dt (d) VALUES ('0000-00-00')", Error(1292)),
    ("SELECT COUNT(*) FROM dt WHERE dt >= '2024-01-02' AND d = '2024-01-02'", one("1")),
    ("SELECT dt + 0, d + 0 FROM dt", one("20240102030406", "20240102")),
    ("CREATE TABLE js (j JSON, a INT GENERATED ALWAYS AS (JSON_UNQUOTE(JSON_EXTRACT(j, '$.a'))) STORED)", OK),
]

AREAS["writes"] = [
    ("CREATE TABLE kv (k VARCHAR(20) PRIMARY KEY, v INT, n INT NOT NULL DEFAULT 0)", OK),
    ("INSERT INTO kv (k, v) VALUES ('a', 1), ('b', 2)", Rows(2)),
    ("INSERT IGNORE INTO kv (k, v) VALUES ('A', 9), ('c', 3)", Rows(1)),
    ("INSERT INTO kv (k, v) VALUES ('a', 5) ON DUPLICATE KEY UPDATE v = VALUES(v), n = n + 1", Rows(2)),
    ("INSERT INTO kv (k, v) VALUES ('a', 7) AS new ON DUPLICATE KEY UPDATE v = new.v + kv.v", Rows(2)),
    ("INSERT INTO kv (k, v) VALUES ('d', 1), ('d', 2) ON DUPLICATE KEY UPDATE v = v + VALUES(v)", Rows(3)),
    ("REPLACE INTO kv (k, v) VALUES ('b', 20)", Rows(2)),
    ("SELECT k, v, n FROM kv ORDER BY k", [("a", "12", "1"), ("b", "20", "0"), ("c", "3", "0"), ("d", "3", "0")]),
    ("UPDATE kv SET v = v + 1 ORDER BY k DESC LIMIT 2", Rows(2)),
    ("DELETE FROM kv ORDER BY v, k LIMIT 1", Rows(1)),
    ("SELECT k, v FROM kv ORDER BY k LIMIT 1, 2", [("b", "20"), ("d", "4")]),
    ("UPDATE kv SET v = v + 1, n = v WHERE k = 'd'", Rows(1)),
    ("SELECT v, n FROM kv WHERE k = 'd'", one("5", "5")),
    ("CREATE TABLE extra (k VARCHAR(20), w INT)", OK),
    ("INSERT INTO extra VALUES ('A', 100), ('b', 200)", Rows(2)),
    ("UPDATE kv JOIN extra e ON e.k = kv.k SET kv.v = e.w", Rows(2)),
    ("DELETE kv FROM kv INNER JOIN extra e ON e.k = kv.k WHERE e.w = 100", Rows(1)),
    ("SELECT k, v FROM kv ORDER BY k", [("b", "200"), ("d", "5")]),
    ("INSERT INTO kv SET k = 's', v = 1", Rows(1)),
    ("INSERT INTO kv SELECT CONCAT(k, '2'), w, 0 FROM extra", Rows(2)),
    ("INSERT INTO kv () VALUES ()", Error(1364)),
    ("CREATE TABLE seq (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, a INT)", OK),
    ("INSERT INTO seq VALUES (NULL, 1), (0, 2), (50, 3)", Rows(3)),
    ("INSERT INTO seq (a) VALUES (4)", Rows(1)),
    ("SELECT id FROM seq ORDER BY id", [("1",), ("2",), ("50",), ("51",)]),
    ("SELECT id FROM seq WHERE id IS NULL", []),
    ("ALTER TABLE seq AUTO_INCREMENT = 100", OK),
    ("INSERT INTO seq (a) VALUES (5)", Rows(1)),
    ("SELECT LAST_INSERT_ID(), ROW_COUNT()", one("100", "1")),
    ("TRUNCATE TABLE seq", OK),
    ("INSERT INTO seq (a) VALUES (1)", Rows(1)),
    ("SELECT id FROM seq", one("1")),
    ("SELECT * FROM missing", Error(1146)),
    ("SELECT missing FROM seq", Error(1054)),
    ("INSERT INTO seq (id) VALUES (1)", Error(1062)),
    ("INSERT INTO seq VALUES (1)", Error(1136)),
]

AREAS["queries"] = [
    ("CREATE TABLE sales (region VARCHAR(10), item VARCHAR(10), qty INT)", OK),
    ("INSERT INTO sales VALUES ('North', 'pen', 1), ('north', 'ink', 2), ('South', 'pen', 4), (NULL, 'pen', 8)", Rows(4)),
    ("SELECT region, SUM(qty) FROM sales GROUP BY region ORDER BY region", [(None, "8"), ("North", "3"), ("South", "4")]),
    ("SELECT item AS i, SUM(qty) AS total FROM sales GROUP BY i HAVING total > 2 ORDER BY total DESC", one("pen", "13")),
    ("SELECT item, SUM(qty) FROM sales GROUP BY item WITH ROLLUP", [("ink", "2"), ("pen", "13"), (None, "15")]),
    ("SELECT GROUP_CONCAT(qty ORDER BY qty DESC SEPARATOR '/'), GROUP_CONCAT(DISTINCT item ORDER BY item) FROM sales", one("8/4/2/1", "ink,pen")),
    ("SELECT COUNT(DISTINCT region), AVG(qty), MIN(item), MAX(qty) FROM sales", one("2", "3.7500", "ink", "8")),
    ("SELECT qty FROM sales HAVING qty > 3 ORDER BY qty", [("4",), ("8",)]),
    ("SELECT region FROM sales ORDER BY region DESC, qty LIMIT 1", one("South")),
    ("SELECT qty FROM sales WHERE region = 'NORTH' ORDER BY qty FOR UPDATE", [("1",), ("2",)]),
    ("SELECT qty FROM sales WHERE qty = '4' LOCK IN SHARE MODE", one("4")),
    ("SELECT DISTINCT region FROM sales WHERE region IS NOT NULL ORDER BY 1", [("North",), ("South",)]),
    ("SELECT qty FROM sales ORDER BY FIELD(qty, 4, 1), qty LIMIT 2", [("2",), ("8",)]),
    ("SELECT a.qty FROM sales a, sales b WHERE a.qty = b.qty * 2 AND a.qty > 4", one("8")),
    ("SELECT a.qty FROM sales a STRAIGHT_JOIN sales b USING (qty) WHERE a.qty = 1", one("1")),
    ("SELECT qty FROM sales USE INDEX () WHERE qty = 1", one("1")),
    ("WITH RECURSIVE c AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM c WHERE n < 3) SELECT SUM(n) FROM c", one("6")),
    ("SELECT item, ROW_NUMBER() OVER (PARTITION BY item ORDER BY qty) AS rn FROM sales ORDER BY item, rn", [("ink", "1"), ("pen", "1"), ("pen", "2"), ("pen", "3")]),
    ("(SELECT 1) UNION (SELECT 1) UNION ALL (SELECT 2)", [("1",), ("2",)]),
    ("SELECT region, qty FROM sales GROUP BY region", Error(1055)),
    ("SELECT ANY_VALUE(qty) IS NOT NULL FROM sales GROUP BY item", [("1",), ("1",)]),
    ("SELECT SUM(qty > 1) FROM sales", one("3")),
    ("SELECT 1 FROM DUAL WHERE 'a'", []),
    ("EXPLAIN SELECT * FROM sales WHERE qty = 1", OK),
    ("SELECT (SELECT qty FROM sales) AS x", Error(1242)),
]

AREAS["transactions"] = [
    ("CREATE TABLE tx (id INT PRIMARY KEY, a INT)", OK),
    ("START TRANSACTION", OK),
    ("INSERT INTO tx VALUES (1, 1)", Rows(1)),
    ("INSERT INTO tx VALUES (2, 2), (1, 3)", Error(1062)),
    ("INSERT INTO tx VALUES (3, 3)", Rows(1)),
    ("SAVEPOINT s", OK),
    ("DELETE FROM tx", Rows(2)),
    ("ROLLBACK TO SAVEPOINT s", OK),
    ("RELEASE SAVEPOINT s", OK),
    ("ROLLBACK TO SAVEPOINT s", Error(1305)),
    ("COMMIT", OK),
    ("SELECT id FROM tx ORDER BY id", [("1",), ("3",)]),
    ("SET autocommit = 0", OK),
    ("INSERT INTO tx VALUES (5, 5)", Rows(1)),
    ("CREATE TABLE commits (a INT)", OK),
    ("INSERT INTO tx VALUES (6, 6)", Rows(1)),
    ("ROLLBACK", OK),
    ("SET autocommit = 1", OK),
    ("SELECT id FROM tx ORDER BY id", [("1",), ("3",), ("5",)]),
    ("SELECT @@transaction_isolation, @@autocommit", one("REPEATABLE-READ", "1")),
    ("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED", OK),
    ("SELECT @@transaction_isolation", one("READ-COMMITTED")),
    ("START TRANSACTION READ ONLY", OK),
    ("INSERT INTO tx VALUES (7, 7)", Error(1792)),
    ("COMMIT", OK),
]

AREAS["schema changes"] = [
    ("CREATE TABLE p (id INT PRIMARY KEY)", OK),
    ("CREATE TABLE c (id INT PRIMARY KEY AUTO_INCREMENT, p_id INT, title VARCHAR(40) NOT NULL, KEY (p_id), CONSTRAINT c_p FOREIGN KEY (p_id) REFERENCES p (id) ON UPDATE CASCADE ON DELETE SET NULL)", OK),
    ("ALTER TABLE c ADD COLUMN views INT UNSIGNED NOT NULL DEFAULT 0, ADD COLUMN slug VARCHAR(20) NULL, ADD INDEX by_title (title)", OK),
    ("ALTER TABLE c CHANGE COLUMN slug handle VARCHAR(30) NOT NULL DEFAULT 'h', MODIFY title VARCHAR(80) NOT NULL", OK),
    ("SHOW COLUMNS FROM c", REFERENCE),
    ("SHOW COLUMNS FROM c LIKE 'handle'", one("handle", "varchar(30)", "NO", "", "h", "")),
    ("ALTER TABLE c DROP INDEX by_title, DROP COLUMN handle", OK),
    ("ALTER TABLE c DROP FOREIGN KEY c_p", OK),
    ("ALTER TABLE c RENAME INDEX p_id TO by_parent", OK),
    ("SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'c' ORDER BY INDEX_NAME", [("by_parent", "p_id"), ("PRIMARY", "id")]),
    ("CREATE TABLE copied LIKE c", OK),
    ("RENAME TABLE copied TO copies", OK),
    ("SHOW TABLES LIKE 'cop%'", one("copies")),
    ("CREATE OR REPLACE VIEW w AS SELECT id, title FROM c", OK),
    ("SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'VIEW'", one("w", "VIEW")),
    ("DROP VIEW w", OK),
    ("DROP TABLE copies", OK),
    ("DROP TABLE copies", Error(1051)),
    ("DROP TABLE IF EXISTS copies", OK),
    ("CREATE TABLE c (a INT)", Error(1050)),
    ("CREATE TABLE IF NOT EXISTS c (a INT)", OK),
    ("ALTER TABLE c ADD COLUMN title INT", Error(1060)),
    ("ALTER TABLE c DROP COLUMN nothing", Error(1091)),
    ("USE no_such_database", Error(1049)),
]

WAITING_KEY = "SELECT CONSTRAINT_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'child' AND REFERENCED_TABLE_NAME IS NOT NULL"

AREAS["foreign keys before their table"] = [
    ("SET foreign_key_checks = 0", OK),
    ("CREATE TABLE child (id INT PRIMARY KEY, p INT, KEY child_p (p), CONSTRAINT child_p FOREIGN KEY (p) REFERENCES parent (id) ON DELETE CASCADE)", OK),
    (WAITING_KEY, one("child_p", "p", "parent", "id")),
    ("SHOW CREATE TABLE child", REFERENCE),
    ("CREATE TABLE parent (id INT PRIMARY KEY)", OK),
    ("SET foreign_key_checks = 1", OK),
    ("INSERT INTO child VALUES (1, 1)", Error(1452)),
    ("DROP TABLE parent", Error(3730)),
    ("SET foreign_key_checks = 0", OK),
    ("DROP TABLE parent", OK),
    (WAITING_KEY, one("child_p", "p", "parent", "id")),
    ("CREATE TABLE forebear (id INT PRIMARY KEY)", OK),
    ("RENAME TABLE forebear TO parent", OK),
    ("SET foreign_key_checks = 1", OK),
    ("INSERT INTO child VALUES (1, 1)", Error(1452)),
    ("INSERT INTO parent VALUES (1)", Rows(1)),
    ("INSERT INTO child VALUES (1, 1)", Rows(1)),
    ("DELETE FROM parent", Rows(1)),
    ("SELECT COUNT(*) FROM child", one("0")),
    ("ALTER TABLE child DROP FOREIGN KEY child_p", OK),
    (WAITING_KEY, []),
    ("CREATE TABLE other (p INT, FOREIGN KEY (p) REFERENCES never (id))", Error(1824)),
]

AREAS["session"] = [
    ("SET NAMES utf8mb4 COLLATE utf8mb4_unicode_ci", OK),
    ("SHOW VARIABLES LIKE 'collation_connection'", one("collation_connection", "utf8mb4_unicode_ci")),
    ("SET @a = 2, @c = 'x'", OK),
    ("SET @b = @a * 3", OK),
    ("SELECT @a, @b, @c", one("2", "6", "x")),
    ("SET time_zone = '+02:00'", OK),
    ("SELECT @@time_zone, @@session.time_zone", one("+02:00", "+02:00")),
    ("SELECT FROM_UNIXTIME(0)", one("1970-01-01 02:00:00")),
    ("SET SESSION sql_mode = 'ANSI_QUOTES'", OK),
    ("SELECT 1 AS \"x\"", one("1")),
    ("SELECT @@sql_mode", one("ANSI_QUOTES")),
    ("SET sql_mode = ''", OK),
    ("CREATE TABLE loose (t TINYINT, v VARCHAR(3), n INT NOT NULL)", OK),
    ("INSERT INTO loose (t, v) VALUES (300, 'abcdef')", Rows(1)),
    ("SELECT t, v, n FROM loose", one("127", "abc", "0")),
    ("SET sql_mode = DEFAULT", OK),
    ("SELECT @@no_such_variable", Error(1193)),
    ("SET no_such_variable = 1", Error(1193)),
    ("SHOW DATABASES LIKE 'information_schema'", one("information_schema")),
    ("SHOW ENGINES", OK),
    ("SHOW COLLATION LIKE 'utf8mb4_unicode_ci'", OK),
    ("SHOW STATUS LIKE 'Threads_connected'", OK),
    ("SHOW PROCESSLIST", OK),
    ("SELECT 1 AS one, 2 AS two LIMIT 0", []),
]

# What the port refuses, on purpose and with an error (docs/MYSQL_DIALECT.md).
# These run on RAMSQL only.
LIMITS = [
    "CREATE TABLE f (a TEXT, FULLTEXT KEY (a))",
    "CREATE TABLE part (a INT) PARTITION BY HASH (a) PARTITIONS 2",
    "CREATE TRIGGER tr BEFORE INSERT ON x FOR EACH ROW SET NEW.a = 1",
    "SELECT * FROM JSON_TABLE('[1]', '$[*]' COLUMNS (a INT PATH '$')) t",
    "GRANT ALL ON *.* TO 'x'@'%'",
    "SET GLOBAL max_connections = 7",
]


class Target:
    def __init__(self, name, host, port, user, password):
        self.name = name
        self.login = {"host": host, "port": port, "user": user, "password": password}


@contextmanager
def ramsql(binary, storage=("--memory",)):
    process = subprocess.Popen([str(binary), "--serve", *storage, "--insecure-local", "--port", "0", "--mysql-port", "0", "--workers", "1"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    lines = queue.Queue()

    def read_ready():
        for _ in range(2):
            lines.put(process.stdout.readline())

    threading.Thread(target=read_ready, daemon=True).start()
    try:
        ports = {}
        for _ in range(2):
            line = lines.get(timeout=30)
            if not line.startswith("RAMSQL "):
                raise RuntimeError(f"the server did not start: {line!r}, exit {process.poll()}")
            _, protocol, endpoint = line.split()
            ports[protocol] = int(endpoint.rsplit(":", 1)[1])
        yield Target("ramsql", "127.0.0.1", ports["mysql"], "ramsql", ""), process
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def cell(value):
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return "0x" + bytes(value).hex()
    return value


def ask(pymysql, connection, statement):
    """(outcome, value): rows, affected or error."""
    try:
        with connection.cursor() as cursor:
            cursor.execute(statement)
            if cursor.description is not None:
                return "rows", [tuple(cell(value) for value in row) for row in cursor.fetchall()]
            return "affected", cursor.rowcount
    except pymysql.err.MySQLError as error:
        if not error.args or not isinstance(error.args[0], int) or error.args[0] in (0, 2006, 2013, 2014, 2055):
            raise  # the connection, not the statement
        return "error", (error.args[0], str(error.args[1]) if len(error.args) > 1 else "")


def differs(expected, outcome, value):
    """What is wrong with an answer, or None."""
    if isinstance(expected, Error):
        if outcome != "error":
            return f"{expected} expected, got {outcome} {value!r}"
        return None if value[0] == expected.code else f"{expected} expected, got {value}"
    if outcome == "error":
        return f"error {value}"
    if expected is OK or expected is REFERENCE:
        return None
    if isinstance(expected, Rows):
        return None if outcome == "affected" and value == expected.count else f"{expected} expected, got {outcome} {value!r}"
    return None if outcome == "rows" and value == expected else f"{expected!r} expected, got {outcome} {value!r}"


@contextmanager
def database(pymysql, target, name):
    # No converters: every cell is the text the server sent.
    connection = pymysql.connect(**target.login, charset="utf8mb4", autocommit=True, conv={}, connect_timeout=15, read_timeout=60)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")
            cursor.execute(f"CREATE DATABASE `{name}`")
            cursor.execute(f"USE `{name}`")
        yield connection
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("ROLLBACK")
                cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")
        finally:
            connection.close()


def run_area(pymysql, statements, target, reference, name):
    failures, wrong_expectations, not_compared = [], [], []
    with database(pymysql, target, name) as ours:
        theirs_scope = database(pymysql, reference, name) if reference else None
        theirs = theirs_scope.__enter__() if theirs_scope else None
        try:
            for statement, expected in statements:
                outcome, value = ask(pymysql, ours, statement)
                problem = differs(expected, outcome, value)
                if theirs is not None:
                    real, real_value = ask(pymysql, theirs, statement)
                    mistaken = differs(expected, real, real_value)
                    if mistaken:
                        # This test is wrong about MySQL: its own failure.
                        wrong_expectations.append({"statement": statement, "problem": mistaken})
                    if expected is REFERENCE and problem is None and (outcome, value) != (real, real_value):
                        problem = f"MySQL answers {real} {real_value!r}, got {outcome} {value!r}"
                elif expected is REFERENCE:
                    not_compared.append(statement)
                if problem:
                    failures.append({"statement": statement, "problem": problem})
        finally:
            if theirs_scope:
                theirs_scope.__exit__(None, None, None)
    return {"status": "failed" if failures or wrong_expectations else "passed", "statements": len(statements), "failures": failures,
            "wrong_expectations": wrong_expectations, "not_compared": not_compared}


def run_limits(pymysql, target, name):
    failures = []
    with database(pymysql, target, name) as ours:
        ask(pymysql, ours, "CREATE TABLE x (a INT)")
        for statement in LIMITS:
            outcome, value = ask(pymysql, ours, statement)
            if outcome != "error":
                failures.append({"statement": statement, "problem": f"an error expected, got {outcome} {value!r}"})
    return {"status": "failed" if failures else "passed", "statements": len(LIMITS), "failures": failures}


def run_restart(pymysql, binary):
    """A foreign key that waits for its table outlives the server."""
    failures = []

    def expect(connection, statement, expected):
        problem = differs(expected, *ask(pymysql, connection, statement))
        if problem:
            failures.append({"statement": statement, "problem": problem})

    steps = [
        ("SET foreign_key_checks = 0", OK),
        ("CREATE TABLE child (id INT PRIMARY KEY, p INT, CONSTRAINT child_p FOREIGN KEY (p) REFERENCES parent (id))", OK),
    ], [
        (WAITING_KEY, one("child_p", "p", "parent", "id")),
        ("CREATE TABLE parent (id INT PRIMARY KEY)", OK),
        ("INSERT INTO child VALUES (1, 1)", Error(1452)),
    ]
    with tempfile.TemporaryDirectory(prefix="ramsql-mysql-", ignore_cleanup_errors=True) as folder:
        data = str(Path(folder) / "restart.wal")
        for storage, statements in zip((("--data", data, "--create-data"), ("--data", data)), steps):
            with ramsql(binary, storage) as (target, _):
                connection = pymysql.connect(**target.login, database="ramsql", charset="utf8mb4", autocommit=True, conv={}, connect_timeout=15, read_timeout=60)
                try:
                    for statement, expected in statements:
                        expect(connection, statement, expected)
                finally:
                    connection.close()
    return {"status": "failed" if failures else "passed", "statements": sum(map(len, steps)), "failures": failures}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", type=Path, default=ROOT / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--report", type=Path)
    parser.add_argument("--only", choices=[*AREAS, "limits", "restart"])
    args = parser.parse_args()
    required = os.environ.get("RAMSQL_REQUIRE_CLIENTS") == "1"
    url = os.environ.get("RAMSQL_MYSQL_REFERENCE")
    report = {"suite": "mysql-dialect", "pass": False, "reference": bool(url), "areas": {}}
    try:
        try:
            import pymysql
        except ImportError:
            report["skipped"] = "PyMySQL is not installed (tools/requirements-test.txt)"
            return 1 if required else 0
        reference = None
        if url:
            parts = urlsplit(url)
            reference = Target("mysql", parts.hostname, parts.port or 3306, unquote(parts.username or "root"), unquote(parts.password or ""))
        elif required:
            report["missing"] = "RAMSQL_MYSQL_REFERENCE is not set, and RAMSQL_REQUIRE_CLIENTS=1 asks for it"
        with ramsql(args.binary.resolve()) as (target, process):
            suffix = secrets.token_hex(4)
            for index, area in enumerate([*AREAS, "limits", "restart"]):
                if args.only and area != args.only:
                    continue
                name = f"dialect_{index}_{suffix}"
                try:
                    if area == "restart":
                        entry = run_restart(pymysql, args.binary.resolve())
                    elif area == "limits":
                        entry = run_limits(pymysql, target, name)
                    else:
                        entry = run_area(pymysql, AREAS[area], target, reference, name)
                except Exception as error:  # reported, and the next area still runs
                    entry = {"status": "failed", "error": repr(error), "trace": traceback.format_exc()}
                report["areas"][area] = entry
                print(f"{area}: {entry['status']}", flush=True)
                for failure in [*entry.get("failures", []), *entry.get("wrong_expectations", [])]:
                    print(f"  {failure['statement'][:300]}\n    {failure['problem']}")
                if "error" in entry:
                    print("  " + entry["error"])
                if process.poll() is not None:
                    report["crashed"] = process.returncode
                    print(f"the server ended with {process.returncode}")
                    break
        areas = report["areas"].values()
        report["pass"] = bool(areas) and all(entry["status"] == "passed" for entry in areas) and "crashed" not in report and "missing" not in report
        return 0 if report["pass"] else 1
    finally:
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        summary = {key: report[key] for key in ("suite", "pass", "reference", "skipped", "missing", "crashed") if key in report}
        summary["areas"] = {name: entry["status"] for name, entry in report["areas"].items()}
        summary["compared_with_mysql_only_if_reference"] = sum(len(entry.get("not_compared", [])) for entry in report["areas"].values())
        print(json.dumps(summary))


if __name__ == "__main__":
    sys.exit(main())
