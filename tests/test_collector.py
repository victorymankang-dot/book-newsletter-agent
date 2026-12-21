"""1단계 신간 도서 수집 모듈 단위 테스트."""

from __future__ import annotations

from datetime import date

import httpx

from book_newsletter.config import Settings
from book_newsletter.models import BookItem
from book_newsletter.pipeline.collector import (
    BookCollector,
    deduplicate_books,
    format_collection_report,
)
from book_newsletter.pipeline.sources.aladin import AladinSource
from book_newsletter.pipeline.sources.aladin_rss import AladinRssSource
from book_newsletter.pipeline.sources.google_books import GoogleBooksSource
from book_newsletter.pipeline.sources.naver import NaverBookSource
from book_newsletter.pipeline.sources.rss import RSS_FEED_PRESETS, GlobalBookRssSource
from book_newsletter.pipeline.sources.yes24 import Yes24Source

TODAY = date(2026, 12, 21)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_aladin_source_parsing_and_date_filter() -> None:
    # 키 미설정 시 skipped 반환
    skipped = AladinSource(Settings(aladin_ttb_key="your_aladin_ttb_key_here")).fetch(
        categories=("경제",),
        lookback_days=7,
        today=TODAY,
    )
    assert skipped.status == "skipped"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.aladin.co.kr"
        assert request.url.params["QueryType"] == "ItemNewAll"
        return httpx.Response(
            200,
            json={
                "item": [
                    {
                        "title": "AI와 <b>거시경제</b> 전망",
                        "author": "홍길동 (지은이)",
                        "publisher": "경제출판사",
                        "pubDate": "2026-12-18",
                        "priceStandard": 22000,
                        "description": "생성형 AI 확산이 거시경제와 고용 구조에 미치는 영향을 분석한 신간입니다.",
                        "link": "https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=1",
                        "isbn13": "9791111111111",
                    },
                    {
                        "title": "오래된 경제서",
                        "author": "김과거",
                        "publisher": "옛날출판사",
                        "pubDate": "2026-11-30",
                        "priceStandard": 18000,
                        "description": "7일 이전 도서는 제외되어야 합니다.",
                        "link": "https://www.aladin.co.kr/shop/wproduct.aspx?ItemId=2",
                        "isbn13": "9791111111112",
                    },
                ]
            },
        )

    client = _mock_client(handler)
    source = AladinSource(Settings(aladin_ttb_key="real-test-key"), client=client)
    result = source.fetch(categories=("경제",), lookback_days=7, today=TODAY)

    assert result.status == "ok"
    assert result.raw_count == 2
    assert len(result.items) == 1
    book = result.items[0]
    assert book.title == "AI와 거시경제 전망"
    assert book.isbn == "9791111111111"
    assert book.price == 22000
    assert book.published_date == "2026-12-18"
    assert book.category == "경제"
    assert book.sources == ["aladin"]


def test_naver_source_parsing_and_date_filter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Naver-Client-Id"] == "cid"
        assert request.headers["X-Naver-Client-Secret"] == "csec"
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "title": "<b>실전 철학</b> 노트",
                        "author": "김철학^이윤리",
                        "publisher": "사상사",
                        "pubdate": "20261216",
                        "discount": "19800",
                        "description": "일상 속 <b>윤리적 딜레마</b>를 철학적 사고실험으로 풀어냅니다.",
                        "link": "https://search.shopping.naver.com/book/catalog/100",
                        "isbn": "9791122222222",
                    },
                    {
                        "title": "오래된 철학책",
                        "author": "박옛날",
                        "publisher": "사상사",
                        "pubdate": "20261201",
                        "discount": "15000",
                        "description": "기간 외 도서",
                        "link": "https://search.shopping.naver.com/book/catalog/101",
                        "isbn": "9791122222223",
                    },
                ]
            },
        )

    client = _mock_client(handler)
    settings = Settings(naver_client_id="cid", naver_client_secret="csec")
    result = NaverBookSource(settings, client=client).fetch(
        categories=("철학",),
        lookback_days=7,
        today=TODAY,
    )

    assert result.status == "ok"
    assert result.raw_count == 2
    assert len(result.items) == 1
    book = result.items[0]
    assert book.title == "실전 철학 노트"
    assert book.author == "김철학, 이윤리"
    assert book.published_date == "2026-12-16"
    assert book.price == 19800
    assert "<b>" not in book.description


