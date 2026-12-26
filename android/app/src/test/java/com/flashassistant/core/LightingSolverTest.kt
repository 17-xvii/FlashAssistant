package com.flashassistant.core

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs

class LightingSolverTest {

    private fun basePreset(
        bg: Double = -0.8,
        shd: Double = 0.0,
        key: Double = 1.4,
        rimMode: String = "relative_lift",
        rimLift: Double = 1.1,
        rimCeil: Double = 1.2,
        step: Double = 0.01
    ): JSONObject = JSONObject()
        .put("preset_name", "vision_log_input_v1")
        .put("display_name", "Vision Log 预设直出")
        .put(
            "camera_profile", JSONObject()
                .put("allowed_isos", JSONArray(listOf(100, 125, 160, 200, 250, 320, 400)))
                .put("allowed_shutters", JSONArray(listOf(0.00625, 0.008, 0.01)))
                .put("aperture_mode", "lock_current")
                .put("default_aperture", 1.8)
                .put("forbid_extended_iso", true)
        )
        .put(
            "targets_ev", JSONObject()
                .put("background_target", bg)
                .put("background_deadband", 0.25)
                .put("face_shadow_target", shd)
                .put("face_key_target", key)
                .put("face_contrast_ratio", key - shd)
                .put("rim_mode", rimMode)
                .put("rim_side", "auto_opposite")
                .put("rim_lift_target_ev", rimLift)
                .put("rim_ceiling_ev", rimCeil)
                .put("rim_target_abs", 0.5)
        )
        .put("flash_step_rounding", step)

    @Test
    fun closedLoopCompoundIsoShutterAndRatio() {
        val bgAmb = LightingSolver.toIntensity(-2.1)
        val shdAmb = LightingSolver.toIntensity(-2.3)
        val keyAmb = LightingSolver.toIntensity(-2.2)
        val rimAmb = LightingSolver.toIntensity(-2.2)
        val iFill = LightingSolver.toIntensity(-0.7)
        val iKey = LightingSolver.toIntensity(0.2)
        val iRim = LightingSolver.toIntensity(-1.3)

        val meas = LightingSolver.MeasurementInput(
            bgAmb = bgAmb, shadowAmb = shdAmb, keyAmb = keyAmb, rimAmb = rimAmb,
            bgTot = bgAmb, shadowTot = shdAmb + iFill, keyTot = keyAmb + iFill + iKey, rimTot = rimAmb + iRim,
            exif = LightingSolver.ExifInfo(100.0, 1.0 / 160.0, 1.8, 35.0)
        )
        val res = LightingSolver.solve(meas, basePreset())
        assertFalse(res.getBoolean("blocked"))
        val exp = res.getJSONObject("expected")
        assertTrue(abs(exp.getDouble("shadow_ev") - 0.0) <= 0.05)
        assertTrue(abs(exp.getDouble("key_ev") - 1.4) <= 0.05)
        assertTrue(abs(exp.getDouble("face_contrast") - 1.4) <= 0.05)
        assertTrue(res.getJSONObject("exif_target").getInt("iso") in 100..400)
        assertEquals("camera", res.getJSONArray("actions").getJSONObject(0).getString("id"))
    }

    @Test
    fun apertureLockCurrentRespectsF28() {
        val meas = LightingSolver.MeasurementInput(
            LightingSolver.toIntensity(-1.5), LightingSolver.toIntensity(-1.8),
            LightingSolver.toIntensity(-1.7), LightingSolver.toIntensity(-1.8),
            LightingSolver.toIntensity(-1.5), LightingSolver.toIntensity(-0.5),
            LightingSolver.toIntensity(0.6), LightingSolver.toIntensity(-0.8),
            LightingSolver.ExifInfo(100.0, 1.0 / 160.0, 2.8, 50.0)
        )
        val res = LightingSolver.solve(meas, basePreset())
        assertEquals(2.8, res.getJSONObject("exif_target").getDouble("aperture"), 0.01)
    }

