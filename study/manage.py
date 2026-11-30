"""Offline operations: python -m study.manage --help."""
import argparse
from contextlib import closing
from datetime import datetime, UTC, timedelta
import os
from pathlib import Path
import sqlite3
import time

from sqlalchemy import select, func
from sqlalchemy.engine import make_url

from .preferences import notification_time
from .config import Settings
from .db import Database
from .models import BotOutbox, BotMessage, Draft, Invite, Delivery, User, AccessPolicy, AllowedTelegramUser


def sqlite_path(url):
    parsed = make_url(url)
    if parsed.drivername != 'sqlite' or not parsed.database or parsed.database == ':memory:':
        raise ValueError('Команда поддерживает только файловую SQLite')
    return Path(parsed.database).resolve()


def checked_connection(path):
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)
    try:
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Проверка целостности SQLite не пройдена')
        return conn
    except BaseException:
        conn.close()
        raise


def backup(url, destination):
    source = sqlite_path(url)
    destination = Path(destination).resolve()
    if source == destination:
        raise ValueError('Резервная копия должна быть отдельным файлом')
    # Exclusive creation avoids silently overwriting the only good backup.
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        with closing(checked_connection(source)) as src, closing(sqlite3.connect(destination)) as dst:
            src.backup(dst)
        checked_connection(destination).close()
        with destination.open('rb') as handle:
            os.fsync(handle.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def restore(url, source):
    target = sqlite_path(url)
    source = Path(source).resolve()
    if source == target:
        raise ValueError('Источник восстановления совпадает с рабочей базой')
    with closing(checked_connection(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    os.chmod(target, 0o600)
    checked_connection(target).close()


def bot_health(db, heartbeat=Path('/tmp/study-bot-heartbeat'), polling=Path('/tmp/study-bot-polling')):
    for path in (heartbeat, polling):
        if not path.exists() or time.time()-path.stat().st_mtime > 120:
            raise RuntimeError('Нет свежего heartbeat scheduler или Telegram polling')
    with db.session() as s:
        dead = s.scalar(select(func.count()).select_from(BotOutbox).where(BotOutbox.failed.is_(True)))
        oldest = s.scalar(select(func.min(BotOutbox.retry_at)).where(BotOutbox.failed.is_(False)))
        if dead or (oldest and oldest < datetime.now(UTC).replace(tzinfo=None)-timedelta(minutes=15)):
            raise RuntimeError('Очередь ответов требует внимания оператора')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('migrate', help='Инициализировать/обновить схему; сначала остановите web и bot и сделайте backup')
    command = sub.add_parser('unify-full-variants', help='Объединить старые полные занятия с полными вариантами; сначала сделайте backup')
    command.add_argument('--dry-run', action='store_true')
    sub.add_parser('check', help='Проверить конфигурацию, версию схемы и целостность SQLite')
    sub.add_parser('bot-health', help='Проверить scheduler, базу и очередь ответов')
    sub.add_parser('requeue', help='Повторить доставку ответов после устранения причины сбоя')
    command = sub.add_parser('discard-failed', help='Удалить только failed-ответы; учебные результаты сохраняются')
    command.add_argument('--confirm', action='store_true', required=True)
    sub.add_parser('prune', help='Удалить истёкшие приглашения, старые ключи доставок и ненужные ссылки сообщений')
    command = sub.add_parser('backup', help='Создать проверенную резервную копию, не перезаписывая файл')
    command.add_argument('path')
    command = sub.add_parser('restore', help='Восстановить копию; только при остановленных сервисах')
    command.add_argument('path')
    command.add_argument('--confirm-stopped', action='store_true', required=True)
    command = sub.add_parser('set-notifications', help='Включить или выключить уведомления бота по Telegram ID')
    command.add_argument('telegram_id', type=int)
    command.add_argument('state', choices=('on', 'off'))
    command = sub.add_parser('set-weekly-time', help='Изменить время воскресных итогов по Telegram ID (в часовом поясе пользователя)')
    command.add_argument('telegram_id', type=int)
    command.add_argument('time', type=notification_time)
    command = sub.add_parser('set-teacher', help='Выдать или отозвать роль учителя по Telegram ID')
    command.add_argument('telegram_id', type=int)
    command.add_argument('--revoke', action='store_true')
    command = sub.add_parser('whitelist', help='Управление белым списком Telegram ID')
    actions = command.add_subparsers(dest='action', required=True)
    for action in ('enable', 'disable', 'status', 'list'):
        actions.add_parser(action)
    for action in ('add', 'remove'):
        action_parser = actions.add_parser(action)
        action_parser.add_argument('telegram_id', type=int, nargs='+')
    args = parser.parse_args()
    if args.command == 'whitelist' and args.action in ('add', 'remove') and any(value <= 0 for value in args.telegram_id):
        parser.error('Telegram ID должен быть положительным числом')
    settings = Settings()
    if args.command == 'backup':
        backup(settings.database_url, args.path)
    elif args.command == 'restore':
        restore(settings.database_url, args.path)
    elif args.command == 'migrate':
        Database(settings.database_url).engine.dispose()
    else:
        db = Database(settings.database_url, initialize=False)
        if args.command == 'unify-full-variants':
            from .services import normalize_full_variants
            with db.session.begin() as s:
                ids = normalize_full_variants(s, dry_run=args.dry_run)
            print(f'Полных занятий: {len(ids)}' + (' (без изменений)' if args.dry_run else ''))
        elif args.command == 'whitelist':
            with db.session.begin() as s:
                policy = s.get(AccessPolicy, 1)
                if args.action in ('enable', 'disable'):
                    if policy is None:
                        policy = AccessPolicy(id=1)
                        s.add(policy)
                    policy.whitelist_enabled = args.action == 'enable'
                elif args.action == 'status':
                    print('Белый список: ' + ('включён' if policy and policy.whitelist_enabled else 'выключен'))
                elif args.action == 'list':
                    for telegram_id in s.scalars(select(AllowedTelegramUser.telegram_id).order_by(AllowedTelegramUser.telegram_id)):
                        print(telegram_id)
                else:
                    for telegram_id in set(args.telegram_id):
                        row = s.get(AllowedTelegramUser, telegram_id)
                        if args.action == 'add' and row is None:
                            s.add(AllowedTelegramUser(telegram_id=telegram_id))
                        elif args.action == 'remove' and row is not None:
                            s.delete(row)
        elif args.command == 'set-notifications':
            with db.session.begin() as s:
                user = s.scalar(select(User).where(User.telegram_id == args.telegram_id))
                if user is None:
                    parser.error('Пользователь с таким Telegram ID не найден')
                user.notifications = args.state == 'on'
            print(f'Telegram ID {user.telegram_id}: уведомления ' + ('включены' if user.notifications else 'выключены'))
        elif args.command == 'set-weekly-time':
            with db.session.begin() as s:
                user = s.scalar(select(User).where(User.telegram_id == args.telegram_id))
                if user is None:
                    parser.error('Пользователь с таким Telegram ID не найден')
                user.weekly_time = args.time
                print(f'Telegram ID {user.telegram_id}: итоги в воскресенье в {user.weekly_time} ({user.timezone})')
        elif args.command == 'set-teacher':
            with db.session.begin() as s:
                user = s.scalar(select(User).where(User.telegram_id == args.telegram_id))
                if user is None:
                    parser.error('Пользователь с таким Telegram ID не найден')
                user.is_teacher = not args.revoke
        elif args.command == 'check':
            checked_connection(sqlite_path(settings.database_url)).close()
        elif args.command == 'bot-health':
            bot_health(db)
        elif args.command == 'requeue':
            with db.session.begin() as s:
                for row in s.scalars(select(BotOutbox).where(BotOutbox.failed.is_(True))):
                    row.failed, row.attempts, row.retry_at = False, 0, datetime.now(UTC).replace(tzinfo=None)
        elif args.command == 'discard-failed':
            with db.session.begin() as s:
                for row in s.scalars(select(BotOutbox).where(BotOutbox.failed.is_(True))):
                    s.delete(row)
        elif args.command == 'prune':
            now = datetime.now(UTC).replace(tzinfo=None)
            with db.session.begin() as s:
                for row in s.scalars(select(Invite).where(Invite.expires < now)): s.delete(row)
                for row in s.scalars(select(Delivery).where(Delivery.sent_at < now-timedelta(days=90))): s.delete(row)
                used = {d.data.get('message_id') for d in s.scalars(select(Draft))}
                used |= {r.payload.get('message_id') for r in s.scalars(select(BotOutbox))}
                for row in s.scalars(select(BotMessage)):
                    if row.placeholder not in used: s.delete(row)
    print('OK')


if __name__ == '__main__':
    main()
