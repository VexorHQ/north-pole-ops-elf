# North Pole Ops Elf — design contract

The dashboard is an ugly Christmas sweater on purpose (Hack-mas also has
an Ugliest Sweater award). Ugly means clashing knit stripes, zigzags,
dashed stitching and SVG tree/bell/sock ornaments. It never means
unreadable: every number a judge needs stays high-contrast, left-aligned
and tabular.

## Palette

- Cream card `#fff8e7`, ink `#33241a`, sweater red `#7a1020`,
  pine green `#14532d`, stitch yellow `#facc15`, accent red `#b91c1c`,
  one sky stripe `#38bdf8`. No purple/blue tech gradient.
- Measured contrast (round 10): body 14.09:1, h1 10.32:1, nav 8.60:1,
  badge/button 7.13:1 — all above WCAG AAA 7:1 for normal text.

## Type and layout

- Georgia serif everywhere; hierarchy from size and weight, not a
  second display face. Numbers use `font-variant-numeric: tabular-nums`
  so dollar columns do not jitter between patrols.
- One column, max 900px, body copy left-aligned. Radii are deliberate:
  22px card, 12px buttons, 10px panels, 999px nav pills/badges.
- Nav is identical on every page; on phones links wrap two per row and
  `/try` buttons are full-width, at least 52px tall.
- Icons are inline SVG only. No emoji as UI icons (the tree emoji in
  the X post is prose, not interface).

## Motion and access

- No scroll-reveal. The only motion is the demo video's pan.
  `prefers-reduced-motion` disables transitions.
- Skip-to-content first Tab stop, `<main>` landmark, `lang=en`,
  `:focus-visible` outlines, table captions + `scope=col`, chart
  `aria-label` carrying peak/low/now values, `aria-live` on `/try`.

## Voice

Plain sentences with the number in them. Estimates say they are
estimates, stale data says STALE, simulations say simulation. No
marketing adjectives a competitor could delete without losing a fact.

## Round 11 design audit (10 AI-design signals, threshold 4+)

| # | Signal | Verdict | Evidence |
|---|--------|---------|----------|
| 1 | Purple/blue gradient hero | No | knit stripes red/green/yellow, `dashboard()` in agent.py |
| 2 | Three identical cards | No | one ranked column: brief, forecast, budget, fleet table |
| 3 | Emoji as UI icons | No | inline SVG tree/bell/sock |
| 4 | Everything centered, one radius/shadow | Partial | card centered, text left; radii 22/12/10/999 deliberate |
| 5 | Inter everywhere, flat hierarchy | No | Georgia + tabular numerals (added round 11) |
| 6 | Generic marketing copy | No | copy names machines, dollars, thresholds |
| 7 | Scroll-reveal on every block | No | no reveal; reduced-motion honored |
| 8 | Gradient/glow buttons | No | solid red fill, dashed stitch border |
| 9 | Invented testimonials | No | proof is the live journal/export |
| 10 | Zero opinionated decisions | No | the sweater is the decision |

Score: 0.5/10 — reads as a chosen ugly sweater, not a generated template.
