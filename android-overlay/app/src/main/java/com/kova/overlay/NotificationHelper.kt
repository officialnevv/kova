package com.kova.overlay

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat

// shortcut: polls /notifications/pending when overlay opens and after each /ask turn;
// Tier 4.1 NotificationListenerService will keep the app process alive for real-time polling without a foreground notification.
object NotificationHelper {
    const val CHANNEL_ID = "kova_alerts"
    private const val CHANNEL_NAME = "Kova"

    fun hasNotificationPermission(context: Context): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
            ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED

    fun ensureChannel(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java) ?: return
        if (manager.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            CHANNEL_NAME,
            NotificationManager.IMPORTANCE_DEFAULT,
        ).apply {
            description = "Alerts and task updates from Kova"
        }
        manager.createNotificationChannel(channel)
    }

    fun showNotification(context: Context, item: PendingNotification): Boolean {
        if (!hasNotificationPermission(context)) return false
        ensureChannel(context)

        val tapIntent = Intent(context, AssistActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val pendingIntent = PendingIntent.getActivity(
            context,
            item.id,
            tapIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val builder = NotificationCompat.Builder(context, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_kova_notification)
            .setContentTitle(item.title)
            .setContentText(item.body)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)

        if (item.body.length > 60) {
            builder.setStyle(NotificationCompat.BigTextStyle().bigText(item.body))
        }

        return try {
            NotificationManagerCompat.from(context).notify(item.id, builder.build())
            true
        } catch (_: SecurityException) {
            false
        }
    }

    suspend fun pollAndNotify(context: Context) {
        if (!hasNotificationPermission(context)) return
        val pending = BrainClient.fetchPendingNotifications()
        for (item in pending) {
            if (showNotification(context, item)) {
                BrainClient.ackNotification(item.id)
            }
        }
    }
}
