"""
TJK (Türkiye Jokey Kulübü) web sitesi için modüler, esnek veri çekme (scraping) altyapısı.

Bu modül, projenin temel taşı olan `TJKScraper` sınıfını içerir. Sınıf; statik HTML
sayfalarını `requests` ile, JavaScript ile render edilen veya XHR/API tabanlı dinamik
içerikleri ise gerektiğinde `Selenium` ile çekebilecek şekilde tasarlanmıştır.

Günlük yarış programı için TJK'nın kimlik doğrulama gerektirmeyen, JS render'a ihtiyaç
duymayan JSON veri servisi (`ebayi.tjk.org`) kullanılır: `get_daily_hippodromes` ile bir
tarihte yarış koşulan hipodromlar listelenir, `get_daily_program` ile seçilen hipodromun
tam koşu/at/jokey/antrenör/sahip verisi tek seferde, düzleştirilmiş şekilde çekilir.

Bir sonraki adımda, bu sınıf miras alınarak (inheritance) veya `parse_data` fonksiyonuna
sayfaya özel ayrıştırma (parsing) mantığı enjekte edilerek; geçmiş sonuçlar, at/jokey
istatistikleri gibi diğer spesifik veri kaynakları için de kullanılacaktır.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union

import requests
from bs4 import BeautifulSoup
from requests.exceptions import RequestException

try:
    import pandas as pd
except ImportError:  # pandas opsiyonel kabul edilir; sadece DataFrame istenirse gerekir.
    pd = None


# --------------------------------------------------------------------------- #
# Sabitler
# --------------------------------------------------------------------------- #

# Anti-bot sistemlerine takılmamak için rotasyonlu kullanılacak gerçekçi User-Agent havuzu.
DEFAULT_USER_AGENTS: List[str] = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
]

# TJK'nın yarış programı sayfasının arkasında, kimlik doğrulama gerektirmeyen ve
# JS render'a ihtiyaç duymayan düz JSON veri servisi. requests ile doğrudan okunabilir.
DATA_API_BASE_URL = "https://ebayi.tjk.org/s/d"

# get_daily_program / get_daily_hippodromes tarafından kabul edilen tarih girdi formatları.
_DATE_INPUT_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d.%m.%Y", "%Y%m%d")


@dataclass
class ScraperConfig:
    """TJKScraper davranışını kontrol eden ayarlar. Esneklik için tek bir yerde toplanır."""

    base_url: str = "https://www.tjk.org"
    min_delay: float = 1.5          # İstekler arası minimum bekleme (saniye)
    max_delay: float = 3.5          # İstekler arası maksimum bekleme (saniye)
    timeout: int = 15               # Tek bir isteğin zaman aşımı süresi (saniye)
    max_retries: int = 3            # Başarısız istekler için yeniden deneme sayısı
    backoff_factor: float = 2.0     # Yeniden denemeler arası üstel artış katsayısı
    user_agents: List[str] = field(default_factory=lambda: DEFAULT_USER_AGENTS)
    use_selenium: bool = False      # JS render gerektiren sayfalar için Selenium kullan
    headless: bool = True           # Selenium tarayıcısını arka planda (headless) çalıştır
    log_file: Optional[str] = "tjk_scraper.log"


class TJKScraper:
    """
    TJK web sitesinden veri çekmek için kullanılan esnek ve modüler scraper sınıfı.

    İki çalışma modu destekler:
      - "requests" modu (varsayılan): Statik HTML sayfaları ve düz JSON/XHR uç noktaları için.
      - "selenium" modu: JavaScript ile render edilen, requests'in tek başına yetmediği
        dinamik sayfalar için (use_selenium=True veya fetch_page_content çağrısında
        render_js=True verilerek tetiklenir).

    Selenium bağımlılığı yalnızca gerçekten ihtiyaç duyulduğunda (lazy import/init)
    yüklenir; bu sayede sadece requests tabanlı kullanımda Selenium kurulu olmak
    zorunda değildir.
    """

    def __init__(
        self,
        base_url: str = "https://www.tjk.org",
        use_selenium: bool = False,
        headless: bool = True,
        min_delay: float = 1.5,
        max_delay: float = 3.5,
        timeout: int = 15,
        max_retries: int = 3,
        backoff_factor: float = 2.0,
        user_agents: Optional[List[str]] = None,
        log_file: Optional[str] = "tjk_scraper.log",
        log_level: int = logging.INFO,
    ) -> None:
        self.config = ScraperConfig(
            base_url=base_url.rstrip("/"),
            min_delay=min_delay,
            max_delay=max_delay,
            timeout=timeout,
            max_retries=max_retries,
            backoff_factor=backoff_factor,
            user_agents=user_agents or DEFAULT_USER_AGENTS,
            use_selenium=use_selenium,
            headless=headless,
            log_file=log_file,
        )

        self.logger = self._setup_logger(log_level)

        # requests.Session: TCP bağlantılarını yeniden kullanarak performans kazandırır.
        self.session = requests.Session()
        self.session.headers.update(self._build_default_headers())

        # Selenium driver'ı yalnızca ilk kullanımda (lazy) başlatılır.
        self._driver = None

        # Rate-limiting için son istek zamanını takip ederiz.
        self._last_request_time: Optional[float] = None

        self.logger.info(
            "TJKScraper başlatıldı | base_url=%s | use_selenium=%s",
            self.config.base_url,
            self.config.use_selenium,
        )

    # ------------------------------------------------------------------ #
    # Kurulum yardımcıları
    # ------------------------------------------------------------------ #

    def _setup_logger(self, log_level: int) -> logging.Logger:
        """Hem konsola hem de (varsa) bir dosyaya yazan logger oluşturur."""
        logger = logging.getLogger(f"{__name__}.{id(self)}")
        logger.setLevel(log_level)
        logger.propagate = False

        if not logger.handlers:
            formatter = logging.Formatter(
                "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
            )

            console_handler = logging.StreamHandler()
            console_handler.setFormatter(formatter)
            logger.addHandler(console_handler)

            if self.config.log_file:
                file_handler = logging.FileHandler(self.config.log_file, encoding="utf-8")
                file_handler.setFormatter(formatter)
                logger.addHandler(file_handler)

        return logger

    def _build_default_headers(self) -> Dict[str, str]:
        """Her isteğin temel header'larını rastgele bir User-Agent ile üretir."""
        return {
            "User-Agent": self._get_random_user_agent(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Connection": "keep-alive",
        }

    def _get_random_user_agent(self) -> str:
        return random.choice(self.config.user_agents)

    def _get_selenium_driver(self):
        """Selenium WebDriver'ı yalnızca ihtiyaç duyulduğunda (lazy) oluşturur ve önbelleğe alır."""
        if self._driver is not None:
            return self._driver

        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service
            from webdriver_manager.chrome import ChromeDriverManager
        except ImportError as exc:
            raise RuntimeError(
                "Selenium kullanmak için 'selenium' ve 'webdriver-manager' paketlerinin "
                "kurulu olması gerekir. (pip install -r requirements.txt)"
            ) from exc

        options = Options()
        if self.config.headless:
            options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument(f"user-agent={self._get_random_user_agent()}")

        service = Service(ChromeDriverManager().install())
        self._driver = webdriver.Chrome(service=service, options=options)
        self._driver.set_page_load_timeout(self.config.timeout)
        self.logger.info("Selenium WebDriver başlatıldı (headless=%s)", self.config.headless)
        return self._driver

    # ------------------------------------------------------------------ #
    # Rate limiting
    # ------------------------------------------------------------------ #

    def _respect_rate_limit(self) -> None:
        """
        İstekler arasında rastgele bir süre bekleyerek hem sunucuyu yormamayı hem de
        bot tespit sistemlerinin kalıp (pattern) tanımasını zorlaştırmayı hedefler.
        """
        if self._last_request_time is not None:
            elapsed = time.monotonic() - self._last_request_time
            wait_time = random.uniform(self.config.min_delay, self.config.max_delay)
            remaining = wait_time - elapsed
            if remaining > 0:
                self.logger.debug("Rate limit: %.2f saniye bekleniyor.", remaining)
                time.sleep(remaining)

        self._last_request_time = time.monotonic()

    # ------------------------------------------------------------------ #
    # Veri çekme
    # ------------------------------------------------------------------ #

    def fetch_page_content(
        self,
        url: str,
        method: str = "GET",
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        response_type: str = "html",
        render_js: bool = False,
        wait_selector: Optional[str] = None,
        wait_timeout: int = 10,
    ) -> Optional[Union[str, Dict[str, Any]]]:
        """
        Hedef URL'den ham veriyi (HTML string veya JSON dict) güvenli bir şekilde çeker.

        Parametreler:
            url: Tam URL veya base_url'e göre göreceli yol (örn. "/Secenik/GunlukYarisProgrami").
            method: HTTP metodu ("GET" veya "POST").
            params: Query string parametreleri.
            data: POST isteği gövdesi (form-data).
            headers: İsteğe özel ek/override header'lar.
            response_type: "html" -> ham HTML metni döner, "json" -> parse edilmiş dict döner.
            render_js: True ise istek Selenium üzerinden yapılır (JS render gerektiren sayfalar).
            wait_selector: render_js=True iken, bu CSS selector görünür olana kadar beklenir.
            wait_timeout: wait_selector için maksimum bekleme süresi (saniye).

        Dönüş:
            Başarılıysa ham içerik (str ya da dict), tüm denemeler başarısız olursa None.
        """
        full_url = url if url.startswith("http") else f"{self.config.base_url}/{url.lstrip('/')}"
        use_selenium = render_js or self.config.use_selenium

        last_exception: Optional[Exception] = None

        for attempt in range(1, self.config.max_retries + 1):
            self._respect_rate_limit()
            try:
                self.logger.info(
                    "İstek gönderiliyor [%s/%s] | %s %s",
                    attempt, self.config.max_retries, method.upper(), full_url,
                )

                if use_selenium:
                    raw_content = self._fetch_with_selenium(
                        full_url, wait_selector=wait_selector, wait_timeout=wait_timeout
                    )
                else:
                    raw_content = self._fetch_with_requests(
                        full_url, method=method, params=params, data=data, headers=headers,
                        response_type=response_type,
                    )

                self.logger.info("İstek başarılı: %s", full_url)
                return raw_content

            except RequestException as exc:
                last_exception = exc
                self.logger.warning(
                    "İstek başarısız (deneme %s/%s) | %s | Hata: %s",
                    attempt, self.config.max_retries, full_url, exc,
                )
            except Exception as exc:  # Selenium veya beklenmeyen diğer hatalar
                last_exception = exc
                self.logger.error(
                    "Beklenmeyen hata (deneme %s/%s) | %s | Hata: %s",
                    attempt, self.config.max_retries, full_url, exc,
                )

            if attempt < self.config.max_retries:
                backoff = self.config.backoff_factor ** (attempt - 1)
                self.logger.debug("Yeniden denemeden önce %.2f saniye bekleniyor.", backoff)
                time.sleep(backoff)

        self.logger.error(
            "Tüm denemeler başarısız oldu | %s | Son hata: %s", full_url, last_exception
        )
        return None

    def _fetch_with_requests(
        self,
        url: str,
        method: str,
        params: Optional[Dict[str, Any]],
        data: Optional[Dict[str, Any]],
        headers: Optional[Dict[str, str]],
        response_type: str,
    ) -> Union[str, Dict[str, Any]]:
        """requests.Session üzerinden statik HTML veya JSON içerik çeker."""
        request_headers = self.session.headers.copy()
        request_headers["User-Agent"] = self._get_random_user_agent()
        if headers:
            request_headers.update(headers)

        response = self.session.request(
            method=method.upper(),
            url=url,
            params=params,
            data=data,
            headers=request_headers,
            timeout=self.config.timeout,
        )
        response.raise_for_status()

        if response_type == "json":
            return response.json()
        return response.text

    def _fetch_with_selenium(
        self,
        url: str,
        wait_selector: Optional[str],
        wait_timeout: int,
    ) -> str:
        """Selenium üzerinden JS ile render edilen sayfanın son HTML halini çeker."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        driver = self._get_selenium_driver()
        driver.get(url)

        if wait_selector:
            WebDriverWait(driver, wait_timeout).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, wait_selector))
            )

        return driver.page_source

    # ------------------------------------------------------------------ #
    # Veri ayrıştırma
    # ------------------------------------------------------------------ #

    def parse_data(
        self,
        raw_content: Union[str, Dict[str, Any]],
        content_type: str = "html",
        selector_map: Optional[Dict[str, str]] = None,
        row_selector: Optional[str] = None,
        json_record_path: Optional[List[str]] = None,
        custom_parser: Optional[
            Callable[[Union[str, Dict[str, Any]]], List[Dict[str, Any]]]
        ] = None,
        as_dataframe: bool = True,
    ) -> Union["pd.DataFrame", List[Dict[str, Any]]]:
        """
        Ham içeriği (HTML veya JSON) düzenli bir veri yapısına (DataFrame/list[dict]) dönüştürür.

        Bu metot bilinçli olarak bir TASLAK (draft) olarak tasarlanmıştır: TJK sitesindeki
        her sayfa tipi (yarış programı, sonuçlar, istatistikler vb.) farklı bir HTML/JSON
        yapısına sahip olacağından, gerçek alan eşleme mantığı `selector_map`,
        `row_selector`, `json_record_path` veya tamamen özel bir `custom_parser` fonksiyonu
        ile bir sonraki adımda sayfaya özel olarak beslenecektir.

        Parametreler:
            raw_content: fetch_page_content'ten dönen ham HTML metni veya JSON dict.
            content_type: "html" veya "json".
            selector_map: HTML için {"alan_adi": "css_selector"} eşlemesi.
            row_selector: HTML tablo/satır listelerinde her bir kaydı seçen CSS selector.
            json_record_path: JSON içinde kayıt listesine ulaşmak için anahtar yolu
                (örn. ["data", "results"]).
            custom_parser: Tüm varsayılan mantığı atlayıp ham içeriği doğrudan işleyen,
                sayfaya özel bir fonksiyon (en esnek seçenek).
            as_dataframe: True ise pandas DataFrame, False ise list[dict] döner.

        Dönüş:
            Ayrıştırılmış kayıtlar (DataFrame ya da sözlük listesi). Hata durumunda boş
            sonuç döner ve hata loglanır.
        """
        if raw_content is None:
            self.logger.warning("parse_data: raw_content boş (None), ayrıştırma atlanıyor.")
            return self._wrap_result([], as_dataframe)

        try:
            if custom_parser is not None:
                records = custom_parser(raw_content)
            elif content_type == "json":
                records = self._parse_json(raw_content, json_record_path)
            elif content_type == "html":
                records = self._parse_html(raw_content, row_selector, selector_map)
            else:
                raise ValueError(f"Desteklenmeyen content_type: {content_type}")

            self.logger.info("parse_data: %d kayıt başarıyla ayrıştırıldı.", len(records))
            return self._wrap_result(records, as_dataframe)

        except Exception as exc:
            self.logger.error("parse_data sırasında hata oluştu: %s", exc)
            return self._wrap_result([], as_dataframe)

    @staticmethod
    def _parse_json(
        raw_content: Union[str, Dict[str, Any]],
        json_record_path: Optional[List[str]],
    ) -> List[Dict[str, Any]]:
        data = json.loads(raw_content) if isinstance(raw_content, str) else raw_content

        if json_record_path:
            for key in json_record_path:
                data = data[key]

        if isinstance(data, dict):
            return [data]
        if isinstance(data, list):
            return data
        raise ValueError("JSON içeriği liste veya sözlük formatında değil.")

    @staticmethod
    def _parse_html(
        raw_content: str,
        row_selector: Optional[str],
        selector_map: Optional[Dict[str, str]],
    ) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(raw_content, "lxml")

        # selector_map verilmemişse, henüz sayfaya özel bir eşleme tanımlanmamış demektir;
        # bu noktada boş liste dönerek üst katmana "henüz parse mantığı eklenmedi" sinyali verilir.
        if not selector_map:
            return []

        rows = soup.select(row_selector) if row_selector else [soup]

        records: List[Dict[str, Any]] = []
        for row in rows:
            record: Dict[str, Any] = {}
            for field_name, css_selector in selector_map.items():
                element = row.select_one(css_selector)
                record[field_name] = element.get_text(strip=True) if element else None
            records.append(record)

        return records

    def _wrap_result(
        self, records: List[Dict[str, Any]], as_dataframe: bool
    ) -> Union["pd.DataFrame", List[Dict[str, Any]]]:
        if as_dataframe and pd is not None:
            return pd.DataFrame(records)
        return records

    # ------------------------------------------------------------------ #
    # Yarış programı (TJK veri API'si)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _normalize_date(date: Union[str, dt.date]) -> str:
        """Çeşitli tarih girdilerini TJK veri API'sinin beklediği YYYYMMDD biçimine çevirir."""
        if isinstance(date, dt.date):
            return date.strftime("%Y%m%d")

        date_str = str(date).strip()
        for date_format in _DATE_INPUT_FORMATS:
            try:
                return dt.datetime.strptime(date_str, date_format).strftime("%Y%m%d")
            except ValueError:
                continue

        raise ValueError(
            f"Desteklenmeyen tarih formatı: {date!r}. Beklenen formatlardan biri "
            "kullanılmalı: 'DD/MM/YYYY', 'YYYY-MM-DD', 'DD.MM.YYYY', 'YYYYMMDD' "
            "veya bir datetime.date nesnesi."
        )

    def get_daily_hippodromes(self, date: Union[str, dt.date]) -> List[Dict[str, Any]]:
        """
        Belirtilen tarihte yarış koşulan tüm hipodromların listesini döner.

        Her kayıt; `get_daily_program` çağrısında kullanılacak `KEY` değerini ve
        hipodromun adı (`AD`), yeri (`YER`), yarış günü no'su (`GUN`) gibi alanları
        içerir. O tarihte yarış olmayan hipodromlarda `GUN` değeri `None` olur.

        Parametreler:
            date: 'DD/MM/YYYY', 'YYYY-MM-DD', 'DD.MM.YYYY', 'YYYYMMDD' formatlarından
                biri veya bir `datetime.date` nesnesi.
        """
        date_key = self._normalize_date(date)
        url = f"{DATA_API_BASE_URL}/program/{date_key}/yarislar.json"
        raw = self.fetch_page_content(url, response_type="json")

        if not raw:
            return []
        return raw if isinstance(raw, list) else raw.get("hipodromlar", [])

    def get_daily_program(
        self,
        date: Union[str, dt.date],
        hipodrom_key: str,
        as_dataframe: bool = True,
    ) -> Union["pd.DataFrame", List[Dict[str, Any]]]:
        """
        Belirtilen tarih ve hipodrom için günün tam yarış programını çeker.

        TJK'nın JS render gerektirmeyen, doğrudan `requests` ile okunabilen veri
        API'sini kullanır; bu sayede Selenium'a ihtiyaç duymadan koşu programı,
        her koşudaki atlar, jokeyler, antrenörler ve sahip bilgileri tek seferde alınır.
        Sonuç, her satırı bir at olacak şekilde (koşu bilgisi + at bilgisi birleşik)
        düzleştirilir.

        Parametreler:
            date: 'DD/MM/YYYY', 'YYYY-MM-DD', 'DD.MM.YYYY', 'YYYYMMDD' formatlarından
                biri veya bir `datetime.date` nesnesi.
            hipodrom_key: `get_daily_hippodromes` ile alınan `KEY` değeri
                (örn. "ISTANBUL", "ADANA").
            as_dataframe: True ise pandas DataFrame, False ise list[dict] döner.

        Dönüş:
            Her satırın bir atı temsil ettiği, koşu ve at bilgilerinin birleştirildiği
            kayıtlar. O tarih/hipodrom için veri bulunamazsa boş sonuç döner.
        """
        date_key = self._normalize_date(date)
        url = f"{DATA_API_BASE_URL}/program/{date_key}/full/{hipodrom_key.upper()}.json"
        raw = self.fetch_page_content(url, response_type="json")

        records = (
            self._parse_daily_program(raw, date_key, hipodrom_key.upper()) if raw else []
        )
        return self._wrap_result(records, as_dataframe)

    @staticmethod
    def _parse_daily_program(
        raw: Dict[str, Any], date_key: str, hipodrom_key: str
    ) -> List[Dict[str, Any]]:
        """Hipodrom JSON'unu (hava durumu + koşular + atlar) tek seviyeli at satırlarına düzleştirir."""
        hava = raw.get("hava", {})
        records: List[Dict[str, Any]] = []

        for kosu in raw.get("kosular", []):
            ikramiyeler = kosu.get("ikramiyeler") or []
            for at in kosu.get("atlar", []):
                records.append(
                    {
                        "TARIH": kosu.get("TARIH", date_key),
                        "HIPODROM": hava.get("HIPODROMADI", hipodrom_key),
                        "KOSU_NO": kosu.get("NO"),
                        "SAAT": kosu.get("SAAT"),
                        "MESAFE": kosu.get("MESAFE"),
                        "PIST": kosu.get("PISTADI_TR"),
                        "GRUP": kosu.get("GRUP_TR"),
                        "OZEL_ADI": kosu.get("OZELADI") or None,
                        "IKRAMIYE_1": ikramiyeler[0] if ikramiyeler else None,
                        "AT_NO": at.get("NO"),
                        "AT_ADI": at.get("ADKUCUK") or at.get("AD"),
                        "YAS": at.get("YAS"),
                        "KILO": at.get("KILO"),
                        "JOKEY": at.get("JOKEYADI"),
                        "ANTRENOR": at.get("ANTRENORADI"),
                        "SAHIP": at.get("SAHIPADI"),
                        "BABA": at.get("BABA"),
                        "ANNE": at.get("ANNE"),
                        "AGF_SIRA": at.get("AGFSIRA1"),
                        "AGF_ORAN": at.get("AGF1"),
                    }
                )

        return records

    # ------------------------------------------------------------------ #
    # Yarış programı (gerçek HTML sayfa yapısından)
    # ------------------------------------------------------------------ #
    #
    # www.tjk.org/.../Info/Page/GunlukYarisProgrami sayfası, açılışta iki AJAX
    # çağrısıyla doldurulur:
    #   1) Info/Data/GunlukYarisProgrami  -> o tarihte yarış koşulan hipodromların
    #      sekme (tab) listesini, her birinin data-sehir-id'siyle birlikte HTML
    #      olarak döner.
    #   2) Info/Sehir/GunlukYarisProgrami -> seçilen hipodromun (SehirId) tüm
    #      koşularını, her koşudaki atları ve -tarih geçmişe dönükse- yarış
    #      sonucunu (bitiriş sırasını) tam bir HTML tablo olarak döner.
    #
    # Aşağıdaki iki metot, sitenin tarayıcıda yaptığı bu iki isteği `requests` ile
    # taklit edip yanıtları `BeautifulSoup` ile ayrıştırır; JSON veri servisine
    # (ebayi.tjk.org) hiç ihtiyaç duymaz.

    _RACE_NO_TIME_RE = re.compile(r"(\d+)\.\s*Koşu\s*([\d:.]+)")
    _RACE_PRIZE_RE = re.compile(r"(\d+)\s*kg")
    _RACE_DISTANCE_TRACK_RE = re.compile(r"(\d{3,5})\s+([A-Za-zÇçĞğİıÖöŞşÜü]+)")
    _RACE_BEST_TIME_RE = re.compile(r"E\.İ\.D\.\s*:\s*([\d.]+)")
    _FINISH_POSITION_RE = re.compile(r"\((\d+)\)")

    # Her koşunun at tablosundaki sütun sırası (TJK'nın <thead> sırasıyla birebir).
    _HORSE_TABLE_COLUMNS = (
        "FormaKodu", "SiraId", "AtAdi", "Yas", "Baba", "Kilo", "JokeAdi",
        "SahipAdi", "AntronorAdi", "StartId", "Hc", "Son6Yaris", "KGS", "s20",
        "DERECE", "Gny", "AGFORAN", "idmanpistiFLG",
    )

    def get_daily_hippodromes_html(self, date: Union[str, dt.date]) -> List[Dict[str, Any]]:
        """
        Belirtilen tarihte yarış koşulan hipodromları, sayfanın kendi sekme (tab)
        HTML'inden ayrıştırarak döner (JSON veri servisi kullanılmaz).

        Her kayıt; `get_daily_program_html` çağrısında kullanılacak `SEHIR_ID`,
        hipodromun adı (`AD`) ve varsa o güne ait yarış günü no'sunu (`GUN`) içerir.
        """
        date_key = self._normalize_date(date)
        date_str = dt.datetime.strptime(date_key, "%Y%m%d").strftime("%d/%m/%Y")

        raw_html = self.fetch_page_content(
            url="/TR/yarissever/Info/Data/GunlukYarisProgrami",
            params={"QueryParameter_Tarih": date_str},
            headers={"X-Requested-With": "XMLHttpRequest"},
            response_type="html",
        )
        if not raw_html:
            return []

        soup = BeautifulSoup(raw_html, "lxml")
        hippodromes: List[Dict[str, Any]] = []
        for anchor in soup.select("a[data-sehir-id]"):
            text = anchor.get_text(" ", strip=True)
            gun_match = re.search(r"\((\d+)\.\s*Yarış", text)
            ad = re.sub(r"\(.*\)", "", text).strip()
            hippodromes.append(
                {
                    "SEHIR_ID": anchor["data-sehir-id"],
                    "AD": ad,
                    "GUN": gun_match.group(1) if gun_match else None,
                }
            )

        return hippodromes

    def get_daily_program_html(
        self,
        date: Union[str, dt.date],
        hipodrom_adi: str,
        sehir_id: Optional[str] = None,
        as_dataframe: bool = True,
    ) -> Union["pd.DataFrame", List[Dict[str, Any]]]:
        """
        Belirtilen tarih ve hipodrom için günün tam yarış programını, TJK'nın
        gerçek HTML tablo yapısını (`BeautifulSoup` ile) ayrıştırarak çeker.

        Geçmiş bir tarih verildiğinde, JSON veri servisinde bulunmayan ekstra bir
        alan da gelir: `SONUC` (atın o koşuyu bitirme sırası).

        Parametreler:
            date: 'DD/MM/YYYY', 'YYYY-MM-DD', 'DD.MM.YYYY', 'YYYYMMDD' formatlarından
                biri veya bir `datetime.date` nesnesi.
            hipodrom_adi: Hipodrom adı (örn. "İstanbul", "Adana"). `sehir_id`
                verilmemişse, bu adı kullanarak `get_daily_hippodromes_html` ile
                doğru `SehirId` otomatik bulunur.
            sehir_id: Hipodromun TJK içindeki `SehirId` değeri biliniyorsa, ekstra
                bir istek atmamak için doğrudan verilebilir (örn. İstanbul için "3").
            as_dataframe: True ise pandas DataFrame, False ise list[dict] döner.

        Dönüş:
            Her satırın bir atı temsil ettiği, koşu ve at bilgilerinin birleştirildiği
            kayıtlar. O tarih/hipodrom için veri bulunamazsa boş sonuç döner.
        """
        date_key = self._normalize_date(date)
        date_str = dt.datetime.strptime(date_key, "%Y%m%d").strftime("%d/%m/%Y")

        if sehir_id is None:
            hippodromes = self.get_daily_hippodromes_html(date)
            match = next(
                (h for h in hippodromes if h["AD"].upper() == hipodrom_adi.upper()), None
            )
            if match is None:
                self.logger.warning(
                    "get_daily_program_html: '%s' tarihinde '%s' adında hipodrom bulunamadı.",
                    date_str, hipodrom_adi,
                )
                return self._wrap_result([], as_dataframe)
            sehir_id = match["SEHIR_ID"]

        raw_html = self.fetch_page_content(
            url="/TR/yarissever/Info/Sehir/GunlukYarisProgrami",
            params={
                "SehirId": sehir_id,
                "QueryParameter_Tarih": date_str,
                "SehirAdi": hipodrom_adi,
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
            response_type="html",
        )

        records = self._parse_html_program(raw_html, date_str, hipodrom_adi) if raw_html else []
        return self._wrap_result(records, as_dataframe)

    def _parse_html_program(
        self, raw_html: str, date_str: str, hipodrom_adi: str
    ) -> List[Dict[str, Any]]:
        """Sehir/GunlukYarisProgrami HTML fragmanını at başına bir satır olacak şekilde düzleştirir."""
        soup = BeautifulSoup(raw_html, "lxml")
        records: List[Dict[str, Any]] = []

        for race in soup.select("div.races-panes > div[id]"):
            race_no, saat = self._parse_race_header(race)
            grup, mesafe, pist, en_iyi_derece = self._parse_race_config(race)
            ozel_adi_el = race.select_one("span.ozelKosuAdi")
            ozel_adi = ozel_adi_el.get_text(strip=True) if ozel_adi_el else None
            ikramiye_1 = self._parse_first_prize(race)

            for tr in race.select("table.tablesorter tbody tr"):
                horse = self._parse_horse_row(tr)
                if horse is None:
                    continue
                horse.update(
                    {
                        "TARIH": date_str,
                        "HIPODROM": hipodrom_adi,
                        "KOSU_NO": race_no,
                        "SAAT": saat,
                        "MESAFE": mesafe,
                        "PIST": pist,
                        "GRUP": grup,
                        "OZEL_ADI": ozel_adi,
                        "IKRAMIYE_1": ikramiye_1,
                        "EN_IYI_DERECE_PIST": en_iyi_derece,
                    }
                )
                records.append(horse)

        self.logger.info("_parse_html_program: %d at satırı ayrıştırıldı.", len(records))
        return records

    @classmethod
    def _parse_race_header(cls, race: Any) -> tuple:
        header = race.select_one("h3.race-no")
        if header is None:
            return None, None
        match = cls._RACE_NO_TIME_RE.search(header.get_text(" ", strip=True))
        return (match.group(1), match.group(2)) if match else (None, None)

    @classmethod
    def _parse_race_config(cls, race: Any) -> tuple:
        config = race.select_one("h3.race-config")
        if config is None:
            return None, None, None, None

        text = re.sub(r"\s+", " ", config.get_text(" ", strip=True)).strip()
        parts = [p.strip() for p in text.split(",")]
        grup = parts[1] if len(parts) > 1 else None

        distance_match = cls._RACE_DISTANCE_TRACK_RE.search(text)
        mesafe, pist = distance_match.groups() if distance_match else (None, None)

        best_time_match = cls._RACE_BEST_TIME_RE.search(text)
        en_iyi_derece = best_time_match.group(1) if best_time_match else None

        return grup, mesafe, pist, en_iyi_derece

    @staticmethod
    def _parse_first_prize(race: Any) -> Optional[str]:
        dd = race.select_one("div.race-share dl dd")
        return dd.get_text(strip=True).split()[0] if dd else None

    @classmethod
    def _parse_horse_row(cls, tr: Any) -> Optional[Dict[str, Any]]:
        tds = tr.find_all("td", recursive=False)
        if len(tds) != len(cls._HORSE_TABLE_COLUMNS):
            return None
        cell = dict(zip(cls._HORSE_TABLE_COLUMNS, tds))

        at_anchor = cell["AtAdi"].select_one("a")
        at_adi = (
            at_anchor.find(string=True, recursive=False).strip()
            if at_anchor and at_anchor.find(string=True, recursive=False)
            else cell["AtAdi"].get_text(strip=True)
        )
        finish_span = cell["AtAdi"].select_one("span[title]")
        finish_match = cls._FINISH_POSITION_RE.search(finish_span.get_text()) if finish_span else None

        jokey_a = cell["JokeAdi"].select_one("a")
        sahip_a = cell["SahipAdi"].select_one("a")
        antrenor_a = cell["AntronorAdi"].select_one("a")
        baba_anne_links = cell["Baba"].select("a")

        return {
            "AT_NO": cell["SiraId"].get_text(strip=True),
            "AT_ADI": at_adi,
            "SONUC": finish_match.group(1) if finish_match else None,
            "YAS": cell["Yas"].get_text(strip=True),
            "BABA": baba_anne_links[0].get_text(strip=True) if baba_anne_links else None,
            "ANNE": baba_anne_links[1].get_text(strip=True) if len(baba_anne_links) > 1 else None,
            "KILO": cell["Kilo"].get_text(strip=True).split("+")[0].strip(),
            "JOKEY": jokey_a.get("title", jokey_a.get_text(strip=True)) if jokey_a else None,
            "SAHIP": sahip_a.get("title", sahip_a.get_text(strip=True)) if sahip_a else None,
            "ANTRENOR": antrenor_a.get("title", antrenor_a.get_text(strip=True)) if antrenor_a else None,
            "START_NO": cell["StartId"].get_text(strip=True),
            "HP": cell["Hc"].get_text(strip=True),
            "AGF": cell["AGFORAN"].get_text(strip=True),
        }

    # ------------------------------------------------------------------ #
    # Kaynak temizliği
    # ------------------------------------------------------------------ #

    def close(self) -> None:
        """Açık kaynakları (HTTP session, Selenium driver) güvenli bir şekilde kapatır."""
        self.session.close()
        if self._driver is not None:
            self._driver.quit()
            self._driver = None
        self.logger.info("TJKScraper kaynakları kapatıldı.")

    def __enter__(self) -> "TJKScraper":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
