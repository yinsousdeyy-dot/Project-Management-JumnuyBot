# JumnuyBot marketing site

A static marketing site and scripted demo for JumnuyBot. Plain HTML, one
stylesheet and two small scripts. No build step, no package manager, no CDN,
no tracking, and no network requests at runtime.

```
site/
├── index.html            home
├── demo.html / demo.js   six-step scripted Telegram demo
├── pricing.html          plan comparison
├── how-it-works.html     setup and consent
├── for-universities.html pilot offer
├── docs.html             user guide, EN + KM examples
├── about.html            why, team placeholders, data table
├── privacy.html
├── terms.html
├── status.html           manual status page
├── changelog.html        v0.2 hardening
├── 404.html              not-found page
├── config.js             bot @username — edit this one line before launch
├── robots.txt            crawler rules (placeholder domain)
├── sitemap.xml           URL list (placeholder domain)
├── site.css              the only stylesheet
├── site.js               i18n loader, language toggle, mobile nav, Telegram link resolver
└── i18n/
    ├── en.json
    └── km.json
```

## Open it locally

Double-click `index.html`, or open it in a browser:

```sh
open site/index.html          # macOS
xdg-open site/index.html      # Linux
```

It works from `file://`. When `fetch()` of `i18n/*.json` is blocked (which is
normal for local files), `site.js` falls back to the dictionary embedded at
the top of the file, so the language toggle still works.

To check the pages over HTTP instead:

```sh
cd site && python3 -m http.server 8000
# then visit http://localhost:8000/
```

## Deploy

**GitHub Pages** — push the repository, then set Settings → Pages → “Deploy
from a branch”, branch `main`, folder `/site`. The site is served at
`https://<user>.github.io/<repo>/`. All links are relative, so no base URL
configuration is needed.

**Netlify** — drag the `site/` folder onto the Netlify drop page, or set the
publish directory to `site` with no build command. There is no build step.

**Any static host** — upload the contents of `site/` as-is.

## Add a language

1. Copy `i18n/en.json` to `i18n/<code>.json` and translate the values. Keep
   the keys exactly the same — `site.js` matches keys, not order.
2. Add the code to `LANGS` in `site.js`.
3. Add a button next to `.lang-toggle` in each page header (or extend the
   toggle to cycle through more than two languages).
4. Refresh the embedded `FALLBACK` object in `site.js` so `file://` users get
   the new language too. A quick way is a short Python snippet:

   ```sh
   python3 - <<'PY'
   import json, re
   en = json.load(open('site/i18n/en.json'))
   km = json.load(open('site/i18n/km.json'))
   src = open('site/site.js').read()
   start = src.index('var FALLBACK = ')
   end = src.index(';\n\n/*', start)
   data = json.dumps({'en': en, 'km': km}, ensure_ascii=False, indent=2)
   open('site/site.js', 'w').write(src[:start] + 'var FALLBACK = ' + data + src[end:])
   PY
   ```
5. For Khmer, keep `lang="km"` so the stylesheet applies the Khmer font stack
   and the taller line height.

## Conventions

- Every user-visible string has a `data-i18n="key"` attribute; the English
  text is also authored in the HTML so the page reads correctly before JS
  runs. Add `data-i18n-attr="aria-label"` (or another attribute) when the
  string belongs in an attribute rather than the text node.
- `title` and `meta[name=description]` are written in English for search
  engines and are not swapped by the toggle.
- Telegram buttons carry `data-tg-link="<kind>"` and no `href` in the HTML.
  `site.js` resolves them on load from `window.JUMNUY_BOT_LINK` in
  `config.js`: `plain` → the bare bot link, `startgroup` → `?startgroup=true`,
  and anything else (e.g. `start=trial`) → `?<kind>`. Never hardcode a `t.me`
  URL in a page.
- All other links are relative.
- No fonts, scripts or styles are loaded from a CDN; the system font stack and
  an optional locally installed Noto Sans Khmer are used.

## Accessibility notes

Every page has one `<h1>`, a title, a description, a skip link, landmark
elements and visible focus styles. The demo autoplay stops when
`prefers-reduced-motion: reduce` is set, and Next/Back/Replay always work
without motion.

## Before you go live

1. Set `window.JUMNUY_BOT_USERNAME` in `site/config.js` to your bot's real
   `@username` (no `@`, no URL). `window.JUMNUY_BOT_LINK` on the next line is
   derived from it, and every Telegram button is built from it at load time.
2. Replace `https://jumnuybot.example` in `site/sitemap.xml` and
   `site/robots.txt` with your real domain.
3. Fill every `[Your name]` placeholder in `site/about.html`.
4. Deploy the `site/` folder as-is — no build step.

Also worth a look: the placeholder uptime badge in `status.html` (or keep the
note that the page is manual until v0.5), and the prices and limits in
`pricing.html` against the current plan.