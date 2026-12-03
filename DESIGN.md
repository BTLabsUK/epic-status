# Design

The visual system for epic-status. Product truth lives in `PRODUCT.md`; this file is
only about how the thing looks and why.

## The situation this is designed for

Everyone who opens this page is already slightly alarmed. They are a third-party operator
checking whether their own host is reachable from somewhere that is not their network, a
developer choosing an endpoint to point a wallet at, or a community member who noticed
something looked wrong. Nobody browses a status page.

That produces one governing rule, and most decisions below follow from it:

> **Calm when fine, unmistakable when not.** A healthy page must be quiet enough that a
> single fault is the only thing on screen competing for attention.

The board failed this before the redesign. Green was spent on every dot, every state word
and every history bar, so the all-fine page was the most colourful thing on the site and a
single dead node had to compete with forty green ticks to be noticed. Colour had one job
and did it everywhere.

## Composition

Three directions were considered and two were adopted, split by surface.

**The first screen is editorial.** The service already computes a judgement — can a reader
transact right now — and used to render it as a bold 16px line inside a tinted callout.
That judgement is now the page's hero at display size, as a sentence with one accented
word: *The chain is **healthy**.* Below it, the specific fact; below that, the consequence
for the reader, and only when there is one. There is no box around it. A border drawn
around the most important sentence on a page is the interface apologising for it.

**Desktop tables are an operator console.** One line per host, dense enough that three
groups fit a laptop screen without scrolling, every column on a shared track list, latency
drawn as a comparable bar beside its number, and sortable headers. A reader comparing eight
hosts should not have to read eight numbers to find the slow one.

**Mobile rows are an instrument.** Hairlines and type, no card per host, no surface tint. A
rounded bordered panel around every row spends a phone's entire width on a container that
says nothing; one rule between hosts says the same thing in one pixel.

Direction C was rejected for mobile specifically: density is the hardest thing to keep
honest on a phone, and the phone is the case this page is actually read in.

**The phone row is a readout, not a stacked table.** Name and operator on the left, the
state word on the right, then one line of four aligned cells — vs tip, version, latency,
24h for a node — on the same track list in every group, so a column can be read straight
down the page. Height, location, endpoint, hash, IPv6, CORS and vantages are one tap away
in the row's panel. The earlier phone layout stacked five to seven labelled blocks per
host; eight hosts ran to four screens and nothing lined up across rows.

**Secondary groups fold on a phone, and only when calm.** Relays and pools collapse to a
heading and "3 of 3 online" when every host in them is online; a group with a fault is
open, and opens itself if a fault appears. With JavaScript off every group is open.

**Transaction relays are one table in two parts.** Relays that run Epicmail come first,
then the classic Epicbox server. Each part opens with a band: its mark and name on the
left, its repository and latest release on the right. The parts are told apart by weight,
not by a label: the Epicmail part is at full strength, with the envelope in its two
colours; the classic part is the same table at rest, with the same envelope in one dim
colour, a lighter name, dim host names and measurements, and grey tiles. The state word and
every warning colour keep full strength in both. The version column is labelled Protocol
for relays, because the bands state a software release, which is a different number.
A relay listed under two names, `epicmail.<domain>` and `epicbox.<domain>`, has its
`epicmail.` row in the first part and its `epicbox.` row in the second, so the first part
never says one relay twice.
Under an Epicmail part the classic part is folded on load, at every width: its band stays,
with a count of how many of its relays are online in place of the rows. It follows the
group rule: a part with a relay that is not online stays open, opens itself if a fault
appears, and is never folded back on a reader who opened it. With JavaScript off it is
open. A board with no Epicmail relay shows the classic part open, as the whole table.

