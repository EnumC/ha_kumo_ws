# Contributing

Thanks for helping improve this integration. This guide covers how to propose a change, how to test it, and what a pull request needs before it can be merged.

## Before you start

- Open an issue before you work on a feature or a change in behavior, so the approach can be agreed on first. Small, obvious fixes can go straight to a pull request.
- Report bugs with the bug report form and attach a [debug log](https://www.home-assistant.io/docs/configuration/troubleshooting/#enabling-debug-logging). Many problems depend on the hardware and network, and the log is often the only way to find the cause.

## Development setup

You need [uv](https://docs.astral.sh/uv/). This command installs Python 3.14 if it is missing, along with Home Assistant and the test tools:

```bash
uv sync --group dev
```

To try a change, copy `custom_components/ha_kumo_ws` into the `custom_components` folder of your Home Assistant configuration and restart Home Assistant.

The script `scripts/dump_adapter_passwords.py` signs in to Kumo Cloud. It asks for your login, or you can copy `.env.sample` to `.env`, fill it in and pass it with `uv run --env-file .env`. Git ignores `.env`. Nothing else in the repo needs it.

## Checks

Run these from the root of the repo before you open a pull request. All four must pass.

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy custom_components/ha_kumo_ws
uv run pytest
```

## Tests

- Add or update tests when you change behavior. A bug fix needs a test that fails without the fix.
- Tests for the integration are in `tests/ha/`, and tests for the client library are in `tests/pykumo2/`.
- Tests use the fakes in those folders. They must not contact Kumo Cloud or a real unit.

## Testing in Home Assistant

Run your change in a live Home Assistant instance with real units, and say in the pull request what you tested. If you do not have the hardware or cannot trigger the problem, say so and explain what you simulated instead.

## Private data

Never push personal or identifying information. This applies to tests, fixtures, logs, screenshots, commit messages and pull request descriptions. It includes:

- serial numbers and MAC addresses
- email addresses, passwords and tokens
- local unit credentials, including the contents of `kumo_cache.json`
- site, room and device names or IDs, and public IP addresses

In tests, replace these values with explicit placeholders such as `REDACTED_SERIAL_1`, `redacted@example.com` and `REDACTED_PASSWORD`. If a value must have a valid format, such as a MAC address or a key, use an obvious dummy like `00:11:22:33:44:55`. Do not paste a response captured from your own account or unit without replacing these values, including room and site names.

If you push a password or token by mistake, change it right away. Deleting the commit does not reliably remove it from GitHub.

## Code

- `custom_components/ha_kumo_ws/pykumo2/` is a standalone client library and must not import Home Assistant.
- Keep comments for protocol quirks and safety reasons that the code cannot show.
- Do not change the version in `manifest.json`. It is updated when a release is made.

## Pull requests

- Keep each pull request to one fix or one feature. Group dependency updates in one pull request and CI changes in another.
- Change only what the issue needs, and leave out unrelated cleanup.
- Squash your commits, link the issue, and keep the description short.

## AI-assisted changes

You may use AI tools, but you must disclose how you used them. Fill in the "AI use" section of the pull request template. Name the tools and, for each area below, write how much of the work AI did:

- **None**: AI was not used.
- **Partly**: You did most of the work, and AI helped with some of it.
- **Mostly**: AI did most of the work, and you directed and reviewed it.

| Area | What it covers |
| --- | --- |
| Research and debugging | Finding the cause, reading logs or planning the approach |
| Code | Writing or changing the integration or library |
| Tests | Writing or changing automated tests |
| Testing | Running the change and checking the results, including in Home Assistant |
| Code review | Reviewing the change before you opened the pull request |
| Pull request text | Writing the description and replies to review comments |

If AI use changes after you open the pull request, update the section. Disclosing AI use does not count against your pull request.

Review and understand everything AI generates, and remove changes the issue does not need. An AI review does not replace your own. Open the pull request yourself, and do not let an agent open pull requests on its own.
