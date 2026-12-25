Vendored, build-free browser libraries for VPSmith Studio.

Files are fetched once from jsDelivr and committed; the Studio never loads
anything from the network. Sources, versions and licenses:

- codemirror.min.js, codemirror.min.css
  CodeMirror 5.65.18 (MIT) — https://npmjs.com/package/codemirror
  https://cdn.jsdelivr.net/npm/codemirror@5.65.18/lib/codemirror.min.{js,css}
- yaml.min.js
  CodeMirror yaml mode 5.65.18 (MIT)
  https://cdn.jsdelivr.net/npm/codemirror@5.65.18/mode/yaml/yaml.min.js
- show-hint.min.js, show-hint.min.css
  CodeMirror show-hint addon 5.65.18 (MIT)
  https://cdn.jsdelivr.net/npm/codemirror@5.65.18/addon/hint/show-hint.min.{js,css}
  Copyright (C) 2017 by Marijn Haverbeke and others
  License: LICENSE.Codemirror.txt (covers the library, mode, and addon)
- diff2html.min.js, diff2html.min.css
  diff2html 3.4.48 (MIT) — https://npmjs.com/package/diff2html
  https://cdn.jsdelivr.net/npm/diff2html@3.4.48/bundles/js/diff2html.min.js
  https://cdn.jsdelivr.net/npm/diff2html@3.4.48/bundles/css/diff2html.min.css
  Copyright 2014-2016 Rodrigo Fernandes
  License: LICENSE.diff2html.txt

diff2html.min.js bundles two further libraries:

- jsdiff 5.1.0 (BSD-3-Clause) — https://npmjs.com/package/diff
  Copyright (c) 2009-2015, Kevin Decker
  License: LICENSE.jsdiff.txt
- hogan.js 3.0.2 (Apache-2.0) — https://npmjs.com/package/hogan.js
  Copyright 2011 Twitter, Inc.
  License: LICENSE.hogan.txt
