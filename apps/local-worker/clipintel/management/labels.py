from datetime import datetime
from zoneinfo import ZoneInfo
import re
import unicodedata


def label_key(label):
    return unicodedata.normalize('NFC',label).casefold().rstrip(' .')


def safe_label(name, max_length=64):
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', unicodedata.normalize('NFC',name)).strip(' .')[:max_length].rstrip(' .') or 'Unnamed'
    if re.match(r'(?i)^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)',label):
        label = '_' + label
    return label


def date_folder(discovered_at: datetime):
    if discovered_at.utcoffset() is None:
        raise ValueError('Discovery timestamp must include a timezone')
    return discovered_at.astimezone(ZoneInfo('Asia/Manila')).date().isoformat()
