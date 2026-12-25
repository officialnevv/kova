package com.kova.overlay

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.BitmapFactory
import android.graphics.Color as AndroidColor
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.MediaPlayer
import android.media.ToneGenerator
import android.os.Bundle
import android.os.SystemClock
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.speech.tts.Voice
import android.view.HapticFeedbackConstants
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.animation.AnimatedContent
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.animateContentSize
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.spring
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.scaleIn
import androidx.compose.animation.scaleOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.animation.togetherWith
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.TransformOrigin
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.util.Locale
import java.util.UUID
import kotlin.math.sin

private enum class OverlayPhase { Listening, Thinking, Speaking, FollowUp, Viewing, Error }

class AssistActivity : ComponentActivity(), TextToSpeech.OnInitListener {

    private var sheetVisible by mutableStateOf(false)
    private var phase by mutableStateOf(OverlayPhase.Listening)
    private var lineText by mutableStateOf("Listening...")
    private var rmsLevel by mutableFloatStateOf(0f)
    private var followUpSessionId by mutableIntStateOf(0)
    private var replyImage by mutableStateOf<ImageBitmap?>(null)
    private var isImageFullscreen by mutableStateOf(false)

    private var speechRecognizer: SpeechRecognizer? = null
    private var mediaPlayer: MediaPlayer? = null
    private var activeTtsFile: File? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var pendingFallbackSpeech: String? = null
    private var activeUtteranceId: String? = null

    private var activeJob: Job? = null
    private var followUpTimerJob: Job? = null
    private var imageJob: Job? = null
    private var followUpStartedAtMs = 0L
    private var followUpSpeechStarted = false
    private var hasPendingOrVisibleImage = false
    private var isDismissing = false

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
                LaunchedEffect(Unit) {
                    sheetVisible = true
                    performHaptic(HapticFeedbackConstants.CLOCK_TICK)
                }

                BackHandler(enabled = isImageFullscreen) {
                    closeFullscreenPreview()
                }

