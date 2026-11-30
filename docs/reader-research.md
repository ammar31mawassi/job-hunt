# Local posting reader research

The GitHub star counts below are rounded and were checked on 30 November 2026. The review covered the project READMEs and the linked source or design notes. Job Hunt uses the design ideas with its existing Python dependencies.

| Project | Stars | What applies to job postings |
|---|---:|---|
| [Scrapy](https://github.com/scrapy/scrapy/blob/master/scrapy/extensions/throttle.py) | 65.7k | Adaptive per-host throttling supports keeping the existing cooldowns when extraction fails. |
| [Crawlee](https://github.com/apify/crawlee/blob/master/packages/basic-crawler/src/internals/basic-crawler.ts) | 26.6k | Separate request failures from exhausted retries. Job Hunt can retain a lead and retry its verification without scoring it. |
| [Playwright](https://github.com/microsoft/playwright/blob/main/docs/src/navigations.md) | 101.4k | Page navigation can finish before the useful content is present. A browser fallback should wait for the posting itself. |
| [Puppeteer](https://github.com/puppeteer/puppeteer/blob/main/packages/puppeteer-core/src/api/Frame.ts) | 95.9k | Navigation can return an HTTP response for a missing page. Inspect status and job-specific content separately. |
| [Firecrawl](https://github.com/firecrawl/firecrawl/blob/main/apps/local/src/scrape.rs) | 213.6k | Plain fetch and local rendering are separate recovery paths. A successful fetch can still return an incomplete page shell. |
| [Mozilla Readability](https://github.com/mozilla/readability/blob/main/Readability.js) | 11.6k | Keep the body distinct from navigation and related content. A general article cleaner can drop application instructions. |
| [Trafilatura](https://github.com/adbar/trafilatura/blob/master/trafilatura/external.py) | 7.3k | Compare extraction candidates. Job Hunt compares qualification evidence and application instructions from structured data and the visible posting. |
| [Newspaper3k](https://github.com/codelucas/newspaper/blob/master/newspaper/article.py) | 15.2k | Extract metadata and body separately. The role title and employer do not establish that the description is complete. |
| [Jina Reader](https://github.com/jina-ai/reader/blob/main/src/services/puppeteer.ts) | 12.3k | Keep a page snapshot and wait for a specific selector. This informs a possible browser fallback if a source requires rendering. |
| [Crawl4AI](https://github.com/unclecode/crawl4ai/blob/main/crawl4ai/async_webcrawler.py) | 88.2k | Keep fetching, caching and extraction distinct. Compare the original structured data with visible requirements before reducing it to review text. |
| [Colly](https://github.com/gocolly/colly/blob/master/colly.go) | 25.6k | Domain checks, robots rules and request budgets matter even when several extraction methods are available. |

Job Hunt compares JSON-LD against the relevant visible section from the same fetch when available. It resolves supported employer URLs through their published applicant tracking system first. HireMe pages remain discovery leads because even their readable public previews can omit qualifications. An incomplete posting is saved as unverified and stays out of fit scoring, CV preparation and delivery until verification succeeds.

Running two independent crawlers on every listing would repeat network requests. It can also retrieve the same truncated representation twice. A second fetch is most useful for a specific failure, such as a missing requirements section on a public employer page. The separate Firecrawl Local trial showed this with HireMe job text that omitted Team8's academic conditions and Riverside's grade-sheet instruction.
