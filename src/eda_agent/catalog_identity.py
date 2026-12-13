"""Bind a supplier storefront spelling and a CAD spelling to the same SKU.

This is identity reconciliation, not fuzzy part matching or technical
qualification. A conflicting footprint, model constraint or document still
fails the existing checks.
"""
import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urlsplit
from urllib.request import Request, urlopen

from .materials import LCSC_PATTERN

_MAX_PAGE = 512 * 1024


class _ProductData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._data = None
        self.products = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type", "").lower() == "application/ld+json":
            self._data = []

    def handle_data(self, data):
        if self._data is not None:
            self._data.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self._data is None:
            return
        try:
            value = json.loads("".join(self._data))
        except ValueError:
            value = None
        self._data = None
        for entry in value if isinstance(value, list) else [value]:
            if isinstance(entry, dict):
                self.products.extend(item for item in [entry, *(entry.get("@graph", [])
                                     if isinstance(entry.get("@graph"), list) else [])]
                                     if isinstance(item, dict) and item.get("@type") == "Product")


def product_witness(raw, code, reported_mpn, document):
    html = raw.decode("utf-8", errors="replace")
    parser = _ProductData()
    parser.feed(html)
    exact = [item for item in parser.products if item.get("sku") == code]
    if len(exact) != 1 or str(exact[0].get("mpn", "")).casefold() != reported_mpn.casefold():
        return None
    candidates = set(re.findall(r"https://datasheet\.lcsc\.com/datasheet/pdf/[a-f0-9]{32}\.pdf\?productCode="
                                + re.escape(code) + r"(?![A-Z0-9])", html))
    if candidates != {urldefrag(document).url}:
        return None
    return {"supplier_mpn": exact[0]["mpn"], "manufacturer_document": candidates.pop(),
            "catalog_sha256": hashlib.sha256(raw).hexdigest()}


def corroborate(part, imported, task, catalog):
    reported, actual, code = part.mpn, imported.mpn, part.lcsc_part
    if (code != imported.code or not re.fullmatch(LCSC_PATTERN, code)
            or reported.casefold() in task.casefold()
            or any(key != code and row["mpn"].casefold() == reported.casefold() for key, row in catalog.items())
            or not actual.casefold().startswith(reported.casefold()) or len(actual) <= len(reported)):
        return None
    # Both forms must be observed independently under the same exact C-number.
    # A fragment on the evidence link does not change document identity.
    catalog_url = f"https://www.lcsc.com/product-detail/{code}.html"
    try:
        with urlopen(Request(catalog_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as response:
            final = urlsplit(response.url)
            if final.scheme != "https" or final.hostname != "www.lcsc.com":
                return None
            raw = response.read(_MAX_PAGE + 1)
        if len(raw) > _MAX_PAGE:
            return None
        witness = product_witness(raw, code, reported, part.datasheet_url)
    except (OSError, ValueError):
        return None
    if witness:
        return {**witness, "lcsc_part": code, "cad_mpn": actual, "refs": part.refs,
                "catalog_url": catalog_url}
    return None
