package com.kova.overlay

import android.graphics.Color as AndroidColor
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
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
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch

private sealed interface OverviewState {
    data object Loading : OverviewState
    data class Loaded(val data: BrainOverview) : OverviewState
    data object Offline : OverviewState
}

class SettingsActivity : ComponentActivity() {

    private var enabledApps by mutableStateOf(KovaPrefs.DEFAULT_WHITELIST_PACKAGES)
    private var naturalVoice by mutableStateOf(true)
    private var followUpEnabled by mutableStateOf(true)
    private var overviewState by mutableStateOf<OverviewState>(OverviewState.Loading)
    private var overviewJob: Job? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(AndroidColor.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.dark(AndroidColor.TRANSPARENT),
        )

        loadLocalPrefs()
        refreshOverview()

        setContent {
            KovaTheme {
                SettingsScreen(
                    enabledApps = enabledApps,
                    naturalVoice = naturalVoice,
                    followUpEnabled = followUpEnabled,
                    overviewState = overviewState,
                    onToggleSocialApp = { pkg, enabled ->
                        enabledApps = KovaPrefs.setSocialAppEnabled(this, pkg, enabled)
                    },
                    onToggleNaturalVoice = { enabled ->
                        naturalVoice = enabled
                        KovaPrefs.setNaturalVoiceEnabled(this, enabled)
                    },
                    onToggleFollowUp = { enabled ->
                        followUpEnabled = enabled
                        KovaPrefs.setFollowUpEnabled(this, enabled)
                    },
                    onRefreshOverview = { refreshOverview() },
                )
            }
        }
    }

    override fun onResume() {
        super.onResume()
        loadLocalPrefs()
        refreshOverview()
    }

    private fun loadLocalPrefs() {
        enabledApps = KovaPrefs.getEnabledSocialApps(this)
        naturalVoice = KovaPrefs.isNaturalVoiceEnabled(this)
        followUpEnabled = KovaPrefs.isFollowUpEnabled(this)
    }

    private fun refreshOverview() {
        overviewJob?.cancel()
        overviewState = OverviewState.Loading
        overviewJob = lifecycleScope.launch {
            overviewState = BrainClient.fetchOverview().fold(
                onSuccess = { OverviewState.Loaded(it) },
                onFailure = { OverviewState.Offline },
            )
        }
    }
}

@Composable
private fun SettingsScreen(
    enabledApps: Set<String>,
    naturalVoice: Boolean,
    followUpEnabled: Boolean,
    overviewState: OverviewState,
    onToggleSocialApp: (String, Boolean) -> Unit,
    onToggleNaturalVoice: (Boolean) -> Unit,
    onToggleFollowUp: (Boolean) -> Unit,
    onRefreshOverview: () -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(KovaBg)
            .statusBarsPadding()
            .navigationBarsPadding()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 20.dp, vertical = 20.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            KovaMark(modifier = Modifier.size(26.dp))
            Spacer(Modifier.width(10.dp))
            Text(
                text = "Kova",
                color = KovaTextPrimary,
                fontSize = 22.sp,
                fontWeight = FontWeight.Bold,
            )
        }

        Spacer(Modifier.height(24.dp))

        SectionLabel(title = "Social Apps")
        Spacer(Modifier.height(8.dp))
        SettingsCard {
            KovaPrefs.DEFAULT_SOCIAL_APPS.forEachIndexed { index, app ->
                val checked = app.packageName in enabledApps
                ToggleRow(
                    title = app.displayName,
                    subtitle = null,
                    checked = checked,
                    onCheckedChange = { onToggleSocialApp(app.packageName, it) },
                )
                if (index < KovaPrefs.DEFAULT_SOCIAL_APPS.lastIndex) {
                    CardDivider()
                }
            }
        }

        Spacer(Modifier.height(24.dp))

        SectionLabel(title = "Voice & Behavior")
        Spacer(Modifier.height(8.dp))
        SettingsCard {
            ToggleRow(
                title = "Natural Voice",
                subtitle = "Speak replies when helpful; stay silent for quick actions",
                checked = naturalVoice,
                onCheckedChange = onToggleNaturalVoice,
            )
            CardDivider()
            ToggleRow(
                title = "6s Follow-Up Window",
                subtitle = "Keep listening briefly after each reply",
                checked = followUpEnabled,
                onCheckedChange = onToggleFollowUp,
            )
        }

        Spacer(Modifier.height(24.dp))

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            SectionLabel(title = "Memory & Open Requests")
            Text(
                text = "Refresh",
                color = MaterialTheme.colorScheme.primary,
                fontSize = 13.sp,
                fontWeight = FontWeight.Medium,
                modifier = Modifier
                    .clickable(onClick = onRefreshOverview)
                    .padding(horizontal = 4.dp, vertical = 2.dp),
            )
        }
        Spacer(Modifier.height(8.dp))
        OverviewSection(state = overviewState)

        Spacer(Modifier.height(16.dp))
    }
}

@Composable
private fun SectionLabel(title: String) {
    Text(
        text = title,
        color = KovaTextMuted,
        fontSize = 13.sp,
        fontWeight = FontWeight.SemiBold,
    )
}

