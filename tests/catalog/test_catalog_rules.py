import pytest

from mprobot.catalog.rules import (
    SeatNeed,
    band_fits,
    detect_vendor_slugs,
    extract_articles,
    license_type,
    seat_band,
    seat_need,
    sku_norm,
    term_info,
)


@pytest.mark.parametrize("raw, norm", [
    ("LBW-BC-12M-67-B3", "LBWBC12M67B3"),
    (" lbw bc-12m 67–b3 ", "LBWBC12M67B3"),
    ("СBSS1PC0GB-1Y-SUB ", "CBSS1PC0GB1YSUB"),  # Cyrillic С
    ("TLPT00Х8600DIG", "TLPT00X8600DIG"),  # Cyrillic Х
    ("+0257017", "+0257017"),
])
def test_sku_norm(raw, norm):
    assert sku_norm(raw) == norm


@pytest.mark.parametrize("text, months, perpetual", [
    ("Электронная лицензия на 2 года по количеству узлов", 24, False),
    ("продление на 1 год на 67 ПК", 12, False),
    ("электронная лицензия на 24 месяца, 180 узлов", 24, False),
    ("ЦУ) на 67 рабочих мест, 12 мес.", 12, False),
    ("дозакуп сервисов: на 1 месяц", 1, False),
    ("сроком на один год", 12, False),
    ("Бессрочная лицензия СКЗИ КриптоПро CSP 5.0", None, True),
    ("на срок действия исключительного права, с обновлениями на 12 мес.", 12, True),
    ("на одном рабочем месте", None, False),
    ("до 1000 одновременных подключений", None, False),
])
def test_term_info(text, months, perpetual):
    info = term_info(text)
    assert (info.months, info.perpetual) == (months, perpetual)


@pytest.mark.parametrize("text, default, kind", [
    ("Kaspersky ... Продление лицензии: Электронная лицензия на 2 года", "new", "renewal"),
    ("Kaspersky ... Лицензия Base: Электронная лицензия на 2 года", "new", "new"),
    ("Kaspersky ... Cross-grade на лицензию: на 2 года", "new", "upgrade"),
    ("РЕД ОС. Техническая поддержка Стандартный уровень: 2 года", "new", "support"),
    ("Сертификат на техническую поддержку СКЗИ КриптоПро CSP", "new", "support"),
    ("Предоставление доступа к сервисам Яндекс 360 для бизнеса, тариф Продвинутый", "new", "subscription"),
    ("Сертификат на сопровождение Кибер Бэкап. Продление", "new", "renewal"),
    ("Лицензия Microsoft Office LTSC Professional Plus 2021", None, None),
    ("Продлённая лицензия Kaspersky Endpoint Security на 1 год", "new", "renewal"),
    ("Продлённая лицензия Kaspersky Endpoint Security на 1 год", None, "renewal"),
    ("Продление лицензии Dr.Web на 1 год", None, "renewal"),
    ("Новая лицензия Kaspersky Endpoint Security", None, "new"),
    ("Неисключительное право использования СКЗИ КриптоПро CSP 5.0 (бессрочная лицензия)", None, "new"),
])
def test_license_type(text, default, kind):
    assert license_type(text, default=default) == kind


@pytest.mark.parametrize("text, band", [
    ("Комплексная защита + Центр управления продление на 1 год на 67 ПК", (67, 67)),
    ("PRO32 Endpoint Security Standard продление 1 год и 112 пользователей", (112, 112)),
    ("на 67 рабочих мест, 12 мес.", (67, 67)),
    ("на 24 месяца, 180 узлов", (180, 180)),
    ("40 учетных записей", (40, 40)),
    ("лицензия на 5-9 ПК", (5, 9)),
    ("тариф Продвинутый на 1 учетную запись", None),  # per-unit price, not a band
    ("на одном TLS-сервере до 1000 одновременных подключений", None),
    ("Электронная лицензия на 2 года по количеству узлов", None),
])
def test_seat_band(text, band):
    assert seat_band(text) == band


def test_extract_articles_finds_store_articles_and_skips_words():
    text = ("Kaspersky KL4210RASDQ и LBW-BC-12M-67-B3, PRO32-PSS-CLS-1Y-112-RN-RU, "
            "REDOS-DSP-SUP-CER-STD-2YE-0126; CSP 5.0 на 2 года, 180 узлов, ФСТЭК")
    arts = extract_articles(text)
    assert {"KL4210RASDQ", "LBWBC12M67B3", "PRO32PSSCLS1Y112RNRU", "REDOSDSPSUPCERSTD2YE0126"} <= set(arts)
    assert not {"CSP", "50", "ФСТЭК", "2", "180"} & set(arts)


@pytest.mark.parametrize("text, hint, slugs", [
    ("Kaspersky Endpoint Security для бизнеса", None, {"kaspersky"}),
    ("Продление Доктор Веб Desktop Security Suite", None, {"drweb"}),
    ("антивирус PRO32 Endpoint Security", None, {"pro32"}),
    ("ОС РЕД ОС, рабочая станция", None, {"redsoft"}),
    ("СКЗИ КриптоПро CSP", None, {"kripto-pro"}),
    ("Яндекс 360 для бизнеса", None, {"yandex"}),
    ("что-то", "Dr.Web", {"drweb"}),
    ("Лицензия Microsoft Office LTSC", None, set()),
])
def test_detect_vendor(text, hint, slugs):
    assert detect_vendor_slugs(text, hint) == slugs


@pytest.mark.parametrize("seats, lo, hi, need, fits", [
    (None, 100, 150, SeatNeed(150, 249, True), False),  # an offer capped at 150 does not cover 150-249
    (None, 150, 249, SeatNeed(150, 249, True), True),
    (None, 1, None, SeatNeed(150, 249, True), True),
    ((67, 67), 1, 1, SeatNeed(67, 67, True), True),
    ((67, 67), 1, 1, SeatNeed(1, 1, False), None),  # order quantity is not a package size
    ((5, 9), 1, 1, SeatNeed(150, 249, True), False),
    (None, None, None, SeatNeed(5, 5, True), None),
])
def test_band_fits_covers_the_whole_requested_interval(seats, lo, hi, need, fits):
    assert band_fits(seats, lo, hi, need) == fits


def test_seat_need_keeps_the_interval_and_where_it_came_from():
    assert seat_need("KES на 24 месяца, 150-249 узлов", 1) == SeatNeed(150, 249, True)
    assert seat_need("KES на 24 месяца", 180) == SeatNeed(180, 180, False)
    assert seat_need("KES", None) is None


def test_seat_need_keeps_an_explicit_single_seat():
    assert seat_need("Лицензия Dr.Web на 1 узел", None) == SeatNeed(1, 1, True)
    assert seat_need("КриптоПро CSP, 1 пользователь", 1) == SeatNeed(1, 1, True)
    # per-seat units: 20 single-seat licences are 20 seats
    assert seat_need("КриптоПро CSP на 1 рабочее место", 20) == SeatNeed(20, 20, True)
    assert seat_band("тариф Продвинутый на 1 учетную запись") is None  # offer names: still a per-unit price
