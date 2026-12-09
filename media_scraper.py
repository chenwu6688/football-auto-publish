#!/usr/bin/env python3
"""体育媒体数据采集 — 纯 HTTP 方案（直播吧 + 懂球帝）

使用 requests + BeautifulSoup 采集体育媒体数据。
- 主源：直播吧 (zhibo8.cc) — 赛程+战报全文，可访问 ✅
- 备源：懂球帝 (dongqiudi.com) — 文章详情页
- 降级：football-data.org

数据由专业记者核实，改写时确保事实准确。

用法:
    from media_scraper import SportsScraper
    scraper = SportsScraper()
    matches = scraper.scrape_today_matches("2026-06-30")
    report = scraper.scrape_match_report("https://...matchXXX.htm")
    news = scraper.scrape_hot_news()

输出格式:
    match = {
        "source": "zhibo8",
        "match_url": "https://...",
        "home_team": "巴西", "away_team": "日本",
        "home_score": 2, "away_score": 1,
        "status": "FT",  # FT/LIVE/PRE
        "league": "FIFA World Cup",
        "match_date": "2026-06-30",
    }

    report = {
        "source": "zhibo8",
        "match_url": "https://...",
        "article_title": "巴西2-1绝杀日本",
        "article_text": "完整战报正文（记者已核实）",
        "home_team": "巴西", "away_team": "日本",
        "home_score": 2, "away_score": 1,
        "goals": [{"minute": 95, "scorer": "马丁内利", "scorer_team": "home"}],
        "data_confidence": "high",
    }
"""

import re, json, time, random, sys
from datetime import datetime, timedelta
from typing import Optional
import requests
from bs4 import BeautifulSoup

import scraper_diagnostics as diag
import team_names  # 队名清洗（剥赛果动词）：与 orchestrator 校验层共用一份词表


class ScraperBlockedError(Exception):
    """Raised when the source blocks our requests."""
    pass


class ScraperChallengeError(ScraperBlockedError):
    """Raised when the response is an anti-bot challenge page, not real content.

    单独开一类（继承 ScraperBlockedError 以兼容既有 except 分支）是因为处置不同：
    被拦是「换 IP / 降频」，挑战页是「这套请求特征已被识别，得换通道」（如
    `_http_get_plain` 那条最小头通道就是为 EdgeOne 567 单开的）。

    2026-10-26 教训：567 挑战页不在 403/429/404 分支里 → 循环走完 `return ""`，
    备源静默归零。这类「看起来没数据、其实是被拦」最难查，必须能抛出来。
    """
    pass


class ScraperParseError(Exception):
    """Raised when response HTML can't be parsed."""
    pass


