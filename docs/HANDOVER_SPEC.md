# 漫展无 HSS 离机闪智能调光辅助系统 — 工程交接规范（MVP v1）

本文档汇总并固化本项目的核心物理定律、离散硬件红线、数学求解模型、实测标定基准与异常处理矩阵。

> **接手必读文档导航**
> 1. 用户背景、原始语料、后期流程与真图实测档案：[USER_BACKGROUND_CORPUS.md](USER_BACKGROUND_CORPUS.md)
> 2. 产品定位与 v1 / v2 / v3 版本路线图（含 V3 废片拯救工作站）：[ROADMAP.md](ROADMAP.md)
> 3. UI 审美规范与页面结构：[UI_DESIGN_OUTLINE.md](UI_DESIGN_OUTLINE.md)（静态预览：[mockup.png](mockup.png)）
>
> **接手须知（绝对禁忌）**
> - **严禁用 VLM / LLM 直接读取 EV 或光比**：测光必须 100% 由确定性 CV 定位 + LibRaw 线性物理方程完成。
> - **严禁把预设数值写死在代码或前端**：所有目标 EV、红线、轮廓模式必须从 `presets/*.json` 动态读取，前端表单自动生成。
> - **轮廓光默认只测背光单边，不是全身一圈**：取主光对侧的头肩上半身边缘环带，并优先采用 `relative_lift`（同区有光/无光提亮比）消除发色/衣色影响。
> - **硬件禁忌**：严禁建议 HSS、严禁推荐扩展 `ISO 50`、严禁建议低于 `1/100s` 拍走动人物、严禁把故意欠曝后期硬拉当作首选。

## 1. 硬件红线与物理约束（HARD CONSTRAINT）

- **基准机身**：Sony A7C（最高闪光同步速度 `1/160s`，默认 1/3 档离散步进）。
- **闪光约束**：所有离机闪均不支持高速同步（HSS），全手动（M 档）输出。
- **物理定律**：
  - 在 `<= 1/160s` 同步速度内，快门速度仅改变持续环境光，不影响闪光灯曝光。
  - ISO 与光圈等比同时影响环境光与闪光灯。
  - 光线叠加严格遵守线性光强相加：`I = 2^EV`，`EV = log2(I)`，严禁直接用 EV 加减估算补光档位。
- **离散安全区间**：
  - 快门 `S`：`[1/160, 1/125, 1/100]`（严禁快于 `1/160s` 或慢于 `1/100s`）。
  - ISO：`[100, 125, 160, 200, 250, 320, 400]`（严禁 `> 400`；严禁扩展 `ISO 50`）。
  - 光圈 `N`：`aperture_mode="lock_current"` 默认锁定当前拍摄 EXIF 光圈（兼容 f/1.8、f/2.8、f/4.0 等）；仅极端高亮场馆触及 `ISO 100 + 1/160s` 下限时允许在 1/3 档表内微收最多 3 格（约 1 EV）。
- **妥协优先级**：`画质红线 (ISO/快门禁区) > 人脸光比与肤色曝光 > 场馆背景目标亮度`。

## 2. 方案 B：同机位双图解耦与离散回代

输入同机位、同 M 档参数的 2 张原图：`Shot 1`（纯环境基准，关闪）与 `Shot 2`（全灯合成，三灯全开），系统自动依据中心亮度判别顺序并支持手动互换。

### 2.1 四路线性光强解耦（18% 中灰 = `0 EV`, `I = 1.0`）
- `I_fill = I_shadow_tot - I_shadow_amb`
- `I_key  = I_key_tot - I_key_amb - I_fill`
- `I_rim  = I_rim_tot - I_rim_amb`
- 背景溢光诊断：若 `log2(I_bg_tot / I_bg_amb) > 0.25 EV`，发出 `FLASH_SPILL_ON_BACKGROUND`。

### 2.2 机身 1/3 档离散优化器（追背景 + 守红线）
- `ΔEV_bg = bg_target - log2(I_bg_amb)`
- **死区免调**：`|ΔEV_bg| <= background_deadband` 且无高光截断 → 跳过机身调节。
- **暗馆提亮**：枚举 `allowed_isos × allowed_shutters`（锁定当前光圈），最小化 `|ΔEV_cand - ΔEV_bg|`。
  - 平局破局：宁暗勿亮；误差接近（`< 0.05 EV`）时低 ISO（优先 `<= 200`）与较快快门（`1/160, 1/125` 优先于 `1/100`）。
  - 极暗封顶：触达 `ISO 400 + 1/100s` 仍不足以追上 `bg_target - 0.30 EV` 时锁死红线，发出 `VENUE_TOO_DARK_REDLINE_HIT`。
