package com.jet.assistant.orb

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import kotlin.math.cos
import kotlin.math.sin

/** Orb states shared by the activity UI and the floating overlay. */
enum class OrbState { IDLE, LISTENING, THINKING, SPEAKING, MUTED }

/**
 * Quantum-core orb, Android edition: amber/gold particles on near-black,
 * matching the laptop Canvas orb (no cyan, light enough for a phone GPU).
 * Particle positions are a fixed Fibonacci sphere projected to 2D and
 * rotated by time; [amplitude] (0..1, from mic/TTS level) pulses the radius.
 */
@Composable
fun OrbView(state: OrbState, amplitude: Float = 0f, modifier: Modifier = Modifier) {
    val transition = rememberInfiniteTransition(label = "orb")
    val rotation by transition.animateFloat(
        initialValue = 0f,
        targetValue = (2 * Math.PI).toFloat(),
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = if (state == OrbState.THINKING) 6_000 else 24_000, easing = LinearEasing),
            repeatMode = RepeatMode.Restart,
        ),
        label = "rotation",
    )
    val baseColor = when (state) {
        OrbState.MUTED -> Color(0xFF6B6B6B)
        OrbState.LISTENING -> Color(0xFFFFB347)
        OrbState.SPEAKING -> Color(0xFFFF8C42)
        else -> Color(0xFFF5A623)
    }
    Canvas(modifier = modifier) {
        val center = Offset(size.width / 2f, size.height / 2f)
        val radius = size.minDimension / 2f * (0.78f + 0.18f * amplitude.coerceIn(0f, 1f))
        drawCircle(color = baseColor.copy(alpha = 0.10f), radius = radius * 1.12f, center = center)
        val count = 420 // phone budget; laptop medium is 1,700
        val golden = Math.PI * (3.0 - kotlin.math.sqrt(5.0))
        for (i in 0 until count) {
            val y = 1.0 - (i.toDouble() / (count - 1)) * 2.0
            val ring = kotlin.math.sqrt(1.0 - y * y)
            val theta = golden * i + rotation
            val x = cos(theta) * ring
            val z = sin(theta) * ring
            val depth = ((z + 1.0) / 2.0).toFloat() // 0 back, 1 front
            drawCircle(
                color = baseColor.copy(alpha = 0.15f + 0.85f * depth),
                radius = 1.2f + 2.2f * depth,
                center = Offset(
                    center.x + (x * radius).toFloat(),
                    center.y + (y * radius).toFloat(),
                ),
            )
        }
    }
}
