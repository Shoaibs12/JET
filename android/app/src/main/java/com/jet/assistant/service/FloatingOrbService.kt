package com.jet.assistant.service

import android.app.Service
import android.content.Intent
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.PixelFormat
import android.os.IBinder
import android.provider.Settings
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import kotlin.math.abs

/**
 * Floating mini-orb overlay (SYSTEM_ALERT_WINDOW). Drag to move, tap to open
 * JET. Drawn with a plain Canvas View (Compose needs lifecycle owners inside
 * a Service; the activity orb is the Compose one). Amber on transparent,
 * matching the laptop orb palette.
 */
class FloatingOrbService : Service() {
    private var windowManager: WindowManager? = null
    private var orbView: View? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!Settings.canDrawOverlays(this)) {
            stopSelf() // permission not granted yet; MainActivity asks for it
            return START_NOT_STICKY
        }
        if (orbView == null) showOrb()
        return START_STICKY
    }

    private fun showOrb() {
        val wm = getSystemService(WINDOW_SERVICE) as WindowManager
        windowManager = wm
        val sizePx = (72 * resources.displayMetrics.density).toInt()
        val params = WindowManager.LayoutParams(
            sizePx, sizePx,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = 24
            y = 240
        }
        val view = OrbOverlayView()
        var downX = 0f
        var downY = 0f
        var startX = 0
        var startY = 0
        view.setOnTouchListener { _, event ->
            when (event.action) {
                MotionEvent.ACTION_DOWN -> {
                    downX = event.rawX; downY = event.rawY
                    startX = params.x; startY = params.y
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    params.x = startX + (event.rawX - downX).toInt()
                    params.y = startY + (event.rawY - downY).toInt()
                    wm.updateViewLayout(view, params)
                    true
                }
                MotionEvent.ACTION_UP -> {
                    val moved = abs(event.rawX - downX) + abs(event.rawY - downY)
                    if (moved < 24f) { // tap, not drag -> open JET
                        startActivity(
                            Intent(this, com.jet.assistant.MainActivity::class.java)
                                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                        )
                    }
                    true
                }
                else -> false
            }
        }
        orbView = view
        wm.addView(view, params)
    }

    override fun onDestroy() {
        orbView?.let { windowManager?.removeView(it) }
        orbView = null
        super.onDestroy()
    }

    private inner class OrbOverlayView : View(this@FloatingOrbService) {
        private val paint = Paint(Paint.ANTI_ALIAS_FLAG)

        override fun onDraw(canvas: Canvas) {
            super.onDraw(canvas)
            val cx = width / 2f
            val cy = height / 2f
            val r = minOf(width, height) / 2f
            paint.color = Color.argb(38, 245, 166, 35)
            canvas.drawCircle(cx, cy, r, paint)
            paint.color = Color.rgb(245, 166, 35)
            canvas.drawCircle(cx, cy, r * 0.42f, paint)
            paint.color = Color.argb(200, 255, 179, 71)
            canvas.drawCircle(cx, cy, r * 0.20f, paint)
        }
    }
}