def test_yes24_robots_txt_and_html_parsing() -> None:
    robots_txt = """User-agent: *
Disallow: /campaign/
"""
    list_html = """
    <html><body>
      <div class="itemUnit">
        <a class="gd_name" href="/product/goods/203929000">최태원의 질문</a>
        <span class="authPub info_auth">최태원 저</span>
        <span class="authPub info_pub">위즈덤하우스</span>
        <strong class="txt_num"><em class="yes_b">20,700</em></strong>
      </div>
      <div class="itemUnit">
        <a class="gd_name" href="/campaign/01_Book/yesFunding/12345">차단될 펀딩</a>
      </div>
    </body></html>
    """
    detail_html = """
    <html>
      <head><meta property="og:description" content="짧은 메타 설명"/></head>
      <body>
        <h2 class="gd_name">최태원의 질문</h2>
        <span class="gd_auth">최태원 저</span>
        <span class="gd_pub">위즈덤하우스</span>
        <span class="gd_date">2026년 12월 16일</span>
        <span class="nor_price"><em class="yes_m">23,000</em>원</span>
        <div id="infoset_goodsCate">국내도서 &gt; 경제 경영 &gt; 경제</div>
        <div id="infoset_specific">
          <table><tr><th>ISBN13</th><td>9791175911871</td></tr></table>
        </div>
        <div id="infoset_introduce">
          <textarea class="txtContentText">
            &lt;b&gt;한국 경제&lt;/b&gt; 최전선에서 던지는 35개의 질문과 해법.&lt;br/&gt;
            산업 전환과 AI 시대의 성장 전략, 글로벌 공급망 재편에 대한 현실적인 제언을 담은 책입니다.
          </textarea>
        </div>
      </body>
    </html>
    """
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=robots_txt)
        if request.url.path == "/Product/Category/NewProduct":
            return httpx.Response(200, text=list_html)
        if request.url.path == "/product/goods/203929000":
            return httpx.Response(200, text=detail_html)
        raise AssertionError(f"Unexpected request path: {request.url.path}")

    client = _mock_client(handler)
    source = Yes24Source(
        Settings(),
        client=client,
        max_detail_per_category=5,
        request_delay_sec=0.0,
    )
    result = source.fetch(categories=("경제",), lookback_days=7, today=TODAY)

    assert result.status == "ok"
    assert "/campaign/01_Book/yesFunding/12345" not in requested_paths
    assert len(result.items) == 1
    book = result.items[0]
    assert book.isbn == "9791175911871"
    assert book.category == "경제"
    assert book.published_date == "2026-12-16"
    assert book.price == 23000
    assert "35개의 질문과 해법" in book.description
    assert "<b>" not in book.description


def test_deduplicate_books_isbn_and_title_merge() -> None:
    books = [
        BookItem(
            isbn="979-11-3333-333-3",
            title="AI 시대의 자본론",
            author="박경제",
            publisher="미래북스",
            category="경제",
            published_date="2026-12-19",
            description="짧은 소개",
            price=None,
            url="https://aladin.example/1",
            source="aladin",
        ),
        BookItem(
            isbn="9791133333333",
            title="AI 시대의 자본론",
            author="박경제",
            publisher="미래북스",
            category="경제",
            published_date="2026-12-19",
            description="AI가 노동과 자본 시장의 균형을 어떻게 재편하는지 실증 데이터와 사례로 분석한 훨씬 상세한 책 소개입니다.",
            price=25000,
            url="https://yes24.example/1",
            source="yes24",
        ),
        BookItem(
            isbn="",
            title="[예약판매] AI 시대의 자본론!",
            author="박경제",
            publisher="미래북스",
            category="경제",
            published_date="2026-12-19",
            description="중간 길이 소개",
            price=25000,
            url="https://naver.example/1",
            source="naver",
        ),
    ]

    merged, stats = deduplicate_books(books)
    assert len(merged) == 1
    assert stats.total_before == 3
    assert stats.total_after == 1
    assert stats.merged_by_isbn == 1
    assert stats.merged_by_title == 1

    item = merged[0]
    assert item.isbn == "9791133333333"
    assert item.price == 25000
    assert "훨씬 상세한 책 소개" in item.description
    assert item.sources == ["aladin", "yes24", "naver"]


def test_common_dict_schema_and_console_report() -> None:
    collector = BookCollector(Settings(aladin_ttb_key="", naver_client_id="", naver_client_secret=""))
    report = collector.collect_with_report(
        categories=("경제",),
        lookback_days=7,
        enabled_sources=("aladin", "naver"),
        today=TODAY,
    )
    rendered = format_collection_report(report)

    assert "aladin" in rendered
    assert "naver" in rendered
    assert "skipped" in rendered

    sample_item = BookItem(
        isbn="9791100000001",
        title="테스트 도서",
        author="저자",
        publisher="출판사",
        category="IT",
        published_date="2026-12-20",
        description="충분히 긴 책 소개 텍스트를 넣어 검증합니다.",
        price=20000,
        url="https://example.com/book/1",
        source="yes24",
    )
    common = sample_item.to_dict()
    for required_key in (
        "title",
        "author",
        "publisher",
        "published_date",
        "price",
        "description",
        "url",
        "isbn",
        "category",
        "source",
        "sources",
    ):
        assert required_key in common


