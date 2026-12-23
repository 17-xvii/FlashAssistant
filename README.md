# FlashAssistant

> [!WARNING]
> **当前版本：`v1.0.0`（早期原型 · 暂不可用于正式拍摄实战）**
> 本版本仅用于验证物理求解、视觉定位与交互原型，尚未完成真实同机位两连拍 `.ARW` 闭环实拍测试。**本版暂不提供打包安装包 / `.apk`**，待 v2 完善后发布。

漫展无高速同步（No-HSS）离机闪智能调光助手。采用**同机位原地两连拍（纯环境 + 全灯）**的确定性线性光强解耦算法，零大模型、零云端 API、离线运行，帮助摄影师快速得出机身参数与三盏闪光灯的精确调档建议。

## 运行方式（源码运行）

- **环境准备**（Python 3.11+）：
  ```powershell
  uv venv .venv
  uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
  ```
- **独立桌面窗口启动（Windows 无黑框）**：
  ```powershell
  .venv\Scripts\pythonw.exe src\desktop_app.py
  ```
  （本机已创建桌面快捷方式 `FlashAssistant.lnk`，双击即可启动；关闭窗口后后台服务自动退出。）
- **命令行调试启动**：双击 [start_demo.bat](start_demo.bat)，或：
  ```powershell
  .venv\Scripts\python.exe -m uvicorn src.app:app --host 0.0.0.0 --port 8765
  ```
- **安卓手机局域网访问**：手机与电脑连同一 Wi-Fi / 热点后，打开右上角齿轮抽屉底部显示的局域网地址即可竖屏查看。

> 首次运行人脸检测时，若 `models/face_landmarker.task` 不存在会自动尝试下载；`RMBG-1.4` ONNX 首次推理时由 HuggingFace Hub 自动缓存至本机。

## 项目文档索引

| 顺序 | 文档 | 说明 |
|---:|---|---|
| 1 | [USER_BACKGROUND_CORPUS.md](docs/USER_BACKGROUND_CORPUS.md) | 拍摄背景、器材约束、后期管线（ACR/像素蛋糕 + Vision Log + PS 色阶 23/1.00/222）与实测样本数据 |
| 2 | [HANDOVER_SPEC.md](docs/HANDOVER_SPEC.md) | 物理硬红线、双图解耦与离散回代公式、轮廓光单边双模式、7 类异常矩阵与接手禁忌 |
| 3 | [UI_DESIGN_OUTLINE.md](docs/UI_DESIGN_OUTLINE.md) | 暗馆测光表审美规范、色彩令牌约束与三态单页设计（附预览 [mockup.png](docs/mockup.png)） |
| 4 | [ROADMAP.md](docs/ROADMAP.md) | v1 已完成与待验证项、v2 安卓单机版、v3 废片拯救工作站（自动回纠预设 + `.xmp` + 批量 16-bit TIFF） |
| 5 | [CHANGELOG.md](CHANGELOG.md) | 版本变更记录 |

## 目录结构

- `src/`：`version.py`（版本单一真源）、`desktop_app.py`（无黑框桌面封装）、`config.py`（动态预设与 Schema）、`solver.py`（纯物理求解器）、`radiometry.py`（LibRaw 16-bit 无裁切解码与 EXIF）、`vision.py`（MediaPipe + RMBG-1.4 离线 ROI）、`sandbox.py`（6 个物理沙盒场景）、`app.py`（FastAPI 服务）
- `web/`：暗色测光表 UI（原生 HTML/CSS/JS，零外部 CDN，全部色值集中于 `tokens.css`）
- `presets/`：外置热换预设 JSON（`_defaults/` 保存出厂副本）与 `camera_calibrations.json`
- `assets/`：多分辨率应用图标（`icon.ico`、`icon_256.png`）
- `scripts/`：`build_icon.py`（生成图标）、`bump_version.py`（一键同步版本号与 CHANGELOG）
- `tests/`：物理求解器闭环与 API 集成测试

## 测试与版本升级

```powershell
# 运行自动化测试
.venv\Scripts\pytest.exe -v

# 小修改后升级版本号（同步更新 src/version.py、pyproject.toml、CHANGELOG.md）
.venv\Scripts\python.exe scripts\bump_version.py 1.0.1 "本次修改说明"
git add -A
git commit -m "chore: release v1.0.1 - 本次修改说明"
git tag -a v1.0.1 -m "FlashAssistant v1.0.1"
git push origin main --tags
```