class SportsScraper:
    """体育媒体数据采集器（直播吧 + 懂球帝）

    爬取策略：
    1. 直播吧 — 赛程页取比赛列表，战报页取全文（优先）
    2. 懂球帝 — 直接访问文章详情页（备源）
    3. 都不可用 → ScraperBlockedError → 调用方降级
    """

    # ==================== 直播吧 ====================
    ZHIBO8_BASE = "https://www.zhibo8.cc"
    ZHIBO8_NEWS = "https://news.zhibo8.com"

    # 赛程页选择器 (支持降级链，选第一个有效的)
    ZHIBO8_SCHEDULE_SELS = [".schedule", ".match-list", "#schedule",
                             "[class*='schedule']", "[id*='schedule']"]
    ZHIBO8_FOOTBALL_ITEM_SELS = ["li[data-type='football']",
                                   "li[class*='football']",
                                   "[class*='match-item']",
                                   "[class*='game-item']"]
    ZHIBO8_TEAMS_SELS = ["._teams", "[class*='teams']", "[class*='team-name']",
                          "[class*='team_name']"]
    ZHIBO8_LEAGUE_SELS = ["._league", "[class*='league']", "[class*='league-name']"]
    ZHIBO8_CONTENT_SELS = [".content", ".article-content", ".detail",
                            ".news-content", "#content", "article"]
    ZHIBO8_NEWS_LINK_SELS = [r"zuqiu/\d{4}-\d{2}-\d{2}/\w+native\.htm",
                               r"zuqiu/\d{4}-\d{2}-\d{2}/\w+\.htm",
                               r"news.*match"]

    # ==================== 懂球帝 ====================
    DQ_BASE = "https://www.dongqiudi.com"
    DQ_ARTICLE_SELS = [".detail", ".article-content", ".content",
                        ".news-content", "article", ".rich-content"]

    # ==================== 反爬配置 ====================
    REQUEST_DELAY = 1.0
    MAX_RETRIES = 3
    TIMEOUT = 15
    BACKOFF_BASE = 2

    USER_AGENTS = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
    ]

    _consecutive_blocks = 0
    _last_request_time = 0
    BLOCK_THRESHOLD = 3

    # 联赛名映射：中文→系统标准名
    LEAGUE_MAP = {
        "英超": "Premier League", "西甲": "Primera Division",
        "意甲": "Serie A", "德甲": "Bundesliga", "法甲": "Ligue 1",
        "欧冠": "UEFA Champions League", "世界杯": "FIFA World Cup",
        "中超": "Chinese Super League", "足协杯": "FA Cup",
        "英联杯": "EFL Cup", "欧联": "UEFA Europa League",
        "欧协联": "UEFA Conference League",
    }

    def __init__(self):
        self.session = requests.Session()
        self._rotate_ua()

    # ------------------------------------------------------------------
    #  Selector 降级工具 — 当网站HTML改版时自动尝试备用选择器
    # ------------------------------------------------------------------

    @staticmethod
    def _select_one_fallback(soup, selectors, default=None):
        """遍历选择器列表，返回第一个匹配的元素。

        当网站改版、CSS类名变化时，降级链可自动适配。
        """
        if not selectors:
            return default
        if isinstance(selectors, str):
            return soup.select_one(selectors) or default
        for sel in selectors:
            el = soup.select_one(sel)
            if el is not None:
                return el
        return default

    @staticmethod
    def _find_all_fallback(soup, selectors, default=None):
        """遍历选择器列表，返回第一个非空的结果集。"""
        if not selectors:
            return default or []
        if isinstance(selectors, str):
            return soup.select(selectors) or default or []
        for sel in selectors:
            results = soup.select(sel)
            if results:
                return results
        return default or []

    @staticmethod
    def _find_all_fallback_regex(soup, patterns, attr="href"):
        """遍历所有正则模式，合并去重返回全部匹配元素。

        注意：与 _select_one_fallback / _find_all_fallback 不同，
        此方法会尝试所有模式并合并结果（而非第一个有结果就返回），
        因为不同模式匹配不同类型的链接，需要全部收集。
        """
        if isinstance(patterns, str):
            patterns = [patterns]
        seen = set()
        all_results = []
        for pat in patterns:
            results = soup.find_all("a", href=re.compile(pat, re.I))
            for r in results:
                key = r.get("href", "")
                if key and key not in seen:
                    seen.add(key)
                    all_results.append(r)
        return all_results

    def _auto_detect_selectors(self, soup):
        """当所有降级链失效时，尝试自动发现新的选择器。

        通过寻找"中文队名+数字比分"文本模式来推断容器。
        适用于网站完全重构后，CSS类名全部变更的场景。

        返回 dict: {"schedule_sel": str, "football_sel": str,
                     "teams_sel": str, "league_sel": str}
                元素为空表示未找到
        """
        result = {"schedule_sel": "", "football_sel": "",
                  "teams_sel": "", "league_sel": ""}

        # 尝试找到包含比分模式(中文+数字+横线+数字)的容器
        score_pattern = re.compile(r"([一-鿿]{2,6})\s*\d+\s*[-–:]\s*\d+\s*([一-鿿]{2,6})")
        candidates = []

        for el in soup.find_all(["li", "div", "tr"]):
            text = el.get_text(strip=True)
            if score_pattern.search(text):
                # 检查是否包含链接
                if el.find("a", href=re.compile(r"match", re.I)):
                    candidates.append(el)
                    if len(candidates) >= 3:
                        break

        if candidates:
            # 用第一个候选元素推断选择器
            first = candidates[0]
            # 找共同父容器
            parent = first.parent
            if parent and parent.name in ("div", "ul", "tbody"):
                class_names = " ".join(parent.get("class", []))
                if class_names:
                    result["schedule_sel"] = f"{parent.name}.{class_names.replace(' ', '.')}"

            # 推断足球条目选择器
            tag = first.name
            cls = " ".join(first.get("class", []))
            if cls:
                result["football_sel"] = f"{tag}.{cls.replace(' ', '.')}"

            # 推断队名选择器: 找比分前后的中文元素
            teams_el = first.find("span", string=re.compile(r"[一-鿿]{2,6}"))
            if teams_el:
                cls = " ".join(teams_el.get("class", []))
                if cls:
                    result["teams_sel"] = f"span.{cls.replace(' ', '.')}"

        return result

    # ------------------------------------------------------------------
    #  公开接口
    # ------------------------------------------------------------------

    def scrape_today_matches(self, date_str: str = None) -> list[dict]:
        """获取今日比赛列表（从直播吧首页解析）。

        返回比赛 dict 列表，含双方队名、比分（如有）、联赛名、战报链接。
        当天无比赛或无法获取时返回 []。
        """
        if date_str is None:
            date_str = datetime.now().strftime("%Y-%m-%d")

        try:
            html = self._http_get(f"{self.ZHIBO8_BASE}/")
            matches = self._parse_zhibo8_homepage(html, date_str)
            if matches:
                self._consecutive_blocks = 0
                return matches
        except ScraperBlockedError as e:
            self._consecutive_blocks += 1
            self._note_exc("zhibo8", f"{self.ZHIBO8_BASE}/", e)
            if self._consecutive_blocks >= self.BLOCK_THRESHOLD:
                raise
        except Exception as e:
            self._note_exc("zhibo8", f"{self.ZHIBO8_BASE}/", e)
            print(f"   ⚠️ 直播吧首页解析异常: {e}")

        # 降级：从比赛战报页反推（尝试搜索当天文章）
        return self._scrape_matches_from_reports(date_str)

    def scrape_match_report(self, match_url: str) -> Optional[dict]:
        """获取比赛战报全文。

        Args:
            match_url: 比赛页面完整 URL，如 https://news.zhibo8.com/.../matchXXXX.htm

        Returns:
            战报 dict，含标题、正文、比分、进球。无可返回 None。
        """
        if not match_url:
            return None

        try:
            html = self._http_get(match_url, referer=self.ZHIBO8_BASE)
            return self._parse_zhibo8_report(html, match_url)
        except ScraperBlockedError:
            raise
        except Exception as e:
            self._note_exc("zhibo8", match_url, e)
            print(f"   ⚠️ 战报解析异常 ({match_url[:60]}): {e}")
            return None

    def scrape_hot_news(self, page: int = 1) -> list[dict]:
        """获取热门体育新闻（从直播吧首页）。

        返回新闻列表，含标题、摘要、URL。
        """
        try:
            html = self._http_get(f"{self.ZHIBO8_BASE}/")
            return self._parse_zhibo8_news(html)
        except Exception as e:
            self._note_exc("zhibo8", f"{self.ZHIBO8_BASE}/", e)
            print(f"   ⚠️ 新闻解析异常: {e}")
            return []

    def scrape_dongqiudi_headlines(self, max_articles: int = 20) -> list[dict]:
        """从懂球帝首页获取文章列表（备源）。

        懂球帝结构稳定，文章链接形如 /articles/6016509.html。
        返回文章标题和URL，正文通过 scrape_dongqiudi_article 懒加载。
        """
        try:
            # 懂球帝被 EdgeOne 前置，必须走最小头通道（详见 _http_get_plain 注释）
            html = self._http_get_plain(f"{self.DQ_BASE}/", referer=self.DQ_BASE)
            soup = BeautifulSoup(html, "html.parser")
            articles = []
            seen_urls = set()

            for a in soup.find_all("a", href=re.compile(r"/articles/\d+\.html", re.I)):
                href = a.get("href", "")
                text = a.get_text(strip=True)

                if not href or not text or len(text) < 20:
                    continue
                if href in seen_urls:
                    continue
                seen_urls.add(href)

                # 拼完整 URL
                if href.startswith("//"):
                    href = "https:" + href
                elif href.startswith("/"):
                    href = self.DQ_BASE + href
                elif not href.startswith("http"):
                    href = self.DQ_BASE + "/" + href.lstrip("/")

                # 清理标题：去掉前导分类和后缀时间/评论数
                # 懂球帝格式: "足球纽约市长：xxx五洲世界杯07-09 11:15" 或 "01Tyc：xxx22 评论"
                clean_title = re.sub(
                    r'^(?:\d{2})?(?:足球|篮球|电竞|综合|英超|西甲|意甲|德甲|法甲|中超|欧冠|世界杯|五洲|德甲中超|意甲德甲|法甲五洲|英超世界杯|英超意甲|英超德甲|英超五洲)\s*',
                    '', text)
                clean_title = re.sub(
                    r'\s*(?:\d{2}[-:]\d{2}\s*\d+[评评论]*|评论|\d+评论).*$',
                    '', clean_title).strip()
                # 如果清理后太短，用原始文本的前60字
                if len(clean_title) < 8:
                    clean_title = text[:60]

                # 时效闸门（计划 4.1）：懂球帝首页把发布时间嵌在链接文本里，
                # 清洗标题时会被剥掉，这里单独抓出来留作时效判定依据。
                _tm = re.search(
                    r'(\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2})|(\d+\s*(?:分钟|小时|天)前)|(刚刚|刚才)',
                    text)

                articles.append({
                    "source": "dongqiudi",
                    "title": clean_title[:80],
                    "url": href,
                    "article_text": "",
                    "published_at": _tm.group(0) if _tm else "",
                    "raw_text": text[:120],
                })

                if len(articles) >= max_articles:
                    break

            # 2026-10-26 实测：HTML 的 /articles/ 链接只覆盖「文章」，
            # 而 SSR payload（内联 JSON）里还有一批**外媒实时快讯**
            # （如「【CBS Sports】姆巴佩夺金球」，带精确到秒的时间戳）。
            # 两条路径内容不重叠，所以是**合并去重**，不是「HTML 空了才兜底」——
            # 只取 HTML 会漏掉最有时效价值的那一类。
            payload_rows = self._parse_dq_nuxt_payload(html, max_articles)
            if payload_rows:
                seen = {a.get("url") for a in articles}
                for r in payload_rows:
                    if r["url"] in seen:
                        continue
                    seen.add(r["url"])
                    articles.append(r)
            articles = articles[:max_articles]

            print(f"   📰 懂球帝文章: {len(articles)} 篇")
            if not articles:
                # 页面拿到了却一条不中：要么今天真没内容，要么改版把选择器打穿了。
                # 台账留页面体积，事后能一眼分清（318KB 却 0 条 = 改版）。
                self._note_empty("dongqiudi", f"{self.DQ_BASE}/",
                                 f"页面 {len(html)} 字符但解析 0 条", count=0)
            return articles
        except ScraperBlockedError as e:
            # 挑战页/被拦：以前走 `except Exception` 统一 print 后 return []，
            # 于是「备源 0 篇」既可能是没内容也可能是被拦。现在必须能区分。
            self._note_exc("dongqiudi", f"{self.DQ_BASE}/", e)
            print(f"   ⛔ 懂球帝被拦截（{type(e).__name__}）: {e}")
            return []
        except Exception as e:
            self._note_exc("dongqiudi", f"{self.DQ_BASE}/", e)
            print(f"   ⚠️ 懂球帝首页解析异常: {e}")
            return []

    # 懂球帝 SSR payload 里的一条 feed：
    #   ...,"【CBS Sports】姆巴佩夺金球","https:\u002F\u002Fn.dongqiudi.com\u002Fwebapp\u002Ffeed.html
    #   ?articleId=6558344&...","60","2026-10-26 10:28:14",1792981694,...
    # 注意 JSON 里是 \u002F 转义的斜杠，正则必须按转义形态写，别写死普通 /。
    _DQ_PAYLOAD_RE = re.compile(
        r'"([^"\\]{8,90})",\s*"https:\\u002F\\u002Fn\.dongqiudi\.com\\u002Fwebapp\\u002Ffeed\.html'
        r'\?articleId=(\d+)[^"]*"'
        r'(?:,\s*[^,]*)?,\s*"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"'
    )

    def _parse_dq_nuxt_payload(self, html: str, max_articles: int = 20) -> list[dict]:
        """从懂球帝 SSR payload（内联 JSON）抽 feed 列表。

        只取带**精确发布时间**的条目：时效闸门要靠它，缺时间的宁可不收。
        """
        out, seen = [], set()
        for title, aid, pub in self._DQ_PAYLOAD_RE.findall(html or ""):
            title = title.strip()
            if not title or aid in seen:
                continue
            seen.add(aid)
            out.append({
                "source": "dongqiudi",
                "title": title[:80],
                "url": f"{self.DQ_BASE}/articles/{aid}.html",
                "article_text": "",
                "published_at": pub,
                "raw_text": title[:120],
            })
            if len(out) >= max_articles:
                break
        return out

    def scrape_dongqiudi_article(self, article_url: str) -> Optional[dict]:
        """从懂球帝获取文章内容（备源）。

        Args:
            article_url: 懂球帝文章 URL，如 https://www.dongqiudi.com/article/123456.html

        Returns:
            文章 dict，含标题、正文。
        """
        if not article_url or "dongqiudi" not in article_url:
            return None
        try:
            html = self._http_get_plain(article_url, referer="https://www.dongqiudi.com/")
            soup = BeautifulSoup(html, "html.parser")
            title_el = soup.find("h1") or soup.find(class_=re.compile(r"title", re.I))
            content_el = self._select_one_fallback(soup, self.DQ_ARTICLE_SELS)
            title = title_el.get_text(strip=True) if title_el else ""
            content = ""
            if content_el:
                for tag in content_el.find_all(["script", "style"]):
                    tag.decompose()
                # 去掉导航栏等非正文区域
                for nav in content_el.find_all(["nav", "header", "footer"]):
                    nav.decompose()
                content = content_el.get_text("\n", strip=True)
                # 去掉首尾的导航文本（懂球帝文章常有"懂球帝首页/动态/..."前缀）
                lines = [l.strip() for l in content.split("\n") if l.strip()]
                # 跳过前几条导航/元数据行
                skip_prefixes = ("懂球帝首页", "动态", "七零", "发布于")
                body_start = 0
                for i, line in enumerate(lines[:8]):
                    if any(line.startswith(p) for p in skip_prefixes):
                        body_start = i + 1
                content = "\n".join(lines[body_start:])
            if title and content:
                return {"source": "dongqiudi", "title": title, "article_text": content}
            # 页面正常但没有正文容器：改版或删稿，必须留痕（否则等同「看不见的空」）
            self._note_empty("dongqiudi", article_url,
                             f"title={'有' if title else '无'} content={'有' if content else '无'}")
        except ScraperBlockedError as e:
            self._note_exc("dongqiudi", article_url, e)
            print(f"   ⛔ 懂球帝文章被拦截（{type(e).__name__}）: {e}")
        except Exception as e:
            self._note_exc("dongqiudi", article_url, e)
            print(f"   ⚠️ 懂球帝文章解析异常: {e}")
        return None

    def _http_get_plain(self, url: str, referer: str = None, timeout: int = None) -> str:
        """朴素请求：只带 UA（+Referer），用于被 EdgeOne 前置的站点（懂球帝）。

        2026-10-26 实测现场：懂球帝首页过了腾讯 EdgeOne，``_http_get`` 那套
        「Accept 带 image/webp + Connection: keep-alive + Cache-Control: no-cache」
        组合会被判成爬虫，返回 **HTTP 567 挑战页**（7KB 空壳，正文全无）；
        换成最小头同样 URL 稳定 200、318KB。

        而 567 不在旧 ``_http_get`` 的 403/429/404 分支里 → 走完循环
        ``return ""`` → 备源**静默失效**，日志只报「懂球帝文章: 0 篇」，
        看不出是被反爬拦了。这类「看起来没数据、其实是被拦」最难查。

        故此处单开一条最小头通道，只给懂球帝用，不动已跑通的直播吧路径。

        **2026-11-03 补：拿到状态码必须归类，不能统一包成 RequestException。**
        `urlopen` 对 4xx/5xx 抛 `HTTPError`（带 `.code`），旧实现一把 `except
        Exception` 包成 `RequestException` → 567 与「DNS 挂了」在调用方看来一样。
        现在按 code 分出 challenge / blocked / empty / http_error。
        """
        import urllib.error
        import urllib.request

        headers = {"User-Agent": self._current_ua}
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.TIMEOUT) as r:
                raw = r.read()
                charset = "utf-8"
                enc = (r.headers.get("Content-Type") or "").lower()
                m = re.search(r"charset=([\w-]+)", enc)
                if m:
                    charset = m.group(1)
                text = raw.decode(charset, "ignore")
                # 200 也可能是挑战页壳子（EdgeOne 有时就返 200 + JS 挑战）
                if diag.looks_like_challenge(text):
                    diag.record("dongqiudi", url, diag.KIND_CHALLENGE, status=200,
                                detail=f"挑战页壳子 {len(raw)} 字节")
                    raise ScraperChallengeError(f"挑战页壳子（{len(raw)} 字节）")
                diag.record("dongqiudi", url, diag.KIND_OK, status=200,
                            count=len(text), detail=f"{len(raw)} 字节")
                return text
        except urllib.error.HTTPError as e:
            code = e.code
            kind = diag.classify_status(code)
            diag.record("dongqiudi", url, kind, status=code, detail=f"HTTP {code}")
            if kind == diag.KIND_CHALLENGE:
                raise ScraperChallengeError(f"HTTP {code}（反爬挑战页）")
            if kind == diag.KIND_BLOCKED:
                raise ScraperBlockedError(f"HTTP {code}")
            if kind == diag.KIND_EMPTY:
                return ""
            raise requests.RequestException(f"plain GET {url} failed: HTTP {code}")
        except (urllib.error.URLError, OSError) as e:
            diag.record("dongqiudi", url, diag.KIND_NETWORK, detail=type(e).__name__)
            raise requests.RequestException(f"plain GET {url} failed: {e}")
        except ScraperBlockedError:
            raise

    def check_available(self) -> bool:
        """检查直播吧是否可访问。"""
        try:
            html = self._http_get(f"{self.ZHIBO8_BASE}/", check_block=True)
            return "直播吧" in html or "zhibo8" in html
        except Exception:
            return False

    def _note_exc(self, source: str, url: str, exc: BaseException) -> str:
        """异常归类落台账，返回 kind 供日志使用。永不抛——观测层不带崩主流程。"""
        kind = diag.classify_exception(exc)
        try:
            diag.record(source, url, kind,
                        detail=f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return kind

    def _note_empty(self, source: str, url: str, why: str, count: int = 0) -> None:
        """「拿到了页面但确实没有目标内容」——与「被拦」必须分开记。"""
        try:
            diag.record(source, url, diag.KIND_EMPTY, count=count, detail=why)
        except Exception:
            pass

    def scrape_football_news(self, date_str: str = None, max_articles: int = 20) -> list[dict]:
        """获取直播吧足球新闻/文章列表（非比赛战报）。

        从 news.zhibo8.com/zuqiu/ 获取今日足球新闻文章，
        每篇包含标题、URL、正文内容。

        Args:
            date_str: 日期字符串 YYYY-MM-DD，默认今天
            max_articles: 最多获取的文章数

        Returns:
            list[dict]: 每个 dict 含 title, url, article_text, source
        """
        if date_str is None:
            date_str = datetime.now().strftime("%Y-%m-%d")

        try:
            html = self._http_get(f"{self.ZHIBO8_NEWS}/zuqiu/")
            soup = BeautifulSoup(html, "html.parser")

            articles = []
            seen_urls = set()

            # news 页的文章链接形如: /zuqiu/2026-07-09/6a4e200503b0fnative.htm（降级链适配改版）
            for a in self._find_all_fallback_regex(soup, self.ZHIBO8_NEWS_LINK_SELS):
                href = a.get("href", "")
                title = a.get_text(strip=True)

                if not href or not title or len(title) < 15:
                    continue
                if href in seen_urls:
                    continue
                seen_urls.add(href)

                # 拼完整 URL
                if href.startswith("//"):
                    href = "https:" + href
                elif href.startswith("/"):
                    href = self.ZHIBO8_NEWS + href
                elif not href.startswith("http"):
                    href = self.ZHIBO8_NEWS + "/" + href.lstrip("/")

                # 只取当天文章
                if date_str not in href:
                    continue

                articles.append({
                    "source": "zhibo8",
                    "title": title[:80],
                    "url": href,
                    "article_text": "",  # 需要单独抓取
                })

                if len(articles) >= max_articles:
                    break

            # 懒加载正文：先返回标题/URL，爬取时按需取正文
            if len(articles) > 0:
                print(f"   📰 直播吧足球新闻: {len(articles)} 篇", file=sys.stderr)
            return articles

        except Exception as e:
            self._note_exc("zhibo8", f"{self.ZHIBO8_NEWS}/zuqiu/", e)
            print(f"   ⚠️ 直播吧新闻解析异常: {e}")
            return []

    def scrape_zhibo8_article_content(self, url: str) -> Optional[str]:
        """获取直播吧文章/战报正文内容。

        复用 scrape_match_report 的解析逻辑(.content 容器)。

        **顺手剥掉开奖段**（2026-12-09）：直播吧战报正文尾部固定跟一段
        「【开奖数据】胜平负：胜 奖金2.04 / 让球胜平负-1：平 …」。
        它是博彩赔率，既不能当事实写进稿子，也不能进选题素材（涉赌红线上游）。
        在这里剥而不是在下游过滤，是因为**下游有多个消费者**（选题 prompt、
        正文生成、配图检索），漏一个就漏一条路；采集入口只有这一个。
        """
        report = self.scrape_match_report(url)
        if not report:
            return None
        return self.strip_betting_block(report.get("article_text", "") or "")

    @staticmethod
    def strip_betting_block(text: str) -> str:
        """删掉正文里的开奖/赔率段（整段或整行）。

        判据两条，都基于直播吧的固定排版：
        ① 从「【开奖数据】/【开奖奖金】/【具体奖金数据】/【奖金数据】」起，
           到下一个「【」（如【关键事件】）或文末为止；
        ② 逐行删掉带赔率字段的行（胜平负 / 让球 / 奖金 / 投注…）。
        宁可多删：这类内容留下的唯一后果是被误写进稿子。
        """
        import re as _re

        if not text:
            return text
        # ① 整段
        text = _re.sub(
            r"【(?:开奖数据|开奖奖金|具体奖金数据|奖金数据|赔率数据)[^】]*】[\s\S]*?"
            r"(?=【|$)", "", text)
        # ② 逐行
        keep = []
        for line in text.splitlines():
            if _re.search(r"胜平负|让球胜平负|奖金\s*[:：]|投注|赔率|盘口|总进球数\s*[:：]", line):
                continue
            keep.append(line)
        return "\n".join(keep).strip()

    def scrape_zhibo8_schedule(self, date_str: str) -> list[dict]:
        """获取指定日期的赛程列表（未来未开始的比赛）。

        从直播吧首页解析比赛列表，返回所有未开始（PRE 状态）的比赛。
        用于赛前预测场景，在晚间批次采集次日赛程。

        Args:
            date_str: 日期字符串 YYYY-MM-DD（目标日期，通常为明日）

        Returns:
            list[dict]: 未开始的比赛列表，每条含 league, home_team, away_team,
                       status, utc_date 等字段
        """
        try:
            html = self._http_get(f"{self.ZHIBO8_BASE}/")
            matches = self._parse_zhibo8_homepage(html, date_str)
            future = [m for m in matches if m.get("status") == "PRE"]
            if future:
                self._consecutive_blocks = 0
                print(f"   📅 未来赛程: {len(future)} 场未开始的比赛")
                for m in future:
                    utc = m.get("utc_date", "")
                    print(f"      [{m.get('league', '?')}] {m['home_team']} vs {m['away_team']} ({utc})")
            return future
        except ScraperBlockedError:
            self._consecutive_blocks += 1
            raise
        except Exception as e:
            self._note_exc("zhibo8", f"{self.ZHIBO8_BASE}/", e)
            print(f"   ⚠️ 获取赛程异常: {e}")
            return []

    # ------------------------------------------------------------------
    #  直播吧 — 赛程页解析
    # ------------------------------------------------------------------

    def _parse_zhibo8_homepage(self, html: str, date_str: str) -> list[dict]:
        """解析直播吧首页，提取当天比赛和战报链接。

        直播吧首页有两种比赛链接：
        1. 直播链接 (zhibo.xxx) — 无比分，纯直播
        2. 战报链接 (news.zhibo8.com/.../matchXXX.htm) — 有比分和标题

        我们两种都取，优先取战报链接。
        选择器通过降级链配置，网站HTML改版时自动适配。
        """
        soup = BeautifulSoup(html, "html.parser")
        matches = []
        seen_urls = set()

        # 方法1：从 schedule 容器找比赛链接（降级链适配改版）
        schedule = self._select_one_fallback(soup, self.ZHIBO8_SCHEDULE_SELS)
        # fallback: 也尝试通过 class 名正则匹配
        if not schedule:
            schedule = soup.find(class_=re.compile(r"schedule|match|contest", re.I))
        if schedule:
            # 1a: 从 <a> 标签的文本解析（旧版结构，链接文本直接含队名和比分）
            for a in schedule.find_all("a", href=re.compile(r"match", re.I)):
                self._process_match_link(a, date_str, matches, seen_urls)
            # 1b: 从 <li data-type="football"> 结构解析队名和链接（新版结构）
            for li in self._find_all_fallback(schedule, self.ZHIBO8_FOOTBALL_ITEM_SELS):
                self._parse_football_li(li, date_str, matches, seen_urls)

        # 方法2：从全页找战报链接（news.zhibo8.com，降级链 regex 模式）
        report_links = self._find_all_fallback_regex(soup, self.ZHIBO8_NEWS_LINK_SELS)
        for a in report_links:
            self._process_match_link(a, date_str, matches, seen_urls)

        # 过滤：只保留国际足球，剔除中国足球和非足球项目
        # 已完成比赛(FT)保留——它们是今日最新素材，跨批次去重由 orchestrator 处理
        cn_team_kw = ("中国", "男足", "女足", " U17", " U20", " U19",
                      "北京", "上海", "山东", "浙江", "广东", "天津",
                      "深圳", "武汉", "成都", "重庆", "河南")
        matches[:] = [m for m in matches if (
            not any(nf in m.get("match_url", "").lower()  # 剔除非足球
                    for nf in ("nba", "game", "esport", "basketball",
                              "volleyball", "baseball", "other", "dota")) and
            not any(cn in (m.get("home_team", "") + m.get("away_team", ""))
                    for cn in cn_team_kw)  # 剔除中国球队
        )]

        return matches

    def _parse_football_li(self, li, date_str: str, matches: list, seen_urls: set):
        """从 <li data-type="football"> 结构解析比赛信息。

        新版直播吧首页使用此结构渲染比赛列表：
        <li data-type="football" data-time="2026-07-10 04:00" label="世界杯,法国,摩洛哥,...">
          <time>04:00</time>
          <b><span class="_league">世界杯1/4决赛</span>
             <span class="_teams">法国<img/>-<img/>摩洛哥</span></b>
          <a href="/zhibo/zuqiu/2026/match1867449v.htm">小红书 咪咕 CCTV5</a>
          <a href="https://www.zhibo8.com/zhibo/zuqiu/2026/match1867449v.htm">文字</a>
        </li>
        """
        # 取联赛原始中文名（用于过滤中国联赛）
        league_el = self._select_one_fallback(li, self.ZHIBO8_LEAGUE_SELS)
        league_cn = league_el.get_text(strip=True) if league_el else ""
        # 跳过中国联赛（中超/中甲/中冠/中乙/足协杯等）
        cn_league_keywords = ("中超", "中甲", "中冠", "中乙", "中国", "足协杯", "苏超")
        if league_cn and any(kw in league_cn for kw in cn_league_keywords):
            return
        league = league_cn

        # 取队名（按分隔符拆分）
        teams_el = self._select_one_fallback(li, self.ZHIBO8_TEAMS_SELS)
        home_team = away_team = ""
        if teams_el:
            # _teams 的文本格式: "法国 - 摩洛哥" 或 "法国-摩洛哥"
            teams_text = teams_el.get_text(strip=True)
            # 移掉 img 标签之间的减号噪音
            # 文本可能含 "法国-摩洛哥" 或 "法国 - 摩洛哥" 或 "法国 vs 摩洛哥"
            sep = re.search(r'\s*(?:-|–|vs|VS|vs\.)\s*', teams_text)
            if sep:
                home_team = teams_text[:sep.start()].strip()
                away_team = teams_text[sep.end():].strip()
                # 去除非中文前缀/后缀
                home_team = re.sub(r'^[^一-鿿]+|[^一-鿿]+$', '', home_team)
                away_team = re.sub(r'^[^一-鿿]+|[^一-鿿]+$', '', away_team)

        # 取比赛链接（取第一个含 "match" 的 href）
        match_url = ""
        for a in li.find_all("a", href=re.compile(r"match", re.I)):
            href = a.get("href", "")
            if not href:
                continue
            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                if "news" in href:
                    href = self.ZHIBO8_NEWS + href
                else:
                    href = self.ZHIBO8_BASE + href
            elif not href.startswith("http"):
                href = self.ZHIBO8_NEWS + "/" + href.lstrip("/")
            match_url = href
            break

        if not home_team or not away_team or not match_url:
            return
        if match_url in seen_urls:
            return
        seen_urls.add(match_url)

        # 推断联赛（中文→标准名）
        league_en = self._infer_league(league + " " + home_team + " " + away_team, match_url)

        # 提取 data-time 属性（如 "2026-07-14 04:00"），用于赛程预测
        utc_date = li.get("data-time", "")

        match = {
            "source": "zhibo8",
            "match_url": match_url,
            "home_team": home_team,
            "away_team": away_team,
            "home_score": None,
            "away_score": None,
            "status": "PRE",
            "league": league_en,
            "match_date": date_str,
            "utc_date": utc_date,
        }

        # 去重：避免与 _process_match_link 已提取的重复
        key = (home_team, away_team)
        if not any(m["home_team"] == home_team and m["away_team"] == away_team for m in matches):
            matches.append(match)

    def _process_match_link(self, a, date_str: str, matches: list, seen_urls: set):
        """处理单个比赛链接，尝试解析为 match dict。"""
        href = a.get("href", "")
        text = a.get_text(strip=True)

        if not href or href in seen_urls:
            return
        seen_urls.add(href)

        # 拼接完整 URL
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/") and "news" in href:
            href = self.ZHIBO8_NEWS + href
        elif href.startswith("/"):
            href = self.ZHIBO8_BASE + href
        elif not href.startswith("http"):
            href = self.ZHIBO8_NEWS + "/" + href.lstrip("/")

        match = self._parse_match_from_link_text(text, href, date_str)
        if match:
            # Avoid duplicates
            key = (match["home_team"], match["away_team"])
            if not any(m["home_team"] == match["home_team"] and m["away_team"] == match["away_team"] for m in matches):
                matches.append(match)

    def _parse_match_from_link_text(self, text: str, url: str, date_str: str) -> Optional[dict]:
        """从链接文本中解析比赛信息。

        处理格式:
        - "巴西2-1绝杀日本" → home=巴西, score=2-1, away=日本
        - "德国点球大战4-5遭巴拉圭淘汰" → ...
        - "阿根廷vs巴西" → 无比分（未开始）
        """
        if not text:
            return None

        # 规范化比分周围空格：新版zhibo8首页<a>标签内用子div渲染队名和比分，
        # get_text(strip=True) 会保留元素间的空格，得到 "阿根廷3 - 2埃及"(空格导致正则失败)
        # 口径与 orchestrator._extract_scores 对齐：中文「比」、全角冒号/破折号、全角
        # 数字都算比分。采集层若先抽不到比分，事实层就根本没有比分可比——10-24 熔断
        # 的同源上游问题。
        text = text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        text = re.sub(r'\s*([-–—－:：比])\s*', r'\1', text)

        # 尝试提取比分 (X-Y / X比Y / X：Y 格式)
        score_m = re.search(r"(?<!\d)(\d{1,2})[-–—－:：比](\d{1,2})(?!\d)", text)
        home_score = away_score = None
        status = "PRE"

        if score_m:
            home_score = int(score_m.group(1))
            away_score = int(score_m.group(2))
            status = "FT"  # 有比分通常是已结束

        # 提取双方队名（通过比分的前后文或 "vs" 分隔）
        home_team = ""
        away_team = ""

        if score_m:
            # 比分之前的文本是主队，之后是客队
            before = text[:score_m.start()].strip()
            after = text[score_m.end():].strip()

            # 去掉比分两边的非中文字符
            # 主队：从末尾往前找最后一个中文队名
            # 去掉比分前的中性描述词（非队名）
            home_suffixes = ["点球大战", "点球", "加时", "客场", "主场"]
            before_clean = before
            for suffix in home_suffixes:
                if before_clean.endswith(suffix):
                    before_clean = before_clean[:-len(suffix)]
                    break
            # 去前缀（标题性前缀如 "晋级16强！" "爆冷！"）
            # 去掉所有非队名前缀：以非中文开头的部分
            home_prefix_match = re.match(r"^[^一-鿿]+", before_clean)
            if home_prefix_match:
                before_clean = before_clean[home_prefix_match.end():]
            home_prefixes = ["爆冷", "大冷", "再爆冷", "十人", "九人", "八人",
                             "七人", "十一人", "十二人", "少一人", "多一人"]
            for prefix in home_prefixes:
                if before_clean.startswith(prefix):
                    before_clean = before_clean[len(prefix):]
                    break
            home_match = re.search(r"([一-鿿]{2,6})$", before_clean)
            if home_match:
                home_team = home_match.group(1)

            # 客队：去掉常见前缀后找第一个中文队名
            away_prefixes = ["绝杀", "点杀", "逆转", "爆冷", "遭", "被",
                             "力克", "大胜", "小胜", "险胜", "战平", "逼平",
                             "横扫", "完胜", "击退", "斩杀", "淘汰",
                             "淘汰出局", "拒", "止步", "客胜", "主胜",
                             "客场胜", "主场胜"]
            after_clean = after
            # 去掉比分和队名之间的描述词，以及管道符分隔的额外比分信息
            first_pipe = after.find("|")
            if first_pipe > 0:
                after = after[:first_pipe]
            for mid in ["点球大战", "点球", "加时赛", "加时"]:
                if after_clean.startswith(mid):
                    after_clean = after_clean[len(mid):]
                    break
            for prefix in away_prefixes:
                if after_clean.startswith(prefix):
                    after_clean = after_clean[len(prefix):]
                    break
            away_match = re.search(r"^([一-鿿]{2,6})", after_clean)
            if away_match:
                away_team = away_match.group(1)
                # 去掉队名后的非队名后缀
                for suffix in ["淘汰", "淘汰出局", "绝杀", "出局", "噩梦", "点球", "加时"]:
                    if away_team.endswith(suffix):
                        away_team = away_team[:-len(suffix)]
                        break
                # 也去掉多余的管道分隔符(compact score format中的冲突字符)
                away_team = away_team.split("|")[0].strip()
        else:
            # 无比分，找 "vs" 或 "VS"
            vs_m = re.search(r"(.{2,6})\s*v[ssVS]\s*(.{2,6})", text)
            if vs_m:
                home_team = vs_m.group(1).strip()
                away_team = vs_m.group(2).strip()

        # 队名清理：去掉常见后缀
        for team in [home_team, away_team]:
            for suffix in ["直播", "视频", "录像", "回放", "集锦", "战报"]:
                if suffix in team:
                    return None  # 不是纯比赛链接

        # 剥掉粘连的赛果动词（2026-11-05 熔断源头）：
        # 「朗斯主场1-9被科莫血洗」按「比分前=主队／比分后=客队」切成 away='科莫血洗'，
        # 而切除词表只认「绝杀/逆转/大胜/横扫」，不认「血洗」，动词就留在队名里上传到
        # 事实层。上游这一步不清洗，下游只能靠「疑似脏数据就跳过校验」兜，等于少校验一场。
        # 清洗成空 = 整个字符串就是个动词（「血洗」），这一条不该当成比赛收进来。
        home_team = team_names.clean_team_name(home_team)
        away_team = team_names.clean_team_name(away_team)

        if not home_team or not away_team:
            return None

        # 推断联赛名（从 URL 或上下文）
        league = self._infer_league(text, url)

        return {
            "source": "zhibo8",
            "match_url": url,
            "home_team": home_team,
            "away_team": away_team,
            "home_score": home_score,
            "away_score": away_score,
            "status": status,
            "league": league,
            "match_date": date_str,
        }

    def _infer_league(self, text: str, url: str) -> str:
        """从链接文本/URL 推断联赛名。"""
        # 先查 URL
        url_lower = url.lower()
        for keyword, league in [
            ("world", "FIFA World Cup"), ("wc", "FIFA World Cup"),
            ("premier", "Premier League"), ("epl", "Premier League"),
            ("laliga", "Primera Division"), ("serie", "Serie A"),
            ("bundesliga", "Bundesliga"), ("ligue", "Ligue 1"),
            ("champions", "UEFA Champions League"), ("ucl", "UEFA Champions League"),
            ("europa", "UEFA Europa League"),
        ]:
            if keyword in url_lower:
                return league

        # 再从文本查中文联赛名
        for cn, en in self.LEAGUE_MAP.items():
            if cn in text:
                return en

        return ""

    # ------------------------------------------------------------------
    #  直播吧 — 战报页解析
    # ------------------------------------------------------------------

    def _parse_zhibo8_report(self, html: str, url: str) -> Optional[dict]:
        """解析直播吧战报页面，提取标题+正文+比分。"""
        soup = BeautifulSoup(html, "html.parser")

        title = ""
        title_el = soup.find("h1") or soup.find("title")
        if title_el:
            title = title_el.get_text(strip=True)
            # 去掉站点名后缀
            for suffix in ["-直播吧", "_直播吧", "|直播吧"]:
                if suffix in title:
                    title = title.split(suffix)[0].strip()

        # 正文（降级链适配改版）
        content_el = self._select_one_fallback(soup, self.ZHIBO8_CONTENT_SELS) or soup.find(class_=re.compile(r"content|article|detail|news", re.I))
        content = ""
        if content_el:
            for tag in content_el.find_all(["script", "style", "iframe"]):
                tag.decompose()
            content = content_el.get_text("\n", strip=True)

        if not content:
            return None

        # 从标题中提取比分（与 _extract_scores 同口径：0-1 / 0比1 / ０：１ 均可）
        home_team = away_team = ""
        home_score = away_score = None
        _title_norm = title.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        score_m = re.search(r"(?<!\d)(\d{1,2})[-–—－:：比](\d{1,2})(?!\d)", _title_norm)
        if score_m:
            home_score = int(score_m.group(1))
            away_score = int(score_m.group(2))
            # 提取队名
            before = title[:score_m.start()].strip()
            after = title[score_m.end():].strip()
            hm = re.search(r"([一-鿿]{2,6})$", before)
            am = re.search(r"^([一-鿿]{2,6})", after)
            if hm:
                home_team = hm.group(1)
            if am:
                away_team = am.group(1)

        # 剥掉粘连的赛果动词：战报标题「朗斯主场1-9被科莫血洗」会切出 away='科莫血洗'，
        # 「被科莫血洗」里的「被」不在切除前缀表也无所谓——清洗按结构剥两端动词。
        home_team = team_names.clean_team_name(home_team)
        away_team = team_names.clean_team_name(away_team)

        # 从正文中提取进球信息
        goals = self._extract_goals_from_text(content, home_team, away_team)

        # 从战报中提取配图
        images = []
        if content_el:
            seen_urls = set()
            for img in content_el.find_all("img"):
                src = img.get("src", "")
                if src and src.startswith("http") and src not in seen_urls:
                    # 过滤掉头像、icon等小图
                    w = img.get("width", "0")
                    if w.isdigit() and int(w) < 100:
                        continue
                    seen_urls.add(src)
                    images.append({"url": src, "source": "zhibo8"})

        # 从 URL/内容推断联赛
        league = self._infer_league(title + url, url)

        return {
            "source": "zhibo8",
            "match_url": url,
            "article_title": title,
            "article_text": content,
            "home_team": home_team,
            "away_team": away_team,
            "home_score": home_score,
            "away_score": away_score,
            "league": league,
            "goals": goals,
            "data_confidence": "high",
            "images": images,
        }

    @staticmethod
    def _strip_scorer_verb(name: str) -> str:
        """清理球员名尾部被动作词污染的片段，如 '内利上演' -> '内利'。"""
        if not name:
            return ""
        s = name.strip()
        suffixes = ("上演", "破门", "进球", "帽子戏法", "梅开二度", "独中两元",
                    "绝杀", "助攻", "头球", "远射", "抽射", "推射", "点射",
                    "补射", "铲射", "垫射", "完成", "帮助", "传中", "传出",
                    "梅开", "独中", "独造", "分钟", "第", "双响", "扳平",
                    "反超", "扳回")
        changed = True
        while changed:
            changed = False
            for suf in suffixes:
                if s.endswith(suf) and len(s) > len(suf):
                    s = s[: -len(suf)]
                    changed = True
                    break
        return s if len(s) >= 2 else ""

    @staticmethod
    def _extract_goals_from_text(text: str, home_team: str, away_team: str) -> list[dict]:
        """从战报正文提取进球信息。

        通过常见进球描述模式提取，如:
        - "卡塞米罗头球破门"
        - "马丁内利95分钟绝杀"
        - "佐野海舟贴地斩首开记录"
        """
        goals = []
        # 模式: 球员名 + 分钟 + 动作
        goal_patterns = [
            r"([一-鿿]{2,4})(\d+)['′]?(?:分钟)?(?:头球|破门|绝杀|进球|抽射|推射|远射|点射|补射|铲射|垫射)",
            r"(\d+)['′]?(?:分钟)?([一-鿿]{2,4})(?:头球|破门|绝杀|进球)",
            r"([一-鿿]{2,4})(?:梅开二度|独中两元|帽子戏法)",
            r"(\d+)['′]?(?:分钟)?(?:点球|点射).*?([一-鿿]{2,4})",
        ]

        for pattern in goal_patterns:
            for m in re.finditer(pattern, text):
                # 提取球员和分钟
                if m.lastindex >= 2:
                    # Try to identify which is minute and which is player
                    groups = [g for g in m.groups() if g]
                    player = ""
                    minute = None
                    for g in groups:
                        if g.isdigit():
                            minute = int(g)
                        elif re.match(r"^[一-鿿]+$", g):
                            player = g
                else:
                    player = m.group(1) if re.match(r"^[一-鿿]+$", m.group(1)) else ""
                    minute = int(m.group(1)) if m.group(1).isdigit() else None

                # 清理球员名尾部动作词（如 '内利上演' -> '内利'）
                player = SportsScraper._strip_scorer_verb(player)

                if not player:
                    continue

                # 判断主客队
                team = "home"
                if away_team and away_team in text:
                    # Check context around player name
                    idx = text.find(player)
                    context = text[max(0, idx - 50):idx + 50]
                    if away_team in context:
                        team = "away"

                # 避免重复
                is_dup = any(g["scorer"] == player and g["minute"] == minute for g in goals)
                if not is_dup:
                    goals.append({
                        "minute": minute,
                        "scorer": player,
                        "scorer_team": team,
                        "type": "GOAL",
                    })

        return goals

    # ------------------------------------------------------------------
    #  直播吧 — 新闻解析
    # ------------------------------------------------------------------

    def _parse_zhibo8_news(self, html: str) -> list[dict]:
        """从直播吧首页提取新闻链接。"""
        soup = BeautifulSoup(html, "html.parser")

        # 找新闻区域
        news_links = soup.find_all("a", href=re.compile(r"article|news", re.I))
        seen = set()
        news = []
        for a in news_links:
            href = a.get("href", "")
            text = a.get_text(strip=True)
            if not text or len(text) < 10:
                continue
            if href in seen:
                continue
            seen.add(href)

            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                href = self.ZHIBO8_BASE + href

            news.append({
                "title": text[:80],
                "url": href,
                "source": "zhibo8",
            })

        return news

    # ------------------------------------------------------------------
    #  降级：从战报页反推比赛（当天无赛程时的备源）
    # ------------------------------------------------------------------

    def _scrape_matches_from_reports(self, date_str: str) -> list[dict]:
        """从直播吧新闻区反推当天比赛。

        当赛程页没有比赛列表时，从首页新闻链接中找比赛战报。
        """
        try:
            html = self._http_get(f"{self.ZHIBO8_BASE}/")
            soup = BeautifulSoup(html, "html.parser")
            links = soup.find_all("a", href=re.compile(r"match\d+.*\.htm", re.I))

            matches = []
            seen = set()
            for a in links:
                href = a.get("href", "")
                text = a.get_text(strip=True)
                if not href or href in seen:
                    continue
                seen.add(href)

                if href.startswith("//"):
                    href = "https:" + href
                elif href.startswith("/"):
                    href = self.ZHIBO8_BASE + href
                elif not href.startswith("http"):
                    href = self.ZHIBO8_NEWS + "/" + href.lstrip("/")

                match = self._parse_match_from_link_text(text, href, date_str)
                if match:
                    matches.append(match)

            return matches
        except Exception:
            return []

    # ------------------------------------------------------------------
    #  HTTP 请求层
    # ------------------------------------------------------------------

    def _http_get(self, url: str, referer: str = None, check_block: bool = False) -> str:
        """带反爬措施的 HTTP GET 请求。

        返回值语义（2026-11-03 收紧）：
          - 200 且拿到正常页面 → 返回正文，记 ``ok``
          - 404 → 返回 ``""``，记 ``empty``（页面真没了，不是被拦，两者必须分开）
          - 其余一律**抛异常**，绝不再 ``return ""`` 冒充「没数据」

        参数 ``check_block`` 是历史命名，语义为「跳过封禁词扫描」：
        ``check_block=True`` → **不**扫描（用于只探测站点是否可达的场景）。
        命名与语义相反，改了会影响两个既有调用点，这里只加说明不动签名。

        注意 429 与 567 都归 challenge：处置动作一致（停手 + 告警），但成因可查。
        """
        elapsed = time.time() - self._last_request_time
        if elapsed < self.REQUEST_DELAY:
            time.sleep(self.REQUEST_DELAY - elapsed)

        last_error = None
        last_kind = None
        last_status = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                headers = {
                    "User-Agent": self._current_ua,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                }
                if referer:
                    headers["Referer"] = referer

                resp = self.session.get(url, headers=headers, timeout=self.TIMEOUT)
                self._last_request_time = time.time()

                if resp.status_code == 200:
                    # Auto-detect encoding: many Chinese sites serve UTF-8 but
                    # declare ISO-8859-1 in headers, causing garbled text
                    if resp.encoding and resp.encoding.lower() == "iso-8859-1":
                        resp.encoding = resp.apparent_encoding or "utf-8"
                    text = resp.text
                    if not check_block:
                        # 判据沿用 2026-10 的既有口径（三个词命中即判拦截），
                        # **不趁机放宽**——这套口径已跑通两个站点，改动会牵动
                        # 「直播吧正文偶尔含『验证』」的旧账。本次只做归类：
                        # 薄壳 + 厂商特征串 → challenge，否则 → blocked。
                        block_indicators = ["验证", "访问频率", "captcha"]
                        for ind in block_indicators:
                            if ind in text:
                                kind = (diag.KIND_CHALLENGE if diag.looks_like_challenge(text)
                                        else diag.KIND_BLOCKED)
                                diag.record("http", url, kind, status=200,
                                            detail=f"命中封禁词: {ind}")
                                if kind == diag.KIND_CHALLENGE:
                                    raise ScraperChallengeError(f"挑战页（200 但命中 {ind}）")
                                raise ScraperBlockedError(f"触发封禁: {ind}")
                        # 挑战页不一定带中文关键词：EdgeOne / Cloudflare 的壳子常是
                        # 「EdgeOne + Just a moment」这类英文串。只认三个中文词会漏。
                        # 这里用「薄壳 + 厂商特征串」兜一层，长文误伤由字节数阈值挡住。
                        if diag.looks_like_challenge(text):
                            diag.record("http", url, diag.KIND_CHALLENGE, status=200,
                                        detail=f"挑战页壳子 {len(text)} 字符")
                            raise ScraperChallengeError(f"挑战页壳子（{len(text)} 字符）")
                    diag.record("http", url, diag.KIND_OK, status=200,
                                count=len(text), detail=f"{len(text)} 字符")
                    return text
                elif resp.status_code == 403:
                    diag.record("http", url, diag.KIND_BLOCKED, status=403,
                                detail=f"HTTP 403")
                    raise ScraperBlockedError(f"HTTP 403")
                elif resp.status_code == 429:
                    wait = int(resp.headers.get("Retry-After", str(self.BACKOFF_BASE ** attempt)))
                    diag.record("http", url, diag.KIND_CHALLENGE, status=429,
                                detail=f"限流，等待 {wait}s 后重试")
                    time.sleep(wait)
                    last_error, last_kind, last_status = f"HTTP 429", diag.KIND_CHALLENGE, 429
                    continue
                elif resp.status_code == 404:
                    diag.record("http", url, diag.KIND_EMPTY, status=404,
                                detail="页面不存在（不是被拦）")
                    return ""
                else:
                    # 567（EdgeOne）与各 5xx 都落这里。以前这里什么都不做，
                    # 重试耗尽后 return "" —— 就是这次要修的病根。
                    code = resp.status_code
                    kind = diag.classify_status(code)
                    detail = f"HTTP {code}"
                    if kind == diag.KIND_CHALLENGE:
                        detail += "（反爬挑战）"
                    diag.record("http", url, kind, status=code, detail=detail)
                    last_error, last_kind, last_status = detail, kind, code

            except requests.Timeout:
                last_error, last_kind = f"timeout after {self.TIMEOUT}s", diag.KIND_NETWORK
            except requests.ConnectionError as e:
                last_error, last_kind = f"connection error: {e}", diag.KIND_NETWORK
            except ScraperBlockedError:
                raise
            except Exception as e:
                last_error, last_kind = str(e), diag.KIND_PARSE

            if attempt < self.MAX_RETRIES:
                time.sleep(self.BACKOFF_BASE ** attempt + random.uniform(0, 0.5))
                self._rotate_ua()

        # 重试耗尽：按最后一次失败的成因抛出对应异常，不再静默返回空串。
        if last_kind == diag.KIND_CHALLENGE:
            raise ScraperChallengeError(last_error or f"HTTP {last_status}")
        if last_kind == diag.KIND_BLOCKED:
            raise ScraperBlockedError(last_error or "blocked")
        if last_error:
            raise requests.RequestException(last_error)
        return ""

    # ------------------------------------------------------------------
    #  UA 轮换
    # ------------------------------------------------------------------

    @property
    def _current_ua(self) -> str:
        return getattr(self, "__ua", self.USER_AGENTS[0])

    def _rotate_ua(self):
        self.__ua = random.choice(self.USER_AGENTS)
