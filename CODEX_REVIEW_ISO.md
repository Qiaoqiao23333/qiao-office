## Verdict — Request changes

The proposed frontend is broadly compatible with `app.py` and has a convincing isometric pixel-art implementation. **I would fix the state-selection and inspector-layout issues before replacing the existing frontend.** No critical startup or API-contract blocker was found.

Line references below refer to `static/index.iso.full.html` unless otherwise specified.

## Findings by severity

### High

- **Incorrect current-task selection and agent animation** — lines **372–375, 392–393, 616–626, 694–695**. The first active task by creation date wins, including paused and queued tasks. A newer paused task can supply the reviewing keyword while an older task is actually running. I reproduced this in a mocked JavaScript execution. The inspector can consequently display the wrong current task. Prioritize running tasks consistently with `app.py:1243–1256`.

- **Desktop inspector positioning** — lines **37, 67–68, 260, 295–309**. The inspector is absolutely positioned inside `.office`, which already excludes the operations panel, yet its right offset subtracts the panel width again. At a 900px viewport, the inspector has approximately 240px available with a 320px right offset inside a 590px office. At narrower desktop widths it becomes extremely narrow. Anchor it to the office's own right edge and simplify its width calculation.

### Medium

- **Historical tasks can misrepresent present state** — lines **618–626**. An old quota-paused task can keep an otherwise idle agent paused indefinitely. Failed status also persists indefinitely, while completion expires after two minutes. Continuing an older task can produce an incorrect latest outcome because sorting uses `created_at` instead of activity or finish time (`app.py:668–675`).

- **Simulated tasks appear as ordinary agent activity** — lines **616–627, 660, 671, 695, 744–746**. TEST badges exist in task details, but simulated tasks drive normal working, reviewing and completion animations. The simulation prompt itself contains “TEST,” triggering the reviewing heuristic for Codex. Distinguish simulated activity on the scene as well.

- **Inspector silently changes dispatch destination** — lines **575, 707–709**. Inspecting an agent changes the selected radio button, even with a partially composed, already-confirmed task. Closing the inspector leaves that destination selected. This creates a risk of unintended dispatch.

- **Mobile nameplate overlap** — lines **44–51, 268–269, 601, 610–612**. Plate positions scale with the SVG while their text retains fixed pixel dimensions. At 375px wide, Muse and Claude are only approximately 63px apart horizontally and 25px vertically. Longer waiting-status labels can overlap and obstruct selection.

- **Inspector actions can hide feedback** — lines **88, 313, 726–729**. Stop and Continue report success or failure exclusively in the operations panel. When collapsed, the feedback is invisible, including errors.

### Low

- **Polling preservation is incomplete** — lines **89, 396, 669–679, 683–687**. Form controls, expanded IDs, inspector selection and collapse state are generally preserved. However, `keep()` receives `#ops` while `.ops-inner` is the actual scrolling element. Focus restoration also fails when an action disappears or a task changes between current and recent sections.
- **Accessibility gaps** — lines **290, 302–308, 575, 707–710**. Opening the inspector does not move focus into it. Clickable SVG characters lack direct keyboard semantics, although equivalent nameplate buttons are available. The initial `<time>--:--</time>` lacks a valid machine-readable value until JavaScript runs.
- **Offline data consistency** — lines **650–654, 688–705, 719–724**. Remaining quota becomes Unknown when disconnected, but previous used quota, reset times and inspector records remain visible without a consistent stale-data warning.
- **Scene depth ordering** — lines **603–609, 634–640**. Characters and the cat occupy a foreground layer above all furniture. Straight-line walking transitions can visually cross desks or furniture.

## Requirements assessment

| Check | Result |
|---|---|
| Complete HTML document | Pass structurally, minor `<time>` issue |
| JavaScript syntax and initialization | Pass in mocked execution |
| State API, authentication and CSRF header | Pass |
| Idle, running, reviewing, waiting, paused, failed, completed, unknown | Implemented, precedence issues |
| No fabricated task state | Backend-driven, simulation distinction needed |
| Inspector tasks, events, results, errors, quota, reset, relay | Pass with selection caveat |
| Dispatch, Stop, Continue | Contract matches |
| Manual Claude/Muse quota | Contract matches |
| Codex quota refresh | Pass — `qref` is dynamically created at line **649** |
| Simulated relay | Contract matches |
| Polling and UI preservation | Mostly passes |
| XSS | No obvious exploitable rendering sink found |
| Accessibility | Partial |
| Desktop/mobile layout | Changes needed |
| Collapsible operations panel | Pass, including persisted preference |
| Ambient cat | Pass by code inspection |
| Isometric pixel-art coherence | Strong by code inspection |

The API requests match `app.py:487–507, 631–668, 963–976, 1430–1475`. Dynamic backend content is rendered through text nodes and `textContent` (**382–385, 655–705**), with task IDs URL-encoded for mutations.

The scene uses a consistent 2:1 projection, shaded geometry, pixel sprites, coordinated furniture and dedicated character poses (**401–577**). The cat independently walks, sits and sleeps, respects reduced motion and skips hidden-document updates (**585–597**). These are sound design choices.

## Verification scope

- Read-only inspection of the proposed HTML and existing backend.
- JavaScript syntax validation with `node --check`.
- In-memory mocked DOM/API execution covering initialization, dynamic `qref`, inspector rendering and concurrent-task state selection.
- No live backend mutations, real browser rendering, screenshot comparison, formal HTML validator or assistive-technology testing. Visual and responsive findings are therefore code-based.

**No files modified.** The backend still serves `static/index.html` (`app.py:1424`), so the candidate remains undeployed.