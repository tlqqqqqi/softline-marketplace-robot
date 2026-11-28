# DESIGN.md - web UI of the marketplace robot

The manager's workbench: a dense business UI for a desktop PC, still usable on a phone. UI copy is Russian;
this document is English. No emoji anywhere. Tokens live in `webapp/src/app/tokens.css`; components use only
tokens, never raw colors.

## Brand cues

Taken from the public softline.ru home page (most frequent colors in its inline CSS, font-family declarations).
Only colors and the type choice are reused; no Softline logo, images or icons are copied. The header shows a text
wordmark «Робот маркетплейсов ПО».

| Cue | Value on softline.ru | Use here |
|---|---|---|
| Brand crimson | `#a50f2d` (hover `#be042f`) | primary actions, active nav, 5/5 badge |
| Ink | `#212424` | body text |
| Slate | `#40454e`, `#697279` | secondary and muted text |
| Lines | `#d2dce5`, `#e5e9f1` | borders, table rules |
| Canvas | `#f2f5f8` | page background behind white surfaces |
| Typeface | Manrope | everything (Google Fonts, 400/500/600/700) |

## Tokens (light theme first)

```css
:root {
  --c-brand: #a50f2d;  --c-brand-hover: #be042f;  --c-brand-soft: #f9e8ec;
  --c-ink: #212424;    --c-ink-2: #40454e;        --c-muted: #5f676e;
  --c-line: #d2dce5;   --c-line-soft: #e5e9f1;
  --c-bg: #f2f5f8;     --c-surface: #ffffff;      --c-surface-2: #f7f9fb;
  --c-ok: #1f7a4d;     --c-ok-soft: #e3f3ea;
  --c-warn: #9a6300;   --c-warn-soft: #fdf1d8;
  --c-bad: #b3261e;    --c-bad-soft: #fbe5e3;
  --c-unknown: #5f676e; --c-unknown-soft: #eceff3;
  --c-brand-fill: #a50f2d; --c-brand-fill-hover: #be042f; --c-on-brand: #ffffff; /* filled surfaces under white text */
  --font: Manrope, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  --fs-xs: 11px; --fs-s: 12px; --fs-m: 14px; --fs-l: 16px; --fs-xl: 20px; --fs-xxl: 26px;
  --sp-1: 4px; --sp-2: 8px; --sp-3: 12px; --sp-4: 16px; --sp-5: 24px; --sp-6: 32px;
  --r-s: 4px; --r-m: 8px;
  --shadow: 0 1px 2px rgba(33,36,36,.06), 0 2px 8px rgba(33,36,36,.04);
}
```

Dark theme: same names redefined under `prefers-color-scheme: dark` (canvas `#15181b`, surface `#1e2226`,
ink `#e8ecef`, brand text lifted to `#f06a82` and brand fill `#c4304d` so both pass WCAG AA 4.5:1). Optional; light is the reference.

## Type and density

- Body 14px / 1.45, tables 13px, numbers `font-variant-numeric: tabular-nums`, right-aligned.
- Headings: page title 20px/700, section 16px/600, labels 12px/600 uppercase-free (sentence case) in `--c-muted`.
- Table rows 36px tall on desktop; no zebra, 1px `--c-line-soft` rules; row hover `--c-surface-2`.

## Layout

- Top bar (52px, white, bottom rule): wordmark, nav (Сделки, Исключённые, Статистика, Площадки, Настройки),
  Excel export link. Active nav item: crimson text with a 2px crimson underline.
- Content max-width 1280px, 24px gutter desktop, 16px on phones.
- Below 720px: nav scrolls horizontally; tables become stacked cards (each row a block with label/value pairs);
  no horizontal page scroll.

## Components

- **Fit badge** `x/5`: pill, 5/5 crimson filled white text, 4/5 crimson outline, 3/5 and below neutral outline.
- **State chip** for checks: pass «да» (ok), fail «нет» (bad), unknown «не раскрыто» (unknown). Always with text,
  never color alone.
- **Countdown**: «3 д 7 ч» to the КП deadline; under 24 h in `--c-bad`, under 72 h in `--c-warn`.
- **Money**: «184 500 ₽», Russian grouping, two decimals only when non-zero kopecks. `null` reads «не раскрыто».
- **Estimate flag**: margin and headroom carry a small «оценка» label.
- **Evidence**: quote in a left-ruled block (`--c-line`, 3px), source kind and a «Источник» link opening a new tab.
- **Needs-check flag**: warn chip «проверить» next to a matched SKU.
- **Buttons**: primary crimson filled; secondary white with `--c-line` border; 32px tall; focus ring 2px brand.
- **Segmented filter**: fit 5/5 · от 4/5 · от 3/5 · все.
- **States**: loading «Загрузка...», empty explains why and what to do, error «Не удалось загрузить» + «Повторить».

## Screens

Сделки (ranked list), Сделка (facts, checks, items, margin, КП), Исключённые, Статистика (funnel, per platform,
value), Площадки (activity), Настройки (threshold, vendor discounts), Вход.
