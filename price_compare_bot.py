
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import quote

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from playwright.async_api import Browser, BrowserContext, Page, async_playwright

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("price-compare-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)

@dataclass(slots=True)
class Offer:
    store: str
    title: str | None
    price_rub: int | None
    url: str
    source: str
    error: str | None = None

class Store:
    DNS = "DNS"
    OZON = "OZON"
    WB = "WB"
    ALL = (DNS, OZON, WB)

    @staticmethod
    def detect(url: str) -> str | None:
        u = url.lower()
        if "dns-shop.ru" in u:
            return Store.DNS
        if "ozon.ru" in u:
            return Store.OZON
        if "wildberries.ru" in u:
            return Store.WB
        return None

    @staticmethod
    def search_url(store: str, query: str) -> str:
        q = quote(query)
        if store == Store.DNS:
            return f"https://www.dns-shop.ru/search/?q={q}"
        if store == Store.OZON:
            return f"https://www.ozon.ru/search/?text={q}"
        if store == Store.WB:
            return f"https://www.wildberries.ru/catalog/0/search.aspx?search={q}"
        raise ValueError(f"Unsupported store: {store}")

def clean_text(value: str | None) -> str | None:
    if not value:
        return None
    value = re.sub(r"\s+", " ", value).strip()
    return value or None

def normalize_price(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return int(round(float(value)))
        except Exception:
            return None
    if isinstance(value, str):
        text = value.replace("\xa0", " ")
        text = text.replace("₽", " ").replace("руб.", " ").replace("руб", " ")
        text = text.replace(",", ".")
        text = re.sub(r"[^\d. ]+", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        m = re.search(r"(\d{1,3}(?: \d{3})+(?:\.\d+)?)", text)
        if m:
            try:
                return int(float(m.group(1).replace(" ", "")))
            except Exception:
                pass
        m = re.search(r"(\d+(?:\.\d+)?)", text)
        if m:
            try:
                return int(float(m.group(1)))
            except Exception:
                pass
    return None

def price_to_text(price: int | None) -> str:
    if price is None:
        return "цена не найдена"
    return f"{price:,} ₽".replace(",", " ")

def shorten(text: str | None, limit: int = 120) -> str:
    if not text:
        return "—"
    text = clean_text(text) or "—"
    return text if len(text) <= limit else text[: limit - 1] + "…"

def format_offer(offer: Offer) -> str:
    if offer.error:
        return f"• {offer.store}: ошибка — {offer.error}"
    return (
        f"• {offer.store}: {price_to_text(offer.price_rub)}\n"
        f"  {shorten(offer.title)}\n"
        f"  {offer.url}"
    )

def winner_text(offers: list[Offer]) -> str | None:
    priced = [o for o in offers if o.price_rub is not None and not o.error]
    if len(priced) < 2:
        return None
    priced.sort(key=lambda o: o.price_rub)
    best = priced[0]
    second = priced[1]
    diff = second.price_rub - best.price_rub
    return f"Самое выгодное сейчас: {best.store} — {price_to_text(best.price_rub)} (разница {price_to_text(diff)})."

class Scraper:
    def __init__(self) -> None:
        self._playwright = None
        self.browser: Browser | None = None

    async def start(self) -> None:
        self._playwright = await async_playwright().start()
        self.browser = await self._playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    async def stop(self) -> None:
        if self.browser:
            await self.browser.close()
        if self._playwright:
            await self._playwright.stop()

    async def _new_context(self) -> BrowserContext:
        if not self.browser:
            raise RuntimeError("Browser is not started")
        return await self.browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1440, "height": 1400},
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            extra_http_headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"},
        )

    async def compare_by_query(self, query: str) -> list[Offer]:
        tasks = [self.search_and_fetch(store, query) for store in Store.ALL]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        offers: list[Offer] = []
        for store, result in zip(Store.ALL, results):
            if isinstance(result, Exception):
                offers.append(Offer(store=store, title=None, price_rub=None, url="", source="search", error=str(result)))
            else:
                offers.append(result)
        return offers

    async def compare_by_urls(self, urls: list[str]) -> list[Offer]:
        tasks = []
        for url in urls:
            store = Store.detect(url)
            if not store:
                tasks.append(asyncio.sleep(0, result=Offer(store="UNKNOWN", title=None, price_rub=None, url=url, source="direct", error="неподдерживаемый домен")))
            else:
                tasks.append(self.fetch_product(store, url, source="direct"))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        offers: list[Offer] = []
        for url, result in zip(urls, results):
            if isinstance(result, Exception):
                store = Store.detect(url) or "UNKNOWN"
                offers.append(Offer(store=store, title=None, price_rub=None, url=url, source="direct", error=str(result)))
            else:
                offers.append(result)
        return offers

    async def search_and_fetch(self, store: str, query: str) -> Offer:
        product_url = await self.find_product_url(store, query)
        if not product_url:
            return Offer(store=store, title=None, price_rub=None, url="", source="search", error="товар не найден")
        return await self.fetch_product(store, product_url, source="search")

    async def find_product_url(self, store: str, query: str) -> str | None:
        context = await self._new_context()
        page = await context.new_page()
        try:
            url = Store.search_url(store, query)
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2500)
            data = await page.evaluate(
                """
                ({ store, query }) => {
                    const toAbs = (href) => {
                        try { return new URL(href, location.href).href; } catch { return ""; }
                    };
                    const tokenSet = new Set(
                        query.toLowerCase()
                             .replace(/[^\p{L}\p{N}\s-]+/gu, " ")
                             .split(/\s+/)
                             .filter(t => t.length >= 2)
                    );
                    const patterns = {
                        "DNS": ["/product/"],
                        "OZON": ["/product/"],
                        "WB": ["/catalog/", "detail.aspx"]
                    };
                    const matchesStore = (href) => {
                        const arr = patterns[store] || [];
                        return arr.some(p => href.includes(p));
                    };
                    const priceRe = /(\d{1,3}(?:[ \u00A0]\d{3})+|\d+)(?:[.,]\d+)?\s*(?:₽|руб)/i;
                    const scoreText = (text) => {
                        const lower = (text || "").toLowerCase();
                        let score = 0;
                        for (const token of tokenSet) {
                            if (lower.includes(token)) score += 2;
                        }
                        if (priceRe.test(text || "")) score += 1;
                        return score;
                    };
                    const getTitle = (el) => {
                        const candidates = [
                            el.innerText,
                            el.getAttribute("aria-label"),
                            el.querySelector("img")?.getAttribute("alt"),
                            el.closest("article,li,div")?.innerText
                        ];
                        for (const c of candidates) {
                            const text = (c || "").replace(/\s+/g, " ").trim();
                            if (text && text.length >= 5) return text;
                        }
                        return "";
                    };
                    const anchors = [...document.querySelectorAll("a[href]")];
                    const items = [];
                    for (const a of anchors) {
                        const href = toAbs(a.getAttribute("href") || "");
                        if (!href || !matchesStore(href)) continue;
                        const scope = a.closest("article,li,div") || a;
                        const blockText = (scope.innerText || "").replace(/\s+/g, " ").trim();
                        const title = getTitle(a);
                        const score = scoreText(title) + scoreText(blockText);
                        if (score <= 0) continue;
                        items.push({ href, title, score, textSize: blockText.length });
                    }
                    items.sort((a, b) => b.score - a.score || a.textSize - b.textSize);
                    return items.slice(0, 5);
                }
                """,
                {"store": store, "query": query},
            )
            for item in data or []:
                href = item.get("href")
                if href:
                    return href
            return None
        finally:
            await context.close()

    async def fetch_product(self, store: str, url: str, source: str) -> Offer:
        context = await self._new_context()
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)
            data = await self._extract_product_data(page)
            title = clean_text(data.get("title"))
            price = normalize_price(data.get("price")) or self._best_price_from_candidates(data.get("priceCandidates", []))
            final_url = page.url or url
            if not title and not price:
                return Offer(store=store, title=None, price_rub=None, url=final_url, source=source, error="не удалось распознать карточку товара")
            return Offer(store=store, title=title, price_rub=price, url=final_url, source=source, error=None)
        except Exception as e:
            return Offer(store=store, title=None, price_rub=None, url=url, source=source, error=f"{type(e).__name__}: {e}")
        finally:
            await context.close()

    def _best_price_from_candidates(self, values: Iterable[Any]) -> int | None:
        prices = [normalize_price(v) for v in values]
        prices = [p for p in prices if p is not None and p > 0]
        if not prices:
            return None
        return min(prices)

    async def _extract_product_data(self, page: Page) -> dict[str, Any]:
        return await page.evaluate(
            """
            () => {
                const txt = (v) => (v || "").replace(/\s+/g, " ").trim();
                const parseJsonSafe = (value) => {
                    try { return JSON.parse(value); } catch { return null; }
                };
                const flatten = (node, out = []) => {
                    if (!node) return out;
                    if (Array.isArray(node)) {
                        for (const x of node) flatten(x, out);
                        return out;
                    }
                    out.push(node);
                    for (const key of Object.keys(node)) {
                        const value = node[key];
                        if (value && typeof value === "object") flatten(value, out);
                    }
                    return out;
                };
                const jsonldNodes = [];
                for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
                    const parsed = parseJsonSafe(s.textContent || "");
                    if (parsed) jsonldNodes.push(parsed);
                }
                const flat = flatten(jsonldNodes);
                const titles = [];
                const priceCandidates = [];
                for (const node of flat) {
                    if (node && typeof node === "object") {
                        if (typeof node.name === "string") titles.push(node.name);
                        if (node.offers) {
                            const offers = Array.isArray(node.offers) ? node.offers : [node.offers];
                            for (const offer of offers) {
                                if (!offer || typeof offer !== "object") continue;
                                if (offer.price !== undefined) priceCandidates.push(offer.price);
                                if (offer.lowPrice !== undefined) priceCandidates.push(offer.lowPrice);
                            }
                        }
                        if (node.price !== undefined) priceCandidates.push(node.price);
                        if (node.lowPrice !== undefined) priceCandidates.push(node.lowPrice);
                    }
                }
                const metaPrice =
                    document.querySelector('meta[property="product:price:amount"]')?.content
                    || document.querySelector('meta[itemprop="price"]')?.content
                    || document.querySelector('meta[name="price"]')?.content;
                if (metaPrice) priceCandidates.push(metaPrice);
                const metaTitle =
                    document.querySelector('meta[property="og:title"]')?.content
                    || document.querySelector('meta[name="twitter:title"]')?.content;
                const h1 = txt(document.querySelector("h1")?.textContent);
                const selectorCandidates = [
                    '[data-widget*="webPrice"]',
                    '[data-widget*="price"]',
                    '[class*="price"]',
                    '[data-testid*="price"]',
                    '[itemprop="price"]'
                ];
                for (const sel of selectorCandidates) {
                    for (const el of document.querySelectorAll(sel)) {
                        const v = txt(el.textContent);
                        if (v) priceCandidates.push(v);
                    }
                }
                const bodyText = txt(document.body?.innerText || "");
                const bodyPriceMatches = bodyText.match(/(\d{1,3}(?:[ \u00A0]\d{3})+|\d+)(?:[.,]\d+)?\s*(?:₽|руб)/gi) || [];
                priceCandidates.push(...bodyPriceMatches.slice(0, 30));
                const title = h1 || metaTitle || titles.find(Boolean) || null;
                return { title, price: metaPrice || null, priceCandidates };
            }
            """
        )

