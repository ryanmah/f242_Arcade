Third-party web assets served locally so the console works offline
(Steam Deck in Game Mode, LAN-only installs) and inside the in-window portal.

- purecss 3.0.0 (BSD, Yahoo) - `pure-min.css`, `grids-responsive-min.css`
- monaco-editor 0.44.0 (MIT, Microsoft) - `min/vs`, with the unused
  TypeScript/HTML/CSS language services removed (the editor only edits JSON).

Refresh with `npm pack purecss@3.0.0 monaco-editor@0.44.0`.
