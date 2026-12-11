# Potential issues and TODO

1. **Too few live tests, especially for web crawling.** Live coverage is a handful of real sites, one scenario and one scheduler loop. It doesn't stress:
   - deep pagination
   - large crawls near `max_pages_per_run`
   - many monitors running at once
   - slow or flaky hosts
   - long-running schedules
   - no live repairs
2. **Anti-bot bypass is limited.** Stealth browsers, Chrome TLS fingerprints, warm-up cookies and block cooldowns handle simple bot checks only. Currently fail:
   - CAPTCHAs, Cloudflare/Akamai challenges, aggressive fingerprinting
   - IP-blocks
3. **Logins expire with no refresh.** Credentials are hardcoded into parser scripts 
4. **No interaction during browser runs.** Browser-mode runs load each page as-is: no scrolling, clicking or "load more" during scheduled runs (`inspect_page` actions exist only for discovery)
5. **Documents and images: single-file storage only.**
   - Each document is one file under `attachments/<doc_id>/`, with no grouping (several files as one document), no versions, and no sizes beyond `max_document_size_mb`.
   - Scraped images aren't stored at all
6. **Secrets in plain text.** Cookies and tokens are hardcoded in `data/parsers/`. gitignored, but unencrypted
7. **Documents aren't searchable.** works well with smaller documents but assumes no large documents
8. **No model-swapping feature.**
    - Models are set per agent in `settings.yaml` and are all Claude
    - Prompts and skills are tuned for the current models
9. **No notifications feature yet**
10. **No UI feature either yet**