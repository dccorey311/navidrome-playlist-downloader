"""Text normalisation shared by the matcher and the providers. All functions are pure."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

_DASHES = re.compile(r"[\u2010-\u2015\u2212]")
_FEAT_WORD = r"(?:feat\.?|ft\.?|featuring|with)"
_FEAT_BRACKET = re.compile(rf"[\(\[]\s*{_FEAT_WORD}\s[^\)\]]*[\)\]]", re.IGNORECASE)
_FEAT_TRAILING = re.compile(r"\s(?:feat\.?|ft\.?|featuring)\s.*$", re.IGNORECASE)
_VERSION_WORDS = (
    r"remaster(?:ed)?|re-?master|radio edit|edit|single version|album version|version|"
    r"deluxe(?: edition)?|expanded edition|edition|live|mono|stereo|explicit|clean|"
    r"bonus track|original(?=\s*(?:[\)\]]|$))|original mix|"
    r"extended mix|mix|remix|anniversary|demo|instrumental|acoustic"
)
_VERSION_BRACKET = re.compile(
    rf"\s*[\(\[][^\)\]]*\b(?:{_VERSION_WORDS})\b[^\)\]]*[\)\]]", re.IGNORECASE
)
# A hyphen inside a word ("A-Trak Remix") doesn't end the version.
_VERSION_DASH = re.compile(rf"\s+-\s+(?:(?!\s-\s).)*\b(?:{_VERSION_WORDS})\b.*$", re.IGNORECASE)
_ANY_BRACKET = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_NON_WORD = re.compile(r"[^\w\s]|_")
_SPACES = re.compile(r"\s+")
_LEADING_THE = re.compile(r"^the\s+")

# YouTube title junk: a bracket made only of these words is removed, e.g. "(Official Video)",
# "[Official Audio]", "( Video Lyric )", "(Video Oficial)", "(Performance Video) [HD]".
_YT_JUNK_WORD = (
    r"official|oficial|officiel|music|musical|lyrics?|letra|video|videoclip|clip|audio|"
    r"visuali[sz]er|performance|hd|hq|4k|1080p|720p|mv|m/v|full|song|explicit"
)
_YT_JUNK_BRACKET = re.compile(
    rf"\s*[\(\[\u3010]\s*(?:{_YT_JUNK_WORD})(?:[\s/&|,.-]+(?:{_YT_JUNK_WORD}))*\s*[\)\]\u3011]",
    re.IGNORECASE,
)
_YT_JUNK_TRAILING = re.compile(
    r"\s+(?:hd|hq|4k|(?:official|oficial)(?:\s+(?:music|lyric|performance))?"
    r"\s+(?:video|audio|visuali[sz]er))\s*$",
    re.IGNORECASE,
)
_YT_PIPE = re.compile(r"\s+[|\u2502]\s+.*$")
_CHANNEL_SUFFIX = re.compile(r"(?:\s*-\s*topic|vevo|\s+official|\s+oficial)\s*$", re.IGNORECASE)

# One track is compared with up to 50 songs per search, and the same names come back all the time.
# Bounded, because memory is tight: a few MB when all are full.
_remembered = lru_cache(maxsize=4096)


def fold(text: str) -> str:
    """Lowercase, fold accents (NFKD), unify dashes and quotes."""
    if text.isascii():
        return text.lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _DASHES.sub("-", text).replace("\u2019", "'").replace("\u2018", "'")
    return text.lower()


def _finish(text: str) -> str:
    text = text.replace("&", " and ").replace("+", " and ")
    return " ".join(_NON_WORD.sub(" ", text).split())


@_remembered
def normalize_text(text: str) -> str:
    """Comparable words of any text, with nothing left out."""
    return _finish(fold(text))


def strip_featuring(text: str) -> str:
    text = _FEAT_BRACKET.sub("", text)
    return _FEAT_TRAILING.sub("", text).strip()


def strip_versions(text: str) -> str:
    """Drop "(Remastered 2011)", "- Radio Edit", "(Deluxe)", "(Live)" style suffixes."""
    previous = None
    while previous != text:
        previous = text
        text = _VERSION_BRACKET.sub("", text)
        text = _VERSION_DASH.sub("", text)
    return text.strip()


@_remembered
def normalize_title(title: str) -> str:
    """Comparable core title: folded, featuring/version info and punctuation removed."""
    return _finish(strip_versions(strip_featuring(fold(title))))


@_remembered
def normalize_title_bare(title: str) -> str:
    """Like :func:`normalize_title` but also drops every bracketed part."""
    return _finish(_ANY_BRACKET.sub("", strip_versions(strip_featuring(fold(title)))))


@_remembered
def normalize_artist(artist: str) -> str:
    text = _finish(strip_featuring(fold(artist)))
    return _LEADING_THE.sub("", text)


# For text that :func:`fold` has already lowercased and stripped of accents.
_CYRILLIC = str.maketrans(
    {
        **dict(zip("абвгдезиклмнопрстуфыэіє", "abvgdeziklmnoprstufyeie", strict=True)),
        **{"ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch"},  # noqa: RUF001
        **{"ю": "yu", "я": "ya", "ъ": "", "ь": "", "ґ": "g"},
    }
)


def to_latin(text: str) -> str:
    """Folded Cyrillic text in Latin letters: "молчат дома" -> "molchat doma"."""
    return text.translate(_CYRILLIC)


_SPELLINGS = {"to": "2", "too": "2", "two": "2", "for": "4", "four": "4"}
_SPELLINGS |= {"you": "u", "are": "r", "and": "n"}


@_remembered
def title_key(title: str) -> str:
    """Equal for titles that differ only in spacing, punctuation, script or "2" for "to"."""
    words = to_latin(normalize_title(title)).split()
    return "".join(_SPELLINGS.get(word, word) for word in words)


_ARTIST_SPLIT = re.compile(
    r"\s*(?:,|;|/|\s&\s|\sand\s|\sx\s|\svs\.?\s|\sfeat\.?\s|\sft\.?\s|\sfeaturing\s|\swith\s)\s*",
    re.IGNORECASE,
)


def split_artists(artist: str) -> list[str]:
    """Split "A, B & C feat. D" into its parts (the full string is kept too)."""
    parts = [p for p in _ARTIST_SPLIT.split(artist) if p.strip()]
    return [artist, *parts] if len(parts) > 1 else [artist]


def search_title(title: str) -> str:
    """Title as used in a Navidrome query: featuring info removed, punctuation kept."""
    return _SPACES.sub(" ", strip_featuring(title)).strip()


def search_title_bare(title: str) -> str:
    """Title for the last-resort query: no brackets, featuring or version suffixes."""
    text = strip_versions(strip_featuring(title))
    return _SPACES.sub(" ", _ANY_BRACKET.sub("", text)).strip()


def clean_youtube_title(title: str) -> str:
    """Remove "(Official Video)", "[Official Audio]", "(Lyrics)", "HD", "| extra" etc."""
    text = _DASHES.sub("-", title)
    text = _YT_PIPE.sub("", text)
    previous = None
    while previous != text:
        previous = text
        text = _YT_JUNK_BRACKET.sub("", text)
        text = _YT_JUNK_TRAILING.sub("", text)
    return _SPACES.sub(" ", text).strip(" -")


def clean_channel_name(channel: str) -> str:
    """ "Artist - Topic" / "ArtistVEVO" / "Artist Official" -> "Artist"."""
    return _CHANNEL_SUFFIX.sub("", channel).strip()


# What makes a video another recording than the song it is named after. Found in the words
# that :func:`normalize_text` leaves, once the song's own title and artists are taken out.
_RECORDINGS = {
    "live": r"live|unplugged|(?:en|ao|al) vivo|en directo|concert|conciert[oa]|concerto|festival|"
    r"performance|tour|on stage|tiny desk|glastonbury|coachella|lollapalooza|tomorrowland|"
    r"woodstock|rock in rio|wembley|stadium|arena|(?:opening|closing) ceremony|"
    r"(?:tonight|late|late late|today|ellen|graham norton) show|jools holland|"
    r"grammys?|vmas?|emas?|awards?|olympics?|halftime|super bowl|top of the pops|letterman|"
    r"kimmel|snl|on (?:cbs|nbc|abc|bbc|mtv)|performs|performing|performed (?:at|on)|"
    r"sessions?|soundcheck|rehearsals?",
    "altered": r"(?:super )?slowed|slow(?:ed)? down|sp(?:ed|eed|eeded) ?up|reverb|nightcore|"
    r"daycore|chipmunk|pitched|[38]d audio|8d|4\d\d ?hz|bass ?boost(?:ed)?|(?:hard)?tekk?|"
    r"hardstyle|phonk|loop(?:ed)?|\d+ hours?|extended|tik ?tok",
    "remix": r"remix(?:es|ed)?|rmx|mash ?up|bootleg|rework(?:ed)?|medley|megamix",
    "acoustic": r"acoustic|acustic[ao]|stripped|piano|orchestral|a ?cap?pella",
    "instrumental": r"instrumentals?|karaoke|backing track|playback|minus one",
    "cover": r"covers?|covered|tribute|made famous|in the style of|originally (?:performed )?by|"
    r"kidz bop|lullaby|music box|8 bit|parody|reaction|tutorial|lesson",
    "unfinished": r"demo|snippet|teaser|trailer|preview|full album|just dance|behind the scenes|"
    r"making of|interview",
    "rerecorded": r"re ?recorded|re ?recording|re ?enregistrement",
}
_RECORDING = {kind: re.compile(rf"\b(?:{words})\b") for kind, words in _RECORDINGS.items()}
# "Spanish Version" and "Tiesto Edit" are other recordings; "Album Version" is the song itself.
_OTHER_VERSION = re.compile(
    r"\b(?!(?:album|single|radio|original|main|standard|full|explicit|clean|official|video|audio|"
    r"lyrics?|music|remix|soundtrack|film|movie|lp|hd|hq|4k|uk|us|mono|stereo|"
    r"remaster(?:ed)?|short(?:ened)?|this|the|\d{4}) )"
    r"\w+ (?:version|ver|edit|mix)\b"
)
# What an album of other recordings is called. Fewer words than for a title: "Slow Down" and
# "Lullaby" are ordinary albums, and so is "Live Through This".
_ALBUMS = {
    "live": r"live (?:at|in|from|on)|live(?: \d{4})?$|unplugged|in concert",
    "altered": r"sp(?:ed|eed|eeded) up|slowed|nightcore|hardstyle|phonk",
    "remix": r"remix(?:es|ed)",
    "instrumental": r"karaoke|instrumentals?|backing tracks?",
    "cover": r"tributes? to|tribute album|made famous|in the style of|kidz bop|cover versions?|"
    r"(?:lullaby|8 bit|music box) (?:versions?|renditions?)",
}
_ALBUM = {kind: re.compile(rf"\b(?:{words})(?!\w)") for kind, words in _ALBUMS.items()}


@lru_cache(maxsize=64)
def _own_names(title: str, artists: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """What finds a song's own name and its artists in words, the longest first."""
    song, _, version = title.rpartition(" - ")
    named = [*_RECORDING.values(), _OTHER_VERSION]
    if song and any(pattern.search(normalize_text(version)) for pattern in named):
        title = song  # "Song - Sped Up": the version is not part of the name
    own = [normalize_title_bare(title), *(normalize_text(artist) for artist in artists)]
    names = sorted(filter(None, own), key=len, reverse=True)
    return tuple(re.compile(rf"\b{re.escape(name)}\b") for name in names)