                VoiceOverlayScreen(
                    visible = sheetVisible,
                    phase = phase,
                    text = lineText,
                    rmsLevel = rmsLevel,
                    followUpSessionId = followUpSessionId,
                    showCountdown = phase == OverlayPhase.FollowUp && !hasPendingOrVisibleImage,
                    replyImage = replyImage,
                    isImageFullscreen = isImageFullscreen,
                    onTapPill = { handlePillTap() },
                    onTapImage = { openFullscreenPreview() },
                    onCloseFullscreen = { closeFullscreenPreview() },
                    onDismiss = { dismissCleanly() },
                )
            }
        }

        pollPendingNotificationsAsync()
        startListening()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        isDismissing = false
        sheetVisible = true
        isImageFullscreen = false
        performHaptic(HapticFeedbackConstants.CLOCK_TICK)
        pollPendingNotificationsAsync()
        startListening()
    }

    override fun onInit(status: Int) {
        if (status != TextToSpeech.SUCCESS) {
            pendingFallbackSpeech?.let {
                pendingFallbackSpeech = null
                onSpeechTurnFinished()
            }
            return
        }

        tts?.setAudioAttributes(assistantAudioAttributes())
        configureMaleFallbackVoice(tts)
        tts?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(utteranceId: String?) = Unit
            override fun onDone(utteranceId: String?) = runOnUiThread {
                if (utteranceId == activeUtteranceId) {
                    activeUtteranceId = null
                    onSpeechTurnFinished()
                }
            }

            @Deprecated("Deprecated in Java")
            override fun onError(utteranceId: String?) = runOnUiThread {
                if (utteranceId == activeUtteranceId) {
                    activeUtteranceId = null
                    onSpeechTurnFinished()
                }
            }
        })

        ttsReady = true
        pendingFallbackSpeech?.let { speech ->
            pendingFallbackSpeech = null
            speakWithAndroidTts(speech)
        }
    }

    private fun startListening() {
        stopPlaybackAndTimers()
        rmsLevel = 0f

        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            showErrorAndDismiss("Speech recognition unavailable")
            return
        }

        phase = OverlayPhase.Listening
        lineText = "Listening..."
        startRecognizerSession()
    }

    private fun startFollowUpWindow() {
        if (isDismissing) return
        if (isImageFullscreen) {
            phase = OverlayPhase.Viewing
            return
        }

        followUpTimerJob?.cancel()
        rmsLevel = 0f
        followUpSpeechStarted = false
        followUpStartedAtMs = SystemClock.elapsedRealtime()
        followUpSessionId += 1
        phase = OverlayPhase.FollowUp

        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            if (hasPendingOrVisibleImage) {
                phase = OverlayPhase.Viewing
            } else {
                scheduleDismiss(1_500L)
            }
            return
        }

        startRecognizerSession()

        if (!hasPendingOrVisibleImage) {
            followUpTimerJob = lifecycleScope.launch {
                delay(FOLLOW_UP_WINDOW_MS)
                if (phase == OverlayPhase.FollowUp &&
                    !followUpSpeechStarted &&
                    !hasPendingOrVisibleImage &&
                    !isImageFullscreen
                ) {
                    dismissCleanly()
                }
            }
        }
    }

    private fun startRecognizerSession() {
        speechRecognizer?.destroy()
        speechRecognizer = SpeechRecognizer.createSpeechRecognizer(this).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onReadyForSpeech(params: Bundle?) = Unit

                override fun onBeginningOfSpeech() {
                    if (phase == OverlayPhase.FollowUp) {
                        followUpSpeechStarted = true
                        followUpTimerJob?.cancel()
                        phase = OverlayPhase.Listening
                        lineText = "Listening..."
                    }
                    performHaptic(HapticFeedbackConstants.CLOCK_TICK)
                }

                override fun onBufferReceived(buffer: ByteArray?) = Unit

                override fun onEndOfSpeech() {
                    rmsLevel = 0f
                }

                override fun onRmsChanged(rmsdB: Float) {
                    rmsLevel = ((rmsdB + 2f) / 11f).coerceIn(0f, 1f)
                }

                override fun onPartialResults(partialResults: Bundle?) {
                    val partial = partialResults
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                    if (!partial.isNullOrEmpty()) {
                        if (phase == OverlayPhase.FollowUp) {
                            followUpSpeechStarted = true
                            followUpTimerJob?.cancel()
                            phase = OverlayPhase.Listening
                        }
                        lineText = partial
                    }
                }

                override fun onResults(results: Bundle?) {
                    followUpTimerJob?.cancel()
                    rmsLevel = 0f
                    val spoken = results
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()

                    if (spoken.isNullOrEmpty()) {
                        when {
                            hasPendingOrVisibleImage || isImageFullscreen -> phase = OverlayPhase.Viewing
                            phase == OverlayPhase.FollowUp -> dismissCleanly()
                            else -> showErrorAndDismiss("Didn't catch that")
                        }
                        return
                    }

                    if (isDismissPhrase(spoken)) {
                        dismissCleanly()
                        return
                    }

                    sendToBrain(spoken)
                }

                override fun onError(error: Int) {
                    if (isDismissing) return
                    rmsLevel = 0f

                    if (phase == OverlayPhase.FollowUp) {
                        if (hasPendingOrVisibleImage || isImageFullscreen) {
                            phase = OverlayPhase.Viewing
                            return
                        }
                        val elapsed = SystemClock.elapsedRealtime() - followUpStartedAtMs
                        val remaining = FOLLOW_UP_WINDOW_MS - elapsed
                        if ((error == SpeechRecognizer.ERROR_NO_MATCH || error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT) &&
                            remaining > 1_500L &&
                            !followUpSpeechStarted
                        ) {
                            // Keep the 6-second follow-up window alive if the recognizer timed out early.
                            startRecognizerSession()
                            return
                        }
                        dismissCleanly()
                        return
                    }

                    if (hasPendingOrVisibleImage &&
                        (error == SpeechRecognizer.ERROR_NO_MATCH || error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT)
                    ) {
                        phase = OverlayPhase.Viewing
                        return
                    }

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
        stopPlaybackAndTimers()
        phase = OverlayPhase.Thinking
        lineText = transcript
        rmsLevel = 0f

        activeJob = lifecycleScope.launch {
            val result = BrainClient.ask(transcript)
            if (!isActive || isDismissing) return@launch
            result.fold(
                onSuccess = { reply -> handleReply(reply) },
                onFailure = { err -> showErrorAndDismiss(err.message ?: "Can't reach Brain") },
            )
        }
    }

    private fun handleReply(reply: BrainReply) {
        lineText = reply.subtitle.ifBlank { reply.speech ?: "Done" }
        performHaptic(HapticFeedbackConstants.CONFIRM)
        pollPendingNotificationsAsync()

        imageJob?.cancel()
        val imageUrl = reply.imageUrl
        if (imageUrl != null) {
            hasPendingOrVisibleImage = true
            imageJob = lifecycleScope.launch {
                val bitmap = loadOverlayImage(imageUrl)
                if (!isActive || isDismissing) return@launch
                replyImage = bitmap
                hasPendingOrVisibleImage = bitmap != null
                if (bitmap == null && phase == OverlayPhase.Viewing) {
                    startFollowUpWindow()
                }
            }
        } else {
            hasPendingOrVisibleImage = false
            replyImage = null
            isImageFullscreen = false
        }

        val speech = reply.speech?.takeIf { KovaPrefs.isNaturalVoiceEnabled(this) }
        if (speech != null) {
            phase = OverlayPhase.Speaking
            activeJob?.cancel()
            activeJob = lifecycleScope.launch {
                val mp3Bytes = BrainClient.synthesizeSpeech(speech)
                if (!isActive || isDismissing) return@launch
                if (mp3Bytes != null) {
                    playNeuralAudio(mp3Bytes, fallbackSpeech = speech)
                } else {
                    speakWithAndroidTts(speech)
                }
            }
        } else {
            playConfirmationTick()
            if (hasPendingOrVisibleImage) {
                phase = OverlayPhase.Viewing
            } else {
                phase = OverlayPhase.Speaking
                activeJob?.cancel()
                activeJob = lifecycleScope.launch {
                    delay(550L)
                    if (isActive && !isDismissing) {
                        onSpeechTurnFinished()
                    }
                }
            }
        }
    }

    private suspend fun playNeuralAudio(mp3Bytes: ByteArray, fallbackSpeech: String) {
        val tempFile = withContext(Dispatchers.IO) {
            try {
                File.createTempFile("kova_tts_", ".mp3", cacheDir).apply {
                    writeBytes(mp3Bytes)
                }
            } catch (_: Exception) {
                null
            }
        }

        if (tempFile == null) {
            speakWithAndroidTts(fallbackSpeech)
            return
        }

        if (isDismissing || phase != OverlayPhase.Speaking) {
            tempFile.delete()
            return
        }

        releaseMediaPlayer()
        activeTtsFile = tempFile

        try {
            val player = MediaPlayer().apply {
                setAudioAttributes(assistantAudioAttributes())
                setDataSource(tempFile.absolutePath)
                setOnCompletionListener {
                    releaseMediaPlayer()
                    onSpeechTurnFinished()
                }
                setOnErrorListener { _, _, _ ->
                    releaseMediaPlayer()
                    speakWithAndroidTts(fallbackSpeech)
                    true
                }
                prepare()
                start()
            }
            mediaPlayer = player
        } catch (_: Exception) {
            releaseMediaPlayer()
            speakWithAndroidTts(fallbackSpeech)
        }
    }

    private fun speakWithAndroidTts(text: String) {
        if (isDismissing) return
        if (!ttsReady) {
            pendingFallbackSpeech = text
            // Guard against a stalled TTS engine so the overlay never hangs.
            activeJob?.cancel()
            activeJob = lifecycleScope.launch {
                delay(4_000L)
                if (pendingFallbackSpeech != null && !isDismissing) {
                    pendingFallbackSpeech = null
                    onSpeechTurnFinished()
                }
            }
            return
        }

        val id = UUID.randomUUID().toString()
        activeUtteranceId = id
        val res = tts?.speak(text, TextToSpeech.QUEUE_FLUSH, null, id)
        if (res != TextToSpeech.SUCCESS) {
            activeUtteranceId = null
            onSpeechTurnFinished()
        }
    }

    private fun onSpeechTurnFinished() {
        if (isDismissing) return
        if (isImageFullscreen) {
            phase = OverlayPhase.Viewing
            return
        }
        if (KovaPrefs.isFollowUpEnabled(this)) {
            startFollowUpWindow()
        } else if (hasPendingOrVisibleImage) {
            phase = OverlayPhase.Viewing
        } else {
            scheduleDismiss(1_200L)
        }
    }

    private fun handlePillTap() {
        when (phase) {
            OverlayPhase.Speaking, OverlayPhase.Viewing -> {
                // Instant barge-in while Kova is speaking or follow-up trigger while viewing a screenshot.
                performHaptic(HapticFeedbackConstants.CLOCK_TICK)
                startListening()
            }
            else -> Unit
        }
    }

    private fun openFullscreenPreview() {
        if (replyImage == null) return
        performHaptic(HapticFeedbackConstants.CLOCK_TICK)
        followUpTimerJob?.cancel()
        if (phase == OverlayPhase.FollowUp || phase == OverlayPhase.Listening) {
            speechRecognizer?.cancel()
            rmsLevel = 0f
            phase = OverlayPhase.Viewing
        }
        isImageFullscreen = true
    }

    private fun closeFullscreenPreview() {
        isImageFullscreen = false
        if (phase != OverlayPhase.Speaking && phase != OverlayPhase.Thinking) {
            phase = OverlayPhase.Viewing
        }
    }

    private suspend fun loadOverlayImage(imageUrl: String): ImageBitmap? {
        val bytes = BrainClient.fetchImage(imageUrl) ?: return null
        return withContext(Dispatchers.Default) {
            try {
                BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
            } catch (_: Throwable) {
                null
            }
        }
    }

    private fun pollPendingNotificationsAsync() {
        lifecycleScope.launch {
            NotificationHelper.pollAndNotify(applicationContext)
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
        stopPlaybackAndTimers()
        phase = OverlayPhase.Error
        lineText = message
        rmsLevel = 0f
        performHaptic(HapticFeedbackConstants.REJECT)
        scheduleDismiss(1_600L)
    }

    private fun scheduleDismiss(delayMs: Long) {
        activeJob?.cancel()
        activeJob = lifecycleScope.launch {
            delay(delayMs)
            dismissCleanly()
        }
    }

    private fun stopPlaybackAndTimers() {
        activeJob?.cancel()
        followUpTimerJob?.cancel()
        speechRecognizer?.cancel()
        releaseMediaPlayer()
        activeUtteranceId = null
        pendingFallbackSpeech = null
        tts?.stop()
    }

    private fun releaseMediaPlayer() {
        try {
            mediaPlayer?.setOnCompletionListener(null)
            mediaPlayer?.setOnErrorListener(null)
            if (mediaPlayer?.isPlaying == true) {
                mediaPlayer?.stop()
            }
            mediaPlayer?.release()
        } catch (_: Exception) {
            // Ignore teardown errors from already-released MediaPlayer instances.
        }
        mediaPlayer = null
        activeTtsFile?.delete()
        activeTtsFile = null
    }

    private fun performHaptic(constant: Int) {
        window?.decorView?.performHapticFeedback(constant)
    }

    private fun dismissCleanly() {
        if (isDismissing) return
        isDismissing = true
        stopPlaybackAndTimers()
        imageJob?.cancel()
        isImageFullscreen = false
        sheetVisible = false
        lifecycleScope.launch {
            delay(200L)
            finish()
        }
    }

    override fun onDestroy() {
        stopPlaybackAndTimers()
        imageJob?.cancel()
        speechRecognizer?.destroy()
        speechRecognizer = null
        tts?.shutdown()
        tts = null
        super.onDestroy()
    }

    companion object {
        private const val FOLLOW_UP_WINDOW_MS = 6_000L
        private val DISMISS_PHRASES = setOf(
            "stop",
            "cancel",
            "never mind",
            "nevermind",
            "that's all",
            "thats all",
            "done",
        )
        private val MALE_VOICE_PATTERN = Regex(
            "(?<![a-z])(male|tpd|iom|iob|iol|rjs|gbb|gbd|aub|aud|guy|andrew|brian|daniel|ryan|david|mark)(?![a-z])",
        )

        internal fun isDismissPhrase(transcript: String): Boolean {
            val normalized = transcript
                .lowercase(Locale.US)
                .trim()
                .trimEnd('.', ',', '!', '?')
                .replace(Regex("\\s+"), " ")
            return normalized in DISMISS_PHRASES
        }

        private fun assistantAudioAttributes(): AudioAttributes =
            AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_ASSISTANT)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()

        private fun configureMaleFallbackVoice(tts: TextToSpeech?) {
            if (tts == null) return
            val englishVoices = try {
                tts.voices
                    ?.filter { it.locale?.language.equals("en", ignoreCase = true) }
                    .orEmpty()
            } catch (_: Exception) {
                emptyList()
            }

            val bestMale = englishVoices
                .filter { v ->
                    val name = v.name.lowercase(Locale.US)
                    !name.contains("female") && MALE_VOICE_PATTERN.containsMatchIn(name)
                }
                .maxByOrNull { v ->
                    var score = 0
                    if (!v.isNetworkConnectionRequired) score += 20
                    if (v.locale.country.equals("US", ignoreCase = true)) score += 10
                    if (v.quality >= Voice.QUALITY_HIGH) score += 8
                    else if (v.quality >= Voice.QUALITY_NORMAL) score += 4
                    score
                }

            if (bestMale != null) {
                tts.voice = bestMale
                tts.setPitch(1.0f)
                tts.setSpeechRate(1.02f)
            } else {
                tts.language = Locale.US
                tts.setPitch(0.92f)
                tts.setSpeechRate(1.02f)
            }
        }
    }
}

