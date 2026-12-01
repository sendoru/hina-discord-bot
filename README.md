# Dashboard mobile review for #664 P0/P1

Chromium captures at 900px viewport height. 320–420px use touch emulation.
Before and after start from the same synthetic SQLite fixture.
Baseline is `847042a8`. The fixture contains no production data.

[Before measurements](before/metrics.json) · [After measurements](after/metrics.json)

## Admin write mode

| Width | Runtime Settings | Provider | Runtime audit | Prompt audit | State audit |
| ---: | --- | --- | --- | --- | --- |
| 320px | [Before](before/admin-320-settings.webp) · [After](after/admin-320-settings.webp) | [Before](before/admin-320-provider.webp) · [After](after/admin-320-provider.webp) | [Before](before/admin-320-runtime-audit.webp) · [After](after/admin-320-runtime-audit.webp) | [Before](before/admin-320-prompts.webp) · [After](after/admin-320-prompts.webp) | [Before](before/admin-320-state.webp) · [After](after/admin-320-state.webp) |
| 360px | [Before](before/admin-360-settings.webp) · [After](after/admin-360-settings.webp) | [Before](before/admin-360-provider.webp) · [After](after/admin-360-provider.webp) | [Before](before/admin-360-runtime-audit.webp) · [After](after/admin-360-runtime-audit.webp) | [Before](before/admin-360-prompts.webp) · [After](after/admin-360-prompts.webp) | [Before](before/admin-360-state.webp) · [After](after/admin-360-state.webp) |
| 390px | [Before](before/admin-390-settings.webp) · [After](after/admin-390-settings.webp) | [Before](before/admin-390-provider.webp) · [After](after/admin-390-provider.webp) | [Before](before/admin-390-runtime-audit.webp) · [After](after/admin-390-runtime-audit.webp) | [Before](before/admin-390-prompts.webp) · [After](after/admin-390-prompts.webp) | [Before](before/admin-390-state.webp) · [After](after/admin-390-state.webp) |
| 420px | [Before](before/admin-420-settings.webp) · [After](after/admin-420-settings.webp) | [Before](before/admin-420-provider.webp) · [After](after/admin-420-provider.webp) | [Before](before/admin-420-runtime-audit.webp) · [After](after/admin-420-runtime-audit.webp) | [Before](before/admin-420-prompts.webp) · [After](after/admin-420-prompts.webp) | [Before](before/admin-420-state.webp) · [After](after/admin-420-state.webp) |
| 768px | [Before](before/admin-768-settings.webp) · [After](after/admin-768-settings.webp) | [Before](before/admin-768-provider.webp) · [After](after/admin-768-provider.webp) | [Before](before/admin-768-runtime-audit.webp) · [After](after/admin-768-runtime-audit.webp) | [Before](before/admin-768-prompts.webp) · [After](after/admin-768-prompts.webp) | [Before](before/admin-768-state.webp) · [After](after/admin-768-state.webp) |
| 1440px | [Before](before/admin-1440-settings.webp) · [After](after/admin-1440-settings.webp) | [Before](before/admin-1440-provider.webp) · [After](after/admin-1440-provider.webp) | [Before](before/admin-1440-runtime-audit.webp) · [After](after/admin-1440-runtime-audit.webp) | [Before](before/admin-1440-prompts.webp) · [After](after/admin-1440-prompts.webp) | [Before](before/admin-1440-state.webp) · [After](after/admin-1440-state.webp) |

## Read-only mode

