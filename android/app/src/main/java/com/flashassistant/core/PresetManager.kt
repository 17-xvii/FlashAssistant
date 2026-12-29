package com.flashassistant.core

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import kotlin.math.log2
import kotlin.math.max

/** 外置热换预设管理器（与 Python src/config.py 数据契约完全一致，支持 JSON 新增未知字段自动生成表单）。 */
class PresetManager(private val context: Context) {

    private val presetsDir = File(context.filesDir, "presets")
    private val calFile = File(presetsDir, "camera_calibrations.json")
    private val safeNameRegex = Regex("^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

    companion object {
        const val DEFAULT_PRESET_NAME = "vision_log_input_v1"
    }

    init {
        presetsDir.mkdirs()
        ensureDefaultsCopied(force = false)
    }

    private fun ensureDefaultsCopied(force: Boolean) {
        val am = context.assets
        val names = am.list("presets") ?: return
        for (n in names) {
            if (!n.endsWith(".json")) continue
            val dst = File(presetsDir, n)
            if (force || !dst.exists()) {
                am.open("presets/$n").use { inp ->
                    dst.outputStream().use { out -> inp.copyTo(out) }
                }
            }
        }
    }

    private fun safeName(name: String): String {
        val clean = name.trim()
        require(safeNameRegex.matches(clean)) { "预设名称仅支持英文字母、数字、下划线与短横线（1-64位）" }
        return clean
    }

    fun listPresets(): JSONObject {
        val files = presetsDir.listFiles { f -> f.isFile && f.name.endsWith(".json") && f.name != "camera_calibrations.json" }
            ?.sortedBy { it.name } ?: emptyList()
        val arr = JSONArray()
        val items = mutableListOf<JSONObject>()
        for (f in files) {
            try {
                val raw = JSONObject(f.readText(Charsets.UTF_8))
                val stem = f.nameWithoutExtension
                items.add(
                    JSONObject()
                        .put("preset_name", raw.optString("preset_name", stem))
                        .put("display_name", raw.optString("display_name", stem).ifBlank { stem })
                        .put("description", raw.optString("description", ""))
                        .put("is_default", stem == DEFAULT_PRESET_NAME)
                )
            } catch (_: Exception) {
            }
        }
        items.sortWith(compareBy({ if (it.optBoolean("is_default")) 0 else 1 }, { it.optString("preset_name") }))
        items.forEach { arr.put(it) }
        return JSONObject().put("default", DEFAULT_PRESET_NAME).put("presets", arr)
    }

    fun loadRaw(name: String): JSONObject {
        val f = File(presetsDir, "${safeName(name)}.json")
        if (!f.exists()) throw IllegalArgumentException("未找到预设: $name")
        return JSONObject(f.readText(Charsets.UTF_8))
    }

    fun loadWithSchema(name: String): JSONObject {
        val raw = loadRaw(name)
        return JSONObject()
            .put("preset", raw)
            .put("schema", buildSchema(raw))
    }

    fun savePreset(name: String, raw: JSONObject): JSONObject {
        val clean = safeName(name)
        val copy = JSONObject(raw.toString())
        copy.put("preset_name", clean)
        File(presetsDir, "$clean.json").writeText(copy.toString(2), Charsets.UTF_8)
        return JSONObject()
            .put("preset", copy)
            .put("schema", buildSchema(copy))
    }

    fun resetDefaults(): JSONObject {
        ensureDefaultsCopied(force = true)
        return JSONObject().put("ok", true).put("presets", listPresets().getJSONArray("presets"))
    }

    fun lookupAnchor(model: String): Double {
        if (!calFile.exists()) return 0.16
        return try {
            val cals = JSONObject(calFile.readText(Charsets.UTF_8))
            if (cals.has(model)) return cals.getJSONObject(model).optDouble("anchor_cwl", 0.16)
            val ml = model.lowercase()
            val keys = cals.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                if (k == "default") continue
                if (k.lowercase() in ml || ml in k.lowercase()) {
                    return cals.getJSONObject(k).optDouble("anchor_cwl", 0.16)
                }
            }
            cals.optJSONObject("default")?.optDouble("anchor_cwl", 0.16) ?: 0.16
        } catch (_: Exception) {
            0.16
        }
    }

