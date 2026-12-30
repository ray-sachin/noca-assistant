# NOCA Assistant

An experimental Windows voice assistant integrating the official Freefall planner/native Windows client, an independent multi-provider key router, and an optional NVIDIA NOCA controller adapter. Independent project; not affiliated with NVIDIA or OpenAI.

## Run on Windows

Requires Python 3.12+ with Tk, Git, uv, Rust and the MSVC build tools. From the repository root:

```powershell
./scripts/setup.ps1
Copy-Item .env.example .env
Copy-Item config.example.json config.local.json
# Edit .env locally with your keys; verify model access in your provider dashboard.
./.venv/Scripts/python.exe -m noca_assistant doctor
./.venv/Scripts/python.exe -m noca_assistant demo
./.venv/Scripts/python.exe -m noca_assistant ui
```

The window accepts typed tasks or opt-in Windows speech recognition. Choose an application executable name such as `notepad`. Dry run plans without posting input; Background operates only within the selected application. Every real run asks before sharing the app's screen and accessible text. Stop cancels the task; earlier changes may remain. Speech depends on an installed Windows recognizer and microphone permissions.

## Providers

Gemini and NVIDIA examples use environment variable references. Select models currently available to your account; these examples are not a promise of account access or accuracy. Compatible providers can be added with `kind: "openai"` and their HTTPS base URL. Screenshot tasks require a vision model. The router defaults to primary/fallback; `round-robin` rotates candidates. Shared project/account quotas, Retry-After, failed credentials, request budgets and cancellation are handled explicitly. Responses are buffered before execution to prevent partial-plan replay. In-flight HTTP calls stop at response or timeout.

Selected [Gemini models have a free tier](https://aistudio.google.com/docs/pricing), subject to quotas and data-use terms. NVIDIA availability and limits depend on the [API Catalog](https://build.nvidia.com/). Other candidates include [Groq](https://console.groq.com/docs/rate-limits), [OpenRouter free models](https://openrouter.ai/docs/api_reference/limits) and [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/platform/pricing/). Free access is limited and can change. Key rotation does not increase a project's quota. Review provider data policies before sharing sensitive screens.

## Boundaries and current status

- Native execution and planning use pinned upstream Freefall. Headless Windows Drive mode is unsupported; sensitive confirmation requests are denied by that client. This release cannot perform every desktop task.
- `noca_assistant.engines.NocaController` supports verified loopback HTTPS, application-bound state and explicitly confirmed semantic actions against a separately configured NVIDIA NOCA computer controller. It is an optional adapter, not yet integrated into the voice planner loop.
- No provider keys are passed to desktop or speech subprocesses. The temporary provider bridge requires a fresh token and rejects browser origins. No public listening interfaces are enabled.
- No raw audio recordings or session logs are enabled by this wrapper. Upstream components may keep local runtime metadata. `.env` is plaintext local storage: Git exclusion prevents accidental publication, not local malware access.
- Do not run as Administrator. Screen content is untrusted; desktop agents and prompt injection remain a risk. Safety gates are not a guarantee against all attacks.
- Dependency audit: upstream pins Pillow 13.0.0, affected by [GHSA-rr9w-vmjp-9cg9](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9). The advisory lists 13.1.0 as fixed, but that version was unavailable from the package index during setup. No ImageMath use was found in this wrapper or pinned Freefall source; this is an unresolved dependency finding, not a clean security audit.
- Live provider, microphone and real desktop task validation require interactive testing. This is a development preview, not a finished Skydive replacement.

Run offline checks with `python -m unittest discover -s tests -v` after installation. `npm run check:privacy -- --staged` checks the public index. Public code is MIT; upstream components retain their own licenses and authorship. See [third-party notices](THIRD-PARTY-NOTICES.md).