**A pool row shows miners, last block and hashrate by algorithm.** Every pool's API is
read into one shape, so the row is the same whichever pool it is. Hashrate is two columns,
RandomX and ProgPow, in the slots a node uses for version and peers; there is no total,
because the algorithms are different units of work and their sum is the ProgPow figure.
Cuckoo is not on the page; it is in status.json. Workers, the fee, the payout schemes,
the height of the last block found and, where the pool states it, the height of its own
node are in the row's panel. The pool
table divides the four metric tracks to suit these values and keeps their combined width,
so Location and every column after it line up with the other two tables. On a phone the
row keeps four cells and the panel carries the hashrate.

**Pools are shown most important first, three open.** The board's pool table lists the
pools by the blocks they found in the last 24 hours, as the chain confirms them (see
`mining.py`), then by ProgPow hashrate. The first three are rows as before; the rest are a
second part of the same table, folded at every width under a band that says how many more
there are and how many answer, with a link to the mining page. Unlike the classic relays it
stays folded when one of them is not online: a small pool that stops answering is common and
costs only its own miners, so the count turns to the warning colour instead of opening.

**Idle pools are dimmed and last.** A pool is idle when the chain confirms no block from it
in 24 hours, or it is down or has no API (`render.pool_idle`; the explorer's Mining page uses
the same rule). On the board idle pools are never among the three open ones: they are the
last rows of the folded part, dimmed. On `/mining` they leave the per-algorithm cards and fold
at the foot of the table under their count (open with JavaScript off), and come last in the
details. A stale pool that found blocks is not idle. When every pool is idle, none is folded.

**The mining page compares pools.** `/mining` has three parts, the telling one first: per
algorithm, who found the blocks (a bar of shares, the pools with something on that algorithm
and "Others" for what no listed pool claims, and each pool's hashrate over 24 hours); one
table of every pool, ranked; and each pool's details folded (`<details>`, no script). Pools
are told apart by tone of the ink, strongest first and never full strength: a share is not a
state, so it takes no state colour, and gold stays the brand's. The charts are inline SVG
with their geometry in attributes, because the CSP allows no inline style.

**The quick node check sits beside the verdict.** On a wide screen it takes the right half
of the hero, which was empty; below 1100px it follows the verdict, facts and freshness line
and precedes the node list — network first, then "is it my node", then the list. Closed it
is a title, a field and a button, with "node address or IP" as the only instruction; it opens downward with the result, closes on × or Escape,
and works as a plain form post with JavaScript off.

## Colour

| Token | Job |
| --- | --- |
| `--rest-*` | Healthy. Desaturated grey-green. Dots, state words, history bars. |
| `--ok-*` | Reserved for the single accented word in the verdict. |
| `--warn-*` | Degraded, a certificate inside 14 days, a version behind the release, a slow latency bar. |
| `--danger-*` | Down, failed checks, an unreachable host. |
| `--primary` / `--mark` | Gold. Brand and focus, never state. |
| `--em-body` / `--em-flap` | The Epicmail envelope's two strokes, from the Epicmail repository's light and dark icons. Used only in that mark. |

The Epicmail band in the relay table and the Epicmail block in a relay's panel use the page's own type, hairlines and gold link colour;
the envelope's blue flap is the only new hue, and it stays inside the 14-20px mark.

Healthy is deliberately dull. Saturated hues are a budget, and spending them on the
common case leaves nothing for the exceptional one.

**State is never carried by colour alone.** Every light has a word beside it in the visible
text and in its `aria-label`; an out-of-date version carries a dotted underline as well as
a hue. A board read under stress has to survive colour-vision deficiency and a monochrome
screenshot pasted into a chat.

## Type

- **Display:** Montserrat, self-hosted, OFL 1.1. **This is the known weak point of the
  system** — it is one of the most-served faces on the web and the geometric sans every
  model reaches for. It is anonymous rather than bad, and replacing it is the one
  outstanding design decision. Self-hosting is binding whatever replaces it: no reader's
  address is disclosed to a third party for a typeface.
- **UI:** system stack. Nothing is gained by shipping a second webfont for body copy.
- **Mono:** JetBrains Mono ahead of a system fallback, for every measurement — heights,
  hashes, latencies, versions, uptimes. Unambiguous zero and distinguishable `l/1/I` matter
  when most of the page is numbers. Monospace here is data, not costume.
- **Labels are sentence case**, the hero's four facts and the row panel's labels included.
  They used to be uppercase and letterspaced, twenty-seven of them on one screen, which
  became a texture the eye slid off and spent the one treatment that could have marked
  something as important.
- Tabular numerals everywhere a column of figures appears, so a changing digit does not
  shift the column.

## Layout

- Wide tables are one CSS grid per group, declared on the `<ul>`, with every row and the
  header on `grid-template-columns: subgrid`. Alignment is structural, not coincidental.
  Before this each `.row` was its own grid computing its own `auto` widths, so no column
  ever aligned across rows — measured, not assumed.
- The three groups are not equal weight. Public nodes is primary; relays and pools are
  secondary, with smaller dimmer headings. A forked chain breaks everything, a dead relay
  breaks one transport, a dead pool costs its own miners — and the health score already
  excludes relays and pools for exactly that reason.
- Facts are weighted, not tiled. Chain tip is set large and first; node, relay and pool
  counts are supporting figures beside it. Five equal cells was the hero-metric template
  and left the reader to work out which number mattered.

## Motion

One authored moment: a slow pulse on the healthy traffic light, so a live page is
distinguishable from a screenshot or a frozen tab. Everything else is a colour or width
transition at `--dur`, plus the quick check's result opening (rows `0fr → 1fr` and a fade,
240ms). `prefers-reduced-motion` removes all of it.

