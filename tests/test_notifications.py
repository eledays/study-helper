import asyncio
from datetime import date, datetime, UTC

import pytest
from sqlalchemy import text

from study.bot import deliver_due, due_messages
from study.db import Database
from study.manage import main
from study.models import Delivery, Slot, User
from test_bot import BotHarness


NOW = datetime(2026, 10, 18, 18, tzinfo=UTC)


def scheduled_user(db):
    with db.session.begin() as s:
        s.get(User, 1).bot_active = True
        s.add(Slot(student_id=1, day=date(2026, 10, 18), start='21:10', end='22:00',
                   title='Математика', subject_id=1, series='notifications'))


def test_switch_disables_all_scheduled_messages_and_keeps_command_replies(db):
    scheduled_user(db)
    async def run():
        h = BotHarness(db)
        with db.session.begin() as s:
            user = s.get(User, 1)
            assert len(list(due_messages(s, user, NOW))) == 3
            user.notifications = False
            assert list(due_messages(s, user, NOW)) == []
        await deliver_due(h.bot, db, NOW)
        assert h.transport.messages == []
        with db.session() as s:
            assert s.get(Delivery, '1:weekly:2026-10-18') is None
        await h.text('/start')
        await h.text('/weekly')
        assert h.transport.messages
        with db.session() as s:
            user = s.get(User, 1)
            assert user.notifications is False
            assert list(due_messages(s, user, NOW)) == []
        with db.session.begin() as s:
            s.get(User, 1).notifications = True
        with db.session() as s:
            assert len(list(due_messages(s, s.get(User, 1), NOW))) == 3
    asyncio.run(run())


def test_delivery_rechecks_switch_before_sending(db, monkeypatch):
    scheduled_user(db)
    def disable_while_preparing(s, user, now, base_url=None):
        messages = list(due_messages(s, user, now, base_url))
        with db.session.begin() as writer:
            writer.get(User, user.id).notifications = False
        yield from messages
    monkeypatch.setattr('study.bot.due_messages', disable_while_preparing)
    h = BotHarness(db)
    asyncio.run(deliver_due(h.bot, db, NOW))
    assert h.transport.messages == []


def test_notifications_profile_is_personal_and_can_be_reenabled(client, db):
    assert 'name="notifications" type="checkbox" checked' in client.get('/settings').text
    data = dict(csrf='test-csrf', name='Саша', gender='neutral', timezone='Europe/Moscow',
                evening='21:00', weekly_time='21:00', reminders='on')
    assert client.post('/profile', data=data).status_code == 302
    with db.session() as s:
        assert s.get(User, 1).notifications is False
        assert s.get(User, 1).reminders is True
        assert s.get(User, 3).notifications is True
    data['notifications'] = 'on'
    client.post('/profile', data=data)
    with db.session() as s:
        assert s.get(User, 1).notifications is True
    # A teacher viewing a pupil changes only their own preferences.
    with client.session_transaction() as session:
        session['user_id'] = 2
    data.pop('notifications')
    data['student'] = '1'
    client.post('/profile', data=data)
    with db.session() as s:
        assert s.get(User, 1).notifications is True
        assert s.get(User, 2).notifications is False


def test_notifications_cli(db, monkeypatch, capsys):
    monkeypatch.setenv('DATABASE_URL', str(db.engine.url))
    def command(telegram_id, state):
        monkeypatch.setattr('sys.argv', ['manage', 'set-notifications', telegram_id, state])
        main()
    command('100', 'off')
    assert 'выключены' in capsys.readouterr().out
    with db.session() as s:
        assert s.get(User, 1).notifications is False
        assert s.get(User, 2).notifications is True
    command('100', 'on')
    with db.session() as s:
        assert s.get(User, 1).notifications is True
    for args in [('999', 'off'), ('100', 'invalid')]:
        with pytest.raises(SystemExit):
            command(*args)
    with db.session() as s:
        assert s.get(User, 1).notifications is True


def test_notifications_migration_preserves_data_and_is_repeatable(db):
    url = str(db.engine.url)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE users SET weekly_time='23:00', reminders=FALSE WHERE id=1"))
        conn.execute(text('ALTER TABLE users DROP COLUMN notifications'))
        conn.execute(text('UPDATE schema_version SET version=4'))
    with pytest.raises(RuntimeError):
        Database(url, initialize=False)
    migrated = Database(url)
    with migrated.session.begin() as s:
        user = s.get(User, 1)
        assert user.notifications is True
        assert user.weekly_time == '23:00'
        assert user.reminders is False
        user.notifications = False
    migrated.engine.dispose()
    migrated = Database(url)
    with migrated.session() as s:
        assert s.get(User, 1).notifications is False
    migrated.engine.dispose()
    Database(url, initialize=False).engine.dispose()
