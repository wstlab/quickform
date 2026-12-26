# 中国大陆可用 CDN 资源清单

> 所有资源均通过 jsdelivr.net 加载，在中国大陆访问稳定。

## CSS 框架

### Tailwind CSS（推荐，最常用）
```html
<script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script>
```

### Bootstrap 5
```html
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap@5/dist/css/bootstrap.min.css">
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5/dist/js/bootstrap.bundle.min.js"></script>
```

---

## JavaScript 框架

### Alpine.js（轻量响应式，推荐用于教学工具）
```html
<script defer src="https://cdn.jsdelivr.net/npm/alpinejs@3/dist/cdn.min.js"></script>
```

### Vue 3（CDN 模式）
```html
<script src="https://cdn.jsdelivr.net/npm/vue@3/dist/vue.global.prod.js"></script>
```

---

## 图表库

### ECharts 5（推荐，百度出品，国内访问极快）
```html
<!-- 完整版 -->
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<!-- 精简版（无地图） -->
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.common.min.js"></script>
```

### Chart.js（备选）
```html
<script src="https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"></script>
```

### Mermaid（流程图 / 甘特图 / 思维导图，推荐本地 vendor）

已随项目内置于 `static/vendor/mermaid/mermaid.min.js`（v11.17.2，暴露全局 `mermaid`）。生成页面放在 `static/assets/` 时，用相对路径引用；加载失败自动回退 CDN：

```html
<script src="../vendor/mermaid/mermaid.min.js"
        onerror="this.onerror=null;this.src='https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js'"></script>
<script>
  // 仅当需要流程图/甘特图/思维导图时才引入上面的 script（约 3.5MB）
  (function () {
    if (typeof mermaid === 'undefined') {
      document.querySelectorAll('pre.mermaid').forEach(function (el) {
        el.innerHTML = '<div style="padding:16px;border:1px dashed #f59e0b;color:#f59e0b;border-radius:8px">'
          + '图表组件未加载成功：请确认 static/vendor/mermaid/mermaid.min.js 存在，'
          + '或改用联网环境让 CDN 回退生效。</div>';
      });
      return;
    }
    // securityLevel 保持 strict，避免学生姓名等动态数据被当成 HTML 注入
    mermaid.initialize({ startOnLoad: true, theme: 'dark', securityLevel: 'strict' });
    // 脚本在页面末尾加载时 DOMContentLoaded 可能已触发，手动补一次渲染
    if (document.readyState === 'complete') mermaid.run();
  })();
</script>
```

语法示意（写在 `<pre class="mermaid">...</pre>` 里）：

```html
<!-- 流程图 -->
<pre class="mermaid">flowchart TD
  A[开始] --> B{判断} -->|是| C[通过]
  B -->|否| D[重做]</pre>

<!-- 甘特图 -->
<pre class="mermaid">gantt
  title 复习计划
  dateFormat YYYY-MM-DD
  section 语文
  背书 :a1, 2026-12-01, 3d
  section 数学
  刷题 :a2, after a1, 5d</pre>

<!-- 思维导图 -->
<pre class="mermaid">mindmap
  root((中心主题))
    分支一
      子节点
    分支二</pre>
```

> 离线内网环境请只用本地 `../vendor/mermaid/mermaid.min.js`，不要依赖 CDN。

---

## 图标库

### Font Awesome 6（免费版）
```html
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fortawesome/fontawesome-free@6/css/all.min.css">
```

### Remix Icon（国产图标库，备选）
```html
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/remixicon@4/fonts/remixicon.css">
```

---

## 动画库

### Animate.css
```html
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/animate.css@4/animate.min.css">
```

---

## 字体（注意：Google Fonts 在国内无法访问）

### 推荐方案：使用系统字体栈
```css
body {
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", 
               "Helvetica Neue", Arial, sans-serif;
}
```

### 或使用字体 CDN（中国可用）
```html
<!-- 思源黑体 via jsdelivr -->
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/noto-sans-sc@5/index.min.css">
```

---

## 不可用资源（避免使用）

❌ `fonts.googleapis.com` — Google Fonts，国内无法访问
❌ `ajax.googleapis.com` — Google CDN，国内无法访问
❌ `unpkg.com` — 部分地区不稳定
❌ `cdnjs.cloudflare.com` — Cloudflare CDN，部分地区不稳定
❌ `stackpath.bootstrapcdn.com` — 国内访问慢
