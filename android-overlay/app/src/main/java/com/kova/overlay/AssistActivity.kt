package com.kova.overlay

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color as AndroidColor
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Bundle
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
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
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.util.Locale
import java.util.UUID
import kotlin.math.sin

private enum class OverlayPhase { Listening, Thinking, Replying, Error }

class AssistActivity : ComponentActivity(), TextToSpeech.OnInitListener {

    private var phase by mutableStateOf(OverlayPhase.Listening)
    private var lineText by mutableStateOf("Listening...")
    private var rmsLevel by mutableFloatStateOf(0f)

    private var speechRecognizer: SpeechRecognizer? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var pendingSpeech: String? = null
    private var activeJob: Job? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(AndroidColor.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.dark(AndroidColor.TRANSPARENT),
        )

        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            startActivity(Intent(this, OnboardingActivity::class.java))
            finish()
            return
        }

        tts = TextToSpeech(this, this)

        setContent {
            KovaTheme {
                VoiceOverlaySheet(
                    phase = phase,
                    text = lineText,
                    rmsLevel = rmsLevel,
                    onDismiss = { dismissCleanly() },
                )
            }
        }

        startListening()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        startListening()
    }

    override fun onInit(status: Int) {
        if (status != TextToSpeech.SUCCESS) {
            // Fallback: if TTS engine isn't available, dismiss shortly after displaying the subtitle.
            pendingSpeech?.let {
                pendingSpeech = null
                scheduleDismiss(1_800L)
            }
            return
        }
        tts?.language = Locale.getDefault()
        tts?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(utteranceId: String?) = Unit
            override fun onDone(utteranceId: String?) = runOnUiThread { scheduleDismiss(700L) }
            @Deprecated("Deprecated in Java")
            override fun onError(utteranceId: String?) = runOnUiThread { scheduleDismiss(900L) }
        })
        ttsReady = true
        pendingSpeech?.let {
            pendingSpeech = null
            speakNow(it)
        }
    }

    private fun startListening() {
        activeJob?.cancel()
        tts?.stop()
        pendingSpeech = null
        rmsLevel = 0f

        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            showErrorAndDismiss("Speech recognition unavailable")
            return
        }

        phase = OverlayPhase.Listening
        lineText = "Listening..."

        speechRecognizer?.destroy()
        speechRecognizer = SpeechRecognizer.createSpeechRecognizer(this).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onReadyForSpeech(params: Bundle?) = Unit
                override fun onBeginningOfSpeech() = Unit
                override fun onBufferReceived(buffer: ByteArray?) = Unit
                override fun onEndOfSpeech() {
                    rmsLevel = 0f
                }

                override fun onRmsChanged(rmsdB: Float) {
                    rmsLevel = ((rmsdB + 2f) / 12f).coerceIn(0f, 1f)
                }

                override fun onPartialResults(partialResults: Bundle?) {
                    val partial = partialResults
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                    if (!partial.isNullOrEmpty()) {
                        lineText = partial
                    }
                }

                override fun onResults(results: Bundle?) {
                    val spoken = results
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                    if (spoken.isNullOrEmpty()) {
                        showErrorAndDismiss("Didn't catch that")
                    } else {
                        sendToBrain(spoken)
                    }
                }

                override fun onError(error: Int) {
                    val msg = when (error) {
                        SpeechRecognizer.ERROR_NO_MATCH,
                        SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> "Didn't catch that"
                        SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> "Microphone permission needed"
                        else -> "Couldn't listen right now"
                    }
                    showErrorAndDismiss(msg)
                }

                override fun onEvent(eventType: Int, params: Bundle?) = Unit
            })
        }

        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
            putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
        }
        speechRecognizer?.startListening(intent)
    }

    private fun sendToBrain(transcript: String) {
        phase = OverlayPhase.Thinking
        lineText = transcript
        rmsLevel = 0f

        activeJob?.cancel()
        activeJob = lifecycleScope.launch {
            val result = BrainClient.ask(transcript)
            result.fold(
                onSuccess = { reply -> handleReply(reply) },
                onFailure = { err -> showErrorAndDismiss(err.message ?: "Can't reach Brain") },
            )
        }
    }

    private fun handleReply(reply: BrainReply) {
        phase = OverlayPhase.Replying
        lineText = reply.subtitle.ifBlank { reply.speech ?: "Done" }

        val speech = reply.speech
        if (speech != null) {
            if (ttsReady) {
                speakNow(speech)
            } else {
                pendingSpeech = speech
                // Guard against a stalled TTS engine so the overlay never hangs.
                scheduleDismiss(4_000L)
            }
        } else {
            playConfirmationTick()
            scheduleDismiss(1_400L)
        }
    }

    private fun speakNow(text: String) {
        activeJob?.cancel()
        val id = UUID.randomUUID().toString()
        val res = tts?.speak(text, TextToSpeech.QUEUE_FLUSH, null, id)
        if (res != TextToSpeech.SUCCESS) {
            scheduleDismiss(1_800L)
        }
    }

    private fun playConfirmationTick() {
        // shortcut: uses ToneGenerator ack tick; swap for a custom subtle WAV cue if desired later.
        try {
            val tone = ToneGenerator(AudioManager.STREAM_NOTIFICATION, 35)
            tone.startTone(ToneGenerator.TONE_PROP_ACK, 70)
            lifecycleScope.launch {
                delay(150L)
                tone.release()
            }
        } catch (_: Exception) {
            // Audio focus or muted hardware can fail silently; subtitle still confirms action.
        }
    }

    private fun showErrorAndDismiss(message: String) {
        phase = OverlayPhase.Error
        lineText = message
        rmsLevel = 0f
        scheduleDismiss(1_600L)
    }

    private fun scheduleDismiss(delayMs: Long) {
        activeJob?.cancel()
        activeJob = lifecycleScope.launch {
            delay(delayMs)
            dismissCleanly()
        }
    }

    private fun dismissCleanly() {
        activeJob?.cancel()
        speechRecognizer?.cancel()
        tts?.stop()
        finish()
    }

    override fun onDestroy() {
        activeJob?.cancel()
        speechRecognizer?.destroy()
        speechRecognizer = null
        tts?.stop()
        tts?.shutdown()
        tts = null
        super.onDestroy()
    }
}