def _without_names(text: str, title: str, artists: list[str]) -> str:
    """The words of *text* without the song's own name and its artists."""
    words = normalize_text(text)
    for name in _own_names(title, tuple(artists)):
        # A mark, so that the words around it don't become neighbours.
        words = name.sub("/", words, count=1)
    return words


def album_kinds(album: str, title: str, artists: list[str]) -> frozenset[str]:
    """Like :func:`recording_kinds`, for the name of the album that a song is on."""
    words = _without_names(album, title, artists)
    return frozenset(kind for kind, pattern in _ALBUM.items() if pattern.search(words))


def recording_kinds(text: str, title: str, artists: list[str]) -> frozenset[str]:
    """How *text* says that it is not the plain studio recording of *title*: live, altered...

    The song's own name doesn't count: "Live Forever" is not live, "Live Forever (Live)" is.
    """
    words = _without_names(text, title, artists)
    kinds = {kind for kind, pattern in _RECORDING.items() if pattern.search(words)}
    if _OTHER_VERSION.search(words):
        kinds.add("version")
    return frozenset(kinds)


_FEAT_NAMES = re.compile(
    r"\s(?:feat\.?|ft\.?|featuring)\s.*?(?=\s-\s|\s*[\(\[|\u2502]|$)", re.IGNORECASE
)
_GUESTS = re.compile(
    r"[\s\(\[](?:feat\.?|ft\.?|featuring)\s+(.+?)(?=\s-\s|[\(\)\[\]|\u2502]|$)", re.IGNORECASE
)
_FILM_CREDIT = re.compile(
    r"\s*(?:[\(\[]|-\s)\s*(?:music )?from\b[^\)\]]*"
    r"\b(?:album|soundtrack|motion picture|film|movie|series)\b[^\)\]]*[\)\]]?",
    re.IGNORECASE,
)


