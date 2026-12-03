# Set up and run Job Hunt on Windows

Job Hunt defaults to Israeli software internships, student positions and junior roles. Set your actual professional experience in `private/preferences.json` to personalize its screening. The first run uses preview mode. You can inspect matches before enabling Gmail.

## First run

1. Install [Git for Windows](https://git-scm.com/install/windows) and [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/). Start Docker Desktop with Linux containers and open PowerShell.
2. Clone Job Hunt into a location where you can keep a sibling `evidence-cv` folder. You can also open a copy you already downloaded.

   ```powershell
   git clone https://github.com/ammar31mawassi/job-hunt.git
   cd job-hunt
   .\setup.ps1
   ```

3. In the sibling `evidence-cv/private` folder, edit `profile.json` and `projects.json`. Replace the fictional details with your own education, skills and projects. Describe what you personally built and keep the evidence for those claims. Set each project's `approved` flag to `true` once you've verified it. The Evidence CV guide includes an optional prompt for a coding agent. [Evidence CV onboarding guide](https://github.com/ammar31mawassi/evidence-cv#quick-start-with-codex-or-claude)
4. Review both files, then approve them and start the search. The installer pulls the local model if it is missing. The first build and model download can take a while.

   ```powershell
   .\setup.ps1 -ApproveProfile
   ```

If you already have a sealed Evidence CV profile, setup reuses it. For a checkout elsewhere, pass `-CvRoot 'C:\path\to\evidence-cv'` on both setup commands. Open a new PowerShell window to use `job-hunt`. In the original window, use `.\job-hunt.ps1 -Status`.

## Check results and resume

| Command | What it does |
|---|---|
| `job-hunt -Status` | Shows the latest scan, the review queue, CV preparation and email delivery. |
| `job-hunt -Doctor` | Checks the approved profile, local models, sources and configured mail. |
| `job-hunt -Scan` | Queues a scan now. It runs in the background. |
| `job-hunt -Prepare 42` | Rechecks a job selected for review and requests a CV packet. Use the displayed job number. |
| `job-hunt -Stop` | Stops the Job Hunt containers while preserving local queue and delivery history. |
| `job-hunt` | Starts or resumes Job Hunt and queues a fresh scan. |

Keep the PC awake and Docker running for the hourly scan. After shutdown, enter `job-hunt` again. SQLite retains pending jobs and delivery history. CV PDFs are written to `evidence-cv/output/`. Review the packet and submit the application yourself through the original job link.

## Optional Gmail setup

1. Copy `evidence-cv/examples/search.example.json` to `evidence-cv/private/search.json` if it is missing. Keep `enabled` set to `false` in that file for a new Job Hunt setup. The Evidence CV credential helper uses it to save the sender and recipient.
2. Run `..\evidence-cv\configure-gmail.ps1` from Job Hunt and follow its App Password prompts. Use the path to your Evidence CV checkout if it lives elsewhere.
3. Edit `job-hunt/private/preferences.json`. Set `mail.sender` to the Gmail address authorized in step 2 and `mail.recipient` to your own address. Set `send_review_email` to `true` for review notices. `linkedin_alerts` and `hireme_alerts` optionally read supported alert messages from that Gmail inbox.
4. Run `job-hunt -EnableEmail` and then `job-hunt -Doctor`. If the check fails, use `job-hunt -DisableEmail` while fixing the settings.

You can tune preferences, add employers to your exclusion list and place an optional transcript at `job-hunt/private/grade-sheet.pdf`. Both repositories ignore their private folders. The Evidence CV profile approval needs to be renewed after editing either evidence file. Run setup with `-ApproveProfile` again after reviewing the edits.

A role may appear under **Experience fit** if an approved project directly supports the work and the stated experience minimum is within your configured gap. Open the posting and check whether the employer will consider project evidence. [Experience shortlist settings](../README.md#experience-shortlist)

## Troubleshooting

- **`job-hunt` is missing.** Open a fresh PowerShell session or run `./job-hunt.ps1` from the checkout. If PowerShell reports a script policy error, check your Windows or organization policy.
- **Setup needs approval.** Edit both private profile files and rerun setup with `-ApproveProfile`. If validation fails, fix the field reported by Evidence CV and review your changes before approving.
- **The queue looks empty.** `job-hunt -Status` shows whether a scan is active and how many roles passed the initial rules. A source can be empty or on cooldown. Incomplete listings remain leads or unverified jobs until the posting can be checked.
- **A match has no email yet.** Check that email is enabled and `job-hunt -Doctor` succeeds. Read the queue status for CV preparation, transcript requirements or delivery issues.
- **Docker services cannot start.** Check whether ports 8012, 8024, 5684 and 11436 are in use, and whether Docker Desktop is running Linux containers. For Job Hunt startup logs, run `docker compose logs hunter n8n` from the Job Hunt checkout after `.env` has been created.
