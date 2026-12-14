"""Public attribution for an X translation. The canonical URL stays in its manifest."""
import re

_SOURCE = re.compile(r'https://x\.com/[A-Za-z0-9_-]+/status/([0-9]{1,30})\Z')
_LABEL = 'X 原帖编号 '


def caption_header(name, url, post_id):
    match = _SOURCE.fullmatch(url)
    if not match or match[1] != str(post_id):
        raise ValueError('TWEET_CAPTION_SOURCE_MISMATCH')
    return f'{name}｜原帖中文翻译（非原图）\n{_LABEL}{post_id}'


def caption_binding(caption, url):
    """Return the visible token and its evidence field, including old URL captions."""
    if not isinstance(caption, str) or not isinstance(url, str):
        return None
    match = _SOURCE.fullmatch(url)
    if not match:
        return None
    marker = _LABEL + match[1]
    labelled = [line for line in caption.splitlines() if line.startswith(_LABEL)]
    if labelled:
        if labelled == [marker] and not re.search(r'https?://', caption, re.I):
            return ('source_id', marker)
        return None
    if re.search(re.escape(url) + r'(?![A-Za-z0-9_/?#])', caption):
        return ('source_url', url)
    return None
