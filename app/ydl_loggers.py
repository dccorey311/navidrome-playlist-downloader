"""Keep what yt-dlp says, to explain why something failed."""

import collections
import logging
import re

log = logging.getLogger('ytdl')


# Fragmented and live downloads can emit a warning per fragment, and the joined
# text is persisted with the completed queue and broadcast to every client, so
# only the last few distinct warnings are kept.
_MAX_RETAINED_WARNINGS = 5

_REPORT_LABEL_RE = re.compile(r'^(?:ERROR|WARNING):\s*')


def _report_body(message):
    """yt-dlp labels errors with an ``ERROR:`` prefix but hands warnings to the
    logger unlabelled, so compare the two with any such label removed."""
    return _REPORT_LABEL_RE.sub('', message).strip()


class _DownloadYtdlLogger:
    """Forward yt-dlp output while retaining warnings for failed downloads."""

    def __init__(self):
        self._warnings = collections.deque(maxlen=_MAX_RETAINED_WARNINGS)

    @property
    def warnings(self):
        return list(self._warnings)

    def debug(self, msg):
        log.debug('%s', msg)

    def warning(self, msg):
        log.warning('%s', msg)
        if msg is not None and (warning := str(msg).strip()) and warning not in self._warnings:
            self._warnings.append(warning)

    def error(self, msg):
        log.error('%s', msg)

    def failure_message(self, error_text):
        """Retained warnings followed by *error_text*, kept last so the actual
        error stays prominent under the context that explains it."""
        lines = self.warnings
        error_text = (error_text or '').strip()
        if not error_text:
            return '\n'.join(lines)
        if lines and _report_body(lines[-1]) == _report_body(error_text):
            lines.pop()
        lines.append(error_text)
        return '\n'.join(lines)


class _ExtractYtdlLogger(_DownloadYtdlLogger):
    """Forward yt-dlp output from an add's extraction and remember why it came
    back empty. extract_info returns None, without raising, in two cases: the
    URL is already recorded in the download archive (checked before any
    extraction), or an ignoreerrors option turned an extraction error into a
    logged one."""

    # The notice YoutubeDL.extract_info prints for an archived URL. Pinned by a
    # real-extraction test, so a yt-dlp upgrade that rewords it fails there.
    _ARCHIVE_NOTICE = 'has already been recorded in the archive'

    def __init__(self):
        super().__init__()
        self.in_archive = False
        self.errors = []

    def debug(self, msg):
        super().debug(msg)
        if msg is not None and self._ARCHIVE_NOTICE in str(msg):
            self.in_archive = True

    def error(self, msg):
        super().error(msg)
        if msg is not None and (error := str(msg).strip()):
            self.errors.append(error)

    def empty_result_message(self):
        if self.in_archive:
            return ('Already recorded in the download archive, so yt-dlp skipped it. To download it '
                    'again, remove it from the archive file set in YTDL_OPTIONS.')
        if self.errors:
            return self.errors[-1]
        return 'yt-dlp returned nothing for this URL; see the server log for its output.'
