# Confluence KB Publisher

A command-line tool for publishing one reviewed Markdown article to a self-managed Confluence site. Preview the article offline, check its destination, and read back the saved page to verify its content. If a create request loses its response, reconcile it before retrying.

Requires Python 3.10 or later on macOS or Linux. The client targets the [self-managed Confluence 7.13 REST API](https://docs.atlassian.com/ConfluenceServer/rest/7.13.0/). The standalone release is verified against a local mock of that API. Confluence Cloud uses a separate API and is outside the supported scope.

单篇文章发布工具，支持 Word 提取、离线预览、栏目和同名检查、发布回读，以及断线后的结果回查。示例文章为虚构内容。

## Install and preview

```sh
git clone https://github.com/Serendipity-Y/confluence-kb-publisher.git
cd confluence-kb-publisher
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .

confluence-kb-publisher prepare examples/article.md \
  --space DEMO --parent 12345 --output work/draft
```

Open `work/draft/preview.html`. The single top-level H1 supplies the page title. `{{publish_date}}` in body prose is replaced with the local date. Dates within code and link destinations are preserved. Rebuild a stale preview in a new directory before creating a page. Use the original bundle to reconcile an earlier request, even on a later day.

To start from Word, extract and review a Markdown draft first:

```sh
confluence-kb-publisher extract article.docx --output article.md
```

Word extraction supports common paragraphs, headings, lists, links and simple tables. Review the Markdown before proceeding. Complex Word objects and images can require manual conversion. Markdown supports tables, fenced code and links. Code samples are carried as text.

## Check, publish and verify

Set `CONFLUENCE_URL` to your HTTPS site, including any context path. Supply either `CONFLUENCE_TOKEN` for a personal access token or both `CONFLUENCE_USERNAME` and `CONFLUENCE_PASSWORD` for Basic authentication. Set secrets through your usual environment or secret manager.

```sh
export CONFLUENCE_URL=https://confluence.example.org/wiki

# Regenerate a bundle using your actual space key and existing parent page ID.
confluence-kb-publisher prepare examples/article.md \
  --space DOCS --parent 12345 --output work/reviewed
confluence-kb-publisher check work/reviewed
confluence-kb-publisher publish work/reviewed
```

`check` reads the target and reports same-title pages. `publish` repeats these checks, sends one create request, and records the returned page ID before verifying the title, location, text, headings, list structure, tables, code and links. A verified receipt includes the page URL.

If a save fails with an unknown outcome or the read-back fails, keep the original bundle and run:

```sh
confluence-kb-publisher reconcile work/reviewed
```

The submission journal lives in `$XDG_STATE_HOME/confluence-kb-publisher` or `~/.local/state/confluence-kb-publisher`. Retain it when retrying. An unresolved request stays blocked until the existing page can be verified or the outcome can be established with the site administrator. Local state protects repeated runs on the same machine. It does not coordinate concurrent publishers on different hosts.

## Test and license

Run `python -m unittest discover -s tests -v` after installation. The tests start a loopback HTTP server and use fictional data. Released under the [MIT License](LICENSE).
