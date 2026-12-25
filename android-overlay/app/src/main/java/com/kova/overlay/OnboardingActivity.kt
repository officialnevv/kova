package com.kova.overlay

import android.Manifest
import android.app.role.RoleManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color as AndroidColor
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat

class OnboardingActivity : ComponentActivity() {

    private var hasMic by mutableStateOf(false)
    private var isDefaultAssistant by mutableStateOf(false)
    private var hasMessageAccess by mutableStateOf(false)
    private var hasNotifications by mutableStateOf(true)
    private var promptedAssistant by mutableStateOf(false)
    private var promptedMessageAccess by mutableStateOf(false)
    private var promptedNotifications by mutableStateOf(false)

    private val needsNotificationRuntimePermission: Boolean
        get() = Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU

    private val micLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        hasMic = granted
        if (granted) advanceSetupFlow()
    }

    private val notificationsLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        hasNotifications = granted
        promptedNotifications = true
        if (granted) NotificationHelper.ensureChannel(this)
        advanceSetupFlow()
    }

    private val assistantRoleLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult(),
    ) {
        refreshPermissions()
        advanceSetupFlow()
    }

    private val messageAccessLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult(),
    ) {
        refreshPermissions()
        advanceSetupFlow()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        if (isOnboardingDone(this)) {
            openSettingsAndFinish()
            return
        }

        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(AndroidColor.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.dark(AndroidColor.TRANSPARENT),
        )
        refreshPermissions()

        setContent {
            KovaTheme {
                MeetKovaScreen(
                    isDefaultAssistant = isDefaultAssistant,
                    hasMessageAccess = hasMessageAccess,
                    hasMic = hasMic,
                    showNotificationsCard = needsNotificationRuntimePermission,
                    hasNotifications = hasNotifications,
                    canFinishNow = hasMic &&
                        (isDefaultAssistant || promptedAssistant) &&
                        (hasMessageAccess || promptedMessageAccess) &&
                        (!needsNotificationRuntimePermission || hasNotifications || promptedNotifications),
                    onTapAssistant = { requestDefaultAssistant() },
                    onTapMessageAccess = { requestMessageAccess() },
                    onTapMic = { micLauncher.launch(Manifest.permission.RECORD_AUDIO) },
                    onTapNotifications = { requestNotificationsPermission() },
                    onContinue = { handlePrimaryAction() },
                )
            }
        }
    }

    override fun onResume() {
        super.onResume()
        refreshPermissions()
    }

    private fun refreshPermissions() {
        hasMic = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO,
        ) == PackageManager.PERMISSION_GRANTED
        isDefaultAssistant = getSystemService(RoleManager::class.java)
            ?.isRoleHeld(RoleManager.ROLE_ASSISTANT) == true
        hasMessageAccess = NotificationManagerCompat
            .getEnabledListenerPackages(this)
            .contains(packageName)
        hasNotifications = NotificationHelper.hasNotificationPermission(this)
    }

    private fun handlePrimaryAction() {
        when {
            !hasMic -> micLauncher.launch(Manifest.permission.RECORD_AUDIO)
            !isDefaultAssistant && !promptedAssistant -> requestDefaultAssistant()
            !hasMessageAccess && !promptedMessageAccess -> requestMessageAccess()
            needsNotificationRuntimePermission && !hasNotifications && !promptedNotifications ->
                requestNotificationsPermission()
            else -> finishOnboarding()
        }
    }

    private fun advanceSetupFlow() {
        when {
            !hasMic -> Unit
            !isDefaultAssistant && !promptedAssistant -> requestDefaultAssistant()
            !hasMessageAccess && !promptedMessageAccess -> requestMessageAccess()
            needsNotificationRuntimePermission && !hasNotifications && !promptedNotifications ->
                requestNotificationsPermission()
            isDefaultAssistant && hasMessageAccess && (!needsNotificationRuntimePermission || hasNotifications) ->
                finishOnboarding()
        }
    }

    private fun requestNotificationsPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            promptedNotifications = true
            notificationsLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    private fun requestMessageAccess() {
        promptedMessageAccess = true
        messageAccessLauncher.launch(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS))
    }

    private fun requestDefaultAssistant() {
        promptedAssistant = true
        val roleManager = getSystemService(RoleManager::class.java)
        val intent = if (roleManager?.isRoleAvailable(RoleManager.ROLE_ASSISTANT) == true) {
            roleManager.createRequestRoleIntent(RoleManager.ROLE_ASSISTANT)
        } else {
            Intent(Settings.ACTION_VOICE_INPUT_SETTINGS)
        }
        assistantRoleLauncher.launch(intent)
    }

    private fun finishOnboarding() {
        if (hasNotifications) NotificationHelper.ensureChannel(this)
        KovaPrefs.setOnboardingDone(this, true)
        openSettingsAndFinish()
    }

    private fun openSettingsAndFinish() {
        startActivity(Intent(this, SettingsActivity::class.java))
        finish()
    }

    companion object {
        fun isOnboardingDone(context: Context): Boolean = KovaPrefs.isOnboardingDone(context)
    }
}

