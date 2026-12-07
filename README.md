# CET Studio · 四六级真题研习室

> 一款克制、零广告、纸墨答题卡美学的大学英语四六级（CET-4 / CET-6）真题精讲与云同步刷题工作台。
>
> 🌐 **在线体验**：https://cet.pppday.com

---

## 📸 界面预览

| 首页 · 纸墨答题卡视觉 | 精读工作台 · 原文溯源定位 + 即点即查词典 + AI 朗读 |
| :---: | :---: |
| ![CET Studio 首页](docs/screenshots/landing.png) | ![CET Studio 阅读精讲工作台](docs/screenshots/studio-reading.png) |

---

## ✨ 核心特性

- **纸墨答题卡美学 + 暗黑护眼模式**：基于 2B 铅墨深灰与暖纸底色设计，支持桌面端与手机端自适应布局，支持全站中/英文界面切换。
- **全六大题型沉浸式研习**：写作提纲与范文、分章精听与盲听听写、选词填空、长篇阅读匹配、仔细阅读、段落逐句翻译精讲。
- **四维精讲与原文溯源定位**：答案解析支持定位 / 信号词 / 同义替换 / 排除法四维拆解，并可一键高亮溯源至原文依据句。
- **710 分全真模考与答题卡矩阵**：沉浸式计时模考，交卷即时生成 710 分制成绩单与各题型正确率分布。
- **即点即查词典 + 个人生词本 / 错题本**：阅读文章、选项与听力原文全词可点查，支持划词/短语一键收藏并全站高亮标注。
- **Local-First 本地优先 + SQLite WAL 云同步**：做题记录先秒存浏览器 `localStorage`，停止操作 5 秒后静默增量同步至 FastAPI + SQLite WAL 后端，单核低配 VPS 也能轻松扛住高并发。

---

## 🏗️ 技术架构

```text
Browser (Single-File Vanilla HTML/CSS/JS · Zero Build Step)
  ├── Local-First Store (localStorage + 5s Debounced Sync + pagehide Flush)
  ├── Static Paper Bundles (data/boot.js + Lazy-Loaded papers/*.js)
  └── Nginx Reverse Proxy & Static Edge Cache
        └── FastAPI + Uvicorn + Pydantic + SQLite (WAL Mode)
              ├── Auth (PBKDF2-HMAC-SHA256 + HMAC-SHA256 Signed Token)
              ├── Cloud Sync & Timestamp-Based Multi-Device Merge
              ├── Translate Proxy (In-Memory LRU Cache)
              └── Optional Neural TTS Proxy (edge-tts + Disk Cache)
```

---

## 📁 目录结构

```text
CET-Studio/
├── frontend/                  # 零构建纯前端静态目录
│   ├── index.html             # 核心应用单文件
│   ├── favicon.svg / .ico
│   └── data/                  # 开源示范样卷数据（CET-4 & CET-6 各 1 套原创示例）
│       ├── boot.js
│       ├── dict.js
│       ├── papers/2026-06-1.js
│       └── cet6/
├── backend/                   # 轻量 FastAPI 云同步后端
│   ├── main.py                # 认证、云同步合并、统计、翻译代理与可选 TTS
│   ├── requirements.txt
│   └── .env.example
└── deploy/                    # 生产部署参考模板
    ├── nginx.example.conf
    └── cet-api.service.example
```

---

## 🚀 快速本地启动

### 1. 纯前端本地预览（开箱即用，自带示范样卷）

```bash
cd frontend
python -m http.server 8080
```

浏览器打开 `http://127.0.0.1:8080` 即可直接体验全部界面交互、示例样卷刷题、错题本、生词本与模考计分（游客模式数据保存在本地 `localStorage`）。

### 2. 启动云同步后端（可选）

```bash
cd backend
python -m venv venv
# Windows: venv\Scripts\activate
# Linux/macOS: source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 修改 .env 中的 CET_JWT_SECRET 与 CET_ADMIN_USER

uvicorn main:app --host 127.0.0.1 --port 8095 --workers 1
```

生产环境推荐使用 Nginx 将静态目录 `frontend/` 与 `/api/cet/` 反向代理挂载在同一域名下，配置模板见 [`deploy/nginx.example.conf`](deploy/nginx.example.conf)。

---

## 📦 自定义题库数据结构

出于版权合规与仓库体积考虑，本公开仓库**不包含真实历年四六级考试真题文本、听力原声音频及原卷 PDF**，仅内置 1 套原创合成的示范样卷（`frontend/data/papers/2026-06-1.js` 与 `frontend/data/cet6/papers/2026-06-1.js`）供开发、学习与二次部署参考。

你可以对照示范文件的 JSON 结构自行准备并放入 `frontend/data/` 目录：
- `boot.js`：声明 `window.__CET4_INDEX`（套卷目录）、`window.__CET4_AUDIO`（章节时间戳）与 `window.__CET4_PDF_MAP`；
- `papers/<paper-id>.js`：按需懒加载单套试卷的 `questions`、`subjective` 与 `transcript`；
- `audio/<paper-id>.mp4`（或 `.m4a`）：对应套卷的听力音频文件。

---

## 📄 开源协议与作者

- **Author**: [ppday](https://github.com/pppday) · `zhaolan@pppday.com`
- **Live Site**: https://cet.pppday.com
- **License**: [MIT License](LICENSE)

如果这个项目对你的备考或开发有帮助，欢迎点一颗 **Star ⭐** 支持！
