# Secret Hunter and local model options

## Optional Qwen 4 second look on Windows

Ollama screens every verified posting as usual. Qwen 4 reviews jobs at or above the configured `minimum_review_fit` that are on hold for eligibility or fit, or were rejected over a blocker the first two reviewers did not both identify. Strong-project shortlists already go to the candidate for review. Clear matches and deterministic exclusions skip Qwen 4. When Qwen 4 disputes a rejection, Job Hunt can send the posting for manual review with the quoted requirement. Review emails follow your existing preferences and deduplication rules.

1. Extract the [Windows x64 Vulkan build of llama.cpp b12977](https://github.com/ggml-org/llama.cpp/releases/tag/b12977) and download both [Unsloth `UD-IQ3_XXS` GGUF shards](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/main/UD-IQ3_XXS) to the same local folder. Allow about 29 GB of disk space for the model. The tested setup used a 32 GB PC with an RTX 4050 and a 16K context.
2. Create `private/qwen4.json` with your two absolute paths. Run `llama-server.exe --list-devices` from the extracted folder to choose `device`. Eight GPU layers worked on the tested machine.

   ```json
   {
     "executable": "C:/LocalModels/llama-vulkan/llama-server.exe",
     "model": "C:/LocalModels/Qwen4/Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf",
     "device": "Vulkan1",
     "gpu_layers": 8
   }
   ```

3. Generate a dedicated key with the PowerShell commands below. Set `QWEN4_CRITIC_KEY` in the ignored `.env` to the printed value. Run `job-hunt`, then check for `qwen4_second_look` set to `available` in `job-hunt -Doctor`.

   ```powershell
   $bytes = [byte[]]::new(32)
   $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
   try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
   [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
   ```

The launcher starts an authenticated loopback server, and `job-hunt -Stop` stops the instance it started. Qwen 4 releases model memory after two idle minutes and reloads for the next review. If it is unavailable during an assessment, Job Hunt uses the regular Ollama verdict. Clear `QWEN4_CRITIC_KEY` in `.env` to disable the feature, then restart Job Hunt. [llama.cpp idle behavior](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#sleeping-on-idle)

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
