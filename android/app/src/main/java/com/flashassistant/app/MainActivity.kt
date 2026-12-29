package com.flashassistant.app

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.view.WindowManager
import android.webkit.JavascriptInterface
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.appcompat.app.AppCompatActivity
import androidx.webkit.WebViewAssetLoader
import com.flashassistant.core.LightingSolver
import com.flashassistant.core.PresetManager
import com.flashassistant.core.Radiometry
import com.flashassistant.core.RawNativeBridge
import com.flashassistant.core.SandboxScenarios
import com.flashassistant.core.VisionPipeline
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

/**
 * FlashAssistant 纯离线安卓主界面：
 * - 通过 WebViewAssetLoader 离线加载共享 web/ 界面（零网络依赖）
 * - 通过 SAF ACTION_OPEN_DOCUMENT 直读小米澎湃 OTG 读卡器中的 .ARW/.CR2/.DNG/.JPG
 * - 全部计算在后台线程通过 LibRaw + MediaPipe 执行，回调前端 Promise
 */
class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var presetMgr: PresetManager
    private lateinit var visionPipeline: VisionPipeline
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private val selectedFiles = mutableListOf<Pair<File, String>>()
    private val measurementCache = LinkedHashMap<String, CachedMeasurement>()

    private var pendingPickReqId: String? = null
    private var pendingCalReqId: String? = null
    private var pendingExportPresetName: String? = null
    private var pendingExportReqId: String? = null

    private data class CachedMeasurement(
        val kind: String,
        val isSandbox: Boolean = false,
        var pairMeas: LightingSolver.MeasurementInput? = null,
        var singleData: JSONObject? = null,
        var overlayUrl: String = "",
        var zoomUrl: String = "",
        val cleanPreviewUrl: String = "",
        var rois: JSONObject? = null,
        val shiftDx: Int = 0,
        val shiftDy: Int = 0,
        var decodedShot1: com.flashassistant.core.DecodedImage? = null,
        var decodedShot2: com.flashassistant.core.DecodedImage? = null,
        var decodedSingle: com.flashassistant.core.DecodedImage? = null
    )

    companion object {
        private const val REQ_PICK_IMAGES = 1001
        private const val REQ_PICK_CAL_GRAY = 1002
        private const val REQ_EXPORT_PRESET = 1003
        private const val MAX_CACHE = 12
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        presetMgr = PresetManager(this)
        visionPipeline = VisionPipeline(this)

        webView = WebView(this)
        setContentView(webView)

        val assetLoader = WebViewAssetLoader.Builder()
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            cacheMode = WebSettings.LOAD_NO_CACHE
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            mediaPlaybackRequiresUserGesture = true
        }
        webView.setBackgroundColor(android.graphics.Color.parseColor("#0B0C0E"))
        webView.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                return assetLoader.shouldInterceptRequest(request.url)
            }
        }
        webView.addJavascriptInterface(NativeBridge(), "AndroidNative")
        webView.loadUrl("https://appassets.androidplatform.net/assets/web/index.html")
    }

    override fun onDestroy() {
        super.onDestroy()
        scope.cancel()
        webView.destroy()
    }

    private fun resolveCallback(reqId: String, json: JSONObject) {
        val escaped = JSONObject.quote(json.toString())
        runOnUiThread {
            webView.evaluateJavascript("window.__onNativeResult && window.__onNativeResult(${JSONObject.quote(reqId)}, $escaped);", null)
        }
    }

    private fun resolveError(reqId: String, message: String) {
        resolveCallback(reqId, JSONObject().put("__error", message))
    }

    private fun cachePut(id: String, m: CachedMeasurement) {
        synchronized(measurementCache) {
            if (measurementCache.size >= MAX_CACHE) {
                val oldest = measurementCache.keys.first()
                measurementCache.remove(oldest)
            }
            measurementCache[id] = m
            // 手机内存控制：仅保留最近 2 组解码图供手动框定毫秒重算
            val decodedKeys = measurementCache.entries.filter { it.value.decodedShot2 != null || it.value.decodedSingle != null }.map { it.key }
            var idx = 0
            while (decodedKeys.size - idx > 2) {
                val old = measurementCache[decodedKeys[idx++]]
                old?.decodedShot1 = null
                old?.decodedShot2 = null
                old?.decodedSingle = null
            }
        }
    }

    private fun queryDisplayName(uri: Uri): String {
        contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) return c.getString(0) ?: "photo.ARW"
        }
        return uri.lastPathSegment?.substringAfterLast('/') ?: "photo.ARW"
    }

    private fun copyUriToCache(uri: Uri, displayName: String, idx: Int): File {
        val dir = File(cacheDir, "selected").apply { mkdirs() }
        val safeExt = displayName.substringAfterLast('.', "ARW").replace(Regex("[^A-Za-z0-9]"), "")
        val out = File(dir, "slot_${idx}_${System.currentTimeMillis()}.$safeExt")
        contentResolver.openInputStream(uri)?.use { inp ->
            out.outputStream().use { dst -> inp.copyTo(dst) }
        } ?: throw IllegalStateException("无法读取所选文件: $displayName")
        return out
    }

    private inner class NativeBridge {
        @JavascriptInterface
        fun setKeepScreenOn(on: Boolean) {
            runOnUiThread {
                if (on) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
        }

        @JavascriptInterface
        fun dispatch(reqId: String, method: String, payloadJson: String) {
            val payload = try { JSONObject(payloadJson) } catch (_: Exception) { JSONObject() }
            scope.launch {
                try {
                    when (method) {
                        "getServerInfo" -> resolveCallback(
                            reqId,
                            JSONObject()
                                .put("app_name", "FlashAssistant")
                                .put("version", "1.2.0")
                                .put("stage_label", "v1.2.0 原型 · 算法与引导升级")
                                .put("stage_notice", "纯离线安卓原型（LibRaw + MediaPipe），支持手动 4 区框定、暂忽略轮廓光与低长调预设。")
                                .put("usable", false)
                                .put("lan_url", "纯离线本机运行")
                        )
                        "listPresets" -> resolveCallback(reqId, presetMgr.listPresets())
                        "getPreset" -> resolveCallback(reqId, presetMgr.loadWithSchema(payload.getString("name")))
                        "savePreset" -> resolveCallback(reqId, presetMgr.savePreset(payload.getString("name"), payload.getJSONObject("preset")))
                        "createPreset" -> resolveCallback(reqId, presetMgr.savePreset(payload.getString("preset_name"), payload.getJSONObject("preset")))
                        "importPreset" -> {
                            val raw = payload.getJSONObject("preset")
                            val name = raw.optString("preset_name", "")
                            if (name.isBlank()) throw IllegalArgumentException("导入 JSON 缺少 preset_name 字段")
                            resolveCallback(reqId, presetMgr.savePreset(name, raw))
                        }
                        "exportPreset" -> {
                            val name = payload.getString("name")
                            pendingExportPresetName = name
                            pendingExportReqId = reqId
                            runOnUiThread {
                                val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
                                    addCategory(Intent.CATEGORY_OPENABLE)
                                    type = "application/json"
                                    putExtra(Intent.EXTRA_TITLE, "$name.json")
                                }
                                @Suppress("DEPRECATION")
                                startActivityForResult(intent, REQ_EXPORT_PRESET)
                            }
                        }
                        "resetPresets" -> resolveCallback(reqId, presetMgr.resetDefaults())
                        "listSandbox" -> resolveCallback(reqId, SandboxScenarios.list())
                        "runSandbox" -> {
                            val sid = payload.getString("scenario_id")
                            val ignoreRim = payload.optBoolean("ignore_rim", false)
                            val preset = if (payload.has("preset_override") && !payload.isNull("preset_override")) {
                                payload.getJSONObject("preset_override")
                            } else {
                                presetMgr.loadRaw(payload.optString("preset_name", PresetManager.DEFAULT_PRESET_NAME))
                            }
                            val meas = SandboxScenarios.getMeasurement(sid)
                            val res = LightingSolver.solve(meas, preset, ignoreRim)
                            val preview = SandboxScenarios.renderPreview(meas)
                            val rois = SandboxScenarios.defaultRois()
                            val mid = "sbx_${UUID.randomUUID().toString().take(8)}"
                            cachePut(mid, CachedMeasurement("pair", isSandbox = true, pairMeas = meas, overlayUrl = preview, zoomUrl = preview, cleanPreviewUrl = preview, rois = rois))
                            res.put("measurement_id", mid).put("overlay_image", preview).put("face_zoom_image", preview)
                                .put("clean_preview_image", preview).put("rois", rois).put("mode", "sandbox")
                            resolveCallback(reqId, res)
                        }
                        "pickImages" -> {
                            pendingPickReqId = reqId
                            runOnUiThread {
                                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                                    addCategory(Intent.CATEGORY_OPENABLE)
                                    type = "*/*"
                                    putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                                }
                                @Suppress("DEPRECATION")
                                startActivityForResult(intent, REQ_PICK_IMAGES)
                            }
                        }
                        "pickCalibrateGray" -> {
                            pendingCalReqId = reqId
                            runOnUiThread {
                                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                                    addCategory(Intent.CATEGORY_OPENABLE)
                                    type = "*/*"
                                }
                                @Suppress("DEPRECATION")
                                startActivityForResult(intent, REQ_PICK_CAL_GRAY)
                            }
                        }
                        "analyzeSelected" -> {
                            val presetName = payload.optString("preset_name", PresetManager.DEFAULT_PRESET_NAME)
                            val swap = payload.optBoolean("swap", false)
                            val ignoreRim = payload.optBoolean("ignore_rim", false)
                            val preset = if (payload.has("preset_override") && !payload.isNull("preset_override")) {
                                payload.getJSONObject("preset_override")
                            } else presetMgr.loadRaw(presetName)
                            val rimSide = preset.optJSONObject("targets_ev")?.optString("rim_side", "auto_opposite") ?: "auto_opposite"
                            if (selectedFiles.isEmpty()) throw IllegalStateException("尚未选择任何照片")
                            if (selectedFiles.size == 1) {
                                val (f, name) = selectedFiles[0]
                                val img = Radiometry.decodeFile(f, name, presetMgr)
                                val er = visionPipeline.extractSingle(img, rimSide)
                                val res = LightingSolver.buildSingleResponse(er.data, preset)
                                val mid = "sgl_${UUID.randomUUID().toString().take(8)}"
                                cachePut(
                                    mid,
                                    CachedMeasurement(
                                        "single", singleData = er.data, overlayUrl = er.overlayUrl,
                                        zoomUrl = er.zoomUrl, cleanPreviewUrl = er.cleanPreviewUrl,
                                        rois = er.rois, decodedSingle = img
                                    )
                                )
                                res.put("measurement_id", mid).put("overlay_image", er.overlayUrl).put("face_zoom_image", er.zoomUrl)
                                    .put("clean_preview_image", er.cleanPreviewUrl).put("rois", er.rois)
                                resolveCallback(reqId, res)
                            } else {
                                val (f1, n1) = selectedFiles[0]
                                val (f2, n2) = selectedFiles[1]
                                val d1 = Radiometry.decodeFile(f1, n1, presetMgr)
                                val d2 = Radiometry.decodeFile(f2, n2, presetMgr)
                                val (s1, s2) = Radiometry.autoOrderPair(d1, d2, swap)
                                val pr = visionPipeline.extractPair(s1, s2, rimSide)
                                val res = LightingSolver.solve(pr.measurement, preset, ignoreRim)
                                val mid = "pair_${UUID.randomUUID().toString().take(8)}"
                                cachePut(
                                    mid,
                                    CachedMeasurement(
                                        "pair", pairMeas = pr.measurement, overlayUrl = pr.overlayUrl,
                                        zoomUrl = pr.zoomUrl, cleanPreviewUrl = pr.cleanPreviewUrl,
                                        rois = pr.rois, shiftDx = pr.shiftDx, shiftDy = pr.shiftDy,
                                        decodedShot1 = s1, decodedShot2 = s2
                                    )
                                )
                                res.put("measurement_id", mid).put("overlay_image", pr.overlayUrl).put("face_zoom_image", pr.zoomUrl)
                                    .put("clean_preview_image", pr.cleanPreviewUrl).put("rois", pr.rois).put("mode", "pair")
                                resolveCallback(reqId, res)
                            }
                        }
                        "recalculate" -> {
                            val mid = payload.getString("measurement_id")
                            val ignoreRim = payload.optBoolean("ignore_rim", false)
                            val cached = synchronized(measurementCache) { measurementCache[mid] }
                                ?: throw IllegalStateException("测光缓存已失效，请重新选图")
                            val preset = if (payload.has("preset_override") && !payload.isNull("preset_override")) {
                                payload.getJSONObject("preset_override")
                            } else {
                                presetMgr.loadRaw(payload.optString("preset_name", PresetManager.DEFAULT_PRESET_NAME))
                            }
                            val res = if (cached.kind == "single" && cached.singleData != null) {
                                LightingSolver.buildSingleResponse(cached.singleData!!, preset)
                            } else {
                                LightingSolver.solve(cached.pairMeas!!, preset, ignoreRim).put("mode", if (cached.isSandbox) "sandbox" else "pair")
                            }
                            res.put("measurement_id", mid).put("overlay_image", cached.overlayUrl).put("face_zoom_image", cached.zoomUrl)
                                .put("clean_preview_image", cached.cleanPreviewUrl.ifBlank { cached.overlayUrl })
                                .put("rois", cached.rois ?: JSONObject.NULL)
                            resolveCallback(reqId, res)
                        }
                        "recalculateManualRoi" -> {
                            val mid = payload.getString("measurement_id")
                            val rois = payload.getJSONObject("rois")
                            val ignoreRim = payload.optBoolean("ignore_rim", false)
                            val cached = synchronized(measurementCache) { measurementCache[mid] }
                                ?: throw IllegalStateException("测光缓存已失效，请重新选图")
                            val preset = if (payload.has("preset_override") && !payload.isNull("preset_override")) {
                                payload.getJSONObject("preset_override")
                            } else {
                                presetMgr.loadRaw(payload.optString("preset_name", PresetManager.DEFAULT_PRESET_NAME))
                            }
                            val res = when {
                                cached.isSandbox -> {
                                    cached.rois = rois
                                    LightingSolver.solve(cached.pairMeas!!, preset, ignoreRim).also { out ->
                                        out.optJSONArray("warnings")?.put(
                                            JSONObject().put("code", "MANUAL_ROI_SANDBOX_DEMO").put("level", "info")
                                                .put("title", "沙盒演示模式")
                                                .put("message", "已记录你的手动框定位置；导入真实 RAW 照片时将按 16-bit 线性像素精确重采样。")
                                        )
                                        out.put("mode", "sandbox")
                                    }
                                }
                                cached.kind == "single" -> {
                                    val img = cached.decodedSingle ?: throw IllegalStateException("原始解码缓存已回收，请重新选图")
                                    val sr = visionPipeline.resampleSingleManual(img, rois, cached.singleData?.optString("key_side", "left") ?: "left")
                                    cached.singleData = sr.data; cached.overlayUrl = sr.overlayUrl; cached.zoomUrl = sr.zoomUrl; cached.rois = rois
                                    LightingSolver.buildSingleResponse(sr.data, preset)
                                }
                                else -> {
                                    val s1 = cached.decodedShot1 ?: throw IllegalStateException("原始解码缓存已回收，请重新选图")
                                    val s2 = cached.decodedShot2 ?: throw IllegalStateException("原始解码缓存已回收，请重新选图")
                                    val oldM = cached.pairMeas!!
                                    val pr = visionPipeline.resamplePairManual(s1, s2, rois, cached.shiftDx, cached.shiftDy, oldM.keySide, oldM.motionShiftRatio)
                                    cached.pairMeas = pr.measurement; cached.overlayUrl = pr.overlayUrl; cached.zoomUrl = pr.zoomUrl; cached.rois = rois
                                    LightingSolver.solve(pr.measurement, preset, ignoreRim).put("mode", "pair")
                                }
                            }
                            res.put("measurement_id", mid).put("overlay_image", cached.overlayUrl).put("face_zoom_image", cached.zoomUrl)
                                .put("clean_preview_image", cached.cleanPreviewUrl.ifBlank { cached.overlayUrl })
                                .put("rois", cached.rois ?: JSONObject.NULL)
                            resolveCallback(reqId, res)
                        }
                        else -> resolveError(reqId, "未知方法: $method")
                    }
                } catch (e: Exception) {
                    resolveError(reqId, e.message ?: e.javaClass.simpleName)
                }
            }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        when (requestCode) {
            REQ_PICK_IMAGES -> {
                val reqId = pendingPickReqId ?: return
                pendingPickReqId = null
                if (resultCode != Activity.RESULT_OK || data == null) {
                    resolveCallback(reqId, JSONObject().put("items", JSONArray()))
                    return
                }
                val uris = mutableListOf<Uri>()
                data.clipData?.let { clip ->
                    for (i in 0 until minOf(2, clip.itemCount)) uris.add(clip.getItemAt(i).uri)
                } ?: data.data?.let { uris.add(it) }

                scope.launch {
                    try {
                        selectedFiles.forEach { it.first.delete() }
                        selectedFiles.clear()
                        val arr = JSONArray()
                        uris.forEachIndexed { idx, uri ->
                            val name = queryDisplayName(uri)
                            val f = copyUriToCache(uri, name, idx)
                            selectedFiles.add(f to name)
                            val thumbUrl = Radiometry.extractThumbDataUrl(f)
                            arr.put(JSONObject().put("name", name).put("size", f.length()).put("thumb_url", thumbUrl))
                        }
                        resolveCallback(reqId, JSONObject().put("items", arr))
                    } catch (e: Exception) {
                        resolveError(reqId, e.message ?: "读取所选文件失败")
                    }
                }
            }
            REQ_PICK_CAL_GRAY -> {
                val reqId = pendingCalReqId ?: return
                pendingCalReqId = null
                val uri = data?.data
                if (resultCode != Activity.RESULT_OK || uri == null) {
                    resolveCallback(reqId, JSONObject().put("ok", false))
                    return
                }
                scope.launch {
                    try {
                        val name = queryDisplayName(uri)
                        if (!Radiometry.isRaw(name)) throw IllegalArgumentException("标定仅支持 RAW 原图（如 .ARW / .CR2 / .DNG）")
                        val f = copyUriToCache(uri, name, 99)
                        val arr = RawNativeBridge.nativeCalibrateGray(f.absolutePath)
                            ?: throw IllegalStateException("RAW 标定解码失败")
                        val meanY = arr[0]
                        if (meanY !in 0.04..0.45) {
                            throw IllegalArgumentException("中心区域线性亮度异常（%.4f），请确认是对着均匀灰/白面按 0.0 EV 拍摄".format(meanY))
                        }
                        val cal = presetMgr.saveCalibration("Sony ILCE-7C", meanY, "user_calibrated:$name")
                        f.delete()
                        resolveCallback(reqId, JSONObject().put("ok", true).put("calibration", cal))
                    } catch (e: Exception) {
                        resolveError(reqId, e.message ?: "标定失败")
                    }
                }
            }
            REQ_EXPORT_PRESET -> {
                val reqId = pendingExportReqId ?: return
                val pName = pendingExportPresetName ?: return
                pendingExportReqId = null
                pendingExportPresetName = null
                val uri = data?.data
                if (resultCode != Activity.RESULT_OK || uri == null) {
                    resolveCallback(reqId, JSONObject().put("ok", false))
                    return
                }
                scope.launch {
                    try {
                        val raw = presetMgr.loadRaw(pName)
                        contentResolver.openOutputStream(uri)?.use { out ->
                            out.write(raw.toString(2).toByteArray(Charsets.UTF_8))
                        }
                        resolveCallback(reqId, JSONObject().put("ok", true).put("message", "已导出 $pName.json"))
                    } catch (e: Exception) {
                        resolveError(reqId, e.message ?: "导出失败")
                    }
                }
            }
        }
    }
}