@Composable
private fun VoiceOverlayScreen(
    visible: Boolean,
    phase: OverlayPhase,
    text: String,
    rmsLevel: Float,
    followUpSessionId: Int,
    showCountdown: Boolean,
    replyImage: ImageBitmap?,
    isImageFullscreen: Boolean,
    onTapPill: () -> Unit,
    onTapImage: () -> Unit,
    onCloseFullscreen: () -> Unit,
    onDismiss: () -> Unit,
) {
    val scrimAlpha by animateFloatAsState(
        targetValue = if (visible) 0.46f else 0f,
        animationSpec = tween(durationMillis = 200),
        label = "scrim_alpha",
    )

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black.copy(alpha = scrimAlpha))
            .clickable(
                interactionSource = remember { MutableInteractionSource() },
                indication = null,
                onClick = onDismiss,
            ),
        contentAlignment = Alignment.BottomCenter,
    ) {
        AnimatedVisibility(
            visible = visible,
            enter = slideInVertically(
                initialOffsetY = { it / 2 },
                animationSpec = spring(dampingRatio = 0.82f, stiffness = 420f),
            ) + fadeIn(tween(180)) + scaleIn(
                initialScale = 0.96f,
                transformOrigin = TransformOrigin(0.5f, 1f),
                animationSpec = spring(dampingRatio = 0.82f, stiffness = 420f),
            ),
            exit = slideOutVertically(
                targetOffsetY = { it / 2 },
                animationSpec = tween(180),
            ) + fadeOut(tween(150)) + scaleOut(
                targetScale = 0.97f,
                transformOrigin = TransformOrigin(0.5f, 1f),
                animationSpec = tween(150),
            ),
        ) {
            Surface(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable(
                        interactionSource = remember { MutableInteractionSource() },
                        indication = null,
                        onClick = onTapPill,
                    ),
                shape = RoundedCornerShape(topStart = 24.dp, topEnd = 24.dp),
                color = KovaSurface,
                border = BorderStroke(1.dp, KovaBorder),
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .navigationBarsPadding()
                        .animateContentSize(
                            animationSpec = spring(dampingRatio = 0.84f, stiffness = 420f),
                        ),
                ) {
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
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
                            KovaMarkAnimated(
                                isThinking = phase == OverlayPhase.Thinking,
                                modifier = Modifier.size(28.dp),
                            )
                            Spacer(Modifier.width(8.dp))
                            Text(
                                text = "Kova",
                                color = KovaTextPrimary,
                                fontSize = 15.sp,
                                fontWeight = FontWeight.SemiBold,
                            )
                            AnimatedVisibility(
                                visible = phase == OverlayPhase.FollowUp || phase == OverlayPhase.Viewing,
                                enter = fadeIn(tween(160)),
                                exit = fadeOut(tween(120)),
                            ) {
                                Text(
                                    text = if (phase == OverlayPhase.FollowUp) " · Listening..." else " · Tap to speak",
                                    color = KovaTextMuted,
                                    fontSize = 13.sp,
                                )
                            }
                            Spacer(Modifier.weight(1f))
                            PhaseIndicator(phase = phase, rmsLevel = rmsLevel)
                        }

                        Spacer(Modifier.height(12.dp))

                        AnimatedContent(
                            targetState = Pair(phase == OverlayPhase.Listening, if (phase == OverlayPhase.Listening) "" else text),
                            transitionSpec = {
                                (fadeIn(tween(160)) + slideInVertically(tween(160)) { it / 4 }) togetherWith
                                    fadeOut(tween(110))
                            },
                            label = "reply_text",
                        ) { (isLiveListening, settledText) ->
                            val display = if (isLiveListening) text else settledText
                            Text(
                                text = display,
                                color = when (phase) {
                                    OverlayPhase.Listening -> if (display == "Listening...") KovaTextMuted else KovaTextPrimary
                                    OverlayPhase.Error -> KovaTextMuted
                                    else -> KovaTextPrimary
                                },
                                fontSize = 16.sp,
                                lineHeight = 22.sp,
                                maxLines = 4,
                                overflow = TextOverflow.Ellipsis,
                            )
                        }

                        AnimatedVisibility(
                            visible = replyImage != null,
                            enter = fadeIn(tween(200)) + expandVertically(
                                animationSpec = spring(dampingRatio = 0.85f, stiffness = 400f),
                            ),
                            exit = fadeOut(tween(140)) + shrinkVertically(),
                        ) {
                            replyImage?.let { img ->
                                Column {
                                    Spacer(Modifier.height(12.dp))
                                    Box(
                                        modifier = Modifier
                                            .fillMaxWidth()
                                            .heightIn(max = 200.dp)
                                            .clip(RoundedCornerShape(12.dp))
                                            .background(KovaBg)
                                            .border(1.dp, KovaBorder, RoundedCornerShape(12.dp))
                                            .clickable(onClick = onTapImage),
                                        contentAlignment = Alignment.Center,
                                    ) {
                                        Image(
                                            bitmap = img,
                                            contentDescription = "Screenshot from Kova",
                                            contentScale = ContentScale.Fit,
                                            modifier = Modifier
                                                .fillMaxWidth()
                                                .heightIn(max = 200.dp),
                                        )
                                    }
                                }
                            }
                        }

                        Spacer(Modifier.height(6.dp))
                    }

                    AnimatedVisibility(
                        visible = showCountdown,
                        enter = fadeIn(tween(150)),
                        exit = fadeOut(tween(120)),
                    ) {
                        FollowUpCountdownBar(sessionId = followUpSessionId)
                    }
                }
            }
        }

        AnimatedVisibility(
            visible = isImageFullscreen && replyImage != null,
            enter = fadeIn(tween(180)) + scaleIn(initialScale = 0.95f, animationSpec = tween(180)),
            exit = fadeOut(tween(150)) + scaleOut(targetScale = 0.96f, animationSpec = tween(150)),
        ) {
            replyImage?.let { img ->
                FullscreenImagePreview(
                    image = img,
                    onClose = onCloseFullscreen,
                )
            }
        }
    }
}

