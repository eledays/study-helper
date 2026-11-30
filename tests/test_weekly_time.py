from datetime import datetime, UTC

import pytest
from sqlalchemy import text

from study.bot import due_messages, deliver_due
from study.db import Database
from study.manage import main
from study.models import User


@pytest.mark.parametrize('weekly,evening,hour,minute,expected', [
    ('18:30', '21:00', 15, 29, False),
    ('18:30', '21:00', 15, 30, True),
    ('23:00', '18:00', 18, 0, False),
    ('23:00', '18:00', 20, 0, True),
    ('00:00', '21:00', 0, 0, True),
])
def test_independent_weekly_time_in_user_timezone(db, weekly, evening, hour, minute, expected):
    with db.session() as s:
        user = s.get(User, 1)
        user.weekly_time, user.evening = weekly, evening
        messages = list(due_messages(s, user, datetime(2026, 10, 18, hour, minute, tzinfo=UTC)))
        assert any(':weekly:' in key for key, _, _ in messages) is expected
        assert not any(':weekly:' in key for key, _, _ in due_messages(
            s, user, datetime(2026, 10, 19, hour, minute, tzinfo=UTC)))


def test_weekly_migration_preserves_legacy_time_and_is_repeatable(db):
    url = str(db.engine.url)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE users SET evening='19:15' WHERE id=1"))
        conn.execute(text('ALTER TABLE users DROP COLUMN weekly_time'))
        conn.execute(text('UPDATE schema_version SET version=3'))
    with pytest.raises(RuntimeError):
        Database(url, initialize=False)
    migrated = Database(url)
    with migrated.session.begin() as s:
        assert s.get(User, 1).weekly_time == '19:15'
        s.get(User, 1).weekly_time = '22:30'
    migrated.engine.dispose()
    migrated = Database(url)
    with migrated.session() as s:
        assert s.get(User, 1).weekly_time == '22:30'
    migrated.engine.dispose()


def test_profile_weekly_time(client, db):
    assert 'name="weekly_time"' in client.get('/settings').text
    data = dict(csrf='test-csrf', name='Саша', gender='neutral', timezone='Europe/Moscow',
                evening='20:00', weekly_time='18:30')
    assert client.post('/profile', data=data).status_code == 302
    with db.session() as s:
        assert s.get(User, 1).weekly_time == '18:30'
        assert s.get(User, 3).weekly_time == '21:00'
    data.update(weekly_time='24:00', evening='19:00')
    client.post('/profile', data=data)
    with db.session() as s:
        assert s.get(User, 1).weekly_time == '18:30'
        assert s.get(User, 1).evening == '20:00'


def test_weekly_cli(db, monkeypatch, capsys):
    monkeypatch.setenv('DATABASE_URL', str(db.engine.url))
    def command(telegram_id, clock):
        monkeypatch.setattr('sys.argv', ['manage', 'set-weekly-time', telegram_id, clock])
        main()
    command('100', '18:30')
    assert '18:30 (Europe/Moscow)' in capsys.readouterr().out
    for telegram_id, clock in [('999', '18:00'), ('100', '24:00'), ('100', '9:00')]:
        with pytest.raises(SystemExit):
            command(telegram_id, clock)
    with db.session() as s:
        assert s.get(User, 1).weekly_time == '18:30'
        assert s.get(User, 2).weekly_time == '21:00'


def test_weekly_time_change_does_not_resend_delivered_report(db):
    import asyncio
    from test_bot import BotHarness
    async def run():
        h = BotHarness(db)
        with db.session.begin() as s:
            user = s.get(User, 1)
            user.bot_active, user.weekly_time = True, '18:30'
        now = datetime(2026, 10, 18, 16, tzinfo=UTC)
        await deliver_due(h.bot, db, now)
        count = len(h.transport.messages)
        assert count == 1
        with db.session.begin() as s:
            s.get(User, 1).weekly_time = '19:00'
        await deliver_due(h.bot, db, now)
        assert len(h.transport.messages) == count
    asyncio.run(run())
