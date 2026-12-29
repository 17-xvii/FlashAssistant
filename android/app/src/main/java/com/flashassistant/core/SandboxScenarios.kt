package com.flashassistant.core

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import kotlin.math.log2
import kotlin.math.max
import kotlin.math.pow
import kotlin.math.roundToInt

/** 与 Python src/sandbox.py 对应的 6 个物理沙盒场景（单边轮廓示意图）。 */
object SandboxScenarios {

    data class Spec(
        val id: String,
        val title: String,
        val desc: String,
        val meas: LightingSolver.MeasurementInput
    )

    private fun i(ev: Double) = LightingSolver.toIntensity(ev)

    private val scenarios: List<Spec> = listOf(
        Spec(
            "dark_venue", "暗馆黑顶（触及红线）", "模拟 DSC03484 暗馆场景：背景极暗，拉满 ISO 400 + 1/100s 仍不足。",
            LightingSolver.MeasurementInput(
                i(-4.5), i(-3.8), i(-3.6), i(-3.7), i(-4.45), i(-2.2), i(-1.6), i(-1.6),
                LightingSolver.ExifInfo(100.0, 0.00625, 1.8, 35.0, "Sony ILCE-7C"),
                keyClippedPct = 0.0, motionShiftRatio = 0.006, sourceFormat = "SANDBOX"
            )
        ),
        Spec(
            "normal_corridor", "常规亮通道（一步到位）", "中度亮度场馆，机身升 ISO 160 + 1/125s 即可追平背景并精确反算三灯。",
            LightingSolver.MeasurementInput(
                i(-2.0), i(-2.2), i(-2.0), i(-2.1), i(-1.95), i(-1.0), i(0.1), i(-1.1),
                LightingSolver.ExifInfo(100.0, 0.00625, 1.8, 50.0, "Sony ILCE-7C"),
                keyClippedPct = 0.0, motionShiftRatio = 0.004, sourceFormat = "SANDBOX"
            )
        ),
        Spec(
            "bright_atrium", "高亮玻璃中庭（禁 ISO 50）", "ISO 100 + 1/160s 仍过亮，触发微收光圈与 ND 减光镜建议。",
            LightingSolver.MeasurementInput(
                i(1.2), i(0.3), i(0.4), i(0.5), i(1.25), i(0.6), i(1.3), i(1.1),
                LightingSolver.ExifInfo(100.0, 0.00625, 1.8, 35.0, "Sony ILCE-7C"),
                keyClippedPct = 0.5, motionShiftRatio = 0.003, sourceFormat = "SANDBOX"
            )
        ),
        Spec(
            "key_overexposed", "主光过曝撞顶", "亮脸颊 > 5% 像素截断，禁止输出主光精确档位，提示降 1 档重拍。",
            LightingSolver.MeasurementInput(
                i(-1.2), i(-1.8), i(-1.5), i(-1.6), i(-1.15), i(-0.2), i(2.6), i(-0.6),
                LightingSolver.ExifInfo(160.0, 0.00625, 1.8, 35.0, "Sony ILCE-7C"),
                keyClippedPct = 14.2, motionShiftRatio = 0.005, sourceFormat = "SANDBOX"
            )
        ),
        Spec(
            "ambient_overfill", "强环境过填暗面", "场馆顶灯太亮已把暗面填满，提示关闭填充光并加黑旗负补光。",
            LightingSolver.MeasurementInput(
                i(-0.9), i(0.45), i(0.5), i(0.3), i(-0.85), i(0.8), i(1.5), i(1.0),
                LightingSolver.ExifInfo(100.0, 0.00625, 1.8, 50.0, "Sony ILCE-7C"),
                keyClippedPct = 0.0, motionShiftRatio = 0.004, sourceFormat = "SANDBOX"
            )
        ),
        Spec(
            "weak_flash_and_shift", "漏闪信号弱 + 人物位移", "轮廓灯疑似漏闪且两连拍位移过大，拦截除零盲算并报警。",
            LightingSolver.MeasurementInput(
                i(-1.3), i(-1.5), i(-1.4), i(-1.4), i(-0.9), i(-0.4), i(0.9), i(-1.38),
                LightingSolver.ExifInfo(200.0, 0.00625, 2.0, 35.0, "Sony ILCE-7C"),
                keyClippedPct = 0.0, motionShiftRatio = 0.068, sourceFormat = "SANDBOX"
            )
        )
    )

    fun list(): JSONObject {
        val arr = JSONArray()
        scenarios.forEach {
            arr.put(JSONObject().put("id", it.id).put("title", it.title).put("desc", it.desc))
        }
        return JSONObject().put("scenarios", arr)
    }

