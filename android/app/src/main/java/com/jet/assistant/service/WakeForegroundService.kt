package com.jet.assistant.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Build
import android.os.IBinder
import kotlin.concurrent.thread
import kotlin.math.sqrt

/**
 * Always-listening wake word as a microphone foreground service (Android
 * requires the persistent notification; that transparency is a feature).
 *
 * Privacy contract, same as the laptop: audio is processed on-device only,
 * never stored, never uploaded. Only a wake detection + the following
 * command (after wake) may leave the mic pipeline.
 *
 * Skeleton status: AudioRecord loop + energy VAD are real; the acoustic
 * wake model is a TODO (openWakeWord Android / Vosk Android behind the same
 * WakeEngine idea as core/wake.py). Until then [onWakeCandidate] only logs
 * speech energy so the pipeline can be tested end to end.
 */
class WakeForegroundService : Service() {
    @Volatile private var running = false
    private var recorder: AudioRecord? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForeground(NOTIFICATION_ID, buildNotification(), foregroundType())
        if (!running) {
            running = true
            thread(name = "jet-wake", isDaemon = true) { listenLoop() }
        }
        return START_STICKY
    }

    private fun foregroundType(): Int =
        if (Build.VERSION.SDK_INT >= 30) ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE else 0

    private fun buildNotification(): Notification {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "JET wake listening", NotificationManager.IMPORTANCE_LOW),
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("JET is listening for \"Hey Jet\"")
            .setContentText("On-device only. Tap to open JET.")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .build()
    }

    private fun listenLoop() {
        val sampleRate = 16_000
        val minBuffer = AudioRecord.getMinBufferSize(
            sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
        )
        if (minBuffer <= 0) return
        val record = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                sampleRate, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, maxOf(minBuffer, sampleRate),
            )
        } catch (e: SecurityException) {
            return // RECORD_AUDIO not granted; MainActivity requests it
        }
        recorder = record
        val frame = ShortArray(sampleRate / 10) // 100 ms frames
        try {
            record.startRecording()
            while (running) {
                val read = record.read(frame, 0, frame.size)
                if (read <= 0) continue
                val rms = sqrt(frame.take(read).sumOf { (it * it).toDouble() } / read)
                if (rms > SPEECH_RMS_FLOOR) onWakeCandidate(frame.copyOf(read), rms)
                // TODO(Brick 6): feed frames to openWakeWord/Vosk wake model;
                // on "Hey Jet" -> chime, capture command, BrainRouter.ask(),
                // speak reply (TextToSpeech), support barge-in like laptop.
            }
        } finally {
            try { record.stop() } catch (_: IllegalStateException) { }
            record.release()
            recorder = null
        }
    }

    /** Placeholder hook: real wake-model detection lands here. */
    private fun onWakeCandidate(frame: ShortArray, rms: Double) {
        // Intentionally no storage / no network. Frame is dropped after return.
    }

    override fun onDestroy() {
        running = false
        super.onDestroy()
    }

    companion object {
        private const val CHANNEL_ID = "jet_wake"
        private const val NOTIFICATION_ID = 6001
        private const val SPEECH_RMS_FLOOR = 600.0
    }
}