@Composable
private fun PhaseIndicator(phase: OverlayPhase, rmsLevel: Float) {
    AnimatedContent(
        targetState = phase,
        transitionSpec = { fadeIn(tween(150)) togetherWith fadeOut(tween(120)) },
        label = "phase_indicator",
    ) { target ->
        when (target) {
            OverlayPhase.Listening, OverlayPhase.FollowUp -> ListeningWaveform(
                rmsLevel = rmsLevel,
                quietIdle = target == OverlayPhase.FollowUp,
            )
            OverlayPhase.Thinking -> ThinkingDots()
            OverlayPhase.Speaking -> SpeakingCadenceBars()
            OverlayPhase.Viewing -> StaticDot(color = MaterialTheme.colorScheme.primary.copy(alpha = 0.65f))
            OverlayPhase.Error -> StaticDot(color = KovaHandle)
        }
    }
}

@Composable
private fun ListeningWaveform(rmsLevel: Float, quietIdle: Boolean) {
    val accent = MaterialTheme.colorScheme.primary
    val smoothRms by animateFloatAsState(
        targetValue = rmsLevel,
        animationSpec = spring(dampingRatio = 0.65f, stiffness = 520f),
        label = "rms_smooth",
    )
    val transition = rememberInfiniteTransition(label = "listen_wave")
    val tick by transition.animateFloat(
        initialValue = 0f,
        targetValue = (2 * Math.PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 1_050, easing = LinearEasing),
            repeatMode = RepeatMode.Restart,
        ),
        label = "listen_tick",
    )

    val weights = floatArrayOf(0.42f, 0.72f, 0.96f, 1.0f, 0.92f, 0.68f, 0.42f)
    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(3.dp),
        modifier = Modifier.height(24.dp),
    ) {
        weights.forEachIndexed { i, weight ->
            val shimmer = (sin(tick + i * 0.9f) + 1f) * 0.5f
            val base = if (quietIdle) 0.16f else 0.20f
            val idleAmp = if (quietIdle) 0.14f else 0.18f
            val reactive = smoothRms * (0.72f + shimmer * 0.28f)
            val fraction = (base + (reactive + shimmer * idleAmp) * weight).coerceIn(0.18f, 1f)
            Box(
                modifier = Modifier
                    .width(3.dp)
                    .height((24f * fraction).dp)
                    .clip(CircleShape)
                    .background(accent),
            )
        }
    }
}

