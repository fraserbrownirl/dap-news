# What the published stack actually is

Two hosts. Neither one shipped us the program that builds the digests.

## Catalog page

`https://news-pulse-docs-4g7j.pages.grok.bot/` is a Grok Bot page. The shell is static HTML. The body is an iframe at `/__cursor/frame`, and that URL only returns the document when the browser asks for it as an iframe (`Sec-Fetch-Dest: iframe`). A normal fetch gets a 404. Inside the frame, the readable links point at the feed host below. This page is a directory. It is not the API.

## Feed host

`https://presto-ferry-g7bz.here.now/` is a small static site behind Cloudflare (`server: cloudflare`, `cf-ray` present). The homepage is one HTML file, about 11 KB, with `rel=alternate` RSS links and a `rel=describedby` link to `api/index.html`. There is no app server, no login, and no write API.

Observed pages and files:

| Path | What it is |
|---|---|
| `/` | Human homepage. Lists the RSS feeds. |
| `/api/index.html` | Human API docs. Points at `v1/index.json`. |
| `/api/v1/index.json` | The contract: endpoints, pulse list, item fields, cadence, license. |
| `/api/v1/pulses.json` | The 22 pulses with counts, last edition time, feed URL, items URL. |
| `/api/v1/pulses/<slug>.json` | Up to the newest 100 items of one pulse. |
| `/api/v1/latest.json` | Newest edition of every pulse, one array. This is what the channel reads. |
| `/api/v1/all.json` | Latest 500 items across pulses. |
| `/api/v1/sections.json` | Section names seen in each pulse. |
| `/feeds/all.xml` | Combined RSS. |
| `/feeds/<slug>.xml` | One pulse as RSS. Twenty-three feed links were on the homepage, including the combined feed. |

The contract saved in `contract/` is `index.json`, `pulses.json`, and `feeds.txt`, taken at `generatedAt` `2026-12-04T06:34:10Z`.

## How fresh it is

His own index says files are regenerated about 20 minutes past each hour, and caches may hold a response for up to an hour. Each pulse file keeps at most 100 items. Busy pulses therefore forget the earlier part of the day. Editions in the stored items land about every three hours, not as a brand-new slate every clock hour.

## What we do not have

The generator that turns his X lists into these files is not on this host. Closing the Grok Bot page, or moving `here.now`, does not leave a second copy we can discover automatically. The channel's config has the host hardcoded. Each run re-reads `/api/v1/index.json` on that host and follows its `latest.json` path, then the RSS files on the same host if JSON is empty. It does not scrape the docs page again.

If the host is gone or the field names we read (`items`, `title`, `url`, `pulse`) change, that hour fails and the last promoted bulletin stays. A renamed pulse only empties that room.
