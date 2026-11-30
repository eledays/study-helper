"""Validation shared by account settings and operator commands."""
import re


def notification_time(value):
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
        raise ValueError('Укажите время в формате ЧЧ:ММ от 00:00 до 23:59')
    return value
