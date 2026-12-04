# Secret Hunter and local model options

## Secret Hunter and employer verification

Job Hunt reads the public [student software](https://secrethunter.io/jobs/role/student-software?lang=en) and [junior software](https://secrethunter.io/jobs/role/junior-software?lang=en) categories from Secret Hunter. The local Playwright browser opens those categories read-only in a fresh session. It uses public cards to discover titles and employers. A card goes through regular screening once Job Hunt finds a matching posting from a current monitored source or verifies the visible application link against an employer posting. Premium cards can remain discovery leads while the employer link is unknown.

Job Hunt limits job-detail checks per scan and remembers which links it tried. The status command reports the count of public cards and newly linked postings. Set `secret_hunter` to `false` in `private/preferences.json` to skip this source.

The default sources also include [Cover’s careers page](https://www.cover.co.il/careers/), the [BeyondTrust Greenhouse board](https://job-boards.greenhouse.io/beyondtrust), and the [Novidea Ashby board](https://jobs.ashbyhq.com/novidea). They go through the existing source, age, location, and fit checks. Reading the official page lets Job Hunt verify Cover roles without needing details from Secret Hunter.

## Optional Magnitude screening

[Magnitude](https://github.com/magnitudedev/magnitude) runs models locally and serves an OpenAI-compatible HTTP API. Job Hunt can use it for the screening reviewer and critic. Ollama remains the default, and the Evidence CV worker uses its existing Ollama setup for CV generation.

1. Start the Magnitude desktop or server app, or run its [official Docker image](https://github.com/magnitudedev/magnitude/blob/main/docs/installation/docker.mdx) on the `evidence-cv_default` network with container name `magnitude`. Install a chat model in Magnitude and find its exact ID at `/inference/v1/models`. Use Magnitude’s network key for requests from another container.
2. Add the following to Job Hunt’s ignored `.env` using your model ID and private key. The Docker example uses the `magnitude` container hostname. A Windows-host server reachable from Docker Desktop can use `http://host.docker.internal:10100/inference/v1` instead.

   ```dotenv
   HUNT_MODEL_PROVIDER=magnitude
   MAGNITUDE_URL=http://magnitude:10100/inference/v1
   MAGNITUDE_MODEL=your-installed-model-id
   MAGNITUDE_NETWORK_KEY=your-private-network-key
   ```

3. Run `job-hunt` to apply the configuration and `job-hunt -Doctor` to check model availability. Compare screening decisions before relying on a new model. Job Hunt validates the model’s JSON against the same schemas used for Ollama. An invalid response is retried and then treated as an assessment error.

Set `HUNT_MODEL_PROVIDER=ollama` and run `job-hunt` to switch screening back. The separate [Magnitude Browser Agent](https://github.com/magnitudedev/browser-agent) is a reference for browser automation. The category reader uses the Playwright dependency already shipped with Evidence CV.