| Width | Runtime Settings | Runtime audit | Prompt audit | State audit |
| ---: | --- | --- | --- | --- |
| 320px | [Before](before/readonly-320-settings.webp) · [After](after/readonly-320-settings.webp) | [Before](before/readonly-320-runtime-audit.webp) · [After](after/readonly-320-runtime-audit.webp) | [Before](before/readonly-320-prompts.webp) · [After](after/readonly-320-prompts.webp) | [Before](before/readonly-320-state.webp) · [After](after/readonly-320-state.webp) |
| 360px | [Before](before/readonly-360-settings.webp) · [After](after/readonly-360-settings.webp) | [Before](before/readonly-360-runtime-audit.webp) · [After](after/readonly-360-runtime-audit.webp) | [Before](before/readonly-360-prompts.webp) · [After](after/readonly-360-prompts.webp) | [Before](before/readonly-360-state.webp) · [After](after/readonly-360-state.webp) |
| 390px | [Before](before/readonly-390-settings.webp) · [After](after/readonly-390-settings.webp) | [Before](before/readonly-390-runtime-audit.webp) · [After](after/readonly-390-runtime-audit.webp) | [Before](before/readonly-390-prompts.webp) · [After](after/readonly-390-prompts.webp) | [Before](before/readonly-390-state.webp) · [After](after/readonly-390-state.webp) |
| 420px | [Before](before/readonly-420-settings.webp) · [After](after/readonly-420-settings.webp) | [Before](before/readonly-420-runtime-audit.webp) · [After](after/readonly-420-runtime-audit.webp) | [Before](before/readonly-420-prompts.webp) · [After](after/readonly-420-prompts.webp) | [Before](before/readonly-420-state.webp) · [After](after/readonly-420-state.webp) |
| 768px | [Before](before/readonly-768-settings.webp) · [After](after/readonly-768-settings.webp) | [Before](before/readonly-768-runtime-audit.webp) · [After](after/readonly-768-runtime-audit.webp) | [Before](before/readonly-768-prompts.webp) · [After](after/readonly-768-prompts.webp) | [Before](before/readonly-768-state.webp) · [After](after/readonly-768-state.webp) |
| 1440px | [Before](before/readonly-1440-settings.webp) · [After](after/readonly-1440-settings.webp) | [Before](before/readonly-1440-runtime-audit.webp) · [After](after/readonly-1440-runtime-audit.webp) | [Before](before/readonly-1440-prompts.webp) · [After](after/readonly-1440-prompts.webp) | [Before](before/readonly-1440-state.webp) · [After](after/readonly-1440-state.webp) |

## Opened controls after the change

| Width | Provider editor | JSON editor | Collection editor | Full audit result |
| ---: | --- | --- | --- | --- |
| 320px | [Screenshot](after/admin-320-provider-open.webp) | [Screenshot](after/admin-320-json-edit.webp) | [Screenshot](after/admin-320-collection-edit.webp) | [Screenshot](after/admin-320-runtime-audit-open.webp) |
| 360px | [Screenshot](after/admin-360-provider-open.webp) | [Screenshot](after/admin-360-json-edit.webp) | [Screenshot](after/admin-360-collection-edit.webp) | [Screenshot](after/admin-360-runtime-audit-open.webp) |
| 390px | [Screenshot](after/admin-390-provider-open.webp) | [Screenshot](after/admin-390-json-edit.webp) | [Screenshot](after/admin-390-collection-edit.webp) | [Screenshot](after/admin-390-runtime-audit-open.webp) |
| 420px | [Screenshot](after/admin-420-provider-open.webp) | [Screenshot](after/admin-420-json-edit.webp) | [Screenshot](after/admin-420-collection-edit.webp) | [Screenshot](after/admin-420-runtime-audit-open.webp) |
| 768px | [Screenshot](after/admin-768-provider-open.webp) | [Screenshot](after/admin-768-json-edit.webp) | [Screenshot](after/admin-768-collection-edit.webp) | [Screenshot](after/admin-768-runtime-audit-open.webp) |
| 1440px | [Screenshot](after/admin-1440-provider-open.webp) | [Screenshot](after/admin-1440-json-edit.webp) | [Screenshot](after/admin-1440-collection-edit.webp) | [Screenshot](after/admin-1440-runtime-audit-open.webp) |
