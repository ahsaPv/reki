"""Subsonic response envelope + XML/JSON serialization.

All endpoints build a plain dict; ``render`` turns it into either JSON or XML
depending on the client's ``f`` parameter. One serializer, used everywhere.

Convention for the data model: within a child element dict, scalar values become
XML attributes and nested dict/list values become child elements (exactly what
the Subsonic schema expects).
"""

from __future__ import annotations

from typing import Any

from fastapi.responses import Response

from ..config import settings

XMLNS = "http://subsonic.org/restapi"


class SubsonicError(Exception):
    """Carries a Subsonic-style error; rendered by a global handler."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# Subsonic error codes (subsonic.md §5.3)
ERR_GENERIC = 0
ERR_MISSING_PARAM = 10
ERR_CLIENT_TOO_OLD = 20
ERR_SERVER_TOO_OLD = 30
ERR_WRONG_CREDENTIALS = 40
ERR_UNAUTHORIZED = 50
ERR_NOT_FOUND = 70


def _attr(s: Any) -> str:
    if s is None:
        return ""
    if isinstance(s, bool):
        return "true" if s else "false"
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _text(s: Any) -> str:
    if s is None:
        return ""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _child(name: str, value: Any) -> str:
    """Render one XML element. A dict maps scalars->attrs, values->nested elts."""
    if isinstance(value, list):
        return "".join(_child(name, item) for item in value)
    if not isinstance(value, dict):
        return f"<{name}>{_text(value)}</{name}>"

    attrs: list[str] = []
    nested: list[str] = []
    text = None
    for k, v in value.items():
        if k == "__text__":
            text = v
        elif isinstance(v, (dict, list)):
            if v:
                nested.append(_child(k, v))
        elif v is not None:
            attrs.append(f'{k}="{_attr(v)}"')
    attr_str = (" " + " ".join(attrs)) if attrs else ""
    inner = "".join(nested) if nested else (_text(text) if text is not None else "")
    return f"<{name}{attr_str}>{inner}</{name}>"


def _envelope(status: str, fmt: str, data: dict, version: str | None = None) -> dict:
    """Build the root ``subsonic-response`` dict.

    The ``type`` field is required by OpenSubsonic clients (castafiore,
    Supersonic, ...) — without it they crash deserializing the response. We
    derive it from the single data container (e.g. ``artists``, ``song``) and
    fall back to ``empty`` for content-less responses like ``ping``.
    """
    root = {
        "status": status,
        "version": version or settings.api_version,
        "openSubsonic": True,
    }
    data = data or {}
    # type = name of the one data container, else "empty"
    containers = {
        k for k, v in data.items()
        if k != "type" and (isinstance(v, (dict, list)))
    }
    if containers:
        root["type"] = next(iter(containers))
    else:
        root["type"] = "empty"
    root.update(data)
    return root


def to_xml(payload: dict) -> str:
    root = payload["subsonic-response"]
    status = root.get("status", "ok")
    version = root.get("version", settings.api_version)
    type_ = root.get("type", "")
    children = []
    for k, v in root.items():
        if k in ("status", "version", "type", "openSubsonic"):
            continue
        if v:
            children.append(_child(k, v))
    type_attr = f' type="{_attr(type_)}"' if type_ else ""
    open_attr = ' openSubsonic="true"' if root.get("openSubsonic") else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<subsonic-response xmlns="{XMLNS}" status="{status}" version="{version}"{type_attr}{open_attr}>'
        f"{''.join(children)}"
        f"</subsonic-response>"
    )


def render(payload: dict, fmt: str = "xml") -> Response:
    if fmt == "json":
        import json as _json

        return Response(content=_json.dumps(payload, ensure_ascii=False), media_type="application/json")
    return Response(content=to_xml(payload), media_type="application/xml")


def ok_response(data: dict, fmt: str = "xml") -> Response:
    payload = {"subsonic-response": _envelope("ok", fmt, data)}
    return render(payload, fmt)


def error_response(code: int, message: str, fmt: str = "xml", version: str | None = None) -> Response:
    return render(
        {
            "subsonic-response": _envelope(
                "failed", fmt, {"error": {"code": code, "message": message}}, version
            )
        },
        fmt,
    )
