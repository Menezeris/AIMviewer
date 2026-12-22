"""Reading files of our own storage (AIMforked D-304: no bucket is public).

`documents.location` and the paths of the revision archive keep naming the object by its old public address; the
address opens nothing any more. Jobs read the object with the service key instead. An address outside our storage is
opened as it is, and the key is never sent there.
"""

from __future__ import annotations

import os
import re
import urllib.parse
import urllib.request

_OBJECT_RE = re.compile(r"^/storage/v1/object/(?:public|sign|authenticated)/(.+)$")


def storage_request(location: str, base: str | None = None, key: str | None = None) -> urllib.request.Request:
    """The request that reads `location`: through `/object/authenticated/` for our own storage, else unchanged."""
    base = os.environ.get("SUPABASE_URL") if base is None else base
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") if key is None else key
    url = urllib.parse.urlsplit(location)
    if base and key:
        own = urllib.parse.urlsplit(base)
        match = _OBJECT_RE.match(url.path)
        if match and (url.scheme, url.netloc) == (own.scheme, own.netloc):
            return urllib.request.Request(
                f"{own.scheme}://{own.netloc}/storage/v1/object/authenticated/{match.group(1)}",
                headers={"Authorization": f"Bearer {key}", "apikey": key},
            )
    return urllib.request.Request(urllib.parse.urlunsplit(url._replace(fragment="")))


def open_stored(location: str, timeout: float = 120):
    """`urlopen` for a stored location; use it as a context manager."""
    return urllib.request.urlopen(storage_request(location), timeout=timeout)
