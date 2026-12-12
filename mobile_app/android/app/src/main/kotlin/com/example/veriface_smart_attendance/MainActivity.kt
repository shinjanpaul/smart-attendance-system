package com.example.veriface_smart_attendance

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.FilterInputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : Activity() {
    companion object {
        private var lastRenderCrashMs: Long = 0L
    }
    private var webView: WebView? = null
    private var fileUploadCallback: ValueCallback<Array<Uri>>? = null
    private val FILE_CHOOSER_REQUEST_CODE = 1001
    private val PERMISSION_REQUEST_CODE = 2001

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        setTheme(R.style.NormalTheme)
        super.onCreate(savedInstanceState)

        // Request camera and storage permissions early on startup
        requestRequiredPermissions()

        val wv = WebView(this)
        webView = wv

        val layoutParams = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.MATCH_PARENT
        )
        wv.layoutParams = layoutParams

        // Configure high-performance WebView settings
        val settings = wv.settings
        settings.javaScriptEnabled = true
        settings.domStorageEnabled = true
        settings.databaseEnabled = true
        settings.allowFileAccess = true
        settings.allowContentAccess = true
        settings.allowFileAccessFromFileURLs = true
        settings.allowUniversalAccessFromFileURLs = true
        settings.mediaPlaybackRequiresUserGesture = false
        settings.useWideViewPort = true
        settings.loadWithOverviewMode = true
        settings.cacheMode = WebSettings.LOAD_NO_CACHE
        settings.userAgentString = settings.userAgentString + " VeriFaceAndroid/1.2"

        wv.scrollBarStyle = View.SCROLLBARS_INSIDE_OVERLAY
        wv.isVerticalScrollBarEnabled = false
        wv.isHorizontalScrollBarEnabled = false

        // WebChromeClient: Grant camera/audio permissions & handle file/photo selection
        wv.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest?) {
                request?.let {
                    runOnUiThread {
                        it.grant(it.resources)
                    }
                }
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?
            ): Boolean {
                try {
                    fileUploadCallback?.onReceiveValue(null)
                } catch (_: Exception) {}
                fileUploadCallback = filePathCallback

                return try {
                    val acceptTypes = fileChooserParams?.acceptTypes
                        ?.flatMap { it.split(",") }
                        ?.map { it.trim() }
                        ?.filter { it.isNotEmpty() }
                        ?: emptyList()
                    val wantsNonImage = acceptTypes.any { !it.startsWith("image/") }
                    val allowMultiple = fileChooserParams?.mode == FileChooserParams.MODE_OPEN_MULTIPLE

                    val intent = Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        type = if (wantsNonImage) "*/*" else "image/*"
                        if (wantsNonImage) {
                            val mimeTypes = mutableListOf<String>()
                            acceptTypes.forEach { t ->
                                when {
                                    t.contains("/") -> mimeTypes.add(t)
                                    t.equals(".pdf", ignoreCase = true) -> mimeTypes.add("application/pdf")
                                    t.equals(".doc", ignoreCase = true) -> mimeTypes.add("application/msword")
                                    t.equals(".docx", ignoreCase = true) -> mimeTypes.add("application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                                }
                            }
                            if (mimeTypes.isNotEmpty()) {
                                putExtra(Intent.EXTRA_MIME_TYPES, mimeTypes.toTypedArray())
                            }
                        }
                        putExtra(Intent.EXTRA_ALLOW_MULTIPLE, allowMultiple)
                    }

                    val chooserIntent = Intent.createChooser(
                        intent,
                        if (wantsNonImage) "Select File or Photo" else "Select Photo"
                    )
                    startActivityForResult(chooserIntent, FILE_CHOOSER_REQUEST_CODE)
                    true
                } catch (_: Exception) {
                    try {
                        fileUploadCallback?.onReceiveValue(null)
                    } catch (_: Exception) {}
                    fileUploadCallback = null
                    false
                }
            }
        }

        // WebViewClient: Keep page navigation internal & cache heavy ONNX weights in app internal storage
        wv.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, url: String?): Boolean {
                return false
            }

            override fun onRenderProcessGone(view: WebView?, detail: RenderProcessGoneDetail?): Boolean {
                runOnUiThread {
                    webView?.let {
                        (it.parent as? ViewGroup)?.removeView(it)
                        it.destroy()
                    }
                    webView = null
                    val now = System.currentTimeMillis()
                    if (now - lastRenderCrashMs > 10_000L) {
                        lastRenderCrashMs = now
                        recreate()
                    } else {
                        android.widget.Toast.makeText(
                            this@MainActivity,
                            "Low device memory during AI init. Close background apps and reopen VeriFace AI.",
                            android.widget.Toast.LENGTH_LONG
                        ).show()
                    }
                }
                return true
            }

            override fun shouldInterceptRequest(
                view: WebView?,
                request: WebResourceRequest?
            ): WebResourceResponse? {
                if (request == null || !request.method.equals("GET", ignoreCase = true)) {
                    return null
                }
                val urlStr = request.url?.toString() ?: return null
                val cacheRelPath = when {
                    urlStr.startsWith("https://ymcakklhzkuylowlhzms.supabase.co/storage/v1/object/public/insightface-models/") ->
                        "models/" + urlStr.substringAfter("insightface-models/").substringBefore("?")
                    urlStr.startsWith("https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/") ->
                        "ort/" + urlStr.substringAfter("onnxruntime-web@1.20.1/dist/").substringBefore("?")
                    else -> return null
                }
                if (cacheRelPath.contains("..")) return null

                val mimeType = when {
                    cacheRelPath.endsWith(".wasm", ignoreCase = true) -> "application/wasm"
                    cacheRelPath.endsWith(".js", ignoreCase = true) || cacheRelPath.endsWith(".mjs", ignoreCase = true) -> "application/javascript"
                    cacheRelPath.endsWith(".json", ignoreCase = true) -> "application/json"
                    else -> "application/octet-stream"
                }
                val textEncoding = if (mimeType == "application/javascript" || mimeType == "application/json") "UTF-8" else null

                val cacheDir = File(filesDir, "veriface_onnx_cache")
                val targetFile = File(cacheDir, cacheRelPath)
                if (urlStr.contains("refresh_cache=1") && targetFile.exists()) {
                    targetFile.delete()
                }
                if (targetFile.exists() && targetFile.length() > 0L) {
                    val headers = mapOf(
                        "Access-Control-Allow-Origin" to "*",
                        "Access-Control-Expose-Headers" to "Content-Length, X-VeriFace-Disk-Cache",
                        "Content-Length" to targetFile.length().toString(),
                        "X-VeriFace-Disk-Cache" to "hit"
                    )
                    return try {
                        WebResourceResponse(mimeType, textEncoding, 200, "OK", headers, FileInputStream(targetFile))
                    } catch (_: Exception) {
                        null
                    }
                }

                // First-time download: stream live to WebView while teeing to internal app storage
                return try {
                    val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                        connectTimeout = 15000
                        readTimeout = 30000
                        instanceFollowRedirects = true
                        requestMethod = "GET"
                    }
                    val statusCode = conn.responseCode
                    if (statusCode !in 200..299) {
                        conn.disconnect()
                        return null
                    }
                    val expectedLen = conn.contentLengthLong
                    targetFile.parentFile?.mkdirs()
                    val tmpFile = File(targetFile.parentFile, "${targetFile.name}.${Thread.currentThread().id}.${System.nanoTime()}.tmp")
                    val teeOut = FileOutputStream(tmpFile)
                    val upstream = conn.inputStream

                    val teeStream = object : FilterInputStream(upstream) {
                        private var bytesWritten = 0L
                        private var completed = false
                        private var closed = false

                        private fun maybeFinalize(eof: Boolean) {
                            if (eof && (expectedLen < 0L || bytesWritten == expectedLen)) {
                                completed = true
                            }
                        }

                        override fun read(): Int {
                            val b = super.read()
                            if (b == -1) {
                                maybeFinalize(true)
                            } else {
                                teeOut.write(b)
                                bytesWritten++
                            }
                            return b
                        }

                        override fun read(b: ByteArray, off: Int, len: Int): Int {
                            val n = super.read(b, off, len)
                            if (n == -1) {
                                maybeFinalize(true)
                            } else if (n > 0) {
                                teeOut.write(b, off, n)
                                bytesWritten += n
                            }
                            return n
                        }

                        override fun close() {
                            if (closed) return
                            closed = true
                            try {
                                teeOut.flush()
                                teeOut.close()
                            } catch (_: Exception) {
                            }
                            try {
                                super.close()
                            } catch (_: Exception) {
                            }
                            try {
                                conn.disconnect()
                            } catch (_: Exception) {
                            }
                            if (completed && tmpFile.length() > 0L) {
                                if (targetFile.exists()) targetFile.delete()
                                if (!tmpFile.renameTo(targetFile)) {
                                    tmpFile.delete()
                                }
                            } else {
                                tmpFile.delete()
                            }
                        }
                    }

                    val headers = mutableMapOf(
                        "Access-Control-Allow-Origin" to "*",
                        "Access-Control-Expose-Headers" to "Content-Length, X-VeriFace-Disk-Cache",
                        "X-VeriFace-Disk-Cache" to "caching"
                    )
                    if (expectedLen > 0L) {
                        headers["Content-Length"] = expectedLen.toString()
                    }
                    WebResourceResponse(mimeType, textEncoding, 200, "OK", headers, teeStream)
                } catch (_: Exception) {
                    null
                }
            }
        }

        // Bridge JS document/PDF opener & download listener to Android external viewer/browser
        wv.addJavascriptInterface(object {
            @JavascriptInterface
            fun openExternalUrl(rawUrl: String?) {
                runOnUiThread {
                    openInExternalViewer(rawUrl)
                }
            }
        }, "VeriFaceAndroid")
        wv.setDownloadListener { url, _, _, _, _ ->
            openInExternalViewer(url)
        }

        // Render the full native WebView directly to screen
        setContentView(wv)

        // Purge stale Android WebView HTTP/asset disk cache on every launch while keeping session storage intact
        wv.clearCache(true)
        wv.clearFormData()
        val versionCode = try {
            val pInfo = packageManager.getPackageInfo(packageName, 0)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) pInfo.longVersionCode else @Suppress("DEPRECATION") pInfo.versionCode.toLong()
        } catch (e: Exception) {
            11L
        }

        // Load the complete, verified VeriFace AI web portal bundled directly in assets with version cache-buster
        wv.loadUrl("file:///android_asset/index.html?v=$versionCode")
    }

    private fun openInExternalViewer(rawUrl: String?) {
        val clean = rawUrl?.trim() ?: return
        if (!(clean.startsWith("https://", ignoreCase = true) || clean.startsWith("http://", ignoreCase = true))) {
            return
        }
        try {
            val viewIntent = Intent(Intent.ACTION_VIEW, Uri.parse(clean)).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(viewIntent)
        } catch (_: Exception) {
            android.widget.Toast.makeText(
                this,
                "No browser or PDF viewer found to open this file.",
                android.widget.Toast.LENGTH_SHORT
            ).show()
        }
    }

    private fun requestRequiredPermissions() {
        val permissions = mutableListOf(
            Manifest.permission.CAMERA
        )
        if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.S_V2) {
            permissions.add(Manifest.permission.READ_EXTERNAL_STORAGE)
        }
        val needed = permissions.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (needed.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, needed.toTypedArray(), PERMISSION_REQUEST_CODE)
        }
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == FILE_CHOOSER_REQUEST_CODE) {
            val cb = fileUploadCallback ?: return
            fileUploadCallback = null

            var results: Array<Uri>? = null
            try {
                if (resultCode == RESULT_OK && data != null) {
                    val clipData = data.clipData
                    val dataUri = data.data
                    val dataString = data.dataString
                    if (clipData != null && clipData.itemCount > 0) {
                        val uris = mutableListOf<Uri>()
                        for (i in 0 until clipData.itemCount) {
                            clipData.getItemAt(i)?.uri?.let { uris.add(it) }
                        }
                        if (uris.isNotEmpty()) results = uris.toTypedArray()
                    } else if (dataUri != null) {
                        results = arrayOf(dataUri)
                    } else if (dataString != null) {
                        results = arrayOf(Uri.parse(dataString))
                    }
                }
            } catch (_: Exception) {
                results = null
            }
            try {
                cb.onReceiveValue(results)
            } catch (_: Exception) {}
        }
    }

    override fun onKeyDown(keyCode: Int, event: KeyEvent?): Boolean {
        if (keyCode == KeyEvent.KEYCODE_BACK) {
            webView?.let {
                if (it.canGoBack()) {
                    it.goBack()
                    return true
                }
            }
        }
        return super.onKeyDown(keyCode, event)
    }

    override fun onDestroy() {
        webView?.destroy()
        super.onDestroy()
    }
}
