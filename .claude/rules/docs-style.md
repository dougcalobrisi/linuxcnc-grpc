---
paths:
  - "docs/content/**"
  - "README.md"
  - "examples/**/README.md"
---

## Docs style

1. Lead with the rule in one sentence, then stop soon after.
2. Give users only the numbers they act on (5 s, 25 messages, `RestartSec=2`, 1 MiB). Run
   counts, medians and before/after tables belong in `.claude/rules` or the CHANGELOG.
3. One idea per sentence. At most one level of parentheses.
4. A table cell is one sentence. Anything longer becomes a subsection.
5. Show the command first, then explain it briefly.
6. State each fact once, on its home page, and link to it from elsewhere:

   | Topic | Home |
   |---|---|
   | Install, start, verify | `get-started/server-setup.md` |
   | Security | `server/_index.md#security-considerations` (the README keeps one short warning) |
   | WaitComplete semantics | `guides/commands.md` |
   | Stops | `guides/stops.md` |
   | Thread pools and limits | `server/limits.md` |
   | Error codes and reasons | `guides/errors.md` |
   | Motion-example behavior | `examples/README.md` |
   | MDI preconditions | once, at the top of the tutorial |

7. Every example binds `127.0.0.1`. `0.0.0.0` appears only in the trusted-LAN option.
8. Describe what the client sees, not internal state: no `/proc` paths, NML process names or
   private function names on user pages.
9. A "don't X" comes with the reason, one case that works and one that fails.
10. No promotional intros. No bold-label-and-dash lists standing in for prose.
11. Terms: "the server" in prose, `linuxcnc-grpc` for the command and the package; "E-stop";
    "NC files directory" in prose, `nc_files` only as a path; "Node.js"; "behavior" (US
    spelling).
12. Sentence-case headings.
13. Every code fence names a language (`text` for output, logs and diagrams).
14. Callouts are GitHub alerts (`> [!WARNING]`, `> [!NOTE]`), not "Note:" prefixes. Few
    em-dashes.

Always true, whatever the page: the server has no authentication or TLS (bind to
`127.0.0.1` and use an SSH tunnel, or a trusted LAN only); the physical E-stop is in hardware;
`RCS_DONE` from `SendCommand` means dispatched; `CommandResponse.serial` is not LinuxCNC's;
WaitComplete ignores `request.serial`; examples never take a machine out of E-stop.

## Docs site conventions

- **Title:** the front-matter `title` is the page's H1 (the layouts render it). A page never
  writes its own `# Title`; its headings start at `##`.
- **Linked headings:** a heading that another page, a README or an example links to gets an
  explicit id equal to its generated one, `## Security considerations {#security-considerations}`,
  so rewording the heading keeps the links.
- **Links:** internal links are portable relative `.md` paths, such as
  `[Security](../server/_index.md#security-considerations)` or `[WaitComplete](commands.md#waitcomplete)`.
  `BookPortableLinks = "error"` fails the build on a missing page;
  `scripts/check-docs-links.py` checks anchors in the built site. Absolute site URLs
  (`https://doug.sh/docs/linuxcnc-grpc/...`) appear only in README files and examples.
- **Moves:** a page that moves or is renamed keeps its old URL in `aliases:`, and a removed page
  leaves its URL in the `aliases:` of the nearest page. `docs/published-urls.txt` lists every page
  URL ever published: add a new page's URL there. `scripts/check-docs-links.py` fails the docs
  build when a listed URL is missing or a page is not listed. An alias drops
  the `#fragment`, so `/server/` stays a real page with `{#security-considerations}`.
- **Sections:** folders under `content/` are the nav groups, ordered by `weight`. A group
  without a page of its own has an `_index.md` with a title, a `description`, its weight and
  `bookFlatSection: true`, and a body that lists its pages in weight order, one line on each.
  A new page in the group adds its line there.
- **Tabs:** `{{< tabs >}}` with no argument, one `{{% tab "Python" %}}` ... `{{% /tab %}}` per
  language, closed by `{{< /tabs >}}`.
- **Alerts:** `> [!NOTE]`, `> [!TIP]`, `> [!IMPORTANT]`, `> [!WARNING]`, `> [!CAUTION]`.
- **No simulator provenance on user pages:** present behavior as fact, without "measured on
  the simulator" or "not tested on a real machine". The measurements stay in
  `.claude/rules`. Removing the provenance must not widen the claim: keep the conditions
  the rules file gives (a version, a setting, "with the command helper") and say "can" or
  "about" where the rules give a range, not a guarantee. The exceptions are the e2e testing page (its tests must run only against a
  simulator) and the examples' advice never to run untested code on a machine with a
  workpiece.
