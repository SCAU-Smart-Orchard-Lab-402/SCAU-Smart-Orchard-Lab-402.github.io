# SCAU Smart Orchard Lab 402 · Open Embodied Platform

实验室公开网站：<https://scau-smart-orchard-lab-402.github.io/>

## 页面内容

- 硬件无关的开放具身智能平台定位
- Robot Adapter、LeRobot、训练镜像与策略运行时架构
- 可二次开发的数据采集、训练和部署工作流
- TRON2 荔枝采摘旗舰案例与公开数据快照
- π0.5 当前能力，以及仿真、更多 VLA 和强化学习路线图

## 本地预览

网站为无构建依赖的静态页面。在仓库目录执行：

```bash
python3 -m http.server 8000
```

然后访问 <http://localhost:8000>。

## 文件结构

```text
.
├── index.html
├── styles.css
├── platform.css
├── script.js
├── dashboard.js
├── data/
│   └── lab-stats.json
└── assets/
    ├── favicon.svg
    ├── tron2-lychee-demo-1.5x.mp4
    └── tron2-lychee-poster.jpg
```

视频已经编码为 H.264/AAC，并在文件层面加速至原始素材的 1.5 倍。