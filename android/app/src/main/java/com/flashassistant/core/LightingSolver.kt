package com.flashassistant.core

import org.json.JSONArray
import org.json.JSONObject
import kotlin.math.abs
import kotlin.math.log2
import kotlin.math.max
import kotlin.math.pow
import kotlin.math.round
import kotlin.math.roundToInt

/** 1:1 移植自 src/solver.py 的确定性物理求解器（纯 JVM，零 Android 依赖便于单测）。 */
object LightingSolver {

    private val STANDARD_APERTURES_1_3 = listOf(1.4, 1.6, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0, 4.5, 5.0, 5.6, 6.3, 7.1, 8.0)
    private val FLASH_DENOMS = listOf(1, 2, 4, 8, 16, 32, 64, 128, 256)
    private val COMMON_SHUTTER_DENOMS = listOf(4000, 3200, 2500, 2000, 1600, 1250, 1000, 800, 640, 500, 400, 320, 250, 200, 160, 125, 100, 80, 60, 50, 40, 30)

    data class ExifInfo(
        val iso: Double = 100.0,
        val shutter: Double = 0.00625,
        val aperture: Double = 1.8,
        val focalLength: Double = 35.0,
        val model: String = "Sony A7C"
    )

    data class WarningItem(
        val code: String,
        val level: String,
        val title: String,
        val message: String
    ) {
        fun toJson(): JSONObject = JSONObject()
            .put("code", code)
            .put("level", level)
            .put("title", title)
            .put("message", message)
    }

    data class MeasurementInput(
        val bgAmb: Double,
        val shadowAmb: Double,
        val keyAmb: Double,
        val rimAmb: Double,
        val bgTot: Double,
        val shadowTot: Double,
        val keyTot: Double,
        val rimTot: Double,
        val exif: ExifInfo,
        val exifShot1: ExifInfo? = null,
        val exifShot2: ExifInfo? = null,
        val keyClippedPct: Double = 0.0,
        val bgClippedPct: Double = 0.0,
        val motionShiftRatio: Double = 0.0,
        val sourceFormat: String = "RAW",
        val keySide: String = "left",
        val extraWarnings: List<WarningItem> = emptyList()
    )

    fun toEv(intensity: Double): Double = log2(max(intensity, 1e-8))
    fun toIntensity(ev: Double): Double = 2.0.pow(ev)

    private fun roundN(v: Double, digits: Int): Double {
        val factor = 10.0.pow(digits)
        return round(v * factor) / factor
    }

    fun formatShutter(sec: Double): String {
        if (sec <= 0.0) return "—"
        if (sec >= 0.5) return "%.1fs".format(sec)
        val nearest = COMMON_SHUTTER_DENOMS.minByOrNull { abs(log2(it * sec)) } ?: round(1.0 / sec).toInt()
        return if (abs(log2(nearest * sec)) < 0.08) "1/$nearest" else "1/${round(1.0 / sec).toInt()}"
    }

    fun roundStep(deltaEv: Double, step: Double): Double {
        if (step <= 0.0) return roundN(deltaEv, 2)
        val effStep = if (abs(step - 0.33) < 0.02) 1.0 / 3.0 else step
        return roundN(round(deltaEv / effStep) * effStep, 2)
    }

    fun severityOf(deltaEv: Double): Pair<String, String> {
        val ad = abs(deltaEv)
        return when {
            ad >= 0.7 -> "urgent" to "紧急"
            ad >= 0.3 -> "recommend" to "建议"
            ad >= 0.15 -> "minor" to "轻微"
            else -> "keep" to "达标"
        }
    }

    fun formatPowerHint(currentPower: String, deltaEv: Double): String {
        val s = currentPower.trim()
        if (!s.startsWith("1/")) return ""
        val curDenom = s.substring(2).toDoubleOrNull() ?: return ""
        if (curDenom <= 0.0) return ""
        val newLog2 = -log2(curDenom) + deltaEv
        if (newLog2 > 0.05) return "$s → 已超全光 1/1（还差 +%.1f 档）".format(newLog2)
        if (newLog2 < -8.5) return "$s → 低于 1/256（建议拉远灯或加 ND）"
        val nearestD = FLASH_DENOMS.minByOrNull { abs(-log2(it.toDouble()) - newLog2) } ?: 16
        val rem = roundN(newLog2 - (-log2(nearestD.toDouble())), 1)
        return if (abs(rem) < 0.05) "$s → 1/$nearestD" else "$s → 1/$nearestD %+.1f".format(rem)
    }

    fun formatDistanceHint(deltaEv: Double): String {
        if (abs(deltaEv) < 0.3) return ""
        val ratio = 2.0.pow(-deltaEv / 2.0)
        return if (deltaEv > 0) "或拉近至约 %.2f× 距离（更柔，半身适用）".format(ratio)
        else "或退远至约 %.2f× 距离（全身更均匀）".format(ratio)
    }

