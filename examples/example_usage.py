"""
TJKScraper'ın temel kullanım örneği.

İki senaryo gösterilir:
  1) Genel API: ham bir sayfayı çekip `parse_data` ile düzenli veriye dönüştürmek
     (sayfaya özel `selector_map` / `row_selector` / `custom_parser` projeye göre
     bir sonraki adımda doldurulacaktır).
  2) Günlük yarış programı: `get_daily_hippodromes` ve `get_daily_program` ile
     TJK'nın JSON veri servisinden belirli bir tarih/hipodrom için tam koşu programını
     (koşu + at + jokey + antrenör + sahip bilgileriyle) çekmek.
"""

from tjk_scraper import TJKScraper


def example_generic_fetch() -> None:
    with TJKScraper(
        base_url="https://www.tjk.org",
        use_selenium=False,   # JS render gereken sayfalarda True yapılabilir.
        min_delay=1.5,
        max_delay=3.5,
        max_retries=3,
    ) as scraper:

        # 1) Ham içeriği çek (örnek: ana sayfa).
        raw_html = scraper.fetch_page_content(url="/", response_type="html")

        # 2) Ham içeriği düzenli veriye dönüştür.
        #    NOT: selector_map henüz tanımlanmadığı için bu örnek boş bir sonuç döner;
        #    gerçek alanlar bir sonraki adımda sayfaya özel olarak eklenecek.
        df = scraper.parse_data(
            raw_content=raw_html,
            content_type="html",
            row_selector=None,
            selector_map=None,
        )

        print(df)


def example_daily_program() -> None:
    with TJKScraper(min_delay=1.0, max_delay=2.0) as scraper:
        # 1) Belirli bir tarihte yarış koşulan hipodromları listele.
        hippodromes = scraper.get_daily_hippodromes(date="29/06/2025")
        print(hippodromes)

        # 2) Seçilen hipodromun (örn. İstanbul/Veliefendi) tam koşu programını çek.
        df = scraper.get_daily_program(date="29/06/2025", hipodrom_key="ISTANBUL")
        print(df.head())


if __name__ == "__main__":
    example_generic_fetch()
    example_daily_program()