@Composable
private fun SettingsCard(content: @Composable () -> Unit) {
    Surface(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(16.dp),
        color = KovaSurface,
        border = BorderStroke(1.dp, KovaBorder),
    ) {
        Column(modifier = Modifier.fillMaxWidth()) {
            content()
        }
    }
}

@Composable
private fun CardDivider() {
    HorizontalDivider(
        modifier = Modifier.padding(horizontal = 16.dp),
        thickness = 1.dp,
        color = KovaBorder,
    )
}

@Composable
private fun ToggleRow(
    title: String,
    subtitle: String?,
    checked: Boolean,
    onCheckedChange: (Boolean) -> Unit,
) {
    val accent = MaterialTheme.colorScheme.primary
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clickable { onCheckedChange(!checked) }
            .padding(horizontal = 16.dp, vertical = 14.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween,
    ) {
        Column(
            modifier = Modifier
                .weight(1f)
                .padding(end = 12.dp),
            verticalArrangement = Arrangement.spacedBy(2.dp),
        ) {
            Text(
                text = title,
                color = KovaTextPrimary,
                fontSize = 15.sp,
                fontWeight = FontWeight.Medium,
            )
            if (subtitle != null) {
                Text(
                    text = subtitle,
                    color = KovaTextMuted,
                    fontSize = 13.sp,
                    lineHeight = 18.sp,
                )
            }
        }
        Switch(
            checked = checked,
            onCheckedChange = onCheckedChange,
            colors = SwitchDefaults.colors(
                checkedThumbColor = MaterialTheme.colorScheme.onPrimary,
                checkedTrackColor = accent,
                uncheckedThumbColor = KovaTextMuted,
                uncheckedTrackColor = KovaBg,
                uncheckedBorderColor = KovaBorder,
            ),
        )
    }
}

@Composable
private fun OverviewSection(state: OverviewState) {
    when (state) {
        OverviewState.Loading -> {
            SettingsCard {
                Text(
                    text = "Loading memory...",
                    color = KovaTextMuted,
                    fontSize = 14.sp,
                    modifier = Modifier.padding(16.dp),
                )
            }
        }

        OverviewState.Offline -> {
            SettingsCard {
                Text(
                    text = "Brain offline — start Kova in Termux to view saved memory and open requests.",
                    color = KovaTextMuted,
                    fontSize = 14.sp,
                    lineHeight = 20.sp,
                    modifier = Modifier.padding(16.dp),
                )
            }
        }

        is OverviewState.Loaded -> {
            val openTasks = state.data.tasks.filter { it.status.equals("open", ignoreCase = true) }
            val facts = state.data.facts
            val memories = state.data.memories

            if (openTasks.isEmpty() && facts.isEmpty() && memories.isEmpty()) {
                SettingsCard {
                    Text(
                        text = "Nothing saved yet.",
                        color = KovaTextMuted,
                        fontSize = 14.sp,
                        modifier = Modifier.padding(16.dp),
                    )
                }
                return
            }

            SettingsCard {
                var needsDivider = false

                if (openTasks.isNotEmpty()) {
                    GroupHeader("Open Requests")
                    openTasks.forEachIndexed { idx, task ->
                        val meta = listOfNotNull(task.person, task.sourceApp, task.dueAt)
                            .joinToString(" · ")
                            .ifEmpty { null }
                        OverviewRow(primary = task.description, secondary = meta)
                        if (idx < openTasks.lastIndex) CardDivider()
                    }
                    needsDivider = true
                }

                if (facts.isNotEmpty()) {
                    if (needsDivider) CardDivider()
                    GroupHeader("Facts")
                    facts.forEachIndexed { idx, fact ->
                        OverviewRow(primary = fact.value, secondary = fact.key)
                        if (idx < facts.lastIndex) CardDivider()
                    }
                    needsDivider = true
                }

                if (memories.isNotEmpty()) {
                    if (needsDivider) CardDivider()
                    GroupHeader("Memories")
                    memories.forEachIndexed { idx, memory ->
                        OverviewRow(primary = memory.summary, secondary = memory.topic)
                        if (idx < memories.lastIndex) CardDivider()
                    }
                }
            }
        }
    }
}

@Composable
private fun GroupHeader(label: String) {
    Text(
        text = label,
        color = MaterialTheme.colorScheme.primary,
        fontSize = 12.sp,
        fontWeight = FontWeight.SemiBold,
        modifier = Modifier.padding(start = 16.dp, end = 16.dp, top = 14.dp, bottom = 4.dp),
    )
}

@Composable
private fun OverviewRow(primary: String, secondary: String?) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 16.dp, vertical = 10.dp),
        verticalArrangement = Arrangement.spacedBy(2.dp),
    ) {
        Text(
            text = primary,
            color = KovaTextPrimary,
            fontSize = 14.sp,
            lineHeight = 20.sp,
        )
        if (!secondary.isNullOrBlank()) {
            Text(
                text = secondary,
                color = KovaTextMuted,
                fontSize = 12.sp,
                lineHeight = 16.sp,
            )
        }
    }
}