    private fun checkExifMismatch(s1: ExifInfo?, s2: ExifInfo?): String? {
        if (s1 == null || s2 == null) return null
        val diffs = mutableListOf<String>()
        if (abs(s1.iso - s2.iso) > 1.0) diffs.add("ISO ${s1.iso.roundToInt()} vs ${s2.iso.roundToInt()}")
        if (abs(log2(max(s1.shutter, 1e-6) / max(s2.shutter, 1e-6))) > 0.05) {
            diffs.add("快门 ${formatShutter(s1.shutter)} vs ${formatShutter(s2.shutter)}")
        }
        if (abs(s1.aperture - s2.aperture) > 0.05) {
            diffs.add("光圈 f/%.1f vs f/%.1f".format(s1.aperture, s2.aperture))
        }
        if (abs(s1.focalLength - s2.focalLength) > 1.0) {
            diffs.add("焦距 %.0fmm vs %.0fmm".format(s1.focalLength, s2.focalLength))
        }
        return if (diffs.isEmpty()) null else "两张照片拍摄参数不一致（${diffs.joinToString("，")}），请在 M 档下保持参数不变重新连拍"
    }

    private fun pickApertureGrid(curAp: Double, fallbackList: List<Double>): List<Double> {
        val merged = (STANDARD_APERTURES_1_3 + fallbackList).map { roundN(it, 1) }.distinct().sorted()
        val idx = merged.indices.minByOrNull { abs(merged[it] - curAp) } ?: 0
        return merged.subList(idx, minOf(merged.size, idx + 4))
    }

