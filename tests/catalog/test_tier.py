"""Out-of-band quantity tier: the exact article is missing only because its quantity band is not in the price
list, so the nearest band of the same family, term and licence type is picked and flagged for a price check."""

from __future__ import annotations

from decimal import Decimal

from mprobot.catalog.tier import TIER_FLAG, out_of_band_pick, tier_swap

JURY = ("Kaspersky Security для интернет-шлюзов Russian Edition. 500-999 Node 1 year Renewal License, "
        "артикул KL4413RAUFR")
# band letter -> (min_qty, max_qty), as the store sells KL4413RA*
BANDS = {"K": (10, 14), "M": (15, 19), "N": (20, 24), "P": (25, 49), "Q": (50, 99), "R": (100, 149),
         "S": (150, 249), "T": (250, 499)}
SUFFIXES = {"FR": ("renewal", 12), "DR": ("renewal", 24), "FE": ("new", 12), "FQ": ("renewal", 12),
            "FW": ("upgrade", 12)}


def _offer(sku: str, lo: int, hi: int, license_type: str, term: int) -> dict:
    kind = {"renewal": "Продление лицензии", "new": "Базовая лицензия", "upgrade": "Cross-grade"}[license_type]
    if sku.endswith("Q"):
        kind = "Продление академической лицензии"
    return {"offer_id": f"o-{sku}", "sku": sku, "family": "kaspersky-security-dlya-internet-shlyuzov",
            "name": f"Kaspersky Security для интернет-шлюзов. {kind}: Электронная лицензия на {term // 12} год",
            "vendor": "«Лаборатория Касперского»", "price": Decimal("900.00") - lo, "min_qty": lo, "max_qty": hi,
            "seats": None, "term_months": term, "perpetual": False, "license_type": license_type,
            "on_request": False, "band_ok": False, "match": "trgm", "score": 0.7}


def family() -> list[dict]:
    return [_offer(f"KL4413RA{band}{suffix}", lo, hi, *SUFFIXES[suffix])
            for band, (lo, hi) in BANDS.items() for suffix in SUFFIXES]


def test_jury_line_above_every_band_takes_the_highest_band_of_the_same_term_and_type():
    pick = out_of_band_pick(JURY, Decimal("750"), family())
    assert pick is not None
    assert pick.candidate["sku"] == "KL4413RATFR"  # 1 year, renewal, band 250-499
    assert TIER_FLAG in pick.reason and "KL4413RAUFR" in pick.reason


def test_qty_below_the_lowest_band_takes_the_lowest_band():
    pick = out_of_band_pick("Kaspersky Security для интернет-шлюзов, продление на 2 года, KL4413RAADR", 3,
                            family())
    assert pick is not None and pick.candidate["sku"] == "KL4413RAKDR"


def test_no_pick_when_the_article_itself_is_in_the_shortlist():
    offers = family() + [_offer("KL4413RAUFR", 500, 999, "renewal", 12) | {"band_ok": True, "match": "article"}]
    assert out_of_band_pick(JURY, 750, offers) is None


def test_no_pick_when_a_band_of_the_variant_covers_the_qty():
    text = "Kaspersky Security для интернет-шлюзов, продление на 1 год, артикул KL4413RAUFR"
    assert out_of_band_pick(text, 200, family()) is None  # 200 fits KL4413RASFR (150-249)
    assert out_of_band_pick(text, 750, family()).candidate["sku"] == "KL4413RATFR"


def test_no_pick_without_the_same_term_and_type_in_the_family():
    offers = [o for o in family() if not o["sku"].endswith("FR")]
    assert out_of_band_pick(JURY, 750, offers) is None


def test_no_pick_without_an_article():
    assert out_of_band_pick("Kaspersky Security для интернет-шлюзов, продление на 1 год, 750 узлов", 750,
                            family()) is None


def test_a_model_pick_missing_only_the_band_is_swapped_to_the_nearest_band_of_the_same_product():
    offers = family()
    text = "Kaspersky Security для интернет-шлюзов, продление лицензии на 1 год, 750 узлов"
    picked = next(o for o in offers if o["sku"] == "KL4413RAKFR")
    swap = tier_swap(text, 750, picked, offers)
    assert swap is not None and swap.candidate["sku"] == "KL4413RATFR" and TIER_FLAG in swap.reason


def test_a_model_pick_with_a_wrong_term_is_not_swapped():
    offers = family()
    text = "Kaspersky Security для интернет-шлюзов, продление лицензии на 2 года, 750 узлов"
    picked = next(o for o in offers if o["sku"] == "KL4413RAKFR")  # 1 year: the term check fails too
    assert tier_swap(text, 750, picked, offers) is None


def test_a_model_pick_that_fits_its_band_is_not_swapped():
    offers = family()
    text = "Kaspersky Security для интернет-шлюзов, продление лицензии на 1 год, 12 узлов"
    picked = next(o for o in offers if o["sku"] == "KL4413RAKFR")
    assert tier_swap(text, 12, picked, offers) is None
