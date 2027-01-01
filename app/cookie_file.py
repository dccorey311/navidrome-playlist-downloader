"""Whether an uploaded file holds the cookies of a YouTube login."""

from __future__ import annotations

import time

_HEADERS = (b'# HTTP Cookie File', b'# Netscape HTTP Cookie File')
# Any of these is only set for somebody who is signed in.
_LOGIN_COOKIES = {'SID', 'SAPISID', 'LOGIN_INFO', '__Secure-1PSID', '__Secure-3PSID', '__Secure-3PAPISID'}
_HOW = 'Export it again with a cookies.txt extension while you are signed in to YouTube.'


def cookie_problem(content: bytes) -> str:
    """Why this can't be used, or "". The message never repeats any of the content."""
    content = content.removeprefix(b'\xef\xbb\xbf')
    if not content.strip():
        return f'This file is empty. {_HOW}'
    if content.lstrip()[:1] in (b'[', b'{'):
        return f'This is a JSON export, which YouTube downloads cannot use. Choose the "Netscape" format. {_HOW}'
    try:
        lines = content.decode('utf-8').splitlines()
    except UnicodeDecodeError:
        return f'This is not a cookies.txt file. {_HOW}'
    cookies = []
    for line in lines:
        line = line.removeprefix('#HttpOnly_')
        fields = line.split('\t')
        if line.strip() and not line.startswith('#') and len(fields) == 7:
            cookies.append(fields)
    if not cookies or not content.startswith(_HEADERS):
        return f'This is not a cookies.txt file in the Netscape format. {_HOW}'
    youtube = [c for c in cookies if f'.{c[0]}'.endswith('.youtube.com')]
    if not youtube:
        return f'There are no YouTube cookies in this file. {_HOW}'
    login = [c for c in youtube if c[5] in _LOGIN_COOKIES]
    if not login:
        return f'These cookies are not of somebody who is signed in to YouTube. {_HOW}'
    if all(c[4].isdigit() and 0 < int(c[4]) < time.time() for c in login):
        return f'These cookies have expired. {_HOW}'
    return ''