def strip_film_credit(title: str) -> str:
    """Drop '(from Birds of Prey: The Album)' and '- From the Motion Picture "Drive"'."""
    return _FILM_CREDIT.sub("", title).strip()


def guests(title: str) -> list[str]:
    """The artists that a title names after "feat."."""
    names: list[str] = []
    for found in _GUESTS.findall(title):
        whole, *parts = split_artists(found.strip())
        names += parts or [whole]
    return names


def expose_extras(title: str) -> str:
    """ "Song ft. B | Festival 2019" -> "Song (Festival 2019)".

    What follows a guest or a "|" is otherwise dropped along with it.
    """
    title = _FEAT_NAMES.sub(" ", title)
    title, *extras = re.split(r"\s*[|\u2502]+\s*", title)
    return " ".join([title, *(f"({extra})" for extra in extras if extra)])


def split_artist_title(title: str) -> tuple[str, str] | None:
    """Split "Artist - Title" (first " - " only); None if there is no separator."""
    text = _DASHES.sub("-", title)
    # Not the one in "Song (Live at the Forum, CA - June 1970)", unless a bracket is left open.
    outside = re.sub(r"[\(\[][^\(\)\[\]]*[\)\]]", lambda m: "_" * len(m.group()), text)
    at = outside.find(" - ")
    if at < 0:
        return None
    artist, rest = text[:at].strip(), text[at + 3 :].strip()
    if not artist or not rest:
        return None
    return artist, rest


