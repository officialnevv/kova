package com.kova.overlay

import android.os.Build
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.dynamicDarkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

val KovaBg = Color(0xFF141414)
val KovaSurface = Color(0xFF1C1C1C)
val KovaBorder = Color(0xFF2C2C2C)
val KovaHandle = Color(0xFF5E6066)
val KovaTextPrimary = Color(0xFFF1F3F4)
val KovaTextMuted = Color(0xFF9AA0A6)
private val KovaFallbackAccent = Color(0xFFA8C7FA)

@Composable
fun KovaTheme(content: @Composable () -> Unit) {
    val context = LocalContext.current
    // Keep neutral dark charcoal surfaces while pulling the live Material You accent from Android.
    val accentScheme = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        dynamicDarkColorScheme(context)
    } else {
        darkColorScheme(primary = KovaFallbackAccent, onPrimary = Color(0xFF0D1117))
    }

    val colorScheme = darkColorScheme(
        primary = accentScheme.primary,
        onPrimary = accentScheme.onPrimary,
        primaryContainer = accentScheme.primaryContainer,
        onPrimaryContainer = accentScheme.onPrimaryContainer,
        background = KovaBg,
        onBackground = KovaTextPrimary,
        surface = KovaSurface,
        onSurface = KovaTextPrimary,
        surfaceVariant = KovaSurface,
        onSurfaceVariant = KovaTextMuted,
        outline = KovaBorder,
    )

    MaterialTheme(colorScheme = colorScheme, content = content)
}

@Composable
fun KovaMark(
    modifier: Modifier = Modifier.size(24.dp),
    color: Color = MaterialTheme.colorScheme.primary,
) {
    Canvas(modifier = modifier) {
        val stroke = size.minDimension * 0.27f
        val top = size.height * 0.22f
        val bottom = size.height * 0.78f
        val midY = size.height * 0.50f
        val stemX = size.width * 0.30f
        val joinX = size.width * 0.42f
        val rightX = size.width * 0.72f

        drawLine(color, Offset(stemX, top), Offset(stemX, bottom), strokeWidth = stroke, cap = StrokeCap.Round)
        drawLine(color, Offset(joinX, midY), Offset(rightX, top), strokeWidth = stroke, cap = StrokeCap.Round)
        drawLine(color, Offset(joinX, midY), Offset(rightX, bottom), strokeWidth = stroke, cap = StrokeCap.Round)
    }
}

@Composable
fun KovaMarkAnimated(
    isThinking: Boolean,
    modifier: Modifier = Modifier.size(28.dp),
) {
    val accent = MaterialTheme.colorScheme.primary
    Box(modifier = modifier, contentAlignment = Alignment.Center) {
        if (isThinking) {
            val transition = rememberInfiniteTransition(label = "kova_ring")
            val progress by transition.animateFloat(
                initialValue = 0f,
                targetValue = 1f,
                animationSpec = infiniteRepeatable(
                    animation = tween(durationMillis = 1_300, easing = FastOutSlowInEasing),
                    repeatMode = RepeatMode.Restart,
                ),
                label = "ring_progress",
            )
            val breath by transition.animateFloat(
                initialValue = 0.22f,
                targetValue = 0.50f,
                animationSpec = infiniteRepeatable(
                    animation = tween(durationMillis = 650, easing = FastOutSlowInEasing),
                    repeatMode = RepeatMode.Reverse,
                ),
                label = "ring_breath",
            )
            Canvas(modifier = Modifier.matchParentSize()) {
                val baseRadius = size.minDimension * 0.34f
                val maxRadius = size.minDimension * 0.50f
                val expandingRadius = baseRadius + (maxRadius - baseRadius) * progress
                drawCircle(
                    color = accent.copy(alpha = (1f - progress) * 0.55f),
                    radius = expandingRadius,
                    style = Stroke(width = 1.5.dp.toPx()),
                )
                drawCircle(
                    color = accent.copy(alpha = breath * 0.35f),
                    radius = baseRadius * 1.08f,
                )
            }
        }
        KovaMark(modifier = Modifier.size(20.dp), color = accent)
    }
}

@Composable
fun KovaBadge(size: Dp = 56.dp) {
    Surface(
        modifier = Modifier.size(size),
        shape = RoundedCornerShape(16.dp),
        color = KovaSurface,
        border = BorderStroke(1.dp, KovaBorder),
    ) {
        Box(contentAlignment = Alignment.Center) {
            KovaMark(modifier = Modifier.size(size * 0.54f))
        }
    }
}