@Composable
private fun ThinkingDots() {
    val accent = MaterialTheme.colorScheme.primary
    val transition = rememberInfiniteTransition(label = "thinking_dots")
    val phase by transition.animateFloat(
        initialValue = 0f,
        targetValue = (2 * Math.PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 1_000, easing = LinearEasing),
            repeatMode = RepeatMode.Restart,
        ),
        label = "dots_phase",
    )

    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(5.dp),
        modifier = Modifier.height(24.dp),
    ) {
        repeat(3) { index ->
            val wave = (sin(phase - index * 0.95f) + 1f) * 0.5f
            val size = (5.5f + wave * 3.5f).dp
            Box(
                modifier = Modifier
                    .size(size)
                    .clip(CircleShape)
                    .background(accent.copy(alpha = 0.35f + wave * 0.65f)),
            )
        }
    }
}

@Composable
private fun SpeakingCadenceBars() {
    val accent = MaterialTheme.colorScheme.primary
    val transition = rememberInfiniteTransition(label = "speaking_eq")
    val t1 by transition.animateFloat(
        initialValue = 0f,
        targetValue = (2 * Math.PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 760, easing = LinearEasing),
            repeatMode = RepeatMode.Restart,
        ),
        label = "eq_primary",
    )
    val t2 by transition.animateFloat(
        initialValue = 0f,
        targetValue = (2 * Math.PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 530, easing = FastOutSlowInEasing),
            repeatMode = RepeatMode.Reverse,
        ),
        label = "eq_secondary",
    )

    val weights = floatArrayOf(0.55f, 0.85f, 1.0f, 0.78f, 0.95f, 0.62f)
    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(3.dp),
        modifier = Modifier.height(24.dp),
    ) {
        weights.forEachIndexed { i, weight ->
            val w1 = (sin(t1 + i * 1.15f) + 1f) * 0.5f
            val w2 = (sin(t2 + i * 1.85f) + 1f) * 0.5f
            val fraction = (0.24f + ((w1 * 0.6f + w2 * 0.4f) * 0.76f * weight)).coerceIn(0.22f, 1f)
            Box(
                modifier = Modifier
                    .width(3.dp)
                    .height((24f * fraction).dp)
                    .clip(CircleShape)
                    .background(accent),
            )
        }
    }
}