    fun solve(meas: MeasurementInput, preset: JSONObject, ignoreRim: Boolean = false): JSONObject {
        val warnings = meas.extraWarnings.toMutableList()
        val cam = preset.optJSONObject("camera_profile") ?: JSONObject()
        val tgt = preset.optJSONObject("targets_ev") ?: JSONObject()
        val step = preset.optDouble("flash_step_rounding", 0.1).let { if (it <= 0) 0.1 else it }

        val presetName = preset.optString("preset_name", "vision_log_input_v1")
        val presetDisplay = preset.optString("display_name", presetName).ifBlank { presetName }

        // 1. EXIF 强一致性校验
        val mismatch = checkExifMismatch(meas.exifShot1, meas.exifShot2)
        if (mismatch != null) {
            val wArr = JSONArray().put(WarningItem("EXIF_MISMATCH", "bad", "参数不一致", mismatch).toJson())
            return JSONObject()
                .put("status", "error")
                .put("blocked", true)
                .put("error_code", "EXIF_MISMATCH")
                .put("summary", "两张照片参数不一致，已中止测算")
                .put("subtitle", mismatch)
                .put("warnings", wArr)
                .put("preset_name", presetName)
                .put("camera_model", meas.exif.model)
                .put("actions", JSONArray())
                .put("measured", JSONObject())
                .put("expected", JSONObject())
        }

        val fmtUp = meas.sourceFormat.uppercase()
        if (fmtUp == "JPG" || fmtUp == "JPEG" || fmtUp == "PNG") {
            warnings.add(
                WarningItem(
                    "JPG_ESTIMATION_MODE", "warn", "JPG 估算模式",
                    "当前为 JPG 逆伽马近似测光（易受机内 DRO/风格曲线影响），建议优先导入 .ARW RAW 原图。"
                )
            )
        }
        if (meas.motionShiftRatio > 0.04) {
            warnings.add(
                WarningItem(
                    "EXCESSIVE_MOTION_SHIFT", "warn", "人物位移过大",
                    "两连拍期间人脸偏移达画面宽度的 %.1f%%，测光可能失准，建议原地站定重拍。".format(meas.motionShiftRatio * 100.0)
                )
            )
        }

        // 2. 四路线性光强解耦
        val iBgAmb = max(meas.bgAmb, 1e-6)
        val iShdAmb = max(meas.shadowAmb, 1e-6)
        val iKeyAmb = max(meas.keyAmb, 1e-6)
        val iRimAmb = max(meas.rimAmb, 1e-6)

        val iBgTot = max(meas.bgTot, 1e-6)
        val iShdTot = max(meas.shadowTot, 1e-6)
        val iKeyTot = max(meas.keyTot, 1e-6)
        val iRimTot = max(meas.rimTot, 1e-6)

        val iFill = iShdTot - iShdAmb
        val iKey = iKeyTot - iKeyAmb - max(0.0, iFill)
        val iRim = iRimTot - iRimAmb

        val bgSpillEv = log2(iBgTot / iBgAmb)
        if (bgSpillEv > 0.25) {
            warnings.add(
                WarningItem(
                    "FLASH_SPILL_ON_BACKGROUND", "warn", "背景检测到闪光溢出",
                    "闪光灯把背景意外提亮了 +%.2f EV（可能扫到了近处墙面/展板），背景目标解算仅供参考。".format(bgSpillEv)
                )
            )
        }

        val evBgAmb = toEv(iBgAmb)
        val evShdTot = toEv(iShdTot)
        val evKeyTot = toEv(iKeyTot)
        val evRimTot = toEv(iRimTot)
        val evRimLiftNow = log2(iRimTot / iRimAmb)
        val faceContrastNow = evKeyTot - evShdTot

        val bgTarget = tgt.optDouble("background_target", -0.8)
        val deadband = tgt.optDouble("background_deadband", 0.25)
        val shdTarget = tgt.optDouble("face_shadow_target", 0.0)
        val keyTarget = tgt.optDouble("face_key_target", 1.4)
        val contrastTarget = tgt.optDouble("face_contrast_ratio", 1.4)
        val rimMode = tgt.optString("rim_mode", "relative_lift")
        val rimLiftTarget = tgt.optDouble("rim_lift_target_ev", 1.1)
        val rimCeiling = tgt.optDouble("rim_ceiling_ev", 1.2)
        val rimTargetAbs = tgt.optDouble("rim_target_abs", 0.5)

        // 3. 机身 1/3 档离散优化器
        val curIso = meas.exif.iso
        val curShutter = meas.exif.shutter
        val apMode = cam.optString("aperture_mode", "lock_current")
        val curAp = if (apMode == "lock_current") meas.exif.aperture else cam.optDouble("default_aperture", 1.8)
        val forbidExtIso = cam.optBoolean("forbid_extended_iso", true)

        val allowedIsos = mutableListOf<Int>()
        cam.optJSONArray("allowed_isos")?.let { arr ->
            for (i in 0 until arr.length()) {
                val v = arr.optInt(i)
                if (!(forbidExtIso && v < 100) && v > 0) allowedIsos.add(v)
            }
        }
        if (allowedIsos.isEmpty()) allowedIsos.addAll(listOf(100, 125, 160, 200, 250, 320, 400))
        allowedIsos.sort()

        val allowedShutters = mutableListOf<Double>()
        cam.optJSONArray("allowed_shutters")?.let { arr ->
            for (i in 0 until arr.length()) {
                val v = arr.optDouble(i)
                if (v > 0) allowedShutters.add(v)
            }
        }
        if (allowedShutters.isEmpty()) allowedShutters.addAll(listOf(0.00625, 0.008, 0.01))
        allowedShutters.sort()

        val fallbackAps = mutableListOf<Double>()
        cam.optJSONArray("bright_fallback_apertures")?.let { arr ->
            for (i in 0 until arr.length()) fallbackAps.add(arr.optDouble(i))
        }

        val deltaEvBg = bgTarget - evBgAmb
        var bestIso = curIso.roundToInt()
        var bestShutter = curShutter
        var bestAp = curAp
        var cameraChanged = false

        data class Cand(val err: Double, val brightPen: Int, val isoPen: Int, val iso: Int, val shutter: Double)

        if (!(abs(deltaEvBg) <= deadband && meas.bgClippedPct < 2.0)) {
            val scored = mutableListOf<Cand>()
            for (isoC in allowedIsos) {
                for (shC in allowedShutters) {
                    val dCand = log2(isoC / max(curIso, 1.0)) + log2(shC / max(curShutter, 1e-6))
                    val err = abs(dCand - deltaEvBg)
                    val brightPen = if (dCand > deltaEvBg + 0.01) 1 else 0
                    val isoPen = if (isoC <= 200) 0 else 1
                    scored.add(Cand(err, brightPen, isoPen, isoC, shC))
                }
            }
            val minErr = scored.minOf { it.err }
            val nearBest = scored.filter { it.err <= minErr + 0.05 }
                .sortedWith(compareBy<Cand>({ it.brightPen }, { it.isoPen }, { -it.shutter }, { it.iso }))
            val best = nearBest.first()
            bestIso = best.iso
            bestShutter = best.shutter
            bestAp = curAp

            val bgAfter = evBgAmb + log2(bestIso / max(curIso, 1.0)) + log2(bestShutter / max(curShutter, 1e-6))
            val residualBg = bgTarget - bgAfter

            if (residualBg > 0.30) {
                bestIso = allowedIsos.maxOrNull() ?: 400
                bestShutter = allowedShutters.maxOrNull() ?: 0.01
                bestAp = curAp
                val bgEst = evBgAmb + log2(bestIso / max(curIso, 1.0)) + log2(bestShutter / max(curShutter, 1e-6))
                val gap = bgTarget - bgEst
                warnings.add(
                    WarningItem(
                        "VENUE_TOO_DARK_REDLINE_HIT", "bad", "画质红线",
                        "背景已拉满 ISO $bestIso + ${formatShutter(bestShutter)}，仍偏暗 %.1f EV。已锁死红线保护画质，建议换至更亮灯箱/展台前或接受背景稍暗。".format(gap)
                    )
                )
            } else if (residualBg < -0.30) {
                val minIso = allowedIsos.minOrNull() ?: 100
                val minSh = allowedShutters.minOrNull() ?: 0.00625
                val apGrid = pickApertureGrid(curAp, fallbackAps)
                var apBest = curAp
                var bestApErr = abs(residualBg)
                for (apC in apGrid) {
                    val dApC = 2.0 * log2(max(curAp, 0.5) / max(apC, 0.5))
                    val bgC = evBgAmb + log2(minIso / max(curIso, 1.0)) + log2(minSh / max(curShutter, 1e-6)) + dApC
                    val eC = abs(bgTarget - bgC)
                    if (eC < bestApErr) {
                        bestApErr = eC
                        apBest = apC
                    }
                }
                bestIso = minIso
                bestShutter = minSh
                bestAp = apBest
                val dApB = 2.0 * log2(max(curAp, 0.5) / max(bestAp, 0.5))
                val bgEst = evBgAmb + log2(bestIso / max(curIso, 1.0)) + log2(bestShutter / max(curShutter, 1e-6)) + dApB
                val over = bgEst - bgTarget
                if (over > 0.30) {
                    val ndTip = if (over > 1.3) "ND4" else "ND2"
                    warnings.add(
                        WarningItem(
                            "VENUE_TOO_BRIGHT_REDLINE_HIT", "bad", "场馆过亮触底",
                            "已降至 ISO $bestIso + ${formatShutter(bestShutter)} + f/%.1f，背景仍偏亮 +%.1f EV。严禁使用扩展 ISO 50，建议加装 $ndTip 减光镜或换至较暗背景。".format(bestAp, over)
                        )
                    )
                } else if (abs(bestAp - curAp) > 0.05) {
                    warnings.add(
                        WarningItem(
                            "APERTURE_FALLBACK_APPLIED", "warn", "高亮微收光圈",
                            "场馆偏亮且已触及 ISO $bestIso + ${formatShutter(bestShutter)}，已微收光圈 f/%.1f → f/%.1f 压住背景并联动重算三灯。".format(curAp, bestAp)
                        )
                    )
                }
            }

            cameraChanged = abs(bestIso - curIso) > 1.0 ||
                abs(log2(bestShutter / max(curShutter, 1e-6))) > 0.05 ||
                abs(bestAp - curAp) > 0.05
        }

        // 4. 实际离散倍率回代
        val dEvIso = log2(bestIso / max(curIso, 1.0))
        val dEvSh = log2(bestShutter / max(curShutter, 1e-6))
        val dEvAp = 2.0 * log2(max(curAp, 0.5) / max(bestAp, 0.5))
        val kAmb = toIntensity(dEvSh + dEvIso + dEvAp)
        val kFlash = toIntensity(dEvIso + dEvAp)

        // 5. 三灯联动反算
        val iShdTarget = toIntensity(shdTarget)
        val iKeyTarget = toIntensity(keyTarget)

        var fillStatus = "ok"
        var fillCmd = 0.0
        var fillNote = ""
        val iFillReq = iShdTarget - iShdAmb * kAmb
        val iFillAct: Double
        if (iFillReq <= 0.0) {
            fillStatus = "overfill"
            iFillAct = 0.0
            fillNote = "关闭填充光（环境光已过亮）"
            warnings.add(
                WarningItem(
                    "AMBIENT_OVERFILLS_SHADOW", "warn", "环境光过强（暗面）",
                    "请关闭填充光；当前环境光已把暗面照得比目标更亮，建议暗面加黑旗负补光或调整站位朝向。"
                )
            )
        } else {
            iFillAct = iFillReq
            if (iFill < max(0.1 * iShdAmb, 1e-5)) {
                fillStatus = "weak"
                fillNote = "未检测到有效闪光增量"
                warnings.add(
                    WarningItem(
                        "FLASH_SIGNAL_TOO_WEAK", "bad", "填充光信号过弱",
                        "未检测到有效填充光增量，请检查该灯是否正常引闪，并先调至 1/16 功率重测。"
                    )
                )
            } else {
                fillCmd = roundStep(log2(iFillReq / (iFill * kFlash)), step)
            }
        }

        var keyStatus = "ok"
        var keyCmd = 0.0
        var keyNote = ""
        val iKeyReq = iKeyTarget - (iKeyAmb * kAmb + iFillAct)
        when {
            meas.keyClippedPct > 5.0 -> {
                keyStatus = "clipped"
                keyNote = "降 1.0 档重拍"
                warnings.add(
                    WarningItem(
                        "KEY_CLIPPED_OVEREXPOSED", "bad", "主光过曝撞顶",
                        "亮脸颊有 %.1f%% 像素触及高光截断，无法精确测算。请先将主光降低 1.0 档后重新两连拍。".format(meas.keyClippedPct)
                    )
                )
            }
            iKeyReq <= 0.0 -> {
                keyStatus = "overfill"
                keyNote = "关闭主光（环境+填充已超目标）"
                warnings.add(
                    WarningItem(
                        "AMBIENT_OVERFILLS_KEY", "warn", "环境光过强（亮面）",
                        "当前环境光与填充光叠加已超过主光目标亮度，请关闭主光或压暗环境光/换位置。"
                    )
                )
            }
            iKey < max(0.1 * iKeyAmb, 1e-5) -> {
                keyStatus = "weak"
                keyNote = "未检测到有效闪光增量"
                warnings.add(
                    WarningItem(
                        "FLASH_SIGNAL_TOO_WEAK", "bad", "主光信号过弱",
                        "未检测到有效主光增量，请检查主灯是否正常引闪，并先调至 1/16 功率重测。"
                    )
                )
            }
            else -> keyCmd = roundStep(log2(iKeyReq / (iKey * kFlash)), step)
        }

        var rimStatus = "ok"
        var rimCmd = 0.0
        var rimNote = ""
        val iRimAmbNew = iRimAmb * kAmb
        if (ignoreRim) {
            rimStatus = "ignored"
            rimNote = "已暂忽略轮廓光"
        } else {
            val iRimTarget = if (rimMode == "relative_lift") {
                val ideal = iRimAmbNew * toIntensity(rimLiftTarget)
                val cap = toIntensity(rimCeiling)
                if (ideal > cap) {
                    warnings.add(
                        WarningItem(
                            "RIM_CEILING_CLAMPED", "info", "轮廓防过曝保护",
                            "按提亮比计算会超过防过曝天花板 %+.1f EV（常见于白/浅发），已自动钳位至天花板。".format(rimCeiling)
                        )
                    )
                    cap
                } else ideal
            } else toIntensity(rimTargetAbs)

            val iRimReq = iRimTarget - iRimAmbNew
            when {
                iRimReq <= 0.0 -> {
                    rimStatus = "overfill"
                    rimNote = "关闭轮廓光（边缘环境已达标）"
                    warnings.add(
                        WarningItem(
                            "AMBIENT_OVERFILLS_RIM", "info", "轮廓区环境已够亮",
                            "边缘环境光已达到目标亮度，建议关闭轮廓光避免发丝/肩部过曝。"
                        )
                    )
                }
                iRim < max(0.1 * iRimAmb, 1e-5) -> {
                    rimStatus = "weak"
                    rimNote = "未检测到有效闪光增量"
                    warnings.add(
                        WarningItem(
                            "FLASH_SIGNAL_TOO_WEAK", "bad", "轮廓光信号过弱",
                            "未检测到有效轮廓光增量，请检查轮廓灯是否正常引闪，或点右上「暂忽略轮廓光」。"
                        )
                    )
                }
                else -> rimCmd = roundStep(log2(iRimReq / (iRim * kFlash)), step)
            }
        }

        // 6. 执行清单排序（机身第 1，三灯按 |ΔEV| 降序）
        data class ActionItem(val sortWeight: Double, val json: JSONObject)
        val allActions = mutableListOf<ActionItem>()

        if (cameraChanged) {
            val parts = mutableListOf<String>()
            var primary = if (abs(bestIso - curIso) > 1.0) "ISO ${curIso.roundToInt()} → $bestIso" else ""
            if (abs(log2(bestShutter / max(curShutter, 1e-6))) > 0.05) {
                val txt = "快门 ${formatShutter(curShutter)} → ${formatShutter(bestShutter)}"
                if (primary.isEmpty()) primary = txt else parts.add(txt)
            }
            if (abs(bestAp - curAp) > 0.05) {
                val txt = "光圈 f/%.1f → f/%.1f".format(curAp, bestAp)
                if (primary.isEmpty()) primary = txt else parts.add(txt)
            }
            val (sev, sevLbl) = severityOf(abs(dEvIso + dEvSh + dEvAp))
            val camObj = JSONObject()
                .put("id", "camera")
                .put("kind", "camera")
                .put("label", "机身参数")
                .put("display", primary)
                .put("sub", if (parts.isNotEmpty()) parts.joinToString(" · ") else "预期背景 %+.2f EV".format(toEv(iBgAmb * kAmb)))
                .put("delta_ev", roundN(dEvIso + dEvSh + dEvAp, 2))
                .put("severity", sev)
                .put("severity_label", sevLbl)
                .put("power_hint", "")
                .put("is_keep", false)
            allActions.add(ActionItem(999.0, camObj))
        }

        val powers = preset.optJSONObject("flash_current_powers") ?: JSONObject()
        val topo = preset.optJSONObject("lighting_topology") ?: JSONObject()
        fun posLabel(k: String): String = when (topo.optJSONObject("${k}_light")?.optString("position", "")) {
            "far_left" -> "左侧"
            "far_right" -> "右侧"
            "front_on_axis" -> "正面"
            "back_side" -> "侧后"
            "side_90_high" -> "侧向高位"
            "camera_right_45_eye" -> "右前 45°"
            "back_same_side_far" -> "同侧后方"
            else -> ""
        }

        fun buildLight(lid: String, title: String, status: String, deltaCmd: Double, note: String): ActionItem {
            val pos = posLabel(lid)
            val fullLabel = if (pos.isNotEmpty()) "$title（$pos）" else title
            val curPow = powers.optString(lid, "")
            return when (status) {
                "clipped" -> ActionItem(
                    100.0,
                    JSONObject().put("id", lid).put("kind", "light").put("label", fullLabel)
                        .put("display", note).put("sub", "严禁盲算过曝主光，压低后重拍两连拍")
                        .put("delta_ev", -1.0).put("severity", "urgent").put("severity_label", "紧急")
                        .put("power_hint", formatPowerHint(curPow, -1.0)).put("is_keep", false)
                )
                "weak" -> ActionItem(
                    95.0,
                    JSONObject().put("id", lid).put("kind", "light").put("label", fullLabel)
                        .put("display", "检查引闪").put("sub", "先调至 1/16 功率重测")
                        .put("delta_ev", JSONObject.NULL).put("severity", "urgent").put("severity_label", "紧急")
                        .put("power_hint", "").put("is_keep", false)
                )
                "overfill" -> ActionItem(
                    85.0,
                    JSONObject().put("id", lid).put("kind", "light").put("label", fullLabel)
                        .put("display", "关闭此灯").put("sub", note)
                        .put("delta_ev", JSONObject.NULL).put("severity", "recommend").put("severity_label", "建议")
                        .put("power_hint", "").put("is_keep", false)
                )
                else -> {
                    val (sev, sevLbl) = severityOf(deltaCmd)
                    val isKeep = abs(deltaCmd) < 0.15
                    ActionItem(
                        if (isKeep) 0.0 else abs(deltaCmd),
                        JSONObject().put("id", lid).put("kind", "light").put("label", fullLabel)
                            .put("display", if (isKeep) "保持不变" else "%+.1f 档".format(deltaCmd))
                            .put("sub", if (isKeep) "" else if (deltaCmd > 0) "加大功率" else "减小功率")
                            .put("delta_ev", if (isKeep) 0.0 else deltaCmd)
                            .put("severity", sev).put("severity_label", sevLbl)
                            .put("power_hint", if (isKeep) "" else formatPowerHint(curPow, deltaCmd))
                            .put("distance_hint", if (isKeep) "" else formatDistanceHint(deltaCmd))
                            .put("is_keep", isKeep)
                    )
                }
            }
        }

        val lightItems = buildList {
            add(buildLight("key", "主光", keyStatus, keyCmd, keyNote))
            add(buildLight("fill", "填充光", fillStatus, fillCmd, fillNote))
            if (!ignoreRim) add(buildLight("rim", "轮廓光", rimStatus, rimCmd, rimNote))
        }.sortedByDescending { it.sortWeight }

        allActions.addAll(lightItems)
        val actionsArr = JSONArray()
        allActions.forEachIndexed { i, item ->
            item.json.put("order", i + 1)
            actionsArr.put(item.json)
        }

        // 7. 回代预期落点
        val expBgI = iBgAmb * kAmb
        val expFillI = when (fillStatus) {
            "overfill" -> 0.0
            "weak" -> max(0.0, iFill) * kFlash
            else -> max(0.0, iFill) * kFlash * toIntensity(if (abs(fillCmd) < 0.15) 0.0 else fillCmd)
        }
        val expShdI = iShdAmb * kAmb + expFillI
        val expKeyLI = when (keyStatus) {
            "overfill" -> 0.0
            "clipped", "weak" -> max(0.0, iKey) * kFlash
            else -> max(0.0, iKey) * kFlash * toIntensity(if (abs(keyCmd) < 0.15) 0.0 else keyCmd)
        }
        val expKeyI = iKeyAmb * kAmb + expFillI + expKeyLI
        val expRimLI = when (rimStatus) {
            "overfill", "ignored" -> 0.0
            "weak" -> max(0.0, iRim) * kFlash
            else -> max(0.0, iRim) * kFlash * toIntensity(if (abs(rimCmd) < 0.15) 0.0 else rimCmd)
        }
        val expRimI = iRimAmb * kAmb + expRimLI

        val needCount = allActions.count { !it.json.optBoolean("is_keep", false) }
        val hasBadWarn = warnings.any { it.level == "bad" }
        val hasUrgent = allActions.any { it.json.optString("severity") == "urgent" }
        val (overallStatus, summary, subtitle) = when {
            needCount == 0 && !hasBadWarn -> Triple("ok", "参数全部达标，可直接开拍", "当前机身与三灯均在甜区范围内")
            hasBadWarn || hasUrgent -> {
                val st = if (warnings.any { it.code == "KEY_CLIPPED_OVEREXPOSED" || it.code == "FLASH_SIGNAL_TOO_WEAK" }) "bad" else "warn"
                val sub = if (hasBadWarn) "请优先处理红线警告并按顺序拧拨轮" else "按顺序拧完，预计 1 次到位"
                Triple(st, "需调整 $needCount 项", sub)
            }
            else -> Triple("warn", "需调整 $needCount 项", "按顺序拧完，预计 1 次到位")
        }

        val warningsArr = JSONArray()
        warnings.forEach { warningsArr.put(it.toJson()) }
        val rimTargetDisp = if (rimMode == "relative_lift") rimLiftTarget else rimTargetAbs

        return JSONObject()
            .put("status", overallStatus)
            .put("blocked", false)
            .put("error_code", JSONObject.NULL)
            .put("summary", summary)
            .put("subtitle", subtitle)
            .put("warnings", warningsArr)
            .put("preset_name", presetName)
            .put("preset_display_name", presetDisplay)
            .put("camera_model", meas.exif.model)
            .put("source_format", meas.sourceFormat)
            .put(
                "exif_current", JSONObject()
                    .put("iso", curIso.roundToInt())
                    .put("shutter", formatShutter(curShutter))
                    .put("aperture", roundN(curAp, 1))
                    .put("focal_length", roundN(meas.exif.focalLength, 0))
            )
            .put(
                "exif_target", JSONObject()
                    .put("iso", bestIso)
                    .put("shutter", formatShutter(bestShutter))
                    .put("aperture", roundN(bestAp, 1))
            )
            .put(
                "measured", JSONObject()
                    .put("bg_ev", roundN(evBgAmb, 2))
                    .put("bg_target", roundN(bgTarget, 2))
                    .put("bg_diff", roundN(evBgAmb - bgTarget, 2))
                    .put("shadow_ev", roundN(evShdTot, 2))
                    .put("shadow_target", roundN(shdTarget, 2))
                    .put("shadow_diff", roundN(evShdTot - shdTarget, 2))
                    .put("key_ev", roundN(evKeyTot, 2))
                    .put("key_target", roundN(keyTarget, 2))
                    .put("key_diff", roundN(evKeyTot - keyTarget, 2))
                    .put("rim_ev", roundN(evRimTot, 2))
                    .put("rim_lift_ev", roundN(evRimLiftNow, 2))
                    .put("rim_mode", rimMode)
                    .put("rim_ignored", ignoreRim)
                    .put("rim_target", roundN(rimTargetDisp, 2))
                    .put("rim_diff", roundN((if (rimMode == "relative_lift") evRimLiftNow else evRimTot) - rimTargetDisp, 2))
                    .put("face_contrast", roundN(faceContrastNow, 2))
                    .put("target_contrast", roundN(contrastTarget, 2))
                    .put("bg_spill_ev", roundN(bgSpillEv, 2))
                    .put("key_side", meas.keySide)
            )
            .put("actions", actionsArr)
            .put(
                "expected", JSONObject()
                    .put("bg_ev", roundN(toEv(expBgI), 2))
                    .put("shadow_ev", roundN(toEv(expShdI), 2))
                    .put("key_ev", roundN(toEv(expKeyI), 2))
                    .put("face_contrast", roundN(toEv(expKeyI) - toEv(expShdI), 2))
                    .put("rim_ev", roundN(toEv(expRimI), 2))
                    .put("rim_lift_ev", roundN(log2(expRimI / max(iRimAmb * kAmb, 1e-6)), 2))
                    .put(
                        "all_good",
                        abs(toEv(expShdI) - shdTarget) <= 0.15 &&
                            abs(toEv(expKeyI) - keyTarget) <= 0.15 &&
                            abs(toEv(expBgI) - bgTarget) <= 0.35 &&
                            keyStatus == "ok" &&
                            fillStatus == "ok"
                    )
            )
    }

