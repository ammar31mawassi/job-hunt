# Free job sources for an Israel-focused search

Checked on 3 December 2026. Coverage matters more than raw listing counts. Employer feeds provide original posting text and stable job IDs. Aggregators can discover roles across companies and can also return a preview or an older revision.

| Source | Free access | Current fit |
|---|---|---|
| [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html) | Public GET endpoints, no key | First choice for known employers. Added [Cato Networks](https://www.catonetworks.com/careers/), [Orca Security](https://orca.security/about/careers/) and [BigID](https://bigid.com/company/careers/) after checking their live feeds. |
| [Ashby Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api) and [Lever Postings API](https://github.com/Lever/postings-api) | Public employer-specific feeds, no key | Already supported. Expand with employers whose careers pages identify the same board. |
| [Himalayas](https://himalayas.app/api) | Free JSON, no key for testing. An optional free key increases limits. | The `IL` search worked and includes worldwide listings. The internship query returned 18 listings across occupations. A pilot should measure Israeli software coverage and preserve required source credit and the original application link. |
| [Arbeitnow](https://www.arbeitnow.com/blog/job-board-api) | Public JSON, no key | The first live page returned 300 rows, mainly aimed at Europe. Lower priority for Israeli on-site jobs. |
| [Remotive](https://remotive.com/remote-jobs/api) | Free public remote feed with a 24-hour delay and attribution rules | Lower priority for hourly searches. Useful only where the posting permits applicants working from Israel. |
| [Headcount Labs](https://headcountlabs.com/developers/) | Free allowance with an API key | The provider's [pricing](https://headcountlabs.com/pricing/) and developer pages showed different free quotas. Verify the dashboard quota and test Israel coverage before wiring up a key. |
| [ZenRows](https://www.zenrows.com/pricing) | Free account and API key, with 5,000 credits per month at the time of review | A fetch and rendering service. Its [LinkedIn search example](https://www.zenrows.com/scrape/linkedin-jobs) returns cards, with full descriptions fetched separately. Consider a capped pilot for permitted public employer pages that need rendering. |
| [LinkedIn Job Posting API](https://learn.microsoft.com/en-us/linkedin/talent/job-postings/api/overview) | Approved partner access | For publishing jobs to LinkedIn. The workflow uses alerts and checks exact job IDs against the catalogue or employer source. [LinkedIn's automation policy](https://www.linkedin.com/help/linkedin/answer/a1341387/prohibited-software-and-extensions) |

## Next improvements

1. Save each extracted requirement with its exact source quote, URL, fetch time and section. Show the source beside the requirement in the review email.
2. Extend regression tests with saved synthetic equivalents of real extraction failures. Track missing requirements, required versus preferred mistakes, and false closure detection.
3. Pilot a new feed against the existing queue. Count distinct, recent, eligible roles and verify a sample against employer postings before enabling hourly use.
