"""A MIME message in the shape of the Gmail API's ``payload``, so one set of parsers reads both."""
from __future__ import annotations

import base64
import codecs
import re
from email.header import decode_header, make_header
from email.message import Message
from typing import Iterator

from src.services.email_ingestion.errors import MessageNotFound


def _text(value: str) -> str:
    """A header value as written: unfolded, with encoded words decoded."""
    # Unencoded 8-bit headers arrive as surrogates; they are nearly always UTF-8.
    value = str(value).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    value = re.sub(r"\r?\n(?=[ \t])", "", value)
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _filename(part: Message) -> str:
    # get_filename() loses unencoded UTF-8, so decode the two headers it reads first.
    headers = Message()
    for key, value in part.raw_items():
        if key.lower() in ("content-type", "content-disposition"):
            headers[key] = str(value).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    name = headers.get_filename()
    return _text(name) if name else ""


def _decoded(part: Message) -> bytes:
    if part.is_multipart():  # an attached email
        return b"".join(inner.as_bytes() for inner in part.get_payload())
    return part.get_payload(decode=True) or b""


def _windows_bytes(error: UnicodeDecodeError) -> tuple[str, int]:
    return error.object[error.start:error.end].decode("cp1252", "replace"), error.end


# Senders often put Windows bytes in mail labelled UTF-8 or ASCII, which Gmail reads.
codecs.register_error("windows_bytes", _windows_bytes)


def _utf8(part: Message, data: bytes) -> bytes:
    charset = part.get_content_charset() or "utf-8"
    try:
        name = codecs.lookup(charset).name
        if name in ("utf-8", "ascii"):
            return data.decode("utf-8", "windows_bytes").encode()
        # As browsers do: mail labelled Latin-1 is really its Windows superset.
        return data.decode("cp1252" if name == "iso8859-1" else name, "replace").encode()
    except (LookupError, ValueError):
        return data.decode("utf-8", "windows_bytes").encode()


def _walk(part: Message, number: str) -> Iterator[tuple[str, Message]]:
    """The part and everything under it, with dotted part numbers ("0" is the message)."""
    yield number or "0", part
    if part.is_multipart() and not _filename(part):
        for index, child in enumerate(part.get_payload(), 1):
            yield from _walk(child, f"{number}.{index}" if number else str(index))


def mime_to_payload(message: Message, number: str = "") -> dict:
    filename = _filename(message)
    payload = {
        "mimeType": message.get_content_type(),
        "filename": filename,
        "headers": [{"name": k, "value": _text(v)} for k, v in message.raw_items()],
    }
    if filename:
        payload["body"] = {"attachmentId": number or "0", "size": len(_decoded(message))}
    elif message.is_multipart():
        payload["body"] = {"size": 0}
        payload["parts"] = [
            mime_to_payload(child, f"{number}.{index}" if number else str(index))
            for index, child in enumerate(message.get_payload(), 1)
        ]
    else:
        data = _decoded(message)
        if message.get_content_maintype() == "text":
            data = _utf8(message, data)
        payload["body"] = {"data": base64.urlsafe_b64encode(data).decode(), "size": len(data)}
    return payload


def attachment_bytes(message: Message, attachment_id: str) -> bytes:
    for number, part in _walk(message, ""):
        if number == attachment_id and _filename(part):
            return _decoded(part)
    raise MessageNotFound("No such attachment")
