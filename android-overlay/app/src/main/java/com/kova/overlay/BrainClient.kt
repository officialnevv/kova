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
import java.net.URLEncoder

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

data class SocialIncoming(
    val app: String,
    val sender: String,
    val text: String,
    val replyHandle: String? = null,
    val conversation: String? = null,
)

data class PendingReply(
    val id: Int,
    val replyHandle: String,
    val text: String,
)

data class OverviewTask(
    val id: Int,
    val description: String,
    val person: String? = null,
    val sourceApp: String? = null,
    val dueAt: String? = null,
    val status: String = "open",
)

data class OverviewFact(
    val key: String,
    val value: String,
)

data class OverviewMemory(
    val id: Int,
    val topic: String,
    val summary: String,
)

data class BrainOverview(
    val tasks: List<OverviewTask>,
    val facts: List<OverviewFact>,
    val memories: List<OverviewMemory>,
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

    internal fun buildSocialIncomingJson(msg: SocialIncoming): String =
        JSONObject()
            .put("app", msg.app.trim())
            .put("sender", msg.sender.trim())
            .put("text", msg.text.trim())
            .put("reply_handle", msg.replyHandle?.trim()?.ifEmpty { null } ?: JSONObject.NULL)
            .put("conversation", msg.conversation?.trim()?.ifEmpty { null } ?: JSONObject.NULL)
            .toString()

    internal fun buildReplyAckJson(ok: Boolean, error: String? = null): String {
        val json = JSONObject().put("ok", ok)
        val cleanError = error?.trim()?.ifEmpty { null }
        if (cleanError != null) {
            json.put("error", cleanError)
        }
        return json.toString()
    }

    internal fun buildPendingNotificationsUrl(
        baseUrl: String = DEFAULT_BASE_URL,
        target: String? = "phone",
    ): String {
        val cleanTarget = target?.trim()?.ifEmpty { null }
        return if (cleanTarget != null) {
            "$baseUrl/notifications/pending?target=${URLEncoder.encode(cleanTarget, "UTF-8")}"
        } else {
            "$baseUrl/notifications/pending"
        }
    }

    internal fun isValidMediaPath(relativeUrl: String): Boolean {
        val trimmed = relativeUrl.trim()
        if (!trimmed.startsWith("/media/") || trimmed.length <= "/media/".length) return false
        if (trimmed.contains("..") || trimmed.contains("://") || trimmed.contains('\\')) return false
        return trimmed.none { it.isWhitespace() }
    }

    internal fun parseReplyJson(body: String): BrainReply {
        val json = JSONObject(body)
        val speech = json.optNullableString("speech")
        val subtitle = json.optString("subtitle", "").trim()
        val imageUrl = json.optNullableString("image_url")
        return BrainReply(speech = speech, subtitle = subtitle, imageUrl = imageUrl)
    }

    internal fun parseNotificationsJson(body: String): List<PendingNotification> {
        val array = extractArray(body, "notifications", "items") ?: return emptyList()
        val out = ArrayList<PendingNotification>(array.length())
        for (i in 0 until array.length()) {
            val item = array.optJSONObject(i) ?: continue
            val id = item.optInt("id", -1)
            if (id < 0) continue
            val title = item.optNullableString("title").orEmpty()
            val message = item.optNullableString("body")
                ?: item.optNullableString("message")
                ?: ""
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

    internal fun parsePendingRepliesJson(body: String): List<PendingReply> {
        val array = extractArray(body, "replies", "items") ?: return emptyList()
        val out = ArrayList<PendingReply>(array.length())
        for (i in 0 until array.length()) {
            val item = array.optJSONObject(i) ?: continue
            val id = item.optInt("id", -1)
            val handle = item.optNullableString("reply_handle") ?: continue
            val text = item.optNullableString("text") ?: continue
            if (id < 0) continue
            out.add(PendingReply(id = id, replyHandle = handle, text = text))
        }
        return out
    }

    internal fun parseOverviewJson(body: String): BrainOverview {
        val json = JSONObject(body)

        val tasksArray = json.optJSONArray("tasks") ?: json.optJSONArray("open_tasks")
        val tasks = ArrayList<OverviewTask>()
        if (tasksArray != null) {
            for (i in 0 until tasksArray.length()) {
                val item = tasksArray.optJSONObject(i) ?: continue
                val description = item.optNullableString("description")
                    ?: item.optNullableString("title")
                    ?: continue
                tasks.add(
                    OverviewTask(
                        id = item.optInt("id", i),
                        description = description,
                        person = item.optNullableString("person"),
                        sourceApp = item.optNullableString("source_app"),
                        dueAt = item.optNullableString("due_at"),
                        status = item.optNullableString("status") ?: "open",
                    ),
                )
            }
        }

        val factsArray = json.optJSONArray("facts")
        val facts = ArrayList<OverviewFact>()
        if (factsArray != null) {
            for (i in 0 until factsArray.length()) {
                val item = factsArray.optJSONObject(i) ?: continue
                val key = item.optNullableString("key") ?: continue
                val value = item.optNullableString("value") ?: continue
                facts.add(OverviewFact(key = key, value = value))
            }
        }

        val memoriesArray = json.optJSONArray("memories") ?: json.optJSONArray("recent_memories")
        val memories = ArrayList<OverviewMemory>()
        if (memoriesArray != null) {
            for (i in 0 until memoriesArray.length()) {
                val item = memoriesArray.optJSONObject(i) ?: continue
                val summary = item.optNullableString("summary") ?: continue
                val topic = item.optNullableString("topic") ?: "Memory"
                memories.add(
                    OverviewMemory(
                        id = item.optInt("id", i),
                        topic = topic,
                        summary = summary,
                    ),
                )
            }
        }

        return BrainOverview(tasks = tasks, facts = facts, memories = memories)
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

    suspend fun postSocialIncoming(
        msg: SocialIncoming,
        baseUrl: String = DEFAULT_BASE_URL,
    ): Boolean = withContext(Dispatchers.IO) {
        if (msg.app.isBlank() || msg.sender.isBlank() || msg.text.isBlank()) return@withContext false
        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/social/incoming").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 4_000
                readTimeout = 15_000
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json")
            }
            conn.outputStream.use { out ->
                out.write(buildSocialIncomingJson(msg).toByteArray(Charsets.UTF_8))
            }
            conn.responseCode in 200..299
        } catch (_: Exception) {
            false
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun fetchPendingReplies(
        baseUrl: String = DEFAULT_BASE_URL,
    ): List<PendingReply> = withContext(Dispatchers.IO) {
        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/social/replies/pending").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 4_000
                readTimeout = 5_000
                setRequestProperty("Accept", "application/json")
            }
            if (conn.responseCode !in 200..299) return@withContext emptyList()
            val body = conn.inputStream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            parsePendingRepliesJson(body)
        } catch (_: Exception) {
            emptyList()
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun ackReply(
        id: Int,
        ok: Boolean,
        error: String? = null,
        baseUrl: String = DEFAULT_BASE_URL,
    ): Boolean = withContext(Dispatchers.IO) {
        if (id < 0) return@withContext false
        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/social/replies/$id/ack").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 4_000
                readTimeout = 5_000
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json")
            }
            conn.outputStream.use { out ->
                out.write(buildReplyAckJson(ok = ok, error = error).toByteArray(Charsets.UTF_8))
            }
            conn.responseCode in 200..299
        } catch (_: Exception) {
            false
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun fetchOverview(
        baseUrl: String = DEFAULT_BASE_URL,
    ): Result<BrainOverview> = withContext(Dispatchers.IO) {
        var conn: HttpURLConnection? = null
        try {
            conn = (URL("$baseUrl/overview").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 4_000
                readTimeout = 6_000
                setRequestProperty("Accept", "application/json")
            }
            val code = conn.responseCode
            if (code !in 200..299) {
                return@withContext Result.failure(IOException("Brain error ($code)"))
            }
            val body = conn.inputStream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            Result.success(parseOverviewJson(body))
        } catch (_: ConnectException) {
            Result.failure(IOException("Brain offline"))
        } catch (_: SocketTimeoutException) {
            Result.failure(IOException("Brain timed out"))
        } catch (e: Exception) {
            Result.failure(e)
        } finally {
            conn?.disconnect()
        }
    }

    suspend fun fetchPendingNotifications(
        target: String? = "phone",
        baseUrl: String = DEFAULT_BASE_URL,
    ): List<PendingNotification> = withContext(Dispatchers.IO) {
        var conn: HttpURLConnection? = null
        try {
            val url = buildPendingNotificationsUrl(baseUrl = baseUrl, target = target)
            conn = (URL(url).openConnection() as HttpURLConnection).apply {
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

    private fun extractArray(body: String, vararg wrapperKeys: String): JSONArray? {
        val trimmed = body.trim()
        if (trimmed.isEmpty()) return null
        return when {
            trimmed.startsWith("[") -> JSONArray(trimmed)
            trimmed.startsWith("{") -> {
                val obj = JSONObject(trimmed)
                wrapperKeys.firstNotNullOfOrNull { key -> obj.optJSONArray(key) }
            }
            else -> null
        }
    }

    // org.json.JSONObject.optString returns literal "null" for JSON null values.
    private fun JSONObject.optNullableString(key: String): String? =
        if (isNull(key)) null else optString(key).trim().ifEmpty { null }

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