SCRAPER: Scraper | None = None
router = Router()

@router.message(Command("start"))
async def start_handler(message: Message) -> None:
    await message.answer(
        "Привет. Я сравниваю цены на технику в DNS, Ozon и WB.\n\n"
        "Команды:\n"
        "/compare <запрос> — искать товар по названию\n"
        "/check <url1> <url2> ... — сравнить конкретные карточки\n\n"
        "Пример:\n"
        "/compare iphone 16 128\n"
        "/check https://www.dns-shop.ru/... https://www.ozon.ru/... https://www.wildberries.ru/..."
    )

@router.message(Command("compare"))
async def compare_handler(message: Message, command: CommandObject) -> None:
    global SCRAPER
    query = clean_text(command.args)
    if not query:
        await message.answer("Напиши так: /compare <название товара>")
        return
    if SCRAPER is None:
        await message.answer("Скрапер ещё не запущен.")
        return
    status = await message.answer(f"Ищу: {query}")
    offers = await SCRAPER.compare_by_query(query)
    lines = [f"Запрос: {query}", ""]
    lines.extend(format_offer(o) for o in offers)
    best = winner_text(offers)
    if best:
        lines.extend(["", best])
    lines.extend(["", "Подсказка: для точного сравнения лучше использовать /check с прямыми ссылками на карточки."])
    await status.edit_text("\n".join(lines), disable_web_page_preview=True)

