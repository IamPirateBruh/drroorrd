"""Strict, security-independent validation of Telegram settings backups."""
import math
import re

STYLE_KEYS = {'font', 'size', 'primary', 'outline_c', 'outline', 'shadow', 'shadow_c',
              'alignment', 'margin_v', 'margin_h', 'bold', 'spacing'}
INTRO_KEYS = {'enabled', 'mode', 'duration', 'fields', 'custom_text'}
INTRO_FIELDS = {'title', 'promo', 'website', 'telegram', 'credit'}
WM_KEYS = {'text', 'color', 'position', 'size'}
POSITIONS = {'bottom-left': 1, 'bottom-center': 2, 'bottom-right': 3,
             'top-left': 7, 'top-center': 8, 'top-right': 9}


def _object(value, keys, name):
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f'{name} has missing or unsupported fields')
    return value


def _number(value, minimum, maximum, name, integer=False):
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise ValueError(f'Invalid {name}')
    if integer and (type(value) is not int):
        raise ValueError(f'Invalid {name}')
    return value


def _color(value):
    if not isinstance(value, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', value):
        raise ValueError('Invalid color; use #RRGGBB')
    return value.upper()


def validate_watermark(value):
    value = dict(_object(value, WM_KEYS, 'watermark'))
    text = value['text']
    if not isinstance(text, str) or len(text) > 40 or re.search(r'[{}\\\r\n\x00-\x1f]', text):
        raise ValueError('Invalid watermark text')
    value['color'] = _color(value['color'])
    if not isinstance(value['position'], str) or value['position'] not in POSITIONS:
        raise ValueError('Invalid watermark position')
    _number(value['size'], 12, 120, 'watermark size', True)
    return value


def validate_backup(data):
    _object(data, {'version', 'subtitle_style', 'intro', 'watermark'}, 'backup')
    if type(data['version']) is not int or data['version'] != 1:
        raise ValueError('Unsupported backup version')
    st = dict(_object(data['subtitle_style'], STYLE_KEYS, 'subtitle style'))
    font = st['font']
    if font is not None and (not isinstance(font, str) or len(font) > 100 or re.search(r'[,{}\\\r\n\x00-\x1f]', font)):
        raise ValueError('Invalid font name')
    for k in ('primary', 'outline_c', 'shadow_c'):
        st[k] = _color(st[k])
    for k, lo, hi, integer in (('size', 18, 96, True), ('outline', 0, 8, False),
                                ('shadow', 0, 8, False), ('spacing', -2, 8, False),
                                ('margin_h', 0, 500, True), ('margin_v', 0, 500, True)):
        _number(st[k], lo, hi, k, integer)
    if type(st['alignment']) is not int or st['alignment'] not in POSITIONS.values() or type(st['bold']) is not bool:
        raise ValueError('Invalid subtitle alignment or bold')
    intro = dict(_object(data['intro'], INTRO_KEYS, 'intro'))
    if type(intro['enabled']) is not bool or intro['mode'] not in ('fields', 'custom'):
        raise ValueError('Invalid intro setting')
    _number(intro['duration'], 1, 30, 'intro duration')
    if not isinstance(intro['custom_text'], str) or len(intro['custom_text']) > 2000:
        raise ValueError('Invalid intro text')
    fields = dict(_object(intro['fields'], INTRO_FIELDS, 'intro fields'))
    if any(not isinstance(v, str) or len(v) > 500 for v in fields.values()):
        raise ValueError('Invalid intro fields')
    intro['fields'] = fields
    return {'version': 1, 'subtitle_style': st, 'intro': intro,
            'watermark': validate_watermark(data['watermark'])}
