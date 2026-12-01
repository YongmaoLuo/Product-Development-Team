# Vendored front-end libraries

These four files are downloaded from the npm registry (through the unpkg
npm CDN) and **committed to the repository**.  The documentation site is
published by GitHub Pages from a plain `mkdocs build`, so a CDN `<script
src="https://…">` would make the map depend on the network at view time.
Keeping the files here makes the page work offline and makes the build
hermetic.

Do not edit these files by hand — re-download them and update this file.

| file | package | version | source URL | sha256 |
|---|---|---|---|---|
| `cytoscape.min.js` | `cytoscape` | 3.35.0 | https://unpkg.com/cytoscape@3.35.0/dist/cytoscape.min.js | `71fa9ebec21a7ca2c40cff6aacc30d1f6464e363662ad4b2c197e1adc770cd94` |
| `cytoscape-fcose.min.js` | `cytoscape-fcose` | 2.2.0 | https://unpkg.com/cytoscape-fcose@2.2.0/cytoscape-fcose.js | `4b1cab218d74996aa59cd8473f9239cc6398b8c1774d84d7e59ad9a68959cb57` |
| `cose-base.min.js` | `cose-base` | 2.2.0 | https://unpkg.com/cose-base@2.2.0/cose-base.js | `7cae9509bd36235a63a85e71c8d9fa2cd0bc1d0c1ecc5b5a737976f39d040ddf` |
| `layout-base.min.js` | `layout-base` | 2.0.1 | https://unpkg.com/layout-base@2.0.1/layout-base.js | `ec15ab5df9af3f20708f4faab994accf91cda71848cd5bb10a23432cc50b6745` |

## Load order

`cytoscape-fcose` and `cose-base` are webpack UMD bundles that *externalise*
their dependency and read it off the global object, so the order matters:

```html
<script src="vendor/cytoscape.min.js"></script>       <!-- registers window.cytoscape -->
<script src="vendor/layout-base.min.js"></script>      <!-- registers window.layoutBase -->
<script src="vendor/cose-base.min.js"></script>        <!-- registers window.coseBase -->
<script src="vendor/cytoscape-fcose.min.js"></script>  <!-- registers window.cytoscapeFcose -->
```

`cytoscape-fcose` calls `cytoscape('layout', 'fcose', …)` at load time, so
cytoscape itself has to be there first; `cose-base` in turn needs
`layout-base` before it.

If the fcose bundle is missing or fails to register, `app.js` falls back to
cytoscape's built-in `cose` layout — the map still renders, just with a
different (and slightly less pretty) arrangement.

## Licence

All four packages are distributed under the MIT licence.

* cytoscape — Copyright (c) 2016-2024, The Cytoscape Consortium.
  <https://github.com/cytoscape/cytoscape.js>
* cytoscape-fcose — Copyright (c) 2016-2021, The Cytoscape Consortium.
  <https://github.com/cytoscape/cytoscape.js-fcose>
* cose-base — Copyright (c) 2016-2021, The Cytoscape Consortium.
  <https://github.com/cytoscape/cose-base>
* layout-base — Copyright (c) 2016-2021, The Cytoscape Consortium.
  <https://github.com/cytoscape/layout-base>

The MIT licence text is reproduced in each package's own `LICENSE` file in
its npm tarball.