def test_google_books_source_keyless_and_with_key() -> None:
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "volumeInfo": {
                            "title": "Agentic Economy",
                            "subtitle": "How AI Reshapes Markets",
                            "authors": ["Jane Doe", "John Smith"],
                            "publisher": "Global Press",
                            "publishedDate": "2026-12-18",
                            "description": "A concise look at <b>autonomous agents</b> reshaping global economics and productivity.",
                            "infoLink": "https://books.google.com/books?id=abc",
                            "industryIdentifiers": [
                                {"type": "ISBN_10", "identifier": "1234567890"},
                                {"type": "ISBN_13", "identifier": "9781234567897"},
                            ],
                        },
                        "saleInfo": {"listPrice": {"amount": 24.99}},
                    },
                    {
                        "volumeInfo": {
                            "title": "Recent Month Edition",
                            "authors": ["Alex Writer"],
                            "publisher": "Monthly House",
                            "publishedDate": "2026-12",
                            "description": "Published this month.",
                            "infoLink": "https://books.google.com/books?id=def",
                        },
                    },
                    {
                        "volumeInfo": {
                            "title": "Old Book",
                            "publishedDate": "2024",
                            "description": "Should be filtered out.",
                        },
                    },
                ]
            },
        )

    keyless = GoogleBooksSource(
        Settings(google_books_api_key="your_google_books_api_key_here"),
        client=_mock_client(handler),
    )
    res_keyless = keyless.fetch(categories=("경제",), lookback_days=7, today=TODAY)
    assert res_keyless.status == "ok"
    assert "key" not in seen_params[0]
    assert seen_params[0]["orderBy"] == "newest"
    assert res_keyless.raw_count == 3
    assert len(res_keyless.items) == 2
    first = res_keyless.items[0]
    assert first.title == "Agentic Economy: How AI Reshapes Markets"
    assert first.isbn == "9781234567897"
    assert first.author == "Jane Doe, John Smith"
    assert first.price == 24
    assert "<b>" not in first.description

    keyed = GoogleBooksSource(
        Settings(google_books_api_key="real-gb-key"),
        client=_mock_client(handler),
    )
    res_keyed = keyed.fetch(categories=("경제",), lookback_days=7, today=TODAY)
    assert res_keyed.status == "ok"
    assert seen_params[1]["key"] == "real-gb-key"


def test_google_books_source_handles_429_gracefully() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"error": {"code": 429, "message": "Quota exceeded"}})

    source = GoogleBooksSource(Settings(google_books_api_key=""), client=_mock_client(handler))
    result = source.fetch(categories=("인문", "철학", "경제"), lookback_days=7, today=TODAY)

    assert calls == 1
    assert result.status == "error"
    assert "429" in result.reason
    assert result.items == []


def test_global_rss_source_parsing_and_date_filter() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"
      xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel>
        <title>Sample Books RSS</title>
        <item>
          <title>Book Review: ‘Capital and AI,’ by Elena Vance</title>
          <link>https://example.com/nyt/1</link>
          <pubDate>Sun, 20 Dec 2026 10:00:00 +0000</pubDate>
          <dc:creator>Staff Critic</dc:creator>
          <category>Books</category>
          <description>&lt;p&gt;A sharp analysis of AI investment cycles, macro economics, and global markets.&lt;/p&gt;</description>
        </item>
        <item>
          <title>The Best Stoic Philosophy Guides of 2026</title>
          <link>https://example.com/fb/2</link>
          <pubDate>Sat, 19 Dec 2026 12:00:00 +0000</pubDate>
          <dc:creator>Five Books Editor</dc:creator>
          <description>Short</description>
          <content:encoded>&lt;p&gt;Philosophers explain why Stoic ethics and moral resilience remain urgent for modern readers.&lt;/p&gt;</content:encoded>
        </item>
        <item>
          <title>Deals of the Day for December 20, 2026</title>
          <link>https://example.com/noise</link>
          <pubDate>Sun, 20 Dec 2026 11:00:00 +0000</pubDate>
          <description>Discount promo</description>
        </item>
        <item>
          <title>Old Review</title>
          <link>https://example.com/old</link>
          <pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>
          <description>Too old to include.</description>
        </item>
      </channel>
    </rss>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss_xml)

    source = GlobalBookRssSource(
        Settings(),
        RSS_FEED_PRESETS["nyt_books_rss"],
        client=_mock_client(handler),
    )
    result = source.fetch(
        categories=("인문", "철학", "경영", "경제", "IT", "금융투자"),
        lookback_days=7,
        today=TODAY,
    )

    assert result.status == "ok"
    assert result.raw_count == 4
    assert len(result.items) == 2

    first, second = result.items
    assert first.author == "Elena Vance"
    assert first.category == "IT"
    assert first.published_date == "2026-12-20"
    assert first.publisher == "The New York Times Book Review"
    assert "<p>" not in first.description

    assert second.category == "철학"
    assert second.author == "Five Books Editor"
    assert "Stoic ethics" in second.description


