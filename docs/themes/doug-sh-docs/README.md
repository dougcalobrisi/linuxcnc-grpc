# doug-sh-docs

The shared look of the documentation sites of doug.sh projects: a Hugo theme component
layered over [hugo-book](https://github.com/alex-shpak/hugo-book) v0.16.0. It holds only
what is not specific to one project, so another repository can use it as it is.

## What it changes

| File | Change |
|------|--------|
| `layouts/single.html`, `layouts/list.html` | The theme's article markup plus the front-matter `title` as the page's H1, so a page does not start with its own `# Title`. |
| `layouts/_partials/docs/text/template.html` | Fixes hugo-book's edit-link cache key (upstream issue #836, fixed after v0.16.0), so each page's "Edit this page" link opens that page. Remove it once the pinned hugo-book has the fix. |
| `layouts/alias.html` | The redirect page of an `aliases:` entry keeps the `#anchor` of the old URL. |
| `layouts/_partials/docs/inject/body.html` | A thin strip across the top of every page linking back to doug.sh (`params.ParentSite`). |
| `layouts/_partials/docs/inject/head.html` | Moved anchors: a page lists ids it no longer has under `movedAnchors` in its front matter, each with its new place, and a link to one goes there. See below. |
| `assets/styles/doug-sh-docs.css` | Content width, line height, code and table spacing, the page title, Mermaid colours, tabs on small screens and the strip. Only the theme's CSS variables, so light and dark mode both work. |
| `assets/styles/doug-sh-docs-code.css` | Code colours that follow light and dark mode (chroma's `github` and `github-dark`). Needs `noClasses = false` under `[markup.highlight]`. |
| `assets/styles/index.yaml` | hugo-book's list of stylesheets with the two stylesheets above added before the site's `custom.css`. Compare it with hugo-book's list when updating hugo-book. |
| `hugo.toml` | The default `params.ParentSite`: the strip's name and links. |

## Using it in a site

It is a Hugo module. Hugo needs Go installed to fetch modules.

1. In the site's folder (`docs/`), once: `hugo mod init github.com/OWNER/REPO/docs`, which
   writes `go.mod`. Commit `go.mod` and `go.sum`.
2. In the site's `hugo.toml`:

   ```toml
   [module]
     [[module.imports]]
       path = "github.com/dougcalobrisi/doug-sh-docs"
     [[module.imports]]
       path = "github.com/alex-shpak/hugo-book"

   [markup.goldmark.renderer]
     unsafe = true

   [markup.highlight]
     noClasses = false

   [markup.tableOfContents]
     startLevel = 2
     endLevel = 3

   [params]
     BookTheme = "auto"
     BookSection = "/"
     BookEditLink = "https://github.com/OWNER/REPO/edit/main/docs/{{ .Path }}"
     BookPortableLinks = "error"
     BookToC = true
   ```

   The order matters: this component comes before hugo-book, so its files win.
3. Pin the versions: `hugo mod get github.com/dougcalobrisi/doug-sh-docs@vX.Y.Z` and
   `hugo mod get github.com/alex-shpak/hugo-book@v0.16.0`. To update later, run the same
   command with the new version and commit `go.mod` and `go.sum`.
4. Pages do not start with their own `# Title`: the layouts print the front-matter `title`
   as the H1, and `startLevel = 2` keeps the table of contents from wrapping every heading
   in an empty level.
5. Optional: override the strip in the site's `hugo.toml` (`[params.ParentSite]`, with
   `name`, `url` and `[[params.ParentSite.links]]` entries), or turn it off with
   `ParentSite = false` under `[params]`. Site-specific CSS goes in the site's own
   `assets/styles/custom.css`, which loads after this component's stylesheets.

## Moved anchors

When a section moves to another page or gets a new id, old links to it (`page/#old-id`) land
at the top of the page. List them in the page's front matter, and they go on to the new
place:

```yaml
movedAnchors:
  waitcomplete: "guides/commands/#waitcomplete"   # a site path, relative to baseURL
  old-heading: "#new-heading"                      # an id on the same page
```

Old pages that redirect through `aliases:` keep the `#fragment`, so list the ids of an old
page on the page it now redirects to. Ids are lower case. The targets are also printed as
hidden links, so a link checker reports one that points nowhere.

## Releasing

Tag a version (`git tag v0.2.0 && git push --tags`); sites move to it with `hugo mod get`.
A change a site must react to (a renamed parameter, a removed file) is a new minor version
while this is 0.x, with a note in the tag message.
