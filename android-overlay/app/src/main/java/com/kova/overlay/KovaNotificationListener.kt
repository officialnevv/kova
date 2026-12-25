package com.kova.overlay

import android.app.Notification
import android.app.PendingIntent
import android.app.RemoteInput
import android.content.Intent
import android.os.Bundle
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.UUID

internal data class DirectReplyTarget(
    val action: Notification.Action,
    val remoteInput: RemoteInput,
)

internal class ExpiringHandleStore<T>(
    private val maxEntries: Int = MAX_ENTRIES,
    private val ttlMs: Long = DEFAULT_TTL_MS,
    private val clock: () -> Long = System::currentTimeMillis,
) {
    private data class Entry<T>(val value: T, val createdAtMs: Long)

    private val lock = Any()
    private val entries = LinkedHashMap<String, Entry<T>>()

    fun put(value: T): String = synchronized(lock) {
        val now = clock()
        pruneLocked(now)
        var handle = generateHandle()
        while (entries.containsKey(handle)) {
            handle = generateHandle()
        }
        entries[handle] = Entry(value, now)
        while (entries.size > maxEntries) {
            val oldestKey = entries.entries.firstOrNull()?.key ?: break
            entries.remove(oldestKey)
        }
        handle
    }

    fun get(handle: String): T? = synchronized(lock) {
        val now = clock()
        pruneLocked(now)
        entries[handle]?.value
    }

    fun size(): Int = synchronized(lock) {
        pruneLocked(clock())
        entries.size
    }

    fun clear() = synchronized(lock) {
        entries.clear()
    }

    private fun pruneLocked(now: Long) {
        val iter = entries.entries.iterator()
        while (iter.hasNext()) {
            val entry = iter.next().value
            if (now - entry.createdAtMs > ttlMs) {
                iter.remove()
            }
        }
    }

    companion object {
        const val MAX_ENTRIES = 100
        const val DEFAULT_TTL_MS = 12L * 60L * 60L * 1_000L

        private fun generateHandle(): String =
            UUID.randomUUID().toString().replace("-", "").take(12)
    }
}

internal object ReplyHandleStore {
    private val store = ExpiringHandleStore<DirectReplyTarget>()

    fun put(action: Notification.Action, remoteInput: RemoteInput): String =
        store.put(DirectReplyTarget(action, remoteInput))

    fun get(handle: String): DirectReplyTarget? = store.get(handle)

    fun clear() = store.clear()
}

class KovaNotificationListener : NotificationListenerService() {

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var pollJob: Job? = null

    private val dedupLock = Any()
    private val recentMessages = LinkedHashMap<String, Long>()

    override fun onListenerConnected() {
        super.onListenerConnected()
        startPollingLoop()
    }

    override fun onListenerDisconnected() {
        pollJob?.cancel()
        pollJob = null
        super.onListenerDisconnected()
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        val statusBarNotification = sbn ?: return
        val pkg = statusBarNotification.packageName ?: return
        val enabledPackages = KovaPrefs.getEnabledSocialApps(applicationContext)
        if (!KovaPrefs.isPackageWhitelisted(pkg, enabledPackages, packageName)) return

        val notification = statusBarNotification.notification ?: return
        if (shouldIgnoreNotification(statusBarNotification.isOngoing, notification.flags)) return

        val extras = notification.extras ?: return
        val sender = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString()?.trim().orEmpty()
        val bigText = extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString()?.trim().orEmpty()
        val shortText = extras.getCharSequence(Notification.EXTRA_TEXT)?.toString()?.trim().orEmpty()
        val text = bigText.ifEmpty { shortText }
        if (sender.isEmpty() || text.isEmpty()) return

        val conversation = extras.getCharSequence(Notification.EXTRA_CONVERSATION_TITLE)
            ?.toString()
            ?.trim()
            ?.ifEmpty { null }

        if (isDuplicateRecentlySeen("$pkg|$sender|$text|${conversation.orEmpty()}")) return

        val replyTarget = findDirectReplyTarget(notification)
        val replyHandle = replyTarget?.let { ReplyHandleStore.put(it.action, it.remoteInput) }
        val payload = SocialIncoming(
            app = KovaPrefs.appNameForPackage(pkg),
            sender = sender,
            text = text,
            replyHandle = replyHandle,
            conversation = conversation,
        )

        serviceScope.launch {
            BrainClient.postSocialIncoming(payload)
        }
    }

