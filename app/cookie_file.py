"""Whether an uploaded file holds the cookies of a YouTube login."""

from __future__ import annotations

import http.cookiejar
import io
import time

from yt_dlp.cookies import YoutubeDLCookieJar

BOM = b'\xef\xbb\xbf'
_HEADERS = (b'# HTTP Cookie File', b'# Netscape HTTP Cookie File')
# Any of these is only set for somebody who is signed in.
_LOGIN_COOKIES = {'SID', 'SAPISID', 'LOGIN_INFO', '__Secure-1PSID', '__Secure-3PSID', '__Secure-3PAPISID'}
_HOW = 'Export it again with a cookies.txt extension while you are signed in to YouTube.'


def cookie_problem(content: bytes) -> str:
    """Why this can't be used, or "". The message never repeats any of the content."""
    content = content.removeprefix(BOM)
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
    if all(_has_passed(c[4]) for c in login):
        return f'These cookies have expired. {_HOW}'
    jar = YoutubeDLCookieJar(io.StringIO(content.decode('utf-8'), newline=None))
    try:
        # One line that yt-dlp refuses makes every download fail, for everybody.
        jar.load()
    except http.cookiejar.LoadError:
        return f'This cookies.txt file is damaged. {_HOW}'
    if not any(cookie.name in _LOGIN_COOKIES for cookie in jar):  # it leaves damaged lines out
        return f'This cookies.txt file is damaged. {_HOW}'
    return ''


def _has_passed(expires: str) -> bool:
    try:
        return 0 < float(expires) < time.time()
    except ValueError:
        return False
