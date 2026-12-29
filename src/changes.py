"""
What everything that users can change has in common: errors and names of files.
"""

import os
import re
import unicodedata


class ChangeError(Exception):
    """A change that is not possible. The text is meant for the user."""


class FileError(ChangeError):
    """This file can not be added, but others can"""


def plain_text(text) -> str:
    """The text on one line, without characters that cannot be seen or that change the text around it"""
    text = unicodedata.normalize('NFC', text) if isinstance(text, str) else ''
    text = re.sub(r'[\x00-\x1f\x7f\ud800-\udfff]', ' ', text)
    text = re.sub('[\u202a-\u202e\u2066-\u2069]', '', text)
    return ' '.join(text.split())


def file_name(text) -> str:
    """The text as the name of a file or folder on every system, or '' if nothing is left"""
    name = re.sub(r'[/\\:*?"<>|]', '-', plain_text(text)).strip('. ')
    if re.fullmatch(r'(con|prn|aux|nul|com\d|lpt\d)', name, re.IGNORECASE):
        name += '-'         # Windows can not have these
    return name if any(unicodedata.category(letter)[0] in 'LNPS' for letter in name) else ''


def write_file(path: str, content: bytes):
    """Write a complete file or none, also if the power fails"""
    with open(path + '.new', 'wb') as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + '.new', path)