    private fun startPollingLoop() {
        pollJob?.cancel()
        pollJob = serviceScope.launch {
            while (isActive) {
                pollPendingReplies()
                NotificationHelper.pollAndNotify(applicationContext, target = "phone")
                delay(POLL_INTERVAL_MS)
            }
        }
    }

    private suspend fun pollPendingReplies() {
        val pending = BrainClient.fetchPendingReplies()
        for (reply in pending) {
            val error = executeDirectReply(reply)
            BrainClient.ackReply(
                id = reply.id,
                ok = error == null,
                error = error,
            )
        }
    }

    private fun executeDirectReply(reply: PendingReply): String? {
        val target = ReplyHandleStore.get(reply.replyHandle)
            ?: return "Reply handle expired or unavailable"
        val actionIntent = target.action.actionIntent
            ?: return "Direct reply action has no PendingIntent"

        return try {
            val fillIntent = Intent()
            val results = Bundle().apply {
                putCharSequence(target.remoteInput.resultKey, reply.text)
            }
            RemoteInput.addResultsToIntent(arrayOf(target.remoteInput), fillIntent, results)
            actionIntent.send(applicationContext, 0, fillIntent)
            null
        } catch (e: PendingIntent.CanceledException) {
            "Direct reply intent was canceled"
        } catch (e: Exception) {
            e.message?.takeIf { it.isNotBlank() } ?: "Failed to send direct reply"
        }
    }

    private fun findDirectReplyTarget(notification: Notification): DirectReplyTarget? {
        val actions = notification.actions ?: return null
        for (action in actions) {
            if (action.actionIntent == null) continue
            val inputs = action.remoteInputs ?: continue
            val input = inputs.firstOrNull { it.allowFreeFormInput } ?: inputs.firstOrNull()
            if (input != null) {
                return DirectReplyTarget(action = action, remoteInput = input)
            }
        }
        return null
    }

    private fun isDuplicateRecentlySeen(key: String): Boolean = synchronized(dedupLock) {
        val now = System.currentTimeMillis()
        val iter = recentMessages.entries.iterator()
        while (iter.hasNext()) {
            if (now - iter.next().value > DEDUP_WINDOW_MS) {
                iter.remove()
            }
        }
        val prev = recentMessages[key]
        if (prev != null && now - prev <= DEDUP_WINDOW_MS) {
            return true
        }
        recentMessages[key] = now
        while (recentMessages.size > MAX_DEDUP_ENTRIES) {
            val oldest = recentMessages.entries.firstOrNull()?.key ?: break
            recentMessages.remove(oldest)
        }
        false
    }

    override fun onDestroy() {
        pollJob?.cancel()
        serviceScope.cancel()
        super.onDestroy()
    }

    companion object {
        private const val POLL_INTERVAL_MS = 4_000L
        private const val DEDUP_WINDOW_MS = 5_000L
        private const val MAX_DEDUP_ENTRIES = 50

        internal fun shouldIgnoreNotification(isOngoing: Boolean, flags: Int): Boolean {
            if (isOngoing) return true
            if ((flags and Notification.FLAG_ONGOING_EVENT) != 0) return true
            if ((flags and Notification.FLAG_GROUP_SUMMARY) != 0) return true
            if ((flags and Notification.FLAG_FOREGROUND_SERVICE) != 0) return true
            return false
        }
    }
}
