# Bandcamp Digger UI design notes

The UI is plain HTML, CSS and JS: `index.html`, `styles.css`, `app.js` and `icons/`.
It uses no build step, no web fonts and no CDNs, so it works fully offline. Remote
Bandcamp cover art is the only external content. When it is missing or fails to load,
the app shows a generated cover instead (see below).

## Tokens (`styles.css`, `:root`)

The default theme is dark ("color"). `body.bw` is the black & white variant (the
app default). It redefines the same tokens, so components never hard-code a theme.

| Group | Tokens | Notes |
|---|---|---|
| Surfaces | `--c-bg`, `--c-side`, `--c-surface`, `--c-surface-2`, `--c-surface-3`, `--c-player` | Lightness goes up with elevation |
| Lines | `--c-border`, `--c-border-strong` | Hairlines; use "strong" for hover and active outlines |
| Text | `--c-text`, `--c-text-2` (secondary), `--c-text-3` (tertiary, ≥ 4.5:1 on surface) | |
| Accent | `--c-accent`, `--c-accent-2`, `--c-on-accent`, `--c-accent-soft`, `--c-accent-line` | Soft = tinted fill, line = tinted outline |
| Status | `--c-danger(-soft)`, `--c-warn(-soft)`, `--c-info(-soft)`, `--c-pink` | warn: pre-order and mass-upload; info: email gate; pink: liked |
| Spacing | `--sp-0` 2 · `--sp-1` 4 · `--sp-1h` 6 · `--sp-2` 8 · `--sp-3` 12 · `--sp-4` 16 · `--sp-5` 20 · `--sp-6` 24 · `--sp-8` 32 | 4px grid |
| Radii | `--r-xs` 4 · `--r-sm` 6 · `--r-md` 8 · `--r-lg` 12 · `--r-xl` 16 · `--r-pill` | |
| Type | `--fs-2xs` 10.5 · `--fs-xs` 11 · `--fs-sm` 12 · `--fs-md` 13 · `--fs-base` 13.5 · `--fs-lg` 15 · `--fs-xl` 18 · `--fs-2xl` 30 | System font stack (`--font`), `--mono` for kbd |
| Elevation | `--e-1` (controls), `--e-2` (menus, hovered cards), `--e-3` (dialogs) | |
| Motion | `--dur-1` .12 · `--dur-2` .2 · `--dur-3` .32 · `--dur-4` .48s; `--ease-out` (enter), `--ease-in` (exit), `--ease-in-out`, `--ease-spring` (pops, toasts); `--stagger` 26ms. Legacy `--t-fast`/`--t-med`/`--ease` alias them. `MOTION` in app.js mirrors them for Web Animations | All motion is turned off under `prefers-reduced-motion` (CSS block + `MOTION.ok` in JS; the spinner slows instead; skeletons stop shimmering) |

`app.js` inline styles still use the legacy names (`--bg`, `--panel`, `--line`,
`--muted`, `--accent`…). These are aliases of the tokens and are re-declared under
`body.bw`, because a `var()` alias resolves where it is declared.

## Components

- **Release drop-down** (`.albdrop`, one component for every list): each release row from `rowEl` carries a
  chevron (`.albdrop-btn`, hidden once the release is known to be a single). It opens the release's
  tracklist under the row: skeleton lines sized to the known track count while `/api/tracks` loads,
  then the header (every release action) and track lines reveal with a staggered fade/slide; the
  panel's height is tweened from measured sizes (FLIP) and collapses the same way. A track line plays
  the release from there (`playRelTracks`): the row becomes the queue position, so after the release
  the list continues with the next row. The playing row's drop-down is `.auto` and follows playback.
  Album, artist and Following views list every track already and have no chevron.
- **Motion**: view changes use the View Transitions API on `.main` (fallback: `.content.viewin`), only
  the first ~15 visible items of a list stagger in, the playing row shows an equalizer (`.eq`, frozen
  while paused via `html.is-paused`) and flashes once (`.nowpulse`), likes pop (`.pop`), Play/Pause
  morphs, toasts spring in, the phone drawer decelerates in / accelerates out, the cover flies from the
  mini bar into the full player (FLIP), and views with `view.refresh` support pull-to-refresh (`.ptr`).
- **Rows** (`.trow`): 44px art, title, artist/release line, and an optional meta line
  (badges, `#tag` chips, reasons). Actions appear on hover or focus. The playing row
  gets an accent bar. Heard rows are dimmed and carry a "heard" pill.