@router.message(Command("check"))
async def check_handler(message: Message, command: CommandObject) -> None:
    global SCRAPER
    raw = clean_text(command.args)
    if not raw:
        await message.answer("Напиши так: /check <url1> <url2> ...")
        return
    if SCRAPER is None:
        await message.answer("Скрапер ещё не запущен.")
        return
    urls = re.findall(r"https?://\S+", raw)
    if not urls:
        await message.answer("Я не нашёл ссылок. Нужны прямые URL карточек DNS, Ozon или WB.")
        return
    status = await message.answer("Проверяю карточки...")
    offers = await SCRAPER.compare_by_urls(urls)
    lines = ["Сравнение карточек", ""]
    lines.extend(format_offer(o) for o in offers)
    best = winner_text(offers)
    if best:
        lines.extend(["", best])
    await status.edit_text("\n".join(lines), disable_web_page_preview=True)

@router.message(F.text)
async def plain_text_handler(message: Message) -> None:
    global SCRAPER
    query = clean_text(message.text)
    if not query:
        return
    if SCRAPER is None:
        await message.answer("Скрапер ещё не запущен.")
        return
    status = await message.answer(f"Ищу: {query}")
    offers = await SCRAPER.compare_by_query(query)
    lines = [f"Запрос: {query}", ""]
    lines.extend(format_offer(o) for o in offers)
    best = winner_text(offers)
    if best:
        lines.extend(["", best])
    lines.extend(["", "Для максимально точного результата можно прислать три прямые ссылки одной модельной позиции через /check."])
    await status.edit_text("\n".join(lines), disable_web_page_preview=True)

async def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in environment variables")
    global SCRAPER
    SCRAPER = Scraper()
    await SCRAPER.start()
    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        await SCRAPER.stop()

if __name__ == "__main__":
    asyncio.run(main())