@Composable
private fun VoiceOverlaySheet(
    phase: OverlayPhase,
    text: String,
    rmsLevel: Float,
    onDismiss: () -> Unit,
) {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black.copy(alpha = 0.42f))
            .clickable(
                interactionSource = remember { MutableInteractionSource() },
                indication = null,
                onClick = onDismiss,
            ),
        contentAlignment = Alignment.BottomCenter,
    ) {
        Surface(
            modifier = Modifier
                .fillMaxWidth()
                .clickable(
                    interactionSource = remember { MutableInteractionSource() },
                    indication = null,
                    onClick = {},
                ),
            shape = RoundedCornerShape(topStart = 24.dp, topEnd = 24.dp),
            color = KovaSurface,
            border = BorderStroke(1.dp, KovaBorder),
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .navigationBarsPadding()
                    .padding(horizontal = 22.dp, vertical = 14.dp),
            ) {
                Box(
                    modifier = Modifier
                        .align(Alignment.CenterHorizontally)
                        .width(36.dp)
                        .height(4.dp)
                        .clip(CircleShape)
                        .background(KovaHandle),
                )

                Spacer(Modifier.height(14.dp))

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    KovaMark(modifier = Modifier.size(22.dp))
                    Spacer(Modifier.width(10.dp))
                    Text(
                        text = "Kova",
                        color = KovaTextPrimary,
                        fontSize = 15.sp,
                        fontWeight = FontWeight.SemiBold,
                    )
                    Spacer(Modifier.weight(1f))
                    CompactWaveform(phase = phase, rmsLevel = rmsLevel)
                }

                Spacer(Modifier.height(12.dp))

                Text(
                    text = text,
                    color = when (phase) {
                        OverlayPhase.Listening -> if (text == "Listening...") KovaTextMuted else KovaTextPrimary
                        OverlayPhase.Error -> KovaTextMuted
                        else -> KovaTextPrimary
                    },
                    fontSize = 16.sp,
                    lineHeight = 22.sp,
                    maxLines = 3,
                    overflow = TextOverflow.Ellipsis,
                )

                Spacer(Modifier.height(6.dp))
            }
        }
    }
}

@Composable
private fun CompactWaveform(phase: OverlayPhase, rmsLevel: Float) {
    val accent = MaterialTheme.colorScheme.primary
    val transition = rememberInfiniteTransition(label = "wave")
    val tick by transition.animateFloat(
        initialValue = 0f,
        targetValue = (2 * Math.PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 900, easing = LinearEasing),
            repeatMode = RepeatMode.Restart,
        ),
        label = "phase",
    )

    val weights = floatArrayOf(0.45f, 0.75f, 1.0f, 0.85f, 1.0f, 0.70f, 0.45f)
    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(3.dp),
        modifier = Modifier.height(22.dp),
    ) {
        weights.forEachIndexed { i, weight ->
            val wave = (sin(tick + i * 0.85f) + 1f) * 0.5f
            val fraction = when (phase) {
                OverlayPhase.Listening -> (0.25f + (rmsLevel * 0.65f + wave * 0.25f) * weight).coerceIn(0.22f, 1f)
                OverlayPhase.Thinking -> (0.25f + wave * 0.45f * weight).coerceIn(0.22f, 0.8f)
                OverlayPhase.Replying -> (0.28f + wave * 0.55f * weight).coerceIn(0.25f, 0.9f)
                OverlayPhase.Error -> 0.22f
            }
            Box(
                modifier = Modifier
                    .width(3.dp)
                    .height((22f * fraction).dp)
                    .clip(CircleShape)
                    .background(if (phase == OverlayPhase.Error) KovaHandle else accent),
            )
        }
    }
}