    fun saveCalibration(model: String, anchorCwl: Double, source: String): JSONObject {
        val cals = if (calFile.exists()) JSONObject(calFile.readText(Charsets.UTF_8)) else JSONObject()
        val entry = JSONObject()
            .put("anchor_cwl", kotlin.math.round(anchorCwl * 100000.0) / 100000.0)
            .put("headroom_ev", kotlin.math.round(-log2(max(anchorCwl, 1e-6)) * 100.0) / 100.0)
            .put("source", source)
        val key = model.trim().ifBlank { "default" }
        cals.put(key, entry)
        calFile.writeText(cals.toString(2), Charsets.UTF_8)
        return JSONObject(entry.toString()).put("model", key)
    }

    private fun buildSchema(raw: JSONObject): JSONArray {
        val targetsFields = JSONArray()
        val rimFields = JSONArray()
        val camFields = JSONArray()
        val flashFields = JSONArray()
        val extraFields = JSONArray()

        raw.optJSONObject("targets_ev")?.let { obj ->
            val keys = obj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                val f = inferField("targets_ev.$k", k, obj.get(k))
                if (k.startsWith("rim_")) rimFields.put(f) else targetsFields.put(f)
            }
        }
        raw.optJSONObject("camera_profile")?.let { obj ->
            val keys = obj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                if (k == "bright_fallback_apertures") continue
                camFields.put(inferField("camera_profile.$k", k, obj.get(k)))
            }
        }
        if (raw.has("flash_step_rounding")) {
            flashFields.put(inferField("flash_step_rounding", "flash_step_rounding", raw.get("flash_step_rounding")))
        }
        raw.optJSONObject("flash_current_powers")?.let { obj ->
            val keys = obj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                flashFields.put(inferField("flash_current_powers.$k", k, obj.get(k)))
            }
        }
        val reserved = setOf("preset_name", "display_name", "description", "camera_profile", "lighting_topology", "targets_ev", "flash_step_rounding", "flash_current_powers")
        val topKeys = raw.keys()
        while (topKeys.hasNext()) {
            val k = topKeys.next()
            if (k in reserved) continue
            val v = raw.get(k)
            if (v is JSONObject) {
                val sks = v.keys()
                while (sks.hasNext()) {
                    val sk = sks.next()
                    extraFields.put(inferField("$k.$sk", "$k.$sk", v.get(sk)))
                }
            } else {
                extraFields.put(inferField(k, k, v))
            }
        }

        val groups = JSONArray()
        fun addGroup(id: String, title: String, arr: JSONArray) {
            if (arr.length() > 0) groups.put(JSONObject().put("id", id).put("title", title).put("fields", arr))
        }
        addGroup("targets_ev", "目标 EV", targetsFields)
        addGroup("rim", "轮廓光模式", rimFields)
        addGroup("camera_profile", "机身红线与光圈", camFields)
        addGroup("flash", "步进与当前灯功率", flashFields)
        addGroup("extra", "扩展自定义字段", extraFields)
        return groups
    }

    private fun inferField(path: String, key: String, value: Any): JSONObject {
        fun rangeField(label: String, min: Double, max: Double, step: Double, unit: String, showPath: String? = null, showEq: String? = null): JSONObject {
            val o = JSONObject().put("path", path).put("label", label).put("type", "range")
                .put("min", min).put("max", max).put("step", step).put("unit", unit)
            if (showPath != null && showEq != null) {
                o.put("show_if", JSONObject().put("path", showPath).put("equals", showEq))
            }
            return o
        }
        fun segField(label: String, opts: List<Pair<Any, String>>): JSONObject {
            val arr = JSONArray()
            opts.forEach { (v, l) -> arr.put(JSONObject().put("value", v).put("label", l)) }
            return JSONObject().put("path", path).put("label", label).put("type", "segmented").put("options", arr)
        }
        return when (path) {
            "targets_ev.background_target" -> rangeField("背景目标", -3.0, 2.0, 0.1, "EV")
            "targets_ev.face_shadow_target" -> rangeField("暗颊目标", -2.0, 2.0, 0.1, "EV")
            "targets_ev.face_key_target" -> rangeField("亮颊目标", -1.0, 3.0, 0.1, "EV")
            "targets_ev.face_contrast_ratio" -> JSONObject().put("path", path).put("label", "目标光比").put("type", "number").put("min", 0.2).put("max", 3.5).put("step", 0.1).put("unit", "EV")
            "targets_ev.background_deadband" -> JSONObject().put("path", path).put("label", "背景免调死区").put("type", "number").put("min", 0.0).put("max", 0.6).put("step", 0.05).put("unit", "EV")
            "targets_ev.rim_mode" -> segField("轮廓光模式", listOf("absolute_ev" to "绝对亮度", "relative_lift" to "同区提亮比"))
            "targets_ev.rim_side" -> segField("轮廓光单边方向", listOf("same_as_key" to "与主光同侧", "auto_opposite" to "背光侧", "left" to "左侧", "right" to "右侧"))
            "targets_ev.rim_lift_target_ev" -> rangeField("提亮比目标", 0.2, 2.5, 0.1, "EV", "targets_ev.rim_mode", "relative_lift")
            "targets_ev.rim_ceiling_ev" -> rangeField("防过曝天花板", 0.0, 2.5, 0.1, "EV", "targets_ev.rim_mode", "relative_lift")
            "targets_ev.rim_target_abs" -> rangeField("轮廓绝对目标", -1.5, 2.0, 0.1, "EV", "targets_ev.rim_mode", "absolute_ev")
            "camera_profile.model" -> JSONObject().put("path", path).put("label", "基准机型").put("type", "text")
            "camera_profile.min_shutter" -> JSONObject().put("path", path).put("label", "最慢快门").put("type", "select").put("options", JSONArray().put(JSONObject().put("value", "1/160").put("label", "1/160")).put(JSONObject().put("value", "1/125").put("label", "1/125")).put(JSONObject().put("value", "1/100").put("label", "1/100")))
            "camera_profile.max_sync_shutter" -> JSONObject().put("path", path).put("label", "最高同步快门").put("type", "select").put("options", JSONArray().put(JSONObject().put("value", "1/160").put("label", "1/160")).put(JSONObject().put("value", "1/200").put("label", "1/200")).put(JSONObject().put("value", "1/250").put("label", "1/250")))
            "camera_profile.default_aperture" -> JSONObject().put("path", path).put("label", "默认基准光圈").put("type", "select_num").put("options", JSONArray(listOf(1.4, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0)))
            "camera_profile.aperture_mode" -> segField("光圈策略", listOf("lock_current" to "锁定当前", "fixed_default" to "固定默认"))
            "camera_profile.allowed_isos" -> JSONObject().put("path", path).put("label", "允许 ISO 列表").put("type", "number_list")
            "camera_profile.allowed_shutters" -> JSONObject().put("path", path).put("label", "允许快门(秒)").put("type", "number_list")
            "camera_profile.forbid_extended_iso" -> JSONObject().put("path", path).put("label", "禁用扩展 ISO 50").put("type", "boolean")
            "flash_step_rounding" -> segField("闪灯步进精度", listOf(0.1 to "0.1 档", 0.33 to "1/3 档"))
            "flash_current_powers.key" -> JSONObject().put("path", path).put("label", "当前主光功率(可选)").put("type", "power_select")
            "flash_current_powers.fill" -> JSONObject().put("path", path).put("label", "当前填充功率(可选)").put("type", "power_select")
            "flash_current_powers.rim" -> JSONObject().put("path", path).put("label", "当前轮廓功率(可选)").put("type", "power_select")
            else -> when (value) {
                is Boolean -> JSONObject().put("path", path).put("label", key.replace("_", " ")).put("type", "boolean")
                is Number -> JSONObject().put("path", path).put("label", key.replace("_", " ")).put("type", "number").put("min", -10.0).put("max", 1000.0).put("step", 0.1).put("unit", "")
                is JSONArray -> JSONObject().put("path", path).put("label", key.replace("_", " ")).put("type", "number_list")
                is String -> JSONObject().put("path", path).put("label", key.replace("_", " ")).put("type", "text")
                else -> JSONObject().put("path", path).put("label", key.replace("_", " ")).put("type", "json")
            }
        }
    }
}