@Composable
private fun StaticDot(color: Color) {
    Box(
        modifier = Modifier.height(24.dp),
        contentAlignment = Alignment.Center,
    ) {
        Box(
            modifier = Modifier
                .size(8.dp)
                .clip(CircleShape)
                .background(color),
        )
    }
}

@Composable
private fun FollowUpCountdownBar(sessionId: Int) {
    val accent = MaterialTheme.colorScheme.primary
    val progress = remember(sessionId) { Animatable(1f) }
    LaunchedEffect(sessionId) {
        progress.snapTo(1f)
        progress.animateTo(
            targetValue = 0f,
            animationSpec = tween(durationMillis = 6_000, easing = LinearEasing),
        )
    }

    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(2.dp)
            .background(KovaBorder),
    ) {
        Box(
            modifier = Modifier
                .fillMaxWidth(progress.value.coerceIn(0f, 1f))
                .height(2.dp)
                .background(accent),
        )
    }
}

@Composable
private fun FullscreenImagePreview(
    image: ImageBitmap,
    onClose: () -> Unit,
) {
    var scale by remember { mutableFloatStateOf(1f) }
    var offset by remember { mutableStateOf(Offset.Zero) }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(KovaBg)
            .pointerInput(Unit) {
                detectTapGestures(
                    onTap = {
                        if (scale <= 1.05f) {
                            onClose()
                        } else {
                            scale = 1f
                            offset = Offset.Zero
                        }
                    },
                    onDoubleTap = {
                        if (scale > 1.1f) {
                            scale = 1f
                            offset = Offset.Zero
                        } else {
                            scale = 2.5f
                        }
                    },
                )
            }
            .pointerInput(Unit) {
                detectTransformGestures { _, pan, zoom, _ ->
                    val nextScale = (scale * zoom).coerceIn(1f, 5f)
                    scale = nextScale
                    if (nextScale <= 1.02f) {
                        offset = Offset.Zero
                    } else {
                        val maxX = (size.width * (nextScale - 1f)) / 2f
                        val maxY = (size.height * (nextScale - 1f)) / 2f
                        offset = Offset(
                            x = (offset.x + pan.x).coerceIn(-maxX, maxX),
                            y = (offset.y + pan.y).coerceIn(-maxY, maxY),
                        )
                    }
                }
            },
        contentAlignment = Alignment.Center,
    ) {
        Image(
            bitmap = image,
            contentDescription = "Fullscreen screenshot",
            contentScale = ContentScale.Fit,
            modifier = Modifier
                .fillMaxSize()
                .graphicsLayer(
                    scaleX = scale,
                    scaleY = scale,
                    translationX = offset.x,
                    translationY = offset.y,
                ),
        )

        Surface(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .statusBarsPadding()
                .padding(16.dp)
                .clip(CircleShape)
                .clickable(onClick = onClose),
            shape = CircleShape,
            color = KovaSurface,
            border = BorderStroke(1.dp, KovaBorder),
        ) {
            Text(
                text = "✕",
                color = KovaTextPrimary,
                fontSize = 15.sp,
                fontWeight = FontWeight.SemiBold,
                modifier = Modifier.padding(horizontal = 14.dp, vertical = 8.dp),
            )
        }
    }
}
