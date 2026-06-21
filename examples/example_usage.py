"""
TJKScraper'ın temel kullanım örneği.

Bu dosya, gerçek bir sayfaya özel veri çekmek için DEĞİL; sınıfın genel API'sinin
nasıl çağrılacağını göstermek için hazırlanmıştır. Sayfaya özel `selector_map` /
`row_selector` / `custom_parser` değerleri, projenin bir sonraki adımında
belirlenecek spesifik TJK sayfalarına göre doldurulacaktır.
"""

from tjk_scraper import TJKScraper


def main() -> None:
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


if __name__ == "__main__":
    main()
