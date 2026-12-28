"""Django's MySQL backend over mysqlclient, both unmodified, against the server
of tools/test_mysql_clients.py. Arguments: HOST PORT USER PASSWORD DATABASE.
Prints one "name<TAB>value" line for each observation."""
import datetime
import decimal
import os
import sys
import types

import django
from django.conf import settings

# The models below belong to this application; Django follows relations only
# between the models of installed ones.
sys.modules["clients"] = types.ModuleType("clients")
sys.modules["clients"].__path__ = [os.path.dirname(os.path.abspath(__file__))]

host, port, user, password, database = sys.argv[1:]
settings.configure(
    USE_TZ=False, DEFAULT_AUTO_FIELD="django.db.models.BigAutoField", INSTALLED_APPS=["clients"],
    DATABASES={"default": {"ENGINE": "django.db.backends.mysql", "HOST": host, "PORT": int(port), "USER": user,
                           "PASSWORD": password, "NAME": database, "OPTIONS": {"charset": "utf8mb4"}}})
django.setup()

from django.db import IntegrityError, connection, models, transaction  # noqa: E402


def see(name, value):
    print(f"{name}\t{value}")


class Author(models.Model):
    name = models.CharField(max_length=40, unique=True)
    born = models.DateField(null=True)

    class Meta:
        app_label = "clients"
        db_table = "django_author"


class Book(models.Model):
    author = models.ForeignKey(Author, models.CASCADE)
    title = models.CharField(max_length=100, db_index=True)
    price = models.DecimalField(max_digits=8, decimal_places=2)
    seen = models.DateTimeField()
    stocked = models.BooleanField(default=False)
    notes = models.JSONField(default=dict)

    class Meta:
        app_label = "clients"
        db_table = "django_book"


connection.ensure_connection()
see("version", connection.mysql_version[0])
with connection.schema_editor() as editor:
    editor.create_model(Author)
    editor.create_model(Book)
with connection.cursor() as cursor:
    names = {table.name for table in connection.introspection.get_table_list(cursor)}
    see("tables", sorted(name for name in names if name.startswith("django_")))
    description = connection.introspection.get_table_description(cursor, "django_book")
    see("columns", [(column.name, bool(column.null_ok)) for column in description])

ada = Author.objects.create(name="Ada", born=datetime.date(1815, 12, 10))
bob = Author.objects.create(name="Bob")
see("keys", (ada.pk, bob.pk))
seen = datetime.datetime(2024, 2, 29, 13, 14, 15, 123456)
Book.objects.bulk_create([
    Book(author=ada, title="it's \\ ש %", price=decimal.Decimal("12.34"), seen=seen, stocked=True, notes={"a": [1, None]}),
    Book(author=ada, title="Second", price=decimal.Decimal("1"), seen=seen),
    Book(author=bob, title="Third", price=decimal.Decimal("2.5"), seen=seen),
])
book = Book.objects.select_related("author").get(title__startswith="it's")
see("book", (book.author.name, book.author.born, book.price, book.seen, book.stocked, book.notes))
see("aggregate", list(Author.objects.annotate(books=models.Count("book"), total=models.Sum("book__price")).order_by("name").values_list("name", "books", "total")))
# Django asks for matched rows (CLIENT_FOUND_ROWS).
see("update", Book.objects.filter(author=ada).update(stocked=True))
see("get or create", Author.objects.get_or_create(name="Bob")[1])
try:
    with transaction.atomic():
        Author.objects.create(name="Ada")
except IntegrityError as error:
    see("duplicate", error.args[0])
with transaction.atomic():
    try:
        with transaction.atomic():
            Book.objects.all().delete()
            raise RuntimeError
    except RuntimeError:
        pass
see("after savepoint", Book.objects.count())
see("page", list(Book.objects.order_by("price").values_list("title", flat=True)[1:3]))
see("deleted", ada.delete()[0])