    fun buildSingleResponse(single: JSONObject, preset: JSONObject): JSONObject {
        val tgt = preset.optJSONObject("targets_ev") ?: JSONObject()
        val bgTarget = tgt.optDouble("background_target", -0.8)
        val shdTarget = tgt.optDouble("face_shadow_target", 0.0)
        val keyTarget = tgt.optDouble("face_key_target", 1.4)
        val contrastTarget = tgt.optDouble("face_contrast_ratio", 1.4)
        val rimTarget = tgt.optDouble("rim_target_abs", 0.5)

        val bgEv = single.optDouble("bg_ev")
        val shdEv = single.optDouble("shadow_ev")
        val keyEv = single.optDouble("key_ev")
        val rimEv = single.optDouble("rim_ev")
        val fc = single.optDouble("face_contrast")
        val keyClip = single.optDouble("key_clipped_pct", 0.0)

        val warnings = JSONArray()
        single.optJSONArray("warnings")?.let { arr ->
            for (i in 0 until arr.length()) warnings.put(arr.get(i))
        }
        warnings.put(
            WarningItem(
                "SINGLE_IMAGE_DIAGNOSTIC", "info", "单图诊断模式",
                "仅输入 1 张原图，无法物理剥离环境光与三盏灯占比。以下展示实测 EV 与预设偏差；要精确算出各灯调档请使用原地两连拍。"
            ).toJson()
        )
        if (keyClip > 5.0) {
            warnings.put(
                WarningItem("KEY_CLIPPED_OVEREXPOSED", "bad", "亮脸高光截断", "亮脸颊 %.1f%% 像素触及饱和，请降低主光 1.0 档。".format(keyClip)).toJson()
            )
        }
        if (bgEv < bgTarget - 2.67) {
            warnings.put(
                WarningItem(
                    "VENUE_TOO_DARK_REDLINE_HIT", "bad", "场馆背景过暗",
                    "背景实测 %+.2f EV（距目标 %+.1f EV 差 %.1f EV），超出红线调节范围，建议换更亮背景或别仰拍黑顶。".format(bgEv, bgTarget, bgTarget - bgEv)
                ).toJson()
            )
        }

        data class RefAct(val w: Double, val json: JSONObject)
        fun ref(id: String, label: String, diff: Double): RefAct {
            val (sev, lbl) = severityOf(diff)
            val isKeep = abs(diff) < 0.15
            return RefAct(
                if (isKeep) 0.0 else abs(diff),
                JSONObject().put("id", id).put("kind", "hint").put("label", label)
                    .put("display", if (isKeep) "接近目标" else "%+.1f EV".format(diff))
                    .put("sub", if (isKeep) "" else "仅基于单图偏差，精确调灯需两连拍")
                    .put("delta_ev", if (isKeep) 0.0 else roundN(diff, 2))
                    .put("severity", sev).put("severity_label", lbl).put("power_hint", "").put("is_keep", isKeep)
            )
        }

        val sorted = listOf(
            ref("bg", "背景亮度差", bgTarget - bgEv),
            ref("key", "亮颊亮度差", keyTarget - keyEv),
            ref("shadow", "暗颊亮度差", shdTarget - shdEv)
        ).sortedByDescending { it.w }
        val actArr = JSONArray()
        sorted.forEachIndexed { idx, a -> actArr.put(a.json.put("order", idx + 1)) }

        var hasBad = false
        for (i in 0 until warnings.length()) {
            if (warnings.optJSONObject(i)?.optString("level") == "bad") hasBad = true
        }
        val ex = single.optJSONObject("exif") ?: JSONObject()
        val presetName = preset.optString("preset_name", "vision_log_input_v1")

        return JSONObject()
            .put("status", if (hasBad) "bad" else "warn")
            .put("blocked", false)
            .put("error_code", JSONObject.NULL)
            .put("summary", "单图测光完成")
            .put("subtitle", "实测光比 %.2f EV（预设目标 %.1f EV）".format(fc, contrastTarget))
            .put("warnings", warnings)
            .put("preset_name", presetName)
            .put("preset_display_name", preset.optString("display_name", presetName))
            .put("camera_model", ex.optString("model", "Sony A7C"))
            .put("source_format", single.optString("source_format", "RAW"))
            .put(
                "exif_current", JSONObject()
                    .put("iso", ex.optInt("iso", 100))
                    .put("shutter", formatShutter(ex.optDouble("shutter", 0.00625)))
                    .put("aperture", roundN(ex.optDouble("aperture", 1.8), 1))
                    .put("focal_length", roundN(ex.optDouble("focal_length", 35.0), 0))
            )
            .put("exif_target", JSONObject.NULL)
            .put(
                "measured", JSONObject()
                    .put("bg_ev", bgEv).put("bg_target", roundN(bgTarget, 2)).put("bg_diff", roundN(bgEv - bgTarget, 2))
                    .put("shadow_ev", shdEv).put("shadow_target", roundN(shdTarget, 2)).put("shadow_diff", roundN(shdEv - shdTarget, 2))
                    .put("key_ev", keyEv).put("key_target", roundN(keyTarget, 2)).put("key_diff", roundN(keyEv - keyTarget, 2))
                    .put("rim_ev", rimEv).put("rim_lift_ev", roundN(rimEv - bgEv, 2)).put("rim_mode", "absolute_ev")
                    .put("rim_target", roundN(rimTarget, 2)).put("rim_diff", roundN(rimEv - rimTarget, 2))
                    .put("face_contrast", fc).put("target_contrast", roundN(contrastTarget, 2))
                    .put("bg_spill_ev", 0.0).put("key_side", single.optString("key_side", "left"))
            )
            .put("actions", actArr)
            .put(
                "expected", JSONObject()
                    .put("bg_ev", bgEv).put("shadow_ev", shdEv).put("key_ev", keyEv)
                    .put("face_contrast", fc).put("rim_ev", rimEv).put("all_good", false)
            )
            .put("mode", "single")
    }
}
