# CHY · 智能时间轴画布

一个单文件 HTML/CSS/JS 的交互式时间轴与知识画布：可拖拽画布、时间轴、内容段 / 时间点 / 时间段、连线卡片与便签、AI 对话节点、图片与文件节点、多画布管理，并支持深色主题与本地持久化。

## 目录结构

```
.
├── index.html    # 完整前端（单文件，无外部依赖）
├── server.py     # 可选本地服务：数据持久化、文件上传、AI / 图片代理（Python 标准库）
├── .gitignore    # 忽略本地数据与缓存
├── .nojekyll     # GitHub Pages 静态直出
└── LICENSE       # MIT
```

## 运行方式

### 方式一：直接用浏览器打开（或部署到 GitHub Pages）

双击 `index.html` 即可使用；数据保存在浏览器 `localStorage`。
此模式下文件上传、服务端图片搜索与文件持久化不可用，其余画布功能正常。

部署到 GitHub Pages：仓库 `Settings → Pages → Build and deployment → Deploy from a branch`，选择分支与 `/ (root)` 即可。

### 方式二：本地服务（推荐，功能完整）

```bash
python server.py
# 打开 http://127.0.0.1:8765/
```

可选参数：

```bash
python server.py --port 9000 --data-dir ./mydata
```

服务仅监听 `127.0.0.1`，数据写入 `data/data.json` 与 `data/files/`。该目录已被 `.gitignore` 忽略，不会随仓库提交。

## AI 功能说明

在页面右上角「设置」中填写 OpenAI 兼容接口地址、API Key 与模型名（如 `deepseek-chat`）。
密钥只保存在本地浏览器 `localStorage` 或本地 `data/data.json`，不会上传到任何第三方服务器。

> 请勿将填写过 API Key 的 `data.json` 提交到 Git 仓库。公开仓库会触发 GitHub Secret Scanning 告警，密钥也可能被滥用；如曾误提交，请立即在服务商处吊销并轮换密钥，再清理 Git 历史。

## 推送到 GitHub

```bash
git init
git add .
git commit -m "Initial release: CHY timeline canvas"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

## 许可

MIT License，详见 [LICENSE](./LICENSE)。