- **亮馆压光**：优先降 ISO / 加快快门；若触底 `ISO 100 + 1/160s` 仍偏亮：
  - `0.3 ~ 1.0 EV`：微收光圈（最多 3 个 1/3 档）并联动算灯；
  - `> 1.0 EV`：锁死微收上限并发出 `VENUE_TOO_BRIGHT_REDLINE_HIT`（建议 ND2/ND4 或换暗背景，禁 ISO 50）。

### 2.3 实际倍率回代反算三灯
必须使用选定的**离散**机身档位倍率回代，确保取整残差仅停留在背景：
- `K_amb   = 2^(ΔEV_S + ΔEV_ISO + ΔEV_N)`
- `K_flash = 2^(ΔEV_ISO + ΔEV_N)`
- `I_fill_req = I_shadow_target - I_shadow_amb * K_amb` → `ΔEV_fill = log2(I_fill_req / (I_fill * K_flash))`
- `I_fill_act = max(0, I_fill_req)`
- `I_key_req  = I_key_target - (I_key_amb * K_amb + I_fill_act)` → `ΔEV_key = log2(I_key_req / (I_key * K_flash))`
- **轮廓光双模式**：
  - `relative_lift`（默认，消除发色/衣色反照率影响）：目标边缘总光强满足 `I_rim_target = I_rim_amb * K_amb * 2^rim_lift_target_ev`，并受 `rim_ceiling_ev`（防白发过曝绝对上限）钳位。
  - `absolute_ev`：直接使用绝对目标 `2^rim_target_abs`。
  - `I_rim_req = I_rim_target - I_rim_amb * K_amb` → `ΔEV_rim = log2(I_rim_req / (I_rim * K_flash))`

## 3. 七类现场边界异常矩阵

| 异常码 | 触发条件 | 处理方式 |
|---|---|---|
| `EXIF_MISMATCH` | ISO / 快门 / 光圈 / 焦距任一不一致 | 直接中止阻断 |
| `KEY_CLIPPED_OVEREXPOSED` | Shot 2 亮颊截断像素 `> 5%` | 禁止输出精确主光档位，提示主光降 1.0 档重拍 |
| `AMBIENT_OVERFILLS_SHADOW` | `I_fill_req <= 0` | 提示关填充光 / 加黑旗，主光按 `I_fill_act=0` 继续算 |
| `FLASH_SIGNAL_TOO_WEAK` | 剥离闪光增量 `< 0.1 * I_amb` 或 `<= 0` | 禁止盲算，提示查引闪器并先调至 1/16 重测 |
| `VENUE_TOO_DARK_REDLINE_HIT` | 拉满红线后背景仍低于目标 `> 0.3 EV` | 锁死红线，照常解算三灯保人脸 |
| `VENUE_TOO_BRIGHT_REDLINE_HIT` | 触底后仍偏亮 `> 0.3 EV` | 0.3–1.0 EV 微收光圈；> 1.0 EV 提示 ND 减光镜，禁 ISO 50 |
| `EXCESSIVE_MOTION_SHIFT` | 双图人脸中心位移占比 `> 0.04`（4%） | 警告测光可能失准，建议站定重拍 |

此外提供补充安全诊断：`FLASH_SPILL_ON_BACKGROUND`、`AMBIENT_OVERFILLS_KEY`、`AMBIENT_OVERFILLS_RIM`、`RIM_CEILING_CLAMPED`。

## 4. 实测相机 0 EV 线性标定（`presets/camera_calibrations.json`）

- 解码管线：LibRaw (`rawpy`) 16-bit 无裁切线性解码，以 `camera_white_level` 无裁切缩放比对齐标准 `0 EV = 0.18` 坐标系，彻底规避高光提前裁切与机内曲线污染。
- 实测值：
  - `Sony ILCE-7C`：`anchor_cwl = 0.1742`（基于 `DSC03484.ARW`，距满阱 `2.52 EV`，`cwl = 15360`）。
  - `Canon EOS 5D Mark IV`：`anchor_cwl = 0.1334`（基于 `DP2A2684第四节RAW.CR2`，ISO 160 `cwl = 10838`）。
- 用户可用 `0.0 EV` 均匀灰/白墙原图通过 `/api/calibrate` 一键更新精准锚点。

## 5. 外置热换预设（`presets/*.json`）

所有目标值均从 `presets/*.json` 动态读取，前端禁止写死任何预设数值：
1. `vision_log_input_v1.json`（**默认**，适配像素蛋糕 / ACR + Vision Log）：背景 `-0.8`、暗颊 `0.0`、亮颊 `+1.4`（光比 `1.4`）、轮廓 `relative_lift`（提亮比 `+1.1`、天花板 `+1.2`）。
2. `bright_airy_3light_v1.json`（原文档基准）：背景 `-0.3`、暗颊 `-0.3`、亮颊 `+1.0`（光比 `1.3`）、轮廓 `absolute_ev`（`+0.5`）。
