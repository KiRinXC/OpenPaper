# OpenPaper Brand Icon Design

**Date:** 2026-08-21

**Status:** Approved design

## Context

The browser currently has no favicon declaration, so OpenPaper uses the
browser's default tab icon. The application header has a green rounded square
containing the text `OP`, but that mark is not reused by the browser or mobile
home-screen metadata.

## Goals

- Give browser tabs and saved mobile shortcuts a recognizable OpenPaper icon.
- Reuse the same mark in the application header for brand consistency.
- Keep the icon legible at 16x16 pixels and crisp at larger sizes.
- Preserve the existing header dimensions and accessibility labels.

## Design

The mark is a simple open paper on a rounded deep-green square:

- background: the existing `--accent` green (`#14645d`);
- foreground: two ivory paper pages with a visible center fold;
- accent: a small yellow bookmark using the existing `--mark` color
  (`#f3dd91`);
- no letters, thin strokes, or small text that would disappear at favicon size.

The source is an SVG so it remains sharp at browser, header, and high-density
display sizes. The artwork is static and does not introduce animation.

## Integration

- `frontend/public/favicon.svg` is the canonical browser asset.
- `frontend/public/favicon-32x32.png` is the bitmap fallback for older browser
  surfaces.
- `frontend/public/apple-touch-icon.png` is the 180px mobile shortcut asset.
- `frontend/index.html` declares the SVG favicon, PNG fallback, and Apple touch
  icon.
- Both application headers replace the `OP` text inside `.brand-mark` with the
  canonical SVG. The existing 42px box remains stable, so no layout shift is
  introduced.

The header image is decorative because the surrounding brand link already has
an accessible label. The SVG itself is therefore rendered with an empty alt
text and hidden from assistive technology.

## Verification

- Assert all three document link declarations point to existing assets.
- Assert both header variants reuse `/favicon.svg` and retain their existing
  accessible link labels.
- Run the frontend TypeScript check and production Vite build.
- Inspect the generated SVG at 16px, 32px, 42px, and 180px equivalents for
  clear page contours, bookmark visibility, and no clipping.

## Rollout

The icon ships with the frontend bundle and requires no backend or database
changes. Existing cached tabs may continue to show the old default icon until
the browser refreshes its favicon cache.
