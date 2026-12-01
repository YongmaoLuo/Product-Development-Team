# 前端依赖（已固化进仓库）

这里的四个文件从 npm registry（通过 unpkg 这个 npm CDN）下载，并**提交进仓库**。
文档站点由 GitHub Pages 从一次普通的 `mkdocs build` 发布，所以如果用
`<script src="https://…">` 指向 CDN，地图就会在读者打开页面时依赖网络。
把文件放进仓库，页面就能离线工作，构建也是自洽的。

**不要手改这些文件** —— 需要更新时请重新下载，并同步更新本文件。

| 文件 | 包 | 版本 | 来源 URL | sha256 |
|---|---|---|---|---|
| `cytoscape.min.js` | `cytoscape` | 3.35.0 | https://unpkg.com/cytoscape@3.35.0/dist/cytoscape.min.js | `71fa9ebec21a7ca2c40cff6aacc30d1f6464e363662ad4b2c197e1adc770cd94` |
| `cytoscape-fcose.min.js` | `cytoscape-fcose` | 2.2.0 | https://unpkg.com/cytoscape-fcose@2.2.0/cytoscape-fcose.js | `4b1cab218d74996aa59cd8473f9239cc6398b8c1774d84d7e59ad9a68959cb57` |
| `cose-base.min.js` | `cose-base` | 2.2.0 | https://unpkg.com/cose-base@2.2.0/cose-base.js | `7cae9509bd36235a63a85e71c8d9fa2cd0bc1d0c1ecc5b5a737976f39d040ddf` |
| `layout-base.min.js` | `layout-base` | 2.0.1 | https://unpkg.com/layout-base@2.0.1/layout-base.js | `ec15ab5df9af3f20708f4faab994accf91cda71848cd5bb10a23432cc50b6745` |

## 加载顺序

`cytoscape-fcose` 与 `cose-base` 是把依赖外置的 webpack UMD 包，它们从全局对象上
读依赖，所以顺序有讲究：

```html
<script src="vendor/cytoscape.min.js"></script>       <!-- 注册 window.cytoscape -->
<script src="vendor/layout-base.min.js"></script>      <!-- 注册 window.layoutBase -->
<script src="vendor/cose-base.min.js"></script>        <!-- 注册 window.coseBase -->
<script src="vendor/cytoscape-fcose.min.js"></script>  <!-- 注册 window.cytoscapeFcose -->
```

`cytoscape-fcose` 在加载时就会调用 `cytoscape('layout', 'fcose', …)`，所以 cytoscape
本身必须先在；`cose-base` 又需要 `layout-base` 先在。

如果 fcose 包缺失或没有注册成功，`app.js` 会退回 cytoscape 自带的 `cose` 布局 ——
地图照样能画出来，只是排布没那么好看。

## 许可

四个包都采用 MIT 许可。

* cytoscape — Copyright (c) 2016-2024, The Cytoscape Consortium.
  <https://github.com/cytoscape/cytoscape.js>
* cytoscape-fcose — Copyright (c) 2016-2021, The Cytoscape Consortium.
  <https://github.com/cytoscape/cytoscape.js-fcose>
* cose-base — Copyright (c) 2016-2021, The Cytoscape Consortium.
  <https://github.com/cytoscape/cose-base>
* layout-base — Copyright (c) 2016-2021, The Cytoscape Consortium.
  <https://github.com/cytoscape/layout-base>

MIT 许可全文在各自 npm 包里的 `LICENSE` 文件中。