The Rates page has the one exception: a slowly turning globe of dots in the hero, with up
to four labels at a time giving the price of 1 EPIC in a local currency. It is decoration
over prices the page already lists, so it is built to cost little and to give way. It
draws 30 frames a second on a 2D canvas, and nothing while it is paused, out of view or
in a hidden tab. With `prefers-reduced-motion` it is a still frame with a play button.
If its script, stylesheet or data are missing, or it fails three times running, it
removes itself and the server-rendered list of prices stays in its place.
`rates_globe_enabled` in the config leaves it out of the page.

## Touch

Every control on the phone layout is at least 44px tall: the section tabs, the network
segments (their target reaches the control's outer edge), the theme toggle, the row
expander, the fold headings, the check field and buttons, the footer links. The top bar is
two rows on a phone — network and theme, then the sections as a tab strip — and is not
pinned, so it does not hold a fifth of an 844px screen.

## Constraints that shape all of the above

- **No build step, no client framework, no CDN.** Hand-written CSS, vanilla JS, every
  asset local.
- **The page must be correct at serve time with JavaScript blocked.** JS ticks timestamps,
  patches numbers from the API, restores the theme, sorts columns and runs the opt-in
  connection check. All are enhancements; none is required for the board to be right.
- **No inline styles.** The CSP has `style-src 'self'` with no `unsafe-inline`, so a
  `style=` attribute is silently dropped. Anything dynamic ships as a class — which is why
  latency bar widths are quantised to twenty 5% steps.
- **No rare Unicode as iconography.** Flags and icons are inline SVG. Regional-indicator
  emoji do not render at all in Chrome on Windows and fall back to boxes on minimal font
  sets, and a sort arrow is drawn with borders rather than a glyph for the same reason.
- Both themes are first-class; theme is a persisted reader choice, not a canonical
  rendering.

## Known open items

1. **The display face.** Montserrat should be replaced by something chosen, self-hosted,
   with a usable licence. This is the last remaining finding from the deterministic
   detector and the single largest thing still making the page look generic.
2. Latency bars appear on desktop only, and from 1080px: between 900 and 1079 the bar and
   the recent-checks strip give way so the State column is never clipped. On a phone the
   number stands alone, which is acceptable but not equivalent.
