"""YouTube refuses GitHub's servers, so video pages come from a recording made elsewhere."""
import json, os
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.utils import ExtractorError, parse_qs
REC = json.load(open('/plug/rec.json', encoding='utf-8'))
class StandInIE(YoutubeIE, plugin_name='standin'):
    def _real_extract(self, url):
        i = self._match_id(url); r = REC.get(i)
        if not r: raise ExtractorError('Video unavailable (stand-in)', expected=True)
        m = 'http://navidrome:4533/media/'; t = parse_qs(url).get('t')
        slow = '?slow=1' if i == 'aqz-KE-bpKQ' else ''
        return {**r, 'webpage_url': f'https://www.youtube.com/watch?v={i}', 'start_time': int(t[0]) if t else None,
                'formats': [{'format_id': '251', 'url': f"{m}{r['duration']}.webm{slow}", 'ext': 'webm', 'vcodec': 'none', 'acodec': 'opus', 'abr': 128}],
                'thumbnails': [{'url': m + 'square.jpg', 'width': 544, 'height': 544}, {'url': m + 'wide.jpg', 'width': 1280, 'height': 720}]}
