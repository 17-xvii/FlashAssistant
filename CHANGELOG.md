# Changelog

> 本项目遵循语义化版本号（`MAJOR.MINOR.PATCH`）。后续每次小修改均同步更新 `src/version.py`、`pyproject.toml` 与本文件并推送到 GitHub。

## [1.1.0] - 2026-12-26

> **阶段说明**：**前期拍摄引导与后期一键校正已明确拆为两个模块**。本版本专注于**前期纯离线安卓 APK（小米澎湃 OS 适配）**与桌面版同步增强；现有内置预设仍待下次漫展实拍进像素蛋糕试修后定型。

### 新增与改进
- **纯离线安卓原生 APK 工程（`android/`）**：
  - C++ NDK 编译正统 **LibRaw 0.21.3**（ARM64），16-bit 无裁切线性解码 `.ARW / .CR2 / .DNG`；
  - Google 官方安卓 **MediaPipe FaceLandmarker**（两段式全图→头肩放大抠双颊）+ **MediaPipe ImageSegmenter**（离线轻量人像分割，提取单边轮廓）；
  - 1:1 移植 `LightingSolver.kt`、`PresetManager.kt`、`SandboxScenarios.kt` 并附 JUnit 闭环单测；
  - SAF `ACTION_OPEN_DOCUMENT` 直读 OTG 读卡器 `.ARW`（零多余存储权限），结果页原生屏幕常亮；
  - GitHub Actions（`.github/workflows/build-android.yml`）云端自动编译并挂载 `FlashAssistant-v1.1.0-arm64.apk`。
- **前期拍摄 4 步引导流**：导入页内置可折叠 4 步操作引导（关闪环境 → 开闪全灯 → 选图按序拧拨轮 → 验收对比）。
- **单边轮廓光方向配置 `rim_side`**：预设支持 `auto_opposite`（默认背光侧）/ `left` / `right`，同步修正沙盒示意图为单边弧线。
- **验收收敛对比条**：点击「再拍一组验收」完成测光后，结果页自动展示「上一轮 vs 本轮」四项 EV 与光比变化。
- **可选 0.0 EV 灰墙/白墙归零标定**：预设抽屉内置可选入口（默认已内置 Sony A7C 标定，不强制）。
- **统一前端桥接层 `web/bridge.js`**：桌面 FastAPI 与安卓离线 WebView 100% 共享同一套 `web/` UI 与 `presets/`。
- **文档更新**：记录“前期/后期双模块划分、后期对标像素蛋糕（PixCake）EV 对齐规划、当前预设待实拍检验定型”。

## [1.0.0] - 2026-12-23

> **重要提示**：本版本为 **早期原型，暂不可用于正式漫展拍摄实战**，且不发布安装包（待 v2 完善后提供）。

### 已有能力（原型）
- 纯离线本地后端（FastAPI + Python 3.13）与独立无黑框桌面窗口封装（自定义图标 + 桌面快捷方式）。
- 确定性线性物理求解器（`src/solver.py`）：原地两连拍四路光强解耦、Sony A7C 1/3 档离散红线优化器（1/160–1/100s，ISO 100–400，禁 ISO 50，默认锁定当前 EXIF 光圈）、实际离散倍率回代反算三灯、轮廓光双模式（`relative_lift` 同区提亮比 + 防过曝天花板 / `absolute_ev`）、7 类现场边界异常矩阵。
- LibRaw 16-bit 无裁切线性解码与 EXIF 一致性校验（`src/radiometry.py`），内置 Sony A7C 与 Canon 5D4 实测参考标定及灰墙单图标定接口。
- 离线语义 ROI 提取（`src/vision.py`）：`RMBG-1.4` 主体分割 + 两段式 `MediaPipe FaceLandmarker`（全图 → 头肩放大）双颊凸包纯皮肤采样 + 背光侧单边轮廓环带。
- 彻底外置的热换预设系统（`presets/*.json`）：内置 `vision_log_input_v1`（默认）与 `bright_airy_3light_v1`，支持导入/导出/另存/覆盖/恢复出厂及 JSON 新增未知字段自动渲染表单。
- 6 个内置物理沙盒场景与单图诊断模式。
- 暗色测光表 UI（原生 HTML/CSS/JS，零外部 CDN，全部色值集中于 `web/tokens.css`），自适应手机竖屏与桌面双栏。
- 完整交接文档体系（背景语料、工程规范、UI 大纲、v1/v2/v3 路线图）。

### 待验证 / 已知限制
- 尚未完成真实同机位两连拍 `.ARW` 闭环实拍验证。
- 尚未完成 Sony A7C `0.0 EV` 灰墙单图标定与安卓真机 Chrome 测试。
- 手动拖拽 4 个采样圆点纠偏功能为占位入口（计划 v2 实现）。
- 暂不提供打包安装包 / `.apk`。
