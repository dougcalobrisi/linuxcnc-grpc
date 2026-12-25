# Documentation

This directory contains the Hugo source for the LinuxCNC gRPC documentation site.

**Published site:** https://doug.sh/docs/linuxcnc-grpc/

## Local Development

```bash
# From the repo root:
make docs-serve
```

This starts a local server with live reload at http://localhost:1313. It needs Hugo 0.158 or
newer and Go: the theme comes as Hugo modules, which Hugo downloads with Go on the first
build.

## Structure

- `hugo.toml` - Hugo configuration
- `content/` - Markdown documentation pages, in section folders that become the nav groups:
  - `_index.md` - the home page.
  - `get-started/` - server setup, client quickstart, tutorial.
  - `guides/` - commands, stops, errors, error messages, identity, examples, job monitor, HAL
    logging, use cases and FAQ.
  - `server/` - `_index.md` is the server configuration page (`/server/`), plus autostart,
    lifecycle, unresponsive task, limits, embedding and troubleshooting.
  - `api-reference/` - `_index.md` is the API overview (`/api-reference/`), plus the
    LinuxCNCService, file, HalService and type pages.
  - `contributing/` - e2e testing.

  `weight` orders the sections (get-started 10, guides 20, server 30, api-reference 40,
  contributing 50) and the pages inside each. A section folder without a page of its own has
  an `_index.md` with a `title`, a `description`, its `weight` and `bookFlatSection: true`, and a
  body that lists the section's pages in weight order with one line on each. A new page adds its
  line there.

  Page conventions:
  - The page title comes from the front-matter `title` (the layouts render it as the H1), so a
    page does not start with its own `# Title`.
  - Internal links are relative paths to the `.md` file, for example
    `[Security](../server/_index.md#security-considerations)`. `BookPortableLinks = "error"`
    fails the build on a link to a page that does not exist; `scripts/check-docs-links.py`
    checks the `#anchors` in the built site.
  - A heading that another page, a README or an example links to has an explicit id
    (`## Security Considerations {#security-considerations}`), so editing its text does not
    break the links.
  - A page that moves keeps its old URL in `aliases:` in its front matter. A page that is removed
    leaves its URL in the `aliases:` of the nearest page. `published-urls.txt` lists every page URL
    ever published, and the docs build fails if one is missing or a new page is not listed.
  - Tab groups use `{{< tabs >}}` with no argument and `{{% tab "Name" %}}` for each tab.
  - A ```` ```mermaid ```` fence draws a diagram (the theme bundles Mermaid).
- `go.mod`, `go.sum` - The theme, as two Hugo modules: doug-sh-docs, the shared look of
  doug.sh project docs (https://github.com/dougcalobrisi/doug-sh-docs, its README lists what
  it changes), layered over hugo-book. `hugo.toml` imports them; `go.mod` pins their versions
  and `go.sum` their checksums. Site-specific CSS can still go in
  `assets/styles/custom.css`, which loads after the component's.

## Theme updates

Dependabot opens a pull request when doug-sh-docs or hugo-book has a new release. To move by
hand, run in `docs/`:

```bash
hugo mod get github.com/dougcalobrisi/doug-sh-docs@v0.3.0
hugo mod tidy
```

and commit `go.mod` and `go.sum`. A change to the theme itself goes to the doug-sh-docs
repository first, as a new tag.
