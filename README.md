# recipeclean

Takes a recipe URL from (almost) any cooking site and gives you the recipe. The
photo stays. Everything else goes: cookie banners, ad slots, "subscribe to
continue" modals, newsletter popups, related-recipe carousels, the lot.

It doesn't hide the clutter, it never renders it. The page is rebuilt from the
recipe's own `schema.org/Recipe` data, so there is nothing to close.

```
bbcgoodfood.com        yes      seriouseats.com          yes
jamieoliver.com        yes      allrecipes.com           yes
cooking.nytimes.com    yes      foodnetwork.com          yes
kingarthurbaking.com   yes      budgetbytes.com          yes
recipetineats.com      yes      marthastewart.com        yes
most food blogs        yes      thekitchn, epicurious    depends on the URL
```

Sites that draw the recipe with JavaScript and publish no structured data won't
work; there's nothing to read. A link to a homepage, a category page or a
"page not found" is rejected with a message saying so.

## Usage

```bash
python3 recipeclean.py https://www.bbcgoodfood.com/recipes/classic-lasagne
python3 recipeclean.py https://www.jamieoliver.com/recipes/chicken-recipes/perfect-roast-chicken/
python3 recipeclean.py            # local web UI on http://127.0.0.1:8765
```

Python 3.10+ (it uses `str | None` hints). Everything below is optional and
detected at runtime:

| extra | what it unlocks | install |
| --- | --- | --- |
| `Pillow` | re-encodes oversized hero photos, keeps pages small | `pip install Pillow` |
| `curl_cffi` | browser TLS fingerprint, gets past most Cloudflare blocks | `pip install curl_cffi` |
| `Playwright` | renders the page in Chromium when headers aren't enough | `pip install playwright && playwright install chromium` |

With none of them installed it still works: plain standard library, plain HTTP.

| flag | what it does |
| --- | --- |
| `url` | write `<recipe-slug>.html`, print one line about it |
| `-o out.html` | choose the filename |
| `--markdown` | print markdown to stdout |
| `--json` | print the parsed recipe as JSON |
| `--no-image` | link the photo instead of embedding it |
| `--open` | open the result in your browser |
| `--serve`, `--port 8765` | run the local web UI |
| `--fetch auto\|http\|browser` | `auto` (default) escalates only when blocked, `http` never does, `browser` renders everything in Chromium |
| a saved `.html` file | works like a URL: parse a page you saved from your own browser |
| drop a file on the web UI | same thing, no terminal: POST it to `/` and it renders |

## Sites that block scripts

Some sites fingerprint the client instead of the headers and answer 403 to
anything that isn't a browser, so a stock Python install gets nowhere. `auto`
tries four things in order and stops at the first that works:

1. a plain HTTP request with full browser headers (fast, no dependencies);
2. the same request through `curl_cffi`, which uses a real browser's TLS and
   HTTP/2 fingerprint, so the block sees a Safari or Chrome handshake;
3. a headless Chromium via Playwright, which loads the page, waits for any
   Cloudflare challenge to solve itself, then reads the DOM;
4. the Internet Archive's copy of the page. A snapshot is a plain GET, which is
   the one thing a script is always allowed to do, so this step needs no
   dependencies at all. The page then carries a line saying which date the copy
   was taken, because it can be months old. Links in a snapshot all point back
   into the archive, so the image and the "Original on ..." link are rewritten
   to the real site.

Steps 1 and 4 need nothing installed. Tested from a datacenter IP: Serious
Eats, Allrecipes, Food Network, Martha Stewart and Budget Bytes all fail step 1
and come back clean at step 2, 3 or 4. Repeated quick requests to the same host
can still be refused; the browser step retries once for exactly that reason.

### When it still says no

Two routes that cost you nothing:

- **Local web UI.** Run `python3 recipeclean.py`, and either paste the URL or
  drop a saved page onto the second box. In your browser: File -> Save Page As
  -> "Web page, HTML only", then drag the file in. The upload is read in
  memory and never written to disk. The page's `<link rel=canonical>` is used
  for the "Original on ..." link, so attribution survives the round trip.
- **CLI, same idea:**

```bash
python3 recipeclean.py ~/Downloads/pasta.html
```

Your browser is already past the block, and the saved file has the recipe
schema in it.

## What you get

One self-contained HTML file: title, lede, prep/cook/total time, servings,
rating, the hero photo at 1200x900 or better, a sticky ingredient sidebar you
can tap to tick off, numbered method steps, a nutrition grid, and a link back
to the original page. The photo is base64-inlined, so the file works with no
network at all: keep it, mail it, open it in ten years.

Print / save as PDF is styled properly (checkboxes hidden, no step split across
a page break). Light and dark themes, 390px to 1440px.

## Deploying on Vercel

Two files do it: `api/index.py` (the entrypoint, a `BaseHTTPRequestHandler` that
calls the same `extract` + `render`) and `vercel.json` (`/*` rewrites there).

**CLI:**

```bash
npm i -g vercel
cd recipeclean
vercel login          # your account, once
vercel                # preview deploy
vercel --prod         # https://recipeclean-<you>.vercel.app
```

**Or from git:** push the folder to GitHub, then on vercel.com → Add New →
Project → import the repo. No framework preset, no build command, no
dependencies, so the defaults are correct. Python 3.12 is the default runtime
and this runs on it.

Notes for the hosted version:

- Responses are capped at 4.5 MB by Vercel. Tested pages land between 70KB and
  500KB, well under it. Downscaling needs Pillow, which isn't installed there by
  default: add a one-line `requirements.txt` containing `Pillow` if you want big
  photos shrunk, or leave it out and the photo is embedded at full size.
- Functions get 300s on Hobby, far more than a fetch needs. Cold start is
  around a second.
- `vercel.json` keeps `samples/` and `shots/` out of the function bundle.
- The CLI (`python3 recipeclean.py <url>`) and `--serve` still work unchanged;
  the `/api` folder is ignored by both.
- Hosted, there's no `curl_cffi` and no browser, so blocked sites 403 there. Add
  `requirements.txt` with `curl_cffi` on one line to get step 2 in production
  too; a full Chromium in a serverless function is not worth the bundle.

## How it works

1. Fetch, following redirects (sites do move slugs), then escalate past bot
   checks: plain HTTP, then a browser-like TLS fingerprint, then Chromium, then
   the Internet Archive copy. `--json` reports where it came from in `archived`
   (the snapshot date, empty when the live page was fine).
2. Find every `<script type="application/ld+json">` block, walk `@graph`,
   `mainEntity` and `itemListElement` looking for `@type: Recipe`.
3. Read name, description, image, author, cuisine, category, published date,
   prep/cook/total durations, yield, rating, ingredients, instructions and
   nutrition out of it. Durations go ISO 8601 -> `1 hr 15 min`.
4. BBC Good Food's JSON-LD drops the punctuation in ingredients
   ("1 onion finely chopped"), so for that site the ingredients are recomposed
   from its own markup; everything else is used as published.
5. Download the photo, re-encode if it's oversized, embed it as a data URI.
6. If a page has no JSON-LD, fall back to reading the visible recipe markup
   (attribute selectors are tuned to BBC Good Food's DOM).

Output is marked `noindex` and always links back to the source, and the tool
keeps the recipe text as published, so the original stays the canonical copy.

## Files

```
recipeclean.py            the tool: fetch, extract, render, CLI, local server
api/index.py              Vercel function entrypoint
vercel.json               rewrite /* to the function, keep samples out of the bundle
samples/                  11 pages built by the tool, from 6 different sites
README.md                 this
```
