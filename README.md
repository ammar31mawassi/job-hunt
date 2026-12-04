# Job Hunt

An hourly, local search for Israeli software internships, student positions and junior roles. Job Hunt checks public listings and employer feeds, reviews eligibility against your verified candidate facts, and asks Evidence CV to prepare a tailored PDF for each match. Each match email includes the posting's experience and GPA criteria, numbered requirements with evidence ratings, the final fit score, the job link and an attached PDF.

## Start on Windows

Install Git and Docker Desktop, then run the setup script from the Job Hunt checkout in PowerShell. It prepares a sibling [Evidence CV](https://github.com/ammar31mawassi/evidence-cv) checkout. Use `-CvRoot` to point to an existing checkout elsewhere. See the [setup and operator handoff](docs/getting-started.md) for profile approval, optional Gmail setup and troubleshooting.

```powershell
.\setup.ps1
# On a fresh setup, edit your private Evidence CV profile and projects, then run:
.\setup.ps1 -ApproveProfile
# Open a new PowerShell session.
job-hunt -Status
```

The command starts the shared Evidence CV worker and Ollama, starts a dedicated n8n instance on `http://127.0.0.1:5684`, publishes the workflow and queues a search. n8n searches at the start of each hour in Asia/Jerusalem and advances the queue every two minutes. Docker keeps the services running after the terminal closes. The computer needs to be awake with Docker running. Launching `job-hunt` after downtime queues a fresh search.

### Preferences and controls

The launcher creates ignored `private/preferences.json` in preview mode. Edit it to set the sender, recipient, age window, role ranking, additional source feeds and LinkedIn alert intake. The system also reads Evidence CV's private employer blacklist. Set up the existing Gmail App Password in Evidence CV before enabling SMTP. LinkedIn intake reads recent job-alert messages through Gmail IMAP in read-only mode. It extracts the employer and the clickable posting's job ID. Unresolved leads are retried within the configured age window.

```powershell
job-hunt -Doctor                      # Check model, approved evidence and mail setup
job-hunt -Scan                        # Queue a search now
job-hunt -Process                     # Advance the queue now
job-hunt -Prepare 42                  # Request a CV packet for the job number in a review email
job-hunt -Status                      # Read a short summary of scans, the queue and email
(job-hunt -StatusRaw).jobs            # Read detailed decisions, fit, reasons and CV filenames
(job-hunt -StatusRaw).sources         # Read source counts, failures and cooldowns
(job-hunt -StatusRaw).hireme_unreadable # Read HireMe links waiting for a full posting
(job-hunt -StatusRaw).deliveries      # Read Gmail acceptance or uncertain sends
job-hunt -BlockCompany 'Example Co'   # Add an employer alias privately
job-hunt -Dismiss 42                  # Suppress this posting and its role fingerprint
job-hunt -EnableEmail                 # Enable delivery to the configured recipient
job-hunt -DisableEmail                # Switch to preview mode
job-hunt -Stop                        # Stop the Job Hunt services
```

CV files remain in Evidence CV's local `output/`. Applications stay under your control. Failed PDF generation stays in the local queue with a retry time.

Set `hireme_alerts` to `true` in the private preferences to include HireMeTech match digests. Job Hunt reads the digest in Gmail, removes tracking from the job links locally, and checks each lead against the full listing or a corroborating employer listing. The digest's fit score is ignored. Leads awaiting a readable posting are retried within the configured age window.

Set `send_review_email` to `true` with email enabled to get a review digest for current postings on hold that meet `minimum_review_fit`. The digest includes the fit score, job link, and requirements that need your input. Each role gets one review notice. Run `job-hunt -Prepare` with the job number from the email to request an application packet. Job Hunt rechecks the posting and still flags unresolved requirements in the packet. Open the original posting to submit your application.

Use `confirmed_gpa_floor` in the private preferences to confirm that a minimum GPA at or below that value on a 100-point scale is within your range. Other eligibility conditions still apply.

### Experience shortlist

Set `professional_experience_years` to your actual years of professional experience in `private/preferences.json`. Decimals are supported. Job Hunt checks the minimum stated in each mandatory experience requirement. A range of `0–1 years` accepts zero years, and preferred experience stays optional.

If you fall short and both local reviewers agree that an approved project demonstrates the relevant work, Job Hunt shortlists the role for review. The review shows the posting's actual requirement, your actual years, and the project evidence. Check with the employer about accepting project work before submitting. The normal review email fit threshold still applies.

`max_project_experience_gap_years` defaults to `null`. This allows at least one year, or one third of your professional years rounded up, whichever is larger. At zero years that means a one-year minimum can reach review and a two-year minimum stays filtered. At five years a seven-year minimum can reach review. Set an explicit value to choose your own limit or `0` to turn off the exception. Unquantified mandatory experience remains filtered. Set `allow_senior_roles` to `true` to consider senior individual-contributor roles from configured sources. Other eligibility filters and source coverage still apply.

Keep the latest academic grade sheet at `private/grade-sheet.pdf`. When a posting asks for a transcript, Job Hunt includes it in that match email. When the posting asks for one file, the validated CV comes first and the transcript follows in the same PDF. A missing or unreadable required grade sheet keeps the match in the delivery queue. Replace the local PDF when the university issues an updated copy.

The private `graduation_by_semesters` setting maps confirmed semester counts to expected graduation months in `YYYY-MM` form. Approve those months in the in-progress education entry's `expected_graduation_options` in Evidence CV, then reseal the local profile. Build the Evidence CV worker with support for the optional `expected_graduation` request before using this setting. The digest flags completed-bachelor's postings considered under `consider_completed_bachelors` and eligible remote listings whose country the employer should confirm.

## How jobs reach the inbox

```mermaid
flowchart LR
  S["Hourly n8n search"] --> A["Public boards, ATS feeds and LinkedIn alert leads"]
  A --> Q["SQLite queue and delivery history"]
  Q --> G["Experience, location, recency and employer rules"]
  G --> R["Ollama evidence reviewer"]
  R --> C["Independent Ollama critic"]
  C -->|Qualified| P["Evidence CV PDF and audit"]
  C -->|Held| H["Gmail with requirements to confirm"]
  P --> V["Recheck criteria, posting and PDF hash"]
  V --> E["Gmail with attached CV"]
```

- **Discovery** reads [Goozali](https://jobs.goozali.com/entry-level-tech-jobs-israel), [Drushim](https://www.drushim.co.il/), [MisroTech](https://misrotech.com/en/for/students), [Amazon Jobs](https://www.amazon.jobs/), multiple [Freehire](https://freehire.me/) queries, and selected Greenhouse, Ashby and SmartRecruiters feeds including Wix. It can verify individual Workday postings through their public job detail endpoints. `sources.json` defines the default coverage. Additional Greenhouse, Lever, Ashby and SmartRecruiters company boards use the same configuration format.
- **Screening** applies employer, geography, recency, seniority and experience rules. The evidence reviewer and critic receive source excerpts and verified evidence IDs. The local review queue includes unresolved conditions and roles shortlisted with strong project evidence. Fit describes evidence relevance and priorities. The default posting age window is 14 days, and active undated listings display their date as unavailable.
- **Preparation** calls the existing Evidence CV API with the reviewed description. It waits for the worker's validated PDF and checks its audit hash before attachment. The candidate evidence bank and model inference stay local.
- **Delivery** remembers job URLs, provider aliases and employer/title fingerprints across reruns. It imports prior deliveries and recorded outcomes from Evidence CV. A Gmail acceptance with an interrupted confirmation remains reserved to prevent automatic repeats. Use the displayed message ID or the local `delivery-*.eml` to check the inbox.
- **Source recovery** uses bounded requests, per-host spacing, HTML robots rules, partial detail failure reporting and per-source backoff. Once a posting fails verification three times, it appears as `unverified` and gets a daily retry while the source still lists it. A changed posting goes back into the review queue. LinkedIn alerts can resolve to an independent posting from a configured source or to the same job ID in the [Freehire catalogue](https://freehire.me/docs/api). LinkedIn-ID matches must have a complete description and a catalogue confirmation from the last three days. Job Hunt rechecks the catalogue before delivery and keeps the original posting URL as the application link. Optional [Firecrawl Search](https://docs.firecrawl.dev/features/search) looks for additional employer postings when an API key is configured in `.env`.

## Verification

```powershell
docker compose exec -T hunter python -m unittest discover -s tests -v
```

The [research notes](docs/research.md) compare the upstream repositories, their operational tradeoffs and the parts that influenced this workflow.
The [local reader research](docs/reader-research.md) explains how Job Hunt checks structured data against the visible posting and handles incomplete listings.
The [job API comparison](docs/job-apis.md) covers free employer feeds, remote job boards and hosted renderers for an Israel-focused search.
The [discovery and local model guide](docs/discovery-and-models.md) covers Secret Hunter, optional Qwen 4 reviews for borderline jobs, and Magnitude screening.
