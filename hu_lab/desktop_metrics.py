"""Translate a playback snapshot into status text without calling the audio thread."""
from .projection_profiles import PROFILES

_TITLES = {'MEDIA': 'Музыка', 'TTS': 'Навигация', 'VR': 'Голос и тест'}


def _lane_state(lane, muted):
    if lane.get('output_error') or lane.get('last_error'):
        return 'ошибка вывода'
    if not lane.get('receiving'):
        return 'пауза' if lane.get('received_bytes') else 'нет данных'
    if not lane.get('signal'):
        return 'приходит тишина'
    if muted:
        return 'звук выключен'
    return 'воспроизводится' if lane.get('writing') else 'есть сигнал, ожидание выхода'


def _format(fmt):
    return f'{fmt["sample_rate"]} Гц × {fmt["channels"]}'


def audio_status(audio, family, state=None, demo=False):
    lanes = audio.get('lanes', {})
    muted = audio.get('muted') or audio.get('volume') == 0
    lines = []
    for name, lane in lanes.items():
        line = f'{_TITLES.get(name, name)}  ·  {_lane_state(lane, muted)}'
        if lane.get('format'):
            line += '\nВход ' + _format(lane['format'])
        if lane.get('output_format'):
            line += '   →   ' + _format(lane['output_format'])
        error = lane.get('output_error') or lane.get('last_error')
        if error:
            line += '\n' + str(error)
        lines.append(line)

    media = [lanes.get('MEDIA', {}), lanes.get('TTS', {})]
    summary = ''
    if state:
        if not PROFILES[family].projection_audio:
            summary = 'Звук на телефоне или Bluetooth'
        elif any(lane.get('output_error') or lane.get('last_error') for lane in media):
            summary = 'Ошибка звука · проверьте выход'
        elif muted:
            summary = 'Звук выключен'
        elif any(lane.get('signal') and lane.get('writing') for lane in media):
            summary = 'Звук поступает на выход'
        elif any(lane.get('receiving') and not lane.get('signal') for lane in media):
            summary = 'Демо без звука' if demo else 'Телефон передаёт тишину'
        elif state == 'STREAMING':
            summary = 'Ожидание звука'
    return '\n\n'.join(lines), summary


def recent_fps(timestamps, now):
    recent = [t for t in timestamps if t >= now - 2]
    elapsed = recent[-1] - recent[0] if recent else 0
    return (len(recent) - 1) / elapsed if elapsed > 0 else 0
