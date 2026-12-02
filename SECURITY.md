# Security & Code Signing Policy

## Code Signing Policy

Free code signing is provided by [SignPath.io](https://signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

### Roles & Responsibilities

- **Authors / Committers**: Repository maintainers (`dolele092-source`)
- **Reviewers / Approvers**: Repository maintainers (`dolele092-source`)

### Build & Signing Process

- All release binaries (`BattleNetLoginSwitcher.exe`) are built automatically from this public repository using GitHub Actions (`.github/workflows/build-and-release.yml`) on clean `windows-latest` runners.
- Only verified CI build artifacts that pass the automated test suite (`pytest`) and `--smoke-test` are submitted to SignPath for signing and published to GitHub Releases.

### Privacy Policy

This program will not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it.

- All saved Battle.net credentials, spreadsheet passwords, and session registry snapshots are encrypted locally using Windows DPAPI (`CryptProtectData`) and stored solely on the user's machine under `%LOCALAPPDATA%\BattleNetSwitcher`.
- Diagnostic logs (`app.log`) never record passwords or plaintext credentials.

## Reporting a Vulnerability

Please report security issues privately through GitHub Security Advisories or by opening an issue if non-sensitive.