    fun getMeasurement(id: String): LightingSolver.MeasurementInput =
        scenarios.firstOrNull { it.id == id }?.meas ?: throw IllegalArgumentException("未知沙盒场景: $id")

    private fun evToGray(ev: Double): Int {
        val lin = (0.18 * 2.0.pow(ev)).coerceIn(0.0, 1.0)
        val s = if (lin <= 0.0031308) lin * 12.92 else 1.055 * lin.pow(1.0 / 2.4) - 0.055
        return (s.coerceIn(0.0, 1.0) * 255.0).roundToInt()
    }

    fun defaultRois(): JSONObject = JSONObject()
        .put("bg", JSONObject().put("x", 0.50).put("y", 0.11).put("r", 0.10))
        .put("key", JSONObject().put("x", 0.43).put("y", 0.37).put("r", 0.05))
        .put("shadow", JSONObject().put("x", 0.57).put("y", 0.37).put("r", 0.05))
        .put("rim", JSONObject().put("x", 0.72).put("y", 0.30).put("r", 0.055))

    fun renderPreview(m: LightingSolver.MeasurementInput): String {
        val w = 640; val h = 820
        val bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
        val c = Canvas(bmp)
        val bgG = evToGray(log2(max(m.bgAmb, 1e-6)))
        c.drawColor(Color.rgb(bgG, bgG, bgG))

        val p = Paint(Paint.ANTI_ALIAS_FLAG)
        val gridG = minOf(255, bgG + 16)
        p.color = Color.rgb(gridG, gridG, gridG); p.strokeWidth = 1f
        for (y in 60 until h step 80) c.drawLine(0f, y.toFloat(), w.toFloat(), y.toFloat(), p)

        val bodyG = evToGray(log2(max(m.shadowTot, 1e-6)))
        val keyG = evToGray(log2(max(m.keyTot, 1e-6)))
        val rimG = evToGray(log2(max(m.rimTot, 1e-6)))

        p.style = Paint.Style.FILL
        p.color = Color.rgb(rimG, rimG, rimG)
        c.drawOval(RectF(155f, 150f, 485f, 730f), p)
        p.color = Color.rgb(maxOf(0, bodyG - 20), maxOf(0, bodyG - 20), maxOf(0, bodyG - 20))
        c.drawOval(RectF(190f, 370f, 450f, 750f), p)

        // 左亮右暗脸
        p.color = Color.rgb(keyG, keyG, keyG)
        c.drawArc(RectF(224f, 178f, 416f, 422f), 90f, 180f, true, p)
        p.color = Color.rgb(bodyG, bodyG, bodyG)
        c.drawArc(RectF(224f, 178f, 416f, 422f), -90f, 180f, true, p)

        // 仅画右侧单边品红轮廓弧（与实际算法一致）
        p.style = Paint.Style.STROKE; p.strokeWidth = 6f; p.color = Color.rgb(255, 77, 255)
        c.drawArc(RectF(155f, 150f, 485f, 730f), -82f, 92f, false, p)

        p.strokeWidth = 3f; p.color = Color.rgb(0, 200, 255)
        c.drawRect(24f, 24f, 616f, 130f, p)
        p.color = Color.rgb(61, 220, 132); c.drawRect(245f, 265f, 305f, 345f, p)
        p.color = Color.rgb(255, 138, 61); c.drawRect(335f, 265f, 395f, 345f, p)

        p.style = Paint.Style.FILL; p.textSize = 24f; p.isFakeBoldText = true
        p.color = Color.rgb(0, 200, 255); c.drawText("BG %+.2f EV".format(log2(m.bgAmb)), 38f, 68f, p)
        p.color = Color.rgb(61, 220, 132); c.drawText("KEY %+.2f".format(log2(m.keyTot)), 24f, 312f, p)
        p.color = Color.rgb(255, 138, 61); c.drawText("SHD %+.2f".format(log2(m.shadowTot)), 488f, 312f, p)
        p.color = Color.rgb(255, 77, 255); c.drawText("RIM %+.2f EV".format(log2(m.rimTot)), 438f, 205f, p)
        p.textSize = 18f; p.isFakeBoldText = false; p.color = Color.rgb(160, 165, 175)
        c.drawText("SANDBOX SCHEMATIC PREVIEW", 24f, 798f, p)

        val bos = ByteArrayOutputStream()
        bmp.compress(Bitmap.CompressFormat.JPEG, 86, bos)
        return "data:image/jpeg;base64," + Base64.encodeToString(bos.toByteArray(), Base64.NO_WRAP)
    }
}