# Labels that say a song was censored, and nothing else: not "Come Clean" or "Clean Bandit".
_CLEAN_LABEL = re.compile(
    r"\s*[\(\[](?!\s*(?:feat|ft|with)\b)[^\)\]]*"
    r"\b(?:clean(?! bandit)|edited|censored)\b[^\)\]]*[\)\]]"
    r"|\s-\s(?:clean|edited|censored)(?: (?:version|edit|album|radio edit))?\s*$",
    re.IGNORECASE,
)


def is_labelled_clean(name: str) -> bool:
    """Whether the name of a song or an album says that it is the censored version."""
    return bool(_CLEAN_LABEL.search(_DASHES.sub("-", name)))


def strip_clean_label(title: str) -> str:
    """ "Without Me (Edited)" -> "Without Me"."""
    return _CLEAN_LABEL.sub("", _DASHES.sub("-", title)).strip() or title


_NAMED_VERSION_WORDS = rf"{_VERSION_WORDS}|rework|re-?edit|bootleg|vip|dub|sessions?|ver"
_NAMED_VERSION = re.compile(
    rf"[\(\[][^\)\]]*\b(?:{_NAMED_VERSION_WORDS})\b[^\)\]]*[\)\]]"
    rf"|\s-\s(?:(?!\s-\s).)*\b(?:{_NAMED_VERSION_WORDS})\b.*$",
    re.IGNORECASE,
)
_PLAIN_VERSION_WORDS = re.compile(
    r"re|master|remaster(?:ed)?|radio|edit(?:ed|ion)?|single|album|version|ver|deluxe|expanded|"
    r"live|mono|stereo|explicit|clean|bonus|track|original|mix|remix|anniversary|audio|video|"
    r"official|lyrics?|music|the|at|in|on|from|and|a|of|uk|us|hd|4k|digital|rework|full|main|\d+"
)


@_remembered
def version_names(title: str) -> frozenset[str]:
    """What tells a version from others of its kind: "(Molella Radio Edit)" -> {"molella"}."""
    found = " ".join(_NAMED_VERSION.findall(strip_featuring(fold(title))))
    words = _finish(found).split()
    return frozenset(w for w in words if not _PLAIN_VERSION_WORDS.fullmatch(w))


_LATIN_RUN = re.compile(r"[\u0000-\u024f\u2000-\u206f]+")


def other_script_parts(title: str) -> list[str]:
    """ "Hug \ud3ec\uc639" -> ["Hug", "\ud3ec\uc639"]; nothing for a title in one script."""
    title = strip_featuring(title)
    latin = [p.strip(" -/()[]") for p in _LATIN_RUN.findall(title)]
    other = [p.strip(" -/()[]") for p in _LATIN_RUN.split(title)]
    latin = [p for p in latin if re.search(r"[a-zA-Z]", p)]
    other = [p for p in other if p]
    if not latin or not other:
        return []
    return [*latin, *(q for p in latin for q in p.split(" - ")), *other, " ".join(other)]


_WITH = re.compile(r"[\(\[]\s*with\s+([^\)\]]+)", re.IGNORECASE)


def named_guests(title: str) -> list[str]:
    """Like :func:`guests`, with those of "(with B)", which can also be other words."""
    names = guests(title)
    for found in _WITH.findall(title):
        whole, *parts = split_artists(found.strip())
        names += parts or [whole]
    return names