def test_aladin_rss_source_parsing_and_date_filter() -> None:
    aladin_xml = """<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0">
      <channel>
        <title>알라딘 신간</title>
        <item>
          <category>국내도서&gt;컴퓨터/모바일&gt;인공지능</category>
          <title>인공지능 시대, 학교의 지평/김연 지음/동국대학교출판부</title>
          <link>http://www.aladin.co.kr/rsscenter/go.aspx?itemId=123</link>
          <pubDate>Fri, 18 Dec 2026 16:34:00 +0900</pubDate>
          <guid>http://www.aladin.co.kr/shop/wproduct.aspx?itemID=123</guid>
          <description><![CDATA[
            <table><tr><td>
              <h2><a href="http://www.aladin.co.kr/x">인공지능 시대, 학교의 지평</a></h2>
              김연 지음 / 동국대학교출판부 / ISBN:<span class='isbn13'>9788978017664</span><br/>
              정가: <span style='color:#FF0202'>18,000</span>원 / 판매가: <span>17,100</span>원<br/>
              <img src="http://www.aladin.co.kr/img/book/intro_t.gif" border="0" /><br/>
              인공지능이 인간의 지적 활동까지 대신하는 시대, 학교는 무엇을 가르쳐야 하는가? 네 가지 좌표로 미래를 탐색한다.
              <br/><img src="http://www.aladin.co.kr/img/book/content_t.gif" border="0" /><br/>
              <p>1부 목차 노이즈는 제외되어야 합니다.</p>
              <img src="http://www.aladin.co.kr/img/book/subject_t.gif" border="0" />
              <a href="#">국내도서</a>
            </td></tr></table>
          ]]></description>
        </item>
        <item>
          <category>국내도서&gt;인문학</category>
          <title>오래된 책/홍길동/옛출판</title>
          <pubDate>Mon, 01 Dec 2026 10:00:00 +0900</pubDate>
          <description>기간 외 도서</description>
        </item>
      </channel>
    </rss>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=aladin_xml)

    source = AladinRssSource(Settings(), client=_mock_client(handler))
    result = source.fetch(categories=("IT",), lookback_days=7, today=TODAY)

    assert result.status == "ok"
    assert result.raw_count == 2
    assert len(result.items) == 1
    book = result.items[0]
    assert book.title == "인공지능 시대, 학교의 지평"
    assert book.author == "김연 지음"
    assert book.publisher == "동국대학교출판부"
    assert book.isbn == "9788978017664"
    assert book.price == 18000
    assert book.published_date == "2026-12-18"
    assert book.url.startswith("https://www.aladin.co.kr/shop/wproduct.aspx")
    assert "네 가지 좌표로 미래를 탐색한다" in book.description
    assert "목차 노이즈" not in book.description
    assert book.tags == ["국내도서", "컴퓨터/모바일", "인공지능"]


def test_bookriot_rss_uses_content_and_preserves_tags() -> None:
    long_content = " ".join(["Readers explore notable book releases and commentary."] * 40)
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"
      xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel>
        <title>Book Riot</title>
        <item>
          <title>Book Riot’s Deals of the Day for December 20, 2026</title>
          <link>https://bookriot.com/deals-20261220/</link>
          <pubDate>Sun, 20 Dec 2026 11:00:00 +0000</pubDate>
          <dc:creator>Deals</dc:creator>
          <category>Book Deals</category>
          <category>book deals</category>
          <category>Lists</category>
          <description>Short 100-char teaser description.</description>
          <content:encoded><![CDATA[<p>{long_content}</p>]]></content:encoded>
        </item>
      </channel>
    </rss>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss_xml)

    source = GlobalBookRssSource(
        Settings(),
        RSS_FEED_PRESETS["bookriot_rss"],
        client=_mock_client(handler),
    )
    result = source.fetch(
        categories=("인문", "철학", "경영", "경제", "IT", "금융투자"),
        lookback_days=7,
        today=TODAY,
    )

    assert result.status == "ok"
    assert len(result.items) == 1
    book = result.items[0]
    assert book.tags == ["Book Deals", "Lists"]
    assert len(book.description) > 500
    assert len(book.description) <= 1203
    assert book.description.endswith("...")
    assert book.to_dict()["tags"] == ["Book Deals", "Lists"]


