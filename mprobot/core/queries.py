"""Software query words and ОКПД2 prefixes shared by plugins (search) and the prefilter (match).

`SEARCH_QUERIES` are what a plugin types into a platform's search box. `text_mentions_software`
and `okpd2_is_software` are the script half of the prefilter: a lot passes when either says yes.
Generic terms first, then vendors sold in the store.
"""

from __future__ import annotations

import re

GENERIC_QUERIES: tuple[str, ...] = (
    "программное обеспечение",
    "лицензия",
    "лицензии",
    "право использования",
    "неисключительные права",
    "ПО",
    "антивирус",
    "подписка",
    "продление лицензий",
    "сертификат технической поддержки",
)

VENDOR_QUERIES: tuple[str, ...] = (
    "Kaspersky",
    "Касперский",
    "Dr.Web",
    "Microsoft",
    "Windows",
    "Astra Linux",
    "РЕД ОС",
    "МойОфис",
    "Р7-Офис",
    "1С",
    "КриптоПро",
    "Secret Net",
    "Positive Technologies",
    "ESET",
    "Adobe",
    "Autodesk",
    "Veeam",
    "VMware",
    "Acronis",
    "Термит",
    "Крипто АРМ",
    "ViPNet",
    "Континент",
    "Ideco",
    "UserGate",
    "Postgres Pro",
    "Яндекс 360",
)

SEARCH_QUERIES: tuple[str, ...] = GENERIC_QUERIES + VENDOR_QUERIES

# ОКПД2: 58.29 - software publishing (packaged software, licences); 62.0x - IT services incl.
# software development and support (62.01, 62.02, 62.03, 62.09).
OKPD2_SOFTWARE_PREFIXES: tuple[str, ...] = ("58.29", "62.01", "62.02", "62.03", "62.09")

# Word stems matched case-insensitively at a word start. «ПО» is matched as a whole uppercase word
# separately: as a stem it would hit «поставка», «по», «опора».
_STEMS = (
    "программн", "лицензи", "антивирус", "право использования", "права использования",
    "неисключительн", "подписк", "софт", "операционн", "office", "subscription", "license",
)
_STEM_RE = re.compile(r"(?<![\w])(" + "|".join(re.escape(s) for s in _STEMS) + ")", re.IGNORECASE)
_PO_RE = re.compile(r"(?<![\w])ПО(?![\w])")
_VENDOR_RE = re.compile(
    r"(?<![\w])(" + "|".join(re.escape(v) for v in VENDOR_QUERIES if v not in ("1С", "Windows")) + r")",
    re.IGNORECASE,
)
_ONE_C_RE = re.compile(r"(?<![\w])1[СC](?![\w])")
_WINDOWS_RE = re.compile(r"(?<![\w])Windows(?![\w])", re.IGNORECASE)


def text_mentions_software(text: str | None) -> bool:
    """True when the text names software by a generic stem, «ПО» or a vendor."""
    if not text:
        return False
    return bool(
        _STEM_RE.search(text)
        or _PO_RE.search(text)
        or _VENDOR_RE.search(text)
        or _ONE_C_RE.search(text)
        or _WINDOWS_RE.search(text)
    )


def okpd2_is_software(code: str | None) -> bool:
    if not code:
        return False
    return code.strip().startswith(OKPD2_SOFTWARE_PREFIXES)
