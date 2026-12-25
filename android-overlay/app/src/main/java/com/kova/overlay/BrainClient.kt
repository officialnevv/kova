package com.kova.overlay

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.ConnectException
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL

data class BrainReply(
    val speech: String?,
    val subtitle: String,
    val imageUrl: String? = null,
)

data class PendingNotification(
    val id: Int,
    val title: String,
    val body: String,
)

object BrainClient {
    const val DEFAULT_BASE_URL = "http://127.0.0.1:8000"
    const val DEFAULT_ENDPOINT = "$DEFAULT_BASE_URL/ask"
    private const val MAX_MEDIA_BYTES = 10 * 1024 * 1024

    internal fun buildRequestJson(text: String, source: String = "phone"): String =
        JSONObject()
            .put("text", text.trim())
            .put("source", source)
            .toString()

    internal fun buildTtsRequestJson(text: String): String =
        JSONObject()
            .put("text", text.trim())
            .toString()

    internal fun isValidMediaPath(relativeUrl: String): Boolean {
        val trimmed = relativeUrl.trim()
        if (!trimmed.startsWith("/media/") || trimmed.length <= "/media/".length) return false
        if (trimmed.contains("..") || trimmed.contains("://") || trimmed.contains('\\')) return false
        return trimmed.none { it.isWhitespace() }
    }

    internal fun parseReplyJson(body: String): BrainReply {
        val json = JSONObject(body)
        // org.json.JSONObject.optString returns literal "null" for JSON null values.
        val speech = if (json.isNull("speech")) null else json.optString("speech").trim().ifEmpty { null }
        val subtitle = json.optString("subtitle", "").trim()
        val imageUrl = if (json.isNull("image_url")) null else json.optString("image_url").trim().ifEmpty { null }
        return BrainReply(speech = speech, subtitle = subtitle, imageUrl = imageUrl)
    }

    internal fun parseNotificationsJson(body: String): List<PendingNotification> {
        val trimmed = body.trim()
        if (trimmed.isEmpty()) return emptyList()
        val array = when {
            trimmed.startsWith("[") -> JSONArray(trimmed)
            trimmed.startsWith("{") -> {
                val obj = JSONObject(trimmed)
                obj.optJSONArray("notifications") ?: obj.optJSONArray("items") ?: return emptyList()
            }
            else -> return emptyList()
        }

        val out = ArrayList<PendingNotification>(array.length())
        for (i in 0 until array.length()) {
            val item = array.optJSONObject(i) ?: continue
            val id = item.optInt("id", -1)
            if (id < 0) continue
            val title = if (item.isNull("title")) "" else item.optString("title").trim()
            val rawBody = if (item.isNull("body")) "" else item.optString("body").trim()
            val message = rawBody.ifEmpty {
                if (item.isNull("message")) "" else item.optString("message").trim()
            }
            if (title.isEmpty() && message.isEmpty()) continue
            out.add(
                PendingNotification(
                    id = id,
                    title = title.ifEmpty { "Kova" },
                    body = message,
                ),
            )
        }
        return out
    }

    suspend fun ask(
        text: String,
        endpoint: String = DEFAULT_ENDPOINT,
    ): Result<BrainReply> = withContext(Dispatchers.IO) {
        val cleaned = text.trim()
        if (cleaned.isEmpty()) {
            return@withContext Result.failure(IllegalArgumentException("Empty prompt"))
        }

        var conn: HttpURLConnection? = null
        try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 5_000
                readTimeout = 45_000
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json")
            }

            conn.outputStream.use { out ->
                out.write(buildRequestJson(cleaned).toByteArray(Charsets.UTF_8))
            }

            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()

            if (code !in 200..299) {
                return@withContext Result.failure(IOException("Brain error ($code)"))
            }
            Result.success(parseReplyJson(body))
        } catch (_: ConnectException) {
            Result.failure(IOException("Can't reach Brain on localhost:8000"))
        } catch (_: SocketTimeoutException) {
            Result.failure(IOException("Brain timed out"))
        } catch (e: Exception) {
            Result.failure(e)
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun synthesizeSpeech(
        text: String,
        baseUrl: String = DEFAULT_BASE_URL,
    ): ByteArray? = withContext(Dispatchers.IO) {
        val cleaned = text.trim()
        if (cleaned.isEmpty()) return@withContext null

        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/tts").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 8_000
                readTimeout = 8_000
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "audio/mpeg")
            }

            conn.outputStream.use { out ->
                out.write(buildTtsRequestJson(cleaned).toByteArray(Charsets.UTF_8))
            }

            if (conn.responseCode != HttpURLConnection.HTTP_OK) return@withContext null
            readBoundedBytes(conn)?.takeIf { it.isNotEmpty() }
        } catch (_: Exception) {
            null
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun fetchImage(
        relativeUrl: String,
        baseUrl: String = DEFAULT_BASE_URL,
    ): ByteArray? = withContext(Dispatchers.IO) {
        val cleaned = relativeUrl.trim()
        if (!isValidMediaPath(cleaned)) return@withContext null

        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl$cleaned").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 5_000
                readTimeout = 10_000
                setRequestProperty("Accept", "image/*")
            }

            if (conn.responseCode != HttpURLConnection.HTTP_OK) return@withContext null
            readBoundedBytes(conn)?.takeIf { it.isNotEmpty() }
        } catch (_: Exception) {
            null
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun fetchPendingNotifications(
        baseUrl: String = DEFAULT_BASE_URL,
    ): List<PendingNotification> = withContext(Dispatchers.IO) {
        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/notifications/pending").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 4_000
                readTimeout = 5_000
                setRequestProperty("Accept", "application/json")
            }

            if (conn.responseCode !in 200..299) return@withContext emptyList()
            val body = conn.inputStream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            parseNotificationsJson(body)
        } catch (_: Exception) {
            emptyList()
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun ackNotification(
        id: Int,
        baseUrl: String = DEFAULT_BASE_URL,
    ): Boolean = withContext(Dispatchers.IO) {
        if (id < 0) return@withContext false
        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/notifications/$id/ack").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 4_000
                readTimeout = 5_000
                setRequestProperty("Accept", "application/json")
            }
            conn.outputStream.use { it.write(ByteArray(0)) }
            conn.responseCode in 200..299
        } catch (_: Exception) {
            false
        } finally {
            conn?.disconnect()
        }
    }

    private fun readBoundedBytes(conn: HttpURLConnection): ByteArray? {
        val input = conn.inputStream ?: return null
        val out = ByteArrayOutputStream()
        val buf = ByteArray(8 * 1024)
        var total = 0
        input.use { stream ->
            while (true) {
                val n = stream.read(buf)
                if (n < 0) break
                total += n
                if (total > MAX_MEDIA_BYTES) return null
                out.write(buf, 0, n)
            }
        }
        return out.toByteArray()
    }
}
