package com.jet.assistant

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.jet.assistant.brain.BrainRouter
import com.jet.assistant.brain.JetKeys
import com.jet.assistant.orb.OrbState
import com.jet.assistant.orb.OrbView
import com.jet.assistant.service.FloatingOrbService
import com.jet.assistant.service.WakeForegroundService
import kotlinx.coroutines.launch

/**
 * Orb-only UI, same as the laptop: one orb, one input, permission buttons
 * that disappear once granted. Keys are entered by the user in-app and kept
 * in app-private storage (see JetKeys TODO: move to Android Keystore).
 */
class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            var orbState by remember { mutableStateOf(OrbState.IDLE) }
            var reply by remember { mutableStateOf("At your service, sir.") }
            var input by remember { mutableStateOf("") }
            val scope = rememberCoroutineScope()
            val router = remember { BrainRouter(JetKeys.load(this@MainActivity)) }

            Column(
                modifier = Modifier.fillMaxSize().background(Color(0xFF0A0A0A)).padding(24.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.Center,
            ) {
                OrbView(state = orbState, modifier = Modifier.size(260.dp))
                Spacer(Modifier.height(16.dp))
                Text(reply, color = Color.White)
                Spacer(Modifier.height(16.dp))
                Row(Modifier.fillMaxWidth()) {
                    OutlinedTextField(
                        value = input,
                        onValueChange = { input = it },
                        modifier = Modifier.weight(1f),
                        placeholder = { Text("Ask JET…", color = Color.Gray) },
                    )
                    Button(onClick = {
                        val prompt = input.trim()
                        if (prompt.isEmpty()) return@Button
                        input = ""
                        orbState = OrbState.THINKING
                        scope.launch {
                            val result = router.ask(prompt)
                            reply = result.text
                            orbState = OrbState.IDLE
                        }
                    }) { Text("Ask") }
                }
                Spacer(Modifier.height(24.dp))
                // Permission / service controls (skeleton: always shown).
                Button(onClick = { requestMicAndStartWake() }) { Text("Start wake listening") }
                Button(onClick = { requestOverlayAndStartOrb() }) { Text("Show floating orb") }
                Button(onClick = {
                    startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
                }) { Text("Enable screen control (Accessibility)") }
            }
        }
    }

    private fun requestMicAndStartWake() {
        val needed = mutableListOf(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= 33) needed += Manifest.permission.POST_NOTIFICATIONS
        val missing = needed.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toTypedArray(), 1)
            return // user taps again after granting; skeleton keeps this simple
        }
        ContextCompat.startForegroundService(this, Intent(this, WakeForegroundService::class.java))
    }

    private fun requestOverlayAndStartOrb() {
        if (!Settings.canDrawOverlays(this)) {
            startActivity(
                Intent(
                    Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:$packageName"),
                ),
            )
            return
        }
        startService(Intent(this, FloatingOrbService::class.java))
    }
}
