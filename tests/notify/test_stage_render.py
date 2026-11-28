"""The Telegram text of a new deal: HTML with the lot's values escaped."""

from datetime import UTC, datetime
from decimal import Decimal

from mprobot.config import Settings
from mprobot.db.models import Deal, Lot
from mprobot.notify import stage


def test_render_is_escaped_html_with_platform_name_number_and_links():
    lot = Lot(platform="utp_sbast", external_id="e942", title="Kaspersky <Security> & Co", url="https://x.test/n?a=1&b=2",
              customer_name='АО "ПСЗ "ЯНТАРЬ"', nmc=Decimal("491167.50"),
              kp_deadline=datetime(2026, 10, 14, 12, tzinfo=UTC),
              raw={"feed_title": "СберB2B", "number": "43005583"})
    deal = Deal(id=560, met=5, margin=Decimal("56937.43"), reason="5/5: все условия выполнены")
    text = stage.render(lot, deal, Settings(_env_file=None, public_base_url="https://softline.test"))
    lines = text.split("\n")
    assert lines[0] == "<b>Новая сделка 5/5</b>" and lines[1] == ""
    assert lines[2] == "<b>Kaspersky &lt;Security&gt; &amp; Co</b>"
    assert lines[3] == "СберB2B, № 43005583" and lines[4] == ""
    assert lines[5] == "Заказчик: АО &quot;ПСЗ &quot;ЯНТАРЬ&quot;"
    assert "НМЦ: <b>491 167,50 ₽</b>" in lines and "Срок подачи КП: 14.10.2026 15:00 МСК" in lines
    assert lines[-1] == ('<a href="https://softline.test/deals/560">Открыть сделку</a> · '
                         '<a href="https://x.test/n?a=1&amp;b=2">Источник</a>')
