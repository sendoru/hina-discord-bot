# PR #665 browser evidence

Chromium 156.0.8078.4 at 900px viewport height with synthetic SQLite data.
The 320–420px captures use touch emulation. All measurements are CSS pixels.

- Before is the PR parent [df751d4c](https://github.com/sendoru/hina-discord-bot/commit/df751d4c).
- Received is [e7edcc7e](https://github.com/sendoru/hina-discord-bot/commit/e7edcc7e).
- After is [f4fa034f](https://github.com/sendoru/hina-discord-bot/commit/f4fa034f47a70b96267b81a36254cad7b50f60df).

[Before measurements](before/metrics.json) · [Received measurements](received/metrics.json) · [After measurements](after/metrics.json)

## Admin write

| Width | Navigation | Open menu | Closed audit | Open identifiers only | Sticky anchor |
| ---: | --- | --- | --- | --- | --- |
| 320 | [Before](before/admin-320-header.webp) · [After](after/admin-320-header.webp) | [Before](before/admin-320-menu.webp) · [After](after/admin-320-menu.webp) | [Before](before/admin-320-audit.webp) · [After](after/admin-320-audit.webp) | [After](after/admin-320-audit-228-open.webp) | [Before](before/admin-320-anchor.webp) · [After](after/admin-320-anchor.webp) |
| 360 | [Before](before/admin-360-header.webp) · [After](after/admin-360-header.webp) | [Before](before/admin-360-menu.webp) · [After](after/admin-360-menu.webp) | [Before](before/admin-360-audit.webp) · [After](after/admin-360-audit.webp) | [After](after/admin-360-audit-228-open.webp) | [Before](before/admin-360-anchor.webp) · [After](after/admin-360-anchor.webp) |
| 390 | [Before](before/admin-390-header.webp) · [After](after/admin-390-header.webp) | [Before](before/admin-390-menu.webp) · [After](after/admin-390-menu.webp) | [Before](before/admin-390-audit.webp) · [After](after/admin-390-audit.webp) | [After](after/admin-390-audit-228-open.webp) | [Before](before/admin-390-anchor.webp) · [After](after/admin-390-anchor.webp) |
| 420 | [Before](before/admin-420-header.webp) · [After](after/admin-420-header.webp) | [Before](before/admin-420-menu.webp) · [After](after/admin-420-menu.webp) | [Before](before/admin-420-audit.webp) · [After](after/admin-420-audit.webp) | [After](after/admin-420-audit-228-open.webp) | [Before](before/admin-420-anchor.webp) · [After](after/admin-420-anchor.webp) |
| 768 | [Before](before/admin-768-header.webp) · [After](after/admin-768-header.webp) | [Before](before/admin-768-menu.webp) · [After](after/admin-768-menu.webp) | [Before](before/admin-768-audit.webp) · [After](after/admin-768-audit.webp) | [After](after/admin-768-audit-228-open.webp) | [Before](before/admin-768-anchor.webp) · [After](after/admin-768-anchor.webp) |
| 1440 | [Before](before/admin-1440-header.webp) · [After](after/admin-1440-header.webp) | — | [Before](before/admin-1440-audit.webp) · [After](after/admin-1440-audit.webp) | [After](after/admin-1440-audit-228-open.webp) | [Before](before/admin-1440-anchor.webp) · [After](after/admin-1440-anchor.webp) |

## Read-only

| Width | Navigation | Open menu | Closed audit |
| ---: | --- | --- | --- |
| 320 | [Before](before/readonly-320-header.webp) · [After](after/readonly-320-header.webp) | [Before](before/readonly-320-menu.webp) · [After](after/readonly-320-menu.webp) | [Before](before/readonly-320-audit.webp) · [After](after/readonly-320-audit.webp) |
| 360 | [Before](before/readonly-360-header.webp) · [After](after/readonly-360-header.webp) | [Before](before/readonly-360-menu.webp) · [After](after/readonly-360-menu.webp) | [Before](before/readonly-360-audit.webp) · [After](after/readonly-360-audit.webp) |
| 390 | [Before](before/readonly-390-header.webp) · [After](after/readonly-390-header.webp) | [Before](before/readonly-390-menu.webp) · [After](after/readonly-390-menu.webp) | [Before](before/readonly-390-audit.webp) · [After](after/readonly-390-audit.webp) |
| 420 | [Before](before/readonly-420-header.webp) · [After](after/readonly-420-header.webp) | [Before](before/readonly-420-menu.webp) · [After](after/readonly-420-menu.webp) | [Before](before/readonly-420-audit.webp) · [After](after/readonly-420-audit.webp) |
| 768 | [Before](before/readonly-768-header.webp) · [After](after/readonly-768-header.webp) | [Before](before/readonly-768-menu.webp) · [After](after/readonly-768-menu.webp) | [Before](before/readonly-768-audit.webp) · [After](after/readonly-768-audit.webp) |
| 1440 | [Before](before/readonly-1440-header.webp) · [After](after/readonly-1440-header.webp) | — | [Before](before/readonly-1440-audit.webp) · [After](after/readonly-1440-audit.webp) |

## Desktop audit at 1440px

[Received closed row](received/admin-1440-audit.webp) · [After closed row](after/admin-1440-audit.webp) · [After Action details](after/admin-1440-audit-228-open.webp) · [After Result JSON](after/admin-1440-audit-229-open.webp)