@Composable
private fun MeetKovaScreen(
    isDefaultAssistant: Boolean,
    hasMessageAccess: Boolean,
    hasMic: Boolean,
    showNotificationsCard: Boolean,
    hasNotifications: Boolean,
    canFinishNow: Boolean,
    onTapAssistant: () -> Unit,
    onTapMessageAccess: () -> Unit,
    onTapMic: () -> Unit,
    onTapNotifications: () -> Unit,
    onContinue: () -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(KovaBg)
            .statusBarsPadding()
            .navigationBarsPadding()
            .padding(horizontal = 24.dp, vertical = 24.dp),
    ) {
        Column(
            modifier = Modifier
                .weight(1f)
                .verticalScroll(rememberScrollState()),
        ) {
            Spacer(Modifier.height(16.dp))
            KovaBadge(size = 56.dp)
            Spacer(Modifier.height(24.dp))

            Text(
                text = "Meet Kova",
                color = KovaTextPrimary,
                fontSize = 28.sp,
                fontWeight = FontWeight.Bold,
            )
            Spacer(Modifier.height(10.dp))
            Text(
                text = "Your personal assistant across phone, PC, and laptop. Allow these quick permissions once—you won't see this again.",
                color = KovaTextMuted,
                fontSize = 15.sp,
                lineHeight = 22.sp,
            )

            Spacer(Modifier.height(28.dp))

            PermissionCard(
                index = "1",
                title = "Default Assistant",
                description = "Summon Kova anytime by holding the power button",
                granted = isDefaultAssistant,
                onClick = onTapAssistant,
            )
            Spacer(Modifier.height(14.dp))
            PermissionCard(
                index = "2",
                title = "Message Access",
                description = "Read whitelisted chats and send quick replies for you",
                granted = hasMessageAccess,
                onClick = onTapMessageAccess,
            )
            Spacer(Modifier.height(14.dp))
            PermissionCard(
                index = "3",
                title = "Microphone",
                description = "Listen naturally whenever you speak to Kova",
                granted = hasMic,
                onClick = onTapMic,
            )
            if (showNotificationsCard) {
                Spacer(Modifier.height(14.dp))
                PermissionCard(
                    index = "4",
                    title = "Notifications",
                    description = "Receive alerts and updates when Kova finishes tasks",
                    granted = hasNotifications,
                    onClick = onTapNotifications,
                )
            }
            Spacer(Modifier.height(20.dp))
        }

        Button(
            onClick = onContinue,
            modifier = Modifier
                .fillMaxWidth()
                .height(52.dp),
            shape = CircleShape,
            colors = ButtonDefaults.buttonColors(
                containerColor = MaterialTheme.colorScheme.primary,
                contentColor = MaterialTheme.colorScheme.onPrimary,
            ),
        ) {
            Text(
                text = if (canFinishNow) "Continue" else "Grant & Continue",
                fontSize = 15.sp,
                fontWeight = FontWeight.SemiBold,
            )
        }
    }
}

@Composable
private fun PermissionCard(
    index: String,
    title: String,
    description: String,
    granted: Boolean,
    onClick: () -> Unit,
) {
    val accent = MaterialTheme.colorScheme.primary
    Surface(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(16.dp))
            .clickable(onClick = onClick),
        shape = RoundedCornerShape(16.dp),
        color = KovaSurface,
        border = BorderStroke(1.dp, KovaBorder),
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 16.dp, vertical = 18.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            Box(
                modifier = Modifier
                    .size(28.dp)
                    .clip(CircleShape)
                    .background(accent.copy(alpha = if (granted) 0.24f else 0.14f)),
                contentAlignment = Alignment.Center,
            ) {
                Text(
                    text = if (granted) "✓" else index,
                    color = accent,
                    fontSize = 13.sp,
                    fontWeight = FontWeight.SemiBold,
                )
            }
            Column(verticalArrangement = Arrangement.spacedBy(3.dp)) {
                Text(
                    text = title,
                    color = KovaTextPrimary,
                    fontSize = 15.sp,
                    fontWeight = FontWeight.SemiBold,
                )
                Text(
                    text = description,
                    color = KovaTextMuted,
                    fontSize = 13.sp,
                    lineHeight = 18.sp,
                )
            }
        }
    }
}
