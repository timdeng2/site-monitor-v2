# test_rag_live.py

A small live eval of the DB agent answering questions with `read_document` and `search`.
- **Data:** fake documents and fake monitoring history.
- **Models:** the real Sonnet DB agent and the real local embedding model.
- **Checks:** each case checks that the answer names the right records **in the right order**.

## How to run

Run from the project root with the venv active. It needs `ANTHROPIC_API_KEY` in `.env`. It costs a few cents and takes about a minute.

```bash
pytest tests/test_rag_live.py -m live -s                 # all cases; -s prints each question, tools used, answer, tokens and cost
pytest tests/test_rag_live.py::[test_name] -m live -s    # one case
```

Questions go straight to the DB agent as `QUERY` requests, with no router call. The store is built once for the module. At the end, a line totals the questions, model calls, tokens, estimated cost and time.

## The fake world
- **`resume.pdf`.** A one-page PDF written by hand in the test, so no PDF library is needed: a Rust/PostgreSQL backend engineer, 6 years, earlier Go, remote only, not interested in C++, embedded, frontend or sales.
- **`apartment_wishlist.txt`:** exactly 2 bedrooms, under $3,000, pets allowed, within a 10-minute walk of a train or Muni stop.
- **Job board monitor, three runs** (10, 8 and 6 days ago):
  - "Rust Platform Engineer" appears only in the first run;
  - "Senior Rust Backend Engineer" and "Sales Representative" are new in the last run;
  - the rest is a mix: "Backend Engineer, Payments" (remote, mostly Go, some Rust), "Go Backend Engineer" (onsite Austin), C++, marketing, data, frontend, intern, DevOps.
- **Apartment monitor, one run, 8 listings:**
  - 3 fit: Sunset $2,400, Mission $2,750, Noe Valley $2,950;
  - the others each fail one criterion: Marina is over budget; Excelsior allows no pets; Outer Richmond is far from transit; Hayes Valley has 1 bedroom; the SoMa studio has 0.
  - Its run summary says the Sunset flat's rent dropped from $2,600 to $2,400.
- **Notes:**
  - a site caution: the careers API rate-limits at 60 requests per minute;
  - a monitor note: ignore internships.

## Tests
- `test_rank_jobs_against_resume_pdf`: "Rank the current job postings by how well they fit my resume, best first."
  - Senior Rust Backend Engineer comes before Backend Engineer, Payments.
  - Go Backend Engineer (onsite), C++, Marketing and Sales are not mentioned before them.
- `test_apartments_against_wishlist_cheapest_first`: "Which apartments fit my wishlist? List them cheapest first."
  - The order is Sunset, Mission, Noe Valley.
  - Marina, Excelsior, Outer Richmond and Hayes are not mentioned before the last fit.
- `test_job_that_disappeared`: "Was there ever a Rust job that is no longer listed? When was it last seen?" The answer names Rust Platform Engineer and the first run's date.
- `test_new_since_last_run_that_fits`: "What's new … since the last run that fits my resume?" Senior Rust Backend Engineer is the first job named. Older postings and the new Sales role aren't offered first.
- `test_notes_and_summaries`: the rate-limit note ("60") and the latest apartment summary ("$2,400") are found.
- `test_search_order_without_the_model`: search alone, no model call.
  - "memory-safe systems language backend" ranks Senior Rust Backend Engineer first.
  - With keywords only, the exact listing ID "SF-2046" finds the Excelsior house.

**On failures.** The model's wording varies, so a failure means "look at the printed answer". It isn't automatically a bug: check whether the tools found the right records (the `Tools:` line) before changing code.
