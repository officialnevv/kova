package com.kova.overlay

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.IOException
import java.net.ConnectException
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL

data class BrainReply(
    val speech: String?,
    val subtitle: String,
)

object BrainClient {
    const val DEFAULT_ENDPOINT = "http://127.0.0.1:8000/ask"

    internal fun buildRequestJson(text: String, source: String = "phone"): String =
        JSONObject()
            .put("text", text.trim())
            .put("source", source)
            .toString()

    internal fun parseReplyJson(body: String): BrainReply {
        val json = JSONObject(body)
        // org.json.JSONObject.optString returns literal "null" for JSON null values.
        val speech = if (json.isNull("speech")) null else json.optString("speech").trim().ifEmpty { null }
        val subtitle = json.optString("subtitle", "").trim()
        return BrainReply(speech = speech, subtitle = subtitle)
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
}