    @Test
    fun rimRelativeLiftAlbedoInvarianceAndCeiling() {
        fun rimCase(albedoEv: Double): LightingSolver.MeasurementInput {
            val ra = LightingSolver.toIntensity(albedoEv)
            return LightingSolver.MeasurementInput(
                LightingSolver.toIntensity(-0.8), LightingSolver.toIntensity(-1.0),
                LightingSolver.toIntensity(-1.0), ra,
                LightingSolver.toIntensity(-0.8), LightingSolver.toIntensity(0.0),
                LightingSolver.toIntensity(1.4), ra + ra,
                LightingSolver.ExifInfo(200.0, 1.0 / 160.0, 1.8, 35.0)
            )
        }
        fun deltaOf(res: JSONObject): Double {
            val arr = res.getJSONArray("actions")
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                if (o.getString("id") == "rim") return o.getDouble("delta_ev")
            }
            error("missing rim")
        }
        val dBlack = deltaOf(LightingSolver.solve(rimCase(-3.0), basePreset()))
        val dBrown = deltaOf(LightingSolver.solve(rimCase(-1.0), basePreset()))
        assertTrue(abs(dBlack - dBrown) <= 0.02)

        val rWhite = LightingSolver.solve(rimCase(0.6), basePreset())
        val codes = mutableSetOf<String>()
        val w = rWhite.getJSONArray("warnings")
        for (i in 0 until w.length()) codes.add(w.getJSONObject(i).getString("code"))
        assertTrue("RIM_CEILING_CLAMPED" in codes)
        assertTrue(rWhite.getJSONObject("expected").getDouble("rim_ev") <= 1.25)
    }

    @Test
    fun allSevenEdgeExceptionsCovered() {
        val preset = basePreset(step = 0.1)
        val e1 = LightingSolver.ExifInfo(100.0, 1.0 / 160.0, 1.8, 35.0)
        val r1 = LightingSolver.solve(
            LightingSolver.MeasurementInput(0.5, 0.4, 0.4, 0.4, 0.5, 1.0, 2.0, 0.9, e1, e1, LightingSolver.ExifInfo(200.0, 1.0 / 160.0, 1.8, 35.0)),
            preset
        )
        assertTrue(r1.getBoolean("blocked"))
        assertEquals("EXIF_MISMATCH", r1.getString("error_code"))

        fun codesOf(id: String): Set<String> {
            val res = LightingSolver.solve(SandboxScenarios.getMeasurement(id), preset)
            val s = mutableSetOf<String>()
            val ws = res.getJSONArray("warnings")
            for (i in 0 until ws.length()) s.add(ws.getJSONObject(i).getString("code"))
            return s
        }
        assertTrue("KEY_CLIPPED_OVEREXPOSED" in codesOf("key_overexposed"))
        assertTrue("AMBIENT_OVERFILLS_SHADOW" in codesOf("ambient_overfill"))
        val w4 = codesOf("weak_flash_and_shift")
        assertTrue("FLASH_SIGNAL_TOO_WEAK" in w4)
        assertTrue("EXCESSIVE_MOTION_SHIFT" in w4)
        assertTrue("FLASH_SPILL_ON_BACKGROUND" in w4)
        assertTrue("VENUE_TOO_DARK_REDLINE_HIT" in codesOf("dark_venue"))
        assertTrue("VENUE_TOO_BRIGHT_REDLINE_HIT" in codesOf("bright_atrium"))
    }

    @Test
    fun powerHintFormat() {
        assertEquals("1/16 → 1/8", LightingSolver.formatPowerHint("1/16", 1.0))
        assertEquals("1/16 → 1/8 -0.3", LightingSolver.formatPowerHint("1/16", 0.7))
        assertEquals("", LightingSolver.formatPowerHint("", 0.7))
    }
}