- **Badges** (`.bdg`, `.pbadge`): the price column shows a pill for the free kind
  (`Free` = free download / $0, `NYP` = name your price). The meta line shows the
  release format (Single / EP / Album from the track count, Edit / Remix from the
  title, Sample pack / DJ mix from the server's `kind`), pre-order, email gate, and the
  mass-upload reasons (the full reason is in the tooltip).
- **Carts** (contract C7): several named carts (`CARTS`; `CART` = every distinct item). Every cart
  button (row `.crt`, drop-down header, playlist big row, player `npBuy`, playlist "Add all to cart")
  is a toggle bound with `bindCartBtn`: `.on` + the `cartOn` glyph (cart with a check) when the item is
  in any cart. Tap = remove when carted (toast with Undo), else add (one cart) or open the picker
  (several carts). Hold / right-click opens the picker (`.cartpick`): one checkbox per cart (dash =
  partly, for lists), "This track / Whole release", an inline New cart, changes applied together with
  Done (one Undo). The Cart view has cart tabs in the list (not the filter toolbar), per-cart totals per
  currency, and a primary "Buy on Bandcamp" (`buyCartOnBandcamp`, contract C8).
- **Page header** (`.hero` + `.hbar` + `#chips`): one slim row (48px icon/art, 40px on phones; title;
  one-line subtitle, tap to expand; action pills on the right). Views still call `setHero` / `heroBtn`;
  `layoutHeroActs` keeps Play all + the first primary (`.cartbuy` / `.pri`) inline (up to 4 on
  desktop), and the rest go behind ⋯ (`#heroMore`, a sheet on phones) that forwards taps to the real
  buttons. A single leftover action stays inline as an icon-only button. Under it, `.hbar` holds Filters ·
  Listened · the view's `#toolbar` controls. Genre and fan chip groups go on their own line (`#chips`).
  On phones both lines are single-line scrollers with edge fades (`.fl` / `.fr`). Genre chips are
  multi-select everywhere: tap toggles one, "All" clears, and a release matches if it has any picked genre.
- **States**: `stateBox(box, html, retry, icon)` renders the empty and error states, each
  with an icon disc. `loadingBox` renders skeleton rows in the main list and a spinner
  elsewhere. Every failed fetch offers a Retry.
- **Generated covers**: `phURL(seed)` builds an SVG data URL with a gradient and
  initials. The hues and angle come from an FNV-1a hash of "release + artist". Any
  `<img data-ph="…">` that fails to load swaps to its generated cover.
- **Narrow windows** (≤ 1100px / ≤ 980px): button labels collapse to icons, the
  sidebar and now-playing block get narrower, and row actions float over the row.

## Icons

The icons are [Lucide](https://lucide.dev) v0.468.0 (`lucide-static` from the npm
registry), under the **ISC License**. Parts of Lucide derive from Feather (MIT). The
full license text is in `icons/LICENSE`.

- `icons/*.svg`: unmodified copies of only the icons the app uses.
- `icons/icons.js`: generated from those files. It maps `window.LUCIDE` keys to inner
  SVG markup. `app.js` renders an icon with `icon(name)`: 24×24 viewBox,
  `stroke=currentColor`, stroke width 1.75. Transport glyphs (play, pause, prev, next)
  are filled.

To add an icon, copy the SVG from `lucide-static/icons/` into `icons/`, then add a
`key: inner-markup` entry to `icons.js` (or regenerate the file from the SVGs).

| key | Lucide name | key | Lucide name |
|---|---|---|---|
| alert | triangle-alert | music | music |
| back | arrow-left | muted | volume-x |
| ban | ban | next | skip-forward |
| cart | shopping-cart | pause | pause |
| check | check | pencil | pencil |
| chevron | chevron-down | play | play |
| chevronRight | chevron-right | plus | plus |
| clock | clock | preorder | calendar-clock |
| coins | hand-coins | prev | skip-back |
| compass | compass | radio | radio |
| contrast | contrast | refresh | refresh-cw |
| copy | copy | repeat | repeat |
| dice | dices | reset | rotate-ccw |
| disc | disc-3 | rss | rss |
| download | download | search | search |
| external | external-link | shuffle | shuffle |
| folder | folder | sliders | sliders-horizontal |
| gift | gift | sparkle | sparkles |
| heart | heart | star | star |
| heartOff | heart-off | tag | tag |
| info | info | users | users |
| keyboard | keyboard | volume | volume-2 |
| layers | layers | wave | audio-waveform |
| mail | mail | x | x |
| minus | minus | trash | trash-2 |
| cartOn | shopping-cart + check (app-made, from Lucide's shopping-cart) | | |
