"""Set the password for an existing Reki account without putting it in shell history."""
import argparse
import getpass
import sqlite3

from app.config import settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", nargs="?", default=settings.default_username)
    args = parser.parse_args()
    password = getpass.getpass("Новый пароль: ")
    if len(password) < 12 or password != getpass.getpass("Повторите пароль: "):
        parser.error("Нужно минимум 12 символов и совпадающее подтверждение")
    with sqlite3.connect(settings.db_path.resolve().as_uri() + "?mode=rw", uri=True) as db:
        changed = db.execute("UPDATE app_users SET password=? WHERE username=?",
                             (password, args.username)).rowcount
        if changed != 1:
            parser.error("Пользователь не найден")
    print("Пароль изменён")


if __name__ == "__main__":
    main()
